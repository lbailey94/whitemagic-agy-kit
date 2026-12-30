#!/usr/bin/env python3
"""Unit + integration tests for Fleet Autonomy v2 Wave V2-B:
  1. Unlanded-work guard in `wm-waterfall pour` (<50ms, <=250B UNLANDED_WORK in Pool Delta & JSON)
     - dirty tracked files, untracked non-ignored files, ignored files excluded
     - volatile /tmp/*-wt worktrees (both git worktree list and /tmp/*-wt scan)
     - clean git repo & non-git repo zero-cost no-op
     - <=250B hard cap even with many/long filenames
     - dedup bypass when repo transitions from clean to dirty
  2. Curated verified `fleet_discoveries` projection (<=600B):
     - pure read-only SQLite against ide_chat.db
     - fail-quiet when DB or table is missing
     - filters status='tentative' and expired rows (expires_at and ttl_h)
     - caps at top 6 active verified discoveries and <=600B in `wm-waterfall pulse` JSON
     - compact <=4-line, <=600B block in `session_start_brief.py` (zero output when empty)

Strictly isolated via tmp_path and env overrides; never mutates live state.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest

KIT = Path(__file__).resolve().parents[1]
WATERFALL_BIN = KIT / "bin" / "wm-waterfall"
SESSION_START_HOOK = KIT / "plugin" / "hooks" / "session_start_brief.py"

wf = SourceFileLoader("wm_waterfall_autonomy_v2_test", str(WATERFALL_BIN)).load_module()


def _mk_env(tmp_path: Path, *, db_path: Path | None = None, wt_root: Path | None = None) -> tuple[Path, dict[str, str]]:
    wf_dir = tmp_path / "waterfall"
    wf_dir.mkdir(parents=True, exist_ok=True)
    empty_wt = wt_root if wt_root is not None else (tmp_path / "empty_wt")
    empty_wt.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "WM_WATERFALL_DIR": str(wf_dir),
        "WM_WATERFALL_ROOT": str(wf_dir),
        "WM_WATERFALL_POLICY_FILE": str(wf_dir / "track_policy.json"),
        "WM_BRAIN_DIR": str(tmp_path / "brain"),
        "WM_AMBITION_MATRIX": str(tmp_path / "AMBITION_MATRIX.md"),
        "WM_GANYING_DISABLE": "1",
        "WM_TMP_WORKTREE_ROOT": str(empty_wt),
        "WM_SANGHA_DB": str(db_path if db_path is not None else (tmp_path / "missing_ide_chat.db")),
        "WM_SESSION_START_SKIP_CITTA": "1",
        "WM_MCP_CONFIG_PATH": str(tmp_path / "missing_mcp_config.json"),
    }
    return wf_dir, env


def _iso_wf(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, db_path: Path | None = None, wt_root: Path | None = None) -> Path:
    wf_dir, _ = _mk_env(tmp_path, db_path=db_path, wt_root=wt_root)
    monkeypatch.setattr(wf, "WF_ROOT", wf_dir)
    monkeypatch.setattr(wf, "BRAIN_DIR", tmp_path / "brain")
    monkeypatch.setattr(wf, "AMBITION_MATRIX_PATH", tmp_path / "AMBITION_MATRIX.md")
    monkeypatch.setenv("WM_WATERFALL_POLICY_FILE", str(wf_dir / "track_policy.json"))
    monkeypatch.setenv("WM_GANYING_DISABLE", "1")
    monkeypatch.setenv("WM_TMP_WORKTREE_ROOT", str(wt_root if wt_root is not None else (tmp_path / "empty_wt")))
    monkeypatch.setenv("WM_SANGHA_DB", str(db_path if db_path is not None else (tmp_path / "missing_ide_chat.db")))
    return wf_dir


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True, capture_output=True)
    (repo / ".gitignore").write_text("*.log\n", encoding="utf-8")
    (repo / "tracked.py").write_text("print('v1')\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore", "tracked.py"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)


def _create_discoveries_db(db_path: Path, rows: list[dict]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path))
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS fleet_discoveries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key TEXT NOT NULL,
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
    for r in rows:
        con.execute(
            """
            INSERT INTO fleet_discoveries
                (key, fact, domain, evidence, verified_by, status, ttl_h, created_at, updated_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                r["key"],
                r["fact"],
                r.get("domain", ""),
                r.get("evidence", ""),
                r.get("verified_by", ""),
                r.get("status", "tentative"),
                r.get("ttl_h", 24.0),
                r["created_at"],
                r.get("updated_at", r["created_at"]),
                r.get("expires_at", ""),
            ),
        )
    con.commit()
    con.close()


