//! wm-fleet immortal — Stateless Ralph-style retry-escalate loop with isolated git worktree
//! and confined verification (`gas-beacon/1.0` + signed `wm-immortal-receipt/1.0`).

use serde_json::{Map, Value, json};
use std::fs;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::thread;
use std::time::{Duration, Instant};

static RUN_SEQ: AtomicU64 = AtomicU64::new(0);

pub(crate) const EXIT_PREEMPTED: i32 = 4;

const PROMPT_FILE_NAME: &str = ".wm_immortal_prompt.txt";
const MAX_PROMPT_BYTES: usize = 4096;
const MAX_ERROR_TAIL_CHARS: usize = 1200;

#[derive(Clone, Debug)]
struct PreemptSignal {
    directive: String,
    seq: u64,
    target_mission_id: String,
    reason: String,
}

fn read_control_signal(path: &Path) -> Option<PreemptSignal> {
    let raw = fs::read_to_string(path).ok()?;
    let val: Value = serde_json::from_str(&raw).ok()?;
    let directive = val
        .get("directive")
        .and_then(|v| v.as_str())
        .unwrap_or("RUN")
        .trim()
        .to_ascii_uppercase();
    let seq = val.get("seq").and_then(|v| v.as_u64()).unwrap_or(0);
    let target_mission_id = val
        .get("target_mission_id")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim()
        .to_string();
    let reason = val
        .get("reason")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim()
        .to_string();
    Some(PreemptSignal {
        directive,
        seq,
        target_mission_id,
        reason,
    })
}

fn check_preemption(
    signal_file: Option<&Path>,
    initial_seq: u64,
    mission_id: Option<&str>,
) -> Option<PreemptSignal> {
    let sig = read_control_signal(signal_file?)?;
    match sig.directive.as_str() {
        "PAUSE" => Some(sig),
        "PIVOT" => {
            let is_target_self = mission_id
                .map(|mid| !mid.is_empty() && !sig.target_mission_id.is_empty() && mid == sig.target_mission_id)
                .unwrap_or(false);
            if !is_target_self && (sig.seq > initial_seq || !sig.target_mission_id.is_empty()) {
                Some(sig)
            } else {
                None
            }
        }
        _ => None,
    }
}

struct WorktreeGuard {
    repo: PathBuf,
    path: PathBuf,
    active: bool,
}

impl Drop for WorktreeGuard {
    fn drop(&mut self) {
        if !self.active {
            return;
        }
        let repo_s = self.repo.to_string_lossy().into_owned();
        let path_s = self.path.to_string_lossy().into_owned();
        let _ = Command::new("git")
            .args(["-C", &repo_s, "worktree", "remove", "--force", &path_s])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
        if self.path.exists() {
            let _ = fs::remove_dir_all(&self.path);
        }
        let _ = Command::new("git")
            .args(["-C", &repo_s, "worktree", "prune"])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
    }
}

fn print_immortal_help() {
    println!(
        "wm-fleet immortal — Stateless retry-escalate loop in isolated git worktree\n\n\
         USAGE:\n  wm-fleet immortal --task <TEXT> --verify-cmd <CMD> [OPTIONS]\n\n\
         OPTIONS:\n\
           --task <TEXT>          Task specification (required)\n\
           --verify-cmd <CMD>     Shell verification command (required)\n\
           --repo <DIR>           Target repository directory (default: .)\n\
           --max-attempts <N>     Maximum escalation attempts 1..=10 (default: 4)\n\
           --escalate <CSV>       Tier escalation CSV (default: tier2-grok,tier2-grok,tier2-hydrogen)\n\
           --timeout <SEC>        Per-command timeout in seconds (default: 120)\n\
           --confined             Run verify-cmd under bwrap --ro-bind + --unshare-net when available\n\
           --isolation <MODE>     Verification isolation: none | bwrap | kvm (Firecracker + Kekkai-Trinity)\n\
           --in-place             Operate directly in --repo instead of a temp git worktree\n\
           --runner-cmd <CMD>     Custom worker command run via /bin/bash -c\n\
           --out-patch <FILE>     Write winning git diff patch to FILE\n\
           --signal-file <FILE>   Control JSON watched between attempts for PIVOT/PAUSE preemption\n\
           --stash-dir <DIR>      Directory to save partial patch + CPR stash on preemption\n\
            --mission-id <ID>      Optional Sangha/Army Edict ID for stash/beacon tagging\n\
            --edict-id <ID>        Braid edict id (else WM_EDICT_ID, mission id, or run id)\n\
            --resume-patch <FILE>  Pre-apply a stashed partial patch into worktree before Attempt 1\n\
           --dry-run              Emit dry-run escalation plan without running worker/verify\n\
           --json                 Emit JSON receipt to stdout\n\
           -h, --help             Show this help"
    );
}

