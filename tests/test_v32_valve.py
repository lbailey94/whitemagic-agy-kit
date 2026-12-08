"""Unit tests for Braid v3.2 Lakshmi Valve upgrades in stop_telemetry.py."""
from __future__ import annotations

import importlib.util
import json
import os
import time
from pathlib import Path

import pytest

INSTALLED_STOP = Path.home() / ".gemini/config/plugins/whitemagic-agy-kit/hooks/stop_telemetry.py"
REPO_ROOT = Path(__file__).resolve().parents[1]
REPO_STOP = REPO_ROOT / "plugin/hooks/stop_telemetry.py"

CID = "aaaaaaaa-1111-2222-3333-444444444444"
SUB_CID = "bbbbbbbb-1111-2222-3333-444444444444"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def st():
    return _load(INSTALLED_STOP, "v32_stop_telemetry")


@pytest.fixture
def env(tmp_path, monkeypatch):
    for k in list(os.environ):
        if k.startswith(("WM_VALVE_", "ANTIGRAVITY_")) or k in (
            "WM_AUTO_WATERFALL",
            "WM_WATERFALL_ROOT",
            "WM_WATERFALL_DIR",
            "WM_WATERFALL_BIN",
            "WM_SANGHA_DISPATCH_BIN",
            "WM_HANDOFF_BIN",
        ):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("WM_WATERFALL_ROOT", str(tmp_path / "waterfall"))
    monkeypatch.setenv("WM_HANDOFF_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("WM_BRAIN_ROOT", str(tmp_path / "brain"))
    (tmp_path / "brain").mkdir()
    (tmp_path / "waterfall").mkdir()
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "127.0.0.1:42001")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "csrf-test-token")
    return tmp_path


@pytest.fixture
def spawns(st, monkeypatch):
    calls = []
    monkeypatch.setattr(
        st,
        "_spawn_detached",
        lambda cmd, env=None, log_path=None: calls.append({"cmd": list(cmd), "env": env, "log": log_path}),
    )
    return calls


def _fake_bin(tmp_path: Path, name: str) -> str:
    b = tmp_path / name
    b.write_text("#!/bin/sh\nexit 0\n")
    b.chmod(0o755)
    return str(b)


