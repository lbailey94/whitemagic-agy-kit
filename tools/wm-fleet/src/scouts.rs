//! `wm-fleet scouts` — Zero-LLM ($0.00) concurrent Battlefield Map scout (v4.13.0)
//!
//! Uses `std::thread::scope` to fan out 6 independent local probes in parallel:
//!   1. Git state probe (branch, HEAD, dirty status, recent commits)
//!   2. File tree & LOC scout (bounded walk skipping build/vcs/venv dirs)
//!   3. Test file & Cargo crate discovery
//!   4. `wm-codegraph overview` probe (optional, graceful null)
//!   5. Toolchain & tier readiness probe (`bwrap`, `wm-grok-fleet`, `agy`, `wm-tricameral`, `rg`, `cargo`)
//!   6. Optional `--focus <PATTERN>` ripgrep/fallback search (<= 12 hits)

use serde_json::{Map, Value, json};
use std::collections::BTreeMap;
use std::fs::{self, File};
use std::io::{BufRead, BufReader, Read};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

const DEFAULT_MAX_FILES: usize = 40;
const MAX_WALK_ENTRIES: usize = 25_000;
const MAX_WALK_DEPTH: usize = 16;
const MAX_LOC_FILE_BYTES: u64 = 2 * 1024 * 1024;
const MAX_FOCUS_HITS: usize = 12;
const MAX_MAP_BYTES: usize = 2400;

const SKIP_DIRS: &[&str] = &[
    ".git",
    ".hg",
    ".svn",
    ".venv",
    ".pytest_cache",
    ".mypy_cache",
    "__pycache__",
    "node_modules",
    "target",
    "dist",
    "build",
];

#[derive(Debug, Clone)]
struct ScoutsConfig {
    repo: PathBuf,
    focus: Option<String>,
    out: Option<PathBuf>,
    max_files: usize,
    as_json: bool,
    help: bool,
}

#[derive(Debug, Clone, Default)]
struct GitProbe {
    is_git: bool,
    branch: String,
    head_short: String,
    dirty_count: usize,
    status_short: Vec<String>,
    recent_commits: Vec<String>,
}

#[derive(Debug, Clone)]
struct FileLocEntry {
    path: String,
    lines: usize,
    bytes: u64,
    lang: String,
}

#[derive(Debug, Clone, Default)]
struct LangStat {
    files: usize,
    lines: usize,
}

#[derive(Debug, Clone, Default)]
struct TreeProbe {
    total_files: usize,
    total_lines: usize,
    languages: Vec<(String, LangStat)>,
    top_files: Vec<FileLocEntry>,
    truncated: bool,
}

#[derive(Debug, Clone, Default)]
struct CrateEntry {
    path: String,
    name: String,
}

#[derive(Debug, Clone, Default)]
struct TestDiscoveryProbe {
    test_dirs: Vec<String>,
    test_files: Vec<String>,
    test_files_total: usize,
    cargo_crates: Vec<CrateEntry>,
}

#[derive(Debug, Clone, Default)]
struct ToolReadiness {
    tools: BTreeMap<String, Option<String>>,
}

#[derive(Debug, Clone, Default)]
struct FocusProbe {
    pattern: String,
    hits: Vec<String>,
}

fn should_skip_dir(name: &str) -> bool {
    SKIP_DIRS.contains(&name)
}

fn parse_scouts_args(args: &[String]) -> Result<ScoutsConfig, String> {
    let mut cfg = ScoutsConfig {
        repo: PathBuf::from("."),
        focus: None,
        out: None,
        max_files: DEFAULT_MAX_FILES,
        as_json: false,
        help: false,
    };

    let mut i = 0;
    while i < args.len() {
        let arg = &args[i];
        match arg.as_str() {
            "-h" | "--help" => {
                cfg.help = true;
                return Ok(cfg);
            }
            "--json" => {
                cfg.as_json = true;
            }
            "--repo" => {
                i += 1;
                let val = args.get(i).ok_or("--repo requires a directory")?;
                cfg.repo = PathBuf::from(val);
            }
            "--focus" => {
                i += 1;
                let val = args.get(i).ok_or("--focus requires a pattern")?;
                if !val.trim().is_empty() {
                    cfg.focus = Some(val.clone());
                }
            }
            "--out" => {
                i += 1;
                let val = args.get(i).ok_or("--out requires a file path")?;
                cfg.out = Some(PathBuf::from(val));
            }
            "--max-files" => {
                i += 1;
                let val = args.get(i).ok_or("--max-files requires a number")?;
                let parsed = val
                    .parse::<usize>()
                    .map_err(|_| format!("invalid --max-files value: {val}"))?;
                cfg.max_files = parsed.clamp(1, 500);
            }
            _ if arg.starts_with("--repo=") => {
                cfg.repo = PathBuf::from(&arg["--repo=".len()..]);
            }
            _ if arg.starts_with("--focus=") => {
                let val = &arg["--focus=".len()..];
                if !val.trim().is_empty() {
                    cfg.focus = Some(val.to_string());
                }
            }
            _ if arg.starts_with("--out=") => {
                cfg.out = Some(PathBuf::from(&arg["--out=".len()..]));
            }
            _ if arg.starts_with("--max-files=") => {
                let val = &arg["--max-files=".len()..];
                let parsed = val
                    .parse::<usize>()
                    .map_err(|_| format!("invalid --max-files value: {val}"))?;
                cfg.max_files = parsed.clamp(1, 500);
            }
            other => {
                return Err(format!("unknown scouts flag: {other}"));
            }
        }
        i += 1;
    }

    Ok(cfg)
}

