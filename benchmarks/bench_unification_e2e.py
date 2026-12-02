#!/usr/bin/env python3
"""End-to-end Unification Plane v2.2 benchmark suite.

Measures:
  1. Engram O(1) 3-byte SHA-256 prefix lookup latency (428 live SIM anchors, µs)
  2. Satkona 5-signal fusion ranking latency (N=50 and N=500 candidates, ms)
  3. Ashby 4-chamber homeostasis evaluation latency (µs)
  4. Full ZodiacalRoundPipeline.step() latency (in-memory vs SQLite WAL)
  5. Live causal hop=0 -> Rust broker -> wm-zodiac serve -> hop=1 probe -> subscriber E2E RTT
  6. Cold CLI `wm-ganying emit` vs persistent in-process `GanYingBus.emit()` latency
"""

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
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
ZODIAC_BIN = REPO_ROOT / "bin" / "wm-zodiac"
GANYING_BIN = REPO_ROOT / "bin" / "wm-ganying"


def _load(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    loader.exec_module(mod)
    return mod


def _pct(vals: list[float], q: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((len(s) - 1) * q))))
    return round(s[idx], 3)


def bench_zodiac_primitives(z, tmp: Path) -> dict[str, Any]:
    # Seed Engram with real live SIM ledger if present, else 400 synthetic anchors
    pipe_mem = z.ZodiacalRoundPipeline(db_path=None)
    sim_live = Path.home() / ".local" / "share" / "whitemagic" / "sim_ledger.jsonl"
    if sim_live.is_file():
        pipe_mem.sync_engram_from_sim(sim_live)
    else:
        for i in range(400):
            pipe_mem.engram.register(f"synthetic-group-{i}", gate="fermentation", gana_opcode=i % 28, sutra="鏡")

    # 1. Engram O(1) lookup (5,000 lookups, mix of hits & misses)
    keys = ["kvm-exec", "cpr-verify", "ganying-emit", "unification-hotpath-v1", "miss-key-xyz"]
    eng_us: list[float] = []
    t0 = time.perf_counter()
    for i in range(5000):
        k = keys[i % len(keys)]
        s0 = time.perf_counter()
        pipe_mem.engram.lookup(k)
        eng_us.append((time.perf_counter() - s0) * 1_000_000.0)
    eng_wall = time.perf_counter() - t0

    # 2. Ashby 4-chamber evaluation (2,000 evals)
    telem = z.AshbyTelemetry(ram_pressure=0.42, latency_p99_us=1200.0, context_utilization=0.35)
    ash_us: list[float] = []
    for _ in range(2000):
        s0 = time.perf_counter()
        pipe_mem.homeostat.evaluate(telem)
        ash_us.append((time.perf_counter() - s0) * 1_000_000.0)

    # 3. Satkona 5-signal ranking (N=50 and N=500)
    def _bench_satkona(n_cands: int, reps: int) -> dict[str, Any]:
        cands = [
            {
                "id": f"doc-{i}",
                "text": f"firecracker kvm provenance digest cache sector_{i % 17} rare_tok_{i}",
                "pagerank": (i % 10) / 10.0,
                "frequency": (i % 9) + 1,
            }
            for i in range(n_cands)
        ]
        lats_ms: list[float] = []
        for _ in range(reps):
            s0 = time.perf_counter()
            z.satkona_rank(cands, query="firecracker provenance digest", recent_texts=["status ok ping"])
            lats_ms.append((time.perf_counter() - s0) * 1000.0)
        return {"candidates": n_cands, "p50_ms": _pct(lats_ms, 0.50), "p99_ms": _pct(lats_ms, 0.99)}

    # 4. Full pipeline step: in-memory vs SQLite WAL persisted
    mem_step_us: list[float] = []
    for i in range(200):
        s0 = time.perf_counter()
        pipe_mem.step(intent=f"kvm-exec-{i % 10}")
        mem_step_us.append((time.perf_counter() - s0) * 1_000_000.0)

    pipe_db = z.ZodiacalRoundPipeline(db_path=tmp / "zodiac_bench.db")
    db_step_ms: list[float] = []
    for i in range(40):
        s0 = time.perf_counter()
        pipe_db.step(intent=f"kvm-exec-{i % 10}")
        db_step_ms.append((time.perf_counter() - s0) * 1000.0)

    return {
        "engram_anchors": pipe_mem.engram.size(),
        "engram_o1_ops_per_sec": round(5000 / max(eng_wall, 1e-6), 1),
        "engram_o1_p50_us": _pct(eng_us, 0.50),
        "engram_o1_p99_us": _pct(eng_us, 0.99),
        "ashby_4chamber_p50_us": _pct(ash_us, 0.50),
        "ashby_4chamber_p99_us": _pct(ash_us, 0.99),
        "satkona_n50": _bench_satkona(50, 50),
        "satkona_n500": _bench_satkona(500, 10),
        "pipeline_step_mem_p50_us": _pct(mem_step_us, 0.50),
        "pipeline_step_mem_p99_us": _pct(mem_step_us, 0.99),
        "pipeline_step_sqlite_p50_ms": _pct(db_step_ms, 0.50),
        "pipeline_step_sqlite_p99_ms": _pct(db_step_ms, 0.99),
    }


