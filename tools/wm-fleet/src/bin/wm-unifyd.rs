//! wm-unifyd — Single <5 MB Safe-Rust Unification Plane Daemon.
//!
//! Consolidates three processes into one `#![forbid(unsafe_code)]` resident daemon:
//!   1. `ganying.sock`     — Non-blocking UDS fanout broker (`SUB`, `PUB`, `PING`, `STATS`, `ZODIAC_STATUS`)
//!   2. `ganying_rpc.sock` — Warm emit RPC server (Sovereignty scrub, token bucket, host-scoped
//!                           Ashby/Lakshmi throttle, hop<=3, 1,024-entry dedup ring, <=512B frame,
//!                           instant in-process fanout, async SQLite WAL persistence)
//!   3. Reactive Zodiacal Engine — In-process Agni 360/7 prime-7 ergodic stride, Engram O(1) 3-byte
//!                           SHA-256 prefix table, and 0* Curiosity causal `hop+1` probe emitter
//!   4. Optional VPS 72h Soak Bridge poller (`--vps-soak-ssh <alias> --vps-soak-interval-s <N>`)
//!
//! Zero unsafe code, zero C build deps, <5 MB RSS, $0 idle.

#![forbid(unsafe_code)]

use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::collections::{HashMap, VecDeque};
use std::env;
use std::fs;
use std::io::{BufRead, BufReader, ErrorKind, Write};
use std::os::unix::fs::PermissionsExt;
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::process::{ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc::{self, Sender};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

const MAX_FRAME_BYTES: usize = 512;
const AGNI_STRIDE_DEG: f64 = 360.0 / 7.0;
const DEDUP_RING_CAP: usize = 1024;
const BUCKET_CAP: f64 = 8.0;
const BUCKET_REFILL_PER_S: f64 = 2.0;

const GATES: [(&str, &str, &str); 12] = [
    ("calcination", "aries", "清"),
    ("congelation", "taurus", "證"),
    ("fixation", "gemini", "合"),
    ("solution", "cancer", "應"),
    ("digestion", "leo", "息"),
    ("distillation", "virgo", "界"),
    ("sublimation", "libra", "遠"),
    ("filtration", "scorpio", "觀"),
    ("ceration", "sagittarius", "生"),
    ("fermentation", "capricorn", "鏡"),
    ("multiplication", "aquarius", "根"),
    ("projection", "pisces", "行"),
];

const GANAS: [&str; 28] = [
    "horn", "neck", "root", "room", "heart", "tail", "winnowing_basket",
    "ghost", "willow", "star", "extended_net", "wings", "chariot", "abundance",
    "straddling_legs", "mound", "stomach", "hairy_head", "net", "turtle_beak", "three_stars",
    "dipper", "ox", "girl", "void", "roof", "encampment", "wall",
];

const DEFAULT_ENGRAMS: [(&str, &str, usize, &str); 12] = [
    ("kvm-exec", "multiplication", 10, "根"),
    ("cpr-verify", "congelation", 1, "證"),
    ("ganying-emit", "solution", 3, "應"),
    ("waterfall-pour", "digestion", 4, "息"),
    ("kekkai-screen", "distillation", 5, "界"),
    ("sim-query", "fermentation", 9, "鏡"),
    ("sangha-lease", "fixation", 2, "合"),
    ("soak-status", "congelation", 1, "證"),
    ("tricameral-route", "filtration", 7, "觀"),
    ("curiosity-probe", "ceration", 8, "生"),
    ("wm-squeeze", "calcination", 0, "清"),
    ("action-skeleton", "projection", 11, "行"),
];

fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as u64
}

fn sha256_bytes(s: &str) -> [u8; 32] {
    let mut h = Sha256::new();
    h.update(s.as_bytes());
    let out = h.finalize();
    let mut arr = [0u8; 32];
    arr.copy_from_slice(&out);
    arr
}

fn sha256_hex16_bytes(bytes: &[u8]) -> String {
    let mut h = Sha256::new();
    h.update(bytes);
    let d = h.finalize();
    let mut out = String::with_capacity(16);
    for b in &d[..8] {
        out.push_str(&format!("{b:02x}"));
    }
    out
}

fn sha256_hex16(s: &str) -> String {
    sha256_hex16_bytes(s.as_bytes())
}

fn engram_prefix3(key: &str) -> [u8; 3] {
    let norm = key
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .to_lowercase();
    let d = sha256_bytes(&norm);
    [d[0], d[1], d[2]]
}

fn hex3(p: [u8; 3]) -> String {
    format!("{:02x}{:02x}{:02x}", p[0], p[1], p[2])
}

fn is_valid_cpr_pass(s: &str) -> bool {
    let t = s.trim();
    let Some(hex) = t.strip_suffix(":pass") else {
        return false;
    };
    hex.len() == 16 && hex.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

fn extract_cpr_pass_from_text(text: &str) -> Option<String> {
    let bytes = text.as_bytes();
    if bytes.len() < 21 {
        return None;
    }
    for i in 0..=bytes.len() - 21 {
        if &bytes[i + 16..i + 21] == b":pass" {
            let prev_ok = i == 0 || !bytes[i - 1].is_ascii_hexdigit();
            let next_ok =
                i + 21 == bytes.len() || !(bytes[i + 21].is_ascii_alphanumeric() || bytes[i + 21] == b'_');
            if prev_ok
                && next_ok
                && bytes[i..i + 16]
                    .iter()
                    .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
            {
                return Some(text[i..i + 21].to_string());
            }
        }
    }
    None
}

fn sutra_for_gate(gate: &str) -> &'static str {
    for (g, _, s) in GATES {
        if g.eq_ignore_ascii_case(gate.trim()) {
            return s;
        }
    }
    "證"
}

fn gate_gana_for_key(key: &str) -> (&'static str, usize, &'static str) {
    let d = sha256_bytes(key);
    let h = ((d[0] as usize) << 8) | (d[1] as usize);
    let gate_row = GATES[h % 12];
    (gate_row.0, h % 28, gate_row.2)
}

fn sql_quote(s: &str) -> String {
    format!("'{}'", s.replace('\'', "''"))
}

fn has_secret_or_cap(text: &str) -> bool {
    let low = text.to_lowercase();
    let forbidden = [
        "begin private key",
        "commitcapability",
        "mandala_gate_key.bin",
        "mesh_node_key.bin",
        "sk-ant-",
        "ghp_",
        "gho_",
        "xoxb-",
        "aws_secret_access_key",
    ];
    forbidden.iter().any(|p| low.contains(p))
}

fn host_ashby_regime() -> (&'static str, f64) {
    let mut mem_total_kb: f64 = 0.0;
    let mut mem_avail_kb: f64 = 0.0;
    if let Ok(raw) = fs::read_to_string("/proc/meminfo") {
        for line in raw.lines() {
            if let Some(rest) = line.strip_prefix("MemTotal:") {
                mem_total_kb = rest
                    .split_whitespace()
                    .next()
                    .and_then(|v| v.parse::<f64>().ok())
                    .unwrap_or(0.0);
            } else if let Some(rest) = line.strip_prefix("MemAvailable:") {
                mem_avail_kb = rest
                    .split_whitespace()
                    .next()
                    .and_then(|v| v.parse::<f64>().ok())
                    .unwrap_or(0.0);
            }
        }
    }
    if mem_total_kb <= 0.0 {
        return ("nominal", 1.0);
    }
    let ram_pressure = (1.0 - (mem_avail_kb / mem_total_kb)).clamp(0.0, 1.0);
    if ram_pressure >= 0.94 {
        ("critical", 0.0)
    } else if ram_pressure >= 0.88 {
        ("stressed", 0.25)
    } else if ram_pressure >= 0.78 {
        ("conserving", 0.5)
    } else {
        ("nominal", 1.0)
    }
}

fn is_priority_topic(topic: &str) -> bool {
    matches!(topic, "critical" | "verify" | "safety" | "pour_warn" | "pour")
        || topic.starts_with("safety.")
        || topic.starts_with("verify.")
        || topic.starts_with("soak.")
}

struct SubEntry {
    id: u64,
    filter: String,
    stream: UnixStream,
}

#[derive(Clone)]
struct EngramEntry {
    prefix_hex: String,
    key: String,
    gate: String,
    sutra: String,
    cpr_ref: String,
    source: String,
    gana_opcode: usize,
    hits: u64,
}

fn engram_upsert_sql(e: &EngramEntry) -> String {
    format!(
        "INSERT INTO engram_anchors(prefix_hex,key_text,gate,gana_opcode,sutra,version,cpr_ref,confidence,hits,source) \
         VALUES({},{},{},{},{},'unify-v1',{},0.992,{},{}) \
         ON CONFLICT(prefix_hex) DO UPDATE SET \
           cpr_ref=CASE WHEN excluded.cpr_ref != '' THEN excluded.cpr_ref ELSE engram_anchors.cpr_ref END, \
           source=CASE WHEN excluded.source != 'default' THEN excluded.source ELSE engram_anchors.source END;\n",
        sql_quote(&e.prefix_hex),
        sql_quote(&e.key),
        sql_quote(&e.gate),
        e.gana_opcode,
        sql_quote(&e.sutra),
        sql_quote(&e.cpr_ref),
        e.hits,
        sql_quote(&e.source),
    )
}

fn engram_hit_sql(e: &EngramEntry) -> String {
    format!(
        "INSERT INTO engram_anchors(prefix_hex,key_text,gate,gana_opcode,sutra,version,cpr_ref,confidence,hits,source) \
         VALUES({},{},{},{},{},'unify-v1',{},0.992,{},{}) \
         ON CONFLICT(prefix_hex) DO UPDATE SET hits = hits + 1;\n",
        sql_quote(&e.prefix_hex),
        sql_quote(&e.key),
        sql_quote(&e.gate),
        e.gana_opcode,
        sql_quote(&e.sutra),
        sql_quote(&e.cpr_ref),
        e.hits.max(1),
        sql_quote(&e.source),
    )
}

struct ZodiacEngine {
    step_count: u64,
    base_gana: usize,
    recent_keys: VecDeque<(usize, String)>,
    engram: HashMap<[u8; 3], EngramEntry>,
    engram_hits: u64,
    sector_tension: [f64; 9],
    sector_subdivided: [bool; 9],
    probes_emitted: u64,
}

impl ZodiacEngine {
    fn new() -> Self {
        let mut engram = HashMap::new();
        for (k, g, op, sut) in DEFAULT_ENGRAMS {
            let pref = engram_prefix3(k);
            engram.insert(
                pref,
                EngramEntry {
                    prefix_hex: hex3(pref),
                    key: k.to_string(),
                    gate: g.to_string(),
                    sutra: sut.to_string(),
                    cpr_ref: String::new(),
                    source: "default".to_string(),
                    gana_opcode: op,
                    hits: 0,
                },
            );
        }
        Self {
            step_count: 0,
            base_gana: 0,
            recent_keys: VecDeque::with_capacity(16),
            engram,
            engram_hits: 0,
            sector_tension: [0.0; 9],
            sector_subdivided: [false; 9],
            probes_emitted: 0,
        }
    }

