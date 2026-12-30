"""Unit tests for C-070 Neon-share routing, anti-flip protection, NO_CLAUDE/NO_GROK, and tier scorecard."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

KIT_ROOT = Path(__file__).resolve().parents[1]
SHARED_WS = Path("/home/lucas/SharedWorkspace")


def _load_module(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    loader.exec_module(mod)
    return mod


qr = _load_module("wm_quota_router", SHARED_WS / "wm_quota_router.py")
sd = _load_module("wm_sangha_dispatch", SHARED_WS / "wm_sangha_dispatch.py")
pb = _load_module("wm_preflight_brief", SHARED_WS / "wm_preflight_brief.py")
sb = _load_module("wm_swarm_boot", KIT_ROOT / "bin" / "wm-swarm-boot")
am = _load_module("agy_mode", KIT_ROOT / "bin" / "agy-mode")


@pytest.mark.parametrize(
    "kind,expected_model,expected_tier",
    [
        ("worker", "gemini-4-hydrogen-medium", "tier1"),
        ("build", "gemini-4-hydrogen-medium", "tier1"),
        ("execution", "gemini-4-hydrogen-medium", "tier1"),
        ("refactor", "gemini-4-hydrogen-medium", "tier1"),
        ("fix", "gemini-4-hydrogen-medium", "tier1"),
        ("verifier", "gemini-4-hydrogen-low", "tier1"),
        ("audit", "gemini-4-hydrogen-low", "tier1"),
        ("triage", "gemini-4-hydrogen-low", "tier1"),
        ("scout", "gemini-4-hydrogen-low", "tier1"),
        ("coordinator", "gemini-4-neon-high", "tier2"),
        ("review", "gemini-4-neon-high", "tier2"),
        ("discussion", "gemini-4-neon-high", "tier2"),
        ("deep_research", "gemini-4-neon-high", "tier2"),
    ],
)
def test_quota_router_role_defaults_no_claude_no_grok(kind: str, expected_model: str, expected_tier: str) -> None:
    state = {"pools": {"gemini-4": {"remaining_pct": 5.0}, "claude-sonnet-5-5": {"remaining_pct": 100.0}, "grok-4.7-medium": {"remaining_pct": 100.0}}}
    dec = qr.select_route(kind, quota_state=state)
    assert dec["tier"] == expected_tier
    assert dec["model"] == expected_model
    assert "claude" not in dec["model"].lower()
    assert "grok" not in dec["model"].lower()


def test_quota_router_anti_flip_blocks_mid_pool_flip_and_bans_claude_grok() -> None:
    res = qr.check_anti_flip("gemini-4-hydrogen-medium", "gemini-4-neon-high", conv_id="abc12345", ctx_tok=42000)
    assert res["blocked"] is True
    assert res["flipped"] is False
    assert res["model"] == "gemini-4-hydrogen-medium"
    assert "prefix cache" in (res["warning"] or "")

    for bad in ("claude-opus-5-5-high", "claude-sonnet-5-5-high", "grok-4.7-medium"):
        with pytest.raises(ValueError, match="NO_CLAUDE=1"):
            qr.check_anti_flip("gemini-4-hydrogen-medium", bad, conv_id="abc12345")


def test_sangha_dispatch_rollover_anti_flip_and_role_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    # Default worker/verifier/coordinator when no source model exists
    assert sd._role_default_model(role="worker") == "gemini-4-hydrogen-medium"
    assert sd._role_default_model(role="build") == "gemini-4-hydrogen-medium"
    assert sd._role_default_model(role="verifier") == "gemini-4-hydrogen-low"
    assert sd._role_default_model(role="triage") == "gemini-4-hydrogen-low"
    assert sd._role_default_model(role="coordinator") == "gemini-4-neon-high"
    assert sd._role_default_model(role="review") == "gemini-4-neon-high"

    # Anti-flip protection when source session already has a model
    monkeypatch.setattr(sd, "_detect_source_session_model", lambda cid: "gemini-4-hydrogen-medium")
    kept = sd._resolve_rollover_model("gemini-4-neon-high", source_cid="9d398c2f")
    assert kept == "gemini-4-hydrogen-medium"
    err = capsys.readouterr().err
    assert "mid-pool model flip" in err

    # NO_CLAUDE / NO_GROK enforcement
    for bad in ("claude-opus-5-5-high", "grok-4.7-medium"):
        with pytest.raises(ValueError, match="NO_CLAUDE=1"):
            sd._resolve_rollover_model(bad, source_cid="9d398c2f")


def test_swarm_boot_role_routing_and_policy_locks(monkeypatch: pytest.MonkeyPatch) -> None:
    assert sb.resolve_model({"name": "w1", "role": "worker"}, "gemini-4-hydrogen-xhigh", "gemini-4-hydrogen-medium") == "gemini-4-hydrogen-medium"
    assert sb.resolve_model({"name": "b1", "role": "refactor"}, "gemini-4-hydrogen-xhigh", "gemini-4-hydrogen-medium") == "gemini-4-hydrogen-medium"
    assert sb.resolve_model({"name": "v1", "role": "verifier"}, "gemini-4-hydrogen-xhigh", "gemini-4-hydrogen-medium") == "gemini-4-hydrogen-low"
    assert sb.resolve_model({"name": "t1", "role": "triage"}, "gemini-4-hydrogen-xhigh", "gemini-4-hydrogen-medium") == "gemini-4-hydrogen-low"
    assert sb.resolve_model({"name": "c1", "role": "coordinator"}, "gemini-4-hydrogen-xhigh", "gemini-4-hydrogen-medium") == "gemini-4-neon-high"
    assert sb.resolve_model({"name": "r1", "role": "review"}, "gemini-4-hydrogen-xhigh", "gemini-4-hydrogen-medium") == "gemini-4-neon-high"

    with pytest.raises(ValueError, match="NO_CLAUDE=1"):
        sb.resolve_model({"name": "bad", "model": "claude-opus-5-5-high"}, "gemini-4-hydrogen-xhigh", "gemini-4-hydrogen-medium")
    with pytest.raises(ValueError, match="NO_GROK=1"):
        sb.resolve_model({"name": "bad", "model": "grok-4.7-medium"}, "gemini-4-hydrogen-xhigh", "gemini-4-hydrogen-medium")

    monkeypatch.setenv("NO_GROK", "1")
    assert sb.grok_army_enabled("gemini-4-hydrogen-xhigh", requested=True, disabled=False) is False


def test_agy_mode_profiles_and_anti_flip() -> None:
    assert am.PROFILES["longevity"]["model"] == "Gemini 4 Hydrogen (Medium)"
    assert am.PROFILES["worker"]["model"] == "Gemini 4 Hydrogen (Medium)"
    assert am.PROFILES["verifier"]["model"] == "Gemini 4 Hydrogen (Low)"
    assert am.PROFILES["coordinator"]["model"] == "Gemini 4 Neon (High)"

    p_worker = subprocess.run([str(KIT_ROOT / "bin" / "agy-mode"), "longevity", "--dry-run"], capture_output=True, text=True)
    assert p_worker.returncode == 0
    assert "Gemini 4 Hydrogen (Medium)" in p_worker.stdout

    p_ver = subprocess.run([str(KIT_ROOT / "bin" / "agy-mode"), "verifier", "--dry-run"], capture_output=True, text=True)
    assert p_ver.returncode == 0
    assert "Gemini 4 Hydrogen (Low)" in p_ver.stdout

    p_bad = subprocess.run([str(KIT_ROOT / "bin" / "agy-mode"), "longevity", "--dry-run", "--model", "claude-opus-5-5-high"], capture_output=True, text=True)
    assert p_bad.returncode == 2

    env = {**os.environ, "WM_SESSION_MODEL": "Gemini 4 Hydrogen (Medium)"}
    p_flip = subprocess.run([str(KIT_ROOT / "bin" / "agy-mode"), "coordinator", "--dry-run"], capture_output=True, text=True, env=env)
    assert p_flip.returncode == 0
    assert "mid-pool model flip" in p_flip.stderr


def test_dream_and_preflight_scorecard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    telem = tmp_path / "agy_telemetry.jsonl"
    import time
    now = time.time()
    rows = [
        {"ts_epoch": now - 60, "model": "gemini-4-neon-high", "surface": "ide", "last_hit_pct": 94.0, "model_flips": 0},
        {"ts_epoch": now - 50, "model": "gemini-4-hydrogen-medium", "surface": "ide", "last_hit_pct": 96.0, "model_flips": 0},
        {"ts_epoch": now - 40, "model": "gemini-4-hydrogen-medium", "surface": "ide", "last_hit_pct": 95.0, "model_flips": 0},
        {"ts_epoch": now - 30, "model": "gemini-4-hydrogen-low", "surface": "ide", "last_hit_pct": 97.0, "model_flips": 1},
    ]
    telem.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    # Test wm-dream scorecard output
    env = {**os.environ, "WM_AGY_TELEMETRY": str(telem), "WM_GANYING_DISABLE": "1"}
    p = subprocess.run([str(KIT_ROOT / "bin" / "wm-dream"), "--dry-run", "--window-days", "7"], capture_output=True, text=True, env=env)
    assert p.returncode == 0
    assert "Tiers: N 25%(int25OK<=45,bg0OK<=15) · ExecH 50% · LowV 25% | flips=1" in p.stdout

    # Test wm_preflight_brief scorecard (legacy keys preserved + split keys added)
    monkeypatch.setenv("WM_AGY_TELEMETRY", str(telem))
    sc = pb.compute_tier_scorecard(window_days=7)
    assert sc["stops"] == 4
    assert sc["neon_pct"] == 25.0
    assert sc["neon_int_pct"] == 25.0
    assert sc["neon_bg_pct"] == 0.0
    assert sc["neon_int_ok"] is True
    assert sc["neon_bg_ok"] is True
    assert sc["split_target_ok"] is True
    assert sc["exec_h_pct"] == 50.0
    assert sc["low_v_pct"] == 25.0
    assert sc["flips"] == 1
    assert sc["target_ok"] is True
