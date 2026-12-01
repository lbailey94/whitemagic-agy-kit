use crate::util::{
    CorruptedItem, DEFAULT_INLINE_MAX_BYTES, ParsedArray, append_lakshmi_trailer, clamp_int,
    default_ignore_dirs, describe_value_type, exec_binary, find_executable,
    fit_sections_to_byte_budget, format_corrupted_array_error, glob_to_regex, is_likely_binary,
    parse_maybe_json_array, relative_posix, resolve_path, slice_safe_chars, walk_files,
};
use regex::{Regex, RegexBuilder};
use serde_json::{Map, Value};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;
use std::thread;

const READONLY_GIT_SUBCOMMANDS: &[&str] = &[
    "status", "diff", "log", "show", "branch", "rev-parse", "ls-files", "blame", "shortlog",
    "describe", "tag", "remote",
];

const FORBIDDEN_GIT_GLOBAL_FLAGS: &[&str] = &[
    "-c",
    "--config",
    "--config-env",
    "--exec-path",
    "--ext-diff",
    "--textconv",
    "--output",
    "--exec",
    "--upload-pack",
    "--git-dir",
    "--work-tree",
];

const LOCKFILE_NAMES: &[&str] = &[
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "Cargo.lock",
    "poetry.lock",
    "Gemfile.lock",
    "composer.lock",
    "go.sum",
    "bun.lock",
    "bun.lockb",
    "uv.lock",
    "flake.lock",
    "Podfile.lock",
];

#[derive(Clone)]
struct SearchQuery {
    qtype: String,
    pattern: String,
    path: Option<String>,
    glob: Option<String>,
    file_type: Option<String>,
    multiline: bool,
    output_mode: String,
    sort_by: String,
    case_sensitive: bool,
    context_lines: usize,
    max_results: usize,
}

fn resolve_file_type_globs(ft: &str) -> Vec<String> {
    let key = ft.trim().trim_start_matches('.').to_ascii_lowercase();
    match key.as_str() {
        "ts" | "typescript" => vec!["*.ts".into(), "*.tsx".into(), "*.mts".into(), "*.cts".into()],
        "js" | "javascript" => vec!["*.js".into(), "*.jsx".into(), "*.mjs".into(), "*.cjs".into()],
        "py" | "python" => vec!["*.py".into(), "*.pyi".into()],
        "rs" | "rust" => vec!["*.rs".into()],
        "go" | "golang" => vec!["*.go".into()],
        "java" => vec!["*.java".into()],
        "kt" | "kotlin" => vec!["*.kt".into(), "*.kts".into()],
        "c" => vec!["*.c".into(), "*.h".into()],
        "cpp" | "cxx" | "c++" => vec![
            "*.cpp".into(),
            "*.cc".into(),
            "*.cxx".into(),
            "*.hpp".into(),
            "*.hh".into(),
            "*.h".into(),
        ],
        "cs" | "csharp" => vec!["*.cs".into()],
        "rb" | "ruby" => vec!["*.rb".into()],
        "php" => vec!["*.php".into()],
        "sh" | "bash" | "shell" => vec!["*.sh".into(), "*.bash".into(), "*.zsh".into()],
        "md" | "markdown" => vec!["*.md".into(), "*.mdx".into()],
        "json" => vec!["*.json".into(), "*.jsonc".into()],
        "yaml" | "yml" => vec!["*.yaml".into(), "*.yml".into()],
        "toml" => vec!["*.toml".into()],
        "html" => vec!["*.html".into(), "*.htm".into()],
        "css" => vec!["*.css".into(), "*.scss".into(), "*.less".into()],
        "vue" => vec!["*.vue".into()],
        "svelte" => vec!["*.svelte".into()],
        "gd" | "gdscript" => vec!["*.gd".into()],
        "sql" => vec!["*.sql".into()],
        "" => vec![],
        other => vec![format!("*.{other}")],
    }
}

fn compile_glob_filter(pattern: &str) -> Result<Regex, String> {
    if !pattern.contains('/') {
        glob_to_regex(&format!("**/{pattern}"))
    } else {
        glob_to_regex(pattern)
    }
}

fn tokenize_args(input: &str) -> Result<Vec<String>, String> {
    let mut tokens = Vec::new();
    let mut cur = String::new();
    let mut quote: Option<char> = None;
    let mut has_tok = false;
    let chars: Vec<char> = input.chars().collect();
    let mut i = 0;
    while i < chars.len() {
        let ch = chars[i];
        if let Some(q) = quote {
            if ch == '\\' && q == '"' && i + 1 < chars.len() {
                cur.push(chars[i + 1]);
                i += 2;
                continue;
            }
            if ch == q {
                quote = None;
            } else {
                cur.push(ch);
            }
            i += 1;
            continue;
        }
        if ch == '\'' || ch == '"' {
            quote = Some(ch);
            has_tok = true;
            i += 1;
            continue;
        }
        if ch == '\\' && i + 1 < chars.len() {
            cur.push(chars[i + 1]);
            has_tok = true;
            i += 2;
            continue;
        }
        if ch.is_whitespace() {
            if has_tok {
                tokens.push(std::mem::take(&mut cur));
                has_tok = false;
            }
            i += 1;
            continue;
        }
        cur.push(ch);
        has_tok = true;
        i += 1;
    }
    if quote.is_some() {
        return Err("Unterminated quote in git query".into());
    }
    if has_tok {
        tokens.push(cur);
    }
    Ok(tokens)
}

