#!/usr/bin/env python3
"""
Portable (macOS + Linux) fast (<20ms, stdlib-only) custom AGY CLI statusLine renderer (Wave 3).
Shows:
  Model/Effort | Mode | Context Gauge (120k/180k cliff) |
  Live Cache Hit % + Warmth Countdown (<25s warm / 25-55s COOL / >=55s COLD) |
  Session Uncached Burn | Active Subagents | Git branch | Root Disk Free.
"""
import json
import os
import re
import shutil
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

_CONV_SAN_RE = re.compile(r"[^a-zA-Z0-9_-]")

RST = "\033[0m"
DIM = "\033[2m"
BOLD = "\033[1m"
CYAN = "\033[36m"
BLUE = "\033[34m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
MAGENTA = "\033[35m"


def short_git_branch(cwd):
    if not cwd:
        return ""
    head = os.path.join(cwd, ".git", "HEAD")
    try:
        if os.path.isfile(head):
            raw = open(head, "r", encoding="utf-8", errors="replace").read().strip()
            if raw.startswith("ref: refs/heads/"):
                return raw[16:]
            return raw[:7]
    except Exception:
        pass
    return ""


def fmt_k(n):
    if not n:
        return "0"
    if n >= 1_000_000:
        return f"{n/1_000_000:.1f}M"
    if n >= 1000:
        return f"{n/1000:.0f}k"
    return str(n)


def fmt_age(sec):
    s = max(0, int(sec))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    return f"{s // 3600}h"


def resolve_transcript(data):
    tp = data.get("transcript_path") or data.get("transcriptPath")
    if tp and os.path.isfile(tp):
        return Path(tp)
    cid = data.get("conversation_id") or data.get("conversationId") or data.get("session_id")
    if cid:
        for surf in ("antigravity-cli", "antigravity", "antigravity-ide"):
            cand = Path.home() / ".gemini" / surf / "brain" / str(cid) / ".system_generated" / "logs" / "transcript.jsonl"
            if cand.is_file():
                return cand
    return None


def read_cache_telemetry(tp):
    """O(1) tail read (last 48 KB) of active transcript.jsonl (<3ms)."""
    try:
        sz = tp.stat().st_size
        with open(tp, "rb") as f:
            if sz > 49152:
                f.seek(sz - 49152)
            tail = f.read().decode("utf-8", errors="replace")
        last_hit = None
        last_ts = None
        recent_unc = 0
        for line in tail.splitlines():
            if '"PLANNER_RESPONSE"' not in line:
                continue
            try:
                o = json.loads(line)
            except Exception:
                continue
            if o.get("type") != "PLANNER_RESPONSE":
                continue
            unc = int(o.get("input_tokens") or 0)
            cac = int(o.get("cache_read_tokens") or 0)
            ctx = unc + cac
            if ctx > 0:
                recent_unc += unc
                last_hit = 100.0 * cac / ctx
            ts_raw = o.get("created_at")
            if ts_raw:
                try:
                    last_ts = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00")).timestamp()
                except Exception:
                    pass
        return last_hit, last_ts, recent_unc
    except Exception:
        return None, None, 0


def read_24h_neon_pct():
    """Fast O(1) tail read of rolling 24h agy_telemetry.jsonl for Neon usage %."""
    try:
        tp = Path(
            os.environ.get(
                "WM_AGY_TELEMETRY",
                str(Path.home() / ".local" / "share" / "whitemagic" / "agy_telemetry.jsonl"),
            )
        )
        if not tp.is_file():
            return None
        sz = tp.stat().st_size
        with open(tp, "rb") as f:
            if sz > 65536:
                f.seek(sz - 65536)
            tail = f.read().decode("utf-8", errors="replace")
        cutoff = time.time() - 86400.0
        tot = 0
        neon = 0
        for ln in tail.splitlines():
            if not ln.startswith("{"):
                continue
            try:
                r = json.loads(ln)
            except Exception:
                continue
            if r.get("event", "stop") == "tool_spill":
                continue
            ts = r.get("ts_epoch")
            if ts is None:
                continue
            if float(ts) < cutoff:
                continue
            m = str(r.get("model") or "")
            if not m:
                continue
            tot += 1
            if "neon" in m.lower():
                neon += 1
        if tot == 0:
            return None
        return 100.0 * neon / tot
    except Exception:
        return None