    fn register_engram(
        &mut self,
        key: &str,
        gate: &str,
        gana_opcode: usize,
        sutra: &str,
        cpr_ref: &str,
        source: &str,
    ) -> (bool, bool, EngramEntry) {
        let norm_key = key.trim().to_lowercase();
        let pref = engram_prefix3(&norm_key);
        let clean_cpr = if is_valid_cpr_pass(cpr_ref) {
            cpr_ref.trim().to_string()
        } else {
            String::new()
        };
        if let Some(existing) = self.engram.get_mut(&pref) {
            let mut cpr_updated = false;
            if !clean_cpr.is_empty() && existing.cpr_ref != clean_cpr {
                existing.cpr_ref = clean_cpr;
                cpr_updated = true;
            }
            if existing.source == "default" && source != "default" {
                existing.source = source.to_string();
            }
            return (false, cpr_updated, existing.clone());
        }
        let entry = EngramEntry {
            prefix_hex: hex3(pref),
            key: norm_key,
            gate: gate.to_string(),
            sutra: sutra.to_string(),
            cpr_ref: clean_cpr.clone(),
            source: source.to_string(),
            gana_opcode: gana_opcode % 28,
            hits: 0,
        };
        self.engram.insert(pref, entry.clone());
        (true, !clean_cpr.is_empty(), entry)
    }

    fn seed_from_sqlite(&mut self, zodiac_db: &Path) {
        if !zodiac_db.is_file() {
            return;
        }
        if let Ok(out) = Command::new("sqlite3")
            .args([
                "-separator",
                "\t",
                &zodiac_db.to_string_lossy(),
                "SELECT step_count, base_gana FROM agni_state WHERE id=1;",
            ])
            .output()
        {
            if out.status.success() {
                let txt = String::from_utf8_lossy(&out.stdout);
                if let Some(line) = txt.lines().next() {
                    let parts: Vec<&str> = line.split('\t').collect();
                    if parts.len() == 2 {
                        self.step_count = parts[0].trim().parse().unwrap_or(0);
                        self.base_gana = parts[1].trim().parse::<usize>().unwrap_or(0) % 28;
                    }
                }
            }
        }
        if let Ok(out) = Command::new("sqlite3")
            .args([
                "-separator",
                "\t",
                &zodiac_db.to_string_lossy(),
                "SELECT key_text, gate, gana_opcode, hits, COALESCE(cpr_ref,''), COALESCE(sutra,'鏡'), COALESCE(source,'default') FROM engram_anchors LIMIT 2048;",
            ])
            .output()
        {
            if out.status.success() {
                let txt = String::from_utf8_lossy(&out.stdout);
                for line in txt.lines() {
                    let parts: Vec<&str> = line.split('\t').collect();
                    if parts.len() >= 4 {
                        let key = parts[0].trim().to_string();
                        if key.is_empty() {
                            continue;
                        }
                        let gate = parts[1].trim().to_string();
                        let op = parts[2].trim().parse::<usize>().unwrap_or(0) % 28;
                        let hits = parts[3].trim().parse::<u64>().unwrap_or(0);
                        let raw_cpr = parts.get(4).map(|s| s.trim()).unwrap_or("");
                        let cpr_ref = if is_valid_cpr_pass(raw_cpr) {
                            raw_cpr.to_string()
                        } else {
                            String::new()
                        };
                        let sutra = parts
                            .get(5)
                            .map(|s| s.trim())
                            .filter(|s| !s.is_empty())
                            .unwrap_or_else(|| sutra_for_gate(&gate))
                            .to_string();
                        let source = parts
                            .get(6)
                            .map(|s| s.trim())
                            .filter(|s| !s.is_empty())
                            .unwrap_or("default")
                            .to_string();
                        let pref = engram_prefix3(&key);
                        self.engram.insert(
                            pref,
                            EngramEntry {
                                prefix_hex: hex3(pref),
                                key,
                                gate,
                                sutra,
                                cpr_ref,
                                source,
                                gana_opcode: op,
                                hits,
                            },
                        );
                    }
                }
            }
        }
        if let Ok(out) = Command::new("sqlite3")
            .args([
                "-separator",
                "\t",
                &zodiac_db.to_string_lossy(),
                "SELECT COUNT(*) FROM curiosity_probes;",
            ])
            .output()
        {
            if out.status.success() {
                self.probes_emitted = String::from_utf8_lossy(&out.stdout)
                    .trim()
                    .parse()
                    .unwrap_or(0);
            }
        }
    }

    fn react_to_frame(
        &mut self,
        topic: &str,
        src: &str,
        msg: &str,
        hop: u8,
    ) -> (
        u64,
        &'static str,
        Option<(String, String, String, usize, f64)>,
        Option<EngramEntry>,
    ) {
        let intent = format!("{topic} {msg}");
        let low = intent.to_lowercase();
        let pref = engram_prefix3(&intent);
        let engram_hit = if let Some(entry) = self.engram.get_mut(&pref) {
            entry.hits += 1;
            self.engram_hits += 1;
            Some(entry.clone())
        } else {
            None
        };

        self.step_count += 1;
        let gate_idx = ((self.step_count as usize) * 7) % 12;
        let mut gana_op = (self.base_gana + (self.step_count as usize) * 5) % 28;
        let tag: String = intent.chars().take(32).collect();
        if self.recent_keys.iter().any(|(g, t)| *g == gana_op && t == &tag) {
            gana_op = (gana_op + 7) % 28;
        }
        if self.recent_keys.len() >= 16 {
            self.recent_keys.pop_front();
        }
        self.recent_keys.push_back((gana_op, tag));

        let active_gana = engram_hit.as_ref().map(|e| e.gana_opcode).unwrap_or(gana_op);
        let gate_name = GATES[gate_idx].0;
        let mut probe_out = None;

        if src != "wm-zodiac" && src != "wm-unifyd" && hop < 3 {
            let anomaly = ["fail", "veto", "error", "reverted", "drop", "pour_warn"]
                .iter()
                .any(|k| low.contains(k));
            let d = sha256_bytes(&intent);
            let raw = d[..8].iter().map(|b| *b as f64).sum::<f64>() / (8.0 * 255.0);
            let dist = (0.10 + raw * 0.82).clamp(0.05, 0.95);
            let boost = if anomaly { 0.35 } else { 0.05 } + if engram_hit.is_none() { 0.15 } else { 0.0 };
            let sec = active_gana % 9;
            self.sector_tension[sec] += dist * 0.75 + boost;
            if self.sector_tension[sec] >= 0.60 && !self.sector_subdivided[sec] {
                self.sector_subdivided[sec] = true;
                self.probes_emitted += 1;
                let next_gana = (active_gana + 7) % 28;
                let cur_gana_name = GANAS[active_gana % 28];
                let next_gana_name = GANAS[next_gana];
                let next_gate = GATES[next_gana % 12].0;
                let probe_id = format!("probe-unifyd-{:04}", self.probes_emitted);
                let q = format!(
                    "How does {cur_gana_name} ({gate_name}) reconcile with 120deg-shifted {next_gana_name} ({next_gate})?"
                );
                probe_out = Some((
                    probe_id,
                    next_gate.to_string(),
                    q,
                    next_gana,
                    self.sector_tension[sec],
                ));
            }
        }

        (self.step_count, gate_name, probe_out, engram_hit)
    }
}

struct BusCore {
    next_seq: u64,
    buckets: HashMap<String, (f64, Instant)>,
    dedup_ring: VecDeque<(String, String)>,
    zodiac: ZodiacEngine,
}

struct UnifyState {
    subs: Mutex<Vec<SubEntry>>,
    core: Mutex<BusCore>,
    sql_tx: Option<Sender<String>>,
    zodiac_sql_tx: Option<Sender<String>>,
    next_sub_id: AtomicU64,
    pubs_total: AtomicU64,
    rpc_emits: AtomicU64,
    rpc_dropped: AtomicU64,
    fanout_sent: AtomicU64,
    fanout_dropped: AtomicU64,
    rejected_oversize: AtomicU64,
    soak_heartbeats: AtomicU64,
    stop: AtomicBool,
}

fn spawn_sqlite_writer(
    db_path: PathBuf,
    init_sql: &'static str,
) -> (Option<Sender<String>>, Option<thread::JoinHandle<()>>) {
    if let Some(parent) = db_path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    let Ok(mut child) = Command::new("sqlite3")
        .arg(&db_path)
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
    else {
        return (None, None);
    };
    let Some(mut stdin): Option<ChildStdin> = child.stdin.take() else {
        let _ = child.wait();
        return (None, None);
    };
    let _ = stdin.write_all(init_sql.as_bytes());
    let _ = stdin.flush();
    let (tx, rx) = mpsc::channel::<String>();
    let handle = thread::spawn(move || {
        while let Ok(stmt) = rx.recv() {
            if stdin.write_all(stmt.as_bytes()).is_err() {
                break;
            }
            let _ = stdin.flush();
        }
        let _ = stdin.write_all(b".quit\n");
        let _ = stdin.flush();
        let _ = child.wait();
    });
    (Some(tx), Some(handle))
}

fn query_max_seq(db_path: &Path) -> u64 {
    if !db_path.is_file() {
        return 0;
    }
    Command::new("sqlite3")
        .args([
            &db_path.to_string_lossy(),
            "SELECT COALESCE(MAX(seq), 0) FROM events;",
        ])
        .output()
        .ok()
        .filter(|o| o.status.success())
        .and_then(|o| String::from_utf8_lossy(&o.stdout).trim().parse::<u64>().ok())
        .unwrap_or(0)
}

#[inline]
fn topic_matches(filter: &str, topic: &str) -> bool {
    if filter == "*" || filter == topic {
        return true;
    }
    if let Some(prefix) = filter.strip_suffix(".*") {
        return topic == prefix || topic.starts_with(&format!("{prefix}."));
    }
    false
}

fn extract_topic(raw: &str) -> Option<String> {
    if let Some(idx) = raw.find("\"topic\":\"") {
        let rest = &raw[idx + 9..];
        if let Some(end) = rest.find('"') {
            return Some(rest[..end].to_string());
        }
    }
    serde_json::from_str::<Value>(raw)
        .ok()
        .and_then(|v| v.get("topic").and_then(|t| t.as_str()).map(|s| s.to_string()))
}

fn fanout(state: &UnifyState, topic: &str, raw_frame: &[u8]) {
    let mut wire = Vec::with_capacity(raw_frame.len() + 1);
    wire.extend_from_slice(raw_frame);
    wire.push(b'\n');

    let mut guard = match state.subs.lock() {
        Ok(g) => g,
        Err(p) => p.into_inner(),
    };
    let mut i = 0;
    while i < guard.len() {
        if !topic_matches(&guard[i].filter, topic) {
            i += 1;
            continue;
        }
        match guard[i].stream.write_all(&wire) {
            Ok(()) => {
                state.fanout_sent.fetch_add(1, Ordering::Relaxed);
                i += 1;
            }
            Err(e) if e.kind() == ErrorKind::WouldBlock => {
                state.fanout_dropped.fetch_add(1, Ordering::Relaxed);
                i += 1;
            }
            Err(_) => {
                guard.swap_remove(i);
            }
        }
    }
}

