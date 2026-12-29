#!/usr/bin/env python3
"""Tests for the Work Efficiently serial-call guard & AGENTS.md audit."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
POST_PY = KIT / "plugin" / "hooks" / "post_tool_sim.py"
PRE_PY = KIT / "plugin" / "hooks" / "pre_tool_guard.py"
AGENTS_MD = KIT / "plugin" / "rules" / "AGENTS.md"
SQUEEZE_RELEASE = KIT / "tools" / "wm-squeeze" / "target" / "release" / "wm-squeeze"
SQUEEZE_DEBUG = KIT / "tools" / "wm-squeeze" / "target" / "debug" / "wm-squeeze"
VALID_AGY_PRETOOL_KEYS = {"decision", "reason", "overwrite", "permissionOverrides"}


def _squeeze_bin() -> Path:
    if SQUEEZE_RELEASE.is_file():
        return SQUEEZE_RELEASE
    if SQUEEZE_DEBUG.is_file():
        return SQUEEZE_DEBUG
    proc = subprocess.run(
        ["cargo", "build", "--release", "--manifest-path", str(KIT / "tools" / "wm-squeeze" / "Cargo.toml")],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return SQUEEZE_RELEASE


def _san_conv(cid: str) -> str:
    return "".join(c for c in cid if c.isascii() and (c.isalnum() or c in "_-"))[:20]


def _base_env(root: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    for k in (
        "WM_AGY_BENCH_VANILLA",
        "WM_SERIAL_GUARD_OFF",
        "WM_SERIAL_NOW_TS",
        "WM_SERIAL_COOLDOWN_SEC",
        "WM_SERIAL_STATE_DIR",
        "WM_MANDALA_GUARD",
    ):
        env.pop(k, None)
    env["WM_TEST_MODE"] = "1"
    env["WM_XP_SHADOW_OFF"] = "1"
    env["WM_SERIAL_STATE_DIR"] = str(root / "serialstate")
    env["WM_HOOK_STATE_DIR"] = str(root / "hookstate")
    env["WM_HANDOFF_CACHE_DIR"] = str(root / "hcache")
    env["WM_SIM_LEDGER"] = str(root / "sim_ledger.jsonl")
    env["WM_AGY_TELEMETRY"] = str(root / "agy_telemetry.jsonl")
    env["WM_SQUEEZE_NO_STATS"] = "1"
    env["WM_MANDALA_GUARD"] = "off"
    if extra:
        env.update(extra)
    return env


def _run_py_post(payload: dict, env: dict[str, str]) -> dict:
    proc = subprocess.run(
        [sys.executable, "-S", "-B", str(POST_PY)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=5,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def _run_rs_post(bin_path: Path, payload: dict, env: dict[str, str]) -> dict:
    proc = subprocess.run(
        [str(bin_path), "--post-tool"],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=5,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def _run_rs_pre(bin_path: Path, payload: dict, env: dict[str, str]) -> dict:
    proc = subprocess.run(
        [str(bin_path), "--pre-tool", "--py", str(PRE_PY)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=5,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def _post_payload(cid: str, tool_name: str, args: dict | None = None) -> dict:
    return {
        "conversationId": cid,
        "stepIdx": 2,
        "toolCall": {"name": tool_name, "args": args or {}},
        "result": "ok",
    }


def _read_state(root: Path, cid: str) -> dict:
    path = root / "serialstate" / f"serial_streak_{_san_conv(cid)}.json"
    return json.loads(path.read_text(encoding="utf-8"))


class SerialCallGuardTests(unittest.TestCase):
    def test_spaced_serial_streak_fires_at_3_and_cooldown_prevents_spam_py_and_rs(self) -> None:
        rs_bin = _squeeze_bin()
        for label, runner in (
            ("python", _run_py_post),
            ("rust", lambda p, e: _run_rs_post(rs_bin, p, e)),
        ):
            with self.subTest(impl=label):
                with tempfile.TemporaryDirectory(prefix=f"serial-{label}-") as tmp:
                    root = Path(tmp)
                    cid = f"serial-{label}-conv-01"
                    sample = root / "sample.py"
                    sample.write_text("print('ok')\n", encoding="utf-8")
                    sample2 = root / "sample2.py"
                    sample2.write_text("print('ok2')\n", encoding="utf-8")

                    # Calls 1 & 2 spaced >= 0.8s apart: streak increments, no pending_nudge yet
                    out1 = runner(_post_payload(cid, "read_file", {"Path": str(sample)}), _base_env(root, {"WM_SERIAL_NOW_TS": "1000.0"}))
                    self.assertEqual(out1, {})
                    st1 = _read_state(root, cid)
                    self.assertEqual(st1["streak"], 1)
                    self.assertEqual(st1["pending_nudge"], "")

                    out2 = runner(_post_payload(cid, "grep_search", {"Query": "foo"}), _base_env(root, {"WM_SERIAL_NOW_TS": "1002.0"}))
                    self.assertEqual(out2, {})
                    st2 = _read_state(root, cid)
                    self.assertEqual(st2["streak"], 2)
                    self.assertEqual(st2["pending_nudge"], "")

                    # Call 3 spaced >= 0.8s apart: streak == 3 arms crisp 1-line pending_nudge, PostToolUse still returns {}
                    out3 = runner(_post_payload(cid, "run_command", {"CommandLine": "echo hi"}), _base_env(root, {"WM_SERIAL_NOW_TS": "1004.0"}))
                    self.assertEqual(out3, {})
                    st3 = _read_state(root, cid)
                    self.assertEqual(st3["streak"], 3)
                    nudge = st3["pending_nudge"]
                    self.assertIn("[Work Efficiently]", nudge)
                    self.assertNotIn("\n", nudge)
                    self.assertIn("&&", nudge)

                    # PreToolUse consumes pending_nudge in valid AGY protojson and clears it
                    pre3 = _run_rs_pre(
                        rs_bin,
                        {"conversationId": cid, "stepIdx": 4, "toolCall": {"name": "read_file", "args": {"Path": str(sample)}}},
                        _base_env(root),
                    )
                    self.assertEqual(pre3.get("decision"), "allow")
                    self.assertTrue(set(pre3.keys()) <= VALID_AGY_PRETOOL_KEYS, pre3)
                    self.assertIn("[Work Efficiently]", pre3.get("reason", ""))
                    self.assertEqual(_read_state(root, cid)["pending_nudge"], "")

                    # Calls 4 & 5 within cooldown (< 5 calls and < 120s) must NOT re-arm pending_nudge
                    out4 = runner(_post_payload(cid, "find_by_name", {"SearchDirectory": "."}), _base_env(root, {"WM_SERIAL_NOW_TS": "1006.0"}))
                    self.assertEqual(out4, {})
                    self.assertEqual(_read_state(root, cid)["streak"], 4)
                    self.assertEqual(_read_state(root, cid)["pending_nudge"], "")

                    out5 = runner(_post_payload(cid, "list_dir", {"DirectoryPath": "."}), _base_env(root, {"WM_SERIAL_NOW_TS": "1008.0"}))
                    self.assertEqual(out5, {})
                    self.assertEqual(_read_state(root, cid)["streak"], 5)
                    self.assertEqual(_read_state(root, cid)["pending_nudge"], "")

                    pre5 = _run_rs_pre(
                        rs_bin,
                        {"conversationId": cid, "stepIdx": 6, "toolCall": {"name": "read_file", "args": {"Path": str(sample2)}}},
                        _base_env(root),
                    )
                    self.assertEqual(pre5, {"decision": "allow"})

                    # Cooldown expires after WM_SERIAL_COOLDOWN_SEC (or >= 5 calls)
                    out6 = runner(
                        _post_payload(cid, "read_file", {"Path": str(sample)}),
                        _base_env(root, {"WM_SERIAL_NOW_TS": "1020.0", "WM_SERIAL_COOLDOWN_SEC": "10"}),
                    )
                    self.assertEqual(out6, {})
                    self.assertIn("[Work Efficiently]", _read_state(root, cid)["pending_nudge"])

    def test_parallel_same_turn_calls_and_batch_tools_reset_streak(self) -> None:
        rs_bin = _squeeze_bin()
        for label, runner in (
            ("python", _run_py_post),
            ("rust", lambda p, e: _run_rs_post(rs_bin, p, e)),
        ):
            with self.subTest(impl=label):
                with tempfile.TemporaryDirectory(prefix=f"serial-reset-{label}-") as tmp:
                    root = Path(tmp)
                    cid = f"reset-{label}-conv"

                    # 2 spaced serial calls -> streak == 2
                    runner(_post_payload(cid, "read_file"), _base_env(root, {"WM_SERIAL_NOW_TS": "2000.0"}))
                    runner(_post_payload(cid, "grep_search"), _base_env(root, {"WM_SERIAL_NOW_TS": "2002.0"}))
                    self.assertEqual(_read_state(root, cid)["streak"], 2)

                    # Parallel call in same turn (delta <= 0.5s) resets streak to 0
                    runner(_post_payload(cid, "read_file"), _base_env(root, {"WM_SERIAL_NOW_TS": "2002.3"}))
                    self.assertEqual(_read_state(root, cid)["streak"], 0)
                    self.assertEqual(_read_state(root, cid)["pending_nudge"], "")

                    # Each batch tool resets an active streak to 0
                    for idx, (tool_name, args) in enumerate(
                        [
                            ("batch_search", {}),
                            ("mcp_whitemagic-agy-kit_fast_run_checks", {}),
                            ("read_slices", {}),
                            ("mcp_whitemagic-agy-kit_fast_apply_edits", {}),
                            ("code_graph", {}),
                            ("call_mcp_tool", {"ServerName": "whitemagic-agy-kit_fast", "ToolName": "batch_search"}),
                        ]
                    ):
                        t0 = 3000.0 + idx * 10.0
                        runner(_post_payload(cid, "read_file"), _base_env(root, {"WM_SERIAL_NOW_TS": str(t0)}))
                        runner(_post_payload(cid, "run_command"), _base_env(root, {"WM_SERIAL_NOW_TS": str(t0 + 2.0)}))
                        self.assertEqual(_read_state(root, cid)["streak"], 2)
                        runner(_post_payload(cid, tool_name, args), _base_env(root, {"WM_SERIAL_NOW_TS": str(t0 + 4.0)}))
                        self.assertEqual(_read_state(root, cid)["streak"], 0)

    def test_disable_flags_and_xdg_cache_default_path(self) -> None:
        rs_bin = _squeeze_bin()
        with tempfile.TemporaryDirectory(prefix="serial-off-") as tmp:
            root = Path(tmp)
            cid = "off-conv-01"
            for env_flag in ({"WM_SERIAL_GUARD_OFF": "1"}, {"WM_AGY_BENCH_VANILLA": "1"}):
                for runner in (_run_py_post, lambda p, e: _run_rs_post(rs_bin, p, e)):
                    out = runner(_post_payload(cid, "read_file"), _base_env(root, {**env_flag, "WM_SERIAL_NOW_TS": "100.0"}))
                    self.assertEqual(out, {})
            self.assertFalse((root / "serialstate").exists())

            # Verify XDG_CACHE_HOME/whitemagic fallback when WM_SERIAL_STATE_DIR is unset
            xdg = root / "xdg_cache"
            env_xdg = _base_env(root, {"XDG_CACHE_HOME": str(xdg), "WM_SERIAL_NOW_TS": "500.0"})
            env_xdg.pop("WM_SERIAL_STATE_DIR", None)
            _run_rs_post(rs_bin, _post_payload(cid, "read_file"), env_xdg)
            self.assertTrue((xdg / "whitemagic" / f"serial_streak_{_san_conv(cid)}.json").is_file())

    def test_agents_md_size_invariants_and_policy_compliance(self) -> None:
        raw = AGENTS_MD.read_bytes()
        self.assertLessEqual(len(raw), 3483, f"AGENTS.md bloated to {len(raw)} bytes")
        txt = raw.decode("utf-8")
        low = txt.lower()
        for required in (
            "work efficiently",
            "batch",
            "&&",
            "micro-peeks",
            "fix all reported errors",
            "unchanged",
            "never",
            "claude",
        ):
            self.assertIn(required, low, f"missing Work Efficiently / policy term: {required}")
        for banned in ("corrigibility", "lightcone", "lesswrong", "effective altruism"):
            self.assertNotIn(banned, low, f"banned term found in AGENTS.md: {banned}")


if __name__ == "__main__":
    unittest.main()
