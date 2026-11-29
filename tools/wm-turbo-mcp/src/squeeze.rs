use crate::util::{ExecResult, exec_binary, find_executable, resolve_path};
use std::env;
use std::path::{Path, PathBuf};

const SAFE_ENV_KEYS: &[&str] = &[
    "PYTHONPATH",
    "RUST_BACKTRACE",
    "RUST_LOG",
    "NO_COLOR",
    "CARGO_TERM_COLOR",
];

fn has_shell_meta(s: &str) -> bool {
    let bytes = s.as_bytes();
    for (i, &b) in bytes.iter().enumerate() {
        if matches!(
            b,
            b'|' | b'>' | b'<' | b';' | b'`' | b'\n' | b'$' | b'*' | b'?' | b'[' | b']' | b'{' | b'}'
        ) {
            return true;
        }
        if b == b'&' {
            let prev_amp = i > 0 && bytes[i - 1] == b'&';
            let next_amp = i + 1 < bytes.len() && bytes[i + 1] == b'&';
            if !prev_amp && !next_amp {
                return true;
            }
        }
        if b == b'~' && (i == 0 || bytes[i - 1].is_ascii_whitespace()) {
            return true;
        }
    }
    false
}

fn split_simple_args(raw: &str) -> Option<Vec<String>> {
    let mut tokens = Vec::new();
    let mut cur = String::new();
    let mut quote: Option<char> = None;
    let mut has_token = false;
    let chars: Vec<char> = raw.chars().collect();
    let mut i = 0;
    while i < chars.len() {
        let ch = chars[i];
        if quote == Some('\'') {
            if ch == '\'' {
                quote = None;
            } else {
                cur.push(ch);
            }
            i += 1;
            continue;
        }
        if quote == Some('"') {
            if ch == '\\' && i + 1 < chars.len() {
                let nxt = chars[i + 1];
                if matches!(nxt, '"' | '\\' | '$' | '`') {
                    cur.push(nxt);
                    i += 2;
                    continue;
                }
            }
            if ch == '"' {
                quote = None;
            } else {
                cur.push(ch);
            }
            i += 1;
            continue;
        }
        if ch == '\'' || ch == '"' {
            quote = Some(ch);
            has_token = true;
            i += 1;
            continue;
        }
        if ch == '\\' && i + 1 < chars.len() {
            cur.push(chars[i + 1]);
            has_token = true;
            i += 2;
            continue;
        }
        if ch.is_whitespace() {
            if has_token {
                tokens.push(std::mem::take(&mut cur));
                has_token = false;
            }
            i += 1;
            continue;
        }
        cur.push(ch);
        has_token = true;
        i += 1;
    }
    if quote.is_some() {
        return None;
    }
    if has_token {
        tokens.push(cur);
    }
    Some(tokens)
}

pub fn is_safe_squeezable_args(cmd_base: &str, cmd_args: &[String]) -> bool {
    match cmd_base {
        "git" => {
            let mut i = 0;
            while i < cmd_args.len() {
                let a = &cmd_args[i];
                if a == "-c"
                    || a == "--paginate"
                    || a.starts_with("-c")
                    || a.starts_with("--exec-path")
                    || a.starts_with("--config-env")
                    || a.starts_with("--upload-pack")
                {
                    return false;
                }
                if a == "-C" {
                    i += 2;
                    continue;
                }
                if a.starts_with('-') {
                    i += 1;
                    continue;
                }
                let sub = a.as_str();
                let nxt = cmd_args.get(i + 1).map(|s| s.as_str()).unwrap_or("");
                if matches!(
                    sub,
                    "status"
                        | "diff"
                        | "log"
                        | "show"
                        | "ls-files"
                        | "rev-parse"
                        | "blame"
                        | "shortlog"
                        | "describe"
                ) {
                    return true;
                }
                if sub == "branch"
                    && !cmd_args[i + 1..]
                        .iter()
                        .any(|x| matches!(x.as_str(), "-d" | "-D" | "-m" | "-M" | "--delete"))
                {
                    return true;
                }
                if sub == "tag"
                    && !cmd_args[i + 1..]
                        .iter()
                        .any(|x| x == "-d" || x == "--delete")
                {
                    return true;
                }
                if sub == "stash" && nxt == "list" {
                    return true;
                }
                if sub == "worktree" && nxt == "list" {
                    return true;
                }
                if sub == "remote" && (nxt == "-v" || nxt.is_empty()) {
                    return true;
                }
                return false;
            }
            false
        }
        "cargo" => {
            if cmd_args.iter().any(|a| a == "--config" || a.starts_with("--config=")) {
                return false;
            }
            let sub = cmd_args
                .iter()
                .find(|a| !a.starts_with('-') && !a.starts_with('+'))
                .map(|s| s.as_str())
                .unwrap_or("");
            matches!(sub, "check" | "test" | "clippy" | "build" | "tree" | "metadata")
        }
        "go" => {
            let sub = cmd_args.first().map(|s| s.as_str()).unwrap_or("");
            matches!(sub, "test" | "vet" | "list" | "build")
        }
        "pytest" | "grep" => true,
        "python3" | "python" => {
            cmd_args.first().map(|s| s.as_str()) == Some("-m")
                && matches!(
                    cmd_args.get(1).map(|s| s.as_str()),
                    Some("pytest" | "unittest" | "mypy" | "ruff")
                )
        }
        "npm" | "pnpm" | "yarn" => {
            let s0 = cmd_args.first().map(|s| s.as_str()).unwrap_or("");
            let s1 = cmd_args.get(1).map(|s| s.as_str()).unwrap_or("");
            matches!(s0, "test" | "ls" | "outdated")
                || (s0 == "run" && matches!(s1, "typecheck" | "lint" | "build" | "test" | "check"))
        }
        "rg" => !cmd_args.iter().any(|a| a == "--pre" || a.starts_with("--pre=")),
        "find" => !cmd_args.iter().any(|a| {
            matches!(
                a.as_str(),
                "-exec"
                    | "-execdir"
                    | "-ok"
                    | "-okdir"
                    | "-delete"
                    | "-fls"
                    | "-fprint"
                    | "-fprint0"
                    | "-fprintf"
            )
        }),
        "ls" | "tree" | "wc" | "du" | "df" | "stat" | "file" | "cat" | "head" | "tail" | "nl"
        | "ruff" | "mypy" | "eslint" | "tsc" => true,
        "wm3" | "wm-gen3" => {
            let mut sub = "";
            let mut i = 0;
            while i < cmd_args.len() {
                let a = cmd_args[i].as_str();
                if a == "--store" || a == "--galaxy" {
                    i += 2;
                    continue;
                }
                if a.starts_with('-') {
                    i += 1;
                    continue;
                }
                sub = a;
                break;
            }
            matches!(
                sub,
                "recall"
                    | "evidence-recall"
                    | "stats"
                    | "status"
                    | "session"
                    | "list"
                    | "build-info"
                    | "inspect"
            ) || cmd_args.iter().any(|a| a == "--version")
        }
        "gh" => {
            let s0 = cmd_args.first().map(|s| s.as_str()).unwrap_or("");
            let s1 = cmd_args.get(1).map(|s| s.as_str()).unwrap_or("");
            matches!(s0, "pr" | "issue" | "repo" | "run" | "workflow" | "release")
                && matches!(s1, "list" | "view" | "status" | "diff" | "checks")
        }
        _ => false,
    }
}

