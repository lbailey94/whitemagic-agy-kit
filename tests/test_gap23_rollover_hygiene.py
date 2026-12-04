#!/usr/bin/env python3
"""Gaps 2B + 3: Waterfall v3 default wiring, Ghost Immutable Pin hygiene, atomic transfer_subscriptions.

Fully isolated (tmp_path DB / waterfall root / matrix); never touches live state.
"""

from __future__ import annotations

import json
import subprocess
import sys
from argparse import Namespace
from importlib.machinery import SourceFileLoader
from pathlib import Path
from typing import Any

import pytest

KIT = Path(__file__).resolve().parents[1]
WATERFALL_BIN = KIT / "bin" / "wm-waterfall"
LOCAL_WATERFALL_BIN = Path.home() / ".local" / "bin" / "wm-waterfall"
SHARED = Path("/home/lucas/SharedWorkspace")
if str(SHARED) not in sys.path:
    sys.path.insert(0, str(SHARED))

import sangha_ide_bus as bus  # noqa: E402
import wm_sangha_dispatch as dispatch  # noqa: E402

wf = SourceFileLoader("wm_waterfall_gap23", str(WATERFALL_BIN)).load_module()

MATRIX = """# Matrix
| `26b25ff0` | **X Research** | ACTIVE | Operator selected B + C + D, skipping A/Vercel X | note |
- [ ] **Vercel Usage-Based Build Billing Guard (`Dec 8`):** Audit ignoreCommand.
- [ ] Kaggle PLE harness: keep going.
"""


def _pin(value: str, lifecycle: str = "immutable", pool: int = 1) -> dict[str, Any]:
    return {"value": value, "lifecycle": lifecycle, "set_pool": pool, "expires_after_pool": None, "probe": None}


# ---------------------------------------------------------------------------
# Ghost Immutable Pin hygiene
# ---------------------------------------------------------------------------

def test_demote_pin_audit_trail_and_value_update() -> None:
    prev = {"GO": _pin("Vercel X (Dec 4, GO); Kaggle (STRONG GO)")}
    inv, sup, _ = wf._merge_typed_invariants(
        prev, [], [], [], 3,
        demote_pins=["GO=Vercel X SKIPPED_OPERATOR (2026-12-02); Kaggle (STRONG GO)"],
    )
    assert inv["GO"]["lifecycle"] == "versioned"
    assert inv["GO"]["value"].startswith("Vercel X SKIPPED_OPERATOR")
    assert inv["GO"]["set_pool"] == 3
    assert len(sup) == 1
    assert sup[0]["reason"] == "pin_demoted_immutable_to_versioned"
    assert sup[0]["old_value"].startswith("Vercel X (Dec 4, GO)")
    assert sup[0]["new_value"].startswith("Vercel X SKIPPED_OPERATOR")
    assert (sup[0]["lifecycle_from"], sup[0]["lifecycle_to"]) == ("immutable", "versioned")


def test_demote_pin_keyonly_and_missing_key_are_safe() -> None:
    prev = {"A": _pin("x"), "B": _pin("y", "versioned")}
    inv, sup, _ = wf._merge_typed_invariants(prev, [], [], [], 2, demote_pins=["A", "B", "NOPE", "=bad"])
    assert inv["A"]["lifecycle"] == "versioned" and inv["A"]["value"] == "x"
    assert inv["B"]["lifecycle"] == "versioned"
    assert [s["key"] for s in sup] == ["A"]  # B already versioned w/o new value -> no-op; NOPE ignored


def test_versioned_override_of_immutable_records_lifecycle_audit() -> None:
    prev = {"K": _pin("old GO")}
    inv, sup, _ = wf._merge_typed_invariants(prev, [], ["versioned:K=new SKIPPED_OPERATOR"], [], 4)
    assert inv["K"]["lifecycle"] == "versioned"
    assert sup[-1]["reason"] == "superseded_update"
    assert sup[-1]["lifecycle_from"] == "immutable"
    # Same value, lifecycle change only -> still audited
    inv2, sup2, _ = wf._merge_typed_invariants({"K": _pin("same")}, [], ["versioned:K=same"], [], 4)
    assert sup2[-1]["reason"] == "pin_lifecycle_immutable_to_versioned"
    assert inv2["K"]["lifecycle"] == "versioned"


