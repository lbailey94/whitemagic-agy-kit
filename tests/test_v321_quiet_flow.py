"""Unit tests for Braid v3.2.1 Quiet Auto-Flow in stop_telemetry.py."""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
REPO_STOP = REPO_ROOT / "plugin/hooks/stop_telemetry.py"
INSTALLED_STOP = Path.home() / ".gemini/config/plugins/whitemagic-agy-kit/hooks/stop_telemetry.py"

CID = "cccccccc-1111-2222-3333-444444444444"
CID2 = "dddddddd-1111-2222-3333-444444444444"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def st():
    return _load(REPO_STOP, "v321_stop_telemetry")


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


def _setup_bins(env: Path, monkeypatch) -> None:
    monkeypatch.setenv("WM_SANGHA_DISPATCH_BIN", _fake_bin(env, "wm-sangha-dispatch"))
    monkeypatch.setenv("WM_WATERFALL_BIN", _fake_bin(env, "wm-waterfall"))
    monkeypatch.setenv("WM_HANDOFF_BIN", _fake_bin(env, "wm-handoff"))


def _write_transcript(path: Path, events: list[dict]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    return str(path)


def _payload(env: Path, tp: str, workspace: Path | None = None, cid: str = CID) -> dict:
    ws = str(workspace) if workspace is not None else str(env / "ws_project")
    return {
        "conversationId": cid,
        "cwd": ws,
        "workspacePaths": [ws] if ws else [],
        "transcriptPath": tp,
        "terminationReason": "NO_TOOL_CALL",
        "fullyIdle": True,
    }


def _init_chat_db(env: Path, rows: list[tuple[str, str, str, str]]) -> Path:
    dbp = env / "xdg" / "sangha" / "ide_chat.db"
    dbp.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(dbp))
    con.execute(
        "CREATE TABLE IF NOT EXISTS messages ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, sender_cid TEXT, target TEXT, kind TEXT, body TEXT)"
    )
    for sender_cid, target, kind, body in rows:
        con.execute(
            "INSERT INTO messages(sender_cid, target, kind, body) VALUES (?, ?, ?, ?)",
            (sender_cid, target, kind, body),
        )
    con.commit()
    con.close()
    return dbp


# ── 1. Post-CPR Stop Gate ──────────────────────────────────────────────────────


def test_post_cpr_gate_blocks_on_sangha_handoff_to_coordination(st, env, monkeypatch, spawns):
    _setup_bins(env, monkeypatch)
    _init_chat_db(env, [(CID, "@coordination", "handoff", "Task complete; all tests pass.")])
    tp = _write_transcript(env / "tp1.jsonl", [{"type": "PLANNER_RESPONSE", "content": "Done."}])
    res = st.evaluate_lakshmi_valve(_payload(env, tp), {"last_ctx": 175_000, "model": "gemini-4-hydrogen-high"}, time.time())
    assert res["stage"] == "orange_blocked"
    assert res["reason"] == "post_cpr_complete"
    assert not any("self-rollover" in c["cmd"] for c in spawns)
    log = (env / "xdg" / "sangha" / "valve_rollover.log").read_text()
    assert "BLOCKED" in log and "reason=post_cpr_complete" in log


def test_post_cpr_gate_blocks_on_cpr_in_last_assistant_turn(st, env, monkeypatch, spawns):
    _setup_bins(env, monkeypatch)
    tp = _write_transcript(
        env / "tp2.jsonl",
        [{"type": "PLANNER_RESPONSE", "content": "[CPR -> @coordination] Shipped fix; 10/10 tests pass."}],
    )
    res = st.evaluate_lakshmi_valve(_payload(env, tp), {"last_ctx": 176_000, "model": "gemini-4-hydrogen-high"}, time.time())
    assert res["stage"] == "orange_blocked"
    assert res["reason"] == "post_cpr_complete"
    assert not any("self-rollover" in c["cmd"] for c in spawns)