fn run_probe_capture(
    bin: &str,
    args: &[&str],
    cwd: &Path,
    timeout_sec: u64,
    max_bytes: usize,
) -> (i32, bool, String) {
    let t0 = Instant::now();
    let mut child = match Command::new(bin)
        .args(args)
        .current_dir(cwd)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
    {
        Ok(c) => c,
        Err(e) => return (127, false, format!("spawn error: {e}")),
    };

    let out_p = child.stdout.take();
    let err_p = child.stderr.take();
    let t_out = thread::spawn(move || {
        let mut buf = Vec::new();
        if let Some(mut r) = out_p {
            let mut chunk = [0u8; 4096];
            while let Ok(n) = r.read(&mut chunk) {
                if n == 0 {
                    break;
                }
                if buf.len() < max_bytes {
                    let take = (max_bytes - buf.len()).min(n);
                    buf.extend_from_slice(&chunk[..take]);
                }
            }
        }
        buf
    });
    let t_err = thread::spawn(move || {
        let mut buf = Vec::new();
        if let Some(mut r) = err_p {
            let mut chunk = [0u8; 2048];
            while let Ok(n) = r.read(&mut chunk) {
                if n == 0 {
                    break;
                }
                if buf.len() < 4096 {
                    let take = (4096 - buf.len()).min(n);
                    buf.extend_from_slice(&chunk[..take]);
                }
            }
        }
        buf
    });

    let lim = Duration::from_secs(timeout_sec.max(1));
    let mut timed_out = false;
    let mut exit_code = 1;
    let mut poll_us = 100u64;
    loop {
        match child.try_wait() {
            Ok(Some(st)) => {
                exit_code = st.code().unwrap_or(1);
                break;
            }
            Ok(None) => {
                if t0.elapsed() >= lim {
                    timed_out = true;
                    let _ = child.kill();
                    let _ = child.wait();
                    exit_code = 124;
                    break;
                }
                thread::sleep(Duration::from_micros(poll_us));
                poll_us = (poll_us * 2).min(10_000);
            }
            Err(_) => break,
        }
    }

    let ob = t_out.join().unwrap_or_default();
    let _eb = t_err.join().unwrap_or_default();
    let stdout = String::from_utf8_lossy(&ob).to_string();
    (exit_code, timed_out, stdout)
}

fn probe_git(repo: &Path) -> GitProbe {
    let git_bin = crate::find_exec("git")
        .map(|p| p.to_string_lossy().into_owned())
        .unwrap_or_else(|| "git".to_string());

    let branch_args = ["rev-parse".into(), "--abbrev-ref".into(), "HEAD".into()];
    let (ec_b, to_b, _, out_b) = crate::run_cmd_timeout(&git_bin, &branch_args, repo, 3);
    if ec_b != 0 || to_b {
        // Check if inside a git repo without commits yet
        let top_args = ["rev-parse".into(), "--is-inside-work-tree".into()];
        let (ec_t, to_t, _, out_t) = crate::run_cmd_timeout(&git_bin, &top_args, repo, 3);
        if ec_t != 0 || to_t || out_t.trim() != "true" {
            return GitProbe::default();
        }
    }

    let branch = if ec_b == 0 && !out_b.trim().is_empty() {
        out_b.trim().to_string()
    } else {
        "HEAD".to_string()
    };

    let head_args = ["rev-parse".into(), "--short".into(), "HEAD".into()];
    let (ec_h, to_h, _, out_h) = crate::run_cmd_timeout(&git_bin, &head_args, repo, 3);
    let head_short = if ec_h == 0 && !to_h && !out_h.trim().is_empty() {
        out_h.trim().to_string()
    } else {
        "unborn".to_string()
    };

    let (ec_s, to_s, out_s) = run_probe_capture(&git_bin, &["status", "--short"], repo, 4, 16_384);
    let mut status_lines = Vec::new();
    let mut dirty_count = 0usize;
    if ec_s == 0 && !to_s {
        for line in out_s.lines() {
            if !line.trim().is_empty() {
                dirty_count += 1;
                if status_lines.len() < 20 {
                    status_lines.push(line.to_string());
                }
            }
        }
    }

    let (ec_l, to_l, out_l) =
        run_probe_capture(&git_bin, &["log", "-n", "5", "--oneline"], repo, 4, 8_192);
    let mut recent_commits = Vec::new();
    if ec_l == 0 && !to_l {
        for line in out_l.lines() {
            let trimmed = line.trim();
            if !trimmed.is_empty() && recent_commits.len() < 5 {
                recent_commits.push(trimmed.to_string());
            }
        }
    }

    GitProbe {
        is_git: true,
        branch,
        head_short,
        dirty_count,
        status_short: status_lines,
        recent_commits,
    }
}