fn validate_readonly_git_args(pattern: &str) -> Result<Vec<String>, String> {
    let raw = tokenize_args(pattern.trim())?;
    let tokens: Vec<String> = if raw.first().map(|s| s.as_str()) == Some("git") {
        raw[1..].to_vec()
    } else {
        raw
    };
    if tokens.is_empty() {
        return Err("Empty git query. Example: 'status --short' or 'log -n 5 --oneline'".into());
    }
    let subcmd = tokens[0].as_str();
    if subcmd.starts_with('-') {
        return Err(format!(
            "Git query must start with a read-only subcommand (got '{subcmd}')"
        ));
    }
    if !READONLY_GIT_SUBCOMMANDS.contains(&subcmd) {
        return Err(format!(
            "Git subcommand '{subcmd}' is not allowed in batch_search (read-only only: {})",
            READONLY_GIT_SUBCOMMANDS.join(", ")
        ));
    }
    let rest = &tokens[1..];
    for arg in rest {
        if matches!(arg.as_str(), "&&" | "||" | ";" | "|") {
            return Err(format!(
                "Shell operator '{arg}' is not supported in git queries; split chained commands into separate batch_search queries"
            ));
        }
        let flag_name = arg.split('=').next().unwrap_or(arg);
        if FORBIDDEN_GIT_GLOBAL_FLAGS.contains(&flag_name)
            || arg.starts_with("--output=")
            || flag_name == "--ext"
            || flag_name.starts_with("--ext-")
            || flag_name.starts_with("--textc")
            || (arg.starts_with("-c") && arg.len() > 2)
        {
            return Err(format!("Flag '{arg}' is not allowed in read-only git query"));
        }
    }

    if subcmd == "branch" {
        let mut has_list = false;
        let mut expect_val = false;
        let mut expect_commit = false;
        for arg in rest {
            if expect_val {
                expect_val = false;
                continue;
            }
            if expect_commit {
                expect_commit = false;
                if arg.starts_with('-') {
                    return Err(format!(
                        "Expected commit ref after commit filter flag (got '{arg}')"
                    ));
                }
                continue;
            }
            if arg == "--" {
                if !has_list {
                    return Err(
                        "Positional branch arguments are only allowed with --list in read-only mode"
                            .into(),
                    );
                }
                break;
            }
            if arg.starts_with("--") {
                let (fname, has_eq) = match arg.find('=') {
                    Some(i) => (&arg[..i], true),
                    None => (arg.as_str(), false),
                };
                let is_val = matches!(
                    fname,
                    "--contains" | "--no-contains" | "--points-at" | "--sort" | "--format"
                );
                let is_commit_opt = matches!(fname, "--merged" | "--no-merged");
                let is_commit_val = matches!(fname, "--contains" | "--no-contains" | "--points-at");
                let is_eq_opt = matches!(fname, "--abbrev" | "--color" | "--column");
                let is_bool = matches!(
                    fname,
                    "--all"
                        | "--remotes"
                        | "--verbose"
                        | "--list"
                        | "--show-current"
                        | "--no-abbrev"
                        | "--no-color"
                        | "--ignore-case"
                        | "--omit-empty"
                        | "--no-column"
                        | "--quiet"
                );
                if has_eq {
                    if !is_val && !is_eq_opt && !is_commit_opt {
                        return Err(format!(
                            "Flag '{arg}' is not allowed in read-only git branch query"
                        ));
                    }
                } else if is_commit_val || is_commit_opt {
                    expect_commit = true;
                    has_list = true;
                } else if is_val {
                    expect_val = true;
                } else if !is_bool && !is_eq_opt {
                    return Err(format!(
                        "Flag '{arg}' is not allowed in read-only git branch query"
                    ));
                }
                if fname == "--list" || is_commit_opt || is_commit_val {
                    has_list = true;
                }
            } else if arg.starts_with('-') && arg.len() > 1 {
                for ch in arg[1..].chars() {
                    if !matches!(ch, 'a' | 'r' | 'v' | 'l' | 'q' | 'i') {
                        return Err(format!(
                            "Flag '{arg}' is not allowed in read-only git branch query"
                        ));
                    }
                    if ch == 'l' {
                        has_list = true;
                    }
                }
            } else if !has_list {
                return Err(format!(
                    "Positional branch argument '{arg}' is only allowed with --list in read-only mode"
                ));
            }
        }
    } else if subcmd == "tag" {
        let mut allows_pos = false;
        let mut expect_val = false;
        let mut expect_commit = false;
        for arg in rest {
            if expect_val {
                expect_val = false;
                continue;
            }
            if expect_commit {
                expect_commit = false;
                if arg.starts_with('-') {
                    return Err(format!(
                        "Expected commit ref after commit filter flag (got '{arg}')"
                    ));
                }
                continue;
            }
            if arg == "--" {
                if !allows_pos {
                    return Err(
                        "Positional tag arguments are only allowed with --list in read-only mode"
                            .into(),
                    );
                }
                break;
            }
            if arg.starts_with("--") {
                let (fname, has_eq) = match arg.find('=') {
                    Some(i) => (&arg[..i], true),
                    None => (arg.as_str(), false),
                };
                let is_val = matches!(
                    fname,
                    "--contains" | "--no-contains" | "--points-at" | "--sort" | "--format"
                );
                let is_commit_opt = matches!(fname, "--merged" | "--no-merged");
                let is_commit_val = matches!(fname, "--contains" | "--no-contains" | "--points-at");
                let is_eq_opt = matches!(fname, "--color" | "--column");
                let is_bool = matches!(
                    fname,
                    "--list" | "--no-color" | "--ignore-case" | "--omit-empty" | "--no-column"
                );
                if has_eq {
                    if !is_val && !is_eq_opt && !is_commit_opt {
                        return Err(format!(
                            "Flag '{arg}' is not allowed in read-only git tag query"
                        ));
                    }
                } else if is_commit_val || is_commit_opt {
                    expect_commit = true;
                    allows_pos = true;
                } else if is_val {
                    expect_val = true;
                } else if !is_bool && !is_eq_opt {
                    return Err(format!(
                        "Flag '{arg}' is not allowed in read-only git tag query"
                    ));
                }
                if fname == "--list" || is_commit_opt || is_commit_val {
                    allows_pos = true;
                }
            } else if arg.starts_with('-') && arg.len() > 1 {
                for ch in arg[1..].chars() {
                    if !matches!(ch, 'l' | 'i') {
                        return Err(format!(
                            "Flag '{arg}' is not allowed in read-only git tag query"
                        ));
                    }
                    if ch == 'l' {
                        allows_pos = true;
                    }
                }
            } else if !allows_pos {
                return Err(format!(
                    "Positional tag argument '{arg}' is only allowed with --list in read-only mode"
                ));
            }
        }
    } else if subcmd == "remote" {
        if let Some(first) = rest.first() {
            if first != "-v"
                && first != "--verbose"
                && first != "show"
                && first != "get-url"
            {
                return Err(format!(
                    "Subcommand/flag '{first}' is not allowed in read-only git remote query"
                ));
            }
        }
    }

    let mut out = vec!["--no-pager".to_string()];
    out.extend(tokens);
    Ok(out)
}

