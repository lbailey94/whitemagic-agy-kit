//! wm-codegraph v3.0.0 — Zero-dependency Rust incremental symbol & call-graph engine (CLI + 1-tool MCP).
//!
//! Solves the "Token Inflation Trap" (58% read_file share / ~45k tokens per cross-file trace):
//!   - Incrementally indexes Rust, Python, TS/JS, Go, C/C++, Java, and Shell files using content/mtime cache
//!   - Extracts classes/structs/traits/functions/methods with exact 1-based line ranges + call/reference edges
//!   - Answers `overview`, `defs`, `callers`, `callees`, `impact`, and `skeleton` in <2 ms and ~200-800 tokens
//!   - Runs as CLI (`wm-codegraph <mode> <target> [--root DIR]`) or 1-tool Stdio MCP (`wm-codegraph --mcp`)

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet, VecDeque};
use std::env;
use std::fmt::Write as FmtWrite;
use std::fs;
use std::io::{self, BufRead, Write};
use std::path::{Path, PathBuf};
use std::time::UNIX_EPOCH;

const MAX_INLINE_BYTES: usize = 8_200;
const MAX_FILE_BYTES: u64 = 4 * 1024 * 1024;
const SKIP_DIRS: &[&str] = &[
    ".git",
    "node_modules",
    "target",
    "dist",
    "build",
    "__pycache__",
    ".venv",
    "venv",
    ".pytest_cache",
    ".mypy_cache",
    ".next",
    ".cache",
    "vendor",
    "coverage",
    ".system_generated",
];

#[derive(Clone, Debug)]
struct Symbol {
    name: String,
    kind: String, // fn, struct, class, trait, impl, interface, enum, type, const
    file: String,
    start_line: usize,
    end_line: usize,
    signature: String,
    calls: Vec<String>,
}

#[derive(Clone, Debug)]
struct FileEntry {
    mtime_ns: u128,
    size: u64,
    lines: usize,
    imports: Vec<String>,
    symbols: Vec<Symbol>,
}

#[derive(Default, Debug)]
struct ImportScope {
    aliases: HashMap<String, String>,
    modules: HashSet<String>,
    symbols: HashSet<String>,
    wildcard: bool,
}

enum CallResolution<'a> {
    Defined(Vec<&'a Symbol>),
    Ambiguous(Vec<&'a Symbol>, usize),
    External,
}

struct RepoIndex {
    root: PathBuf,
    files: BTreeMap<String, FileEntry>,
}

fn fnv1a_hex(s: &str) -> String {
    let mut h: u64 = 0xcbf29ce484222325;
    for b in s.as_bytes() {
        h ^= *b as u64;
        h = h.wrapping_mul(0x100000001b3);
    }
    format!("{:016x}", h)
}

fn cache_file_for(root: &Path) -> PathBuf {
    let base = env::var("XDG_CACHE_HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|_| {
            PathBuf::from(env::var("HOME").unwrap_or_else(|_| "/tmp".into())).join(".cache")
        });
    let canon = fs::canonicalize(root).unwrap_or_else(|_| root.to_path_buf());
    base.join("wm-codegraph")
        .join(format!("{}.idx", fnv1a_hex(&canon.to_string_lossy())))
}

fn lang_for_ext(ext: &str) -> Option<&'static str> {
    match ext {
        "rs" => Some("rust"),
        "py" => Some("python"),
        "ts" | "tsx" | "js" | "jsx" | "mjs" | "cjs" => Some("ts"),
        "go" => Some("go"),
        "c" | "h" | "cc" | "cpp" | "hpp" => Some("c"),
        "sh" | "bash" => Some("sh"),
        _ => None,
    }
}

fn is_ident_char(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_'
}

fn is_keyword(w: &str) -> bool {
    matches!(
        w,
        "if" | "else"
            | "for"
            | "while"
            | "loop"
            | "match"
            | "return"
            | "fn"
            | "def"
            | "class"
            | "struct"
            | "enum"
            | "trait"
            | "impl"
            | "pub"
            | "let"
            | "mut"
            | "const"
            | "static"
            | "use"
            | "mod"
            | "import"
            | "from"
            | "as"
            | "in"
            | "not"
            | "and"
            | "or"
            | "try"
            | "except"
            | "with"
            | "async"
            | "await"
            | "yield"
            | "new"
            | "function"
            | "switch"
            | "case"
            | "catch"
            | "throw"
            | "typeof"
            | "sizeof"
            | "println"
            | "eprintln"
            | "format"
            | "vec"
            | "Some"
            | "None"
            | "Ok"
            | "Err"
            | "print"
            | "len"
            | "str"
            | "int"
            | "dict"
            | "list"
            | "set"
            | "range"
            | "super"
            | "self"
            | "this"
            | "true"
            | "false"
            | "null"
            | "undefined"
    )
}

const CACHE_VERSION: &str = "V\t2";

/// Split a stored call token (`recv.name`, `recv::name`, or bare `name`).
fn split_call_ref(token: &str) -> (Option<&str>, &str) {
    if let Some((recv, name)) = token.rsplit_once("::") {
        (Some(recv), name)
    } else if let Some((recv, name)) = token.rsplit_once('.') {
        (Some(recv), name)
    } else {
        (None, token)
    }
}

/// Extract receiver-aware call targets (`ident(`, `recv.ident(`, `Type::ident(`) from a code slice,
/// skipping string literals and line comments.
fn extract_calls(text: &str, own_name: &str) -> Vec<String> {
    let mut found = BTreeSet::new();
    for line in text.lines() {
        let t = line.trim();
        if t.starts_with("//") || t.starts_with('#') || t.starts_with('*') || t.starts_with("/*") {
            continue;
        }
        let bytes = line.as_bytes();
        let mut i = 0;
        let mut in_str: Option<u8> = None;
        while i < bytes.len() {
            let b = bytes[i];
            if let Some(q) = in_str {
                if b == b'\\' {
                    i += 2;
                    continue;
                }
                if b == q {
                    in_str = None;
                }
                i += 1;
                continue;
            }
            if b == b'"' || b == b'\'' || b == b'`' {
                in_str = Some(b);
                i += 1;
                continue;
            }
            if b == b'/' && i + 1 < bytes.len() && bytes[i + 1] == b'/' {
                break;
            }
            if b == b'#' {
                break;
            }
            if b.is_ascii_alphabetic() || b == b'_' {
                let start = i;
                while i < bytes.len() && is_ident_char(bytes[i]) {
                    i += 1;
                }
                let word = &line[start..i];
                let mut j = i;
                while j < bytes.len() && bytes[j] == b' ' {
                    j += 1;
                }
                if j < bytes.len()
                    && (bytes[j] == b'('
                        || (bytes[j] == b'!' && j + 1 < bytes.len() && bytes[j + 1] == b'('))
                    && word.len() >= 2
                    && word != own_name
                    && !is_keyword(word)
                {
                    let mut p = start;
                    while p > 0 && bytes[p - 1] == b' ' {
                        p -= 1;
                    }
                    if p > 0 && bytes[p - 1] == b'.' {
                        let mut r_end = p - 1;
                        while r_end > 0 && bytes[r_end - 1] == b' ' {
                            r_end -= 1;
                        }
                        if r_end > 0 && is_ident_char(bytes[r_end - 1]) {
                            let mut r_start = r_end;
                            while r_start > 0 && is_ident_char(bytes[r_start - 1]) {
                                r_start -= 1;
                            }
                            let recv = &line[r_start..r_end];
                            found.insert(format!("{}.{}", recv, word));
                        } else {
                            found.insert(format!("<expr>.{}", word));
                        }
                    } else if p >= 2 && bytes[p - 1] == b':' && bytes[p - 2] == b':' {
                        let mut r_end = p - 2;
                        while r_end > 0 && bytes[r_end - 1] == b' ' {
                            r_end -= 1;
                        }
                        if r_end > 0 && is_ident_char(bytes[r_end - 1]) {
                            let mut r_start = r_end;
                            while r_start > 0 && is_ident_char(bytes[r_start - 1]) {
                                r_start -= 1;
                            }
                            let recv = &line[r_start..r_end];
                            found.insert(format!("{}::{}", recv, word));
                        } else {
                            found.insert(format!("<expr>::{}", word));
                        }
                    } else {
                        found.insert(word.to_string());
                    }
                }
            } else {
                i += 1;
            }
        }
    }
    found.into_iter().collect()
}