fn lang_for_path(path: &Path) -> &'static str {
    let ext = path
        .extension()
        .and_then(|e| e.to_str())
        .map(|s| s.to_ascii_lowercase());
    match ext.as_deref() {
        Some("rs") => "Rust",
        Some("py") => "Python",
        Some("ts" | "tsx" | "mts" | "cts") => "TypeScript",
        Some("js" | "jsx" | "mjs" | "cjs") => "JavaScript",
        Some("go") => "Go",
        Some("c" | "h" | "cpp" | "hpp" | "cc") => "C/C++",
        Some("sh" | "bash" | "zsh") => "Shell",
        Some("md" | "markdown") => "Markdown",
        Some("json" | "jsonl") => "JSON",
        Some("toml") => "TOML",
        Some("yaml" | "yml") => "YAML",
        Some("html" | "htm" | "css" | "scss") => "Web",
        Some("sql") => "SQL",
        _ => "Other",
    }
}

fn count_file_lines(path: &Path) -> Option<usize> {
    let mut file = File::open(path).ok()?;
    let mut probe = [0u8; 1024];
    let n = file.read(&mut probe).ok()?;
    if probe[..n].contains(&0) {
        return None;
    }
    let mut lines = probe[..n].iter().filter(|&&b| b == b'\n').count();
    let mut last_byte = if n > 0 { Some(probe[n - 1]) } else { None };
    let mut total_read = n;

    let mut chunk = [0u8; 8192];
    loop {
        let m = file.read(&mut chunk).ok()?;
        if m == 0 {
            break;
        }
        lines += chunk[..m].iter().filter(|&&b| b == b'\n').count();
        last_byte = Some(chunk[m - 1]);
        total_read += m;
    }
    if total_read > 0 && last_byte != Some(b'\n') {
        lines += 1;
    }
    Some(lines)
}

fn walk_tree_and_loc(repo: &Path, max_files: usize) -> TreeProbe {
    let mut total_files = 0usize;
    let mut total_lines = 0usize;
    let mut lang_map: BTreeMap<String, LangStat> = BTreeMap::new();
    let mut entries: Vec<FileLocEntry> = Vec::new();
    let mut truncated = false;

    let mut stack: Vec<(PathBuf, usize)> = vec![(repo.to_path_buf(), 0)];
    while let Some((dir, depth)) = stack.pop() {
        let Ok(rd) = fs::read_dir(&dir) else {
            continue;
        };
        let mut children: Vec<PathBuf> = rd.filter_map(|e| e.ok().map(|x| x.path())).collect();
        children.sort();
        for path in children {
            let Ok(ft) = fs::symlink_metadata(&path).map(|m| m.file_type()) else {
                continue;
            };
            if ft.is_symlink() {
                continue;
            }
            if ft.is_dir() {
                let name = path.file_name().and_then(|s| s.to_str()).unwrap_or("");
                if should_skip_dir(name) || depth >= MAX_WALK_DEPTH {
                    continue;
                }
                stack.push((path, depth + 1));
            } else if ft.is_file() {
                if total_files >= MAX_WALK_ENTRIES {
                    truncated = true;
                    break;
                }
                total_files += 1;
                let rel = path
                    .strip_prefix(repo)
                    .unwrap_or(&path)
                    .to_string_lossy()
                    .replace('\\', "/");
                let bytes = fs::metadata(&path).map(|m| m.len()).unwrap_or(0);
                let lang = lang_for_path(&path).to_string();
                let lines = if bytes <= MAX_LOC_FILE_BYTES {
                    count_file_lines(&path).unwrap_or(0)
                } else {
                    0
                };
                total_lines += lines;
                let st = lang_map.entry(lang.clone()).or_default();
                st.files += 1;
                st.lines += lines;
                entries.push(FileLocEntry {
                    path: rel,
                    lines,
                    bytes,
                    lang,
                });
            }
        }
        if truncated {
            break;
        }
    }

    entries.sort_by(|a, b| b.lines.cmp(&a.lines).then_with(|| a.path.cmp(&b.path)));
    entries.truncate(max_files.max(1));

    let mut languages: Vec<(String, LangStat)> = lang_map.into_iter().collect();
    languages.sort_by(|a, b| {
        b.1.lines
            .cmp(&a.1.lines)
            .then_with(|| b.1.files.cmp(&a.1.files))
            .then_with(|| a.0.cmp(&b.0))
    });

    TreeProbe {
        total_files,
        total_lines,
        languages,
        top_files: entries,
        truncated,
    }
}

fn is_test_file_name(name: &str) -> bool {
    let low = name.to_ascii_lowercase();
    if low.starts_with("test_") && low.ends_with(".py") {
        return true;
    }
    if let Some((stem, ext)) = low.rsplit_once('.') {
        if matches!(
            ext,
            "rs" | "py" | "ts" | "tsx" | "js" | "jsx" | "mjs" | "go" | "sh"
        ) && (stem.ends_with("_test")
            || stem.ends_with(".test")
            || stem.ends_with("_spec")
            || stem.ends_with(".spec")
            || stem.starts_with("test_"))
        {
            return true;
        }
    }
    false
}

