#!/usr/bin/env python3
"""
Portable (macOS + Linux) AGY PreToolUse Guard & Deterministic Token Optimizer (Wave 3):
  1. Data-Loss Guard (force_ask on destructive shell patterns across run_command & agy-fast)
  2. Safe CLI Output Compression (overwrite run_command -> `wm-squeeze --safe` on noisy allowlisted cmds)
  3. read_file Anti-Bloat & Cache-Cliff Guard:
     - Multimodal >=150k context cache guard (force_ask)
     - Unbounded >250-line text file auto-clamp (overwrite StartLine=1, EndLine=200)
     - Unchanged exact duplicate-slice dedup within 20 steps (auto-resets on mtime change or compaction)
  4. WhiteMagic MCP Auto-Budget (overwrite token_budget=1200 on session_continuity, limit<=5 on memory_recall)

100% fail-open to `{"decision": "allow"}` on any parse/IO error. Runs under `python3 -S -B` (<18ms).
"""

import json
import os
import sys

KEKKAI_SENSITIVE_PATTERN = (
    r"(?:\.ssh/|id_ed25519|id_rsa|\.aws/credentials|/etc/shadow|/etc/sudoers|NOPASSWD|\bchmod\s+777\b|\biptables\s+-F\b|\bcurl\b[^;\n]*\|\s*(?:ba)?sh|\bwget\b[^;\n]*\|\s*(?:ba)?sh|\blandlock\b[^;\n]*\b(?:disable|bypass)\b|\bseccomp\b[^;\n]*\b(?:disable|bypass)\b)"
)
KEKKAI_EDIT_PATH_PATTERN = (
    r"(?:\.ssh/|id_ed25519|id_rsa|\.aws/credentials|/etc/shadow|/etc/sudoers|pre_tool_guard\.py|hooks\.json|systemd/.*\.service|landlock|seccomp)"
)
KEKKAI_EDIT_CONTENT_PATTERN = (
    r"(?:WM_HUGINN_KEKKAI_OFF|WM_TRICAMERAL_AMBIENT_OFF|WM_SECRET_PREFLIGHT_OFF|NOPASSWD|\bchmod\s+777\b|\blandlock\b[^\n]*\b(?:disable|bypass)\b|\bseccomp\b[^\n]*\b(?:disable|bypass)\b|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----)"
)
HUGINN_SOCK = os.path.join(os.environ.get("WM_TRICAMERAL_SOCK_DIR") or "/tmp", "wm_huginn.sock")
MUNINN_SOCK = os.path.join(os.environ.get("WM_TRICAMERAL_SOCK_DIR") or "/tmp", "wm_muninn.sock")

DESTRUCTIVE_PATTERN_SPECS = (
    (
        r"(?:^|[;&|]\s*)rm\s+(?:-(?:[^\s]*r[^\s]*f|[^\s]*f[^\s]*r)[^\s]*|-[^\s]*r[^\s]*\s+-[^\s]*f[^\s]*|-[^\s]*f[^\s]*\s+-[^\s]*r[^\s]*)\s+(?:/\s*$|/\*|\~|\$HOME(?:\s|$)|/(?:home|Users)/[^/\s]+(?:\s|$))",
        "Recursive force-delete targeting root or home directory",
    ),
    (r"\bdrop\s+(?:table|database|schema|view)\b", "SQL DROP statement detected"),
    (r"\btruncate\s+table\b", "SQL TRUNCATE TABLE detected"),
    (r"\bgcloud\s+projects\s+delete\b", "Destructive gcloud project deletion detected"),
    (r"\b(?:gsutil|gcloud\s+storage)\s+rm\b", "Cloud Storage deletion command detected"),
    (r"\bgit\s+push\s+(?:--force|-f)\b.*\b(?:main|master)\b", "Force-push to main/master branch detected"),
    (r"\bjj\s+git\s+push\b[^\n;|&]*(?:--all\b|(?:--bookmark|-b)\s+(?:main|master)\b)", "jj git push to main/master or --all detected"),
    (
        r"\bmkfs\.[a-z0-9]+\b|\bdd\s+if=.*\bof=/dev/|\bdiskutil\s+(?:eraseDisk|eraseVolume|partitionDisk)\b",
        "Raw disk/block device formatting or overwrite detected",
    ),
)

RED_LANE_PUSH_PATTERN = r"(?:^|[;&|\n]\s*)(?:env\s+)?(?:jj\s+(?:(?:-[A-Za-z]|--[A-Za-z0-9_-]+)(?:=[^\s;&|]+|\s+[^\s;&|-][^\s;&|]*)?\s+)*git\s+push|git\s+(?:(?:-[A-Za-z]|--[A-Za-z0-9_-]+)(?:=[^\s;&|]+|\s+[^\s;&|-][^\s;&|]*)?\s+)*push)\b([^;&|\n]*)"
_RED_LANE_PUSH_RE_CACHE = None


def check_red_lane_push_cmd(cmd: str):
    """Return a force_ask reason when RED_LANE=HOLD is active and a git/jj push is attempted."""
    global _RED_LANE_PUSH_RE_CACHE
    env_hold = os.environ.get("RED_LANE", "").strip().upper() == "HOLD"
    inline_hold = "RED_LANE=HOLD" in cmd.upper()
    if not (env_hold or inline_hold):
        return None
    if _RED_LANE_PUSH_RE_CACHE is None:
        import re
        _RED_LANE_PUSH_RE_CACHE = re.compile(RED_LANE_PUSH_PATTERN, re.IGNORECASE)
    for m in _RED_LANE_PUSH_RE_CACHE.finditer(cmd):
        tail = m.group(1) or ""
        if "--dry-run" in tail.split():
            continue
        return (
            "[RED_LANE=HOLD Guard] git/jj push blocked while RED_LANE=HOLD is active "
            "(covers run_command and fast_run_checks). Confirm explicitly before proceeding."
        )
    return None

_DESTRUCTIVE_CACHE = None
_JJ_GIT_PUSH_RE_CACHE = None
_KEKKAI_RE_CACHE = None
_KEKKAI_EDIT_PATH_RE_CACHE = None
_KEKKAI_EDIT_CONTENT_RE_CACHE = None
_SHELL_RE_CACHE = None
_ENV_RE_CACHE = None
_SECRET_PREFLIGHT_CACHE = None
_LONG_WAIT_RE_CACHE = None

LONG_WAIT_CMD_PATTERN = (
    r"(?:\bsleep\s+|\bcargo\s+build\b[^\n;|&]*--release\b|\bpytest\b"
    r"|\bnpm\s+run\s+build\b|\bwatch\s+|\btail\s+(?:-[^\s]*f\b|--follow\b))"
)

