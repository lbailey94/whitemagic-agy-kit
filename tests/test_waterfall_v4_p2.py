#!/usr/bin/env python3
"""Unit + integration tests for Waterfall v4 P2:
  1. Shared cross-track completed-gate ledger (gate_ledger.json) + sibling chain.jsonl discovery
  2. Automatic completed-gate supersession in pour & shadow-draft preview
  3. Safety: non-pending immutable pins untouched; multi-clause pins preserve unrelated clauses
  4. --no-auto-supersede-gates opt-out & auto_demote_completed_gates policy knob
  5. Volatile-metric-marked-immutable lint (COLAB_BALANCE_*, DISK_ALERT, ACTIVE_FLEET, etc.)
  6. CLI subcommands: wm-waterfall gate complete | list | scan (--json, --dry-run, --strict)
  7. Performance check (<50ms gate scan overhead)

Strictly isolated via tmp_path and environment overrides; never touches live state.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest

KIT = Path(__file__).resolve().parents[1]
WATERFALL_BIN = KIT / "bin" / "wm-waterfall"

wf = SourceFileLoader("wm_waterfall_v4_p2_test", str(WATERFALL_BIN)).load_module()


def _mk_env(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    wf_dir = tmp_path / "waterfall"
    wf_dir.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "WM_WATERFALL_DIR": str(wf_dir),
        "WM_WATERFALL_ROOT": str(wf_dir),
        "WM_WATERFALL_POLICY_FILE": str(wf_dir / "track_policy.json"),
        "WM_BRAIN_DIR": str(tmp_path / "brain"),
        "WM_AMBITION_MATRIX": str(tmp_path / "AMBITION_MATRIX.md"),
        "WM_GANYING_DISABLE": "1",
    }
    return wf_dir, env


def _iso_wf(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    wf_dir, _ = _mk_env(tmp_path)
    monkeypatch.setattr(wf, "WF_ROOT", wf_dir)
    monkeypatch.setattr(wf, "BRAIN_DIR", tmp_path / "brain")
    monkeypatch.setattr(wf, "AMBITION_MATRIX_PATH", tmp_path / "AMBITION_MATRIX.md")
    monkeypatch.setenv("WM_WATERFALL_POLICY_FILE", str(wf_dir / "track_policy.json"))
    monkeypatch.setenv("WM_GANYING_DISABLE", "1")
    return wf_dir


def _run_cli(env: dict[str, str], *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-S", str(WATERFALL_BIN), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
        check=check,
    )


def test_p2_kaggle_400k_cross_track_supersession(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    wf_dir = _iso_wf(monkeypatch, tmp_path)

    # Pool 1 on both tracks: both carry pending KAGGLE_RULES_GATE
    r_a1 = wf.do_pour(
        track="rust_harness_cua",
        conv_prefix="conv_a1",
        pins=[
            "immutable:WRITE_LANE=/home/lucas/Desktop/front burner/repos/whitemagic-agy-kit",
            "versioned:KAGGLE_RULES_GATE=PENDING: operator must accept Kaggle rules",
        ],
        save_gen3=False,
        synthetic_raw_md="Track A pool 1",
        synthetic_src_tokens=1000,
    )
    r_b1 = wf.do_pour(
        track="estate_ops_grants_slas",
        conv_prefix="conv_b1",
        pins=[
            "immutable:DISPATCHER=wm-sangha-dispatch",
            "versioned:KAGGLE_RULES_GATE=PENDING: operator must accept Kaggle rules",
        ],
        save_gen3=False,
        synthetic_raw_md="Track B pool 1",
        synthetic_src_tokens=1000,
    )
    assert "KAGGLE_RULES_GATE" in r_a1["invariants"]
    assert "KAGGLE_RULES_GATE" in r_b1["invariants"]
    assert not (wf_dir / "gate_ledger.json").is_file()

    # Pool 2 on Track A: operator accepts Kaggle rules -> KAGGLE_RULES_ACCEPTED pinned
    r_a2 = wf.do_pour(
        track="rust_harness_cua",
        conv_prefix="conv_a2",
        pins=["versioned:KAGGLE_RULES_ACCEPTED=true (2026-12-02, Gen3 #474165)"],
        save_gen3=False,
        synthetic_raw_md="Track A pool 2",
        synthetic_src_tokens=1000,
    )
    ledger = json.loads((wf_dir / "gate_ledger.json").read_text(encoding="utf-8"))
    assert ledger["version"] == 1
    assert "KAGGLE_RULES_ACCEPTED" in ledger["gates"]
    assert ledger["gates"]["KAGGLE_RULES_ACCEPTED"]["source_track"] == "rust_harness_cua"
    assert ledger["gates"]["KAGGLE_RULES_ACCEPTED"]["evidence"] == "Gen3 #474165"
    # Track A dropped KAGGLE_RULES_GATE because KAGGLE_RULES_ACCEPTED is present on Track A
    assert "KAGGLE_RULES_GATE" not in r_a2["invariants"]
    assert any(s["key"] == "KAGGLE_RULES_GATE" and s["reason"] == "auto_gate_completed" for s in r_a2["superseded_ledger"])

    # Pool 2 on Track B: next pour auto-supersedes Track B's stale KAGGLE_RULES_GATE!
    r_b2 = wf.do_pour(
        track="estate_ops_grants_slas",
        conv_prefix="conv_b2",
        pins=[],
        save_gen3=False,
        synthetic_raw_md="Track B pool 2",
        synthetic_src_tokens=1000,
    )
    assert len(r_b2["auto_superseded_gates"]) == 1
    sup_g = r_b2["auto_superseded_gates"][0]
    assert sup_g["key"] == "KAGGLE_RULES_GATE"
    assert sup_g["gate_key"] == "KAGGLE_RULES_ACCEPTED"
    assert sup_g["action"] == "rewritten"
    assert r_b2["invariants"]["KAGGLE_RULES_GATE"]["lifecycle"] == "versioned"
    assert r_b2["invariants"]["KAGGLE_RULES_GATE"]["value"].startswith("COMPLETED (")
    assert any(
        s["key"] == "KAGGLE_RULES_GATE" and s["reason"] == "auto_gate_completed" and s["gate_key"] == "KAGGLE_RULES_ACCEPTED"
        for s in r_b2["superseded_ledger"]
    )
    # Non-pending immutable pin untouched
    assert r_b2["invariants"]["DISPATCHER"]["lifecycle"] == "immutable"
    assert r_b2["invariants"]["DISPATCHER"]["value"] == "wm-sangha-dispatch"
    # Crystal surfaces auto-superseded gate
    crystal_txt = Path(r_b2["crystal_path"]).read_text(encoding="utf-8")
    assert "Auto-Superseded Completed Gates" in crystal_txt
    assert "KAGGLE_RULES_GATE" in crystal_txt


def test_p2_immutable_pending_gate_demotes_while_non_pending_immutable_untouched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wf_dir = _iso_wf(monkeypatch, tmp_path)

    wf.do_pour(
        track="track_imm",
        conv_prefix="c1",
        pins=[
            "immutable:WRITE_LANE=/repos/whitemagic-agy-kit",
            "immutable:DISPATCHER=wm-sangha-dispatch",
            "immutable:SCRIPT_SHA=sha256:deadbeef1234",
            "immutable:KAGGLE_RULES_GATE=NEEDS_ACCEPTANCE by operator",
        ],
        save_gen3=False,
        synthetic_raw_md="init",
        synthetic_src_tokens=500,
    )
    wf._upsert_completed_gate(
        "KAGGLE_RULES_ACCEPTED",
        "true",
        evidence="Gen3 #474165",
        source_track="rust_harness_cua",
        now_epoch=time.time() + 1.0,
    )
    r2 = wf.do_pour(
        track="track_imm",
        conv_prefix="c2",
        pins=[],
        save_gen3=False,
        synthetic_raw_md="second",
        synthetic_src_tokens=500,
    )
    assert r2["invariants"]["KAGGLE_RULES_GATE"]["lifecycle"] == "versioned"
    assert r2["invariants"]["KAGGLE_RULES_GATE"]["value"].startswith("COMPLETED (")
    for safe_k in ("WRITE_LANE", "DISPATCHER", "SCRIPT_SHA"):
        assert r2["invariants"][safe_k]["lifecycle"] == "immutable"
    assert r2["invariants"]["WRITE_LANE"]["value"] == "/repos/whitemagic-agy-kit"
    assert r2["invariants"]["DISPATCHER"]["value"] == "wm-sangha-dispatch"
    assert r2["invariants"]["SCRIPT_SHA"]["value"] == "sha256:deadbeef1234"

    # When auto_demote_completed_gates=False in track_policy.json, immutable pending pin is NOT demoted
    policy_path = wf_dir / "track_policy.json"
    policy_path.write_text(
        json.dumps(
            {
                "schema_version": "waterfall_policy/1.0",
                "default": {"auto_rollover": False, "human_only_wake": True, "auto_demote_completed_gates": False},
                "tracks": {},
            }
        ),
        encoding="utf-8",
    )
    wf.do_pour(
        track="track_no_demote",
        conv_prefix="c1",
        pins=["immutable:KAGGLE_RULES_GATE=PENDING: operator must accept"],
        save_gen3=False,
        synthetic_raw_md="init",
        synthetic_src_tokens=500,
    )
    wf._upsert_completed_gate(
        "KAGGLE_RULES_ACCEPTED",
        "true",
        evidence="Gen3 #474165",
        source_track="rust_harness_cua",
        now_epoch=time.time() + 2.0,
    )
    r_nd = wf.do_pour(
        track="track_no_demote",
        conv_prefix="c2",
        pins=[],
        save_gen3=False,
        synthetic_raw_md="second",
        synthetic_src_tokens=500,
    )
    assert r_nd["invariants"]["KAGGLE_RULES_GATE"]["lifecycle"] == "immutable"
    assert "PENDING" in r_nd["invariants"]["KAGGLE_RULES_GATE"]["value"]
    assert any(w.get("kind") == "completed_gate_pending_pin" for w in r_nd["stale_pin_warnings"])


def test_p2_no_auto_supersede_gates_opt_out(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _iso_wf(monkeypatch, tmp_path)
    wf.do_pour(
        track="track_optout",
        conv_prefix="c1",
        pins=["versioned:KAGGLE_RULES_GATE=PENDING: operator must accept"],
        save_gen3=False,
        synthetic_raw_md="init",
        synthetic_src_tokens=500,
    )
    wf._upsert_completed_gate(
        "KAGGLE_RULES_ACCEPTED",
        "true",
        evidence="Gen3 #474165",
        source_track="rust_harness_cua",
        now_epoch=time.time() + 1.0,
    )
    r2 = wf.do_pour(
        track="track_optout",
        conv_prefix="c2",
        pins=[],
        save_gen3=False,
        synthetic_raw_md="second",
        synthetic_src_tokens=500,
        auto_supersede_gates=False,
    )
    assert r2["auto_superseded_gates"] == []
    assert "PENDING" in r2["invariants"]["KAGGLE_RULES_GATE"]["value"]
    assert any(w.get("kind") == "completed_gate_pending_pin" for w in r2["stale_pin_warnings"])


def test_p2_multiclause_pin_preserves_unrelated_clauses(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _iso_wf(monkeypatch, tmp_path)
    wf.do_pour(
        track="track_multi",
        conv_prefix="c1",
        pins=[
            "immutable:BUILDER_WINDOWS_STATUS=KAGGLE_RULES: PENDING acceptance; RUST_HARNESS_BUILD: green on x86_64; VORTEX_BENCH: 98.4%"
        ],
        save_gen3=False,
        synthetic_raw_md="init",
        synthetic_src_tokens=500,
    )
    wf._upsert_completed_gate(
        "KAGGLE_RULES_ACCEPTED",
        "true",
        evidence="Gen3 #474165",
        source_track="rust_harness_cua",
        now_epoch=time.time() + 1.0,
    )
    r2 = wf.do_pour(
        track="track_multi",
        conv_prefix="c2",
        pins=[],
        save_gen3=False,
        synthetic_raw_md="second",
        synthetic_src_tokens=500,
    )
    val = r2["invariants"]["BUILDER_WINDOWS_STATUS"]["value"]
    assert "RUST_HARNESS_BUILD: green on x86_64" in val
    assert "VORTEX_BENCH: 98.4%" in val
    assert "[RESOLVED: COMPLETED (" in val
    assert "PENDING acceptance" not in val
    assert r2["auto_superseded_gates"][0]["mode"] == "clause"
    assert r2["auto_superseded_gates"][0]["action"] == "clause_rewritten"


def test_p2_volatile_metric_marked_immutable_lint(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _iso_wf(monkeypatch, tmp_path)
    r_bad = wf.do_pour(
        track="track_vol_bad",
        conv_prefix="c1",
        pins=[
            "immutable:COLAB_BALANCE_CLMC428=103.97 CU",
            "immutable:DISK_ALERT=88% full",
            "immutable:ACTIVE_FLEET=3 nodes",
            "immutable:WRITE_LANE=/repos/whitemagic-agy-kit",
        ],
        save_gen3=False,
        synthetic_raw_md="vol bad",
        synthetic_src_tokens=500,
    )
    vol_keys = {w["key"] for w in r_bad["stale_pin_warnings"] if w.get("kind") == "volatile_immutable_pin"}
    assert vol_keys == {"COLAB_BALANCE_CLMC428", "DISK_ALERT", "ACTIVE_FLEET"}
    crystal_txt = Path(r_bad["crystal_path"]).read_text(encoding="utf-8")
    assert "STALE-PIN WARNING" in crystal_txt
    assert "COLAB_BALANCE_CLMC428" in crystal_txt

    r_good = wf.do_pour(
        track="track_vol_good",
        conv_prefix="c1",
        pins=[
            "versioned:COLAB_BALANCE_CLMC428=30.99 CU",
            "ephemeral(2):DISK_ALERT=42% ok",
            "versioned:ACTIVE_FLEET=3 nodes",
        ],
        save_gen3=False,
        synthetic_raw_md="vol good",
        synthetic_src_tokens=500,
    )
    assert [w for w in r_good["stale_pin_warnings"] if w.get("kind") == "volatile_immutable_pin"] == []


def test_p2_cli_gate_complete_list_scan_and_sibling_chain_discovery(tmp_path: Path) -> None:
    wf_dir, env = _mk_env(tmp_path)

    # Seed Track A with a completion pin directly in chain.jsonl (simulating pre-gate_ledger.json pour)
    t_a = wf_dir / "rust_harness_cua"
    t_a.mkdir(parents=True, exist_ok=True)
    (t_a / "chain.jsonl").write_text(
        json.dumps(
            {
                "pool_seq": 1,
                "timestamp_utc": "2026-12-04T12:00:00+00:00",
                "invariants": {
                    "KAGGLE_RULES_ACCEPTED": {
                        "value": "true (2026-12-02, Gen3 #474165)",
                        "lifecycle": "versioned",
                        "set_pool": 1,
                    }
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # Seed Track B with pending gate + volatile immutable pin (older timestamp)
    t_b = wf_dir / "estate_ops_grants_slas"
    t_b.mkdir(parents=True, exist_ok=True)
    (t_b / "chain.jsonl").write_text(
        json.dumps(
            {
                "pool_seq": 1,
                "timestamp_utc": "2026-12-04T10:00:00+00:00",
                "invariants": {
                    "KAGGLE_RULES_GATE": {
                        "value": "PENDING: operator must accept",
                        "lifecycle": "versioned",
                        "set_pool": 1,
                    },
                    "COLAB_BALANCE_CLMC428": {
                        "value": "103.97 CU",
                        "lifecycle": "immutable",
                        "set_pool": 1,
                    },
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # gate list on empty ledger
    res_list0 = _run_cli(env, "gate", "list", "--json")
    assert json.loads(res_list0.stdout)["count"] == 0

    # gate scan discovers sibling chain.jsonl completed gate even without gate_ledger.json!
    res_scan = _run_cli(env, "gate", "scan", "--track", "estate_ops_grants_slas", "--json")
    j_scan = json.loads(res_scan.stdout)
    assert j_scan["total_findings"] == 2
    r_b = j_scan["results"][0]
    assert r_b["pending_gates"][0]["key"] == "KAGGLE_RULES_GATE"
    assert r_b["pending_gates"][0]["gate_source_track"] == "rust_harness_cua"
    assert r_b["volatile_immutable"][0]["key"] == "COLAB_BALANCE_CLMC428"

    # --strict exits 1 when findings > 0
    res_strict = _run_cli(env, "gate", "scan", "--strict", check=False)
    assert res_strict.returncode == 1
    assert "findings=2" in res_strict.stdout

    # gate complete --dry-run does not create gate_ledger.json
    res_dry = _run_cli(
        env,
        "gate",
        "complete",
        "VERCEL_TOKEN_ROTATED",
        "--value",
        "COMPLETED",
        "--dry-run",
        "--json",
    )
    assert json.loads(res_dry.stdout)["dry_run"] is True
    assert not (wf_dir / "gate_ledger.json").is_file()

    # gate complete writes gate_ledger.json and reports affected tracks
    res_comp = _run_cli(
        env,
        "gate",
        "complete",
        "KAGGLE_RULES_ACCEPTED",
        "--value",
        "true",
        "--evidence",
        "Gen3 #474165",
        "--track",
        "rust_harness_cua",
        "--json",
    )
    j_comp = json.loads(res_comp.stdout)
    assert j_comp["ok"] is True
    assert (wf_dir / "gate_ledger.json").is_file()
    assert any(a["track"] == "estate_ops_grants_slas" for a in j_comp["affected_tracks"])

    # gate list (both --json and text)
    res_list1 = _run_cli(env, "gate", "list", "--json")
    assert json.loads(res_list1.stdout)["count"] == 1
    res_list_txt = _run_cli(env, "gate", "list")
    assert "KAGGLE_RULES_ACCEPTED" in res_list_txt.stdout


def test_p2_shadow_draft_preview_and_performance(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _iso_wf(monkeypatch, tmp_path)
    brain = tmp_path / "brain"
    cid = "11111111-2222-3333-4444-555555555555"
    tpath = brain / cid / ".system_generated" / "logs" / "transcript.jsonl"
    tpath.parent.mkdir(parents=True, exist_ok=True)
    tpath.write_text(json.dumps({"type": "USER_INPUT", "content": "track_perf work"}) + "\n", encoding="utf-8")

    wf.do_pour(
        track="track_perf",
        conv_prefix=cid,
        pins=["immutable:DISK_ALERT=91% full", "versioned:KAGGLE_RULES_GATE=PENDING"],
        save_gen3=False,
        synthetic_raw_md="perf init",
        synthetic_src_tokens=500,
    )
    wf._upsert_completed_gate("KAGGLE_RULES_ACCEPTED", "true", source_track="sibling", now_epoch=time.time() + 1.0)

    sd = wf.do_shadow_draft("track_perf", conv_prefix=cid)
    assert sd["ok"] is True
    assert sd["gate_hygiene"]["pending_gates"][0]["key"] == "KAGGLE_RULES_GATE"
    assert sd["gate_hygiene"]["volatile_immutable"][0]["key"] == "DISK_ALERT"

    t0 = time.perf_counter()
    ledger = wf._load_gate_ledger()
    gates = wf._merge_gate_sets(list(ledger["gates"].values()), wf._discover_sibling_gates("track_perf"))
    wf._plan_gate_supersessions(
        {"KAGGLE_RULES_GATE": {"value": "PENDING", "lifecycle": "versioned"}},
        gates,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 50.0, f"Gate scan took {elapsed_ms:.2f}ms (>= 50ms)"
