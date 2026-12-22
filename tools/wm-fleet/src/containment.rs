//! Zero-trust containment, Firecracker KVM verification, `wm-kekkai-trinity shell`
//! fail-closed screening, and local War Room Authority Grant Table (`containment.rs`).

use serde_json::{Value, json};
use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum IsolationMode {
    None,
    Bwrap,
    WmSandbox,
    Kvm,
}

impl IsolationMode {
    pub fn parse(raw: &str) -> Result<Self, String> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "none" | "off" | "host" => Ok(Self::None),
            "bwrap" => Ok(Self::Bwrap),
            "wm-sandbox" | "wm-sandbox-exec-v1" | "landlock" | "sandbox" | "confined" => {
                Ok(Self::WmSandbox)
            }
            "kvm" | "firecracker" | "microvm" => Ok(Self::Kvm),
            other => Err(format!(
                "invalid --isolation value '{other}' (expected none|bwrap|wm-sandbox|kvm)"
            )),
        }
    }

    pub fn as_str(&self) -> &'static str {
        match self {
            Self::None => "none",
            Self::Bwrap => "bwrap",
            Self::WmSandbox => "wm-sandbox",
            Self::Kvm => "kvm",
        }
    }
}

#[derive(Clone, Debug)]
pub struct KekkaiVerdict {
    pub available: bool,
    pub veto: bool,
    pub decision: String,
    pub reason: String,
    pub receipt_sha256: Option<String>,
    pub wall_ms: u64,
}

impl KekkaiVerdict {
    pub fn to_json(&self) -> Value {
        json!({
            "available": self.available,
            "veto": self.veto,
            "decision": self.decision,
            "reason": self.reason,
            "receipt_sha256": self.receipt_sha256,
            "wall_ms": self.wall_ms,
        })
    }
}

pub fn resolve_kekkai_trinity_bin() -> Option<PathBuf> {
    if let Ok(explicit) = env::var("WM_KEKKAI_TRINITY_BIN") {
        let p = PathBuf::from(explicit.trim());
        if p.is_file() {
            return Some(p);
        }
        return None;
    }
    if let Some(found) = crate::find_exec("wm-kekkai-trinity") {
        return Some(found);
    }
    let fallback = crate::home_dir().join(".local/bin/wm-kekkai-trinity");
    if fallback.is_file() {
        Some(fallback)
    } else {
        None
    }
}

/// Screen a shell command via the live 3-organ Safe-Rust `wm-kekkai-trinity shell` CLI.
/// When `fail_closed == true`, any missing binary, spawn error, non-JSON output, or non-ALLOW
/// decision returns `veto = true`.
pub fn kekkai_trinity_screen_shell(
    cmd: &str,
    bin_override: Option<&Path>,
    fail_closed: bool,
) -> KekkaiVerdict {
    let t0 = Instant::now();
    let bin = match bin_override {
        Some(p) if p.is_file() => Some(p.to_path_buf()),
        Some(_) => None,
        None => resolve_kekkai_trinity_bin(),
    };
    let Some(bin_path) = bin else {
        return KekkaiVerdict {
            available: false,
            veto: fail_closed,
            decision: if fail_closed {
                "VETO_FAIL_CLOSED".into()
            } else {
                "UNAVAILABLE".into()
            },
            reason: "wm-kekkai-trinity binary not found".into(),
            receipt_sha256: None,
            wall_ms: t0.elapsed().as_millis() as u64,
        };
    };

    let output = Command::new(&bin_path)
        .args(["shell", cmd])
        .stdin(Stdio::null())
        .output();
    let wall_ms = t0.elapsed().as_millis() as u64;
    let Ok(out) = output else {
        return KekkaiVerdict {
            available: false,
            veto: fail_closed,
            decision: if fail_closed {
                "VETO_FAIL_CLOSED".into()
            } else {
                "UNAVAILABLE".into()
            },
            reason: "failed to spawn wm-kekkai-trinity".into(),
            receipt_sha256: None,
            wall_ms,
        };
    };

    let stdout_s = String::from_utf8_lossy(&out.stdout);
    let last_line = stdout_s.lines().rev().find(|l| !l.trim().is_empty()).unwrap_or("");
    let Ok(val) = serde_json::from_str::<Value>(last_line) else {
        return KekkaiVerdict {
            available: false,
            veto: fail_closed,
            decision: if fail_closed {
                "VETO_FAIL_CLOSED".into()
            } else {
                "UNAVAILABLE".into()
            },
            reason: format!(
                "malformed wm-kekkai-trinity JSON (rc={})",
                out.status.code().unwrap_or(-1)
            ),
            receipt_sha256: None,
            wall_ms,
        };
    };

    let decision = val
        .get("decision")
        .and_then(|v| v.as_str())
        .unwrap_or("VETO")
        .to_ascii_uppercase();
    let veto = val.get("veto").and_then(|v| v.as_bool()).unwrap_or(true) || decision != "ALLOW";
    let reason = val
        .get("reason")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let receipt_sha256 = val
        .get("receipt_sha256")
        .and_then(|v| v.as_str())
        .map(|s| s.to_string());

    KekkaiVerdict {
        available: true,
        veto,
        decision,
        reason,
        receipt_sha256,
        wall_ms,
    }
}