def test_post_cpr_gate_allows_when_only_ambient_non_cpr_message(st, env, monkeypatch, spawns):
    _setup_bins(env, monkeypatch)
    _init_chat_db(env, [(CID, "@all", "fyi", "Working on step 1")])
    tp = _write_transcript(env / "tp3.jsonl", [{"type": "PLANNER_RESPONSE", "content": "Continuing work."}])
    res = st.evaluate_lakshmi_valve(_payload(env, tp), {"last_ctx": 176_000, "model": "gemini-4-hydrogen-high"}, time.time())
    assert res["stage"] == "orange_rollover"
    assert any("self-rollover" in c["cmd"] for c in spawns)


def test_post_cpr_gate_blocks_markdown_bold_and_heading_cpr_headers(st, env, monkeypatch, spawns):
    _setup_bins(env, monkeypatch)
    monkeypatch.setenv("WM_VALVE_TRACK", "agy_efficiency_dec8")
    for idx, text in enumerate(
        (
            "**CPR (`agy_efficiency_dec8` · Pool #1 → COMPLETE · `main@c3f669d`)**\nAll gaps closed.",
            "### CPR — COMPLETE\nVerified.",
            "CPR: shipped and verified.",
        )
    ):
        tp = _write_transcript(env / f"tp_cpr_fmt_{idx}.jsonl", [{"type": "PLANNER_RESPONSE", "content": text}])
        res = st.evaluate_lakshmi_valve(_payload(env, tp), {"last_ctx": 176_000, "model": "gemini-4-neon-high"}, time.time())
        assert res["stage"] == "orange_blocked"
        assert res["reason"] == "post_cpr_complete"
    assert not any("self-rollover" in c["cmd"] for c in spawns)

    # Genuine rollover checkpoint prose must NOT be falsely blocked.
    tp_yield = _write_transcript(
        env / "tp_yield.jsonl",
        [{"type": "PLANNER_RESPONSE", "content": "**Wave F Pool #2 Checkpoint (Lakshmi Hard-Yield for Pool #3 Rollover)**"}],
    )
    res_yield = st.evaluate_lakshmi_valve(
        _payload(env, tp_yield), {"last_ctx": 176_000, "model": "gemini-4-hydrogen-high"}, time.time()
    )
    assert res_yield["stage"] == "orange_rollover"


def test_subagent_session_blocked_from_auto_rollover_and_autobind(st, env, monkeypatch, spawns):
    _setup_bins(env, monkeypatch)
    tp = _write_transcript(
        env / "tp_subagent.jsonl",
        [
            {"type": "SYSTEM_MESSAGE", "source": "SYSTEM_SDK", "content": "SessionStart hook brief"},
            {
                "type": "SYSTEM_MESSAGE",
                "source": "SYSTEM",
                "content": "[Message] timestamp=2026-12-08T19:29:42Z sender=6af9074f-9a51-4df0-b634-a197b330d046 priority=MESSAGE_PRIORITY_HIGH content=Run Track 3.",
            },
            {"type": "PLANNER_RESPONSE", "content": "Track 3 complete. Results sent to parent via send_message."},
        ],
    )
    res = st.evaluate_lakshmi_valve(_payload(env, tp), {"last_ctx": 176_000, "model": "gemini-4-hydrogen-high"}, time.time())
    assert res["stage"] == "orange_blocked"
    assert res["reason"] == "subagent_session"
    assert res["track"] == ""
    assert not any("self-rollover" in c["cmd"] for c in spawns)
    assert not (env / "wf" / "auto_ws_project" / "active_binding.json").exists()

    # Opt-in override allows subagent rollover if explicitly requested.
    monkeypatch.setenv("WM_VALVE_ALLOW_SUBAGENT", "1")
    res_opt = st.evaluate_lakshmi_valve(_payload(env, tp), {"last_ctx": 176_000, "model": "gemini-4-hydrogen-high"}, time.time())
    assert res_opt["stage"] == "orange_rollover"


# ── 2. Zero-Diff Consecutive Rollover Breaker ──────────────────────────────────


def _init_git_ws(ws: Path) -> None:
    ws.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(ws), check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(ws), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(ws), check=True)
    (ws / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(ws), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(ws), check=True)


