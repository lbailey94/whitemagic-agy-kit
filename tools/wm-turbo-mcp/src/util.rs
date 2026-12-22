use regex::Regex;
use serde_json::Value;
use std::collections::{BTreeSet, HashSet};
use std::env;
use std::fs;
use std::io::Read;
use std::os::unix::fs::PermissionsExt;
use std::os::unix::process::CommandExt;
use std::path::{Component, Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Condvar, Mutex, OnceLock};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

pub const DEFAULT_INLINE_MAX_BYTES: usize = 8_800;
pub const MCP_CALL_BUDGET_SEC: usize = 170;
pub const DEFAULT_VITALS_TTL_SECS: u64 = 86_400;
pub const VITALS_GC_INTERVAL_SECS: u64 = 300;
pub const VITALS_GC_MAX_ENTRIES: usize = 512;
pub const VITALS_GC_MAX_DELETES: usize = 128;

static LAST_VITALS_GC_EPOCH: AtomicU64 = AtomicU64::new(0);

pub fn home_dir() -> PathBuf {
    env::var("HOME")
        .or_else(|_| env::var("USERPROFILE"))
        .map(PathBuf::from)
        .unwrap_or_else(|_| PathBuf::from("/tmp"))
}

pub fn expand_home(input: &str) -> String {
    if input == "~" {
        return home_dir().to_string_lossy().into_owned();
    }
    if let Some(rest) = input.strip_prefix("~/").or_else(|| input.strip_prefix("~\\")) {
        return home_dir().join(rest).to_string_lossy().into_owned();
    }
    input.to_string()
}

pub fn normalize_lexically(path: &Path) -> PathBuf {
    let mut out = PathBuf::new();
    for comp in path.components() {
        match comp {
            Component::CurDir => {}
            Component::ParentDir => {
                if !out.pop() {
                    out.push(comp.as_os_str());
                }
            }
            other => out.push(other.as_os_str()),
        }
    }
    if out.as_os_str().is_empty() {
        PathBuf::from(".")
    } else {
        out
    }
}

pub fn resolve_path(input: &str, base_dir: Option<&Path>) -> PathBuf {
    let expanded = expand_home(input.trim());
    let p = Path::new(&expanded);
    if p.is_absolute() {
        normalize_lexically(p)
    } else {
        let root = match base_dir {
            Some(b) => {
                let be = expand_home(&b.to_string_lossy());
                let bp = PathBuf::from(be);
                if bp.is_absolute() {
                    bp
                } else {
                    env::current_dir().unwrap_or_else(|_| PathBuf::from(".")).join(bp)
                }
            }
            None => env::current_dir().unwrap_or_else(|_| PathBuf::from(".")),
        };
        normalize_lexically(&root.join(p))
    }
}

pub fn to_posix_path(p: &Path) -> String {
    p.to_string_lossy().replace('\\', "/")
}

pub fn relative_posix(base: &Path, target: &Path) -> String {
    if let Ok(rel) = target.strip_prefix(base) {
        let s = to_posix_path(rel);
        if !s.is_empty() {
            return s;
        }
    }
    // Compute relative path with .. if needed
    let norm_b = normalize_lexically(base);
    let norm_t = normalize_lexically(target);
    let b_comps: Vec<_> = norm_b.components().collect();
    let t_comps: Vec<_> = norm_t.components().collect();
    let mut common = 0;
    while common < b_comps.len() && common < t_comps.len() && b_comps[common] == t_comps[common] {
        common += 1;
    }
    let mut rel = PathBuf::new();
    for _ in common..b_comps.len() {
        rel.push("..");
    }
    for c in &t_comps[common..] {
        rel.push(c.as_os_str());
    }
    let s = to_posix_path(&rel);
    if s.is_empty() {
        target
            .file_name()
            .map(|n| n.to_string_lossy().into_owned())
            .unwrap_or_else(|| to_posix_path(target))
    } else {
        s
    }
}

pub fn is_likely_binary(buf: &[u8]) -> bool {
    let lim = buf.len().min(8192);
    buf[..lim].contains(&0)
}

pub struct TextFileData {
    pub content: String,
    pub eol: &'static str,
    pub mode: u32,
    pub raw_bytes: Vec<u8>,
}

pub fn read_text_file(path: &Path, max_bytes: usize) -> Result<TextFileData, String> {
    let meta = fs::metadata(path).map_err(|e| format!("{e}: {}", path.display()))?;
    if !meta.is_file() {
        return Err(format!("Not a regular file: {}", path.display()));
    }
    let size = meta.len() as usize;
    if size > max_bytes {
        return Err(format!(
            "File exceeds maximum size ({size} bytes > {max_bytes} bytes): {}",
            path.display()
        ));
    }
    let raw_bytes = fs::read(path).map_err(|e| format!("{e}: {}", path.display()))?;
    if is_likely_binary(&raw_bytes) {
        return Err(format!("Binary file cannot be read as text: {}", path.display()));
    }
    let content = String::from_utf8_lossy(&raw_bytes).into_owned();
    let mut crlf_count = 0usize;
    let mut lf_only_count = 0usize;
    let bytes = content.as_bytes();
    for i in 0..bytes.len() {
        if bytes[i] == b'\n' {
            if i > 0 && bytes[i - 1] == b'\r' {
                crlf_count += 1;
            } else {
                lf_only_count += 1;
            }
        }
    }
    let eol = if crlf_count > lf_only_count { "\r\n" } else { "\n" };
    let mode = meta.permissions().mode() & 0o7777;
    Ok(TextFileData {
        content,
        eol,
        mode,
        raw_bytes,
    })
}

pub fn default_ignore_dirs() -> &'static HashSet<&'static str> {
    static SET: OnceLock<HashSet<&'static str>> = OnceLock::new();
    SET.get_or_init(|| {
        [
            ".git",
            ".hg",
            ".svn",
            "node_modules",
            "dist",
            "build",
            "out",
            "target",
            ".next",
            ".nuxt",
            ".svelte-kit",
            ".cache",
            ".turbo",
            "coverage",
            "__pycache__",
            ".venv",
            "venv",
            ".tox",
            ".pytest_cache",
            ".mypy_cache",
            ".ruff_cache",
            ".gradle",
            ".idea",
            "vendor",
        ]
        .into_iter()
        .collect()
    })
}

fn find_matching_brace(s: &str, open_idx: usize) -> Option<usize> {
    let bytes = s.as_bytes();
    let mut depth = 0usize;
    for (i, &b) in bytes.iter().enumerate().skip(open_idx) {
        if b == b'{' {
            depth += 1;
        } else if b == b'}' {
            depth -= 1;
            if depth == 0 {
                return Some(i);
            }
        }
    }
    None
}

fn split_brace_alternatives(inner: &str) -> Vec<&str> {
    let mut parts = Vec::new();
    let mut depth = 0usize;
    let mut start = 0usize;
    for (i, ch) in inner.char_indices() {
        match ch {
            '{' => depth += 1,
            '}' => depth = depth.saturating_sub(1),
            ',' if depth == 0 => {
                parts.push(&inner[start..i]);
                start = i + 1;
            }
            _ => {}
        }
    }
    parts.push(&inner[start..]);
    parts
}

