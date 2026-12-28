#!/usr/bin/env python3
"""Tests for Fleet Evolution v3 Slice V3-C: Hydrogen 105k Ceiling & >=2 Command Retry Offload Rail."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

KIT = Path(__file__).resolve().parents[1]
PLUGIN_GUARD = KIT / "plugin" / "hooks" / "pre_tool_guard.py"
SQUEEZE_DEBUG_BIN = KIT / "tools" / "wm-squeeze" / "target" / "debug" / "wm-squeeze"
SQUEEZE_RELEASE_BIN = KIT / "tools" / "wm-squeeze" / "target" / "release" / "wm-squeeze"
VALID_AGY_PRETOOL_KEYS = {"decision", "reason", "overwrite", "permissionOverrides"}


def _ensure_squeeze_bin() -> Path:
    if SQUEEZE_DEBUG_BIN.is_file():
        return SQUEEZE_DEBUG_BIN
    if SQUEEZE_RELEASE_BIN.is_file():
        return SQUEEZE_RELEASE_BIN
    proc = subprocess.run(
        ["cargo", "build", "--manifest-path", str(KIT / "tools" / "wm-squeeze" / "Cargo.toml")],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return SQUEEZE_DEBUG_BIN


def _san_id(conv_id: str) -> str:
    return "".join(c for c in conv_id if c.isascii() and (c.isalnum() or c in "_-"))[:20]


def _base_env(root: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    for key in (
        "WM_AGY_BENCH_VANILLA",
        "WM_MCP_PRECOND_GUARD_OFF",
        "WM_ALLOW_COLAB_LEASE_COLLISION",
        "WM_SWARM_ALLOWED_PATHS",
        "WM_MANDALA_GUARD",
    ):
        env.pop(key, None)
    env["WM_HOOK_STATE_DIR"] = str(root / "hookstate")
    env["WM_HANDOFF_CACHE_DIR"] = str(root / "hcache")
    env["WM_SIM_LEDGER"] = str(root / "sim_ledger.jsonl")
    env["WM_AGY_TELEMETRY"] = str(root / "agy_telemetry.jsonl")
    env["WM_SQUEEZE_NO_STATS"] = "1"
    env["WM_MANDALA_GUARD"] = "off"
    if extra:
        env.update(extra)
    return env


def _write_vitals(root: Path, cid: str, model: str, ctx_tok: int, regime: str = "conserving") -> None:
    hcache = root / "hcache"
    hcache.mkdir(parents=True, exist_ok=True)
    (hcache / f"vitals_{_san_id(cid)}.json").write_text(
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


def _run_py_pre(payload: dict, env: dict[str, str]) -> dict:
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


def _run_rs_pre(squeeze_bin: Path, payload: dict, env: dict[str, str]) -> dict:
    proc = subprocess.run(
        [str(squeeze_bin), "--pre-tool", "--py", str(PLUGIN_GUARD)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=5,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def _run_rs_post(squeeze_bin: Path, payload: dict, env: dict[str, str], host: str = "agy") -> dict:
    cmd = [str(squeeze_bin), "--post-tool"]
    if host != "agy":
        cmd.extend(["--host", host])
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


def _action_payload(cid: str, tool_name: str, target_file: Path) -> dict:
    if tool_name == "run_command":
        args = {"CommandLine": "echo v3c"}
    elif tool_name == "read_file":
        args = {"Path": str(target_file), "StartLine": 1, "EndLine": 10}
    elif tool_name in ("write_file", "edit_file"):
        args = {"Path": str(target_file), "Content": "ok\n"}
    elif tool_name.endswith("_apply_edits"):
        args = {"edits": [{"path": str(target_file), "hunks": []}]}
    elif tool_name.endswith("_run_checks"):
        args = {"commands": [{"name": "echo", "command": "echo ok"}]}
    else:
        args = {}
    return {"conversationId": cid, "stepIdx": 3, "toolCall": {"name": tool_name, "args": args}}


def test_v3c_hydrogen_105k_ceiling_on_action_tools_py_and_rs() -> None:
    squeeze_bin = _ensure_squeeze_bin()
    action_tools = (
        "run_command",
        "write_file",
        "edit_file",
        "read_file",
        "mcp_whitemagic-agy-kit_fast_apply_edits",
        "mcp_whitemagic-agy-kit_fast_run_checks",
    )

    with tempfile.TemporaryDirectory(prefix="v3c-ceiling-") as tmp:
        root = Path(tmp)
        sample = root / "sample.py"
        sample.write_text("print('ok')\n", encoding="utf-8")
        env = _base_env(root)

        cid_hi = "v3c-hyd-170k-conv"
        _write_vitals(root, cid_hi, "gemini-4-hydrogen-high", 170_000, regime="conserving")

        for tool_name in action_tools:
            payload = _action_payload(cid_hi, tool_name, sample)
            for runner in (_run_py_pre, lambda p, e: _run_rs_pre(squeeze_bin, p, e)):
                out = runner(payload, env)
                assert out.get("decision") == "allow", (tool_name, out)
                assert set(out.keys()) <= VALID_AGY_PRETOOL_KEYS, (tool_name, out)
                reason = out.get("reason", "")
                assert "[Non-Neon 170k Ceiling]" in reason, (tool_name, out)
                assert "wm-fleet immortal" in reason, (tool_name, out)
                assert "wm-sangha-dispatch self-rollover" in reason, (tool_name, out)

        # Below 170k stays quiet
        cid_lo = "v3c-hyd-169k-conv"
        _write_vitals(root, cid_lo, "gemini-4-hydrogen-high", 169_999, regime="conserving")
        for runner in (_run_py_pre, lambda p, e: _run_rs_pre(squeeze_bin, p, e)):
            out_lo = runner(_action_payload(cid_lo, "edit_file", sample), env)
            assert out_lo == {"decision": "allow"}, out_lo

        # Non-action some_tool at 175k on Hydrogen stays allow (Gap 4 invariant)
        cid_some = "v3c-hyd-some-175k"
        _write_vitals(root, cid_some, "gemini-4-hydrogen-high", 175_000, regime="conserving")
        for runner in (_run_py_pre, lambda p, e: _run_rs_pre(squeeze_bin, p, e)):
            out_some = runner({"conversationId": cid_some, "stepIdx": 2, "toolCall": {"name": "some_tool", "args": {}}}, env)
            assert out_some == {"decision": "allow"}, out_some

        # Neon uses Lakshmi Neon Burst Guard (Helium-first) and does NOT emit Non-Neon 170k Ceiling
        cid_neon = "v3c-neon-120k-conv"
        _write_vitals(root, cid_neon, "gemini-4-neon-high", 120_000, regime="conserving")
        out_neon = _run_py_pre(_action_payload(cid_neon, "edit_file", sample), env)
        assert out_neon.get("decision") == "allow"
        assert "Lakshmi Neon Burst Guard - 120k" in out_neon.get("reason", "")
        assert "gemini-helium-medium" in out_neon.get("reason", "")
        assert "[Non-Neon 170k Ceiling]" not in out_neon.get("reason", "")


def test_v3c_post_tool_tracks_normalized_retries_and_clears_on_success() -> None:
    squeeze_bin = _ensure_squeeze_bin()

    with tempfile.TemporaryDirectory(prefix="v3c-retries-") as tmp:
        root = Path(tmp)
        env = _base_env(root)
        cid = "v3c-retry-conv-9999"
        _write_vitals(root, cid, "gemini-4-hydrogen-high", 45_000, regime="nominal")
        retries_path = root / "hookstate" / f"cmd_retries_{_san_id(cid)}.json"

        # 1st failure (with extra whitespace)
        _run_rs_post(
            squeeze_bin,
            {
                "conversationId": cid,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "cargo   test -p  wm_foo"}},
                "error": "exit status 101",
            },
            env,
        )
        data1 = json.loads(retries_path.read_text(encoding="utf-8"))
        assert data1["cargo test -p wm_foo"]["retry_count"] == 1

        # 1st failure on *_run_checks
        _run_rs_post(
            squeeze_bin,
            {
                "conversationId": cid,
                "toolCall": {
                    "name": "mcp_whitemagic-agy-kit_fast_run_checks",
                    "args": {"commands": [{"name": "lint", "command": "ruff  check ."}]},
                },
                "error": "ruff failed",
            },
            env,
        )
        data_rc = json.loads(retries_path.read_text(encoding="utf-8"))
        assert data_rc["ruff check ."]["retry_count"] == 1

        # Below threshold (count == 1): no Retry Offload Rail yet
        pre_1 = _run_rs_pre(
            squeeze_bin,
            {"conversationId": cid, "stepIdx": 4, "toolCall": {"name": "run_command", "args": {"CommandLine": "cargo test -p wm_foo"}}},
            env,
        )
        assert "[Retry Offload Rail]" not in pre_1.get("reason", ""), pre_1

        # 2nd failure with different whitespace -> normalized key hits 2
        _run_rs_post(
            squeeze_bin,
            {
                "conversationId": cid,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "  cargo\ttest\n-p wm_foo "}},
                "error": "exit status 101",
            },
            env,
        )
        data2 = json.loads(retries_path.read_text(encoding="utf-8"))
        assert data2["cargo test -p wm_foo"]["retry_count"] == 2

        # Both Python guard and Rust wm-squeeze --pre-tool emit [Retry Offload Rail] even when rewritten via --safe
        pre_payload = {
            "conversationId": cid,
            "stepIdx": 5,
            "toolCall": {"name": "run_command", "args": {"CommandLine": "cargo  test  -p wm_foo"}},
        }
        for runner in (_run_py_pre, lambda p, e: _run_rs_pre(squeeze_bin, p, e)):
            out = runner(pre_payload, env)
            assert out.get("decision") == "allow", out
            reason = out.get("reason", "")
            assert "[Retry Offload Rail]" in reason, out
            assert "wm-fleet immortal" in reason, out
            assert "wm-grok-fleet" not in reason.lower(), out
            assert "tricameral_dispatch" in reason, out
            assert "Helium/Hydrogen" in reason, out
            assert "[Hydrogen 105k Ceiling]" not in reason, out

        # Success on run_command clears only that normalized entry
        _run_rs_post(
            squeeze_bin,
            {
                "conversationId": cid,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "cargo test -p wm_foo"}},
                "result": "test result: ok",
            },
            env,
        )
        data_after = json.loads(retries_path.read_text(encoding="utf-8"))
        assert "cargo test -p wm_foo" not in data_after
        assert data_after["ruff check ."]["retry_count"] == 1

        for runner in (_run_py_pre, lambda p, e: _run_rs_pre(squeeze_bin, p, e)):
            out_cleared = runner(pre_payload, env)
            assert "[Retry Offload Rail]" not in out_cleared.get("reason", ""), out_cleared


def test_v3c_combined_ceiling_and_retry_offload_and_non_agy_post_tool() -> None:
    squeeze_bin = _ensure_squeeze_bin()

    with tempfile.TemporaryDirectory(prefix="v3c-combined-") as tmp:
        root = Path(tmp)
        env = _base_env(root)
        cid = "v3c-combo-175k"
        _write_vitals(root, cid, "gemini-4-hydrogen-high", 175_000, regime="conserving")

        # Exercise non-agy post-tool path (regression test for cmd borrow fix)
        for _ in range(2):
            _run_rs_post(
                squeeze_bin,
                {
                    "conversation_id": cid,
                    "tool_name": "run_command",
                    "tool_input": {"command": "pytest -q"},
                    "error_message": "1 failed",
                },
                env,
                host="codex",
            )

        pre_payload = {
            "conversationId": cid,
            "stepIdx": 7,
            "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest   -q"}},
        }
        for runner in (_run_py_pre, lambda p, e: _run_rs_pre(squeeze_bin, p, e)):
            out = runner(pre_payload, env)
            assert out.get("decision") == "allow", out
            reason = out.get("reason", "")
            assert "[Non-Neon 170k Ceiling]" in reason, out
            assert "[Retry Offload Rail]" in reason, out

        # Success clears codex/non-agy tracked entry too
        _run_rs_post(
            squeeze_bin,
            {
                "conversation_id": cid,
                "tool_name": "run_command",
                "tool_input": {"command": "pytest -q"},
                "output": "1 passed",
            },
            env,
            host="codex",
        )
        retries_path = root / "hookstate" / f"cmd_retries_{_san_id(cid)}.json"
        assert json.loads(retries_path.read_text(encoding="utf-8")) == {}
