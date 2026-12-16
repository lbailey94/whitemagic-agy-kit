"""Regression test ensuring pytest isolates Gen3 stores from live ~/.local/share/whitemagic/gen3."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
WATERFALL_BIN = KIT / "bin" / "wm-waterfall"
LIVE_GEN3 = (Path.home() / ".local" / "share" / "whitemagic" / "gen3").resolve()


def test_pytest_isolates_wm3_store_from_live_gen3(tmp_path: Path) -> None:
    wm3_store = Path(os.environ["WM3_STORE"]).resolve()
    wm_gen3_store = Path(os.environ["WM_GEN3_STORE"]).resolve()
    assert wm3_store != LIVE_GEN3
    assert wm_gen3_store != LIVE_GEN3
    assert "wm_pytest_wf_" in str(wm3_store)
    assert wm3_store == wm_gen3_store

    # Verify wm-waterfall pour writes only to the isolated temp Gen3 store, never live Gen3.
    raw = tmp_path / "raw_handoff.md"
    raw.write_text("# Raw Handoff\n\n## Next\n- Isolated test item\n", encoding="utf-8")
    live_data_mdb = LIVE_GEN3 / "data.mdb"
    mtime_before = live_data_mdb.stat().st_mtime_ns if live_data_mdb.exists() else None

    cp = subprocess.run(
        [
            sys.executable,
            str(WATERFALL_BIN),
            "pour",
            "--track",
            "pytest_gen3_iso_check",
            "--conv",
            "deadbeef",
            "--raw-file",
            str(raw),
            "--no-siblings",
        ],
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )
    out = json.loads(cp.stdout)
    assert out.get("track") == "pytest_gen3_iso_check"
    assert int(out.get("pool_seq", 0)) >= 1
    assert str(wm3_store) not in str(LIVE_GEN3)

    if mtime_before is not None and live_data_mdb.exists():
        assert live_data_mdb.stat().st_mtime_ns == mtime_before
