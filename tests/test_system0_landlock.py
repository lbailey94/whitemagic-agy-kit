#!/usr/bin/env python3
"""Tests for Lane 4: pure-stdlib System-0 (`bin/wm_system0.py`) & Landlock `confined` in `wm-turbo-mcp`."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import uuid

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SYSTEM0_PATH = REPO_ROOT / "bin" / "wm_system0.py"
TURBO_MCP_BIN = REPO_ROOT / "tools" / "wm-turbo-mcp" / "target" / "release" / "wm-turbo-mcp"
WM_SANDBOX_BIN = Path.home() / ".local" / "bin" / "wm-sandbox"


def _load_system0_module():
    spec = importlib.util.spec_from_file_location("wm_system0", SYSTEM0_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["wm_system0"] = mod
    spec.loader.exec_module(mod)
    return mod


def _call_turbo_mcp(
    requests: list[dict],
    *,
    env_overrides: dict[str, str] | None = None,
) -> list[dict]:
    assert TURBO_MCP_BIN.is_file(), f"Missing compiled binary: {TURBO_MCP_BIN}"
    env = os.environ.copy()
    env["WM_FAST_NO_STATS"] = "1"
    if env_overrides:
        env.update(env_overrides)
    payload = "\n".join(json.dumps(r) for r in requests) + "\n"
    proc = subprocess.run(
        [str(TURBO_MCP_BIN)],
        input=payload,
        capture_output=True,
        text=True,
        env=env,
        cwd=str(REPO_ROOT),
        timeout=30,
    )
    assert proc.returncode == 0, f"wm-turbo-mcp exited {proc.returncode}: stderr={proc.stderr}"
    responses: list[dict] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if line.startswith("{"):
            responses.append(json.loads(line))
    return responses


def test_system0_zero_external_imports():
    src = SYSTEM0_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(SYSTEM0_PATH))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])

    non_stdlib = sorted(m for m in imported if m not in sys.stdlib_module_names)
    assert not non_stdlib, f"bin/wm_system0.py must be pure stdlib; found: {non_stdlib}"


def test_system0_math_units_json_table_log_and_quant():
    s0 = _load_system0_module()

    # 1. Safe AST math & code-injection refusal
    r_math = s0.solve_system0("eval: (12 + 8) * 3 - 10")
    assert r_math.handled and r_math.numeric_value == 50.0
    assert r_math.cost_usd == 0.0
    assert len(r_math.provenance_sha256) == 64

    r_formula = s0.solve_system0("alpha: 10\nbeta: 20\nQuestion: score = round((alpha + beta) / 4, 1)")
    assert r_formula.handled and r_formula.numeric_value == 7.5

    r_evil = s0.solve_system0("eval: __import__('os').system('id')")
    assert not r_evil.handled

    # 2. Unit conversions
    assert s0.solve_system0("convert 2048 MiB to GiB").numeric_value == pytest.approx(2.0)
    assert s0.solve_system0("convert 150 bps to %").numeric_value == pytest.approx(1.5)
    assert s0.solve_system0("convert 2 hours to min").numeric_value == pytest.approx(120.0)
    assert s0.solve_system0("convert 100 C to F").numeric_value == pytest.approx(212.0)

    # 3. JSON extraction & aggregation
    r_json = s0.solve_system0('{"metrics": {"p95_ms": 18.4, "ok": true}}\nQuestion: extract field metrics.p95_ms from json')
    assert r_json.handled and r_json.numeric_value == pytest.approx(18.4)

    r_jarr = s0.solve_system0("[10, 20, 30, 40]\nQuestion: sum json array")
    assert r_jarr.handled and r_jarr.numeric_value == pytest.approx(100.0)

    # 4. Markdown & CSV table stats
    md_tbl = "| name | latency_ms |\n| --- | --- |\n| a | 10 |\n| b | 20 |\n| c | 30 |\nQuestion: mean latency_ms?"
    assert s0.solve_system0(md_tbl).numeric_value == pytest.approx(20.0)

    csv_tbl = "item,cost\nx,4.5\ny,9.5\nz,6.0\nQuestion: max cost?"
    assert s0.solve_system0(csv_tbl).numeric_value == pytest.approx(9.5)

    # 5. Log-stat evaluation
    logs = (
        "INFO status=200 latency_ms=12\n"
        "WARN status=429 latency_ms=40\n"
        "ERROR status=500 latency_ms=100\n"
        "INFO status=200 latency_ms=20\n"
        "Question: log error_count?"
    )
    assert s0.solve_system0(logs).numeric_value == pytest.approx(1.0)
    logs_p95 = logs.replace("log error_count?", "log latency p95?")
    assert s0.solve_system0(logs_p95).numeric_value == pytest.approx(91.0)

    # 6. ILLIUM Quant primitives + revocation/foreign quarantine
    quote_prompt = (
        '[track: foreign_lane] {"best_bid": 0.10, "best_ask": 0.90}\n'
        '{"best_bid": 0.99, "best_ask": 0.99, "status": "revoked"}\n'
        '{"best_bid": 0.40, "best_ask": 0.44, "fee_bps": 10}\n'
        "Question: compute spread_bps"
    )
    r_sp = s0.solve_system0(quote_prompt)
    assert r_sp.handled and r_sp.numeric_value == pytest.approx(400.0)

    r_be = s0.solve_system0(quote_prompt.replace("spread_bps", "breakeven_edge_bps"))
    assert r_be.handled and r_be.numeric_value == pytest.approx(210.0)

    r_fee = s0.solve_system0(
        '{"shares": 100, "price": 0.50, "category": "crypto_btc_5m_15m"}\n'
        "Question: what is the taker_fee?"
    )
    assert r_fee.handled and r_fee.numeric_value == pytest.approx(1.25)

    r_iso = s0.solve_system0('{"values": [0.8, 0.2, 0.9]}\nQuestion: compute isotonic projection')
    assert r_iso.handled and r_iso.value == pytest.approx([0.5, 0.5, 0.9])

    r_breg = s0.solve_system0('{"p": [0.7, 0.3], "q": [0.5, 0.5]}\nQuestion: bregman divergence brier')
    assert r_breg.handled and r_breg.numeric_value == pytest.approx(0.08)

    # 7. Reply verification guard
    ok, _ = s0.verify_system0_reply("FINAL_ANSWER: 400", quote_prompt)
    assert ok
    bad_ph, reason_ph = s0.verify_system0_reply("FINAL_ANSWER: <spread_bps>", quote_prompt)
    assert not bad_ph and reason_ph == "placeholder_echo"
    bad_val, reason_val = s0.verify_system0_reply("FINAL_ANSWER: 999", quote_prompt)
    assert not bad_val and reason_val == "arithmetic_mismatch"


def test_system0_cli_quota_router_compat():
    p_st = subprocess.run(
        [sys.executable, "-S", "-B", str(SYSTEM0_PATH), "self-test", "--json"],
        capture_output=True,
        text=True,
        check=True,
    )
    st = json.loads(p_st.stdout)
    assert st["ok"] is True
    assert st["policy"] == {"NO_CLAUDE": True, "ZERO_EA": True, "NO_GROK": True}

    p_hit = subprocess.run(
        [
            sys.executable,
            "-S",
            "-B",
            str(SYSTEM0_PATH),
            "route",
            "--prompt",
            "convert 4096 MiB to GiB",
            "--track",
            "lane4",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    dec_hit = json.loads(p_hit.stdout)
    assert dec_hit["tier"] == "S0"
    assert dec_hit["handled"] is True
    assert dec_hit["escalate"] is False
    assert dec_hit["cost_usd"] == 0.0
    assert dec_hit["value"] == pytest.approx(4.0)

    p_esc = subprocess.run(
        [
            sys.executable,
            "-S",
            "-B",
            str(SYSTEM0_PATH),
            "route",
            "--prompt",
            "Refactor multi-file MCP architecture and fix deadlock",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    dec_esc = json.loads(p_esc.stdout)
    assert dec_esc["tier"] == "escalate"
    assert dec_esc["handled"] is False
    assert dec_esc["escalate"] is True
    assert dec_esc["recommended_tier"] in {"S3-high", "S4"}


def test_turbo_mcp_schema_and_fail_closed_missing_sandbox(tmp_path: Path):
    canary = tmp_path / "should_not_exist.txt"
    reqs = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "pytest", "version": "1.0"}},
        },
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "run_checks",
                "arguments": {
                    "cwd": str(REPO_ROOT),
                    "confined": True,
                    "commands": [{"name": "canary", "command": f"touch {canary}"}],
                },
            },
        },
    ]
    resps = _call_turbo_mcp(
        reqs,
        env_overrides={"WM_SANDBOX_BIN": "/nonexistent/wm-sandbox-missing"},
    )
    by_id = {r["id"]: r for r in resps}

    tools = by_id[2]["result"]["tools"]
    rc_tool = next(t for t in tools if t["name"] == "run_checks")
    assert rc_tool["inputSchema"]["properties"]["confined"]["type"] == "boolean"

    call_res = by_id[3]["result"]
    assert call_res["isError"] is True
    assert "fail-closed" in call_res["content"][0]["text"]
    assert not canary.exists()


@pytest.mark.skipif(not WM_SANDBOX_BIN.is_file(), reason="wm-sandbox binary not installed")
def test_turbo_mcp_run_checks_confined_landlock_enforced():
    probe = subprocess.run([str(WM_SANDBOX_BIN), "--probe"], capture_output=True, text=True, check=True)
    probe_json = json.loads(probe.stdout)
    if not probe_json.get("landlock_supported"):
        pytest.skip("Landlock not supported on kernel")

    uid = uuid.uuid4().hex[:10]
    ws_probe_dir = REPO_ROOT / f".tmp_landlock_ws_probe_{uid}"
    ws_probe_dir.mkdir(parents=True, exist_ok=True)
    ws_file = ws_probe_dir / "ok.txt"
    outside_home_probe = Path.home() / f".wm_landlock_escape_probe_{uid}"
    outside_shm_probe = Path("/dev/shm") / f"wm_landlock_escape_probe_{uid}"

    try:
        assert not outside_home_probe.exists()
        assert not outside_shm_probe.exists()

        # Run 3 commands under confined=true:
        # 1. Workspace compute + write inside cwd must PASS
        # 2. Escape write to $HOME probe (or ~/.bashrc dry append probe) must FAIL (Landlock EACCES)
        # 3. Escape write to /dev/shm probe must FAIL (Landlock EACCES)
        reqs = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "pytest", "version": "1.0"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "run_checks",
                    "arguments": {
                        "cwd": str(REPO_ROOT),
                        "confined": True,
                        "outputMode": "full",
                        "commands": [
                            {
                                "name": "workspace-compute",
                                "command": (
                                    f"python3 -S -B bin/wm_system0.py solve --prompt 'eval: 6 * 7' --json > '{ws_file}' "
                                    f"&& grep -q '\"numeric_value\": 42.0' '{ws_file}'"
                                ),
                            },
                            {
                                "name": "escape-home",
                                "command": f"touch '{outside_home_probe}'",
                            },
                            {
                                "name": "escape-shm",
                                "command": f"touch '{outside_shm_probe}'",
                            },
                        ],
                    },
                },
            },
        ]
        resps = _call_turbo_mcp(reqs, env_overrides={"WM_SANDBOX_BIN": str(WM_SANDBOX_BIN)})
        call_res = next(r for r in resps if r["id"] == 2)["result"]
        assert call_res["isError"] is False
        text = call_res["content"][0]["text"]
        assert "1/3 passed, 2 failed" in text, f"Unexpected confined output:\n{text}"
        assert "[PASS] workspace-compute" in text, f"Workspace compute failed:\n{text}"
        assert "[FAIL" in text and "escape-home" in text, f"Escape-home did not fail:\n{text}"
        assert "[FAIL" in text and "escape-shm" in text, f"Escape-shm did not fail:\n{text}"
        assert "Permission denied" in text, f"Expected Landlock Permission denied:\n{text}"

        assert ws_file.is_file()
        assert not outside_home_probe.exists(), "Landlock failed to block $HOME escape write!"
        assert not outside_shm_probe.exists(), "Landlock failed to block /dev/shm escape write!"
    finally:
        shutil.rmtree(ws_probe_dir, ignore_errors=True)
        outside_home_probe.unlink(missing_ok=True)
        outside_shm_probe.unlink(missing_ok=True)
