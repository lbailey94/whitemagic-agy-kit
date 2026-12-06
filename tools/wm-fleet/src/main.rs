//! wm-fleet — Native Rust Multi-Tier Fleet Router, GAS-v2 Merit Engine & Pre-Spend Budget Rail (v4.13.0)
//!
//! Combines `ghuntley/underclass`-style single-binary concurrent lane coordination,
//! `mozilla-ai/otari`-style fail-closed pre-spend budget rails, and **GAS-v2**
//! (Edict contract + disjoint scope gate, Qin 20-Rank empirical merit routing,
//! Lakshmi `vitals.json` Critical refusal + No-Flip-Above-80k, and `gas-beacon/1.0` bus)
//! across the 4-Tier Sovereign Compute Pyramid:
//!   - tier0-tricameral ($0.00): Safe-Rust local Huginn/Muninn/Valkyrie sockets
//!   - tier1-local      ($0.00): local shell / bwrap-confined / codegraph / squeeze
//!   - tier2-grok       (paid) : wm-grok-fleet (ask/patch) / wm-grok-swarm fallback / cursor-agent
//!   - tier2-hydrogen   (paid) : agy Gemini 4 Hydrogen
//!   - tier3-neon       (paid) : agy Gemini 4 Neon (explicit --allow-tier3 required, <80k only)

mod army;
mod containment;
mod duel;
mod immortal;
mod scouts;

use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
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

const VERSION: &str = "4.14.0";
const DEFAULT_MAX_USD: f64 = 5.0;
const DEFAULT_MAX_UNCACHED_TOK: u64 = 250_000;
const DEFAULT_MAX_CTX_TOK: u64 = 80_000;
const CRITICAL_CTX_TOK: u64 = 200_000;
const PRIOR_PSEUDO_WEIGHT: f64 = 2.0;

const QIN_RANKS: [&str; 20] = [
    "Gongshi", "Shangzao", "Zanniao", "Bugeng", "Dafu",
    "Guandafu", "Gongdafu", "Gongcheng", "Wudafu", "Zuo Shuzhang",
    "You Shuzhang", "Zuo Geng", "Zhong Geng", "You Geng", "Shao Shangzao",
    "Da Liangzao", "Siche Shuzhang", "Da Shuzhang", "Guanneihou", "Chehou",
];

pub(crate) fn home_dir() -> PathBuf {
    env::var("HOME")
        .or_else(|_| env::var("USERPROFILE"))
        .map(PathBuf::from)
        .unwrap_or_else(|_| PathBuf::from("/tmp"))
}

fn collapse_clip(raw: &str, max_chars: usize) -> String {
    let collapsed = raw.split_whitespace().collect::<Vec<_>>().join(" ");
    collapsed.chars().take(max_chars).collect()
}

fn resolve_braid_db_path() -> PathBuf {
    for key in ["SANGHA_IDE_DB", "WM_IDE_CHAT_DB"] {
        if let Ok(raw) = env::var(key) {
            let trimmed = raw.trim();
            if !trimmed.is_empty() {
                return PathBuf::from(trimmed);
            }
        }
    }
    home_dir().join(".local/state/sangha/ide_chat.db")
}

pub(crate) fn resolve_braid_edict_id(flag: Option<&str>, mission_id: Option<&str>, run_id: &str) -> String {
    let from_env = env::var("WM_EDICT_ID").unwrap_or_default();
    for raw in [flag.unwrap_or(""), from_env.as_str(), mission_id.unwrap_or(""), run_id] {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            return trimmed.to_string();
        }
    }
    String::new()
}

fn braid_evidence(diff_sha: &str, evidence: &str) -> String {
    let sha: String = diff_sha.trim().chars().take(64).collect();
    let prefix = format!("verify_rc=0 diff_sha={sha}");
    let extra = collapse_clip(evidence, 200);
    let combined = if extra.is_empty() {
        prefix.clone()
    } else if extra.contains("verify_rc=0") && extra.contains("diff_sha=") {
        extra
    } else {
        format!("{prefix} {extra}")
    };
    let clipped = collapse_clip(&combined, 200);
    if clipped.contains("verify_rc=0") && clipped.contains("diff_sha=") {
        clipped
    } else {
        collapse_clip(&prefix, 200)
    }
}

const BRAID_COMPLETION_PY: &str = r#"
import os, sqlite3, sys
from datetime import datetime, timedelta, timezone

def clip(text, limit):
    return " ".join((text or "").split())[:limit]

def main():
    db = os.environ.get("WM_DB_PATH", "").strip()
    eid = os.environ.get("WM_EDICT_ID", "").strip()
    fact = clip(os.environ.get("WM_FACT", ""), 240)
    evidence = clip(os.environ.get("WM_EVIDENCE", ""), 200)
    verified_by = clip(os.environ.get("WM_VERIFIED_BY", ""), 64)
    if not db or not eid or not fact or not evidence or not verified_by:
        return
    if "verify_rc=0" not in evidence or "diff_sha=" not in evidence:
        return
    if not os.path.isfile(db):
        return
    con = sqlite3.connect(db, timeout=5.0)
    try:
        con.execute("PRAGMA busy_timeout=4000")
        names = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "subscription_events" not in names or "fleet_discoveries" not in names:
            return
        now_us = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        now_s = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        expires = (datetime.now(timezone.utc) + timedelta(hours=48)).isoformat(timespec="seconds").replace("+00:00", "Z")
        trigger = "edict:done:" + eid
        key = clip("edict:" + eid, 100)
        detail = evidence[:500]
        con.execute(
            "INSERT INTO subscription_events(trigger_expr, detail, created_at, consumed) VALUES (?, ?, ?, 0)",
            (trigger, detail, now_us),
        )
        params = (key, fact, evidence, verified_by, now_s, now_s, expires)
        try:
            con.execute(
                "INSERT INTO fleet_discoveries(key, fact, domain, evidence, verified_by, status, created_at, updated_at, expires_at) "
                "VALUES (?, ?, 'fleet', ?, ?, 'verified', ?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET fact=excluded.fact, domain='fleet', evidence=excluded.evidence, "
                "verified_by=excluded.verified_by, status='verified', updated_at=excluded.updated_at, expires_at=excluded.expires_at",
                params,
            )
        except sqlite3.OperationalError:
            found = con.execute("SELECT 1 FROM fleet_discoveries WHERE key = ?", (key,)).fetchone()
            if found:
                con.execute(
                    "UPDATE fleet_discoveries SET fact=?, domain='fleet', evidence=?, verified_by=?, status='verified', updated_at=?, expires_at=? WHERE key=?",
                    (fact, evidence, verified_by, now_s, expires, key),
                )
            else:
                con.execute(
                    "INSERT INTO fleet_discoveries(key, fact, domain, evidence, verified_by, status, created_at, updated_at, expires_at) "
                    "VALUES (?, ?, 'fleet', ?, ?, 'verified', ?, ?, ?)",
                    params,
                )
        con.commit()
    finally:
        con.close()

try:
    main()
except Exception:
    sys.exit(0)
"#;

fn run_braid_python(db: &Path, edict_id: &str, fact: &str, evidence: &str, verified_by: &str) {
    let mut cmd = Command::new("python3");
    cmd.arg("-c")
        .arg(BRAID_COMPLETION_PY)
        .env("WM_DB_PATH", db)
        .env("WM_EDICT_ID", edict_id)
        .env("WM_FACT", fact)
        .env("WM_EVIDENCE", evidence)
        .env("WM_VERIFIED_BY", verified_by)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    let mut child = match cmd.spawn() {
        Ok(child) => child,
        Err(_) => return,
    };
    let start = Instant::now();
    let limit = Duration::from_secs_f64(5.0);
    loop {
        match child.try_wait() {
            Ok(Some(_)) => return,
            Ok(None) if start.elapsed() >= limit => {
                let _ = child.kill();
                let _ = child.wait();
                return;
            }
            Ok(None) => thread::sleep(Duration::from_millis(20)),
            Err(_) => return,
        }
    }
}

/// Record a verified fleet completion on the Sangha IDE bus.
/// Missing databases, missing tables, and nonzero verify codes are fail-quiet.
pub fn emit_braid_completion(
    edict_id: &str,
    lane_kind: &str,
    tier: &str,
    verify_rc: i32,
    diff_sha: &str,
    evidence: &str,
) {
    if verify_rc != 0 || edict_id.trim().is_empty() {
        return;
    }
    let db_path = resolve_braid_db_path();
    if !db_path.is_file() {
        return;
    }
    let eid = edict_id.trim();
    let lane = lane_kind.trim();
    let tier_s = tier.trim();
    let fact = collapse_clip(&format!("{lane} completed edict {eid} on {tier_s}"), 240);
    let ev = braid_evidence(diff_sha, evidence);
    let verified_by = collapse_clip(&format!("wm-fleet:{lane}:{tier_s}"), 64);
    if fact.is_empty() || ev.is_empty() || verified_by.is_empty() {
        return;
    }
    run_braid_python(&db_path, eid, &fact, &ev, &verified_by);
}

pub(crate) fn handoff_cache_dir() -> PathBuf {
    env::var("WM_HANDOFF_CACHE_DIR")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| home_dir().join(".cache/wm-handoff"))
}

fn fleet_state_path() -> PathBuf {
    handoff_cache_dir().join("fleet_state.json")
}

fn sanitize_conv_id(conv_id: &str) -> String {
    conv_id
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || *c == '_' || *c == '-')
        .take(20)
        .collect()
}

fn vitals_path_in(cache_dir: &Path, conv: Option<&str>) -> PathBuf {
    if let Some(cid) = conv {
        let san = sanitize_conv_id(cid);
        if !san.is_empty() {
            let p = cache_dir.join(format!("vitals_{san}.json"));
            if p.is_file() {
                return p;
            }
        }
    }
    cache_dir.join("vitals.json")
}

pub(crate) fn vitals_path_for(conv: Option<&str>) -> PathBuf {
    vitals_path_in(&handoff_cache_dir(), conv)
}

pub(crate) fn resolve_env_conv_id() -> Option<String> {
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

#[allow(dead_code)]
fn vitals_path() -> PathBuf {
    vitals_path_for(None)
}

fn fleet_ledger_path() -> PathBuf {
    env::var("WM_FLEET_LEDGER")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| home_dir().join(".local/share/whitemagic/fleet_ledger.jsonl"))
}

pub(crate) fn sim_ledger_path() -> PathBuf {
    env::var("WM_SIM_LEDGER")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| home_dir().join(".local/share/whitemagic/sim_ledger.jsonl"))
}

pub(crate) fn agy_telemetry_path() -> PathBuf {
    env::var("WM_AGY_TELEMETRY")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| home_dir().join(".local/share/whitemagic/agy_telemetry.jsonl"))
}

pub(crate) fn fleet_beacons_path() -> PathBuf {
    env::var("WM_FLEET_BEACONS")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| home_dir().join(".local/share/whitemagic/fleet_beacons.jsonl"))
}

fn unix_now_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

pub(crate) fn epoch_secs() -> u64 {
    unix_now_secs()
}

