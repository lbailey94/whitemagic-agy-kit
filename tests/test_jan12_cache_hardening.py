#!/usr/bin/env python3
"""Tests for Jan 12 Cache-Wall Hardening:
1. Offset-0 immutability & zero eager compaction (wm-waterfall LazySweep + spine preservation)
2. LazySweep + PORTAL KV 5-min TTL telemetry (longevity_hud.py + stop_telemetry.py)
3. Async >180s (>3 min) TTL-cliff guard (pre_tool_guard.py)
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
HOOKS = KIT / "plugin" / "hooks"
PRE_TOOL = HOOKS / "pre_tool_guard.py"
HUD_PY = HOOKS / "longevity_hud.py"
STOP_PY = HOOKS / "stop_telemetry.py"
WATERFALL_PY = KIT / "bin" / "wm-waterfall"


def _load_waterfall(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(sys, "path", list(sys.path))
    loader = importlib.machinery.SourceFileLoader("wm_waterfall_mod", str(WATERFALL_PY))
    spec = importlib.util.spec_from_loader("wm_waterfall_mod", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    mod.WF_ROOT = tmp_path / "waterfall"
    mod.TELEMETRY_LOG = tmp_path / "agy_telemetry.jsonl"
    return mod


def _run_hook(script: Path, payload: dict, env_extra: dict[str, str]) -> dict:
    env = os.environ.copy()
    env.setdefault("WM_TEST_MODE", "1")
    env.setdefault("WM_XP_SHADOW_OFF", "1")
    env.update(env_extra)
    p = subprocess.run(
        [sys.executable, "-S", "-B", str(script)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        timeout=15,
    )
    assert p.returncode == 0, f"rc={p.returncode} stderr={p.stderr}"
    return json.loads(p.stdout or "{}")


def _write_transcript(path: Path, model: str, ctx_tok: int, hit_ratio: float, ts_iso: str) -> Path:
    cac = int(ctx_tok * hit_ratio)
    unc = ctx_tok - cac
    rec = {
        "step_index": 12,
        "type": "PLANNER_RESPONSE",
        "model": model,
        "input_tokens": unc,
        "cache_read_tokens": cac,
        "output_tokens": 300,
        "created_at": ts_iso,
    }
    path.write_text(json.dumps(rec) + "\n", encoding="utf-8")
    return path


def test_offset0_spine_preservation_and_lazysweep_hold(tmp_path: Path, monkeypatch) -> None:
    wf = _load_waterfall(tmp_path, monkeypatch)
    tdir = wf.WF_ROOT / "track_jan12"
    tdir.mkdir(parents=True, exist_ok=True)
    tp = tmp_path / "conv_jan12.jsonl"
    now = 1_766_000_000.0
    ts_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 120))
    _write_transcript(tp, "gemini-4-hydrogen-high", 90_000, 0.94, ts_iso)

    (tdir / "active_binding.json").write_text(
        json.dumps({"track": "track_jan12", "conv_id": "conv_jan12"}),
        encoding="utf-8",
    )
    # Write telemetry showing warm 94% cache hit within 5-min TTL (120s idle < 300s)
    wf.TELEMETRY_LOG.write_text(
        json.dumps({
            "conv_id": "conv_jan12",
            "ts_epoch": int(now - 120),
            "last_ctx": 90_000,
            "last_hit_pct": 94.0,
        }) + "\n",
        encoding="utf-8",
    )
    # Monkeypatch _find_transcript to resolve our temp transcript
    wf._find_transcript = lambda cid: ("conv_jan12", tp)

    # Even if caller passes idle_sec=60, LazySweep holds warm prefix (<300s & >=85% hit)
    res = wf.do_sweep_idle(idle_sec=60, min_ctx=60_000, dry_run=True, now_epoch=now)
    assert res["lazysweep"] is True
    assert res["portal_kv_ttl_sec"] == 300
    assert res["sealed_count"] == 0
    assert any(s.get("reason") == "lazysweep_prefix_warm" for s in res["skipped"])

    # Verify offset-0 spine preservation helper contract in do_fold_span
    spine = "# [EPOCH_SPINE] track=track_jan12\n- immutable:KEY=VAL\n"
    (tdir / "LATEST_EPOCH_SPINE.md").write_text(spine, encoding="utf-8")
    c1 = tdir / "pool_001.md"
    c2 = tdir / "pool_002.md"
    c1.write_text(spine + "\n### Verbatim Session Delta\nold\n", encoding="utf-8")
    c2.write_text(spine + "\n### Verbatim Session Delta\nnew\n", encoding="utf-8")
    (tdir / "LATEST_TURN0_CRYSTAL.md").write_text(c2.read_text(encoding="utf-8"), encoding="utf-8")
    (tdir / "chain.jsonl").write_text(
        "\n".join([
            json.dumps({"pool_seq": 1, "conv_id": "conv1", "crystal_sha256": "a" * 64, "turn0_tokens": 500, "crystal_path": str(c1)}),
            json.dumps({"pool_seq": 2, "conv_id": "conv2", "crystal_sha256": "b" * 64, "turn0_tokens": 400, "crystal_path": str(c2)}),
        ]) + "\n",
        encoding="utf-8",
    )
    fold_rep = wf.do_fold_span("track_jan12", 1, 1, "curated summary", dry_run=True)
    assert fold_rep["spine_preserved"] is True
    assert fold_rep["suffix_preserved"] is True


def test_portal_kv_and_lazysweep_telemetry_hud_and_stop(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.syspath_prepend(str(HOOKS))
    import longevity_hud

    now_epoch = 1_766_000_000
    # Warm 5-min TTL, stable prefix -> hold
    meta_warm = longevity_hud.evaluate_portal_kv_lazysweep(
        cur_ctx=90_000, hit_pct=93.5, t_last=now_epoch - 100, now_epoch=now_epoch,
        checkpoints=0, flipped=False, cliff_thresh=200_000,
    )
    assert meta_warm["ttl_5m_remaining_sec"] == 200
    assert meta_warm["ttl_5m_state"] == "warm"
    assert meta_warm["portal_kv_prefix_stable"] is True
    assert meta_warm["lazysweep_policy"] == "hold"

    # Past 5-min TTL (>=300s idle) -> seal_idle
    meta_cold = longevity_hud.evaluate_portal_kv_lazysweep(
        cur_ctx=90_000, hit_pct=93.5, t_last=now_epoch - 320, now_epoch=now_epoch,
        checkpoints=0, flipped=False, cliff_thresh=200_000,
    )
    assert meta_cold["ttl_5m_remaining_sec"] == 0
    assert meta_cold["ttl_5m_state"] == "cold"
    assert meta_cold["lazysweep_policy"] == "seal_idle"

    # End-to-end stop_telemetry.py writes backward-compatible vitals + new fields
    tp = _write_transcript(
        tmp_path / "stop.jsonl",
        "gemini-4-hydrogen-high",
        95_000,
        0.92,
        time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 30)),
    )
    telem_file = tmp_path / "agy_telemetry.jsonl"
    handoff_dir = tmp_path / "handoff"
    out = _run_hook(
        STOP_PY,
        {"conversationId": "jan12-stop-test", "transcriptPath": str(tp), "cwd": str(tmp_path)},
        {
            "WM_AGY_TELEMETRY": str(telem_file),
            "WM_HANDOFF_CACHE_DIR": str(handoff_dir),
            "WM_ROUTER_BANDIT_OFF": "1",
        },
    )
    assert out.get("decision") == "allow"
    vitals = json.loads((handoff_dir / "vitals.json").read_text(encoding="utf-8"))
    assert vitals["schema"] == "lakshmi-vitals/1.0"
    assert "ttl_remaining_sec" in vitals
    assert "ttl_5m_remaining_sec" in vitals
    assert vitals["portal_kv_prefix_stable"] is True
    assert vitals["lazysweep_policy"] == "hold"


def test_async_3min_ttl_cliff_guard(tmp_path: Path) -> None:
    tp = _write_transcript(
        tmp_path / "guard.jsonl",
        "gemini-4-hydrogen-high",
        85_000,
        0.92,
        "2026-12-22T12:00:00Z",
    )
    env = {
        "WM_HOOK_STATE_DIR": str(tmp_path / "state"),
        "WM_HANDOFF_CACHE_DIR": str(tmp_path / "handoff"),
    }

    # 1. WaitMsBeforeAsync > 180_000 -> clamped to 2000
    out_wait = _run_hook(
        PRE_TOOL,
        {
            "conversationId": "jan12-guard",
            "transcriptPath": str(tp),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "echo hi", "WaitMsBeforeAsync": 240000}},
        },
        env,
    )
    assert out_wait.get("decision") == "allow"
    assert out_wait.get("overwrite", {}).get("WaitMsBeforeAsync") == 2000

    # 2. Synchronous sleep > 180s without backgrounding -> force_ask
    out_sleep = _run_hook(
        PRE_TOOL,
        {
            "conversationId": "jan12-guard",
            "transcriptPath": str(tp),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "sleep 240 && echo done"}},
        },
        env,
    )
    assert out_sleep.get("decision") == "force_ask"
    assert "[Async >180s TTL-Cliff Guard]" in out_sleep.get("reason", "")

    # 3. Backgrounded sleep (WaitMsBeforeAsync=500) -> allowed
    out_bg = _run_hook(
        PRE_TOOL,
        {
            "conversationId": "jan12-guard",
            "transcriptPath": str(tp),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "sleep 240 && echo done", "WaitMsBeforeAsync": 500}},
        },
        env,
    )
    assert out_bg.get("decision") == "allow"

    # 4. NotificationTimeoutSeconds > 180 with WaitMsBeforeAsync=5000 at >=50k ctx -> clamped to 2000
    out_notif = _run_hook(
        PRE_TOOL,
        {
            "conversationId": "jan12-guard",
            "transcriptPath": str(tp),
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "pytest -q", "WaitMsBeforeAsync": 5000, "NotificationTimeoutSeconds": 600},
            },
        },
        env,
    )
    assert out_notif.get("decision") == "allow"
    assert out_notif.get("overwrite", {}).get("WaitMsBeforeAsync") == 2000