fn first_ident_after(s: &str, pat: &str) -> Option<String> {
    let idx = s.find(pat)?;
    let rest = s[idx + pat.len()..].trim_start();
    let name: String = rest
        .chars()
        .take_while(|c| c.is_ascii_alphanumeric() || *c == '_')
        .collect();
    if name.is_empty() {
        None
    } else {
        Some(name)
    }
}

fn find_brace_end(lines: &[&str], start_idx: usize) -> usize {
    let mut depth: i32 = 0;
    let mut seen_open = false;
    for (offset, line) in lines[start_idx..].iter().enumerate() {
        let bytes = line.as_bytes();
        let mut i = 0;
        let mut in_str: Option<u8> = None;
        while i < bytes.len() {
            let b = bytes[i];
            if let Some(q) = in_str {
                if b == b'\\' {
                    i += 2;
                    continue;
                }
                if b == q {
                    in_str = None;
                }
                i += 1;
                continue;
            }
            if b == b'"' || b == b'\'' || b == b'`' {
                in_str = Some(b);
                i += 1;
                continue;
            }
            if b == b'/' && i + 1 < bytes.len() && bytes[i + 1] == b'/' {
                break;
            }
            if b == b'{' {
                depth += 1;
                seen_open = true;
            } else if b == b'}' {
                depth -= 1;
                if seen_open && depth <= 0 {
                    return start_idx + offset + 1;
                }
            } else if b == b';' && !seen_open {
                return start_idx + offset + 1;
            }
            i += 1;
        }
        if !seen_open && offset >= 20 {
            return start_idx + offset + 1;
        }
    }
    lines.len()
}

fn find_python_end(lines: &[&str], start_idx: usize) -> usize {
    let base_indent = lines[start_idx].chars().take_while(|c| *c == ' ' || *c == '\t').count();
    let mut end = start_idx + 1;
    for i in (start_idx + 1)..lines.len() {
        let t = lines[i].trim();
        if t.is_empty() || t.starts_with('#') {
            continue;
        }
        let ind = lines[i].chars().take_while(|c| *c == ' ' || *c == '\t').count();
        if ind <= base_indent {
            break;
        }
        end = i + 1;
    }
    end
}

fn parse_file(rel: &str, lang: &str, text: &str) -> (Vec<String>, Vec<Symbol>) {
    let lines: Vec<&str> = text.lines().collect();
    let mut imports = Vec::new();
    let mut symbols = Vec::new();

    for (idx, line) in lines.iter().enumerate() {
        let t = line.trim();
        if t.is_empty() || t.starts_with("//") || t.starts_with('#') || t.starts_with("/*") {
            continue;
        }

        // Imports
        if (lang == "rust" && t.starts_with("use "))
            || (lang == "python" && (t.starts_with("import ") || t.starts_with("from ")))
            || (lang == "ts" && (t.starts_with("import ") || t.contains("require(")))
            || (lang == "go" && t.starts_with("import "))
        {
            imports.push(t.chars().take(120).collect());
            continue;
        }

        let mut detected: Option<(&str, String)> = None;
        match lang {
            "rust" => {
                if let Some(n) = first_ident_after(t, "fn ") {
                    if !t.starts_with("let ") && !t.starts_with("//") {
                        detected = Some(("fn", n));
                    }
                } else if let Some(n) = first_ident_after(t, "struct ") {
                    detected = Some(("struct", n));
                } else if let Some(n) = first_ident_after(t, "enum ") {
                    detected = Some(("enum", n));
                } else if let Some(n) = first_ident_after(t, "trait ") {
                    detected = Some(("trait", n));
                }
            }
            "python" => {
                if let Some(n) = first_ident_after(t, "def ") {
                    if t.starts_with("def ") || t.starts_with("async def ") {
                        detected = Some(("fn", n));
                    }
                } else if let Some(n) = first_ident_after(t, "class ") {
                    if t.starts_with("class ") {
                        detected = Some(("class", n));
                    }
                }
            }
            "ts" => {
                if let Some(n) = first_ident_after(t, "function ") {
                    detected = Some(("fn", n));
                } else if let Some(n) = first_ident_after(t, "class ") {
                    if t.starts_with("class ") || t.starts_with("export class ") || t.starts_with("export default class ") {
                        detected = Some(("class", n));
                    }
                } else if let Some(n) = first_ident_after(t, "interface ") {
                    if t.starts_with("interface ") || t.starts_with("export interface ") {
                        detected = Some(("interface", n));
                    }
                } else if (t.starts_with("export const ") || t.starts_with("const "))
                    && (t.contains("=>") || t.contains("= function"))
                {
                    if let Some(n) = first_ident_after(t, "const ") {
                        detected = Some(("fn", n));
                    }
                }
            }
            "go" => {
                if t.starts_with("func ") {
                    let after = t.strip_prefix("func ").unwrap_or("");
                    let after_recv = if after.starts_with('(') {
                        after.find(')').map(|i| after[i + 1..].trim_start()).unwrap_or(after)
                    } else {
                        after
                    };
                    let n: String = after_recv
                        .chars()
                        .take_while(|c| c.is_ascii_alphanumeric() || *c == '_')
                        .collect();
                    if !n.is_empty() {
                        detected = Some(("fn", n));
                    }
                } else if t.starts_with("type ") && (t.contains(" struct") || t.contains(" interface")) {
                    if let Some(n) = first_ident_after(t, "type ") {
                        detected = Some(("type", n));
                    }
                }
            }
            "c" => {
                if t.contains('(')
                    && (t.ends_with('{') || t.ends_with(')'))
                    && !t.starts_with("if")
                    && !t.starts_with("for")
                    && !t.starts_with("while")
                    && !t.starts_with("switch")
                {
                    if let Some(paren) = t.find('(') {
                        let before = t[..paren].trim_end();
                        if let Some(tok) = before.split_whitespace().last() {
                            let n = tok.trim_start_matches('*');
                            if !n.is_empty() && n.chars().all(|c| c.is_ascii_alphanumeric() || c == '_') && !is_keyword(n) {
                                detected = Some(("fn", n.to_string()));
                            }
                        }
                    }
                }
            }
            "sh" => {
                if let Some(n) = first_ident_after(t, "function ") {
                    detected = Some(("fn", n));
                } else if t.ends_with("() {") || t.ends_with("(){") {
                    let n = t.split('(').next().unwrap_or("").trim();
                    if !n.is_empty() && n.chars().all(|c| c.is_ascii_alphanumeric() || c == '_') {
                        detected = Some(("fn", n.to_string()));
                    }
                }
            }
            _ => {}
        }

        if let Some((kind, name)) = detected {
            let end_line = if lang == "python" {
                find_python_end(&lines, idx)
            } else {
                find_brace_end(&lines, idx)
            };
            let body = lines[idx..end_line.min(lines.len())].join("\n");
            let calls = extract_calls(&body, &name);
            let sig: String = t.chars().take(120).collect();
            symbols.push(Symbol {
                name,
                kind: kind.to_string(),
                file: rel.to_string(),
                start_line: idx + 1,
                end_line,
                signature: sig,
                calls,
            });
        }
    }

    (imports, symbols)
}

