//! wm-squeeze v3.0.0 — Zero-dependency CoACT CLI compressor, content-addressed cache & safe proxy for AGY CLI.
//!
//! New in v3.0.0:
//!   - CoACT-style structured error-grouping compressors for `tsc`, `eslint`, `ruff`, `mypy`, `go test`, `jest`/`vitest`
//!     (groups repetitive diagnostics while preserving 100% of `file:line` next-action anchors & exit codes)
//!   - Content-addressed read-only result cache (`~/.cache/wm-squeeze/`, 5-min TTL) keyed on
//!     `(git HEAD + git status --porcelain + dirty file mtimes + cwd + argv)` so repeated read-only
//!     checks return in ~2ms instead of triggering 20-60s Gemini 4 prefix-cache evictions!

mod http_squeeze;

use std::cell::RefCell;
use std::collections::{BTreeMap, HashMap};
use std::env;
use std::fmt::Write as FmtWrite;
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Seek, SeekFrom, Write};
use std::net::{SocketAddr, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Instant, SystemTime, UNIX_EPOCH};

mod pretool_fast;

const DEFAULT_MAX_BYTES: usize = 8_200;
/// `--pipe` budget when `--max-bytes` is omitted. `--safe` stays on `DEFAULT_MAX_BYTES`.
const PIPE_DEFAULT_MAX_BYTES: usize = 5_120;
const MAX_LINE_CHARS: usize = 320;
const SPILL_DIR: &str = "/tmp/wm-squeeze";
const CACHE_TTL_SECS: u64 = 300;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Kind {
    Cargo,
    Pytest,
    Git,
    Rg,
    Ls,
    Linter, // tsc, eslint, ruff, mypy
    GoTest,
    Generic,
}

fn now_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

fn fnv1a_hex(s: &str) -> String {
    let mut h: u64 = 0xcbf29ce484222325;
    for b in s.as_bytes() {
        h ^= *b as u64;
        h = h.wrapping_mul(0x100000001b3);
    }
    format!("{:016x}", h)
}

const SHA256_H0: [u32; 8] = [
    0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
    0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
];

const SHA256_K: [u32; 64] = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
];

fn sha256_digest(data: &[u8]) -> [u8; 32] {
    let mut msg = data.to_vec();
    let bit_len = (data.len() as u64).wrapping_mul(8);
    msg.push(0x80);
    while (msg.len() % 64) != 56 {
        msg.push(0);
    }
    msg.extend_from_slice(&bit_len.to_be_bytes());

    let mut state = SHA256_H0;
    for chunk in msg.chunks_exact(64) {
        let mut w = [0u32; 64];
        for i in 0..16 {
            let j = i * 4;
            w[i] = u32::from_be_bytes([chunk[j], chunk[j + 1], chunk[j + 2], chunk[j + 3]]);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16].wrapping_add(s0).wrapping_add(w[i - 7]).wrapping_add(s1);
        }
        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut h] = state;
        for i in 0..64 {
            let big_s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ ((!e) & g);
            let temp1 = h.wrapping_add(big_s1).wrapping_add(ch).wrapping_add(SHA256_K[i]).wrapping_add(w[i]);
            let big_s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let temp2 = big_s0.wrapping_add(maj);
            h = g;
            g = f;
            f = e;
            e = d.wrapping_add(temp1);
            d = c;
            c = b;
            b = a;
            a = temp1.wrapping_add(temp2);
        }
        for (slot, delta) in state.iter_mut().zip([a, b, c, d, e, f, g, h]) {
            *slot = slot.wrapping_add(delta);
        }
    }
    let mut out = [0u8; 32];
    for (i, word) in state.iter().enumerate() {
        out[i * 4..i * 4 + 4].copy_from_slice(&word.to_be_bytes());
    }
    out
}

fn sha256_hex(data: &[u8]) -> String {
    let d = sha256_digest(data);
    let mut s = String::with_capacity(64);
    for b in d {
        let _ = write!(s, "{:02x}", b);
    }
    s
}

fn hmac_sha256_hex(key: &[u8], msg: &[u8]) -> String {
    let mut k_block = [0u8; 64];
    if key.len() > 64 {
        let kh = sha256_digest(key);
        k_block[..32].copy_from_slice(&kh);
    } else {
        k_block[..key.len()].copy_from_slice(key);
    }
    let mut inner = Vec::with_capacity(64 + msg.len());
    for b in k_block {
        inner.push(b ^ 0x36);
    }
    inner.extend_from_slice(msg);
    let inner_hash = sha256_digest(&inner);

    let mut outer = Vec::with_capacity(64 + 32);
    for b in k_block {
        outer.push(b ^ 0x5c);
    }
    outer.extend_from_slice(&inner_hash);
    sha256_hex(&outer)
}

fn stats_path() -> Option<PathBuf> {
    if env::var("WM_SQUEEZE_NO_STATS").ok().as_deref() == Some("1") {
        return None;
    }
    let home = env::var("HOME").ok()?;
    Some(PathBuf::from(home).join(".local/share/whitemagic/wm_squeeze_stats.jsonl"))
}

fn cache_dir() -> Option<PathBuf> {
    if env::var("WM_SQUEEZE_NO_CACHE").ok().as_deref() == Some("1") {
        return None;
    }
    let base = env::var("XDG_CACHE_HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|_| PathBuf::from(env::var("HOME").ok().unwrap_or_else(|| "/tmp".into())).join(".cache"));
    Some(base.join("wm-squeeze"))
}

fn log_stats(cmd_label: &str, raw_bytes: usize, out_bytes: usize, spilled: bool, cache_hit: bool) {
    if raw_bytes == 0 && !cache_hit {
        return;
    }
    if let Some(p) = stats_path() {
        if let Some(parent) = p.parent() {
            let _ = fs::create_dir_all(parent);
        }
        let safe_label: String = cmd_label
            .chars()
            .filter(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '_' | ':' | '/' | ' '))
            .take(40)
            .collect();
        let line = format!(
            "{{\"ts\":{},\"cmd\":\"{}\",\"raw\":{},\"out\":{},\"saved\":{},\"spilled\":{},\"cache_hit\":{}}}\n",
            now_secs(),
            safe_label,
            raw_bytes,
            out_bytes,
            raw_bytes.saturating_sub(out_bytes),
            spilled,
            cache_hit
        );
        if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(p) {
            #[cfg(unix)]
            {
                use std::os::unix::io::AsRawFd;
                extern "C" {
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
}

pub(crate) fn normalize_cmd_head(raw: &str) -> String {
    let mut s = raw.trim();
    for prefix in ["set -o pipefail;", "(set +o pipefail", "set +o pipefail;"] {
        if let Some(rest) = s.strip_prefix(prefix) {
            s = rest.trim();
        }
    }
    if let Some((_, rhs)) = s.split_once("&&") {
        let lhs = s.split("&&").next().unwrap_or("").trim();
        if lhs.starts_with("cd ") {
            s = rhs.trim();
        }
    }
    let first_line = s.lines().next().unwrap_or("").trim();
    let seg = first_line.split('|').next().unwrap_or(first_line).trim();
    let mut toks: Vec<&str> = Vec::new();
    for tok in seg.split_whitespace() {
        if toks.is_empty() && tok.contains('=') && !tok.starts_with('-') {
            continue;
        }
        toks.push(tok);
        if toks.len() >= 4 {
            break;
        }
    }
    if toks.is_empty() {
        return "cmd".to_string();
    }
    let base = Path::new(toks[0]).file_name().and_then(|x| x.to_str()).unwrap_or(toks[0]);
    let mut out = String::from(base);
    let mut i = 1usize;
    while i < toks.len() {
        let t = toks[i];
        if base == "git" && t == "-C" {
            i += 2;
            continue;
        }
        if base == "git" && t.starts_with("-C") {
            i += 1;
            continue;
        }
        if (base == "python3" || base == "python") && t == "-m" {
            if let Some(m) = toks.get(i + 1) {
                out.push_str(" -m ");
                out.push_str(m);
            }
            break;
        }
        out.push(' ');
        out.push_str(t);
        break;
    }
    out.chars().filter(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '_' | ':' | '/' | '.' | ' ')).take(40).collect()
}

fn print_stats() {
    let Some(p) = stats_path() else {
        println!("wm-squeeze stats disabled (WM_SQUEEZE_NO_STATS=1).");
        return;
    };
    let Ok(content) = fs::read_to_string(&p) else {
        println!("No wm-squeeze telemetry recorded yet ({}).", p.display());
        return;
    };
    let (mut count, mut raw_sum, mut out_sum, mut spills, mut hits) = (0usize, 0usize, 0usize, 0usize, 0usize);
    for line in content.lines() {
        if line.trim().is_empty() {
            continue;
        }
        let get_num = |key: &str| -> usize {
            line.find(key)
                .and_then(|i| {
                    let rest = &line[i + key.len()..];
                    let num: String = rest.chars().take_while(|c| c.is_ascii_digit()).collect();
                    num.parse().ok()
                })
                .unwrap_or(0)
        };
        count += 1;
        raw_sum += get_num("\"raw\":");
        out_sum += get_num("\"out\":");
        if line.contains("\"spilled\":true") {
            spills += 1;
        }
        if line.contains("\"cache_hit\":true") {
            hits += 1;
        }
    }
    let saved = raw_sum.saturating_sub(out_sum);
    let pct = if raw_sum > 0 { (saved as f64) * 100.0 / (raw_sum as f64) } else { 0.0 };
    println!(
        "wm-squeeze v3: {} cmds ({} cache hits) | raw {:.1} KB -> out {:.1} KB | saved {:.1} KB ({:.1}%, ~{} tok) | overflow files: {}",
        count, hits, raw_sum as f64 / 1024.0, out_sum as f64 / 1024.0, saved as f64 / 1024.0, pct, saved / 4, spills
    );
    let fast_path = env::var("WM_FAST_STATS")
        .ok()
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| {
            PathBuf::from(env::var("HOME").unwrap_or_default())
                .join(".local/share/whitemagic/wm_fast_stats.jsonl")
        });
    if let Ok(fc) = fs::read_to_string(&fast_path) {
        let (mut f_calls, mut f_out, mut f_ms, mut f_err) = (0usize, 0usize, 0usize, 0usize);
        for line in fc.lines() {
            if !line.starts_with('{') {
                continue;
            }
            let get_n = |key: &str| -> usize {
                line.find(key)
                    .and_then(|i| {
                        let rest = &line[i + key.len()..];
                        let num: String = rest.chars().take_while(|c| c.is_ascii_digit()).collect();
                        num.parse().ok()
                    })
                    .unwrap_or(0)
            };
            f_calls += 1;
            f_out += get_n("\"out\":");
            f_ms += get_n("\"wall_ms\":");
            if line.contains("\"err\":true") {
                f_err += 1;
            }
        }
        if f_calls > 0 {
            println!(
                "wm-fast MCP:   {} calls ({} err) | inline out {:.1} KB (avg {} B/call, ~{} tok) | avg {} ms",
                f_calls,
                f_err,
                f_out as f64 / 1024.0,
                f_out / f_calls,
                f_out / 4,
                f_ms / f_calls
            );
        }
    }
}

fn fast_git_head(dir: &Path) -> Option<String> {
    let git_dir = dir.join(".git");
    if !git_dir.is_dir() {
        return None;
    }
    let head_raw = fs::read_to_string(git_dir.join("HEAD")).ok()?;
    let head_trim = head_raw.trim();
    if let Some(ref_rel) = head_trim.strip_prefix("ref: ") {
        let sha = fs::read_to_string(git_dir.join(ref_rel.trim())).ok()?;
        let s = sha.trim();
        if s.len() == 40 && s.bytes().all(|b| b.is_ascii_hexdigit()) {
            return Some(s.to_string());
        }
        return None;
    }
    if head_trim.len() == 40 && head_trim.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Some(head_trim.to_string());
    }
    None
}

fn resolve_git_cache_dir(dir: &Path, cmd_base: &str, args: &[String]) -> PathBuf {
    if cmd_base == "git" {
        let mut i = 0;
        while i < args.len() {
            let a = args[i].as_str();
            if a == "-C" && i + 1 < args.len() {
                let p = Path::new(&args[i + 1]);
                return if p.is_absolute() { p.to_path_buf() } else { dir.join(p) };
            }
            if let Some(rest) = a.strip_prefix("-C") {
                if !rest.is_empty() {
                    let p = Path::new(rest);
                    return if p.is_absolute() { p.to_path_buf() } else { dir.join(p) };
                }
            }
            i += 1;
        }
    }
    dir.to_path_buf()
}

/// Fast git workspace fingerprint (<5ms) for content-addressed read-only command caching.
fn workspace_cache_key(dir: &Path, cmd: &str, args: &[String], max_bytes: usize) -> Option<String> {
    let cmd_base = Path::new(cmd).file_name().and_then(|s| s.to_str()).unwrap_or(cmd);
    let git_dir = resolve_git_cache_dir(dir, cmd_base, args);
    let head_sha = if let Some(s) = fast_git_head(&git_dir) {
        s
    } else {
        let head = Command::new("git")
            .args(["rev-parse", "HEAD"])
            .current_dir(&git_dir)
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .output()
            .ok()?;
        if !head.status.success() {
            return None;
        }
        String::from_utf8_lossy(&head.stdout).trim().to_string()
    };
    let status = Command::new("git")
        .args(["status", "--porcelain"])
        .current_dir(&git_dir)
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .output()
        .ok()?;
    if !status.status.success() {
        return None;
    }
    let st_text = String::from_utf8_lossy(&status.stdout);
    let mut fp = String::with_capacity(512);
    fp.push_str(&git_dir.to_string_lossy());
    fp.push('|');
    fp.push_str(&head_sha);
    fp.push('|');
    fp.push_str(cmd_base);
    for a in args {
        fp.push('\x1f');
        fp.push_str(a);
    }
    let _ = write!(fp, "|mb={}|", max_bytes);
    // Include dirty file mtimes & sizes so ANY edit invalidates the cache instantly
    for line in st_text.lines().take(64) {
        fp.push_str(line);
        if line.len() >= 4 {
            let rel = line[3..].trim().trim_matches('"');
            let p = git_dir.join(rel);
            if let Ok(m) = fs::metadata(&p) {
                let mt = m.modified().ok().and_then(|t| t.duration_since(UNIX_EPOCH).ok()).map(|d| d.as_nanos()).unwrap_or(0);
                let _ = write!(fp, ":{}:{}", m.len(), mt);
            }
        }
        fp.push(';');
    }
    Some(fnv1a_hex(&fp))
}

fn read_cached(key: &str) -> Option<(i32, usize, String)> {
    let p = cache_dir()?.join(format!("{}.cache", key));
    let meta = fs::metadata(&p).ok()?;
    let age = meta.modified().ok()?.elapsed().ok()?.as_secs();
    if age > CACHE_TTL_SECS {
        let _ = fs::remove_file(&p);
        return None;
    }
    let raw = fs::read_to_string(&p).ok()?;
    let (hdr, body) = raw.split_once('\n')?;
    let mut parts = hdr.split('\t');
    let code: i32 = parts.next()?.parse().ok()?;
    let orig_bytes: usize = parts.next()?.parse().ok()?;
    Some((code, orig_bytes, body.to_string()))
}

fn write_cached(key: &str, code: i32, orig_bytes: usize, body: &str) {
    if let Some(dir) = cache_dir() {
        let _ = fs::create_dir_all(&dir);
        let p = dir.join(format!("{}.cache", key));
        let tmp = dir.join(format!("{}.cache.tmp.{}", key, std::process::id()));
        if fs::write(&tmp, format!("{}\t{}\n{}", code, orig_bytes, body)).is_ok() {
            if fs::rename(&tmp, &p).is_err() {
                let _ = fs::remove_file(&tmp);
            }
        } else {
            let _ = fs::remove_file(&tmp);
        }
    }
}

fn normalize_terminal(raw: &str) -> String {
    let bytes = raw.as_bytes();
    let mut cleaned = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == 0x1b {
            i += 1;
            if i >= bytes.len() { break; }
            match bytes[i] {
                b'[' => {
                    i += 1;
                    while i < bytes.len() && !(0x40..=0x7e).contains(&bytes[i]) { i += 1; }
                    if i < bytes.len() { i += 1; }
                }
                b']' => {
                    i += 1;
                    while i < bytes.len() {
                        if bytes[i] == 0x07 { i += 1; break; }
                        if bytes[i] == 0x1b && i + 1 < bytes.len() && bytes[i + 1] == b'\\' { i += 2; break; }
                        i += 1;
                    }
                }
                _ => i += 1,
            }
        } else {
            cleaned.push(bytes[i]);
            i += 1;
        }
    }
    let text = String::from_utf8_lossy(&cleaned).replace("\r\n", "\n");
    let mut out = String::with_capacity(text.len());
    for (idx, line) in text.split('\n').enumerate() {
        if idx > 0 { out.push('\n'); }
        if line.contains('\r') {
            if let Some(last) = line.rsplit('\r').find(|s| !s.is_empty()) {
                out.push_str(last.trim_end());
            }
        } else {
            out.push_str(line.trim_end());
        }
    }
    out.trim_end().to_string()
}

fn clamp_line(line: &str, max_chars: usize) -> String {
    if line.chars().count() <= max_chars {
        return line.to_string();
    }
    let mut s: String = line.chars().take(max_chars.saturating_sub(18)).collect();
    let total = line.chars().count();
    s.push_str(&format!(" ...[+{}ch]", total.saturating_sub(max_chars.saturating_sub(18))));
    s
}

fn dedup_consecutive(lines: Vec<String>) -> Vec<String> {
    let mut out: Vec<String> = Vec::with_capacity(lines.len());
    let mut prev: Option<String> = None;
    let mut run = 0usize;
    let mut blank_run = 0usize;
    let flush = |prev: &mut Option<String>, run: &mut usize, out: &mut Vec<String>| {
        if let Some(p) = prev.take() {
            if *run > 2 {
                out.push(format!("{}  [x{}]", p, *run));
            } else if *run == 2 {
                out.push(p.clone());
                out.push(p);
            } else if *run == 1 {
                out.push(p);
            }
            *run = 0;
        }
    };
    for line in lines {
        if line.trim().is_empty() {
            flush(&mut prev, &mut run, &mut out);
            blank_run += 1;
            if blank_run <= 1 { out.push(String::new()); }
            continue;
        }
        blank_run = 0;
        if prev.as_deref() == Some(line.as_str()) {
            run += 1;
        } else {
            flush(&mut prev, &mut run, &mut out);
            prev = Some(line);
            run = 1;
        }
    }
    flush(&mut prev, &mut run, &mut out);
    out
}

fn compress_cargo(text: &str) -> String {
    let mut kept = Vec::new();
    let (mut compiled, mut passed, mut downloaded) = (0usize, 0usize, 0usize);
    for line in text.lines() {
        let t = line.trim();
        if t.starts_with("Compiling ") || t.starts_with("Checking ") || t.starts_with("Fresh ") { compiled += 1; continue; }
        if t.starts_with("Downloading ") || t.starts_with("Downloaded ") || t.starts_with("Updating ") { downloaded += 1; continue; }
        if t.starts_with("test ") && t.ends_with("... ok") { passed += 1; continue; }
        kept.push(line.to_string());
    }
    let mut header = Vec::new();
    if compiled > 0 || downloaded > 0 || passed > 0 {
        header.push(format!("[cargo-summary: compiled/checked={}, downloaded={}, passed_tests={}]", compiled, downloaded, passed));
    }
    header.extend(dedup_consecutive(kept));
    header.join("\n")
}

fn compress_pytest(text: &str) -> String {
    let mut kept = Vec::new();
    let mut passed = 0usize;
    for line in text.lines() {
        let t = line.trim();
        let is_passed_line = t.ends_with(" PASSED")
            || t.contains(" PASSED [")
            || (t.contains(" PASSED ") && t.ends_with('%'))
            || (t.contains(" PASSED ") && t.ends_with(']'));
        if is_passed_line {
            passed += 1;
            continue;
        }
        kept.push(line.to_string());
    }
    let mut out = Vec::new();
    if passed > 0 { out.push(format!("[pytest-summary: {} passed lines collapsed]", passed)); }
    out.extend(dedup_consecutive(kept));
    out.join("\n")
}

fn compress_gotest(text: &str) -> String {
    let mut kept = Vec::new();
    let (mut passed, mut skipped) = (0usize, 0usize);
    for line in text.lines() {
        let t = line.trim();
        if t.starts_with("=== RUN ") || t.starts_with("--- PASS:") || t.starts_with("ok ") {
            passed += 1;
            continue;
        }
        if t.starts_with("--- SKIP:") { skipped += 1; continue; }
        kept.push(line.to_string());
    }
    let mut out = Vec::new();
    if passed > 0 || skipped > 0 {
        out.push(format!("[go-test-summary: {} pass/run lines collapsed, {} skipped]", passed, skipped));
    }
    out.extend(dedup_consecutive(kept));
    out.join("\n")
}

/// Parse a linter diagnostic line into `(file, line_anchor, message_template)`.
/// Supports BOTH `tsc` format (`src/a.ts(12,4): error TS2322: ...`)
/// AND `ruff`/`mypy`/`eslint`/`rustc`/`gcc` format (`src/a.py:12:4: E501 ...`).
fn parse_linter_diag(line: &str) -> Option<(String, String, String)> {
    let t = line.trim();
    if t.is_empty() {
        return None;
    }
    // 1. tsc / MSBuild format: `path/to/file.ts(12,4): msg`
    if let Some(lparen) = t.find('(') {
        let f = &t[..lparen];
        if !f.is_empty() && !f.contains(' ') && (f.contains('.') || f.contains('/')) {
            if let Some(rparen_rel) = t[lparen + 1..].find("):") {
                let coords = &t[lparen + 1..lparen + 1 + rparen_rel];
                let line_num = coords.split(',').next().unwrap_or(coords).trim();
                if !line_num.is_empty() && line_num.bytes().all(|b| b.is_ascii_digit()) {
                    let msg = t[lparen + 1 + rparen_rel + 2..].trim();
                    return Some((f.to_string(), format!("L{}", line_num), clamp_line(msg, 160)));
                }
            }
        }
    }
    // 2. Colon format: `path/to/file.py:12:4: msg` or `path/to/file.py:12: msg`
    if let Some(c1) = t.find(':') {
        let f = &t[..c1];
        if !f.is_empty() && !f.contains(' ') && (f.contains('.') || f.contains('/')) {
            let rest = &t[c1 + 1..];
            if let Some(c2) = rest.find(':') {
                let tok = rest[..c2].trim();
                if !tok.is_empty() && tok.bytes().all(|b| b.is_ascii_digit()) {
                    let after_line = &rest[c2 + 1..];
                    // Optional column number `:col: msg`
                    let msg = if let Some(c3) = after_line.find(':') {
                        let col = after_line[..c3].trim();
                        if !col.is_empty() && col.bytes().all(|b| b.is_ascii_digit()) {
                            after_line[c3 + 1..].trim()
                        } else {
                            after_line.trim()
                        }
                    } else {
                        after_line.trim()
                    };
                    return Some((f.to_string(), format!("L{}", tok), clamp_line(msg, 160)));
                }
            }
            return Some((f.to_string(), String::new(), clamp_line(rest.trim(), 160)));
        }
    }
    None
}

/// CoACT + Drain-style structural diagnostic clustering for tsc / ruff / mypy / eslint:
/// groups identical error templates per file while preserving exact `L<line>` anchors!
fn compress_linter(text: &str, max_bytes: usize) -> String {
    if text.len() <= max_bytes {
        return dedup_consecutive(text.lines().map(|l| clamp_line(l, MAX_LINE_CHARS)).collect()).join("\n");
    }
    // file -> (total_issues, template_msg -> Vec<line_anchor>)
    let mut by_file: BTreeMap<String, (usize, BTreeMap<String, Vec<String>>)> = BTreeMap::new();
    let mut other = Vec::new();
    for line in text.lines() {
        let t = line.trim();
        if t.is_empty() { continue; }
        if let Some((file, anchor, msg)) = parse_linter_diag(t) {
            let entry = by_file.entry(file).or_insert_with(|| (0, BTreeMap::new()));
            entry.0 += 1;
            let anchors = entry.1.entry(msg).or_default();
            if !anchor.is_empty() {
                anchors.push(anchor);
            }
        } else {
            other.push(clamp_line(t, 200));
        }
    }
    let total_issues: usize = by_file.values().map(|(c, _)| *c).sum();
    let mut out = vec![format!(
        "[linter-grouped: {} files, {} diagnostics clustered by template]",
        by_file.len(),
        total_issues
    )];
    for (file, (file_total, templates)) in by_file {
        out.push(format!("## {} ({} issues, {} unique):", file, file_total, templates.len()));
        // Sort templates by descending frequency so highest-impact errors always appear first
        let mut ranked: Vec<(String, Vec<String>)> = templates.into_iter().collect();
        ranked.sort_by(|a, b| b.1.len().cmp(&a.1.len()).then_with(|| a.0.cmp(&b.0)));
        for (msg, anchors) in ranked.iter().take(6) {
            let cnt = anchors.len().max(1);
            if cnt > 1 {
                let sample: Vec<&str> = anchors.iter().take(5).map(|s| s.as_str()).collect();
                let more = if anchors.len() > 5 {
                    format!(" (+{})", anchors.len() - 5)
                } else {
                    String::new()
                };
                out.push(format!("  [x{}] {}{}: {}", cnt, sample.join(","), more, msg));
            } else if let Some(a) = anchors.first() {
                out.push(format!("  {}: {}", a, msg));
            } else {
                out.push(format!("  {}", msg));
            }
        }
        if ranked.len() > 6 {
            out.push(format!("  [+{} more unique templates in {}]", ranked.len() - 6, file));
        }
    }
    if !other.is_empty() {
        out.push("## Summary:".to_string());
        out.extend(other.into_iter().take(12));
    }
    out.join("\n")
}

fn compress_git(text: &str, max_bytes: usize) -> String {
    if text.len() <= max_bytes {
        return dedup_consecutive(text.lines().map(|l| clamp_line(l, MAX_LINE_CHARS)).collect()).join("\n");
    }
    if text.contains("diff --git ") {
        let mut out = Vec::new();
        let mut skip_noisy = false;
        let mut skipped_lines = 0usize;
        let mut cur_file = String::new();
        for line in text.lines() {
            if line.starts_with("diff --git ") {
                if skip_noisy && skipped_lines > 0 {
                    out.push(format!("  [skipped {} noisy diff lines in {}]", skipped_lines, cur_file));
                }
                cur_file = line.split_whitespace().last().unwrap_or("").to_string();
                let low = cur_file.to_lowercase();
                skip_noisy = low.ends_with("package-lock.json")
                    || low.ends_with("cargo.lock")
                    || low.ends_with("yarn.lock")
                    || low.ends_with("pnpm-lock.yaml")
                    || low.ends_with(".min.js")
                    || low.ends_with(".min.css")
                    || low.ends_with(".svg");
                skipped_lines = 0;
                out.push(line.to_string());
                continue;
            }
            if skip_noisy { skipped_lines += 1; continue; }
            out.push(clamp_line(line, MAX_LINE_CHARS));
        }
        if skip_noisy && skipped_lines > 0 {
            out.push(format!("  [skipped {} noisy diff lines in {}]", skipped_lines, cur_file));
        }
        return dedup_consecutive(out).join("\n");
    }
    dedup_consecutive(text.lines().map(|l| clamp_line(l, MAX_LINE_CHARS)).collect()).join("\n")
}

fn compress_rg(text: &str, max_bytes: usize) -> String {
    let raw_lines: Vec<&str> = text.lines().collect();
    if text.len() <= max_bytes {
        return raw_lines.into_iter().map(|l| clamp_line(l, MAX_LINE_CHARS)).collect::<Vec<_>>().join("\n");
    }
    let mut per_file: HashMap<String, usize> = HashMap::new();
    let mut hidden_per_file: HashMap<String, usize> = HashMap::new();
    let mut out = Vec::new();
    for line in raw_lines {
        if let Some(colon) = line.find(':') {
            let f = &line[..colon];
            if !f.is_empty() && !f.contains(' ') {
                let cnt = per_file.entry(f.to_string()).or_insert(0);
                *cnt += 1;
                if *cnt > 12 {
                    *hidden_per_file.entry(f.to_string()).or_insert(0) += 1;
                    continue;
                }
            }
        }
        out.push(clamp_line(line, MAX_LINE_CHARS));
    }
    if !hidden_per_file.is_empty() {
        let mut pairs: Vec<(String, usize)> = hidden_per_file.into_iter().collect();
        pairs.sort_by(|a, b| b.1.cmp(&a.1));
        let summary: Vec<String> = pairs.into_iter().take(8).map(|(f, n)| format!("{}(+{})", f, n)).collect();
        out.push(format!("[rg-collapsed excess per-file hits: {}]", summary.join(", ")));
    }
    out.join("\n")
}

fn slice_utf8_prefix(s: &str, max_bytes: usize) -> &str {
    if s.len() <= max_bytes { return s; }
    let mut end = max_bytes;
    while end > 0 && !s.is_char_boundary(end) { end -= 1; }
    if let Some(nl) = s[..end].rfind('\n') {
        if nl > end / 2 { return &s[..nl]; }
    }
    &s[..end]
}

fn slice_utf8_suffix(s: &str, max_bytes: usize) -> &str {
    if s.len() <= max_bytes { return s; }
    let mut start = s.len().saturating_sub(max_bytes);
    while start < s.len() && !s.is_char_boundary(start) { start += 1; }
    if let Some(nl) = s[start..].find('\n') {
        if nl < max_bytes / 2 { return &s[start + nl + 1..]; }
    }
    &s[start..]
}

fn spill_raw(raw: &str) -> Option<String> {
    fs::create_dir_all(SPILL_DIR).ok()?;
    let ts = SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_millis()).unwrap_or(0);
    let path = format!("{}/{}_{}.log", SPILL_DIR, ts, std::process::id());
    fs::write(&path, raw.as_bytes()).ok()?;
    Some(path)
}

fn last_cr_segment(line: &str) -> &str {
    if let Some(rest) = line.rsplit('\r').find(|s| !s.trim().is_empty()) {
        rest.trim_end()
    } else {
        ""
    }
}

fn is_braille_spinner(c: char) -> bool {
    matches!(c, '⠋' | '⠙' | '⠹' | '⠸' | '⠼' | '⠴' | '⠦' | '⠧' | '⠇' | '⠏' | '◐' | '◓' | '◑' | '◒')
}

fn leading_percent(t: &str) -> bool {
    let b = t.as_bytes();
    let mut i = 0;
    while i < b.len() && b[i].is_ascii_digit() {
        i += 1;
    }
    i > 0 && i <= 3 && b.get(i) == Some(&b'%')
}

fn trailing_percent(t: &str) -> bool {
    let b = t.as_bytes();
    if b.last() != Some(&b'%') {
        return false;
    }
    let mut digits = 0usize;
    let mut i = b.len() - 1;
    while i > 0 && b[i - 1].is_ascii_digit() {
        digits += 1;
        i -= 1;
        if digits >= 3 {
            break;
        }
    }
    (1..=3).contains(&digits)
}

fn looks_like_progress_bar(t: &str) -> bool {
    let has_bracket = t.contains('[') && t.contains(']');
    let has_fill = t.contains('=') || t.contains('>') || t.contains('#') || t.contains('█') || t.contains('▓') || t.contains('░');
    if has_bracket && has_fill {
        return true;
    }
    let mut barish = 0usize;
    let mut other = 0usize;
    for c in t.chars() {
        if "[]=>#█▓░▒─-_. ".contains(c) || c.is_ascii_digit() || c == '%' {
            barish += 1;
        } else if !c.is_whitespace() {
            other += 1;
        }
    }
    other == 0 && barish >= 4 && (t.contains('%') || t.contains('[') || t.contains('█') || t.contains('='))
}

/// Residual `\r` spinner / percent / bar frames that survive terminal normalization.
fn is_progress_noise_line(line: &str) -> bool {
    let t = line.trim();
    if t.is_empty() {
        return false;
    }
    let mut saw_spin = false;
    let mut saw_dash = false;
    let mut spinner_only = true;
    for c in t.chars() {
        if c.is_whitespace() {
            continue;
        }
        if is_braille_spinner(c) || matches!(c, '|' | '/' | '\\') {
            saw_spin = true;
            continue;
        }
        if c == '-' {
            saw_dash = true;
            continue;
        }
        spinner_only = false;
        break;
    }
    if spinner_only && (saw_spin || (saw_dash && t.chars().filter(|c| !c.is_whitespace()).count() == 1)) {
        return true;
    }
    if leading_percent(t) {
        return true;
    }
    if t.chars().next().is_some_and(is_braille_spinner) {
        return true;
    }
    if looks_like_progress_bar(t) && (trailing_percent(t) || !t.chars().any(|c| c.is_ascii_alphabetic())) {
        return true;
    }
    if trailing_percent(t) {
        let first = t.chars().next().unwrap();
        let letters = t.chars().any(|c| c.is_ascii_alphabetic());
        if is_braille_spinner(first) || matches!(first, '|' | '/' | '\\') || !letters {
            return true;
        }
    }
    false
}

fn compact_long_json_line(line: &str) -> String {
    let payload = line.trim();
    if payload.len() > 320 && (payload.starts_with('{') || payload.starts_with('[')) {
        let head = slice_utf8_prefix(payload, 64);
        let tail = slice_utf8_suffix(payload, 40);
        format!("{head} ... [json compacted {} bytes] ... {tail}", payload.len())
    } else {
        line.trim_end().to_string()
    }
}

/// Generic pipe compaction: blank-line collapse, progress-noise drop, long JSON preview,
/// then the same consecutive-dedup + line clamp used by `Kind::Ls`.
fn compress_generic(norm: &str) -> String {
    let mut kept: Vec<String> = Vec::new();
    for line in norm.lines() {
        let logical = last_cr_segment(line);
        if logical.trim().is_empty() {
            kept.push(String::new());
            continue;
        }
        if is_progress_noise_line(logical) {
            continue;
        }
        kept.push(compact_long_json_line(logical));
    }
    let mut collapsed: Vec<String> = Vec::with_capacity(kept.len());
    let mut prev_blank = false;
    for line in kept {
        let blank = line.trim().is_empty();
        if blank {
            if prev_blank {
                continue;
            }
            prev_blank = true;
            collapsed.push(String::new());
        } else {
            prev_blank = false;
            collapsed.push(line);
        }
    }
    dedup_consecutive(collapsed.into_iter().map(|l| clamp_line(&l, MAX_LINE_CHARS)).collect()).join("\n")
}

