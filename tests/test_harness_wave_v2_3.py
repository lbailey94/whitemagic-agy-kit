#!/usr/bin/env python3
"""Regression tests for Wave 4 / W11 — Harness Efficiency Wave v2.3."""
from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

KIT = Path(__file__).resolve().parent.parent
SHARED = Path("/home/lucas/SharedWorkspace")
STAGED_DISPATCH = SHARED / ".wm_sangha_dispatch.py.w11_staged"
LIVE_DISPATCH = SHARED / "wm_sangha_dispatch.py"
DISPATCH_PATH = Path(os.environ.get("WM_TEST_DISPATCH_PATH") or (STAGED_DISPATCH if STAGED_DISPATCH.is_file() else LIVE_DISPATCH))
WATERFALL_BIN = KIT / "bin" / "wm-waterfall"
CPR_BRIDGE_BIN = KIT / "bin" / "wm-cpr-bridge"
PRE_HOOK = KIT / "plugin" / "hooks" / "pre_tool_guard.py"
POST_HOOK = KIT / "plugin" / "hooks" / "post_tool_sim.py"
LANE_PROMOTER = KIT / "plugin" / "hooks" / "lane_promoter.py"
STOP_HOOK = KIT / "plugin" / "hooks" / "stop_telemetry.py"


def _load_mod(path: Path, name: str):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    loader.exec_module(mod)
    return mod


def test_barrier_dual_spawn_dedup_suppresses_parent_resurrect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    orig_sys_path = list(sys.path)
    try:
        sd = _load_mod(DISPATCH_PATH, "wm_sd_v23_barrier")
        state_dir = tmp_path / "sangha"
        state_dir.mkdir()
        monkeypatch.setattr(sd, "STATE_DIR", state_dir)
        monkeypatch.setattr(sd, "read_thermal_governor", lambda *a, **kw: {"regime": "COOL", "max_temp_c": 45.0})

        parent_cid = "7088c659-79fd-47dc-902c-f0be2823e81b"
        new_cid = "c79021d8-2834-4f27-9b0d-e3e9f7ffa9ad"
        trig = "barrier:all_done:fractal_v3_demo"

        merge_calls: list[dict] = []
        dispatch_calls: list[dict] = []

        def fake_run_captured(fn, ns):
            if fn is sd.cmd_merge:
                merge_calls.append({"target_track": ns.target_track})
                return {"ok": True, "action": "merge", "new_cid": new_cid, "merged_crystal_path": str(tmp_path / "m.md")}
            if fn is sd.cmd_dispatch:
                dispatch_calls.append({"target": ns.target, "mode": ns.mode})
                return {"ok": True, "action": "resurrect", "new_cid": "48b62114-dead-beef"}
            return {"ok": False}

        monkeypatch.setattr(sd, "_run_captured", fake_run_captured)

        args = argparse.Namespace(room="", sender_cid="", sender_alias="test", cooldown_s=0, hourly_wake_cap=10, threshold=95000)
        sub_merge = {
            "id": 268,
            "action": "merge",
            "trigger_expr": trig,
            "subscriber_cid": parent_cid,
            "subscriber_track": "fractal_autoflow_v3",
            "subscriber_alias": "parent",
            "workspace": str(tmp_path),
            "match_detail": "2/2 done",
            "mission": json.dumps({
                "parent_cid": parent_cid,
                "parent_track": "fractal_autoflow_v3",
                "target_track": "fractal_autoflow_v3_merged",
                "children": ["branch_a", "branch_b"],
                "wake_coordinator": True,  # Even legacy subscriptions must not dual-spawn
            }),
        }
        res_merge = sd._execute_subscription(sub_merge, args)
        assert res_merge["ok"] is True
        assert res_merge["new_cid"] == new_cid
        assert res_merge["coordinator_wake_suppressed"] is True
        assert len(merge_calls) == 1
        assert len(dispatch_calls) == 0

        # Duplicate wake/resurrect subscription on same barrier must be suppressed cleanly
        sub_wake = {**sub_merge, "id": 269, "action": "wake", "mission": "inspect"}
        res_wake = sd._execute_subscription(sub_wake, args)
        assert res_wake["ok"] is True
        assert res_wake["action"] == "suppressed_barrier_duplicate"
        assert res_wake["owner_cid"] == new_cid
        assert len(dispatch_calls) == 0

        # Duplicate merge on same barrier must also be suppressed
        res_merge2 = sd._execute_subscription(sub_merge, args)
        assert res_merge2["ok"] is True
        assert res_merge2["action"] == "suppressed_barrier_duplicate"
        assert len(merge_calls) == 1
    finally:
        sys.path[:] = orig_sys_path


