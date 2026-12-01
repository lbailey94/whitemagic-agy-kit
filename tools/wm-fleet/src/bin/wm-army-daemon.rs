//! Thin native Rust launcher for `wm-army-daemon` (execs sibling `wm-fleet army ...` in-place, <5 MB RSS).

use std::env;
use std::os::unix::process::CommandExt;
use std::path::PathBuf;
use std::process::Command;

fn main() {
    let raw: Vec<String> = env::args().skip(1).collect();
    let known_subs = [
        "status", "list", "stashes", "enqueue", "pivot", "pause", "resume", "escalate", "tick",
        "daemon", "-h", "--help", "help",
    ];
    let mut forwarded = vec!["army".to_string()];
    if raw.is_empty() || !known_subs.contains(&raw[0].as_str()) {
        forwarded.push("daemon".to_string());
    }
    forwarded.extend(raw);

    let sibling = env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(|d| d.join("wm-fleet")))
        .filter(|p| p.is_file())
        .unwrap_or_else(|| PathBuf::from("wm-fleet"));

    let err = Command::new(&sibling).args(&forwarded).exec();
    eprintln!(
        "[wm-army-daemon] failed to exec {}: {err}",
        sibling.display()
    );
    std::process::exit(127);
}