pub fn glob_to_regex_source(pattern: &str) -> String {
    let trimmed = pattern.trim().replace('\\', "/");
    let normalized = trimmed.strip_prefix("./").unwrap_or(&trimmed);
    let chars: Vec<(usize, char)> = normalized.char_indices().collect();
    let mut out = String::from("^");
    let mut idx = 0usize;
    while idx < chars.len() {
        let (byte_i, ch) = chars[idx];
        match ch {
            '*' => {
                if idx + 1 < chars.len() && chars[idx + 1].1 == '*' {
                    if idx + 2 < chars.len() && chars[idx + 2].1 == '/' {
                        out.push_str("(?:.*/)?");
                        idx += 3;
                    } else {
                        out.push_str(".*");
                        idx += 2;
                    }
                } else {
                    out.push_str("[^/]*");
                    idx += 1;
                }
            }
            '?' => {
                out.push_str("[^/]");
                idx += 1;
            }
            '[' => {
                if let Some(rel_close) = normalized[byte_i + 1..].find(']') {
                    let close_byte = byte_i + 1 + rel_close;
                    let raw_inner = &normalized[byte_i + 1..close_byte];
                    let escaped = raw_inner.replace('\\', "\\\\");
                    if let Some(rest) = escaped.strip_prefix('!') {
                        out.push_str("[^");
                        out.push_str(rest);
                        out.push(']');
                    } else {
                        out.push('[');
                        out.push_str(&escaped);
                        out.push(']');
                    }
                    // Advance idx past close_byte
                    while idx < chars.len() && chars[idx].0 <= close_byte {
                        idx += 1;
                    }
                } else {
                    out.push_str("\\[");
                    idx += 1;
                }
            }
            '{' => {
                if let Some(close_byte) = find_matching_brace(normalized, byte_i) {
                    let inner = &normalized[byte_i + 1..close_byte];
                    let alts = split_brace_alternatives(inner);
                    let sub: Vec<String> = alts
                        .into_iter()
                        .map(|p| {
                            let s = glob_to_regex_source(p);
                            s[1..s.len() - 1].to_string()
                        })
                        .collect();
                    out.push_str("(?:");
                    out.push_str(&sub.join("|"));
                    out.push(')');
                    while idx < chars.len() && chars[idx].0 <= close_byte {
                        idx += 1;
                    }
                } else {
                    out.push_str("\\{");
                    idx += 1;
                }
            }
            '.' | '+' | '^' | '$' | '(' | ')' | '|' | '\\' => {
                out.push('\\');
                out.push(ch);
                idx += 1;
            }
            _ => {
                out.push(ch);
                idx += 1;
            }
        }
    }
    out.push('$');
    out
}

pub fn glob_to_regex(pattern: &str) -> Result<Regex, String> {
    let src = glob_to_regex_source(pattern);
    Regex::new(&src).map_err(|e| format!("Invalid glob pattern '{pattern}': {e}"))
}

pub struct WalkEntry {
    pub rel_posix: String,
    pub abs_path: PathBuf,
    pub mtime: SystemTime,
}

pub struct WalkResult {
    pub files: Vec<WalkEntry>,
    pub truncated: bool,
}

pub fn walk_files(
    root: &Path,
    max_files: usize,
    max_depth: usize,
    include_hidden: bool,
    filter: Option<&dyn Fn(&str) -> bool>,
) -> WalkResult {
    let ignore = default_ignore_dirs();
    let mut files = Vec::new();
    let mut truncated = false;

    fn recurse(
        dir: &Path,
        rel_prefix: &str,
        depth: usize,
        max_files: usize,
        max_depth: usize,
        include_hidden: bool,
        ignore: &HashSet<&str>,
        filter: Option<&dyn Fn(&str) -> bool>,
        files: &mut Vec<WalkEntry>,
        truncated: &mut bool,
    ) {
        if depth > max_depth || *truncated {
            return;
        }
        let Ok(rd) = fs::read_dir(dir) else {
            return;
        };
        let mut entries: Vec<_> = rd.flatten().collect();
        entries.sort_by_key(|e| e.file_name());
        for ent in entries {
            if *truncated {
                return;
            }
            let name_os = ent.file_name();
            let name = name_os.to_string_lossy();
            if !include_hidden && name.starts_with('.') {
                continue;
            }
            let Ok(ft) = ent.file_type() else {
                continue;
            };
            let rel = if rel_prefix.is_empty() {
                name.into_owned()
            } else {
                format!("{rel_prefix}/{name}")
            };
            if ft.is_dir() {
                let base_name = ent.file_name();
                let bn = base_name.to_string_lossy();
                if ignore.contains(bn.as_ref()) {
                    continue;
                }
                recurse(
                    &ent.path(),
                    &rel,
                    depth + 1,
                    max_files,
                    max_depth,
                    include_hidden,
                    ignore,
                    filter,
                    files,
                    truncated,
                );
            } else if ft.is_file() {
                if let Some(f) = filter {
                    if !f(&rel) {
                        continue;
                    }
                }
                if files.len() >= max_files {
                    *truncated = true;
                    return;
                }
                let mtime = ent
                    .metadata()
                    .ok()
                    .and_then(|m| m.modified().ok())
                    .unwrap_or(SystemTime::UNIX_EPOCH);
                files.push(WalkEntry {
                    rel_posix: rel,
                    abs_path: ent.path(),
                    mtime,
                });
            }
        }
    }

    recurse(
        root,
        "",
        0,
        max_files,
        max_depth,
        include_hidden,
        ignore,
        filter,
        &mut files,
        &mut truncated,
    );
    WalkResult { files, truncated }
}

// ---------- Output filtering & water-filling ----------

pub fn strip_ansi(text: &str) -> String {
    static RE: OnceLock<Regex> = OnceLock::new();
    let re = RE.get_or_init(|| {
        Regex::new(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])").unwrap()
    });
    re.replace_all(text, "").into_owned()
}

pub fn normalize_terminal_output(raw: &str) -> String {
    let clean = strip_ansi(raw).replace("\r\n", "\n");
    let lines: Vec<String> = clean
        .split('\n')
        .map(|line| {
            if !line.contains('\r') {
                line.to_string()
            } else {
                line.split('\r')
                    .filter(|p| !p.is_empty())
                    .last()
                    .unwrap_or("")
                    .to_string()
            }
        })
        .collect();
    lines.join("\n").trim_end().to_string()
}

pub fn slice_utf8_bytes(text: &str, max_bytes: usize) -> &str {
    if text.len() <= max_bytes {
        return text;
    }
    let mut end = max_bytes;
    while end > 0 && !text.is_char_boundary(end) {
        end -= 1;
    }
    &text[..end]
}

pub fn slice_safe_chars(text: &str, max_chars: usize) -> &str {
    if max_chars == 0 {
        return "";
    }
    match text.char_indices().nth(max_chars) {
        Some((idx, _)) => &text[..idx],
        None => text,
    }
}

pub fn char_count(text: &str) -> usize {
    text.chars().count()
}

pub fn truncate_with_byte_notice(text: &str, max_bytes: usize) -> String {
    if max_bytes == 0 {
        return String::new();
    }
    let total_bytes = text.len();
    if total_bytes <= max_bytes {
        return text.to_string();
    }
    if max_bytes < 56 {
        if max_bytes <= 3 {
            return slice_utf8_bytes(text, max_bytes).to_string();
        }
        return format!("{}...", slice_utf8_bytes(text, max_bytes - 3));
    }
    let max_notice_bytes = format!("\n... [truncated: showed {total_bytes} of {total_bytes} bytes]").len();
    let cutoff_bytes = max_bytes.saturating_sub(max_notice_bytes);
    let mut slice = slice_utf8_bytes(text, cutoff_bytes);
    if let Some(last_nl) = slice.rfind('\n') {
        if last_nl > 0 && last_nl * 10 > cutoff_bytes * 6 {
            slice = &slice[..last_nl];
        }
    }
    let shown_bytes = slice.len();
    let res = format!("{slice}\n... [truncated: showed {shown_bytes} of {total_bytes} bytes]");
    if res.len() <= max_bytes {
        res
    } else {
        slice_utf8_bytes(&res, max_bytes).to_string()
    }
}

pub fn truncate_with_notice(text: &str, max_chars: usize) -> String {
    if max_chars == 0 {
        return String::new();
    }
    let total_chars = char_count(text);
    if total_chars <= max_chars {
        return text.to_string();
    }
    if max_chars < 48 {
        if max_chars <= 3 {
            return slice_safe_chars(text, max_chars).to_string();
        }
        return format!("{}...", slice_safe_chars(text, max_chars - 3));
    }
    let max_notice_len = format!("\n... [truncated: showed {total_chars} of {total_chars} chars]").len();
    let cutoff = max_chars.saturating_sub(max_notice_len);
    let mut slice = slice_safe_chars(text, cutoff);
    if let Some(last_nl) = slice.rfind('\n') {
        if char_count(&slice[..last_nl]) * 10 > cutoff * 6 {
            slice = &slice[..last_nl];
        }
    }
    let shown = char_count(slice);
    let res = format!("{slice}\n... [truncated: showed {shown} of {total_chars} chars]");
    if char_count(&res) <= max_chars {
        res
    } else {
        slice_safe_chars(&res, max_chars).to_string()
    }
}