pub(crate) fn utc_iso_now() -> String {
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

pub(crate) fn sha256_hex(bytes: &[u8]) -> String {
    let mut h = Sha256::new();
    h.update(bytes);
    let dig = h.finalize();
    let mut s = String::with_capacity(64);
    for b in dig {
        s.push_str(&format!("{b:02x}"));
    }
    s
}

pub(crate) fn canonical_json(v: &Value) -> String {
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

pub(crate) fn probe_tricameral_socks() -> (bool, bool, bool) {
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

pub(crate) fn find_exec(name: &str) -> Option<PathBuf> {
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

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub(crate) enum Tier {
    Tier0Tricameral,
    Tier1Local,
    Tier2Grok,
    Tier2Hydrogen,
    Tier3Neon,
}

impl Tier {
    const ALL: [Tier; 5] = [
        Tier::Tier0Tricameral,
        Tier::Tier1Local,
        Tier::Tier2Grok,
        Tier::Tier2Hydrogen,
        Tier::Tier3Neon,
    ];

    pub(crate) fn as_str(&self) -> &'static str {
        match self {
            Tier::Tier0Tricameral => "tier0-tricameral",
            Tier::Tier1Local => "tier1-local",
            Tier::Tier2Grok => "tier2-grok",
            Tier::Tier2Hydrogen => "tier2-hydrogen",
            Tier::Tier3Neon => "tier3-neon",
        }
    }

    pub(crate) fn default_model(&self) -> &'static str {
        match self {
            Tier::Tier0Tricameral => "huginn-s0",
            Tier::Tier1Local => "local-shell",
            Tier::Tier2Grok => "grok-4.7",
            Tier::Tier2Hydrogen => "gemini-4-hydrogen-high",
            Tier::Tier3Neon => "gemini-4-neon-high",
        }
    }

    fn is_zero_cost(&self) -> bool {
        matches!(self, Tier::Tier0Tricameral | Tier::Tier1Local)
    }

    fn is_paid_llm(&self) -> bool {
        matches!(self, Tier::Tier2Grok | Tier::Tier2Hydrogen | Tier::Tier3Neon)
    }

    /// Cold-start priors: tricameral $0 (0.90) > local $0 (0.88) > grok-4.7 (0.7925) > hydrogen-high (0.7288) > neon <80k (0.5935)
    fn cold_start_prior(&self) -> (f64, f64) {
        match self {
            Tier::Tier0Tricameral => (0.90, 0.0),
            Tier::Tier1Local => (0.88, 0.0),
            Tier::Tier2Grok => (0.84, 6.0),
            Tier::Tier2Hydrogen => (0.86, 18.0),
            Tier::Tier3Neon => (0.92, 55.0),
        }
    }

    fn from_model_name(raw: &str) -> Option<Self> {
        let low = raw.trim().to_ascii_lowercase();
        if low.is_empty() {
            return None;
        }
        if low.contains("neon") || low.contains("tier3") {
            Some(Tier::Tier3Neon)
        } else if low.contains("hydrogen") || low.contains("tier2-hydrogen") {
            Some(Tier::Tier2Hydrogen)
        } else if low.contains("grok") || low.contains("cursor") || low.contains("tier2-grok") {
            Some(Tier::Tier2Grok)
        } else if low.contains("huginn")
            || low.contains("muninn")
            || low.contains("tricameral")
            || low.contains("valkyrie")
            || low.contains("tier0")
        {
            Some(Tier::Tier0Tricameral)
        } else if low.contains("local") || low.contains("shell") || low.contains("tier1") {
            Some(Tier::Tier1Local)
        } else {
            None
        }
    }

    pub(crate) fn parse(raw: &str, spec: &str, tricameral_live: bool) -> Result<Self, String> {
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
    archetype: String,
    scope_paths: Vec<String>,
    verify_cmd: Option<String>,
    merit_score: f64,
    model: String,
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
    let (prior_pass, prior_k) = tier.cold_start_prior();
    Ok(LaneSpec {
        name,
        model: tier.default_model().to_string(),
        merit_score: compute_merit_score(prior_pass, prior_k),
        tier,
        spec,
        preset,
        cwd: None,
        timeout_sec: default_timeout,
        confined,
        fallback: None,
        est_usd,
        est_uncached_tok,
        archetype: "general".into(),
        scope_paths: Vec::new(),
        verify_cmd: None,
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
            .or_else(|| obj.get("task"))
            .and_then(|v| v.as_str())
            .map(|s| s.trim().to_string())
            .unwrap_or_default();
        if spec.is_empty() {
            return Err(format!("lanes[{idx}] ('{name}') missing 'command' or 'prompt'"));
        }
        let tier_raw = obj
            .get("tier")
            .or_else(|| obj.get("preferred_tier"))
            .and_then(|v| v.as_str())
            .unwrap_or("auto");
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
            .or_else(|| obj.get("budget_tok"))
            .and_then(|v| v.as_u64())
            .unwrap_or(est_uncached_tok);
        let archetype = obj
            .get("archetype")
            .and_then(|v| v.as_str())
            .unwrap_or("general")
            .to_string();
        let scope_paths = obj
            .get("scope_paths")
            .and_then(|v| v.as_array())
            .map(|a| a.iter().filter_map(|x| x.as_str().map(str::to_string)).collect())
            .unwrap_or_default();
        let verify_cmd = obj.get("verify_cmd").and_then(|v| v.as_str()).map(str::to_string);
        let (prior_pass, prior_k) = tier.cold_start_prior();
        out.push(LaneSpec {
            name,
            model: tier.default_model().to_string(),
            merit_score: compute_merit_score(prior_pass, prior_k),
            tier,
            spec,
            preset,
            cwd,
            timeout_sec,
            confined,
            fallback,
            est_usd,
            est_uncached_tok,
            archetype,
            scope_paths,
            verify_cmd,
        });
    }
    Ok(out)
}

// ---------- GAS-v2: Standardized Edict Contract & Disjoint Scope Gate ----------

#[derive(Clone, Debug)]
struct EdictLane {
    name: String,
    scope_paths: Vec<String>,
    task: String,
    archetype: String,
    verify_cmd: Option<String>,
    budget_tok: u64,
    preferred_tier: String,
    preset: String,
    cwd: Option<String>,
    timeout_sec: Option<u64>,
    confined: Option<bool>,
}

#[derive(Clone, Debug)]
struct EdictSpec {
    edict_id: String,
    goal: String,
    repo: Option<String>,
    verify_cmd: Option<String>,
    max_uncached_tok: u64,
    max_ctx_tok: u64,
    allow_neon_above_80k: bool,
    lanes: Vec<EdictLane>,
}

fn strip_yaml_comment(line: &str) -> &str {
    let mut in_single = false;
    let mut in_double = false;
    let bytes = line.as_bytes();
    for (idx, &b) in bytes.iter().enumerate() {
        match b {
            b'\'' if !in_double => in_single = !in_single,
            b'"' if !in_single && (idx == 0 || bytes[idx - 1] != b'\\') => in_double = !in_double,
            b'#' if !in_single && !in_double => {
                if idx == 0 || bytes[idx - 1].is_ascii_whitespace() {
                    return &line[..idx];
                }
            }
            _ => {}
        }
    }
    line
}

fn unquote_yaml_scalar(raw: &str) -> String {
    let s = raw.trim();
    if s.len() >= 2 && s.starts_with('"') && s.ends_with('"') {
        serde_json::from_str::<String>(s).unwrap_or_else(|_| s[1..s.len() - 1].to_string())
    } else if s.len() >= 2 && s.starts_with('\'') && s.ends_with('\'') {
        s[1..s.len() - 1].replace("''", "'")
    } else {
        s.to_string()
    }
}

fn parse_yaml_scalar_value(raw: &str) -> Value {
    let s = raw.trim();
    if s.is_empty() || s == "null" || s == "~" {
        return Value::Null;
    }
    if s.starts_with('[') && s.ends_with(']') {
        let inner = &s[1..s.len() - 1];
        let mut items = Vec::new();
        let mut cur = String::new();
        let mut in_s = false;
        let mut in_d = false;
        for ch in inner.chars() {
            match ch {
                '\'' if !in_d => { in_s = !in_s; cur.push(ch); }
                '"' if !in_s => { in_d = !in_d; cur.push(ch); }
                ',' if !in_s && !in_d => {
                    let t = cur.trim();
                    if !t.is_empty() {
                        items.push(Value::String(unquote_yaml_scalar(t)));
                    }
                    cur.clear();
                }
                _ => cur.push(ch),
            }
        }
        let t = cur.trim();
        if !t.is_empty() {
            items.push(Value::String(unquote_yaml_scalar(t)));
        }
        return Value::Array(items);
    }
    if (s.starts_with('"') && s.ends_with('"')) || (s.starts_with('\'') && s.ends_with('\'')) {
        return Value::String(unquote_yaml_scalar(s));
    }
    if s.eq_ignore_ascii_case("true") {
        return Value::Bool(true);
    }
    if s.eq_ignore_ascii_case("false") {
        return Value::Bool(false);
    }
    if let Ok(n) = s.parse::<u64>() {
        return json!(n);
    }
    if let Ok(n) = s.parse::<i64>() {
        return json!(n);
    }
    if let Ok(f) = s.parse::<f64>() {
        if f.is_finite() {
            return json!(f);
        }
    }
    Value::String(s.to_string())
}

fn split_yaml_kv(text: &str) -> Option<(String, String)> {
    let bytes = text.as_bytes();
    let mut colon_pos = None;
    for (idx, &b) in bytes.iter().enumerate() {
        if b == b':' && (idx + 1 == bytes.len() || bytes[idx + 1].is_ascii_whitespace()) {
            colon_pos = Some(idx);
            break;
        }
        if !(b.is_ascii_alphanumeric() || b == b'_' || b == b'-') {
            return None;
        }
    }
    let pos = colon_pos?;
    let key = text[..pos].trim().to_string();
    if key.is_empty() {
        return None;
    }
    let val = text[pos + 1..].trim().to_string();
    Some((key, val))
}

fn parse_minimal_yaml_edict(raw: &str) -> Result<Value, String> {
    let mut root = Map::new();
    let mut lanes: Vec<Map<String, Value>> = Vec::new();
    let mut in_lanes = false;
    let mut active_list_key: Option<(usize, String)> = None; // (indent, key inside current lane)
    let mut block_scalar: Option<(usize, bool, String, Vec<String>)> = None; // (base_indent, in_lane, key, lines)

    let flush_block = |bs: &mut Option<(usize, bool, String, Vec<String>)>,
                       root: &mut Map<String, Value>,
                       lanes: &mut Vec<Map<String, Value>>| {
        if let Some((_, in_lane, key, lines)) = bs.take() {
            let joined = lines.join("\n").trim_end().to_string();
            if in_lane {
                if let Some(last) = lanes.last_mut() {
                    last.insert(key, Value::String(joined));
                }
            } else {
                root.insert(key, Value::String(joined));
            }
        }
    };

    for (line_no, orig) in raw.lines().enumerate() {
        let indent = orig.bytes().take_while(|&b| b == b' ').count();
        if let Some((base_indent, _, _, ref mut lines)) = block_scalar {
            if orig.trim().is_empty() {
                lines.push(String::new());
                continue;
            }
            if indent > base_indent {
                lines.push(orig[base_indent.min(orig.len())..].trim_start().to_string());
                continue;
            } else {
                flush_block(&mut block_scalar, &mut root, &mut lanes);
            }
        }

        let clean = strip_yaml_comment(orig).trim_end();
        let trimmed = clean.trim();
        if trimmed.is_empty() || trimmed == "---" || trimmed == "..." {
            continue;
        }

        if let Some((list_indent, ref key)) = active_list_key.clone() {
            if indent >= list_indent && trimmed.starts_with("- ") {
                let item = unquote_yaml_scalar(trimmed[2..].trim());
                if let Some(last) = lanes.last_mut() {
                    let entry = last.entry(key.clone()).or_insert_with(|| Value::Array(Vec::new()));
                    if let Value::Array(arr) = entry {
                        arr.push(Value::String(item));
                    }
                }
                continue;
            } else if indent <= list_indent {
                active_list_key = None;
            }
        }

        if indent == 0 {
            in_lanes = false;
            let Some((k, v)) = split_yaml_kv(trimmed) else {
                return Err(format!("YAML syntax error at line {}: '{trimmed}'", line_no + 1));
            };
            if k == "lanes" {
                in_lanes = true;
                if v == "[]" {
                    in_lanes = false;
                }
            } else if v == "|" || v == ">" {
                block_scalar = Some((indent, false, k, Vec::new()));
            } else {
                root.insert(k, parse_yaml_scalar_value(&v));
            }
            continue;
        }

        if in_lanes {
            if let Some(rest) = trimmed.strip_prefix("- ") {
                let mut lane = Map::new();
                let rest_t = rest.trim();
                if !rest_t.is_empty() {
                    let Some((k, v)) = split_yaml_kv(rest_t) else {
                        return Err(format!("Invalid lane entry at line {}: '{trimmed}'", line_no + 1));
                    };
                    if v == "|" || v == ">" {
                        lanes.push(lane);
                        block_scalar = Some((indent + 2, true, k, Vec::new()));
                        continue;
                    } else if v.is_empty() {
                        lane.insert(k.clone(), Value::Array(Vec::new()));
                        lanes.push(lane);
                        active_list_key = Some((indent + 2, k));
                        continue;
                    } else {
                        lane.insert(k, parse_yaml_scalar_value(&v));
                    }
                }
                lanes.push(lane);
            } else if trimmed == "-" {
                lanes.push(Map::new());
            } else if let Some((k, v)) = split_yaml_kv(trimmed) {
                if lanes.is_empty() {
                    return Err(format!("Lane field '{k}' at line {} before first '- ' item", line_no + 1));
                }
                if v == "|" || v == ">" {
                    block_scalar = Some((indent, true, k, Vec::new()));
                } else if v.is_empty() {
                    if let Some(last) = lanes.last_mut() {
                        last.insert(k.clone(), Value::Array(Vec::new()));
                    }
                    active_list_key = Some((indent, k));
                } else if let Some(last) = lanes.last_mut() {
                    last.insert(k, parse_yaml_scalar_value(&v));
                }
            } else {
                return Err(format!("Unrecognized YAML line {}: '{trimmed}'", line_no + 1));
            }
        } else {
            return Err(format!("Unexpected indented line {}: '{trimmed}'", line_no + 1));
        }
    }
    flush_block(&mut block_scalar, &mut root, &mut lanes);
    root.insert("lanes".into(), Value::Array(lanes.into_iter().map(Value::Object).collect()));
    Ok(Value::Object(root))
}

fn edict_from_value(val: &Value) -> Result<EdictSpec, String> {
    let obj = val.as_object().ok_or_else(|| "Edict root must be a YAML/JSON object".to_string())?;
    let edict_id = obj
        .get("edict_id")
        .and_then(|v| v.as_str())
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| format!("edict-{}", unix_now_secs()));
    let goal = obj
        .get("goal")
        .and_then(|v| v.as_str())
        .map(|s| s.trim().to_string())
        .unwrap_or_default();
    let repo = obj
        .get("repo")
        .and_then(|v| v.as_str())
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty());
    let verify_cmd = obj
        .get("verify_cmd")
        .and_then(|v| v.as_str())
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty());
    let max_uncached_tok = obj
        .get("max_uncached_tok")
        .and_then(|v| v.as_u64())
        .unwrap_or(DEFAULT_MAX_UNCACHED_TOK);
    let max_ctx_tok = obj
        .get("max_ctx_tok")
        .and_then(|v| v.as_u64())
        .unwrap_or(DEFAULT_MAX_CTX_TOK);
    let allow_neon_above_80k = obj
        .get("allow_neon_above_80k")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);

    let lanes_arr = obj
        .get("lanes")
        .and_then(|v| v.as_array())
        .ok_or_else(|| "Edict must contain a 'lanes' array".to_string())?;
    if lanes_arr.is_empty() {
        return Err("Edict 'lanes' array must not be empty".into());
    }
    let mut lanes = Vec::with_capacity(lanes_arr.len());
    for (idx, item) in lanes_arr.iter().enumerate() {
        let lo = item.as_object().ok_or_else(|| format!("edict.lanes[{idx}] must be an object"))?;
        let name = lo
            .get("name")
            .and_then(|v| v.as_str())
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| format!("lane-{}", idx + 1));
        let task = lo
            .get("task")
            .or_else(|| lo.get("command"))
            .or_else(|| lo.get("prompt"))
            .or_else(|| lo.get("spec"))
            .and_then(|v| v.as_str())
            .map(|s| s.trim().to_string())
            .unwrap_or_default();
        if task.is_empty() {
            return Err(format!("edict.lanes[{idx}] ('{name}') missing 'task'"));
        }
        let scope_paths: Vec<String> = match lo.get("scope_paths") {
            Some(Value::Array(arr)) => arr
                .iter()
                .filter_map(|v| v.as_str().map(|s| s.trim().to_string()))
                .filter(|s| !s.is_empty())
                .collect(),
            Some(Value::String(s)) if !s.trim().is_empty() => vec![s.trim().to_string()],
            _ => Vec::new(),
        };
        let archetype = lo
            .get("archetype")
            .and_then(|v| v.as_str())
            .map(|s| s.trim().to_ascii_lowercase())
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| "general".into());
        let l_verify = lo
            .get("verify_cmd")
            .and_then(|v| v.as_str())
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .or_else(|| verify_cmd.clone());
        let budget_tok = lo.get("budget_tok").and_then(|v| v.as_u64()).unwrap_or(0);
        let preferred_tier = lo
            .get("preferred_tier")
            .or_else(|| lo.get("tier"))
            .and_then(|v| v.as_str())
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| "auto".into());
        let preset = lo
            .get("preset")
            .and_then(|v| v.as_str())
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| "synthesis".into());
        let cwd = lo
            .get("cwd")
            .and_then(|v| v.as_str())
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .or_else(|| repo.clone());
        let timeout_sec = lo.get("timeout_sec").and_then(|v| v.as_u64());
        let confined = lo.get("confined").and_then(|v| v.as_bool());
        lanes.push(EdictLane {
            name,
            scope_paths,
            task,
            archetype,
            verify_cmd: l_verify,
            budget_tok,
            preferred_tier,
            preset,
            cwd,
            timeout_sec,
            confined,
        });
    }
    Ok(EdictSpec {
        edict_id,
        goal,
        repo,
        verify_cmd,
        max_uncached_tok,
        max_ctx_tok,
        allow_neon_above_80k,
        lanes,
    })
}

fn parse_edict_str(raw: &str) -> Result<EdictSpec, String> {
    let trimmed = raw.trim_start();
    let val = if trimmed.starts_with('{') {
        serde_json::from_str::<Value>(trimmed).map_err(|e| format!("Invalid JSON edict: {e}"))?
    } else {
        parse_minimal_yaml_edict(raw)?
    };
    edict_from_value(&val)
}

fn load_edict_file(path: &Path) -> Result<EdictSpec, String> {
    let raw = fs::read_to_string(path).map_err(|e| format!("Failed reading edict {}: {e}", path.display()))?;
    parse_edict_str(&raw).map_err(|e| format!("Edict {}: {e}", path.display()))
}

fn normalize_scope_path(raw: &str) -> String {
    let mut s = raw.trim().replace('\\', "/");
    while s.starts_with("./") {
        s = s[2..].to_string();
    }
    while s.contains("//") {
        s = s.replace("//", "/");
    }
    loop {
        if let Some(stripped) = s.strip_suffix("/**") {
            s = stripped.to_string();
        } else if let Some(stripped) = s.strip_suffix("/*") {
            s = stripped.to_string();
        } else if s.len() > 1 && s.ends_with('/') {
            s.pop();
        } else {
            break;
        }
    }
    if s.is_empty() || s == "/" || s == "." {
        ".".to_string()
    } else {
        s
    }
}

fn scopes_overlap(a: &str, b: &str) -> bool {
    let na = normalize_scope_path(a);
    let nb = normalize_scope_path(b);
    if na == "." || nb == "." || na == "*" || nb == "*" {
        return true;
    }
    if na == nb {
        return true;
    }
    nb.starts_with(&format!("{na}/")) || na.starts_with(&format!("{nb}/"))
}

fn validate_disjoint_scopes(lanes: &[EdictLane]) -> Result<(), Vec<String>> {
    let mut conflicts = Vec::new();
    for i in 0..lanes.len() {
        for j in (i + 1)..lanes.len() {
            for pa in &lanes[i].scope_paths {
                for pb in &lanes[j].scope_paths {
                    if scopes_overlap(pa, pb) {
                        conflicts.push(format!(
                            "Overlapping scope_paths between lane '{}' ('{}') and lane '{}' ('{}')",
                            lanes[i].name, pa, lanes[j].name, pb
                        ));
                    }
                }
            }
        }
    }
    if conflicts.is_empty() {
        Ok(())
    } else {
        Err(conflicts)
    }
}

// ---------- GAS-v2: Lakshmi Interoception (vitals.json) & Qin 20-Rank Merit Router ----------

#[derive(Clone, Debug)]
pub(crate) struct VitalsSnapshot {
    pub(crate) present: bool,
    pub(crate) regime: String,
    pub(crate) ctx_tok: u64,
    pub(crate) current_model: Option<String>,
    pub(crate) model_flips: u64,
    pub(crate) source: String,
}

impl Default for VitalsSnapshot {
    fn default() -> Self {
        Self {
            present: false,
            regime: "nominal".into(),
            ctx_tok: 0,
            current_model: None,
            model_flips: 0,
            source: "default".into(),
        }
    }
}

impl VitalsSnapshot {
    fn is_critical(&self) -> bool {
        self.regime.eq_ignore_ascii_case("critical") || self.ctx_tok >= CRITICAL_CTX_TOK
    }
}