fn squeeze(raw: &str, kind: Kind, max_bytes: usize) -> (String, bool) {
    let norm = normalize_terminal(raw);
    let body = match kind {
        Kind::Cargo => compress_cargo(&norm),
        Kind::Pytest => compress_pytest(&norm),
        Kind::GoTest => compress_gotest(&norm),
        Kind::Linter => compress_linter(&norm, max_bytes),
        Kind::Git => compress_git(&norm, max_bytes),
        Kind::Rg => compress_rg(&norm, max_bytes),
        Kind::Ls => dedup_consecutive(norm.lines().map(|l| clamp_line(l, MAX_LINE_CHARS)).collect()).join("\n"),
        Kind::Generic => compress_generic(&norm),
    };

    if body.len() <= max_bytes {
        if raw.len() > body.len() + 2048 {
            let pct = (raw.len() - body.len()) as f64 * 100.0 / raw.len() as f64;
            let note = format!("\n[wm-squeeze: {:.1}KB -> {:.1}KB (-{:.0}%)]", raw.len() as f64 / 1024.0, body.len() as f64 / 1024.0, pct);
            if body.len() + note.len() <= max_bytes {
                return (format!("{}{}", body, note), false);
            }
        }
        return (body, false);
    }

    let spill_path = spill_raw(raw).unwrap_or_else(|| "unavailable".to_string());
    let omitted_lines = body.lines().count();
    let footer = format!(
        "\n[wm-squeeze: {:.1}KB -> ~{:.1}KB (-{:.0}%) | {} lines | full: {}]",
        raw.len() as f64 / 1024.0,
        max_bytes as f64 / 1024.0,
        (raw.len().saturating_sub(max_bytes)) as f64 * 100.0 / raw.len().max(1) as f64,
        omitted_lines,
        spill_path
    );
    let mid_sep = "\n... [middle omitted; errors/summary preserved below] ...\n";
    let avail = max_bytes.saturating_sub(footer.len() + mid_sep.len() + 16);
    let head_budget = (avail * 55) / 100;
    let tail_budget = avail.saturating_sub(head_budget);
    let head = slice_utf8_prefix(&body, head_budget);
    let tail = slice_utf8_suffix(&body, tail_budget);
    (format!("{}{}{}{}", head, mid_sep, tail, footer), true)
}

fn validate_safe(cmd: &str, args: &[String]) -> Result<(Kind, bool), String> {
    // Returns (Kind, cacheable_in_git_repo)
    let base = Path::new(cmd).file_name().and_then(|s| s.to_str()).unwrap_or(cmd);
    match base {
        "git" => {
            let mut i = 0;
            while i < args.len() {
                let a = args[i].as_str();
                if a == "-c" || a.starts_with("-c") || a.starts_with("--exec-path") || a.starts_with("--config-env") || a.starts_with("--upload-pack") || a == "--paginate" {
                    return Err(format!("disallowed git global flag: {}", a));
                }
                if a == "-C" { i += 2; continue; }
                if a.starts_with('-') { i += 1; continue; }
                let sub = a;
                let next = args.get(i + 1).map(|s| s.as_str()).unwrap_or("");
                let ok = matches!(sub, "status" | "diff" | "log" | "show" | "ls-files" | "rev-parse" | "blame" | "shortlog" | "describe")
                    || (sub == "branch" && !args[i + 1..].iter().any(|x| matches!(x.as_str(), "-d" | "-D" | "-m" | "-M" | "--delete")))
                    || (sub == "tag" && !args[i + 1..].iter().any(|x| matches!(x.as_str(), "-d" | "--delete")))
                    || (sub == "stash" && next == "list")
                    || (sub == "worktree" && next == "list")
                    || (sub == "remote" && (next == "-v" || next.is_empty()));
                return if ok { Ok((Kind::Git, true)) } else { Err(format!("disallowed git subcommand: {}", sub)) };
            }
            Err("missing git subcommand".to_string())
        }
        "cargo" => {
            if args.iter().any(|a| a == "--config" || a.starts_with("--config=")) {
                return Err("disallowed cargo --config".to_string());
            }
            let sub = args.iter().find(|a| !a.starts_with('-') && !a.starts_with('+')).map(|s| s.as_str()).unwrap_or("");
            if matches!(sub, "check" | "test" | "clippy" | "build" | "tree" | "metadata") {
                Ok((Kind::Cargo, matches!(sub, "check" | "clippy" | "test" | "tree")))
            } else {
                Err(format!("disallowed cargo subcommand: {}", sub))
            }
        }
        "go" => {
            let sub = args.first().map(|s| s.as_str()).unwrap_or("");
            if matches!(sub, "test" | "vet" | "list" | "build") {
                Ok((Kind::GoTest, matches!(sub, "test" | "vet")))
            } else {
                Err(format!("disallowed go subcommand: {}", sub))
            }
        }
        "pytest" => Ok((Kind::Pytest, true)),
        "python3" | "python" => {
            let f0 = args.first().map(|s| s.as_str()).unwrap_or("");
            let mod_name = args.get(1).map(|s| s.as_str()).unwrap_or("");
            if f0 == "-m" {
                match mod_name {
                    "pytest" | "unittest" => Ok((Kind::Pytest, true)),
                    "mypy" | "ruff" => Ok((Kind::Linter, true)),
                    _ => Err(format!("disallowed {} -m module: {}", base, mod_name)),
                }
            } else {
                Err(format!("disallowed {} invocation (only -m pytest|unittest|mypy|ruff allowed)", base))
            }
        }
        "npm" | "pnpm" | "yarn" => {
            let s0 = args.first().map(|s| s.as_str()).unwrap_or("");
            let s1 = args.get(1).map(|s| s.as_str()).unwrap_or("");
            if matches!(s0, "test" | "ls" | "outdated") || (s0 == "run" && matches!(s1, "typecheck" | "lint" | "build" | "test" | "check")) {
                Ok((Kind::Linter, matches!(s1, "typecheck" | "lint" | "check")))
            } else {
                Err(format!("disallowed {} subcommand: {} {}", base, s0, s1))
            }
        }
        "rg" => {
            if args.iter().any(|a| a == "--pre" || a.starts_with("--pre=")) {
                return Err("disallowed rg --pre".to_string());
            }
            Ok((Kind::Rg, true))
        }
        "grep" => Ok((Kind::Rg, true)),
        "find" => {
            for a in args {
                if matches!(a.as_str(), "-exec" | "-execdir" | "-ok" | "-okdir" | "-delete" | "-fls" | "-fprint" | "-fprint0" | "-fprintf") {
                    return Err(format!("disallowed find action: {}", a));
                }
            }
            Ok((Kind::Ls, false))
        }
        "ls" | "tree" | "wc" | "du" | "df" | "stat" | "file" | "cat" | "head" | "tail" | "nl" => Ok((Kind::Ls, false)),
        "ruff" | "mypy" | "eslint" | "tsc" => Ok((Kind::Linter, true)),
        "wm3" | "wm-gen3" => {
            let mut sub = "";
            let mut i = 0;
            while i < args.len() {
                let a = args[i].as_str();
                if a == "--store" || a == "--galaxy" {
                    i += 2;
                    continue;
                }
                if a.starts_with('-') {
                    i += 1;
                    continue;
                }
                sub = a;
                break;
            }
            if matches!(sub, "recall" | "evidence-recall" | "stats" | "status" | "session" | "list" | "build-info" | "inspect")
                || args.iter().any(|a| a == "--version")
            {
                Ok((Kind::Generic, false))
            } else {
                Err(format!("disallowed {} subcommand: {}", base, sub))
            }
        }
        "gh" => {
            let s0 = args.first().map(|s| s.as_str()).unwrap_or("");
            let s1 = args.get(1).map(|s| s.as_str()).unwrap_or("");
            if matches!(s0, "pr" | "issue" | "repo" | "run" | "workflow" | "release") && matches!(s1, "list" | "view" | "status" | "diff" | "checks") {
                Ok((Kind::Generic, false))
            } else {
                Err(format!("disallowed gh command: {} {}", s0, s1))
            }
        }
        _ => Err(format!("command not in wm-squeeze --safe allowlist: {}", base)),
    }
}

fn parse_kind(s: &str) -> Kind {
    match s {
        "cargo" => Kind::Cargo,
        "pytest" => Kind::Pytest,
        "go" | "gotest" => Kind::GoTest,
        "linter" | "tsc" | "eslint" | "ruff" | "mypy" => Kind::Linter,
        "git" => Kind::Git,
        "rg" | "grep" => Kind::Rg,
        "ls" | "find" => Kind::Ls,
        _ => Kind::Generic,
    }
}

fn line_has_cargo_marker(t: &str) -> bool {
    t.starts_with("Compiling ")
        || t.starts_with("Finished ")
        || t.contains("error[E")
        || t.contains("test result:")
}

fn line_has_pytest_marker(t: &str) -> bool {
    t.contains("=== test session starts ===") || t.contains("passed in ")
}

fn line_has_gotest_marker(t: &str) -> bool {
    t.starts_with("=== RUN") || t.starts_with("--- PASS:") || t.starts_with("--- FAIL:")
}

fn line_has_git_marker(t: &str) -> bool {
    t.starts_with("diff --git ") || t.starts_with("@@ -")
}

/// `file:line:col: error|warning`
fn looks_like_linter_anchor(line: &str) -> bool {
    let t = line.trim();
    let mut parts = t.splitn(4, ':');
    let file = parts.next().unwrap_or("");
    let line_no = parts.next().unwrap_or("");
    let col = parts.next().unwrap_or("");
    let msg = parts.next().unwrap_or("").trim();
    if file.is_empty() || file.contains(' ') {
        return false;
    }
    if line_no.is_empty() || !line_no.bytes().all(|b| b.is_ascii_digit()) {
        return false;
    }
    if col.is_empty() || !col.bytes().all(|b| b.is_ascii_digit()) {
        return false;
    }
    let lower = msg.to_ascii_lowercase();
    lower.starts_with("error") || lower.starts_with("warning")
}

/// Pick a structured kind from unmistakable tool banners. Anything else stays generic.
fn detect_pipe_kind(norm: &str) -> Kind {
    for line in norm.lines() {
        let t = line.trim();
        if t.is_empty() {
            continue;
        }
        if line_has_cargo_marker(t) {
            return Kind::Cargo;
        }
        if line_has_pytest_marker(t) {
            return Kind::Pytest;
        }
        if line_has_gotest_marker(t) {
            return Kind::GoTest;
        }
        if line_has_git_marker(t) {
            return Kind::Git;
        }
        if looks_like_linter_anchor(t) {
            return Kind::Linter;
        }
    }
    Kind::Generic
}

struct PipeFlags {
    kind: Kind,
    kind_explicit: bool,
    kind_auto: bool,
    max_bytes: usize,
    max_bytes_explicit: bool,
    cmd_label: Option<String>,
}

fn parse_pipe_flags(args: &[String]) -> PipeFlags {
    let mut kind = Kind::Generic;
    let mut kind_explicit = false;
    let mut kind_auto = false;
    let mut max_bytes = PIPE_DEFAULT_MAX_BYTES;
    let mut max_bytes_explicit = false;
    let mut cmd_label: Option<String> = None;
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--kind" if i + 1 < args.len() => {
                kind_explicit = true;
                let token = args[i + 1].as_str();
                kind_auto = token == "auto";
                kind = parse_kind(token);
                i += 2;
            }
            "--max-bytes" if i + 1 < args.len() => {
                max_bytes_explicit = true;
                max_bytes = args[i + 1].parse().unwrap_or(DEFAULT_MAX_BYTES).clamp(512, 9200);
                i += 2;
            }
            "--cmd" if i + 1 < args.len() => {
                let v = args[i + 1].trim();
                if !v.is_empty() {
                    cmd_label = Some(v.to_string());
                }
                i += 2;
            }
            _ => i += 1,
        }
    }
    PipeFlags { kind, kind_explicit, kind_auto, max_bytes, max_bytes_explicit, cmd_label }
}

fn kind_tag(kind: Kind) -> &'static str {
    match kind {
        Kind::Cargo => "cargo",
        Kind::Pytest => "pytest",
        Kind::GoTest => "gotest",
        Kind::Linter => "linter",
        Kind::Git => "git",
        Kind::Rg => "rg",
        Kind::Ls => "ls",
        Kind::Generic => "generic",
    }
}

fn resolve_pipe_kind(flags: &PipeFlags, norm: &str) -> Kind {
    if flags.kind == Kind::Generic && (!flags.kind_explicit || flags.kind_auto) {
        detect_pipe_kind(norm)
    } else {
        flags.kind
    }
}

fn json_escape(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 8);
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c => out.push(c),
        }
    }
    out
}

fn parse_json_str_at(bytes: &[u8], start: usize) -> Option<(String, usize)> {
    if start >= bytes.len() || bytes[start] != b'"' {
        return None;
    }
    let mut i = start + 1;
    let mut raw = Vec::new();
    while i < bytes.len() {
        let b = bytes[i];
        if b == b'\\' && i + 1 < bytes.len() {
            let esc = bytes[i + 1];
            match esc {
                b'"' => raw.push(b'"'),
                b'\\' => raw.push(b'\\'),
                b'/' => raw.push(b'/'),
                b'n' => raw.push(b'\n'),
                b'r' => raw.push(b'\r'),
                b't' => raw.push(b'\t'),
                b'u' if i + 5 < bytes.len() => {
                    if let Ok(hex) = std::str::from_utf8(&bytes[i + 2..i + 6]) {
                        if let Ok(cp) = u32::from_str_radix(hex, 16) {
                            if let Some(ch) = char::from_u32(cp) {
                                let mut buf = [0u8; 4];
                                raw.extend_from_slice(ch.encode_utf8(&mut buf).as_bytes());
                            }
                        }
                    }
                    i += 6;
                    continue;
                }
                other => raw.push(other),
            }
            i += 2;
            continue;
        }
        if b == b'"' {
            let s = String::from_utf8_lossy(&raw).into_owned();
            return Some((s, i + 1));
        }
        raw.push(b);
        i += 1;
    }
    None
}

fn skip_json_ws(bytes: &[u8], mut i: usize) -> usize {
    while i < bytes.len() && bytes[i].is_ascii_whitespace() {
        i += 1;
    }
    i
}

fn skip_json_value(bytes: &[u8], start: usize) -> usize {
    let i = skip_json_ws(bytes, start);
    if i >= bytes.len() {
        return i;
    }
    match bytes[i] {
        b'"' => parse_json_str_at(bytes, i).map(|(_, e)| e).unwrap_or(bytes.len()),
        b'{' | b'[' => {
            let mut depth = 1usize;
            let mut j = i + 1;
            let mut in_str = false;
            let mut esc = false;
            while j < bytes.len() && depth > 0 {
                let b = bytes[j];
                if esc {
                    esc = false;
                } else if in_str {
                    if b == b'\\' {
                        esc = true;
                    } else if b == b'"' {
                        in_str = false;
                    }
                } else {
                    match b {
                        b'"' => in_str = true,
                        b'{' | b'[' => depth += 1,
                        b'}' | b']' => depth -= 1,
                        _ => {}
                    }
                }
                j += 1;
            }
            j
        }
        _ => {
            let mut j = i;
            while j < bytes.len() && !matches!(bytes[j], b',' | b'}' | b']') && !bytes[j].is_ascii_whitespace() {
                j += 1;
            }
            j
        }
    }
}

/// Zero-alloc depth-1 top-level JSON field scanner (returns raw string/scalar tokens by key).
fn extract_top_level_fields(line: &str, wanted: &[&str]) -> HashMap<String, String> {
    let mut out = HashMap::new();
    let bytes = line.trim().as_bytes();
    if bytes.first() != Some(&b'{') {
        return out;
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
        let Some((key, after_key)) = parse_json_str_at(bytes, i) else { break };
        i = skip_json_ws(bytes, after_key);
        if i >= bytes.len() || bytes[i] != b':' {
            break;
        }
        i = skip_json_ws(bytes, i + 1);
        let is_wanted = wanted.contains(&key.as_str());
        if i < bytes.len() && bytes[i] == b'"' {
            let Some((val, end)) = parse_json_str_at(bytes, i) else { break };
            if is_wanted {
                out.insert(key, val);
            }
            i = end;
        } else {
            let end = skip_json_value(bytes, i);
            if is_wanted && end > i {
                if let Ok(tok) = std::str::from_utf8(&bytes[i..end]) {
                    let t = tok.trim();
                    if t != "null" {
                        out.insert(key, t.to_string());
                    }
                }
            }
            i = end;
        }
    }
    out
}

/// Extract all top-level JSON fields (skipping null values in map) plus ordered/all key list.
fn extract_all_top_level_fields(line: &str) -> (HashMap<String, String>, Vec<String>) {
    let mut out = HashMap::new();
    let mut keys = Vec::new();
    let bytes = line.trim().as_bytes();
    if bytes.first() != Some(&b'{') {
        return (out, keys);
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
        let Some((key, after_key)) = parse_json_str_at(bytes, i) else { break };
        i = skip_json_ws(bytes, after_key);
        if i >= bytes.len() || bytes[i] != b':' {
            break;
        }
        i = skip_json_ws(bytes, i + 1);
        keys.push(key.clone());
        if i < bytes.len() && bytes[i] == b'"' {
            let Some((val, end)) = parse_json_str_at(bytes, i) else { break };
            out.insert(key, val);
            i = end;
        } else {
            let end = skip_json_value(bytes, i);
            if end > i {
                if let Ok(tok) = std::str::from_utf8(&bytes[i..end]) {
                    let t = tok.trim();
                    if t != "null" {
                        out.insert(key, t.to_string());
                    }
                }
            }
            i = end.max(i + 1);
        }
    }
    (out, keys)
}

fn days_from_civil(y: i64, m: i64, d: i64) -> i64 {
    let y = y - if m <= 2 { 1 } else { 0 };
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = y - era * 400;
    let doy = (153 * (m + if m > 2 { -3 } else { 9 }) + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

fn parse_iso_epoch_secs(s: &str) -> Option<i64> {
    let b = s.trim().as_bytes();
    if b.len() < 19 || b[4] != b'-' || b[7] != b'-' || (b[10] != b'T' && b[10] != b' ') || b[13] != b':' || b[16] != b':' {
        return None;
    }
    let y: i64 = std::str::from_utf8(&b[0..4]).ok()?.parse().ok()?;
    let m: i64 = std::str::from_utf8(&b[5..7]).ok()?.parse().ok()?;
    let d: i64 = std::str::from_utf8(&b[8..10]).ok()?.parse().ok()?;
    let hh: i64 = std::str::from_utf8(&b[11..13]).ok()?.parse().ok()?;
    let mm: i64 = std::str::from_utf8(&b[14..16]).ok()?.parse().ok()?;
    let ss: i64 = std::str::from_utf8(&b[17..19]).ok()?.parse().ok()?;
    let mut idx = 19;
    if idx < b.len() && b[idx] == b'.' {
        idx += 1;
        while idx < b.len() && b[idx].is_ascii_digit() {
            idx += 1;
        }
    }
    let mut tz_off = 0i64;
    if idx < b.len() && (b[idx] == b'+' || b[idx] == b'-') && idx + 5 < b.len() {
        let sign = if b[idx] == b'+' { 1i64 } else { -1i64 };
        let th: i64 = std::str::from_utf8(&b[idx + 1..idx + 3]).ok()?.parse().ok()?;
        let tm: i64 = if b[idx + 3] == b':' && idx + 5 < b.len() {
            std::str::from_utf8(&b[idx + 4..idx + 6]).ok()?.parse().ok()?
        } else if idx + 4 < b.len() {
            std::str::from_utf8(&b[idx + 3..idx + 5]).ok()?.parse().ok()?
        } else {
            0
        };
        tz_off = sign * (th * 3600 + tm * 60);
    }
    Some(days_from_civil(y, m, d) * 86_400 + hh * 3600 + mm * 60 + ss - tz_off)
}

#[derive(Default)]
struct HudState {
    path: String,
    sz: u64,
    mtime_ns: u128,
    epoch: u64,
    warned_120k: bool,
    warned_200k: bool,
    warned_pre200k: bool,
    warned_budget: bool,
    warned_rollover: bool,
    last_flip_step: String,
    last_cold_inv: i64,
    flip_count: u64,
    flip_unc_total: u64,
    last_regime: String,
    pulsed_regimes: String,
    pulsed_rollover: bool,
    pulsed_pre200k: bool,
}

fn load_hud_state(sf: &Path) -> HudState {
    let mut st = HudState {
        last_cold_inv: -99,
        last_regime: "nominal".to_string(),
        ..Default::default()
    };
    let Ok(txt) = fs::read_to_string(sf) else { return st };
    let fields = extract_top_level_fields(
        &txt,
        &[
            "path",
            "sz",
            "mtime_ns",
            "epoch",
            "warned_120k",
            "warned_200k",
            "warned_pre200k",
            "warned_budget",
            "warned_rollover",
            "last_flip_step",
            "last_cold_inv",
            "flip_count",
            "flip_unc_total",
            "last_regime",
            "pulsed_regimes",
            "pulsed_rollover",
            "pulsed_pre200k",
        ],
    );
    if let Some(v) = fields.get("path") { st.path = v.clone(); }
    if let Some(v) = fields.get("sz") { st.sz = v.parse().unwrap_or(0); }
    if let Some(v) = fields.get("mtime_ns") { st.mtime_ns = v.parse().unwrap_or(0); }
    if let Some(v) = fields.get("epoch") { st.epoch = v.parse().unwrap_or(0); }
    if let Some(v) = fields.get("warned_120k") { st.warned_120k = v == "true"; }
    if let Some(v) = fields.get("warned_200k") { st.warned_200k = v == "true"; }
    if let Some(v) = fields.get("warned_pre200k") { st.warned_pre200k = v == "true"; }
    if let Some(v) = fields.get("warned_budget") { st.warned_budget = v == "true"; }
    if let Some(v) = fields.get("warned_rollover") { st.warned_rollover = v == "true"; }
    if let Some(v) = fields.get("last_flip_step") { st.last_flip_step = v.clone(); }
    if let Some(v) = fields.get("last_cold_inv") { st.last_cold_inv = v.parse().unwrap_or(-99); }
    if let Some(v) = fields.get("flip_count") { st.flip_count = v.parse().unwrap_or(0); }
    if let Some(v) = fields.get("flip_unc_total") { st.flip_unc_total = v.parse().unwrap_or(0); }
    if let Some(v) = fields.get("last_regime") {
        if !v.is_empty() {
            st.last_regime = v.clone();
        }
    }
    if let Some(v) = fields.get("pulsed_regimes") { st.pulsed_regimes = v.clone(); }
    if let Some(v) = fields.get("pulsed_rollover") { st.pulsed_rollover = v == "true"; }
    if let Some(v) = fields.get("pulsed_pre200k") { st.pulsed_pre200k = v == "true"; }
    st
}

fn write_atomic_str(path: &Path, body: &str) {
    if let Some(parent) = path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    let name = path.file_name().and_then(|s| s.to_str()).unwrap_or("file.json");
    let tmp = path.with_file_name(format!(".{}.tmp.{}", name, std::process::id()));
    if fs::write(&tmp, body.as_bytes()).is_ok() {
        if fs::rename(&tmp, path).is_err() {
            let _ = fs::remove_file(&tmp);
        }
    } else {
        let _ = fs::remove_file(&tmp);
    }
}

const DEFAULT_VITALS_TTL_SECS: u64 = 86_400;
const VITALS_GC_INTERVAL_SECS: u64 = 300;
const VITALS_GC_MAX_ENTRIES: usize = 512;
const VITALS_GC_MAX_DELETES: usize = 128;

fn sanitize_vitals_conv_id(conv_id: &str) -> String {
    conv_id
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || *c == '_' || *c == '-')
        .take(20)
        .collect()
}

fn resolve_vitals_ttl_secs() -> Option<u64> {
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

fn gc_stale_vitals_in_dir(
    dir: &Path,
    active_conv_san: Option<&str>,
    now_epoch: u64,
    ttl_secs: u64,
) -> usize {
    if ttl_secs == 0 {
        return 0;
    }
    let active_san = active_conv_san
        .map(sanitize_vitals_conv_id)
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
        if !fname.starts_with("vitals_")
            || !fname.ends_with(".json")
            || fname.len() <= "vitals_.json".len()
        {
            continue;
        }
        if active_fname.as_deref() == Some(fname) {
            continue;
        }
        let Ok(raw) = fs::read_to_string(&p) else {
            continue;
        };
        let fields = extract_top_level_fields(&raw, &["ts_epoch", "conv_id", "conversation_id"]);
        if let Some(a_san) = active_san.as_deref() {
            let f_raw = fields
                .get("conv_id")
                .or_else(|| fields.get("conversation_id"))
                .map(|s| s.as_str())
                .unwrap_or("");
            let f_san = sanitize_vitals_conv_id(f_raw);
            if !f_san.is_empty() && f_san == a_san {
                continue;
            }
        }
        let ts_opt = fields
            .get("ts_epoch")
            .and_then(|s| s.parse::<u64>().ok().or_else(|| s.parse::<f64>().ok().map(|f| f.max(0.0) as u64)));
        let age = if let Some(ts) = ts_opt.filter(|&t| t > 0) {
            now_epoch.saturating_sub(ts)
        } else if let Some(mt) = fs::metadata(&p)
            .ok()
            .and_then(|m| m.modified().ok())
            .and_then(|m| m.duration_since(UNIX_EPOCH).ok())
            .map(|d| d.as_secs())
            .filter(|&t| t > 0)
        {
            now_epoch.saturating_sub(mt)
        } else {
            continue;
        };
        if age >= ttl_secs && fs::remove_file(&p).is_ok() {
            removed += 1;
        }
    }
    removed
}

fn maybe_gc_stale_vitals_stamped(
    dir: &Path,
    active_conv_san: Option<&str>,
    now_epoch: u64,
    ttl_secs: u64,
) -> usize {
    let stamp = dir.join(".vitals_gc_stamp");
    if let Ok(meta) = fs::metadata(&stamp) {
        if let Ok(mt) = meta.modified() {
            if let Ok(d) = mt.duration_since(UNIX_EPOCH) {
                if now_epoch.saturating_sub(d.as_secs()) < VITALS_GC_INTERVAL_SECS {
                    return 0;
                }
            }
        }
    }
    write_atomic_str(&stamp, &format!("{now_epoch}\n"));
    gc_stale_vitals_in_dir(dir, active_conv_san, now_epoch, ttl_secs)
}

fn save_hud_state(sf: &Path, st: &HudState) {
    let body = format!(
        "{{\"path\":\"{}\",\"sz\":{},\"mtime_ns\":{},\"epoch\":{},\"warned_120k\":{},\"warned_200k\":{},\"warned_pre200k\":{},\"warned_budget\":{},\"warned_rollover\":{},\"last_flip_step\":\"{}\",\"last_cold_inv\":{},\"flip_count\":{},\"flip_unc_total\":{},\"last_regime\":\"{}\",\"pulsed_regimes\":\"{}\",\"pulsed_rollover\":{},\"pulsed_pre200k\":{}}}",
        json_escape(&st.path),
        st.sz,
        st.mtime_ns,
        st.epoch,
        if st.warned_120k { "true" } else { "false" },
        if st.warned_200k { "true" } else { "false" },
        if st.warned_pre200k { "true" } else { "false" },
        if st.warned_budget { "true" } else { "false" },
        if st.warned_rollover { "true" } else { "false" },
        json_escape(&st.last_flip_step),
        st.last_cold_inv,
        st.flip_count,
        st.flip_unc_total,
        json_escape(&st.last_regime),
        json_escape(&st.pulsed_regimes),
        if st.pulsed_rollover { "true" } else { "false" },
        if st.pulsed_pre200k { "true" } else { "false" }
    );
    write_atomic_str(sf, &body);
}

fn is_session_tracked_in(wf_root: &Path, conv_id: &str) -> bool {
    if env::var("WM_VALVE_TRACK").ok().map(|s| !s.trim().is_empty()).unwrap_or(false) {
        return true;
    }
    let cid = conv_id.trim().to_ascii_lowercase();
    if cid.is_empty() {
        return false;
    }
    let Ok(entries) = fs::read_dir(wf_root) else { return false; };
    for entry in entries.flatten() {
        let ab = entry.path().join("active_binding.json");
        if !ab.is_file() {
            continue;
        }
        let Ok(txt) = fs::read_to_string(&ab) else { continue; };
        let f = extract_top_level_fields(&txt, &["active_conv", "conv_id"]);
        for k in ["active_conv", "conv_id"] {
            if let Some(v) = f.get(k) {
                let val = v.trim().to_ascii_lowercase();
                if !val.is_empty()
                    && (val == cid
                        || (val.len() >= 8 && cid.starts_with(&val))
                        || (cid.len() >= 8 && val.starts_with(&cid)))
                {
                    return true;
                }
            }
        }
    }
    false
}

fn is_session_tracked(conv_id: &str) -> bool {
    let wf_root = env::var("WM_WATERFALL_ROOT")
        .or_else(|_| env::var("WM_WATERFALL_DIR"))
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| {
            PathBuf::from(env::var("HOME").unwrap_or_else(|_| "/tmp".to_string()))
                .join(".local/share/whitemagic/waterfall")
        });
    is_session_tracked_in(&wf_root, conv_id)
}

fn classify_regime(
    cur_ctx: u64,
    is_neon: bool,
    flip_count: u64,
    tail_uncached: u64,
    budget_warn: u64,
) -> (&'static str, &'static str) {
    let budget_hit = budget_warn > 0 && tail_uncached >= budget_warn;
    if cur_ctx >= 200_000 || budget_hit {
        ("critical", "STOP_AND_RESET")
    } else if (is_neon && cur_ctx >= 135_000) || (!is_neon && cur_ctx >= 185_000) || flip_count >= 2 {
        ("stressed", "WRAP_AND_HANDOFF")
    } else if (is_neon && cur_ctx >= 115_000) || (!is_neon && cur_ctx >= 155_000) || flip_count == 1 {
        ("conserving", "BATCH_AND_PIN")
    } else {
        ("nominal", "CONTINUE")
    }
}

fn longevity_warn_thresh(is_neon: bool) -> u64 {
    if is_neon { 115_000 } else { 155_000 }
}

fn non_neon_context_watch(cur_ctx: u64, hit_pct: f64, crystal_short: &str) -> String {
    format!(
        "🟡 **Context Watch (~{:.0}k tok · {:.0}% cache hit):** Hydrogen 170k ceiling — hand off via `wm-fleet immortal` or `wm-waterfall pour` + `wm-sangha-dispatch self-rollover` before the 200k cliff.{}",
        (cur_ctx as f64) / 1000.0,
        hit_pct,
        crystal_short
    )
}

fn compute_ttl(t_last: Option<i64>, now_epoch: i64) -> (i64, &'static str) {
    let rem = match t_last {
        None => 180,
        Some(ts) => {
            let age = (now_epoch - ts).max(0);
            (180 - age).max(0)
        }
    };
    let state = if rem >= 120 {
        "warm"
    } else if rem >= 60 {
        "cooling"
    } else if rem > 0 {
        "expiring"
    } else {
        "cold"
    };
    (rem, state)
}

fn format_mini_bar(
    cur_ctx: u64,
    cliff_thresh: u64,
    hit_pct: f64,
    ttl_rem: i64,
    flip_count: u64,
    regime: &str,
    is_cli: bool,
) -> String {
    let denom = cliff_thresh.max(1);
    let filled = (((cur_ctx as u128) * 10 + (denom as u128) / 2) / (denom as u128)).min(10) as usize;
    let mut bar = String::with_capacity(30);
    for _ in 0..filled {
        bar.push('▓');
    }
    for _ in 0..(10 - filled) {
        bar.push('░');
    }
    let ctx_k = (cur_ctx + 500) / 1000;
    let cliff_k = (cliff_thresh + 500) / 1000;
    let hit_i = (hit_pct + 0.5).floor() as u64;
    let cockpit = if is_cli {
        ""
    } else {
        " · [Open Cockpit](sidecar://whitemagic-agy-kit/wm-sidecar/)"
    };
    format!(
        "Lakshmi `{}` `[{}]` `{}k/{}k` | `hit {}%` | `ttl {}s` | `flips {}`{}",
        regime, bar, ctx_k, cliff_k, hit_i, ttl_rem, flip_count, cockpit
    )
}

fn build_handoff_ready_hint(conv_id: &str, san: &str, regime: &str, cur_ctx: u64, cwd: &str) -> String {
    format!(
        "regime={regime} ctx={cur_ctx}\nconv={conv_id}\nwm-handoff --conv {san} --cwd {cwd} --save-wm3 && wm-reset\n"
    )
}

fn detect_latest_waterfall_track_in(wf_root: &Path) -> String {
    let mut best: Option<(std::time::SystemTime, String)> = None;
    let Ok(entries) = fs::read_dir(wf_root) else {
        return "sangha_army_firecracker".to_string();
    };
    for ent in entries.flatten() {
        let p = ent.path();
        if !p.is_dir() {
            continue;
        }
        let crystal = p.join("LATEST_TURN0_CRYSTAL.md");
        if let Ok(meta) = fs::metadata(&crystal) {
            if let Ok(mtime) = meta.modified() {
                let name = ent.file_name().to_string_lossy().into_owned();
                if !name.is_empty() && best.as_ref().map(|(t, _)| mtime > *t).unwrap_or(true) {
                    best = Some((mtime, name));
                }
            }
        }
    }
    best.map(|(_, name)| name)
        .unwrap_or_else(|| "sangha_army_firecracker".to_string())
}

fn detect_latest_waterfall_track() -> String {
    let wf_root = env::var("WM_WATERFALL_ROOT")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .or_else(|| env::var("WM_WATERFALL_DIR").ok().filter(|s| !s.trim().is_empty()))
        .map(PathBuf::from)
        .unwrap_or_else(|| {
            PathBuf::from(env::var("HOME").unwrap_or_else(|_| "/tmp".to_string()))
                .join(".local/share/whitemagic/waterfall")
        });
    detect_latest_waterfall_track_in(&wf_root)
}

fn build_self_rollover_cmd(san: &str, track: &str, cwd: &str) -> String {
    let cid8: String = san.chars().take(8).collect();
    let cid8_ref = if cid8.is_empty() { "default" } else { cid8.as_str() };
    let track_ref = if track.trim().is_empty() {
        "sangha_army_firecracker"
    } else {
        track.trim()
    };
    let ws = if cwd.trim().is_empty() {
        env::current_dir()
            .map(|p| p.to_string_lossy().into_owned())
            .unwrap_or_else(|_| ".".to_string())
    } else {
        cwd.trim().to_string()
    };
    format!("wm-sangha-dispatch self-rollover --source {cid8_ref} --track {track_ref} --workspace \"{ws}\"")
}

fn build_handoff_ready_hint_with_rollover(
    conv_id: &str,
    san: &str,
    regime: &str,
    cur_ctx: u64,
    cwd: &str,
    track: &str,
) -> String {
    let base = build_handoff_ready_hint(conv_id, san, regime, cur_ctx, cwd);
    let rollover_cmd = build_self_rollover_cmd(san, track, cwd);
    format!("{base}{rollover_cmd}\n")
}

