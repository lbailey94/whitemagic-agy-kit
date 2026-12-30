"""Unit and integration tests for Phase 4 R&D (wm_session_restore_rd + wm-session-restore-mcp)."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, List

import pytest

BIN_DIR = Path(__file__).resolve().parents[1] / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import wm_session_restore_core as core  # noqa: E402
import wm_session_restore_rd as rd  # noqa: E402


def _seed_synthetic_db(db_path: Path) -> None:
    conn = core.open_db(db_path, readonly=False)
    core.init_schema(conn, with_triggers=True)

    sessions = [
        (
            "sess-1111",
            "cid-1111",
            "ide",
            "Landlock LSM Sandbox Hardening",
            "security",
            1700000100,
            1700001000,
            2,
            None,
            None,
            None,
            "Implemented deterministic Landlock LSM enforcement in system0.",
            json.dumps(["/home/lucas/repo/bin/wm_system0.py"]),
            "/home/lucas/.local/share/whitemagic/waterfall/crystal_1111.md",
            "{}",
        ),
        (
            "sess-2222",
            "cid-2222",
            "cli",
            "System0 Kernel Policy Follow-up",
            "security",
            1700002000,
            1700003000,
            2,
            None,
            None,
            None,
            "Follow-up audit on system0 policy.",
            json.dumps(["/home/lucas/repo/bin/wm_system0.py"]),
            None,
            "{}",
        ),
        (
            "sess-3333",
            "cid-3333",
            "ide",
            "Nightly Cron History Truncation Fix",
            "infra",
            1700004000,
            1700005000,
            2,
            None,
            None,
            None,
            "Resolved automated background schedule dropping prior chat turns.",
            json.dumps(["/home/lucas/repo/bin/wm-dream"]),
            None,
            "{}",
        ),
        (
            "sess-4444",
            "cid-4444",
            "ide",
            "Unrelated UI Styling Tweaks",
            "ui",
            1700006000,
            1700007000,
            1,
            None,
            None,
            None,
            "Updated CSS variables in dashboard.",
            json.dumps(["/home/lucas/repo/ui/theme.css"]),
            None,
            "{}",
        ),
    ]
    conn.executemany(
        """
        INSERT INTO sessions(
            session_id, ide_conversation_id, source_store, title, track,
            started_at, updated_at, turn_count, brain_dir, vault_bundle_path,
            vault_sha256, summary, artifacts_json, waterfall_crystal, metadata_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        sessions,
    )
    for s in sessions:
        conn.execute(
            "INSERT INTO sessions_fts(session_id, ide_conversation_id, title, track, summary, artifacts_text) VALUES (?, ?, ?, ?, ?, ?)",
            (s[0], s[1], s[3], s[4], s[11], s[12]),
        )

    turns = [
        # All 4 sessions touch common file AGENTS.md (high DF -> low IDF)
        ("sess-1111", 0, "user", "USER_INPUT", 1700000100, "Read file:///home/lucas/repo/AGENTS.md#L1-L20 and /home/lucas/repo/bin/wm_system0.py"),
        ("sess-1111", 1, "model", "PLANNER", 1700000200, "Updated brain/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee/plan.md and /home/lucas/repo/bin/wm_system0.py:42"),
        ("sess-2222", 0, "user", "USER_INPUT", 1700002000, "Check /home/lucas/repo/AGENTS.md and /home/lucas/repo/bin/wm_system0.py"),
        ("sess-2222", 1, "model", "PLANNER", 1700002100, "Ignore /tmp/scratch.py and __pycache__/foo.pyc"),
        ("sess-3333", 0, "user", "USER_INPUT", 1700004000, "Read /home/lucas/repo/AGENTS.md"),
        ("sess-3333", 1, "model", "PLANNER", 1700004100, "Fixed /home/lucas/repo/bin/wm-dream"),
        ("sess-4444", 0, "user", "USER_INPUT", 1700006000, "Read /home/lucas/repo/AGENTS.md"),
    ]
    conn.executemany(
        "INSERT INTO turns(session_id, seq, role, turn_type, timestamp, content) VALUES (?, ?, ?, ?, ?, ?)",
        turns,
    )
    conn.commit()
    conn.close()


def _make_mock_vec(text: str) -> List[float]:
    t = text.lower()
    # 4-dim orthogonal-ish semantic space:
    # dim 0: security/landlock, dim 1: cron/schedule/history/truncation, dim 2: ui/css, dim 3: bias
    v0 = 1.0 if any(k in t for k in ("landlock", "sandbox", "security", "system0")) else 0.0
    v1 = 1.0 if any(k in t for k in ("cron", "schedule", "nightly", "daily", "dropping", "history", "resumed", "truncation", "chat turns")) else 0.0
    v2 = 1.0 if any(k in t for k in ("css", "ui", "dashboard", "theme")) else 0.0
    v3 = 0.1
    return [v0, v1, v2, v3]


