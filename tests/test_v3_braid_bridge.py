#!/usr/bin/env python3
"""Fleet Evolution v3 Slice V3-A: wm-fleet -> Sangha ide_chat.db braid bridge tests."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

KIT = Path(__file__).resolve().parents[1]
WM_FLEET_BIN = KIT / "tools" / "wm-fleet" / "target" / "release" / "wm-fleet"


def _ensure_release_bin() -> Path:
    if not WM_FLEET_BIN.is_file():
        pytest.skip(f"Release binary missing: {WM_FLEET_BIN}")
    return WM_FLEET_BIN


def _isolated_env(root: Path, db_path: Path | None = None, *, use_wm_env: bool = False) -> dict[str, str]:
    home = root / "home"
    cache_dir = home / ".cache" / "wm-handoff"
    share_dir = home / ".local" / "share" / "whitemagic"
    cache_dir.mkdir(parents=True, exist_ok=True)
    share_dir.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    for key in (
        "WM_CONVERSATION_ID",
        "AGY_CONVERSATION_ID",
        "WM_FLEET_BEACONS",
        "WM_HANDOFF_CACHE_DIR",
        "WM_FLEET_LEDGER",
        "WM_SIM_LEDGER",
        "WM_AGY_TELEMETRY",
        "SANGHA_IDE_DB",
        "WM_IDE_CHAT_DB",
        "WM_EDICT_ID",
    ):
        env.pop(key, None)

    env["HOME"] = str(home)
    env["WM_HANDOFF_CACHE_DIR"] = str(cache_dir)
    env["WM_FLEET_BEACONS"] = str(share_dir / "fleet_beacons.jsonl")
    env["WM_FLEET_LEDGER"] = str(share_dir / "fleet_ledger.jsonl")
    env["WM_SIM_LEDGER"] = str(share_dir / "sim_ledger.jsonl")
    env["WM_AGY_TELEMETRY"] = str(share_dir / "agy_telemetry.jsonl")
    if db_path is not None:
        env["WM_IDE_CHAT_DB" if use_wm_env else "SANGHA_IDE_DB"] = str(db_path)
    return env


def _init_braid_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path))
    con.execute(
        """
        CREATE TABLE subscription_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trigger_expr TEXT NOT NULL,
            detail TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            consumed INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    con.execute(
        """
        CREATE TABLE fleet_discoveries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key TEXT NOT NULL UNIQUE,
            fact TEXT NOT NULL,
            domain TEXT NOT NULL DEFAULT '',
            evidence TEXT NOT NULL DEFAULT '',
            verified_by TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'tentative',
            ttl_h REAL DEFAULT 24.0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            expires_at TEXT DEFAULT ''
        )
        """
    )
    con.commit()
    con.close()


def _read_braid_rows(db_path: Path) -> tuple[list[tuple], list[tuple]]:
    con = sqlite3.connect(str(db_path))
    events = con.execute(
        "SELECT trigger_expr, detail, created_at, consumed FROM subscription_events ORDER BY id"
    ).fetchall()
    discoveries = con.execute(
        "SELECT key, fact, domain, evidence, verified_by, status, created_at, updated_at, expires_at "
        "FROM fleet_discoveries ORDER BY id"
    ).fetchall()
    con.close()
    return events, discoveries


def _init_git_repo(repo: Path, files: dict[str, str]) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        fp = repo / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    git_env = os.environ.copy()
    git_env["GIT_AUTHOR_NAME"] = "Test"
    git_env["GIT_AUTHOR_EMAIL"] = "test@example.com"
    git_env["GIT_COMMITTER_NAME"] = "Test"
    git_env["GIT_COMMITTER_EMAIL"] = "test@example.com"
    subprocess.run(["git", "init", "-q"], cwd=str(repo), env=git_env, check=True)
    subprocess.run(["git", "add", "."], cwd=str(repo), env=git_env, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), env=git_env, check=True)