fn harden_git_exec_args(git_args: &[String]) -> Vec<String> {
    // git_args is ["--no-pager", subcmd, ...rest]
    let subcmd = git_args.get(1).map(|s| s.as_str()).unwrap_or("");
    let rest = if git_args.len() > 2 { &git_args[2..] } else { &[] };
    let mut sub_args: Vec<String> = rest.to_vec();

    match subcmd {
        "diff" | "log" | "show" => {
            let mut v = vec!["--no-ext-diff".into(), "--no-textconv".into()];
            v.extend(sub_args);
            sub_args = v;
        }
        "blame" => {
            let mut v = vec!["--no-textconv".into()];
            v.extend(sub_args);
            sub_args = v;
        }
        "remote" => {
            if let Some(pos) = sub_args.iter().position(|a| !a.starts_with('-')) {
                if sub_args[pos] == "show" && !sub_args.iter().any(|a| a == "-n") {
                    sub_args.insert(pos + 1, "-n".into());
                }
            }
        }
        "shortlog" => {
            let has_rev = sub_args
                .iter()
                .take_while(|a| a.as_str() != "--")
                .any(|a| {
                    !a.starts_with('-')
                        || matches!(
                            a.split('=').next().unwrap_or(""),
                            "--all" | "--branches" | "--tags" | "--remotes" | "--glob"
                        )
                });
            if !has_rev {
                if let Some(dd) = sub_args.iter().position(|a| a == "--") {
                    sub_args.insert(dd, "HEAD".into());
                } else {
                    sub_args.push("HEAD".into());
                }
            }
            let mut v = vec!["--no-ext-diff".into(), "--no-textconv".into()];
            v.extend(sub_args);
            sub_args = v;
        }
        _ => {}
    }

    let mut out = vec![
        "--no-optional-locks".into(),
        "-c".into(),
        "core.fsmonitor=false".into(),
        "-c".into(),
        "core.hooksPath=/dev/null".into(),
        "-c".into(),
        "core.pager=cat".into(),
        "-c".into(),
        "diff.external=".into(),
        "-c".into(),
        "gpg.program=false".into(),
        "-c".into(),
        "gpg.openpgp.program=false".into(),
        "-c".into(),
        "gpg.ssh.program=false".into(),
        "-c".into(),
        "gpg.x509.program=false".into(),
        "-c".into(),
        "color.ui=never".into(),
        "--no-pager".into(),
    ];
    if !subcmd.is_empty() {
        out.push(subcmd.to_string());
    }
    out.extend(sub_args);
    out
}

fn collapse_lockfile_diffs(diff_text: &str, raw_pattern: &str) -> String {
    for lf in LOCKFILE_NAMES {
        if raw_pattern.contains(lf) {
            return diff_text.to_string();
        }
    }
    if !diff_text.contains("diff --git ") {
        return diff_text.to_string();
    }
    let mut out = Vec::new();
    let mut skipping_lock: Option<String> = None;
    let mut skipped_lines = 0usize;

    let flush = |skipping: &mut Option<String>, count: &mut usize, out: &mut Vec<String>| {
        if let Some(lf) = skipping.take() {
            out.push(format!("[lockfile diff omitted: {lf} ({count} lines)]"));
            *count = 0;
        }
    };

    for line in diff_text.split('\n') {
        if line.starts_with("diff --git ") {
            flush(&mut skipping_lock, &mut skipped_lines, &mut out);
            let base = line
                .split_whitespace()
                .last()
                .and_then(|s| s.rsplit('/').next())
                .unwrap_or("");
            if LOCKFILE_NAMES.contains(&base) {
                skipping_lock = Some(base.to_string());
                skipped_lines = 1;
                continue;
            }
        }
        if skipping_lock.is_some() {
            skipped_lines += 1;
            continue;
        }
        out.push(line.to_string());
    }
    flush(&mut skipping_lock, &mut skipped_lines, &mut out);
    out.join("\n")
}

