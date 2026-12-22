#!/usr/bin/env python3
"""
Portable (macOS + Linux) AGY PostInvocation Zero-Token Longevity HUD (v4.4.0):
Renders inline `metadata.user_markdown` alerts with `"systemMessage": ""` (0 model
tokens, 0 prefix-cache impact) when a session hits key cache/context milestones:
  - Model-flip cache eviction (>=50k uncached burn across all surfaces: App, IDE, CLI)
  - 120k context watch & 200k context cliff (App/IDE, where statusLine isn't visible)
  - Cold resume cache miss (<50% hit at >=80k ctx, >=50k uncached)

Fast stat-cached tail seek (<15ms, stdlib-only). 100% fail-open to `{}`.
"""

import json
import os
import re
import stat as stat_mod
import sys
import time
from datetime import datetime
from pathlib import Path

STATE_DIR = Path(os.environ.get("WM_HOOK_STATE_DIR", "/tmp/agy-hook-state"))
_CONV_ID_SANITIZE_RE = re.compile(r"[^a-zA-Z0-9_-]")


def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False))
    sys.stdout.flush()


def _write_json_atomic(path: Path, payload_obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(payload_obj, fh)
    os.replace(tmp, path)


def _write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _resolve_active_track() -> str:
    wf_root = Path(
        os.environ.get("WM_WATERFALL_ROOT")
        or os.environ.get("WM_WATERFALL_DIR")
        or str(Path.home() / ".local" / "share" / "whitemagic" / "waterfall")
    )
    best_track = ""
    best_mtime = -1.0
    try:
        if wf_root.is_dir():
            for cfile in wf_root.glob("*/LATEST_TURN0_CRYSTAL.md"):
                try:
                    mt = cfile.stat().st_mtime
                    if mt > best_mtime:
                        best_mtime = mt
                        best_track = cfile.parent.name
                except OSError:
                    continue
    except OSError:
        pass
    return best_track or "sangha_army_firecracker"


def _is_session_tracked(conv_id: str) -> bool:
    """Return True if conv_id is bound to an active waterfall track (auto-rollover eligible)."""
    if os.environ.get("WM_VALVE_TRACK", "").strip():
        return True
    cid = str(conv_id or "").strip().lower()
    if not cid:
        return False
    wf_root = Path(
        os.environ.get("WM_WATERFALL_ROOT")
        or os.environ.get("WM_WATERFALL_DIR")
        or str(Path.home() / ".local" / "share" / "whitemagic" / "waterfall")
    )
    try:
        if wf_root.is_dir():
            for d in wf_root.iterdir():
                if not d.is_dir():
                    continue
                ab = d / "active_binding.json"
                if not ab.is_file():
                    continue
                try:
                    abd = json.loads(ab.read_text(encoding="utf-8", errors="ignore"))
                    if isinstance(abd, dict):
                        for k in ("active_conv", "conv_id"):
                            val = str(abd.get(k) or "").strip().lower()
                            if val and (val == cid or (len(val) >= 8 and cid.startswith(val)) or (len(cid) >= 8 and val.startswith(cid))):
                                return True
                except Exception:
                    continue
    except Exception:
        pass
    return False


def _extract_cwd(payload: dict) -> str:
    cwd = str(payload.get("cwd") or "").strip()
    if cwd:
        return cwd
    for key in ("workspacePaths", "workspace_paths", "workspaceRoots", "workspace_roots"):
        val = payload.get(key)
        if isinstance(val, list):
            for item in val:
                if isinstance(item, str) and item.strip():
                    return item.strip()
    try:
        return os.getcwd()
    except OSError:
        return "."


def _parse_int_env(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        val = int(float(raw))
        return val if val > 0 else default
    except ValueError:
        return default


def _probe_ls_rss_mb() -> float:
    """Fast (<10ms, fail-open) /proc scan for total Antigravity LS / agy server RSS in MiB."""
    proc_root = (os.environ.get("WM_PROC_ROOT") or "").strip() or "/proc"
    if not os.path.isdir(proc_root):
        return 0.0
    try:
        page_size = os.sysconf("SC_PAGESIZE")
    except (AttributeError, ValueError, OSError):
        page_size = 4096

    self_pid = os.getpid()
    total_mb = 0.0
    try:
        for entry in os.scandir(proc_root):
            name = entry.name
            if not name.isdigit():
                continue
            pid = int(name)
            if pid == self_pid:
                continue
            pid_dir = f"{proc_root}/{name}"
            try:
                fd = os.open(f"{pid_dir}/comm", os.O_RDONLY)
                try:
                    comm = os.read(fd, 128).decode("utf-8", "replace").strip().lower()
                finally:
                    os.close(fd)
                if not (comm.startswith("language_server") or comm in ("agy", "agy-server", "antigravity-server", "agy_server")):
                    continue

                fd_c = os.open(f"{pid_dir}/cmdline", os.O_RDONLY)
                try:
                    raw_cmd = os.read(fd_c, 4096)
                finally:
                    os.close(fd_c)
                if not raw_cmd:
                    continue
                parts = [p.decode("utf-8", "replace") for p in raw_cmd.split(b"\x00") if p]
                if not parts:
                    continue
                cmd_l = " ".join(parts).lower()
                if "wm-shared-server" in cmd_l or "pytest" in cmd_l:
                    continue
                exe_base = Path(parts[0]).name.lower()

                matched = False
                if comm.startswith("language_server") or exe_base.startswith("language_server"):
                    matched = any(tok in cmd_l for tok in ("antigravity", "agy", "--app_data_dir", "--cloud_code_endpoint"))
                elif comm in ("agy-server", "antigravity-server", "agy_server") or exe_base.startswith(
                    ("agy-server", "antigravity-server", "agy_server")
                ):
                    matched = True
                elif comm == "agy" or exe_base == "agy":
                    args_l = [a.lower() for a in parts[1:]]
                    if not any(a in ("help", "--help", "-h", "--version", "-v", "changelog") for a in args_l):
                        matched = any(
                            a in ("server", "--server", "shared-server", "--shared-server", "acp", "remote-control")
                            or a.startswith("--shared-server")
                            for a in args_l
                        )
                if not matched:
                    continue

                rss_mb = None
                try:
                    fd_s = os.open(f"{pid_dir}/statm", os.O_RDONLY)
                    try:
                        s_parts = os.read(fd_s, 128).decode("utf-8", "replace").split()
                    finally:
                        os.close(fd_s)
                    if len(s_parts) >= 2:
                        rss_mb = (int(s_parts[1]) * page_size) / (1024.0 * 1024.0)
                except (OSError, ValueError):
                    pass
                if rss_mb is None:
                    try:
                        fd_st = os.open(f"{pid_dir}/status", os.O_RDONLY)
                        try:
                            st_txt = os.read(fd_st, 4096).decode("utf-8", "replace")
                        finally:
                            os.close(fd_st)
                        for ln in st_txt.splitlines():
                            if ln.startswith("VmRSS:"):
                                rss_mb = int(ln.split()[1]) / 1024.0
                                break
                    except (OSError, ValueError, IndexError):
                        pass
                if rss_mb is not None:
                    total_mb += rss_mb
            except OSError:
                continue
    except Exception:
        return 0.0
    return round(total_mb, 1)


def classify_regime(
    cur_ctx: int,
    is_neon: bool,
    flip_count: int,
    tail_uncached: int,
    budget_warn: int,
) -> tuple[str, str]:
    budget_hit = budget_warn > 0 and tail_uncached >= budget_warn
    if cur_ctx >= 200_000 or budget_hit:
        return "critical", "STOP_AND_RESET"
    if (is_neon and cur_ctx >= 135_000) or (not is_neon and cur_ctx >= 185_000) or flip_count >= 2:
        return "stressed", "WRAP_AND_HANDOFF"
    if (is_neon and cur_ctx >= 115_000) or (not is_neon and cur_ctx >= 155_000) or flip_count == 1:
        return "conserving", "BATCH_AND_PIN"
    return "nominal", "CONTINUE"


def compute_ttl(t_last: float | None, now_epoch: int, ttl_window_sec: int = 180) -> tuple[int, str]:
    if t_last is None:
        rem = ttl_window_sec
    else:
        age = max(0, now_epoch - int(t_last))
        rem = max(0, ttl_window_sec - age)
    if rem >= max(120, ttl_window_sec * 2 // 3):
        state = "warm"
    elif rem >= 60:
        state = "cooling"
    elif rem > 0:
        state = "expiring"
    else:
        state = "cold"
    return rem, state


def evaluate_portal_kv_lazysweep(
    cur_ctx: int,
    hit_pct: float,
    t_last: float | None,
    now_epoch: int,
    checkpoints: int,
    flipped: bool,
    cliff_thresh: int,
) -> dict:
    """Jan 12 5-min TTL + PORTAL KV prefix-stability + LazySweep policy (zero eager compaction)."""
    ttl_5m_rem, ttl_5m_state = compute_ttl(t_last, now_epoch, ttl_window_sec=300)
    prefix_stable = (not flipped) and (checkpoints == 0) and (cur_ctx < 25_000 or hit_pct >= 85.0)
    if cur_ctx >= cliff_thresh or flipped:
        policy = "rollover"
    elif ttl_5m_rem == 0 and cur_ctx >= 60_000:
        policy = "seal_idle"
    else:
        policy = "hold"
    return {
        "ttl_5m_remaining_sec": ttl_5m_rem,
        "ttl_5m_state": ttl_5m_state,
        "portal_kv_prefix_stable": prefix_stable,
        "lazysweep_policy": policy,
    }


def format_mini_bar(
    cur_ctx: int,
    cliff_thresh: int,
    hit_pct: float,
    ttl_rem: int,
    flip_count: int,
    regime: str,
    is_cli: bool,
) -> str:
    denom = max(cliff_thresh, 1)
    filled = min(10, (cur_ctx * 10 + denom // 2) // denom)
    bar = ("▓" * filled) + ("░" * (10 - filled))
    ctx_k = (cur_ctx + 500) // 1000
    cliff_k = (cliff_thresh + 500) // 1000
    hit_i = int(hit_pct + 0.5)
    cockpit = "" if is_cli else " · [Open Cockpit](sidecar://whitemagic-agy-kit/wm-sidecar/)"
    return (
        f"Lakshmi `{regime}` `[{bar}]` `{ctx_k}k/{cliff_k}k` | "
        f"`hit {hit_i}%` | `ttl {ttl_rem}s` | `flips {flip_count}`{cockpit}"
    )


def analyze_tail(transcript_path: str):
    p = Path(transcript_path)
    st = p.stat()
    if not stat_mod.S_ISREG(st.st_mode):
        return None
    return p, st.st_size, st.st_mtime_ns


def _parse_iso_ts(val) -> float | None:
    if not val:
        return None
    try:
        return datetime.fromisoformat(str(val).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def parse_tail_metrics(p: Path, sz: int):
    with open(p, "rb") as f:
        if sz > 49152:
            f.seek(sz - 49152)
        chunk = f.read().decode("utf-8", errors="replace")

    checkpoints = 0
    responses = []
    for line in chunk.splitlines():
        if not line.startswith("{"):
            continue
        if '"CHECKPOINT"' in line:
            try:
                if json.loads(line).get("type") == "CHECKPOINT":
                    checkpoints += 1
            except Exception:
                pass
            continue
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
        if unc + cac <= 0:
            continue
        responses.append(
            {
                "unc": unc,
                "cac": cac,
                "ctx": unc + cac,
                "model": str(o.get("model") or ""),
                "step": o.get("step_index"),
                "ts": _parse_iso_ts(o.get("created_at") or o.get("timestamp")),
            }
        )
    tail_uncached = sum(r["unc"] for r in responses)
    return checkpoints, responses[-2:], tail_uncached


def main():
    if os.environ.get("WM_AGY_BENCH_VANILLA") == "1" or os.environ.get("WM_LONGEVITY_HUD_OFF") == "1":
        emit({})
        return
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except Exception:
        emit({})
        return

    tp = str(payload.get("transcriptPath") or "")
    conv_id = str(payload.get("conversationId") or "default")
    if not tp:
        emit({})
        return

    try:
        info = analyze_tail(tp)
        if not info:
            emit({})
            return
        p, sz, mtime_ns = info

        STATE_DIR.mkdir(parents=True, exist_ok=True)
        sf = STATE_DIR / f"hud_{_CONV_ID_SANITIZE_RE.sub('', conv_id)[:20] or 'default'}.json"
        state = {}
        if sf.is_file():
            try:
                state = json.loads(sf.read_text(encoding="utf-8"))
            except Exception:
                state = {}

        if state.get("path") == str(p) and state.get("sz") == sz and state.get("mtime_ns") == mtime_ns:
            emit({})
            return

        checkpoints, last_two, tail_uncached = parse_tail_metrics(p, sz)
        state["path"] = str(p)
        state["sz"] = sz
        state["mtime_ns"] = mtime_ns

        if not last_two:
            _write_json_atomic(sf, state)
            emit({})
            return

        last_pr = last_two[-1]
        prev_pr = last_two[-2] if len(last_two) == 2 else None
        unc = last_pr["unc"]
        cac = last_pr["cac"]
        cur_ctx = last_pr["ctx"]
        hit_pct = 100.0 * cac / max(cur_ctx, 1)
        cur_model = last_pr["model"]
        prev_model = prev_pr["model"] if prev_pr else ""
        cur_inv = int(payload.get("invocationNum") or 0)
        raw_step = last_pr.get("step")
        step_key = str(raw_step) if raw_step is not None else f"inv:{cur_inv}:{sz}"
        t_prev = prev_pr.get("ts") if prev_pr else None
        t_last = last_pr.get("ts")
        idle_secs = int(t_last - t_prev) if (t_prev is not None and t_last is not None and t_last > t_prev) else 0

        is_neon = "neon" in cur_model.lower()
        warn_thresh = 115_000 if is_neon else 155_000
        cliff_thresh = 135_000 if is_neon else 200_000
        reset_thresh = 95_000 if is_neon else 120_000

        # Reset context-threshold flags after compaction or context shrink
        prev_epoch = int(state.get("epoch") or 0)
        if checkpoints > prev_epoch:
            state["warned_120k"] = False
            state["warned_200k"] = False
            state["warned_pre200k"] = False
            state["warned_budget"] = False
            state["warned_rollover"] = False
            state["flip_count"] = 0
            state["flip_unc_total"] = 0
            state["last_regime"] = "nominal"
            state["pulsed_regimes"] = ""
            state["pulsed_rollover"] = False
            state["pulsed_pre200k"] = False
        elif cur_ctx < reset_thresh:
            state["warned_120k"] = False
            state["warned_200k"] = False
            state["warned_pre200k"] = False
            state["warned_rollover"] = False
            state["pulsed_regimes"] = ""
            state["pulsed_rollover"] = False
            state["pulsed_pre200k"] = False
        state["epoch"] = max(prev_epoch, checkpoints)

        is_cli = "antigravity-cli" in tp
        hud_cli_full = os.environ.get("WM_LONGEVITY_HUD_CLI") == "1"
        flipped = bool(prev_model and cur_model and prev_model != cur_model)
        alerts = []

        handoff_dir = Path(os.environ.get("WM_HANDOFF_CACHE_DIR") or str(Path.home() / ".cache" / "wm-handoff"))
        san_id = _CONV_ID_SANITIZE_RE.sub("", conv_id)[:20] or "default"
        crystal_path = handoff_dir / f"latest_{san_id}.md"
        has_crystal = crystal_path.is_file()
        crystal_hint = f" Crystal ready: `{crystal_path}` (`wm-reset`)." if has_crystal else ""
        crystal_short = " Crystal ready (`wm-reset`)." if has_crystal else ""

        # 1. Model-flip cache eviction / Orchestrator ping-pong alert (all surfaces)
        if flipped and unc >= 50_000 and step_key != state.get("last_flip_step"):
            flip_count = int(state.get("flip_count") or 0) + 1
            flip_unc_total = int(state.get("flip_unc_total") or 0) + unc
            state["flip_count"] = flip_count
            state["flip_unc_total"] = flip_unc_total
            if flip_count >= 2 and (cur_ctx >= 99_000 or flip_unc_total >= 300_000):
                alerts.append(
                    f"⚡ **Orchestrator Ping-Pong Alert** ({flip_count} flips · ~{flip_unc_total / 1000:.0f}k uncached burned): "
                    f"Pin single-model Hydrogen, run `/compact`, or reset via `wm-reset`.{crystal_hint}"
                )
            else:
                alerts.append(
                    f"⚡ **Model Flip Cache Eviction** (`{prev_model}` → `{cur_model}`): "
                    f"burned **~{unc / 1000:.0f}k uncached tok** ({hit_pct:.0f}% hit). "
                    "Pin a single model (`Gemini 4 Hydrogen`) on >80k sessions."
                )
            state["last_flip_step"] = step_key

        # 2. App/IDE context thresholds & cold-resume misses (CLI already renders statusLine)
        if (not is_cli) or hud_cli_full:
            if cur_ctx >= cliff_thresh and not state.get("warned_200k"):
                if is_neon:
                    alerts.append(
                        f"🔴 **Neon Rollover Target (~{cur_ctx / 1000:.0f}k tok · {hit_pct:.0f}% cache hit):** "
                        f"Neon KV TTL decays fast past 135k. Run `/compact` or `wm-handoff` → fresh chat now.{crystal_short}"
                    )
                else:
                    alerts.append(
                        f"🔴 **Context Cliff (~{cur_ctx / 1000:.0f}k tok · {hit_pct:.0f}% cache hit):** "
                        f"High re-prefill cost on any idle gap. Run `/compact` or `wm-handoff` soon.{crystal_short}"
                    )
                state["warned_200k"] = True
                state["warned_120k"] = True
            elif cur_ctx >= warn_thresh and not state.get("warned_120k"):
                if is_neon:
                    alerts.append(
                        f"🟡 **Neon Context Watch (~{cur_ctx / 1000:.0f}k tok · {hit_pct:.0f}% cache hit):** "
                        f"Approaching 135k Neon rollover target. Keep turns <60s TTL or prepare `wm-handoff`.{crystal_short}"
                    )
                else:
                    alerts.append(
                        f"🟡 **Context Watch (~{cur_ctx / 1000:.0f}k tok · {hit_pct:.0f}% cache hit):** "
                        f"Hydrogen 170k ceiling — hand off via `wm-fleet immortal` or `wm-waterfall pour` + `wm-sangha-dispatch self-rollover` before the 200k cliff.{crystal_short}"
                    )
                state["warned_120k"] = True

            pre200k_thresh = 190_000 if is_neon else 195_000
            if cur_ctx >= pre200k_thresh and not state.get("warned_pre200k"):
                tracked = _is_session_tracked(conv_id)
                model_tag = "Neon" if is_neon else "Hydrogen"
                stage_tag = "CROSSED 200K" if cur_ctx >= 200_000 else "PRE-200K"
                if not tracked:
                    alerts.append(
                        f"🚨 **Pre-200k 2× Billing Cliff ({stage_tag} ~{cur_ctx / 1000:.0f}k/200k · {model_tag} · UNTRACKED):** "
                        f"Auto-rollover is inactive on untracked sessions — run `/compact` or `wm-handoff` → fresh chat NOW before 2× billing!{crystal_short}"
                    )
                else:
                    alerts.append(
                        f"🚨 **Pre-200k 2× Billing Cliff ({stage_tag} ~{cur_ctx / 1000:.0f}k/200k · {model_tag}):** "
                        f"Finish current step and stop cleanly before crossing 200k 2× billing.{crystal_short}"
                    )
                state["warned_pre200k"] = True

            last_cold_inv = int(state.get("last_cold_inv", -99))
            if (
                not flipped
                and cur_ctx >= 80_000
                and hit_pct < 50.0
                and unc >= 50_000
                and (cur_inv - last_cold_inv) >= 5
            ):
                if idle_secs >= 180:
                    alerts.append(
                        f"❄️ **Cold Resume After Idle (~{cur_ctx / 1000:.0f}k tok · {hit_pct:.0f}% hit · idle {idle_secs // 60}m):** "
                        f"Exceeded 180s cache TTL and re-prefilled ~{unc / 1000:.0f}k uncached tok. Run `wm-handoff` / `/compact` before stepping away at >=100k.{crystal_short}"
                    )
                else:
                    alerts.append(
                        f"❄️ **Cold Cache Miss (~{cur_ctx / 1000:.0f}k tok · {hit_pct:.0f}% hit):** "
                        f"Re-prefilled ~{unc / 1000:.0f}k uncached tok. Use `wm-handoff` before resuming idle sessions.{crystal_short}"
                    )
                state["last_cold_inv"] = cur_inv

        # 3. Pre-spend uncached-burn budget rail (otari-inspired; opt-in via WM_UNCACHED_BUDGET_WARN)
        try:
            budget_warn = int(os.environ.get("WM_UNCACHED_BUDGET_WARN") or "0")
        except Exception:
            budget_warn = 0
        if budget_warn > 0 and tail_uncached >= budget_warn and not state.get("warned_budget"):
            alerts.append(
                f"💰 **Uncached Budget Rail (~{tail_uncached / 1000:.0f}k / {budget_warn / 1000:.0f}k uncached tok):** "
                f"Pre-spend threshold reached. Pin Hydrogen or run `wm-handoff` → fresh chat.{crystal_short}"
            )
            state["warned_budget"] = True

        # 4. Lakshmi homeostatic regime classification + atomic vitals write
        now_epoch = int(time.time())
        flip_count_cur = int(state.get("flip_count") or 0)
        regime, recommended_action = classify_regime(
            cur_ctx, is_neon, flip_count_cur, tail_uncached, budget_warn
        )
        ttl_rem, ttl_state = compute_ttl(t_last, now_epoch)
        portal_meta = evaluate_portal_kv_lazysweep(
            cur_ctx, hit_pct, t_last, now_epoch, checkpoints, flipped, cliff_thresh
        )
        ls_rss_mb = _probe_ls_rss_mb()
        shared_server_enabled = os.environ.get("AGY_ENABLE_SHARED_SERVER", "").strip() == "1"
        rss_warn_mb = _parse_int_env("WM_AGY_RSS_WARN_MB", 2048)
        ls_rss_high = ls_rss_mb >= rss_warn_mb
        rss_suffix = f" [LS RSS WARN: {int(round(ls_rss_mb))} MiB]" if ls_rss_high else ""
        if not ls_rss_high and ls_rss_mb < (rss_warn_mb * 0.85):
            state["warned_ls_rss"] = False

        vitals = {
            "schema": "lakshmi-vitals/1.0",
            "ts_epoch": now_epoch,
            "surface": "cli" if is_cli else "ide",
            "conv_id": conv_id,
            "model": cur_model,
            "regime": regime,
            "ctx_tok": cur_ctx,
            "warn_tok": warn_thresh,
            "cliff_tok": cliff_thresh,
            "long_ctx_200k": cur_ctx >= 200_000,
            "cache_hit_pct": round(hit_pct, 1),
            "ttl_remaining_sec": ttl_rem,
            "ttl_state": ttl_state,
            "ttl_5m_remaining_sec": portal_meta["ttl_5m_remaining_sec"],
            "ttl_5m_state": portal_meta["ttl_5m_state"],
            "portal_kv_prefix_stable": portal_meta["portal_kv_prefix_stable"],
            "lazysweep_policy": portal_meta["lazysweep_policy"],
            "model_flips": flip_count_cur,
            "flip_locked": flip_count_cur >= 2,
            "uncached_session": tail_uncached,
            "recommended_action": recommended_action,
            "crystal_path": str(crystal_path) if has_crystal else "",
            "ls_rss_mb": ls_rss_mb,
            "shared_server_enabled": shared_server_enabled,
        }
        try:
            _write_json_atomic(handoff_dir / f"vitals_{san_id}.json", vitals)
            _write_json_atomic(handoff_dir / "vitals.json", vitals)
            from stop_telemetry import gc_stale_vitals
            gc_stale_vitals(handoff_dir, active_conv_id=conv_id, now_epoch=float(now_epoch))
        except Exception:
            pass

        # 5. Cache-safe AI interoception pulse + autonomous self-rollover trigger at >=160k or critical
        prev_regime = str(state.get("last_regime") or "nominal")
        pulsed_set = {x for x in str(state.get("pulsed_regimes") or "").split(",") if x}
        pulse_env = os.environ.get("WM_LAKSHMI_AI_PULSE")
        if pulse_env == "0":
            pulse_eligible = False
        elif pulse_env == "1":
            pulse_eligible = regime in ("conserving", "stressed", "critical")
        else:
            pulse_eligible = regime in ("stressed", "critical")

        rollover_ready = cur_ctx >= 115_000 or regime in ("stressed", "critical")
        rollover_cmd = ""
        if rollover_ready:
            active_track = _resolve_active_track()
            cwd_val = _extract_cwd(payload)
            rollover_cmd = f'wm-sangha-dispatch self-rollover --source {san_id[:8]} --track {active_track} --workspace "{cwd_val}"'
            try:
                _write_text_atomic(handoff_dir / f"handoff_ready_{san_id}.txt", rollover_cmd + "\n")
            except Exception:
                pass
            if ((not is_cli) or hud_cli_full) and not state.get("warned_rollover"):
                alerts.append(
                    f"🔄 **Rollover Ready ({regime} ~{cur_ctx // 1000}k):** `wm-waterfall pour` + `{rollover_cmd}`"
                )
                state["warned_rollover"] = True

        if ls_rss_high and ((not is_cli) or hud_cli_full) and not alerts and not state.get("warned_ls_rss"):
            alerts.append(
                f"🟠 **Antigravity LS Memory High ({int(round(ls_rss_mb))} MiB >= {rss_warn_mb} MiB):** "
                "Inspect via `wm-shared-server status` and roll over heavy tabs via `wm-handoff`."
            )
        if ls_rss_high and alerts:
            state["warned_ls_rss"] = True

        ai_pulse = ""
        need_regime_pulse = pulse_eligible and regime != prev_regime and regime not in pulsed_set
        need_rollover_pulse = rollover_ready and not state.get("pulsed_rollover")
        pre200k_thresh = 190_000 if is_neon else 195_000
        need_pre200k_pulse = (
            cur_ctx >= pre200k_thresh
            and not state.get("pulsed_pre200k")
            and not _is_session_tracked(conv_id)
        )
        if pulse_env != "0" and (need_regime_pulse or need_rollover_pulse or need_pre200k_pulse):
            ctx_k = (cur_ctx + 500) // 1000
            hit_i = int(hit_pct + 0.5)
            ai_pulse = (
                f"[lakshmi:{regime} ctx={ctx_k}k hit={hit_i}% ttl={ttl_rem}s action={recommended_action}]"
            )
            if need_pre200k_pulse:
                ai_pulse += f" [PRE-200K UNTRACKED {ctx_k}k/200k: auto-rollover inactive; run /compact or open fresh chat before 2x billing]"
                state["pulsed_pre200k"] = True
            if rollover_ready and rollover_cmd:
                ai_pulse += f" wm-waterfall pour + self-rollover: {rollover_cmd}"
                state["pulsed_rollover"] = True
            pulsed_set.add(regime)
            state["pulsed_regimes"] = ",".join(sorted(pulsed_set))
        if ai_pulse and rss_suffix:
            ai_pulse += rss_suffix
        state["last_regime"] = regime

        _write_json_atomic(sf, state)

        if alerts:
            alerts.append(
                format_mini_bar(cur_ctx, cliff_thresh, hit_pct, ttl_rem, flip_count_cur, regime, is_cli) + rss_suffix
            )
            emit(
                {
                    "injectSteps": [
                        {
                            "systemMessage": {
                                "systemMessage": ai_pulse,
                                "metadata": {
                                    "user_markdown": "> " + "\n> ".join(alerts),
                                },
                            }
                        }
                    ],
                    "terminationBehavior": "",
                }
            )
            return
        if ai_pulse:
            emit(
                {
                    "injectSteps": [
                        {
                            "systemMessage": {
                                "systemMessage": ai_pulse,
                                "metadata": {},
                            }
                        }
                    ],
                    "terminationBehavior": "",
                }
            )
            return
    except Exception:
        pass
    emit({})


if __name__ == "__main__":
    main()
