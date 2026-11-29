//! wm-fleet — Native Rust Multi-Tier Fleet Router & Pre-Spend Budget Engine (v4.9.0)
//!
//! Combines `ghuntley/underclass`-style single-binary concurrent lane coordination
//! with `mozilla-ai/otari`-style fail-closed pre-spend budget rails across the
//! 4-Tier Sovereign Compute Pyramid:
//!   - tier0-tricameral ($0.00): Safe-Rust local Huginn/Muninn/Valkyrie sockets
//!   - tier1-local      ($0.00): local shell / bwrap-confined / codegraph / squeeze
//!   - tier2-grok       (paid) : cursor-agent / wm-grok-swarm presets (dataset/synthesis/blueprint)
//!   - tier2-hydrogen   (paid) : agy Gemini 4 Hydrogen
//!   - tier3-neon       (paid) : agy Gemini 4 Neon (explicit --allow-tier3 required)

use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use std::env;
use std::fs::{self, OpenOptions};
use std::io::{Read, Write};
use std::os::unix::fs::PermissionsExt;
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

const VERSION: &str = "4.9.0";
const DEFAULT_MAX_USD: f64 = 5.0;
const DEFAULT_MAX_UNCACHED_TOK: u64 = 250_000;

fn home_dir() -> PathBuf {
    env::var("HOME")
        .or_else(|_| env::var("USERPROFILE"))
        .map(PathBuf::from)
        .unwrap_or_else(|_| PathBuf::from("/tmp"))
}

fn handoff_cache_dir() -> PathBuf {
    env::var("WM_HANDOFF_CACHE_DIR")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| home_dir().join(".cache/wm-handoff"))
}

fn fleet_state_path() -> PathBuf {
    handoff_cache_dir().join("fleet_state.json")
}

fn fleet_ledger_path() -> PathBuf {
    env::var("WM_FLEET_LEDGER")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| home_dir().join(".local/share/whitemagic/fleet_ledger.jsonl"))
}

fn unix_now_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

fn utc_iso_now() -> String {
    let secs = unix_now_secs() as i64;
    let days = secs.div_euclid(86_400);
    let rem = secs.rem_euclid(86_400);
    let hh = rem / 3600;
    let mm = (rem % 3600) / 60;
    let ss = rem % 60;
    // Civil date from days since 1970-01-01 (Howard Hinnant algorithm)
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = (yoe as i64) + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let yr = if m <= 2 { y + 1 } else { y };
    format!("{yr:04}-{m:02}-{d:02}T{hh:02}:{mm:02}:{ss:02}Z")
}

fn sha256_hex(bytes: &[u8]) -> String {
    let mut h = Sha256::new();
    h.update(bytes);
    let dig = h.finalize();
    let mut s = String::with_capacity(64);
    for b in dig {
        s.push_str(&format!("{b:02x}"));
    }
    s
}

fn canonical_json(v: &Value) -> String {
    match v {
        Value::Null => "null".into(),
        Value::Bool(b) => if *b { "true" } else { "false" }.into(),
        Value::Number(n) => n.to_string(),
        Value::String(s) => serde_json::to_string(s).unwrap_or_else(|_| "\"\"".into()),
        Value::Array(a) => {
            let parts: Vec<String> = a.iter().map(canonical_json).collect();
            format!("[{}]", parts.join(","))
        }
        Value::Object(m) => {
            let mut keys: Vec<&String> = m.keys().collect();
            keys.sort();
            let parts: Vec<String> = keys
                .into_iter()
                .map(|k| format!("{}:{}", serde_json::to_string(k).unwrap(), canonical_json(&m[k])))
                .collect();
            format!("{{{}}}", parts.join(","))
        }
    }
}

fn probe_tricameral_socks() -> (bool, bool, bool) {
    let sock_dir = env::var("WM_TRICAMERAL_SOCK_DIR")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("/tmp"));
    let cua_sock = env::var("WM_CUA_HUGINN_SOCK")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("/tmp/wm_cua_huginn/wm_huginn.sock"));
    let h = sock_dir.join("wm_huginn.sock");
    let m = sock_dir.join("wm_muninn.sock");
    let ok = |p: &Path| p.exists() && UnixStream::connect(p).is_ok();
    (ok(&h) || h.exists(), ok(&m) || m.exists(), ok(&cua_sock) || cua_sock.exists())
}

fn find_exec(name: &str) -> Option<PathBuf> {
    let mut cands = vec![home_dir().join(".local/bin").join(name)];
    if let Ok(path_env) = env::var("PATH") {
        for d in path_env.split(':') {
            if !d.is_empty() {
                cands.push(PathBuf::from(d).join(name));
            }
        }
    }
    for c in cands {
        if c.is_file() {
            if let Ok(m) = fs::metadata(&c) {
                if m.permissions().mode() & 0o111 != 0 {
                    return Some(c);
                }
            }
        }
    }
    None
}

// ---------- Secret Preflight Guard (Zero-Leak Parity with wm-squeeze) ----------

fn detect_inline_secret(text: &str) -> Option<&'static str> {
    let prefixes: &[(&str, &str, usize)] = &[
        ("ghp_", "Inline GitHub token", 20),
        ("github_pat_", "Inline GitHub PAT", 24),
        ("gho_", "Inline GitHub OAuth token", 20),
        ("sk-ant-", "Inline Anthropic API key", 20),
        ("sk-proj-", "Inline OpenAI API key", 20),
        ("xai-", "Inline xAI API key", 20),
        ("AIza", "Inline Google API key", 24),
        ("AKIA", "Inline AWS access key", 16),
        ("xoxb-", "Inline Slack bot token", 20),
        ("xoxp-", "Inline Slack user token", 20),
    ];
    for &(pfx, label, min_len) in prefixes {
        if let Some(pos) = text.find(pfx) {
            let tail = &text[pos..];
            let tok_len = tail
                .bytes()
                .take_while(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-'))
                .count();
            if tok_len >= min_len {
                let sample = &tail[..tok_len];
                let low = sample.to_ascii_lowercase();
                if !low.contains("example") && !low.contains("placeholder") && !low.contains("dummy") && !low.contains("xxxx") {
                    return Some(label);
                }
            }
        }
    }
    if text.contains("-----BEGIN ") && text.contains("PRIVATE KEY-----") {
        return Some("Inline PEM private key");
    }
    None
}

