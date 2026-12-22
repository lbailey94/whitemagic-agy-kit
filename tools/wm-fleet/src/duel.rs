//! wm-fleet duel — Parallel Shadow Clone competition across isolated git worktrees
//! using `std::thread::scope`, deterministic efficiency scoring, and signed `wm-duel-receipt/1.0`.

use serde_json::{Map, Value, json};
use std::fs;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::thread;
use std::time::{Duration, Instant};

static DUEL_SEQ: AtomicU64 = AtomicU64::new(0);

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

struct CloneOutcome {
    clone_idx: usize,
    tier: crate::Tier,
    worker_exit: i32,
    verify_exit: i32,
    timed_out: bool,
    wall_ms: u64,
    diff_text: String,
    diff_lines: usize,
    diff_sha256: String,
    score: f64,
    error_tail: String,
}

fn print_duel_help() {
    println!(
        "wm-fleet duel — Parallel Shadow Clone competition across isolated git worktrees\n\n\
         USAGE:\n  wm-fleet duel --task <TEXT> --verify-cmd <CMD> [OPTIONS]\n\n\
         OPTIONS:\n\
           --task <TEXT>          Task specification (required)\n\
           --verify-cmd <CMD>     Shell verification command (required)\n\
           --repo <DIR>           Target git repository directory (default: .)\n\
           --clones <CSV>         Clone tier CSV (default: tier2-grok,tier2-grok,tier2-hydrogen)\n\
           --timeout <SEC>        Per-command timeout in seconds (default: 120)\n\
           --confined             Run verify-cmd under bwrap --ro-bind + --unshare-net when available\n\
           --isolation <MODE>     Verification isolation: none | bwrap | kvm (Firecracker + Kekkai-Trinity)\n\
           --runner-cmd <CMD>     Custom worker command run via /bin/bash -c\n\
            --out-patch <FILE>     Write Champion git diff patch to FILE\n\
            --edict-id <ID>        Braid edict id (else WM_EDICT_ID, then run id)\n\
            --dry-run              Emit dry-run clone plan without spawning worktrees\n\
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

fn compute_clone_score(tier: crate::Tier, verify_exit: i32, timed_out: bool, wall_ms: u64, diff_lines: usize) -> f64 {
    if verify_exit != 0 || timed_out {
        return 0.0;
    }
    let cost_mult = match tier {
        crate::Tier::Tier0Tricameral | crate::Tier::Tier1Local => 1.20,
        crate::Tier::Tier2Grok => 1.15,
        crate::Tier::Tier2Hydrogen => 1.00,
        crate::Tier::Tier3Neon => 0.70,
    };
    (1000.0 * cost_mult) / (1.0 + (wall_ms as f64) / 10000.0) / (1.0 + (diff_lines as f64) / 200.0)
}

fn run_single_clone(
    clone_idx: usize,
    tier: crate::Tier,
    worktree: &Path,
    task: &str,
    verify_cmd: &str,
    runner_cmd: Option<&str>,
    timeout_sec: u64,
    isolation: crate::containment::IsolationMode,
    kvm_opts: &crate::containment::KvmExecOptions,
) -> CloneOutcome {
    let confined = isolation != crate::containment::IsolationMode::None;
    let t0 = Instant::now();
    let wt_str = worktree.to_string_lossy().into_owned();
    let idx_s = clone_idx.to_string();

    let (worker_exit, worker_to, _, worker_out) = if let Some(rcmd) = runner_cmd {
        let envs = [
            ("WM_CLONE_IDX", idx_s.as_str()),
            ("WM_CLONE_TIER", tier.as_str()),
            ("WM_WORKTREE", wt_str.as_str()),
            ("WM_TASK", task),
            ("WM_VERIFY_CMD", verify_cmd),
        ];
        let shell = if Path::new("/bin/bash").is_file() {
            "/bin/bash"
        } else {
            "/bin/sh"
        };
        run_process_timeout(
            shell,
            &["-c".into(), rcmd.to_string()],
            worktree,
            &envs,
            timeout_sec,
            131_072,
        )
    } else {
        let prompt = format!(
            "# Shadow Clone {clone_idx} ({})\n\n## Task\n{task}\n\n## Verify Command\n{verify_cmd}\n\n\
             Apply the minimal clean solution in the current directory.",
            tier.as_str()
        );
        crate::run_worker_for_tier(&tier, &prompt, worktree, timeout_sec, confined)
    };

    let (verify_exit, verify_to, _, verify_out) = if worker_to {
        (
            124,
            true,
            0,
            format!("worker timed out after {timeout_sec}s\n{worker_out}"),
        )
    } else {
        run_verify_cmd(worktree, verify_cmd, timeout_sec, isolation, kvm_opts)
    };

    let timed_out = worker_to || verify_to;
    let diff_text = if verify_exit == 0 && !timed_out {
        capture_worktree_diff(worktree)
    } else {
        String::new()
    };
    let diff_lines = diff_text.lines().count();
    let diff_sha256 = if diff_text.is_empty() {
        String::new()
    } else {
        crate::sha256_hex(diff_text.as_bytes())
    };
    let wall_ms = t0.elapsed().as_millis() as u64;
    let score = compute_clone_score(tier, verify_exit, timed_out, wall_ms, diff_lines);

    let error_tail = if verify_exit == 0 && !timed_out {
        String::new()
    } else if worker_exit != 0 && !worker_out.trim().is_empty() && !worker_to {
        squeeze_tail(
            &format!(
                "[worker_exit={worker_exit}]\n{}\n[verify_exit={verify_exit}]\n{}",
                squeeze_tail(&worker_out, 300),
                squeeze_tail(&verify_out, 700)
            ),
            900,
        )
    } else {
        squeeze_tail(&verify_out, 900)
    };

    CloneOutcome {
        clone_idx,
        tier,
        worker_exit,
        verify_exit,
        timed_out,
        wall_ms,
        diff_text,
        diff_lines,
        diff_sha256,
        score,
        error_tail,
    }
}

fn emit_duel_beacon(run_id: &str, c: &CloneOutcome, won: bool) {
    let state = if won { "DUEL_WIN" } else { "DUEL_LOSE" };
    let wall_sec = ((c.wall_ms as f64 / 1000.0) * 1000.0).round() / 1000.0;
    let short_sha: String = c.diff_sha256.chars().take(12).collect();
    let rounded_score = (c.score * 10_000.0).round() / 10_000.0;
    let rec = json!({
        "schema": "gas-beacon/1.0",
        "ts": crate::utc_iso_now(),
        "ts_epoch": crate::epoch_secs(),
        "run_id": run_id,
        "lane": format!("duel-c{}", c.clone_idx),
        "clone_idx": c.clone_idx,
        "tier": c.tier.as_str(),
        "model": c.tier.default_model(),
        "state": state,
        "status": state,
        "wall_sec": wall_sec,
        "verify_exit": c.verify_exit,
        "diff_sha": short_sha,
        "diff_lines": c.diff_lines,
        "score": rounded_score,
        "uncached_tok": 0,
        "source": "duel",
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

fn resolve_clone_tiers(
    clones_csv: &str,
    no_grok: bool,
    has_runner: bool,
) -> Result<Vec<crate::Tier>, String> {
    let mut clone_tiers: Vec<crate::Tier> = Vec::new();
    for raw in clones_csv.split(',').map(str::trim).filter(|s| !s.is_empty()) {
        let t = crate::Tier::parse(raw, "", false)?;
        if (no_grok || has_runner) && t == crate::Tier::Tier2Grok {
            continue;
        }
        clone_tiers.push(t);
    }
    if clone_tiers.is_empty() && (no_grok || has_runner) {
        clone_tiers = if has_runner {
            vec![crate::Tier::Tier1Local]
        } else {
            vec![crate::Tier::Tier2Hydrogen, crate::Tier::Tier1Local]
        };
    }
    Ok(clone_tiers)
}

pub fn run_duel(args: &[String]) -> i32 {
    let no_grok = crate::army::no_grok_enabled();
    let mut task: Option<String> = None;
    let mut verify_cmd: Option<String> = None;
    let mut repo_arg = ".".to_string();
    let mut clones_csv = if no_grok {
        "tier2-hydrogen,tier1-local".to_string()
    } else {
        "tier2-grok,tier2-grok,tier2-hydrogen".to_string()
    };
    let mut explicit_clones = false;
    let mut timeout_sec: u64 = 120;
    let mut isolation = crate::containment::IsolationMode::None;
    let mut egress_allow: Vec<String> = Vec::new();
    let mut cpr_receipt_out: Option<PathBuf> = None;
    let mut runner_cmd: Option<String> = None;
    let mut out_patch: Option<PathBuf> = None;
    let mut dry_run = false;
    let mut as_json = false;
    let mut edict_id_arg: Option<String> = None;

    let start_idx = if args.first().map(|s| s.as_str()) == Some("duel") {
        1
    } else {
        0
    };
    let mut i = start_idx;
    while i < args.len() {
        match args[i].as_str() {
            "-h" | "--help" => {
                print_duel_help();
                return 0;
            }
            "--confined" => {
                if isolation == crate::containment::IsolationMode::None {
                    isolation = crate::containment::IsolationMode::WmSandbox;
                }
            }
            "--isolation" if i + 1 < args.len() => {
                match crate::containment::IsolationMode::parse(&args[i + 1]) {
                    Ok(m) => isolation = m,
                    Err(e) => {
                        eprintln!("[duel] {e}");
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
            "--dry-run" => dry_run = true,
            "--json" => as_json = true,
            "--edict-id" if i + 1 < args.len() => {
                edict_id_arg = Some(args[i + 1].clone());
                i += 1;
            }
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
            "--clones" if i + 1 < args.len() => {
                clones_csv = args[i + 1].clone();
                explicit_clones = true;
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
            "--conv" if i + 1 < args.len() => {
                i += 1;
            }
            other => {
                eprintln!("[duel] Unknown or incomplete argument: {other}");
                return 1;
            }
        }
        i += 1;
    }

    let task = match task.map(|s| s.trim().to_string()).filter(|s| !s.is_empty()) {
        Some(t) => t,
        None => {
            eprintln!("[duel] --task is required");
            return 1;
        }
    };
    let verify_cmd = match verify_cmd.map(|s| s.trim().to_string()).filter(|s| !s.is_empty()) {
        Some(v) => v,
        None => {
            eprintln!("[duel] --verify-cmd is required");
            return 1;
        }
    };

    let has_runner = runner_cmd
        .as_deref()
        .map(|s| !s.trim().is_empty())
        .unwrap_or(false);
    if !explicit_clones && has_runner {
        clones_csv = "tier1-local".to_string();
    }

    let clone_tiers = match resolve_clone_tiers(&clones_csv, no_grok, has_runner) {
        Ok(v) => v,
        Err(e) => {
            eprintln!("[duel] Invalid tier in --clones: {e}");
            return 1;
        }
    };
    if clone_tiers.is_empty() {
        eprintln!("[duel] --clones must specify at least one tier");
        return 1;
    }

    let repo_path = fs::canonicalize(&repo_arg).unwrap_or_else(|_| PathBuf::from(&repo_arg));
    let ts_epoch = crate::epoch_secs();
    let ts_iso = crate::utc_iso_now();
    let pid = std::process::id();
    let seq = DUEL_SEQ.fetch_add(1, Ordering::Relaxed);
    let run_id = format!("duel-{ts_epoch}-{pid}-{seq}");

    if dry_run {
        let clone_plan: Vec<Value> = clone_tiers
            .iter()
            .enumerate()
            .map(|(idx, t)| {
                json!({
                    "clone_idx": idx,
                    "tier": t.as_str(),
                    "model": t.default_model(),
                })
            })
            .collect();
        let mut core = Map::new();
        core.insert("schema".into(), json!("wm-duel-receipt/1.0"));
        core.insert("ok".into(), json!(true));
        core.insert("dry_run".into(), json!(true));
        core.insert("run_id".into(), json!(run_id));
        core.insert("ts".into(), json!(ts_iso));
        core.insert("ts_epoch".into(), json!(ts_epoch));
        core.insert("clones_total".into(), json!(clone_tiers.len()));
        core.insert("clones_passed".into(), json!(0));
        core.insert("winner".into(), Value::Null);
        core.insert("wall_ms".into(), json!(0));
        core.insert(
            "patch_path".into(),
            out_patch
                .as_ref()
                .map(|p| json!(p.to_string_lossy()))
                .unwrap_or(Value::Null),
        );
        core.insert("clones".into(), Value::Array(clone_plan));
        let cpr = format!(
            "[dry-run] duel run_id={run_id} clones={} repo={}",
            clone_tiers.len(),
            repo_path.display()
        );
        sign_and_print_receipt(core, &cpr, as_json);
        return 0;
    }

    if !is_git_repo_with_head(&repo_path) {
        eprintln!(
            "[duel] Repository {} is not a git repo with an existing HEAD commit",
            repo_path.display()
        );
        return 1;
    }

    let total_t0 = Instant::now();
    let mut guards: Vec<WorktreeGuard> = Vec::with_capacity(clone_tiers.len());
    let repo_s = repo_path.to_string_lossy().into_owned();

    for idx in 0..clone_tiers.len() {
        let base_wt = PathBuf::from(format!("/tmp/wm-duel-{pid}-{ts_epoch}-c{idx}"));
        let wt_dir = if base_wt.exists() {
            PathBuf::from(format!("/tmp/wm-duel-{pid}-{ts_epoch}-{seq}-c{idx}"))
        } else {
            base_wt
        };
        let wt_s = wt_dir.to_string_lossy().into_owned();
        let (ec, to, _, out) = run_process_timeout(
            "git",
            &[
                "-C".into(),
                repo_s.clone(),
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
        if ec != 0 || to || !wt_dir.is_dir() {
            eprintln!("[duel] Failed creating clone worktree c{idx}: {out}");
            return 1;
        }
        guards.push(WorktreeGuard {
            repo: repo_path.clone(),
            path: wt_dir,
            active: true,
        });
    }

    let runner_ref = runner_cmd.as_deref();
    let task_ref = task.as_str();
    let verify_ref = verify_cmd.as_str();
    let guards_ref = &guards;

    let kvm_opts = crate::containment::KvmExecOptions {
        egress_allow: egress_allow.clone(),
        cpr_receipt_out: cpr_receipt_out.clone(),
        require_rust_cpr: true,
        ..Default::default()
    };
    let kvm_opts_ref = &kvm_opts;

    let outcomes: Vec<CloneOutcome> = thread::scope(|s| {
        let mut handles = Vec::with_capacity(clone_tiers.len());
        for (idx, &tier) in clone_tiers.iter().enumerate() {
            let wt = guards_ref[idx].path.as_path();
            handles.push(s.spawn(move || {
                run_single_clone(idx, tier, wt, task_ref, verify_ref, runner_ref, timeout_sec, isolation, kvm_opts_ref)
            }));
        }
        handles
            .into_iter()
            .enumerate()
            .map(|(idx, h)| {
                h.join().unwrap_or_else(|_| CloneOutcome {
                    clone_idx: idx,
                    tier: clone_tiers[idx],
                    worker_exit: 1,
                    verify_exit: 1,
                    timed_out: false,
                    wall_ms: 0,
                    diff_text: String::new(),
                    diff_lines: 0,
                    diff_sha256: String::new(),
                    score: 0.0,
                    error_tail: "clone thread panicked".into(),
                })
            })
            .collect()
    });

    let clones_passed = outcomes.iter().filter(|c| c.score > 0.0).count();
    let winner_pos = outcomes
        .iter()
        .enumerate()
        .filter(|(_, c)| c.score > 0.0)
        .min_by(|(_, a), (_, b)| {
            b.score
                .total_cmp(&a.score)
                .then_with(|| a.diff_lines.cmp(&b.diff_lines))
                .then_with(|| a.wall_ms.cmp(&b.wall_ms))
                .then_with(|| a.clone_idx.cmp(&b.clone_idx))
        })
        .map(|(pos, _)| pos);

    let winner_clone_idx = winner_pos.map(|p| outcomes[p].clone_idx);
    for c in &outcomes {
        let won = winner_clone_idx == Some(c.clone_idx);
        emit_duel_beacon(&run_id, c, won);
    }

    let mut ok = winner_pos.is_some();
    let mut written_patch: Option<String> = None;
    if let Some(pos) = winner_pos {
        if let Some(ref patch_dest) = out_patch {
            if let Some(parent) = patch_dest.parent() {
                if !parent.as_os_str().is_empty() {
                    let _ = fs::create_dir_all(parent);
                }
            }
            if let Err(e) = fs::write(patch_dest, &outcomes[pos].diff_text) {
                eprintln!("[duel] Failed writing patch {}: {e}", patch_dest.display());
                ok = false;
            } else {
                written_patch = Some(patch_dest.to_string_lossy().into_owned());
            }
        }
    }

    drop(guards);

    let clone_json: Vec<Value> = outcomes
        .iter()
        .map(|c| {
            let won = winner_clone_idx == Some(c.clone_idx);
            json!({
                "clone_idx": c.clone_idx,
                "tier": c.tier.as_str(),
                "model": c.tier.default_model(),
                "worker_exit": c.worker_exit,
                "verify_exit": c.verify_exit,
                "timed_out": c.timed_out,
                "wall_ms": c.wall_ms,
                "diff_lines": c.diff_lines,
                "diff_sha256": c.diff_sha256,
                "score": (c.score * 10_000.0).round() / 10_000.0,
                "won": won,
                "error_tail": c.error_tail,
            })
        })
        .collect();

    let winner_val = winner_pos.map(|pos| {
        let w = &outcomes[pos];
        json!({
            "clone_idx": w.clone_idx,
            "tier": w.tier.as_str(),
            "model": w.tier.default_model(),
            "score": (w.score * 10_000.0).round() / 10_000.0,
            "wall_ms": w.wall_ms,
            "diff_lines": w.diff_lines,
            "diff_sha256": w.diff_sha256,
        })
    });

    let total_wall_ms = total_t0.elapsed().as_millis() as u64;
    let mut core = Map::new();
    core.insert("schema".into(), json!("wm-duel-receipt/1.0"));
    core.insert("ok".into(), json!(ok));
    core.insert("dry_run".into(), json!(false));
    core.insert("run_id".into(), json!(run_id));
    core.insert("ts".into(), json!(ts_iso));
    core.insert("ts_epoch".into(), json!(ts_epoch));
    core.insert("clones_total".into(), json!(outcomes.len()));
    core.insert("clones_passed".into(), json!(clones_passed));
    core.insert("winner".into(), winner_val.unwrap_or(Value::Null));
    core.insert("wall_ms".into(), json!(total_wall_ms));
    core.insert(
        "patch_path".into(),
        written_patch.map(|p| json!(p)).unwrap_or(Value::Null),
    );
    core.insert("clones".into(), Value::Array(clone_json));

    let win_desc = match winner_pos {
        Some(p) => format!(
            "c{}({}) score={:.1} diff_lines={}",
            outcomes[p].clone_idx,
            outcomes[p].tier.as_str(),
            outcomes[p].score,
            outcomes[p].diff_lines
        ),
        None => "none".to_string(),
    };
    let cpr = format!(
        "duel ok={ok} run_id={run_id} passed={clones_passed}/{} winner={win_desc} wall_ms={total_wall_ms}",
        outcomes.len()
    );
    sign_and_print_receipt(core, &cpr, as_json);

    if ok {
        if let Some(pos) = winner_pos {
            let winner = &outcomes[pos];
            if winner.verify_exit == 0 && !winner.timed_out {
                let braid_id = crate::resolve_braid_edict_id(edict_id_arg.as_deref(), None, &run_id);
                crate::emit_braid_completion(
                    &braid_id,
                    "duel",
                    winner.tier.as_str(),
                    0,
                    &winner.diff_sha256,
                    "duel verify passed",
                );
            }
        }
        0
    } else {
        1
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_duel_no_grok_and_runner_cmd_strips_tier2_grok() {
        let t1 = resolve_clone_tiers("tier2-grok,tier2-hydrogen", true, false).unwrap();
        assert_eq!(t1, vec![crate::Tier::Tier2Hydrogen]);

        let t2 = resolve_clone_tiers("tier2-grok", true, false).unwrap();
        assert_eq!(t2, vec![crate::Tier::Tier2Hydrogen, crate::Tier::Tier1Local]);

        let t3 = resolve_clone_tiers("tier2-grok", false, true).unwrap();
        assert_eq!(t3, vec![crate::Tier::Tier1Local]);
    }
}
