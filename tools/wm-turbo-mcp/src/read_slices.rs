use crate::util::{
    CorruptedItem, DEFAULT_INLINE_MAX_BYTES, ParsedArray, char_count, clamp_int,
    describe_value_type, fit_sections_to_byte_budget, format_corrupted_array_error,
    parse_maybe_json_array, read_text_file, relative_posix, resolve_path,
};
use regex::Regex;
use serde_json::{Map, Value};
use std::collections::HashMap;
use std::env;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

const MAX_OUTLINES: usize = 40;
const MAX_SLICE_FILES: usize = 30;
const SLICE_TRUNCATION_TIP: &str = "\n[tip: MCP responses are hard-capped <=8.8KB inline; for >150 lines across files, use parallel read_file(StartLine, EndLine) (46KB/call, 0 remote check)]";
const OUTLINE_BATCH_TIP: &str = "\n[tip: outlining >20 files in one call truncates symbols; prefer 10-20 files/batch for fuller outlines]";

#[derive(Clone)]
struct SymbolEntry {
    kind: String,
    name: String,
    start_line: usize,
    end_line: usize,
    depth: usize,
}

fn find_brace_block_end(lines: &[&str], start_idx: usize) -> usize {
    let mut depth: i32 = 0;
    let mut seen_open = false;
    let mut in_block_comment = false;
    for (idx, line) in lines.iter().enumerate().skip(start_idx) {
        let bytes = line.as_bytes();
        let mut i = 0;
        let mut in_str: Option<u8> = None;
        while i < bytes.len() {
            if in_block_comment {
                if i + 1 < bytes.len() && bytes[i] == b'*' && bytes[i + 1] == b'/' {
                    in_block_comment = false;
                    i += 2;
                } else {
                    i += 1;
                }
                continue;
            }
            if let Some(q) = in_str {
                if bytes[i] == b'\\' && i + 1 < bytes.len() {
                    i += 2;
                    continue;
                }
                if bytes[i] == q {
                    in_str = None;
                }
                i += 1;
                continue;
            }
            if i + 1 < bytes.len() && bytes[i] == b'/' && bytes[i + 1] == b'/' {
                break;
            }
            if i + 1 < bytes.len() && bytes[i] == b'/' && bytes[i + 1] == b'*' {
                in_block_comment = true;
                i += 2;
                continue;
            }
            if matches!(bytes[i], b'"' | b'\'' | b'`') {
                in_str = Some(bytes[i]);
                i += 1;
                continue;
            }
            if bytes[i] == b'{' {
                depth += 1;
                seen_open = true;
            } else if bytes[i] == b'}' {
                depth -= 1;
                if seen_open && depth <= 0 {
                    return idx + 1;
                }
            }
            i += 1;
        }
        if !seen_open && idx > start_idx + 4 {
            return start_idx + 1;
        }
    }
    start_idx + 1
}

fn find_indent_block_end(lines: &[&str], start_idx: usize, base_indent: usize) -> usize {
    let mut end_line = start_idx + 1;
    for (idx, line) in lines.iter().enumerate().skip(start_idx + 1) {
        let trimmed = line.trim();
        if trimmed.is_empty() || trimmed.starts_with('#') {
            continue;
        }
        let indent = line.len() - line.trim_start_matches([' ', '\t']).len();
        if indent <= base_indent {
            break;
        }
        end_line = idx + 1;
    }
    end_line
}