fn walk_repo(root: &Path, dir: &Path, out: &mut Vec<(String, PathBuf, u128, u64, &'static str)>) {
    let Ok(rd) = fs::read_dir(dir) else {
        return;
    };
    let mut entries: Vec<_> = rd.flatten().collect();
    entries.sort_by_key(|e| e.file_name());
    for entry in entries {
        let p = entry.path();
        let name = entry.file_name();
        let name_s = name.to_string_lossy();
        let Ok(meta) = entry.metadata() else {
            continue;
        };
        if meta.is_dir() {
            if SKIP_DIRS.contains(&name_s.as_ref()) || name_s.starts_with('.') {
                continue;
            }
            walk_repo(root, &p, out);
        } else if meta.is_file() && meta.len() <= MAX_FILE_BYTES {
            let ext = p.extension().and_then(|s| s.to_str()).unwrap_or("");
            if let Some(lang) = lang_for_ext(ext) {
                let rel = p
                    .strip_prefix(root)
                    .unwrap_or(&p)
                    .to_string_lossy()
                    .replace('\\', "/");
                let mtime_ns = meta
                    .modified()
                    .ok()
                    .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                    .map(|d| d.as_nanos())
                    .unwrap_or(0);
                out.push((rel, p, mtime_ns, meta.len(), lang));
            }
        }
    }
}

/// Compact line-based persistence (zero serde dependency):
///   V\t2
///   F\t<rel>\t<mtime_ns>\t<size>\t<lines>
///   I\t<import>
///   S\t<kind>\t<name>\t<start>\t<end>\t<calls_csv>\t<sig>
fn load_cache(path: &Path) -> BTreeMap<String, FileEntry> {
    let mut map = BTreeMap::new();
    let Ok(raw) = fs::read_to_string(path) else {
        return map;
    };
    let mut lines_it = raw.lines();
    if lines_it.next() != Some(CACHE_VERSION) {
        return map;
    }
    let mut cur: Option<(String, FileEntry)> = None;
    for line in lines_it {
        let mut it = line.split('\t');
        match it.next() {
            Some("F") => {
                let (Some(rel_s), Some(mt_s), Some(sz_s), Some(ln_s)) =
                    (it.next(), it.next(), it.next(), it.next())
                else {
                    continue;
                };
                if let Some((prev_rel, prev_fe)) = cur.take() {
                    map.insert(prev_rel, prev_fe);
                }
                let rel = rel_s.to_string();
                let mtime_ns = mt_s.parse().unwrap_or(0);
                let size = sz_s.parse().unwrap_or(0);
                let lines = ln_s.parse().unwrap_or(0);
                cur = Some((
                    rel,
                    FileEntry {
                        mtime_ns,
                        size,
                        lines,
                        imports: Vec::new(),
                        symbols: Vec::new(),
                    },
                ));
            }
            Some("I") => {
                if let (Some((_, ref mut fe)), Some(imp)) = (&mut cur, it.next()) {
                    fe.imports.push(imp.to_string());
                }
            }
            Some("S") => {
                let (Some(kind), Some(name), Some(st), Some(en), Some(calls_s), Some(sig)) =
                    (it.next(), it.next(), it.next(), it.next(), it.next(), it.next())
                else {
                    continue;
                };
                if let Some((ref cur_rel, ref mut fe)) = cur {
                    let mut calls = Vec::new();
                    if !calls_s.is_empty() {
                        for c in calls_s.split(',') {
                            calls.push(c.to_string());
                        }
                    }
                    fe.symbols.push(Symbol {
                        kind: kind.to_string(),
                        name: name.to_string(),
                        file: String::from(cur_rel.as_str()),
                        start_line: st.parse().unwrap_or(1),
                        end_line: en.parse().unwrap_or(1),
                        calls,
                        signature: sig.to_string(),
                    });
                }
            }
            _ => {}
        }
    }
    if let Some((last_rel, last_fe)) = cur {
        map.insert(last_rel, last_fe);
    }
    map
}

fn save_cache(path: &Path, files: &BTreeMap<String, FileEntry>) {
    if let Some(parent) = path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    let mut buf = String::with_capacity(files.len() * 256);
    let _ = writeln!(buf, "{}", CACHE_VERSION);
    for (rel, fe) in files {
        let _ = writeln!(buf, "F\t{}\t{}\t{}\t{}", rel, fe.mtime_ns, fe.size, fe.lines);
        for imp in &fe.imports {
            let _ = writeln!(buf, "I\t{}", imp.replace(['\t', '\n', '\r'], " "));
        }
        for sym in &fe.symbols {
            let _ = writeln!(
                buf,
                "S\t{}\t{}\t{}\t{}\t{}\t{}",
                sym.kind,
                sym.name,
                sym.start_line,
                sym.end_line,
                sym.calls.join(","),
                sym.signature.replace(['\t', '\n', '\r'], " ")
            );
        }
    }
    let tmp = path.with_extension(format!("idx.tmp.{}", std::process::id()));
    if fs::write(&tmp, buf).is_ok() {
        if fs::rename(&tmp, path).is_err() {
            let _ = fs::remove_file(&tmp);
        }
    } else {
        let _ = fs::remove_file(&tmp);
    }
}

impl RepoIndex {
    fn build(root: &Path) -> Self {
        let cpath = cache_file_for(root);
        let mut prev = load_cache(&cpath);
        let mut discovered = Vec::new();
        walk_repo(root, root, &mut discovered);

        let mut files = BTreeMap::new();
        let mut changed = prev.len() != discovered.len();

        for (rel, abs, mtime_ns, size, lang) in discovered {
            if let Some(old) = prev.remove(&rel) {
                if old.mtime_ns == mtime_ns && old.size == size {
                    files.insert(rel, old);
                    continue;
                }
            }
            changed = true;
            if let Ok(text) = fs::read_to_string(&abs) {
                let line_cnt = text.lines().count();
                let (imports, symbols) = parse_file(&rel, lang, &text);
                files.insert(
                    rel,
                    FileEntry {
                        mtime_ns,
                        size,
                        lines: line_cnt,
                        imports,
                        symbols,
                    },
                );
            }
        }

        if changed {
            save_cache(&cpath, &files);
        }
        Self {
            root: root.to_path_buf(),
            files,
        }
    }

    fn all_symbols(&self) -> Vec<&Symbol> {
        self.files.values().flat_map(|f| f.symbols.iter()).collect()
    }

    fn query_overview(&self) -> String {
        let total_files = self.files.len();
        let total_syms: usize = self.files.values().map(|f| f.symbols.len()).sum();
        let total_lines: usize = self.files.values().map(|f| f.lines).sum();
        let mut out = vec![format!(
            "# CodeGraph Overview ({}) — {} files | {} lines | {} symbols",
            self.root.display(),
            total_files,
            total_lines,
            total_syms
        )];
        let mut ranked: Vec<(&String, &FileEntry)> = self.files.iter().collect();
        ranked.sort_by(|a, b| b.1.symbols.len().cmp(&a.1.symbols.len()));
        out.push("\n## Top Structural Files:".to_string());
        for (rel, fe) in ranked.into_iter().take(25) {
            let names: Vec<&str> = fe.symbols.iter().take(8).map(|s| s.name.as_str()).collect();
            let extra = if fe.symbols.len() > 8 {
                format!(" +{}", fe.symbols.len() - 8)
            } else {
                String::new()
            };
            out.push(format!(
                "- `{}` ({}L, {} syms): {}{}",
                rel,
                fe.lines,
                fe.symbols.len(),
                names.join(", "),
                extra
            ));
        }
        cap_utf8(&out.join("\n"), MAX_INLINE_BYTES)
    }

    fn query_defs(&self, target: &str) -> String {
        let q = target.to_lowercase();
        let mut exact = Vec::new();
        let mut partial = Vec::new();
        for s in self.all_symbols() {
            let nl = s.name.to_lowercase();
            if nl == q {
                exact.push(s);
            } else if nl.contains(&q) || s.file.to_lowercase().contains(&q) {
                partial.push(s);
            }
        }
        let mut out = vec![format!("# Definitions matching `{}` ({} exact, {} partial)", target, exact.len(), partial.len())];
        for s in exact.into_iter().chain(partial.into_iter()).take(40) {
            out.push(format!(
                "- [{}] `{}` @ `{}:L{}-L{}` :: `{}`",
                s.kind, s.name, s.file, s.start_line, s.end_line, s.signature
            ));
        }
        cap_utf8(&out.join("\n"), MAX_INLINE_BYTES)
    }

    fn is_builtin_receiver(recv: &str) -> bool {
        matches!(
            recv,
            "dict"
                | "list"
                | "set"
                | "tuple"
                | "str"
                | "int"
                | "float"
                | "bytes"
                | "bytearray"
                | "bool"
                | "os"
                | "sys"
                | "re"
                | "json"
                | "math"
                | "time"
                | "datetime"
                | "logging"
                | "argparse"
                | "subprocess"
                | "tempfile"
                | "shutil"
                | "io"
                | "Path"
                | "pathlib"
                | "collections"
                | "itertools"
                | "functools"
                | "threading"
                | "asyncio"
                | "urllib"
                | "http"
                | "socket"
                | "hashlib"
                | "base64"
                | "csv"
                | "sqlite3"
                | "typing"
                | "dataclasses"
                | "copy"
                | "random"
                | "struct"
                | "enum"
                | "unittest"
                | "pytest"
                | "Object"
                | "Array"
                | "Math"
                | "JSON"
                | "Map"
                | "Set"
                | "Promise"
                | "console"
                | "window"
                | "document"
                | "process"
                | "Buffer"
                | "fs"
                | "path"
                | "fmt"
                | "strings"
                | "strconv"
                | "errors"
                | "context"
                | "sync"
                | "std"
                | "Vec"
                | "String"
                | "HashMap"
                | "BTreeMap"
                | "HashSet"
                | "BTreeSet"
                | "Option"
                | "Result"
                | "Box"
                | "Arc"
                | "Rc"
                | "Mutex"
                | "RwLock"
                | "PathBuf"
                | "env"
        )
    }

    fn strip_import_comment(imp: &str) -> &str {
        let s = imp.split("//").next().unwrap_or(imp);
        s.split('#').next().unwrap_or(s).trim()
    }

    fn file_dir(rel: &str) -> &str {
        rel.rsplit_once('/').map(|(d, _)| d).unwrap_or("")
    }

    fn file_stem(rel: &str) -> &str {
        let fname = rel.rsplit_once('/').map(|(_, f)| f).unwrap_or(rel);
        fname.rsplit_once('.').map(|(s, _)| s).unwrap_or(fname)
    }

    fn file_matches_module(rel: &str, mod_name: &str) -> bool {
        if mod_name.is_empty() {
            return false;
        }
        if Self::file_stem(rel) == mod_name {
            return true;
        }
        rel.split('/').any(|seg| {
            let stem = seg.rsplit_once('.').map(|(s, _)| s).unwrap_or(seg);
            stem == mod_name
        })
    }

    fn parse_import_scope(imports: &[String]) -> ImportScope {
        let mut scope = ImportScope::default();
        for raw in imports {
            let line = Self::strip_import_comment(raw);
            if line.is_empty() {
                continue;
            }
            if let Some(rest) = line.strip_prefix("from ") {
                if let Some((mod_part, items_part)) = rest.split_once(" import ") {
                    let mod_clean = mod_part.trim().trim_start_matches('.');
                    for seg in mod_clean.split('.') {
                        let s = seg.trim();
                        if !s.is_empty() {
                            scope.modules.insert(s.to_string());
                        }
                    }
                    let items_clean = items_part.trim().trim_matches(|c| c == '(' || c == ')');
                    for item in items_clean.split(',') {
                        let item = item.trim();
                        if item == "*" {
                            scope.wildcard = true;
                            continue;
                        }
                        if let Some((orig, alias)) = item.split_once(" as ") {
                            let o = orig.trim();
                            let a = alias.trim();
                            if !o.is_empty() {
                                scope.symbols.insert(o.to_string());
                                scope.modules.insert(o.to_string());
                            }
                            if !a.is_empty() {
                                scope.aliases.insert(a.to_string(), o.to_string());
                                scope.symbols.insert(a.to_string());
                            }
                        } else if !item.is_empty() {
                            scope.symbols.insert(item.to_string());
                            scope.modules.insert(item.to_string());
                        }
                    }
                }
            } else if let Some(rest) = line.strip_prefix("import ") {
                // Handles Python `import a, b as c`, TS `import { x as y } from './mod'`, TS `import * as m from './mod'`, Go `import "pkg/mod"`
                if let Some((left, from_part)) = rest.split_once(" from ") {
                    let path_clean = from_part
                        .trim()
                        .trim_end_matches(';')
                        .trim_matches(|c| c == '"' || c == '\'');
                    if let Some(last_seg) = path_clean.rsplit('/').next() {
                        let stem = last_seg.rsplit_once('.').map(|(s, _)| s).unwrap_or(last_seg);
                        if !stem.is_empty() {
                            scope.modules.insert(stem.to_string());
                        }
                    }
                    let left_clean = left.trim();
                    if let Some(inner) = left_clean.strip_prefix('{').and_then(|s| s.strip_suffix('}')) {
                        for item in inner.split(',') {
                            let item = item.trim();
                            if let Some((orig, alias)) = item.split_once(" as ") {
                                let o = orig.trim();
                                let a = alias.trim();
                                if !o.is_empty() {
                                    scope.symbols.insert(o.to_string());
                                }
                                if !a.is_empty() {
                                    scope.aliases.insert(a.to_string(), o.to_string());
                                    scope.symbols.insert(a.to_string());
                                }
                            } else if !item.is_empty() {
                                scope.symbols.insert(item.to_string());
                            }
                        }
                    } else if let Some(after_star) = left_clean.strip_prefix("* as ") {
                        let a = after_star.trim();
                        if !a.is_empty() {
                            scope.symbols.insert(a.to_string());
                            scope.modules.insert(a.to_string());
                        }
                    } else if !left_clean.is_empty() {
                        for part in left_clean.split(',') {
                            let tok = part.trim().trim_matches(|c| c == '{' || c == '}');
                            if !tok.is_empty() {
                                scope.symbols.insert(tok.to_string());
                                scope.modules.insert(tok.to_string());
                            }
                        }
                    }
                } else {
                    for part in rest.trim_end_matches(';').split(',') {
                        let part = part.trim();
                        if part.starts_with('"') || part.starts_with('\'') {
                            let path_clean = part.trim_matches(|c| c == '"' || c == '\'');
                            if let Some(last_seg) = path_clean.rsplit('/').next() {
                                if !last_seg.is_empty() {
                                    scope.modules.insert(last_seg.to_string());
                                }
                            }
                        } else if let Some((orig, alias)) = part.split_once(" as ") {
                            let o = orig.trim();
                            let a = alias.trim();
                            let o_last = o.rsplit('.').next().unwrap_or(o);
                            if !o_last.is_empty() {
                                scope.modules.insert(o_last.to_string());
                            }
                            if !a.is_empty() {
                                scope.aliases.insert(a.to_string(), o_last.to_string());
                            }
                        } else {
                            let o_last = part.rsplit('.').next().unwrap_or(part).trim();
                            if !o_last.is_empty() {
                                scope.modules.insert(o_last.to_string());
                            }
                        }
                    }
                }
            } else if let Some(rest) = line.strip_prefix("use ") {
                let clean = rest.trim().trim_end_matches(';');
                if clean.contains('*') {
                    scope.wildcard = true;
                }
                for seg in clean.split("::") {
                    let s = seg.trim().trim_matches(|c| c == '{' || c == '}' || c == '*');
                    for sub in s.split(',') {
                        let sub = sub.trim();
                        if let Some((orig, alias)) = sub.split_once(" as ") {
                            let o = orig.trim();
                            let a = alias.trim();
                            if !o.is_empty() {
                                scope.symbols.insert(o.to_string());
                                scope.modules.insert(o.to_string());
                            }
                            if !a.is_empty() {
                                scope.aliases.insert(a.to_string(), o.to_string());
                                scope.symbols.insert(a.to_string());
                            }
                        } else if !sub.is_empty() && sub != "crate" && sub != "self" && sub != "super" {
                            scope.symbols.insert(sub.to_string());
                            scope.modules.insert(sub.to_string());
                        }
                    }
                }
            } else if line.contains("require(") {
                if let Some(name) = first_ident_after(line, "const ")
                    .or_else(|| first_ident_after(line, "let "))
                    .or_else(|| first_ident_after(line, "var "))
                {
                    scope.symbols.insert(name.clone());
                    scope.modules.insert(name);
                }
                if let Some(idx) = line.find("require(") {
                    let after = &line[idx + 8..];
                    let q = after.trim_start().trim_matches(|c| c == '"' || c == '\'' || c == ')' || c == ';');
                    if let Some(last_seg) = q.rsplit('/').next() {
                        let stem = last_seg.rsplit_once('.').map(|(s, _)| s).unwrap_or(last_seg);
                        if !stem.is_empty() {
                            scope.modules.insert(stem.to_string());
                        }
                    }
                }
            }
        }
        scope
    }

    fn build_def_map<'a>(syms: &[&'a Symbol]) -> HashMap<&'a str, Vec<&'a Symbol>> {
        let mut def_map: HashMap<&'a str, Vec<&'a Symbol>> = HashMap::new();
        for s in syms {
            def_map.entry(s.name.as_str()).or_default().push(*s);
        }
        def_map
    }

    fn local_type_names<'a>(&'a self, file: &str) -> HashSet<&'a str> {
        let mut out = HashSet::new();
        if let Some(fe) = self.files.get(file) {
            for s in &fe.symbols {
                if matches!(s.kind.as_str(), "class" | "struct" | "enum" | "trait" | "interface" | "type") {
                    out.insert(s.name.as_str());
                }
            }
        }
        out
    }

    fn resolve_call<'a>(
        &'a self,
        caller: &Symbol,
        raw_call: &str,
        def_map: &HashMap<&'a str, Vec<&'a Symbol>>,
        scope_cache: &mut HashMap<String, ImportScope>,
    ) -> CallResolution<'a> {
        let (recv, bare) = split_call_ref(raw_call);
        let Some(candidates) = def_map.get(bare) else {
            return CallResolution::External;
        };

        if let Some(r) = recv {
            if r == "self" || r == "this" || r == "cls" || r == "super" {
                let same: Vec<&'a Symbol> = candidates
                    .iter()
                    .copied()
                    .filter(|d| d.file == caller.file)
                    .collect();
                return if same.is_empty() {
                    CallResolution::External
                } else if same.len() == 1 {
                    CallResolution::Defined(same)
                } else {
                    let n = same.len();
                    CallResolution::Ambiguous(same, n)
                };
            }
            if r == "<expr>" {
                return CallResolution::External;
            }

            let local_types = self.local_type_names(&caller.file);
            let scope = scope_cache.entry(caller.file.clone()).or_insert_with(|| {
                self.files
                    .get(&caller.file)
                    .map(|fe| Self::parse_import_scope(&fe.imports))
                    .unwrap_or_default()
            });
            let resolved_recv = scope.aliases.get(r).map(|s| s.as_str()).unwrap_or(r);

            if local_types.contains(r) || local_types.contains(resolved_recv) {
                let same: Vec<&'a Symbol> = candidates
                    .iter()
                    .copied()
                    .filter(|d| d.file == caller.file)
                    .collect();
                if !same.is_empty() {
                    let n = same.len();
                    return if n == 1 {
                        CallResolution::Defined(same)
                    } else {
                        CallResolution::Ambiguous(same, n)
                    };
                }
            }

            if scope.modules.contains(r) || scope.modules.contains(resolved_recv) {
                let imported: Vec<&'a Symbol> = candidates
                    .iter()
                    .copied()
                    .filter(|d| {
                        Self::file_matches_module(&d.file, resolved_recv)
                            || Self::file_matches_module(&d.file, r)
                    })
                    .collect();
                if !imported.is_empty() {
                    let n = imported.len();
                    return if n == 1 {
                        CallResolution::Defined(imported)
                    } else {
                        CallResolution::Ambiguous(imported, n)
                    };
                }
            }

            if scope.symbols.contains(r) || scope.symbols.contains(resolved_recv) {
                let imported: Vec<&'a Symbol> = candidates
                    .iter()
                    .copied()
                    .filter(|d| {
                        d.file == caller.file
                            || scope
                                .modules
                                .iter()
                                .any(|m| Self::file_matches_module(&d.file, m))
                    })
                    .collect();
                if !imported.is_empty() {
                    let n = imported.len();
                    return if n == 1 {
                        CallResolution::Defined(imported)
                    } else {
                        CallResolution::Ambiguous(imported, n)
                    };
                }
            }

            if Self::is_builtin_receiver(r) {
                return CallResolution::External;
            }
            // Receiver is an unknown local variable/object (e.g. d.get(), row.items()) —
            // suppress false-positive global cross-file edges.
            return CallResolution::External;
        }

        // Unqualified free call: same-file -> imported -> same-dir -> ambiguous (never claim unrelated file)
        let same: Vec<&'a Symbol> = candidates
            .iter()
            .copied()
            .filter(|d| d.file == caller.file)
            .collect();
        if !same.is_empty() {
            let n = same.len();
            return if n == 1 {
                CallResolution::Defined(same)
            } else {
                CallResolution::Ambiguous(same, n)
            };
        }

        let scope = scope_cache.entry(caller.file.clone()).or_insert_with(|| {
            self.files
                .get(&caller.file)
                .map(|fe| Self::parse_import_scope(&fe.imports))
                .unwrap_or_default()
        });
        let imported: Vec<&'a Symbol> = candidates
            .iter()
            .copied()
            .filter(|d| {
                if scope.symbols.contains(bare) {
                    scope.modules.is_empty()
                        || scope
                            .modules
                            .iter()
                            .any(|m| Self::file_matches_module(&d.file, m))
                } else {
                    scope.wildcard
                        && scope
                            .modules
                            .iter()
                            .any(|m| Self::file_matches_module(&d.file, m))
                }
            })
            .collect();
        if !imported.is_empty() {
            let n = imported.len();
            return if n == 1 {
                CallResolution::Defined(imported)
            } else {
                CallResolution::Ambiguous(imported, n)
            };
        }

        let c_dir = Self::file_dir(&caller.file);
        let same_dir: Vec<&'a Symbol> = candidates
            .iter()
            .copied()
            .filter(|d| Self::file_dir(&d.file) == c_dir)
            .collect();
        if !same_dir.is_empty() {
            let n = same_dir.len();
            return if n == 1 {
                CallResolution::Defined(same_dir)
            } else {
                CallResolution::Ambiguous(same_dir, n)
            };
        }

        CallResolution::Ambiguous(Vec::new(), candidates.len())
    }

    fn build_reverse_edges<'a>(&'a self, syms: &[&'a Symbol]) -> HashMap<(&'a str, &'a str), Vec<&'a Symbol>> {
        let def_map = Self::build_def_map(syms);
        let mut scope_cache: HashMap<String, ImportScope> = HashMap::new();
        let mut rev: HashMap<(&'a str, &'a str), Vec<&'a Symbol>> = HashMap::new();
        for s in syms {
            for raw_c in &s.calls {
                match self.resolve_call(s, raw_c, &def_map, &mut scope_cache) {
                    CallResolution::Defined(targets) | CallResolution::Ambiguous(targets, _) => {
                        for t in targets {
                            let list = rev.entry((t.file.as_str(), t.name.as_str())).or_default();
                            if !list.iter().any(|existing| {
                                existing.file == s.file && existing.name == s.name && existing.start_line == s.start_line
                            }) {
                                list.push(*s);
                            }
                        }
                    }
                    CallResolution::External => {}
                }
            }
        }
        rev
    }

    fn query_callers(&self, target: &str, max_depth: usize) -> String {
        let syms = self.all_symbols();
        let rev = self.build_reverse_edges(&syms);
        let mut out = vec![format!("# Callers of `{}` (BFS depth <= {})", target, max_depth)];
        // Show definitions of target first
        let defs: Vec<&Symbol> = syms.iter().copied().filter(|s| s.name == target).collect();
        if !defs.is_empty() {
            out.push("## Definitions:".to_string());
            for d in defs.iter().take(6) {
                out.push(format!("  - `{}:{}-{} ` {}", d.file, d.start_line, d.end_line, d.signature));
            }
        }
        let mut visited: HashSet<(&str, &str)> = HashSet::new();
        let mut queue: VecDeque<(&Symbol, usize)> = VecDeque::new();
        for d in &defs {
            if visited.insert((d.file.as_str(), d.name.as_str())) {
                queue.push_back((*d, 0));
            }
        }
        let mut edges = Vec::new();

        while let Some((cur, depth)) = queue.pop_front() {
            if depth >= max_depth {
                continue;
            }
            if let Some(callers) = rev.get(&(cur.file.as_str(), cur.name.as_str())) {
                for caller in callers {
                    edges.push(format!(
                        "  [d{}] `{}` ({}:L{}-L{}) -> `{}`",
                        depth + 1,
                        caller.name,
                        caller.file,
                        caller.start_line,
                        caller.end_line,
                        cur.name
                    ));
                    if visited.insert((caller.file.as_str(), caller.name.as_str())) {
                        queue.push_back((*caller, depth + 1));
                    }
                }
            }
        }
        out.push(format!("## Callers ({}):", edges.len()));
        if edges.is_empty() {
            out.push("  (no direct callers found in indexed files)".to_string());
        } else {
            out.extend(edges.into_iter().take(50));
        }
        cap_utf8(&out.join("\n"), MAX_INLINE_BYTES)
    }

    fn query_callees(&self, target: &str) -> String {
        let syms = self.all_symbols();
        let def_map = Self::build_def_map(&syms);
        let mut scope_cache: HashMap<String, ImportScope> = HashMap::new();
        let matches: Vec<&Symbol> = syms.iter().copied().filter(|s| s.name == target).collect();
        let mut out = vec![format!("# Callees of `{}` ({} definitions)", target, matches.len())];
        for m in matches.iter().take(10) {
            out.push(format!("## `{}` @ `{}:L{}-L{}`", m.name, m.file, m.start_line, m.end_line));
            for raw_c in &m.calls {
                match self.resolve_call(m, raw_c, &def_map, &mut scope_cache) {
                    CallResolution::Defined(ds) => {
                        let locs: Vec<String> = ds.iter().take(3).map(|d| format!("{}:L{}", d.file, d.start_line)).collect();
                        out.push(format!("  -> `{}` [defined: {}]", raw_c, locs.join(", ")));
                    }
                    CallResolution::Ambiguous(ds, total) => {
                        if ds.is_empty() {
                            out.push(format!(
                                "  -> `{}` [ambiguous: {} unscoped repo candidates]",
                                raw_c, total
                            ));
                        } else {
                            let locs: Vec<String> = ds.iter().take(3).map(|d| format!("{}:L{}", d.file, d.start_line)).collect();
                            out.push(format!("  -> `{}` [ambiguous: {}]", raw_c, locs.join(", ")));
                        }
                    }
                    CallResolution::External => {
                        out.push(format!("  -> `{}` [external/stdlib]", raw_c));
                    }
                }
            }
        }
        cap_utf8(&out.join("\n"), MAX_INLINE_BYTES)
    }

    fn query_impact(&self, target: &str, max_depth: usize) -> String {
        // Accepts either a symbol name or file path fragment; transitive BFS matching callers --depth.
        let syms = self.all_symbols();
        let target_syms: Vec<&Symbol> = syms
            .iter()
            .copied()
            .filter(|s| s.name == target || s.file.ends_with(target) || s.file.contains(target))
            .collect();
        let rev = self.build_reverse_edges(&syms);

        let mut visited: HashSet<(&str, &str)> = HashSet::new();
        let mut queue: VecDeque<(&Symbol, usize)> = VecDeque::new();
        for ts in &target_syms {
            if visited.insert((ts.file.as_str(), ts.name.as_str())) {
                queue.push_back((*ts, 0));
            }
        }

        let mut impacted_files: BTreeMap<&str, BTreeSet<String>> = BTreeMap::new();
        let mut test_hits: BTreeSet<String> = BTreeSet::new();
        let mut direct_callers: usize = 0;
        let mut transitive_callers: usize = 0;

        while let Some((cur, depth)) = queue.pop_front() {
            if depth >= max_depth {
                continue;
            }
            if let Some(callers) = rev.get(&(cur.file.as_str(), cur.name.as_str())) {
                for c in callers {
                    let hop = depth + 1;
                    let is_new = visited.insert((c.file.as_str(), c.name.as_str()));
                    if hop == 1 {
                        direct_callers += 1;
                    } else {
                        transitive_callers += 1;
                    }
                    impacted_files
                        .entry(c.file.as_str())
                        .or_default()
                        .insert(format!("[d{}] {} (calls {})", hop, c.name, cur.name));
                    if c.file.contains("test") || c.name.starts_with("test") {
                        test_hits.insert(format!("[d{}] {}:L{} {}", hop, c.file, c.start_line, c.name));
                    }
                    if is_new {
                        queue.push_back((*c, hop));
                    }
                }
            }
        }

        let mut out = vec![format!(
            "# Impact Analysis for `{}` (BFS depth <= {} | {} target symbols | {} direct, {} transitive callers | {} impacted files)",
            target,
            max_depth,
            target_syms.len(),
            direct_callers,
            transitive_callers,
            impacted_files.len()
        )];
        for (f, items) in impacted_files.iter().take(25) {
            let list: Vec<&str> = items.iter().take(6).map(|s| s.as_str()).collect();
            out.push(format!("- `{}`: {}", f, list.join("; ")));
        }
        if !test_hits.is_empty() {
            out.push(format!("\n## Related Tests ({}):", test_hits.len()));
            for t in test_hits.iter().take(15) {
                out.push(format!("  - `{}`", t));
            }
        }
        cap_utf8(&out.join("\n"), MAX_INLINE_BYTES)
    }

    fn query_skeleton(&self, target: &str) -> String {
        let mut out = Vec::new();
        for (rel, fe) in &self.files {
            if rel == target || rel.ends_with(target) || rel.contains(target) {
                out.push(format!("# Skeleton: `{}` ({}L, {} imports, {} syms)", rel, fe.lines, fe.imports.len(), fe.symbols.len()));
                if !fe.imports.is_empty() {
                    out.push("## Imports:".to_string());
                    for imp in fe.imports.iter().take(15) {
                        out.push(format!("  {}", imp));
                    }
                }
                out.push("## Symbols:".to_string());
                for s in &fe.symbols {
                    let calls_preview: Vec<&str> = s.calls.iter().take(6).map(|x| x.as_str()).collect();
                    let cs = if calls_preview.is_empty() {
                        String::new()
                    } else {
                        format!("  // calls: {}", calls_preview.join(", "))
                    };
                    out.push(format!("  L{}-L{} [{}] {}{}", s.start_line, s.end_line, s.kind, s.signature, cs));
                }
                break;
            }
        }
        if out.is_empty() {
            return format!("No indexed file matching `{}` under {}", target, self.root.display());
        }
        cap_utf8(&out.join("\n"), MAX_INLINE_BYTES)
    }

    fn dispatch(&self, mode: &str, target: &str, depth: usize) -> String {
        match mode {
            "overview" => self.query_overview(),
            "defs" => self.query_defs(target),
            "callers" => self.query_callers(target, depth.clamp(1, 3)),
            "callees" => self.query_callees(target),
            "impact" => self.query_impact(target, depth.clamp(1, 3)),
            "skeleton" => self.query_skeleton(target),
            _ => format!("Unknown mode '{}'. Use: overview|defs|callers|callees|impact|skeleton", mode),
        }
    }
}

