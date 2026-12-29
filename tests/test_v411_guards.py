#!/usr/bin/env python3
"""v4.11 guards: wm-swarm-boot leases and pre_tool_guard hierarchy checks.

unittest.TestCase so `python3 -m unittest` and pytest both collect these tests.
Hook cases call plugin/hooks/pre_tool_guard.py with synthetic stdin payloads.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
BOOT = KIT / "bin" / "wm-swarm-boot"
EDICT = KIT / "plugin" / "skills" / "agent-orchestration-patterns" / "examples" / "edict_gas_hierarchy.yaml"
GUARD = KIT / "plugin" / "hooks" / "pre_tool_guard.py"

STDLIB_IMPORTS = {
    "__future__",
    "argparse",
    "json",
    "os",
    "shutil",
    "subprocess",
    "sys",
    "pathlib",
    "typing",
}


def _neon_transcript(directory: Path) -> Path:
    path = directory / "transcript.jsonl"
    row = {
        "type": "PLANNER_RESPONSE",
        "model": "gemini-4-neon-high",
        "input_tokens": 20000,
        "cache_read_tokens": 25000,
        "step_index": 1,
    }
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")
    return path


class SwarmBootTests(unittest.TestCase):
    def test_boot_is_stdlib_executable(self) -> None:
        text = BOOT.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("#!/usr/bin/env python3\n"), "missing python3 shebang")
        self.assertTrue(os.access(BOOT, os.X_OK), "bin/wm-swarm-boot is not executable")
        modules: set[str] = set()
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Import):
                modules.update(alias.name.split(".", 1)[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules.add(node.module.split(".", 1)[0])
        self.assertTrue(modules <= STDLIB_IMPORTS, f"non-stdlib imports: {sorted(modules - STDLIB_IMPORTS)}")

    def test_yaml_edict_happy_path(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wm-swarm-boot-") as tmp:
            out = Path(tmp)
            plan = out / "plan.json"
            proc = subprocess.run(
                [
                    str(BOOT),
                    "--edict",
                    str(EDICT),
                    "--repo",
                    str(KIT),
                    "--out-dir",
                    str(out),
                    "--conv",
                    "v411-yaml",
                    "--write-swarm-plan",
                    str(plan),
                    "--json",
                ],
                capture_output=True,
                text=True,
                timeout=40,
                cwd=str(KIT),
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            summary = json.loads(proc.stdout)
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["officer_model"], "gemini-4-hydrogen-xhigh")
            self.assertEqual(summary["soldier_model"], "gemini-4-hydrogen-medium")
            self.assertLessEqual(summary["brief_tokens"], 600)
            self.assertEqual(summary["conv"], "v411-yaml")

            brief_path = out / "officer_brief.md"
            map_path = out / "swarm_map.md"
            self.assertTrue(brief_path.is_file())
            self.assertTrue(map_path.is_file())
            self.assertGreater(map_path.stat().st_size, 0)
            brief = brief_path.read_text(encoding="utf-8")
            self.assertLessEqual(len(brief) // 4, 600)
            self.assertIn("General", brief)
            self.assertIn("Officer", brief)
            self.assertIn("Soldier", brief)
            self.assertIn("gemini-4-hydrogen-xhigh", brief)
            self.assertIn("gemini-4-hydrogen-high", brief)
            self.assertIn('workspace="share"', brief)
            self.assertIn("WM_SWARM_ALLOWED_PATHS", brief)
            self.assertIn("swarm_map.md", brief)
            self.assertIn("SIM", brief)
            self.assertIn("CPR", brief)
            self.assertIn("150", brief)
            self.assertIn("v411-yaml", brief)
            for lease in (
                "tools/wm-fleet/src/main.rs",
                "tools/wm-turbo-mcp/src/apply_edits.rs",
                "plugin/rules/AGENTS.md",
                "plugin/skills/agent-orchestration-patterns/SKILL.md",
            ):
                self.assertIn(lease, brief)

            plan_doc = json.loads(plan.read_text(encoding="utf-8"))
            self.assertIsInstance(plan_doc["goal"], dict)
            self.assertTrue(str(plan_doc["goal"].get("title") or "").strip())
            self.assertTrue(str(plan_doc["goal"].get("line") or "").strip())
            self.assertIsInstance(plan_doc["tasks"], dict)
            self.assertIsInstance(plan_doc["tasks"].get("soldier-1"), str)
            self.assertIsInstance(plan_doc["tasks"].get("soldier-2"), str)
            threads = plan_doc["threads"]
            self.assertIsInstance(threads, list)
            self.assertGreaterEqual(len(threads), 1)
            main = threads[0]
            self.assertEqual(main.get("id"), "t-main")
            self.assertTrue(main.get("title"))
            self.assertTrue(main.get("goal"))
            self.assertIsInstance(main.get("tasks"), list)
            self.assertIn("soldier-1", main["tasks"])
            self.assertIn("soldier-2", main["tasks"])

    def test_json_edict_happy_path(self) -> None:
        edict = {
            "edict_id": "edict-json-boot",
            "goal": "JSON edict boots the same hierarchy",
            "repo": ".",
            "verify_cmd": "true",
            "lanes": [
                {
                    "name": "soldier-a",
                    "role": "soldier",
                    "model": "gemini-4-hydrogen-high",
                    "workspace": "share",
                    "scope_paths": ["bin/wm-swarm-boot"],
                    "verify_cmd": "true",
                    "task": "Own the boot CLI",
                },
                {
                    "name": "soldier-b",
                    "role": "soldier",
                    "model": "gemini-4-hydrogen-high",
                    "workspace": "share",
                    "scope_paths": ["tests/test_v411_guards.py"],
                    "verify_cmd": "true",
                    "task": "Own the guard tests",
                },
            ],
        }
        with tempfile.TemporaryDirectory(prefix="wm-swarm-json-") as tmp:
            root = Path(tmp)
            edict_path = root / "edict.json"
            edict_path.write_text(json.dumps(edict), encoding="utf-8")
            out = root / "out"
            proc = subprocess.run(
                [str(BOOT), "--edict", str(edict_path), "--repo", str(KIT), "--out-dir", str(out), "--json"],
                capture_output=True,
                text=True,
                timeout=40,
                cwd=str(KIT),
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            summary = json.loads(proc.stdout)
            self.assertTrue(summary["ok"])
            self.assertTrue((out / "officer_brief.md").is_file())
            self.assertTrue((out / "swarm_map.md").is_file())
            self.assertEqual([lane["name"] for lane in summary["lanes"]], ["soldier-a", "soldier-b"])

    def test_overlapping_scopes_fail_closed(self) -> None:
        cases = {
            "nested": """