def test_stale_pin_scan_flags_skipped_go_and_ignores_resolved(tmp_path: Path) -> None:
    m = tmp_path / "AMBITION_MATRIX.md"
    m.write_text(MATRIX, encoding="utf-8")
    inv = {
        "BUILDER_WINDOWS_GO": _pin("Vercel X (Dec 4 5PM PT, GO); Google/Kaggle PLE ($400K, STRONG GO); QNX (DEFER)"),
        "DECISIONS": _pin("1:Vercel X Dec 4 GO; 2:Kaggle $400K STRONG GO"),
        "RESOLVED": _pin("Vercel X SKIPPED_OPERATOR (2026-12-02; was Dec 4 GO)"),
        "UNRELATED": _pin("Vercel Usage-Based billing guard GO"),
    }
    warns = wf._scan_stale_pins(inv, m)
    assert {w["key"] for w in warns} == {"BUILDER_WINDOWS_GO", "DECISIONS"}
    assert all(w["entity"] == "Vercel X" and w["matrix_line"] == 2 for w in warns)
    assert "--demote-pin" in warns[0]["fix"]


def test_stale_pin_scan_unreadable_or_empty_matrix_is_silent(tmp_path: Path) -> None:
    inv = {"K": _pin("Vercel X GO")}
    assert wf._scan_stale_pins(inv, tmp_path / "missing.md") == []
    (tmp_path / "m.md").write_text("nothing skipped here\n", encoding="utf-8")
    assert wf._scan_stale_pins(inv, tmp_path / "m.md") == []


@pytest.fixture()
def wf_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "waterfall"
    root.mkdir()
    monkeypatch.setattr(wf, "WF_ROOT", root)
    return root


def _pour(track: str, tmp_path: Path, **kw: Any) -> dict[str, Any]:
    raw = tmp_path / "raw.md"
    raw.write_text("## raw handoff\nsome delta\n", encoding="utf-8")
    return wf.do_pour(
        track=track, conv_prefix="abcd1234", pins=kw.pop("pins", []), raw_file=str(raw),
        save_gen3=False, include_siblings=False, next_action="go on", **kw,
    )


def test_pour_emits_stale_warning_in_pool_delta_then_demote_clears_it(wf_root: Path, tmp_path: Path) -> None:
    m = tmp_path / "AMBITION_MATRIX.md"
    m.write_text(MATRIX, encoding="utf-8")
    e1 = _pour("t_ghost", tmp_path, pins=["BUILDER_WINDOWS_GO=Vercel X (Dec 4, GO); Kaggle STRONG GO"], matrix_path=str(m))
    assert [w["key"] for w in e1["stale_pin_warnings"]] == ["BUILDER_WINDOWS_GO"]
    crystal = (wf_root / "t_ghost" / "LATEST_TURN0_CRYSTAL.md").read_text(encoding="utf-8")
    assert "STALE-PIN WARNING" in crystal and "Vercel X" in crystal and "L2" in crystal

    # Opt-out of the check
    e_off = _pour("t_ghost", tmp_path, matrix_path=str(m), stale_pin_check=False)
    assert e_off["stale_pin_warnings"] == []

    e3 = _pour(
        "t_ghost", tmp_path, matrix_path=str(m),
        demote_pins=["BUILDER_WINDOWS_GO=Vercel X SKIPPED_OPERATOR (2026-12-02); Kaggle STRONG GO"],
    )
    assert e3["stale_pin_warnings"] == []
    assert e3["demoted_pins"] == ["BUILDER_WINDOWS_GO"]
    assert e3["invariants"]["BUILDER_WINDOWS_GO"]["lifecycle"] == "versioned"
    crystal3 = (wf_root / "t_ghost" / "LATEST_TURN0_CRYSTAL.md").read_text(encoding="utf-8")
    assert "STALE-PIN WARNING" not in crystal3
    assert "pin_demoted_immutable_to_versioned" in crystal3


# ---------------------------------------------------------------------------
# Waterfall v3 default wiring
# ---------------------------------------------------------------------------

def test_waterfall_cli_prune_default_and_opt_out(tmp_path: Path) -> None:
    """CLI argparse: supports --prune-unused and --no-prune-unused opt-out cleanly."""
    out = subprocess.run([sys.executable, str(WATERFALL_BIN), "pour", "--help"], capture_output=True, text=True, check=True).stdout
    for flag in ("--prune-unused", "--no-prune-unused", "--demote-pin", "--no-stale-pin-check"):
        assert flag in out
    src = WATERFALL_BIN.read_text(encoding="utf-8")
    assert 'dest="prune_unused", action="store_true"' in src
    assert 'dest="prune_unused", action="store_false"' in src


