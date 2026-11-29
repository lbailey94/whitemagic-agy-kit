use crate::util::{
    DEFAULT_INLINE_MAX_BYTES, clamp_int, exec_binary, find_executable, resolve_path,
    truncate_with_byte_notice,
};
use serde_json::{Map, Value};
use std::env;
use std::fs;
use std::path::PathBuf;

const VALID_MODES: &[&str] = &["overview", "defs", "callers", "callees", "impact", "skeleton"];

pub fn run_code_graph(args: &Map<String, Value>) -> (String, bool) {
    let mode = args
        .get("mode")
        .and_then(|v| v.as_str())
        .map(|s| s.trim())
        .unwrap_or("");
    if !VALID_MODES.contains(&mode) {
        let got = args
            .get("mode")
            .map(|v| v.to_string())
            .unwrap_or_else(|| "undefined".into());
        return (
            format!(
                "Error: 'mode' must be one of overview, defs, callers, callees, impact, skeleton (got {got})."
            ),
            true,
        );
    }

    let Some(bin) = find_executable("wm-codegraph", Some("WM_CODEGRAPH_BIN")) else {
        return (
            "Error: 'wm-codegraph' binary not found in ~/.local/bin or PATH. Run whitemagic-agy-kit install.sh to build it.".into(),
            true,
        );
    };

    let cwd_raw = args.get("cwd").and_then(|v| v.as_str());
    let base_dir: PathBuf = match cwd_raw {
        Some(c) if !c.trim().is_empty() => resolve_path(c, None),
        _ => env::current_dir().unwrap_or_else(|_| PathBuf::from(".")),
    };
    let root_raw = args
        .get("root")
        .and_then(|v| v.as_str())
        .map(|s| s.trim())
        .filter(|s| !s.is_empty());
    let resolved_root = match root_raw {
        Some(r) => resolve_path(r, Some(&base_dir)),
        None => base_dir.clone(),
    };
    match fs::metadata(&resolved_root) {
        Ok(m) if m.is_dir() => {}
        Ok(_) => {
            return (
                format!("Error: root is not a directory: {}", resolved_root.display()),
                true,
            );
        }
        Err(_) => {
            return (
                format!("Error: root directory does not exist: {}", resolved_root.display()),
                true,
            );
        }
    }

    let target = args
        .get("target")
        .and_then(|v| v.as_str())
        .map(|s| s.trim())
        .unwrap_or("");
    let depth = clamp_int(args.get("depth"), 1, 3, 2);
    let max_bytes = clamp_int(
        args.get("maxChars"),
        500,
        DEFAULT_INLINE_MAX_BYTES as i64,
        8500,
    ) as usize;

    let mut cli_args = vec![mode.to_string()];
    if !target.is_empty() {
        cli_args.push(target.to_string());
    }
    cli_args.push("--root".to_string());
    cli_args.push(resolved_root.to_string_lossy().into_owned());
    cli_args.push("--depth".to_string());
    cli_args.push(depth.to_string());

    let res = exec_binary(
        &bin.to_string_lossy(),
        &cli_args,
        &resolved_root,
        15_000,
        512 * 1024,
        None,
    );
    if let Some(e) = res.error {
        return (format!("Error running wm-codegraph: {e}"), true);
    }
    if res.timed_out {
        return (
            format!("Error: wm-codegraph timed out after 15s on {}", resolved_root.display()),
            true,
        );
    }
    if res.exit_code != Some(0) {
        let msg = if !res.stderr.trim().is_empty() {
            res.stderr.trim()
        } else {
            res.stdout.trim()
        };
        return (
            format!(
                "Error: wm-codegraph exited with code {}: {msg}",
                res.exit_code.map(|c| c.to_string()).unwrap_or_else(|| "null".into())
            ),
            true,
        );
    }

    let trimmed = res.stdout.trim_end();
    let out = if trimmed.is_empty() { "(no output)" } else { trimmed };
    (truncate_with_byte_notice(out, max_bytes), false)
}
