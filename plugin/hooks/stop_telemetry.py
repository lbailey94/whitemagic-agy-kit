#!/usr/bin/env python3
"""
Portable (macOS + Linux) AGY Stop Telemetry Hook (Wave 3):
Fires ONCE when an agent turn completes (zero per-tool overhead).
Performs a fast O(1) tail read of transcriptPath and appends a compact rolling
cache/credit record to ~/.local/share/whitemagic/agy_telemetry.jsonl.
Always returns `{"decision": "allow"}` so it never blocks or extends execution.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

TELEM_PATH = Path(
    os.environ.get(
        "WM_AGY_TELEMETRY",
        str(Path.home() / ".local" / "share" / "whitemagic" / "agy_telemetry.jsonl"),
    )
)
HANDOFF_CACHE_DIR = Path(
    os.environ.get("WM_HANDOFF_CACHE_DIR") or str(Path.home() / ".cache" / "wm-handoff")
)
_CONV_ID_SANITIZE_RE = re.compile(r"[^a-zA-Z0-9_-]")
DEFAULT_VITALS_TTL_SECS = 86_400
VITALS_GC_INTERVAL_SECS = 300
VITALS_GC_MAX_ENTRIES = 512
VITALS_GC_MAX_DELETES = 128


def resolve_vitals_ttl_secs() -> int | None:
    raw = os.environ.get("WM_VITALS_TTL_SECS", "").strip()
    if not raw:
        return DEFAULT_VITALS_TTL_SECS
    if raw.lower() in ("0", "off", "false"):
        return None
    try:
        return max(1, int(raw))
    except ValueError:
        return DEFAULT_VITALS_TTL_SECS


def gc_stale_vitals(
    cache_dir: Path,
    active_conv_id: str | None = None,
    *,
    now_epoch: float | None = None,
    ttl_secs: int | None = None,
    rate_limit_secs: int = VITALS_GC_INTERVAL_SECS,
) -> int:
    """Bounded, fail-safe TTL GC for stale per-conv vitals_<cid>.json files."""
    eff_ttl = resolve_vitals_ttl_secs() if ttl_secs is None else ttl_secs
    if not eff_ttl or eff_ttl <= 0 or not cache_dir.is_dir():
        return 0
    now = float(time.time() if now_epoch is None else now_epoch)
    stamp = cache_dir / ".vitals_gc_stamp"
    if rate_limit_secs > 0:
        try:
            prev_ts = float(stamp.read_text(encoding="utf-8").strip() or 0)
            if prev_ts <= 0:
                prev_ts = stamp.stat().st_mtime
            if (now - prev_ts) < rate_limit_secs and prev_ts <= now:
                return 0
        except (FileNotFoundError, ValueError, OSError):
            pass
        try:
            tmp_s = cache_dir / f".vitals_gc_stamp.tmp.{os.getpid()}"
            tmp_s.write_text(f"{int(now)}\n", encoding="utf-8")
            os.replace(tmp_s, stamp)
        except OSError:
            pass

    active_san = _CONV_ID_SANITIZE_RE.sub("", str(active_conv_id or ""))[:20] if active_conv_id else ""
    active_fname = f"vitals_{active_san}.json" if active_san else ""
    inspected = 0
    removed = 0
    try:
        it = os.scandir(cache_dir)
    except OSError:
        return 0
    with it:
        for ent in it:
            if inspected >= VITALS_GC_MAX_ENTRIES or removed >= VITALS_GC_MAX_DELETES:
                break
            inspected += 1
            fname = ent.name
            if not (fname.startswith("vitals_") and fname.endswith(".json") and len(fname) > len("vitals_.json")):
                continue
            if active_fname and fname == active_fname:
                continue
            try:
                if not ent.is_file(follow_symlinks=False):
                    continue
                raw = Path(ent.path).read_text(encoding="utf-8", errors="replace")
            except (FileNotFoundError, OSError):
                continue
            ts_val: float | None = None
            try:
                data = json.loads(raw)
                if isinstance(data, dict):
                    if active_san:
                        fcid = str(data.get("conv_id") or data.get("conversation_id") or "")
                        if fcid and (_CONV_ID_SANITIZE_RE.sub("", fcid)[:20] == active_san):
                            continue
                    raw_ts = data.get("ts_epoch")
                    if isinstance(raw_ts, (int, float)) and raw_ts > 0:
                        ts_val = float(raw_ts)
            except Exception:
                ts_val = None
            if ts_val is None:
                try:
                    ts_val = ent.stat(follow_symlinks=False).st_mtime
                except (FileNotFoundError, OSError):
                    continue
            if ts_val > 0 and (now - ts_val) >= eff_ttl:
                try:
                    os.unlink(ent.path)
                    removed += 1
                except FileNotFoundError:
                    continue
                except OSError:
                    continue
    return removed


def _detect_surface(transcript_path: str) -> str:
    s = str(transcript_path or "").replace("\\", "/")
    if "antigravity-cli" in s:
        return "cli"
    if "antigravity-ide" in s or ".gemini/antigravity/" in s:
        return "ide"
    return "unknown"


def _classify_regime(
    last_ctx: int,
    is_neon: bool,
    model_flips: int,
    session_uncached: int,
    budget_warn: int,
) -> tuple[str, str]:
    budget_hit = budget_warn > 0 and session_uncached >= budget_warn
    if last_ctx >= 200_000 or budget_hit:
        return "critical", "STOP_AND_RESET"
    if (is_neon and last_ctx >= 135_000) or (not is_neon and last_ctx >= 185_000) or model_flips >= 2:
        return "stressed", "WRAP_AND_HANDOFF"
    if (is_neon and last_ctx >= 115_000) or (not is_neon and last_ctx >= 155_000) or model_flips == 1:
        return "conserving", "BATCH_AND_PIN"
    return "nominal", "CONTINUE"


def _write_json_atomic(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=2)
    os.replace(tmp, path)


def _resolve_bandit_context(model: str, contexts: dict, explicit_ctx: str = "") -> str | None:
    if explicit_ctx and explicit_ctx in contexts:
        return explicit_ctx
    low = model.lower()
    for ctx_name, arms in contexts.items():
        if isinstance(arms, dict) and model in arms:
            return ctx_name
    if "neon" in low:
        return "S4" if "S4" in contexts else None
    if "hydrogen" in low:
        if "high" in low and "S3-high" in contexts:
            return "S3-high"
        if "low" in low and "S3-low" in contexts:
            return "S3-low"
        if "S3-medium" in contexts:
            return "S3-medium"
    if "wm-judge" in low and "S2" in contexts:
        return "S2"
    if "gemma3:4b" in low and "S1" in contexts:
        return "S1"
    if "gemma3:1b" in low and "S0" in contexts:
        return "S0"
    return None


def _update_router_bandit(payload: dict, stats: dict, regime: str, now: float) -> bool:
    """Atomically update router_bandit.json arm stats from stop outcome, rejecting Claude/Grok."""
    if os.environ.get("WM_ROUTER_BANDIT_OFF") == "1":
        return False
    bandit_path = Path(
        os.environ.get("WM_ROUTER_BANDIT_PATH")
        or str(Path.home() / ".local" / "share" / "whitemagic" / "router_bandit.json")
    )
    if not bandit_path.is_file():
        return False
    model = str(stats.get("model") or payload.get("model") or "").strip()
    if not model:
        return False
    low_m = model.lower()
    # Policy invariant: NO_CLAUDE=1 / NO_GROK=1
    if any(banned in low_m for banned in ("claude", "anthropic", "grok", "xai")):
        return False

    try:
        data = json.loads(bandit_path.read_text(encoding="utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    contexts = data.get("contexts")
    if not isinstance(contexts, dict) or not contexts:
        return False

    explicit_ctx = str(payload.get("bandit_context") or os.environ.get("WM_BANDIT_CONTEXT") or "").strip()
    ctx_key = _resolve_bandit_context(model, contexts, explicit_ctx)
    if not ctx_key or not isinstance(contexts.get(ctx_key), dict):
        return False

    reason = str(payload.get("terminationReason") or "").lower()
    clean_exit = not any(bad in reason for bad in ("error", "abort", "fail", "crash", "timeout"))
    reward = 0.6 if clean_exit else 0.1
    regime_bonus = {"nominal": 0.3, "conserving": 0.2, "stressed": 0.1, "critical": 0.0}.get(regime, 0.1)
    reward += regime_bonus

    raw_lat = payload.get("latency_ms") if payload.get("latency_ms") is not None else stats.get("latency_ms")
    try:
        latency_ms = float(raw_lat) if raw_lat is not None else 0.0
    except (TypeError, ValueError):
        latency_ms = 0.0
    if latency_ms > 0:
        if latency_ms <= 5000:
            reward += 0.1
        elif latency_ms <= 20000:
            reward += 0.05
    else:
        reward += 0.1
    reward = max(0.0, min(1.0, reward))

    arms = contexts[ctx_key]
    arm = arms.get(model)
    if not isinstance(arm, dict):
        arm = {
            "alpha": 1.0,
            "beta": 1.0,
            "pulls": 0,
            "mean_reward": 0.0,
            "avg_latency_ms": 0.0,
            "cost_usd": 0.0,
            "source": "live_stop",
        }
        arms[model] = arm

    pulls = int(arm.get("pulls") or 0)
    old_mean = float(arm.get("mean_reward") or 0.0)
    new_pulls = pulls + 1
    arm["pulls"] = new_pulls
    arm["alpha"] = round(float(arm.get("alpha") or 1.0) + reward, 4)
    arm["beta"] = round(float(arm.get("beta") or 1.0) + (1.0 - reward), 4)
    arm["mean_reward"] = round((old_mean * pulls + reward) / new_pulls, 4)
    if latency_ms > 0:
        old_lat = float(arm.get("avg_latency_ms") or 0.0)
        arm["avg_latency_ms"] = round((old_lat * pulls + latency_ms) / new_pulls, 2)
    data["updated_at"] = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write_json_atomic(bandit_path, data)
    return True


def _write_vitals(
    payload: dict,
    stats: dict,
    surface: str,
    regime: str,
    recommended_action: str,
    now: float,
    last_ts_epoch: float | None,
    valve: dict | None = None,
) -> None:
    raw_conv = str(payload.get("conversationId") or "default")
    san = _CONV_ID_SANITIZE_RE.sub("", raw_conv)[:20] or "default"
    cache_dir = Path(os.environ.get("WM_HANDOFF_CACHE_DIR") or str(HANDOFF_CACHE_DIR))
    crystal_path = cache_dir / f"latest_{san}.md"
    model = str(stats.get("model") or "")
    is_neon = "neon" in model.lower()
    last_ctx = int(stats.get("last_ctx") or 0)
    flips = int(stats.get("model_flips") or 0)
    now_epoch = int(now)
    if last_ts_epoch is None:
        ttl_rem = 180
        ttl_5m_rem = 300
    else:
        age = max(0, now_epoch - int(last_ts_epoch))
        ttl_rem = max(0, 180 - age)
        ttl_5m_rem = max(0, 300 - age)
    if ttl_rem >= 120:
        ttl_state = "warm"
    elif ttl_rem >= 60:
        ttl_state = "cooling"
    elif ttl_rem > 0:
        ttl_state = "expiring"
    else:
        ttl_state = "cold"
    if ttl_5m_rem >= 200:
        ttl_5m_state = "warm"
    elif ttl_5m_rem >= 60:
        ttl_5m_state = "cooling"
    elif ttl_5m_rem > 0:
        ttl_5m_state = "expiring"
    else:
        ttl_5m_state = "cold"
    hit_pct_val = round(float(stats.get("last_hit_pct") or 0.0), 1)
    compactions_val = int(stats.get("compactions") or 0)
    cliff_tok = 135_000 if is_neon else 200_000
    portal_kv_prefix_stable = (flips == 0) and (compactions_val == 0) and (last_ctx < 25_000 or hit_pct_val >= 85.0)
    if last_ctx >= cliff_tok or flips >= 2:
        lazysweep_policy = "rollover"
    elif ttl_5m_rem == 0 and last_ctx >= 60_000:
        lazysweep_policy = "seal_idle"
    else:
        lazysweep_policy = "hold"
    vitals = {
        "schema": "lakshmi-vitals/1.0",
        "ts_epoch": now_epoch,
        "surface": "cli" if surface == "cli" else "ide",
        "conv_id": raw_conv,
        "model": model,
        "regime": regime,
        "ctx_tok": last_ctx,
        "warn_tok": 115_000 if is_neon else 155_000,
        "cliff_tok": cliff_tok,
        "long_ctx_200k": last_ctx >= 200_000,
        "cache_hit_pct": hit_pct_val,
        "ttl_remaining_sec": ttl_rem,
        "ttl_state": ttl_state,
        "ttl_5m_remaining_sec": ttl_5m_rem,
        "ttl_5m_state": ttl_5m_state,
        "portal_kv_prefix_stable": portal_kv_prefix_stable,
        "lazysweep_policy": lazysweep_policy,
        "model_flips": flips,
        "flip_locked": flips >= 2,
        "uncached_session": int(stats.get("session_uncached") or 0),
        "recommended_action": recommended_action,
        "crystal_path": str(crystal_path) if crystal_path.is_file() else "",
        "valve_stage": str((valve or {}).get("stage") or ""),
        "valve_reason": str((valve or {}).get("reason") or ""),
    }
    _write_json_atomic(cache_dir / f"vitals_{san}.json", vitals)
    _write_json_atomic(cache_dir / "vitals.json", vitals)
    try:
        gc_stale_vitals(cache_dir, active_conv_id=raw_conv, now_epoch=now)
    except Exception:
        pass


def summarize_tail(transcript_path):
    p = Path(transcript_path)
    if not p.is_file():
        return None
    sz = p.stat().st_size
    head_first_ts = None
    with open(p, "rb") as f:
        if sz > 131072:
            head_chunk = f.read(8192).decode("utf-8", errors="replace")
            for hline in head_chunk.splitlines():
                if not hline.startswith("{"):
                    continue
                try:
                    ho = json.loads(hline)
                except Exception:
                    continue
                hts = ho.get("created_at") or ho.get("timestamp")
                if hts:
                    try:
                        head_first_ts = datetime.fromisoformat(str(hts).replace("Z", "+00:00"))
                        break
                    except Exception:
                        pass
            f.seek(sz - 131072)
        chunk = f.read().decode("utf-8", errors="replace")

    turns = 0
    unc_sum = 0
    cac_sum = 0
    out_sum = 0
    max_single_unc = 0
    max_ctx = 0
    model_flips = 0
    gaps_30s = 0
    compactions = 0
    spills = 0
    retry_count = 0
    cpr_received = False
    last_ctx = 0
    last_hit = None
    model = ""
    prev_model = ""
    first_ts = None
    prev_ts = None

    for line in chunk.splitlines():
        if not line.startswith("{"):
            continue
        try:
            o = json.loads(line)
        except Exception:
            continue
        t = o.get("type", "")
        status_u = str(o.get("status") or "").strip().upper()
        if status_u == "ERROR" or o.get("is_error") is True:
            retry_count += 1
        if t == "PLANNER_RESPONSE":
            unc = int(o.get("input_tokens") or 0)
            cac = int(o.get("cache_read_tokens") or 0)
            out = int(o.get("output_tokens") or 0)
            ctx = unc + cac
            cur_m = str(o.get("model") or "")
            c_txt = str(o.get("content") or "")
            if c_txt and ("[cpr" in c_txt.lower() or _CPR_HEADER_RE.search(c_txt)):
                cpr_received = True
            for tc in o.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                tc_name = str(tc.get("name") or "").lower()
                if "sangha_say" in tc_name or "post_message" in tc_name:
                    tc_args = str(tc.get("arguments") or tc.get("args") or "")
                    if "[cpr" in tc_args.lower() or "handoff" in tc_args.lower() or "cpr" in tc_args.lower():
                        cpr_received = True
            if ctx > 0:
                turns += 1
                unc_sum += unc
                cac_sum += cac
                out_sum += out
                last_ctx = ctx
                if ctx > max_ctx:
                    max_ctx = ctx
                last_hit = round(100.0 * cac / ctx, 1)
                if unc > max_single_unc:
                    max_single_unc = unc
                if cur_m and prev_model and cur_m != prev_model:
                    model_flips += 1
                if cur_m:
                    prev_model = cur_m
                ts_s = o.get("created_at") or o.get("timestamp")
                if ts_s:
                    try:
                        dt = datetime.fromisoformat(str(ts_s).replace("Z", "+00:00"))
                        if first_ts is None:
                            first_ts = dt
                        if prev_ts is not None and (dt - prev_ts).total_seconds() >= 30.0:
                            gaps_30s += 1
                        prev_ts = dt
                    except Exception:
                        pass
            else:
                ts_s = o.get("created_at") or o.get("timestamp")
                if ts_s:
                    try:
                        dt = datetime.fromisoformat(str(ts_s).replace("Z", "+00:00"))
                        if first_ts is None:
                            first_ts = dt
                        prev_ts = dt
                    except Exception:
                        pass
            if cur_m:
                model = cur_m
        elif t == "CHECKPOINT":
            compactions += 1
        elif t == "GENERIC":
            c = str(o.get("content") or "")
            if "output.txt" in c and "truncated" in c.lower():
                spills += 1

    if turns == 0:
        return None
    start_ts = head_first_ts or first_ts
    duration_s = (
        round(max(0.0, (prev_ts - start_ts).total_seconds()), 1)
        if (start_ts is not None and prev_ts is not None)
        else 0.0
    )
    return {
        "model": model,
        "sampled_turns": turns,
        "last_ctx": last_ctx,
        "max_ctx": max_ctx,
        "last_hit_pct": last_hit,
        "session_uncached": unc_sum,
        "session_cached": cac_sum,
        "session_out": out_sum,
        "max_single_uncached": max_single_unc,
        "model_flips": model_flips,
        "gaps_30s": gaps_30s,
        "compactions": compactions,
        "spills": spills,
        "duration_s": duration_s,
        "cpr_received": cpr_received,
        "retry_count": retry_count,
        "_last_ts_epoch": prev_ts.timestamp() if prev_ts is not None else None,
    }


def _normalize_gas_tier(model_str: str) -> str:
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


def _resolve_brain_root(transcript_path: str) -> Path | None:
    env_root = os.environ.get("WM_BRAIN_ROOT", "").strip()
    if env_root:
        p = Path(env_root)
        if p.is_dir():
            return p
    if transcript_path:
        try:
            tp = Path(transcript_path).resolve()
            for parent in tp.parents:
                if parent.name == ".system_generated":
                    cand = parent.parent.parent
                    if cand.is_dir():
                        return cand
                if parent.name == "brain" and parent.is_dir():
                    return parent
        except Exception:
            pass
    default_root = Path.home() / ".gemini" / "antigravity" / "brain"
    return default_root if default_root.is_dir() else None


def _lookup_swarm_worker(conv_id: str, transcript_path: str) -> tuple[str, str, str] | None:
    """Bounded scan of newest ~8 brain dirs for conv_id as role=='worker'. Returns (lane, run_id, model)."""
    if not conv_id:
        return None
    brain_root = _resolve_brain_root(transcript_path)
    if not brain_root or not brain_root.is_dir():
        return None
    entries: list[tuple[float, Path]] = []
    try:
        with os.scandir(brain_root) as it:
            for entry in it:
                if entry.is_dir(follow_symlinks=False):
                    try:
                        entries.append((entry.stat(follow_symlinks=False).st_mtime, Path(entry.path)))
                    except OSError:
                        continue
    except OSError:
        return None
    entries.sort(key=lambda item: item[0], reverse=True)
    for _, bdir in entries[:8]:
        mpath = bdir / ".system_generated" / "swarm" / "members.json"
        if not mpath.is_file():
            continue
        try:
            data = json.loads(mpath.read_text(encoding="utf-8"))
        except Exception:
            continue
        members = data.get("members") if isinstance(data, dict) else None
        if not isinstance(members, dict):
            continue
        coord_conv_id = ""
        for mname, mval in members.items():
            if not isinstance(mval, dict):
                continue
            if mval.get("role") == "coordinator" or mname == "coordinator":
                cid = str(mval.get("conversation_id") or "").strip()
                if cid:
                    coord_conv_id = cid
                    break
        for mname, mval in members.items():
            if not isinstance(mval, dict):
                continue
            if mval.get("role") == "worker" and str(mval.get("conversation_id") or "").strip() == conv_id:
                member_model = str(
                    mval.get("model") or mval.get("applied_model") or mval.get("desired_model") or ""
                ).strip()
                return str(mname), (coord_conv_id or conv_id), member_model
    return None


def _emit_swarm_stop_beacon(payload: dict, stats: dict, now: float) -> None:
    """Best-effort gas-beacon/1.0 STOP record for swarm workers. Never raises."""
    try:
        conv_id = str(payload.get("conversationId") or "").strip()
        tp = str(payload.get("transcriptPath") or "")
        env_lane = os.environ.get("WM_SWARM_LANE", "").strip()
        force_emit = os.environ.get("WM_EMIT_STOP_BEACON", "").strip() == "1"

        matched = _lookup_swarm_worker(conv_id, tp) if conv_id else None
        if not env_lane and not matched and not force_emit:
            return

        if matched:
            m_lane, m_run_id, m_model = matched
        else:
            m_lane, m_run_id, m_model = "", "", ""

        lane = env_lane or m_lane or (conv_id[:16] if conv_id else "worker")
        run_id = os.environ.get("WM_SWARM_RUN_ID", "").strip() or m_run_id or conv_id or "swarm"
        model_val = str(stats.get("model") or m_model or "inherit").strip() or "inherit"
        state_override = os.environ.get("WM_SWARM_BEACON_STATE", "").strip().upper()
        state_val = state_override or "STOP"

        rec = {
            "schema": "gas-beacon/1.0",
            "ts": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
            "ts_epoch": int(now),
            "run_id": run_id,
            "lane": lane,
            "tier": _normalize_gas_tier(model_val),
            "model": model_val,
            "state": state_val,
            "status": state_val,
            "ctx_tok": int(stats.get("last_ctx") or 0),
            "uncached_tok": int(stats.get("session_uncached") or 0),
            "source": "swarm_stop",
        }
        hit_pct = stats.get("last_hit_pct")
        if hit_pct is not None:
            rec["cache_hit_pct"] = round(float(hit_pct), 1)

        beacon_path = Path(
            os.environ.get("WM_FLEET_BEACONS_PATH")
            or str(Path.home() / ".local" / "share" / "whitemagic" / "fleet_beacons.jsonl")
        )
        beacon_path.parent.mkdir(parents=True, exist_ok=True)
        with beacon_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
    except Exception:
        pass


def _resolve_handoff_bin() -> str | None:
    env_bin = os.environ.get("WM_HANDOFF_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin
    candidates = [
        Path(__file__).resolve().parents[2] / "bin" / "wm-handoff",
        Path.home() / ".local" / "bin" / "wm-handoff",
    ]
    which_bin = shutil.which("wm-handoff")
    if which_bin:
        candidates.append(Path(which_bin))
    for c in candidates:
        if c.is_file():
            return str(c)
    return None


def _load_grimoire_tuning(host: str = "agy") -> dict:
    p = Path(
        os.environ.get("WM_GRIMOIRE_PROFILE")
        or str(Path.home() / ".local" / "share" / "whitemagic" / "grimoire_profile.json")
    )
    if not p.is_file():
        return {}
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
        hp = obj.get("host_profiles") or {}
        if isinstance(hp, dict) and isinstance(hp.get(host), dict):
            return hp[host]
        mt = obj.get("model_tuning") or {}
        return mt if isinstance(mt, dict) else {}
    except Exception:
        return {}


def _maybe_auto_crystal(payload: dict, stats: dict, now: float, host: str = "agy") -> None:
    if os.environ.get("WM_AUTO_CRYSTAL_OFF") == "1":
        return
    if payload.get("fullyIdle") is False:
        return
    reason = str(payload.get("terminationReason") or "")
    if reason not in ("NO_TOOL_CALL", ""):
        return
    is_neon = "neon" in str(stats.get("model") or "").lower()
    tuning = _load_grimoire_tuning(host)
    if is_neon:
        warn_tok = min(115_000, int(tuning.get("neon_warn_tokens") or tuning.get("context_warn_tokens") or 115_000))
        cliff_tok = min(135_000, int(tuning.get("neon_rollover_tokens") or tuning.get("context_cliff_tokens") or 135_000))
    else:
        warn_tok = min(155_000, int(tuning.get("context_warn_tokens") or 155_000))
        cliff_tok = min(170_000, int(tuning.get("context_cliff_tokens") or 170_000))
    flip_guard = bool(tuning.get("enable_flip_guard", True))

    last_ctx = int(stats.get("last_ctx") or 0)
    flips = int(stats.get("model_flips") or 0)
    if flip_guard:
        should_fire = (last_ctx >= warn_tok and flips >= 2) or last_ctx >= cliff_tok
    else:
        should_fire = last_ctx >= cliff_tok or (last_ctx >= warn_tok and flips >= 1)
    if not should_fire:
        return
    tp = str(payload.get("transcriptPath") or "")
    if not tp or not Path(tp).is_file():
        return
    handoff_bin = _resolve_handoff_bin()
    if not handoff_bin:
        return

    raw_conv = str(payload.get("conversationId") or "default")
    san = _CONV_ID_SANITIZE_RE.sub("", raw_conv)[:20] or "default"
    cache_dir = Path(os.environ.get("WM_HANDOFF_CACHE_DIR") or str(HANDOFF_CACHE_DIR))
    crystal_out = cache_dir / f"latest_{san}.md"
    receipt_out = cache_dir / f"latest_{san}.receipt.json"
    tp_sz = Path(tp).stat().st_size

    if receipt_out.is_file() and crystal_out.is_file():
        try:
            prev_rec = json.loads(receipt_out.read_text(encoding="utf-8"))
            prev_mtime = receipt_out.stat().st_mtime
            prev_tp_sz = int(prev_rec.get("transcript_bytes") or 0)
            if (now - prev_mtime) < 120.0 and (tp_sz - prev_tp_sz) < 25_000:
                return
        except Exception:
            pass

    cmd = [
        sys.executable,
        "-S",
        handoff_bin,
        "--transcript",
        tp,
        "--out",
        str(crystal_out),
        "--emit-receipt",
        str(receipt_out),
        "--spool",
        "--spool-source",
        "stop_telemetry",
    ]
    cwd = str(payload.get("cwd") or "")
    if cwd and Path(cwd).is_dir():
        cmd.extend(["--cwd", cwd])
    env = os.environ.copy()
    if not env.get("WM_PENDING_CRYSTALS"):
        telem_override = env.get("WM_AGY_TELEMETRY", "").strip()
        if telem_override:
            env["WM_PENDING_CRYSTALS"] = str(Path(telem_override).parent / "pending_crystals.jsonl")
    subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=1.5)


# ── Lakshmi Quiescent Auto-Waterfall Valve (3-stage) ───────────────────────────────
# Stage 1 AMBER  (>= 115k): $0 local shadow crystal (detached, debounced)
# Stage 2 ORANGE (>= 170k Hydrogen / >= 135k Neon): quiescent self-rollover via wm-sangha-dispatch
# Stage 3 RED    (>= 185k): advisory cliff shield lives in pre_tool_guard.py / sangha_hook.py
VALVE_AMBER_TOK = 115_000
VALVE_ORANGE_TOK = 170_000
VALVE_NEON_ORANGE_TOK = 135_000
VALVE_RED_TOK = 185_000
VALVE_SHADOW_DEBOUNCE_SECS = 300
VALVE_SHADOW_DEBOUNCE_TOK = 10_000
VALVE_LOCK_FRESH_SECS = 120
VALVE_MISSION_MAX_CHARS = 1200
VALVE_SUBAGENT_STALE_SECS = 60.0
VALVE_DEFAULT_MAX_EMPTY_ROLLOVERS = 1
_PENDING_QUESTION_PHRASES_RE = re.compile(
    r"(?:\bready to roll\b|\bshould i\b|\bwould you like\b|\bplease confirm\b)",
    re.IGNORECASE,
)
_CPR_HEADER_RE = re.compile(r"(?im)^\s*(?:#{1,4}\s*|\*{1,2}|_{1,2})?\s*\[?cpr\b")
_SUBAGENT_MSG_RE = re.compile(r"\[Message\]\s+timestamp=.*?\bsender=[0-9a-f-]{8,}", re.IGNORECASE)


def _valve_int_env(name: str, default: int, *, minimum: int = 1) -> int:
    try:
        raw = os.environ.get(name, "").strip()
        return max(minimum, int(raw if raw != "" else default))
    except ValueError:
        return default


def _valve_state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "sangha"


def _valve_waterfall_root() -> Path:
    return Path(
        os.environ.get("WM_WATERFALL_ROOT")
        or os.environ.get("WM_WATERFALL_DIR")
        or str(Path.home() / ".local" / "share" / "whitemagic" / "waterfall")
    )


def _valve_san(cid: str) -> str:
    return _CONV_ID_SANITIZE_RE.sub("", cid or "")[:20]


def _valve_log(line: str) -> None:
    try:
        d = _valve_state_dir()
        d.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(d / "valve_rollover.log", "a", encoding="utf-8") as fh:
            fh.write(f"[{ts}] {line}\n")
    except Exception:
        pass


def _spawn_detached(cmd: list, env: dict | None = None, log_path: Path | None = None) -> None:
    """Fire-and-forget: new session, stdin=/dev/null, stdout/stderr appended to log (or DEVNULL)."""
    out = subprocess.DEVNULL
    fh = None
    try:
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(log_path, "ab")
            out = fh
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=out,
            start_new_session=True,
            env=env,
            close_fds=True,
        )
    finally:
        if fh is not None:
            fh.close()


def _valve_lifecycle(cid: str) -> dict:
    """Return {'status','track'} from ide_chat.db session_lifecycle (read-only; {} if absent)."""
    dbp = _valve_state_dir() / "ide_chat.db"
    if not dbp.is_file():
        return {}
    try:
        import sqlite3

        con = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True, timeout=0.2)
        try:
            row = con.execute(
                "SELECT status, track FROM session_lifecycle WHERE cid = ? OR cid8 = ? LIMIT 1",
                (cid, cid[:8]),
            ).fetchone()
        finally:
            con.close()
        if row:
            return {"status": str(row[0] or ""), "track": str(row[1] or "")}
    except Exception:
        pass
    return {}


def _valve_sanitize_track(track: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "_", (track or "").strip()) or "default"


def _valve_binding_matches_cid(val: str, cid: str) -> bool:
    if not val or not cid:
        return False
    if val == cid:
        return True
    if len(cid) >= 8:
        cid8 = cid[:8]
        if val == cid8 or (len(cid) == 8 and val.startswith(cid8)):
            return True
    return False


def _valve_resolve_track(
    cid: str,
    lifecycle: dict,
    stats: dict | None = None,
    payload: dict | None = None,
) -> str:
    """Resolve the waterfall track for cid; auto-binds Hydrogen workers unless opted out."""
    explicit = os.environ.get("WM_VALVE_TRACK", "").strip()
    if explicit:
        return _valve_sanitize_track(explicit)
    if lifecycle.get("track"):
        return _valve_sanitize_track(lifecycle["track"])
    root = _valve_waterfall_root()
    try:
        if root.is_dir() and cid:
            for d in sorted(root.iterdir()):
                if not d.is_dir():
                    continue
                ab = d / "active_binding.json"
                if ab.is_file():
                    try:
                        abd = json.loads(ab.read_text(encoding="utf-8", errors="ignore"))
                        if isinstance(abd, dict):
                            for k in ("active_conv", "conv_id"):
                                val = str(abd.get(k) or "").strip()
                                if _valve_binding_matches_cid(val, cid):
                                    return _valve_sanitize_track(d.name)
                    except Exception:
                        pass
            if len(cid) >= 32:
                for d in sorted(root.iterdir()):
                    if not d.is_dir():
                        continue
                    cp = d / "LATEST_TURN0_CRYSTAL.md"
                    if cp.is_file() and cid in cp.read_text(encoding="utf-8", errors="ignore")[:65536]:
                        return _valve_sanitize_track(d.name)
    except Exception:
        pass
    if os.environ.get("WM_VALVE_REQUIRE_TRACK") == "1":
        return ""
    if os.environ.get("WM_VALVE_ALL_SESSIONS") == "1":
        return _valve_sanitize_track(f"rollover_{cid[:8]}")
    is_neon = "neon" in str((stats or {}).get("model") or "").lower()
    hydrogen_auto = os.environ.get("WM_VALVE_HYDROGEN_AUTO", "1").strip() != "0"
    if not is_neon and hydrogen_auto and not _valve_is_subagent_session(payload, str((payload or {}).get("transcriptPath") or "")):
        ws_list = (payload or {}).get("workspacePaths")
        ws = str((ws_list[0] if isinstance(ws_list, list) and ws_list else "") or (payload or {}).get("cwd") or "").strip()
        ws_name = Path(ws).name.strip() if ws else ""
        ws_san = re.sub(r"[^a-zA-Z0-9._-]+", "_", ws_name).strip("_") if ws_name else ""
        track = _valve_sanitize_track(f"auto_{ws_san}") if ws_san else _valve_sanitize_track(f"rollover_{cid[:8]}")
        if os.environ.get("WM_VALVE_DRY_RUN", "").strip() != "1":
            try:
                _write_json_atomic(
                    root / track / "active_binding.json",
                    {
                        "track": track,
                        "conv_id": cid,
                        "active_conv": cid,
                        "updated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "source": "stop_telemetry:hydrogen_auto",
                    },
                )
            except Exception:
                pass
        return track
    return ""


def _valve_is_subagent_session(payload: dict | None, transcript_path: str) -> bool:
    """Return True if the session is an invoked subagent/swarm worker rather than a root track."""
    if os.environ.get("WM_VALVE_ALLOW_SUBAGENT", "").strip() == "1":
        return False
    if isinstance(payload, dict):
        if payload.get("isSubagent") or payload.get("parentConversationId") or payload.get("parent_conversation_id"):
            return True
    p = Path(transcript_path) if transcript_path else None
    if not p or not p.is_file():
        return False
    try:
        saw_user = False
        saw_parent_msg = False
        read_bytes = 0
        with open(p, "rb") as fh:
            for _ in range(6):
                raw = fh.readline(65536)
                if not raw:
                    break
                read_bytes += len(raw)
                line = raw.decode("utf-8", errors="replace").strip()
                if line.startswith("{"):
                    try:
                        obj = json.loads(line)
                    except Exception:
                        obj = None
                    if isinstance(obj, dict):
                        t = obj.get("type")
                        if t == "USER_INPUT":
                            saw_user = True
                        elif t == "SYSTEM_MESSAGE" and _SUBAGENT_MSG_RE.search(str(obj.get("content") or "")):
                            saw_parent_msg = True
                if read_bytes >= 65536:
                    break
        return saw_parent_msg and not saw_user
    except OSError:
        return False


def _valve_read_tail_events(transcript_path: str, max_bytes: int = 131072) -> list[dict]:
    p = Path(transcript_path) if transcript_path else None
    if not p or not p.is_file():
        return []
    try:
        sz = p.stat().st_size
        with open(p, "rb") as fh:
            if sz > max_bytes:
                fh.seek(sz - max_bytes)
            chunk = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    out: list[dict] = []
    for line in chunk.splitlines():
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                out.append(obj)
        except Exception:
            continue
    return out


def _valve_subagent_is_idle(sub_tp: Path, now: float) -> bool:
    """Return True if subagent transcript exists and is >60s stale or ended without tool_calls."""
    if not sub_tp.is_file():
        return False
    try:
        mtime = sub_tp.stat().st_mtime
        if (now - mtime) > VALVE_SUBAGENT_STALE_SECS:
            return True
    except OSError:
        return False
    events = _valve_read_tail_events(str(sub_tp), max_bytes=65536)
    for obj in reversed(events):
        if obj.get("type") == "PLANNER_RESPONSE":
            return not bool(obj.get("tool_calls"))
    return False


def _valve_has_pending_operator_question(transcript_path: str) -> bool:
    """Detect whether the final PLANNER_RESPONSE asks the operator a question."""
    events = _valve_read_tail_events(transcript_path)
    for obj in reversed(events):
        if obj.get("type") != "PLANNER_RESPONSE":
            continue
        for tc in obj.get("tool_calls") or ():
            if isinstance(tc, dict) and str(tc.get("name") or "").strip() == "ask_question":
                return True
        content = str(obj.get("content") or "").strip()
        if content:
            if content.rstrip().endswith("?") or _PENDING_QUESTION_PHRASES_RE.search(content):
                return True
        return False
    return False


def _cpr_bridge_has_conv(cid: str) -> bool:
    """Return True if wm-cpr-bridge ledger recorded a published CPR for cid."""
    if not cid or len(cid) < 8:
        return False
    lp_env = os.environ.get("WM_CPR_BRIDGE_LEDGER")
    if lp_env:
        lp = Path(lp_env)
    else:
        cache_dir = Path(os.environ.get("WM_HANDOFF_CACHE_DIR") or (Path.home() / ".cache" / "wm-handoff"))
        lp = cache_dir / "cpr_bridge.jsonl"
    if not lp.is_file():
        return False
    cid8 = cid[:8].lower()
    try:
        sz = lp.stat().st_size
        with open(lp, "rb") as fh:
            if sz > 131_072:
                fh.seek(sz - 131_072)
                fh.readline()
            tail = fh.read().decode("utf-8", errors="ignore")
        for line in reversed(tail.splitlines()):
            if not line.startswith("{"):
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            rcid = str(rec.get("conv_id") or "").lower()
            if rcid and (rcid.startswith(cid8) or cid.lower().startswith(rcid[:8])):
                return True
    except Exception:
        pass
    return False


def _valve_has_post_cpr_complete(cid: str, transcript_path: str) -> bool:
    """Return True if session published via wm-cpr-bridge, posted a handoff/[CPR to @coordination, or emitted [CPR in last turn."""
    if _cpr_bridge_has_conv(cid):
        return True
    dbp = _valve_state_dir() / "ide_chat.db"
    if cid and dbp.is_file():
        try:
            import sqlite3

            con = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True, timeout=0.2)
            try:
                if len(cid) >= 8:
                    rows = con.execute(
                        "SELECT target, kind, body FROM messages "
                        "WHERE (sender_cid = ? OR sender_cid = ?) "
                        "ORDER BY id DESC LIMIT 20",
                        (cid, cid[:8]),
                    ).fetchall()
                else:
                    rows = con.execute(
                        "SELECT target, kind, body FROM messages "
                        "WHERE sender_cid = ? ORDER BY id DESC LIMIT 20",
                        (cid,),
                    ).fetchall()
            finally:
                con.close()
            for target, kind, body in rows:
                tgt_low = str(target or "").lower()
                kind_low = str(kind or "").strip().lower()
                body_low = str(body or "").lower()
                if "coordination" in tgt_low and (
                    kind_low == "handoff" or "[cpr" in body_low or bool(_CPR_HEADER_RE.search(str(body or "")))
                ):
                    return True
        except Exception:
            pass
    events = _valve_read_tail_events(transcript_path)
    for obj in reversed(events):
        if obj.get("type") != "PLANNER_RESPONSE":
            continue
        content = str(obj.get("content") or "")
        if "[cpr" in content.lower() or _CPR_HEADER_RE.search(content):
            return True
        return False
    return False


def _valve_streak_path(track: str) -> Path:
    return _valve_state_dir() / f"valve_rollover_streak_{_valve_sanitize_track(track)}.json"


def _valve_read_rollover_streak(track: str) -> dict:
    p = _valve_streak_path(track)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8", errors="ignore"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _valve_workspace_git_snapshot(workspace: str) -> tuple[bool, str, bool]:
    """Return (is_git_repo, head_sha, has_dirty_diff)."""
    if not workspace or not Path(workspace).is_dir():
        return (False, "", False)
    try:
        r_top = subprocess.run(
            ["git", "-C", workspace, "rev-parse", "--is-inside-work-tree"],
            capture_output=True, text=True, timeout=1.5, check=False,
        )
        if r_top.returncode != 0 or r_top.stdout.strip().lower() != "true":
            return (False, "", False)
        r_head = subprocess.run(
            ["git", "-C", workspace, "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=1.5, check=False,
        )
        head_sha = r_head.stdout.strip() if r_head.returncode == 0 else ""
        r_st = subprocess.run(
            ["git", "-C", workspace, "status", "--porcelain"],
            capture_output=True, text=True, timeout=1.5, check=False,
        )
        dirty = bool(r_st.returncode == 0 and r_st.stdout.strip())
        return (True, head_sha, dirty)
    except Exception:
        return (False, "", False)


def _valve_has_file_mtime_activity(workspace: str, since_ts: float) -> bool:
    """Bounded check for any file modified after since_ts in non-git workspaces."""
    if not workspace or since_ts <= 0:
        return False
    root = Path(workspace)
    if not root.is_dir():
        return False
    skip_dirs = {".git", "node_modules", "target", "__pycache__", ".venv"}
    checked = 0
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack and checked < 400:
        cur, depth = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    checked += 1
                    if checked > 400:
                        break
                    if entry.name in skip_dirs:
                        continue
                    try:
                        st_res = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if depth < 3:
                            stack.append((Path(entry.path), depth + 1))
                    elif st_res.st_mtime > since_ts:
                        return True
        except OSError:
            continue
    return False


def _valve_check_zero_diff_breaker(
    track: str,
    workspace: str,
    *,
    is_neon: bool,
    now: float,
) -> tuple[bool, dict]:
    """Check consecutive zero-diff Hydrogen rollovers. Returns (blocked, snapshot)."""
    is_git, head_sha, dirty = _valve_workspace_git_snapshot(workspace)
    prev = _valve_read_rollover_streak(track)
    prev_empty = int(prev.get("consecutive_empty") or 0)
    prev_head = str(prev.get("last_head") or "")
    prev_ts = float(prev.get("last_ts") or 0.0)

    if is_git:
        has_activity = dirty or (bool(prev_head) and bool(head_sha) and head_sha != prev_head)
    else:
        has_activity = _valve_has_file_mtime_activity(workspace, prev_ts)

    next_empty = 0 if has_activity else (prev_empty + 1)
    snap = {
        "track": track,
        "consecutive_empty": next_empty,
        "has_activity": has_activity,
        "is_git": is_git,
        "last_head": head_sha,
        "last_ts": now,
    }
    if is_neon:
        return (False, snap)
    cap = _valve_int_env("WM_VALVE_MAX_EMPTY_ROLLOVERS", VALVE_DEFAULT_MAX_EMPTY_ROLLOVERS, minimum=0)
    if not has_activity and prev_empty >= cap:
        return (True, snap)
    return (False, snap)


def _valve_resolve_rollover_model(track: str, stats: dict | None) -> str:
    """Preserve source model tier on self-rollover; pin coordination_dec1 to gemini-4-neon-high."""
    if _valve_sanitize_track(track).lower() == "coordination_dec1":
        return "gemini-4-neon-high"
    m = str((stats or {}).get("model") or "").strip()
    if m and "claude" not in m.lower():
        return m
    return ""


def _valve_active_tasks(payload: dict, cid: str, now: float | None = None) -> int:
    """Count active background tasks / subagents / swarm workers for cid (0 == quiescent)."""
    n = 0
    for k in ("activeTasks", "active_tasks", "backgroundTasks", "runningTasks", "activeSubagents"):
        v = payload.get(k)
        if isinstance(v, bool):
            n += int(v)
        elif isinstance(v, (int, float)):
            n += int(v)
        elif isinstance(v, (list, dict)):
            n += len(v)
    cur_now = float(time.time() if now is None else now)
    try:
        brain = _resolve_brain_root(str(payload.get("transcriptPath") or ""))
        if brain and cid:
            sysgen = brain / cid / ".system_generated"
            sub = sysgen / "subagents"
            if sub.is_dir():
                for f in sub.glob("*.json"):
                    try:
                        raw_sub = f.read_text(encoding="utf-8", errors="ignore")[:16384]
                        if "SUBAGENT_STATE_ALIVE" not in raw_sub:
                            continue
                        sub_cid = f.stem
                        try:
                            sdata = json.loads(raw_sub)
                            if isinstance(sdata, dict):
                                sub_cid = str(
                                    sdata.get("conversationId") or sdata.get("conversation_id") or f.stem
                                ).strip() or f.stem
                        except Exception:
                            pass
                        sub_tp = brain / sub_cid / ".system_generated" / "logs" / "transcript.jsonl"
                        if not _valve_subagent_is_idle(sub_tp, cur_now):
                            n += 1
                    except OSError:
                        continue
            mp = sysgen / "swarm" / "members.json"
            if mp.is_file():
                members = (json.loads(mp.read_text(encoding="utf-8")) or {}).get("members") or {}
                coord = any(
                    isinstance(m, dict) and m.get("role") == "coordinator" and m.get("conversation_id") == cid
                    for m in members.values()
                )
                if coord:
                    for m in members.values():
                        if (
                            isinstance(m, dict)
                            and m.get("role") == "worker"
                            and not m.get("killed")
                            and str(m.get("phase") or "").upper()
                            not in ("KILLED", "STOPPED", "DONE", "WAITING", "IDLE", "")
                        ):
                            n += 1
    except Exception:
        pass
    return n


def _valve_git_index_locked(workspace: str) -> bool:
    try:
        p = Path(workspace).resolve()
        for d in (p, *p.parents):
            g = d / ".git"
            if g.is_dir():
                return (g / "index.lock").exists()
            if g.is_file():
                return False
    except Exception:
        pass
    return False


def _valve_ls_endpoint(cid: str) -> dict | None:
    """Return {'address','csrf_token'} from env or a live (<24h) ls_endpoints.json entry."""
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    if addr:
        return {"address": addr, "csrf_token": os.environ.get("ANTIGRAVITY_CSRF_TOKEN", ""), "from_env": True}
    try:
        data = json.loads((_valve_state_dir() / "ls_endpoints.json").read_text(encoding="utf-8"))
        now = time.time()
        for e in ((data.get("by_cid") or {}).get(cid), data.get("latest")):
            if isinstance(e, dict) and e.get("address") and (now - float(e.get("updated_epoch") or 0)) < 86_400:
                return {"address": str(e["address"]), "csrf_token": str(e.get("csrf_token") or ""), "from_env": False}
    except Exception:
        pass
    return None


def _valve_resolve_bin(env_name: str, name: str) -> str | None:
    env_bin = os.environ.get(env_name, "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin
    found = shutil.which(name)
    if found:
        return found
    cand = Path.home() / ".local" / "bin" / name
    return str(cand) if cand.is_file() else None


def _valve_try_lock(lock: Path) -> bool:
    """Atomic O_EXCL lock; steals locks older than VALVE_LOCK_FRESH_SECS. False if in flight."""
    lock.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(str(lock), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(f"{os.getpid()} {int(time.time())}\n")
            return True
        except FileExistsError:
            try:
                if (time.time() - lock.stat().st_mtime) < VALVE_LOCK_FRESH_SECS:
                    return False
                lock.unlink()
            except FileNotFoundError:
                continue
            except OSError:
                return False
    return False


def _valve_cap_mission(text: str, limit: int = VALVE_MISSION_MAX_CHARS) -> str:
    clean = str(text or "").strip()
    if not clean:
        return ""
    if len(clean) <= limit:
        return clean
    return clean[: max(0, limit - 3)].rstrip() + "..."


def _valve_extract_mission(track: str, transcript_path: str) -> str:
    """Resolve NEXT_ACTION (--mission) from track artifacts or transcript tail (<=1200 chars)."""
    try:
        tdir = _valve_waterfall_root() / track if track else None
        if tdir and tdir.is_dir():
            for fname in ("ACTIVE_MISSION.md", "NEXT_ACTION"):
                fp = tdir / fname
                if fp.is_file():
                    txt = _valve_cap_mission(fp.read_text(encoding="utf-8", errors="ignore"))
                    if txt:
                        return txt
            cp = tdir / "LATEST_TURN0_CRYSTAL.md"
            if cp.is_file():
                lines = cp.read_text(encoding="utf-8", errors="ignore").splitlines()
                in_sec = False
                sec_lines: list[str] = []
                for ln in lines:
                    st = ln.strip()
                    if st.startswith("### Immediate Next Action"):
                        in_sec = True
                        continue
                    if in_sec:
                        if st == "---" or st.startswith("#"):
                            break
                        sec_lines.append(ln)
                txt = _valve_cap_mission("\n".join(sec_lines))
                if txt:
                    return txt
    except Exception:
        pass
    events = _valve_read_tail_events(transcript_path)
    for obj in reversed(events):
        if obj.get("type") in ("PLANNER_RESPONSE", "USER_INPUT"):
            c = _valve_cap_mission(str(obj.get("content") or ""))
            if c:
                return c
    return ""


def _valve_shadow_pour(payload: dict, cid: str, track: str, ctx_tok: int, now: float) -> bool:
    """Stage 1: $0 local shadow crystal via wm-waterfall shadow-draft (wm-handoff fallback).

    Writes DRAFT_SHADOW_CRYSTAL.md + DRAFT_SHADOW_META.json (or SHADOW_CRYSTAL.md fallback)
    detached; debounced to >=300s OR +10k tokens.
    """
    tp = str(payload.get("transcriptPath") or "")
    if not tp or not Path(tp).is_file():
        return False
    san = _valve_san(cid) or "default"
    sdir = _valve_state_dir()
    stamp = sdir / f"valve_shadow_{san}.json"
    try:
        prev = json.loads(stamp.read_text(encoding="utf-8"))
        if (
            (now - float(prev.get("ts") or 0)) < VALVE_SHADOW_DEBOUNCE_SECS
            and (ctx_tok - int(prev.get("ctx") or 0)) < VALVE_SHADOW_DEBOUNCE_TOK
        ):
            return False
    except Exception:
        pass
    wf_bin = _valve_resolve_bin("WM_WATERFALL_BIN", "wm-waterfall")
    if wf_bin:
        track_dir = _valve_waterfall_root() / track
        track_dir.mkdir(parents=True, exist_ok=True)
        conv_arg = cid[:8] if len(cid) >= 8 else cid
        cmd = [wf_bin, "shadow-draft", "--track", track, "--conv", conv_arg]
        env = os.environ.copy()
        wf_root_env = os.environ.get("WM_WATERFALL_ROOT", "").strip()
        if wf_root_env:
            env["WM_WATERFALL_ROOT"] = wf_root_env
            env.setdefault("WM_WATERFALL_DIR", wf_root_env)
        _write_json_atomic(stamp, {"ts": now, "ctx": ctx_tok, "track": track})
        _spawn_detached(cmd, env=env)
        return True
    hb = _resolve_handoff_bin()
    if not hb:
        return False
    out = _valve_waterfall_root() / track / "SHADOW_CRYSTAL.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, "-S", hb, "--transcript", tp, "--out", str(out), "--no-waterfall"]
    cwd = str(payload.get("cwd") or "")
    if cwd and Path(cwd).is_dir():
        cmd.extend(["--cwd", cwd])
    _write_json_atomic(stamp, {"ts": now, "ctx": ctx_tok, "track": track})
    _spawn_detached(cmd)
    return True


def evaluate_lakshmi_valve(payload: dict, stats: dict, now: float) -> dict:
    """Run the AMBER/ORANGE valve stages for this Stop. Never raises, never blocks.

    Returns {"stage": ""|"amber_shadow"|"orange_rollover"|"orange_blocked", "reason": str,
             "track": str, "dry_run": bool}. WM_AUTO_WATERFALL=0 disables the whole valve.
    """
    res = {"stage": "", "reason": "", "track": "", "dry_run": False}
    try:
        if os.environ.get("WM_AUTO_WATERFALL", "").strip() == "0":
            res["reason"] = "disabled"
            return res
        ctx = int(stats.get("last_ctx") or 0)
        is_neon = "neon" in str(stats.get("model") or "").lower()
        amber = _valve_int_env("WM_VALVE_AMBER_THRESHOLD", VALVE_AMBER_TOK)
        orange = (
            _valve_int_env("WM_VALVE_NEON_ORANGE_THRESHOLD", VALVE_NEON_ORANGE_TOK)
            if is_neon
            else _valve_int_env("WM_VALVE_ORANGE_THRESHOLD", VALVE_ORANGE_TOK)
        )
        if ctx < amber and ctx < orange:
            return res
        cid = str(payload.get("conversationId") or "").strip()
        if not cid:
            res["reason"] = "no_cid"
            return res
        lifecycle = _valve_lifecycle(cid)
        track = _valve_resolve_track(cid, lifecycle, stats=stats, payload=payload)
        res["track"] = track
        dry = os.environ.get("WM_VALVE_DRY_RUN", "").strip() == "1"
        res["dry_run"] = dry

        block = ""
        if ctx >= orange:
            workspace = str((payload.get("workspacePaths") or [payload.get("cwd") or ""])[0] or "")
            reason_t = str(payload.get("terminationReason") or "")
            lock = _valve_state_dir() / f"rollover_inflight_{cid[:8]}.lock"
            ep = _valve_ls_endpoint(cid)
            if payload.get("fullyIdle") is False or reason_t not in ("NO_TOOL_CALL", ""):
                block = "not_idle"
            elif _valve_active_tasks(payload, cid, now=now) > 0:
                block = "active_tasks"
            elif workspace and _valve_git_index_locked(workspace):
                block = "git_index_lock"
            elif _valve_is_subagent_session(payload, str(payload.get("transcriptPath") or "")):
                block = "subagent_session"
            elif not track:
                block = "untracked_session"
            elif _valve_has_post_cpr_complete(cid, str(payload.get("transcriptPath") or "")):
                block = "post_cpr_complete"
            elif is_neon and _valve_has_pending_operator_question(str(payload.get("transcriptPath") or "")):
                block = "pending_operator_question"
            elif lifecycle.get("status") == "archived":
                block = "already_archived"
            elif lock.exists() and (now - lock.stat().st_mtime) < VALVE_LOCK_FRESH_SECS:
                block = "rollover_inflight"
            elif not ep:
                block = "no_ls_endpoint"
            zd_snap: dict = {}
            if not block:
                zd_blocked, zd_snap = _valve_check_zero_diff_breaker(track, workspace, is_neon=is_neon, now=now)
                if zd_blocked:
                    block = "zero_diff_rollover_cap"
            if not block:
                disp = _valve_resolve_bin("WM_SANGHA_DISPATCH_BIN", "wm-sangha-dispatch")
                cmd = [disp or "wm-sangha-dispatch", "self-rollover", "--source", cid, "--track", track]
                rollover_model = _valve_resolve_rollover_model(track, stats)
                if rollover_model:
                    cmd.extend(["--model", rollover_model])
                cwd = str(payload.get("cwd") or workspace or "")
                if cwd:
                    cmd.extend(["--workspace", cwd])
                mission = _valve_extract_mission(track, str(payload.get("transcriptPath") or ""))
                if mission:
                    cmd.extend(["--mission", mission])
                logp = _valve_state_dir() / "valve_rollover.log"
                if dry:
                    _valve_log(f"DRY-RUN ctx={ctx} cid8={cid[:8]} cmd: {' '.join(cmd)}")
                    res["stage"] = "orange_rollover"
                    return res
                if not disp:
                    block = "no_dispatch_bin"
                elif not _valve_try_lock(lock):
                    block = "rollover_inflight"
                else:
                    env = os.environ.copy()
                    wf_root_env = os.environ.get("WM_WATERFALL_ROOT", "").strip()
                    if wf_root_env:
                        env["WM_WATERFALL_ROOT"] = wf_root_env
                        env.setdefault("WM_WATERFALL_DIR", wf_root_env)
                    if ep and not ep.get("from_env"):
                        env["ANTIGRAVITY_LS_ADDRESS"] = ep["address"]
                        if ep.get("csrf_token"):
                            env["ANTIGRAVITY_CSRF_TOKEN"] = ep["csrf_token"]
                    if zd_snap:
                        _write_json_atomic(_valve_streak_path(track), {**zd_snap, "last_cid": cid})
                    _valve_log(f"SPAWN ctx={ctx} cid8={cid[:8]} cmd: {' '.join(cmd)}")
                    _spawn_detached(cmd, env=env, log_path=logp)
                    res["stage"] = "orange_rollover"
                    return res
            res["reason"] = block
            _valve_log(f"BLOCKED ctx={ctx} cid8={cid[:8]} reason={block}")
        # AMBER shadow (also runs when ORANGE is blocked so a fresh shadow crystal exists)
        if track and _valve_shadow_pour(payload, cid, track, ctx, now):
            res["stage"] = "orange_blocked" if block else "amber_shadow"
        elif block:
            res["stage"] = "orange_blocked"
        elif track:
            res["stage"] = "amber_shadow"  # zone state; shadow pour was debounced/unavailable
            res["reason"] = res["reason"] or "shadow_debounced"
        else:
            res["reason"] = res["reason"] or "untracked_session"
    except Exception as exc:  # pragma: no cover - fail-safe
        res["reason"] = f"error:{type(exc).__name__}"
    return res


KILL_REASON_ENUM = (
    "completed_cleanup",
    "idle_retired",
    "stalled_timeout",
    "error_abort",
    "context_cap_rollover",
    "operator_cancel",
    "policy_abort",
)


def classify_kill_reason(
    payload: dict | None,
    stats: dict | None = None,
    *,
    cpr_received: bool = False,
    retry_count: int = 0,
    max_ctx: int = 0,
    valve: dict | None = None,
    age_s: int = 0,
) -> str:
    """Return a mandatory structured kill_reason from KILL_REASON_ENUM."""
    p = payload if isinstance(payload, dict) else {}
    s = stats if isinstance(stats, dict) else {}
    explicit = str(p.get("kill_reason") or p.get("killReason") or "").strip().lower()
    if explicit in KILL_REASON_ENUM:
        return explicit

    raw = str(p.get("terminationReason") or p.get("reason") or p.get("status") or "").strip().upper()
    if any(tok in raw for tok in ("POLICY", "DENIED", "BLOCKED", "VIOLATION")):
        return "policy_abort"
    if any(tok in raw for tok in ("CANCEL", "OPERATOR", "SIGINT", "USER_ABORT", "ABORTED")):
        return "operator_cancel"
    if any(tok in raw for tok in ("TIMEOUT", "TIMED_OUT", "STALLED", "WATCHDOG")):
        return "stalled_timeout"
    if any(tok in raw for tok in ("ROLLOVER", "CONTEXT_CAP", "COMPACTION_CAP")):
        return "context_cap_rollover"
    if any(tok in raw for tok in ("ERROR", "FAIL", "CRASH", "EXCEPTION")):
        return "error_abort"

    if isinstance(valve, dict) and valve.get("stage") == "orange_rollover":
        return "context_cap_rollover"
    model_l = str(s.get("model") or p.get("model") or "").lower()
    is_neon = "neon" in model_l
    eff_max_ctx = max(int(max_ctx or 0), int(s.get("max_ctx") or 0), int(s.get("last_ctx") or 0))
    if not cpr_received and ((is_neon and eff_max_ctx >= 135_000) or eff_max_ctx >= 200_000):
        return "context_cap_rollover"

    if cpr_received:
        return "completed_cleanup"
    if retry_count > 0:
        return "error_abort"
    if age_s >= 300:
        return "stalled_timeout"
    return "idle_retired"


def main():
    host = "agy"
    args = sys.argv[1:]
    for i, a in enumerate(args):
        if a == "--host" and i + 1 < len(args):
            host = args[i + 1].strip().lower()
        elif a.startswith("--host="):
            host = a.split("=", 1)[1].strip().lower()

    if os.environ.get("WM_AGY_BENCH_VANILLA") == "1":
        sys.stdout.write("{}" if host == "cursor" else json.dumps({"decision": "allow"}))
        sys.stdout.flush()
        return

    if host == "cursor":
        try:
            payload = json.loads(sys.stdin.read() or "{}")
            now = time.time()
            roots = payload.get("workspace_roots")
            cwd = payload.get("cwd") or (roots[0] if isinstance(roots, list) and roots else "")
            conv_id = str(payload.get("conversation_id") or payload.get("session_id") or "")[:16]
            cpr_received = bool(payload.get("cpr_received"))
            retry_count = int(payload.get("retry_count") or 0)
            max_ctx = int(payload.get("max_ctx") or 0)
            duration_s = float(payload.get("duration_s") or 0.0)
            kill_reason = classify_kill_reason(
                payload,
                cpr_received=cpr_received,
                retry_count=retry_count,
                max_ctx=max_ctx,
            )
            rec = {
                "ts": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
                "ts_epoch": int(now),
                "host": "cursor",
                "conv_id": conv_id,
                "model": str(payload.get("model") or payload.get("model_id") or ""),
                "reason": str(payload.get("status") or ""),
                "loop_count": int(payload.get("loop_count") or 0),
                "cwd": str(cwd or ""),
                "kill_reason": kill_reason,
                "duration_s": round(max(0.0, duration_s), 1),
                "max_ctx": max(0, max_ctx),
                "cpr_received": cpr_received,
                "retry_count": max(0, retry_count),
            }
            TELEM_PATH.parent.mkdir(parents=True, exist_ok=True)
            with open(TELEM_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass
        sys.stdout.write("{}")
        sys.stdout.flush()
        return

    try:
        payload = json.loads(sys.stdin.read() or "{}")
        tp = payload.get("transcriptPath") or ""
        stats = summarize_tail(tp) if tp else None
        if stats:
            now = time.time()
            last_ts_epoch = stats.pop("_last_ts_epoch", None)
            surface = _detect_surface(tp)
            is_neon = "neon" in str(stats.get("model") or "").lower()
            last_ctx = int(stats.get("last_ctx") or 0)
            max_ctx = max(int(stats.get("max_ctx") or 0), int(payload.get("max_ctx") or 0), last_ctx)
            flips = int(stats.get("model_flips") or 0)
            try:
                budget_warn = int(os.environ.get("WM_UNCACHED_BUDGET_WARN") or "0")
            except Exception:
                budget_warn = 0
            regime, recommended_action = _classify_regime(
                last_ctx, is_neon, flips, int(stats.get("session_uncached") or 0), budget_warn
            )
            hit_pct_val = round(float(stats.get("last_hit_pct") or 0.0), 1)
            compactions_val = int(stats.get("compactions") or 0)
            cliff_tok = 135_000 if is_neon else 200_000
            age_s = max(0, int(now) - int(last_ts_epoch)) if last_ts_epoch is not None else 0
            portal_stable = (flips == 0) and (compactions_val == 0) and (last_ctx < 25_000 or hit_pct_val >= 85.0)
            if last_ctx >= cliff_tok or flips >= 2:
                ls_policy = "rollover"
            elif age_s >= 300 and last_ctx >= 60_000:
                ls_policy = "seal_idle"
            else:
                ls_policy = "hold"
            cid = str(payload.get("conversationId") or "")
            valve = None
            try:
                valve = evaluate_lakshmi_valve(payload, stats, now)
            except Exception:
                valve = None
            cpr_received = bool(payload.get("cpr_received")) or bool(stats.get("cpr_received"))
            if not cpr_received and cid:
                try:
                    cpr_received = _valve_has_post_cpr_complete(cid, tp)
                except Exception:
                    pass
            retry_count = max(int(stats.get("retry_count") or 0), int(payload.get("retry_count") or 0))
            duration_s = (
                float(payload["duration_s"])
                if payload.get("duration_s") is not None
                else float(stats.get("duration_s") or 0.0)
            )
            kill_reason = classify_kill_reason(
                payload,
                stats,
                cpr_received=cpr_received,
                retry_count=retry_count,
                max_ctx=max_ctx,
                valve=valve,
                age_s=age_s,
            )
            rec = {
                "ts": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
                "ts_epoch": int(now),
                "conv_id": cid[:16],
                "surface": surface,
                "regime": regime,
                "reason": str(payload.get("terminationReason") or ""),
                "cwd": str(payload.get("cwd") or ""),
                "portal_kv_prefix_stable": portal_stable,
                "lazysweep_policy": ls_policy,
                "kill_reason": kill_reason,
                "duration_s": round(max(0.0, duration_s), 1),
                "max_ctx": max(0, max_ctx),
                "cpr_received": cpr_received,
                "retry_count": max(0, retry_count),
                **stats,
            }
            if is_neon:
                rec["neon_warn"] = last_ctx >= 115_000
                rec["neon_rollover_recommended"] = last_ctx >= 135_000
            TELEM_PATH.parent.mkdir(parents=True, exist_ok=True)
            with open(TELEM_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            try:
                _maybe_auto_crystal(payload, stats, now)
            except Exception:
                pass
            try:
                _write_vitals(payload, stats, surface, regime, recommended_action, now, last_ts_epoch, valve)
            except Exception:
                pass
            try:
                _emit_swarm_stop_beacon(payload, stats, now)
            except Exception:
                pass
            try:
                _update_router_bandit(payload, stats, regime, now)
            except Exception:
                pass
            pre200k_thresh = 190_000 if is_neon else 195_000
            is_untracked = isinstance(valve, dict) and (
                valve.get("reason") == "untracked_session"
                or (not valve.get("track") and valve.get("reason") not in ("disabled", "subagent_session"))
            )
            if is_untracked and last_ctx >= pre200k_thresh:
                model_tag = "Neon" if is_neon else "Hydrogen"
                stage_tag = "CROSSED 200K" if last_ctx >= 200_000 else "PRE-200K"
                cid8 = str(payload.get("conversationId") or "")[:8]
                _valve_log(f"UNTRACKED_PRE200K_ALERT ctx={last_ctx} cid8={cid8} model={model_tag.lower()}")
                sys.stdout.write(
                    json.dumps(
                        {
                            "decision": "allow",
                            "systemMessage": (
                                f"🚨 Pre-200k 2× Billing Cliff ({stage_tag} ~{last_ctx / 1000:.0f}k/200k · {model_tag} · UNTRACKED): "
                                "Auto-rollover is inactive on untracked sessions — run `/compact` or `wm-handoff` → fresh chat NOW before 2× billing!"
                            ),
                        },
                        ensure_ascii=False,
                    )
                )
                sys.stdout.flush()
                return
    except Exception:
        pass
    sys.stdout.write(json.dumps({"decision": "allow"}))
    sys.stdout.flush()


if __name__ == "__main__":
    main()