fn extract_cargo_pkg_name(cargo_toml: &Path) -> String {
    let fallback = cargo_toml
        .parent()
        .and_then(|p| p.file_name())
        .and_then(|s| s.to_str())
        .unwrap_or("crate")
        .to_string();
    let Ok(f) = File::open(cargo_toml) else {
        return fallback;
    };
    let reader = BufReader::new(f);
    let mut in_package = false;
    for line in reader.lines().take(80).flatten() {
        let trimmed = line.trim();
        if trimmed.starts_with('[') {
            in_package = trimmed == "[package]";
            continue;
        }
        if in_package && trimmed.starts_with("name") {
            if let Some((_, rhs)) = trimmed.split_once('=') {
                let cleaned = rhs.trim().trim_matches('"').trim_matches('\'').trim();
                if !cleaned.is_empty() {
                    return cleaned.to_string();
                }
            }
        }
    }
    fallback
}

fn discover_tests(repo: &Path) -> TestDiscoveryProbe {
    let mut test_dirs = Vec::new();
    let mut test_files = Vec::new();
    let mut cargo_crates = Vec::new();
    let mut seen = 0usize;

    let mut stack: Vec<(PathBuf, usize, bool)> = vec![(repo.to_path_buf(), 0, false)];
    while let Some((dir, depth, in_test_dir)) = stack.pop() {
        let Ok(rd) = fs::read_dir(&dir) else {
            continue;
        };
        let mut children: Vec<PathBuf> = rd.filter_map(|e| e.ok().map(|x| x.path())).collect();
        children.sort();
        for path in children {
            let Ok(ft) = fs::symlink_metadata(&path).map(|m| m.file_type()) else {
                continue;
            };
            if ft.is_symlink() {
                continue;
            }
            let name = path.file_name().and_then(|s| s.to_str()).unwrap_or("");
            if ft.is_dir() {
                if should_skip_dir(name) || depth >= MAX_WALK_DEPTH {
                    continue;
                }
                let is_tdir = in_test_dir
                    || matches!(name, "tests" | "test" | "__tests__");
                if matches!(name, "tests" | "test" | "__tests__") {
                    let rel = path
                        .strip_prefix(repo)
                        .unwrap_or(&path)
                        .to_string_lossy()
                        .replace('\\', "/");
                    test_dirs.push(rel);
                }
                stack.push((path, depth + 1, is_tdir));
            } else if ft.is_file() {
                if seen >= MAX_WALK_ENTRIES {
                    break;
                }
                seen += 1;
                let rel = path
                    .strip_prefix(repo)
                    .unwrap_or(&path)
                    .to_string_lossy()
                    .replace('\\', "/");
                if name == "Cargo.toml" {
                    let pkg = extract_cargo_pkg_name(&path);
                    cargo_crates.push(CrateEntry { path: rel, name: pkg });
                } else if is_test_file_name(name)
                    || (in_test_dir
                        && !name.starts_with('.')
                        && !name.ends_with(".png")
                        && !name.ends_with(".jpg")
                        && !name.ends_with(".lock"))
                {
                    test_files.push(rel);
                }
            }
        }
    }

    test_dirs.sort();
    test_dirs.dedup();
    test_files.sort();
    test_files.dedup();
    cargo_crates.sort_by(|a, b| a.path.cmp(&b.path));
    let test_files_total = test_files.len();
    test_files.truncate(120);

    TestDiscoveryProbe {
        test_dirs,
        test_files,
        test_files_total,
        cargo_crates,
    }
}

fn probe_codegraph(repo: &Path) -> Option<String> {
    let cg = crate::find_exec("wm-codegraph")?;
    let bin = cg.to_string_lossy().into_owned();
    let repo_str = repo.to_string_lossy().into_owned();
    let (ec, to, out) = run_probe_capture(&bin, &["overview", "--root", &repo_str], repo, 8, 16_384);
    if ec == 0 && !to {
        let trimmed = out.trim();
        if !trimmed.is_empty() {
            return Some(trimmed.to_string());
        }
    }
    None
}

fn probe_toolchain() -> ToolReadiness {
    let names = [
        "bwrap",
        "wm-grok-fleet",
        "agy",
        "wm-tricameral",
        "rg",
        "cargo",
    ];
    let mut tools = BTreeMap::new();
    for name in names {
        let found = crate::find_exec(name).map(|p| p.to_string_lossy().into_owned());
        tools.insert(name.to_string(), found);
    }
    ToolReadiness { tools }
}

fn focus_search_fallback(repo: &Path, pattern: &str) -> Vec<String> {
    let mut hits = Vec::new();
    let mut stack: Vec<(PathBuf, usize)> = vec![(repo.to_path_buf(), 0)];
    let mut files_checked = 0usize;

    while let Some((dir, depth)) = stack.pop() {
        let Ok(rd) = fs::read_dir(&dir) else {
            continue;
        };
        let mut children: Vec<PathBuf> = rd.filter_map(|e| e.ok().map(|x| x.path())).collect();
        children.sort();
        for path in children {
            let Ok(ft) = fs::symlink_metadata(&path).map(|m| m.file_type()) else {
                continue;
            };
            if ft.is_symlink() {
                continue;
            }
            if ft.is_dir() {
                let name = path.file_name().and_then(|s| s.to_str()).unwrap_or("");
                if !should_skip_dir(name) && depth < MAX_WALK_DEPTH {
                    stack.push((path, depth + 1));
                }
            } else if ft.is_file() {
                if files_checked >= 5_000 || hits.len() >= MAX_FOCUS_HITS {
                    return hits;
                }
                files_checked += 1;
                let Ok(meta) = fs::metadata(&path) else {
                    continue;
                };
                if meta.len() > 512 * 1024 {
                    continue;
                }
                let Ok(bytes) = fs::read(&path) else {
                    continue;
                };
                if bytes.iter().take(1024).any(|&b| b == 0) {
                    continue;
                }
                let text = String::from_utf8_lossy(&bytes);
                let rel = path
                    .strip_prefix(repo)
                    .unwrap_or(&path)
                    .to_string_lossy()
                    .replace('\\', "/");
                let mut per_file = 0usize;
                for (idx, line) in text.lines().enumerate() {
                    if line.contains(pattern) {
                        let snippet: String = line.trim().chars().take(110).collect();
                        hits.push(format!("{rel}:{}: {snippet}", idx + 1));
                        per_file += 1;
                        if per_file >= 3 || hits.len() >= MAX_FOCUS_HITS {
                            break;
                        }
                    }
                }
            }
        }
    }
    hits
}

