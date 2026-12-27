#!/usr/bin/env python3
"""Tests for C-070 Lane 2: write_file spills, shadow crystal noise, Kekkai test isolation, and wm-coord-digest."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

KIT = Path(__file__).resolve().parent.parent


def _load_mod(path: Path, name: str):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_large_write_guard_caps_and_script_hint(monkeypatch) -> None:
    monkeypatch.delenv("WM_MAX_WRITE_BYTES", raising=False)
    monkeypatch.delenv("WM_ALLOW_LARGE_WRITE", raising=False)
    guard = _load_mod(KIT / "plugin" / "hooks" / "pre_tool_guard.py", "pre_tool_guard_c070")

    # Code/config files stay capped at 25 KB (25,600 B)
    res_code_ok = guard.check_large_write_guard(
        "write_file",
        {"Path": "/tmp/app.py", "Content": "x" * 25_000},
    )
    assert res_code_ok is None

    res_code_over = guard.check_large_write_guard(
        "write_file",
        {"Path": "/tmp/app.py", "Content": "x" * 26_000},
    )
    assert res_code_over is not None
    assert res_code_over["decision"] == "force_ask"
    assert "Script-first fix:" in res_code_over["reason"]
    assert ">25 KB cap" in res_code_over["reason"]

    # Reversible .md/.json drafts in SharedWorkspace/drafts/ & antigravity/brain/*/scratch/ allow up to 64 KB
    for draft_path in (
        "/home/lucas/SharedWorkspace/drafts/c070/REPORT.md",
        "/home/lucas/.gemini/antigravity/brain/abc-123/scratch/notes.json",
    ):
        assert (
            guard.check_large_write_guard(
                "write_file",
                {"Path": draft_path, "Content": "y" * 50_000},
            )
            is None
        )
        over = guard.check_large_write_guard(
            "write_file",
            {"Path": draft_path, "Content": "y" * 66_000},
        )
        assert over is not None
        assert over["decision"] == "force_ask"
        assert ">64 KB cap" in over["reason"]
        assert "Script-first fix:" in over["reason"]

    # Non-.md/.json in drafts/ stays at 25 KB
    assert (
        guard.check_large_write_guard(
            "write_file",
            {"Path": "/home/lucas/SharedWorkspace/drafts/gen.py", "Content": "z" * 30_000},
        )
        is not None
    )


def test_shadow_crystal_filters_generic_created_completed_noise() -> None:
    dist = _load_mod(KIT / "bin" / "wm_distiller.py", "wm_distiller_c070")
    wf = _load_mod(KIT / "bin" / "wm-waterfall", "wm_waterfall_c070")

    md = dist.format_crystal_markdown(
        {
            "goal": "Ship C-070 fixes",
            "completed": [
                "[GENERIC] Created At: 2026-12-27T16:18:01-05:00 Completed At: 2026-12-27T16:18:02-05:00 OK",
                "Created At: 2026-12-27T16:18:05-05:00",
                "Implemented 64KB draft cap in pre_tool_guard.py",
            ],
            "next_actions": ["Run pytest"],
            "blockers": [],
        },
        track="c070_lane2",
        conv_id="conv-123",
    )
    assert "[GENERIC] Created At:" not in md
    assert "Completed At:" not in md
    assert "Implemented 64KB draft cap in pre_tool_guard.py" in md

    with tempfile.TemporaryDirectory() as tmp:
        tp = Path(tmp) / "transcript.jsonl"
        rows = [
            {"type": "GENERIC", "content": "Created At: 2026-12-27T16:18:01-05:00\nCompleted At: 2026-12-27T16:18:02-05:00\nOK"},
            {"type": "PLANNER_RESPONSE", "content": "Updated bin/wm-coord-digest and ran tests"},
        ]
        tp.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        steps = wf._extract_transcript_tail_steps(tp, max_steps=10)
        assert len(steps) == 1
        assert "Updated bin/wm-coord-digest" in steps[0]
        assert "Created At:" not in steps[0]


def test_kekkai_receipts_skip_live_file_for_test_fixtures(monkeypatch) -> None:
    guard = _load_mod(KIT / "plugin" / "hooks" / "pre_tool_guard.py", "pre_tool_guard_kekkai")
    with tempfile.TemporaryDirectory() as tmp:
        fake_home = Path(tmp)
        monkeypatch.setenv("HOME", str(fake_home))
        monkeypatch.delenv("WM_KEKKAI_RECEIPTS_PATH", raising=False)
        monkeypatch.delenv("WM_KEKKAI_RECEIPTS_OFF", raising=False)

        live_file = fake_home / ".local" / "share" / "whitemagic" / "kekkai_trinity_receipts.jsonl"

        # 1) evil-c2.example.org fixture -> must NOT write to live file
        monkeypatch.delenv("WM_TEST_MODE", raising=False)
        guard._append_kekkai_receipt("run_command", "force_ask", True, "citadel_ioc", "curl https://evil-c2.example.org/x", "evil-c2.example.org", 1.2)
        assert not live_file.exists()

        # 2) WM_TEST_MODE=1 -> must NOT write to live file
        monkeypatch.setenv("WM_TEST_MODE", "1")
        guard._append_kekkai_receipt("run_command", "deny", True, "rm_rf", "rm -rf /tmp/foo", "", 0.8)
        assert not live_file.exists()

        # 3) Explicit isolated WM_KEKKAI_RECEIPTS_PATH -> writes cleanly for test assertions
        iso_file = fake_home / "isolated_receipts.jsonl"
        monkeypatch.setenv("WM_KEKKAI_RECEIPTS_PATH", str(iso_file))
        guard._append_kekkai_receipt("run_command", "force_ask", True, "citadel_ioc", "curl https://evil-c2.example.org/x", "evil-c2.example.org", 1.2)
        assert iso_file.is_file()
        assert len(iso_file.read_text(encoding="utf-8").splitlines()) == 1


def test_wm_coord_digest_fast_and_bounded() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        wm_share = root / ".local" / "share" / "whitemagic"
        (wm_share / "waterfall" / "c070").mkdir(parents=True)
        (wm_share / "waterfall" / "c070" / "chain.jsonl").write_text(
            json.dumps({"timestamp_utc": time.time(), "pool_seq": 1}) + "\n",
            encoding="utf-8",
        )
        (wm_share / "kekkai_trinity_receipts.jsonl").write_text(
            json.dumps({"ts_unix": int(time.time()), "veto": False}) + "\n",
            encoding="utf-8",
        )
        (wm_share / "agy_telemetry.jsonl").write_text(
            json.dumps({"ts_epoch": time.time(), "last_hit_pct": 95.0, "spills": 1, "model": "gemini-4-neon-high"}) + "\n",
            encoding="utf-8",
        )
        (wm_share / "wm_squeeze_stats.jsonl").write_text(
            json.dumps({"ts": int(time.time()), "raw": 10000, "out": 1500}) + "\n",
            encoding="utf-8",
        )

        db_p = wm_share / "sangha_ide_chat.db"
        conn = sqlite3.connect(str(db_p))
        conn.execute("CREATE TABLE sessions (id TEXT, name TEXT, archived INTEGER, updated_at REAL)")
        conn.execute("INSERT INTO sessions VALUES ('s1', 'c071_coord', 0, ?)", (time.time(),))
        conn.execute("INSERT INTO sessions VALUES ('s2', 'old_worker', 1, ?)", (time.time() - 9999,))
        conn.commit()
        conn.close()

        board = root / "SharedWorkspace" / "board"
        board.mkdir(parents=True)
        (board / "LANE2_STATUS.md").write_text("# ok\n", encoding="utf-8")

        repos = root / "repos"
        repos.mkdir()

        t0 = time.perf_counter()
        cp = subprocess.run(
            [
                sys.executable,
                str(KIT / "bin" / "wm-coord-digest"),
                "--home",
                str(root),
                "--board-dir",
                str(board),
                "--repos-dir",
                str(repos),
                "--no-http",
            ],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        dt = time.perf_counter() - t0
        assert cp.returncode == 0, cp.stderr
        assert dt < 1.0, f"Expected <1s, took {dt:.3f}s"
        assert len(cp.stdout.encode("utf-8")) <= 2500
        assert "pours=1" in cp.stdout
        assert "active=1 archived=1" in cp.stdout
        assert "LANE2_STATUS.md" in cp.stdout

        cp_j = subprocess.run(
            [
                sys.executable,
                str(KIT / "bin" / "wm-coord-digest"),
                "--home",
                str(root),
                "--board-dir",
                str(board),
                "--repos-dir",
                str(repos),
                "--no-http",
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        assert cp_j.returncode == 0, cp_j.stderr
        assert len(cp_j.stdout.encode("utf-8")) <= 2500
        data = json.loads(cp_j.stdout)
        assert data["receipts_60m"]["pours"] == 1
        assert data["sangha_roster"]["active"] == 1
