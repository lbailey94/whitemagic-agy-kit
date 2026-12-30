#!/usr/bin/env python3
"""Unit & HTTP smoke tests for wm-sidecar session-restore status and search."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SIDECAR_DIR = ROOT / "plugin" / "sidecars" / "wm-sidecar"
if str(SIDECAR_DIR) not in sys.path:
    sys.path.insert(0, str(SIDECAR_DIR))

import cockpit  # noqa: E402


def _create_synthetic_db(db_path: Path, huge_rows: int = 0) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        """
        CREATE TABLE sessions (
            session_id TEXT PRIMARY KEY,
            ide_conversation_id TEXT,
            source_store TEXT,
            title TEXT,
            track TEXT,
            started_at INTEGER,
            updated_at INTEGER,
            turn_count INTEGER DEFAULT 0,
            brain_dir TEXT,
            vault_bundle_path TEXT,
            vault_sha256 TEXT,
            summary TEXT,
            artifacts_json TEXT,
            waterfall_crystal TEXT,
            metadata_json TEXT
        );
        CREATE TABLE turns (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            seq INTEGER NOT NULL,
            role TEXT,
            turn_type TEXT,
            timestamp INTEGER,
            content TEXT,
            UNIQUE(session_id, seq)
        );
        CREATE VIRTUAL TABLE sessions_fts USING fts5(
            session_id, ide_conversation_id, title, track, summary, artifacts_text,
            tokenize='porter unicode61'
        );
        CREATE VIRTUAL TABLE turns_fts USING fts5(
            content, content='turns', content_rowid='id',
            tokenize='porter unicode61'
        );
        CREATE TRIGGER turns_ai AFTER INSERT ON turns BEGIN
            INSERT INTO turns_fts(rowid, content) VALUES (new.id, new.content);
        END;
        CREATE TABLE session_file_links (
            session_id TEXT NOT NULL,
            path TEXT NOT NULL,
            basename TEXT NOT NULL,
            link_kind TEXT NOT NULL,
            mentions INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY(session_id, path, link_kind)
        );
        CREATE TABLE session_embeddings (
            session_id TEXT PRIMARY KEY,
            model TEXT NOT NULL,
            dim INTEGER NOT NULL,
            vec BLOB NOT NULL,
            text_hash TEXT NOT NULL,
            updated_at INTEGER NOT NULL
        );
        """
    )

    sessions = [
        (
            "sess-alpha-001",
            "conv-alpha",
            "agy_ide",
            "Phase 5 Cockpit Restore",
            "agy_memory_retrieval_restore_upgrades_dec29",
            1700000000,
            1700000500,
            2,
            "/tmp/vault/alpha.tar.zst",
            "Wired session_restore_status into cockpit.py and server.py",
        ),
        (
            "sess-beta-002",
            "conv-beta",
            "opencode",
            "Timer Scheduling Audit",
            "infra_timers",
            1700001000,
            1700001500,
            1,
            "",
            "Audited systemd user units and flock locking",
        ),
    ]
    for sid, cid, src, title, track, st, up, tc, vpath, summary in sessions:
        conn.execute(
            "INSERT INTO sessions(session_id, ide_conversation_id, source_store, title, track, started_at, updated_at, turn_count, vault_bundle_path, summary) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (sid, cid, src, title, track, st, up, tc, vpath, summary),
        )
        conn.execute(
            "INSERT INTO sessions_fts(session_id, ide_conversation_id, title, track, summary, artifacts_text) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (sid, cid, title, track, summary, ""),
        )

    conn.execute(
        "INSERT INTO turns(session_id, seq, role, turn_type, timestamp, content) VALUES (?, ?, ?, ?, ?, ?)",
        ("sess-alpha-001", 1, "user", "text", 1700000100, "Implement FTS5 byte budget cap in cockpit.py"),
    )
    conn.execute(
        "INSERT INTO turns(session_id, seq, role, turn_type, timestamp, content) VALUES (?, ?, ?, ?, ?, ?)",
        ("sess-beta-002", 1, "assistant", "text", 1700001100, "Special token test: /home/lucas/bin/wm-agy-vault --refresh-index"),
    )
    conn.execute(
        "INSERT INTO session_file_links(session_id, path, basename, link_kind, mentions) VALUES (?, ?, ?, ?, ?)",
        ("sess-alpha-001", "plugin/sidecars/wm-sidecar/cockpit.py", "cockpit.py", "edited", 3),
    )
    conn.execute(
        "INSERT INTO session_file_links(session_id, path, basename, link_kind, mentions) VALUES (?, ?, ?, ?, ?)",
        ("sess-beta-002", "bin/wm-agy-vault", "wm-agy-vault", "read", 2),
    )
    conn.execute(
        "INSERT INTO session_embeddings(session_id, model, dim, vec, text_hash, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
        ("sess-alpha-001", "test-emb", 4, b"\x00" * 16, "abc123", 1700000500),
    )

    for i in range(huge_rows):
        sid = f"sess-huge-{i:03d}-" + ("x" * 24)
        title = f"Huge Session {i} " + ("payload " * 8)
        summary = "megablock " + ("Z" * 500)
        conn.execute(
            "INSERT INTO sessions(session_id, ide_conversation_id, source_store, title, track, started_at, updated_at, turn_count, vault_bundle_path, summary) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (sid, f"cid-{i}", "agy_cli", title, "huge_track", 1700002000 + i, 1700002000 + i, 1, "", summary),
        )
        conn.execute(
            "INSERT INTO sessions_fts(session_id, ide_conversation_id, title, track, summary, artifacts_text) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (sid, f"cid-{i}", title, "huge_track", summary, ""),
        )

    conn.commit()
    conn.close()


def test_session_restore_status_and_live_cockpit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "session_restore.db"
    _create_synthetic_db(db_path)
    monkeypatch.setenv("WM_SESSION_RESTORE_DB", str(db_path))

    st = cockpit.session_restore_status()
    assert st["ok"] is True
    assert st["sessions"] == 2
    assert st["turns"] == 2
    assert st["vaulted"] == 1
    assert st["file_edges"] == 2
    assert st["embeddings"] == 1
    assert st["db_size_mb"] >= 0.0
    assert st["elapsed_ms"] >= 0.0

    live = cockpit.collect_live_cockpit()
    assert "session_restore" in live
    assert live["session_restore"]["ok"] is True
    assert live["session_restore"]["sessions"] == 2


def test_action_session_restore_search_fts_file_and_special_chars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "session_restore.db"
    _create_synthetic_db(db_path)
    monkeypatch.setenv("WM_SESSION_RESTORE_DB", str(db_path))

    # FTS5 query
    code, res = cockpit.action_session_restore_search({"query": "cockpit", "limit": 5})
    assert code == 200
    assert res["ok"] is True
    assert res["count"] >= 1
    assert any(r["session_id"] == "sess-alpha-001" for r in res["results"])

    # File link lookup only
    code, res_file = cockpit.action_session_restore_search({"file": "wm-agy-vault", "limit": 5})
    assert code == 200
    assert res_file["ok"] is True
    assert res_file["count"] == 1
    assert res_file["results"][0]["session_id"] == "sess-beta-002"

    # Source filter
    code, res_src = cockpit.action_session_restore_search({"query": "cockpit", "source": "opencode"})
    assert code == 200
    assert res_src["ok"] is True
    assert res_src["count"] == 0

    # Special FTS5 characters must not throw
    for tricky in ['foo:bar/baz-qux "unclosed', "AND OR NOT * ::: ---", "--refresh-index"]:
        c_tr, r_tr = cockpit.action_session_restore_search({"query": tricky})
        assert c_tr == 200
        assert r_tr["ok"] is True
        assert len(json.dumps(r_tr).encode("utf-8")) <= 4096

    # Empty query and file -> 400
    c_bad, r_bad = cockpit.action_session_restore_search({})
    assert c_bad == 400
    assert r_bad["ok"] is False


def test_action_session_restore_search_byte_cap_and_missing_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Missing DB graceful degradation
    missing = tmp_path / "does_not_exist.db"
    monkeypatch.setenv("WM_SESSION_RESTORE_DB", str(missing))

    st_missing = cockpit.session_restore_status()
    assert st_missing["ok"] is False
    assert st_missing["sessions"] == 0

    c_miss, r_miss = cockpit.action_session_restore_search({"query": "anything"})
    assert c_miss == 200
    assert r_miss["ok"] is False
    assert r_miss["results"] == []
    assert len(json.dumps(r_miss).encode("utf-8")) <= 4096

    # Huge payload strict <= 4096 UTF-8 byte cap
    huge_db = tmp_path / "huge.db"
    _create_synthetic_db(huge_db, huge_rows=30)
    monkeypatch.setenv("WM_SESSION_RESTORE_DB", str(huge_db))

    c_huge, r_huge = cockpit.action_session_restore_search({"query": "megablock", "limit": 20})
    assert c_huge == 200
    assert r_huge["ok"] is True
    assert r_huge["truncated"] is True
    encoded = json.dumps(r_huge).encode("utf-8")
    assert len(encoded) <= 4096


def test_sidecar_http_live_and_session_restore_search(tmp_path: Path) -> None:
    db_path = tmp_path / "http_sr.db"
    _create_synthetic_db(db_path)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    disc_file = cache_dir / "sidecar.json"

    env = dict(os.environ)
    env["WM_SESSION_RESTORE_DB"] = str(db_path)
    env["WM_SIDECAR_PORT"] = "0"
    env["WM_HANDOFF_CACHE_DIR"] = str(cache_dir)

    proc = subprocess.Popen(
        [sys.executable, "-S", "-B", str(SIDECAR_DIR / "server.py")],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.time() + 8.0
        port = None
        while time.time() < deadline:
            if disc_file.is_file():
                try:
                    info = json.loads(disc_file.read_text(encoding="utf-8"))
                    if info.get("port"):
                        port = int(info["port"])
                        break
                except Exception:
                    pass
            time.sleep(0.05)
        assert port is not None, f"sidecar did not write discovery file: {proc.stderr.read() if proc.stderr else ''}"

        base = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(f"{base}/api/live", timeout=3.0) as resp:
            assert resp.status == 200
            live = json.loads(resp.read().decode("utf-8"))
            assert "session_restore" in live
            assert live["session_restore"]["ok"] is True
            assert live["session_restore"]["sessions"] == 2

        req = urllib.request.Request(
            f"{base}/api/actions/session-restore-search",
            data=json.dumps({"query": "cockpit", "limit": 5}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            assert resp.status == 200
            raw = resp.read()
            assert len(raw) <= 4096
            body = json.loads(raw.decode("utf-8"))
            assert body["ok"] is True
            assert body["count"] >= 1
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=4.0)
        except subprocess.TimeoutExpired:
            proc.kill()