fn build_compact_frame(
    seq: u64,
    ts_ms: u64,
    topic: &str,
    src: &str,
    sutra: &str,
    prov: &str,
    sha: &str,
    cpr: &str,
    hop: u8,
    parent: Option<u64>,
    msg: &str,
    truncate: bool,
) -> Result<String, &'static str> {
    let mut m = msg.to_string();
    loop {
        let frame = json!({
            "v": 2,
            "seq": seq,
            "ts_ms": ts_ms,
            "topic": topic,
            "src": src,
            "sutra": sutra,
            "prov": prov,
            "sha": sha,
            "cpr": cpr,
            "hop": hop,
            "parent": parent,
            "msg": m,
        });
        let raw = serde_json::to_string(&frame).map_err(|_| "encode_error")?;
        if raw.len() <= MAX_FRAME_BYTES {
            return Ok(raw);
        }
        if !truncate || m.is_empty() {
            return Err("frame_exceeds_512_bytes");
        }
        let excess = raw.len() - MAX_FRAME_BYTES;
        let mut new_len = m.len().saturating_sub(excess + 4);
        while new_len > 0 && !m.is_char_boundary(new_len) {
            new_len -= 1;
        }
        m.truncate(new_len);
    }
}

fn emit_internal(state: &Arc<UnifyState>, req: &Value, allow_react: bool) -> Value {
    let topic = req["topic"].as_str().unwrap_or("").trim();
    let src = req["src"].as_str().unwrap_or("").trim();
    let msg = req["msg"].as_str().unwrap_or("").trim();
    let sutra = req["sutra"].as_str().unwrap_or("").trim();
    let prov = match req["prov"].as_str().unwrap_or("computed").trim() {
        "computed" => "computed",
        "fetched" => "fetched",
        "recalled" => "recalled",
        "testimony" => "testimony",
        _ => "computed",
    };
    let cpr = req["cpr"].as_str().unwrap_or("").trim();
    let hop_i = req["hop"].as_i64().unwrap_or(0);
    let parent = req["parent"].as_u64();
    let truncate = req["truncate"].as_bool().unwrap_or(true);

    if topic.is_empty() || src.is_empty() {
        return json!({"ok": false, "dropped": true, "reason": "topic_and_src_required"});
    }
    if !(0..=3).contains(&hop_i) {
        state.rpc_dropped.fetch_add(1, Ordering::Relaxed);
        return json!({"ok": false, "dropped": true, "reason": "hop_exceeds_3"});
    }
    let hop = hop_i as u8;
    if has_secret_or_cap(msg) || has_secret_or_cap(topic) {
        state.rpc_dropped.fetch_add(1, Ordering::Relaxed);
        return json!({"ok": false, "dropped": true, "reason": "secret_or_capability_scrubbed"});
    }

    let (regime, scale) = host_ashby_regime();
    if regime == "critical" && !is_priority_topic(topic) {
        state.rpc_dropped.fetch_add(1, Ordering::Relaxed);
        return json!({"ok": false, "dropped": true, "reason": "lakshmi_critical_throttle", "regime": regime});
    }
    if regime == "stressed" && !is_priority_topic(topic) {
        state.rpc_dropped.fetch_add(1, Ordering::Relaxed);
        return json!({"ok": false, "dropped": true, "reason": "lakshmi_stressed_throttle", "regime": regime});
    }

    let sha = sha256_hex16(&format!("{topic}|{src}|{msg}|{cpr}"));
    let ts_ms = now_ms();

    let (seq, raw_frame, causal_probe) = {
        let mut core = match state.core.lock() {
            Ok(g) => g,
            Err(p) => p.into_inner(),
        };
        // Dedup check against last 1,024 frames of same topic
        if core.dedup_ring.iter().any(|(t, s)| t == topic && s == &sha) {
            state.rpc_dropped.fetch_add(1, Ordering::Relaxed);
            return json!({"ok": false, "dropped": true, "reason": "dedup_hash_collision", "sha": sha});
        }
        // Per src|topic token bucket
        let bkey = format!("{src}|{topic}");
        let now_inst = Instant::now();
        let entry = core.buckets.entry(bkey).or_insert((BUCKET_CAP, now_inst));
        let dt = now_inst.duration_since(entry.1).as_secs_f64();
        let refill = BUCKET_REFILL_PER_S * scale.max(0.25);
        entry.0 = (entry.0 + dt * refill).min(BUCKET_CAP);
        entry.1 = now_inst;
        if entry.0 < 1.0 && !is_priority_topic(topic) {
            state.rpc_dropped.fetch_add(1, Ordering::Relaxed);
            return json!({"ok": false, "dropped": true, "reason": "rate_limited", "regime": regime});
        }
        entry.0 = (entry.0 - 1.0).max(0.0);

        let seq = core.next_seq;
        let raw_frame = match build_compact_frame(
            seq, ts_ms, topic, src, sutra, prov, &sha, cpr, hop, parent, msg, truncate,
        ) {
            Ok(f) => f,
            Err(reason) => {
                state.rejected_oversize.fetch_add(1, Ordering::Relaxed);
                return json!({"ok": false, "dropped": true, "reason": reason});
            }
        };
        core.next_seq += 1;
        if core.dedup_ring.len() >= DEDUP_RING_CAP {
            core.dedup_ring.pop_front();
        }
        core.dedup_ring.push_back((topic.to_string(), sha.clone()));

        let causal_probe = if allow_react {
            let (step_n, _gate, probe_opt, engram_hit_entry) =
                core.zodiac.react_to_frame(topic, src, msg, hop);
            if let Some(ref ztx) = state.zodiac_sql_tx {
                let mut sql = format!(
                    "INSERT INTO agni_state(id,step_count,base_gana,recent_json,updated_ms) VALUES(1,{step_n},{},'[]',{ts_ms}) \
                     ON CONFLICT(id) DO UPDATE SET step_count=excluded.step_count,updated_ms=excluded.updated_ms;\n",
                    core.zodiac.base_gana
                );
                if let Some(ref hit_entry) = engram_hit_entry {
                    sql.push_str(&engram_hit_sql(hit_entry));
                }
                if let Some((ref pid, ref pgate, ref pq, pgana, ptens)) = probe_opt {
                    sql.push_str(&format!(
                        "INSERT OR IGNORE INTO curiosity_probes(probe_id,address_json,phase_shift_deg,epistemic_tension,\
                         unasked_question,suggested_gana_opcode,suggested_gate,provenance,write_authority,status,resolved_cpr) \
                         VALUES({},'[0,0]',60.0,{ptens:.4},{},{pgana},{},'recalled',0,'open','');\n",
                        sql_quote(pid),
                        sql_quote(pq),
                        sql_quote(pgate),
                    ));
                }
                let _ = ztx.send(sql);
            }
            probe_opt
        } else {
            None
        };
        (seq, raw_frame, causal_probe)
    };

    state.rpc_emits.fetch_add(1, Ordering::Relaxed);
    state.pubs_total.fetch_add(1, Ordering::Relaxed);

    if let Some(ref tx) = state.sql_tx {
        let parent_sql = parent.map(|p| p.to_string()).unwrap_or_else(|| "NULL".to_string());
        let stmt = format!(
            "INSERT OR REPLACE INTO events(seq,ts_ms,topic,src,sutra,prov,sha,cpr,hop,parent,msg) \
             VALUES({seq},{ts_ms},{},{},{},{},{},{},{hop},{parent_sql},{});\n",
            sql_quote(topic),
            sql_quote(src),
            sql_quote(sutra),
            sql_quote(prov),
            sql_quote(&sha),
            sql_quote(cpr),
            sql_quote(msg),
        );
        let _ = tx.send(stmt);
    }

    fanout(state, topic, raw_frame.as_bytes());

    if let Some((pid, pgate, pq, _, _)) = causal_probe {
        let probe_req = json!({
            "topic": "zodiac.probe",
            "src": "wm-unifyd",
            "sutra": "生",
            "prov": "recalled",
            "hop": (hop as i64) + 1,
            "parent": seq,
            "truncate": true,
            "msg": format!("{pid} gate={pgate} q={}", pq.chars().take(120).collect::<String>()),
        });
        let _ = emit_internal(state, &probe_req, false);
    }

    json!({
        "ok": true,
        "dropped": false,
        "seq": seq,
        "sha": sha,
        "regime": regime,
        "bytes": raw_frame.len(),
        "daemon": "wm-unifyd",
    })
}

fn zodiac_status_json(state: &UnifyState) -> String {
    let (regime, _) = host_ashby_regime();
    let core = match state.core.lock() {
        Ok(g) => g,
        Err(p) => p.into_inner(),
    };
    let gate_idx = ((core.zodiac.step_count as usize) * 7) % 12;
    let angle = ((core.zodiac.step_count as f64) * AGNI_STRIDE_DEG) % 360.0;
    let subs = state.subs.lock().map(|g| g.len()).unwrap_or(0);
    json!({
        "ok": true,
        "daemon": "wm-unifyd",
        "regime": regime,
        "next_seq": core.next_seq,
        "subs": subs,
        "pubs_total": state.pubs_total.load(Ordering::Relaxed),
        "rpc_emits": state.rpc_emits.load(Ordering::Relaxed),
        "rpc_dropped": state.rpc_dropped.load(Ordering::Relaxed),
        "fanout_sent": state.fanout_sent.load(Ordering::Relaxed),
        "fanout_dropped": state.fanout_dropped.load(Ordering::Relaxed),
        "soak_heartbeats": state.soak_heartbeats.load(Ordering::Relaxed),
        "agni": {
            "step": core.zodiac.step_count,
            "angle_deg": (angle * 10000.0).round() / 10000.0,
            "gate": GATES[gate_idx].0,
            "seat": GATES[gate_idx].1,
            "sutra": GATES[gate_idx].2,
        },
        "engram": {
            "anchors": core.zodiac.engram.len(),
            "hits": core.zodiac.engram_hits,
        },
        "probes_emitted": core.zodiac.probes_emitted,
    })
    .to_string()
}

