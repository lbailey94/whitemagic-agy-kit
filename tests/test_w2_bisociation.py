#!/usr/bin/env python3
"""Wave 2 Frontier D tests: archive_echoes.db dedup/policy, calibrated ccos bisociation,
and cryptographic Turn-0 domain fence (0 lore leaks into codex)."""
from __future__ import annotations

import json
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

import wm_build_archive_echoes as ae
import wm_hybrid_a_resonant as ha


def _unit(v: np.ndarray) -> np.ndarray:
    n = float(np.linalg.norm(v))
    return (v / n).astype(np.float32) if n > 1e-12 else v.astype(np.float32)


def test_archive_echoes_dedup_lineage_and_policy_filter(tmp_path: Path):
    """Verify SHA-256 paragraph dedup, MandalaOS->NewSystems collapse, lineage, and 0 policy hits."""
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()

    shared_p1 = "Holographic lattice symmetry binds temporal echoes across eras without losing provenance or structural invariants."
    shared_p2 = "Deterministic memory architecture separates engineering state from exploratory mythos via cryptographic domain fences."
    unique_p = "A third independent paragraph describing alchemical resonance and non-commutative operator algebras in latent space."
    ea_p = "This paragraph mentions Corrigibility R2 and Lightcone Commons which must be filtered at birth time."
    claude_p = "This paragraph mentions Claude Sonnet and Anthropic which must be filtered at birth time."
    grok_p = "This paragraph mentions Grok and xAI which must be filtered at birth time."

    # NewSystems is larger, MandalaOS is 100% subset of NewSystems
    (lib_dir / "NewSystems-txt.txt").write_text(
        "\n\n".join([shared_p1, shared_p2, unique_p, ea_p, claude_p, grok_p]),
        encoding="utf-8",
    )
    (lib_dir / "MandalaOS-txt.txt").write_text(
        "\n\n".join([shared_p1, shared_p2]),
        encoding="utf-8",
    )

    out_db = tmp_path / "archive_echoes.db"
    stats = ae.build_archive_echoes(
        library_dir=str(lib_dir),
        output_db=str(out_db),
        max_echoes=100,
        min_echo_chars=40,
    )
    assert stats["library_files"] == 2
    assert stats["mandala_in_newsystems_pct"] == 100.0
    assert stats["policy_filtered"]["ZERO_EA"] == 1
    assert stats["policy_filtered"]["NO_CLAUDE"] == 1
    assert stats["policy_filtered"]["NO_GROK"] == 1
    assert stats["policy_hits_in_db"] == 0
    assert stats["unique_clean_paragraphs"] == 3
    assert out_db.stat().st_size < ae.MAX_DB_BYTES

    conn = sqlite3.connect(str(out_db))
    rows = conn.execute(
        "SELECT snippet, source_files, first_seen_file, first_seen_order, domain FROM echoes ORDER BY first_seen_order ASC"
    ).fetchall()
    conn.close()
    assert len(rows) == 3
    # Verify lineage preserved for deduped paragraphs
    sfiles_0 = json.loads(rows[0][1])
    assert "NewSystems-txt.txt" in sfiles_0
    assert "MandalaOS-txt.txt" in sfiles_0
    assert rows[0][2] == "NewSystems-txt.txt"
    assert [r[3] for r in rows] == [1, 2, 3]
    for snip, *_ in rows:
        assert ae.check_policy_violation(snip) is None


def test_real_archive_echoes_db_if_built():
    """Validate the built /home/lucas/.gemini/antigravity/scratch/w2_archive_echoes/archive_echoes.db."""
    real_db = Path(ae.DEFAULT_OUTPUT_DB)
    if not real_db.is_file():
        pytest.skip("Built archive_echoes.db not present")
    assert real_db.stat().st_size < ae.MAX_DB_BYTES
    conn = sqlite3.connect(f"file:{real_db}?mode=ro", uri=True)
    stats = dict(conn.execute("SELECT key, value FROM build_stats").fetchall())
    assert float(stats["mandala_in_newsystems_pct"]) == 100.0
    assert int(stats["policy_hits_in_db"]) == 0
    snippets = [r[0] for r in conn.execute("SELECT snippet FROM echoes").fetchall()]
    conn.close()
    for s in snippets:
        assert ae.check_policy_violation(s) is None


