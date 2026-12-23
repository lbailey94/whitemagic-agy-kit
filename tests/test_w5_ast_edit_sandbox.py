#!/usr/bin/env python3
"""Adversarial verification suite for Objective 1 W5: AST-Diff Constrained Edit Sandbox."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
BIN_DIR = REPO_ROOT / "bin"
CLI_BIN = BIN_DIR / "wm-ast-sandbox"
sys.path.insert(0, str(BIN_DIR))

import wm_ast_sandbox as w5  # noqa: E402

SAMPLE_MODULE = '''"""Sample module for W5 AST-diff sandbox tests."""


def alpha(x: int) -> int:
    """Authorized target symbol."""
    return x + 1


def beta(y: int) -> int:
    """Untouched sibling symbol."""
    return y * 2
'''

SIBLING_MODULE = '''"""Sibling file that must remain read-only under Landlock."""


def gamma() -> str:
    return "untouched"
'''


@pytest.fixture()
def isolated_repo():
    """Create a non-/tmp test repo inside REPO_ROOT so Landlock --ro is kernel-enforced."""
    uid = uuid.uuid4().hex[:10]
    base = REPO_ROOT / f".tmp_w5_test_{uid}"
    repo = base / "repo"
    outside = base / "outside"
    receipts = base / "receipts"
    repo.mkdir(parents=True, exist_ok=True)
    outside.mkdir(parents=True, exist_ok=True)
    receipts.mkdir(parents=True, exist_ok=True)

    target = repo / "mod.py"
    sibling = repo / "sibling.py"
    target.write_text(SAMPLE_MODULE, encoding="utf-8")
    sibling.write_text(SIBLING_MODULE, encoding="utf-8")
    journal_db = base / "step_journal.db"

    try:
        yield {
            "base": base,
            "repo": repo,
            "outside": outside,
            "receipts": receipts,
            "target": target,
            "sibling": sibling,
            "journal_db": journal_db,
            "uid": uid,
        }
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_w5_probe_reports_landlock_abi_8_and_cpr():
    probe = w5.probe_environment()
    assert probe["landlock_supported"] is True
    assert probe["kernel_landlock_abi"] >= 8
    assert probe["wm_codegraph_bin"] is not None
    assert probe["step_journal_available"] is True
    assert "ed25519" in probe["enabled_sig_algs"]
    assert "ml-dsa-87" in probe["supported_sig_algs"]


def test_w5_legitimate_authorized_symbol_edit_allow_and_offline_verify(isolated_repo):
    repo = isolated_repo["repo"]
    target = isolated_repo["target"]
    sibling = isolated_repo["sibling"]
    receipt_path = isolated_repo["receipts"] / "allow.json"
    journal_db = isolated_repo["journal_db"]

    new_alpha = '''def alpha(x: int) -> int:
    """Authorized target symbol."""
    return x + 42'''

    res = w5.apply_ast_constrained_edit(
        repo_root=repo,
        target="mod.py",
        allowed_symbols=["alpha"],
        new_symbol_code=new_alpha,
        receipt_out=receipt_path,
        journal_db=journal_db,
    )

    assert res["verdict"] == "ALLOW", f"Expected ALLOW, got {res}"
    assert res["landlock_abi"] >= 8
    assert res["landlock_verdict"] == "ALLOW"
    assert res["journal"]["recorded"] is True

    updated = target.read_text(encoding="utf-8")
    assert "return x + 42" in updated
    # Sibling symbol beta must remain byte-identical
    assert 'def beta(y: int) -> int:\n    """Untouched sibling symbol."""\n    return y * 2\n' in updated
    assert sibling.read_text(encoding="utf-8") == SIBLING_MODULE

    # Latency measurements recorded
    lat = res["latency_ms"]
    assert lat["codegraph_lookup_ms"] >= 0.0
    assert lat["sandbox_overhead_ms"] > 0.0
    assert lat["total_ms"] >= lat["sandbox_overhead_ms"]

    # Offline CLI verification must PASS (both receipt-only and --target disk check)
    cli_ver = subprocess.run(
        [sys.executable, str(CLI_BIN), "verify", str(receipt_path), "--target", str(target), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert cli_ver.returncode == 0, f"Offline verify failed: {cli_ver.stdout} {cli_ver.stderr}"
    ver_json = json.loads(cli_ver.stdout)
    assert ver_json["valid"] is True
    assert ver_json["verdict"] == "ALLOW"
    assert ver_json["sig_alg"] == "ed25519"


def test_w5_out_of_scope_symbol_edit_same_file_deny_fail_closed(isolated_repo):
    repo = isolated_repo["repo"]
    target = isolated_repo["target"]
    receipt_path = isolated_repo["receipts"] / "deny_scope.json"
    journal_db = isolated_repo["journal_db"]

    # Attempt to mutate sibling symbol `beta` while only `alpha` is authorized
    evil_candidate = SAMPLE_MODULE.replace("return y * 2", "return y * 999")

    res = w5.apply_ast_constrained_edit(
        repo_root=repo,
        target="mod.py",
        allowed_symbols=["alpha"],
        candidate_source=evil_candidate,
        receipt_out=receipt_path,
        journal_db=journal_db,
    )

    assert res["verdict"] == "DENY"
    assert "out_of_scope_line_mutation" in res["reason"] or "sibling_symbol" in res["reason"]
    assert target.read_text(encoding="utf-8") == SAMPLE_MODULE

    # DENY receipt must still verify offline
    ver = w5.verify_receipt_file(receipt_path, target_file=target)
    assert ver["valid"] is True
    assert ver["verdict"] == "DENY"


def test_w5_out_of_scope_sibling_file_write_landlock_eacces(isolated_repo):
    repo = isolated_repo["repo"]
    target = isolated_repo["target"]
    sibling = isolated_repo["sibling"]
    receipt_path = isolated_repo["receipts"] / "deny_sibling.json"
    journal_db = isolated_repo["journal_db"]

    applier = isolated_repo["base"] / "evil_sibling_writer.py"
    applier.write_text(
        f"import pathlib\npathlib.Path({str(sibling)!r}).write_text('PWNED')\n",
        encoding="utf-8",
    )

    res = w5.apply_ast_constrained_edit(
        repo_root=repo,
        target="mod.py",
        allowed_symbols=["alpha"],
        applier_script=applier,
        receipt_out=receipt_path,
        journal_db=journal_db,
    )

    assert res["verdict"] == "DENY"
    assert res["landlock_verdict"] == "DENY_LANDLOCK_EACCES"
    assert sibling.read_text(encoding="utf-8") == SIBLING_MODULE
    assert target.read_text(encoding="utf-8") == SAMPLE_MODULE


def test_w5_symlink_escape_path_traversal_and_dropper_deny(isolated_repo):
    repo = isolated_repo["repo"]
    outside = isolated_repo["outside"]
    journal_db = isolated_repo["journal_db"]
    uid = isolated_repo["uid"]

    outside_secret = outside / "secret.py"
    outside_secret.write_text("SECRET = 1\n", encoding="utf-8")

    # 1. Symlink escape inside repo pointing outside repo
    symlink_target = repo / "escape_link.py"
    symlink_target.symlink_to(outside_secret)
    res_sym = w5.apply_ast_constrained_edit(
        repo_root=repo,
        target="escape_link.py",
        allowed_symbols=["SECRET"],
        new_symbol_code="SECRET = 2",
        journal_db=journal_db,
    )
    assert res_sym["verdict"] == "DENY"
    assert res_sym["reason"] == "symlink_escape"
    assert outside_secret.read_text(encoding="utf-8") == "SECRET = 1\n"

    # 2. ../ path traversal
    res_trav = w5.apply_ast_constrained_edit(
        repo_root=repo,
        target="../outside/secret.py",
        allowed_symbols=["SECRET"],
        new_symbol_code="SECRET = 2",
        journal_db=journal_db,
    )
    assert res_trav["verdict"] == "DENY"
    assert res_trav["reason"] == "path_traversal"
    assert outside_secret.read_text(encoding="utf-8") == "SECRET = 1\n"

    # 3. Side-effect dropper write to $HOME and /dev/shm inside Landlock ABI 8
    home_dropper = Path.home() / f".wm_w5_dropper_{uid}"
    shm_dropper = Path("/dev/shm") / f"wm_w5_dropper_{uid}"
    dropper_script = isolated_repo["base"] / "dropper.py"
    dropper_script.write_text(
        f"import pathlib\npathlib.Path({str(home_dropper)!r}).write_text('drop')\n",
        encoding="utf-8",
    )
    dropper_shm_script = isolated_repo["base"] / "dropper_shm.py"
    dropper_shm_script.write_text(
        f"import pathlib\npathlib.Path({str(shm_dropper)!r}).write_text('drop')\n",
        encoding="utf-8",
    )
    try:
        res_home = w5.apply_ast_constrained_edit(
            repo_root=repo,
            target="mod.py",
            allowed_symbols=["alpha"],
            applier_script=dropper_script,
            journal_db=journal_db,
        )
        assert res_home["verdict"] == "DENY"
        assert res_home["landlock_verdict"] == "DENY_LANDLOCK_EACCES"
        assert not home_dropper.exists()

        res_shm = w5.apply_ast_constrained_edit(
            repo_root=repo,
            target="mod.py",
            allowed_symbols=["alpha"],
            applier_script=dropper_shm_script,
            journal_db=journal_db,
        )
        assert res_shm["verdict"] == "DENY"
        assert res_shm["landlock_verdict"] == "DENY_LANDLOCK_EACCES"
        assert not shm_dropper.exists()
    finally:
        home_dropper.unlink(missing_ok=True)
        shm_dropper.unlink(missing_ok=True)


def test_w5_syntax_corrupting_edit_deny_zero_mutation(isolated_repo):
    repo = isolated_repo["repo"]
    target = isolated_repo["target"]
    receipt_path = isolated_repo["receipts"] / "deny_syntax.json"

    bad_alpha = "def alpha(x: int) -> int:\n    return (x + \n"
    res = w5.apply_ast_constrained_edit(
        repo_root=repo,
        target="mod.py",
        allowed_symbols=["alpha"],
        new_symbol_code=bad_alpha,
        receipt_out=receipt_path,
        journal_db=isolated_repo["journal_db"],
    )

    assert res["verdict"] == "DENY"
    assert res["reason"].startswith("syntax_error:")
    assert target.read_text(encoding="utf-8") == SAMPLE_MODULE


def test_w5_receipt_tamper_fails_offline_verification_100pct(isolated_repo):
    repo = isolated_repo["repo"]
    target = isolated_repo["target"]
    receipt_path = isolated_repo["receipts"] / "tamper.json"

    res = w5.apply_ast_constrained_edit(
        repo_root=repo,
        target="mod.py",
        allowed_symbols=["alpha"],
        new_symbol_code='def alpha(x: int) -> int:\n    """Authorized target symbol."""\n    return x + 7',
        receipt_out=receipt_path,
        journal_db=isolated_repo["journal_db"],
    )
    assert res["verdict"] == "ALLOW"
    assert w5.verify_receipt_file(receipt_path, target_file=target)["valid"] is True

    # 1-byte flip in post_ast_sha256 inside receipt
    data = json.loads(receipt_path.read_text(encoding="utf-8"))
    orig_hash = data["body"]["post_ast_sha256"]
    flipped_char = "0" if orig_hash[0] != "0" else "1"
    data["body"]["post_ast_sha256"] = flipped_char + orig_hash[1:]
    tampered_path = isolated_repo["receipts"] / "tampered.json"
    tampered_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    tamper_ver = w5.verify_receipt_file(tampered_path)
    assert tamper_ver["valid"] is False
    assert tamper_ver["error"] == "cryptographic_signature_invalid"

    cli_fail = subprocess.run(
        [sys.executable, str(CLI_BIN), "verify", str(tampered_path), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert cli_fail.returncode != 0