fn run_git_query(query: &SearchQuery, search_root: &Path) -> Result<String, String> {
    let git_args = validate_readonly_git_args(&query.pattern)?;
    let exec_args = harden_git_exec_args(&git_args);
    let res = exec_binary("git", &exec_args, search_root, 10_000, 512 * 1024, None);
    if let Some(e) = res.error {
        return Err(format!("git execution error: {e}"));
    }
    if res.timed_out {
        return Err("git query timed out".into());
    }
    if res.exit_code != Some(0) {
        let msg = if !res.stderr.trim().is_empty() {
            res.stderr.trim()
        } else {
            res.stdout.trim()
        };
        return Err(if msg.is_empty() {
            format!(
                "git exited with code {}",
                res.exit_code.map(|c| c.to_string()).unwrap_or_else(|| "null".into())
            )
        } else {
            msg.to_string()
        });
    }
    let mut out = res.stdout.trim_end().to_string();
    let subcmd = git_args.get(1).map(|s| s.as_str()).unwrap_or("");
    if !out.is_empty() && (subcmd == "diff" || subcmd == "show") {
        out = collapse_lockfile_diffs(&out, &query.pattern);
    }
    Ok(if out.is_empty() {
        "(empty output)".into()
    } else {
        out
    })
}

// ---------- Fuzzy matching ----------

fn subsequence_cost(needle: &str, haystack: &str) -> Option<i32> {
    if needle.is_empty() {
        return Some(i32::MAX);
    }
    let q: Vec<char> = needle.to_lowercase().chars().collect();
    let h: Vec<char> = haystack.to_lowercase().chars().collect();
    // Contiguous check
    if q.len() <= h.len() {
        for start in 0..=h.len() - q.len() {
            if h[start..start + q.len()] == q[..] {
                return Some(if start == 0 {
                    -100
                } else {
                    -60 + (start as i32).min(25)
                });
            }
        }
    }
    let mut cursor = 0usize;
    let mut first: Option<usize> = None;
    let mut last = 0usize;
    for &ch in &q {
        while cursor < h.len() && h[cursor] != ch {
            cursor += 1;
        }
        if cursor == h.len() {
            return None;
        }
        if first.is_none() {
            first = Some(cursor);
        }
        last = cursor;
        cursor += 1;
    }
    let f = first.unwrap_or(0);
    let gap = ((last - f + 1) as i32 - q.len() as i32).max(0);
    Some(gap - if f == 0 { 20 } else { 0 })
}

fn score_subsequence(query: &str, target: &str) -> i32 {
    match subsequence_cost(query, target) {
        None => -1,
        Some(cost) => (1000 - cost).max(1),
    }
}

fn fuzzy_score_path(query: &str, candidate_posix: &str) -> i32 {
    let trimmed = query.trim().replace('\\', "/");
    if trimmed.is_empty() {
        return -1;
    }
    let basename = candidate_posix.rsplit('/').next().unwrap_or(candidate_posix);
    let mut total = 0i32;
    for tok in trimmed.split_whitespace() {
        let full = score_subsequence(tok, candidate_posix);
        if full < 0 {
            return -1;
        }
        let base = if !tok.contains('/') {
            score_subsequence(tok, basename)
        } else {
            -1
        };
        total += if base >= 0 { full.max(base + 45) } else { full };
        if basename.eq_ignore_ascii_case(tok) {
            total += 60;
        }
    }
    total
}

fn run_fuzzy_query(query: &SearchQuery, search_root: &Path, is_file: bool) -> Result<String, String> {
    let ft_regs: Vec<Regex> = query
        .file_type
        .as_deref()
        .map(resolve_file_type_globs)
        .unwrap_or_default()
        .iter()
        .filter_map(|g| compile_glob_filter(g).ok())
        .collect();
    let candidates: Vec<String> = if is_file {
        vec![search_root
            .file_name()
            .map(|n| n.to_string_lossy().into_owned())
            .unwrap_or_default()]
    } else {
        let filter = |rel: &str| -> bool {
            ft_regs.is_empty() || ft_regs.iter().any(|r| r.is_match(rel))
        };
        let wr = walk_files(search_root, 12_000, 14, false, Some(&filter));
        wr.files.into_iter().map(|e| e.rel_posix).collect()
    };
    let mut scored: Vec<(String, i32)> = candidates
        .into_iter()
        .filter_map(|c| {
            let sc = fuzzy_score_path(&query.pattern, &c);
            if sc >= 0 { Some((c, sc)) } else { None }
        })
        .collect();
    scored.sort_by(|a, b| {
        b.1.cmp(&a.1)
            .then_with(|| a.0.len().cmp(&b.0.len()))
            .then_with(|| a.0.cmp(&b.0))
    });
    if scored.is_empty() {
        return Ok("(no matches)".into());
    }
    let total = scored.len();
    let shown: Vec<String> = scored
        .into_iter()
        .take(query.max_results)
        .map(|(p, _)| p)
        .collect();
    let mut out = shown.join("\n");
    if total > shown.len() {
        out.push_str(&format!("\n... [showing {} of {total} fuzzy matches]", shown.len()));
    }
    Ok(out)
}

// ---------- Glob query ----------

fn build_glob_fallback(pattern: &str) -> Option<(String, String)> {
    let trimmed = pattern.trim();
    if trimmed.is_empty() {
        return None;
    }
    if trimmed.contains('|') && !trimmed.contains('{') {
        let alts: Vec<&str> = trimmed
            .split('|')
            .map(|s| s.trim())
            .filter(|s| !s.is_empty())
            .collect();
        if alts.len() >= 2 {
            let rewritten = format!("**/*{{{}}}*", alts.join(","));
            return Some((
                rewritten,
                "note: glob recovered regex '|' alternation into brace glob".into(),
            ));
        }
    }
    let has_glob_meta = trimmed.contains('*')
        || trimmed.contains('?')
        || trimmed.contains('[')
        || trimmed.contains('{')
        || trimmed.contains('/');
    if !has_glob_meta {
        return Some((
            format!("**/*{trimmed}*"),
            "note: bare keyword auto-expanded to substring glob".into(),
        ));
    }
    None
}