fn run_process_timeout(
    bin: &str,
    args: &[String],
    cwd: &Path,
    envs: &[(&str, &str)],
    timeout_sec: u64,
    max_stdout_bytes: usize,
) -> (i32, bool, u64, String) {
    let t0 = Instant::now();
    let mut cmd = Command::new(bin);
    cmd.args(args)
        .current_dir(cwd)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    for &(k, v) in envs {
        cmd.env(k, v);
    }

    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => {
            return (
                127,
                false,
                t0.elapsed().as_millis() as u64,
                format!("spawn error ({bin}): {e}"),
            );
        }
    };

    let out_p = child.stdout.take();
    let err_p = child.stderr.take();

    let t_out = thread::spawn(move || {
        let mut buf = Vec::new();
        if let Some(mut r) = out_p {
            let mut chunk = [0u8; 4096];
            while let Ok(n) = r.read(&mut chunk) {
                if n == 0 {
                    break;
                }
                if buf.len() < max_stdout_bytes {
                    let take = (max_stdout_bytes - buf.len()).min(n);
                    buf.extend_from_slice(&chunk[..take]);
                }
            }
        }
        buf
    });

    let t_err = thread::spawn(move || {
        let mut buf = Vec::new();
        if let Some(mut r) = err_p {
            let mut chunk = [0u8; 4096];
            while let Ok(n) = r.read(&mut chunk) {
                if n == 0 {
                    break;
                }
                if buf.len() < 65_536 {
                    let take = (65_536 - buf.len()).min(n);
                    buf.extend_from_slice(&chunk[..take]);
                }
            }
        }
        buf
    });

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
    let os = String::from_utf8_lossy(&ob).into_owned();
    let es = String::from_utf8_lossy(&eb).into_owned();
    let combined = match (os.trim().is_empty(), es.trim().is_empty()) {
        (true, true) => String::new(),
        (false, true) => os,
        (true, false) => es,
        (false, false) => format!("{}\n{}", os.trim_end(), es.trim_end()),
    };
    (exit_code, timed_out, t0.elapsed().as_millis() as u64, combined)
}

fn squeeze_tail(raw: &str, max_chars: usize) -> String {
    let trimmed = raw.trim();
    let count = trimmed.chars().count();
    if count <= max_chars {
        return trimmed.to_string();
    }
    let marker = "...[truncated]\n";
    let keep = max_chars.saturating_sub(marker.chars().count());
    let skip = count - keep;
    let tail: String = trimmed.chars().skip(skip).collect();
    format!("{marker}{tail}")
}

fn truncate_utf8_bytes(s: &str, max_bytes: usize) -> String {
    if s.len() <= max_bytes {
        return s.to_string();
    }
    let mut end = max_bytes;
    while end > 0 && !s.is_char_boundary(end) {
        end -= 1;
    }
    s[..end].to_string()
}

#[derive(Debug, Clone, Default)]
struct ZodiacRetryGuidance {
    strategy_shift: String,
    thrash_averted: bool,
    lessons_count: usize,
    prompt_injection: String,
}

fn fetch_zodiac_retry_advice(
    attempt: usize,
    task: &str,
    last_error: &str,
    cwd: &Path,
) -> ZodiacRetryGuidance {
    if attempt <= 1 && last_error.trim().is_empty() {
        return ZodiacRetryGuidance::default();
    }
    let home = std::env::var("HOME").unwrap_or_default();
    let cand_bin = PathBuf::from(&home).join(".local/bin/wm-zodiac");
    let err_short: String = squeeze_tail(last_error, 260).replace('\n', " ");
    let task_short: String = task.chars().take(180).collect();

    if cand_bin.is_file() {
        let bin_s = cand_bin.to_string_lossy().into_owned();
        let (ec, to, _, out) = run_process_timeout(
            &bin_s,
            &[
                "retry-advice".into(),
                "--intent".into(),
                task_short.clone(),
                "--attempt".into(),
                attempt.to_string(),
                "--last-error".into(),
                err_short.clone(),
            ],
            cwd,
            &[],
            3,
            16_384,
        );
        if ec == 0 && !to {
            if let Ok(v) = serde_json::from_str::<Value>(&out) {
                let strategy_shift = v["strategy_shift"].as_str().unwrap_or("").to_string();
                let thrash_averted = v["agni"]["thrash_averted"].as_bool().unwrap_or(false);
                let lessons_count = v["lessons"].as_array().map(|a| a.len()).unwrap_or(0);
                let prompt_injection = v["prompt_injection"].as_str().unwrap_or("").to_string();
                if !prompt_injection.is_empty() {
                    return ZodiacRetryGuidance {
                        strategy_shift,
                        thrash_averted,
                        lessons_count,
                        prompt_injection,
                    };
                }
            }
        }
    }
    // Deterministic Safe-Rust fallback using Agni 360/7 prime stride
    let agni_deg = ((attempt as f64) * (360.0 / 7.0)) % 360.0;
    let shifts = [
        "compress-scope-minimal-repro",
        "verify-cpr-invariants-first",
        "prune-failing-patch-invert-approach",
        "audit-kekkai-and-input-boundaries",
        "escalate-diagnosis-before-edit",
        "apply-cached-engram-pattern",
        "isolate-in-kvm-or-worktree-branch",
    ];
    let shift = format!("anti-thrash:{}", shifts[attempt % shifts.len()]);
    ZodiacRetryGuidance {
        strategy_shift: shift.clone(),
        thrash_averted: attempt >= 2,
        lessons_count: 0,
        prompt_injection: format!(
            "### Zodiac Retry Guidance (attempt={attempt}, agni={agni_deg:.1}deg, fallback)\n- Strategy shift: `{shift}` — do NOT repeat the prior failing edit pattern."
        ),
    }
}

