//! wm-ganying-broker — Safe-Rust non-blocking UDS fanout broker for Gan Ying v2.
//!
//! Protocol (line-delimited UTF-8 over AF_UNIX stream socket):
//!   - `SUB <topic|*|prefix.*>` : register subscriber filter
//!   - `PUB <compact_json>`     : fanout <=512B frame to matching subscribers (best-effort)
//!   - `PING`                   : responds `PONG\n`
//!   - `STATS`                  : responds compact JSON counters line
//!
//! Sovereignty & Safety Invariants:
//!   - `#![forbid(unsafe_code)]`
//!   - Zero external heavy dependencies; <2 MB RSS, $0 idle
//!   - Non-blocking `WouldBlock` drops prevent slow subscribers from stalling publishers
//!   - Strict 512-byte frame ceiling enforced on every `PUB` frame

#![forbid(unsafe_code)]

use std::env;
use std::fs;
use std::io::{BufRead, BufReader, ErrorKind, Write};
use std::os::unix::fs::PermissionsExt;
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

const MAX_FRAME_BYTES: usize = 512;

struct SubEntry {
    id: u64,
    filter: String,
    stream: UnixStream,
}

struct BrokerState {
    subs: Mutex<Vec<SubEntry>>,
    next_id: AtomicU64,
    pubs_total: AtomicU64,
    fanout_sent: AtomicU64,
    fanout_dropped: AtomicU64,
    rejected_oversize: AtomicU64,
    stop: AtomicBool,
}

impl BrokerState {
    fn new() -> Self {
        Self {
            subs: Mutex::new(Vec::new()),
            next_id: AtomicU64::new(1),
            pubs_total: AtomicU64::new(0),
            fanout_sent: AtomicU64::new(0),
            fanout_dropped: AtomicU64::new(0),
            rejected_oversize: AtomicU64::new(0),
            stop: AtomicBool::new(false),
        }
    }
}

fn default_sock_path() -> PathBuf {
    if let Ok(env_s) = env::var("WM_GANYING_SOCK") {
        let trimmed = env_s.trim();
        if !trimmed.is_empty() {
            return PathBuf::from(trimmed);
        }
    }
    if let Ok(xdg) = env::var("XDG_RUNTIME_DIR") {
        let trimmed = xdg.trim();
        if !trimmed.is_empty() {
            return PathBuf::from(trimmed)
                .join("whitemagic")
                .join("ganying.sock");
        }
    }
    PathBuf::from("/tmp/whitemagic-ganying.sock")
}