fn run_glob_query(query: &SearchQuery, search_root: &Path, is_file: bool) -> Result<String, String> {
    let re = compile_glob_filter(&query.pattern)?;
    let include_hidden = query.pattern.contains("/.") || query.pattern.starts_with('.');

    let collect = |regex: &Regex| -> (Vec<(String, std::time::SystemTime)>, bool) {
        if is_file {
            let name = search_root
                .file_name()
                .map(|n| n.to_string_lossy().into_owned())
                .unwrap_or_default();
            if regex.is_match(&name) {
                let mt = fs::metadata(search_root)
                    .ok()
                    .and_then(|m| m.modified().ok())
                    .unwrap_or(std::time::SystemTime::UNIX_EPOCH);
                (vec![(name, mt)], false)
            } else {
                (vec![], false)
            }
        } else {
            let filter = |rel: &str| regex.is_match(rel);
            let wr = walk_files(search_root, 10_000, 14, include_hidden, Some(&filter));
            (
                wr.files.into_iter().map(|e| (e.rel_posix, e.mtime)).collect(),
                wr.truncated,
            )
        }
    };

    let (mut matches, mut walk_trunc) = collect(&re);
    let mut note = None;
    if matches.is_empty() {
        if let Some((fb_pat, fb_note)) = build_glob_fallback(&query.pattern) {
            if let Ok(fb_re) = compile_glob_filter(&fb_pat) {
                let (m2, t2) = collect(&fb_re);
                if !m2.is_empty() {
                    matches = m2;
                    walk_trunc = t2;
                    note = Some(fb_note);
                }
            }
        }
    }

    if matches.is_empty() {
        return Ok("(no matching files)".into());
    }
    if query.sort_by == "mtime" {
        matches.sort_by(|a, b| b.1.cmp(&a.1).then_with(|| a.0.cmp(&b.0)));
    } else {
        matches.sort_by(|a, b| a.0.cmp(&b.0));
    }
    let total = matches.len();
    let shown: Vec<String> = matches
        .into_iter()
        .take(query.max_results)
        .map(|(p, _)| p)
        .collect();
    let mut lines = Vec::new();
    if let Some(n) = note {
        lines.push(format!("[{n}]"));
    }
    lines.extend(shown.iter().cloned());
    if total > shown.len() || walk_trunc {
        lines.push(format!("... [showing {} of {total}{} files]", shown.len(), if walk_trunc { "+" } else { "" }));
    }
    Ok(lines.join("\n"))
}

// ---------- Text / Regex search (rg fast-path + native Rust fallback) ----------

fn is_rg_available() -> Option<&'static PathBuf> {
    static RG: OnceLock<Option<PathBuf>> = OnceLock::new();
    RG.get_or_init(|| find_executable("rg", None)).as_ref()
}