fn build_stateless_prompt(
    attempt: usize,
    max_attempts: usize,
    tier: &crate::Tier,
    task: &str,
    verify_cmd: &str,
    history: &[String],
    last_error: &str,
    zodiac_guidance: &str,
) -> String {
    let hist_block = if history.is_empty() {
        "(none)".to_string()
    } else {
        history.join("\n")
    };
    let err_tail = if last_error.trim().is_empty() {
        "(none)".to_string()
    } else {
        squeeze_tail(last_error, MAX_ERROR_TAIL_CHARS)
    };
    let zodiac_block = if zodiac_guidance.trim().is_empty() {
        String::new()
    } else {
        format!("\n## Zodiac Retry Guidance (SIM + Agni 360/7)\n{zodiac_guidance}\n")
    };
    let full = format!(
        "# Immortal Attempt {attempt}/{max_attempts} ({})\n\n\
         ## Task\n{task}\n\n\
         ## Verify Command\n{verify_cmd}\n\n\
         ## Prior Attempts\n{hist_block}\n\n\
         ## Last Error Tail\n{err_tail}\n{zodiac_block}",
        tier.as_str()
    );
    truncate_utf8_bytes(&full, MAX_PROMPT_BYTES)
}

fn is_git_repo_with_head(repo: &Path) -> bool {
    let repo_s = repo.to_string_lossy().into_owned();
    let (ec1, to1, _, out1) = run_process_timeout(
        "git",
        &[
            "-C".into(),
            repo_s.clone(),
            "rev-parse".into(),
            "--is-inside-work-tree".into(),
        ],
        repo,
        &[],
        5,
        4096,
    );
    if ec1 != 0 || to1 || out1.trim() != "true" {
        return false;
    }
    let (ec2, to2, _, _) = run_process_timeout(
        "git",
        &["-C".into(), repo_s, "rev-parse".into(), "--verify".into(), "HEAD".into()],
        repo,
        &[],
        5,
        4096,
    );
    ec2 == 0 && !to2
}

fn is_wm_temp_path(rel_path: &str) -> bool {
    let fname = Path::new(rel_path)
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("");
    fname.starts_with(".wm_") || rel_path.starts_with(".wm_")
}

fn capture_worktree_diff(worktree: &Path) -> String {
    let wt_s = worktree.to_string_lossy().into_owned();
    let (ls_ec, ls_to, _, ls_out) = run_process_timeout(
        "git",
        &[
            "-C".into(),
            wt_s.clone(),
            "ls-files".into(),
            "--others".into(),
            "--exclude-standard".into(),
        ],
        worktree,
        &[],
        10,
        262_144,
    );
    if ls_ec == 0 && !ls_to {
        let untracked: Vec<String> = ls_out
            .lines()
            .map(str::trim)
            .filter(|p| {
                !p.is_empty()
                    && !is_wm_temp_path(p)
                    && !p.contains("__pycache__/")
                    && !p.ends_with(".pyc")
                    && !p.contains(".pytest_cache/")
            })
            .map(str::to_string)
            .collect();
        if !untracked.is_empty() {
            let mut add_args = vec![
                "-C".to_string(),
                wt_s.clone(),
                "add".to_string(),
                "-N".to_string(),
                "--".to_string(),
            ];
            add_args.extend(untracked);
            let _ = run_process_timeout("git", &add_args, worktree, &[], 10, 65_536);
        }
    }
    let (diff_ec, diff_to, _, diff_out) = run_process_timeout(
        "git",
        &[
            "-C".into(),
            wt_s,
            "diff".into(),
            "--no-ext-diff".into(),
            "HEAD".into(),
        ],
        worktree,
        &[],
        15,
        2 * 1024 * 1024,
    );
    if diff_ec == 0 && !diff_to {
        diff_out
    } else {
        String::new()
    }
}

fn run_verify_cmd(
    worktree: &Path,
    verify_cmd: &str,
    timeout_sec: u64,
    isolation: crate::containment::IsolationMode,
    kvm_opts: &crate::containment::KvmExecOptions,
) -> (i32, bool, u64, String) {
    crate::containment::run_verify_with_isolation_opts(
        worktree,
        verify_cmd,
        timeout_sec,
        isolation,
        kvm_opts,
        run_process_timeout,
    )
}

fn emit_immortal_beacon(
    run_id: &str,
    attempt: usize,
    max_attempts: usize,
    tier: &crate::Tier,
    state: &str,
    wall_ms: u64,
    verify_exit: Option<i32>,
    diff_sha: &str,
) {
    let wall_sec = ((wall_ms as f64 / 1000.0) * 1000.0).round() / 1000.0;
    let short_sha: String = diff_sha.chars().take(12).collect();
    let rec = json!({
        "schema": "gas-beacon/1.0",
        "ts": crate::utc_iso_now(),
        "ts_epoch": crate::epoch_secs(),
        "run_id": run_id,
        "lane": "immortal",
        "attempt": attempt,
        "max_attempts": max_attempts,
        "tier": tier.as_str(),
        "model": tier.default_model(),
        "state": state,
        "status": state,
        "wall_sec": wall_sec,
        "verify_exit": verify_exit,
        "diff_sha": short_sha,
        "uncached_tok": 0,
        "source": "immortal",
    });
    crate::append_beacon_line(&rec);
}

