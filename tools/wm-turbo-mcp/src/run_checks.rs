use crate::squeeze::try_run_with_wm_squeeze;
use crate::util::{
    CorruptedItem, DEFAULT_INLINE_MAX_BYTES, ExecResult, MCP_CALL_BUDGET_SEC, ParsedArray,
    SandboxKind, append_lakshmi_trailer, clamp_int, describe_value_type, find_sandbox_runner,
    fit_sections_to_byte_budget, format_compact_command_output, format_corrupted_array_error,
    normalize_terminal_output, parse_maybe_json_array, resolve_path, run_shell_command,
    run_shell_command_confined, truncate_with_byte_notice, truncate_with_notice,
};
use regex::Regex;
use serde_json::{Map, Value};
use std::env;
use std::fs;
use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Mutex, OnceLock};
use std::thread;
use std::time::{Duration, Instant};

pub const RUN_CHECKS_MAX_BUDGET_SEC: usize = 145;

pub fn is_unredirected_setsid_launch(command: &str) -> bool {
    static SETSID_RE: OnceLock<Regex> = OnceLock::new();
    static REDIR_RE: OnceLock<Regex> = OnceLock::new();
    let setsid_re = SETSID_RE.get_or_init(|| {
        Regex::new(r"(?:^|(?:&&|\|\||[;|(])\s*)setsid\s+").expect("valid regex")
    });
    if !setsid_re.is_match(command) {
        return false;
    }
    let redir_re = REDIR_RE.get_or_init(|| Regex::new(r"(?:>|>>|&>)\s*\S+").expect("valid regex"));
    !redir_re.is_match(command)
}

struct NormalizedCmd {
    name: String,
    command: String,
    cwd: PathBuf,
    timeout_ms: u64,
}

struct CheckOutcome {
    spec: NormalizedCmd,
    result: Option<ExecResult>,
    passed: bool,
    squeezed: bool,
}

