//! wm-ganying-emit — Sub-2ms Safe-Rust CLI emitter for Gan Ying v2.
//!
//! Sends a synchronous 1-line JSON RPC to the warm `ganying_rpc.sock` server
//! (which validates, enforces Lakshmi/anti-storm physics, commits to SQLite WAL,
//! and pushes to `wm-ganying-broker`), falling back transparently to `wm-ganying emit`
//! when the RPC daemon is not running.
//!
//! `#![forbid(unsafe_code)]`, zero heavy dependencies.

#![forbid(unsafe_code)]

use serde_json::json;
use std::env;
use std::io::{BufRead, BufReader, Write};
use std::os::unix::net::UnixStream;
use std::path::PathBuf;
use std::process::Command;
use std::time::Duration;

fn default_rpc_sock() -> PathBuf {
    if let Ok(v) = env::var("WM_GANYING_RPC_SOCK") {
        let t = v.trim();
        if !t.is_empty() {
            return PathBuf::from(t);
        }
    }
    if let Ok(xdg) = env::var("XDG_RUNTIME_DIR") {
        let t = xdg.trim();
        if !t.is_empty() {
            return PathBuf::from(t)
                .join("whitemagic")
                .join("ganying_rpc.sock");
        }
    }
    PathBuf::from("/tmp/whitemagic-ganying-rpc.sock")
}

fn fallback_python(raw_args: &[String]) -> i32 {
    let gy_bin = env::var_os("HOME")
        .map(|h| PathBuf::from(h).join(".local/bin/wm-ganying"))
        .filter(|p| p.is_file())
        .unwrap_or_else(|| PathBuf::from("wm-ganying"));
    let mut cmd = Command::new(gy_bin);
    cmd.arg("emit");
    let mut skip_next = false;
    for a in raw_args {
        if skip_next {
            skip_next = false;
            continue;
        }
        if a == "--rpc-sock" {
            skip_next = true;
            continue;
        }
        cmd.arg(a);
    }
    match cmd.status() {
        Ok(st) => st.code().unwrap_or(1),
        Err(e) => {
            eprintln!("wm-ganying-emit fallback failed: {e}");
            127
        }
    }
}

fn main() {
    let raw_args: Vec<String> = env::args().skip(1).collect();
    let mut topic = String::new();
    let mut src = String::new();
    let mut msg = String::new();
    let mut sutra = String::new();
    let mut prov = "computed".to_string();
    let mut cpr = String::new();
    let mut hop: i64 = 0;
    let mut parent: Option<i64> = None;
    let mut truncate = false;
    let mut rpc_sock = default_rpc_sock();
    let mut force_fallback = false;

    let mut i = 0;
    while i < raw_args.len() {
        match raw_args[i].as_str() {
            "--topic" if i + 1 < raw_args.len() => {
                topic = raw_args[i + 1].clone();
                i += 2;
            }
            "--src" if i + 1 < raw_args.len() => {
                src = raw_args[i + 1].clone();
                i += 2;
            }
            "--msg" if i + 1 < raw_args.len() => {
                msg = raw_args[i + 1].clone();
                i += 2;
            }
            "--sutra" if i + 1 < raw_args.len() => {
                sutra = raw_args[i + 1].clone();
                i += 2;
            }
            "--prov" if i + 1 < raw_args.len() => {
                prov = raw_args[i + 1].clone();
                i += 2;
            }
            "--cpr" if i + 1 < raw_args.len() => {
                cpr = raw_args[i + 1].clone();
                i += 2;
            }
            "--hop" if i + 1 < raw_args.len() => {
                hop = raw_args[i + 1].parse().unwrap_or(0);
                i += 2;
            }
            "--parent" if i + 1 < raw_args.len() => {
                parent = raw_args[i + 1].parse().ok();
                i += 2;
            }
            "--truncate" => {
                truncate = true;
                i += 1;
            }
            "--rpc-sock" if i + 1 < raw_args.len() => {
                rpc_sock = PathBuf::from(&raw_args[i + 1]);
                i += 2;
            }
            "--db" | "--sock" | "--vitals" if i + 1 < raw_args.len() => {
                // Explicit DB/vitals overrides use direct Python path
                force_fallback = true;
                i += 2;
            }
            "-h" | "--help" => {
                println!("wm-ganying-emit --topic T --src S --msg M [--sutra G] [--prov P] [--cpr C] [--hop N] [--parent SEQ] [--truncate] [--rpc-sock PATH]");
                return;
            }
            _ => {
                i += 1;
            }
        }
    }

    if force_fallback || topic.is_empty() || src.is_empty() || !rpc_sock.exists() {
        std::process::exit(fallback_python(&raw_args));
    }

    let req = json!({
        "topic": topic,
        "src": src,
        "msg": msg,
        "sutra": sutra,
        "prov": prov,
        "cpr": cpr,
        "hop": hop,
        "parent": parent,
        "truncate": truncate,
    });
    let payload = format!("{}\n", req);

    match UnixStream::connect(&rpc_sock) {
        Ok(mut stream) => {
            let _ = stream.set_read_timeout(Some(Duration::from_millis(1500)));
            let _ = stream.set_write_timeout(Some(Duration::from_millis(500)));
            if stream.write_all(payload.as_bytes()).is_ok() {
                let mut line = String::new();
                let mut reader = BufReader::new(stream);
                if reader.read_line(&mut line).is_ok() && !line.trim().is_empty() {
                    let trimmed = line.trim();
                    println!("{trimmed}");
                    let ok = serde_json::from_str::<serde_json::Value>(trimmed)
                        .ok()
                        .and_then(|v| v.get("ok").and_then(|b| b.as_bool()))
                        .unwrap_or(false);
                    std::process::exit(if ok { 0 } else { 2 });
                }
            }
            std::process::exit(fallback_python(&raw_args));
        }
        Err(_) => {
            std::process::exit(fallback_python(&raw_args));
        }
    }
}