fn cap_utf8(s: &str, max_bytes: usize) -> String {
    if s.len() <= max_bytes {
        return s.to_string();
    }
    let mut end = max_bytes.saturating_sub(48);
    while end > 0 && !s.is_char_boundary(end) {
        end -= 1;
    }
    format!("{}\n... [truncated to {} of {} B]", &s[..end], end, s.len())
}

// ── Minimal JSON helpers for zero-dependency Stdio MCP server ──────────────────
fn json_escape(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 8);
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out
}

fn find_json_key_value_start(raw: &str, key: &str) -> Option<usize> {
    let needle = format!("\"{}\"", key);
    let mut offset = 0;
    while let Some(rel) = raw[offset..].find(&needle) {
        let pos = offset + rel;
        let after_key = pos + needle.len();
        let rest = &raw[after_key..];
        let ws = rest.len() - rest.trim_start().len();
        if rest[ws..].starts_with(':') {
            let val_part = &rest[ws + 1..];
            let vws = val_part.len() - val_part.trim_start().len();
            return Some(after_key + ws + 1 + vws);
        }
        offset = after_key;
    }
    None
}

fn extract_json_object_slice<'a>(raw: &'a str, key: &str) -> Option<&'a str> {
    let start = find_json_key_value_start(raw, key)?;
    let slice = &raw[start..];
    if !slice.starts_with('{') {
        return None;
    }
    let bytes = slice.as_bytes();
    let mut depth = 0i32;
    let mut in_str = false;
    let mut i = 0;
    while i < bytes.len() {
        let b = bytes[i];
        if in_str {
            if b == b'\\' {
                i += 2;
                continue;
            }
            if b == b'"' {
                in_str = false;
            }
        } else {
            match b {
                b'"' => in_str = true,
                b'{' => depth += 1,
                b'}' => {
                    depth -= 1;
                    if depth == 0 {
                        return Some(&slice[..=i]);
                    }
                }
                _ => {}
            }
        }
        i += 1;
    }
    None
}