def test_fork_propagates_all_immutable_pins_and_namespaces_reports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    orig_sys_path = list(sys.path)
    try:
        sd = _load_mod(DISPATCH_PATH, "wm_sd_v23_fork")
        for k, v in (
            ("NO_CLAUDE", "1"),
            ("NO_GROK", "1"),
            ("ZERO_EA", "1"),
            ("NO_VERTEX", "1"),
            ("NO_PUSH", "1"),
            ("OUTBOUND_COMMS", "HOLD"),
        ):
            monkeypatch.setenv(k, v)

        parent_crystal = tmp_path / "parent" / "LATEST_TURN0_CRYSTAL.md"
        parent_crystal.parent.mkdir(parents=True)
        parent_crystal.write_text(
            "\n".join([
                "# [EPOCH_SPINE] Track: `fractal_autoflow_v3` (Immutable Cache Prefix)",
                "",
                "## [WATERFALL_INVARIANTS] Verbatim Typed Pins",
                "- `NO_CLAUDE` [`immutable`] = `1`",
                "- `NO_GROK` [`immutable`] = `1`",
                "- `NO_PUSH` [`immutable`] = `1`",
                "- `NO_VERTEX` [`immutable`] = `1`",
                "- `OUTBOUND_COMMS` [`immutable`] = `HOLD`",
                "- `REPORT_REF_1` [`versioned`] = `/tmp/branch_note.md`",
                "- `ZERO_EA` [`immutable`] = `1`",
                "",
                "---",
                "## [POOL_DELTA] Pool `#1` · Spine SHA `27937beaa78b`",
                "- **Source Conv:** `7088c659-79fd-47dc-902c-f0be2823e81b`",
            ]),
            encoding="utf-8",
        )
        parent_parsed = sd.parse_turn0_crystal(parent_crystal)

        md_a = sd._build_fork_child_crystal(
            parent_parsed=parent_parsed,
            parent_track="fractal_autoflow_v3",
            parent_cid="7088c659-79fd-47dc-902c-f0be2823e81b",
            child_track="fractal_v3_branch_a",
            branch_name="branch_a",
            write_lane="drafts/a",
            forbidden_lanes=["drafts/b"],
            mission="Do A",
        )
        md_b = sd._build_fork_child_crystal(
            parent_parsed=parent_parsed,
            parent_track="fractal_autoflow_v3",
            parent_cid="7088c659-79fd-47dc-902c-f0be2823e81b",
            child_track="fractal_v3_branch_b",
            branch_name="branch_b",
            write_lane="drafts/b",
            forbidden_lanes=["drafts/a"],
            mission="Do B",
        )
        ca = tmp_path / "branch_a" / "LATEST_TURN0_CRYSTAL.md"
        cb = tmp_path / "branch_b" / "LATEST_TURN0_CRYSTAL.md"
        ca.parent.mkdir()
        cb.parent.mkdir()
        ca.write_text(md_a, encoding="utf-8")
        cb.write_text(md_b, encoding="utf-8")

        pa = sd.parse_turn0_crystal(ca)
        pb = sd.parse_turn0_crystal(cb)
        for lock in ("NO_CLAUDE", "NO_GROK", "ZERO_EA", "NO_VERTEX", "NO_PUSH", "OUTBOUND_COMMS"):
            assert lock in pa["invariants"] and pa["invariants"][lock]["lifecycle"] == "immutable"
            assert lock in pb["invariants"] and pb["invariants"][lock]["lifecycle"] == "immutable"
        assert "REPORT_REF_1" not in pa["invariants"]
        assert "REPORT_REF_1" not in pb["invariants"]
        assert "REPORT_REF_BRANCH_A_1" in pa["invariants"]
        assert "REPORT_REF_BRANCH_B_1" in pb["invariants"]

        synth = sd.synthesize_merged_crystal(
            resolved_children=[
                {"track": "fractal_v3_branch_a", "cid": "aaa11111", "crystal_path": ca},
                {"track": "fractal_v3_branch_b", "cid": "bbb22222", "crystal_path": cb},
            ],
            explicit_cpr_paths=[],
            target_track="fractal_autoflow_v3_merged",
            mission="Converge",
        )
        assert synth["conflicts"] == []
    finally:
        sys.path[:] = orig_sys_path