fn handle_broker_client(stream: UnixStream, state: Arc<UnifyState>) {
    let mut sub_id: Option<u64> = None;
    let write_clone = match stream.try_clone() {
        Ok(c) => c,
        Err(_) => return,
    };
    let mut reader = BufReader::with_capacity(8192, stream);
    let mut line = String::with_capacity(640);

    loop {
        line.clear();
        match reader.read_line(&mut line) {
            Ok(0) => break,
            Ok(_) => {
                let trimmed = line.trim();
                if trimmed.is_empty() {
                    continue;
                }
                if trimmed == "PING" {
                    let mut w = &write_clone;
                    if w.write_all(b"PONG\n").is_err() {
                        break;
                    }
                } else if trimmed == "STATS" || trimmed == "ZODIAC_STATUS" {
                    let resp = format!("{}\n", zodiac_status_json(&state));
                    let mut w = &write_clone;
                    if w.write_all(resp.as_bytes()).is_err() {
                        break;
                    }
                } else if let Some(filter_raw) = trimmed.strip_prefix("SUB ") {
                    let filter = filter_raw.trim();
                    let filter = if filter.is_empty() { "*" } else { filter };
                    if let Ok(sub_stream) = write_clone.try_clone() {
                        let _ = sub_stream.set_nonblocking(true);
                        let id = state.next_sub_id.fetch_add(1, Ordering::Relaxed);
                        let mut guard = match state.subs.lock() {
                            Ok(g) => g,
                            Err(p) => p.into_inner(),
                        };
                        if let Some(old_id) = sub_id {
                            guard.retain(|e| e.id != old_id);
                        }
                        guard.push(SubEntry {
                            id,
                            filter: filter.to_string(),
                            stream: sub_stream,
                        });
                        sub_id = Some(id);
                    }
                } else if let Some(payload_raw) = trimmed.strip_prefix("PUB ") {
                    let frame = payload_raw.trim();
                    if frame.is_empty() {
                        continue;
                    }
                    if frame.len() > MAX_FRAME_BYTES {
                        state.rejected_oversize.fetch_add(1, Ordering::Relaxed);
                        continue;
                    }
                    if let Some(topic) = extract_topic(frame) {
                        state.pubs_total.fetch_add(1, Ordering::Relaxed);
                        fanout(&state, &topic, frame.as_bytes());
                    }
                }
            }
            Err(e) if e.kind() == ErrorKind::Interrupted => continue,
            Err(e) if e.kind() == ErrorKind::WouldBlock => {
                thread::sleep(Duration::from_millis(5));
                continue;
            }
            Err(_) => break,
        }
    }

    if let Some(id) = sub_id {
        if let Ok(mut guard) = state.subs.lock() {
            guard.retain(|e| e.id != id);
        }
    }
}

fn handle_rpc_client(mut stream: UnixStream, state: Arc<UnifyState>) {
    let _ = stream.set_read_timeout(Some(Duration::from_secs(2)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(2)));
    let mut reader = BufReader::new(match stream.try_clone() {
        Ok(c) => c,
        Err(_) => return,
    });
    let mut line = String::with_capacity(1024);
    if reader.read_line(&mut line).unwrap_or(0) == 0 {
        return;
    }
    let trimmed = line.trim();
    let resp = if trimmed == "PING" {
        "PONG".to_string()
    } else if trimmed == "STATS" || trimmed == "ZODIAC_STATUS" {
        zodiac_status_json(&state)
    } else {
        match serde_json::from_str::<Value>(trimmed) {
            Ok(req) => emit_internal(&state, &req, true).to_string(),
            Err(_) => json!({"ok": false, "dropped": true, "reason": "invalid_json"}).to_string(),
        }
    };
    let _ = stream.write_all(resp.as_bytes());
    let _ = stream.write_all(b"\n");
    let _ = stream.flush();
}

fn poll_vps_soak_once(state: &Arc<UnifyState>, ssh_alias: &str, last_total: &mut u64) {
    let home = env::var("HOME").unwrap_or_default();
    let mandala_ctl = PathBuf::from(&home).join(".local/bin/mandala-ctl");
    let bin = if mandala_ctl.is_file() {
        mandala_ctl.to_string_lossy().into_owned()
    } else {
        "mandala-ctl".to_string()
    };
    let out = match Command::new(&bin)
        .args(["soak-status", "--vps-ssh", ssh_alias, "--ssh-timeout", "6"])
        .output()
    {
        Ok(o) if o.status.success() => o.stdout,
        _ => return,
    };
    let v: Value = match serde_json::from_slice(&out) {
        Ok(val) => val,
        Err(_) => return,
    };
    let local_c = v["sources"]["local"]["total_completed_cycles"].as_u64().unwrap_or(0);
    let local_f = v["sources"]["local"]["total_failed_cycles"].as_u64().unwrap_or(0);
    let vps_c = v["sources"]["vps"]["total_completed_cycles"].as_u64().unwrap_or(0);
    let vps_f = v["sources"]["vps"]["total_failed_cycles"].as_u64().unwrap_or(0);
    let combined_c = local_c + vps_c;
    let combined_f = local_f + vps_f;
    if combined_c == 0 || combined_c == *last_total {
        return;
    }
    *last_total = combined_c;
    let local_usd = v["sources"]["local"]["total_usd_minor"].as_u64().unwrap_or(0);
    let vps_usd = v["sources"]["vps"]["total_usd_minor"].as_u64().unwrap_or(0);
    let usd_total = local_usd + vps_usd;
    let vps_p50 = v["sources"]["vps"]["latest_p50_ms"].as_f64().unwrap_or(0.0);
    let zero_drift = v["sources"]["local"]["all_zero_host_drift"].as_bool().unwrap_or(false)
        && v["sources"]["vps"]["all_zero_host_drift"].as_bool().unwrap_or(false);
    let healthy = v["healthy"].as_bool().unwrap_or(false);
    let stmt_sha = v["sources"]["vps"]["latest_statement_sha256"]
        .as_str()
        .unwrap_or("")
        .trim_start_matches("sha256:");
    let cpr = if stmt_sha.len() >= 16 {
        format!("{}:{}", &stmt_sha[..16], if healthy && zero_drift { "pass" } else { "fail" })
    } else {
        String::new()
    };
    let msg = format!(
        "combined={combined_c}/{combined_f} (local={local_c} vps={vps_c}@{vps_p50:.1}ms) usd={usd_total} zero_drift={zero_drift}"
    );
    let req = json!({
        "topic": "soak.vps_heartbeat",
        "src": "wm-unifyd",
        "sutra": "證",
        "prov": "fetched",
        "cpr": cpr,
        "hop": 0,
        "truncate": true,
        "msg": msg,
    });
    let res = emit_internal(state, &req, true);
    if res["ok"].as_bool().unwrap_or(false) {
        state.soak_heartbeats.fetch_add(1, Ordering::Relaxed);
    }
}

fn prepare_socket(sock_path: &Path) -> std::io::Result<UnixListener> {
    if let Some(parent) = sock_path.parent() {
        fs::create_dir_all(parent)?;
    }
    if sock_path.exists() {
        let _ = fs::remove_file(sock_path);
    }
    let listener = UnixListener::bind(sock_path)?;
    let _ = fs::set_permissions(sock_path, fs::Permissions::from_mode(0o600));
    Ok(listener)
}

fn default_runtime_sock(env_key: &str, name: &str) -> PathBuf {
    if let Ok(v) = env::var(env_key) {
        if !v.trim().is_empty() {
            return PathBuf::from(v.trim());
        }
    }
    if let Ok(xdg) = env::var("XDG_RUNTIME_DIR") {
        if !xdg.trim().is_empty() {
            return PathBuf::from(xdg.trim()).join("whitemagic").join(name);
        }
    }
    PathBuf::from(format!("/tmp/whitemagic-{name}"))
}

fn default_data_db(env_key: &str, name: &str) -> PathBuf {
    if let Ok(v) = env::var(env_key) {
        if !v.trim().is_empty() {
            return PathBuf::from(v.trim());
        }
    }
    let home = env::var("HOME").unwrap_or_else(|_| "/tmp".to_string());
    PathBuf::from(home).join(".local/share/whitemagic").join(name)
}

const INIT_BUS_SQL: &str = "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA busy_timeout=4000;\n\
    CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY AUTOINCREMENT, ts_ms INTEGER NOT NULL, \
    topic TEXT NOT NULL, src TEXT NOT NULL, sutra TEXT NOT NULL DEFAULT '', prov TEXT NOT NULL, \
    sha TEXT NOT NULL, cpr TEXT NOT NULL DEFAULT '', hop INTEGER NOT NULL, parent INTEGER, msg TEXT NOT NULL);\n";

const INIT_ZODIAC_SQL: &str = "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA busy_timeout=4000;\n\
    CREATE TABLE IF NOT EXISTS agni_state (id INTEGER PRIMARY KEY CHECK (id = 1), step_count INTEGER NOT NULL DEFAULT 0, \
    base_gana INTEGER NOT NULL DEFAULT 0, recent_json TEXT NOT NULL DEFAULT '[]', updated_ms INTEGER NOT NULL DEFAULT 0);\n\
    CREATE TABLE IF NOT EXISTS engram_anchors (prefix_hex TEXT PRIMARY KEY, key_text TEXT NOT NULL, \
    gate TEXT NOT NULL, gana_opcode INTEGER NOT NULL, sutra TEXT NOT NULL, version TEXT NOT NULL, \
    cpr_ref TEXT NOT NULL DEFAULT '', confidence REAL NOT NULL DEFAULT 0.992, hits INTEGER NOT NULL DEFAULT 0, \
    source TEXT NOT NULL DEFAULT 'default');\n\
    CREATE TABLE IF NOT EXISTS curiosity_sectors (sector_id INTEGER PRIMARY KEY, address_json TEXT NOT NULL, \
    poincare_radius REAL NOT NULL, tension REAL NOT NULL, subdivided INTEGER NOT NULL, awakened_0star INTEGER NOT NULL);\n\
    CREATE TABLE IF NOT EXISTS curiosity_probes (probe_id TEXT PRIMARY KEY, address_json TEXT NOT NULL, \
    phase_shift_deg REAL NOT NULL, epistemic_tension REAL NOT NULL, unasked_question TEXT NOT NULL, \
    suggested_gana_opcode INTEGER NOT NULL, suggested_gate TEXT NOT NULL, provenance TEXT NOT NULL DEFAULT 'recalled', \
    write_authority INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'open', resolved_cpr TEXT NOT NULL DEFAULT '');\n\
    CREATE TABLE IF NOT EXISTS engram_reuse (key_hash TEXT PRIMARY KEY, key_text TEXT NOT NULL, source TEXT NOT NULL, \
    reuse_count INTEGER NOT NULL DEFAULT 0, cpr_ref TEXT NOT NULL DEFAULT '', gate TEXT NOT NULL DEFAULT 'fermentation', \
    gana_opcode INTEGER NOT NULL DEFAULT 9, sutra TEXT NOT NULL DEFAULT '鏡', promoted INTEGER NOT NULL DEFAULT 0, \
    updated_ms INTEGER NOT NULL DEFAULT 0);\n";

struct IdleConfig {
    zodiac_db: PathBuf,
    bus_db: PathBuf,
    sim_ledger: PathBuf,
    waterfall_root: PathBuf,
    vitals_path: PathBuf,
    mandala_dir: PathBuf,
    verify_bin: Option<PathBuf>,
    ashby_override: Option<&'static str>,
}

