"""Unit tests for Phase 1 Antigravity bridge upgrades and ID map backfill."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

SHARED_WORKSPACE = Path("/home/lucas/SharedWorkspace")
REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_module(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def fleet_bridge():
    return _load_module("fleet_sessions_bridge", SHARED_WORKSPACE / "fleet_sessions_bridge.py")


@pytest.fixture(scope="module")
def opencode_bridge():
    return _load_module("opencode_bridge", SHARED_WORKSPACE / "opencode_bridge.py")


@pytest.fixture(scope="module")
def id_backfill():
    return _load_module("wm_agy_id_backfill", REPO_ROOT / "bin" / "wm-agy-id-backfill")


def _write_transcript(conv_dir: Path, steps: list[dict]) -> Path:
    log_dir = conv_dir / ".system_generated" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    tf = log_dir / "transcript.jsonl"
    tf.write_text("\n".join(json.dumps(s) for s in steps) + "\n", encoding="utf-8")
    return tf


def test_export_agy_preserves_metadata_ide_cli_and_track(tmp_path: Path, monkeypatch, fleet_bridge):
    fake_home = tmp_path / "home"
    ide_root = fake_home / ".gemini" / "antigravity"
    cli_root = fake_home / ".gemini" / "antigravity-cli"
    wf_dir = fake_home / ".local" / "share" / "whitemagic" / "waterfall"

    cid_ide = "11111111-1111-4111-8111-111111111111"
    cid_cli = "22222222-2222-4222-8222-222222222222"

    conv_ide = ide_root / "brain" / cid_ide
    conv_cli = cli_root / "brain" / cid_cli
    _write_transcript(
        conv_ide,
        [
            {"type": "USER_INPUT", "content": "Hello IDE", "created_at": "2026-12-29T10:00:00Z"},
            {"type": "PLANNER_RESPONSE", "content": "Hi IDE", "created_at": "2026-12-29T10:00:05Z"},
        ],
    )
    _write_transcript(
        conv_cli,
        [
            {"type": "USER_INPUT", "content": "Hello CLI", "created_at": "2026-12-29T11:00:00Z"},
        ],
    )

    track_dir = wf_dir / "robotics_diving_bell_rd"
    track_dir.mkdir(parents=True, exist_ok=True)
    (track_dir / "active_binding.json").write_text(
        json.dumps({"track": "robotics_diving_bell_rd", "conv_id": cid_ide}),
        encoding="utf-8",
    )

    monkeypatch.setattr(fleet_bridge, "HOME", fake_home)
    monkeypatch.setattr(fleet_bridge, "AGY_ROOTS", (ide_root, cli_root))

    out_file = tmp_path / "agy_export.jsonl"
    sessions_cnt, lines_cnt = fleet_bridge.export_agy(0, "t4800-s", out_file)
    assert sessions_cnt == 2
    assert lines_cnt == 5

    records = [json.loads(json.loads(line)["content"]) for line in out_file.read_text().splitlines()]
    starts = {r["ide_conversation_id"]: r for r in records if r["type"] == "session_start"}
    turns = [r for r in records if r["type"] == "session_turn"]

    assert starts[cid_ide]["source_store"] == "ide"
    assert starts[cid_ide]["brain_dir"] == str(conv_ide)
    assert starts[cid_ide]["track"] == "robotics_diving_bell_rd"
    assert starts[cid_ide]["session_id"] == str(uuid.uuid5(fleet_bridge.AGY_NS, f"agy:{cid_ide}"))

    assert starts[cid_cli]["source_store"] == "cli"
    assert starts[cid_cli]["brain_dir"] == str(conv_cli)
    assert starts[cid_cli]["track"] is None

    ide_turns = [t for t in turns if t["ide_conversation_id"] == cid_ide]
    assert len(ide_turns) == 2
    assert all(t["track"] == "robotics_diving_bell_rd" for t in ide_turns)


def test_append_lanes_multiday_gap_fill_and_only_new(tmp_path: Path, opencode_bridge):
    session_log = tmp_path / "session_log.jsonl"
    export_day1 = tmp_path / "day1.jsonl"
    export_day2 = tmp_path / "day2.jsonl"

    sid = "aaaaaaaa-bbbb-5ccc-8ddd-eeeeeeeeeeee"
    cid = "50eb90b5-091a-401c-8fd6-74485e19102f"

    def _env(payload: dict) -> str:
        return json.dumps({"metadata": {}, "content": json.dumps(payload)})

    day1_records = [
        _env({
            "type": "session_start",
            "session_id": sid,
            "title": "[agy:t4800-s] PS-B",
            "timestamp": 1797000000000,
            "ide_conversation_id": cid,
            "source_store": "ide",
            "brain_dir": f"/tmp/brain/{cid}",
            "track": "robotics_diving_bell_rd",
        }),
        _env({
            "type": "session_turn",
            "session_id": sid,
            "sequence": 1,
            "timestamp": 1797000001000,
            "role": "user",
            "turn_type": "message",
            "content": "Day 1 user",
            "ide_conversation_id": cid,
            "track": "robotics_diving_bell_rd",
        }),
    ]
    export_day1.write_text("\n".join(day1_records) + "\n", encoding="utf-8")

    opencode_bridge.append_lanes(export_day1, session_log, only_new=False, dry_run=False)
    lines_d1 = [json.loads(l) for l in session_log.read_text().splitlines()]
    assert len(lines_d1) == 2
    assert lines_d1[0]["turn_type"] == "session_start"
    assert lines_d1[0]["ide_conversation_id"] == cid
    assert lines_d1[0]["source_store"] == "ide"
    assert lines_d1[0]["brain_dir"] == f"/tmp/brain/{cid}"
    assert lines_d1[0]["track"] == "robotics_diving_bell_rd"
    assert lines_d1[1]["track"] == "robotics_diving_bell_rd"
    assert lines_d1[1]["ide_conversation_id"] == cid

    # Day 2: includes start + turn 1 (already present) + turn 2 (new)
    day2_records = day1_records + [
        _env({
            "type": "session_turn",
            "session_id": sid,
            "sequence": 2,
            "timestamp": 1797086400000,
            "role": "assistant",
            "turn_type": "message",
            "content": "Day 2 assistant",
            "ide_conversation_id": cid,
            "track": "robotics_diving_bell_rd",
        }),
    ]
    export_day2.write_text("\n".join(day2_records) + "\n", encoding="utf-8")

    # With only_new=True, existing session is frozen (no new turn appended)
    opencode_bridge.append_lanes(export_day2, session_log, only_new=True, dry_run=False)
    lines_only_new = [json.loads(l) for l in session_log.read_text().splitlines()]
    assert len(lines_only_new) == 2

    # With only_new=False (gap-fill), turn 2 is appended without duplicating start or turn 1
    opencode_bridge.append_lanes(export_day2, session_log, only_new=False, dry_run=False)
    lines_d2 = [json.loads(l) for l in session_log.read_text().splitlines()]
    assert len(lines_d2) == 3
    assert [l.get("turn_type") for l in lines_d2] == ["session_start", "message", "message"]
    assert [l.get("sequence") for l in lines_d2[1:]] == [1, 2]


def test_sessions_gen3_sync_lanes_only_new_toggle():
    script = SHARED_WORKSPACE / "sessions_gen3_sync.sh"
    res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr

    text = script.read_text(encoding="utf-8")
    assert 'LANES_ONLY_NEW="${LANES_ONLY_NEW:-0}"' in text
    assert 'if [ "${LANES_ONLY_NEW:-0}" = "1" ]; then' in text
    assert "lane_args+=(--only-new)" in text


def test_wm_agy_id_backfill_contract_and_matching(tmp_path: Path, id_backfill):
    ag_ns = id_backfill.AGY_NS
    ide_root = tmp_path / "ide"
    cli_root = tmp_path / "cli"
    wf_dir = tmp_path / "waterfall"
    rec_dir = tmp_path / "recovered"
    beacons = tmp_path / "fleet_beacons.jsonl"
    session_log = tmp_path / "session_log.jsonl"

    cid_brain = "11111111-1111-4111-8111-111111111111"
    cid_cli_db = "22222222-2222-4222-8222-222222222222"
    cid_psb = "50eb90b5-091a-401c-8fd6-74485e19102f"
    cid_beacon = "33333333-3333-4333-8333-333333333333"
    cid_title_ts = "44444444-4444-4444-8444-444444444444"

    (ide_root / "brain" / cid_brain).mkdir(parents=True)
    cli_root.mkdir(parents=True)
    con = sqlite3.connect(str(cli_root / "conversation_summaries.db"))
    con.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT, last_modified_time TEXT)")
    con.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?)",
        (cid_cli_db, "CLI Session", "2026-12-29T12:00:00Z"),
    )
    con.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?)",
        (cid_title_ts, "Unique Title Match", "2026-12-20T12:00:00+00:00"),
    )
    con.commit()
    con.close()

    (wf_dir / "robotics_diving_bell_rd").mkdir(parents=True)
    (wf_dir / "robotics_diving_bell_rd" / "active_binding.json").write_text(
        json.dumps({"track": "robotics_diving_bell_rd", "conv_id": cid_psb}),
        encoding="utf-8",
    )
    rec_dir.mkdir(parents=True)
    (rec_dir / "02_PS-B.md").write_text(f"Original Antigravity IDE ID: {cid_psb}\n", encoding="utf-8")
    beacons.write_text(json.dumps({"conv_id": cid_beacon}) + "\n", encoding="utf-8")

    wm_brain = str(uuid.uuid5(ag_ns, f"agy:{cid_brain}"))
    wm_cli = str(uuid.uuid5(ag_ns, f"agy:{cid_cli_db}"))
    wm_psb = str(uuid.uuid5(ag_ns, f"agy:{cid_psb}"))
    wm_beacon = str(uuid.uuid5(ag_ns, f"agy:{cid_beacon}"))
    wm_title_ts = "99999999-9999-4999-8999-999999999999"  # non-uuid5 synthetic fallback
    wm_unres = "88888888-8888-4888-8888-888888888888"

    starts = [
        {"turn_type": "session_start", "session_id": wm_brain, "title": "[agy:t4800-s] Brain", "timestamp": 1798500000},
        {"turn_type": "session_start", "session_id": wm_cli, "title": "[agy:t4800-s] CLI Session", "timestamp": 1798500000},
        {"turn_type": "session_start", "session_id": wm_psb, "title": "[agy:t4800-s] PS-B", "timestamp": 1797000000},
        {"turn_type": "session_start", "session_id": wm_beacon, "title": "[agy:t4800-s] Beacon", "timestamp": 1798000000},
        {"turn_type": "session_start", "session_id": wm_title_ts, "title": "[agy:t4800-s] Unique Title Match", "timestamp": 1797768000},
        {"turn_type": "session_start", "session_id": wm_unres, "title": "[agy:t4800-s] Antigravity session deadbeef", "timestamp": 1792000000},
    ]
    session_log.write_text("\n".join(json.dumps(s) for s in starts) + "\n", encoding="utf-8")

    res = id_backfill.build_id_map(
        session_log=session_log,
        ide_root=ide_root,
        cli_root=cli_root,
        waterfall_dir=wf_dir,
        recovered_dir=rec_dir,
        beacons_path=beacons,
    )

    assert set(res.keys()) == {"generated_at", "stats", "entries", "by_wm_sid", "by_ide_cid"}
    assert res["stats"]["total_agy_sessions"] == 6
    assert res["stats"]["resolved"] == 5
    assert res["stats"]["unresolved"] == 1

    assert res["by_wm_sid"][wm_brain]["method"] == "uuid5"
    assert res["by_wm_sid"][wm_brain]["source_store"] == "ide"
    assert res["by_wm_sid"][wm_cli]["method"] == "uuid5"
    assert res["by_wm_sid"][wm_cli]["source_store"] == "cli"
    assert res["by_wm_sid"][wm_psb]["ide_conversation_id"] == cid_psb
    assert res["by_wm_sid"][wm_psb]["method"] == "artifact"
    assert res["by_wm_sid"][wm_psb]["track"] == "robotics_diving_bell_rd"
    assert res["by_ide_cid"][cid_psb]["wm_sid"] == wm_psb
    assert res["by_wm_sid"][wm_beacon]["method"] == "beacon"
    assert res["by_wm_sid"][wm_title_ts]["method"] == "title_ts"
    assert res["by_wm_sid"][wm_title_ts]["confidence"] == 0.85
    assert res["by_wm_sid"][wm_unres]["method"] == "unresolved"
    assert res["by_wm_sid"][wm_unres]["ide_conversation_id"] is None
