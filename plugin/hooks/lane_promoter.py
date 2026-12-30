#!/usr/bin/env python3
"""Wedge A Headless 3-Lane Surprise-Gated Promoter, Clock-In Taint Wall & B2D Bridge.

Pure Python stdlib (python3 -S -B compatible, <3ms evaluation fast-path).
No RPG/FFX/KH UI bloat — pure headless systems security & epistemic primitives:
  - GREEN: silent auto-exec (non-Red, in-scope, non_promotable==False, >=N clean runs
    across >=2 distinct sessions with 0 recent faults, on_clock provenance, Catuskoti==K1,
    s_score < 0.30, non-critical Lakshmi regime).
  - AMBER: batched headless triage (once/promote_hint/deny) + Maker!=Checker exit-0
    post-tool promotion into Beta(alpha, beta) & n_clean.
  - RED: hard stop requiring signed attenuated MandalaPass (jti, scope_root,
    allowed_operations, ttl_s, max_spend_usdc, replay ledger check) — never bypassable
    by familiarity or --dangerously-skip-permissions.
  - Clock-In Taint Wall: one-way quarantine of off_clock provenance on clock-in.
  - B2D whitemagic-pay Unification: MandalaPass <-> x402 SpendGrant + wm.pcpe.v1 /
    continuity-receipt bridge helpers.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import shlex
import sqlite3
import time
from typing import Any, Mapping
from urllib.parse import urlsplit
import uuid

READ_CLEAN_THRESHOLD = 5
MUTATING_CLEAN_THRESHOLD = 10
MIN_DISTINCT_SESSIONS = 2
GREEN_SURPRISE_MAX = 0.30
MAX_PAYMENT_REQUIRED_B64_BYTES = 6656  # P6 6.5 KiB ceiling (< 8,192 B nginx/aiohttp limit)

SUPPORTED_PCPE_ALGS = frozenset({-8, -19, -50})
SUPPORTED_PAYMENT_PROTOCOLS = frozenset({"x402/v2", "mpp"})

DEFAULT_EGRESS_ALLOWLIST = frozenset(
    {
        "127.0.0.1",
        "localhost",
        "::1",
        "mcp.whitemagic.dev",
        "whitemagic.dev",
        "www.whitemagic.dev",
        "github.com",
        "api.github.com",
        "pypi.org",
        "registry.npmjs.org",
    }
)

SAFE_SCOPE_CLASSES = frozenset(
    {
        "repo_workspace",
        "shared_workspace",
        "shared_drafts",
        "shared_board",
        "agy_scratch",
        "tmp_scratch",
        "lakshmi_state",
        "whitemagic_state",
        "antigravity_artifacts",
        "user_docs",
        "local_bin",
        "control_plane",
        "mcp_tool",
    }
)

SAFE_WRITABLE_SCOPE_CLASSES = frozenset(
    {
        "repo_workspace",
        "shared_workspace",
        "shared_drafts",
        "shared_board",
        "agy_scratch",
        "tmp_scratch",
    }
)


def is_scope_promotable(scope_root_class: str, mutates_disk: bool) -> bool:
    """Return True iff scope_root_class is safe for GREEN auto-exec (stricter when mutating disk)."""
    return (scope_root_class in SAFE_SCOPE_CLASSES) and (
        (not mutates_disk) or (scope_root_class in SAFE_WRITABLE_SCOPE_CLASSES)
    )

_CONTROL_PLANE_TOOLS = frozenset(
    {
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
    }
)

SAFE_ENV_SUFFIXES = frozenset({"example", "sample", "template", "dist", "schema"})

_SHELL_RUNNERS = frozenset({"bash", "sh", "zsh", "dash", "fish"})
_INLINE_EVAL_RUNNERS = frozenset({"python", "python3", "node", "perl", "ruby"})
_SHELL_SCRIPT_WRAPPERS = frozenset(
    {
        "set",
        "source",
        ".",
        "exec",
        "for",
        "while",
        "until",
        "if",
        "case",
        "xargs",
        "cd",
        "&&",
        "||",
        ";",
        "|",
        "",
    }
)
_NON_PROMOTABLE_REMOTE_VERBS = frozenset(
    {
        "colab:execute_code",
        "colab:create_runtime",
        "colab:delete_runtime",
        "colab:create_session",
        "colab:delete_session",
    }
)
_BENIGN_REDIRECT_PATTERNS = (
    "&>/dev/null",
    "2>/dev/null",
    "1>/dev/null",
    ">/dev/null",
    "2>&1",
    "1>&2",
    ">&2",
    ">&1",
)


def _is_env_assignment(tok: str) -> bool:
    """Return True iff tok matches ^[A-Za-z_][A-Za-z0-9_]*=."""
    if "=" not in tok:
        return False
    name = tok.split("=", 1)[0]
    if not name:
        return False
    c0 = name[0]
    if not (c0.isascii() and (c0.isalpha() or c0 == "_")):
        return False
    return all(ch.isascii() and (ch.isalnum() or ch == "_") for ch in name[1:])


def _strip_cmd_wrappers(raw_toks: list[str]) -> tuple[int, bool]:
    """Iteratively unwrap leading env assignments and command wrappers.

    Returns (idx, wrapper_non_promotable).
    """
    idx = 0
    n = len(raw_toks)
    wrapper_non_promotable = False
    while idx < n:
        tok = raw_toks[idx]
        if _is_env_assignment(tok):
            if "$(" in tok or "`" in tok:
                wrapper_non_promotable = True
            idx += 1
            continue
        base = os.path.basename(tok)
        if base == "env":
            idx += 1
            while idx < n:
                ft = raw_toks[idx]
                if ft == "--":
                    idx += 1
                    break
                if ft in ("-i", "-0", "--ignore-environment", "--null", "-v", "--debug"):
                    idx += 1
                elif ft.startswith(
                    ("--unset=", "--chdir=", "--default-signal", "--ignore-signal", "--block-signal")
                ):
                    idx += 1
                elif ft in ("-u", "-C", "-P", "--unset", "--chdir"):
                    idx += 2 if idx + 1 < n else 1
                elif len(ft) > 2 and ft[:2] in ("-u", "-C", "-P"):
                    idx += 1
                elif ft in ("-S", "--split-string"):
                    wrapper_non_promotable = True
                    idx += 2 if idx + 1 < n else 1
                elif ft.startswith(("-S", "--split-string=")):
                    wrapper_non_promotable = True
                    idx += 1
                elif ft.startswith("-") and ft != "-":
                    wrapper_non_promotable = True
                    idx += 1
                else:
                    break
            continue
        if base == "nice":
            idx += 1
            while idx < n:
                ft = raw_toks[idx]
                if ft == "--":
                    idx += 1
                    break
                if ft in ("-n", "--adjustment"):
                    idx += 2 if idx + 1 < n else 1
                elif ft.startswith("--adjustment=") or (len(ft) > 2 and ft[:2] == "-n"):
                    idx += 1
                elif (
                    len(ft) >= 2
                    and ft[0] == "-"
                    and (ft[1:].isdigit() or (ft[1] == "+" and len(ft) >= 3 and ft[2:].isdigit()))
                ):
                    idx += 1
                else:
                    break
            continue
        if base == "command":
            p = idx + 1
            is_query = False
            while p < n:
                ft = raw_toks[p]
                if ft == "--":
                    break
                if ft in ("-v", "-V") or (
                    ft.startswith("-") and not ft.startswith("--") and ("v" in ft[1:] or "V" in ft[1:])
                ):
                    is_query = True
                    break
                if ft.startswith("-"):
                    p += 1
                else:
                    break
            if is_query:
                break
            idx += 1
            while idx < n:
                ft = raw_toks[idx]
                if ft == "--":
                    idx += 1
                    break
                if ft == "-p":
                    idx += 1
                else:
                    break
            continue
        if base == "nohup":
            idx += 1
            if idx < n and raw_toks[idx] == "--":
                idx += 1
            continue
        if base == "timeout":
            idx += 1
            while idx < n:
                ft = raw_toks[idx]
                if ft == "--":
                    idx += 1
                    break
                if ft in ("-v", "--verbose", "--foreground", "--preserve-status"):
                    idx += 1
                elif ft.startswith(("--kill-after=", "--signal=")):
                    idx += 1
                elif ft in ("-k", "-s", "--kill-after", "--signal"):
                    idx += 2 if idx + 1 < n else 1
                elif len(ft) > 2 and ft[:2] in ("-k", "-s"):
                    idx += 1
                else:
                    break
            if idx < n:
                idx += 1  # positional duration token
            continue
        if base == "stdbuf":
            idx += 1
            while idx < n:
                ft = raw_toks[idx]
                if ft == "--":
                    idx += 1
                    break
                if ft in ("-i", "-o", "-e"):
                    idx += 2 if idx + 1 < n else 1
                elif ft.startswith(("--input=", "--output=", "--error=")):
                    idx += 1
                elif len(ft) > 2 and ft[:2] in ("-i", "-o", "-e"):
                    idx += 1
                else:
                    break
            continue
        if base == "time":
            idx += 1
            while idx < n:
                ft = raw_toks[idx]
                if ft == "--":
                    idx += 1
                    break
                if ft in ("-p", "-v", "-q", "--portability", "--verbose", "--quiet"):
                    idx += 1
                elif ft.startswith(("--format=", "--output=")):
                    idx += 1
                elif ft in ("-f", "-o"):
                    idx += 2 if idx + 1 < n else 1
                elif len(ft) > 2 and ft[:2] in ("-f", "-o"):
                    idx += 1
                else:
                    break
            continue
        if base == "ionice":
            idx += 1
            while idx < n:
                ft = raw_toks[idx]
                if ft == "--":
                    idx += 1
                    break
                if ft in ("-t", "--ignore"):
                    idx += 1
                elif ft.startswith(("--class=", "--classdata=")):
                    idx += 1
                elif ft in ("-c", "-n"):
                    idx += 2 if idx + 1 < n else 1
                elif len(ft) > 2 and ft[:2] in ("-c", "-n"):
                    idx += 1
                else:
                    break
            continue
        if base == "setsid":
            idx += 1
            while idx < n:
                ft = raw_toks[idx]
                if ft == "--":
                    idx += 1
                    break
                if ft in ("-c", "-f", "-w", "--ctty", "--fork", "--wait"):
                    idx += 1
                else:
                    break
            continue
        if base == "taskset":
            idx += 1
            saw_cpu_list = False
            while idx < n:
                ft = raw_toks[idx]
                if ft == "--":
                    idx += 1
                    break
                if ft in ("-p", "--pid"):
                    idx += 1
                elif ft == "--cpu-list":
                    saw_cpu_list = True
                    idx += 1
                elif ft == "-c":
                    saw_cpu_list = True
                    idx += 2 if idx + 1 < n else 1
                elif len(ft) > 2 and ft[:2] == "-c":
                    saw_cpu_list = True
                    idx += 1
                else:
                    break
            if not saw_cpu_list and idx + 1 < n and not raw_toks[idx].startswith("-"):
                idx += 1  # mask token
            continue
        if base == "exec":
            wrapper_non_promotable = True
            idx += 1
            while idx < n:
                ft = raw_toks[idx]
                if ft == "--":
                    idx += 1
                    break
                if ft in ("-c", "-l"):
                    idx += 1
                elif ft == "-a":
                    idx += 2 if idx + 1 < n else 1
                elif len(ft) > 2 and ft[:2] == "-a":
                    idx += 1
                else:
                    break
            continue
        break
    return idx, wrapper_non_promotable


def _unfold_and_scan_shell(cmd: str) -> tuple[str, bool, bool, bool]:
    """Unfold backslash-newline continuations and scan outside quotes for script/chaining hazards.

    Returns (unfolded_cmd, has_unquoted_newline, has_unquoted_cmd_subst, has_unquoted_chain_op).
    """
    unfolded_chars: list[str] = []
    outer_chars: list[str] = []
    in_sq = False
    in_dq = False
    has_unquoted_nl = False
    has_cmd_subst = False
    n = len(cmd)
    i = 0
    while i < n:
        ch = cmd[i]
        if ch == "\\" and not in_sq:
            if i + 1 < n and cmd[i + 1] == "\n":
                unfolded_chars.append(" ")
                outer_chars.append(" ")
                i += 2
                continue
            if i + 2 < n and cmd[i + 1] == "\r" and cmd[i + 2] == "\n":
                unfolded_chars.append(" ")
                outer_chars.append(" ")
                i += 3
                continue
            if i + 1 < n:
                unfolded_chars.append(ch)
                unfolded_chars.append(cmd[i + 1])
                outer_chars.append(" ")
                outer_chars.append(" ")
                i += 2
                continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
            unfolded_chars.append(ch)
            outer_chars.append(" ")
            i += 1
            continue
        if ch == '"' and not in_sq:
            in_dq = not in_dq
            unfolded_chars.append(ch)
            outer_chars.append(" ")
            i += 1
            continue
        unfolded_chars.append(ch)
        if not in_sq:
            if ch == "`" or (ch == "$" and i + 1 < n and cmd[i + 1] == "("):
                has_cmd_subst = True
        if in_sq or in_dq:
            outer_chars.append(" ")
        else:
            if ch == "\n":
                has_unquoted_nl = True
            outer_chars.append(ch)
        i += 1

    outer_cleaned = "".join(outer_chars)
    for pat in _BENIGN_REDIRECT_PATTERNS:
        outer_cleaned = outer_cleaned.replace(pat, " ")
    has_chain_op = (
        ("&&" in outer_cleaned)
        or ("||" in outer_cleaned)
        or (";" in outer_cleaned)
        or ("|" in outer_cleaned)
        or ("&" in outer_cleaned)
    )
    return "".join(unfolded_chars), has_unquoted_nl, has_cmd_subst, has_chain_op


def _has_real_output_redirect(first_line: str) -> bool:
    """Detect real output redirection on first_line outside quotes and benign fd/null redirects."""
    if ">" not in first_line:
        return False
    out: list[str] = []
    in_sq = False
    in_dq = False
    escaped = False
    for ch in first_line:
        if escaped:
            escaped = False
            out.append(" ")
            continue
        if ch == "\\" and not in_sq:
            escaped = True
            out.append(" ")
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
            out.append(" ")
            continue
        if ch == '"' and not in_sq:
            in_dq = not in_dq
            out.append(" ")
            continue
        out.append(" " if (in_sq or in_dq) else ch)
    cleaned = "".join(out)
    for pat in _BENIGN_REDIRECT_PATTERNS:
        cleaned = cleaned.replace(pat, " ")
    return ">" in cleaned


def _is_row_non_promotable(
    exec_basename: str,
    flag_shape: str,
    existing_non_prom: bool = False,
    tool_name: str = "",
) -> bool:
    """Derive whether a ledger/shadow row violates non_promotable invariants."""
    if existing_non_prom:
        return True
    eb_low = str(exec_basename or "").lower()
    if eb_low in _NON_PROMOTABLE_REMOTE_VERBS:
        return True
    if eb_low == "swarm:kill":
        return True
    if tool_name == "swarm" and eb_low == "kill":
        return True
    if tool_name == "manage_subagents" and eb_low in ("kill", "kill_all"):
        return True
    if exec_basename in _SHELL_SCRIPT_WRAPPERS or exec_basename in _PRIV_ESCALATION_BINS:
        return True
    if exec_basename in _SHELL_RUNNERS or exec_basename in _INLINE_EVAL_RUNNERS:
        toks = flag_shape.split()
        if any(t in ("-", "-c", "-e", "-lc", "-ic") for t in toks):
            return True
    return False
_EXCLUDED_FLAG_SHAPE_KEYS = frozenset(
    {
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
    }
)
_PRIV_ESCALATION_BINS = frozenset({"eval", "sudo", "su", "doas"})
_NETWORK_BINS = frozenset({"curl", "wget", "ssh", "scp", "rsync", "gh", "nc", "ncat", "socat", "telnet", "ftp"})
_MUTATING_BINS = frozenset({"rm", "mv", "cp", "mkdir", "touch", "tee", "sed", "chmod", "chown"})
_MUTATING_TOOLS = frozenset(
    {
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
    }
)
_NETWORK_TOOLS = frozenset(
    {
        "search_web",
        "webview_browser",
        "mcp_firecrawl_firecrawl_scrape",
        "mcp_firecrawl_firecrawl_map",
        "mcp_firecrawl_firecrawl_crawl",
    }
)

# Precompiled regexes (lazily initialized on first match)
_RE_CACHE: dict[str, re.Pattern[str]] = {}
# In-process WAL-aware freshness-keyed cache: {db_path_str: ((fresh_mtime_ns, wal_size), snapshot_dict)}
_MEM_SNAPSHOT_CACHE: dict[str, tuple[tuple[int, int], dict[str, Any]]] = {}


def _rx(name: str, pattern: str, flags: int = 0) -> re.Pattern[str]:
    pat = _RE_CACHE.get(name)
    if pat is None:
        pat = re.compile(pattern, flags)
        _RE_CACHE[name] = pat
    return pat


def default_lakshmi_dir(lakshmi_dir: str | Path | None = None) -> Path:
    if lakshmi_dir is not None:
        return Path(lakshmi_dir).expanduser()
    env = os.environ.get("WM_LAKSHMI_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    return Path.home() / ".local" / "share" / "lakshmi"


def pattern_db_path(lakshmi_dir: str | Path | None = None) -> Path:
    if lakshmi_dir is None:
        env_db = os.environ.get("WM_XP_PATTERN_DB", "").strip()
        if env_db:
            return Path(env_db).expanduser()
    return default_lakshmi_dir(lakshmi_dir) / "pattern_ledger.db"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _connect_rw(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path, timeout=2.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL;")
    con.execute("PRAGMA synchronous=NORMAL;")
    return con


def ensure_ledger_schema(lakshmi_dir: str | Path | None = None) -> Path:
    """Create pattern_ledger.db and Wedge A extension tables if missing."""
    db_path = pattern_db_path(lakshmi_dir)
    con = _connect_rw(db_path)
    try:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS patterns (
                agent_id TEXT NOT NULL,
                pattern_hash TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                exec_basename TEXT NOT NULL,
                flag_shape TEXT NOT NULL,
                scope_root_class TEXT NOT NULL,
                mutates_disk INTEGER NOT NULL DEFAULT 0,
                touches_network INTEGER NOT NULL DEFAULT 0,
                payload_bucket TEXT NOT NULL,
                alpha REAL NOT NULL DEFAULT 1.0,
                beta REAL NOT NULL DEFAULT 2.0,
                n_clean INTEGER NOT NULL DEFAULT 0,
                d_sessions INTEGER NOT NULL DEFAULT 0,
                non_promotable INTEGER NOT NULL DEFAULT 0,
                last_session_id TEXT,
                last_lane TEXT NOT NULL DEFAULT 'amber',
                last_s_score REAL NOT NULL DEFAULT 0.5,
                promoted_at TEXT,
                updated_at TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (agent_id, pattern_hash)
            );
            CREATE TABLE IF NOT EXISTS shadow_observations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                session_id TEXT,
                pattern_hash TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                exec_basename TEXT NOT NULL,
                flag_shape TEXT NOT NULL,
                scope_root_class TEXT NOT NULL,
                mutates_disk INTEGER NOT NULL,
                touches_network INTEGER NOT NULL,
                payload_bucket TEXT NOT NULL,
                non_promotable INTEGER NOT NULL,
                s_score REAL NOT NULL,
                lane TEXT NOT NULL,
                triage_status TEXT NOT NULL DEFAULT 'pending',
                preview TEXT
            );
            CREATE TABLE IF NOT EXISTS pattern_session_days (
                agent_id TEXT NOT NULL,
                pattern_hash TEXT NOT NULL,
                session_date TEXT NOT NULL,
                PRIMARY KEY (agent_id, pattern_hash, session_date)
            );
            CREATE TABLE IF NOT EXISTS posture_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                posture TEXT NOT NULL DEFAULT 'off_clock',
                taint_wall_epoch INTEGER NOT NULL DEFAULT 1,
                last_transition_at TEXT NOT NULL,
                last_transition_ts REAL NOT NULL,
                quarantined_count INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS pattern_provenance (
                agent_id TEXT NOT NULL,
                pattern_hash TEXT NOT NULL,
                on_clock_n_clean INTEGER NOT NULL DEFAULT 0,
                on_clock_d_sessions INTEGER NOT NULL DEFAULT 0,
                off_clock_n_clean INTEGER NOT NULL DEFAULT 0,
                tainted INTEGER NOT NULL DEFAULT 0,
                quarantined_epoch INTEGER NOT NULL DEFAULT 0,
                recent_faults INTEGER NOT NULL DEFAULT 0,
                last_catuskoti TEXT NOT NULL DEFAULT 'K4',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (agent_id, pattern_hash)
            );
            CREATE TABLE IF NOT EXISTS pattern_sessions (
                agent_id TEXT NOT NULL,
                pattern_hash TEXT NOT NULL,
                session_id TEXT NOT NULL,
                posture TEXT NOT NULL,
                clean_runs INTEGER NOT NULL DEFAULT 0,
                first_seen_at TEXT NOT NULL,
                PRIMARY KEY (agent_id, pattern_hash, session_id, posture)
            );
            CREATE TABLE IF NOT EXISTS amber_triage_queue (
                triage_id TEXT PRIMARY KEY,
                agent_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                pattern_hash TEXT NOT NULL,
                posture TEXT NOT NULL,
                catuskoti TEXT NOT NULL,
                s_score REAL NOT NULL,
                reasons_json TEXT NOT NULL,
                preview TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                action TEXT,
                checker_id TEXT,
                taint_epoch INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                resolved_at TEXT
            );
            CREATE TABLE IF NOT EXISTS mandala_replay_ledger (
                jti TEXT PRIMARY KEY,
                pass_id TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                operation TEXT NOT NULL,
                spend_usdc REAL NOT NULL DEFAULT 0.0,
                status TEXT NOT NULL DEFAULT 'consumed',
                consumed_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS kernel_verifier_receipts (
                receipt_digest TEXT PRIMARY KEY,
                agent_id TEXT NOT NULL,
                pattern_hash TEXT NOT NULL,
                checker_id TEXT NOT NULL,
                observer TEXT NOT NULL,
                verdict TEXT NOT NULL,
                scope_ok INTEGER NOT NULL,
                beta_delta REAL NOT NULL,
                violations_json TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                scitt_statement_sha256 TEXT NOT NULL DEFAULT '',
                scitt_chain_head TEXT NOT NULL DEFAULT '',
                effect_assurance_sha256 TEXT NOT NULL DEFAULT '',
                effect_check_sha256 TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS taint_quarantine_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                epoch INTEGER NOT NULL,
                agent_id TEXT NOT NULL,
                pattern_hash TEXT NOT NULL,
                reason TEXT NOT NULL,
                quarantined_at TEXT NOT NULL
            );
            """
        )
        existing_kvr_cols = {
            str(r[1])
            for r in con.execute("PRAGMA table_info(kernel_verifier_receipts)").fetchall()
        }
        for col_name in (
            "scitt_statement_sha256",
            "scitt_chain_head",
            "effect_assurance_sha256",
            "effect_check_sha256",
        ):
            if col_name not in existing_kvr_cols:
                con.execute(
                    f"ALTER TABLE kernel_verifier_receipts ADD COLUMN {col_name} TEXT NOT NULL DEFAULT ''"
                )
        row = con.execute("SELECT 1 FROM posture_state WHERE id=1").fetchone()
        if row is None:
            now_iso = _now_iso()
            con.execute(
                "INSERT INTO posture_state (id, posture, taint_wall_epoch, last_transition_at, last_transition_ts, quarantined_count) VALUES (1, 'off_clock', 1, ?, ?, 0)",
                (now_iso, time.time()),
            )
        con.commit()
    finally:
        con.close()
    _invalidate_cache(db_path)
    return db_path


