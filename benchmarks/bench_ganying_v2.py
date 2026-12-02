#!/usr/bin/env python3
"""Rigorous throughput & latency benchmark suite for Gan Ying v2 (wm-ganying).

Measures:
  1. Single-writer SQLite WAL emit throughput & p50/p95/p99 latency
  2. Multi-writer SQLite WAL contention (4 and 8 concurrent worker processes)
  3. Live UDS broker fanout p50/p95/p99 delivery latency (1, 4, 16 subscribers)
  4. Anti-storm saturation (token-bucket cap, dedup rejection, hop>3 rejection)
  5. Lakshmi regime transition latency (nominal -> conserving -> stressed -> critical)

Supports benchmarking either the Python broker (`wm-ganying serve`) or an external
Safe-Rust broker binary via `--broker-bin`.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import importlib.machinery
import importlib.util
import json
import os
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
GANYING_BIN = REPO_ROOT / "bin" / "wm-ganying"


def _load_gy():
    loader = importlib.machinery.SourceFileLoader("wm_ganying_bench_mod", str(GANYING_BIN))
    spec = importlib.util.spec_from_loader("wm_ganying_bench_mod", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["wm_ganying_bench_mod"] = mod
    loader.exec_module(mod)
    return mod


def _pct(vals: list[float], q: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((len(s) - 1) * q))))
    return round(s[idx], 3)


def bench_single_writer(gy, tmp: Path, n: int = 200) -> dict[str, Any]:
    db = tmp / "single.db"
    sock = tmp / "none.sock"
    vitals = tmp / "v_nom.json"
    vitals.write_text(json.dumps({"regime": "nominal", "ts_epoch": time.time()}))
    bus = gy.GanYingBus(db_path=db, sock_path=sock, vitals_path=vitals)

    lats_ms: list[float] = []
    ok_count = 0
    t0 = time.perf_counter()
    for i in range(n):
        # Spread across distinct topics to avoid hitting the 8-token per-(src|topic) storm bucket
        topic = f"bench.s{i // 6}"
        s0 = time.perf_counter()
        res = bus.emit(topic=topic, src="bench", msg=f"single-event-{i}", sutra="應")
        lats_ms.append((time.perf_counter() - s0) * 1000.0)
        if res.get("ok"):
            ok_count += 1
    wall_s = time.perf_counter() - t0
    return {
        "n": n,
        "ok": ok_count,
        "wall_ms": round(wall_s * 1000.0, 2),
        "ops_per_sec": round(ok_count / max(wall_s, 1e-6), 1),
        "p50_ms": _pct(lats_ms, 0.50),
        "p95_ms": _pct(lats_ms, 0.95),
        "p99_ms": _pct(lats_ms, 0.99),
    }


def _worker_emit_batch(args: tuple[str, str, int, int]) -> dict[str, Any]:
    db_str, vitals_str, wid, count = args
    gy = _load_gy()
    bus = gy.GanYingBus(
        db_path=Path(db_str),
        sock_path=Path(db_str).parent / "none.sock",
        vitals_path=Path(vitals_str),
    )
    lats_ms: list[float] = []
    ok = 0
    errs = 0
    for i in range(count):
        topic = f"mw.w{wid}.b{i // 6}"
        s0 = time.perf_counter()
        try:
            res = bus.emit(topic=topic, src=f"w{wid}", msg=f"w{wid}-e{i}", sutra="合")
            if res.get("ok"):
                ok += 1
            else:
                errs += 1
        except Exception:
            errs += 1
        lats_ms.append((time.perf_counter() - s0) * 1000.0)
    return {"ok": ok, "errs": errs, "lats_ms": lats_ms}


def bench_multi_writer(tmp: Path, workers: int = 4, per_worker: int = 40) -> dict[str, Any]:
    db = tmp / f"multi_{workers}.db"
    vitals = tmp / f"v_mw_{workers}.json"
    vitals.write_text(json.dumps({"regime": "nominal", "ts_epoch": time.time()}))
    gy = _load_gy()
    # Initialize schema before spawning writers
    gy.GanYingBus(db_path=db, sock_path=tmp / "none.sock", vitals_path=vitals)

    t0 = time.perf_counter()
    with concurrent.futures.ProcessPoolExecutor(max_workers=workers) as ex:
        results = list(
            ex.map(
                _worker_emit_batch,
                [(str(db), str(vitals), w, per_worker) for w in range(workers)],
            )
        )
    wall_s = time.perf_counter() - t0
    all_lats = [x for r in results for x in r["lats_ms"]]
    ok_total = sum(r["ok"] for r in results)
    err_total = sum(r["errs"] for r in results)
    return {
        "workers": workers,
        "total_attempted": workers * per_worker,
        "ok": ok_total,
        "errors": err_total,
        "wall_ms": round(wall_s * 1000.0, 2),
        "ops_per_sec": round(ok_total / max(wall_s, 1e-6), 1),
        "p50_ms": _pct(all_lats, 0.50),
        "p95_ms": _pct(all_lats, 0.95),
        "p99_ms": _pct(all_lats, 0.99),
    }


def bench_uds_fanout(tmp: Path, broker_cmd: list[str], subscribers_n: int = 4, messages: int = 200) -> dict[str, Any]:
    sock_path = tmp / f"uds_{subscribers_n}_{os.getpid()}.sock"
    if sock_path.exists():
        sock_path.unlink()
    cmd = [c.replace("{SOCK}", str(sock_path)) for c in broker_cmd]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 3.0
        while not sock_path.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        if not sock_path.exists():
            return {"ok": False, "error": "broker_socket_not_ready"}

        subs: list[socket.socket] = []
        recv_times: list[dict[int, float]] = [{} for _ in range(subscribers_n)]
        stop_ev = threading.Event()

        def _reader(idx: int, s: socket.socket) -> None:
            buf = b""
            s.settimeout(0.5)
            while not stop_ev.is_set() and len(recv_times[idx]) < messages:
                try:
                    chunk = s.recv(65536)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                now = time.perf_counter()
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if not line:
                        continue
                    try:
                        obj = json.loads(line.decode("utf-8"))
                        seq = int(obj["seq"])
                        recv_times[idx][seq] = now
                    except Exception:
                        pass

        threads: list[threading.Thread] = []
        for idx in range(subscribers_n):
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.connect(str(sock_path))
            s.sendall(b"SUB bench.uds\n")
            subs.append(s)
            t = threading.Thread(target=_reader, args=(idx, s), daemon=True)
            t.start()
            threads.append(t)

        time.sleep(0.05)  # Allow broker to register all SUB lines

        pub = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        pub.connect(str(sock_path))
        send_times: dict[int, float] = {}
        t0 = time.perf_counter()
        for seq in range(1, messages + 1):
            frame = json.dumps(
                {"v": 2, "seq": seq, "ts_ms": 1, "topic": "bench.uds", "src": "pub", "msg": f"m{seq}"},
                separators=(",", ":"),
            ).encode("utf-8")
            send_times[seq] = time.perf_counter()
            pub.sendall(b"PUB " + frame + b"\n")
        pub_wall_s = time.perf_counter() - t0

        # Wait up to 2s for fanout drain
        wait_end = time.monotonic() + 2.0
        while time.monotonic() < wait_end and any(len(rt) < messages for rt in recv_times):
            time.sleep(0.005)
        stop_ev.set()
        for t in threads:
            t.join(timeout=0.5)
        pub.close()
        for s in subs:
            s.close()

        e2e_us: list[float] = []
        delivered = 0
        for rt in recv_times:
            delivered += len(rt)
            for seq, r_ts in rt.items():
                if seq in send_times:
                    e2e_us.append((r_ts - send_times[seq]) * 1_000_000.0)
        expected = subscribers_n * messages
        # Also measure true unqueued 1-message fanout latency (50 paced pings) without burst GIL queueing
        paced_us: list[float] = []
        sub_p = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sub_p.connect(str(sock_path))
        sub_p.sendall(b"SUB bench.paced\n")
        sub_p.settimeout(1.0)
        pub_p = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        pub_p.connect(str(sock_path))
        time.sleep(0.02)
        pbuf = b""
        for i in range(50):
            frame = json.dumps(
                {"v": 2, "seq": i + 1, "ts_ms": 1, "topic": "bench.paced", "src": "pub", "msg": f"p{i}"},
                separators=(",", ":"),
            ).encode("utf-8")
            t_send = time.perf_counter()
            pub_p.sendall(b"PUB " + frame + b"\n")
            while b"\n" not in pbuf:
                chunk = sub_p.recv(4096)
                if not chunk:
                    break
                pbuf += chunk
            if b"\n" in pbuf:
                _, pbuf = pbuf.split(b"\n", 1)
                paced_us.append((time.perf_counter() - t_send) * 1_000_000.0)
        pub_p.close()
        sub_p.close()

        return {
            "ok": True,
            "subscribers": subscribers_n,
            "messages": messages,
            "delivered": delivered,
            "expected": expected,
            "delivery_pct": round(100.0 * delivered / max(1, expected), 2),
            "pub_msgs_per_sec": round(messages / max(pub_wall_s, 1e-6), 1),
            "fanout_burst_p50_us": _pct(e2e_us, 0.50),
            "fanout_burst_p99_us": _pct(e2e_us, 0.99),
            "paced_rtt_p50_us": _pct(paced_us, 0.50),
            "paced_rtt_p99_us": _pct(paced_us, 0.99),
        }
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            proc.kill()


def bench_antistorm_and_lakshmi(gy, tmp: Path) -> dict[str, Any]:
    db = tmp / "storm.db"
    vitals = tmp / "v_storm.json"
    vitals.write_text(json.dumps({"regime": "nominal", "ts_epoch": time.time()}))
    bus = gy.GanYingBus(db_path=db, sock_path=tmp / "none.sock", vitals_path=vitals)

    # 1. Burst 40 distinct messages on single (src|topic): expect 8 admitted, 32 rate-limited
    admitted = 0
    rate_limited = 0
    drop_lats_ms: list[float] = []
    for i in range(40):
        s0 = time.perf_counter()
        r = bus.emit(topic="storm.flood", src="flooder", msg=f"burst-{i}")
        dt = (time.perf_counter() - s0) * 1000.0
        if r.get("ok"):
            admitted += 1
        elif r.get("reason") == "rate_limited":
            rate_limited += 1
            drop_lats_ms.append(dt)

    # 2. Dedup rejection + hop>3 rejection
    r_dup = bus.emit(topic="storm.flood", src="flooder", msg="burst-0")
    r_hop = bus.emit(topic="storm.hop", src="flooder", msg="deep", hop=4, parent=1)

    # 3. Lakshmi regime transitions
    regime_results = {}
    for reg in ("nominal", "conserving", "stressed", "critical"):
        vitals.write_text(json.dumps({"regime": reg, "ts_epoch": time.time()}))
        s0 = time.perf_counter()
        r_noise = bus.emit(topic=f"noise.{reg}", src="tester", msg=f"msg-{reg}")
        r_safe = bus.emit(topic="safety", src="tester", msg=f"safe-{reg}")
        regime_results[reg] = {
            "noise_ok": bool(r_noise.get("ok")),
            "noise_reason": r_noise.get("reason"),
            "safety_ok": bool(r_safe.get("ok")),
            "transition_ms": round((time.perf_counter() - s0) * 1000.0, 3),
        }

    return {
        "storm_admitted": admitted,
        "storm_rate_limited": rate_limited,
        "storm_drop_p50_ms": _pct(drop_lats_ms, 0.50),
        "storm_drop_p99_ms": _pct(drop_lats_ms, 0.99),
        "dedup_blocked": (not r_dup.get("ok")) and r_dup.get("reason") == "duplicate_within_window",
        "hop4_blocked": (not r_hop.get("ok")) and r_hop.get("reason") == "hop_limit_exceeded",
        "lakshmi_transitions": regime_results,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Gan Ying v2 throughput & latency benchmark suite")
    ap.add_argument("--broker-bin", default="", help="Optional Safe-Rust broker binary path (takes --sock <path>)")
    ap.add_argument("--single-n", type=int, default=200)
    ap.add_argument("--uds-msgs", type=int, default=200)
    args = ap.parse_args()

    gy = _load_gy()
    if args.broker_bin:
        broker_cmd = [args.broker_bin, "--sock", "{SOCK}"]
        broker_label = Path(args.broker_bin).name
    else:
        broker_cmd = [sys.executable, str(GANYING_BIN), "--sock", "{SOCK}", "serve"]
        broker_label = "python-wm-ganying-serve"

    with tempfile.TemporaryDirectory(prefix="wm-ganying-bench-") as td:
        tmp = Path(td)
        report = {
            "broker": broker_label,
            "single_writer": bench_single_writer(gy, tmp, n=args.single_n),
            "multi_writer_4": bench_multi_writer(tmp, workers=4, per_worker=40),
            "multi_writer_8": bench_multi_writer(tmp, workers=8, per_worker=30),
            "uds_fanout_1": bench_uds_fanout(tmp, broker_cmd, subscribers_n=1, messages=args.uds_msgs),
            "uds_fanout_4": bench_uds_fanout(tmp, broker_cmd, subscribers_n=4, messages=args.uds_msgs),
            "uds_fanout_16": bench_uds_fanout(tmp, broker_cmd, subscribers_n=16, messages=args.uds_msgs),
            "antistorm_lakshmi": bench_antistorm_and_lakshmi(gy, tmp),
        }
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