def test_missing_db_is_fail_quiet_and_exits_zero(tmp_path: Path) -> None:
    fleet_bin = _ensure_release_bin()
    missing_db = tmp_path / "does_not_exist" / "ide_chat.db"
    env = _isolated_env(tmp_path, missing_db)

    proc = subprocess.run(
        [
            str(fleet_bin),
            "run",
            "--edict-id",
            "ed-missing-db",
            "--lane",
            "local:tier1-local:sh:echo ok",
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(tmp_path),
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert json.loads(proc.stdout)["ok"] is True
    assert not missing_db.exists()


def test_nonzero_verify_rc_and_dry_run_write_nothing(tmp_path: Path) -> None:
    fleet_bin = _ensure_release_bin()
    db_path = tmp_path / "ide_chat.db"
    _init_braid_db(db_path)
    env = _isolated_env(tmp_path, db_path)

    repo = tmp_path / "repo"
    _init_git_repo(repo, {"val.txt": "bad\n"})

    # 1. Failing `run` writes nothing
    fail_run = subprocess.run(
        [
            str(fleet_bin),
            "run",
            "--edict-id",
            "ed-fail-run",
            "--lane",
            "fail:tier1-local:sh:exit 7",
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(repo),
        timeout=20,
        check=False,
    )
    assert fail_run.returncode == 1

    # 2. Failing `immortal` verify writes nothing
    fail_imm = subprocess.run(
        [
            str(fleet_bin),
            "immortal",
            "--repo",
            str(repo),
            "--task",
            "Keep broken",
            "--verify-cmd",
            "grep -q good val.txt",
            "--escalate",
            "tier1-local",
            "--max-attempts",
            "1",
            "--runner-cmd",
            "echo still_bad > val.txt",
            "--edict-id",
            "ed-fail-immortal",
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
        check=False,
    )
    assert fail_imm.returncode == 1

    # 3. Failing `duel` verify writes nothing
    fail_duel = subprocess.run(
        [
            str(fleet_bin),
            "duel",
            "--repo",
            str(repo),
            "--task",
            "Keep broken",
            "--verify-cmd",
            "grep -q good val.txt",
            "--clones",
            "tier1-local",
            "--runner-cmd",
            "echo still_bad > val.txt",
            "--edict-id",
            "ed-fail-duel",
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
        check=False,
    )
    assert fail_duel.returncode == 1

    # 4. --dry-run on run, immortal, and duel writes nothing
    for extra_args in (
        ["run", "--edict-id", "ed-dry-run", "--lane", "ok:tier1-local:sh:echo ok", "--dry-run", "--json"],
        [
            "immortal",
            "--repo",
            str(repo),
            "--task",
            "Dry run",
            "--verify-cmd",
            "true",
            "--edict-id",
            "ed-dry-immortal",
            "--dry-run",
            "--json",
        ],
        [
            "duel",
            "--repo",
            str(repo),
            "--task",
            "Dry run",
            "--verify-cmd",
            "true",
            "--edict-id",
            "ed-dry-duel",
            "--dry-run",
            "--json",
        ],
    ):
        dry = subprocess.run(
            [str(fleet_bin), *extra_args],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(repo),
            timeout=20,
            check=False,
        )
        assert dry.returncode == 0, dry.stderr or dry.stdout

    events, discoveries = _read_braid_rows(db_path)
    assert events == []
    assert discoveries == []


def test_verified_completions_write_events_and_discoveries_across_modes(tmp_path: Path) -> None:
    fleet_bin = _ensure_release_bin()
    db_path = tmp_path / "ide_chat.db"
    _init_braid_db(db_path)

    repo = tmp_path / "repo"
    _init_git_repo(repo, {"val.txt": "bad\n"})

    # 1. `run` with --edict-id and SANGHA_IDE_DB
    env_sangha = _isolated_env(tmp_path, db_path, use_wm_env=False)
    r_proc = subprocess.run(
        [
            str(fleet_bin),
            "run",
            "--edict-id",
            "ed-run-01",
            "--lane",
            "check:tier1-local:sh:echo verified",
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env_sangha,
        cwd=str(repo),
        timeout=20,
        check=False,
    )
    assert r_proc.returncode == 0, r_proc.stderr or r_proc.stdout

    # 2. `immortal` with WM_EDICT_ID env fallback and WM_IDE_CHAT_DB fallback
    env_wm = _isolated_env(tmp_path, db_path, use_wm_env=True)
    env_wm["WM_EDICT_ID"] = "ed-imm-02"
    i_proc = subprocess.run(
        [
            str(fleet_bin),
            "immortal",
            "--repo",
            str(repo),
            "--task",
            "Fix val.txt",
            "--verify-cmd",
            "grep -q fixed val.txt",
            "--escalate",
            "tier1-local",
            "--max-attempts",
            "1",
            "--runner-cmd",
            "echo fixed > val.txt",
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env_wm,
        timeout=20,
        check=False,
    )
    assert i_proc.returncode == 0, i_proc.stderr or i_proc.stdout
    imm_sha = json.loads(i_proc.stdout)["diff_sha256"]
    assert len(imm_sha) == 64

    # 3. `duel` with --edict-id
    d_proc = subprocess.run(
        [
            str(fleet_bin),
            "duel",
            "--repo",
            str(repo),
            "--task",
            "Fix val.txt in duel",
            "--verify-cmd",
            "grep -q fixed val.txt",
            "--clones",
            "tier1-local",
            "--runner-cmd",
            "echo fixed > val.txt",
            "--edict-id",
            "ed-duel-03",
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env_sangha,
        timeout=20,
        check=False,
    )
    assert d_proc.returncode == 0, d_proc.stderr or d_proc.stdout
    duel_sha = json.loads(d_proc.stdout)["winner"]["diff_sha256"]
    assert len(duel_sha) == 64

    # 4. `army` enqueue + tick propagates edict_id end-to-end
    army_state = tmp_path / "army_state"
    env_army = dict(env_sangha)
    env_army["PATH"] = f"{fleet_bin.parent}:{env_army.get('PATH', '')}"
    enq = subprocess.run(
        [
            str(fleet_bin),
            "army",
            "enqueue",
            "--id",
            "ed-army-04",
            "--title",
            "Army braid bridge",
            "--task",
            "Fix val.txt via army",
            "--verify-cmd",
            "grep -q fixed val.txt",
            "--repo",
            str(repo),
            "--mode",
            "immortal",
            "--escalate",
            "tier1-local",
            "--runner-cmd",
            "echo fixed > val.txt",
            "--no-confined",
            "--state-dir",
            str(army_state),
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env_army,
        timeout=20,
        check=False,
    )
    assert enq.returncode == 0, enq.stderr or enq.stdout
    tick = subprocess.run(
        [
            str(fleet_bin),
            "army",
            "tick",
            "--state-dir",
            str(army_state),
            "--no-sangha",
            "--no-sim",
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env_army,
        timeout=30,
        check=False,
    )
    assert tick.returncode == 0, tick.stderr or tick.stdout
    assert json.loads(tick.stdout)["action"] == "done"

    events, discoveries = _read_braid_rows(db_path)
    triggers = [row[0] for row in events]
    assert triggers == [
        "edict:done:ed-run-01",
        "edict:done:ed-imm-02",
        "edict:done:ed-duel-03",
        "edict:done:ed-army-04",
    ]
    for trigger, detail, created_at, consumed in events:
        assert consumed == 0
        assert created_at.endswith("Z")
        assert "verify_rc=0" in detail
        assert "diff_sha=" in detail

    by_key = {row[0]: row for row in discoveries}
    assert set(by_key.keys()) == {
        "edict:ed-run-01",
        "edict:ed-imm-02",
        "edict:ed-duel-03",
        "edict:ed-army-04",
    }

    expected_meta = {
        "edict:ed-run-01": ("wm-fleet:run:tier1-local", ""),
        "edict:ed-imm-02": ("wm-fleet:immortal:tier1-local", imm_sha),
        "edict:ed-duel-03": ("wm-fleet:duel:tier1-local", duel_sha),
        "edict:ed-army-04": ("wm-fleet:immortal:tier1-local", imm_sha),
    }
    for key, (expected_verifier, expected_sha) in expected_meta.items():
        _, fact, domain, evidence, verified_by, status, _, updated_at, expires_at = by_key[key]
        assert domain == "fleet"
        assert status == "verified"
        assert verified_by == expected_verifier
        assert key.removeprefix("edict:") in fact
        assert f"verify_rc=0 diff_sha={expected_sha}" in evidence
        upd_dt = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
        exp_dt = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        delta_h = (exp_dt - upd_dt).total_seconds() / 3600.0
        assert 47.9 <= delta_h <= 48.1