fn run_text_or_regex_rg(
    rg_bin: &Path,
    query: &SearchQuery,
    search_root: &Path,
    is_file: bool,
) -> Result<String, String> {
    let mut args: Vec<String> = vec![
        "--no-heading".into(),
        "--with-filename".into(),
        "--color=never".into(),
    ];
    if query.qtype == "text" {
        args.push("-F".into());
    }
    if !query.case_sensitive {
        args.push("-i".into());
    }
    if query.multiline {
        args.push("-U".into());
        if query.qtype == "regex" {
            args.push("--multiline-dotall".into());
        }
    }
    match query.output_mode.as_str() {
        "files_with_matches" => args.push("-l".into()),
        "count" => {
            if query.multiline {
                args.push("--count-matches".into());
            } else {
                args.push("-c".into());
            }
        }
        _ => {
            args.push("-n".into());
            if query.context_lines > 0 {
                args.push("-C".into());
                args.push(query.context_lines.to_string());
            }
        }
    }
    if !is_file {
        for ig in default_ignore_dirs() {
            args.push("-g".into());
            args.push(format!("!{ig}/**"));
        }
    }
    if let Some(ref g) = query.glob {
        if !g.trim().is_empty() {
            args.push("-g".into());
            args.push(g.trim().to_string());
        }
    }
    if let Some(ref ft) = query.file_type {
        for g in resolve_file_type_globs(ft) {
            args.push("-g".into());
            args.push(g);
        }
    }
    args.push("--sort=path".into());
    args.push("--".into());
    args.push(query.pattern.clone());
    if is_file {
        args.push(search_root.to_string_lossy().into_owned());
    } else {
        args.push(".".into());
    }

    let cwd = if is_file {
        search_root.parent().unwrap_or(search_root)
    } else {
        search_root
    };
    let res = exec_binary(&rg_bin.to_string_lossy(), &args, cwd, 12_000, 1024 * 1024, None);
    if let Some(e) = res.error {
        return Err(e);
    }
    if res.timed_out {
        return Err("Search timed out".into());
    }
    if res.exit_code == Some(1) {
        return Ok("(no matches)".into());
    }
    if res.exit_code != Some(0) {
        let msg = res.stderr.trim();
        return Err(if msg.is_empty() {
            format!("rg exited with code {:?}", res.exit_code)
        } else {
            msg.to_string()
        });
    }

    let raw_lines: Vec<&str> = res.stdout.lines().filter(|l| !l.is_empty()).collect();
    if raw_lines.is_empty() {
        return Ok("(no matches)".into());
    }

    let clean_path = |p: &str| -> String {
        if is_file {
            search_root
                .file_name()
                .map(|n| n.to_string_lossy().into_owned())
                .unwrap_or_else(|| p.to_string())
        } else {
            p.strip_prefix("./").unwrap_or(p).replace('\\', "/")
        }
    };

    if query.output_mode == "files_with_matches" {
        let total = raw_lines.len();
        let shown: Vec<String> = raw_lines
            .iter()
            .take(query.max_results)
            .map(|l| clean_path(l))
            .collect();
        let mut out = shown.join("\n");
        if total > shown.len() {
            out.push_str(&format!("\n... [truncated at {} files]", shown.len()));
        }
        return Ok(out);
    }

    if query.output_mode == "count" {
        let mut rows = Vec::new();
        for l in &raw_lines {
            if let Some(idx) = l.rfind(':') {
                let f = clean_path(&l[..idx]);
                let c = &l[idx + 1..];
                rows.push(format!("{f}: {c}"));
            }
        }
        let total = rows.len();
        let shown: Vec<String> = rows.into_iter().take(query.max_results).collect();
        let mut out = shown.join("\n");
        if total > shown.len() {
            out.push_str(&format!("\n... [truncated at {} files]", shown.len()));
        }
        return Ok(out);
    }

    // Content mode: parse rg line output file:line:text or file-line-text
    let mut by_file: BTreeMap<String, Vec<(usize, bool, String)>> = BTreeMap::new();
    let mut match_count = 0usize;
    let mut truncated = false;
    for line in raw_lines {
        if line == "--" {
            continue;
        }
        // Try match separator `:` first, then context `-`
        let parsed = parse_rg_line(line);
        let Some((file_raw, line_no, is_match, text)) = parsed else {
            continue;
        };
        if is_match {
            if match_count >= query.max_results {
                truncated = true;
                break;
            }
            match_count += 1;
        } else if truncated {
            continue;
        }
        let f = clean_path(file_raw);
        let entry = by_file.entry(f).or_default();
        if !entry.iter().any(|(ln, _, _)| *ln == line_no) {
            entry.push((line_no, is_match, text.to_string()));
        }
    }

    if by_file.is_empty() {
        return Ok("(no matches)".into());
    }
    let mut blocks = Vec::new();
    for (file, mut entries) in by_file {
        entries.sort_by_key(|(ln, _, _)| *ln);
        let formatted: Vec<String> = entries
            .into_iter()
            .map(|(ln, is_m, txt)| {
                let sep = if is_m { ':' } else { '-' };
                let shown = if txt.chars().count() > 240 {
                    format!("{}...", slice_safe_chars(&txt, 240))
                } else {
                    txt
                };
                format!("  {ln}{sep} {shown}")
            })
            .collect();
        blocks.push(format!("{file}\n{}", formatted.join("\n")));
    }
    let mut out = blocks.join("\n");
    if truncated {
        out.push_str(&format!("\n... [truncated at {match_count} matches]"));
    }
    Ok(out)
}

fn parse_rg_line(line: &str) -> Option<(&str, usize, bool, &str)> {
    // Match lines: path:digits:text
    // Context lines: path-digits-text
    for (sep, is_match) in [(':', true), ('-', false)] {
        // Find `:digits:` or `-digits-`
        let bytes = line.as_bytes();
        let sb = sep as u8;
        let mut i = 0;
        while i < bytes.len() {
            if bytes[i] == sb {
                let mut j = i + 1;
                while j < bytes.len() && bytes[j].is_ascii_digit() {
                    j += 1;
                }
                if j > i + 1 && j < bytes.len() && bytes[j] == sb {
                    if let Ok(ln) = line[i + 1..j].parse::<usize>() {
                        return Some((&line[..i], ln, is_match, &line[j + 1..]));
                    }
                }
            }
            i += 1;
        }
    }
    None
}