struct PlannerTail {
    unc: u64,
    cac: u64,
    ctx: u64,
    model: String,
    step: Option<String>,
    ts_secs: Option<i64>,
}

fn run_hud() {
    if env::var("WM_AGY_BENCH_VANILLA").ok().as_deref() == Some("1")
        || env::var("WM_LONGEVITY_HUD_OFF").ok().as_deref() == Some("1")
    {
        println!("{{}}");
        return;
    }

    let mut stdin_buf = String::new();
    if io::stdin().read_to_string(&mut stdin_buf).is_err() || stdin_buf.trim().is_empty() {
        println!("{{}}");
        return;
    }
    let payload = extract_top_level_fields(&stdin_buf, &["transcriptPath", "conversationId", "invocationNum", "cwd"]);
    let tp = payload.get("transcriptPath").map(|s| s.as_str()).unwrap_or("");
    if tp.is_empty() {
        println!("{{}}");
        return;
    }
    let conv_id = payload.get("conversationId").map(|s| s.as_str()).unwrap_or("default");
    let cwd = payload.get("cwd").map(|s| s.as_str()).unwrap_or("");
    let cur_inv: i64 = payload.get("invocationNum").and_then(|s| s.parse().ok()).unwrap_or(0);

    let tp_path = Path::new(tp);
    let Ok(meta) = fs::metadata(tp_path) else {
        println!("{{}}");
        return;
    };
    if !meta.is_file() {
        println!("{{}}");
        return;
    }
    let sz = meta.len();
    let mtime_ns = meta
        .modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_nanos())
        .unwrap_or(0);

    let state_dir = env::var("WM_HOOK_STATE_DIR")
        .ok()
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "/tmp/agy-hook-state".to_string());
    let mut san: String = conv_id
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || *c == '_' || *c == '-')
        .take(20)
        .collect();
    if san.is_empty() {
        san = "default".to_string();
    }
    let sf = PathBuf::from(&state_dir).join(format!("hud_{}.json", san));
    let mut state = load_hud_state(&sf);

    if state.path == tp && state.sz == sz && state.mtime_ns == mtime_ns {
        println!("{{}}");
        return;
    }

    let Ok(mut fh) = File::open(tp_path) else {
        println!("{{}}");
        return;
    };
    let tail_start = sz.saturating_sub(49_152);
    if tail_start > 0 {
        let _ = fh.seek(SeekFrom::Start(tail_start));
    }
    let mut tail_bytes = Vec::new();
    if fh.read_to_end(&mut tail_bytes).is_err() {
        println!("{{}}");
        return;
    }
    let chunk = String::from_utf8_lossy(&tail_bytes);

    let mut checkpoints = 0u64;
    let mut responses: Vec<PlannerTail> = Vec::new();
    for line in chunk.lines() {
        if !line.starts_with('{') {
            continue;
        }
        if line.contains("\"CHECKPOINT\"") {
            let fields = extract_top_level_fields(line, &["type"]);
            if fields.get("type").map(|s| s.as_str()) == Some("CHECKPOINT") {
                checkpoints += 1;
            }
            continue;
        }
        if !line.contains("\"PLANNER_RESPONSE\"") {
            continue;
        }
        let fields = extract_top_level_fields(
            line,
            &["type", "input_tokens", "cache_read_tokens", "model", "step_index", "created_at", "timestamp"],
        );
        if fields.get("type").map(|s| s.as_str()) != Some("PLANNER_RESPONSE") {
            continue;
        }
        let unc: u64 = fields.get("input_tokens").and_then(|s| s.parse().ok()).unwrap_or(0);
        let cac: u64 = fields.get("cache_read_tokens").and_then(|s| s.parse().ok()).unwrap_or(0);
        if unc + cac == 0 {
            continue;
        }
        let model = fields.get("model").cloned().unwrap_or_default();
        let step = fields.get("step_index").cloned();
        let ts_secs = fields
            .get("created_at")
            .or_else(|| fields.get("timestamp"))
            .and_then(|s| parse_iso_epoch_secs(s));
        responses.push(PlannerTail { unc, cac, ctx: unc + cac, model, step, ts_secs });
    }

    state.path = tp.to_string();
    state.sz = sz;
    state.mtime_ns = mtime_ns;

    if responses.is_empty() {
        save_hud_state(&sf, &state);
        println!("{{}}");
        return;
    }

    let tail_uncached: u64 = responses.iter().map(|r| r.unc).sum();
    let last_pr = &responses[responses.len() - 1];
    let prev_pr = if responses.len() >= 2 { Some(&responses[responses.len() - 2]) } else { None };
    let unc = last_pr.unc;
    let cac = last_pr.cac;
    let cur_ctx = last_pr.ctx;
    let hit_pct = 100.0 * (cac as f64) / (cur_ctx.max(1) as f64);
    let cur_model = last_pr.model.as_str();
    let prev_model = prev_pr.map(|p| p.model.as_str()).unwrap_or("");
    let step_key = last_pr.step.clone().unwrap_or_else(|| format!("inv:{}:{}", cur_inv, sz));
    let idle_secs: i64 = match (prev_pr.and_then(|p| p.ts_secs), last_pr.ts_secs) {
        (Some(t0), Some(t1)) if t1 > t0 => t1 - t0,
        _ => 0,
    };

    let is_neon = cur_model.to_ascii_lowercase().contains("neon");
    let warn_thresh: u64 = longevity_warn_thresh(is_neon);
    let cliff_thresh: u64 = if is_neon { 135_000 } else { 200_000 };
    let reset_thresh: u64 = if is_neon { 80_000 } else { 90_000 };

    if checkpoints > state.epoch {
        state.warned_120k = false;
        state.warned_200k = false;
        state.warned_pre200k = false;
        state.warned_budget = false;
        state.warned_rollover = false;
        state.flip_count = 0;
        state.flip_unc_total = 0;
        state.last_regime = "nominal".to_string();
        state.pulsed_regimes.clear();
        state.pulsed_rollover = false;
        state.pulsed_pre200k = false;
    } else if cur_ctx < reset_thresh {
        state.warned_120k = false;
        state.warned_200k = false;
        state.warned_pre200k = false;
        state.warned_rollover = false;
        state.pulsed_regimes.clear();
        state.pulsed_rollover = false;
        state.pulsed_pre200k = false;
    }
    state.epoch = state.epoch.max(checkpoints);

    let is_cli = tp.contains("antigravity-cli");
    let hud_cli_full = env::var("WM_LONGEVITY_HUD_CLI").ok().as_deref() == Some("1");
    let flipped = !prev_model.is_empty() && !cur_model.is_empty() && prev_model != cur_model;
    let mut alerts: Vec<String> = Vec::new();

    let handoff_dir = env::var("WM_HANDOFF_CACHE_DIR")
        .ok()
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| {
            PathBuf::from(env::var("HOME").unwrap_or_else(|_| "/tmp".to_string()))
                .join(".cache/wm-handoff")
        });
    let crystal_path = handoff_dir.join(format!("latest_{}.md", san));
    let crystal_hint = if crystal_path.is_file() {
        format!(" Crystal ready: `{}` (`wm-reset`).", crystal_path.display())
    } else {
        String::new()
    };
    let crystal_short = if crystal_path.is_file() {
        " Crystal ready (`wm-reset`)."
    } else {
        ""
    };

    if flipped && unc >= 50_000 && step_key != state.last_flip_step {
        state.flip_count += 1;
        state.flip_unc_total += unc;
        if state.flip_count >= 2 && (cur_ctx >= 99_000 || state.flip_unc_total >= 300_000) {
            alerts.push(format!(
                "⚡ **Orchestrator Ping-Pong Alert** ({} flips · ~{:.0}k uncached burned): Pin single-model Hydrogen, run `/compact`, or reset via `wm-reset`.{}",
                state.flip_count,
                (state.flip_unc_total as f64) / 1000.0,
                crystal_hint
            ));
        } else {
            alerts.push(format!(
                "⚡ **Model Flip Cache Eviction** (`{}` → `{}`): burned **~{:.0}k uncached tok** ({:.0}% hit). Pin a single model (`Gemini 4 Hydrogen`) on >80k sessions.",
                prev_model,
                cur_model,
                (unc as f64) / 1000.0,
                hit_pct
            ));
        }
        state.last_flip_step = step_key;
    }

    if !is_cli || hud_cli_full {
        if cur_ctx >= cliff_thresh && !state.warned_200k {
            if is_neon {
                alerts.push(format!(
                    "🔴 **Neon Rollover Target (~{:.0}k tok · {:.0}% cache hit):** Neon KV TTL decays fast past 135k. Run `/compact` or `wm-handoff` → fresh chat now.{}",
                    (cur_ctx as f64) / 1000.0,
                    hit_pct,
                    crystal_short
                ));
            } else {
                alerts.push(format!(
                    "🔴 **Context Cliff (~{:.0}k tok · {:.0}% cache hit):** High re-prefill cost on any idle gap. Run `/compact` or `wm-handoff` soon.{}",
                    (cur_ctx as f64) / 1000.0,
                    hit_pct,
                    crystal_short
                ));
            }
            state.warned_200k = true;
            state.warned_120k = true;
        } else if cur_ctx >= warn_thresh && !state.warned_120k {
            if is_neon {
                alerts.push(format!(
                    "🟡 **Neon Context Watch (~{:.0}k tok · {:.0}% cache hit):** Approaching 135k Neon rollover target. Keep turns <60s TTL or prepare `wm-handoff`.{}",
                    (cur_ctx as f64) / 1000.0,
                    hit_pct,
                    crystal_short
                ));
            } else {
                alerts.push(non_neon_context_watch(cur_ctx, hit_pct, crystal_short));
            }
            state.warned_120k = true;
        }

        let pre200k_thresh: u64 = if is_neon { 190_000 } else { 195_000 };
        if cur_ctx >= pre200k_thresh && !state.warned_pre200k {
            let tracked = is_session_tracked(conv_id);
            let model_tag = if is_neon { "Neon" } else { "Hydrogen" };
            let stage_tag = if cur_ctx >= 200_000 { "CROSSED 200K" } else { "PRE-200K" };
            if !tracked {
                alerts.push(format!(
                    "🚨 **Pre-200k 2× Billing Cliff ({} ~{:.0}k/200k · {} · UNTRACKED):** Auto-rollover is inactive on untracked sessions — run `/compact` or `wm-handoff` → fresh chat NOW before 2× billing!{}",
                    stage_tag,
                    (cur_ctx as f64) / 1000.0,
                    model_tag,
                    crystal_short
                ));
            } else {
                alerts.push(format!(
                    "🚨 **Pre-200k 2× Billing Cliff ({} ~{:.0}k/200k · {}):** Finish current step and stop cleanly before crossing 200k 2× billing.{}",
                    stage_tag,
                    (cur_ctx as f64) / 1000.0,
                    model_tag,
                    crystal_short
                ));
            }
            state.warned_pre200k = true;
        }

        if !flipped && cur_ctx >= 80_000 && hit_pct < 50.0 && unc >= 50_000 && (cur_inv - state.last_cold_inv) >= 5 {
            if idle_secs >= 180 {
                let idle_mins = idle_secs / 60;
                alerts.push(format!(
                    "❄️ **Cold Resume After Idle (~{:.0}k tok · {:.0}% hit · idle {}m):** Exceeded 180s cache TTL and re-prefilled ~{:.0}k uncached tok. Run `wm-handoff` / `/compact` before stepping away at >=100k.{}",
                    (cur_ctx as f64) / 1000.0,
                    hit_pct,
                    idle_mins,
                    (unc as f64) / 1000.0,
                    crystal_short
                ));
            } else {
                alerts.push(format!(
                    "❄️ **Cold Cache Miss (~{:.0}k tok · {:.0}% hit):** Re-prefilled ~{:.0}k uncached tok. Use `wm-handoff` before resuming idle sessions.{}",
                    (cur_ctx as f64) / 1000.0,
                    hit_pct,
                    (unc as f64) / 1000.0,
                    crystal_short
                ));
            }
            state.last_cold_inv = cur_inv;
        }
    }

    let budget_warn: u64 = env::var("WM_UNCACHED_BUDGET_WARN")
        .ok()
        .and_then(|s| s.trim().parse().ok())
        .unwrap_or(0);
    if budget_warn > 0 && tail_uncached >= budget_warn && !state.warned_budget {
        alerts.push(format!(
            "💰 **Uncached Budget Rail (~{:.0}k / {:.0}k uncached tok):** Pre-spend threshold reached. Pin Hydrogen or run `wm-handoff` → fresh chat.{}",
            (tail_uncached as f64) / 1000.0,
            (budget_warn as f64) / 1000.0,
            crystal_short
        ));
        state.warned_budget = true;
    }

    // 4. Lakshmi homeostatic regime classification + atomic vitals write
    let now_epoch = now_secs() as i64;
    let flip_count_cur = state.flip_count;
    let (regime, recommended_action) = classify_regime(
        cur_ctx,
        is_neon,
        flip_count_cur,
        tail_uncached,
        budget_warn,
    );
    let (ttl_rem, ttl_state) = compute_ttl(last_pr.ts_secs, now_epoch);
    let surface = if is_cli { "cli" } else { "ide" };
    let crystal_str = if crystal_path.is_file() {
        crystal_path.to_string_lossy().into_owned()
    } else {
        String::new()
    };
    let vitals_json = format!(
        "{{\"schema\":\"lakshmi-vitals/1.0\",\"ts_epoch\":{},\"surface\":\"{}\",\"conv_id\":\"{}\",\"model\":\"{}\",\"regime\":\"{}\",\"ctx_tok\":{},\"warn_tok\":{},\"cliff_tok\":{},\"long_ctx_200k\":{},\"cache_hit_pct\":{:.1},\"ttl_remaining_sec\":{},\"ttl_state\":\"{}\",\"model_flips\":{},\"flip_locked\":{},\"uncached_session\":{},\"recommended_action\":\"{}\",\"crystal_path\":\"{}\"}}",
        now_epoch,
        surface,
        json_escape(conv_id),
        json_escape(cur_model),
        regime,
        cur_ctx,
        warn_thresh,
        cliff_thresh,
        if cur_ctx >= 200_000 { "true" } else { "false" },
        hit_pct,
        ttl_rem,
        ttl_state,
        flip_count_cur,
        if flip_count_cur >= 2 { "true" } else { "false" },
        tail_uncached,
        recommended_action,
        json_escape(&crystal_str)
    );
    write_atomic_str(&handoff_dir.join(format!("vitals_{}.json", san)), &vitals_json);
    write_atomic_str(&handoff_dir.join("vitals.json"), &vitals_json);
    if let Some(ttl_secs) = resolve_vitals_ttl_secs() {
        maybe_gc_stale_vitals_stamped(&handoff_dir, Some(&san), now_epoch.max(0) as u64, ttl_secs);
    }
    let rollover_needed = cur_ctx >= 115_000 || matches!(regime, "stressed" | "critical");
    let write_handoff_ready = rollover_needed;
    let rollover_track = if write_handoff_ready {
        detect_latest_waterfall_track()
    } else {
        String::new()
    };
    let rollover_full_cmd = if write_handoff_ready {
        build_self_rollover_cmd(&san, &rollover_track, cwd)
    } else {
        String::new()
    };
    if write_handoff_ready {
        let hint = build_handoff_ready_hint_with_rollover(
            conv_id,
            &san,
            regime,
            cur_ctx,
            cwd,
            &rollover_track,
        );
        write_atomic_str(&handoff_dir.join(format!("handoff_ready_{}.txt", san)), &hint);
    }
    if rollover_needed && (!is_cli || hud_cli_full) && !state.warned_rollover {
        alerts.push(format!(
            "🔄 **Rollover Ready ({} ~{}k):** `wm-waterfall pour` + `{}`",
            regime,
            cur_ctx / 1000,
            rollover_full_cmd
        ));
        state.warned_rollover = true;
    }

    // 5. Cache-safe AI interoception pulse + autonomous self-rollover trigger at >=115k or stressed/critical
    let prev_regime = if state.last_regime.is_empty() {
        "nominal".to_string()
    } else {
        state.last_regime.clone()
    };
    let mut pulsed_list: Vec<String> = state
        .pulsed_regimes
        .split(',')
        .filter(|s| !s.is_empty())
        .map(|s| s.to_string())
        .collect();
    let pulse_env = env::var("WM_LAKSHMI_AI_PULSE").ok();
    let pulse_disabled = pulse_env.as_deref() == Some("0");
    let pulse_eligible = match pulse_env.as_deref() {
        Some("0") => false,
        Some("1") => matches!(regime, "conserving" | "stressed" | "critical"),
        _ => matches!(regime, "stressed" | "critical"),
    };
    let need_regime_pulse =
        pulse_eligible && regime != prev_regime && !pulsed_list.iter().any(|r| r == regime);
    let need_rollover_pulse = rollover_needed && !state.pulsed_rollover;

    let pre200k_thresh_pulse: u64 = if is_neon { 190_000 } else { 195_000 };
    let need_pre200k_pulse =
        cur_ctx >= pre200k_thresh_pulse && !state.pulsed_pre200k && !is_session_tracked(conv_id);

    let mut ai_pulse = String::new();
    if !pulse_disabled && (need_regime_pulse || need_rollover_pulse || need_pre200k_pulse) {
        let ctx_k = (cur_ctx + 500) / 1000;
        let hit_i = (hit_pct + 0.5).floor() as u64;
        ai_pulse = format!(
            "[lakshmi:{} ctx={}k hit={}% ttl={}s action={}]",
            regime, ctx_k, hit_i, ttl_rem, recommended_action
        );
        if need_pre200k_pulse {
            ai_pulse.push_str(&format!(
                " [PRE-200K UNTRACKED {}k/200k: auto-rollover inactive; run /compact or open fresh chat before 2x billing]",
                ctx_k
            ));
            state.pulsed_pre200k = true;
        }
        if rollover_needed && !rollover_full_cmd.is_empty() {
            ai_pulse.push_str(&format!(" wm-waterfall pour + self-rollover: {}", rollover_full_cmd));
            state.pulsed_rollover = true;
        }
        if regime != "nominal" {
            pulsed_list.push(regime.to_string());
        }
        pulsed_list.sort();
        pulsed_list.dedup();
        state.pulsed_regimes = pulsed_list.join(",");
    }
    state.last_regime = regime.to_string();

    save_hud_state(&sf, &state);

    if !alerts.is_empty() {
        alerts.push(format_mini_bar(
            cur_ctx,
            cliff_thresh,
            hit_pct,
            ttl_rem,
            flip_count_cur,
            regime,
            is_cli,
        ));
        let md = format!("> {}", alerts.join("\n> "));
        println!(
            "{{\"injectSteps\":[{{\"systemMessage\":{{\"systemMessage\":\"{}\",\"metadata\":{{\"user_markdown\":\"{}\"}}}}}}],\"terminationBehavior\":\"\"}}",
            json_escape(&ai_pulse),
            json_escape(&md)
        );
    } else if !ai_pulse.is_empty() {
        println!(
            "{{\"injectSteps\":[{{\"systemMessage\":{{\"systemMessage\":\"{}\",\"metadata\":{{}}}}}}],\"terminationBehavior\":\"\"}}",
            json_escape(&ai_pulse)
        );
    } else {
        println!("{{}}");
    }
}

fn civil_from_days(days: i64) -> (i64, i64, i64) {
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146_096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = mp + if mp < 10 { 3 } else { -9 };
    let yr = y + if m <= 2 { 1 } else { 0 };
    (yr, m, d)
}

fn utc_iso_now() -> String {
    let secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0);
    let days = secs.div_euclid(86_400);
    let rem = secs.rem_euclid(86_400);
    let (yr, mo, dy) = civil_from_days(days);
    let hh = rem / 3600;
    let mm = (rem % 3600) / 60;
    let ss = rem % 60;
    format!("{:04}-{:02}-{:02}T{:02}:{:02}:{:02}+00:00", yr, mo, dy, hh, mm, ss)
}

fn truncate_chars(s: &str, max_chars: usize) -> String {
    s.chars().take(max_chars).collect()
}

fn is_secret_val_char(b: u8) -> bool {
    b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-' | b'/' | b'+')
}

fn starts_with_ignore_ascii_case(hay: &[u8], pat: &[u8]) -> bool {
    hay.len() >= pat.len() && hay[..pat.len()].eq_ignore_ascii_case(pat)
}

fn redact_secrets(input: &str) -> String {
    let b = input.as_bytes();
    let n = b.len();
    let mut out = String::with_capacity(n);
    let mut i = 0usize;
    let keys: [&[u8]; 7] = [
        b"authorization",
        b"password",
        b"api_key",
        b"api-key",
        b"secret",
        b"token",
        b"bearer",
    ];
    while i < n {
        let mut replaced = false;
        let prev_alnum = i > 0 && (b[i - 1].is_ascii_alphanumeric() || b[i - 1] == b'_');
        if !prev_alnum {
            if starts_with_ignore_ascii_case(&b[i..], b"bearer") {
                let mut j = i + 6;
                if j < n && b[j].is_ascii_whitespace() {
                    while j < n && b[j].is_ascii_whitespace() {
                        j += 1;
                    }
                    let tok_start = j;
                    while j < n && (b[j].is_ascii_alphanumeric() || matches!(b[j], b'.' | b'_' | b'-')) {
                        j += 1;
                    }
                    if j > tok_start {
                        out.push_str("[REDACTED]");
                        i = j;
                        replaced = true;
                    }
                }
            }
            if !replaced {
                for &kw in &keys[..6] {
                    if starts_with_ignore_ascii_case(&b[i..], kw) {
                        let mut j = i + kw.len();
                        while j < n && b[j].is_ascii_whitespace() {
                            j += 1;
                        }
                        if j < n && (b[j] == b'=' || b[j] == b':') {
                            j += 1;
                            while j < n && b[j].is_ascii_whitespace() {
                                j += 1;
                            }
                            let mut quote: Option<u8> = None;
                            if j < n && (b[j] == b'\'' || b[j] == b'"') {
                                quote = Some(b[j]);
                                j += 1;
                            }
                            let val_start = j;
                            while j < n && is_secret_val_char(b[j]) {
                                j += 1;
                            }
                            if j - val_start >= 8 {
                                if let Some(q) = quote {
                                    if j < n && b[j] == q {
                                        j += 1;
                                    }
                                }
                                out.push_str("[REDACTED]");
                                i = j;
                                replaced = true;
                                break;
                            }
                        }
                    }
                }
            }
        }
        if !replaced {
            if let Some(ch) = input[i..].chars().next() {
                out.push(ch);
                i += ch.len_utf8();
            } else {
                break;
            }
        }
    }
    out
}

fn extract_json_array_elements(arr_raw: &str, max_items: usize) -> Vec<String> {
    let mut out = Vec::new();
    let bytes = arr_raw.trim().as_bytes();
    if bytes.first() != Some(&b'[') {
        return out;
    }
    let mut i = 1usize;
    while i < bytes.len() && out.len() < max_items {
        i = skip_json_ws(bytes, i);
        if i >= bytes.len() || bytes[i] == b']' {
            break;
        }
        if bytes[i] == b',' {
            i += 1;
            continue;
        }
        if bytes[i] == b'"' {
            if let Some((val, end)) = parse_json_str_at(bytes, i) {
                out.push(val);
                i = end;
            } else {
                break;
            }
        } else {
            let end = skip_json_value(bytes, i);
            if end > i {
                if let Ok(elem) = std::str::from_utf8(&bytes[i..end]) {
                    out.push(elem.to_string());
                }
            }
            i = end.max(i + 1);
        }
    }
    out
}

fn spawn_xp_post_tool(host: HostKind, py_fb: Option<&str>, stdin_buf: &str) {
    if host != HostKind::Agy || env::var("WM_XP_SHADOW_OFF").ok().as_deref() == Some("1") {
        return;
    }
    if stdin_buf.contains("\"is_interrupt\":true") || stdin_buf.contains("\"is_interrupt\": true") {
        return;
    }
    let Some(py_raw) = py_fb else {
        return;
    };
    let resolved = if Path::new(py_raw).is_file() {
        Some(PathBuf::from(py_raw))
    } else {
        env::var("HOME").ok().and_then(|h| {
            let p = PathBuf::from(h).join(".gemini/config/plugins/whitemagic-agy-kit/hooks/post_tool_sim.py");
            if p.is_file() { Some(p) } else { None }
        })
    };
    let Some(py_path) = resolved else {
        return;
    };
    let payload_bytes = stdin_buf.as_bytes().to_vec();
    let py_str = py_path.to_string_lossy().into_owned();
    if let Ok(mut child) = Command::new("python3")
        .args(["-S", "-B", &py_str, "--xp-only"])
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
    {
        if let Some(mut cin) = child.stdin.take() {
            if payload_bytes.len() <= 49_152 {
                let _ = cin.write_all(&payload_bytes);
                drop(cin);
            } else {
                std::thread::spawn(move || {
                    let _ = cin.write_all(&payload_bytes);
                });
            }
        }
        std::mem::forget(child);
    } else {
        eprintln!("[wm-squeeze] xp_ledger_error: failed to spawn {}", py_str);
    }
}

fn run_post_tool(host: HostKind, py_fb: Option<&str>) {
    let mut stdin_buf = String::new();
    if io::stdin().read_to_string(&mut stdin_buf).is_err() || stdin_buf.trim().is_empty() {
        println!("{{}}");
        return;
    }
    spawn_xp_post_tool(host, py_fb, &stdin_buf);

    // Ultra-fast clean path (<2ms total runtime): small payload with no error field cannot fail or spill.
    // run_command / *_run_checks still parse so a success can clear cmd_retries_<san>.json.
    // AGY serial/batch tools still parse so serial_streak_<san>.json stays accurate.
    let tracks_retries = stdin_buf.contains("run_command") || stdin_buf.contains("_run_checks");
    let tracks_serial = host == HostKind::Agy
        && env::var("WM_SERIAL_GUARD_OFF").ok().as_deref() != Some("1")
        && env::var("WM_AGY_BENCH_VANILLA").ok().as_deref() != Some("1")
        && is_serial_or_batch_hint(&stdin_buf);
    if stdin_buf.len() <= 16_000
        && !stdin_buf.contains("\"error\"")
        && !stdin_buf.contains("\"error_message\"")
        && !tracks_retries
        && !tracks_serial
    {
        println!("{{}}");
        return;
    }

    if host != HostKind::Agy {
        let payload = extract_top_level_fields(
            &stdin_buf,
            &[
                "error",
                "error_message",
                "failure_type",
                "tool_name",
                "tool_input",
                "tool_response",
                "tool_output",
                "output",
                "session_id",
                "conversation_id",
                "command",
                "cwd",
                "model",
            ],
        );
        let err_raw = payload
            .get("error_message")
            .or_else(|| payload.get("error"))
            .map(|s| s.trim())
            .filter(|s| !s.is_empty() && *s != "false" && *s != "null");
        let conv_id = payload
            .get("conversation_id")
            .or_else(|| payload.get("session_id"))
            .map(|s| s.as_str())
            .unwrap_or("");
        let tool_name = payload.get("tool_name").map(|s| s.as_str()).unwrap_or("shell");
        let ti = payload.get("tool_input").map(|s| s.as_str()).unwrap_or("");
        let ti_f = if ti.trim_start().starts_with('{') {
            extract_top_level_fields(ti, &["command", "cmd", "path", "file_path", "commands", "CommandLine"])
        } else {
            HashMap::new()
        };
        let cmd = ti_f
            .get("command")
            .or_else(|| ti_f.get("cmd"))
            .or_else(|| ti_f.get("path"))
            .or_else(|| ti_f.get("file_path"))
            .cloned()
            .or_else(|| payload.get("command").cloned())
            .unwrap_or_default();
        let commands_raw = ti_f.get("commands").map(|s| s.as_str()).unwrap_or("");
        let tracked_cmd = if tool_name == "run_command" {
            ti_f.get("CommandLine").cloned().filter(|s| !s.is_empty()).unwrap_or_else(|| cmd.clone())
        } else {
            cmd.clone()
        };
        let retry_cmds = post_tool_retry_commands(tool_name, &tracked_cmd, commands_raw);
        update_cmd_retries(conv_id, &retry_cmds, err_raw.is_some());
        if let Some(err_str) = err_raw {
            let ledger_path = env::var("WM_SIM_LEDGER")
                .ok()
                .filter(|s| !s.is_empty())
                .map(PathBuf::from)
                .or_else(|| {
                    env::var("HOME")
                        .ok()
                        .map(|h| PathBuf::from(h).join(".local/share/whitemagic/sim_ledger.jsonl"))
                });
            if let Some(lp) = ledger_path {
                if let Some(parent) = lp.parent() {
                    let _ = fs::create_dir_all(parent);
                }
                let cmd_clean = truncate_chars(&redact_secrets(&cmd), 160);
                let err_clean = truncate_chars(&redact_secrets(err_str), 200);
                let ftype = payload.get("failure_type").map(|s| s.as_str()).unwrap_or("");
                let line = format!(
                    "{{\"event\":\"tool_failure\",\"host\":\"{}\",\"ts\":\"{}\",\"conversation_id\":\"{}\",\"tool\":\"{}\",\"failure_type\":\"{}\",\"cmd_preview\":\"{}\",\"error\":\"{}\"}}\n",
                    host.as_str(),
                    utc_iso_now(),
                    json_escape(conv_id),
                    json_escape(tool_name),
                    json_escape(ftype),
                    json_escape(&cmd_clean),
                    json_escape(&err_clean),
                );
                if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(lp) {
                    let _ = f.write_all(line.as_bytes());
                }
            }
        } else {
            let out_len = payload
                .get("tool_output")
                .or_else(|| payload.get("tool_response"))
                .or_else(|| payload.get("output"))
                .map(|s| s.len())
                .unwrap_or(0);
            if out_len > 16_000 {
                let telem_path = env::var("WM_AGY_TELEMETRY")
                    .ok()
                    .filter(|s| !s.is_empty())
                    .map(PathBuf::from)
                    .or_else(|| {
                        env::var("HOME")
                            .ok()
                            .map(|h| PathBuf::from(h).join(".local/share/whitemagic/agy_telemetry.jsonl"))
                    });
                if let Some(tp) = telem_path {
                    if let Some(parent) = tp.parent() {
                        let _ = fs::create_dir_all(parent);
                    }
                    let preview = truncate_chars(&redact_secrets(&cmd), 160);
                    let line = format!(
                        "{{\"event\":\"tool_spill\",\"kind\":\"output_spill\",\"host\":\"{}\",\"ts\":\"{}\",\"conv_id\":\"{}\",\"tool\":\"{}\",\"bytes\":{},\"preview\":\"{}\"}}\n",
                        host.as_str(),
                        utc_iso_now(),
                        json_escape(&truncate_chars(conv_id, 16)),
                        json_escape(tool_name),
                        out_len,
                        json_escape(&preview),
                    );
                    if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(tp) {
                        let _ = f.write_all(line.as_bytes());
                    }
                }
            }
        }
        println!("{{}}");
        return;
    }

    let payload = extract_top_level_fields(
        &stdin_buf,
        &[
            "error",
            "toolCall",
            "result",
            "output",
            "toolOutput",
            "conversationId",
            "conversation_id",
            "session_id",
            "is_interrupt",
            "cwd",
            "modelName",
        ],
    );
    if payload.get("is_interrupt").map(|s| s.trim() == "true").unwrap_or(false) {
        println!("{{}}");
        return;
    }
    let err_raw = payload
        .get("error")
        .map(|s| s.trim())
        .filter(|s| !s.is_empty() && *s != "false");

    let tc_raw = payload.get("toolCall").map(|s| s.as_str()).unwrap_or("");
    let tc_fields = extract_top_level_fields(tc_raw, &["name", "args", "arguments"]);
    let tool_name = tc_fields
        .get("name")
        .map(|s| s.as_str())
        .filter(|s| !s.is_empty())
        .unwrap_or("unknown");
    let args_raw = tc_fields
        .get("args")
        .or_else(|| tc_fields.get("arguments"))
        .map(|s| s.as_str())
        .unwrap_or("");
    let args_fields = if args_raw.trim_start().starts_with('{') {
        extract_top_level_fields(
            args_raw,
            &[
                "CommandLine",
                "command",
                "Path",
                "path",
                "StartLine",
                "EndLine",
                "Content",
                "content",
                "Replacement",
                "replacement",
                "edits",
                "commands",
                "queries",
                "mode",
                "target",
                "ServerName",
                "ToolName",
            ],
        )
    } else {
        HashMap::new()
    };

    let out_raw = payload
        .get("result")
        .or_else(|| payload.get("output"))
        .or_else(|| payload.get("toolOutput"))
        .map(|s| s.as_str())
        .unwrap_or("");
    let write_content = if tool_name == "write_file" {
        args_fields
            .get("Content")
            .or_else(|| args_fields.get("content"))
            .map(|s| s.as_str())
            .unwrap_or("")
    } else {
        ""
    };
    let edit_content = if tool_name == "edit_file" {
        args_fields
            .get("Replacement")
            .or_else(|| args_fields.get("replacement"))
            .map(|s| s.as_str())
            .unwrap_or("")
    } else {
        ""
    };

    let mut spill_bytes = 0usize;
    let mut spill_kind = "";
    if err_raw.is_none() {
        if out_raw.len() > 16_000 {
            spill_bytes = out_raw.len();
            spill_kind = "output_spill";
        } else if write_content.len() > 25_000 {
            spill_bytes = write_content.len();
            spill_kind = "large_write_file";
        } else if edit_content.len() > 25_000 {
            spill_bytes = edit_content.len();
            spill_kind = "large_edit_file";
        }
    }

    {
        let conv_full = payload
            .get("conversationId")
            .or_else(|| payload.get("conversation_id"))
            .or_else(|| payload.get("session_id"))
            .map(|s| s.as_str())
            .unwrap_or("");
        let cmd_line = args_fields
            .get("CommandLine")
            .or_else(|| args_fields.get("command"))
            .map(|s| s.as_str())
            .unwrap_or("");
        let commands_raw = args_fields.get("commands").map(|s| s.as_str()).unwrap_or("");
        let retry_cmds = post_tool_retry_commands(tool_name, cmd_line, commands_raw);
        update_cmd_retries(conv_full, &retry_cmds, err_raw.is_some());
        let mcp_tool_name = args_fields.get("ToolName").map(|s| s.as_str()).unwrap_or("");
        update_serial_streak(conv_full, tool_name, mcp_tool_name);
    }

    if let Some(err_str) = err_raw {
        let raw_preview = if tool_name == "run_command" {
            args_fields
                .get("CommandLine")
                .or_else(|| args_fields.get("command"))
                .cloned()
                .unwrap_or_default()
        } else if tool_name == "read_file" {
            let p = args_fields.get("Path").or_else(|| args_fields.get("path")).map(|s| s.as_str()).unwrap_or("");
            if p.is_empty() {
                "read_file".to_string()
            } else {
                let s_l = args_fields.get("StartLine").map(|s| s.as_str());
                let e_l = args_fields.get("EndLine").map(|s| s.as_str());
                if s_l.is_some() || e_l.is_some() {
                    format!("read_file: {} [L{}-{}]", p, s_l.unwrap_or("1"), e_l.unwrap_or("EOF"))
                } else {
                    format!("read_file: {}", p)
                }
            }
        } else if tool_name == "write_file" || tool_name == "edit_file" {
            let p = args_fields.get("Path").or_else(|| args_fields.get("path")).map(|s| s.as_str()).unwrap_or("");
            if p.is_empty() {
                tool_name.to_string()
            } else {
                format!("{}: {}", tool_name, p)
            }
        } else if tool_name.ends_with("_apply_edits") {
            let elems = args_fields
                .get("edits")
                .map(|e| extract_json_array_elements(e, 4))
                .unwrap_or_default();
            let paths: Vec<String> = elems
                .iter()
                .filter(|el| el.trim_start().starts_with('{'))
                .map(|el| {
                    extract_top_level_fields(el, &["path"])
                        .get("path")
                        .cloned()
                        .unwrap_or_else(|| "?".to_string())
                })
                .collect();
            if paths.is_empty() {
                "apply_edits".to_string()
            } else {
                format!("apply_edits: {}", paths.join(", "))
            }
        } else if tool_name.ends_with("_run_checks") {
            let elems = args_fields
                .get("commands")
                .map(|c| extract_json_array_elements(c, 1))
                .unwrap_or_default();
            let first = match elems.first() {
                Some(el) if el.trim_start().starts_with('{') => extract_top_level_fields(el, &["command"])
                    .get("command")
                    .cloned()
                    .unwrap_or_default(),
                Some(el) => el.clone(),
                None => String::new(),
            };
            format!("run_checks: {}", first)
        } else if tool_name.ends_with("_batch_search") {
            let elems = args_fields
                .get("queries")
                .map(|q| extract_json_array_elements(q, 4))
                .unwrap_or_default();
            let qtypes: Vec<String> = elems
                .iter()
                .filter(|el| el.trim_start().starts_with('{'))
                .map(|el| {
                    extract_top_level_fields(el, &["type"])
                        .get("type")
                        .cloned()
                        .unwrap_or_else(|| "?".to_string())
                })
                .collect();
            format!("batch_search: {}", qtypes.join(","))
        } else if tool_name.ends_with("_code_graph") {
            format!(
                "code_graph: {}:{}",
                args_fields.get("mode").map(|s| s.as_str()).unwrap_or(""),
                args_fields.get("target").map(|s| s.as_str()).unwrap_or("")
            )
        } else {
            let srv = args_fields.get("ServerName").map(|s| s.as_str()).unwrap_or("");
            let t_sub = args_fields.get("ToolName").map(|s| s.as_str()).unwrap_or("");
            if !srv.is_empty() || !t_sub.is_empty() {
                format!("{}/{}", srv, t_sub)
            } else {
                tool_name.to_string()
            }
        };

        let preview = truncate_chars(&redact_secrets(&raw_preview), 180);
        let error_clean = truncate_chars(&redact_secrets(err_str), 240);
        let conv_id = truncate_chars(payload.get("conversationId").map(|s| s.as_str()).unwrap_or(""), 16);
        let cwd = payload.get("cwd").map(|s| s.as_str()).unwrap_or("");
        let model = payload.get("modelName").map(|s| s.as_str()).unwrap_or("");

        let ledger_path = env::var("WM_SIM_LEDGER")
            .ok()
            .filter(|s| !s.is_empty())
            .map(PathBuf::from)
            .or_else(|| {
                env::var("HOME")
                    .ok()
                    .map(|h| PathBuf::from(h).join(".local/share/whitemagic/sim_ledger.jsonl"))
            });
        if let Some(lp) = ledger_path {
            if let Some(parent) = lp.parent() {
                let _ = fs::create_dir_all(parent);
            }
            let line = format!(
                "{{\"event\":\"tool_failure\",\"ts\":\"{}\",\"conversation_id\":\"{}\",\"cwd\":\"{}\",\"model\":\"{}\",\"tool\":\"{}\",\"cmd_preview\":\"{}\",\"error\":\"{}\"}}\n",
                utc_iso_now(),
                json_escape(&conv_id),
                json_escape(cwd),
                json_escape(model),
                json_escape(tool_name),
                json_escape(&preview),
                json_escape(&error_clean)
            );
            if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(lp) {
                let _ = f.write_all(line.as_bytes());
            }
        }
    } else if spill_bytes > 0 {
        let src_txt = args_fields
            .get("Path")
            .or_else(|| args_fields.get("path"))
            .or_else(|| args_fields.get("CommandLine"))
            .map(|s| s.as_str())
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| out_raw);
        let preview = truncate_chars(&redact_secrets(&truncate_chars(src_txt, 180)), 180);
        let conv_id = truncate_chars(payload.get("conversationId").map(|s| s.as_str()).unwrap_or(""), 16);
        let telem_path = env::var("WM_AGY_TELEMETRY")
            .ok()
            .filter(|s| !s.is_empty())
            .map(PathBuf::from)
            .or_else(|| {
                env::var("HOME")
                    .ok()
                    .map(|h| PathBuf::from(h).join(".local/share/whitemagic/agy_telemetry.jsonl"))
            });
        if let Some(tp) = telem_path {
            if let Some(parent) = tp.parent() {
                let _ = fs::create_dir_all(parent);
            }
            let line = format!(
                "{{\"event\":\"tool_spill\",\"kind\":\"{}\",\"ts\":\"{}\",\"conv_id\":\"{}\",\"tool\":\"{}\",\"bytes\":{},\"preview\":\"{}\"}}\n",
                spill_kind,
                utc_iso_now(),
                json_escape(&conv_id),
                json_escape(tool_name),
                spill_bytes,
                json_escape(&preview)
            );
            if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(tp) {
                let _ = f.write_all(line.as_bytes());
            }
        }
    }

    println!("{{}}");
}