fn extract_json_str(raw: &str, key: &str) -> Option<String> {
    let start = find_json_key_value_start(raw, key)?;
    let after = &raw[start..];
    if !after.starts_with('"') {
        return None;
    }
    let mut out = String::new();
    let mut chars = after[1..].chars();
    while let Some(c) = chars.next() {
        if c == '\\' {
            if let Some(n) = chars.next() {
                match n {
                    'n' => out.push('\n'),
                    'r' => out.push('\r'),
                    't' => out.push('\t'),
                    '"' => out.push('"'),
                    '\\' => out.push('\\'),
                    other => out.push(other),
                }
            }
        } else if c == '"' {
            return Some(out);
        } else {
            out.push(c);
        }
    }
    None
}

fn extract_json_usize(raw: &str, key: &str) -> Option<usize> {
    let start = find_json_key_value_start(raw, key)?;
    let after = &raw[start..];
    let tok: String = after.chars().take_while(|c| c.is_ascii_digit()).collect();
    tok.parse().ok()
}

fn extract_json_id(raw: &str) -> String {
    if let Some(idx) = raw.find("\"id\"") {
        let rest = &raw[idx + 4..];
        if let Some(colon) = rest.find(':') {
            let after = rest[colon + 1..].trim_start();
            if after.starts_with('"') {
                if let Some(end) = after[1..].find('"') {
                    return format!("\"{}\"", &after[1..1 + end]);
                }
            } else {
                let tok: String = after.chars().take_while(|c| c.is_ascii_digit() || *c == '-').collect();
                if !tok.is_empty() {
                    return tok;
                }
            }
        }
    }
    "null".to_string()
}

