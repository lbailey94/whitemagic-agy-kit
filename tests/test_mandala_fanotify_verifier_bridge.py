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