// ---------- Tier Classification & Cost Model ----------

#[derive(Clone, Debug, PartialEq, Eq)]
enum Tier {
    Tier0Tricameral,
    Tier1Local,
    Tier2Grok,
    Tier2Hydrogen,
    Tier3Neon,
}

impl Tier {
    fn as_str(&self) -> &'static str {
        match self {
            Tier::Tier0Tricameral => "tier0-tricameral",
            Tier::Tier1Local => "tier1-local",
            Tier::Tier2Grok => "tier2-grok",
            Tier::Tier2Hydrogen => "tier2-hydrogen",
            Tier::Tier3Neon => "tier3-neon",
        }
    }

    fn is_zero_cost(&self) -> bool {
        matches!(self, Tier::Tier0Tricameral | Tier::Tier1Local)
    }

    fn parse(raw: &str, spec: &str, tricameral_live: bool) -> Result<Self, String> {
        let low = raw.trim().to_ascii_lowercase();
        match low.as_str() {
            "tier0" | "tier0-tricameral" | "tricameral" | "s0" | "huginn" | "muninn" => {
                Ok(Tier::Tier0Tricameral)
            }
            "tier1" | "tier1-local" | "local" | "shell" | "cmd" => Ok(Tier::Tier1Local),
            "tier2-grok" | "grok" | "cursor" => Ok(Tier::Tier2Grok),
            "tier2-hydrogen" | "tier2" | "hydrogen" => Ok(Tier::Tier2Hydrogen),
            "tier3" | "tier3-neon" | "neon" => Ok(Tier::Tier3Neon),
            "auto" | "" => {
                let s_low = spec.to_ascii_lowercase();
                if s_low.starts_with("route:") || s_low.starts_with("kekkai:") || s_low.starts_with("sutra:") {
                    if tricameral_live {
                        Ok(Tier::Tier0Tricameral)
                    } else {
                        Ok(Tier::Tier1Local)
                    }
                } else if s_low.starts_with("sh:")
                    || s_low.starts_with("cmd:")
                    || s_low.starts_with("cargo ")
                    || s_low.starts_with("python")
                    || s_low.starts_with("pytest")
                    || s_low.starts_with("git ")
                    || s_low.starts_with("wm-")
                {
                    Ok(Tier::Tier1Local)
                } else if s_low.contains("synthesize") || s_low.contains("dataset") || s_low.contains("audit") {
                    Ok(Tier::Tier2Grok)
                } else {
                    Ok(Tier::Tier1Local)
                }
            }
            other => Err(format!(
                "Unknown tier '{other}' (expected auto, tier0-tricameral, tier1-local, tier2-grok, tier2-hydrogen, tier3-neon)"
            )),
        }
    }
}

#[derive(Clone, Debug)]
struct LaneSpec {
    name: String,
    tier: Tier,
    spec: String,
    preset: String,
    cwd: Option<String>,
    timeout_sec: u64,
    confined: bool,
    fallback: Option<Tier>,
    est_usd: f64,
    est_uncached_tok: u64,
}

fn estimate_lane_cost(tier: &Tier, spec: &str, preset: &str) -> (f64, u64) {
    let prompt_tok = ((spec.len() as u64) / 4).max(200);
    match tier {
        Tier::Tier0Tricameral | Tier::Tier1Local => (0.0, 0),
        Tier::Tier2Grok => match preset {
            "dataset" | "fast" => (0.008, prompt_tok + 2_500),
            "blueprint" | "audit" | "patch" => (0.045, prompt_tok + 14_000),
            _ => (0.020, prompt_tok + 6_000),
        },
        Tier::Tier2Hydrogen => (0.060, prompt_tok + 18_000),
        Tier::Tier3Neon => (0.280, prompt_tok + 55_000),
    }
}

fn parse_inline_lane(raw: &str, default_timeout: u64, confined: bool, tri_live: bool) -> Result<LaneSpec, String> {
    // Format: name:tier:spec  (or tier:spec)
    let mut parts = raw.splitn(3, ':');
    let p1 = parts.next().unwrap_or("").trim();
    let p2 = parts.next().unwrap_or("").trim();
    let p3 = parts.next().map(|s| s.trim());
    let (name, tier_s, spec) = match p3 {
        Some(s) if !s.is_empty() => (p1.to_string(), p2, s.to_string()),
        _ if !p2.is_empty() => (format!("lane-{}", p1), p1, p2.to_string()),
        _ => return Err(format!("Invalid --lane '{raw}' (expected name:tier:command_or_prompt)")),
    };
    let tier = Tier::parse(tier_s, &spec, tri_live)?;
    let preset = "synthesis".to_string();
    let (est_usd, est_uncached_tok) = estimate_lane_cost(&tier, &spec, &preset);
    Ok(LaneSpec {
        name,
        tier,
        spec,
        preset,
        cwd: None,
        timeout_sec: default_timeout,
        confined,
        fallback: None,
        est_usd,
        est_uncached_tok,
    })
}

