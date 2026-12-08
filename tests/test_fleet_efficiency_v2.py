#!/usr/bin/env python3
"""Isolated unit & integration tests for Fleet Efficiency v2 (Lanes A, B, and C).

Strictly isolated via tmp_path, monkeypatch, and stub binaries; never mutates
live ~/.local/share/whitemagic state.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType

import pytest


@pytest.fixture(autouse=True)
def _isolate_braid_oracle_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep host WM_BRAID_ORACLE_ENABLE=1 from hijacking Phase-A distiller tests."""
    monkeypatch.delenv("WM_BRAID_ORACLE_ENABLE", raising=False)
    monkeypatch.delenv("WM_BRAID_ORACLE_BACKEND", raising=False)

REPO_ROOT = Path(__file__).resolve().parents[1]
DISTILLER_BIN = REPO_ROOT / "bin" / "wm_distiller.py"
WATERFALL_BIN = REPO_ROOT / "bin" / "wm-waterfall"
LOCAL_DIGEST_BIN = REPO_ROOT / "bin" / "wm-local-digest"
FLEET_DIGEST_BIN = REPO_ROOT / "bin" / "wm-fleet-digest"
GROK_FLEET_BIN = REPO_ROOT / "bin" / "wm-grok-fleet"
SQUEEZE_LOCAL_BIN = Path.home() / ".local" / "bin" / "wm-squeeze"


def _load_module(name: str, path: Path) -> ModuleType:
    prev = sys.dont_write_bytecode
    orig_sys_path = list(sys.path)
    sys.dont_write_bytecode = True
    try:
        loader = importlib.machinery.SourceFileLoader(name, str(path))
        spec = importlib.util.spec_from_loader(name, loader)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path[:] = orig_sys_path
        sys.dont_write_bytecode = prev


def _write_stub_valkyrie(
    stub_path: Path,
    *,
    payload_text: str = "",
    sleep_s: float = 0.0,
    exit_code: int = 0,
    via_stdout: bool = False,
) -> Path:
    script = f"""#!/usr/bin/env python3
import json
import sys
import time
from pathlib import Path

args = sys.argv[1:]
receipt_path = None
for i, tok in enumerate(args):
    if tok == "--receipt" and i + 1 < len(args):
        receipt_path = Path(args[i + 1])

if {sleep_s!r} > 0:
    time.sleep({sleep_s!r})

if {exit_code!r} != 0:
    sys.stderr.write("stub engine error\\n")
    sys.exit({exit_code!r})

payload = {payload_text!r}
if {via_stdout!r} or receipt_path is None:
    print(json.dumps({{"decoded_sample": payload}}))
else:
    receipt_path.write_text(json.dumps({{"decoded_sample": payload}}), encoding="utf-8")
"""
    stub_path.write_text(script, encoding="utf-8")
    stub_path.chmod(0o755)
    return stub_path


def _write_stub_weights(weights_path: Path) -> Path:
    weights_path.write_bytes(b"TM7B_STUB")
    return weights_path


def _make_cool_thermal(tmp_path: Path, temp_mc: int = 55000) -> str:
    th_dir = tmp_path / "thermal"
    th_dir.mkdir(parents=True, exist_ok=True)
    (th_dir / "temp_0").write_text(f"{temp_mc}\n", encoding="utf-8")
    return str(th_dir / "temp_*")


def _mk_transcript(brain_dir: Path, cid: str, user_msg: str, size_pad: int = 200) -> Path:
    tpath = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
    tpath.parent.mkdir(parents=True, exist_ok=True)
    l1 = json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": user_msg})
    l2 = json.dumps({"type": "PLANNER_RESPONSE", "status": "DONE", "content": "step " + ("x" * size_pad)})
    tpath.write_text(l1 + "\n" + l2 + "\n", encoding="utf-8")
    return tpath