def bench_causal_e2e_resonance(z, gy, tmp: Path) -> dict[str, Any]:
    broker_bin = Path.home() / ".local" / "bin" / "wm-ganying-broker"
    sock = tmp / "causal.sock"
    bus_db = tmp / "causal_bus.db"
    z_db = tmp / "causal_zodiac.db"
    vitals = tmp / "vitals_nom.json"
    vitals.write_text(json.dumps({"regime": "nominal", "ts_epoch": time.time()}))

    broker_cmd = (
        [str(broker_bin), "--sock", str(sock)]
        if broker_bin.is_file()
        else [sys.executable, str(GANYING_BIN), "--sock", str(sock), "serve"]
    )
    bproc = subprocess.Popen(broker_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    zproc = None
    try:
        deadline = time.monotonic() + 3.0
        while not sock.exists() and time.monotonic() < deadline:
            time.sleep(0.01)

        # Start reactive wm-zodiac serve pointing at isolated test bus & zodiac DB
        env = {**os.environ, "WM_LAKSHMI_VITALS": str(vitals)}
        zproc = subprocess.Popen(
            [sys.executable, str(ZODIAC_BIN), "--db", str(z_db), "serve", "--bus-db", str(bus_db), "--sock", str(sock)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        time.sleep(0.25)

        # Subscribe downstream listener to `zodiac.probe`
        sub = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sub.connect(str(sock))
        sub.sendall(b"SUB zodiac.probe\n")
        sub.settimeout(2.0)
        time.sleep(0.05)

        bus = gy.GanYingBus(db_path=bus_db, sock_path=sock, vitals_path=vitals)
        causal_rtts_ms: list[float] = []
        buf = b""
        # Emit anomalies across distinct topics so Navamsha sectors subdivide and trigger hop=1 probes
        for i in range(6):
            t0 = time.perf_counter()
            em = bus.emit(topic=f"verify.anom{i}", src="bench-src", msg=f"fail anomaly burst {i}", sutra="證")
            assert em["ok"], em
            # Wait briefly for reactive hop=1 probe (not every emit subdivides; collect those that do)
            sub.settimeout(0.35)
            try:
                while True:
                    chunk = sub.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                    if b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        frame = json.loads(line.decode("utf-8"))
                        if frame.get("hop") == 1 and frame.get("parent") == em["seq"]:
                            causal_rtts_ms.append((time.perf_counter() - t0) * 1000.0)
                            break
            except socket.timeout:
                pass

        # Compare cold Python CLI vs Safe-Rust wm-ganying-emit RPC vs persistent in-process emit
        cold_ms: list[float] = []
        for i in range(5):
            s0 = time.perf_counter()
            subprocess.run(
                [str(GANYING_BIN), "--db", str(bus_db), "--sock", str(sock), "--vitals", str(vitals),
                 "emit", "--topic", f"cli.t{i}", "--src", "cli", "--msg", f"cold-{i}"],
                capture_output=True, check=True,
            )
            cold_ms.append((time.perf_counter() - s0) * 1000.0)

        rpc_sock = sock.with_name(sock.stem + "_rpc.sock")
        rust_emit_bin = Path.home() / ".local" / "bin" / "wm-ganying-emit"
        rust_rpc_ms: list[float] = []
        if rust_emit_bin.is_file() and rpc_sock.exists():
            for i in range(10):
                s0 = time.perf_counter()
                subprocess.run(
                    [str(rust_emit_bin), "--rpc-sock", str(rpc_sock),
                     "--topic", f"rpc.t{i // 4}", "--src", "rust-cli", "--msg", f"rpc-{i}"],
                    capture_output=True, check=True,
                )
                rust_rpc_ms.append((time.perf_counter() - s0) * 1000.0)

        inproc_ms: list[float] = []
        for i in range(20):
            s0 = time.perf_counter()
            bus.emit(topic=f"inproc.t{i // 4}", src="inproc", msg=f"warm-{i}")
            inproc_ms.append((time.perf_counter() - s0) * 1000.0)

        sub.close()
        bus.close()
        cold_p50 = _pct(cold_ms, 0.50)
        rust_p50 = _pct(rust_rpc_ms, 0.50) if rust_rpc_ms else 0.0
        return {
            "broker": broker_bin.name if broker_bin.is_file() else "python",
            "causal_probes_observed": len(causal_rtts_ms),
            "causal_hop0_to_hop1_p50_ms": _pct(causal_rtts_ms, 0.50),
            "causal_hop0_to_hop1_min_ms": round(min(causal_rtts_ms), 3) if causal_rtts_ms else 0.0,
            "cold_python_cli_emit_p50_ms": cold_p50,
            "rust_rpc_cli_emit_p50_ms": rust_p50,
            "rust_rpc_cli_emit_p99_ms": _pct(rust_rpc_ms, 0.99) if rust_rpc_ms else 0.0,
            "rust_rpc_vs_python_cli_speedup_x": round(cold_p50 / max(0.01, rust_p50), 1) if rust_p50 > 0 else 0.0,
            "inproc_bus_emit_p50_ms": _pct(inproc_ms, 0.50),
        }
    finally:
        if zproc is not None:
            zproc.terminate()
            try:
                zproc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                zproc.kill()
        bproc.terminate()
        try:
            bproc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            bproc.kill()


def main() -> int:
    z = _load("wm_zodiac_e2e_bench", ZODIAC_BIN)
    gy = _load("wm_ganying_e2e_bench", GANYING_BIN)
    with tempfile.TemporaryDirectory(prefix="wm-unify-e2e-bench-") as td:
        tmp = Path(td)
        rep = {
            "zodiac_primitives": bench_zodiac_primitives(z, tmp),
            "causal_resonance_e2e": bench_causal_e2e_resonance(z, gy, tmp),
        }
    print(json.dumps(rep, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
