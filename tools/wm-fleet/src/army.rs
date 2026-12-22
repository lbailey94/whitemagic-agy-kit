//! wm-army-daemon (`wm-fleet army`) — Persistent, Self-Organizing Sangha War Room Daemon
//! with Priority Edicts, Sangha Lease Arbitration, Recon-First Qin Merit Dispatch,
//! Instant PIVOT/PAUSE Preemption with Partial-Work Stashing, and Continuous SIM/Gen3 Evolution.

use serde_json::{Map, Value, json};
use std::env;
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant, SystemTime};

static EDICT_SEQ: AtomicU64 = AtomicU64::new(0);

#[derive(Clone, Debug)]
struct ArmyPaths {
    state_dir: PathBuf,
    queue_file: PathBuf,
    control_file: PathBuf,
    state_file: PathBuf,
    stashes_dir: PathBuf,
    receipts_dir: PathBuf,
    crystals_spool: PathBuf,
    sangha_db: PathBuf,
    preflight_brief: PathBuf,
    authority_file: PathBuf,
}

impl ArmyPaths {
    fn from_state_dir(state_dir: PathBuf) -> Self {
        let home = crate::home_dir();
        let crystals_spool = env::var("WM_PENDING_CRYSTALS_LOG")
            .ok()
            .filter(|s| !s.trim().is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(|| home.join(".local/share/whitemagic/pending_crystals.jsonl"));
        let sangha_db = env::var("XDG_STATE_HOME")
            .ok()
            .filter(|s| !s.trim().is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(|| home.join(".local/state"))
            .join("sangha/ide_chat.db");
        let preflight_brief = home.join("SharedWorkspace/PREFLIGHT_BRIEF.md");
        Self {
            queue_file: state_dir.join("army_queue.json"),
            control_file: state_dir.join("army_control.json"),
            state_file: state_dir.join("army_state.json"),
            stashes_dir: state_dir.join("army_stashes"),
            receipts_dir: state_dir.join("army_receipts"),
            authority_file: state_dir.join("authority_grants.json"),
            state_dir,
            crystals_spool,
            sangha_db,
            preflight_brief,
        }
    }

    fn default_paths() -> Self {
        let dir = env::var("WM_ARMY_STATE_DIR")
            .ok()
            .filter(|s| !s.trim().is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(crate::handoff_cache_dir);
        Self::from_state_dir(dir)
    }
}

fn write_json_atomic(path: &Path, val: &Value) -> Result<(), String> {
    if let Some(p) = path.parent() {
        fs::create_dir_all(p).map_err(|e| format!("mkdir {}: {e}", p.display()))?;
    }
    let tmp = path.with_file_name(format!(
        ".{}.tmp.{}.{}",
        path.file_name().and_then(|s| s.to_str()).unwrap_or("army"),
        std::process::id(),
        EDICT_SEQ.fetch_add(1, Ordering::Relaxed)
    ));
    let txt = serde_json::to_string_pretty(val).map_err(|e| e.to_string())?;
    fs::write(&tmp, format!("{txt}\n")).map_err(|e| format!("write {}: {e}", tmp.display()))?;
    fs::rename(&tmp, path).map_err(|e| format!("rename {}: {e}", path.display()))
}

fn read_json_or_default(path: &Path, default: Value) -> Value {
    fs::read_to_string(path)
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or(default)
}

fn current_rss_kb() -> u64 {
    // Linux /proc/self/statm field 2 is resident pages (4 KiB page size on x86_64/arm64)
    if let Ok(s) = fs::read_to_string("/proc/self/statm") {
        if let Some(pages) = s.split_whitespace().nth(1).and_then(|v| v.parse::<u64>().ok()) {
            return pages.saturating_mul(4);
        }
    }
    0
}

fn file_mtime(path: &Path) -> Option<SystemTime> {
    fs::metadata(path).ok()?.modified().ok()
}

fn load_queue(paths: &ArmyPaths) -> Vec<Value> {
    let v = read_json_or_default(&paths.queue_file, json!({"schema":"wm-army-queue/1.0","edicts":[]}));
    v.get("edicts")
        .and_then(|e| e.as_array())
        .cloned()
        .unwrap_or_default()
}

fn save_queue(paths: &ArmyPaths, edicts: &[Value]) -> Result<(), String> {
    write_json_atomic(
        &paths.queue_file,
        &json!({
            "schema": "wm-army-queue/1.0",
            "updated_at": crate::utc_iso_now(),
            "edicts": edicts,
        }),
    )
}

fn load_control(paths: &ArmyPaths) -> Value {
    read_json_or_default(
        &paths.control_file,
        json!({
            "schema": "wm-army-control/1.0",
            "directive": "RUN",
            "seq": 0,
            "target_mission_id": "",
            "reason": "",
            "issued_by": "init",
            "ts": crate::utc_iso_now(),
        }),
    )
}

fn write_control(
    paths: &ArmyPaths,
    directive: &str,
    target_mission_id: &str,
    reason: &str,
    issued_by: &str,
) -> Result<Value, String> {
    let prev = load_control(paths);
    let next_seq = prev.get("seq").and_then(|v| v.as_u64()).unwrap_or(0) + 1;
    let doc = json!({
        "schema": "wm-army-control/1.0",
        "directive": directive.to_ascii_uppercase(),
        "seq": next_seq,
        "target_mission_id": target_mission_id,
        "reason": reason,
        "issued_by": issued_by,
        "ts": crate::utc_iso_now(),
        "ts_epoch": crate::epoch_secs(),
    });
    write_json_atomic(&paths.control_file, &doc)?;
    Ok(doc)
}

fn emit_ganying_best_effort(topic: &str, sutra: &str, msg: &str, cpr: &str) {
    if std::env::var("WM_GANYING_DISABLE").as_deref() == Ok("1") {
        return;
    }
    let (bin_path, use_subcmd) = if let Some(fast) = crate::find_exec("wm-ganying-emit") {
        (fast, false)
    } else if let Some(py) = crate::find_exec("wm-ganying") {
        (py, true)
    } else {
        return;
    };
    let mut cmd = Command::new(bin_path);
    if use_subcmd {
        cmd.arg("emit");
    }
    cmd.args([
        "--topic",
        topic,
        "--src",
        "wm-army",
        "--sutra",
        sutra,
        "--prov",
        "computed",
        "--truncate",
        "--msg",
        msg,
    ]);
    if !cpr.is_empty() {
        cmd.args(["--cpr", cpr]);
    }
    // Reap child in a detached thread so Gan Ying v2 never blocks army ticks
    // and never leaks [wm-ganying-emit] <defunct> zombie processes.
    if let Ok(mut child) = cmd
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
    {
        let _ = std::thread::Builder::new()
            .name("ganying-reaper".into())
            .spawn(move || {
                let _ = child.wait();
            });
    }
}

fn emit_army_beacon(mission_id: &str, state: &str, tier: &str, wall_ms: u64, detail: &str) {
    let rec = json!({
        "schema": "gas-beacon/1.0",
        "ts": crate::utc_iso_now(),
        "ts_epoch": crate::epoch_secs(),
        "run_id": mission_id,
        "lane": format!("army-{mission_id}"),
        "tier": tier,
        "model": tier,
        "state": state,
        "status": state,
        "wall_sec": ((wall_ms as f64 / 1000.0) * 1000.0).round() / 1000.0,
        "detail": detail,
        "uncached_tok": 0,
        "source": "army",
    });
    crate::append_beacon_line(&rec);
    let safe_state: String = state
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || *c == '_' || *c == '-')
        .take(16)
        .collect();
    let topic = if safe_state.is_empty() {
        "army.event".to_string()
    } else {
        format!("army.{safe_state}")
    };
    emit_ganying_best_effort(
        &topic,
        "根",
        &format!("mid={mission_id} tier={tier} ms={wall_ms} {detail}"),
        "",
    );
}

fn spool_gen3_crystal(paths: &ArmyPaths, title: &str, content: &str, tags: &[&str]) {
    if let Some(p) = paths.crystals_spool.parent() {
        let _ = fs::create_dir_all(p);
    }
    let rec = json!({
        "schema": "wm-pending-crystal/1.0",
        "ts": crate::utc_iso_now(),
        "source": "wm-army-daemon",
        "title": title,
        "tags": tags,
        "content": content,
    });
    if let Ok(mut f) = OpenOptions::new()
        .create(true)
        .append(true)
        .open(&paths.crystals_spool)
    {
        let _ = writeln!(f, "{}", serde_json::to_string(&rec).unwrap_or_default());
    }
}

fn log_sim_best_effort(edict: &Value, status: &str, winning_tier: &str, wall_ms: u64, cpr: &str) {
    let Some(sim_bin) = crate::find_exec("wm-sim") else {
        return;
    };
    let mid = edict.get("id").and_then(|v| v.as_str()).unwrap_or("army");
    let title = edict.get("title").and_then(|v| v.as_str()).unwrap_or(mid);
    let arch = edict.get("archetype").and_then(|v| v.as_str()).unwrap_or("code");
    let outcome = if status == "done" { "kept" } else { "reverted" };
    let _ = Command::new(sim_bin)
        .args([
            "log",
            "--domain",
            "army",
            "--group",
            &format!("army-{arch}"),
            "--target",
            title,
            "--outcome",
            outcome,
            "--model",
            winning_tier,
            "--rationale",
            &format!("wm-army-daemon mission {mid} ({arch})"),
            "--predicted",
            "Verified clean completion under Sangha lease and Qin Merit routing",
            "--observed",
            &format!("{cpr} (wall_ms={wall_ms})"),
        ])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status();
}

// ---------------------------------------------------------------------------
// Sangha War Room Bridge (zero-cost idle; invokes sangha_ide_bus only on change)
// ---------------------------------------------------------------------------

fn sangha_bus_available() -> bool {
    Path::new("/home/lucas/SharedWorkspace/sangha_ide_bus.py").is_file()
}

fn run_sangha_py(py_code: &str, envs: &[(&str, &str)]) -> Option<Value> {
    if !sangha_bus_available() {
        return None;
    }
    let mut cmd = Command::new("python3");
    cmd.args(["-c", py_code])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    for &(k, v) in envs {
        cmd.env(k, v);
    }
    let out = cmd.output().ok()?;
    if !out.status.success() {
        return None;
    }
    serde_json::from_slice(&out.stdout).ok()
}

fn sangha_acquire_lease(resource: &str, intent: &str, ttl_s: u64) -> (bool, Option<String>) {
    if resource.trim().is_empty() || !sangha_bus_available() {
        return (true, None);
    }
    let code = r#"
import json, os, sys
sys.path.insert(0, '/home/lucas/SharedWorkspace')
import sangha_ide_bus as bus
res = bus.acquire_lease(
    os.environ['WM_RES'],
    owner_cid='wm-army-daemon',
    owner_alias='wm-army',
    intent=os.environ.get('WM_INTENT', ''),
    ttl_s=int(os.environ.get('WM_TTL', '600')),
)
bus.notify_bridge_sse('lease', res)
print(json.dumps(res))
"#;
    let ttl_str = ttl_s.to_string();
    match run_sangha_py(
        code,
        &[("WM_RES", resource), ("WM_INTENT", intent), ("WM_TTL", &ttl_str)],
    ) {
        Some(v) => {
            let ok = v.get("ok").and_then(|x| x.as_bool()).unwrap_or(true);
            let holder = v
                .get("holder")
                .and_then(|h| h.get("owner_alias"))
                .and_then(|x| x.as_str())
                .map(|s| s.to_string());
            (ok, holder)
        }
        None => (true, None),
    }
}

fn sangha_release_lease(resource: &str) {
    if resource.trim().is_empty() || !sangha_bus_available() {
        return;
    }
    let code = r#"
import json, os, sys
sys.path.insert(0, '/home/lucas/SharedWorkspace')
import sangha_ide_bus as bus
res = bus.release_lease(os.environ['WM_RES'], owner_cid='wm-army-daemon', force=False)
bus.notify_bridge_sse('lease', res)
print(json.dumps(res))
"#;
    let _ = run_sangha_py(code, &[("WM_RES", resource)]);
}

fn sangha_post_update(body: &str, kind: &str, refs: &[String]) {
    if !sangha_bus_available() {
        return;
    }
    let refs_json = serde_json::to_string(refs).unwrap_or_else(|_| "[]".into());
    let code = r#"
import json, os, sys
sys.path.insert(0, '/home/lucas/SharedWorkspace')
import sangha_ide_bus as bus
msg = bus.post_message(
    body=os.environ['WM_BODY'],
    sender_cid='wm-army-daemon',
    sender_alias='wm-army',
    sender_ide='wm-army-daemon',
    target='@all',
    room='war-room',
    kind=os.environ.get('WM_KIND', 'update'),
    refs=json.loads(os.environ.get('WM_REFS', '[]')),
    quiet=True,
    mirror_board=False,
)
bus.notify_bridge_sse('chat', msg)
print(json.dumps({"ok": True, "id": msg.get("id")}))
"#;
    let _ = run_sangha_py(
        code,
        &[("WM_BODY", body), ("WM_KIND", kind), ("WM_REFS", &refs_json)],
    );
}

fn sangha_latest_message_id() -> u64 {
    if !sangha_bus_available() {
        return 0;
    }
    let code = r#"
import json, sys
sys.path.insert(0, '/home/lucas/SharedWorkspace')
import sangha_ide_bus as bus
con = bus.open_db()
try:
    row = con.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()
    print(json.dumps({"max_id": int(row[0]) if row else 0}))
finally:
    con.close()
"#;
    run_sangha_py(code, &[])
        .and_then(|v| v.get("max_id").and_then(|x| x.as_u64()))
        .unwrap_or(0)
}

fn sangha_fetch_war_room_messages(since_id: u64) -> Vec<Value> {
    if !sangha_bus_available() {
        return Vec::new();
    }
    let since_s = since_id.to_string();
    let code = r#"
import json, os, sys
sys.path.insert(0, '/home/lucas/SharedWorkspace')
import sangha_ide_bus as bus
msgs = bus.list_messages(room='all', since_id=int(os.environ['WM_SINCE']), limit=40)
out = [
    m for m in msgs
    if m.get('sender_cid') != 'wm-army-daemon'
    and (
        (m.get('room') or '').lower() == 'war-room'
        or '@army' in (m.get('target') or '').lower()
        or '@wm-army' in (m.get('target') or '').lower()
    )
]
print(json.dumps(out))
"#;
    run_sangha_py(code, &[("WM_SINCE", &since_s)])
        .and_then(|v| v.as_array().cloned())
        .unwrap_or_default()
}

#[derive(Debug, PartialEq, Eq)]
enum ParsedDirective {
    Pivot { target_id: String, reason: String },
    Pause { reason: String },
    Resume,
    Escalate { target_id: String, tier: String, reason: String },
    Enqueue { title: String, priority: i64, repo: String, verify_cmd: String, task: String },
}

fn extract_kv(body: &str, key: &str) -> Option<String> {
    let needle = format!("{key}=");
    let pos = body.find(&needle)?;
    let rest = &body[pos + needle.len()..];
    if let Some(quoted) = rest.strip_prefix('"') {
        let end = quoted.find('"')?;
        return Some(quoted[..end].to_string());
    }
    let end = rest
        .find(|c: char| c.is_whitespace() || c == '|')
        .unwrap_or(rest.len());
    let val = rest[..end].trim();
    if val.is_empty() { None } else { Some(val.to_string()) }
}

fn parse_sangha_directive(body: &str) -> Option<ParsedDirective> {
    let trimmed = body.trim();
    let upper = trimmed.to_ascii_uppercase();
    if upper.starts_with("[PIVOT]") || upper.starts_with("PIVOT:") {
        let rest = trimmed
            .trim_start_matches(|c: char| c != ']' && c != ':')
            .trim_start_matches([']', ':'])
            .trim();
        let target_id = extract_kv(rest, "id")
            .or_else(|| extract_kv(rest, "to"))
            .unwrap_or_default();
        return Some(ParsedDirective::Pivot {
            target_id,
            reason: rest.chars().take(240).collect(),
        });
    }
    if upper.starts_with("[PAUSE]") || upper.starts_with("PAUSE:") {
        let rest = trimmed
            .trim_start_matches(|c: char| c != ']' && c != ':')
            .trim_start_matches([']', ':'])
            .trim();
        return Some(ParsedDirective::Pause {
            reason: rest.chars().take(240).collect(),
        });
    }
    if upper.starts_with("[RESUME]") || upper == "RESUME" {
        return Some(ParsedDirective::Resume);
    }
    if upper.starts_with("[ESCALATE]") || upper.starts_with("ESCALATE:") {
        let rest = trimmed
            .trim_start_matches(|c: char| c != ']' && c != ':')
            .trim_start_matches([']', ':'])
            .trim();
        let target_id = extract_kv(rest, "id").unwrap_or_default();
        let tier = extract_kv(rest, "tier").unwrap_or_else(|| "duel".into());
        return Some(ParsedDirective::Escalate {
            target_id,
            tier,
            reason: rest.chars().take(240).collect(),
        });
    }
    if upper.starts_with("[EDICT]") || upper.starts_with("EDICT:") {
        let rest = trimmed
            .trim_start_matches(|c: char| c != ']' && c != ':')
            .trim_start_matches([']', ':'])
            .trim();
        let priority = extract_kv(rest, "priority")
            .and_then(|s| s.parse::<i64>().ok())
            .unwrap_or(50)
            .clamp(0, 100);
        let repo = extract_kv(rest, "repo").unwrap_or_else(|| ".".into());
        let verify_cmd = extract_kv(rest, "verify").unwrap_or_else(|| "true".into());
        let title = extract_kv(rest, "title").unwrap_or_else(|| "Sangha Edict".into());
        let task = extract_kv(rest, "task").unwrap_or_else(|| rest.to_string());
        if !task.trim().is_empty() {
            return Some(ParsedDirective::Enqueue {
                title,
                priority,
                repo,
                verify_cmd,
                task,
            });
        }
    }
    None
}

// ---------------------------------------------------------------------------
// Queue Selection & Self-Organizing Merit Dispatch
// ---------------------------------------------------------------------------

fn select_next_edict_idx(edicts: &[Value], pivot_target_id: &str) -> Option<usize> {
    let mut best: Option<(usize, i64, i64, String)> = None;
    for (idx, e) in edicts.iter().enumerate() {
        let status = e.get("status").and_then(|v| v.as_str()).unwrap_or("");
        if status != "queued" && status != "stashed" {
            continue;
        }
        let id = e.get("id").and_then(|v| v.as_str()).unwrap_or("");
        let is_pivot_target = if !pivot_target_id.is_empty() && id == pivot_target_id {
            1
        } else {
            0
        };
        let prio = e.get("priority").and_then(|v| v.as_i64()).unwrap_or(50);
        let created = e
            .get("created_at")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        let replace = match &best {
            None => true,
            Some((_, b_piv, b_prio, b_cr)) => {
                (is_pivot_target, prio) > (*b_piv, *b_prio)
                    || ((is_pivot_target, prio) == (*b_piv, *b_prio) && created < *b_cr)
            }
        };
        if replace {
            best = Some((idx, is_pivot_target, prio, created));
        }
    }
    best.map(|(i, _, _, _)| i)
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct DispatchPlan {
    strategy: String,          // "immortal" | "duel" | "scouts"
    escalate_csv: String,      // for immortal
    duel_clones_csv: String,   // for duel
    selected_tier: String,
    merit_note: String,
    /// Quota-arbitrage decision record (Phase 3); `Value::Null` when telemetry absent/stale.
    quota_arbitrage: Value,
}

fn quota_telemetry_path() -> PathBuf {
    if let Ok(p) = env::var("WM_QUOTA_TELEMETRY") {
        if !p.trim().is_empty() {
            return PathBuf::from(p);
        }
    }
    let home = env::var("HOME").unwrap_or_else(|_| "/home/lucas".to_string());
    PathBuf::from(home).join(".local/state/sangha/quota_telemetry.json")
}

fn gemini_quota_floor() -> f64 {
    env::var("WM_GEMINI_QUOTA_FLOOR")
        .ok()
        .and_then(|v| v.trim().parse::<f64>().ok())
        .unwrap_or(25.0)
}

/// $0-overhead read of the quota telemetry cache; ignores files older than the 10 min TTL.
fn read_quota_telemetry(path: &Path) -> Option<Value> {
    let ttl = env::var("WM_QUOTA_TTL_SEC")
        .ok()
        .and_then(|v| v.trim().parse::<u64>().ok())
        .unwrap_or(600);
    let age = SystemTime::now().duration_since(file_mtime(path)?).ok()?.as_secs();
    if age > ttl {
        return None;
    }
    let v: Value = serde_json::from_str(&fs::read_to_string(path).ok()?).ok()?;
    v.get("pools")?;
    Some(v)
}

fn pool_remaining(quota: &Value, pool: &str) -> Option<f64> {
    quota
        .get("pools")?
        .get(pool)?
        .get("remaining_pct")?
        .as_f64()
}

pub(crate) fn no_grok_enabled() -> bool {
    env::var("NO_GROK")
        .ok()
        .map(|v| matches!(v.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes" | "on"))
        .unwrap_or(false)
}

fn is_grok_tier_token(tok: &str) -> bool {
    matches!(
        tok.trim().to_ascii_lowercase().as_str(),
        "tier2-grok" | "grok" | "cursor"
    )
}

fn strip_grok_from_csv(csv: &str, fallback: &str) -> String {
    let kept: Vec<&str> = csv
        .split(',')
        .map(str::trim)
        .filter(|s| !s.is_empty() && !is_grok_tier_token(s))
        .collect();
    if kept.is_empty() {
        fallback.to_string()
    } else {
        kept.join(",")
    }
}

/// Pure arbitrage policy: given the tier chosen by merit routing, decide whether to shift away
/// from gemini-4-hydrogen-* when gemini-4 is under the floor. Never selects grok-4.7-high or Claude.
/// Returns (record, shifted_tier_override).
fn quota_arbitrage_decision(
    primary_tier: &str,
    quota: Option<&Value>,
    floor: f64,
) -> (Value, Option<&'static str>) {
    quota_arbitrage_decision_with_no_grok(primary_tier, quota, floor, no_grok_enabled())
}

fn quota_arbitrage_decision_with_no_grok(
    primary_tier: &str,
    quota: Option<&Value>,
    floor: f64,
    no_grok: bool,
) -> (Value, Option<&'static str>) {
    let Some(q) = quota else {
        return (Value::Null, None);
    };
    let gemini = pool_remaining(q, "gemini-4");
    let grok = pool_remaining(q, "grok-4.7-medium");
    let low = gemini.map(|g| g < floor).unwrap_or(false);
    let applies = primary_tier == "tier2-hydrogen";
    let default_model = match primary_tier {
        "tier2-grok" => {
            if no_grok {
                "gemini-4-hydrogen-high"
            } else {
                "grok-4.7-medium"
            }
        }
        "tier1-local" => "local-shell",
        "tier0-tricameral" => "huginn-s0",
        "tier3-neon" => "gemini-4-neon-high",
        _ => "gemini-4-hydrogen-high",
    };
    let (model, shift): (&str, Option<&'static str>) = if !(low && applies) {
        (default_model, None)
    } else if !no_grok && grok.map(|g| g > 0.0).unwrap_or(true) {
        ("grok-4.7-medium", Some("tier2-grok"))
    } else if no_grok {
        ("local-shell", Some("tier1-local"))
    } else {
        ("gemini-4-hydrogen-medium", None)
    };
    let avoided = if no_grok {
        json!(["grok-4.7-high", "grok-4.7-medium"])
    } else {
        json!(["grok-4.7-high"])
    };
    let rec = json!({
        "schema": "wm-quota-arbitrage/1.0",
        "gemini_remaining_pct": gemini,
        "grok_medium_remaining_pct": if no_grok { Value::Null } else { json!(grok) },
        "no_grok": no_grok,
        "gemini_floor_pct": floor,
        "from_tier": primary_tier,
        "shifted": shift.is_some(),
        "recommended_model": model,
        "avoided_models": avoided,
        "reason": if shift.is_some() {
            if no_grok {
                "gemini-4 below floor; NO_GROK=1 shifted to tier1-local"
            } else {
                "gemini-4 below floor"
            }
        } else if low {
            "gemini-4 below floor; no healthy alternative or tier not hydrogen"
        } else {
            "gemini-4 at/above floor"
        },
    });
    (rec, shift)
}

/// Move hydrogen to the end of a tier CSV (kept as last-resort) and lead with the shifted tier.
fn shift_escalate_csv(csv: &str, lead: &str) -> String {
    let mut out: Vec<&str> = vec![lead];
    for t in csv.split(',').map(|s| s.trim()).filter(|s| !s.is_empty()) {
        if t != lead && t != "tier2-hydrogen" {
            out.push(t);
        }
    }
    out.push("tier2-hydrogen");
    out.join(",")
}

fn choose_dispatch_plan(edict: &Value, vitals: &crate::VitalsSnapshot) -> DispatchPlan {
    choose_dispatch_plan_with_no_grok(edict, vitals, no_grok_enabled())
}

fn choose_dispatch_plan_with_no_grok(
    edict: &Value,
    vitals: &crate::VitalsSnapshot,
    no_grok: bool,
) -> DispatchPlan {
    let mode = edict
        .get("mode")
        .and_then(|v| v.as_str())
        .unwrap_or("auto")
        .trim()
        .to_ascii_lowercase();
    let prio = edict.get("priority").and_then(|v| v.as_i64()).unwrap_or(50);
    let arch = edict
        .get("archetype")
        .and_then(|v| v.as_str())
        .unwrap_or("code");
    let task = edict.get("task").and_then(|v| v.as_str()).unwrap_or("");
    let pref = edict
        .get("preferred_tier")
        .and_then(|v| v.as_str())
        .unwrap_or("auto");
    let has_runner = edict
        .get("runner_cmd")
        .and_then(|v| v.as_str())
        .map(|s| !s.trim().is_empty())
        .unwrap_or(false);
    let strip_grok = no_grok || has_runner;

    let (tri_h, tri_m, _) = crate::probe_tricameral_socks();
    let tri_live = tri_h || tri_m;
    let merit_rows = crate::compute_merit_table_from_paths(
        arch,
        &crate::sim_ledger_path(),
        &crate::agy_telemetry_path(),
        &crate::fleet_beacons_path(),
    );
    let decision = crate::route_with_merit(
        task,
        arch,
        pref,
        &merit_rows,
        vitals,
        false,
        false,
        tri_live,
        80_000,
    )
    .ok();

    let mut primary_tier = decision
        .as_ref()
        .map(|d| d.selected_tier.as_str().to_string())
        .unwrap_or_else(|| {
            if has_runner {
                "tier1-local".into()
            } else if no_grok {
                "tier2-hydrogen".into()
            } else {
                "tier2-grok".into()
            }
        });
    if has_runner && (pref.eq_ignore_ascii_case("auto") || pref.trim().is_empty() || primary_tier == "tier2-grok") {
        primary_tier = "tier1-local".into();
    } else if no_grok && primary_tier == "tier2-grok" {
        primary_tier = "tier2-hydrogen".into();
    }
    let merit_note = decision
        .as_ref()
        .map(|d| format!("qin={}({:.3})", d.qin_rank, d.merit_score))
        .unwrap_or_else(|| "qin=default".into());

    let explicit_escalate = edict
        .get("escalate")
        .and_then(|v| v.as_str())
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty());
    let has_explicit_escalate = explicit_escalate.is_some();
    let default_escalate = if strip_grok {
        if primary_tier == "tier1-local" {
            "tier1-local,tier2-hydrogen"
        } else {
            "tier2-hydrogen,tier1-local"
        }
    } else if primary_tier == "tier1-local" {
        "tier1-local,tier2-grok,tier2-hydrogen"
    } else if primary_tier == "tier2-hydrogen" {
        "tier2-hydrogen,tier2-grok"
    } else {
        "tier2-grok,tier2-hydrogen"
    };
    let escalate_csv = match explicit_escalate {
        Some(csv) if strip_grok => strip_grok_from_csv(&csv, default_escalate),
        Some(csv) => csv,
        None => default_escalate.to_string(),
    };

    let default_duel = if strip_grok {
        "tier2-hydrogen,tier1-local"
    } else {
        "tier2-grok,tier2-hydrogen"
    };
    let duel_clones_csv = edict
        .get("duel_clones")
        .and_then(|v| v.as_str())
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .map(|csv| {
            if strip_grok {
                let had_multi = csv.contains(',');
                let stripped = strip_grok_from_csv(&csv, default_duel);
                if had_multi && !stripped.contains(',') {
                    if stripped == "tier1-local" {
                        "tier1-local,tier2-hydrogen".into()
                    } else {
                        format!("{stripped},tier1-local")
                    }
                } else {
                    stripped
                }
            } else {
                csv
            }
        })
        .unwrap_or_else(|| default_duel.to_string());

    let strategy = match mode.as_str() {
        "scouts" => "scouts".into(),
        "duel" => "duel".into(),
        "immortal" => "immortal".into(),
        _ => {
            if prio >= 90 && !has_runner && duel_clones_csv.contains(',') {
                "duel".into()
            } else {
                "immortal".into()
            }
        }
    };

    let quota = read_quota_telemetry(&quota_telemetry_path());
    let (mut quota_arbitrage, shift) = quota_arbitrage_decision_with_no_grok(
        &primary_tier,
        quota.as_ref(),
        gemini_quota_floor(),
        no_grok,
    );
    let mut escalate_csv = escalate_csv;
    if strategy != "scouts" && !has_runner {
        if let Some(lead) = shift {
            primary_tier = lead.to_string();
            if !has_explicit_escalate {
                escalate_csv = shift_escalate_csv(&escalate_csv, lead);
            }
        }
    } else if !quota_arbitrage.is_null() {
        quota_arbitrage["shifted"] = json!(false);
    }

    let selected_tier = if strategy == "scouts" {
        "tier0-scouts".into()
    } else {
        primary_tier
    };

    DispatchPlan {
        strategy,
        escalate_csv,
        duel_clones_csv,
        selected_tier,
        merit_note,
        quota_arbitrage,
    }
}

fn check_preflight_alerts(brief_path: &Path) -> Value {
    let Ok(txt) = fs::read_to_string(brief_path) else {
        return json!({"present": false, "alerts": []});
    };
    let mut alerts: Vec<String> = Vec::new();
    for line in txt.lines().take(40) {
        let low = line.to_ascii_lowercase();
        if low.contains("down")
            || low.contains("out-of-sync")
            || low.contains("degraded")
            || low.contains("error")
        {
            if !low.contains("0 error") && !low.contains("top failures:") {
                alerts.push(line.trim().chars().take(160).collect());
            }
        }
    }
    json!({"present": true, "alerts": alerts})
}

fn compute_queue_counts(edicts: &[Value]) -> Value {
    let mut queued = 0usize;
    let mut running = 0usize;
    let mut stashed = 0usize;
    let mut done = 0usize;
    let mut failed = 0usize;
    for e in edicts {
        match e.get("status").and_then(|v| v.as_str()).unwrap_or("") {
            "queued" => queued += 1,
            "running" => running += 1,
            "stashed" => stashed += 1,
            "done" => done += 1,
            "failed" => failed += 1,
            _ => {}
        }
    }
    json!({
        "total": edicts.len(),
        "queued": queued,
        "running": running,
        "stashed": stashed,
        "done": done,
        "failed": failed,
    })
}

fn update_army_state(
    paths: &ArmyPaths,
    daemon_status: &str,
    active_mission: Value,
    edicts: &[Value],
    control: &Value,
    pivots_completed: u64,
    sangha_cursor: u64,
    last_receipt: Value,
    alerts: Value,
) {
    let quota = read_quota_telemetry(&quota_telemetry_path());
    let (quota_arbitrage, _) =
        quota_arbitrage_decision("tier2-hydrogen", quota.as_ref(), gemini_quota_floor());
    let st = json!({
        "schema": "wm-army-state/1.0",
        "ts": crate::utc_iso_now(),
        "ts_epoch": crate::epoch_secs(),
        "pid": std::process::id(),
        "rss_kb": current_rss_kb(),
        "status": daemon_status,
        "directive": control.get("directive").and_then(|v| v.as_str()).unwrap_or("RUN"),
        "control_seq": control.get("seq").and_then(|v| v.as_u64()).unwrap_or(0),
        "sangha_cursor": sangha_cursor,
        "active_mission": active_mission,
        "queue": compute_queue_counts(edicts),
        "pivots_completed": pivots_completed,
        "last_receipt": last_receipt,
        "external_alerts": alerts,
        "quota_arbitrage": quota_arbitrage,
    });
    let _ = write_json_atomic(&paths.state_file, &st);
}

fn is_untrusted_external_repo(repo: &str) -> bool {
    let raw = repo.trim();
    if raw.is_empty() || raw == "." {
        return false;
    }
    if raw.starts_with("http://") || raw.starts_with("https://") || raw.starts_with("git@") {
        return true;
    }
    let canon = fs::canonicalize(raw).unwrap_or_else(|_| PathBuf::from(raw));
    let home = env::var("HOME").unwrap_or_else(|_| "/home/lucas".to_string());
    let trusted_roots = [
        PathBuf::from(&home).join("Desktop/front burner/repos"),
        PathBuf::from(&home).join("SharedWorkspace"),
        PathBuf::from(&home).join("Desktop/whitemagic"),
    ];
    for root in &trusted_roots {
        let rc = fs::canonicalize(root).unwrap_or_else(|_| root.clone());
        if canon.starts_with(&rc) {
            return false;
        }
    }
    true
}

fn make_edict(
    id: Option<String>,
    title: String,
    task: String,
    verify_cmd: String,
    repo: String,
    priority: i64,
    resource: String,
    mode: String,
    archetype: String,
    escalate: String,
    duel_clones: String,
    confined: bool,
    max_attempts: usize,
    timeout_sec: u64,
    runner_cmd: Option<String>,
    source: &str,
) -> Value {
    let ts_epoch = crate::epoch_secs();
    let seq = EDICT_SEQ.fetch_add(1, Ordering::Relaxed);
    let eid = id.unwrap_or_else(|| format!("ed-{ts_epoch}-{}-{seq}", std::process::id()));
    let now = crate::utc_iso_now();
    let res = if resource.trim().is_empty() {
        let base = Path::new(&repo)
            .file_name()
            .and_then(|s| s.to_str())
            .unwrap_or("workspace");
        format!("repo:{base}")
    } else {
        resource
    };
    json!({
        "schema": "wm-army-edict/1.0",
        "id": eid,
        "priority": priority.clamp(0, 100),
        "title": title,
        "task": task,
        "verify_cmd": verify_cmd,
        "repo": repo,
        "resource": res,
        "mode": mode,
        "archetype": archetype,
        "preferred_tier": "auto",
        "escalate": escalate,
        "duel_clones": duel_clones,
        "confined": confined,
        "isolation": if confined { "bwrap" } else { "none" },
        "isolation_explicit": false,
        "egress_allow": json!([]),
        "max_attempts": max_attempts.clamp(1, 10),
        "timeout_sec": timeout_sec.max(5),
        "runner_cmd": runner_cmd,
        "status": "queued",
        "source": source,
        "created_at": now,
        "updated_at": now,
        "attempts_used": 0,
        "winning_tier": Value::Null,
        "stash_patch": Value::Null,
        "stash_receipt": Value::Null,
        "cpr_receipt": Value::Null,
        "mandala_cpr_bundle": Value::Null,
    })
}

fn ingest_sangha_messages(
    paths: &ArmyPaths,
    edicts: &mut Vec<Value>,
    sangha_cursor: &mut u64,
    last_db_mtime: &mut Option<SystemTime>,
    use_sangha: bool,
) -> usize {
    if !use_sangha {
        return 0;
    }
    let mtime = file_mtime(&paths.sangha_db);
    if mtime.is_none() || mtime == *last_db_mtime {
        return 0;
    }
    *last_db_mtime = mtime;
    let msgs = sangha_fetch_war_room_messages(*sangha_cursor);
    let mut handled = 0usize;
    for m in msgs {
        let mid = m.get("id").and_then(|v| v.as_u64()).unwrap_or(0);
        if mid > *sangha_cursor {
            *sangha_cursor = mid;
        }
        let body = m.get("body").and_then(|v| v.as_str()).unwrap_or("");
        let sender = m
            .get("sender_alias")
            .and_then(|v| v.as_str())
            .unwrap_or("sangha");
        let Some(dir) = parse_sangha_directive(body) else {
            continue;
        };
        let auth_table = crate::containment::AuthorityTable::load_or_default(&paths.authority_file);
        let (req_cap, req_res): (&str, Option<&str>) = match &dir {
            ParsedDirective::Pivot { .. } => ("pivot", None),
            ParsedDirective::Pause { .. } => ("pause", None),
            ParsedDirective::Resume => ("resume", None),
            ParsedDirective::Escalate { .. } => ("escalate", None),
            ParsedDirective::Enqueue { repo, .. } => ("enqueue", Some(repo.as_str())),
        };
        if let Err(deny_reason) = auth_table.authorize(sender, req_cap, req_res, crate::epoch_secs()) {
            emit_army_beacon(sender, "ARMY_AUTH_DENY", "authority", 1, &deny_reason);
            continue;
        }
        handled += 1;
        match dir {
            ParsedDirective::Pivot { target_id, reason } => {
                if !target_id.is_empty() {
                    for e in edicts.iter_mut() {
                        if e.get("id").and_then(|v| v.as_str()) == Some(target_id.as_str()) {
                            e["priority"] = json!(100);
                            e["updated_at"] = json!(crate::utc_iso_now());
                        }
                    }
                }
                let _ = write_control(paths, "PIVOT", &target_id, &reason, sender);
                emit_army_beacon(&target_id, "ARMY_PIVOT", "army", 0, &reason);
            }
            ParsedDirective::Pause { reason } => {
                let _ = write_control(paths, "PAUSE", "", &reason, sender);
            }
            ParsedDirective::Resume => {
                let _ = write_control(paths, "RUN", "", "resumed via Sangha", sender);
            }
            ParsedDirective::Escalate {
                target_id,
                tier,
                reason,
            } => {
                for e in edicts.iter_mut() {
                    if e.get("id").and_then(|v| v.as_str()) == Some(target_id.as_str()) {
                        e["priority"] = json!(95);
                        if tier == "duel" {
                            e["mode"] = json!("duel");
                        } else {
                            e["preferred_tier"] = json!(tier);
                        }
                        e["updated_at"] = json!(crate::utc_iso_now());
                    }
                }
                let _ = write_control(paths, "ESCALATE", &target_id, &reason, sender);
            }
            ParsedDirective::Enqueue {
                title,
                priority,
                repo,
                verify_cmd,
                task,
            } => {
                let ed = make_edict(
                    None,
                    title,
                    task,
                    verify_cmd,
                    repo,
                    priority,
                    String::new(),
                    "auto".into(),
                    "code".into(),
                    String::new(),
                    String::new(),
                    true,
                    4,
                    120,
                    None,
                    "sangha",
                );
                edicts.push(ed);
            }
        }
    }
    if handled > 0 {
        let _ = save_queue(paths, edicts);
    }
    handled
}

fn execute_one_tick(
    paths: &ArmyPaths,
    use_sangha: bool,
    log_sim: bool,
    sangha_cursor: &mut u64,
    last_db_mtime: &mut Option<SystemTime>,
    pivots_completed: &mut u64,
) -> Value {
    let mut edicts = load_queue(paths);
    let ingested = ingest_sangha_messages(paths, &mut edicts, sangha_cursor, last_db_mtime, use_sangha);
    let control = load_control(paths);
    let directive = control
        .get("directive")
        .and_then(|v| v.as_str())
        .unwrap_or("RUN")
        .to_ascii_uppercase();
    let pivot_target = control
        .get("target_mission_id")
        .and_then(|v| v.as_str())
        .unwrap_or("");
    let alerts = check_preflight_alerts(&paths.preflight_brief);

    if directive == "PAUSE" {
        update_army_state(
            paths,
            "paused",
            Value::Null,
            &edicts,
            &control,
            *pivots_completed,
            *sangha_cursor,
            Value::Null,
            alerts,
        );
        return json!({"ok": true, "action": "paused", "ingested": ingested});
    }

    // Pick highest-priority uncontested Edict (skipping any resource held by another agent)
    let mut chosen_idx: Option<usize> = None;
    let mut skipped_leases: Vec<Value> = Vec::new();
    let mut tried: Vec<usize> = Vec::new();
    loop {
        let mut temp_edicts = edicts.clone();
        for &ti in &tried {
            temp_edicts[ti]["status"] = json!("_skip");
        }
        let Some(idx) = select_next_edict_idx(&temp_edicts, pivot_target) else {
            break;
        };
        tried.push(idx);
        let res_key = edicts[idx]
            .get("resource")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        let title = edicts[idx]
            .get("title")
            .and_then(|v| v.as_str())
            .unwrap_or("edict")
            .to_string();
        let eid = edicts[idx]
            .get("id")
            .and_then(|v| v.as_str())
            .unwrap_or("ed")
            .to_string();
        if use_sangha {
            let (acquired, holder) =
                sangha_acquire_lease(&res_key, &format!("Edict {eid}: {title}"), 600);
            if !acquired {
                skipped_leases.push(json!({"edict_id": eid, "resource": res_key, "holder": holder}));
                continue;
            }
        }
        chosen_idx = Some(idx);
        break;
    }

    let Some(idx) = chosen_idx else {
        update_army_state(
            paths,
            "idle",
            Value::Null,
            &edicts,
            &control,
            *pivots_completed,
            *sangha_cursor,
            Value::Null,
            alerts,
        );
        return json!({
            "ok": true,
            "action": "idle",
            "ingested": ingested,
            "skipped_leases": skipped_leases,
            "queue": compute_queue_counts(&edicts),
        });
    };

    let eid = edicts[idx]["id"].as_str().unwrap_or("ed").to_string();
    let title = edicts[idx]["title"].as_str().unwrap_or("edict").to_string();
    let task = edicts[idx]["task"].as_str().unwrap_or("").to_string();
    let verify_cmd = edicts[idx]["verify_cmd"].as_str().unwrap_or("true").to_string();
    let repo = edicts[idx]["repo"].as_str().unwrap_or(".").to_string();
    let resource = edicts[idx]["resource"].as_str().unwrap_or("").to_string();
    let confined = edicts[idx]["confined"].as_bool().unwrap_or(true);
    let isolation_explicit = edicts[idx]
        .get("isolation_explicit")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    let mut isolation_str = edicts[idx]
        .get("isolation")
        .and_then(|v| v.as_str())
        .map(|s| s.to_string())
        .unwrap_or_else(|| if confined { "wm-sandbox".into() } else { "none".into() });
    if !isolation_explicit {
        if let Ok(forced) = env::var("WM_ARMY_DEFAULT_ISOLATION") {
            let trimmed = forced.trim();
            if matches!(trimmed, "none" | "bwrap" | "wm-sandbox" | "kvm") {
                isolation_str = trimmed.to_string();
            }
        }
        if is_untrusted_external_repo(&repo) {
            let untrusted_iso = env::var("WM_ARMY_UNTRUSTED_ISOLATION")
                .unwrap_or_else(|_| {
                    if Path::new("/dev/kvm").exists() {
                        "kvm".to_string()
                    } else {
                        "wm-sandbox".to_string()
                    }
                });
            let trimmed = untrusted_iso.trim();
            if matches!(trimmed, "none" | "bwrap" | "wm-sandbox" | "kvm") && isolation_str != "kvm" {
                isolation_str = trimmed.to_string();
            }
        }
    }
    edicts[idx]["isolation"] = json!(isolation_str);
    let egress_allow: Vec<String> = edicts[idx]
        .get("egress_allow")
        .and_then(|v| v.as_array())
        .map(|arr| {
            arr.iter()
                .filter_map(|x| x.as_str().map(|s| s.trim().to_string()))
                .filter(|s| !s.is_empty())
                .collect()
        })
        .unwrap_or_default();
    let max_attempts = edicts[idx]["max_attempts"].as_u64().unwrap_or(4) as usize;
    let timeout_sec = edicts[idx]["timeout_sec"].as_u64().unwrap_or(120);
    let runner_cmd = edicts[idx]
        .get("runner_cmd")
        .and_then(|v| v.as_str())
        .map(|s| s.to_string())
        .filter(|s| !s.trim().is_empty());
    let resume_patch = edicts[idx]
        .get("stash_patch")
        .and_then(|v| v.as_str())
        .map(|s| s.to_string())
        .filter(|s| !s.trim().is_empty() && Path::new(s).is_file());

    // Mark running & persist
    edicts[idx]["status"] = json!("running");
    edicts[idx]["updated_at"] = json!(crate::utc_iso_now());
    let _ = save_queue(paths, &edicts);

    // Step 1: Recon first (28ms $0 scouts!)
    let t0 = Instant::now();
    let recon_map = paths.state_dir.join(format!("army_recon_{eid}.md"));
    let exe_bin = env::current_exe()
        .ok()
        .filter(|p| p.is_file() && !p.to_string_lossy().ends_with(" (deleted)"))
        .or_else(|| crate::find_exec("wm-fleet"))
        .unwrap_or_else(|| PathBuf::from("wm-fleet"));
    let _ = Command::new(&exe_bin)
        .args([
            "scouts",
            "--repo",
            &repo,
            "--out",
            &recon_map.to_string_lossy(),
        ])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status();
    let recon_ms = t0.elapsed().as_millis() as u64;

    // Step 1b: Fail-closed Kekkai-Trinity shell pre-screen when isolation == kvm
    let mut kekkai_prescreen_receipt: Option<String> = None;
    if isolation_str == "kvm" {
        let kv = crate::containment::kekkai_trinity_screen_shell(&verify_cmd, None, true);
        if kv.veto {
            edicts = load_queue(paths);
            if let Some(cur) = edicts.iter_mut().find(|e| e.get("id").and_then(|v| v.as_str()) == Some(eid.as_str())) {
                cur["status"] = json!("vetoed");
                cur["updated_at"] = json!(crate::utc_iso_now());
                cur["kekkai_trinity"] = kv.to_json();
            }
            let _ = save_queue(paths, &edicts);
            if use_sangha {
                sangha_release_lease(&resource);
            }
            emit_army_beacon(&eid, "ARMY_KEKKAI_VETO", "kekkai-trinity", 126, &kv.reason);
            return json!({"ok": false, "action": "vetoed", "edict_id": eid, "kekkai_trinity": kv.to_json()});
        }
        kekkai_prescreen_receipt = kv
            .receipt_sha256
            .clone()
            .filter(|s| !s.trim().is_empty())
            .or_else(|| Some("kekkai-allow-verified".into()));
    }

    // Step 2: Self-organizing Qin Merit dispatch
    let env_conv = crate::resolve_env_conv_id();
    let vitals = crate::read_vitals_for_conv(env_conv.as_deref());
    let plan = choose_dispatch_plan(&edicts[idx], &vitals);

    update_army_state(
        paths,
        "executing",
        json!({
            "id": eid,
            "title": title,
            "strategy": plan.strategy,
            "tier": plan.selected_tier,
            "merit": plan.merit_note,
            "quota_arbitrage": plan.quota_arbitrage,
            "resource": resource,
            "recon_ms": recon_ms,
        }),
        &edicts,
        &control,
        *pivots_completed,
        *sangha_cursor,
        Value::Null,
        alerts.clone(),
    );

    // Step 3: Spawn Sangha PIVOT watcher thread while worker executes
    let stop_watch = Arc::new(AtomicBool::new(false));
    let watch_handle = if use_sangha {
        let sw = Arc::clone(&stop_watch);
        let p_clone = paths.clone();
        let mut cur = *sangha_cursor;
        let mut last_mt = *last_db_mtime;
        Some(thread::spawn(move || {
            while !sw.load(Ordering::Relaxed) {
                thread::sleep(Duration::from_millis(500));
                let mt = file_mtime(&p_clone.sangha_db);
                if mt.is_some() && mt != last_mt {
                    last_mt = mt;
                    let mut dummy = load_queue(&p_clone);
                    let _ = ingest_sangha_messages(&p_clone, &mut dummy, &mut cur, &mut last_mt, true);
                }
            }
            (cur, last_mt)
        }))
    } else {
        None
    };

    // Step 4: Execute selected primitive (immortal | duel | scouts)
    let _ = fs::create_dir_all(&paths.receipts_dir);
    let _ = fs::create_dir_all(&paths.stashes_dir);
    let out_patch = paths.receipts_dir.join(format!("{eid}.patch"));
    let mandala_cpr_path = paths.receipts_dir.join(format!("{eid}.mandala-cpr.json"));
    let egress_csv = egress_allow.join(",");
    let exec_t0 = Instant::now();
    let mut args: Vec<String> = Vec::new();
    match plan.strategy.as_str() {
        "scouts" => {
            args.extend([
                "scouts".into(),
                "--repo".into(),
                repo.clone(),
                "--json".into(),
            ]);
        }
        "duel" => {
            args.extend([
                "duel".into(),
                "--repo".into(),
                repo.clone(),
                "--task".into(),
                task.clone(),
                "--verify-cmd".into(),
                verify_cmd.clone(),
                "--clones".into(),
                plan.duel_clones_csv.clone(),
                "--timeout".into(),
                timeout_sec.to_string(),
                "--out-patch".into(),
                out_patch.to_string_lossy().into_owned(),
                "--edict-id".into(),
                eid.clone(),
                "--json".into(),
            ]);
            if isolation_str != "none" {
                args.push("--isolation".into());
                args.push(isolation_str.clone());
            }
            if isolation_str == "kvm" {
                args.push("--cpr-receipt".into());
                args.push(mandala_cpr_path.to_string_lossy().into_owned());
                if !egress_csv.is_empty() {
                    args.push("--egress-allow".into());
                    args.push(egress_csv.clone());
                }
            }
            if let Some(ref rc) = runner_cmd {
                args.push("--runner-cmd".into());
                args.push(rc.clone());
            }
        }
        _ => {
            args.extend([
                "immortal".into(),
                "--repo".into(),
                repo.clone(),
                "--task".into(),
                task.clone(),
                "--verify-cmd".into(),
                verify_cmd.clone(),
                "--max-attempts".into(),
                max_attempts.to_string(),
                "--escalate".into(),
                plan.escalate_csv.clone(),
                "--timeout".into(),
                timeout_sec.to_string(),
                "--signal-file".into(),
                paths.control_file.to_string_lossy().into_owned(),
                "--stash-dir".into(),
                paths.stashes_dir.to_string_lossy().into_owned(),
                "--mission-id".into(),
                eid.clone(),
                "--edict-id".into(),
                eid.clone(),
                "--out-patch".into(),
                out_patch.to_string_lossy().into_owned(),
                "--json".into(),
            ]);
            if isolation_str != "none" {
                args.push("--isolation".into());
                args.push(isolation_str.clone());
            }
            if isolation_str == "kvm" {
                args.push("--cpr-receipt".into());
                args.push(mandala_cpr_path.to_string_lossy().into_owned());
                if !egress_csv.is_empty() {
                    args.push("--egress-allow".into());
                    args.push(egress_csv.clone());
                }
            }
            if let Some(ref rc) = runner_cmd {
                args.push("--runner-cmd".into());
                args.push(rc.clone());
            }
            if let Some(ref rp) = resume_patch {
                args.push("--resume-patch".into());
                args.push(rp.clone());
            }
        }
    }

    let mut child_cmd = Command::new(&exe_bin);
    child_cmd.args(&args).stdin(Stdio::null());
    if plan.strategy.as_str() != "scouts" {
        child_cmd.env("WM_EDICT_ID", &eid);
    }
    if isolation_str == "kvm" {
        if let Some(ref receipt) = kekkai_prescreen_receipt {
            child_cmd
                .env("WM_KEKKAI_PRESCREEN_CMD_SHA256", crate::sha256_hex(verify_cmd.as_bytes()))
                .env("WM_KEKKAI_PRESCREEN_RECEIPT", receipt)
                .env("WM_KEKKAI_PRESCREEN_PPID", std::process::id().to_string());
        }
    }
    let child_out = child_cmd.output();
    stop_watch.store(true, Ordering::Relaxed);
    if let Some(h) = watch_handle {
        if let Ok((new_cur, new_mt)) = h.join() {
            *sangha_cursor = new_cur;
            *last_db_mtime = new_mt;
        }
    }
    let exec_ms = exec_t0.elapsed().as_millis() as u64;

    let (exit_code, child_json) = match child_out {
        Ok(o) => {
            let ec = o.status.code().unwrap_or(1);
            let txt = String::from_utf8_lossy(&o.stdout).trim().to_string();
            let parsed = serde_json::from_str::<Value>(&txt).unwrap_or_else(|_| json!({"raw": txt}));
            (ec, parsed)
        }
        Err(e) => (127, json!({"error": format!("exec failed: {e}")})),
    };

    // Reload queue so any concurrent CLI/Sangha enqueues during execution are preserved!
    edicts = load_queue(paths);
    let cur_idx = edicts
        .iter()
        .position(|e| e.get("id").and_then(|v| v.as_str()) == Some(eid.as_str()))
        .unwrap_or(idx.min(edicts.len().saturating_sub(1)));

    let final_status = if exit_code == crate::immortal::EXIT_PREEMPTED {
        *pivots_completed += 1;
        "stashed"
    } else if exit_code == 0 {
        "done"
    } else {
        "failed"
    };

    let winning_tier = child_json
        .get("winning_tier")
        .or_else(|| child_json.get("winner").and_then(|w| w.get("tier")))
        .and_then(|v| v.as_str())
        .unwrap_or(&plan.selected_tier)
        .to_string();
    let attempts_used = child_json
        .get("attempts_used")
        .and_then(|v| v.as_u64())
        .unwrap_or(1);
    let stash_patch = child_json
        .get("stash_patch")
        .and_then(|v| v.as_str())
        .map(|s| s.to_string());
    let stash_receipt = child_json
        .get("stash_receipt")
        .and_then(|v| v.as_str())
        .map(|s| s.to_string());

    let mut receipt_core = Map::new();
    receipt_core.insert("schema".into(), json!("wm-army-receipt/1.0"));
    receipt_core.insert("ts".into(), json!(crate::utc_iso_now()));
    receipt_core.insert("ts_epoch".into(), json!(crate::epoch_secs()));
    receipt_core.insert("mission_id".into(), json!(eid));
    receipt_core.insert("title".into(), json!(title));
    receipt_core.insert("status".into(), json!(final_status));
    receipt_core.insert("strategy".into(), json!(plan.strategy));
    receipt_core.insert("winning_tier".into(), json!(winning_tier));
    receipt_core.insert("merit_note".into(), json!(plan.merit_note));
    receipt_core.insert("quota_arbitrage".into(), plan.quota_arbitrage.clone());
    receipt_core.insert("recon_ms".into(), json!(recon_ms));
    receipt_core.insert("exec_ms".into(), json!(exec_ms));
    receipt_core.insert("exit_code".into(), json!(exit_code));
    receipt_core.insert("stash_patch".into(), json!(stash_patch));
    receipt_core.insert("stash_receipt".into(), json!(stash_receipt));
    receipt_core.insert(
        "patch_path".into(),
        if final_status == "done" && out_patch.is_file() {
            json!(out_patch.to_string_lossy().into_owned())
        } else {
            Value::Null
        },
    );
    let mandala_bundle_saved = if mandala_cpr_path.is_file() {
        Some(mandala_cpr_path.to_string_lossy().into_owned())
    } else {
        None
    };
    receipt_core.insert("isolation".into(), json!(isolation_str));
    receipt_core.insert("egress_allow".into(), json!(egress_allow));
    receipt_core.insert("mandala_cpr_bundle".into(), json!(mandala_bundle_saved));
    let canon = crate::canonical_json(&Value::Object(receipt_core.clone()));
    let receipt_sha = crate::sha256_hex(canon.as_bytes());
    let short_sha: String = receipt_sha.chars().take(12).collect();
    let cpr = format!(
        "army mission={eid} status={final_status} strategy={} tier={winning_tier} recon_ms={recon_ms} exec_ms={exec_ms} sha256={short_sha}",
        plan.strategy
    );
    receipt_core.insert("receipt_sha256".into(), json!(receipt_sha));
    receipt_core.insert("cpr_pointer".into(), json!(cpr));
    let receipt_val = Value::Object(receipt_core);

    let receipt_path = paths.receipts_dir.join(format!("{eid}.receipt.json"));
    let _ = write_json_atomic(&receipt_path, &receipt_val);

    if cur_idx < edicts.len() {
        edicts[cur_idx]["status"] = json!(final_status);
        edicts[cur_idx]["updated_at"] = json!(crate::utc_iso_now());
        edicts[cur_idx]["attempts_used"] = json!(attempts_used);
        edicts[cur_idx]["winning_tier"] = json!(winning_tier);
        edicts[cur_idx]["cpr_receipt"] = json!(receipt_path.to_string_lossy().into_owned());
        if let Some(ref mb) = mandala_bundle_saved {
            edicts[cur_idx]["mandala_cpr_bundle"] = json!(mb);
        }
        if let Some(ref sp) = stash_patch {
            edicts[cur_idx]["stash_patch"] = json!(sp);
        }
        if let Some(ref sr) = stash_receipt {
            edicts[cur_idx]["stash_receipt"] = json!(sr);
        }
        let _ = save_queue(paths, &edicts);
    }

    // Emit gas-beacon/1.0 + Gen3 crystal spool + SIM + Sangha update + release lease
    let beacon_state = match final_status {
        "done" => "ARMY_DONE",
        "stashed" => "ARMY_PREEMPTED",
        _ => "ARMY_FAIL",
    };
    emit_army_beacon(&eid, beacon_state, &winning_tier, exec_ms, &cpr);
    spool_gen3_crystal(
        paths,
        &format!("Army Edict {eid} ({final_status}): {title}"),
        &format!("{cpr}\nreceipt={}\nstash_patch={:?}", receipt_path.display(), stash_patch),
        &["wm-army", final_status, &plan.strategy],
    );

    if log_sim && final_status != "stashed" {
        log_sim_best_effort(&edicts[cur_idx], final_status, &winning_tier, exec_ms, &cpr);
    }

    if use_sangha {
        let mut refs = vec![format!("file://{}", receipt_path.display())];
        if let Some(ref sp) = stash_patch {
            refs.push(format!("file://{sp}"));
        }
        sangha_post_update(&cpr, "update", &refs);
        sangha_release_lease(&resource);
    }

    // If we just preempted cleanly on a PIVOT directive, reset directive -> RUN so the very next tick launches the new P0 target!
    let cur_ctrl = load_control(paths);
    if final_status == "stashed"
        && cur_ctrl.get("directive").and_then(|v| v.as_str()) == Some("PIVOT")
    {
        let tgt = cur_ctrl
            .get("target_mission_id")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        let _ = write_control(
            paths,
            "RUN",
            &tgt,
            &format!("pivot completed from {eid}; dispatching target"),
            "wm-army-daemon",
        );
    }

    let final_ctrl = load_control(paths);
    update_army_state(
        paths,
        "idle",
        Value::Null,
        &edicts,
        &final_ctrl,
        *pivots_completed,
        *sangha_cursor,
        receipt_val.clone(),
        alerts,
    );

    json!({
        "ok": final_status == "done" || final_status == "stashed",
        "action": final_status,
        "ingested": ingested,
        "receipt": receipt_val,
        "queue": compute_queue_counts(&edicts),
    })
}

fn print_army_help() {
    println!(
        "wm-army-daemon / wm-fleet army — Persistent Sangha War Room Daemon with Instant PIVOT Preemption\n\n\
         USAGE:\n\
           wm-fleet army status   [--state-dir DIR] [--json]\n\
           wm-fleet army list     [--state-dir DIR] [--json]\n\
           wm-fleet army stashes  [--state-dir DIR] [--json]\n\
           wm-fleet army enqueue  --title TEXT --task TEXT --verify-cmd CMD [--repo DIR] [--priority 0..100]\n\
                                  [--resource KEY] [--mode auto|immortal|duel|scouts] [--archetype ARCH]\n\
                                  [--escalate CSV] [--clones CSV] [--max-attempts N] [--timeout SEC]\n\
                                  [--runner-cmd CMD] [--isolation none|bwrap|kvm] [--egress-allow CSV] [--no-confined] [--id ID] [--post-sangha] [--state-dir DIR] [--json]\n\
           wm-fleet army pivot    --reason TEXT [--to EDICT_ID] [--title TEXT --task TEXT --verify-cmd CMD --repo DIR]\n\
                                  [--post-sangha] [--state-dir DIR] [--json]\n\
           wm-fleet army pause    [--reason TEXT] [--state-dir DIR] [--json]\n\
           wm-fleet army resume   [--state-dir DIR] [--json]\n\
           wm-fleet army escalate --id EDICT_ID [--tier duel|tier2-hydrogen|tier3-neon] [--reason TEXT] [--state-dir DIR] [--json]\n\
           wm-fleet army authority list | grant --principal NAME [--caps CSV] [--scopes CSV] [--ttl-s N] | revoke --principal NAME\n\
           wm-fleet army tick     [--state-dir DIR] [--no-sangha] [--no-sim] [--json]\n\
           wm-fleet army daemon   [--poll-ms 3000] [--max-ticks N] [--state-dir DIR] [--no-sangha] [--no-sim] [--json]"
    );
}

pub fn run_army(args: &[String]) -> i32 {
    if args.is_empty() || matches!(args[0].as_str(), "-h" | "--help" | "help") {
        print_army_help();
        return 0;
    }
    let sub = args[0].as_str();
    let rest = &args[1..];

    let mut state_dir_override: Option<PathBuf> = None;
    let mut as_json = false;
    let mut i = 0usize;
    while i < rest.len() {
        if rest[i] == "--state-dir" && i + 1 < rest.len() {
            state_dir_override = Some(PathBuf::from(&rest[i + 1]));
            i += 2;
            continue;
        }
        if rest[i] == "--json" {
            as_json = true;
        }
        i += 1;
    }
    let paths = state_dir_override
        .map(ArmyPaths::from_state_dir)
        .unwrap_or_else(ArmyPaths::default_paths);

    match sub {
        "status" => {
            let edicts = load_queue(&paths);
            let ctrl = load_control(&paths);
            let st = read_json_or_default(&paths.state_file, Value::Null);
            let alerts = check_preflight_alerts(&paths.preflight_brief);
            let quota = read_quota_telemetry(&quota_telemetry_path());
            let (quota_arbitrage, _) =
                quota_arbitrage_decision("tier2-hydrogen", quota.as_ref(), gemini_quota_floor());
            let out = json!({
                "ok": true,
                "state_dir": paths.state_dir.to_string_lossy(),
                "control": ctrl,
                "queue": compute_queue_counts(&edicts),
                "daemon_state": st,
                "external_alerts": alerts,
                "quota_arbitrage": quota_arbitrage,
                "sangha_available": sangha_bus_available(),
            });
            if as_json {
                println!("{}", serde_json::to_string_pretty(&out).unwrap_or_default());
            } else {
                println!(
                    "wm-army-daemon | directive={} seq={} | queue={} (queued={} stashed={} done={} failed={}) | sangha={}",
                    ctrl["directive"].as_str().unwrap_or("RUN"),
                    ctrl["seq"].as_u64().unwrap_or(0),
                    edicts.len(),
                    out["queue"]["queued"].as_u64().unwrap_or(0),
                    out["queue"]["stashed"].as_u64().unwrap_or(0),
                    out["queue"]["done"].as_u64().unwrap_or(0),
                    out["queue"]["failed"].as_u64().unwrap_or(0),
                    sangha_bus_available(),
                );
            }
            0
        }
        "list" => {
            let edicts = load_queue(&paths);
            if as_json {
                println!(
                    "{}",
                    serde_json::to_string_pretty(&json!({"ok": true, "edicts": edicts}))
                        .unwrap_or_default()
                );
            } else if edicts.is_empty() {
                println!("No Edicts in War Room queue.");
            } else {
                for e in &edicts {
                    println!(
                        "[P{:>3}] {:<8} {} | {} | mode={} res={}",
                        e["priority"].as_i64().unwrap_or(50),
                        e["status"].as_str().unwrap_or("?"),
                        e["id"].as_str().unwrap_or("?"),
                        e["title"].as_str().unwrap_or("?"),
                        e["mode"].as_str().unwrap_or("auto"),
                        e["resource"].as_str().unwrap_or(""),
                    );
                }
            }
            0
        }
        "stashes" => {
            let mut items: Vec<Value> = Vec::new();
            if let Ok(rd) = fs::read_dir(&paths.stashes_dir) {
                for entry in rd.flatten() {
                    let p = entry.path();
                    if p.extension().and_then(|s| s.to_str()) == Some("json") {
                        if let Ok(s) = fs::read_to_string(&p) {
                            if let Ok(v) = serde_json::from_str::<Value>(&s) {
                                items.push(v);
                            }
                        }
                    }
                }
            }
            if as_json {
                println!(
                    "{}",
                    serde_json::to_string_pretty(&json!({"ok": true, "stashes": items}))
                        .unwrap_or_default()
                );
            } else if items.is_empty() {
                println!("No stashed partial worktrees.");
            } else {
                for s in &items {
                    println!(
                        "{} | dir={} lines={} patch={}",
                        s["mission_id"].as_str().unwrap_or(s["run_id"].as_str().unwrap_or("?")),
                        s["directive"].as_str().unwrap_or("?"),
                        s["diff_lines"].as_u64().unwrap_or(0),
                        s["patch_path"].as_str().unwrap_or("none"),
                    );
                }
            }
            0
        }
        "enqueue" => {
            let mut id: Option<String> = None;
            let mut title = String::new();
            let mut task = String::new();
            let mut verify_cmd = "true".to_string();
            let mut repo = ".".to_string();
            let mut priority: i64 = 50;
            let mut resource = String::new();
            let mut mode = "auto".to_string();
            let mut archetype = "code".to_string();
            let mut escalate = String::new();
            let mut clones = String::new();
            let mut confined = true;
            let mut isolation_override: Option<String> = None;
            let mut egress_allow: Vec<String> = Vec::new();
            let mut max_attempts: usize = 4;
            let mut timeout_sec: u64 = 120;
            let mut runner_cmd: Option<String> = None;
            let mut post_sangha = false;

            let mut k = 0usize;
            while k < rest.len() {
                match rest[k].as_str() {
                    "--id" if k + 1 < rest.len() => { id = Some(rest[k + 1].clone()); k += 2; }
                    "--title" if k + 1 < rest.len() => { title = rest[k + 1].clone(); k += 2; }
                    "--task" if k + 1 < rest.len() => { task = rest[k + 1].clone(); k += 2; }
                    "--verify-cmd" if k + 1 < rest.len() => { verify_cmd = rest[k + 1].clone(); k += 2; }
                    "--repo" if k + 1 < rest.len() => { repo = rest[k + 1].clone(); k += 2; }
                    "--priority" if k + 1 < rest.len() => { priority = rest[k + 1].parse().unwrap_or(50); k += 2; }
                    "--resource" if k + 1 < rest.len() => { resource = rest[k + 1].clone(); k += 2; }
                    "--mode" if k + 1 < rest.len() => { mode = rest[k + 1].clone(); k += 2; }
                    "--archetype" if k + 1 < rest.len() => { archetype = rest[k + 1].clone(); k += 2; }
                    "--escalate" if k + 1 < rest.len() => { escalate = rest[k + 1].clone(); k += 2; }
                    "--clones" if k + 1 < rest.len() => { clones = rest[k + 1].clone(); k += 2; }
                    "--max-attempts" if k + 1 < rest.len() => { max_attempts = rest[k + 1].parse().unwrap_or(4); k += 2; }
                    "--timeout" if k + 1 < rest.len() => { timeout_sec = rest[k + 1].parse().unwrap_or(120); k += 2; }
                    "--runner-cmd" if k + 1 < rest.len() => { runner_cmd = Some(rest[k + 1].clone()); k += 2; }
                    "--isolation" if k + 1 < rest.len() => {
                        match crate::containment::IsolationMode::parse(&rest[k + 1]) {
                            Ok(m) => {
                                isolation_override = Some(m.as_str().into());
                                confined = m != crate::containment::IsolationMode::None;
                            }
                            Err(e) => {
                                eprintln!("[army enqueue] {e}");
                                return 2;
                            }
                        }
                        k += 2;
                    }
                    "--egress-allow" if k + 1 < rest.len() => {
                        for dest in crate::containment::parse_egress_allow_csv(&rest[k + 1]) {
                            if !egress_allow.iter().any(|x| x == &dest) {
                                egress_allow.push(dest);
                            }
                        }
                        k += 2;
                    }
                    "--no-confined" => { confined = false; isolation_override = Some("none".into()); k += 1; }
                    "--confined" => { confined = true; k += 1; }
                    "--post-sangha" => { post_sangha = true; k += 1; }
                    "--state-dir" if k + 1 < rest.len() => { k += 2; }
                    "--json" => { k += 1; }
                    other => {
                        eprintln!("[army enqueue] Unknown argument: {other}");
                        return 1;
                    }
                }
            }
            if task.trim().is_empty() {
                eprintln!("[army enqueue] --task is required");
                return 1;
            }
            if title.trim().is_empty() {
                title = task.chars().take(60).collect();
            }
            let mut ed = make_edict(
                id,
                title,
                task,
                verify_cmd,
                repo,
                priority,
                resource,
                mode,
                archetype,
                escalate,
                clones,
                confined,
                max_attempts,
                timeout_sec,
                runner_cmd,
                "cli",
            );
            if let Some(iso) = isolation_override {
                ed["isolation"] = json!(iso);
                ed["isolation_explicit"] = json!(true);
            }
            if !egress_allow.is_empty() {
                ed["egress_allow"] = json!(egress_allow);
            }
            let mut edicts = load_queue(&paths);
            edicts.push(ed.clone());
            if let Err(e) = save_queue(&paths, &edicts) {
                eprintln!("[army enqueue] {e}");
                return 1;
            }
            if post_sangha {
                let body = format!(
                    "Enqueued Edict {} [P{}]: {}",
                    ed["id"].as_str().unwrap_or("?"),
                    ed["priority"].as_i64().unwrap_or(50),
                    ed["title"].as_str().unwrap_or("?")
                );
                sangha_post_update(&body, "fyi", &[]);
            }
            if as_json {
                println!("{}", serde_json::to_string_pretty(&json!({"ok": true, "edict": ed})).unwrap_or_default());
            } else {
                println!(
                    "Enqueued {} [P{}] {}",
                    ed["id"].as_str().unwrap_or("?"),
                    ed["priority"].as_i64().unwrap_or(50),
                    ed["title"].as_str().unwrap_or("?")
                );
            }
            0
        }
        "pivot" => {
            let mut target_id = String::new();
            let mut reason = "Operator priority PIVOT".to_string();
            let mut title = String::new();
            let mut task = String::new();
            let mut verify_cmd = "true".to_string();
            let mut repo = ".".to_string();
            let mut runner_cmd: Option<String> = None;
            let mut post_sangha = false;

            let mut k = 0usize;
            while k < rest.len() {
                match rest[k].as_str() {
                    "--to" | "--id" if k + 1 < rest.len() => { target_id = rest[k + 1].clone(); k += 2; }
                    "--reason" if k + 1 < rest.len() => { reason = rest[k + 1].clone(); k += 2; }
                    "--title" if k + 1 < rest.len() => { title = rest[k + 1].clone(); k += 2; }
                    "--task" if k + 1 < rest.len() => { task = rest[k + 1].clone(); k += 2; }
                    "--verify-cmd" if k + 1 < rest.len() => { verify_cmd = rest[k + 1].clone(); k += 2; }
                    "--repo" if k + 1 < rest.len() => { repo = rest[k + 1].clone(); k += 2; }
                    "--runner-cmd" if k + 1 < rest.len() => { runner_cmd = Some(rest[k + 1].clone()); k += 2; }
                    "--post-sangha" => { post_sangha = true; k += 1; }
                    "--state-dir" if k + 1 < rest.len() => { k += 2; }
                    "--json" => { k += 1; }
                    other => {
                        eprintln!("[army pivot] Unknown argument: {other}");
                        return 1;
                    }
                }
            }
            let mut edicts = load_queue(&paths);
            if !task.trim().is_empty() {
                if title.trim().is_empty() {
                    title = task.chars().take(60).collect();
                }
                let ed = make_edict(
                    if target_id.is_empty() { None } else { Some(target_id.clone()) },
                    title,
                    task,
                    verify_cmd,
                    repo,
                    100,
                    String::new(),
                    "auto".into(),
                    "code".into(),
                    String::new(),
                    String::new(),
                    true,
                    4,
                    120,
                    runner_cmd,
                    "pivot",
                );
                target_id = ed["id"].as_str().unwrap_or("").to_string();
                edicts.push(ed);
                let _ = save_queue(&paths, &edicts);
            } else if !target_id.is_empty() {
                for e in edicts.iter_mut() {
                    if e.get("id").and_then(|v| v.as_str()) == Some(target_id.as_str()) {
                        e["priority"] = json!(100);
                        e["updated_at"] = json!(crate::utc_iso_now());
                    }
                }
                let _ = save_queue(&paths, &edicts);
            }
            match write_control(&paths, "PIVOT", &target_id, &reason, "cli") {
                Ok(ctrl) => {
                    emit_army_beacon(&target_id, "ARMY_PIVOT", "army", 0, &reason);
                    if post_sangha {
                        sangha_post_update(&format!("[PIVOT] target={target_id} reason={reason}"), "alert", &[]);
                    }
                    if as_json {
                        println!("{}", serde_json::to_string_pretty(&json!({"ok": true, "control": ctrl})).unwrap_or_default());
                    } else {
                        println!("PIVOT issued (seq={}): target='{}' reason='{}'", ctrl["seq"], target_id, reason);
                    }
                    0
                }
                Err(e) => {
                    eprintln!("[army pivot] {e}");
                    1
                }
            }
        }
        "pause" => {
            let mut reason = "Paused by operator".to_string();
            let mut k = 0usize;
            while k < rest.len() {
                if rest[k] == "--reason" && k + 1 < rest.len() {
                    reason = rest[k + 1].clone();
                    k += 2;
                } else {
                    k += 1;
                }
            }
            match write_control(&paths, "PAUSE", "", &reason, "cli") {
                Ok(ctrl) => {
                    if as_json {
                        println!("{}", serde_json::to_string_pretty(&json!({"ok": true, "control": ctrl})).unwrap_or_default());
                    } else {
                        println!("PAUSE issued (seq={}): {reason}", ctrl["seq"]);
                    }
                    0
                }
                Err(e) => { eprintln!("[army pause] {e}"); 1 }
            }
        }
        "resume" => match write_control(&paths, "RUN", "", "Resumed by operator", "cli") {
            Ok(ctrl) => {
                if as_json {
                    println!("{}", serde_json::to_string_pretty(&json!({"ok": true, "control": ctrl})).unwrap_or_default());
                } else {
                    println!("RUN resumed (seq={})", ctrl["seq"]);
                }
                0
            }
            Err(e) => { eprintln!("[army resume] {e}"); 1 }
        },
        "escalate" => {
            let mut target_id = String::new();
            let mut tier = "duel".to_string();
            let mut reason = "Escalated by operator".to_string();
            let mut k = 0usize;
            while k < rest.len() {
                match rest[k].as_str() {
                    "--id" if k + 1 < rest.len() => { target_id = rest[k + 1].clone(); k += 2; }
                    "--tier" if k + 1 < rest.len() => { tier = rest[k + 1].clone(); k += 2; }
                    "--reason" if k + 1 < rest.len() => { reason = rest[k + 1].clone(); k += 2; }
                    _ => { k += 1; }
                }
            }
            let mut edicts = load_queue(&paths);
            let mut found = false;
            for e in edicts.iter_mut() {
                if e.get("id").and_then(|v| v.as_str()) == Some(target_id.as_str()) {
                    e["priority"] = json!(95);
                    if tier == "duel" {
                        e["mode"] = json!("duel");
                    } else {
                        e["preferred_tier"] = json!(tier);
                    }
                    e["updated_at"] = json!(crate::utc_iso_now());
                    found = true;
                }
            }
            if !found {
                eprintln!("[army escalate] Edict '{target_id}' not found");
                return 1;
            }
            let _ = save_queue(&paths, &edicts);
            let ctrl = write_control(&paths, "ESCALATE", &target_id, &reason, "cli").unwrap_or(Value::Null);
            if as_json {
                println!("{}", serde_json::to_string_pretty(&json!({"ok": true, "control": ctrl})).unwrap_or_default());
            } else {
                println!("Escalated {target_id} -> {tier}");
            }
            0
        }
        "tick" => {
            let use_sangha = !rest.iter().any(|a| a == "--no-sangha");
            let log_sim = !rest.iter().any(|a| a == "--no-sim");
            let mut k = 0usize;
            while k < rest.len() {
                match rest[k].as_str() {
                    "--isolation" if k + 1 < rest.len() => {
                        if let Ok(m) = crate::containment::IsolationMode::parse(&rest[k + 1]) {
                            // SAFETY: single-threaded CLI dispatch before spawning worker children
                            unsafe { env::set_var("WM_ARMY_DEFAULT_ISOLATION", m.as_str()); }
                        }
                        k += 2;
                    }
                    "--untrusted-isolation" if k + 1 < rest.len() => {
                        if let Ok(m) = crate::containment::IsolationMode::parse(&rest[k + 1]) {
                            unsafe { env::set_var("WM_ARMY_UNTRUSTED_ISOLATION", m.as_str()); }
                        }
                        k += 2;
                    }
                    _ => { k += 1; }
                }
            }
            let mut cur = 0u64;
            let mut mt = None;
            let mut pivots = 0u64;
            let res = execute_one_tick(&paths, use_sangha, log_sim, &mut cur, &mut mt, &mut pivots);
            if as_json {
                println!("{}", serde_json::to_string_pretty(&res).unwrap_or_default());
            } else {
                println!(
                    "wm-army tick: action={} queue={}",
                    res["action"].as_str().unwrap_or("?"),
                    res["queue"]
                );
            }
            if res["ok"].as_bool().unwrap_or(false) { 0 } else { 1 }
        }
        "daemon" => {
            let mut poll_ms: u64 = 3000;
            let mut max_ticks: Option<u64> = None;
            let mut use_sangha = true;
            let mut log_sim = true;
            let mut k = 0usize;
            while k < rest.len() {
                match rest[k].as_str() {
                    "--poll-ms" if k + 1 < rest.len() => {
                        poll_ms = rest[k + 1].parse().unwrap_or(3000).clamp(50, 60_000);
                        k += 2;
                    }
                    "--max-ticks" if k + 1 < rest.len() => {
                        max_ticks = rest[k + 1].parse().ok();
                        k += 2;
                    }
                    "--isolation" if k + 1 < rest.len() => {
                        match crate::containment::IsolationMode::parse(&rest[k + 1]) {
                            Ok(m) => {
                                unsafe { env::set_var("WM_ARMY_DEFAULT_ISOLATION", m.as_str()); }
                            }
                            Err(e) => {
                                eprintln!("[army daemon] {e}");
                                return 2;
                            }
                        }
                        k += 2;
                    }
                    "--untrusted-isolation" if k + 1 < rest.len() => {
                        match crate::containment::IsolationMode::parse(&rest[k + 1]) {
                            Ok(m) => {
                                unsafe { env::set_var("WM_ARMY_UNTRUSTED_ISOLATION", m.as_str()); }
                            }
                            Err(e) => {
                                eprintln!("[army daemon] {e}");
                                return 2;
                            }
                        }
                        k += 2;
                    }
                    "--no-sangha" => { use_sangha = false; k += 1; }
                    "--no-sim" => { log_sim = false; k += 1; }
                    "--state-dir" if k + 1 < rest.len() => { k += 2; }
                    "--json" => { k += 1; }
                    other => {
                        eprintln!("[army daemon] Unknown argument: {other}");
                        return 1;
                    }
                }
            }
            let prev_state = read_json_or_default(&paths.state_file, Value::Null);
            let mut cur = prev_state
                .get("sangha_cursor")
                .and_then(|v| v.as_u64())
                .unwrap_or(0);
            if use_sangha && cur == 0 {
                // First boot: start from current Sangha head so historical chat logs are never replayed
                cur = sangha_latest_message_id();
            }
            let mut mt = if use_sangha && cur > 0 {
                file_mtime(&paths.sangha_db)
            } else {
                None
            };
            let mut pivots = prev_state
                .get("pivots_completed")
                .and_then(|v| v.as_u64())
                .unwrap_or(0);
            let mut tick_count = 0u64;
            let mut last_res = json!({"ok": true, "action": "init"});
            loop {
                tick_count += 1;
                last_res = execute_one_tick(&paths, use_sangha, log_sim, &mut cur, &mut mt, &mut pivots);
                if let Some(limit) = max_ticks {
                    if tick_count >= limit {
                        break;
                    }
                }
                // If we just preempted on a PIVOT or finished a job while more remain, loop immediately (<10ms) instead of sleeping!
                let act = last_res["action"].as_str().unwrap_or("idle");
                let has_more = last_res["queue"]["queued"].as_u64().unwrap_or(0)
                    + last_res["queue"]["stashed"].as_u64().unwrap_or(0)
                    > 0;
                if (act == "stashed" || act == "done") && has_more {
                    thread::sleep(Duration::from_millis(25));
                } else {
                    thread::sleep(Duration::from_millis(poll_ms));
                }
            }
            if as_json {
                println!(
                    "{}",
                    serde_json::to_string_pretty(&json!({
                        "ok": true,
                        "ticks": tick_count,
                        "pivots_completed": pivots,
                        "rss_kb": current_rss_kb(),
                        "last": last_res,
                    }))
                    .unwrap_or_default()
                );
            }
            0
        }
        "authority" => {
            let act = rest.first().map(|s| s.as_str()).unwrap_or("list");
            let mut tbl = crate::containment::AuthorityTable::load_or_default(&paths.authority_file);
            match act {
                "list" => {
                    let body = json!({
                        "ok": true,
                        "authority_file": paths.authority_file.to_string_lossy(),
                        "grants": tbl.grants.iter().map(|g| g.to_json()).collect::<Vec<_>>(),
                    });
                    if as_json {
                        println!("{}", serde_json::to_string_pretty(&body).unwrap_or_default());
                    } else {
                        for g in &tbl.grants {
                            println!(
                                "{} | caps=[{}] | scopes=[{}] | revoked={} | exp={:?}",
                                g.principal,
                                g.capabilities.join(","),
                                g.resource_scopes.join(","),
                                g.revoked,
                                g.expires_unix
                            );
                        }
                    }
                    0
                }
                "grant" => {
                    let mut principal = String::new();
                    let mut caps: Vec<String> = vec!["enqueue".into()];
                    let mut scopes: Vec<String> = vec!["*".into()];
                    let mut ttl_s: Option<u64> = None;
                    let mut note = "operator grant".to_string();
                    let mut k = 1usize;
                    while k < rest.len() {
                        match rest[k].as_str() {
                            "--principal" if k + 1 < rest.len() => { principal = rest[k + 1].clone(); k += 2; }
                            "--caps" if k + 1 < rest.len() => {
                                caps = rest[k + 1].split(',').map(|s| s.trim().to_ascii_lowercase()).filter(|s| !s.is_empty()).collect();
                                k += 2;
                            }
                            "--scopes" if k + 1 < rest.len() => {
                                scopes = rest[k + 1].split(',').map(|s| s.trim().to_string()).filter(|s| !s.is_empty()).collect();
                                k += 2;
                            }
                            "--ttl-s" if k + 1 < rest.len() => { ttl_s = rest[k + 1].parse().ok(); k += 2; }
                            "--note" if k + 1 < rest.len() => { note = rest[k + 1].clone(); k += 2; }
                            "--state-dir" if k + 1 < rest.len() => { k += 2; }
                            "--json" => { k += 1; }
                            other => { eprintln!("[army authority grant] Unknown arg: {other}"); return 1; }
                        }
                    }
                    if principal.trim().is_empty() {
                        eprintln!("[army authority grant] --principal is required");
                        return 1;
                    }
                    let exp = ttl_s.map(|t| crate::epoch_secs() + t);
                    let g = crate::containment::AuthorityGrant {
                        principal: principal.clone(),
                        capabilities: caps,
                        resource_scopes: scopes,
                        expires_unix: exp,
                        revoked: false,
                        note,
                    };
                    tbl.upsert_grant(g.clone());
                    if let Err(e) = tbl.save(&paths.authority_file) {
                        eprintln!("[army authority grant] {e}");
                        return 1;
                    }
                    if as_json {
                        println!("{}", serde_json::to_string_pretty(&json!({"ok": true, "grant": g.to_json()})).unwrap_or_default());
                    } else {
                        println!("Granted War Room authority to {principal}");
                    }
                    0
                }
                "revoke" => {
                    let mut principal = String::new();
                    let mut k = 1usize;
                    while k < rest.len() {
                        match rest[k].as_str() {
                            "--principal" if k + 1 < rest.len() => { principal = rest[k + 1].clone(); k += 2; }
                            "--state-dir" if k + 1 < rest.len() => { k += 2; }
                            "--json" => { k += 1; }
                            other => { eprintln!("[army authority revoke] Unknown arg: {other}"); return 1; }
                        }
                    }
                    if principal.trim().is_empty() {
                        eprintln!("[army authority revoke] --principal is required");
                        return 1;
                    }
                    let changed = tbl.revoke(&principal);
                    if let Err(e) = tbl.save(&paths.authority_file) {
                        eprintln!("[army authority revoke] {e}");
                        return 1;
                    }
                    if as_json {
                        println!("{}", serde_json::to_string_pretty(&json!({"ok": true, "revoked": changed, "principal": principal})).unwrap_or_default());
                    } else {
                        println!("Revoked War Room authority for {principal} (changed={changed})");
                    }
                    0
                }
                other => {
                    eprintln!("[army authority] Unknown action: {other}");
                    1
                }
            }
        }
        other => {
            eprintln!("[army] Unknown subcommand: {other}");
            print_army_help();
            1
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_army_dir(tag: &str) -> PathBuf {
        let p = env::temp_dir().join(format!(
            "wm-army-test-{tag}-{}-{}",
            std::process::id(),
            EDICT_SEQ.fetch_add(1, Ordering::Relaxed)
        ));
        let _ = fs::remove_dir_all(&p);
        fs::create_dir_all(&p).unwrap();
        p
    }

    #[test]
    fn test_army_queue_priority_and_pivot_ordering() {
        let e1 = make_edict(Some("ed-low".into()), "Low".into(), "t1".into(), "true".into(), ".".into(), 20, "".into(), "auto".into(), "code".into(), "".into(), "".into(), false, 2, 30, None, "cli");
        let e2 = make_edict(Some("ed-high".into()), "High".into(), "t2".into(), "true".into(), ".".into(), 80, "".into(), "auto".into(), "code".into(), "".into(), "".into(), false, 2, 30, None, "cli");
        let edicts = vec![e1, e2];
        assert_eq!(select_next_edict_idx(&edicts, ""), Some(1));
        // PIVOT target overrides normal priority
        assert_eq!(select_next_edict_idx(&edicts, "ed-low"), Some(0));
    }

    #[test]
    fn test_army_parse_sangha_directives() {
        assert_eq!(
            parse_sangha_directive("[PIVOT] id=ed-99 Urgent hotfix"),
            Some(ParsedDirective::Pivot {
                target_id: "ed-99".into(),
                reason: "id=ed-99 Urgent hotfix".into(),
            })
        );
        assert_eq!(
            parse_sangha_directive("[PAUSE] maintenance window"),
            Some(ParsedDirective::Pause {
                reason: "maintenance window".into(),
            })
        );
        assert_eq!(parse_sangha_directive("[RESUME]"), Some(ParsedDirective::Resume));
        match parse_sangha_directive(r#"[EDICT] priority=95 repo=/tmp/r verify="cargo test" title="Fix bug" task="Fix parser""#) {
            Some(ParsedDirective::Enqueue { title, priority, repo, verify_cmd, task }) => {
                assert_eq!(priority, 95);
                assert_eq!(repo, "/tmp/r");
                assert_eq!(verify_cmd, "cargo test");
                assert_eq!(title, "Fix bug");
                assert_eq!(task, "Fix parser");
            }
            other => panic!("unexpected parse result: {other:?}"),
        }
    }

    #[test]
    fn test_army_merit_auto_dispatch_selection() {
        let vitals = crate::VitalsSnapshot::default();
        let p0 = make_edict(Some("ed-p0".into()), "Critical".into(), "Fix auth".into(), "cargo test".into(), ".".into(), 95, "".into(), "auto".into(), "code".into(), "".into(), "tier2-grok,tier2-hydrogen".into(), true, 3, 60, None, "cli");
        let plan_p0 = choose_dispatch_plan(&p0, &vitals);
        assert_eq!(plan_p0.strategy, "duel");

        let p2 = make_edict(Some("ed-p2".into()), "Normal".into(), "Fix util".into(), "cargo test".into(), ".".into(), 50, "".into(), "auto".into(), "code".into(), "".into(), "".into(), true, 3, 60, None, "cli");
        let plan_p2 = choose_dispatch_plan(&p2, &vitals);
        assert_eq!(plan_p2.strategy, "immortal");
    }

    #[test]
    fn test_immortal_pivot_preemption_and_resume_zero_lost_work() {
        let td = temp_army_dir("pivot_resume");
        let repo = td.join("repo");
        let stashes = td.join("stashes");
        let ctrl = td.join("army_control.json");
        fs::create_dir_all(&repo).unwrap();
        let git = |a: &[&str]| {
            let st = Command::new("git").args(a).current_dir(&repo).status().unwrap();
            assert!(st.success(), "git {:?} failed", a);
        };
        git(&["init", "-q"]);
        git(&["config", "user.email", "army@whitemagic.local"]);
        git(&["config", "user.name", "Army"]);
        fs::write(repo.join("app.txt"), "v0\n").unwrap();
        git(&["add", "app.txt"]);
        git(&["commit", "-q", "-m", "init"]);

        // Write initial RUN signal (seq=1)
        fs::write(&ctrl, r#"{"directive":"RUN","seq":1,"target_mission_id":"","reason":""}"#).unwrap();
        // Keep the resumed success path off any live ide_chat.db.
        let _braid_guard = crate::BraidEnvGuard::isolate(Some(&td.join("no_ide_chat.db")), None, None);

        // Runner writes partial progress on attempt 1, then simulates an operator issuing PIVOT (seq=2)
        // Verify fails on attempt 1 ("PARTIAL" != "FINAL"), so immortal checks preemption right after attempt 1!
        let ctrl_s = ctrl.to_string_lossy().into_owned();
        let runner = format!(
            "if grep -q PARTIAL app.txt; then echo FINAL > app.txt; else echo PARTIAL > app.txt; printf '{{\"directive\":\"PIVOT\",\"seq\":2,\"target_mission_id\":\"ed-p0\",\"reason\":\"urgent\"}}' > '{ctrl_s}'; fi"
        );
        let rc = crate::immortal::run_immortal(&[
            "--repo".into(), repo.to_string_lossy().into_owned(),
            "--task".into(), "Upgrade app.txt to FINAL".into(),
            "--verify-cmd".into(), "grep -q FINAL app.txt".into(),
            "--max-attempts".into(), "4".into(),
            "--escalate".into(), "tier1-local".into(),
            "--runner-cmd".into(), runner.clone(),
            "--signal-file".into(), ctrl_s.clone(),
            "--stash-dir".into(), stashes.to_string_lossy().into_owned(),
            "--mission-id".into(), "ed-bg".into(),
        ]);
        assert_eq!(rc, crate::immortal::EXIT_PREEMPTED, "should exit cleanly with EXIT_PREEMPTED=4");

        // Find stashed patch & verify partial work ("PARTIAL") was preserved!
        let stash_patch = fs::read_dir(&stashes)
            .unwrap()
            .flatten()
            .map(|e| e.path())
            .find(|p| p.extension().and_then(|s| s.to_str()) == Some("patch"))
            .expect("stashed .patch must exist");
        let patch_txt = fs::read_to_string(&stash_patch).unwrap();
        assert!(patch_txt.contains("+PARTIAL"), "stashed patch must preserve Attempt 1 partial work");

        // Now reset signal to RUN and resume with --resume-patch: Attempt 1 sees PARTIAL already applied and finishes to FINAL!
        fs::write(&ctrl, r#"{"directive":"RUN","seq":3,"target_mission_id":"","reason":"resumed"}"#).unwrap();
        let out_patch = td.join("final.patch");
        let rc2 = crate::immortal::run_immortal(&[
            "--repo".into(), repo.to_string_lossy().into_owned(),
            "--task".into(), "Upgrade app.txt to FINAL".into(),
            "--verify-cmd".into(), "grep -q FINAL app.txt".into(),
            "--max-attempts".into(), "2".into(),
            "--escalate".into(), "tier1-local".into(),
            "--runner-cmd".into(), runner,
            "--signal-file".into(), ctrl_s,
            "--resume-patch".into(), stash_patch.to_string_lossy().into_owned(),
            "--out-patch".into(), out_patch.to_string_lossy().into_owned(),
            "--mission-id".into(), "ed-bg".into(),
        ]);
        assert_eq!(rc2, 0, "resumed mission must succeed on Attempt 1 using stashed partial work");
        assert!(fs::read_to_string(&out_patch).unwrap().contains("+FINAL"));

        let _ = fs::remove_dir_all(&td);
    }

    #[test]
    fn test_choose_dispatch_plan_scouts_sets_tier0_scouts() {
        let edict = json!({
            "mode": "scouts",
            "priority": 50,
            "archetype": "recon",
            "task": "Map repository structure"
        });
        let vitals = crate::VitalsSnapshot::default();
        let plan = choose_dispatch_plan(&edict, &vitals);
        assert_eq!(plan.strategy, "scouts");
        assert_eq!(plan.selected_tier, "tier0-scouts");
    }

    #[test]
    fn test_untrusted_external_repo_detection() {
        assert!(!is_untrusted_external_repo("."));
        assert!(is_untrusted_external_repo("/tmp/external-pr-repo"));
        assert!(is_untrusted_external_repo("https://github.com/someone/untrusted.git"));
        let home = env::var("HOME").unwrap_or_else(|_| "/home/lucas".to_string());
        let trusted = format!("{home}/Desktop/front burner/repos/MANDALA_OS");
        assert!(!is_untrusted_external_repo(&trusted));
    }

    #[test]
    fn test_quota_arbitrage_policy_zero_claude_and_no_grok() {
        let q = |g: f64, gr: f64| {
            json!({"pools": {"gemini-4": {"remaining_pct": g}, "grok-4.7-medium": {"remaining_pct": gr}}})
        };
        let (rec, sh) = quota_arbitrage_decision_with_no_grok("tier2-hydrogen", Some(&q(50.0, 100.0)), 25.0, true);
        assert!(sh.is_none());
        assert_eq!(rec["recommended_model"], "gemini-4-hydrogen-high");

        // Under NO_GROK=1, low gemini-4 shifts strictly to tier1-local / local-shell (never Claude or Grok)
        let (rec, sh) = quota_arbitrage_decision_with_no_grok("tier2-hydrogen", Some(&q(20.0, 100.0)), 25.0, true);
        assert_eq!(sh, Some("tier1-local"));
        assert_eq!(rec["recommended_model"], "local-shell");
        assert!(!rec.to_string().to_ascii_lowercase().contains("claude"));

        // When NO_GROK=0 and grok healthy, shifts to tier2-grok (never Claude)
        let (rec, sh) = quota_arbitrage_decision_with_no_grok("tier2-hydrogen", Some(&q(20.0, 100.0)), 25.0, false);
        assert_eq!(sh, Some("tier2-grok"));
        assert_eq!(rec["recommended_model"], "grok-4.7-medium");
        assert!(!rec.to_string().to_ascii_lowercase().contains("claude"));

        // When NO_GROK=0 and grok depleted, falls back to gemini-4-hydrogen-medium
        let (rec, sh) = quota_arbitrage_decision_with_no_grok("tier2-hydrogen", Some(&q(20.0, 0.0)), 25.0, false);
        assert!(sh.is_none());
        assert_eq!(rec["recommended_model"], "gemini-4-hydrogen-medium");

        let (rec, sh) = quota_arbitrage_decision_with_no_grok("tier2-hydrogen", None, 25.0, true);
        assert!(rec.is_null() && sh.is_none());
        assert_eq!(
            shift_escalate_csv("tier2-hydrogen,tier1-local", "tier1-local"),
            "tier1-local,tier2-hydrogen"
        );
        assert_eq!(
            shift_escalate_csv("tier1-local,tier2-grok,tier2-hydrogen", "tier2-grok"),
            "tier2-grok,tier1-local,tier2-hydrogen"
        );
    }

    #[test]
    fn test_dispatch_plan_no_grok_and_runner_cmd_tier1_local() {
        let vitals = crate::VitalsSnapshot::default();
        let local_edict = make_edict(
            Some("ed-gy-test".into()),
            "[GanYing #999] verify.test".into(),
            "Verify Gan Ying event".into(),
            "true".into(),
            ".".into(),
            30,
            "".into(),
            "immortal".into(),
            "code".into(),
            "".into(),
            "".into(),
            false,
            1,
            30,
            Some("true".into()),
            "cli",
        );
        let plan_runner = choose_dispatch_plan_with_no_grok(&local_edict, &vitals, true);
        assert_eq!(plan_runner.strategy, "immortal");
        assert_eq!(plan_runner.selected_tier, "tier1-local");
        assert!(!plan_runner.escalate_csv.contains("tier2-grok"));
        assert_eq!(plan_runner.escalate_csv, "tier1-local,tier2-hydrogen");

        let no_runner_edict = make_edict(
            Some("ed-nogrok-test".into()),
            "Code mission".into(),
            "Implement feature".into(),
            "cargo test".into(),
            ".".into(),
            50,
            "".into(),
            "auto".into(),
            "code".into(),
            "".into(),
            "".into(),
            true,
            2,
            60,
            None,
            "cli",
        );
        let plan_ng = choose_dispatch_plan_with_no_grok(&no_runner_edict, &vitals, true);
        assert_ne!(plan_ng.selected_tier, "tier2-grok");
        assert!(!plan_ng.escalate_csv.contains("tier2-grok"));
        assert!(!plan_ng.duel_clones_csv.contains("tier2-grok"));
        assert!(plan_ng.escalate_csv.contains("tier2-hydrogen"));
        assert!(plan_ng.duel_clones_csv.contains("tier2-hydrogen"));
    }

    #[test]
    fn test_immortal_runner_cmd_true_executes_on_tier1_local() {
        let td = temp_army_dir("runner_true_tier1");
        let _braid_guard = crate::BraidEnvGuard::isolate(Some(&td.join("no_ide_chat.db")), None, None);
        let receipt_path = td.join("receipt.json");
        let rc = crate::immortal::run_immortal(&[
            "--repo".into(),
            td.to_string_lossy().into_owned(),
            "--task".into(),
            "Verify local runner execution".into(),
            "--verify-cmd".into(),
            "true".into(),
            "--runner-cmd".into(),
            "true".into(),
            "--max-attempts".into(),
            "1".into(),
            "--cpr-receipt".into(),
            receipt_path.to_string_lossy().into_owned(),
            "--json".into(),
        ]);
        assert_eq!(rc, 0, "immortal with --runner-cmd true must succeed on tier1-local");
        let _ = fs::remove_dir_all(&td);
    }
}