fn extract_ts_js(lines: &[&str]) -> Vec<SymbolEntry> {
    static RE_DECL: OnceLock<Regex> = OnceLock::new();
    static RE_CONST_FN: OnceLock<Regex> = OnceLock::new();
    static RE_METHOD: OnceLock<Regex> = OnceLock::new();

    let re_decl = RE_DECL.get_or_init(|| {
        Regex::new(r"^(?:export\s+(?:default\s+)?)?(?:declare\s+)?(?:abstract\s+)?(?:async\s+)?(function\*?|class|interface|type|enum)\s+([A-Za-z_$][\w$]*)").unwrap()
    });
    let re_const = RE_CONST_FN.get_or_init(|| {
        Regex::new(r"^(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s+)?(?:\(|[A-Za-z_$][\w$]*\s*=>|function\b)").unwrap()
    });
    let re_method = RE_METHOD.get_or_init(|| {
        Regex::new(r"^\s{2,}(?:(?:public|private|protected|static|readonly|override|abstract|async|get|set)\s+)*([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*\(").unwrap()
    });

    let mut syms = Vec::new();
    let mut class_end = 0usize;
    for (i, raw) in lines.iter().enumerate() {
        let trimmed = raw.trim();
        let ln = i + 1;
        if trimmed.is_empty() || trimmed.starts_with("//") || trimmed.starts_with('*') {
            continue;
        }
        let indent = raw.len() - raw.trim_start().len();
        if indent == 0 {
            if let Some(c) = re_decl.captures(trimmed) {
                let kind = c.get(1).unwrap().as_str().trim_end_matches('*');
                let name = c.get(2).unwrap().as_str();
                let end = if kind == "type" && !trimmed.contains('{') {
                    ln
                } else {
                    find_brace_block_end(lines, i)
                };
                if kind == "class" {
                    class_end = end;
                }
                syms.push(SymbolEntry {
                    kind: kind.into(),
                    name: name.into(),
                    start_line: ln,
                    end_line: end,
                    depth: 0,
                });
                continue;
            }
            if let Some(c) = re_const.captures(trimmed) {
                let name = c.get(1).unwrap().as_str();
                let end = find_brace_block_end(lines, i);
                syms.push(SymbolEntry {
                    kind: "function".into(),
                    name: name.into(),
                    start_line: ln,
                    end_line: end,
                    depth: 0,
                });
                continue;
            }
        } else if ln <= class_end {
            if let Some(c) = re_method.captures(raw) {
                let name = c.get(1).unwrap().as_str();
                if !matches!(
                    name,
                    "if" | "for" | "while" | "switch" | "catch" | "return" | "throw" | "new"
                ) && raw.contains('{')
                {
                    let end = find_brace_block_end(lines, i);
                    syms.push(SymbolEntry {
                        kind: "method".into(),
                        name: name.into(),
                        start_line: ln,
                        end_line: end,
                        depth: 1,
                    });
                }
            }
        }
    }
    syms
}

fn extract_python(lines: &[&str]) -> Vec<SymbolEntry> {
    static RE: OnceLock<Regex> = OnceLock::new();
    let re = RE.get_or_init(|| {
        Regex::new(r"^(\s*)(?:async\s+)?(def|class)\s+([A-Za-z_]\w*)").unwrap()
    });
    let mut syms = Vec::new();
    let mut class_stack: Vec<(usize, usize)> = Vec::new();
    for (i, line) in lines.iter().enumerate() {
        let ln = i + 1;
        while let Some(&(_, end_l)) = class_stack.last() {
            if ln > end_l {
                class_stack.pop();
            } else {
                break;
            }
        }
        if let Some(c) = re.captures(line) {
            let indent = c.get(1).unwrap().as_str().len();
            let kw = c.get(2).unwrap().as_str();
            let name = c.get(3).unwrap().as_str();
            let end = find_indent_block_end(lines, i, indent);
            let depth = if indent == 0 {
                0
            } else if !class_stack.is_empty() {
                1
            } else {
                continue;
            };
            let kind = if kw == "class" {
                class_stack.push((indent, end));
                "class"
            } else if depth > 0 {
                "method"
            } else {
                "def"
            };
            syms.push(SymbolEntry {
                kind: kind.into(),
                name: name.into(),
                start_line: ln,
                end_line: end,
                depth,
            });
        }
    }
    syms
}

