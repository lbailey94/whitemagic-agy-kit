use crate::util::{MCP_CALL_BUDGET_SEC, home_dir};
use serde_json::{Value, json};
use std::env;
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::PathBuf;
use std::time::{SystemTime, UNIX_EPOCH};

pub const SERVER_NAME: &str = "whitemagic-agy-fast";
pub const SERVER_VERSION: &str = "4.0.0";
pub const SUPPORTED_PROTOCOL_VERSIONS: &[&str] = &[
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
];
pub const DEFAULT_PROTOCOL_VERSION: &str = "2025-03-26";

pub fn record_fast_telemetry(tool: &str, out_text: &str, wall_ms: u64, is_error: bool) {
    if env::var("WM_FAST_NO_STATS").ok().as_deref() == Some("1") {
        return;
    }
    let stats_path = env::var("WM_FAST_STATS")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| home_dir().join(".local/share/whitemagic/wm_fast_stats.jsonl"));
    if let Some(parent) = stats_path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    let ts = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let row = json!({
        "ts": ts,
        "tool": tool,
        "out": out_text.len(),
        "wall_ms": wall_ms,
        "err": is_error,
    });
    let line = format!("{row}\n");
    if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(&stats_path) {
        #[cfg(unix)]
        {
            use std::os::unix::io::AsRawFd;
            unsafe extern "C" {
                fn flock(fd: std::os::raw::c_int, operation: std::os::raw::c_int) -> std::os::raw::c_int;
            }
            const LOCK_EX: std::os::raw::c_int = 2;
            const LOCK_UN: std::os::raw::c_int = 8;
            let fd = f.as_raw_fd();
            unsafe { let _ = flock(fd, LOCK_EX); }
            let _ = f.write_all(line.as_bytes());
            let _ = f.flush();
            unsafe { let _ = flock(fd, LOCK_UN); }
        }
        #[cfg(not(unix))]
        {
            let _ = f.write_all(line.as_bytes());
        }
    }
}

fn parse_semver(raw: &str) -> Option<(u64, u64, u64)> {
    let mut parts = raw.trim().trim_start_matches('v').split(['.', '-', '+']);
    let major = parts.next()?.parse().ok()?;
    let minor = parts.next()?.parse().ok()?;
    let patch = parts.next()?.parse().ok()?;
    Some((major, minor, patch))
}

pub fn resolve_edits_format(client_name: Option<&str>, client_version: Option<&str>) -> &'static str {
    if let Ok(v) = env::var("AGY_FAST_EDITS_FORMAT") {
        let low = v.trim().to_ascii_lowercase();
        if low == "string" {
            return "string";
        }
        if low == "array" {
            return "array";
        }
    }
    // Pre-eager Antigravity CLI 1.5.0..1.5.8 compat rule
    let is_cli = client_name
        .map(|n| n.to_ascii_lowercase().contains("antigravity") && n.to_ascii_lowercase().contains("cli"))
        .unwrap_or(false)
        || env::var("AGY_FAST_HOST")
            .ok()
            .map(|h| h.to_ascii_lowercase().starts_with("cli"))
            .unwrap_or(false);
    if is_cli {
        let ver_str = client_version.map(|s| s.to_string()).or_else(|| {
            env::var("ANTIGRAVITY_LS_VERSION").ok()
        });
        if let Some(vs) = ver_str {
            if let Some(sv) = parse_semver(&vs) {
                if sv >= (1, 5, 0) && sv < (1, 5, 8) {
                    return "string";
                }
            }
        }
    }
    "array"
}

