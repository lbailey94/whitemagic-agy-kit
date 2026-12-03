#!/usr/bin/env python3
"""End-to-end Unification Plane v2.4 benchmark suite.

Measures:
  1. Engram O(1) 3-byte SHA-256 prefix lookup latency (464+ live SIM anchors, µs)
  2. Satkona 5-signal fusion ranking latency (N=50 and N=500 candidates, ms)
  3. Ashby 4-chamber homeostasis evaluation latency (µs)
  4. Full ZodiacalRoundPipeline.step() latency (in-memory vs SQLite WAL)
  5. Direct Safe-Rust `wm-unifyd` daemon benchmark (isolated temp sockets/DBs):
     - `wm-unifyd` RSS MB (<5 MB verified)
     - Direct `wm-unifyd` UDS RPC emit p50/p99 latency (ms)
     - Causal hop=0 -> `wm-unifyd` -> hop=1 `zodiac.probe` RTT (ms)
  6. Cold Python CLI (`wm-ganying emit`) vs Safe-Rust `wm-ganying-emit` RPC CLI comparison
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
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


def _find_rust_bin(name: str) -> Path | None:
    rel = REPO_ROOT / "tools" / "wm-fleet" / "target" / "release" / name
    if rel.is_file() and os.access(rel, os.X_OK):
        return rel
    local = Path.home() / ".local" / "bin" / name
    if local.is_file() and os.access(local, os.X_OK):
        return local
    hit = shutil.which(name)
    return Path(hit) if hit else None


def _proc_rss_mb(pid: int) -> float:
    for ln in Path(f"/proc/{pid}/status").read_text(encoding="utf-8").splitlines():
        if ln.startswith("VmRSS:"):
            return round(int(ln.split()[1]) / 1024.0, 3)
    return 0.0


def _rpc_emit(rpc_sock: Path, payload: dict[str, Any], timeout_s: float = 2.0) -> dict[str, Any]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as rpc:
        rpc.settimeout(timeout_s)
        rpc.connect(str(rpc_sock))
        rpc.sendall(json.dumps(payload, separators=(",", ":")).encode("utf-8") + b"\n")
        buf = b""
        while b"\n" not in buf:
            chunk = rpc.recv(4096)
            if not chunk:
                break
            buf += chunk
    return json.loads(buf.decode("utf-8").strip())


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


def bench_wm_unifyd_e2e(gy, tmp: Path) -> dict[str, Any]:
    unifyd_bin = _find_rust_bin("wm-unifyd")
    if unifyd_bin is None:
        raise FileNotFoundError("wm-unifyd binary not found in release target, ~/.local/bin, or PATH")
    rust_emit_bin = _find_rust_bin("wm-ganying-emit")

    sock = tmp / "unifyd.sock"
    rpc_sock = tmp / "unifyd_rpc.sock"
    bus_db = tmp / "unifyd_bus.db"
    z_db = tmp / "unifyd_zodiac.db"
    vitals = tmp / "vitals_nom.json"
    vitals.write_text(json.dumps({"regime": "nominal", "ts_epoch": time.time()}))

    env = {
        **os.environ,
        "WM_LAKSHMI_VITALS": str(vitals),
        "WM_GANYING_SOCK": str(sock),
        "WM_GANYING_RPC_SOCK": str(rpc_sock),
    }
    uproc = subprocess.Popen(
        [
            str(unifyd_bin),
            "--sock", str(sock),
            "--rpc-sock", str(rpc_sock),
            "--bus-db", str(bus_db),
            "--zodiac-db", str(z_db),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
    )
    try:
        deadline = time.monotonic() + 3.0
        while not (sock.exists() and rpc_sock.exists()) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert sock.exists() and rpc_sock.exists(), "wm-unifyd sockets did not bind in time"
        assert uproc.poll() is None, f"wm-unifyd exited early: {uproc.returncode}"

        rss_startup_mb = _proc_rss_mb(uproc.pid)

        # Subscribe downstream listener to `zodiac.probe` on wm-unifyd broker socket
        sub = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sub.connect(str(sock))
        sub.sendall(b"SUB zodiac.probe\n")
        sub.settimeout(2.0)
        time.sleep(0.05)

        # 1. Causal hop=0 -> wm-unifyd -> hop=1 `zodiac.probe` RTT
        causal_rtts_ms: list[float] = []
        buf = b""
        for i in range(8):
            t0 = time.perf_counter()
            em = _rpc_emit(
                rpc_sock,
                {
                    "topic": f"verify.anom{i}",
                    "src": "bench-src",
                    "sutra": "證",
                    "prov": "computed",
                    "msg": f"fail anomaly burst {i}",
                },
            )
            assert em.get("ok") is True, em
            sub.settimeout(0.35)
            try:
                while True:
                    chunk = sub.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        if not line.strip():
                            continue
                        frame = json.loads(line.decode("utf-8"))
                        if frame.get("hop") == 1 and frame.get("parent") == em["seq"]:
                            causal_rtts_ms.append((time.perf_counter() - t0) * 1000.0)
                            break
                    else:
                        continue
                    break
            except socket.timeout:
                pass

        # 2. Direct wm-unifyd UDS RPC emit latency (p50/p99 across 50 emits)
        unifyd_rpc_ms: list[float] = []
        for i in range(50):
            s0 = time.perf_counter()
            resp = _rpc_emit(
                rpc_sock,
                {
                    "topic": f"unifyd.rpc.t{i // 4}",
                    "src": "bench-rpc",
                    "sutra": "行",
                    "prov": "computed",
                    "msg": f"direct-rpc-{i}",
                },
            )
            unifyd_rpc_ms.append((time.perf_counter() - s0) * 1000.0)
            assert resp.get("ok") is True, resp

        # 3. Cold Python CLI (`wm-ganying emit`) vs Safe-Rust `wm-ganying-emit` RPC CLI vs in-proc
        cold_ms: list[float] = []
        for i in range(5):
            s0 = time.perf_counter()
            subprocess.run(
                [
                    str(GANYING_BIN),
                    "--db", str(bus_db),
                    "--sock", str(sock),
                    "--vitals", str(vitals),
                    "emit",
                    "--topic", f"cli.t{i}",
                    "--src", "cli",
                    "--msg", f"cold-{i}",
                ],
                capture_output=True,
                check=True,
            )
            cold_ms.append((time.perf_counter() - s0) * 1000.0)

        rust_cli_ms: list[float] = []
        if rust_emit_bin is not None:
            for i in range(15):
                s0 = time.perf_counter()
                subprocess.run(
                    [
                        str(rust_emit_bin),
                        "--rpc-sock", str(rpc_sock),
                        "--topic", f"rustcli.t{i // 4}",
                        "--src", "rust-cli",
                        "--msg", f"rpc-cli-{i}",
                    ],
                    capture_output=True,
                    check=True,
                )
                rust_cli_ms.append((time.perf_counter() - s0) * 1000.0)

        bus = gy.GanYingBus(db_path=bus_db, sock_path=sock, vitals_path=vitals)
        inproc_ms: list[float] = []
        for i in range(20):
            s0 = time.perf_counter()
            em = bus.emit(topic=f"inproc.t{i // 4}", src="inproc", msg=f"warm-{i}")
            assert em.get("ok") is True, em
            inproc_ms.append((time.perf_counter() - s0) * 1000.0)
        bus.close()
        sub.close()

        rss_mb = _proc_rss_mb(uproc.pid)
        assert rss_mb < 5.0, f"wm-unifyd RSS exceeded 5.0 MB: {rss_mb:.3f} MB"

        cold_p50 = _pct(cold_ms, 0.50)
        rust_cli_p50 = _pct(rust_cli_ms, 0.50) if rust_cli_ms else 0.0
        unifyd_rpc_p50 = _pct(unifyd_rpc_ms, 0.50)
        return {
            "daemon": "wm-unifyd",
            "wm_unifyd_rss_startup_mb": rss_startup_mb,
            "wm_unifyd_rss_mb": rss_mb,
            "wm_unifyd_rss_under_5mb": rss_mb < 5.0,
            "wm_unifyd_rpc_emit_samples": len(unifyd_rpc_ms),
            "wm_unifyd_rpc_emit_p50_ms": unifyd_rpc_p50,
            "wm_unifyd_rpc_emit_p99_ms": _pct(unifyd_rpc_ms, 0.99),
            "causal_probes_observed": len(causal_rtts_ms),
            "causal_hop0_to_hop1_p50_ms": _pct(causal_rtts_ms, 0.50),
            "causal_hop0_to_hop1_p99_ms": _pct(causal_rtts_ms, 0.99),
            "causal_hop0_to_hop1_min_ms": round(min(causal_rtts_ms), 3) if causal_rtts_ms else 0.0,
            "cold_python_cli_emit_p50_ms": cold_p50,
            "cold_python_cli_emit_p99_ms": _pct(cold_ms, 0.99),
            "wm_ganying_emit_rpc_p50_ms": rust_cli_p50,
            "wm_ganying_emit_rpc_p99_ms": _pct(rust_cli_ms, 0.99) if rust_cli_ms else 0.0,
            "rust_rpc_vs_python_cli_speedup_x": round(cold_p50 / max(0.01, rust_cli_p50), 1) if rust_cli_p50 > 0 else 0.0,
            "direct_rpc_vs_python_cli_speedup_x": round(cold_p50 / max(0.01, unifyd_rpc_p50), 1) if unifyd_rpc_p50 > 0 else 0.0,
            "inproc_bus_emit_p50_ms": _pct(inproc_ms, 0.50),
        }
    finally:
        uproc.terminate()
        try:
            uproc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            uproc.kill()


def main() -> int:
    z = _load("wm_zodiac_e2e_bench", ZODIAC_BIN)
    gy = _load("wm_ganying_e2e_bench", GANYING_BIN)
    with tempfile.TemporaryDirectory(prefix="wm-unify-e2e-bench-") as td:
        tmp = Path(td)
        rep = {
            "zodiac_primitives": bench_zodiac_primitives(z, tmp),
            "wm_unifyd_e2e": bench_wm_unifyd_e2e(gy, tmp),
        }
    print(json.dumps(rep, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