fn extract_rust(lines: &[&str]) -> Vec<SymbolEntry> {
    static RE_TOP: OnceLock<Regex> = OnceLock::new();
    static RE_IMPL: OnceLock<Regex> = OnceLock::new();
    static RE_FN: OnceLock<Regex> = OnceLock::new();

    let re_top = RE_TOP.get_or_init(|| {
        Regex::new(r"^(?:pub(?:\([^)]*\))?\s+)?(?:unsafe\s+)?(?:async\s+)?(?:const\s+)?(fn|struct|enum|trait|mod|type|macro_rules!)\s+([A-Za-z_]\w*)").unwrap()
    });
    let re_impl = RE_IMPL.get_or_init(|| {
        Regex::new(r"^(?:unsafe\s+)?impl(?:<[^>]*>)?\s+([^{]+)").unwrap()
    });
    let re_fn = RE_FN.get_or_init(|| {
        Regex::new(r"^\s{2,}(?:pub(?:\([^)]*\))?\s+)?(?:unsafe\s+)?(?:async\s+)?(?:const\s+)?fn\s+([A-Za-z_]\w*)").unwrap()
    });

    let mut syms = Vec::new();
    let mut impl_end = 0usize;
    for (i, line) in lines.iter().enumerate() {
        let ln = i + 1;
        let trimmed = line.trim();
        if trimmed.is_empty() || trimmed.starts_with("//") {
            continue;
        }
        let indent = line.len() - line.trim_start().len();
        if indent == 0 {
            if let Some(c) = re_top.captures(trimmed) {
                let kind = c.get(1).unwrap().as_str();
                let name = c.get(2).unwrap().as_str();
                let end = if kind == "type" && !trimmed.contains('{') {
                    ln
                } else {
                    find_brace_block_end(lines, i)
                };
                syms.push(SymbolEntry {
                    kind: kind.into(),
                    name: name.into(),
                    start_line: ln,
                    end_line: end,
                    depth: 0,
                });
                continue;
            }
            if let Some(c) = re_impl.captures(trimmed) {
                let name = c.get(1).unwrap().as_str().trim().trim_end_matches("where").trim();
                let end = find_brace_block_end(lines, i);
                impl_end = end;
                syms.push(SymbolEntry {
                    kind: "impl".into(),
                    name: name.into(),
                    start_line: ln,
                    end_line: end,
                    depth: 0,
                });
            }
        } else if ln <= impl_end {
            if let Some(c) = re_fn.captures(line) {
                let name = c.get(1).unwrap().as_str();
                let end = find_brace_block_end(lines, i);
                syms.push(SymbolEntry {
                    kind: "fn".into(),
                    name: name.into(),
                    start_line: ln,
                    end_line: end,
                    depth: 1,
                });
            }
        }
    }
    syms
}

fn extract_go(lines: &[&str]) -> Vec<SymbolEntry> {
    static RE_FN: OnceLock<Regex> = OnceLock::new();
    static RE_TY: OnceLock<Regex> = OnceLock::new();
    let re_fn = RE_FN.get_or_init(|| {
        Regex::new(r"^func\s+(?:\(([^)]+)\)\s+)?([A-Za-z_]\w*)\s*\(").unwrap()
    });
    let re_ty = RE_TY.get_or_init(|| {
        Regex::new(r"^type\s+([A-Za-z_]\w*)\s+(struct|interface|\S+)").unwrap()
    });
    let mut syms = Vec::new();
    for (i, line) in lines.iter().enumerate() {
        let ln = i + 1;
        if let Some(c) = re_fn.captures(line) {
            let name = match c.get(1) {
                Some(recv) => format!("({}) {}", recv.as_str().trim(), c.get(2).unwrap().as_str()),
                None => c.get(2).unwrap().as_str().to_string(),
            };
            let end = find_brace_block_end(lines, i);
            syms.push(SymbolEntry {
                kind: "func".into(),
                name,
                start_line: ln,
                end_line: end,
                depth: 0,
            });
        } else if let Some(c) = re_ty.captures(line) {
            let name = c.get(1).unwrap().as_str();
            let kw = c.get(2).unwrap().as_str();
            let end = if kw == "struct" || kw == "interface" {
                find_brace_block_end(lines, i)
            } else {
                ln
            };
            syms.push(SymbolEntry {
                kind: if kw == "struct" || kw == "interface" {
                    kw.into()
                } else {
                    "type".into()
                },
                name: name.into(),
                start_line: ln,
                end_line: end,
                depth: 0,
            });
        }
    }
    syms
}

