#!/usr/bin/env python3
"""Contract and invariant tests for wm-xp-mcp (XP engine, NaviCust, Key Spheres & SEP-1865 MCP server)."""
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


def _seed_lakshmi_dir(base: Path, *, harmony: float = 0.85, regime: str = "optimal") -> None:
    import time

    base.mkdir(parents=True, exist_ok=True)
    grid = {
        "schema": "lakshmi-sphere-grid/1.0",
        "version": "1.0.0",
        "center_node": "obs.fs_read",
        "tiers": [{"tier": 0}, {"tier": 1}, {"tier": 2}, {"tier": 3}, {"tier": 4}],
        "constellations": [{"id": "code_build"}, {"id": "external_ops"}],
        "nodes": [
            {"id": "obs.fs_read", "label": "Read", "constellation": "code_build", "tier": 0, "ap_cost": 0, "x": 400, "y": 300, "edges_from": [], "landlock_physics": "ro"},
            {"id": "draft.cow_write", "label": "CoW Write", "constellation": "code_build", "tier": 1, "ap_cost": 4, "x": 360, "y": 260, "edges_from": ["obs.fs_read"], "landlock_physics": "rw"},
            {"id": "exec.lint_build", "label": "Lint/Build", "constellation": "code_build", "tier": 2, "ap_cost": 6, "x": 310, "y": 210, "edges_from": ["draft.cow_write"], "landlock_physics": "sandbox"},
            {"id": "ops.ext_read", "label": "Ext Read", "constellation": "external_ops", "tier": 3, "ap_cost": 5, "x": 520, "y": 210, "edges_from": ["obs.fs_read"], "landlock_physics": "net_ro"},
        ],
    }
    (base / "sphere_grid_v1.json").write_text(json.dumps(grid), encoding="utf-8")
    (base / "latest.json").write_text(
        json.dumps(
            {
                "written_at": time.time(),
                "snapshot": {
                    "harmony_score": harmony,
                    "dims": {
                        "responsiveness": {"score": 0.9},
                        "stability": {"score": 0.95},
                        "energy": {"score": 0.9},
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    acon = sqlite3.connect(base / "agent_sheets.db")
    acon.execute("PRAGMA journal_mode=WAL;")
    acon.executescript(
        """
        CREATE TABLE agent_sheets (
            agent_id TEXT PRIMARY KEY, schema_version TEXT, peer_tier TEXT,
            level INTEGER, xp_total INTEGER, xp_next_level INTEGER, sphere_tier INTEGER,
            unlocked_nodes_json TEXT, equipped_ap_nodes_json TEXT, posture TEXT,
            ap_base_max INTEGER, ap_lakshmi_multiplier REAL, ap_posture_modifier REAL,
            ap_effective_max INTEGER, ap_used_session INTEGER, host_regime TEXT,
            stats_json TEXT, alignment_json TEXT, streak_json TEXT,
            key_spheres_json TEXT, last_cpr_sha256 TEXT, last_demotion_json TEXT, updated_at TEXT
        );
        CREATE TABLE xp_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, agent_id TEXT, cpr_sha256 TEXT, cpr_schema TEXT,
            maker_id TEXT, checker_id TEXT, domain TEXT, pattern_hash TEXT, xp_delta INTEGER,
            s_novelty REAL, created_at TEXT
        );
        CREATE TABLE key_spheres (
            pass_id TEXT PRIMARY KEY, jti TEXT, issuer_did TEXT, grantee_agent_id TEXT,
            allowed_operations_json TEXT, scope_root TEXT, net_allowlist_json TEXT,
            max_spend_usdc REAL, ttl_s INTEGER, fork_depth INTEGER, status TEXT,
            created_at TEXT, expires_at TEXT, consumed_at TEXT
        );
        CREATE TABLE demotions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, agent_id TEXT, reason TEXT, severity INTEGER,
            prev_tier INTEGER, new_tier INTEGER, frozen_until TEXT, created_at TEXT
        );
        """
    )
    acon.execute(
        "INSERT INTO agent_sheets VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "hydrogen-builder", "lakshmi-agent-sheet/1.1", "local", 5, 1000, 1500, 2,
            '["obs.fs_read","draft.cow_write","exec.lint_build"]', '["obs.fs_read","draft.cow_write"]',
            "on_clock", 10, 1.0, 1.0, 10, 2, regime,
            '{"calibration":0.92,"boundary_respect":1.0}',
            '{"dharma_score":0.98,"karma_debt":0.0,"dharma_blocks_30d":0}',
            '{"clean_verified_runs":12,"distinct_active_days":5,"promotion_frozen_until":null}',
            "[]", None, None, "2026-12-27T00:00:00+00:00",
        ),
    )
    acon.commit()
    acon.close()

    pcon = sqlite3.connect(base / "pattern_ledger.db")
    pcon.execute("PRAGMA journal_mode=WAL;")
    pcon.executescript(
        """
        CREATE TABLE patterns (
            agent_id TEXT, pattern_hash TEXT, tool_name TEXT, exec_basename TEXT,
            flag_shape TEXT, scope_root_class TEXT, mutates_disk INTEGER,
            touches_network INTEGER, payload_bucket TEXT, alpha REAL, beta REAL,
            n_clean INTEGER, d_sessions INTEGER, non_promotable INTEGER,
            last_session_id TEXT, last_lane TEXT, last_s_score REAL, promoted_at TEXT, updated_at TEXT,
            PRIMARY KEY (agent_id, pattern_hash)
        );
        CREATE TABLE shadow_observations (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, agent_id TEXT, session_id TEXT,
            pattern_hash TEXT, tool_name TEXT, exec_basename TEXT, flag_shape TEXT,
            scope_root_class TEXT, mutates_disk INTEGER, touches_network INTEGER,
            payload_bucket TEXT, non_promotable INTEGER, s_score REAL, lane TEXT,
            triage_status TEXT, preview TEXT
        );
        """
    )
    pcon.execute(
        "INSERT INTO patterns VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("hydrogen-builder", "hash-git-status", "run_command", "git", "status", "repo_workspace", 0, 0, "small(<1KB)", 2.0, 2.0, 1, 1, 0, "s1", "amber", 0.45, None, "2026-12-27T00:00:00+00:00"),
    )
    pcon.execute(
        "INSERT INTO patterns VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("hydrogen-builder", "hash-bash-c", "run_command", "bash", "-c", "tmp_scratch", 0, 0, "small(<1KB)", 1.0, 2.0, 0, 1, 1, "s1", "amber", 0.85, None, "2026-12-27T00:00:00+00:00"),
    )
    pcon.execute(
        "INSERT INTO shadow_observations (ts,agent_id,session_id,pattern_hash,tool_name,exec_basename,flag_shape,scope_root_class,mutates_disk,touches_network,payload_bucket,non_promotable,s_score,lane,triage_status,preview) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (1000.0, "hydrogen-builder", "s1", "hash-bash-c", "run_command", "bash", "-c", "tmp_scratch", 0, 0, "small(<1KB)", 1, 0.85, "amber", "pending", "bash -c 'echo hi'"),
    )
    pcon.commit()
    pcon.close()


class XpCockpitTests(unittest.TestCase):
    def test_maker_equals_checker_zero_xp_and_replay_protection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            _seed_lakshmi_dir(base)

            self_check = engine.ingest_verified_cpr(
                "hydrogen-builder", "sha-self", "continuity-receipt/0.7",
                maker_id="hydrogen-builder", checker_id="hydrogen-builder",
                domain="sandboxed_exec", pattern_hash="hash-git-status", lakshmi_dir=base,
            )
            self.assertFalse(self_check["ok"])
            self.assertEqual(self_check["xp_delta"], 0)
            self.assertEqual(self_check["reason"], "maker_equals_checker")

            ok = engine.ingest_verified_cpr(
                "hydrogen-builder", "sha-1", "continuity-receipt/0.7",
                maker_id="hydrogen-builder", checker_id="fresh-verifier",
                domain="sandboxed_exec", pattern_hash="hash-git-status", s_novelty=0.8, lakshmi_dir=base,
            )
            self.assertTrue(ok["ok"])
            self.assertGreater(ok["xp_delta"], 10)

            replay = engine.ingest_verified_cpr(
                "hydrogen-builder", "sha-1", "continuity-receipt/0.7",
                maker_id="hydrogen-builder", checker_id="fresh-verifier",
                domain="sandboxed_exec", pattern_hash="hash-git-status", lakshmi_dir=base,
            )
            self.assertFalse(replay["ok"])
            self.assertEqual(replay["xp_delta"], 0)
            self.assertEqual(replay["reason"], "replay_cpr")

    def test_anti_rubber_stamp_and_asymmetric_demotion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            _seed_lakshmi_dir(base)

            # Dynamic sink cannot be promoted
            blocked = engine.triage_decision("hydrogen-builder", "hash-bash-c", "promote", lakshmi_dir=base)
            self.assertFalse(blocked["ok"])
            self.assertEqual(blocked["code"], "ERR_NON_PROMOTABLE")

            # Promotable pattern increments alpha/n_clean; deny spikes beta by +5
            prom = engine.triage_decision("hydrogen-builder", "hash-git-status", "promote", lakshmi_dir=base)
            self.assertTrue(prom["ok"])
            self.assertEqual(prom["alpha"], 3.0)
            self.assertEqual(prom["n_clean"], 2)

            denied = engine.triage_decision("hydrogen-builder", "hash-git-status", "deny", lakshmi_dir=base)
            self.assertTrue(denied["ok"])
            self.assertEqual(denied["beta"], 7.0)

            # Mint Key Sphere draft, then trigger asymmetric demotion
            ks = engine.mint_key_sphere_draft("hydrogen-builder", ["git.push"], "repo_workspace", lakshmi_dir=base)
            self.assertTrue(ks["ok"])
            self.assertEqual(ks["status"], "draft_pending_hardware_sig")

            dem = engine.apply_asymmetric_demotion("hydrogen-builder", "secret_preflight_violation", severity=1, lakshmi_dir=base)
            self.assertTrue(dem["ok"])
            self.assertEqual(dem["prev_tier"], 2)
            self.assertEqual(dem["new_tier"], 1)

            snap = engine.get_snapshot("hydrogen-builder", lakshmi_dir=base)
            ag = snap["active_agent"]
            self.assertEqual(ag["sphere_tier"], 1)
            self.assertEqual(ag["streak"]["clean_verified_runs"], 0)
            self.assertEqual(ag["alignment"]["karma_debt"], 1.0)
            self.assertIsNotNone(ag["streak"]["promotion_frozen_until"])
            self.assertEqual(snap["key_spheres"][0]["status"], "revoked")

            # Promotion frozen after demotion
            frozen_prom = engine.triage_decision("hydrogen-builder", "hash-git-status", "promote", lakshmi_dir=base)
            self.assertFalse(frozen_prom["ok"])
            self.assertEqual(frozen_prom["code"], "ERR_KARMA_FROZEN")

    def test_navicust_preflight_and_wildcard_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            _seed_lakshmi_dir(base, harmony=0.55, regime="conserve")  # ap_multiplier=0.6 -> eff_max=6

            over = engine.update_loadout("hydrogen-builder", equipped_ap_nodes=["draft.cow_write", "exec.lint_build"], lakshmi_dir=base)
            self.assertFalse(over["ok"])
            self.assertEqual(over["code"], "ERR_AP_OVERFLOW")

            lock = engine.navicust_preflight("hydrogen-builder", ["ops.ext_read"], "on_clock", lakshmi_dir=base)
            self.assertFalse(lock["ok"])
            self.assertEqual(lock["code"], "ERR_LOCK_SPHERE_REQUIRED")

            wc = engine.mint_key_sphere_draft("hydrogen-builder", ["git.*"], "repo_workspace", lakshmi_dir=base)
            self.assertFalse(wc["ok"])
            self.assertEqual(wc["code"], "ERR_WILDCARD_OP")

    def test_mcp_resource_and_tool_contracts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            _seed_lakshmi_dir(base)

            init = server.handle_rpc_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            assert init is not None
            self.assertIn("tools", init["result"]["capabilities"])
            self.assertIn("resources", init["result"]["capabilities"])

            rlist = server.handle_rpc_request({"jsonrpc": "2.0", "id": 2, "method": "resources/list"})
            assert rlist is not None
            res_entry = rlist["result"]["resources"][0]
            self.assertEqual(res_entry["uri"], "ui://wm-xp-cockpit/app.html")
            self.assertEqual(res_entry["mimeType"], "text/html;profile=mcp-app")

            rread = server.handle_rpc_request({"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": "ui://wm-xp-cockpit/app.html"}})
            assert rread is not None
            html = rread["result"]["contents"][0]["text"]
            self.assertIn("ui/initialize", html)
            self.assertLess(len(html.encode("utf-8")), 15360)

            tlist = server.handle_rpc_request({"jsonrpc": "2.0", "id": 4, "method": "tools/list"})
            assert tlist is not None
            tools = {t["name"]: t for t in tlist["result"]["tools"]}
            self.assertEqual(len(tools), 6)
            self.assertEqual(tools["wm_xp_status_card"]["_meta"]["ui"]["resourceUri"], "ui://wm-xp-cockpit/app.html")
            eps = tools["wm_xp_open_cockpit"]["_meta"]["com.google.antigravity/ui"]["entrypoints"]
            self.assertEqual({e["type"] for e in eps}, {"aux_pane", "global"})
            for app_only in ("wm_xp_get_snapshot", "wm_xp_triage_decision", "wm_xp_update_loadout", "wm_xp_mint_key_sphere"):
                self.assertEqual(tools[app_only]["_meta"]["ui"]["visibility"], ["app"])

            # Stdio subprocess smoke test
            env = {**os.environ, "WM_LAKSHMI_DIR": str(base)}
            reqs = "\n".join([
                json.dumps({"jsonrpc": "2.0", "id": 10, "method": "initialize", "params": {}}),
                json.dumps({"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "wm_xp_status_card", "arguments": {}}}),
            ]) + "\n"
            proc = subprocess.run(
                [sys.executable, str(MCP_DIR / "server.py")],
                input=reqs, capture_output=True, text=True, env=env, timeout=5, check=True,
            )
            lines = [json.loads(ln) for ln in proc.stdout.strip().splitlines() if ln.strip()]
            self.assertEqual(len(lines), 2)
            self.assertEqual(lines[1]["result"]["structuredContent"]["active_agent"]["agent_id"], "hydrogen-builder")


if __name__ == "__main__":
    unittest.main()