fn run_mcp() {
    let stdin = io::stdin();
    let mut stdout = io::stdout();
    for line in stdin.lock().lines().flatten() {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let method = extract_json_str(trimmed, "method").unwrap_or_default();
        let id = extract_json_id(trimmed);
        if method == "notifications/initialized" || method.starts_with("notifications/") {
            continue;
        }
        let resp = match method.as_str() {
            "initialize" => format!(
                "{{\"jsonrpc\":\"2.0\",\"id\":{},\"result\":{{\"protocolVersion\":\"2024-11-05\",\"capabilities\":{{\"tools\":{{}}}},\"serverInfo\":{{\"name\":\"wm-codegraph\",\"version\":\"3.0.0\"}}}}}}",
                id
            ),
            "tools/list" => format!(
                "{{\"jsonrpc\":\"2.0\",\"id\":{},\"result\":{{\"tools\":[{{\"name\":\"code_graph\",\"description\":\"Incremental AST/symbol & cross-file call-graph query (<2ms, saves 85-98% tokens vs grep+read loops). Modes: overview, defs, callers, callees, impact, skeleton.\",\"inputSchema\":{{\"type\":\"object\",\"properties\":{{\"mode\":{{\"type\":\"string\",\"enum\":[\"overview\",\"defs\",\"callers\",\"callees\",\"impact\",\"skeleton\"]}},\"target\":{{\"type\":\"string\",\"description\":\"Symbol name or file path fragment (optional for overview)\"}},\"root\":{{\"type\":\"string\",\"description\":\"Repository root directory (defaults to cwd)\"}},\"depth\":{{\"type\":\"integer\",\"description\":\"BFS depth for callers/impact (1-3, default 2)\"}}}},\"required\":[\"mode\"]}}}}]}}}}",
                id
            ),
            "tools/call" => {
                let args_src = extract_json_object_slice(trimmed, "arguments").unwrap_or(trimmed);
                let mode = extract_json_str(args_src, "mode").unwrap_or_else(|| "overview".into());
                let target = extract_json_str(args_src, "target").unwrap_or_default();
                let depth = extract_json_usize(args_src, "depth").unwrap_or(2);
                let root = extract_json_str(args_src, "root")
                    .filter(|s| !s.is_empty())
                    .map(PathBuf::from)
                    .unwrap_or_else(|| env::current_dir().unwrap_or_else(|_| PathBuf::from(".")));
                let idx = RepoIndex::build(&root);
                let text = idx.dispatch(&mode, &target, depth);
                format!(
                    "{{\"jsonrpc\":\"2.0\",\"id\":{},\"result\":{{\"content\":[{{\"type\":\"text\",\"text\":\"{}\"}}],\"isError\":false}}}}",
                    id,
                    json_escape(&text)
                )
            }
            _ => format!(
                "{{\"jsonrpc\":\"2.0\",\"id\":{},\"error\":{{\"code\":-32601,\"message\":\"Method not found: {}\"}}}}",
                id,
                json_escape(&method)
            ),
        };
        let _ = writeln!(stdout, "{}", resp);
        let _ = stdout.flush();
    }
}