def test_waterfall_cli_pour_prune_and_no_prune_opt_out(tmp_path: Path) -> None:
    root = tmp_path / "wf"
    raw = tmp_path / "raw.md"
    raw.write_text("## raw\nx\n", encoding="utf-8")
    base = [
        sys.executable, str(WATERFALL_BIN), "pour", "--track", "t_cli", "--conv", "abcd1234", "--raw-file", str(raw),
        "--no-gen3", "--no-siblings", "--matrix-path", str(tmp_path / "none.md"),
    ]
    env = {"WM_WATERFALL_DIR": str(root), "HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    r0 = subprocess.run(base, capture_output=True, text=True, env=env)
    assert r0.returncode == 0, r0.stderr
    assert json.loads(r0.stdout[r0.stdout.find("{"):])["schema_version"] == "waterfall/2.0"
    r1 = subprocess.run(base + ["--prune-unused"], capture_output=True, text=True, env=env)
    assert r1.returncode == 0, r1.stderr
    assert json.loads(r1.stdout[r1.stdout.find("{"):])["schema_version"] == "waterfall/3.0"
    # Passing --no-prune-unused after --prune-unused cleanly opts out back to waterfall/2.0
    r2 = subprocess.run(base + ["--prune-unused", "--no-prune-unused"], capture_output=True, text=True, env=env)
    assert r2.returncode == 0, r2.stderr
    assert json.loads(r2.stdout[r2.stdout.find("{"):])["schema_version"] == "waterfall/2.0"


def test_dispatch_pour_passes_prune_flag(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen: list[list[str]] = []

    def fake_run(cmd, **kw):
        seen.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

    monkeypatch.setattr(dispatch.subprocess, "run", fake_run)
    monkeypatch.setattr(dispatch, "WATERFALL_ROOT", tmp_path)
    dispatch.run_waterfall_pour(track="t", conv_id="c" * 36, next_action="n", pins=[], cwd="")
    dispatch.run_waterfall_pour(track="t", conv_id="c" * 36, next_action="n", pins=[], cwd="", prune_unused=False)
    assert "--prune-unused" in seen[0] and "--no-prune-unused" not in seen[0]
    assert "--no-prune-unused" in seen[1] and "--prune-unused" not in seen[1]


def test_installed_waterfall_in_sync_with_repo() -> None:
    if not LOCAL_WATERFALL_BIN.is_file():
        pytest.skip("no local wm-waterfall installed")
    assert LOCAL_WATERFALL_BIN.read_bytes() == WATERFALL_BIN.read_bytes()


# ---------------------------------------------------------------------------
# Atomic transfer_subscriptions
# ---------------------------------------------------------------------------

OLD = "b3410039-53e0-4c0c-90fa-ee8a7927e5b9"
NEW = "d3a99a1c-8ae9-4213-85eb-88ef408c9b0c"
OTHER = "99999999-aaaa-4444-8888-999999999999"


@pytest.fixture()
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state = tmp_path / "state" / "sangha"
    state.mkdir(parents=True)
    path = state / "ide_chat.db"
    monkeypatch.setattr(bus, "STATE_DIR", state)
    monkeypatch.setattr(bus, "DB_PATH", path)
    monkeypatch.setattr(bus, "SESSIONS_FILE", state / "sessions.json")
    monkeypatch.setattr(bus, "SESSIONS_LOCK", state / "sessions.lock")
    monkeypatch.setattr(bus, "notify_bridge_sse", lambda *a, **kw: None)
    return path


def test_transfer_subscriptions_full_uuid_and_cid8_active_only(db: Path) -> None:
    s1 = bus.add_subscription("lease:released:colab:x", OLD, db_path=db)["id"]
    s2 = bus.add_subscription("msg:thread:t1", OLD[:8], db_path=db)["id"]  # cid8-stored subscriber
    s3 = bus.add_subscription("msg:thread:t2", OTHER, db_path=db)["id"]
    s4 = bus.add_subscription("msg:thread:t3", OLD, db_path=db)["id"]
    bus.remove_subscription(sub_id=s4, db_path=db)  # cancelled -> must stay untouched

    moved = bus.transfer_subscriptions(OLD[:8], NEW, db_path=db)  # cid8 prefix form
    assert moved == sorted([s1, s2])
    import sqlite3
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    rows = {r["id"]: dict(r) for r in con.execute("SELECT * FROM wait_subscriptions")}
    con.close()
    assert rows[s1]["subscriber_cid"] == NEW and rows[s2]["subscriber_cid"] == NEW
    assert rows[s3]["subscriber_cid"] == OTHER
    assert rows[s4]["subscriber_cid"] == OLD and rows[s4]["status"] == "cancelled"

    # Full UUID form, idempotent, and degenerate inputs
    assert bus.transfer_subscriptions(OLD, NEW, db_path=db) == []
    assert bus.transfer_subscriptions("", NEW, db_path=db) == []
    assert bus.transfer_subscriptions(OLD, OLD, db_path=db) == []
    assert bus.transfer_subscriptions(OTHER, NEW, new_alias="succ", db_path=db) == [s3]


def test_transfer_subscriptions_short_prefix_never_matches(db: Path) -> None:
    bus.add_subscription("msg:thread:t", OLD, db_path=db)
    assert bus.transfer_subscriptions("b341", NEW, db_path=db) == []


def test_self_rollover_reports_transferred_subscriptions(db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    wroot = tmp_path / "waterfall"
    (wroot / "trk").mkdir(parents=True)
    spine = "a" * 64
    monkeypatch.setattr(dispatch, "HOME", tmp_path)
    monkeypatch.setattr(dispatch, "STATE_DIR", db.parent)
    monkeypatch.setattr(dispatch, "DISPATCH_LOG", tmp_path / "dispatch.jsonl")
    monkeypatch.setattr(dispatch, "WATERFALL_ROOT", wroot)
    monkeypatch.setattr(dispatch, "MATRIX_PATH", tmp_path / "AMBITION_MATRIX.md")
    monkeypatch.setattr(dispatch, "VITALS_DIR", tmp_path / "vitals")
    monkeypatch.setattr(dispatch, "BRAIN_DIR", tmp_path / "brain")

    pour_calls: list[dict[str, Any]] = []

    def fake_pour(**kw: Any) -> dict[str, Any]:
        pour_calls.append(kw)
        (wroot / "trk" / "LATEST_TURN0_CRYSTAL.md").write_text(
            f"## [POOL_DELTA] Pool `#3` · Spine SHA `{spine[:12]}` · Prev Pool `abc`\nSpine {spine}\n", encoding="utf-8")
        return {"pool_seq": 3, "epoch_spine_sha256": spine}

    posted: list[str] = []
    monkeypatch.setattr(dispatch, "run_waterfall_pour", fake_pour)
    monkeypatch.setattr(dispatch, "call_agentapi_new", lambda t, m, p: {"ok": True, "new_cid": NEW})
    monkeypatch.setattr(dispatch, "post_sangha_audit", lambda **kw: posted.append(kw["body"]) or 7)

    sid = bus.add_subscription("lease:released:colab:z", OLD, db_path=db)["id"]
    ns = dict(source=OLD, track="trk", mission="m", title="T", model="", workspace="", no_matrix=True,
              no_directive=True, dry_run=False, json=True, force=True, room="general",
              sender_cid=OLD, sender_alias="x")
    assert dispatch.cmd_self_rollover(Namespace(**ns)) == 0
    res = json.loads(capsys.readouterr().out)
    assert res["transferred_subscriptions"] == [sid]
    assert res["prune_unused"] is True
    assert "transferred_subscriptions=[%d]" % sid in posted[0]
    assert "prune_unused" not in pour_calls[0]  # default v3 comes from run_waterfall_pour itself

    # Opt-out flows through to the pour call
    pour_calls.clear()
    ns2 = dict(ns, no_prune_unused=True)
    bus.add_subscription("lease:released:colab:z2", NEW, db_path=db)
    monkeypatch.setattr(dispatch, "call_agentapi_new", lambda t, m, p: {"ok": True, "new_cid": OTHER})
    assert dispatch.cmd_self_rollover(Namespace(**ns2)) == 0
    res2 = json.loads(capsys.readouterr().out)
    assert pour_calls[0]["prune_unused"] is False and res2["prune_unused"] is False
