"""Unit tests for statusline.py XP/Lakshmi HUD badge (<5ms, fail-silent)."""
from __future__ import annotations

import importlib.util
import io
import json
import sqlite3
import sys
import time
from pathlib import Path

KIT = Path(__file__).resolve().parent.parent
STATUSLINE_BIN = KIT / "bin" / "statusline.py"


def _load_statusline():
    spec = importlib.util.spec_from_file_location("wm_statusline_xp_test", STATUSLINE_BIN)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _seed_agent_db(lakshmi_dir: Path, level: int = 7, ap_used: int = 6, ap_max: int = 14, regime: str = "conserve") -> None:
    db_path = lakshmi_dir / "agent_sheets.db"
    con = sqlite3.connect(str(db_path))
    con.execute(
        """
        CREATE TABLE agent_sheets (
            agent_id TEXT PRIMARY KEY,
            level INTEGER,
            xp_total INTEGER,
            ap_used_session INTEGER,
            ap_effective_max INTEGER,
            host_regime TEXT
        )
        """
    )
    con.execute(
        "INSERT INTO agent_sheets VALUES (?, ?, ?, ?, ?, ?)",
        ("hydrogen-builder", level, 1480, ap_used, ap_max, regime),
    )
    con.commit()
    con.close()


def test_xp_hud_badge_normal(tmp_path: Path, monkeypatch) -> None:
    _seed_agent_db(tmp_path, level=7, ap_used=6, ap_max=14, regime="conserve")
    monkeypatch.setenv("WM_LAKSHMI_DIR", str(tmp_path))
    sl = _load_statusline()

    badge = sl.read_xp_hud_badge("hydrogen-builder")
    assert badge == {"level": 7, "ap_used": 6, "ap_max": 14, "regime": "conserve"}

    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"model": {"display_name": "Hydrogen"}, "agent_id": "hydrogen-builder"})))
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf)
    sl.main()
    out = buf.getvalue()
    assert "L7 AP:6/14" in out


def test_xp_hud_badge_missing_db(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("WM_LAKSHMI_DIR", str(tmp_path))
    sl = _load_statusline()

    assert sl.read_xp_hud_badge("hydrogen-builder") is None

    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"model": {"display_name": "Hydrogen"}})))
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf)
    sl.main()
    out = buf.getvalue()
    assert "Hydrogen" in out
    assert "AP:" not in out


def test_xp_hud_badge_corrupt_db_fails_silent(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "agent_sheets.db").write_bytes(b"not-a-sqlite-db")
    monkeypatch.setenv("WM_LAKSHMI_DIR", str(tmp_path))
    sl = _load_statusline()

    assert sl.read_xp_hud_badge("hydrogen-builder") is None


def test_xp_hud_badge_latency_under_5ms(tmp_path: Path, monkeypatch) -> None:
    _seed_agent_db(tmp_path, level=9, ap_used=3, ap_max=20, regime="optimal")
    monkeypatch.setenv("WM_LAKSHMI_DIR", str(tmp_path))
    sl = _load_statusline()

    # Warm up once, then measure 10 reads
    assert sl.read_xp_hud_badge("hydrogen-builder") is not None
    t0 = time.perf_counter()
    for _ in range(10):
        res = sl.read_xp_hud_badge("hydrogen-builder")
        assert res is not None
    avg_ms = ((time.perf_counter() - t0) / 10.0) * 1000.0
    assert avg_ms < 5.0, f"read_xp_hud_badge average latency {avg_ms:.2f}ms >= 5.0ms"
