#!/usr/bin/env python3
"""Tests for bin/wm-compress-audit (read-only audit) and pre_tool_guard.py read-only whitemagic MCP guard."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
AUDIT_BIN = KIT / "bin" / "wm-compress-audit"
PLUGIN_GUARD = KIT / "plugin" / "hooks" / "pre_tool_guard.py"


def _run_guard(payload: dict, env: dict[str, str]) -> dict:
    proc = subprocess.run(
        [sys.executable, "-S", "-B", str(PLUGIN_GUARD)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=5,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def _base_guard_env(root: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    for k in (
        "WM_AGY_BENCH_VANILLA",
        "WM_MCP_PRECOND_GUARD_OFF",
        "WM_ALLOW_RO_MCP_MUTATION",
        "WM_READ_ONLY",
        "WM_MCP_CONFIG_PATH",
        "WM_ALLOW_COLAB_LEASE_COLLISION",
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


class CompressAuditAndFrictionTests(unittest.TestCase):
    def test_compress_audit_json_and_markdown_strictly_readonly(self) -> None:
        self.assertTrue(AUDIT_BIN.is_file(), f"missing {AUDIT_BIN}")
        self.assertTrue(os.access(AUDIT_BIN, os.X_OK), f"{AUDIT_BIN} must be executable")

        with tempfile.TemporaryDirectory(prefix="wm-compress-audit-") as tmp:
            root = Path(tmp)
            home = root / "home"
            repos_dir = root / "repos"
            repo = repos_dir / "whitemagic-agy-kit"

            # Synthetic ~/.gemini & ~/GEMINI.md
            (home / ".gemini" / "config" / "plugins" / "demo-plugin" / "rules").mkdir(parents=True)
            (home / ".gemini" / "config" / "plugins" / "demo-plugin" / "skills" / "big-skill").mkdir(parents=True)
            (home / ".gemini" / "GEMINI.md").write_text("global gemini rules\n", encoding="utf-8")
            (home / "GEMINI.md").write_text("user gemini rules\n", encoding="utf-8")
            (home / ".gemini" / "config" / "plugins" / "demo-plugin" / "rules" / "AGENTS.md").write_text(
                "# Rule\n", encoding="utf-8"
            )
            (home / ".gemini" / "config" / "plugins" / "demo-plugin" / "skills" / "big-skill" / "SKILL.md").write_text(
                "---\nname: big-skill\ndescription: " + ("x" * 280) + "\n---\nBody\n",
                encoding="utf-8",
            )

            # Synthetic MCP configs & cached tool schemas
            (home / ".gemini" / "config" / "mcp_config.json").write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "whitemagic": {
                                "command": "wm",
                                "args": ["--readonly"],
                                "tools": {"session_continuity": {"eager": True}},
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            mcp_wm = home / ".gemini" / "antigravity" / "mcp" / "whitemagic"
            mcp_wm.mkdir(parents=True)
            (mcp_wm / "session_continuity.json").write_text('{"name":"session_continuity"}', encoding="utf-8")
            (mcp_wm / "memory_recall.json").write_text('{"name":"memory_recall","desc":"lazy"}', encoding="utf-8")

            # Synthetic repo with rules, skills, target/, and stale .git/worktrees
            (repo / "plugin" / "rules").mkdir(parents=True)
            (repo / "plugin" / "rules" / "AGENTS.md").write_text("# Repo Rule\n", encoding="utf-8")
            (repo / "plugin" / "skills" / "ok-skill").mkdir(parents=True)
            (repo / "plugin" / "skills" / "ok-skill" / "SKILL.md").write_text(
                "---\nname: ok-skill\ndescription: Compact skill.\n---\n", encoding="utf-8"
            )
            (repo / "plugin" / "skills" / "oversized-skill").mkdir(parents=True)
            (repo / "plugin" / "skills" / "oversized-skill" / "SKILL.md").write_text(
                "---\nname: oversized-skill\ndescription: >-\n  " + ("y " * 140) + "\n---\n",
                encoding="utf-8",
            )
            (repo / "tools" / "crate" / "target").mkdir(parents=True)
            (repo / "tools" / "crate" / "target" / "artifact.bin").write_bytes(b"0" * 4096)
            stale_wt = repo / ".git" / "worktrees" / "wt-gone"
            stale_wt.mkdir(parents=True)
            (stale_wt / "gitdir").write_text(str(root / "nonexistent-wt" / ".git"), encoding="utf-8")

            # Synthetic Dream Digest telemetry
            wm_share = home / ".local" / "share" / "whitemagic"
            wm_share.mkdir(parents=True)
            now_iso = datetime.now(timezone.utc).isoformat()
            (wm_share / "sim_ledger.jsonl").write_text(
                json.dumps(
                    {
                        "event": "tool_failure",
                        "ts": now_iso,
                        "tool": "mcp_whitemagic-agy-kit_fast_run_checks",
                        "error": "MCP tool call timed out after 3m0s",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            (wm_share / "agy_telemetry.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps({"ts_epoch": time.time(), "last_hit_pct": 95.0, "spills": 1, "compactions": 0}),
                        json.dumps({"event": "tool_spill", "ts_epoch": time.time(), "kind": "large_write_file"}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            before_files = sorted(str(p.relative_to(root)) for p in root.rglob("*"))

            env = os.environ.copy()
            env["HOME"] = str(home)
            env.pop("WM_SIM_LEDGER", None)
            env.pop("WM_AGY_TELEMETRY", None)

            res_json = subprocess.run(
                [
                    sys.executable,
                    str(AUDIT_BIN),
                    "--json",
                    "--repos-dir",
                    str(repos_dir),
                    "--repo",
                    str(repo),
                    "--back-burner-dir",
                    str(root / "missing-back-burner"),
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=10,
                check=False,
            )
            self.assertEqual(res_json.returncode, 0, res_json.stderr)
            data = json.loads(res_json.stdout)

            self.assertEqual(data["schema"], "wm-compress-audit/1.0")
            self.assertTrue(data["read_only"])
            self.assertEqual(data["turn0_tax"]["mcp"]["eager_tools"], 1)
            self.assertEqual(data["turn0_tax"]["mcp"]["lazy_tools"], 1)
            self.assertEqual(data["inventory"]["oversized_skills_gt250_chars"]["repo_count"], 1)
            self.assertEqual(data["inventory"]["oversized_skills_gt250_chars"]["installed_plugins_count"], 1)
            self.assertEqual(data["disk_and_worktrees"]["target_dirs_count"], 1)
            self.assertGreaterEqual(data["disk_and_worktrees"]["target_total_bytes"], 4096)
            self.assertEqual(data["disk_and_worktrees"]["stale_worktrees_count"], 1)
            self.assertTrue(data["disk_and_worktrees"]["confirmation_required"])
            self.assertEqual(data["dream_friction"]["total_tool_failures"], 1)
            self.assertEqual(data["dream_friction"]["telemetry"]["spill_events"], 1)

            res_md = subprocess.run(
                [
                    sys.executable,
                    str(AUDIT_BIN),
                    "--markdown",
                    "--repos-dir",
                    str(repos_dir),
                    "--repo",
                    str(repo),
                    "--back-burner-dir",
                    str(root / "missing-back-burner"),
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=10,
                check=False,
            )
            self.assertEqual(res_md.returncode, 0, res_md.stderr)
            self.assertIn("## 1. Turn-0 Context Tax", res_md.stdout)
            self.assertIn("## 2. Inventory & Zombies", res_md.stdout)
            self.assertIn("## 3. Reclaimable Disk Space", res_md.stdout)
            self.assertIn("STOP AT 99%", res_md.stdout)
            self.assertIn("## 4. Dream Digest Friction Summary", res_md.stdout)

            # Verify strictly read-only: zero filesystem side effects in fixture tree
            after_files = sorted(str(p.relative_to(root)) for p in root.rglob("*"))
            self.assertEqual(before_files, after_files)
            self.assertTrue((repo / "tools" / "crate" / "target" / "artifact.bin").is_file())
            self.assertTrue(stale_wt.is_dir())

    def test_pre_tool_guard_blocks_readonly_whitemagic_mutations_and_allows_writable_or_override(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wm-ro-guard-") as tmp:
            root = Path(tmp)
            cfg_ro = root / "mcp_ro.json"
            cfg_ro.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "whitemagic": {
                                "command": "/home/lucas/.local/bin/wm",
                                "args": ["--store", "/tmp/wm", "serve", "--read-only"],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            cfg_rw = root / "mcp_rw.json"
            cfg_rw.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "whitemagic": {
                                "command": "/home/lucas/.local/bin/wm",
                                "args": ["--store", "/tmp/wm", "serve"],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )

            ro_env = _base_guard_env(root, {"WM_MCP_CONFIG_PATH": str(cfg_ro)})
            for mut_tool in ("session_checkpoint", "memory_remember", "session_record", "galaxy_fork", "mesh_sync"):
                out = _run_guard(
                    {
                        "conversationId": "conv-ro-test",
                        "toolCall": {
                            "name": "call_mcp_tool",
                            "args": {
                                "ServerName": "whitemagic",
                                "ToolName": mut_tool,
                                "Arguments": {"session_id": "s1", "summary": "ok"},
                            },
                        },
                    },
                    ro_env,
                )
                self.assertEqual(out.get("decision"), "deny", f"{mut_tool} should be denied in RO mode: {out}")
                self.assertIn("read-only mode", out.get("reason", ""))
                self.assertIn("wm3", out.get("reason", ""))
                self.assertIn("wm-handoff --flush-wm3", out.get("reason", ""))

            # Read-only whitemagic tool stays allowed
            ro_read = _run_guard(
                {
                    "conversationId": "conv-ro-test",
                    "toolCall": {
                        "name": "call_mcp_tool",
                        "args": {"ServerName": "whitemagic", "ToolName": "memory_recall", "Arguments": {"query": "x"}},
                    },
                },
                ro_env,
            )
            self.assertEqual(ro_read.get("decision"), "allow")

            # Writable config allows session_checkpoint
            rw_env = _base_guard_env(root, {"WM_MCP_CONFIG_PATH": str(cfg_rw)})
            rw_out = _run_guard(
                {
                    "conversationId": "conv-rw-test",
                    "toolCall": {
                        "name": "call_mcp_tool",
                        "args": {
                            "ServerName": "whitemagic",
                            "ToolName": "session_checkpoint",
                            "Arguments": {"session_id": "s1", "summary": "ok"},
                        },
                    },
                },
                rw_env,
            )
            self.assertEqual(rw_out.get("decision"), "allow")

            # Explicit override allows mutation even when config is --read-only
            ovr_env = _base_guard_env(
                root, {"WM_MCP_CONFIG_PATH": str(cfg_ro), "WM_ALLOW_RO_MCP_MUTATION": "1"}
            )
            ovr_out = _run_guard(
                {
                    "conversationId": "conv-ovr-test",
                    "toolCall": {
                        "name": "call_mcp_tool",
                        "args": {
                            "ServerName": "whitemagic",
                            "ToolName": "session_checkpoint",
                            "Arguments": {"session_id": "s1", "summary": "ok"},
                        },
                    },
                },
                ovr_env,
            )
            self.assertEqual(ovr_out.get("decision"), "allow")

            # Global MCP precondition guard off also allows
            off_env = _base_guard_env(
                root, {"WM_MCP_CONFIG_PATH": str(cfg_ro), "WM_MCP_PRECOND_GUARD_OFF": "1"}
            )
            off_out = _run_guard(
                {
                    "conversationId": "conv-off-test",
                    "toolCall": {
                        "name": "call_mcp_tool",
                        "args": {
                            "ServerName": "whitemagic",
                            "ToolName": "session_checkpoint",
                            "Arguments": {"session_id": "s1", "summary": "ok"},
                        },
                    },
                },
                off_env,
            )
            self.assertEqual(off_out.get("decision"), "allow")


if __name__ == "__main__":
    unittest.main()
