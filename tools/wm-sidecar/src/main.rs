//! wm-sidecar — Native Rust Loopback Telemetry, Live Cockpit, CPR Bus & CUA Stream Sidecar (v4.8.0).
//!
//! Drop-in native replacement for `plugin/sidecars/wm-sidecar/server.py` + `cockpit.py`:
//!   - ~3-5 MB RSS (vs 51.5 MB Python)
//!   - <10 ms /api/status (vs 641 ms Python)
//!   - 100% HTTP/WebMCP/CUA/CPR API parity + zero external runtime dependencies.

use base64::Engine as _;
use hmac::{Hmac, Mac};
use serde_json::{Map, Value, json};
use sha2::Sha256;
use std::collections::{HashMap, HashSet, VecDeque};
use std::env;
use std::fs::{self, File, OpenOptions};
use std::io::{BufRead, BufReader, Read, Seek, SeekFrom, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

type HmacSha256 = Hmac<Sha256>;

const VERSION: &str = "4.9.0";
const MAX_RECEIPT_BYTES: usize = 16_384;
const MAX_CUA_FRAME_BYTES: usize = 2 * 1024 * 1024;
const DEFAULT_VITALS_TTL_SECS: u64 = 86_400;
const VITALS_GC_INTERVAL_SECS: u64 = 300;
const VITALS_GC_MAX_ENTRIES: usize = 512;
const VITALS_GC_MAX_DELETES: usize = 128;
const DASHBOARD_HTML: &str = include_str!("dashboard.html");

static SHUTDOWN: AtomicBool = AtomicBool::new(false);
static LAST_VITALS_GC_EPOCH: AtomicU64 = AtomicU64::new(0);

fn home_dir() -> PathBuf {
    env::var("HOME")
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

fn telemetry_path() -> PathBuf {
    env::var("WM_TELEMETRY_LOG")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| home_dir().join(".local/share/whitemagic/agy_telemetry.jsonl"))
}

fn squeeze_stats_path() -> PathBuf {
    env::var("WM_SQUEEZE_STATS_LOG")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| home_dir().join(".local/share/whitemagic/wm_squeeze_stats.jsonl"))
}

fn wm_fast_stats_path() -> PathBuf {
    env::var("WM_FAST_STATS_LOG")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| home_dir().join(".local/share/whitemagic/wm_fast_stats.jsonl"))
}

fn grimoire_profile_path() -> PathBuf {
    env::var("WM_GRIMOIRE_PROFILE")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| home_dir().join(".local/share/whitemagic/grimoire_profile.json"))
}

fn fleet_ledger_path() -> PathBuf {
    env::var("WM_FLEET_LEDGER")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| home_dir().join(".local/share/whitemagic/fleet_ledger.jsonl"))
}

fn fleet_beacons_path() -> PathBuf {
    env::var("WM_FLEET_BEACONS")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| home_dir().join(".local/share/whitemagic/fleet_beacons.jsonl"))
}

fn vitals_cache_path() -> PathBuf {
    handoff_cache_dir().join("vitals.json")
}

fn sanitize_conv_id(conv_id: &str) -> String {
    conv_id
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || *c == '_' || *c == '-')
        .take(20)
        .collect()
}

fn load_fleet_summary() -> Value {
    let lp = fleet_ledger_path();
    let sp = handoff_cache_dir().join("fleet_state.json");
    let max_usd: f64 = env::var("WM_FLEET_MAX_USD")
        .ok()
        .and_then(|s| s.parse().ok())
        .unwrap_or(5.0);
    let max_tok: u64 = env::var("WM_FLEET_MAX_UNCACHED_TOK")
        .ok()
        .and_then(|s| s.parse().ok())
        .unwrap_or(250_000);
    let now_s = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let cutoff = now_s.saturating_sub(86_400);

    let mut runs = 0u64;
    let mut lanes = 0u64;
    let mut zero_lanes = 0u64;
    let mut usd_24h = 0.0f64;
    let mut tok_24h = 0u64;
    let mut last_run_id: Value = Value::Null;
    let mut last_status: Value = Value::Null;

    let ledger_exists = lp.is_file();
    if ledger_exists {
        for r in read_jsonl_tail(&lp, 200) {
            runs += 1;
            let ts = r.get("ts_epoch").and_then(|x| x.as_u64()).unwrap_or(0);
            let usd = r.get("actual_usd").or_else(|| r.get("est_usd")).and_then(|x| x.as_f64()).unwrap_or(0.0);
            let tok = r.get("actual_uncached_tok").or_else(|| r.get("est_uncached_tok")).and_then(|x| x.as_u64()).unwrap_or(0);
            lanes += r.get("lanes_total").and_then(|x| x.as_u64()).unwrap_or(0);
            zero_lanes += r.get("zero_cost_lanes").and_then(|x| x.as_u64()).unwrap_or(0);
            if ts >= cutoff {
                usd_24h += usd;
                tok_24h += tok;
            }
            if let Some(id) = r.get("run_id").and_then(|x| x.as_str()) {
                last_run_id = json!(id);
            }
            if let Some(st) = r.get("status").and_then(|x| x.as_str()) {
                last_status = json!(st);
            }
        }
    }
    let live_state: Value = fs::read_to_string(&sp)
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or(Value::Null);
    let present = ledger_exists || !live_state.is_null();
    let offload_pct = if lanes > 0 {
        ((zero_lanes as f64 / lanes as f64) * 1000.0).round() / 10.0
    } else {
        100.0
    };
    let budget_status = if usd_24h >= max_usd || tok_24h >= max_tok {
        "blocked"
    } else if usd_24h >= max_usd * 0.8 || tok_24h >= (max_tok * 8) / 10 {
        "warn"
    } else {
        "ok"
    };
    json!({
        "present": present,
        "budget_status": budget_status,
        "usd_24h": (usd_24h * 10_000.0).round() / 10_000.0,
        "usd_cap": max_usd,
        "uncached_tok_24h": tok_24h,
        "uncached_tok_cap": max_tok,
        "runs": runs,
        "lanes": lanes,
        "zero_cost_lanes": zero_lanes,
        "local_offload_pct": offload_pct,
        "last_run_id": last_run_id,
        "last_status": last_status,
    })
}

fn load_army_summary() -> Value {
    let dir = handoff_cache_dir();
    let state: Value = fs::read_to_string(dir.join("army_state.json"))
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or(Value::Null);
    let control: Value = fs::read_to_string(dir.join("army_control.json"))
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or(Value::Null);
    let queue_doc: Value = fs::read_to_string(dir.join("army_queue.json"))
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or(Value::Null);
    let present = !state.is_null() || !control.is_null() || !queue_doc.is_null();
    let edicts = queue_doc
        .get("edicts")
        .and_then(|v| v.as_array())
        .cloned()
        .unwrap_or_default();
    let mut queued = 0usize;
    let mut stashed = 0usize;
    let mut done = 0usize;
    let mut failed = 0usize;
    for e in &edicts {
        match e.get("status").and_then(|v| v.as_str()).unwrap_or("") {
            "queued" => queued += 1,
            "stashed" => stashed += 1,
            "done" => done += 1,
            "failed" => failed += 1,
            _ => {}
        }
    }
    json!({
        "present": present,
        "status": state.get("status").and_then(|v| v.as_str()).unwrap_or("stopped"),
        "directive": control.get("directive").and_then(|v| v.as_str()).unwrap_or("RUN"),
        "control_seq": control.get("seq").and_then(|v| v.as_u64()).unwrap_or(0),
        "rss_kb": state.get("rss_kb").and_then(|v| v.as_u64()).unwrap_or(0),
        "pivots_completed": state.get("pivots_completed").and_then(|v| v.as_u64()).unwrap_or(0),
        "active_mission": state.get("active_mission").cloned().unwrap_or(Value::Null),
        "last_receipt": state.get("last_receipt").cloned().unwrap_or(Value::Null),
        "queue": {
            "total": edicts.len(),
            "queued": queued,
            "stashed": stashed,
            "done": done,
            "failed": failed,
        },
        "updated_at": state.get("ts").cloned().unwrap_or(Value::Null),
    })
}

fn sim_ledger_path() -> PathBuf {
    env::var("WM_SIM_LEDGER")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| home_dir().join(".local/share/whitemagic/sim_ledger.jsonl"))
}

fn pending_crystals_path() -> PathBuf {
    env::var("WM_PENDING_CRYSTALS_LOG")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| home_dir().join(".local/share/whitemagic/pending_crystals.jsonl"))
}

fn bridge_ledger_path() -> PathBuf {
    handoff_cache_dir().join("cpr_bridge.jsonl")
}

fn discovery_path() -> PathBuf {
    handoff_cache_dir().join("sidecar.json")
}

fn redact_home(s: &str) -> String {
    let h = home_dir().to_string_lossy().into_owned();
    if !h.is_empty() && s.contains(&h) {
        s.replace(&h, "~")
    } else {
        s.to_string()
    }
}

fn utc_iso_now() -> String {
    let dur = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default();
    let secs = dur.as_secs() as i64;
    let micros = dur.subsec_micros();
    let days = secs.div_euclid(86_400);
    let rem = secs.rem_euclid(86_400);
    let hh = rem / 3600;
    let mm = (rem % 3600) / 60;
    let ss = rem % 60;
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let mut y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = mp + if mp < 10 { 3 } else { -9 };
    if m <= 2 {
        y += 1;
    }
    format!("{y:04}-{m:02}-{d:02}T{hh:02}:{mm:02}:{ss:02}.{micros:06}+00:00")
}

fn now_epoch_f64() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs_f64()
}