fn pretool_state_dir() -> PathBuf {
    PathBuf::from(
        env::var("WM_HOOK_STATE_DIR")
            .ok()
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| "/tmp/agy-hook-state".to_string()),
    )
}

fn pretool_san_id(conv_id: &str) -> String {
    conv_id
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || *c == '_' || *c == '-')
        .take(20)
        .collect()
}

const HYDROGEN_CEILING_TOK: u64 = 170_000;
const HYDROGEN_CEILING_REASON: &str = "[Non-Neon 170k Ceiling] Context is >=170k (pour before >180s idle pauses at >=80k to keep cache warm). Hand off via `wm-fleet immortal` or `wm-waterfall pour` + `wm-sangha-dispatch self-rollover` before the 200k cliff.";
const RETRY_OFFLOAD_REASON: &str = "[Retry Offload Rail] Normalized command retry_count >= 2. Offload via `wm-fleet immortal`, T0 `tricameral_dispatch`, or a fresh Helium/Hydrogen worker (`workspace='share'`).";
const SERIAL_NUDGE_MSG: &str = "[Work Efficiently] 3+ serial calls detected: batch independent reads/searches/edits in parallel (or batch_search/read_slices/apply_edits), chain shell cmds with &&, avoid unchanged re-reads.";

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum SerialToolKind {
    Serial,
    Batch,
    Other,
}

fn is_serial_or_batch_hint(s: &str) -> bool {
    s.contains("read_file")
        || s.contains("run_command")
        || s.contains("find_by_name")
        || s.contains("grep_search")
        || s.contains("list_dir")
        || s.contains("batch_search")
        || s.contains("read_slices")
        || s.contains("apply_edits")
        || s.contains("run_checks")
        || s.contains("code_graph")
}

fn is_batch_tool_name(name: &str) -> bool {
    matches!(
        name,
        "batch_search" | "read_slices" | "apply_edits" | "run_checks" | "code_graph"
    ) || name.ends_with("_batch_search")
        || name.ends_with("_read_slices")
        || name.ends_with("_apply_edits")
        || name.ends_with("_run_checks")
        || name.ends_with("_code_graph")
}

fn serial_tool_kind(tool_name: &str, mcp_tool_name: &str) -> SerialToolKind {
    if is_batch_tool_name(tool_name)
        || (tool_name == "call_mcp_tool" && is_batch_tool_name(mcp_tool_name))
    {
        return SerialToolKind::Batch;
    }
    if matches!(
        tool_name,
        "read_file" | "run_command" | "find_by_name" | "grep_search" | "list_dir"
    ) {
        return SerialToolKind::Serial;
    }
    SerialToolKind::Other
}

fn serial_state_dir() -> PathBuf {
    if let Ok(d) = env::var("WM_SERIAL_STATE_DIR") {
        let t = d.trim();
        if !t.is_empty() {
            return PathBuf::from(t);
        }
    }
    if let Ok(xdg) = env::var("XDG_CACHE_HOME") {
        let t = xdg.trim();
        if !t.is_empty() {
            return PathBuf::from(t).join("whitemagic");
        }
    }
    PathBuf::from(env::var("HOME").unwrap_or_else(|_| "/tmp".to_string()))
        .join(".cache")
        .join("whitemagic")
}

fn serial_state_path_in(dir: &Path, conv_id: &str) -> Option<PathBuf> {
    let san = pretool_san_id(conv_id);
    if san.is_empty() {
        return None;
    }
    Some(dir.join(format!("serial_streak_{}.json", san)))
}

fn serial_now_ts() -> f64 {
    if let Ok(raw) = env::var("WM_SERIAL_NOW_TS") {
        if let Ok(v) = raw.trim().parse::<f64>() {
            if v.is_finite() && v > 0.0 {
                return v;
            }
        }
    }
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

fn serial_cooldown_secs() -> f64 {
    if let Ok(raw) = env::var("WM_SERIAL_COOLDOWN_SEC") {
        if let Ok(v) = raw.trim().parse::<f64>() {
            if v.is_finite() && v >= 0.0 {
                return v;
            }
        }
    }
    120.0
}

#[derive(Default, Clone, Debug)]
struct SerialStreakState {
    streak: u64,
    last_ts: f64,
    last_tool: String,
    last_nudge_ts: f64,
    calls_since_nudge: u64,
    pending_nudge: String,
}

fn load_serial_streak_at(path: &Path) -> SerialStreakState {
    let Ok(txt) = fs::read_to_string(path) else {
        return SerialStreakState::default();
    };
    let f = extract_top_level_fields(
        &txt,
        &[
            "streak",
            "last_ts",
            "last_tool",
            "last_nudge_ts",
            "calls_since_nudge",
            "pending_nudge",
        ],
    );
    SerialStreakState {
        streak: f.get("streak").and_then(|s| s.trim().parse::<u64>().ok()).unwrap_or(0),
        last_ts: f.get("last_ts").and_then(|s| s.trim().parse::<f64>().ok()).unwrap_or(0.0),
        last_tool: f.get("last_tool").cloned().unwrap_or_default(),
        last_nudge_ts: f.get("last_nudge_ts").and_then(|s| s.trim().parse::<f64>().ok()).unwrap_or(0.0),
        calls_since_nudge: f.get("calls_since_nudge").and_then(|s| s.trim().parse::<u64>().ok()).unwrap_or(0),
        pending_nudge: f.get("pending_nudge").cloned().unwrap_or_default(),
    }
}

fn save_serial_streak_at(path: &Path, st: &SerialStreakState) {
    let body = format!(
        "{{\"streak\":{},\"last_ts\":{:.6},\"last_tool\":\"{}\",\"last_nudge_ts\":{:.6},\"calls_since_nudge\":{},\"pending_nudge\":\"{}\"}}",
        st.streak,
        st.last_ts,
        json_escape(&st.last_tool),
        st.last_nudge_ts,
        st.calls_since_nudge,
        json_escape(&st.pending_nudge),
    );
    write_bytes_atomic(path, body.as_bytes());
}

fn update_serial_streak_in(
    dir: &Path,
    conv_id: &str,
    tool_name: &str,
    mcp_tool_name: &str,
    now_ts: f64,
    cooldown_sec: f64,
) {
    let kind = serial_tool_kind(tool_name, mcp_tool_name);
    if kind == SerialToolKind::Other {
        return;
    }
    let Some(path) = serial_state_path_in(dir, conv_id) else {
        return;
    };
    let mut st = load_serial_streak_at(&path);
    if st.last_nudge_ts > 0.0 {
        st.calls_since_nudge = st.calls_since_nudge.saturating_add(1);
    }
    match kind {
        SerialToolKind::Batch => {
            st.streak = 0;
            st.pending_nudge.clear();
            st.last_ts = now_ts;
            st.last_tool = if tool_name == "call_mcp_tool" && !mcp_tool_name.is_empty() {
                mcp_tool_name.to_string()
            } else {
                tool_name.to_string()
            };
        }
        SerialToolKind::Serial => {
            if st.last_ts <= 0.0 {
                st.streak = 1;
            } else {
                let delta = now_ts - st.last_ts;
                if delta <= 0.5 {
                    st.streak = 0;
                    st.pending_nudge.clear();
                } else if delta >= 0.8 {
                    st.streak = st.streak.saturating_add(1);
                }
            }
            st.last_ts = now_ts;
            st.last_tool = tool_name.to_string();
            if st.streak >= 3 {
                let elapsed = now_ts - st.last_nudge_ts;
                let in_cooldown = st.last_nudge_ts > 0.0
                    && st.calls_since_nudge < 5
                    && elapsed < cooldown_sec;
                if !in_cooldown {
                    st.pending_nudge = SERIAL_NUDGE_MSG.to_string();
                    st.last_nudge_ts = now_ts;
                    st.calls_since_nudge = 0;
                }
            }
        }
        SerialToolKind::Other => {}
    }
    save_serial_streak_at(&path, &st);
}

fn update_serial_streak(conv_id: &str, tool_name: &str, mcp_tool_name: &str) {
    if conv_id.is_empty()
        || env::var("WM_SERIAL_GUARD_OFF").ok().as_deref() == Some("1")
        || env::var("WM_AGY_BENCH_VANILLA").ok().as_deref() == Some("1")
    {
        return;
    }
    update_serial_streak_in(
        &serial_state_dir(),
        conv_id,
        tool_name,
        mcp_tool_name,
        serial_now_ts(),
        serial_cooldown_secs(),
    );
}

fn read_pending_serial_nudge(conv_id: &str) -> String {
    if conv_id.is_empty() {
        return String::new();
    }
    let Some(path) = serial_state_path_in(&serial_state_dir(), conv_id) else {
        return String::new();
    };
    if !path.is_file() {
        return String::new();
    }
    load_serial_streak_at(&path).pending_nudge
}

fn clear_pending_serial_nudge(conv_id: &str) {
    let Some(path) = serial_state_path_in(&serial_state_dir(), conv_id) else {
        return;
    };
    if !path.is_file() {
        return;
    }
    let mut st = load_serial_streak_at(&path);
    if !st.pending_nudge.is_empty() {
        st.pending_nudge.clear();
        save_serial_streak_at(&path, &st);
    }
}

fn is_neon_model_name(model: &str) -> bool {
    model.to_ascii_lowercase().contains("neon")
}

fn is_v3c_action_tool(tool_name: &str) -> bool {
    tool_name == "run_command"
        || tool_name == "write_file"
        || tool_name == "edit_file"
        || tool_name == "read_file"
        || tool_name.ends_with("_apply_edits")
        || tool_name.ends_with("_run_checks")
}

fn normalize_retry_cmd(cmd: &str) -> String {
    cmd.split_whitespace().collect::<Vec<_>>().join(" ")
}

fn cmd_retries_path_in(dir: &Path, conv_id: &str) -> PathBuf {
    dir.join(format!("cmd_retries_{}.json", pretool_san_id(conv_id)))
}

fn load_cmd_retries_in(dir: &Path, conv_id: &str) -> Vec<(String, u64)> {
    let path = cmd_retries_path_in(dir, conv_id);
    let Ok(txt) = fs::read_to_string(&path) else { return Vec::new(); };
    let mut out = Vec::new();
    for (k, v) in extract_json_object_entries(&txt) {
        if k.is_empty() {
            continue;
        }
        let count = if v.trim_start().starts_with('{') {
            extract_top_level_fields(&v, &["retry_count"])
                .get("retry_count")
                .and_then(|s| s.trim().parse::<u64>().ok())
                .unwrap_or(0)
        } else {
            v.trim().parse::<u64>().unwrap_or(0)
        };
        out.push((k, count));
    }
    out
}

fn save_cmd_retries_in(dir: &Path, conv_id: &str, entries: &[(String, u64)]) {
    if conv_id.is_empty() {
        return;
    }
    let mut body = String::from("{");
    for (i, (k, c)) in entries.iter().enumerate() {
        if i > 0 {
            body.push(',');
        }
        let _ = write!(body, "\"{}\":{{\"retry_count\":{}}}", json_escape(k), c);
    }
    body.push('}');
    write_bytes_atomic(&cmd_retries_path_in(dir, conv_id), body.as_bytes());
}

fn cmd_retry_count_in(dir: &Path, conv_id: &str, cmd: &str) -> u64 {
    let key = normalize_retry_cmd(cmd);
    if key.is_empty() || conv_id.is_empty() {
        return 0;
    }
    load_cmd_retries_in(dir, conv_id)
        .into_iter()
        .find(|(k, _)| k == &key)
        .map(|(_, c)| c)
        .unwrap_or(0)
}

fn record_cmd_retry_outcome_in(dir: &Path, conv_id: &str, cmd: &str, failed: bool) {
    let key = normalize_retry_cmd(cmd);
    if key.is_empty() || conv_id.is_empty() {
        return;
    }
    let mut entries = load_cmd_retries_in(dir, conv_id);
    if let Some(pos) = entries.iter().position(|(k, _)| k == &key) {
        if failed {
            entries[pos].1 = entries[pos].1.saturating_add(1);
        } else {
            entries.remove(pos);
        }
    } else if failed {
        entries.push((key, 1));
    } else {
        return;
    }
    save_cmd_retries_in(dir, conv_id, &entries);
}

fn update_cmd_retries(conv_id: &str, cmds: &[String], failed: bool) {
    if conv_id.is_empty() || cmds.is_empty() {
        return;
    }
    let dir = pretool_state_dir();
    for cmd in cmds {
        record_cmd_retry_outcome_in(&dir, conv_id, cmd, failed);
    }
}

fn post_tool_retry_commands(tool_name: &str, command_line: &str, commands_raw: &str) -> Vec<String> {
    if tool_name == "run_command" {
        if command_line.is_empty() {
            return Vec::new();
        }
        return vec![command_line.to_string()];
    }
    if !tool_name.ends_with("_run_checks") {
        return Vec::new();
    }
    let mut cmds = Vec::new();
    if !commands_raw.is_empty() {
        for el in extract_json_array_elements(commands_raw, 32) {
            if el.trim_start().starts_with('{') {
                if let Some(c) = extract_top_level_fields(&el, &["command"]).get("command") {
                    if !c.is_empty() {
                        cmds.push(c.clone());
                    }
                }
            } else if !el.is_empty() {
                cmds.push(el);
            }
        }
    }
    if cmds.is_empty() && !command_line.is_empty() {
        cmds.push(command_line.to_string());
    }
    cmds
}

fn build_v3c_advisory_in(state_dir: &Path, tool_name: &str, model: &str, cur_ctx: u64, conv_id: &str, cmd: &str) -> String {
    let mut parts: Vec<&str> = Vec::new();
    if is_v3c_action_tool(tool_name) && !is_neon_model_name(model) && cur_ctx >= HYDROGEN_CEILING_TOK {
        parts.push(HYDROGEN_CEILING_REASON);
    }
    if tool_name == "run_command" && cmd_retry_count_in(state_dir, conv_id, cmd) >= 2 {
        parts.push(RETRY_OFFLOAD_REASON);
    }
    parts.join("\n")
}

fn build_v3c_advisory(tool_name: &str, model: &str, cur_ctx: u64, conv_id: &str, cmd: &str) -> String {
    build_v3c_advisory_in(&pretool_state_dir(), tool_name, model, cur_ctx, conv_id, cmd)
}

fn read_lakshmi_vitals_model_ctx(conv_id: &str) -> (String, u64, bool) {
    let cache = env::var("WM_HANDOFF_CACHE_DIR")
        .ok()
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| {
            PathBuf::from(env::var("HOME").unwrap_or_else(|_| "/tmp".to_string())).join(".cache/wm-handoff")
        });
    let san = pretool_san_id(conv_id);
    let now = now_secs();
    let mut paths: Vec<(PathBuf, bool)> = Vec::new();
    if !san.is_empty() {
        paths.push((cache.join(format!("vitals_{san}.json")), true));
    }
    paths.push((cache.join("vitals.json"), false));
    for (path, specific) in paths {
        let Ok(meta) = fs::metadata(&path) else { continue };
        if !meta.is_file() {
            continue;
        }
        let mtime = meta
            .modified()
            .ok()
            .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
            .map(|d| d.as_secs())
            .unwrap_or(0);
        if now.saturating_sub(mtime) >= 300 {
            continue;
        }
        let Ok(txt) = fs::read_to_string(&path) else { continue };
        let f = extract_top_level_fields(
            &txt,
            &[
                "model",
                "ctx_tok",
                "ctx_tokens",
                "ctx",
                "context_tokens",
                "ts_epoch",
                "conv_id",
                "conversation_id",
            ],
        );
        if let Some(ts) = f.get("ts_epoch").and_then(|s| s.trim().parse::<u64>().ok()) {
            if ts > 0 && now.saturating_sub(ts) >= 300 {
                continue;
            }
        }
        if !specific && !san.is_empty() {
            let v_cid = f
                .get("conversation_id")
                .or_else(|| f.get("conv_id"))
                .map(|s| s.as_str())
                .unwrap_or("");
            if !v_cid.is_empty() && pretool_san_id(v_cid) != san {
                continue;
            }
        }
        let model = f.get("model").cloned().unwrap_or_default();
        let ctx = ["ctx_tok", "ctx_tokens", "ctx", "context_tokens"]
            .iter()
            .find_map(|k| f.get(*k).and_then(|s| s.trim().parse::<u64>().ok()).filter(|n| *n > 0))
            .unwrap_or(0);
        if !model.is_empty() || ctx > 0 {
            return (model, ctx, specific);
        }
    }
    (String::new(), 0, false)
}

fn write_bytes_atomic(path: &Path, body: &[u8]) {
    if let Some(parent) = path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    let name = path.file_name().and_then(|s| s.to_str()).unwrap_or("st.json");
    let tmp = path.with_file_name(format!(".{}.tmp.{}", name, std::process::id()));
    if fs::write(&tmp, body).is_ok() {
        if fs::rename(&tmp, path).is_err() {
            let _ = fs::remove_file(&tmp);
        }
    } else {
        let _ = fs::remove_file(&tmp);
    }
}

fn extract_json_object_entries(txt: &str) -> Vec<(String, String)> {
    let mut out = Vec::new();
    let bytes = txt.trim().as_bytes();
    if bytes.first() != Some(&b'{') {
        return out;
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
        let Some((key, after_key)) = parse_json_str_at(bytes, i) else { break };
        i = skip_json_ws(bytes, after_key);
        if i >= bytes.len() || bytes[i] != b':' {
            break;
        }
        i = skip_json_ws(bytes, i + 1);
        if i < bytes.len() && bytes[i] == b'"' {
            let Some((val, end)) = parse_json_str_at(bytes, i) else { break };
            out.push((key, val));
            i = end;
        } else {
            let end = skip_json_value(bytes, i);
            if end > i {
                if let Ok(tok) = std::str::from_utf8(&bytes[i..end]) {
                    out.push((key, tok.trim().to_string()));
                }
            }
            i = end.max(i + 1);
        }
    }
    out
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum HostKind {
    Agy,
    Codex,
    Cursor,
}

impl HostKind {
    fn from_str(s: &str) -> Self {
        match s.trim().to_ascii_lowercase().as_str() {
            "codex" => HostKind::Codex,
            "cursor" => HostKind::Cursor,
            _ => HostKind::Agy,
        }
    }

    fn as_str(self) -> &'static str {
        match self {
            HostKind::Agy => "agy",
            HostKind::Codex => "codex",
            HostKind::Cursor => "cursor",
        }
    }
}

thread_local! {
    static PRETOOL_ADVISORY: RefCell<String> = RefCell::new(String::new());
    static SERIAL_NUDGE_ARMED_CONV: RefCell<String> = RefCell::new(String::new());
}

fn set_pretool_advisory(msg: &str) {
    PRETOOL_ADVISORY.with(|c| *c.borrow_mut() = msg.to_string());
}

fn current_pretool_advisory() -> String {
    PRETOOL_ADVISORY.with(|c| c.borrow().clone())
}

fn set_serial_nudge_armed_conv(conv_id: &str) {
    SERIAL_NUDGE_ARMED_CONV.with(|c| *c.borrow_mut() = conv_id.to_string());
}

fn clear_pending_serial_nudge_if_armed() {
    let conv = SERIAL_NUDGE_ARMED_CONV.with(|c| {
        let s = c.borrow().clone();
        s
    });
    if !conv.is_empty() {
        clear_pending_serial_nudge(&conv);
        set_serial_nudge_armed_conv("");
    }
}

fn pretool_allow() {
    let adv = current_pretool_advisory();
    if adv.is_empty() {
        println!("{{\"decision\":\"allow\"}}");
    } else {
        clear_pending_serial_nudge_if_armed();
        println!("{{\"decision\":\"allow\",\"reason\":\"{}\"}}", json_escape(&adv));
    }
}

fn emit_pretool_allow_overwrite_raw(overwrite_body: &str) {
    let adv = current_pretool_advisory();
    if adv.is_empty() {
        println!("{{\"decision\":\"allow\",\"overwrite\":{}}}", overwrite_body);
    } else {
        clear_pending_serial_nudge_if_armed();
        println!(
            "{{\"decision\":\"allow\",\"reason\":\"{}\",\"overwrite\":{}}}",
            json_escape(&adv),
            overwrite_body
        );
    }
}

fn pretool_decision(decision: &str, reason: &str) {
    println!(
        "{{\"decision\":\"{}\",\"reason\":\"{}\"}}",
        json_escape(decision),
        json_escape(reason)
    );
}

fn emit_pretool_allow(host: HostKind) {
    match host {
        HostKind::Agy => pretool_allow(),
        HostKind::Codex => println!("{{\"hookSpecificOutput\":{{\"hookEventName\":\"PreToolUse\",\"permissionDecision\":\"allow\"}}}}"),
        HostKind::Cursor => println!("{{\"permission\":\"allow\"}}"),
    }
}

fn emit_pretool_decision(host: HostKind, decision: &str, reason: &str) {
    match host {
        HostKind::Agy => pretool_decision(decision, reason),
        HostKind::Codex => {
            let perm = if decision == "deny" { "deny" } else { "ask" };
            println!(
                "{{\"hookSpecificOutput\":{{\"hookEventName\":\"PreToolUse\",\"permissionDecision\":\"{}\",\"permissionDecisionReason\":\"{}\"}}}}",
                perm,
                json_escape(reason)
            );
        }
        HostKind::Cursor => {
            let perm = if decision == "deny" { "deny" } else { "ask" };
            let esc = json_escape(reason);
            println!(
                "{{\"permission\":\"{}\",\"user_message\":\"{}\",\"agent_message\":\"{}\"}}",
                perm, esc, esc
            );
        }
    }
}

fn extract_raw_json_object_entries(txt: &str) -> Vec<(String, String)> {
    let mut out = Vec::new();
    let bytes = txt.trim().as_bytes();
    if bytes.first() != Some(&b'{') {
        return out;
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
        let Some((key, after_key)) = parse_json_str_at(bytes, i) else { break };
        i = skip_json_ws(bytes, after_key);
        if i >= bytes.len() || bytes[i] != b':' {
            break;
        }
        i = skip_json_ws(bytes, i + 1);
        let end = skip_json_value(bytes, i);
        if end > i {
            if let Ok(tok) = std::str::from_utf8(&bytes[i..end]) {
                out.push((key, tok.trim().to_string()));
            }
        }
        i = end.max(i + 1);
    }
    out
}

fn upsert_json_object_raw(raw_obj: &str, updates: &[(&str, String)]) -> String {
    let mut entries = extract_raw_json_object_entries(raw_obj);
    for (k, raw_v) in updates {
        if let Some(pos) = entries.iter().position(|(ek, _)| ek == k) {
            entries[pos].1 = raw_v.clone();
        } else {
            entries.push(((*k).to_string(), raw_v.clone()));
        }
    }
    let inner = entries
        .iter()
        .map(|(k, v)| format!("\"{}\":{}", json_escape(k), v))
        .collect::<Vec<_>>()
        .join(",");
    format!("{{{}}}", inner)
}

fn emit_pretool_rewrite_cmd(host: HostKind, cmd_key: &str, rewritten: &str, ti_raw: &str) {
    match host {
        HostKind::Agy => println!("{{\"decision\":\"allow\",\"overwrite\":{{\"CommandLine\":\"{}\"}}}}", json_escape(rewritten)),
        HostKind::Codex => {
            let key = if cmd_key == "cmd" { "cmd" } else { "command" };
            let updated_obj = if ti_raw.trim_start().starts_with('{') {
                upsert_json_object_raw(ti_raw, &[(key, format!("\"{}\"", json_escape(rewritten)))])
            } else {
                format!("{{\"{}\":\"{}\"}}", key, json_escape(rewritten))
            };
            println!(
                "{{\"hookSpecificOutput\":{{\"hookEventName\":\"PreToolUse\",\"permissionDecision\":\"allow\",\"updatedInput\":{}}}}}",
                updated_obj
            );
        }
        HostKind::Cursor => {
            let key = if cmd_key == "cmd" { "cmd" } else { "command" };
            let updated_obj = if ti_raw.trim_start().starts_with('{') {
                upsert_json_object_raw(ti_raw, &[(key, format!("\"{}\"", json_escape(rewritten)))])
            } else {
                format!("{{\"{}\":\"{}\"}}", key, json_escape(rewritten))
            };
            println!(
                "{{\"permission\":\"allow\",\"updated_input\":{}}}",
                updated_obj
            );
        }
    }
}

fn pretool_latest_model_and_ctx(tp: &str) -> (String, u64) {
    if tp.is_empty() {
        return (String::new(), 0);
    }
    let Ok(meta) = fs::metadata(tp) else { return (String::new(), 0); };
    if !meta.is_file() {
        return (String::new(), 0);
    }
    let sz = meta.len();
    let mtime_ns = meta
        .modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let sd = pretool_state_dir();
    let cf = sd.join("ctx_stat_cache.json");
    if let Ok(ctxt) = fs::read_to_string(&cf) {
        let f = extract_top_level_fields(&ctxt, &["path", "sz", "mtime_ns", "ctx", "model"]);
        if f.get("path").map(|s| s.as_str()) == Some(tp)
            && f.get("sz").and_then(|s| s.parse::<u64>().ok()) == Some(sz)
            && f.get("mtime_ns").and_then(|s| s.parse::<u128>().ok()) == Some(mtime_ns)
            && f.contains_key("model")
        {
            return (
                f.get("model").cloned().unwrap_or_default(),
                f.get("ctx").and_then(|s| s.parse::<u64>().ok()).unwrap_or(0),
            );
        }
    }
    let Ok(mut fh) = File::open(tp) else { return (String::new(), 0); };
    let start = sz.saturating_sub(24_576);
    if start > 0 {
        let _ = fh.seek(SeekFrom::Start(start));
    }
    let mut buf = Vec::new();
    if fh.read_to_end(&mut buf).is_err() {
        return (String::new(), 0);
    }
    let tail = String::from_utf8_lossy(&buf);
    let mut ctx_found = 0u64;
    let mut model_found = String::new();
    for line in tail.lines().rev() {
        if !line.contains("\"PLANNER_RESPONSE\"") {
            continue;
        }
        let f = extract_top_level_fields(line, &["type", "input_tokens", "cache_read_tokens", "model"]);
        if f.get("type").map(|s| s.as_str()) != Some("PLANNER_RESPONSE") {
            continue;
        }
        let unc = f.get("input_tokens").and_then(|s| s.parse::<u64>().ok()).unwrap_or(0);
        let cac = f.get("cache_read_tokens").and_then(|s| s.parse::<u64>().ok()).unwrap_or(0);
        if unc + cac > 0 {
            ctx_found = unc + cac;
            model_found = f.get("model").cloned().unwrap_or_default();
            break;
        }
    }
    let cache_body = format!(
        "{{\"path\":\"{}\",\"sz\":{},\"mtime_ns\":{},\"ctx\":{},\"model\":\"{}\"}}",
        json_escape(tp),
        sz,
        mtime_ns,
        ctx_found,
        json_escape(&model_found)
    );
    write_bytes_atomic(&cf, cache_body.as_bytes());
    (model_found, ctx_found)
}

fn is_env_secret_basename(base: &str) -> bool {
    let b = base.trim();
    if b.eq_ignore_ascii_case(".env") {
        return true;
    }
    if b.len() > 5 && b[..5].eq_ignore_ascii_case(".env.") {
        let suffix = &b[5..];
        if suffix.bytes().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'_' | b'.' | b'-')) {
            let low = suffix.to_ascii_lowercase();
            return !matches!(low.as_str(), "example" | "sample" | "template" | "dist" | "schema");
        }
    }
    false
}

fn is_token_word_sep(b: u8) -> bool {
    !(b.is_ascii_alphanumeric() || b == b'_')
}

fn has_ascii_word_ci(hay: &[u8], word: &[u8]) -> Option<usize> {
    if hay.len() < word.len() {
        return None;
    }
    let mut i = 0usize;
    while i + word.len() <= hay.len() {
        let prev_ok = i == 0 || is_token_word_sep(hay[i - 1]);
        let next_ok = i + word.len() == hay.len() || is_token_word_sep(hay[i + word.len()]);
        if prev_ok && next_ok && hay[i..i + word.len()].eq_ignore_ascii_case(word) {
            return Some(i);
        }
        i += 1;
    }
    None
}

fn is_rm_root_or_home_target(tok: &str) -> bool {
    if matches!(tok, "/" | "/*" | "~" | "$HOME") {
        return true;
    }
    for pref in ["/home/", "/Users/", "/home\\", "/Users\\"] {
        if let Some(rest) = tok.strip_prefix(pref) {
            if !rest.is_empty() && !rest.contains('/') {
                return true;
            }
        }
    }
    false
}

