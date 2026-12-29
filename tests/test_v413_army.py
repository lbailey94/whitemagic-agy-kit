#!/usr/bin/env python3
"""v4.13.0 army tests: wm-fleet scouts, immortal, duel, per-conv vitals, and wm-swarm-boot."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
WM_FLEET_BIN = KIT / "tools" / "wm-fleet" / "target" / "release" / "wm-fleet"
SWARM_BOOT = KIT / "bin" / "wm-swarm-boot"


def _isolated_env(root: Path) -> tuple[dict[str, str], Path, Path]:
    home = root / "home"
    cache_dir = home / ".cache" / "wm-handoff"
    beacons_path = home / ".local" / "share" / "whitemagic" / "fleet_beacons.jsonl"
    cache_dir.mkdir(parents=True, exist_ok=True)
    beacons_path.parent.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    for k in (
        "WM_CONVERSATION_ID",
        "AGY_CONVERSATION_ID",
        "WM_FLEET_BEACONS",
        "WM_HANDOFF_CACHE_DIR",
        "WM_FLEET_LEDGER",
        "WM_SIM_LEDGER",
        "WM_AGY_TELEMETRY",
    ):
        env.pop(k, None)
    env["HOME"] = str(home)
    env["WM_HANDOFF_CACHE_DIR"] = str(cache_dir)
    env["WM_FLEET_BEACONS"] = str(beacons_path)
    env["WM_LAKSHMI_DIR"] = str(home / ".local" / "share" / "lakshmi")
    env["WM_FLEET_LEDGER"] = str(home / ".local" / "share" / "whitemagic" / "fleet_ledger.jsonl")
    env["WM_SIM_LEDGER"] = str(home / ".local" / "share" / "whitemagic" / "sim_ledger.jsonl")
    env["WM_AGY_TELEMETRY"] = str(home / ".local" / "share" / "whitemagic" / "agy_telemetry.jsonl")
    env["WM_TEST_MODE"] = "1"
    return env, cache_dir, beacons_path


def _read_beacons(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _init_git_repo(repo: Path, files: dict[str, str]) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        fp = repo / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    git_env = os.environ.copy()
    git_env["GIT_AUTHOR_NAME"] = "Test"
    git_env["GIT_AUTHOR_EMAIL"] = "test@example.com"
    git_env["GIT_COMMITTER_NAME"] = "Test"
    git_env["GIT_COMMITTER_EMAIL"] = "test@example.com"
    subprocess.run(["git", "init", "-q"], cwd=str(repo), env=git_env, check=True)
    subprocess.run(["git", "add", "."], cwd=str(repo), env=git_env, check=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", "init"],
        cwd=str(repo),
        env=git_env,
        check=True,
    )


def _worktree_count(repo: Path) -> int:
    proc = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return sum(1 for line in proc.stdout.splitlines() if line.startswith("worktree "))


class V413ArmyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not WM_FLEET_BIN.is_file():
            raise unittest.SkipTest(f"Release binary missing: {WM_FLEET_BIN}")

    def test_01_version_and_help_include_v413_subcommands(self) -> None:
        v_proc = subprocess.run(
            [str(WM_FLEET_BIN), "--version"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(v_proc.returncode, 0, v_proc.stderr)
        self.assertRegex(v_proc.stdout, r"4\.(13|14)\.\d+")

        h_proc = subprocess.run(
            [str(WM_FLEET_BIN), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(h_proc.returncode, 0, h_proc.stderr)
        for sub in ("scouts", "immortal", "duel", "army", "--conv"):
            self.assertIn(sub, h_proc.stdout)

    def test_02_scouts_battlefield_map_and_beacons(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v413-scouts-") as tmp:
            root = Path(tmp)
            env, _, beacons_path = _isolated_env(root)
            out_md = root / "battlefield_map.md"

            proc = subprocess.run(
                [
                    str(WM_FLEET_BIN),
                    "scouts",
                    "--repo",
                    str(KIT),
                    "--out",
                    str(out_md),
                    "--json",
                ],
                capture_output=True,
                text=True,
                env=env,
                cwd=str(KIT),
                timeout=30,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload.get("ok"))
            self.assertEqual(payload.get("schema"), "wm-scouts/1.0")
            self.assertLessEqual(payload.get("est_tokens", 9999), 600)
            self.assertLessEqual(payload.get("map_bytes", 9999), 2400)

            self.assertTrue(out_md.is_file())
            md_text = out_md.read_text(encoding="utf-8")
            self.assertTrue(md_text.startswith("# Battlefield Map (wm-fleet scouts)"))
            self.assertLessEqual(len(md_text.encode("utf-8")), 2400)

            beacons = _read_beacons(beacons_path)
            states = [b.get("state") for b in beacons if b.get("source") == "scouts"]
            self.assertIn("SCOUTING", states)
            self.assertIn("PASS", states)

    def test_03_immortal_deterministic_two_attempt_escalation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v413-immortal-") as tmp:
            root = Path(tmp)
            env, _, beacons_path = _isolated_env(root)
            repo = root / "repo"
            _init_git_repo(
                repo,
                {
                    ".gitignore": "__pycache__/\n*.pyc\n",
                    "app.py": 'def val():\n    return "broken"\n',
                },
            )

            runner_script = root / "immortal_runner.py"
            runner_script.write_text(
                (
                    "import os, pathlib, sys\n"
                    "attempt = os.environ.get('WM_ATTEMPT', '')\n"
                    "last_err = os.environ.get('WM_LAST_ERROR', '')\n"
                    "prompt_file = pathlib.Path(os.environ['WM_PROMPT_FILE'])\n"
                    "assert prompt_file.is_file(), 'missing prompt file'\n"
                    "app = pathlib.Path('app.py')\n"
                    "if attempt == '1':\n"
                    "    app.write_text('def val():\\n    return \"still_broken\"\\n')\n"
                    "    sys.exit(0)\n"
                    "if attempt == '2':\n"
                    "    assert 'ERR_NEED_FIXED_V413' in last_err, f'missing diagnostic in WM_LAST_ERROR: {last_err!r}'\n"
                    "    app.write_text('def val():\\n    return \"fixed\"\\n')\n"
                    "    sys.exit(0)\n"
                    "sys.exit(2)\n"
                ),
                encoding="utf-8",
            )
            verify_cmd = (
                f"{sys.executable} -B -c \"import app, sys; "
                "v = app.val(); "
                "sys.stderr.write('ERR_NEED_FIXED_V413 got=' + v + '\\n') if v != 'fixed' else None; "
                "sys.exit(0 if v == 'fixed' else 1)\""
            )
            out_patch = root / "immortal.patch"

            proc = subprocess.run(
                [
                    str(WM_FLEET_BIN),
                    "immortal",
                    "--repo",
                    str(repo),
                    "--task",
                    "Fix app.val() to return 'fixed'",
                    "--verify-cmd",
                    verify_cmd,
                    "--escalate",
                    "tier2-grok,tier2-hydrogen",
                    "--max-attempts",
                    "3",
                    "--runner-cmd",
                    f"{sys.executable} {runner_script}",
                    "--out-patch",
                    str(out_patch),
                    "--json",
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            receipt = json.loads(proc.stdout)
            self.assertEqual(receipt.get("schema"), "wm-immortal-receipt/1.0")
            self.assertTrue(receipt.get("ok"))
            self.assertEqual(receipt.get("attempts_used"), 2)
            self.assertEqual(receipt.get("winning_tier"), "tier2-hydrogen")
            self.assertEqual(receipt.get("winning_model"), "gemini-4-hydrogen-high")
            self.assertEqual(len(receipt.get("receipt_sha256", "")), 64)
            self.assertTrue(receipt.get("cpr_pointer"))

            # Patch applies cleanly to original repo
            self.assertTrue(out_patch.is_file())
            patch_text = out_patch.read_text(encoding="utf-8")
            self.assertIn('+    return "fixed"', patch_text)
            chk = subprocess.run(
                ["git", "apply", "--check", str(out_patch)],
                cwd=str(repo),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(chk.returncode, 0, chk.stderr)

            # Worktrees must be completely cleaned up
            self.assertEqual(_worktree_count(repo), 1)

            # Beacons contain ATTEMPT, FAIL, PASS from immortal
            beacons = [b for b in _read_beacons(beacons_path) if b.get("source") == "immortal"]
            states = [b.get("state") for b in beacons]
            self.assertGreaterEqual(states.count("ATTEMPT"), 2)
            self.assertIn("FAIL", states)
            self.assertIn("PASS", states)

    def test_04_duel_three_clone_concurrent_champion(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v413-duel-") as tmp:
            root = Path(tmp)
            env, _, beacons_path = _isolated_env(root)
            repo = root / "repo"
            _init_git_repo(
                repo,
                {
                    ".gitignore": "__pycache__/\n*.pyc\n",
                    "calc.py": "def answer():\n    return 0\n",
                },
            )

            runner_script = root / "duel_runner.py"
            runner_script.write_text(
                (
                    "import os, pathlib, sys\n"
                    "idx = os.environ.get('WM_CLONE_IDX', '')\n"
                    "p = pathlib.Path('calc.py')\n"
                    "if idx == '0':\n"
                    "    p.write_text('def answer():\\n    return -1\\n')\n"
                    "elif idx == '1':\n"
                    "    bloat = ''.join(f'# padding line {i}\\n' for i in range(160))\n"
                    "    p.write_text(bloat + 'def answer():\\n    return 42\\n')\n"
                    "elif idx == '2':\n"
                    "    p.write_text('def answer():\\n    return 42\\n')\n"
                    "else:\n"
                    "    sys.exit(2)\n"
                ),
                encoding="utf-8",
            )
            verify_cmd = f"{sys.executable} -B -c \"import calc, sys; sys.exit(0 if calc.answer() == 42 else 1)\""
            out_patch = root / "duel_champion.patch"

            proc = subprocess.run(
                [
                    str(WM_FLEET_BIN),
                    "duel",
                    "--repo",
                    str(repo),
                    "--task",
                    "Return 42 cleanly",
                    "--verify-cmd",
                    verify_cmd,
                    "--clones",
                    "tier2-grok,tier2-grok,tier2-hydrogen",
                    "--runner-cmd",
                    f"{sys.executable} {runner_script}",
                    "--out-patch",
                    str(out_patch),
                    "--json",
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            receipt = json.loads(proc.stdout)
            self.assertEqual(receipt.get("schema"), "wm-duel-receipt/1.0")
            self.assertTrue(receipt.get("ok"))
            self.assertEqual(receipt.get("clones_total"), 3)
            self.assertEqual(receipt.get("clones_passed"), 2)
            winner = receipt.get("winner") or {}
            self.assertEqual(winner.get("clone_idx"), 2)
            self.assertEqual(winner.get("tier"), "tier2-hydrogen")
            self.assertLess(winner.get("diff_lines", 999), 20)

            self.assertTrue(out_patch.is_file())
            self.assertNotIn("padding line", out_patch.read_text(encoding="utf-8"))
            chk = subprocess.run(
                ["git", "apply", "--check", str(out_patch)],
                cwd=str(repo),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(chk.returncode, 0, chk.stderr)

            # All 3 clone worktrees cleaned up
            self.assertEqual(_worktree_count(repo), 1)

            beacons = [b for b in _read_beacons(beacons_path) if b.get("source") == "duel"]
            wins = [b for b in beacons if b.get("state") == "DUEL_WIN"]
            losses = [b for b in beacons if b.get("state") == "DUEL_LOSE"]
            self.assertEqual(len(wins), 1)
            self.assertEqual(wins[0].get("clone_idx"), 2)
            self.assertEqual(len(losses), 2)

    def test_05_per_conv_vitals_isolation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v413-conv-") as tmp:
            root = Path(tmp)
            env, cache_dir, _ = _isolated_env(root)
            now_ep = int(time.time())

            # Global vitals.json is critical (230k ctx_tok)
            (cache_dir / "vitals.json").write_text(
                json.dumps(
                    {
                        "ts_epoch": now_ep,
                        "regime": "critical",
                        "ctx_tok": 230_000,
                        "current_model": "gemini-4-neon-high",
                        "model_flips": 2,
                    }
                ),
                encoding="utf-8",
            )

            # Clean per-conversation vitals_<san_20>.json
            conv_id = "conv_clean_1234567890_extra"
            san_20 = "conv_clean_123456789"
            (cache_dir / f"vitals_{san_20}.json").write_text(
                json.dumps(
                    {
                        "ts_epoch": now_ep,
                        "regime": "nominal",
                        "ctx_tok": 14_500,
                        "current_model": "gemini-4-hydrogen-high",
                        "model_flips": 0,
                    }
                ),
                encoding="utf-8",
            )

            # 1. --conv BEFORE subcommand: status --json
            st_proc = subprocess.run(
                [str(WM_FLEET_BIN), "--conv", conv_id, "status", "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(st_proc.returncode, 0, st_proc.stderr)
            st_j = json.loads(st_proc.stdout)
            self.assertEqual(st_j["vitals"]["regime"], "nominal")
            self.assertFalse(st_j["vitals"]["critical"])
            self.assertEqual(st_j["vitals"]["ctx_tok"], 14_500)

            # 2. --conv AFTER subcommand: merit --json
            me_proc = subprocess.run(
                [str(WM_FLEET_BIN), "merit", "--conv", conv_id, "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(me_proc.returncode, 0, me_proc.stderr)
            me_j = json.loads(me_proc.stdout)
            self.assertEqual(me_j["vitals"]["regime"], "nominal")
            self.assertFalse(me_j["vitals"]["critical"])
            self.assertTrue(me_j["vitals"]["neon_allowed"])

            # 3. Missing per-conv file falls back to critical global vitals.json
            fb_proc = subprocess.run(
                [str(WM_FLEET_BIN), "--conv", "conv_other_missing", "merit", "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(fb_proc.returncode, 0, fb_proc.stderr)
            fb_j = json.loads(fb_proc.stdout)
            self.assertEqual(fb_j["vitals"]["regime"], "critical")
            self.assertTrue(fb_j["vitals"]["critical"])
            self.assertFalse(fb_j["vitals"]["neon_allowed"])

            # 4. Env fallback via WM_CONVERSATION_ID
            env_conv = dict(env)
            env_conv["WM_CONVERSATION_ID"] = conv_id
            ev_proc = subprocess.run(
                [str(WM_FLEET_BIN), "merit", "--json"],
                capture_output=True,
                text=True,
                env=env_conv,
                check=False,
            )
            self.assertEqual(ev_proc.returncode, 0, ev_proc.stderr)
            ev_j = json.loads(ev_proc.stdout)
            self.assertEqual(ev_j["vitals"]["regime"], "nominal")

    def test_06_swarm_boot_uses_wm_fleet_scouts_on_path(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v413-boot-") as tmp:
            root = Path(tmp)
            env, _, beacons_path = _isolated_env(root)

            bin_dir = root / "bin"
            bin_dir.mkdir(parents=True, exist_ok=True)
            (bin_dir / "wm-fleet").symlink_to(WM_FLEET_BIN)
            env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"

            repo = root / "repo"
            _init_git_repo(repo, {"src/lib.rs": "pub fn ok() -> bool { true }\n"})

            edict = root / "edict.json"
            edict.write_text(
                json.dumps(
                    {
                        "edict_id": "edict-v413-boot",
                        "goal": "Boot test",
                        "lanes": [
                            {
                                "name": "lane-a",
                                "scope_paths": ["src/lib.rs"],
                                "task": "Check lib.rs",
                                "archetype": "rust_build",
                                "budget_tok": 5000,
                                "preferred_tier": "auto",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            out_dir = root / "boot_out"

            proc = subprocess.run(
                [
                    sys.executable,
                    str(SWARM_BOOT),
                    "--edict",
                    str(edict),
                    "--repo",
                    str(repo),
                    "--out-dir",
                    str(out_dir),
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            self.assertIn("(wm-fleet-scouts)", proc.stdout)
            map_file = out_dir / "swarm_map.md"
            self.assertTrue(map_file.is_file())
            self.assertTrue(
                map_file.read_text(encoding="utf-8").startswith("# Battlefield Map (wm-fleet scouts)")
            )
            beacons = _read_beacons(beacons_path)
            self.assertTrue(any(b.get("source") == "scouts" and b.get("state") == "PASS" for b in beacons))


if __name__ == "__main__":
    unittest.main()