fn load_manifest_lanes(path: &Path, default_timeout: u64, default_confined: bool, tri_live: bool) -> Result<Vec<LaneSpec>, String> {
    let raw = fs::read_to_string(path).map_err(|e| format!("Failed reading manifest {}: {e}", path.display()))?;
    let val: Value = serde_json::from_str(&raw).map_err(|e| format!("Invalid JSON in manifest {}: {e}", path.display()))?;
    let arr = match &val {
        Value::Array(a) => a.as_slice(),
        Value::Object(o) => o
            .get("lanes")
            .and_then(|v| v.as_array())
            .map(|a| a.as_slice())
            .ok_or_else(|| "Manifest JSON object must contain a 'lanes' array".to_string())?,
        _ => return Err("Manifest must be a JSON array or object with 'lanes'".into()),
    };
    let mut out = Vec::with_capacity(arr.len());
    for (idx, item) in arr.iter().enumerate() {
        let obj = item.as_object().ok_or_else(|| format!("lanes[{idx}] must be an object"))?;
        let name = obj
            .get("name")
            .and_then(|v| v.as_str())
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| format!("lane-{}", idx + 1));
        let spec = obj
            .get("command")
            .or_else(|| obj.get("prompt"))
            .or_else(|| obj.get("spec"))
            .and_then(|v| v.as_str())
            .map(|s| s.trim().to_string())
            .unwrap_or_default();
        if spec.is_empty() {
            return Err(format!("lanes[{idx}] ('{name}') missing 'command' or 'prompt'"));
        }
        let tier_raw = obj.get("tier").and_then(|v| v.as_str()).unwrap_or("auto");
        let tier = Tier::parse(tier_raw, &spec, tri_live)?;
        let preset = obj
            .get("preset")
            .and_then(|v| v.as_str())
            .unwrap_or("synthesis")
            .to_string();
        let cwd = obj.get("cwd").and_then(|v| v.as_str()).map(|s| s.to_string());
        let timeout_sec = obj
            .get("timeout_sec")
            .or_else(|| obj.get("timeoutSec"))
            .and_then(|v| v.as_u64())
            .unwrap_or(default_timeout)
            .clamp(1, 600);
        let confined = obj
            .get("confined")
            .and_then(|v| v.as_bool())
            .unwrap_or(default_confined);
        let fallback = match obj.get("fallback").and_then(|v| v.as_str()) {
            Some(fb) if !fb.trim().is_empty() => Some(Tier::parse(fb, &spec, tri_live)?),
            _ => None,
        };
        let (est_usd, est_uncached_tok) = estimate_lane_cost(&tier, &spec, &preset);
        let est_usd = obj.get("est_usd").and_then(|v| v.as_f64()).unwrap_or(est_usd);
        let est_uncached_tok = obj
            .get("est_uncached_tok")
            .and_then(|v| v.as_u64())
            .unwrap_or(est_uncached_tok);
        out.push(LaneSpec {
            name,
            tier,
            spec,
            preset,
            cwd,
            timeout_sec,
            confined,
            fallback,
            est_usd,
            est_uncached_tok,
        });
    }
    Ok(out)
}

// ---------- Ledger & Budget History ----------

struct LedgerStats {
    total_runs: u64,
    total_lanes: u64,
    zero_cost_lanes: u64,
    usd_24h: f64,
    usd_total: f64,
    uncached_tok_24h: u64,
    uncached_tok_total: u64,
    last_run_id: Option<String>,
    last_run_ts: Option<String>,
    last_run_status: Option<String>,
}

fn read_ledger_stats() -> LedgerStats {
    let mut st = LedgerStats {
        total_runs: 0,
        total_lanes: 0,
        zero_cost_lanes: 0,
        usd_24h: 0.0,
        usd_total: 0.0,
        uncached_tok_24h: 0,
        uncached_tok_total: 0,
        last_run_id: None,
        last_run_ts: None,
        last_run_status: None,
    };
    let lp = fleet_ledger_path();
    let Ok(raw) = fs::read_to_string(&lp) else {
        return st;
    };
    let cutoff = unix_now_secs().saturating_sub(86_400);
    for line in raw.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let Ok(v) = serde_json::from_str::<Value>(trimmed) else {
            continue;
        };
        st.total_runs += 1;
        let ts_epoch = v.get("ts_epoch").and_then(|x| x.as_u64()).unwrap_or(0);
        let usd = v.get("actual_usd").or_else(|| v.get("est_usd")).and_then(|x| x.as_f64()).unwrap_or(0.0);
        let tok = v
            .get("actual_uncached_tok")
            .or_else(|| v.get("est_uncached_tok"))
            .and_then(|x| x.as_u64())
            .unwrap_or(0);
        let lanes = v.get("lanes_total").and_then(|x| x.as_u64()).unwrap_or(0);
        let zlanes = v.get("zero_cost_lanes").and_then(|x| x.as_u64()).unwrap_or(0);
        st.total_lanes += lanes;
        st.zero_cost_lanes += zlanes;
        st.usd_total += usd;
        st.uncached_tok_total += tok;
        if ts_epoch >= cutoff {
            st.usd_24h += usd;
            st.uncached_tok_24h += tok;
        }
        st.last_run_id = v.get("run_id").and_then(|x| x.as_str()).map(str::to_string);
        st.last_run_ts = v.get("ts").and_then(|x| x.as_str()).map(str::to_string);
        st.last_run_status = v.get("status").and_then(|x| x.as_str()).map(str::to_string);
    }
    st
}

// ---------- Process Runner with Adaptive Micro-Backoff ----------