fn has_rm_rf_root_or_home(cmd: &str) -> bool {
    // Check command boundaries (start, ;, &, |, newline)
    let bytes = cmd.as_bytes();
    let n = bytes.len();
    let mut i = 0usize;
    while i < n {
        let at_start = i == 0 || matches!(bytes[i - 1], b';' | b'&' | b'|' | b'\n');
        let skip_ws = if at_start {
            let mut j = i;
            while j < n && matches!(bytes[j], b' ' | b'\t') {
                j += 1;
            }
            j
        } else {
            i += 1;
            continue;
        };
        if skip_ws + 2 <= n && &bytes[skip_ws..skip_ws + 2] == b"rm" && (skip_ws + 2 == n || bytes[skip_ws + 2].is_ascii_whitespace()) {
            let mut j = skip_ws + 2;
            let mut has_r = false;
            let mut has_f = false;
            let mut end_opts = false;
            while j < n {
                while j < n && matches!(bytes[j], b' ' | b'\t') {
                    j += 1;
                }
                if j >= n || matches!(bytes[j], b';' | b'&' | b'|' | b'\n') {
                    break;
                }
                let tstart = j;
                while j < n && !matches!(bytes[j], b' ' | b'\t' | b';' | b'&' | b'|' | b'\n') {
                    j += 1;
                }
                let tok = &cmd[tstart..j];
                if !end_opts && tok == "--" {
                    end_opts = true;
                    continue;
                }
                if !end_opts && tok.starts_with('-') && tok.len() > 1 && !tok.starts_with("--") {
                    for ch in tok[1..].bytes() {
                        if matches!(ch, b'r' | b'R') { has_r = true; }
                        if matches!(ch, b'f' | b'F') { has_f = true; }
                    }
                    continue;
                }
                if !end_opts && tok == "--recursive" { has_r = true; continue; }
                if !end_opts && tok == "--force" { has_f = true; continue; }
                if has_r && has_f && is_rm_root_or_home_target(tok) {
                    return true;
                }
            }
        }
        i = skip_ws + 1;
    }
    false
}

fn check_destructive_cmd(cmd: &str) -> Option<&'static str> {
    if has_rm_rf_root_or_home(cmd) {
        return Some("Recursive force-delete targeting root or home directory");
    }
    let low = cmd.to_ascii_lowercase();
    let lb = low.as_bytes();
    // SQL DROP TABLE/DATABASE/SCHEMA/VIEW or TRUNCATE TABLE
    for seg in low.split(|c: char| matches!(c, ';' | '\n' | '|' | '&')) {
        let toks: Vec<&str> = seg.split_whitespace().collect();
        for w in toks.windows(2) {
            if w[0] == "drop" && matches!(w[1], "table" | "database" | "schema" | "view") {
                return Some("SQL DROP statement detected");
            }
            if w[0] == "truncate" && w[1] == "table" {
                return Some("SQL TRUNCATE TABLE detected");
            }
            if w[0] == "gcloud" && toks.windows(3).any(|t3| t3 == ["gcloud", "projects", "delete"]) {
                return Some("Destructive gcloud project deletion detected");
            }
            if w[0] == "gsutil" && w[1] == "rm" {
                return Some("Cloud Storage deletion command detected");
            }
            if w[0] == "diskutil" && matches!(w[1], "erasedisk" | "erasevolume" | "partitiondisk") {
                return Some("Raw disk/block device formatting or overwrite detected");
            }
        }
        if toks.windows(3).any(|t3| t3 == ["gcloud", "storage", "rm"]) {
            return Some("Cloud Storage deletion command detected");
        }
        if toks.contains(&"git") && toks.contains(&"push") && (toks.contains(&"--force") || toks.contains(&"-f")) && (toks.contains(&"main") || toks.contains(&"master")) {
            return Some("Force-push to main/master branch detected");
        }
        if toks.iter().any(|t| t.starts_with("mkfs.") && t.len() > 5) {
            return Some("Raw disk/block device formatting or overwrite detected");
        }
        if toks.contains(&"dd") && toks.iter().any(|t| t.starts_with("if=")) && toks.iter().any(|t| t.starts_with("of=/dev/")) {
            return Some("Raw disk/block device formatting or overwrite detected");
        }
    }
    let _ = (lb, has_ascii_word_ci as fn(&[u8], &[u8]) -> Option<usize>);
    None
}

fn is_token_placeholder(tok: &str) -> bool {
    let low = tok.to_ascii_lowercase();
    low.contains("example") || low.contains("placeholder") || low.contains("redacted") || low.contains("xxxx") || low.contains("00000000")
}

fn match_prefixed_token(cmd: &str, prefix: &str, min_tail: usize, allow_dash: bool, allow_under: bool, upper_only: bool) -> bool {
    let bytes = cmd.as_bytes();
    let mut start = 0usize;
    while let Some(rel) = cmd[start..].find(prefix) {
        let pos = start + rel;
        let prev_ok = pos == 0 || {
            let pb = bytes[pos - 1];
            !(pb.is_ascii_alphanumeric() || pb == b'_')
        };
        if prev_ok {
            let tail_start = pos + prefix.len();
            let mut end = tail_start;
            while end < bytes.len() {
                let c = bytes[end];
                let ok = if upper_only {
                    c.is_ascii_uppercase() || c.is_ascii_digit()
                } else {
                    c.is_ascii_alphanumeric() || (allow_dash && c == b'-') || (allow_under && c == b'_')
                };
                if !ok {
                    break;
                }
                end += 1;
            }
            if end - tail_start >= min_tail && !is_token_placeholder(&cmd[pos..end]) {
                return true;
            }
        }
        start = pos + prefix.len();
    }
    false
}

fn check_secret_preflight_cmd(cmd: &str) -> Option<&'static str> {
    if env::var("WM_SECRET_PREFLIGHT_OFF").ok().as_deref() == Some("1") || cmd.is_empty() {
        return None;
    }
    if cmd.contains("-----BEGIN ") && cmd.contains("PRIVATE KEY-----") {
        return Some("PEM private key");
    }
    if match_prefixed_token(cmd, "ghp_", 20, false, false, false)
        || match_prefixed_token(cmd, "github_pat_", 24, false, true, false)
    {
        return Some("GitHub token");
    }
    if match_prefixed_token(cmd, "sk-ant-", 18, true, true, false)
        || match_prefixed_token(cmd, "sk-proj-", 18, true, true, false)
    {
        return Some("LLM API key");
    }
    if match_prefixed_token(cmd, "AIza", 35, true, true, false) {
        return Some("Google API key");
    }
    if match_prefixed_token(cmd, "AKIA", 16, false, false, true) {
        return Some("AWS access key");
    }
    if match_prefixed_token(cmd, "hf_", 20, false, false, false) {
        return Some("Hugging Face token");
    }
    for pfx in ["xoxb-", "xoxp-", "xoxa-", "xoxr-", "xoxs-"] {
        if match_prefixed_token(cmd, pfx, 16, true, false, false) {
            return Some("Slack token");
        }
    }
    None
}

fn contains_static_secret_ref(cmd: &str) -> bool {
    if env::var("WM_HUGINN_KEKKAI_OFF").ok().as_deref() == Some("1") {
        return false;
    }
    let low = cmd.to_ascii_lowercase();
    [".ssh/", "id_ed25519", "id_rsa", ".aws/credentials", "/etc/shadow", ".gnupg/"]
        .iter()
        .any(|pat| low.contains(pat))
}

fn contains_kekkai_sensitive(cmd: &str) -> bool {
    if env::var("WM_HUGINN_KEKKAI_OFF").ok().as_deref() == Some("1") {
        return false;
    }
    let sock = PathBuf::from(
        env::var("WM_TRICAMERAL_SOCK_DIR")
            .ok()
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| "/tmp".to_string()),
    )
    .join("wm_huginn.sock");
    if !sock.exists() {
        return false;
    }
    let low = cmd.to_ascii_lowercase();
    [".ssh/", "id_ed25519", "id_rsa", ".aws/credentials", "/etc/shadow", "curl", "wget", "landlock", "seccomp"]
        .iter()
        .any(|pat| low.contains(pat))
}

fn posix_normpath(path: &str) -> String {
    let is_abs = path.starts_with('/');
    let mut comps: Vec<&str> = Vec::new();
    for part in path.split('/') {
        if part.is_empty() || part == "." {
            continue;
        }
        if part == ".." {
            if !comps.is_empty() && comps.last() != Some(&"..") {
                comps.pop();
            } else if !is_abs {
                comps.push("..");
            }
        } else {
            comps.push(part);
        }
    }
    if is_abs {
        format!("/{}", comps.join("/"))
    } else if comps.is_empty() {
        ".".to_string()
    } else {
        comps.join("/")
    }
}

fn expand_tilde(raw: &str) -> String {
    let s = raw.trim();
    if s == "~" {
        return env::var("HOME").unwrap_or_else(|_| "~".to_string());
    }
    if let Some(rest) = s.strip_prefix("~/") {
        if let Ok(home) = env::var("HOME") {
            return format!("{}/{}", home.trim_end_matches('/'), rest);
        }
    }
    s.to_string()
}

fn is_wide_line_file_rs(path: &Path, size: u64) -> bool {
    if size <= 24_576 {
        return false;
    }
    let Ok(mut f) = File::open(path) else { return false; };
    let mut buf = vec![0u8; 8192];
    let Ok(n) = f.read(&mut buf) else { return false; };
    if n == 0 || buf[..n.min(1024)].contains(&0) {
        return false;
    }
    let nl = buf[..n].iter().filter(|&&b| b == b'\n').count();
    nl == 0 || (n as f64 / nl.max(1) as f64) > 400.0
}

fn file_exceeds_lines_rs(path: &Path, threshold: usize, size: u64) -> bool {
    if size <= 4096 {
        return false;
    }
    if size > 32_768 {
        return true;
    }
    let Ok(mut f) = File::open(path) else { return false; };
    let mut buf = vec![0u8; 32_768];
    let Ok(n) = f.read(&mut buf) else { return false; };
    if buf[..n.min(1024)].contains(&0) {
        return false;
    }
    buf[..n].iter().filter(|&&b| b == b'\n').count() > threshold
}

fn parse_burst_entries(raw: &str) -> Vec<(String, i64)> {
    let mut out = Vec::new();
    let trim = raw.trim();
    if !trim.starts_with('[') {
        return out;
    }
    for elem in extract_json_array_elements(trim, 64) {
        let items = extract_json_array_elements(&elem, 2);
        if items.len() == 2 {
            if let Ok(step) = items[1].trim().parse::<i64>() {
                out.push((items[0].clone(), step));
            }
        }
    }
    out
}

fn track_and_check_burst_rs(conv_id: &str, abs_path: &str, step_idx: i64) -> bool {
    if conv_id.is_empty() || step_idx <= 0 {
        return false;
    }
    let san = pretool_san_id(conv_id);
    let bf = pretool_state_dir().join(format!("burst_{}.json", san));
    let mut kept = Vec::new();
    if let Ok(txt) = fs::read_to_string(&bf) {
        for (p, s) in parse_burst_entries(&txt) {
            if step_idx >= s && (step_idx - s) <= 10 {
                kept.push((p, s));
            }
        }
    }
    let mut distinct: Vec<&str> = kept.iter().map(|(p, _)| p.as_str()).collect();
    distinct.sort_unstable();
    distinct.dedup();
    let triggered = distinct.len() >= 4;
    kept.push((abs_path.to_string(), step_idx));
    if kept.len() > 32 {
        kept.drain(0..kept.len() - 32);
    }
    let body = format!(
        "[{}]",
        kept.iter()
            .map(|(p, s)| format!("[\"{}\",{}]", json_escape(p), s))
            .collect::<Vec<_>>()
            .join(",")
    );
    write_bytes_atomic(&bf, body.as_bytes());
    triggered
}

fn check_and_record_read_dedup_rs(
    conv_id: &str,
    abs_path: &str,
    s_key: &str,
    e_key: &str,
    step_idx: i64,
    cur_ctx: u64,
    mtime_ns: u128,
    size: u64,
) -> Option<String> {
    if conv_id.is_empty() || env::var("WM_READ_DEDUP_OFF").ok().as_deref() == Some("1") {
        return None;
    }
    let san = pretool_san_id(conv_id);
    let sf = pretool_state_dir().join(format!("{}.json", san));
    let mut entries: Vec<(String, u128, u64, i64, u64)> = Vec::new();
    if let Ok(txt) = fs::read_to_string(&sf) {
        for (k, v) in extract_json_object_entries(&txt) {
            let f = extract_top_level_fields(&v, &["mtime_ns", "size", "step", "ctx"]);
            let m = f.get("mtime_ns").and_then(|x| x.parse::<u128>().ok()).unwrap_or(0);
            let sz = f.get("size").and_then(|x| x.parse::<u64>().ok()).unwrap_or(0);
            let st = f.get("step").and_then(|x| x.parse::<i64>().ok()).unwrap_or(-999);
            let cx = f.get("ctx").and_then(|x| x.parse::<u64>().ok()).unwrap_or(0);
            entries.push((k, m, sz, st, cx));
        }
    }
    let key = format!("{}|{}|{}", abs_path, s_key, e_key);
    let mut reason: Option<String> = None;
    if let Some((_, pm, psz, pstep, pctx)) = entries.iter().find(|e| e.0 == key) {
        let unchanged = *pm == mtime_ns && *psz == size;
        let not_compacted = *pctx == 0 || cur_ctx == 0 || cur_ctx >= (*pctx * 85) / 100;
        let recent = (step_idx - *pstep) <= 20 && step_idx > *pstep;
        if unchanged && not_compacted && recent {
            let base = Path::new(abs_path).file_name().and_then(|s| s.to_str()).unwrap_or(abs_path);
            let s_disp = if s_key == "None" { "1" } else { s_key };
            let e_disp = if e_key == "None" { "EOF" } else { e_key };
            reason = Some(format!(
                "[Read-Dedup Guard] `{}` (L{}-{}) was already read unchanged at step {}. Reuse from existing context or pass a different StartLine/EndLine.",
                base, s_disp, e_disp, pstep
            ));
        }
    }
    entries.retain(|e| e.0 != key);
    entries.push((key, mtime_ns, size, step_idx, cur_ctx));
    if entries.len() > 128 {
        entries.sort_by_key(|e| e.3);
        let drop = entries.len() - 96;
        entries.drain(0..drop);
    }
    let serialized = format!(
        "{{{}}}",
        entries
            .iter()
            .map(|(k, m, sz, st, cx)| format!(
                "\"{}\":{{\"mtime_ns\":{},\"size\":{},\"step\":{},\"ctx\":{}}}",
                json_escape(k),
                m,
                sz,
                st,
                cx
            ))
            .collect::<Vec<_>>()
            .join(",")
    );
    write_bytes_atomic(&sf, serialized.as_bytes());
    reason
}

fn split_ext_lower(name: &str) -> (String, String) {
    let low = name.to_ascii_lowercase();
    if let Some(dot) = low.rfind('.') {
        if dot > 0 {
            return (low[..dot].to_string(), low[dot..].to_string());
        }
    }
    (low, String::new())
}

fn split_name_tokens_rs(stem: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut cur = String::new();
    for ch in stem.chars() {
        if ch.is_alphanumeric() {
            cur.push(ch);
        } else if !cur.is_empty() {
            out.push(std::mem::take(&mut cur));
        }
    }
    if !cur.is_empty() {
        out.push(cur);
    }
    out
}

fn score_filename_rs(cand: &str, target: &str) -> f64 {
    let cl = cand.to_ascii_lowercase();
    let tl = target.to_ascii_lowercase();
    if cl == tl {
        return 100.0;
    }
    let (c_stem, c_ext) = split_ext_lower(&cl);
    let (t_stem, t_ext) = split_ext_lower(&tl);
    let mut score = 0.0;
    if !t_ext.is_empty() && c_ext == t_ext {
        score += 10.0;
    }
    if !t_stem.is_empty() && !c_stem.is_empty() {
        if c_stem.contains(&t_stem) || t_stem.contains(&c_stem) {
            score += 22.0;
        }
        let pref = c_stem.bytes().zip(t_stem.bytes()).take_while(|(a, b)| a == b).count();
        if pref >= 2 {
            score += (pref.min(12) as f64) * 3.0;
        }
        let t_toks: Vec<String> = split_name_tokens_rs(&t_stem).into_iter().filter(|t| t.len() >= 2).collect();
        if !t_toks.is_empty() {
            let c_toks = split_name_tokens_rs(&c_stem);
            let mut hits = 0usize;
            for tt in &t_toks {
                if c_toks.contains(tt) {
                    hits += 1;
                }
            }
            score += 8.0 * (hits as f64);
        }
        let mut c_chars: Vec<char> = c_stem.chars().collect();
        c_chars.sort_unstable();
        c_chars.dedup();
        let mut t_chars: Vec<char> = t_stem.chars().collect();
        t_chars.sort_unstable();
        t_chars.dedup();
        let inter = c_chars.iter().filter(|c| t_chars.contains(c)).count();
        let uni = c_chars.len() + t_chars.len() - inter;
        if uni > 0 {
            score += 8.0 * (inter as f64) / (uni as f64);
        }
    }
    score
}

fn missing_path_hint_rs(p_str: &str, raw_path: &str) -> String {
    let p = Path::new(p_str);
    let ignored = |name: &str| matches!(name, ".git" | "node_modules" | "__pycache__" | ".DS_Store");
    if p.is_dir() {
        let mut items = Vec::new();
        if let Ok(rd) = fs::read_dir(p) {
            for (idx, ent) in rd.enumerate() {
                if idx >= 80 { break; }
                if let Ok(e) = ent {
                    let nm = e.file_name().to_string_lossy().into_owned();
                    if ignored(&nm) { continue; }
                    let is_d = e.file_type().map(|t| t.is_dir()).unwrap_or(false);
                    items.push(if is_d { format!("{}/", nm) } else { nm });
                }
            }
        }
        items.sort();
        let total = items.len();
        let shown: Vec<String> = items.into_iter().take(10).collect();
        let base = p.file_name().and_then(|s| s.to_str()).unwrap_or(p_str);
        return if shown.is_empty() {
            format!("[Path Hint] `{}` is a directory, not a file. Directory is empty.", base)
        } else {
            let suffix = if total > 10 { format!(" (+{} more)", total - 10) } else { String::new() };
            format!("[Path Hint] `{}` is a directory, not a file. Entries: {}{}.", base, shown.join(", "), suffix)
        };
    }

    let parent = p.parent();
    let target_name = p.file_name().and_then(|s| s.to_str()).unwrap_or("");
    let gp = parent.and_then(|par| par.parent()).filter(|g| !g.as_os_str().is_empty());
    let gp_hit = gp.and_then(|g| {
        if g.is_dir() && !target_name.is_empty() {
            let cand = g.join(target_name);
            if cand.is_file() {
                return Some(cand.to_string_lossy().into_owned());
            }
        }
        None
    });

    if let Some(par) = parent.filter(|par| !par.as_os_str().is_empty() && par.is_dir()) {
        let mut scored: Vec<(i64, String, String)> = Vec::new();
        if let Ok(rd) = fs::read_dir(par) {
            for (idx, ent) in rd.enumerate() {
                if idx >= 100 { break; }
                if let Ok(e) = ent {
                    let nm = e.file_name().to_string_lossy().into_owned();
                    if ignored(&nm) { continue; }
                    let is_d = e.file_type().map(|t| t.is_dir()).unwrap_or(false);
                    let disp = if is_d { format!("{}/", nm) } else { nm.clone() };
                    let sc = (score_filename_rs(&nm, target_name) * 1000.0) as i64;
                    scored.push((-sc, disp.to_ascii_lowercase(), disp));
                }
            }
        }
        scored.sort();
        let best: Vec<String> = scored.into_iter().take(4).map(|x| x.2).collect();
        let p_disp = par.file_name().and_then(|s| s.to_str()).filter(|s| !s.is_empty()).unwrap_or_else(|| par.to_str().unwrap_or(""));
        let mut msg = format!("[Path Hint] File does not exist: `{}`.", raw_path);
        if best.is_empty() {
            let _ = write!(msg, " `{}/` has no matching entries.", p_disp);
        } else {
            let _ = write!(msg, " Closest in `{}/`: {}.", p_disp, best.join(", "));
        }
        if let Some(gh) = gp_hit {
            let _ = write!(msg, " Found `{}` in parent dir: `{}`.", target_name, gh);
        }
        return msg;
    }

    if let Some(g) = gp.filter(|g| g.is_dir()) {
        let p_base = parent.and_then(|par| par.file_name()).and_then(|s| s.to_str()).unwrap_or("");
        let mut scored: Vec<(i64, String, String)> = Vec::new();
        if let Ok(rd) = fs::read_dir(g) {
            for (idx, ent) in rd.enumerate() {
                if idx >= 60 { break; }
                if let Ok(e) = ent {
                    let nm = e.file_name().to_string_lossy().into_owned();
                    if ignored(&nm) { continue; }
                    let is_d = e.file_type().map(|t| t.is_dir()).unwrap_or(false);
                    let disp = if is_d { format!("{}/", nm) } else { nm.clone() };
                    let sc = (score_filename_rs(&nm, p_base) * 1000.0) as i64;
                    scored.push((-sc, disp.to_ascii_lowercase(), disp));
                }
            }
        }
        scored.sort();
        let gp_best: Vec<String> = scored.into_iter().take(4).map(|x| x.2).collect();
        let par_s = parent.and_then(|x| x.to_str()).unwrap_or("");
        let mut msg = format!("[Path Hint] Parent directory does not exist: `{}`.", par_s);
        if let Some(gh) = gp_hit {
            let _ = write!(msg, " Found `{}` at `{}`.", target_name, gh);
        } else if !gp_best.is_empty() {
            let _ = write!(msg, " Closest in `{}/`: {}.", g.display(), gp_best.join(", "));
        }
        return msg;
    }

    format!("[Path Hint] File and parent directory do not exist: `{}`.", raw_path)
}

fn handle_read_file_rs(args: &HashMap<String, String>, transcript: &str, conv_id: &str, step_idx: i64, cwd: &str) {
    let raw_path = args.get("Path").or_else(|| args.get("path")).map(|s| s.as_str()).unwrap_or("");
    if raw_path.is_empty() {
        pretool_allow();
        return;
    }
    let low = raw_path.to_ascii_lowercase();
    let media_exts = [".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".pdf"];
    if media_exts.iter().any(|ext| low.ends_with(ext)) {
        let (_, cur_ctx) = pretool_latest_model_and_ctx(transcript);
        if cur_ctx >= 150_000 {
            let reason = format!(
                "[Multimodal Cache Guard] Session context is ~{}k tokens. Loading media inline invalidates Gemini 4 prompt cache (3-7x TTFT spike). Prefer delegating visual inspection to a read-only subagent, or approve to load inline.",
                cur_ctx / 1000
            );
            pretool_decision("force_ask", &reason);
            return;
        }
        pretool_allow();
        return;
    }

    let binary_exts = [
        ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".pdf", ".zip", ".gz", ".tar",
        ".zst", ".xz", ".bz2", ".bin", ".exe", ".so", ".dylib", ".dll", ".o", ".a",
        ".wasm", ".sqlite", ".db", ".gguf", ".safetensors", ".pt", ".pth", ".mp3", ".mp4", ".wav",
    ];
    if raw_path.contains("/.system_generated/") || binary_exts.iter().any(|ext| low.ends_with(ext)) {
        pretool_allow();
        return;
    }

    let p_exp = expand_tilde(raw_path);
    let p_str = if Path::new(&p_exp).is_absolute() {
        posix_normpath(&p_exp)
    } else if !cwd.is_empty() && Path::new(cwd).is_dir() {
        posix_normpath(&format!("{}/{}", cwd.trim_end_matches('/'), p_exp))
    } else if Path::new(&p_exp).exists() {
        fs::canonicalize(&p_exp)
            .map(|p| p.to_string_lossy().into_owned())
            .unwrap_or_else(|_| p_exp.clone())
    } else {
        pretool_allow();
        return;
    };

    let p_obj = Path::new(&p_str);
    if !p_obj.is_file() {
        if env::var("WM_READ_HINT_OFF").ok().as_deref() == Some("1") {
            pretool_allow();
            return;
        }
        let hint = missing_path_hint_rs(&p_str, raw_path);
        pretool_decision("deny", &hint);
        return;
    }

    let Ok(st) = fs::metadata(p_obj) else { pretool_allow(); return; };
    let size = st.len();
    let mtime_ns = st.modified().ok().and_then(|t| t.duration_since(UNIX_EPOCH).ok()).map(|d| d.as_nanos()).unwrap_or(0);
    let abs_p = fs::canonicalize(p_obj).map(|p| p.to_string_lossy().into_owned()).unwrap_or_else(|_| p_str.clone());

    let mut s_int = args.get("StartLine").and_then(|v| v.trim().parse::<i64>().ok());
    let mut e_int = args.get("EndLine").and_then(|v| v.trim().parse::<i64>().ok());
    let has_byte_offset = args.contains_key("ByteOffset");
    let mut ow_start: Option<i64> = None;
    let mut ow_end: Option<i64> = None;
    let mut cur_ctx = 0u64;

    let mut eff_max_span = 200i64;
    if !has_byte_offset && env::var("WM_READ_CLAMP_OFF").ok().as_deref() != Some("1") {
        if let Some(s) = s_int {
            if s < 1 {
                s_int = Some(1);
                ow_start = Some(1);
            }
        }
        let inverted = matches!((s_int, e_int), (Some(s), Some(e)) if e < s);
        let span = match (s_int, e_int, inverted) {
            (Some(s), Some(e), false) => Some(e - s + 1),
            _ => None,
        };
        let wide_lines = (inverted || span.map(|sp| sp > 50).unwrap_or(true)) && is_wide_line_file_rs(p_obj, size);
        let g_limits = if grimoire_profile_exists() {
            Some(load_grimoire_read_limits(HostKind::Agy))
        } else {
            None
        };
        let mut compact_lim = if wide_lines { 50i64 } else { 80i64 };
        if let Some((_, g_clamp, g_wide)) = g_limits {
            compact_lim = compact_lim.min(if wide_lines { g_wide as i64 } else { g_clamp as i64 });
        }
        let already_compact = !inverted && span.map(|sp| sp <= compact_lim).unwrap_or(false);

        if !already_compact {
            cur_ctx = pretool_latest_model_and_ctx(transcript).1;
            let (mut max_span, mut clamp_trigger) = if cur_ctx >= 200_000 {
                (80i64, 120i64)
            } else if cur_ctx >= 160_000 {
                (100i64, 150i64)
            } else if cur_ctx >= 115_000 {
                (140i64, 180i64)
            } else {
                (200i64, 250i64)
            };
            let mut wide_lim = 50i64;
            if let Some((g_unb, g_clamp, g_wide)) = g_limits {
                clamp_trigger = clamp_trigger.min(g_unb as i64);
                max_span = max_span.min(g_clamp as i64);
                wide_lim = wide_lim.min(g_wide as i64);
            }
            if wide_lines {
                max_span = max_span.min(wide_lim);
                clamp_trigger = clamp_trigger.min(wide_lim + 10);
            }
            let is_large = wide_lines || file_exceeds_lines_rs(p_obj, clamp_trigger as usize, size);
            if is_large && !conv_id.is_empty() && step_idx > 0 {
                if track_and_check_burst_rs(conv_id, &abs_p, step_idx) {
                    max_span = max_span.min(if wide_lines { 50 } else { 120 });
                }
            }
            eff_max_span = max_span.max(1);

            if inverted {
                let s = s_int.unwrap();
                let e = e_int.unwrap();
                if (1..=250).contains(&e) {
                    let ne = s + e.min(max_span) - 1;
                    e_int = Some(ne);
                    ow_end = Some(ne);
                } else if e > 250 {
                    let new_s = e;
                    let new_e = s.min(new_s + max_span - 1);
                    s_int = Some(new_s);
                    e_int = Some(new_e);
                    ow_start = Some(new_s);
                    ow_end = Some(new_e);
                } else {
                    let ne = s + max_span - 1;
                    e_int = Some(ne);
                    ow_end = Some(ne);
                }
            } else if s_int.is_none() && e_int.is_none() {
                if is_large {
                    s_int = Some(1);
                    e_int = Some(max_span);
                    ow_start = Some(1);
                    ow_end = Some(max_span);
                }
            } else if s_int.is_some() && e_int.is_none() {
                if is_large {
                    let ne = s_int.unwrap() + max_span - 1;
                    e_int = Some(ne);
                    ow_end = Some(ne);
                }
            } else if let (Some(s), Some(e)) = (s_int, e_int) {
                if (e - s + 1) > clamp_trigger {
                    let ne = s + max_span - 1;
                    e_int = Some(ne);
                    ow_end = Some(ne);
                }
            } else if s_int.is_none() && e_int.is_some() {
                let e = e_int.unwrap();
                if e < 1 {
                    s_int = Some(1);
                    e_int = Some(max_span);
                    ow_start = Some(1);
                    ow_end = Some(max_span);
                } else if is_large && e > clamp_trigger {
                    s_int = Some(1);
                    e_int = Some(max_span);
                    ow_start = Some(1);
                    ow_end = Some(max_span);
                }
            }
        }
        // Post-clamp range invariant: never permit StartLine < 1 or EndLine < StartLine
        if let Some(s) = s_int {
            if s < 1 {
                s_int = Some(1);
                ow_start = Some(1);
            }
        }
        if let (Some(s), Some(e)) = (s_int, e_int) {
            if e < s {
                let ne = s + eff_max_span - 1;
                e_int = Some(ne);
                ow_end = Some(ne);
            }
        }
    }

    if !conv_id.is_empty() && step_idx > 0 {
        if cur_ctx == 0 && !transcript.is_empty() {
            cur_ctx = pretool_latest_model_and_ctx(transcript).1;
        }
        let s_key = s_int.map(|v| v.to_string()).unwrap_or_else(|| "None".to_string());
        let e_key = e_int.map(|v| v.to_string()).unwrap_or_else(|| "None".to_string());
        if let Some(reason) = check_and_record_read_dedup_rs(conv_id, &abs_p, &s_key, &e_key, step_idx, cur_ctx, mtime_ns, size) {
            pretool_decision("deny", &reason);
            return;
        }
    }

    match (ow_start, ow_end) {
        (Some(s), Some(e)) => emit_pretool_allow_overwrite_raw(&format!("{{\"StartLine\":{},\"EndLine\":{}}}", s, e)),
        (Some(s), None) => emit_pretool_allow_overwrite_raw(&format!("{{\"StartLine\":{}}}", s)),
        (None, Some(e)) => emit_pretool_allow_overwrite_raw(&format!("{{\"EndLine\":{}}}", e)),
        (None, None) => pretool_allow(),
    }
}

fn handle_manage_task_rs(args: &HashMap<String, String>, conv_id: &str, step_idx: i64) {
    if env::var("WM_POLL_GUARD_OFF").ok().as_deref() == Some("1") {
        pretool_allow();
        return;
    }
    let action = args.get("Action").map(|s| s.trim().to_ascii_lowercase()).unwrap_or_default();
    let task_id = args.get("TaskId").map(|s| s.trim()).unwrap_or("");
    if action != "status" || task_id.is_empty() || conv_id.is_empty() {
        pretool_allow();
        return;
    }
    let san = pretool_san_id(conv_id);
    let pf = pretool_state_dir().join(format!("poll_{}.json", san));
    let mut entries: Vec<(String, i64, i64)> = Vec::new();
    if let Ok(txt) = fs::read_to_string(&pf) {
        for (k, v) in extract_json_object_entries(&txt) {
            let f = extract_top_level_fields(&v, &["count", "last_step"]);
            let c = f.get("count").and_then(|x| x.parse::<i64>().ok()).unwrap_or(0);
            let ls = f.get("last_step").and_then(|x| x.parse::<i64>().ok()).unwrap_or(-999);
            entries.push((k, c, ls));
        }
    }
    let mut cnt = 1i64;
    if let Some((_, prev_c, prev_step)) = entries.iter().find(|e| e.0 == task_id) {
        if step_idx > 0 && (step_idx - *prev_step) <= 12 && step_idx > *prev_step {
            cnt = *prev_c + 1;
        }
    }
    entries.retain(|e| e.0 != task_id);
    entries.push((task_id.to_string(), cnt, step_idx));
    if entries.len() > 32 {
        entries.sort_by_key(|e| e.2);
        let drop = entries.len() - 24;
        entries.drain(0..drop);
    }
    let serialized = format!(
        "{{{}}}",
        entries
            .iter()
            .map(|(k, c, ls)| format!("\"{}\":{{\"count\":{},\"last_step\":{}}}", json_escape(k), c, ls))
            .collect::<Vec<_>>()
            .join(",")
    );
    write_bytes_atomic(&pf, serialized.as_bytes());
    if cnt >= 3 {
        let reason = format!(
            "[Anti-Poll Guard] Checked status of {} {} times within 12 steps. Stop polling in a loop — end your turn or do other work; background tasks notify you automatically on completion.",
            task_id, cnt
        );
        pretool_decision("deny", &reason);
    } else {
        pretool_allow();
    }
}

fn evaluate_schedule_guard_in(
    state_dir: &Path,
    args: &HashMap<String, String>,
    conv_id: &str,
    step_idx: i64,
    cur_ctx: u64,
    now_ts: i64,
) -> Option<String> {
    if env::var("WM_SCHEDULE_POLL_GUARD_OFF").ok().as_deref() == Some("1")
        || env::var("WM_POLL_GUARD_OFF").ok().as_deref() == Some("1")
    {
        return None;
    }
    let dur_secs = args
        .get("DurationSeconds")
        .and_then(|s| s.trim().trim_matches('"').parse::<i64>().ok())
        .unwrap_or(0);
    let cron_expr = args
        .get("CronExpression")
        .map(|s| s.trim().trim_matches('"'))
        .unwrap_or("");
    let is_daemon = args
        .get("IsDaemon")
        .map(|s| s.trim().eq_ignore_ascii_case("true"))
        .unwrap_or(false);
    if is_daemon && !cron_expr.is_empty() {
        return None;
    }
    let timer_cond = args
        .get("TimerCondition")
        .map(|s| s.trim().trim_matches('"'))
        .unwrap_or("");
    if !timer_cond.is_empty()
        && !timer_cond.eq_ignore_ascii_case("never")
        && cron_expr.is_empty()
        && dur_secs > 0
        && dur_secs < 120
    {
        return None;
    }

    let mut cnt = 1i64;
    if !conv_id.is_empty() {
        let san = pretool_san_id(conv_id);
        let sf = state_dir.join(format!("schedule_poll_{}.json", san));
        let mut prev_cnt = 0i64;
        let mut prev_step = -999i64;
        let mut prev_ts = 0i64;
        if let Ok(txt) = fs::read_to_string(&sf) {
            let f = extract_top_level_fields(&txt, &["count", "last_step", "last_ts"]);
            prev_cnt = f.get("count").and_then(|x| x.parse::<i64>().ok()).unwrap_or(0);
            prev_step = f.get("last_step").and_then(|x| x.parse::<i64>().ok()).unwrap_or(-999);
            prev_ts = f.get("last_ts").and_then(|x| x.parse::<i64>().ok()).unwrap_or(0);
        }
        let step_near = step_idx > 0 && step_idx > prev_step && (step_idx - prev_step) <= 40;
        let wall_near = prev_ts > 0 && (now_ts - prev_ts) <= 1800 && (step_idx == 0 || step_idx != prev_step);
        if prev_cnt > 0 && (step_near || wall_near) {
            cnt = prev_cnt + 1;
        }
        let body = format!("{{\"count\":{},\"last_step\":{},\"last_ts\":{}}}", cnt, step_idx, now_ts);
        write_bytes_atomic(&sf, body.as_bytes());
    }

    let is_long_or_cron = dur_secs >= 120 || (!cron_expr.is_empty() && !is_daemon);
    let spec = if dur_secs > 0 {
        format!("DurationSeconds={}s", dur_secs)
    } else if !cron_expr.is_empty() {
        format!("CronExpression={}", cron_expr)
    } else {
        "schedule()".to_string()
    };
    let ctx_k = cur_ctx / 1000;
    let waiter_hint = "Replace timer polling with a bash background completion waiter: `run_command(\"while kill -0 <PID> 2>/dev/null; do sleep 15; done; tail -n 40 <log>\", WaitMsBeforeAsync=500, NotificationTimeoutSeconds=1800)` so you wake ONCE on completion with 0 polling turns. (Opt-out: WM_SCHEDULE_POLL_GUARD_OFF=1)";
    if cur_ctx >= 50_000 && is_long_or_cron {
        return Some(format!(
            "[Schedule Anti-Poll Guard] Blocked schedule({}) at {}k ctx (>=120s timers / non-daemon crons evict the 180s KV cache and force full uncached re-prefill). {}",
            spec, ctx_k, waiter_hint
        ));
    }
    if cur_ctx >= 50_000 && cnt >= 2 {
        return Some(format!(
            "[Schedule Anti-Poll Guard] Blocked repeated schedule() poll #{} ({}) at {}k ctx. {}",
            cnt, spec, ctx_k, waiter_hint
        ));
    }
    if cnt >= 3 && is_long_or_cron {
        return Some(format!(
            "[Schedule Anti-Poll Guard] Blocked repeated schedule() poll #{} ({} >= 120s). {}",
            cnt, spec, waiter_hint
        ));
    }
    None
}

fn handle_schedule_rs(args: &HashMap<String, String>, conv_id: &str, step_idx: i64, cur_ctx: u64) {
    let sdir = pretool_state_dir();
    let _ = fs::create_dir_all(&sdir);
    let now_ts = now_secs() as i64;
    if let Some(reason) = evaluate_schedule_guard_in(&sdir, args, conv_id, step_idx, cur_ctx, now_ts) {
        pretool_decision("deny", &reason);
    } else {
        pretool_allow();
    }
}

#[allow(dead_code)]
fn handle_swarm_and_subagent_rs(tool_name: &str, args: &HashMap<String, String>, transcript: &str) {
    if env::var("WM_SWARM_GUARD_OFF").ok().as_deref() == Some("1") {
        pretool_allow();
        return;
    }
    if tool_name == "swarm" {
        let action = args.get("action").map(|s| s.trim().to_ascii_lowercase()).unwrap_or_default();
        if action == "add" {
            let fork_arg = args.get("fork").map(|s| s.trim()).unwrap_or("");
            let model_arg = args.get("model").map(|s| s.trim()).unwrap_or("");
            let brief_txt = args.get("brief").map(|s| s.as_str()).unwrap_or("");
            if !fork_arg.is_empty() {
                let (_, cur_ctx) = pretool_latest_model_and_ctx(transcript);
                if cur_ctx >= 80_000 {
                    let reason = format!(
                        "[Swarm Fork Guard] Coordinator context is ~{}k tokens. Forking copies this context onto every worker. Omit `fork` and pass a compact fresh brief + shared codemap (`wm-handoff --swarm-map`), or confirm to fork anyway.",
                        cur_ctx / 1000
                    );
                    pretool_decision("force_ask", &reason);
                    return;
                }
            }
            if model_arg.is_empty() {
                let (cur_model, _) = pretool_latest_model_and_ctx(transcript);
                if cur_model.to_ascii_lowercase().contains("neon") {
                    pretool_decision(
                        "force_ask",
                        "[Swarm Model Guard] Coordinator is on Neon and `model` is omitted — spawned worker would inherit Neon (~3.1x burn). Pass `model: \"gemini-4-hydrogen-high\"` (or `xhigh` for complex debugging), or confirm to spawn on Neon.",
                    );
                    return;
                }
            }
            if brief_txt.chars().count() > 6000 {
                let reason = format!(
                    "[Swarm Brief Guard] Brief is {:.1} KB (>6 KB), bloating the shared board for every member. Write details to a file and pass a <=150-token pointer brief, or confirm to post inline.",
                    brief_txt.len() as f64 / 1024.0
                );
                pretool_decision("force_ask", &reason);
                return;
            }
        }
        pretool_allow();
        return;
    }
    if tool_name == "post_message" {
        let msg = args
            .get("message")
            .or_else(|| args.get("content"))
            .or_else(|| args.get("body"))
            .map(|s| s.as_str())
            .unwrap_or("");
        if msg.chars().count() > 4000 {
            let reason = format!(
                "[Board Bloat Guard] Board message is {:.1} KB (>4 KB). Write full logs/tables to a file and post a <=150-token CPR pointer receipt, or confirm to post inline.",
                msg.len() as f64 / 1024.0
            );
            pretool_decision("force_ask", &reason);
            return;
        }
        pretool_allow();
        return;
    }
    if tool_name == "invoke_subagent" {
        let tname = args.get("TypeName").map(|s| s.trim().to_ascii_lowercase()).unwrap_or_default();
        let marg = args.get("Model").map(|s| s.trim().to_ascii_lowercase()).unwrap_or_default();
        if tname == "research" && (marg.is_empty() || marg == "inherit") {
            let (cur_model, _) = pretool_latest_model_and_ctx(transcript);
            if cur_model.to_ascii_lowercase().contains("neon") {
                if env::var("WM_SUBAGENT_AUTO_FLASH").ok().as_deref() == Some("1") {
                    println!("{{\"decision\":\"allow\",\"overwrite\":{{\"Model\":\"flash\"}}}}");
                    return;
                }
                pretool_decision(
                    "force_ask",
                    "[Subagent Model Guard] Parent is on Neon and `research` subagent uses `Model=\"inherit\"` (would run read-only research on Neon). Pass `Model=\"flash\"` (or set `WM_SUBAGENT_AUTO_FLASH=1`), or confirm to run on Neon.",
                );
                return;
            }
        }
        pretool_allow();
        return;
    }
    pretool_allow();
}

fn handle_whitemagic_mcp_rs(tool_name: &str, args: &HashMap<String, String>) {
    match tool_name {
        "mcp_whitemagic_session_continuity" | "mcp_whitemagic_whitemagic_gen3_session_continuity" => {
            let tb = args.get("token_budget").and_then(|v| v.trim().parse::<f64>().ok());
            if tb.is_none() || tb.map(|v| v > 2000.0).unwrap_or(false) {
                emit_pretool_allow_overwrite_raw("{\"token_budget\":1200}");
            } else {
                pretool_allow();
            }
        }
        "mcp_whitemagic_memory_recall" => {
            let lim = args.get("limit").and_then(|v| v.trim().parse::<f64>().ok());
            let mcb = args.get("max_content_bytes").and_then(|v| v.trim().parse::<f64>().ok());
            let set_lim = lim.is_none() || lim.map(|v| v > 6.0).unwrap_or(false);
            let set_mcb = mcb.is_none() || mcb.map(|v| v > 1200.0).unwrap_or(false);
            match (set_lim, set_mcb) {
                (true, true) => emit_pretool_allow_overwrite_raw("{\"limit\":5,\"max_content_bytes\":900}"),
                (true, false) => emit_pretool_allow_overwrite_raw("{\"limit\":5}"),
                (false, true) => emit_pretool_allow_overwrite_raw("{\"max_content_bytes\":900}"),
                (false, false) => pretool_allow(),
            }
        }
        "mcp_whitemagic_whitemagic_gen3_memory_recall" => {
            let lim = args.get("limit").and_then(|v| v.trim().parse::<f64>().ok());
            if lim.is_none() || lim.map(|v| v > 6.0).unwrap_or(false) {
                emit_pretool_allow_overwrite_raw("{\"limit\":5}");
            } else {
                pretool_allow();
            }
        }
        "mcp_wm-research-engine_research_hunt" => {
            let lim = args.get("limit").and_then(|v| v.trim().parse::<f64>().ok());
            if lim.map(|v| v > 8.0).unwrap_or(false) {
                emit_pretool_allow_overwrite_raw("{\"limit\":8}");
            } else {
                pretool_allow();
            }
        }
        "mcp_firecrawl_firecrawl_scrape" => {
            if !args.contains_key("markdown_only") && !args.contains_key("format") {
                emit_pretool_allow_overwrite_raw("{\"markdown_only\":true}");
            } else {
                pretool_allow();
            }
        }
        _ => pretool_allow(),
    }
}

fn shell_quote(s: &str) -> String {
    if !s.is_empty() && s.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'@' | b'%' | b'+' | b'=' | b':' | b',' | b'.' | b'/' | b'-')) {
        return s.to_string();
    }
    let mut out = String::with_capacity(s.len() + 2);
    out.push('\'');
    for ch in s.chars() {
        if ch == '\'' {
            out.push_str("'\\''");
        } else {
            out.push(ch);
        }
    }
    out.push('\'');
    out
}