def read_vitals_flips_and_regime(conv_id):
    """Read fresh (<120s) lakshmi-vitals/1.0 snapshot if present."""
    try:
        hdir = Path(os.environ.get("WM_HANDOFF_CACHE_DIR") or str(Path.home() / ".cache" / "wm-handoff"))
        cands = []
        san = ""
        if conv_id:
            san = _CONV_SAN_RE.sub("", str(conv_id))[:20] or "default"
            cands.append((hdir / f"vitals_{san}.json", True))
        cands.append((hdir / "vitals.json", False))
        now = time.time()
        for cp, is_specific in cands:
            if not cp.is_file():
                continue
            v = json.loads(cp.read_text(encoding="utf-8"))
            ts = float(v.get("ts_epoch") or 0)
            if (now - ts) < 120.0:
                if not is_specific and san:
                    v_cid = str(v.get("conv_id") or v.get("conversation_id") or "").strip()
                    if v_cid:
                        v_san = _CONV_SAN_RE.sub("", v_cid)[:20] or "default"
                        if v_san != san:
                            continue
                return int(v.get("model_flips") or 0), str(v.get("regime") or "")
    except Exception:
        pass
    return 0, ""


def classify_regime(in_tok, over_200k, is_neon, flips, vitals_regime):
    if over_200k or in_tok >= 200_000 or vitals_regime == "critical":
        return "critical"
    if (is_neon and in_tok >= 120_000) or (not is_neon and in_tok >= 180_000) or flips >= 2:
        return "stressed"
    if (is_neon and in_tok >= 100_000) or (not is_neon and in_tok >= 120_000) or flips == 1:
        return "conserving"
    return "nominal"


def read_xp_hud_badge(agent_id=""):
    """Fast (<5ms), non-blocking, fail-silent read-only XP/AP badge from agent_sheets.db."""
    try:
        ldir = os.environ.get("WM_LAKSHMI_DIR") or os.environ.get("MANDALA_LAKSHMI_DIR")
        base = Path(ldir).expanduser() if ldir else (Path.home() / ".local" / "share" / "lakshmi")
        adb = base / "agent_sheets.db"
        if not adb.is_file():
            return None
        target_id = agent_id or os.environ.get("WM_AGENT_ID") or "hydrogen-builder"
        con = sqlite3.connect(f"file:{adb}?mode=ro", uri=True, timeout=0.05)
        try:
            row = con.execute(
                "SELECT level, ap_used_session, ap_effective_max, host_regime "
                "FROM agent_sheets WHERE agent_id = ? LIMIT 1",
                (target_id,),
            ).fetchone()
            if row is None:
                row = con.execute(
                    "SELECT level, ap_used_session, ap_effective_max, host_regime "
                    "FROM agent_sheets ORDER BY xp_total DESC LIMIT 1"
                ).fetchone()
        finally:
            con.close()
        if row is None:
            return None
        level, ap_used, ap_max, regime = int(row[0]), int(row[1]), int(row[2]), str(row[3] or "")
        return {"level": level, "ap_used": ap_used, "ap_max": ap_max, "regime": regime}
    except Exception:
        return None