fn run_cmd_timeout(bin: &str, args: &[String], cwd: &Path, timeout_sec: u64) -> (i32, bool, u64, String) {
    let t0 = Instant::now();
    let mut cmd = Command::new(bin);
    cmd.args(args)
        .current_dir(cwd)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => return (127, false, t0.elapsed().as_millis() as u64, format!("spawn error: {e}")),
    };
    let out_p = child.stdout.take();
    let err_p = child.stderr.take();
    let read_cap = |pipe: Option<std::process::ChildStdout>| -> Vec<u8> {
        let mut buf = Vec::new();
        if let Some(mut r) = pipe {
            let mut chunk = [0u8; 4096];
            while let Ok(n) = r.read(&mut chunk) {
                if n == 0 { break; }
                if buf.len() < 65_536 {
                    let take = (65_536 - buf.len()).min(n);
                    buf.extend_from_slice(&chunk[..take]);
                }
            }
        }
        buf
    };
    let read_cap_err = |pipe: Option<std::process::ChildStderr>| -> Vec<u8> {
        let mut buf = Vec::new();
        if let Some(mut r) = pipe {
            let mut chunk = [0u8; 4096];
            while let Ok(n) = r.read(&mut chunk) {
                if n == 0 { break; }
                if buf.len() < 32_768 {
                    let take = (32_768 - buf.len()).min(n);
                    buf.extend_from_slice(&chunk[..take]);
                }
            }
        }
        buf
    };
    let t_out = thread::spawn(move || read_cap(out_p));
    let t_err = thread::spawn(move || read_cap_err(err_p));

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
    let eb = t_err.join().unwrap_or_default();
    let os = String::from_utf8_lossy(&ob).trim().to_string();
    let es = String::from_utf8_lossy(&eb).trim().to_string();
    let comb = match (os.is_empty(), es.is_empty()) {
        (true, true) => String::new(),
        (false, true) => os,
        (true, false) => es,
        (false, false) => format!("{os}\n{es}"),
    };
    let preview: String = comb.chars().take(600).collect();
    (exit_code, timed_out, t0.elapsed().as_millis() as u64, preview)
}

fn execute_lane_once(lane: &LaneSpec, tier: &Tier, dry_run: bool) -> (i32, bool, u64, String) {
    if dry_run {
        return (
            0,
            false,
            0,
            format!("[dry-run] would dispatch '{}' on {} (est=${:.4}, {} unc tok)", lane.name, tier.as_str(), lane.est_usd, lane.est_uncached_tok),
        );
    }
    let cwd = lane
        .cwd
        .as_deref()
        .map(PathBuf::from)
        .unwrap_or_else(|| env::current_dir().unwrap_or_else(|_| PathBuf::from(".")));

    match tier {
        Tier::Tier0Tricameral => {
            if let Some(bin) = find_exec("wm-tricameral").or_else(|| find_exec("wm-huginn")) {
                let (action, query) = if let Some((a, q)) = lane.spec.split_once(':') {
                    if matches!(a.trim(), "route" | "kekkai" | "sutra" | "squeeze" | "status") {
                        (a.trim().to_string(), q.trim().to_string())
                    } else {
                        ("route".into(), lane.spec.clone())
                    }
                } else {
                    ("route".into(), lane.spec.clone())
                };
                let args = vec![action, query];
                run_cmd_timeout(&bin.to_string_lossy(), &args, &cwd, lane.timeout_sec)
            } else {
                (127, false, 0, "wm-tricameral/wm-huginn not installed".into())
            }
        }
        Tier::Tier1Local => {
            let raw_cmd = lane
                .spec
                .strip_prefix("sh:")
                .or_else(|| lane.spec.strip_prefix("cmd:"))
                .unwrap_or(&lane.spec)
                .trim();
            if lane.confined {
                if let Some(bwrap) = find_exec("bwrap") {
                    let args = vec![
                        "--ro-bind".into(), "/".into(), "/".into(),
                        "--dev".into(), "/dev".into(),
                        "--proc".into(), "/proc".into(),
                        "--tmpfs".into(), "/tmp".into(),
                        "--unshare-net".into(),
                        "--die-with-parent".into(),
                        "/bin/bash".into(), "-c".into(), raw_cmd.to_string(),
                    ];
                    return run_cmd_timeout(&bwrap.to_string_lossy(), &args, &cwd, lane.timeout_sec);
                }
            }
            let shell = if Path::new("/bin/bash").is_file() { "/bin/bash" } else { "/bin/sh" };
            run_cmd_timeout(shell, &["-c".into(), raw_cmd.to_string()], &cwd, lane.timeout_sec)
        }
        Tier::Tier2Grok => {
            if let Some(bin) = find_exec("wm-grok-swarm") {
                let args = vec![
                    "--mode".into(), "ask".into(),
                    "--preset".into(), lane.preset.clone(),
                    "--empty-cwd".into(),
                    "--prompt".into(), lane.spec.clone(),
                ];
                run_cmd_timeout(&bin.to_string_lossy(), &args, &cwd, lane.timeout_sec)
            } else {
                (127, false, 0, "wm-grok-swarm not found in PATH or ~/.local/bin".into())
            }
        }
        Tier::Tier2Hydrogen | Tier::Tier3Neon => {
            if let Some(bin) = find_exec("agy") {
                let model = if *tier == Tier::Tier3Neon {
                    "Gemini 4 Neon (High)"
                } else {
                    "Gemini 4 Hydrogen (High)"
                };
                let args = vec!["-p".into(), lane.spec.clone(), "--model".into(), model.into()];
                run_cmd_timeout(&bin.to_string_lossy(), &args, &cwd, lane.timeout_sec)
            } else {
                (127, false, 0, "agy CLI not found in PATH or ~/.local/bin".into())
            }
        }
    }
}

fn write_state_atomic(state: &Value) {
    let sp = fleet_state_path();
    if let Some(p) = sp.parent() {
        let _ = fs::create_dir_all(p);
    }
    let tmp = sp.with_file_name(format!(".fleet_state.json.tmp.{}", std::process::id()));
    if let Ok(s) = serde_json::to_string_pretty(state) {
        if fs::write(&tmp, format!("{s}\n")).is_ok() {
            let _ = fs::rename(&tmp, &sp);
        }
    }
}