def _isolate_waterfall(wf: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    wf_dir = tmp_path / "waterfall"
    wf_dir.mkdir(parents=True, exist_ok=True)
    wm_share = tmp_path / "wm_share"
    wm_share.mkdir(parents=True, exist_ok=True)
    brain = tmp_path / "brain"
    brain.mkdir(parents=True, exist_ok=True)
    telem = tmp_path / "agy_telemetry.jsonl"

    monkeypatch.setattr(wf, "HOME", tmp_path)
    monkeypatch.setattr(wf, "WM_SHARE", wm_share)
    monkeypatch.setattr(wf, "GEN3_STORE", wm_share / "gen3")
    monkeypatch.setattr(wf, "WF_ROOT", wf_dir)
    monkeypatch.setattr(wf, "TELEMETRY_LOG", telem)
    monkeypatch.setattr(wf, "BRAIN_DIR", brain)
    monkeypatch.setattr(wf, "WM_HANDOFF", tmp_path / "no_handoff")
    monkeypatch.setattr(wf, "WM3", tmp_path / "no_wm3")
    monkeypatch.setattr(wf, "AMBITION_MATRIX_PATH", tmp_path / "AMBITION_MATRIX.md")
    monkeypatch.setenv("WM_WATERFALL_DIR", str(wf_dir))
    monkeypatch.setenv("WM_WATERFALL_ROOT", str(wf_dir))
    monkeypatch.setenv("WM_WATERFALL_POLICY_FILE", str(wf_dir / "track_policy.json"))
    monkeypatch.setenv("WM_SANGHA_DB", str(tmp_path / "no_sangha.db"))
    monkeypatch.setenv("WM_GANYING_DISABLE", "1")
    monkeypatch.setenv("WM_THERMAL_GLOB", _make_cool_thermal(tmp_path))
    return wf_dir


# ---------------------------------------------------------------------------
# Lane A: bin/wm_distiller.py, bin/wm-waterfall, bin/wm-local-digest
# ---------------------------------------------------------------------------


def test_lane_a_distiller_disabled_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dist = _load_module("wm_distiller_t1", DISTILLER_BIN)
    monkeypatch.delenv("WM_DISTILLER_ENABLE", raising=False)
    monkeypatch.delenv("WM_DISTILLER_SOCK", raising=False)
    monkeypatch.setenv("WM_THERMAL_GLOB", _make_cool_thermal(tmp_path))

    res_shadow = dist.distill_shadow_delta("recent steps", track="fleet_efficiency_v2", enable=False)
    assert res_shadow["ok"] is False
    assert res_shadow["fallback"] is True
    assert res_shadow["distiller_status"] == "disabled"

    res_ctx = dist.distill_context("context block", "what is next?", enable=False)
    assert res_ctx["ok"] is False
    assert res_ctx["fallback"] is True
    assert res_ctx["distiller_status"] == "disabled"


def test_lane_a_distiller_thermal_guard_and_force_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dist = _load_module("wm_distiller_t2", DISTILLER_BIN)
    valid_json = json.dumps({
        "goal": "Ship Fleet Efficiency v2",
        "completed": ["Added wm_distiller"],
        "next_actions": ["Run pytest"],
        "blockers": [],
    })
    stub = _write_stub_valkyrie(tmp_path / "valkyrie-m4-engine", payload_text=f"[BOS]{valid_json}[EOS]")
    weights = _write_stub_weights(tmp_path / "distiller.tm7b")
    monkeypatch.delenv("WM_DISTILLER_SOCK", raising=False)
    monkeypatch.setenv("WM_VALKYRIE_ENGINE", str(stub))
    monkeypatch.setenv("WM_DISTILLER_WEIGHTS", str(weights))

    # HOT regime blocks distillation
    hot_res = dist.distill_shadow_delta(
        "session tail",
        track="fleet_efficiency_v2",
        enable=True,
        force_distill=False,
        thermal_info={"regime": "HOT", "max_temp_c": 89.5, "allow_bg_distill": False},
    )
    assert hot_res["ok"] is False
    assert hot_res["fallback"] is True
    assert hot_res["distiller_status"] == "thermal_hot"

    # allow_bg_distill=False also blocks distillation
    bg_blocked = dist.distill_context(
        "some context",
        "status?",
        enable=True,
        force_distill=False,
        thermal_info={"regime": "WARM", "max_temp_c": 80.0, "allow_bg_distill": False},
    )
    assert bg_blocked["ok"] is False
    assert bg_blocked["fallback"] is True
    assert bg_blocked["distiller_status"] == "thermal_hot"

    # force_distill=True bypasses thermal guard and succeeds with stub engine
    forced = dist.distill_shadow_delta(
        "session tail",
        track="fleet_efficiency_v2",
        enable=True,
        force_distill=True,
        thermal_info={"regime": "HOT", "max_temp_c": 91.0, "allow_bg_distill": False},
    )
    assert forced["ok"] is True
    assert forced["fallback"] is False
    assert forced["distiller_status"] == "used"
    assert forced["data"]["goal"] == "Ship Fleet Efficiency v2"


def test_lane_a_distiller_stub_validation_matrix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dist = _load_module("wm_distiller_t3", DISTILLER_BIN)
    weights = _write_stub_weights(tmp_path / "distiller.tm7b")
    monkeypatch.delenv("WM_DISTILLER_SOCK", raising=False)
    monkeypatch.setenv("WM_DISTILLER_WEIGHTS", str(weights))
    monkeypatch.setenv("WM_THERMAL_GLOB", _make_cool_thermal(tmp_path))

    # 1. Valid JSON wrapped in [BOS]...[EOS]
    valid_obj = {
        "goal": "Validate Fleet Efficiency v2",
        "completed": ["Lane A", "Lane B"],
        "next_actions": ["Verify Lane C"],
        "blockers": [],
    }
    ok_stub = _write_stub_valkyrie(
        tmp_path / "engine_ok",
        payload_text=f"[BOS]\n{json.dumps(valid_obj)}\n[EOS]",
    )
    monkeypatch.setenv("WM_VALKYRIE_ENGINE", str(ok_stub))
    res_ok = dist.distill_shadow_delta(
        "implemented lanes",
        track="fleet_efficiency_v2",
        sibling_tracks=["rust_harness_cua"],
        enable=True,
    )
    assert res_ok["ok"] is True
    assert res_ok["fallback"] is False
    assert res_ok["distiller_status"] == "used"
    assert res_ok["utf8_bytes"] <= 1600
    assert set(["goal", "completed", "next_actions", "blockers"]).issubset(res_ok["data"].keys())

    # 2. Oversized JSON (>1600 UTF-8 bytes)
    big_obj = {
        "goal": "Too big",
        "completed": ["x" * 1650],
        "next_actions": ["shrink"],
        "blockers": [],
    }
    big_stub = _write_stub_valkyrie(tmp_path / "engine_big", payload_text=f"[BOS]{json.dumps(big_obj)}[EOS]")
    monkeypatch.setenv("WM_VALKYRIE_ENGINE", str(big_stub))
    res_big = dist.distill_context("ctx", "q", enable=True)
    assert res_big["ok"] is False and res_big["fallback"] is True
    assert res_big["distiller_status"] == "budget_exceeded"

    # 3. Missing required key
    missing_key = {"goal": "Missing blockers", "completed": ["a"], "next_actions": ["b"]}
    miss_stub = _write_stub_valkyrie(tmp_path / "engine_miss", payload_text=f"[BOS]{json.dumps(missing_key)}[EOS]")
    monkeypatch.setenv("WM_VALKYRIE_ENGINE", str(miss_stub))
    res_miss = dist.distill_context("ctx", "q", enable=True)
    assert res_miss["ok"] is False and res_miss["fallback"] is True
    assert res_miss["distiller_status"] == "schema_invalid"

    # 4. Invalid JSON
    bad_json_stub = _write_stub_valkyrie(tmp_path / "engine_badjson", payload_text="[BOS]not json at all[EOS]")
    monkeypatch.setenv("WM_VALKYRIE_ENGINE", str(bad_json_stub))
    res_bad = dist.distill_context("ctx", "q", enable=True)
    assert res_bad["ok"] is False and res_bad["fallback"] is True
    assert res_bad["distiller_status"] == "invalid_json"

    # 5. Timeout (WM_DISTILLER_TIMEOUT_S=0.5 with slow stub)
    slow_stub = _write_stub_valkyrie(tmp_path / "engine_slow", payload_text=json.dumps(valid_obj), sleep_s=2.0)
    monkeypatch.setenv("WM_VALKYRIE_ENGINE", str(slow_stub))
    monkeypatch.setenv("WM_DISTILLER_TIMEOUT_S", "0.5")
    res_to = dist.distill_context("ctx", "q", enable=True)
    assert res_to["ok"] is False and res_to["fallback"] is True
    assert res_to["distiller_status"] == "timeout"
    monkeypatch.delenv("WM_DISTILLER_TIMEOUT_S", raising=False)

    # 6. Foreign sibling track leak
    leak_obj = {
        "goal": "Merged rust_harness_cua work",
        "completed": ["done"],
        "next_actions": ["test"],
        "blockers": [],
    }
    leak_stub = _write_stub_valkyrie(tmp_path / "engine_leak", payload_text=f"[BOS]{json.dumps(leak_obj)}[EOS]")
    monkeypatch.setenv("WM_VALKYRIE_ENGINE", str(leak_stub))
    res_leak = dist.distill_shadow_delta(
        "Worked only on fleet efficiency v2 tests",
        track="fleet_efficiency_v2",
        sibling_tracks=["rust_harness_cua"],
        enable=True,
    )
    assert res_leak["ok"] is False and res_leak["fallback"] is True
    assert res_leak["distiller_status"] == "foreign_track_leak"


def test_lane_a_waterfall_pour_dedup_and_bypass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wf = _load_module("wm_waterfall_dedup_test", WATERFALL_BIN)
    wf_dir = _isolate_waterfall(wf, monkeypatch, tmp_path)
    monkeypatch.setenv("WM_WATERFALL_DEDUP_SEC", "90.0")

    # Track 1: identical second pour within 90s reuses pool 1; force=True writes pool 2
    cid = "aaaaaaaa-1111-4222-8333-444444444444"
    _mk_transcript(wf.BRAIN_DIR, cid, "Track: `dedup_trk`\nInit.")
    p1 = wf.do_pour(
        track="dedup_trk",
        conv_prefix=cid[:8],
        pins=["immutable:LANE=A"],
        next_action="Run verify",
        save_gen3=False,
        include_siblings=False,
        stale_pin_check=False,
        synthetic_raw_md="raw crystal 1",
        synthetic_src_tokens=500,
    )
    assert p1["pool_seq"] == 1
    assert not p1.get("dedup_reused")

    p1_dup = wf.do_pour(
        track="dedup_trk",
        conv_prefix=cid[:8],
        pins=["immutable:LANE=A"],
        next_action="Run verify",
        save_gen3=False,
        include_siblings=False,
        stale_pin_check=False,
        synthetic_raw_md="raw crystal 1 dup",
        synthetic_src_tokens=500,
    )
    assert p1_dup["ok"] is True
    assert p1_dup["dedup_reused"] is True
    assert p1_dup["pool_seq"] == 1
    chain_lines = (wf_dir / "dedup_trk" / "chain.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(chain_lines) == 1

    p2_forced = wf.do_pour(
        track="dedup_trk",
        conv_prefix=cid[:8],
        pins=["immutable:LANE=A"],
        next_action="Run verify",
        save_gen3=False,
        include_siblings=False,
        stale_pin_check=False,
        synthetic_raw_md="raw crystal 2 forced",
        synthetic_src_tokens=500,
        force=True,
    )
    assert p2_forced["pool_seq"] == 2
    assert not p2_forced.get("dedup_reused")
    assert len((wf_dir / "dedup_trk" / "chain.jsonl").read_text(encoding="utf-8").splitlines()) == 2

    # Track 2: changed next_action bypasses dedup and writes pool 2
    cid2 = "bbbbbbbb-1111-4222-8333-444444444444"
    _mk_transcript(wf.BRAIN_DIR, cid2, "Track: `dedup_next_trk`\nInit.")
    wf.do_pour(
        track="dedup_next_trk",
        conv_prefix=cid2[:8],
        pins=["immutable:LANE=A"],
        next_action="Step 1",
        save_gen3=False,
        include_siblings=False,
        stale_pin_check=False,
        synthetic_raw_md="raw",
        synthetic_src_tokens=300,
    )
    p2_next = wf.do_pour(
        track="dedup_next_trk",
        conv_prefix=cid2[:8],
        pins=["immutable:LANE=A"],
        next_action="Step 2",
        save_gen3=False,
        include_siblings=False,
        stale_pin_check=False,
        synthetic_raw_md="raw",
        synthetic_src_tokens=300,
    )
    assert p2_next["pool_seq"] == 2
    assert not p2_next.get("dedup_reused")
    assert len((wf_dir / "dedup_next_trk" / "chain.jsonl").read_text(encoding="utf-8").splitlines()) == 2

    # Track 3: changed pin bypasses dedup and writes pool 2
    cid3 = "cccccccc-1111-4222-8333-444444444444"
    _mk_transcript(wf.BRAIN_DIR, cid3, "Track: `dedup_pin_trk`\nInit.")
    wf.do_pour(
        track="dedup_pin_trk",
        conv_prefix=cid3[:8],
        pins=["versioned:STEP=1"],
        next_action="Same next",
        save_gen3=False,
        include_siblings=False,
        stale_pin_check=False,
        synthetic_raw_md="raw",
        synthetic_src_tokens=300,
    )
    p2_pin = wf.do_pour(
        track="dedup_pin_trk",
        conv_prefix=cid3[:8],
        pins=["versioned:STEP=2"],
        next_action="Same next",
        save_gen3=False,
        include_siblings=False,
        stale_pin_check=False,
        synthetic_raw_md="raw",
        synthetic_src_tokens=300,
    )
    assert p2_pin["pool_seq"] == 2
    assert not p2_pin.get("dedup_reused")
    assert len((wf_dir / "dedup_pin_trk" / "chain.jsonl").read_text(encoding="utf-8").splitlines()) == 2


def test_lane_a_waterfall_shadow_draft_default_and_distill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wf = _load_module("wm_waterfall_sd_test", WATERFALL_BIN)
    wf_dir = _isolate_waterfall(wf, monkeypatch, tmp_path)
    monkeypatch.delenv("WM_DISTILLER_ENABLE", raising=False)
    monkeypatch.delenv("WM_DISTILLER_SOCK", raising=False)

    cid = "dddddddd-1111-4222-8333-444444444444"
    _mk_transcript(wf.BRAIN_DIR, cid, "Track: `sd_distill_trk`\nTesting shadow-draft distiller.", size_pad=1000)

    # Default: distiller disabled -> clean fallback, distiller_status='disabled' recorded
    res_def = wf.do_shadow_draft(track="sd_distill_trk", conv_prefix=cid[:8])
    assert res_def["ok"] is True
    assert res_def["distiller_status"] == "disabled"
    assert res_def["generator"] == "local_shadow_extractor"
    meta_def = json.loads((wf_dir / "sd_distill_trk" / "DRAFT_SHADOW_META.json").read_text(encoding="utf-8"))
    assert meta_def["distiller_status"] == "disabled"

    # CLI shadow-draft --distill with stubbed valkyrie-m4-engine -> generator='wm_distiller', distiller_status='used'
    distill_obj = {
        "goal": "Distill shadow draft",
        "completed": ["Parsed transcript"],
        "next_actions": ["Pour pool"],
        "blockers": [],
    }
    stub = _write_stub_valkyrie(tmp_path / "valkyrie-m4-engine", payload_text=f"[BOS]{json.dumps(distill_obj)}[EOS]")
    weights = _write_stub_weights(tmp_path / "distiller.tm7b")
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "WM_WATERFALL_DIR": str(wf_dir),
        "WM_WATERFALL_ROOT": str(wf_dir),
        "WM_WATERFALL_POLICY_FILE": str(wf_dir / "track_policy.json"),
        "WM_BRAIN_DIR": str(wf.BRAIN_DIR),
        "WM_AGY_TELEMETRY": str(wf.TELEMETRY_LOG),
        "WM3_STORE": str(wf.GEN3_STORE),
        "WM_SANGHA_DB": str(tmp_path / "no_sangha.db"),
        "WM_GANYING_DISABLE": "1",
        "WM_THERMAL_GLOB": _make_cool_thermal(tmp_path),
        "WM_VALKYRIE_ENGINE": str(stub),
        "WM_DISTILLER_WEIGHTS": str(weights),
    }
    env.pop("WM_DISTILLER_SOCK", None)
    env.pop("WM_DISTILLER_ENABLE", None)

    cp = subprocess.run(
        [sys.executable, "-S", str(WATERFALL_BIN), "shadow-draft", "--track", "sd_distill_trk", "--conv", cid[:8], "--distill"],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
        check=True,
    )
    out_j = json.loads(cp.stdout)
    assert out_j["ok"] is True
    assert out_j["distiller_status"] == "used"
    assert out_j["generator"] == "wm_distiller"
    meta_used = json.loads((wf_dir / "sd_distill_trk" / "DRAFT_SHADOW_META.json").read_text(encoding="utf-8"))
    assert meta_used["distiller_status"] == "used"
    assert meta_used["generator"] == "wm_distiller"


def test_lane_a_local_digest_distill_fallback_and_success(tmp_path: Path) -> None:
    doc = tmp_path / "notes.txt"
    doc.write_text(
        "Fleet Efficiency v2 status report.\n"
        "Lane A adds opt-in wm_distiller.\n"
        "Lane B adds wm-fleet-digest and grok-fleet telemetry fallback.\n"
        "Next action: verify all tests pass.\n",
        encoding="utf-8",
    )
    base_env = {
        **os.environ,
        "HOME": str(tmp_path),
        "WM_THERMAL_GLOB": _make_cool_thermal(tmp_path),
        "WM_LOCAL_EMBED_URL": "http://127.0.0.1:1/dead",
    }
    base_env.pop("WM_DISTILLER_SOCK", None)
    base_env.pop("WM_DISTILLER_ENABLE", None)

    # 1. Disabled by default
    cp_dis = subprocess.run(
        [sys.executable, "-S", str(LOCAL_DIGEST_BIN), "--file", str(doc), "--query", "what is next?"],
        capture_output=True,
        text=True,
        env=base_env,
        timeout=15,
        check=True,
    )
    assert "hybrid-extract" in cp_dis.stdout
    assert "distiller_status=disabled" in cp_dis.stdout

    # 2. --distill with missing engine -> deterministic fallback to hybrid-extract
    miss_env = {
        **base_env,
        "WM_VALKYRIE_ENGINE": str(tmp_path / "missing-valkyrie"),
        "WM_DISTILLER_WEIGHTS": str(tmp_path / "missing.tm7b"),
    }
    cp_fb = subprocess.run(
        [sys.executable, "-S", str(LOCAL_DIGEST_BIN), "--file", str(doc), "--query", "what is next?", "--distill"],
        capture_output=True,
        text=True,
        env=miss_env,
        timeout=15,
        check=True,
    )
    assert "hybrid-extract" in cp_fb.stdout
    assert "distiller_status=missing_engine" in cp_fb.stdout

    # 3. --distill with stubbed engine & weights -> wm_distiller used
    distill_obj = {
        "goal": "Summarize Fleet Efficiency v2",
        "completed": ["Lane A", "Lane B"],
        "next_actions": ["Run pytest"],
        "blockers": [],
    }
    stub = _write_stub_valkyrie(tmp_path / "valkyrie-m4-engine", payload_text=f"[BOS]{json.dumps(distill_obj)}[EOS]")
    weights = _write_stub_weights(tmp_path / "distiller.tm7b")
    ok_env = {
        **base_env,
        "WM_VALKYRIE_ENGINE": str(stub),
        "WM_DISTILLER_WEIGHTS": str(weights),
    }
    cp_ok = subprocess.run(
        [sys.executable, "-S", str(LOCAL_DIGEST_BIN), "--file", str(doc), "--query", "what is next?", "--distill"],
        capture_output=True,
        text=True,
        env=ok_env,
        timeout=15,
        check=True,
    )
    assert "wm_distiller" in cp_ok.stdout
    assert "distiller_status=used" in cp_ok.stdout
    body_json = json.loads(cp_ok.stdout.split("\n", 1)[1])
    assert body_json["goal"] == "Summarize Fleet Efficiency v2"


# ---------------------------------------------------------------------------
# Lane B: bin/wm-fleet-digest, bin/wm-grok-fleet
# ---------------------------------------------------------------------------


def _seed_synthetic_fleet_home(home: Path) -> None:
    now = time.time()
    wm_share = home / ".local" / "share" / "whitemagic"

    # waterfall/*/chain.jsonl
    wf_track = wm_share / "waterfall" / "fleet_efficiency_v2"
    wf_track.mkdir(parents=True, exist_ok=True)
    chain_rows = [
        {"pool_seq": 1, "timestamp_utc": now - 120, "conv_id": "conv-1", "turn0_tokens": 900, "dedup_reused": False},
        {"pool_seq": 2, "timestamp_utc": now - 80, "conv_id": "conv-1", "turn0_tokens": 950, "dedup_reused": True},
    ]
    (wf_track / "chain.jsonl").write_text("\n".join(json.dumps(r) for r in chain_rows) + "\n", encoding="utf-8")

    # grok_fleet/*.db
    gf_dir = wm_share / "grok_fleet"
    gf_dir.mkdir(parents=True, exist_ok=True)
    db_p = gf_dir / "fleet.db"
    con = sqlite3.connect(str(db_p))
    con.execute(
        """
        CREATE TABLE jobs (
            id TEXT PRIMARY KEY,
            status TEXT,
            wall_s REAL,
            input_tokens INTEGER,
            output_tokens INTEGER,
            error TEXT,
            started_at TEXT,
            finished_at TEXT,
            telemetry_estimated INTEGER DEFAULT 0
        )
        """
    )
    con.execute(
        "INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("j1", "done", 3.5, 1200, 300, None, str(now - 60), str(now - 56), 0),
    )
    con.execute(
        "INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "j2",
            "failed",
            5.0,
            400,
            0,
            "tool budget exceeded (very long error trace " + ("Z" * 120) + ")",
            str(now - 50),
            str(now - 45),
            1,
        ),
    )
    con.commit()
    con.close()

    # wm_squeeze_stats.jsonl
    sq_rows = [
        {"ts": int(now - 30), "cmd": "safe", "raw": 20480, "out": 2048, "cache_hit": True},
        {"ts": int(now - 20), "cmd": "pipe", "raw": 10240, "out": 1024, "cache_hit": False},
    ]
    (wm_share / "wm_squeeze_stats.jsonl").write_text("\n".join(json.dumps(r) for r in sq_rows) + "\n", encoding="utf-8")

    # agy_telemetry.jsonl
    agy_rows = [
        {"ts_epoch": int(now - 25), "last_hit_pct": 94.5, "spills": 0, "model": "gemini-4-neon-high"},
        {"ts_epoch": int(now - 15), "last_hit_pct": 96.5, "spills": 1, "model": "gemini-4-hydrogen-high"},
    ]
    (wm_share / "agy_telemetry.jsonl").write_text("\n".join(json.dumps(r) for r in agy_rows) + "\n", encoding="utf-8")

    # SharedWorkspace/board/*.md
    board_dir = home / "SharedWorkspace" / "board"
    board_dir.mkdir(parents=True, exist_ok=True)
    (board_dir / "dispatch.md").write_text("# Dispatch\n", encoding="utf-8")

    # sangha_ide_chat.db so _collect_sangha_board_gh never hits localhost:8787
    chat_db = wm_share / "sangha_ide_chat.db"
    c2 = sqlite3.connect(str(chat_db))
    c2.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, archived INTEGER DEFAULT 0)")
    c2.execute("INSERT INTO sessions VALUES ('s1', 0)")
    c2.execute("INSERT INTO sessions VALUES ('s2', 1)")
    c2.commit()
    c2.close()


