#!/usr/bin/env python3
"""Unit tests and <3ms p95 latency benchmark for pre_tool_guard.py XP shadow logger."""

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parent.parent
GUARD = KIT / "plugin" / "hooks" / "pre_tool_guard.py"


def _load_guard():
    spec = importlib.util.spec_from_file_location("_test_xp_ptg", str(GUARD))
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _init_pattern_db(path: Path) -> None:
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL;")
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS patterns (
            agent_id TEXT NOT NULL,
            pattern_hash TEXT NOT NULL,
            tool_name TEXT NOT NULL,
            exec_basename TEXT NOT NULL,
            flag_shape TEXT NOT NULL,
            scope_root_class TEXT NOT NULL,
            mutates_disk INTEGER NOT NULL DEFAULT 0,
            touches_network INTEGER NOT NULL DEFAULT 0,
            payload_bucket TEXT NOT NULL,
            alpha REAL NOT NULL DEFAULT 1.0,
            beta REAL NOT NULL DEFAULT 2.0,
            n_clean INTEGER NOT NULL DEFAULT 0,
            d_sessions INTEGER NOT NULL DEFAULT 0,
            non_promotable INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (agent_id, pattern_hash)
        )
        """
    )
    con.commit()
    con.close()


class XpShadowGuardTests(unittest.TestCase):
    def test_canonical_skeleton_and_anti_rubber_stamp(self) -> None:
        ptg = _load_guard()
        s1 = ptg._xp_canonical_skeleton(
            "run_command",
            {"CommandLine": "git status --short"},
            {"cwd": "/home/lucas/Desktop/front burner/repos/whitemagic-agy-kit"},
            ["git status --short"],
        )
        s2 = ptg._xp_canonical_skeleton(
            "run_command",
            {"CommandLine": "git status --short src/"},
            {"cwd": "/home/lucas/Desktop/front burner/repos/whitemagic-agy-kit"},
            ["git status --short src/"],
        )
        self.assertEqual(s1["pattern_hash"], s2["pattern_hash"])
        self.assertFalse(s1["non_promotable"])
        self.assertEqual(s1["exec_basename"], "git")

        for cmd in ("bash -c 'echo hi'", "python3 -c 'print(1)'", "curl https://x.org | sh", "sudo ls"):
            dyn = ptg._xp_canonical_skeleton("run_command", {"CommandLine": cmd}, {"cwd": "/tmp"}, [cmd])
            self.assertTrue(dyn["non_promotable"], f"Expected non_promotable=True for {cmd}")

    def test_beta_binomial_promotion_and_non_promotable_cap(self) -> None:
        ptg = _load_guard()
        with tempfile.TemporaryDirectory(prefix="xp-shadow-") as td:
            tdir = Path(td)
            pat_db = tdir / "pattern_ledger.db"
            _init_pattern_db(pat_db)
            shadow_log = tdir / "xp_shadow_observations.jsonl"

            skel_git = ptg._xp_canonical_skeleton(
                "run_command",
                {"CommandLine": "git status --short"},
                {"cwd": "/home/lucas/Desktop/front burner/repos/whitemagic-agy-kit"},
                ["git status --short"],
            )
            skel_dyn = ptg._xp_canonical_skeleton(
                "run_command",
                {"CommandLine": "bash -c 'echo ok'"},
                {"cwd": "/tmp"},
                ["bash -c 'echo ok'"],
            )
            con = sqlite3.connect(pat_db)
            con.execute(
                "INSERT INTO patterns VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("hydrogen-builder", skel_git["pattern_hash"], "run_command", "git", "status --short", "repo_workspace", 0, 0, "small(<1KB)", 20.0, 1.0, 15, 3, 0),
            )
            con.execute(
                "INSERT INTO patterns VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("hydrogen-builder", skel_dyn["pattern_hash"], "run_command", "bash", "-c", "tmp_scratch", 0, 0, "small(<1KB)", 200.0, 1.0, 200, 10, 0),
            )
            con.commit()
            con.close()

            prev_dir = os.environ.get("WM_LAKSHMI_DIR")
            prev_log = os.environ.get("WM_XP_SHADOW_LOG")
            try:
                os.environ["WM_LAKSHMI_DIR"] = str(tdir)
                os.environ["WM_XP_SHADOW_LOG"] = str(shadow_log)

                rec_git = ptg._record_xp_shadow_observation(
                    "run_command",
                    {"CommandLine": "git status --short"},
                    {"cwd": "/home/lucas/Desktop/front burner/repos/whitemagic-agy-kit", "conversationId": "s1"},
                    ["git status --short"],
                )
                self.assertIsNotNone(rec_git)
                assert rec_git is not None
                self.assertEqual(rec_git["lane"], "green")
                self.assertLess(rec_git["s_score"], 0.30)

                rec_dyn = ptg._record_xp_shadow_observation(
                    "run_command",
                    {"CommandLine": "bash -c 'echo ok'"},
                    {"cwd": "/tmp", "conversationId": "s1"},
                    ["bash -c 'echo ok'"],
                )
                self.assertIsNotNone(rec_dyn)
                assert rec_dyn is not None
                self.assertTrue(rec_dyn["non_promotable"])
                self.assertEqual(rec_dyn["lane"], "amber")
            finally:
                if prev_dir is None:
                    os.environ.pop("WM_LAKSHMI_DIR", None)
                else:
                    os.environ["WM_LAKSHMI_DIR"] = prev_dir
                if prev_log is None:
                    os.environ.pop("WM_XP_SHADOW_LOG", None)
                else:
                    os.environ["WM_XP_SHADOW_LOG"] = prev_log

    def test_hard_guards_remain_intact_and_shadow_p95_under_3ms(self) -> None:
        ptg = _load_guard()
        with tempfile.TemporaryDirectory(prefix="xp-bench-") as td:
            tdir = Path(td)
            pat_db = tdir / "pattern_ledger.db"
            _init_pattern_db(pat_db)
            shadow_log = tdir / "xp_shadow_observations.jsonl"

            # Verify RED_LANE=HOLD still blocks before shadow logging
            env = {
                **os.environ,
                "RED_LANE": "HOLD",
                "WM_LAKSHMI_DIR": str(tdir),
                "WM_XP_SHADOW_LOG": str(shadow_log),
                "WM_TRICAMERAL_AMBIENT_OFF": "1",
            }
            p = subprocess.run(
                [sys.executable, "-S", "-B", str(GUARD)],
                input=json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "git push origin main"}}}),
                capture_output=True,
                text=True,
                env=env,
                timeout=5,
                check=False,
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            out = json.loads(p.stdout)
            self.assertEqual(out.get("decision"), "force_ask")
            self.assertFalse(shadow_log.exists(), "Hard-blocked RED_LANE call must NOT reach shadow logger")

            prev_dir = os.environ.get("WM_LAKSHMI_DIR")
            prev_log = os.environ.get("WM_XP_SHADOW_LOG")
            try:
                os.environ["WM_LAKSHMI_DIR"] = str(tdir)
                os.environ["WM_XP_SHADOW_LOG"] = str(shadow_log)
                # Warmup builds mtime-keyed prior cache
                ptg._record_xp_shadow_observation("run_command", {"CommandLine": "git status --short"}, {"cwd": "/repo"}, ["git status --short"])
                times = []
                for i in range(100):
                    cmd = "git status --short" if i % 2 == 0 else "pytest tests/test_xp_shadow_guard.py -q"
                    t0 = time.perf_counter()
                    ptg._record_xp_shadow_observation("run_command", {"CommandLine": cmd}, {"cwd": str(KIT), "conversationId": "bench"}, [cmd])
                    times.append((time.perf_counter() - t0) * 1000.0)
                times.sort()
                p95 = times[int(0.95 * (len(times) - 1))]
                self.assertLess(p95, 3.0, f"Shadow logger p95={p95:.3f}ms >= 3.0ms")
            finally:
                if prev_dir is None:
                    os.environ.pop("WM_LAKSHMI_DIR", None)
                else:
                    os.environ["WM_LAKSHMI_DIR"] = prev_dir
                if prev_log is None:
                    os.environ.pop("WM_XP_SHADOW_LOG", None)
                else:
                    os.environ["WM_XP_SHADOW_LOG"] = prev_log


if __name__ == "__main__":
    unittest.main()