fn run_text_or_regex_native(
    query: &SearchQuery,
    search_root: &Path,
    is_file: bool,
) -> Result<String, String> {
    let pat = if query.qtype == "text" {
        regex::escape(&query.pattern)
    } else {
        query.pattern.clone()
    };
    let re = RegexBuilder::new(&pat)
        .case_insensitive(!query.case_sensitive)
        .dot_matches_new_line(query.multiline && query.qtype == "regex")
        .multi_line(true)
        .build()
        .map_err(|e| format!("Invalid regex '{}': {e}", query.pattern))?;

    let glob_re = match query.glob.as_deref().map(|s| s.trim()).filter(|s| !s.is_empty()) {
        Some(g) => Some(compile_glob_filter(g)?),
        None => None,
    };
    let ft_regs: Vec<Regex> = query
        .file_type
        .as_deref()
        .map(resolve_file_type_globs)
        .unwrap_or_default()
        .iter()
        .filter_map(|g| compile_glob_filter(g).ok())
        .collect();

    let files: Vec<(String, PathBuf)> = if is_file {
        vec![(
            search_root
                .file_name()
                .map(|n| n.to_string_lossy().into_owned())
                .unwrap_or_default(),
            search_root.to_path_buf(),
        )]
    } else {
        let filter = |rel: &str| -> bool {
            if let Some(ref gr) = glob_re {
                if !gr.is_match(rel) {
                    return false;
                }
            }
            if !ft_regs.is_empty() && !ft_regs.iter().any(|r| r.is_match(rel)) {
                return false;
            }
            true
        };
        let wr = walk_files(search_root, 8_000, 14, false, Some(&filter));
        wr.files
            .into_iter()
            .map(|e| (e.rel_posix, e.abs_path))
            .collect()
    };

    let mut out_files: Vec<String> = Vec::new();
    let mut out_counts: Vec<String> = Vec::new();
    let mut blocks: Vec<String> = Vec::new();
    let mut total_matches = 0usize;
    let mut truncated = false;

    for (rel, abs) in files {
        let Ok(meta) = fs::metadata(&abs) else { continue };
        if meta.len() > 2 * 1024 * 1024 {
            continue;
        }
        let Ok(raw) = fs::read(&abs) else { continue };
        if is_likely_binary(&raw) {
            continue;
        }
        let text = String::from_utf8_lossy(&raw);
        if query.output_mode == "files_with_matches" {
            if re.is_match(&text) {
                if out_files.len() >= query.max_results {
                    truncated = true;
                    break;
                }
                out_files.push(rel);
            }
            continue;
        }
        if query.output_mode == "count" {
            let c = if query.multiline {
                re.find_iter(&text).count()
            } else {
                text.lines().filter(|l| re.is_match(l)).count()
            };
            if c > 0 {
                if out_counts.len() >= query.max_results {
                    truncated = true;
                    break;
                }
                out_counts.push(format!("{rel}: {c}"));
            }
            continue;
        }

        let lines: Vec<&str> = text.lines().collect();
        let mut matched_lines: HashSet<usize> = HashSet::new();
        if query.multiline {
            for m in re.find_iter(&text) {
                let ln = text[..m.start()].bytes().filter(|&b| b == b'\n').count();
                matched_lines.insert(ln);
            }
        } else {
            for (i, l) in lines.iter().enumerate() {
                if re.is_match(l) {
                    matched_lines.insert(i);
                }
            }
        }
        if matched_lines.is_empty() {
            continue;
        }
        let mut sorted_m: Vec<usize> = matched_lines.iter().copied().collect();
        sorted_m.sort_unstable();
        let mut show: BTreeMap<usize, bool> = BTreeMap::new();
        for idx in sorted_m {
            if total_matches >= query.max_results {
                truncated = true;
                break;
            }
            total_matches += 1;
            show.insert(idx, true);
            if query.context_lines > 0 {
                let from = idx.saturating_sub(query.context_lines);
                let to = (idx + query.context_lines).min(lines.len().saturating_sub(1));
                for c in from..=to {
                    show.entry(c).or_insert(false);
                }
            }
        }
        if !show.is_empty() {
            let formatted: Vec<String> = show
                .into_iter()
                .map(|(idx, is_m)| {
                    let sep = if is_m { ':' } else { '-' };
                    let raw_l = lines.get(idx).copied().unwrap_or("");
                    let shown = if raw_l.chars().count() > 240 {
                        format!("{}...", slice_safe_chars(raw_l, 240))
                    } else {
                        raw_l.to_string()
                    };
                    format!("  {}{sep} {shown}", idx + 1)
                })
                .collect();
            blocks.push(format!("{rel}\n{}", formatted.join("\n")));
        }
        if truncated {
            break;
        }
    }

    match query.output_mode.as_str() {
        "files_with_matches" => {
            if out_files.is_empty() {
                Ok("(no matches)".into())
            } else {
                let mut s = out_files.join("\n");
                if truncated {
                    s.push_str(&format!("\n... [truncated at {} files]", out_files.len()));
                }
                Ok(s)
            }
        }
        "count" => {
            if out_counts.is_empty() {
                Ok("(no matches)".into())
            } else {
                let mut s = out_counts.join("\n");
                if truncated {
                    s.push_str(&format!("\n... [truncated at {} files]", out_counts.len()));
                }
                Ok(s)
            }
        }
        _ => {
            if blocks.is_empty() {
                Ok("(no matches)".into())
            } else {
                let mut s = blocks.join("\n");
                if truncated {
                    s.push_str(&format!("\n... [truncated at {total_matches} matches]"));
                }
                Ok(s)
            }
        }
    }
}

fn execute_single_query(query: &SearchQuery, idx: usize, base_cwd: &Path) -> String {
    let path_note = query
        .path
        .as_deref()
        .filter(|s| !s.is_empty())
        .map(|p| format!(" (in {p})"))
        .unwrap_or_default();
    let header = format!(
        "## Query {} [{}] {}{path_note}",
        idx + 1,
        query.qtype,
        query.pattern
    );

    let run = || -> Result<String, String> {
        if query.pattern.is_empty() {
            return Err("Query 'pattern' must be a non-empty string".into());
        }
        let search_root = match query.path.as_deref().filter(|s| !s.trim().is_empty()) {
            Some(p) => resolve_path(p, Some(base_cwd)),
            None => base_cwd.to_path_buf(),
        };
        let meta = fs::metadata(&search_root).map_err(|_| {
            format!(
                "Path does not exist: {}",
                query
                    .path
                    .as_deref()
                    .unwrap_or(&base_cwd.to_string_lossy())
            )
        })?;
        let is_file = meta.is_file();

        match query.qtype.as_str() {
            "git" => {
                let git_cwd = if is_file {
                    search_root.parent().unwrap_or(&search_root)
                } else {
                    &search_root
                };
                run_git_query(query, git_cwd)
            }
            "glob" => run_glob_query(query, &search_root, is_file),
            "fuzzy" => run_fuzzy_query(query, &search_root, is_file),
            "text" | "regex" => {
                if let Some(rg) = is_rg_available() {
                    run_text_or_regex_rg(rg, query, &search_root, is_file)
                } else {
                    run_text_or_regex_native(query, &search_root, is_file)
                }
            }
            other => Err(format!(
                "Unsupported query type '{other}' (expected text, regex, glob, fuzzy, or git)"
            )),
        }
    };

    match run() {
        Ok(body) => format!("{header}\n{body}"),
        Err(e) => format!("{header}\nERROR: {e}"),
    }
}