fn extract_c_like(lines: &[&str]) -> Vec<SymbolEntry> {
    static RE_TYPE: OnceLock<Regex> = OnceLock::new();
    static RE_FN: OnceLock<Regex> = OnceLock::new();
    let re_type = RE_TYPE.get_or_init(|| {
        Regex::new(r"^\s*(?:(?:public|private|protected|internal|final|abstract|static|sealed|open|data|readonly|partial)\s+)*(class|interface|enum|record|struct|namespace)\s+([A-Za-z_]\w*)").unwrap()
    });
    let re_fn = RE_FN.get_or_init(|| {
        Regex::new(r"^\s*(?:(?:public|private|protected|internal|static|final|abstract|virtual|override|synchronized|async|inline|extern|const|constexpr|suspend|fun|func|function)\s+)*(?:[\w<>\[\],.?*&:\s]+\s+)?([A-Za-z_]\w*)\s*\([^;]*\)\s*(?:throws\s+[\w,\s]+)?\{").unwrap()
    });
    let mut syms = Vec::new();
    for (i, line) in lines.iter().enumerate() {
        let ln = i + 1;
        let t = line.trim();
        if t.is_empty() || t.starts_with("//") || t.starts_with('*') || t.starts_with('#') {
            continue;
        }
        let indent = line.len() - line.trim_start().len();
        if let Some(c) = re_type.captures(line) {
            let kind = c.get(1).unwrap().as_str();
            let name = c.get(2).unwrap().as_str();
            let end = find_brace_block_end(lines, i);
            syms.push(SymbolEntry {
                kind: kind.into(),
                name: name.into(),
                start_line: ln,
                end_line: end,
                depth: if indent > 0 { 1 } else { 0 },
            });
        } else if let Some(c) = re_fn.captures(line) {
            let name = c.get(1).unwrap().as_str();
            if matches!(
                name,
                "if" | "for" | "while" | "switch" | "catch" | "synchronized" | "using" | "lock"
            ) {
                continue;
            }
            let end = find_brace_block_end(lines, i);
            syms.push(SymbolEntry {
                kind: if indent > 0 { "method".into() } else { "fn".into() },
                name: name.into(),
                start_line: ln,
                end_line: end,
                depth: if indent > 0 { 1 } else { 0 },
            });
        }
    }
    syms
}

fn extract_gdscript(lines: &[&str]) -> Vec<SymbolEntry> {
    static RE: OnceLock<Regex> = OnceLock::new();
    let re = RE.get_or_init(|| {
        Regex::new(r"^(\s*)(?:static\s+)?(func|class|signal|enum|class_name)\s+([A-Za-z_]\w*)").unwrap()
    });
    let mut syms = Vec::new();
    for (i, line) in lines.iter().enumerate() {
        let ln = i + 1;
        if let Some(c) = re.captures(line) {
            let indent = c.get(1).unwrap().as_str().len();
            let kw = c.get(2).unwrap().as_str();
            let name = c.get(3).unwrap().as_str();
            let end = if matches!(kw, "func" | "class" | "enum") {
                find_indent_block_end(lines, i, indent)
            } else {
                ln
            };
            syms.push(SymbolEntry {
                kind: kw.into(),
                name: name.into(),
                start_line: ln,
                end_line: end,
                depth: if indent > 0 { 1 } else { 0 },
            });
        }
    }
    syms
}

fn extract_shell(lines: &[&str]) -> Vec<SymbolEntry> {
    static RE: OnceLock<Regex> = OnceLock::new();
    let re = RE.get_or_init(|| {
        Regex::new(r"^(?:function\s+)?([A-Za-z_][\w-]*)\s*\(\s*\)\s*\{?|^function\s+([A-Za-z_][\w-]*)\s*\{").unwrap()
    });
    let mut syms = Vec::new();
    for (i, line) in lines.iter().enumerate() {
        if let Some(c) = re.captures(line) {
            let name = c.get(1).or_else(|| c.get(2)).unwrap().as_str();
            let end = find_brace_block_end(lines, i);
            syms.push(SymbolEntry {
                kind: "function".into(),
                name: name.into(),
                start_line: i + 1,
                end_line: end,
                depth: 0,
            });
        }
    }
    syms
}