edict_id: overlap-nested
goal: nested prefixes must fail closed
repo: .
verify_cmd: "true"
lanes:
  - name: a
    role: soldier
    scope_paths:
      - "plugin/hooks"
    verify_cmd: "true"
  - name: b
    role: soldier
    scope_paths:
      - "plugin/hooks/pre_tool_guard.py"
    verify_cmd: "true"
""",
            "shared": """
edict_id: overlap-shared
goal: the same path in two lanes must fail closed
repo: .
verify_cmd: "true"
lanes:
  - name: a
    role: soldier
    scope_paths:
      - "bin/wm-swarm-boot"
    verify_cmd: "true"
  - name: b
    role: soldier
    scope_paths:
      - "./bin/wm-swarm-boot"
    verify_cmd: "true"
""",
        }
        for label, body in cases.items():
            with self.subTest(label=label):
                with tempfile.TemporaryDirectory(prefix=f"wm-swarm-{label}-") as tmp:
                    root = Path(tmp)
                    edict_path = root / "edict.yaml"
                    edict_path.write_text(body.lstrip("\n"), encoding="utf-8")
                    out = root / "out"
                    proc = subprocess.run(
                        [
                            str(BOOT),
                            "--edict",
                            str(edict_path),
                            "--repo",
                            str(KIT),
                            "--out-dir",
                            str(out),
                            "--json",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=20,
                        cwd=str(KIT),
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 2, proc.stdout or proc.stderr)
                    payload = json.loads(proc.stdout)
                    self.assertFalse(payload["ok"])
                    blob = json.dumps(payload).lower()
                    self.assertIn("overlap", blob)
                    self.assertTrue(payload.get("conflicts"))
                    self.assertFalse((out / "officer_brief.md").exists())

                    text_proc = subprocess.run(
                        [str(BOOT), "--edict", str(edict_path), "--repo", str(KIT), "--out-dir", str(out)],
                        capture_output=True,
                        text=True,
                        timeout=20,
                        cwd=str(KIT),
                        check=False,
                    )
                    self.assertEqual(text_proc.returncode, 2)
                    self.assertIn("overlap", (text_proc.stderr + text_proc.stdout).lower())


class PreToolGuardV411Tests(unittest.TestCase):
    def _guard_env(self, directory: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = os.environ.copy()
        for key in (
            "WM_SWARM_GUARD_OFF",
            "WM_AGY_BENCH_VANILLA",
            "WM_SUBAGENT_AUTO_FLASH",
            "WM_FLEET_BEACONS_PATH",
            "WM_SWARM_ALLOWED_PATHS",
        ):
            env.pop(key, None)
        env["WM_SQUEEZE_NO_STATS"] = "1"
        env["WM_HOOK_STATE_DIR"] = str(directory / "state")
        env["WM_HANDOFF_CACHE_DIR"] = str(directory / "hcache")
        env["WM_LAKSHMI_DIR"] = str(directory / "lakshmi")
        env["WM_SIM_LEDGER"] = str(directory / "sim_ledger.jsonl")
        env["WM_TEST_MODE"] = "1"
        if extra:
            env.update(extra)
        return env

    def _run_guard(self, payload: dict, env: dict[str, str]) -> dict:
        proc = subprocess.run(
            [sys.executable, "-S", "-B", str(GUARD)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=5,
            env=env,
            cwd=str(KIT),
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        try:
            return json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            self.fail(f"guard stdout is not JSON: {proc.stdout!r} ({exc})")

    def test_neon_hydrogen_builder_inherit_blocked(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v411-guard-") as tmp:
            root = Path(tmp)
            transcript = _neon_transcript(root)
            decision = self._run_guard(
                {
                    "conversationId": "v411-builder",
                    "transcriptPath": str(transcript),
                    "toolCall": {
                        "name": "invoke_subagent",
                        "args": {
                            "TypeName": "hydrogen-builder",
                            "Model": "inherit",
                            "Prompt": "implement the lease",
                        },
                    },
                },
                self._guard_env(root),
            )
            self.assertEqual(decision.get("decision"), "deny", json.dumps(decision))

    def test_neon_browser_omitted_model_rewrites_flash(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v411-guard-") as tmp:
            root = Path(tmp)
            transcript = _neon_transcript(root)
            decision = self._run_guard(
                {
                    "conversationId": "v411-browser-omit",
                    "transcriptPath": str(transcript),
                    "toolCall": {
                        "name": "invoke_subagent",
                        "args": {
                            "TypeName": "browser",
                            "Prompt": "inspect page",
                        },
                    },
                },
                self._guard_env(root),
            )
            self.assertEqual(decision.get("decision"), "allow", json.dumps(decision))
            self.assertEqual((decision.get("overwrite") or {}).get("Model"), "flash", json.dumps(decision))

    def test_neon_browser_inherit_force_ask(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v411-guard-") as tmp:
            root = Path(tmp)
            transcript = _neon_transcript(root)
            decision = self._run_guard(
                {
                    "conversationId": "v411-browser-inherit",
                    "transcriptPath": str(transcript),
                    "toolCall": {
                        "name": "invoke_subagent",
                        "args": {
                            "TypeName": "browser",
                            "Model": "inherit",
                            "Prompt": "inspect page",
                        },
                    },
                },
                self._guard_env(root),
            )
            self.assertEqual(decision.get("decision"), "force_ask", json.dumps(decision))
            self.assertIn("MODEL_PLACEHOLDER_M530", decision.get("reason", ""))

    def test_neon_fresh_verifier_inherit_rewrites_flash(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v411-guard-") as tmp:
            root = Path(tmp)
            transcript = _neon_transcript(root)
            decision = self._run_guard(
                {
                    "conversationId": "v411-verifier",
                    "transcriptPath": str(transcript),
                    "toolCall": {
                        "name": "invoke_subagent",
                        "args": {
                            "TypeName": "fresh-verifier",
                            "Model": "inherit",
                            "Prompt": "check the diff",
                        },
                    },
                },
                self._guard_env(root),
            )
            self.assertEqual(decision.get("decision"), "allow", json.dumps(decision))
            self.assertEqual((decision.get("overwrite") or {}).get("Model"), "flash", json.dumps(decision))

    def test_grok_worktree_two_tasks_blocked(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v411-guard-") as tmp:
            root = Path(tmp)
            decision = self._run_guard(
                {
                    "conversationId": "v411-grok",
                    "toolCall": {
                        "name": "mcp_grok_grok_dispatch",
                        "args": {
                            "action": "worktree",
                            "tasks": [
                                {"name": "t1", "cwd": "/tmp/a", "prompt": "edit a"},
                                {"name": "t2", "cwd": "/tmp/b", "prompt": "edit b"},
                            ],
                        },
                    },
                },
                self._guard_env(root),
            )
            self.assertEqual(decision.get("decision"), "deny", json.dumps(decision))

    def test_write_file_30kb_force_ask(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v411-guard-") as tmp:
            root = Path(tmp)
            content = "x" * (30 * 1024)
            decision = self._run_guard(
                {
                    "conversationId": "v411-write",
                    "toolCall": {
                        "name": "write_file",
                        "args": {"Path": "tmp/payload.py", "Content": content},
                    },
                },
                self._guard_env(root),
            )
            self.assertEqual(decision.get("decision"), "force_ask", json.dumps(decision))

    def test_edit_outside_swarm_lease_blocked(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v411-guard-") as tmp:
            root = Path(tmp)
            decision = self._run_guard(
                {
                    "conversationId": "v411-lease",
                    "toolCall": {
                        "name": "edit_file",
                        "args": {"Path": "foo/bar.py", "path": "foo/bar.py", "Replacement": "x = 1\n"},
                    },
                },
                self._guard_env(root, {"WM_SWARM_ALLOWED_PATHS": "plugin/hooks/"}),
            )
            self.assertEqual(decision.get("decision"), "deny", json.dumps(decision))

    def test_swarm_add_allows_and_writes_gas_beacon(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v411-guard-") as tmp:
            root = Path(tmp)
            beacon = root / "fleet_beacons.jsonl"
            decision = self._run_guard(
                {
                    "conversationId": "v411-swarm",
                    "toolCall": {
                        "name": "swarm",
                        "args": {
                            "action": "add",
                            "model": "gemini-4-hydrogen-high",
                            "name": "s1",
                        },
                    },
                },
                self._guard_env(root, {"WM_FLEET_BEACONS_PATH": str(beacon)}),
            )
            self.assertEqual(decision.get("decision"), "allow", json.dumps(decision))
            self.assertTrue(beacon.is_file(), "WM_FLEET_BEACONS_PATH was not written")
            self.assertIn("gas-beacon/1.0", beacon.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