@pytest.fixture()
def mock_embed_server():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            inputs = body.get("input", [])
            data = [
                {"index": i, "embedding": _make_mock_vec(txt)}
                for i, txt in enumerate(inputs)
            ]
            resp = json.dumps({"model": body.get("model", "bge-small"), "data": data}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield f"http://127.0.0.1:{port}/v1/embeddings"
    finally:
        srv.shutdown()
        srv.server_close()


def test_file_link_graph_and_idf_related(tmp_path: Path) -> None:
    db_path = tmp_path / "restore.db"
    _seed_synthetic_db(db_path)

    gs = rd.sync_file_graph(db_path=db_path, force=True)
    assert gs["ok"] is True
    assert gs["total_edges"] > 0

    # Noise paths must be filtered out
    noise_res = rd.query_file_sessions("scratch.py", db_path=db_path)
    assert noise_res["count"] == 0

    # Fragment #L1-L20 and :42 must be stripped; wm_system0.py should match sess-1111 & sess-2222
    fs = rd.query_file_sessions("wm_system0.py", db_path=db_path)
    assert fs["count"] == 2
    assert fs["results"][0]["session_id"] == "sess-1111"  # 3 mentions vs 2 mentions

    # Related sessions for sess-1111: sess-2222 shares rare wm_system0.py + AGENTS.md,
    # whereas sess-3333/sess-4444 only share common AGENTS.md (IDF = log((4+1)/(4+1)) = 0)
    rel = rd.query_related_sessions("sess-1111", db_path=db_path, limit=5)
    assert rel["found"] is True
    assert rel["count"] >= 1
    assert rel["results"][0]["session_id"] == "sess-2222"
    assert "wm_system0.py" in rel["results"][0]["shared_files"]
    # sess-3333 should not outrank sess-2222 (in fact IDF of AGENTS.md across all 4 sessions is 0)
    assert all(r["session_id"] != "sess-3333" for r in rel["results"])


def test_embed_sync_and_hybrid_search_with_fallback(tmp_path: Path, mock_embed_server: str) -> None:
    db_path = tmp_path / "restore.db"
    _seed_synthetic_db(db_path)
    rd.sync_file_graph(db_path=db_path, force=True)

    # Initial embed sync
    es1 = rd.embed_sync(db_path=db_path, endpoint=mock_embed_server, batch_size=2)
    assert es1["ok"] is True
    assert es1["embedded_now"] == 4
    assert es1["total_embedded"] == 4

    # Incremental second run should skip all 4
    es2 = rd.embed_sync(db_path=db_path, endpoint=mock_embed_server, batch_size=2)
    assert es2["embedded_now"] == 0
    assert es2["skipped"] == 4

    # Paraphrase query with ZERO lexical overlap with sess-3333's title/summary/turns:
    # "daily cron dropping resumed conversation history" -> semantic vector hits sess-3333!
    hyb = rd.hybrid_search(
        "daily cron dropping resumed conversation history",
        db_path=db_path,
        endpoint=mock_embed_server,
        alpha=0.7,
        limit=5,
    )
    assert hyb["mode"] == "hybrid_rrf"
    assert hyb["count"] >= 1
    assert hyb["results"][0]["session_id"] == "sess-3333"
    assert hyb["results"][0]["cosine_sim"] is not None

    # Graceful fallback when embedder is unreachable
    fb = rd.hybrid_search(
        "Landlock",
        db_path=db_path,
        endpoint="http://127.0.0.1:1/v1/embeddings",
        limit=5,
    )
    assert fb["mode"] == "bm25_fallback"
    assert "fallback_reason" in fb
    assert fb["count"] >= 1
    assert fb["results"][0]["session_id"] == "sess-1111"


def test_mcp_stdio_roundtrip(tmp_path: Path, mock_embed_server: str) -> None:
    db_path = tmp_path / "restore.db"
    _seed_synthetic_db(db_path)
    rd.sync_file_graph(db_path=db_path, force=True)
    rd.embed_sync(db_path=db_path, endpoint=mock_embed_server, batch_size=4)

    mcp_bin = BIN_DIR / "wm-session-restore-mcp"
    env = dict(os.environ)
    env["WM_SESSION_RESTORE_DB"] = str(db_path)
    env["WM_EMBEDDER_ENDPOINT"] = mock_embed_server

    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "session_restore_search", "arguments": {"query": "Landlock", "limit": 3}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "session_restore_hybrid_search", "arguments": {"query": "daily cron dropping resumed conversation history", "alpha": 0.7, "limit": 3}}},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "session_restore_show", "arguments": {"session_id": "sess-1111", "turns_limit": 2}}},
        {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "session_restore_file_graph", "arguments": {"mode": "file_sessions", "target": "wm_system0.py"}}},
        {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "session_restore_file_graph", "arguments": {"mode": "related", "target": "sess-1111"}}},
    ]
    stdin_payload = "\n".join(json.dumps(r) for r in requests) + "\n"

    proc = subprocess.run(
        [sys.executable, str(mcp_bin)],
        input=stdin_payload,
        text=True,
        capture_output=True,
        env=env,
        timeout=15,
        check=True,
    )
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    assert len(lines) == 7  # notification produces no response

    by_id: Dict[int, dict] = {json.loads(ln)["id"]: json.loads(ln) for ln in lines}
    assert by_id[1]["result"]["serverInfo"]["name"] == "wm-session-restore-mcp"

    tool_names = [t["name"] for t in by_id[2]["result"]["tools"]]
    assert set(tool_names) == {
        "session_restore_search",
        "session_restore_hybrid_search",
        "session_restore_show",
        "session_restore_file_graph",
    }

    for rid in (3, 4, 5, 6, 7):
        res_obj = by_id[rid]["result"]
        assert res_obj["isError"] is False
        text = res_obj["content"][0]["text"]
        assert len(text.encode("utf-8")) <= 8192
        parsed = json.loads(text)
        assert parsed is not None

    assert json.loads(by_id[3]["result"]["content"][0]["text"])["results"][0]["session_id"] == "sess-1111"
    assert json.loads(by_id[4]["result"]["content"][0]["text"])["results"][0]["session_id"] == "sess-3333"
    assert json.loads(by_id[5]["result"]["content"][0]["text"])["found"] is True
    assert json.loads(by_id[6]["result"]["content"][0]["text"])["count"] == 2
    assert json.loads(by_id[7]["result"]["content"][0]["text"])["results"][0]["session_id"] == "sess-2222"