pub(crate) fn read_vitals_from_path(path: &Path) -> VitalsSnapshot {
    let Ok(raw) = fs::read_to_string(path) else {
        return VitalsSnapshot::default();
    };
    let Ok(v) = serde_json::from_str::<Value>(&raw) else {
        return VitalsSnapshot::default();
    };
    if let Some(ts_ep) = v.get("ts_epoch").and_then(|x| x.as_u64()) {
        if ts_ep > 0 {
            let now = std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_secs())
                .unwrap_or(0);
            if now > ts_ep && (now - ts_ep) > 300 {
                return VitalsSnapshot::default();
            }
        }
    }
    let ctx_tok = v
        .get("ctx_tok")
        .or_else(|| v.get("last_ctx"))
        .or_else(|| v.get("parent_ctx"))
        .or_else(|| v.get("context_tokens"))
        .or_else(|| v.get("ctx"))
        .and_then(|x| x.as_u64())
        .unwrap_or(0);
    let raw_regime = v
        .get("regime")
        .or_else(|| v.get("state"))
        .and_then(|x| x.as_str())
        .map(|s| s.trim().to_ascii_lowercase())
        .unwrap_or_default();
    let regime = if raw_regime == "critical" || ctx_tok >= CRITICAL_CTX_TOK {
        "critical".into()
    } else if !raw_regime.is_empty() {
        raw_regime
    } else if ctx_tok >= 100_000 {
        "elevated".into()
    } else {
        "nominal".into()
    };
    let current_model = v
        .get("current_model")
        .or_else(|| v.get("model"))
        .or_else(|| v.get("active_model"))
        .and_then(|x| x.as_str())
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty());
    let model_flips = v.get("model_flips").and_then(|x| x.as_u64()).unwrap_or(0);
    VitalsSnapshot {
        present: true,
        regime,
        ctx_tok,
        current_model,
        model_flips,
        source: path.display().to_string(),
    }
}