def test_waterfall_drops_grok_default_and_preserves_fork_pins(tmp_path: Path) -> None:
    orig_sys_path = list(sys.path)
    try:
        wf = _load_mod(WATERFALL_BIN, "wm_wf_v23")
        assert "grok_fleet_blitz" not in wf.DEFAULT_TRACK_POLICIES

        policy_file = tmp_path / "track_policy.json"
        env = {
            **os.environ,
            "WM_WATERFALL_DIR": str(tmp_path / "wf"),
            "WM_WATERFALL_POLICY_FILE": str(policy_file),
            "WM_GANYING_DISABLE": "1",
        }
        res = subprocess.run([sys.executable, "-S", str(WATERFALL_BIN), "policy", "list"], capture_output=True, text=True, env=env, check=True)
        data = json.loads(res.stdout)
        assert "grok_fleet_blitz" not in data["tracks"]

        seeded = tmp_path / "seeded.md"
        seeded.write_text(
            "\n".join([
                "# [EPOCH_SPINE] Track: `parent` (Immutable Cache Prefix)",
                "",
                "## [WATERFALL_INVARIANTS] Verbatim Typed Pins",
                "- `NO_CLAUDE` [`immutable`] = `1`",
                "- `NO_GROK` [`immutable`] = `1`",
                "- `NO_PUSH` [`immutable`] = `1`",
                "- `NO_VERTEX` [`immutable`] = `1`",
                "- `OUTBOUND_COMMS` [`immutable`] = `HOLD`",
                "- `ZERO_EA` [`immutable`] = `1`",
                "",
                "- **REPORT_PIN_NAMESPACE:** `REPORT_REF_BRANCH_A`",
                "See /home/lucas/SharedWorkspace/drafts/a/BRANCH_A_RECEIPT.md",
            ]),
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {}, clear=False):
            for k in ("NO_VERTEX", "NO_PUSH", "OUTBOUND_COMMS"):
                os.environ.pop(k, None)
            extracted = wf._auto_extract_invariants(
                tpath=None,
                prev_ent={},
                prev_crystal_path=seeded,
                track="fractal_v3_branch_a",
            )
        assert "immutable:NO_VERTEX=1" in extracted
        assert "immutable:NO_PUSH=1" in extracted
        assert "immutable:OUTBOUND_COMMS=HOLD" in extracted
        assert any(x.startswith("versioned:REPORT_REF_BRANCH_A_1=") for x in extracted)
    finally:
        sys.path[:] = orig_sys_path


