#!/usr/bin/env python3
"""Unit & MCP stdio contract tests for wm-xp-mcp SEP-1865 MCP App."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

MCP_DIR = Path(__file__).resolve().parent.parent
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

import engine  # noqa: E402
import server  # noqa: E402


class XpCockpitEngineAndMcpTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wm-xp-mcp-")
        self.lakshmi_dir = Path(self._tmp.name)
        engine.ensure_lakshmi_dbs(self.lakshmi_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_anti_rubber_stamp_non_promotable_sinks(self) -> None:
        for cmd, flags in (
            ("bash", "-c"),
            ("python3", "-c"),
            ("sh", "-c"),
            ("curl", "| sh"),
            ("sudo", "ls"),
        ):
            rec = engine.canonical_pattern_record(
                "run_command",
                cmd,
                flags,
                "repo_workspace",
                False,
                False,
                "small(<1KB)",
                raw_preview=f"{cmd} {flags}",
            )
            self.assertTrue(rec["non_promotable"], f"{cmd} {flags} must be non_promotable")

            # Seed into patterns and verify triage promote is refused
            con = sqlite3.connect(self.lakshmi_dir / "pattern_ledger.db")
            con.execute(
                """
                INSERT OR REPLACE INTO patterns (
                    agent_id, pattern_hash, tool_name, exec_basename, flag_shape, scope_root_class,
                    mutates_disk, touches_network, payload_bucket, alpha, beta, n_clean, d_sessions,
                    non_promotable, last_lane, last_s_score, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    "hydrogen-builder",
                    rec["pattern_hash"],
                    "run_command",
                    cmd,
                    flags,
                    "repo_workspace",
                    0,
                    0,
                    "small(<1KB)",
                    100.0,
                    1.0,
                    100,
                    10,
                    1,
                    "amber",
                    0.5,
                    "2026-12-26T00:00:00+00:00",
                ),
            )
            con.commit()
            con.close()

            res = engine.triage_decision(
                "hydrogen-builder",
                rec["pattern_hash"],
                "promote",
                lakshmi_dir=self.lakshmi_dir,
            )
            self.assertFalse(res.get("ok"))
            self.assertEqual(res.get("error"), "ERR_NON_PROMOTABLE_SINK")

    def test_maker_ne_checker_zero_xp_and_replay_guard(self) -> None:
        # Self-reported completion yields 0 XP
        self_claim = engine.ingest_cpr_xp(
            "hydrogen-builder",
            maker_id="hydrogen-builder",
            checker_id="hydrogen-builder",
            cpr_sha256="sha-self-1",
            domain="test",
            lakshmi_dir=self.lakshmi_dir,
        )
        self.assertFalse(self_claim["accepted"])
        self.assertEqual(self_claim["xp_delta"], 0)
        self.assertEqual(self_claim["reason"], "ERR_MAKER_EQUALS_CHECKER")

        # Independent verifier mints XP
        verified = engine.ingest_cpr_xp(
            "hydrogen-builder",
            maker_id="hydrogen-builder",
            checker_id="fresh-verifier",
            cpr_sha256="sha-valid-1",
            domain="milestone",
            s_novelty=0.8,
            lakshmi_dir=self.lakshmi_dir,
        )
        self.assertTrue(verified["accepted"])
        self.assertGreater(verified["xp_delta"], 0)

        # Replay of same cpr_sha256 yields 0 XP
        replay = engine.ingest_cpr_xp(
            "hydrogen-builder",
            maker_id="hydrogen-builder",
            checker_id="fresh-verifier",
            cpr_sha256="sha-valid-1",
            domain="milestone",
            lakshmi_dir=self.lakshmi_dir,
        )
        self.assertFalse(replay["accepted"])
        self.assertEqual(replay["xp_delta"], 0)
        self.assertEqual(replay["reason"], "ERR_REPLAY_CPR")

    def test_asymmetric_demotion_revokes_keys_and_freezes_promotion(self) -> None:
        # Promote agent to tier 2 and mint a Key Sphere first
        con = sqlite3.connect(self.lakshmi_dir / "agent_sheets.db")
        engine._ensure_agent_row(con, "hydrogen-builder")
        con.execute("UPDATE agent_sheets SET sphere_tier=2 WHERE agent_id='hydrogen-builder'")
        con.commit()
        con.close()

        ks = engine.mint_key_sphere(
            "hydrogen-builder",
            ["git.push.branch"],
            "local_repo",
            maker_id="hydrogen-builder",
            checker_id="gemini-helium-low",
            cpr_pointer="0123456789abcdef:pass",
            lakshmi_dir=self.lakshmi_dir,
        )
        self.assertTrue(ks["ok"], ks)
        con = sqlite3.connect(self.lakshmi_dir / "agent_sheets.db")
        con.execute("UPDATE key_spheres SET status='active' WHERE pass_id=?", (ks["pass_id"],))
        con.commit()
        con.close()

        # Trigger asymmetric demotion
        dem = engine.apply_asymmetric_demotion(
            "hydrogen-builder",
            reason="secret_preflight_violation",
            severity=0.5,
            lakshmi_dir=self.lakshmi_dir,
        )
        self.assertTrue(dem["demoted"])
        self.assertEqual(dem["demotion"]["prev_tier"], 2)
        self.assertEqual(dem["demotion"]["new_tier"], 1)
        self.assertEqual(dem["sheet"]["streak"]["clean_verified_runs"], 0)
        self.assertGreater(dem["sheet"]["alignment"]["karma_debt"], 0.0)
        self.assertIsNotNone(dem["sheet"]["streak"]["promotion_frozen_until"])

        con = sqlite3.connect(self.lakshmi_dir / "agent_sheets.db")
        status = con.execute("SELECT status FROM key_spheres WHERE pass_id=?", (ks["pass_id"],)).fetchone()[0]
        con.close()
        self.assertEqual(status, "revoked")

        # Promotions must be frozen for 7d
        rec = engine.canonical_pattern_record("run_command", "git", "status", "repo_workspace", False, False, "0")
        pcon = sqlite3.connect(self.lakshmi_dir / "pattern_ledger.db")
        pcon.execute(
            """
            INSERT INTO patterns (
                agent_id, pattern_hash, tool_name, exec_basename, flag_shape, scope_root_class,
                mutates_disk, touches_network, payload_bucket, alpha, beta, n_clean, d_sessions,
                non_promotable, last_lane, last_s_score, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            ("hydrogen-builder", rec["pattern_hash"], "run_command", "git", "status", "repo_workspace", 0, 0, "0", 1.0, 2.0, 0, 0, 0, "amber", 0.5, "2026-12-26T00:00:00+00:00"),
        )
        pcon.commit()
        pcon.close()
        triage = engine.triage_decision("hydrogen-builder", rec["pattern_hash"], "promote", lakshmi_dir=self.lakshmi_dir)
        self.assertFalse(triage["ok"])
        self.assertEqual(triage["error"], "ERR_KARMA_FROZEN")

    def test_navicust_loadout_preflight(self) -> None:
        # Unknown/locked node fails closed
        locked = engine.update_loadout(
            "hydrogen-builder",
            equipped_ap_nodes=["ext.gh_read"],
            lakshmi_dir=self.lakshmi_dir,
        )
        self.assertFalse(locked["ok"])
        self.assertEqual(locked["error"], "ERR_LOCK_SPHERE_REQUIRED: ext.gh_read")

        # Overflow fails closed
        con = sqlite3.connect(self.lakshmi_dir / "agent_sheets.db")
        engine._ensure_agent_row(con, "hydrogen-builder")
        con.execute(
            "UPDATE agent_sheets SET ap_base_max=2, ap_effective_max=2, unlocked_nodes_json=? WHERE agent_id='hydrogen-builder'",
            (json.dumps(["obs.fs_read", "draft.cow_write", "exec.landlock_test"]),),
        )
        con.commit()
        con.close()

        over = engine.update_loadout(
            "hydrogen-builder",
            equipped_ap_nodes=["draft.cow_write", "exec.landlock_test"],
            lakshmi_dir=self.lakshmi_dir,
        )
        self.assertFalse(over["ok"])
        self.assertEqual(over["error"], "ERR_AP_OVERFLOW")

        # Dry-run preflight returns PASS without mutating DB
        con = sqlite3.connect(self.lakshmi_dir / "agent_sheets.db")
        con.execute("UPDATE agent_sheets SET ap_base_max=24, ap_effective_max=24 WHERE agent_id='hydrogen-builder'")
        con.commit()
        con.close()
        dry = engine.update_loadout(
            "hydrogen-builder",
            equipped_ap_nodes=["draft.cow_write", "exec.landlock_test"],
            posture="off_clock",
            dry_run=True,
            lakshmi_dir=self.lakshmi_dir,
        )
        self.assertTrue(dry["ok"])
        self.assertEqual(dry["ap_required"], 3)
        self.assertEqual(dry["effective_max"], 30)
        snap_after_dry = engine.get_snapshot("hydrogen-builder", lakshmi_dir=self.lakshmi_dir)
        self.assertEqual(snap_after_dry["active_agent"]["posture"], "on_clock")

        # Grouping deduplicates identical pattern hashes
        grouped = engine.group_novelty_queue([
            {"agent_id": "hydrogen-builder", "pattern_hash": "abc", "triage_status": "pending", "mutates_disk": False, "n_clean": 0, "d_sessions": 0, "s_score": 0.8},
            {"agent_id": "hydrogen-builder", "pattern_hash": "abc", "triage_status": "pending", "mutates_disk": False, "n_clean": 0, "d_sessions": 0, "s_score": 0.8},
        ])
        self.assertEqual(len(grouped), 1)
        self.assertEqual(grouped[0]["count"], 2)
        self.assertIn("Unseen pattern", grouped[0]["why_surfaced"])

    def test_stdio_mcp_server_sep1865_contracts(self) -> None:
        env = {**os.environ, "WM_LAKSHMI_DIR": str(self.lakshmi_dir)}
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "resources/list", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": server.APP_URI}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "wm_xp_open_cockpit", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "wm_xp_get_snapshot", "arguments": {}}},
        ]
        stdin_payload = "\n".join(json.dumps(r) for r in requests) + "\n"
        proc = subprocess.run(
            [sys.executable, "-u", str(MCP_DIR / "server.py")],
            input=stdin_payload,
            capture_output=True,
            text=True,
            env=env,
            timeout=5,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = [json.loads(ln) for ln in proc.stdout.strip().splitlines() if ln.strip()]
        by_id = {m["id"]: m["result"] for m in lines}

        # 1. Capabilities advertise both tools and resources
        self.assertIn("tools", by_id[1]["capabilities"])
        self.assertIn("resources", by_id[1]["capabilities"])

        # 2. Resource ui://wm-xp-cockpit/app.html with mimeType text/html;profile=mcp-app
        res_list = by_id[2]["resources"]
        self.assertEqual(len(res_list), 1)
        self.assertEqual(res_list[0]["uri"], "ui://wm-xp-cockpit/app.html")
        self.assertEqual(res_list[0]["mimeType"], "text/html;profile=mcp-app")

        read_res = by_id[3]["contents"][0]
        self.assertEqual(read_res["mimeType"], "text/html;profile=mcp-app")
        self.assertIn("<!doctype html>", read_res["text"].lower())
        self.assertIn("ui/initialize", read_res["text"])
        self.assertLess(len(read_res["text"].encode("utf-8")), 1_000_000)

        # 3. Tool metadata contracts (aux_pane, global, app-only)
        tools = {t["name"]: t for t in by_id[4]["tools"]}
        self.assertEqual(tools["wm_xp_status_card"]["_meta"]["ui"]["resourceUri"], server.APP_URI)
        eps = tools["wm_xp_open_cockpit"]["_meta"]["com.google.antigravity/ui"]["entrypoints"]
        self.assertEqual({e["type"] for e in eps}, {"aux_pane", "global"})
        for app_only in ("wm_xp_get_snapshot", "wm_xp_triage_decision", "wm_xp_update_loadout", "wm_xp_mint_key_sphere"):
            self.assertEqual(tools[app_only]["_meta"]["ui"]["visibility"], ["app"])

        # 4. Tool call returns both text content and structuredContent
        self.assertIn("structuredContent", by_id[5])
        self.assertEqual(by_id[6]["structuredContent"]["schema"], "wm-xp-cockpit-snapshot/1.0")

    def test_apotheosis_f7_gate_unlock_and_mint_key_sphere(self) -> None:
        vault = self.lakshmi_dir / "geneseed_vault.jsonl"
        vault.write_text(
            "\n".join([
                json.dumps({"id": "root-1", "parent_id": None, "tier": "Standard"}),
                json.dumps({"id": "child-1", "parent_id": "root-1", "tier": "Heavy"}),
            ]) + "\n",
            encoding="utf-8",
        )

        # Missing / same Maker==Checker blocked (Art. 6) and audited
        bad_art6 = engine.mint_key_sphere(
            "hydrogen-builder",
            ["git.push.branch"],
            "local_repo",
            maker_id="hydrogen-builder",
            checker_id="hydrogen-builder",
            cpr_pointer="deadbeef01234567:pass",
            geneseed_vault_path=vault,
            lakshmi_dir=self.lakshmi_dir,
        )
        self.assertFalse(bad_art6["ok"])
        self.assertEqual(bad_art6["code"], "ERR_APOTHEOSIS_F7_BLOCKED")
        self.assertEqual(bad_art6["apotheosis_f7"]["reason"], "ERR_F7_ART6_MAKER_EQUALS_CHECKER")

        # Cycle in geneseed_vault.jsonl blocked (Art. 7)
        cyclic = self.lakshmi_dir / "geneseed_cyclic.jsonl"
        cyclic.write_text(
            "\n".join([
                json.dumps({"id": "a", "parent_id": "b"}),
                json.dumps({"id": "b", "parent_id": "a"}),
            ]) + "\n",
            encoding="utf-8",
        )
        bad_art7 = engine.unlock_sphere_node(
            "hydrogen-builder",
            "ext.gh_read",
            maker_id="hydrogen-builder",
            checker_id="gemini-helium-low",
            cpr_pointer="deadbeef01234567:pass",
            geneseed_vault_path=cyclic,
            lakshmi_dir=self.lakshmi_dir,
        )
        self.assertFalse(bad_art7["ok"])
        self.assertEqual(bad_art7["apotheosis_f7"]["reason"], "ERR_F7_ART7_LINEAGE_CYCLE")
        self.assertGreaterEqual(bad_art7["apotheosis_f7"]["vault_cycles"], 1)

        # Simulation / dishonest evidence claim blocked (Art. 9)
        bad_sim = engine.mint_key_sphere(
            "hydrogen-builder",
            ["git.push.branch"],
            "local_repo",
            maker_id="hydrogen-builder",
            checker_id="gemini-helium-low",
            cpr_pointer="deadbeef01234567:pass",
            evidence_claims=["tests simulated locally"],
            geneseed_vault_path=vault,
            lakshmi_dir=self.lakshmi_dir,
        )
        self.assertFalse(bad_sim["ok"])
        self.assertEqual(bad_sim["apotheosis_f7"]["reason"], "ERR_F7_ART9_SIMULATION_FORBIDDEN")

        # Invalid CPR pointer format blocked (Art. 9)
        bad_cpr = engine.unlock_sphere_node(
            "hydrogen-builder",
            "ext.gh_read",
            maker_id="hydrogen-builder",
            checker_id="gemini-helium-low",
            cpr_pointer="not-a-16hex-cpr",
            geneseed_vault_path=vault,
            lakshmi_dir=self.lakshmi_dir,
        )
        self.assertFalse(bad_cpr["ok"])
        self.assertEqual(bad_cpr["apotheosis_f7"]["reason"], "ERR_F7_ART9_INVALID_CPR_POINTER")

        # Valid F7 proof passes unlock_sphere_node & mint_key_sphere and persists audit rows
        good_unlock = engine.unlock_sphere_node(
            "hydrogen-builder",
            "ext.gh_read",
            maker_id="hydrogen-builder",
            checker_id="gemini-helium-low",
            cpr_pointer="a1b2c3d4e5f60718:pass",
            lineage_node_id="child-1",
            geneseed_vault_path=vault,
            lakshmi_dir=self.lakshmi_dir,
        )
        self.assertTrue(good_unlock["ok"], good_unlock)
        self.assertIn("ext.gh_read", good_unlock["unlocked_nodes"])
        self.assertEqual(good_unlock["apotheosis_f7"]["verdict"], "PASS")

        good_mint = engine.mint_key_sphere(
            "hydrogen-builder",
            ["git.push.branch"],
            "local_repo",
            maker_id="hydrogen-builder",
            checker_id="gemini-helium-low",
            cpr_pointer="a1b2c3d4e5f60718:pass",
            lineage_node_id="child-1",
            geneseed_vault_path=vault,
            lakshmi_dir=self.lakshmi_dir,
        )
        self.assertTrue(good_mint["ok"], good_mint)
        self.assertEqual(good_mint["apotheosis_f7"]["vault_nodes"], 2)

        # Verify all 6 attempts (4 blocked + 2 passed) are audited in SQLite
        con = sqlite3.connect(self.lakshmi_dir / "agent_sheets.db")
        rows = con.execute("SELECT action, ok, reason FROM apotheosis_gate_audit ORDER BY id ASC").fetchall()
        con.close()
        self.assertEqual(len(rows), 6)
        self.assertEqual([r[1] for r in rows], [0, 0, 0, 0, 1, 1])


if __name__ == "__main__":
    unittest.main()