fn probe_focus(repo: &Path, pattern: &str) -> FocusProbe {
    let mut hits = Vec::new();
    if let Some(rg_path) = crate::find_exec("rg") {
        let bin = rg_path.to_string_lossy().into_owned();
        let (ec, to, out) = run_probe_capture(
            &bin,
            &[
                "-n",
                "--max-count",
                "3",
                "--no-heading",
                "--color",
                "never",
                "--glob",
                "!.git",
                "--glob",
                "!target",
                "--glob",
                "!node_modules",
                "--glob",
                "!.venv",
                "--glob",
                "!__pycache__",
                "--glob",
                "!dist",
                "--glob",
                "!build",
                "--",
                pattern,
                ".",
            ],
            repo,
            5,
            16_384,
        );
        if ec == 0 && !to {
            for line in out.lines() {
                let clean = line.strip_prefix("./").unwrap_or(line).trim();
                if !clean.is_empty() {
                    let capped: String = clean.chars().take(120).collect();
                    hits.push(capped);
                    if hits.len() >= MAX_FOCUS_HITS {
                        break;
                    }
                }
            }
        }
    } else {
        hits = focus_search_fallback(repo, pattern);
    }

    FocusProbe {
        pattern: pattern.to_string(),
        hits,
    }
}

fn truncate_utf8_bytes(s: &str, max_bytes: usize) -> &str {
    if s.len() <= max_bytes {
        return s;
    }
    let mut end = max_bytes;
    while end > 0 && !s.is_char_boundary(end) {
        end -= 1;
    }
    &s[..end]
}

