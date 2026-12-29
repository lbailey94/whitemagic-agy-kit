"""Unit tests for whitemagic-agy-kit v4.12 Top-3 Tool Tax & Guard Hardening."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PRE_TOOL_GUARD = REPO_ROOT / "plugin" / "hooks" / "pre_tool_guard.py"
SESSION_START_BRIEF = REPO_ROOT / "plugin" / "hooks" / "session_start_brief.py"


def _run_pre_tool(payload: dict, env_overrides: dict | None = None) -> dict:
    env = os.environ.copy()
    env.pop("WM_AGY_BENCH_VANILLA", None)
    env.pop("WM_ALLOW_JJ_PUSH", None)
    env.pop("WM_ALLOW_RO_MCP_MUTATION", None)
    env.pop("RED_LANE", None)
    env.pop("WM_READ_ONLY", None)
    env["WM_TEST_MODE"] = "1"
    env["WM_XP_SHADOW_OFF"] = "1"
    env["WM_TRICAMERAL_AMBIENT_OFF"] = "1"
    env["WM_SECRET_PREFLIGHT_OFF"] = "1"
    env["WM_CITADEL_IOC_OFF"] = "1"
    env["WM_MCP_CONFIG_PATH"] = "/nonexistent/mcp_config.json"
    if env_overrides:
        env.update(env_overrides)
    proc = subprocess.run(
        [sys.executable, "-S", "-B", str(PRE_TOOL_GUARD)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=5,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    return json.loads(proc.stdout or "{}")


def _run_session_start(payload: dict, env_overrides: dict | None = None) -> str:
    env = os.environ.copy()
    env.pop("WM_AGY_BENCH_VANILLA", None)
    env.pop("WM_READ_ONLY", None)
    env["WM_TEST_MODE"] = "1"
    env["WM_LOCAL_TELEMETRY_OFF"] = "1"
    env["WM_SESSION_START_SKIP_GEN3"] = "1"
    env["WM_SESSION_START_SKIP_WATERFALL"] = "1"
    env["WM_SESSION_START_SKIP_DISCOVERIES"] = "1"
    env["WM_PREFLIGHT_PATH"] = "/nonexistent/PREFLIGHT_BRIEF.md"
    env["WM_SIM_LEDGER"] = "/nonexistent/sim_ledger.jsonl"
    env["WM_DREAM_DIGEST"] = "/nonexistent/dream_digest.md"
    env["WM_MCP_CONFIG_PATH"] = "/nonexistent/mcp_config.json"
    if env_overrides:
        env.update(env_overrides)
    proc = subprocess.run(
        [sys.executable, "-B", str(SESSION_START_BRIEF)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=5,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    data = json.loads(proc.stdout or "{}")
    steps = data.get("injectSteps") or []
    if not steps:
        return ""
    return str(steps[0].get("systemMessage", {}).get("systemMessage", ""))


@pytest.mark.parametrize(
    "cmd",
    [
        "jj git push",
        "jj git push --remote origin",
        "cd repo && jj git push",
        "jj -R /tmp/repo git push --bookmark main",
    ],
)
def test_jj_git_push_denied_under_red_lane_hold(cmd: str) -> None:
    out = _run_pre_tool(
        {"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}},
        {"RED_LANE": "HOLD"},
    )
    assert out["decision"] == "deny"
    assert "RED_LANE=HOLD" in out["reason"]


def test_jj_git_push_force_ask_without_red_lane_hold() -> None:
    out = _run_pre_tool(
        {"toolCall": {"name": "run_command", "args": {"CommandLine": "jj git push"}}}
    )
    assert out["decision"] == "force_ask"
    assert "jj git push" in out["reason"]


@pytest.mark.parametrize(
    "cmd",
    [
        "jj status",
        "jj log -n 5",
        "jj diff",
        "jj op log",
        "jj new",
        "jj commit -m 'local work'",
        "jj rebase -d main",
        "jj workspace list",
        "jj git push --dry-run",
        "echo 'jj git push'",
    ],
)
def test_jj_readonly_and_local_commands_allowed(cmd: str) -> None:
    out = _run_pre_tool(
        {"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}},
        {"RED_LANE": "HOLD"},
    )
    assert out["decision"] == "allow", f"cmd={cmd} out={out}"


@pytest.mark.parametrize(
    "tool_name",
    [
        "mcp_whitemagic_session_checkpoint",
        "mcp_whitemagic_memory_remember",
        "mcp_whitemagic_whitemagic_gen3_session_checkpoint",
        "mcp_whitemagic_whitemagic_gen3_memory_remember",
        "session_checkpoint",
        "memory_remember",
    ],
)
def test_direct_whitemagic_write_tools_fast_denied_when_readonly(tool_name: str) -> None:
    out = _run_pre_tool(
        {"toolCall": {"name": tool_name, "args": {"content": "test"}}},
        {"WM_READ_ONLY": "1"},
    )
    assert out["decision"] == "deny", f"tool={tool_name} out={out}"
    assert "read-only" in out["reason"].lower()


def test_direct_whitemagic_write_tool_allowed_when_rw() -> None:
    out = _run_pre_tool(
        {"toolCall": {"name": "mcp_whitemagic_session_checkpoint", "args": {}}},
    )
    assert out["decision"] == "allow"


def test_session_start_emits_readonly_capability_hint_from_env() -> None:
    msg = _run_session_start({}, {"WM_READ_ONLY": "1"})
    assert "[Capabilities] READ_ONLY=1 (skip session_checkpoint/memory_remember)" in msg


def test_session_start_emits_readonly_capability_hint_from_mcp_config(tmp_path: Path) -> None:
    cfg = tmp_path / "mcp_config.json"
    cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "whitemagic": {
                        "command": "wm-mcp",
                        "args": ["--read-only"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    msg = _run_session_start({}, {"WM_MCP_CONFIG_PATH": str(cfg)})
    assert "[Capabilities] READ_ONLY=1 (skip session_checkpoint/memory_remember)" in msg


def test_session_start_omits_readonly_hint_when_rw() -> None:
    msg = _run_session_start({})
    assert "READ_ONLY=1" not in msg