/// Fast zero-allocation topic extractor for compact Gan Ying v2 JSON frames,
/// with fallback to serde_json if escaped or spaced.
fn extract_topic(raw: &str) -> Option<String> {
    if let Some(idx) = raw.find("\"topic\":\"") {
        let rest = &raw[idx + 9..];
        if let Some(end) = rest.find('"') {
            return Some(rest[..end].to_string());
        }
    }
    serde_json::from_str::<serde_json::Value>(raw)
        .ok()
        .and_then(|v| v.get("topic").and_then(|t| t.as_str()).map(|s| s.to_string()))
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

fn fanout(state: &BrokerState, topic: &str, raw_frame: &[u8]) {
    let mut wire = Vec::with_capacity(raw_frame.len() + 1);
    wire.extend_from_slice(raw_frame);
    wire.push(b'\n');

    let mut guard = match state.subs.lock() {
        Ok(g) => g,
        Err(poisoned) => poisoned.into_inner(),
    };
    let mut i = 0;
    while i < guard.len() {
        let matched = topic_matches(&guard[i].filter, topic);
        if !matched {
            i += 1;
            continue;
        }
        match guard[i].stream.write_all(&wire) {
            Ok(()) => {
                state.fanout_sent.fetch_add(1, Ordering::Relaxed);
                i += 1;
            }
            Err(e) if e.kind() == ErrorKind::WouldBlock => {
                // Best-effort fanout: never block publisher
                state.fanout_dropped.fetch_add(1, Ordering::Relaxed);
                i += 1;
            }
            Err(_) => {
                // Dead subscriber: prune immediately
                guard.swap_remove(i);
            }
        }
    }
}

fn handle_client(stream: UnixStream, state: Arc<BrokerState>) {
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
                let trimmed = line.trim_end_matches(&['\r', '\n'][..]);
                if let Some(rest) = trimmed.strip_prefix("PUB ") {
                    let bytes = rest.as_bytes();
                    if bytes.len() > MAX_FRAME_BYTES {
                        state.rejected_oversize.fetch_add(1, Ordering::Relaxed);
                        continue;
                    }
                    if let Some(topic) = extract_topic(rest) {
                        state.pubs_total.fetch_add(1, Ordering::Relaxed);
                        fanout(&state, &topic, bytes);
                    }
                } else if let Some(rest) = trimmed.strip_prefix("SUB ") {
                    let flt = rest.trim();
                    let flt = if flt.is_empty() { "*" } else { flt }.to_string();
                    if let Ok(mut guard) = state.subs.lock() {
                        if let Some(id) = sub_id {
                            if let Some(e) = guard.iter_mut().find(|x| x.id == id) {
                                e.filter = flt;
                            }
                        } else if let Ok(nb) = write_clone.try_clone() {
                            let _ = nb.set_nonblocking(true);
                            let id = state.next_id.fetch_add(1, Ordering::Relaxed);
                            guard.push(SubEntry {
                                id,
                                filter: flt,
                                stream: nb,
                            });
                            sub_id = Some(id);
                        }
                    }
                } else if trimmed == "PING" {
                    if let Ok(mut w) = write_clone.try_clone() {
                        let _ = w.write_all(b"PONG\n");
                    }
                } else if trimmed == "STATS" {
                    let sub_count = state.subs.lock().map(|g| g.len()).unwrap_or(0);
                    let stats_json = format!(
                        "{{\"ok\":true,\"broker\":\"rust\",\"subscribers\":{},\"pubs_total\":{},\"fanout_sent\":{},\"fanout_dropped\":{},\"rejected_oversize\":{}}}\n",
                        sub_count,
                        state.pubs_total.load(Ordering::Relaxed),
                        state.fanout_sent.load(Ordering::Relaxed),
                        state.fanout_dropped.load(Ordering::Relaxed),
                        state.rejected_oversize.load(Ordering::Relaxed),
                    );
                    if let Ok(mut w) = write_clone.try_clone() {
                        let _ = w.write_all(stats_json.as_bytes());
                    }
                }
            }
            Err(e) if e.kind() == ErrorKind::WouldBlock || e.kind() == ErrorKind::Interrupted => {
                if state.stop.load(Ordering::Relaxed) {
                    break;
                }
                thread::sleep(Duration::from_millis(2));
            }
            Err(_) => break,
        }
        if state.stop.load(Ordering::Relaxed) {
            break;
        }
    }

    if let Some(id) = sub_id {
        if let Ok(mut guard) = state.subs.lock() {
            guard.retain(|e| e.id != id);
        }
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
    listener.set_nonblocking(true)?;
    Ok(listener)
}

fn main() {
    let mut sock_path = default_sock_path();
    let mut stop_after_s: Option<f64> = None;

    let mut args = env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--sock" => {
                if let Some(p) = args.next() {
                    sock_path = PathBuf::from(p);
                }
            }
            "--stop-after-s" => {
                if let Some(v) = args.next() {
                    stop_after_s = v.parse::<f64>().ok();
                }
            }
            "-h" | "--help" => {
                println!("wm-ganying-broker [--sock PATH] [--stop-after-s SECONDS]");
                return;
            }
            _ => {}
        }
    }

    let listener = match prepare_socket(&sock_path) {
        Ok(l) => l,
        Err(e) => {
            eprintln!("wm-ganying-broker: bind {} failed: {e}", sock_path.display());
            std::process::exit(1);
        }
    };

    let state = Arc::new(BrokerState::new());
    let start = Instant::now();

    loop {
        if let Some(limit) = stop_after_s {
            if start.elapsed().as_secs_f64() >= limit {
                state.stop.store(true, Ordering::Relaxed);
                break;
            }
        }
        match listener.accept() {
            Ok((stream, _addr)) => {
                let _ = stream.set_nonblocking(false);
                let _ = stream.set_read_timeout(Some(Duration::from_millis(500)));
                let st = Arc::clone(&state);
                thread::spawn(move || handle_client(stream, st));
            }
            Err(e) if e.kind() == ErrorKind::WouldBlock => {
                thread::sleep(Duration::from_millis(5));
            }
            Err(_) => {
                thread::sleep(Duration::from_millis(10));
            }
        }
    }

    let _ = fs::remove_file(&sock_path);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn topic_extractor_and_matcher_work() {
        let frame = r#"{"v":2,"seq":1,"topic":"verify.kvm","src":"mandala","msg":"ok"}"#;
        assert_eq!(extract_topic(frame).as_deref(), Some("verify.kvm"));
        assert!(topic_matches("*", "verify.kvm"));
        assert!(topic_matches("verify.kvm", "verify.kvm"));
        assert!(topic_matches("verify.*", "verify.kvm"));
        assert!(topic_matches("verify.*", "verify"));
        assert!(!topic_matches("verify.*", "pour.done"));
    }
}
