"""Unit tests for C-090 Wave 1 Worker H2: M37-E Tier Homeostat, LowV telemetry & F7 Apotheosis Gate."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import time
from argparse import Namespace
from pathlib import Path

import pytest

KIT_ROOT = Path(__file__).resolve().parents[1]
SHARED_WS = Path("/home/lucas/SharedWorkspace")
DREAM_BIN = KIT_ROOT / "bin" / "wm-dream"


def _load_module(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    loader.exec_module(mod)
    return mod


sd = _load_module("wm_sangha_dispatch_c090_h2", SHARED_WS / "wm_sangha_dispatch.py")
pb = _load_module("wm_preflight_brief_c090_h2", SHARED_WS / "wm_preflight_brief.py")


def _write_transcript(brain_dir: Path, cid: str, first_user_content: str) -> None:
    log_dir = brain_dir / cid / ".system_generated" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    row = {
        "source": "USER_EXPLICIT",
        "type": "USER_INPUT",
        "content": first_user_content,
    }
    (log_dir / "transcript.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")


def test_synthetic_rollover_children_step_down_while_human_interactive_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sd, "BRAIN_DIR", tmp_path)
    monkeypatch.setattr(sd, "_detect_source_session_model", lambda cid: "gemini-4-neon-high")

    # 1. Synthetic Crystal Waterfall rollover child (even on a strategic track!) steps down unless strategic_neon=True
    syn_cid = "4123806d-0000-4000-8000-000000000000"
    _write_transcript(
        tmp_path,
        syn_cid,
        "<USER_REQUEST>\n[Crystal Waterfall Self-Rollover — Pool #4 from `abcd1234`]\nContinue\n</USER_REQUEST>",
    )
    assert sd._is_synthetic_rollover_session(syn_cid) is True
    assert sd._is_interactive_source_session(syn_cid) is False
    assert (
        sd._resolve_rollover_model(
            "",
            track="colab_ple080_deepmind_strategy",
            source_cid=syn_cid,
            role="auto",
            step_down=True,
        )
        == "gemini-helium-high"
    )
    assert (
        sd._resolve_rollover_model(
            "",
            track="colab_ple080_deepmind_strategy",
            source_cid=syn_cid,
            role="worker",
            step_down=True,
        )
        == "gemini-helium-medium"
    )
    # Explicit strategic_neon opt-in preserves Neon High
    assert (
        sd._resolve_rollover_model(
            "",
            track="colab_ple080_deepmind_strategy",
            source_cid=syn_cid,
            role="coordinator",
            step_down=True,
            strategic_neon=True,
        )
        == "gemini-4-neon-high"
    )

    # 2. Policy-locked worker prompt also counts as synthetic, NOT human interactive
    wk_cid = "2027127c-0000-4000-8000-000000000000"
    _write_transcript(
        tmp_path,
        wk_cid,
        "<USER_REQUEST>\nIMMUTABLE POLICY LOCKS: NO_CLAUDE=1, NO_PUSH=1.\nROLE: Worker\n</USER_REQUEST>",
    )
    assert sd._is_synthetic_rollover_session(wk_cid) is True
    assert sd._is_interactive_source_session(wk_cid) is False
    assert (
        sd._resolve_rollover_model("", track="lane_policy_forensics", source_cid=wk_cid, role="auto", step_down=True)
        == "gemini-helium-high"
    )

    # 3. Genuine human interactive session preserves Neon High
    human_cid = "99999999-0000-4000-8000-000000000000"
    _write_transcript(
        tmp_path,
        human_cid,
        "<USER_REQUEST>\nLet's design the next verification wave together.\n</USER_REQUEST>",
    )
    assert sd._is_synthetic_rollover_session(human_cid) is False
    assert sd._is_interactive_source_session(human_cid) is True
    assert (
        sd._resolve_rollover_model("", track="lane_policy_forensics", source_cid=human_cid, role="auto", step_down=True)
        == "gemini-4-neon-high"
    )


def test_cmd_dispatch_resurrect_steps_down_non_strategic_and_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sd, "BRAIN_DIR", tmp_path)
    syn_cid = "abb7feba-0000-4000-8000-000000000000"
    _write_transcript(
        tmp_path,
        syn_cid,
        "<USER_REQUEST>\n[Crystal Waterfall Resurrection — Pool #2 from `11111111`]\n</USER_REQUEST>",
    )
    monkeypatch.setattr(sd, "resolve_conv_id", lambda ref: syn_cid)
    monkeypatch.setattr(sd, "read_vitals", lambda cid: {"ctx_tok": 150000, "model": "gemini-4-neon-high"})
    monkeypatch.setattr(sd, "_detect_source_session_model", lambda cid: "gemini-4-neon-high")
    monkeypatch.setattr(sd, "check_cooldown", lambda cid, s: None)

    base_ns = dict(
        target="abb7feba",
        track="lane_policy_forensics",
        title="Ops Resurrect",
        prompt="Resume ops audit",
        next_summary="",
        pin=[],
        cwd="",
        mode="resurrect",
        threshold=None,
        model="",
        role="auto",
        strategic_neon=False,
        resource="",
        allow_leased=True,
        cooldown_s=0,
        force=True,
        no_swarm_directive=True,
        room="general",
        sender_cid="00000000",
        sender_alias="test",
        dry_run=True,
    )
    rc = sd.cmd_dispatch(Namespace(**base_ns))
    assert rc == 0
    out_ops = json.loads(capsys.readouterr().out)
    assert out_ops["model"] == "gemini-helium-high"
    assert out_ops["stepped_down_from"] == "gemini-4-neon-high"

    worker_ns = {**base_ns, "role": "worker"}
    rc = sd.cmd_dispatch(Namespace(**worker_ns))
    assert rc == 0
    out_wk = json.loads(capsys.readouterr().out)
    assert out_wk["model"] == "gemini-helium-medium"
    assert out_wk["stepped_down_from"] == "gemini-4-neon-high"

    strat_ns = {**base_ns, "strategic_neon": True}
    rc = sd.cmd_dispatch(Namespace(**strat_ns))
    assert rc == 0
    out_st = json.loads(capsys.readouterr().out)
    assert out_st["model"] == "gemini-4-neon-high"
    assert out_st["stepped_down_from"] == ""


def test_low_verifier_counts_gemini_helium_low(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = time.time()
    # Mirrors real verifiers @b8ba2990 and @185a87bd logging model='gemini-helium-low'
    rows = [
        {"event": "stop", "ts_epoch": now - 10, "model": "gemini-helium-low", "conv_id": "b8ba2990-f063-42", "surface": "ide", "last_hit_pct": 95.0},
        {"event": "stop", "ts_epoch": now - 20, "model": "gemini-helium-low", "conv_id": "185a87bd-02b6-44", "surface": "ide", "last_hit_pct": 96.0},
        {"event": "stop", "ts_epoch": now - 30, "model": "gemini-4-hydrogen-low", "conv_id": "hlow0001-0000-40", "surface": "ide", "last_hit_pct": 97.0},
        {"event": "stop", "ts_epoch": now - 40, "model": "gemini-helium-medium", "conv_id": "hmed0001-0000-40", "surface": "ide", "last_hit_pct": 94.0},
        {"event": "stop", "ts_epoch": now - 50, "model": "gemini-4-neon-high", "conv_id": "neon0001-0000-40", "surface": "ide", "last_hit_pct": 93.0},
    ]
    tel = tmp_path / "agy_telemetry.jsonl"
    tel.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    digest = tmp_path / "dream_digest.md"
    eff = tmp_path / "dream_efficiency.json"

    env = {
        **os.environ,
        "WM_AGY_TELEMETRY": str(tel),
        "WM_SANGHA_DB": str(tmp_path / "missing.db"),
        "WM_DREAM_DIGEST": str(digest),
        "WM_DREAM_EFFICIENCY": str(eff),
        "WM_GANYING_DISABLE": "1",
    }
    subprocess.run([sys.executable, "-S", "-B", str(DREAM_BIN), "--window-days", "7"], env=env, check=True, timeout=10)
    sc_d = json.loads(eff.read_text(encoding="utf-8"))["weekly_scorecard"]
    assert sc_d["low_v_stops"] == 3
    assert sc_d["low_v_pct"] == 60.0
    assert "LowV 60%" in digest.read_text(encoding="utf-8")

    monkeypatch.setenv("WM_AGY_TELEMETRY", str(tel))
    monkeypatch.setenv("WM_SANGHA_DB", str(tmp_path / "missing.db"))
    sc_p = pb.compute_tier_scorecard(window_days=7)
    assert sc_p["low_v_stops"] == 3
    assert sc_p["low_v_pct"] == 60.0


def test_live_geneseed_vault_passes_art7_acyclicity() -> None:
    mcp_dir = KIT_ROOT / "tools" / "wm-xp-mcp"
    if str(mcp_dir) not in sys.path:
        sys.path.insert(0, str(mcp_dir))
    import engine  # noqa: E402

    vault = Path.home() / ".local" / "share" / "whitemagic" / "gen3" / "geneseed_vault.jsonl"
    if not vault.is_file():
        pytest.skip("geneseed_vault.jsonl absent on this host")
    gate = engine.evaluate_apotheosis_f7_gate(
        maker_id="c090-h2-builder",
        checker_id="gemini-helium-low",
        cpr_pointer="0123456789abcdef:pass",
        geneseed_vault_path=vault,
    )
    assert gate["ok"] is True, gate
    assert gate["articles"]["art7"]["cycles"] == 0
    assert gate["articles"]["art7"]["nodes"] > 0