pub fn tool_definitions(edits_format: &str) -> Vec<Value> {
    let prefer_string = edits_format == "string";
    let edits_schema = if prefer_string {
        json!({
            "type": "string",
            "description": "JSON array string of 1-50 files to edit or create: [{\"path\", \"hunks\"?: [{\"target\", \"replacement\", \"startLine\"?, \"endLine\"?, \"replaceAll\"?}], \"create\"?, \"overwrite\"?}]. A native array is also accepted."
        })
    } else {
        json!({
            "type": "array",
            "minItems": 1,
            "maxItems": 50,
            "description": "Files to edit or create (a JSON array string of the same shape is also accepted).",
            "items": {
                "type": "object",
                "properties": {
                    "path": { "type": "string" },
                    "hunks": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "target": { "type": "string", "description": "Exact text to replace." },
                                "replacement": { "type": "string", "description": "Replacement text." },
                                "startLine": { "type": "integer", "minimum": 1, "description": "Optional 1-based start line to narrow matching." },
                                "endLine": { "type": "integer", "minimum": 1, "description": "Optional 1-based end line to narrow matching." },
                                "replaceAll": { "type": "boolean", "description": "Replace every occurrence in range (default false)." },
                                "strictWindow": { "type": "boolean", "description": "Disable safe unique auto-relocate / trailing-whitespace fallback for this hunk (default false)." }
                            },
                            "required": ["target", "replacement"]
                        }
                    },
                    "create": { "type": "string", "description": "Create file with this full content instead of hunks." },
                    "overwrite": { "type": "boolean", "description": "Allow overwriting existing file when using 'create'." }
                },
                "required": ["path"]
            }
        })
    };

    let apply_desc = if prefer_string {
        "Atomically apply multiple non-contiguous hunks across one or more files (all-or-nothing) with optional file creation and inline verify command. Pass 'edits' as one JSON array string."
    } else {
        "Atomically apply multiple non-contiguous hunks across one or more files (all-or-nothing) with optional file creation and inline verify command."
    };

    vec![
        json!({
            "name": "batch_search",
            "description": "Run multiple read-only text/regex searches, file globs, fuzzy path lookups, and read-only git queries (status/diff/log/show/branch) concurrently in one call with bounded output.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "cwd": { "type": "string", "description": "Base directory for relative paths (defaults to the first workspace root)." },
                    "queries": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 20,
                        "description": "List of search/glob/git queries to run concurrently.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "type": { "type": "string", "enum": ["text", "regex", "glob", "fuzzy", "git"] },
                                "pattern": { "type": "string", "description": "Literal text, regex, fuzzy path query, glob pattern (use * and {a,b}, not regex |), or read-only git subcommand (e.g. 'status --short', 'log -n 5 --oneline')." },
                                "path": { "type": "string", "description": "Optional subdirectory or file relative to cwd." },
                                "glob": { "type": "string", "description": "Optional file filter glob for text/regex queries (e.g. '*.ts')." },
                                "multiline": { "type": "boolean", "description": "Allow text/regex to span lines. In multiline regex, dot matches newlines." },
                                "outputMode": { "type": "string", "enum": ["content", "files_with_matches", "count"], "description": "Text/regex output (default content). Count reports matching lines per file, or occurrences in multiline mode." },
                                "fileType": { "type": "string", "description": "Language or extension filter for text, regex, or fuzzy queries (e.g. typescript or ts)." },
                                "sortBy": { "type": "string", "enum": ["path", "mtime"], "description": "Glob order (default path). Use mtime for newest first." },
                                "caseSensitive": { "type": "boolean", "description": "Case sensitivity for text/regex (default true)." },
                                "contextLines": { "type": "integer", "minimum": 0, "maximum": 5, "description": "Context lines around matches (default 0)." },
                                "maxResults": { "type": "integer", "minimum": 1, "maximum": 200, "description": "Max matches/files for this query (default 40)." }
                            },
                            "required": ["type", "pattern"]
                        }
                    },
                    "maxChars": { "type": "integer", "minimum": 500, "maximum": 8800, "description": "Total character cap (default 8500; hard inline UTF-8 cap <= 8800 bytes to avoid disk spills)." }
                },
                "required": ["queries"]
            }
        }),
        json!({
            "name": "apply_edits",
            "description": apply_desc,
            "inputSchema": {
                "type": "object",
                "properties": {
                    "cwd": { "type": "string", "description": "Base directory for relative file paths and verify command (defaults to the first workspace root)." },
                    "edits": edits_schema,
                    "dryRun": { "type": "boolean", "description": "Validate all hunks without writing files (default false)." },
                    "bestEffort": { "type": "boolean", "description": "When true, write valid files even if other files fail validation (each file remains atomic; failed files return closest-line snippets and verify is skipped until fixed). Default false (all-or-nothing)." },
                    "verify": { "type": "string", "description": "Optional shell command run right after writing (e.g. 'npm run typecheck')." },
                    "verifyTimeoutSec": { "type": "integer", "minimum": 1, "maximum": MCP_CALL_BUDGET_SEC, "description": format!("Optional timeout in seconds for the verify command (default 60, max {MCP_CALL_BUDGET_SEC}: agy drops MCP results after 180s).") },
                    "maxVerifyChars": { "type": "integer", "minimum": 300, "maximum": 7500, "description": "Optional character cap for verify output (default 4000; full response hard-capped <= 8800 UTF-8 bytes)." }
                },
                "required": ["edits"]
            }
        }),
        json!({
            "name": "read_slices",
            "description": "Batch-extract symbol/section outlines (TS/JS/Vue/Svelte/CSS/Python/GDScript/Go/Rust/Java/MD/JSON/YAML) across files (prefer 10-20 files/batch, max 40) in one call, plus optional tiny <=120-line slices. For reading >150 lines of known ranges, prefer parallel built-in read_file(StartLine, EndLine) (46KB/call inline, 0 remote check).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "cwd": { "type": "string", "description": "Base directory for relative paths (defaults to the first workspace root)." },
                    "outlines": { "type": "array", "maxItems": 40, "items": { "type": "string" }, "description": "File paths to extract top-level symbol/section line ranges from (prefer 10-20 per batch for fuller outlines; max 40)." },
                    "slices": {
                        "type": "array",
                        "maxItems": 30,
                        "description": "Optional tiny 1-based inclusive [startLine, endLine] ranges to piggyback (total response hard-capped <= 8800 UTF-8 bytes).",
                        "items": {
                            "type": "object",
                            "properties": {
                                "path": { "type": "string" },
                                "ranges": {
                                    "type": "array",
                                    "minItems": 1,
                                    "items": { "type": "array", "minItems": 2, "maxItems": 2, "items": { "type": "integer", "minimum": 1 } }
                                }
                            },
                            "required": ["path", "ranges"]
                        }
                    },
                    "maxChars": { "type": "integer", "minimum": 1000, "maximum": 8800, "description": "Total character cap (default 8500; hard inline UTF-8 cap <= 8800 bytes to prevent output.txt spills)." }
                }
            }
        }),
        json!({
            "name": "run_checks",
            "description": "Run multiple independent non-interactive shell commands concurrently under one check (build/typecheck/lint/test with outputMode 'compact' using wm-squeeze CoACT compression + git caching, or diagnostic/audit scripts with outputMode 'full').",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "cwd": { "type": "string", "description": "Base directory for relative paths (defaults to the first workspace root)." },
                    "commands": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 12,
                        "description": "Commands to execute concurrently.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": { "type": "string", "description": "Short label (e.g. 'typecheck')." },
                                "command": { "type": "string", "description": "Shell command to run." },
                                "cwd": { "type": "string", "description": "Optional working directory override." },
                                "timeoutSec": { "type": "integer", "minimum": 1, "maximum": MCP_CALL_BUDGET_SEC }
                            },
                            "required": ["command"]
                        }
                    },
                    "concurrency": { "type": "integer", "minimum": 1, "maximum": 8, "description": "Max parallel commands (default 4)." },
                    "timeoutSec": { "type": "integer", "minimum": 1, "maximum": MCP_CALL_BUDGET_SEC, "description": format!("Default per-command timeout in seconds (default 60). All commands of one call share a {MCP_CALL_BUDGET_SEC}s budget because agy drops MCP results after 180s; commands that cannot start within it are reported as not run.") },
                    "outputMode": { "type": "string", "enum": ["compact", "full"], "description": "'compact' hides verbose pass logs and uses wm-squeeze CoACT compression+cache (default); 'full' preserves stdout for diagnostic/inspection commands." },
                    "noSqueeze": { "type": "boolean", "description": "Bypass wm-squeeze compression/caching in compact mode (default false)." },
                    "confined": { "type": "boolean", "description": "When true, execute each command inside Landlock/bwrap confinement via wm-sandbox or mandala-sandbox; fails closed if no sandbox binary is available (default false)." },
                    "maxChars": { "type": "integer", "minimum": 500, "maximum": 8800, "description": "Total character cap (default 8000; hard inline UTF-8 cap <= 8800 bytes)." }
                },
                "required": ["commands"]
            }
        }),
        json!({
            "name": "code_graph",
            "description": "Incremental AST/symbol & cross-file call-graph query via wm-codegraph (<6ms, saves 85-99% tokens vs grep+read loops). Modes: overview, defs, callers, callees, impact, skeleton.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "mode": { "type": "string", "enum": ["overview", "defs", "callers", "callees", "impact", "skeleton"] },
                    "target": { "type": "string", "description": "Symbol name or file path fragment (optional for overview)." },
                    "root": { "type": "string", "description": "Repository root directory (defaults to cwd / workspace root)." },
                    "cwd": { "type": "string", "description": "Base directory for relative root paths." },
                    "depth": { "type": "integer", "minimum": 1, "maximum": 3, "description": "BFS depth for callers (1-3, default 2)." },
                    "maxChars": { "type": "integer", "minimum": 500, "maximum": 8800, "description": "Total output cap (default 8500; hard inline UTF-8 cap <= 8800 bytes)." }
                },
                "required": ["mode"]
            }
        }),
    ]
}