def _make_bisociation_dbs(tmp_path: Path):
    """Create a 24-session DB with near-duplicate (>0.95), in-band [0.35, 0.65], and noise (<0.15) candidates."""
    rng = np.random.default_rng(7)
    sess_db = tmp_path / "session_restore.db"
    chat_db = tmp_path / "ide_chat.db"
    now = time.time()

    c = sqlite3.connect(str(sess_db))
    c.execute("CREATE TABLE sessions (session_id TEXT PRIMARY KEY, track TEXT, title TEXT, summary TEXT, started_at REAL, updated_at REAL)")
    c.execute("CREATE TABLE session_embeddings (session_id TEXT PRIMARY KEY, model TEXT, dim INTEGER, vec BLOB, text_hash TEXT, updated_at REAL)")
    c.execute("CREATE TABLE session_file_links (session_id TEXT, path TEXT, basename TEXT, link_kind TEXT, mentions INTEGER)")

    # Orthogonal basis vectors for controlled mean-centered cosine
    q_dir = _unit(rng.normal(size=384))
    orth = _unit(rng.normal(size=384))
    orth = _unit(orth - np.dot(orth, q_dir) * q_dir)

    # Active query session
    rows = [
        ("s-q", "codex_active", "Active Codex Track", "Implement HKDF SQLCipher domain isolation", now - 3600, now - 3600, q_dir),
    ]
    # Near-duplicate (>0.98 cos) >= 30d old: MUST be rejected by [0.35, 0.65] band
    v_clone = _unit(0.99 * q_dir + 0.05 * orth)
    rows.append(("s-clone", "old_clone", "Old Clone Track", "Duplicate SQLCipher HKDF domain isolation", now - 90 * 86400, now - 90 * 86400, v_clone))

    # Target bisociation bridge: cos ~ 0.50 (inside [0.35, 0.65]), >= 30d old, 0 lexical overlap, shared_sessions == 0
    v_bridge = _unit(0.50 * q_dir + np.sqrt(1.0 - 0.50**2) * orth)
    rows.append(("s-bridge", "ancient_bridge", "Topology & Geometry", "Riemannian curvature bounds for orthogonal subspace routing", now - 150 * 86400, now - 150 * 86400, v_bridge))

    # Creative lore session tagged creative:lore (must never leak into codex queries)
    rows.append(("s-lore", "creative:lore:myth", "Mythic Lore", "Astral garden chronicles and cosmic loom", now - 120 * 86400, now - 120 * 86400, v_bridge))

    # Background noise sessions (<0.10 cos) to stabilize corpus mean near 0
    for i in range(20):
        v_bg = _unit(rng.normal(size=384))
        v_bg = _unit(v_bg - np.dot(v_bg, q_dir) * q_dir)
        rows.append((f"s-bg-{i}", f"bg_{i}", f"Background Track {i}", f"Unrelated module {i} telemetry", now - (40 + i) * 86400, now - (40 + i) * 86400, v_bg))

    for sid, trk, title, summ, sat, uat, vec in rows:
        c.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?)", (sid, trk, title, summ, sat, uat))
        c.execute("INSERT INTO session_embeddings VALUES (?,?,?,?,?,?)", (sid, "bge-small", 384, vec.tobytes(), "h", uat))

    c.execute("INSERT INTO session_file_links VALUES (?,?,?,?,?)", ("s-q", "/repo/schema.rs", "schema.rs", "edit", 2))
    c.commit()
    c.close()

    c2 = sqlite3.connect(str(chat_db))
    c2.execute("CREATE TABLE fleet_discoveries (id INTEGER PRIMARY KEY, key TEXT, fact TEXT, domain TEXT, evidence TEXT, verified_by TEXT, status TEXT, created_at TEXT, updated_at TEXT, expires_at TEXT)")
    c2.execute("INSERT INTO fleet_discoveries VALUES (?,?,?,?,?,?,?,?,?,?)", (1, "lore:secret", "Secret creative lore fact", "creative:lore", "cpr:1:pass", "verifier", "verified", "2026-12-30T10:00:00Z", "2026-12-30T10:00:00Z", ""))
    c2.commit()
    c2.close()
    return str(sess_db), str(chat_db), now