def main():
    try:
        data = json.loads(sys.stdin.read() or "{}")
    except Exception:
        data = {}

    parts = []
    model = data.get("model") or {}
    m_name = model.get("display_name") or model.get("id") or "agy"
    effort = model.get("effort") or model.get("param_summary")
    m_str = f"{CYAN}{BOLD}{m_name}{RST}"
    if effort:
        eff_clean = str(effort).strip("() ")
        if eff_clean and eff_clean.lower() not in m_name.lower():
            m_str += f" {DIM}({eff_clean}){RST}"
    if model.get("max_mode"):
        m_str += f" {MAGENTA}[MAX]{RST}"
    parts.append(m_str)

    mode = data.get("cycle_mode")
    if mode:
        parts.append(f"{MAGENTA}[{mode}]{RST}")

    wt = data.get("worktree") or {}
    if isinstance(wt, dict) and wt.get("name"):
        parts.append(f"{BLUE}wt:{wt['name']}{RST}")

    cw = data.get("context_window") or {}
    used_pct = cw.get("used_percentage")
    in_tok = cw.get("total_input_tokens") or 0
    over_200k = bool(data.get("exceeds_200k_tokens")) or in_tok >= 200_000
    is_neon = "neon" in m_name.lower()
    cid = data.get("conversation_id") or data.get("conversationId") or data.get("session_id") or ""
    v_flips, v_regime = read_vitals_flips_and_regime(cid)
    regime = classify_regime(in_tok, over_200k, is_neon, v_flips, v_regime)
    r_col = (
        f"{RED}{BOLD}"
        if regime == "critical"
        else (RED if regime == "stressed" else (YELLOW if regime == "conserving" else GREEN))
    )
    parts.append(f"{r_col}●{regime}{RST}")

    if used_pct is not None or in_tok:
        if is_neon:
            if over_200k or in_tok >= 120000:
                c_col = RED
                tip = " >120k rollover!"
            elif in_tok >= 100000:
                c_col = YELLOW
                tip = " >100k"
            else:
                c_col = GREEN
                tip = ""
        elif over_200k or in_tok >= 180000:
            c_col = RED
            tip = " /compact!"
        elif in_tok >= 120000:
            c_col = YELLOW
            tip = " >120k"
        else:
            c_col = GREEN
            tip = ""
        pct_s = f" {used_pct:.0f}%" if isinstance(used_pct, (int, float)) else ""
        cliff_badge = f" {RED}{BOLD}[2x]{RST}" if over_200k else ""
        parts.append(f"{c_col}ctx:{fmt_k(in_tok)}{pct_s}{tip}{RST}{cliff_badge}")

    # Live cache hit % + warmth countdown + uncached burn
    tp = resolve_transcript(data)
    if tp:
        hit, last_ts, rec_unc = read_cache_telemetry(tp)
        if hit is not None:
            h_col = GREEN if hit >= 85.0 else (YELLOW if hit >= 65.0 else RED)
            cache_seg = f"{h_col}hit:{hit:.0f}%{RST}"
            if last_ts is not None:
                age = max(0.0, time.time() - last_ts)
                if age < 25:
                    cache_seg += f" {GREEN}warm:{fmt_age(age)}{RST}"
                elif age < 55:
                    cache_seg += f" {YELLOW}COOL:{fmt_age(age)}!{RST}"
                else:
                    cache_seg += f" {RED}COLD:{fmt_age(age)}{RST}"
            if rec_unc > 0:
                cache_seg += f" {DIM}unc:{fmt_k(rec_unc)}{RST}"
            parts.append(cache_seg)

    neon_24h = read_24h_neon_pct()
    if neon_24h is not None:
        n_col = GREEN if neon_24h <= 30.0 else (YELLOW if neon_24h <= 60.0 else RED)
        parts.append(f"{n_col}24hN:{neon_24h:.0f}%{RST}")

    xp_hud = read_xp_hud_badge(str(data.get("agent_id") or ""))
    if xp_hud is not None:
        x_reg = xp_hud["regime"]
        x_col = (
            RED if x_reg == "critical" else (YELLOW if x_reg == "conserve" else (GREEN if x_reg == "optimal" else CYAN))
        )
        parts.append(f"{x_col}L{xp_hud['level']} AP:{xp_hud['ap_used']}/{xp_hud['ap_max']}{RST}")

    subs = data.get("subagents") or []
    running_subs = sum(1 for s in subs if isinstance(s, dict) and s.get("status") == "running")
    if running_subs:
        parts.append(f"{BLUE}agents:{running_subs}{RST}")

    ws = data.get("workspace") or {}
    cwd = ws.get("current_dir") or data.get("cwd") or ""
    branch = short_git_branch(cwd)
    if branch:
        parts.append(f"{DIM}git:{branch}{RST}")

    try:
        free_gb = shutil.disk_usage("/").free / (1024 ** 3)
        d_col = RED if free_gb < 15.0 else (YELLOW if free_gb < 30.0 else GREEN)
        parts.append(f"{d_col}disk:{free_gb:.1f}G{RST}")
    except Exception:
        pass

    sys.stdout.write(f" {DIM}|{RST} ".join(parts) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