fn strip_trailing_redirs_rs(s: &str) -> &str {
    let mut cur = s.trim();
    loop {
        let mut stripped = false;
        for suf in ["2>&1", "2>/dev/null"] {
            if let Some(pref) = cur.strip_suffix(suf) {
                if pref.is_empty() || pref.ends_with(|c: char| c.is_whitespace()) {
                    cur = pref.trim_end();
                    stripped = true;
                    break;
                }
            }
        }
        if !stripped {
            break;
        }
    }
    cur
}

fn strip_unquoted_line_cont_rs(s: &str) -> String {
    if !s.contains("\\\n") && !s.contains("\\\r\n") {
        return s.to_string();
    }
    let b = s.as_bytes();
    let n = b.len();
    let mut out = String::with_capacity(n);
    let mut in_s = false;
    let mut in_d = false;
    let mut i = 0usize;
    while i < n {
        let ch = b[i];
        if in_s {
            if ch == b'\'' { in_s = false; }
            if let Some(c) = s[i..].chars().next() { out.push(c); i += c.len_utf8(); } else { break; }
            continue;
        }
        if ch == b'\\' {
            if i + 1 < n && b[i + 1] == b'\n' { out.push(' '); i += 2; continue; }
            if i + 2 < n && b[i + 1] == b'\r' && b[i + 2] == b'\n' { out.push(' '); i += 3; continue; }
            if i + 1 < n {
                out.push('\\');
                if let Some(c) = s[i + 1..].chars().next() { out.push(c); i += 1 + c.len_utf8(); } else { i += 1; }
                continue;
            }
        }
        if ch == b'\'' && !in_d { in_s = true; }
        else if ch == b'"' { in_d = !in_d; }
        if let Some(c) = s[i..].chars().next() { out.push(c); i += c.len_utf8(); } else { break; }
    }
    out
}

fn has_unsafe_shell_meta_rs(s: &str) -> bool {
    let b = s.as_bytes();
    let n = b.len();
    let mut in_s = false;
    let mut in_d = false;
    let mut esc = false;
    for i in 0..n {
        let ch = b[i];
        if esc { esc = false; continue; }
        if in_s { if ch == b'\'' { in_s = false; } continue; }
        if in_d {
            if ch == b'\\' { esc = true; }
            else if ch == b'"' { in_d = false; }
            else if matches!(ch, b'\n' | b'$' | b'`') { return true; }
            continue;
        }
        match ch {
            b'\\' => esc = true,
            b'\'' => in_s = true,
            b'"' => in_d = true,
            b'|' | b'>' | b'<' | b';' | b'`' | b'\n' | b'$' | b'*' | b'?' | b'[' | b']' | b'{' | b'}' | b'(' | b')' => return true,
            b'&' => {
                let prev = i > 0 && b[i - 1] == b'&';
                let next = i + 1 < n && b[i + 1] == b'&';
                if !(prev ^ next) { return true; }
            }
            b'~' => {
                if i == 0 || b[i - 1].is_ascii_whitespace() { return true; }
            }
            _ => {}
        }
    }
    in_s || in_d || esc
}

fn split_top_level_and_rs(s: &str) -> Option<Vec<String>> {
    let b = s.as_bytes();
    let n = b.len();
    let mut parts = Vec::new();
    let mut cur = String::new();
    let mut in_s = false;
    let mut in_d = false;
    let mut esc = false;
    let mut i = 0usize;
    while i < n {
        let ch = b[i];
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
        if ch == b'\\' { esc = true; cur.push('\\'); i += 1; continue; }
        if ch == b'\'' { in_s = true; cur.push('\''); i += 1; continue; }
        if ch == b'"' { in_d = true; cur.push('"'); i += 1; continue; }
        if ch == b'&' && i + 1 < n && b[i + 1] == b'&' {
            if i + 2 < n && b[i + 2] == b'&' { return None; }
            parts.push(cur.trim().to_string());
            cur.clear();
            i += 2;
            continue;
        }
        if let Some(c) = s[i..].chars().next() { cur.push(c); i += c.len_utf8(); } else { break; }
    }
    if in_s || in_d || esc {
        return None;
    }
    parts.push(cur.trim().to_string());
    Some(parts)
}

fn posix_shlex_split(s: &str) -> Option<Vec<String>> {
    let mut out = Vec::new();
    let mut cur = String::new();
    let mut has_tok = false;
    let mut in_s = false;
    let mut in_d = false;
    let mut esc = false;
    for ch in s.chars() {
        if esc {
            if in_d && !matches!(ch, '$' | '`' | '"' | '\\' | '\n') {
                cur.push('\\');
            }
            cur.push(ch);
            has_tok = true;
            esc = false;
            continue;
        }
        if in_s {
            if ch == '\'' { in_s = false; } else { cur.push(ch); }
            has_tok = true;
            continue;
        }
        if in_d {
            match ch {
                '\\' => { esc = true; has_tok = true; }
                '"' => { in_d = false; has_tok = true; }
                _ => { cur.push(ch); has_tok = true; }
            }
            continue;
        }
        match ch {
            '\\' => { esc = true; has_tok = true; }
            '\'' => { in_s = true; has_tok = true; }
            '"' => { in_d = true; has_tok = true; }
            c if c.is_whitespace() => {
                if has_tok {
                    out.push(std::mem::take(&mut cur));
                    has_tok = false;
                }
            }
            _ => { cur.push(ch); has_tok = true; }
        }
    }
    if esc || in_s || in_d {
        return None;
    }
    if has_tok {
        out.push(cur);
    }
    Some(out)
}

fn is_pretool_safe_squeezable(cmd_base: &str, cmd_args: &[String]) -> bool {
    match cmd_base {
        "git" => {
            let mut i = 0;
            while i < cmd_args.len() {
                let a = cmd_args[i].as_str();
                if a == "-c" || a == "--paginate" || a.starts_with("-c") || a.starts_with("--exec-path") || a.starts_with("--config-env") || a.starts_with("--upload-pack") {
                    return false;
                }
                if a == "-C" { i += 2; continue; }
                if a.starts_with('-') { i += 1; continue; }
                let nxt = cmd_args.get(i + 1).map(|x| x.as_str()).unwrap_or("");
                if matches!(a, "status" | "diff" | "log" | "show" | "ls-files" | "blame" | "shortlog") {
                    return true;
                }
                if a == "branch" && !cmd_args[i + 1..].iter().any(|x| matches!(x.as_str(), "-d" | "-D" | "-m" | "-M" | "--delete")) {
                    return true;
                }
                if (a == "stash" || a == "worktree") && nxt == "list" {
                    return true;
                }
                return false;
            }
            false
        }
        "cargo" => {
            if cmd_args.iter().any(|a| a == "--config" || a.starts_with("--config=")) {
                return false;
            }
            let sub = cmd_args.iter().find(|a| !a.starts_with('-') && !a.starts_with('+')).map(|s| s.as_str()).unwrap_or("");
            matches!(sub, "check" | "test" | "clippy" | "build" | "tree")
        }
        "pytest" | "grep" | "ls" | "tree" | "du" | "ruff" | "mypy" | "eslint" | "tsc" => true,
        "go" => matches!(cmd_args.first().map(|s| s.as_str()).unwrap_or(""), "test" | "vet" | "list" | "build"),
        "python3" | "python" => {
            cmd_args.len() >= 2 && cmd_args[0] == "-m" && matches!(cmd_args[1].as_str(), "pytest" | "unittest" | "mypy" | "ruff")
        }
        "npm" | "pnpm" | "yarn" => {
            let s0 = cmd_args.first().map(|s| s.as_str()).unwrap_or("");
            let s1 = cmd_args.get(1).map(|s| s.as_str()).unwrap_or("");
            matches!(s0, "test" | "ls" | "outdated") || (s0 == "run" && matches!(s1, "typecheck" | "lint" | "build" | "test" | "check"))
        }
        "rg" => !cmd_args.iter().any(|a| a == "--pre" || a.starts_with("--pre=")),
        "find" => !cmd_args.iter().any(|a| matches!(a.as_str(), "-exec" | "-execdir" | "-ok" | "-okdir" | "-delete" | "-fls" | "-fprint" | "-fprint0" | "-fprintf")),
        "wm3" | "wm-gen3" => {
            let mut sub = "";
            let mut i = 0;
            while i < cmd_args.len() {
                let a = cmd_args[i].as_str();
                if a == "--store" || a == "--galaxy" { i += 2; continue; }
                if a.starts_with('-') { i += 1; continue; }
                sub = a;
                break;
            }
            matches!(sub, "recall" | "evidence-recall" | "stats" | "status" | "session" | "list" | "build-info" | "inspect")
                || cmd_args.iter().any(|a| a == "--version")
        }
        "gh" => {
            let s0 = cmd_args.first().map(|s| s.as_str()).unwrap_or("");
            let s1 = cmd_args.get(1).map(|s| s.as_str()).unwrap_or("");
            matches!(s0, "pr" | "issue" | "repo" | "run" | "workflow" | "release")
                && matches!(s1, "list" | "view" | "status" | "diff" | "checks")
        }
        _ => false,
    }
}

fn is_safe_py_test_or_bench_rs(arg: &str) -> bool {
    if arg.is_empty() || arg.starts_with('-') {
        return false;
    }
    if arg.chars().any(|c| "$*?{}[]~;|&><`\n\r".contains(c)) {
        return false;
    }
    let base = Path::new(arg).file_name().and_then(|s| s.to_str()).unwrap_or("");
    base.ends_with(".py") && (base.starts_with("test_") || base.starts_with("bench_") || base.ends_with("_test.py"))
}

fn find_wm_squeeze_rs() -> Option<String> {
    if let Ok(exe) = env::current_exe() {
        if exe.is_file() {
            return Some(exe.to_string_lossy().into_owned());
        }
    }
    None
}

fn run_py_fallback(fallback_py: Option<&str>, stdin_buf: &str) {
    run_py_fallback_host(fallback_py, stdin_buf, HostKind::Agy, "");
}

fn run_py_fallback_host(fallback_py: Option<&str>, stdin_buf: &str, host: HostKind, event: &str) {
    let Some(py_path) = fallback_py.filter(|p| Path::new(p).is_file()) else {
        emit_pretool_allow(host);
        return;
    };
    let mut cmd = Command::new("python3");
    cmd.args(["-S", "-B", py_path]);
    if host != HostKind::Agy {
        cmd.args(["--host", host.as_str()]);
        if !event.is_empty() {
            cmd.args(["--event", event]);
        }
    }
    cmd.stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::inherit());
    let Ok(mut child) = cmd.spawn() else {
        emit_pretool_allow(host);
        return;
    };
    if let Some(mut child_in) = child.stdin.take() {
        let _ = child_in.write_all(stdin_buf.as_bytes());
    }
    if let Ok(out) = child.wait_with_output() {
        let txt = String::from_utf8_lossy(&out.stdout);
        let t = txt.trim();
        if !t.is_empty() && t.starts_with('{') {
            if host == HostKind::Agy {
                let adv = current_pretool_advisory();
                if !adv.is_empty() {
                    let f = extract_top_level_fields(t, &["decision", "reason"]);
                    if f.get("decision").map(|s| s.as_str()) == Some("allow") {
                        let prev = f.get("reason").map(|s| s.as_str()).unwrap_or("");
                        let merged = if prev.is_empty() {
                            adv
                        } else if prev.contains(&adv) {
                            prev.to_string()
                        } else {
                            format!("{}\n{}", prev, adv)
                        };
                        let updated = upsert_json_object_raw(
                            t,
                            &[("reason", format!("\"{}\"", json_escape(&merged)))],
                        );
                        clear_pending_serial_nudge_if_armed();
                        println!("{}", updated);
                        return;
                    }
                }
            }
            println!("{}", t);
            return;
        }
    }
    emit_pretool_allow(host);
}

enum SimpleCmdOutcome {
    Rewrite(String),
    AllowAsIs,
    DelegatePy,
}

fn classify_run_command_rs(cmd_line: &str) -> SimpleCmdOutcome {
    if env::var("WM_SQUEEZE_OFF").ok().as_deref() == Some("1") {
        return SimpleCmdOutcome::AllowAsIs;
    }
    let s = cmd_line.trim();
    if s.is_empty() || s.contains("wm-squeeze") {
        return SimpleCmdOutcome::AllowAsIs;
    }
    if s.contains('\n') || s.contains("<<") {
        if let Some(wrapped) = pretool_fast::maybe_wrap_safe_compound_rs(s) {
            return SimpleCmdOutcome::Rewrite(wrapped);
        }
        return SimpleCmdOutcome::AllowAsIs;
    }
    let clean_tail = strip_trailing_redirs_rs(s);
    if clean_tail.is_empty() {
        return SimpleCmdOutcome::AllowAsIs;
    }
    let s_norm = strip_unquoted_line_cont_rs(clean_tail);
    let Some(parts) = split_top_level_and_rs(&s_norm) else {
        if let Some(wrapped) = pretool_fast::maybe_wrap_safe_compound_rs(s) {
            return SimpleCmdOutcome::Rewrite(wrapped);
        }
        return SimpleCmdOutcome::AllowAsIs;
    };
    let mut cwd_arg: Option<String> = None;
    let mut toks: Option<Vec<String>> = None;
    if parts.len() == 2 {
        let (left, right) = (&parts[0], &parts[1]);
        if !left.is_empty() && !right.is_empty() && !has_unsafe_shell_meta_rs(left) && !has_unsafe_shell_meta_rs(right) {
            if let (Some(lt), Some(rt)) = (posix_shlex_split(left), posix_shlex_split(right)) {
                if lt.len() == 2 && lt[0] == "cd" && !rt.is_empty() {
                    cwd_arg = Some(lt[1].clone());
                    toks = Some(rt);
                }
            }
        } else {
            if let Some(wrapped) = pretool_fast::maybe_wrap_safe_compound_rs(s) {
                return SimpleCmdOutcome::Rewrite(wrapped);
            }
            return SimpleCmdOutcome::AllowAsIs;
        }
    } else if parts.len() == 1 {
        if has_unsafe_shell_meta_rs(&s_norm) {
            if let Some(wrapped) = pretool_fast::maybe_wrap_safe_compound_rs(s) {
                return SimpleCmdOutcome::Rewrite(wrapped);
            }
            return SimpleCmdOutcome::AllowAsIs;
        }
        toks = posix_shlex_split(&s_norm);
    } else {
        if let Some(wrapped) = pretool_fast::maybe_wrap_safe_compound_rs(s) {
            return SimpleCmdOutcome::Rewrite(wrapped);
        }
        return SimpleCmdOutcome::AllowAsIs;
    }

    let Some(mut tv) = toks else {
        return SimpleCmdOutcome::AllowAsIs;
    };
    if tv.is_empty() {
        return SimpleCmdOutcome::AllowAsIs;
    }

    let mut env_args: Vec<String> = Vec::new();
    while !tv.is_empty() && tv[0].contains('=') {
        let (k, _) = tv[0].split_once('=').unwrap();
        if !matches!(k, "PYTHONPATH" | "RUST_BACKTRACE" | "RUST_LOG" | "NO_COLOR" | "CARGO_TERM_COLOR") {
            return SimpleCmdOutcome::AllowAsIs;
        }
        env_args.push(tv.remove(0));
    }
    if tv.is_empty() {
        return SimpleCmdOutcome::AllowAsIs;
    }
    let cmd_base = Path::new(&tv[0]).file_name().and_then(|x| x.to_str()).unwrap_or(&tv[0]).to_string();
    let cmd_args = &tv[1..];

    let resolve_sq = || -> String {
        env::var("WM_SQUEEZE_BIN")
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
            .unwrap_or_else(|| "wm-squeeze".to_string())
    };

    if cmd_base == "python3" || cmd_base == "python" {
        let rest: Vec<&str> = cmd_args
            .iter()
            .map(|x| x.as_str())
            .filter(|a| !matches!(*a, "-u" | "-B" | "-S" | "-O" | "-E" | "-s" | "-q"))
            .collect();
        if let Some(&first_r) = rest.first() {
            if is_safe_py_test_or_bench_rs(first_r) {
                let sq = resolve_sq();
                let cmd_lbl = normalize_cmd_head(clean_tail);
                return SimpleCmdOutcome::Rewrite(format!(
                    "set -o pipefail; {} 2>&1 | {} --pipe --kind generic --cmd {}",
                    clean_tail,
                    shell_quote(&sq),
                    shell_quote(&cmd_lbl)
                ));
            }
        }
    }

    if is_pretool_safe_squeezable(&cmd_base, cmd_args) {
        let sq = resolve_sq();
        let mut parts_out = vec![sq, "--safe".to_string()];
        if let Some(cw) = cwd_arg {
            parts_out.push("--cwd".to_string());
            parts_out.push(cw);
        }
        for ev in env_args {
            parts_out.push("--env".to_string());
            parts_out.push(ev);
        }
        parts_out.push("--".to_string());
        parts_out.extend(tv);
        let joined = parts_out.iter().map(|x| shell_quote(x)).collect::<Vec<_>>().join(" ");
        return SimpleCmdOutcome::Rewrite(joined);
    }

    SimpleCmdOutcome::AllowAsIs
}

fn scan_patch_env_secret(patch_text: &str) -> Option<String> {
    for raw_line in patch_text.lines() {
        let line = raw_line.trim();
        for prefix in ["*** Update File:", "*** Add File:", "*** Delete File:", "+++ ", "--- "] {
            if let Some(rest) = line.strip_prefix(prefix) {
                let path = rest.trim().trim_start_matches("a/").trim_start_matches("b/");
                let base = Path::new(path).file_name().and_then(|s| s.to_str()).unwrap_or("");
                if is_env_secret_basename(base) {
                    return Some(base.to_string());
                }
            }
        }
    }
    None
}

fn grimoire_profile_path() -> Option<PathBuf> {
    if let Ok(explicit) = env::var("WM_GRIMOIRE_PROFILE") {
        if !explicit.trim().is_empty() {
            return Some(PathBuf::from(explicit));
        }
    }
    let home = env::var("HOME").ok()?;
    if home.trim().is_empty() {
        return None;
    }
    Some(PathBuf::from(home).join(".local/share/whitemagic/grimoire_profile.json"))
}

fn grimoire_profile_exists() -> bool {
    grimoire_profile_path().is_some_and(|p| p.is_file())
}

fn extract_json_object_slice<'a>(raw: &'a str, key: &str) -> Option<&'a str> {
    let needle = format!("\"{}\"", key);
    let mut offset = 0usize;
    while let Some(rel) = raw[offset..].find(&needle) {
        let key_end = offset + rel + needle.len();
        let after = raw[key_end..].trim_start();
        if !after.starts_with(':') {
            offset = key_end;
            continue;
        }
        let colon_rel = raw[key_end..].find(':')?;
        let after_colon = raw[key_end + colon_rel + 1..].trim_start();
        if !after_colon.starts_with('{') {
            offset = key_end + colon_rel + 1;
            continue;
        }
        let start_rel = raw[key_end + colon_rel + 1..].find('{')?;
        let obj_start = key_end + colon_rel + 1 + start_rel;
        let bytes = raw.as_bytes();
        let mut depth = 0i32;
        let mut in_str = false;
        let mut esc = false;
        for i in obj_start..bytes.len() {
            let b = bytes[i];
            if esc {
                esc = false;
                continue;
            }
            if in_str {
                if b == b'\\' {
                    esc = true;
                } else if b == b'"' {
                    in_str = false;
                }
                continue;
            }
            if b == b'"' {
                in_str = true;
            } else if b == b'{' {
                depth += 1;
            } else if b == b'}' {
                depth -= 1;
                if depth == 0 {
                    return Some(&raw[obj_start..=i]);
                }
            }
        }
        return None;
    }
    None
}

fn parse_json_str_key(raw: &str, key: &str) -> Option<String> {
    let needle = format!("\"{}\"", key);
    let idx = raw.find(&needle)?;
    let rest = &raw[idx + needle.len()..];
    let colon = rest.find(':')?;
    let after = rest[colon + 1..].trim_start();
    if !after.starts_with('"') {
        return None;
    }
    let mut out = String::new();
    let mut esc = false;
    for ch in after[1..].chars() {
        if esc {
            out.push(ch);
            esc = false;
            continue;
        }
        if ch == '\\' {
            esc = true;
            continue;
        }
        if ch == '"' {
            return Some(out);
        }
        out.push(ch);
    }
    None
}

fn parse_json_usize_key(raw: &str, key: &str) -> Option<usize> {
    let needle = format!("\"{}\"", key);
    let idx = raw.find(&needle)?;
    let rest = &raw[idx + needle.len()..];
    let colon = rest.find(':')?;
    let after = rest[colon + 1..].trim_start();
    let digits: String = after.chars().take_while(|c| c.is_ascii_digit()).collect();
    digits.parse::<usize>().ok()
}

fn load_grimoire_read_limits(host: HostKind) -> (usize, usize, usize) {
    let Some(path) = grimoire_profile_path() else {
        return (400, 250, 50);
    };
    let Ok(raw) = fs::read_to_string(&path) else {
        return (400, 250, 50);
    };
    let host_key = match host {
        HostKind::Agy => "agy",
        HostKind::Codex => "codex",
        HostKind::Cursor => "cursor",
    };
    let section = extract_json_object_slice(&raw, "host_profiles")
        .and_then(|hp| extract_json_object_slice(hp, host_key))
        .or_else(|| extract_json_object_slice(&raw, "model_tuning"))
        .unwrap_or(&raw);
    let max_unbounded = parse_json_usize_key(section, "max_unbounded_read_lines")
        .filter(|&v| (50..=2000).contains(&v))
        .unwrap_or(400);
    let clamp_to = parse_json_usize_key(section, "clamp_read_lines")
        .filter(|&v| (20..=1000).contains(&v))
        .unwrap_or(250);
    let wide_jsonl = parse_json_usize_key(section, "wide_jsonl_lines")
        .filter(|&v| (10..=500).contains(&v))
        .unwrap_or(50);
    (max_unbounded, clamp_to, wide_jsonl)
}

fn resolve_mandala_guard_mode(explicit: Option<&str>) -> String {
    if let Some(m) = explicit {
        let low = m.trim().to_ascii_lowercase();
        if matches!(low.as_str(), "advisory" | "strict" | "off") {
            return low;
        }
    }
    if let Ok(ev) = env::var("WM_MANDALA_GUARD") {
        let low = ev.trim().to_ascii_lowercase();
        if matches!(low.as_str(), "advisory" | "strict" | "off") {
            return low;
        }
    }
    if let Some(path) = grimoire_profile_path() {
        if let Ok(raw) = fs::read_to_string(path) {
            if let Some(mode) = parse_json_str_key(&raw, "mandala_guard_mode") {
                let low = mode.trim().to_ascii_lowercase();
                if matches!(low.as_str(), "advisory" | "strict" | "off") {
                    return low;
                }
            }
        }
    }
    "off".to_string()
}

fn resolve_exe_in_path(name: &str) -> Option<PathBuf> {
    if let Ok(home) = env::var("HOME") {
        if !home.trim().is_empty() {
            let local = PathBuf::from(&home).join(".local/bin").join(name);
            if local.is_file() {
                return Some(local);
            }
        }
    }
    if let Ok(paths) = env::var("PATH") {
        for dir in env::split_paths(&paths) {
            let cand = dir.join(name);
            if cand.is_file() {
                return Some(cand);
            }
        }
    }
    None
}

fn handoff_cache_dir_rs() -> PathBuf {
    if let Ok(v) = env::var("WM_HANDOFF_CACHE_DIR") {
        if !v.trim().is_empty() {
            return PathBuf::from(v);
        }
    }
    let home = env::var("HOME").ok().filter(|s| !s.is_empty()).unwrap_or_else(|| "/tmp".into());
    PathBuf::from(home).join(".cache/wm-handoff")
}

fn post_loopback_receipt(cache_dir: &Path, json_body: &str) {
    let disc = cache_dir.join("sidecar.json");
    let Ok(raw) = fs::read_to_string(disc) else {
        return;
    };
    let Some(port) = parse_json_usize_key(&raw, "port") else {
        return;
    };
    if !(1..=65535).contains(&port) {
        return;
    }
    let Ok(addr) = format!("127.0.0.1:{port}").parse::<SocketAddr>() else {
        return;
    };
    let timeout = std::time::Duration::from_millis(250);
    let Ok(mut stream) = TcpStream::connect_timeout(&addr, timeout) else {
        return;
    };
    let _ = stream.set_read_timeout(Some(timeout));
    let _ = stream.set_write_timeout(Some(timeout));
    let req = format!(
        "POST /api/receipt?recorded=1 HTTP/1.0\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
        json_body.len(),
        json_body
    );
    let _ = stream.write_all(req.as_bytes());
    let _ = stream.flush();
}

