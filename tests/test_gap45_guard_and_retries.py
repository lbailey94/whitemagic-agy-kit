#!/usr/bin/env python3
"""Tests for Gap 4 (Mid-Turn Lakshmi Neon Burst Guard) & Gap 5 (call_mcp_tool Precondition Guard + apply_edits diagnostics)."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
PLUGIN_GUARD = KIT / "plugin" / "hooks" / "pre_tool_guard.py"
GLOBAL_GUARD = Path.home() / ".gemini" / "config" / "plugins" / "whitemagic-agy-kit" / "hooks" / "pre_tool_guard.py"
TURBO_BIN = KIT / "tools" / "wm-turbo-mcp" / "target" / "release" / "wm-turbo-mcp"
AUDIT_MD = Path("/home/lucas/SharedWorkspace/HANDOFFS_2026-12-03/FLEET_TOKEN_AUDIT_POST_PHASE5_2026-12-03.md")

VALID_AGY_PRETOOL_KEYS = {"decision", "reason", "overwrite", "permissionOverrides"}


def _run_guard(payload: dict, env: dict[str, str], extra_args: list[str] | None = None) -> dict:
    cmd = [sys.executable, "-S", "-B", str(PLUGIN_GUARD), *(extra_args or [])]
    proc = subprocess.run(
        cmd,
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=5,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def _base_env(root: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    for k in (
        "WM_AGY_BENCH_VANILLA",
        "WM_MCP_PRECOND_GUARD_OFF",
        "WM_ALLOW_COLAB_LEASE_COLLISION",
        "WM_SWARM_ALLOWED_PATHS",
    ):
        env.pop(k, None)
    env["WM_HOOK_STATE_DIR"] = str(root / "hookstate")
    env["WM_HANDOFF_CACHE_DIR"] = str(root / "hcache")
    env["WM_LAKSHMI_DIR"] = str(root / "lakshmi")
    env["WM_SIM_LEDGER"] = str(root / "sim_ledger.jsonl")
    env["WM_TEST_MODE"] = "1"
    env["WM_SQUEEZE_NO_STATS"] = "1"
    if extra:
        env.update(extra)
    return env


def _write_vitals(root: Path, cid: str, model: str, ctx_tok: int, regime: str = "conserving") -> None:
    hcache = root / "hcache"
    hcache.mkdir(parents=True, exist_ok=True)
    san = "".join(c for c in cid if c.isascii() and (c.isalnum() or c in "_-"))[:20]
    (hcache / f"vitals_{san}.json").write_text(
        json.dumps(
            {
                "schema": "lakshmi-vitals/1.0",
                "ts_epoch": int(time.time()),
                "conv_id": cid,
                "model": model,
                "ctx_tok": ctx_tok,
                "regime": regime,
            }
        ),
        encoding="utf-8",
    )


def _create_lease_db(db_path: Path, leases: list[tuple[str, str, str, str, str]]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    con.execute(
        "CREATE TABLE leases ("
        "resource TEXT PRIMARY KEY, owner_cid TEXT NOT NULL, owner_alias TEXT NOT NULL, "
        "intent TEXT NOT NULL DEFAULT '', acquired_at TEXT NOT NULL, expires_at TEXT NOT NULL)"
    )
    for row in leases:
        con.execute("INSERT INTO leases VALUES (?,?,?,?,?,?)", row)
    con.commit()
    con.close()


class Gap4And5Tests(unittest.TestCase):
    def test_pre_tool_guard_synced_between_global_and_repo(self) -> None:
        if GLOBAL_GUARD.is_file():
            self.assertEqual(PLUGIN_GUARD.read_bytes(), GLOBAL_GUARD.read_bytes())

    def test_gap4_neon_100k_warn_and_120k_escalate_protojson_clean(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gap4-neon-") as tmp:
            root = Path(tmp)
            cid = "neon-conv-1234567890"
            env = _base_env(root)

            # 120k on gemini-4-neon-high -> 1-line delegation/rollover nudge in valid AGY protojson
            _write_vitals(root, cid, "gemini-4-neon-high", 120_000, regime="conserving")
            out1 = _run_guard(
                {"conversationId": cid, "stepIdx": 4, "toolCall": {"name": "some_tool", "args": {}}},
                env,
            )
            self.assertEqual(out1.get("decision"), "allow")
            self.assertTrue(set(out1.keys()) <= VALID_AGY_PRETOOL_KEYS, out1)
            self.assertIn("Lakshmi Neon Burst Guard - 120k", out1.get("reason", ""))
            self.assertIn("gemini-helium-medium", out1.get("reason", ""))
            self.assertIn("self-rollover", out1.get("reason", ""))

            # Debounced on immediate next call at same tier
            out2 = _run_guard(
                {"conversationId": cid, "stepIdx": 5, "toolCall": {"name": "some_tool", "args": {}}},
                env,
            )
            self.assertEqual(out2, {"decision": "allow"})

            # Crossing >=135k immediately escalates (tier change bypasses debounce)
            _write_vitals(root, cid, "gemini-4-neon-high", 138_000, regime="stressed")
            out3 = _run_guard(
                {"conversationId": cid, "stepIdx": 6, "toolCall": {"name": "some_tool", "args": {}}},
                env,
            )
            self.assertEqual(out3.get("decision"), "allow")
            self.assertTrue(set(out3.keys()) <= VALID_AGY_PRETOOL_KEYS, out3)
            self.assertIn("ESCALATE 138k", out3.get("reason", ""))

            # Non-Neon model below 115k stays quiet; at 150k emits rollover nudge (not Neon Burst Guard)
            cid_hyd = "hydrogen-conv-123456"
            _write_vitals(root, cid_hyd, "gemini-4-hydrogen-high", 100_000, regime="nominal")
            out_hyd_low = _run_guard(
                {"conversationId": cid_hyd, "stepIdx": 2, "toolCall": {"name": "some_tool", "args": {}}},
                env,
            )
            self.assertEqual(out_hyd_low, {"decision": "allow"})

            _write_vitals(root, cid_hyd, "gemini-4-hydrogen-high", 150_000, regime="nominal")
            out_hyd = _run_guard(
                {"conversationId": cid_hyd, "stepIdx": 3, "toolCall": {"name": "some_tool", "args": {}}},
                env,
            )
            self.assertEqual(out_hyd.get("decision"), "allow")
            self.assertIn("[Lakshmi Rollover Nudge | conserving 150k]", out_hyd.get("reason", ""))
            self.assertNotIn("Lakshmi Neon Burst Guard", out_hyd.get("reason", ""))

    def test_gap4_codex_host_uses_hook_specific_additional_context(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gap4-codex-") as tmp:
            root = Path(tmp)
            cid = "codex-neon-12345"
            _write_vitals(root, cid, "gemini-4-neon-high", 122_000, regime="conserving")
            out = _run_guard(
                {"conversationId": cid, "tool_name": "Read", "tool_input": {"path": "/tmp/x"}},
                _base_env(root),
                extra_args=["--host", "codex"],
            )
            hso = out.get("hookSpecificOutput") or {}
            self.assertEqual(hso.get("hookEventName"), "PreToolUse")
            self.assertEqual(hso.get("permissionDecision"), "allow")
            self.assertIn("Lakshmi Neon Burst Guard - 122k", hso.get("additionalContext", ""))
            self.assertNotIn("additionalContext", out)

    def test_gap5a_call_mcp_tool_shape_and_colab_lease_guard(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gap5a-mcp-") as tmp:
            root = Path(tmp)
            db = root / "sangha" / "ide_chat.db"
            _create_lease_db(
                db,
                [
                    (
                        "colab:clmc428",
                        "36dfd82f-3bf5-49e0-b51f-f50315c8a10c",
                        "valkyrie-m4-leg4c",
                        "Leg 4C live",
                        "2026-12-03T18:00:00Z",
                        "2099-01-01T00:00:00Z",
                    )
                ],
            )
            env = _base_env(root, {"WM_SANGHA_DB": str(db)})

            # 1. Missing ServerName / ToolName -> deny
            d_missing = _run_guard(
                {"conversationId": "other-tab", "toolCall": {"name": "call_mcp_tool", "args": {"Arguments": "{}"}}},
                env,
            )
            self.assertEqual(d_missing.get("decision"), "deny")
            self.assertIn("MCP Precondition Guard", d_missing.get("reason", ""))

            # 2. Malformed Arguments JSON -> deny
            d_bad_args = _run_guard(
                {
                    "conversationId": "other-tab",
                    "toolCall": {
                        "name": "call_mcp_tool",
                        "args": {"ServerName": "colab", "ToolName": "list_runtimes", "Arguments": "{bad-json"},
                    },
                },
                env,
            )
            self.assertEqual(d_bad_args.get("decision"), "deny")
            self.assertIn("Malformed `Arguments`", d_bad_args.get("reason", ""))

            # 3. colab/create_runtime while leased by sibling (even with JSON-quoted ServerName/ToolName) -> deny
            d_leased = _run_guard(
                {
                    "conversationId": "other-tab-1111",
                    "toolCall": {
                        "name": "call_mcp_tool",
                        "args": {
                            "ServerName": '"colab"',
                            "ToolName": '"create_runtime"',
                            "Arguments": json.dumps({"runtime": {"runtimeSpec": {"accelerator": "L4"}}}),
                        },
                    },
                },
                env,
            )
            self.assertEqual(d_leased.get("decision"), "deny")
            self.assertIn("colab:clmc428", d_leased.get("reason", ""))
            self.assertIn("36dfd82f", d_leased.get("reason", ""))
            self.assertIn("lease:released:colab:clmc428", d_leased.get("reason", ""))

            # 4. colab/list_runtimes (read-only) -> allow with advisory reason
            d_ro = _run_guard(
                {
                    "conversationId": "other-tab-1111",
                    "toolCall": {
                        "name": "call_mcp_tool",
                        "args": {"ServerName": "colab", "ToolName": "list_runtimes", "Arguments": "{}"},
                    },
                },
                env,
            )
            self.assertEqual(d_ro.get("decision"), "allow")
            self.assertIn("MCP Precondition Advisory", d_ro.get("reason", ""))

            # 5. Lease owner calling colab/create_runtime -> allow
            d_owner = _run_guard(
                {
                    "conversationId": "36dfd82f-3bf5-49e0-b51f-f50315c8a10c",
                    "toolCall": {
                        "name": "call_mcp_tool",
                        "args": {
                            "ServerName": "colab",
                            "ToolName": "create_runtime",
                            "Arguments": {"runtime": {"runtimeSpec": {"accelerator": "L4"}}},
                        },
                    },
                },
                env,
            )
            self.assertEqual(d_owner.get("decision"), "allow")

            # 6. No active lease, but create_runtime missing runtime.runtimeSpec -> deny with hint
            db_empty = root / "sangha" / "empty.db"
            _create_lease_db(db_empty, [])
            env_empty = _base_env(root, {"WM_SANGHA_DB": str(db_empty)})
            d_spec = _run_guard(
                {
                    "conversationId": "other-tab-1111",
                    "toolCall": {
                        "name": "call_mcp_tool",
                        "args": {"ServerName": "colab", "ToolName": "create_runtime", "Arguments": "{}"},
                    },
                },
                env_empty,
            )
            self.assertEqual(d_spec.get("decision"), "deny")
            self.assertIn("runtimeSpec", d_spec.get("reason", ""))

    def test_gap5b_wm_turbo_mcp_apply_edits_diagnostics_and_range_fallback(self) -> None:
        self.assertTrue(TURBO_BIN.is_file(), f"missing built binary: {TURBO_BIN}")
        with tempfile.TemporaryDirectory(prefix="gap5b-turbo-") as tmp:
            td = Path(tmp)
            target_file = td / "sample.rs"
            target_file.write_text(
                "\n".join(
                    [
                        "use std::io::Read;",
                        "fn first() {",
                        "    let x = 1;",
                        "    let y = 2;",
                        "}",
                        "fn second() {",
                        "        let x = 1;",
                        "        let y = 2;",
                        "}",
                        "fn target_block() {",
                        "    let alpha = compute_value();",
                        "    let beta = actual_drift_here();",
                        "    let gamma = 3;",
                        "}",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            reqs = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "apply_edits",
                        "arguments": {
                            "cwd": str(td),
                            "edits": [
                                {
                                    "path": "sample.rs",
                                    "hunks": [
                                        {
                                            "target": "let x = 1;\nlet y = 2;",
                                            "replacement": "let x = 10;\nlet y = 20;",
                                            "startLine": 6,
                                            "endLine": 9,
                                        }
                                    ],
                                }
                            ],
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "apply_edits",
                        "arguments": {
                            "cwd": str(td),
                            "edits": [
                                {
                                    "path": "sample.rs",
                                    "hunks": [
                                        {
                                            "target": "use std::io::Read;\nfn target_block() {\n    let alpha = compute_value();\n    let beta = wrong_call();\n    let gamma = 3;\n}",
                                            "replacement": "fn target_block() {}",
                                        }
                                    ],
                                }
                            ],
                        },
                    },
                },
            ]
            proc = subprocess.run(
                [str(TURBO_BIN)],
                input="\n".join(json.dumps(r) for r in reqs) + "\n",
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            resps = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
            self.assertEqual(len(resps), 3)

            r_ok = resps[1]["result"]
            self.assertFalse(r_ok.get("isError"), r_ok)
            self.assertIn("whitespace normalized at L7", r_ok["content"][0]["text"])

            r_err = resps[2]["result"]
            self.assertTrue(r_err.get("isError"), r_err)
            err_txt = r_err["content"][0]["text"]
            self.assertIn("Reason:", err_txt)
            self.assertIn("Closest match L", err_txt)
            self.assertIn("actual_drift_here", err_txt)
            snippet_lines = [ln for ln in err_txt.splitlines() if ln.startswith("    ") and ": " in ln]
            self.assertGreaterEqual(len(snippet_lines), 1)
            self.assertLessEqual(len(snippet_lines), 5)

    def test_gap5c_fleet_audit_report_present(self) -> None:
        self.assertTrue(AUDIT_MD.is_file(), f"missing audit report: {AUDIT_MD}")
        txt = AUDIT_MD.read_text(encoding="utf-8")
        self.assertIn("## 1. Headline Metrics", txt)
        self.assertIn("## 3. Crystal Waterfall Pours Today", txt)


if __name__ == "__main__":
    unittest.main()