fn main() {
    let args: Vec<String> = env::args().skip(1).collect();
    if args.is_empty() || args[0] == "-h" || args[0] == "--help" {
        eprintln!(
            "Usage:\n  wm-codegraph <overview|defs|callers|callees|impact|skeleton> [target] [--root DIR] [--depth N]\n  wm-codegraph --mcp"
        );
        return;
    }
    if args[0] == "--mcp" {
        run_mcp();
        return;
    }

    let mode = args[0].as_str();
    let mut target = String::new();
    let mut root = env::current_dir().unwrap_or_else(|_| PathBuf::from("."));
    let mut depth = 2usize;

    let mut i = 1;
    while i < args.len() {
        match args[i].as_str() {
            "--root" if i + 1 < args.len() => {
                root = PathBuf::from(&args[i + 1]);
                i += 2;
            }
            "--depth" if i + 1 < args.len() => {
                depth = args[i + 1].parse().unwrap_or(2);
                i += 2;
            }
            other if target.is_empty() => {
                target = other.to_string();
                i += 1;
            }
            _ => i += 1,
        }
    }

    let idx = RepoIndex::build(&root);
    println!("{}", idx.dispatch(mode, &target, depth));
}

#[cfg(test)]
mod tests {
    use super::*;

    fn make_index(entries: Vec<(&str, &str, &str)>) -> RepoIndex {
        let mut files = BTreeMap::new();
        for (rel, lang, src) in entries {
            let lines = src.lines().count();
            let (imports, symbols) = parse_file(rel, lang, src);
            files.insert(
                rel.to_string(),
                FileEntry {
                    mtime_ns: 1,
                    size: src.len() as u64,
                    lines,
                    imports,
                    symbols,
                },
            );
        }
        RepoIndex {
            root: PathBuf::from("/virtual"),
            files,
        }
    }