pub fn run_checks(args: &Map<String, Value>) -> (String, bool) {
    let parsed = parse_maybe_json_array(args.get("commands"));
    let raw_cmds = match parsed {
        ParsedArray::Ok(v) => v,
        ParsedArray::CorruptedLiteral(lit) => {
            return (
                format_corrupted_array_error(
                    "Validation failed",
                    "run_checks",
                    &[CorruptedItem {
                        label: "commands".into(),
                        value_desc: describe_value_type(Some(&lit)),
                        expected: "an array of command specs".into(),
                    }],
                    "immediately fall back to a single compound run_command call.",
                ),
                true,
            );
        }
        ParsedArray::WrongType
            if matches!(args.get("commands"), Some(Value::Bool(_)) | Some(Value::Null)) =>
        {
            return (
                format_corrupted_array_error(
                    "Validation failed",
                    "run_checks",
                    &[CorruptedItem {
                        label: "commands".into(),
                        value_desc: describe_value_type(args.get("commands")),
                        expected: "an array of command specs".into(),
                    }],
                    "immediately fall back to a single compound run_command call.",
                ),
                true,
            );
        }
        _ => {
            return (
                "Error: 'commands' must be a non-empty array of check commands.".into(),
                true,
            );
        }
    };

    if raw_cmds.is_empty() {
        return (
            "Error: 'commands' must be a non-empty array of check commands.".into(),
            true,
        );
    }
    if raw_cmds.len() > 12 {
        return (
            "Error: 'commands' supports at most 12 commands per call.".into(),
            true,
        );
    }

    let mut corrupted = Vec::new();
    for (i, raw) in raw_cmds.iter().enumerate() {
        if !raw.is_string() && !raw.is_object() {
            corrupted.push(CorruptedItem {
                label: format!("commands[{i}]"),
                value_desc: describe_value_type(Some(raw)),
                expected: "a command string or object ({ name?, command, cwd?, timeoutSec? })"
                    .into(),
            });
        }
    }
    if !corrupted.is_empty() {
        return (
            format_corrupted_array_error(
                "Validation failed",
                "run_checks",
                &corrupted,
                "immediately fall back to a single compound run_command call.",
            ),
            true,
        );
    }

    let base_cwd = match args.get("cwd").and_then(|v| v.as_str()) {
        Some(c) if !c.trim().is_empty() => resolve_path(c, None),
        _ => env::current_dir().unwrap_or_else(|_| PathBuf::from(".")),
    };
    match fs::metadata(&base_cwd) {
        Ok(m) if m.is_dir() => {}
        Ok(_) => return (format!("Error: cwd is not a directory: {}", base_cwd.display()), true),
        Err(_) => return (format!("Error: cwd does not exist: {}", base_cwd.display()), true),
    }

    let concurrency = clamp_int(args.get("concurrency"), 1, 8, 4) as usize;
    let max_cmd_timeout_sec = MCP_CALL_BUDGET_SEC.min(RUN_CHECKS_MAX_BUDGET_SEC) as i64;
    let default_timeout_sec = clamp_int(args.get("timeoutSec"), 1, max_cmd_timeout_sec, 60) as u64;
    let output_mode = if args.get("outputMode").and_then(|v| v.as_str()) == Some("full") {
        "full"
    } else {
        "compact"
    };
    let no_squeeze = args.get("noSqueeze").and_then(|v| v.as_bool()).unwrap_or(false);
    let confined = match args.get("confined") {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(other) => {
            return (
                format!(
                    "Error: 'confined' must be a boolean (received {}).",
                    describe_value_type(Some(other))
                ),
                true,
            );
        }
    };
    let sandbox_cfg: Option<(PathBuf, SandboxKind)> = if confined {
        match find_sandbox_runner() {
            Ok(cfg) => Some(cfg),
            Err(err_msg) => return (err_msg, true),
        }
    } else {
        None
    };
    let max_chars = clamp_int(
        args.get("maxChars"),
        500,
        DEFAULT_INLINE_MAX_BYTES as i64,
        8_000,
    ) as usize;
    let max_bytes = DEFAULT_INLINE_MAX_BYTES;

    let mut normalized = Vec::with_capacity(raw_cmds.len());
    for (i, raw) in raw_cmds.iter().enumerate() {
        let (name_opt, cmd_str, cwd_val, to_val) = match raw {
            Value::String(s) => (None, s.as_str(), None, None),
            Value::Object(o) => (
                o.get("name").and_then(|v| v.as_str()),
                o.get("command").and_then(|v| v.as_str()).unwrap_or(""),
                o.get("cwd"),
                o.get("timeoutSec"),
            ),
            _ => unreachable!(),
        };
        if cmd_str.trim().is_empty() {
            return (
                format!("Error: commands[{i}] must contain a non-empty 'command' string."),
                true,
            );
        }
        let cmd_cwd = match cwd_val {
            None | Some(Value::Null) => base_cwd.clone(),
            Some(Value::String(s)) => {
                let t = s.trim();
                if t.is_empty() {
                    base_cwd.clone()
                } else {
                    let resolved = resolve_path(t, Some(&base_cwd));
                    match fs::metadata(&resolved) {
                        Ok(m) if m.is_dir() => resolved,
                        Ok(_) => {
                            return (
                                format!(
                                    "Error: commands[{i}].cwd is not a directory: {}",
                                    resolved.display()
                                ),
                                true,
                            );
                        }
                        Err(_) => {
                            return (
                                format!(
                                    "Error: commands[{i}].cwd does not exist: {}",
                                    resolved.display()
                                ),
                                true,
                            );
                        }
                    }
                }
            }
            _ => return (format!("Error: commands[{i}].cwd must be a string path."), true),
        };
        let cmd_timeout_sec = clamp_int(
            to_val,
            1,
            max_cmd_timeout_sec,
            default_timeout_sec as i64,
        ) as u64;
        let name = name_opt
            .map(|s| s.trim())
            .filter(|s| !s.is_empty())
            .map(|s| s.to_string())
            .unwrap_or_else(|| format!("check-{}", i + 1));
        normalized.push(NormalizedCmd {
            name,
            command: cmd_str.trim().to_string(),
            cwd: cmd_cwd,
            timeout_ms: cmd_timeout_sec * 1000,
        });
    }

    let safe_budget_ms = (MCP_CALL_BUDGET_SEC.min(RUN_CHECKS_MAX_BUDGET_SEC) as u64) * 1000;
    let wall_start = Instant::now();
    let deadline = wall_start + Duration::from_millis(safe_budget_ms);

    let total = normalized.len();
    let results_slot: Mutex<Vec<Option<CheckOutcome>>> =
        Mutex::new((0..total).map(|_| None).collect());
    let next_idx = AtomicUsize::new(0);
    let specs_ref = &normalized;
    let worker_count = concurrency.min(total);

    thread::scope(|s| {
        for _ in 0..worker_count {
            s.spawn(|| loop {
                let idx = next_idx.fetch_add(1, Ordering::Relaxed);
                if idx >= total {
                    break;
                }
                let spec = &specs_ref[idx];
                let now = Instant::now();
                let outcome = if now >= deadline
                    || deadline.saturating_duration_since(now).as_millis() < 250
                {
                    CheckOutcome {
                        spec: NormalizedCmd {
                            name: spec.name.clone(),
                            command: spec.command.clone(),
                            cwd: spec.cwd.clone(),
                            timeout_ms: spec.timeout_ms,
                        },
                        result: None,
                        passed: false,
                        squeezed: false,
                    }
                } else {
                    let rem_ms = deadline.saturating_duration_since(now).as_millis() as u64;
                    let eff_to = spec.timeout_ms.min(rem_ms);
                    let mut squeezed = false;
                    let res = if is_unredirected_setsid_launch(&spec.command) {
                        ExecResult {
                            stdout: String::new(),
                            stderr: "Blocked unredirected `setsid` launch in run_checks (would hold MCP stdio pipes open). Redirect stdio (`</dev/null >/dev/null 2>&1 &`) or use `run_command` with `IsDaemon: true`.".into(),
                            exit_code: Some(1),
                            timed_out: false,
                            duration_ms: 0,
                            error: None,
                        }
                    } else if let Some((ref sb_bin, sb_kind)) = sandbox_cfg {
                        run_shell_command_confined(
                            &spec.command,
                            &spec.cwd,
                            eff_to,
                            sb_bin,
                            sb_kind,
                        )
                    } else if output_mode == "compact" && !no_squeeze {
                        if let Some(sq) =
                            try_run_with_wm_squeeze(&spec.command, &spec.cwd, eff_to, max_chars.min(4000))
                        {
                            squeezed = true;
                            sq
                        } else {
                            run_shell_command(&spec.command, &spec.cwd, eff_to)
                        }
                    } else {
                        run_shell_command(&spec.command, &spec.cwd, eff_to)
                    };
                    let passed = res.error.is_none() && !res.timed_out && res.exit_code == Some(0);
                    CheckOutcome {
                        spec: NormalizedCmd {
                            name: spec.name.clone(),
                            command: spec.command.clone(),
                            cwd: spec.cwd.clone(),
                            timeout_ms: spec.timeout_ms,
                        },
                        result: Some(res),
                        passed,
                        squeezed,
                    }
                };
                if let Ok(mut guard) = results_slot.lock() {
                    guard[idx] = Some(outcome);
                }
            });
        }
    });

    let wall_ms = wall_start.elapsed().as_millis() as u64;
    let outcomes: Vec<CheckOutcome> = results_slot
        .into_inner()
        .unwrap_or_default()
        .into_iter()
        .flatten()
        .collect();

    let passed_cnt = outcomes.iter().filter(|o| o.passed).count();
    let not_run_cnt = outcomes.iter().filter(|o| o.result.is_none()).count();
    let failed_cnt = outcomes.len() - passed_cnt - not_run_cnt;

    let mut counts = vec![format!("{passed_cnt}/{} passed", outcomes.len())];
    if failed_cnt > 0 {
        counts.push(format!("{failed_cnt} failed"));
    }
    if not_run_cnt > 0 {
        counts.push(format!(
            "{not_run_cnt} not run (call time budget of {}s used up; run them in another call)",
            safe_budget_ms / 1000
        ));
    }
    let summary_header = format!("Checks: {} (wall: {wall_ms}ms)", counts.join(", "));

    let usable_chars = max_chars.saturating_sub(summary_header.len() + 4).max(200);
    let failed_budget = if failed_cnt > 0 {
        usable_chars
            .saturating_sub(passed_cnt * 120 + not_run_cnt * 100)
            .checked_div(failed_cnt)
            .unwrap_or(160)
            .max(160)
    } else {
        320
    };
    let full_per_cmd_budget = (usable_chars / outcomes.len().max(1)).max(160);

    let blocks: Vec<String> = outcomes
        .iter()
        .map(|o| {
            let Some(ref result) = o.result else {
                return format!("## [NOT RUN] {}\n$ {}", o.spec.name, o.spec.command);
            };
            let badge = if result.error.is_some() {
                "ERROR".to_string()
            } else if result.timed_out {
                "TIMEOUT".to_string()
            } else if o.passed {
                "PASS".to_string()
            } else {
                format!(
                    "FAIL (exit {})",
                    result
                        .exit_code
                        .map(|c| c.to_string())
                        .unwrap_or_else(|| "err".into())
                )
            };

            if output_mode == "full" {
                let out_n = normalize_terminal_output(&result.stdout);
                let err_n = normalize_terminal_output(&result.stderr);
                let combined = match (out_n.is_empty(), err_n.is_empty()) {
                    (true, true) => String::new(),
                    (false, true) => out_n,
                    (true, false) => err_n,
                    (false, false) => format!("{out_n}\n{err_n}"),
                };
                let body = if let Some(ref e) = result.error {
                    format!("spawn error: {e}")
                } else {
                    truncate_with_notice(
                        if combined.is_empty() { "(no output)" } else { &combined },
                        full_per_cmd_budget,
                    )
                };
                return format!(
                    "## [{badge}] {} ({}ms)\n$ {}\n{body}",
                    o.spec.name, result.duration_ms, o.spec.command
                );
            }

            if o.squeezed {
                let st = result.stdout.trim();
                let se = result.stderr.trim();
                let raw_comb = match (st.is_empty(), se.is_empty()) {
                    (true, true) => String::new(),
                    (false, true) => st.to_string(),
                    (true, false) => se.to_string(),
                    (false, false) => format!("{st}\n{se}"),
                };
                let sq_tag = if raw_comb.contains("cache-hit") {
                    "squeezed+cached"
                } else {
                    "squeezed"
                };
                if o.passed {
                    let one_line = if raw_comb.is_empty() {
                        "ok".to_string()
                    } else {
                        let collapsed: Vec<&str> = raw_comb.lines().map(|l| l.trim()).collect();
                        truncate_with_notice(&collapsed.join(" | "), 280)
                    };
                    return format!(
                        "- [PASS {}ms, {sq_tag}] {} (`{}`): {one_line}",
                        result.duration_ms, o.spec.name, o.spec.command
                    );
                }
                let fail_body = truncate_with_notice(
                    if raw_comb.is_empty() { "(no output)" } else { &raw_comb },
                    failed_budget,
                );
                return format!(
                    "## [{badge} {}ms, {sq_tag}] {}\n$ {}\n{fail_body}",
                    result.duration_ms, o.spec.name, o.spec.command
                );
            }

            let body = format_compact_command_output(
                &result.stdout,
                &result.stderr,
                result.exit_code,
                result.timed_out,
                result.error.as_deref(),
                if o.passed { 300 } else { failed_budget },
            );
            if o.passed {
                format!(
                    "- [PASS {}ms] {} (`{}`): {body}",
                    result.duration_ms, o.spec.name, o.spec.command
                )
            } else {
                format!(
                    "## [{badge} {}ms] {}\n$ {}\n{body}",
                    result.duration_ms, o.spec.name, o.spec.command
                )
            }
        })
        .collect();

    let body_budget = max_chars.saturating_sub(summary_header.len() + 2);
    let body_byte_budget = max_bytes.saturating_sub(summary_header.len() + 2);
    let fitted = fit_sections_to_byte_budget(&blocks, body_budget, body_byte_budget, "\n\n");
    let joined = format!("{summary_header}\n\n{fitted}");
    let text = truncate_with_notice(&joined, max_chars);
    let text = truncate_with_byte_notice(&text, max_bytes);
    let text = append_lakshmi_trailer(text, max_bytes);
    (text, false)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn test_run_checks_detached_stdout_and_unredirected_setsid() {
        let mut args = Map::new();
        args.insert("outputMode".into(), json!("full"));
        args.insert("timeoutSec".into(), json!(5));
        args.insert(
            "commands".into(),
            json!([
                {"name": "bg-stdout", "command": "sh -c '(sleep 5) & echo done'"},
                {"name": "setsid-block", "command": "setsid sleep 5"}
            ]),
        );
        let t0 = Instant::now();
        let (text, is_err) = run_checks(&args);
        let elapsed = t0.elapsed();
        assert!(!is_err);
        assert!(
            elapsed < Duration::from_secs(2),
            "expected <2s completion, got {elapsed:?}"
        );
        assert!(text.contains("1/2 passed, 1 failed"), "text={text}");
        assert!(text.contains("done"), "text={text}");
        assert!(text.contains("unredirected `setsid`"), "text={text}");
    }

    static SANDBOX_ENV_LOCK: Mutex<()> = Mutex::new(());

    #[test]
    fn test_run_checks_confined_invalid_type_and_fail_closed_missing_binary() {
        let _guard = SANDBOX_ENV_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        let mut bad_type = Map::new();
        bad_type.insert("confined".into(), json!("yes"));
        bad_type.insert("commands".into(), json!(["echo ok"]));
        let (msg, is_err) = run_checks(&bad_type);
        assert!(is_err, "msg={msg}");
        assert!(msg.contains("boolean"), "msg={msg}");

        // Fail closed when WM_SANDBOX_BIN points to a missing binary.
        let prev = env::var_os("WM_SANDBOX_BIN");
        unsafe {
            env::set_var("WM_SANDBOX_BIN", "/nonexistent/wm-sandbox-missing-bin");
        }
        let mut args = Map::new();
        args.insert("confined".into(), json!(true));
        args.insert("commands".into(), json!(["echo should_not_run"]));
        let (err_text, is_err2) = run_checks(&args);
        unsafe {
            match prev {
                Some(v) => env::set_var("WM_SANDBOX_BIN", v),
                None => env::remove_var("WM_SANDBOX_BIN"),
            }
        }
        assert!(is_err2, "err_text={err_text}");
        assert!(err_text.contains("fail-closed"), "err_text={err_text}");
    }

    #[test]
    fn test_run_checks_confined_abi_less_than_8_fails_closed() {
        use std::os::unix::fs::PermissionsExt;
        let _guard = SANDBOX_ENV_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        let mock_path = env::temp_dir().join(format!("wm_sandbox_abi5_{}.sh", std::process::id()));
        fs::write(
            &mock_path,
            "#!/bin/sh\necho '{\"kernel_landlock_abi\":5,\"landlock_supported\":true}'\n",
        )
        .unwrap();
        let mut perms = fs::metadata(&mock_path).unwrap().permissions();
        perms.set_mode(0o755);
        fs::set_permissions(&mock_path, perms).unwrap();

        let prev = env::var_os("WM_SANDBOX_BIN");
        unsafe {
            env::set_var("WM_SANDBOX_BIN", &mock_path);
        }
        let mut args = Map::new();
        args.insert("confined".into(), json!(true));
        args.insert("commands".into(), json!(["echo should_not_run"]));
        let (err_text, is_err) = run_checks(&args);
        unsafe {
            match prev {
                Some(v) => env::set_var("WM_SANDBOX_BIN", v),
                None => env::remove_var("WM_SANDBOX_BIN"),
            }
        }
        let _ = fs::remove_file(&mock_path);
        assert!(is_err, "err_text={err_text}");
        assert!(err_text.contains("ABI >= 8"), "err_text={err_text}");
        assert!(err_text.contains("fail-closed"), "err_text={err_text}");
    }

    #[test]
    fn test_run_checks_confined_wm_sandbox_exec_v1_blocks_escape_and_egress() {
        let _guard = SANDBOX_ENV_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        if find_sandbox_runner().is_err() {
            return;
        }
        let ws = env::temp_dir().join(format!("wm_turbo_confined_ws_{}", std::process::id()));
        fs::create_dir_all(&ws).unwrap();
        let outside = crate::util::home_dir().join(format!(
            ".cache/wm_turbo_confined_escape_{}",
            std::process::id()
        ));
        let _ = fs::remove_file(&outside);

        let mut args = Map::new();
        args.insert("confined".into(), json!(true));
        args.insert("cwd".into(), json!(ws.to_string_lossy()));
        args.insert("outputMode".into(), json!("full"));
        args.insert("timeoutSec".into(), json!(5));
        args.insert(
            "commands".into(),
            json!([
                {"name": "in-ws", "command": "echo confined_ok"},
                {"name": "out-of-tree-write", "command": format!("touch '{}'", outside.display())},
                {"name": "net-egress", "command": "python3 -c 'import socket; s=socket.socket(); s.settimeout(2); s.connect((\"1.1.1.1\", 80))'"}
            ]),
        );
        let (text, is_err) = run_checks(&args);
        let outside_exists = outside.exists();
        let _ = fs::remove_file(&outside);
        let _ = fs::remove_dir_all(&ws);

        assert!(!is_err, "text={text}");
        assert!(!outside_exists, "out-of-tree write must fail closed");
        assert!(text.contains("1/3 passed, 2 failed"), "text={text}");
        assert!(text.contains("confined_ok"), "text={text}");
    }

    #[test]
    fn test_confined_schema_exposed() {
        let defs = crate::protocol::tool_definitions("array");
        let rc = defs
            .into_iter()
            .find(|t| t.get("name").and_then(|v| v.as_str()) == Some("run_checks"))
            .expect("run_checks tool def");
        let confined_prop = rc["inputSchema"]["properties"]["confined"].clone();
        assert_eq!(confined_prop["type"], json!("boolean"));
    }

    #[test]
    fn test_run_checks_budget_ceiling_and_pgid_timeout_kill() {
        assert!(
            RUN_CHECKS_MAX_BUDGET_SEC <= 145,
            "RUN_CHECKS_MAX_BUDGET_SEC must stay <= 145s to avoid 180s MCP cliff, got {}",
            RUN_CHECKS_MAX_BUDGET_SEC
        );
        let mut args = Map::new();
        args.insert("outputMode".into(), json!("full"));
        args.insert("timeoutSec".into(), json!(1));
        args.insert(
            "commands".into(),
            json!([
                {"name": "grandchild-hang", "command": "sh -c 'sleep 10 & wait'"}
            ]),
        );
        let t0 = Instant::now();
        let (text, is_err) = run_checks(&args);
        let elapsed = t0.elapsed();
        assert!(!is_err, "text={text}");
        assert!(text.contains("TIMEOUT"), "expected TIMEOUT badge, got: {text}");
        assert!(
            elapsed < Duration::from_secs(3),
            "expected pgid kill to return promptly (<3s), got {elapsed:?}"
        );
    }
}
