#!/usr/bin/env python3
"""Unit tests for Harness Efficiency Wave v2.2."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

KIT = Path(__file__).resolve().parent.parent
AGENTS_MD = KIT / "plugin" / "rules" / "AGENTS.md"
SESSION_START = KIT / "plugin" / "hooks" / "session_start_brief.py"
PRE_HOOK = KIT / "plugin" / "hooks" / "pre_tool_guard.py"
DREAM_BIN = KIT / "bin" / "wm-dream"


def test_helium_first_routing_in_agents_md_and_session_start(tmp_path: Path) -> None:
    raw = AGENTS_MD.read_bytes()
    assert len(raw) <= 3483, f"AGENTS.md exceeded rule budget: {len(raw)}B"
    txt = raw.decode("utf-8")
    low = txt.lower()
    assert "helium-first" in low
    assert "gemini-helium-medium" in low
    assert "gemini-helium-low" in low
    assert "no_claude=1" in low and "no_grok=1" in low
    assert "wm-grok-fleet" not in low

    pf = tmp_path / "PREFLIGHT.md"
    pf.write_text("# Header\n> Health: up\n", encoding="utf-8")
    env = {
        **os.environ,
        "WM_AGY_BENCH_VANILLA": "0",
        "WM_LOCAL_TELEMETRY_OFF": "1",
        "WM_SESSION_START_SKIP_GEN3": "1",
        "WM_SESSION_START_SKIP_WATERFALL": "1",
        "WM_SESSION_START_SKIP_DISCOVERIES": "1",
        "WM_PREFLIGHT_PATH": str(pf),
        "WM_SIM_LEDGER": str(tmp_path / "none.jsonl"),
        "WM_DREAM_DIGEST": str(tmp_path / "none.md"),
        "WM_MCP_CONFIG_PATH": str(tmp_path / "none.json"),
    }
    proc = subprocess.run(
        [sys.executable, "-S", "-B", str(SESSION_START)],
        input=json.dumps({"conversationId": "w22-route-test"}),
        capture_output=True,
        text=True,
        env=env,
        timeout=5,
        check=True,
    )
    msg = json.loads(proc.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert len(msg.encode("utf-8")) <= 1450
    assert "Helium-first" in msg
    assert "NO_CLAUDE=1" in msg and "NO_GROK=1" in msg


def test_wm_dream_weekly_scorecard_kill_spill_and_hub_children(tmp_path: Path) -> None:
    now = time.time()
    now_iso = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    tel = tmp_path / "agy_telemetry.jsonl"
    tel.write_text(
        "\n".join(
            [
                json.dumps({"event": "stop", "ts_epoch": now - 60, "model": "gemini-helium-medium", "last_hit_pct": 94.0, "kill_reason": "completed_cleanup"}),
                json.dumps({"event": "stop", "ts_epoch": now - 50, "model": "gemini-helium-medium", "last_hit_pct": 92.0, "kill_reason": "completed_cleanup"}),
                json.dumps({"event": "stop", "ts_epoch": now - 40, "model": "gemini-helium-low", "last_hit_pct": 91.0, "kill_reason": "idle_retired"}),
                json.dumps({"event": "stop", "ts_epoch": now - 30, "model": "gemini-4-neon-high", "last_hit_pct": 88.0, "kill_reason": "error_abort"}),
                json.dumps({"event": "tool_spill", "ts": now_iso, "kind": "large_write_file", "bytes": 32000}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    sq = tmp_path / "wm_squeeze_stats.jsonl"
    sq.write_text(json.dumps({"ts": now, "raw": 10000, "out": 2000, "saved": 8000}) + "\n", encoding="utf-8")

    db = tmp_path / "ide_chat.db"
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE wait_subscriptions (id INTEGER PRIMARY KEY, subscriber_alias TEXT, trigger_expr TEXT, created_at TEXT)"
    )
    con.execute(
        "CREATE TABLE waterfall_dag_edges (id INTEGER PRIMARY KEY, edge_type TEXT, created_at TEXT)"
    )
    for i in range(3):
        con.execute(
            "INSERT INTO wait_subscriptions (subscriber_alias, trigger_expr, created_at) VALUES (?, ?, ?)",
            ("C-074", f"session:idle:child00{i}", now_iso),
        )
    con.execute(
        "INSERT INTO waterfall_dag_edges (edge_type, created_at) VALUES ('fork', ?)",
        (now_iso,),
    )
    con.commit()
    con.close()

    digest = tmp_path / "dream_digest.md"
    eff = tmp_path / "dream_efficiency.json"
    env = {
        **os.environ,
        "WM_SIM_LEDGER": str(tmp_path / "sim.jsonl"),
        "WM_AGY_TELEMETRY": str(tel),
        "WM_SQUEEZE_STATS": str(sq),
        "WM_DREAM_DIGEST": str(digest),
        "WM_DREAM_EFFICIENCY": str(eff),
        "WM_SANGHA_DB": str(db),
        "WM_GANYING_DISABLE": "1",
    }
    proc = subprocess.run(
        [sys.executable, "-S", "-B", str(DREAM_BIN), "--window-days", "7"],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
        check=True,
    )
    assert proc.returncode == 0
    txt = digest.read_text(encoding="utf-8")
    assert len(txt.strip().encode("utf-8")) <= 460
    assert "Week: spill 20.0% | hub_ch 4 | kill clean:2 idle:1 err:1" in txt

    eff_data = json.loads(eff.read_text(encoding="utf-8"))
    sc = eff_data["weekly_scorecard"]
    assert sc["spill_pct"] == 20.0
    assert sc["hub_children"] == 4
    assert sc["kill_reason_counts"] == {"completed_cleanup": 2, "idle_retired": 1, "error_abort": 1}


def _run_guard(payload: dict) -> dict:
    env = {
        **os.environ,
        "WM_TRICAMERAL_AMBIENT_OFF": "1",
        "WM_SECRET_PREFLIGHT_OFF": "1",
        "WM_CITADEL_IOC_OFF": "1",
        "WM_MCP_CONFIG_PATH": "/nonexistent/mcp_config.json",
        "WM_SANGHA_DB": "/nonexistent/ide_chat.db",
    }
    env.pop("WM_AGY_BENCH_VANILLA", None)
    env.pop("WM_TIMEOUT_HYGIENE_OFF", None)
    proc = subprocess.run(
        [sys.executable, "-S", "-B", str(PRE_HOOK)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=5,
        check=True,
    )
    return json.loads(proc.stdout)


def test_cua_colab_timeout_hygiene_and_docs() -> None:
    # Unbounded CUA wait denied with hint
    res_bad_cua = _run_guard(
        {
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {
                    "ServerName": "cua",
                    "ToolName": "cua_dispatch",
                    "Arguments": {"action": "act", "params": {"op": "wait_for", "timeoutMs": 90000}},
                },
            }
        }
    )
    assert res_bad_cua["decision"] == "deny"
    assert "[CUA Timeout Hygiene]" in res_bad_cua["reason"]
    assert "30000" in res_bad_cua["reason"]

    # Bounded CUA wait allowed
    res_ok_cua = _run_guard(
        {
            "toolCall": {
                "name": "mcp_cua_cua_dispatch",
                "args": {"action": "act", "params": {"op": "wait_for", "timeoutMs": 15000}},
            }
        }
    )
    assert res_ok_cua["decision"] == "allow"

    # Colab timeout > 600s denied
    res_bad_colab = _run_guard(
        {
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {
                    "ServerName": "colab",
                    "ToolName": "execute_code",
                    "Arguments": {"session": "runtimes/r1/sessions/s1", "code": "print(1)", "timeout": 1200},
                },
            }
        }
    )
    assert res_bad_colab["decision"] == "deny"
    assert "[Colab Timeout Hygiene]" in res_bad_colab["reason"]
    assert "600" in res_bad_colab["reason"]

    # Colab stateful session execute_code without executionId gets actionable reattach hint
    res_hint_colab = _run_guard(
        {
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {
                    "ServerName": "colab",
                    "ToolName": "execute_code",
                    "Arguments": {"session": "runtimes/r1/sessions/s1", "code": "print(1)"},
                },
            }
        }
    )
    assert res_hint_colab["decision"] == "allow"
    assert "executionId" in res_hint_colab.get("reason", "")

    cua_doc = (KIT / "plugin" / "skills" / "browser-cua-routing" / "SKILL.md").read_text(encoding="utf-8")
    colab_doc = (KIT / "plugin" / "skills" / "colab-operator" / "SKILL.md").read_text(encoding="utf-8")
    assert "Timeout Hygiene" in cua_doc and "15000ms" in cua_doc
    assert "Timeout Hygiene" in colab_doc and "COLAB_MCP_TIMEOUT=300" in colab_doc


def test_systemd_ollama_w4_sync() -> None:
    user_sock = (KIT / "systemd" / "ollama" / "user" / "ollama.socket").read_text(encoding="utf-8")
    sys_sock = (KIT / "systemd" / "ollama" / "system" / "ollama.socket").read_text(encoding="utf-8")
    user_svc = (KIT / "systemd" / "ollama" / "user" / "ollama.service").read_text(encoding="utf-8")
    sys_ovr = (KIT / "systemd" / "ollama" / "system" / "ollama.service.d" / "override.conf").read_text(encoding="utf-8")

    assert "Service=ollama-proxy.service" in user_sock
    assert "Service=ollama-proxy.service" in sys_sock
    assert "ExecStartPost=" in user_svc and "/dev/tcp/127.0.0.1/11435" in user_svc
    assert "ExecStartPost=" in sys_ovr and "/dev/tcp/127.0.0.1/11435" in sys_ovr