fn resolve_mandala_fc_api_exec() -> Option<PathBuf> {
    if let Ok(explicit) = env::var("MANDALA_FC_API_EXEC") {
        let p = PathBuf::from(explicit.trim());
        if p.is_file() {
            return Some(p);
        }
    }
    let home = crate::home_dir();
    let candidates = [
        home.join("Desktop/front burner/repos/MANDALA_OS/gate-lite/runners/firecracker-snap-v1/mandala-fc-api-exec.py"),
        home.join(".local/share/mandala/mandala-fc-api-exec.py"),
    ];
    candidates.into_iter().find(|p| p.is_file())
}

fn resolve_fc_snapshot_dir() -> PathBuf {
    if let Ok(explicit) = env::var("MANDALA_FC_SNAPSHOT_DIR") {
        if !explicit.trim().is_empty() {
            return PathBuf::from(explicit.trim());
        }
    }
    crate::home_dir().join(".local/share/mandala/fc-snapshots/minimal-v1")
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct KvmExecOptions {
    pub egress_allow: Vec<String>,
    pub cpr_receipt_out: Option<PathBuf>,
    pub require_rust_cpr: bool,
    /// Optional command-bound SHA-256 + receipt proving Kekkai-Trinity already allowed this exact command.
    pub kekkai_prescreen_cmd_sha256: Option<String>,
    pub kekkai_prescreen_receipt: Option<String>,
}

/// Validate a command-bound Kekkai-Trinity pre-screen token (struct or direct parent-PID env binding).
/// Fails closed (returns `None`) if command SHA-256 differs, receipt is empty, or PPID does not match.
pub fn resolve_valid_kekkai_prescreen(verify_cmd: &str, opts: &KvmExecOptions) -> Option<String> {
    let expected_sha = crate::sha256_hex(verify_cmd.as_bytes());
    if let (Some(cmd_sha), Some(receipt)) = (
        opts.kekkai_prescreen_cmd_sha256.as_deref(),
        opts.kekkai_prescreen_receipt.as_deref(),
    ) {
        if cmd_sha == expected_sha && !receipt.trim().is_empty() {
            return Some(receipt.trim().to_string());
        }
    }
    if let (Ok(env_sha), Ok(env_receipt), Ok(env_ppid)) = (
        env::var("WM_KEKKAI_PRESCREEN_CMD_SHA256"),
        env::var("WM_KEKKAI_PRESCREEN_RECEIPT"),
        env::var("WM_KEKKAI_PRESCREEN_PPID"),
    ) {
        let cur_ppid = std::os::unix::process::parent_id().to_string();
        if env_sha.trim() == expected_sha
            && !env_receipt.trim().is_empty()
            && env_ppid.trim() == cur_ppid
        {
            return Some(env_receipt.trim().to_string());
        }
    }
    None
}

pub fn parse_egress_allow_csv(raw: &str) -> Vec<String> {
    let mut out = Vec::new();
    for part in raw.split(',') {
        let item = part.trim();
        if !item.is_empty() && !out.iter().any(|x| x == item) {
            out.push(item.to_string());
        }
    }
    out
}

fn resolve_mandala_ctl() -> Option<PathBuf> {
    if let Ok(explicit) = env::var("MANDALA_CTL_BIN") {
        let p = PathBuf::from(explicit.trim());
        if p.is_file() {
            return Some(p);
        }
    }
    if let Some(found) = crate::find_exec("mandala-ctl") {
        return Some(found);
    }
    let home_bin = crate::home_dir().join(".local/bin/mandala-ctl");
    home_bin.is_file().then_some(home_bin)
}

/// Execute `verify_cmd` inside a Firecracker v1.15.1 KVM microVM (AF_VSOCK + RO toolchain.ext4),
/// pre-screened fail-closed by `wm-kekkai-trinity shell`. Never downgrades to host shell.
#[allow(dead_code)]
pub fn run_verify_in_kvm(
    worktree: &Path,
    verify_cmd: &str,
    timeout_sec: u64,
) -> (i32, bool, u64, String) {
    run_verify_in_kvm_opts(worktree, verify_cmd, timeout_sec, &KvmExecOptions::default())
}

/// Execute `verify_cmd` inside zero-NIC Firecracker KVM with optional allowlisted `vsock:5253`
/// egress and dual-verified Mandala CPR 0.5.3 receipt emission via `mandala-ctl kvm-exec`.
pub fn run_verify_in_kvm_opts(
    worktree: &Path,
    verify_cmd: &str,
    timeout_sec: u64,
    opts: &KvmExecOptions,
) -> (i32, bool, u64, String) {
    let t0 = Instant::now();
    if resolve_valid_kekkai_prescreen(verify_cmd, opts).is_none() {
        let screen = kekkai_trinity_screen_shell(verify_cmd, None, true);
        if screen.veto {
            return (
                126,
                false,
                t0.elapsed().as_millis() as u64,
                format!(
                    "[kekkai-trinity VETO] decision={} reason={} receipt={}",
                    screen.decision,
                    screen.reason,
                    screen.receipt_sha256.as_deref().unwrap_or("none")
                ),
            );
        }
    }

    if !opts.egress_allow.is_empty() || opts.cpr_receipt_out.is_some() {
        let Some(ctl_bin) = resolve_mandala_ctl() else {
            return (
                127,
                false,
                t0.elapsed().as_millis() as u64,
                "[kvm fail-closed] mandala-ctl binary not found for allowlisted egress / CPR 0.5.3 receipt".into(),
            );
        };
        let mut cmd_args: Vec<String> = vec![
            "kvm-exec".into(),
            "--workspace".into(),
            worktree.to_string_lossy().into_owned(),
            "--cmd".into(),
            verify_cmd.to_string(),
            "--timeout-s".into(),
            timeout_sec.to_string(),
            "--json".into(),
        ];
        for dest in &opts.egress_allow {
            cmd_args.push("--egress-allow".into());
            cmd_args.push(dest.clone());
        }
        if let Some(ref receipt_p) = opts.cpr_receipt_out {
            cmd_args.push("--receipt-out".into());
            cmd_args.push(receipt_p.to_string_lossy().into_owned());
        }
        if opts.require_rust_cpr {
            cmd_args.push("--require-rust".into());
        }

        let child = Command::new(&ctl_bin)
            .args(&cmd_args)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn();
        let (rc, timed_out, raw_stdout, raw_stderr) = match child {
            Ok(mut c) => {
                let deadline = Instant::now() + Duration::from_secs(timeout_sec + 15);
                let mut timed = false;
                loop {
                    match c.try_wait() {
                        Ok(Some(_)) => break,
                        Ok(None) => {
                            if Instant::now() >= deadline {
                                timed = true;
                                let _ = c.kill();
                                break;
                            }
                            std::thread::sleep(Duration::from_millis(20));
                        }
                        Err(_) => break,
                    }
                }
                let out = c.wait_with_output().ok();
                let code = if timed {
                    124
                } else {
                    out.as_ref().and_then(|o| o.status.code()).unwrap_or(1)
                };
                let so = out
                    .as_ref()
                    .map(|o| String::from_utf8_lossy(&o.stdout).into_owned())
                    .unwrap_or_default();
                let se = out
                    .as_ref()
                    .map(|o| String::from_utf8_lossy(&o.stderr).into_owned())
                    .unwrap_or_default();
                (code, timed, so, se)
            }
            Err(e) => (
                127,
                false,
                String::new(),
                format!("[kvm fail-closed] spawn mandala-ctl failed: {e}"),
            ),
        };

        if timed_out {
            return (124, true, t0.elapsed().as_millis() as u64, raw_stderr);
        }
        if let Ok(parsed) = serde_json::from_str::<Value>(raw_stdout.trim()) {
            let dual_ok = parsed
                .get("cpr_dual_verified")
                .and_then(|v| v.as_bool())
                .unwrap_or(false);
            let sha = parsed
                .get("cpr_bundle_sha256")
                .and_then(|v| v.as_str())
                .unwrap_or("none");
            let mut combined = parsed
                .get("stdout")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            let gerr = parsed.get("stderr").and_then(|v| v.as_str()).unwrap_or("");
            if !gerr.trim().is_empty() {
                if !combined.is_empty() {
                    combined.push('\n');
                }
                combined.push_str(gerr);
            }
            if let Some(err_s) = parsed.get("error").and_then(|v| v.as_str()) {
                let detail = parsed.get("detail").and_then(|v| v.as_str()).unwrap_or("");
                if !combined.is_empty() {
                    combined.push('\n');
                }
                combined.push_str(&format!("[kvm-exec {err_s}] {detail}"));
            }
            let eg_count = parsed
                .get("egress")
                .and_then(|v| v.as_array())
                .map(|a| a.len())
                .unwrap_or(0);
            if !combined.is_empty() && !combined.ends_with('\n') {
                combined.push('\n');
            }
            combined.push_str(&format!(
                "[mandala-cpr] dual_verified={dual_ok} sha256={sha} egress_events={eg_count}"
            ));
            let final_rc = if !dual_ok && rc == 0 { 125 } else { rc };
            return (final_rc, false, t0.elapsed().as_millis() as u64, combined);
        }
        let mut fallback = raw_stdout;
        if !raw_stderr.trim().is_empty() {
            if !fallback.is_empty() {
                fallback.push('\n');
            }
            fallback.push_str(&raw_stderr);
        }
        let final_rc = if rc == 0 { 125 } else { rc };
        return (final_rc, false, t0.elapsed().as_millis() as u64, fallback);
    }

    let Some(fc_bin) = env::var("MANDALA_FC_BIN")
        .ok()
        .map(PathBuf::from)
        .filter(|p| p.is_file())
        .or_else(|| crate::find_exec("firecracker"))
        .or_else(|| {
            let p = crate::home_dir().join(".local/bin/firecracker");
            p.is_file().then_some(p)
        })
    else {
        return (
            127,
            false,
            t0.elapsed().as_millis() as u64,
            "[kvm fail-closed] firecracker binary not found".into(),
        );
    };

    let Some(api_exec) = resolve_mandala_fc_api_exec() else {
        return (
            127,
            false,
            t0.elapsed().as_millis() as u64,
            "[kvm fail-closed] mandala-fc-api-exec.py not found (set MANDALA_FC_API_EXEC)".into(),
        );
    };

    let snap_dir = resolve_fc_snapshot_dir();
    let vmstate = snap_dir.join("vmstate.snap");
    let mem_snap = snap_dir.join("mem.snap");
    if !vmstate.is_file() || !mem_snap.is_file() || !Path::new("/dev/kvm").exists() {
        return (
            126,
            false,
            t0.elapsed().as_millis() as u64,
            format!(
                "[kvm fail-closed] /dev/kvm or Firecracker snapshot missing under {}",
                snap_dir.display()
            ),
        );
    }

    let payload_path = env::temp_dir().join(format!(
        "wm-fleet-kvm-payload-{}-{}.json",
        std::process::id(),
        t0.elapsed().as_nanos()
    ));
    let payload = json!({
        "schema": "wm-sandbox-exec-v1",
        "program": "/bin/sh",
        "args": ["-c", verify_cmd],
        "workspace": worktree.to_string_lossy(),
        "rw": false,
        "net": false,
    });
    if let Err(e) = fs::write(&payload_path, payload.to_string()) {
        return (
            126,
            false,
            t0.elapsed().as_millis() as u64,
            format!("[kvm fail-closed] payload write failed: {e}"),
        );
    }

    let child = Command::new("python3")
        .args([
            api_exec.to_string_lossy().as_ref(),
            "--fc-bin",
            fc_bin.to_string_lossy().as_ref(),
            "--vmstate",
            vmstate.to_string_lossy().as_ref(),
            "--mem",
            mem_snap.to_string_lossy().as_ref(),
            "--payload",
            payload_path.to_string_lossy().as_ref(),
            "--timeout-s",
            &timeout_sec.to_string(),
            "--control-transport",
            "auto",
        ])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn();

    let (rc, timed_out, out_str) = match child {
        Ok(mut c) => {
            let deadline = Instant::now() + Duration::from_secs(timeout_sec + 5);
            let mut timed = false;
            loop {
                match c.try_wait() {
                    Ok(Some(_)) => break,
                    Ok(None) => {
                        if Instant::now() >= deadline {
                            timed = true;
                            let _ = c.kill();
                            break;
                        }
                        std::thread::sleep(Duration::from_millis(20));
                    }
                    Err(_) => break,
                }
            }
            let out = c.wait_with_output().ok();
            let code = if timed {
                124
            } else {
                out.as_ref().and_then(|o| o.status.code()).unwrap_or(1)
            };
            let mut combined = String::new();
            if let Some(o) = out {
                combined.push_str(&String::from_utf8_lossy(&o.stdout));
                let err_s = String::from_utf8_lossy(&o.stderr);
                if !err_s.trim().is_empty() {
                    if !combined.is_empty() {
                        combined.push('\n');
                    }
                    combined.push_str(&err_s);
                }
            }
            (code, timed, combined)
        }
        Err(e) => (127, false, format!("[kvm fail-closed] spawn python3 failed: {e}")),
    };
    let _ = fs::remove_file(&payload_path);
    (rc, timed_out, t0.elapsed().as_millis() as u64, out_str)
}

/// Unified verify command executor supporting `none`, `bwrap`, and fail-closed `kvm` (+ Kekkai-Trinity).
#[allow(dead_code)]
pub fn run_verify_with_isolation(
    worktree: &Path,
    verify_cmd: &str,
    timeout_sec: u64,
    isolation: IsolationMode,
    run_proc: fn(&str, &[String], &Path, &[(&str, &str)], u64, usize) -> (i32, bool, u64, String),
) -> (i32, bool, u64, String) {
    run_verify_with_isolation_opts(
        worktree,
        verify_cmd,
        timeout_sec,
        isolation,
        &KvmExecOptions::default(),
        run_proc,
    )
}

fn env_flag_true(name: &str) -> bool {
    env::var(name)
        .map(|v| matches!(v.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes"))
        .unwrap_or(false)
}

fn resolve_wm_sandbox_and_verify_abi8() -> Result<PathBuf, String> {
    let bin = if let Ok(explicit) = env::var("WM_SANDBOX_BIN") {
        let trimmed = explicit.trim();
        if trimmed.is_empty() {
            return Err("fail-closed: WM_SANDBOX_BIN is empty".into());
        }
        let p = PathBuf::from(trimmed);
        if !p.is_file() {
            return Err(format!(
                "fail-closed: WM_SANDBOX_BIN='{}' not found",
                p.display()
            ));
        }
        p
    } else {
        crate::find_exec("wm-sandbox")
            .ok_or_else(|| "fail-closed: wm-sandbox binary not found".to_string())?
    };

    if !env_flag_true("WM_SANDBOX_ALLOW_LEGACY_ABI") {
        let out = Command::new(&bin).arg("--probe").output().map_err(|e| {
            format!(
                "fail-closed: failed to probe wm-sandbox '{}': {e}",
                bin.display()
            )
        })?;
        if !out.status.success() {
            return Err(format!(
                "fail-closed: wm-sandbox --probe exited {:?}",
                out.status.code()
            ));
        }
        let val: Value = serde_json::from_slice(&out.stdout)
            .map_err(|e| format!("fail-closed: wm-sandbox --probe invalid JSON: {e}"))?;
        let supported = val
            .get("landlock_supported")
            .and_then(|v| v.as_bool())
            .unwrap_or(false);
        let abi = val
            .get("kernel_landlock_abi")
            .and_then(|v| v.as_u64())
            .unwrap_or(0);
        if !supported || abi < 8 {
            return Err(format!(
                "fail-closed: wm-sandbox Landlock ABI >= 8 required (got supported={supported}, abi={abi})"
            ));
        }
    }
    Ok(bin)
}

/// Unified verify command executor with explicit KVM egress allowlist and CPR 0.5.3 receipt options.
pub fn run_verify_with_isolation_opts(
    worktree: &Path,
    verify_cmd: &str,
    timeout_sec: u64,
    isolation: IsolationMode,
    kvm_opts: &KvmExecOptions,
    run_proc: fn(&str, &[String], &Path, &[(&str, &str)], u64, usize) -> (i32, bool, u64, String),
) -> (i32, bool, u64, String) {
    match isolation {
        IsolationMode::Kvm => run_verify_in_kvm_opts(worktree, verify_cmd, timeout_sec, kvm_opts),
        IsolationMode::WmSandbox => {
            let bin = match resolve_wm_sandbox_and_verify_abi8() {
                Ok(b) => b,
                Err(e) => return (126, false, 0, e),
            };
            let shell = if Path::new("/bin/bash").is_file() {
                "/bin/bash"
            } else {
                "/bin/sh"
            };
            let wt_s = worktree.to_string_lossy().into_owned();
            let envelope = json!({
                "schema": "wm-sandbox-exec-v1",
                "program": shell,
                "args": ["-c", verify_cmd],
                "net": false,
                "workspace": wt_s,
                "rw": true,
            });
            let mut ro_paths: Vec<String> = Vec::new();
            if let Ok(extra_ro) = env::var("WM_SANDBOX_RO_PATHS") {
                for seg in extra_ro.split(':').map(str::trim).filter(|s| !s.is_empty()) {
                    ro_paths.push(seg.to_string());
                }
            }
            let home = crate::home_dir();
            for default_ro in [
                home.join(".local/bin"),
                home.join(".local/share/whitemagic"),
            ] {
                if default_ro.exists() {
                    let s = default_ro.to_string_lossy().into_owned();
                    if !ro_paths.iter().any(|p| p == &s) {
                        ro_paths.push(s);
                    }
                }
            }
            let mut args: Vec<String> = Vec::new();
            if !ro_paths.is_empty() {
                args.push("--ro".into());
                args.push(ro_paths.join(":"));
            }
            args.push("--exec".into());
            args.push(envelope.to_string());
            run_proc(
                &bin.to_string_lossy(),
                &args,
                worktree,
                &[],
                timeout_sec,
                262_144,
            )
        }
        IsolationMode::Bwrap => {
            let wt_s = worktree.to_string_lossy().into_owned();
            if let Some(bwrap) = crate::find_exec("bwrap") {
                let args = vec![
                    "--ro-bind".into(),
                    "/".into(),
                    "/".into(),
                    "--dev".into(),
                    "/dev".into(),
                    "--proc".into(),
                    "/proc".into(),
                    "--tmpfs".into(),
                    "/tmp".into(),
                    "--ro-bind".into(),
                    wt_s.clone(),
                    wt_s.clone(),
                    "--chdir".into(),
                    wt_s,
                    "--unshare-net".into(),
                    "--die-with-parent".into(),
                    "/bin/bash".into(),
                    "-c".into(),
                    verify_cmd.to_string(),
                ];
                return run_proc(
                    &bwrap.to_string_lossy(),
                    &args,
                    worktree,
                    &[],
                    timeout_sec,
                    262_144,
                );
            }
            let shell = if Path::new("/bin/bash").is_file() {
                "/bin/bash"
            } else {
                "/bin/sh"
            };
            run_proc(
                shell,
                &["-c".into(), verify_cmd.to_string()],
                worktree,
                &[],
                timeout_sec,
                262_144,
            )
        }
        IsolationMode::None => {
            let shell = if Path::new("/bin/bash").is_file() {
                "/bin/bash"
            } else {
                "/bin/sh"
            };
            run_proc(
                shell,
                &["-c".into(), verify_cmd.to_string()],
                worktree,
                &[],
                timeout_sec,
                262_144,
            )
        }
    }
}

// ==================== Local War Room Authority Grant Table ====================

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct AuthorityGrant {
    pub principal: String,
    pub capabilities: Vec<String>,
    pub resource_scopes: Vec<String>,
    pub expires_unix: Option<u64>,
    pub revoked: bool,
    pub note: String,
}

impl AuthorityGrant {
    pub fn to_json(&self) -> Value {
        json!({
            "principal": self.principal,
            "capabilities": self.capabilities,
            "resource_scopes": self.resource_scopes,
            "expires_unix": self.expires_unix,
            "revoked": self.revoked,
            "note": self.note,
        })
    }

    pub fn from_json(v: &Value) -> Option<Self> {
        let principal = v.get("principal")?.as_str()?.trim().to_string();
        if principal.is_empty() {
            return None;
        }
        let capabilities = v
            .get("capabilities")
            .and_then(|a| a.as_array())
            .map(|arr| {
                arr.iter()
                    .filter_map(|x| x.as_str().map(|s| s.trim().to_ascii_lowercase()))
                    .filter(|s| !s.is_empty())
                    .collect()
            })
            .unwrap_or_default();
        let resource_scopes = v
            .get("resource_scopes")
            .and_then(|a| a.as_array())
            .map(|arr| {
                arr.iter()
                    .filter_map(|x| x.as_str().map(|s| s.trim().to_string()))
                    .filter(|s| !s.is_empty())
                    .collect()
            })
            .unwrap_or_else(|| vec!["*".into()]);
        let expires_unix = v.get("expires_unix").and_then(|x| x.as_u64());
        let revoked = v.get("revoked").and_then(|x| x.as_bool()).unwrap_or(false);
        let note = v.get("note").and_then(|x| x.as_str()).unwrap_or("").to_string();
        Some(Self {
            principal,
            capabilities,
            resource_scopes,
            expires_unix,
            revoked,
            note,
        })
    }
}

#[derive(Clone, Debug)]
pub struct AuthorityTable {
    pub grants: Vec<AuthorityGrant>,
}

impl AuthorityTable {
    pub fn default_local() -> Self {
        let full_caps: Vec<String> = ["enqueue", "pivot", "pause", "resume", "escalate", "kvm"]
            .into_iter()
            .map(String::from)
            .collect();
        let trusted = [
            ("cli", "local operator CLI"),
            ("operator", "local human operator"),
            ("ambition-sync", "local systemd ambition-sync bridge"),
            ("COORDINATION", "Sangha War Room coordination officer"),
            ("sangha-army-arch", "Sangha Army architecture officer"),
            ("wm-army-daemon", "local army daemon"),
        ];
        Self {
            grants: trusted
                .into_iter()
                .map(|(p, note)| AuthorityGrant {
                    principal: p.into(),
                    capabilities: full_caps.clone(),
                    resource_scopes: vec!["*".into()],
                    expires_unix: None,
                    revoked: false,
                    note: note.into(),
                })
                .collect(),
        }
    }

    pub fn load_or_default(path: &Path) -> Self {
        let Ok(txt) = fs::read_to_string(path) else {
            return Self::default_local();
        };
        let Ok(val) = serde_json::from_str::<Value>(&txt) else {
            return Self::default_local();
        };
        let Some(arr) = val.get("grants").and_then(|v| v.as_array()) else {
            return Self::default_local();
        };
        let grants: Vec<AuthorityGrant> = arr.iter().filter_map(AuthorityGrant::from_json).collect();
        Self { grants }
    }

    pub fn save(&self, path: &Path) -> Result<(), String> {
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent).map_err(|e| format!("mkdir authority dir: {e}"))?;
        }
        let body = json!({
            "schema": "wm-army-authority/1.0",
            "updated_at": crate::utc_iso_now(),
            "grants": self.grants.iter().map(AuthorityGrant::to_json).collect::<Vec<_>>(),
        });
        let tmp = path.with_extension("json.tmp");
        let bytes = serde_json::to_vec_pretty(&body).map_err(|e| format!("serialize authority: {e}"))?;
        fs::write(&tmp, bytes).map_err(|e| format!("write authority tmp: {e}"))?;
        fs::rename(&tmp, path).map_err(|e| format!("rename authority: {e}"))?;
        Ok(())
    }

    pub fn upsert_grant(&mut self, grant: AuthorityGrant) {
        if let Some(existing) = self
            .grants
            .iter_mut()
            .find(|g| g.principal.eq_ignore_ascii_case(&grant.principal))
        {
            *existing = grant;
        } else {
            self.grants.push(grant);
        }
    }

    pub fn revoke(&mut self, principal: &str) -> bool {
        let mut changed = false;
        for g in &mut self.grants {
            if g.principal.eq_ignore_ascii_case(principal) {
                g.revoked = true;
                changed = true;
            }
        }
        changed
    }

    /// Fail-closed check: returns Ok(()) only if a non-revoked, unexpired grant matches
    /// `principal` (or wildcard `"*"`), permits `capability`, and covers `resource`.
    pub fn authorize(
        &self,
        principal: &str,
        capability: &str,
        resource: Option<&str>,
        now_unix: u64,
    ) -> Result<(), String> {
        let cap_low = capability.trim().to_ascii_lowercase();
        let exact = self
            .grants
            .iter()
            .find(|g| g.principal.eq_ignore_ascii_case(principal));
        let grant = exact.or_else(|| self.grants.iter().find(|g| g.principal == "*"));
        let Some(g) = grant else {
            return Err(format!(
                "principal '{principal}' has no War Room authority grant for '{cap_low}'"
            ));
        };
        if g.revoked {
            return Err(format!("authority grant for '{}' is revoked", g.principal));
        }
        if let Some(exp) = g.expires_unix {
            if now_unix >= exp {
                return Err(format!(
                    "authority grant for '{}' expired at {exp}",
                    g.principal
                ));
            }
        }
        let cap_ok = g
            .capabilities
            .iter()
            .any(|c| c == "*" || c.eq_ignore_ascii_case(&cap_low));
        if !cap_ok {
            return Err(format!(
                "principal '{}' lacks capability '{cap_low}'",
                g.principal
            ));
        }
        if let Some(res) = resource {
            if !res.trim().is_empty() {
                let scope_ok = g
                    .resource_scopes
                    .iter()
                    .any(|s| s == "*" || s.eq_ignore_ascii_case(res));
                if !scope_ok {
                    return Err(format!(
                        "principal '{}' not authorized for resource '{res}'",
                        g.principal
                    ));
                }
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_isolation_mode_parse() {
        assert_eq!(IsolationMode::parse("none").unwrap(), IsolationMode::None);
        assert_eq!(IsolationMode::parse("bwrap").unwrap(), IsolationMode::Bwrap);
        assert_eq!(IsolationMode::parse("wm-sandbox").unwrap(), IsolationMode::WmSandbox);
        assert_eq!(IsolationMode::parse("sandbox").unwrap(), IsolationMode::WmSandbox);
        assert_eq!(IsolationMode::parse("confined").unwrap(), IsolationMode::WmSandbox);
        assert_eq!(IsolationMode::parse("kvm").unwrap(), IsolationMode::Kvm);
        assert_eq!(IsolationMode::parse("firecracker").unwrap(), IsolationMode::Kvm);
        assert!(IsolationMode::parse("bogus").is_err());
    }

    #[test]
    fn test_wm_sandbox_fails_closed_when_missing() {
        let prev = env::var_os("WM_SANDBOX_BIN");
        unsafe {
            env::set_var("WM_SANDBOX_BIN", "/nonexistent/wm-sandbox-missing");
        }
        let res = resolve_wm_sandbox_and_verify_abi8();
        unsafe {
            match prev {
                Some(v) => env::set_var("WM_SANDBOX_BIN", v),
                None => env::remove_var("WM_SANDBOX_BIN"),
            }
        }
        assert!(res.is_err());
        assert!(res.unwrap_err().contains("fail-closed"));
    }

    #[test]
    fn test_kekkai_trinity_fails_closed_when_missing() {
        let v = kekkai_trinity_screen_shell("echo ok", Some(Path::new("/nonexistent/trinity")), true);
        assert!(!v.available);
        assert!(v.veto);
        assert_eq!(v.decision, "VETO_FAIL_CLOSED");
    }

    #[test]
    fn test_authority_table_grant_scope_expiry_and_revoke() {
        let mut tbl = AuthorityTable::default_local();
        assert!(tbl.authorize("operator", "pivot", Some("repo:MANDALA_OS"), 1000).is_ok());
        assert!(tbl.authorize("unknown-agent", "pivot", Some("repo:MANDALA_OS"), 1000).is_err());

        tbl.upsert_grant(AuthorityGrant {
            principal: "scout-bot".into(),
            capabilities: vec!["enqueue".into()],
            resource_scopes: vec!["repo:MANDALA_OS".into()],
            expires_unix: Some(2000),
            revoked: false,
            note: "scoped test grant".into(),
        });
        assert!(tbl.authorize("scout-bot", "enqueue", Some("repo:MANDALA_OS"), 1500).is_ok());
        assert!(tbl.authorize("scout-bot", "pivot", Some("repo:MANDALA_OS"), 1500).is_err());
        assert!(tbl.authorize("scout-bot", "enqueue", Some("repo:OTHER"), 1500).is_err());
        assert!(tbl.authorize("scout-bot", "enqueue", Some("repo:MANDALA_OS"), 2001).is_err());

        assert!(tbl.revoke("scout-bot"));
        assert!(tbl.authorize("scout-bot", "enqueue", Some("repo:MANDALA_OS"), 1500).is_err());
    }

    #[test]
    fn test_parse_egress_allow_csv_dedups_and_trims() {
        let parsed = parse_egress_allow_csv("github.com:443, 127.0.0.1:8443 , github.com:443, ");
        assert_eq!(parsed, vec!["github.com:443", "127.0.0.1:8443"]);
    }
}