fn sign_and_print_receipt(mut core: Map<String, Value>, cpr_summary: &str, as_json: bool) {
    let canon = crate::canonical_json(&Value::Object(core.clone()));
    let receipt_sha256 = crate::sha256_hex(canon.as_bytes());
    let short_sha = &receipt_sha256[..12.min(receipt_sha256.len())];
    let cpr = truncate_utf8_bytes(&format!("{cpr_summary} sha256={short_sha}"), 500);
    core.insert("cpr_pointer".into(), json!(cpr));
    core.insert("receipt_sha256".into(), json!(receipt_sha256));
    let val = Value::Object(core);
    if as_json {
        println!("{}", serde_json::to_string_pretty(&val).unwrap_or_default());
    } else {
        println!("{cpr}");
    }
}

fn resolve_escalate_tiers(
    escalate_csv: &str,
    no_grok: bool,
    has_runner: bool,
) -> Result<Vec<crate::Tier>, String> {
    let mut escalate: Vec<crate::Tier> = Vec::new();
    for raw in escalate_csv.split(',').map(str::trim).filter(|s| !s.is_empty()) {
        let t = crate::Tier::parse(raw, "", false)?;
        if (no_grok || has_runner) && t == crate::Tier::Tier2Grok {
            continue;
        }
        escalate.push(t);
    }
    if escalate.is_empty() && (no_grok || has_runner) {
        escalate = if has_runner {
            vec![crate::Tier::Tier1Local]
        } else {
            vec![crate::Tier::Tier1Local, crate::Tier::Tier2Hydrogen]
        };
    }
    Ok(escalate)
}