fn format_battlefield_map(
    repo: &Path,
    git: &GitProbe,
    tree: &TreeProbe,
    tests: &TestDiscoveryProbe,
    codegraph: Option<&str>,
    toolchain: &ToolReadiness,
    focus: Option<&FocusProbe>,
    wall_ms: u64,
) -> (String, String) {
    let repo_label = repo
        .file_name()
        .and_then(|s| s.to_str())
        .filter(|s| !s.is_empty())
        .map(str::to_string)
        .unwrap_or_else(|| repo.to_string_lossy().into_owned());

    let mut lines = Vec::new();
    lines.push("# Battlefield Map (wm-fleet scouts)".to_string());

    if git.is_git {
        lines.push(format!(
            "- **Repo:** `{repo_label}` | **Git:** `{}` @ `{}` (dirty: {})",
            git.branch, git.head_short, git.dirty_count
        ));
    } else {
        lines.push(format!("- **Repo:** `{repo_label}` | **Git:** none"));
    }

    let langs_summary: Vec<String> = tree
        .languages
        .iter()
        .take(4)
        .map(|(lang, st)| {
            let pct = if tree.total_lines > 0 {
                (st.lines * 100) / tree.total_lines
            } else {
                0
            };
            format!("{lang} {pct}%")
        })
        .collect();
    lines.push(format!(
        "- **Scale:** {} files, {} LOC | **Langs:** {}",
        tree.total_files,
        tree.total_lines,
        if langs_summary.is_empty() {
            "-".to_string()
        } else {
            langs_summary.join(", ")
        }
    ));

    let crates_list: Vec<String> = tests
        .cargo_crates
        .iter()
        .take(6)
        .map(|c| format!("`{}`", c.name))
        .collect();
    let test_sample: Vec<String> = tests
        .test_files
        .iter()
        .take(4)
        .map(|f| format!("`{f}`"))
        .collect();
    lines.push(format!(
        "- **Crates ({}):** {} | **Tests ({}):** {}",
        tests.cargo_crates.len(),
        if crates_list.is_empty() {
            "none".to_string()
        } else {
            crates_list.join(", ")
        },
        tests.test_files_total,
        if test_sample.is_empty() {
            "none".to_string()
        } else {
            test_sample.join(", ")
        }
    ));

    let tool_pairs: Vec<String> = toolchain
        .tools
        .iter()
        .map(|(k, v)| {
            let short_k = k.strip_prefix("wm-").unwrap_or(k);
            format!("{short_k}={}", if v.is_some() { "ok" } else { "no" })
        })
        .collect();
    lines.push(format!("- **Toolchain:** {}", tool_pairs.join(" ")));

    if !tree.top_files.is_empty() {
        lines.push(String::new());
        lines.push("## Hotspots".to_string());
        for entry in tree.top_files.iter().take(6) {
            lines.push(format!("- `{}` ({}L, {})", entry.path, entry.lines, entry.lang));
        }
    }

    if !git.recent_commits.is_empty() {
        lines.push(String::new());
        lines.push("## Recent Commits".to_string());
        for c in git.recent_commits.iter().take(3) {
            let clipped: String = c.chars().take(90).collect();
            lines.push(format!("- {clipped}"));
        }
    }

    if let Some(cg) = codegraph {
        let cg_lines: Vec<&str> = cg
            .lines()
            .map(str::trim)
            .filter(|l| !l.is_empty() && l.starts_with("- "))
            .take(3)
            .collect();
        if !cg_lines.is_empty() {
            lines.push(String::new());
            lines.push("## CodeGraph".to_string());
            for cl in cg_lines {
                let clipped: String = cl.chars().take(120).collect();
                lines.push(clipped);
            }
        }
    }

    if let Some(fp) = focus {
        lines.push(String::new());
        lines.push(format!("## Focus: `{}` ({} hits)", fp.pattern, fp.hits.len()));
        if fp.hits.is_empty() {
            lines.push("- (no matches)".to_string());
        } else {
            for hit in fp.hits.iter().take(6) {
                let clipped: String = hit.chars().take(110).collect();
                lines.push(format!("- `{clipped}`"));
            }
        }
    }

    let mut body = lines.join("\n");
    // Reserve space for footer (`\n\n` + ~72 bytes) so total <= MAX_MAP_BYTES (2400B / 600 tok)
    let footer_reserve = 96usize;
    let body_cap = MAX_MAP_BYTES.saturating_sub(footer_reserve);
    if body.len() > body_cap {
        let notice = "\n... [battlefield-map cap 600 tok]";
        let cut = truncate_utf8_bytes(&body, body_cap.saturating_sub(notice.len()));
        let trimmed = cut.rsplit_once('\n').map(|(head, _)| head).unwrap_or(cut);
        body = format!("{trimmed}{notice}");
    }

    let map_sha256 = crate::sha256_hex(body.as_bytes());
    let short_sha = &map_sha256[..12.min(map_sha256.len())];
    let est_tokens = body.len().div_ceil(4);
    let mut final_md =
        format!("{body}\n\n`wall_ms={wall_ms} | map_sha256={short_sha} | est_tokens~{est_tokens}`\n");
    if final_md.len() > MAX_MAP_BYTES {
        let excess = final_md.len() - MAX_MAP_BYTES;
        let cut = truncate_utf8_bytes(&body, body.len().saturating_sub(excess + 32));
        body = cut.to_string();
        let sha = crate::sha256_hex(body.as_bytes());
        let s_sha = &sha[..12.min(sha.len())];
        final_md = format!(
            "{body}\n\n`wall_ms={wall_ms} | map_sha256={s_sha} | est_tokens~{}`\n",
            body.len().div_ceil(4)
        );
        return (final_md, sha);
    }

    (final_md, map_sha256)
}

fn print_scouts_help() {
    println!(
        "wm-fleet scouts — Zero-LLM ($0.00) concurrent Battlefield Map generator\n\n\
         Usage:\n  \
           wm-fleet scouts [--repo DIR] [--focus PATTERN] [--out FILE] [--max-files N] [--json]\n\n\
         Options:\n  \
           --repo DIR       Target repository directory (default: .)\n  \
           --focus PATTERN  Optional rg search pattern (capped to 12 hits)\n  \
           --out FILE       Write <=600-token (<=2400B) Battlefield Map markdown to FILE\n  \
           --max-files N    Max hotspot files in JSON breakdown (default: 40, range: 1..=500)\n  \
           --json           Emit structured JSON report to stdout"
    );
}

