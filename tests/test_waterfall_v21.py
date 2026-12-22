#!/usr/bin/env python3
"""Unit tests for Waterfall v2.1 & wm_sangha_dispatch self-rollover upgrades.

Covers:
  1. Verbatim active prompt preservation up to 4,000 chars + lossless envelope pointer >4,000 chars.
  2. Auto-inheritance of active policy pins & recent report paths when explicit invariants are empty.
  3. Coordinator vs worker role separation in wm_sangha_dispatch self-rollover & spawn.
  4. Fail-open colocated `jj` status snapshot + post-pour `wm-cpr-bridge verify` hook.
"""

from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
import json
import os
import stat
import sys
import types
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
WF_PATH = REPO_ROOT / "bin" / "wm-waterfall"
DISPATCH_PATH = Path(
    os.environ.get("WM_SANGHA_DISPATCH_PATH")
    or str(Path.home() / "SharedWorkspace" / "wm_sangha_dispatch.py")
)


def _load_module(name: str, path: Path, monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.setattr(sys, "path", list(sys.path))
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def wf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    wf_root = tmp_path / "wf"
    brain_dir = tmp_path / "brain"
    wf_root.mkdir(parents=True, exist_ok=True)
    brain_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("WM_WATERFALL_ROOT", str(wf_root))
    monkeypatch.setenv("WM_WATERFALL_DIR", str(wf_root))
    monkeypatch.setenv("WM_BRAIN_DIR", str(brain_dir))
    monkeypatch.setenv("WM_GANYING_DISABLE", "1")
    mod = _load_module("wm_waterfall_v21_test", WF_PATH, monkeypatch)
    monkeypatch.setattr(mod, "WF_ROOT", wf_root)
    monkeypatch.setattr(mod, "BRAIN_DIR", brain_dir)
    monkeypatch.setattr(mod, "GEN3_STORE", tmp_path / "gen3")
    monkeypatch.setattr(mod, "WM3", tmp_path / "missing_wm3")
    monkeypatch.setattr(mod, "WM_HANDOFF", tmp_path / "missing_handoff")
    monkeypatch.setattr(mod, "WM_SIM", tmp_path / "missing_sim")
    return mod


@pytest.fixture()
def dispatch_mod(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    if not DISPATCH_PATH.is_file():
        pytest.skip(f"wm_sangha_dispatch.py not found at {DISPATCH_PATH}")
    mod = _load_module("wm_sangha_dispatch_v21_test", DISPATCH_PATH, monkeypatch)
    wf_root = tmp_path / "wf"
    brain_dir = tmp_path / "brain"
    state_dir = tmp_path / "state"
    wf_root.mkdir(parents=True, exist_ok=True)
    brain_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(mod, "WATERFALL_ROOT", wf_root)
    monkeypatch.setattr(mod, "_INIT_WATERFALL_ROOT", wf_root)
    monkeypatch.setattr(mod, "BRAIN_DIR", brain_dir)
    monkeypatch.setattr(mod, "STATE_DIR", state_dir)
    monkeypatch.setattr(mod, "DISPATCH_LOG", state_dir / "dispatch_log.jsonl")
    monkeypatch.setattr(mod, "MATRIX_PATH", tmp_path / "AMBITION_MATRIX.md")
    monkeypatch.setattr(mod, "POLICY_PATH", tmp_path / "fleet_autonomy_policy.json")
    return mod


def _make_fake_bus() -> types.SimpleNamespace:
    return types.SimpleNamespace(
        is_session_archived=lambda cid: False,
        mark_session_archived=lambda cid, **kw: {"cid": cid, "status": "archived", **kw},
        record_dag_edge=lambda **kw: {"id": 1, **kw},
        transfer_leases=lambda src, dst: [],
        transfer_rollover_subscriptions=lambda src, dst: {"transferred": [], "retargeted": []},
        register_roster_alias=lambda *a, **kw: None,
    )


def _write_transcript(brain_dir: Path, cid: str, records: list[dict[str, Any]]) -> Path:
    tpath = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
    tpath.parent.mkdir(parents=True, exist_ok=True)
    tpath.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return tpath


def _make_exec(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


# ---------------------------------------------------------------------------
# Objective 1: Verbatim active prompt preservation (no 900/1600-char truncation)
# ---------------------------------------------------------------------------

def test_waterfall_pour_preserves_2500_char_prompt_verbatim(wf: types.ModuleType) -> None:
    tail_marker = "LOCAL_HARDWARE_AND_MODELS_END_MARKER_2500"
    sentence = "Run deterministic kernel verification across local hardware and local models. "
    prompt_2500 = (sentence * 35)[:2450].rstrip() + " " + tail_marker
    assert 2400 <= len(prompt_2500) <= 2600

    entry = wf.do_pour(
        track="v21_prompt_test",
        conv_prefix="aaa11111",
        pins=["immutable:NO_CLAUDE=1"],
        next_action=prompt_2500,
        save_gen3=False,
        include_siblings=False,
        synthetic_raw_md="# delta\nok",
        synthetic_src_tokens=50000,
        force=True,
    )
    crystal = Path(entry["crystal_path"]).read_text(encoding="utf-8")
    envelope = json.loads(Path(entry["action_envelope_path"]).read_text(encoding="utf-8"))

    assert tail_marker in crystal
    assert tail_marker in entry["next_action"]
    assert envelope["full_text"] == prompt_2500
    assert envelope["truncated"] is False


def test_waterfall_pour_over_4000_links_lossless_envelope(wf: types.ModuleType) -> None:
    head_marker = "HEAD_MARKER_5000"
    tail_marker = "TAIL_MARKER_5000"
    prompt_5000 = f"{head_marker} " + ("Complete step verification cleanly. " * 145) + f" {tail_marker}"
    assert len(prompt_5000) > 4500

    entry = wf.do_pour(
        track="v21_envelope_test",
        conv_prefix="bbb22222",
        pins=["immutable:NO_CLAUDE=1"],
        next_action=prompt_5000,
        save_gen3=False,
        include_siblings=False,
        synthetic_raw_md="# delta\nok",
        synthetic_src_tokens=60000,
        force=True,
    )
    crystal = Path(entry["crystal_path"]).read_text(encoding="utf-8")
    envelope = json.loads(Path(entry["action_envelope_path"]).read_text(encoding="utf-8"))

    assert head_marker in crystal
    assert "Lossless full action envelope:" in crystal
    assert envelope["truncated"] is True
    assert envelope["full_text"] == prompt_5000
    assert tail_marker in envelope["full_text"]
    assert len(entry["next_action"]) <= 4000


def test_dispatch_extract_tail_preserves_2500_char_user_input(dispatch_mod: types.ModuleType) -> None:
    cid = "11111111-2222-3333-4444-555555555555"
    tail_marker = "DISPATCH_USER_INPUT_END_MARKER_2500"
    prompt_2500 = ("Verify local hardware and local models carefully. " * 50)[:2450].rstrip() + f" {tail_marker}"
    _write_transcript(
        dispatch_mod.BRAIN_DIR,
        cid,
        [
            {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": f"<USER_REQUEST>{prompt_2500}</USER_REQUEST>"},
        ],
    )
    extracted = dispatch_mod._extract_transcript_tail_mission(cid)
    assert tail_marker in extracted
    assert len(extracted) >= 2450

    resolved = dispatch_mod._resolve_rollover_mission("worker_lane", cid, "")
    assert tail_marker in resolved


# ---------------------------------------------------------------------------
# Objective 2: Auto-inherit policy pins & recent report paths
# ---------------------------------------------------------------------------

def test_waterfall_auto_inherits_policies_and_reports_when_empty(
    wf: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    for k in ("NO_CLAUDE", "ZERO_EA", "NO_GROK", "RED_LANE"):
        monkeypatch.delenv(k, raising=False)

    cid = "ccc33333-4444-5555-6666-777777777777"
    _write_transcript(
        wf.BRAIN_DIR,
        cid,
        [
            {
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "content": (
                    "Policies: NO_CLAUDE=1 | ZERO_EA=1 | NO_GROK=1 | RED_LANE=HOLD. "
                    "Review /tmp/demo_artifacts/wave1a_summary_report.md and "
                    "/tmp/demo_artifacts/security_audit.json before sealing."
                ),
            }
        ],
    )
    entry = wf.do_pour(
        track="v21_autoinherit",
        conv_prefix=cid[:8],
        pins=[],
        next_action="Continue Wave 1A verification.",
        save_gen3=False,
        include_siblings=False,
        synthetic_raw_md="# delta\nno pins passed explicitly",
        synthetic_src_tokens=40000,
        force=True,
    )
    inv = entry["invariants"]
    assert len(inv) >= 6
    assert inv["NO_CLAUDE"]["value"] == "1"
    assert inv["ZERO_EA"]["value"] == "1"
    assert inv["NO_GROK"]["value"] == "1"
    assert inv["RED_LANE"]["value"] == "HOLD"
    report_vals = [v["value"] for k, v in inv.items() if k.startswith("REPORT_REF_")]
    assert "/tmp/demo_artifacts/wave1a_summary_report.md" in report_vals
    assert "/tmp/demo_artifacts/security_audit.json" in report_vals

    crystal = Path(entry["crystal_path"]).read_text(encoding="utf-8")
    assert "## [WATERFALL_INVARIANTS]" in crystal
    assert "NO_CLAUDE" in crystal
    assert "RED_LANE" in crystal


def test_waterfall_explicit_pins_skip_auto_inherit(
    wf: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NO_GROK", "1")
    entry = wf.do_pour(
        track="v21_explicit_pins",
        conv_prefix="ddd44444",
        pins=["immutable:CUSTOM_KEY=VAL"],
        next_action="NO_CLAUDE=1 RED_LANE=HOLD /tmp/x/final_report.md",
        save_gen3=False,
        include_siblings=False,
        synthetic_raw_md="# delta",
        synthetic_src_tokens=10000,
        force=True,
    )
    assert list(entry["invariants"].keys()) == ["CUSTOM_KEY"]
    assert entry["auto_inherited_invariants"] == []


# ---------------------------------------------------------------------------
# Objective 3: Interactive coordinator vs headless worker separation
# ---------------------------------------------------------------------------

def _make_rollover_args(**overrides: Any) -> argparse.Namespace:
    base = dict(
        source="aaaa0000-1111-2222-3333-444444444444",
        track="c_wave1a",
        mission="Continue coordinating Wave 1A lanes.",
        title="",
        model="gemini-4-neon-high",
        role="auto",
        workspace="",
        no_matrix=True,
        no_prune_unused=True,
        archive_swarm_workers=False,
        no_directive=False,
        dry_run=False,
        json=True,
        force=True,
        room="general",
        sender_cid="aaaa0000-1111-2222-3333-444444444444",
        sender_alias="coord",
    )
    base.update(overrides)
    return argparse.Namespace(**base)


def test_dispatch_self_rollover_role_separation(
    dispatch_mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    captured_prompts: list[str] = []
    monkeypatch.setitem(sys.modules, "sangha_ide_bus", _make_fake_bus())
    monkeypatch.setattr(
        dispatch_mod,
        "run_waterfall_pour",
        lambda **kw: {"pool_seq": 2, "epoch_spine_sha256": "deadbeef1234", "action_envelope_path": ""},
    )
    monkeypatch.setattr(dispatch_mod, "post_sangha_audit", lambda **kw: 1)
    monkeypatch.setattr(
        dispatch_mod,
        "call_agentapi_new",
        lambda title, model, prompt: (captured_prompts.append(prompt), {"ok": True, "new_cid": "bbbb0000-1111-2222-3333-444444444444"})[1],
    )

    # 1. Auto-detect coordinator on c_* track
    rc = dispatch_mod.cmd_self_rollover(_make_rollover_args(track="c_wave1a", role="auto"))
    assert rc == 0
    out1 = json.loads(capsys.readouterr().out)
    assert out1["role"] == "coordinator"
    assert "[Autonomous Worker Completion Invariant]" not in captured_prompts[-1]

    # 2. Explicit --role coordinator on non-c_* track
    rc = dispatch_mod.cmd_self_rollover(_make_rollover_args(track="worker_lane_1", role="coordinator"))
    assert rc == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["role"] == "coordinator"
    assert "[Autonomous Worker Completion Invariant]" not in captured_prompts[-1]

    # 3. Auto-detect coordinator for interactive human session (USER_INPUT at start)
    human_cid = "cccc0000-1111-2222-3333-444444444444"
    _write_transcript(
        dispatch_mod.BRAIN_DIR,
        human_cid,
        [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "Hello coordinator"}],
    )
    rc = dispatch_mod.cmd_self_rollover(_make_rollover_args(source=human_cid, track="custom_session", role="auto"))
    assert rc == 0
    out3 = json.loads(capsys.readouterr().out)
    assert out3["role"] == "coordinator"
    assert "[Autonomous Worker Completion Invariant]" not in captured_prompts[-1]

    # 4. Explicit --role worker stamps Worker Completion Invariant
    rc = dispatch_mod.cmd_self_rollover(_make_rollover_args(source=human_cid, track="c_wave1a", role="worker"))
    assert rc == 0
    out4 = json.loads(capsys.readouterr().out)
    assert out4["role"] == "worker"
    assert "[Autonomous Worker Completion Invariant]" in captured_prompts[-1]


def test_dispatch_spawn_role_separation(
    dispatch_mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    captured: list[str] = []
    monkeypatch.setattr(
        dispatch_mod,
        "call_agentapi_new",
        lambda title, model, prompt: (captured.append(prompt), {"ok": True, "new_cid": "dddd0000-1111-2222-3333-444444444444"})[1],
    )
    monkeypatch.setattr(dispatch_mod, "post_sangha_audit", lambda **kw: 1)

    for track, role, expect_worker_inv in [
        ("c_orchestrator", "auto", False),
        ("coordination_v2", "auto", False),
        ("lane_builder", "worker", True),
        ("lane_builder", "coordinator", False),
    ]:
        args = argparse.Namespace(
            track=track,
            title="Test Tab",
            prompt="Execute test mission.",
            model="gemini-4-hydrogen-medium",
            role=role,
            resource="",
            allow_leased=True,
            watch_by="",
            no_swarm_directive=False,
            grok_army=False,
            no_grok_army=False,
            repo="",
            room="general",
            sender_cid="aaaa0000-1111-2222-3333-444444444444",
            sender_alias="coord",
            dry_run=False,
        )
        rc = dispatch_mod.cmd_spawn(args)
        assert rc == 0
        res = json.loads(capsys.readouterr().out)
        assert res["role"] == ("worker" if expect_worker_inv else "coordinator")
        assert ("[Autonomous Worker Completion Invariant]" in captured[-1]) is expect_worker_inv


# ---------------------------------------------------------------------------
# Objective 4: Colocated `jj` snapshot + post-pour CPR auto-verify (fail-open)
# ---------------------------------------------------------------------------

def test_waterfall_jj_snapshot_and_cpr_bridge_verify(
    wf: types.ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo_jj"
    op_heads = repo / ".jj" / "repo" / "op_heads" / "heads"
    op_heads.mkdir(parents=True)
    (op_heads / "abcdef0123456789").write_text("", encoding="utf-8")

    bin_dir = tmp_path / "mock_bin"
    bin_dir.mkdir()
    _make_exec(
        bin_dir / "jj",
        "#!/usr/bin/env python3\n"
        "print('Working copy changes:')\n"
        "print('M foo.py')\n"
        "print('Working copy  (@) : kpqxyzmw 1a2b3c4d (no description set)')\n",
    )
    mock_bridge = _make_exec(
        bin_dir / "wm-cpr-bridge",
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "print(json.dumps({'valid': True, 'sig_status': 'verified', 'schema': 'wm-receipt/1.2'}))\n",
    )
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("WM_CPR_BRIDGE_BIN", str(mock_bridge))

    entry = wf.do_pour(
        track="v21_jj_cpr",
        conv_prefix="eee55555",
        pins=["immutable:NO_CLAUDE=1"],
        next_action="Verify jj and cpr bridge hooks.",
        cwd=str(repo),
        save_gen3=False,
        include_siblings=False,
        synthetic_raw_md="# delta",
        synthetic_src_tokens=20000,
        force=True,
    )
    assert entry["jj_change_id"] == "kpqxyzmw"
    assert entry["jj_op_id"] == "abcdef0123456789"
    assert entry["cpr_verify_verdict"] == "VALID"

    rec_path = Path(entry["crystal_path"]).parent / "pool_001_handoff_receipt.json"
    assert rec_path.is_file()
    rec = json.loads(rec_path.read_text(encoding="utf-8"))
    assert rec["jj_change_id"] == "kpqxyzmw"
    assert rec["jj_op_id"] == "abcdef0123456789"
    assert rec["cpr_verify_verdict"] == "VALID"

    crystal = Path(entry["crystal_path"]).read_text(encoding="utf-8")
    assert "JJ Snapshot:" in crystal
    assert "kpqxyzmw" in crystal


def test_waterfall_jj_and_cpr_bridge_fail_open(
    wf: types.ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo_jj_fail"
    (repo / ".jj").mkdir(parents=True)

    bin_dir = tmp_path / "fail_bin"
    bin_dir.mkdir()
    _make_exec(
        bin_dir / "jj",
        "#!/usr/bin/env python3\nimport sys\nsys.stderr.write('jj boom\\n')\nsys.exit(1)\n",
    )
    mock_bridge = _make_exec(
        bin_dir / "wm-cpr-bridge",
        "#!/usr/bin/env python3\nimport sys\nsys.stderr.write('bridge boom\\n')\nsys.exit(2)\n",
    )
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("WM_CPR_BRIDGE_BIN", str(mock_bridge))

    entry = wf.do_pour(
        track="v21_fail_open",
        conv_prefix="fff66666",
        pins=["immutable:NO_CLAUDE=1"],
        next_action="Fail-open check.",
        cwd=str(repo),
        save_gen3=False,
        include_siblings=False,
        synthetic_raw_md="# delta",
        synthetic_src_tokens=15000,
        force=True,
    )
    assert entry["pool_seq"] == 1
    assert entry["jj_snapshot"]["ok"] is False
    assert entry["cpr_verify_verdict"] == "ERROR"
