#!/usr/bin/env python3
"""Unit + integration tests for Waterfall v3/v4 P1 Cutover:
  1. track_policy.json & wm-waterfall policy [list|get|set]
  2. Upgrade B: Shadow Draft writer, <500ms pour reuse, watch integration, sweep-idle (SEAL-ONLY default)
  3. Upgrade C3: L1/L2 Pin Auto-Tiering (<=10 active pins in Turn-0, verbatim L2 + FTS5 recall)

Strictly isolated via tmp_path and environment overrides; never touches live state.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from argparse import Namespace
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest

KIT = Path(__file__).resolve().parents[1]
WATERFALL_BIN = KIT / "bin" / "wm-waterfall"
LOCAL_WATERFALL_BIN = Path.home() / ".local" / "bin" / "wm-waterfall"

SHARED = Path("/home/lucas/SharedWorkspace")
if str(SHARED) not in sys.path:
    sys.path.insert(0, str(SHARED))

import sangha_ide_bus as bus  # noqa: E402

wf = SourceFileLoader("wm_waterfall_v4_p1_test", str(WATERFALL_BIN)).load_module()


def _mk_transcript(brain_dir: Path, cid: str, first_msg: str, mtime: float | None = None, ctx_bytes: int = 4000) -> Path:
    tpath = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
    tpath.parent.mkdir(parents=True, exist_ok=True)
    line1 = json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": first_msg})
    pad_len = max(0, ctx_bytes - len(line1) - 60)
    line2 = json.dumps({"type": "PLANNER_RESPONSE", "status": "DONE", "content": "x" * pad_len})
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
# 1. track_policy.json & wm-waterfall policy [list|get|set]
# ---------------------------------------------------------------------------


def test_p1_track_policy_defaults_fail_safe_and_cli_crud(tmp_path: Path, capsys) -> None:
    wf_dir = tmp_path / "waterfall"
    policy_file = wf_dir / "track_policy.json"
    env = {
        **os.environ,
        "WM_WATERFALL_DIR": str(wf_dir),
        "WM_WATERFALL_POLICY_FILE": str(policy_file),
        "WM_GANYING_DISABLE": "1",
    }

    # list seeds default policies safely
    res_list = subprocess.run(
        [sys.executable, "-S", str(WATERFALL_BIN), "policy", "list"],
        capture_output=True, text=True, env=env, timeout=15, check=True,
    )
    j_list = json.loads(res_list.stdout)
    assert j_list["ok"] is True
    assert policy_file.is_file()

    for auto_trk in ("rust_harness_cua", "soak-72h-cybersec"):
        assert j_list["tracks"][auto_trk] == {"auto_rollover": True, "human_only_wake": False}
    assert "grok_fleet_blitz" not in j_list["tracks"]
    for human_trk in ("coordination_dec1", "lucas", "estate_ops_grants_slas"):
        assert j_list["tracks"][human_trk] == {"auto_rollover": False, "human_only_wake": True}

    # Unknown/unlisted track fallback MUST fail-safe to auto_rollover=false, human_only_wake=true
    res_unk = subprocess.run(
        [sys.executable, "-S", str(WATERFALL_BIN), "policy", "get", "--track", "unlisted_brand_new_track"],
        capture_output=True, text=True, env=env, timeout=15, check=True,
    )
    j_unk = json.loads(res_unk.stdout)
    assert j_unk["listed"] is False
    assert j_unk["auto_rollover"] is False
    assert j_unk["human_only_wake"] is True
    assert j_unk["source"] == "fallback_fail_safe"

    # policy set creates/updates track policy atomically without clobbering others
    res_set = subprocess.run(
        [
            sys.executable, "-S", str(WATERFALL_BIN), "policy", "set",
            "--track", "custom_auto_track",
            "--auto-rollover", "true",
            "--human-only-wake", "false",
        ],
        capture_output=True, text=True, env=env, timeout=15, check=True,
    )
    j_set = json.loads(res_set.stdout)
    assert j_set["listed"] is True
    assert j_set["auto_rollover"] is True
    assert j_set["human_only_wake"] is False

    # Re-read via policy get
    res_get = subprocess.run(
        [sys.executable, "-S", str(WATERFALL_BIN), "policy", "get", "custom_auto_track"],
        capture_output=True, text=True, env=env, timeout=15, check=True,
    )
    j_get = json.loads(res_get.stdout)
    assert j_get["auto_rollover"] is True and j_get["human_only_wake"] is False


# ---------------------------------------------------------------------------
# 2. Upgrade B: Shadow Draft writer, watch integration, & <500ms pour reuse
# ---------------------------------------------------------------------------


def test_p1_shadow_draft_watch_and_pour_reuse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    wf_root = tmp_path / "wf"
    brain = tmp_path / "brain"
    telem_log = tmp_path / "agy_telemetry.jsonl"
    tdir_th = tmp_path / "thermal"
    tdir_th.mkdir()
    (tdir_th / "temp_0").write_text("60000\n", encoding="utf-8")  # COOL -> allow_bg_distill=True
    lavg = tmp_path / "loadavg"
    lavg.write_text("0.50 0.50 0.50 1/100 1\n", encoding="utf-8")

    cid = "12121212-1212-4121-8121-121212121212"
    tpath = _mk_transcript(brain, cid, "Track: `shadow_trk`\nWorking on P1 cutover.", ctx_bytes=360_000)  # ~90k tok -> score >= 0.65
    telem_log.write_text(
        json.dumps({
            "conv_id": cid[:16],
            "last_ctx": 92_000,
            "last_hit_pct": 97.0,
            "model": "gemini-4-neon-high",
            "ts_epoch": int(time.time()) - 5,
        }) + "\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(wf, "WF_ROOT", wf_root)
    monkeypatch.setattr(wf, "BRAIN_DIR", brain)
    monkeypatch.setattr(wf, "TELEMETRY_LOG", telem_log)
    monkeypatch.setattr(wf, "WM_HANDOFF", tmp_path / "no_handoff")
    monkeypatch.setattr(wf, "WM3", tmp_path / "no_wm3")
    monkeypatch.setenv("WM_THERMAL_GLOB", str(tdir_th / "temp_*"))
    monkeypatch.setenv("WM_LOADAVG_PATH", str(lavg))
    monkeypatch.setenv("WM_SANGHA_DB", str(tmp_path / "no_sangha.db"))

    # 1. watch writes DRAFT_SHADOW_CRYSTAL.md + DRAFT_SHADOW_META.json when score >= 0.65 & COOL
    rc = wf.cmd_watch(Namespace(track="shadow_trk", conv=None, soft_tok=85_000, hard_tok=105_000, auto_seal=False, no_gen3=True, force=False))
    assert rc == 0
    w_out = json.loads(capsys.readouterr().out)
    assert w_out["dynamic_rollover"]["score"] >= 0.65
    assert w_out["thermal_governor"]["allow_bg_distill"] is True
    assert w_out["shadow_draft"]["ok"] is True

    track_dir = wf_root / "shadow_trk"
    sd_crystal = track_dir / "DRAFT_SHADOW_CRYSTAL.md"
    sd_meta = track_dir / "DRAFT_SHADOW_META.json"
    assert sd_crystal.is_file() and sd_meta.is_file()
    meta = json.loads(sd_meta.read_text(encoding="utf-8"))
    assert meta["conv_id"] == cid
    assert meta["transcript_bytes"] == tpath.stat().st_size
    assert "ts_utc" in meta

    # 2. pour reuses fresh (<30s) shadow draft without invoking wm-handoff (<500ms)
    handoff_called = []
    monkeypatch.setattr(wf, "_run_cmd", lambda *a, **kw: handoff_called.append(a) or (0, "", ""))

    ent = wf.do_pour(
        track="shadow_trk",
        conv_prefix=cid[:8],
        pins=["immutable:SHADOW_CHECK=ok"],
        next_action="Verify shadow draft reuse.",
        save_gen3=False,
        include_siblings=False,
        stale_pin_check=False,
    )
    assert ent["reused_shadow_draft"] is True
    assert ent["pour_ms"] < 500.0
    assert handoff_called == []

    # 3. Stale shadow draft (>30s old) is NOT reused
    stale_meta = dict(meta)
    stale_meta["ts_epoch"] = time.time() - 45.0
    sd_meta.write_text(json.dumps(stale_meta), encoding="utf-8")
    ent2 = wf.do_pour(
        track="shadow_trk",
        conv_prefix=cid[:8],
        pins=[],
        next_action="Stale draft must not reuse.",
        save_gen3=False,
        include_siblings=False,
        stale_pin_check=False,
    )
    assert ent2["reused_shadow_draft"] is False

    # 4. Transcript byte mismatch invalidates shadow draft reuse
    wf.do_shadow_draft("shadow_trk", conv_prefix=cid[:8])
    with open(tpath, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "USER_INPUT", "content": "extra bytes"}) + "\n")
    ent3 = wf.do_pour(
        track="shadow_trk",
        conv_prefix=cid[:8],
        pins=[],
        next_action="Byte mismatch must not reuse.",
        save_gen3=False,
        include_siblings=False,
        stale_pin_check=False,
    )
    assert ent3["reused_shadow_draft"] is False

    # 5. CLI shadow-draft subcommand works
    env = {
        **os.environ,
        "WM_WATERFALL_DIR": str(wf_root),
        "WM_BRAIN_DIR": str(brain),
        "WM_GANYING_DISABLE": "1",
    }
    cli_sd = subprocess.run(
        [sys.executable, "-S", str(WATERFALL_BIN), "shadow-draft", "--track", "shadow_trk", "--conv", cid[:8]],
        capture_output=True, text=True, env=env, timeout=15, check=True,
    )
    cli_j = json.loads(cli_sd.stdout)
    assert cli_j["ok"] is True
    assert cli_j["conv_id"] == cid
    assert cli_j["transcript_bytes"] == tpath.stat().st_size


# ---------------------------------------------------------------------------
# 2b. Upgrade B: wm-waterfall sweep-idle (SEAL-ONLY default & policy gates)
# ---------------------------------------------------------------------------


def test_p1_sweep_idle_dry_run_seal_only_and_wake_gates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wf_root = tmp_path / "wf"
    brain = tmp_path / "brain"
    db_path = tmp_path / "state" / "sangha" / "ide_chat.db"
    telem_log = tmp_path / "agy_telemetry.jsonl"
    policy_file = wf_root / "track_policy.json"

    monkeypatch.setattr(wf, "WF_ROOT", wf_root)
    monkeypatch.setattr(wf, "BRAIN_DIR", brain)
    monkeypatch.setattr(wf, "TELEMETRY_LOG", telem_log)
    monkeypatch.setattr(wf, "WM_HANDOFF", tmp_path / "no_handoff")
    monkeypatch.setattr(wf, "WM3", tmp_path / "no_wm3")
    monkeypatch.setenv("WM_SANGHA_DB", str(db_path))
    monkeypatch.setenv("WM_WATERFALL_POLICY_FILE", str(policy_file))

    now = time.time()
    # Tracks:
    # - rust_harness_cua (auto_rollover=True, human_only_wake=False): idle 900s, ctx 80k -> eligible
    # - coordination_dec1 (auto_rollover=False, human_only_wake=True): idle 900s, ctx 80k -> eligible for SEAL ONLY, NEVER wake
    # - custom_locked (idle 900s, ctx 80k, has active.lock): skipped
    # - custom_archived (archived in ide_chat.db): skipped
    # - custom_fresh (idle 60s, ctx 80k): skipped
    c_rust = "aaaa1111-1111-4111-8111-111111111111"
    c_coord = "bbbb2222-2222-4222-8222-222222222222"
    c_lock = "cccc3333-3333-4333-8333-333333333333"
    c_arch = "dddd4444-4444-4444-8444-444444444444"
    c_fresh = "eeee5555-5555-4555-8555-555555555555"

    _mk_transcript(brain, c_rust, "Track: `rust_harness_cua`", mtime=now - 900, ctx_bytes=320_000)
    _mk_transcript(brain, c_coord, "Track: `coordination_dec1`", mtime=now - 900, ctx_bytes=320_000)
    _mk_transcript(brain, c_lock, "Track: `custom_locked`", mtime=now - 900, ctx_bytes=320_000)
    _mk_transcript(brain, c_arch, "Track: `custom_archived`", mtime=now - 900, ctx_bytes=320_000)
    _mk_transcript(brain, c_fresh, "Track: `custom_fresh`", mtime=now - 60, ctx_bytes=320_000)
    _mk_sangha_db(db_path, [c_arch])

    for trk, cid in (
        ("rust_harness_cua", c_rust),
        ("coordination_dec1", c_coord),
        ("custom_locked", c_lock),
        ("custom_archived", c_arch),
        ("custom_fresh", c_fresh),
    ):
        tdir = wf._track_dir(trk)
        wf._write_active_binding(tdir, trk, cid, "test")

    (wf_root / "custom_locked" / "active.lock").write_text(str(os.getpid()), encoding="utf-8")

    # 1. --dry-run performs ZERO mutations (no policy file, no chain.jsonl, no resurrect_ready.json)
    dr = wf.do_sweep_idle(idle_sec=600, min_ctx=60_000, dry_run=True, allow_wake=True, now_epoch=now)
    assert dr["dry_run"] is True
    assert dr["sealed_count"] == 2
    assert dr["woken_count"] == 0
    assert not policy_file.exists()
    assert not (wf_root / "rust_harness_cua" / "resurrect_ready.json").exists()
    assert not (wf_root / "rust_harness_cua" / "chain.jsonl").exists()
    assert not (wf_root / "coordination_dec1" / "resurrect_ready.json").exists()

    # Check wake_allowed flags in dry-run report
    by_trk = {a["track"]: a for a in dr["actions"]}
    assert by_trk["rust_harness_cua"]["wake_allowed"] is True
    assert by_trk["coordination_dec1"]["wake_allowed"] is False

    # 2. Default live sweep-idle (allow_wake=False): SEAL-ONLY, zero wakes even on rust_harness_cua
    wake_calls: list[list[str]] = []
    mock_disp = tmp_path / "mock-dispatch"
    mock_disp.write_text("#!/usr/bin/env python3\nimport sys; print('WOKEN')\n", encoding="utf-8")
    mock_disp.chmod(0o755)
    monkeypatch.setenv("WM_SANGHA_DISPATCH_BIN", str(mock_disp))

    orig_run_cmd = wf._run_cmd

    def _spy_run_cmd(cmd, timeout_s=30, env=None):
        if any("self-rollover" in str(x) for x in cmd):
            wake_calls.append(list(cmd))
            return 0, '{"ok": true}', ""
        return orig_run_cmd(cmd, timeout_s=timeout_s, env=env)

    monkeypatch.setattr(wf, "_run_cmd", _spy_run_cmd)

    seal_only = wf.do_sweep_idle(idle_sec=600, min_ctx=60_000, dry_run=False, allow_wake=False, now_epoch=now)
    assert seal_only["seal_only_default"] is True
    assert seal_only["sealed_count"] == 2
    assert seal_only["woken_count"] == 0
    assert wake_calls == []

    rr_rust = json.loads((wf_root / "rust_harness_cua" / "resurrect_ready.json").read_text(encoding="utf-8"))
    rr_coord = json.loads((wf_root / "coordination_dec1" / "resurrect_ready.json").read_text(encoding="utf-8"))
    assert rr_rust["status"] == "resurrect-ready" and rr_rust["wake_executed"] is False
    assert rr_coord["status"] == "resurrect-ready" and rr_coord["wake_executed"] is False
    assert (wf_root / "rust_harness_cua" / "LATEST_TURN0_CRYSTAL.md").is_file()
    assert (wf_root / "coordination_dec1" / "LATEST_TURN0_CRYSTAL.md").is_file()

    # Locked, archived, fresh tracks were NOT sealed
    assert not (wf_root / "custom_locked" / "resurrect_ready.json").exists()
    assert not (wf_root / "custom_archived" / "resurrect_ready.json").exists()
    assert not (wf_root / "custom_fresh" / "resurrect_ready.json").exists()

    # 3. Running again without changes sees ALREADY_RESURRECT_READY (no duplicate pool bloat)
    repeat = wf.do_sweep_idle(idle_sec=600, min_ctx=60_000, dry_run=False, allow_wake=False, now_epoch=now)
    assert repeat["already_ready_count"] == 2
    assert repeat["sealed_count"] == 0

    # 4. With --allow-wake on fresh unsealed transcripts: ONLY rust_harness_cua wakes; coordination_dec1 NEVER wakes
    (wf_root / "rust_harness_cua" / "resurrect_ready.json").unlink()
    (wf_root / "coordination_dec1" / "resurrect_ready.json").unlink()
    woke = wf.do_sweep_idle(idle_sec=600, min_ctx=60_000, dry_run=False, allow_wake=True, now_epoch=now)
    assert woke["woken_count"] == 1
    assert len(wake_calls) == 1
    assert "rust_harness_cua" in wake_calls[0]
    assert json.loads((wf_root / "coordination_dec1" / "resurrect_ready.json").read_text())["wake_executed"] is False


# ---------------------------------------------------------------------------
# 3. Upgrade C3: L1/L2 Pin Auto-Tiering (<=10 active pins in Turn-0)
# ---------------------------------------------------------------------------


def test_p1_c3_l1_l2_pin_auto_tiering_and_fts5_recall(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wf_root = tmp_path / "wf"
    monkeypatch.setattr(wf, "WF_ROOT", wf_root)
    monkeypatch.setattr(wf, "BRAIN_DIR", tmp_path / "no_brain")
    monkeypatch.setattr(wf, "WM3", tmp_path / "no_wm3")

    probe_target = tmp_path / "l2_probe_target.txt"
    probe_target.write_text("alive", encoding="utf-8")

    # 14 pins total: 6 immutable + 4 versioned + 4 ephemeral -> 10 in L1, 4 ephemerals in L2
    pins = (
        [f"immutable:IMM_{i:02d}=imm_val_{i:02d}" for i in range(1, 7)]
        + [f"versioned:VER_{i:02d}=ver_val_{i:02d}" for i in range(1, 5)]
        + [f"ephemeral(5):EPH_{i:02d}=eph_unique_token_{i:02d}" for i in range(1, 5)]
    )

    ent1 = wf.do_pour(
        track="c3_trk",
        conv_prefix=None,
        pins=pins,
        probes=[f"EPH_01=exists:{probe_target}"],
        next_action="Test C3 tiering",
        synthetic_raw_md="## Raw\nC3 baseline\n",
        synthetic_src_tokens=90_000,
        save_gen3=False,
        include_siblings=False,
        stale_pin_check=False,
    )
    assert ent1["l1_pin_count"] == 10
    assert ent1["l2_pin_count"] == 4
    assert len(ent1["invariants"]) == 10

    tdir = wf_root / "c3_trk"
    spine_txt = (tdir / "LATEST_EPOCH_SPINE.md").read_text(encoding="utf-8")
    crystal_txt = (tdir / "LATEST_TURN0_CRYSTAL.md").read_text(encoding="utf-8")

    # All 6 immutables + all 4 versioned stay in L1 spine; all 4 ephemerals demoted to L2
    for i in range(1, 7):
        assert f"IMM_{i:02d}" in spine_txt
    for i in range(1, 5):
        assert f"VER_{i:02d}" in spine_txt
        assert f"EPH_{i:02d}" not in spine_txt
    assert "[L2_PINS_ARCHIVED]" in spine_txt
    assert "`4` overflow pin(s)" in spine_txt
    assert "[L2_PINS_ARCHIVED]" in crystal_txt

    # Verbatim preservation in archived_pins.json
    arch_file = tdir / "archived_pins.json"
    assert arch_file.is_file()
    arch_data = json.loads(arch_file.read_text(encoding="utf-8"))
    assert arch_data["count"] == 4
    for i in range(1, 5):
        assert arch_data["pins"][f"EPH_{i:02d}"]["value"] == f"eph_unique_token_{i:02d}"
    assert arch_data["pins"]["EPH_01"]["probe"] == f"exists:{probe_target}"

    # <5ms FTS5 demand-page recall of demoted L2 pins
    rec = wf.do_recall("c3_trk", "eph_unique_token_02", query_gen3=False, query_sim=False)
    assert any(h["kind"] == "l2_pins" and "EPH_02" in h["snippet"] for h in rec["waterfall_hits"])
    assert rec["fts5_ms"] < 50.0  # typically <5ms

    # verify_chain with --probe checks L2 probes too (no lost probe coverage)
    ok_v, errs_v, _, probe_rep = wf.verify_chain(tdir, run_probes=True)
    assert ok_v and errs_v == []
    assert probe_rep is not None and probe_rep["total"] == 1 and probe_rep["all_ok"] is True

    # Pool #2: adding a newer versioned pin keeps newest versioned in L1 and demotes oldest versioned to L2
    ent2 = wf.do_pour(
        track="c3_trk",
        conv_prefix=None,
        pins=["versioned:VER_NEW=ver_newest_p2"],
        next_action="Pool 2 versioned priority check",
        synthetic_raw_md="## Raw\nPool 2\n",
        synthetic_src_tokens=95_000,
        save_gen3=False,
        include_siblings=False,
        stale_pin_check=False,
    )
    assert ent2["l1_pin_count"] == 10
    assert ent2["l2_pin_count"] == 5
    spine2 = (tdir / "LATEST_EPOCH_SPINE.md").read_text(encoding="utf-8")
    assert "VER_NEW" in spine2
    # Oldest versioned from pool 1 (VER_01) was demoted verbatim to L2
    arch2 = json.loads(arch_file.read_text(encoding="utf-8"))
    assert arch2["count"] == 5
    assert "VER_01" in arch2["pins"]
    assert arch2["pins"]["VER_01"]["value"] == "ver_val_01"
