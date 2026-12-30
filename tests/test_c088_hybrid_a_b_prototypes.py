#!/usr/bin/env python3
"""Unit tests for C-088 Hybrid A (Resonant Turn-0 + Wildcard Echo)
and Hybrid B (AST-Snapped Byte-Budget Clamping + Catuskoti A/B Replay)."""
from __future__ import annotations

import math
import sqlite3
import sys
import time
from pathlib import Path

import numpy as np
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
BIN_DIR = REPO_ROOT / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import wm_hybrid_a_resonant as ha
import wm_hybrid_b_clamp_replay as hb


def _make_synthetic_dbs(tmp_path: Path):
    """Create tiny read-only test SQLite DBs for deterministic unit testing."""
    rng = np.random.default_rng(42)
    sess_db = tmp_path / "session_restore.db"
    chat_db = tmp_path / "ide_chat.db"

    now = time.time()
    c = sqlite3.connect(str(sess_db))
    c.execute(
        "CREATE TABLE sessions (session_id TEXT PRIMARY KEY, track TEXT, title TEXT, summary TEXT, started_at REAL, updated_at REAL)"
    )
    c.execute(
        "CREATE TABLE session_embeddings (session_id TEXT PRIMARY KEY, model TEXT, dim INTEGER, vec BLOB, text_hash TEXT, updated_at REAL)"
    )
    c.execute(
        "CREATE TABLE session_file_links (session_id TEXT, path TEXT, basename TEXT, link_kind TEXT, mentions INTEGER)"
    )

    base_vec = rng.normal(size=384).astype(np.float32)
    base_vec /= np.linalg.norm(base_vec)

    # 1: active query track (recent)
    v_q = base_vec.copy()
    # 2: closely related sibling track sharing file link (recent)
    v_sib = base_vec + 0.15 * rng.normal(size=384).astype(np.float32)
    v_sib /= np.linalg.norm(v_sib)
    # 3: old (>90d) cross-era diamond with high cosine & low lexical overlap
    v_old = base_vec + 0.25 * rng.normal(size=384).astype(np.float32)
    v_old /= np.linalg.norm(v_old)
    # 4: recent unrelated track (<30d, must NOT become wildcard)
    v_recent_other = base_vec + 0.05 * rng.normal(size=384).astype(np.float32)
    v_recent_other /= np.linalg.norm(v_recent_other)

    rows = [
        ("s-q", "active_track", "Active Hook Work", "Fix pre_tool_guard regex anchor", now - 3600, now - 3600, v_q),
        ("s-sib", "sibling_guard", "Guard Sync Patch", "Anchored glob_bin regex in pre_tool_guard.py", now - 7200, now - 7200, v_sib),
        ("s-old", "gen1_archive", "Lattice Symmetry Notes", "Holographic codex topology and alchemical distillation", now - 120 * 86400, now - 120 * 86400, v_old),
        ("s-new", "recent_clone", "Recent Clone", "Fresh track under thirty days old", now - 5 * 86400, now - 5 * 86400, v_recent_other),
    ]
    for sid, trk, title, summ, sat, uat, vec in rows:
        c.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?)", (sid, trk, title, summ, sat, uat))
        c.execute("INSERT INTO session_embeddings VALUES (?,?,?,?,?,?)", (sid, "bge-small", 384, vec.tobytes(), "h", uat))

    c.execute("INSERT INTO session_file_links VALUES (?,?,?,?,?)", ("s-q", "/repo/plugin/hooks/pre_tool_guard.py", "pre_tool_guard.py", "edit", 3))
    c.execute("INSERT INTO session_file_links VALUES (?,?,?,?,?)", ("s-sib", "/repo/plugin/hooks/pre_tool_guard.py", "pre_tool_guard.py", "edit", 2))
    c.commit()
    c.close()

    c2 = sqlite3.connect(str(chat_db))
    c2.execute(
        "CREATE TABLE fleet_discoveries (id INTEGER PRIMARY KEY, key TEXT, fact TEXT, domain TEXT, evidence TEXT, verified_by TEXT, status TEXT, created_at TEXT, updated_at TEXT, expires_at TEXT)"
    )
    c2.execute(
        "INSERT INTO fleet_discoveries VALUES (?,?,?,?,?,?,?,?,?,?)",
        (1, "guard:glob_bin", "pre_tool_guard.py needs anchored regex for glob_bin", "hooks", "cpr:12345678:pass", "verifier", "verified", "2026-12-30T10:00:00Z", "2026-12-30T10:00:00Z", ""),
    )
    c2.commit()
    c2.close()
    return str(sess_db), str(chat_db), now