def _run_session_start(env: dict[str, str], payload: dict | None = None) -> dict:
    proc = subprocess.run(
        [sys.executable, "-S", "-B", str(SESSION_START_HOOK)],
        input=json.dumps(payload or {"conversationId": "v2b-test-conv"}),
        capture_output=True,
        text=True,
        env=env,
        timeout=5,
        check=True,
    )
    return json.loads(proc.stdout)


def test_unlanded_work_clean_dirty_untracked_and_ignored(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _iso_wf(monkeypatch, tmp_path)
    repo = tmp_path / "repo_alpha"
    _init_git_repo(repo)

    # 1. Clean repo -> no UNLANDED_WORK
    r_clean = wf.do_pour(
        track="v2b_clean",
        conv_prefix="conv_clean",
        pins=["immutable:LANE=v2b"],
        cwd=str(repo),
        save_gen3=False,
        include_siblings=False,
        stale_pin_check=False,
        synthetic_raw_md="clean state",
        synthetic_src_tokens=400,
    )
    assert r_clean["unlanded_work"] is None
    crystal_clean = Path(r_clean["crystal_path"]).read_text(encoding="utf-8")
    assert "UNLANDED_WORK" not in crystal_clean

    # 2. Dirty tracked file -> stamped into Pool Delta & JSON, dedup bypassed!
    (repo / "tracked.py").write_text("print('v2')\n", encoding="utf-8")
    r_dirty = wf.do_pour(
        track="v2b_clean",
        conv_prefix="conv_clean",
        pins=["immutable:LANE=v2b"],
        cwd=str(repo),
        save_gen3=False,
        include_siblings=False,
        stale_pin_check=False,
        synthetic_raw_md="dirty state",
        synthetic_src_tokens=400,
    )
    assert not r_dirty.get("dedup_reused")
    assert r_dirty["unlanded_work"]
    assert "dirty=1" in r_dirty["unlanded_work"]
    assert len(r_dirty["unlanded_work"].encode("utf-8")) <= 250
    crystal_dirty = Path(r_dirty["crystal_path"]).read_text(encoding="utf-8")
    uw_lines = [ln for ln in crystal_dirty.splitlines() if "UNLANDED_WORK:" in ln]
    assert len(uw_lines) == 1
    assert len(uw_lines[0].encode("utf-8")) <= 250
    assert r_dirty["epoch_spine_unchanged"] is True

    # 3. Commit tracked change, add ignored .log (ignored) + 1 untracked .py -> only untracked=1 flagged
    subprocess.run(["git", "add", "tracked.py"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "v2"], cwd=str(repo), check=True, capture_output=True)
    (repo / "debug.log").write_text("ignored\n", encoding="utf-8")
    (repo / "untracked_mod.py").write_text("x = 1\n", encoding="utf-8")

    r_untracked = wf.do_pour(
        track="v2b_clean",
        conv_prefix="conv_clean",
        pins=["immutable:LANE=v2b"],
        cwd=str(repo),
        save_gen3=False,
        include_siblings=False,
        stale_pin_check=False,
        synthetic_raw_md="untracked state",
        synthetic_src_tokens=400,
        force=True,
    )
    assert r_untracked["unlanded_work"]
    assert "untracked=1" in r_untracked["unlanded_work"]
    assert "dirty=" not in r_untracked["unlanded_work"]
    assert "debug.log" not in r_untracked["unlanded_work"]


def test_unlanded_work_tmp_worktree_and_250b_cap(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    wt_root = tmp_path / "wt_scan"
    wt_root.mkdir(parents=True, exist_ok=True)
    _iso_wf(monkeypatch, tmp_path, wt_root=wt_root)
    repo = tmp_path / "repo_wt"
    _init_git_repo(repo)

    # Create a real git worktree under /tmp (pytest tmp_path is in /tmp) AND a volatile *-wt dir in wt_root
    wt_path = tmp_path / "citadel-wave2-wt"
    subprocess.run(
        ["git", "worktree", "add", str(wt_path), "-b", "wt-test"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )
    (wt_root / "extra-agent-wt").mkdir()

    # Also add many dirty/untracked files with long names to stress the 250B cap
    for i in range(15):
        (repo / f"very_long_untracked_module_name_number_{i:02d}_payload.py").write_text("pass\n", encoding="utf-8")

    t0 = time.perf_counter()
    uw = wf._check_unlanded_work(str(repo))
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 50.0, f"_check_unlanded_work took {elapsed_ms:.1f}ms (>=50ms)"
    assert uw is not None
    assert "untracked=15" in uw
    assert "tmp_wt=" in uw
    assert len(uw.encode("utf-8")) <= 250

    res = wf.do_pour(
        track="v2b_wt",
        conv_prefix="conv_wt",
        pins=["immutable:LANE=v2b"],
        cwd=str(repo),
        save_gen3=False,
        include_siblings=False,
        stale_pin_check=False,
        synthetic_raw_md="wt state",
        synthetic_src_tokens=400,
    )
    assert res["unlanded_work"] is not None
    assert len(res["unlanded_work"].encode("utf-8")) <= 250
    crystal_txt = Path(res["crystal_path"]).read_text(encoding="utf-8")
    uw_lines = [ln for ln in crystal_txt.splitlines() if "UNLANDED_WORK:" in ln]
    assert len(uw_lines) == 1
    assert len(uw_lines[0].encode("utf-8")) <= 250


def test_unlanded_work_non_git_zero_cost_no_op(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _iso_wf(monkeypatch, tmp_path)
    nongit = tmp_path / "plain_dir"
    nongit.mkdir()
    (nongit / "notes.txt").write_text("hello\n", encoding="utf-8")

    t0 = time.perf_counter()
    uw = wf._check_unlanded_work(str(nongit))
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert uw is None
    assert elapsed_ms < 10.0

    res = wf.do_pour(
        track="v2b_nongit",
        conv_prefix="conv_ng",
        pins=["immutable:LANE=v2b"],
        cwd=str(nongit),
        save_gen3=False,
        include_siblings=False,
        stale_pin_check=False,
        synthetic_raw_md="nongit state",
        synthetic_src_tokens=300,
    )
    assert res["unlanded_work"] is None
    assert "UNLANDED_WORK" not in Path(res["crystal_path"]).read_text(encoding="utf-8")


def test_fleet_discoveries_missing_db_and_missing_table_fail_quiet(tmp_path: Path) -> None:
    db_path = tmp_path / "state" / "sangha" / "ide_chat.db"
    wf_dir, env = _mk_env(tmp_path, db_path=db_path)
    env.update(
        {
            "WM_PREFLIGHT_PATH": str(tmp_path / "missing_preflight.md"),
            "WM_SIM_LEDGER": str(tmp_path / "missing_sim.jsonl"),
            "WM_DREAM_DIGEST": str(tmp_path / "missing_dream.md"),
            "WM_LOCAL_TELEMETRY_OFF": "1",
            "WM_SESSION_START_SKIP_WATERFALL": "1",
        }
    )

    # 1. Missing DB -> pulse has fleet_discoveries=[] and SessionStart returns {}
    p_missing = subprocess.run(
        [sys.executable, "-S", str(WATERFALL_BIN), "pulse", "--track", "v2b_disc"],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
        check=True,
    )
    pulse_missing = json.loads(p_missing.stdout)
    assert pulse_missing["fleet_discoveries"] == []
    assert _run_session_start(env) == {}

    # 2. DB exists without fleet_discoveries table -> fail-quiet empty
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path))
    con.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, body TEXT)")
    con.commit()
    con.close()

    p_notbl = subprocess.run(
        [sys.executable, "-S", str(WATERFALL_BIN), "pulse", "--track", "v2b_disc"],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
        check=True,
    )
    pulse_notbl = json.loads(p_notbl.stdout)
    assert pulse_notbl["fleet_discoveries"] == []
    assert _run_session_start(env) == {}


def test_fleet_discoveries_verified_filtering_cap6_and_600b_projection(tmp_path: Path) -> None:
    db_path = tmp_path / "state" / "sangha" / "ide_chat.db"
    now = datetime.now(timezone.utc)
    iso = lambda dt: dt.isoformat(timespec="seconds").replace("+00:00", "Z")

    rows = [
        # Tentative: must be excluded
        {
            "key": "tentative_secret",
            "fact": "unverified guess that should never project",
            "domain": "security",
            "status": "tentative",
            "created_at": iso(now - timedelta(minutes=1)),
            "expires_at": iso(now + timedelta(hours=12)),
        },
        # Expired via expires_at: must be excluded
        {
            "key": "expired_iso",
            "fact": "old expired discovery by expires_at",
            "domain": "ops",
            "status": "verified",
            "created_at": iso(now - timedelta(hours=5)),
            "expires_at": iso(now - timedelta(minutes=2)),
        },
        # Expired via ttl_h: must be excluded
        {
            "key": "expired_ttl",
            "fact": "old expired discovery by ttl_h",
            "domain": "ops",
            "status": "verified",
            "ttl_h": 1.0,
            "created_at": iso(now - timedelta(hours=3)),
            "expires_at": "",
        },
    ]
    # Add 8 active verified rows (newest 6 should be selected, capped <=600B)
    for idx in range(1, 9):
        rows.append(
            {
                "key": f"disc_{idx}",
                "fact": f"Verified discovery fact number {idx} with detailed engineering context for fleet coordination",
                "domain": "infra",
                "evidence": f"sha:{idx:04x}",
                "verified_by": "fresh-verifier",
                "status": "verified",
                "ttl_h": 24.0,
                "created_at": iso(now - timedelta(minutes=20 - idx)),
                "expires_at": iso(now + timedelta(hours=12)),
            }
        )
    _create_discoveries_db(db_path, rows)

    _, env = _mk_env(tmp_path, db_path=db_path)
    env.update(
        {
            "WM_PREFLIGHT_PATH": str(tmp_path / "missing_preflight.md"),
            "WM_SIM_LEDGER": str(tmp_path / "missing_sim.jsonl"),
            "WM_DREAM_DIGEST": str(tmp_path / "missing_dream.md"),
            "WM_LOCAL_TELEMETRY_OFF": "1",
            "WM_SESSION_START_SKIP_WATERFALL": "1",
        }
    )

    # 1. wm-waterfall pulse projection
    p_res = subprocess.run(
        [sys.executable, "-S", str(WATERFALL_BIN), "pulse", "--track", "v2b_disc"],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
        check=True,
    )
    pulse = json.loads(p_res.stdout)
    discs = pulse["fleet_discoveries"]
    assert 1 <= len(discs) <= 6
    encoded = json.dumps(discs, ensure_ascii=False).encode("utf-8")
    assert len(encoded) <= 600
    keys = {d["key"] for d in discs}
    assert "tentative_secret" not in keys
    assert "expired_iso" not in keys
    assert "expired_ttl" not in keys
    assert "disc_8" in keys
    assert "disc_1" not in keys and "disc_2" not in keys

    # 2. session_start_brief.py projection (<=4 lines, <=600B block)
    ss_out = _run_session_start(env)
    msg = ss_out["injectSteps"][0]["systemMessage"]["systemMessage"]
    lines = msg.splitlines()
    assert 2 <= len(lines) <= 4
    assert lines[0].startswith("[Fleet Discoveries]")
    assert len(msg.encode("utf-8")) <= 600
    assert "tentative_secret" not in msg
    assert "expired_iso" not in msg
    assert "expired_ttl" not in msg
    assert "disc_8" in msg


def test_fleet_discoveries_empty_or_only_tentative_zero_output(tmp_path: Path) -> None:
    db_path = tmp_path / "state" / "sangha" / "ide_chat.db"
    now = datetime.now(timezone.utc)
    iso = lambda dt: dt.isoformat(timespec="seconds").replace("+00:00", "Z")
    _create_discoveries_db(
        db_path,
        [
            {
                "key": "only_tentative",
                "fact": "should not appear",
                "status": "tentative",
                "created_at": iso(now),
                "expires_at": iso(now + timedelta(hours=4)),
            }
        ],
    )
    _, env = _mk_env(tmp_path, db_path=db_path)
    env.update(
        {
            "WM_PREFLIGHT_PATH": str(tmp_path / "missing_preflight.md"),
            "WM_SIM_LEDGER": str(tmp_path / "missing_sim.jsonl"),
            "WM_DREAM_DIGEST": str(tmp_path / "missing_dream.md"),
            "WM_LOCAL_TELEMETRY_OFF": "1",
            "WM_SESSION_START_SKIP_WATERFALL": "1",
        }
    )
    p_res = subprocess.run(
        [sys.executable, "-S", str(WATERFALL_BIN), "pulse", "--track", "v2b_empty"],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
        check=True,
    )
    assert json.loads(p_res.stdout)["fleet_discoveries"] == []
    assert _run_session_start(env) == {}
