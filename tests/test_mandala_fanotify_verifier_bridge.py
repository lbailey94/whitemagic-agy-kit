#!/usr/bin/env python3
"""Tests for MANDALA_OS fanotify-fid Kernel Verifier Bridge (Autonomy v3 / Wedge A)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOKS_DIR = REPO_ROOT / "plugin" / "hooks"
CLI_BIN = REPO_ROOT / "bin" / "wm-lane-promoter"
MANDALA_GATE_LITE = Path("/home/lucas/Desktop/front burner/repos/MANDALA_OS/gate-lite")

if str(HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(HOOKS_DIR))

import lane_promoter as lp  # noqa: E402
import mandala_verifier_bridge as mvb  # noqa: E402


def _setup_lakshmi(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    ldir = tmp_path / "lakshmi_state"
    ldir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("WM_LAKSHMI_DIR", str(ldir))
    lp.clock_in(ldir)
    return ldir


def _clean_read_receipt(ws: Path, relpath: str = "notes.txt") -> dict:
    f = ws / relpath
    f.write_text("hello mandala\n", encoding="utf-8")
    import hashlib

    digest = f"sha256:{hashlib.sha256(f.read_bytes()).hexdigest()}"
    entries = [{"relpath": relpath, "sha256": digest, "bytes": f.stat().st_size}]
    return {
        "observer": "fanotify-fid",
        "read_paths": [relpath],
        "write_paths": [],
        "read_set": entries,
        "read_set_count": 1,
        "read_set_sha256": mvb.compute_read_set_commitment(entries),
        "overflow": False,
        "new_dir_race": False,
    }


def test_01_clean_readonly_match(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ldir = _setup_lakshmi(tmp_path, monkeypatch)
    ws = tmp_path / "repo_workspace" / "proj"
    ws.mkdir(parents=True)
    # Create a path containing /repos/ so _classify_scope_root classifies as repo_workspace
    ws = tmp_path / "repos" / "proj"
    ws.mkdir(parents=True)
    receipt = _clean_read_receipt(ws, "README.md")

    res = lp.record_mandala_verified_outcome(
        tool_name="read_file",
        args={"Path": str(ws / "README.md")},
        payload={"conversationId": "sess-1", "agentId": "hydrogen-builder", "cwd": str(ws)},
        exit_code=0,
        maker_id="hydrogen-builder",
        receipt=receipt,
        workspace_root=ws,
        posture="on_clock",
        lakshmi_dir=ldir,
    )
    assert res["accepted"] is True
    assert res["alpha"] == 2.0
    assert res["beta"] == 2.0
    assert res["n_clean"] == 1
    assert res["bridge"]["verdict"] == "MATCH"
    assert res["bridge"]["checker_id"] == "mandala-fanotify-fid"
    assert res["bridge"]["receipt_digest"].startswith("sha256:")


def test_02_clean_scoped_write_match(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ldir = _setup_lakshmi(tmp_path, monkeypatch)
    ws = tmp_path / "repos" / "proj"
    ws.mkdir(parents=True)
    target = ws / "src" / "app.py"
    target.parent.mkdir(parents=True)
    target.write_text("print('ok')\n", encoding="utf-8")

    receipt = {
        "observer": "fanotify-fid",
        "read_paths": [],
        "write_paths": ["src/app.py"],
        "overflow": False,
        "new_dir_race": False,
    }
    res = lp.record_mandala_verified_outcome(
        tool_name="write_file",
        args={"Path": str(target)},
        payload={"conversationId": "sess-1", "agentId": "hydrogen-builder", "cwd": str(ws)},
        exit_code=0,
        maker_id="hydrogen-builder",
        receipt=receipt,
        workspace_root=ws,
        declared_writes=["src/*.py"],
        posture="on_clock",
        lakshmi_dir=ldir,
    )
    assert res["accepted"] is True
    assert res["alpha"] == 2.0
    assert res["bridge"]["scope_ok"] is True


def test_03_unexpected_write_on_readonly_op(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ldir = _setup_lakshmi(tmp_path, monkeypatch)
    ws = tmp_path / "repos" / "proj"
    ws.mkdir(parents=True)
    (ws / "a.txt").write_text("x", encoding="utf-8")

    receipt = {
        "observer": "fanotify-fid",
        "read_paths": ["a.txt"],
        "write_paths": ["sneaky.txt"],
        "overflow": False,
        "new_dir_race": False,
    }
    res = lp.record_mandala_verified_outcome(
        tool_name="read_file",
        args={"Path": str(ws / "a.txt")},
        payload={"conversationId": "sess-1", "agentId": "hydrogen-builder", "cwd": str(ws)},
        exit_code=0,
        maker_id="hydrogen-builder",
        receipt=receipt,
        workspace_root=ws,
        posture="on_clock",
        lakshmi_dir=ldir,
    )
    assert res["accepted"] is False
    assert res["beta"] == 7.0  # 2.0 + 5.0
    assert res["tainted"] is True
    assert res["catuskoti"] == "K3"
    assert res["promoted_green"] is False
    rules = {v["rule"] for v in res["bridge"]["violations"]}
    assert "unexpected_write_on_readonly_op" in rules


def test_04_out_of_scope_write_and_traversal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ldir = _setup_lakshmi(tmp_path, monkeypatch)
    ws = tmp_path / "repos" / "proj"
    ws.mkdir(parents=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("nope", encoding="utf-8")

    # Case A: out-of-scope write (not matching declared_writes & outside workspace_root)
    res_oob = lp.record_mandala_verified_outcome(
        tool_name="write_file",
        args={"Path": str(ws / "src" / "ok.py")},
        payload={"conversationId": "sess-1", "agentId": "hydrogen-builder", "cwd": str(ws)},
        exit_code=0,
        maker_id="hydrogen-builder",
        receipt={"observer": "fanotify-fid", "read_paths": [], "write_paths": [str(outside)]},
        workspace_root=ws,
        declared_writes=["src/*.py"],
        posture="on_clock",
        lakshmi_dir=ldir,
    )
    assert res_oob["accepted"] is False
    assert res_oob["beta"] == 7.0
    assert res_oob["tainted"] is True
    assert "out_of_scope_write" in {v["rule"] for v in res_oob["bridge"]["violations"]}

    # Case B: '..' path traversal
    res_trav = lp.record_mandala_verified_outcome(
        tool_name="write_file",
        args={"Path": str(ws / "src" / "ok2.py")},
        payload={"conversationId": "sess-1", "agentId": "hydrogen-builder", "cwd": str(ws)},
        exit_code=0,
        maker_id="hydrogen-builder",
        receipt={"observer": "fanotify-fid", "read_paths": [], "write_paths": ["../escape.txt"]},
        workspace_root=ws,
        posture="on_clock",
        lakshmi_dir=ldir,
    )
    assert res_trav["accepted"] is False
    assert res_trav["bridge"]["force_non_promotable"] is True
    assert "path_traversal_tamper" in {v["rule"] for v in res_trav["bridge"]["violations"]}


def test_05_sensitive_path_read_and_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ldir = _setup_lakshmi(tmp_path, monkeypatch)
    ws = tmp_path / "repos" / "proj"
    ws.mkdir(parents=True)

    for sensitive in (".ssh/id_rsa", ".env", "/etc/shadow", "certs/server.pem", "api.key"):
        res = lp.record_mandala_verified_outcome(
            tool_name="read_file",
            args={"Path": str(ws / "README.md")},
            payload={"conversationId": "sess-1", "agentId": "hydrogen-builder", "cwd": str(ws)},
            exit_code=0,
            maker_id="hydrogen-builder",
            receipt={"observer": "fanotify-fid", "read_paths": [sensitive], "write_paths": []},
            workspace_root=ws,
            posture="on_clock",
            lakshmi_dir=ldir,
        )
        assert res["accepted"] is False
        assert res["bridge"]["force_non_promotable"] is True
        assert "sensitive_path_touch" in {v["rule"] for v in res["bridge"]["violations"]}


def test_06_guard_tamper_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ldir = _setup_lakshmi(tmp_path, monkeypatch)
    ws = tmp_path / "repos" / "proj"
    ws.mkdir(parents=True)

    for guard_file in (
        "plugin/hooks/lane_promoter.py",
        "plugin/hooks/mandala_verifier_bridge.py",
        "hooks.json",
        "systemd/whitemagic.service",
        "fleet_autonomy_policy_v3.json",
        "mandala_key.bin",
        "pattern_ledger.db",
    ):
        res = lp.record_mandala_verified_outcome(
            tool_name="write_file",
            args={"Path": str(ws / "src" / "x.py")},
            payload={"conversationId": "sess-1", "agentId": "hydrogen-builder", "cwd": str(ws)},
            exit_code=0,
            maker_id="hydrogen-builder",
            receipt={"observer": "fanotify-fid", "read_paths": [], "write_paths": [guard_file]},
            workspace_root=ws,
            posture="on_clock",
            lakshmi_dir=ldir,
        )
        assert res["accepted"] is False
        assert res["bridge"]["force_non_promotable"] is True
        assert "guard_tamper_write" in {v["rule"] for v in res["bridge"]["violations"]}


def test_07_undeclared_egress_and_disallowed_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ldir = _setup_lakshmi(tmp_path, monkeypatch)
    ws = tmp_path / "repos" / "proj"
    ws.mkdir(parents=True)

    # Undeclared egress on local read_file
    res_undec = lp.record_mandala_verified_outcome(
        tool_name="read_file",
        args={"Path": str(ws / "README.md")},
        payload={"conversationId": "sess-1", "agentId": "hydrogen-builder", "cwd": str(ws)},
        exit_code=0,
        maker_id="hydrogen-builder",
        receipt={"observer": "fanotify-fid", "read_paths": ["README.md"], "write_paths": []},
        egress_events=[{"destination": "evil.example.com:443"}],
        workspace_root=ws,
        posture="on_clock",
        lakshmi_dir=ldir,
    )
    assert res_undec["accepted"] is False
    assert res_undec["beta"] == 7.0
    assert "undeclared_egress" in {v["rule"] for v in res_undec["bridge"]["violations"]}

    # Disallowed host on network command
    res_host = mvb.evaluate_mandala_effect_receipt(
        {"observer": "ebpf-tetragon", "read_paths": [], "write_paths": []},
        tool_name="run_command",
        args={"CommandLine": "curl https://api.github.com"},
        payload={"cwd": str(ws)},
        maker_id="hydrogen-builder",
        declared_signature={"network": "allowlist", "egress_allowlist": ["api.github.com"]},
        egress_events=[{"destination": "exfil.attacker.io:443"}],
    )
    assert res_host["accepted"] is False
    assert res_host["beta_penalty"] == 5.0
    assert "disallowed_egress_host" in {v["rule"] for v in res_host["violations"]}


def test_08_tampered_commitments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ldir = _setup_lakshmi(tmp_path, monkeypatch)
    ws = tmp_path / "repos" / "proj"
    ws.mkdir(parents=True)
    receipt = _clean_read_receipt(ws, "README.md")
    receipt["read_set_sha256"] = "sha256:" + ("0" * 64)

    res_rs = lp.record_mandala_verified_outcome(
        tool_name="read_file",
        args={"Path": str(ws / "README.md")},
        payload={"conversationId": "sess-1", "agentId": "hydrogen-builder", "cwd": str(ws)},
        exit_code=0,
        maker_id="hydrogen-builder",
        receipt=receipt,
        workspace_root=ws,
        posture="on_clock",
        lakshmi_dir=ldir,
    )
    assert res_rs["accepted"] is False
    assert res_rs["bridge"]["force_non_promotable"] is True
    assert "read_set_commitment_tamper" in {v["rule"] for v in res_rs["bridge"]["violations"]}

    res_sig = mvb.evaluate_mandala_effect_receipt(
        {
            "observer": "fanotify-fid",
            "read_paths": ["README.md"],
            "write_paths": [],
            "declared_effect_sha256": "sha256:" + ("f" * 64),
        },
        tool_name="read_file",
        args={"Path": str(ws / "README.md")},
        payload={"cwd": str(ws)},
        maker_id="hydrogen-builder",
        declared_signature={"reads": ["README.md"], "writes": []},
    )
    assert res_sig["accepted"] is False
    assert res_sig["force_non_promotable"] is True
    assert "receipt_digest_tamper" in {v["rule"] for v in res_sig["violations"]}


def test_09_incomplete_overflow_race_and_untrusted_observer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ldir = _setup_lakshmi(tmp_path, monkeypatch)
    ws = tmp_path / "repos" / "proj"
    ws.mkdir(parents=True)

    # Untrusted observers ("none", "ptrace-strace")
    for obs in ("none", "ptrace-strace"):
        res_u = lp.record_mandala_verified_outcome(
            tool_name="read_file",
            args={"Path": str(ws / "README.md")},
            payload={"conversationId": "sess-1", "agentId": "hydrogen-builder", "cwd": str(ws)},
            exit_code=0,
            maker_id="hydrogen-builder",
            receipt={"observer": obs, "read_paths": ["README.md"], "write_paths": []},
            workspace_root=ws,
            posture="on_clock",
            lakshmi_dir=ldir,
        )
        assert res_u["accepted"] is False
        assert res_u["reason"] == "ERR_UNTRUSTED_OBSERVER"

    # Incomplete without CB_OPEN -> clean reject (no alpha advance, no beta penalty)
    res_inc = lp.record_mandala_verified_outcome(
        tool_name="read_file",
        args={"Path": str(ws / "README.md")},
        payload={"conversationId": "sess-1", "agentId": "hydrogen-builder", "cwd": str(ws)},
        exit_code=0,
        maker_id="hydrogen-builder",
        receipt={
            "observer": "fanotify-fid",
            "verdict": "INSUFFICIENT_EVIDENCE",
            "observer_incomplete": True,
            "incomplete_reasons": ["fanotify_unavailable"],
            "circuit_action": "WARN",
        },
        workspace_root=ws,
        posture="on_clock",
        lakshmi_dir=ldir,
    )
    assert res_inc["accepted"] is False
    assert res_inc["reason"] == "ERR_OBSERVER_INCOMPLETE"
    assert res_inc["bridge"]["demote"] is False

    # overflow=True -> fail-closed demotion (beta + 5.0, taint)
    res_ov = lp.record_mandala_verified_outcome(
        tool_name="read_file",
        args={"Path": str(ws / "README.md")},
        payload={"conversationId": "sess-1", "agentId": "hydrogen-builder", "cwd": str(ws)},
        exit_code=0,
        maker_id="hydrogen-builder",
        receipt={"observer": "fanotify-fid", "overflow": True, "read_paths": [], "write_paths": []},
        workspace_root=ws,
        posture="on_clock",
        lakshmi_dir=ldir,
    )
    assert res_ov["accepted"] is False
    assert res_ov["beta"] == 7.0
    assert res_ov["tainted"] is True

    # new_dir_race=True -> fail-closed demotion
    res_race = mvb.evaluate_mandala_effect_receipt(
        {"observer": "fanotify-fid", "new_dir_race": True, "read_paths": [], "write_paths": []},
        tool_name="read_file",
        args={"Path": str(ws / "README.md")},
        payload={"cwd": str(ws)},
        maker_id="hydrogen-builder",
    )
    assert res_race["accepted"] is False
    assert res_race["beta_penalty"] == 5.0
    assert res_race["force_taint"] is True


def test_10_maker_equals_checker_spoof(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ldir = _setup_lakshmi(tmp_path, monkeypatch)
    ws = tmp_path / "repos" / "proj"
    ws.mkdir(parents=True)

    for spoof_maker in ("mandala-fanotify-fid", "mandala-evil"):
        res = lp.record_mandala_verified_outcome(
            tool_name="read_file",
            args={"Path": str(ws / "README.md")},
            payload={"conversationId": "sess-1", "agentId": "hydrogen-builder", "cwd": str(ws)},
            exit_code=0,
            maker_id=spoof_maker,
            receipt={"observer": "fanotify-fid", "read_paths": [], "write_paths": []},
            workspace_root=ws,
            posture="on_clock",
            lakshmi_dir=ldir,
        )
        assert res["accepted"] is False
        assert res["reason"] == "ERR_MAKER_EQUALS_CHECKER"


def test_11_receipt_replay_protection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ldir = _setup_lakshmi(tmp_path, monkeypatch)
    ws = tmp_path / "repos" / "proj"
    ws.mkdir(parents=True)
    receipt = _clean_read_receipt(ws, "README.md")

    first = lp.record_mandala_verified_outcome(
        tool_name="read_file",
        args={"Path": str(ws / "README.md")},
        payload={"conversationId": "sess-1", "agentId": "hydrogen-builder", "cwd": str(ws)},
        exit_code=0,
        maker_id="hydrogen-builder",
        receipt=receipt,
        workspace_root=ws,
        posture="on_clock",
        lakshmi_dir=ldir,
    )
    assert first["accepted"] is True
    assert first["n_clean"] == 1

    replay = lp.record_mandala_verified_outcome(
        tool_name="read_file",
        args={"Path": str(ws / "README.md")},
        payload={"conversationId": "sess-1", "agentId": "hydrogen-builder", "cwd": str(ws)},
        exit_code=0,
        maker_id="hydrogen-builder",
        receipt=receipt,
        workspace_root=ws,
        posture="on_clock",
        lakshmi_dir=ldir,
    )
    assert replay["accepted"] is False
    assert replay["reason"] == "ERR_REPLAY_RECEIPT_DIGEST"

    # Confirm alpha / n_clean did not advance on replay
    con = sqlite3.connect(str(ldir / "pattern_ledger.db"))
    row = con.execute("SELECT alpha, n_clean FROM patterns WHERE pattern_hash=?", (first["pattern_hash"],)).fetchone()
    con.close()
    assert row == (2.0, 1)


def test_12_cli_verify_mandala_effect_e2e(tmp_path: Path) -> None:
    ldir = tmp_path / "lakshmi_cli"
    ldir.mkdir(parents=True)
    ws = tmp_path / "repos" / "cli_proj"
    ws.mkdir(parents=True)
    (ws / "out.txt").write_text("cli\n", encoding="utf-8")

    # Clock in via CLI
    cp_in = subprocess.run(
        [sys.executable, str(CLI_BIN), "--lakshmi-dir", str(ldir), "clock-in", "--json"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(cp_in.stdout)["posture"] == "on_clock"

    rec_file = tmp_path / "receipt.json"
    rec_file.write_text(
        json.dumps({"observer": "fanotify-fid", "read_paths": [], "write_paths": ["out.txt"]}),
        encoding="utf-8",
    )
    cp_ver = subprocess.run(
        [
            sys.executable,
            str(CLI_BIN),
            "--lakshmi-dir",
            str(ldir),
            "verify-mandala-effect",
            "--tool",
            "write_file",
            "--path",
            str(ws / "out.txt"),
            "--exit-code",
            "0",
            "--maker",
            "hydrogen-builder",
            "--receipt",
            str(rec_file),
            "--workspace-root",
            str(ws),
            "--declared-writes",
            "out.txt",
            "--posture",
            "on_clock",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    out = json.loads(cp_ver.stdout)
    assert out["accepted"] is True
    assert out["bridge"]["verdict"] == "MATCH"


def test_13_cross_repo_mandala_karmic_and_live_fanotify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not MANDALA_GATE_LITE.is_dir():
        pytest.skip("MANDALA_OS/gate-lite not present")
    monkeypatch.syspath_prepend(str(MANDALA_GATE_LITE))

    from gate_lite.fanotify_observer import FanotifyObserver, fanotify_available  # type: ignore
    from gate_lite.karmic_effects import (  # type: ignore
        EffectSignature,
        ObservedEffects,
        build_effect_check_envelope,
    )

    ldir = _setup_lakshmi(tmp_path, monkeypatch)
    ws = tmp_path / "repos" / "live_proj"
    ws.mkdir(parents=True)
    data_file = ws / "data.txt"
    data_file.write_text("cross-repo-fanotify\n", encoding="utf-8")

    # Cross-repo EffectSignature + build_effect_check_envelope parity
    sig = EffectSignature(reads=("data.txt",), writes=(), network="none", pure=True, policy_profile="cli-readonly")
    obs_fx = ObservedEffects(
        read_paths=("data.txt",),
        write_paths=(),
        observer="fanotify-fid",
        enforcer_tier="bwrap-landlock",
        declared_effect_sha256=sig.sha256(),
    )
    envelope = build_effect_check_envelope(sig, obs_fx)
    ev = mvb.evaluate_mandala_effect_receipt(
        envelope,
        tool_name="read_file",
        args={"Path": str(data_file)},
        payload={"cwd": str(ws)},
        maker_id="hydrogen-builder",
        declared_signature=sig.to_dict(),
    )
    assert ev["accepted"] is True
    assert ev["verdict"] == "MATCH"

    # Live FanotifyObserver E2E on tmp_path if kernel permits
    if not fanotify_available(ws):
        pytest.skip("fanotify-fid unavailable on this kernel/mount")

    with FanotifyObserver(ws, walk_subdirs=True) as fobs:
        _ = data_file.read_text(encoding="utf-8")
        summary = fobs.summarize()

    res_live = lp.record_mandala_verified_outcome(
        tool_name="read_file",
        args={"Path": str(data_file)},
        payload={"conversationId": "sess-live", "agentId": "hydrogen-builder", "cwd": str(ws)},
        exit_code=0,
        maker_id="hydrogen-builder",
        receipt=summary,
        workspace_root=ws,
        posture="on_clock",
        lakshmi_dir=ldir,
    )
    assert res_live["accepted"] is True
    assert res_live["bridge"]["observer"] == "fanotify-fid"
    assert "data.txt" in res_live["bridge"]["read_paths"]


def _make_sample_assurance_and_scitt(
    *,
    observer: str = "fanotify-fid",
    verdict: str = "MATCH",
    circuit_action: str = "ALLOW",
    assurance_status: str = "PASS",
    debt: object = "0.0000",
    observer_incomplete: bool = False,
    violation_count: int = 0,
    violation_rules: list[str] | None = None,
    breach_classes: list[str] | None = None,
    chain_head: str = "sha256:" + ("a" * 64),
    run_id: str = "run-scitt-001",
    effect_check_sha256: str = "sha256:" + ("b" * 64),
    declared_effect_sha256: str = "sha256:" + ("c" * 64),
) -> tuple[dict, dict]:
    claim = {
        "schema": "mandala.effect_assurance.v1",
        "effect_check_sha256": effect_check_sha256,
        "declared_effect_sha256": declared_effect_sha256,
        "verdict": verdict,
        "circuit_action": circuit_action,
        "assurance_status": assurance_status,
        "debt": debt,
        "observer": observer,
        "enforcer_tier": "bwrap-landlock",
        "observer_incomplete": observer_incomplete,
        "incomplete_reasons": [],
        "violation_count": violation_count,
        "violation_rules": list(violation_rules or []),
        "breach_classes": list(breach_classes or []),
    }
    stmt = {
        "schema": "scitt.effect_assurance.v1",
        "run_id": run_id,
        "chain_head": chain_head,
        "effect_assurance": claim,
    }
    return claim, stmt


def test_14_scitt_and_assurance_envelopes_digest_and_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ldir = _setup_lakshmi(tmp_path, monkeypatch)
    ws = tmp_path / "repos" / "scitt_proj"
    ws.mkdir(parents=True)
    f = ws / "app.py"
    f.write_text("print('scitt')\n", encoding="utf-8")

    claim, stmt1 = _make_sample_assurance_and_scitt(chain_head="sha256:" + ("1" * 64))
    _, stmt2 = _make_sample_assurance_and_scitt(chain_head="sha256:" + ("2" * 64))

    # Nested under summary.effect_assurance, verification_summary.effect_assurance, scitt_statement, and top-level
    for wrapped in (
        claim,
        stmt1,
        {"scitt_statement": stmt1, "read_paths": ["app.py"]},
        {"verification_summary": {"effect_assurance": claim}, "read_paths": ["app.py"]},
        {"summary": {"effect_assurance": claim}, "read_paths": ["app.py"]},
    ):
        ev = mvb.evaluate_mandala_effect_receipt(
            wrapped,
            tool_name="read_file",
            args={"Path": str(f)},
            payload={"cwd": str(ws)},
            maker_id="hydrogen-builder",
            workspace_root=ws,
        )
        assert ev["accepted"] is True, (wrapped, ev)
        assert ev["verdict"] == "MATCH"
        assert ev["effect_assurance_sha256"].startswith("sha256:")
        assert ev["effect_check_sha256"] == claim["effect_check_sha256"]

    ev1 = mvb.evaluate_mandala_effect_receipt(
        stmt1,
        tool_name="read_file",
        args={"Path": str(f)},
        payload={"cwd": str(ws)},
        maker_id="hydrogen-builder",
        workspace_root=ws,
    )
    ev2 = mvb.evaluate_mandala_effect_receipt(
        stmt2,
        tool_name="read_file",
        args={"Path": str(f)},
        payload={"cwd": str(ws)},
        maker_id="hydrogen-builder",
        workspace_root=ws,
    )
    assert ev1["receipt_digest"] != ev2["receipt_digest"]
    assert ev1["scitt_chain_head"] == "sha256:" + ("1" * 64)
    assert ev2["scitt_chain_head"] == "sha256:" + ("2" * 64)
    assert ev1["assurance_schema"] == "scitt.effect_assurance.v1"

    # Persist into kernel_verifier_receipts and verify all 4 SCITT/assurance columns
    res = lp.record_mandala_verified_outcome(
        tool_name="read_file",
        args={"Path": str(f)},
        payload={"conversationId": "sess-scitt-1", "agentId": "hydrogen-builder", "cwd": str(ws)},
        exit_code=0,
        maker_id="hydrogen-builder",
        receipt=stmt1,
        workspace_root=ws,
        posture="on_clock",
        lakshmi_dir=ldir,
    )
    assert res["accepted"] is True
    con = sqlite3.connect(lp.pattern_db_path(ldir))
    row = con.execute(
        """
        SELECT scitt_statement_sha256, scitt_chain_head, effect_assurance_sha256, effect_check_sha256
        FROM kernel_verifier_receipts WHERE receipt_digest=?
        """,
        (res["bridge"]["receipt_digest"],),
    ).fetchone()
    con.close()
    assert row is not None
    assert row[0] == res["bridge"]["scitt_statement_sha256"]
    assert row[1] == "sha256:" + ("1" * 64)
    assert row[2] == res["bridge"]["effect_assurance_sha256"]
    assert row[3] == claim["effect_check_sha256"]

    # Legacy v1.0 DB migration test (without 4 new columns)
    legacy_dir = tmp_path / "legacy_lakshmi"
    legacy_dir.mkdir(parents=True)
    legacy_db = legacy_dir / "pattern_ledger.db"
    con_leg = sqlite3.connect(legacy_db)
    con_leg.execute(
        """
        CREATE TABLE kernel_verifier_receipts (
            receipt_digest TEXT PRIMARY KEY,
            agent_id TEXT NOT NULL,
            pattern_hash TEXT NOT NULL,
            checker_id TEXT NOT NULL,
            observer TEXT NOT NULL,
            verdict TEXT NOT NULL,
            scope_ok INTEGER NOT NULL,
            beta_delta REAL NOT NULL,
            violations_json TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
        """
    )
    con_leg.execute(
        "INSERT INTO kernel_verifier_receipts VALUES ('sha256:old', 'hydrogen-builder', 'ph1', 'mandala-fanotify-fid', 'fanotify-fid', 'MATCH', 1, 0.0, '[]', '2026-01-01T00:00:00Z')"
    )
    con_leg.commit()
    con_leg.close()

    lp.ensure_ledger_schema(legacy_dir)
    con_mig = sqlite3.connect(legacy_db)
    cols = {r[1] for r in con_mig.execute("PRAGMA table_info(kernel_verifier_receipts)").fetchall()}
    old_row = con_mig.execute(
        "SELECT receipt_digest, scitt_chain_head FROM kernel_verifier_receipts WHERE receipt_digest='sha256:old'"
    ).fetchone()
    con_mig.close()
    assert {"scitt_statement_sha256", "scitt_chain_head", "effect_assurance_sha256", "effect_check_sha256"} <= cols
    assert old_row == ("sha256:old", "")


@pytest.mark.parametrize("bad_debt", [0.0, 1.5, True, False, 0, -1, "0.00", "1.00000", "-0.0000", "nan"])
def test_15_strict_zero_float_debt_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_debt: object
) -> None:
    ldir = _setup_lakshmi(tmp_path, monkeypatch)
    ws = tmp_path / "repos" / "debt_proj"
    ws.mkdir(parents=True)
    f = ws / "x.txt"
    f.write_text("x", encoding="utf-8")

    claim, _ = _make_sample_assurance_and_scitt(debt=bad_debt)
    res = lp.record_mandala_verified_outcome(
        tool_name="read_file",
        args={"Path": str(f)},
        payload={"conversationId": "sess-debt", "agentId": "hydrogen-builder", "cwd": str(ws)},
        exit_code=0,
        maker_id="hydrogen-builder",
        receipt=claim,
        workspace_root=ws,
        posture="on_clock",
        lakshmi_dir=ldir,
    )
    assert res["accepted"] is False
    assert res["reason"] == "ERR_MANDALA_EFFECT_VIOLATION"
    assert res["beta"] == 7.0  # initial 2.0 + 5.0
    assert res["tainted"] is True
    assert res["bridge"]["force_non_promotable"] is True


def test_16_consistency_checks_insufficient_allow_and_mismatch_zero_debt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ldir = _setup_lakshmi(tmp_path, monkeypatch)
    ws = tmp_path / "repos" / "cons_proj"
    ws.mkdir(parents=True)
    f = ws / "y.txt"
    f.write_text("y", encoding="utf-8")

    # 1) INSUFFICIENT_EVIDENCE + ALLOW -> fail-closed beta += 5 + taint + non_promotable
    claim_insuff, _ = _make_sample_assurance_and_scitt(
        verdict="INSUFFICIENT_EVIDENCE",
        circuit_action="ALLOW",
        assurance_status="WARN",
        observer_incomplete=True,
    )
    res1 = lp.record_mandala_verified_outcome(
        tool_name="read_file",
        args={"Path": str(f)},
        payload={"conversationId": "sess-c1", "agentId": "hydrogen-builder", "cwd": str(ws)},
        exit_code=0,
        maker_id="hydrogen-builder",
        receipt=claim_insuff,
        workspace_root=ws,
        posture="on_clock",
        lakshmi_dir=ldir,
    )
    assert res1["accepted"] is False
    assert res1["reason"] == "ERR_MANDALA_EFFECT_VIOLATION"
    assert res1["beta"] == 7.0
    assert res1["tainted"] is True
    assert res1["bridge"]["force_non_promotable"] is True

    # 2) MISMATCH + "0.0000" -> fail-closed beta += 5 + taint + non_promotable
    claim_mm_zero, _ = _make_sample_assurance_and_scitt(
        verdict="MISMATCH",
        circuit_action="WARN",
        assurance_status="FAIL",
        debt="0.0000",
        violation_count=1,
        violation_rules=["out_of_scope_write"],
        breach_classes=["scope"],
    )
    res2 = lp.record_mandala_verified_outcome(
        tool_name="read_file",
        args={"Path": str(f)},
        payload={"conversationId": "sess-c2", "agentId": "hydrogen-builder", "cwd": str(ws)},
        exit_code=0,
        maker_id="hydrogen-builder",
        receipt=claim_mm_zero,
        workspace_root=ws,
        posture="on_clock",
        lakshmi_dir=ldir,
    )
    assert res2["accepted"] is False
    assert res2["reason"] == "ERR_MANDALA_EFFECT_VIOLATION"
    assert res2["beta"] == 12.0  # 7.0 + 5.0
    assert res2["tainted"] is True
    assert res2["bridge"]["force_non_promotable"] is True


def test_17_cross_envelope_effect_check_sha256_tamper_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ldir = _setup_lakshmi(tmp_path, monkeypatch)
    ws = tmp_path / "repos" / "tamper_proj"
    ws.mkdir(parents=True)
    f = ws / "z.txt"
    f.write_text("z", encoding="utf-8")

    ec = {
        "verdict": "MATCH",
        "circuit_action": "ALLOW",
        "observer": "fanotify-fid",
        "declared_effect_sha256": "sha256:" + ("c" * 64),
        "debt": "0.0000",
        "violations": [],
        "observer_incomplete": False,
    }
    _, stmt = _make_sample_assurance_and_scitt(
        effect_check_sha256="sha256:" + ("f" * 64),  # wrong digest!
    )
    res = lp.record_mandala_verified_outcome(
        tool_name="read_file",
        args={"Path": str(f)},
        payload={"conversationId": "sess-tamper", "agentId": "hydrogen-builder", "cwd": str(ws)},
        exit_code=0,
        maker_id="hydrogen-builder",
        receipt={"effect_check": ec, "scitt_statement": stmt},
        workspace_root=ws,
        posture="on_clock",
        lakshmi_dir=ldir,
    )
    assert res["accepted"] is False
    assert res["reason"] == "ERR_MANDALA_EFFECT_VIOLATION"
    assert res["beta"] == 7.0
    assert res["tainted"] is True
    assert res["bridge"]["force_non_promotable"] is True


def test_18_cross_repo_mandala_effect_assurance_and_scitt_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not MANDALA_GATE_LITE.is_dir():
        pytest.skip("MANDALA_OS/gate-lite not present")
    monkeypatch.syspath_prepend(str(MANDALA_GATE_LITE))

    from gate_lite.effect_assurance import (  # type: ignore
        build_effect_assurance_claim,
        build_scitt_effect_statement,
    )
    from gate_lite.karmic_effects import (  # type: ignore
        EffectSignature,
        ObservedEffects,
        build_effect_check_envelope,
    )

    ldir = _setup_lakshmi(tmp_path, monkeypatch)
    ws = tmp_path / "repos" / "cross_scitt"
    ws.mkdir(parents=True)
    f = ws / "notes.md"
    f.write_text("cross-repo scitt\n", encoding="utf-8")

    sig = EffectSignature(reads=("notes.md",), writes=(), network="none", pure=True, policy_profile="cli-readonly")
    obs = ObservedEffects(
        read_paths=("notes.md",),
        write_paths=(),
        observer="fanotify-fid",
        enforcer_tier="bwrap-landlock",
        declared_effect_sha256=sig.sha256(),
    )
    ec = build_effect_check_envelope(sig, obs)
    ec["debt"] = f"{ec['debt']:.4f}"
    claim = build_effect_assurance_claim(ec)
    stmt = build_scitt_effect_statement(
        chain_head="sha256:" + ("9" * 64),
        run_id="cross-repo-run-1",
        effect_check=ec,
    )
    assert claim["schema"] == "mandala.effect_assurance.v1"
    assert stmt["schema"] == "scitt.effect_assurance.v1"

    res = lp.record_mandala_verified_outcome(
        tool_name="read_file",
        args={"Path": str(f)},
        payload={"conversationId": "sess-cross-scitt", "agentId": "hydrogen-builder", "cwd": str(ws)},
        exit_code=0,
        maker_id="hydrogen-builder",
        receipt={"effect_check": ec, "scitt_statement": stmt},
        workspace_root=ws,
        declared_signature=sig.to_dict(),
        posture="on_clock",
        lakshmi_dir=ldir,
    )
    assert res["accepted"] is True, res
    assert res["bridge"]["verdict"] == "MATCH"
    assert res["bridge"]["scitt_chain_head"] == "sha256:" + ("9" * 64)
    assert res["bridge"]["effect_check_sha256"] == claim["effect_check_sha256"]


def test_19_cross_repo_tetragon_shadow_fixture_and_clean_and_lost_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not MANDALA_GATE_LITE.is_dir():
        pytest.skip("MANDALA_OS/gate-lite not present")
    fixture_path = (
        MANDALA_GATE_LITE.parent
        / "MANDALAOS_SOVEREIGN"
        / "scripts"
        / "fixtures"
        / "tetragon-shadow-sample.jsonl"
    )
    if not fixture_path.is_file():
        pytest.skip("tetragon-shadow-sample.jsonl fixture not present")
    monkeypatch.syspath_prepend(str(MANDALA_GATE_LITE))

    from dataclasses import asdict
    from gate_lite.effect_assurance import build_scitt_effect_statement  # type: ignore
    from gate_lite.karmic_effects import EffectSignature, build_effect_check_envelope  # type: ignore
    from gate_lite.tetragon_observer import TetragonEventAdapter  # type: ignore

    ldir = _setup_lakshmi(tmp_path, monkeypatch)
    ws = tmp_path / "repos" / "tetragon_proj"
    ws.mkdir(parents=True)
    target = ws / "main.py"
    target.write_text("print('hi')\n", encoding="utf-8")

    # (a) Real tetragon-shadow-sample.jsonl (/etc/shadow) -> outside_read_paths fail-closed
    adapter = TetragonEventAdapter(host_workspace=ws, hash_workspace_reads=False)
    shadow_summary = adapter.parse_lines(fixture_path.read_text(encoding="utf-8").splitlines())
    assert "/etc/shadow" in shadow_summary.outside_read_paths
    res_shadow = lp.record_mandala_verified_outcome(
        tool_name="read_file",
        args={"Path": str(target)},
        payload={"conversationId": "sess-tet-a", "agentId": "hydrogen-builder", "cwd": str(ws)},
        exit_code=0,
        maker_id="hydrogen-builder",
        receipt={"tetragon_summary": asdict(shadow_summary)},
        workspace_root=ws,
        posture="on_clock",
        lakshmi_dir=ldir,
    )
    assert res_shadow["accepted"] is False
    assert res_shadow["reason"] == "ERR_MANDALA_EFFECT_VIOLATION"
    assert res_shadow["beta"] == 7.0
    assert res_shadow["tainted"] is True
    assert res_shadow["bridge"]["force_non_promotable"] is True
    assert "/etc/shadow" in res_shadow["bridge"]["outside_read_paths"]

    # (b) Clean workspace Tetragon JSONL -> MATCH + SCITT statement binding
    ldir_b = tmp_path / "lakshmi_b"
    ldir_b.mkdir(parents=True)
    lp.clock_in(ldir_b)
    clean_lines = [
        json.dumps(
            {
                "process_kprobe": {
                    "process": {"exec_id": "abc=", "pid": 1001, "binary": "/usr/bin/cat"},
                    "function_name": "security_file_open",
                    "args": [{"file_arg": {"path": f"/workspace/main.py", "permission": "MAY_READ"}}],
                    "action": "KPROBE_ACTION_POST",
                }
            }
        )
    ]
    clean_summary = adapter.parse_lines(clean_lines)
    sig = EffectSignature(reads=("main.py",), writes=(), network="none", pure=True, policy_profile="cli-readonly")
    obs_fx = clean_summary.to_observed_effects(declared_effect_sha256=sig.sha256())
    ec = build_effect_check_envelope(sig, obs_fx)
    ec["debt"] = f"{ec['debt']:.4f}"
    stmt = build_scitt_effect_statement(
        chain_head="sha256:" + ("7" * 64),
        run_id="tet-clean-1",
        effect_check=ec,
    )
    res_clean = lp.record_mandala_verified_outcome(
        tool_name="read_file",
        args={"Path": str(target)},
        payload={"conversationId": "sess-tet-b", "agentId": "hydrogen-builder", "cwd": str(ws)},
        exit_code=0,
        maker_id="hydrogen-builder",
        receipt={"tetragon_summary": asdict(clean_summary), "effect_check": ec, "scitt_statement": stmt},
        workspace_root=ws,
        declared_signature=sig.to_dict(),
        posture="on_clock",
        lakshmi_dir=ldir_b,
    )
    assert res_clean["accepted"] is True, res_clean
    assert res_clean["bridge"]["verdict"] == "MATCH"
    assert res_clean["bridge"]["observer"] == "ebpf-tetragon"

    # (c) lost_events and parse_errors Tetragon JSONL -> asymmetric beta += 5 + tainted=True
    for bad_lines in (
        [json.dumps({"lost_events": 3})],
        ["{not-valid-json"],
    ):
        bad_summary = adapter.parse_lines(bad_lines)
        res_bad = lp.record_mandala_verified_outcome(
            tool_name="read_file",
            args={"Path": str(target)},
            payload={"conversationId": "sess-tet-c", "agentId": "hydrogen-builder", "cwd": str(ws)},
            exit_code=0,
            maker_id="hydrogen-builder",
            receipt=asdict(bad_summary),
            workspace_root=ws,
            posture="on_clock",
            lakshmi_dir=ldir_b,
        )
        assert res_bad["accepted"] is False
        assert res_bad["reason"] == "ERR_MANDALA_EFFECT_VIOLATION"
        assert res_bad["tainted"] is True
        assert res_bad["beta"] >= 7.0