def test_lane_b_fleet_digest_json_and_text_caps(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    _seed_synthetic_fleet_home(home)
    env = {**os.environ, "HOME": str(home)}

    for max_b in (3800, 900):
        cp_json = subprocess.run(
            [sys.executable, "-S", str(FLEET_DIGEST_BIN), "--dry-run", "--json", "--max-bytes", str(max_b)],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
            check=True,
        )
        assert len(cp_json.stdout.encode("utf-8")) <= max_b
        data = json.loads(cp_json.stdout)
        assert data["schema"] == "wm-fleet-digest/1.0"
        assert data["waterfall"]["pours"] == 2
        assert data["waterfall"]["dedup_reused"] == 1
        assert data["grok_fleet"]["done"] == 1
        assert data["grok_fleet"]["failed"] == 1
        assert data["grok_fleet"]["estimated_jobs"] == 1
        assert data["squeeze"]["cmds"] == 2
        assert data["agy"]["entries"] == 2
        assert data["sangha_board"]["board_24h"] == 1
        assert data["sangha_board"]["gh_status"] == "skipped_dry_run"

        cp_txt = subprocess.run(
            [sys.executable, "-S", str(FLEET_DIGEST_BIN), "--dry-run", "--max-bytes", str(max_b)],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
            check=True,
        )
        # print() appends one trailing newline; formatted body itself is capped <= max_b
        assert len(cp_txt.stdout.rstrip("\n").encode("utf-8")) <= max_b
        assert "wm-fleet-digest" in cp_txt.stdout


def test_lane_b_grok_fleet_schema_migration_and_telemetry_estimated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gf = _load_module("wm_grok_fleet_v2_test", GROK_FLEET_BIN)

    # 1. Old-schema DB without telemetry_estimated migrates cleanly on FleetStore init
    old_db = tmp_path / "old_fleet.db"
    con = sqlite3.connect(str(old_db))
    con.execute(
        """
        CREATE TABLE campaigns (
            id TEXT PRIMARY KEY,
            name TEXT,
            created_at TEXT,
            config_json TEXT,
            status TEXT
        )
        """
    )
    con.execute(
        """
        CREATE TABLE jobs (
            id TEXT NOT NULL,
            campaign_id TEXT NOT NULL,
            name TEXT NOT NULL,
            stage TEXT DEFAULT 'default',
            action TEXT NOT NULL,
            model TEXT NOT NULL,
            cwd TEXT NOT NULL,
            prompt_path TEXT NOT NULL,
            verify_cmd TEXT,
            confined INTEGER DEFAULT 0,
            max_attempts INTEGER DEFAULT 3,
            priority INTEGER DEFAULT 0,
            status TEXT DEFAULT 'pending',
            attempts INTEGER DEFAULT 0,
            session_id TEXT,
            resolved_model TEXT,
            wall_s REAL,
            api_ms INTEGER,
            input_tokens INTEGER,
            cache_read_tokens INTEGER,
            cache_write_tokens INTEGER,
            output_tokens INTEGER,
            reasoning_tokens INTEGER,
            stream_events INTEGER,
            tool_calls INTEGER,
            output_path TEXT,
            stream_log_path TEXT,
            patch_path TEXT,
            receipt_path TEXT,
            verify_exit_code INTEGER,
            error TEXT,
            started_at TEXT,
            finished_at TEXT,
            PRIMARY KEY (campaign_id, id)
        )
        """
    )
    con.commit()
    con.close()

    store = gf.FleetStore(old_db)
    chk = sqlite3.connect(str(old_db))
    cols_jobs = {r[1] for r in chk.execute("PRAGMA table_info(jobs)").fetchall()}
    cols_att = {r[1] for r in chk.execute("PRAGMA table_info(job_attempts)").fetchall()}
    chk.close()
    assert "telemetry_estimated" in cols_jobs
    assert "telemetry_estimated" in cols_att
    assert store is not None

    # 2. Stub cursor-agent emitting 0 usage events, killed on tool budget + wall timeout
    captured_prompt_file = tmp_path / "captured_prompt.txt"
    stub_cursor = tmp_path / "stub_cursor_agent"
    stub_cursor.write_text(
        f"""#!/usr/bin/env python3
import json
import sys
import time
from pathlib import Path

args = sys.argv[1:]
prompt = args[-1] if args else ""
Path({str(captured_prompt_file)!r}).write_text(prompt, encoding="utf-8")

def emit(obj):
    print(json.dumps(obj), flush=True)

emit({{"type": "system", "subtype": "init", "session_id": "sid-est", "model": "grok-4.7-medium"}})
emit({{"type": "thinking", "subtype": "delta", "text": "thinking without usage", "session_id": "sid-est"}})
if "TOOL_OVER_BUDGET" in prompt:
    for _ in range(5):
        emit({{"type": "tool_call", "subtype": "started", "session_id": "sid-est"}})
        time.sleep(0.05)
    time.sleep(2.0)
else:
    time.sleep(3.0)
""",
        encoding="utf-8",
    )
    stub_cursor.chmod(0o755)

    art_dir = tmp_path / "artifacts"
    p_tool = tmp_path / "p_tool.txt"
    p_tool.write_text("TOOL_OVER_BUDGET " + ("token " * 30), encoding="utf-8")
    res_tool = gf.exec_stream_worker(
        {
            "campaign_id": "c_est",
            "id": "j_tool",
            "action": "ask",
            "model": "medium",
            "cwd": str(tmp_path),
            "prompt_path": str(p_tool),
        },
        attempt=1,
        cursor_bin=str(stub_cursor),
        artifact_dir=art_dir,
        stall_timeout_sec=10,
        wall_timeout_sec=10,
        max_tool_calls=2,
    )
    assert res_tool["ok"] is False
    assert "tool budget exceeded" in (res_tool["error"] or "")
    assert res_tool["telemetry_estimated"] is True
    assert res_tool["input_tokens"] > 0
    assert captured_prompt_file.read_text(encoding="utf-8").startswith("[TOOL BUDGET:")

    p_wall = tmp_path / "p_wall.txt"
    p_wall.write_text("WALL_TIMEOUT_NO_USAGE " + ("word " * 25), encoding="utf-8")
    res_wall = gf.exec_stream_worker(
        {
            "campaign_id": "c_est",
            "id": "j_wall",
            "action": "ask",
            "model": "medium",
            "cwd": str(tmp_path),
            "prompt_path": str(p_wall),
        },
        attempt=1,
        cursor_bin=str(stub_cursor),
        artifact_dir=art_dir,
        stall_timeout_sec=10,
        wall_timeout_sec=1,
        streaming_grace_sec=0,
        max_tool_calls=-1,
    )
    assert res_wall["ok"] is False
    assert "wall timeout" in (res_wall["error"] or "")
    assert res_wall["telemetry_estimated"] is True
    assert res_wall["input_tokens"] > 0


def test_lane_b_grok_fleet_auto_archive_workers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    gf = _load_module("wm_grok_fleet_arch_test", GROK_FLEET_BIN)
    parser = gf.build_parser()

    ns_run = parser.parse_args(["run", "--campaign", "c1", "--auto-archive-workers"])
    ns_race = parser.parse_args(["race", "--prompt", "hi", "--auto-archive-workers"])
    ns_pipe = parser.parse_args(["pipeline", "spec.json", "--auto-archive-workers"])
    assert ns_run.auto_archive_workers is True
    assert ns_race.auto_archive_workers is True
    assert ns_pipe.auto_archive_workers is True

    # Fail-open when wm-sangha-dispatch is absent
    monkeypatch.setattr(gf.shutil, "which", lambda _name: None)
    monkeypatch.setattr(gf.Path, "home", classmethod(lambda cls: tmp_path))
    arch_missing = gf._run_auto_archive_workers()
    assert arch_missing["ok"] is False
    assert arch_missing.get("skipped") is True

    # Succeeds cleanly when stub wm-sangha-dispatch is present
    stub_disp = tmp_path / "wm-sangha-dispatch"
    stub_disp.write_text(
        "#!/usr/bin/env python3\nimport json, sys\nprint(json.dumps({'ok': True, 'archived': 2, 'argv': sys.argv[1:]}))\n",
        encoding="utf-8",
    )
    stub_disp.chmod(0o755)
    monkeypatch.setattr(gf.shutil, "which", lambda name: str(stub_disp) if name == "wm-sangha-dispatch" else None)
    arch_ok = gf._run_auto_archive_workers()
    assert arch_ok["ok"] is True
    assert arch_ok["archived"] == 2
    assert arch_ok["argv"] == ["archive-swarm-workers", "--json"]

    # cmd_run with --auto-archive-workers attaches auto_archive_workers in stdout JSON
    stub_cursor = tmp_path / "stub_cursor"
    stub_cursor.write_text(
        """#!/usr/bin/env python3
import json, sys
print(json.dumps({"type": "system", "subtype": "init", "session_id": "s1", "model": "grok-4.7-medium"}), flush=True)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "ok", "session_id": "s1", "usage": {"inputTokens": 10, "outputTokens": 5}}), flush=True)
""",
        encoding="utf-8",
    )
    stub_cursor.chmod(0o755)

    db_path = tmp_path / "run_arch.db"
    art_dir = tmp_path / "run_art"
    p_file = tmp_path / "job.txt"
    p_file.write_text("quick check", encoding="utf-8")
    store = gf.FleetStore(db_path)
    store.ensure_campaign("c_arch")
    store.enqueue_jobs(
        "c_arch",
        [{
            "id": "j1",
            "name": "j1",
            "stage": "s1",
            "action": "ask",
            "model": "grok-4.7-medium",
            "cwd": str(tmp_path),
            "prompt_path": str(p_file),
            "verify_cmd": None,
            "confined": 0,
            "max_attempts": 1,
            "priority": 0,
        }],
    )
    monkeypatch.setenv("WM_CURSOR_AGENT_BIN", str(stub_cursor))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            str(GROK_FLEET_BIN),
            "run",
            "--campaign",
            "c_arch",
            "--auto-archive-workers",
            "--min-free-ram-mb",
            "0",
            "--min-free-root-gb",
            "0",
            "--quiet",
            "--db-path",
            str(db_path),
            "--artifact-dir",
            str(art_dir),
        ],
    )
    rc = gf.main()
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["auto_archive_workers"]["ok"] is True
    assert out["auto_archive_workers"]["archived"] == 2


