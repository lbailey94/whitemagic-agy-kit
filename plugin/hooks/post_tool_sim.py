#!/usr/bin/env python3
"""
Portable (macOS + Linux) AGY PostToolUse SIM negative-knowledge capture & serial-call detector hook.
Lazy-imports on error/spill only for fast-path on successful commands.
"""

import json
import os
import sys
import time

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]


def _locked_jsonl_append(path, entry: dict) -> None:
    """Append one JSONL line under an exclusive flock (if available) and flush before unlock."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    with open(path, "a", encoding="utf-8") as f:
        if fcntl is not None:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            f.write(line)
            f.flush()
        finally:
            if fcntl is not None:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

SERIAL_TOOLS = frozenset({"read_file", "run_command", "find_by_name", "grep_search", "list_dir"})
BATCH_TOOLS = frozenset({"batch_search", "read_slices", "apply_edits", "run_checks", "code_graph"})
SERIAL_NUDGE_MSG = (
    "[Work Efficiently] 3+ serial calls detected: batch independent reads/searches/edits in parallel "
    "(or batch_search/read_slices/apply_edits), chain shell cmds with &&, avoid unchanged re-reads."
)


def _san_conv(conv_id: str) -> str:
    return "".join(c for c in conv_id if c.isascii() and (c.isalnum() or c in "_-"))[:20]


def _serial_state_dir() -> str:
    override = os.environ.get("WM_SERIAL_STATE_DIR", "").strip()
    if override:
        return override
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    base = xdg if xdg else os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base, "whitemagic")


def _serial_now_ts() -> float:
    raw = os.environ.get("WM_SERIAL_NOW_TS", "").strip()
    if raw:
        try:
            v = float(raw)
            if v > 0.0:
                return v
        except Exception:
            pass
    return time.time()


def _serial_cooldown_sec() -> float:
    raw = os.environ.get("WM_SERIAL_COOLDOWN_SEC", "").strip()
    if raw:
        try:
            v = float(raw)
            if v >= 0.0:
                return v
        except Exception:
            pass
    return 120.0


def _is_batch_tool(tool_name: str, mcp_tool_name: str) -> bool:
    if tool_name in BATCH_TOOLS or any(tool_name.endswith("_" + b) for b in BATCH_TOOLS):
        return True
    if tool_name == "call_mcp_tool" and (
        mcp_tool_name in BATCH_TOOLS or any(mcp_tool_name.endswith("_" + b) for b in BATCH_TOOLS)
    ):
        return True
    return False


def _update_serial_streak(conv_id: str, tool_name: str, mcp_tool_name: str) -> None:
    if not conv_id:
        return
    if os.environ.get("WM_SERIAL_GUARD_OFF") == "1" or os.environ.get("WM_AGY_BENCH_VANILLA") == "1":
        return
    is_batch = _is_batch_tool(tool_name, mcp_tool_name)
    is_serial = (not is_batch) and (tool_name in SERIAL_TOOLS)
    if not is_batch and not is_serial:
        return
    san = _san_conv(conv_id)
    if not san:
        return

    state_dir = _serial_state_dir()
    state_path = os.path.join(state_dir, f"serial_streak_{san}.json")
    st = {
        "streak": 0,
        "last_ts": 0.0,
        "last_tool": "",
        "last_nudge_ts": 0.0,
        "calls_since_nudge": 0,
        "pending_nudge": "",
    }
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            st["streak"] = int(loaded.get("streak") or 0)
            st["last_ts"] = float(loaded.get("last_ts") or 0.0)
            st["last_tool"] = str(loaded.get("last_tool") or "")
            st["last_nudge_ts"] = float(loaded.get("last_nudge_ts") or 0.0)
            st["calls_since_nudge"] = int(loaded.get("calls_since_nudge") or 0)
            st["pending_nudge"] = str(loaded.get("pending_nudge") or "")
    except Exception:
        pass

    now_ts = _serial_now_ts()
    if st["last_nudge_ts"] > 0.0:
        st["calls_since_nudge"] += 1

    if is_batch:
        st["streak"] = 0
        st["pending_nudge"] = ""
        st["last_ts"] = now_ts
        st["last_tool"] = mcp_tool_name if (tool_name == "call_mcp_tool" and mcp_tool_name) else tool_name
    else:
        last_ts = st["last_ts"]
        if last_ts <= 0.0:
            st["streak"] = 1
        else:
            delta = now_ts - last_ts
            if delta <= 0.5:
                st["streak"] = 0
                st["pending_nudge"] = ""
            elif delta >= 0.8:
                st["streak"] += 1
        st["last_ts"] = now_ts
        st["last_tool"] = tool_name
        if st["streak"] >= 3:
            cooldown_sec = _serial_cooldown_sec()
            in_cooldown = (
                st["last_nudge_ts"] > 0.0
                and st["calls_since_nudge"] < 5
                and (now_ts - st["last_nudge_ts"]) < cooldown_sec
            )
            if not in_cooldown:
                st["pending_nudge"] = SERIAL_NUDGE_MSG
                st["last_nudge_ts"] = now_ts
                st["calls_since_nudge"] = 0

    try:
        os.makedirs(state_dir, exist_ok=True)
        tmp_path = os.path.join(state_dir, f".serial_streak_{san}.tmp.{os.getpid()}")
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False)
        os.replace(tmp_path, state_path)
    except Exception:
        pass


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


def main():
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except Exception:
        sys.stdout.write("{}")
        return

    if payload.get("is_interrupt") is True:
        sys.stdout.write("{}")
        sys.stdout.flush()
        return

    err = payload.get("error") or payload.get("error_message")
    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name") or payload.get("tool_name") or "unknown")
    args = tool_call.get("args") or tool_call.get("arguments") or payload.get("tool_input") or {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            args = {}
    if not isinstance(args, dict):
        args = {}
    conv_id = str(
        payload.get("conversationId") or payload.get("conversation_id") or payload.get("session_id") or ""
    )
    xp_only = "--xp-only" in sys.argv[1:]
    if xp_only:
        _update_xp_pattern_ledger(payload, tool_name, args, err)
        sys.stdout.write("{}")
        sys.stdout.flush()
        return

    mcp_tool_name = str(args.get("ToolName") or "")
    _update_serial_streak(conv_id, tool_name, mcp_tool_name)
    raw_out = (
        payload.get("result")
        or payload.get("output")
        or payload.get("toolOutput")
        or payload.get("tool_output")
    )
    out_str = raw_out if isinstance(raw_out, str) else (json.dumps(raw_out) if raw_out else "")
    write_content = (
        str(args.get("Content") or args.get("content") or args.get("contents") or "")
        if tool_name in ("write_file", "Write")
        else ""
    )
    edit_content = (
        str(args.get("Replacement") or args.get("replacement") or args.get("new_string") or "")
        if tool_name in ("edit_file", "StrReplace")
        else ""
    )

    target_path = str(
        args.get("Path")
        or args.get("path")
        or args.get("TargetFile")
        or args.get("file_path")
        or args.get("target_file")
        or ""
    )
    write_cap = 65536 if _is_reversible_draft_path(target_path) else 25000
    write_bytes = len(write_content.encode("utf-8")) if write_content else 0
    edit_bytes = len(edit_content.encode("utf-8")) if edit_content else 0

    spill_bytes = 0
    spill_kind = ""
    if not err:
        if len(out_str) > 16000:
            spill_bytes = len(out_str)
            spill_kind = "output_spill"
        elif write_bytes > write_cap:
            spill_bytes = write_bytes
            spill_kind = "large_write_file"
        elif edit_bytes > write_cap:
            spill_bytes = edit_bytes
            spill_kind = "large_edit_file"

    if err or spill_bytes > 0:
        import re
        from datetime import datetime, timezone
        from pathlib import Path

        secret_re = re.compile(
            r"(?i)(bearer\s+[a-z0-9._\-]+|(?:api[_-]?key|token|secret|password|authorization)\s*[=:]\s*['\"]?[a-z0-9._\-/+]{8,}['\"]?)"
        )
        redact = lambda text: secret_re.sub("[REDACTED]", text or "")

        is_test_run = os.environ.get("WM_TEST_MODE") == "1" or bool(os.environ.get("PYTEST_CURRENT_TEST", "").strip())
        if err:
            env_sim_ledger = os.environ.get("WM_SIM_LEDGER", "").strip()
            ledger_path = Path(
                env_sim_ledger or str(Path.home() / ".local" / "share" / "whitemagic" / "sim_ledger.jsonl")
            )
            if tool_name in ("run_command", "Shell"):
                preview = redact(str(args.get("CommandLine") or args.get("command") or ""))[:180]
            elif tool_name in ("read_file", "Read"):
                p = str(args.get("Path") or args.get("path") or args.get("file_path") or "")
                s_l = args.get("StartLine") if args.get("StartLine") is not None else args.get("offset")
                e_l = args.get("EndLine") if args.get("EndLine") is not None else args.get("limit")
                rng = (
                    f" [L{s_l if s_l is not None else 1}-{e_l if e_l is not None else 'EOF'}]"
                    if (s_l is not None or e_l is not None)
                    else ""
                )
                preview = redact(f"{tool_name}: {p}{rng}" if p else tool_name)[:180]
            elif tool_name in ("write_file", "edit_file", "Write", "StrReplace"):
                p = str(args.get("Path") or args.get("path") or args.get("file_path") or "")
                preview = redact(f"{tool_name}: {p}" if p else tool_name)[:180]
            elif tool_name.endswith("_apply_edits") or tool_name == "MCP:apply_edits":
                edits = args.get("edits")
                if isinstance(edits, str):
                    try:
                        edits = json.loads(edits)
                    except Exception:
                        edits = []
                if isinstance(edits, list) and edits:
                    paths = [str(e.get("path", "?")) for e in edits[:4] if isinstance(e, dict)]
                    preview = redact(f"apply_edits: {', '.join(paths)}")[:180]
                else:
                    preview = "apply_edits"
            elif tool_name.endswith("_run_checks") or tool_name == "MCP:run_checks":
                cmds = args.get("commands")
                first = cmds[0] if isinstance(cmds, list) and cmds else ""
                if isinstance(first, dict):
                    first = first.get("command", "")
                preview = redact(f"run_checks: {first}")[:180]
            elif tool_name.endswith("_batch_search") or tool_name == "MCP:batch_search":
                qs = args.get("queries")
                qtypes = [str(q.get("type", "?")) for q in qs[:4] if isinstance(q, dict)] if isinstance(qs, list) else []
                preview = redact(f"batch_search: {','.join(qtypes)}")[:180]
            elif tool_name.endswith("_code_graph") or tool_name == "MCP:code_graph":
                preview = redact(f"code_graph: {args.get('mode', '')}:{args.get('target', '')}")[:180]
            else:
                srv = str(args.get("ServerName") or "")
                t_sub = str(args.get("ToolName") or "")
                if srv or t_sub:
                    preview = redact(f"{srv}/{t_sub}")[:180]
                else:
                    preview = redact(tool_name)[:180]

            entry = {
                "event": "tool_failure",
                "ts": datetime.now(timezone.utc).isoformat(),
                "conversation_id": str(payload.get("conversationId") or payload.get("conversation_id") or "")[:16],
                "cwd": str(payload.get("cwd", "")),
                "model": str(payload.get("modelName") or payload.get("model") or ""),
                "tool": tool_name,
                "cmd_preview": preview,
                "error": redact(str(err))[:240],
            }
            if not (is_test_run and not env_sim_ledger):
                try:
                    _locked_jsonl_append(ledger_path, entry)
                except Exception:
                    pass
        else:
            env_telem = os.environ.get("WM_AGY_TELEMETRY", "").strip()
            telem_path = Path(
                env_telem or str(Path.home() / ".local" / "share" / "whitemagic" / "agy_telemetry.jsonl")
            )
            src_txt = str(
                args.get("Path")
                or args.get("path")
                or args.get("file_path")
                or args.get("CommandLine")
                or args.get("command")
                or out_str[:120]
            )
            entry = {
                "event": "tool_spill",
                "kind": spill_kind,
                "ts": datetime.now(timezone.utc).isoformat(),
                "conv_id": str(payload.get("conversationId") or payload.get("conversation_id") or "")[:16],
                "tool": tool_name,
                "bytes": spill_bytes,
                "preview": redact(src_txt)[:180],
            }
            if not (is_test_run and not env_telem):
                try:
                    _locked_jsonl_append(telem_path, entry)
                except Exception:
                    pass

    _update_xp_pattern_ledger(payload, tool_name, args, err)
    sys.stdout.write("{}")
    sys.stdout.flush()


def _update_xp_pattern_ledger(payload: dict, tool_name: str, args: dict, err) -> None:
    """Close PostToolUse feedback loop into pattern_ledger.db (alpha/n_clean/d_sessions on exit-0, beta+=5 on failure)."""
    if os.environ.get("WM_XP_SHADOW_OFF") == "1":
        return
    is_test_run = os.environ.get("WM_TEST_MODE") == "1" or bool(os.environ.get("PYTEST_CURRENT_TEST", "").strip())
    if is_test_run and not (
        os.environ.get("WM_XP_SHADOW_LOG", "").strip()
        or os.environ.get("WM_LAKSHMI_DIR", "").strip()
        or os.environ.get("WM_XP_PATTERN_DB", "").strip()
    ):
        return
    try:
        from datetime import datetime, timezone
        hook_dir = os.path.dirname(os.path.abspath(__file__))
        if hook_dir not in sys.path:
            sys.path.insert(0, hook_dir)
        from lane_promoter import (
            GREEN_SURPRISE_MAX,
            MIN_DISTINCT_SESSIONS,
            MUTATING_CLEAN_THRESHOLD,
            READ_CLEAN_THRESHOLD,
            SAFE_WRITABLE_SCOPE_CLASSES,
            _connect_rw,
            _invalidate_cache,
            _is_row_non_promotable,
            _now_iso,
            canonical_skeleton,
            classify_non_promotable_amber_reason,
            classify_red_boundary,
            compute_surprise_score,
            default_lakshmi_dir,
            ensure_ledger_schema,
            extract_commands,
            is_scope_promotable,
        )

        lak_dir = default_lakshmi_dir()
        if not os.environ.get("WM_LAKSHMI_DIR") and not os.environ.get("WM_XP_PATTERN_DB") and not lak_dir.is_dir():
            return

        cmds = extract_commands(args)
        skel = canonical_skeleton(tool_name, args, payload, cmds)
        is_red, _red_reasons, _red_op = classify_red_boundary(tool_name, args, payload, cmds, skel)
        if is_red:
            return
        np_amber_reason = classify_non_promotable_amber_reason(tool_name, args, payload, cmds)
        if np_amber_reason:
            return
        if skel["non_promotable"] and not _is_row_non_promotable(
            skel["exec_basename"], skel["flag_shape"], False, tool_name=skel["tool_name"]
        ):
            return
        agent_id = str(payload.get("agentId") or os.environ.get("WM_AGENT_ID") or "hydrogen-builder")
        session_id = str(
            payload.get("conversationId")
            or payload.get("conversation_id")
            or payload.get("session_id")
            or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
            or os.environ.get("WM_SESSION_ID")
            or ""
        ).strip()[:32]
        posture = str(
            payload.get("posture")
            or os.environ.get("WM_POSTURE")
            or os.environ.get("WM_LAKSHMI_POSTURE")
            or "off_clock"
        )
        if posture not in ("on_clock", "off_clock"):
            posture = "off_clock"
        db_path = ensure_ledger_schema()
        now_iso = _now_iso()
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        con = _connect_rw(db_path)
        try:
            prow = con.execute(
                "SELECT alpha, beta, n_clean, d_sessions, non_promotable, promoted_at FROM patterns WHERE agent_id=? AND pattern_hash=?",
                (agent_id, skel["pattern_hash"]),
            ).fetchone()
            alpha = float(prow["alpha"]) if prow else 1.0
            beta = float(prow["beta"]) if prow else 2.0
            prev_n_clean = int(prow["n_clean"]) if prow else 0
            n_clean = prev_n_clean
            d_sessions = int(prow["d_sessions"]) if prow else 0
            non_prom = (
                bool(skel["non_promotable"])
                or bool(np_amber_reason)
                or (bool(prow["non_promotable"]) if prow else False)
            )
            prev_promoted_at = prow["promoted_at"] if prow else None

            prov_row = con.execute(
                "SELECT on_clock_n_clean, on_clock_d_sessions, off_clock_n_clean, tainted, quarantined_epoch, recent_faults, last_catuskoti "
                "FROM pattern_provenance WHERE agent_id=? AND pattern_hash=?",
                (agent_id, skel["pattern_hash"]),
            ).fetchone()
            on_clean = int(prov_row["on_clock_n_clean"]) if prov_row else 0
            on_sessions = int(prov_row["on_clock_d_sessions"]) if prov_row else 0
            off_clean = int(prov_row["off_clock_n_clean"]) if prov_row else 0
            tainted = bool(prov_row["tainted"]) if prov_row else False
            quarantined_epoch = int(prov_row["quarantined_epoch"]) if prov_row else 0
            recent_faults = int(prov_row["recent_faults"]) if prov_row else 0

            req_n = MUTATING_CLEAN_THRESHOLD if skel["mutates_disk"] else READ_CLEAN_THRESHOLD

            if not err:
                alpha += 1.0
                n_clean += 1
                if session_id:
                    con.execute(
                        """
                        INSERT INTO pattern_sessions (agent_id, pattern_hash, session_id, posture, clean_runs, first_seen_at)
                        VALUES (?,?,?,?,1,?)
                        ON CONFLICT(agent_id, pattern_hash, session_id, posture) DO UPDATE SET
                            clean_runs = pattern_sessions.clean_runs + 1
                        """,
                        (agent_id, skel["pattern_hash"], session_id, posture, now_iso),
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
                else:
                    con.execute(
                        "INSERT OR IGNORE INTO pattern_session_days (agent_id, pattern_hash, session_date) VALUES (?,?,?)",
                        (agent_id, skel["pattern_hash"], today),
                    )
                    d_sessions = max(
                        d_sessions,
                        int(
                            con.execute(
                                "SELECT COUNT(DISTINCT session_date) FROM pattern_session_days WHERE agent_id=? AND pattern_hash=?",
                                (agent_id, skel["pattern_hash"]),
                            ).fetchone()[0]
                        ),
                    )
                    if posture == "on_clock":
                        on_sessions = max(on_sessions, 1)
                if posture == "on_clock":
                    on_clean += 1
                    recent_faults = 0
                    if on_clean >= req_n and on_sessions >= MIN_DISTINCT_SESSIONS:
                        tainted = False
                else:
                    off_clean += 1
                    tainted = True
                last_cat = "K1" if (posture == "on_clock" and not tainted and recent_faults == 0) else "K4"
            else:
                beta += 5.0
                n_clean = 0
                recent_faults += 1
                if session_id:
                    on_sessions = int(
                        con.execute(
                            "SELECT COUNT(DISTINCT session_id) FROM pattern_sessions WHERE agent_id=? AND pattern_hash=? AND posture='on_clock'",
                            (agent_id, skel["pattern_hash"]),
                        ).fetchone()[0]
                    )
                last_cat = "K3" if prev_n_clean > 0 else "K2"
                err_up = str(err).upper()
                if any(tok in err_up for tok in ("KEKKAI", "SECRET", "DATA-LOSS", "DATA_LOSS", "VETO")):
                    non_prom = True

            s_score = round(
                float(
                    compute_surprise_score(
                        alpha=alpha,
                        beta=beta,
                        n_clean=n_clean,
                        touches_network=bool(skel["touches_network"]),
                        payload_bucket=str(skel["payload_bucket"]),
                    )
                ),
                4,
            )
            promoted = (
                (not non_prom)
                and is_scope_promotable(str(skel["scope_root_class"]), bool(skel["mutates_disk"]))
                and (not err)
                and s_score < GREEN_SURPRISE_MAX
                and n_clean >= req_n
                and d_sessions >= MIN_DISTINCT_SESSIONS
            )
            last_lane = "green" if promoted else "amber"
            promoted_at = (prev_promoted_at or now_iso) if promoted else prev_promoted_at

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
                    promoted_at,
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
                    quarantined_epoch=excluded.quarantined_epoch,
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
                    quarantined_epoch,
                    recent_faults,
                    last_cat,
                    now_iso,
                ),
            )
            con.commit()
        finally:
            con.close()
        _invalidate_cache(db_path)
    except Exception as exc:
        _emit_xp_error(exc, tool_name, payload)


def _emit_xp_error(exc: Exception, tool_name: str, payload: dict) -> None:
    """Emit non-silent error telemetry when pattern_ledger.db update fails."""
    from datetime import datetime, timezone
    from pathlib import Path

    conv_id = str(
        payload.get("conversationId") or payload.get("conversation_id") or payload.get("session_id") or ""
    )[:16]
    err_txt = f"{type(exc).__name__}: {exc}"[:240]
    try:
        sys.stderr.write(f"[post_tool_sim] xp_ledger_error ({tool_name}): {err_txt}\n")
        sys.stderr.flush()
    except Exception:
        pass
    env_sim_ledger = os.environ.get("WM_SIM_LEDGER", "").strip()
    is_test_run = os.environ.get("WM_TEST_MODE") == "1" or bool(os.environ.get("PYTEST_CURRENT_TEST", "").strip())
    if is_test_run and not env_sim_ledger:
        return
    try:
        ledger_path = Path(
            env_sim_ledger or str(Path.home() / ".local" / "share" / "whitemagic" / "sim_ledger.jsonl")
        )
        entry = {
            "event": "xp_ledger_error",
            "ts": datetime.now(timezone.utc).isoformat(),
            "conversation_id": conv_id,
            "tool": tool_name,
            "error": err_txt,
        }
        _locked_jsonl_append(ledger_path, entry)
    except Exception:
        pass


if __name__ == "__main__":
    main()