pub struct SqueezePlan {
    pub cwd: Option<PathBuf>,
    pub env_vars: Vec<String>,
    pub cmd_args: Vec<String>,
}

pub fn parse_safe_squeeze_command(raw_cmd: &str, base_cwd: &Path) -> Option<SqueezePlan> {
    let mut s = raw_cmd.trim().to_string();
    if s.is_empty() || s.contains("wm-squeeze") {
        return None;
    }
    // Strip harmless trailing 2>&1
    if let Some(stripped) = s.strip_suffix("2>&1") {
        if stripped.ends_with(char::is_whitespace) {
            s = stripped.trim_end().to_string();
        }
    }
    if s.is_empty() {
        return None;
    }

    let mut cwd_override = None;
    let mut toks: Vec<String>;
    if s.contains("&&") {
        let parts: Vec<&str> = s.split("&&").collect();
        if parts.len() != 2 {
            return None;
        }
        let left = parts[0].trim();
        let right = parts[1].trim();
        if has_shell_meta(left) || has_shell_meta(right) {
            return None;
        }
        let ltoks = split_simple_args(left)?;
        let rtoks = split_simple_args(right)?;
        if ltoks.len() != 2 || ltoks[0] != "cd" || rtoks.is_empty() {
            return None;
        }
        cwd_override = Some(resolve_path(&ltoks[1], Some(base_cwd)));
        toks = rtoks;
    } else {
        if has_shell_meta(&s) {
            return None;
        }
        toks = split_simple_args(&s)?;
        if toks.is_empty() {
            return None;
        }
    }

    let mut env_vars = Vec::new();
    while !toks.is_empty() && toks[0].contains('=') {
        let eq = toks[0].find('=')?;
        let key = &toks[0][..eq];
        if !SAFE_ENV_KEYS.contains(&key) {
            return None;
        }
        env_vars.push(toks.remove(0));
    }
    if toks.is_empty() {
        return None;
    }

    let cmd_base = Path::new(&toks[0])
        .file_name()
        .map(|n| n.to_string_lossy().into_owned())
        .unwrap_or_else(|| toks[0].clone());
    if !is_safe_squeezable_args(&cmd_base, &toks[1..]) {
        return None;
    }

    Some(SqueezePlan {
        cwd: cwd_override,
        env_vars,
        cmd_args: toks,
    })
}

pub fn try_run_with_wm_squeeze(
    raw_cmd: &str,
    cwd: &Path,
    timeout_ms: u64,
    max_bytes: usize,
) -> Option<ExecResult> {
    if env::var("WM_SQUEEZE_OFF").ok().as_deref() == Some("1") {
        return None;
    }
    let sq_bin = find_executable("wm-squeeze", Some("WM_SQUEEZE_BIN"))?;
    let plan = parse_safe_squeeze_command(raw_cmd, cwd)?;
    let clamped = max_bytes.clamp(512, 8200);
    let eff_cwd = plan.cwd.as_deref().unwrap_or(cwd);

    let mut args = vec![
        "--safe".to_string(),
        "--cwd".to_string(),
        eff_cwd.to_string_lossy().into_owned(),
        "--max-bytes".to_string(),
        clamped.to_string(),
    ];
    for ev in &plan.env_vars {
        args.push("--env".to_string());
        args.push(ev.clone());
    }
    args.push("--".to_string());
    args.extend(plan.cmd_args);

    let res = exec_binary(
        &sq_bin.to_string_lossy(),
        &args,
        eff_cwd,
        timeout_ms,
        256 * 1024,
        None,
    );
    if res.error.is_some() {
        return None;
    }
    if res.exit_code == Some(2) && res.stderr.contains("wm-squeeze --safe refused:") {
        return None;
    }
    Some(res)
}