fn parse_iso_epoch(s: &str) -> Option<f64> {
    let b = s.as_bytes();
    if b.len() < 19 {
        return None;
    }
    let y: i64 = s.get(0..4)?.parse().ok()?;
    let mo: i64 = s.get(5..7)?.parse().ok()?;
    let d: i64 = s.get(8..10)?.parse().ok()?;
    let hh: i64 = s.get(11..13)?.parse().ok()?;
    let mm: i64 = s.get(14..16)?.parse().ok()?;
    let ss: i64 = s.get(17..19)?.parse().ok()?;
    let y_adj = if mo <= 2 { y - 1 } else { y };
    let era = if y_adj >= 0 { y_adj } else { y_adj - 399 } / 400;
    let yoe = y_adj - era * 400;
    let doy = (153 * (mo + if mo > 2 { -3 } else { 9 }) + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    let days = era * 146_097 + doe - 719_468;
    let mut tz_off: i64 = 0;
    if let Some(pos) = s[19..].find(['+', '-']) {
        let tz = &s[19 + pos..];
        let sign = if tz.starts_with('-') { -1 } else { 1 };
        if tz.len() >= 6 {
            let th: i64 = tz[1..3].parse().unwrap_or(0);
            let tm: i64 = tz[4..6].parse().unwrap_or(0);
            tz_off = sign * (th * 3600 + tm * 60);
        }
    }
    Some((days * 86_400 + hh * 3600 + mm * 60 + ss - tz_off) as f64)
}

fn read_jsonl_tail_bounded(path: &Path, max_bytes: u64, limit: usize) -> Vec<Value> {
    let Ok(mut f) = File::open(path) else {
        return Vec::new();
    };
    let sz = f.metadata().map(|m| m.len()).unwrap_or(0);
    if sz > max_bytes {
        let _ = f.seek(SeekFrom::Start(sz - max_bytes));
    }
    let mut buf = String::new();
    if f.read_to_string(&mut buf).is_err() {
        return Vec::new();
    }
    let mut rows = Vec::new();
    for line in buf.lines() {
        let t = line.trim();
        if !t.starts_with('{') {
            continue;
        }
        if let Ok(v) = serde_json::from_str::<Value>(t) {
            if v.is_object() {
                rows.push(v);
            }
        }
    }
    if rows.len() > limit {
        rows.drain(0..(rows.len() - limit));
    }
    rows
}

fn read_jsonl_tail(path: &Path, limit: usize) -> Vec<Value> {
    read_jsonl_tail_bounded(path, 131_072, limit)
}

fn parse_gas_beacons(rows: Vec<Value>) -> Vec<Value> {
    let mut out = Vec::new();
    for r in rows {
        let schema = r.get("schema").and_then(|x| x.as_str()).unwrap_or("");
        if !schema.is_empty() && !schema.starts_with("gas-beacon") {
            continue;
        }
        let lane = r
            .get("lane")
            .or_else(|| r.get("lane_id"))
            .or_else(|| r.get("name"))
            .and_then(|x| x.as_str())
            .unwrap_or("unknown")
            .to_string();
        let tier = r
            .get("tier")
            .and_then(|x| x.as_str())
            .unwrap_or("")
            .to_string();
        let model = r
            .get("model")
            .and_then(|x| x.as_str())
            .unwrap_or("")
            .to_string();
        let state = r
            .get("state")
            .or_else(|| r.get("status"))
            .and_then(|x| x.as_str())
            .unwrap_or("UNKNOWN")
            .trim()
            .to_uppercase();
        let uncached_tok = r
            .get("uncached_tok")
            .or_else(|| r.get("uncached_tokens"))
            .or_else(|| r.get("actual_uncached_tok"))
            .and_then(|x| x.as_u64())
            .unwrap_or(0);
        let wall_sec = r
            .get("wall_sec")
            .or_else(|| r.get("elapsed_sec"))
            .or_else(|| r.get("duration_sec"))
            .and_then(|x| x.as_f64())
            .map(|v| (v * 10.0).round() / 10.0)
            .unwrap_or(0.0);
        let merit_score = r
            .get("merit_score")
            .or_else(|| r.get("merit"))
            .and_then(|x| x.as_f64())
            .map(|v| json!((v * 1000.0).round() / 1000.0))
            .unwrap_or(Value::Null);
        let ctx_tok = r
            .get("ctx_tok")
            .or_else(|| r.get("last_ctx"))
            .and_then(|x| x.as_u64())
            .map(|v| json!(v))
            .unwrap_or(Value::Null);
        let cache_hit_pct = r
            .get("cache_hit_pct")
            .or_else(|| r.get("hit_pct"))
            .or_else(|| r.get("last_hit_pct"))
            .and_then(|x| x.as_f64())
            .map(|v| json!((v * 10.0).round() / 10.0))
            .unwrap_or(Value::Null);
        let source = r
            .get("source")
            .and_then(|x| x.as_str())
            .map(|s| json!(s))
            .unwrap_or(Value::Null);
        let ts = r
            .get("ts")
            .and_then(|x| x.as_str())
            .unwrap_or("")
            .chars()
            .take(24)
            .collect::<String>();
        let ts_epoch = r.get("ts_epoch").cloned().unwrap_or(Value::Null);
        out.push(json!({
            "schema": if schema.is_empty() { "gas-beacon/1.0" } else { schema },
            "ts": ts,
            "ts_epoch": ts_epoch,
            "lane": lane,
            "tier": tier,
            "model": model,
            "state": state,
            "uncached_tok": uncached_tok,
            "wall_sec": wall_sec,
            "merit_score": merit_score,
            "ctx_tok": ctx_tok,
            "cache_hit_pct": cache_hit_pct,
            "source": source,
        }));
    }
    out.reverse();
    out
}

fn load_gas_beacons(limit: usize) -> Vec<Value> {
    parse_gas_beacons(read_jsonl_tail(&fleet_beacons_path(), limit))
}

fn load_grimoire_summary() -> Value {
    let p = grimoire_profile_path();
    let Ok(raw) = fs::read_to_string(&p) else {
        return json!({"present": false});
    };
    let Ok(d) = serde_json::from_str::<Value>(&raw) else {
        return json!({"present": false});
    };
    let mut hosts = Map::new();
    if let Some(hc) = d.get("host_configs").and_then(|x| x.as_object()) {
        for (h, cfg) in hc {
            if let Some(m) = cfg.get("model_family").and_then(|x| x.as_str()) {
                hosts.insert(h.clone(), json!(m));
            }
        }
    }
    json!({
        "present": true,
        "schema": d.get("schema").and_then(|x| x.as_str()).unwrap_or(""),
        "hardware_tier": d.get("hardware_tier").and_then(|x| x.as_str()).unwrap_or("unknown"),
        "model_family": d.pointer("/model_tuning/resolved_family").and_then(|x| x.as_str()).unwrap_or("unknown"),
        "confinement_profile": d.pointer("/confinement/recommended_profile").and_then(|x| x.as_str()).unwrap_or("unknown"),
        "mandala_guard_mode": d.pointer("/confinement/mandala_guard_mode").and_then(|x| x.as_str()).unwrap_or("advisory"),
        "clamp_read_lines": d.pointer("/model_tuning/clamp_read_lines").cloned().unwrap_or(Value::Null),
        "host_models": hosts,
    })
}

fn list_crystals(limit: usize) -> Vec<Value> {
    let d = handoff_cache_dir();
    let Ok(rd) = fs::read_dir(&d) else {
        return Vec::new();
    };
    let mut files: Vec<(SystemTime, PathBuf)> = rd
        .flatten()
        .filter_map(|e| {
            let p = e.path();
            let nm = p.file_name().and_then(|s| s.to_str())?;
            if nm.starts_with("latest_") && nm.ends_with(".md") && p.is_file() {
                let mt = e.metadata().and_then(|m| m.modified()).unwrap_or(UNIX_EPOCH);
                Some((mt, p))
            } else {
                None
            }
        })
        .collect();
    files.sort_by(|a, b| b.0.cmp(&a.0));
    files.truncate(limit);

    let mut out = Vec::new();
    for (mt, p) in files {
        let nm = p.file_name().and_then(|s| s.to_str()).unwrap_or("");
        let cid = nm.trim_start_matches("latest_").trim_end_matches(".md");
        let sz = p.metadata().map(|m| m.len()).unwrap_or(0);
        let rp = d.join(format!("latest_{cid}.receipt.json"));
        let rdata: Value = fs::read_to_string(&rp)
            .ok()
            .and_then(|s| serde_json::from_str(&s).ok())
            .unwrap_or(Value::Null);
        let mtime_secs = mt.duration_since(UNIX_EPOCH).unwrap_or_default().as_secs();
        out.push(json!({
            "conv_id": cid,
            "path": redact_home(&p.to_string_lossy()),
            "bytes": sz,
            "est_tokens": sz / 4,
            "mtime_epoch": mtime_secs,
            "schema": rdata.get("schema").and_then(|x| x.as_str()).unwrap_or(""),
            "sha256": rdata.get("crystal_sha256").and_then(|x| x.as_str()).map(|s| &s[..s.len().min(16)]).unwrap_or(""),
            "sig_alg": rdata.pointer("/signature/alg").and_then(|x| x.as_str()).unwrap_or("unsigned"),
        }));
    }
    out
}

fn spool_status() -> Value {
    let p = pending_crystals_path();
    if !p.is_file() {
        return json!({"path": redact_home(&p.to_string_lossy()), "pending": 0, "latest_ts": null});
    }
    let Ok(txt) = fs::read_to_string(&p) else {
        return json!({"path": redact_home(&p.to_string_lossy()), "pending": 0, "latest_ts": null});
    };
    let mut pending = 0usize;
    let mut latest_ts: Option<String> = None;
    for line in txt.lines() {
        let t = line.trim();
        if t.is_empty() {
            continue;
        }
        if let Ok(v) = serde_json::from_str::<Value>(t) {
            pending += 1;
            if let Some(ts) = v.get("ts").and_then(|x| x.as_str()) {
                latest_ts = Some(ts.to_string());
            }
        }
    }
    json!({"path": redact_home(&p.to_string_lossy()), "pending": pending, "latest_ts": latest_ts})
}

fn probe_tricameral_status() -> Value {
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
    let mut schema: Value = Value::Null;
    let mut canonical: Vec<String> = Vec::new();
    let home = home_dir();
    let cands = [
        home.join(".gemini/config/plugins/whitemagic-agy-kit/models/manifest.json"),
        env::current_exe()
            .ok()
            .and_then(|p| p.parent().and_then(|x| x.parent()).and_then(|x| x.parent()).map(|r| r.join("models/manifest.json")))
            .unwrap_or_default(),
    ];
    for c in &cands {
        if c.is_file() {
            if let Ok(raw) = fs::read_to_string(c) {
                if let Ok(v) = serde_json::from_str::<Value>(&raw) {
                    schema = v.get("schema").cloned().unwrap_or(Value::Null);
                    if let Some(arr) = v
                        .pointer("/profiles/tricameral-cua")
                        .or_else(|| v.pointer("/profiles/tricameral"))
                        .and_then(|x| x.as_array())
                    {
                        canonical = arr
                            .iter()
                            .filter_map(|x| x.as_str().map(str::to_string))
                            .take(6)
                            .collect();
                    }
                }
            }
            break;
        }
    }
    json!({
        "huginn_sock": sock_dir.join("wm_huginn.sock").exists(),
        "muninn_sock": sock_dir.join("wm_muninn.sock").exists(),
        "cua_huginn_sock": cua_sock.exists(),
        "manifest_schema": schema,
        "canonical_spores": canonical,
    })
}

fn probe_tab_bridge_status() -> Value {
    let url = env::var("WM_TAB_BRIDGE_URL")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .unwrap_or_else(|| "http://127.0.0.1:9455".to_string());
    if env::var("WM_SIDECAR_SKIP_BRIDGE_PROBE").ok().as_deref() == Some("1") {
        return json!({"online": false, "url": url, "skipped": true});
    }
    let host_port = url
        .trim_start_matches("http://")
        .trim_start_matches("https://")
        .split('/')
        .next()
        .unwrap_or("127.0.0.1:9455");
    if let Ok(addr) = host_port.parse::<SocketAddr>() {
        let to = Duration::from_millis(120);
        if let Ok(mut s) = TcpStream::connect_timeout(&addr, to) {
            let _ = s.set_read_timeout(Some(to));
            let _ = s.set_write_timeout(Some(to));
            let _ = s.write_all(b"GET /health HTTP/1.0\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n");
            let mut raw = Vec::new();
            let _ = s.take(8192).read_to_end(&mut raw);
            let txt = String::from_utf8_lossy(&raw);
            if let Some((head, body)) = txt.split_once("\r\n\r\n").or_else(|| txt.split_once("\n\n")) {
                if head.lines().next().unwrap_or("").contains(" 200 ") {
                    if let Ok(v) = serde_json::from_str::<Value>(body.trim()) {
                        return json!({
                            "online": true,
                            "url": url,
                            "ready_to_close": v.get("readyToCloseCount").or_else(|| v.get("ready_to_close")).and_then(|x| x.as_u64()).unwrap_or(0),
                            "huginn_ready": v.get("huginnReady").or_else(|| v.get("huginn_ready")).and_then(|x| x.as_bool()).unwrap_or(false),
                        });
                    }
                }
            }
        }
    }
    json!({"online": false, "url": url})
}

fn load_sim_summary(limit: usize) -> Value {
    let p = sim_ledger_path();
    let Ok(txt) = fs::read_to_string(&p) else {
        return json!({"present": false, "experiments": 0, "failures": 0, "unsynced": 0, "recent": []});
    };
    let mut exps = 0u64;
    let mut fails = 0u64;
    let mut unsynced = 0u64;
    let mut recent = Vec::new();
    for line in txt.lines() {
        let t = line.trim();
        if t.is_empty() {
            continue;
        }
        let Ok(o) = serde_json::from_str::<Value>(t) else {
            continue;
        };
        match o.get("event").and_then(|x| x.as_str()).unwrap_or("") {
            "experiment" => {
                exps += 1;
                if o.get("synced_wm3").and_then(|x| x.as_bool()) != Some(true) {
                    unsynced += 1;
                }
                recent.push(json!({
                    "kind": "exp",
                    "id": o.get("id").and_then(|x| x.as_str()).unwrap_or("").chars().take(16).collect::<String>(),
                    "group": o.get("problem_group").and_then(|x| x.as_str()).unwrap_or("general").chars().take(36).collect::<String>(),
                    "status": o.get("status").and_then(|x| x.as_str()).unwrap_or(""),
                    "target": redact_home(o.get("target").and_then(|x| x.as_str()).unwrap_or("")).chars().take(64).collect::<String>(),
                    "ts": o.get("ts").and_then(|x| x.as_str()).unwrap_or("").chars().take(10).collect::<String>(),
                }));
            }
            "tool_failure" => {
                fails += 1;
                let raw_t = o.get("error").or_else(|| o.get("cmd_preview")).and_then(|x| x.as_str()).unwrap_or("");
                recent.push(json!({
                    "kind": "fail",
                    "id": o.get("tool").and_then(|x| x.as_str()).unwrap_or("tool").chars().take(24).collect::<String>(),
                    "group": o.get("failure_type").and_then(|x| x.as_str()).unwrap_or("failure").chars().take(24).collect::<String>(),
                    "status": "fail",
                    "target": redact_home(raw_t).chars().take(64).collect::<String>(),
                    "ts": o.get("ts").and_then(|x| x.as_str()).unwrap_or("").chars().take(10).collect::<String>(),
                }));
            }
            _ => {}
        }
    }
    let start = recent.len().saturating_sub(limit);
    let mut tail = recent[start..].to_vec();
    tail.reverse();
    json!({"present": true, "experiments": exps, "failures": fails, "unsynced": unsynced, "recent": tail})
}

#[derive(Clone)]
struct TxMetrics {
    conv_id: String,
    surface: String,
    model: String,
    turns: u64,
    last_ctx: u64,
    last_hit_pct: f64,
    avg_hit_pct: f64,
    last_uncached_delta: u64,
    tot_uncached: u64,
    tot_cached: u64,
    tot_output: u64,
    flips: u64,
    compactions: u64,
    last_turn_epoch: f64,
}

type TxCache = HashMap<PathBuf, (u128, u64, TxMetrics)>;

fn parse_transcript_fast(path: &Path, surface: &str, cache: &Mutex<TxCache>) -> TxMetrics {
    let meta = fs::metadata(path).ok();
    let sz = meta.as_ref().map(|m| m.len()).unwrap_or(0);
    let mt_ns = meta
        .as_ref()
        .and_then(|m| m.modified().ok())
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    if let Ok(c) = cache.lock() {
        if let Some((cm, cs, val)) = c.get(path) {
            if *cm == mt_ns && *cs == sz {
                return val.clone();
            }
        }
    }

    let conv_id = path
        .parent()
        .and_then(|p| p.parent())
        .and_then(|p| p.parent())
        .and_then(|p| p.file_name())
        .and_then(|s| s.to_str())
        .unwrap_or("unknown")
        .to_string();

    let mut m = TxMetrics {
        conv_id,
        surface: surface.to_string(),
        model: String::new(),
        turns: 0,
        last_ctx: 0,
        last_hit_pct: 0.0,
        avg_hit_pct: 0.0,
        last_uncached_delta: 0,
        tot_uncached: 0,
        tot_cached: 0,
        tot_output: 0,
        flips: 0,
        compactions: 0,
        last_turn_epoch: meta
            .and_then(|md| md.modified().ok())
            .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
            .map(|d| d.as_secs_f64())
            .unwrap_or_else(now_epoch_f64),
    };

    // Fast bounded read (last 256 KB covers active session tail in <2ms!)
    if let Ok(mut f) = File::open(path) {
        if sz > 262_144 {
            let _ = f.seek(SeekFrom::Start(sz - 262_144));
        }
        let mut raw = String::new();
        let _ = f.read_to_string(&mut raw);
        let mut prev_model = String::new();
        for line in raw.lines() {
            if !line.starts_with('{') {
                continue;
            }
            if line.contains("\"CHECKPOINT\"") {
                if let Ok(v) = serde_json::from_str::<Value>(line) {
                    if v.get("type").and_then(|x| x.as_str()) == Some("CHECKPOINT") {
                        m.compactions += 1;
                    }
                }
                continue;
            }
            if !line.contains("\"PLANNER_RESPONSE\"") {
                continue;
            }
            let Ok(v) = serde_json::from_str::<Value>(line) else {
                continue;
            };
            if v.get("type").and_then(|x| x.as_str()) != Some("PLANNER_RESPONSE") {
                continue;
            }
            let unc = v.get("input_tokens").and_then(|x| x.as_u64()).unwrap_or(0);
            let cac = v.get("cache_read_tokens").and_then(|x| x.as_u64()).unwrap_or(0);
            let out_t = v.get("output_tokens").and_then(|x| x.as_u64()).unwrap_or(0);
            if unc + cac == 0 {
                continue;
            }
            m.turns += 1;
            m.tot_uncached += unc;
            m.tot_cached += cac;
            m.tot_output += out_t;
            m.last_ctx = unc + cac;
            m.last_uncached_delta = unc;
            m.last_hit_pct = ((100.0 * cac as f64 / m.last_ctx.max(1) as f64) * 10.0).round() / 10.0;
            if let Some(md) = v.get("model").and_then(|x| x.as_str()).filter(|s| !s.is_empty()) {
                if !prev_model.is_empty() && prev_model != md {
                    m.flips += 1;
                }
                prev_model = md.to_string();
                m.model = md.to_string();
            }
            if let Some(ts) = v.get("created_at").or_else(|| v.get("timestamp")).and_then(|x| x.as_str()) {
                if let Some(ep) = parse_iso_epoch(ts) {
                    m.last_turn_epoch = ep;
                }
            }
        }
        let tot = m.tot_uncached + m.tot_cached;
        if tot > 0 {
            m.avg_hit_pct = ((100.0 * m.tot_cached as f64 / tot as f64) * 10.0).round() / 10.0;
        }
    }

    if let Ok(mut c) = cache.lock() {
        if c.len() > 64 {
            c.clear();
        }
        c.insert(path.to_path_buf(), (mt_ns, sz, m.clone()));
    }
    m
}

fn ttl_classification(idle_sec: i64) -> (&'static str, f64) {
    if idle_sec <= 15 {
        ("warm", 97.8)
    } else if idle_sec <= 30 {
        ("warm", 96.1)
    } else if idle_sec <= 60 {
        ("cooling", 90.2)
    } else if idle_sec <= 180 {
        ("cold", 84.7)
    } else {
        ("cold", 51.8)
    }
}

fn vitals_ttl_state(idle_sec: i64) -> &'static str {
    let rem = 300i64.saturating_sub(idle_sec.max(0)).max(0);
    if rem >= 240 {
        "warm"
    } else if rem >= 60 {
        "cooling"
    } else if rem > 0 {
        "expiring"
    } else {
        "cold"
    }
}