pub fn run_immortal(args: &[String]) -> i32 {
    let no_grok = crate::army::no_grok_enabled();
    let mut task: Option<String> = None;
    let mut verify_cmd: Option<String> = None;
    let mut repo_arg = ".".to_string();
    let mut max_attempts: usize = 4;
    let mut escalate_csv = if no_grok {
        "tier1-local,tier2-hydrogen".to_string()
    } else {
        "tier2-grok,tier2-grok,tier2-hydrogen".to_string()
    };
    let mut explicit_escalate = false;
    let mut timeout_sec: u64 = 120;
    let mut confined = false;
    let mut isolation = crate::containment::IsolationMode::None;
    let mut egress_allow: Vec<String> = Vec::new();
    let mut cpr_receipt_out: Option<PathBuf> = None;
    let mut in_place = false;
    let mut runner_cmd: Option<String> = None;
    let mut out_patch: Option<PathBuf> = None;
    let mut signal_file: Option<PathBuf> = std::env::var("WM_ARMY_CONTROL_FILE")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from);
    let mut stash_dir: Option<PathBuf> = None;
    let mut mission_id: Option<String> = None;
    let mut edict_id_arg: Option<String> = None;
    let mut resume_patch: Option<PathBuf> = None;
    let mut dry_run = false;
    let mut as_json = false;

    let start_idx = if args.first().map(|s| s.as_str()) == Some("immortal") {
        1
    } else {
        0
    };
    let mut i = start_idx;
    while i < args.len() {
        match args[i].as_str() {
            "-h" | "--help" => {
                print_immortal_help();
                return 0;
            }
            "--confined" => {
                confined = true;
                if isolation == crate::containment::IsolationMode::None {
                    isolation = crate::containment::IsolationMode::WmSandbox;
                }
            }
            "--isolation" if i + 1 < args.len() => {
                match crate::containment::IsolationMode::parse(&args[i + 1]) {
                    Ok(m) => {
                        isolation = m;
                        confined = m != crate::containment::IsolationMode::None;
                    }
                    Err(e) => {
                        eprintln!("[immortal] {e}");
                        return 2;
                    }
                }
                i += 1;
            }
            "--egress-allow" if i + 1 < args.len() => {
                for dest in crate::containment::parse_egress_allow_csv(&args[i + 1]) {
                    if !egress_allow.iter().any(|x| x == &dest) {
                        egress_allow.push(dest);
                    }
                }
                i += 1;
            }
            "--cpr-receipt" if i + 1 < args.len() => {
                cpr_receipt_out = Some(PathBuf::from(&args[i + 1]));
                i += 1;
            }
            "--in-place" => in_place = true,
            "--dry-run" => dry_run = true,
            "--json" => as_json = true,
            "--task" if i + 1 < args.len() => {
                task = Some(args[i + 1].clone());
                i += 1;
            }
            "--verify-cmd" if i + 1 < args.len() => {
                verify_cmd = Some(args[i + 1].clone());
                i += 1;
            }
            "--repo" if i + 1 < args.len() => {
                repo_arg = args[i + 1].clone();
                i += 1;
            }
            "--max-attempts" if i + 1 < args.len() => {
                max_attempts = args[i + 1].parse().unwrap_or(4).clamp(1, 10);
                i += 1;
            }
            "--escalate" if i + 1 < args.len() => {
                escalate_csv = args[i + 1].clone();
                explicit_escalate = true;
                i += 1;
            }
            "--timeout" if i + 1 < args.len() => {
                timeout_sec = args[i + 1].parse().unwrap_or(120).max(1);
                i += 1;
            }
            "--runner-cmd" if i + 1 < args.len() => {
                runner_cmd = Some(args[i + 1].clone());
                i += 1;
            }
            "--out-patch" if i + 1 < args.len() => {
                out_patch = Some(PathBuf::from(&args[i + 1]));
                i += 1;
            }
            "--signal-file" if i + 1 < args.len() => {
                signal_file = Some(PathBuf::from(&args[i + 1]));
                i += 1;
            }
            "--stash-dir" if i + 1 < args.len() => {
                stash_dir = Some(PathBuf::from(&args[i + 1]));
                i += 1;
            }
            "--mission-id" if i + 1 < args.len() => {
                mission_id = Some(args[i + 1].clone());
                i += 1;
            }
            "--edict-id" if i + 1 < args.len() => {
                edict_id_arg = Some(args[i + 1].clone());
                i += 1;
            }
            "--resume-patch" if i + 1 < args.len() => {
                resume_patch = Some(PathBuf::from(&args[i + 1]));
                i += 1;
            }
            "--conv" if i + 1 < args.len() => {
                i += 1;
            }
            other => {
                eprintln!("[immortal] Unknown or incomplete argument: {other}");
                return 1;
            }
        }
        i += 1;
    }

    let task = match task.map(|s| s.trim().to_string()).filter(|s| !s.is_empty()) {
        Some(t) => t,
        None => {
            eprintln!("[immortal] --task is required");
            return 1;
        }
    };
    let verify_cmd = match verify_cmd.map(|s| s.trim().to_string()).filter(|s| !s.is_empty()) {
        Some(v) => v,
        None => {
            eprintln!("[immortal] --verify-cmd is required");
            return 1;
        }
    };

    if !explicit_escalate && runner_cmd.as_deref().map(|s| !s.trim().is_empty()).unwrap_or(false) {
        escalate_csv = "tier1-local".to_string();
    }

    let has_runner = runner_cmd
        .as_deref()
        .map(|s| !s.trim().is_empty())
        .unwrap_or(false);
    let escalate = match resolve_escalate_tiers(&escalate_csv, no_grok, has_runner) {
        Ok(v) => v,
        Err(e) => {
            eprintln!("[immortal] Invalid tier in --escalate: {e}");
            return 1;
        }
    };
    if escalate.is_empty() {
        eprintln!("[immortal] --escalate must specify at least one tier");
        return 1;
    }

    let repo_path = fs::canonicalize(&repo_arg).unwrap_or_else(|_| PathBuf::from(&repo_arg));
    let ts_epoch = crate::epoch_secs();
    let ts_iso = crate::utc_iso_now();
    let pid = std::process::id();
    let seq = RUN_SEQ.fetch_add(1, Ordering::Relaxed);
    let run_id = format!("imm-{ts_epoch}-{pid}-{seq}");

    if dry_run {
        let mut plan = Vec::with_capacity(max_attempts);
        for attempt in 1..=max_attempts {
            let tier = escalate[(attempt - 1).min(escalate.len() - 1)];
            emit_immortal_beacon(&run_id, attempt, max_attempts, &tier, "ATTEMPT", 0, None, "");
            plan.push(json!({
                "attempt": attempt,
                "tier": tier.as_str(),
                "model": tier.default_model(),
            }));
        }
        let mut core = Map::new();
        core.insert("schema".into(), json!("wm-immortal-receipt/1.0"));
        core.insert("ok".into(), json!(true));
        core.insert("dry_run".into(), json!(true));
        core.insert("run_id".into(), json!(run_id));
        core.insert("ts".into(), json!(ts_iso));
        core.insert("ts_epoch".into(), json!(ts_epoch));
        core.insert("attempts_used".into(), json!(0));
        core.insert("max_attempts".into(), json!(max_attempts));
        core.insert("winning_tier".into(), Value::Null);
        core.insert("winning_model".into(), Value::Null);
        core.insert("wall_ms".into(), json!(0));
        core.insert("diff_sha256".into(), json!(""));
        core.insert("diff_lines".into(), json!(0));
        core.insert(
            "patch_path".into(),
            out_patch
                .as_ref()
                .map(|p| json!(p.to_string_lossy()))
                .unwrap_or(Value::Null),
        );
        core.insert("plan".into(), Value::Array(plan));
        core.insert("attempts".into(), json!([]));
        let cpr = format!(
            "[dry-run] immortal run_id={run_id} max_attempts={max_attempts} repo={}",
            repo_path.display()
        );
        sign_and_print_receipt(core, &cpr, as_json);
        return 0;
    }

    let git_ready = is_git_repo_with_head(&repo_path);
    let mut worktree_dir = repo_path.clone();
    let mut guard = WorktreeGuard {
        repo: repo_path.clone(),
        path: PathBuf::new(),
        active: false,
    };

    if !in_place && git_ready {
        let base_tmp = PathBuf::from(format!("/tmp/wm-immortal-{pid}-{ts_epoch}"));
        let tmp_wt = if base_tmp.exists() {
            PathBuf::from(format!("/tmp/wm-immortal-{pid}-{ts_epoch}-{seq}"))
        } else {
            base_tmp
        };
        let repo_s = repo_path.to_string_lossy().into_owned();
        let wt_s = tmp_wt.to_string_lossy().into_owned();
        let (wt_ec, wt_to, _, _) = run_process_timeout(
            "git",
            &[
                "-C".into(),
                repo_s,
                "worktree".into(),
                "add".into(),
                "--detach".into(),
                wt_s,
                "HEAD".into(),
            ],
            &repo_path,
            &[],
            15,
            16_384,
        );
        if wt_ec == 0 && !wt_to && tmp_wt.is_dir() {
            worktree_dir = tmp_wt.clone();
            guard.path = tmp_wt;
            guard.active = true;
        }
    }

    let total_t0 = Instant::now();
    let initial_signal_seq = signal_file
        .as_deref()
        .and_then(read_control_signal)
        .map(|s| s.seq)
        .unwrap_or(0);

    // Optional resume from a previously stashed partial patch (zero lost work after PIVOT)
    let mut history: Vec<String> = Vec::new();
    if let Some(ref rp) = resume_patch {
        if rp.is_file() {
            match crate::apply_harvested_patch_to_worktree(&worktree_dir, rp) {
                Ok((lines, msg)) if lines > 0 => {
                    history.push(format!("resumed from stashed patch ({msg})"));
                }
                Ok(_) => {}
                Err(e) => {
                    history.push(format!("resume patch skipped: {e}"));
                }
            }
        }
    }

    let mut last_error = String::new();
    let mut attempt_records: Vec<Value> = Vec::new();

    let mut ok = false;
    let mut preempted_sig: Option<PreemptSignal> = None;
    let mut stashed_patch_path: Option<String> = None;
    let mut stashed_receipt_path: Option<String> = None;
    let mut attempts_used: usize = 0;
    let mut winning_tier: Option<crate::Tier> = None;
    let mut winning_diff = String::new();
    let mut winning_diff_sha256 = String::new();
    let mut winning_diff_lines: usize = 0;

    let wt_str = worktree_dir.to_string_lossy().into_owned();
    let prompt_path = worktree_dir.join(PROMPT_FILE_NAME);
    let prompt_path_str = prompt_path.to_string_lossy().into_owned();

    for attempt in 1..=max_attempts {
        if let Some(sig) = check_preemption(
            signal_file.as_deref(),
            initial_signal_seq,
            mission_id.as_deref(),
        ) {
            preempted_sig = Some(sig);
            break;
        }
        attempts_used = attempt;
        let zodiac_adv = fetch_zodiac_retry_advice(attempt, &task, &last_error, &worktree_dir);
        let mut tier_idx = (attempt - 1).min(escalate.len() - 1);
        if attempt >= 2
            && zodiac_adv.thrash_averted
            && tier_idx + 1 < escalate.len()
            && escalate[tier_idx] == escalate[tier_idx.saturating_sub(1)]
        {
            tier_idx += 1;
        }
        let tier = escalate[tier_idx];
        let prompt = build_stateless_prompt(
            attempt,
            max_attempts,
            &tier,
            &task,
            &verify_cmd,
            &history,
            &last_error,
            &zodiac_adv.prompt_injection,
        );
        let _ = fs::write(&prompt_path, &prompt);

        emit_immortal_beacon(&run_id, attempt, max_attempts, &tier, "ATTEMPT", 0, None, "");

        let att_t0 = Instant::now();
        let (worker_exit, worker_to, _, worker_out) = if let Some(ref rcmd) = runner_cmd {
            let attempt_s = attempt.to_string();
            let max_s = max_attempts.to_string();
            let last_err_s = squeeze_tail(&last_error, MAX_ERROR_TAIL_CHARS);
            let thrash_s = if zodiac_adv.thrash_averted { "1" } else { "0" };
            let envs = [
                ("WM_ATTEMPT", attempt_s.as_str()),
                ("WM_MAX_ATTEMPTS", max_s.as_str()),
                ("WM_TIER", tier.as_str()),
                ("WM_TASK", task.as_str()),
                ("WM_LAST_ERROR", last_err_s.as_str()),
                ("WM_WORKTREE", wt_str.as_str()),
                ("WM_PROMPT_FILE", prompt_path_str.as_str()),
                ("WM_ZODIAC_STRATEGY", zodiac_adv.strategy_shift.as_str()),
                ("WM_ZODIAC_THRASH_AVERTED", thrash_s),
            ];
            let shell = if Path::new("/bin/bash").is_file() {
                "/bin/bash"
            } else {
                "/bin/sh"
            };
            run_process_timeout(
                shell,
                &["-c".into(), rcmd.clone()],
                &worktree_dir,
                &envs,
                timeout_sec,
                131_072,
            )
        } else {
            crate::run_worker_for_tier(&tier, &prompt, &worktree_dir, timeout_sec, confined)
        };

        let _ = fs::remove_file(&prompt_path);

        let (verify_exit, verify_to, _, verify_out) = if worker_to {
            (
                124,
                true,
                0,
                format!("worker timed out after {timeout_sec}s\n{worker_out}"),
            )
        } else {
            let kvm_opts = crate::containment::KvmExecOptions {
                egress_allow: egress_allow.clone(),
                cpr_receipt_out: cpr_receipt_out.clone(),
                require_rust_cpr: true,
                ..Default::default()
            };
            run_verify_cmd(&worktree_dir, &verify_cmd, timeout_sec, isolation, &kvm_opts)
        };

        let att_wall_ms = att_t0.elapsed().as_millis() as u64;
        let timed_out = worker_to || verify_to;

        if verify_exit == 0 && !timed_out {
            let diff_text = if git_ready {
                capture_worktree_diff(&worktree_dir)
            } else {
                String::new()
            };
            let diff_sha = if diff_text.is_empty() {
                String::new()
            } else {
                crate::sha256_hex(diff_text.as_bytes())
            };
            let diff_lines = diff_text.lines().count();

            emit_immortal_beacon(
                &run_id,
                attempt,
                max_attempts,
                &tier,
                "PASS",
                att_wall_ms,
                Some(0),
                &diff_sha,
            );

            attempt_records.push(json!({
                "attempt": attempt,
                "tier": tier.as_str(),
                "model": tier.default_model(),
                "worker_exit": worker_exit,
                "verify_exit": verify_exit,
                "timed_out": false,
                "wall_ms": att_wall_ms,
                "diff_lines": diff_lines,
                "diff_sha256": diff_sha,
                "error_tail": "",
                "zodiac_strategy": zodiac_adv.strategy_shift,
                "zodiac_thrash_averted": zodiac_adv.thrash_averted,
                "zodiac_lessons_injected": zodiac_adv.lessons_count,
            }));

            ok = true;
            winning_tier = Some(tier);
            winning_diff = diff_text;
            winning_diff_sha256 = diff_sha;
            winning_diff_lines = diff_lines;
            break;
        }

        let combined_err = if worker_exit != 0 && !worker_out.trim().is_empty() && !worker_to {
            format!(
                "[worker_exit={worker_exit}]\n{}\n[verify_exit={verify_exit}]\n{}",
                squeeze_tail(&worker_out, 400),
                squeeze_tail(&verify_out, 900)
            )
        } else {
            verify_out
        };
        let err_tail = squeeze_tail(&combined_err, MAX_ERROR_TAIL_CHARS);
        let one_line_err: String = err_tail
            .lines()
            .rfind(|l| !l.trim().is_empty())
            .unwrap_or("")
            .trim()
            .chars()
            .take(120)
            .collect();
        history.push(format!(
            "attempt {attempt} ({}): verify_exit={verify_exit} err={one_line_err}",
            tier.as_str()
        ));
        last_error = err_tail.clone();

        emit_immortal_beacon(
            &run_id,
            attempt,
            max_attempts,
            &tier,
            "FAIL",
            att_wall_ms,
            Some(verify_exit),
            "",
        );

        attempt_records.push(json!({
            "attempt": attempt,
            "tier": tier.as_str(),
            "model": tier.default_model(),
            "worker_exit": worker_exit,
            "verify_exit": verify_exit,
            "timed_out": timed_out,
            "wall_ms": att_wall_ms,
            "diff_lines": 0,
            "zodiac_strategy": zodiac_adv.strategy_shift,
            "zodiac_thrash_averted": zodiac_adv.thrash_averted,
            "zodiac_lessons_injected": zodiac_adv.lessons_count,
            "diff_sha256": "",
            "error_tail": err_tail,
        }));

        // Check preemption right after a failed attempt so we pivot cleanly in <5ms
        if let Some(sig) = check_preemption(
            signal_file.as_deref(),
            initial_signal_seq,
            mission_id.as_deref(),
        ) {
            preempted_sig = Some(sig);
            break;
        }
    }

    if let Some(ref sig) = preempted_sig {
        let partial_diff = if git_ready {
            capture_worktree_diff(&worktree_dir)
        } else {
            String::new()
        };
        let partial_sha = if partial_diff.is_empty() {
            String::new()
        } else {
            crate::sha256_hex(partial_diff.as_bytes())
        };
        let partial_lines = partial_diff.lines().count();
        let sdir = stash_dir
            .clone()
            .unwrap_or_else(|| crate::handoff_cache_dir().join("army_stashes"));
        let _ = fs::create_dir_all(&sdir);
        let tag = mission_id
            .as_deref()
            .filter(|s| !s.trim().is_empty())
            .map(|s| {
                s.chars()
                    .map(|c| if c.is_ascii_alphanumeric() || c == '-' || c == '_' { c } else { '_' })
                    .collect::<String>()
            })
            .unwrap_or_else(|| run_id.clone());
        let patch_f = sdir.join(format!("{tag}_{run_id}.patch"));
        let rcpt_f = sdir.join(format!("{tag}_{run_id}.stash.json"));
        if !partial_diff.is_empty() && fs::write(&patch_f, &partial_diff).is_ok() {
            stashed_patch_path = Some(patch_f.to_string_lossy().into_owned());
        }
        let stash_doc = json!({
            "schema": "wm-army-stash/1.0",
            "ts": crate::utc_iso_now(),
            "ts_epoch": crate::epoch_secs(),
            "mission_id": mission_id,
            "run_id": run_id,
            "directive": sig.directive,
            "signal_seq": sig.seq,
            "target_mission_id": sig.target_mission_id,
            "reason": sig.reason,
            "attempts_used": attempts_used,
            "max_attempts": max_attempts,
            "diff_lines": partial_lines,
            "diff_sha256": partial_sha,
            "patch_path": stashed_patch_path,
            "history": history,
            "last_error": squeeze_tail(&last_error, MAX_ERROR_TAIL_CHARS),
        });
        if let Ok(s) = serde_json::to_string_pretty(&stash_doc) {
            if fs::write(&rcpt_f, format!("{s}\n")).is_ok() {
                stashed_receipt_path = Some(rcpt_f.to_string_lossy().into_owned());
            }
        }
        let active_tier = escalate[attempts_used.saturating_sub(1).min(escalate.len() - 1)];
        emit_immortal_beacon(
            &run_id,
            attempts_used,
            max_attempts,
            &active_tier,
            "PREEMPTED",
            total_t0.elapsed().as_millis() as u64,
            None,
            &partial_sha,
        );
        winning_diff_lines = partial_lines;
        winning_diff_sha256 = partial_sha;
    }

    let mut written_patch: Option<String> = None;
    if ok {
        if let Some(ref patch_dest) = out_patch {
            if let Some(parent) = patch_dest.parent() {
                if !parent.as_os_str().is_empty() {
                    let _ = fs::create_dir_all(parent);
                }
            }
            if let Err(e) = fs::write(patch_dest, &winning_diff) {
                eprintln!(
                    "[immortal] Failed writing patch {}: {e}",
                    patch_dest.display()
                );
                ok = false;
            } else {
                written_patch = Some(patch_dest.to_string_lossy().into_owned());
            }
        }
    }

    drop(guard);

    let total_wall_ms = total_t0.elapsed().as_millis() as u64;
    let preempted = preempted_sig.is_some();
    let mut core = Map::new();
    core.insert("schema".into(), json!("wm-immortal-receipt/1.0"));
    core.insert("ok".into(), json!(ok));
    core.insert("egress_allow".into(), json!(egress_allow));
    core.insert(
        "mandala_cpr_bundle".into(),
        cpr_receipt_out
            .as_ref()
            .filter(|p| p.is_file())
            .map(|p| json!(p.to_string_lossy().into_owned()))
            .unwrap_or(Value::Null),
    );
    core.insert("preempted".into(), json!(preempted));
    core.insert(
        "preempt_directive".into(),
        preempted_sig
            .as_ref()
            .map(|s| json!(s.directive))
            .unwrap_or(Value::Null),
    );
    core.insert(
        "preempt_reason".into(),
        preempted_sig
            .as_ref()
            .map(|s| json!(s.reason))
            .unwrap_or(Value::Null),
    );
    core.insert(
        "stash_patch".into(),
        stashed_patch_path
            .as_ref()
            .map(|p| json!(p))
            .unwrap_or(Value::Null),
    );
    core.insert(
        "stash_receipt".into(),
        stashed_receipt_path
            .as_ref()
            .map(|p| json!(p))
            .unwrap_or(Value::Null),
    );
    core.insert("dry_run".into(), json!(false));
    core.insert("run_id".into(), json!(run_id));
    core.insert("ts".into(), json!(ts_iso));
    core.insert("ts_epoch".into(), json!(ts_epoch));
    core.insert("attempts_used".into(), json!(attempts_used));
    core.insert("max_attempts".into(), json!(max_attempts));
    core.insert(
        "winning_tier".into(),
        winning_tier
            .map(|t| json!(t.as_str()))
            .unwrap_or(Value::Null),
    );
    core.insert(
        "winning_model".into(),
        winning_tier
            .map(|t| json!(t.default_model()))
            .unwrap_or(Value::Null),
    );
    core.insert("wall_ms".into(), json!(total_wall_ms));
    core.insert("diff_sha256".into(), json!(winning_diff_sha256));
    core.insert("diff_lines".into(), json!(winning_diff_lines));
    core.insert(
        "patch_path".into(),
        written_patch.map(|p| json!(p)).unwrap_or(Value::Null),
    );
    core.insert("attempts".into(), Value::Array(attempt_records));

    let win_s = winning_tier.map(|t| t.as_str()).unwrap_or("none");
    let cpr = if preempted {
        let dir_s = preempted_sig.as_ref().map(|s| s.directive.as_str()).unwrap_or("PIVOT");
        format!(
            "immortal preempted={dir_s} run_id={run_id} attempts={attempts_used}/{max_attempts} stashed_lines={winning_diff_lines} wall_ms={total_wall_ms}"
        )
    } else {
        format!(
            "immortal ok={ok} run_id={run_id} attempts={attempts_used}/{max_attempts} winner={win_s} diff_lines={winning_diff_lines} wall_ms={total_wall_ms}"
        )
    };
    sign_and_print_receipt(core, &cpr, as_json);

    if ok {
        let tier_s = winning_tier.map(|t| t.as_str()).unwrap_or("tier1-local");
        let braid_id = crate::resolve_braid_edict_id(
            edict_id_arg.as_deref(),
            mission_id.as_deref(),
            &run_id,
        );
        crate::emit_braid_completion(
            &braid_id,
            "immortal",
            tier_s,
            0,
            &winning_diff_sha256,
            "immortal verify passed",
        );
        0
    } else if preempted {
        EXIT_PREEMPTED
    } else {
        1
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_immortal_no_grok_and_runner_cmd_strips_tier2_grok() {
        let t1 = resolve_escalate_tiers("tier2-grok,tier2-hydrogen", true, false).unwrap();
        assert_eq!(t1, vec![crate::Tier::Tier2Hydrogen]);

        let t2 = resolve_escalate_tiers("tier2-grok", true, false).unwrap();
        assert_eq!(t2, vec![crate::Tier::Tier1Local, crate::Tier::Tier2Hydrogen]);

        let t3 = resolve_escalate_tiers("tier2-grok", false, true).unwrap();
        assert_eq!(t3, vec![crate::Tier::Tier1Local]);
    }
}