pub fn run_scouts(args: &[String]) -> i32 {
    let cfg = match parse_scouts_args(args) {
        Ok(c) => c,
        Err(msg) => {
            eprintln!("error: {msg}");
            return 2;
        }
    };

    if cfg.help {
        print_scouts_help();
        return 0;
    }

    let repo = match fs::canonicalize(&cfg.repo) {
        Ok(p) if p.is_dir() => p,
        _ => {
            let msg = format!("repo directory not found: {}", cfg.repo.display());
            if cfg.as_json {
                println!("{}", json!({ "ok": false, "error": msg }));
            } else {
                eprintln!("error: {msg}");
            }
            return 1;
        }
    };

    let t0 = Instant::now();
    let start_epoch = crate::epoch_secs();
    let run_id = format!("scouts-{}-{}", std::process::id(), start_epoch);

    crate::append_beacon_line(&json!({
        "schema": "gas-beacon/1.0",
        "ts": crate::utc_iso_now(),
        "ts_epoch": start_epoch,
        "run_id": run_id,
        "lane": "scouts",
        "source": "scouts",
        "tier": "tier0-scouts",
        "model": "rust-scouts",
        "state": "SCOUTING",
        "status": "SCOUTING",
        "wall_sec": 0.0,
        "uncached_tok": 0,
    }));

    let focus_pat = cfg.focus.as_deref();
    let max_files = cfg.max_files;

    let (git, tree, tests, codegraph, toolchain, focus_res) = thread::scope(|s| {
        let h_git = s.spawn(|| probe_git(&repo));
        let h_tree = s.spawn(|| walk_tree_and_loc(&repo, max_files));
        let h_tests = s.spawn(|| discover_tests(&repo));
        let h_cg = s.spawn(|| probe_codegraph(&repo));
        let h_tools = s.spawn(probe_toolchain);
        let h_focus = s.spawn(|| focus_pat.map(|pat| probe_focus(&repo, pat)));

        (
            h_git.join().unwrap_or_default(),
            h_tree.join().unwrap_or_default(),
            h_tests.join().unwrap_or_default(),
            h_cg.join().unwrap_or(None),
            h_tools.join().unwrap_or_default(),
            h_focus.join().unwrap_or(None),
        )
    });

    let wall_ms = t0.elapsed().as_millis() as u64;
    let (battlefield_map, map_sha256) = format_battlefield_map(
        &repo,
        &git,
        &tree,
        &tests,
        codegraph.as_deref(),
        &toolchain,
        focus_res.as_ref(),
        wall_ms,
    );

    if let Some(out_path) = &cfg.out {
        if let Some(parent) = out_path.parent() {
            if !parent.as_os_str().is_empty() {
                let _ = fs::create_dir_all(parent);
            }
        }
        if let Err(e) = fs::write(out_path, &battlefield_map) {
            let msg = format!("failed writing {}: {e}", out_path.display());
            if cfg.as_json {
                println!("{}", json!({ "ok": false, "error": msg }));
            } else {
                eprintln!("error: {msg}");
            }
            return 1;
        }
    }

    let wall_sec = ((wall_ms as f64 / 1000.0) * 1000.0).round() / 1000.0;
    crate::append_beacon_line(&json!({
        "schema": "gas-beacon/1.0",
        "ts": crate::utc_iso_now(),
        "ts_epoch": crate::epoch_secs(),
        "run_id": run_id,
        "lane": "scouts",
        "source": "scouts",
        "tier": "tier0-scouts",
        "model": "rust-scouts",
        "state": "PASS",
        "status": "PASS",
        "wall_sec": wall_sec,
        "uncached_tok": 0,
        "merit_score": 1.0,
        "diff_sha": &map_sha256[..12.min(map_sha256.len())],
    }));

    if cfg.as_json {
        let mut lang_obj = Map::new();
        for (lang, st) in &tree.languages {
            lang_obj.insert(
                lang.clone(),
                json!({ "files": st.files, "lines": st.lines }),
            );
        }
        let top_files_json: Vec<Value> = tree
            .top_files
            .iter()
            .map(|f| {
                json!({
                    "path": f.path,
                    "lines": f.lines,
                    "bytes": f.bytes,
                    "lang": f.lang,
                })
            })
            .collect();
        let crates_json: Vec<Value> = tests
            .cargo_crates
            .iter()
            .map(|c| json!({ "path": c.path, "name": c.name }))
            .collect();
        let mut tools_json = Map::new();
        for (name, path_opt) in &toolchain.tools {
            tools_json.insert(
                name.clone(),
                json!({
                    "available": path_opt.is_some(),
                    "path": path_opt,
                }),
            );
        }
        let tier_ready = json!({
            "tier0_scouts": true,
            "tier0_tricameral": toolchain.tools.get("wm-tricameral").and_then(|v| v.as_ref()).is_some(),
            "tier1_bwrap": toolchain.tools.get("bwrap").and_then(|v| v.as_ref()).is_some(),
            "tier2_grok": toolchain.tools.get("wm-grok-fleet").and_then(|v| v.as_ref()).is_some(),
            "tier2_hydrogen": toolchain.tools.get("agy").and_then(|v| v.as_ref()).is_some(),
        });
        let focus_json = match &focus_res {
            Some(fp) => json!({
                "pattern": fp.pattern,
                "hits_count": fp.hits.len(),
                "hits": fp.hits,
            }),
            None => Value::Null,
        };

        let payload = json!({
            "schema": "wm-scouts/1.0",
            "ok": true,
            "repo": repo.to_string_lossy(),
            "wall_ms": wall_ms,
            "map_sha256": map_sha256,
            "map_bytes": battlefield_map.len(),
            "est_tokens": battlefield_map.len().div_ceil(4),
            "out_path": cfg.out.as_ref().map(|p| p.to_string_lossy().into_owned()),
            "beacons_path": crate::fleet_beacons_path().to_string_lossy(),
            "git": {
                "is_git": git.is_git,
                "branch": git.branch,
                "head_short": git.head_short,
                "dirty_count": git.dirty_count,
                "status_short": git.status_short,
                "recent_commits": git.recent_commits,
            },
            "tree": {
                "total_files": tree.total_files,
                "total_lines": tree.total_lines,
                "truncated": tree.truncated,
                "languages": lang_obj,
                "top_files": top_files_json,
            },
            "tests": {
                "test_dirs": tests.test_dirs,
                "test_files_total": tests.test_files_total,
                "test_files": tests.test_files,
                "cargo_crates": crates_json,
            },
            "codegraph": codegraph,
            "toolchain": {
                "tools": tools_json,
                "tiers": tier_ready,
            },
            "focus": focus_json,
            "battlefield_map": battlefield_map,
        });
        println!("{}", serde_json::to_string_pretty(&payload).unwrap_or_else(|_| payload.to_string()));
    } else {
        print!("{battlefield_map}");
    }

    0
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_parse_scouts_args_flags() {
        let args: Vec<String> = vec![
            "--repo", "/tmp/r", "--focus", "fn main", "--out", "/tmp/m.md", "--max-files", "12",
            "--json",
        ]
        .into_iter()
        .map(String::from)
        .collect();
        let cfg = parse_scouts_args(&args).unwrap();
        assert_eq!(cfg.repo, PathBuf::from("/tmp/r"));
        assert_eq!(cfg.focus.as_deref(), Some("fn main"));
        assert_eq!(cfg.out, Some(PathBuf::from("/tmp/m.md")));
        assert_eq!(cfg.max_files, 12);
        assert!(cfg.as_json);
    }

    #[test]
    fn test_tree_and_tests_skip_ignored_dirs() {
        let base = std::env::temp_dir().join(format!("wm-scouts-ut-{}", std::process::id()));
        let _ = fs::remove_dir_all(&base);
        fs::create_dir_all(base.join("src")).unwrap();
        fs::create_dir_all(base.join("tests")).unwrap();
        fs::create_dir_all(base.join("target/debug")).unwrap();
        fs::create_dir_all(base.join("node_modules/pkg")).unwrap();

        fs::write(base.join("Cargo.toml"), "[package]\nname = \"demo_crate\"\n").unwrap();
        fs::write(base.join("src/lib.rs"), "pub fn hi() {}\n// line2\n").unwrap();
        fs::write(base.join("tests/test_smoke.py"), "def test_ok():\n    assert True\n").unwrap();
        fs::write(base.join("target/debug/junk.rs"), "fn junk() {}\n").unwrap();
        fs::write(base.join("node_modules/pkg/index.js"), "console.log(1);\n").unwrap();

        let tree = walk_tree_and_loc(&base, 40);
        assert_eq!(tree.total_files, 3);
        assert_eq!(tree.total_lines, 6);
        assert!(!tree.top_files.iter().any(|f| f.path.contains("target/") || f.path.contains("node_modules/")));

        let tests = discover_tests(&base);
        assert_eq!(tests.cargo_crates.len(), 1);
        assert_eq!(tests.cargo_crates[0].name, "demo_crate");
        assert!(tests.test_dirs.contains(&"tests".to_string()));
        assert!(tests.test_files.contains(&"tests/test_smoke.py".to_string()));

        let hits = focus_search_fallback(&base, "test_ok");
        assert_eq!(hits.len(), 1);
        assert!(hits[0].contains("tests/test_smoke.py"));

        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn test_battlefield_map_respects_600_token_byte_cap() {
        let mut top_files = Vec::new();
        for idx in 0..30 {
            top_files.push(FileLocEntry {
                path: format!("very/long/nested/directory/path/number_{idx}/module_file.rs"),
                lines: 1000 - idx,
                bytes: 20_000,
                lang: "Rust".to_string(),
            });
        }
        let tree = TreeProbe {
            total_files: 120,
            total_lines: 15_000,
            languages: vec![("Rust".into(), LangStat { files: 80, lines: 12_000 })],
            top_files,
            truncated: false,
        };
        let git = GitProbe {
            is_git: true,
            branch: "main".into(),
            head_short: "abc1234".into(),
            dirty_count: 2,
            status_short: vec![],
            recent_commits: vec![
                "abc1234 feat: very long commit message that takes space".into(),
                "def5678 fix: another commit".into(),
                "9876543 chore: third commit".into(),
            ],
        };
        let tests = TestDiscoveryProbe {
            test_dirs: vec!["tests".into()],
            test_files: (0..20).map(|i| format!("tests/test_case_{i}.py")).collect(),
            test_files_total: 20,
            cargo_crates: (0..10)
                .map(|i| CrateEntry {
                    path: format!("crates/c{i}/Cargo.toml"),
                    name: format!("crate_{i}"),
                })
                .collect(),
        };
        let mut tools = BTreeMap::new();
        tools.insert("bwrap".into(), Some("/usr/bin/bwrap".into()));
        let toolchain = ToolReadiness { tools };
        let focus = FocusProbe {
            pattern: "long_search_pattern".into(),
            hits: (0..12)
                .map(|i| format!("src/very/long/file_{i}.rs:{i}: {}", "x".repeat(120)))
                .collect(),
        };
        let big_cg = (0..10)
            .map(|i| format!("- `src/mod_{i}.rs` (500L): sym_a, sym_b, sym_c, sym_d"))
            .collect::<Vec<_>>()
            .join("\n");

        let (md, sha) = format_battlefield_map(
            Path::new("/tmp/demo-repo"),
            &git,
            &tree,
            &tests,
            Some(&big_cg),
            &toolchain,
            Some(&focus),
            42,
        );
        assert!(md.starts_with("# Battlefield Map (wm-fleet scouts)"));
        assert!(md.len() <= MAX_MAP_BYTES, "len={} > 2400", md.len());
        assert_eq!(sha.len(), 64);
        assert!(md.contains("wall_ms=42"));
        assert!(md.contains(&sha[..12]));
    }
}