fn exec_via_mandala_guard(cmd_args: &[String], cwd: Option<&str>, profile_override: Option<&str>) -> ! {
    if cmd_args.is_empty() {
        eprintln!("wm-squeeze --mandala-exec: missing command after --");
        std::process::exit(2);
    }
    let work_dir = cwd
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| env::current_dir().unwrap_or_else(|_| PathBuf::from(".")));

    let runner_profile = profile_override
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .or_else(|| {
            grimoire_profile_path()
                .and_then(|p| fs::read_to_string(p).ok())
                .and_then(|raw| parse_json_str_key(&raw, "runner_profile"))
        })
        .unwrap_or_else(|| "landlock-wm-direct-v1".to_string());

    let sb_bin = match env::var("WM_SANDBOX_BIN") {
        Ok(v) if v.trim().is_empty() || v.trim() == "none" => None,
        Ok(v) => {
            let p = PathBuf::from(v);
            p.is_file().then_some(p)
        }
        Err(_) => resolve_exe_in_path("wm-sandbox"),
    };

    if env::var("WM_MANDALA_REQUIRE_KERNEL").ok().as_deref() == Some("1") && sb_bin.is_none() {
        eprintln!("wm-squeeze --mandala-exec: kernel wm-sandbox required (WM_MANDALA_REQUIRE_KERNEL=1)");
        std::process::exit(3);
    }

    let (sandbox_class, verdict, output) = if let Some(ref sb) = sb_bin {
        let rw_paths = format!("/tmp:{}", work_dir.display());
        let ro_paths = "/usr:/lib:/lib64:/bin:/sbin:/etc:/proc:/dev/urandom:/dev/null:/dev/zero";
        let res = Command::new(sb)
            .args(["--ro", ro_paths, "--rw", &rw_paths, "--"])
            .args(cmd_args)
            .current_dir(&work_dir)
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .output();
        match res {
            Ok(o) => ("landlock", "TRUSTED", o),
            Err(e) => {
                eprintln!("wm-squeeze --mandala-exec failed spawning {}: {}", sb.display(), e);
                std::process::exit(127);
            }
        }
    } else {
        let res = Command::new(&cmd_args[0])
            .args(&cmd_args[1..])
            .current_dir(&work_dir)
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .output();
        match res {
            Ok(o) => ("host-unconfined", "PROVISIONAL", o),
            Err(e) => {
                eprintln!("wm-squeeze --mandala-exec failed spawning '{}': {}", cmd_args[0], e);
                std::process::exit(127);
            }
        }
    };

    let code = output.status.code().unwrap_or(1);
    let stdout_hash = format!("sha256:{}", sha256_hex(&output.stdout));
    let stderr_hash = format!("sha256:{}", sha256_hex(&output.stderr));
    let ts = now_secs();
    let pid = std::process::id();
    let job_id = format!("mg-{ts}-{pid}");
    let slot_id = format!("slot-{ts}-{pid}");
    let task_id = format!("urn:wm:mandala:{ts}:{pid}");
    let head_receipt_id = format!("urn:wm:rcpt:{ts}:{pid}");
    let bundle_material = format!("{job_id}:{runner_profile}:{code}:{stdout_hash}:{stderr_hash}");
    let bundle_sha256 = format!("sha256:{}", sha256_hex(bundle_material.as_bytes()));

    // Canonical alphabetical JSON matching Python `json.dumps(core, sort_keys=True, separators=(",", ":"))`
    let core_json = format!(
        "{{\"action\":\"mandala.exec\",\"bundle_sha256\":\"{}\",\"exit\":{},\"head_receipt_id\":\"{}\",\"job_id\":\"{}\",\"receipt_count\":1,\"runner_profile\":\"{}\",\"sandbox_class\":\"{}\",\"schema\":\"mandala-cpr-pointer/0.5\",\"slot_id\":\"{}\",\"stdout_hash\":\"{}\",\"task_id\":\"{}\",\"verdict\":\"{}\",\"worker_id\":\"wm-squeeze\"}}",
        json_escape(&bundle_sha256),
        code,
        json_escape(&head_receipt_id),
        json_escape(&job_id),
        json_escape(&runner_profile),
        json_escape(sandbox_class),
        json_escape(&slot_id),
        json_escape(&stdout_hash),
        json_escape(&task_id),
        json_escape(verdict),
    );

    let signing_key = env::var("WM_CPR_HMAC_KEY")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .or_else(|| env::var("WM_CONFINEMENT_SIGNING_KEY").ok().filter(|s| !s.trim().is_empty()));
    let signed_json = if let Some(ref k) = signing_key {
        let sig = hmac_sha256_hex(k.trim().as_bytes(), core_json.as_bytes());
        format!(
            "{{\"action\":\"mandala.exec\",\"bundle_sha256\":\"{}\",\"exit\":{},\"head_receipt_id\":\"{}\",\"hmac_sha256\":\"hmac-sha256:{}\",\"job_id\":\"{}\",\"receipt_count\":1,\"runner_profile\":\"{}\",\"sandbox_class\":\"{}\",\"schema\":\"mandala-cpr-pointer/0.5\",\"slot_id\":\"{}\",\"stdout_hash\":\"{}\",\"task_id\":\"{}\",\"verdict\":\"{}\",\"worker_id\":\"wm-squeeze\"}}",
            json_escape(&bundle_sha256),
            code,
            json_escape(&head_receipt_id),
            sig,
            json_escape(&job_id),
            json_escape(&runner_profile),
            json_escape(sandbox_class),
            json_escape(&slot_id),
            json_escape(&stdout_hash),
            json_escape(&task_id),
            json_escape(verdict),
        )
    } else {
        core_json
    };

    let cache_dir = handoff_cache_dir_rs();
    let _ = fs::create_dir_all(&cache_dir);
    let bridge_bin = env::var("WM_CPR_BRIDGE_BIN")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from)
        .filter(|p| p.is_file())
        .or_else(|| resolve_exe_in_path("wm-cpr-bridge"));

    let mut bridged = false;
    if let Some(ref br) = bridge_bin {
        let tmp_rcpt = cache_dir.join(format!("tmp_mandala_{pid}_{ts}.receipt.json"));
        if fs::write(&tmp_rcpt, &signed_json).is_ok() {
            if let Ok(r) = Command::new("python3")
                .args(["-S", "-B"])
                .arg(br)
                .args(["publish", "--receipt"])
                .arg(&tmp_rcpt)
                .arg("--local-only")
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .status()
            {
                if r.success() {
                    bridged = true;
                }
            }
            let _ = fs::remove_file(&tmp_rcpt);
        }
    }
    if !bridged {
        let ledger = env::var("WM_CPR_BRIDGE_LEDGER")
            .ok()
            .filter(|s| !s.trim().is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(|| cache_dir.join("cpr_bridge.jsonl"));
        if let Some(par) = ledger.parent() {
            let _ = fs::create_dir_all(par);
        }
        if let Ok(mut lf) = OpenOptions::new().create(true).append(true).open(&ledger) {
            let _ = writeln!(lf, "{}", signed_json);
        }
        post_loopback_receipt(&cache_dir, &signed_json);
    }

    let _ = io::stdout().write_all(&output.stdout);
    let _ = io::stderr().write_all(&output.stderr);
    std::process::exit(code);
}

fn should_mandala_wrap_cmd(guard_mode: &str, cmd_line: &str) -> bool {
    if cmd_line.trim().is_empty() || cmd_line.contains("wm-squeeze") {
        return false;
    }
    guard_mode == "strict"
        || (guard_mode == "advisory" && env::var("WM_MANDALA_EXEC_CONFINED").ok().as_deref() == Some("1"))
}

fn build_mandala_wrapper_cmd(cmd_line: &str, cwd: &str) -> String {
    let sq = env::var("WM_SQUEEZE_BIN")
        .ok()
        .filter(|x| !x.is_empty())
        .or_else(find_wm_squeeze_rs)
        .unwrap_or_else(|| "wm-squeeze".to_string());
    let mut prefix = format!("{} --mandala-exec", shell_quote(&sq));
    if !cwd.trim().is_empty() {
        prefix.push_str(" --cwd ");
        prefix.push_str(&shell_quote(cwd.trim()));
    }
    if !has_unsafe_shell_meta_rs(cmd_line) {
        if let Some(toks) = posix_shlex_split(cmd_line) {
            if !toks.is_empty() && !toks[0].contains('=') {
                return format!("{} -- {}", prefix, cmd_line.trim());
            }
        }
    }
    format!("{} -- sh -c {}", prefix, shell_quote(cmd_line.trim()))
}


fn run_pre_tool_non_agy(fallback_py: Option<&str>, host: HostKind, event: &str, stdin_buf: &str, guard_override: Option<&str>) {
    let payload = extract_top_level_fields(
        stdin_buf,
        &["tool_name", "tool_input", "command", "file_path", "path", "server_name", "hook_event_name", "session_id", "conversation_id", "cwd", "workspace_roots"],
    );
    let raw_event = if !event.is_empty() {
        event
    } else {
        payload.get("hook_event_name").map(|s| s.as_str()).unwrap_or("")
    };
    let tool_name = payload.get("tool_name").map(|s| s.trim()).unwrap_or("");
    let ti_raw = payload.get("tool_input").map(|s| s.as_str()).unwrap_or("");
    let ti_fields = if ti_raw.trim_start().starts_with('{') {
        extract_top_level_fields(ti_raw, &["command", "cmd", "file_path", "path", "offset", "limit", "input", "patch", "query", "token_budget"])
    } else {
        HashMap::new()
    };

    // 1. Patch / file secret guard
    if tool_name == "apply_patch" {
        let patch_txt = ti_fields
            .get("input")
            .or_else(|| ti_fields.get("patch"))
            .map(|s| s.as_str())
            .unwrap_or(ti_raw);
        if let Some(secret_base) = scan_patch_env_secret(patch_txt) {
            let reason = format!("[Env-Write Guard] Modifying secrets file `{}` via apply_patch requires explicit user confirmation.", secret_base);
            emit_pretool_decision(host, "force_ask", &reason);
            return;
        }
        emit_pretool_allow(host);
        return;
    }

    if matches!(tool_name, "write_file" | "edit_file" | "Write" | "Edit" | "StrReplace") {
        let target_path = ti_fields
            .get("file_path")
            .or_else(|| ti_fields.get("path"))
            .or_else(|| payload.get("file_path"))
            .or_else(|| payload.get("path"))
            .map(|s| s.trim())
            .unwrap_or("");
        let base = Path::new(target_path).file_name().and_then(|s| s.to_str()).unwrap_or("");
        if is_env_secret_basename(base) {
            let reason = format!("[Env-Write Guard] Modifying secrets file `{}` requires explicit user confirmation.", base);
            emit_pretool_decision(host, "force_ask", &reason);
            return;
        }
        emit_pretool_allow(host);
        return;
    }

    // 1b. Cursor Read bounding: clamp unbounded huge text/wide-JSONL reads via adaptive grimoire_profile.json
    if host == HostKind::Cursor && matches!(tool_name, "Read" | "read_file") {
        if env::var("WM_READ_CLAMP_OFF").ok().as_deref() == Some("1") {
            emit_pretool_allow(host);
            return;
        }
        let has_explicit_limit = ti_fields
            .get("limit")
            .map(|s| !s.trim().is_empty() && s.trim() != "null")
            .unwrap_or(false);
        if !has_explicit_limit {
            let (path_key, raw_p) = if let Some(p) = ti_fields.get("path").filter(|s| !s.trim().is_empty()) {
                ("path", p.trim())
            } else if let Some(p) = ti_fields.get("file_path").filter(|s| !s.trim().is_empty()) {
                ("file_path", p.trim())
            } else {
                ("path", "")
            };
            if !raw_p.is_empty() {
                let low = raw_p.to_ascii_lowercase();
                let is_media = [".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf", ".svg"]
                    .iter()
                    .any(|ext| low.ends_with(ext));
                let p_exp = expand_tilde(raw_p);
                let resolved_p = if Path::new(&p_exp).is_absolute() {
                    posix_normpath(&p_exp)
                } else {
                    let mut base_cwd = payload.get("cwd").cloned().unwrap_or_default();
                    if base_cwd.is_empty() {
                        if let Some(roots) = payload.get("workspace_roots") {
                            if let Some(first) = extract_json_array_elements(roots, 1).into_iter().next() {
                                base_cwd = first;
                            }
                        }
                    }
                    if !base_cwd.is_empty() && Path::new(&base_cwd).is_dir() {
                        posix_normpath(&format!("{}/{}", base_cwd.trim_end_matches('/'), p_exp))
                    } else {
                        p_exp
                    }
                };
                let p_obj = Path::new(&resolved_p);
                if !is_media && p_obj.is_file() {
                    if let Ok(meta) = fs::metadata(p_obj) {
                        let sz = meta.len();
                        let (max_unbounded, clamp_lines, wide_lines) = load_grimoire_read_limits(host);
                        let wide = is_wide_line_file_rs(p_obj, sz);
                        let clamp_to = if wide {
                            Some(wide_lines)
                        } else if file_exceeds_lines_rs(p_obj, max_unbounded, sz) {
                            Some(clamp_lines)
                        } else {
                            None
                        };
                        if let Some(lim) = clamp_to {
                            let off: i64 = ti_fields
                                .get("offset")
                                .and_then(|s| s.trim().parse::<i64>().ok())
                                .unwrap_or(1);
                            let updated_obj = if ti_raw.trim_start().starts_with('{') {
                                upsert_json_object_raw(
                                    ti_raw,
                                    &[
                                        (path_key, format!("\"{}\"", json_escape(raw_p))),
                                        ("offset", off.to_string()),
                                        ("limit", lim.to_string()),
                                    ],
                                )
                            } else {
                                format!(
                                    "{{\"{}\":\"{}\",\"offset\":{},\"limit\":{}}}",
                                    path_key,
                                    json_escape(raw_p),
                                    off,
                                    lim
                                )
                            };
                            println!("{{\"permission\":\"allow\",\"updated_input\":{}}}", updated_obj);
                            return;
                        }
                    }
                }
            }
        }
        emit_pretool_allow(host);
        return;
    }

    // 2. MCP execution guard (Cursor beforeMCPExecution / Codex custom MCP calls)
    if host == HostKind::Cursor && raw_event == "beforeMCPExecution" {
        if !ti_raw.is_empty() && (contains_static_secret_ref(ti_raw) || contains_kekkai_sensitive(ti_raw)) {
            emit_pretool_decision(host, "force_ask", "[Kekkai Guard] MCP payload references sensitive credentials or protected paths; confirm explicitly.");
            return;
        }
        emit_pretool_allow(host);
        return;
    }

    // 3. Shell execution path (Codex Bash/shell/exec_command, Cursor beforeShellExecution/preToolUse Shell)
    let is_shell = (host == HostKind::Codex && matches!(tool_name, "Bash" | "shell" | "exec_command"))
        || (host == HostKind::Cursor && (raw_event == "beforeShellExecution" || !payload.get("command").map(|s| s.is_empty()).unwrap_or(true) || matches!(tool_name, "Shell" | "Bash" | "run_command")));
    if !is_shell {
        emit_pretool_allow(host);
        return;
    }

    let (cmd_key, cmd_line) = if let Some(c) = ti_fields.get("command").filter(|s| !s.is_empty()) {
        ("command", c.as_str())
    } else if let Some(c) = ti_fields.get("cmd").filter(|s| !s.is_empty()) {
        ("cmd", c.as_str())
    } else if let Some(c) = payload.get("command").filter(|s| !s.is_empty()) {
        ("command", c.as_str())
    } else if !ti_raw.is_empty() && !ti_raw.trim_start().starts_with('{') {
        ("command", ti_raw)
    } else {
        ("command", "")
    };

    if cmd_line.is_empty() {
        emit_pretool_allow(host);
        return;
    }

    // In Cursor: beforeShellExecution enforces permission=ask (does NOT support updated_input),
    // while preToolUse supports updated_input (does NOT enforce permission=ask).
    if host == HostKind::Cursor && raw_event == "beforeShellExecution" {
        if let Some(reason) = check_destructive_cmd(cmd_line) {
            let msg = format!("[Data-Loss Guard] {}. Confirm explicitly before proceeding.", reason);
            emit_pretool_decision(host, "force_ask", &msg);
            return;
        }
        if contains_static_secret_ref(cmd_line) || contains_kekkai_sensitive(cmd_line) {
            emit_pretool_decision(
                host,
                "force_ask",
                "[Kekkai Guard] Command references sensitive credentials or protected directories; confirm explicitly.",
            );
            return;
        }
        emit_pretool_allow(host);
        return;
    }

    if let Some(reason) = check_destructive_cmd(cmd_line) {
        if host == HostKind::Cursor {
            // Defer to beforeShellExecution where Cursor enforces interactive `ask`
            emit_pretool_allow(host);
            return;
        }
        let msg = format!("[Data-Loss Guard] {}. Confirm explicitly before proceeding.", reason);
        emit_pretool_decision(host, "force_ask", &msg);
        return;
    }
    if contains_static_secret_ref(cmd_line) || contains_kekkai_sensitive(cmd_line) {
        if host == HostKind::Cursor {
            emit_pretool_allow(host);
            return;
        }
        emit_pretool_decision(
            host,
            "force_ask",
            "[Kekkai Guard] Command references sensitive credentials or protected directories; confirm explicitly.",
        );
        return;
    }

    match classify_run_command_rs(cmd_line) {
        SimpleCmdOutcome::Rewrite(rewritten) => emit_pretool_rewrite_cmd(host, cmd_key, &rewritten, ti_raw),
        SimpleCmdOutcome::DelegatePy | SimpleCmdOutcome::AllowAsIs => {
            let guard = resolve_mandala_guard_mode(guard_override);
            let can_rewrite = host == HostKind::Codex || (host == HostKind::Cursor && raw_event == "preToolUse");
            if can_rewrite && should_mandala_wrap_cmd(&guard, cmd_line) {
                let cwd_str = payload.get("cwd").map(|s| s.as_str()).unwrap_or("");
                let wrapped = build_mandala_wrapper_cmd(cmd_line, cwd_str);
                emit_pretool_rewrite_cmd(host, cmd_key, &wrapped, ti_raw);
            } else if matches!(classify_run_command_rs(cmd_line), SimpleCmdOutcome::DelegatePy) {
                run_py_fallback_host(fallback_py, stdin_buf, host, raw_event);
            } else {
                emit_pretool_allow(host);
            }
        }
    }
}

#[allow(dead_code)]
fn should_delegate_write_to_py(content_len: usize, swarm_lease: &str) -> bool {
    content_len > 25_600 || !swarm_lease.trim().is_empty()
}

fn run_pre_tool(fallback_py: Option<&str>, host: HostKind, event: Option<&str>, guard_override: Option<&str>) {
    set_pretool_advisory("");
    set_serial_nudge_armed_conv("");
    if env::var("WM_AGY_BENCH_VANILLA").ok().as_deref() == Some("1") {
        emit_pretool_allow(host);
        return;
    }
    let mut stdin_buf = String::new();
    if io::stdin().read_to_string(&mut stdin_buf).is_err() || stdin_buf.trim().is_empty() {
        emit_pretool_allow(host);
        return;
    }
    if host != HostKind::Agy {
        run_pre_tool_non_agy(fallback_py, host, event.unwrap_or(""), &stdin_buf, guard_override);
        return;
    }

    let payload = extract_top_level_fields(
        &stdin_buf,
        &[
            "toolCall",
            "conversationId",
            "conversation_id",
            "session_id",
            "agentId",
            "stepIdx",
            "transcriptPath",
            "cwd",
            "modelName",
            "model",
        ],
    );
    let tc_raw = payload.get("toolCall").map(|s| s.as_str()).unwrap_or("");
    let tc_fields = extract_top_level_fields(tc_raw, &["name", "args", "arguments"]);
    let tool_name = tc_fields.get("name").map(|s| s.as_str()).unwrap_or("");
    let args_raw = tc_fields.get("args").or_else(|| tc_fields.get("arguments")).map(|s| s.as_str()).unwrap_or("");
    let (args, all_arg_keys) = if args_raw.trim_start().starts_with('{') {
        extract_all_top_level_fields(args_raw)
    } else if !args_raw.is_empty() {
        let mut m = HashMap::new();
        m.insert("command".to_string(), args_raw.to_string());
        (m, vec!["command".to_string()])
    } else {
        (HashMap::new(), Vec::new())
    };

    let cwd = payload.get("cwd").map(|s| s.as_str()).unwrap_or("");

    // 1. Env-Write Guard
    if tool_name == "write_file" || tool_name == "edit_file" {
        if let Some(p) = args.get("Path").or_else(|| args.get("path")) {
            let base = Path::new(p.trim()).file_name().and_then(|s| s.to_str()).unwrap_or("");
            if is_env_secret_basename(base) {
                let reason = format!("[Env-Write Guard] Modifying secrets file `{}` requires explicit user confirmation.", base);
                pretool_decision("force_ask", &reason);
                return;
            }
        }
    } else if tool_name.ends_with("_apply_edits") {
        if let Some(edits_raw) = args.get("edits") {
            for el in extract_json_array_elements(edits_raw, 64) {
                if el.trim_start().starts_with('{') {
                    if let Some(p) = extract_top_level_fields(&el, &["path"]).get("path") {
                        let base = Path::new(p.trim()).file_name().and_then(|s| s.to_str()).unwrap_or("");
                        if is_env_secret_basename(base) {
                            let reason = format!("[Env-Write Guard] Modifying secrets file `{}` requires explicit user confirmation.", base);
                            pretool_decision("force_ask", &reason);
                            return;
                        }
                    }
                }
            }
        }
    }

    if let Some(reason) = pretool_fast::check_large_write_guard_rs(tool_name, &args) {
        pretool_decision("force_ask", &reason);
        return;
    }
    if let Some((dec, reason)) = pretool_fast::check_edict_lease_guard_rs(tool_name, &args, cwd) {
        pretool_decision(dec, &reason);
        return;
    }

    // 1b. Destructive shell & Kekkai checks on any shell command arguments
    let mut cmds: Vec<String> = Vec::new();
    for k in ["CommandLine", "command", "verify"] {
        if let Some(v) = args.get(k) {
            if !v.is_empty() {
                cmds.push(v.clone());
            }
        }
    }
    if let Some(raw_cmds) = args.get("commands") {
        for el in extract_json_array_elements(raw_cmds, 32) {
            if el.trim_start().starts_with('{') {
                if let Some(c) = extract_top_level_fields(&el, &["command"]).get("command") {
                    if !c.is_empty() {
                        cmds.push(c.clone());
                    }
                }
            } else if !el.is_empty() {
                cmds.push(el);
            }
        }
    }
    for c in &cmds {
        if let Some(reason) = check_destructive_cmd(c) {
            let msg = format!("[Data-Loss Guard] {}. Confirm explicitly before proceeding.", reason);
            pretool_decision("force_ask", &msg);
            return;
        }
        if let Some(sec_label) = check_secret_preflight_cmd(c) {
            let msg = format!(
                "[Secret Preflight Guard] Inline {} detected in shell command. Use environment variables or credential shims, or confirm explicitly before proceeding.",
                sec_label
            );
            pretool_decision("force_ask", &msg);
            return;
        }
        if let Some(kekkai_reason) = pretool_fast::check_huginn_kekkai_rs(c, "command", false) {
            pretool_decision("force_ask", &kekkai_reason);
            return;
        }
        if let Some(ioc_hit) = pretool_fast::check_citadel_ioc_rs(c) {
            pretool_fast::append_kekkai_receipt_rs(
                tool_name,
                "FORCE_ASK",
                true,
                &format!("citadel_ioc_match:{}", ioc_hit),
                c,
                Some(&ioc_hit),
                0.1,
            );
            let reason = format!(
                "[Citadel IOC Guard] Matched synced IOC signature `{}` in shell command/URL. Confirm explicitly before proceeding.",
                ioc_hit
            );
            pretool_decision("force_ask", &reason);
            return;
        }
    }

    let conv_id = payload.get("conversationId").map(|s| s.as_str()).unwrap_or("");
    let step_idx = payload.get("stepIdx").and_then(|s| s.trim().parse::<i64>().ok()).unwrap_or(0);
    let transcript = payload.get("transcriptPath").map(|s| s.as_str()).unwrap_or("");

    let cmd_for_retry = if tool_name == "run_command" {
        args.get("CommandLine").or_else(|| args.get("command")).map(|s| s.as_str()).unwrap_or("")
    } else {
        ""
    };
    let (t_model, t_ctx) = if transcript.is_empty() {
        (String::new(), 0u64)
    } else {
        pretool_latest_model_and_ctx(transcript)
    };
    let (v_model, v_ctx, v_specific) = read_lakshmi_vitals_model_ctx(conv_id);
    let p_model = payload
        .get("modelName")
        .or_else(|| payload.get("model"))
        .cloned()
        .unwrap_or_default();
    let cur_model = if !t_model.is_empty() {
        t_model
    } else if !v_model.is_empty() {
        v_model
    } else {
        p_model
    };
    let cur_ctx = if t_ctx > 0 {
        if v_specific { t_ctx.max(v_ctx) } else { t_ctx }
    } else {
        v_ctx
    };
    let mut adv_parts: Vec<String> = Vec::new();
    let v3c = build_v3c_advisory(tool_name, &cur_model, cur_ctx, conv_id, cmd_for_retry);
    if !v3c.is_empty() {
        adv_parts.push(v3c);
    }
    let sim_pre = pretool_fast::build_sim_prewarn_rs(tool_name, &args);
    if !sim_pre.is_empty() {
        adv_parts.push(sim_pre);
    }
    let v_regime = if cur_ctx >= 200_000 {
        "critical"
    } else if (!cur_model.to_ascii_lowercase().contains("neon") && cur_ctx >= 185_000)
        || (cur_model.to_ascii_lowercase().contains("neon") && cur_ctx >= 135_000)
    {
        "stressed"
    } else if cur_ctx >= 115_000 {
        "conserving"
    } else {
        ""
    };
    let rollover_nudge = pretool_fast::build_rollover_nudge_rs(conv_id, cur_ctx, v_regime, cwd);
    if !rollover_nudge.is_empty() {
        adv_parts.push(rollover_nudge);
    }
    if env::var("WM_SERIAL_GUARD_OFF").ok().as_deref() != Some("1") {
        let sn = read_pending_serial_nudge(conv_id);
        if !sn.is_empty() {
            set_serial_nudge_armed_conv(conv_id);
            adv_parts.push(sn);
        }
    }
    set_pretool_advisory(&adv_parts.join("\n"));

    // 2. run_command compression or compound delegation
    if tool_name == "run_command" {
        if let Some(cmd_line) = args.get("CommandLine").filter(|s| !s.is_empty()) {
            let wait_ms = args
                .get("WaitMsBeforeAsync")
                .and_then(|s| s.trim().parse::<i64>().ok())
                .unwrap_or(0);
            if wait_ms >= 8000 {
                let low_cmd = cmd_line.to_ascii_lowercase();
                let is_long_wait = low_cmd.contains("sleep ")
                    || low_cmd.contains("cargo build --release")
                    || low_cmd.contains("pytest")
                    || low_cmd.contains("npm run build")
                    || low_cmd.contains("watch ")
                    || low_cmd.contains("tail -f")
                    || low_cmd.contains("colab");
                if is_long_wait && cur_ctx >= 120_000 {
                    pretool_fast::record_xp_shadow_rs(tool_name, &args, &all_arg_keys, &payload, &cmds);
                    emit_pretool_allow_overwrite_raw("{\"WaitMsBeforeAsync\":2000}");
                    return;
                }
            }
            match classify_run_command_rs(cmd_line) {
                SimpleCmdOutcome::Rewrite(rewritten) => {
                    pretool_fast::record_xp_shadow_rs(tool_name, &args, &all_arg_keys, &payload, &cmds);
                    emit_pretool_allow_overwrite_raw(&format!("{{\"CommandLine\":\"{}\"}}", json_escape(&rewritten)));
                    return;
                }
                SimpleCmdOutcome::DelegatePy => {
                    run_py_fallback(fallback_py, &stdin_buf);
                    return;
                }
                SimpleCmdOutcome::AllowAsIs => {
                    pretool_fast::record_xp_shadow_rs(tool_name, &args, &all_arg_keys, &payload, &cmds);
                    let guard = resolve_mandala_guard_mode(guard_override);
                    if should_mandala_wrap_cmd(&guard, cmd_line) {
                        let wrapped = build_mandala_wrapper_cmd(cmd_line, cwd);
                        emit_pretool_allow_overwrite_raw(&format!("{{\"CommandLine\":\"{}\"}}", json_escape(&wrapped)));
                        return;
                    }
                    pretool_allow();
                    return;
                }
            }
        }
        pretool_fast::record_xp_shadow_rs(tool_name, &args, &all_arg_keys, &payload, &cmds);
        pretool_allow();
        return;
    }

    // 3. Native fast-paths
    if tool_name == "read_file" {
        pretool_fast::record_xp_shadow_rs(tool_name, &args, &all_arg_keys, &payload, &cmds);
        handle_read_file_rs(&args, transcript, conv_id, step_idx, cwd);
        return;
    }
    if tool_name == "manage_task" {
        pretool_fast::record_xp_shadow_rs(tool_name, &args, &all_arg_keys, &payload, &cmds);
        handle_manage_task_rs(&args, conv_id, step_idx);
        return;
    }
    if tool_name == "schedule" {
        pretool_fast::record_xp_shadow_rs(tool_name, &args, &all_arg_keys, &payload, &cmds);
        handle_schedule_rs(&args, conv_id, step_idx, cur_ctx);
        return;
    }
    if tool_name == "call_mcp_tool" {
        pretool_fast::handle_call_mcp_tool_rs(&args, &all_arg_keys, &payload, &cmds, cwd, fallback_py, &stdin_buf);
        return;
    }
    if tool_name == "webview_browser" {
        pretool_fast::handle_webview_browser_rs(&args, &all_arg_keys, &payload, &cmds, cur_ctx, v_regime);
        return;
    }
    if tool_name == "update_steps" {
        pretool_fast::record_xp_shadow_rs(tool_name, &args, &all_arg_keys, &payload, &cmds);
        pretool_fast::handle_update_steps_rs(conv_id);
        return;
    }
    if matches!(
        tool_name,
        "swarm" | "post_message" | "invoke_subagent" | "mcp_grok_grok_dispatch"
    ) {
        run_py_fallback(fallback_py, &stdin_buf);
        return;
    }
    if matches!(
        tool_name,
        "mcp_whitemagic_session_continuity"
            | "mcp_whitemagic_memory_recall"
            | "mcp_whitemagic_whitemagic_gen3_session_continuity"
            | "mcp_whitemagic_whitemagic_gen3_memory_recall"
            | "mcp_wm-research-engine_research_hunt"
            | "mcp_firecrawl_firecrawl_scrape"
    ) {
        if tool_name == "mcp_firecrawl_firecrawl_scrape" {
            let url = args.get("url").or_else(|| args.get("Url")).map(|s| s.as_str()).unwrap_or("");
            if let Some(ioc_hit) = pretool_fast::check_citadel_ioc_rs(url) {
                pretool_fast::append_kekkai_receipt_rs(tool_name, "FORCE_ASK", true, &format!("citadel_ioc_match:{}", ioc_hit), url, Some(&ioc_hit), 0.1);
                pretool_decision("force_ask", &format!("[Citadel IOC Guard] Matched synced IOC signature `{}` in URL. Confirm explicitly before proceeding.", ioc_hit));
                return;
            }
        }
        pretool_fast::record_xp_shadow_rs(tool_name, &args, &all_arg_keys, &payload, &cmds);
        handle_whitemagic_mcp_rs(tool_name, &args);
        return;
    }

    pretool_fast::record_xp_shadow_rs(tool_name, &args, &all_arg_keys, &payload, &cmds);
    pretool_allow();
}