pub fn run_batch_search(args: &Map<String, Value>) -> (String, bool) {
    let parsed = parse_maybe_json_array(args.get("queries"));
    let raw_queries = match parsed {
        ParsedArray::Ok(v) => v,
        ParsedArray::CorruptedLiteral(lit) => {
            return (
                format_corrupted_array_error(
                    "Validation failed",
                    "batch_search",
                    &[CorruptedItem {
                        label: "queries".into(),
                        value_desc: describe_value_type(Some(&lit)),
                        expected: "an array of search query objects".into(),
                    }],
                    "fall back to built-in grep_search / find_by_name / run_command.",
                ),
                true,
            );
        }
        ParsedArray::WrongType
            if matches!(args.get("queries"), Some(Value::Bool(_)) | Some(Value::Null)) =>
        {
            return (
                format_corrupted_array_error(
                    "Validation failed",
                    "batch_search",
                    &[CorruptedItem {
                        label: "queries".into(),
                        value_desc: describe_value_type(args.get("queries")),
                        expected: "an array of search query objects".into(),
                    }],
                    "fall back to built-in grep_search / find_by_name / run_command.",
                ),
                true,
            );
        }
        _ => {
            return (
                "Error: 'queries' must be a non-empty array of search queries.".into(),
                true,
            );
        }
    };

    if raw_queries.is_empty() {
        return (
            "Error: 'queries' must be a non-empty array of search queries.".into(),
            true,
        );
    }
    if raw_queries.len() > 20 {
        return (
            "Error: 'queries' supports at most 20 queries per call.".into(),
            true,
        );
    }

    let mut corrupted = Vec::new();
    for (i, item) in raw_queries.iter().enumerate() {
        if !item.is_object() {
            corrupted.push(CorruptedItem {
                label: format!("queries[{i}]"),
                value_desc: describe_value_type(Some(item)),
                expected: "a query object ({ type, pattern, ... })".into(),
            });
        }
    }
    if !corrupted.is_empty() {
        return (
            format_corrupted_array_error(
                "Validation failed",
                "batch_search",
                &corrupted,
                "fall back to built-in grep_search / find_by_name / run_command.",
            ),
            true,
        );
    }

    let base_cwd = match args.get("cwd").and_then(|v| v.as_str()) {
        Some(c) if !c.trim().is_empty() => resolve_path(c, None),
        _ => env::current_dir().unwrap_or_else(|_| PathBuf::from(".")),
    };
    match fs::metadata(&base_cwd) {
        Ok(m) if m.is_dir() => {}
        Ok(_) => return (format!("Error: cwd is not a directory: {}", base_cwd.display()), true),
        Err(_) => return (format!("Error: cwd does not exist: {}", base_cwd.display()), true),
    }

    let max_chars = clamp_int(
        args.get("maxChars"),
        500,
        DEFAULT_INLINE_MAX_BYTES as i64,
        8_500,
    ) as usize;

    let mut queries = Vec::with_capacity(raw_queries.len());
    for item in &raw_queries {
        let o = item.as_object().unwrap();
        let qtype = o
            .get("type")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .trim()
            .to_string();
        let pattern = o
            .get("pattern")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        let path = o.get("path").and_then(|v| v.as_str()).map(|s| s.to_string());
        let glob = o.get("glob").and_then(|v| v.as_str()).map(|s| s.to_string());
        let file_type = o
            .get("fileType")
            .and_then(|v| v.as_str())
            .map(|s| s.to_string());
        let multiline = o.get("multiline").and_then(|v| v.as_bool()).unwrap_or(false);
        let output_mode = o
            .get("outputMode")
            .and_then(|v| v.as_str())
            .unwrap_or("content")
            .to_string();
        let sort_by = o
            .get("sortBy")
            .and_then(|v| v.as_str())
            .unwrap_or("path")
            .to_string();
        let case_sensitive = o
            .get("caseSensitive")
            .and_then(|v| v.as_bool())
            .unwrap_or(true);
        let context_lines = clamp_int(o.get("contextLines"), 0, 5, 0) as usize;
        let max_results = clamp_int(o.get("maxResults"), 1, 200, 40) as usize;
        queries.push(SearchQuery {
            qtype,
            pattern,
            path,
            glob,
            file_type,
            multiline,
            output_mode,
            sort_by,
            case_sensitive,
            context_lines,
            max_results,
        });
    }

    let _ = HashMap::<String, String>::new();
    let _ = relative_posix;

    let base_ref = base_cwd.as_path();
    let sections: Vec<String> = thread::scope(|s| {
        let handles: Vec<_> = queries
            .iter()
            .enumerate()
            .map(|(i, q)| s.spawn(move || execute_single_query(q, i, base_ref)))
            .collect();
        handles
            .into_iter()
            .map(|h| h.join().unwrap_or_else(|_| "ERROR: worker panicked".into()))
            .collect()
    });

    let text = fit_sections_to_byte_budget(&sections, max_chars, DEFAULT_INLINE_MAX_BYTES, "\n\n");
    let text = append_lakshmi_trailer(text, DEFAULT_INLINE_MAX_BYTES);
    (text, false)
}