def test_zero_diff_breaker_caps_consecutive_empty_hydrogen_rollovers(st, env, monkeypatch, spawns):
    _setup_bins(env, monkeypatch)
    ws = env / "git_ws"
    _init_git_ws(ws)
    monkeypatch.setenv("WM_VALVE_TRACK", "worker_done_track")
    tp = _write_transcript(env / "tp_zd.jsonl", [{"type": "PLANNER_RESPONSE", "content": "Continuing."}])
    now = time.time()

    # Rollover #1 (empty diff, streak=0 < cap=1) -> allowed
    r1 = st.evaluate_lakshmi_valve(
        _payload(env, tp, workspace=ws, cid=CID),
        {"last_ctx": 175_000, "model": "gemini-4-hydrogen-high"},
        now,
    )
    assert r1["stage"] == "orange_rollover"

    # Rollover #2 in Pool #2 (still zero diff & no new commit) -> BLOCKED
    r2 = st.evaluate_lakshmi_valve(
        _payload(env, tp, workspace=ws, cid=CID2),
        {"last_ctx": 175_000, "model": "gemini-4-hydrogen-high"},
        now + 5,
    )
    assert r2["stage"] == "orange_blocked"
    assert r2["reason"] == "zero_diff_rollover_cap"

    # Dirty diff OR new commit resets streak and allows rollover
    (ws / "work.txt").write_text("real change\n", encoding="utf-8")
    r3 = st.evaluate_lakshmi_valve(
        _payload(env, tp, workspace=ws, cid="eeeeeeee-1111-2222-3333-444444444444"),
        {"last_ctx": 175_000, "model": "gemini-4-hydrogen-high"},
        now + 10,
    )
    assert r3["stage"] == "orange_rollover"


def test_zero_diff_breaker_does_not_block_neon_coordinator(st, env, monkeypatch, spawns):
    _setup_bins(env, monkeypatch)
    ws = env / "git_ws_neon"
    _init_git_ws(ws)
    monkeypatch.setenv("WM_VALVE_TRACK", "coordination_dec1")
    tp = _write_transcript(env / "tp_n.jsonl", [{"type": "PLANNER_RESPONSE", "content": "Coordinating fleet."}])
    now = time.time()

    r1 = st.evaluate_lakshmi_valve(
        _payload(env, tp, workspace=ws, cid=CID),
        {"last_ctx": 138_000, "model": "gemini-4-neon-high"},
        now,
    )
    r2 = st.evaluate_lakshmi_valve(
        _payload(env, tp, workspace=ws, cid=CID2),
        {"last_ctx": 138_000, "model": "gemini-4-neon-high"},
        now + 5,
    )
    assert r1["stage"] == "orange_rollover"
    assert r2["stage"] == "orange_rollover"


# ── 3. Coordination Track Model Pin & Preservation ─────────────────────────────


def test_valve_pins_coordination_dec1_and_preserves_source_model(st, env, monkeypatch, spawns):
    _setup_bins(env, monkeypatch)
    tp = _write_transcript(env / "tp_m.jsonl", [{"type": "PLANNER_RESPONSE", "content": "Working."}])

    monkeypatch.setenv("WM_VALVE_TRACK", "coordination_dec1")
    r_coord = st.evaluate_lakshmi_valve(
        _payload(env, tp, cid=CID),
        {"last_ctx": 175_000, "model": "gemini-4-hydrogen-tiered-high"},
        time.time(),
    )
    assert r_coord["stage"] == "orange_rollover"
    coord_cmd = [c["cmd"] for c in spawns if "self-rollover" in c["cmd"]][-1]
    assert "--model" in coord_cmd
    assert coord_cmd[coord_cmd.index("--model") + 1] == "gemini-4-neon-high"

    monkeypatch.setenv("WM_VALVE_TRACK", "feature_lane_x")
    r_worker = st.evaluate_lakshmi_valve(
        _payload(env, tp, cid=CID2),
        {"last_ctx": 175_000, "model": "gemini-4-hydrogen-high"},
        time.time() + 1,
    )
    assert r_worker["stage"] == "orange_rollover"
    worker_cmd = [c["cmd"] for c in spawns if "self-rollover" in c["cmd"]][-1]
    assert worker_cmd[worker_cmd.index("--model") + 1] == "gemini-4-hydrogen-high"
    assert "claude" not in " ".join(worker_cmd).lower()


def test_installed_stop_telemetry_parity():
    if INSTALLED_STOP.is_file():
        assert REPO_STOP.read_bytes() == INSTALLED_STOP.read_bytes()