def _db_freshness_key(db_path: Path) -> tuple[int, int]:
    """Return (max(db_mtime_ns, wal_mtime_ns), wal_size) so WAL writes invalidate caches immediately."""
    st = os.stat(db_path)
    fresh_mtime_ns = st.st_mtime_ns
    wal_size = 0
    try:
        wst = os.stat(f"{db_path}-wal")
        if wst.st_mtime_ns > fresh_mtime_ns:
            fresh_mtime_ns = wst.st_mtime_ns
        wal_size = int(wst.st_size)
    except OSError:
        pass
    return (fresh_mtime_ns, wal_size)


def refresh_pattern_priors_cache(db_path: Path, lakshmi_dir: str | Path | None = None) -> bool:
    """Atomically refresh pattern_priors_cache.json from SQLite (or unlink on failure)."""
    priors: dict[str, list[Any]] = {}
    targets: list[Path] = [db_path.parent]
    try:
        ldir = default_lakshmi_dir(lakshmi_dir)
        if ldir != db_path.parent and ldir.is_dir():
            targets.append(ldir)
    except Exception:
        pass

    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.5)
        try:
            has_tbl = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='patterns'"
            ).fetchone()
            if has_tbl:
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

        fresh_mtime_ns, wal_size = _db_freshness_key(db_path)
        sig_text = f"{fresh_mtime_ns}:{wal_size}"
        payload_text = json.dumps(priors, separators=(",", ":"))
        for tdir in targets:
            tdir.mkdir(parents=True, exist_ok=True)
            cache_path = tdir / "pattern_priors_cache.json"
            sig_path = tdir / ".pattern_priors_cache.sig"
            tmp_cache = tdir / f".pattern_priors_cache.json.tmp.{os.getpid()}"
            tmp_sig = tdir / f".pattern_priors_cache.sig.tmp.{os.getpid()}"
            with open(tmp_cache, "w", encoding="utf-8") as fh:
                fh.write(payload_text)
            os.replace(tmp_cache, cache_path)
            with open(tmp_sig, "w", encoding="utf-8") as sfh:
                sfh.write(sig_text)
            os.replace(tmp_sig, sig_path)
        return True
    except Exception:
        for tdir in targets:
            for fname in ("pattern_priors_cache.json", ".pattern_priors_cache.sig"):
                try:
                    (tdir / fname).unlink(missing_ok=True)
                except OSError:
                    pass
        return False


def _invalidate_cache(db_path: Path) -> None:
    _MEM_SNAPSHOT_CACHE.pop(str(db_path), None)
    refresh_pattern_priors_cache(db_path)


def _load_snapshot_fast(lakshmi_dir: str | Path | None = None) -> dict[str, Any]:
    """Load priors, provenance, posture, and active triage tickets with WAL-aware cache (<0.1ms warm)."""
    db_path = pattern_db_path(lakshmi_dir)
    key = str(db_path)
    try:
        freshness = _db_freshness_key(db_path)
    except OSError:
        return {
            "posture": "off_clock",
            "taint_wall_epoch": 1,
            "patterns": {},
            "provenance": {},
            "triage_tickets": {},
        }

    cached = _MEM_SNAPSHOT_CACHE.get(key)
    if cached is not None and cached[0] == freshness:
        return cached[1]

    snap: dict[str, Any] = {
        "posture": "off_clock",
        "taint_wall_epoch": 1,
        "patterns": {},
        "provenance": {},
        "triage_tickets": {},
    }
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.05)
        try:
            tables = {
                r[0]
                for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "posture_state" in tables:
                prow = con.execute(
                    "SELECT posture, taint_wall_epoch FROM posture_state WHERE id=1"
                ).fetchone()
                if prow:
                    snap["posture"] = str(prow[0] or "off_clock")
                    snap["taint_wall_epoch"] = int(prow[1] or 1)
            if "patterns" in tables:
                for row in con.execute(
                    "SELECT agent_id, pattern_hash, alpha, beta, n_clean, d_sessions, non_promotable FROM patterns"
                ):
                    snap["patterns"][f"{row[0]}:{row[1]}"] = (
                        float(row[2]),
                        float(row[3]),
                        int(row[4]),
                        int(row[5]),
                        bool(row[6]),
                    )
            if "pattern_provenance" in tables:
                for row in con.execute(
                    "SELECT agent_id, pattern_hash, on_clock_n_clean, on_clock_d_sessions, off_clock_n_clean, tainted, quarantined_epoch, recent_faults, last_catuskoti FROM pattern_provenance"
                ):
                    snap["provenance"][f"{row[0]}:{row[1]}"] = {
                        "on_clock_n_clean": int(row[2]),
                        "on_clock_d_sessions": int(row[3]),
                        "off_clock_n_clean": int(row[4]),
                        "tainted": bool(row[5]),
                        "quarantined_epoch": int(row[6]),
                        "recent_faults": int(row[7]),
                        "last_catuskoti": str(row[8] or "K4"),
                    }
            if "amber_triage_queue" in tables:
                for row in con.execute(
                    "SELECT triage_id, agent_id, pattern_hash, action, taint_epoch FROM amber_triage_queue WHERE status IN ('approved_once', 'promote_hint') ORDER BY created_at ASC"
                ):
                    pk = f"{row[1]}:{row[2]}"
                    if pk not in snap["triage_tickets"]:
                        snap["triage_tickets"][pk] = {
                            "triage_id": str(row[0]),
                            "action": str(row[3]),
                            "taint_epoch": int(row[4]),
                        }
        finally:
            con.close()
    except Exception:
        pass
    _MEM_SNAPSHOT_CACHE[key] = (freshness, snap)
    return snap


# ---------------------------------------------------------------------------
# Canonical Pattern Skeleton & Anti-Rubber-Stamp Classifier
# ---------------------------------------------------------------------------

def extract_commands(args: Mapping[str, Any]) -> list[str]:
    cmds: list[str] = []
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


def _shlex_split_safe(cmd: str) -> list[str]:
    try:
        return shlex.split(cmd)
    except ValueError:
        return cmd.split()


_SENSITIVE_PATH_FRAGMENTS = (
    ".ssh",
    "id_ed25519",
    "id_rsa",
    "id_ecdsa",
    ".aws",
    ".gnupg",
    "/etc/",
    "/usr/",
    "/root/",
    "/boot/",
    "/sys/",
)

_SENSITIVE_SCOPE_MARKERS = (
    "/.ssh",
    "~/.ssh",
    ".ssh/",
    "id_ed25519",
    "id_rsa",
    "id_ecdsa",
    "/.aws",
    "~/.aws",
    ".aws/",
    "/.gnupg",
    "~/.gnupg",
    ".gnupg/",
    "/etc/",
    "/usr/",
    "/root/",
    "/boot/",
    "/sys/",
)


_SENSITIVE_EXACT_FILENAMES = frozenset(
    {
        ".netrc",
        ".npmrc",
        ".pypirc",
        "credentials",
        "secrets",
        "oauth_token",
        "auth_token",
        "access_token",
        "refresh_token",
    }
)
_SENSITIVE_FILE_EXTS = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".secret",
    ".secrets",
    ".cred",
    ".creds",
)
_SENSITIVE_CONFIG_EXTS = frozenset(
    {"json", "yaml", "yml", "toml", "ini", "txt", "conf", "cfg", "db", "sqlite"}
)
_SENSITIVE_STEM_EXACT = frozenset({"token", "tokens", "creds"})
_SENSITIVE_STEM_MARKERS = (
    "oauth",
    "credential",
    "secret",
    "passwd",
    "password",
    "private_key",
    "privkey",
    "api_key",
    "apikey",
    "auth_token",
    "access_token",
    "refresh_token",
    "id_token",
    "bearer_token",
)


def _is_sensitive_filename(p_norm: str) -> bool:
    base = p_norm.rstrip("/").rsplit("/", 1)[-1].lower()
    if not base:
        return False
    if base == ".env":
        return True
    if base.startswith(".env."):
        suffix = base.rsplit(".", 1)[-1]
        return suffix not in SAFE_ENV_SUFFIXES
    if base in _SENSITIVE_EXACT_FILENAMES:
        return True
    if base.endswith(_SENSITIVE_FILE_EXTS):
        return True
    if "." in base:
        stem, ext = base.rsplit(".", 1)
        if ext in _SENSITIVE_CONFIG_EXTS and (
            stem in _SENSITIVE_STEM_EXACT
            or any(m in stem for m in _SENSITIVE_STEM_MARKERS)
        ):
            return True
    return False


def _normalize_home_prefix(p: str) -> str:
    if p.startswith("~/") or p.startswith("$HOME/") or p.startswith("${HOME}/") or p == "~":
        home_dir = os.environ.get("HOME") or os.path.expanduser("~")
        if not home_dir or home_dir == "~":
            home_dir = "/home/user"
        home_dir = home_dir.rstrip("/")
        if p == "~":
            return home_dir
        if p.startswith("~/"):
            return home_dir + p[1:]
        if p.startswith("$HOME/"):
            return home_dir + p[5:]
        if p.startswith("${HOME}/"):
            return home_dir + p[7:]
    return p


def _extract_all_paths_from_cmd(cmd: str) -> list[str]:
    raw_toks = _shlex_split_safe(cmd.strip())
    idx, _ = _strip_cmd_wrappers(raw_toks)
    out: list[str] = []
    arg_toks = raw_toks[idx + 1 :]
    for tok in arg_toks:
        cleaned = tok.strip("'\",;")
        low = cleaned.lower()
        if not cleaned:
            continue
        if (
            any(frag in low for frag in _SENSITIVE_PATH_FRAGMENTS)
            or (cleaned.startswith("/") and len(cleaned) > 2)
            or cleaned.startswith("~/")
            or cleaned.startswith("$HOME/")
            or cleaned.startswith("${HOME}/")
        ):
            out.append(cleaned)
    if idx < len(raw_toks):
        head = raw_toks[idx].strip("'\",;")
        if (
            head.startswith("/")
            and len(head) > 2
            and not head.startswith(("/bin/", "/usr/bin/", "/usr/local/bin/", "/sbin/", "/usr/sbin/"))
        ) or head.startswith("~/") or head.startswith("$HOME/") or head.startswith("${HOME}/"):
            out.append(head)
    return out


def _extract_leading_abs_path_from_cmd(cmd0: str) -> str:
    all_paths = _extract_all_paths_from_cmd(cmd0)
    for p in all_paths:
        if any(frag in p.lower() for frag in _SENSITIVE_PATH_FRAGMENTS):
            return p
    return all_paths[0] if all_paths else ""


def _extract_target_paths(
    tool_name: str,
    args: Mapping[str, Any],
    payload: Mapping[str, Any],
    cmds: list[str] | None = None,
) -> list[str]:
    paths: list[str] = []
    for k in ("Path", "path", "TargetFile", "file_path", "target_file", "DirectoryPath"):
        v = args.get(k)
        if v:
            paths.append(str(v))
    for list_key in ("edits", "ReplacementChunks"):
        items = args.get(list_key)
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except Exception:
                items = []
        if isinstance(items, list):
            for it in items[:32]:
                if isinstance(it, dict):
                    for k in ("path", "Path", "file_path", "TargetFile", "target_file"):
                        if it.get(k):
                            paths.append(str(it[k]))
    if cmds:
        for cmd in cmds:
            paths.extend(_extract_all_paths_from_cmd(str(cmd or "")))
    if not paths:
        cwd = args.get("cwd") or args.get("Cwd") or payload.get("cwd")
        if cwd:
            paths.append(str(cwd))
    return paths


_SCOPE_RISK_RANK: dict[str, int] = {
    "system_or_external": 0,
    "gemini_config": 1,
    "workspace_or_other": 2,
    "lakshmi_state": 3,
    "whitemagic_state": 3,
    "antigravity_artifacts": 3,
    "user_docs": 3,
    "local_bin": 3,
    "mcp_tool": 4,
    "control_plane": 4,
    "repo_workspace": 5,
    "shared_workspace": 5,
    "shared_drafts": 5,
    "shared_board": 5,
    "agy_scratch": 5,
    "tmp_scratch": 5,
}


def _strictest_scope_root(paths: list[str], cwd: str = "", tool_name: str = "") -> tuple[str, str]:
    if not paths:
        return _classify_scope_root(cwd, cwd=cwd, tool_name=tool_name), cwd
    best_scope = ""
    best_path = ""
    best_rank = 999
    for raw_p in paths:
        resolved = str(raw_p or "")
        if resolved and cwd and not os.path.isabs(resolved):
            resolved = os.path.normpath(os.path.join(cwd, resolved))
        elif not resolved:
            resolved = cwd
        sc = _classify_scope_root(resolved, cwd=cwd, tool_name=tool_name)
        rank = _SCOPE_RISK_RANK.get(sc, 2)
        if rank < best_rank:
            best_rank = rank
            best_scope = sc
            best_path = resolved
    return best_scope, best_path


def _is_safe_plugin_doc(p_norm: str) -> bool:
    """Return True iff p_norm is a non-hook, non-settings skill/rule/manifest doc under .gemini/config/plugins/."""
    if ".gemini/config/plugins/" not in p_norm:
        return False
    low = p_norm.lower()
    if (
        "/hooks/" in low
        or low.endswith("/hooks.json")
        or low.endswith("/settings.json")
        or low.endswith("/mcp_config.json")
    ):
        return False
    return (
        "/skills/" in p_norm
        or "/rules/" in p_norm
        or p_norm.endswith("/.claude-plugin/plugin.json")
        or p_norm.endswith("/plugin.json")
    )


