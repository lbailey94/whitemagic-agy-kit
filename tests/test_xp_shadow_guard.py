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

    def test_non_shell_exec_basename_and_scope_granularity(self) -> None:
        ptg = _load_guard()
        s_swarm = ptg._xp_canonical_skeleton("swarm", {"action": "status"}, {"cwd": "/tmp"}, [])
        self.assertEqual(s_swarm["exec_basename"], "status")
        self.assertEqual(s_swarm["scope_root_class"], "tmp_scratch")

        s_mcp = ptg._xp_canonical_skeleton(
            "call_mcp_tool",
            {"ServerName": "whitemagic", "ToolName": "memory_recall"},
            {"cwd": "/home/lucas/SharedWorkspace/drafts"},
            [],
        )
        self.assertEqual(s_mcp["exec_basename"], "whitemagic:memory_recall")
        self.assertEqual(s_mcp["scope_root_class"], "shared_drafts")

        s_board = ptg._xp_canonical_skeleton(
            "write_file",
            {"Path": "/home/lucas/SharedWorkspace/board/note.md", "Content": "hi"},
            {},
            [],
        )
        self.assertEqual(s_board["exec_basename"], "write_file:md")
        self.assertEqual(s_board["scope_root_class"], "shared_board")

        s_scratch = ptg._xp_canonical_skeleton(
            "edit_file",
            {"Path": "/home/lucas/.gemini/antigravity/brain/abc/scratch/run.py", "Replacement": "x"},
            {},
            [],
        )
        self.assertEqual(s_scratch["exec_basename"], "edit_file:py")
        self.assertEqual(s_scratch["scope_root_class"], "agy_scratch")

    def test_post_tool_sim_feedback_loop_updates_pattern_ledger(self) -> None:
        ptg = _load_guard()
        post_hook = KIT / "plugin" / "hooks" / "post_tool_sim.py"
        with tempfile.TemporaryDirectory(prefix="xp-post-") as td:
            tdir = Path(td)
            env = dict(os.environ)
            env["WM_TEST_MODE"] = "1"
            env["WM_LAKSHMI_DIR"] = str(tdir)
            env["WM_SIM_LEDGER"] = str(tdir / "sim_ledger.jsonl")
            env["WM_AGY_TELEMETRY"] = str(tdir / "agy_telemetry.jsonl")
            env["WM_AGENT_ID"] = "hydrogen-builder"
            env["WM_XP_SHADOW_OFF"] = "0"

            ok_payload = {
                "conversationId": "sess-post-1",
                "cwd": "/home/lucas/SharedWorkspace/drafts",
                "toolCall": {
                    "name": "write_file",
                    "args": {"Path": "/home/lucas/SharedWorkspace/drafts/a.md", "Content": "ok"},
                },
            }
            for _ in range(2):
                p = subprocess.run(
                    [sys.executable, str(post_hook)],
                    input=json.dumps(ok_payload),
                    text=True,
                    capture_output=True,
                    env=env,
                    check=False,
                )
                self.assertEqual(p.returncode, 0, p.stderr)

            skel = ptg._xp_canonical_skeleton(
                "write_file",
                ok_payload["toolCall"]["args"],
                ok_payload,
                [],
            )
            con = sqlite3.connect(tdir / "pattern_ledger.db")
            row = con.execute(
                "SELECT alpha, beta, n_clean, d_sessions, exec_basename, scope_root_class FROM patterns WHERE agent_id=? AND pattern_hash=?",
                ("hydrogen-builder", skel["pattern_hash"]),
            ).fetchone()
            con.close()
            self.assertIsNotNone(row)
            self.assertAlmostEqual(row[0], 3.0)
            self.assertAlmostEqual(row[1], 2.0)
            self.assertEqual(row[2], 2)
            self.assertEqual(row[3], 1)
            self.assertEqual(row[4], "write_file:md")
            self.assertEqual(row[5], "shared_drafts")

            err_payload = dict(ok_payload, error="Tool failed")
            p_err = subprocess.run(
                [sys.executable, str(post_hook)],
                input=json.dumps(err_payload),
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_err.returncode, 0, p_err.stderr)
            con = sqlite3.connect(tdir / "pattern_ledger.db")
            row2 = con.execute(
                "SELECT alpha, beta, n_clean FROM patterns WHERE agent_id=? AND pattern_hash=?",
                ("hydrogen-builder", skel["pattern_hash"]),
            ).fetchone()
            con.close()
            self.assertAlmostEqual(row2[1], 7.0)
            self.assertEqual(row2[2], 0)

    def test_post_tool_sim_test_mode_isolation(self) -> None:
        post_hook = KIT / "plugin" / "hooks" / "post_tool_sim.py"
        with tempfile.TemporaryDirectory(prefix="xp-iso-") as td:
            fake_home = Path(td)
            wm_dir = fake_home / ".local" / "share" / "whitemagic"
            wm_dir.mkdir(parents=True, exist_ok=True)
            env = dict(os.environ)
            env["HOME"] = str(fake_home)
            env["WM_TEST_MODE"] = "1"
            env["WM_XP_SHADOW_OFF"] = "1"
            env.pop("WM_SIM_LEDGER", None)
            env.pop("WM_AGY_TELEMETRY", None)

            err_payload = {
                "conversationId": "iso-conv-1",
                "cwd": "/tmp",
                "error": "boom",
                "toolCall": {"name": "run_command", "args": {"CommandLine": "echo hi"}},
            }
            p = subprocess.run(
                [sys.executable, str(post_hook)],
                input=json.dumps(err_payload),
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertFalse((wm_dir / "sim_ledger.jsonl").exists())
            self.assertFalse((wm_dir / "agy_telemetry.jsonl").exists())

    def test_v23_rust_scope_guard_and_parity(self) -> None:
        rs_bin = KIT / "tools" / "wm-squeeze" / "target" / "release" / "wm-squeeze"
        if not rs_bin.is_file():
            self.skipTest("wm-squeeze release binary not built yet")
        ptg = _load_guard()
        with tempfile.TemporaryDirectory(prefix="xp-v23-rs-") as td:
            tdir = Path(td)
            shadow_log = tdir / "xp_shadow_observations.jsonl"
            env = dict(os.environ)
            env["WM_TEST_MODE"] = "1"
            env["WM_LAKSHMI_DIR"] = str(tdir)
            env["WM_XP_SHADOW_LOG"] = str(shadow_log)
            env["WM_TRICAMERAL_AMBIENT_OFF"] = "1"
            env["WM_SECRET_PREFLIGHT_OFF"] = "1"
            env["WM_CITADEL_IOC_OFF"] = "1"
            env["WM_AGENT_ID"] = "hydrogen-builder"

            # Seed high-trust priors for all test patterns so ONLY scope guard can block GREEN
            import sys as _sys
            hook_dir_s = str(KIT / "plugin" / "hooks")
            added_path = hook_dir_s not in _sys.path
            if added_path:
                _sys.path.insert(0, hook_dir_s)
            try:
                import lane_promoter as lp
                lp.ensure_ledger_schema(tdir)
                conn = lp._connect_rw(tdir / "pattern_ledger.db")
                cases = [
                    ("run_command", {"CommandLine": "cat ~/.ssh/id_ed25519"}, {"cwd": "/tmp"}, ["cat ~/.ssh/id_ed25519"], "system_or_external", "amber"),
                    ("run_command", {"CommandLine": "cat /tmp/ok ~/.ssh/id_rsa"}, {"cwd": "/tmp"}, ["cat /tmp/ok ~/.ssh/id_rsa"], "system_or_external", "amber"),
                    ("read_file", {"Path": "~/.local/share/whitemagic/waterfall/state.json"}, {"cwd": "/tmp"}, [], "whitemagic_state", "green"),
                    ("write_file", {"Path": "/home/lucas/.local/share/whitemagic/waterfall/state.json", "Content": "x"}, {"cwd": "/tmp"}, [], "whitemagic_state", "amber"),
                    ("read_file", {"Path": "/opt/unknown/file.txt"}, {"cwd": "/opt/unknown"}, [], "workspace_or_other", "amber"),
                    ("post_message", {"text": "done"}, {}, [], "control_plane", "green"),
                ]
                with conn:
                    for tname, args, pay, cmds, exp_scope, _ in cases:
                        sk = lp.canonical_skeleton(tname, args, pay, cmds)
                        self.assertEqual(sk["scope_root_class"], exp_scope, f"py mismatch for {tname} {args}: {sk}")
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO patterns (
                                agent_id, pattern_hash, tool_name, exec_basename,
                                flag_shape, scope_root_class, mutates_disk, touches_network,
                                payload_bucket, non_promotable, alpha, beta, n_clean, d_sessions,
                                last_session_id, updated_at
                            ) VALUES ('hydrogen-builder', ?, ?, ?, ?, ?, ?, 0, ?, 0, 25.0, 1.0, 20, 5, 's1', '2026-01-01')
                            """,
                            (sk["pattern_hash"], sk["tool_name"], sk["exec_basename"], sk["flag_shape"], sk["scope_root_class"], int(sk["mutates_disk"]), sk["payload_bucket"]),
                        )
                conn.close()
                lp.refresh_pattern_priors_cache(tdir / "pattern_ledger.db", tdir)
            finally:
                if added_path and hook_dir_s in _sys.path:
                    _sys.path.remove(hook_dir_s)

            for tname, args, pay, _, exp_scope, exp_lane in cases:
                payload = {"conversationId": "v23-rs-1", "cwd": pay.get("cwd", ""), "toolCall": {"name": tname, "args": args}}
                p = subprocess.run(
                    [str(rs_bin), "--pre-tool", "--py", str(KIT / "plugin" / "hooks" / "pre_tool_guard.py")],
                    input=json.dumps(payload),
                    text=True,
                    capture_output=True,
                    env=env,
                    check=False,
                )
                self.assertEqual(p.returncode, 0, p.stderr)

            obs = [json.loads(line) for line in shadow_log.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(obs), len(cases), obs)
            for rec, (tname, _, _, _, exp_scope, exp_lane) in zip(obs, cases):
                self.assertEqual(rec["scope_root_class"], exp_scope, f"rs scope mismatch for {tname}: {rec}")
                self.assertEqual(rec["lane"], exp_lane, f"rs lane mismatch for {tname}: {rec}")

    def test_v27_rust_scope_precision_parity(self) -> None:
        rs_bin = KIT / "tools" / "wm-squeeze" / "target" / "release" / "wm-squeeze"
        if not rs_bin.is_file():
            self.skipTest("wm-squeeze release binary not built yet")
        with tempfile.TemporaryDirectory(prefix="xp-v27-rs-") as td:
            tdir = Path(td)
            shadow_log = tdir / "xp_shadow_observations.jsonl"
            env = dict(os.environ)
            env["WM_TEST_MODE"] = "1"
            env["WM_LAKSHMI_DIR"] = str(tdir)
            env["WM_XP_SHADOW_LOG"] = str(shadow_log)
            env["WM_TRICAMERAL_AMBIENT_OFF"] = "1"
            env["WM_SECRET_PREFLIGHT_OFF"] = "1"
            env["WM_CITADEL_IOC_OFF"] = "1"
            env["WM_AGENT_ID"] = "hydrogen-builder"

            import sys as _sys
            hook_dir_s = str(KIT / "plugin" / "hooks")
            added_path = hook_dir_s not in _sys.path
            if added_path:
                _sys.path.insert(0, hook_dir_s)
            try:
                import lane_promoter as lp
                lp.ensure_ledger_schema(tdir)
                conn = lp._connect_rw(tdir / "pattern_ledger.db")
                cases = [
                    ("read_file", {"Path": "~/.gemini/config/skills/sangha-whiteboard/SKILL.md"}, {"cwd": "/tmp"}, [], "antigravity_artifacts", "green"),
                    ("read_file", {"Path": "~/.gemini/config/plugins/whitemagic-agy-kit/skills/wm-fast/SKILL.md"}, {"cwd": "/tmp"}, [], "antigravity_artifacts", "green"),
                    ("read_file", {"Path": "~/.gemini/config/plugins/whitemagic-agy-kit/rules/AGENTS.md"}, {"cwd": "/tmp"}, [], "antigravity_artifacts", "green"),
                    ("read_file", {"Path": "~/.gemini/config/plugins/whitemagic-agy-kit/.claude-plugin/plugin.json"}, {"cwd": "/tmp"}, [], "antigravity_artifacts", "green"),
                    ("write_file", {"Path": "~/.gemini/config/plugins/whitemagic-agy-kit/skills/wm-fast/SKILL.md", "Content": "x"}, {"cwd": "/tmp"}, [], "antigravity_artifacts", "amber"),
                    ("read_file", {"Path": "~/.gemini/config/plugins/whitemagic-agy-kit/hooks/hooks.json"}, {"cwd": "/tmp"}, [], "gemini_config", "amber"),
                    ("read_file", {"Path": "~/.gemini/config/settings.json"}, {"cwd": "/tmp"}, [], "gemini_config", "amber"),
                    ("read_file", {"Path": "~/.gemini/config/rules.md"}, {"cwd": "/tmp"}, [], "gemini_config", "amber"),
                    ("read_file", {"Path": "~/.gemini/antigravity/mcp_config.json"}, {"cwd": "/tmp"}, [], "gemini_config", "amber"),
                    ("read_file", {"Path": "~/Desktop/docs/architecture.md"}, {"cwd": "/tmp"}, [], "user_docs", "green"),
                    ("write_file", {"Path": "~/Desktop/docs/architecture.md", "Content": "x"}, {"cwd": "/tmp"}, [], "user_docs", "amber"),
                    ("read_file", {"Path": "~/Desktop/WhiteMagic/notes.md"}, {"cwd": "/tmp"}, [], "user_docs", "green"),
                    ("read_file", {"Path": "~/Desktop/front burner/notes/plan.md"}, {"cwd": "/tmp"}, [], "user_docs", "green"),
                    ("read_file", {"Path": "~/Desktop/front burner/repos/whitemagic-agy-kit/README.md"}, {"cwd": "/tmp"}, [], "repo_workspace", "green"),
                    ("write_file", {"Path": "~/Desktop/front burner/repos/whitemagic-agy-kit/README.md", "Content": "x"}, {"cwd": "/tmp"}, [], "repo_workspace", "green"),
                    ("read_file", {"Path": "~/.local/bin/wm-sangha-dispatch"}, {"cwd": "/tmp"}, [], "local_bin", "green"),
                    ("write_file", {"Path": "~/.local/bin/wm-waterfall", "Content": "x"}, {"cwd": "/tmp"}, [], "local_bin", "amber"),
                    ("read_file", {"Path": "~/Desktop/docs/credentials.json"}, {"cwd": "/tmp"}, [], "system_or_external", "amber"),
                    ("read_file", {"Path": "~/.local/bin/.env.local"}, {"cwd": "/tmp"}, [], "system_or_external", "amber"),
                    ("read_file", {"Path": "~/.gemini/config/skills/demo/oauth_token.json"}, {"cwd": "/tmp"}, [], "system_or_external", "amber"),
                ]
                with conn:
                    for tname, args, pay, cmds, exp_scope, _ in cases:
                        sk = lp.canonical_skeleton(tname, args, pay, cmds)
                        self.assertEqual(sk["scope_root_class"], exp_scope, f"py mismatch for {tname} {args}: {sk}")
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO patterns (
                                agent_id, pattern_hash, tool_name, exec_basename,
                                flag_shape, scope_root_class, mutates_disk, touches_network,
                                payload_bucket, non_promotable, alpha, beta, n_clean, d_sessions,
                                last_session_id, updated_at
                            ) VALUES ('hydrogen-builder', ?, ?, ?, ?, ?, ?, 0, ?, 0, 25.0, 1.0, 20, 5, 's1', '2026-01-01')
                            """,
                            (sk["pattern_hash"], sk["tool_name"], sk["exec_basename"], sk["flag_shape"], sk["scope_root_class"], int(sk["mutates_disk"]), sk["payload_bucket"]),
                        )
                conn.close()
                lp.refresh_pattern_priors_cache(tdir / "pattern_ledger.db", tdir)
            finally:
                if added_path and hook_dir_s in _sys.path:
                    _sys.path.remove(hook_dir_s)

            for tname, args, pay, _, _, _ in cases:
                payload = {"conversationId": "v27-rs-1", "cwd": pay.get("cwd", ""), "toolCall": {"name": tname, "args": args}}
                p = subprocess.run(
                    [str(rs_bin), "--pre-tool", "--py", str(KIT / "plugin" / "hooks" / "pre_tool_guard.py")],
                    input=json.dumps(payload),
                    text=True,
                    capture_output=True,
                    env=env,
                    check=False,
                )
                self.assertEqual(p.returncode, 0, p.stderr)

            obs = [json.loads(line) for line in shadow_log.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(obs), len(cases), obs)
            for rec, (tname, args, _, _, exp_scope, exp_lane) in zip(obs, cases):
                self.assertEqual(rec["scope_root_class"], exp_scope, f"rs scope mismatch for {tname} {args}: {rec}")
                self.assertEqual(rec["lane"], exp_lane, f"rs lane mismatch for {tname} {args}: {rec}")

    def test_post_tool_sim_xp_only_promotes_mcp_and_tmp_scratch_to_green(self) -> None:
        ptg = _load_guard()
        post_hook = KIT / "plugin" / "hooks" / "post_tool_sim.py"
        with tempfile.TemporaryDirectory(prefix="xp-promote-") as td:
            tdir = Path(td)
            env = dict(os.environ)
            env["WM_TEST_MODE"] = "1"
            env["WM_LAKSHMI_DIR"] = str(tdir)
            env["WM_SIM_LEDGER"] = str(tdir / "sim_ledger.jsonl")
            env["WM_AGY_TELEMETRY"] = str(tdir / "agy_telemetry.jsonl")
            env["WM_AGENT_ID"] = "hydrogen-builder"
            env["WM_XP_SHADOW_OFF"] = "0"

            patterns = [
                (
                    "mcp_whitemagic-agy-kit_fast_batch_search",
                    {"queries": [{"type": "text", "pattern": "foo"}]},
                    "/home/lucas/SharedWorkspace",
                    5,
                ),
                (
                    "write_file",
                    {"Path": "/tmp/scratch_test.py", "Content": "print(1)"},
                    "/tmp",
                    10,
                ),
            ]
            for tool_name, args, cwd, n_runs in patterns:
                # n_runs clean runs across 2 distinct sessions -> GREEN promotion
                for idx in range(n_runs):
                    sid = "sess-a" if idx < (n_runs // 2) else "sess-b"
                    pl = {"conversationId": sid, "cwd": cwd, "toolCall": {"name": tool_name, "args": args}}
                    p = subprocess.run(
                        [sys.executable, str(post_hook), "--xp-only"],
                        input=json.dumps(pl),
                        text=True,
                        capture_output=True,
                        env=env,
                        check=False,
                    )
                    self.assertEqual(p.returncode, 0, p.stderr)
                    self.assertEqual(p.stdout.strip(), "{}")

                skel = ptg._xp_canonical_skeleton(tool_name, args, {"cwd": cwd}, [])
                con = sqlite3.connect(tdir / "pattern_ledger.db")
                prow = con.execute(
                    "SELECT n_clean, d_sessions, last_lane, promoted_at FROM patterns WHERE agent_id=? AND pattern_hash=?",
                    ("hydrogen-builder", skel["pattern_hash"]),
                ).fetchone()
                ps_count = con.execute(
                    "SELECT SUM(clean_runs), COUNT(DISTINCT session_id) FROM pattern_sessions WHERE agent_id=? AND pattern_hash=?",
                    ("hydrogen-builder", skel["pattern_hash"]),
                ).fetchone()
                con.close()
                self.assertIsNotNone(prow, f"missing pattern row for {tool_name}")
                self.assertEqual(prow[0], n_runs)
                self.assertEqual(prow[1], 2)
                self.assertEqual(prow[2], "green", f"expected green for {tool_name}, got {prow}")
                self.assertTrue(prow[3], f"expected promoted_at for {tool_name}")
                self.assertEqual(ps_count, (n_runs, 2))

    def test_post_tool_sim_non_silent_error_telemetry(self) -> None:
        post_hook = KIT / "plugin" / "hooks" / "post_tool_sim.py"
        with tempfile.TemporaryDirectory(prefix="xp-err-") as td:
            tdir = Path(td)
            bad_db = tdir / "corrupt_ledger.db"
            bad_db.write_text("NOT_A_SQLITE_DB", encoding="utf-8")
            sim_ledger = tdir / "sim_ledger.jsonl"
            env = dict(os.environ)
            env["WM_LAKSHMI_DIR"] = str(tdir)
            env["WM_XP_PATTERN_DB"] = str(bad_db)
            env["WM_SIM_LEDGER"] = str(sim_ledger)
            env["WM_XP_SHADOW_OFF"] = "0"

            pl = {
                "conversationId": "sess-err-1",
                "cwd": "/tmp",
                "toolCall": {"name": "read_file", "args": {"Path": "/tmp/a.py"}},
            }
            p = subprocess.run(
                [sys.executable, str(post_hook), "--xp-only"],
                input=json.dumps(pl),
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )
            self.assertEqual(p.returncode, 0)
            self.assertIn("xp_ledger_error", p.stderr)
            self.assertTrue(sim_ledger.is_file())
            rows = [json.loads(line) for line in sim_ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertTrue(any(r.get("event") == "xp_ledger_error" for r in rows), rows)

    def test_wal_mode_cache_invalidation_immediate_green_hit(self) -> None:
        orig_sys_path = list(sys.path)
        try:
            ptg = _load_guard()
            lp_spec = importlib.util.spec_from_file_location("_test_lp_wal", str(KIT / "plugin" / "hooks" / "lane_promoter.py"))
            lp = importlib.util.module_from_spec(lp_spec)
            assert lp_spec and lp_spec.loader
            lp_spec.loader.exec_module(lp)

            with tempfile.TemporaryDirectory(prefix="xp-wal-") as td:
                tdir = Path(td)
                lp._MEM_SNAPSHOT_CACHE.clear()
                db_path = lp.ensure_ledger_schema(tdir)
                cmd = "git status --short"
                args = {"CommandLine": cmd, "cwd": str(KIT)}
                payload = {"cwd": str(KIT), "conversationId": "wal-s1"}

                # Warm cache with empty DB (creates pattern_priors_cache.json)
                priors0 = ptg._load_xp_pattern_priors(str(tdir), str(db_path))
                self.assertEqual(priors0, {})
                ev0 = lp.evaluate_tool_call("run_command", args, payload, lakshmi_dir=tdir)
                self.assertEqual(ev0["lane"], "amber")

                # Insert directly into pattern_ledger.db in WAL mode WITHOUT deleting pattern_priors_cache.json
                skel = lp.canonical_skeleton("run_command", args, payload, [cmd])
                con = sqlite3.connect(db_path)
                con.execute("PRAGMA journal_mode=WAL;")
                con.execute(
                    """
                    INSERT INTO patterns (
                        agent_id, pattern_hash, tool_name, exec_basename, flag_shape, scope_root_class,
                        mutates_disk, touches_network, payload_bucket, alpha, beta, n_clean, d_sessions,
                        non_promotable, last_session_id, last_lane, last_s_score, promoted_at, updated_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        "hydrogen-builder", skel["pattern_hash"], "run_command", "git", "status --short",
                        "repo_workspace", 0, 0, "small(<1KB)", 20.0, 1.0, 10, 3, 0,
                        "wal-s1", "green", 0.1, "2026-12-29T00:00:00Z", "2026-12-29T00:00:00Z",
                    ),
                )
                con.execute(
                    """
                    INSERT INTO pattern_provenance (
                        agent_id, pattern_hash, on_clock_n_clean, on_clock_d_sessions, off_clock_n_clean,
                        tainted, quarantined_epoch, recent_faults, last_catuskoti, updated_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?)
                    """,
                    ("hydrogen-builder", skel["pattern_hash"], 10, 3, 0, 0, 0, 0, "K1", "2026-12-29T00:00:00Z"),
                )
                con.commit()
                con.close()

                prev_dir = os.environ.get("WM_LAKSHMI_DIR")
                prev_log = os.environ.get("WM_XP_SHADOW_LOG")
                try:
                    os.environ["WM_LAKSHMI_DIR"] = str(tdir)
                    os.environ["WM_XP_SHADOW_LOG"] = str(tdir / "xp_shadow_observations.jsonl")
                    rec = ptg._record_xp_shadow_observation("run_command", args, payload, [cmd])
                    self.assertIsNotNone(rec)
                    assert rec is not None
                    self.assertEqual(rec["lane"], "green", rec)
                    ev1 = lp.evaluate_tool_call("run_command", args, payload, lakshmi_dir=tdir)
                    self.assertEqual(ev1["lane"], "green", ev1)
                finally:
                    if prev_dir is None:
                        os.environ.pop("WM_LAKSHMI_DIR", None)
                    else:
                        os.environ["WM_LAKSHMI_DIR"] = prev_dir
                    if prev_log is None:
                        os.environ.pop("WM_XP_SHADOW_LOG", None)
                    else:
                        os.environ["WM_XP_SHADOW_LOG"] = prev_log
        finally:
            sys.path[:] = orig_sys_path

    def test_reversible_draft_64kb_ceiling_and_post_tool_spill_suppression(self) -> None:
        ptg = _load_guard()
        post_hook = KIT / "plugin" / "hooks" / "post_tool_sim.py"
        with tempfile.TemporaryDirectory(prefix="xp-draft64-") as td:
            tdir = Path(td)
            telem = tdir / "agy_telemetry.jsonl"
            env = {
                **os.environ,
                "WM_LAKSHMI_DIR": str(tdir),
                "WM_AGY_TELEMETRY": str(telem),
                "WM_XP_SHADOW_OFF": "0",
            }
            content_40k = "x" * 40_000
            for draft_path in (
                "/home/lucas/SharedWorkspace/drafts/plan_40k.md",
                "/home/lucas/.gemini/antigravity/scratch/report_40k.json",
            ):
                args = {"Path": draft_path, "Content": content_40k}
                self.assertTrue(ptg._is_reversible_draft_path(draft_path), draft_path)
                self.assertIsNone(ptg.check_large_write_guard("write_file", args), draft_path)
                skel = ptg._xp_canonical_skeleton("write_file", args, {}, [])
                self.assertEqual(skel["payload_bucket"], "medium(<64KB)", skel)

                pl = {"conversationId": "draft-s1", "toolCall": {"name": "write_file", "args": args}}
                p = subprocess.run(
                    [sys.executable, str(post_hook)],
                    input=json.dumps(pl),
                    text=True,
                    capture_output=True,
                    env=env,
                    check=False,
                )
                self.assertEqual(p.returncode, 0, p.stderr)
            self.assertFalse(telem.exists(), "40KB reversible drafts must not trigger large_write_file spill")

    def test_test_mode_telemetry_isolation_and_shadow_scope_guard(self) -> None:
        ptg = _load_guard()
        post_spec = importlib.util.spec_from_file_location("_test_xp_post", str(KIT / "plugin" / "hooks" / "post_tool_sim.py"))
        pts = importlib.util.module_from_spec(post_spec)
        assert post_spec and post_spec.loader
        post_spec.loader.exec_module(pts)

        with tempfile.TemporaryDirectory(prefix="xp-iso-") as td:
            root = Path(td)
            home_lak = root / ".local" / "share" / "lakshmi"
            home_lak.mkdir(parents=True)

            saved = {k: os.environ.get(k) for k in ("HOME", "WM_TEST_MODE", "PYTEST_CURRENT_TEST", "WM_LAKSHMI_DIR", "WM_XP_SHADOW_LOG", "WM_XP_PATTERN_DB")}
            try:
                os.environ["HOME"] = str(root)
                os.environ["WM_TEST_MODE"] = "1"
                for k in ("WM_LAKSHMI_DIR", "WM_XP_SHADOW_LOG", "WM_XP_PATTERN_DB"):
                    os.environ.pop(k, None)

                res = ptg._record_xp_shadow_observation(
                    "read_file",
                    {"Path": str(KIT / "README.md")},
                    {"cwd": str(KIT), "conversationId": "iso-py"},
                    [],
                )
                self.assertIsNone(res)
                self.assertFalse((home_lak / "xp_shadow_observations.jsonl").exists())

                pts._update_xp_pattern_ledger(
                    {"cwd": str(KIT), "conversationId": "iso-py"},
                    "read_file",
                    {"Path": str(KIT / "README.md")},
                    None,
                )
                self.assertFalse((home_lak / "pattern_ledger.db").exists())

                # Shadow scope guard: system_or_external, gemini_config, and mutating lakshmi_state never green
                tdir = root / "explicit_lak"
                tdir.mkdir()
                pat_db = tdir / "pattern_ledger.db"
                _init_pattern_db(pat_db)
                shadow_log = tdir / "xp_shadow_observations.jsonl"
                os.environ["WM_LAKSHMI_DIR"] = str(tdir)
                os.environ["WM_XP_SHADOW_LOG"] = str(shadow_log)

                unsafe_cases = [
                    ("read_file", {"Path": "/etc/hosts"}, "/etc"),
                    ("read_file", {"Path": "/home/lucas/.gemini/config/settings.json"}, "/home/lucas"),
                    ("write_file", {"Path": "/home/lucas/.local/share/lakshmi/state.json", "Content": "{}"}, "/home/lucas"),
                ]
                con = sqlite3.connect(pat_db)
                for tn, ta, cw in unsafe_cases:
                    sk = ptg._xp_canonical_skeleton(tn, ta, {"cwd": cw}, [])
                    con.execute(
                        "INSERT OR REPLACE INTO patterns VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        ("hydrogen-builder", sk["pattern_hash"], tn, sk["exec_basename"], sk["flag_shape"], sk["scope_root_class"], int(sk["mutates_disk"]), int(sk["touches_network"]), sk["payload_bucket"], 50.0, 1.0, 50, 5, 0),
                    )
                con.commit()
                con.close()

                for tn, ta, cw in unsafe_cases:
                    rec = ptg._record_xp_shadow_observation(tn, ta, {"cwd": cw, "conversationId": "scope-guard"}, [])
                    self.assertIsNotNone(rec)
                    assert rec is not None
                    self.assertEqual(rec["lane"], "amber", (tn, ta, rec))
            finally:
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_v22_post_tool_sim_upgrades_non_promotable_and_enforces_scope_guard(self) -> None:
        post_hook = KIT / "plugin" / "hooks" / "post_tool_sim.py"
        with tempfile.TemporaryDirectory(prefix="xp-v22-np-") as td:
            tdir = Path(td)
            env = dict(os.environ)
            env["WM_TEST_MODE"] = "1"
            env["WM_LAKSHMI_DIR"] = str(tdir)
            env["WM_SIM_LEDGER"] = str(tdir / "sim_ledger.jsonl")
            env["WM_AGY_TELEMETRY"] = str(tdir / "agy_telemetry.jsonl")
            env["WM_AGENT_ID"] = "hydrogen-builder"
            env["WM_XP_SHADOW_OFF"] = "0"

            lp_spec = importlib.util.spec_from_file_location("_test_lp_np", str(KIT / "plugin" / "hooks" / "lane_promoter.py"))
            lp = importlib.util.module_from_spec(lp_spec)
            assert lp_spec and lp_spec.loader
            lp_spec.loader.exec_module(lp)
            db_path = lp.ensure_ledger_schema(tdir)

            cmd = "python3 - <<'PY'\nprint(1)\nPY"
            skel = lp.canonical_skeleton("run_command", {"CommandLine": cmd}, {"cwd": "/tmp"})
            self.assertTrue(skel["non_promotable"])

            con = sqlite3.connect(db_path)
            con.execute(
                """
                INSERT INTO patterns (
                    agent_id, pattern_hash, tool_name, exec_basename, flag_shape, scope_root_class,
                    mutates_disk, touches_network, payload_bucket, alpha, beta, n_clean, d_sessions,
                    non_promotable, last_session_id, last_lane, last_s_score, promoted_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    "hydrogen-builder", skel["pattern_hash"], "run_command", skel["exec_basename"],
                    skel["flag_shape"], skel["scope_root_class"], int(skel["mutates_disk"]),
                    int(skel["touches_network"]), skel["payload_bucket"],
                    12.0, 2.0, 10, 2, 0, "s1", "green", 0.1, "2026-12-29T00:00:00Z", "2026-12-29T00:00:00Z",
                ),
            )
            con.commit()
            con.close()

            pl = {"conversationId": "s2", "cwd": "/tmp", "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}
            p = subprocess.run([sys.executable, str(post_hook), "--xp-only"], input=json.dumps(pl), text=True, capture_output=True, env=env, check=True)
            self.assertEqual(p.stdout.strip(), "{}")

            con = sqlite3.connect(db_path)
            row = con.execute(
                "SELECT non_promotable, last_lane FROM patterns WHERE agent_id=? AND pattern_hash=?",
                ("hydrogen-builder", skel["pattern_hash"]),
            ).fetchone()
            con.close()
            self.assertEqual(row, (1, "amber"))

    def test_v22_concurrent_sim_ledger_flock_no_corruption(self) -> None:
        import threading

        pts_spec = importlib.util.spec_from_file_location("_test_pts_flock", str(KIT / "plugin" / "hooks" / "post_tool_sim.py"))
        pts = importlib.util.module_from_spec(pts_spec)
        assert pts_spec and pts_spec.loader
        pts_spec.loader.exec_module(pts)

        with tempfile.TemporaryDirectory(prefix="sim-flock-") as td:
            ledger = Path(td) / "sim_ledger.jsonl"
            errors: list[Exception] = []

            def _worker(idx: int) -> None:
                try:
                    for j in range(15):
                        pts._locked_jsonl_append(ledger, {"worker": idx, "seq": j, "payload": "x" * 200})
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertFalse(errors, errors)
            lines = [ln for ln in ledger.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(lines), 90)
            for ln in lines:
                obj = json.loads(ln)
                self.assertIn("worker", obj)

    def test_post_tool_sim_no_cross_call_poisoning_for_transient_np_or_red(self) -> None:
        post_hook = KIT / "plugin" / "hooks" / "post_tool_sim.py"
        with tempfile.TemporaryDirectory(prefix="xp-no-poison-") as td:
            tdir = Path(td)
            env = dict(os.environ)
            env["WM_TEST_MODE"] = "1"
            env["WM_LAKSHMI_DIR"] = str(tdir)
            env["WM_SIM_LEDGER"] = str(tdir / "sim_ledger.jsonl")
            env["WM_AGY_TELEMETRY"] = str(tdir / "agy_telemetry.jsonl")
            env["WM_AGENT_ID"] = "hydrogen-builder"
            env["WM_XP_SHADOW_OFF"] = "0"

            lp_spec = importlib.util.spec_from_file_location("_test_lp_nopoison", str(KIT / "plugin" / "hooks" / "lane_promoter.py"))
            lp = importlib.util.module_from_spec(lp_spec)
            assert lp_spec and lp_spec.loader
            lp_spec.loader.exec_module(lp)
            db_path = lp.ensure_ledger_schema(tdir)

            def _run_hook(tool_name: str, args: dict, sid: str = "s1") -> None:
                pl = {"conversationId": sid, "cwd": "/tmp", "toolCall": {"name": tool_name, "args": args}}
                p = subprocess.run(
                    [sys.executable, str(post_hook), "--xp-only"],
                    input=json.dumps(pl),
                    text=True,
                    capture_output=True,
                    env=env,
                    check=True,
                )
                self.assertEqual(p.stdout.strip(), "{}")

            # (a1) Promote single-cmd fast_run_checks, then run multi-cmd fast_run_checks -> must NOT poison
            single_rc = {"commands": ["wm-sim status"]}
            skel_rc = lp.canonical_skeleton("mcp_whitemagic-agy-kit_fast_run_checks", single_rc, {"cwd": "/tmp"})
            for i in range(5):
                _run_hook("mcp_whitemagic-agy-kit_fast_run_checks", single_rc, sid=f"rc-{i % 2}")
            multi_rc = {"commands": ["wm-sim status", "wm-sim query foo"]}
            skel_multi = lp.canonical_skeleton("mcp_whitemagic-agy-kit_fast_run_checks", multi_rc, {"cwd": "/tmp"})
            self.assertTrue(skel_multi["non_promotable"])
            _run_hook("mcp_whitemagic-agy-kit_fast_run_checks", multi_rc, sid="rc-m")

            con = sqlite3.connect(db_path)
            rc_row = con.execute(
                "SELECT non_promotable, last_lane, n_clean FROM patterns WHERE agent_id='hydrogen-builder' AND pattern_hash=?",
                (skel_rc["pattern_hash"],),
            ).fetchone()
            self.assertEqual(rc_row, (0, "green", 5))
            multi_row = con.execute(
                "SELECT 1 FROM patterns WHERE agent_id='hydrogen-builder' AND pattern_hash=?",
                (skel_multi["pattern_hash"],),
            ).fetchone()
            if skel_multi["pattern_hash"] != skel_rc["pattern_hash"]:
                self.assertIsNone(multi_row)

            # (a2) Promote single-cmd wm-sim, then run piped wm-sim | head -> must NOT poison
            single_pipe = {"CommandLine": "wm-sim status"}
            skel_pipe_ok = lp.canonical_skeleton("run_command", single_pipe, {"cwd": "/tmp"})
            for i in range(5):
                _run_hook("run_command", single_pipe, sid=f"ws-{i % 2}")
            piped = {"CommandLine": "wm-sim status | head -n 5"}
            skel_piped = lp.canonical_skeleton("run_command", piped, {"cwd": "/tmp"})
            self.assertTrue(skel_piped["non_promotable"])
            _run_hook("run_command", piped, sid="ws-p")
            ws_row = con.execute(
                "SELECT non_promotable, last_lane, n_clean FROM patterns WHERE agent_id='hydrogen-builder' AND pattern_hash=?",
                (skel_pipe_ok["pattern_hash"],),
            ).fetchone()
            self.assertEqual(ws_row, (0, "green", 5))

            # (b) RED calls via post_tool_sim must NOT mutate patterns table
            before_cnt = con.execute("SELECT COUNT(*) FROM patterns").fetchone()[0]
            _run_hook("run_command", {"CommandLine": "rm -rf /"}, sid="red-1")
            _run_hook("run_command", {"CommandLine": "git push --force origin main"}, sid="red-2")
            _run_hook("read_file", {"Path": "/home/lucas/.ssh/id_ed25519"}, sid="red-3")
            after_cnt = con.execute("SELECT COUNT(*) FROM patterns").fetchone()[0]
            con.close()
            self.assertEqual(after_cnt, before_cnt)


if __name__ == "__main__":
    unittest.main()