pub fn fit_sections_to_budget(sections: &[String], max_chars: usize, separator: &str) -> String {
    if sections.is_empty() || max_chars == 0 {
        return String::new();
    }
    let joined = sections.join(separator);
    if char_count(&joined) <= max_chars {
        return joined;
    }
    let sep_total = char_count(separator) * sections.len().saturating_sub(1);
    if sep_total >= max_chars {
        return truncate_with_notice(&joined, max_chars);
    }
    let mut remaining = max_chars - sep_total;
    let mut budgets = vec![0usize; sections.len()];
    let mut order: Vec<(usize, usize)> = sections
        .iter()
        .enumerate()
        .map(|(i, s)| (i, char_count(s)))
        .collect();
    order.sort_by_key(|&(_, len)| len);

    for i in 0..order.len() {
        let rem_cnt = order.len() - i;
        let share = remaining / rem_cnt;
        let (idx, len) = order[i];
        if len <= share {
            budgets[idx] = len;
            remaining -= len;
        } else {
            for j in i..order.len() {
                let rem = order.len() - j;
                let alloc = remaining / rem;
                budgets[order[j].0] = alloc;
                remaining -= alloc;
            }
            break;
        }
    }
    let fitted: Vec<String> = sections
        .iter()
        .enumerate()
        .map(|(i, s)| truncate_with_notice(s, budgets[i]))
        .collect();
    let out = fitted.join(separator);
    if char_count(&out) <= max_chars {
        out
    } else {
        truncate_with_notice(&out, max_chars)
    }
}

pub fn fit_sections_to_byte_budget(
    sections: &[String],
    max_chars: usize,
    max_bytes: usize,
    separator: &str,
) -> String {
    let char_fitted = fit_sections_to_budget(sections, max_chars, separator);
    if max_bytes == 0 {
        return String::new();
    }
    if char_fitted.len() <= max_bytes {
        return char_fitted;
    }
    let sep_bytes = separator.len() * sections.len().saturating_sub(1);
    if sep_bytes >= max_bytes {
        return truncate_with_byte_notice(&char_fitted, max_bytes);
    }
    let mut remaining = max_bytes - sep_bytes;
    let mut budgets = vec![0usize; sections.len()];
    let mut order: Vec<(usize, usize)> = sections
        .iter()
        .enumerate()
        .map(|(i, s)| (i, s.len()))
        .collect();
    order.sort_by_key(|&(_, len)| len);
    for i in 0..order.len() {
        let rem_cnt = order.len() - i;
        let share = remaining / rem_cnt;
        let (idx, len) = order[i];
        if len <= share {
            budgets[idx] = len;
            remaining -= len;
        } else {
            for j in i..order.len() {
                let rem = order.len() - j;
                let alloc = remaining / rem;
                budgets[order[j].0] = alloc;
                remaining -= alloc;
            }
            break;
        }
    }
    let fitted: Vec<String> = sections
        .iter()
        .enumerate()
        .map(|(i, s)| truncate_with_byte_notice(s, budgets[i]))
        .collect();
    let mut out = fitted.join(separator);
    if char_count(&out) > max_chars {
        out = truncate_with_notice(&out, max_chars);
    }
    if out.len() <= max_bytes {
        out
    } else {
        truncate_with_byte_notice(&out, max_bytes)
    }
}

