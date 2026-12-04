#!/usr/bin/env python3
"""Unit + integration tests for Waterfall v3/v4 P0 upgrades (A, C1, C2, D, E).

Strictly isolated via tmp_path and environment overrides; never touches live state.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from argparse import Namespace
from importlib.machinery import SourceFileLoader
from pathlib import Path
from typing import Any

import pytest

KIT = Path(__file__).resolve().parents[1]
WATERFALL_BIN = KIT / "bin" / "wm-waterfall"
LOCAL_WATERFALL_BIN = Path.home() / ".local" / "bin" / "wm-waterfall"
JOB_BIN = KIT / "bin" / "wm-job"
LOCAL_JOB_BIN = Path.home() / ".local" / "bin" / "wm-job"

SHARED = Path("/home/lucas/SharedWorkspace")
if str(SHARED) not in sys.path:
    sys.path.insert(0, str(SHARED))

import sangha_ide_bus as bus  # noqa: E402
import wm_sangha_dispatch as dispatch  # noqa: E402

wf = SourceFileLoader("wm_waterfall_v4_test", str(WATERFALL_BIN)).load_module()
wm_job = SourceFileLoader("wm_job_v4_test", str(JOB_BIN)).load_module()


def _mk_transcript(brain_dir: Path, cid: str, first_msg: str, mtime: float | None = None, ctx_bytes: int = 4000) -> Path:
    tpath = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
    tpath.parent.mkdir(parents=True, exist_ok=True)
    line1 = json.dumps({"type": "USER_INPUT", "content": first_msg})
    pad_len = max(0, ctx_bytes - len(line1) - 60)
    line2 = json.dumps({"type": "PLANNER_RESPONSE", "content": "x" * pad_len})
    tpath.write_text(line1 + "\n" + line2 + "\n", encoding="utf-8")
    if mtime is not None:
        os.utime(tpath, (mtime, mtime))
    return tpath


def _mk_sangha_db(db_path: Path, archived_cids: list[str]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = bus.open_db(db_path)
    con.close()
    for cid in archived_cids:
        bus.mark_session_archived(cid, successor_cid="", reason="test-archived", db_path=db_path)


# ---------------------------------------------------------------------------
# Sync checks
# ---------------------------------------------------------------------------


def test_bins_executable_and_byte_identical() -> None:
    for repo_b, local_b in ((WATERFALL_BIN, LOCAL_WATERFALL_BIN), (JOB_BIN, LOCAL_JOB_BIN)):
        assert repo_b.is_file() and os.access(repo_b, os.X_OK)
        assert local_b.is_file() and os.access(local_b, os.X_OK)
        assert repo_b.read_bytes() == local_b.read_bytes()


# ---------------------------------------------------------------------------
# C1: Track-matched _resolve_track_conv & active_binding.json
# ---------------------------------------------------------------------------


def test_c1_resolve_track_conv_priority_and_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wf_root = tmp_path / "waterfall"
    brain = tmp_path / "brain"
    db_path = tmp_path / "state" / "sangha" / "ide_chat.db"
    telem_path = tmp_path / "agy_telemetry.jsonl"

    monkeypatch.setattr(wf, "WF_ROOT", wf_root)
    monkeypatch.setattr(wf, "BRAIN_DIR", brain)
    monkeypatch.setattr(wf, "TELEMETRY_LOG", telem_path)
    monkeypatch.setenv("WM_SANGHA_DB", str(db_path))

    cid_other = "11111111-1111-4111-8111-111111111111"
    cid_arch = "22222222-2222-4222-8222-222222222222"
    cid_chain = "33333333-3333-4333-8333-333333333333"
    cid_scan = "44444444-4444-4444-8444-444444444444"
    cid_bind = "55555555-5555-4555-8555-555555555555"

    now = time.time()
    _mk_transcript(brain, cid_other, "waterfall/other_track/LATEST_TURN0_CRYSTAL.md", mtime=now + 50, ctx_bytes=20000)
    _mk_transcript(brain, cid_arch, "Track: `alpha_track` archived session", mtime=now + 40)
    _mk_transcript(brain, cid_scan, "Resume from ~/.local/share/whitemagic/waterfall/alpha_track/LATEST_TURN0_CRYSTAL.md", mtime=now + 10)
    _mk_transcript(brain, cid_chain, "Chain successor session", mtime=now + 5)
    _mk_transcript(brain, cid_bind, "Active binding session", mtime=now + 2)
    _mk_sangha_db(db_path, [cid_arch])

    # Telemetry for cid_other must NEVER bleed into unmatched track
    telem_path.write_text(
        json.dumps({"conv_id": cid_other[:16], "last_ctx": 99_999, "model": "gemini-4-neon-high", "ts_epoch": int(now)}) + "\n",
        encoding="utf-8",
    )

    # 5. Unmatched track -> (None, None, "unmatched_track") and NO telemetry bleed
    st_unmatched = wf._compute_status("ghost_track", None)
    assert st_unmatched["active_conv"] is None
    assert st_unmatched["active_conv_resolution"] == "unmatched_track"
    assert st_unmatched["live_ctx_tokens"] == 0
    assert st_unmatched["lakshmi_telemetry"] is None

    # 4. Brain scan matches alpha_track (and ignores newer other_track & archived cid_arch)
    tdir = wf._track_dir("alpha_track")
    cid, _, res = wf._resolve_track_conv("alpha_track", None, tdir, [])
    assert cid == cid_scan and res == "brain_scan"

    # Prefix boundary check: --track alpha must NOT match --track alpha_track
    cid_prefix, _, res_prefix = wf._resolve_track_conv("alpha", None, wf._track_dir("alpha"), [])
    assert cid_prefix is None and res_prefix == "unmatched_track"

    # 3. Chain successor_conv overrides brain scan
    chain = [{"pool_seq": 1, "source_conv": cid_arch, "successor_conv": cid_chain}]
    cid, _, res = wf._resolve_track_conv("alpha_track", None, tdir, chain)
    assert cid == cid_chain and res == "chain_successor_conv"

    # 2. active_binding.json wins over chain if non-archived; ignored if archived
    wf._write_active_binding(tdir, "alpha_track", cid_arch, "test")
    cid, _, res = wf._resolve_track_conv("alpha_track", None, tdir, chain)
    assert cid == cid_chain  # skipped archived binding

    wf._write_active_binding(tdir, "alpha_track", cid_bind, "test")
    cid, _, res = wf._resolve_track_conv("alpha_track", None, tdir, chain)
    assert cid == cid_bind and res == "active_binding"

    # 1. Explicit --conv wins over active_binding
    cid, _, res = wf._resolve_track_conv("alpha_track", cid_other[:8], tdir, chain)
    assert cid == cid_other and res == "explicit_conv"


def test_c1_pour_and_dispatch_write_active_binding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wf_root = tmp_path / "waterfall"
    brain = tmp_path / "brain"
    state_dir = tmp_path / "state" / "sangha"
    state_dir.mkdir(parents=True)
    db_path = state_dir / "ide_chat.db"

    cid1 = "aaaaaaaa-1111-4111-8111-111111111111"
    cid2 = "bbbbbbbb-2222-4222-8222-222222222222"
    cid3 = "cccccccc-3333-4333-8333-333333333333"
    _mk_transcript(brain, cid1, "Track: `bind_trk`")

    monkeypatch.setattr(wf, "WF_ROOT", wf_root)
    monkeypatch.setattr(wf, "BRAIN_DIR", brain)
    monkeypatch.setattr(wf, "TELEMETRY_LOG", tmp_path / "none.jsonl")

    raw = tmp_path / "raw.md"
    raw.write_text("## raw\nok\n", encoding="utf-8")
    ent = wf.do_pour(
        track="bind_trk",
        conv_prefix=cid1[:8],
        pins=[],
        raw_file=str(raw),
        save_gen3=False,
        include_siblings=False,
        stale_pin_check=False,
        next_action="Next step",
    )
    assert ent["source_conv"] == cid1
    bp = wf_root / "bind_trk" / "active_binding.json"
    assert bp.is_file()
    bdata = json.loads(bp.read_text(encoding="utf-8"))
    assert bdata["conv_id"] == cid1 and bdata["track"] == "bind_trk"

    # wm_sangha_dispatch: spawn, self-rollover, fork all write active_binding.json
    monkeypatch.setattr(dispatch, "HOME", tmp_path)
    monkeypatch.setattr(dispatch, "STATE_DIR", state_dir)
    monkeypatch.setattr(dispatch, "DISPATCH_LOG", tmp_path / "dispatch.jsonl")
    monkeypatch.setattr(dispatch, "WATERFALL_ROOT", wf_root)
    monkeypatch.setattr(dispatch, "MATRIX_PATH", tmp_path / "AMBITION_MATRIX.md")
    monkeypatch.setattr(dispatch, "VITALS_DIR", tmp_path / "vitals")
    monkeypatch.setattr(dispatch, "BRAIN_DIR", brain)
    monkeypatch.setattr(bus, "STATE_DIR", state_dir)
    monkeypatch.setattr(bus, "DB_PATH", db_path)
    monkeypatch.setattr(bus, "SESSIONS_FILE", state_dir / "sessions.json")
    monkeypatch.setattr(bus, "SESSIONS_LOCK", state_dir / "sessions.lock")
    monkeypatch.setattr(bus, "notify_bridge_sse", lambda *a, **kw: None)

    monkeypatch.setattr(dispatch, "call_agentapi_new", lambda t, m, p: {"ok": True, "new_cid": cid2})
    monkeypatch.setattr(dispatch, "post_sangha_audit", lambda **kw: 1)

    spawn_ns = Namespace(
        track="spawn_trk", title="T", prompt="P", model="", resource="", allow_leased=False,
        no_swarm_directive=True, room="general", sender_cid=cid1, sender_alias="a", dry_run=False,
    )
    assert dispatch.cmd_spawn(spawn_ns) == 0
    assert json.loads((wf_root / "spawn_trk" / "active_binding.json").read_text())["conv_id"] == cid2

    # self-rollover
    monkeypatch.setattr(dispatch, "run_waterfall_pour", lambda **kw: {"pool_seq": 2, "epoch_spine_sha256": "a" * 64})
    monkeypatch.setattr(dispatch, "call_agentapi_new", lambda t, m, p: {"ok": True, "new_cid": cid3})
    roll_ns = Namespace(
        source=cid1, track="bind_trk", mission="Finish upgrade cleanly", title="T", model="", workspace="",
        no_matrix=True, no_directive=True, dry_run=False, json=True, force=True, room="general",
        sender_cid=cid1, sender_alias="a",
    )
    assert dispatch.cmd_self_rollover(roll_ns) == 0
    assert json.loads((wf_root / "bind_trk" / "active_binding.json").read_text())["conv_id"] == cid3


# ---------------------------------------------------------------------------
# C2: Zero-Truncation ActionEnvelope & _smart_cap
# ---------------------------------------------------------------------------


def test_c2_smart_cap_never_slices_mid_word_and_writes_envelope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    words = [f"word{i:03d}" for i in range(400)]
    long_text = ". ".join(" ".join(words[i : i + 10]) for i in range(0, len(words), 10)) + "."
    assert len(long_text) > 1600

    for fn in (wf._smart_cap, dispatch._smart_cap):
        capped = fn(long_text, 1600)
        assert len(capped) <= 1600
        assert capped.endswith("...")
        # Every space-separated token (without trailing ellipsis) must be an exact token from long_text
        last_tok = capped[:-3].split()[-1].rstrip(".")
        assert last_tok in {w.rstrip(".") for w in long_text.split()}

        # Under-limit text is preserved verbatim
        short_600 = " ".join(f"item{i:02d}" for i in range(70))  # ~560 chars (>400, <1600)
        assert len(short_600) > 400
        assert fn(short_600, 1600) == short_600

    # do_pour writes lossless LATEST_ACTION_ENVELOPE.json
    wf_root = tmp_path / "wf"
    monkeypatch.setattr(wf, "WF_ROOT", wf_root)
    monkeypatch.setattr(wf, "BRAIN_DIR", tmp_path / "no_brain")
    raw = tmp_path / "raw.md"
    raw.write_text("## raw\nx\n", encoding="utf-8")

    ent = wf.do_pour(
        track="env_trk",
        conv_prefix=None,
        pins=[],
        raw_file=str(raw),
        save_gen3=False,
        include_siblings=False,
        stale_pin_check=False,
        next_action=long_text,
    )
    env_file = wf_root / "env_trk" / "LATEST_ACTION_ENVELOPE.json"
    assert env_file.is_file()
    env_data = json.loads(env_file.read_text(encoding="utf-8"))
    assert env_data["track"] == "env_trk"
    assert env_data["pool_seq"] == ent["pool_seq"]
    assert env_data["full_text"] == long_text
    assert env_data["summary"] == wf._smart_cap(long_text, 1600)
    assert env_data["truncated"] is True

    # dispatch.run_waterfall_pour passes >400 char text without [:400] truncation
    seen: list[list[str]] = []
    monkeypatch.setattr(dispatch.subprocess, "run", lambda cmd, **kw: seen.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr=""))
    monkeypatch.setattr(dispatch, "WATERFALL_ROOT", wf_root)
    mission_700 = " ".join(f"task{i:03d}" for i in range(85))  # ~680 chars
    assert len(mission_700) > 400
    dispatch.run_waterfall_pour(track="env_trk", conv_id="a" * 36, next_action=mission_700, pins=[], cwd="")
    next_arg = seen[0][seen[0].index("--next") + 1]
    assert next_arg == mission_700


# ---------------------------------------------------------------------------
# A: Dynamic Rollover Score
# ---------------------------------------------------------------------------


def test_a_compute_rollover_score_tiers_warm_cold_and_velocity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1_796_348_000.0

    # 1. Hydrogen warm-cache bonus: 134k with 98% hit & 10s idle -> effective_hard = 155,250 -> YELLOW (not RED)
    h_telem = {"model": "gemini-4-hydrogen-tiered-high", "last_hit_pct": 98.0, "ts_epoch": now - 10}
    h_res = wf.compute_rollover_score(134_000, h_telem, [2000, 3000], 85_000, 105_000, now_epoch=now)
    assert h_res["model_tier"] == "hydrogen"
    assert h_res["warm_cache_bonus"] is True
    assert h_res["effective_hard_tok"] == int(135_000 * 1.15)
    assert h_res["dynamic_zone"] == "YELLOW_POUR_READY"
    assert h_res["rollover_recommended_at_turn_end"] is False

    # 2. Neon without warm bonus at 112k -> RED_ROLLOVER_NOW
    n_telem = {"model": "gemini-4-neon-high", "last_hit_pct": 91.0, "ts_epoch": now - 10}
    n_res = wf.compute_rollover_score(112_000, n_telem, [1000], 85_000, 105_000, now_epoch=now)
    assert n_res["model_tier"] == "neon"
    assert n_res["tier_hard_tok"] == 110_000
    assert n_res["dynamic_zone"] == "RED_ROLLOVER_NOW"
    assert n_res["rollover_recommended_at_turn_end"] is True

    # 3. Cold-TTL resurrect: idle >= 300s and ctx >= 55k
    c_telem = {"model": "claude-sonnet-4", "last_hit_pct": 99.0, "ts_epoch": now - 360}
    c_res = wf.compute_rollover_score(62_000, c_telem, [500], 85_000, 105_000, now_epoch=now)
    assert c_res["model_tier"] == "claude"
    assert c_res["tier_hard_tok"] == 115_000
    assert c_res["dynamic_zone"] == "COLD_RESURRECT_CHEAPER"
    assert c_res["rollover_recommended_at_turn_end"] is True

    # 4. Velocity cliff: ctx=155k + p90 delta 35k = 190k >= 184k (92% of 200k)
    v_telem = {"model": "gemini-4-hydrogen-high", "last_hit_pct": 98.5, "ts_epoch": now - 5}
    v_res = wf.compute_rollover_score(155_000, v_telem, [2000, 4000, 35_000, 3000], 85_000, 105_000, now_epoch=now)
    assert v_res["delta_last"] == 3000
    assert v_res["delta_p90"] == 35_000
    assert v_res["predicted_next_ctx"] == 190_000
    assert v_res["dynamic_zone"] == "RED_VELOCITY_CLIFF"
    assert v_res["rollover_recommended_at_turn_end"] is True
    assert 0.0 <= v_res["score"] <= 1.5

    # 5. Rolling 8-sample window integration via _compute_status
    wf_root = tmp_path / "wf"
    brain = tmp_path / "brain"
    telem_log = tmp_path / "agy_telemetry.jsonl"
    cid = "77777777-7777-4777-8777-777777777777"
    _mk_transcript(brain, cid, "Track: `vel_trk`")
    samples = [50_000 + i * 5_000 for i in range(10)]
    telem_log.write_text(
        "\n".join(
            json.dumps({
                "conv_id": cid[:16],
                "last_ctx": ctx,
                "last_hit_pct": 97.5,
                "model": "gemini-4-neon-high",
                "ts_epoch": int(time.time()) - (10 - i),
            })
            for i, ctx in enumerate(samples)
        ) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(wf, "WF_ROOT", wf_root)
    monkeypatch.setattr(wf, "BRAIN_DIR", brain)
    monkeypatch.setattr(wf, "TELEMETRY_LOG", telem_log)
    st = wf._compute_status("vel_trk", None)
    assert st["dynamic_rollover"]["delta_last"] == 5_000
    assert st["dynamic_rollover"]["delta_p90"] == 5_000
    assert st["dynamic_rollover"]["predicted_next_ctx"] == 100_000


# ---------------------------------------------------------------------------
# E: Thermal- & Load-Adaptive Homeostatic Governor
# ---------------------------------------------------------------------------


def test_e_thermal_governor_regimes_and_watch_deferral(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    tdir = tmp_path / "thermal"
    tdir.mkdir()
    lavg = tmp_path / "loadavg"

    def _set_sensors(temps_mc: list[int], load_1m: float) -> None:
        for old in tdir.glob("temp_*"):
            old.unlink()
        for idx, val in enumerate(temps_mc):
            (tdir / f"temp_{idx}").write_text(f"{val}\n", encoding="utf-8")
        lavg.write_text(f"{load_1m:.2f} 1.00 1.00 1/100 123\n", encoding="utf-8")

    # Bogus 20C and 128C ignored; 70C + low load -> COOL
    _set_sensors([20_000, 70_000, 128_000], 2.0)
    cool = wf.read_thermal_governor(str(tdir / "temp_*"), lavg, cpu_count=8)
    assert cool["regime"] == "COOL"
    assert cool["max_temp_c"] == 70.0
    assert cool["recommended_threads"] == 4
    assert cool["recommended_nice"] == 5
    assert cool["allow_bg_distill"] is True

    # 80C -> WARM
    _set_sensors([80_000], 1.0)
    warm = wf.read_thermal_governor(str(tdir / "temp_*"), lavg, cpu_count=8)
    assert warm["regime"] == "WARM"
    assert warm["recommended_threads"] == 2
    assert warm["recommended_nice"] == 19
    assert warm["allow_bg_distill"] is True

    # 87C -> HOT
    _set_sensors([87_000], 1.0)
    hot = wf.read_thermal_governor(str(tdir / "temp_*"), lavg, cpu_count=8)
    assert hot["regime"] == "HOT"
    assert hot["recommended_threads"] == 1
    assert hot["recommended_nice"] == 19
    assert hot["allow_bg_distill"] is False

    # cmd_watch skips pre-pour draft when HOT unless --force
    wf_root = tmp_path / "wf"
    brain = tmp_path / "brain"
    cid = "88888888-8888-4888-8888-888888888888"
    _mk_transcript(brain, cid, "Track: `hot_trk`", ctx_bytes=360_000)  # ~90k est tokens -> YELLOW
    monkeypatch.setattr(wf, "WF_ROOT", wf_root)
    monkeypatch.setattr(wf, "BRAIN_DIR", brain)
    monkeypatch.setattr(wf, "TELEMETRY_LOG", tmp_path / "no_telem.jsonl")
    monkeypatch.setattr(wf, "WM_HANDOFF", tmp_path / "no_handoff")
    monkeypatch.setenv("WM_THERMAL_GLOB", str(tdir / "temp_*"))
    monkeypatch.setenv("WM_LOADAVG_PATH", str(lavg))

    assert wf.cmd_watch(Namespace(track="hot_trk", conv=None, soft_tok=85_000, hard_tok=105_000, auto_seal=False, no_gen3=True, force=False)) == 0
    out_hot = json.loads(capsys.readouterr().out)
    assert out_hot["rollover_zone"] == "YELLOW_POUR_READY"
    assert out_hot["action"] == "DEFERRED_THERMAL_HOT"
    assert out_hot["thermal_governor"]["regime"] == "HOT"

    assert wf.cmd_watch(Namespace(track="hot_trk", conv=None, soft_tok=85_000, hard_tok=105_000, auto_seal=False, no_gen3=True, force=True)) == 0
    out_forced = json.loads(capsys.readouterr().out)
    assert out_forced["action"] == "PREPOURED_DRAFT"


# ---------------------------------------------------------------------------
# D: Rollover-Safe Detached Job Broker (wm-job)
# ---------------------------------------------------------------------------


def test_d_wm_job_submit_thermal_guard_wakes_and_cancel(tmp_path: Path) -> None:
    jobs_dir = tmp_path / "jobs"
    tdir = tmp_path / "thermal"
    tdir.mkdir()
    (tdir / "temp_0").write_text("86000\n", encoding="utf-8")  # HOT -> 1 thread, nice 19
    lavg = tmp_path / "loadavg"
    lavg.write_text("1.00 1.00 1.00 1/100 1\n", encoding="utf-8")

    gy_log = tmp_path / "gy_calls.jsonl"
    disp_log = tmp_path / "disp_calls.jsonl"

    mock_gy = tmp_path / "mock-ganying"
    mock_gy.write_text(
        f"#!/usr/bin/env python3\nimport json, sys\nwith open({str(gy_log)!r}, 'a') as f:\n    f.write(json.dumps(sys.argv[1:]) + '\\n')\n",
        encoding="utf-8",
    )
    mock_gy.chmod(0o755)

    mock_disp = tmp_path / "mock-dispatch"
    mock_disp.write_text(
        f"#!/usr/bin/env python3\nimport json, sys\nwith open({str(disp_log)!r}, 'a') as f:\n    f.write(json.dumps(sys.argv[1:]) + '\\n')\n",
        encoding="utf-8",
    )
    mock_disp.chmod(0o755)

    env = {
        **os.environ,
        "WM_JOB_STATE_DIR": str(jobs_dir),
        "WM_THERMAL_GLOB": str(tdir / "temp_*"),
        "WM_LOADAVG_PATH": str(lavg),
        "WM_GANYING_BIN": str(mock_gy),
        "WM_SANGHA_DISPATCH_BIN": str(mock_disp),
    }
    env.pop("WM_GANYING_DISABLE", None)

    # 1. Successful job with --thermal-guard
    sub = subprocess.run(
        [
            str(JOB_BIN), "submit", "--track", "trk_job", "--id", "job_ok_1", "--thermal-guard", "--",
            sys.executable, "-c",
            "import os; print(f'RAYON={os.environ.get(\"RAYON_NUM_THREADS\")} OMP={os.environ.get(\"OMP_NUM_THREADS\")} NICE={os.nice(0)}')",
        ],
        capture_output=True, text=True, env=env, timeout=15, check=True,
    )
    sub_j = json.loads(sub.stdout)
    assert sub_j["ok"] is True
    assert sub_j["thermal_regime"] == "HOT"
    assert sub_j["recommended_threads"] == 1
    assert sub_j["recommended_nice"] == 19

    # Poll briefly until done
    deadline = time.monotonic() + 10.0
    st_j: dict[str, Any] = {}
    while time.monotonic() < deadline:
        st = subprocess.run([str(JOB_BIN), "status", "job_ok_1"], capture_output=True, text=True, env=env, timeout=10, check=True)
        st_j = json.loads(st.stdout)
        if st_j["status"] != "running":
            break
        time.sleep(0.05)

    assert st_j["status"] == "done" and st_j["rc"] == 0
    tail = subprocess.run([str(JOB_BIN), "tail", "job_ok_1", "--lines", "10"], capture_output=True, text=True, env=env, timeout=10, check=True)
    assert "RAYON=1 OMP=1 NICE=19" in tail.stdout

    # Verify ganying + fire-subscriptions woke on completion
    gy_calls = [json.loads(ln) for ln in gy_log.read_text().splitlines() if ln.strip()]
    disp_calls = [json.loads(ln) for ln in disp_log.read_text().splitlines() if ln.strip()]
    assert any("--topic" in c and "job.done" in c for c in gy_calls)
    assert any(c == ["fire-subscriptions", "--event", "job:done:job_ok_1"] for c in disp_calls)

    # 2. Failed job with --no-wake does NOT fire wakes
    gy_log.unlink()
    disp_log.unlink()
    subprocess.run(
        [str(JOB_BIN), "submit", "--track", "trk_job", "--id", "job_fail_nw", "--no-wake", "--", sys.executable, "-c", "import sys; sys.exit(3)"],
        capture_output=True, text=True, env=env, timeout=15, check=True,
    )
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        st = json.loads(subprocess.run([str(JOB_BIN), "status", "job_fail_nw"], capture_output=True, text=True, env=env, timeout=10, check=True).stdout)
        if st["status"] != "running":
            break
        time.sleep(0.05)
    assert st["status"] == "failed" and st["rc"] == 3
    assert not gy_log.exists()
    assert not disp_log.exists()

    # 3. Cancel a long-running job + list --running
    subprocess.run(
        [str(JOB_BIN), "submit", "--track", "trk_job", "--id", "job_sleep", "--", sys.executable, "-c", "import time; time.sleep(30)"],
        capture_output=True, text=True, env=env, timeout=15, check=True,
    )
    ls_run = json.loads(subprocess.run([str(JOB_BIN), "list", "--running"], capture_output=True, text=True, env=env, timeout=10, check=True).stdout)
    assert any(j["job_id"] == "job_sleep" for j in ls_run["jobs"])

    cn = json.loads(subprocess.run([str(JOB_BIN), "cancel", "job_sleep"], capture_output=True, text=True, env=env, timeout=10, check=True).stdout)
    assert cn["status"] == "cancelled"
    st_after = json.loads(subprocess.run([str(JOB_BIN), "status", "job_sleep"], capture_output=True, text=True, env=env, timeout=10, check=True).stdout)
    assert st_after["status"] == "cancelled"
    assert not gy_log.exists()