def _write_transcript(path: Path, events: list[dict]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    return str(path)


def _payload(env: Path, tp: str, workspace: Path | None = None, **extra) -> dict:
    ws = str(workspace) if workspace is not None else str(env / "ws_project")
    d = {
        "conversationId": CID,
        "cwd": ws,
        "workspacePaths": [ws] if ws else [],
        "transcriptPath": tp,
        "terminationReason": "NO_TOOL_CALL",
        "fullyIdle": True,
    }
    d.update(extra)
    return d


def _setup_bins(env: Path, monkeypatch) -> tuple[str, str, str]:
    disp = _fake_bin(env, "wm-sangha-dispatch")
    wf = _fake_bin(env, "wm-waterfall")
    hb = _fake_bin(env, "wm-handoff")
    monkeypatch.setenv("WM_SANGHA_DISPATCH_BIN", disp)
    monkeypatch.setenv("WM_WATERFALL_BIN", wf)
    monkeypatch.setenv("WM_HANDOFF_BIN", hb)
    return disp, wf, hb


# ── 1. Track resolution & tier-aware binding ────────────────────────────────────


def test_active_binding_checked_before_turn0_crystal(st, env):
    wf = env / "waterfall"
    (wf / "alpha_crystal").mkdir(parents=True)
    (wf / "alpha_crystal" / "LATEST_TURN0_CRYSTAL.md").write_text(f"conv: {CID}\n")
    (wf / "zeta_bound").mkdir(parents=True)
    (wf / "zeta_bound" / "active_binding.json").write_text(json.dumps({"active_conv": CID}))
    assert st._valve_resolve_track(CID, {}, stats={"model": "gemini-4-neon-high"}) == "zeta_bound"

    # Also matches conv_id == cid[:8], while distinct UUID with same prefix does NOT match
    (wf / "zeta_bound" / "active_binding.json").write_text(json.dumps({"conv_id": CID[:8]}))
    assert st._valve_resolve_track(CID, {}, stats={"model": "gemini-4-neon-high"}) == "zeta_bound"

    (wf / "zeta_bound" / "active_binding.json").write_text(
        json.dumps({"conv_id": f"{CID[:8]}-9999-9999-9999-999999999999"})
    )
    assert st._valve_resolve_track(CID, {}, stats={"model": "gemini-4-neon-high"}) == "alpha_crystal"


def test_hydrogen_autobind_writes_binding_and_respects_dry_run(st, env, spawns, monkeypatch):
    _setup_bins(env, monkeypatch)
    tp = _write_transcript(env / "t1.jsonl", [{"type": "PLANNER_RESPONSE", "input_tokens": 100, "cache_read_tokens": 171_900}])
    ws = env / "my cool repo"
    ws.mkdir()

    # Dry run resolves track cleanly without writing active_binding.json
    monkeypatch.setenv("WM_VALVE_DRY_RUN", "1")
    r_dry = st.evaluate_lakshmi_valve(_payload(env, tp, workspace=ws), {"last_ctx": 172_000, "model": "gemini-4-hydrogen-high"}, time.time())
    assert r_dry["track"] == "auto_my_cool_repo"
    assert r_dry["stage"] == "orange_rollover"
    assert not (env / "waterfall" / "auto_my_cool_repo" / "active_binding.json").exists()

    # Non-dry-run atomically writes active_binding.json
    monkeypatch.delenv("WM_VALVE_DRY_RUN")
    r_live = st.evaluate_lakshmi_valve(_payload(env, tp, workspace=ws), {"last_ctx": 172_000, "model": "gemini-4-hydrogen-high"}, time.time())
    assert r_live["track"] == "auto_my_cool_repo"
    ab = env / "waterfall" / "auto_my_cool_repo" / "active_binding.json"
    assert ab.is_file()
    ab_data = json.loads(ab.read_text())
    assert ab_data["conv_id"] == CID and ab_data["active_conv"] == CID

    # No workspace -> fallback rollover_<cid[:8]>
    ab.unlink()
    (env / "xdg" / "sangha" / f"rollover_inflight_{CID[:8]}.lock").unlink(missing_ok=True)
    r_nows = st.evaluate_lakshmi_valve(_payload(env, tp, workspace=Path("")), {"last_ctx": 172_000}, time.time())
    assert r_nows["track"] == f"rollover_{CID[:8]}"
    assert (env / "waterfall" / f"rollover_{CID[:8]}" / "active_binding.json").is_file()


def test_hydrogen_autobind_opt_out_and_neon_stays_track_bound(st, env, spawns, monkeypatch):
    _setup_bins(env, monkeypatch)
    tp = _write_transcript(env / "t2.jsonl", [{"type": "PLANNER_RESPONSE", "input_tokens": 100, "cache_read_tokens": 135_900}])

    monkeypatch.setenv("WM_VALVE_HYDROGEN_AUTO", "0")
    r_h = st.evaluate_lakshmi_valve(_payload(env, tp), {"last_ctx": 172_000, "model": "gemini-4-hydrogen-high"}, time.time())
    assert r_h["reason"] == "untracked_session" and r_h["track"] == ""

    monkeypatch.setenv("WM_VALVE_HYDROGEN_AUTO", "1")
    r_n = st.evaluate_lakshmi_valve(_payload(env, tp), {"last_ctx": 136_000, "model": "gemini-4-neon-high"}, time.time())
    assert r_n["reason"] == "untracked_session" and r_n["track"] == ""


# ── 2. Neon 95k threshold & pending operator question guard ─────────────────────


@pytest.mark.parametrize(
    "last_event,expect_blocked",
    [
        ({"type": "PLANNER_RESPONSE", "content": "All tests pass and diffs are clean."}, False),
        ({"type": "PLANNER_RESPONSE", "content": "Should we proceed with deploy?"}, True),
        ({"type": "PLANNER_RESPONSE", "content": "Ready to roll on phase 2."}, True),
        ({"type": "PLANNER_RESPONSE", "content": "Should I push the tag now."}, True),
        ({"type": "PLANNER_RESPONSE", "content": "Would you like me to archive it."}, True),
        ({"type": "PLANNER_RESPONSE", "content": "Please confirm before proceeding."}, True),
        (
            {
                "type": "PLANNER_RESPONSE",
                "content": "Checking options",
                "tool_calls": [{"name": "ask_question", "args": {"questions": []}}],
            },
            True,
        ),
    ],
)
def test_neon_95k_threshold_and_pending_question_guard(st, env, spawns, monkeypatch, last_event, expect_blocked):
    _setup_bins(env, monkeypatch)
    monkeypatch.setenv("WM_VALVE_TRACK", "neon_trk")
    events = [
        {"type": "PLANNER_RESPONSE", "content": "Earlier question?"},
        last_event,
    ]
    tp = _write_transcript(env / "t_neon.jsonl", events)
    r = st.evaluate_lakshmi_valve(_payload(env, tp), {"last_ctx": 136_000, "model": "gemini-4-neon-high"}, time.time())
    if expect_blocked:
        assert r["stage"] == "orange_blocked"
        assert r["reason"] == "pending_operator_question"
        assert not any("self-rollover" in c["cmd"] for c in spawns)
    else:
        assert r["stage"] == "orange_rollover"
        assert any("self-rollover" in c["cmd"] for c in spawns)


def test_neon_orange_threshold_env_override(st, env, spawns, monkeypatch):
    _setup_bins(env, monkeypatch)
    monkeypatch.setenv("WM_VALVE_TRACK", "neon_trk")
    monkeypatch.setenv("WM_VALVE_NEON_ORANGE_THRESHOLD", "150000")
    tp = _write_transcript(env / "t_neon_ov.jsonl", [{"type": "PLANNER_RESPONSE", "content": "Done."}])
    r = st.evaluate_lakshmi_valve(_payload(env, tp), {"last_ctx": 136_000, "model": "gemini-4-neon-high"}, time.time())
    assert r["stage"] == "amber_shadow"
    assert not any("self-rollover" in c["cmd"] for c in spawns)


# ── 3. Active tasks quiescence fix ──────────────────────────────────────────────


def test_active_tasks_subagent_quiescence_and_swarm_phases(st, env, spawns, monkeypatch):
    _setup_bins(env, monkeypatch)
    monkeypatch.setenv("WM_VALVE_TRACK", "trk")
    tp = _write_transcript(env / "main.jsonl", [{"type": "PLANNER_RESPONSE", "content": "Main done."}])
    now = time.time()

    sub_dir = env / "brain" / CID / ".system_generated" / "subagents"
    sub_dir.mkdir(parents=True)

    # (a) Subagent ALIVE but transcript mtime > 60s stale -> idle (NOT active)
    (sub_dir / "s_stale.json").write_text(json.dumps({"state": "SUBAGENT_STATE_ALIVE", "conversationId": SUB_CID}))
    sub_tp_stale = Path(
        _write_transcript(
            env / "brain" / SUB_CID / ".system_generated" / "logs" / "transcript.jsonl",
            [{"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command"}]}],
        )
    )
    os.utime(sub_tp_stale, (now - 120, now - 120))

    # (b) Subagent ALIVE, fresh transcript, stem fallback, last PLANNER_RESPONSE has no tool_calls -> idle
    (sub_dir / "stem_idle.json").write_text(json.dumps({"state": "SUBAGENT_STATE_ALIVE"}))
    _write_transcript(
        env / "brain" / "stem_idle" / ".system_generated" / "logs" / "transcript.jsonl",
        [{"type": "PLANNER_RESPONSE", "content": "Finished."}],
    )

    # (c) Swarm WAITING and IDLE workers -> ignored
    swarm_dir = env / "brain" / CID / ".system_generated" / "swarm"
    swarm_dir.mkdir(parents=True)
    (swarm_dir / "members.json").write_text(
        json.dumps(
            {
                "members": {
                    "coordinator": {"role": "coordinator", "conversation_id": CID},
                    "w_wait": {"role": "worker", "phase": "WAITING", "killed": False},
                    "w_idle": {"role": "worker", "phase": "IDLE", "killed": False},
                }
            }
        )
    )

    pay = _payload(env, tp)
    assert st._valve_active_tasks(pay, CID, now=now) == 0
    r_ok = st.evaluate_lakshmi_valve(pay, {"last_ctx": 172_000}, now)
    assert r_ok["stage"] == "orange_rollover"

    # Now add a truly active subagent (fresh mtime + tool_calls) -> blocks
    (env / "xdg" / "sangha" / f"rollover_inflight_{CID[:8]}.lock").unlink()
    (sub_dir / "s_live.json").write_text(json.dumps({"state": "SUBAGENT_STATE_ALIVE", "conversation_id": "live_sub"}))
    _write_transcript(
        env / "brain" / "live_sub" / ".system_generated" / "logs" / "transcript.jsonl",
        [{"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "read_file"}]}],
    )
    assert st._valve_active_tasks(pay, CID, now=now) == 1
    r_blk = st.evaluate_lakshmi_valve(pay, {"last_ctx": 172_000}, now)
    assert r_blk["stage"] == "orange_blocked" and r_blk["reason"] == "active_tasks"

    # Swap live subagent off, test WORKING swarm worker -> blocks
    (sub_dir / "s_live.json").unlink()
    (swarm_dir / "members.json").write_text(
        json.dumps(
            {
                "members": {
                    "coordinator": {"role": "coordinator", "conversation_id": CID},
                    "w_work": {"role": "worker", "phase": "WORKING", "killed": False},
                }
            }
        )
    )
    assert st._valve_active_tasks(pay, CID, now=now) == 1


# ── 4. Shadow pour + mission carry ──────────────────────────────────────────────


def test_shadow_pour_uses_wm_waterfall_and_falls_back_to_handoff(st, env, spawns, monkeypatch):
    _, wf, hb = _setup_bins(env, monkeypatch)
    monkeypatch.setenv("WM_VALVE_TRACK", "trk")
    tp = _write_transcript(env / "main.jsonl", [{"type": "PLANNER_RESPONSE", "content": "Step 1"}])
    now = time.time()

    r1 = st.evaluate_lakshmi_valve(_payload(env, tp), {"last_ctx": 120_000}, now)
    assert r1["stage"] == "amber_shadow"
    assert spawns[0]["cmd"] == [wf, "shadow-draft", "--track", "trk", "--conv", CID[:8]]
    assert spawns[0]["env"]["WM_WATERFALL_ROOT"] == str(env / "waterfall")

    # Fallback when wm-waterfall is missing
    monkeypatch.setattr(st, "_valve_resolve_bin", lambda env_name, name: None if name == "wm-waterfall" else hb)
    r2 = st.evaluate_lakshmi_valve(_payload(env, tp), {"last_ctx": 132_000}, now + 400)
    assert r2["stage"] == "amber_shadow"
    assert str(env / "waterfall" / "trk" / "SHADOW_CRYSTAL.md") in spawns[1]["cmd"]
    assert "--no-waterfall" in spawns[1]["cmd"]


def test_mission_carry_priority_and_1200_bound(st, env, spawns, monkeypatch):
    _setup_bins(env, monkeypatch)
    monkeypatch.setenv("WM_VALVE_TRACK", "trk_m")
    tdir = env / "waterfall" / "trk_m"
    tdir.mkdir(parents=True)
    tp = _write_transcript(
        env / "m.jsonl",
        [
            {"type": "USER_INPUT", "content": "From user"},
            {"type": "PLANNER_RESPONSE", "content": "From transcript"},
        ],
    )

    # 4. Transcript fallback
    assert st._valve_extract_mission("trk_m", tp) == "From transcript"

    # 3. LATEST_TURN0_CRYSTAL.md ### Immediate Next Action beats transcript
    (tdir / "LATEST_TURN0_CRYSTAL.md").write_text(
        "# Header\n### Immediate Next Action\nRun verification suite\n---\n### Other\n",
        encoding="utf-8",
    )
    assert st._valve_extract_mission("trk_m", tp) == "Run verification suite"

    # 2. NEXT_ACTION beats LATEST_TURN0_CRYSTAL.md
    (tdir / "NEXT_ACTION").write_text("From NEXT_ACTION file\n", encoding="utf-8")
    assert st._valve_extract_mission("trk_m", tp) == "From NEXT_ACTION file"

    # 1. ACTIVE_MISSION.md beats NEXT_ACTION and is capped <= 1200 chars
    long_mission = "M" * 1500
    (tdir / "ACTIVE_MISSION.md").write_text(long_mission, encoding="utf-8")
    extracted = st._valve_extract_mission("trk_m", tp)
    assert len(extracted) <= 1200 and extracted.endswith("...")

    (tdir / "ACTIVE_MISSION.md").write_text("Ship Braid v3.2", encoding="utf-8")
    r = st.evaluate_lakshmi_valve(_payload(env, tp), {"last_ctx": 172_000}, time.time())
    assert r["stage"] == "orange_rollover"
    ro = [c for c in spawns if "self-rollover" in c["cmd"]][0]["cmd"]
    assert "--mission" in ro
    assert ro[ro.index("--mission") + 1] == "Ship Braid v3.2"


# ── 5. Parity & No-Claude policy ────────────────────────────────────────────────


def test_stop_telemetry_parity_and_no_claude_policy():
    installed_bytes = INSTALLED_STOP.read_bytes()
    repo_bytes = REPO_STOP.read_bytes()
    assert installed_bytes == repo_bytes
    banned = "claud" + "e-"
    assert banned not in installed_bytes.decode("utf-8", errors="ignore").lower()