def test_cpr_bridge_publish_sets_telemetry_cpr_received(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    orig_sys_path = list(sys.path)
    try:
        sd = _load_mod(DISPATCH_PATH, "wm_sd_v23_cpr")
        st = _load_mod(STOP_HOOK, "wm_st_v23_cpr")
        cache_dir = tmp_path / "cache"
        ledger = cache_dir / "cpr_bridge.jsonl"
        state_dir = tmp_path / "sangha"
        monkeypatch.setenv("WM_HANDOFF_CACHE_DIR", str(cache_dir))
        monkeypatch.setenv("WM_CPR_BRIDGE_LEDGER", str(ledger))
        monkeypatch.setenv("WM_CPR_BRIDGE_BIN", str(CPR_BRIDGE_BIN))
        monkeypatch.setattr(sd, "STATE_DIR", state_dir)

        crystal = tmp_path / "LATEST_TURN0_CRYSTAL.md"
        crystal.write_text("# [EPOCH_SPINE] Track: `t`\nDone.\n", encoding="utf-8")
        cid = "917b8407-7b19-41bb-bc80-fac1010538cb"
        pub = sd._publish_cpr_bridge_best_effort(conv_id=cid, track="t", crystal_path=crystal, summary="branch done")
        assert pub["published"] is True
        assert ledger.is_file()
        assert st._cpr_bridge_has_conv(cid) is True
        assert st._valve_has_post_cpr_complete(cid, "") is True
    finally:
        sys.path[:] = orig_sys_path


def test_wedge_a_session_fallback_scope_and_promotion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ptg = _load_mod(PRE_HOOK, "ptg_v23_wedge")
    lp = _load_mod(LANE_PROMOTER, "lp_v23_wedge")
    shadow_log = tmp_path / "xp_shadow_observations.jsonl"
    monkeypatch.setenv("WM_LAKSHMI_DIR", str(tmp_path))
    monkeypatch.setenv("WM_XP_SHADOW_LOG", str(shadow_log))
    monkeypatch.setenv("WM_XP_SHADOW_OFF", "0")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "env-conv-12345678")

    # 1. Env fallback populates session_id when conversationId is absent
    rec = ptg._record_xp_shadow_observation(
        "read_file",
        {"Path": "/home/lucas/.gemini/config/plugins/whitemagic-agy-kit/hooks/pre_tool_guard.py"},
        {},
        [],
    )
    assert rec is not None
    assert rec["session_id"] == "env-conv-12345678"[:16]
    assert rec["scope_root_class"] == "gemini_config"

    # 2. Scope classes match across pre_tool_guard & lane_promoter
    assert lp._classify_scope_root("/home/lucas/.gemini/config/foo.json") == "gemini_config"
    s_swarm = ptg._xp_canonical_skeleton("swarm", {"action": "status"}, {}, [])
    assert s_swarm["scope_root_class"] == "control_plane"
    s_mcp = ptg._xp_canonical_skeleton("call_mcp_tool", {"ServerName": "whitemagic", "ToolName": "memory_recall"}, {}, [])
    assert s_mcp["scope_root_class"] == "mcp_tool"
    s_rel = ptg._xp_canonical_skeleton("edit_file", {"Path": "plugin/hooks/x.py"}, {"cwd": "/home/lucas/Desktop/front burner/repos/whitemagic-agy-kit"}, [])
    assert s_rel["scope_root_class"] == "repo_workspace"
    s_json = ptg._xp_canonical_skeleton(
        "mcp_whitemagic-agy-kit_fast_apply_edits",
        {"edits": json.dumps([{"path": "/home/lucas/SharedWorkspace/drafts/a.md", "hunks": []}])},
        {},
        [],
    )
    assert s_json["scope_root_class"] == "shared_drafts"
    s_cmd = ptg._xp_canonical_skeleton("run_command", {"CommandLine": "cat /home/lucas/SharedWorkspace/board/x.md"}, {}, ["cat /home/lucas/SharedWorkspace/board/x.md"])
    assert s_cmd["scope_root_class"] == "shared_board"

    # 3. post_tool_sim counts distinct session_id via pattern_sessions and promotes to green
    env = {
        **os.environ,
        "WM_LAKSHMI_DIR": str(tmp_path),
        "WM_AGENT_ID": "hydrogen-builder",
        "WM_XP_SHADOW_OFF": "0",
    }
    base_args = {"Path": "/home/lucas/SharedWorkspace/drafts/read.md"}
    for i in range(6):
        sess = "sess-alpha" if i < 3 else "sess-beta"
        payload = {"conversation_id": sess, "toolCall": {"name": "read_file", "args": base_args}}
        p = subprocess.run([sys.executable, str(POST_HOOK)], input=json.dumps(payload), text=True, capture_output=True, env=env, check=True)
        assert p.returncode == 0

    skel = ptg._xp_canonical_skeleton("read_file", base_args, {}, [])
    con = sqlite3.connect(tmp_path / "pattern_ledger.db")
    row = con.execute(
        "SELECT n_clean, d_sessions, last_lane, promoted_at, last_session_id FROM patterns WHERE pattern_hash=?",
        (skel["pattern_hash"],),
    ).fetchone()
    ps_count = con.execute("SELECT COUNT(DISTINCT session_id) FROM pattern_sessions WHERE pattern_hash=?", (skel["pattern_hash"],)).fetchone()[0]
    con.close()
    assert row is not None
    assert row[0] == 6
    assert row[1] == 2
    assert ps_count == 2
    assert row[2] == "green"
    assert row[3] is not None
    assert row[4] == "sess-beta"
