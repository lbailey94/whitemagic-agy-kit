#!/usr/bin/env python3
"""Regression tests for stale-reminder rollover sanitization in wm-waterfall & wm-sangha-dispatch."""

from __future__ import annotations

import sys
from argparse import Namespace
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest

KIT = Path(__file__).resolve().parents[1]
WATERFALL_BIN = KIT / "bin" / "wm-waterfall"
DISPATCH_PATH = Path("/home/lucas/SharedWorkspace/wm_sangha_dispatch.py")

_wf_loader = SourceFileLoader("wm_waterfall_stale_reminder_test", str(WATERFALL_BIN))
_wf_spec = spec_from_loader(_wf_loader.name, _wf_loader)
assert _wf_spec is not None
wf = module_from_spec(_wf_spec)
_wf_loader.exec_module(wf)


def _iso_wf(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, review_deck: Path | None = None) -> Path:
    wf_dir = tmp_path / "waterfall"
    wf_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(wf, "WF_ROOT", wf_dir)
    monkeypatch.setattr(wf, "BRAIN_DIR", tmp_path / "brain")
    monkeypatch.setattr(wf, "AMBITION_MATRIX_PATH", tmp_path / "AMBITION_MATRIX.md")
    if review_deck is not None:
        monkeypatch.setattr(wf, "REVIEW_DECK_PATH", review_deck)
        monkeypatch.setenv("WM_REVIEW_DECK", str(review_deck))
    else:
        rd_missing = tmp_path / "missing_REVIEW_DECK.md"
        monkeypatch.setattr(wf, "REVIEW_DECK_PATH", rd_missing)
        monkeypatch.setenv("WM_REVIEW_DECK", str(rd_missing))
    monkeypatch.setenv("WM_WATERFALL_DIR", str(wf_dir))
    monkeypatch.setenv("WM_WATERFALL_ROOT", str(wf_dir))
    monkeypatch.setenv("WM_WATERFALL_POLICY_FILE", str(wf_dir / "track_policy.json"))
    monkeypatch.setenv("WM_GANYING_DISABLE", "1")
    return wf_dir