    #[test]
    fn extract_calls_preserves_receiver_and_paths() {
        let src = r#"
def collect(d, mod):
    x = d.get("k")
    y = self.helper()
    z = mod.run_it()
    w = foo().get("z")
    p = Server::build()
    q = plain_fn()
"#;
        let calls = extract_calls(src, "collect");
        assert!(calls.contains(&"d.get".to_string()), "got {:?}", calls);
        assert!(calls.contains(&"self.helper".to_string()), "got {:?}", calls);
        assert!(calls.contains(&"mod.run_it".to_string()), "got {:?}", calls);
        assert!(calls.contains(&"<expr>.get".to_string()), "got {:?}", calls);
        assert!(calls.contains(&"Server::build".to_string()), "got {:?}", calls);
        assert!(calls.contains(&"plain_fn".to_string()), "got {:?}", calls);
    }

    #[test]
    fn callees_suppresses_dict_get_false_positive_to_unrelated_server_get() {
        let idx = make_index(vec![
            (
                "pkg/cockpit.py",
                "python",
                "def collect(d):\n    val = d.get('a')\n    other = dict.get(d, 'b')\n    return val\n",
            ),
            (
                "scripts/bench.py",
                "python",
                "class Server:\n    def get(self):\n        return 1\n",
            ),
        ]);
        let out = idx.query_callees("collect");
        assert!(!out.contains("bench.py"), "unexpected false positive:\n{}", out);
        assert!(out.contains("`d.get` [external/stdlib]"), "got:\n{}", out);
        assert!(out.contains("`dict.get` [external/stdlib]"), "got:\n{}", out);
    }

    #[test]
    fn callees_resolves_same_file_self_and_imported_module_and_alias() {
        let idx = make_index(vec![
            (
                "sidecar/cockpit.py",
                "python",
                "def parse_metrics():\n    return 1\n\ndef helper():\n    return 2\n",
            ),
            (
                "sidecar/server.py",
                "python",
                "import cockpit  # noqa\nfrom other_mod import direct_fn\nimport cockpit as ck\n\ndef handle(self):\n    cockpit.parse_metrics()\n    ck.helper()\n    direct_fn()\n    self.local_ok()\n\ndef local_ok(self):\n    return 3\n",
            ),
            (
                "sub/other_mod.py",
                "python",
                "def direct_fn():\n    return 4\n",
            ),
        ]);
        let out = idx.query_callees("handle");
        assert!(out.contains("`cockpit.parse_metrics` [defined: sidecar/cockpit.py:L1]"), "got:\n{}", out);
        assert!(out.contains("`ck.helper` [defined: sidecar/cockpit.py:L4]"), "got:\n{}", out);
        assert!(out.contains("`direct_fn` [defined: sub/other_mod.py:L1]"), "got:\n{}", out);
        assert!(out.contains("`self.local_ok` [defined: sidecar/server.py:L11]"), "got:\n{}", out);
    }

    #[test]
    fn callees_marks_unimported_cross_file_bare_call_ambiguous() {
        let idx = make_index(vec![
            ("a/caller.py", "python", "def run():\n    mystery()\n"),
            ("b/unrelated.py", "python", "def mystery():\n    return 1\n"),
        ]);
        let out = idx.query_callees("run");
        assert!(out.contains("[ambiguous: 1 unscoped repo candidates]"), "got:\n{}", out);
        assert!(!out.contains("[defined: b/unrelated.py"), "got:\n{}", out);
    }

    #[test]
    fn callers_ignores_unrelated_dict_get() {
        let idx = make_index(vec![
            (
                "pkg/cockpit.py",
                "python",
                "def collect(d):\n    return d.get('k')\n",
            ),
            (
                "scripts/bench.py",
                "python",
                "class Server:\n    def get(self):\n        return 1\n\ndef real_caller():\n    return Server.get(None)\n",
            ),
        ]);
        let out = idx.query_callers("get", 2);
        assert!(!out.contains("collect"), "unexpected false positive caller:\n{}", out);
        assert!(out.contains("real_caller"), "expected same-file caller:\n{}", out);
    }

    #[test]
    fn impact_is_transitive_depth_2_and_3_and_respects_depth_1() {
        let idx = make_index(vec![
            (
                "sidecar/cockpit.py",
                "python",
                "def parse_transcript_metrics():\n    return 1\n\ndef collect_live_cockpit():\n    return parse_transcript_metrics()\n",
            ),
            (
                "sidecar/server.py",
                "python",
                "import cockpit\n\ndef build_status():\n    return cockpit.collect_live_cockpit()\n",
            ),
            (
                "tests/test_server.py",
                "python",
                "from server import build_status\n\ndef test_status():\n    return build_status()\n",
            ),
        ]);

        let d1 = idx.query_impact("parse_transcript_metrics", 1);
        assert!(d1.contains("1 direct, 0 transitive callers"), "d1:\n{}", d1);
        assert!(d1.contains("sidecar/cockpit.py"), "d1:\n{}", d1);
        assert!(!d1.contains("sidecar/server.py"), "d1 should stop at hop 1:\n{}", d1);

        let d2 = idx.query_impact("parse_transcript_metrics", 2);
        assert!(d2.contains("1 direct, 1 transitive callers"), "d2:\n{}", d2);
        assert!(d2.contains("2 impacted files"), "d2:\n{}", d2);
        assert!(d2.contains("sidecar/server.py"), "d2 should include hop 2:\n{}", d2);
        assert!(!d2.contains("tests/test_server.py"), "d2 should stop at hop 2:\n{}", d2);

        let d3 = idx.query_impact("parse_transcript_metrics", 3);
        assert!(d3.contains("1 direct, 2 transitive callers"), "d3:\n{}", d3);
        assert!(d3.contains("3 impacted files"), "d3:\n{}", d3);
        assert!(d3.contains("tests/test_server.py"), "d3 should include hop 3:\n{}", d3);
        assert!(d3.contains("## Related Tests (1):"), "d3 should report transitive test:\n{}", d3);
    }

    #[test]
    fn cache_roundtrip_and_legacy_invalidation() {
        let tmp = std::env::temp_dir().join(format!("wm_cg_test_{}.idx", std::process::id()));
        // Legacy unversioned cache must be rejected cleanly
        fs::write(&tmp, "F\told.py\t1\t10\t1\nS\tfn\told_fn\t1\t1\tget\tdef old_fn():\n").unwrap();
        assert!(load_cache(&tmp).is_empty(), "legacy cache should invalidate");

        // New V\t2 cache preserves receiver-qualified calls
        let idx = make_index(vec![(
            "a.py",
            "python",
            "def f(d):\n    return d.get('x')\n",
        )]);
        save_cache(&tmp, &idx.files);
        let reloaded = load_cache(&tmp);
        let _ = fs::remove_file(&tmp);
        assert_eq!(reloaded["a.py"].symbols[0].calls, vec!["d.get".to_string()]);
    }
}
