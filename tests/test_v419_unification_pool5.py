"""Pool #5 Unification Plane v2.3 test suite:
1. Unified L0->L3 Recall Cascade + Auto-Engram Promotion + <950-tok 4-tool MCP schema
2. Retry advice (Satkona/Engram SIM negative-knowledge + Agni 360/7 anti-thrash)
3. Idle-budgeted Ashby nominal-gated $0 Curiosity Probe resolver + Intrinsic CPR Gate
4. Safe-Rust wm-unifyd single daemon (<5 MB RSS, broker + RPC + causal hop0->hop1 probe)
5. VPS 72h soak heartbeat bridge payload formatting
6. A/B Unification Capability Eval end-to-end pass
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BIN_DIR = REPO_ROOT / "bin"


def _load(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    loader.exec_module(mod)
    return mod


def test_l0_to_l3_cascade_and_auto_engram_promotion(tmp_path: Path) -> None:
    zd = _load("wm_zodiac_p5", BIN_DIR / "wm-zodiac")
    sim_p = tmp_path / "sim.jsonl"
    sim_p.write_text(
        json.dumps(
            {
                "event": "experiment",
                "id": "sim-p5-1",
                "status": "reverted",
                "problem_group": "snap-clock-sync",
                "target": "kvm_exec.py",
                "rationale": "firecracker snapshot clock tls error",
                "observed": "Always run OP_SET_TIME alongside OP_SEED_RNG",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    pipe = zd.ZodiacalRoundPipeline(db_path=tmp_path / "z.db")
    # 1st recall: L1 SIM hit, reuse_count=1 (not promoted yet)
    r1 = pipe.cascade_recall(
        "firecracker snapshot clock tls",
        sim_ledger=sim_p,
        waterfall_root=tmp_path / "wf",
        gen3_dir=tmp_path / "g3",
        auto_promote=True,
        stimulate_curiosity=False,
    )
    assert r1["ok"] is True
    assert r1["hit_tier"] == "L1_waterfall_sim"
    assert not pipe.engram.lookup("snap-clock-sync")["hit"]

    # 2nd recall: reuse_count >= 2 triggers automatic promotion into version-pinned EngramPrefixTable
    r2 = pipe.cascade_recall(
        "firecracker snapshot clock tls",
        sim_ledger=sim_p,
        waterfall_root=tmp_path / "wf",
        gen3_dir=tmp_path / "g3",
        auto_promote=True,
        stimulate_curiosity=False,
    )
    assert any(p.get("promoted") and p.get("key") == "snap-clock-sync" for p in r2["auto_promoted"])
    hit = pipe.engram.lookup("snap-clock-sync")
    assert hit["hit"] is True
    assert hit["anchor"]["version"] == "unify-v1"

    # Immediate promotion on pass CPR 0.5.3 receipt
    pr_cpr = pipe.promote_to_engram(
        key_text="dual-cpr-verified-invariant",
        source="gen3",
        cpr_ref="0123456789abcdef:pass",
    )
    assert pr_cpr["promoted"] is True
    assert pr_cpr["reason"] == "cpr_pass"
    assert pipe.engram.lookup("dual-cpr-verified-invariant")["hit"] is True


def test_retry_advice_and_ashby_idle_probe_resolver(tmp_path: Path) -> None:
    zd = _load("wm_zodiac_p5_retry", BIN_DIR / "wm-zodiac")
    sim_p = tmp_path / "sim.jsonl"
    sim_p.write_text(
        json.dumps(
            {
                "event": "experiment",
                "id": "sim-p5-2",
                "status": "reverted",
                "problem_group": "pem-glob-block",
                "target": "gate_lite",
                "rationale": "ephemeral test CA pem blocked",
                "observed": "Use *.crt instead of *.pem",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    pipe = zd.ZodiacalRoundPipeline(db_path=tmp_path / "z2.db")
    a1 = pipe.retry_advice(intent="fix pem test CA", attempt=2, last_error="pre_command blocked *.pem", sim_ledger=sim_p)
    a2 = pipe.retry_advice(intent="fix pem test CA", attempt=3, last_error="pre_command blocked *.pem", sim_ledger=sim_p)
    assert a1["ok"] is True and a2["ok"] is True
    assert a1["strategy_shift"] != a2["strategy_shift"]
    assert "crt" in a1["prompt_injection"].lower()

    # Emit one curiosity probe and test Ashby nominal-gate + Intrinsic CPR Gate
    pipe.curiosity.stimulate("unexplored frontier", gana_opcode=3, tension_boost=0.80)
    pid = pipe.curiosity.probes[-1].probe_id

    # Stressed telemetry -> Ashby blocks idle probe resolver
    blocked = pipe.resolve_open_probes_idle(
        telemetry=zd.AshbyTelemetry(ram_pressure=0.92, context_utilization=0.85),
        emit_bus=False,
    )
    assert blocked["skipped"] is True
    assert blocked["reason"] == "ashby_not_nominal"

    # Nominal telemetry without CPR -> held open with write_authority=False
    held = pipe.resolve_open_probes_idle(
        telemetry=zd.AshbyTelemetry(ram_pressure=0.20, context_utilization=0.20),
        emit_bus=False,
    )
    assert held["skipped"] is False
    assert held["results"][0]["action"] == "held_open_needs_cpr_pass"
    assert held["results"][0]["write_authority"] is False

    # Nominal telemetry WITH valid pass CPR -> resolved!
    ok_res = pipe.resolve_open_probes_idle(
        telemetry=zd.AshbyTelemetry(ram_pressure=0.20, context_utilization=0.20),
        cpr_evidence_map={pid: "fedcba9876543210:pass"},
        emit_bus=False,
    )
    assert ok_res["results"][0]["action"] == "resolved_with_cpr"
    assert ok_res["open_after"] == 0


def test_mcp_schema_under_950_tokens_and_soak_bridge_payload() -> None:
    mcp = _load("wm_unify_mcp_p5", BIN_DIR / "wm-unify-mcp")
    assert [t["name"] for t in mcp.TOOLS] == ["wm_boot", "wm_dispatch", "wm_verify", "wm_pour"]
    schema_tok = len(json.dumps(mcp.TOOLS, separators=(",", ":")).encode("utf-8")) / 4.0
    assert schema_tok < 950.0, f"schema too large: {schema_tok}"

    sb = _load("wm_soak_bridge_p5", BIN_DIR / "wm-soak-bridge")
    hb = sb.build_heartbeat_payload(
        {
            "healthy": True,
            "sources": {
                "local": {"total_completed_cycles": 110, "total_failed_cycles": 0, "total_usd_minor": 2200, "latest_p50_ms": 153.3, "all_zero_host_drift": True, "all_billing_reconciled": True},
                "vps": {"total_completed_cycles": 500, "total_failed_cycles": 0, "total_usd_minor": 10000, "latest_p50_ms": 340.3, "all_zero_host_drift": True, "all_billing_reconciled": True, "latest_statement_sha256": "sha256:405489b19b1cd247deadbeef"},
            },
        }
    )
    assert hb["combined_cycles"] == 610
    assert hb["cpr"] == "405489b19b1cd247:pass"
    assert hb["healthy"] is True

    # Verify redundant wm-soak-bridge.timer is retired in favor of native wm-unifyd --vps-soak-ssh
    assert not (REPO_ROOT / "systemd" / "wm-soak-bridge.timer").exists()
    assert (REPO_ROOT / "systemd" / "wm-soak-bridge.timer.deprecated").is_file()
    unifyd_unit = (REPO_ROOT / "systemd" / "wm-unifyd.service").read_text(encoding="utf-8")
    assert "--vps-soak-ssh" in unifyd_unit


def test_wm_unifyd_single_rust_daemon_under_5mb_and_causal_probe(tmp_path: Path) -> None:
    bin_p = REPO_ROOT / "tools" / "wm-fleet" / "target" / "release" / "wm-unifyd"
    if not bin_p.is_file():
        bin_p = Path.home() / ".local" / "bin" / "wm-unifyd"
    assert bin_p.is_file(), "wm-unifyd binary not built"
    bs = tmp_path / "gy.sock"
    rs = tmp_path / "rpc.sock"
    p = subprocess.Popen(
        [str(bin_p), "--sock", str(bs), "--rpc-sock", str(rs), "--bus-db", str(tmp_path / "gy.db"), "--zodiac-db", str(tmp_path / "z.db")]
    )
    try:
        for _ in range(50):
            if bs.exists() and rs.exists():
                break
            time.sleep(0.04)
        assert bs.exists() and rs.exists()
        rss_mb = 0.0
        for ln in Path(f"/proc/{p.pid}/status").read_text(encoding="utf-8").splitlines():
            if ln.startswith("VmRSS:"):
                rss_mb = int(ln.split()[1]) / 1024.0
        assert rss_mb < 5.0, f"wm-unifyd RSS exceeded 5MB: {rss_mb:.2f}MB"

        sub = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sub.settimeout(2.0)
        sub.connect(str(bs))
        sub.sendall(b"SUB *\n")
        time.sleep(0.05)

        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as rpc:
            rpc.settimeout(2.0)
            rpc.connect(str(rs))
            rpc.sendall(json.dumps({"topic": "verify.fail", "src": "pytest", "sutra": "證", "prov": "computed", "msg": "kvm timeout fail"}).encode() + b"\n")
            resp = json.loads(rpc.recv(2048).decode().strip())
        assert resp["ok"] is True

        frames = []
        buf = b""
        deadline = time.perf_counter() + 1.5
        while len(frames) < 2 and time.perf_counter() < deadline:
            buf += sub.recv(4096)
            while b"\n" in buf:
                ln, buf = buf.split(b"\n", 1)
                if ln.strip():
                    frames.append(json.loads(ln.decode()))
        sub.close()
        assert frames[0]["topic"] == "verify.fail"
        assert frames[1]["topic"] == "zodiac.probe"
        assert frames[1]["hop"] == 1
        assert frames[1]["parent"] == frames[0]["seq"]
    finally:
        p.terminate()
        p.wait(timeout=3)


def test_ab_unification_capability_eval_passes(tmp_path: Path) -> None:
    out_json = tmp_path / "eval_out.json"
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "benchmarks" / "eval_unification_capability.py"), "--out", str(out_json)],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    data = json.loads(out_json.read_text(encoding="utf-8"))
    assert data["all_pass"] is True
    assert data["dim1_first_attempt_solve"]["unify_first_attempt_rate"] == 1.0
    assert data["dim2_token_cache_efficiency"]["schema_under_950_tok"] is True
    assert data["dim3_safety_catch_rate"]["unify_catch_rate"] == 1.0
    assert data["dim4_cross_ide_continuity"]["unify_continuity_fidelity"] == 1.0
