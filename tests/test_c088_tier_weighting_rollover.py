"""Unit tests for C-088 Lane C1: split Neon telemetry & self-rollover model step-down."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import sqlite3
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


sd = _load_module("wm_sangha_dispatch_c088", SHARED_WS / "wm_sangha_dispatch.py")
pb = _load_module("wm_preflight_brief_c088", SHARED_WS / "wm_preflight_brief.py")


def _make_sangha_db(db_path: Path) -> None:
    con = sqlite3.connect(db_path)
    con.execute(
        "CREATE TABLE waterfall_dag_edges "
        "(id INTEGER PRIMARY KEY, edge_type TEXT, parent_cid TEXT, child_cid TEXT, created_at TEXT)"
    )
    con.execute(
        "CREATE TABLE session_lifecycle "
        "(cid TEXT, cid8 TEXT, status TEXT, track TEXT, reason TEXT)"
    )
    con.execute(
        "INSERT INTO waterfall_dag_edges (edge_type, parent_cid, child_cid, created_at) "
        "VALUES ('rollover', 'parent00-0000', 'bgroll01-0000', '2026-12-30T18:00:00Z')"
    )
    con.execute(
        "INSERT INTO waterfall_dag_edges (edge_type, parent_cid, child_cid, created_at) "
        "VALUES ('fork', 'parent00-0000', 'bgfork02-0000', '2026-12-30T18:00:00Z')"
    )
    con.execute(
        "INSERT INTO session_lifecycle (cid, cid8, status, track, reason) "
        "VALUES ('bglife03-0000', 'bglife03', 'archived', 'rollover_abcd1234', 'self-rollover')"
    )
    con.execute(
        "INSERT INTO session_lifecycle (cid, cid8, status, track, reason) "
        "VALUES ('intstr04-0000', 'intstr04', 'active', 'c088_lane_b_research', 'manual')"
    )
    con.commit()
    con.close()


def test_wm_dream_and_preflight_split_neon_telemetry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = time.time()
    db = tmp_path / "ide_chat.db"
    _make_sangha_db(db)

    # 10 stops: 6 Neon total (60% -> legacy WARN>30%)
    #   Interactive: 3 (30% -> OK<=45%): intstr04, explicit neon_kind='interactive', untagged default
    #   Background:  3 (30% -> WARN>15%): bgroll01 (DAG rollover), bgfork02 (DAG fork), bglife03 (rollover_ track)
    #   Non-Neon:    4 (2 helium-medium, 2 hydrogen-low)
    rows = [
        {"event": "stop", "ts_epoch": now - 10, "model": "gemini-4-neon-high", "conv_id": "intstr04-0000", "surface": "ide", "last_hit_pct": 92.0},
        {"event": "stop", "ts_epoch": now - 20, "model": "gemini-4-neon-high", "conv_id": "tagint05-0000", "neon_kind": "interactive", "surface": "ide", "last_hit_pct": 93.0},
        {"event": "stop", "ts_epoch": now - 30, "model": "gemini-4-neon-high", "conv_id": "plain006-0000", "surface": "ide", "last_hit_pct": 91.0},
        {"event": "stop", "ts_epoch": now - 40, "model": "gemini-4-neon-high", "conv_id": "bgroll01-0000", "surface": "ide", "last_hit_pct": 90.0},
        {"event": "stop", "ts_epoch": now - 50, "model": "gemini-4-neon-high", "conv_id": "bgfork02-0000", "surface": "ide", "last_hit_pct": 90.0},
        {"event": "stop", "ts_epoch": now - 60, "model": "gemini-4-neon-high", "conv_id": "bglife03-0000", "surface": "ide", "last_hit_pct": 89.0},
        {"event": "stop", "ts_epoch": now - 70, "model": "gemini-4-hydrogen-medium", "conv_id": "wk000007-0000", "surface": "ide", "last_hit_pct": 96.0},
        {"event": "stop", "ts_epoch": now - 80, "model": "gemini-4-hydrogen-medium", "conv_id": "wk000008-0000", "surface": "ide", "last_hit_pct": 95.0},
        {"event": "stop", "ts_epoch": now - 90, "model": "gemini-4-hydrogen-low", "conv_id": "vf000009-0000", "surface": "ide", "last_hit_pct": 97.0},
        {"event": "stop", "ts_epoch": now - 100, "model": "gemini-4-hydrogen-low", "conv_id": "vf000010-0000", "surface": "ide", "last_hit_pct": 97.0},
    ]
    tel = tmp_path / "agy_telemetry.jsonl"
    tel.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    digest = tmp_path / "dream_digest.md"
    eff = tmp_path / "dream_efficiency.json"

    env = {
        **os.environ,
        "WM_AGY_TELEMETRY": str(tel),
        "WM_SANGHA_DB": str(db),
        "WM_SIM_LEDGER": str(tmp_path / "sim.jsonl"),
        "WM_SQUEEZE_STATS": str(tmp_path / "sq.jsonl"),
        "WM_DREAM_DIGEST": str(digest),
        "WM_DREAM_EFFICIENCY": str(eff),
        "WM_GANYING_DISABLE": "1",
    }
    proc = subprocess.run(
        [sys.executable, "-S", "-B", str(DREAM_BIN), "--window-days", "7"],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
        check=True,
    )
    assert proc.returncode == 0
    txt = digest.read_text(encoding="utf-8")
    assert len(txt.strip().encode("utf-8")) <= 460
    assert "Tiers: N 60%(int30OK<=45,bg30W<=15) · ExecH 20% · LowV 20% | flips=0" in txt

    eff_data = json.loads(eff.read_text(encoding="utf-8"))
    sc_d = eff_data["weekly_scorecard"]
    assert sc_d["neon_pct"] == 60.0
    assert sc_d["neon_legacy_ok"] is False
    assert sc_d["neon_interactive_stops"] == 3
    assert sc_d["neon_interactive_pct"] == 30.0
    assert sc_d["neon_interactive_ok"] is True
    assert sc_d["neon_bg_stops"] == 3
    assert sc_d["neon_bg_pct"] == 30.0
    assert sc_d["neon_bg_ok"] is False

    # Verify wm_preflight_brief parity
    monkeypatch.setenv("WM_AGY_TELEMETRY", str(tel))
    monkeypatch.setenv("WM_SANGHA_DB", str(db))
    sc_p = pb.compute_tier_scorecard(window_days=7)
    assert sc_p["stops"] == 10
    assert sc_p["neon_pct"] == 60.0
    assert sc_p["target_ok"] is False
    assert sc_p["neon_int_stops"] == 3
    assert sc_p["neon_int_pct"] == 30.0
    assert sc_p["neon_int_ok"] is True
    assert sc_p["neon_bg_stops"] == 3
    assert sc_p["neon_bg_pct"] == 30.0
    assert sc_p["neon_bg_ok"] is False
    assert sc_p["split_target_ok"] is False


def test_wm_dream_interactive_warn_over_45(tmp_path: Path) -> None:
    now = time.time()
    # 5/10 interactive Neon (50% > 45% -> int50W<=45), 0/10 bg (0% -> bg0OK<=15)
    rows = [
        {"event": "stop", "ts_epoch": now - i, "model": "gemini-4-neon-high", "conv_id": f"int0000{i}-0000", "surface": "ide"}
        for i in range(5)
    ] + [
        {"event": "stop", "ts_epoch": now - 10 - i, "model": "gemini-helium-medium", "conv_id": f"he00000{i}-0000", "surface": "ide"}
        for i in range(5)
    ]
    tel = tmp_path / "agy_telemetry.jsonl"
    tel.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    env = {
        **os.environ,
        "WM_AGY_TELEMETRY": str(tel),
        "WM_SANGHA_DB": str(tmp_path / "missing.db"),
        "WM_GANYING_DISABLE": "1",
    }
    proc = subprocess.run(
        [sys.executable, "-S", "-B", str(DREAM_BIN), "--dry-run", "--window-days", "7"],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
        check=True,
    )
    assert "Tiers: N 50%(int50W<=45,bg0OK<=15)" in proc.stdout


def test_rollover_step_down_and_policy_locks(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(sd, "_detect_source_session_model", lambda cid: "gemini-4-neon-high")
    monkeypatch.setattr(sd, "_is_interactive_source_session", lambda cid: False)

    # 1. Operational non-strategic track steps down Neon -> gemini-helium-high
    assert (
        sd._resolve_rollover_model(
            "",
            track="lane_policy_forensics",
            source_cid="11111111",
            role="auto",
            step_down=True,
        )
        == "gemini-helium-high"
    )
    assert "rollover step-down" in capsys.readouterr().err

    # 2. Worker / execution tracks step down Neon -> gemini-helium-medium
    assert (
        sd._resolve_rollover_model(
            "",
            track="lane_policy_forensics",
            source_cid="11111111",
            role="worker",
            step_down=True,
        )
        == "gemini-helium-medium"
    )
    assert (
        sd._resolve_rollover_model(
            "",
            track="ci_fix_wave",
            source_cid="11111111",
            role="auto",
            step_down=True,
        )
        == "gemini-helium-medium"
    )
    assert (
        sd._resolve_rollover_model(
            "",
            track="rollover_abcd1234",
            source_cid="11111111",
            role="auto",
            step_down=True,
        )
        == "gemini-helium-medium"
    )

    # 3. Strategic / coordination / research tracks stay on gemini-4-neon-high
    for trk, role in (
        ("coordination_dec1", "auto"),
        ("c_autonomy_green_v2", "auto"),
        ("colab_ple080_deepmind_strategy", "auto"),
        ("c088_lane_b_research", "auto"),
        ("lane_policy_forensics", "coordinator"),
        ("lane_policy_forensics", "research"),
    ):
        assert (
            sd._resolve_rollover_model("", track=trk, source_cid="11111111", role=role, step_down=True)
            == "gemini-4-neon-high"
        )

    # 4. Interactive human session stays on gemini-4-neon-high even on general track
    monkeypatch.setattr(sd, "_is_interactive_source_session", lambda cid: True)
    assert (
        sd._resolve_rollover_model(
            "",
            track="lane_policy_forensics",
            source_cid="11111111",
            role="auto",
            step_down=True,
        )
        == "gemini-4-neon-high"
    )

    # 5. Non-Neon source stays unchanged (no flip)
    monkeypatch.setattr(sd, "_is_interactive_source_session", lambda cid: False)
    monkeypatch.setattr(sd, "_detect_source_session_model", lambda cid: "gemini-4-hydrogen-high")
    assert (
        sd._resolve_rollover_model(
            "",
            track="lane_policy_forensics",
            source_cid="11111111",
            role="worker",
            step_down=True,
        )
        == "gemini-4-hydrogen-high"
    )

    # 6. Explicit disallowed models (Claude/Grok/Vertex) are ALWAYS blocked
    for bad in ("claude-opus-5-5-high", "claude-sonnet-4", "grok-4.7-medium", "vertex-gemini-pro"):
        with pytest.raises(ValueError, match="NO_CLAUDE=1"):
            sd._resolve_rollover_model(bad, track="coordination_dec1", source_cid="11111111", step_down=True)

    # 7. cmd_self_rollover --dry-run --json reports stepped_down_from + resolved model
    monkeypatch.setattr(sd, "_detect_source_session_model", lambda cid: "gemini-4-neon-high")
    monkeypatch.setattr(sd, "_detect_subagent_session", lambda cid: "")
    monkeypatch.setattr(sd, "resolve_session_ref", lambda ref: "aaaaaaaa-0000-4000-8000-000000000000")
    monkeypatch.setattr(sd, "resolve_session_track", lambda cid, trk: trk or "lane_policy_forensics")
    capsys.readouterr()
    rc = sd.cmd_self_rollover(
        Namespace(
            source="aaaaaaaa",
            track="lane_policy_forensics",
            mission="Continue audit",
            title="Ops Audit",
            model="",
            role="auto",
            workspace="",
            no_matrix=True,
            no_prune_unused=False,
            no_directive=False,
            dry_run=True,
            json=True,
            force=True,
            room="general",
            sender_cid="aaaaaaaa",
            sender_alias="ops",
        )
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["model"] == "gemini-helium-high"
    assert payload["stepped_down_from"] == "gemini-4-neon-high"
