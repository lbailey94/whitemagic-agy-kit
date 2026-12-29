#!/usr/bin/env python3
"""Targeted unit tests for headless / spawned CUA browser routing in pre_tool_guard.py."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
GUARD = KIT / "plugin" / "hooks" / "pre_tool_guard.py"


def _write_transcript(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


class CuaRoutingGuardTests(unittest.TestCase):
    def _guard_env(self, directory: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = os.environ.copy()
        for key in (
            "WM_SWARM_GUARD_OFF",
            "WM_AGY_BENCH_VANILLA",
            "WM_SUBAGENT_AUTO_FLASH",
            "WM_ALLOW_NEON_SUBAGENT",
            "WM_ALLOW_WEBVIEW_HIGH_CTX",
            "WM_ALLOW_WEBVIEW_HEADLESS",
            "WM_SANGHA_SPAWNED",
            "ANTIGRAVITY_CLI",
            "WM_HEADLESS",
            "WAYLAND_DISPLAY",
        ):
            env.pop(key, None)
        env["DISPLAY"] = ":1"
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

    def _interactive_transcript(self, root: Path, model: str = "gemini-4-hydrogen-high", ctx: int = 25000) -> Path:
        return _write_transcript(
            root / "ide_transcript.jsonl",
            [
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "content": "<USER_REQUEST>\nInspect UI layout\n</USER_REQUEST>",
                },
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "model": model,
                    "input_tokens": 5000,
                    "cache_read_tokens": max(0, ctx - 5000),
                },
            ],
        )

    def test_headless_env_denies_webview_and_browser_subagent(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cua-guard-") as tmp:
            root = Path(tmp)
            tp = self._interactive_transcript(root, model="gemini-4-neon-high", ctx=30000)

            for env_extra in (
                {"WM_SANGHA_SPAWNED": "1"},
                {"ANTIGRAVITY_CLI": "1"},
                {"DISPLAY": ""},
            ):
                env = self._guard_env(root, env_extra)
                dec_wv = self._run_guard(
                    {
                        "conversationId": "headless-wv",
                        "transcriptPath": str(tp),
                        "toolCall": {"name": "webview_browser", "args": {"action": "list-tabs"}},
                    },
                    env,
                )
                self.assertEqual(dec_wv.get("decision"), "deny", f"{env_extra}: {dec_wv}")
                reason_wv = dec_wv.get("reason", "")
                self.assertIn("HUB_WINDOW_REQUIRED", reason_wv)
                self.assertIn("cua_dispatch", reason_wv)
                self.assertIn("firecrawl_scrape", reason_wv)

                for m_arg in ("", "flash"):
                    args = {"TypeName": "browser", "Prompt": "check inbox"}
                    if m_arg:
                        args["Model"] = m_arg
                    dec_sub = self._run_guard(
                        {
                            "conversationId": "headless-sub",
                            "transcriptPath": str(tp),
                            "toolCall": {"name": "invoke_subagent", "args": args},
                        },
                        env,
                    )
                    self.assertEqual(dec_sub.get("decision"), "deny", f"{env_extra} {m_arg}: {dec_sub}")
                    self.assertNotIn("overwrite", dec_sub)
                    self.assertIn("cua_dispatch", dec_sub.get("reason", ""))

    def test_payload_surface_and_transcript_markers_deny_without_env(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cua-guard-surf-") as tmp:
            root = Path(tmp)
            env = self._guard_env(root)

            tp_cli = self._interactive_transcript(root / "antigravity-cli" / "brain" / "abc", ctx=15000)
            dec_cli_path = self._run_guard(
                {
                    "conversationId": "cli-path",
                    "transcriptPath": str(tp_cli),
                    "toolCall": {"name": "webview_browser", "args": {}},
                },
                env,
            )
            self.assertEqual(dec_cli_path.get("decision"), "deny", json.dumps(dec_cli_path))

            tp_ide = self._interactive_transcript(root, ctx=15000)
            dec_surface = self._run_guard(
                {
                    "conversationId": "cli-surface",
                    "surface": "cli",
                    "transcriptPath": str(tp_ide),
                    "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "browser", "Prompt": "open"}},
                },
                env,
            )
            self.assertEqual(dec_surface.get("decision"), "deny", json.dumps(dec_surface))

            tp_sangha = _write_transcript(
                root / "sangha.jsonl",
                [
                    {
                        "step_index": 0,
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "content": "<USER_REQUEST>\nAudit mail\n[Autonomous Worker Completion Invariant]\n</USER_REQUEST>",
                    },
                    {
                        "step_index": 1,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 5000,
                        "cache_read_tokens": 20000,
                    },
                ],
            )
            dec_sangha = self._run_guard(
                {
                    "conversationId": "sangha-spawned",
                    "transcriptPath": str(tp_sangha),
                    "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "browser", "Prompt": "open"}},
                },
                env,
            )
            self.assertEqual(dec_sangha.get("decision"), "deny", json.dumps(dec_sangha))

            tp_worker = _write_transcript(
                root / "worker.jsonl",
                [
                    {
                        "step_index": 0,
                        "source": "SYSTEM",
                        "type": "SYSTEM_MESSAGE",
                        "content": "[swarm] assignment",
                    },
                ],
            )
            dec_worker = self._run_guard(
                {
                    "conversationId": "swarm-worker",
                    "transcriptPath": str(tp_worker),
                    "toolCall": {"name": "webview_browser", "args": {}},
                },
                env,
            )
            self.assertEqual(dec_worker.get("decision"), "deny", json.dumps(dec_worker))

    def test_allow_webview_headless_override(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cua-guard-ovr-") as tmp:
            root = Path(tmp)
            tp_nom = self._interactive_transcript(root / "nom", model="gemini-4-neon-high", ctx=30000)
            env = self._guard_env(root, {"WM_SANGHA_SPAWNED": "1", "WM_ALLOW_WEBVIEW_HEADLESS": "1"})

            dec_wv = self._run_guard(
                {
                    "conversationId": "ovr-wv",
                    "transcriptPath": str(tp_nom),
                    "toolCall": {"name": "webview_browser", "args": {"action": "get_state"}},
                },
                env,
            )
            self.assertEqual(dec_wv.get("decision"), "allow", json.dumps(dec_wv))

            dec_sub = self._run_guard(
                {
                    "conversationId": "ovr-sub",
                    "transcriptPath": str(tp_nom),
                    "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "browser", "Prompt": "inspect"}},
                },
                env,
            )
            self.assertEqual(dec_sub.get("decision"), "allow", json.dumps(dec_sub))
            self.assertEqual((dec_sub.get("overwrite") or {}).get("Model"), "flash", json.dumps(dec_sub))

            tp_hi = self._interactive_transcript(root / "hi", model="gemini-4-neon-high", ctx=135000)
            dec_hi = self._run_guard(
                {
                    "conversationId": "ovr-hi",
                    "transcriptPath": str(tp_hi),
                    "toolCall": {"name": "webview_browser", "args": {"action": "get_state"}},
                },
                env,
            )
            self.assertEqual(dec_hi.get("decision"), "deny", json.dumps(dec_hi))
            self.assertIn("Lakshmi Browser Guard", dec_hi.get("reason", ""))

    def test_interactive_ide_hub_nominal_allowed_and_neon_high_ctx_blocked(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cua-guard-ide-") as tmp:
            root = Path(tmp)
            env = self._guard_env(root)

            tp_nom = self._interactive_transcript(root / "nom", model="gemini-4-hydrogen-high", ctx=30000)
            dec_nom = self._run_guard(
                {
                    "conversationId": "ide-nom",
                    "surface": "ide",
                    "transcriptPath": str(tp_nom),
                    "toolCall": {"name": "webview_browser", "args": {"action": "list-tabs"}},
                },
                env,
            )
            self.assertEqual(dec_nom.get("decision"), "allow", json.dumps(dec_nom))

            tp_neon_nom = self._interactive_transcript(root / "neon_nom", model="gemini-4-neon-high", ctx=45000)
            dec_sub = self._run_guard(
                {
                    "conversationId": "ide-neon-sub",
                    "surface": "ide",
                    "transcriptPath": str(tp_neon_nom),
                    "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "browser", "Prompt": "check"}},
                },
                env,
            )
            self.assertEqual(dec_sub.get("decision"), "allow", json.dumps(dec_sub))
            self.assertEqual((dec_sub.get("overwrite") or {}).get("Model"), "flash", json.dumps(dec_sub))

            tp_neon_hi = self._interactive_transcript(root / "neon_hi", model="gemini-4-neon-high", ctx=135000)
            dec_hi = self._run_guard(
                {
                    "conversationId": "ide-neon-hi",
                    "surface": "ide",
                    "transcriptPath": str(tp_neon_hi),
                    "toolCall": {"name": "webview_browser", "args": {"action": "get_state"}},
                },
                env,
            )
            self.assertEqual(dec_hi.get("decision"), "deny", json.dumps(dec_hi))
            self.assertIn("Lakshmi Browser Guard", dec_hi.get("reason", ""))

    def test_ide_browser_subagent_with_interactive_parent_allowed_and_headless_parent_denied(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cua-guard-sub-") as tmp:
            brain = Path(tmp) / "brain"
            env = self._guard_env(Path(tmp))

            # 1) Interactive IDE parent -> browser subagent MUST be allowed
            parent_ok = "11111111-2222-3333-4444-555555555555"
            _write_transcript(
                brain / parent_ok / ".system_generated" / "logs" / "transcript.jsonl",
                [
                    {
                        "step_index": 0,
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "content": "<USER_REQUEST>\nOpen HackerOne in IDE browser\n</USER_REQUEST>",
                    },
                    {
                        "step_index": 1,
                        "source": "SYSTEM_SDK",
                        "type": "SYSTEM_MESSAGE",
                        "content": "The following system message was injected by a SessionStart hook:\n[Local Host]",
                    },
                ],
            )
            sub_ok = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
            tp_sub_ok = _write_transcript(
                brain / sub_ok / ".system_generated" / "logs" / "transcript.jsonl",
                [
                    {
                        "step_index": 0,
                        "source": "SYSTEM_SDK",
                        "type": "SYSTEM_MESSAGE",
                        "content": "The following system message was injected by a SessionStart hook:\n[Local Host]",
                    },
                    {
                        "step_index": 1,
                        "source": "SYSTEM",
                        "type": "SYSTEM_MESSAGE",
                        "content": f"[Message] timestamp=2026-12-07T04:08:48Z sender={parent_ok} priority=MESSAGE_PRIORITY_HIGH content=Open report",
                    },
                    {
                        "step_index": 2,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-hydrogen-tiered-high",
                        "input_tokens": 10000,
                        "cache_read_tokens": 0,
                    },
                ],
            )
            dec_ok = self._run_guard(
                {
                    "conversationId": sub_ok,
                    "transcriptPath": str(tp_sub_ok),
                    "toolCall": {"name": "webview_browser", "args": {"intention": "Inspect page"}},
                },
                env,
            )
            self.assertEqual(dec_ok.get("decision"), "allow", json.dumps(dec_ok))

            # 2) Non-rollover wm-sangha-dispatch headless parent -> browser subagent MUST be denied
            parent_bad = "99999999-8888-7777-6666-555555555555"
            _write_transcript(
                brain / parent_bad / ".system_generated" / "logs" / "transcript.jsonl",
                [
                    {
                        "step_index": 0,
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "content": "<USER_REQUEST>\nAudit mail\n[Autonomous Worker Completion Invariant]\n</USER_REQUEST>",
                    },
                ],
            )
            sub_bad = "ffffffff-eeee-dddd-cccc-bbbbbbbbbbbb"
            tp_sub_bad = _write_transcript(
                brain / sub_bad / ".system_generated" / "logs" / "transcript.jsonl",
                [
                    {
                        "step_index": 0,
                        "source": "SYSTEM_SDK",
                        "type": "SYSTEM_MESSAGE",
                        "content": "The following system message was injected by a SessionStart hook:\n[Local Host]",
                    },
                    {
                        "step_index": 1,
                        "source": "SYSTEM",
                        "type": "SYSTEM_MESSAGE",
                        "content": f"[Message] timestamp=2026-12-07T04:08:48Z sender={parent_bad} priority=MESSAGE_PRIORITY_HIGH content=Open report",
                    },
                ],
            )
            dec_bad = self._run_guard(
                {
                    "conversationId": sub_bad,
                    "transcriptPath": str(tp_sub_bad),
                    "toolCall": {"name": "webview_browser", "args": {"intention": "Inspect page"}},
                },
                env,
            )
            self.assertEqual(dec_bad.get("decision"), "deny", json.dumps(dec_bad))
            self.assertIn("parent:wm-sangha-dispatch", dec_bad.get("reason", ""))

            # 3) Crystal Waterfall Self-Rollover & Resurrection (agentapi detached cascades):
            #    HEADLESS by default even with DISPLAY set -> parent invoke_subagent(browser)
            #    and child webview_browser denied (waterfall-rollover / parent:waterfall-rollover).
            #    Allowed only after a genuine later human USER_INPUT, WM_HUB_WINDOW=1, or surface="hub".
            parent_roll = "77777777-6666-5555-4444-333333333333"
            tp_roll = _write_transcript(
                brain / parent_roll / ".system_generated" / "logs" / "transcript.jsonl",
                [
                    {
                        "step_index": 0,
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "content": "<USER_REQUEST>\n[Crystal Waterfall Self-Rollover — Pool #8]\n[Autonomous Worker Completion Invariant]\n</USER_REQUEST>",
                    },
                    {
                        "step_index": 1,
                        "source": "SYSTEM_SDK",
                        "type": "SYSTEM_MESSAGE",
                        "content": "The following system message was injected by a SessionStart hook:\n[Local Host]",
                    },
                ],
            )
            dec_roll_parent = self._run_guard(
                {
                    "conversationId": parent_roll,
                    "transcriptPath": str(tp_roll),
                    "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "browser", "Model": "flash", "Prompt": "Open X DM"}},
                },
                env,
            )
            self.assertEqual(dec_roll_parent.get("decision"), "deny", json.dumps(dec_roll_parent))
            self.assertIn("HUB_WINDOW_REQUIRED", dec_roll_parent.get("reason", ""))
            self.assertIn("waterfall-rollover", dec_roll_parent.get("reason", ""))

            sub_roll = "dddddddd-cccc-bbbb-aaaa-999999999999"
            tp_sub_roll = _write_transcript(
                brain / sub_roll / ".system_generated" / "logs" / "transcript.jsonl",
                [
                    {
                        "step_index": 0,
                        "source": "SYSTEM_SDK",
                        "type": "SYSTEM_MESSAGE",
                        "content": "The following system message was injected by a SessionStart hook:\n[Local Host]",
                    },
                    {
                        "step_index": 1,
                        "source": "SYSTEM",
                        "type": "SYSTEM_MESSAGE",
                        "content": f"[Message] timestamp=2026-12-07T09:47:00Z sender={parent_roll} priority=MESSAGE_PRIORITY_HIGH content=Open X DM",
                    },
                ],
            )
            dec_roll_sub = self._run_guard(
                {
                    "conversationId": sub_roll,
                    "transcriptPath": str(tp_sub_roll),
                    "toolCall": {"name": "webview_browser", "args": {"intention": "Inspect X DM"}},
                },
                env,
            )
            self.assertEqual(dec_roll_sub.get("decision"), "deny", json.dumps(dec_roll_sub))
            self.assertIn("parent:waterfall-rollover", dec_roll_sub.get("reason", ""))

            tp_resurrect = _write_transcript(
                brain / "resurrect" / ".system_generated" / "logs" / "transcript.jsonl",
                [
                    {
                        "step_index": 0,
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "content": "[Crystal Waterfall Resurrection — Pool #3 from abcdef12]\n1. Read crystal.",
                    },
                ],
            )
            dec_resurrect = self._run_guard(
                {
                    "conversationId": "resurrect-parent",
                    "transcriptPath": str(tp_resurrect),
                    "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "browser", "Model": "flash", "Prompt": "Inspect"}},
                },
                env,
            )
            self.assertEqual(dec_resurrect.get("decision"), "deny", json.dumps(dec_resurrect))
            self.assertIn("waterfall-rollover", dec_resurrect.get("reason", ""))

            # Explicit Hub GUI overrides (WM_HUB_WINDOW=1 or surface="hub") allow rollover parent
            dec_hub_env = self._run_guard(
                {
                    "conversationId": parent_roll,
                    "transcriptPath": str(tp_roll),
                    "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "browser", "Model": "flash", "Prompt": "Open X DM"}},
                },
                self._guard_env(brain.parent, {"WM_HUB_WINDOW": "1"}),
            )
            self.assertEqual(dec_hub_env.get("decision"), "allow", json.dumps(dec_hub_env))

            dec_hub_surf = self._run_guard(
                {
                    "conversationId": parent_roll,
                    "surface": "hub",
                    "transcriptPath": str(tp_roll),
                    "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "browser", "Model": "flash", "Prompt": "Open X DM"}},
                },
                env,
            )
            self.assertEqual(dec_hub_surf.get("decision"), "allow", json.dumps(dec_hub_surf))

            # Genuine later human USER_INPUT follow-up converts rollover into interactive Hub session
            tp_takeover = _write_transcript(
                brain / "takeover" / ".system_generated" / "logs" / "transcript.jsonl",
                [
                    {
                        "step_index": 0,
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "content": "[Crystal Waterfall Self-Rollover — Pool #2 from 11112222]\n1. Read crystal.",
                    },
                    {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "done"},
                    {
                        "step_index": 2,
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "content": "Human opened this in the Hub GUI and asked a follow-up.",
                    },
                ],
            )
            dec_takeover = self._run_guard(
                {
                    "conversationId": "rollover-takeover",
                    "transcriptPath": str(tp_takeover),
                    "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "browser", "Model": "flash", "Prompt": "Open X DM"}},
                },
                env,
            )
            self.assertEqual(dec_takeover.get("decision"), "allow", json.dumps(dec_takeover))


if __name__ == "__main__":
    unittest.main()
