#!/usr/bin/env python3
"""C-089 L1 wiring verification tests for Hybrid A (wm-waterfall) & Hybrid B (pre_tool_guard)."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import re
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BIN_DIR = REPO_ROOT / "bin"
HOOKS_DIR = REPO_ROOT / "plugin" / "hooks"

if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))
if str(HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(HOOKS_DIR))

import wm_hybrid_a_resonant as ha
import pre_tool_guard as ptg


def _load_wm_waterfall():
    p = str(BIN_DIR / "wm-waterfall")
    loader = importlib.machinery.SourceFileLoader("wm_waterfall_l1", p)
    spec = importlib.util.spec_from_loader("wm_waterfall_l1", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def test_hybrid_a_immutable_packet_no_dynamic_floats_or_age():
    d = ha.RankedCandidate(
        item_id="d1", kind="discovery", track="t1", title="guard:regex",
        snippet="Anchor glob_bin regex", age_days=12.4, file_idf=0.87,
        cosine=0.91, recency_qual=0.9, score=0.88, status="verified",
    )
    s = ha.RankedCandidate(
        item_id="s1", kind="session", track="sibling_guard", title="Sibling Guard",
        snippet="Updated guard hooks", age_days=3.2, file_idf=0.73,
        cosine=0.84, recency_qual=0.85, score=0.81, status="session",
    )
    w = ha.RankedCandidate(
        item_id="w1", kind="wildcard", track="gen1_archive", title="Lattice Symmetry",
        snippet="Holographic lattice symmetry note", age_days=120.7,
        file_idf=0.0, cosine=0.79, recency_qual=0.5, score=0.95, bisociation=1.12,
    )
    md, tok, wc_tok = ha.render_turn0_packet([d], [s], w, cold_fallback=False)
    assert tok <= ha.ZONE1_MAX_TOKENS
    assert wc_tok <= ha.WILDCARD_MAX_TOKENS
    assert "Wildcard Echo (`gen1_archive`)" in md
    assert "bisoc=" not in md
    assert "cos=" not in md
    assert "120d" not in md
    assert not re.search(r"f=\d+\.\d+", md)
    assert not re.search(r"t=\d+\.\d+", md)
    assert not re.search(r"c=\d+\.\d+", md)


def test_wm_waterfall_hybrid_a_warm_latency_and_budget():
    wf = _load_wm_waterfall()
    # Warm-up (one-time L3 cache load)
    md0, tok0, _ = wf._build_hybrid_a_resonant_packet(
        "c089_l1_wiring", "Wire Hybrid A resonant packet into wm-waterfall", []
    )
    assert md0 is not None
    assert tok0 <= ha.ZONE1_MAX_TOKENS

    lat_ms = []
    for _ in range(10):
        t0 = time.perf_counter()
        md, tok, _ = wf._build_hybrid_a_resonant_packet(
            "c089_l1_wiring", "Wire Hybrid A resonant packet into wm-waterfall", []
        )
        lat_ms.append((time.perf_counter() - t0) * 1000.0)
        assert md == md0  # strictly deterministic / KV-cache-safe
        assert tok <= ha.ZONE1_MAX_TOKENS

    lat_ms.sort()
    p95 = lat_ms[min(len(lat_ms) - 1, int(len(lat_ms) * 0.95))]
    assert p95 < 25.0, f"Hybrid A warm p95 {p95:.2f}ms >= 25.0ms"


def test_pre_tool_guard_hybrid_b_jsonl_and_ast_snap(tmp_path: Path):
    jf = tmp_path / "telemetry.jsonl"
    jf.write_text("".join('{"payload": "' + ("x" * 600) + '"}\n' for _ in range(100)), encoding="utf-8")
    ns, ne = ptg._maybe_hybrid_b_clamp(str(jf), 1, 90, 100_000, jf.stat().st_size)
    assert ns == 1
    assert (ne - ns + 1) <= 40

    pf = tmp_path / "sample.py"
    header = ["# header\n"] * 50
    func = ["def target_fn():\n"] + ["    x = 1\n" for _ in range(42)] + ["    return x\n"]
    tail = ["# tail\n"] * 20
    pf.write_text("".join(header + func + tail), encoding="utf-8")
    ns2, ne2 = ptg._maybe_hybrid_b_clamp(str(pf), 1, 110, 90_000, pf.stat().st_size)
    assert ns2 == 1
    assert ne2 >= 94  # snapped cleanly past end of target_fn
