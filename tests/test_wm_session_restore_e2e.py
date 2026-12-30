#!/usr/bin/env python3
"""End-to-end & integration tests for wm-session-restore Phase 5 wiring."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
BIN_DIR = REPO_ROOT / "bin"
CORE_PATH = BIN_DIR / "wm_session_restore_core.py"
RD_PATH = BIN_DIR / "wm_session_restore_rd.py"
CLI_RESTORE = BIN_DIR / "wm-session-restore"
CLI_HANDOFF = BIN_DIR / "wm-handoff"
CLI_WATERFALL = BIN_DIR / "wm-waterfall"

PROD_DB = Path(os.path.expanduser("~/.local/share/whitemagic/session_restore.db"))
PROD_MANIFEST = Path(os.path.expanduser("~/.local/share/whitemagic/agy_vault/manifest.jsonl"))


def _load_mod(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


core = _load_mod("wm_session_restore_core", CORE_PATH)
rd = _load_mod("wm_session_restore_rd", RD_PATH)


def _build_tar_zst(dest: Path, files: dict[str, bytes]) -> None:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:") as tf:
        for arcname, data in files.items():
            ti = tarfile.TarInfo(name=arcname)
            ti.size = len(data)
            ti.mtime = 1796000000
            tf.addfile(ti, io.BytesIO(data))
    dest.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["zstd", "-q", "-f", "-", "-o", str(dest)],
        input=buf.getvalue(),
        capture_output=True,
        check=True,
    )
    assert proc.returncode == 0


def test_synthetic_vault_e2e_lossless_and_decoy_ignored(tmp_path: Path) -> None:
    """Synthetic .tar.zst with decoy subagent log + real transcript_full.jsonl + artifact."""
    if not shutil.which("zstd"):
        pytest.skip("zstd binary not installed")

    cid = "11112222-3333-4444-5555-666677778888"
    bundle_path = tmp_path / "vault" / "bundles" / "app" / "2026-12" / f"{cid}.tar.zst"
    manifest_path = tmp_path / "vault" / "manifest.jsonl"

    decoy_lines = [
        json.dumps({"step_index": 1, "source": "USER_INPUT", "type": "user", "created_at": "2026-12-01T10:00:00Z", "content": "DECOY_SUBAGENT_PROMPT"}),
    ]
    main_lines = [
        json.dumps({"step_index": 1, "source": "USER_INPUT", "type": "user", "created_at": "2026-12-01T10:01:00Z", "content": "MAIN_TURN_ONE_ALPHA"}),
        json.dumps({"step_index": 2, "source": "MODEL", "type": "assistant", "created_at": "2026-12-01T10:01:10Z", "content": "MAIN_TURN_TWO_BETA touching bin/wm-handoff"}),
        json.dumps({"step_index": 3, "source": "USER_INPUT", "type": "user", "created_at": "2026-12-01T10:02:00Z", "content": "MAIN_TURN_THREE_GAMMA"}),
    ]
    artifact_bytes = b"# Plan Artifact\nVerified Phase 5 wiring.\n"

    # Put decoy BEFORE main transcript in tar order to test ranking fix
    _build_tar_zst(
        bundle_path,
        {
            ".system_generated/subagents/helper-1/transcript_full.jsonl": ("\n".join(decoy_lines) + "\n").encode("utf-8"),
            ".system_generated/logs/transcript_full.jsonl": ("\n".join(main_lines) + "\n").encode("utf-8"),
            "plan_artifact.md": artifact_bytes,
            "metadata.json": json.dumps({"conversation_id": cid, "title": "[agy:p5] Synthetic Vault Test"}).encode("utf-8"),
        },
    )

    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    sid = core.deterministic_wm_sid(cid)
    manifest_path.write_text(
        json.dumps({
            "cid": cid,
            "wm_sid": sid,
            "source_store": "app",
            "created_at": "2026-12-01T10:01:00Z",
            "updated_at": "2026-12-01T10:02:00Z",
            "bundle_path": str(bundle_path),
            "sha256": "deadbeef",
            "title": "[agy:p5] Synthetic Vault Test",
        }) + "\n",
        encoding="utf-8",
    )

    db_path = tmp_path / "session_restore.db"
    sess_log = tmp_path / "session_log.jsonl"
    sess_log.write_text("", encoding="utf-8")
    id_map = tmp_path / "id_map.json"
    id_map.write_text("{}", encoding="utf-8")

    # Index with brain_dir absent
    core.index_corpus(
        db_path=db_path,
        session_log=sess_log,
        ide_root=tmp_path / "no_ide",
        cli_root=tmp_path / "no_cli",
        id_map_path=id_map,
        vault_manifest_path=manifest_path,
        waterfall_dir=tmp_path / "no_wf",
        full=True,
    )

    # Also seed turns in DB for resume capsule preview
    conn = core.open_db(db_path, readonly=False)
    sid = core.deterministic_wm_sid(cid)
    conn.execute("UPDATE sessions SET turn_count = 3 WHERE session_id = ?", (sid,))
    conn.commit()
    conn.close()

    out_md = tmp_path / "exported.md"
    exp = core.export_markdown(cid, db_path=db_path, out_path=out_md, include_vault=True)
    assert exp["turns_exported"] == 3
    assert exp["transcript_source"] == f"vault:{bundle_path}"
    md_text = out_md.read_text(encoding="utf-8")
    assert "MAIN_TURN_ONE_ALPHA" in md_text
    assert "MAIN_TURN_TWO_BETA" in md_text
    assert "MAIN_TURN_THREE_GAMMA" in md_text
    assert "plan_artifact.md" in md_text
    assert "DECOY_SUBAGENT_PROMPT" not in md_text

    cap_dir = tmp_path / "capsules"
    res = core.resume_session(cid, db_path=db_path, dry_run=True, capsule_dir=cap_dir)
    assert res["dry_run"] is True
    assert Path(res["capsule_path"]).is_file()
    cap_text = Path(res["capsule_path"]).read_text(encoding="utf-8")
    assert sid in cap_text
    assert cid in cap_text


def test_real_vault_e2e_non_destructive(tmp_path: Path) -> None:
    """Non-destructive E2E test against a real >5d zstd bundle in agy_vault."""
    if not PROD_DB.is_file() or not PROD_MANIFEST.is_file() or not shutil.which("zstd"):
        pytest.skip("Real agy_vault manifest or session_restore.db not present")

    conn = core.open_db(PROD_DB, readonly=True)
    row = conn.execute(
        """
        SELECT session_id, ide_conversation_id, title, track, started_at, updated_at, turn_count, vault_bundle_path
        FROM sessions
        WHERE vault_bundle_path IS NOT NULL
          AND ide_conversation_id IS NOT NULL
          AND turn_count BETWEEN 10 AND 80
        ORDER BY updated_at ASC
        LIMIT 1
        """
    ).fetchone()
    conn.close()
    if not row:
        pytest.skip("No suitable medium-sized vault bundle found in session_restore.db")

    bundle_path = Path(row["vault_bundle_path"])
    if not bundle_path.is_file():
        pytest.skip(f"Vault bundle missing on disk: {bundle_path}")

    cid = row["ide_conversation_id"]
    db_stat_before = PROD_DB.stat()
    bundle_stat_before = bundle_path.stat()

    # Independently decompress with zstd -dc to get expected turn count & first/last turn content
    proc = subprocess.run(["zstd", "-dc", str(bundle_path)], capture_output=True, check=True)
    expected_turns = []
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as tf:
        members = {m.name: m for m in tf.getmembers() if m.isfile()}
        tf_member = None
        for cand in ("transcript_full.jsonl", "transcript.jsonl"):
            for name, m in members.items():
                if name.endswith(cand) and "subagent" not in name.lower():
                    tf_member = m
                    break
            if tf_member:
                break
        assert tf_member is not None, f"No transcript jsonl in {bundle_path}"
        raw = tf.extractfile(tf_member).read().decode("utf-8", errors="replace")
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                expected_turns.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    assert len(expected_turns) > 0

    # Create a temp DB pointing ONLY to the vault bundle (brain_dir=None) to force vault export-md
    tmp_db = tmp_path / "tmp_vault_only.db"
    tconn = core.open_db(tmp_db, readonly=False)
    core.init_schema(tconn, with_triggers=False)
    tconn.execute(
        """
        INSERT INTO sessions(session_id, ide_conversation_id, source_store, title, track, started_at, updated_at, turn_count, brain_dir, vault_bundle_path)
        VALUES (?, ?, 'vault', ?, ?, ?, ?, ?, NULL, ?)
        """,
        (row["session_id"], cid, row["title"], row["track"], row["started_at"], row["updated_at"], row["turn_count"], str(bundle_path)),
    )
    tconn.commit()
    tconn.close()

    out_md = tmp_path / "real_export.md"
    p_exp = subprocess.run(
        [sys.executable, str(CLI_RESTORE), "--db", str(tmp_db), "export-md", cid, "--include-vault", "--out", str(out_md)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert out_md.is_file()
    md_text = out_md.read_text(encoding="utf-8")
    assert f"vault:{bundle_path}" in md_text
    assert md_text.count("### Turn ") == len(expected_turns)
    # Verify non-empty turn content parity
    non_empty = [t.get("content", "").strip() for t in expected_turns if (t.get("content") or "").strip()]
    if non_empty:
        assert non_empty[0][:80] in md_text
        assert non_empty[-1][:80] in md_text

    # Run resume --dry-run against real prod DB (read-only) with temp capsule-dir
    cap_dir = tmp_path / "real_capsules"
    p_res = subprocess.run(
        [sys.executable, str(CLI_RESTORE), "--db", str(PROD_DB), "resume", cid, "--dry-run", "--capsule-dir", str(cap_dir), "--json"],
        capture_output=True,
        text=True,
        check=True,
    )
    res_json = json.loads(p_res.stdout)
    assert res_json["dry_run"] is True
    assert Path(res_json["capsule_path"]).is_file()

    # Confirm zero writes to prod DB or vault bundle
    assert PROD_DB.stat().st_mtime_ns == db_stat_before.st_mtime_ns
    assert bundle_path.stat().st_mtime_ns == bundle_stat_before.st_mtime_ns


def test_query_context_bounded_hard_cap_and_health(tmp_path: Path) -> None:
    """Verify query_context_bounded enforces <=max_bytes even with huge snippets, and get_health_summary works."""
    db_path = tmp_path / "bounded.db"
    conn = core.open_db(db_path, readonly=False)
    core.init_schema(conn, with_triggers=True)
    rd.ensure_rd_schema(conn)

    huge_text = "waterfall_keyword " + ("X" * 3000)
    for i in range(6):
        sid = f"sid-{i}"
        cid = f"cid-{i}"
        conn.execute(
            "INSERT INTO sessions(session_id, ide_conversation_id, source_store, title, track, updated_at, turn_count) VALUES (?, ?, 'app', ?, 'p5', ?, 2)",
            (sid, cid, f"Session {i} " + ("T" * 100), 1796000000 + i),
        )
        conn.execute(
            "INSERT INTO turns(session_id, seq, role, turn_type, timestamp, content) VALUES (?, 1, 'MODEL', 'assistant', ?, ?)",
            (sid, 1796000000 + i, huge_text),
        )
        conn.execute(
            "INSERT INTO session_file_links(session_id, path, basename, link_kind, mentions) VALUES (?, ?, ?, 'abs_path', ?)",
            (sid, f"/home/lucas/repo/bin/wm-handoff", "wm-handoff", 5 + i),
        )
    conn.commit()
    conn.close()

    h = core.get_health_summary(db_path=db_path, manifest_path=tmp_path / "missing_manifest.jsonl")
    assert h["ok"] is True
    assert h["sessions"] == 6
    assert h["turns"] == 6
    assert h["file_edges"] == 6

    bad_h = core.get_health_summary(db_path=tmp_path / "does_not_exist.db")
    assert bad_h["ok"] is False

    for cap in (4096, 1200, 512):
        res = core.query_context_bounded(
            query="waterfall_keyword",
            files=["bin/wm-handoff"],
            exclude_cid="cid-0",
            limit=5,
            max_bytes=cap,
            db_path=db_path,
        )
        assert res["ok"] is True
        raw_bytes = len(json.dumps(res).encode("utf-8"))
        assert raw_bytes <= cap
        assert res["bytes"] == raw_bytes
        all_cids = [x["ide_conversation_id"] for x in res["fts_hits"] + res["file_graph_hits"]]
        assert "cid-0" not in all_cids


def test_query_context_bounded_warm_latency_real_db() -> None:
    if not PROD_DB.is_file():
        pytest.skip("Real session_restore.db not present")
    # Warm up SQLite page cache for the same query + file-link index pages
    core.query_context_bounded(query="waterfall", files=["bin/wm-waterfall", "bin/wm-handoff"], db_path=PROD_DB, max_bytes=4096)
    times = []
    res = None
    for _ in range(2):
        t0 = time.perf_counter()
        res = core.query_context_bounded(query="waterfall", files=["bin/wm-waterfall", "bin/wm-handoff"], db_path=PROD_DB, max_bytes=4096)
        times.append((time.perf_counter() - t0) * 1000.0)
    assert res is not None and res["ok"] is True
    assert len(json.dumps(res).encode("utf-8")) <= 4096
    assert min(times) < 50.0, f"Warm latency {min(times):.2f}ms exceeded 50ms"


def test_wm_handoff_restore_wiring(tmp_path: Path) -> None:
    db_path = tmp_path / "handoff_restore.db"
    conn = core.open_db(db_path, readonly=False)
    core.init_schema(conn, with_triggers=True)
    rd.ensure_rd_schema(conn)
    conn.execute(
        "INSERT INTO sessions(session_id, ide_conversation_id, source_store, title, track, updated_at, turn_count) VALUES ('s-prior', 'prior-cid-1234', 'app', 'Prior Restore Session', 'p5', 1796000000, 4)"
    )
    conn.execute(
        "INSERT INTO turns(session_id, seq, role, turn_type, timestamp, content) VALUES ('s-prior', 1, 'MODEL', 'assistant', 1796000000, 'Implemented restore_token_xyz in wm_session_restore_core.py')"
    )
    conn.commit()
    conn.close()

    tp = tmp_path / "curr-cid-9999" / ".system_generated" / "logs" / "transcript.jsonl"
    tp.parent.mkdir(parents=True, exist_ok=True)
    tp.write_text(
        json.dumps({"step_index": 1, "source": "USER_INPUT", "type": "user", "created_at": "2026-12-30T10:00:00Z", "content": "Wire restore into handoff"}) + "\n",
        encoding="utf-8",
    )

    env = os.environ.copy()
    env["WM_SESSION_RESTORE_DB"] = str(db_path)

    p1 = subprocess.run(
        [sys.executable, str(CLI_HANDOFF), "--transcript", str(tp), "--no-waterfall", "--restore-query", "restore_token_xyz"],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    assert "## Related Prior Sessions (wm-session-restore)" in p1.stdout
    assert "prior-cid-12" in p1.stdout

    p2 = subprocess.run(
        [sys.executable, str(CLI_HANDOFF), "--transcript", str(tp), "--no-waterfall", "--restore-query", "restore_token_xyz", "--no-restore"],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    assert "## Related Prior Sessions (wm-session-restore)" not in p2.stdout


def test_wm_waterfall_recall_restore_wiring(tmp_path: Path) -> None:
    db_path = tmp_path / "wf_restore.db"
    conn = core.open_db(db_path, readonly=False)
    core.init_schema(conn, with_triggers=True)
    rd.ensure_rd_schema(conn)
    conn.execute(
        "INSERT INTO sessions(session_id, ide_conversation_id, source_store, title, track, updated_at, turn_count) VALUES ('s-wf', 'wf-cid-5678', 'app', 'Waterfall Prior', 'p5', 1796000000, 2)"
    )
    conn.execute(
        "INSERT INTO turns(session_id, seq, role, turn_type, timestamp, content) VALUES ('s-wf', 1, 'MODEL', 'assistant', 1796000000, 'wf_probe_token_abc')"
    )
    conn.execute(
        "INSERT INTO session_file_links(session_id, path, basename, link_kind, mentions) VALUES ('s-wf', '/home/lucas/repo/bin/wm-waterfall', 'wm-waterfall', 'abs_path', 3)"
    )
    conn.commit()
    conn.close()

    env = os.environ.copy()
    env["WM_SESSION_RESTORE_DB"] = str(db_path)

    p1 = subprocess.run(
        [sys.executable, str(CLI_WATERFALL), "recall", "--no-sim", "--restore-files", "bin/wm-waterfall", "wf_probe_token_abc"],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    data1 = json.loads(p1.stdout)
    assert "session_restore" in data1
    assert "session_restore_ms" in data1
    sr1 = data1["session_restore"]
    assert sr1["ok"] is True
    assert len(json.dumps(sr1).encode("utf-8")) <= 4096
    assert len(sr1["fts_hits"]) >= 1
    assert len(sr1["file_graph_hits"]) >= 1

    p2 = subprocess.run(
        [sys.executable, str(CLI_WATERFALL), "recall", "--no-sim", "--no-restore", "wf_probe_token_abc"],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    data2 = json.loads(p2.stdout)
    assert data2["session_restore"].get("disabled") is True
    assert data2["session_restore"]["fts_hits"] == []