fn append_receipt(receipt: &Value) {
    let lp = fleet_ledger_path();
    if let Some(p) = lp.parent() {
        let _ = fs::create_dir_all(p);
    }
    if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(&lp) {
        let _ = writeln!(f, "{}", serde_json::to_string(receipt).unwrap_or_default());
    }
}

fn build_status_json(max_usd: f64, max_uncached_tok: u64) -> Value {
    let (tri_h, tri_m, tri_cua) = probe_tricameral_socks();
    let ledger = read_ledger_stats();
    let offload_pct = if ledger.total_lanes > 0 {
        ((ledger.zero_cost_lanes as f64 / ledger.total_lanes as f64) * 1000.0).round() / 10.0
    } else {
        100.0
    };
    let budget_status = if ledger.usd_24h >= max_usd || ledger.uncached_tok_24h >= max_uncached_tok {
        "blocked"
    } else if ledger.usd_24h >= max_usd * 0.8 || ledger.uncached_tok_24h >= (max_uncached_tok * 8) / 10 {
        "warn"
    } else {
        "ok"
    };
    let live_state: Value = fs::read_to_string(fleet_state_path())
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or(Value::Null);

    json!({
        "ok": true,
        "version": VERSION,
        "engine": "wm-fleet-rust",
        "tiers": {
            "tier0_tricameral": { "cost_usd": 0.0, "live": tri_h || tri_m, "huginn": tri_h, "muninn": tri_m, "cua": tri_cua },
            "tier1_local": { "cost_usd": 0.0, "live": true, "bwrap": find_exec("bwrap").is_some() },
            "tier2_grok": { "live": find_exec("wm-grok-swarm").is_some() || find_exec("cursor-agent").is_some() },
            "tier2_hydrogen": { "live": find_exec("agy").is_some() },
            "tier3_neon": { "live": find_exec("agy").is_some(), "requires_opt_in": true }
        },
        "budget": {
            "status": budget_status,
            "usd_24h": (ledger.usd_24h * 10_000.0).round() / 10_000.0,
            "usd_cap": max_usd,
            "usd_total": (ledger.usd_total * 10_000.0).round() / 10_000.0,
            "uncached_tok_24h": ledger.uncached_tok_24h,
            "uncached_tok_cap": max_uncached_tok,
            "uncached_tok_total": ledger.uncached_tok_total
        },
        "totals": {
            "runs": ledger.total_runs,
            "lanes": ledger.total_lanes,
            "zero_cost_lanes": ledger.zero_cost_lanes,
            "local_offload_pct": offload_pct,
            "last_run_id": ledger.last_run_id,
            "last_run_ts": ledger.last_run_ts,
            "last_run_status": ledger.last_run_status
        },
        "live_state": live_state
    })
}

fn print_help() {
    println!("wm-fleet v{VERSION} (native Rust) — Multi-Tier Fleet Router & Pre-Spend Budget Engine");
    println!();
    println!("Usage:");
    println!("  wm-fleet status [--json] [--max-usd N] [--max-uncached-tok N]");
    println!("  wm-fleet budget [--json] [--max-usd N] [--max-uncached-tok N]");
    println!("  wm-fleet plan   [--manifest FILE] [--lane NAME:TIER:SPEC ...] [--max-usd N] [--max-uncached-tok N] [--allow-tier3] [--json]");
    println!("  wm-fleet run    [--manifest FILE] [--lane NAME:TIER:SPEC ...] [--concurrency N] [--timeout N] [--retries N] [--max-usd N] [--max-uncached-tok N] [--allow-tier3] [--confined] [--dry-run] [--json]");
    println!();
    println!("Tiers: auto | tier0-tricameral ($0) | tier1-local ($0) | tier2-grok | tier2-hydrogen | tier3-neon (--allow-tier3)");
    println!("Exit codes: 0=ok, 1=lane/arg error, 2=secret-preflight-blocked, 3=budget-cap-exceeded");
}