def test_hybrid_a_int8_fp16_fidelity_and_budgets(tmp_path: Path):
    sess_db, chat_db, now = _make_synthetic_dbs(tmp_path)
    for quant in ("int8", "fp16"):
        cache = ha.QuantizedVectorCache(quant=quant)
        stats = cache.load(sess_db, chat_db)
        assert stats["sessions"] == 4
        assert stats["discoveries"] == 1
        assert stats["matrix_bytes"] > 0

        q = ha.QueryFingerprint(
            track_slug="active_track",
            goal_text="Fix pre_tool_guard regex anchor",
            active_files=["/repo/plugin/hooks/pre_tool_guard.py"],
            now_ts=now,
        )
        pkt = cache.rank_resonant(q)
        assert not pkt.cold_fallback
        assert pkt.est_tokens <= ha.ZONE1_MAX_TOKENS
        assert pkt.wildcard_tokens <= ha.WILDCARD_MAX_TOKENS
        assert pkt.sessions and pkt.sessions[0].track == "sibling_guard"
        assert pkt.discoveries and pkt.discoveries[0].title == "guard:glob_bin"
        assert pkt.wildcard is not None
        assert pkt.wildcard.item_id == "s-old"
        assert pkt.wildcard.age_days >= 30.0
        assert pkt.wildcard.bisociation > 0.0


def test_hybrid_a_wildcard_cooldown_and_cold_fallback(tmp_path: Path):
    sess_db, chat_db, now = _make_synthetic_dbs(tmp_path)
    cache = ha.QuantizedVectorCache(quant="int8")
    cache.load(sess_db, chat_db)

    # Putting s-old on 30d cooldown should suppress it (no other >=30d item exists)
    q_cd = ha.QueryFingerprint(
        track_slug="active_track",
        goal_text="Fix pre_tool_guard regex anchor",
        active_files=["/repo/plugin/hooks/pre_tool_guard.py"],
        now_ts=now,
        cooldown_map={"s-old": now - 5 * 86400},
    )
    pkt_cd = cache.rank_resonant(q_cd)
    assert pkt_cd.wildcard is None

    # Cold track fallback skips cosine scan cleanly without crashing
    q_cold = ha.QueryFingerprint(
        track_slug="brand_new_unembedded_track",
        goal_text="pre_tool_guard regex",
        active_files=["/repo/plugin/hooks/pre_tool_guard.py"],
        now_ts=now,
    )
    pkt_cold = cache.rank_resonant(q_cold)
    assert pkt_cold.cold_fallback is True
    assert pkt_cold.est_tokens <= ha.ZONE1_MAX_TOKENS
    assert "cold-bm25" in pkt_cold.markdown


def test_hybrid_b_regime_budgets_and_file_classification():
    assert hb.regime_byte_budget(80_000) == 16 * 1024
    assert hb.regime_byte_budget(135_000) == 10 * 1024
    assert hb.regime_byte_budget(180_000) == 6 * 1024
    assert hb.classify_file("/a/b/telemetry.jsonl") == "wide_jsonl"
    assert hb.classify_file("/a/b/core.py") == "source_code"
    assert hb.classify_file("/a/b/NOTES.md") == "doc"


def test_hybrid_b_wide_jsonl_hard_clamp_40l():
    wide_lines = ['{"payload": "' + ("x" * 600) + '"}\n' for _ in range(100)]
    f_res = hb.clamp_flat_80l(wide_lines, 1, 90, "logs/agy_telemetry.jsonl", [])
    h_res = hb.clamp_hybrid_b(wide_lines, 1, 90, "logs/agy_telemetry.jsonl", ctx_tokens=100_000, blocks=[])
    assert f_res.returned_lines == 80
    assert h_res.returned_lines <= 40
    assert h_res.returned_bytes <= hb.BUDGET_NOMINAL_BYTES
    assert h_res.returned_bytes < f_res.returned_bytes


def test_hybrid_b_ast_snap_prevents_mid_function_chop():
    # Build a synthetic Python file where flat 80L chops right before the end of a function
    header = ["# header\n"] * 50
    func = ["def target_fn():\n"] + ["    x = 1\n" for _ in range(42)] + ["    return x\n"]
    tail = ["# tail\n"] * 20
    src = "".join(header + func + tail)
    lines = src.splitlines(keepends=True)
    blocks = hb._find_python_blocks(src)

    f_res = hb.clamp_flat_80l(lines, 1, 110, "bin/sample.py", blocks)
    h_res = hb.clamp_hybrid_b(lines, 1, 110, "bin/sample.py", ctx_tokens=90_000, blocks=blocks)
    assert f_res.chopped_mid_block is True
    assert f_res.extra_round_trips >= 1
    assert h_res.chopped_mid_block is False
    assert h_res.end_line >= 94  # snapped/included full function body cleanly


def test_hybrid_b_replay_emits_catuskoti_receipt(tmp_path: Path):
    res = hb.run_ab_replay(repo_root=str(REPO_ROOT), n_trajectories=10)
    receipt = res["catuskoti_receipt"]
    assert receipt["slot_key"] == "slot:hook:pre_tool_guard:read_clamp_policy"
    assert receipt["transition"].startswith("BOTH -> ")
    assert ":" in receipt["cpr_ref"]
    assert res["trajectories_replayed"] == 10
    assert res["metrics"]["hybrid_b"]["jsonl_bytes"] < res["metrics"]["flat_80l"]["jsonl_bytes"]
