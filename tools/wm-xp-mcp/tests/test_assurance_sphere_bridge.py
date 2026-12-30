#!/usr/bin/env python3
"""Unit tests for W1 + W2: Sovereign Assurance Bridge, Sphere Grid v2, NaviCust Compiler & Proprioception."""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from pathlib import Path

MCP_DIR = Path(__file__).resolve().parent.parent
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

import engine  # noqa: E402


def _seed_assurance_tables(lakshmi_dir: Path) -> None:
    """Create and seed real pattern_ledger.db Sovereign Assurance tables in tmp_path."""
    engine.ensure_lakshmi_dbs(lakshmi_dir)
    con = sqlite3.connect(lakshmi_dir / "pattern_ledger.db")
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS posture_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            posture TEXT NOT NULL DEFAULT 'off_clock',
            taint_wall_epoch INTEGER NOT NULL DEFAULT 1,
            last_transition_at TEXT NOT NULL,
            last_transition_ts REAL NOT NULL,
            quarantined_count INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS pattern_provenance (
            agent_id TEXT NOT NULL,
            pattern_hash TEXT NOT NULL,
            on_clock_n_clean INTEGER NOT NULL DEFAULT 0,
            on_clock_d_sessions INTEGER NOT NULL DEFAULT 0,
            off_clock_n_clean INTEGER NOT NULL DEFAULT 0,
            tainted INTEGER NOT NULL DEFAULT 0,
            quarantined_epoch INTEGER NOT NULL DEFAULT 0,
            recent_faults INTEGER NOT NULL DEFAULT 0,
            last_catuskoti TEXT NOT NULL DEFAULT 'K4',
            updated_at TEXT NOT NULL,
            PRIMARY KEY (agent_id, pattern_hash)
        );
        CREATE TABLE IF NOT EXISTS kernel_verifier_receipts (
            receipt_digest TEXT PRIMARY KEY,
            agent_id TEXT NOT NULL,
            pattern_hash TEXT NOT NULL,
            checker_id TEXT NOT NULL,
            observer TEXT NOT NULL,
            verdict TEXT NOT NULL,
            scope_ok INTEGER NOT NULL,
            beta_delta REAL NOT NULL,
            violations_json TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            scitt_statement_sha256 TEXT NOT NULL DEFAULT '',
            scitt_chain_head TEXT NOT NULL DEFAULT '',
            effect_assurance_sha256 TEXT NOT NULL DEFAULT '',
            effect_check_sha256 TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS taint_quarantine_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            epoch INTEGER NOT NULL,
            agent_id TEXT NOT NULL,
            pattern_hash TEXT NOT NULL,
            reason TEXT NOT NULL,
            quarantined_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS mandala_replay_ledger (
            jti TEXT PRIMARY KEY,
            pass_id TEXT NOT NULL,
            agent_id TEXT NOT NULL,
            operation TEXT NOT NULL,
            spend_usdc REAL NOT NULL DEFAULT 0.0,
            status TEXT NOT NULL DEFAULT 'consumed',
            consumed_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS amber_triage_queue (
            triage_id TEXT PRIMARY KEY,
            agent_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            pattern_hash TEXT NOT NULL,
            posture TEXT NOT NULL,
            catuskoti TEXT NOT NULL,
            s_score REAL NOT NULL,
            reasons_json TEXT NOT NULL,
            preview TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            action TEXT,
            checker_id TEXT,
            taint_epoch INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            resolved_at TEXT
        );
        """
    )
    ts = "2026-12-30T14:00:00+00:00"
    con.execute(
        "INSERT OR REPLACE INTO posture_state VALUES (1, 'on_clock', 3, ?, 1798418178.0, 2)",
        (ts,),
    )
    # 1 Green clean pattern
    con.execute(
        "INSERT INTO patterns VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("hydrogen-builder", "p_green", "read_file", "read_file", "Path", "repo", 0, 0, "small", 20.0, 1.0, 15, 3, 0, "s1", "green", 0.1, ts, ts),
    )
    # Class A: Operational friction (apply_edits beta=62.0)
    con.execute(
        "INSERT INTO patterns VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("hydrogen-builder", "p_class_a", "mcp_whitemagic-agy-kit_fast_apply_edits", "fast_apply_edits", "edits", "repo", 1, 0, "med", 1.0, 62.0, 0, 0, 0, "s1", "amber", 0.9, None, ts),
    )
    # Class B: Epistemic drift (K3 contradiction)
    con.execute(
        "INSERT INTO patterns VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("hydrogen-builder", "p_class_b", "memory_recall", "memory_recall", "query", "repo", 0, 0, "small", 5.0, 6.0, 2, 1, 0, "s1", "amber", 0.6, None, ts),
    )
    # Class C: Hard boundary breach (MISMATCH receipt + taint quarantine)
    con.execute(
        "INSERT INTO patterns VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("hydrogen-builder", "p_class_c", "ext_gh_read", "gh", "api", "external", 0, 1, "small", 1.0, 12.0, 0, 0, 1, "s1", "amber", 0.99, None, ts),
    )
    # Benign non_promotable shell retry (0 kernel violations) -> MUST stay Class A
    con.execute(
        "INSERT INTO patterns VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("hydrogen-builder", "p_nonprom_retry", "pytest", "bash", "-c", "repo", 0, 0, "small", 3.0, 7.0, 0, 0, 1, "s1", "amber", 0.7, None, ts),
    )
    con.executemany(
        "INSERT INTO pattern_provenance VALUES (?,?,?,?,?,?,?,?,?,?)",
        [
            ("hydrogen-builder", "p_green", 12, 3, 2, 0, 0, 0, "K1", ts),
            ("hydrogen-builder", "p_class_a", 0, 0, 3, 0, 0, 2, "K4", ts),
            ("hydrogen-builder", "p_class_b", 1, 1, 2, 1, 3, 1, "K3", ts),
            ("hydrogen-builder", "p_class_c", 0, 0, 0, 1, 3, 1, "K4", ts),
        ],
    )
    con.execute(
        "INSERT INTO kernel_verifier_receipts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("rc_mismatch_1", "hydrogen-builder", "p_class_c", "fresh-verifier", "fanotify-fid", "MISMATCH", 0, 5.0, '["B2_EGRESS"]', ts, "scitt_sha", "head_sha", "eff_sha", "chk_sha"),
    )
    con.execute(
        "INSERT INTO taint_quarantine_log (epoch, agent_id, pattern_hash, reason, quarantined_at) VALUES (?,?,?,?,?)",
        (3, "hydrogen-builder", "p_class_c", "B2_EGRESS", ts),
    )
    con.execute(
        "INSERT INTO mandala_replay_ledger VALUES (?,?,?,?,?,?,?)",
        ("jti-1", "ks-1", "hydrogen-builder", "git.push.branch", 0.0, "consumed", ts),
    )
    con.commit()
    con.close()


def test_snapshot_assurance_graceful_empty(tmp_path: Path) -> None:
    snap = engine.get_snapshot("hydrogen-builder", lakshmi_dir=tmp_path)
    ass = snap["assurance"]
    assert ass["available"] is True
    assert ass["posture_state"]["posture"] == "off_clock"
    assert ass["posture_state"]["taint_wall_epoch"] == 0
    assert ass["provenance"]["total"] == 0
    assert ass["fractures"] == []
    assert ass["kernel_receipts"]["count"] == 0
    assert snap["proprioception"]["archetype"] == "Artificer"
    assert snap["proprioception"]["token_estimate"] <= 120


def test_snapshot_assurance_classification_and_proprioception(tmp_path: Path) -> None:
    _seed_assurance_tables(tmp_path)
    snap = engine.get_snapshot("hydrogen-builder", lakshmi_dir=tmp_path)
    ass = snap["assurance"]
    assert ass["posture_state"]["posture"] == "on_clock"
    assert ass["posture_state"]["taint_wall_epoch"] == 3
    assert ass["posture_state"]["quarantined_count"] == 2
    assert ass["provenance"]["total"] == 4
    assert ass["provenance"]["tainted_count"] == 2
    assert ass["provenance"]["on_clock_clean"] == 13
    assert ass["provenance"]["off_clock_clean"] == 7
    assert ass["provenance"]["catuskoti_counts"] == {"K1": 1, "K2": 0, "K3": 1, "K4": 2}
    assert ass["kernel_receipts"]["count"] == 1
    assert ass["taint_quarantine_count"] == 1
    assert ass["replay_ledger_count"] == 1

    by_hash = {f["pattern_hash"]: f for f in ass["fractures"]}
    assert by_hash["p_class_a"]["fracture_class"] == "operational_friction"
    assert "Kintsugi" in by_hash["p_class_a"]["healing_hint"]
    assert by_hash["p_class_b"]["fracture_class"] == "epistemic_drift"
    assert by_hash["p_class_c"]["fracture_class"] == "boundary_breach"
    assert "hard floor" in by_hash["p_class_c"]["healing_hint"]
    assert "7d freeze" in by_hash["p_class_c"]["healing_hint"]
    assert by_hash["p_nonprom_retry"]["fracture_class"] == "operational_friction"
    assert by_hash["p_nonprom_retry"]["non_promotable"] is True

    # Archetype mapping & <=120-token pulse
    pulse = engine.build_proprioception_pulse(snap, "hydrogen-builder")
    assert pulse["archetype"] == "Artificer"
    assert pulse["token_estimate"] <= 120
    assert "[WM-PROPRIO]" in pulse["text"]
    assert engine.get_archetype_profile("fresh-verifier")["archetype"] == "Sentinel"
    assert engine.get_archetype_profile("swarm-coordinator")["archetype"] == "Navigator"
    assert engine.get_archetype_profile("helium-scout")["archetype"] == "Scout"


def test_sphere_grid_enrichment_and_non_mutation(tmp_path: Path) -> None:
    _seed_assurance_tables(tmp_path)
    raw_grid = {
        "schema": "lakshmi-sphere-grid/1.0",
        "version": "1.0.0",
        "center_node": "obs.fs_read",
        "edges": [],
        "nodes": [
            {"id": "obs.fs_read", "label": "Read", "constellation": "code_build", "tier": 0, "ap_cost": 0, "edges_from": []},
            {"id": "draft.cow_write", "label": "CoW Write", "constellation": "code_build", "tier": 1, "ap_cost": 1, "edges_from": ["obs.fs_read"]},
            {"id": "exec.landlock_test", "label": "Test", "constellation": "code_build", "tier": 2, "ap_cost": 2, "edges_from": ["draft.cow_write"]},
            {"id": "ext.gh_read", "label": "GH Read", "constellation": "external_ops", "tier": 3, "ap_cost": 5, "edges_from": ["exec.landlock_test"]},
        ],
    }
    gfile = tmp_path / "sphere_grid_v1.json"
    orig_text = json.dumps(raw_grid)
    gfile.write_text(orig_text, encoding="utf-8")

    ass = engine.read_assurance_telemetry(tmp_path)
    grid = engine.load_sphere_grid(tmp_path, assurance=ass)
    assert len(grid["edges"]) == 3
    by_id = {n["id"]: n for n in grid["nodes"]}
    assert by_id["obs.fs_read"]["effect_signature"]["pure"] is True
    assert by_id["draft.cow_write"]["assurance"]["fracture_class"] == "operational_friction"
    assert by_id["draft.cow_write"]["assurance"]["max_beta"] == 62.0
    assert by_id["obs.fs_read"]["assurance"]["scitt_seal"] == "SCITT_LOCKED"
    # File on disk MUST remain untouched
    assert gfile.read_text(encoding="utf-8") == orig_text


def test_compile_navicust_effects_conflicts_and_program_advances(tmp_path: Path) -> None:
    _seed_assurance_tables(tmp_path)
    ass = engine.read_assurance_telemetry(tmp_path)
    grid = engine.load_sphere_grid(tmp_path, assurance=ass)

    sheet = {
        "agent_id": "hydrogen-builder",
        "posture": "off_clock",
        "unlocked_nodes": ["obs.fs_read", "draft.cow_write", "exec.landlock_test", "ext.gh_read"],
        "equipped_ap_nodes": ["obs.fs_read", "draft.cow_write", "exec.landlock_test", "ext.gh_read"],
        "ap": {"base_max": 2, "lakshmi_multiplier": 1.0},
        "streak": {"promotion_frozen_until": "2099-01-01T00:00:00+00:00"},
    }
    comp = engine.compile_navicust_effects(sheet, grid, posture="off_clock", assurance=ass)
    assert "ERR_POSTURE_CONFLICT" in comp["conflicts"]
    assert "ERR_AP_OVERFLOW" in comp["conflicts"]
    assert "ERR_TAINT_FROZEN" in comp["conflicts"]
    assert comp["effect_signature"]["pure"] is False
    assert comp["effect_signature"]["network"] == "allowlist_ro"
    assert len(comp["program_advances"]) >= 1
    assert ["obs.fs_read", "draft.cow_write", "exec.landlock_test"] in [
        pa["nodes"] for pa in comp["program_advances"]
    ]


def test_ingest_cpr_xp_scitt_mismatch_demotes(tmp_path: Path) -> None:
    _seed_assurance_tables(tmp_path)
    # Self-claim yields 0 XP
    res_self = engine.ingest_cpr_xp(
        "hydrogen-builder",
        maker_id="hydrogen-builder",
        checker_id="hydrogen-builder",
        cpr_sha256="scitt-self-1",
        domain="test",
        cpr_schema="scitt.effect_assurance.v1",
        receipt={"schema": "scitt.effect_assurance.v1", "verdict": "MATCH", "scope_ok": True},
        lakshmi_dir=tmp_path,
    )
    assert res_self["accepted"] is False
    assert res_self["xp_delta"] == 0
    assert res_self["reason"] == "ERR_MAKER_EQUALS_CHECKER"

    # MISMATCH triggers asymmetric demotion
    res_mm = engine.ingest_cpr_xp(
        "hydrogen-builder",
        maker_id="hydrogen-builder",
        checker_id="fresh-verifier",
        cpr_sha256="scitt-mismatch-1",
        domain="test",
        cpr_schema="scitt.effect_assurance.v1",
        receipt={"schema": "scitt.effect_assurance.v1", "verdict": "MISMATCH", "scope_ok": False, "pattern_hash": "p_class_c"},
        lakshmi_dir=tmp_path,
    )
    assert res_mm["accepted"] is False
    assert res_mm["xp_delta"] == 0
    assert res_mm["demoted"] is True
    assert res_mm["reason"] == "ERR_VERIFIER_MISMATCH"
    assert res_mm["sheet"]["streak"]["promotion_frozen_until"] is not None


def test_app_html_w2_sep1865_invariants() -> None:
    html_path = MCP_DIR / "ui" / "app.html"
    data = html_path.read_bytes()
    assert len(data) < 2 * 1024 * 1024
    text = data.decode("utf-8")
    # Zero external URLs / CDNs (allow standard W3C SVG XML namespace literal)
    urls = [u for u in re.findall(r'https?://[^\s"\'<>]+', text) if u != "http://www.w3.org/2000/svg"]
    assert urls == []
    for marker in (
        "tab-grid",
        "tab-sheet",
        "tab-triage",
        "tab-vault",
        "tab-loom",
        "navicust-drawer",
        "grid-proprio-strip",
        "sheet-proprio-strip",
        "SCITT_LOCKED",
        "TAINT_FRACTURE",
        "OFF-CLK SANCTUARY",
        "ON-CLK PRODUCTION",
        "Kintsugi",
    ):
        assert marker in text, f"Missing marker {marker}"