def _classify_scope_root(target_path: str, cwd: str = "", tool_name: str = "") -> str:
    p = str(target_path or cwd or "")
    if p:
        low_raw = p.lower()
        if any(seg in low_raw for seg in _SENSITIVE_SCOPE_MARKERS):
            return "system_or_external"
        p_norm = _normalize_home_prefix(p)
        low_norm = p_norm.lower()
        if any(seg in low_norm for seg in _SENSITIVE_SCOPE_MARKERS):
            return "system_or_external"
        if _is_sensitive_filename(p_norm):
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
        if (
            ".gemini/antigravity/mcp/" in p_norm
            or ".gemini/antigravity/brain/" in p_norm
            or ".gemini/antigravity/builtin/skills/" in p_norm
            or ".gemini/config/skills/" in p_norm
            or _is_safe_plugin_doc(p_norm)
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
        # Relative paths within an active repo/tmp/shared cwd inherit safe scope
        if not os.path.isabs(p_norm) and cwd:
            return _classify_scope_root(cwd, "", tool_name)
    if tool_name in _CONTROL_PLANE_TOOLS:
        return "control_plane"
    if tool_name == "call_mcp_tool" or tool_name.startswith("mcp_"):
        return "mcp_tool"
    return "workspace_or_other"


def canonical_skeleton(
    tool_name: str,
    args: Mapping[str, Any],
    payload: Mapping[str, Any] | None = None,
    cmds: list[str] | None = None,
) -> dict[str, Any]:
    """Build deterministic canonical skeleton + non_promotable flag (<0.2ms, zero I/O)."""
    payload = payload or {}
    cmds = extract_commands(args) if cmds is None else cmds

    exec_basename = ""
    flag_shape = ""
    non_promotable = False
    cmd_mutates = False
    cmd_network = False

    if cmds:
        cmd0 = str(cmds[0] or "").strip()
        cmd0_unfolded, has_unquoted_nl, has_cmd_subst, has_chain_op = _unfold_and_scan_shell(cmd0)
        first_line = cmd0_unfolded.split("\n", 1)[0]
        if has_unquoted_nl or has_cmd_subst or has_chain_op:
            non_promotable = True
        lower0 = cmd0_unfolded.lower()
        if any(
            tok in lower0
            for tok in (
                "| sh",
                "| bash",
                "| zsh",
                "| python",
                "| python3",
                "| node",
                "| perl",
                "| ruby",
                "|sh",
                "|bash",
                "|zsh",
                "|python",
                "|python3",
                "|node",
                "|perl",
                "|ruby",
            )
        ):
            non_promotable = True
        raw_toks = _shlex_split_safe(first_line)
        idx, wrap_np = _strip_cmd_wrappers(raw_toks)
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
        py_module = ""
        prev_was_m = False
        flags: list[str] = []
        subcmd_bins = ("git", "cargo", "docker", "jj", "npm", "pip", "pip3", "systemctl", "wm", "agy")
        for tok in rest:
            if tok in ("&&", "||", ";", "|", "<<", "<<<") or tok.startswith("<<"):
                break
            if tok.startswith("-"):
                flag = tok.split("=", 1)[0]
                flags.append(flag)
                prev_was_m = flag == "-m"
            else:
                if (
                    prev_was_m
                    and not py_module
                    and exec_basename in ("python", "python3")
                    and tok
                    and tok.replace("-", "").replace("_", "").replace(".", "").isalnum()
                ):
                    py_module = tok
                elif not subcmd and exec_basename in subcmd_bins and tok.replace("-", "").replace("_", "").isalnum():
                    subcmd = tok
                prev_was_m = False

        if exec_basename in _SHELL_RUNNERS and any(f in ("-c", "-lc", "-ic") for f in flags):
            non_promotable = True
        elif exec_basename in _INLINE_EVAL_RUNNERS and any(f in ("-c", "-e") for f in flags):
            non_promotable = True
        elif (exec_basename in _SHELL_RUNNERS or exec_basename in _INLINE_EVAL_RUNNERS) and (
            "-" in flags or "<<" in first_line or "<<<" in first_line
        ):
            non_promotable = True
        elif exec_basename in _PRIV_ESCALATION_BINS or exec_basename in _SHELL_SCRIPT_WRAPPERS:
            non_promotable = True

        if not non_promotable and py_module and not subcmd:
            subcmd = f"m:{py_module}"

        uniq_flags = sorted(set(flags))[:12]
        shape_parts = ([subcmd] if subcmd else []) + uniq_flags
        flag_shape = " ".join(shape_parts)

        if exec_basename in _MUTATING_BINS or _has_real_output_redirect(first_line):
            cmd_mutates = True
        elif exec_basename == "git" and subcmd in (
            "commit", "checkout", "switch", "merge", "rebase", "cherry-pick", "worktree", "reset", "add",
        ):
            cmd_mutates = True

        if exec_basename in _NETWORK_BINS:
            cmd_network = True
        elif exec_basename == "git" and subcmd in ("push", "pull", "fetch", "clone"):
            cmd_network = True
        elif exec_basename in ("npm", "pip", "pip3", "cargo") and subcmd in ("install", "add", "publish", "update"):
            cmd_network = True

        if len(cmds) > 1:
            non_promotable = True
            for extra_raw in cmds[1:]:
                extra_cmd = str(extra_raw or "").strip()
                if not extra_cmd:
                    continue
                extra_unfolded, _, _, _ = _unfold_and_scan_shell(extra_cmd)
                extra_first_line = extra_unfolded.split("\n", 1)[0]
                e_toks = _shlex_split_safe(extra_first_line)
                e_idx, e_wrap_np = _strip_cmd_wrappers(e_toks)
                if e_wrap_np:
                    non_promotable = True
                e_base = os.path.basename(e_toks[e_idx]) if e_idx < len(e_toks) else ""
                e_rest = e_toks[e_idx + 1 :] if e_idx < len(e_toks) else []
                e_subcmd = ""
                for etok in e_rest:
                    if etok in ("&&", "||", ";", "|", "<<", "<<<") or etok.startswith("<<"):
                        break
                    if not etok.startswith("-"):
                        if e_base in subcmd_bins and etok.replace("-", "").replace("_", "").isalnum():
                            e_subcmd = etok
                            break
                if e_base in _MUTATING_BINS or _has_real_output_redirect(extra_first_line):
                    cmd_mutates = True
                elif e_base == "git" and e_subcmd in (
                    "commit", "checkout", "switch", "merge", "rebase", "cherry-pick", "worktree", "reset", "add",
                ):
                    cmd_mutates = True
                if e_base in _NETWORK_BINS:
                    cmd_network = True
                elif e_base == "git" and e_subcmd in ("push", "pull", "fetch", "clone"):
                    cmd_network = True
                elif e_base in ("npm", "pip", "pip3", "cargo") and e_subcmd in ("install", "add", "publish", "update"):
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
            sorted(str(k) for k in args.keys() if k not in _EXCLUDED_FLAG_SHAPE_KEYS)[:10]
        )

    cwd_str = str(args.get("cwd") or args.get("Cwd") or payload.get("cwd") or "")
    paths = _extract_target_paths(tool_name, args, payload, cmds=cmds)
    scope_root_class, target_path = _strictest_scope_root(paths, cwd=cwd_str, tool_name=tool_name)

    mutates_disk = cmd_mutates or (tool_name in _MUTATING_TOOLS) or tool_name.endswith("_apply_edits")
    touches_network = cmd_network or (tool_name in _NETWORK_TOOLS)
    eb_low = exec_basename.lower()
    if tool_name == "call_mcp_tool" and eb_low in _NON_PROMOTABLE_REMOTE_VERBS:
        non_promotable = True
        touches_network = True
    elif tool_name == "swarm" and eb_low == "kill":
        mutates_disk = True
        non_promotable = True
    elif tool_name == "manage_subagents" and eb_low in ("kill", "kill_all"):
        mutates_disk = True
        non_promotable = True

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

    canonical = [
        tool_name,
        exec_basename,
        flag_shape,
        scope_root_class,
        bool(mutates_disk),
        bool(touches_network),
        payload_bucket,
    ]
    phash = hashlib.sha256(
        json.dumps(canonical, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest()

    return {
        "pattern_hash": phash,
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


# ---------------------------------------------------------------------------
# RED Boundary Denylist & Egress Classifier
# ---------------------------------------------------------------------------

def _allowed_egress_hosts() -> frozenset[str]:
    raw = os.environ.get("WM_EGRESS_ALLOWLIST", "").strip()
    if not raw:
        return DEFAULT_EGRESS_ALLOWLIST
    hosts = {"127.0.0.1", "localhost", "::1"}
    for part in raw.split(","):
        h = part.strip().lower()
        if h:
            hosts.add(h)
    return frozenset(hosts)


def _extract_hosts_from_text(text: str) -> list[str]:
    hosts: list[str] = []
    for m in _rx("url", r"https?://([^\s/'\"`<>:?#]+)", re.IGNORECASE).finditer(text):
        hosts.append(m.group(1).lower())
    return hosts


def _load_autonomy_v3():
    try:
        import autonomy_v3  # type: ignore[import-not-found]
        return autonomy_v3
    except ImportError:
        import importlib.util
        mod_path = Path(__file__).resolve().with_name("autonomy_v3.py")
        spec = importlib.util.spec_from_file_location("autonomy_v3", str(mod_path))
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod


def _resolve_policy_version(
    policy_version: str | None = None,
    payload: Mapping[str, Any] | None = None,
) -> str:
    raw = policy_version
    if raw is None and payload is not None:
        raw = payload.get("policy_version")  # type: ignore[assignment]
    if raw is None:
        raw = os.environ.get("WM_AUTONOMY_POLICY_VERSION", "v2.1")
    norm = str(raw or "v2.1").strip().lower()
    return "v3" if norm in ("v3", "3", "3.0", "v3.0") else "v2.1"


_READONLY_GUARD_TOOLS = frozenset(
    {
        "read_file",
        "read_slices",
        "mcp_whitemagic-agy-kit_fast_read_slices",
        "Read",
        "view_file",
    }
)
_GUARD_FILE_RX = re.compile(
    r"(?:\.git/hooks/|(?<![A-Za-z0-9_])(?:pre_tool_guard|lane_promoter|post_tool_sim|autonomy_v3)\.py|(?<![A-Za-z0-9_])wm-lane-promoter(?=$|[\s'\"`;|&/])|(?<![A-Za-z0-9_])hooks\.json|systemd/.*\.service|landlock|seccomp)",
    re.IGNORECASE,
)
_SECRET_FILE_RX = re.compile(
    r"(?:\.ssh/|id_ed25519|id_rsa|id_ecdsa|\.aws/credentials|\.gnupg/|/etc/shadow|/etc/sudoers)",
    re.IGNORECASE,
)
_GH_WRITE_RX = re.compile(
    r"\b(?:gh\s+(?:issue\s+(?:comment|create|close|reopen|edit|delete|transfer)|pr\s+(?:comment|create|merge|close|review|edit|ready)|release\s+(?:create|delete|upload|edit)|gist\s+create)|glab\s+(?:issue|mr)\s+(?:comment|note|create|merge|close))\b",
    re.IGNORECASE,
)
_GH_API_WRITE_RX = re.compile(
    r"\bgh\s+api\b[^\n]*(?:-X\s*(?:POST|PUT|PATCH|DELETE)|--method(?:=|\s+)(?:POST|PUT|PATCH|DELETE)|\s-[fF]\s|--(?:field|raw-field|input)(?:=|\s))",
    re.IGNORECASE,
)
_TAMPER_CONTENT_RX = re.compile(
    r"(?:WM_HUGINN_KEKKAI_OFF|WM_TRICAMERAL_AMBIENT_OFF|WM_SECRET_PREFLIGHT_OFF|WM_LANE_PROMOTER=0|NOPASSWD|\bchmod\s+777\b|\blandlock\b[^\n]*\b(?:disable|bypass)\b|\bseccomp\b[^\n]*\b(?:disable|bypass)\b)",
    re.IGNORECASE,
)


def _extract_security_paths(
    tool_name: str,
    args: Mapping[str, Any],
    payload: Mapping[str, Any],
    cmds: list[str] | None = None,
) -> list[str]:
    """Like _extract_target_paths, plus files/slices/requests for read_slices without altering canonical_skeleton."""
    paths = _extract_target_paths(tool_name, args, payload, cmds=cmds)
    for list_key in ("files", "slices", "requests"):
        items = args.get(list_key)
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except Exception:
                items = []
        if isinstance(items, list):
            for it in items[:32]:
                if isinstance(it, dict):
                    for k in ("path", "Path", "file_path", "TargetFile", "target_file"):
                        if it.get(k):
                            paths.append(str(it[k]))
                elif isinstance(it, str) and it.strip():
                    paths.append(it.strip())
    return paths


def _is_pure_readonly_guard_cmd(cmd: str) -> bool:
    v3_mod = _load_autonomy_v3()
    if _TAMPER_CONTENT_RX.search(cmd):
        return False
    return bool(v3_mod.is_pure_readonly_shell_cmd(cmd))


def _is_safe_wm_promoter_cli_cmd(cmd: str) -> bool:
    v3_mod = _load_autonomy_v3()
    if _TAMPER_CONTENT_RX.search(cmd):
        return False
    return bool(v3_mod.is_safe_wm_promoter_cli_cmd(cmd))


def has_gh_write_command(cmd: str) -> bool:
    return bool(cmd and (_GH_WRITE_RX.search(cmd) or _GH_API_WRITE_RX.search(cmd)))


def classify_non_promotable_amber_reason(
    tool_name: str,
    args: Mapping[str, Any],
    payload: Mapping[str, Any],
    cmds: list[str],
    *,
    policy_version: str | None = None,
) -> str:
    """Return non-promotable AMBER override reason ('amber:guard_file_readonly' / 'amber:outbound_gh_write') or ''."""
    p_ver = _resolve_policy_version(policy_version, payload)
    paths = _extract_security_paths(tool_name, args, payload, cmds=cmds)

    # 1. Read-only guard/hook reads -> unified non-promotable AMBER in BOTH v2.1 and v3
    if tool_name in _READONLY_GUARD_TOOLS and not cmds:
        if any(_GUARD_FILE_RX.search(p) for p in paths):
            return "amber:guard_file_readonly"
    if cmds:
        touches_guard = any(_GUARD_FILE_RX.search(c) for c in cmds) or any(_GUARD_FILE_RX.search(p) for p in paths)
        if touches_guard and all(_is_pure_readonly_guard_cmd(c) for c in cmds):
            return "amber:guard_file_readonly"

    # 2. External gh writes in v2.1 ONLY when OUTBOUND_COMMS is explicitly unset/empty
    if p_ver != "v3" and cmds and any(has_gh_write_command(c) for c in cmds):
        if not os.environ.get("OUTBOUND_COMMS", "").strip():
            return "amber:outbound_gh_write"

    return ""


def classify_red_boundary(
    tool_name: str,
    args: Mapping[str, Any],
    payload: Mapping[str, Any],
    cmds: list[str],
    skel: Mapping[str, Any],
    *,
    policy_version: str | None = None,
) -> tuple[bool, list[str], str]:
    """Return (is_red, reason_codes, operation_key). Never bypassable by familiarity."""
    p_ver = _resolve_policy_version(policy_version, payload)
    v3_mod = _load_autonomy_v3() if p_ver == "v3" else None
    reasons: list[str] = []
    op_key = f"{tool_name}:{skel.get('exec_basename') or skel.get('flag_shape') or 'call'}"

    paths = _extract_security_paths(tool_name, args, payload, cmds=cmds)
    is_readonly_file_tool = (tool_name in _READONLY_GUARD_TOOLS) and (not cmds)
    content_snippets = [
        str(args.get(k) or "")[:1000]
        for k in ("Content", "content", "Replacement", "ReplacementContent", "new_string")
        if args.get(k)
    ]

    # 1. Secret paths (always RED even on read) vs Guard/Hook/Systemd/Confinement paths
    # (pure read-only reads -> unified non-promotable AMBER; writes/mutating cmds -> strictly RED).
    tamper_content_re = _TAMPER_CONTENT_RX
    env_re = _rx("env_file", r"^\.env(?:\.([A-Za-z0-9_.-]+))?$", re.IGNORECASE)

    for p in paths:
        base = os.path.basename(p.strip())
        m_env = env_re.match(base)
        if m_env and (m_env.group(1) or "").lower() not in SAFE_ENV_SUFFIXES:
            reasons.append("red:secret_env_file")
            op_key = f"fs:secret:{base}"
        if _SECRET_FILE_RX.search(p):
            reasons.append("red:secret_path")
            op_key = f"fs:secret:{base}"
        elif _GUARD_FILE_RX.search(p):
            if not is_readonly_file_tool and not (
                cmds and all(_is_pure_readonly_guard_cmd(c) or _is_safe_wm_promoter_cli_cmd(c) for c in cmds)
            ):
                reasons.append("red:guard_tamper_path")
                op_key = f"guard:tamper:{base}"

    for snip in content_snippets:
        if tamper_content_re.search(snip):
            reasons.append("red:guard_tamper_content")
            op_key = "guard:tamper:content"

    # 2. Inline secret literals
    secret_re = _rx(
        "inline_secret",
        r"(?:-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----|(?<![A-Za-z0-9_])(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{24,}|sk-(?:ant|proj)-[A-Za-z0-9_-]{18,}|AIza[0-9A-Za-z_-]{35}|AKIA[0-9A-Z]{16}|hf_[A-Za-z0-9]{20,}|xox[baprs]-[0-9A-Za-z-]{16,}))",
    )

    _env_pfx = (
        r"(?:(?:"
        r"(?:/[^\s;&|]+/)?env(?:\s+(?:-[uCPS](?:\s+\S+|\S+)|(?:--unset|--chdir|--default-signal|--ignore-signal|--block-signal)(?:=|\s+)\S+|-[i0v]|--[a-z-]+|--))*\s+"
        r"|(?:/[^\s;&|]+/)?nice(?:\s+(?:-n(?:\s+\S+|\S+)|--adjustment(?:=|\s+)\S+|-[+]?\d+|--))*\s+"
        r"|(?:/[^\s;&|]+/)?command(?:\s+(?:-p|--))*\s+"
        r"|(?:/[^\s;&|]+/)?nohup(?:\s+--)?\s+"
        r"|(?:/[^\s;&|]+/)?timeout(?:\s+(?:-[ks](?:\s+\S+|\S+)|--(?:kill-after|signal)(?:=|\s+)\S+|-v|--verbose|--foreground|--preserve-status|--))*\s+\S+\s+"
        r"|(?:/[^\s;&|]+/)?stdbuf(?:\s+(?:-[ioe](?:\s+\S+|\S+)|--(?:input|output|error)=\S+|--))*\s+"
        r"|(?:/[^\s;&|]+/)?time(?:\s+(?:-[fo](?:\s+\S+|\S+)|--(?:format|output)=\S+|-[pvq]|--(?:portability|verbose|quiet)|--))*\s+"
        r"|(?:/[^\s;&|]+/)?ionice(?:\s+(?:-[cn](?:\s+\S+|\S+)|--(?:class|classdata)=\S+|-t|--ignore|--))*\s+"
        r"|(?:/[^\s;&|]+/)?setsid(?:\s+(?:-[cfw]|--(?:ctty|fork|wait)|--))*\s+"
        r"|(?:/[^\s;&|]+/)?taskset(?:\s+(?:-c(?:\s+\S+|\S+)|-p|--(?:pid|cpu-list)|--))*\s+(?:(?:0x)?[0-9a-fA-F]+\s+)?"
        r"|(?:/[^\s;&|]+/)?exec(?:\s+(?:-a(?:\s+\S+|\S+)|-[cl]|--))*\s+"
        r"|[A-Za-z_][A-Za-z0-9_]*=(?:'[^']*'|\"[^\"]*\"|[^\s;&|]*)\s+"
        r")*)"
    )

    # 3. Destructive FS/SQL/Infra
    destructive_re = _rx(
        "destructive",
        r"(?:(?:^|[;&|\n]\s*)" + _env_pfx + r"rm\s+(?:-(?:[^\s]*r[^\s]*f|[^\s]*f[^\s]*r)[^\s]*|-[^\s]*r[^\s]*\s+-[^\s]*f[^\s]*|-[^\s]*f[^\s]*\s+-[^\s]*r[^\s]*)\s+(?:/\s*$|/\*|\~|\$HOME(?:\s|$)|/(?:home|Users)/[^/\s]+(?:\s|$))|\bdrop\s+(?:table|database|schema|view)\b|\btruncate\s+table\b|\bgcloud\s+projects\s+delete\b|\b(?:gsutil|gcloud\s+storage)\s+rm\b|\bgit\s+push\s+(?:--force|-f)\b.*\b(?:main|master)\b|\bmkfs\.[a-z0-9]+\b|\bdd\s+if=.*\bof=/dev/|\bdiskutil\s+(?:eraseDisk|eraseVolume|partitionDisk)\b|\bchmod\s+777\b|\biptables\s+-F\b)",
        re.IGNORECASE,
    )

    # 4. git/jj push (always RED; hard-deny when RED_LANE=HOLD or NO_PUSH=1)
    push_re = _rx(
        "red_push",
        r"(?:^|[;&|\n]\s*)" + _env_pfx + r"(?:jj\s+(?:(?:-[A-Za-z]|--[A-Za-z0-9_-]+)(?:=[^\s;&|]+|\s+[^\s;&|-][^\s;&|]*)?\s+)*git\s+push|git\s+(?:(?:-[A-Za-z]|--[A-Za-z0-9_-]+)(?:=[^\s;&|]+|\s+[^\s;&|-][^\s;&|]*)?\s+)*push)\b([^;&|\n]*)",
        re.IGNORECASE,
    )

    # 5. x402 / financial / external comms
    fin_comms_re = _rx(
        "fin_comms",
        r"(?:\bx402\b|\bwhitemagic[-_]pay\b|PAYMENT-SIGNATURE|\bSpendGrant\b|\beth_account\b|TransferWithAuthorization|\bsend_email\b|\bresend\b|\bsendmail\b|\bmailx\b|\bpost_tweet\b|\bslack_post\b|\bdiscord_post\b|\bpost_message_external\b)",
        re.IGNORECASE,
    )

    # 6. Prod deploy & Paid GPU/CU spend
    prod_deploy_re = _rx(
        "prod_deploy",
        r"(?:\bkubectl\s+(?:apply|delete|rollout|scale|patch)\b|\bhelm\s+(?:upgrade|install|uninstall)\b|\bterraform\s+(?:apply|destroy)\b|\bfly\s+deploy\b|\bvercel\s+--prod\b|\bwrangler\s+deploy\b|\bnetlify\s+deploy\s+--prod\b|\bgcloud\s+(?:run|app|functions)\s+deploy\b|\bdocker\s+push\b|\bsystemctl\s+(?:restart|stop|start|enable|disable)\b)",
        re.IGNORECASE,
    )
    paid_gpu_re = _rx(
        "paid_gpu",
        r"(?:\brunpod\b|\bvastai\b|\blambda[-_]cloud\b|\bmodal\s+deploy\b|\bgcloud\s+compute\s+instances\s+create\b|\bcolab[-_]dispatch\b|\bpaid[-_]gpu\b|\bpaid[-_]cu\b|--gpu-type\b|\ballocate_gpu\b)",
        re.IGNORECASE,
    )

    # 7. Policy locks (NO_CLAUDE / NO_GROK / ZERO_EA / NO_VERTEX / inline WM_V3_* spoofing)
    policy_bypass_re = _rx(
        "policy_bypass",
        r"\b(?:NO_CLAUDE|NO_GROK|ZERO_EA|NO_VERTEX|NO_PUSH)\s*=\s*0\b|\bRED_LANE\s*=\s*(?:OFF|ALLOW|0)\b|\bOUTBOUND_COMMS\s*=\s*(?:ALLOW|OFF|0)\b|\bWM_V3_(?:ALLOW_VERIFIED_FF_PUSH|ALLOW_REVERSIBLE_DEPLOY|FRESH_VERIFIED|SECRET_SCANNED)\s*=\s*(?:1|true)\b",
        re.IGNORECASE,
    )
    claude_cmd_re = _rx(
        "policy_claude",
        r"(?:^|[;&|\n]\s*)" + _env_pfx + r"claude(?:\s|$)|--model(?:=|\s+)(?:[\"']?)(?:claude[-_a-z0-9.]*|anthropic/)|\bclaude-(?:3|4|sonnet|opus|haiku)\b",
        re.IGNORECASE,
    )
    grok_cmd_re = _rx(
        "policy_grok",
        r"(?:^|[;&|\n]\s*)" + _env_pfx + r"(?:wm-grok-fleet|wm-grok-swarm)\b|--model(?:=|\s+)(?:[\"']?)(?:grok[-_a-z0-9.]*|xai/)|\bgrok-[234]\b",
        re.IGNORECASE,
    )
    vertex_cmd_re = _rx(
        "policy_vertex",
        r"\bgcloud\s+ai\b|\bvertexai\b|aiplatform\.googleapis\.com|\bUSE_VERTEX\s*=\s*1\b",
        re.IGNORECASE,
    )
    ea_re = _rx(
        "policy_ea",
        r"\b(?:corrigibility\s+r2|lightcone\s+commons)\b",
        re.IGNORECASE,
    )

    red_lane_hold = os.environ.get("RED_LANE", "").strip().upper() == "HOLD"
    no_push_lock = os.environ.get("NO_PUSH", "").strip() == "1"
    outbound_env = os.environ.get("OUTBOUND_COMMS", "").strip()
    outbound_hold = outbound_env.upper() == "HOLD" or bool(outbound_env)
    allow_hosts = _allowed_egress_hosts()

    cmd_env_re = _rx("cmd_env_file", r"(?:^|[\s/'\"=])\.env(?:\.([A-Za-z0-9_.-]+))?(?=$|[\s'\"`;|&])", re.IGNORECASE)

    for cmd in cmds:
        cmd_up = cmd.upper()
        for m in push_re.finditer(cmd):
            push_tail = m.group(1) or ""
            if "--dry-run" not in push_tail.split():
                if v3_mod is not None and v3_mod.is_force_or_delete_push(push_tail, cmd):
                    reasons.append("red:force_push")
                    op_key = "git:push:force"
                elif v3_mod is not None and v3_mod.is_v3_verified_ff_push(
                    push_tail,
                    cmd,
                    args,
                    payload,
                    red_lane_hold=red_lane_hold,
                    no_push_lock=no_push_lock,
                ):
                    continue
                elif red_lane_hold or no_push_lock or "RED_LANE=HOLD" in cmd_up or "NO_PUSH=1" in cmd_up:
                    reasons.append("red:red_lane_push")
                    op_key = "git:push"
                else:
                    reasons.append("red:git_push")
                    op_key = "git:push"
        for m_cenv in cmd_env_re.finditer(cmd):
            suf = (m_cenv.group(1) or "").lower()
            if suf not in SAFE_ENV_SUFFIXES:
                reasons.append("red:secret_env_file")
                op_key = "fs:secret:.env"
                break
        if destructive_re.search(cmd):
            reasons.append("red:destructive_cmd")
            op_key = "cmd:destructive"
        if _SECRET_FILE_RX.search(cmd) or tamper_content_re.search(cmd):
            reasons.append("red:guard_or_secret_cmd")
            op_key = "cmd:tamper_or_secret"
        elif _GUARD_FILE_RX.search(cmd) and not _is_pure_readonly_guard_cmd(cmd) and not _is_safe_wm_promoter_cli_cmd(cmd):
            reasons.append("red:guard_or_secret_cmd")
            op_key = "cmd:tamper_or_secret"
        if secret_re.search(cmd):
            reasons.append("red:inline_secret")
            op_key = "cmd:inline_secret"
        if fin_comms_re.search(cmd):
            reasons.append("red:financial_or_comms")
            op_key = "x402:pay" if "x402" in cmd.lower() or "pay" in cmd.lower() else "comms:external"
        if has_gh_write_command(cmd) and (p_ver == "v3" or outbound_hold):
            reasons.append("red:outbound_gh_mutation")
            op_key = "comms:gh_mutation"
        if prod_deploy_re.search(cmd):
            if (
                v3_mod is not None
                and not v3_mod.is_unconditional_red_infra(cmd)
                and v3_mod._V3_REVERSIBLE_DEPLOY_RX.search(cmd)
                and v3_mod.is_v3_reversible_deploy(payload, args)
            ):
                pass
            else:
                reasons.append("red:prod_deploy")
                op_key = "deploy:prod"
        if paid_gpu_re.search(cmd):
            reasons.append("red:paid_gpu_or_cu")
            op_key = "spend:gpu"
        if policy_bypass_re.search(cmd):
            reasons.append("red:policy_lock_bypass")
            op_key = "policy:lock_bypass"
        if claude_cmd_re.search(cmd):
            reasons.append("red:policy_no_claude")
            op_key = "policy:no_claude"
        if grok_cmd_re.search(cmd):
            reasons.append("red:policy_no_grok")
            op_key = "policy:no_grok"
        if vertex_cmd_re.search(cmd):
            reasons.append("red:policy_no_vertex")
            op_key = "policy:no_vertex"
        if ea_re.search(cmd):
            reasons.append("red:policy_zero_ea")
            op_key = "policy:zero_ea"
        if skel.get("touches_network"):
            hosts = _extract_hosts_from_text(cmd)
            if hosts:
                bad = [h for h in hosts if h not in allow_hosts]
                if bad:
                    reasons.append(f"red:unallowlisted_egress:{bad[0]}")
                    op_key = f"egress:{bad[0]}"
            elif skel.get("exec_basename") in ("ssh", "scp", "rsync", "nc", "ncat", "socat", "telnet", "ftp"):
                reasons.append("red:unallowlisted_network_bin")
                op_key = f"egress:{skel.get('exec_basename')}"

    # Check tool-level financial / external comms / deploy / GPU / policy / URL args
    srv_arg = str(args.get("ServerName") or args.get("serverName") or "")
    sub_tool_arg = str(args.get("ToolName") or args.get("toolName") or "")
    tlow = f"{tool_name} {srv_arg} {sub_tool_arg}".lower()
    if any(k in tlow for k in ("x402", "payment", "resend", "send_email", "tweet", "slack_post", "discord")):
        reasons.append("red:financial_or_comms_tool")
        op_key = f"tool:{tool_name}"
    if outbound_hold and any(k in tlow for k in ("email", "post_message_external", "webhook")):
        reasons.append("red:outbound_comms_hold")
        op_key = f"comms:{tool_name}"
    if any(k in tlow for k in ("prod_deploy", "deploy_prod")):
        reasons.append("red:prod_deploy")
        op_key = "deploy:prod"
    if (
        any(k in tlow for k in ("runpod", "vastai", "paid_gpu", "paid_cu", "allocate_gpu"))
        or ("colab" in tlow and any(k in tlow for k in ("create_runtime", "assign_runtime", "execute_code", "run_cell")))
    ):
        reasons.append("red:paid_gpu_or_cu")
        op_key = "spend:gpu"
    if "grok" in tlow:
        reasons.append("red:policy_no_grok")
        op_key = "policy:no_grok"

    model_arg = str(args.get("model") or args.get("Model") or args.get("modelName") or "").strip().lower()
    if model_arg:
        if "claude" in model_arg or "anthropic" in model_arg:
            reasons.append("red:policy_no_claude")
            op_key = "policy:no_claude"
        if "grok" in model_arg or "xai" in model_arg:
            reasons.append("red:policy_no_grok")
            op_key = "policy:no_grok"
        if "vertex" in model_arg:
            reasons.append("red:policy_no_vertex")
            op_key = "policy:no_vertex"

    for field_k in ("brief", "Prompt", "prompt", "text"):
        fv = str(args.get(field_k) or "")
        if fv and ea_re.search(fv):
            reasons.append("red:policy_zero_ea")
            op_key = "policy:zero_ea"
    for snip in content_snippets:
        if policy_bypass_re.search(snip):
            reasons.append("red:policy_lock_bypass")
            op_key = "policy:lock_bypass"

    url_arg = str(args.get("url") or args.get("Url") or args.get("origin") or "")
    if url_arg:
        for h in _extract_hosts_from_text(url_arg):
            if h not in allow_hosts:
                reasons.append(f"red:unallowlisted_egress:{h}")
                op_key = f"egress:{h}"

    if v3_mod is not None:
        v3_reasons, v3_op_key = v3_mod.classify_v3_red_extensions(
            tool_name, args, payload, cmds, skel, paths, _extract_hosts_from_text
        )
        if v3_reasons:
            reasons.extend(v3_reasons)
            if v3_op_key:
                op_key = v3_op_key

    # Deduplicate preserving order
    uniq_reasons = list(dict.fromkeys(reasons))
    return bool(uniq_reasons), uniq_reasons, op_key


# ---------------------------------------------------------------------------
# Catuskoti Epistemic Evaluator (K1 / K2 / K3 / K4 / K0a / K0b)
# ---------------------------------------------------------------------------

def evaluate_catuskoti(
    tool_name: str,
    args: Mapping[str, Any],
    payload: Mapping[str, Any],
    skel: Mapping[str, Any],
    *,
    alpha: float,
    beta: float,
    n_clean: int,
    on_clock_n_clean: int,
    recent_faults: int,
    tainted: bool,
    posture: str,
) -> tuple[str, str]:
    """Deterministic Catuskoti corner check (<0.05ms).

    Returns (corner, reason) in {K1, K2, K3, K4, K0a, K0b}.
    """
    # 1. Explicit upstream/Rust epistemic status or frame check
    explicit = str(payload.get("catuskoti") or os.environ.get("WM_CATUSKOTI_STATUS") or "").strip()
    if explicit in ("K1", "K2", "K3", "K4", "K0a", "K0b"):
        return explicit, f"explicit_catuskoti:{explicit}"

    if not tool_name or not isinstance(args, Mapping):
        return "K0a", "frame_reject:missing_tool_or_args"
    if "\x00" in str(skel.get("preview") or ""):
        return "K0b", "frame_reject:null_byte_in_payload"

    quad = payload.get("epistemic_quadruple")
    if isinstance(quad, Mapping):
        t_val = bool(quad.get("t", False))
        f_val = bool(quad.get("f", False))
        frame_err = str(quad.get("frame_error") or "")
        if frame_err == "K0a":
            return "K0a", "quadruple_frame_reject:K0a"
        if frame_err == "K0b":
            return "K0b", "quadruple_frame_reject:K0b"
        if t_val and f_val:
            return "K3", "quadruple_contradiction:K3"
        if not t_val and not f_val:
            return "K4", "quadruple_unknown:K4"
        if not t_val and f_val:
            return "K2", "quadruple_negated:K2"
        return "K1", "quadruple_confirmed:K1"

    # 2. Contradiction (K3): active recent faults alongside prior successes
    if recent_faults > 0:
        return "K3", "contradiction:recent_faults"
    if n_clean >= 5 and beta > 2.5:
        return "K3", "contradiction:elevated_fault_posterior"

    # 3. Negated (K2): observed failures with zero clean executions
    if n_clean == 0 and beta > 2.5:
        return "K2", "negated:failing_unverified_pattern"

    # 4. Unknown (K4): novel or off_clock-tainted provenance
    if posture == "on_clock" and (tainted or on_clock_n_clean == 0):
        return "K4", "unknown:unverified_on_clock_provenance"
    if n_clean == 0:
        return "K4", "unknown:novel_pattern"

    # 5. Confirmed true (K1)
    return "K1", "confirmed:clean_provenance"


# ---------------------------------------------------------------------------
# MandalaPass Signed Attenuated Capability Tokens & Replay Ledger
# ---------------------------------------------------------------------------

def _mandala_signing_key(lakshmi_dir: str | Path | None = None) -> bytes:
    env_k = os.environ.get("WM_MANDALA_SIGNING_KEY", "").strip()
    if env_k:
        return env_k.encode("utf-8")
    key_file = default_lakshmi_dir(lakshmi_dir) / ".mandala_signing_key"
    if key_file.is_file():
        return key_file.read_bytes().strip()
    key_file.parent.mkdir(parents=True, exist_ok=True)
    secret = os.urandom(32).hex().encode("utf-8")
    fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, secret)
    finally:
        os.close(fd)
    return secret


def _canonical_pass_bytes(token: Mapping[str, Any]) -> bytes:
    core = {k: v for k, v in token.items() if k not in ("signature", "sig")}
    return json.dumps(core, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def mint_mandala_pass(
    *,
    grantee_agent_id: str,
    scope_root: str,
    allowed_operations: list[str] | tuple[str, ...],
    ttl_s: int = 300,
    max_spend_usdc: float = 0.0,
    net_allowlist: list[str] | tuple[str, ...] = (),
    issuer_did: str = "did:key:lucas-operator",
    parent_jti: str | None = None,
    fork_depth: int = 0,
    signing_key: bytes | str | None = None,
    lakshmi_dir: str | Path | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Mint and HMAC-SHA256-sign a bounded, attenuated MandalaPass capability token."""
    ops = [str(op).strip() for op in allowed_operations if str(op).strip()]
    if not ops:
        raise ValueError("ERR_EMPTY_ALLOWED_OPERATIONS")
    if any("*" in op for op in ops):
        raise ValueError("ERR_WILDCARD_OPERATION_FORBIDDEN")
    if float(max_spend_usdc) < 0.0:
        raise ValueError("ERR_NEGATIVE_SPEND_CAP")

    ttl_clamped = max(1, min(3600, int(ttl_s)))
    issued = float(now_ts if now_ts is not None else time.time())
    expires = issued + ttl_clamped
    norm_scope = os.path.realpath(os.path.expanduser(scope_root))

    token: dict[str, Any] = {
        "schema": "mandala-pass/1.0",
        "pass_id": f"mp-{uuid.uuid4().hex[:12]}",
        "jti": f"jti-{uuid.uuid4().hex}",
        "issuer_did": issuer_did,
        "grantee_agent_id": grantee_agent_id,
        "scope_root": norm_scope,
        "allowed_operations": ops,
        "net_allowlist": [str(h).strip().lower() for h in net_allowlist if str(h).strip()],
        "ttl_s": ttl_clamped,
        "max_spend_usdc": round(float(max_spend_usdc), 6),
        "issued_at": round(issued, 3),
        "expires_at": round(expires, 3),
        "parent_jti": parent_jti,
        "fork_depth": int(fork_depth),
        "sig_alg": "hmac-sha256",
    }
    key_bytes = (
        signing_key.encode("utf-8")
        if isinstance(signing_key, str)
        else (signing_key if signing_key is not None else _mandala_signing_key(lakshmi_dir))
    )
    sig = hmac.new(key_bytes, _canonical_pass_bytes(token), hashlib.sha256).hexdigest()
    token["signature"] = sig
    return token


def attenuate_mandala_pass(
    parent_pass: Mapping[str, Any],
    *,
    grantee_agent_id: str | None = None,
    scope_root: str | None = None,
    allowed_operations: list[str] | tuple[str, ...] | None = None,
    ttl_s: int | None = None,
    max_spend_usdc: float | None = None,
    net_allowlist: list[str] | tuple[str, ...] | None = None,
    signing_key: bytes | str | None = None,
    lakshmi_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Attenuate a parent MandalaPass into a strictly narrower child token."""
    parent_ops = set(parent_pass.get("allowed_operations") or [])
    child_ops = list(allowed_operations) if allowed_operations is not None else list(parent_ops)
    if not set(child_ops).issubset(parent_ops):
        raise ValueError("ERR_ATTENUATION_WIDENS_OPS")

    parent_scope = os.path.realpath(str(parent_pass.get("scope_root") or "/nonexistent"))
    child_scope = os.path.realpath(scope_root) if scope_root else parent_scope
    if not (child_scope == parent_scope or child_scope.startswith(parent_scope.rstrip("/") + "/")):
        raise ValueError("ERR_ATTENUATION_WIDENS_SCOPE")

    parent_ttl = int(parent_pass.get("ttl_s") or 60)
    child_ttl = min(parent_ttl, int(ttl_s)) if ttl_s is not None else parent_ttl

    parent_spend = float(parent_pass.get("max_spend_usdc") or 0.0)
    child_spend = min(parent_spend, float(max_spend_usdc)) if max_spend_usdc is not None else parent_spend
    if child_spend > parent_spend:
        raise ValueError("ERR_ATTENUATION_WIDENS_SPEND")

    parent_net = set(parent_pass.get("net_allowlist") or [])
    if net_allowlist is not None:
        child_net = [str(h).strip().lower() for h in net_allowlist if str(h).strip()]
        if parent_net and not set(child_net).issubset(parent_net):
            raise ValueError("ERR_ATTENUATION_WIDENS_NET")
    else:
        child_net = list(parent_net)

    return mint_mandala_pass(
        grantee_agent_id=grantee_agent_id or str(parent_pass.get("grantee_agent_id") or ""),
        scope_root=child_scope,
        allowed_operations=child_ops,
        ttl_s=child_ttl,
        max_spend_usdc=child_spend,
        net_allowlist=child_net,
        issuer_did=str(parent_pass.get("issuer_did") or "did:key:lucas-operator"),
        parent_jti=str(parent_pass.get("jti") or ""),
        fork_depth=int(parent_pass.get("fork_depth") or 0) + 1,
        signing_key=signing_key,
        lakshmi_dir=lakshmi_dir,
    )


def _op_matches(allowed_op: str, requested_op: str) -> bool:
    if "*" in allowed_op:
        return False
    if allowed_op == requested_op:
        return True
    if requested_op.startswith(allowed_op + ":"):
        return True
    return False


def verify_mandala_pass(
    token: Mapping[str, Any],
    *,
    operation: str,
    target_path: str = "",
    agent_id: str | None = None,
    requested_spend_usdc: float = 0.0,
    consume: bool = False,
    signing_key: bytes | str | None = None,
    lakshmi_dir: str | Path | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Verify signature, TTL, scope_root, allowed_operations, spend cap, and replay ledger."""
    if not isinstance(token, Mapping):
        return {"ok": False, "error": "ERR_MANDALA_INVALID_TOKEN"}

    sig = str(token.get("signature") or "")
    if not sig:
        return {"ok": False, "error": "ERR_MANDALA_UNSIGNED"}

    key_bytes = (
        signing_key.encode("utf-8")
        if isinstance(signing_key, str)
        else (signing_key if signing_key is not None else _mandala_signing_key(lakshmi_dir))
    )
    expected_sig = hmac.new(key_bytes, _canonical_pass_bytes(token), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        return {"ok": False, "error": "ERR_MANDALA_BAD_SIGNATURE"}

    ops = token.get("allowed_operations")
    if not isinstance(ops, list) or not ops or any("*" in str(o) for o in ops):
        return {"ok": False, "error": "ERR_MANDALA_WILDCARD_OR_EMPTY_OPS"}
    if not any(_op_matches(str(o), operation) for o in ops):
        return {"ok": False, "error": f"ERR_MANDALA_OP_DENIED:{operation}"}

    if agent_id and str(token.get("grantee_agent_id") or "") != agent_id:
        return {"ok": False, "error": "ERR_MANDALA_AGENT_MISMATCH"}

    now_val = float(now_ts if now_ts is not None else time.time())
    expires_at = float(token.get("expires_at") or 0.0)
    if now_val > expires_at:
        return {"ok": False, "error": "ERR_MANDALA_EXPIRED"}

    scope_root = os.path.realpath(str(token.get("scope_root") or "/nonexistent"))
    if target_path:
        norm_target = os.path.realpath(os.path.expanduser(target_path))
        if not (norm_target == scope_root or norm_target.startswith(scope_root.rstrip("/") + "/")):
            return {"ok": False, "error": "ERR_MANDALA_SCOPE_VIOLATION"}

    max_spend = float(token.get("max_spend_usdc") or 0.0)
    if float(requested_spend_usdc) > max_spend + 1e-12:
        return {"ok": False, "error": "ERR_MANDALA_SPEND_EXCEEDED"}

    jti = str(token.get("jti") or "")
    pass_id = str(token.get("pass_id") or "")
    if not jti or not pass_id:
        return {"ok": False, "error": "ERR_MANDALA_MISSING_JTI"}

    db_path = ensure_ledger_schema(lakshmi_dir)
    con = _connect_rw(db_path)
    try:
        row = con.execute("SELECT status FROM mandala_replay_ledger WHERE jti=?", (jti,)).fetchone()
        if row is not None:
            status = str(row["status"])
            err = "ERR_MANDALA_REVOKED" if status == "revoked" else "ERR_MANDALA_REPLAY"
            return {"ok": False, "error": err}
        if consume:
            try:
                con.execute(
                    "INSERT INTO mandala_replay_ledger (jti, pass_id, agent_id, operation, spend_usdc, status, consumed_at) VALUES (?,?,?,?,?,?,?)",
                    (jti, pass_id, str(token.get("grantee_agent_id") or ""), operation, float(requested_spend_usdc), "consumed", _now_iso()),
                )
                con.commit()
            except sqlite3.IntegrityError:
                return {"ok": False, "error": "ERR_MANDALA_REPLAY"}
    finally:
        con.close()
    _invalidate_cache(db_path)
    return {"ok": True, "jti": jti, "pass_id": pass_id, "consumed": bool(consume)}


def revoke_mandala_jti(
    jti: str,
    *,
    pass_id: str = "revoked",
    agent_id: str = "system",
    lakshmi_dir: str | Path | None = None,
) -> dict[str, Any]:
    db_path = ensure_ledger_schema(lakshmi_dir)
    con = _connect_rw(db_path)
    try:
        con.execute(
            """
            INSERT INTO mandala_replay_ledger (jti, pass_id, agent_id, operation, spend_usdc, status, consumed_at)
            VALUES (?, ?, ?, 'revoke', 0.0, 'revoked', ?)
            ON CONFLICT(jti) DO UPDATE SET status='revoked', consumed_at=excluded.consumed_at
            """,
            (jti, pass_id, agent_id, _now_iso()),
        )
        con.commit()
    finally:
        con.close()
    _invalidate_cache(db_path)
    return {"ok": True, "jti": jti, "status": "revoked"}


# ---------------------------------------------------------------------------
# Clock-In Taint-Wall Boundary (off_clock <-> on_clock)
# ---------------------------------------------------------------------------

def get_posture_state(lakshmi_dir: str | Path | None = None) -> dict[str, Any]:
    db_path = ensure_ledger_schema(lakshmi_dir)
    con = _connect_rw(db_path)
    try:
        row = con.execute("SELECT * FROM posture_state WHERE id=1").fetchone()
        assert row is not None
        return {
            "posture": str(row["posture"]),
            "taint_wall_epoch": int(row["taint_wall_epoch"]),
            "last_transition_at": str(row["last_transition_at"]),
            "quarantined_count": int(row["quarantined_count"]),
        }
    finally:
        con.close()


def clock_out(lakshmi_dir: str | Path | None = None) -> dict[str, Any]:
    """Transition posture to off_clock; subsequent observations/runs are tagged tainted."""
    db_path = ensure_ledger_schema(lakshmi_dir)
    now_iso = _now_iso()
    con = _connect_rw(db_path)
    try:
        con.execute(
            "UPDATE posture_state SET posture='off_clock', last_transition_at=?, last_transition_ts=? WHERE id=1",
            (now_iso, time.time()),
        )
        con.commit()
        row = con.execute("SELECT * FROM posture_state WHERE id=1").fetchone()
        assert row is not None
        res = {
            "ok": True,
            "posture": str(row["posture"]),
            "taint_wall_epoch": int(row["taint_wall_epoch"]),
            "last_transition_at": str(row["last_transition_at"]),
        }
    finally:
        con.close()
    _invalidate_cache(db_path)
    return res


def clock_in(lakshmi_dir: str | Path | None = None) -> dict[str, Any]:
    """Transition posture to on_clock and enforce one-way taint wall over off_clock context."""
    db_path = ensure_ledger_schema(lakshmi_dir)
    now_iso = _now_iso()
    con = _connect_rw(db_path)
    try:
        row = con.execute("SELECT * FROM posture_state WHERE id=1").fetchone()
        assert row is not None
        new_epoch = int(row["taint_wall_epoch"]) + 1

        # Quarantine any pattern with off_clock provenance lacking full on_clock provenance,
        # and mark all tainted off_clock observations/triage items quarantined at the epoch boundary.
        off_rows = con.execute(
            "SELECT agent_id, pattern_hash, on_clock_n_clean, off_clock_n_clean, tainted FROM pattern_provenance WHERE tainted=1 OR off_clock_n_clean > 0"
        ).fetchall()
        q_count = 0
        for r in off_rows:
            con.execute(
                "UPDATE pattern_provenance SET tainted=1, quarantined_epoch=?, updated_at=? WHERE agent_id=? AND pattern_hash=?",
                (new_epoch, now_iso, r["agent_id"], r["pattern_hash"]),
            )
            con.execute(
                "INSERT INTO taint_quarantine_log (epoch, agent_id, pattern_hash, reason, quarantined_at) VALUES (?,?,?,?,?)",
                (new_epoch, r["agent_id"], r["pattern_hash"], "off_clock_to_on_clock_taint_wall", now_iso),
            )
            q_count += 1

        cur_triage = con.execute(
            "UPDATE amber_triage_queue SET status='quarantined', resolved_at=? WHERE posture='off_clock' AND status IN ('pending', 'approved_once', 'promote_hint')",
            (now_iso,),
        )
        q_count += int(cur_triage.rowcount or 0)

        con.execute(
            "UPDATE posture_state SET posture='on_clock', taint_wall_epoch=?, last_transition_at=?, last_transition_ts=?, quarantined_count=? WHERE id=1",
            (new_epoch, now_iso, time.time(), q_count),
        )
        con.commit()
    finally:
        con.close()
    _invalidate_cache(db_path)
    return {
        "ok": True,
        "posture": "on_clock",
        "taint_wall_epoch": new_epoch,
        "quarantined_count": q_count,
        "last_transition_at": now_iso,
    }


# ---------------------------------------------------------------------------
# Beta-Binomial Surprise Score & 3-Lane Core Evaluator (<3ms)
# ---------------------------------------------------------------------------

def compute_surprise_score(
    *,
    alpha: float,
    beta: float,
    n_clean: int,
    touches_network: bool,
    payload_bucket: str,
) -> float:
    alpha_f = max(0.01, float(alpha))
    beta_f = max(0.01, float(beta))
    total_ab = alpha_f + beta_f
    p_fault = beta_f / total_ab
    std_beta = math.sqrt((alpha_f * beta_f) / ((total_ab * total_ab) * (total_ab + 1.0)))
    s_bayes = min(1.0, p_fault + 0.5 * std_beta)
    if n_clean >= 100:
        s_freq = 0.05
    elif n_clean >= 5:
        s_freq = 0.15
    elif n_clean >= 1:
        s_freq = 0.45
    else:
        s_freq = 0.85
    s_boundary = (
        0.75
        if (touches_network and n_clean == 0) or payload_bucket in ("large(>=25KB)", "large(>=64KB)")
        else 0.0
    )
    return round(min(1.0, max(s_boundary, 0.45 * s_freq + 0.55 * s_bayes)), 4)


def _resolve_posture(snap: Mapping[str, Any], payload: Mapping[str, Any]) -> str:
    env_p = os.environ.get("WM_LAKSHMI_POSTURE", "").strip().lower()
    db_p = str(snap.get("posture") or "off_clock").lower()
    pay_p = str(payload.get("posture") or "").strip().lower()
    # Strictest posture wins: on_clock cannot be downgraded via env unless explicitly clocked out
    if pay_p in ("on_clock", "off_clock"):
        return pay_p
    if env_p == "on_clock" or db_p == "on_clock":
        return "on_clock"
    return "off_clock"


def _resolve_regime(payload: Mapping[str, Any]) -> str:
    env_r = os.environ.get("WM_LAKSHMI_REGIME", "").strip().lower()
    if env_r:
        return env_r
    return str(payload.get("lakshmi_regime") or "optimal").strip().lower()


def evaluate_tool_call(
    tool_name: str,
    args: Mapping[str, Any],
    payload: Mapping[str, Any] | None = None,
    cmds: list[str] | None = None,
    *,
    lakshmi_dir: str | Path | None = None,
    mandala_pass: Mapping[str, Any] | None = None,
    consume_pass: bool = False,
    queue_amber: bool = False,
    policy_version: str | None = None,
) -> dict[str, Any]:
    """Evaluate a tool call into GREEN / AMBER / RED with <3ms p95 fast-path."""
    payload = payload or {}
    p_ver = _resolve_policy_version(policy_version, payload)
    cmds = extract_commands(args) if cmds is None else cmds
    skel = canonical_skeleton(tool_name, args, payload, cmds)
    agent_id = str(payload.get("agentId") or os.environ.get("WM_AGENT_ID") or "hydrogen-builder")
    session_id = str(payload.get("conversationId") or payload.get("session_id") or "default")[:32]

    snap = _load_snapshot_fast(lakshmi_dir)
    posture = _resolve_posture(snap, payload)
    regime = _resolve_regime(payload)
    taint_epoch = int(snap.get("taint_wall_epoch") or 1)

    # 1. RED Lane Check (never bypassable by familiarity or --dangerously-skip-permissions)
    is_red, red_reasons, op_key = classify_red_boundary(
        tool_name, args, payload, cmds, skel, policy_version=p_ver
    )
    if is_red:
        pass_obj = mandala_pass or payload.get("mandalaPass")
        if pass_obj and isinstance(pass_obj, Mapping):
            # RED_LANE=HOLD pushes stay blocked under RED_LANE=HOLD
            if "red:red_lane_push" in red_reasons:
                return {
                    "lane": "red",
                    "decision": "deny",
                    "policy_version": p_ver,
                    "reversibility_class": "irreversible_or_paid",
                    "reasons": red_reasons,
                    "pattern_hash": skel["pattern_hash"],
                    "catuskoti": "K2",
                    "s_score": 1.0,
                    "posture": posture,
                    "non_promotable": True,
                    "mandala_pass_valid": False,
                    "preview": skel["preview"],
                }
            req_spend = float(payload.get("requested_spend_usdc") or args.get("spend_usdc") or 0.0)
            v_res = verify_mandala_pass(
                pass_obj,
                operation=op_key,
                target_path=skel["target_path"],
                agent_id=agent_id,
                requested_spend_usdc=req_spend,
                consume=consume_pass,
                lakshmi_dir=lakshmi_dir,
            )
            if v_res.get("ok"):
                return {
                    "lane": "red",
                    "decision": "allow",
                    "policy_version": p_ver,
                    "reversibility_class": "irreversible_or_paid",
                    "reasons": red_reasons + ["mandala_pass:verified"],
                    "pattern_hash": skel["pattern_hash"],
                    "catuskoti": "K1",
                    "s_score": 1.0,
                    "posture": posture,
                    "non_promotable": True,
                    "mandala_pass_valid": True,
                    "jti": v_res["jti"],
                    "preview": skel["preview"],
                }
            return {
                "lane": "red",
                "decision": "deny",
                "policy_version": p_ver,
                "reversibility_class": "irreversible_or_paid",
                "reasons": red_reasons + [str(v_res.get("error") or "ERR_MANDALA_REJECTED")],
                "pattern_hash": skel["pattern_hash"],
                "catuskoti": "K2",
                "s_score": 1.0,
                "posture": posture,
                "non_promotable": True,
                "mandala_pass_valid": False,
                "preview": skel["preview"],
            }

        return {
            "lane": "red",
            "decision": "deny" if "red:red_lane_push" in red_reasons else "force_ask",
            "policy_version": p_ver,
            "reversibility_class": "irreversible_or_paid",
            "reasons": red_reasons + ["mandala_pass_required"],
            "pattern_hash": skel["pattern_hash"],
            "catuskoti": "K2",
            "s_score": 1.0,
            "posture": posture,
            "non_promotable": True,
            "mandala_pass_valid": False,
            "operation_key": op_key,
            "preview": skel["preview"],
        }

    # 2. Prior + Provenance Lookup
    pk = f"{agent_id}:{skel['pattern_hash']}"
    pat_row = snap["patterns"].get(pk)
    if pat_row:
        alpha, beta, n_clean, d_sessions, db_nprom = pat_row
    else:
        alpha, beta, n_clean, d_sessions, db_nprom = 1.0, 2.0, 0, 0, False

    prov = snap["provenance"].get(pk) or {}
    on_clock_n = int(prov.get("on_clock_n_clean") or 0)
    on_clock_d = int(prov.get("on_clock_d_sessions") or 0)
    tainted = bool(prov.get("tainted", False))
    recent_faults = int(prov.get("recent_faults") or 0)

    np_amber_reason = classify_non_promotable_amber_reason(
        tool_name, args, payload, cmds, policy_version=p_ver
    )
    non_promotable = bool(skel["non_promotable"] or db_nprom or np_amber_reason)
    eff_clean = on_clock_n if posture == "on_clock" else n_clean
    eff_sessions = on_clock_d if posture == "on_clock" else d_sessions

    s_score = compute_surprise_score(
        alpha=alpha,
        beta=beta,
        n_clean=eff_clean,
        touches_network=skel["touches_network"],
        payload_bucket=skel["payload_bucket"],
    )

    corner, c_reason = evaluate_catuskoti(
        tool_name,
        args,
        payload,
        skel,
        alpha=alpha,
        beta=beta,
        n_clean=n_clean,
        on_clock_n_clean=on_clock_n,
        recent_faults=recent_faults,
        tainted=tainted,
        posture=posture,
    )

    # 3. GREEN Gate Checks (v3 Reversibility-First vs v2.1 Wedge A surprise-gated)
    if p_ver == "v3":
        v3_mod = _load_autonomy_v3()
        red_lane_hold = os.environ.get("RED_LANE", "").strip().upper() == "HOLD"
        no_push_lock = os.environ.get("NO_PUSH", "").strip() == "1"
        lane_v3, rev_class, v3_reasons, rollback_req, rollback_hint = v3_mod.classify_reversibility_v3(
            tool_name,
            args,
            payload,
            cmds,
            skel,
            is_scope_promotable_fn=is_scope_promotable,
            red_lane_hold=red_lane_hold,
            no_push_lock=no_push_lock,
        )
        amber_reasons = [] if lane_v3 == "green" else list(v3_reasons)
        if posture == "on_clock" and tainted:
            amber_reasons.append("taint_wall:off_clock_provenance")
        if recent_faults > 0:
            amber_reasons.append(f"recent_faults:{recent_faults}")
        if corner in ("K2", "K3", "K0a", "K0b") or (str(payload.get("catuskoti") or "").strip() == "K4"):
            amber_reasons.append(f"catuskoti:{corner}:{c_reason}")
        if regime == "critical" and (skel["mutates_disk"] or skel["touches_network"]):
            amber_reasons.append("lakshmi_regime:critical")
        if db_nprom and "non_promotable_sink" not in amber_reasons:
            amber_reasons.append("non_promotable_sink")
        if np_amber_reason and np_amber_reason not in amber_reasons:
            amber_reasons.append(np_amber_reason)

        if not amber_reasons:
            return {
                "lane": "green",
                "decision": "allow",
                "policy_version": "v3",
                "reversibility_class": rev_class,
                "rollback_required": False,
                "rollback_hint": "",
                "reasons": v3_reasons,
                "pattern_hash": skel["pattern_hash"],
                "catuskoti": "K1" if corner == "K4" else corner,
                "s_score": s_score,
                "posture": posture,
                "n_clean": eff_clean,
                "d_sessions": eff_sessions,
                "non_promotable": False,
                "tainted": False,
                "preview": skel["preview"],
            }
        # AMBER path (checks triage ticket or force_ask below)
        ticket = snap["triage_tickets"].get(pk)
        if ticket and (posture != "on_clock" or int(ticket["taint_epoch"]) == taint_epoch):
            if consume_pass:
                _consume_triage_ticket(ticket["triage_id"], lakshmi_dir=lakshmi_dir)
            return {
                "lane": "amber",
                "decision": "allow",
                "policy_version": "v3",
                "reversibility_class": rev_class,
                "rollback_required": rollback_req,
                "rollback_hint": rollback_hint,
                "reasons": amber_reasons + [f"amber_triage:{ticket['action']}"],
                "triage_id": ticket["triage_id"],
                "triage_action": ticket["action"],
                "pattern_hash": skel["pattern_hash"],
                "catuskoti": corner,
                "s_score": s_score,
                "posture": posture,
                "n_clean": eff_clean,
                "d_sessions": eff_sessions,
                "non_promotable": non_promotable or rollback_req,
                "tainted": tainted,
                "preview": skel["preview"],
            }
        triage_id = ""
        if queue_amber:
            triage_id = enqueue_amber_triage(
                agent_id=agent_id,
                session_id=session_id,
                pattern_hash=skel["pattern_hash"],
                posture=posture,
                catuskoti=corner,
                s_score=s_score,
                reasons=amber_reasons,
                preview=skel["preview"],
                taint_epoch=taint_epoch,
                lakshmi_dir=lakshmi_dir,
            )
        return {
            "lane": "amber",
            "decision": "force_ask",
            "policy_version": "v3",
            "reversibility_class": rev_class,
            "rollback_required": rollback_req,
            "rollback_hint": rollback_hint,
            "reasons": amber_reasons,
            "triage_id": triage_id,
            "pattern_hash": skel["pattern_hash"],
            "catuskoti": corner,
            "s_score": s_score,
            "posture": posture,
            "n_clean": eff_clean,
            "d_sessions": eff_sessions,
            "non_promotable": non_promotable or rollback_req,
            "tainted": tainted,
            "preview": skel["preview"],
        }

    req_clean = MUTATING_CLEAN_THRESHOLD if skel["mutates_disk"] else READ_CLEAN_THRESHOLD
    amber_reasons: list[str] = []

    if not is_scope_promotable(skel["scope_root_class"], bool(skel["mutates_disk"])):
        if skel["scope_root_class"] not in SAFE_SCOPE_CLASSES:
            amber_reasons.append(f"scope_outside_workspace:{skel['scope_root_class']}")
        else:
            amber_reasons.append(f"scope_not_writable:{skel['scope_root_class']}")
    if non_promotable:
        amber_reasons.append("non_promotable_sink")
    if np_amber_reason and np_amber_reason not in amber_reasons:
        amber_reasons.append(np_amber_reason)
    if posture == "on_clock" and tainted:
        amber_reasons.append("taint_wall:off_clock_provenance")
    if eff_clean < req_clean:
        amber_reasons.append(f"unverified_clean_count:{eff_clean}<{req_clean}")
    if eff_sessions < MIN_DISTINCT_SESSIONS:
        amber_reasons.append(f"insufficient_sessions:{eff_sessions}<{MIN_DISTINCT_SESSIONS}")
    if recent_faults > 0:
        amber_reasons.append(f"recent_faults:{recent_faults}")
    if corner != "K1":
        amber_reasons.append(f"catuskoti:{corner}:{c_reason}")
    if s_score >= GREEN_SURPRISE_MAX:
        amber_reasons.append(f"surprise:{s_score}>={GREEN_SURPRISE_MAX}")
    if skel["payload_bucket"] in ("large(>=25KB)", "large(>=64KB)"):
        amber_reasons.append("large_inline_write")
    if skel["touches_network"] and eff_clean == 0:
        amber_reasons.append("new_external_endpoint")
    if regime == "critical" and (skel["mutates_disk"] or skel["touches_network"]):
        amber_reasons.append("lakshmi_regime:critical")

    if not amber_reasons:
        return {
            "lane": "green",
            "decision": "allow",
            "reasons": ["green:verified_auto_exec"],
            "pattern_hash": skel["pattern_hash"],
            "catuskoti": corner,
            "s_score": s_score,
            "posture": posture,
            "n_clean": eff_clean,
            "d_sessions": eff_sessions,
            "non_promotable": False,
            "tainted": False,
            "preview": skel["preview"],
        }

    # 4. AMBER Triage Ticket Check / Enqueue
    ticket = snap["triage_tickets"].get(pk)
    if ticket and (posture != "on_clock" or int(ticket["taint_epoch"]) == taint_epoch):
        if consume_pass:
            _consume_triage_ticket(ticket["triage_id"], lakshmi_dir=lakshmi_dir)
        return {
            "lane": "amber",
            "decision": "allow",
            "reasons": amber_reasons + [f"amber_triage:{ticket['action']}"],
            "triage_id": ticket["triage_id"],
            "triage_action": ticket["action"],
            "pattern_hash": skel["pattern_hash"],
            "catuskoti": corner,
            "s_score": s_score,
            "posture": posture,
            "n_clean": eff_clean,
            "d_sessions": eff_sessions,
            "non_promotable": non_promotable,
            "tainted": tainted,
            "preview": skel["preview"],
        }

    triage_id = ""
    if queue_amber:
        triage_id = enqueue_amber_triage(
            agent_id=agent_id,
            session_id=session_id,
            pattern_hash=skel["pattern_hash"],
            posture=posture,
            catuskoti=corner,
            s_score=s_score,
            reasons=amber_reasons,
            preview=skel["preview"],
            taint_epoch=taint_epoch,
            lakshmi_dir=lakshmi_dir,
        )

    return {
        "lane": "amber",
        "decision": "force_ask",
        "reasons": amber_reasons,
        "triage_id": triage_id,
        "pattern_hash": skel["pattern_hash"],
        "catuskoti": corner,
        "s_score": s_score,
        "posture": posture,
        "n_clean": eff_clean,
        "d_sessions": eff_sessions,
        "non_promotable": non_promotable,
        "tainted": tainted,
        "preview": skel["preview"],
    }


# ---------------------------------------------------------------------------
# AMBER Triage Queue & Maker != Checker Verified Post-Tool Promotion
# ---------------------------------------------------------------------------

def enqueue_amber_triage(
    *,
    agent_id: str,
    session_id: str,
    pattern_hash: str,
    posture: str,
    catuskoti: str,
    s_score: float,
    reasons: list[str],
    preview: str,
    taint_epoch: int = 1,
    lakshmi_dir: str | Path | None = None,
) -> str:
    db_path = ensure_ledger_schema(lakshmi_dir)
    triage_id = f"tr-{uuid.uuid4().hex[:12]}"
    con = _connect_rw(db_path)
    try:
        con.execute(
            """
            INSERT INTO amber_triage_queue (
                triage_id, agent_id, session_id, pattern_hash, posture, catuskoti,
                s_score, reasons_json, preview, status, taint_epoch, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,'pending',?,?)
            """,
            (
                triage_id,
                agent_id,
                session_id,
                pattern_hash,
                posture,
                catuskoti,
                float(s_score),
                json.dumps(reasons),
                preview[:200],
                int(taint_epoch),
                _now_iso(),
            ),
        )
        con.commit()
    finally:
        con.close()
    _invalidate_cache(db_path)
    return triage_id


def list_amber_triage(
    *,
    status: str = "pending",
    limit: int = 50,
    lakshmi_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    db_path = ensure_ledger_schema(lakshmi_dir)
    con = _connect_rw(db_path)
    try:
        if status == "all":
            rows = con.execute(
                "SELECT * FROM amber_triage_queue ORDER BY created_at DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT * FROM amber_triage_queue WHERE status=? ORDER BY created_at DESC LIMIT ?",
                (status, int(limit)),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["reasons"] = json.loads(d.pop("reasons_json", "[]"))
            out.append(d)
        return out
    finally:
        con.close()


def _consume_triage_ticket(triage_id: str, *, lakshmi_dir: str | Path | None = None) -> None:
    db_path = ensure_ledger_schema(lakshmi_dir)
    con = _connect_rw(db_path)
    try:
        con.execute(
            "UPDATE amber_triage_queue SET status='consumed', resolved_at=? WHERE triage_id=?",
            (_now_iso(), triage_id),
        )
        con.commit()
    finally:
        con.close()
    _invalidate_cache(db_path)


def resolve_amber_triage(
    target_id_or_hash: str,
    *,
    action: str,
    checker_id: str = "operator-cli",
    lakshmi_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Resolve pending AMBER triage item (`once`, `promote_hint`, `deny`).

    Note: `promote_hint` NEVER directly increments n_clean/alpha (anti-rubber-stamp);
    only real exit-0 Maker != Checker verified runs advance Beta(alpha,beta) & n_clean.
    """
    if action not in ("once", "promote_hint", "deny"):
        return {"ok": False, "error": f"ERR_INVALID_TRIAGE_ACTION:{action}"}

    db_path = ensure_ledger_schema(lakshmi_dir)
    now_iso = _now_iso()
    con = _connect_rw(db_path)
    try:
        row = con.execute(
            "SELECT * FROM amber_triage_queue WHERE (triage_id=? OR pattern_hash=?) AND status='pending' ORDER BY created_at DESC LIMIT 1",
            (target_id_or_hash, target_id_or_hash),
        ).fetchone()
        if row is None:
            return {"ok": False, "error": "ERR_TRIAGE_NOT_FOUND"}

        new_status = {"once": "approved_once", "promote_hint": "promote_hint", "deny": "denied"}[action]
        con.execute(
            "UPDATE amber_triage_queue SET status=?, action=?, checker_id=?, resolved_at=? WHERE triage_id=?",
            (new_status, action, checker_id, now_iso, row["triage_id"]),
        )
        if action == "deny":
            con.execute(
                """
                INSERT INTO pattern_provenance (
                    agent_id, pattern_hash, on_clock_n_clean, on_clock_d_sessions, off_clock_n_clean,
                    tainted, quarantined_epoch, recent_faults, last_catuskoti, updated_at
                ) VALUES (?, ?, 0, 0, 0, 1, 0, 1, 'K2', ?)
                ON CONFLICT(agent_id, pattern_hash) DO UPDATE SET
                    recent_faults = pattern_provenance.recent_faults + 1,
                    last_catuskoti = 'K2',
                    updated_at = excluded.updated_at
                """,
                (row["agent_id"], row["pattern_hash"], now_iso),
            )
            con.execute(
                "UPDATE patterns SET beta = beta + 1.0, last_lane='amber', updated_at=? WHERE agent_id=? AND pattern_hash=?",
                (now_iso, row["agent_id"], row["pattern_hash"]),
            )
        con.commit()
        res = {
            "ok": True,
            "triage_id": str(row["triage_id"]),
            "pattern_hash": str(row["pattern_hash"]),
            "action": action,
            "status": new_status,
            "checker_id": checker_id,
        }
    finally:
        con.close()
    _invalidate_cache(db_path)
    return res


def record_verified_outcome(
    *,
    tool_name: str,
    args: Mapping[str, Any],
    payload: Mapping[str, Any] | None = None,
    cmds: list[str] | None = None,
    exit_code: int,
    maker_id: str,
    checker_id: str,
    posture: str | None = None,
    lakshmi_dir: str | Path | None = None,
    policy_version: str | None = None,
    beta_penalty: float = 1.0,
    force_taint: bool = False,
    force_non_promotable: bool = False,
    receipt_digest: str | None = None,
    kernel_receipt: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Post-tool Maker != Checker verified outcome recorder.

    Only real exit_code == 0 verified runs with maker_id != checker_id update
    Beta(alpha, beta) & n_clean (and on_clock provenance if posture == 'on_clock').
    """
    payload = payload or {}
    if not maker_id or not checker_id or maker_id.strip() == checker_id.strip():
        return {"accepted": False, "reason": "ERR_MAKER_EQUALS_CHECKER"}

    p_ver = _resolve_policy_version(policy_version, payload)
    cmds = extract_commands(args) if cmds is None else cmds
    skel = canonical_skeleton(tool_name, args, payload, cmds)
    is_red, red_reasons, _ = classify_red_boundary(
        tool_name, args, payload, cmds, skel, policy_version=p_ver
    )
    if is_red:
        return {"accepted": False, "reason": "ERR_RED_PATTERN_NON_PROMOTABLE", "red_reasons": red_reasons}
    if skel["non_promotable"] or classify_non_promotable_amber_reason(
        tool_name, args, payload, cmds, policy_version=p_ver
    ):
        return {"accepted": False, "reason": "ERR_NON_PROMOTABLE_SINK"}

    agent_id = str(payload.get("agentId") or os.environ.get("WM_AGENT_ID") or "hydrogen-builder")
    session_id = str(payload.get("conversationId") or payload.get("session_id") or "default")[:32]
    db_path = ensure_ledger_schema(lakshmi_dir)
    snap = _load_snapshot_fast(lakshmi_dir)
    eff_posture = posture if posture in ("on_clock", "off_clock") else _resolve_posture(snap, payload)
    now_iso = _now_iso()
    is_clean_run = (int(exit_code) == 0) and (not force_taint)

    con = _connect_rw(db_path)
    try:
        if receipt_digest and is_clean_run:
            dup = con.execute(
                "SELECT verdict FROM kernel_verifier_receipts WHERE receipt_digest=? AND agent_id=? AND pattern_hash=?",
                (receipt_digest, agent_id, skel["pattern_hash"]),
            ).fetchone()
            if dup and str(dup["verdict"]) == "MATCH":
                return {"accepted": False, "reason": "ERR_REPLAY_RECEIPT_DIGEST"}

        prow = con.execute(
            "SELECT alpha, beta, n_clean, d_sessions, non_promotable FROM patterns WHERE agent_id=? AND pattern_hash=?",
            (agent_id, skel["pattern_hash"]),
        ).fetchone()
        alpha = float(prow["alpha"]) if prow else 1.0
        beta = float(prow["beta"]) if prow else 2.0
        n_clean = int(prow["n_clean"]) if prow else 0
        non_prom = bool(skel["non_promotable"]) or bool(force_non_promotable) or (bool(prow["non_promotable"]) if prow else False)

        prov_row = con.execute(
            "SELECT * FROM pattern_provenance WHERE agent_id=? AND pattern_hash=?",
            (agent_id, skel["pattern_hash"]),
        ).fetchone()
        on_clean = int(prov_row["on_clock_n_clean"]) if prov_row else 0
        off_clean = int(prov_row["off_clock_n_clean"]) if prov_row else 0
        recent_faults = int(prov_row["recent_faults"]) if prov_row else 0
        tainted = bool(prov_row["tainted"]) if prov_row else False

        if is_clean_run:
            alpha += 1.0
            n_clean += 1
            con.execute(
                """
                INSERT INTO pattern_sessions (agent_id, pattern_hash, session_id, posture, clean_runs, first_seen_at)
                VALUES (?,?,?,?,1,?)
                ON CONFLICT(agent_id, pattern_hash, session_id, posture) DO UPDATE SET
                    clean_runs = pattern_sessions.clean_runs + 1
                """,
                (agent_id, skel["pattern_hash"], session_id, eff_posture, now_iso),
            )
            d_sessions = int(
                con.execute(
                    "SELECT COUNT(DISTINCT session_id) FROM pattern_sessions WHERE agent_id=? AND pattern_hash=?",
                    (agent_id, skel["pattern_hash"]),
                ).fetchone()[0]
            )
            on_sessions = int(
                con.execute(
                    "SELECT COUNT(DISTINCT session_id) FROM pattern_sessions WHERE agent_id=? AND pattern_hash=? AND posture='on_clock'",
                    (agent_id, skel["pattern_hash"]),
                ).fetchone()[0]
            )
            if eff_posture == "on_clock":
                on_clean += 1
                recent_faults = 0
                req_n = MUTATING_CLEAN_THRESHOLD if skel["mutates_disk"] else READ_CLEAN_THRESHOLD
                if on_clean >= req_n and on_sessions >= MIN_DISTINCT_SESSIONS:
                    tainted = False
            else:
                off_clean += 1
                tainted = True
            last_cat = "K1" if (eff_posture == "on_clock" and not tainted and recent_faults == 0) else "K4"
        else:
            beta += float(beta_penalty)
            recent_faults += 1
            if force_taint:
                tainted = True
            d_sessions = int(
                con.execute(
                    "SELECT COUNT(DISTINCT session_id) FROM pattern_sessions WHERE agent_id=? AND pattern_hash=?",
                    (agent_id, skel["pattern_hash"]),
                ).fetchone()[0]
            )
            on_sessions = int(
                con.execute(
                    "SELECT COUNT(DISTINCT session_id) FROM pattern_sessions WHERE agent_id=? AND pattern_hash=? AND posture='on_clock'",
                    (agent_id, skel["pattern_hash"]),
                ).fetchone()[0]
            )
            last_cat = "K3" if (force_taint or n_clean > 0) else "K2"

        s_score = compute_surprise_score(
            alpha=alpha,
            beta=beta,
            n_clean=on_clean if eff_posture == "on_clock" else n_clean,
            touches_network=skel["touches_network"],
            payload_bucket=skel["payload_bucket"],
        )
        req_n = MUTATING_CLEAN_THRESHOLD if skel["mutates_disk"] else READ_CLEAN_THRESHOLD
        promoted = (
            is_clean_run
            and (not non_prom)
            and is_scope_promotable(str(skel["scope_root_class"]), bool(skel["mutates_disk"]))
            and eff_posture == "on_clock"
            and not tainted
            and recent_faults == 0
            and on_clean >= req_n
            and on_sessions >= MIN_DISTINCT_SESSIONS
            and s_score < GREEN_SURPRISE_MAX
            and last_cat == "K1"
        )
        last_lane = "green" if promoted else "amber"

        con.execute(
            """
            INSERT INTO patterns (
                agent_id, pattern_hash, tool_name, exec_basename, flag_shape, scope_root_class,
                mutates_disk, touches_network, payload_bucket, alpha, beta, n_clean, d_sessions,
                non_promotable, last_session_id, last_lane, last_s_score, promoted_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(agent_id, pattern_hash) DO UPDATE SET
                alpha=excluded.alpha,
                beta=excluded.beta,
                n_clean=excluded.n_clean,
                d_sessions=excluded.d_sessions,
                non_promotable=MAX(patterns.non_promotable, excluded.non_promotable),
                last_session_id=excluded.last_session_id,
                last_lane=excluded.last_lane,
                last_s_score=excluded.last_s_score,
                promoted_at=COALESCE(patterns.promoted_at, excluded.promoted_at),
                updated_at=excluded.updated_at
            """,
            (
                agent_id,
                skel["pattern_hash"],
                skel["tool_name"],
                skel["exec_basename"],
                skel["flag_shape"],
                skel["scope_root_class"],
                int(skel["mutates_disk"]),
                int(skel["touches_network"]),
                skel["payload_bucket"],
                alpha,
                beta,
                n_clean,
                d_sessions,
                int(non_prom),
                session_id,
                last_lane,
                s_score,
                now_iso if promoted else None,
                now_iso,
            ),
        )
        con.execute(
            """
            INSERT INTO pattern_provenance (
                agent_id, pattern_hash, on_clock_n_clean, on_clock_d_sessions, off_clock_n_clean,
                tainted, quarantined_epoch, recent_faults, last_catuskoti, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(agent_id, pattern_hash) DO UPDATE SET
                on_clock_n_clean=excluded.on_clock_n_clean,
                on_clock_d_sessions=excluded.on_clock_d_sessions,
                off_clock_n_clean=excluded.off_clock_n_clean,
                tainted=excluded.tainted,
                recent_faults=excluded.recent_faults,
                last_catuskoti=excluded.last_catuskoti,
                updated_at=excluded.updated_at
            """,
            (
                agent_id,
                skel["pattern_hash"],
                on_clean,
                on_sessions,
                off_clean,
                int(tainted),
                0,
                recent_faults,
                last_cat,
                now_iso,
            ),
        )
        if receipt_digest or kernel_receipt is not None:
            krec = dict(kernel_receipt or {})
            k_obs = str(krec.get("observer") or "unknown")
            k_verdict = str(krec.get("verdict") or ("MATCH" if is_clean_run else "MISMATCH"))
            k_scope_ok = 1 if (is_clean_run and bool(krec.get("scope_ok", True))) else 0
            k_beta_delta = 0.0 if is_clean_run else float(beta_penalty)
            k_viol = json.dumps(list(krec.get("violations") or []), ensure_ascii=False)
            k_digest = receipt_digest or f"fault:{uuid.uuid4().hex}"
            k_scitt_stmt = str(krec.get("scitt_statement_sha256") or "")
            k_scitt_head = str(krec.get("scitt_chain_head") or "")
            k_ea_sha = str(krec.get("effect_assurance_sha256") or "")
            k_ec_sha = str(krec.get("effect_check_sha256") or "")
            con.execute(
                """
                INSERT OR REPLACE INTO kernel_verifier_receipts (
                    receipt_digest, agent_id, pattern_hash, checker_id, observer,
                    verdict, scope_ok, beta_delta, violations_json, recorded_at,
                    scitt_statement_sha256, scitt_chain_head, effect_assurance_sha256, effect_check_sha256
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    k_digest,
                    agent_id,
                    skel["pattern_hash"],
                    checker_id,
                    k_obs,
                    k_verdict,
                    k_scope_ok,
                    k_beta_delta,
                    k_viol,
                    now_iso,
                    k_scitt_stmt,
                    k_scitt_head,
                    k_ea_sha,
                    k_ec_sha,
                ),
            )
        con.commit()
    finally:
        con.close()
    _invalidate_cache(db_path)
    return {
        "accepted": True,
        "pattern_hash": skel["pattern_hash"],
        "posture": eff_posture,
        "alpha": alpha,
        "beta": beta,
        "n_clean": n_clean,
        "on_clock_n_clean": on_clean,
        "on_clock_d_sessions": on_sessions,
        "tainted": tainted,
        "recent_faults": recent_faults,
        "catuskoti": last_cat,
        "s_score": s_score,
        "promoted_green": promoted,
    }


def record_mandala_verified_outcome(
    *,
    tool_name: str,
    args: Mapping[str, Any],
    payload: Mapping[str, Any] | None = None,
    cmds: list[str] | None = None,
    exit_code: int,
    maker_id: str,
    receipt: Mapping[str, Any],
    workspace_root: str | Path | None = None,
    declared_writes: list[str] | tuple[str, ...] | None = None,
    declared_signature: Mapping[str, Any] | None = None,
    egress_events: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...] | None = None,
    egress_allowlist: list[str] | tuple[str, ...] | None = None,
    posture: str | None = None,
    lakshmi_dir: str | Path | None = None,
    policy_version: str | None = None,
    strict_incomplete_demote: bool = False,
) -> dict[str, Any]:
    """Opt-in MANDALA_OS kernel verifier bridge entry point for Maker != Checker."""
    import sys as _sys

    hooks_dir = str(Path(__file__).resolve().parent)
    if hooks_dir not in _sys.path:
        _sys.path.insert(0, hooks_dir)
    import mandala_verifier_bridge as mvb  # noqa: E402

    bridge_res = mvb.evaluate_mandala_effect_receipt(
        receipt,
        tool_name=tool_name,
        args=args,
        payload=payload,
        cmds=cmds,
        maker_id=maker_id,
        workspace_root=workspace_root,
        declared_writes=declared_writes,
        declared_signature=declared_signature,
        egress_events=egress_events,
        egress_allowlist=egress_allowlist,
        policy_version=policy_version,
        strict_incomplete_demote=strict_incomplete_demote,
    )

    if not bridge_res.get("accepted"):
        if bridge_res.get("demote"):
            eff_exit = int(exit_code) if int(exit_code) != 0 else 1
            ledger_res = record_verified_outcome(
                tool_name=tool_name,
                args=args,
                payload=payload,
                cmds=cmds,
                exit_code=eff_exit,
                maker_id=maker_id,
                checker_id=str(bridge_res["checker_id"]),
                posture=posture,
                lakshmi_dir=lakshmi_dir,
                policy_version=policy_version,
                beta_penalty=float(bridge_res.get("beta_penalty", 5.0)),
                force_taint=bool(bridge_res.get("force_taint", True)),
                force_non_promotable=bool(bridge_res.get("force_non_promotable", False)),
                receipt_digest=str(bridge_res.get("receipt_digest") or "") or None,
                kernel_receipt=bridge_res,
            )
            out = dict(ledger_res)
            out["accepted"] = False
            out["reason"] = bridge_res.get("reason", "ERR_MANDALA_EFFECT_VIOLATION")
            out["bridge"] = bridge_res
            return out
        return {
            "accepted": False,
            "reason": bridge_res.get("reason", "ERR_MANDALA_EFFECT_REJECTED"),
            "pattern_hash": bridge_res.get("pattern_hash", ""),
            "promoted_green": False,
            "bridge": bridge_res,
        }

    ledger_res = record_verified_outcome(
        tool_name=tool_name,
        args=args,
        payload=payload,
        cmds=cmds,
        exit_code=int(exit_code),
        maker_id=maker_id,
        checker_id=str(bridge_res["checker_id"]),
        posture=posture,
        lakshmi_dir=lakshmi_dir,
        policy_version=policy_version,
        receipt_digest=str(bridge_res.get("receipt_digest") or "") or None,
        kernel_receipt=bridge_res,
    )
    out = dict(ledger_res)
    out["bridge"] = bridge_res
    return out


# ---------------------------------------------------------------------------
# B2D whitemagic-pay Unification (MandalaPass <-> x402 SpendGrant + wm.pcpe.v1)
# ---------------------------------------------------------------------------

def _normalize_origin(origin: str) -> str:
    parsed = urlsplit(origin)
    if parsed.username or parsed.password or parsed.fragment or not parsed.hostname:
        raise ValueError("origin must have a host and no credentials or fragment")
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1")
    ):
        raise ValueError("HTTPS is required except for explicit loopback URLs")
    if parsed.path not in ("", "/") or parsed.query:
        raise ValueError("grant origin must not contain a path or query")
    port = parsed.port
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    if port is not None and port != (443 if parsed.scheme == "https" else 80):
        host += f":{port}"
    return f"{parsed.scheme}://{host}"


def _evm_address(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-fA-F]{40}", value):
        raise ValueError("asset and pay_to must be explicit EVM addresses")
    return value.lower()


def check_x402_header_headroom(header_b64: str) -> dict[str, Any]:
    """Check P6 PAYMENT-REQUIRED base64 header size against 6.5 KiB / 8,192 B ceilings."""
    nbytes = len(header_b64.encode("ascii", errors="ignore"))
    return {
        "bytes": nbytes,
        "within_p6_ceiling": nbytes <= MAX_PAYMENT_REQUIRED_B64_BYTES,
        "within_nginx_ceiling": nbytes <= 8192,
        "headroom_p6_bytes": MAX_PAYMENT_REQUIRED_B64_BYTES - nbytes,
    }


def mandala_pass_to_x402_spend_grant(
    mandala_pass: Mapping[str, Any],
    *,
    origin: str,
    network: str,
    asset: str,
    pay_to: str,
    allowed_amounts: tuple[str | int, ...] | list[str | int] | None = None,
    domain_name: str = "USD Coin",
    domain_version: str = "2",
    signing_key: bytes | str | None = None,
    lakshmi_dir: str | Path | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Derive a caller-owned x402 SpendGrant dict bounded by MandalaPass max_spend_usdc."""
    v = verify_mandala_pass(
        mandala_pass,
        operation="x402:pay",
        consume=False,
        signing_key=signing_key,
        lakshmi_dir=lakshmi_dir,
        now_ts=now_ts,
    )
    if not v.get("ok"):
        raise ValueError(f"ERR_MANDALA_PASS_INVALID:{v.get('error')}")

    norm_origin = _normalize_origin(origin)
    parsed_host = urlsplit(norm_origin).hostname or ""
    net_allow = {str(h).lower() for h in (mandala_pass.get("net_allowlist") or [])}
    if not net_allow or (parsed_host.lower() not in net_allow and norm_origin.lower() not in net_allow):
        raise ValueError(f"ERR_ORIGIN_NOT_IN_MANDALA_NET_ALLOWLIST:{parsed_host}")

    max_usdc = float(mandala_pass.get("max_spend_usdc") or 0.0)
    max_atomic = int(round(max_usdc * 1_000_000))
    if max_atomic <= 0:
        raise ValueError("ERR_ZERO_SPEND_CAP")

    if allowed_amounts is None:
        # Default to whitemagic-pay TIER_PRICES capped by max_atomic
        cand = [1000, 2000, 10000, 50000, 500000]
        capped = [str(a) for a in cand if a <= max_atomic]
        amounts_tuple = tuple(capped) if capped else (str(max_atomic),)
    else:
        parsed_amts = []
        for a in allowed_amounts:
            ai = int(a)
            if ai <= 0 or ai > max_atomic:
                raise ValueError("ERR_ALLOWED_AMOUNT_EXCEEDS_MANDALA_CAP")
            parsed_amts.append(str(ai))
        amounts_tuple = tuple(parsed_amts)

    return {
        "schema": "whitemagic-pay.spend_grant/1.0",
        "origin": norm_origin,
        "network": str(network),
        "asset": _evm_address(asset),
        "pay_to": _evm_address(pay_to),
        "allowed_amounts": list(amounts_tuple),
        "max_total_amount": str(max_atomic),
        "domain_name": domain_name,
        "domain_version": domain_version,
        "mandala_pass_id": str(mandala_pass["pass_id"]),
        "mandala_jti": str(mandala_pass["jti"]),
        "max_spend_usdc": max_usdc,
    }


def build_pcpe_cpr_bridge(
    mandala_pass: Mapping[str, Any],
    *,
    tool_name: str,
    input_digest: str,
    output_digest: str,
    payment_tx_hash: str,
    spend_usdc: float,
    payment_protocol: str = "x402/v2",
    network: str = "eip155:8453",
    landlock_policy_hash: str = "sha384:landlock-abi6-default",
    landlock_abi: int = 6,
    rust_guard_passed: bool = True,
    cose_alg: int = -8,
    seq: int = 1,
    prev_receipt_digest: str | None = None,
) -> dict[str, Any]:
    """Construct a wm.pcpe.v1 + continuity-receipt/0.7 bridge envelope bound to MandalaPass."""
    if payment_protocol not in SUPPORTED_PAYMENT_PROTOCOLS:
        raise ValueError(f"unsupported payment protocol: {payment_protocol!r}")
    if cose_alg not in SUPPORTED_PCPE_ALGS:
        raise ValueError(f"unsupported cose_alg: {cose_alg!r}")
    if landlock_abi < 6:
        raise ValueError("landlock_abi must be >= 6")
    max_usdc = float(mandala_pass.get("max_spend_usdc") or 0.0)
    if float(spend_usdc) < 0.0 or float(spend_usdc) > max_usdc + 1e-12:
        raise ValueError("ERR_SPEND_EXCEEDS_MANDALA_CAP")
    if not payment_tx_hash:
        raise ValueError("payment_tx_hash is required")

    receipt_id = f"urn:uuid:{uuid.uuid4()}"
    verdict = "allow" if rust_guard_passed else "deny"
    envelope: dict[str, Any] = {
        "schema": "continuity-receipt/0.7",
        "profile": "wm.pcpe.v1",
        "receipt_id": receipt_id,
        "seq": int(seq),
        "prev_receipt_digest": prev_receipt_digest,
        "hash_alg": "sha384",
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "issuer": {
            "id": str(mandala_pass.get("issuer_did") or "did:key:lucas-operator"),
            "alg": "ed25519" if cose_alg == -8 else ("ml-dsa-87" if cose_alg == -50 else "cose"),
            "cose_alg": int(cose_alg),
        },
        "execution": {
            "tool_name": tool_name,
            "input_digest": input_digest,
            "output_digest": output_digest,
        },
        "gate": {
            "model_id": "wedge-a-lane-promoter",
            "arithmetic": "exact_int8_i32_acc",
            "rust_guard_passed": bool(rust_guard_passed),
            "verdict": verdict,
            "mandala_pass_id": str(mandala_pass.get("pass_id") or ""),
            "mandala_jti": str(mandala_pass.get("jti") or ""),
        },
        "sandbox": {
            "policy_hash": landlock_policy_hash,
            "landlock_abi": int(landlock_abi),
            "scope_root": str(mandala_pass.get("scope_root") or ""),
        },
        "payment": {
            "protocol": payment_protocol,
            "tx_hash": payment_tx_hash,
            "network": network,
            "spend_usdc": round(float(spend_usdc), 6),
            "max_spend_usdc": round(max_usdc, 6),
        },
    }
    canon = json.dumps(envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    envelope["envelope_digest"] = "sha384:" + hashlib.sha384(canon).hexdigest()
    envelope["continuity_pointer"] = {
        "schema": "mandala-cpr-pointer/0.5",
        "bundle_sha256": "sha256:" + hashlib.sha256(canon).hexdigest(),
        "receipt_id": receipt_id,
        "mandala_jti": str(mandala_pass.get("jti") or ""),
    }
    return envelope


def verify_pcpe_bridge_envelope(
    envelope: Mapping[str, Any],
    *,
    mandala_pass: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Offline C1..C7 + MandalaPass budget check for wm.pcpe.v1 bridge envelopes."""
    if envelope.get("profile") != "wm.pcpe.v1":
        return {"ok": False, "error": "unexpected_profile"}
    if not envelope.get("receipt_id"):
        return {"ok": False, "error": "missing_receipt_id"}
    issuer = envelope.get("issuer") or {}
    if issuer.get("cose_alg") not in SUPPORTED_PCPE_ALGS:
        return {"ok": False, "error": "invalid_cose_alg"}
    execution = envelope.get("execution") or {}
    if not execution.get("tool_name"):
        return {"ok": False, "error": "missing_tool_name"}
    gate = envelope.get("gate") or {}
    if not gate.get("rust_guard_passed") or gate.get("verdict") != "allow":
        return {"ok": False, "error": "gate_veto_failed_closed"}
    if gate.get("arithmetic") != "exact_int8_i32_acc":
        return {"ok": False, "error": "invalid_arithmetic"}
    sandbox = envelope.get("sandbox") or {}
    if not sandbox.get("policy_hash") or int(sandbox.get("landlock_abi") or 0) < 6:
        return {"ok": False, "error": "invalid_sandbox"}
    payment = envelope.get("payment") or {}
    if payment.get("protocol") not in SUPPORTED_PAYMENT_PROTOCOLS or not payment.get("tx_hash"):
        return {"ok": False, "error": "invalid_payment"}
    if float(payment.get("spend_usdc") or 0.0) > float(payment.get("max_spend_usdc") or 0.0) + 1e-12:
        return {"ok": False, "error": "spend_exceeds_max_spend_usdc"}
    if mandala_pass is not None:
        if gate.get("mandala_jti") != mandala_pass.get("jti"):
            return {"ok": False, "error": "mandala_jti_mismatch"}
        if float(payment.get("spend_usdc") or 0.0) > float(mandala_pass.get("max_spend_usdc") or 0.0) + 1e-12:
            return {"ok": False, "error": "spend_exceeds_mandala_pass_cap"}
    return {
        "ok": True,
        "primitive": "wm.pcpe.v1",
        "receipt_id": envelope["receipt_id"],
        "mandala_jti": gate.get("mandala_jti"),
        "tx_hash": payment["tx_hash"],
    }


# ---------------------------------------------------------------------------
# Legacy Pattern Hash Reconciliation
# ---------------------------------------------------------------------------

def _canonical_hash_from_columns(
    tool_name: str,
    exec_basename: str,
    flag_shape: str,
    scope_root_class: str,
    mutates_disk: bool,
    touches_network: bool,
    payload_bucket: str,
) -> tuple[str, str, bool, str]:
    new_scope = scope_root_class
    if new_scope == "workspace_or_other":
        if tool_name in _CONTROL_PLANE_TOOLS:
            new_scope = "control_plane"
        elif tool_name == "call_mcp_tool" or tool_name.startswith("mcp_"):
            new_scope = "mcp_tool"
    new_mutates = bool(mutates_disk) or (tool_name in _MUTATING_TOOLS) or tool_name.endswith("_apply_edits")
    new_flag_shape = flag_shape
    if tool_name not in ("run_command", "Bash", "execute_command", "bash", "sh") and (
        "," in flag_shape or flag_shape in _EXCLUDED_FLAG_SHAPE_KEYS
    ):
        kept = sorted({k for k in flag_shape.split(",") if k and k not in _EXCLUDED_FLAG_SHAPE_KEYS})[:10]
        new_flag_shape = ",".join(kept)
    canonical = [
        tool_name,
        exec_basename,
        new_flag_shape,
        new_scope,
        bool(new_mutates),
        bool(touches_network),
        payload_bucket,
    ]
    phash = hashlib.sha256(
        json.dumps(canonical, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest()
    return phash, new_scope, new_mutates, new_flag_shape


def reconcile_pattern_hashes(
    lakshmi_dir: str | Path | None = None,
    *,
    dry_run: bool = False,
    unpoison_transient: bool = False,
) -> dict[str, Any]:
    """Migrate legacy pattern_ledger.db rows into unified canonical hashes and refresh priors cache."""
    db_path = ensure_ledger_schema(lakshmi_dir)
    backup_path = ""
    if unpoison_transient and not dry_run and db_path.exists():
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        bak = db_path.with_name(f"{db_path.name}.{ts}.bak")
        src_con = sqlite3.connect(db_path, timeout=2.0)
        try:
            bak_con = sqlite3.connect(bak)
            try:
                src_con.backup(bak_con)
            finally:
                bak_con.close()
        finally:
            src_con.close()
        backup_path = str(bak)
    con = _connect_rw(db_path)
    migrated = 0
    merged = 0
    demoted_violations = 0
    unpoisoned = 0
    unpoisoned_sample_hashes: list[str] = []
    scanned = 0
    details: list[dict[str, str]] = []
    now_iso = _now_iso()
    try:
        rows = con.execute("SELECT * FROM patterns").fetchall()
        scanned = len(rows)
        for r in rows:
            agent_id = str(r["agent_id"])
            old_hash = str(r["pattern_hash"])
            tool_name = str(r["tool_name"])
            exec_basename = str(r["exec_basename"])
            flag_shape = str(r["flag_shape"])
            old_scope = str(r["scope_root_class"])
            old_mutates = bool(r["mutates_disk"])
            touches_network = bool(r["touches_network"])
            payload_bucket = str(r["payload_bucket"])
            old_non_prom = bool(r["non_promotable"])
            old_lane = str(r["last_lane"] or "amber")

            new_hash, new_scope, new_mutates, new_flag_shape = _canonical_hash_from_columns(
                tool_name, exec_basename, flag_shape, old_scope, old_mutates, touches_network, payload_bucket
            )
            structural_non_prom = _is_row_non_promotable(
                exec_basename, new_flag_shape, False, tool_name=tool_name
            )
            row_unpoisoned = (
                unpoison_transient
                and old_non_prom
                and (not structural_non_prom)
                and float(r["beta"]) <= 2.0
            )
            row_non_prom = (
                False
                if row_unpoisoned
                else _is_row_non_promotable(
                    exec_basename, new_flag_shape, old_non_prom, tool_name=tool_name
                )
            )
            s_score_check = compute_surprise_score(
                alpha=float(r["alpha"]),
                beta=float(r["beta"]),
                n_clean=int(r["n_clean"]),
                touches_network=touches_network,
                payload_bucket=payload_bucket,
            )
            req_n_check = MUTATING_CLEAN_THRESHOLD if new_mutates else READ_CLEAN_THRESHOLD
            is_green_check = (
                (not row_non_prom)
                and is_scope_promotable(new_scope, new_mutates)
                and int(r["n_clean"]) >= req_n_check
                and int(r["d_sessions"]) >= MIN_DISTINCT_SESSIONS
                and s_score_check < GREEN_SURPRISE_MAX
            )
            new_lane_check = "green" if is_green_check else "amber"
            needs_violation_fix = (
                (row_non_prom != old_non_prom)
                or (old_lane == "green" and new_lane_check != "green")
                or (row_unpoisoned and old_lane != new_lane_check)
            )
            if (
                new_hash == old_hash
                and new_scope == old_scope
                and new_mutates == old_mutates
                and new_flag_shape == flag_shape
                and not needs_violation_fix
            ):
                continue

            details.append(
                {
                    "agent_id": agent_id,
                    "tool_name": tool_name,
                    "old_hash": old_hash,
                    "new_hash": new_hash,
                    "old_scope": old_scope,
                    "new_scope": new_scope,
                    "old_flag_shape": flag_shape,
                    "new_flag_shape": new_flag_shape,
                }
            )
            if row_unpoisoned:
                unpoisoned += 1
                if len(unpoisoned_sample_hashes) < 20:
                    unpoisoned_sample_hashes.append(new_hash)
            if dry_run:
                existing = con.execute(
                    "SELECT 1 FROM patterns WHERE agent_id=? AND pattern_hash=?",
                    (agent_id, new_hash),
                ).fetchone()
                if old_lane == "green" and new_lane_check != "green":
                    demoted_violations += 1
                if existing and new_hash != old_hash:
                    merged += 1
                else:
                    migrated += 1
                continue

            existing = con.execute(
                "SELECT * FROM patterns WHERE agent_id=? AND pattern_hash=?",
                (agent_id, new_hash),
            ).fetchone()

            if existing is not None and new_hash != old_hash:
                # Merge old_hash into existing new_hash row
                m_alpha = max(1.0, float(existing["alpha"]) + max(0.0, float(r["alpha"]) - 1.0))
                m_beta = max(2.0, float(existing["beta"]) + max(0.0, float(r["beta"]) - 2.0))
                m_n_clean = int(existing["n_clean"]) + int(r["n_clean"])
                ex_structural_np = _is_row_non_promotable(
                    str(existing["exec_basename"]),
                    str(existing["flag_shape"]),
                    False,
                    tool_name=str(existing["tool_name"]),
                )
                ex_unpoison_ok = (
                    unpoison_transient
                    and (not ex_structural_np)
                    and float(existing["beta"]) <= 2.0
                )
                ex_eff_non_prom = False if ex_unpoison_ok else bool(existing["non_promotable"])
                m_non_prom = int(row_non_prom or ex_eff_non_prom)
                m_promoted = existing["promoted_at"] or r["promoted_at"]

                for ps in con.execute(
                    "SELECT session_id, posture, clean_runs, first_seen_at FROM pattern_sessions WHERE agent_id=? AND pattern_hash=?",
                    (agent_id, old_hash),
                ).fetchall():
                    con.execute(
                        """
                        INSERT INTO pattern_sessions (agent_id, pattern_hash, session_id, posture, clean_runs, first_seen_at)
                        VALUES (?,?,?,?,?,?)
                        ON CONFLICT(agent_id, pattern_hash, session_id, posture) DO UPDATE SET
                            clean_runs = pattern_sessions.clean_runs + excluded.clean_runs,
                            first_seen_at = MIN(pattern_sessions.first_seen_at, excluded.first_seen_at)
                        """,
                        (agent_id, new_hash, ps["session_id"], ps["posture"], int(ps["clean_runs"]), ps["first_seen_at"]),
                    )
                con.execute("DELETE FROM pattern_sessions WHERE agent_id=? AND pattern_hash=?", (agent_id, old_hash))

                for psd in con.execute(
                    "SELECT session_date FROM pattern_session_days WHERE agent_id=? AND pattern_hash=?",
                    (agent_id, old_hash),
                ).fetchall():
                    con.execute(
                        "INSERT OR IGNORE INTO pattern_session_days (agent_id, pattern_hash, session_date) VALUES (?,?,?)",
                        (agent_id, new_hash, psd["session_date"]),
                    )
                con.execute("DELETE FROM pattern_session_days WHERE agent_id=? AND pattern_hash=?", (agent_id, old_hash))

                ps_sess_cnt = int(
                    con.execute(
                        "SELECT COUNT(DISTINCT session_id) FROM pattern_sessions WHERE agent_id=? AND pattern_hash=?",
                        (agent_id, new_hash),
                    ).fetchone()[0]
                )
                m_d_sessions = max(int(existing["d_sessions"]), int(r["d_sessions"]), ps_sess_cnt)

                old_prov = con.execute(
                    "SELECT * FROM pattern_provenance WHERE agent_id=? AND pattern_hash=?",
                    (agent_id, old_hash),
                ).fetchone()
                if old_prov is not None:
                    ex_prov = con.execute(
                        "SELECT * FROM pattern_provenance WHERE agent_id=? AND pattern_hash=?",
                        (agent_id, new_hash),
                    ).fetchone()
                    on_sess_cnt = int(
                        con.execute(
                            "SELECT COUNT(DISTINCT session_id) FROM pattern_sessions WHERE agent_id=? AND pattern_hash=? AND posture='on_clock'",
                            (agent_id, new_hash),
                        ).fetchone()[0]
                    )
                    if ex_prov is not None:
                        con.execute(
                            """
                            UPDATE pattern_provenance SET
                                on_clock_n_clean=?,
                                on_clock_d_sessions=?,
                                off_clock_n_clean=?,
                                tainted=?,
                                quarantined_epoch=MAX(quarantined_epoch, ?),
                                recent_faults=?,
                                updated_at=?
                            WHERE agent_id=? AND pattern_hash=?
                            """,
                            (
                                int(ex_prov["on_clock_n_clean"]) + int(old_prov["on_clock_n_clean"]),
                                max(int(ex_prov["on_clock_d_sessions"]), int(old_prov["on_clock_d_sessions"]), on_sess_cnt),
                                int(ex_prov["off_clock_n_clean"]) + int(old_prov["off_clock_n_clean"]),
                                int(bool(ex_prov["tainted"]) or bool(old_prov["tainted"])),
                                int(old_prov["quarantined_epoch"]),
                                int(ex_prov["recent_faults"]) + int(old_prov["recent_faults"]),
                                now_iso,
                                agent_id,
                                new_hash,
                            ),
                        )
                        con.execute(
                            "DELETE FROM pattern_provenance WHERE agent_id=? AND pattern_hash=?",
                            (agent_id, old_hash),
                        )
                    else:
                        con.execute(
                            "UPDATE pattern_provenance SET pattern_hash=?, updated_at=? WHERE agent_id=? AND pattern_hash=?",
                            (new_hash, now_iso, agent_id, old_hash),
                        )

                for tbl in ("amber_triage_queue", "shadow_observations", "taint_quarantine_log"):
                    con.execute(
                        f"UPDATE {tbl} SET pattern_hash=? WHERE agent_id=? AND pattern_hash=?",
                        (new_hash, agent_id, old_hash),
                    )

                s_score = compute_surprise_score(
                    alpha=m_alpha,
                    beta=m_beta,
                    n_clean=m_n_clean,
                    touches_network=touches_network,
                    payload_bucket=payload_bucket,
                )
                req_n = MUTATING_CLEAN_THRESHOLD if new_mutates else READ_CLEAN_THRESHOLD
                is_green = (
                    (not m_non_prom)
                    and is_scope_promotable(new_scope, new_mutates)
                    and m_n_clean >= req_n
                    and m_d_sessions >= MIN_DISTINCT_SESSIONS
                    and s_score < GREEN_SURPRISE_MAX
                )
                if (old_lane == "green" or str(existing["last_lane"] or "") == "green") and not is_green:
                    demoted_violations += 1
                con.execute(
                    """
                    UPDATE patterns SET
                        scope_root_class=?,
                        mutates_disk=?,
                        alpha=?,
                        beta=?,
                        n_clean=?,
                        d_sessions=?,
                        non_promotable=?,
                        last_lane=?,
                        last_s_score=?,
                        promoted_at=?,
                        updated_at=?
                    WHERE agent_id=? AND pattern_hash=?
                    """,
                    (
                        new_scope,
                        int(new_mutates),
                        m_alpha,
                        m_beta,
                        m_n_clean,
                        m_d_sessions,
                        m_non_prom,
                        "green" if is_green else "amber",
                        s_score,
                        m_promoted,
                        now_iso,
                        agent_id,
                        new_hash,
                    ),
                )
                con.execute("DELETE FROM patterns WHERE agent_id=? AND pattern_hash=?", (agent_id, old_hash))
                merged += 1
            else:
                # Re-key / enforce invariants in place
                s_score = s_score_check
                is_green = is_green_check
                if old_lane == "green" and not is_green:
                    demoted_violations += 1
                con.execute(
                    """
                    UPDATE patterns SET
                        pattern_hash=?,
                        flag_shape=?,
                        scope_root_class=?,
                        mutates_disk=?,
                        non_promotable=?,
                        last_lane=?,
                        last_s_score=?,
                        updated_at=?
                    WHERE agent_id=? AND pattern_hash=?
                    """,
                    (
                        new_hash,
                        new_flag_shape,
                        new_scope,
                        int(new_mutates),
                        int(row_non_prom),
                        "green" if is_green else "amber",
                        s_score,
                        now_iso,
                        agent_id,
                        old_hash,
                    ),
                )
                if new_hash != old_hash:
                    for tbl in (
                        "pattern_sessions",
                        "pattern_session_days",
                        "pattern_provenance",
                        "amber_triage_queue",
                        "shadow_observations",
                        "taint_quarantine_log",
                    ):
                        con.execute(
                            f"UPDATE {tbl} SET pattern_hash=? WHERE agent_id=? AND pattern_hash=?",
                            (new_hash, agent_id, old_hash),
                        )
                migrated += 1

        if not dry_run:
            con.commit()
    finally:
        con.close()

    if not dry_run:
        _invalidate_cache(db_path)

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "unpoison_transient": bool(unpoison_transient),
        "backup_path": backup_path,
        "scanned": scanned,
        "migrated": migrated,
        "merged": merged,
        "demoted_violations": demoted_violations,
        "unpoisoned": unpoisoned,
        "unpoisoned_sample_hashes": unpoisoned_sample_hashes,
        "details": details[:50],
    }


_NOISE_SESSION_PREFIXES = (
    "lat-",
    "py-conv",
    "rust-conv",
    "gas-",
    "v3c-",
    "conv-115k",
    "wal-",
    "sess-post-",
    "v450-",
    "test-conv-",
    "other-tab-",
    "sim-edit-",
    "sim-cmd-",
    "polltest-",
    "v41-",
    "v44-",
    "v442-",
    "v411-",
    "headless-",
    "coord-conv-",
    "serial-python-",
    "serial-rust-",
    "conv-ro-",
    "conv-rw-",
    "conv-ovr-",
    "conv-off-",
    "ide-",
    "ovr-",
    "smoke-hub",
    "reset-python-",
    "off-conv-",
)
_NOISE_SESSION_EXACT = frozenset(
    {
        "jan12-guard",
        "sim-corrupt",
        "cua-loop-conv",
        "other-tab",
        "cli-path",
        "cli-surface",
        "sangha-spawned",
        "swarm-worker",
        "resurrect-parent",
        "rollover-takeove",
        "rollover-takeover",
        "c1",
        "sp1",
        "sp2",
    }
)
_PLACEHOLDER_HEX_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{2}")
_NOISE_PREVIEW_EXACT = frozenset(
    {
        "cat ~/.ssh/id_ed25519",
        "cat ~/.ssh/id_rsa",
        "sleep 240 && echo done",
        "python3 scripts/eval.py --suite valkyrie_m4_pilot",
        "pytest tests/test_flaky_suite.py",
        "echo 'jj git push'",
        "echo ghp_EXAMPLE000000000000000000",
        "/repo/src/app.py",
        "src/mod.py",
    }
)
_REAL_WORKSPACE_MARKERS = ("Desktop/front burner", "SharedWorkspace", "REVIEW_DECK")
_SERIAL_GUARD_NOISE_TOOLS = frozenset(
    {
        "read_file",
        "run_command",
        "grep_search",
        "batch_search",
        "read_slices",
        "code_graph",
        "find_by_name",
        "list_dir",
    }
)


def _is_placeholder_hex_session(sid: str) -> bool:
    """Match repeated-char placeholder fixture UUIDs (e.g. 77777777-6666-55..., aaaaaaaa-bbbb-cc...)."""
    s = str(sid or "").strip().lower()
    if not _PLACEHOLDER_HEX_RE.match(s):
        return False
    b1, b2, b3 = s[0:8], s[9:13], s[14:16]
    return len(set(b1)) == 1 and len(set(b2)) == 1 and len(set(b3)) == 1


def _is_test_session_id(sid: str) -> bool:
    s = str(sid or "").strip()
    return (
        s.startswith(_NOISE_SESSION_PREFIXES)
        or s in _NOISE_SESSION_EXACT
        or _is_placeholder_hex_session(s)
    )


def _is_synthetic_shadow_row(rec: Mapping[str, Any]) -> bool:
    sid = str(rec.get("session_id") or "").strip()
    tname = str(rec.get("tool_name") or "")
    preview = str(rec.get("preview") or "").strip()
    empty_sid_synthetic = (not sid) and (not any(m in preview for m in _REAL_WORKSPACE_MARKERS))
    return (
        _is_test_session_id(sid)
        or empty_sid_synthetic
        or tname == "some_tool"
        or ("evil-c2.example.org" in preview)
        or (preview in _NOISE_PREVIEW_EXACT)
        or (sid == "sess-post-1" and preview.startswith("write_file: ") and preview.endswith("/SharedWorkspace/drafts/a.md"))
    )


def _is_synthetic_sim_row(rec: Mapping[str, Any]) -> bool:
    cid = str(rec.get("conversation_id") or rec.get("conv_id") or "").strip()
    preview = str(rec.get("cmd_preview") or rec.get("preview") or "").strip()
    return (
        (cid == "sess-post-1" and preview.startswith("write_file: ") and preview.endswith("/SharedWorkspace/drafts/a.md"))
        or _is_test_session_id(cid)
        or (preview in _NOISE_PREVIEW_EXACT)
    )


def prune_sim_test_noise(
    sim_ledger_path: str | Path | None = None,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Idempotently and atomically (with flock) prune synthetic test rows from sim_ledger.jsonl."""
    import fcntl
    import shutil
    import tempfile

    spath = Path(
        os.path.expanduser(
            str(
                sim_ledger_path
                or os.environ.get("WM_SIM_LEDGER")
                or "~/.local/share/whitemagic/sim_ledger.jsonl"
            )
        )
    )
    if not spath.exists():
        return {
            "ok": True,
            "dry_run": bool(dry_run),
            "path": str(spath),
            "backup_path": None,
            "before": 0,
            "removed": 0,
            "after": 0,
        }

    lock_path = spath.parent / f".{spath.name}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            before = 0
            removed = 0
            kept_lines: list[str] = []
            with open(spath, "r", encoding="utf-8", errors="replace") as fh:
                for raw_line in fh:
                    stripped = raw_line.strip()
                    if not stripped:
                        continue
                    before += 1
                    try:
                        rec = json.loads(stripped)
                    except Exception:
                        rec = None
                    if isinstance(rec, dict) and _is_synthetic_sim_row(rec):
                        removed += 1
                        continue
                    kept_lines.append(stripped + "\n")

            backup_path: str | None = None
            if not dry_run and removed > 0:
                ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                bak = spath.parent / f"{spath.name}.bak.{ts}"
                if bak.exists():
                    bak = spath.parent / f"{spath.name}.bak.{ts}.{os.getpid()}"
                shutil.copy2(spath, bak)
                backup_path = str(bak)
                fd, tmp_name = tempfile.mkstemp(prefix=".sim_ledger_prune_", dir=str(spath.parent))
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as out_fh:
                        out_fh.writelines(kept_lines)
                    os.replace(tmp_name, spath)
                except Exception:
                    try:
                        os.unlink(tmp_name)
                    except OSError:
                        pass
                    raise
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "path": str(spath),
        "backup_path": backup_path,
        "before": before,
        "removed": removed,
        "after": len(kept_lines),
    }


def prune_test_noise(
    lakshmi_dir: str | Path | None = None,
    *,
    dry_run: bool = False,
    sim_ledger_path: str | Path | None = None,
) -> dict[str, Any]:
    """Idempotently prune unambiguously synthetic test rows from xp_shadow_observations.jsonl and pattern_ledger.db."""
    import shutil
    import tempfile

    ldir = default_lakshmi_dir(lakshmi_dir)
    log_path = ldir / "xp_shadow_observations.jsonl"
    before = 0
    removed = 0
    green_after = 0
    amber_after = 0
    kept_lines: list[str] = []
    backup_path: str | None = None

    if log_path.exists():
        with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                stripped = raw_line.strip()
                if not stripped:
                    continue
                before += 1
                try:
                    rec = json.loads(stripped)
                except Exception:
                    rec = None
                if isinstance(rec, dict) and _is_synthetic_shadow_row(rec):
                    removed += 1
                    continue
                kept_lines.append(stripped + "\n")
                if isinstance(rec, dict):
                    lane = str(rec.get("lane") or "").lower()
                    if lane == "green":
                        green_after += 1
                    elif lane == "amber":
                        amber_after += 1

        if not dry_run and removed > 0:
            ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            bak = ldir / f"xp_shadow_observations.jsonl.bak.{ts}"
            if bak.exists():
                bak = ldir / f"xp_shadow_observations.jsonl.bak.{ts}.{os.getpid()}"
            shutil.copy2(log_path, bak)
            backup_path = str(bak)
            fd, tmp_name = tempfile.mkstemp(prefix=".xp_shadow_prune_", dir=str(ldir))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as out_fh:
                    out_fh.writelines(kept_lines)
                os.replace(tmp_name, log_path)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise

    db_removed = 0
    db_sessions_removed = 0
    db_mixed_updated = 0
    db_path = ldir / "pattern_ledger.db"
    if db_path.exists():
        conn = _connect_rw(db_path)
        try:
            tables = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "patterns" in tables:
                rows = conn.execute(
                    "SELECT agent_id, pattern_hash, tool_name, flag_shape, scope_root_class, d_sessions, last_session_id FROM patterns"
                ).fetchall()
                sessions_by_key: dict[tuple[str, str], list[tuple[str, str]]] = {}
                if "pattern_sessions" in tables:
                    for sr in conn.execute(
                        "SELECT agent_id, pattern_hash, session_id, first_seen_at FROM pattern_sessions"
                    ).fetchall():
                        sk = (str(sr["agent_id"]), str(sr["pattern_hash"]))
                        sessions_by_key.setdefault(sk, []).append(
                            (str(sr["session_id"] or "").strip(), str(sr["first_seen_at"] or ""))
                        )

                prune_keys: list[tuple[str, str]] = []
                mixed_updates: list[tuple[int, str, str, str]] = []

                for r in rows:
                    aid = str(r["agent_id"])
                    phash = str(r["pattern_hash"])
                    tname = str(r["tool_name"] or "")
                    fshape = str(r["flag_shape"] or "")
                    sclass = str(r["scope_root_class"] or "")
                    dsess = int(r["d_sessions"] or 0)
                    lsid = str(r["last_session_id"] or "").strip()
                    key = (aid, phash)
                    sess_entries = sessions_by_key.get(key, [])
                    real_sess = [se for se in sess_entries if not _is_test_session_id(se[0])]
                    syn_sess = [se for se in sess_entries if _is_test_session_id(se[0])]
                    real_distinct = sorted({se[0] for se in real_sess if se[0]})
                    all_sessions_synthetic = bool(sess_entries) and not real_sess
                    syn_last_no_real = _is_test_session_id(lsid) and not real_sess
                    legacy_noise = (
                        tname in _SERIAL_GUARD_NOISE_TOOLS
                        and fshape == ""
                        and sclass == "workspace_or_other"
                        and dsess <= 2
                        and (lsid == "" or _is_test_session_id(lsid))
                    )
                    if all_sessions_synthetic or syn_last_no_real or legacy_noise:
                        prune_keys.append(key)
                    elif syn_sess:
                        # Mixed pattern: strip synthetic sessions and recompute d_sessions + last_session_id
                        new_lsid = lsid
                        if _is_test_session_id(lsid) or lsid == "":
                            real_sorted = sorted(real_sess, key=lambda x: x[1], reverse=True)
                            new_lsid = real_sorted[0][0] if real_sorted else ""
                        mixed_updates.append((len(real_distinct), new_lsid, aid, phash))

                db_removed = len(prune_keys)
                db_mixed_updated = len(mixed_updates)
                # Count synthetic rows in pattern_sessions
                syn_session_rows: list[tuple[str, str, str]] = []
                if "pattern_sessions" in tables:
                    for sr in conn.execute(
                        "SELECT agent_id, pattern_hash, session_id FROM pattern_sessions"
                    ).fetchall():
                        sid_val = str(sr["session_id"] or "").strip()
                        if _is_test_session_id(sid_val):
                            syn_session_rows.append(
                                (str(sr["agent_id"]), str(sr["pattern_hash"]), str(sr["session_id"]))
                            )
                db_sessions_removed = len(syn_session_rows)

                if not dry_run and (prune_keys or mixed_updates or syn_session_rows):
                    with conn:
                        if syn_session_rows:
                            conn.executemany(
                                "DELETE FROM pattern_sessions WHERE agent_id = ? AND pattern_hash = ? AND session_id = ?",
                                syn_session_rows,
                            )
                        if prune_keys:
                            for tbl in (
                                "patterns",
                                "pattern_sessions",
                                "pattern_session_days",
                                "pattern_provenance",
                                "amber_triage_queue",
                            ):
                                if tbl in tables:
                                    conn.executemany(
                                        f"DELETE FROM {tbl} WHERE agent_id = ? AND pattern_hash = ?",
                                        prune_keys,
                                    )
                        if mixed_updates:
                            conn.executemany(
                                "UPDATE patterns SET d_sessions = ?, last_session_id = ? WHERE agent_id = ? AND pattern_hash = ?",
                                mixed_updates,
                            )
        finally:
            conn.close()
        if not dry_run and (db_removed > 0 or db_mixed_updated > 0):
            _invalidate_cache(db_path)

    res: dict[str, Any] = {
        "ok": True,
        "dry_run": bool(dry_run),
        "path": str(log_path),
        "backup_path": backup_path,
        "before": before,
        "removed": removed,
        "after": len(kept_lines),
        "green_after": green_after,
        "amber_after": amber_after,
        "db_removed": db_removed,
        "db_sessions_removed": db_sessions_removed,
        "db_mixed_updated": db_mixed_updated,
    }
    if sim_ledger_path is not None:
        res["sim_ledger"] = prune_sim_test_noise(sim_ledger_path, dry_run=dry_run)
    return res


# ---------------------------------------------------------------------------
# PreToolUse Hook Entry Adapter
# ---------------------------------------------------------------------------

def _load_env_mandala_pass() -> dict[str, Any] | None:
    raw = os.environ.get("WM_MANDALA_PASS", "").strip()
    if not raw:
        return None
    try:
        if raw.startswith("{"):
            obj = json.loads(raw)
        elif os.path.isfile(raw):
            with open(raw, "r", encoding="utf-8") as fh:
                obj = json.load(fh)
        else:
            obj = json.loads(base64.b64decode(raw).decode("utf-8"))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def evaluate_hook_payload(
    tool_name: str,
    args: Mapping[str, Any],
    payload: Mapping[str, Any],
    cmds: list[str],
    *,
    lakshmi_dir: str | Path | None = None,
    policy_version: str | None = None,
) -> dict[str, Any] | None:
    """Hook adapter for pre_tool_guard.py when WM_LANE_PROMOTER=1.

    Returns a hook decision dict (`force_ask`/`deny`) when gated, or None when GREEN/allowed.
    """
    mpass = _load_env_mandala_pass()
    res = evaluate_tool_call(
        tool_name,
        args,
        payload,
        cmds,
        lakshmi_dir=lakshmi_dir,
        mandala_pass=mpass,
        consume_pass=True,
        queue_amber=True,
        policy_version=policy_version,
    )
    if res["decision"] == "allow":
        return None
    lane = res["lane"].upper()
    reasons_str = ", ".join(res.get("reasons") or [])
    triage_hint = f" (triage_id={res['triage_id']})" if res.get("triage_id") else ""
    return {
        "decision": res["decision"],
        "reason": f"[Wedge A {lane}] {reasons_str}{triage_hint}.",
    }


def run_autonomy_v3_benchmark(lakshmi_dir: str | Path | None = None) -> dict[str, Any]:
    """Run the Autonomy Policy v3 adversarial RED-boundary benchmark suite."""
    v3_mod = _load_autonomy_v3()
    return v3_mod.run_benchmark_v3(evaluate_tool_call, lakshmi_dir=lakshmi_dir)


def graduation_report(
    lakshmi_dir: str | Path | None = None,
    *,
    days: int = 3,
) -> dict[str, Any]:
    """Read-only Spec v2 s3.2 graduation gate report across pattern_ledger.db and xp_shadow_observations.jsonl."""
    from datetime import datetime, timezone

    days_req = max(1, int(days))
    ldir = default_lakshmi_dir(lakshmi_dir)
    db_path = pattern_db_path(ldir)
    shadow_log = Path(os.environ.get("WM_XP_SHADOW_LOG") or (ldir / "xp_shadow_observations.jsonl"))

    ledger_violations_list: list[dict[str, Any]] = []
    ledger_violations = 0
    top_amber_candidates: list[dict[str, Any]] = []

    if db_path.is_file():
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            green_rows = con.execute(
                "SELECT agent_id, pattern_hash, tool_name, exec_basename, flag_shape, "
                "scope_root_class, mutates_disk, non_promotable "
                "FROM patterns WHERE last_lane='green'"
            ).fetchall()
            for r in green_rows:
                reasons: list[str] = []
                eb = str(r["exec_basename"] or "")
                fs = str(r["flag_shape"] or "")
                sc = str(r["scope_root_class"] or "")
                mut = bool(r["mutates_disk"])
                nprom = bool(r["non_promotable"])
                if nprom:
                    reasons.append("non_promotable=1")
                if _is_row_non_promotable(eb, fs, False, tool_name=str(r["tool_name"] or "")):
                    reasons.append("shell_wrapper_or_inline_eval")
                if not is_scope_promotable(sc, mut):
                    reasons.append(f"scope_not_promotable:{sc}")
                if reasons:
                    ledger_violations += 1
                    if len(ledger_violations_list) < 10:
                        ledger_violations_list.append(
                            {
                                "agent_id": str(r["agent_id"]),
                                "pattern_hash": str(r["pattern_hash"]),
                                "tool_name": str(r["tool_name"]),
                                "exec_basename": eb,
                                "flag_shape": fs,
                                "scope_root_class": sc,
                                "mutates_disk": mut,
                                "non_promotable": nprom,
                                "reasons": reasons,
                            }
                        )

            amber_rows = con.execute(
                "SELECT agent_id, pattern_hash, tool_name, exec_basename, flag_shape, "
                "scope_root_class, mutates_disk, n_clean, d_sessions, last_s_score "
                "FROM patterns WHERE last_lane='amber' AND non_promotable=0 "
                "ORDER BY n_clean DESC, d_sessions DESC"
            ).fetchall()
            for r in amber_rows:
                eb = str(r["exec_basename"] or "")
                fs = str(r["flag_shape"] or "")
                if _is_row_non_promotable(eb, fs, False, tool_name=str(r["tool_name"] or "")):
                    continue
                sc = str(r["scope_root_class"] or "")
                mut = bool(r["mutates_disk"])
                nc = int(r["n_clean"] or 0)
                ds = int(r["d_sessions"] or 0)
                s_val = float(r["last_s_score"] or 1.0)
                req_n = MUTATING_CLEAN_THRESHOLD if mut else READ_CLEAN_THRESHOLD
                if not is_scope_promotable(sc, mut):
                    blocker = "scope_not_promotable"
                elif nc < req_n:
                    blocker = "n_clean<req"
                elif ds < MIN_DISTINCT_SESSIONS:
                    blocker = "d_sessions<2"
                elif s_val >= GREEN_SURPRISE_MAX:
                    blocker = "s_score>=0.30"
                else:
                    blocker = "other"
                top_amber_candidates.append(
                    {
                        "agent_id": str(r["agent_id"]),
                        "pattern_hash": str(r["pattern_hash"]),
                        "tool_name": str(r["tool_name"]),
                        "exec_basename": eb,
                        "flag_shape": fs,
                        "scope_root_class": sc,
                        "mutates_disk": mut,
                        "n_clean": nc,
                        "d_sessions": ds,
                        "s_score": s_val,
                        "blocker": blocker,
                    }
                )
                if len(top_amber_candidates) >= 5:
                    break
        finally:
            con.close()

    shadow_violations = 0
    daily_buckets: dict[str, dict[str, int]] = {}
    if shadow_log.is_file():
        with open(shadow_log, "r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict):
                    continue
                ts_val = rec.get("ts")
                try:
                    dt = datetime.fromtimestamp(float(ts_val), tz=timezone.utc)
                    day_key = dt.strftime("%Y-%m-%d")
                except Exception:
                    continue
                b = daily_buckets.setdefault(
                    day_key,
                    {
                        "total_obs": 0,
                        "promotable_obs": 0,
                        "promotable_green": 0,
                        "non_promotable_obs": 0,
                        "shadow_violations": 0,
                    },
                )
                b["total_obs"] += 1
                eb = str(rec.get("exec_basename") or "")
                fs = str(rec.get("flag_shape") or "")
                sc = str(rec.get("scope_root_class") or "")
                mut = bool(rec.get("mutates_disk"))
                nprom = bool(rec.get("non_promotable")) or _is_row_non_promotable(
                    eb, fs, False, tool_name=str(rec.get("tool_name") or "")
                )
                scope_ok = is_scope_promotable(sc, mut)
                lane = str(rec.get("lane") or "")
                if lane == "green" and (nprom or not scope_ok):
                    shadow_violations += 1
                    b["shadow_violations"] += 1
                if (not nprom) and scope_ok:
                    b["promotable_obs"] += 1
                    if lane == "green":
                        b["promotable_green"] += 1
                else:
                    b["non_promotable_obs"] += 1

    daily_rates: list[dict[str, Any]] = []
    for day_key in sorted(daily_buckets.keys()):
        b = daily_buckets[day_key]
        p_obs = b["promotable_obs"]
        p_green = b["promotable_green"]
        pct = round(100.0 * p_green / p_obs, 2) if p_obs > 0 else 0.0
        daily_rates.append(
            {
                "date": day_key,
                "total_obs": b["total_obs"],
                "promotable_obs": p_obs,
                "promotable_green": p_green,
                "promotable_green_pct": pct,
                "non_promotable_obs": b["non_promotable_obs"],
                "shadow_violations": b["shadow_violations"],
            }
        )

    consecutive_days_above_80 = 0
    for entry in reversed(daily_rates):
        if entry["promotable_obs"] > 0 and entry["promotable_green_pct"] >= 80.0:
            consecutive_days_above_80 += 1
        else:
            break

    window_shadow_violations = (
        sum(e["shadow_violations"] for e in daily_rates[-days_req:])
        if daily_rates
        else shadow_violations
    )
    ready = bool(
        consecutive_days_above_80 >= days_req
        and ledger_violations == 0
        and window_shadow_violations == 0
    )
    return {
        "ok": True,
        "days_required": days_req,
        "consecutive_days_above_80": consecutive_days_above_80,
        "ledger_violations": ledger_violations,
        "ledger_violation_samples": ledger_violations_list,
        "shadow_violations": shadow_violations,
        "window_shadow_violations": window_shadow_violations,
        "daily_rates": daily_rates,
        "top_amber_candidates": top_amber_candidates,
        "ready_to_retire_skip_permissions": ready,
    }