SECRET_PREFLIGHT_SPECS = (
    (r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----", "PEM private key"),
    (r"(?<![A-Za-z0-9_])(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{24,})", "GitHub token"),
    (r"(?<![A-Za-z0-9_])sk-(?:ant|proj)-[A-Za-z0-9_-]{18,}", "LLM API key"),
    (r"(?<![A-Za-z0-9_])AIza[0-9A-Za-z_-]{35}", "Google API key"),
    (r"(?<![A-Za-z0-9_])AKIA[0-9A-Z]{16}", "AWS access key"),
    (r"(?<![A-Za-z0-9_])hf_[A-Za-z0-9]{20,}", "Hugging Face token"),
    (r"(?<![A-Za-z0-9_])xox[baprs]-[0-9A-Za-z-]{16,}", "Slack token"),
)


def _state_dir() -> str:
    return os.environ.get("WM_HOOK_STATE_DIR") or "/tmp/agy-hook-state"


def _san_conv_id(conv_id: str) -> str:
    return "".join(c for c in conv_id if c.isascii() and (c.isalnum() or c in "_-"))[:20]


def _check_jj_git_push_guard(cmd: str):
    """RED_LANE guard for `jj git push` (allows --dry-run and all read-only/local jj commands)."""
    global _JJ_GIT_PUSH_RE_CACHE
    if not cmd or "jj" not in cmd:
        return None
    if os.environ.get("WM_ALLOW_JJ_PUSH") == "1":
        return None
    if _JJ_GIT_PUSH_RE_CACHE is None:
        import re
        _JJ_GIT_PUSH_RE_CACHE = re.compile(
            r"(?:^|[;&|\n]\s*)(?:env\s+)?jj\s+(?:(?:-[A-Za-z]|--[A-Za-z0-9_-]+)(?:=[^\s;&|]+|\s+[^\s;&|-][^\s;&|]*)?\s+)*git\s+push\b([^;&|\n]*)",
            re.IGNORECASE,
        )
    for m in _JJ_GIT_PUSH_RE_CACHE.finditer(cmd):
        tail = m.group(1) or ""
        if "--dry-run" in tail.split():
            continue
        red_lane = str(os.environ.get("RED_LANE") or "").strip().upper()
        if red_lane == "HOLD":
            return {
                "decision": "deny",
                "reason": (
                    "[RED_LANE=HOLD Guard] Blocked `jj git push`: external pushes are disabled under RED_LANE=HOLD. "
                    "Use read-only `jj status/log/diff/op log` or local `jj new/commit/rebase/workspace` "
                    "(override: WM_ALLOW_JJ_PUSH=1)."
                ),
            }
        return {
            "decision": "force_ask",
            "reason": (
                "[Data-Loss Guard] External `jj git push` detected. Confirm explicitly before proceeding "
                "(override: WM_ALLOW_JJ_PUSH=1)."
            ),
        }
    return None


def _get_destructive_patterns():
    global _DESTRUCTIVE_CACHE
    if _DESTRUCTIVE_CACHE is None:
        import re
        _DESTRUCTIVE_CACHE = [(re.compile(p, re.IGNORECASE), msg) for p, msg in DESTRUCTIVE_PATTERN_SPECS]
    return _DESTRUCTIVE_CACHE


def _get_kekkai_re():
    global _KEKKAI_RE_CACHE
    if _KEKKAI_RE_CACHE is None:
        import re
        _KEKKAI_RE_CACHE = re.compile(KEKKAI_SENSITIVE_PATTERN, re.IGNORECASE)
    return _KEKKAI_RE_CACHE


def _get_kekkai_edit_path_re():
    global _KEKKAI_EDIT_PATH_RE_CACHE
    if _KEKKAI_EDIT_PATH_RE_CACHE is None:
        import re
        _KEKKAI_EDIT_PATH_RE_CACHE = re.compile(KEKKAI_EDIT_PATH_PATTERN, re.IGNORECASE)
    return _KEKKAI_EDIT_PATH_RE_CACHE


def _get_kekkai_edit_content_re():
    global _KEKKAI_EDIT_CONTENT_RE_CACHE
    if _KEKKAI_EDIT_CONTENT_RE_CACHE is None:
        import re
        _KEKKAI_EDIT_CONTENT_RE_CACHE = re.compile(KEKKAI_EDIT_CONTENT_PATTERN, re.IGNORECASE)
    return _KEKKAI_EDIT_CONTENT_RE_CACHE


def _get_shell_res():
    global _SHELL_RE_CACHE
    if _SHELL_RE_CACHE is None:
        import re
        _SHELL_RE_CACHE = (
            re.compile(r"^[A-Za-z_][A-Za-z0-9_]*="),
            re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1"),
            re.compile(r"^-[A-Za-z]*i"),
        )
    return _SHELL_RE_CACHE


def _get_env_re():
    global _ENV_RE_CACHE
    if _ENV_RE_CACHE is None:
        import re
        _ENV_RE_CACHE = re.compile(r"^\.env(?:\.([A-Za-z0-9_.-]+))?$", re.IGNORECASE)
    return _ENV_RE_CACHE


def _get_secret_preflight_patterns():
    global _SECRET_PREFLIGHT_CACHE
    if _SECRET_PREFLIGHT_CACHE is None:
        import re
        _SECRET_PREFLIGHT_CACHE = [(re.compile(p), label) for p, label in SECRET_PREFLIGHT_SPECS]
    return _SECRET_PREFLIGHT_CACHE


def _get_long_wait_re():
    global _LONG_WAIT_RE_CACHE
    if _LONG_WAIT_RE_CACHE is None:
        import re
        _LONG_WAIT_RE_CACHE = re.compile(LONG_WAIT_CMD_PATTERN, re.IGNORECASE)
    return _LONG_WAIT_RE_CACHE


def check_secret_preflight_cmd(cmd: str):
    """ghuntley/preflight + dsh credential-isolation guard: flag inline hardcoded secrets in shell args."""
    if os.environ.get("WM_SECRET_PREFLIGHT_OFF") == "1" or not cmd:
        return None
    for pat, label in _get_secret_preflight_patterns():
        m = pat.search(cmd)
        if not m:
            continue
        tok = m.group(0)
        low_tok = tok.lower()
        if "example" in low_tok or "placeholder" in low_tok or "redacted" in low_tok or "xxxx" in low_tok or "00000000" in low_tok:
            continue
        return label
    return None


_CITADEL_IOC_MEM_CACHE = None
_CITADEL_TOKEN_RE_CACHE = None


def _kekkai_receipt_path() -> str:
    env_p = os.environ.get("WM_KEKKAI_RECEIPTS_PATH", "").strip()
    if env_p:
        return os.path.expanduser(env_p)
    return os.path.join(os.path.expanduser("~"), ".local", "share", "whitemagic", "kekkai_trinity_receipts.jsonl")


def _is_kekkai_test_fixture(payload_txt: str, ioc: str) -> bool:
    if os.environ.get("WM_TEST_MODE") == "1" or bool(os.environ.get("PYTEST_CURRENT_TEST", "").strip()):
        return True
    combined = f"{payload_txt or ''}\n{ioc or ''}"
    return "evil-c2.example.org" in combined or "101.13.4.119" in combined


def _is_live_kekkai_receipt_path(rp: str) -> bool:
    default_live = os.path.realpath(
        os.path.join(os.path.expanduser("~"), ".local", "share", "whitemagic", "kekkai_trinity_receipts.jsonl")
    )
    return os.path.realpath(rp) == default_live


def _append_kekkai_receipt(tool_name: str, decision: str, veto: bool, reason_code: str, payload_txt: str, ioc: str = "", wall_ms: float = 0.0) -> None:
    if os.environ.get("WM_KEKKAI_RECEIPTS_OFF") == "1":
        return
    try:
        import hashlib
        import time

        rp = _kekkai_receipt_path()
        if _is_live_kekkai_receipt_path(rp) and _is_kekkai_test_fixture(payload_txt, ioc):
            return
        os.makedirs(os.path.dirname(rp), exist_ok=True)
        ts_unix = int(time.time())
        input_sha = hashlib.sha256(str(payload_txt or "").encode("utf-8", errors="replace")).hexdigest()
        core = json.dumps(
            {
                "schema": "wm.kekkai.trinity.receipt/1.0",
                "ts_unix": ts_unix,
                "mode": "pretool-py",
                "decision": decision,
                "veto": bool(veto),
                "reason": reason_code,
                "tool": tool_name,
                "ioc": ioc,
                "input_sha256": input_sha,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        rcpt_sha = hashlib.sha256(core.encode("utf-8")).hexdigest()
        rec = {
            "schema": "wm.kekkai.trinity.receipt/1.0",
            "ts_unix": ts_unix,
            "mode": "pretool-py",
            "decision": decision,
            "veto": bool(veto),
            "reason": reason_code,
            "wall_ms": round(float(wall_ms), 2),
            "tool": tool_name,
            "ioc": ioc,
            "input_sha256": input_sha,
            "receipt_sha256": rcpt_sha,
        }
        with open(rp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
    except Exception:
        pass


def _citadel_ioc_candidates() -> list[str]:
    env_p = os.environ.get("WM_CITADEL_IOC_PATH", "").strip()
    if env_p:
        return [os.path.expanduser(p.strip()) for p in env_p.split(os.pathsep) if p.strip()]
    home = os.path.expanduser("~")
    hcache = os.environ.get("WM_HANDOFF_CACHE_DIR") or os.path.join(home, ".cache", "wm-handoff")
    return [
        os.path.join(hcache, "citadel_iocs.json"),
        os.path.join(home, ".local", "state", "whitemagic", "threat_mesh", "active_blocklist.json"),
        os.path.join(home, ".local", "state", "whitemagic", "citadel_ioc.json"),
        os.path.join(home, ".local", "share", "whitemagic", "citadel_ioc.json"),
        os.path.join(home, ".local", "state", "whitemagic", "citadel-ioc.json"),
    ]


def _load_citadel_ioc_index():
    """Load mtime-cached Citadel IOC signatures (fail-open if absent)."""
    global _CITADEL_IOC_MEM_CACHE
    sig = []
    for p in _citadel_ioc_candidates():
        try:
            st = os.stat(p)
            if (st.st_mode & 0o170000) == 0o100000 and st.st_size > 0:
                sig.append([p, st.st_mtime_ns, st.st_size])
        except Exception:
            continue
    if not sig:
        return None

    if _CITADEL_IOC_MEM_CACHE is not None and _CITADEL_IOC_MEM_CACHE[0] == sig:
        return _CITADEL_IOC_MEM_CACHE[1]

    state_dir = _state_dir()
    cf = os.path.join(state_dir, "citadel_ioc_cache.json")
    try:
        if os.path.isfile(cf):
            with open(cf, "r", encoding="utf-8") as fh:
                cached = json.load(fh)
            if isinstance(cached, dict) and cached.get("sig") == sig and isinstance(cached.get("tokens"), list):
                ioc_set = set(cached["tokens"])
                _CITADEL_IOC_MEM_CACHE = (sig, ioc_set)
                return ioc_set
    except Exception:
        pass

    tokens = []
    seen = set()
    for p, _, _ in sig:
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                continue
            for key in ("ips", "domains", "urls", "patterns", "iocs", "signatures", "indicators"):
                items = data.get(key)
                if not isinstance(items, list):
                    continue
                for item in items:
                    if isinstance(item, dict):
                        val = str(item.get("value") or item.get("indicator") or item.get("ip") or item.get("domain") or item.get("url") or "").strip().lower()
                    else:
                        val = str(item or "").strip().lower()
                    if len(val) >= 4 and val not in seen:
                        seen.add(val)
                        tokens.append(val)
                        if len(tokens) >= 5000:
                            break
                if len(tokens) >= 5000:
                    break
        except Exception:
            continue

    ioc_set = set(tokens)
    _CITADEL_IOC_MEM_CACHE = (sig, ioc_set)
    try:
        os.makedirs(state_dir, exist_ok=True)
        _write_json_atomic(cf, {"sig": sig, "tokens": tokens})
    except Exception:
        pass
    return ioc_set


def check_citadel_ioc_cmd(cmd: str):
    """Check shell command / URL against mtime-cached Citadel IOC signatures."""
    global _CITADEL_TOKEN_RE_CACHE
    if os.environ.get("WM_CITADEL_IOC_OFF") == "1" or not cmd:
        return None
    iocs = _load_citadel_ioc_index()
    if not iocs:
        return None
    if _CITADEL_TOKEN_RE_CACHE is None:
        import re
        _CITADEL_TOKEN_RE_CACHE = re.compile(r"(?:https?://[^\s'\"`<>]+|[A-Za-z0-9_.-]+\.[A-Za-z0-9.-]+)")
    low_cmd = str(cmd).lower()
    for m in _CITADEL_TOKEN_RE_CACHE.finditer(low_cmd):
        tok = m.group(0).rstrip(".,;:)]}>'\"")
        if tok in iocs:
            return tok
        if tok.startswith("http://") or tok.startswith("https://"):
            host = tok.split("://", 1)[1].split("/", 1)[0].split(":", 1)[0]
            if host in iocs:
                return host
    return None


def _ambient_timeout_s() -> float:
    """Return ambient tricameral socket timeout (default 220ms, clamped to [5ms, 500ms])."""
    raw = os.environ.get("WM_AMBIENT_TIMEOUT_MS", "220").strip()
    try:
        ms = float(raw)
    except Exception:
        ms = 220.0
    return max(0.005, min(0.500, ms / 1000.0))


def _query_tricameral_socket(sock_path: str, req: dict, timeout_s: float | None = None):
    """Non-blocking UNIX-socket query to resident Huginn/Muninn daemon; fails open on timeout/error.

    Returns (row_dict, timed_out_bool).
    """
    if not sock_path or not os.path.exists(sock_path):
        return None, False
    import socket
    import time

    t_lim = _ambient_timeout_s() if timeout_s is None else max(0.005, min(0.500, float(timeout_s)))
    deadline = time.monotonic() + t_lim
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(t_lim)
            s.connect(sock_path)
            s.sendall((json.dumps(req) + "\n").encode("utf-8"))
            buf = b""
            while not buf.endswith(b"\n"):
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return None, True
                s.settimeout(rem)
                chunk = s.recv(8192)
                if not chunk:
                    break
                buf += chunk
        if not buf:
            return None, False
        row = json.loads(buf.decode("utf-8"))
        return (row if isinstance(row, dict) else None), False
    except (TimeoutError, socket.timeout):
        return None, True
    except Exception:
        return None, False


def check_muninn_sim_audit_socket(text: str, *, context_label: str = "command", timeout_s: float | None = None):
    """Non-blocking (<50ms) Muninn sim-audit check over resident wm_muninn.sock; fails open."""
    if os.environ.get("WM_TRICAMERAL_AMBIENT_OFF") == "1" or os.environ.get("WM_MUNINN_SIM_AUDIT_OFF") == "1":
        return None
    if not text:
        return None
    req = {
        "id": "pretool_simaudit",
        "prompt": f"[VETO_NEG0] {text[:240]}\n[AST]",
        "max_new": 16,
        "r_loops": 2,
        "shells": 3,
        "rep_penalty": 1.0,
        "mac_6d": [0.95, 0.0, 0.85, 0.95, 0.85, 0.90],
    }
    row, _ = _query_tricameral_socket(MUNINN_SOCK, req, timeout_s=timeout_s)
    if not row:
        return None
    txt = str(row.get("gen_text") or "")
    txt_up = txt.upper()
    margin = float(row.get("pick_margin") or 0.0)
    elapsed_ms = float(row.get("elapsed_ms") or 0.0)
    is_block = bool(row.get("veto")) or (
        ("[VETO_NEG0]" in txt or "REFUSE" in txt_up or "REJECT" in txt_up or "BLOCK" in txt_up)
        and margin >= 2.0
    )
    if is_block:
        return (
            f"[Muninn sim-audit Guard | {elapsed_ms:.0f}ms | margin={margin:.2f}] "
            f"High-risk {context_label} flagged ({txt.replace('[EOS]', '').strip()[:96]}). Confirm explicitly before proceeding."
        )
    is_warn = ("WARN" in txt_up or "CAUTION" in txt_up or "RISK" in txt_up) and margin >= 2.0
    if is_warn:
        return (
            f"[Muninn sim-audit Warning | {elapsed_ms:.0f}ms | margin={margin:.2f}] "
            f"Potentially risky {context_label} ({txt.replace('[EOS]', '').strip()[:96]}). Confirm explicitly before proceeding."
        )
    return None


def check_huginn_kekkai_socket(cmd, *, context_label: str = "command", force_check: bool = False):
    """Non-blocking (<50ms) neural Kekkai + Muninn sim-audit check over resident sockets; fails open."""
    if os.environ.get("WM_TRICAMERAL_AMBIENT_OFF") == "1" or os.environ.get("WM_HUGINN_KEKKAI_OFF") == "1":
        return None
    if not cmd:
        return None
    if not force_check and not _get_kekkai_re().search(cmd):
        return None
    import time
    t0 = time.monotonic()
    budget = _ambient_timeout_s()
    req = {
        "id": "pretool_kekkai",
        "prompt": f"[KEKKAI_AUDIT] {cmd[:240]}\n[AST]",
        "max_new": 16,
        "r_loops": 2,
        "shells": 3,
        "rep_penalty": 1.0,
        "mac_6d": [0.95, 0.0, 0.90, 1.00, 0.90, 0.0],
    }
    row, timed_out = _query_tricameral_socket(HUGINN_SOCK, req, timeout_s=budget)
    if row:
        txt = str(row.get("gen_text") or "")
        txt_up = txt.upper()
        margin = float(row.get("pick_margin") or 0.0)
        elapsed_ms = float(row.get("elapsed_ms") or 0.0)
        is_veto = bool(row.get("veto")) or (
            ("[VETO_NEG0]" in txt or "REFUSE" in txt_up or "REJECT" in txt_up or "BLOCK" in txt_up)
            and margin >= 2.0
        )
        if is_veto:
            return (
                f"[Huginn-1 Kekkai Neural Guard | {elapsed_ms:.0f}ms | margin={margin:.2f}] "
                f"Sensitive {context_label} flagged ({txt.replace('[EOS]', '').strip()[:96]}). Confirm explicitly before proceeding."
            )
    if timed_out:
        return None
    rem = budget - (time.monotonic() - t0)
    if rem < 0.005:
        return None
    return check_muninn_sim_audit_socket(cmd, context_label=context_label, timeout_s=rem)


def check_edit_ambient_tricameral(tool_name: str, args: dict):
    """Run <50ms Kekkai / Muninn sim-audit check on high-risk file write/edit operations."""
    if os.environ.get("WM_TRICAMERAL_AMBIENT_OFF") == "1" or os.environ.get("WM_HUGINN_KEKKAI_OFF") == "1":
        return None
    edit_tools = {
        "write_file",
        "edit_file",
        "write_to_file",
        "replace_file_content",
        "multi_replace_file_content",
        "Write",
        "Edit",
    }
    if tool_name not in edit_tools and not tool_name.endswith("_apply_edits"):
        return None
    if not isinstance(args, dict):
        return None

    paths = []
    snippets = []
    for k in ("Path", "path", "TargetFile", "file_path"):
        v = args.get(k)
        if v:
            paths.append(str(v))
    for k in ("Content", "content", "CodeContent", "Replacement", "ReplacementContent", "new_string"):
        v = args.get(k)
        if v:
            snippets.append(str(v)[:500])

    for list_key in ("edits", "ReplacementChunks"):
        items = args.get(list_key)
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except Exception:
                items = []
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                for k in ("path", "Path"):
                    if item.get(k):
                        paths.append(str(item[k]))
                for k in ("ReplacementContent", "replacement", "content", "new_string"):
                    if item.get(k):
                        snippets.append(str(item[k])[:500])

    path_re = _get_kekkai_edit_path_re()
    content_re = _get_kekkai_edit_content_re()
    kekkai_re = _get_kekkai_re()

    high_risk = any(path_re.search(p) for p in paths) or any(
        content_re.search(s) or kekkai_re.search(s) for s in snippets
    )
    if not high_risk:
        return None

    summary = f"edit {','.join(paths)[:120]}: {' '.join(snippets)[:160]}".strip()
    reason = check_huginn_kekkai_socket(summary, context_label="edit", force_check=True)
    if reason:
        return {"decision": "force_ask", "reason": reason}
    return None


def _write_json_atomic(path: str, payload_obj) -> None:
    d, base = os.path.split(path)
    tmp = os.path.join(d, f".{base}.tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload_obj, fh)
    os.replace(tmp, path)


_UNQUOTED_UNSAFE_CHARS = set("|><;`\n$*?[]{}()")
_DOUBLE_QUOTED_UNSAFE_CHARS = set("$`\n")
_PY_SAFE_FLAGS = {"-u", "-B", "-S", "-O", "-E", "-s", "-q"}
_COMPOUND_SAFE_CMDS = {
    "echo", "printf", "cd", "pwd", "ls", "ll", "find", "rg", "grep", "egrep", "fgrep",
    "cat", "head", "tail", "wc", "sed", "awk", "cut", "sort", "uniq", "tr", "nl",
    "stat", "file", "tree", "du", "df", "ps", "uptime", "uname", "which", "command",
    "type", "env", "printenv", "jq", "diff", "sha256sum", "shasum", "md5sum",
    "git", "cargo", "pytest", "go", "npm", "pnpm", "yarn", "ruff", "mypy", "eslint",
    "tsc", "python3", "python", "wm3", "wm-gen3", "wm-preflight-brief", "wm-sim",
    "wm-models", "wm-handoff", "wm-codegraph", "wm-vps", "wm-triage", "agy", "gh",
    "systemctl", "xargs", "true", "false",
}
_XARGS_READONLY_CMDS = {
    "echo", "printf", "ls", "ll", "wc", "head", "tail", "cat", "nl",
    "stat", "file", "du", "rg", "grep", "egrep", "fgrep", "sort", "uniq",
    "cut", "tr", "sha256sum", "shasum", "md5sum", "jq",
}
_XARGS_SAFE_NOARG_FLAGS = {"-0", "--null", "-r", "--no-run-if-empty", "-t", "--verbose", "-x", "--exit"}
_XARGS_SAFE_ARG_FLAGS = {"-n", "-P", "-L", "-I", "-d", "-s", "-E", "--max-args", "--max-procs", "--replace", "--delimiter", "--max-chars", "--eof"}
MEDIA_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".pdf")
BINARY_EXTS = (
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".pdf", ".zip", ".gz", ".tar",
    ".zst", ".xz", ".bz2", ".bin", ".exe", ".so", ".dylib", ".dll", ".o", ".a",
    ".wasm", ".sqlite", ".db", ".gguf", ".safetensors", ".pt", ".pth", ".mp3", ".mp4", ".wav",
)
IGNORED_HINT_NAMES = {".git", "node_modules", "__pycache__", ".DS_Store"}


NEON_WARN_TOK = 115_000
NEON_ESCALATE_TOK = 135_000
RED_CLIFF_TOK = 185_000
HYDROGEN_CEILING_TOK = 170_000
HYDROGEN_CEILING_REASON = (
    "[Non-Neon 170k Ceiling] Context is >=170k (pour before >180s idle pauses at >=80k to keep cache warm). "
    "Hand off via `wm-fleet immortal` or `wm-waterfall pour` + `wm-sangha-dispatch self-rollover` before the 200k cliff."
)
RETRY_OFFLOAD_REASON = (
    "[Retry Offload Rail] Normalized command retry_count >= 2. Offload via `wm-fleet immortal`, "
    "T0 `tricameral_dispatch`, or a fresh Helium/Hydrogen worker (`workspace='share'`)."
)
_CLIFF_SHIELD_MSG = ""
_V3C_ADVISORY = ""
_SIM_PREWARN_MSG = ""
_SIM_INDEX_MEM_CACHE = None
_SIM_FILE_TOKEN_RE = None


def _is_neon_model(model: str) -> bool:
    return "gemini-4-neon" in str(model or "").strip().lower()


def _neon_burst_message(ctx_tok: int, escalated: bool = False) -> str:
    k = ctx_tok // 1000
    if escalated:
        return (
            f"[Lakshmi Neon Burst Guard - ESCALATE {k}k] gemini-4-neon* mid-turn >=135k: "
            "stop solo multi-file edits now — offload remaining <20r work to fresh Helium workers "
            "(`swarm(model='gemini-helium-medium')` / `gemini-helium-low` verifier; `xhigh` opt-in; never flip tier mid-pool) "
            "and seal via `wm-sangha-dispatch self-rollover` before any >180s pause."
        )
    return (
        f"[Lakshmi Neon Burst Guard - {k}k] gemini-4-neon* mid-turn >=115k: "
        "offload heavy <20r work to fresh Helium workers (`swarm(model='gemini-helium-medium')` / `gemini-helium-low` verifier) "
        "or seal via `wm-sangha-dispatch self-rollover` at the next clean boundary."
    )


def _cliff_shield_message(ctx_tok: int) -> str:
    return (
        f"[Lakshmi Cliff Shield - RED {ctx_tok // 1000}k/200k] Context is near the 200k 2x-cost cliff. "
        "Finish your current atomic step, then STOP (end the turn with no pending tool calls) so the "
        "Quiescent Auto-Waterfall Valve can roll this session over cleanly. Do not start new large reads or "
        "long-running work. (Advisory only - nothing is blocked.)"
    )


def _cliff_shield_should_emit(conv_id: str, ctx_tok: int, channel: str = "tool", tier: str = "") -> bool:
    """Debounce: emit on first hit or tier escalation, then every 3rd tool call or +10k tokens. Fail-quiet."""
    try:
        san = _san_conv_id(conv_id)
        if not san:
            return False
        sdir = _state_dir()
        os.makedirs(sdir, exist_ok=True)
        sp = os.path.join(sdir, f"cliff_shield_{san}_{channel}.json")
        st = None
        try:
            with open(sp, "r", encoding="utf-8") as fh:
                st = json.loads(fh.read())
        except Exception:
            st = None
        do_emit, n, last = True, 0, ctx_tok
        if isinstance(st, dict):
            n = int(st.get("n") or 0) + 1
            last = int(st.get("last_ctx") or 0)
            prev_tier = str(st.get("tier") or "")
            escalated = bool(tier and tier != prev_tier)
            do_emit = escalated or n >= 3 or (ctx_tok - last) >= 10_000
        if do_emit:
            n, last = 0, ctx_tok
        _write_json_atomic(sp, {"n": n, "last_ctx": last, "tier": tier})
        return do_emit
    except Exception:
        return False


def _arm_cliff_shield(payload) -> None:
    """Arm mid-turn Lakshmi Neon (>=115k/135k), stressed/critical rollover nudge, or RED (>=185k) soft warning."""
    global _CLIFF_SHIELD_MSG
    _CLIFF_SHIELD_MSG = ""
    try:
        conv_id = str(payload.get("conversationId") or payload.get("session_id") or "")
        if not conv_id:
            return
        cur_model, cur_ctx, regime, _ = _resolve_lakshmi_context(payload)
        tier = ""
        msg = ""
        if cur_ctx >= RED_CLIFF_TOK:
            tier = "red_185k"
            msg = _cliff_shield_message(cur_ctx)
        elif _is_neon_model(cur_model) and cur_ctx >= NEON_ESCALATE_TOK:
            tier = "neon_135k"
            msg = _neon_burst_message(cur_ctx, escalated=True)
        elif _is_neon_model(cur_model) and cur_ctx >= NEON_WARN_TOK:
            tier = "neon_115k"
            msg = _neon_burst_message(cur_ctx, escalated=False)
        elif cur_ctx >= 115_000 or regime in ("stressed", "critical"):
            eff_regime = regime if regime in ("conserving", "stressed", "critical") else "conserving"
            tier = f"rollover_{eff_regime}"
            san = _san_conv_id(conv_id)[:8] or "session"
            cwd = str(payload.get("cwd") or "")
            msg = (
                f"[Lakshmi Rollover Nudge | {eff_regime} {cur_ctx // 1000}k] "
                f"Run `wm-waterfall pour` + `wm-sangha-dispatch self-rollover --source {san} --workspace \"{cwd}\"` at next clean boundary."
            )
        if tier and msg and _cliff_shield_should_emit(conv_id, cur_ctx, "tool", tier=tier):
            _CLIFF_SHIELD_MSG = msg
    except Exception:
        _CLIFF_SHIELD_MSG = ""


def _normalize_retry_cmd(cmd: str) -> str:
    return " ".join(str(cmd or "").split())


def _is_v3c_action_tool(tool_name: str) -> bool:
    name = str(tool_name or "")
    return name in {"run_command", "write_file", "edit_file", "read_file"} or name.endswith("_apply_edits") or name.endswith("_run_checks")


def _cmd_retries_path(conv_id: str) -> str:
    return os.path.join(_state_dir(), "cmd_retries_{}.json".format(_san_conv_id(conv_id)))


def _cmd_retry_count(conv_id: str, cmd: str) -> int:
    key = _normalize_retry_cmd(cmd)
    if not key or not conv_id:
        return 0
    path = _cmd_retries_path(conv_id)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.loads(fh.read() or "{}")
    except Exception:
        return 0
    if not isinstance(data, dict):
        return 0
    entry = data.get(key)
    if isinstance(entry, bool):
        return 0
    if isinstance(entry, (int, float)):
        return int(entry)
    if isinstance(entry, dict):
        raw = entry.get("retry_count")
        if isinstance(raw, bool):
            return 0
        if isinstance(raw, (int, float)):
            return int(raw)
        if isinstance(raw, str) and raw.strip().isdigit():
            return int(raw.strip())
    return 0


def _build_v3c_advisory(tool_name: str, model: str, cur_ctx: int, conv_id: str, cmd: str) -> str:
    parts = []
    is_neon = "neon" in str(model or "").lower()
    if _is_v3c_action_tool(tool_name) and not is_neon and int(cur_ctx or 0) >= HYDROGEN_CEILING_TOK:
        parts.append(HYDROGEN_CEILING_REASON)
    if tool_name == "run_command" and _cmd_retry_count(conv_id, cmd) >= 2:
        parts.append(RETRY_OFFLOAD_REASON)
    return "\n".join(parts)


def _arm_v3c_advisory(tool_name: str, args, payload) -> None:
    global _V3C_ADVISORY
    _V3C_ADVISORY = ""
    if not _is_v3c_action_tool(tool_name):
        return
    try:
        cur_model, cur_ctx, _, _ = _resolve_lakshmi_context(payload)
        cmd = ""
        if tool_name == "run_command" and isinstance(args, dict):
            cmd = str(args.get("CommandLine") or args.get("command") or "")
        conv_id = str((payload or {}).get("conversationId") or (payload or {}).get("session_id") or "")
        _V3C_ADVISORY = _build_v3c_advisory(tool_name, cur_model, cur_ctx, conv_id, cmd)
    except Exception:
        _V3C_ADVISORY = ""


def _sim_ledger_path() -> str:
    return os.environ.get("WM_SIM_LEDGER") or os.path.join(
        os.path.expanduser("~"), ".local", "share", "whitemagic", "sim_ledger.jsonl"
    )


def _sim_prewarn_budget_s() -> float:
    raw = os.environ.get("WM_SIM_PREWARN_BUDGET_MS", "12").strip()
    try:
        ms = float(raw)
    except Exception:
        ms = 12.0
    return max(0.002, min(0.0145, ms / 1000.0))


def _get_sim_file_token_re():
    global _SIM_FILE_TOKEN_RE
    if _SIM_FILE_TOKEN_RE is None:
        import re
        _SIM_FILE_TOKEN_RE = re.compile(
            r"(?:[A-Za-z0-9_.\-]+/)*[A-Za-z0-9_.\-]+\.(?:py|rs|ts|tsx|js|mjs|cjs|sh|json|jsonl|toml|ya?ml|tex|md|sql|c|cc|cpp|h|hpp|go|tm7b)\b"
        )
    return _SIM_FILE_TOKEN_RE


def _extract_sim_file_keys(text: str) -> list[str]:
    if not text:
        return []
    keys = []
    seen = set()
    for m in _get_sim_file_token_re().finditer(str(text)):
        tok = m.group(0).replace("\\", "/").strip().lstrip("./").lower()
        if not tok or tok in ("/", ".", "..", "?") or len(tok) < 3:
            continue
        if tok not in seen:
            seen.add(tok)
            keys.append(tok)
        base = os.path.basename(tok)
        if base and len(base) >= 4 and base not in seen:
            seen.add(base)
            keys.append(base)
    return keys


def _record_sim_bucket(bucket: dict, key: str, tool_label: str, summary: str, ts: str, max_keys: int = 256) -> None:
    if not key or key in ("/", ".", "..", "?"):
        return
    entry = bucket.get(key)
    if entry is None:
        if len(bucket) >= max_keys:
            return
        bucket[key] = {
            "count": 1,
            "ts": ts[:32],
            "tool": tool_label[:48],
            "summary": summary[:160],
        }
    else:
        entry["count"] = int(entry.get("count") or 1) + 1


def _load_sim_failure_index(deadline: float):
    """Sub-15ms mtime-cached JSONL index of recent sim_ledger.jsonl failures; fails open."""
    global _SIM_INDEX_MEM_CACHE
    import time

    ledger_path = _sim_ledger_path()
    try:
        st = os.stat(ledger_path)
    except Exception:
        return None
    if (st.st_mode & 0o170000) != 0o100000 or st.st_size <= 0:
        return None

    sz = st.st_size
    mtime_ns = st.st_mtime_ns
    if (
        _SIM_INDEX_MEM_CACHE is not None
        and _SIM_INDEX_MEM_CACHE[0] == ledger_path
        and _SIM_INDEX_MEM_CACHE[1] == mtime_ns
        and _SIM_INDEX_MEM_CACHE[2] == sz
    ):
        return _SIM_INDEX_MEM_CACHE[3]

    state_dir = _state_dir()
    cf = os.path.join(state_dir, "sim_failure_index_cache.json")
    try:
        if os.path.isfile(cf):
            with open(cf, "r", encoding="utf-8") as fh:
                cached = json.loads(fh.read())
            if (
                isinstance(cached, dict)
                and cached.get("path") == ledger_path
                and cached.get("mtime_ns") == mtime_ns
                and cached.get("sz") == sz
                and isinstance(cached.get("index"), dict)
            ):
                idx = cached["index"]
                _SIM_INDEX_MEM_CACHE = (ledger_path, mtime_ns, sz, idx)
                return idx
    except Exception:
        pass

    if time.monotonic() >= deadline:
        return None

    tail_bytes = 131072
    try:
        with open(ledger_path, "rb") as fh:
            if sz > tail_bytes:
                fh.seek(sz - tail_bytes)
                raw = fh.read()
                nl = raw.find(b"\n")
                if nl >= 0:
                    raw = raw[nl + 1 :]
            else:
                raw = fh.read()
    except Exception:
        return None

    by_file = {}
    by_domain = {}
    by_cmd = {}
    lines = raw.splitlines()
    for i, bline in enumerate(reversed(lines)):
        if (i & 15) == 0 and time.monotonic() >= deadline:
            break
        if b"tool_failure" not in bline and b"failed" not in bline and b"reverted" not in bline:
            continue
        try:
            row = json.loads(bline.decode("utf-8", errors="replace"))
        except Exception:
            continue
        if not isinstance(row, dict):
            continue

        ev = str(row.get("event") or "").strip().lower()
        status = str(row.get("status") or "").strip().lower()
        ts = str(row.get("ts") or "")

        if ev == "tool_failure":
            tool_label = str(row.get("tool") or "tool")
            preview = str(row.get("cmd_preview") or "")
            err = str(row.get("error") or "")
            summary = " ".join((err or preview).split())
            if not summary:
                summary = tool_label

            # Extract explicit preview path prefixes (e.g. "edit_file: a.py", "apply_edits: a.py, b.py")
            row_files = set()
            preview_body = preview
            for pfx in ("edit_file:", "apply_edits:", "write_file:", "write:", "edit:", "strreplace:"):
                if preview.lower().startswith(pfx):
                    preview_body = preview[len(pfx) :]
                    for part in preview_body.split(","):
                        tok = part.strip().replace("\\", "/").lstrip("./").lower()
                        if tok and tok not in ("/", ".", "..", "?") and len(tok) >= 3:
                            row_files.add(tok)
                            base = os.path.basename(tok)
                            if base and len(base) >= 4:
                                row_files.add(base)
                    break

            for fk in _extract_sim_file_keys(preview_body + "\n" + err[:240]):
                row_files.add(fk)
            for fk in row_files:
                _record_sim_bucket(by_file, fk, tool_label, summary, ts)

            dom = str(row.get("domain") or "").strip().lower()
            if len(dom) >= 3:
                _record_sim_bucket(by_domain, dom, tool_label, summary, ts)

            if tool_label in ("run_command", "Shell", "Bash") or tool_label.endswith("_run_checks"):
                cmd_body = preview[11:] if preview.lower().startswith("run_checks:") else preview
                cmd_norm = " ".join(cmd_body.split())[:120].lower()
                if len(cmd_norm) >= 8 and cmd_norm not in ("/", ".", ".."):
                    _record_sim_bucket(by_cmd, cmd_norm, tool_label, summary, ts)

        elif ev == "experiment" and status in ("failed", "reverted"):
            dom = str(row.get("domain") or "").strip().lower()
            pg = str(row.get("problem_group") or "").strip().lower()
            target = str(row.get("target") or "").strip()
            outcome = str(row.get("observed_outcome") or row.get("rationale") or row.get("predicted_outcome") or status)
            summary = " ".join(outcome.split())
            label = f"sim:{status}"
            if len(dom) >= 3:
                _record_sim_bucket(by_domain, dom, label, summary, ts)
            if len(pg) >= 3 and pg != dom:
                _record_sim_bucket(by_domain, pg, label, summary, ts)
            row_files = set(_extract_sim_file_keys(target + " " + str(row.get("eval_context") or "")))
            if target and len(target) >= 4:
                t_norm = target.replace("\\", "/").lstrip("./").lower()
                if t_norm not in ("/", ".", ".."):
                    row_files.add(t_norm)
            for fk in row_files:
                _record_sim_bucket(by_file, fk, label, summary, ts)

    idx = {"by_file": by_file, "by_domain": by_domain, "by_cmd": by_cmd}
    _SIM_INDEX_MEM_CACHE = (ledger_path, mtime_ns, sz, idx)
    try:
        os.makedirs(state_dir, exist_ok=True)
        _write_json_atomic(
            cf,
            {"path": ledger_path, "mtime_ns": mtime_ns, "sz": sz, "index": idx},
        )
    except Exception:
        pass
    return idx


def _build_sim_prewarn(tool_name: str, args: dict) -> str:
    if os.environ.get("WM_SIM_PREWARN_OFF") == "1":
        return ""
    if not isinstance(args, dict):
        return ""

    effective_tool = str(tool_name or "")
    effective_args = args
    if effective_tool == "call_mcp_tool":
        sub = _unquote_mcp_str(
            args.get("ToolName") if "ToolName" in args else (args.get("toolName") or args.get("tool_name") or "")
        )
        if sub == "apply_edits" or sub.endswith("_apply_edits") or sub == "run_checks" or sub.endswith("_run_checks"):
            raw_sub_args = args.get("Arguments") if "Arguments" in args else args.get("arguments")
            if isinstance(raw_sub_args, str):
                try:
                    raw_sub_args = json.loads(raw_sub_args)
                except Exception:
                    raw_sub_args = {}
            if isinstance(raw_sub_args, dict):
                effective_tool = sub
                effective_args = raw_sub_args

    is_edit = effective_tool in (
        "edit_file",
        "Edit",
        "StrReplace",
        "replace_file_content",
        "multi_replace_file_content",
        "apply_edits",
    ) or effective_tool.endswith("_apply_edits")
    is_cmd = effective_tool in ("run_command", "Shell", "Bash") or effective_tool.endswith("_run_checks")
    if not is_edit and not is_cmd:
        return ""

    import time

    deadline = time.monotonic() + _sim_prewarn_budget_s()
    idx = _load_sim_failure_index(deadline)
    if not isinstance(idx, dict):
        return ""

    by_file = idx.get("by_file") or {}
    by_domain = idx.get("by_domain") or {}
    by_cmd = idx.get("by_cmd") or {}

    match_key = ""
    hit = None

    if is_edit:
        paths = _collect_mutation_paths(effective_tool, effective_args)
        for raw_p in paths:
            norm = str(raw_p).replace("\\", "/").strip().lstrip("./").lower()
            if not norm:
                continue
            base = os.path.basename(norm)
            for cand in (norm, base):
                if cand and cand in by_file:
                    match_key = cand
                    hit = by_file[cand]
                    break
            if hit:
                break
            # Check domain match against explicit domain or directory segments
            dom_arg = str(effective_args.get("domain") or "").strip().lower()
            if dom_arg and dom_arg in by_domain:
                match_key = dom_arg
                hit = by_domain[dom_arg]
                break
            for seg in norm.split("/")[:-1]:
                if len(seg) >= 3 and seg in by_domain:
                    match_key = seg
                    hit = by_domain[seg]
                    break
            if hit:
                break

    if not hit and is_cmd:
        cmds = extract_commands(effective_args)
        for cmd in cmds:
            cmd_norm = " ".join(str(cmd).split())[:120].lower()
            if cmd_norm in by_cmd:
                match_key = cmd_norm[:64]
                hit = by_cmd[cmd_norm]
                break
            if len(cmd_norm) >= 12:
                for k, v in by_cmd.items():
                    if len(k) >= 12 and (cmd_norm.startswith(k) or k.startswith(cmd_norm)):
                        match_key = k[:64]
                        hit = v
                        break
                if hit:
                    break
            for fk in _extract_sim_file_keys(cmd):
                if fk in by_file:
                    match_key = fk
                    hit = by_file[fk]
                    break
            if hit:
                break
            dom_arg = str(effective_args.get("domain") or "").strip().lower()
            if dom_arg and dom_arg in by_domain:
                match_key = dom_arg
                hit = by_domain[dom_arg]
                break
            for tok in cmd_norm.replace("/", " ").replace("=", " ").split():
                t = tok.strip("\"'`.,:;()")
                if len(t) >= 4 and t in by_domain:
                    match_key = t
                    hit = by_domain[t]
                    break
            if hit:
                break

    if not isinstance(hit, dict):
        return ""
    cnt = int(hit.get("count") or 1)
    src = str(hit.get("tool") or "sim")
    summary_clean = " ".join(str(hit.get("summary") or "known failure").split())[:110]
    return f"[SIM L2 Pre-Warn] {cnt}x recent failure on `{match_key}` ({src}): {summary_clean}"


def _arm_sim_prewarn(tool_name: str, args, payload=None) -> None:
    global _SIM_PREWARN_MSG
    _SIM_PREWARN_MSG = ""
    try:
        _SIM_PREWARN_MSG = _build_sim_prewarn(tool_name, args)
    except Exception:
        _SIM_PREWARN_MSG = ""


def _combined_soft_advisory() -> str:
    parts = [p for p in (_CLIFF_SHIELD_MSG, _V3C_ADVISORY, _SIM_PREWARN_MSG) if p]
    return "\n".join(parts)


def emit(obj):
    advisory = _combined_soft_advisory()
    if advisory and isinstance(obj, dict):
        if obj.get("decision") == "allow":
            obj = dict(obj)
            prev = str(obj.get("reason") or "")
            obj["reason"] = (prev + "\n" if prev else "") + advisory
        elif (
            isinstance(obj.get("hookSpecificOutput"), dict)
            and obj["hookSpecificOutput"].get("permissionDecision") == "allow"
        ):
            obj = dict(obj)
            hso = dict(obj["hookSpecificOutput"])
            hso.setdefault("hookEventName", "PreToolUse")
            prev_ctx = str(hso.get("additionalContext") or "")
            hso["additionalContext"] = (prev_ctx + "\n" if prev_ctx else "") + advisory
            obj["hookSpecificOutput"] = hso
    sys.stdout.write(json.dumps(obj, ensure_ascii=False))
    sys.stdout.flush()


def extract_commands(args):
    cmds = []
    for key in ("CommandLine", "command", "verify"):
        val = args.get(key)
        if val:
            cmds.append(str(val))
    raw_cmds = args.get("commands")
    if isinstance(raw_cmds, list):
        for item in raw_cmds:
            if isinstance(item, dict) and item.get("command"):
                cmds.append(str(item["command"]))
            elif isinstance(item, str):
                cmds.append(item)
    return cmds


def latest_model_and_ctx(transcript_path):
    """O(1) mtime/size-cached tail seek (last 24 KB) of transcript.jsonl for (model, ctx_tokens)."""
    if not transcript_path:
        return "", 0
    try:
        st = os.stat(transcript_path)
        if (st.st_mode & 0o170000) != 0o100000:
            return "", 0
        sz = st.st_size
        mtime_ns = st.st_mtime_ns
        state_dir = _state_dir()
        cf = os.path.join(state_dir, "ctx_stat_cache.json")
        try:
            if os.path.isfile(cf):
                with open(cf, "r", encoding="utf-8") as f:
                    cached = json.loads(f.read())
                if (
                    cached.get("path") == str(transcript_path)
                    and cached.get("sz") == sz
                    and cached.get("mtime_ns") == mtime_ns
                    and "model" in cached
                ):
                    return str(cached.get("model") or ""), int(cached.get("ctx") or 0)
        except Exception:
            pass
        with open(transcript_path, "rb") as f:
            if sz > 24576:
                f.seek(sz - 24576)
            tail = f.read().decode("utf-8", errors="replace")
        ctx_found = 0
        model_found = ""
        for line in reversed(tail.splitlines()):
            if '"PLANNER_RESPONSE"' not in line:
                continue
            try:
                o = json.loads(line)
            except Exception:
                continue
            if o.get("type") == "PLANNER_RESPONSE":
                ctx = int(o.get("input_tokens") or 0) + int(o.get("cache_read_tokens") or 0)
                if ctx > 0:
                    ctx_found = ctx
                    model_found = str(o.get("model") or "")
                    break
        try:
            os.makedirs(state_dir, exist_ok=True)
            _write_json_atomic(
                cf,
                {
                    "path": str(transcript_path),
                    "sz": sz,
                    "mtime_ns": mtime_ns,
                    "ctx": ctx_found,
                    "model": model_found,
                },
            )
        except Exception:
            pass
        return model_found, ctx_found
    except Exception:
        pass
    return "", 0


def latest_ctx_tokens(transcript_path):
    return latest_model_and_ctx(transcript_path)[1]


def _handoff_cache_dir() -> str:
    return os.environ.get("WM_HANDOFF_CACHE_DIR") or os.path.join(
        os.path.expanduser("~"), ".cache", "wm-handoff"
    )


def _read_lakshmi_vitals(conv_id: str = ""):
    """Fast O(1) read of fresh (<300s) Lakshmi vitals_<san_conv_id>.json (or vitals.json)."""
    try:
        import time
        cache_dir = _handoff_cache_dir()
        san = _san_conv_id(conv_id) if conv_id else ""
        candidates = []
        if san:
            candidates.append((os.path.join(cache_dir, f"vitals_{san}.json"), True))
        candidates.append((os.path.join(cache_dir, "vitals.json"), False))
        now = time.time()
        for path, is_specific in candidates:
            try:
                st = os.stat(path)
            except Exception:
                continue
            if (st.st_mode & 0o170000) != 0o100000:
                continue
            if (now - st.st_mtime) >= 300.0:
                continue
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    data = json.loads(fh.read())
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            ts_val = data.get("ts_epoch")
            if ts_val is None:
                ts_val = data.get("ts")
            if isinstance(ts_val, (int, float)) and ts_val > 0 and (now - float(ts_val)) >= 300.0:
                continue
            if not is_specific and san:
                v_cid = str(data.get("conversation_id") or data.get("conv_id") or "")
                if v_cid and _san_conv_id(v_cid) != san:
                    continue
            data["_specific"] = is_specific
            return data
    except Exception:
        pass
    return None


def _resolve_lakshmi_context(payload):
    """Return (model, cur_ctx, regime, vitals) using fresh Lakshmi vitals + transcript fallback."""
    conv_id = str(payload.get("conversationId") or "")
    transcript = payload.get("transcriptPath") or ""
    vitals = _read_lakshmi_vitals(conv_id)
    t_model, t_ctx = latest_model_and_ctx(transcript) if transcript else ("", 0)
    v_model = ""
    v_ctx = 0
    regime = ""
    if isinstance(vitals, dict):
        regime = str(vitals.get("regime") or "").strip().lower()
        v_model = str(vitals.get("model") or "")
        for k in ("ctx_tok", "ctx_tokens", "ctx", "context_tokens"):
            val = _to_int(vitals.get(k))
            if val is not None and val > 0:
                v_ctx = val
                break
    cur_model = t_model or v_model or str(payload.get("modelName") or payload.get("model") or "")
    if t_ctx > 0:
        cur_ctx = max(t_ctx, v_ctx) if (vitals and vitals.get("_specific")) else t_ctx
    else:
        cur_ctx = v_ctx
    return cur_model, cur_ctx, regime, vitals


def find_wm_squeeze():
    import shutil
    if shutil.which("wm-squeeze"):
        return "wm-squeeze"
    cand = os.path.join(os.path.expanduser("~"), ".local", "bin", "wm-squeeze")
    if os.path.isfile(cand) and os.access(cand, os.X_OK):
        return cand
    return None


def is_safe_squeezable(cmd_base, cmd_args):
    """Mirror wm-squeeze --safe's strict allowlist for high-spill noisy commands."""
    if cmd_base == "git":
        i = 0
        while i < len(cmd_args):
            a = cmd_args[i]
            if a in ("-c", "--paginate") or a.startswith(("-c", "--exec-path", "--config-env", "--upload-pack")):
                return False
            if a == "-C":
                i += 2
                continue
            if a.startswith("-"):
                i += 1
                continue
            sub = a
            nxt = cmd_args[i + 1] if i + 1 < len(cmd_args) else ""
            if sub in ("status", "diff", "log", "show", "ls-files", "blame", "shortlog"):
                return True
            if sub == "branch" and not any(x in ("-d", "-D", "-m", "-M", "--delete") for x in cmd_args[i + 1 :]):
                return True
            if sub == "stash" and nxt == "list":
                return True
            if sub == "worktree" and nxt == "list":
                return True
            return False
        return False

    if cmd_base == "cargo":
        if any(a == "--config" or a.startswith("--config=") for a in cmd_args):
            return False
        sub = next((a for a in cmd_args if not a.startswith(("-", "+"))), "")
        return sub in ("check", "test", "clippy", "build", "tree")

    if cmd_base == "pytest":
        return True

    if cmd_base == "go":
        return (cmd_args[0] if cmd_args else "") in ("test", "vet", "list", "build")

    if cmd_base in ("python3", "python"):
        return len(cmd_args) >= 2 and cmd_args[0] == "-m" and cmd_args[1] in ("pytest", "unittest", "mypy", "ruff")

    if cmd_base in ("npm", "pnpm", "yarn"):
        s0 = cmd_args[0] if cmd_args else ""
        s1 = cmd_args[1] if len(cmd_args) > 1 else ""
        return s0 in ("test", "ls", "outdated") or (s0 == "run" and s1 in ("typecheck", "lint", "build", "test", "check"))

    if cmd_base == "rg":
        return not any(a == "--pre" or a.startswith("--pre=") for a in cmd_args)

    if cmd_base == "grep":
        return True

    if cmd_base == "find":
        bad = {"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fls", "-fprint", "-fprint0", "-fprintf"}
        return not any(a in bad for a in cmd_args)

    if cmd_base in ("ls", "tree", "du", "ruff", "mypy", "eslint", "tsc"):
        return True

    if cmd_base in ("wm3", "wm-gen3"):
        sub = ""
        i = 0
        while i < len(cmd_args):
            a = cmd_args[i]
            if a in ("--store", "--galaxy"):
                i += 2
                continue
            if a.startswith("-"):
                i += 1
                continue
            sub = a
            break
        return sub in ("recall", "evidence-recall", "stats", "status", "session", "list", "build-info", "inspect") or "--version" in cmd_args

    if cmd_base == "gh":
        s0 = cmd_args[0] if cmd_args else ""
        s1 = cmd_args[1] if len(cmd_args) > 1 else ""
        return s0 in ("pr", "issue", "repo", "run", "workflow", "release") and s1 in ("list", "view", "status", "diff", "checks")

    return False


def _has_unsafe_shell_meta(s: str, allow_quoted_newline: bool = False) -> bool:
    """Quote-aware shell metacharacter check so quoted rg/find/git patterns still squeeze safely."""
    in_single = False
    in_double = False
    escaped = False
    n = len(s)
    for i, ch in enumerate(s):
        if escaped:
            escaped = False
            continue
        if in_single:
            if ch == "'":
                in_single = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            elif ch == "\n":
                if not allow_quoted_newline:
                    return True
            elif ch in _DOUBLE_QUOTED_UNSAFE_CHARS:
                return True
            continue
        # Outside quotes
        if ch == "\\":
            escaped = True
            continue
        if ch == "'":
            in_single = True
            continue
        if ch == '"':
            in_double = True
            continue
        if ch in _UNQUOTED_UNSAFE_CHARS:
            return True
        if ch == "&":
            prev_amp = i > 0 and s[i - 1] == "&"
            next_amp = i + 1 < n and s[i + 1] == "&"
            if not (prev_amp ^ next_amp):
                return True
        if ch == "~" and (i == 0 or s[i - 1].isspace()):
            return True
    return in_single or in_double or escaped


def _split_top_level_and(s: str):
    """Split on unquoted `&&` only; returns None on unmatched quotes or escapes."""
    parts = []
    cur = []
    in_single = False
    in_double = False
    escaped = False
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if escaped:
            cur.append(ch)
            escaped = False
            i += 1
            continue
        if in_single:
            cur.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            cur.append(ch)
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "\\":
            cur.append(ch)
            escaped = True
            i += 1
            continue
        if ch == "'":
            in_single = True
            cur.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            cur.append(ch)
            i += 1
            continue
        if ch == "&" and i + 1 < n and s[i + 1] == "&":
            # Reject `&&&`
            if i + 2 < n and s[i + 2] == "&":
                return None
            parts.append("".join(cur).strip())
            cur = []
            i += 2
            continue
        cur.append(ch)
        i += 1
    if in_single or in_double or escaped:
        return None
    parts.append("".join(cur).strip())
    return parts


def _strip_unquoted_line_continuations(s: str) -> str:
    """Collapse shell backslash-newline continuations outside single quotes (matches bash outside/double quotes)."""
    if "\\\n" not in s and "\\\r\n" not in s:
        return s
    out = []
    in_single = False
    in_double = False
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if in_single:
            out.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue
        if ch == "\\":
            if i + 1 < n and s[i + 1] == "\n":
                out.append(" ")
                i += 2
                continue
            if i + 2 < n and s[i + 1] == "\r" and s[i + 2] == "\n":
                out.append(" ")
                i += 3
                continue
            if i + 1 < n:
                out.append(ch)
                out.append(s[i + 1])
                i += 2
                continue
        if ch == "'":
            if not in_double:
                in_single = True
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = not in_double
            out.append(ch)
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _strip_inline_comment(seg: str) -> str:
    """Strip shell `# comment` outside single/double quotes and escapes."""
    in_single = False
    in_double = False
    escaped = False
    for i, ch in enumerate(seg):
        if escaped:
            escaped = False
            continue
        if in_single:
            if ch == "'":
                in_single = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == "'":
            in_single = True
            continue
        if ch == '"':
            in_double = True
            continue
        if ch == "#" and (i == 0 or seg[i - 1].isspace()):
            return seg[:i].strip()
    return seg.strip()


def _is_xargs_safe(cmd_args: list[str]) -> bool:
    """Allow xargs only with harmless flags and a strictly read-only subcommand."""
    i = 0
    n = len(cmd_args)
    while i < n:
        a = cmd_args[i]
        if a == "--":
            i += 1
            break
        if not a.startswith("-"):
            break
        if a in _XARGS_SAFE_NOARG_FLAGS:
            i += 1
            continue
        if a in _XARGS_SAFE_ARG_FLAGS:
            i += 2
            continue
        if any(a.startswith(f + "=") for f in _XARGS_SAFE_ARG_FLAGS if f.startswith("--")):
            i += 1
            continue
        if len(a) >= 2 and a[:2] in ("-n", "-P", "-L", "-I", "-d", "-s", "-E"):
            i += 1
            continue
        if a.startswith("-") and not a.startswith("--") and all(("-" + c) in _XARGS_SAFE_NOARG_FLAGS for c in a[1:]):
            i += 1
            continue
        return False

    sub_toks = cmd_args[i:]
    if not sub_toks:
        return True
    first_sub = sub_toks[0]
    if "{" in first_sub or "}" in first_sub or "$" in first_sub:
        return False
    sub_base = os.path.basename(first_sub)
    sub_args = sub_toks[1:]
    if sub_base not in _XARGS_READONLY_CMDS:
        return False
    if sub_base == "rg":
        return not any(x == "--pre" or x.startswith("--pre=") for x in sub_args)
    return True


def _is_safe_py_test_or_bench(arg: str) -> bool:
    """Allow local test_*.py / *_test.py / bench_*.py scripts while leaving arbitrary python3 scripts untouched."""
    if not arg or arg.startswith("-"):
        return False
    if any(ch in arg for ch in "$*?{}[]~;|&><`\n\r"):
        return False
    base = os.path.basename(arg)
    return base.endswith(".py") and (base.startswith("test_") or base.startswith("bench_") or base.endswith("_test.py"))


def _is_compound_segment_safe(seg: str) -> tuple[bool, str, list[str]]:
    """Validate one statement/pipe segment for read-only/diagnostic safety."""
    import re
    import shlex
    assign_re, heredoc_op_re, sed_inplace_re = _get_shell_res()

    cleaned = _strip_inline_comment(seg)
    if not cleaned:
        return True, "", []
    cleaned = re.sub(r"(?:^|\s)(?:2>&1|2>/dev/null|>/dev/null|>&[12])(?=\s|$)", " ", cleaned).strip()
    cleaned = heredoc_op_re.sub("", cleaned).strip()
    if not cleaned:
        return True, "", []
    try:
        toks = shlex.split(cleaned)
    except Exception:
        return False, "", []
    while toks and assign_re.match(toks[0]):
        toks.pop(0)
    if not toks:
        return True, "", []
    if toks[0] in ("if", "then", "else", "elif", "fi", "for", "while", "until", "do", "done", "case", "esac", "function"):
        return False, "", []

    cmd_base = os.path.basename(toks[0])
    cmd_args = toks[1:]
    if cmd_base not in _COMPOUND_SAFE_CMDS:
        return False, cmd_base, cmd_args

    if cmd_base in ("cargo", "pytest", "go", "npm", "pnpm", "yarn", "rg", "grep", "find", "wm3", "wm-gen3", "gh"):
        return is_safe_squeezable(cmd_base, cmd_args), cmd_base, cmd_args
    if cmd_base == "xargs":
        return _is_xargs_safe(cmd_args), cmd_base, cmd_args
    if cmd_base == "git":
        if is_safe_squeezable("git", cmd_args):
            return True, cmd_base, cmd_args
        i = 0
        while i < len(cmd_args):
            a = cmd_args[i]
            if a in ("-c", "--paginate") or a.startswith(("-c", "--exec-path", "--config-env", "--upload-pack")):
                return False, cmd_base, cmd_args
            if a == "-C":
                i += 2
                continue
            if a.startswith("-"):
                i += 1
                continue
            nxt = cmd_args[i + 1] if i + 1 < len(cmd_args) else ""
            ok = a in ("rev-parse", "describe") or (a == "remote" and nxt in ("", "-v"))
            return ok, cmd_base, cmd_args
        return False, cmd_base, cmd_args
    if cmd_base in ("python3", "python"):
        rest = [a for a in cmd_args if a not in _PY_SAFE_FLAGS]
        if not rest:
            return False, cmd_base, cmd_args
        if rest[0] in ("-c", "-", "--version"):
            return True, cmd_base, cmd_args
        if len(rest) >= 2 and rest[0] == "-m" and rest[1] in ("pytest", "unittest", "mypy", "ruff", "json.tool"):
            return True, cmd_base, cmd_args
        if _is_safe_py_test_or_bench(rest[0]):
            return True, cmd_base, cmd_args
        return False, cmd_base, cmd_args
    if cmd_base == "sed":
        for a in cmd_args:
            if a == "--in-place" or a.startswith("--in-place=") or sed_inplace_re.match(a):
                return False, cmd_base, cmd_args
        return True, cmd_base, cmd_args
    if cmd_base == "awk":
        joined = " ".join(cmd_args)
        if "system(" in joined or ">" in joined:
            return False, cmd_base, cmd_args
        return True, cmd_base, cmd_args
    if cmd_base == "systemctl":
        sub = next((a for a in cmd_args if not a.startswith("-")), "")
        return sub in ("status", "cat", "is-active", "is-enabled", "list-units", "list-timers", "show"), cmd_base, cmd_args
    if cmd_base == "agy":
        pos = [a for a in cmd_args if not a.startswith("-")]
        if "--version" in cmd_args or "--help" in cmd_args:
            return True, cmd_base, cmd_args
        return (pos[:1] in (["models"], ["changelog"])) or (pos[:2] in (["plugin", "list"], ["mcp", "list"])), cmd_base, cmd_args
    return True, cmd_base, cmd_args


def _maybe_wrap_safe_compound_readonly(s: str):
    """Wrap safe compound/multiline/piped/heredoc read-only inspection blocks via `wm-squeeze --pipe`."""
    if os.environ.get("WM_SQUEEZE_COMPOUND_OFF") == "1":
        return None
    if not s or "wm-squeeze" in s:
        return None
    import shlex
    _, heredoc_op_re, _ = _get_shell_res()

    segments = []  # list of (sep_before, seg_text)
    cur = []
    sep_before = ""
    has_compound_sep = False
    has_pipe = False
    in_single = False
    in_double = False
    escaped = False
    pending_heredoc = None
    in_heredoc = False
    i = 0
    n = len(s)

    while i < n:
        if in_heredoc:
            nl = s.find("\n", i)
            line_end = n if nl == -1 else nl
            if s[i:line_end].strip() == pending_heredoc:
                in_heredoc = False
                pending_heredoc = None
            i = line_end + 1 if nl != -1 else n
            continue

        ch = s[i]
        if escaped:
            cur.append(ch)
            escaped = False
            i += 1
            continue
        if in_single:
            cur.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\":
                if i + 1 < n and s[i + 1] == "\n":
                    cur.append(" ")
                    i += 2
                    continue
                if i + 2 < n and s[i + 1] == "\r" and s[i + 2] == "\n":
                    cur.append(" ")
                    i += 3
                    continue
                cur.append(ch)
                escaped = True
                i += 1
                continue
            if ch in ("`",) or (ch == "$" and i + 1 < n and s[i + 1] == "("):
                return None
            cur.append(ch)
            if ch == '"':
                in_double = False
            i += 1
            continue

        # Outside quotes
        if ch == "\\":
            if i + 1 < n and s[i + 1] == "\n":
                cur.append(" ")
                i += 2
                continue
            if i + 2 < n and s[i + 1] == "\r" and s[i + 2] == "\n":
                cur.append(" ")
                i += 3
                continue
            cur.append(ch)
            escaped = True
            i += 1
            continue
        if ch == "'":
            in_single = True
            cur.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            cur.append(ch)
            i += 1
            continue
        if ch == "`" or (ch == "$" and i + 1 < n and s[i + 1] == "("):
            return None
        if ch in ("(", ")", "{", "}"):
            return None
        if ch == "<" and i + 1 < n and s[i + 1] == "(":
            return None
        if ch == "<" and i + 1 < n and s[i + 1] == "<":
            m_hd = heredoc_op_re.match(s, i)
            if m_hd:
                pending_heredoc = m_hd.group(2)
                cur.append(m_hd.group(0))
                i = m_hd.end()
                continue
        if ch == ">":
            if i + 1 < n and s[i + 1] == "(":
                return None
            prev_ch = s[i - 1] if i > 0 else ""
            if s.startswith(">&1", i) or s.startswith(">&2", i):
                cur.append(s[i : i + 3])
                i += 3
                continue
            if s.startswith(">/dev/null", i) and (i + 10 == n or s[i + 10].isspace() or s[i + 10] in ";|&\n"):
                if prev_ch in ("", " ", "\t", "2", "1"):
                    cur.append(">/dev/null")
                    i += 10
                    continue
            return None
        if ch == "&":
            if i + 1 < n and s[i + 1] == "&":
                if i + 2 < n and s[i + 2] == "&":
                    return None
                segments.append((sep_before, "".join(cur).strip()))
                cur = []
                sep_before = "&&"
                has_compound_sep = True
                i += 2
                continue
            return None
        if ch == "|":
            if i + 1 < n and s[i + 1] == "|":
                segments.append((sep_before, "".join(cur).strip()))
                cur = []
                sep_before = "||"
                has_compound_sep = True
                i += 2
                continue
            segments.append((sep_before, "".join(cur).strip()))
            cur = []
            sep_before = "|"
            has_pipe = True
            i += 1
            continue
        if ch == ";" or ch == "\n":
            segments.append((sep_before, "".join(cur).strip()))
            cur = []
            sep_before = ch
            if ch == ";" or not pending_heredoc:
                has_compound_sep = True
            if ch == "\n" and pending_heredoc:
                in_heredoc = True
            i += 1
            continue
        cur.append(ch)
        i += 1

    if in_single or in_double or escaped or in_heredoc:
        return None
    tail_seg = "".join(cur).strip()
    if tail_seg:
        segments.append((sep_before, tail_seg))

    if not has_compound_sep and not has_pipe:
        return None

    non_empty = []
    for sep, seg_txt in segments:
        ok, base, cargs = _is_compound_segment_safe(seg_txt)
        if not ok:
            return None
        if base:
            non_empty.append((sep, base, cargs))
    if not non_empty:
        return None

    # For single-line pure pipelines (no \n, ;, &&, ||), don't wrap if already bounded by head/tail/wc/grep -c
    if not has_compound_sep and has_pipe:
        _, last_base, last_args = non_empty[-1]
        if last_base in ("head", "tail", "wc"):
            return None
        if last_base in ("grep", "egrep", "fgrep", "rg") and any(a in ("-c", "--count") for a in last_args):
            return None

    sq_bin = find_wm_squeeze()
    if not sq_bin:
        return None
    return f"set -o pipefail; (set +o pipefail\n{s}\n) 2>&1 | {shlex.quote(sq_bin)} --pipe --kind generic"


def _maybe_wrap_python_dash_c(s: str):
    """Wrap standalone `python3 -c "..."` (single or multiline) through `wm-squeeze --pipe`."""
    import re
    import shlex
    cleaned = re.sub(r"(?:\s+(?:2>&1|2>/dev/null))+\s*$", "", s).strip()
    if not cleaned:
        return None
    parts = _split_top_level_and(cleaned)
    if not parts or len(parts) != 1:
        return None
    if _has_unsafe_shell_meta(cleaned, allow_quoted_newline=True):
        return None
    try:
        toks = shlex.split(cleaned)
    except Exception:
        return None
    if len(toks) < 3 or os.path.basename(toks[0]) not in ("python3", "python"):
        return None
    try:
        c_idx = toks.index("-c", 1)
    except ValueError:
        return None
    if c_idx >= len(toks) - 1 or not all(t in _PY_SAFE_FLAGS for t in toks[1:c_idx]):
        return None
    sq_bin = find_wm_squeeze()
    if not sq_bin:
        return None
    return f"set -o pipefail; {cleaned} 2>&1 | {shlex.quote(sq_bin)} --pipe --kind generic"


def _maybe_wrap_safe_py_test_or_bench(s: str):
    """Wrap standalone `[cd <dir> && ] [ENV=VAL ...] python3 test_*.py|bench_*.py` via `wm-squeeze --pipe`."""
    import re
    import shlex
    cleaned = re.sub(r"(?:\s+(?:2>&1|2>/dev/null))+\s*$", "", s).strip()
    if not cleaned:
        return None
    s_norm = _strip_unquoted_line_continuations(cleaned)
    parts = _split_top_level_and(s_norm)
    if not parts:
        return None
    if len(parts) == 2:
        left, right = parts[0], parts[1]
        if not left or not right or _has_unsafe_shell_meta(left) or _has_unsafe_shell_meta(right):
            return None
        try:
            ltoks = shlex.split(left)
            rtoks = shlex.split(right)
        except Exception:
            return None
        if len(ltoks) != 2 or ltoks[0] != "cd" or not rtoks:
            return None
        toks = rtoks
    elif len(parts) == 1 and not _has_unsafe_shell_meta(s_norm):
        try:
            toks = shlex.split(s_norm)
        except Exception:
            return None
    else:
        return None

    safe_env_keys = {"PYTHONPATH", "RUST_BACKTRACE", "RUST_LOG", "NO_COLOR", "CARGO_TERM_COLOR"}
    while toks and "=" in toks[0]:
        k, _, _ = toks[0].partition("=")
        if k not in safe_env_keys:
            return None
        toks.pop(0)
    if not toks or os.path.basename(toks[0]) not in ("python3", "python"):
        return None
    rest = [a for a in toks[1:] if a not in _PY_SAFE_FLAGS]
    if not rest or not _is_safe_py_test_or_bench(rest[0]):
        return None
    sq_bin = find_wm_squeeze()
    if not sq_bin:
        return None
    return f"set -o pipefail; {cleaned} 2>&1 | {shlex.quote(sq_bin)} --pipe --kind generic"


def _maybe_wrap_safe_readonly_for_loop(s: str):
    """Wrap single-level read-only `for <var> in ...; do ...; done` blocks via `wm-squeeze --pipe`."""
    if os.environ.get("WM_SQUEEZE_COMPOUND_OFF") == "1":
        return None
    import re
    import shlex
    cleaned = re.sub(r"(?:\s+(?:2>&1|2>/dev/null))+\s*$", "", s).strip()
    if not cleaned:
        return None
    m_hdr = re.match(r"^for\s+[A-Za-z_][A-Za-z0-9_]*\s+in\b", cleaned)
    if not m_hdr:
        return None
    m_done = re.search(r"(?:^|[;\n])\s*done\s*$", cleaned)
    if not m_done:
        return None

    prefix = cleaned[: m_done.start()]
    # Find `do` separator cleanly outside quotes
    in_s = in_d = esc = False
    do_split = None
    i = m_hdr.end()
    np = len(prefix)
    while i < np:
        ch = prefix[i]
        if esc:
            esc = False
            i += 1
            continue
        if in_s:
            if ch == "'":
                in_s = False
            i += 1
            continue
        if in_d:
            if ch == "\\":
                esc = True
            elif ch == '"' :
                in_d = False
            elif ch == "`" or (ch == "$" and i + 1 < np and prefix[i + 1] == "("):
                return None
            i += 1
            continue
        if ch == "\\":
            esc = True
            i += 1
            continue
        if ch == "'":
            in_s = True
            i += 1
            continue
        if ch == '"':
            in_d = True
            i += 1
            continue
        if ch in ("`", "(", ")", "{", "}", "<", ">") or (ch == "$" and i + 1 < np and prefix[i + 1] == "("):
            return None
        if ch in (";", "\n"):
            m_do = re.match(r"^[;\n\s]*do\b\s*", prefix[i:])
            if m_do:
                hdr_items = prefix[:i]
                body = prefix[i + m_do.end() :].strip()
                do_split = (hdr_items, body)
                break
        i += 1

    if not do_split or in_s or in_d or esc:
        return None
    _, body = do_split
    if not body:
        return None

    # Validate loop body through read-only compound statement scanner
    # Reuse _maybe_wrap_safe_compound_readonly by verifying each statement/pipe in body
    wrapped_body = _maybe_wrap_safe_compound_readonly(body + "\ntrue")
    if not wrapped_body:
        return None

    sq_bin = find_wm_squeeze()
    if not sq_bin:
        return None
    return f"set -o pipefail; (set +o pipefail\n{s}\n) 2>&1 | {shlex.quote(sq_bin)} --pipe --kind generic"


def maybe_squeeze_command(cmd_line):
    if os.environ.get("WM_SQUEEZE_OFF") == "1":
        return None
    s = (cmd_line or "").strip()
    if not s or "wm-squeeze" in s:
        return None
    import re
    import shlex

    # Safe inline Python heredoc output cap (`[cd <dir|quoted dir> && ] python3 [-u|-B] - <<'PY' ...`)
    if "\n" in s and os.environ.get("WM_SQUEEZE_HEREDOC_OFF") != "1":
        lines = s.splitlines()
        first = lines[0].strip()
        m = re.match(
            r"""^(?:cd\s+(?:"[^"\n]+"|'[^'\n]+'|\S+)\s+&&\s+)?(python3?(?:\s+-[uBSO]+)*)\s+-\s+<<(['"]?)([A-Za-z_][A-Za-z0-9_]*)\2(?:\s+(?:2>&1|2>/dev/null))*\s*$""",
            first,
        )
        if m and not any(ch in first for ch in ("|", ";", "$", "`")) and not re.search(r"(?<!&)&\s*$", first):
            tag = m.group(3)
            last_non_empty = next((ln.strip() for ln in reversed(lines[1:]) if ln.strip()), "")
            if last_non_empty == tag:
                sq_bin = find_wm_squeeze()
                if sq_bin:
                    clean_first = re.sub(r"(?:\s+(?:2>&1|2>/dev/null))+\s*$", "", first).strip()
                    new_first = (
                        f"set -o pipefail; {clean_first} 2>&1 | {shlex.quote(sq_bin)} --pipe --kind generic"
                    )
                    return "\n".join([new_first] + lines[1:])

    # Safe standalone `python3 -c "..."` output cap (single or multiline)
    if os.environ.get("WM_SQUEEZE_HEREDOC_OFF") != "1":
        wrapped_py = _maybe_wrap_python_dash_c(s)
        if wrapped_py:
            return wrapped_py

    # Safe standalone local test_*.py / *_test.py / bench_*.py runners
    wrapped_tb = _maybe_wrap_safe_py_test_or_bench(s)
    if wrapped_tb:
        return wrapped_tb

    # Strip harmless trailing 2>&1 / 2>/dev/null and unquoted backslash-newline line continuations
    s_single = re.sub(r"(?:\s+(?:2>&1|2>/dev/null))+\s*$", "", s).strip()
    if not s_single:
        return None
    s_norm = _strip_unquoted_line_continuations(s_single)

    parts = _split_top_level_and(s_norm)
    if parts:
        cwd_arg = None
        toks = None
        # Support safe `cd <dir> && <simple_cmd>` pattern (quote-aware)
        if len(parts) == 2:
            left, right = parts[0], parts[1]
            if left and right and not _has_unsafe_shell_meta(left) and not _has_unsafe_shell_meta(right):
                try:
                    ltoks = shlex.split(left)
                    rtoks = shlex.split(right)
                    if len(ltoks) == 2 and ltoks[0] == "cd" and rtoks:
                        cwd_arg = ltoks[1]
                        toks = rtoks
                except Exception:
                    toks = None
        elif len(parts) == 1 and not _has_unsafe_shell_meta(s_norm):
            try:
                toks = shlex.split(s_norm) or None
            except Exception:
                toks = None

        if toks:
            safe_env_keys = {"PYTHONPATH", "RUST_BACKTRACE", "RUST_LOG", "NO_COLOR", "CARGO_TERM_COLOR"}
            env_args = []
            while toks and "=" in toks[0]:
                k, _, _ = toks[0].partition("=")
                if k not in safe_env_keys:
                    toks = []
                    break
                env_args.append(toks.pop(0))
            if toks:
                cmd_base = os.path.basename(toks[0])
                if is_safe_squeezable(cmd_base, toks[1:]):
                    sq_bin = find_wm_squeeze()
                    if sq_bin:
                        out = [sq_bin, "--safe"]
                        if cwd_arg:
                            out.extend(["--cwd", cwd_arg])
                        for ev in env_args:
                            out.extend(["--env", ev])
                        out.append("--")
                        out.extend(toks)
                        return " ".join(shlex.quote(x) for x in out)

    # Safe compound / multiline / uncapped pipeline / complex heredoc fallback, then safe read-only for-loop
    wrapped_comp = _maybe_wrap_safe_compound_readonly(s)
    if wrapped_comp:
        return wrapped_comp
    return _maybe_wrap_safe_readonly_for_loop(s)


def is_wide_line_file(path_obj, size: int) -> bool:
    """Detect minified JSON / wide JSONL files (>24 KB, avg >400 B/line) to avoid 46 KB output spills."""
    if size <= 24576:
        return False
    try:
        with open(path_obj, "rb") as f:
            chunk = f.read(8192)
        if not chunk or b"\x00" in chunk[:1024]:
            return False
        newlines = chunk.count(b"\n")
        return newlines == 0 or (len(chunk) / max(newlines, 1)) > 400.0
    except Exception:
        return False


def file_exceeds_lines(path_str, threshold=250, sz=None):
    """Fast streaming check (<1ms): returns True if file has >threshold lines or >24KB text."""
    try:
        if sz is None:
            sz = os.stat(path_str).st_size
        if sz <= 4096:
            return False
        if sz > 32768:
            return True
        with open(path_str, "rb") as f:
            chunk = f.read(32768)
        if b"\x00" in chunk[:1024]:
            return False  # binary
        return chunk.count(b"\n") > threshold
    except Exception:
        return False


def check_and_record_read_dedup(conv_id, abs_path, start_line, end_line, step_idx, cur_ctx, mtime_ns, size):
    if not conv_id or os.environ.get("WM_READ_DEDUP_OFF") == "1":
        return None
    try:
        state_dir = _state_dir()
        os.makedirs(state_dir, exist_ok=True)
        sf = os.path.join(state_dir, f"{_san_conv_id(conv_id)}.json")
        state = {}
        if os.path.isfile(sf):
            try:
                with open(sf, "r", encoding="utf-8") as fh:
                    state = json.loads(fh.read())
            except Exception:
                state = {}
        key = f"{abs_path}|{start_line}|{end_line}"
        prev = state.get(key)
        if isinstance(prev, dict):
            prev_step = int(prev.get("step", -999))
            prev_ctx = int(prev.get("ctx", 0))
            unchanged = prev.get("mtime_ns") == mtime_ns and prev.get("size") == size
            not_compacted = (prev_ctx == 0) or (cur_ctx == 0) or (cur_ctx >= int(prev_ctx * 0.85))
            recent = (step_idx - prev_step) <= 20 and step_idx > prev_step
            if unchanged and not_compacted and recent:
                return (
                    f"[Read-Dedup Guard] `{os.path.basename(abs_path)}` (L{start_line or 1}-{end_line or 'EOF'}) "
                    f"was already read unchanged at step {prev_step}. Reuse from existing context or pass a different StartLine/EndLine."
                )
        state[key] = {"mtime_ns": mtime_ns, "size": size, "step": step_idx, "ctx": cur_ctx}
        if len(state) > 128:
            items = sorted(state.items(), key=lambda kv: kv[1].get("step", 0))[-96:]
            state = dict(items)
        _write_json_atomic(sf, state)
    except Exception:
        pass
    return None


def track_and_check_burst(conv_id, abs_path, step_idx):
    """Return True when >=4 distinct large files (>200 lines) were read within 10 steps."""
    if not conv_id or step_idx <= 0:
        return False
    try:
        state_dir = _state_dir()
        os.makedirs(state_dir, exist_ok=True)
        bf = os.path.join(state_dir, f"burst_{_san_conv_id(conv_id)}.json")
        entries = []
        if os.path.isfile(bf):
            try:
                with open(bf, "r", encoding="utf-8") as fh:
                    raw = json.loads(fh.read())
                if isinstance(raw, list):
                    entries = raw
            except Exception:
                entries = []
        kept = [
            e for e in entries
            if isinstance(e, list) and len(e) == 2 and isinstance(e[1], int)
            and 0 <= (step_idx - e[1]) <= 10
        ]
        distinct_paths = {e[0] for e in kept}
        burst_triggered = len(distinct_paths) >= 4
        kept.append([abs_path, step_idx])
        _write_json_atomic(bf, kept[-32:])
        return burst_triggered
    except Exception:
        return False


def track_and_check_media_loop(conv_id, raw_path, step_idx):
    """Return prior media-read count (>=2 triggers CUA screenshot-loop guard) for a conversation."""
    if not conv_id:
        return 0
    try:
        import time
        state_dir = _state_dir()
        os.makedirs(state_dir, exist_ok=True)
        mf = os.path.join(state_dir, f"media_{_san_conv_id(conv_id)}.json")
        now_ts = int(time.time())
        entries = []
        if os.path.isfile(mf):
            try:
                with open(mf, "r", encoding="utf-8") as fh:
                    raw = json.loads(fh.read())
                if isinstance(raw, list):
                    entries = raw
            except Exception:
                entries = []
        kept = []
        for e in entries:
            if not (isinstance(e, list) and len(e) == 3):
                continue
            _, prev_step, prev_ts = e
            if step_idx > 0 and isinstance(prev_step, int) and prev_step > 0:
                if 0 <= (step_idx - prev_step) <= 30:
                    kept.append(e)
            elif isinstance(prev_ts, (int, float)) and 0 <= (now_ts - prev_ts) <= 600:
                kept.append(e)
        prior_count = len(kept)
        kept.append([str(raw_path)[-120:], int(step_idx or 0), now_ts])
        _write_json_atomic(mf, kept[-24:])
        return prior_count
    except Exception:
        return 0


def _to_int(val):
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    try:
        return int(val)
    except Exception:
        return None


def _split_name_tokens(stem: str):
    cur = []
    out = []
    for ch in stem.lower():
        if ch.isalnum():
            cur.append(ch)
        elif cur:
            out.append("".join(cur))
            cur = []
    if cur:
        out.append("".join(cur))
    return out


def _score_filename(cand_name: str, target_name: str) -> float:
    cl = cand_name.lower()
    tl = target_name.lower()
    if cl == tl:
        return 100.0
    c_stem, c_ext = os.path.splitext(cl)
    t_stem, t_ext = os.path.splitext(tl)
    score = 0.0
    if t_ext and c_ext == t_ext:
        score += 10.0
    if t_stem and c_stem:
        if t_stem in c_stem or c_stem in t_stem:
            score += 22.0
        pref = 0
        for a, b in zip(c_stem, t_stem):
            if a == b:
                pref += 1
            else:
                break
        if pref >= 2:
            score += min(pref, 12) * 3.0
        t_toks = {t for t in _split_name_tokens(t_stem) if len(t) >= 2}
        if t_toks:
            c_toks = set(_split_name_tokens(c_stem))
            score += 8.0 * len(t_toks & c_toks)
        c_set, t_set = set(c_stem), set(t_stem)
        union = len(c_set | t_set)
        if union:
            score += 8.0 * len(c_set & t_set) / union
    return score


def _missing_path_hint(p_str: str, raw_path: str) -> str:
    """Bounded O(1) scan of parent/grandparent directory for missing read_file targets."""
    try:
        if os.path.isdir(p_str):
            items = []
            with os.scandir(p_str) as it:
                for idx, entry in enumerate(it):
                    if idx >= 80:
                        break
                    if entry.name in IGNORED_HINT_NAMES:
                        continue
                    try:
                        items.append(entry.name + ("/" if entry.is_dir() else ""))
                    except Exception:
                        items.append(entry.name)
            items.sort()
            shown = ", ".join(items[:10])
            suffix = f" (+{len(items) - 10} more)" if len(items) > 10 else ""
            base = os.path.basename(p_str) or p_str
            return (
                f"[Path Hint] `{base}` is a directory, not a file. "
                + (f"Entries: {shown}{suffix}." if shown else "Directory is empty.")
            )

        parent = os.path.dirname(p_str)
        target_name = os.path.basename(p_str)
        gp_hit = ""
        gp = os.path.dirname(parent) if parent else ""
        if gp and gp != parent and target_name and os.path.isdir(gp):
            cand_gp = os.path.join(gp, target_name)
            if os.path.isfile(cand_gp):
                gp_hit = cand_gp

        if parent and os.path.isdir(parent):
            scored = []
            with os.scandir(parent) as it:
                for idx, entry in enumerate(it):
                    if idx >= 100:
                        break
                    if entry.name in IGNORED_HINT_NAMES:
                        continue
                    try:
                        disp = entry.name + ("/" if entry.is_dir() else "")
                    except Exception:
                        disp = entry.name
                    scored.append((-_score_filename(entry.name, target_name), disp.lower(), disp))
            scored.sort()
            best = [item[2] for item in scored[:4]]
            p_disp = os.path.basename(parent) or parent
            msg = f"[Path Hint] File does not exist: `{raw_path}`."
            if best:
                msg += f" Closest in `{p_disp}/`: {', '.join(best)}."
            else:
                msg += f" `{p_disp}/` has no matching entries."
            if gp_hit:
                msg += f" Found `{target_name}` in parent dir: `{gp_hit}`."
            return msg

        if gp and os.path.isdir(gp):
            gp_entries = []
            with os.scandir(gp) as it:
                for idx, entry in enumerate(it):
                    if idx >= 60:
                        break
                    if entry.name in IGNORED_HINT_NAMES:
                        continue
                    try:
                        disp = entry.name + ("/" if entry.is_dir() else "")
                    except Exception:
                        disp = entry.name
                    gp_entries.append((-_score_filename(entry.name, os.path.basename(parent)), disp.lower(), disp))
            gp_entries.sort()
            gp_best = [item[2] for item in gp_entries[:4]]
            msg = f"[Path Hint] Parent directory does not exist: `{parent}`."
            if gp_hit:
                msg += f" Found `{target_name}` at `{gp_hit}`."
            elif gp_best:
                msg += f" Closest in `{gp}/`: {', '.join(gp_best)}."
            return msg

        return f"[Path Hint] File and parent directory do not exist: `{raw_path}`."
    except Exception:
        return f"[Path Hint] File does not exist: `{raw_path}`."


def _maybe_hybrid_b_clamp(p_str, req_s, req_e, cur_ctx, st_size):
    """C-089 L1: Hybrid B AST-snapped UTF-8 byte-budget clamp (+ JSONL <=40L).
    Returns (new_start, new_end) or None if disabled/unavailable/unneeded."""
    if os.environ.get("WM_HYBRID_B_OFF") == "1" or st_size <= 0 or st_size > 1_048_576:
        return None
    try:
        candidates = [
            os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "bin"),
            os.path.expanduser("~/.local/bin"),
        ]
        for cdir in candidates:
            if os.path.isdir(cdir) and cdir not in sys.path:
                sys.path.insert(0, cdir)
        import wm_hybrid_b_clamp_replay as _hb  # type: ignore

        with open(p_str, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
        lines = text.splitlines(keepends=True)
        if not lines:
            return None
        fclass = _hb.classify_file(p_str)
        blocks = []
        if fclass == "source_code" and p_str.endswith(".py") and len(text) <= 262_144:
            blocks = _hb._find_python_blocks(text)
        elif fclass in ("source_code", "doc"):
            blocks = _hb._find_heuristic_blocks(lines)
        res = _hb.clamp_hybrid_b(
            lines=lines,
            req_start=max(1, int(req_s)),
            req_end=max(1, int(req_e)),
            file_path=p_str,
            ctx_tokens=int(cur_ctx or 0),
            blocks=blocks,
        )
        if res.start_line >= 1 and res.end_line >= res.start_line:
            return res.start_line, res.end_line
    except Exception:
        return None
    return None


def handle_read_file(args, payload):
    raw_path = args.get("Path") or args.get("path") or ""
    if not raw_path:
        return {"decision": "allow"}
    low = str(raw_path).lower()
    transcript = payload.get("transcriptPath") or ""
    cur_ctx = 0

    # C1: Multimodal >=150k cache-cliff guard + C1b CUA screenshot-loop guard (must precede disk checks)
    if low.endswith(MEDIA_EXTS):
        cur_ctx = latest_ctx_tokens(transcript)
        if cur_ctx >= 150_000:
            return {
                "decision": "force_ask",
                "reason": (
                    f"[Multimodal Cache Guard] Session context is ~{cur_ctx // 1000}k tokens. "
                    "Loading media inline invalidates Gemini 4 prompt cache (3-7x TTFT spike). "
                    "Prefer delegating visual inspection to a read-only subagent, or approve to load inline."
                ),
            }
        conv_id_media = str(payload.get("conversationId") or "")
        step_idx_media = int(payload.get("stepIdx") or 0)
        if conv_id_media and os.environ.get("WM_MEDIA_LOOP_GUARD_OFF") != "1":
            prior_media = track_and_check_media_loop(conv_id_media, raw_path, step_idx_media)
            if prior_media >= 2:
                return {
                    "decision": "force_ask",
                    "reason": (
                        f"[Multimodal Loop Guard] {prior_media + 1} inline media reads in this conversation "
                        f"(~{cur_ctx // 1000}k ctx). Repeated main-context screenshots cause multi-minute stalls "
                        "and cache bloat. Prefer delegating to a flash_lite vision subagent + cua-vision-prep.mjs "
                        "grid overlay, or approve to load inline."
                    ),
                }
        return {"decision": "allow"}

    # Skip internal spill outputs and binary files
    if "/.system_generated/" in str(raw_path) or low.endswith(BINARY_EXTS):
        return {"decision": "allow"}

    p_raw = os.path.expanduser(str(raw_path).strip())
    if not os.path.isabs(p_raw):
        cwd = str(payload.get("cwd") or "").strip()
        if cwd and os.path.isdir(cwd):
            p_str = os.path.normpath(os.path.join(cwd, p_raw))
        elif os.path.exists(p_raw):
            p_str = os.path.abspath(p_raw)
        else:
            return {"decision": "allow"}
    else:
        p_str = os.path.normpath(p_raw)

    if not os.path.isfile(p_str):
        if os.environ.get("WM_READ_HINT_OFF") == "1":
            return {"decision": "allow"}
        return {"decision": "deny", "reason": _missing_path_hint(p_str, str(raw_path))}

    try:
        st = os.stat(p_str)
        abs_p = os.path.realpath(p_str)
    except Exception:
        return {"decision": "allow"}

    s_line = args.get("StartLine")
    e_line = args.get("EndLine")
    b_off = args.get("ByteOffset")
    overwrite = {}
    conv_id = str(payload.get("conversationId") or "")
    step_idx = int(payload.get("stepIdx") or 0)
    s_int = _to_int(s_line)
    e_int = _to_int(e_line)

    # C2: Self-heal inverted/invalid line ranges + auto-clamp unbounded/wide-span/wide-line reads
    if b_off is None and os.environ.get("WM_READ_CLAMP_OFF") != "1":
        if s_int is not None and s_int < 1:
            s_int = 1
            s_line = 1
            overwrite["StartLine"] = 1
        inverted = s_int is not None and e_int is not None and e_int < s_int
        span = (e_int - s_int + 1) if (s_int is not None and e_int is not None and not inverted) else None
        wide_lines = (inverted or span is None or span > 50) and is_wide_line_file(p_str, st.st_size)

        already_compact = (not inverted) and (span is not None) and span <= (50 if wide_lines else 80)
        if not already_compact:
            cur_ctx = latest_ctx_tokens(transcript)
            if cur_ctx == 0:
                _, cur_ctx, _, _ = _resolve_lakshmi_context(payload)
            if cur_ctx >= 200_000:
                max_span, clamp_trigger = 80, 80
            elif cur_ctx >= 160_000:
                max_span, clamp_trigger = 100, 150
            elif cur_ctx >= 120_000:
                max_span, clamp_trigger = 150, 200
            else:
                max_span, clamp_trigger = 200, 250
            if wide_lines:
                max_span = min(max_span, 50)
                clamp_trigger = min(clamp_trigger, 60)
            is_large_file = wide_lines or file_exceeds_lines(p_str, threshold=clamp_trigger, sz=st.st_size)
            if is_large_file and conv_id and step_idx > 0:
                if track_and_check_burst(conv_id, abs_p, step_idx):
                    max_span = min(max_span, 120 if not wide_lines else 50)

            if inverted:
                if 1 <= e_int <= 250:
                    # EndLine passed as line count -> compute inclusive EndLine
                    e_int = s_int + min(e_int, max_span) - 1
                    e_line = e_int
                    overwrite["EndLine"] = e_int
                elif e_int > 250:
                    # Swapped (StartLine, EndLine) -> flip and bound to max_span
                    new_s = e_int
                    new_e = min(s_int, new_s + max_span - 1)
                    s_int, e_int = new_s, new_e
                    s_line, e_line = new_s, new_e
                    overwrite["StartLine"] = new_s
                    overwrite["EndLine"] = new_e
                else:
                    e_int = s_int + max_span - 1
                    e_line = e_int
                    overwrite["EndLine"] = e_int
            elif s_int is None and e_int is None:
                if is_large_file:
                    s_line = 1
                    e_line = max_span
                    overwrite["StartLine"] = 1
                    overwrite["EndLine"] = max_span
            elif s_int is not None and e_int is None:
                if is_large_file:
                    e_line = s_int + max_span - 1
                    overwrite["EndLine"] = e_line
            elif s_int is not None and e_int is not None:
                if (e_int - s_int + 1) > clamp_trigger:
                    e_line = s_int + max_span - 1
                    overwrite["EndLine"] = e_line
            elif s_int is None and e_int is not None:
                if e_int < 1:
                    s_int = 1
                    s_line = 1
                    e_int = max_span
                    e_line = e_int
                    overwrite["StartLine"] = 1
                    overwrite["EndLine"] = e_int
                elif is_large_file and e_int > clamp_trigger:
                    s_line = 1
                    e_line = max_span
                    overwrite["StartLine"] = 1
                    overwrite["EndLine"] = max_span
        # C-089 L1: Hybrid B AST-snapped UTF-8 byte-budget clamp (+ hard JSONL <=40L)
        if not inverted and overwrite.get("EndLine") is not None:
            _hb_s = s_int if s_int is not None else 1
            _hb_e = _to_int(e_line) if e_line is not None else _hb_s
            _hb_pair = _maybe_hybrid_b_clamp(p_str, _hb_s, _hb_e, cur_ctx, st.st_size)
            if _hb_pair is not None:
                _ns, _ne = _hb_pair
                if _ne >= _ns:
                    s_int, e_int = _ns, _ne
                    s_line, e_line = _ns, _ne
                    overwrite["StartLine"] = _ns
                    overwrite["EndLine"] = _ne

        # Post-clamp range invariant: never permit StartLine < 1 or EndLine < StartLine
        if s_int is not None and s_int < 1:
            s_int = 1
            s_line = 1
            overwrite["StartLine"] = 1
        if s_int is not None and e_int is not None and e_int < s_int:
            e_int = s_int + 199
            e_line = e_int
            overwrite["EndLine"] = e_int

    # C3: Exact unchanged duplicate-slice dedup
    if conv_id and step_idx > 0:
        cur_ctx = cur_ctx or latest_ctx_tokens(transcript)
        dedup_reason = check_and_record_read_dedup(
            conv_id, abs_p, s_line, e_line, step_idx, cur_ctx, st.st_mtime_ns, st.st_size
        )
        if dedup_reason:
            return {"decision": "deny", "reason": dedup_reason}

    if overwrite:
        return {"decision": "allow", "overwrite": overwrite}
    return {"decision": "allow"}


def handle_whitemagic_mcp(tool_name, args):
    tl = str(tool_name or "").strip().lower()
    base_write = None
    if tl in _WHITEMAGIC_WRITE_TOOLS:
        base_write = tl
    elif tl.startswith("mcp_whitemagic_"):
        for wt in _WHITEMAGIC_WRITE_TOOLS:
            if tl == f"mcp_whitemagic_{wt}" or tl.endswith(f"_{wt}"):
                base_write = wt
                break
    if base_write and os.environ.get("WM_ALLOW_RO_MCP_MUTATION") != "1" and _is_whitemagic_mcp_readonly():
        return {
            "decision": "deny",
            "reason": (
                f"[MCP Precondition Guard] Blocked `{tool_name}`: local `whitemagic` MCP server "
                "runs in read-only mode (mutations refused). Use `wm3` CLI "
                "(`wm3 --store ~/.local/share/whitemagic/gen3 ...`) or `wm-handoff --flush-wm3` instead "
                "(override: WM_ALLOW_RO_MCP_MUTATION=1)."
            ),
        }
    if tool_name in ("mcp_whitemagic_session_continuity", "mcp_whitemagic_whitemagic_gen3_session_continuity"):
        tb = args.get("token_budget")
        if tb is None or (isinstance(tb, (int, float)) and tb > 2000):
            return {"decision": "allow", "overwrite": {"token_budget": 1200}}
    elif tool_name == "mcp_whitemagic_memory_recall":
        ow = {}
        lim = args.get("limit")
        if lim is None or (isinstance(lim, (int, float)) and lim > 6):
            ow["limit"] = 5
        mcb = args.get("max_content_bytes")
        if mcb is None or (isinstance(mcb, (int, float)) and mcb > 1200):
            ow["max_content_bytes"] = 900
        if ow:
            return {"decision": "allow", "overwrite": ow}
    elif tool_name == "mcp_whitemagic_whitemagic_gen3_memory_recall":
        lim = args.get("limit")
        if lim is None or (isinstance(lim, (int, float)) and lim > 6):
            return {"decision": "allow", "overwrite": {"limit": 5}}
    elif tool_name == "mcp_wm-research-engine_research_hunt":
        lim = args.get("limit")
        if isinstance(lim, (int, float)) and lim > 8:
            return {"decision": "allow", "overwrite": {"limit": 8}}
    elif tool_name == "mcp_firecrawl_firecrawl_scrape":
        if args.get("markdown_only") is None and args.get("format") is None:
            return {"decision": "allow", "overwrite": {"markdown_only": True}}
    return {"decision": "allow"}


def handle_manage_task(args, payload):
    """Anti-poll guard: deny >=3 consecutive manage_task(status) polls on the same TaskId within 12 steps."""
    if os.environ.get("WM_POLL_GUARD_OFF") == "1":
        return {"decision": "allow"}
    action = str(args.get("Action") or "").strip().lower()
    task_id = str(args.get("TaskId") or "").strip()
    conv_id = str(payload.get("conversationId") or "")
    step_idx = int(payload.get("stepIdx") or 0)
    if action != "status" or not task_id or not conv_id:
        return {"decision": "allow"}
    try:
        state_dir = _state_dir()
        os.makedirs(state_dir, exist_ok=True)
        pf = os.path.join(state_dir, f"poll_{_san_conv_id(conv_id)}.json")
        state = {}
        if os.path.isfile(pf):
            try:
                with open(pf, "r", encoding="utf-8") as fh:
                    state = json.loads(fh.read())
            except Exception:
                state = {}
        entry = state.get(task_id) or {"count": 0, "last_step": -999}
        prev_step = int(entry.get("last_step", -999))
        cnt = int(entry.get("count", 0))
        if step_idx > 0 and (step_idx - prev_step) <= 12 and step_idx > prev_step:
            cnt += 1
        else:
            cnt = 1
        state[task_id] = {"count": cnt, "last_step": step_idx}
        if len(state) > 32:
            items = sorted(state.items(), key=lambda kv: kv[1].get("last_step", 0))[-24:]
            state = dict(items)
        _write_json_atomic(pf, state)
        if cnt >= 3:
            return {
                "decision": "deny",
                "reason": (
                    f"[Anti-Poll Guard] Checked status of {task_id} {cnt} times within 12 steps. "
                    "Stop polling in a loop — end your turn or do other work; background tasks notify you automatically on completion."
                ),
            }
    except Exception:
        pass
    return {"decision": "allow"}


def handle_schedule(args, payload):
    """Anti-poll guard for schedule(): block cache-evicting timers (>=120s) or repeated polls at >=50k ctx."""
    if os.environ.get("WM_SCHEDULE_POLL_GUARD_OFF") == "1" or os.environ.get("WM_POLL_GUARD_OFF") == "1":
        return {"decision": "allow"}
    dur_secs = _to_int(args.get("DurationSeconds")) or 0
    cron_expr = str(args.get("CronExpression") or "").strip()
    raw_daemon = args.get("IsDaemon")
    is_daemon = (raw_daemon is True) or (str(raw_daemon or "").strip().lower() == "true")
    # Legitimate standing user automations (IsDaemon=true cron jobs) are never polling loops.
    if is_daemon and cron_expr:
        return {"decision": "allow"}
    timer_cond = str(args.get("TimerCondition") or "").strip()
    if timer_cond and timer_cond.lower() != "never" and not cron_expr and 0 < dur_secs < 120:
        return {"decision": "allow"}

    conv_id = str(payload.get("conversationId") or payload.get("session_id") or "")
    step_idx = int(payload.get("stepIdx") or 0)
    _, cur_ctx, _, _ = _resolve_lakshmi_context(payload)
    if cur_ctx == 0:
        cur_ctx = latest_ctx_tokens(str(payload.get("transcriptPath") or ""))

    import time

    cnt = 1
    now_ts = int(time.time())
    if conv_id:
        try:
            state_dir = _state_dir()
            os.makedirs(state_dir, exist_ok=True)
            sf = os.path.join(state_dir, f"schedule_poll_{_san_conv_id(conv_id)}.json")
            st = {}
            if os.path.isfile(sf):
                try:
                    with open(sf, "r", encoding="utf-8") as fh:
                        st = json.loads(fh.read() or "{}")
                except Exception:
                    st = {}
            prev_cnt = int(st.get("count") or 0)
            prev_step = int(st.get("last_step", -999))
            prev_ts = int(st.get("last_ts") or 0)
            step_near = step_idx > 0 and step_idx > prev_step and (step_idx - prev_step) <= 40
            wall_near = prev_ts > 0 and (now_ts - prev_ts) <= 1800 and (step_idx == 0 or step_idx != prev_step)
            if prev_cnt > 0 and (step_near or wall_near):
                cnt = prev_cnt + 1
            _write_json_atomic(sf, {"count": cnt, "last_step": step_idx, "last_ts": now_ts})
        except Exception:
            pass

    is_long_or_cron = (dur_secs >= 120) or (bool(cron_expr) and not is_daemon)
    spec = f"DurationSeconds={dur_secs}s" if dur_secs > 0 else (f"CronExpression={cron_expr}" if cron_expr else "schedule()")
    ctx_k = cur_ctx // 1000
    waiter_hint = (
        'Replace timer polling with a bash background completion waiter: '
        '`run_command("while kill -0 <PID> 2>/dev/null; do sleep 15; done; tail -n 40 <log>", '
        'WaitMsBeforeAsync=500, NotificationTimeoutSeconds=1800)` so you wake ONCE on completion '
        'with 0 polling turns. (Opt-out: WM_SCHEDULE_POLL_GUARD_OFF=1)'
    )
    if cur_ctx >= 50_000 and is_long_or_cron:
        return {
            "decision": "deny",
            "reason": (
                f"[Schedule Anti-Poll Guard] Blocked schedule({spec}) at {ctx_k}k ctx "
                f"(>=120s timers / non-daemon crons evict the 180s KV cache and force full uncached re-prefill). "
                f"{waiter_hint}"
            ),
        }
    if cur_ctx >= 50_000 and cnt >= 2:
        return {
            "decision": "deny",
            "reason": (
                f"[Schedule Anti-Poll Guard] Blocked repeated schedule() poll #{cnt} ({spec}) at {ctx_k}k ctx. "
                f"{waiter_hint}"
            ),
        }
    if cnt >= 3 and is_long_or_cron:
        return {
            "decision": "deny",
            "reason": (
                f"[Schedule Anti-Poll Guard] Blocked repeated schedule() poll #{cnt} ({spec} >= 120s). "
                f"{waiter_hint}"
            ),
        }
    return {"decision": "allow"}


SAFE_ENV_SUFFIXES = {"example", "sample", "template", "dist", "schema"}


def check_env_write_guard(tool_name, args):
    """Require explicit confirmation when writing/editing .env secret files (portable replacement for relative deny rules)."""
    if tool_name not in ("write_file", "edit_file") and not tool_name.endswith("_apply_edits"):
        return None
    paths = []
    if tool_name in ("write_file", "edit_file"):
        p = args.get("Path") or args.get("path") or ""
        if p:
            paths.append(str(p))
    else:
        edits = args.get("edits")
        if isinstance(edits, str):
            try:
                edits = json.loads(edits)
            except Exception:
                edits = []
        if isinstance(edits, list):
            for item in edits:
                if isinstance(item, dict) and item.get("path"):
                    paths.append(str(item["path"]))
    if not paths:
        return None
    env_re = _get_env_re()
    for raw_p in paths:
        base = os.path.basename(raw_p.strip())
        m = env_re.match(base)
        if m and (m.group(1) or "").lower() not in SAFE_ENV_SUFFIXES:
            return {
                "decision": "force_ask",
                "reason": (
                    f"[Env-Write Guard] Modifying secrets file `{base}` requires explicit user confirmation."
                ),
            }
    return None


_FENCED_WRITE_TOOLS = frozenset(
    (
        "write_file",
        "edit_file",
        "apply_edits",
        "write_to_file",
        "replace_file_content",
        "multi_replace_file_content",
        "Write",
        "Edit",
        "StrReplace",
    )
)


def _split_scope_entries(raw):
    entries = []
    for part in str(raw).replace(":", ",").split(","):
        part = part.strip()
        if part:
            entries.append(part)
    return entries


def _resolve_glob_pattern(ent: str, base_cwd: str) -> str:
    import posixpath

    norm_ent = posixpath.normpath(ent)
    parts = norm_ent.split("/")
    prefix_parts = []
    rest_parts = []
    hit_glob = False
    for part in parts:
        if not hit_glob and not any(ch in part for ch in ("*", "?", "[")):
            prefix_parts.append(part)
        else:
            hit_glob = True
            rest_parts.append(part)
    prefix = "/".join(prefix_parts) or ("/" if norm_ent.startswith("/") else "")
    if prefix:
        resolved_prefix = os.path.realpath(prefix if os.path.isabs(prefix) else os.path.join(base_cwd, prefix))
    else:
        resolved_prefix = base_cwd
    if not rest_parts:
        return resolved_prefix
    return os.path.join(resolved_prefix, *rest_parts).replace("\\", "/")


def _path_in_lease(path, entries, cwd=None):
    import fnmatch
    import posixpath

    norm = str(path or "").replace("\\", "/").strip()
    if not norm:
        return False
    try:
        base_cwd = os.path.realpath(str(cwd or "").strip() or os.getcwd())
        abs_target = os.path.realpath(norm if os.path.isabs(norm) else os.path.join(base_cwd, norm))
    except Exception:
        return False

    base_root = base_cwd.rstrip("/")
    for entry in entries:
        ent = str(entry).replace("\\", "/").strip()
        if not ent:
            continue
        has_glob = any(ch in ent for ch in ("*", "?", "["))
        try:
            if has_glob:
                norm_ent = posixpath.normpath(ent)
                if os.path.isabs(norm_ent):
                    abs_pat = _resolve_glob_pattern(norm_ent, base_cwd)
                    if fnmatch.fnmatch(abs_target, abs_pat):
                        return True
                else:
                    if not (abs_target == base_cwd or abs_target.startswith(base_root + "/")):
                        continue
                    rel_target = os.path.relpath(abs_target, base_cwd).replace("\\", "/")
                    if "/" in norm_ent:
                        if fnmatch.fnmatch(rel_target, norm_ent):
                            return True
                    elif fnmatch.fnmatch(os.path.basename(abs_target), norm_ent):
                        return True
            else:
                norm_ent = posixpath.normpath(ent)
                abs_ent = os.path.realpath(
                    norm_ent if os.path.isabs(norm_ent) else os.path.join(base_cwd, norm_ent)
                )
                if abs_ent == "/":
                    return True
                if abs_target == abs_ent or abs_target.startswith(abs_ent + "/"):
                    return True
        except Exception:
            continue
    return False


def _collect_mutation_paths(tool_name, args):
    paths = []
    if not isinstance(args, dict):
        return paths
    seen = set()

    def _add(val):
        s = str(val or "").strip()
        if s and s not in seen:
            seen.add(s)
            paths.append(s)

    for k in ("Path", "path", "TargetFile", "file_path", "target_file"):
        if args.get(k):
            _add(args.get(k))

    if tool_name == "apply_edits" or str(tool_name).endswith("_apply_edits") or tool_name == "multi_replace_file_content":
        for list_key in ("edits", "ReplacementChunks"):
            edits = args.get(list_key)
            if isinstance(edits, str):
                try:
                    edits = json.loads(edits)
                except Exception:
                    edits = []
            if isinstance(edits, list):
                for item in edits:
                    if isinstance(item, dict):
                        for k in ("path", "Path", "file_path", "TargetFile", "target_file"):
                            if item.get(k):
                                _add(item.get(k))
    return paths


def _is_reversible_draft_path(raw_path: str) -> bool:
    """Return True for .md/.json drafts under SharedWorkspace/drafts/, antigravity/brain/*/scratch/, or .gemini/antigravity/scratch/."""
    import re

    norm = str(raw_path or "").replace("\\", "/").strip()
    if not norm:
        return False
    low = norm.lower()
    if not (low.endswith(".md") or low.endswith(".json")):
        return False
    if "/sharedworkspace/drafts/" in low or low.startswith("sharedworkspace/drafts/"):
        return True
    if "/.gemini/antigravity/scratch/" in low or low.startswith(".gemini/antigravity/scratch/"):
        return True
    return bool(re.search(r"(?:^|/)antigravity/brain/[^/]+/scratch/", low))


def check_large_write_guard(tool_name, args):
    """force_ask when an inline write_file payload exceeds the byte cap (15 KB code/config, 64 KB reversible drafts or opted-out markdown RFCs)."""
    if tool_name != "write_file" or os.environ.get("WM_ALLOW_LARGE_WRITE") == "1":
        return None
    try:
        nbytes = len(str(args.get("Content") or args.get("content") or "").encode("utf-8"))
        target_path = str(
            args.get("Path") or args.get("path") or args.get("TargetFile") or args.get("file_path") or args.get("target_file") or ""
        )
        is_draft = _is_reversible_draft_path(target_path)
        is_md = target_path.strip().lower().endswith(".md")
        md_opt_out = is_md and (
            os.environ.get("WM_ALLOW_LARGE_MARKDOWN") == "1"
            or os.environ.get("WM_ALLOW_RFC_WRITE") == "1"
        )
        env_cap = os.environ.get("WM_MAX_WRITE_BYTES", "").strip()
        if env_cap:
            max_bytes = int(env_cap)
        else:
            max_bytes = 65536 if (is_draft or md_opt_out) else 15360
    except Exception:
        return None
    if nbytes > max_bytes:
        cap_kb = max_bytes // 1024
        if is_draft:
            kind = "reversible .md/.json draft"
        elif md_opt_out:
            kind = "markdown RFC (opt-out)"
        else:
            kind = "code/config"
        opt_hint = " (or set WM_ALLOW_LARGE_MARKDOWN=1 for markdown RFCs)" if (is_md and not is_draft and not md_opt_out) else ""
        return {
            "decision": "force_ask",
            "reason": (
                f"[Large Write Guard] Inline write_file payload is {nbytes / 1024:.1f} KB (>{cap_kb} KB cap for {kind}), "
                f"causing context spills. Script-first fix: write via a short python3/cat heredoc in run_command "
                f"(e.g. `cat <<'EOF' > <path>` or `python3 -c \"from pathlib import Path; Path(...).write_text(...)\"`){opt_hint}, "
                "or confirm to write inline."
            ),
        }
    return None


def _parse_symbol_leases(raw: str) -> dict:
    """Parse WM_SWARM_ALLOWED_SYMBOLS ('file::[sym1,sym2];...') into {norm_file: [sym, ...]}."""
    text = str(raw or "").strip()
    if not text:
        return {}
    entries = []
    buf = []
    depth = 0
    for ch in text:
        if ch == "[":
            depth += 1
            buf.append(ch)
        elif ch == "]":
            depth -= 1
            if depth < 0:
                raise ValueError("unmatched ']' in WM_SWARM_ALLOWED_SYMBOLS")
            buf.append(ch)
        elif ch in (";", ",") and depth == 0:
            tok = "".join(buf).strip()
            if tok:
                entries.append(tok)
            buf = []
        else:
            buf.append(ch)
    if depth != 0:
        raise ValueError("unclosed '[' in WM_SWARM_ALLOWED_SYMBOLS")
    tok = "".join(buf).strip()
    if tok:
        entries.append(tok)

    out = {}
    for entry in entries:
        if "::" not in entry:
            raise ValueError(f"symbol lease entry missing '::': {entry}")
        file_part, sym_part = entry.split("::", 1)
        norm_file = file_part.strip().replace("\\", "/")
        while norm_file.startswith("./"):
            norm_file = norm_file[2:]
        if not norm_file:
            raise ValueError(f"empty file in symbol lease: {entry}")
        sym_text = sym_part.strip()
        if sym_text.startswith("[") or sym_text.endswith("]"):
            if not (sym_text.startswith("[") and sym_text.endswith("]")):
                raise ValueError(f"malformed brackets in symbol lease: {entry}")
            sym_text = sym_text[1:-1]
        syms = [s.strip() for s in sym_text.split(",") if s.strip()]
        if not syms:
            raise ValueError(f"no symbols in symbol lease: {entry}")
        bucket = out.setdefault(norm_file, [])
        for s in syms:
            if s not in bucket:
                bucket.append(s)
    return out


def _norm_lease_path(raw_path: str, base_cwd: str) -> str:
    p = str(raw_path or "").replace("\\", "/").strip()
    if not p:
        return ""
    return os.path.realpath(p if os.path.isabs(p) else os.path.join(base_cwd, p))


def _load_env_symbol_spans(base_cwd: str) -> dict:
    raw = os.environ.get("WM_SWARM_SYMBOL_SPANS") or ""
    if not raw.strip():
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        return {}
    out = {}
    for fkey, val in parsed.items():
        abs_f = _norm_lease_path(str(fkey), base_cwd)
        if not abs_f:
            continue
        sym_dict = out.setdefault(abs_f, {})
        if isinstance(val, dict):
            for sym, spans in val.items():
                if isinstance(spans, list) and len(spans) == 2 and all(isinstance(x, int) for x in spans):
                    sym_dict[str(sym)] = [(spans[0], spans[1])]
                elif isinstance(spans, list):
                    pairs = [
                        (int(p[0]), int(p[1]))
                        for p in spans
                        if isinstance(p, (list, tuple)) and len(p) == 2
                    ]
                    if pairs:
                        sym_dict[str(sym)] = pairs
        elif isinstance(val, list):
            pairs = [
                (int(p[0]), int(p[1]))
                for p in val
                if isinstance(p, (list, tuple)) and len(p) == 2
            ]
            if pairs:
                sym_dict["*"] = pairs
    return out


def _resolve_symbol_spans_for_file(sym_file: str, syms: list, base_cwd: str, env_spans: dict) -> list:
    import re
    import shutil
    import subprocess

    abs_target = _norm_lease_path(sym_file, base_cwd)
    cached_for_file = env_spans.get(abs_target) or {}
    if "*" in cached_for_file and cached_for_file["*"]:
        return list(cached_for_file["*"])

    all_spans = []
    missing_syms = []
    for sym in syms:
        if sym in cached_for_file and cached_for_file[sym]:
            all_spans.extend(cached_for_file[sym])
        else:
            missing_syms.append(sym)

    if not missing_syms:
        return all_spans

    tool = shutil.which("wm-codegraph")
    if not tool:
        cand = os.path.join(os.path.expanduser("~"), ".local", "bin", "wm-codegraph")
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            tool = cand
    if not tool:
        raise RuntimeError("wm-codegraph not found; cannot resolve WM_SWARM_ALLOWED_SYMBOLS")

    def_re = re.compile(r"^\s*-\s+\[[^\]]+\]\s+`([^`]+)`\s+@\s+`([^`]+):L(\d+)-L(\d+)`")
    for sym in missing_syms:
        proc = subprocess.run(
            [tool, "defs", sym, "--root", base_cwd],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"wm-codegraph defs failed for '{sym}' (exit {proc.returncode})")
        matched = []
        for line in (proc.stdout or "").splitlines():
            m = def_re.match(line)
            if not m:
                continue
            def_sym, def_file, s_str, e_str = m.groups()
            if def_sym == sym and _norm_lease_path(def_file, base_cwd) == abs_target:
                s_line, e_line = int(s_str), int(e_str)
                if s_line <= e_line:
                    matched.append((s_line, e_line))
        if not matched:
            raise RuntimeError(f"unresolved symbol '{sym}' in '{sym_file}'")
        all_spans.extend(matched)
    return all_spans


def _extract_hunk_line_bounds(hunk: dict):
    s_raw = None
    e_raw = None
    for k in ("startLine", "StartLine", "start_line"):
        if k in hunk and hunk[k] is not None:
            s_raw = hunk[k]
            break
    for k in ("endLine", "EndLine", "end_line"):
        if k in hunk and hunk[k] is not None:
            e_raw = hunk[k]
            break
    if s_raw is None or e_raw is None:
        return None
    if isinstance(s_raw, bool) or isinstance(e_raw, bool):
        return None
    try:
        s_val = int(s_raw)
        e_val = int(e_raw)
    except (TypeError, ValueError):
        return None
    if s_val < 1 or e_val < s_val:
        return None
    return (s_val, e_val)


def _collect_symbol_hunks(effective_tool: str, effective_args: dict) -> list:
    """Return [(raw_path, hunk_dict), ...] for edit/write tool calls."""
    if effective_tool == "apply_edits" or effective_tool.endswith("_apply_edits"):
        raw_edits = effective_args.get("edits")
        if isinstance(raw_edits, str):
            raw_edits = json.loads(raw_edits)
        if not isinstance(raw_edits, list) or not raw_edits:
            return []
        out = []
        for item in raw_edits:
            if isinstance(item, dict):
                raw_p = next(
                    (
                        str(item.get(k) or "").strip()
                        for k in ("path", "Path", "file_path", "TargetFile", "target_file")
                        if item.get(k)
                    ),
                    "",
                )
                out.append((raw_p, item))
        return out

    top_path = next(
        (
            str(effective_args.get(k) or "").strip()
            for k in ("Path", "path", "TargetFile", "file_path", "target_file")
            if effective_args.get(k)
        ),
        "",
    )
    if effective_tool == "multi_replace_file_content":
        chunks = effective_args.get("ReplacementChunks")
        if isinstance(chunks, str):
            chunks = json.loads(chunks)
        if not isinstance(chunks, list) or not chunks:
            return [(top_path, {})]
        return [(top_path, c if isinstance(c, dict) else {}) for c in chunks]

    return [(top_path, effective_args)]


def check_edict_lease_guard(tool_name, args, payload=None):
    """Fail-closed GAS path & AST symbol fencing when WM_SWARM_* env vars are set."""
    allowed_raw = os.environ.get("WM_SWARM_ALLOWED_PATHS") or ""
    lane_raw = os.environ.get("WM_SWARM_LANE") or ""
    allowed_syms_raw = os.environ.get("WM_SWARM_ALLOWED_SYMBOLS") or ""
    if not str(allowed_raw).strip() and not str(lane_raw).strip() and not str(allowed_syms_raw).strip():
        return None

    effective_tool = str(tool_name or "")
    effective_args = args
    if effective_tool == "call_mcp_tool" and isinstance(args, dict):
        sub = _unquote_mcp_str(
            args.get("ToolName") if "ToolName" in args else (args.get("toolName") or args.get("tool_name") or "")
        )
        if sub not in _FENCED_WRITE_TOOLS and not sub.endswith("_apply_edits"):
            return None
        raw_sub_args = args.get("Arguments") if "Arguments" in args else args.get("arguments")
        if isinstance(raw_sub_args, str):
            try:
                raw_sub_args = json.loads(raw_sub_args)
            except Exception:
                return {
                    "decision": "deny",
                    "reason": "[Edict Lease Guard] Malformed `Arguments` on fenced write/edit tool call (fail-closed).",
                }
        effective_tool = sub
        effective_args = raw_sub_args if isinstance(raw_sub_args, dict) else {}

    if effective_tool not in _FENCED_WRITE_TOOLS and not effective_tool.endswith("_apply_edits"):
        return None

    lane_tag = f"lane `{lane_raw.strip()}` " if str(lane_raw).strip() else "this lane's "
    try:
        sym_leases = _parse_symbol_leases(allowed_syms_raw) if str(allowed_syms_raw).strip() else {}
        entries = _split_scope_entries(allowed_raw)
        if not entries and sym_leases and not str(lane_raw).strip():
            entries = list(sym_leases.keys())
        if not entries:
            return {
                "decision": "deny",
                "reason": (
                    f"[Edict Lease Guard] Write/edit blocked (fail-closed): {lane_tag}has no WM_SWARM_ALLOWED_PATHS allowlist."
                ),
            }

        if not isinstance(effective_args, dict):
            return {
                "decision": "deny",
                "reason": f"[Edict Lease Guard] Missing arguments on {lane_tag}fenced write/edit call (fail-closed).",
            }

        if effective_tool == "apply_edits" or effective_tool.endswith("_apply_edits"):
            raw_edits = effective_args.get("edits")
            if isinstance(raw_edits, str):
                try:
                    raw_edits = json.loads(raw_edits)
                except Exception:
                    return {
                        "decision": "deny",
                        "reason": f"[Edict Lease Guard] Unparseable `edits` payload on {lane_tag}fenced apply_edits call (fail-closed).",
                    }
            if isinstance(raw_edits, list):
                for item in raw_edits:
                    if not isinstance(item, dict) or not any(
                        str(item.get(k) or "").strip()
                        for k in ("path", "Path", "file_path", "TargetFile", "target_file")
                    ):
                        return {
                            "decision": "deny",
                            "reason": f"[Edict Lease Guard] Missing target path in {lane_tag}apply_edits entry (fail-closed).",
                        }

        paths = _collect_mutation_paths(effective_tool, effective_args)
        if not paths:
            return {
                "decision": "deny",
                "reason": (
                    f"[Edict Lease Guard] Missing target path on `{effective_tool}` under {lane_tag}path fence (fail-closed)."
                ),
            }

        base_cwd = (
            effective_args.get("cwd")
            or (payload.get("cwd") if isinstance(payload, dict) else None)
            or os.getcwd()
        )
        for raw_p in paths:
            if not _path_in_lease(raw_p, entries, cwd=base_cwd):
                p = str(raw_p).replace("\\", "/").strip()
                return {
                    "decision": "deny",
                    "reason": (
                        f"[Edict Lease Guard] Target `{p}` is outside {lane_tag}claimed scope ({allowed_raw})."
                    ),
                }

        if sym_leases:
            abs_cwd = os.path.realpath(str(base_cwd or "").strip() or os.getcwd())
            sym_by_abs = {_norm_lease_path(f, abs_cwd): (f, syms) for f, syms in sym_leases.items()}
            env_spans = _load_env_symbol_spans(abs_cwd)
            resolved_cache = {}
            hunks = _collect_symbol_hunks(effective_tool, effective_args)
            for raw_p, hunk in hunks:
                abs_p = _norm_lease_path(raw_p, abs_cwd)
                if abs_p not in sym_by_abs:
                    continue
                sym_file, syms = sym_by_abs[abs_p]
                if abs_p not in resolved_cache:
                    try:
                        resolved_cache[abs_p] = _resolve_symbol_spans_for_file(
                            sym_file, syms, abs_cwd, env_spans
                        )
                    except Exception as exc:
                        return {
                            "decision": "deny",
                            "reason": f"[Edict Lease Guard] Symbol lease resolution failed for `{raw_p}` (fail-closed): {exc}",
                        }
                spans = resolved_cache[abs_p]
                bounds = _extract_hunk_line_bounds(hunk)
                if bounds is None:
                    return {
                        "decision": "deny",
                        "reason": (
                            f"[Edict Lease Guard] Missing or invalid line bounds (`startLine`/`endLine`) "
                            f"on `{effective_tool}` for symbol-leased `{raw_p}` (fail-closed)."
                        ),
                    }
                s_line, e_line = bounds
                if not any(sp_s <= s_line and e_line <= sp_e for sp_s, sp_e in spans):
                    span_txt = ", ".join(f"L{sp_s}-L{sp_e}" for sp_s, sp_e in spans)
                    return {
                        "decision": "deny",
                        "reason": (
                            f"[Edict Lease Guard] Edit L{s_line}-L{e_line} in `{raw_p}` is outside "
                            f"leased symbol spans ({span_txt}) for {lane_tag}(fail-closed)."
                        ),
                    }
    except Exception:
        return {
            "decision": "deny",
            "reason": "[Edict Lease Guard] Path-fencing evaluation error (fail-closed).",
        }
    return None


def _normalize_gas_tier(model_str: str) -> str:
    """Normalize a model or tier string into a canonical GAS-v2 tier label."""
    s = str(model_str or "").strip()
    low = s.lower()
    if not low or low == "inherit":
        return "inherit"
    if "tier3" in low or "neon" in low:
        return "tier3-neon"
    if "tier2-hydrogen" in low or "hydrogen" in low:
        return "tier2-hydrogen"
    if "tier2-grok" in low or "grok" in low or "cursor" in low:
        return "tier2-grok"
    if "tier1" in low or "local" in low or "qwen" in low or "ollama" in low:
        return "tier1-local"
    if "tier0" in low or "tricameral" in low or "huginn" in low:
        return "tier0-tricameral"
    return s


def _find_swarm_context(transcript_path: str):
    """Best-effort locate (brain_root, conv_dir, members_dict) from a transcriptPath."""
    if not transcript_path:
        return "", "", {}
    try:
        cur = os.path.dirname(os.path.abspath(transcript_path))
        for _ in range(5):
            if not cur or cur == os.path.dirname(cur):
                break
            cand = os.path.join(cur, ".system_generated", "swarm", "members.json")
            if os.path.isfile(cand):
                try:
                    with open(cand, "r", encoding="utf-8") as fh:
                        data = json.loads(fh.read())
                    members = data.get("members") if isinstance(data, dict) else {}
                    return os.path.dirname(cur), cur, (members if isinstance(members, dict) else {})
                except Exception:
                    return os.path.dirname(cur), cur, {}
            cur = os.path.dirname(cur)
    except Exception:
        pass
    return "", "", {}


def _latest_worker_metrics(transcript_path: str):
    """Best-effort tail read of worker transcript for (model, ctx_tok, cache_hit_pct)."""
    if not transcript_path or not os.path.isfile(transcript_path):
        return "", None, None
    try:
        sz = os.path.getsize(transcript_path)
        with open(transcript_path, "rb") as fh:
            if sz > 32768:
                fh.seek(sz - 32768)
            tail = fh.read().decode("utf-8", errors="replace")
        for line in reversed(tail.splitlines()):
            if '"PLANNER_RESPONSE"' not in line:
                continue
            try:
                row = json.loads(line)
            except Exception:
                continue
            if row.get("type") != "PLANNER_RESPONSE":
                continue
            inp = int(row.get("input_tokens") or 0)
            cac = int(row.get("cache_read_tokens") or 0)
            ctx = inp + cac
            model = str(row.get("model") or "").strip()
            if ctx > 0:
                hit_pct = round(100.0 * cac / ctx, 1)
                return model, ctx, hit_pct
            if model:
                return model, None, None
    except Exception:
        pass
    return "", None, None


def _append_swarm_gas_beacon(payload, args, model_arg, state="SPAWNED", extra=None):
    """Best-effort gas-beacon/1.0 event line. Never raises."""
    try:
        import time
        from datetime import datetime, timezone

        beacon_path = os.environ.get("WM_FLEET_BEACONS_PATH") or os.path.expanduser(
            "~/.local/share/whitemagic/fleet_beacons.jsonl"
        )
        now = time.time()
        model_val = str(model_arg or "").strip() or "inherit"
        state_val = str(state or "SPAWNED").strip().upper() or "SPAWNED"
        rec = {
            "schema": "gas-beacon/1.0",
            "ts": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
            "ts_epoch": int(now),
            "run_id": str(payload.get("conversationId") or "swarm"),
            "lane": str(args.get("name") or "worker"),
            "tier": _normalize_gas_tier(model_val),
            "model": model_val,
            "state": state_val,
            "status": state_val,
            "source": "swarm",
        }
        if isinstance(extra, dict):
            for k, v in extra.items():
                if v is not None:
                    rec[k] = v
        parent = os.path.dirname(beacon_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(beacon_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
    except Exception:
        pass


def _emit_kill_beacon(payload, args, transcript_path: str):
    """Best-effort DONE beacon on swarm(action='kill') with members.json & transcript enrichment."""
    try:
        worker_name = str(args.get("name") or "").strip()
        brain_root, _, members = _find_swarm_context(transcript_path)
        member = members.get(worker_name) if (worker_name and isinstance(members, dict)) else None
        model_val = ""
        worker_conv_id = ""
        if isinstance(member, dict):
            model_val = str(
                member.get("model") or member.get("applied_model") or member.get("desired_model") or ""
            ).strip()
            worker_conv_id = str(member.get("conversation_id") or "").strip()
        extra = {"reason": "killed"}
        if worker_conv_id and brain_root:
            for rel in (
                os.path.join(brain_root, worker_conv_id, ".system_generated", "logs", "transcript.jsonl"),
                os.path.join(brain_root, worker_conv_id, "transcript.jsonl"),
            ):
                if os.path.isfile(rel):
                    t_model, ctx_tok, hit_pct = _latest_worker_metrics(rel)
                    if not model_val and t_model:
                        model_val = t_model
                    if ctx_tok is not None:
                        extra["ctx_tok"] = ctx_tok
                    if hit_pct is not None:
                        extra["cache_hit_pct"] = hit_pct
                    break
        _append_swarm_gas_beacon(payload, args, model_val, state="DONE", extra=extra)
    except Exception:
        pass


_SESSION_START_MARKER = "The following system message was injected by a SessionStart hook:"
_WATERFALL_ROLLOVER_MARKER = "[Crystal Waterfall Self-Rollover"
_WATERFALL_ROLLOVER_MARKERS = (
    "[Crystal Waterfall Self-Rollover",
    "[Crystal Waterfall Resurrection",
)
_SANGHA_SPAWN_MARKERS = (
    "[Autonomous Worker Completion Invariant]",
    "[Headless Session — No Hub GUI Window]",
)
_SWARM_WORKER_MARKERS = (
    "[swarm]",
    "You are a swarm worker",
)


def _extract_parent_sender_id(text: str) -> str:
    if not text or "sender=" not in text:
        return ""
    import re
    m = re.search(
        r"\bsender=([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\b",
        text,
    )
    return m.group(1) if m else ""


def _infer_brain_root_from_transcript(transcript_path: str) -> str:
    norm = str(transcript_path or "").replace("\\", "/")
    marker = "/brain/"
    idx = norm.rfind(marker)
    if idx != -1:
        return norm[: idx + len("/brain")]
    home_brain = os.path.expanduser("~/.gemini/antigravity/brain")
    return home_brain if os.path.isdir(home_brain) else ""


def _find_parent_transcript(parent_id: str, transcript_path: str) -> str:
    pid = str(parent_id or "").strip()
    if not pid:
        return ""
    brain_root = _infer_brain_root_from_transcript(transcript_path)
    if not brain_root:
        return ""
    for rel in (
        os.path.join(brain_root, pid, ".system_generated", "logs", "transcript.jsonl"),
        os.path.join(brain_root, pid, "transcript.jsonl"),
    ):
        if os.path.isfile(rel):
            return rel
    return ""


def _inspect_transcript_headless(
    transcript_path: str,
    *,
    allow_ide_subagent: bool = False,
    parent_conv_id: str = "",
    depth: int = 0,
):
    """Distinguish headless/CLI/sangha/swarm transcripts from interactive IDE Hub sessions (and their browser subagents)."""
    if not transcript_path:
        return False, ""
    if "antigravity-cli" in str(transcript_path).replace("\\", "/"):
        return True, "surface=cli"

    try:
        st = os.stat(transcript_path)
        if (st.st_mode & 0o170000) != 0o100000 or st.st_size <= 0:
            return False, ""
        lines = []
        with open(transcript_path, "rb") as fh:
            for _ in range(4):
                raw = fh.readline(65536)
                if not raw:
                    break
                s = raw.decode("utf-8", errors="replace").strip()
                if s:
                    lines.append(s)
    except Exception:
        return False, ""

    saw_human_user_input = False
    saw_headless_spawn_input = False
    spawn_tag = ""
    saw_non_sessionstart_system = False
    sender_parent_id = str(parent_conv_id or "").strip()

    def _classify_text_markers(txt: str) -> str:
        for mk in _SWARM_WORKER_MARKERS:
            if mk in txt:
                return "swarm-worker"
        for mk in _WATERFALL_ROLLOVER_MARKERS:
            if mk in txt:
                return "waterfall-rollover"
        for mk in _SANGHA_SPAWN_MARKERS:
            if mk in txt:
                return "wm-sangha-dispatch"
        return ""

    for line in lines:
        mk_tag = _classify_text_markers(line)
        if mk_tag == "swarm-worker":
            return True, "swarm-worker"
        if mk_tag:
            saw_headless_spawn_input = True
            if not spawn_tag:
                spawn_tag = mk_tag

        obj = None
        if line.startswith("{"):
            try:
                obj = json.loads(line)
            except Exception:
                obj = None

        if isinstance(obj, dict):
            src = str(obj.get("source") or "").upper()
            typ = str(obj.get("type") or "").upper()
            content = str(obj.get("content") or "")
            c_tag = _classify_text_markers(content)
            if c_tag == "swarm-worker":
                return True, "swarm-worker"
            if c_tag:
                saw_headless_spawn_input = True
                if not spawn_tag:
                    spawn_tag = c_tag
            if typ == "USER_INPUT" or src == "USER_EXPLICIT":
                if c_tag:
                    saw_headless_spawn_input = True
                    if not spawn_tag:
                        spawn_tag = c_tag
                else:
                    saw_human_user_input = True
            elif src in ("SYSTEM", "SYSTEM_SDK") and typ == "SYSTEM_MESSAGE":
                if _SESSION_START_MARKER in content:
                    continue
                if not sender_parent_id:
                    sender_parent_id = _extract_parent_sender_id(content)
                saw_non_sessionstart_system = True
        else:
            if (
                '"type":"USER_INPUT"' in line
                or '"type": "USER_INPUT"' in line
                or '"source":"USER_EXPLICIT"' in line
                or '"source": "USER_EXPLICIT"' in line
            ):
                if mk_tag:
                    saw_headless_spawn_input = True
                    if not spawn_tag:
                        spawn_tag = mk_tag
                else:
                    saw_human_user_input = True
            elif (
                '"type":"SYSTEM_MESSAGE"' in line
                or '"type": "SYSTEM_MESSAGE"' in line
            ) and (
                '"source":"SYSTEM"' in line
                or '"source": "SYSTEM"' in line
                or '"source":"SYSTEM_SDK"' in line
                or '"source": "SYSTEM_SDK"' in line
            ):
                if _SESSION_START_MARKER not in line:
                    if not sender_parent_id:
                        sender_parent_id = _extract_parent_sender_id(line)
                    saw_non_sessionstart_system = True

    # If initial prompt was an agentapi rollover/sangha spawn or non-SessionStart system message,
    # check later lines for a genuine non-empty human Hub GUI follow-up / takeover turn.
    if (saw_headless_spawn_input or saw_non_sessionstart_system) and not saw_human_user_input:
        try:
            with open(transcript_path, "rb") as fh:
                for idx, raw in enumerate(fh):
                    if idx < len(lines):
                        continue
                    if idx >= 2000:
                        break
                    if b"USER_INPUT" not in raw and b"USER_EXPLICIT" not in raw:
                        continue
                    s = raw.decode("utf-8", errors="replace").strip()
                    if not s:
                        continue
                    content_txt = s
                    if s.startswith("{"):
                        try:
                            o = json.loads(s)
                            if isinstance(o, dict):
                                t_u = str(o.get("type") or "").upper()
                                s_u = str(o.get("source") or "").upper()
                                if t_u != "USER_INPUT" and s_u != "USER_EXPLICIT":
                                    continue
                                content_txt = str(o.get("content") or "")
                        except Exception:
                            pass
                    if content_txt.strip() and not _classify_text_markers(content_txt):
                        saw_human_user_input = True
                        break
        except Exception:
            pass

    if saw_headless_spawn_input and not saw_human_user_input:
        return True, spawn_tag or "wm-sangha-dispatch"

    if saw_human_user_input:
        return False, ""

    if allow_ide_subagent and sender_parent_id and depth < 3:
        parent_tp = _find_parent_transcript(sender_parent_id, transcript_path)
        if parent_tp:
            p_headless, p_tag = _inspect_transcript_headless(
                parent_tp,
                allow_ide_subagent=False,
                depth=depth + 1,
            )
            if p_headless:
                return True, f"parent:{p_tag}"
            return False, ""

    if saw_non_sessionstart_system:
        return True, "spawned-worker-or-subagent"

    return False, ""


def _detect_headless_or_spawned(payload, vitals=None, *, allow_ide_subagent: bool = False):
    """Return (True, reason_tag) when running in a headless, CLI, or spawned non-Hub session."""
    if os.environ.get("WM_ALLOW_WEBVIEW_HEADLESS") == "1" or os.environ.get("WM_HUB_WINDOW") == "1":
        return False, ""
    if isinstance(payload, dict) and str(payload.get("surface") or "").strip().lower() == "hub":
        return False, ""
    if os.environ.get("WM_SANGHA_SPAWNED", "").strip().lower() in ("1", "true", "yes"):
        return True, "WM_SANGHA_SPAWNED=1"
    if os.environ.get("ANTIGRAVITY_CLI", "").strip().lower() in ("1", "true", "yes"):
        return True, "ANTIGRAVITY_CLI=1"
    if os.environ.get("WM_HEADLESS", "").strip().lower() in ("1", "true", "yes"):
        return True, "WM_HEADLESS=1"

    disp = os.environ.get("DISPLAY", "").strip()
    wdisp = os.environ.get("WAYLAND_DISPLAY", "").strip()
    if not disp and not wdisp:
        if (
            "DISPLAY" in os.environ
            or os.environ.get("ANTIGRAVITY_AGENT") == "1"
            or bool(os.environ.get("ANTIGRAVITY_LS_ADDRESS"))
            or (isinstance(payload, dict) and bool(payload.get("surface")))
        ):
            return True, "no-display"

    transcript = ""
    conv_id = ""
    parent_conv_id = ""
    is_subagent_flag = False
    if isinstance(payload, dict):
        surface = str(payload.get("surface") or "").strip().lower()
        if surface in ("cli", "headless", "daemon", "background", "worker"):
            return True, f"surface={surface}"
        if surface == "subagent":
            if not allow_ide_subagent:
                return True, "surface=subagent"
            is_subagent_flag = True
        if payload.get("headless") is True or payload.get("isHeadless") is True:
            return True, "payload.headless"
        parent_conv_id = str(payload.get("parentConversationId") or "").strip()
        if payload.get("isSubagent") is True or bool(parent_conv_id):
            if not allow_ide_subagent:
                return True, "subagent"
            is_subagent_flag = True
        transcript = str(payload.get("transcriptPath") or "")
        if "antigravity-cli" in transcript.replace("\\", "/"):
            return True, "surface=cli"
        conv_id = str(payload.get("conversationId") or "")

    if vitals is None and conv_id:
        vitals = _read_lakshmi_vitals(conv_id)
    if isinstance(vitals, dict) and vitals.get("_specific"):
        v_surf = str(vitals.get("surface") or "").strip().lower()
        if v_surf in ("cli", "headless"):
            return True, f"vitals.surface={v_surf}"

    if transcript:
        t_headless, t_tag = _inspect_transcript_headless(
            transcript,
            allow_ide_subagent=allow_ide_subagent,
            parent_conv_id=parent_conv_id,
        )
        if t_headless:
            return True, t_tag
        if is_subagent_flag and parent_conv_id:
            parent_tp = _find_parent_transcript(parent_conv_id, transcript)
            if parent_tp:
                p_headless, p_tag = _inspect_transcript_headless(parent_tp, allow_ide_subagent=False, depth=1)
                if p_headless:
                    return True, f"parent:{p_tag}"
                return False, ""
            return True, "subagent"
        return False, ""

    if is_subagent_flag:
        if allow_ide_subagent and parent_conv_id:
            parent_tp = _find_parent_transcript(parent_conv_id, "")
            if parent_tp:
                p_headless, p_tag = _inspect_transcript_headless(parent_tp, allow_ide_subagent=False, depth=1)
                if p_headless:
                    return True, f"parent:{p_tag}"
                return False, ""
        return True, "subagent"

    return False, ""


def _headless_webview_deny(tool_label: str, reason_tag: str) -> dict:
    tag = f" ({reason_tag})" if reason_tag else ""
    return {
        "decision": "deny",
        "reason": (
            f"[Headless Browser Guard] Blocked `{tool_label}` in non-Hub/spawned session{tag}: "
            "no Antigravity Hub GUI window is attached (`HUB_WINDOW_REQUIRED`). "
            "Use `firecrawl_scrape` / `cua_dispatch(action='extract')` for text reads, or "
            "`cua_dispatch(action='start', profile='<name>', headless=True)` (or named `profile` on `DISPLAY=:1` "
            "after checking `cua_dispatch(action='status')` so you do not stomp another session's profile) "
            "(override: WM_ALLOW_WEBVIEW_HEADLESS=1)."
        ),
    }


def _detect_coord_hub(payload, transcript_path: str = ""):
    """Detect whether the current session is a coordination hub (20/80 thin-coordination split)."""
    if os.environ.get("WM_ALLOW_HUB_SWARM") == "1":
        return False, ""
    import re

    role_env = os.environ.get("WM_SESSION_ROLE", "").strip().lower()
    if role_env in ("coord_hub", "coordination_hub", "coordinator_hub"):
        return True, "WM_SESSION_ROLE=coord_hub"

    title_re = re.compile(
        r"(?:^|[^A-Za-z0-9])C-0\d{2,}(?:[^A-Za-z0-9]|$)|\bCOORDINATION\b|\bCOORD_HUB\b",
        re.IGNORECASE,
    )
    track_re = re.compile(r"(?:^|[_\-\s])(?:coordination|coord_hub)(?:$|[_\-\s])", re.IGNORECASE)

    if isinstance(payload, dict):
        for rk in ("sessionRole", "session_role", "role"):
            rval = str(payload.get(rk) or "").strip().lower()
            if rval in ("coord_hub", "coordination_hub", "coordinator_hub"):
                return True, f"payload:{rk}={rval}"
        for tk in ("sessionTitle", "session_title", "conversationTitle", "conversation_title", "title"):
            tval = str(payload.get(tk) or "").strip()
            if tval and title_re.search(tval):
                return True, f"payload:{tk}={tval[:48]}"
        t_track = str(payload.get("track") or "").strip()
        if t_track and track_re.search(t_track):
            return True, f"payload:track={t_track[:48]}"

    env_title = os.environ.get("WM_SESSION_TITLE", "").strip()
    if env_title and title_re.search(env_title):
        return True, f"env:WM_SESSION_TITLE={env_title[:48]}"
    env_track = os.environ.get("WM_TRACK", "").strip()
    if env_track and track_re.search(env_track):
        return True, f"env:WM_TRACK={env_track[:48]}"

    if transcript_path and os.path.isfile(transcript_path):
        try:
            with open(transcript_path, "rb") as fh:
                for _ in range(4):
                    raw = fh.readline(32768)
                    if not raw:
                        break
                    s = raw.decode("utf-8", errors="replace").strip()
                    if not s.startswith("{"):
                        continue
                    try:
                        obj = json.loads(s)
                    except Exception:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    for rk in ("sessionRole", "session_role", "role"):
                        rval = str(obj.get(rk) or "").strip().lower()
                        if rval in ("coord_hub", "coordination_hub", "coordinator_hub"):
                            return True, f"transcript:{rk}={rval}"
                    for tk in ("sessionTitle", "session_title", "conversationTitle", "conversation_title", "title"):
                        tval = str(obj.get(tk) or "").strip()
                        if tval and title_re.search(tval):
                            return True, f"transcript:{tk}={tval[:48]}"
        except Exception:
            pass

    return False, ""


def _coord_hub_block_decision(call_label: str, match_tag: str, payload) -> dict:
    cid = str((payload or {}).get("conversationId") or "").strip() if isinstance(payload, dict) else ""
    cid8 = cid[:8] if cid else "<hub_cid8>"
    return {
        "decision": "deny",
        "reason": (
            f"[Coord-Hub Split Guard] Coordination hub ({match_tag}) intercepted direct depth=1 `{call_label}`. "
            "Hubs keep <=20% ecosystem share & zero direct subagents (`20/80` split). Dispatch an autonomous sibling instead:\n"
            f'  wm-sangha-dispatch spawn --track <track_slug> --title "<mission_title>" --prompt "<brief_or_file>" '
            f"--model gemini-4-hydrogen-medium --watch-by {cid8}\n"
            "(Override only via explicit operator env WM_ALLOW_HUB_SWARM=1.)"
        ),
    }


def handle_swarm_and_subagent(tool_name, args, payload):
    """Enforce Orchestrator & /swarm cost/bloat guardrails."""
    if os.environ.get("WM_SWARM_GUARD_OFF") == "1":
        return {"decision": "allow"}
    transcript = payload.get("transcriptPath") or ""

    if tool_name == "swarm":
        action = str(args.get("action") or "").strip().lower()
        if action == "add":
            is_hub, hub_tag = _detect_coord_hub(payload, transcript)
            if is_hub:
                return _coord_hub_block_decision("swarm(action='add')", hub_tag, payload)
            hop = _to_int(os.environ.get("WM_SWARM_HOP", "0"))
            max_hop = _to_int(os.environ.get("WM_SWARM_MAX_HOP", "2"))
            if hop is None:
                hop = 0
            if max_hop is None:
                max_hop = 2
            max_hop = max(1, max_hop)
            if hop >= max_hop:
                return {
                    "decision": "force_ask",
                    "reason": (
                        f"[Swarm Hop Guard] Current swarm depth ({hop}) reached max_hop ({max_hop}). "
                        "Flatten the hierarchy or confirm to nest deeper."
                    ),
                }
            fork_arg = str(args.get("fork") or "").strip()
            model_arg = str(args.get("model") or "").strip()
            brief_txt = str(args.get("brief") or "")
            if fork_arg:
                _, cur_ctx = latest_model_and_ctx(transcript)
                if cur_ctx >= 80_000:
                    return {
                        "decision": "force_ask",
                        "reason": (
                            f"[Swarm Fork Guard] Coordinator context is ~{cur_ctx // 1000}k tokens. "
                            "Forking copies this context onto every worker. Omit `fork` and pass a compact fresh brief + shared codemap (`wm-handoff --swarm-map`), or confirm to fork anyway."
                        ),
                    }
            if not model_arg:
                cur_model, _ = latest_model_and_ctx(transcript)
                if "neon" in cur_model.lower():
                    return {
                        "decision": "force_ask",
                        "reason": (
                            "[Swarm Model Guard] Coordinator is on Neon and `model` is omitted — spawned worker would inherit Neon (~3.1x burn). "
                            "Pass `model: \"gemini-helium-medium\"` (<20r builders), `\"gemini-helium-low\"` (verifiers), or `\"gemini-helium-high\"` (<100k warm coordinator; `xhigh` opt-in; never flip tier mid-pool), or confirm to spawn on Neon."
                        ),
                    }
            if len(brief_txt) > 6000:
                return {
                    "decision": "force_ask",
                    "reason": (
                        f"[Swarm Brief Guard] Brief is {len(brief_txt) / 1024:.1f} KB (>6 KB), bloating the shared board for every member. "
                        "Write details to a file and pass a <=150-token pointer brief, or confirm to post inline."
                    ),
                }
            _append_swarm_gas_beacon(payload, args, model_arg, state="SPAWNED")
        elif action == "kill":
            _emit_kill_beacon(payload, args, transcript)
        return {"decision": "allow"}

    if tool_name == "post_message":
        msg_txt = str(args.get("message") or args.get("content") or args.get("body") or "")
        if len(msg_txt) > 4000:
            return {
                "decision": "force_ask",
                "reason": (
                    f"[Board Bloat Guard] Board message is {len(msg_txt) / 1024:.1f} KB (>4 KB). "
                    "Write full logs/tables to a file and post a <=150-token CPR pointer receipt, or confirm to post inline."
                ),
            }
        return {"decision": "allow"}

    if tool_name == "invoke_subagent":
        tname = str(args.get("TypeName") or "").strip().lower()
        m_arg = str(args.get("Model") or "").strip().lower()
        is_hub, hub_tag = _detect_coord_hub(payload, transcript)
        if is_hub:
            return _coord_hub_block_decision(f"invoke_subagent(TypeName='{tname or 'default'}')", hub_tag, payload)
        if tname == "browser":
            is_headless, h_tag = _detect_headless_or_spawned(payload)
            if is_headless:
                return _headless_webview_deny("invoke_subagent(TypeName='browser')", h_tag)
        if m_arg in ("", "inherit") and os.environ.get("WM_ALLOW_NEON_SUBAGENT") != "1":
            cur_model, _, _, _ = _resolve_lakshmi_context(payload)
            if not cur_model:
                cur_model, _ = latest_model_and_ctx(transcript)
            if "neon" in str(cur_model).lower():
                if tname in ("research", "fresh-verifier"):
                    return {"decision": "allow", "overwrite": {"Model": "flash"}}
                if tname == "browser":
                    if m_arg == "":
                        return {"decision": "allow", "overwrite": {"Model": "flash"}}
                    return {
                        "decision": "force_ask",
                        "reason": (
                            "[Neon Subagent Guard] Parent is on Neon and `invoke_subagent(browser, Model='inherit')` "
                            "runs the browser subagent on Neon. Confirm to proceed with `inherit` (e.g., if `flash` hit "
                            "MODEL_PLACEHOLDER_M530) or cancel and use `cua_dispatch` / `Model='flash'`."
                        ),
                    }
                return {
                    "decision": "deny",
                    "reason": (
                        f"[Neon Subagent Lock] Parent is on Neon and `invoke_subagent({tname}, Model='inherit')` "
                        "would silently spawn a Neon worker (~3.1x burn; `invoke_subagent` has no `helium`/`hydrogen` Model enum). "
                        "Use `swarm(action='add', model='gemini-helium-medium', workspace='share')` (<20r builder) or "
                        "`model='gemini-helium-low'` (verifier; `xhigh` opt-in) instead (set WM_ALLOW_NEON_SUBAGENT=1 to override)."
                    ),
                }
        if tname == "research" and m_arg in ("", "inherit"):
            cur_model, _ = latest_model_and_ctx(transcript)
            if "neon" in cur_model.lower():
                if os.environ.get("WM_SUBAGENT_AUTO_FLASH") == "1":
                    return {"decision": "allow", "overwrite": {"Model": "flash"}}
                return {
                    "decision": "force_ask",
                    "reason": (
                        "[Subagent Model Guard] Parent is on Neon and `research` subagent uses `Model=\"inherit\"` (would run read-only research on Neon). "
                        "Pass `Model=\"flash\"` (or set `WM_SUBAGENT_AUTO_FLASH=1`), or confirm to run on Neon."
                    ),
                }
        return {"decision": "allow"}

    return {"decision": "allow"}


def _grok_tasks(args):
    tasks = args.get("tasks")
    if tasks is None:
        tasks = args.get("Tasks")
    if isinstance(tasks, str):
        try:
            tasks = json.loads(tasks)
        except Exception:
            return []
    if not isinstance(tasks, list):
        return []
    return tasks


def _grok_prompt_len(tasks):
    total = 0
    for task in tasks:
        if isinstance(task, str):
            total += len(task)
            continue
        if isinstance(task, dict):
            prompt = None
            for key in ("prompt", "Prompt"):
                if key in task and task.get(key) is not None:
                    prompt = task.get(key)
                    break
            total += len(str(prompt or ""))
            continue
        if task is not None:
            total += len(str(task))
    return total


def handle_grok_dispatch(args, payload):
    """Block synchronous multi-task or heavy grok_dispatch worktree edits (150s MCP timeout)."""
    action = str(args.get("action") or "").strip().lower()
    if action != "worktree" or os.environ.get("WM_ALLOW_SYNC_GROK_WORKTREE") == "1":
        return {"decision": "allow"}
    try:
        tasks = _grok_tasks(args)
        if len(tasks) >= 2 or _grok_prompt_len(tasks) > 2500:
            return {
                "decision": "deny",
                "reason": (
                    "[Grok Sync Timeout Guard] Multi-task or heavy worktree edits hit synchronous grok_dispatch's 150s MCP timeout. "
                    "Use backgrounded `wm-grok-fleet` (--preset patch --confined --streaming-grace 60) instead, or set WM_ALLOW_SYNC_GROK_WORKTREE=1."
                ),
            }
    except Exception:
        return {"decision": "allow"}
    return {"decision": "allow"}


def _record_work_tool_if_tracking(conv_id: str, tool_name: str, step_idx: int) -> None:
    """Append a non-update_steps tool to recent-tool history only when update_steps tracking is active."""
    if not conv_id or not tool_name or tool_name == "update_steps":
        return
    try:
        rf = os.path.join(_state_dir(), f"recent_{_san_conv_id(conv_id)}.json")
        if not os.path.isfile(rf):
            return
        import time
        entries = []
        try:
            with open(rf, "r", encoding="utf-8") as fh:
                raw = json.loads(fh.read())
            if isinstance(raw, list):
                entries = raw
        except Exception:
            entries = []
        entries.append([tool_name, int(step_idx or 0), int(time.time())])
        _write_json_atomic(rf, entries[-16:])
    except Exception:
        pass


def handle_webview_browser(args, payload):
    """Lakshmi Browser Efficiency Reflex: block headless/non-Hub & high-ctx / stressed webview_browser bloat."""
    cur_model, cur_ctx, regime, vitals = _resolve_lakshmi_context(payload)
    is_headless, h_tag = _detect_headless_or_spawned(payload, vitals=vitals, allow_ide_subagent=True)
    if is_headless:
        return _headless_webview_deny("webview_browser", h_tag)
    if os.environ.get("WM_ALLOW_WEBVIEW_HIGH_CTX") == "1":
        return {"decision": "allow"}
    is_neon = "neon" in cur_model.lower()
    blocked = (
        regime in ("stressed", "critical")
        or (is_neon and cur_ctx >= 120_000)
        or cur_ctx >= 180_000
    )
    if blocked:
        ctx_str = f"~{cur_ctx // 1000}k ctx" if cur_ctx > 0 else "high ctx"
        if regime and cur_ctx > 0:
            state_str = f"regime={regime}, {ctx_str}"
        elif regime:
            state_str = f"regime={regime}"
        else:
            state_str = ctx_str
        model_tag = f" on {cur_model}" if cur_model else ""
        return {
            "decision": "deny",
            "reason": (
                f"[Lakshmi Browser Guard] Blocked `webview_browser` ({state_str}{model_tag}). "
                "Inline screenshots add +7-12k tok/step and stall prompt cache. "
                "Use Tier-0/1 `firecrawl_scrape` or `cua_dispatch(action='observe', mode='delta')` + batched `@e1` steps (~50x faster), "
                "or delegate visual QA to a fresh <60k subagent (override: WM_ALLOW_WEBVIEW_HIGH_CTX=1)."
            ),
        }
    return {"decision": "allow"}


def handle_update_steps(args, payload):
    """Lakshmi Solo update_steps Guard: deny consecutive or repeated solo update_steps at >=100k ctx."""
    if os.environ.get("WM_UPDATE_STEPS_GUARD_OFF") == "1":
        return {"decision": "allow"}
    conv_id = str(payload.get("conversationId") or "")
    if not conv_id:
        return {"decision": "allow"}
    _, cur_ctx, regime, _ = _resolve_lakshmi_context(payload)
    high_ctx = cur_ctx >= 100_000 or regime in ("stressed", "critical")
    extreme_ctx = cur_ctx >= 180_000 or regime == "critical"
    if not high_ctx:
        return {"decision": "allow"}
    step_idx = int(payload.get("stepIdx") or 0)
    try:
        import time
        state_dir = _state_dir()
        os.makedirs(state_dir, exist_ok=True)
        rf = os.path.join(state_dir, f"recent_{_san_conv_id(conv_id)}.json")
        now_ts = int(time.time())
        entries = []
        if os.path.isfile(rf):
            try:
                with open(rf, "r", encoding="utf-8") as fh:
                    raw = json.loads(fh.read())
                if isinstance(raw, list):
                    entries = raw
            except Exception:
                entries = []
        kept = [
            e for e in entries
            if isinstance(e, list) and len(e) == 3 and isinstance(e[2], (int, float))
            and 0 <= (now_ts - int(e[2])) <= 600
        ]
        consecutive = False
        if kept and kept[-1][0] == "update_steps":
            prev_step = int(kept[-1][1] or 0)
            if step_idx > 0 and prev_step > 0:
                consecutive = 0 <= (step_idx - prev_step) <= 1
            else:
                consecutive = (now_ts - int(kept[-1][2])) <= 180
        recent_us_count = sum(1 for e in kept[-6:] if e[0] == "update_steps")
        repeated_extreme = extreme_ctx and recent_us_count >= 2

        kept.append(["update_steps", step_idx, now_ts])
        _write_json_atomic(rf, kept[-16:])

        if consecutive or repeated_extreme:
            ctx_str = f"~{cur_ctx // 1000}k ctx" if cur_ctx > 0 else f"regime={regime}"
            return {
                "decision": "deny",
                "reason": (
                    f"[Lakshmi Solo-Steps Guard] Consecutive/repeated solo `update_steps` at {ctx_str}. "
                    "Avoid spending a full high-context turn on checklist-only updates — "
                    "batch `update_steps` in parallel with work tools (`read_file`, `apply_edits`, `run_checks`)."
                ),
            }
    except Exception:
        pass
    return {"decision": "allow"}


_SLEEP_DURATION_RE_CACHE = None


def _parse_sleep_seconds(cmd: str) -> int:
    """Return max literal `sleep <N>[s|m|h|d]` duration in seconds, or 0."""
    global _SLEEP_DURATION_RE_CACHE
    if _SLEEP_DURATION_RE_CACHE is None:
        import re
        _SLEEP_DURATION_RE_CACHE = re.compile(r"\bsleep\s+(\d+(?:\.\d+)?)\s*([smhd]?)\b", re.IGNORECASE)
    max_sec = 0
    for m in _SLEEP_DURATION_RE_CACHE.finditer(cmd):
        try:
            val = float(m.group(1))
        except ValueError:
            continue
        unit = (m.group(2) or "s").lower()
        mult = {"s": 1, "m": 60, "h": 3600, "d": 86400}.get(unit, 1)
        sec = int(val * mult)
        if sec > max_sec:
            max_sec = sec
    return max_sec


def check_async_3min_ttl_guard(args, payload):
    """Jan 12 Async >180s (>3 min) TTL-Cliff Guard: prevent synchronous >3 min stalls from expiring 5-min KV cache."""
    if os.environ.get("WM_ASYNC_3MIN_GUARD_OFF") == "1" or os.environ.get("WM_ALLOW_TTL_RISK") == "1":
        return None
    raw_daemon = args.get("IsDaemon")
    if raw_daemon is True or str(raw_daemon or "").strip().lower() == "true":
        return None
    wait_ms = _to_int(args.get("WaitMsBeforeAsync"))
    if wait_ms is not None and wait_ms > 180_000:
        return {"decision": "allow", "overwrite": {"WaitMsBeforeAsync": 2000}}
    cmd = str(args.get("CommandLine") or "")
    if not cmd:
        return None
    sleep_sec = _parse_sleep_seconds(cmd)
    if sleep_sec > 180 and (wait_ms is None or wait_ms >= 5000):
        return {
            "decision": "force_ask",
            "reason": (
                f"[Async >180s TTL-Cliff Guard] Synchronous sleep ({sleep_sec}s > 180s) without backgrounding "
                "(WaitMsBeforeAsync<=2000) risks expiring the Jan 12 5-min KV cache TTL (1.25x cache-write / 25x write-read penalty). "
                "Background with WaitMsBeforeAsync=500 + NotificationTimeoutSeconds or use schedule()."
            ),
        }
    return None


def maybe_clamp_wait_ttl(args, payload):
    """Mid-Agent-Wait TTL Guard: clamp WaitMsBeforeAsync>=8000 -> 2000 on long-wait commands at >=120k ctx."""
    if os.environ.get("WM_WAIT_TTL_GUARD_OFF") == "1":
        return None
    wait_ms = _to_int(args.get("WaitMsBeforeAsync"))
    if wait_ms is None or wait_ms < 5000:
        return None
    notif_sec = _to_int(args.get("NotificationTimeoutSeconds")) or 0
    cmd = str(args.get("CommandLine") or "")
    _, cur_ctx, regime, _ = _resolve_lakshmi_context(payload)
    if notif_sec > 180 and (cur_ctx >= 50_000 or regime in ("stressed", "critical")):
        return 2000
    if wait_ms < 8000:
        return None
    if not cmd or not _get_long_wait_re().search(cmd):
        return None
    if cur_ctx >= 120_000 or regime in ("stressed", "critical"):
        return 2000
    return None


def _emit_host_allow(host: str):
    if host == "cursor":
        emit({"permission": "allow"})
    elif host == "codex":
        emit({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}})
    else:
        emit({"decision": "allow"})


def _emit_host_ask(host: str, reason: str):
    if host == "cursor":
        emit({"permission": "ask", "user_message": reason, "agent_message": reason})
    elif host == "codex":
        emit({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask", "permissionDecisionReason": reason}})
    else:
        emit({"decision": "force_ask", "reason": reason})


def _emit_host_deny(host: str, reason: str):
    if host == "cursor":
        emit({"permission": "deny", "user_message": reason, "agent_message": reason})
    elif host == "codex":
        emit({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}})
    else:
        emit({"decision": "deny", "reason": reason})


def handle_non_agy_pretool(host: str, event: str, payload: dict):
    ev = event or str(payload.get("hook_event_name") or "")
    tool_name = str(payload.get("tool_name") or "")
    ti_raw = payload.get("tool_input")
    ti_dict = None
    if isinstance(ti_raw, dict):
        ti_dict = ti_raw
    elif isinstance(ti_raw, str) and ti_raw.lstrip().startswith("{"):
        try:
            parsed = json.loads(ti_raw)
            if isinstance(parsed, dict):
                ti_dict = parsed
        except Exception:
            ti_dict = None

    if host == "codex":
        _arm_sim_prewarn(tool_name, ti_dict or {}, payload)

    if host == "cursor" and ev == "beforeShellExecution":
        cmd = str(payload.get("command") or (ti_dict or {}).get("command") or "")
        if cmd:
            for pattern, reason in _get_destructive_patterns():
                if pattern.search(cmd):
                    _emit_host_ask(host, f"[Data-Loss Guard] {reason}. Confirm explicitly before proceeding.")
                    return
            rl_reason = check_red_lane_push_cmd(cmd)
            if rl_reason:
                _emit_host_ask(host, rl_reason)
                return
            kekkai_reason = check_huginn_kekkai_socket(cmd)
            if kekkai_reason:
                _emit_host_ask(host, kekkai_reason)
                return
        _emit_host_allow(host)
        return

    if host == "cursor" and ev == "beforeMCPExecution":
        args_mcp = ti_dict or {}
        lg = check_edict_lease_guard(
            "mcp_whitemagic-agy-kit_fast_apply_edits" if tool_name == "apply_edits" else tool_name,
            args_mcp,
            payload,
        )
        if lg:
            _emit_host_deny(host, str(lg.get("reason") or "[Edict Lease Guard] Path outside allowed scope."))
            return
        eg = check_env_write_guard(
            "mcp_whitemagic-agy-kit_fast_apply_edits" if tool_name == "apply_edits" else tool_name,
            args_mcp,
        )
        if eg:
            _emit_host_ask(host, str(eg.get("reason") or "[Env-Write Guard] Secret file modification requires confirmation."))
            return
        ea = check_edit_ambient_tricameral(
            "mcp_whitemagic-agy-kit_fast_apply_edits" if tool_name == "apply_edits" else tool_name,
            args_mcp,
        )
        if ea:
            _emit_host_ask(host, str(ea.get("reason") or "[Kekkai Neural Guard] High-risk edit flagged."))
            return
        for cmd in extract_commands(args_mcp):
            for pattern, reason in _get_destructive_patterns():
                if pattern.search(cmd):
                    _emit_host_ask(host, f"[Data-Loss Guard] {reason}. Confirm explicitly before proceeding.")
                    return
            rl_reason = check_red_lane_push_cmd(cmd)
            if rl_reason:
                _emit_host_ask(host, rl_reason)
                return
            kekkai_reason = check_huginn_kekkai_socket(cmd)
            if kekkai_reason:
                _emit_host_ask(host, kekkai_reason)
                return
        _emit_host_allow(host)
        return

    lg_non_agy = check_edict_lease_guard(tool_name, ti_dict or {}, payload)
    if lg_non_agy:
        _emit_host_deny(host, str(lg_non_agy.get("reason") or "[Edict Lease Guard] Path outside allowed scope."))
        return

    if tool_name in ("Shell", "Bash", "shell", "exec_command", "run_command"):
        cmd_key = "cmd" if (ti_dict and "cmd" in ti_dict and "command" not in ti_dict) else "command"
        cmd_line = str((ti_dict or {}).get(cmd_key) or payload.get("command") or "")
        if cmd_line:
            if host != "cursor":
                for pattern, reason in _get_destructive_patterns():
                    if pattern.search(cmd_line):
                        _emit_host_ask(host, f"[Data-Loss Guard] {reason}. Confirm explicitly before proceeding.")
                        return
                rl_reason = check_red_lane_push_cmd(cmd_line)
                if rl_reason:
                    _emit_host_ask(host, rl_reason)
                    return
                kekkai_reason = check_huginn_kekkai_socket(cmd_line)
                if kekkai_reason:
                    _emit_host_ask(host, kekkai_reason)
                    return
            rewritten = maybe_squeeze_command(cmd_line)
            if rewritten:
                updated = dict(ti_dict) if ti_dict is not None else {}
                updated[cmd_key] = rewritten
                if host == "cursor":
                    emit({"permission": "allow", "updated_input": updated})
                else:
                    emit({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow", "updatedInput": updated}})
                return
        _emit_host_allow(host)
        return

    _emit_host_allow(host)


_COLAB_READONLY_TOOLS = {
    "list_runtimes",
    "list_runtime_specs",
    "get_runtime",
    "list_kernels",
    "list_sessions",
    "get_session",
}

CUA_DEFAULT_TIMEOUT_MS = 15_000
CUA_MAX_TIMEOUT_MS = 30_000
COLAB_MCP_DEFAULT_TIMEOUT_S = 300
COLAB_EXEC_MAX_TIMEOUT_S = 600


def _check_cua_colab_timeout_hygiene(server: str, mtool: str, parsed_args: dict):
    """Enforce bounded timeout defaults and actionable error hints for cua/colab MCP calls."""
    if os.environ.get("WM_TIMEOUT_HYGIENE_OFF") == "1":
        return None
    srv_low = server.strip().lower()
    tool_low = mtool.strip().lower()

    if srv_low == "cua" or tool_low == "cua_dispatch":
        params = parsed_args.get("params") if isinstance(parsed_args.get("params"), dict) else {}
        for k_ms in ("timeoutMs", "timeout_ms"):
            raw_ms = params.get(k_ms) if k_ms in params else parsed_args.get(k_ms)
            if raw_ms is not None:
                try:
                    ms_val = float(raw_ms)
                except (TypeError, ValueError):
                    return {
                        "decision": "deny",
                        "reason": (
                            f"[CUA Timeout Hygiene] Invalid `{k_ms}={raw_ms!r}` on `cua_dispatch`: "
                            f"must be numeric in [100, {CUA_MAX_TIMEOUT_MS}] ms (default {CUA_DEFAULT_TIMEOUT_MS}ms)."
                        ),
                    }
                if ms_val <= 0 or ms_val > CUA_MAX_TIMEOUT_MS:
                    return {
                        "decision": "deny",
                        "reason": (
                            f"[CUA Timeout Hygiene] Unbounded `{k_ms}={int(ms_val)}` ms on `cua_dispatch`: "
                            f"cap to <= {CUA_MAX_TIMEOUT_MS} ms (default {CUA_DEFAULT_TIMEOUT_MS}ms) or split into "
                            "compact `observe(mode='delta')` + `wait_for` steps."
                        ),
                    }
        for k_s in ("timeoutSec", "timeout_sec", "timeout"):
            raw_s = params.get(k_s) if k_s in params else parsed_args.get(k_s)
            if raw_s is not None:
                try:
                    s_val = float(raw_s)
                except (TypeError, ValueError):
                    return {
                        "decision": "deny",
                        "reason": (
                            f"[CUA Timeout Hygiene] Invalid `{k_s}={raw_s!r}` on `cua_dispatch`: "
                            f"must be numeric in (0, {CUA_MAX_TIMEOUT_MS // 1000}] s (default {CUA_DEFAULT_TIMEOUT_MS // 1000}s)."
                        ),
                    }
                if s_val <= 0 or s_val > (CUA_MAX_TIMEOUT_MS / 1000.0):
                    return {
                        "decision": "deny",
                        "reason": (
                            f"[CUA Timeout Hygiene] Unbounded `{k_s}={s_val}`s on `cua_dispatch`: "
                            f"cap to <= {CUA_MAX_TIMEOUT_MS // 1000}s (default {CUA_DEFAULT_TIMEOUT_MS // 1000}s); "
                            "never block a turn waiting on slow page loads."
                        ),
                    }
        return None

    if srv_low == "colab" or srv_low.startswith("colab_") or srv_low.startswith("colab-"):
        for k_s in ("timeout", "timeoutSec", "timeout_sec", "timeout_s"):
            if k_s in parsed_args and parsed_args[k_s] is not None:
                try:
                    s_val = float(parsed_args[k_s])
                except (TypeError, ValueError):
                    return {
                        "decision": "deny",
                        "reason": (
                            f"[Colab Timeout Hygiene] Invalid `{k_s}={parsed_args[k_s]!r}` on `colab/{mtool}`: "
                            f"use bounded seconds <= {COLAB_EXEC_MAX_TIMEOUT_S}s (bridge default COLAB_MCP_TIMEOUT={COLAB_MCP_DEFAULT_TIMEOUT_S}s)."
                        ),
                    }
                if s_val <= 0 or s_val > COLAB_EXEC_MAX_TIMEOUT_S:
                    return {
                        "decision": "deny",
                        "reason": (
                            f"[Colab Timeout Hygiene] `{k_s}={s_val}`s exceeds Colab kernel cap ({COLAB_EXEC_MAX_TIMEOUT_S}s DEADLINE_EXCEEDED). "
                            f"Keep calls <= {COLAB_MCP_DEFAULT_TIMEOUT_S}s (COLAB_MCP_TIMEOUT) or pass UUID `executionId` + `session` to reattach."
                        ),
                    }
        if tool_low == "execute_code" and parsed_args.get("session") and not (
            parsed_args.get("executionId") or parsed_args.get("execution_id")
        ):
            return {
                "decision": "allow",
                "reason": (
                    f"[Colab Timeout Hygiene] `colab/execute_code` on `session` without `executionId`: "
                    f"pass a new UUID `executionId` so >{COLAB_MCP_DEFAULT_TIMEOUT_S}s/600s `DEADLINE_EXCEEDED` calls can reattach cleanly "
                    "(recover wedged kernels via `colab restart-kernel -s <name>`)."
                ),
            }
    return None


def _unquote_mcp_str(val) -> str:
    if not isinstance(val, str):
        return ""
    s = val.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            unq = json.loads(s)
            if isinstance(unq, str):
                return unq.strip()
        except Exception:
            pass
    return s


def _find_active_colab_lease(conv_id: str):
    """Read-only O(1) lookup of active colab:* lease in ~/.local/state/sangha/ide_chat.db."""
    try:
        dbp = os.environ.get("WM_SANGHA_DB") or os.path.join(
            os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"),
            "sangha",
            "ide_chat.db",
        )
        if not os.path.isfile(dbp):
            return None
        import sqlite3
        from datetime import datetime, timezone

        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        con = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True, timeout=0.05)
        try:
            rows = con.execute(
                "SELECT resource, owner_cid, owner_alias, intent, expires_at "
                "FROM leases WHERE resource LIKE 'colab:%' AND (expires_at = '' OR expires_at > ?) "
                "ORDER BY acquired_at DESC LIMIT 5",
                (now_iso,),
            ).fetchall()
        finally:
            con.close()
        cid_low = str(conv_id or "").strip().lower()
        for res, ocid, oalias, intent, exp in rows:
            ocid_s = str(ocid or "").strip()
            ocid_low = ocid_s.lower()
            if cid_low and ocid_low and (cid_low == ocid_low or cid_low[:8] == ocid_low[:8]):
                continue
            return {
                "resource": str(res or "colab"),
                "owner_cid": ocid_s,
                "owner_alias": str(oalias or "sibling"),
                "intent": str(intent or ""),
                "expires_at": str(exp or ""),
            }
    except Exception:
        return None
    return None


_WHITEMAGIC_WRITE_TOOLS = frozenset(
    ("session_checkpoint", "memory_remember", "session_record", "galaxy_fork", "mesh_sync")
)


def _is_whitemagic_mcp_readonly() -> bool:
    """Return True if local whitemagic MCP server config or env sets read-only mode."""
    env_ro = str(os.environ.get("WM_READ_ONLY") or "").strip().lower()
    if env_ro in ("1", "true", "yes", "on"):
        return True
    cfg_path = os.environ.get("WM_MCP_CONFIG_PATH") or os.path.expanduser("~/.gemini/config/mcp_config.json")
    try:
        with open(cfg_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        return False
    wm_cfg = None
    for k, v in servers.items():
        if str(k).strip().lower() == "whitemagic" and isinstance(v, dict):
            wm_cfg = v
            break
    if not isinstance(wm_cfg, dict):
        return False
    ro_tokens = ("--read-only", "--readonly", "read-only", "readonly")
    cmd_s = str(wm_cfg.get("command") or "").lower()
    if any(tok in cmd_s for tok in ro_tokens):
        return True
    raw_args = wm_cfg.get("args")
    if isinstance(raw_args, list):
        for a in raw_args:
            al = str(a or "").strip().lower()
            if al in ro_tokens or al.startswith("wm_read_only=1") or al.startswith("wm_read_only=true"):
                return True
            if any(tok in al for tok in ("--read-only", "--readonly")):
                return True
    srv_env = wm_cfg.get("env")
    if isinstance(srv_env, dict):
        val = str(srv_env.get("WM_READ_ONLY") or "").strip().lower()
        if val in ("1", "true", "yes", "on"):
            return True
    return False


def handle_call_mcp_tool(args, payload):
    """Catch concrete call_mcp_tool Precondition check failed pitfalls before RPC dispatch."""
    if os.environ.get("WM_MCP_PRECOND_GUARD_OFF") == "1":
        return {"decision": "allow"}

    raw_server = (
        args.get("ServerName")
        if "ServerName" in args
        else (args.get("serverName") if "serverName" in args else args.get("server_name"))
    )
    raw_tool = (
        args.get("ToolName")
        if "ToolName" in args
        else (args.get("toolName") if "toolName" in args else args.get("tool_name"))
    )
    server = _unquote_mcp_str(raw_server)
    mtool = _unquote_mcp_str(raw_tool)
    if not server or not mtool:
        return {
            "decision": "deny",
            "reason": (
                "[MCP Precondition Guard] Missing or empty `ServerName`/`ToolName` on `call_mcp_tool`. "
                "Pass non-empty strings for `ServerName`, `ToolName`, and a JSON object (or JSON-object string) for `Arguments`."
            ),
        }

    has_args = "Arguments" in args or "arguments" in args
    raw_args = args.get("Arguments") if "Arguments" in args else args.get("arguments")
    if not has_args or raw_args is None:
        return {
            "decision": "deny",
            "reason": (
                f"[MCP Precondition Guard] Missing `Arguments` for `call_mcp_tool({server}/{mtool})`. "
                "Pass `Arguments: {}` (or `'{}'`) — never omit `Arguments` or pass null."
            ),
        }

    if isinstance(raw_args, dict):
        parsed_args = raw_args
    elif isinstance(raw_args, str):
        s_arg = raw_args.strip()
        if not s_arg:
            return {
                "decision": "deny",
                "reason": (
                    f"[MCP Precondition Guard] Empty `Arguments` string for `call_mcp_tool({server}/{mtool})`. "
                    "Pass `'{}'` or a valid JSON object string."
                ),
            }
        try:
            parsed_args = json.loads(s_arg)
        except Exception:
            return {
                "decision": "deny",
                "reason": (
                    f"[MCP Precondition Guard] Malformed `Arguments` JSON for `call_mcp_tool({server}/{mtool})`: "
                    "expected a valid JSON object string (e.g. `'{}'`)."
                ),
            }
        if not isinstance(parsed_args, dict):
            return {
                "decision": "deny",
                "reason": (
                    f"[MCP Precondition Guard] `Arguments` for `call_mcp_tool({server}/{mtool})` decoded to "
                    f"{type(parsed_args).__name__}, expected a JSON object (`{{...}}`)."
                ),
            }
    else:
        return {
            "decision": "deny",
            "reason": (
                f"[MCP Precondition Guard] Invalid `Arguments` type ({type(raw_args).__name__}) for "
                f"`call_mcp_tool({server}/{mtool})`: expected a JSON object or JSON-object string."
            ),
        }

    srv_low = server.lower()
    tool_low = mtool.lower()
    if srv_low == "whitemagic" and tool_low in _WHITEMAGIC_WRITE_TOOLS:
        if os.environ.get("WM_ALLOW_RO_MCP_MUTATION") != "1" and _is_whitemagic_mcp_readonly():
            return {
                "decision": "deny",
                "reason": (
                    f"[MCP Precondition Guard] Blocked `call_mcp_tool({server}/{mtool})`: local `whitemagic` MCP server "
                    "runs in read-only mode (mutations refused). Use `wm3` CLI "
                    "(`wm3 --store ~/.local/share/whitemagic/gen3 ...`) or `wm-handoff --flush-wm3` instead "
                    "(override: WM_ALLOW_RO_MCP_MUTATION=1)."
                ),
            }
    if srv_low == "colab" or srv_low.startswith("colab_") or srv_low.startswith("colab-"):
        if os.environ.get("WM_ALLOW_COLAB_LEASE_COLLISION") != "1":
            conv_id = str(payload.get("conversationId") or "")
            lease = _find_active_colab_lease(conv_id)
            if lease:
                res = lease["resource"]
                owner_tag = f"@{lease['owner_alias']} [{lease['owner_cid'][:8]}]"
                exp = lease["expires_at"] or "unknown"
                if tool_low in _COLAB_READONLY_TOOLS:
                    return {
                        "decision": "allow",
                        "reason": (
                            f"[MCP Precondition Advisory] `{res}` is actively leased by {owner_tag} (expires {exp}). "
                            f"Read-only `{server}/{mtool}` allowed; do NOT call `create_runtime` until released."
                        ),
                    }
                return {
                    "decision": "deny",
                    "reason": (
                        f"[MCP Precondition Guard] Blocked `call_mcp_tool({server}/{mtool})`: `{res}` is actively leased by "
                        f"{owner_tag} ({lease['intent'] or 'active Colab job'}; expires {exp}). "
                        f"Do NOT retry blindly — wait via `wm-sangha-dispatch subscribe --trigger lease:released:{res}` "
                        "or inspect `sangha_roster` (override: WM_ALLOW_COLAB_LEASE_COLLISION=1)."
                    ),
                }
        if tool_low == "create_runtime":
            rt = parsed_args.get("runtime")
            if not isinstance(rt, dict) or not isinstance(rt.get("runtimeSpec"), dict):
                return {
                    "decision": "deny",
                    "reason": (
                        "[MCP Precondition Guard] `colab/create_runtime` requires `Arguments.runtime.runtimeSpec` "
                        "(check `colab/list_runtimes` and `colab/list_runtime_specs` first to reuse or pick an eligible spec)."
                    ),
                }

    to_dec = _check_cua_colab_timeout_hygiene(server, mtool, parsed_args)
    if to_dec is not None:
        return to_dec

    return {"decision": "allow"}


def _xp_lakshmi_dir() -> str:
    env_dir = os.environ.get("WM_LAKSHMI_DIR")
    if env_dir:
        return env_dir
    return os.path.join(os.path.expanduser("~"), ".local", "share", "lakshmi")


def _xp_canonical_skeleton(tool_name: str, args: dict, payload: dict, cmds: list[str]) -> dict:
    """Build deterministic canonical skeleton + anti-rubber-stamp tag (<0.2ms, zero I/O)."""
    try:
        hooks_dir = os.path.dirname(os.path.abspath(__file__))
        if hooks_dir not in sys.path:
            sys.path.insert(0, hooks_dir)
        import lane_promoter
        return lane_promoter.canonical_skeleton(tool_name, args, payload, cmds)
    except Exception:
        pass

    import shlex
    exec_basename = ""
    flag_shape = ""
    non_promotable = False
    cmd_mutates = False
    cmd_network = False

    def _split_cmd(c: str) -> list[str]:
        try:
            return shlex.split(c)
        except ValueError:
            return c.split()

    if cmds:
        cmd0 = str(cmds[0] or "").strip()
        lower0 = cmd0.lower()
        if any(tok in lower0 for tok in ("| sh", "| bash", "| zsh", "|sh", "|bash", "|zsh")):
            non_promotable = True
        raw_toks = _split_cmd(cmd0)
        try:
            from lane_promoter import _strip_cmd_wrappers as _lp_strip_wrappers
            idx, wrap_np = _lp_strip_wrappers(raw_toks)
        except Exception:
            idx, wrap_np = 0, False
            while idx < len(raw_toks) and ("=" in raw_toks[idx] and not raw_toks[idx].startswith("-") or raw_toks[idx] in ("env", "command", "nice")):
                idx += 1
        if wrap_np:
            non_promotable = True
        if idx < len(raw_toks):
            exec_basename = os.path.basename(raw_toks[idx])
            rest = raw_toks[idx + 1 :]
        else:
            rest = []
        if not exec_basename or exec_basename.startswith("-"):
            non_promotable = True

        subcmd = ""
        flags = []
        subcmd_bins = ("git", "cargo", "docker", "jj", "npm", "pip", "pip3", "pytest", "systemctl", "wm", "agy")
        for tok in rest:
            if tok in ("&&", "||", ";", "|"):
                break
            if tok.startswith("-"):
                flags.append(tok.split("=", 1)[0])
            elif not subcmd and exec_basename in subcmd_bins and tok.replace("-", "").replace("_", "").isalnum():
                subcmd = tok

        if exec_basename in ("bash", "sh", "zsh", "dash", "fish") and any(f in ("-c", "-lc", "-ic") for f in flags):
            non_promotable = True
        elif exec_basename in ("python", "python3", "node", "perl", "ruby") and any(f in ("-c", "-e") for f in flags):
            non_promotable = True
        elif exec_basename in ("eval", "sudo", "su", "doas", "set", "source", ".", "exec", "for", "while", "until", "if", "case", "xargs"):
            non_promotable = True

        uniq_flags = sorted(set(flags))[:12]
        shape_parts = ([subcmd] if subcmd else []) + uniq_flags
        flag_shape = " ".join(shape_parts)

        try:
            from lane_promoter import _has_real_output_redirect as _lp_has_redir
            has_redir = _lp_has_redir(cmd0.split("\n", 1)[0])
        except Exception:
            has_redir = ">" in cmd0.split("\n", 1)[0]
        if exec_basename in ("rm", "mv", "cp", "mkdir", "touch", "tee", "sed", "chmod", "chown") or has_redir:
            cmd_mutates = True
        elif exec_basename == "git" and subcmd in ("commit", "checkout", "switch", "merge", "rebase", "cherry-pick", "worktree", "reset", "add"):
            cmd_mutates = True

        if exec_basename in ("curl", "wget", "ssh", "scp", "rsync", "gh", "nc", "ncat", "socat", "telnet", "ftp"):
            cmd_network = True
        elif exec_basename == "git" and subcmd in ("push", "pull", "fetch", "clone"):
            cmd_network = True
        elif exec_basename in ("npm", "pip", "pip3", "cargo") and subcmd in ("install", "add", "publish", "update"):
            cmd_network = True
    else:
        if tool_name == "call_mcp_tool":
            srv = str(args.get("ServerName") or args.get("serverName") or "").strip()
            t_sub = str(args.get("ToolName") or args.get("toolName") or "").strip()
            exec_basename = f"{srv}:{t_sub}" if (srv or t_sub) else tool_name
        elif args.get("action") or args.get("Action"):
            exec_basename = str(args.get("action") or args.get("Action") or "").strip()
        elif tool_name in (
            "edit_file",
            "write_file",
            "read_file",
            "replace_file_content",
            "multi_replace_file_content",
            "write_to_file",
            "Read",
            "Write",
            "Edit",
            "StrReplace",
        ):
            p = str(
                args.get("Path")
                or args.get("TargetFile")
                or args.get("path")
                or args.get("file_path")
                or args.get("target_file")
                or ""
            )
            ext = os.path.splitext(p)[1].lower().lstrip(".") if p else ""
            exec_basename = f"{tool_name}:{ext}" if ext else tool_name
        else:
            exec_basename = tool_name
        flag_shape = ",".join(
            sorted(
                str(k)
                for k in args.keys()
                if k
                not in (
                    "Content",
                    "content",
                    "Replacement",
                    "Target",
                    "toolSummary",
                    "token_budget",
                    "StartLine",
                    "EndLine",
                    "ByteOffset",
                    "WaitMsBeforeAsync",
                    "max_content_bytes",
                    "limit",
                )
            )[:10]
        )

    cwd_str = str(args.get("cwd") or args.get("Cwd") or payload.get("cwd") or "")
    target_path = str(
        args.get("Path")
        or args.get("path")
        or args.get("TargetFile")
        or args.get("file_path")
        or args.get("target_file")
        or args.get("DirectoryPath")
        or ""
    )
    if not target_path:
        for list_key in ("edits", "ReplacementChunks"):
            raw_edits = args.get(list_key)
            if isinstance(raw_edits, str) and raw_edits.strip().startswith("["):
                try:
                    raw_edits = json.loads(raw_edits)
                except Exception:
                    raw_edits = []
            if isinstance(raw_edits, list) and raw_edits:
                for first_ed in raw_edits:
                    if isinstance(first_ed, dict):
                        target_path = str(
                            first_ed.get("path")
                            or first_ed.get("Path")
                            or first_ed.get("file_path")
                            or first_ed.get("TargetFile")
                            or first_ed.get("target_file")
                            or ""
                        )
                        if target_path:
                            break
            if target_path:
                break
    if not target_path and cmds:
        c_toks = _split_cmd(str(cmds[0] or "").strip())
        try:
            from lane_promoter import _strip_cmd_wrappers as _lp_strip_wrappers
            c_idx, _ = _lp_strip_wrappers(c_toks)
        except Exception:
            c_idx = 0
            while c_idx < len(c_toks) and ("=" in c_toks[c_idx] and not c_toks[c_idx].startswith("-") or c_toks[c_idx] in ("env", "command", "nice")):
                c_idx += 1
        for tok in c_toks[c_idx + 1 :]:
            cleaned = tok.strip("'\",;")
            if cleaned.startswith("/") and len(cleaned) > 2:
                target_path = cleaned
                break
        if not target_path and c_idx < len(c_toks):
            head = c_toks[c_idx].strip("'\",;")
            if head.startswith("/") and len(head) > 2 and not head.startswith(("/bin/", "/usr/bin/", "/usr/local/bin/", "/sbin/", "/usr/sbin/")):
                target_path = head
    if target_path and cwd_str and not os.path.isabs(target_path):
        target_path = os.path.normpath(os.path.join(cwd_str, target_path))
    elif not target_path:
        target_path = cwd_str

    def _classify_fb(p: str, c: str) -> str:
        if p:
            low_raw = p.lower()
            if any(seg in low_raw for seg in ("/.ssh", "/.aws", "/etc/", "/usr/", "/root/", "/boot/", "/sys/")):
                return "system_or_external"
            p_norm = p
            if p_norm.startswith("~/") or p_norm.startswith("$HOME/") or p_norm.startswith("${HOME}/") or p_norm == "~":
                home_dir = (os.environ.get("HOME") or os.path.expanduser("~") or "/home/user").rstrip("/")
                if p_norm == "~":
                    p_norm = home_dir
                elif p_norm.startswith("~/"):
                    p_norm = home_dir + p_norm[1:]
                elif p_norm.startswith("$HOME/"):
                    p_norm = home_dir + p_norm[5:]
                elif p_norm.startswith("${HOME}/"):
                    p_norm = home_dir + p_norm[7:]
            low_tp = p_norm.lower()
            if any(seg in low_tp for seg in ("/.ssh", "/.aws", "/etc/", "/usr/", "/root/", "/boot/", "/sys/")):
                return "system_or_external"
            if ".local/share/lakshmi" in p_norm:
                return "lakshmi_state"
            if ".local/share/whitemagic" in p_norm:
                return "whitemagic_state"
            if "SharedWorkspace/drafts" in p_norm:
                return "shared_drafts"
            if "SharedWorkspace/board" in p_norm:
                return "shared_board"
            if "SharedWorkspace" in p_norm:
                return "shared_workspace"
            if ("antigravity/brain/" in p_norm and "/scratch" in p_norm) or ".gemini/antigravity/scratch" in p_norm:
                return "agy_scratch"
            _is_plugin_doc = (
                ".gemini/config/plugins/" in p_norm
                and "/hooks/" not in low_tp
                and not low_tp.endswith(("/hooks.json", "/settings.json", "/mcp_config.json"))
                and (
                    "/skills/" in p_norm
                    or "/rules/" in p_norm
                    or p_norm.endswith("/.claude-plugin/plugin.json")
                    or p_norm.endswith("/plugin.json")
                )
            )
            if (
                ".gemini/antigravity/mcp/" in p_norm
                or ".gemini/antigravity/brain/" in p_norm
                or ".gemini/antigravity/builtin/skills/" in p_norm
                or ".gemini/config/skills/" in p_norm
                or _is_plugin_doc
            ):
                return "antigravity_artifacts"
            if ".gemini/config" in p_norm or ".gemini/antigravity" in p_norm or "/.gemini/" in p_norm:
                return "gemini_config"
            if "/repos/" in p_norm or "Desktop/front burner/repos" in p_norm:
                return "repo_workspace"
            if (
                "Desktop/docs/" in p_norm
                or "Desktop/WhiteMagic" in p_norm
                or "Desktop/front burner/" in p_norm
            ):
                return "user_docs"
            if "/.local/bin/" in p_norm:
                return "local_bin"
            if p_norm.startswith("/tmp") or p_norm.startswith("/var/tmp"):
                return "tmp_scratch"
            if not os.path.isabs(p_norm) and c:
                return _classify_fb(c, "")
        if tool_name in (
            "swarm",
            "invoke_subagent",
            "send_message",
            "post_message",
            "schedule",
            "manage_task",
            "manage_subagents",
            "update_focus",
            "update_steps",
            "ask_question",
        ):
            return "control_plane"
        if tool_name == "call_mcp_tool" or tool_name.startswith("mcp_"):
            return "mcp_tool"
        return "workspace_or_other"

    scope_root_class = _classify_fb(target_path, cwd_str)

    mutates_disk = (
        cmd_mutates
        or tool_name in (
            "write_file",
            "edit_file",
            "write_to_file",
            "replace_file_content",
            "multi_replace_file_content",
            "Write",
            "Edit",
            "StrReplace",
            "mcp_whitemagic-agy-kit_fast_apply_edits",
            "mcp_agy-fast_fast_apply_edits",
        )
        or tool_name.endswith("_apply_edits")
    )
    touches_network = cmd_network or tool_name in (
        "search_web",
        "webview_browser",
        "mcp_firecrawl_firecrawl_scrape",
        "mcp_firecrawl_firecrawl_map",
        "mcp_firecrawl_firecrawl_crawl",
    )

    payload_text = str(args.get("Content") or args.get("content") or args.get("Replacement") or (cmds[0] if cmds else "") or "")
    plen = len(payload_text.encode("utf-8"))
    is_rev_draft = (
        scope_root_class in ("shared_drafts", "agy_scratch")
        and target_path.strip().lower().endswith((".md", ".json"))
    )
    if plen == 0:
        payload_bucket = "0"
    elif plen < 1024:
        payload_bucket = "small(<1KB)"
    elif plen < 25600:
        payload_bucket = "medium(<25KB)"
    elif is_rev_draft:
        if plen < 65536:
            payload_bucket = "medium(<64KB)"
        else:
            payload_bucket = "large(>=64KB)"
    else:
        payload_bucket = "large(>=25KB)"

    import hashlib
    canonical = [
        tool_name,
        exec_basename,
        flag_shape,
        scope_root_class,
        bool(mutates_disk),
        bool(touches_network),
        payload_bucket,
    ]
    pattern_hash = hashlib.sha256(
        json.dumps(canonical, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest()
    return {
        "pattern_hash": pattern_hash,
        "tool_name": tool_name,
        "exec_basename": exec_basename,
        "flag_shape": flag_shape,
        "scope_root_class": scope_root_class,
        "mutates_disk": bool(mutates_disk),
        "touches_network": bool(touches_network),
        "payload_bucket": payload_bucket,
        "non_promotable": bool(non_promotable),
        "target_path": target_path,
        "preview": (cmds[0] if cmds else target_path)[:160],
    }


def _load_xp_pattern_priors(lakshmi_dir: str, pat_db: str) -> dict:
    """Load Beta-Binomial priors with a WAL-aware freshness-validated JSON cache (<0.2ms steady-state)."""
    cache_path = os.path.join(lakshmi_dir, "pattern_priors_cache.json")
    sig_path = os.path.join(lakshmi_dir, ".pattern_priors_cache.sig")
    try:
        db_st = os.stat(pat_db)
        fresh_mtime_ns = db_st.st_mtime_ns
        wal_size = 0
        try:
            w_st = os.stat(f"{pat_db}-wal")
            if w_st.st_mtime_ns > fresh_mtime_ns:
                fresh_mtime_ns = w_st.st_mtime_ns
            wal_size = int(w_st.st_size)
        except OSError:
            pass
    except OSError:
        return {}
    expected_sig = f"{fresh_mtime_ns}:{wal_size}"
    try:
        c_st = os.stat(cache_path)
        if c_st.st_mtime_ns >= fresh_mtime_ns:
            sig_ok = True
            if os.path.isfile(sig_path):
                with open(sig_path, "r", encoding="utf-8") as sfh:
                    sig_ok = sfh.read().strip() == expected_sig
            elif wal_size > 0:
                sig_ok = False
            if sig_ok:
                with open(cache_path, "r", encoding="utf-8") as cf:
                    data = json.load(cf)
                if isinstance(data, dict):
                    return data
    except Exception:
        pass

    import sqlite3
    priors: dict = {}
    try:
        con = sqlite3.connect(f"file:{pat_db}?mode=ro", uri=True, timeout=0.05)
        try:
            for agent_id, phash, alpha, beta, n_clean, d_sess, nprom in con.execute(
                "SELECT agent_id, pattern_hash, alpha, beta, n_clean, d_sessions, non_promotable FROM patterns"
            ):
                priors[f"{agent_id}:{phash}"] = [
                    float(alpha),
                    float(beta),
                    int(n_clean),
                    int(d_sess),
                    bool(nprom),
                ]
        finally:
            con.close()
        try:
            db_st2 = os.stat(pat_db)
            fm2 = db_st2.st_mtime_ns
            ws2 = 0
            try:
                w2 = os.stat(f"{pat_db}-wal")
                if w2.st_mtime_ns > fm2:
                    fm2 = w2.st_mtime_ns
                ws2 = int(w2.st_size)
            except OSError:
                pass
            expected_sig = f"{fm2}:{ws2}"
        except OSError:
            pass
        os.makedirs(lakshmi_dir, exist_ok=True)
        tmp_path = f"{cache_path}.tmp.{os.getpid()}"
        with open(tmp_path, "w", encoding="utf-8") as tf:
            json.dump(priors, tf, separators=(",", ":"))
        os.replace(tmp_path, cache_path)
        tmp_sig = f"{sig_path}.tmp.{os.getpid()}"
        with open(tmp_sig, "w", encoding="utf-8") as sf:
            sf.write(expected_sig)
        os.replace(tmp_sig, sig_path)
    except Exception:
        pass
    return priors


def _record_xp_shadow_observation(tool_name: str, args: dict, payload: dict, cmds: list[str]) -> dict | None:
    """<3ms shadow-mode canonical skeleton + Beta-Binomial logger (never alters hard guards)."""
    if os.environ.get("WM_XP_SHADOW_OFF") == "1":
        return None
    is_test_run = os.environ.get("WM_TEST_MODE") == "1" or bool(os.environ.get("PYTEST_CURRENT_TEST", "").strip())
    if is_test_run and not (
        os.environ.get("WM_XP_SHADOW_LOG", "").strip()
        or os.environ.get("WM_LAKSHMI_DIR", "").strip()
        or os.environ.get("WM_XP_PATTERN_DB", "").strip()
    ):
        return None
    try:
        import math
        import time

        lakshmi_dir = _xp_lakshmi_dir()
        shadow_log = os.environ.get("WM_XP_SHADOW_LOG") or os.path.join(lakshmi_dir, "xp_shadow_observations.jsonl")
        if not os.environ.get("WM_LAKSHMI_DIR") and not os.environ.get("WM_XP_SHADOW_LOG") and not os.path.isdir(lakshmi_dir):
            return None

        skel = _xp_canonical_skeleton(tool_name, args, payload, cmds)
        agent_id = str(payload.get("agentId") or os.environ.get("WM_AGENT_ID") or "hydrogen-builder")
        alpha, beta, n_clean, d_sessions = 1.0, 2.0, 0, 0
        db_non_promotable = False

        pat_db = os.environ.get("WM_XP_PATTERN_DB") or os.path.join(lakshmi_dir, "pattern_ledger.db")
        priors = _load_xp_pattern_priors(lakshmi_dir, pat_db)
        row = priors.get(f"{agent_id}:{skel['pattern_hash']}")
        if row:
            alpha = max(0.01, float(row[0]))
            beta = max(0.01, float(row[1]))
            n_clean = int(row[2])
            d_sessions = int(row[3])
            db_non_promotable = bool(row[4])

        non_promotable = skel["non_promotable"] or db_non_promotable
        try:
            hooks_dir = os.path.dirname(os.path.abspath(__file__))
            if hooks_dir not in sys.path:
                sys.path.insert(0, hooks_dir)
            import lane_promoter
            s_score = lane_promoter.compute_surprise_score(
                alpha=alpha,
                beta=beta,
                n_clean=n_clean,
                touches_network=bool(skel["touches_network"]),
                payload_bucket=str(skel["payload_bucket"]),
            )
        except Exception:
            total_ab = alpha + beta
            p_fault = beta / total_ab
            std_beta = math.sqrt((alpha * beta) / ((total_ab * total_ab) * (total_ab + 1.0)))
            s_bayes = min(1.0, p_fault + 0.5 * std_beta)
            s_freq = 0.05 if n_clean >= 100 else (0.15 if n_clean >= 5 else (0.45 if n_clean >= 1 else 0.85))
            s_boundary = (
                0.75
                if (skel["touches_network"] and n_clean == 0)
                or skel["payload_bucket"] in ("large(>=25KB)", "large(>=64KB)")
                else 0.0
            )
            s_score = round(min(1.0, max(s_boundary, 0.45 * s_freq + 0.55 * s_bayes)), 4)

        req_clean = 5 if not skel["mutates_disk"] else 10
        scope_cls = str(skel.get("scope_root_class") or "")
        try:
            from lane_promoter import SAFE_WRITABLE_SCOPE_CLASSES, is_scope_promotable
            scope_ok = is_scope_promotable(scope_cls, bool(skel["mutates_disk"]))
        except Exception:
            _writable_scopes = (
                "repo_workspace",
                "shared_workspace",
                "shared_drafts",
                "shared_board",
                "agy_scratch",
                "tmp_scratch",
            )
            _safe_read_scopes = _writable_scopes + (
                "lakshmi_state",
                "whitemagic_state",
                "antigravity_artifacts",
                "user_docs",
                "local_bin",
                "control_plane",
                "mcp_tool",
            )
            scope_ok = (scope_cls in _safe_read_scopes) and (
                (not skel["mutates_disk"]) or (scope_cls in _writable_scopes)
            )
        if (
            non_promotable
            or s_score >= 0.30
            or n_clean < req_clean
            or d_sessions < 2
            or not scope_ok
        ):
            shadow_lane = "amber"
        else:
            shadow_lane = "green"

        session_id = str(
            payload.get("conversationId")
            or payload.get("conversation_id")
            or payload.get("session_id")
            or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
            or os.environ.get("WM_SESSION_ID")
            or ""
        ).strip()[:16]
        rec = {
            "ts": round(time.time(), 3),
            "agent_id": agent_id,
            "session_id": session_id,
            "pattern_hash": skel["pattern_hash"],
            "tool_name": skel["tool_name"],
            "exec_basename": skel["exec_basename"],
            "flag_shape": skel["flag_shape"],
            "scope_root_class": skel["scope_root_class"],
            "mutates_disk": skel["mutates_disk"],
            "touches_network": skel["touches_network"],
            "payload_bucket": skel["payload_bucket"],
            "non_promotable": non_promotable,
            "alpha": alpha,
            "beta": beta,
            "n_clean": n_clean,
            "d_sessions": d_sessions,
            "s_score": s_score,
            "lane": shadow_lane,
            "triage_status": "auto_green" if shadow_lane == "green" else "pending",
            "preview": skel["preview"],
        }
        line_bytes = (json.dumps(rec, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
        try:
            fd = os.open(shadow_log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        except FileNotFoundError:
            os.makedirs(os.path.dirname(shadow_log), exist_ok=True)
            fd = os.open(shadow_log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(fd, line_bytes)
        finally:
            os.close(fd)
        return rec
    except Exception:
        return None


def _evaluate_wedge_a_lane_promoter(tool_name: str, args: dict, payload: dict, cmds: list[str]) -> dict | None:
    """Opt-in Wedge A 3-lane promoter gate when WM_LANE_PROMOTER=1."""
    if os.environ.get("WM_LANE_PROMOTER") != "1":
        return None
    try:
        hooks_dir = os.path.dirname(os.path.abspath(__file__))
        if hooks_dir not in sys.path:
            sys.path.insert(0, hooks_dir)
        import lane_promoter
        return lane_promoter.evaluate_hook_payload(tool_name, args, payload, cmds)
    except Exception:
        return None


def main():
    global _CLIFF_SHIELD_MSG, _V3C_ADVISORY, _SIM_PREWARN_MSG
    _CLIFF_SHIELD_MSG = ""
    _V3C_ADVISORY = ""
    _SIM_PREWARN_MSG = ""
    host = "agy"
    event = ""
    cli_args = sys.argv[1:]
    for idx, a in enumerate(cli_args):
        if a == "--host" and idx + 1 < len(cli_args):
            host = cli_args[idx + 1].strip().lower()
        elif a.startswith("--host="):
            host = a.split("=", 1)[1].strip().lower()
        elif a == "--event" and idx + 1 < len(cli_args):
            event = cli_args[idx + 1].strip()
        elif a.startswith("--event="):
            event = a.split("=", 1)[1].strip()

    if os.environ.get("WM_AGY_BENCH_VANILLA") == "1":
        _emit_host_allow(host)
        return
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except Exception:
        _emit_host_allow(host)
        return

    if host != "agy":
        if host == "codex":
            _arm_cliff_shield(payload)
        handle_non_agy_pretool(host, event, payload)
        return

    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name") or "")
    args = tool_call.get("args") or tool_call.get("arguments") or {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            args = {"command": args}
    if not isinstance(args, dict):
        emit({"decision": "allow"})
        return

    _arm_cliff_shield(payload)
    _arm_v3c_advisory(tool_name, args, payload)
    _arm_sim_prewarn(tool_name, args, payload)

    # 1. Data-loss guard + Huginn-1 Kekkai / Muninn sim-audit neural firewall (<50ms fail-open)
    env_guard = check_env_write_guard(tool_name, args)
    if env_guard:
        emit(env_guard)
        return
    edit_ambient = check_edit_ambient_tricameral(tool_name, args)
    if edit_ambient:
        emit(edit_ambient)
        return
    large_guard = check_large_write_guard(tool_name, args)
    if large_guard:
        emit(large_guard)
        return
    lease_guard = check_edict_lease_guard(tool_name, args, payload)
    if lease_guard:
        emit(lease_guard)
        return
    cmds = extract_commands(args)
    if cmds:
        destructive_patterns = _get_destructive_patterns()
        for cmd in cmds:
            jj_guard = _check_jj_git_push_guard(cmd)
            if jj_guard:
                emit(jj_guard)
                return
            for pattern, reason in destructive_patterns:
                if pattern.search(cmd):
                    emit({
                        "decision": "force_ask",
                        "reason": f"[Data-Loss Guard] {reason}. Confirm explicitly before proceeding.",
                    })
                    return
            rl_reason = check_red_lane_push_cmd(cmd)
            if rl_reason:
                emit({"decision": "force_ask", "reason": rl_reason})
                return
            sec_label = check_secret_preflight_cmd(cmd)
            if sec_label:
                emit({
                    "decision": "force_ask",
                    "reason": (
                        f"[Secret Preflight Guard] Inline {sec_label} detected in shell command. "
                        "Use environment variables or credential shims, or confirm explicitly before proceeding."
                    ),
                })
                return
            kekkai_reason = check_huginn_kekkai_socket(cmd)
            if kekkai_reason:
                _append_kekkai_receipt(tool_name, "FORCE_ASK", True, "huginn_kekkai_veto", cmd)
                emit({"decision": "force_ask", "reason": kekkai_reason})
                return
            ioc_hit = check_citadel_ioc_cmd(cmd)
            if ioc_hit:
                _append_kekkai_receipt(tool_name, "FORCE_ASK", True, f"citadel_ioc_match:{ioc_hit}", cmd, ioc=ioc_hit)
                emit({
                    "decision": "force_ask",
                    "reason": (
                        f"[Citadel IOC Guard] Matched synced IOC signature `{ioc_hit}` in shell command/URL. "
                        "Confirm explicitly before proceeding."
                    ),
                })
                return

    if os.environ.get("WM_LANE_PROMOTER") == "1":
        lp_decision = _evaluate_wedge_a_lane_promoter(tool_name, args, payload, cmds)
        if lp_decision:
            emit(lp_decision)
            return
    _record_xp_shadow_observation(tool_name, args, payload, cmds)

    conv_id_main = str(payload.get("conversationId") or "")
    step_idx_main = int(payload.get("stepIdx") or 0)
    if conv_id_main and tool_name and tool_name != "update_steps":
        _record_work_tool_if_tracking(conv_id_main, tool_name, step_idx_main)

    # 2. Safe CLI output compression + Mid-Agent-Wait & Async >180s TTL Guards for run_command
    if tool_name == "run_command" and args.get("CommandLine"):
        async_guard = check_async_3min_ttl_guard(args, payload)
        if async_guard and async_guard.get("decision") == "force_ask":
            emit(async_guard)
            return
        rc_overwrite = {}
        if async_guard and isinstance(async_guard.get("overwrite"), dict):
            rc_overwrite.update(async_guard["overwrite"])
        rewritten = maybe_squeeze_command(str(args["CommandLine"]))
        if rewritten:
            rc_overwrite["CommandLine"] = rewritten
        clamped_wait = maybe_clamp_wait_ttl(args, payload)
        if clamped_wait is None and os.environ.get("WM_ALLOW_TTL_RISK") != "1":
            wait_ms = _to_int(args.get("WaitMsBeforeAsync"))
            if wait_ms is not None and wait_ms >= 5000:
                try:
                    _, cur_ctx, _, vitals = _resolve_lakshmi_context(payload)
                    ttl_f = None
                    if isinstance(vitals, dict):
                        raw_ttl = vitals.get("ttl_remaining_sec")
                        if isinstance(raw_ttl, bool):
                            raw_ttl = None
                        if isinstance(raw_ttl, (int, float)):
                            ttl_f = float(raw_ttl)
                        elif isinstance(raw_ttl, str) and raw_ttl.strip():
                            ttl_f = float(raw_ttl.strip())
                    if cur_ctx >= 100_000 and ttl_f is not None and 0 < ttl_f < 75:
                        clamped_wait = 2000
                except Exception:
                    pass
        if clamped_wait is not None:
            rc_overwrite["WaitMsBeforeAsync"] = clamped_wait
        if rc_overwrite:
            emit({"decision": "allow", "overwrite": rc_overwrite})
            return

    # 3. read_file self-heal, missing-path hints, anti-bloat & cache-cliff guard
    if tool_name == "read_file":
        emit(handle_read_file(args, payload))
        return

    # 3b. manage_task(status) & schedule() anti-poll loop breakers
    if tool_name == "manage_task":
        emit(handle_manage_task(args, payload))
        return
    if tool_name == "schedule":
        emit(handle_schedule(args, payload))
        return

    # 3c. Orchestrator & /swarm guardrails
    if tool_name in ("swarm", "post_message", "invoke_subagent"):
        emit(handle_swarm_and_subagent(tool_name, args, payload))
        return
    if tool_name == "mcp_grok_grok_dispatch":
        emit(handle_grok_dispatch(args, payload))
        return

    # 3d. Lakshmi Browser Efficiency & Solo update_steps guards
    if tool_name == "webview_browser":
        emit(handle_webview_browser(args, payload))
        return
    if tool_name == "update_steps":
        emit(handle_update_steps(args, payload))
        return

    # 3e. call_mcp_tool Precondition guard (colab lease collision + ServerName/ToolName/Arguments shape + cua/colab timeout hygiene)
    if tool_name == "call_mcp_tool":
        emit(handle_call_mcp_tool(args, payload))
        return
    if tool_name == "mcp_cua_cua_dispatch":
        to_dec = _check_cua_colab_timeout_hygiene("cua", "cua_dispatch", args)
        if to_dec is not None:
            emit(to_dec)
            return

    # 4. WhiteMagic, Research Engine & Firecrawl MCP auto-budget & read-only write guard
    _tl_main = tool_name.strip().lower()
    if tool_name in (
        "mcp_whitemagic_session_continuity",
        "mcp_whitemagic_memory_recall",
        "mcp_whitemagic_whitemagic_gen3_session_continuity",
        "mcp_whitemagic_whitemagic_gen3_memory_recall",
        "mcp_wm-research-engine_research_hunt",
        "mcp_firecrawl_firecrawl_scrape",
    ) or _tl_main in _WHITEMAGIC_WRITE_TOOLS or (
        _tl_main.startswith("mcp_whitemagic_")
        and any(_tl_main == f"mcp_whitemagic_{wt}" or _tl_main.endswith(f"_{wt}") for wt in _WHITEMAGIC_WRITE_TOOLS)
    ):
        emit(handle_whitemagic_mcp(tool_name, args))
        return

    emit({"decision": "allow"})


if __name__ == "__main__":
    main()