fn main() {
    let args: Vec<String> = env::args().skip(1).collect();
    if args.is_empty() || matches!(args[0].as_str(), "-h" | "--help" | "help") {
        print_help();
        return;
    }
    if matches!(args[0].as_str(), "-V" | "--version") {
        println!("wm-fleet {VERSION} (native Rust)");
        return;
    }

    let sub = args[0].as_str();
    let mut manifest: Option<PathBuf> = None;
    let mut inline_lanes: Vec<String> = Vec::new();
    let mut as_json = false;
    let mut dry_run = false;
    let mut confined = false;
    let mut allow_tier3 = false;
    let mut concurrency: usize = 4;
    let mut timeout_sec: u64 = 60;
    let mut retries: usize = 1;
    let mut max_usd: f64 = env::var("WM_FLEET_MAX_USD")
        .ok()
        .and_then(|s| s.parse().ok())
        .unwrap_or(DEFAULT_MAX_USD);
    let mut max_uncached_tok: u64 = env::var("WM_FLEET_MAX_UNCACHED_TOK")
        .ok()
        .and_then(|s| s.parse().ok())
        .unwrap_or(DEFAULT_MAX_UNCACHED_TOK);

    let mut i = 1usize;
    while i < args.len() {
        match args[i].as_str() {
            "--json" => as_json = true,
            "--dry-run" => dry_run = true,
            "--confined" => confined = true,
            "--allow-tier3" => allow_tier3 = true,
            "--manifest" if i + 1 < args.len() => {
                manifest = Some(PathBuf::from(&args[i + 1]));
                i += 1;
            }
            "--lane" if i + 1 < args.len() => {
                inline_lanes.push(args[i + 1].clone());
                i += 1;
            }
            "--concurrency" if i + 1 < args.len() => {
                concurrency = args[i + 1].parse().unwrap_or(4).clamp(1, 16);
                i += 1;
            }
            "--timeout" if i + 1 < args.len() => {
                timeout_sec = args[i + 1].parse().unwrap_or(60).clamp(1, 600);
                i += 1;
            }
            "--retries" if i + 1 < args.len() => {
                retries = args[i + 1].parse().unwrap_or(1).clamp(0, 5);
                i += 1;
            }
            "--max-usd" if i + 1 < args.len() => {
                max_usd = args[i + 1].parse().unwrap_or(DEFAULT_MAX_USD).max(0.0);
                i += 1;
            }
            "--max-uncached-tok" if i + 1 < args.len() => {
                max_uncached_tok = args[i + 1].parse().unwrap_or(DEFAULT_MAX_UNCACHED_TOK);
                i += 1;
            }
            "-h" | "--help" => {
                print_help();
                return;
            }
            other => {
                eprintln!("Unknown argument: {other}");
                std::process::exit(1);
            }
        }
        i += 1;
    }

    match sub {
        "status" | "budget" => {
            let st = build_status_json(max_usd, max_uncached_tok);
            if as_json {
                println!("{}", serde_json::to_string_pretty(&st).unwrap());
            } else {
                let b = &st["budget"];
                let t = &st["totals"];
                let t0 = st["tiers"]["tier0_tricameral"]["live"].as_bool().unwrap_or(false);
                let bwrap = st["tiers"]["tier1_local"]["bwrap"].as_bool().unwrap_or(false);
                println!("wm-fleet v{VERSION} · budget={} (${:.4}/${:.2} 24h · {}/{} unc tok)",
                    b["status"].as_str().unwrap_or("ok"),
                    b["usd_24h"].as_f64().unwrap_or(0.0),
                    b["usd_cap"].as_f64().unwrap_or(max_usd),
                    b["uncached_tok_24h"].as_u64().unwrap_or(0),
                    b["uncached_tok_cap"].as_u64().unwrap_or(max_uncached_tok),
                );
                println!("Tiers: tier0-tricameral={} · tier1-local=LIVE (bwrap={}) · tier2-grok={} · tier2-hydrogen={}",
                    if t0 { "LIVE" } else { "offline" },
                    if bwrap { "yes" } else { "no" },
                    if st["tiers"]["tier2_grok"]["live"].as_bool().unwrap_or(false) { "ready" } else { "off" },
                    if st["tiers"]["tier2_hydrogen"]["live"].as_bool().unwrap_or(false) { "ready" } else { "off" },
                );
                println!("Totals: runs={} · lanes={} · $0 local offload={:.1}%",
                    t["runs"].as_u64().unwrap_or(0),
                    t["lanes"].as_u64().unwrap_or(0),
                    t["local_offload_pct"].as_f64().unwrap_or(100.0),
                );
            }
            return;
        }
        "plan" | "run" => {}
        other => {
            eprintln!("Unknown subcommand '{other}'. Run `wm-fleet --help`.");
            std::process::exit(1);
        }
    }

    let (tri_h, tri_m, _) = probe_tricameral_socks();
    let tri_live = tri_h || tri_m;
    let mut lanes: Vec<LaneSpec> = Vec::new();
    if let Some(ref mf) = manifest {
        match load_manifest_lanes(mf, timeout_sec, confined, tri_live) {
            Ok(ls) => lanes.extend(ls),
            Err(e) => {
                eprintln!("Error: {e}");
                std::process::exit(1);
            }
        }
    }
    for raw in &inline_lanes {
        match parse_inline_lane(raw, timeout_sec, confined, tri_live) {
            Ok(l) => lanes.push(l),
            Err(e) => {
                eprintln!("Error: {e}");
                std::process::exit(1);
            }
        }
    }
    if lanes.is_empty() {
        eprintln!("Error: provide at least one --lane or --manifest.");
        std::process::exit(1);
    }

    // 1. Secret Preflight Guard (fail-closed, exit 2)
    for l in &lanes {
        if let Some(reason) = detect_inline_secret(&l.spec) {
            let err = json!({
                "ok": false,
                "blocked_by": "secret_preflight",
                "lane": l.name,
                "reason": reason
            });
            if as_json {
                println!("{}", serde_json::to_string_pretty(&err).unwrap());
            } else {
                eprintln!("[Secret Preflight Guard] Blocked lane '{}': {reason}. Use environment variables instead of inline credentials.", l.name);
            }
            std::process::exit(2);
        }
    }

    // 2. Tier-3 opt-in & Pre-Spend Budget Gate (fail-closed, exit 3)
    let ledger = read_ledger_stats();
    let est_usd_sum: f64 = lanes.iter().map(|l| l.est_usd).sum();
    let est_tok_sum: u64 = lanes.iter().map(|l| l.est_uncached_tok).sum();
    let projected_usd_24h = ledger.usd_24h + est_usd_sum;
    let projected_tok_24h = ledger.uncached_tok_24h + est_tok_sum;
    let zero_cost_count = lanes.iter().filter(|l| l.tier.is_zero_cost()).count();
    let offload_pct = ((zero_cost_count as f64 / lanes.len() as f64) * 1000.0).round() / 10.0;

    let mut violations: Vec<String> = Vec::new();
    if !allow_tier3 && lanes.iter().any(|l| l.tier == Tier::Tier3Neon) {
        violations.push("tier3-neon lane present without --allow-tier3".into());
    }
    if est_usd_sum > 0.0 && projected_usd_24h > max_usd {
        violations.push(format!(
            "projected 24h spend ${projected_usd_24h:.4} (existing ${:.4} + plan ${est_usd_sum:.4}) exceeds cap ${max_usd:.2}",
            ledger.usd_24h
        ));
    }
    if est_tok_sum > 0 && projected_tok_24h > max_uncached_tok {
        violations.push(format!(
            "projected 24h uncached tokens {projected_tok_24h} (existing {} + plan {est_tok_sum}) exceeds cap {max_uncached_tok}",
            ledger.uncached_tok_24h
        ));
    }

    let lane_plan_json: Vec<Value> = lanes
        .iter()
        .map(|l| {
            json!({
                "name": l.name,
                "tier": l.tier.as_str(),
                "zero_cost": l.tier.is_zero_cost(),
                "est_usd": (l.est_usd * 10_000.0).round() / 10_000.0,
                "est_uncached_tok": l.est_uncached_tok,
                "timeout_sec": l.timeout_sec,
                "confined": l.confined,
            })
        })
        .collect();

    if sub == "plan" || !violations.is_empty() {
        let ok = violations.is_empty();
        let payload = json!({
            "ok": ok,
            "mode": sub,
            "lanes_total": lanes.len(),
            "zero_cost_lanes": zero_cost_count,
            "local_offload_pct": offload_pct,
            "est_usd": (est_usd_sum * 10_000.0).round() / 10_000.0,
            "projected_usd_24h": (projected_usd_24h * 10_000.0).round() / 10_000.0,
            "usd_cap": max_usd,
            "est_uncached_tok": est_tok_sum,
            "projected_tok_24h": projected_tok_24h,
            "uncached_tok_cap": max_uncached_tok,
            "violations": violations,
            "lanes": lane_plan_json,
        });
        if as_json {
            println!("{}", serde_json::to_string_pretty(&payload).unwrap());
        } else {
            println!(
                "Fleet Plan ({} lanes · {:.1}% $0 local · est=${:.4} · {} unc tok · 24h proj=${:.4}/${:.2}): {}",
                lanes.len(),
                offload_pct,
                est_usd_sum,
                est_tok_sum,
                projected_usd_24h,
                max_usd,
                if ok { "BUDGET OK" } else { "BLOCKED" }
            );
            for l in &lanes {
                println!(
                    "  - {:18} | {:17} | ${:.4} | {:6} tok | to={}s{}",
                    l.name,
                    l.tier.as_str(),
                    l.est_usd,
                    l.est_uncached_tok,
                    l.timeout_sec,
                    if l.confined { " [bwrap]" } else { "" }
                );
            }
            for v in &violations {
                eprintln!("[Pre-Spend Budget Gate] BLOCKED: {v}");
            }
        }
        if !ok {
            std::process::exit(3);
        }
        return;
    }

    // 3. Concurrent Multi-Lane Execution (`run`)
    let ts_epoch = unix_now_secs();
    let ts_iso = utc_iso_now();
    let run_id = format!("flt-{}-{}", ts_epoch, std::process::id());
    let wall_start = Instant::now();

    write_state_atomic(&json!({
        "run_id": run_id,
        "status": "running",
        "started_at": ts_iso,
        "dry_run": dry_run,
        "lanes_total": lanes.len(),
        "zero_cost_lanes": zero_cost_count,
        "est_usd": (est_usd_sum * 10_000.0).round() / 10_000.0,
        "usd_cap": max_usd,
        "concurrency": concurrency,
    }));

    let total = lanes.len();
    let next_idx = AtomicUsize::new(0);
    let results: Mutex<Vec<Option<Value>>> = Mutex::new((0..total).map(|_| None).collect());
    // Track micro-USD spent (integer * 1e6) for lock-free circuit breaker
    let spent_micro_usd = Arc::new(AtomicU64::new((ledger.usd_24h * 1_000_000.0) as u64));
    let cap_micro_usd = (max_usd * 1_000_000.0) as u64;
    let circuit_tripped = Arc::new(AtomicBool::new(false));
    let lanes_ref = &lanes;
    let workers = concurrency.min(total);

    let next_ref = &next_idx;
    let res_ref = &results;
    thread::scope(|s| {
        for _ in 0..workers {
            let spent_ref = Arc::clone(&spent_micro_usd);
            let trip_ref = Arc::clone(&circuit_tripped);
            s.spawn(move || loop {
                let idx = next_ref.fetch_add(1, Ordering::Relaxed);
                if idx >= total {
                    break;
                }
                let lane = &lanes_ref[idx];
                let lane_micro = (lane.est_usd * 1_000_000.0) as u64;
                if !lane.tier.is_zero_cost() {
                    let prev = spent_ref.fetch_add(lane_micro, Ordering::SeqCst);
                    if prev + lane_micro > cap_micro_usd || trip_ref.load(Ordering::Relaxed) {
                        trip_ref.store(true, Ordering::Relaxed);
                        spent_ref.fetch_sub(lane_micro, Ordering::SeqCst);
                        let row = json!({
                            "name": lane.name,
                            "tier": lane.tier.as_str(),
                            "status": "budget_tripped",
                            "exit_code": 3,
                            "timed_out": false,
                            "attempts": 0,
                            "duration_ms": 0,
                            "actual_usd": 0.0,
                            "actual_uncached_tok": 0,
                            "output": "Skipped by mid-run pre-spend circuit breaker",
                        });
                        if let Ok(mut g) = res_ref.lock() {
                            g[idx] = Some(row);
                        }
                        continue;
                    }
                }

                let mut active_tier = lane.tier.clone();
                let mut attempts = 0usize;
                let mut exit_code = 1i32;
                let mut timed_out = false;
                let mut dur_ms = 0u64;
                let mut preview = String::new();

                for attempt in 0..=retries {
                    attempts = attempt + 1;
                    let (ec, to, dm, out) = execute_lane_once(lane, &active_tier, dry_run);
                    exit_code = ec;
                    timed_out = to;
                    dur_ms += dm;
                    preview = out;
                    if ec == 0 && !to {
                        break;
                    }
                    if attempt == 0 {
                        if let Some(ref fb) = lane.fallback {
                            active_tier = fb.clone();
                        }
                    }
                    if attempt < retries {
                        let backoff_ms = 200u64.saturating_mul(1u64 << attempt.min(4));
                        thread::sleep(Duration::from_millis(backoff_ms));
                    }
                }

                let passed = exit_code == 0 && !timed_out;
                let actual_usd = if dry_run || active_tier.is_zero_cost() { 0.0 } else { lane.est_usd };
                let actual_tok = if dry_run || active_tier.is_zero_cost() { 0 } else { lane.est_uncached_tok };
                let status_str = if timed_out {
                    "timeout"
                } else if passed {
                    "pass"
                } else {
                    "fail"
                };

                let row = json!({
                    "name": lane.name,
                    "tier": active_tier.as_str(),
                    "status": status_str,
                    "exit_code": exit_code,
                    "timed_out": timed_out,
                    "attempts": attempts,
                    "duration_ms": dur_ms,
                    "actual_usd": (actual_usd * 10_000.0).round() / 10_000.0,
                    "actual_uncached_tok": actual_tok,
                    "output": preview,
                });
                if let Ok(mut g) = res_ref.lock() {
                    g[idx] = Some(row);
                }
            });
        }
    });

    let wall_ms = wall_start.elapsed().as_millis() as u64;
    let lane_outcomes: Vec<Value> = results
        .into_inner()
        .unwrap_or_default()
        .into_iter()
        .flatten()
        .collect();
    let passed_cnt = lane_outcomes
        .iter()
        .filter(|r| r.get("status").and_then(|x| x.as_str()) == Some("pass"))
        .count();
    let failed_cnt = lane_outcomes.len() - passed_cnt;
    let actual_usd: f64 = lane_outcomes
        .iter()
        .filter_map(|r| r.get("actual_usd").and_then(|x| x.as_f64()))
        .sum();
    let actual_tok: u64 = lane_outcomes
        .iter()
        .filter_map(|r| r.get("actual_uncached_tok").and_then(|x| x.as_u64()))
        .sum();
    let run_status = if failed_cnt == 0 {
        if dry_run { "dry_run_ok" } else { "pass" }
    } else if passed_cnt > 0 {
        "partial"
    } else {
        "fail"
    };

    let mut receipt_core = Map::new();
    receipt_core.insert("schema".into(), json!("wm-fleet-receipt/1.0"));
    receipt_core.insert("run_id".into(), json!(run_id));
    receipt_core.insert("ts".into(), json!(ts_iso));
    receipt_core.insert("ts_epoch".into(), json!(ts_epoch));
    receipt_core.insert("status".into(), json!(run_status));
    receipt_core.insert("dry_run".into(), json!(dry_run));
    receipt_core.insert("wall_ms".into(), json!(wall_ms));
    receipt_core.insert("lanes_total".into(), json!(lanes.len()));
    receipt_core.insert("lanes_passed".into(), json!(passed_cnt));
    receipt_core.insert("lanes_failed".into(), json!(failed_cnt));
    receipt_core.insert("zero_cost_lanes".into(), json!(zero_cost_count));
    receipt_core.insert("local_offload_pct".into(), json!(offload_pct));
    receipt_core.insert("est_usd".into(), json!((est_usd_sum * 10_000.0).round() / 10_000.0));
    receipt_core.insert("actual_usd".into(), json!((actual_usd * 10_000.0).round() / 10_000.0));
    receipt_core.insert("actual_uncached_tok".into(), json!(actual_tok));
    receipt_core.insert("usd_cap".into(), json!(max_usd));
    let canon = canonical_json(&Value::Object(receipt_core.clone()));
    let receipt_sha256 = sha256_hex(canon.as_bytes());
    receipt_core.insert("receipt_sha256".into(), json!(receipt_sha256));
    let receipt_val = Value::Object(receipt_core);

    append_receipt(&receipt_val);
    write_state_atomic(&json!({
        "run_id": run_id,
        "status": run_status,
        "finished_at": utc_iso_now(),
        "dry_run": dry_run,
        "wall_ms": wall_ms,
        "lanes_total": lanes.len(),
        "lanes_passed": passed_cnt,
        "lanes_failed": failed_cnt,
        "zero_cost_lanes": zero_cost_count,
        "local_offload_pct": offload_pct,
        "actual_usd": (actual_usd * 10_000.0).round() / 10_000.0,
        "usd_cap": max_usd,
        "receipt_sha256": receipt_sha256,
    }));

    let full_out = json!({
        "ok": failed_cnt == 0,
        "receipt": receipt_val,
        "lanes": lane_outcomes,
    });

    if as_json {
        println!("{}", serde_json::to_string_pretty(&full_out).unwrap());
    } else {
        println!(
            "Fleet Run {} [{}] {}/{} passed (wall={}ms · {:.1}% $0 local · actual=${:.4} · sha256={})",
            run_id,
            run_status,
            passed_cnt,
            lanes.len(),
            wall_ms,
            offload_pct,
            actual_usd,
            &receipt_sha256[..12]
        );
        for r in &lane_outcomes {
            let st = r["status"].as_str().unwrap_or("?");
            let nm = r["name"].as_str().unwrap_or("?");
            let tr = r["tier"].as_str().unwrap_or("?");
            let dm = r["duration_ms"].as_u64().unwrap_or(0);
            let out = r["output"].as_str().unwrap_or("");
            let one_line: String = out.lines().next().unwrap_or("").chars().take(110).collect();
            println!("  - [{st:6} {dm:4}ms] {nm:16} ({tr}) {one_line}");
        }
    }

    if failed_cnt > 0 {
        std::process::exit(1);
    }
}
