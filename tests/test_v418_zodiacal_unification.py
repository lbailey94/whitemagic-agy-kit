"""Deterministic unit tests for Alchemical Zodiacal Unification Primitives (bin/wm-zodiac)."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import math
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ZODIAC_BIN = REPO_ROOT / "bin" / "wm-zodiac"


def _load_zodiac():
    if "wm_zodiac_test_mod" in sys.modules:
        return sys.modules["wm_zodiac_test_mod"]
    loader = importlib.machinery.SourceFileLoader("wm_zodiac_test_mod", str(ZODIAC_BIN))
    spec = importlib.util.spec_from_loader("wm_zodiac_test_mod", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["wm_zodiac_test_mod"] = mod
    loader.exec_module(mod)
    return mod


_Z = _load_zodiac()


def test_12_gates_and_28_ganas_invariants():
    z = _load_zodiac()
    assert len(z.ALCHEMICAL_GATES) == 12
    assert len(z.GANA_28_NAMES) == 28
    assert len({g.gate for g in z.ALCHEMICAL_GATES}) == 12
    assert len({g.seat for g in z.ALCHEMICAL_GATES}) == 12
    assert len({g.sutra for g in z.ALCHEMICAL_GATES}) == 12
    assert math.isclose(sum(z.SATKONA_WEIGHTS.values()), 1.0, rel_tol=1e-9)
    for op in range(28):
        meta = z.gana_metadata(op)
        assert meta["opcode"] == op
        assert meta["wu_xing"] in z.WU_XING_CYCLE
        assert meta["polarity"] in ("yang", "yin")


def test_agni_360_div_7_ergodic_stride_and_anti_thrash():
    z = _load_zodiac()
    sched = z.AgniStrideScheduler()
    gates_visited = set()
    ganas_visited = set()
    angles = []
    for _ in range(28):
        st = sched.advance()
        gates_visited.add(st.gate.gate)
        ganas_visited.add(st.gana_opcode)
        angles.append(st.angle_deg)
    # Prime-7 spiral and coprime-5 Gana stride achieve full ergodic coverage
    assert len(gates_visited) == 12
    assert len(ganas_visited) == 28
    assert math.isclose(angles[0], 360.0 / 7.0, rel_tol=1e-5)

    # Critical homeostasis forces Digestion / Quiesce (息)
    crit = sched.advance(regime="critical")
    assert crit.gate.gate == "digestion"
    assert crit.gate.sutra == "息"

    # Anti-thrash jumps away if the same (gate, target) repeats within window
    s2 = z.AgniStrideScheduler()
    s2._recent_keys.append((7, "hot-target"))  # step 1 -> gate_idx=(1*7)%12=7
    step1 = s2.advance("hot-target")
    assert step1.thrash_averted is True
    assert step1.gate.index != 8  # gate_idx=7 is index=8 (Filtration)


def test_engram_o1_prefix_lookup_and_version_pin():
    z = _load_zodiac()
    tbl = z.EngramPrefixTable(version="v4.18", preload_defaults=True)
    assert tbl.size() >= 12

    hit = tbl.lookup("  KVM-EXEC ")
    assert hit["hit"] is True
    assert hit["fallback"] is None
    assert hit["anchor"]["gate"] == "multiplication"
    assert hit["anchor"]["hits"] == 1

    # Explicit miss routes to Tantivy
    miss = tbl.lookup("never-before-seen-anchor-xyz-999")
    assert miss["hit"] is False
    assert miss["fallback"] == "tantivy"
    assert miss["reason"] == "prefix_miss"

    # Version mismatch fails closed to Tantivy
    mismatch = tbl.lookup("kvm-exec", required_version="v9.99")
    assert mismatch["hit"] is False
    assert mismatch["fallback"] == "tantivy"
    assert mismatch["reason"] == "version_mismatch"


def test_curiosity_wellspring_0star_subdivision_and_intrinsic_cpr_gate():
    z = _load_zodiac()
    cw = z.CuriosityWellspring()
    assert len(cw.sectors) == 9

    # Drive tension over 0.60 threshold -> subdivides 9 children & emits read-only probe
    r1 = cw.stimulate("unseen architecture boundary", gana_opcode=3, tension_boost=0.65)
    assert r1["subdivided_children"] == 9
    assert r1["total_cells"] == 18
    assert r1["awakened_0star"] > 0
    probe = r1["probe_emitted"]
    assert probe is not None
    assert probe["write_authority"] is False
    assert probe["provenance"] == "recalled"
    assert probe["status"] == "open"

    # Intrinsic CPR Gate rejects non-pass or malformed receipts
    bad = cw.resolve_probe(probe["probe_id"], cpr_ref="deadbeefdeadbeef:fail")
    assert bad["ok"] is False
    assert bad["reason"] == "intrinsic_cpr_gate_requires_pass_receipt"

    good = cw.resolve_probe(probe["probe_id"], cpr_ref="0123456789abcdef:pass")
    assert good["ok"] is True
    assert good["status"] == "resolved"


def test_satkona_5_signal_deterministic_scoring():
    z = _load_zodiac()
    candidates = [
        {"id": "stale-common", "text": "status check ok status check", "pagerank": 0.2, "frequency": 1},
        {"id": "novel-rare-aligned", "text": "firecracker vsock provenance digest cache", "pagerank": 0.9, "frequency": 8},
        {"id": "mid-item", "text": "firecracker status check", "pagerank": 0.5, "frequency": 3},
    ]
    ranked1 = z.satkona_rank(
        candidates,
        query="firecracker provenance digest",
        recent_texts=["status check ok"],
    )
    ranked2 = z.satkona_rank(
        candidates,
        query="firecracker provenance digest",
        recent_texts=["status check ok"],
    )
    assert ranked1 == ranked2
    assert ranked1[0]["id"] == "novel-rare-aligned"
    assert ranked1[-1]["id"] == "stale-common"
    for item in ranked1:
        assert 0.0 <= item["score"] <= 1.0
        for sig_val in item["signals"].values():
            assert 0.0 <= sig_val <= 1.0


def test_ashby_4chamber_homeostasis_and_constitutional_arbitration():
    z = _load_zodiac()
    h = z.AshbyHomeostat()

    nom = h.evaluate(z.AshbyTelemetry())
    assert nom["global_regime"] == "nominal"
    assert nom["dose_multiplier"] == 1.0
    assert nom["constitutional_arbitration"]["evidential_coverage_preserved"] is True
    assert nom["constitutional_arbitration"]["conflict_declared"] is False

    # Latency SLA breach MUST declare conflict and NEVER silently drop evidential coverage
    breach = h.evaluate(z.AshbyTelemetry(latency_p99_us=25_000.0, latency_sla_us=5_000.0))
    assert breach["constitutional_arbitration"]["latency_sla_breached"] is True
    assert breach["constitutional_arbitration"]["conflict_declared"] is True
    assert breach["constitutional_arbitration"]["evidential_coverage_preserved"] is True

    # Critical context pressure forces wm_pour while keeping other chambers loosely coupled
    crit = h.evaluate(z.AshbyTelemetry(context_utilization=0.98, error_rate=0.90))
    assert crit["global_regime"] == "critical"
    assert crit["dose_multiplier"] == 0.0
    assert crit["constitutional_arbitration"]["graceful_action"] == "force_wm_pour_safety_only"
    assert crit["chambers"]["storage"]["regime"] == "nominal"  # loose kappa=0.05 prevents cascade


def test_zodiacal_round_pipeline_e2e_and_cli(tmp_path: Path):
    z = _load_zodiac()
    pipe = z.ZodiacalRoundPipeline()
    res = pipe.step(
        intent="kvm-exec",
        candidates=[
            {"id": "a", "text": "kvm-exec firecracker cpr", "pagerank": 0.8, "frequency": 4},
            {"id": "b", "text": "unrelated noise", "pagerank": 0.1, "frequency": 1},
        ],
        tension_boost=0.70,
    )
    assert res["ok"] is True
    assert res["engram"]["hit"] is True
    assert res["satkona_top"][0]["id"] == "a"
    assert res["curiosity"]["probe_emitted"] is not None

    # CLI smoke test (isolated tmp_path DB + repeated step reload regression)
    smoke_db = tmp_path / "wm_zodiac_cli_smoke.db"
    for _ in range(2):
        proc = subprocess.run(
            [sys.executable, str(ZODIAC_BIN), "--db", str(smoke_db), "step", "--intent", "kvm-exec"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert '"ok": true' in proc.stdout


def test_stateful_sqlite_persistence_sim_sync_and_causal_ganying_watch(tmp_path: Path):
    z = _load_zodiac()
    zdb = tmp_path / "zodiac.db"
    sim_ledger = tmp_path / "sim_ledger.jsonl"
    sim_ledger.write_text(
        '{"event":"experiment","problem_group":"kvm-vsock-egress","domain":"mandala","status":"kept"}\n'
        '{"event":"experiment","problem_group":"ganying-wal-contention","domain":"unify","status":"kept"}\n',
        encoding="utf-8",
    )

    p1 = z.ZodiacalRoundPipeline(db_path=zdb)
    sres = p1.sync_engram_from_sim(sim_ledger)
    assert sres["ok"] is True
    assert sres["sim_groups_synced"] == 2
    assert p1.engram.lookup("kvm-vsock-egress")["hit"] is True
    p1.step(intent="kvm-vsock-egress", tension_boost=0.70)
    prev_step = p1.agni.step_count
    prev_probes = len(p1.curiosity.probes)
    assert prev_probes >= 1

    # Reload from SQLite WAL in fresh pipeline instance
    p2 = z.ZodiacalRoundPipeline(db_path=zdb)
    assert p2.agni.step_count == prev_step
    assert len(p2.curiosity.probes) == prev_probes
    assert p2.engram.lookup("ganying-wal-contention")["hit"] is True

    # Causal Gan Ying v2 watch: consume anomaly -> emit hop=1 parent=seq probe -> ignore self on 2nd watch
    gy = z._load_ganying_module()
    assert gy is not None
    bus_db = tmp_path / "ganying.db"
    bus_sock = tmp_path / "none.sock"
    bus = gy.GanYingBus(db_path=bus_db, sock_path=bus_sock)
    e1 = bus.emit(topic="verify", src="mandala-ctl", msg="kvm fail anomaly detected", sutra="證")
    e2 = bus.emit(topic="verify", src="mandala-ctl", msg="second fail anomaly detected", sutra="證")
    assert e1["ok"] and e2["ok"]
    bus.close()

    w1 = p2.watch_ganying(bus_db=bus_db, bus_sock=bus_sock, limit=10, emit_back=True)
    assert w1["ok"] is True
    assert w1["processed"] == 2
    # Verify any emitted causal frames carry hop=1 and valid parent seq
    for ce in w1["causal_emits"]:
        assert ce["hop"] == 1
        assert ce["parent_seq"] in (e1["seq"], e2["seq"])
        assert ce["emit"]["ok"] is True
        assert ce["emit"]["frame"]["hop"] == 1
        assert ce["emit"]["frame"]["parent"] == ce["parent_seq"]

    # Second watch skips self-emitted wm-zodiac frames (no self-loop!)
    w2 = p2.watch_ganying(bus_db=bus_db, bus_sock=bus_sock, limit=10, emit_back=True)
    assert w2["ok"] is True
    assert w2["processed"] == 0
    assert w2["causal_emits"] == []


def test_ganying_ashby_host_scope_isolated_from_ide_vitals(monkeypatch):
    z = _load_zodiac()
    gy = z._load_ganying_module()
    assert gy is not None
    monkeypatch.delenv("WM_LAKSHMI_VITALS", raising=False)
    monkeypatch.delenv("AGY_CONVERSATION_ID", raising=False)
    monkeypatch.delenv("WM_CONVERSATION_ID", raising=False)
    regime, meta = gy.read_lakshmi_regime(vitals_path=None)
    assert regime in ("nominal", "conserving", "stressed", "critical")
    assert meta.get("scope") == "host"