fn extract_markdown(lines: &[&str]) -> Vec<SymbolEntry> {
    let mut syms = Vec::new();
    let mut in_fence = false;
    for (i, line) in lines.iter().enumerate() {
        let t = line.trim();
        if t.starts_with("```") || t.starts_with("~~~") {
            in_fence = !in_fence;
            continue;
        }
        if in_fence {
            continue;
        }
        if t.starts_with('#') {
            let hashes = t.bytes().take_while(|&b| b == b'#').count();
            if (1..=6).contains(&hashes) && t.as_bytes().get(hashes) == Some(&b' ') {
                let title = t[hashes + 1..].trim().trim_end_matches('#').trim();
                if !title.is_empty() {
                    syms.push(SymbolEntry {
                        kind: format!("h{hashes}"),
                        name: title.into(),
                        start_line: i + 1,
                        end_line: i + 1,
                        depth: hashes.saturating_sub(1).min(2),
                    });
                }
            }
        }
    }
    syms
}

fn extract_json_yaml(lines: &[&str], is_json: bool) -> Vec<SymbolEntry> {
    static RE_JSON: OnceLock<Regex> = OnceLock::new();
    static RE_YAML: OnceLock<Regex> = OnceLock::new();
    let mut syms = Vec::new();
    if is_json {
        let re = RE_JSON.get_or_init(|| Regex::new(r#"^  "([^"]+)"\s*:"#).unwrap());
        for (i, line) in lines.iter().enumerate() {
            if let Some(c) = re.captures(line) {
                let name = c.get(1).unwrap().as_str();
                let end = if line.contains('{') {
                    find_brace_block_end(lines, i)
                } else {
                    i + 1
                };
                syms.push(SymbolEntry {
                    kind: "key".into(),
                    name: name.into(),
                    start_line: i + 1,
                    end_line: end,
                    depth: 0,
                });
            }
        }
    } else {
        let re = RE_YAML.get_or_init(|| Regex::new(r"^([A-Za-z0-9_.\-/]+)\s*:").unwrap());
        for (i, line) in lines.iter().enumerate() {
            if let Some(c) = re.captures(line) {
                let name = c.get(1).unwrap().as_str();
                let end = find_indent_block_end(lines, i, 0);
                syms.push(SymbolEntry {
                    kind: "section".into(),
                    name: name.into(),
                    start_line: i + 1,
                    end_line: end,
                    depth: 0,
                });
            }
        }
    }
    syms
}

fn extract_css(lines: &[&str]) -> Vec<SymbolEntry> {
    static RE: OnceLock<Regex> = OnceLock::new();
    let re = RE.get_or_init(|| Regex::new(r"^(@[\w-]+[^{]*|[.#A-Za-z_][^{};]*)\{").unwrap());
    let mut syms = Vec::new();
    for (i, line) in lines.iter().enumerate() {
        let t = line.trim();
        if t.starts_with("/*") || t.starts_with('*') || t.starts_with("//") {
            continue;
        }
        if line.len() == t.len() {
            if let Some(c) = re.captures(t) {
                let sel = c.get(1).unwrap().as_str().trim();
                let kind = if sel.starts_with('@') { "at-rule" } else { "rule" };
                let end = find_brace_block_end(lines, i);
                syms.push(SymbolEntry {
                    kind: kind.into(),
                    name: sel.chars().take(64).collect(),
                    start_line: i + 1,
                    end_line: end,
                    depth: 0,
                });
            }
        }
    }
    syms
}

fn extract_sfc(lines: &[&str]) -> Vec<SymbolEntry> {
    let mut syms = Vec::new();
    let mut i = 0;
    while i < lines.len() {
        let t = lines[i].trim();
        if t.starts_with("<script") || t.starts_with("<template") || t.starts_with("<style") {
            let tag = if t.starts_with("<script") {
                "script"
            } else if t.starts_with("<template") {
                "template"
            } else {
                "style"
            };
            let close = format!("</{tag}>");
            let mut end = i;
            for (j, l) in lines.iter().enumerate().skip(i + 1) {
                if l.contains(&close) {
                    end = j;
                    break;
                }
            }
            syms.push(SymbolEntry {
                kind: "block".into(),
                name: format!("<{tag}>"),
                start_line: i + 1,
                end_line: end + 1,
                depth: 0,
            });
            if tag == "script" && end > i + 1 {
                let inner = extract_ts_js(&lines[i + 1..end]);
                for mut s in inner {
                    s.start_line += i + 1;
                    s.end_line += i + 1;
                    s.depth = (s.depth + 1).min(2);
                    syms.push(s);
                }
            }
            i = end + 1;
            continue;
        }
        i += 1;
    }
    syms
}

fn extract_symbols_from_lines(abs_path: &Path, lines: &[&str]) -> Vec<SymbolEntry> {
    let ext = abs_path
        .extension()
        .map(|e| e.to_string_lossy().to_ascii_lowercase())
        .unwrap_or_default();
    match ext.as_str() {
        "ts" | "tsx" | "mts" | "cts" | "js" | "jsx" | "mjs" | "cjs" => extract_ts_js(lines),
        "py" | "pyi" => extract_python(lines),
        "rs" => extract_rust(lines),
        "go" => extract_go(lines),
        "gd" => extract_gdscript(lines),
        "java" | "kt" | "kts" | "cs" | "c" | "h" | "cc" | "cpp" | "cxx" | "hpp" | "swift"
        | "php" => extract_c_like(lines),
        "sh" | "bash" | "zsh" => extract_shell(lines),
        "md" | "mdx" => extract_markdown(lines),
        "json" | "jsonc" => extract_json_yaml(lines, true),
        "yaml" | "yml" | "toml" => extract_json_yaml(lines, false),
        "css" | "scss" | "less" => extract_css(lines),
        "vue" | "svelte" => extract_sfc(lines),
        _ => extract_ts_js(lines),
    }
}

fn select_outline_symbols(symbols: &[SymbolEntry], limit: usize) -> Vec<SymbolEntry> {
    if symbols.len() <= limit {
        return symbols.to_vec();
    }
    let top: Vec<SymbolEntry> = symbols.iter().filter(|s| s.depth == 0).cloned().collect();
    if top.len() >= limit {
        return top.into_iter().take(limit).collect();
    }
    symbols.iter().take(limit).cloned().collect()
}

pub fn run_read_slices(args: &Map<String, Value>) -> (String, bool) {
    let mut corrupted = Vec::new();
    let mut outlines: Vec<String> = Vec::new();
    if let Some(ov) = args.get("outlines") {
        match parse_maybe_json_array(Some(ov)) {
            ParsedArray::Ok(arr) => {
                for (i, item) in arr.iter().enumerate() {
                    match item.as_str() {
                        Some(s) if !s.trim().is_empty() => outlines.push(s.to_string()),
                        _ => corrupted.push(CorruptedItem {
                            label: format!("outlines[{i}]"),
                            value_desc: describe_value_type(Some(item)),
                            expected: "a non-empty file path string".into(),
                        }),
                    }
                }
            }
            _ => corrupted.push(CorruptedItem {
                label: "outlines".into(),
                value_desc: describe_value_type(Some(ov)),
                expected: "an array of file path strings".into(),
            }),
        }
    }

    let mut slices: Vec<Value> = Vec::new();
    if let Some(sv) = args.get("slices") {
        match parse_maybe_json_array(Some(sv)) {
            ParsedArray::Ok(arr) => {
                for (i, item) in arr.iter().enumerate() {
                    let Some(obj) = item.as_object() else {
                        corrupted.push(CorruptedItem {
                            label: format!("slices[{i}]"),
                            value_desc: describe_value_type(Some(item)),
                            expected: "a slice object ({ path, ranges })".into(),
                        });
                        continue;
                    };
                    if let Some(rv) = obj.get("ranges") {
                        if let Some(rarr) = rv.as_array() {
                            for (j, r) in rarr.iter().enumerate() {
                                if r.is_boolean() || r.is_null() {
                                    corrupted.push(CorruptedItem {
                                        label: format!("slices[{i}].ranges[{j}]"),
                                        value_desc: describe_value_type(Some(r)),
                                        expected: "a [startLine, endLine] pair".into(),
                                    });
                                }
                            }
                        } else {
                            corrupted.push(CorruptedItem {
                                label: format!("slices[{i}].ranges"),
                                value_desc: describe_value_type(Some(rv)),
                                expected: "an array of [startLine, endLine] pairs".into(),
                            });
                        }
                    }
                }
                if corrupted.is_empty() {
                    slices = arr;
                }
            }
            _ => corrupted.push(CorruptedItem {
                label: "slices".into(),
                value_desc: describe_value_type(Some(sv)),
                expected: "an array of slice objects ({ path, ranges })".into(),
            }),
        }
    }

    if !corrupted.is_empty() {
        return (
            format_corrupted_array_error(
                "Validation failed",
                "read_slices",
                &corrupted,
                "immediately fall back to parallel built-in read_file(StartLine, EndLine) calls.",
            ),
            true,
        );
    }

    if outlines.is_empty() && slices.is_empty() {
        return (
            "Error: provide at least one entry in 'outlines' or 'slices'.".into(),
            true,
        );
    }
    if outlines.len() > MAX_OUTLINES || slices.len() > MAX_SLICE_FILES {
        return (
            format!(
                "Error: limits exceeded (max {MAX_OUTLINES} outlines and {MAX_SLICE_FILES} slice files per call)."
            ),
            true,
        );
    }

    let base_cwd = match args.get("cwd").and_then(|v| v.as_str()) {
        Some(c) if !c.trim().is_empty() => resolve_path(c, None),
        _ => env::current_dir().unwrap_or_else(|_| PathBuf::from(".")),
    };
    let max_chars = clamp_int(
        args.get("maxChars"),
        1000,
        DEFAULT_INLINE_MAX_BYTES as i64,
        8_500,
    ) as usize;
    let max_bytes = DEFAULT_INLINE_MAX_BYTES;

    let per_file_limit = if outlines.len() <= 1 {
        120
    } else if outlines.len() <= 4 {
        60
    } else if outlines.len() <= 10 {
        30
    } else if outlines.len() <= 20 {
        16
    } else {
        10
    };

    let mut file_cache: HashMap<PathBuf, Vec<String>> = HashMap::new();
    let mut load_lines = |abs: &Path| -> Result<Vec<String>, String> {
        if let Some(c) = file_cache.get(abs) {
            return Ok(c.clone());
        }
        let data = read_text_file(abs, 10 * 1024 * 1024)?;
        let norm = data.content.replace("\r\n", "\n");
        let lines: Vec<String> = norm.split('\n').map(|s| s.to_string()).collect();
        file_cache.insert(abs.to_path_buf(), lines.clone());
        Ok(lines)
    };

    let mut sections: Vec<String> = Vec::new();

    for raw_path in &outlines {
        let abs = resolve_path(raw_path, Some(&base_cwd));
        let rel = relative_posix(&base_cwd, &abs);
        match load_lines(&abs) {
            Ok(lines_owned) => {
                let line_refs: Vec<&str> = lines_owned.iter().map(|s| s.as_str()).collect();
                let symbols = extract_symbols_from_lines(&abs, &line_refs);
                if symbols.is_empty() {
                    sections.push(format!(
                        "## Outline: {rel} ({} lines)\n(no top-level symbols detected)",
                        lines_owned.len()
                    ));
                } else {
                    let picked = select_outline_symbols(&symbols, per_file_limit);
                    let formatted: Vec<String> = picked
                        .iter()
                        .map(|s| {
                            let indent = "  ".repeat(s.depth);
                            let span = if s.end_line > s.start_line {
                                format!("L{}-L{}", s.start_line, s.end_line)
                            } else {
                                format!("L{}", s.start_line)
                            };
                            format!("{indent}{span} [{}] {}", s.kind, s.name)
                        })
                        .collect();
                    let extra = if symbols.len() > picked.len() {
                        if outlines.len() > 10 {
                            format!("\n... (+{} more symbols)", symbols.len() - picked.len())
                        } else {
                            format!(
                                "\n... ({} more symbols omitted; outline this file alone for full list)",
                                symbols.len() - picked.len()
                            )
                        }
                    } else {
                        String::new()
                    };
                    sections.push(format!(
                        "## Outline: {rel} ({} lines)\n{}{extra}",
                        lines_owned.len(),
                        formatted.join("\n")
                    ));
                }
            }
            Err(e) => sections.push(format!("## Outline: {rel}\nERROR: {e}")),
        }
    }

    for req in &slices {
        let obj = req.as_object().unwrap();
        let raw_path = obj
            .get("path")
            .and_then(|v| v.as_str())
            .map(|s| s.trim())
            .unwrap_or("");
        if raw_path.is_empty() {
            sections.push("## Slice: (invalid)\nERROR: 'path' must be a non-empty string".into());
            continue;
        }
        let abs = resolve_path(raw_path, Some(&base_cwd));
        let rel = relative_posix(&base_cwd, &abs);
        let Some(ranges) = obj.get("ranges").and_then(|v| v.as_array()) else {
            sections.push(format!(
                "## Slice: {rel}\nERROR: 'ranges' must be a non-empty array of [startLine, endLine] pairs"
            ));
            continue;
        };
        if ranges.is_empty() {
            sections.push(format!(
                "## Slice: {rel}\nERROR: 'ranges' must be a non-empty array of [startLine, endLine] pairs"
            ));
            continue;
        }
        match load_lines(&abs) {
            Ok(lines_owned) => {
                let total = lines_owned.len();
                let mut blocks = Vec::new();
                for r in ranges {
                    let Some(pair) = r.as_array() else {
                        blocks.push("ERROR: each range must be [startLine, endLine]".into());
                        continue;
                    };
                    if pair.len() < 2 {
                        blocks.push("ERROR: each range must be [startLine, endLine]".into());
                        continue;
                    }
                    let rs = pair[0].as_i64().or_else(|| pair[0].as_f64().map(|f| f as i64));
                    let re = pair[1].as_i64().or_else(|| pair[1].as_f64().map(|f| f as i64));
                    let (Some(raw_start), Some(raw_end)) = (rs, re) else {
                        blocks.push(format!("ERROR: invalid range [{}, {}]", pair[0], pair[1]));
                        continue;
                    };
                    let start = raw_start.max(1) as usize;
                    let end = (raw_end.max(0) as usize).min(total);
                    if start > total {
                        blocks.push(format!(
                            "--- L{raw_start}-L{raw_end} (out of bounds; file has {total} lines) ---"
                        ));
                        continue;
                    }
                    if end < start {
                        blocks.push(format!("ERROR: startLine ({raw_start}) > endLine ({raw_end})"));
                        continue;
                    }
                    let width = end.to_string().len();
                    let mut snip = vec![format!("--- L{start}-L{end} (of {total}) ---")];
                    for ln in start..=end {
                        let line_txt = lines_owned.get(ln - 1).map(|s| s.as_str()).unwrap_or("");
                        snip.push(format!("{ln:>width$}: {line_txt}"));
                    }
                    blocks.push(snip.join("\n"));
                }
                sections.push(format!(
                    "## Slice: {rel} ({total} lines)\n{}",
                    blocks.join("\n")
                ));
            }
            Err(e) => sections.push(format!("## Slice: {rel}\nERROR: {e}")),
        }
    }

    let raw_joined = sections.join("\n\n");
    let over = char_count(&raw_joined) > max_chars || raw_joined.len() > max_bytes;
    let tip = if over && !slices.is_empty() {
        Some(SLICE_TRUNCATION_TIP)
    } else if over && outlines.len() > 20 {
        Some(OUTLINE_BATCH_TIP)
    } else {
        None
    };

    if let Some(t) = tip {
        if max_chars > t.len() + 200 {
            let body = fit_sections_to_byte_budget(
                &sections,
                max_chars - t.len(),
                max_bytes.saturating_sub(t.len()),
                "\n\n",
            );
            return (format!("{body}{t}"), false);
        }
    }

    (
        fit_sections_to_byte_budget(&sections, max_chars, max_bytes, "\n\n"),
        false,
    )
}
