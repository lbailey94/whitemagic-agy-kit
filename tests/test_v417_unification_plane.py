"""Tests for Unification Plane v1: Gan Ying v2 dampened bus, 4-tool wm-unify-mcp, and portable SKILL.md."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
GANYING_BIN = REPO_ROOT / "bin" / "wm-ganying"
UNIFY_MCP_BIN = REPO_ROOT / "bin" / "wm-unify-mcp"
SKILL_MD = REPO_ROOT / "plugin" / "skills" / "sovereign-workflow" / "SKILL.md"


def _load_mod(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


GY = _load_mod("wm_ganying_test", GANYING_BIN)


def _write_vitals(path: Path, regime: str, ctx_tok: int = 40000) -> Path:
    path.write_text(
        json.dumps({"regime": regime, "ctx_tok": ctx_tok, "ts_epoch": time.time()}),
        encoding="utf-8",
    )
    return path


def test_ganying_frame_budget_512_strict_and_truncate(tmp_path: Path) -> None:
    vitals = _write_vitals(tmp_path / "vitals.json", "nominal")
    bus = GY.GanYingBus(db_path=tmp_path / "gy.db", sock_path=tmp_path / "gy.sock", vitals_path=vitals)

    ok_res = bus.emit(
        topic="verify",
        src="test-agent",
        msg="all 42 tests green",
        sutra="證",
        prov="computed",
        cpr="0123456789abcdef:pass",
    )
    assert ok_res["ok"] is True
    assert ok_res["bytes"] <= 512
    assert ok_res["frame"]["cpr"] == "0123456789abcdef:pass"

    oversize = bus.emit(
        topic="dispatch.note",
        src="test-agent",
        msg="x" * 600,
        prov="computed",
    )
    assert oversize["ok"] is False
    assert oversize["reason"] == "frame_exceeds_512_bytes"

    clamped = bus.emit(
        topic="dispatch.note",
        src="test-agent",
        msg="y" * 600,
        prov="computed",
        truncate=True,
    )
    assert clamped["ok"] is True
    assert clamped["bytes"] <= 512


def test_ganying_secret_and_capability_scrub(tmp_path: Path) -> None:
    vitals = _write_vitals(tmp_path / "vitals.json", "nominal")
    bus = GY.GanYingBus(db_path=tmp_path / "gy.db", sock_path=tmp_path / "gy.sock", vitals_path=vitals)

    for bad in ("leaked ghp_123456789", "transfer CommitCapability now", "-----BEGIN RSA PRIVATE KEY-----"):
        res = bus.emit(topic="dispatch.note", src="a1", msg=bad)
        assert res["ok"] is False
        assert res["reason"] == "forbidden_secret_or_capability"


def test_ganying_dedup_hop_cap_and_causal_chain(tmp_path: Path) -> None:
    vitals = _write_vitals(tmp_path / "vitals.json", "nominal")
    bus = GY.GanYingBus(db_path=tmp_path / "gy.db", sock_path=tmp_path / "gy.sock", vitals_path=vitals)

    r0 = bus.emit(topic="sync", src="s1", msg="root event")
    assert r0["ok"] is True
    seq0 = r0["seq"]

    # Duplicate within window rejected
    dup = bus.emit(topic="sync", src="s1", msg="root event")
    assert dup["ok"] is False
    assert dup["reason"] == "duplicate_within_window"

    # Valid causal chain up to hop=3
    r1 = bus.emit(topic="sync", src="s2", msg="hop1", hop=1, parent=seq0)
    r2 = bus.emit(topic="sync", src="s3", msg="hop2", hop=2, parent=r1["seq"])
    r3 = bus.emit(topic="sync", src="s4", msg="hop3", hop=3, parent=r2["seq"])
    assert r1["ok"] and r2["ok"] and r3["ok"]

    # hop > 3 rejected
    r4 = bus.emit(topic="sync", src="s5", msg="hop4", hop=4, parent=r3["seq"])
    assert r4["ok"] is False
    assert r4["reason"] == "hop_limit_exceeded"

    # Non-existent parent rejected
    missing = bus.emit(topic="sync", src="s6", msg="orphan", hop=1, parent=99999)
    assert missing["ok"] is False
    assert missing["reason"] == "parent_not_found"


def test_ganying_token_bucket_rate_limit(tmp_path: Path) -> None:
    vitals = _write_vitals(tmp_path / "vitals.json", "nominal")
    bus = GY.GanYingBus(db_path=tmp_path / "gy.db", sock_path=tmp_path / "gy.sock", vitals_path=vitals)

    ok_count = 0
    dropped = None
    for i in range(12):
        res = bus.emit(topic="burst", src="flooder", msg=f"evt-{i}")
        if res["ok"]:
            ok_count += 1
        else:
            dropped = res
            break
    assert ok_count == int(GY.BUCKET_CAPACITY)
    assert dropped is not None
    assert dropped["reason"] == "rate_limited"


def test_ganying_lakshmi_homeostatic_throttle(tmp_path: Path) -> None:
    vitals = _write_vitals(tmp_path / "vitals.json", "stressed", ctx_tok=155_000)
    bus = GY.GanYingBus(db_path=tmp_path / "gy.db", sock_path=tmp_path / "gy.sock", vitals_path=vitals)

    # Stressed drops routine dispatch chatter, admits verify
    r_drop = bus.emit(topic="dispatch.chatter", src="a1", msg="routine ping")
    assert r_drop["ok"] is False
    assert r_drop["reason"] == "lakshmi_stressed_drop"

    r_verify = bus.emit(topic="verify", src="a1", msg="kvm cpr pass", cpr="abcdef0123456789:pass")
    assert r_verify["ok"] is True

    # Critical drops non-safety and emits rate-limited pour_warn
    _write_vitals(vitals, "critical", ctx_tok=225_000)
    r_crit = bus.emit(topic="verify", src="a1", msg="non-safety during critical")
    assert r_crit["ok"] is False
    assert r_crit["reason"] == "lakshmi_critical_drop"
    assert r_crit["pour_warn_emitted"] is True

    # Second critical drop within 10s suppresses duplicate pour_warn
    r_crit2 = bus.emit(topic="dispatch.x", src="a1", msg="another drop")
    assert r_crit2["ok"] is False
    assert r_crit2["pour_warn_emitted"] is False

    # Safety & pour still pass under critical
    r_pour = bus.emit(topic="pour", src="a1", msg="sealing pool crystal", sutra="息")
    assert r_pour["ok"] is True


def test_ganying_cursors_prune_and_live_uds_push(tmp_path: Path) -> None:
    vitals = _write_vitals(tmp_path / "vitals.json", "nominal")
    sock_path = tmp_path / "gy.sock"
    bus = GY.GanYingBus(db_path=tmp_path / "gy.db", sock_path=sock_path, vitals_path=vitals)

    srv_thread = threading.Thread(target=GY.serve_uds, args=(sock_path, 2.0), daemon=True)
    srv_thread.start()
    deadline = time.monotonic() + 1.5
    while not sock_path.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert sock_path.exists()

    sub = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sub.settimeout(1.5)
    sub.connect(str(sock_path))
    sub.sendall(b"SUB verify\n")
    time.sleep(0.05)

    emitted = bus.emit(topic="verify", src="kvm", msg="live uds fanout ok", cpr="deadbeef01234567:pass")
    assert emitted["ok"] is True
    assert emitted["uds_pushed"] is True

    received_raw = sub.recv(2048).decode("utf-8").strip()
    sub.close()
    received = json.loads(received_raw)
    assert received["topic"] == "verify"
    assert received["seq"] == emitted["seq"]

    # Cursor tail + advance
    t1 = bus.tail(consumer="ide-a", advance_cursor=True)
    assert t1["count"] == 1
    t2 = bus.tail(consumer="ide-a", advance_cursor=True)
    assert t2["count"] == 0

    # Prune old normal events while retaining priority verify events for 72h
    old_ts = int(time.time() * 1000) - (36 * 3600 * 1000)
    bus.emit(topic="dispatch.old", src="a1", msg="stale", ts_ms=old_ts, allow_skew=True)
    pruned = bus.prune()
    assert pruned["deleted"] == 1
    assert pruned["remaining"] == 1
    srv_thread.join(timeout=3.0)


def test_unify_mcp_4_tool_contract_and_bounded_calls(tmp_path: Path) -> None:
    env = os.environ.copy()
    env["WM_GANYING_DB"] = str(tmp_path / "mcp_gy.db")
    env["WM_GANYING_SOCK"] = str(tmp_path / "mcp_gy.sock")
    vitals = _write_vitals(tmp_path / "vitals.json", "nominal")
    env["WM_LAKSHMI_VITALS"] = str(vitals)

    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "wm_dispatch",
                "arguments": {
                    "lane": "ganying",
                    "intent": "unification plane smoke test",
                    "sutra": "應",
                    "prov": "computed",
                    "payload": {"topic": "dispatch.smoke", "src": "pytest"},
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "wm_boot",
                "arguments": {"track": "sangha_army_firecracker", "consumer": "pytest", "include_sim": False},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "wm_verify",
                "arguments": {"mode": "checks", "cmd": "echo unify-ok"},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {
                "name": "wm_pour",
                "arguments": {
                    "track": "sangha_army_firecracker",
                    "summary": "Unification Plane v1 verified",
                    "next_queue": ["optimize mandala hotpath"],
                    "dry_run": True,
                },
            },
        },
    ]
    stdin_payload = "\n".join(json.dumps(r) for r in requests) + "\n"
    proc = subprocess.run(
        [sys.executable, str(UNIFY_MCP_BIN)],
        input=stdin_payload,
        capture_output=True,
        text=True,
        env=env,
        timeout=25,
        check=True,
    )
    lines = [json.loads(ln) for ln in proc.stdout.strip().splitlines() if ln.strip()]
    assert len(lines) == 6

    # Verify EXACTLY 4 tools & < 1,200 schema tokens
    tools = lines[1]["result"]["tools"]
    names = [t["name"] for t in tools]
    assert names == ["wm_boot", "wm_dispatch", "wm_verify", "wm_pour"]
    schema_bytes = len(json.dumps(tools, separators=(",", ":")).encode("utf-8"))
    est_tokens = schema_bytes / 4.0
    assert est_tokens < 1200, f"4-tool schema too heavy: ~{est_tokens:.0f} tokens"

    # Verify every call succeeded and stayed <= 4,096 UTF-8 bytes
    for resp in lines[2:]:
        assert resp["result"]["isError"] is False
        text = resp["result"]["content"][0]["text"]
        assert len(text.encode("utf-8")) <= 4096
        body = json.loads(text)
        assert body["ok"] is True

    boot_body = json.loads(lines[3]["result"]["content"][0]["text"])
    assert boot_body["ganying_last_seq"] >= 1
    assert any(e["topic"] == "dispatch.smoke" for e in boot_body["ganying_events"])


def test_portable_sovereign_workflow_skill_exists() -> None:
    assert SKILL_MD.is_file()
    txt = SKILL_MD.read_text(encoding="utf-8")
    for verb in ("wm_boot", "wm_dispatch", "wm_verify", "wm_pour"):
        assert verb in txt
    assert "Gan Ying v2" in txt
