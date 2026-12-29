#!/usr/bin/env python3
"""Targeted tests for Loop L2 Sub-15ms SIM Failure Pre-Warning & Rank #7a Portable GAS Path-Fencing."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
PLUGIN_GUARD = KIT / "plugin" / "hooks" / "pre_tool_guard.py"
VALID_AGY_PRETOOL_KEYS = {"decision", "reason", "overwrite", "permissionOverrides"}


def _base_env(root: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    for k in (
        "WM_AGY_BENCH_VANILLA",
        "WM_SWARM_ALLOWED_PATHS",
        "WM_SWARM_LANE",
        "WM_SIM_LEDGER",
        "WM_SIM_PREWARN_OFF",
        "WM_SIM_PREWARN_BUDGET_MS",
        "WM_TRICAMERAL_AMBIENT_OFF",
        "WM_HUGINN_KEKKAI_OFF",
        "WM_MUNINN_SIM_AUDIT_OFF",
    ):
        env.pop(k, None)
    env["WM_TEST_MODE"] = "1"
    env["WM_XP_SHADOW_OFF"] = "1"
    env["WM_HOOK_STATE_DIR"] = str(root / "hookstate")
    env["WM_HANDOFF_CACHE_DIR"] = str(root / "hcache")
    env["WM_TRICAMERAL_AMBIENT_OFF"] = "1"
    env["WM_SQUEEZE_NO_STATS"] = "1"
    env["WM_SIM_LEDGER"] = str(root / "sim_ledger.jsonl")
    if extra:
        env.update(extra)
    return env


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


def _load_guard_module():
    spec = importlib.util.spec_from_file_location("_test_pre_tool_guard", str(PLUGIN_GUARD))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class SimPrewarnTests(unittest.TestCase):
    def test_edit_and_apply_edits_repeat_failure_inline_warn(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sim-l2-edit-") as tmp:
            root = Path(tmp)
            ledger = root / "sim_ledger.jsonl"
            rows = [
                {
                    "event": "tool_failure",
                    "ts": "2026-12-15T01:00:00+00:00",
                    "tool": "edit_file",
                    "cmd_preview": "edit_file: src/billing/tax_calc.py",
                    "error": "target content not found in the file",
                },
                {
                    "event": "tool_failure",
                    "ts": "2026-12-15T01:05:00+00:00",
                    "tool": "mcp_whitemagic-agy-kit_fast_apply_edits",
                    "cmd_preview": "apply_edits: src/billing/tax_calc.py",
                    "error": "Atomic edit aborted: hunk #1 diverged at L42",
                },
                {
                    "event": "experiment",
                    "status": "kept",
                    "domain": "clean_domain",
                    "target": "src/clean.py",
                    "observed_outcome": "100% pass",
                },
            ]
            ledger.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            env = _base_env(root)

            out_edit = _run_guard(
                {
                    "conversationId": "sim-edit-1",
                    "toolCall": {
                        "name": "edit_file",
                        "args": {"Path": "src/billing/tax_calc.py", "Replacement": "x = 1\n"},
                    },
                },
                env,
            )
            self.assertEqual(out_edit.get("decision"), "allow")
            self.assertTrue(set(out_edit.keys()) <= VALID_AGY_PRETOOL_KEYS, out_edit)
            self.assertIn("[SIM L2 Pre-Warn]", out_edit.get("reason", ""))
            self.assertIn("2x", out_edit.get("reason", ""))
            self.assertIn("tax_calc.py", out_edit.get("reason", ""))

            # Cache hit on apply_edits (both bare apply_edits and fast_apply_edits)
            out_apply = _run_guard(
                {
                    "conversationId": "sim-edit-1",
                    "toolCall": {
                        "name": "apply_edits",
                        "args": {"edits": [{"path": "src/billing/tax_calc.py", "edits": []}]},
                    },
                },
                env,
            )
            self.assertEqual(out_apply.get("decision"), "allow")
            self.assertIn("[SIM L2 Pre-Warn]", out_apply.get("reason", ""))
            self.assertTrue((root / "hookstate" / "sim_failure_index_cache.json").is_file())

            # Unrelated / kept target stays clean
            out_clean = _run_guard(
                {
                    "conversationId": "sim-edit-1",
                    "toolCall": {
                        "name": "edit_file",
                        "args": {"Path": "src/clean.py", "Replacement": "ok = True\n"},
                    },
                },
                env,
            )
            self.assertEqual(out_clean, {"decision": "allow"})

    def test_run_command_domain_and_cmd_repeat_failure_warn_and_cache_refresh(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sim-l2-cmd-") as tmp:
            root = Path(tmp)
            ledger = root / "sim_ledger.jsonl"
            rows = [
                {
                    "event": "experiment",
                    "status": "reverted",
                    "domain": "valkyrie_m4_pilot",
                    "target": "train_valkyrie_pilot.py",
                    "observed_outcome": "REVERTED: downstream regressed KL 0.0017->0.4496",
                },
                {
                    "event": "tool_failure",
                    "ts": "2026-12-15T02:00:00+00:00",
                    "tool": "run_command",
                    "cmd_preview": "pytest tests/test_flaky_suite.py -q",
                    "error": "AssertionError: exit code 1",
                },
            ]
            ledger.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            env = _base_env(root)

            out_cmd = _run_guard(
                {
                    "conversationId": "sim-cmd-1",
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": "pytest tests/test_flaky_suite.py -q"},
                    },
                },
                env,
            )
            self.assertEqual(out_cmd.get("decision"), "allow")
            self.assertIn("[SIM L2 Pre-Warn]", out_cmd.get("reason", ""))

            out_dom = _run_guard(
                {
                    "conversationId": "sim-cmd-1",
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": "python3 scripts/eval.py --suite valkyrie_m4_pilot"},
                    },
                },
                env,
            )
            self.assertEqual(out_dom.get("decision"), "allow")
            self.assertIn("[SIM L2 Pre-Warn]", out_dom.get("reason", ""))
            self.assertIn("valkyrie_m4_pilot", out_dom.get("reason", ""))

            # Append a new failure to ledger -> mtime/size change refreshes cached index
            time.sleep(0.02)
            with ledger.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "event": "tool_failure",
                            "ts": "2026-12-15T02:10:00+00:00",
                            "tool": "edit_file",
                            "cmd_preview": "edit_file: newly_broken.rs",
                            "error": "borrow checker mismatch",
                        }
                    )
                    + "\n"
                )
            out_new = _run_guard(
                {
                    "conversationId": "sim-cmd-1",
                    "toolCall": {
                        "name": "edit_file",
                        "args": {"Path": "src/newly_broken.rs", "Replacement": "fn main() {}\n"},
                    },
                },
                env,
            )
            self.assertEqual(out_new.get("decision"), "allow")
            self.assertIn("newly_broken.rs", out_new.get("reason", ""))

    def test_missing_or_corrupt_ledger_fails_open(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sim-l2-corrupt-") as tmp:
            root = Path(tmp)
            env = _base_env(root)

            # Missing ledger
            out_missing = _run_guard(
                {
                    "conversationId": "sim-corrupt",
                    "toolCall": {"name": "edit_file", "args": {"Path": "foo.py", "Replacement": "x=1\n"}},
                },
                env,
            )
            self.assertEqual(out_missing, {"decision": "allow"})

            # Corrupt JSONL + invalid UTF-8 bytes
            ledger = root / "sim_ledger.jsonl"
            ledger.write_bytes(b"\xff\xfe{not valid json\n\"just a string\"\n")
            out_corrupt = _run_guard(
                {
                    "conversationId": "sim-corrupt",
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "echo hello"}},
                },
                env,
            )
            self.assertEqual(out_corrupt, {"decision": "allow"})


class GasPathFencingTests(unittest.TestCase):
    def test_colon_and_comma_allowlists_and_escape_blocks(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gas-fence-") as tmp:
            root = Path(tmp)
            allowed_dir = root / "plugin" / "hooks"
            allowed_dir.mkdir(parents=True)
            allowed_file = root / "tests" / "test_pre_tool_sim_gas.py"
            allowed_file.parent.mkdir(parents=True)
            outside_dir = root / "outside"
            outside_dir.mkdir(parents=True)
            (root / "plugin" / "hooks_evil").mkdir(parents=True)
            (root / "tests" / "plugin" / "hooks").mkdir(parents=True)

            for sep in (":", ","):
                allow_spec = f"plugin/hooks/{sep}tests/test_pre_tool_sim_gas.py"
                env = _base_env(root, {"WM_SWARM_ALLOWED_PATHS": allow_spec, "WM_SWARM_LANE": "wave2a-worker"})

                # Allowed write_file, edit_file, apply_edits
                for tool_name, args in (
                    ("write_file", {"Path": "plugin/hooks/pre_tool_guard.py", "Content": "x = 1\n", "cwd": str(root)}),
                    ("edit_file", {"Path": "tests/test_pre_tool_sim_gas.py", "Replacement": "y = 2\n", "cwd": str(root)}),
                    (
                        "apply_edits",
                        {"cwd": str(root), "edits": [{"path": str(allowed_dir / "new_hook.py"), "edits": []}]},
                    ),
                    (
                        "mcp_whitemagic-agy-kit_fast_apply_edits",
                        {"cwd": str(root), "edits": [{"path": "plugin/hooks/sub.py", "edits": []}]},
                    ),
                ):
                    out = _run_guard(
                        {"conversationId": "gas-ok", "cwd": str(root), "toolCall": {"name": tool_name, "args": args}},
                        env,
                    )
                    self.assertEqual(out.get("decision"), "allow", (sep, tool_name, out))

                # Escapes & bypasses MUST be denied fail-closed
                escape_cases = [
                    ("write_file", {"Path": "outside/escape.py", "Content": "x=1", "cwd": str(root)}),
                    ("edit_file", {"Path": "plugin/hooks/../../outside/escape.py", "Replacement": "x=1", "cwd": str(root)}),
                    ("edit_file", {"Path": "plugin/hooks_evil/bypass.py", "Replacement": "x=1", "cwd": str(root)}),
                    ("edit_file", {"Path": "tests/plugin/hooks/substr_bypass.py", "Replacement": "x=1", "cwd": str(root)}),
                    ("edit_file", {"Path": "tests/test_other.py", "Replacement": "x=1", "cwd": str(root)}),
                    ("apply_edits", {"cwd": str(root), "edits": [{"path": "outside/bad.py", "edits": []}]}),
                    ("apply_edits", {"cwd": str(root), "edits": "{not-valid-json"}),
                    ("write_file", {"Content": "no path!", "cwd": str(root)}),
                ]
                for tool_name, args in escape_cases:
                    out = _run_guard(
                        {"conversationId": "gas-deny", "cwd": str(root), "toolCall": {"name": tool_name, "args": args}},
                        env,
                    )
                    self.assertEqual(out.get("decision"), "deny", (sep, tool_name, args, out))
                    self.assertIn("wave2a-worker", out.get("reason", ""))

    def test_symlink_escape_and_lane_without_allowlist_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gas-symlink-") as tmp:
            root = Path(tmp)
            allowed_dir = root / "allowed"
            outside_dir = root / "outside"
            allowed_dir.mkdir(parents=True)
            outside_dir.mkdir(parents=True)
            link_path = allowed_dir / "escape_link"
            link_path.symlink_to(outside_dir)

            # Symlink pointing outside allowed_dir must be denied
            env_sym = _base_env(root, {"WM_SWARM_ALLOWED_PATHS": str(allowed_dir)})
            out_sym = _run_guard(
                {
                    "conversationId": "gas-sym",
                    "cwd": str(root),
                    "toolCall": {
                        "name": "write_file",
                        "args": {"Path": str(link_path / "pwn.py"), "Content": "x=1"},
                    },
                },
                env_sym,
            )
            self.assertEqual(out_sym.get("decision"), "deny", out_sym)

            # WM_SWARM_LANE set without WM_SWARM_ALLOWED_PATHS fails closed on write/edit
            env_lane_only = _base_env(root, {"WM_SWARM_LANE": "verifier-ro"})
            out_lane_block = _run_guard(
                {
                    "conversationId": "gas-ro",
                    "cwd": str(root),
                    "toolCall": {"name": "edit_file", "args": {"Path": "allowed/a.py", "Replacement": "x=1"}},
                },
                env_lane_only,
            )
            self.assertEqual(out_lane_block.get("decision"), "deny", out_lane_block)

            # Codex host also enforces fail-closed path fencing
            out_codex = _run_guard(
                {
                    "conversationId": "gas-codex",
                    "cwd": str(root),
                    "tool_name": "edit_file",
                    "tool_input": {"file_path": str(outside_dir / "nope.py")},
                },
                env_sym,
                extra_args=["--host", "codex"],
            )
            hso = out_codex.get("hookSpecificOutput") or {}
            self.assertEqual(hso.get("permissionDecision"), "deny", out_codex)


class LatencyGateTests(unittest.TestCase):
    def test_p95_latency_under_35ms_and_sim_lookup_under_15ms(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sim-gas-lat-") as tmp:
            root = Path(tmp)
            ledger = root / "sim_ledger.jsonl"
            # Build a realistic ~220KB synthetic ledger
            lines = []
            for i in range(900):
                lines.append(
                    json.dumps(
                        {
                            "event": "experiment",
                            "status": "kept" if i % 20 else "failed",
                            "domain": f"dom_{i % 30}",
                            "target": f"src/mod_{i % 40}.py",
                            "observed_outcome": "ok" if i % 20 else "synthetic regression",
                        }
                    )
                )
            lines.append(
                json.dumps(
                    {
                        "event": "tool_failure",
                        "ts": "2026-12-15T03:00:00+00:00",
                        "tool": "edit_file",
                        "cmd_preview": "edit_file: plugin/hooks/target_mod.py",
                        "error": "target content not found",
                    }
                )
            )
            ledger.write_text("\n".join(lines) + "\n", encoding="utf-8")

            env = _base_env(
                root,
                {
                    "WM_SWARM_ALLOWED_PATHS": "plugin/hooks/:tests/test_pre_tool_sim_gas.py",
                    "WM_SWARM_LANE": "wave2a-perf",
                },
            )

            # 1. Cold & warm SIM + GAS check latency (<15ms cap)
            ptg = _load_guard_module()
            old_env = {k: os.environ.get(k) for k in env}
            old_stdin, old_stdout = sys.stdin, sys.stdout
            try:
                os.environ.update(env)
                ptg._SIM_INDEX_MEM_CACHE = None
                t0 = time.perf_counter()
                warn = ptg._build_sim_prewarn("edit_file", {"Path": "plugin/hooks/target_mod.py"})
                cold_ms = (time.perf_counter() - t0) * 1000.0
                self.assertIn("[SIM L2 Pre-Warn]", warn)
                self.assertLess(cold_ms, 15.0, f"Cold SIM prewarn took {cold_ms:.2f}ms (>=15ms)")

                inproc_ms = []
                for _ in range(25):
                    ptg._SIM_INDEX_MEM_CACHE = None
                    s = time.perf_counter()
                    w = ptg._build_sim_prewarn("edit_file", {"Path": "plugin/hooks/target_mod.py"})
                    g = ptg.check_edict_lease_guard("edit_file", {"Path": "plugin/hooks/target_mod.py"})
                    inproc_ms.append((time.perf_counter() - s) * 1000.0)
                    self.assertIn("[SIM L2 Pre-Warn]", w)
                    self.assertIsNone(g)
                inproc_ms.sort()
                inproc_p95 = inproc_ms[int(0.95 * (len(inproc_ms) - 1))]
                self.assertLess(inproc_p95, 15.0, f"SIM+GAS disk-cache p95={inproc_p95:.2f}ms (>=15ms)")

                # 2. Full end-to-end pre_tool_guard.main() p95 latency gate (<35ms)
                payload_str = json.dumps(
                    {
                        "conversationId": "lat-main",
                        "cwd": str(KIT),
                        "toolCall": {
                            "name": "edit_file",
                            "args": {"Path": "plugin/hooks/target_mod.py", "Replacement": "x=1\n"},
                        },
                    }
                )
                main_ms = []
                for _ in range(25):
                    ptg._SIM_INDEX_MEM_CACHE = None
                    sys.stdin = io.StringIO(payload_str)
                    out_buf = io.StringIO()
                    sys.stdout = out_buf
                    s = time.perf_counter()
                    ptg.main()
                    main_ms.append((time.perf_counter() - s) * 1000.0)
                    out = json.loads(out_buf.getvalue())
                    self.assertEqual(out.get("decision"), "allow")
                    self.assertIn("[SIM L2 Pre-Warn]", out.get("reason", ""))
                main_ms.sort()
                p95 = main_ms[int(0.95 * (len(main_ms) - 1))]
                self.assertLess(p95, 35.0, f"End-to-end main() p95={p95:.2f}ms (>=35ms): {main_ms}")
            finally:
                sys.stdin = old_stdin
                sys.stdout = old_stdout
                for k, prev in old_env.items():
                    if prev is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = prev


if __name__ == "__main__":
    unittest.main()
