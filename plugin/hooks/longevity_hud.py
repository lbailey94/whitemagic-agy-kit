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
    if (is_neon and cur_ctx >= 120_000) or (not is_neon and cur_ctx >= 180_000) or flip_count >= 2:
        return "stressed", "WRAP_AND_HANDOFF"
    if (is_neon and cur_ctx >= 100_000) or (not is_neon and cur_ctx >= 120_000) or flip_count == 1:
        return "conserving", "BATCH_AND_PIN"
    return "nominal", "CONTINUE"


def compute_ttl(t_last: float | None, now_epoch: int) -> tuple[int, str]:
    if t_last is None:
        rem = 300
    else:
        age = max(0, now_epoch - int(t_last))
        rem = max(0, 300 - age)
    if rem >= 240:
        state = "warm"
    elif rem >= 60:
        state = "cooling"
    elif rem > 0:
        state = "expiring"
    else:
        state = "cold"
    return rem, state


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
        warn_thresh = 100_000 if is_neon else 120_000
        cliff_thresh = 120_000 if is_neon else 200_000
        reset_thresh = 80_000 if is_neon else 90_000

        # Reset context-threshold flags after compaction or context shrink
        prev_epoch = int(state.get("epoch") or 0)
        if checkpoints > prev_epoch:
            state["warned_120k"] = False
            state["warned_200k"] = False
            state["warned_budget"] = False
            state["warned_rollover"] = False
            state["flip_count"] = 0
            state["flip_unc_total"] = 0
            state["last_regime"] = "nominal"
            state["pulsed_regimes"] = ""
            state["pulsed_rollover"] = False
        elif cur_ctx < reset_thresh:
            state["warned_120k"] = False
            state["warned_200k"] = False
            state["warned_rollover"] = False
            state["pulsed_regimes"] = ""
            state["pulsed_rollover"] = False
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
                        f"Neon KV TTL decays fast past 120k. Run `/compact` or `wm-handoff` → fresh chat now.{crystal_short}"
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
                        f"Approaching 120k Neon rollover target. Keep turns <30s TTL or prepare `wm-handoff`.{crystal_short}"
                    )
                else:
                    alerts.append(
                        f"🟡 **Context Watch (~{cur_ctx / 1000:.0f}k tok · {hit_pct:.0f}% cache hit):** "
                        f"Run `/compact` or `wm-handoff` before stepping away >5m.{crystal_short}"
                    )
                state["warned_120k"] = True

            last_cold_inv = int(state.get("last_cold_inv", -99))
            if (
                not flipped
                and cur_ctx >= 80_000
                and hit_pct < 50.0
                and unc >= 50_000
                and (cur_inv - last_cold_inv) >= 5
            ):
                if idle_secs >= 300:
                    alerts.append(
                        f"❄️ **Cold Resume After Idle (~{cur_ctx / 1000:.0f}k tok · {hit_pct:.0f}% hit · idle {idle_secs // 60}m):** "
                        f"Re-prefilled ~{unc / 1000:.0f}k uncached tok. Use `wm-handoff` before resuming idle sessions.{crystal_short}"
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
            "model_flips": flip_count_cur,
            "flip_locked": flip_count_cur >= 2,
            "uncached_session": tail_uncached,
            "recommended_action": recommended_action,
            "crystal_path": str(crystal_path) if has_crystal else "",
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

        rollover_ready = cur_ctx >= 160_000 or regime == "critical"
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
                    f"🔄 **Self-Rollover Ready:** `self-rollover: {rollover_cmd}` (run via native `run_command` w/ `ANTIGRAVITY_LS_ADDRESS`)."
                )
                state["warned_rollover"] = True

        ai_pulse = ""
        need_regime_pulse = pulse_eligible and regime != prev_regime and regime not in pulsed_set
        need_rollover_pulse = rollover_ready and not state.get("pulsed_rollover")
        if pulse_env != "0" and (need_regime_pulse or need_rollover_pulse):
            ctx_k = (cur_ctx + 500) // 1000
            hit_i = int(hit_pct + 0.5)
            ai_pulse = (
                f"[lakshmi:{regime} ctx={ctx_k}k hit={hit_i}% ttl={ttl_rem}s action={recommended_action}]"
            )
            if rollover_ready and rollover_cmd:
                ai_pulse += f" self-rollover: {rollover_cmd}"
                state["pulsed_rollover"] = True
            pulsed_set.add(regime)
            state["pulsed_regimes"] = ",".join(sorted(pulsed_set))
        state["last_regime"] = regime

        _write_json_atomic(sf, state)

        if alerts:
            alerts.append(
                format_mini_bar(cur_ctx, cliff_thresh, hit_pct, ttl_rem, flip_count_cur, regime, is_cli)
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