fn detect_surface_from_path(path: &Path, fallback: &str) -> &'static str {
    let s = path.to_string_lossy();
    if s.contains("antigravity-cli") {
        "cli"
    } else if s.contains("antigravity-ide") || s.contains("antigravity/brain") {
        "ide"
    } else {
        match fallback {
            "cli" => "cli",
            "ide" => "ide",
            _ => "app",
        }
    }
}

fn classify_regime(
    is_neon: bool,
    ctx_tok: u64,
    uncached_budget_pct: f64,
    model_flips: u64,
    neon_share_24h_pct: f64,
) -> (&'static str, &'static str) {
    if ctx_tok >= 200_000 || uncached_budget_pct >= 100.0 {
        ("critical", "STOP_AND_RESET")
    } else if (is_neon && ctx_tok >= 120_000) || (!is_neon && ctx_tok >= 180_000) || model_flips >= 2 {
        ("stressed", "WRAP_AND_HANDOFF")
    } else if (is_neon && ctx_tok >= 100_000)
        || (!is_neon && ctx_tok >= 120_000)
        || model_flips == 1
        || neon_share_24h_pct >= 65.0
    {
        ("conserving", "BATCH_AND_PIN")
    } else {
        ("nominal", "CONTINUE")
    }
}

fn round1(v: f64) -> f64 {
    (v * 10.0).round() / 10.0
}

fn brain_dirs() -> [(&'static str, PathBuf); 3] {
    let home = home_dir();
    [
        ("app", env::var("WM_BRAIN_APP_DIR").ok().filter(|s| !s.trim().is_empty()).map(PathBuf::from).unwrap_or_else(|| home.join(".gemini/antigravity/brain"))),
        ("ide", env::var("WM_BRAIN_IDE_DIR").ok().filter(|s| !s.trim().is_empty()).map(PathBuf::from).unwrap_or_else(|| home.join(".gemini/antigravity-ide/brain"))),
        ("cli", env::var("WM_BRAIN_CLI_DIR").ok().filter(|s| !s.trim().is_empty()).map(PathBuf::from).unwrap_or_else(|| home.join(".gemini/antigravity-cli/brain"))),
    ]
}

fn scan_brain_transcripts() -> Vec<(f64, PathBuf, &'static str)> {
    let brains = brain_dirs();
    let mut cands: Vec<(f64, PathBuf, &'static str)> = Vec::new();
    for (surf_fallback, bdir) in &brains {
        if let Ok(rd) = fs::read_dir(bdir) {
            for ent in rd.flatten() {
                let tp = ent.path().join(".system_generated/logs/transcript.jsonl");
                if let Ok(md) = fs::metadata(&tp) {
                    let mt = md
                        .modified()
                        .ok()
                        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                        .map(|d| d.as_secs_f64())
                        .unwrap_or(0.0);
                    let surf = detect_surface_from_path(&tp, surf_fallback);
                    cands.push((mt, tp, surf));
                }
            }
        }
    }
    cands.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(std::cmp::Ordering::Equal));
    cands
}

struct SurfaceIndexCache {
    refreshed_at: Instant,
    ide_ids: Vec<String>,
    cli_ids: Vec<String>,
}

#[derive(Debug, Clone, PartialEq)]
struct Neon24hStats {
    neon_share_24h_pct: f64,
    ide_turns: u64,
    ide_neon_pct: f64,
    cli_turns: u64,
    cli_neon_pct: f64,
}

fn list_dir_names(dir: &Path) -> Vec<String> {
    let Ok(rd) = fs::read_dir(dir) else {
        return Vec::new();
    };
    rd.flatten()
        .filter_map(|e| e.file_name().to_str().map(str::to_string))
        .collect()
}

fn get_surface_ids(cache: &Mutex<Option<SurfaceIndexCache>>) -> (Vec<String>, Vec<String>) {
    if let Ok(g) = cache.lock() {
        if let Some(ref entry) = *g {
            if entry.refreshed_at.elapsed() < Duration::from_secs(30) {
                return (entry.ide_ids.clone(), entry.cli_ids.clone());
            }
        }
    }
    let brains = brain_dirs();
    let mut ide_ids = Vec::new();
    let mut cli_ids = Vec::new();
    for (label, bdir) in &brains {
        let names = list_dir_names(bdir);
        let surf = detect_surface_from_path(bdir, label);
        if surf == "cli" {
            cli_ids.extend(names);
        } else {
            ide_ids.extend(names);
        }
    }
    if let Ok(mut g) = cache.lock() {
        *g = Some(SurfaceIndexCache {
            refreshed_at: Instant::now(),
            ide_ids: ide_ids.clone(),
            cli_ids: cli_ids.clone(),
        });
    }
    (ide_ids, cli_ids)
}

fn resolve_row_surface(row: &Value, ide_ids: &[String], cli_ids: &[String]) -> &'static str {
    if let Some(s) = row.get("surface").and_then(|x| x.as_str()).map(str::trim).filter(|s| !s.is_empty()) {
        let sl = s.to_lowercase();
        if sl == "cli" || sl.contains("antigravity-cli") {
            return "cli";
        }
        if sl == "ide" || sl == "app" || sl.contains("antigravity-ide") || sl.contains("antigravity/brain") {
            return "ide";
        }
    }
    if let Some(cid) = row.get("conv_id").and_then(|x| x.as_str()).map(str::trim).filter(|s| s.len() >= 4) {
        if cli_ids.iter().any(|id| id.starts_with(cid) || cid.starts_with(id.as_str())) {
            return "cli";
        }
        if ide_ids.iter().any(|id| id.starts_with(cid) || cid.starts_with(id.as_str())) {
            return "ide";
        }
    }
    "unknown"
}

fn compute_neon_24h_stats(rows: &[Value], now_epoch: f64, ide_ids: &[String], cli_ids: &[String]) -> Neon24hStats {
    let cutoff = now_epoch - 86_400.0;
    let mut tot_turns = 0u64;
    let mut tot_neon = 0u64;
    let mut ide_turns = 0u64;
    let mut ide_neon = 0u64;
    let mut cli_turns = 0u64;
    let mut cli_neon = 0u64;

    for r in rows {
        if r.get("event").and_then(|x| x.as_str()).unwrap_or("stop") != "stop" {
            continue;
        }
        let Some(ep) = r
            .get("ts_epoch")
            .and_then(|x| x.as_f64())
            .or_else(|| r.get("ts").and_then(|x| x.as_str()).and_then(parse_iso_epoch))
        else {
            continue;
        };
        if ep < cutoff {
            continue;
        }
        let model = r.get("model").and_then(|x| x.as_str()).unwrap_or("").trim();
        if model.is_empty() {
            continue;
        }
        let turns = r
            .get("sampled_turns")
            .or_else(|| r.get("turns"))
            .and_then(|x| x.as_u64())
            .filter(|&n| n > 0)
            .unwrap_or(1);
        let is_neon = model.to_lowercase().contains("neon");
        tot_turns += turns;
        if is_neon {
            tot_neon += turns;
        }
        match resolve_row_surface(r, ide_ids, cli_ids) {
            "cli" => {
                cli_turns += turns;
                if is_neon {
                    cli_neon += turns;
                }
            }
            "ide" => {
                ide_turns += turns;
                if is_neon {
                    ide_neon += turns;
                }
            }
            _ => {}
        }
    }

    let pct = |num: u64, den: u64| -> f64 {
        if den == 0 {
            0.0
        } else {
            round1(100.0 * num as f64 / den as f64)
        }
    };

    Neon24hStats {
        neon_share_24h_pct: pct(tot_neon, tot_turns),
        ide_turns,
        ide_neon_pct: pct(ide_neon, ide_turns),
        cli_turns,
        cli_neon_pct: pct(cli_neon, cli_turns),
    }
}