fn find_continuity_verify_bin() -> Option<PathBuf> {
    if let Ok(v) = env::var("WM_CONTINUITY_VERIFY_BIN") {
        let p = PathBuf::from(v.trim());
        if p.is_file() {
            return Some(p);
        }
    }
    let home = env::var("HOME").unwrap_or_else(|_| "/tmp".to_string());
    let home_p = PathBuf::from(&home);
    for cand in [
        home_p.join(".local/share/mandala/bin/continuity-receipt-verify"),
        home_p.join(".local/bin/continuity-receipt-verify"),
    ] {
        if cand.is_file() {
            return Some(cand);
        }
    }
    if let Ok(path_env) = env::var("PATH") {
        for dir in env::split_paths(&path_env) {
            let p = dir.join("continuity-receipt-verify");
            if p.is_file() {
                return Some(p);
            }
        }
    }
    None
}

impl IdleConfig {
    fn from_env(zodiac_db: PathBuf, bus_db: PathBuf) -> Self {
        let home = env::var("HOME").unwrap_or_else(|_| "/tmp".to_string());
        let home_p = PathBuf::from(&home);
        let sim_ledger = env::var("WM_SIM_LEDGER")
            .ok()
            .filter(|s| !s.trim().is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(|| home_p.join(".local/share/whitemagic/sim_ledger.jsonl"));
        let waterfall_root = env::var("WM_WATERFALL_ROOT")
            .ok()
            .filter(|s| !s.trim().is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(|| home_p.join(".local/share/whitemagic/waterfall"));
        let vitals_path = env::var("WM_LAKSHMI_VITALS")
            .ok()
            .filter(|s| !s.trim().is_empty())
            .map(PathBuf::from)
            .or_else(|| {
                env::var("WM_HANDOFF_CACHE_DIR")
                    .ok()
                    .filter(|s| !s.trim().is_empty())
                    .map(|s| PathBuf::from(s).join("vitals.json"))
            })
            .unwrap_or_default();
        let mandala_dir = env::var("WM_MANDALA_RECEIPTS_DIR")
            .ok()
            .filter(|s| !s.trim().is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(|| home_p.join(".local/share/mandala"));
        Self {
            zodiac_db,
            bus_db,
            sim_ledger,
            waterfall_root,
            vitals_path,
            mandala_dir,
            verify_bin: find_continuity_verify_bin(),
            ashby_override: None,
        }
    }
}

#[derive(Default)]
struct IdleTracker {
    file_sigs: HashMap<PathBuf, (u64, u128)>,
    receipt_cache: HashMap<PathBuf, (u128, Option<String>)>,
}

#[derive(Default, Debug)]
struct IdleCycleStats {
    skipped: bool,
    regime: &'static str,
    engrams_added: usize,
    engrams_updated: usize,
    probes_checked: usize,
    probes_resolved: usize,
}

fn file_sig(p: &Path) -> Option<(u64, u128)> {
    let meta = fs::metadata(p).ok()?;
    if !meta.is_file() {
        return None;
    }
    let mtime_ns = meta
        .modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    Some((meta.len(), mtime_ns))
}

fn effective_idle_regime(host_regime: &'static str, vitals_path: &Path) -> &'static str {
    if host_regime != "nominal" {
        return host_regime;
    }
    if vitals_path.as_os_str().is_empty() {
        return "nominal";
    }
    if let Ok(meta) = fs::metadata(vitals_path) {
        if meta.is_file() {
            if let Ok(mtime) = meta.modified() {
                let age = SystemTime::now()
                    .duration_since(mtime)
                    .unwrap_or_else(|_| Duration::from_secs(9999));
                if age < Duration::from_secs(300) {
                    if let Ok(raw) = fs::read_to_string(vitals_path) {
                        if let Ok(v) = serde_json::from_str::<Value>(&raw) {
                            if let Some(r) = v.get("regime").and_then(|x| x.as_str()) {
                                match r.trim() {
                                    "nominal" | "" => {}
                                    "conserving" => return "conserving",
                                    "stressed" => return "stressed",
                                    "critical" => return "critical",
                                    _ => return "non_nominal",
                                }
                            }
                        }
                    }
                }
            }
        }
    }
    "nominal"
}

struct SyncCandidate {
    key: String,
    gate: &'static str,
    gana_op: usize,
    sutra: &'static str,
    cpr_ref: String,
    source: &'static str,
}

fn parse_sim_ledger_sync(sim_path: &Path) -> Vec<SyncCandidate> {
    let mut out = Vec::new();
    let Ok(f) = fs::File::open(sim_path) else {
        return out;
    };
    let reader = BufReader::new(f);
    for line in reader.lines().map_while(Result::ok) {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let Ok(rec) = serde_json::from_str::<Value>(trimmed) else {
            continue;
        };
        if rec.get("event").and_then(|v| v.as_str()) != Some("experiment") {
            continue;
        }
        let grp = rec
            .get("problem_group")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .trim();
        if grp.is_empty() {
            continue;
        }
        let dom = rec
            .get("domain")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .trim();
        let status = rec
            .get("status")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .trim();
        let obs = rec
            .get("observed_outcome")
            .and_then(|v| v.as_str())
            .unwrap_or("");
        let cpr_field = rec.get("cpr").and_then(|v| v.as_str()).unwrap_or("");
        let cpr_pass = if is_valid_cpr_pass(cpr_field) {
            cpr_field.trim().to_string()
        } else {
            extract_cpr_pass_from_text(cpr_field)
                .or_else(|| extract_cpr_pass_from_text(obs))
                .unwrap_or_default()
        };
        let (gate, gana_op, sutra) = gate_gana_for_key(grp);
        let source = if status == "reverted" || status == "failed" || status == "failure" {
            "sim_failure"
        } else {
            "sim_lesson"
        };
        out.push(SyncCandidate {
            key: grp.to_string(),
            gate,
            gana_op,
            sutra,
            cpr_ref: cpr_pass.clone(),
            source,
        });
        if !dom.is_empty() {
            out.push(SyncCandidate {
                key: format!("{dom}/{grp}"),
                gate,
                gana_op,
                sutra,
                cpr_ref: cpr_pass,
                source,
            });
        }
    }
    out
}

fn extract_backtick_or_prefix(line: &str) -> String {
    let after = line.trim_start_matches('-').trim_start();
    if let Some(rest) = after.strip_prefix('`') {
        if let Some(end) = rest.find('`') {
            return rest[..end].trim().to_string();
        }
    }
    after.chars().take(48).collect::<String>().trim().to_string()
}

fn parse_waterfall_crystal_sync(crystal_path: &Path) -> Vec<SyncCandidate> {
    let mut out = Vec::new();
    let Ok(f) = fs::File::open(crystal_path) else {
        return out;
    };
    let reader = BufReader::new(f);
    let mut section = "";
    for line in reader.lines().map_while(Result::ok) {
        let s = line.trim();
        if s.contains("[WATERFALL_INVARIANTS]") {
            section = "waterfall_invariant";
            continue;
        }
        if s.contains("[DO_NOT_REPEAT]") {
            section = "waterfall_antipattern";
            continue;
        }
        if s.starts_with("## ") || s.starts_with("### ") {
            section = "";
            continue;
        }
        if !section.is_empty() && s.starts_with("- ") {
            let key = extract_backtick_or_prefix(s);
            if key.is_empty() {
                continue;
            }
            let cpr_pass = extract_cpr_pass_from_text(s).unwrap_or_default();
            let (gate, gana_op, sutra) = gate_gana_for_key(&key);
            out.push(SyncCandidate {
                key,
                gate,
                gana_op,
                sutra,
                cpr_ref: cpr_pass,
                source: section,
            });
        }
    }
    out
}

fn extract_probe_keywords(question: &str) -> Vec<String> {
    const STOP: &[&str] = &[
        "how", "does", "with", "the", "and", "for", "from", "into", "reconcile", "120deg",
        "shifted", "what", "why", "when", "which", "that", "this", "are", "was", "were",
    ];
    let mut kws = Vec::new();
    let mut cur = String::new();
    for ch in question.chars() {
        if ch.is_ascii_alphanumeric() || ch == '_' || ch == '-' {
            cur.push(ch.to_ascii_lowercase());
        } else if !cur.is_empty() {
            if cur.len() >= 3 && !STOP.contains(&cur.as_str()) && !kws.contains(&cur) {
                kws.push(cur.clone());
            }
            cur.clear();
        }
    }
    if !cur.is_empty() && cur.len() >= 3 && !STOP.contains(&cur.as_str()) && !kws.contains(&cur) {
        kws.push(cur);
    }
    kws
}

fn collect_mandala_json_files(dir: &Path, depth: u8, out: &mut Vec<PathBuf>) {
    if out.len() >= 16 || !dir.is_dir() {
        return;
    }
    let Ok(entries) = fs::read_dir(dir) else {
        return;
    };
    for ent in entries.flatten() {
        if out.len() >= 16 {
            break;
        }
        let p = ent.path();
        if p.is_dir() {
            if depth < 2 {
                collect_mandala_json_files(&p, depth + 1, out);
            }
            continue;
        }
        if p.extension().and_then(|e| e.to_str()) != Some("json") {
            continue;
        }
        let fname = p.file_name().and_then(|n| n.to_str()).unwrap_or("");
        if matches!(fname, "gate_lite_telemetry.json" | "kekkai_stats.json") {
            continue;
        }
        if let Ok(meta) = fs::metadata(&p) {
            if meta.len() > 0 && meta.len() <= 524_288 {
                out.push(p);
            }
        }
    }
}

fn gather_cpr_pass_evidence(
    cfg: &IdleConfig,
    tracker: &mut IdleTracker,
) -> Vec<(String, String)> {
    let mut evidence: Vec<(String, String)> = Vec::new();

    // 1. engram_anchors in zodiac_state.db
    if cfg.zodiac_db.is_file() {
        if let Ok(out) = Command::new("sqlite3")
            .args([
                "-separator",
                "\t",
                &cfg.zodiac_db.to_string_lossy(),
                "SELECT replace(replace(key_text,char(10),' '),char(9),' '), gate, cpr_ref \
                 FROM engram_anchors WHERE cpr_ref LIKE '%:pass' LIMIT 256;",
            ])
            .output()
        {
            if out.status.success() {
                for line in String::from_utf8_lossy(&out.stdout).lines() {
                    let parts: Vec<&str> = line.split('\t').collect();
                    if parts.len() >= 3 && is_valid_cpr_pass(parts[2]) {
                        evidence.push((
                            parts[2].trim().to_string(),
                            format!("{} {}", parts[0], parts[1]),
                        ));
                    }
                }
            }
        }
    }

    // 2. ganying_v2.db events
    if cfg.bus_db.is_file() {
        if let Ok(out) = Command::new("sqlite3")
            .args([
                "-separator",
                "\t",
                &cfg.bus_db.to_string_lossy(),
                "SELECT topic, replace(replace(msg,char(10),' '),char(9),' '), cpr \
                 FROM events WHERE cpr LIKE '%:pass' ORDER BY seq DESC LIMIT 64;",
            ])
            .output()
        {
            if out.status.success() {
                for line in String::from_utf8_lossy(&out.stdout).lines() {
                    let parts: Vec<&str> = line.split('\t').collect();
                    if parts.len() >= 3 && is_valid_cpr_pass(parts[2]) {
                        evidence.push((
                            parts[2].trim().to_string(),
                            format!("{} {}", parts[0], parts[1]),
                        ));
                    }
                }
            }
        }
    }

    // 3. sim_ledger.jsonl
    if cfg.sim_ledger.is_file() {
        if let Ok(f) = fs::File::open(&cfg.sim_ledger) {
            for line in BufReader::new(f).lines().map_while(Result::ok) {
                let t = line.trim();
                if t.is_empty() {
                    continue;
                }
                let Ok(rec) = serde_json::from_str::<Value>(t) else {
                    continue;
                };
                let grp = rec.get("problem_group").and_then(|v| v.as_str()).unwrap_or("");
                let dom = rec.get("domain").and_then(|v| v.as_str()).unwrap_or("");
                let obs = rec.get("observed_outcome").and_then(|v| v.as_str()).unwrap_or("");
                let cpr_f = rec.get("cpr").and_then(|v| v.as_str()).unwrap_or("");
                let cpr_opt = if is_valid_cpr_pass(cpr_f) {
                    Some(cpr_f.trim().to_string())
                } else {
                    extract_cpr_pass_from_text(cpr_f).or_else(|| extract_cpr_pass_from_text(obs))
                };
                if let Some(cpr) = cpr_opt {
                    evidence.push((cpr, format!("{grp} {dom} {obs}")));
                }
            }
        }
    }

    // 4. Local Mandala KVM / soak CPR receipts verified via continuity-receipt-verify
    if cfg.mandala_dir.is_dir() {
        if let Some(ref verifier) = cfg.verify_bin {
            let mut files = Vec::new();
            collect_mandala_json_files(&cfg.mandala_dir, 0, &mut files);
            for path in files {
                let Some((_, mtime_ns)) = file_sig(&path) else {
                    continue;
                };
                let cpr_opt = if let Some((cached_m, cached_res)) = tracker.receipt_cache.get(&path) {
                    if *cached_m == mtime_ns {
                        cached_res.clone()
                    } else {
                        None
                    }
                } else {
                    None
                };
                let resolved = if tracker
                    .receipt_cache
                    .get(&path)
                    .map(|(m, _)| *m == mtime_ns)
                    .unwrap_or(false)
                {
                    cpr_opt
                } else {
                    let res = fs::read(&path).ok().and_then(|bytes| {
                        let sha16 = sha256_hex16_bytes(&bytes);
                        let out = Command::new(verifier).arg(&path).output().ok()?;
                        if out.status.success() {
                            Some(format!("{sha16}:pass"))
                        } else {
                            None
                        }
                    });
                    tracker.receipt_cache.insert(path.clone(), (mtime_ns, res.clone()));
                    res
                };
                if let Some(cpr) = resolved {
                    let snip = fs::read_to_string(&path)
                        .map(|s| s.chars().take(4096).collect::<String>())
                        .unwrap_or_default();
                    evidence.push((cpr, format!("{} {}", path.display(), snip)));
                }
            }
        }
    }

    evidence
}

fn evidence_matches_probe(
    ev_text: &str,
    probe_id: &str,
    suggested_gate: &str,
    keywords: &[String],
) -> bool {
    let ev_low = ev_text.to_lowercase();
    let gate_low = suggested_gate.trim().to_lowercase();
    if !gate_low.is_empty() && ev_low.contains(&gate_low) {
        return true;
    }
    let pid_low = probe_id.trim().to_lowercase();
    if !pid_low.is_empty() && ev_low.contains(&pid_low) {
        return true;
    }
    keywords.iter().any(|kw| ev_low.contains(kw))
}

fn run_idle_cycle_once(
    state: &Arc<UnifyState>,
    cfg: &IdleConfig,
    tracker: &mut IdleTracker,
) -> IdleCycleStats {
    let host_regime = cfg.ashby_override.unwrap_or_else(|| host_ashby_regime().0);
    let regime = effective_idle_regime(host_regime, &cfg.vitals_path);
    if regime != "nominal" {
        return IdleCycleStats {
            skipped: true,
            regime,
            ..Default::default()
        };
    }

    let mut stats = IdleCycleStats {
        skipped: false,
        regime,
        ..Default::default()
    };

    // b) Automatic SIM/Waterfall -> Engram O(1) Sync on mtime/size change
    let mut candidates: Vec<SyncCandidate> = Vec::new();
    if let Some(sig) = file_sig(&cfg.sim_ledger) {
        if tracker.file_sigs.get(&cfg.sim_ledger) != Some(&sig) {
            candidates.extend(parse_sim_ledger_sync(&cfg.sim_ledger));
            tracker.file_sigs.insert(cfg.sim_ledger.clone(), sig);
        }
    }
    if cfg.waterfall_root.is_dir() {
        if let Ok(entries) = fs::read_dir(&cfg.waterfall_root) {
            for ent in entries.flatten() {
                let p = ent.path();
                if !p.is_dir() {
                    continue;
                }
                let crystal = p.join("LATEST_TURN0_CRYSTAL.md");
                if let Some(sig) = file_sig(&crystal) {
                    if tracker.file_sigs.get(&crystal) != Some(&sig) {
                        candidates.extend(parse_waterfall_crystal_sync(&crystal));
                        tracker.file_sigs.insert(crystal, sig);
                    }
                }
            }
        }
    }

    if !candidates.is_empty() {
        let mut upsert_sql = String::new();
        let total_engrams = {
            let mut core = match state.core.lock() {
                Ok(g) => g,
                Err(p) => p.into_inner(),
            };
            for c in candidates {
                let (is_new, cpr_upd, entry) = core.zodiac.register_engram(
                    &c.key,
                    c.gate,
                    c.gana_op,
                    c.sutra,
                    &c.cpr_ref,
                    c.source,
                );
                if is_new {
                    stats.engrams_added += 1;
                } else if cpr_upd {
                    stats.engrams_updated += 1;
                }
                if is_new || cpr_upd {
                    upsert_sql.push_str(&engram_upsert_sql(&entry));
                }
            }
            core.zodiac.engram.len()
        };
        if !upsert_sql.is_empty() {
            if let Some(ref ztx) = state.zodiac_sql_tx {
                let _ = ztx.send(upsert_sql);
            }
        }
        if stats.engrams_added > 0 {
            let sync_req = json!({
                "topic": "zodiac.engram_sync",
                "src": "wm-unifyd",
                "sutra": "鏡",
                "prov": "computed",
                "hop": 0,
                "truncate": true,
                "msg": format!(
                    "new={} updated={} total={}",
                    stats.engrams_added, stats.engrams_updated, total_engrams
                ),
            });
            let _ = emit_internal(state, &sync_req, false);
        }
    }

    // c) Idle Curiosity Probe Evaluation + KVM CPR Resolution (Intrinsic CPR Gate <16hex>:pass)
    let mut open_probes: Vec<(String, String, usize, String)> = Vec::new();
    if cfg.zodiac_db.is_file() {
        if let Ok(out) = Command::new("sqlite3")
            .args([
                "-separator",
                "\t",
                &cfg.zodiac_db.to_string_lossy(),
                "SELECT probe_id, suggested_gate, suggested_gana_opcode, \
                 replace(replace(unasked_question,char(10),' '),char(9),' ') \
                 FROM curiosity_probes WHERE status='open' LIMIT 2;",
            ])
            .output()
        {
            if out.status.success() {
                for line in String::from_utf8_lossy(&out.stdout).lines() {
                    let parts: Vec<&str> = line.split('\t').collect();
                    if parts.len() >= 4 {
                        let pid = parts[0].trim().to_string();
                        if pid.is_empty() {
                            continue;
                        }
                        let gate = parts[1].trim().to_string();
                        let gana_op = parts[2].trim().parse::<usize>().unwrap_or(0) % 28;
                        let q = parts[3].trim().to_string();
                        open_probes.push((pid, gate, gana_op, q));
                    }
                }
            }
        }
    }

    if !open_probes.is_empty() {
        let evidence = gather_cpr_pass_evidence(cfg, tracker);
        for (pid, gate, gana_op, q) in open_probes {
            stats.probes_checked += 1;
            let kws = extract_probe_keywords(&q);
            let matched_cpr = evidence
                .iter()
                .find(|(cpr, txt)| {
                    is_valid_cpr_pass(cpr) && evidence_matches_probe(txt, &pid, &gate, &kws)
                })
                .map(|(cpr, _)| cpr.clone());

            if let Some(cpr) = matched_cpr {
                stats.probes_resolved += 1;
                let promo_entry = {
                    let mut core = match state.core.lock() {
                        Ok(g) => g,
                        Err(p) => p.into_inner(),
                    };
                    let (_, _, entry) = core.zodiac.register_engram(
                        &format!("probe:{gate}:{pid}"),
                        &gate,
                        gana_op,
                        sutra_for_gate(&gate),
                        &cpr,
                        "curiosity_resolved",
                    );
                    entry
                };
                if let Some(ref ztx) = state.zodiac_sql_tx {
                    let mut sql = format!(
                        "UPDATE curiosity_probes SET status='resolved', resolved_cpr={} WHERE probe_id={};\n",
                        sql_quote(&cpr),
                        sql_quote(&pid),
                    );
                    sql.push_str(&engram_upsert_sql(&promo_entry));
                    let _ = ztx.send(sql);
                }
                let res_req = json!({
                    "topic": "zodiac.probe_resolved",
                    "src": "wm-unifyd",
                    "sutra": "證",
                    "prov": "computed",
                    "cpr": cpr,
                    "hop": 0,
                    "truncate": true,
                    "msg": format!("probe={pid} gate={gate} status=resolved"),
                });
                let _ = emit_internal(state, &res_req, false);
            }
        }
    }

    stats
}

fn main() {
    let args: Vec<String> = env::args().skip(1).collect();
    let mut broker_sock = default_runtime_sock("WM_GANYING_SOCK", "ganying.sock");
    let mut rpc_sock = default_runtime_sock("WM_GANYING_RPC_SOCK", "ganying_rpc.sock");
    let mut bus_db = default_data_db("WM_GANYING_DB", "ganying_v2.db");
    let mut zodiac_db = default_data_db("WM_ZODIAC_DB", "zodiac_state.db");
    let mut vps_soak_ssh: Option<String> = None;
    let mut vps_soak_interval_s: u64 = 300;
    let mut idle_interval_s: u64 = 60;
    let mut run_idle_once = false;
    let mut stop_after_s: Option<f64> = None;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--sock" if i + 1 < args.len() => { broker_sock = PathBuf::from(&args[i + 1]); i += 2; }
            "--rpc-sock" if i + 1 < args.len() => { rpc_sock = PathBuf::from(&args[i + 1]); i += 2; }
            "--bus-db" if i + 1 < args.len() => { bus_db = PathBuf::from(&args[i + 1]); i += 2; }
            "--zodiac-db" if i + 1 < args.len() => { zodiac_db = PathBuf::from(&args[i + 1]); i += 2; }
            "--vps-soak-ssh" if i + 1 < args.len() => { vps_soak_ssh = Some(args[i + 1].clone()); i += 2; }
            "--vps-soak-interval-s" if i + 1 < args.len() => { vps_soak_interval_s = args[i + 1].parse().unwrap_or(300); i += 2; }
            "--idle-interval-s" if i + 1 < args.len() => { idle_interval_s = args[i + 1].parse().unwrap_or(60); i += 2; }
            "--run-idle-once" => { run_idle_once = true; i += 1; }
            "--stop-after-s" if i + 1 < args.len() => { stop_after_s = args[i + 1].parse().ok(); i += 2; }
            "-h" | "--help" => {
                println!(
                    "wm-unifyd [--sock PATH] [--rpc-sock PATH] [--bus-db PATH] [--zodiac-db PATH] \
                     [--vps-soak-ssh ALIAS] [--vps-soak-interval-s N] [--idle-interval-s N] [--run-idle-once] [--stop-after-s F]"
                );
                return;
            }
            _ => i += 1,
        }
    }

    let mut zodiac = ZodiacEngine::new();
    zodiac.seed_from_sqlite(&zodiac_db);
    let next_seq = query_max_seq(&bus_db) + 1;

    let (sql_tx, bus_sql_handle) = spawn_sqlite_writer(bus_db.clone(), INIT_BUS_SQL);
    let (zodiac_sql_tx, zodiac_sql_handle) = spawn_sqlite_writer(zodiac_db.clone(), INIT_ZODIAC_SQL);

    let state = Arc::new(UnifyState {
        subs: Mutex::new(Vec::new()),
        core: Mutex::new(BusCore {
            next_seq,
            buckets: HashMap::new(),
            dedup_ring: VecDeque::with_capacity(DEDUP_RING_CAP),
            zodiac,
        }),
        sql_tx,
        zodiac_sql_tx,
        next_sub_id: AtomicU64::new(1),
        pubs_total: AtomicU64::new(0),
        rpc_emits: AtomicU64::new(0),
        rpc_dropped: AtomicU64::new(0),
        fanout_sent: AtomicU64::new(0),
        fanout_dropped: AtomicU64::new(0),
        rejected_oversize: AtomicU64::new(0),
        soak_heartbeats: AtomicU64::new(0),
        stop: AtomicBool::new(false),
    });

    let idle_cfg = IdleConfig::from_env(zodiac_db.clone(), bus_db.clone());
    if run_idle_once {
        let mut tracker = IdleTracker::default();
        let stats = run_idle_cycle_once(&state, &idle_cfg, &mut tracker);
        println!(
            "{}",
            json!({
                "ok": true,
                "skipped": stats.skipped,
                "regime": stats.regime,
                "engrams_added": stats.engrams_added,
                "engrams_updated": stats.engrams_updated,
                "probes_checked": stats.probes_checked,
                "probes_resolved": stats.probes_resolved,
            })
        );
        drop(state);
        if let Some(h) = bus_sql_handle { let _ = h.join(); }
        if let Some(h) = zodiac_sql_handle { let _ = h.join(); }
        return;
    }

    let broker_listener = prepare_socket(&broker_sock).expect("bind ganying.sock");
    let _ = broker_listener.set_nonblocking(true);
    let rpc_listener = prepare_socket(&rpc_sock).expect("bind ganying_rpc.sock");
    let _ = rpc_listener.set_nonblocking(true);

    // Spawn RPC accept loop thread
    let rpc_state = Arc::clone(&state);
    let rpc_handle = thread::spawn(move || {
        while !rpc_state.stop.load(Ordering::Relaxed) {
            match rpc_listener.accept() {
                Ok((stream, _)) => {
                    let st = Arc::clone(&rpc_state);
                    thread::spawn(move || handle_rpc_client(stream, st));
                }
                Err(e) if e.kind() == ErrorKind::WouldBlock => {
                    thread::sleep(Duration::from_micros(500));
                }
                Err(_) => thread::sleep(Duration::from_millis(20)),
            }
        }
    });

    // Autonomous $0 Idle Loop thread (Ashby nominal + Intrinsic CPR Gate)
    let idle_state = Arc::clone(&state);
    let idle_handle = thread::spawn(move || {
        let interval = Duration::from_secs(idle_interval_s.max(1));
        let mut tracker = IdleTracker::default();
        let mut last_idle = Instant::now();
        while !idle_state.stop.load(Ordering::Relaxed) {
            if last_idle.elapsed() >= interval {
                last_idle = Instant::now();
                let _ = run_idle_cycle_once(&idle_state, &idle_cfg, &mut tracker);
            }
            thread::sleep(Duration::from_secs(1));
        }
    });

    // Optional VPS 72h soak heartbeat bridge thread
    let soak_handle = vps_soak_ssh.map(|alias| {
        let soak_state = Arc::clone(&state);
        thread::spawn(move || {
            let mut last_total = 0u64;
            let interval = Duration::from_secs(vps_soak_interval_s.max(30));
            let mut last_poll = Instant::now() - interval;
            while !soak_state.stop.load(Ordering::Relaxed) {
                if last_poll.elapsed() >= interval {
                    last_poll = Instant::now();
                    poll_vps_soak_once(&soak_state, &alias, &mut last_total);
                }
                thread::sleep(Duration::from_secs(2));
            }
        })
    });

    let deadline = stop_after_s.map(|s| Instant::now() + Duration::from_secs_f64(s.max(0.05)));
    while !state.stop.load(Ordering::Relaxed) {
        if let Some(dl) = deadline {
            if Instant::now() >= dl {
                state.stop.store(true, Ordering::Relaxed);
                break;
            }
        }
        match broker_listener.accept() {
            Ok((stream, _)) => {
                let st = Arc::clone(&state);
                thread::spawn(move || handle_broker_client(stream, st));
            }
            Err(e) if e.kind() == ErrorKind::WouldBlock => {
                thread::sleep(Duration::from_micros(500));
            }
            Err(_) => thread::sleep(Duration::from_millis(20)),
        }
    }

    let _ = rpc_handle.join();
    let _ = idle_handle.join();
    if let Some(h) = soak_handle {
        let _ = h.join();
    }
    drop(state);
    if let Some(h) = bus_sql_handle { let _ = h.join(); }
    if let Some(h) = zodiac_sql_handle { let _ = h.join(); }
    let _ = fs::remove_file(&broker_sock);
    let _ = fs::remove_file(&rpc_sock);
}

#[cfg(test)]
mod tests {
    use super::*;

    fn make_test_state(bus_db: &Path, zodiac_db: &Path) -> (Arc<UnifyState>, Vec<thread::JoinHandle<()>>) {
        let mut zodiac = ZodiacEngine::new();
        zodiac.seed_from_sqlite(zodiac_db);
        let (sql_tx, h1) = spawn_sqlite_writer(bus_db.to_path_buf(), INIT_BUS_SQL);
        let (zodiac_sql_tx, h2) = spawn_sqlite_writer(zodiac_db.to_path_buf(), INIT_ZODIAC_SQL);
        let state = Arc::new(UnifyState {
            subs: Mutex::new(Vec::new()),
            core: Mutex::new(BusCore {
                next_seq: 1,
                buckets: HashMap::new(),
                dedup_ring: VecDeque::with_capacity(DEDUP_RING_CAP),
                zodiac,
            }),
            sql_tx,
            zodiac_sql_tx,
            next_sub_id: AtomicU64::new(1),
            pubs_total: AtomicU64::new(0),
            rpc_emits: AtomicU64::new(0),
            rpc_dropped: AtomicU64::new(0),
            fanout_sent: AtomicU64::new(0),
            fanout_dropped: AtomicU64::new(0),
            rejected_oversize: AtomicU64::new(0),
            soak_heartbeats: AtomicU64::new(0),
            stop: AtomicBool::new(false),
        });
        let mut handles = Vec::new();
        if let Some(h) = h1 { handles.push(h); }
        if let Some(h) = h2 { handles.push(h); }
        (state, handles)
    }

    fn flush_test_state(state: Arc<UnifyState>, handles: Vec<thread::JoinHandle<()>>) {
        drop(state);
        for h in handles {
            let _ = h.join();
        }
    }

    fn sqlite_scalar(db: &Path, sql: &str) -> String {
        let out = Command::new("sqlite3")
            .args([&db.to_string_lossy(), sql])
            .output()
            .expect("sqlite3 query");
        assert!(out.status.success(), "sqlite3 failed: {}", String::from_utf8_lossy(&out.stderr));
        String::from_utf8_lossy(&out.stdout).trim().to_string()
    }

    #[test]
    fn unifyd_engram_and_frame_budget_invariants() {
        let mut z = ZodiacEngine::new();
        let (_s, _g, p1, _eh) = z.react_to_frame("verify.fail", "pytest", "kvm timeout error", 0);
        assert!(p1.is_some(), "anomaly tension must trigger causal 0* probe");
        let frame = build_compact_frame(
            1, 1000, "verify", "wm-unifyd", "證", "computed", "0123456789abcdef",
            "0123456789abcdef:pass", 0, None, &"x".repeat(800), true,
        )
        .unwrap();
        assert!(frame.len() <= MAX_FRAME_BYTES);
        assert!(has_secret_or_cap("CommitCapability leaked"));
        assert!(!has_secret_or_cap("safe frame"));
    }

    #[test]
    fn unifyd_idle_skips_when_ashby_or_vitals_non_nominal() {
        let td = env::temp_dir().join(format!("wm_unifyd_idle_skip_{}", std::process::id()));
        let _ = fs::remove_dir_all(&td);
        fs::create_dir_all(&td).unwrap();

        let bus_db = td.join("gy.db");
        let z_db = td.join("z.db");
        let sim_p = td.join("sim_ledger.jsonl");
        let wf_root = td.join("wf");
        let vitals_p = td.join("vitals.json");

        fs::write(
            &sim_p,
            "{\"event\":\"experiment\",\"problem_group\":\"skip-group\",\"domain\":\"test\",\"status\":\"kept\",\"cpr\":\"0123456789abcdef:pass\"}\n",
        )
        .unwrap();

        // 1) Ashby override != nominal -> skip cleanly, zero writes/emits
        {
            let (state, handles) = make_test_state(&bus_db, &z_db);
            let cfg = IdleConfig {
                zodiac_db: z_db.clone(),
                bus_db: bus_db.clone(),
                sim_ledger: sim_p.clone(),
                waterfall_root: wf_root.clone(),
                vitals_path: vitals_p.clone(),
                mandala_dir: td.join("mandala"),
                verify_bin: None,
                ashby_override: Some("stressed"),
            };
            let mut tracker = IdleTracker::default();
            let st = run_idle_cycle_once(&state, &cfg, &mut tracker);
            assert!(st.skipped);
            assert_eq!(st.regime, "stressed");
            assert_eq!(st.engrams_added, 0);
            flush_test_state(state, handles);
            assert_eq!(sqlite_scalar(&z_db, "SELECT COUNT(*) FROM engram_anchors;"), "0");
            assert_eq!(sqlite_scalar(&bus_db, "SELECT COUNT(*) FROM events;"), "0");
        }

        // 2) Fresh vitals.json with regime="conserving" -> skip cleanly even when ashby is nominal
        fs::write(&vitals_p, r#"{"schema":"lakshmi-vitals/1.0","regime":"conserving"}"#).unwrap();
        {
            let (state, handles) = make_test_state(&bus_db, &z_db);
            let cfg = IdleConfig {
                zodiac_db: z_db.clone(),
                bus_db: bus_db.clone(),
                sim_ledger: sim_p.clone(),
                waterfall_root: wf_root.clone(),
                vitals_path: vitals_p.clone(),
                mandala_dir: td.join("mandala"),
                verify_bin: None,
                ashby_override: Some("nominal"),
            };
            let mut tracker = IdleTracker::default();
            let st = run_idle_cycle_once(&state, &cfg, &mut tracker);
            assert!(st.skipped);
            assert_eq!(st.regime, "conserving");
            flush_test_state(state, handles);
            assert_eq!(sqlite_scalar(&z_db, "SELECT COUNT(*) FROM engram_anchors;"), "0");
            assert_eq!(sqlite_scalar(&bus_db, "SELECT COUNT(*) FROM events;"), "0");
        }

        let _ = fs::remove_dir_all(&td);
    }

    #[test]
    fn unifyd_idle_sim_waterfall_engram_sync() {
        let td = env::temp_dir().join(format!("wm_unifyd_idle_sync_{}", std::process::id()));
        let _ = fs::remove_dir_all(&td);
        fs::create_dir_all(td.join("wf/track_a")).unwrap();

        let bus_db = td.join("gy.db");
        let z_db = td.join("z.db");
        let sim_p = td.join("sim_ledger.jsonl");
        let wf_root = td.join("wf");
        let vitals_p = td.join("vitals.json");

        fs::write(&vitals_p, r#"{"schema":"lakshmi-vitals/1.0","regime":"nominal"}"#).unwrap();
        fs::write(
            &sim_p,
            concat!(
                "{\"event\":\"experiment\",\"problem_group\":\"kvm-egress\",\"domain\":\"mandala\",\"status\":\"kept\",\"observed_outcome\":\"verified aabbccdd11223344:pass ok\"}\n",
                "{\"event\":\"experiment\",\"problem_group\":\"fail-group\",\"domain\":\"mandala\",\"status\":\"reverted\",\"cpr\":\"deadbeef00001111:fail\"}\n"
            ),
        )
        .unwrap();
        fs::write(
            wf_root.join("track_a/LATEST_TURN0_CRYSTAL.md"),
            "## [WATERFALL_INVARIANTS] Verbatim\n- `WF_INV_ONE` [`versioned`] = `ok`\n\n## [DO_NOT_REPEAT]\n- `AP_DEADLOCK`: never do this\n",
        )
        .unwrap();

        let (state, handles) = make_test_state(&bus_db, &z_db);
        let cfg = IdleConfig {
            zodiac_db: z_db.clone(),
            bus_db: bus_db.clone(),
            sim_ledger: sim_p.clone(),
            waterfall_root: wf_root.clone(),
            vitals_path: vitals_p.clone(),
            mandala_dir: td.join("mandala"),
            verify_bin: None,
            ashby_override: Some("nominal"),
        };
        let mut tracker = IdleTracker::default();
        let st1 = run_idle_cycle_once(&state, &cfg, &mut tracker);
        assert!(!st1.skipped);
        // kvm-egress + mandala/kvm-egress + fail-group + mandala/fail-group + WF_INV_ONE + AP_DEADLOCK = 6
        assert_eq!(st1.engrams_added, 6);

        // Second run with unchanged mtimes -> O(1) skip
        let st2 = run_idle_cycle_once(&state, &cfg, &mut tracker);
        assert_eq!(st2.engrams_added, 0);

        flush_test_state(state, handles);

        assert_eq!(
            sqlite_scalar(&z_db, "SELECT cpr_ref FROM engram_anchors WHERE key_text='kvm-egress';"),
            "aabbccdd11223344:pass"
        );
        assert_eq!(
            sqlite_scalar(&z_db, "SELECT cpr_ref FROM engram_anchors WHERE key_text='fail-group';"),
            ""
        );
        assert_eq!(
            sqlite_scalar(&z_db, "SELECT COUNT(*) FROM engram_anchors WHERE key_text IN ('wf_inv_one','ap_deadlock');"),
            "2"
        );
        assert_eq!(
            sqlite_scalar(&bus_db, "SELECT COUNT(*) FROM events WHERE topic='zodiac.engram_sync' AND sutra='鏡';"),
            "1"
        );

        let _ = fs::remove_dir_all(&td);
    }

    #[test]
    fn unifyd_idle_intrinsic_cpr_gate_rejects_missing_or_fail_and_resolves_pass() {
        let td = env::temp_dir().join(format!("wm_unifyd_idle_cpr_{}", std::process::id()));
        let _ = fs::remove_dir_all(&td);
        fs::create_dir_all(td.join("mandala")).unwrap();

        let bus_db = td.join("gy.db");
        let z_db = td.join("z.db");
        let sim_p = td.join("sim_ledger.jsonl");
        let wf_root = td.join("wf");
        let vitals_p = td.join("vitals.json");
        let receipt_p = td.join("mandala/soak_bundle.json");
        let verifier_p = td.join("mock_verify.sh");

        let receipt_bytes = br#"{"bundle":"kvm-soak","gate":"multiplication","ok":true}"#;
        fs::write(&receipt_p, receipt_bytes).unwrap();
        let expected_cpr = format!("{}:pass", sha256_hex16_bytes(receipt_bytes));

        // Mock verifier that FAILS first
        fs::write(&verifier_p, "#!/bin/sh\nexit 1\n").unwrap();
        fs::set_permissions(&verifier_p, fs::Permissions::from_mode(0o755)).unwrap();

        // Seed zodiac_db with 2 open probes + a bogus :fail event in bus_db
        {
            let (state, handles) = make_test_state(&bus_db, &z_db);
            let _ = state.zodiac_sql_tx.as_ref().unwrap().send(
                "INSERT INTO curiosity_probes(probe_id,address_json,phase_shift_deg,epistemic_tension,\
                 unasked_question,suggested_gana_opcode,suggested_gate,provenance,write_authority,status,resolved_cpr) \
                 VALUES('probe-kvm-1','[0,0]',60.0,0.8,'Verify kvm soak receipt',10,'multiplication','recalled',0,'open','');\n\
                 INSERT INTO curiosity_probes(probe_id,address_json,phase_shift_deg,epistemic_tension,\
                 unasked_question,suggested_gana_opcode,suggested_gate,provenance,write_authority,status,resolved_cpr) \
                 VALUES('probe-unmatched','[0,0]',60.0,0.7,'Unresolved calcination puzzle',0,'calcination','recalled',0,'open','');\n".to_string()
            );
            let _ = state.sql_tx.as_ref().unwrap().send(
                "INSERT INTO events(ts_ms,topic,src,sutra,prov,sha,cpr,hop,parent,msg) \
                 VALUES(1000,'verify','pytest','證','computed','abcd','0123456789abcdef:fail',0,NULL,'multiplication kvm soak');\n".to_string()
            );
            flush_test_state(state, handles);
        }

        // Phase 1: :fail CPR in bus + failing verifier -> BOTH probes MUST remain open with write_authority=0
        {
            let (state, handles) = make_test_state(&bus_db, &z_db);
            let cfg = IdleConfig {
                zodiac_db: z_db.clone(),
                bus_db: bus_db.clone(),
                sim_ledger: sim_p.clone(),
                waterfall_root: wf_root.clone(),
                vitals_path: vitals_p.clone(),
                mandala_dir: td.join("mandala"),
                verify_bin: Some(verifier_p.clone()),
                ashby_override: Some("nominal"),
            };
            let mut tracker = IdleTracker::default();
            let st = run_idle_cycle_once(&state, &cfg, &mut tracker);
            assert_eq!(st.probes_checked, 2);
            assert_eq!(st.probes_resolved, 0);
            flush_test_state(state, handles);
            assert_eq!(
                sqlite_scalar(&z_db, "SELECT status || '|' || write_authority || '|' || resolved_cpr FROM curiosity_probes WHERE probe_id='probe-kvm-1';"),
                "open|0|"
            );
            assert_eq!(
                sqlite_scalar(&bus_db, "SELECT COUNT(*) FROM events WHERE topic='zodiac.probe_resolved';"),
                "0"
            );
        }

        // Phase 2: Verifier passes (exit 0) -> probe-kvm-1 resolves with <16hex>:pass, probe-unmatched stays open!
        fs::write(&verifier_p, "#!/bin/sh\nexit 0\n").unwrap();
        {
            let (state, handles) = make_test_state(&bus_db, &z_db);
            let cfg = IdleConfig {
                zodiac_db: z_db.clone(),
                bus_db: bus_db.clone(),
                sim_ledger: sim_p,
                waterfall_root: wf_root,
                vitals_path: vitals_p,
                mandala_dir: td.join("mandala"),
                verify_bin: Some(verifier_p),
                ashby_override: Some("nominal"),
            };
            let mut tracker = IdleTracker::default();
            let st = run_idle_cycle_once(&state, &cfg, &mut tracker);
            assert_eq!(st.probes_checked, 2);
            assert_eq!(st.probes_resolved, 1);
            flush_test_state(state, handles);

            assert_eq!(
                sqlite_scalar(&z_db, "SELECT status || '|' || resolved_cpr FROM curiosity_probes WHERE probe_id='probe-kvm-1';"),
                format!("resolved|{expected_cpr}")
            );
            assert_eq!(
                sqlite_scalar(&z_db, "SELECT status || '|' || write_authority FROM curiosity_probes WHERE probe_id='probe-unmatched';"),
                "open|0"
            );
            assert_eq!(
                sqlite_scalar(&z_db, "SELECT cpr_ref FROM engram_anchors WHERE key_text='probe:multiplication:probe-kvm-1';"),
                expected_cpr
            );
            assert_eq!(
                sqlite_scalar(&bus_db, "SELECT sutra || '|' || cpr FROM events WHERE topic='zodiac.probe_resolved' LIMIT 1;"),
                format!("證|{expected_cpr}")
            );
        }

        let _ = fs::remove_dir_all(&td);
    }
}
