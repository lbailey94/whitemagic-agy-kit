#!/usr/bin/env python3
"""Unit tests for Harness Efficiency Wave v2.1 Quick Wins."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

KIT = Path(__file__).resolve().parent.parent
PRE_HOOK = KIT / "plugin" / "hooks" / "pre_tool_guard.py"
STOP_HOOK = KIT / "plugin" / "hooks" / "stop_telemetry.py"
DECK_BIN = KIT / "bin" / "wm-deck-append"


def _load_mod(path: Path, name: str):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_15kb_write_gate_and_markdown_opt_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WM_MAX_WRITE_BYTES", raising=False)
    monkeypatch.delenv("WM_ALLOW_LARGE_WRITE", raising=False)
    monkeypatch.delenv("WM_ALLOW_LARGE_MARKDOWN", raising=False)
    monkeypatch.delenv("WM_ALLOW_RFC_WRITE", raising=False)
    guard = _load_mod(PRE_HOOK, "pre_tool_guard_v21_write")

    # Code/config files capped at 15 KB (15,360 B)
    assert guard.check_large_write_guard("write_file", {"Path": "/tmp/mod.py", "Content": "a" * 15_360}) is None
    over_code = guard.check_large_write_guard("write_file", {"Path": "/tmp/mod.py", "Content": "a" * 15_361})
    assert over_code is not None
    assert over_code["decision"] == "force_ask"
    assert ">15 KB cap for code/config" in over_code["reason"]
    assert "Script-first fix:" in over_code["reason"]

    # Non-draft markdown RFCs also gated at 15 KB by default with explicit opt-out hint
    over_md = guard.check_large_write_guard("write_file", {"Path": "/tmp/repo/docs/RFC.md", "Content": "m" * 16_000})
    assert over_md is not None
    assert over_md["decision"] == "force_ask"
    assert ">15 KB cap" in over_md["reason"]
    assert "WM_ALLOW_LARGE_MARKDOWN=1" in over_md["reason"]

    # Opt-out via WM_ALLOW_LARGE_MARKDOWN=1 or WM_ALLOW_RFC_WRITE=1 raises markdown cap to 64 KB
    for env_key in ("WM_ALLOW_LARGE_MARKDOWN", "WM_ALLOW_RFC_WRITE"):
        monkeypatch.setenv(env_key, "1")
        assert guard.check_large_write_guard("write_file", {"Path": "/tmp/repo/docs/RFC.md", "Content": "m" * 30_000}) is None
        over_64 = guard.check_large_write_guard("write_file", {"Path": "/tmp/repo/docs/RFC.md", "Content": "m" * 66_000})
        assert over_64 is not None and ">64 KB cap" in over_64["reason"]
        # Opt-out only applies to .md files, not .py files
        assert guard.check_large_write_guard("write_file", {"Path": "/tmp/mod.py", "Content": "a" * 16_000}) is not None
        monkeypatch.delenv(env_key, raising=False)

    # Global WM_ALLOW_LARGE_WRITE=1 bypasses completely
    monkeypatch.setenv("WM_ALLOW_LARGE_WRITE", "1")
    assert guard.check_large_write_guard("write_file", {"Path": "/tmp/mod.py", "Content": "a" * 80_000}) is None


def test_coord_hub_advisory_block_and_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WM_ALLOW_HUB_SWARM", raising=False)
    monkeypatch.delenv("WM_SESSION_ROLE", raising=False)
    monkeypatch.delenv("WM_SESSION_TITLE", raising=False)
    monkeypatch.delenv("WM_TRACK", raising=False)
    monkeypatch.delenv("WM_SWARM_GUARD_OFF", raising=False)
    guard = _load_mod(PRE_HOOK, "pre_tool_guard_v21_hub")

    # 1. WM_SESSION_ROLE=coord_hub intercepts both swarm(action="add") and invoke_subagent
    monkeypatch.setenv("WM_SESSION_ROLE", "coord_hub")
    res_sw = guard.handle_swarm_and_subagent(
        "swarm",
        {"action": "add", "name": "worker-1", "model": "gemini-4-hydrogen-medium", "brief": "do work"},
        {"conversationId": "0c0ef18f-aaaa-bbbb-cccc-111122223333"},
    )
    assert res_sw["decision"] == "deny"
    assert "[Coord-Hub Split Guard]" in res_sw["reason"]
    assert "wm-sangha-dispatch spawn" in res_sw["reason"]
    assert "--watch-by 0c0ef18f" in res_sw["reason"]
    assert "WM_ALLOW_HUB_SWARM=1" in res_sw["reason"]

    res_sub = guard.handle_swarm_and_subagent(
        "invoke_subagent",
        {"TypeName": "research", "Role": "Scout", "Prompt": "scan repo"},
        {"conversationId": "0c0ef18f-aaaa-bbbb-cccc-111122223333"},
    )
    assert res_sub["decision"] == "deny"
    assert "wm-sangha-dispatch spawn" in res_sub["reason"]

    # Non-add swarm actions (kill/status) are NOT blocked
    assert guard.handle_swarm_and_subagent(
        "swarm",
        {"action": "status"},
        {"conversationId": "0c0ef18f-aaaa-bbbb-cccc-111122223333"},
    )["decision"] == "allow"

    # Override WM_ALLOW_HUB_SWARM=1 unblocks cleanly
    monkeypatch.setenv("WM_ALLOW_HUB_SWARM", "1")
    assert guard.handle_swarm_and_subagent(
        "swarm",
        {"action": "add", "name": "w1", "model": "gemini-4-hydrogen-medium", "brief": "ok"},
        {"conversationId": "0c0ef18f-aaaa"},
    )["decision"] == "allow"
    monkeypatch.delenv("WM_ALLOW_HUB_SWARM", raising=False)
    monkeypatch.delenv("WM_SESSION_ROLE", raising=False)

    # 2. Title matching C-0XX or COORDINATION triggers guard
    for title in ("C-073 Coordination Hub", "COORDINATION — Wave 2"):
        r = guard.handle_swarm_and_subagent(
            "invoke_subagent",
            {"TypeName": "hydrogen-builder", "Role": "Builder", "Prompt": "build"},
            {"conversationId": "abcd1234-0000", "title": title},
        )
        assert r["decision"] == "deny"
        assert "wm-sangha-dispatch spawn" in r["reason"]

    # 3. Normal worker whose transcript prompt mentions "Hub: C-073" is NOT falsely blocked
    worker_tp = tmp_path / "worker_transcript.jsonl"
    worker_tp.write_text(
        json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "Hub: C-073 (@0c0ef18f). Build feature."})
        + "\n"
        + json.dumps({"type": "PLANNER_RESPONSE", "model": "gemini-4-hydrogen-high", "input_tokens": 1000, "cache_read_tokens": 8000})
        + "\n",
        encoding="utf-8",
    )
    res_worker = guard.handle_swarm_and_subagent(
        "swarm",
        {"action": "add", "name": "helper-1", "model": "gemini-4-hydrogen-medium", "brief": "test"},
        {"conversationId": "worker12-0000", "transcriptPath": str(worker_tp)},
    )
    assert res_worker["decision"] == "allow"


def test_stop_telemetry_kill_reason_enum_and_fields(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WM_AGY_TELEMETRY", str(tmp_path / "agy_telemetry.jsonl"))
    st = _load_mod(STOP_HOOK, "stop_telemetry_v21")

    expected_enum = {
        "completed_cleanup",
        "idle_retired",
        "stalled_timeout",
        "error_abort",
        "context_cap_rollover",
        "operator_cancel",
        "policy_abort",
    }
    assert set(st.KILL_REASON_ENUM) == expected_enum

    assert st.classify_kill_reason({"terminationReason": "NO_TOOL_CALL"}, cpr_received=True) == "completed_cleanup"
    assert st.classify_kill_reason({"terminationReason": "NO_TOOL_CALL"}, cpr_received=False) == "idle_retired"
    assert st.classify_kill_reason({"terminationReason": "WATCHDOG_TIMEOUT"}) == "stalled_timeout"
    assert st.classify_kill_reason({"terminationReason": "ERROR"}, retry_count=1) == "error_abort"
    assert st.classify_kill_reason({}, valve={"stage": "orange_rollover"}) == "context_cap_rollover"
    assert st.classify_kill_reason({"terminationReason": "USER_CANCEL"}) == "operator_cancel"
    assert st.classify_kill_reason({"terminationReason": "POLICY_ABORT"}) == "policy_abort"

    # End-to-end subprocess check writing agy_telemetry.jsonl cleanly
    tp = tmp_path / "worker.jsonl"
    tp.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-hydrogen-high",
                        "input_tokens": 2000,
                        "cache_read_tokens": 18000,
                        "output_tokens": 200,
                        "created_at": "2026-12-27T20:00:00Z",
                    }
                ),
                json.dumps(
                    {
                        "type": "TOOL_RESPONSE",
                        "status": "ERROR",
                        "content": "transient fail",
                    }
                ),
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-hydrogen-high",
                        "input_tokens": 3000,
                        "cache_read_tokens": 42000,
                        "output_tokens": 350,
                        "content": "[CPR] COMPLETE SHA=abc123",
                        "created_at": "2026-12-27T20:01:15Z",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    telem_path = tmp_path / "agy_telemetry.jsonl"
    env = {
        **os.environ,
        "WM_AGY_TELEMETRY": str(telem_path),
        "WM_HANDOFF_CACHE_DIR": str(tmp_path / "hcache"),
        "WM_WATERFALL_ROOT": str(tmp_path / "wf"),
        "WM_AUTO_CRYSTAL_OFF": "1",
        "WM_VALVE_DISABLE": "1",
    }
    proc = subprocess.run(
        [sys.executable, "-S", "-B", str(STOP_HOOK)],
        input=json.dumps(
            {
                "conversationId": "worker-v21-0001",
                "transcriptPath": str(tp),
                "terminationReason": "NO_TOOL_CALL",
                "cwd": str(tmp_path),
            }
        ),
        capture_output=True,
        text=True,
        env=env,
        timeout=5,
        check=True,
    )
    assert json.loads(proc.stdout)["decision"] == "allow"
    rows = [json.loads(ln) for ln in telem_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(rows) == 1
    rec = rows[0]
    # Backward-compatible legacy keys + new Wave v2.1 fields
    assert rec["conv_id"] == "worker-v21-0001"
    assert rec["last_ctx"] == 45000
    assert rec["max_ctx"] == 45000
    assert rec["duration_s"] == 75.0
    assert rec["cpr_received"] is True
    assert rec["retry_count"] == 1
    assert rec["kill_reason"] == "completed_cleanup"


def test_wm_deck_append_atomic_and_concurrent(tmp_path: Path) -> None:
    deck = tmp_path / "REVIEW_DECK.md"
    # Pre-seed without trailing newline to test newline safety
    deck.write_text(
        "# Fleet Review Deck (Autonomy v2)\n"
        "> Updated: `2026-12-27T00:00:00Z` | Window: `<2 KB`\n\n"
        "## 1. Red-Lane Decisions\n"
        "- (none)\n\n"
        "## 2. Shipped & Verified Autonomously\n"
        "- Initial shipped entry",
        encoding="utf-8",
    )

    p1 = subprocess.run(
        [sys.executable, str(DECK_BIN), "--deck", str(deck), "--section", "shipped", "--json", "Second shipped entry"],
        capture_output=True,
        text=True,
        check=True,
    )
    r1 = json.loads(p1.stdout)
    assert r1["ok"] is True and r1["added"] == 1 and r1["skipped_dup"] == 0

    # Duplicate item should be skipped cleanly
    p2 = subprocess.run(
        [sys.executable, str(DECK_BIN), "--deck", str(deck), "--section", "shipped", "--json", "Second shipped entry"],
        capture_output=True,
        text=True,
        check=True,
    )
    r2 = json.loads(p2.stdout)
    assert r2["added"] == 0 and r2["skipped_dup"] == 1

    # Red-lane replaces '- (none)' cleanly
    subprocess.run(
        [sys.executable, str(DECK_BIN), "--deck", str(deck), "--section", "red", "Approve Wave v2.1 promotion"],
        capture_output=True,
        text=True,
        check=True,
    )
    txt = deck.read_text(encoding="utf-8")
    assert txt.endswith("\n")
    assert "- Initial shipped entry\n- Second shipped entry\n" in txt
    assert "## 1. Red-Lane Decisions\n- Approve Wave v2.1 promotion\n" in txt
    assert "- (none)" not in txt.split("## 2.")[0]

    # Concurrent stress test: 12 parallel processes appending unique items simultaneously
    def _worker(idx: int) -> int:
        res = subprocess.run(
            [sys.executable, str(DECK_BIN), "--deck", str(deck), "--section", "discoveries", f"Concurrent discovery #{idx}"],
            capture_output=True,
            text=True,
            check=False,
        )
        return res.returncode

    with ThreadPoolExecutor(max_workers=12) as pool:
        codes = list(pool.map(_worker, range(12)))
    assert all(c == 0 for c in codes)

    final_txt = deck.read_text(encoding="utf-8")
    for idx in range(12):
        assert f"- Concurrent discovery #{idx}\n" in final_txt