fn is_failure_noise_line(line: &str) -> bool {
    static ALWAYS_NOISE: OnceLock<Vec<Regex>> = OnceLock::new();
    static JSON_INFO: OnceLock<Vec<Regex>> = OnceLock::new();
    static JSON_ERR: OnceLock<Regex> = OnceLock::new();
    let always = ALWAYS_NOISE.get_or_init(|| {
        vec![
            Regex::new(r"(?i)^\[ERROR\]\s*(?:To see the full stack trace|Re-run Maven using the -X|For more information about the errors|\[Help \d+\]|->\s*\[Help \d+\])").unwrap(),
            Regex::new(r"^\(node:\d+\)\s*ExperimentalWarning:").unwrap(),
            Regex::new(r"^\(Use `node --trace-warnings").unwrap(),
        ]
    });
    if always.iter().any(|r| r.is_match(line)) {
        return true;
    }
    let ji = JSON_INFO.get_or_init(|| {
        vec![
            Regex::new(r#"^\s*\{"level":(?:10|20|30)\b"#).unwrap(),
            Regex::new(r#"(?i)^\s*\{[^}]*"level"\s*:\s*"(?:trace|debug|info)""#).unwrap(),
        ]
    });
    let je = JSON_ERR.get_or_init(|| {
        Regex::new(r#"(?i)"statusCode"\s*:\s*5\d\d|\b(?:error|exception|failed|fatal)\b"#).unwrap()
    });
    if ji.iter().any(|r| r.is_match(line)) {
        return !je.is_match(line);
    }
    false
}

pub fn format_compact_command_output(
    stdout: &str,
    stderr: &str,
    exit_code: Option<i32>,
    timed_out: bool,
    error: Option<&str>,
    max_chars: usize,
) -> String {
    static ERROR_RE: OnceLock<Regex> = OnceLock::new();
    static ROOT_CAUSE_RE: OnceLock<Regex> = OnceLock::new();
    static SUMMARY_RE: OnceLock<Regex> = OnceLock::new();

    let out = normalize_terminal_output(stdout);
    let err = normalize_terminal_output(stderr);
    let combined = match (out.is_empty(), err.is_empty()) {
        (true, true) => String::new(),
        (false, true) => out,
        (true, false) => err,
        (false, false) => format!("{out}\n{err}"),
    };

    if let Some(e) = error {
        return truncate_with_notice(&format!("spawn error: {e}"), max_chars);
    }
    if timed_out {
        let lines: Vec<&str> = combined.split('\n').collect();
        let tail = if combined.is_empty() {
            String::new()
        } else {
            let start = lines.len().saturating_sub(20);
            lines[start..].join("\n")
        };
        let msg = if tail.is_empty() {
            "TIMED OUT (no output)".to_string()
        } else {
            format!("TIMED OUT\n{tail}")
        };
        return truncate_with_notice(&msg, max_chars);
    }
    if exit_code == Some(0) {
        if combined.is_empty() {
            return "OK".to_string();
        }
        let summary_re = SUMMARY_RE.get_or_init(|| {
            Regex::new(r"(?i)\b(passed|tests?|specs?|suites?|ok|warnings?|errors?|built in|compiled|done in|finished)\b").unwrap()
        });
        let lines: Vec<&str> = combined
            .split('\n')
            .map(|l| l.trim())
            .filter(|l| !l.is_empty())
            .collect();
        let sum_lines: Vec<&str> = lines
            .iter()
            .copied()
            .filter(|l| summary_re.is_match(l))
            .collect();
        let picked: Vec<&str> = if !sum_lines.is_empty() {
            sum_lines[sum_lines.len().saturating_sub(2)..].to_vec()
        } else if lines.len() <= 2 {
            lines
        } else {
            vec![lines[lines.len() - 1]]
        };
        return truncate_with_notice(&picked.join(" | "), max_chars.min(320));
    }

    let raw_lines: Vec<&str> = combined.split('\n').collect();
    let filtered: Vec<&str> = raw_lines
        .iter()
        .copied()
        .filter(|l| !is_failure_noise_line(l))
        .collect();
    let lines = if filtered.is_empty() { raw_lines } else { filtered };
    let cleaned = lines.join("\n");
    if char_count(&cleaned) <= max_chars {
        return if cleaned.is_empty() {
            format!(
                "Exited with code {}",
                exit_code.map(|c| c.to_string()).unwrap_or_else(|| "unknown".into())
            )
        } else {
            cleaned
        };
    }

    let root_re = ROOT_CAUSE_RE.get_or_init(|| {
        Regex::new(r"(?i)(?:^\s*(?:description|action):|caused by:|application failed to start|⎯+\s*failed tests|compilation error)").unwrap()
    });
    let err_re = ERROR_RE.get_or_init(|| {
        Regex::new(r"(?i)(?:\berr!|\b(?:error|fail|failed|failing|exception|traceback|panic|fatal|assertion|syntaxerror|typeerror|referenceerror|zoderror|validationerror|ts\d{4}|e\d{4}|cannot find|not found|unexpected|undefined)\b|caused by:|application failed to start|compilation error|<<<\s*(?:failure|error)|找不到符号|符号:|位置:)").unwrap()
    });

    let mut keep = BTreeSet::new();
    for (i, line) in lines.iter().enumerate() {
        if root_re.is_match(line) {
            let from = i.saturating_sub(1);
            let to = (i + 8).min(lines.len().saturating_sub(1));
            for j in from..=to {
                keep.insert(j);
            }
        } else if err_re.is_match(line) {
            let from = i.saturating_sub(1);
            let to = (i + 3).min(lines.len().saturating_sub(1));
            for j in from..=to {
                keep.insert(j);
            }
        }
    }
    let tail_start = lines.len().saturating_sub(12);
    for i in tail_start..lines.len() {
        keep.insert(i);
    }

    let mut out_lines = Vec::new();
    let mut prev: Option<usize> = None;
    for idx in keep {
        if let Some(p) = prev {
            if idx > p + 1 {
                out_lines.push(format!("... ({} lines omitted) ...", idx - p - 1));
            }
        }
        out_lines.push(lines[idx].to_string());
        prev = Some(idx);
    }
    truncate_with_notice(&out_lines.join("\n"), max_chars)
}

// ---------- Argument validation ----------

pub fn describe_value_type(v: Option<&Value>) -> String {
    match v {
        None => "undefined".into(),
        Some(Value::Null) => "null".into(),
        Some(Value::Bool(b)) => format!("boolean ({b})"),
        Some(Value::Number(n)) => format!("number ({n})"),
        Some(Value::String(s)) => format!("string (len={})", s.chars().count()),
        Some(Value::Array(a)) => format!("array (len={})", a.len()),
        Some(Value::Object(_)) => "object".into(),
    }
}

pub enum ParsedArray {
    Ok(Vec<Value>),
    CorruptedLiteral(Value),
    Missing,
    InvalidJson(String),
    WrongType,
}

pub fn parse_maybe_json_array(v: Option<&Value>) -> ParsedArray {
    match v {
        None => ParsedArray::Missing,
        Some(Value::Array(a)) => ParsedArray::Ok(a.clone()),
        Some(Value::String(s)) => {
            let trimmed = s.trim();
            if trimmed.is_empty() {
                return ParsedArray::WrongType;
            }
            match serde_json::from_str::<Value>(trimmed) {
                Ok(Value::Array(a)) => ParsedArray::Ok(a),
                Ok(v @ Value::Null) | Ok(v @ Value::Bool(_)) => ParsedArray::CorruptedLiteral(v),
                Ok(other) => ParsedArray::InvalidJson(format!(
                    "decoded to {} instead of a JSON array",
                    describe_value_type(Some(&other))
                )),
                Err(e) => ParsedArray::InvalidJson(e.to_string()),
            }
        }
        Some(_) => ParsedArray::WrongType,
    }
}

pub struct CorruptedItem {
    pub label: String,
    pub value_desc: String,
    pub expected: String,
}

pub fn format_corrupted_array_error(
    header: &str,
    tool_name: &str,
    items: &[CorruptedItem],
    fallback_advice: &str,
) -> String {
    let mut details: Vec<String> = items
        .iter()
        .take(8)
        .map(|it| format!("- {}: received {} instead of {}", it.label, it.value_desc, it.expected))
        .collect();
    if items.len() > 8 {
        details.push(format!("- ... (+{} more corrupted entries)", items.len() - 8));
    }
    let mut lines = vec![format!(
        "{header}: nested argument serialization corruption detected in call_mcp_tool."
    )];
    lines.extend(details);
    lines.push(String::new());
    lines.push(format!(
        "Hint: untyped call_mcp_tool Arguments can occasionally collapse nested objects/arrays into booleans, null, or an empty array. Do NOT retry the same {tool_name} payload — {fallback_advice}"
    ));
    lines.join("\n")
}

pub fn clamp_int(v: Option<&Value>, min: i64, max: i64, fallback: i64) -> i64 {
    let n = match v {
        Some(Value::Number(num)) => num.as_i64().or_else(|| num.as_f64().map(|f| f as i64)),
        Some(Value::String(s)) => {
            let t = s.trim();
            if t.is_empty() {
                None
            } else {
                t.parse::<f64>().ok().filter(|f| f.is_finite()).map(|f| f as i64)
            }
        }
        _ => None,
    };
    match n {
        Some(x) => x.clamp(min, max),
        None => fallback,
    }
}

// ---------- Process execution with timeout & output cap ----------

pub struct ExecResult {
    pub stdout: String,
    pub stderr: String,
    pub exit_code: Option<i32>,
    pub timed_out: bool,
    pub duration_ms: u64,
    pub error: Option<String>,
}

fn spawn_pipe_reader<R: Read + Send + 'static>(
    pipe: Option<R>,
    cap: usize,
    dst: Arc<Mutex<Vec<u8>>>,
    done: Arc<(Mutex<usize>, Condvar)>,
) {
    let Some(mut reader) = pipe else {
        if let Ok(mut cnt) = done.0.lock() {
            *cnt += 1;
            done.1.notify_all();
        }
        return;
    };
    thread::spawn(move || {
        let mut buf = [0u8; 8192];
        loop {
            match reader.read(&mut buf) {
                Ok(0) => break,
                Ok(n) => {
                    if let Ok(mut out) = dst.lock() {
                        if out.len() < cap {
                            let take = (cap - out.len()).min(n);
                            out.extend_from_slice(&buf[..take]);
                        }
                    }
                }
                Err(_) => break,
            }
        }
        if let Ok(mut cnt) = done.0.lock() {
            *cnt += 1;
            done.1.notify_all();
        }
    });
}

fn kill_process_group(pid: u32) {
    unsafe extern "C" {
        fn kill(pid: i32, sig: i32) -> i32;
    }
    const SIGKILL: i32 = 9;
    if pid > 0 && pid <= i32::MAX as u32 {
        unsafe {
            let _ = kill(-(pid as i32), SIGKILL);
        }
    }
}

pub fn exec_binary(
    bin: &str,
    args: &[String],
    cwd: &Path,
    timeout_ms: u64,
    max_output_bytes: usize,
    extra_env: Option<&[(String, String)]>,
) -> ExecResult {
    let t0 = Instant::now();
    let mut cmd = Command::new(bin);
    cmd.args(args)
        .current_dir(cwd)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    // Spawn into a dedicated process group so timeout kills the entire subtree
    // (including grandchildren holding stdout/stderr pipes open).
    cmd.process_group(0);
    if let Some(envs) = extra_env {
        for (k, v) in envs {
            cmd.env(k, v);
        }
    }
    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => {
            return ExecResult {
                stdout: String::new(),
                stderr: String::new(),
                exit_code: None,
                timed_out: false,
                duration_ms: t0.elapsed().as_millis() as u64,
                error: Some(e.to_string()),
            };
        }
    };

    let stdout_pipe = child.stdout.take();
    let stderr_pipe = child.stderr.take();
    let cap = max_output_bytes.max(1024);

    let out_buf = Arc::new(Mutex::new(Vec::new()));
    let err_buf = Arc::new(Mutex::new(Vec::new()));
    let done = Arc::new((Mutex::new(0usize), Condvar::new()));

    spawn_pipe_reader(stdout_pipe, cap, Arc::clone(&out_buf), Arc::clone(&done));
    spawn_pipe_reader(stderr_pipe, cap, Arc::clone(&err_buf), Arc::clone(&done));

    let eff_timeout = Duration::from_millis(timeout_ms.max(100));
    let mut timed_out = false;
    let mut exit_code = None;
    let mut poll_us: u64 = 100;
    loop {
        match child.try_wait() {
            Ok(Some(st)) => {
                exit_code = st.code();
                break;
            }
            Ok(None) => {
                if t0.elapsed() >= eff_timeout {
                    timed_out = true;
                    kill_process_group(child.id());
                    let _ = child.kill();
                    let _ = child.wait();
                    break;
                }
                thread::sleep(Duration::from_micros(poll_us));
                poll_us = (poll_us * 2).min(10_000);
            }
            Err(_) => break,
        }
    }

    // Drain stdio briefly (300ms) after child exit/kill; do not block forever if a
    // detached grandchild (setsid, nohup, &) inherited stdout/stderr pipes.
    if let Ok(guard) = done.0.lock() {
        let _ = done
            .1
            .wait_timeout_while(guard, Duration::from_millis(300), |cnt| *cnt < 2);
    }

    let out_bytes = out_buf.lock().map(|g| g.clone()).unwrap_or_default();
    let err_bytes = err_buf.lock().map(|g| g.clone()).unwrap_or_default();

    ExecResult {
        stdout: String::from_utf8_lossy(&out_bytes).into_owned(),
        stderr: String::from_utf8_lossy(&err_bytes).into_owned(),
        exit_code,
        timed_out,
        duration_ms: t0.elapsed().as_millis() as u64,
        error: None,
    }
}

pub fn shell_binary() -> String {
    if Path::new("/bin/bash").is_file() {
        "/bin/bash".to_string()
    } else {
        env::var("SHELL")
            .ok()
            .filter(|s| Path::new(s).is_file())
            .unwrap_or_else(|| "/bin/sh".to_string())
    }
}

pub fn run_shell_command(command: &str, cwd: &Path, timeout_ms: u64) -> ExecResult {
    let bin = shell_binary();
    exec_binary(
        &bin,
        &["-c".to_string(), command.to_string()],
        cwd,
        timeout_ms,
        512 * 1024,
        None,
    )
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SandboxKind {
    WmSandbox,
    MandalaSandbox,
}

fn env_flag_true(name: &str) -> bool {
    env::var(name)
        .map(|v| matches!(v.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes"))
        .unwrap_or(false)
}

pub fn verify_wm_sandbox_abi8(bin: &Path) -> Result<u64, String> {
    let out = std::process::Command::new(bin)
        .arg("--probe")
        .output()
        .map_err(|e| {
            format!(
                "Error: confined=true failed to probe wm-sandbox '{}': {e} (fail-closed).",
                bin.display()
            )
        })?;
    if !out.status.success() {
        let stderr = String::from_utf8_lossy(&out.stderr);
        return Err(format!(
            "Error: confined=true wm-sandbox --probe failed (exit {:?}): {} (fail-closed).",
            out.status.code(),
            stderr.trim()
        ));
    }
    let val: serde_json::Value = serde_json::from_slice(&out.stdout).map_err(|e| {
        format!(
            "Error: confined=true wm-sandbox --probe returned invalid JSON: {e} (fail-closed)."
        )
    })?;
    let supported = val
        .get("landlock_supported")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    let abi = val
        .get("kernel_landlock_abi")
        .and_then(|v| v.as_u64())
        .unwrap_or(0);
    if !supported || abi < 8 {
        return Err(format!(
            "Error: confined=true requires wm-sandbox Landlock ABI >= 8 (got supported={supported}, abi={abi}) (fail-closed)."
        ));
    }
    Ok(abi)
}

pub fn find_sandbox_runner() -> Result<(PathBuf, SandboxKind), String> {
    let allow_legacy_abi = env_flag_true("WM_SANDBOX_ALLOW_LEGACY_ABI");
    let allow_fallback = env_flag_true("WM_SANDBOX_ALLOW_FALLBACK");

    if let Ok(explicit) = env::var("WM_SANDBOX_BIN") {
        let trimmed = explicit.trim();
        if trimmed.is_empty() {
            return Err(
                "Error: confined=true requires a valid sandbox binary, but WM_SANDBOX_BIN is empty (fail-closed)."
                    .into(),
            );
        }
        let p = PathBuf::from(trimmed);
        if p.is_file() {
            if let Ok(m) = fs::metadata(&p) {
                if m.permissions().mode() & 0o111 != 0 {
                    let is_mandala = p
                        .file_name()
                        .and_then(|n| n.to_str())
                        .map(|n| n.contains("mandala"))
                        .unwrap_or(false);
                    if is_mandala {
                        return Ok((p, SandboxKind::MandalaSandbox));
                    }
                    if !allow_legacy_abi {
                        verify_wm_sandbox_abi8(&p)?;
                    }
                    return Ok((p, SandboxKind::WmSandbox));
                }
            }
        }
        return Err(format!(
            "Error: confined=true requires an executable sandbox binary, but WM_SANDBOX_BIN='{}' is missing or not executable (fail-closed).",
            p.display()
        ));
    }
    if let Some(p) = find_executable("wm-sandbox", None) {
        if allow_legacy_abi {
            return Ok((p, SandboxKind::WmSandbox));
        }
        match verify_wm_sandbox_abi8(&p) {
            Ok(_) => return Ok((p, SandboxKind::WmSandbox)),
            Err(err) => {
                if allow_fallback {
                    if let Some(m) = find_executable("mandala-sandbox", None) {
                        return Ok((m, SandboxKind::MandalaSandbox));
                    }
                }
                return Err(err);
            }
        }
    }
    if allow_fallback {
        if let Some(p) = find_executable("mandala-sandbox", None) {
            return Ok((p, SandboxKind::MandalaSandbox));
        }
    }
    Err(
        "Error: confined=true requested, but 'wm-sandbox' (Landlock ABI >= 8) executable was not found (fail-closed)."
            .into(),
    )
}

pub fn run_shell_command_confined(
    command: &str,
    cwd: &Path,
    timeout_ms: u64,
    sandbox_bin: &Path,
    kind: SandboxKind,
) -> ExecResult {
    let sh = shell_binary();
    let cwd_str = cwd.to_string_lossy().into_owned();
    let args = match kind {
        SandboxKind::WmSandbox => {
            let envelope = serde_json::json!({
                "schema": "wm-sandbox-exec-v1",
                "program": sh,
                "args": ["-c", command],
                "net": false,
                "workspace": cwd_str,
                "rw": true,
            });
            vec!["--exec".to_string(), envelope.to_string()]
        }
        SandboxKind::MandalaSandbox => {
            let wrapped_cmd = format!("cd /workspace && {command}");
            let envelope = serde_json::json!({
                "schema": "wm-sandbox-exec-v1",
                "program": sh,
                "args": ["-c", wrapped_cmd],
                "net": false,
                "workspace": cwd_str,
                "rw": true,
            });
            vec!["--exec".to_string(), envelope.to_string()]
        }
    };
    exec_binary(
        &sandbox_bin.to_string_lossy(),
        &args,
        cwd,
        timeout_ms,
        512 * 1024,
        None,
    )
}

pub fn find_executable(name: &str, env_override: Option<&str>) -> Option<PathBuf> {
    if let Some(ev) = env_override {
        if let Ok(explicit) = env::var(ev) {
            let trimmed = explicit.trim();
            if trimmed.is_empty() {
                return None;
            }
            let p = PathBuf::from(trimmed);
            if p.is_file() {
                if let Ok(m) = fs::metadata(&p) {
                    if m.permissions().mode() & 0o111 != 0 {
                        return Some(p);
                    }
                }
            }
            return None;
        }
    }
    let mut cands = vec![home_dir().join(".local/bin").join(name)];
    if let Ok(path_env) = env::var("PATH") {
        for dir in path_env.split(':') {
            if !dir.is_empty() {
                cands.push(PathBuf::from(dir).join(name));
            }
        }
    }
    for cand in cands {
        if cand.is_file() {
            if let Ok(m) = fs::metadata(&cand) {
                if m.permissions().mode() & 0o111 != 0 {
                    return Some(cand);
                }
            }
        }
    }
    None
}

pub fn sanitize_conv_id(conv_id: &str) -> String {
    conv_id
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || *c == '_' || *c == '-')
        .take(20)
        .collect()
}

pub fn resolve_env_conv_id() -> Option<String> {
    for key in [
        "WM_CONVERSATION_ID",
        "AGY_CONVERSATION_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
    ] {
        if let Ok(val) = env::var(key) {
            let trimmed = val.trim();
            if !trimmed.is_empty() {
                return Some(trimmed.to_string());
            }
        }
    }
    None
}

fn read_fresh_vitals_json(vitals_path: &Path, now_epoch: u64) -> Option<Value> {
    let raw = fs::read_to_string(vitals_path).ok()?;
    let v: Value = serde_json::from_str(&raw).ok()?;
    let ts_epoch = v.get("ts_epoch").and_then(|x| x.as_u64())?;
    let elapsed = now_epoch.saturating_sub(ts_epoch);
    if elapsed >= 120 {
        return None;
    }
    Some(v)
}

fn format_lakshmi_trailer_from_value(v: &Value, now_epoch: u64) -> Option<String> {
    let ts_epoch = v.get("ts_epoch").and_then(|x| x.as_u64())?;
    let elapsed = now_epoch.saturating_sub(ts_epoch);
    if elapsed >= 120 {
        return None;
    }
    let regime = v.get("regime").and_then(|x| x.as_str())?;
    if regime != "stressed" && regime != "critical" {
        return None;
    }
    let ctx_tok = v.get("ctx_tok").and_then(|x| x.as_u64()).unwrap_or(0);
    let ctx_k = (ctx_tok + 500) / 1000;
    let hit = v
        .get("cache_hit_pct")
        .and_then(|x| x.as_f64())
        .map(|f| (f + 0.5).floor().max(0.0) as u64)
        .unwrap_or(0);
    let ttl_raw = v
        .get("ttl_remaining_sec")
        .and_then(|x| x.as_u64())
        .unwrap_or(0);
    let ttl = ttl_raw.saturating_sub(elapsed);
    let default_act = if regime == "critical" {
        "COMPACT_OR_RESET_NOW"
    } else {
        "WRAP_AND_HANDOFF"
    };
    let action = v
        .get("recommended_action")
        .and_then(|x| x.as_str())
        .filter(|s| !s.is_empty())
        .unwrap_or(default_act);
    Some(format!(
        "\n[lakshmi:{regime} ctx={ctx_k}k hit={hit}% ttl={ttl}s action={action}]"
    ))
}

pub fn lakshmi_suffix_trailer_from_path(vitals_path: &Path, now_epoch: u64) -> Option<String> {
    let v = read_fresh_vitals_json(vitals_path, now_epoch)?;
    format_lakshmi_trailer_from_value(&v, now_epoch)
}

pub fn lakshmi_suffix_trailer_in_dir(
    dir: &Path,
    conv_id: Option<&str>,
    now_epoch: u64,
) -> Option<String> {
    let san = conv_id.map(sanitize_conv_id).unwrap_or_default();
    if !san.is_empty() {
        let per_conv = dir.join(format!("vitals_{san}.json"));
        if let Some(v) = read_fresh_vitals_json(&per_conv, now_epoch) {
            return format_lakshmi_trailer_from_value(&v, now_epoch);
        }
        let global = dir.join("vitals.json");
        let v = read_fresh_vitals_json(&global, now_epoch)?;
        if let Some(g_cid) = v
            .get("conv_id")
            .or_else(|| v.get("conversation_id"))
            .and_then(|x| x.as_str())
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            let g_san = sanitize_conv_id(g_cid);
            if !g_san.is_empty() && g_san != san {
                return None;
            }
        }
        return format_lakshmi_trailer_from_value(&v, now_epoch);
    }

    // Unknown conv_id: if >= 2 distinct fresh vitals_*.json sibling files exist,
    // global vitals.json is ambiguous across tabs — suppress to prevent false bleed.
    if let Ok(entries) = fs::read_dir(dir) {
        let mut fresh_tabs = HashSet::new();
        for ent in entries.flatten() {
            let p = ent.path();
            let Some(fname) = p.file_name().and_then(|s| s.to_str()) else {
                continue;
            };
            if fname.starts_with("vitals_") && fname.ends_with(".json") && fname.len() > "vitals_.json".len() {
                if read_fresh_vitals_json(&p, now_epoch).is_some() {
                    fresh_tabs.insert(fname.to_string());
                    if fresh_tabs.len() >= 2 {
                        return None;
                    }
                }
            }
        }
    }

    lakshmi_suffix_trailer_from_path(&dir.join("vitals.json"), now_epoch)
}

pub fn resolve_vitals_ttl_secs() -> Option<u64> {
    match env::var("WM_VITALS_TTL_SECS") {
        Ok(raw) => {
            let trimmed = raw.trim();
            if trimmed.is_empty() {
                return Some(DEFAULT_VITALS_TTL_SECS);
            }
            if matches!(trimmed.to_ascii_lowercase().as_str(), "0" | "off" | "false") {
                return None;
            }
            Some(trimmed.parse::<u64>().unwrap_or(DEFAULT_VITALS_TTL_SECS))
        }
        Err(_) => Some(DEFAULT_VITALS_TTL_SECS),
    }
}

fn is_per_conv_vitals_filename(fname: &str) -> bool {
    fname.starts_with("vitals_") && fname.ends_with(".json") && fname.len() > "vitals_.json".len()
}

fn extract_vitals_ts_and_conv(path: &Path) -> Option<(Option<u64>, Option<String>)> {
    let raw = match fs::read_to_string(path) {
        Ok(s) => s,
        Err(_) => return None,
    };
    let Ok(v) = serde_json::from_str::<Value>(&raw) else {
        return Some((None, None));
    };
    let ts_epoch = v
        .get("ts_epoch")
        .and_then(|x| x.as_u64().or_else(|| x.as_f64().map(|f| f.max(0.0) as u64)));
    let conv_id = v
        .get("conv_id")
        .or_else(|| v.get("conversation_id"))
        .and_then(|x| x.as_str())
        .map(sanitize_conv_id)
        .filter(|s| !s.is_empty());
    Some((ts_epoch, conv_id))
}

fn vitals_file_age_secs(path: &Path, parsed_ts: Option<u64>, now_epoch: u64) -> Option<u64> {
    if let Some(ts) = parsed_ts {
        if ts > 0 {
            return Some(now_epoch.saturating_sub(ts));
        }
    }
    let meta = fs::metadata(path).ok()?;
    let modified = meta.modified().ok()?;
    let mtime_epoch = modified.duration_since(UNIX_EPOCH).ok()?.as_secs();
    if mtime_epoch > 0 {
        Some(now_epoch.saturating_sub(mtime_epoch))
    } else {
        None
    }
}

/// Bounded, fail-safe TTL garbage collection for stale per-conversation `vitals_<cid>.json` files.
/// Never deletes global `vitals.json`, active session's `vitals_<active>.json`, or files younger than `ttl_secs`.
pub fn gc_stale_vitals_in_dir(
    dir: &Path,
    active_conv_id: Option<&str>,
    now_epoch: u64,
    ttl_secs: u64,
) -> usize {
    if ttl_secs == 0 {
        return 0;
    }
    let active_san = active_conv_id
        .map(sanitize_conv_id)
        .filter(|s| !s.is_empty());
    let active_fname = active_san.as_ref().map(|s| format!("vitals_{s}.json"));
    let Ok(entries) = fs::read_dir(dir) else {
        return 0;
    };

    let mut inspected = 0usize;
    let mut removed = 0usize;
    for ent in entries.flatten() {
        if inspected >= VITALS_GC_MAX_ENTRIES || removed >= VITALS_GC_MAX_DELETES {
            break;
        }
        inspected += 1;
        let Ok(ft) = ent.file_type() else {
            continue;
        };
        if !ft.is_file() {
            continue;
        }
        let p = ent.path();
        let Some(fname) = p.file_name().and_then(|s| s.to_str()) else {
            continue;
        };
        if !is_per_conv_vitals_filename(fname) {
            continue;
        }
        if active_fname.as_deref() == Some(fname) {
            continue;
        }

        // Best-effort read; if another worker deleted the file concurrently (ENOENT), skip quietly.
        let Some((parsed_ts, file_conv_san)) = extract_vitals_ts_and_conv(&p) else {
            continue;
        };
        if let (Some(a_san), Some(f_san)) = (active_san.as_deref(), file_conv_san.as_deref()) {
            if a_san == f_san {
                continue;
            }
        }

        let Some(age) = vitals_file_age_secs(&p, parsed_ts, now_epoch) else {
            continue;
        };
        if age >= ttl_secs {
            if fs::remove_file(&p).is_ok() {
                removed += 1;
            }
        }
    }
    removed
}

/// Rate-limited wrapper around `gc_stale_vitals_in_dir` using `gate` to avoid scanning on every hot-path call.
pub fn maybe_gc_stale_vitals_with_gate(
    dir: &Path,
    active_conv_id: Option<&str>,
    now_epoch: u64,
    ttl_secs: u64,
    gate: &AtomicU64,
) -> usize {
    let last = gate.load(Ordering::Relaxed);
    if last != 0 && now_epoch.saturating_sub(last) < VITALS_GC_INTERVAL_SECS {
        return 0;
    }
    if gate
        .compare_exchange(last, now_epoch.max(1), Ordering::AcqRel, Ordering::Relaxed)
        .is_err()
    {
        return 0;
    }
    gc_stale_vitals_in_dir(dir, active_conv_id, now_epoch, ttl_secs)
}

pub fn lakshmi_suffix_trailer() -> Option<String> {
    if env::var("WM_AGY_BENCH_VANILLA").ok().as_deref() == Some("1")
        || env::var("WM_LAKSHMI_TRAILER_OFF").ok().as_deref() == Some("1")
    {
        return None;
    }
    let dir = env::var("WM_HANDOFF_CACHE_DIR")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| home_dir().join(".cache/wm-handoff"));
    let now_epoch = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .ok()?
        .as_secs();
    let conv_id = resolve_env_conv_id();
    if let Some(ttl_secs) = resolve_vitals_ttl_secs() {
        maybe_gc_stale_vitals_with_gate(
            &dir,
            conv_id.as_deref(),
            now_epoch,
            ttl_secs,
            &LAST_VITALS_GC_EPOCH,
        );
    }
    lakshmi_suffix_trailer_in_dir(&dir, conv_id.as_deref(), now_epoch)
}

pub fn append_trailer_capped(text: String, trailer: &str, max_bytes: usize) -> String {
    if trailer.is_empty() || max_bytes <= trailer.len() {
        return truncate_with_byte_notice(&text, max_bytes);
    }
    if text.len() + trailer.len() <= max_bytes {
        let mut out = text;
        out.push_str(trailer);
        return out;
    }
    let body_cap = max_bytes - trailer.len();
    let mut out = truncate_with_byte_notice(&text, body_cap);
    out.push_str(trailer);
    if out.len() <= max_bytes {
        out
    } else {
        slice_utf8_bytes(&out, max_bytes).to_string()
    }
}

pub fn append_lakshmi_trailer(text: String, max_bytes: usize) -> String {
    match lakshmi_suffix_trailer() {
        Some(trailer) => append_trailer_capped(text, &trailer, max_bytes),
        None => text,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_lakshmi_suffix_trailer_regimes_and_freshness() {
        let dir = env::temp_dir().join(format!("wm_lakshmi_ut_{}", std::process::id()));
        let _ = fs::create_dir_all(&dir);
        let vp = dir.join("vitals.json");

        // Nominal -> None
        fs::write(
            &vp,
            r#"{"schema":"lakshmi-vitals/1.0","ts_epoch":1000,"regime":"nominal","ctx_tok":50000,"cache_hit_pct":95.0,"ttl_remaining_sec":280,"recommended_action":"CONTINUE"}"#,
        )
        .unwrap();
        assert_eq!(lakshmi_suffix_trailer_from_path(&vp, 1010), None);

        // Conserving -> None
        fs::write(
            &vp,
            r#"{"schema":"lakshmi-vitals/1.0","ts_epoch":1000,"regime":"conserving","ctx_tok":125000,"cache_hit_pct":92.0,"ttl_remaining_sec":250,"recommended_action":"TRIM_AND_PIN"}"#,
        )
        .unwrap();
        assert_eq!(lakshmi_suffix_trailer_from_path(&vp, 1010), None);

        // Stressed & fresh (<120s) -> Some
        fs::write(
            &vp,
            r#"{"schema":"lakshmi-vitals/1.0","ts_epoch":1000,"regime":"stressed","ctx_tok":126000,"cache_hit_pct":93.0,"ttl_remaining_sec":205,"recommended_action":"WRAP_AND_HANDOFF"}"#,
        )
        .unwrap();
        assert_eq!(
            lakshmi_suffix_trailer_from_path(&vp, 1010),
            Some("\n[lakshmi:stressed ctx=126k hit=93% ttl=195s action=WRAP_AND_HANDOFF]".to_string())
        );

        // Stale (>=120s) -> None
        assert_eq!(lakshmi_suffix_trailer_from_path(&vp, 1120), None);

        // Critical & capped <= 8800B
        fs::write(
            &vp,
            r#"{"schema":"lakshmi-vitals/1.0","ts_epoch":1000,"regime":"critical","ctx_tok":205000,"cache_hit_pct":88.0,"ttl_remaining_sec":120,"recommended_action":"COMPACT_OR_RESET_NOW"}"#,
        )
        .unwrap();
        let tr = lakshmi_suffix_trailer_from_path(&vp, 1005).unwrap();
        assert_eq!(
            tr,
            "\n[lakshmi:critical ctx=205k hit=88% ttl=115s action=COMPACT_OR_RESET_NOW]"
        );
        let big = "a".repeat(DEFAULT_INLINE_MAX_BYTES + 500);
        let capped = append_trailer_capped(big, &tr, DEFAULT_INLINE_MAX_BYTES);
        assert!(capped.len() <= DEFAULT_INLINE_MAX_BYTES);
        assert!(capped.ends_with(&tr));

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_lakshmi_conv_id_prefers_per_conv_over_critical_global() {
        let dir = env::temp_dir().join(format!("wm_lakshmi_ut_pref_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();

        // Critical global vitals.json from another tab
        fs::write(
            dir.join("vitals.json"),
            r#"{"schema":"lakshmi-vitals/1.0","ts_epoch":1000,"conv_id":"tab_crit_999","regime":"critical","ctx_tok":214000,"cache_hit_pct":85.0,"ttl_remaining_sec":120,"recommended_action":"STOP_AND_RESET"}"#,
        )
        .unwrap();

        // Per-conv file is nominal -> must return None (NOT critical global)
        let cid = "tab_fresh_0123456789_extra";
        let san = sanitize_conv_id(cid);
        assert_eq!(san, "tab_fresh_0123456789");
        fs::write(
            dir.join(format!("vitals_{san}.json")),
            r#"{"schema":"lakshmi-vitals/1.0","ts_epoch":1000,"conv_id":"tab_fresh_0123456789_extra","regime":"nominal","ctx_tok":12000,"cache_hit_pct":96.0,"ttl_remaining_sec":290,"recommended_action":"CONTINUE"}"#,
        )
        .unwrap();
        assert_eq!(lakshmi_suffix_trailer_in_dir(&dir, Some(cid), 1010), None);

        // Per-conv file is stressed -> must return per-conv stressed trailer, not critical global
        fs::write(
            dir.join(format!("vitals_{san}.json")),
            r#"{"schema":"lakshmi-vitals/1.0","ts_epoch":1000,"conv_id":"tab_fresh_0123456789_extra","regime":"stressed","ctx_tok":130000,"cache_hit_pct":91.0,"ttl_remaining_sec":200,"recommended_action":"WRAP_AND_HANDOFF"}"#,
        )
        .unwrap();
        assert_eq!(
            lakshmi_suffix_trailer_in_dir(&dir, Some(cid), 1010),
            Some("\n[lakshmi:stressed ctx=130k hit=91% ttl=190s action=WRAP_AND_HANDOFF]".to_string())
        );

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_lakshmi_conv_id_rejects_mismatched_global_fallback() {
        let dir = env::temp_dir().join(format!("wm_lakshmi_ut_rej_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();

        // Global vitals.json belongs to sibling tab_other -> rejected for tab_mine
        fs::write(
            dir.join("vitals.json"),
            r#"{"schema":"lakshmi-vitals/1.0","ts_epoch":1000,"conv_id":"tab_other_1234","regime":"critical","ctx_tok":214000,"cache_hit_pct":85.0,"ttl_remaining_sec":120,"recommended_action":"STOP_AND_RESET"}"#,
        )
        .unwrap();
        assert_eq!(lakshmi_suffix_trailer_in_dir(&dir, Some("tab_mine_5678"), 1010), None);

        // Matching conversation_id in global vitals.json -> accepted
        fs::write(
            dir.join("vitals.json"),
            r#"{"schema":"lakshmi-vitals/1.0","ts_epoch":1000,"conversation_id":"tab_mine_5678","regime":"critical","ctx_tok":214000,"cache_hit_pct":85.0,"ttl_remaining_sec":120,"recommended_action":"STOP_AND_RESET"}"#,
        )
        .unwrap();
        assert_eq!(
            lakshmi_suffix_trailer_in_dir(&dir, Some("tab_mine_5678"), 1010),
            Some("\n[lakshmi:critical ctx=214k hit=85% ttl=110s action=STOP_AND_RESET]".to_string())
        );

        // Empty conv_id in global vitals.json -> accepted
        fs::write(
            dir.join("vitals.json"),
            r#"{"schema":"lakshmi-vitals/1.0","ts_epoch":1000,"regime":"stressed","ctx_tok":140000,"cache_hit_pct":90.0,"ttl_remaining_sec":210,"recommended_action":"WRAP_AND_HANDOFF"}"#,
        )
        .unwrap();
        assert_eq!(
            lakshmi_suffix_trailer_in_dir(&dir, Some("tab_mine_5678"), 1010),
            Some("\n[lakshmi:stressed ctx=140k hit=90% ttl=200s action=WRAP_AND_HANDOFF]".to_string())
        );

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_lakshmi_unknown_conv_id_suppresses_critical_global_on_multitab() {
        let dir = env::temp_dir().join(format!("wm_lakshmi_ut_multi_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();

        fs::write(
            dir.join("vitals.json"),
            r#"{"schema":"lakshmi-vitals/1.0","ts_epoch":1000,"conv_id":"tab_a","regime":"critical","ctx_tok":214000,"cache_hit_pct":85.0,"ttl_remaining_sec":120,"recommended_action":"STOP_AND_RESET"}"#,
        )
        .unwrap();
        fs::write(
            dir.join("vitals_tab_a.json"),
            r#"{"schema":"lakshmi-vitals/1.0","ts_epoch":1000,"regime":"critical","ctx_tok":214000,"cache_hit_pct":85.0,"ttl_remaining_sec":120}"#,
        )
        .unwrap();
        fs::write(
            dir.join("vitals_tab_b.json"),
            r#"{"schema":"lakshmi-vitals/1.0","ts_epoch":1005,"regime":"nominal","ctx_tok":8000,"cache_hit_pct":97.0,"ttl_remaining_sec":295}"#,
        )
        .unwrap();

        // >=2 distinct fresh vitals_*.json files -> global vitals.json is ambiguous -> None
        assert_eq!(lakshmi_suffix_trailer_in_dir(&dir, None, 1010), None);

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_lakshmi_unknown_conv_id_preserves_single_tab_global() {
        let dir = env::temp_dir().join(format!("wm_lakshmi_ut_single_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();

        fs::write(
            dir.join("vitals.json"),
            r#"{"schema":"lakshmi-vitals/1.0","ts_epoch":1000,"regime":"critical","ctx_tok":214000,"cache_hit_pct":85.0,"ttl_remaining_sec":120,"recommended_action":"STOP_AND_RESET"}"#,
        )
        .unwrap();
        // 1 fresh tab + 1 stale tab (>=120s old) -> <= 1 fresh tab -> preserves global fallback
        fs::write(
            dir.join("vitals_tab_a.json"),
            r#"{"schema":"lakshmi-vitals/1.0","ts_epoch":1000,"regime":"critical","ctx_tok":214000}"#,
        )
        .unwrap();
        fs::write(
            dir.join("vitals_tab_old.json"),
            r#"{"schema":"lakshmi-vitals/1.0","ts_epoch":800,"regime":"nominal","ctx_tok":5000}"#,
        )
        .unwrap();

        assert_eq!(
            lakshmi_suffix_trailer_in_dir(&dir, None, 1010),
            Some("\n[lakshmi:critical ctx=214k hit=85% ttl=110s action=STOP_AND_RESET]".to_string())
        );

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_lakshmi_vitals_ttl_gc_preserves_fresh_active_and_global() {
        let dir = env::temp_dir().join(format!("wm_lakshmi_gc_ut_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();

        let now = 200_000u64;
        let ttl = 86_400u64;

        // Global vitals.json (very old) -> MUST never be deleted
        fs::write(
            dir.join("vitals.json"),
            r#"{"schema":"lakshmi-vitals/1.0","ts_epoch":1000,"regime":"nominal"}"#,
        )
        .unwrap();

        // Active session's own vitals_<cid>.json (very old ts_epoch) -> MUST never be deleted
        let active_cid = "active_conv_9999";
        let active_san = sanitize_conv_id(active_cid);
        fs::write(
            dir.join(format!("vitals_{active_san}.json")),
            r#"{"schema":"lakshmi-vitals/1.0","ts_epoch":1000,"conv_id":"active_conv_9999","regime":"nominal"}"#,
        )
        .unwrap();

        // Fresh sibling (<24h) -> MUST be preserved
        fs::write(
            dir.join("vitals_fresh_sib.json"),
            format!(r#"{{"schema":"lakshmi-vitals/1.0","ts_epoch":{},"conv_id":"fresh_sib","regime":"nominal"}}"#, now - 3600),
        )
        .unwrap();

        // Stale sibling (>=24h) -> MUST be pruned
        fs::write(
            dir.join("vitals_stale_sib.json"),
            format!(r#"{{"schema":"lakshmi-vitals/1.0","ts_epoch":{},"conv_id":"stale_sib","regime":"nominal"}}"#, now - ttl - 10),
        )
        .unwrap();

        // Unrelated file -> MUST be preserved
        fs::write(dir.join("army_state.json"), "{}").unwrap();

        let removed = gc_stale_vitals_in_dir(&dir, Some(active_cid), now, ttl);
        assert_eq!(removed, 1);
        assert!(dir.join("vitals.json").is_file());
        assert!(dir.join(format!("vitals_{active_san}.json")).is_file());
        assert!(dir.join("vitals_fresh_sib.json").is_file());
        assert!(!dir.join("vitals_stale_sib.json").exists());
        assert!(dir.join("army_state.json").is_file());

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_lakshmi_vitals_ttl_gc_rate_limit_and_enoent_race() {
        let dir = env::temp_dir().join(format!("wm_lakshmi_gc_race_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();

        let ttl = 60u64;
        let now = 50_000u64;
        let gate = AtomicU64::new(0);

        fs::write(
            dir.join("vitals_old_1.json"),
            r#"{"schema":"lakshmi-vitals/1.0","ts_epoch":1000}"#,
        )
        .unwrap();

        // First call runs GC
        assert_eq!(maybe_gc_stale_vitals_with_gate(&dir, None, now, ttl, &gate), 1);
        assert!(!dir.join("vitals_old_1.json").exists());

        // Second call within VITALS_GC_INTERVAL_SECS is rate-limited (0 removals even with new stale file)
        fs::write(
            dir.join("vitals_old_2.json"),
            r#"{"schema":"lakshmi-vitals/1.0","ts_epoch":1000}"#,
        )
        .unwrap();
        assert_eq!(
            maybe_gc_stale_vitals_with_gate(&dir, None, now + 10, ttl, &gate),
            0
        );
        assert!(dir.join("vitals_old_2.json").is_file());

        // After interval elapses, GC runs again
        assert_eq!(
            maybe_gc_stale_vitals_with_gate(
                &dir,
                None,
                now + VITALS_GC_INTERVAL_SECS + 1,
                ttl,
                &gate
            ),
            1
        );
        assert!(!dir.join("vitals_old_2.json").exists());

        // Concurrent ENOENT race stress: two threads creating/unlinking/GCing same dir never crash
        for idx in 0..40 {
            let p = dir.join(format!("vitals_race_{idx}.json"));
            let _ = fs::write(&p, r#"{"schema":"lakshmi-vitals/1.0","ts_epoch":1000}"#);
        }
        let dir_clone = dir.clone();
        let deleter = thread::spawn(move || {
            for idx in 0..40 {
                let _ = fs::remove_file(dir_clone.join(format!("vitals_race_{idx}.json")));
            }
        });
        let _ = gc_stale_vitals_in_dir(&dir, None, now + 1000, ttl);
        deleter.join().unwrap();

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_run_shell_command_does_not_hang_on_detached_stdio_grandchild() {
        let cwd = env::temp_dir();
        let t0 = Instant::now();
        let res = run_shell_command("sh -c '(sleep 5) & echo done'", &cwd, 5000);
        let elapsed = t0.elapsed();
        assert!(!res.timed_out, "should not time out: {elapsed:?}");
        assert_eq!(res.exit_code, Some(0));
        assert!(res.stdout.contains("done"), "stdout={:?}", res.stdout);
        assert!(
            elapsed < Duration::from_secs(2),
            "expected <2s drain settle, got {elapsed:?}"
        );
    }
}