pub(crate) fn read_vitals_for_conv_in(cache_dir: &Path, conv: Option<&str>) -> VitalsSnapshot {
    let san = conv.map(sanitize_conv_id).unwrap_or_default();
    if !san.is_empty() {
        let per_conv = cache_dir.join(format!("vitals_{san}.json"));
        if per_conv.is_file() {
            return read_vitals_from_path(&per_conv);
        }
        let global = cache_dir.join("vitals.json");
        if let Ok(raw) = fs::read_to_string(&global) {
            if let Ok(v) = serde_json::from_str::<Value>(&raw) {
                if let Some(g_cid) = v
                    .get("conv_id")
                    .or_else(|| v.get("conversation_id"))
                    .and_then(|x| x.as_str())
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                {
                    let g_san = sanitize_conv_id(g_cid);
                    if !g_san.is_empty() && g_san != san {
                        return VitalsSnapshot::default();
                    }
                }
            }
        }
        return read_vitals_from_path(&global);
    }

    // Unknown conv_id: if >= 2 fresh vitals_*.json files exist, global vitals.json is ambiguous.
    let now = unix_now_secs();
    if let Ok(entries) = fs::read_dir(cache_dir) {
        let mut fresh_tabs = std::collections::HashSet::new();
        for ent in entries.flatten() {
            let p = ent.path();
            let Some(fname) = p.file_name().and_then(|s| s.to_str()) else {
                continue;
            };
            if fname.starts_with("vitals_") && fname.ends_with(".json") && fname.len() > "vitals_.json".len() {
                if let Ok(raw) = fs::read_to_string(&p) {
                    if let Ok(v) = serde_json::from_str::<Value>(&raw) {
                        if let Some(ts_ep) = v.get("ts_epoch").and_then(|x| x.as_u64()) {
                            if ts_ep > 0 && now.saturating_sub(ts_ep) < 120 {
                                fresh_tabs.insert(fname.to_string());
                                if fresh_tabs.len() >= 2 {
                                    return VitalsSnapshot::default();
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    read_vitals_from_path(&cache_dir.join("vitals.json"))
}

pub(crate) fn read_vitals_for_conv(conv: Option<&str>) -> VitalsSnapshot {
    read_vitals_for_conv_in(&handoff_cache_dir(), conv)
}

#[derive(Clone, Debug, Default)]
struct MeritAcc {
    passes: f64,
    total: f64,
    uncached_k_sum: f64,
    uncached_samples: f64,
}

#[derive(Clone, Debug)]
struct MeritEntry {
    tier: Tier,
    model: String,
    archetype: String,
    pass_rate: f64,
    avg_uncached_k: f64,
    merit_score: f64,
    qin_rank: u8,
    qin_title: &'static str,
    samples: u64,
}

fn compute_merit_score(pass_rate: f64, avg_uncached_k: f64) -> f64 {
    let pr = pass_rate.clamp(0.0, 1.0);
    let uk = avg_uncached_k.max(0.0);
    pr * (1.0 / (1.0 + uk / 100.0))
}

fn qin_rank_for_merit(merit: f64) -> (u8, &'static str) {
    let r = ((merit.clamp(0.0, 1.0) * 20.0).ceil() as usize).clamp(1, 20);
    (r as u8, QIN_RANKS[r - 1])
}

fn ingest_merit_sources(
    sim_path: &Path,
    telemetry_path: &Path,
    beacons_path: &Path,
) -> BTreeMap<(Tier, String), MeritAcc> {
    let mut map: BTreeMap<(Tier, String), MeritAcc> = BTreeMap::new();

    // 1. SIM Ledger: empirical pass/fail per (tier, archetype/domain)
    if let Ok(raw) = fs::read_to_string(sim_path) {
        for line in raw.lines() {
            let trimmed = line.trim();
            if trimmed.is_empty() {
                continue;
            }
            let Ok(v) = serde_json::from_str::<Value>(trimmed) else {
                continue;
            };
            let Some(model) = v.get("model").and_then(|x| x.as_str()) else {
                continue;
            };
            let Some(tier) = Tier::from_model_name(model) else {
                continue;
            };
            let status = v
                .get("status")
                .and_then(|x| x.as_str())
                .unwrap_or("")
                .to_ascii_lowercase();
            let passed = match status.as_str() {
                "kept" | "pass" | "passed" | "success" => Some(1.0),
                "failed" | "fail" | "reverted" | "discarded" | "blocked" => Some(0.0),
                _ => None,
            };
            let Some(p) = passed else {
                continue;
            };
            let arch = v
                .get("archetype")
                .or_else(|| v.get("domain"))
                .or_else(|| v.get("problem_group"))
                .and_then(|x| x.as_str())
                .map(|s| s.trim().to_ascii_lowercase())
                .filter(|s| !s.is_empty())
                .unwrap_or_else(|| "general".into());
            for key_arch in [arch.as_str(), "general"] {
                let acc = map.entry((tier, key_arch.to_string())).or_default();
                acc.passes += p;
                acc.total += 1.0;
                if key_arch == arch {
                    break;
                }
            }
            if arch != "general" {
                let acc = map.entry((tier, "general".to_string())).or_default();
                acc.passes += p;
                acc.total += 1.0;
            }
        }
    }

    // 2. AGY Telemetry: empirical uncached token burn per tier
    if let Ok(raw) = fs::read_to_string(telemetry_path) {
        for line in raw.lines() {
            let trimmed = line.trim();
            if trimmed.is_empty() {
                continue;
            }
            let Ok(v) = serde_json::from_str::<Value>(trimmed) else {
                continue;
            };
            let Some(model) = v.get("model").and_then(|x| x.as_str()) else {
                continue;
            };
            let Some(tier) = Tier::from_model_name(model) else {
                continue;
            };
            if let Some(unc) = v
                .get("session_uncached")
                .or_else(|| v.get("uncached_tok"))
                .and_then(|x| x.as_u64())
            {
                let acc = map.entry((tier, "general".to_string())).or_default();
                acc.uncached_k_sum += (unc as f64) / 1000.0;
                acc.uncached_samples += 1.0;
            }
        }
    }

    // 3. GAS-v2 Fleet Beacons: empirical lane PASS/FAIL/BLOCKED & uncached_tok
    if let Ok(raw) = fs::read_to_string(beacons_path) {
        for line in raw.lines() {
            let trimmed = line.trim();
            if trimmed.is_empty() {
                continue;
            }
            let Ok(v) = serde_json::from_str::<Value>(trimmed) else {
                continue;
            };
            let state = v
                .get("state")
                .and_then(|x| x.as_str())
                .unwrap_or("")
                .to_ascii_uppercase();
            let passed = match state.as_str() {
                "PASS" => Some(1.0),
                "FAIL" | "BLOCKED" => Some(0.0),
                _ => None,
            };
            let Some(p) = passed else {
                continue;
            };
            let tier = v
                .get("tier")
                .and_then(|x| x.as_str())
                .and_then(|t| Tier::parse(t, "", true).ok())
                .or_else(|| v.get("model").and_then(|x| x.as_str()).and_then(Tier::from_model_name));
            let Some(tier) = tier else {
                continue;
            };
            let unc_k = v.get("uncached_tok").and_then(|x| x.as_u64()).map(|u| (u as f64) / 1000.0);
            let arch = v
                .get("archetype")
                .and_then(|x| x.as_str())
                .map(|s| s.trim().to_ascii_lowercase())
                .filter(|s| !s.is_empty())
                .unwrap_or_else(|| "general".into());
            let acc = map.entry((tier, arch.clone())).or_default();
            acc.passes += p;
            acc.total += 1.0;
            if let Some(k) = unc_k {
                acc.uncached_k_sum += k;
                acc.uncached_samples += 1.0;
            }
            if arch != "general" {
                let g = map.entry((tier, "general".to_string())).or_default();
                g.passes += p;
                g.total += 1.0;
                if let Some(k) = unc_k {
                    g.uncached_k_sum += k;
                    g.uncached_samples += 1.0;
                }
            }
        }
    }

    map
}

pub(crate) fn compute_merit_table_from_paths(
    archetype: &str,
    sim_path: &Path,
    telemetry_path: &Path,
    beacons_path: &Path,
) -> Vec<MeritEntry> {
    let arch = if archetype.trim().is_empty() {
        "general".to_string()
    } else {
        archetype.trim().to_ascii_lowercase()
    };
    let accs = ingest_merit_sources(sim_path, telemetry_path, beacons_path);
    let mut rows = Vec::with_capacity(Tier::ALL.len());
    for tier in Tier::ALL {
        let (prior_pass, prior_k) = tier.cold_start_prior();
        let specific = accs.get(&(tier, arch.clone()));
        let general = accs.get(&(tier, "general".to_string()));
        let pass_src = specific
            .filter(|a| a.total > 0.0)
            .or_else(|| general.filter(|a| a.total > 0.0));
        let unc_src = specific
            .filter(|a| a.uncached_samples > 0.0)
            .or_else(|| general.filter(|a| a.uncached_samples > 0.0));

        let (pass_rate, pass_n) = match pass_src {
            Some(a) => (
                (prior_pass * PRIOR_PSEUDO_WEIGHT + a.passes) / (PRIOR_PSEUDO_WEIGHT + a.total),
                a.total as u64,
            ),
            None => (prior_pass, 0),
        };
        let (avg_uncached_k, unc_n) = match unc_src {
            Some(a) => (
                (prior_k * PRIOR_PSEUDO_WEIGHT + a.uncached_k_sum) / (PRIOR_PSEUDO_WEIGHT + a.uncached_samples),
                a.uncached_samples as u64,
            ),
            None => (prior_k, 0),
        };
        let merit_score = compute_merit_score(pass_rate, avg_uncached_k);
        let (qin_rank, qin_title) = qin_rank_for_merit(merit_score);
        rows.push(MeritEntry {
            tier,
            model: tier.default_model().to_string(),
            archetype: arch.clone(),
            pass_rate,
            avg_uncached_k,
            merit_score,
            qin_rank,
            qin_title,
            samples: pass_n.max(unc_n),
        });
    }
    rows.sort_by(|a, b| {
        b.merit_score
            .partial_cmp(&a.merit_score)
            .unwrap_or(std::cmp::Ordering::Equal)
    });
    rows
}

fn merit_score_for_tier(rows: &[MeritEntry], tier: Tier) -> f64 {
    rows.iter()
        .find(|r| r.tier == tier)
        .map(|r| r.merit_score)
        .unwrap_or_else(|| {
            let (p, k) = tier.cold_start_prior();
            compute_merit_score(p, k)
        })
}

#[derive(Clone, Debug)]
struct RouteDecision {
    selected_tier: Tier,
    model: String,
    merit_score: f64,
    qin_rank: u8,
    qin_title: &'static str,
    neon_refused: bool,
    no_flip_pinned: bool,
    blocked: bool,
    diagnostics: Vec<String>,
}

fn eligible_tiers_for_archetype(archetype: &str, task: &str, tri_live: bool) -> Vec<Tier> {
    let arch = archetype.trim().to_ascii_lowercase();
    let t_low = task.trim().to_ascii_lowercase();
    if matches!(arch.as_str(), "route" | "kekkai" | "sutra" | "triage" | "classify")
        || t_low.starts_with("route:")
        || t_low.starts_with("kekkai:")
        || t_low.starts_with("sutra:")
    {
        let mut v = Vec::new();
        if tri_live {
            v.push(Tier::Tier0Tricameral);
        }
        v.extend([Tier::Tier1Local, Tier::Tier2Grok, Tier::Tier2Hydrogen]);
        return v;
    }
    if matches!(arch.as_str(), "shell" | "test" | "lint" | "verify" | "local" | "cmd")
        || t_low.starts_with("sh:")
        || t_low.starts_with("cmd:")
        || t_low.starts_with("cargo ")
        || t_low.starts_with("python")
        || t_low.starts_with("pytest")
        || t_low.starts_with("git ")
        || t_low.starts_with("wm-")
    {
        return vec![Tier::Tier1Local, Tier::Tier2Grok, Tier::Tier2Hydrogen];
    }
    if matches!(
        arch.as_str(),
        "dataset" | "synthesis" | "audit" | "review" | "sweep" | "research"
    ) {
        return vec![Tier::Tier2Grok, Tier::Tier2Hydrogen, Tier::Tier3Neon];
    }
    if matches!(
        arch.as_str(),
        "code" | "build" | "rust_build" | "python_build" | "refactor" | "fix" | "verifier" | "architecture" | "plan" | "design"
    ) {
        return vec![Tier::Tier2Grok, Tier::Tier2Hydrogen, Tier::Tier3Neon];
    }
    // General fallback: check task hints
    if t_low.contains("synthesize") || t_low.contains("dataset") || t_low.contains("audit") || t_low.contains("sweep") {
        vec![Tier::Tier2Grok, Tier::Tier2Hydrogen, Tier::Tier3Neon]
    } else if tri_live && t_low.len() < 120 && t_low.contains("classify") {
        vec![Tier::Tier0Tricameral, Tier::Tier1Local, Tier::Tier2Grok, Tier::Tier2Hydrogen]
    } else {
        vec![Tier::Tier2Grok, Tier::Tier2Hydrogen, Tier::Tier3Neon]
    }
}

pub(crate) fn route_with_merit(
    task: &str,
    archetype: &str,
    preferred_tier: &str,
    merit_rows: &[MeritEntry],
    vitals: &VitalsSnapshot,
    allow_neon_above_80k: bool,
    allow_tier3: bool,
    tri_live: bool,
    max_ctx_tok: u64,
) -> Result<RouteDecision, String> {
    let mut diagnostics = Vec::new();
    let mut neon_refused = false;
    let mut no_flip_pinned = false;
    let mut blocked = false;

    let pref = preferred_tier.trim().to_ascii_lowercase();
    let explicit = !pref.is_empty() && pref != "auto";
    let mut chosen = if explicit {
        Tier::parse(&pref, task, tri_live)?
    } else {
        let eligible = eligible_tiers_for_archetype(archetype, task, tri_live);
        let neon_permitted =
            allow_tier3 && !vitals.is_critical() && (vitals.ctx_tok <= max_ctx_tok || allow_neon_above_80k);
        let mut best: Option<(Tier, f64)> = None;
        for t in eligible {
            if t == Tier::Tier3Neon && !neon_permitted {
                continue;
            }
            let sc = merit_score_for_tier(merit_rows, t);
            if best.map(|(_, bsc)| sc > bsc).unwrap_or(true) {
                best = Some((t, sc));
            }
        }
        best.map(|(t, _)| t).unwrap_or(Tier::Tier2Hydrogen)
    };

    // Hard Lakshmi Rail 1: Critical Regime (>=200k or regime=="critical") Neon Refusal
    if vitals.is_critical() && chosen == Tier::Tier3Neon {
        neon_refused = true;
        if explicit {
            blocked = true;
            diagnostics.push(format!(
                "Lakshmi Critical Refusal: parent regime='{}' (ctx_tok={} >= {CRITICAL_CTX_TOK}); refusing tier3-neon spawn. Downgrade to tier2-hydrogen or run wm-reset.",
                vitals.regime, vitals.ctx_tok
            ));
        } else {
            diagnostics.push(format!(
                "Lakshmi Critical Refusal: parent regime='{}' (ctx_tok={} >= {CRITICAL_CTX_TOK}); auto-downgraded tier3-neon -> tier2-hydrogen.",
                vitals.regime, vitals.ctx_tok
            ));
        }
        chosen = Tier::Tier2Hydrogen;
    }

    // Hard Lakshmi Rail 2: Neon >80k Gate
    if chosen == Tier::Tier3Neon && vitals.ctx_tok > max_ctx_tok && !allow_neon_above_80k {
        neon_refused = true;
        if explicit {
            blocked = true;
            diagnostics.push(format!(
                "Neon >80k Gate: ctx_tok={} exceeds max_ctx_tok={} with allow_neon_above_80k=false; refusing tier3-neon spawn.",
                vitals.ctx_tok, max_ctx_tok
            ));
        } else {
            diagnostics.push(format!(
                "Neon >80k Gate: ctx_tok={} exceeds max_ctx_tok={}; auto-downgraded tier3-neon -> tier2-hydrogen.",
                vitals.ctx_tok, max_ctx_tok
            ));
        }
        chosen = Tier::Tier2Hydrogen;
    }

    // Hard Lakshmi Rail 3: No-Flip-Above-80k (never flip paid LLM models mid-session past 80k ctx)
    if vitals.ctx_tok > DEFAULT_MAX_CTX_TOK {
        if let Some(cur_tier) = vitals.current_model.as_deref().and_then(Tier::from_model_name) {
            if chosen.is_paid_llm() && cur_tier.is_paid_llm() && chosen != cur_tier {
                if cur_tier == Tier::Tier3Neon && (vitals.is_critical() || !allow_neon_above_80k) {
                    diagnostics.push(format!(
                        "No-Flip-Above-80k + Neon Gate: active session is Neon at ctx_tok={}; do not keep executing on Neon — run wm-reset and spawn a fresh {} lane.",
                        vitals.ctx_tok,
                        chosen.as_str()
                    ));
                } else {
                    let prev = chosen;
                    chosen = cur_tier;
                    no_flip_pinned = true;
                    diagnostics.push(format!(
                        "No-Flip-Above-80k: ctx_tok={} > {DEFAULT_MAX_CTX_TOK}; pinned to active '{}' (prevented mid-session flip to '{}').",
                        vitals.ctx_tok,
                        cur_tier.as_str(),
                        prev.as_str()
                    ));
                }
            }
        }
    }

    let ms = merit_score_for_tier(merit_rows, chosen);
    let (qin_rank, qin_title) = qin_rank_for_merit(ms);
    Ok(RouteDecision {
        selected_tier: chosen,
        model: chosen.default_model().to_string(),
        merit_score: ms,
        qin_rank,
        qin_title,
        neon_refused,
        no_flip_pinned,
        blocked,
        diagnostics,
    })
}

// ---------- GAS-v2: Beacon Event Bus (gas-beacon/1.0) ----------

fn build_beacon(
    run_id: &str,
    lane: &str,
    tier: Tier,
    state: &str,
    uncached_tok: u64,
    wall_sec: f64,
    verify_exit: Option<i32>,
    diff_sha: &str,
    merit_score: f64,
    archetype: &str,
) -> Value {
    json!({
        "schema": "gas-beacon/1.0",
        "ts_epoch": unix_now_secs(),
        "run_id": run_id,
        "lane": lane,
        "tier": tier.as_str(),
        "model": tier.default_model(),
        "state": state,
        "uncached_tok": uncached_tok,
        "wall_sec": (wall_sec * 1000.0).round() / 1000.0,
        "verify_exit": verify_exit,
        "diff_sha": diff_sha,
        "merit_score": (merit_score * 10_000.0).round() / 10_000.0,
        "archetype": archetype,
    })
}

fn append_beacon_to(path: &Path, beacon: &Value) {
    static BEACON_LOCK: Mutex<()> = Mutex::new(());
    let _guard = BEACON_LOCK.lock().ok();
    if let Some(p) = path.parent() {
        let _ = fs::create_dir_all(p);
    }
    if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(path) {
        let mut line = serde_json::to_string(beacon).unwrap_or_default();
        line.push('\n');
        let _ = f.write_all(line.as_bytes());
    }
}

fn append_beacon(beacon: &Value) {
    append_beacon_to(&fleet_beacons_path(), beacon);
}

pub(crate) fn append_beacon_line(rec: &Value) {
    append_beacon(rec);
}

fn read_beacons_tail(
    path: &Path,
    tail: usize,
    run_id_filter: Option<&str>,
    lane_filter: Option<&str>,
) -> Vec<Value> {
    let Ok(raw) = fs::read_to_string(path) else {
        return Vec::new();
    };
    let mut rows: Vec<Value> = Vec::new();
    for line in raw.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let Ok(v) = serde_json::from_str::<Value>(trimmed) else {
            continue;
        };
        if let Some(rid) = run_id_filter {
            if v.get("run_id").and_then(|x| x.as_str()) != Some(rid) {
                continue;
            }
        }
        if let Some(ln) = lane_filter {
            if v.get("lane").and_then(|x| x.as_str()) != Some(ln) {
                continue;
            }
        }
        rows.push(v);
    }
    if tail > 0 && rows.len() > tail {
        rows.drain(0..(rows.len() - tail));
    }
    rows
}

fn compute_lane_diff_sha(cwd: &Path, preview: &str, dry_run: bool) -> String {
    if dry_run {
        return String::new();
    }
    if cwd.join(".git").exists() {
        let (ec, to, _, out) = run_cmd_timeout(
            "git",
            &["diff".into(), "--no-ext-diff".into()],
            cwd,
            2,
        );
        if ec == 0 && !to && !out.is_empty() {
            return sha256_hex(out.as_bytes())[..12].to_string();
        }
    }
    if preview.is_empty() {
        String::new()
    } else {
        sha256_hex(preview.as_bytes())[..12].to_string()
    }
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

pub(crate) fn run_cmd_timeout(bin: &str, args: &[String], cwd: &Path, timeout_sec: u64) -> (i32, bool, u64, String) {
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

static GROK_PATCH_SEQ: AtomicU64 = AtomicU64::new(0);

fn normalize_grok_fleet_preset(raw: &str) -> &str {
    match raw.trim() {
        "" => "synthesis",
        "worktree" => "patch",
        other => other,
    }
}

fn select_tier2_grok_command_with_out(
    lane: &LaneSpec,
    cwd: &Path,
    fleet_bin: Option<PathBuf>,
    swarm_bin: Option<PathBuf>,
    out_json: Option<&Path>,
    campaign_id: Option<&str>,
) -> Result<(PathBuf, Vec<String>), String> {
    let preset = normalize_grok_fleet_preset(&lane.preset);
    if let Some(bin) = fleet_bin {
        let mut args = vec![
            "ask".to_string(),
            "--preset".to_string(),
            preset.to_string(),
            "--cwd".to_string(),
            cwd.to_string_lossy().into_owned(),
            "--quiet".to_string(),
        ];
        if let Some(cid) = campaign_id {
            if !cid.trim().is_empty() {
                args.push("--campaign".to_string());
                args.push(cid.trim().to_string());
            }
        }
        if let Some(out_p) = out_json {
            args.push("--out".to_string());
            args.push(out_p.to_string_lossy().into_owned());
            if lane.timeout_sec > 0 {
                args.push("--wall-timeout".to_string());
                args.push(lane.timeout_sec.to_string());
            }
        }
        if lane.confined {
            args.push("--confined".to_string());
        }
        if let Some(ref verify_cmd) = lane.verify_cmd {
            let v = verify_cmd.trim();
            if !v.is_empty() {
                args.push("--verify-cmd".to_string());
                args.push(v.to_string());
            }
        }
        args.push("--".to_string());
        args.push(lane.spec.clone());
        return Ok((bin, args));
    }
    if let Some(bin) = swarm_bin {
        if preset == "patch" {
            let mut args = vec![
                "worktree".to_string(),
                "--prompt".to_string(),
                lane.spec.clone(),
                "--cwd".to_string(),
                cwd.to_string_lossy().into_owned(),
            ];
            if lane.confined {
                args.push("--confined".to_string());
            }
            if let Some(ref verify_cmd) = lane.verify_cmd {
                let v = verify_cmd.trim();
                if !v.is_empty() {
                    args.push("--verify-cmd".to_string());
                    args.push(v.to_string());
                }
            }
            return Ok((bin, args));
        }
        let args = vec![
            "--mode".to_string(),
            "ask".to_string(),
            "--preset".to_string(),
            preset.to_string(),
            "--empty-cwd".to_string(),
            "--prompt".to_string(),
            lane.spec.clone(),
        ];
        return Ok((bin, args));
    }
    Err("neither wm-grok-fleet nor wm-grok-swarm found in PATH or ~/.local/bin".into())
}

#[cfg(test)]
fn select_tier2_grok_command(
    lane: &LaneSpec,
    cwd: &Path,
    fleet_bin: Option<PathBuf>,
    swarm_bin: Option<PathBuf>,
) -> Result<(PathBuf, Vec<String>), String> {
    select_tier2_grok_command_with_out(lane, cwd, fleet_bin, swarm_bin, None, None)
}

fn extract_patch_paths_from_grok_envelope(raw_json: &str) -> Vec<PathBuf> {
    let mut out: Vec<PathBuf> = Vec::new();
    let trimmed = raw_json.trim();
    if trimmed.is_empty() {
        return out;
    }
    let val: Value = match serde_json::from_str(trimmed) {
        Ok(v) => v,
        Err(_) => return out,
    };
    let mut push_path = |s: &str| {
        let p = s.trim();
        if !p.is_empty() {
            let pb = PathBuf::from(p);
            if !out.contains(&pb) {
                out.push(pb);
            }
        }
    };
    if let Some(p) = val.get("patch_path").and_then(|v| v.as_str()) {
        push_path(p);
    }
    for key in ["results", "workers", "jobs"] {
        if let Some(arr) = val.get(key).and_then(|v| v.as_array()) {
            for item in arr {
                if let Some(p) = item.get("patch_path").and_then(|v| v.as_str()) {
                    push_path(p);
                }
            }
        }
    }
    out
}

pub(crate) fn apply_harvested_patch_to_worktree(cwd: &Path, patch_path: &Path) -> Result<(usize, String), String> {
    if !patch_path.is_file() {
        return Err(format!("patch file not found: {}", patch_path.display()));
    }
    let patch_text = fs::read_to_string(patch_path)
        .map_err(|e| format!("failed to read patch {}: {e}", patch_path.display()))?;
    if patch_text.trim().is_empty() {
        return Ok((0, "empty patch".into()));
    }
    let line_count = patch_text.lines().count();
    let cwd_s = cwd.to_string_lossy().into_owned();
    let patch_s = patch_path.to_string_lossy().into_owned();
    let fname = patch_path
        .file_name()
        .map(|s| s.to_string_lossy().into_owned())
        .unwrap_or_else(|| patch_s.clone());

    let run_git = |args: &[&str]| -> Result<(), String> {
        let out = Command::new("git")
            .args(args)
            .stdin(Stdio::null())
            .output()
            .map_err(|e| format!("git spawn failed: {e}"))?;
        if out.status.success() {
            Ok(())
        } else {
            let stderr = String::from_utf8_lossy(&out.stderr).trim().to_string();
            let stdout = String::from_utf8_lossy(&out.stdout).trim().to_string();
            Err(if !stderr.is_empty() { stderr } else { stdout })
        }
    };

    // 1. Clean check + apply (read-only check first so nothing is partially written)
    if run_git(&["-C", &cwd_s, "apply", "--check", "--whitespace=nowarn", &patch_s]).is_ok() {
        run_git(&["-C", &cwd_s, "apply", "--whitespace=nowarn", &patch_s])?;
        return Ok((line_count, format!("applied {line_count} lines from {fname}")));
    }

    // 2. Three-way merge fallback
    if run_git(&["-C", &cwd_s, "apply", "--3way", "--whitespace=nowarn", &patch_s]).is_ok() {
        return Ok((line_count, format!("applied {line_count} lines (3way) from {fname}")));
    }

    // 3. Reset dirty tracked edits & conflicting new-file targets from prior failed attempt
    //    (harvested Grok patch is always a full diff against HEAD)
    let _ = run_git(&["-C", &cwd_s, "checkout", "--", "."]);
    let mut prev_dev_null = false;
    for line in patch_text.lines() {
        if line.trim() == "--- /dev/null" {
            prev_dev_null = true;
            continue;
        }
        if prev_dev_null {
            if let Some(rel) = line.strip_prefix("+++ b/") {
                let rel = rel.trim();
                if !rel.is_empty() && !rel.starts_with('/') && !rel.contains("..") {
                    let target = cwd.join(rel);
                    if target.is_file() {
                        let _ = fs::remove_file(&target);
                    }
                }
            }
            prev_dev_null = false;
        }
    }
    run_git(&["-C", &cwd_s, "apply", "--whitespace=nowarn", &patch_s])
        .map(|()| (line_count, format!("applied {line_count} lines (clean-head) from {fname}")))
}

fn tier2_grok_is_live() -> bool {
    find_exec("wm-grok-fleet").is_some()
        || find_exec("wm-grok-swarm").is_some()
        || find_exec("cursor-agent").is_some()
}

fn execute_lane_once(
    lane: &LaneSpec,
    tier: &Tier,
    dry_run: bool,
    apply_patch_to_cwd: bool,
) -> (i32, bool, u64, String) {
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
            let fleet_bin = find_exec("wm-grok-fleet");
            let swarm_bin = if fleet_bin.is_none() {
                find_exec("wm-grok-swarm")
            } else {
                None
            };
            let is_patch = normalize_grok_fleet_preset(&lane.preset) == "patch";
            let want_apply = apply_patch_to_cwd && is_patch;
            let (out_json_path, campaign_id) = if want_apply {
                let seq = GROK_PATCH_SEQ.fetch_add(1, Ordering::Relaxed);
                let pid = std::process::id();
                let ts = unix_now_secs();
                (
                    Some(env::temp_dir().join(format!("wm-fleet-grok-out-{pid}-{ts}-{seq}.json"))),
                    Some(format!("wmf-{pid}-{ts}-{seq}")),
                )
            } else {
                (None, None)
            };
            match select_tier2_grok_command_with_out(
                lane,
                &cwd,
                fleet_bin,
                swarm_bin,
                out_json_path.as_deref(),
                campaign_id.as_deref(),
            ) {
                Ok((bin, args)) => {
                    let (mut ec, to, dur_ms, mut preview) =
                        run_cmd_timeout(&bin.to_string_lossy(), &args, &cwd, lane.timeout_sec);
                    if want_apply {
                        let envelope_txt = out_json_path
                            .as_ref()
                            .and_then(|p| {
                                let txt = fs::read_to_string(p).ok();
                                let _ = fs::remove_file(p);
                                txt
                            })
                            .unwrap_or_else(|| preview.clone());
                        if !to {
                            let patch_paths = extract_patch_paths_from_grok_envelope(&envelope_txt);
                            if patch_paths.is_empty() {
                                if ec == 0 {
                                    preview.push_str("\n[grok-patch: no patch_path in output]");
                                }
                            } else {
                                for pp in &patch_paths {
                                    match apply_harvested_patch_to_worktree(&cwd, pp) {
                                        Ok((_, msg)) => {
                                            preview.push_str(&format!("\n[grok-patch: {msg}]"));
                                        }
                                        Err(err) => {
                                            preview.push_str(&format!("\n[grok-patch-err: {err}]"));
                                            if ec == 0 {
                                                ec = 1;
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                    (ec, to, dur_ms, preview)
                }
                Err(msg) => (127, false, 0, msg),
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

pub(crate) fn run_worker_for_tier(
    tier: &Tier,
    prompt: &str,
    cwd: &Path,
    timeout_sec: u64,
    confined: bool,
) -> (i32, bool, u64, String) {
    let lane = LaneSpec {
        name: "worker".into(),
        tier: *tier,
        spec: prompt.to_string(),
        preset: "patch".into(),
        cwd: Some(cwd.to_string_lossy().into_owned()),
        timeout_sec: timeout_sec.max(1),
        confined,
        fallback: None,
        est_usd: 0.0,
        est_uncached_tok: 0,
        archetype: "code".into(),
        scope_paths: Vec::new(),
        verify_cmd: None,
        merit_score: 0.0,
        model: tier.default_model().to_string(),
    };
    execute_lane_once(&lane, tier, false, true)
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

fn build_status_json(max_usd: f64, max_uncached_tok: u64, vitals: &VitalsSnapshot) -> Value {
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
            "tier2_grok": { "live": tier2_grok_is_live() },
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
        "vitals": {
            "present": vitals.present,
            "regime": vitals.regime,
            "ctx_tok": vitals.ctx_tok,
            "current_model": vitals.current_model,
            "model_flips": vitals.model_flips,
            "source": vitals.source,
            "critical": vitals.is_critical(),
        },
        "live_state": live_state
    })
}

fn print_help() {
    println!("wm-fleet v{VERSION} (native Rust, GAS-v2) — Multi-Tier Fleet Router, Merit Engine & Budget Rail");
    println!();
    println!("Usage:");
    println!("  wm-fleet status   [--conv ID] [--json] [--max-usd N] [--max-uncached-tok N]");
    println!("  wm-fleet budget   [--conv ID] [--json] [--max-usd N] [--max-uncached-tok N]");
    println!("  wm-fleet edict    <FILE> | --edict <FILE> [--conv ID] [--ctx-tok N] [--current-model MODEL] [--allow-tier3] [--json]");
    println!("  wm-fleet merit    [--conv ID] [--archetype ARCH] [--ctx-tok N] [--current-model MODEL] [--allow-neon-above-80k] [--json]");
    println!("  wm-fleet route    [--conv ID] [--task TEXT] [--archetype ARCH] [--preferred-tier TIER] [--edict FILE] [--ctx-tok N] [--current-model MODEL] [--allow-tier3] [--allow-neon-above-80k] [--json]");
    println!("  wm-fleet beacons  [--tail N] [--run-id ID] [--lane NAME] [--json]");
    println!("  wm-fleet plan     [--conv ID] [--edict FILE] [--manifest FILE] [--lane NAME:TIER:SPEC ...] [--max-usd N] [--max-uncached-tok N] [--ctx-tok N] [--current-model MODEL] [--allow-tier3] [--allow-neon-above-80k] [--json]");
    println!("  wm-fleet run      [--conv ID] [--edict FILE] [--edict-id ID] [--manifest FILE] [--lane NAME:TIER:SPEC ...] [--concurrency N] [--timeout N] [--retries N] [--max-usd N] [--max-uncached-tok N] [--ctx-tok N] [--current-model MODEL] [--allow-tier3] [--allow-neon-above-80k] [--confined] [--dry-run] [--json]");
    println!("  wm-fleet scouts   [--repo DIR] [--focus PATTERN] [--out FILE] [--max-files N] [--json]");
    println!("  wm-fleet immortal --task TEXT --verify-cmd CMD [--repo DIR] [--max-attempts N] [--escalate CSV] [--timeout SEC] [--confined] [--in-place] [--runner-cmd CMD] [--out-patch FILE] [--signal-file FILE] [--stash-dir DIR] [--mission-id ID] [--edict-id ID] [--resume-patch FILE] [--dry-run] [--json]");
    println!("  wm-fleet duel     --task TEXT --verify-cmd CMD [--repo DIR] [--clones CSV] [--timeout SEC] [--confined] [--runner-cmd CMD] [--out-patch FILE] [--edict-id ID] [--dry-run] [--json]");
    println!("  wm-fleet army     <status|list|stashes|enqueue|pivot|pause|resume|escalate|tick|daemon> [OPTIONS]");
    println!();
    println!("Global flags: --conv <ID> (or WM_CONVERSATION_ID / AGY_CONVERSATION_ID for vitals_<conv>.json isolation)");
    println!("Tiers: auto | tier0-tricameral ($0) | tier1-local ($0) | tier2-grok | tier2-hydrogen | tier3-neon (--allow-tier3, <80k)");
    println!("Exit codes: 0=ok, 1=lane/edict/arg error, 2=secret-preflight-blocked, 3=budget/lakshmi-policy-blocked");
}

fn edict_to_lanes(
    edict: &EdictSpec,
    default_timeout: u64,
    default_confined: bool,
    tri_live: bool,
    vitals: &VitalsSnapshot,
    allow_tier3: bool,
    allow_neon_above_80k: bool,
    sim_p: &Path,
    tel_p: &Path,
    bea_p: &Path,
) -> Result<(Vec<LaneSpec>, Vec<String>, Vec<Value>), String> {
    let mut lanes = Vec::with_capacity(edict.lanes.len());
    let mut rail_violations = Vec::new();
    let mut route_details = Vec::new();
    let effective_allow_neon = allow_neon_above_80k || edict.allow_neon_above_80k;

    for el in &edict.lanes {
        let merit_rows = compute_merit_table_from_paths(&el.archetype, sim_p, tel_p, bea_p);
        let decision = route_with_merit(
            &el.task,
            &el.archetype,
            &el.preferred_tier,
            &merit_rows,
            vitals,
            effective_allow_neon,
            allow_tier3,
            tri_live,
            edict.max_ctx_tok,
        )?;
        if decision.blocked {
            for d in &decision.diagnostics {
                rail_violations.push(format!("lane '{}': {d}", el.name));
            }
        }
        let (est_usd, default_tok) = estimate_lane_cost(&decision.selected_tier, &el.task, &el.preset);
        let est_uncached_tok = if decision.selected_tier.is_zero_cost() {
            0
        } else if el.budget_tok > 0 {
            el.budget_tok.min(default_tok.max(el.budget_tok))
        } else {
            default_tok
        };
        route_details.push(json!({
            "lane": el.name,
            "archetype": el.archetype,
            "scope_paths": el.scope_paths,
            "preferred_tier": el.preferred_tier,
            "selected_tier": decision.selected_tier.as_str(),
            "model": decision.model,
            "merit_score": (decision.merit_score * 10_000.0).round() / 10_000.0,
            "qin_rank": decision.qin_rank,
            "qin_title": decision.qin_title,
            "neon_refused": decision.neon_refused,
            "no_flip_pinned": decision.no_flip_pinned,
            "blocked": decision.blocked,
            "diagnostics": decision.diagnostics,
            "verify_cmd": el.verify_cmd,
            "budget_tok": el.budget_tok,
        }));
        lanes.push(LaneSpec {
            name: el.name.clone(),
            tier: decision.selected_tier,
            spec: el.task.clone(),
            preset: el.preset.clone(),
            cwd: el.cwd.clone(),
            timeout_sec: el.timeout_sec.unwrap_or(default_timeout).clamp(1, 600),
            confined: el.confined.unwrap_or(default_confined),
            fallback: None,
            est_usd,
            est_uncached_tok,
            archetype: el.archetype.clone(),
            scope_paths: el.scope_paths.clone(),
            verify_cmd: el.verify_cmd.clone(),
            merit_score: decision.merit_score,
            model: decision.model,
        });
    }
    Ok((lanes, rail_violations, route_details))
}

fn extract_global_conv_flag(raw_args: &[String]) -> Result<(Option<String>, Vec<String>), String> {
    let mut conv_id: Option<String> = None;
    let mut filtered = Vec::with_capacity(raw_args.len());
    let mut idx = 0usize;
    while idx < raw_args.len() {
        let a = &raw_args[idx];
        if a == "--conv" {
            if idx + 1 >= raw_args.len() {
                return Err("--conv requires a conversation ID".into());
            }
            conv_id = Some(raw_args[idx + 1].clone());
            idx += 2;
            continue;
        }
        if let Some(val) = a.strip_prefix("--conv=") {
            conv_id = Some(val.to_string());
            idx += 1;
            continue;
        }
        filtered.push(a.clone());
        idx += 1;
    }
    if conv_id.as_deref().map(str::trim).unwrap_or("").is_empty() {
        conv_id = resolve_env_conv_id();
    }
    Ok((conv_id, filtered))
}

fn main() {
    let raw_args: Vec<String> = env::args().skip(1).collect();
    let (conv_id, args) = match extract_global_conv_flag(&raw_args) {
        Ok(pair) => pair,
        Err(msg) => {
            eprintln!("{msg}");
            std::process::exit(1);
        }
    };
    if args.is_empty() || matches!(args[0].as_str(), "-h" | "--help" | "help") {
        print_help();
        return;
    }
    if matches!(args[0].as_str(), "-V" | "--version") {
        println!("wm-fleet {VERSION} (native Rust)");
        return;
    }

    let sub = args[0].as_str();
    match sub {
        "scouts" => std::process::exit(scouts::run_scouts(&args[1..])),
        "immortal" => std::process::exit(immortal::run_immortal(&args[1..])),
        "duel" => std::process::exit(duel::run_duel(&args[1..])),
        "army" => std::process::exit(army::run_army(&args[1..])),
        _ => {}
    }

    let mut manifest: Option<PathBuf> = None;
    let mut edict_path: Option<PathBuf> = None;
    let mut inline_lanes: Vec<String> = Vec::new();
    let mut as_json = false;
    let mut dry_run = false;
    let mut confined = false;
    let mut allow_tier3 = false;
    let mut allow_neon_above_80k = false;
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
    let mut max_uncached_explicit = false;
    let mut archetype_arg = "general".to_string();
    let mut task_arg: Option<String> = None;
    let mut preferred_tier_arg = "auto".to_string();
    let mut ctx_tok_override: Option<u64> = None;
    let mut current_model_override: Option<String> = None;
    let mut tail_n: usize = 20;
    let mut run_id_filter: Option<String> = None;
    let mut lane_filter: Option<String> = None;
    let mut positional: Vec<String> = Vec::new();
    let mut edict_id_arg: Option<String> = None;

    let mut i = 1usize;
    while i < args.len() {
        match args[i].as_str() {
            "--json" => as_json = true,
            "--dry-run" => dry_run = true,
            "--confined" => confined = true,
            "--allow-tier3" => allow_tier3 = true,
            "--allow-neon-above-80k" => allow_neon_above_80k = true,
            "--manifest" if i + 1 < args.len() => {
                manifest = Some(PathBuf::from(&args[i + 1]));
                i += 1;
            }
            "--edict" if i + 1 < args.len() => {
                edict_path = Some(PathBuf::from(&args[i + 1]));
                i += 1;
            }
            "--edict-id" if sub == "run" && i + 1 < args.len() => {
                edict_id_arg = Some(args[i + 1].clone());
                i += 1;
            }
            "--lane" if i + 1 < args.len() => {
                if sub == "beacons" {
                    lane_filter = Some(args[i + 1].clone());
                } else {
                    inline_lanes.push(args[i + 1].clone());
                }
                i += 1;
            }
            "--archetype" if i + 1 < args.len() => {
                archetype_arg = args[i + 1].clone();
                i += 1;
            }
            "--task" if i + 1 < args.len() => {
                task_arg = Some(args[i + 1].clone());
                i += 1;
            }
            "--preferred-tier" | "--tier" if i + 1 < args.len() => {
                preferred_tier_arg = args[i + 1].clone();
                i += 1;
            }
            "--ctx-tok" if i + 1 < args.len() => {
                ctx_tok_override = args[i + 1].parse().ok();
                i += 1;
            }
            "--current-model" if i + 1 < args.len() => {
                current_model_override = Some(args[i + 1].clone());
                i += 1;
            }
            "--tail" if i + 1 < args.len() => {
                tail_n = args[i + 1].parse().unwrap_or(20);
                i += 1;
            }
            "--run-id" if i + 1 < args.len() => {
                run_id_filter = Some(args[i + 1].clone());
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
                max_uncached_explicit = true;
                i += 1;
            }
            "-h" | "--help" => {
                print_help();
                return;
            }
            other if !other.starts_with('-') && matches!(sub, "edict" | "route") => {
                positional.push(other.to_string());
            }
            other => {
                eprintln!("Unknown argument: {other}");
                std::process::exit(1);
            }
        }
        i += 1;
    }

    let mut vitals = read_vitals_for_conv(conv_id.as_deref());
    if let Some(c) = ctx_tok_override {
        vitals.ctx_tok = c;
        if c >= CRITICAL_CTX_TOK {
            vitals.regime = "critical".into();
        } else if c >= 100_000 && vitals.regime == "nominal" {
            vitals.regime = "elevated".into();
        }
    }
    if let Some(m) = current_model_override {
        vitals.current_model = Some(m);
    }

    let sim_p = sim_ledger_path();
    let tel_p = agy_telemetry_path();
    let bea_p = fleet_beacons_path();

    match sub {
        "status" | "budget" => {
            let st = build_status_json(max_usd, max_uncached_tok, &vitals);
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
                println!("Totals: runs={} · lanes={} · $0 local offload={:.1}% · vitals={} ({} tok)",
                    t["runs"].as_u64().unwrap_or(0),
                    t["lanes"].as_u64().unwrap_or(0),
                    t["local_offload_pct"].as_f64().unwrap_or(100.0),
                    vitals.regime,
                    vitals.ctx_tok,
                );
            }
            return;
        }
        "beacons" => {
            let rows = read_beacons_tail(&bea_p, tail_n, run_id_filter.as_deref(), lane_filter.as_deref());
            if as_json {
                let out = json!({
                    "ok": true,
                    "schema": "gas-beacon/1.0",
                    "path": bea_p.display().to_string(),
                    "count": rows.len(),
                    "beacons": rows,
                });
                println!("{}", serde_json::to_string_pretty(&out).unwrap());
            } else {
                println!("GAS-v2 Beacons ({} shown from {}):", rows.len(), bea_p.display());
                for r in &rows {
                    let ts = r["ts_epoch"].as_u64().unwrap_or(0);
                    let st = r["state"].as_str().unwrap_or("?");
                    let rid = r["run_id"].as_str().unwrap_or("-");
                    let ln = r["lane"].as_str().unwrap_or("-");
                    let tr = r["tier"].as_str().unwrap_or("-");
                    let unc = r["uncached_tok"].as_u64().unwrap_or(0);
                    let ws = r["wall_sec"].as_f64().unwrap_or(0.0);
                    let vx = r["verify_exit"].as_i64().map(|x| x.to_string()).unwrap_or_else(|| "-".into());
                    let ms = r["merit_score"].as_f64().unwrap_or(0.0);
                    println!("  [{st:7}] ts={ts} run={rid} lane={ln:14} tier={tr:16} unc={unc:6} wall={ws:5.2}s vexit={vx:3} merit={ms:.4}");
                }
            }
            return;
        }
        "merit" => {
            let rows = compute_merit_table_from_paths(&archetype_arg, &sim_p, &tel_p, &bea_p);
            let neon_allowed = !vitals.is_critical() && (vitals.ctx_tok <= DEFAULT_MAX_CTX_TOK || allow_neon_above_80k);
            let entries_json: Vec<Value> = rows
                .iter()
                .map(|r| {
                    let eligible_now = r.tier != Tier::Tier3Neon || neon_allowed;
                    json!({
                        "tier": r.tier.as_str(),
                        "model": r.model,
                        "archetype": r.archetype,
                        "pass_rate": (r.pass_rate * 10_000.0).round() / 10_000.0,
                        "avg_uncached_k": (r.avg_uncached_k * 100.0).round() / 100.0,
                        "merit_score": (r.merit_score * 10_000.0).round() / 10_000.0,
                        "qin_rank": r.qin_rank,
                        "qin_title": r.qin_title,
                        "samples": r.samples,
                        "eligible_now": eligible_now,
                    })
                })
                .collect();
            let payload = json!({
                "ok": true,
                "archetype": archetype_arg,
                "formula": "pass_rate * (1.0 / (1.0 + avg_uncached_k / 100.0))",
                "vitals": {
                    "present": vitals.present,
                    "regime": vitals.regime,
                    "ctx_tok": vitals.ctx_tok,
                    "current_model": vitals.current_model,
                    "model_flips": vitals.model_flips,
                    "source": vitals.source,
                    "critical": vitals.is_critical(),
                    "neon_allowed": neon_allowed,
                },
                "rankings": entries_json,
            });
            if as_json {
                println!("{}", serde_json::to_string_pretty(&payload).unwrap());
            } else {
                println!(
                    "Qin 20-Rank Merit Table (archetype={} · vitals={} {} tok · neon_allowed={}):",
                    archetype_arg, vitals.regime, vitals.ctx_tok, neon_allowed
                );
                for r in &rows {
                    let lock = if r.tier == Tier::Tier3Neon && !neon_allowed { " [BLOCKED]" } else { "" };
                    println!(
                        "  R{:02} {:14} | {:16} | {:22} | merit={:.4} | pass={:.1}% | unc={:5.1}k | n={}{}",
                        r.qin_rank,
                        r.qin_title,
                        r.tier.as_str(),
                        r.model,
                        r.merit_score,
                        r.pass_rate * 100.0,
                        r.avg_uncached_k,
                        r.samples,
                        lock
                    );
                }
            }
            return;
        }
        "route" => {
            let (tri_h, tri_m, _) = probe_tricameral_socks();
            let tri_live = tri_h || tri_m;
            if let Some(ref ep) = edict_path {
                let edict = match load_edict_file(ep) {
                    Ok(e) => e,
                    Err(e) => {
                        eprintln!("Error: {e}");
                        std::process::exit(1);
                    }
                };
                if let Err(conflicts) = validate_disjoint_scopes(&edict.lanes) {
                    let err = json!({"ok": false, "blocked_by": "scope_overlap", "conflicts": conflicts});
                    if as_json {
                        println!("{}", serde_json::to_string_pretty(&err).unwrap());
                    } else {
                        for c in &conflicts {
                            eprintln!("[Disjoint Scope Gate] {c}");
                        }
                    }
                    std::process::exit(1);
                }
                match edict_to_lanes(&edict, timeout_sec, confined, tri_live, &vitals, allow_tier3, allow_neon_above_80k, &sim_p, &tel_p, &bea_p) {
                    Ok((_, rail_violations, route_details)) => {
                        let ok = rail_violations.is_empty();
                        let out = json!({
                            "ok": ok,
                            "edict_id": edict.edict_id,
                            "vitals": {"regime": vitals.regime, "ctx_tok": vitals.ctx_tok, "critical": vitals.is_critical()},
                            "violations": rail_violations,
                            "routes": route_details,
                        });
                        if as_json {
                            println!("{}", serde_json::to_string_pretty(&out).unwrap());
                        } else {
                            println!("Edict Route '{}' ({} lanes · vitals={} {} tok):", edict.edict_id, route_details.len(), vitals.regime, vitals.ctx_tok);
                            for r in &route_details {
                                println!(
                                    "  - {:16} [{}] -> {:16} ({}) merit={:.4} R{:02}",
                                    r["lane"].as_str().unwrap_or("?"),
                                    r["archetype"].as_str().unwrap_or("?"),
                                    r["selected_tier"].as_str().unwrap_or("?"),
                                    r["model"].as_str().unwrap_or("?"),
                                    r["merit_score"].as_f64().unwrap_or(0.0),
                                    r["qin_rank"].as_u64().unwrap_or(0),
                                );
                            }
                            for v in &rail_violations {
                                eprintln!("[Lakshmi Rail] BLOCKED: {v}");
                            }
                        }
                        if !ok {
                            std::process::exit(3);
                        }
                    }
                    Err(e) => {
                        eprintln!("Error: {e}");
                        std::process::exit(1);
                    }
                }
                return;
            }
            let task = task_arg.unwrap_or_else(|| positional.join(" "));
            let rows = compute_merit_table_from_paths(&archetype_arg, &sim_p, &tel_p, &bea_p);
            let dec = match route_with_merit(
                &task,
                &archetype_arg,
                &preferred_tier_arg,
                &rows,
                &vitals,
                allow_neon_above_80k,
                allow_tier3,
                tri_live,
                DEFAULT_MAX_CTX_TOK,
            ) {
                Ok(d) => d,
                Err(e) => {
                    eprintln!("Error: {e}");
                    std::process::exit(1);
                }
            };
            let out = json!({
                "ok": !dec.blocked,
                "archetype": archetype_arg,
                "preferred_tier": preferred_tier_arg,
                "selected_tier": dec.selected_tier.as_str(),
                "model": dec.model,
                "merit_score": (dec.merit_score * 10_000.0).round() / 10_000.0,
                "qin_rank": dec.qin_rank,
                "qin_title": dec.qin_title,
                "neon_refused": dec.neon_refused,
                "no_flip_pinned": dec.no_flip_pinned,
                "blocked": dec.blocked,
                "diagnostics": dec.diagnostics,
                "vitals": {
                    "regime": vitals.regime,
                    "ctx_tok": vitals.ctx_tok,
                    "current_model": vitals.current_model,
                    "critical": vitals.is_critical(),
                }
            });
            if as_json {
                println!("{}", serde_json::to_string_pretty(&out).unwrap());
            } else {
                println!(
                    "Route -> {} ({}) · merit={:.4} (R{:02} {}) · vitals={} ({} tok){}",
                    dec.selected_tier.as_str(),
                    dec.model,
                    dec.merit_score,
                    dec.qin_rank,
                    dec.qin_title,
                    vitals.regime,
                    vitals.ctx_tok,
                    if dec.blocked { " [BLOCKED]" } else { "" }
                );
                for d in &dec.diagnostics {
                    eprintln!("  [Rail] {d}");
                }
            }
            if dec.blocked {
                std::process::exit(3);
            }
            return;
        }
        "edict" => {
            let ep = edict_path
                .or_else(|| positional.first().map(PathBuf::from))
                .unwrap_or_else(|| {
                    eprintln!("Error: provide an edict path via `wm-fleet edict <FILE>` or `--edict <FILE>`.");
                    std::process::exit(1);
                });
            let edict = match load_edict_file(&ep) {
                Ok(e) => e,
                Err(e) => {
                    eprintln!("Error: {e}");
                    std::process::exit(1);
                }
            };
            if let Err(conflicts) = validate_disjoint_scopes(&edict.lanes) {
                let err = json!({
                    "ok": false,
                    "edict_id": edict.edict_id,
                    "blocked_by": "scope_overlap",
                    "conflicts": conflicts,
                });
                if as_json {
                    println!("{}", serde_json::to_string_pretty(&err).unwrap());
                } else {
                    eprintln!("[Disjoint Scope Gate] Edict '{}' REJECTED:", edict.edict_id);
                    for c in &conflicts {
                        eprintln!("  - {c}");
                    }
                }
                std::process::exit(1);
            }
            let (tri_h, tri_m, _) = probe_tricameral_socks();
            let tri_live = tri_h || tri_m;
            let (lanes, mut rail_violations, route_details) = match edict_to_lanes(
                &edict,
                timeout_sec,
                confined,
                tri_live,
                &vitals,
                allow_tier3,
                allow_neon_above_80k,
                &sim_p,
                &tel_p,
                &bea_p,
            ) {
                Ok(x) => x,
                Err(e) => {
                    eprintln!("Error: {e}");
                    std::process::exit(1);
                }
            };
            // Secret preflight check on edict tasks
            for l in &lanes {
                if let Some(reason) = detect_inline_secret(&l.spec) {
                    let err = json!({"ok": false, "blocked_by": "secret_preflight", "lane": l.name, "reason": reason});
                    if as_json {
                        println!("{}", serde_json::to_string_pretty(&err).unwrap());
                    } else {
                        eprintln!("[Secret Preflight Guard] Blocked lane '{}': {reason}", l.name);
                    }
                    std::process::exit(2);
                }
            }
            let est_tok_sum: u64 = lanes.iter().map(|l| l.est_uncached_tok).sum();
            let cap_tok = if max_uncached_explicit { max_uncached_tok } else { edict.max_uncached_tok };
            if est_tok_sum > cap_tok {
                rail_violations.push(format!(
                    "edict planned uncached tokens {est_tok_sum} exceeds max_uncached_tok {cap_tok}"
                ));
            }
            let ok = rail_violations.is_empty();
            let payload = json!({
                "ok": ok,
                "edict_id": edict.edict_id,
                "goal": edict.goal,
                "repo": edict.repo,
                "verify_cmd": edict.verify_cmd,
                "disjoint_scopes": true,
                "max_uncached_tok": cap_tok,
                "est_uncached_tok": est_tok_sum,
                "max_ctx_tok": edict.max_ctx_tok,
                "allow_neon_above_80k": edict.allow_neon_above_80k,
                "vitals": {"regime": vitals.regime, "ctx_tok": vitals.ctx_tok, "critical": vitals.is_critical()},
                "violations": rail_violations,
                "lanes": route_details,
            });
            if as_json {
                println!("{}", serde_json::to_string_pretty(&payload).unwrap());
            } else {
                println!(
                    "Edict '{}' [{}]: {} disjoint lanes · est={} / {} unc tok · max_ctx={} · allow_neon_above_80k={}",
                    edict.edict_id,
                    if ok { "VALID" } else { "BLOCKED" },
                    lanes.len(),
                    est_tok_sum,
                    cap_tok,
                    edict.max_ctx_tok,
                    edict.allow_neon_above_80k,
                );
                for r in &route_details {
                    println!(
                        "  - {:16} | {:12} | {:16} | merit={:.4} (R{:02}) | scopes={}",
                        r["lane"].as_str().unwrap_or("?"),
                        r["archetype"].as_str().unwrap_or("?"),
                        r["selected_tier"].as_str().unwrap_or("?"),
                        r["merit_score"].as_f64().unwrap_or(0.0),
                        r["qin_rank"].as_u64().unwrap_or(0),
                        r["scope_paths"],
                    );
                }
                for v in &rail_violations {
                    eprintln!("[Edict Policy Gate] BLOCKED: {v}");
                }
            }
            if !ok {
                std::process::exit(3);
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
    let mut pre_violations: Vec<String> = Vec::new();
    let mut effective_max_ctx_tok = DEFAULT_MAX_CTX_TOK;
    let mut effective_allow_neon = allow_neon_above_80k;
    let mut loaded_edict_id: Option<String> = None;

    if let Some(ref ep) = edict_path {
        let edict = match load_edict_file(ep) {
            Ok(e) => e,
            Err(e) => {
                eprintln!("Error: {e}");
                std::process::exit(1);
            }
        };
        loaded_edict_id = Some(edict.edict_id.clone());
        if let Err(conflicts) = validate_disjoint_scopes(&edict.lanes) {
            let err = json!({
                "ok": false,
                "edict_id": edict.edict_id,
                "blocked_by": "scope_overlap",
                "conflicts": conflicts,
            });
            if as_json {
                println!("{}", serde_json::to_string_pretty(&err).unwrap());
            } else {
                for c in &conflicts {
                    eprintln!("[Disjoint Scope Gate] {c}");
                }
            }
            std::process::exit(1);
        }
        if !max_uncached_explicit {
            max_uncached_tok = edict.max_uncached_tok;
        }
        effective_max_ctx_tok = edict.max_ctx_tok;
        effective_allow_neon = effective_allow_neon || edict.allow_neon_above_80k;
        match edict_to_lanes(
            &edict,
            timeout_sec,
            confined,
            tri_live,
            &vitals,
            allow_tier3,
            effective_allow_neon,
            &sim_p,
            &tel_p,
            &bea_p,
        ) {
            Ok((ls, rv, _)) => {
                lanes.extend(ls);
                pre_violations.extend(rv);
            }
            Err(e) => {
                eprintln!("Error: {e}");
                std::process::exit(1);
            }
        }
    }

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
        eprintln!("Error: provide at least one --lane, --manifest, or --edict.");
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

    // 2. Lakshmi Safety Rails, Tier-3 opt-in & Pre-Spend Budget Gate (fail-closed, exit 3)
    let ledger = read_ledger_stats();
    let est_usd_sum: f64 = lanes.iter().map(|l| l.est_usd).sum();
    let est_tok_sum: u64 = lanes.iter().map(|l| l.est_uncached_tok).sum();
    let projected_usd_24h = ledger.usd_24h + est_usd_sum;
    let projected_tok_24h = ledger.uncached_tok_24h + est_tok_sum;
    let zero_cost_count = lanes.iter().filter(|l| l.tier.is_zero_cost()).count();
    let offload_pct = ((zero_cost_count as f64 / lanes.len() as f64) * 1000.0).round() / 10.0;

    let mut violations: Vec<String> = pre_violations;
    if !allow_tier3 && lanes.iter().any(|l| l.tier == Tier::Tier3Neon) {
        violations.push("tier3-neon lane present without --allow-tier3".into());
    }
    if vitals.is_critical() && lanes.iter().any(|l| l.tier == Tier::Tier3Neon) {
        violations.push(format!(
            "Lakshmi Critical Refusal: parent regime='{}' (ctx_tok={} >= {CRITICAL_CTX_TOK}); refusing tier3-neon spawn",
            vitals.regime, vitals.ctx_tok
        ));
    }
    if vitals.ctx_tok > effective_max_ctx_tok && !effective_allow_neon && lanes.iter().any(|l| l.tier == Tier::Tier3Neon) {
        violations.push(format!(
            "Neon >80k Gate: ctx_tok={} exceeds max_ctx_tok={} with allow_neon_above_80k=false",
            vitals.ctx_tok, effective_max_ctx_tok
        ));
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
                "model": l.model,
                "archetype": l.archetype,
                "scope_paths": l.scope_paths,
                "merit_score": (l.merit_score * 10_000.0).round() / 10_000.0,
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
        if sub == "run" && !ok {
            let blocked_run_id = format!("flt-blk-{}-{}", unix_now_secs(), std::process::id());
            for l in &lanes {
                append_beacon(&build_beacon(
                    &blocked_run_id,
                    &l.name,
                    l.tier,
                    "BLOCKED",
                    0,
                    0.0,
                    Some(3),
                    "",
                    l.merit_score,
                    &l.archetype,
                ));
            }
        }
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
            "vitals": {"regime": vitals.regime, "ctx_tok": vitals.ctx_tok, "critical": vitals.is_critical()},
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
    let run_id_ref = &run_id;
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
                        append_beacon(&build_beacon(
                            run_id_ref,
                            &lane.name,
                            lane.tier,
                            "BLOCKED",
                            0,
                            0.0,
                            Some(3),
                            "",
                            lane.merit_score,
                            &lane.archetype,
                        ));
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

                append_beacon(&build_beacon(
                    run_id_ref,
                    &lane.name,
                    lane.tier,
                    "RUNNING",
                    0,
                    0.0,
                    None,
                    "",
                    lane.merit_score,
                    &lane.archetype,
                ));

                let mut active_tier = lane.tier;
                let mut attempts = 0usize;
                let mut exit_code = 1i32;
                let mut timed_out = false;
                let mut dur_ms = 0u64;
                let mut preview = String::new();

                for attempt in 0..=retries {
                    attempts = attempt + 1;
                    let (ec, to, dm, out) = execute_lane_once(lane, &active_tier, dry_run, false);
                    exit_code = ec;
                    timed_out = to;
                    dur_ms += dm;
                    preview = out;
                    if ec == 0 && !to {
                        break;
                    }
                    if attempt == 0 {
                        if let Some(fb) = lane.fallback {
                            active_tier = fb;
                        }
                    }
                    if attempt < retries {
                        let backoff_ms = 200u64.saturating_mul(1u64 << attempt.min(4));
                        thread::sleep(Duration::from_millis(backoff_ms));
                    }
                }

                let cwd = lane
                    .cwd
                    .as_deref()
                    .map(PathBuf::from)
                    .unwrap_or_else(|| env::current_dir().unwrap_or_else(|_| PathBuf::from(".")));
                let mut verify_exit = exit_code;
                if exit_code == 0 && !timed_out && !dry_run {
                    if let Some(ref vcmd) = lane.verify_cmd {
                        if !vcmd.trim().is_empty() && vcmd.trim() != lane.spec.trim() {
                            let shell = if Path::new("/bin/bash").is_file() { "/bin/bash" } else { "/bin/sh" };
                            let (vec, vto, vdm, _) = run_cmd_timeout(shell, &["-c".into(), vcmd.clone()], &cwd, lane.timeout_sec);
                            dur_ms += vdm;
                            verify_exit = if vto { 124 } else { vec };
                        }
                    }
                }

                let passed = exit_code == 0 && !timed_out && verify_exit == 0;
                let actual_usd = if dry_run || active_tier.is_zero_cost() { 0.0 } else { lane.est_usd };
                let actual_tok = if dry_run || active_tier.is_zero_cost() { 0 } else { lane.est_uncached_tok };
                let status_str = if timed_out {
                    "timeout"
                } else if passed {
                    "pass"
                } else {
                    "fail"
                };
                let beacon_state = if passed { "PASS" } else { "FAIL" };
                let diff_sha = compute_lane_diff_sha(&cwd, &preview, dry_run);

                append_beacon(&build_beacon(
                    run_id_ref,
                    &lane.name,
                    active_tier,
                    beacon_state,
                    actual_tok,
                    (dur_ms as f64) / 1000.0,
                    Some(verify_exit),
                    &diff_sha,
                    lane.merit_score,
                    &lane.archetype,
                ));

                let row = json!({
                    "name": lane.name,
                    "tier": active_tier.as_str(),
                    "model": active_tier.default_model(),
                    "status": status_str,
                    "exit_code": exit_code,
                    "verify_exit": verify_exit,
                    "timed_out": timed_out,
                    "attempts": attempts,
                    "duration_ms": dur_ms,
                    "actual_usd": (actual_usd * 10_000.0).round() / 10_000.0,
                    "actual_uncached_tok": actual_tok,
                    "diff_sha": diff_sha,
                    "merit_score": (lane.merit_score * 10_000.0).round() / 10_000.0,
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

    if !dry_run && failed_cnt == 0 {
        let braid_id = resolve_braid_edict_id(
            edict_id_arg.as_deref(),
            loaded_edict_id.as_deref(),
            &run_id,
        );
        let tier = lane_outcomes
            .iter()
            .find_map(|r| r.get("tier").and_then(|t| t.as_str()))
            .unwrap_or("tier1-local");
        let diff_sha = lane_outcomes
            .iter()
            .find_map(|r| {
                r.get("diff_sha")
                    .and_then(|v| v.as_str())
                    .filter(|s| !s.is_empty())
            })
            .unwrap_or("");
        let evidence = format!("run lanes_passed={passed_cnt}/{}", lanes.len());
        emit_braid_completion(&braid_id, "run", tier, 0, diff_sha, &evidence);
    }

    if failed_cnt > 0 {
        std::process::exit(1);
    }
}

#[cfg(test)]
fn braid_test_set_env(key: &str, value: Option<&str>) {
    unsafe {
        match value {
            Some(v) => env::set_var(key, v),
            None => env::remove_var(key),
        }
    }
}

#[cfg(test)]
fn braid_env_lock() -> std::sync::MutexGuard<'static, ()> {
    static LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());
    LOCK.lock().unwrap_or_else(|poison| poison.into_inner())
}

/// Serializes process-global braid env vars for in-process fleet tests.
#[cfg(test)]
pub(crate) struct BraidEnvGuard {
    prev_sangha: Option<String>,
    prev_ide: Option<String>,
    prev_edict: Option<String>,
    _lock: std::sync::MutexGuard<'static, ()>,
}

#[cfg(test)]
impl BraidEnvGuard {
    pub(crate) fn isolate(sangha: Option<&Path>, ide: Option<&Path>, edict: Option<&str>) -> Self {
        let guard = Self {
            prev_sangha: env::var("SANGHA_IDE_DB").ok(),
            prev_ide: env::var("WM_IDE_CHAT_DB").ok(),
            prev_edict: env::var("WM_EDICT_ID").ok(),
            _lock: braid_env_lock(),
        };
        braid_test_set_env("SANGHA_IDE_DB", sangha.map(|p| p.to_string_lossy()).as_deref());
        braid_test_set_env("WM_IDE_CHAT_DB", ide.map(|p| p.to_string_lossy()).as_deref());
        braid_test_set_env("WM_EDICT_ID", edict);
        guard
    }
}

#[cfg(test)]
impl Drop for BraidEnvGuard {
    fn drop(&mut self) {
        braid_test_set_env("SANGHA_IDE_DB", self.prev_sangha.as_deref());
        braid_test_set_env("WM_IDE_CHAT_DB", self.prev_ide.as_deref());
        braid_test_set_env("WM_EDICT_ID", self.prev_edict.as_deref());
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_test_dir(tag: &str) -> PathBuf {
        let dir = env::temp_dir().join(format!(
            "wm_fleet_test_{}_{}_{}",
            tag,
            std::process::id(),
            unix_now_secs()
        ));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn test_edict_yaml_and_json_parsing() {
        let yaml = r#"
# GAS-v2 Edict example
edict_id: "edict-gas-v2-01"
goal: "Upgrade fleet merit routing and beacon bus"
repo: "/tmp/repo"
verify_cmd: "cargo test"
max_uncached_tok: 180000
max_ctx_tok: 80000
allow_neon_above_80k: false
lanes:
  - name: "lane-rust"
    scope_paths:
      - "tools/wm-fleet/src/main.rs"
    task: "Implement merit router: zero-dep YAML parser"
    archetype: "rust_build"
    verify_cmd: "cargo test --manifest-path tools/wm-fleet/Cargo.toml"
    budget_tok: 45000
    preferred_tier: "auto"
  - name: "lane-docs"
    scope_paths: ["plugin/skills/agent-orchestration-patterns/SKILL.md"]
    task: "Document GAS-v2 battle drills"
    archetype: "synthesis"
    budget_tok: 12000
    preferred_tier: "tier2-grok"
"#;
        let e = parse_edict_str(yaml).expect("YAML edict should parse");
        assert_eq!(e.edict_id, "edict-gas-v2-01");
        assert_eq!(e.max_uncached_tok, 180_000);
        assert_eq!(e.max_ctx_tok, 80_000);
        assert!(!e.allow_neon_above_80k);
        assert_eq!(e.lanes.len(), 2);
        assert_eq!(e.lanes[0].name, "lane-rust");
        assert_eq!(e.lanes[0].scope_paths, vec!["tools/wm-fleet/src/main.rs"]);
        assert_eq!(e.lanes[0].task, "Implement merit router: zero-dep YAML parser");
        assert_eq!(e.lanes[1].preferred_tier, "tier2-grok");
        assert_eq!(e.lanes[1].scope_paths, vec!["plugin/skills/agent-orchestration-patterns/SKILL.md"]);

        let js = r#"{
            "edict_id": "edict-json-02",
            "goal": "JSON parity",
            "max_uncached_tok": 90000,
            "max_ctx_tok": 80000,
            "allow_neon_above_80k": false,
            "lanes": [
                {"name": "a", "scope_paths": ["src/a.rs"], "task": "edit a", "archetype": "code", "budget_tok": 20000, "preferred_tier": "auto"}
            ]
        }"#;
        let ej = parse_edict_str(js).expect("JSON edict should parse");
        assert_eq!(ej.edict_id, "edict-json-02");
        assert_eq!(ej.lanes.len(), 1);
        assert_eq!(ej.lanes[0].scope_paths, vec!["src/a.rs"]);
    }

    #[test]
    fn test_overlapping_scope_rejection() {
        let mk = |name: &str, scopes: Vec<&str>| EdictLane {
            name: name.into(),
            scope_paths: scopes.into_iter().map(str::to_string).collect(),
            task: "work".into(),
            archetype: "code".into(),
            verify_cmd: None,
            budget_tok: 10_000,
            preferred_tier: "auto".into(),
            preset: "synthesis".into(),
            cwd: None,
            timeout_sec: None,
            confined: None,
        };

        // Disjoint lanes pass
        let ok_lanes = vec![
            mk("lane-a", vec!["tools/wm-fleet/src/main.rs"]),
            mk("lane-b", vec!["plugin/skills/agent-orchestration-patterns/SKILL.md"]),
        ];
        assert!(validate_disjoint_scopes(&ok_lanes).is_ok());

        // Exact file overlap rejected
        let dup_lanes = vec![
            mk("lane-a", vec!["./tools/wm-fleet/src/main.rs"]),
            mk("lane-b", vec!["tools/wm-fleet/src/main.rs"]),
        ];
        let err = validate_disjoint_scopes(&dup_lanes).unwrap_err();
        assert_eq!(err.len(), 1);
        assert!(err[0].contains("lane-a") && err[0].contains("lane-b"));

        // Nested directory prefix overlap rejected
        let nested_lanes = vec![
            mk("lane-parent", vec!["tools/wm-fleet/"]),
            mk("lane-child", vec!["tools/wm-fleet/src/main.rs"]),
        ];
        assert!(validate_disjoint_scopes(&nested_lanes).is_err());

        // Root wildcard overlap rejected
        let root_lanes = vec![
            mk("lane-all", vec!["."]),
            mk("lane-one", vec!["src/lib.rs"]),
        ];
        assert!(validate_disjoint_scopes(&root_lanes).is_err());
    }

    #[test]
    fn test_qin_merit_scoring_cold_start_and_empirical() {
        let td = temp_test_dir("merit");
        let sim_p = td.join("sim_ledger.jsonl");
        let tel_p = td.join("agy_telemetry.jsonl");
        let bea_p = td.join("fleet_beacons.jsonl");

        // 1. Cold-start ordering: tricameral $0 > local $0 > grok-4.7 > hydrogen-high > neon <80k
        let cold = compute_merit_table_from_paths("general", &sim_p, &tel_p, &bea_p);
        let sc = |t: Tier| merit_score_for_tier(&cold, t);
        assert!(sc(Tier::Tier0Tricameral) > sc(Tier::Tier1Local));
        assert!(sc(Tier::Tier1Local) > sc(Tier::Tier2Grok));
        assert!(sc(Tier::Tier2Grok) > sc(Tier::Tier2Hydrogen));
        assert!(sc(Tier::Tier2Hydrogen) > sc(Tier::Tier3Neon));
        assert!((sc(Tier::Tier2Grok) - (0.84 / 1.06)).abs() < 1e-6);

        // 2. Empirical data updates merit score using formula pass_rate * (1 / (1 + avg_uncached_k / 100))
        fs::write(
            &sim_p,
            concat!(
                "{\"domain\":\"rust_build\",\"model\":\"gemini-4-hydrogen-high\",\"status\":\"kept\"}\n",
                "{\"domain\":\"rust_build\",\"model\":\"gemini-4-hydrogen-high\",\"status\":\"kept\"}\n",
                "{\"domain\":\"rust_build\",\"model\":\"gemini-4-neon-high\",\"status\":\"failed\"}\n"
            ),
        )
        .unwrap();
        fs::write(
            &tel_p,
            concat!(
                "{\"model\":\"gemini-4-hydrogen-high\",\"session_uncached\":10000}\n",
                "{\"model\":\"gemini-4-neon-high\",\"session_uncached\":150000}\n"
            ),
        )
        .unwrap();
        fs::write(
            &bea_p,
            concat!(
                "{\"schema\":\"gas-beacon/1.0\",\"tier\":\"tier2-hydrogen\",\"model\":\"gemini-4-hydrogen-high\",\"state\":\"PASS\",\"uncached_tok\":8000,\"archetype\":\"rust_build\"}\n",
                "{\"schema\":\"gas-beacon/1.0\",\"tier\":\"tier2-grok\",\"model\":\"grok-4.7\",\"state\":\"FAIL\",\"uncached_tok\":40000,\"archetype\":\"rust_build\"}\n",
                "{\"schema\":\"gas-beacon/1.0\",\"tier\":\"tier2-grok\",\"model\":\"grok-4.7\",\"state\":\"FAIL\",\"uncached_tok\":40000,\"archetype\":\"rust_build\"}\n"
            ),
        )
        .unwrap();

        let emp = compute_merit_table_from_paths("rust_build", &sim_p, &tel_p, &bea_p);
        let h_sc = merit_score_for_tier(&emp, Tier::Tier2Hydrogen);
        let g_sc = merit_score_for_tier(&emp, Tier::Tier2Grok);
        let n_sc = merit_score_for_tier(&emp, Tier::Tier3Neon);
        assert!(h_sc > g_sc, "Hydrogen ({h_sc}) should outrank failing Grok ({g_sc}) for rust_build");
        assert!(h_sc > n_sc, "Hydrogen ({h_sc}) should outrank bloated/failing Neon ({n_sc})");

        let _ = fs::remove_dir_all(&td);
    }

    #[test]
    fn test_lakshmi_critical_regime_refuses_neon_and_no_flip_above_80k() {
        let td = temp_test_dir("vitals");
        let vp = td.join("vitals.json");
        fs::write(
            &vp,
            r#"{"regime":"critical","ctx_tok":215000,"current_model":"gemini-4-neon-high","model_flips":1}"#,
        )
        .unwrap();
        let vitals = read_vitals_from_path(&vp);
        assert!(vitals.present);
        assert!(vitals.is_critical());
        assert_eq!(vitals.ctx_tok, 215_000);

        let merit_rows = compute_merit_table_from_paths("architecture", &td.join("none1"), &td.join("none2"), &td.join("none3"));

        // Explicit tier3-neon in critical regime MUST be refused/blocked even when allow_tier3=true
        let dec = route_with_merit(
            "architect new engine",
            "architecture",
            "tier3-neon",
            &merit_rows,
            &vitals,
            true,
            true,
            false,
            80_000,
        )
        .unwrap();
        assert!(dec.neon_refused);
        assert!(dec.blocked);
        assert_eq!(dec.selected_tier, Tier::Tier2Hydrogen);
        assert!(dec.diagnostics.iter().any(|d| d.contains("Lakshmi Critical Refusal")));

        // No-Flip-Above-80k: at 110k on Hydrogen, requesting Grok pins to Hydrogen (no mid-session flip)
        let vitals_110k = VitalsSnapshot {
            present: true,
            regime: "elevated".into(),
            ctx_tok: 110_000,
            current_model: Some("gemini-4-hydrogen-high".into()),
            model_flips: 0,
            source: "test".into(),
        };
        let dec_pin = route_with_merit(
            "audit repository",
            "audit",
            "tier2-grok",
            &merit_rows,
            &vitals_110k,
            false,
            false,
            false,
            80_000,
        )
        .unwrap();
        assert!(dec_pin.no_flip_pinned);
        assert!(!dec_pin.blocked);
        assert_eq!(dec_pin.selected_tier, Tier::Tier2Hydrogen);
        assert!(dec_pin.diagnostics.iter().any(|d| d.contains("No-Flip-Above-80k")));

        let _ = fs::remove_dir_all(&td);
    }

    #[test]
    fn test_gas_beacon_emission_and_tail_inspection() {
        let td = temp_test_dir("beacons");
        let bp = td.join("fleet_beacons.jsonl");

        let b1 = build_beacon("run-1", "lane-a", Tier::Tier2Hydrogen, "RUNNING", 0, 0.0, None, "", 0.7288, "rust_build");
        let b2 = build_beacon("run-1", "lane-a", Tier::Tier2Hydrogen, "PASS", 14200, 12.345, Some(0), "abc123def456", 0.7288, "rust_build");
        let b3 = build_beacon("run-2", "lane-b", Tier::Tier3Neon, "BLOCKED", 0, 0.0, Some(3), "", 0.5935, "architecture");
        append_beacon_to(&bp, &b1);
        append_beacon_to(&bp, &b2);
        append_beacon_to(&bp, &b3);

        let all = read_beacons_tail(&bp, 10, None, None);
        assert_eq!(all.len(), 3);
        assert_eq!(all[0]["schema"], "gas-beacon/1.0");
        assert_eq!(all[0]["state"], "RUNNING");
        assert!(all[0]["verify_exit"].is_null());
        assert_eq!(all[1]["state"], "PASS");
        assert_eq!(all[1]["uncached_tok"], 14200);
        assert_eq!(all[1]["verify_exit"], 0);
        assert_eq!(all[1]["diff_sha"], "abc123def456");
        assert_eq!(all[2]["state"], "BLOCKED");

        let tail2 = read_beacons_tail(&bp, 2, None, None);
        assert_eq!(tail2.len(), 2);
        assert_eq!(tail2[0]["state"], "PASS");
        assert_eq!(tail2[1]["state"], "BLOCKED");

        let filtered = read_beacons_tail(&bp, 10, Some("run-1"), Some("lane-a"));
        assert_eq!(filtered.len(), 2);

        let _ = fs::remove_dir_all(&td);
    }

    #[test]
    fn test_edict_to_lanes_enforces_critical_refusal() {
        let td = temp_test_dir("edict_lanes");
        let yaml = r#"
edict_id: "edict-crit-check"
goal: "Verify critical regime refuses Neon lane"
max_uncached_tok: 120000
max_ctx_tok: 80000
allow_neon_above_80k: false
lanes:
  - name: "neon-lane"
    scope_paths: ["tools/a.rs"]
    task: "Deep architecture"
    archetype: "architecture"
    budget_tok: 40000
    preferred_tier: "tier3-neon"
  - name: "local-lane"
    scope_paths: ["tools/b.rs"]
    task: "cargo test"
    archetype: "test"
    budget_tok: 0
    preferred_tier: "auto"
"#;
        let edict = parse_edict_str(yaml).unwrap();
        assert!(validate_disjoint_scopes(&edict.lanes).is_ok());
        let critical_vitals = VitalsSnapshot {
            present: true,
            regime: "critical".into(),
            ctx_tok: 220_000,
            current_model: Some("gemini-4-neon-high".into()),
            model_flips: 2,
            source: "test".into(),
        };
        let (lanes, violations, _) = edict_to_lanes(
            &edict,
            60,
            false,
            false,
            &critical_vitals,
            true,
            false,
            &td.join("s.jsonl"),
            &td.join("t.jsonl"),
            &td.join("b.jsonl"),
        )
        .unwrap();
        assert_eq!(lanes.len(), 2);
        assert_eq!(lanes[0].tier, Tier::Tier2Hydrogen);
        assert_eq!(lanes[1].tier, Tier::Tier1Local);
        assert!(
            violations.iter().any(|v| v.contains("Lakshmi Critical Refusal")),
            "expected critical refusal violation, got: {violations:?}"
        );
        let _ = fs::remove_dir_all(&td);
    }

    #[test]
    fn test_tier2_grok_runner_command_selection() {
        let mut lane = LaneSpec {
            name: "grok-ask".into(),
            tier: Tier::Tier2Grok,
            spec: "Summarize module architecture".into(),
            preset: "synthesis".into(),
            cwd: Some("/tmp/repo".into()),
            timeout_sec: 120,
            confined: false,
            fallback: None,
            est_usd: 0.02,
            est_uncached_tok: 6000,
            archetype: "synthesis".into(),
            scope_paths: Vec::new(),
            verify_cmd: None,
            merit_score: 0.79,
            model: "grok-4.7".into(),
        };
        let cwd = Path::new("/tmp/repo");
        let fleet_bin = PathBuf::from("/usr/local/bin/wm-grok-fleet");
        let swarm_bin = PathBuf::from("/usr/local/bin/wm-grok-swarm");

        // 1. Prefers wm-grok-fleet ask mode when both binaries exist
        let (bin, args) = select_tier2_grok_command(
            &lane,
            cwd,
            Some(fleet_bin.clone()),
            Some(swarm_bin.clone()),
        )
        .expect("should select wm-grok-fleet");
        assert_eq!(bin, fleet_bin);
        assert_eq!(
            args,
            vec![
                "ask",
                "--preset",
                "synthesis",
                "--cwd",
                "/tmp/repo",
                "--quiet",
                "--",
                "Summarize module architecture",
            ]
        );

        // 2. Patch mode via wm-grok-fleet preserves confined and verify_cmd
        lane.preset = "patch".into();
        lane.confined = true;
        lane.verify_cmd = Some("cargo test".into());
        let (bin_p, args_p) =
            select_tier2_grok_command(&lane, cwd, Some(fleet_bin.clone()), None)
                .expect("should select wm-grok-fleet in patch mode");
        assert_eq!(bin_p, fleet_bin);
        assert_eq!(
            args_p,
            vec![
                "ask",
                "--preset",
                "patch",
                "--cwd",
                "/tmp/repo",
                "--quiet",
                "--confined",
                "--verify-cmd",
                "cargo test",
                "--",
                "Summarize module architecture",
            ]
        );

        // 3. Falls back to wm-grok-swarm when wm-grok-fleet is absent
        let (bin_s, args_s) =
            select_tier2_grok_command(&lane, cwd, None, Some(swarm_bin.clone()))
                .expect("should fall back to wm-grok-swarm");
        assert_eq!(bin_s, swarm_bin);
        assert_eq!(args_s[0], "worktree");

        lane.preset = "dataset".into();
        lane.confined = false;
        lane.verify_cmd = None;
        let (bin_s2, args_s2) =
            select_tier2_grok_command(&lane, cwd, None, Some(swarm_bin.clone()))
                .expect("should fall back to wm-grok-swarm ask mode");
        assert_eq!(bin_s2, swarm_bin);
        assert_eq!(
            args_s2,
            vec![
                "--mode",
                "ask",
                "--preset",
                "dataset",
                "--empty-cwd",
                "--prompt",
                "Summarize module architecture",
            ]
        );

        // 4. Fails closed when neither binary is available
        let err = select_tier2_grok_command(&lane, cwd, None, None).unwrap_err();
        assert!(err.contains("wm-grok-fleet") && err.contains("wm-grok-swarm"));
    }

    #[test]
    fn test_per_conv_vitals_isolation() {
        let td = temp_test_dir("conv_vitals");
        let global_p = td.join("vitals.json");
        let conv_id = "conv_abc1234567890_extra_chars_here";
        let san = sanitize_conv_id(conv_id);
        assert_eq!(san.len(), 20);
        assert_eq!(san, "conv_abc1234567890_e");
        let conv_p = td.join(format!("vitals_{san}.json"));

        // Global vitals.json is CRITICAL (220k ctx_tok, neon refused)
        fs::write(
            &global_p,
            r#"{"regime":"critical","ctx_tok":220000,"current_model":"gemini-4-neon-high","model_flips":2}"#,
        )
        .unwrap();
        // Per-conversation vitals_<san>.json is clean/nominal (12k ctx_tok)
        fs::write(
            &conv_p,
            r#"{"regime":"nominal","ctx_tok":12000,"current_model":"gemini-4-hydrogen-high","model_flips":0}"#,
        )
        .unwrap();

        // With conv_id present, vitals_path_in MUST select vitals_<san>.json over critical global vitals.json
        let resolved = vitals_path_in(&td, Some(conv_id));
        assert_eq!(resolved, conv_p);
        let conv_vitals = read_vitals_from_path(&resolved);
        assert!(conv_vitals.present);
        assert!(!conv_vitals.is_critical());
        assert_eq!(conv_vitals.regime, "nominal");
        assert_eq!(conv_vitals.ctx_tok, 12_000);

        // Routing with clean per-conv vitals allows tier3-neon when requested
        let merit_rows = compute_merit_table_from_paths("architecture", &td.join("n1"), &td.join("n2"), &td.join("n3"));
        let dec = route_with_merit(
            "architect new engine",
            "architecture",
            "tier3-neon",
            &merit_rows,
            &conv_vitals,
            false,
            true,
            false,
            80_000,
        )
        .unwrap();
        assert!(!dec.neon_refused);
        assert!(!dec.blocked);
        assert_eq!(dec.selected_tier, Tier::Tier3Neon);

        // Without conv_id or for another conv missing its own file, falls back to critical global vitals.json
        assert_eq!(vitals_path_in(&td, None), global_p);
        assert_eq!(vitals_path_in(&td, Some("other_missing_conv")), global_p);
        let global_vitals = read_vitals_from_path(&vitals_path_in(&td, Some("other_missing_conv")));
        assert!(global_vitals.is_critical());

        // Cross-tab conv_id mismatch in global vitals.json is rejected by read_vitals_for_conv_in
        let now_ep = unix_now_secs();
        fs::write(
            &global_p,
            format!(
                r#"{{"ts_epoch":{now_ep},"conv_id":"sibling_tab_1","regime":"critical","ctx_tok":220000,"current_model":"gemini-4-neon-high","model_flips":2}}"#
            ),
        )
        .unwrap();
        let rejected = read_vitals_for_conv_in(&td, Some("other_missing_conv"));
        assert!(!rejected.present);
        assert!(!rejected.is_critical());

        // Multi-tab (>=2 fresh vitals_*.json) suppresses ambiguous global vitals.json when conv_id is None
        fs::write(
            td.join("vitals_tab_one.json"),
            format!(r#"{{"ts_epoch":{now_ep},"regime":"critical","ctx_tok":220000}}"#),
        )
        .unwrap();
        fs::write(
            td.join("vitals_tab_two.json"),
            format!(r#"{{"ts_epoch":{now_ep},"regime":"nominal","ctx_tok":8000}}"#),
        )
        .unwrap();
        let suppressed = read_vitals_for_conv_in(&td, None);
        assert!(!suppressed.present);
        assert!(!suppressed.is_critical());

        let _ = fs::remove_dir_all(&td);
    }

    #[test]
    fn test_grok_patch_envelope_and_worktree_apply() {
        // 1. select_tier2_grok_command_with_out wires --campaign, --out, and --wall-timeout
        let lane = LaneSpec {
            name: "worker".into(),
            tier: Tier::Tier2Grok,
            spec: "Fix helper bug".into(),
            preset: "patch".into(),
            cwd: Some("/tmp/wt".into()),
            timeout_sec: 95,
            confined: false,
            fallback: None,
            est_usd: 0.04,
            est_uncached_tok: 14_000,
            archetype: "code".into(),
            scope_paths: Vec::new(),
            verify_cmd: None,
            merit_score: 0.8,
            model: "grok-4.7".into(),
        };
        let fleet_bin = PathBuf::from("/usr/local/bin/wm-grok-fleet");
        let out_p = PathBuf::from("/tmp/wmf-out.json");
        let (_, args) = select_tier2_grok_command_with_out(
            &lane,
            Path::new("/tmp/wt"),
            Some(fleet_bin),
            None,
            Some(&out_p),
            Some("wmf-camp-1"),
        )
        .unwrap();
        assert!(args.windows(2).any(|w| w == ["--campaign", "wmf-camp-1"]));
        assert!(args.windows(2).any(|w| w == ["--out", "/tmp/wmf-out.json"]));
        assert!(args.windows(2).any(|w| w == ["--wall-timeout", "95"]));

        // 2. extract_patch_paths_from_grok_envelope parses fleet results[] and swarm workers[]
        let env_fleet = r#"{"ok":true,"results":[{"id":"ask-001","patch_path":"/tmp/p1.patch"},{"id":"ask-002","patch_path":null}]}"#;
        assert_eq!(
            extract_patch_paths_from_grok_envelope(env_fleet),
            vec![PathBuf::from("/tmp/p1.patch")]
        );
        let env_swarm = r#"{"ok":true,"workers":[{"patch_path":"/tmp/p2.patch"}]}"#;
        assert_eq!(
            extract_patch_paths_from_grok_envelope(env_swarm),
            vec![PathBuf::from("/tmp/p2.patch")]
        );
        assert!(extract_patch_paths_from_grok_envelope("not json").is_empty());

        // 3. apply_harvested_patch_to_worktree applies modified + new file diff cleanly,
        //    and recovers if tracked files were dirtied by a prior failed attempt.
        let td = temp_test_dir("grok_patch_apply");
        let repo = td.join("repo");
        fs::create_dir_all(&repo).unwrap();
        let git = |a: &[&str]| {
            let st = Command::new("git")
                .args(a)
                .current_dir(&repo)
                .status()
                .expect("git");
            assert!(st.success(), "git {:?} failed", a);
        };
        git(&["init", "-q"]);
        git(&["config", "user.email", "test@whitemagic.local"]);
        git(&["config", "user.name", "Test"]);
        fs::write(repo.join("calc.py"), "def add(a, b):\n    return a - b\n").unwrap();
        git(&["add", "calc.py"]);
        git(&["commit", "-q", "-m", "init"]);

        // Create a real patch fixing calc.py and adding helper.py
        fs::write(repo.join("calc.py"), "def add(a, b):\n    return a + b\n").unwrap();
        fs::write(repo.join("helper.py"), "VALUE = 42\n").unwrap();
        git(&["add", "-N", "helper.py"]);
        let diff_out = Command::new("git")
            .args(["diff", "HEAD"])
            .current_dir(&repo)
            .output()
            .unwrap();
        let patch_file = td.join("harvested.patch");
        fs::write(&patch_file, &diff_out.stdout).unwrap();

        // Reset repo back to clean HEAD (including clearing intent-to-add index entry)
        git(&["reset", "--hard", "-q", "HEAD"]);
        let _ = fs::remove_file(repo.join("helper.py"));

        // Clean apply
        let (lines, msg) = apply_harvested_patch_to_worktree(&repo, &patch_file).unwrap();
        assert!(lines > 0);
        assert!(msg.contains("applied"));
        assert!(fs::read_to_string(repo.join("calc.py")).unwrap().contains("return a + b"));
        assert_eq!(fs::read_to_string(repo.join("helper.py")).unwrap(), "VALUE = 42\n");

        // Dirty tracked file conflict -> clean-head fallback still applies cleanly
        let _ = fs::remove_file(repo.join("helper.py"));
        fs::write(repo.join("calc.py"), "def add(a, b):\n    return a * 999\n").unwrap();
        let (lines2, msg2) = apply_harvested_patch_to_worktree(&repo, &patch_file).unwrap();
        assert!(lines2 > 0);
        assert!(msg2.contains("applied"));
        assert!(fs::read_to_string(repo.join("calc.py")).unwrap().contains("return a + b"));

        // Empty patch -> Ok((0, "empty patch"))
        let empty_p = td.join("empty.patch");
        fs::write(&empty_p, "   \n").unwrap();
        let (lines3, msg3) = apply_harvested_patch_to_worktree(&repo, &empty_p).unwrap();
        assert_eq!(lines3, 0);
        assert_eq!(msg3, "empty patch");

        let _ = fs::remove_dir_all(&td);
    }

    #[test]
    fn test_braid_db_and_edict_resolution() {
        let td = temp_test_dir("braid_res");
        let p_sangha = td.join("sangha.db");
        let p_ide = td.join("ide.db");

        {
            let _g = BraidEnvGuard::isolate(Some(&p_sangha), Some(&p_ide), Some("env-ed"));
            assert_eq!(resolve_braid_db_path(), p_sangha);
            assert_eq!(resolve_braid_edict_id(Some("flag-ed"), Some("miss-ed"), "run-1"), "flag-ed");
            assert_eq!(resolve_braid_edict_id(Some("  "), Some("miss-ed"), "run-1"), "env-ed");
        }
        {
            let _g = BraidEnvGuard::isolate(None, Some(&p_ide), None);
            assert_eq!(resolve_braid_db_path(), p_ide);
            assert_eq!(resolve_braid_edict_id(None, Some("miss-ed"), "run-1"), "miss-ed");
            assert_eq!(resolve_braid_edict_id(None, None, "run-1"), "run-1");
        }
        {
            let _g = BraidEnvGuard::isolate(None, None, None);
            assert_eq!(
                resolve_braid_db_path(),
                home_dir().join(".local/state/sangha/ide_chat.db")
            );
        }

        let _ = fs::remove_dir_all(&td);
    }

    #[test]
    fn test_emit_braid_completion_invariants() {
        let td = temp_test_dir("braid_emit");
        let missing_db = td.join("missing_ide_chat.db");

        // 1. Missing DB is fail-quiet and does not create the file
        {
            let _g = BraidEnvGuard::isolate(Some(&missing_db), None, None);
            emit_braid_completion("ed-missing", "run", "tier1-local", 0, "abc123", "ok");
            assert!(!missing_db.exists());
        }

        // 2. DB missing required tables is fail-quiet
        let no_tbl_db = td.join("no_tables.db");
        let st = Command::new("python3")
            .args([
                "-c",
                "import sqlite3, sys; c = sqlite3.connect(sys.argv[1]); c.execute('CREATE TABLE other(x INT)'); c.commit(); c.close()",
                &no_tbl_db.to_string_lossy(),
            ])
            .status()
            .expect("python3");
        assert!(st.success());
        {
            let _g = BraidEnvGuard::isolate(Some(&no_tbl_db), None, None);
            emit_braid_completion("ed-notbl", "run", "tier1-local", 0, "abc123", "ok");
        }

        // 3. Valid DB with subscription_events & fleet_discoveries
        let db = td.join("ide_chat.db");
        let init_py = r#"
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
c.execute("""CREATE TABLE subscription_events(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger_expr TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    consumed INTEGER NOT NULL DEFAULT 0
)""")
c.execute("""CREATE TABLE fleet_discoveries(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL UNIQUE,
    fact TEXT NOT NULL,
    domain TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    verified_by TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'tentative',
    ttl_h REAL DEFAULT 24.0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    expires_at TEXT DEFAULT ''
)""")
c.commit()
c.close()
"#;
        let st2 = Command::new("python3")
            .args(["-c", init_py, &db.to_string_lossy()])
            .status()
            .expect("python3 init");
        assert!(st2.success());

        {
            let _g = BraidEnvGuard::isolate(Some(&db), None, None);
            // Nonzero verify_rc writes nothing
            emit_braid_completion("ed-fail", "immortal", "tier2-grok", 1, "badsha", "failed");
            // Empty edict_id writes nothing
            emit_braid_completion("   ", "immortal", "tier2-grok", 0, "badsha", "empty");
            // Zero verify_rc writes subscription_events + fleet_discoveries
            emit_braid_completion("ed-v3a-1", "immortal", "tier2-grok", 0, "deadbeef01", "immortal verify passed");
            // Second completion for same edict_id updates fleet_discoveries in place
            emit_braid_completion("ed-v3a-1", "duel", "tier2-hydrogen", 0, "cafebabe02", "duel verify passed");
        }

        let check_py = r#"
import json, sqlite3, sys
from datetime import datetime
c = sqlite3.connect(sys.argv[1])
ev = c.execute("SELECT trigger_expr, detail, created_at, consumed FROM subscription_events ORDER BY id").fetchall()
fd = c.execute("SELECT key, fact, domain, evidence, verified_by, status, updated_at, expires_at FROM fleet_discoveries").fetchall()
c.close()
assert len(ev) == 2, f"expected 2 events, got {ev}"
assert ev[0][0] == "edict:done:ed-v3a-1" and ev[0][3] == 0
assert "verify_rc=0 diff_sha=deadbeef01" in ev[0][1]
assert len(fd) == 1, f"expected 1 upserted discovery row, got {fd}"
row = fd[0]
assert row[0] == "edict:ed-v3a-1"
assert row[2] == "fleet"
assert "verify_rc=0 diff_sha=cafebabe02" in row[3]
assert row[4] == "wm-fleet:duel:tier2-hydrogen"
assert row[5] == "verified"
upd = datetime.fromisoformat(row[6].replace("Z", "+00:00"))
exp = datetime.fromisoformat(row[7].replace("Z", "+00:00"))
delta_h = (exp - upd).total_seconds() / 3600.0
assert 47.9 <= delta_h <= 48.1, f"unexpected TTL hours: {delta_h}"
print(json.dumps({"events": len(ev), "discoveries": len(fd)}))
"#;
        let out = Command::new("python3")
            .args(["-c", check_py, &db.to_string_lossy()])
            .output()
            .expect("python3 check");
        assert!(
            out.status.success(),
            "braid DB check failed: {}",
            String::from_utf8_lossy(&out.stderr)
        );

        let _ = fs::remove_dir_all(&td);
    }
}
