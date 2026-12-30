"""Unit tests for wm-session-restore (Phase 2)."""
from __future__ import annotations

import io
import json
import sqlite3
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

BIN_DIR = Path(__file__).resolve().parents[1] / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import wm_session_restore_core as core  # noqa: E402


def _make_summary_db(path: Path, rows: list[tuple]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE conversation_summaries ("
        "conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT, step_count INTEGER, "
        "last_modified_time TEXT, workspace_uris TEXT, source TEXT, agent_name TEXT, last_user_input_time TEXT)"
    )
    conn.executemany(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    conn.close()


def _make_vault_tar_zst(bundle_path: Path, transcript_lines: list[dict], artifact_name: str = "plan.md") -> None:
    bundle_path.parent.mkdir(parents=True, exist_ok=True)
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w:") as tf:
        t_bytes = ("\n".join(json.dumps(x) for x in transcript_lines) + "\n").encode("utf-8")
        ti = tarfile.TarInfo(name=".system_generated/logs/transcript_full.jsonl")
        ti.size = len(t_bytes)
        tf.addfile(ti, io.BytesIO(t_bytes))

        a_bytes = b"# Vault Artifact\n"
        ai = tarfile.TarInfo(name=artifact_name)
        ai.size = len(a_bytes)
        tf.addfile(ai, io.BytesIO(a_bytes))

    proc = subprocess.run(["zstd", "-q", "-c", "-"], input=tar_buf.getvalue(), capture_output=True, check=True)
    bundle_path.write_bytes(proc.stdout)


@pytest.fixture()
def synthetic_env(tmp_path: Path) -> dict[str, Path]:
    db_path = tmp_path / "session_restore.db"
    session_log = tmp_path / "session_log.jsonl"
    ide_root = tmp_path / "ide"
    cli_root = tmp_path / "cli"
    id_map = tmp_path / "agy_id_map.json"
    vault_manifest = tmp_path / "agy_vault" / "manifest.jsonl"
    waterfall_dir = tmp_path / "waterfall"
    capsule_dir = tmp_path / "capsules"

    cid_ide = "11111111-2222-3333-4444-555555555555"
    wm_ide = core.deterministic_wm_sid(cid_ide)
    cid_cli = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    wm_cli = core.deterministic_wm_sid(cid_cli)
    cid_vault = "99999999-8888-7777-6666-555555555555"
    wm_vault = core.deterministic_wm_sid(cid_vault)
    wm_gen3 = "77777777-1111-2222-3333-444444444444"

    # session_log.jsonl
    sl_records = [
        {
            "type": "session_start",
            "session_id": wm_ide,
            "ide_conversation_id": cid_ide,
            "source_store": "ide",
            "track": "t_alpha",
            "title": "[agy:t_alpha] Landlock Security Engineering",
            "timestamp": 1767000000,
        },
        {
            "session_id": wm_ide,
            "seq": 1,
            "role": "user",
            "turn_type": "turn",
            "timestamp": 1767000010,
            "content": "Let us benchmark Landlock LSM and IETF SCITT envelopes.",
        },
        {
            "session_id": wm_ide,
            "seq": 2,
            "role": "assistant",
            "turn_type": "turn",
            "timestamp": 1767000020,
            "content": "Implemented deterministic syscall sandbox and SCITT receipt verification.",
        },
        {
            "type": "session_start",
            "session_id": wm_gen3,
            "title": "Pure Gen3 Session",
            "track": "t_gen3",
            "timestamp": 1766000000,
        },
        {
            "session_id": wm_gen3,
            "seq": 1,
            "role": "user",
            "turn_type": "turn",
            "timestamp": 1766000010,
            "content": "Testing wm-session-restore special chars: foo:bar/baz.",
        },
    ]
    session_log.write_text("\n".join(json.dumps(r) for r in sl_records) + "\n", encoding="utf-8")

    # IDE & CLI conversation_summaries.db
    _make_summary_db(
        ide_root / "conversation_summaries.db",
        [(cid_ide, "Landlock Security Engineering", "SCITT preview", 2, "2026-12-29T10:00:00Z", "[]", "IDE", "agent", "2026-12-29T10:00:00Z")],
    )
    _make_summary_db(
        cli_root / "conversation_summaries.db",
        [(cid_cli, "CLI Email Triage", "Check inbox emails", 5, "2026-12-28T10:00:00Z", "[]", "CLI", "cli", "2026-12-28T10:00:00Z")],
    )

    # Brain dir for cid_ide with live transcript & artifact
    bdir = ide_root / "brain" / cid_ide
    (bdir / ".system_generated" / "logs").mkdir(parents=True)
    (bdir / "implementation_plan.md").write_text("# Plan\n", encoding="utf-8")
    (bdir / ".system_generated" / "logs" / "transcript_full.jsonl").write_text(
        json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-12-29T10:00:00Z", "content": "Live brain turn 0"}) + "\n",
        encoding="utf-8",
    )

    # Waterfall crystal for t_alpha
    cpath = waterfall_dir / "t_alpha" / "LATEST_TURN0_CRYSTAL.md"
    cpath.parent.mkdir(parents=True)
    cpath.write_text(f"# Crystal\ncid: {cid_ide}\n", encoding="utf-8")

    # ID map
    id_map.write_text(
        json.dumps({
            "entries": [{"wm_sid": wm_ide, "ide_conversation_id": cid_ide, "source_store": "ide", "track": "t_alpha"}],
            "by_wm_sid": {},
            "by_ide_cid": {},
        }),
        encoding="utf-8",
    )

    # Vault .tar.zst bundle & manifest
    bundle_path = tmp_path / "agy_vault" / "bundles" / "ide" / "2026-12" / f"{cid_vault}.tar.zst"
    _make_vault_tar_zst(
        bundle_path,
        [
            {"step_index": 1, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-12-01T12:00:00Z", "content": "Archived vault turn 1"},
            {"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-12-01T12:01:00Z", "content": "Archived vault reply 2"},
        ],
    )
    vault_manifest.parent.mkdir(parents=True, exist_ok=True)
    vault_manifest.write_text(
        json.dumps({
            "cid": cid_vault,
            "wm_sid": wm_vault,
            "source_store": "ide",
            "title": "Archived Vault Session",
            "created_at": "2026-12-01T12:00:00Z",
            "updated_at": "2026-12-01T12:05:00Z",
            "archived_at": "2026-12-29T00:00:00Z",
            "bundle_path": str(bundle_path),
            "raw_bytes": 512,
            "compressed_bytes": bundle_path.stat().st_size,
            "ratio": 0.5,
            "sha256": "deadbeef",
            "file_count": 2,
            "artifact_paths": [str(bundle_path.parent / "plan.md")],
        }) + "\n",
        encoding="utf-8",
    )

    return {
        "db_path": db_path,
        "session_log": session_log,
        "ide_root": ide_root,
        "cli_root": cli_root,
        "id_map": id_map,
        "vault_manifest": vault_manifest,
        "waterfall_dir": waterfall_dir,
        "capsule_dir": capsule_dir,
        "cid_ide": cid_ide,
        "wm_ide": wm_ide,
        "cid_cli": cid_cli,
        "wm_cli": wm_cli,
        "cid_vault": cid_vault,
        "wm_vault": wm_vault,
        "wm_gen3": wm_gen3,
    }


def _run_index(env: dict[str, Path], full: bool = True) -> dict:
    return core.index_corpus(
        db_path=env["db_path"],
        session_log=env["session_log"],
        ide_root=env["ide_root"],
        cli_root=env["cli_root"],
        id_map_path=env["id_map"],
        vault_manifest_path=env["vault_manifest"],
        waterfall_dir=env["waterfall_dir"],
        full=full,
    )


def test_deterministic_uuid5_and_schema(synthetic_env: dict[str, Path]) -> None:
    res = _run_index(synthetic_env, full=True)
    assert res["sessions_total"] == 4
    assert res["turns_total"] == 3

    conn = core.open_db(synthetic_env["db_path"], readonly=True)
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"sessions", "turns", "sessions_fts", "turns_fts", "sync_meta"}.issubset(tables)
    conn.close()


def test_incremental_sync_appends_only_new_turns(synthetic_env: dict[str, Path]) -> None:
    _run_index(synthetic_env, full=True)
    # Append one new turn to session_log.jsonl
    with synthetic_env["session_log"].open("a", encoding="utf-8") as f:
        f.write(
            json.dumps({
                "session_id": synthetic_env["wm_ide"],
                "seq": 3,
                "role": "user",
                "turn_type": "turn",
                "timestamp": 1767000030,
                "content": "Incremental sync turn three",
            }) + "\n"
        )
    res2 = _run_index(synthetic_env, full=False)
    assert res2["mode"] == "incremental"
    assert res2["turns_added"] == 1
    assert res2["turns_total"] == 4

    # Re-running sync with no changes adds 0
    res3 = _run_index(synthetic_env, full=False)
    assert res3["turns_added"] == 0


def test_search_filters_and_special_chars(synthetic_env: dict[str, Path]) -> None:
    _run_index(synthetic_env, full=True)
    r1 = core.search_sessions("SCITT", db_path=synthetic_env["db_path"])
    assert r1["count"] == 1
    assert r1["results"][0]["ide_conversation_id"] == synthetic_env["cid_ide"]
    assert r1["results"][0]["has_brain"] is True
    assert r1["results"][0]["waterfall_crystal"] is not None

    r_cli = core.search_sessions("inbox", db_path=synthetic_env["db_path"], source="cli")
    assert r_cli["count"] == 1
    assert r_cli["results"][0]["source_store"] == "cli"

    r_vault = core.search_sessions("Vault", db_path=synthetic_env["db_path"], source="vault")
    assert r_vault["count"] == 1
    assert r_vault["results"][0]["has_vault"] is True

    r_track = core.search_sessions("Landlock", db_path=synthetic_env["db_path"], track="t_alpha")
    assert r_track["count"] == 1

    # Special chars must not raise FTS5 syntax error
    r_special = core.search_sessions("wm-session-restore foo:bar/baz", db_path=synthetic_env["db_path"])
    assert r_special["count"] >= 1


def test_show_prefix_resolution(synthetic_env: dict[str, Path]) -> None:
    _run_index(synthetic_env, full=True)
    s_cid = core.show_session(synthetic_env["cid_ide"][:8], db_path=synthetic_env["db_path"])
    assert s_cid["found"] is True
    assert s_cid["session_id"] == synthetic_env["wm_ide"]

    s_wm = core.show_session(synthetic_env["wm_gen3"][:8], db_path=synthetic_env["db_path"])
    assert s_wm["found"] is True
    assert s_wm["session_id"] == synthetic_env["wm_gen3"]

    s_miss = core.show_session("00000000", db_path=synthetic_env["db_path"])
    assert s_miss["found"] is False


def test_export_md_live_vault_and_gen3(synthetic_env: dict[str, Path], tmp_path: Path) -> None:
    _run_index(synthetic_env, full=True)

    # 1. Live brain transcript
    out1 = tmp_path / "live.md"
    e1 = core.export_markdown(synthetic_env["cid_ide"][:8], db_path=synthetic_env["db_path"], out_path=out1)
    assert e1["turns_exported"] == 1
    txt1 = out1.read_text(encoding="utf-8")
    assert "Live brain turn 0" in txt1
    assert "file://" in txt1

    # 2. Vault .tar.zst transcript
    out2 = tmp_path / "vault.md"
    e2 = core.export_markdown(synthetic_env["cid_vault"][:8], db_path=synthetic_env["db_path"], out_path=out2, include_vault=True)
    assert e2["turns_exported"] == 2
    assert e2["transcript_source"].startswith("vault:")
    txt2 = out2.read_text(encoding="utf-8")
    assert "Archived vault turn 1" in txt2

    # 3. Gen3 DB fallback + max_turns
    e3 = core.export_markdown(synthetic_env["wm_gen3"][:8], db_path=synthetic_env["db_path"], max_turns=1)
    assert e3["turns_exported"] == 1
    assert "foo:bar/baz" in e3["markdown"]


def test_resume_dry_run_dispatch_and_spawn(synthetic_env: dict[str, Path]) -> None:
    _run_index(synthetic_env, full=True)

    # Session with ide_conversation_id -> dispatch
    r1 = core.resume_session(
        synthetic_env["cid_ide"][:8],
        db_path=synthetic_env["db_path"],
        dry_run=True,
        capsule_dir=synthetic_env["capsule_dir"],
    )
    assert Path(r1["capsule_path"]).exists()
    assert "wm-sangha-dispatch dispatch" in r1["command"]
    assert f"--target {synthetic_env['cid_ide']}" in r1["command"]
    assert "--dry-run" in r1["command"]

    # Gen3-only session without ide_conversation_id -> spawn
    r2 = core.resume_session(
        synthetic_env["wm_gen3"][:8],
        db_path=synthetic_env["db_path"],
        dry_run=True,
        capsule_dir=synthetic_env["capsule_dir"],
    )
    assert Path(r2["capsule_path"]).exists()
    assert "wm-sangha-dispatch spawn" in r2["command"]
    assert "--dry-run" in r2["command"]


def test_stats(synthetic_env: dict[str, Path]) -> None:
    _run_index(synthetic_env, full=True)
    st = core.get_stats(db_path=synthetic_env["db_path"])
    assert st["sessions_total"] == 4
    assert st["turns_total"] == 3
    assert st["with_vault_bundle"] == 1
    assert st["with_waterfall_crystal"] == 1


def test_parse_timestamp_filters_zero_time() -> None:
    assert core.parse_timestamp("0001-01-01T00:00:00Z") is None
    assert core.parse_timestamp(-62135596800) is None
    assert core.parse_timestamp(0) is None
    assert core.fmt_ts(-62135596800) == "unknown"
    assert core.parse_timestamp("2026-12-30T15:00:00Z") is not None