# ---------------------------------------------------------------------------
# Lane C: tools/wm-squeeze/src/main.rs via ~/.local/bin/wm-squeeze
# ---------------------------------------------------------------------------


def test_lane_c_wm_squeeze_pipe_caps_and_cargo_autodetect(tmp_path: Path) -> None:
    if not SQUEEZE_LOCAL_BIN.is_file():
        pytest.skip(f"installed wm-squeeze missing at {SQUEEZE_LOCAL_BIN}")

    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "WM_SQUEEZE_NO_STATS": "1",
        "WM_SQUEEZE_NO_CACHE": "1",
    }

    generic_big = "\n".join(f"log entry {i}: deterministic generic payload line {'abcdefghij' * 4}" for i in range(450))

    # 1. Default --pipe caps output <= 5120 bytes
    cp_def = subprocess.run(
        [str(SQUEEZE_LOCAL_BIN), "--pipe"],
        input=generic_big,
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
        check=True,
    )
    assert len(cp_def.stdout.encode("utf-8")) <= 5120

    # 2. --pipe --max-bytes 1200 overrides cap <= 1200 bytes
    cp_cap = subprocess.run(
        [str(SQUEEZE_LOCAL_BIN), "--pipe", "--max-bytes", "1200"],
        input=generic_big,
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
        check=True,
    )
    assert len(cp_cap.stdout.encode("utf-8")) <= 1200

    # 3. Auto-detection of Cargo output when --kind is omitted
    cargo_out = (
        "   Compiling libc v0.2.155\n"
        "   Compiling wm-squeeze v0.1.0 (/tmp/wm-squeeze)\n"
        "    Finished `dev` profile [unoptimized + debuginfo] target(s) in 1.23s\n"
        "test tests::test_one ... ok\n"
        "test tests::test_two ... ok\n"
        "test result: ok. 2 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out\n"
    )
    cp_cargo = subprocess.run(
        [str(SQUEEZE_LOCAL_BIN), "--pipe"],
        input=cargo_out,
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
        check=True,
    )
    assert "[cargo-summary:" in cp_cargo.stdout