def test_sanitize_next_action_strips_completed_parenthetical_items_keeps_pending(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    review_deck = tmp_path / "REVIEW_DECK.md"
    review_deck.write_text(
        "# Fleet Review Deck\n\n"
        "## 1. Completed Today (Verified, `NO_CLAUDE=1`)\n"
        "- **Item #1 DONE (`Gen3 #514751`):** `npm wmv9`, `crates.io wm9` rotated & x402 payer `#11` confirmed — permanently cleared.\n",
        encoding="utf-8",
    )
    wf_dir = _iso_wf(monkeypatch, tmp_path, review_deck=review_deck)

    stale_next = (
        "Inspect: (1) wm-sangha-dispatch status; "
        "(4) Colab mj.bubble657 live status and Dec 8-10 Red-Lane ops "
        "(npm wmv9, crates.io wm9, W3C drafts, LODESTAR-1 due Dec 9, BA-5A/5B Dec 10, x402 payer #11)."
    )
    res = wf.do_pour(
        track="coordination_dec1",
        conv_prefix="coord33",
        pins=[],
        next_action=stale_next,
        save_gen3=False,
        include_siblings=False,
        synthetic_raw_md=(
            "# Verbatim Handoff\n\n## Next Actions\n"
            "- Rotate npm wmv9 and crates.io wm9\n"
            "- Prepare LODESTAR-1 packet\n"
        ),
        synthetic_src_tokens=1500,
    )
    assert "npm wmv9" not in res["next_action"]
    assert "crates.io wm9" not in res["next_action"]
    assert "x402 payer #11" not in res["next_action"]
    assert "W3C drafts, LODESTAR-1 due Dec 9, BA-5A/5B Dec 10" in res["next_action"]
    assert len(res["superseded_next_actions"]) >= 3

    crystal_txt = (wf_dir / "coordination_dec1" / "LATEST_TURN0_CRYSTAL.md").read_text(encoding="utf-8")
    assert "npm wmv9" not in crystal_txt
    assert "crates.io wm9" not in crystal_txt
    assert "x402 payer #11" not in crystal_txt
    assert "Prepare LODESTAR-1 packet" in crystal_txt


def test_completed_gate_in_ledger_and_invariants_prunes_next_action(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _iso_wf(monkeypatch, tmp_path)
    wf.do_pour(
        track="ops_track",
        conv_prefix="ops1",
        pins=["versioned:DEC8_ITEM1_COMPLETED=npm wmv9, crates.io wm9, x402 payer #11"],
        next_action="1) Rotate npm wmv9; 2) Rotate crates.io wm9; 3) Submit LODESTAR-1.",
        save_gen3=False,
        include_siblings=False,
        synthetic_raw_md="raw",
        synthetic_src_tokens=800,
    )
    res2 = wf.do_pour(
        track="coordination_dec1",
        conv_prefix="coord1",
        pins=[],
        next_action="1) Rotate npm wmv9; 2) Rotate crates.io wm9; 3) Submit LODESTAR-1.",
        save_gen3=False,
        include_siblings=False,
        synthetic_raw_md="raw",
        synthetic_src_tokens=800,
    )
    assert "npm wmv9" not in res2["next_action"]
    assert "crates.io wm9" not in res2["next_action"]
    assert "Submit LODESTAR-1" in res2["next_action"]


def test_self_rollover_sanitizes_stale_crystal_next_action(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    if not DISPATCH_PATH.is_file():
        pytest.skip("wm_sangha_dispatch.py not present")
    shared_dir = "/home/lucas/SharedWorkspace"
    monkeypatch.syspath_prepend(shared_dir)
    import wm_sangha_dispatch as dispatch

    wf_dir = _iso_wf(monkeypatch, tmp_path)
    review_deck = tmp_path / "REVIEW_DECK.md"
    review_deck.write_text(
        "# Fleet Review Deck\n\n## 1. Completed Today\n"
        "- **Item #1 DONE (`Gen3 #514751`):** `npm wmv9`, `crates.io wm9` rotated & x402 payer `#11` confirmed — permanently cleared.\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("WM_REVIEW_DECK", str(review_deck))
    monkeypatch.setattr(dispatch, "_WATERFALL_ROOT_OVERRIDE", wf_dir, raising=False)
    monkeypatch.setattr(dispatch, "_waterfall_root", lambda: wf_dir)
    monkeypatch.setattr(dispatch, "WATERFALL_BIN", WATERFALL_BIN)
    monkeypatch.setattr(dispatch, "_WF_MOD_CACHE", None)

    tdir = wf_dir / "coordination_dec1"
    tdir.mkdir(parents=True, exist_ok=True)
    (tdir / "LATEST_TURN0_CRYSTAL.md").write_text(
        "# Spine\n\n### Immediate Next Action\n"
        "Handle Dec 8-10 Red-Lane ops (npm wmv9, crates.io wm9, LODESTAR-1 due Dec 9, x402 payer #11).\n",
        encoding="utf-8",
    )

    resolved = dispatch._resolve_rollover_mission("coordination_dec1", "deadbeef")
    assert "npm wmv9" not in resolved
    assert "crates.io wm9" not in resolved
    assert "x402 payer #11" not in resolved
    assert "LODESTAR-1 due Dec 9" in resolved

    captured: dict[str, str] = {}

    class _FakeBus:
        @staticmethod
        def is_session_archived(_cid: str) -> bool:
            return False

        @staticmethod
        def mark_session_archived(*_a, **_kw) -> dict:
            return {"ok": True}

        @staticmethod
        def record_dag_edge(*_a, **_kw) -> dict:
            return {"ok": True}

    monkeypatch.setitem(sys.modules, "sangha_ide_bus", _FakeBus)
    monkeypatch.setattr(dispatch, "_detect_subagent_session", lambda _c: None)
    monkeypatch.setattr(dispatch, "check_cooldown", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        dispatch,
        "run_waterfall_pour",
        lambda **_kw: {
            "pool_seq": 34,
            "epoch_spine_sha256": "abc123def456",
            "next_action": "Handle Dec 8-10 Red-Lane ops (LODESTAR-1 due Dec 9).",
            "superseded_next_actions": [{"gate_key": "REVIEW_DECK_ITEM_1_DONE"}],
        },
    )

    def _fake_new(title: str, model: str, prompt: str) -> dict:
        captured["prompt"] = prompt
        return {"ok": True, "new_cid": "11111111-2222-3333-4444-555555555555"}

    monkeypatch.setattr(dispatch, "call_agentapi_new", _fake_new)
    monkeypatch.setattr(dispatch, "_write_active_binding", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        dispatch,
        "_transfer_rollover_bus_state",
        lambda *_a, **_kw: {
            "transferred_leases": 0,
            "transferred_subscriptions": 0,
            "retargeted_watches": [],
            "registered_alias": "",
        },
    )
    monkeypatch.setattr(dispatch, "post_sangha_audit", lambda *_a, **_kw: None)
    monkeypatch.setattr(dispatch, "append_log", lambda *_a, **_kw: None)

    ns = Namespace(
        source="deadbeef-0000-0000-0000-000000000000",
        track="coordination_dec1",
        mission="",
        force=False,
        dry_run=False,
        model="",
        title="",
        workspace="",
        no_matrix=True,
        no_directive=True,
        no_prune_unused=False,
        room="general",
        sender_cid="",
        sender_alias="",
        json=True,
    )
    assert dispatch.cmd_self_rollover(ns) == 0
    assert "npm wmv9" not in captured["prompt"]
    assert "LODESTAR-1 due Dec 9" in captured["prompt"]