def test_calibrated_ccos_band_selects_bridge_not_clone_under_10ms(tmp_path: Path):
    sess_db, chat_db, now = _make_bisociation_dbs(tmp_path)
    cache = ha.QuantizedVectorCache(quant="int8")
    cache.load(sess_db, chat_db)

    # Verify calibration hook
    assert ha.calibrate_encoder_band(0.10) == (0.35, 0.65)
    lo, hi = ha.calibrate_encoder_band(0.45)
    assert 0.20 <= lo < 0.35 and hi == 0.65

    q = ha.QueryFingerprint(
        track_slug="codex_active",
        goal_text="Implement HKDF SQLCipher domain isolation",
        active_files=["/repo/schema.rs"],
        now_ts=now,
        domain=ha.DOMAIN_CODEX,
    )
    t0 = time.perf_counter()
    pkt = cache.rank_resonant(q)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert elapsed_ms < 10.0
    assert pkt.est_tokens <= ha.ZONE1_MAX_TOKENS
    assert pkt.wildcard_tokens <= ha.WILDCARD_MAX_TOKENS
    assert pkt.wildcard is not None
    # Must pick the [0.35, 0.65] bridge, NOT the >0.95 near-duplicate clone
    assert pkt.wildcard.item_id == "s-bridge"
    assert 0.35 <= pkt.wildcard.cosine <= 0.65


def test_zero_lore_leaks_across_100_codex_queries_and_domain_tag(tmp_path: Path):
    sess_db, chat_db, now = _make_bisociation_dbs(tmp_path)
    # Also attach real archive_echoes.db if present, else build a tiny one
    echo_db = Path(ae.DEFAULT_OUTPUT_DB)
    if not echo_db.is_file():
        lib_dir = tmp_path / "lib"
        lib_dir.mkdir()
        (lib_dir / "Lore-txt.txt").write_text("Creative lore echo paragraph about cosmic lattices and mythic resonance.", encoding="utf-8")
        echo_db = tmp_path / "echoes.db"
        ae.build_archive_echoes(str(lib_dir), str(echo_db), min_echo_chars=20)

    cache = ha.QuantizedVectorCache(quant="int8")
    stats = cache.load(sess_db, chat_db, archive_echoes_db=str(echo_db))
    assert stats["archive_echoes"] > 0

    tag_codex = ha.compute_domain_fence_tag(ha.DOMAIN_CODEX)
    tag_lore = ha.compute_domain_fence_tag(ha.DOMAIN_CREATIVE_LORE)
    assert tag_codex != tag_lore
    assert tag_codex == ha.compute_domain_fence_tag(ha.DOMAIN_CODEX)

    lore_leaks = 0
    for i in range(100):
        q = ha.QueryFingerprint(
            track_slug="codex_active",
            goal_text=f"Engineering query {i} HKDF SQLCipher",
            active_files=["/repo/schema.rs"],
            now_ts=now,
            domain=ha.DOMAIN_CODEX,
        )
        pkt = cache.rank_resonant(q)
        assert pkt.domain == ha.DOMAIN_CODEX
        assert pkt.domain_tag == tag_codex
        assert tag_codex in pkt.markdown
        assert pkt.est_tokens <= ha.ZONE1_MAX_TOKENS
        assert pkt.wildcard_tokens <= ha.WILDCARD_MAX_TOKENS
        for c in list(pkt.discoveries) + list(pkt.sessions) + ([pkt.wildcard] if pkt.wildcard else []):
            if c.domain == ha.DOMAIN_CREATIVE_LORE or c.track.startswith("creative:lore") or c.item_id.startswith("echo:"):
                lore_leaks += 1

    assert lore_leaks == 0