fn load_neon_24h_stats(surface_cache: &Mutex<Option<SurfaceIndexCache>>) -> Neon24hStats {
    let rows = read_jsonl_tail_bounded(&telemetry_path(), 524_288, 2000);
    let (ide_ids, cli_ids) = get_surface_ids(surface_cache);
    compute_neon_24h_stats(&rows, now_epoch_f64(), &ide_ids, &cli_ids)
}

fn find_crystal_path_for_conv(conv_id: &str) -> Value {
    if conv_id.is_empty() {
        return Value::Null;
    }
    let d = handoff_cache_dir();
    let Ok(rd) = fs::read_dir(&d) else {
        return Value::Null;
    };
    let mut best: Option<(SystemTime, PathBuf)> = None;
    for ent in rd.flatten() {
        let p = ent.path();
        let Some(nm) = p.file_name().and_then(|s| s.to_str()) else {
            continue;
        };
        if !(nm.starts_with("latest_") && nm.ends_with(".md") && p.is_file()) {
            continue;
        }
        let cid = nm.trim_start_matches("latest_").trim_end_matches(".md");
        if cid.len() < 6 {
            continue;
        }
        if cid == conv_id || conv_id.starts_with(cid) || cid.starts_with(conv_id) {
            let mt = ent.metadata().and_then(|m| m.modified()).unwrap_or(UNIX_EPOCH);
            if best.as_ref().map(|(bm, _)| mt > *bm).unwrap_or(true) {
                best = Some((mt, p));
            }
        }
    }
    match best {
        Some((_, p)) => Value::String(redact_home(&p.to_string_lossy())),
        None => Value::Null,
    }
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
        let parsed: Option<Value> = serde_json::from_str(&raw).ok();
        if let (Some(a_san), Some(v)) = (active_san.as_deref(), parsed.as_ref()) {
            let f_san = v
                .get("conv_id")
                .or_else(|| v.get("conversation_id"))
                .and_then(|x| x.as_str())
                .map(sanitize_conv_id)
                .unwrap_or_default();
            if !f_san.is_empty() && f_san == a_san {
                continue;
            }
        }
        let ts_opt = parsed.as_ref().and_then(|v| {
            v.get("ts_epoch")
                .and_then(|x| x.as_u64().or_else(|| x.as_f64().map(|f| f.max(0.0) as u64)))
        });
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

fn maybe_gc_stale_vitals_with_gate(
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

fn maybe_write_vitals_file_at(path: &Path, vitals: &Value, write_lock: &Mutex<()>) {
    let _g = write_lock.lock();
    let stale = match fs::metadata(path).and_then(|m| m.modified()) {
        Ok(mt) => mt.elapsed().map(|d| d > Duration::from_secs(5)).unwrap_or(true),
        Err(_) => true,
    };
    if !stale {
        return;
    }
    if let Some(parent) = path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    let fname = path
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("vitals.json");
    let tmp = path.with_file_name(format!(".{fname}.tmp.{}", std::process::id()));
    if let Ok(body) = serde_json::to_string_pretty(vitals) {
        if fs::write(&tmp, format!("{body}\n")).is_ok() {
            let _ = fs::rename(&tmp, path);
        }
    }
}

fn build_vitals_payload(shared: &AppShared, conv_filter: Option<&str>) -> Value {
    let now_ts = now_epoch_f64();
    let cands = scan_brain_transcripts();
    let chosen = if let Some(cf) = conv_filter.map(str::trim).filter(|s| !s.is_empty()) {
        cands.iter().find(|(_, tp, _)| {
            tp.parent()
                .and_then(|p| p.parent())
                .and_then(|p| p.parent())
                .and_then(|p| p.file_name())
                .and_then(|s| s.to_str())
                .map(|cid| cid == cf || cid.starts_with(cf))
                .unwrap_or(false)
        })
    } else {
        cands.first()
    };

    let neon_24h = load_neon_24h_stats(&shared.surface_index);
    let budget_hard: u64 = env::var("WM_UNCACHED_BUDGET_HARD")
        .ok()
        .and_then(|s| s.parse().ok())
        .unwrap_or(3_000_000);

    let vitals = if let Some((_, tp, surf)) = chosen {
        let act = parse_transcript_fast(tp, surf, &shared.tx_cache);
        let is_neon = act.model.to_lowercase().contains("neon");
        let warn_tok: u64 = if is_neon { 100_000 } else { 120_000 };
        let cliff_tok: u64 = if is_neon { 120_000 } else { 200_000 };
        let idle_sec = (now_ts - act.last_turn_epoch).max(0.0) as i64;
        let ttl_remaining_sec = 300i64.saturating_sub(idle_sec).max(0) as u64;
        let ttl_state = vitals_ttl_state(idle_sec);
        let budget_pct = round1((100.0 * act.tot_uncached as f64 / budget_hard.max(1) as f64).min(100.0));
        let (regime, recommended_action) = classify_regime(
            is_neon,
            act.last_ctx,
            budget_pct,
            act.flips,
            neon_24h.neon_share_24h_pct,
        );
        let cache_hit_pct = if act.last_hit_pct > 0.0 {
            act.last_hit_pct
        } else {
            act.avg_hit_pct
        };
        let crystal_path = match find_crystal_path_for_conv(&act.conv_id) {
            Value::String(s) => Value::String(s),
            _ => Value::String(String::new()),
        };
        json!({
            "schema": "lakshmi-vitals/1.0",
            "ts_epoch": now_ts as u64,
            "surface": act.surface,
            "conv_id": act.conv_id,
            "model": if act.model.is_empty() { "unknown" } else { &act.model },
            "regime": regime,
            "ctx_tok": act.last_ctx,
            "warn_tok": warn_tok,
            "cliff_tok": cliff_tok,
            "long_ctx_200k": act.last_ctx >= 200_000,
            "cache_hit_pct": cache_hit_pct,
            "ttl_remaining_sec": ttl_remaining_sec,
            "ttl_state": ttl_state,
            "model_flips": act.flips,
            "flip_locked": act.last_ctx >= 80_000 || act.flips >= 2,
            "uncached_session": act.tot_uncached,
            "neon_share_24h_pct": neon_24h.neon_share_24h_pct,
            "ide_vs_cli_24h": {
                "ide_turns": neon_24h.ide_turns,
                "ide_neon_pct": neon_24h.ide_neon_pct,
                "cli_turns": neon_24h.cli_turns,
                "cli_neon_pct": neon_24h.cli_neon_pct,
            },
            "recommended_action": recommended_action,
            "crystal_path": crystal_path,
        })
    } else {
        let (regime, recommended_action) = classify_regime(false, 0, 0.0, 0, neon_24h.neon_share_24h_pct);
        json!({
            "schema": "lakshmi-vitals/1.0",
            "ts_epoch": now_ts as u64,
            "surface": "app",
            "conv_id": conv_filter.unwrap_or(""),
            "model": "unknown",
            "regime": regime,
            "ctx_tok": 0,
            "warn_tok": 120_000,
            "cliff_tok": 200_000,
            "long_ctx_200k": false,
            "cache_hit_pct": 0.0,
            "ttl_remaining_sec": 0,
            "ttl_state": "cold",
            "model_flips": 0,
            "flip_locked": false,
            "uncached_session": 0,
            "neon_share_24h_pct": neon_24h.neon_share_24h_pct,
            "ide_vs_cli_24h": {
                "ide_turns": neon_24h.ide_turns,
                "ide_neon_pct": neon_24h.ide_neon_pct,
                "cli_turns": neon_24h.cli_turns,
                "cli_neon_pct": neon_24h.cli_neon_pct,
            },
            "recommended_action": recommended_action,
            "crystal_path": Value::Null,
        })
    };

    let active_conv_raw = vitals.get("conv_id").and_then(|x| x.as_str());
    if let Some(cid) = active_conv_raw
        .map(sanitize_conv_id)
        .filter(|s| !s.is_empty())
    {
        let per_conv = handoff_cache_dir().join(format!("vitals_{cid}.json"));
        maybe_write_vitals_file_at(&per_conv, &vitals, &shared.vitals_write_lock);
    }

    if let Some(ttl_secs) = resolve_vitals_ttl_secs() {
        maybe_gc_stale_vitals_with_gate(
            &handoff_cache_dir(),
            active_conv_raw,
            now_ts as u64,
            ttl_secs,
            &LAST_VITALS_GC_EPOCH,
        );
    }

    if conv_filter.is_none() {
        let recent_tabs = cands
            .iter()
            .filter(|(mt, _, _)| (now_ts - *mt) < 120.0)
            .count();
        if recent_tabs < 2 {
            maybe_write_vitals_file_at(&vitals_cache_path(), &vitals, &shared.vitals_write_lock);
        }
    }
    vitals
}

fn collect_live_cockpit(tx_cache: &Mutex<TxCache>) -> Value {
    let now_ts = now_epoch_f64();
    let cands = scan_brain_transcripts();
    if cands.is_empty() {
        return json!({"active": null, "workers": [], "spool": spool_status()});
    }

    let act = parse_transcript_fast(&cands[0].1, cands[0].2, tx_cache);
    let is_neon = act.model.to_lowercase().contains("neon");
    let warn_tok: u64 = if is_neon { 100_000 } else { 120_000 };
    let rollover_tok: u64 = if is_neon { 120_000 } else { 200_000 };
    let cliff_tok: u64 = 200_000;
    let ctx_zone = if act.last_ctx >= cliff_tok {
        "cliff"
    } else if act.last_ctx >= 120_000 {
        "red"
    } else if act.last_ctx >= 90_000 {
        "amber"
    } else {
        "green"
    };
    let idle_sec = (now_ts - act.last_turn_epoch).max(0.0) as i64;
    let (ttl_state, ttl_ret) = ttl_classification(idle_sec);
    let budget_warn: u64 = env::var("WM_UNCACHED_BUDGET_WARN").ok().and_then(|s| s.parse().ok()).unwrap_or(1_500_000);
    let budget_hard: u64 = env::var("WM_UNCACHED_BUDGET_HARD").ok().and_then(|s| s.parse().ok()).unwrap_or(3_000_000);
    let budget_status = if act.tot_uncached >= budget_hard.max(1) {
        "exceeded"
    } else if act.tot_uncached >= budget_warn.max(1) {
        "warn"
    } else {
        "ok"
    };
    let budget_pct = ((100.0 * act.tot_uncached as f64 / budget_hard.max(1) as f64).min(100.0) * 10.0).round() / 10.0;
    let ctx_pct = ((100.0 * act.last_ctx as f64 / rollover_tok.max(1) as f64).min(100.0) * 10.0).round() / 10.0;
    let ctx_pct_200k = ((100.0 * act.last_ctx as f64 / 200_000.0).min(100.0) * 10.0).round() / 10.0;

    let active_payload = json!({
        "conv_id": act.conv_id,
        "conv_short": act.conv_id.chars().take(12).collect::<String>(),
        "surface": act.surface,
        "model": if act.model.is_empty() { "unknown" } else { &act.model },
        "is_neon": is_neon,
        "turns": act.turns,
        "last_ctx": act.last_ctx,
        "warn_tokens": warn_tok,
        "rollover_tokens": rollover_tok,
        "cliff_tokens": cliff_tok,
        "ctx_pct": ctx_pct,
        "ctx_pct_200k": ctx_pct_200k,
        "ctx_zone": ctx_zone,
        "last_hit_pct": act.last_hit_pct,
        "avg_hit_pct": act.avg_hit_pct,
        "last_uncached_delta": act.last_uncached_delta,
        "tot_uncached": act.tot_uncached,
        "tot_cached": act.tot_cached,
        "tot_output": act.tot_output,
        "uncached_budget_warn": budget_warn,
        "uncached_budget_hard": budget_hard,
        "uncached_budget_pct": budget_pct,
        "budget_status": budget_status,
        "flips": act.flips,
        "compactions": act.compactions,
        "last_turn_epoch": act.last_turn_epoch,
        "idle_sec": idle_sec,
        "ttl_state": ttl_state,
        "ttl_est_retention_pct": ttl_ret,
        "breakdown": {"birth_bloat": 0, "cold_idle": 0, "active_gap": 0, "model_flip": 0, "tool_delta": act.tot_uncached},
    });

    let mut workers = Vec::new();
    let mut seen = HashSet::new();
    let make_row = |name: String, role: &str, m: &TxMetrics| -> Value {
        let wi = (now_ts - m.last_turn_epoch).max(0.0) as i64;
        let ws = if wi <= 60 { "active" } else if wi <= 600 { "idle" } else { "cold" };
        json!({
            "name": name.chars().take(24).collect::<String>(),
            "role": role,
            "conv_id": m.conv_id.chars().take(12).collect::<String>(),
            "surface": m.surface,
            "model": if m.model.is_empty() { "?" } else { &m.model },
            "turns": m.turns,
            "last_ctx": m.last_ctx,
            "hit_pct": m.avg_hit_pct,
            "tot_uncached": m.tot_uncached,
            "flips": m.flips,
            "idle_sec": wi,
            "status": ws,
        })
    };
    if seen.insert(act.conv_id.clone()) {
        workers.push(make_row(format!("active ({})", act.surface), "active", &act));
    }
    for (mt, lp, surf) in cands.iter().skip(1).take(7) {
        if (now_ts - mt) > 1800.0 && workers.len() >= 4 {
            break;
        }
        let md = parse_transcript_fast(lp, surf, tx_cache);
        if seen.insert(md.conv_id.clone()) {
            let short_id: String = md.conv_id.chars().take(8).collect();
            workers.push(make_row(format!("{surf}:{short_id}"), "recent", &md));
        }
    }

    json!({"active": active_payload, "workers": workers, "spool": spool_status()})
}

struct CuaState {
    active: bool,
    session_id: String,
    label: String,
    mode: String,
    frame_seq: u64,
    latest_jpeg: Vec<u8>,
    frame_times: VecDeque<Instant>,
    fps: f64,
    stop_requested: bool,
    stop_seq: u64,
    stop_reason: String,
    steer_seq: u64,
    steer_queue: VecDeque<Value>,
    telemetry: Map<String, Value>,
    meta: Value,
}

impl Default for CuaState {
    fn default() -> Self {
        Self {
            active: false,
            session_id: String::new(),
            label: String::new(),
            mode: "idle".to_string(),
            frame_seq: 0,
            latest_jpeg: Vec::new(),
            frame_times: VecDeque::new(),
            fps: 0.0,
            stop_requested: false,
            stop_seq: 0,
            stop_reason: String::new(),
            steer_seq: 0,
            steer_queue: VecDeque::new(),
            telemetry: Map::new(),
            meta: json!({}),
        }
    }
}

impl CuaState {
    fn snapshot(&self) -> Value {
        json!({
            "ok": true,
            "active": self.active,
            "session_id": self.session_id,
            "label": self.label,
            "mode": self.mode,
            "frame_seq": self.frame_seq,
            "has_frame": !self.latest_jpeg.is_empty(),
            "frame_bytes": self.latest_jpeg.len(),
            "fps": (self.fps * 10.0).round() / 10.0,
            "stop_requested": self.stop_requested,
            "stop_seq": self.stop_seq,
            "stop_reason": self.stop_reason,
            "steer_seq": self.steer_seq,
            "telemetry": self.telemetry,
            "meta": self.meta,
        })
    }
}

struct AppShared {
    cua: Mutex<CuaState>,
    cua_cond: Condvar,
    ledger_lock: Mutex<()>,
    tx_cache: Mutex<TxCache>,
    surface_index: Mutex<Option<SurfaceIndexCache>>,
    vitals_write_lock: Mutex<()>,
}

fn canonical_json(v: &Value) -> String {
    match v {
        Value::Object(m) => {
            let mut keys: Vec<&String> = m.keys().collect();
            keys.sort();
            let parts: Vec<String> = keys
                .into_iter()
                .map(|k| format!("{}:{}", serde_json::to_string(k).unwrap(), canonical_json(&m[k])))
                .collect();
            format!("{{{}}}", parts.join(","))
        }
        Value::Array(a) => {
            let parts: Vec<String> = a.iter().map(canonical_json).collect();
            format!("[{}]", parts.join(","))
        }
        _ => serde_json::to_string(v).unwrap_or_default(),
    }
}

fn hmac_hex(key: &[u8], msg: &[u8]) -> String {
    let mut mac = HmacSha256::new_from_slice(key).expect("hmac key");
    mac.update(msg);
    let res = mac.finalize().into_bytes();
    let mut s = String::with_capacity(64);
    for b in res {
        use std::fmt::Write as _;
        let _ = write!(&mut s, "{b:02x}");
    }
    s
}

fn verify_posted_receipt(obj: &Map<String, Value>) -> Result<String, String> {
    let schema = obj.get("schema").and_then(|x| x.as_str()).unwrap_or("");
    if !matches!(schema, "wm-receipt/1.2" | "wm-confinement-receipt/1.1" | "mandala-cpr-pointer/0.5") {
        return Err(format!("Unsupported receipt schema: {schema:?}"));
    }
    if schema == "mandala-cpr-pointer/0.5" {
        let digest = obj
            .get("bundle_sha256")
            .or_else(|| obj.get("stdout_hash"))
            .and_then(|x| x.as_str())
            .unwrap_or("")
            .to_string();
        if digest.is_empty() {
            return Err("Missing bundle_sha256 or stdout_hash".to_string());
        }
        let hmac_raw = obj.get("hmac_sha256").and_then(|x| x.as_str()).unwrap_or("");
        let signing_key = env::var("WM_CPR_HMAC_KEY")
            .or_else(|_| env::var("WM_CONFINEMENT_SIGNING_KEY"))
            .unwrap_or_default();
        if !hmac_raw.is_empty() && !signing_key.trim().is_empty() {
            let mut core = obj.clone();
            core.remove("hmac_sha256");
            let canon = canonical_json(&Value::Object(core));
            let expected = hmac_hex(signing_key.trim().as_bytes(), canon.as_bytes());
            let got = hmac_raw.strip_prefix("hmac-sha256:").unwrap_or(hmac_raw);
            if got != expected {
                return Err("Invalid hmac_sha256 signature".to_string());
            }
        }
        return Ok(digest);
    }
    let digest = obj
        .get("crystal_sha256")
        .or_else(|| obj.get("receipt_sha256"))
        .and_then(|x| x.as_str())
        .unwrap_or("")
        .to_string();
    if digest.is_empty() {
        return Err("Missing crystal_sha256 or receipt_sha256".to_string());
    }
    let signing_key = env::var("WM_CONFINEMENT_SIGNING_KEY").unwrap_or_default();
    if let Some(sig) = obj.get("signature").and_then(|x| x.as_object()) {
        if sig.get("alg").and_then(|x| x.as_str()) == Some("hmac-sha256") && !signing_key.trim().is_empty() {
            let mut core = obj.clone();
            core.remove("signature");
            let canon = canonical_json(&Value::Object(core));
            let expected = hmac_hex(signing_key.trim().as_bytes(), canon.as_bytes());
            let got = sig.get("sig").and_then(|x| x.as_str()).unwrap_or("");
            if got != expected {
                return Err("Invalid hmac-sha256 signature".to_string());
            }
        }
    }
    Ok(digest)
}

fn build_status_payload(shared: &AppShared) -> Value {
    let telem_rows = read_jsonl_tail(&telemetry_path(), 30);
    let stops: Vec<&Value> = telem_rows
        .iter()
        .filter(|r| {
            r.get("event").and_then(|x| x.as_str()).unwrap_or("stop") == "stop"
                && (r.get("last_hit_pct").is_some() || r.get("last_ctx").is_some())
        })
        .collect();
    let avg_hit: Value = if stops.is_empty() {
        Value::Null
    } else {
        let sum: f64 = stops.iter().map(|r| r.get("last_hit_pct").and_then(|x| x.as_f64()).unwrap_or(0.0)).sum();
        json!(((sum / stops.len() as f64) * 10.0).round() / 10.0)
    };
    let total_flips: u64 = stops.iter().map(|r| r.get("model_flips").and_then(|x| x.as_u64()).unwrap_or(0)).sum();
    let spills: u64 = stops.iter().map(|r| r.get("spills").and_then(|x| x.as_u64()).unwrap_or(0)).sum();

    let sq_rows = read_jsonl_tail(&squeeze_stats_path(), 200);
    let sq_raw: u64 = sq_rows.iter().map(|r| r.get("raw").and_then(|x| x.as_u64()).unwrap_or(0)).sum();
    let sq_saved: u64 = sq_rows.iter().map(|r| r.get("saved").and_then(|x| x.as_u64()).unwrap_or(0)).sum();

    let crystals = list_crystals(15);
    let mut receipts = read_jsonl_tail(&bridge_ledger_path(), 25);
    for r in &mut receipts {
        if let Some(o) = r.as_object_mut() {
            for k in ["crystal_path", "receipt_path"] {
                if let Some(s) = o.get(k).and_then(|x| x.as_str()).map(redact_home) {
                    o.insert(k.to_string(), Value::String(s));
                }
            }
        }
    }
    receipts.reverse();

    let recent_stops: Vec<Value> = stops
        .iter()
        .rev()
        .take(10)
        .map(|r| {
            json!({
                "ts": r.get("ts").and_then(|x| x.as_str()).unwrap_or("").chars().take(19).collect::<String>(),
                "conv_id": r.get("conv_id").and_then(|x| x.as_str()).unwrap_or("").chars().take(12).collect::<String>(),
                "model": r.get("model").and_then(|x| x.as_str()).unwrap_or("?"),
                "last_ctx": r.get("last_ctx").and_then(|x| x.as_u64()).unwrap_or(0),
                "last_hit_pct": r.get("last_hit_pct").cloned().unwrap_or(Value::Null),
                "model_flips": r.get("model_flips").and_then(|x| x.as_u64()).unwrap_or(0),
                "spills": r.get("spills").and_then(|x| x.as_u64()).unwrap_or(0),
            })
        })
        .collect();

    let home = home_dir();
    let hosts_detected: Vec<&str> = [
        ("agy", home.join(".gemini")),
        ("codex", home.join(".codex")),
        ("cursor", home.join(".cursor")),
    ]
    .into_iter()
    .filter(|(_, p)| p.is_dir())
    .map(|(h, _)| h)
    .collect();

    let fast_rows = read_jsonl_tail(&wm_fast_stats_path(), 200);
    let fast_calls = fast_rows.len() as u64;
    let fast_errs = fast_rows.iter().filter(|r| r.get("err").and_then(|x| x.as_bool()) == Some(true)).count() as u64;
    let fast_out: u64 = fast_rows.iter().map(|r| r.get("out").and_then(|x| x.as_u64()).unwrap_or(0)).sum();
    let fast_ms: u64 = fast_rows.iter().map(|r| r.get("wall_ms").and_then(|x| x.as_u64()).unwrap_or(0)).sum();

    let live_data = collect_live_cockpit(&shared.tx_cache);
    let vitals_data = build_vitals_payload(shared, None);
    let gas_beacons = load_gas_beacons(20);
    let cua_snap = shared.cua.lock().map(|g| g.snapshot()).unwrap_or(json!({"ok": true}));

    json!({
        "ok": true,
        "version": VERSION,
        "engine": "wm-sidecar-rust",
        "pid": std::process::id(),
        "hosts_detected": hosts_detected,
        "grimoire": load_grimoire_summary(),
        "live": live_data,
        "vitals": vitals_data,
        "gas_beacons": gas_beacons,
        "spool": live_data.get("spool").cloned().unwrap_or_else(spool_status),
        "telemetry": {
            "sample_stops": stops.len(),
            "avg_hit_pct": avg_hit,
            "recent_flips": total_flips,
            "recent_spills": spills,
            "recent_stops": recent_stops,
        },
        "wm_squeeze": {
            "sample_cmds": sq_rows.len(),
            "raw_bytes": sq_raw,
            "saved_bytes": sq_saved,
            "est_tokens_saved": sq_saved / 4,
        },
        "wm_fast": {
            "calls": fast_calls,
            "errors": fast_errs,
            "total_bytes": fast_out,
            "avg_bytes": if fast_calls > 0 { fast_out / fast_calls } else { 0 },
            "avg_ms": if fast_calls > 0 { fast_ms / fast_calls } else { 0 },
        },
        "crystals": crystals,
        "cpr_ledger_tail": receipts,
        "cua": cua_snap,
        "tricameral": probe_tricameral_status(),
        "tab_bridge": probe_tab_bridge_status(),
        "sim": load_sim_summary(5),
        "fleet": load_fleet_summary(),
        "army": load_army_summary(),
    })
}

fn webmcp_manifest() -> Value {
    json!({
        "schema": "webmcp/1.0",
        "name": "whitemagic-agy-sidecar",
        "version": VERSION,
        "engine": "wm-sidecar-rust",
        "tools": [
            {"name": "wm_sidecar_status", "method": "GET", "path": "/api/status", "annotations": {"readOnlyHint": true, "idempotentHint": true}},
            {"name": "wm_sidecar_live", "method": "GET", "path": "/api/live", "annotations": {"readOnlyHint": true, "idempotentHint": true}},
            {"name": "wm_sidecar_vitals", "method": "GET", "path": "/api/vitals", "annotations": {"readOnlyHint": true, "idempotentHint": true}},
            {"name": "wm_sidecar_army_status", "method": "GET", "path": "/api/army", "annotations": {"readOnlyHint": true, "idempotentHint": true}},
            {"name": "wm_sidecar_crystals", "method": "GET", "path": "/api/crystals", "annotations": {"readOnlyHint": true, "idempotentHint": true}},
            {"name": "wm_sidecar_receipts", "method": "GET", "path": "/api/receipts", "annotations": {"readOnlyHint": true, "idempotentHint": true}},
            {"name": "wm_sidecar_verify_receipt", "method": "POST", "path": "/api/receipt", "annotations": {"readOnlyHint": false, "destructiveHint": false}},
            {"name": "wm_sidecar_handoff", "method": "POST", "path": "/api/actions/handoff", "annotations": {"readOnlyHint": false, "destructiveHint": false}},
            {"name": "wm_sidecar_audit_turn0", "method": "POST", "path": "/api/actions/audit-turn0", "annotations": {"readOnlyHint": true, "idempotentHint": true}},
            {"name": "wm_sidecar_recall", "method": "POST", "path": "/api/actions/recall", "annotations": {"readOnlyHint": true, "idempotentHint": true}},
            {"name": "wm_sidecar_flush_spool", "method": "POST", "path": "/api/actions/flush-spool", "annotations": {"readOnlyHint": false, "destructiveHint": false}},
            {"name": "wm_sidecar_cua_status", "method": "GET", "path": "/api/cua/status", "annotations": {"readOnlyHint": true, "idempotentHint": true}},
            {"name": "wm_sidecar_cua_stop", "method": "POST", "path": "/api/cua/stop", "annotations": {"readOnlyHint": false, "destructiveHint": false}},
            {"name": "wm_sidecar_cua_steer", "method": "POST", "path": "/api/cua/steer", "annotations": {"readOnlyHint": false, "destructiveHint": false}}
        ]
    })
}

fn run_action_flush_spool(obj: &Map<String, Value>) -> (u16, Value) {
    let dry = obj.get("dry_run").and_then(|x| x.as_bool()).unwrap_or(false);
    let bin = home_dir().join(".local/bin/wm-handoff");
    let mut cmd = Command::new(if bin.is_file() { bin } else { PathBuf::from("wm-handoff") });
    cmd.arg("--flush-wm3");
    if dry {
        cmd.arg("--dry-run");
    }
    match cmd.output() {
        Ok(o) => {
            let stdout = String::from_utf8_lossy(&o.stdout).trim().to_string();
            let parsed = serde_json::from_str::<Value>(&stdout).unwrap_or_else(|_| json!({"raw": stdout}));
            (if o.status.success() { 200 } else { 500 }, json!({"ok": o.status.success(), "result": parsed, "spool": spool_status()}))
        }
        Err(e) => (500, json!({"ok": false, "error": format!("wm-handoff exec: {e}")})),
    }
}

fn run_action_handoff(obj: &Map<String, Value>) -> (u16, Value) {
    let bin = home_dir().join(".local/bin/wm-handoff");
    let mut cmd = Command::new(if bin.is_file() { bin } else { PathBuf::from("wm-handoff") });
    if let Some(cid) = obj.get("conv_id").and_then(|x| x.as_str()).filter(|s| !s.is_empty()) {
        cmd.args(["--conv", cid]);
    }
    if obj.get("spool").and_then(|x| x.as_bool()).unwrap_or(true) {
        cmd.arg("--spool");
    }
    match cmd.output() {
        Ok(o) => {
            let stdout = String::from_utf8_lossy(&o.stdout).trim().to_string();
            let parsed = serde_json::from_str::<Value>(&stdout).unwrap_or_else(|_| json!({"output": stdout}));
            (if o.status.success() { 200 } else { 500 }, json!({"ok": o.status.success(), "result": parsed, "spool": spool_status()}))
        }
        Err(e) => (500, json!({"ok": false, "error": format!("wm-handoff exec: {e}")})),
    }
}

fn run_action_recall(obj: &Map<String, Value>) -> (u16, Value) {
    let q = obj.get("query").and_then(|x| x.as_str()).unwrap_or("").trim();
    if q.is_empty() {
        return (400, json!({"ok": false, "error": "Missing query"}));
    }
    let ql = q.to_lowercase();
    let limit = obj.get("limit").and_then(|x| x.as_u64()).unwrap_or(5).clamp(1, 20) as usize;
    let mut hits = Vec::new();
    // 1. Search cached crystals
    for c in list_crystals(20) {
        if hits.len() >= limit {
            break;
        }
        let cid = c.get("conv_id").and_then(|x| x.as_str()).unwrap_or("");
        let fp = handoff_cache_dir().join(format!("latest_{cid}.md"));
        if let Ok(txt) = fs::read_to_string(&fp) {
            if txt.to_lowercase().contains(&ql) {
                hits.push(json!({"source": "crystal_cache", "conv_id": cid, "preview": txt.chars().take(240).collect::<String>()}));
            }
        }
    }
    // 2. Search pending crystal spool
    if hits.len() < limit {
        for r in read_jsonl_tail(&pending_crystals_path(), 30).into_iter().rev() {
            if hits.len() >= limit {
                break;
            }
            let blob = serde_json::to_string(&r).unwrap_or_default();
            if blob.to_lowercase().contains(&ql) {
                hits.push(json!({
                    "source": format!("spool:{}", r.get("source").and_then(|x| x.as_str()).unwrap_or("local")),
                    "ts": r.get("ts").cloned().unwrap_or(Value::Null),
                    "preview": r.get("summary").or_else(|| r.get("content")).and_then(|x| x.as_str()).unwrap_or("").chars().take(240).collect::<String>(),
                }));
            }
        }
    }
    (200, json!({"ok": true, "query": q, "hits": hits}))
}

fn run_action_audit_turn0() -> (u16, Value) {
    let mcp_path = home_dir().join(".gemini/config/mcp_config.json");
    let mut warnings = Vec::new();
    let mut eager_count = 0usize;
    if let Ok(raw) = fs::read_to_string(&mcp_path) {
        if let Ok(v) = serde_json::from_str::<Value>(&raw) {
            if let Some(srvs) = v.get("mcpServers").and_then(|x| x.as_object()) {
                for (sname, scfg) in srvs {
                    let is_ro = scfg
                        .get("args")
                        .and_then(|x| x.as_array())
                        .map(|a| a.iter().any(|x| x.as_str() == Some("--readonly")))
                        .unwrap_or(false);
                    if let Some(tools) = scfg.get("tools").and_then(|x| x.as_object()) {
                        for (tname, tcfg) in tools {
                            if tcfg.get("eager").and_then(|x| x.as_bool()) == Some(true) {
                                eager_count += 1;
                                if is_ro && matches!(tname.as_str(), "session_checkpoint" | "memory_remember" | "session_record") {
                                    warnings.push(format!("{sname}/{tname}: eager mutation tool on --readonly server"));
                                }
                            }
                        }
                    }
                }
            }
        }
    }
    (200, json!({"ok": true, "eager_tools": eager_count, "warnings": warnings}))
}

fn send_response(stream: &mut TcpStream, status: u16, reason: &str, content_type: &str, body: &[u8]) {
    let hdr = format!(
        "HTTP/1.1 {status} {reason}\r\nContent-Type: {content_type}\r\nCache-Control: no-store\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
        body.len()
    );
    let _ = stream.write_all(hdr.as_bytes());
    let _ = stream.write_all(body);
    let _ = stream.flush();
}

fn send_json(stream: &mut TcpStream, status: u16, val: &Value) {
    let reason = match status {
        200 => "OK",
        201 => "Created",
        400 => "Bad Request",
        404 => "Not Found",
        413 => "Payload Too Large",
        _ => "Internal Server Error",
    };
    let raw = serde_json::to_vec(val).unwrap_or_else(|_| b"{}".to_vec());
    send_response(stream, status, reason, "application/json; charset=utf-8", &raw);
}

fn handle_client(mut stream: TcpStream, shared: Arc<AppShared>) {
    let _ = stream.set_read_timeout(Some(Duration::from_secs(5)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(5)));
    let Ok(clone_stream) = stream.try_clone() else {
        return;
    };
    let mut reader = BufReader::new(clone_stream);

    let mut req_line = String::new();
    if reader.read_line(&mut req_line).unwrap_or(0) == 0 {
        return;
    }
    let parts: Vec<&str> = req_line.trim().split_whitespace().collect();
    if parts.len() < 2 {
        return;
    }
    let method = parts[0];
    let raw_target = parts[1];
    let (path, query) = raw_target.split_once('?').unwrap_or((raw_target, ""));

    let mut content_length: usize = 0;
    let mut content_type = String::new();
    loop {
        let mut hline = String::new();
        if reader.read_line(&mut hline).unwrap_or(0) == 0 {
            break;
        }
        let t = hline.trim();
        if t.is_empty() {
            break;
        }
        if let Some((k, v)) = t.split_once(':') {
            if k.eq_ignore_ascii_case("content-length") {
                content_length = v.trim().parse().unwrap_or(0);
            } else if k.eq_ignore_ascii_case("content-type") {
                content_type = v.trim().to_lowercase();
            }
        }
    }

    if method == "GET" {
        match path {
            "/healthz" => send_json(&mut stream, 200, &json!({"ok": true, "version": VERSION, "engine": "wm-sidecar-rust", "pid": std::process::id()})),
            "/" | "/index.html" => send_response(&mut stream, 200, "OK", "text/html; charset=utf-8", DASHBOARD_HTML.as_bytes()),
            "/api/status" => send_json(&mut stream, 200, &build_status_payload(&shared)),
            "/api/live" => {
                let mut live = collect_live_cockpit(&shared.tx_cache);
                let vitals = build_vitals_payload(&shared, None);
                let gas_beacons = load_gas_beacons(20);
                if let Some(o) = live.as_object_mut() {
                    o.insert("ok".into(), json!(true));
                    o.insert("vitals".into(), vitals);
                    o.insert("gas_beacons".into(), json!(gas_beacons));
                }
                send_json(&mut stream, 200, &live);
            }
            "/api/vitals" => {
                let mut conv: Option<String> = None;
                for kv in query.split('&') {
                    if let Some((k, v)) = kv.split_once('=') {
                        if k == "conv" && !v.is_empty() {
                            conv = Some(v.to_string());
                        }
                    }
                }
                let vitals = build_vitals_payload(&shared, conv.as_deref());
                send_json(&mut stream, 200, &vitals);
            }
            "/api/army" => send_json(&mut stream, 200, &json!({"ok": true, "army": load_army_summary()})),
            "/api/crystals" => send_json(&mut stream, 200, &json!({"ok": true, "crystals": list_crystals(30)})),
            "/api/receipts" => {
                let mut rows = read_jsonl_tail(&bridge_ledger_path(), 30);
                rows.reverse();
                send_json(&mut stream, 200, &json!({"ok": true, "receipts": rows}));
            }
            "/api/webmcp" | "/.well-known/webmcp.json" => send_json(&mut stream, 200, &webmcp_manifest()),
            "/api/cua/status" => {
                let snap = shared.cua.lock().map(|g| g.snapshot()).unwrap_or(json!({"ok": true}));
                send_json(&mut stream, 200, &snap);
            }
            "/api/cua/steer" => {
                let mut since = 0u64;
                for kv in query.split('&') {
                    if let Some((k, v)) = kv.split_once('=') {
                        if k == "since" {
                            since = v.parse().unwrap_or(0);
                        }
                    }
                }
                let out = if let Ok(g) = shared.cua.lock() {
                    let cmds: Vec<Value> = g
                        .steer_queue
                        .iter()
                        .filter(|c| c.get("seq").and_then(|x| x.as_u64()).unwrap_or(0) > since)
                        .cloned()
                        .collect();
                    json!({"ok": true, "steer_seq": g.steer_seq, "commands": cmds})
                } else {
                    json!({"ok": true, "steer_seq": 0, "commands": []})
                };
                send_json(&mut stream, 200, &out);
            }
            "/api/cua/frame" => {
                let jpeg = shared.cua.lock().map(|g| g.latest_jpeg.clone()).unwrap_or_default();
                if jpeg.is_empty() {
                    send_response(&mut stream, 204, "No Content", "application/octet-stream", &[]);
                } else {
                    send_response(&mut stream, 200, "OK", "image/jpeg", &jpeg);
                }
            }
            "/api/cua/stream" => {
                let _ = stream.set_write_timeout(Some(Duration::from_secs(10)));
                let hdr = "HTTP/1.1 200 OK\r\nContent-Type: multipart/x-mixed-replace; boundary=frame\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n";
                if stream.write_all(hdr.as_bytes()).is_err() {
                    return;
                }
                let mut last_seq: i64 = -1;
                while !SHUTDOWN.load(Ordering::Relaxed) {
                    let guard = match shared.cua.lock() {
                        Ok(g) => g,
                        Err(_) => break,
                    };
                    let guard = if guard.frame_seq as i64 == last_seq {
                        match shared.cua_cond.wait_timeout(guard, Duration::from_millis(1500)) {
                            Ok((g, _)) => g,
                            Err(_) => break,
                        }
                    } else {
                        guard
                    };
                    if SHUTDOWN.load(Ordering::Relaxed) {
                        break;
                    }
                    let seq = guard.frame_seq as i64;
                    let jpeg = guard.latest_jpeg.clone();
                    let active = guard.active;
                    drop(guard);
                    if !jpeg.is_empty() && seq != last_seq {
                        last_seq = seq;
                        let part = format!("--frame\r\nContent-Type: image/jpeg\r\nContent-Length: {}\r\n\r\n", jpeg.len());
                        if stream.write_all(part.as_bytes()).is_err()
                            || stream.write_all(&jpeg).is_err()
                            || stream.write_all(b"\r\n").is_err()
                            || stream.flush().is_err()
                        {
                            break;
                        }
                    } else if !active && last_seq >= 0 {
                        break;
                    }
                }
            }
            _ => send_json(&mut stream, 404, &json!({"ok": false, "error": "Not found"})),
        }
        return;
    }

    if method == "POST" {
        if path == "/api/cua/frame" {
            if content_length == 0 || content_length > MAX_CUA_FRAME_BYTES {
                send_json(&mut stream, 413, &json!({"ok": false, "error": "Invalid frame size"}));
                return;
            }
            let mut body = vec![0u8; content_length];
            if reader.read_exact(&mut body).is_err() {
                send_json(&mut stream, 400, &json!({"ok": false, "error": "Short read"}));
                return;
            }
            let jpeg = if content_type.contains("application/json") {
                match serde_json::from_slice::<Value>(&body)
                    .ok()
                    .and_then(|v| v.get("jpeg_b64").and_then(|x| x.as_str()).map(str::to_string))
                    .and_then(|s| base64::engine::general_purpose::STANDARD.decode(s).ok())
                {
                    Some(b) => b,
                    None => {
                        send_json(&mut stream, 400, &json!({"ok": false, "error": "Invalid jpeg_b64"}));
                        return;
                    }
                }
            } else {
                body
            };
            let out = if let Ok(mut g) = shared.cua.lock() {
                let now = Instant::now();
                g.active = true;
                g.latest_jpeg = jpeg;
                g.frame_seq += 1;
                g.frame_times.push_back(now);
                while g.frame_times.len() > 30 {
                    g.frame_times.pop_front();
                }
                if g.frame_times.len() >= 2 {
                    let span = now.duration_since(*g.frame_times.front().unwrap()).as_secs_f64();
                    if span > 0.05 {
                        g.fps = (g.frame_times.len() - 1) as f64 / span;
                    }
                }
                shared.cua_cond.notify_all();
                json!({"ok": true, "frame_seq": g.frame_seq, "fps": (g.fps * 10.0).round() / 10.0, "stop_requested": g.stop_requested, "stop_seq": g.stop_seq})
            } else {
                json!({"ok": false})
            };
            send_json(&mut stream, 200, &out);
            return;
        }

        if content_length > MAX_RECEIPT_BYTES {
            send_json(&mut stream, 413, &json!({"ok": false, "error": "Payload too large"}));
            return;
        }
        let mut body = vec![0u8; content_length];
        if content_length > 0 && reader.read_exact(&mut body).is_err() {
            send_json(&mut stream, 400, &json!({"ok": false, "error": "Short read"}));
            return;
        }
        let obj: Map<String, Value> = if body.is_empty() {
            Map::new()
        } else {
            match serde_json::from_slice::<Value>(&body) {
                Ok(Value::Object(m)) => m,
                _ => {
                    send_json(&mut stream, 400, &json!({"ok": false, "error": "Invalid JSON object"}));
                    return;
                }
            }
        };

        match path {
            "/api/cua/stop" => {
                let reason = obj.get("reason").and_then(|x| x.as_str()).unwrap_or("operator-stop");
                let out = if let Ok(mut g) = shared.cua.lock() {
                    g.stop_requested = true;
                    g.stop_seq += 1;
                    g.stop_reason = reason.chars().take(80).collect();
                    shared.cua_cond.notify_all();
                    json!({"ok": true, "stop_requested": true, "stop_seq": g.stop_seq, "stop_reason": g.stop_reason})
                } else {
                    json!({"ok": false})
                };
                send_json(&mut stream, 200, &out);
            }
            "/api/cua/reset" => {
                let out = if let Ok(mut g) = shared.cua.lock() {
                    if let Some(a) = obj.get("active").and_then(|x| x.as_bool()) { g.active = a; }
                    if let Some(s) = obj.get("session_id").and_then(|x| x.as_str()) { g.session_id = s.chars().take(64).collect(); }
                    if let Some(s) = obj.get("label").and_then(|x| x.as_str()) { g.label = s.chars().take(80).collect(); }
                    if let Some(s) = obj.get("mode").and_then(|x| x.as_str()) { g.mode = s.chars().take(32).collect(); }
                    if let Some(m) = obj.get("meta") { if m.is_object() { g.meta = m.clone(); } }
                    if obj.get("clear_frame").and_then(|x| x.as_bool()) == Some(true) {
                        g.latest_jpeg.clear();
                        g.frame_seq = 0;
                        g.frame_times.clear();
                        g.fps = 0.0;
                    }
                    if obj.get("keep_stop").and_then(|x| x.as_bool()) != Some(true) {
                        g.stop_requested = false;
                        g.stop_reason.clear();
                    }
                    if obj.get("clear_steer").and_then(|x| x.as_bool()) == Some(true) { g.steer_queue.clear(); }
                    if obj.get("clear_telemetry").and_then(|x| x.as_bool()) == Some(true) { g.telemetry.clear(); }
                    shared.cua_cond.notify_all();
                    g.snapshot()
                } else {
                    json!({"ok": false})
                };
                send_json(&mut stream, 200, &out);
            }
            "/api/cua/steer" => {
                let kind = obj.get("kind").and_then(|x| x.as_str()).unwrap_or("hint");
                let out = if let Ok(mut g) = shared.cua.lock() {
                    g.steer_seq += 1;
                    let cmd = json!({
                        "seq": g.steer_seq,
                        "ts": utc_iso_now(),
                        "kind": kind.chars().take(24).collect::<String>(),
                        "x": obj.get("x").cloned().unwrap_or(Value::Null),
                        "y": obj.get("y").cloned().unwrap_or(Value::Null),
                        "note": obj.get("note").and_then(|x| x.as_str()).unwrap_or("").chars().take(160).collect::<String>(),
                    });
                    g.steer_queue.push_back(cmd.clone());
                    while g.steer_queue.len() > 32 { g.steer_queue.pop_front(); }
                    json!({"ok": true, "steer_seq": g.steer_seq, "command": cmd})
                } else {
                    json!({"ok": false})
                };
                send_json(&mut stream, 200, &out);
            }
            "/api/cua/telemetry" => {
                let out = if let Ok(mut g) = shared.cua.lock() {
                    for (k, v) in &obj {
                        if k.len() <= 32 {
                            g.telemetry.insert(k.clone(), v.clone());
                        }
                    }
                    g.telemetry.insert("updated_at".into(), json!(utc_iso_now()));
                    json!({"ok": true, "telemetry": g.telemetry})
                } else {
                    json!({"ok": false})
                };
                send_json(&mut stream, 200, &out);
            }
            "/api/actions/flush-spool" => {
                let (st, val) = run_action_flush_spool(&obj);
                send_json(&mut stream, st, &val);
            }
            "/api/actions/handoff" => {
                let (st, val) = run_action_handoff(&obj);
                send_json(&mut stream, st, &val);
            }
            "/api/actions/recall" => {
                let (st, val) = run_action_recall(&obj);
                send_json(&mut stream, st, &val);
            }
            "/api/actions/audit-turn0" => {
                let (st, val) = run_action_audit_turn0();
                send_json(&mut stream, st, &val);
            }
            "/api/receipt" => match verify_posted_receipt(&obj) {
                Err(e) => send_json(&mut stream, 400, &json!({"ok": false, "error": e})),
                Ok(digest) => {
                    let sig_status = obj
                        .get("signature")
                        .and_then(|s| s.get("alg"))
                        .and_then(|x| x.as_str())
                        .map(|_| "hmac-sha256")
                        .unwrap_or("unsigned");
                    let entry = json!({
                        "ts": utc_iso_now(),
                        "schema": obj.get("schema").and_then(|x| x.as_str()).unwrap_or(""),
                        "digest": digest,
                        "sig_status": sig_status,
                        "conv_id": obj.get("conv_id").and_then(|x| x.as_str()).unwrap_or("").chars().take(16).collect::<String>(),
                        "model": obj.get("model").and_then(|x| x.as_str()).unwrap_or(""),
                        "source": "sidecar_api",
                        "sangha_posted": obj.get("sangha_posted").and_then(|x| x.as_bool()).unwrap_or(false),
                    });
                    if !query.split('&').any(|q| q == "recorded=1") {
                        let _g = shared.ledger_lock.lock();
                        let lp = bridge_ledger_path();
                        if let Some(p) = lp.parent() {
                            let _ = fs::create_dir_all(p);
                        }
                        if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(&lp) {
                            let _ = writeln!(f, "{}", serde_json::to_string(&entry).unwrap_or_default());
                        }
                    }
                    send_json(&mut stream, 201, &json!({"ok": true, "schema": entry["schema"], "digest": digest}));
                }
            },
            _ => send_json(&mut stream, 404, &json!({"ok": false, "error": "Not found"})),
        }
        return;
    }

    send_json(&mut stream, 404, &json!({"ok": false, "error": "Method not allowed"}));
}

fn main() {
    let args: Vec<String> = env::args().skip(1).collect();
    let mut port: u16 = env::var("ANTIGRAVITY_SIDECAR_WEB_PORT")
        .or_else(|_| env::var("PORT"))
        .ok()
        .and_then(|s| s.parse().ok())
        .unwrap_or(0);
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--port" if i + 1 < args.len() => {
                port = args[i + 1].parse().unwrap_or(0);
                i += 1;
            }
            "-h" | "--help" => {
                println!("wm-sidecar (Rust v{VERSION}): loopback telemetry, cockpit, CPR & CUA sidecar");
                println!("Usage: wm-sidecar [--port PORT]");
                return;
            }
            _ => {}
        }
        i += 1;
    }

    let listener = TcpListener::bind(("127.0.0.1", port)).expect("bind 127.0.0.1");
    let actual_port = listener.local_addr().expect("local_addr").port();
    let disc_path = discovery_path();
    if let Some(p) = disc_path.parent() {
        let _ = fs::create_dir_all(p);
    }
    let disc = json!({
        "pid": std::process::id(),
        "port": actual_port,
        "url": format!("http://127.0.0.1:{actual_port}"),
        "version": VERSION,
        "engine": "wm-sidecar-rust",
        "started_at": utc_iso_now(),
    });
    let tmp = disc_path.with_file_name(format!(".sidecar.json.tmp.{}", std::process::id()));
    if fs::write(&tmp, format!("{}\n", serde_json::to_string_pretty(&disc).unwrap())).is_ok() {
        let _ = fs::rename(&tmp, &disc_path);
    }

    let shared = Arc::new(AppShared {
        cua: Mutex::new(CuaState::default()),
        cua_cond: Condvar::new(),
        ledger_lock: Mutex::new(()),
        tx_cache: Mutex::new(HashMap::new()),
        surface_index: Mutex::new(None),
        vitals_write_lock: Mutex::new(()),
    });

    for conn in listener.incoming() {
        if SHUTDOWN.load(Ordering::Relaxed) {
            break;
        }
        if let Ok(stream) = conn {
            let sh = Arc::clone(&shared);
            thread::spawn(move || handle_client(stream, sh));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_classify_regime_boundaries() {
        assert_eq!(classify_regime(true, 80_000, 10.0, 0, 40.0), ("nominal", "CONTINUE"));
        assert_eq!(classify_regime(false, 110_000, 10.0, 0, 64.9), ("nominal", "CONTINUE"));

        // Conserving triggers
        assert_eq!(classify_regime(true, 100_000, 10.0, 0, 10.0), ("conserving", "BATCH_AND_PIN"));
        assert_eq!(classify_regime(false, 120_000, 10.0, 0, 10.0), ("conserving", "BATCH_AND_PIN"));
        assert_eq!(classify_regime(false, 50_000, 10.0, 1, 10.0), ("conserving", "BATCH_AND_PIN"));
        assert_eq!(classify_regime(false, 50_000, 10.0, 0, 65.0), ("conserving", "BATCH_AND_PIN"));

        // Stressed triggers
        assert_eq!(classify_regime(true, 120_000, 10.0, 0, 10.0), ("stressed", "WRAP_AND_HANDOFF"));
        assert_eq!(classify_regime(false, 180_000, 10.0, 0, 10.0), ("stressed", "WRAP_AND_HANDOFF"));
        assert_eq!(classify_regime(false, 40_000, 10.0, 2, 10.0), ("stressed", "WRAP_AND_HANDOFF"));

        // Critical triggers
        assert_eq!(classify_regime(true, 200_000, 10.0, 0, 10.0), ("critical", "STOP_AND_RESET"));
        assert_eq!(classify_regime(false, 200_000, 10.0, 0, 10.0), ("critical", "STOP_AND_RESET"));
        assert_eq!(classify_regime(false, 50_000, 100.0, 0, 10.0), ("critical", "STOP_AND_RESET"));
    }

    #[test]
    fn test_compute_neon_24h_ide_vs_cli() {
        let now = 1_800_000_000.0;
        let ide_ids = vec!["ideconv-1111-2222".to_string()];
        let cli_ids = vec!["cliconv-aaaa-bbbb".to_string()];
        let rows = vec![
            // Explicit surface: ide, Neon, 6 turns
            json!({"ts_epoch": now - 1000.0, "conv_id": "explicit-1", "surface": "ide", "model": "gemini-4-neon-xhigh", "sampled_turns": 6}),
            // Fallback prefix match: ide, Hydrogen, 4 turns
            json!({"ts_epoch": now - 2000.0, "conv_id": "ideconv-1111", "model": "gemini-4-hydrogen-high", "sampled_turns": 4}),
            // Fallback prefix match: cli, Neon, 2 turns
            json!({"ts_epoch": now - 3000.0, "conv_id": "cliconv-aaaa", "model": "gemini-4-neon-high", "sampled_turns": 2}),
            // Explicit surface: cli, Hydrogen, 8 turns
            json!({"ts_epoch": now - 4000.0, "conv_id": "explicit-2", "surface": "cli", "model": "gemini-4-hydrogen-high", "sampled_turns": 8}),
            // Expired (>24h ago), must be ignored
            json!({"ts_epoch": now - 90_000.0, "conv_id": "cliconv-aaaa", "surface": "cli", "model": "gemini-4-neon-xhigh", "sampled_turns": 100}),
        ];
        let stats = compute_neon_24h_stats(&rows, now, &ide_ids, &cli_ids);
        // Total 24h: 6+4+2+8 = 20 turns, 8 Neon => 40.0%
        assert_eq!(stats.neon_share_24h_pct, 40.0);
        // IDE: 6+4 = 10 turns, 6 Neon => 60.0%
        assert_eq!(stats.ide_turns, 10);
        assert_eq!(stats.ide_neon_pct, 60.0);
        // CLI: 2+8 = 10 turns, 2 Neon => 20.0%
        assert_eq!(stats.cli_turns, 10);
        assert_eq!(stats.cli_neon_pct, 20.0);
    }

    #[test]
    fn test_parse_gas_beacons_and_tail() {
        let rows = vec![
            json!({"schema": "other/1.0", "lane": "ignored", "state": "PASS"}),
            json!({"schema": "gas-beacon/1.0", "ts": "2026-12-01T14:00:00Z", "lane": "lane-a", "tier": "hydrogen", "model": "gemini-4-hydrogen-high", "state": "running", "uncached_tok": 12500, "wall_sec": 18.44, "merit_score": 0.9123}),
            json!({"schema": "gas-beacon/1.0", "ts": "2026-12-01T14:01:00Z", "lane": "lane-b", "tier": "local", "model": "tricameral", "state": "PASS", "uncached_tokens": 0, "elapsed_sec": 2.1, "merit": 0.985}),
            json!({"schema": "gas-beacon/1.0", "ts": "2026-12-01T14:02:00Z", "lane": "lane-c", "tier": "neon", "model": "gemini-4-neon-high", "state": "fail", "uncached_tok": 95000, "wall_sec": 42.0, "merit_score": 0.12}),
        ];
        let parsed = parse_gas_beacons(rows);
        assert_eq!(parsed.len(), 3);
        // Newest first
        assert_eq!(parsed[0]["lane"], "lane-c");
        assert_eq!(parsed[0]["state"], "FAIL");
        assert_eq!(parsed[0]["uncached_tok"], 95000);
        assert_eq!(parsed[1]["lane"], "lane-b");
        assert_eq!(parsed[1]["state"], "PASS");
        assert_eq!(parsed[1]["wall_sec"], 2.1);
        assert_eq!(parsed[1]["merit_score"], 0.985);
        assert_eq!(parsed[2]["lane"], "lane-a");
        assert_eq!(parsed[2]["state"], "RUNNING");
        assert_eq!(parsed[2]["merit_score"], 0.912);
    }

    #[test]
    fn test_parse_gas_beacons_spawned_stop_done_metrics() {
        let rows = vec![
            json!({"schema": "gas-beacon/1.0", "ts": "2026-12-01T15:00:00Z", "lane": "soldier-1", "tier": "tier2-hydrogen", "model": "gemini-4-hydrogen-high", "state": "spawned", "source": "swarm"}),
            json!({"schema": "gas-beacon/1.0", "ts": "2026-12-01T15:01:00Z", "lane": "soldier-1", "tier": "tier2-hydrogen", "model": "gemini-4-hydrogen-high", "state": "STOP", "uncached_tok": 4200, "last_ctx": 42000, "hit_pct": 93.24, "source": "swarm_stop"}),
            json!({"schema": "gas-beacon/1.0", "ts": "2026-12-01T15:02:00Z", "lane": "soldier-1", "tier": "tier2-hydrogen", "model": "gemini-4-hydrogen-high", "state": "done", "ctx_tok": 51000, "cache_hit_pct": 94.86, "source": "swarm"}),
        ];
        let parsed = parse_gas_beacons(rows);
        assert_eq!(parsed.len(), 3);
        // Newest first: DONE, STOP, SPAWNED
        assert_eq!(parsed[0]["state"], "DONE");
        assert_eq!(parsed[0]["ctx_tok"], 51000);
        assert_eq!(parsed[0]["cache_hit_pct"], 94.9);
        assert_eq!(parsed[0]["source"], "swarm");

        assert_eq!(parsed[1]["state"], "STOP");
        assert_eq!(parsed[1]["uncached_tok"], 4200);
        assert_eq!(parsed[1]["ctx_tok"], 42000);
        assert_eq!(parsed[1]["cache_hit_pct"], 93.2);
        assert_eq!(parsed[1]["source"], "swarm_stop");

        assert_eq!(parsed[2]["state"], "SPAWNED");
        assert!(parsed[2]["ctx_tok"].is_null());
        assert!(parsed[2]["cache_hit_pct"].is_null());
        assert_eq!(parsed[2]["source"], "swarm");
    }

    #[test]
    fn test_surface_detection_and_ttl_and_atomic_vitals() {
        assert_eq!(detect_surface_from_path(Path::new("/home/lucas/.gemini/antigravity-cli/brain/abc/t.jsonl"), "app"), "cli");
        assert_eq!(detect_surface_from_path(Path::new("/home/lucas/.gemini/antigravity-ide/brain/abc/t.jsonl"), "app"), "ide");
        assert_eq!(detect_surface_from_path(Path::new("/home/lucas/.gemini/antigravity/brain/abc/t.jsonl"), "app"), "ide");
        assert_eq!(detect_surface_from_path(Path::new("/tmp/custom/brain/abc/t.jsonl"), "app"), "app");

        assert_eq!(vitals_ttl_state(0), "warm");
        assert_eq!(vitals_ttl_state(60), "warm");
        assert_eq!(vitals_ttl_state(61), "cooling");
        assert_eq!(vitals_ttl_state(240), "cooling");
        assert_eq!(vitals_ttl_state(241), "expiring");
        assert_eq!(vitals_ttl_state(300), "cold");

        let tmp_dir = env::temp_dir().join(format!("wm_sidecar_test_{}", std::process::id()));
        let vp = tmp_dir.join("vitals.json");
        let _ = fs::remove_dir_all(&tmp_dir);
        let lock = Mutex::new(());
        let sample = json!({"schema": "lakshmi-vitals/1.0", "regime": "nominal", "ctx_tok": 42000});
        maybe_write_vitals_file_at(&vp, &sample, &lock);
        let raw = fs::read_to_string(&vp).expect("vitals.json written");
        let parsed: Value = serde_json::from_str(&raw).expect("valid json");
        assert_eq!(parsed["schema"], "lakshmi-vitals/1.0");
        assert_eq!(parsed["ctx_tok"], 42000);
        let _ = fs::remove_dir_all(&tmp_dir);

        // Verify webmcp manifest registers wm_sidecar_vitals and wm_sidecar_army_status
        let wm = webmcp_manifest();
        let tools = wm["tools"].as_array().unwrap();
        assert!(tools.iter().any(|t| t["name"] == "wm_sidecar_vitals" && t["path"] == "/api/vitals"));
        assert!(tools.iter().any(|t| t["name"] == "wm_sidecar_army_status" && t["path"] == "/api/army"));
    }

    #[test]
    fn test_sidecar_vitals_ttl_gc_preserves_active_fresh_global_and_rate_limits() {
        let dir = env::temp_dir().join(format!("wm_sidecar_gc_test_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        let now = 300_000u64;
        let ttl = 86_400u64;
        let gate = AtomicU64::new(0);

        fs::write(dir.join("vitals.json"), r#"{"ts_epoch":100}"#).unwrap();
        fs::write(dir.join("vitals_active_tab.json"), r#"{"ts_epoch":100,"conv_id":"active_tab"}"#).unwrap();
        fs::write(dir.join("vitals_fresh_tab.json"), format!(r#"{{"ts_epoch":{}}}"#, now - 100)).unwrap();
        fs::write(dir.join("vitals_stale_tab.json"), format!(r#"{{"ts_epoch":{}}}"#, now - ttl - 5)).unwrap();

        let removed = maybe_gc_stale_vitals_with_gate(&dir, Some("active_tab"), now, ttl, &gate);
        assert_eq!(removed, 1);
        assert!(dir.join("vitals.json").is_file());
        assert!(dir.join("vitals_active_tab.json").is_file());
        assert!(dir.join("vitals_fresh_tab.json").is_file());
        assert!(!dir.join("vitals_stale_tab.json").exists());

        // Rate-limited second pass within 300s does not remove newly stale file
        fs::write(dir.join("vitals_stale_2.json"), format!(r#"{{"ts_epoch":{}}}"#, now - ttl - 5)).unwrap();
        assert_eq!(maybe_gc_stale_vitals_with_gate(&dir, Some("active_tab"), now + 50, ttl, &gate), 0);
        assert!(dir.join("vitals_stale_2.json").is_file());

        let _ = fs::remove_dir_all(&dir);
    }
}