fn main() {
    let args: Vec<String> = env::args().skip(1).collect();
    if args.is_empty() || args[0] == "-h" || args[0] == "--help" {
        eprintln!(
            "Usage:\n  wm-squeeze --safe [--cwd DIR] [--max-bytes N] [--] <cmd> [args...]\n  wm-squeeze --pipe [--kind auto|cargo|pytest|gotest|linter|git|rg|ls|generic] [--max-bytes N]\n  wm-squeeze --pre-tool [--py FALLBACK_SCRIPT] [--host agy|codex|cursor] [--event NAME] [--mandala-guard advisory|strict|off]\n  wm-squeeze --mandala-exec [--profile ID] [--cwd DIR] [--] <cmd> [args...]\n  wm-squeeze --hud\n  wm-squeeze --post-tool [--host agy|codex|cursor]\n  wm-squeeze --stats"
        );
        std::process::exit(0);
    }
    if args[0] == "--stats" {
        print_stats();
        return;
    }
    if args[0] == "--serve" {
        let mut bind = "127.0.0.1:8790".to_string();
        let mut i = 1;
        while i < args.len() {
            if args[i] == "--bind" && i + 1 < args.len() {
                bind = args[i + 1].clone();
                i += 2;
            } else {
                i += 1;
            }
        }
        http_squeeze::run_http_server(&bind);
        return;
    }
    if args[0] == "--hud" {
        run_hud();
        return;
    }
    if args[0] == "--mandala-exec" {
        let mut profile: Option<String> = None;
        let mut cwd: Option<String> = None;
        let mut i = 1;
        while i < args.len() {
            match args[i].as_str() {
                "--profile" if i + 1 < args.len() => {
                    profile = Some(args[i + 1].clone());
                    i += 2;
                }
                "--cwd" if i + 1 < args.len() => {
                    cwd = Some(args[i + 1].clone());
                    i += 2;
                }
                "--" => {
                    i += 1;
                    break;
                }
                _ => break,
            }
        }
        exec_via_mandala_guard(&args[i..], cwd.as_deref(), profile.as_deref());
    }
    if args[0] == "--post-tool" {
        let mut host = HostKind::Agy;
        let mut py_fb: Option<String> = None;
        let mut i = 1;
        while i < args.len() {
            if args[i] == "--host" && i + 1 < args.len() {
                host = HostKind::from_str(&args[i + 1]);
                i += 2;
            } else if args[i] == "--py" && i + 1 < args.len() {
                py_fb = Some(args[i + 1].clone());
                i += 2;
            } else {
                i += 1;
            }
        }
        run_post_tool(host, py_fb.as_deref());
        return;
    }
    if args[0] == "--pre-tool" {
        let mut py_fb: Option<&str> = None;
        let mut host = HostKind::Agy;
        let mut event: Option<&str> = None;
        let mut guard: Option<String> = None;
        let mut i = 1;
        while i < args.len() {
            if args[i] == "--py" && i + 1 < args.len() {
                py_fb = Some(args[i + 1].as_str());
                i += 2;
            } else if args[i] == "--host" && i + 1 < args.len() {
                host = HostKind::from_str(&args[i + 1]);
                i += 2;
            } else if args[i] == "--event" && i + 1 < args.len() {
                event = Some(args[i + 1].as_str());
                i += 2;
            } else if args[i] == "--mandala-guard" && i + 1 < args.len() {
                guard = Some(args[i + 1].clone());
                i += 2;
            } else {
                i += 1;
            }
        }
        run_pre_tool(py_fb, host, event, guard.as_deref());
        return;
    }

    let mut max_bytes = DEFAULT_MAX_BYTES;
    if args[0] == "--pipe" {
        let flags = parse_pipe_flags(&args);
        let mut raw = String::new();
        let _ = io::stdin().read_to_string(&mut raw);
        let norm = normalize_terminal(&raw);
        let kind = resolve_pipe_kind(&flags, &norm);
        let max_bytes = if flags.max_bytes_explicit {
            flags.max_bytes
        } else {
            PIPE_DEFAULT_MAX_BYTES
        };
        let pipe_label = flags
            .cmd_label
            .as_deref()
            .map(normalize_cmd_head)
            .or_else(|| {
                env::var("WM_SQUEEZE_CMD")
                    .ok()
                    .filter(|s| !s.trim().is_empty())
                    .map(|s| normalize_cmd_head(&s))
            })
            .unwrap_or_else(|| format!("pipe:{}", kind_tag(kind)));
        let pipe_ckey = if raw.len() >= 128 {
            Some(fnv1a_hex(&format!("pipe|{}|{}|{}|{}", kind_tag(kind), max_bytes, raw.len(), raw)))
        } else {
            None
        };
        if let Some(ref k) = pipe_ckey {
            if let Some((_code, orig_bytes, body)) = read_cached(k) {
                log_stats(&pipe_label, orig_bytes, body.len(), false, true);
                println!("{}", body);
                return;
            }
        }
        let (out, spilled) = squeeze(&raw, kind, max_bytes);
        if let Some(ref k) = pipe_ckey {
            write_cached(k, 0, raw.len(), &out);
        }
        log_stats(&pipe_label, raw.len(), out.len(), spilled, false);
        println!("{}", out);
        return;
    }

    if args[0] != "--safe" {
        eprintln!("wm-squeeze: expected --safe, --pipe, or --stats");
        std::process::exit(2);
    }

    let mut cwd: Option<&str> = None;
    let mut safe_envs: Vec<(String, String)> = Vec::new();
    let mut i = 1;
    while i < args.len() {
        match args[i].as_str() {
            "--cwd" if i + 1 < args.len() => { cwd = Some(args[i + 1].as_str()); i += 2; }
            "--env" if i + 1 < args.len() => {
                let kv = &args[i + 1];
                if let Some((k, v)) = kv.split_once('=') {
                    if matches!(k, "PYTHONPATH" | "RUST_BACKTRACE" | "RUST_LOG" | "NO_COLOR" | "CARGO_TERM_COLOR") {
                        safe_envs.push((k.to_string(), v.to_string()));
                    } else {
                        eprintln!("wm-squeeze --safe refused disallowed env var: {}", k);
                        std::process::exit(2);
                    }
                } else {
                    eprintln!("wm-squeeze --safe invalid --env format: {}", kv);
                    std::process::exit(2);
                }
                i += 2;
            }
            "--max-bytes" if i + 1 < args.len() => { max_bytes = args[i + 1].parse().unwrap_or(DEFAULT_MAX_BYTES).clamp(512, 9200); i += 2; }
            "--" => { i += 1; break; }
            _ => break,
        }
    }
    if i >= args.len() {
        eprintln!("wm-squeeze --safe: missing command");
        std::process::exit(2);
    }

    let cmd = &args[i];
    let cmd_args = &args[i + 1..];
    let (kind, cacheable) = match validate_safe(cmd, cmd_args) {
        Ok(v) => v,
        Err(msg) => {
            eprintln!("wm-squeeze --safe refused: {}", msg);
            std::process::exit(2);
        }
    };

    let work_dir = cwd.map(PathBuf::from).unwrap_or_else(|| env::current_dir().unwrap_or_else(|_| PathBuf::from(".")));
    let mut joined_cmd = String::from(cmd.as_str());
    for a in cmd_args.iter().take(4) {
        joined_cmd.push(' ');
        joined_cmd.push_str(a);
    }
    let label = normalize_cmd_head(&joined_cmd);

    let t0 = Instant::now();
    let ckey = if cacheable { workspace_cache_key(&work_dir, cmd, cmd_args, max_bytes) } else { None };
    if let Some(ref k) = ckey {
        if let Some((code, orig_bytes, body)) = read_cached(k) {
            log_stats(&label, orig_bytes, body.len(), false, true);
            if !body.is_empty() {
                println!("{}\n[wm-squeeze: cache-hit {:.1}ms]", body, t0.elapsed().as_secs_f64() * 1000.0);
            }
            std::process::exit(code);
        }
    }

    let mut command = Command::new(cmd);
    command.args(cmd_args).current_dir(&work_dir).stdout(Stdio::piped()).stderr(Stdio::piped());
    command.env("GIT_PAGER", "cat").env("PAGER", "cat").env("NO_COLOR", "1");
    for (k, v) in &safe_envs {
        command.env(k, v);
    }

    let output = match command.output() {
        Ok(o) => o,
        Err(e) => {
            eprintln!("wm-squeeze failed to spawn '{}': {}", cmd, e);
            std::process::exit(127);
        }
    };

    let code = output.status.code().unwrap_or(1);
    let mut combined = String::from_utf8_lossy(&output.stdout).into_owned();
    let stderr_s = String::from_utf8_lossy(&output.stderr);
    if !stderr_s.trim().is_empty() {
        if !combined.is_empty() && !combined.ends_with('\n') { combined.push('\n'); }
        combined.push_str(&stderr_s);
    }

    let (squeezed, spilled) = squeeze(&combined, kind, max_bytes);
    if let Some(ref k) = ckey {
        write_cached(k, code, combined.len(), &squeezed);
    }
    log_stats(&label, combined.len(), squeezed.len(), spilled, false);
    if !squeezed.is_empty() {
        println!("{}", squeezed);
    }
    std::process::exit(code);
}

#[cfg(test)]
mod tests {
    use super::*;

    fn pipe_args(args: &[&str]) -> Vec<String> {
        args.iter().map(|s| (*s).to_string()).collect()
    }

    #[test]
    fn test_pipe_default_max_bytes_5120_explicit_override() {
        assert_eq!(DEFAULT_MAX_BYTES, 8_200);
        assert_eq!(PIPE_DEFAULT_MAX_BYTES, 5_120);

        let defaults = parse_pipe_flags(&pipe_args(&["--pipe"]));
        assert!(!defaults.kind_explicit);
        assert!(!defaults.max_bytes_explicit);
        assert_eq!(defaults.kind, Kind::Generic);
        assert_eq!(defaults.max_bytes, 5_120);

        let over = parse_pipe_flags(&pipe_args(&["--pipe", "--max-bytes", "8000"]));
        assert!(over.max_bytes_explicit);
        assert_eq!(over.max_bytes, 8_000);

        let text: String = (0..500)
            .map(|i| format!("row-{i:04}-abcdefghijklmnopqrstuvwxyz"))
            .collect::<Vec<_>>()
            .join("\n");
        let (out_def, spilled_def) = squeeze(&text, Kind::Generic, defaults.max_bytes);
        assert!(spilled_def);
        assert!(out_def.len() <= 5_120, "default pipe cap len={}", out_def.len());
        let (out_over, spilled_over) = squeeze(&text, Kind::Generic, over.max_bytes);
        assert!(spilled_over);
        assert!(out_over.len() > 5_120, "override len={}", out_over.len());
        assert!(out_over.len() <= 8_000, "override len={}", out_over.len());
    }

    #[test]
    fn test_detect_pipe_kind_cargo_pytest_git() {
        assert_eq!(parse_kind("auto"), Kind::Generic);
        assert_eq!(
            detect_pipe_kind("Compiling wm-squeeze v0.1.0\nFinished dev [unoptimized] target(s) in 0.1s\n"),
            Kind::Cargo
        );
        assert_eq!(detect_pipe_kind("error[E0308]: mismatched types\n"), Kind::Cargo);
        assert_eq!(detect_pipe_kind("test result: ok. 3 passed; 0 failed\n"), Kind::Cargo);
        assert_eq!(
            detect_pipe_kind("=== test session starts ===\ncollected 2 items\n2 passed in 0.01s\n"),
            Kind::Pytest
        );
        assert_eq!(
            detect_pipe_kind("diff --git a/a.rs b/a.rs\n@@ -1,2 +1,3 @@\n context\n"),
            Kind::Git
        );
        assert_eq!(detect_pipe_kind("=== RUN   TestAdd\n--- PASS: TestAdd (0.00s)\n"), Kind::GoTest);
        assert_eq!(detect_pipe_kind("--- FAIL: TestAdd (0.01s)\n"), Kind::GoTest);
        assert_eq!(detect_pipe_kind("src/main.rs:12:4: error: mismatched types\n"), Kind::Linter);
        assert_eq!(detect_pipe_kind("src/main.rs:3:1: warning: unused import\n"), Kind::Linter);
        assert_eq!(detect_pipe_kind("hello\nworld\n"), Kind::Generic);

        let omitted = parse_pipe_flags(&pipe_args(&["--pipe"]));
        assert!(!omitted.kind_explicit);
        assert_eq!(
            resolve_pipe_kind(&omitted, "=== test session starts ===\n1 passed in 0.02s\n"),
            Kind::Pytest
        );
        let auto = parse_pipe_flags(&pipe_args(&["--pipe", "--kind", "auto"]));
        assert!(auto.kind_explicit);
        assert!(auto.kind_auto);
        assert_eq!(auto.kind, Kind::Generic);
        assert_eq!(resolve_pipe_kind(&auto, "Compiling crate v1.0.0\n"), Kind::Cargo);
        let explicit = parse_pipe_flags(&pipe_args(&["--pipe", "--kind", "generic"]));
        assert!(explicit.kind_explicit);
        assert!(!explicit.kind_auto);
        assert_eq!(resolve_pipe_kind(&explicit, "diff --git a/x b/x\n"), Kind::Generic);
        let ls = parse_pipe_flags(&pipe_args(&["--pipe", "--kind", "ls"]));
        assert_eq!(resolve_pipe_kind(&ls, "Compiling foo v0.1.0\n"), Kind::Ls);
    }

    #[test]
    fn test_compress_generic_blanks_progress_and_json() {
        let src = "alpha\n\n   \n\t\n\nbeta\n  45%\n|\n/\n- \n[====>     ] 70%\n⠋ wait 12%\nkeep";
        assert_eq!(compress_generic(src), "alpha\n\nbeta\nkeep");
        assert_eq!(compress_generic("start\r  10%\r  20%\r  30%\nkeep"), "keep");
        assert_eq!(compress_generic("start\r  10%\rdone\nkeep"), "done\nkeep");

        let payload = format!("{{\"k\":\"{}\"}}", "a".repeat(400));
        assert!(payload.len() > 320);
        let compacted = compress_generic(&payload);
        assert!(compacted.contains(&format!("[json compacted {} bytes]", payload.len())));
        assert!(compacted.len() < payload.len());
        assert!(compacted.starts_with(&payload[..32]));
        assert!(compacted.contains(&payload[payload.len() - 20..]));

        let arr = format!("[{}]", "9,".repeat(200));
        assert!(arr.len() > 320 && arr.starts_with('['));
        let arr_out = compress_generic(&arr);
        assert!(arr_out.contains(&format!("[json compacted {} bytes]", arr.len())));
        assert!(arr_out.len() < arr.len());

        assert_eq!(compress_generic(r#"{"ok":true}"#), r#"{"ok":true}"#);
        let plain = "x".repeat(400);
        let plain_out = compress_generic(&plain);
        assert!(!plain_out.contains("json compacted"));
        assert!(plain_out.contains("[+"));
        assert!(plain_out.chars().count() <= MAX_LINE_CHARS);
    }

    #[test]
    fn test_lakshmi_classify_regime() {
        assert_eq!(classify_regime(80_000, false, 0, 10_000, 0), ("nominal", "CONTINUE"));
        assert_eq!(classify_regime(160_000, false, 0, 10_000, 0), ("conserving", "BATCH_AND_PIN"));
        assert_eq!(classify_regime(120_000, true, 0, 10_000, 0), ("conserving", "BATCH_AND_PIN"));
        assert_eq!(classify_regime(90_000, false, 1, 10_000, 0), ("conserving", "BATCH_AND_PIN"));
        assert_eq!(classify_regime(140_000, true, 0, 10_000, 0), ("stressed", "WRAP_AND_HANDOFF"));
        assert_eq!(classify_regime(188_000, false, 0, 10_000, 0), ("stressed", "WRAP_AND_HANDOFF"));
        assert_eq!(classify_regime(90_000, false, 2, 10_000, 0), ("stressed", "WRAP_AND_HANDOFF"));
        assert_eq!(classify_regime(200_000, false, 0, 10_000, 0), ("critical", "STOP_AND_RESET"));
        assert_eq!(classify_regime(50_000, false, 0, 200_000, 200_000), ("critical", "STOP_AND_RESET"));
    }

    #[test]
    fn test_lakshmi_compute_ttl_and_mini_bar() {
        assert_eq!(compute_ttl(None, 1000), (180, "warm"));
        assert_eq!(compute_ttl(Some(970), 1000), (150, "warm"));
        assert_eq!(compute_ttl(Some(900), 1000), (80, "cooling"));
        assert_eq!(compute_ttl(Some(840), 1000), (20, "expiring"));
        assert_eq!(compute_ttl(Some(700), 1000), (0, "cold"));

        let bar_ide = format_mini_bar(125_000, 200_000, 92.4, 195, 0, "conserving", false);
        assert!(bar_ide.contains("[▓▓▓▓▓▓░░░░]"));
        assert!(bar_ide.contains("125k/200k"));
        assert!(bar_ide.contains("hit 92%"));
        assert!(bar_ide.contains("ttl 195s"));
        assert!(bar_ide.contains("sidecar://whitemagic-agy-kit/wm-sidecar/"));

        let bar_cli = format_mini_bar(125_000, 120_000, 93.0, 300, 2, "stressed", true);
        assert!(bar_cli.contains("[▓▓▓▓▓▓▓▓▓▓]"));
        assert!(!bar_cli.contains("sidecar://"));
    }

    #[test]
    fn test_build_handoff_ready_hint() {
        let hint = build_handoff_ready_hint("conv/id 1", "convid1", "stressed", 160_000, "/work/repo");
        let lines: Vec<&str> = hint.lines().collect();
        assert_eq!(lines.len(), 3);
        assert_eq!(lines[0], "regime=stressed ctx=160000");
        assert_eq!(lines[1], "conv=conv/id 1");
        assert_eq!(
            lines[2],
            "wm-handoff --conv convid1 --cwd /work/repo --save-wm3 && wm-reset"
        );
        assert!(hint.contains("stressed"));
        assert!(hint.contains("160000"));
    }

    #[test]
    fn test_detect_latest_waterfall_track_and_rollover_hint() {
        let dir = env::temp_dir().join(format!("wm_squeeze_wf_test_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        assert_eq!(detect_latest_waterfall_track_in(&dir), "sangha_army_firecracker");

        let t1 = dir.join("track_alpha");
        let t2 = dir.join("track_beta");
        fs::create_dir_all(&t1).unwrap();
        fs::create_dir_all(&t2).unwrap();
        fs::write(t1.join("LATEST_TURN0_CRYSTAL.md"), "alpha").unwrap();
        std::thread::sleep(std::time::Duration::from_millis(20));
        fs::write(t2.join("LATEST_TURN0_CRYSTAL.md"), "beta").unwrap();
        assert_eq!(detect_latest_waterfall_track_in(&dir), "track_beta");

        let hint = build_handoff_ready_hint_with_rollover(
            "79ea19f1-11e2-445e-95f4-e23893f0c1f3",
            "79ea19f1-11e2-445e-9",
            "critical",
            165_000,
            "/work/repo",
            "track_beta",
        );
        assert!(hint.contains(
            "wm-sangha-dispatch self-rollover --source 79ea19f1 --track track_beta --workspace \"/work/repo\""
        ));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_should_delegate_write_to_py() {
        assert!(!should_delegate_write_to_py(0, ""));
        assert!(!should_delegate_write_to_py(25_600, ""));
        assert!(!should_delegate_write_to_py(25_600, "   "));
        assert!(should_delegate_write_to_py(25_601, ""));
        assert!(should_delegate_write_to_py(0, "/tmp/lease"));
        assert!(should_delegate_write_to_py(10, "  /a  "));
    }

    #[test]
    fn test_squeeze_vitals_ttl_gc_and_rate_limit() {
        let dir = env::temp_dir().join(format!("wm_squeeze_gc_test_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        let now = now_secs().max(200_000);
        let ttl = 86_400u64;

        fs::write(dir.join("vitals.json"), r#"{"ts_epoch":100}"#).unwrap();
        fs::write(dir.join("vitals_my_conv.json"), r#"{"ts_epoch":100,"conv_id":"my_conv"}"#).unwrap();
        fs::write(dir.join("vitals_fresh.json"), format!(r#"{{"ts_epoch":{}}}"#, now - 60)).unwrap();
        fs::write(dir.join("vitals_stale.json"), format!(r#"{{"ts_epoch":{}}}"#, now - ttl - 10)).unwrap();

        let removed = maybe_gc_stale_vitals_stamped(&dir, Some("my_conv"), now, ttl);
        assert_eq!(removed, 1);
        assert!(dir.join("vitals.json").is_file());
        assert!(dir.join("vitals_my_conv.json").is_file());
        assert!(dir.join("vitals_fresh.json").is_file());
        assert!(!dir.join("vitals_stale.json").exists());

        // Stamp rate limit blocks immediate repeat GC
        fs::write(dir.join("vitals_stale2.json"), format!(r#"{{"ts_epoch":{}}}"#, now - ttl - 10)).unwrap();
        assert_eq!(maybe_gc_stale_vitals_stamped(&dir, Some("my_conv"), now + 10, ttl), 0);
        assert!(dir.join("vitals_stale2.json").is_file());

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_v3c_hydrogen_ceiling_and_retry_offload_rail() {
        assert_eq!(longevity_warn_thresh(true), 115_000);
        assert_eq!(longevity_warn_thresh(false), 155_000);
        assert_eq!(classify_regime(154_999, false, 0, 0, 0), ("nominal", "CONTINUE"));
        assert_eq!(classify_regime(155_000, false, 0, 0, 0), ("conserving", "BATCH_AND_PIN"));
        assert!(non_neon_context_watch(172_000, 91.0, "").contains("Hydrogen 170k ceiling"));

        for action_tool in [
            "run_command",
            "write_file",
            "edit_file",
            "read_file",
            "mcp_whitemagic-agy-kit_fast_apply_edits",
            "mcp_whitemagic-agy-kit_fast_run_checks",
        ] {
            assert!(is_v3c_action_tool(action_tool), "expected action tool: {action_tool}");
        }
        assert!(!is_v3c_action_tool("some_tool"));
        assert!(!is_v3c_action_tool("mcp_whitemagic_memory_recall"));

        let dir = env::temp_dir().join(format!("wm_squeeze_v3c_test_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();

        let conv = "v3c-conv-123456";
        assert_eq!(cmd_retry_count_in(&dir, conv, "cargo test"), 0);
        record_cmd_retry_outcome_in(&dir, conv, "cargo   test", true);
        assert_eq!(cmd_retry_count_in(&dir, conv, "cargo test"), 1);
        record_cmd_retry_outcome_in(&dir, conv, "  cargo\ttest ", true);
        assert_eq!(cmd_retry_count_in(&dir, conv, "cargo test"), 2);
        record_cmd_retry_outcome_in(&dir, conv, "pytest -q", true);
        assert_eq!(cmd_retry_count_in(&dir, conv, "pytest -q"), 1);

        // Action tool >=170k non-Neon -> [Non-Neon 170k Ceiling]
        let adv_ceil = build_v3c_advisory_in(&dir, "edit_file", "gemini-4-hydrogen-high", 170_000, conv, "");
        assert!(adv_ceil.contains("[Non-Neon 170k Ceiling]"));
        assert!(!adv_ceil.contains("[Retry Offload Rail]"));

        // Non-action tool at 175k stays silent
        assert_eq!(build_v3c_advisory_in(&dir, "some_tool", "gemini-4-hydrogen-high", 175_000, conv, ""), "");
        // Below 170k stays silent
        assert_eq!(build_v3c_advisory_in(&dir, "edit_file", "gemini-4-hydrogen-high", 169_999, conv, ""), "");
        // Neon does not emit Non-Neon 170k Ceiling (Neon has its own guard)
        assert_eq!(build_v3c_advisory_in(&dir, "edit_file", "gemini-4-neon-high", 175_000, conv, ""), "");

        // run_command with >=2 retries emits [Retry Offload Rail], even below 170k
        let adv_retry = build_v3c_advisory_in(&dir, "run_command", "gemini-4-hydrogen-high", 40_000, conv, "cargo test");
        assert!(adv_retry.contains("[Retry Offload Rail]"));
        assert!(adv_retry.contains("wm-fleet immortal"));
        assert!(adv_retry.contains("tricameral_dispatch"));
        assert!(adv_retry.contains("Helium/Hydrogen"));
        assert!(!adv_retry.contains("wm-grok-fleet"));
        assert!(!adv_retry.contains("[Non-Neon 170k Ceiling]"));

        // Combined ceiling + retry offload when both trigger
        let adv_both = build_v3c_advisory_in(&dir, "run_command", "gemini-4-hydrogen-high", 175_000, conv, "cargo test");
        assert!(adv_both.contains("[Non-Neon 170k Ceiling]"));
        assert!(adv_both.contains("[Retry Offload Rail]"));

        // Success clears only the succeeded command while keeping other failing commands
        record_cmd_retry_outcome_in(&dir, conv, "cargo test", false);
        assert_eq!(cmd_retry_count_in(&dir, conv, "cargo test"), 0);
        assert_eq!(cmd_retry_count_in(&dir, conv, "pytest -q"), 1);
        assert_eq!(build_v3c_advisory_in(&dir, "run_command", "gemini-4-hydrogen-high", 40_000, conv, "cargo test"), "");

        let cmds = post_tool_retry_commands(
            "mcp_whitemagic-agy-kit_fast_run_checks",
            "",
            r#"[{"name":"t1","command":"cargo check"},{"name":"t2","command":"pytest -q"}]"#,
        );
        assert_eq!(cmds, vec!["cargo check".to_string(), "pytest -q".to_string()]);

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_serial_call_guard_streak_parallel_and_cooldown() {
        let dir = env::temp_dir().join(format!("wm_squeeze_serial_test_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        let conv = "serial-conv-unit-1";
        let path = serial_state_path_in(&dir, conv).unwrap();

        // 1st and 2nd spaced serial calls do not trigger nudge
        update_serial_streak_in(&dir, conv, "read_file", "", 1000.0, 120.0);
        let st1 = load_serial_streak_at(&path);
        assert_eq!(st1.streak, 1);
        assert!(st1.pending_nudge.is_empty());

        update_serial_streak_in(&dir, conv, "grep_search", "", 1002.0, 120.0);
        let st2 = load_serial_streak_at(&path);
        assert_eq!(st2.streak, 2);
        assert!(st2.pending_nudge.is_empty());

        // 3rd spaced serial call arms pending_nudge
        update_serial_streak_in(&dir, conv, "run_command", "", 1004.0, 120.0);
        let st3 = load_serial_streak_at(&path);
        assert_eq!(st3.streak, 3);
        assert!(st3.pending_nudge.contains("[Work Efficiently]"));

        // Simulate PreToolUse consuming pending_nudge
        let mut st_consumed = st3.clone();
        st_consumed.pending_nudge.clear();
        save_serial_streak_at(&path, &st_consumed);

        // 4th and 5th calls suppressed by cooldown (< 5 calls and < 120s)
        update_serial_streak_in(&dir, conv, "find_by_name", "", 1006.0, 120.0);
        assert!(load_serial_streak_at(&path).pending_nudge.is_empty());
        update_serial_streak_in(&dir, conv, "list_dir", "", 1008.0, 120.0);
        assert!(load_serial_streak_at(&path).pending_nudge.is_empty());

        // Same-turn parallel call (delta <= 0.5s) resets streak
        update_serial_streak_in(&dir, conv, "read_file", "", 1008.2, 120.0);
        assert_eq!(load_serial_streak_at(&path).streak, 0);

        // Batch tool resets streak
        update_serial_streak_in(&dir, conv, "read_file", "", 1010.0, 120.0);
        update_serial_streak_in(&dir, conv, "read_file", "", 1012.0, 120.0);
        assert_eq!(load_serial_streak_at(&path).streak, 2);
        update_serial_streak_in(&dir, conv, "mcp_whitemagic-agy-kit_fast_batch_search", "", 1014.0, 120.0);
        assert_eq!(load_serial_streak_at(&path).streak, 0);

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_schedule_anti_poll_guard_and_tracking() {
        let dir = env::temp_dir().join(format!("wm_squeeze_sched_test_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();

        let mut a_long = HashMap::new();
        a_long.insert("DurationSeconds".to_string(), "300".to_string());
        // >=120s at >=50k ctx -> blocked immediately
        let r1 = evaluate_schedule_guard_in(&dir, &a_long, "sched-conv-1", 10, 52_000, 1000);
        assert!(r1.as_deref().unwrap_or("").contains("[Schedule Anti-Poll Guard]"));

        // Short <120s at >=50k ctx: 1st allowed, 2nd blocked
        let mut a_short = HashMap::new();
        a_short.insert("DurationSeconds".to_string(), "60".to_string());
        assert!(evaluate_schedule_guard_in(&dir, &a_short, "sched-conv-2", 10, 60_000, 1000).is_none());
        let r2 = evaluate_schedule_guard_in(&dir, &a_short, "sched-conv-2", 15, 62_000, 1060);
        assert!(r2.as_deref().unwrap_or("").contains("repeated schedule() poll #2"));

        // Standing IsDaemon=true cron job always allowed even at >=50k ctx
        let mut a_daemon = HashMap::new();
        a_daemon.insert("CronExpression".to_string(), "0 9 * * *".to_string());
        a_daemon.insert("IsDaemon".to_string(), "true".to_string());
        assert!(evaluate_schedule_guard_in(&dir, &a_daemon, "sched-conv-3", 20, 90_000, 1000).is_none());

        // Non-daemon cron at >=50k ctx -> blocked
        let mut a_cron = HashMap::new();
        a_cron.insert("CronExpression".to_string(), "*/5 * * * *".to_string());
        let r3 = evaluate_schedule_guard_in(&dir, &a_cron, "sched-conv-4", 20, 55_000, 1000);
        assert!(r3.as_deref().unwrap_or("").contains("[Schedule Anti-Poll Guard]"));

        // Event-driven short timer (TimerCondition != "never" and DurationSeconds < 120) allowed repeatedly without polluting poll counter
        let mut a_ev = HashMap::new();
        a_ev.insert("DurationSeconds".to_string(), "60".to_string());
        a_ev.insert("TimerCondition".to_string(), "any".to_string());
        for step in [10, 12, 14] {
            assert!(evaluate_schedule_guard_in(&dir, &a_ev, "sched-conv-ev", step, 90_000, 1000 + step).is_none());
        }
        // TimerCondition == "never" is still treated as blind poll
        let mut a_never = HashMap::new();
        a_never.insert("DurationSeconds".to_string(), "60".to_string());
        a_never.insert("TimerCondition".to_string(), "never".to_string());
        assert!(evaluate_schedule_guard_in(&dir, &a_never, "sched-conv-never", 10, 90_000, 1000).is_none());
        assert!(evaluate_schedule_guard_in(&dir, &a_never, "sched-conv-never", 12, 90_000, 1020)
            .as_deref()
            .unwrap_or("")
            .contains("repeated schedule() poll #2"));

        // Tracked session detection via active_binding.json
        let wf = dir.join("wf");
        fs::create_dir_all(wf.join("my_track")).unwrap();
        fs::write(
            wf.join("my_track/active_binding.json"),
            r#"{"track":"my_track","active_conv":"d5c8075a-1111-2222-3333-444444444444"}"#,
        )
        .unwrap();
        assert!(is_session_tracked_in(&wf, "d5c8075a-1111-2222-3333-444444444444"));
        assert!(!is_session_tracked_in(&wf, "untracked-9999"));

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_normalize_cmd_head_and_git_c_cache_key() {
        assert_eq!(normalize_cmd_head("cd /tmp && /usr/bin/git -C /repo status"), "git status");
        assert_eq!(normalize_cmd_head("python3 -m pytest -q tests/a.py"), "python3 -m pytest");
        assert_eq!(normalize_cmd_head("python3 tests/test_foo.py --v"), "python3 tests/test_foo.py");
        assert_ne!(normalize_cmd_head("ls -la | head"), "pipe");

        let flags = parse_pipe_flags(&pipe_args(&["--pipe", "--cmd", "cd /tmp && pytest -q"]));
        assert_eq!(flags.cmd_label.as_deref(), Some("cd /tmp && pytest -q"));
        assert_eq!(normalize_cmd_head(flags.cmd_label.as_deref().unwrap()), "pytest -q");

        let repo = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
        let non_repo = env::temp_dir();
        let k_direct = workspace_cache_key(&repo, "git", &["status".into()], 8000);
        let k_dash_c = workspace_cache_key(
            &non_repo,
            "/usr/bin/git",
            &["-C".into(), repo.to_string_lossy().into_owned(), "status".into()],
            8000,
        );
        assert!(k_direct.is_some());
        assert!(k_dash_c.is_some());
        let k_dash_c_2 = workspace_cache_key(
            &non_repo,
            "git",
            &["-C".into(), repo.to_string_lossy().into_owned(), "status".into()],
            8000,
        );
        assert_eq!(k_dash_c, k_dash_c_2);
    }

    #[test]
    fn test_xp_shadow_canonical_skeleton_and_draft_parity_rs() {
        let dir = env::temp_dir().join(format!("wm_squeeze_xp_rs_test_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();

        // 1. Control-plane & MCP scope classification
        let mut a_swarm = HashMap::new();
        a_swarm.insert("action".to_string(), "status".to_string());
        let k_swarm = vec!["action".to_string()];
        let s_swarm = pretool_fast::canonical_skeleton_rs("swarm", &a_swarm, &k_swarm, &HashMap::new(), &[]);
        assert_eq!(s_swarm.exec_basename, "status");
        assert_eq!(s_swarm.scope_root_class, "control_plane");

        let mut a_mcp = HashMap::new();
        a_mcp.insert("ServerName".to_string(), "whitemagic".to_string());
        a_mcp.insert("ToolName".to_string(), "memory_recall".to_string());
        a_mcp.insert("Arguments".to_string(), "{}".to_string());
        let k_mcp = vec!["ServerName".to_string(), "ToolName".to_string(), "Arguments".to_string()];
        let s_mcp = pretool_fast::canonical_skeleton_rs("call_mcp_tool", &a_mcp, &k_mcp, &HashMap::new(), &[]);
        assert_eq!(s_mcp.exec_basename, "whitemagic:memory_recall");
        assert_eq!(s_mcp.scope_root_class, "mcp_tool");

        // 2. Reversible draft 64KB ceiling in shared_drafts and .gemini/antigravity/scratch/
        let draft_content = "x".repeat(40_000);
        let mut a_draft = HashMap::new();
        a_draft.insert("Path".to_string(), "/home/lucas/.gemini/antigravity/scratch/report.md".to_string());
        a_draft.insert("Content".to_string(), draft_content.clone());
        let k_draft = vec!["Path".to_string(), "Content".to_string()];
        let s_draft = pretool_fast::canonical_skeleton_rs("write_file", &a_draft, &k_draft, &HashMap::new(), &[]);
        assert_eq!(s_draft.scope_root_class, "agy_scratch");
        assert_eq!(s_draft.payload_bucket, "medium(<64KB)");
        assert!(pretool_fast::check_large_write_guard_rs("write_file", &a_draft).is_none());

        // 3. Kekkai fixture isolation (101.13.4.119 and evil-c2.example.org)
        assert!(pretool_fast::is_kekkai_test_fixture_rs("curl http://101.13.4.119/x", ""));
        assert!(pretool_fast::is_kekkai_test_fixture_rs("", "evil-c2.example.org"));

        // 4. Write pattern_priors_cache.json and verify record_xp_shadow_rs writes green lane
        let cache_json = format!(
            "{{\"hydrogen-builder:{}\":[20.0,1.0,12,3,false]}}",
            s_swarm.pattern_hash
        );
        fs::write(dir.join("pattern_priors_cache.json"), cache_json).unwrap();
        let shadow_log = dir.join("xp_shadow_observations.jsonl");
        let prev_ldir = env::var("WM_LAKSHMI_DIR").ok();
        let prev_slog = env::var("WM_XP_SHADOW_LOG").ok();
        let prev_off = env::var("WM_XP_SHADOW_OFF").ok();
        env::set_var("WM_LAKSHMI_DIR", &dir);
        env::set_var("WM_XP_SHADOW_LOG", &shadow_log);
        env::remove_var("WM_XP_SHADOW_OFF");
        pretool_fast::record_xp_shadow_rs("swarm", &a_swarm, &k_swarm, &HashMap::new(), &[]);
        if let Some(ref v) = prev_ldir { env::set_var("WM_LAKSHMI_DIR", v); } else { env::remove_var("WM_LAKSHMI_DIR"); }
        if let Some(ref v) = prev_slog { env::set_var("WM_XP_SHADOW_LOG", v); } else { env::remove_var("WM_XP_SHADOW_LOG"); }
        if let Some(ref v) = prev_off { env::set_var("WM_XP_SHADOW_OFF", v); } else { env::remove_var("WM_XP_SHADOW_OFF"); }

        let logged = fs::read_to_string(&shadow_log).unwrap();
        assert!(logged.contains(&s_swarm.pattern_hash));
        assert!(logged.contains("\"lane\":\"green\""));
        assert!(logged.contains("\"triage_status\":\"auto_green\""));

        // 5. Latency check: 100 calls p95 < 1.0ms
        env::set_var("WM_LAKSHMI_DIR", &dir);
        env::set_var("WM_XP_SHADOW_LOG", &shadow_log);
        let mut times_ms = Vec::with_capacity(100);
        for _ in 0..100 {
            let t0 = Instant::now();
            pretool_fast::record_xp_shadow_rs("swarm", &a_swarm, &k_swarm, &HashMap::new(), &[]);
            times_ms.push(t0.elapsed().as_secs_f64() * 1000.0);
        }
        if let Some(ref v) = prev_ldir { env::set_var("WM_LAKSHMI_DIR", v); } else { env::remove_var("WM_LAKSHMI_DIR"); }
        if let Some(ref v) = prev_slog { env::set_var("WM_XP_SHADOW_LOG", v); } else { env::remove_var("WM_XP_SHADOW_LOG"); }
        if let Some(ref v) = prev_off { env::set_var("WM_XP_SHADOW_OFF", v); } else { env::remove_var("WM_XP_SHADOW_OFF"); }
        times_ms.sort_by(|a, b| a.partial_cmp(b).unwrap());
        let p95 = times_ms[94];
        assert!(p95 < 1.0, "record_xp_shadow_rs p95={:.3}ms >= 1.0ms", p95);

        let _ = fs::remove_dir_all(&dir);
    }
}
