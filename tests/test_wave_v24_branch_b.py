"""Unit tests for Wave v2.4 Branch B (Waterfall v4 + Citta Continuity v2)."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import sqlite3
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SHARED = Path("/home/lucas/SharedWorkspace")


def _load_mod(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    saved_path = list(sys.path)
    try:
        loader.exec_module(mod)
    finally:
        sys.path[:] = saved_path
    return mod


def _seed_zodiac_db(db_path: Path) -> None:
    con = sqlite3.connect(str(db_path))
    con.executescript(
        """
        CREATE TABLE engram_anchors (
          prefix_hex  TEXT PRIMARY KEY,
          key_text    TEXT NOT NULL,
          gate        TEXT NOT NULL,
          gana_opcode INTEGER NOT NULL,
          sutra       TEXT NOT NULL,
          version     TEXT NOT NULL,
          cpr_ref     TEXT NOT NULL DEFAULT '',
          confidence  REAL NOT NULL DEFAULT 0.992,
          hits        INTEGER NOT NULL DEFAULT 0,
          source      TEXT NOT NULL DEFAULT 'default'
        );
        CREATE TABLE engram_reuse (
          key_hash    TEXT PRIMARY KEY,
          key_text    TEXT NOT NULL,
          source      TEXT NOT NULL,
          reuse_count INTEGER NOT NULL DEFAULT 0,
          cpr_ref     TEXT NOT NULL DEFAULT '',
          gate        TEXT NOT NULL DEFAULT 'fermentation',
          gana_opcode INTEGER NOT NULL DEFAULT 9,
          sutra       TEXT NOT NULL DEFAULT '鏡',
          promoted    INTEGER NOT NULL DEFAULT 0,
          updated_ms  INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    rows = [
        ("aa0001", "waterfall_kv_prefix_ttl_180s", "calcination", 12, "清", "v1", "", 0.99, 0, "waterfall_antipattern"),
        ("aa0002", "citta_continuity_engram_reuse", "fixation", 26, "合", "v1", "1122334455667788:pass", 0.99, 0, "waterfall_invariant"),
        ("aa0003", "sim_lesson_waterfall_rollover", "filtration", 15, "觀", "v1", "", 0.99, 0, "sim_lesson"),
        ("aa0004", "unrelated_alpha", "filtration", 15, "觀", "v1", "", 0.99, 0, "sim_lesson"),
        ("aa0005", "unrelated_beta", "fixation", 26, "合", "v1", "", 0.99, 0, "waterfall_invariant"),
        ("aa0006", "unrelated_gamma", "fixation", 26, "合", "v1", "", 0.99, 0, "waterfall_invariant"),
    ]
    con.executemany("INSERT INTO engram_anchors VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()


def _seed_ganying_db(db_path: Path) -> None:
    con = sqlite3.connect(str(db_path))
    con.executescript(
        """
        CREATE TABLE events (
          seq        INTEGER PRIMARY KEY AUTOINCREMENT,
          ts_ms      INTEGER NOT NULL,
          topic      TEXT    NOT NULL,
          src        TEXT    NOT NULL,
          sutra      TEXT    NOT NULL DEFAULT '',
          prov       TEXT    NOT NULL CHECK (prov IN ('computed','fetched','recalled','testimony')),
          sha        TEXT    NOT NULL,
          cpr        TEXT    NOT NULL DEFAULT '',
          hop        INTEGER NOT NULL CHECK (hop BETWEEN 0 AND 3),
          parent     INTEGER REFERENCES events(seq),
          msg        TEXT    NOT NULL
        );
        CREATE TABLE cursors (
          consumer   TEXT    NOT NULL,
          topic      TEXT    NOT NULL DEFAULT '*',
          last_seq   INTEGER NOT NULL DEFAULT 0,
          updated_ms INTEGER NOT NULL,
          PRIMARY KEY (consumer, topic)
        );
        """
    )
    now_ms = int(time.time() * 1000)
    con.executemany(
        "INSERT INTO events(ts_ms,topic,src,sutra,prov,sha,cpr,hop,parent,msg) VALUES(?,?,?,?,?,?,?,?,?,?)",
        [
            (now_ms, "discovery", "sangha", "觀", "computed", "a" * 64, "", 0, None, "KV TTL miss at 183k ctx"),
            (now_ms, "blocker", "sangha", "清", "computed", "b" * 64, "", 0, None, "NO_PUSH active pending review"),
            (now_ms, "soak.vps_heartbeat", "vps", "", "fetched", "c" * 64, "", 0, None, "ok"),
        ],
    )
    con.commit()
    con.close()


def test_citta_engram_injection_and_spine_preservation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    zdb = tmp_path / "zodiac_state.db"
    _seed_zodiac_db(zdb)
    monkeypatch.setenv("WM_ZODIAC_DB", str(zdb))
    monkeypatch.setenv("WM_WATERFALL_ROOT", str(tmp_path / "wf"))

    wf = _load_mod("wm_waterfall_v24b_test", REPO / "bin" / "wm-waterfall")
    items = wf._query_and_record_citta_engrams(
        track="citta_waterfall",
        query_text="engram reuse rollover ttl",
        max_items=5,
        max_bytes=1200,
    )
    assert 1 <= len(items) <= 5
    total_bytes = sum(len(x["text"].encode("utf-8")) for x in items)
    assert total_bytes <= 1200

    # Verify zodiac_state.db hits and engram_reuse incremented
    con = sqlite3.connect(str(zdb))
    total_hits = con.execute("SELECT SUM(hits) FROM engram_anchors").fetchone()[0]
    reuse_cnt = con.execute("SELECT SUM(reuse_count) FROM engram_reuse").fetchone()[0]
    con.close()
    assert total_hits == len([x for x in items if x["prefix_hex"]])
    assert reuse_cnt >= total_hits >= 1

    # Verify injection sits strictly below [EPOCH_SPINE]
    spine = "# [EPOCH_SPINE] Track: `citta_waterfall`\n- `NO_CLAUDE` [`immutable`] = `1`"
    spine_sha = wf._sha256_text(spine)
    crystal = wf._build_turn0_crystal(
        track="citta_waterfall",
        pool_seq=2,
        conv_id="deadbeef",
        prev_sha="GENESIS",
        epoch_spine_md=spine,
        epoch_spine_sha=spine_sha,
        superseded_recent=[],
        next_action="Verify engram recall",
        raw_handoff_md="Delta notes",
        history_index=[],
        siblings=[],
        citta_engrams=items,
    )
    assert crystal.startswith(spine)
    assert "### Citta Engram & FTS5 Recall" in crystal
    assert crystal.index("### Citta Engram & FTS5 Recall") > crystal.index("## [POOL_DELTA]")

    # Rich checkpoint extras populate lessons, identity_invariants, relational_context
    extras = wf._build_gen3_checkpoint_extras(
        track="citta_waterfall",
        invariants={"NO_CLAUDE": {"lifecycle": "immutable", "value": "1"}},
        anti_patterns={"ap_ttl": "avoid >180s idle gap at >130k ctx"},
        engram_items=items,
        siblings=[{"track": "sib_a", "pool_seq": 3}],
        history_index=[{"pool_seq": 1, "crystal_sha256": "1234567890abcdef"}],
    )
    assert "--lesson" in extras
    assert "--identity-invariant" in extras
    assert "--relational-context" in extras


def test_dynamic_rollover_helium_and_neon_cliffs(monkeypatch: pytest.MonkeyPatch):
    wf = _load_mod("wm_waterfall_v24b_rollover", REPO / "bin" / "wm-waterfall")
    now = 1_700_000_000.0
    # Neon hits RED_ROLLOVER_NOW at 115k
    rn = wf.compute_rollover_score(115_000, {"model": "gemini-4-neon-high", "ts_epoch": now - 10, "last_hit_pct": 90.0}, [], now_epoch=now)
    assert rn["model_tier"] == "neon" and rn["rollover_recommended_at_turn_end"] is True
    # Helium hits RED_ROLLOVER_NOW at 130k
    rh = wf.compute_rollover_score(130_000, {"model": "gemini-helium-high", "ts_epoch": now - 10, "last_hit_pct": 90.0}, [], now_epoch=now)
    assert rh["model_tier"] == "helium" and rh["rollover_recommended_at_turn_end"] is True
    # Cold resurrect triggers at 185s (>180s TTL) with ctx=60k
    rc = wf.compute_rollover_score(60_000, {"model": "gemini-helium-high", "ts_epoch": now - 185, "last_hit_pct": 96.0}, [], now_epoch=now)
    assert rc["dynamic_zone"] == "COLD_RESURRECT_CHEAPER" and rc["rollover_recommended_at_turn_end"] is True


def test_session_start_brief_citta_engrams(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    zdb = tmp_path / "zodiac_state.db"
    _seed_zodiac_db(zdb)
    monkeypatch.setenv("WM_ZODIAC_DB", str(zdb))
    monkeypatch.delenv("WM_SESSION_START_SKIP_CITTA", raising=False)
    monkeypatch.setenv("WM_ENGRAM_READONLY", "1")
    sb = _load_mod("session_start_brief_v24b", REPO / "plugin" / "hooks" / "session_start_brief.py")
    lines_ro = sb._read_citta_engrams("waterfall rollover ttl")
    assert lines_ro and lines_ro[0].startswith("[Citta] ")
    con = sqlite3.connect(str(zdb))
    assert con.execute("SELECT SUM(hits) FROM engram_anchors").fetchone()[0] == 0
    con.close()

    monkeypatch.delenv("WM_ENGRAM_READONLY", raising=False)
    lines_rw = sb._read_citta_engrams("waterfall rollover ttl")
    assert lines_rw and lines_rw[0].startswith("[Citta] ")
    con = sqlite3.connect(str(zdb))
    assert con.execute("SELECT SUM(hits) FROM engram_anchors").fetchone()[0] >= 1
    con.close()


def test_wm_zodiac_byte_offset_tailing(tmp_path: Path):
    zmod = _load_mod("wm_zodiac_v24b", REPO / "bin" / "wm-zodiac")
    db_path = tmp_path / "zodiac.db"
    gen3_dir = tmp_path / "gen3"
    gen3_dir.mkdir()
    src = gen3_dir / "dream_insights.jsonl"

    # Write 950 rows (>800 legacy cap)
    with src.open("w", encoding="utf-8") as f:
        for i in range(950):
            f.write(json.dumps({"id": f"d{i}", "title": f"insight_{i}", "summary": f"token_{i}"}) + "\n")

    store = zmod.ZodiacStateStore(db_path)
    added1 = store.sync_gen3_fts(gen3_dir)
    assert added1 == 950

    # Append 5 complete lines + 1 partial line without newline
    with src.open("a", encoding="utf-8") as f:
        for i in range(950, 955):
            f.write(json.dumps({"id": f"d{i}", "title": f"insight_{i}", "summary": f"token_{i}"}) + "\n")
        f.write('{"id":"partial"')

    added2 = store.sync_gen3_fts(gen3_dir)
    assert added2 == 5
    con = sqlite3.connect(str(db_path))
    meta = con.execute("SELECT rows_added, byte_offset, last_row_idx FROM gen3_mirror_meta WHERE file_path=?", (str(src),)).fetchone()
    con.close()
    assert meta[0] == 955 and meta[2] == 955 and meta[1] < src.stat().st_size

    # Finish partial line
    with src.open("a", encoding="utf-8") as f:
        f.write(',"title":"done","summary":"complete"}\n')
    added3 = store.sync_gen3_fts(gen3_dir)
    assert added3 == 1

    # Truncate/rotate file -> resets cleanly
    with src.open("w", encoding="utf-8") as f:
        f.write(json.dumps({"id": "rot0", "title": "rotated", "summary": "fresh"}) + "\n")
    added4 = store.sync_gen3_fts(gen3_dir)
    assert added4 == 1


def test_wm_citta_sync_dry_run_and_cursor(tmp_path: Path):
    cs = _load_mod("wm_citta_sync_v24b", REPO / "bin" / "wm-citta-sync")
    gdb = tmp_path / "ganying_v2.db"
    zdb = tmp_path / "zodiac_state.db"
    rdir = tmp_path / "receipts"
    rdir.mkdir()
    _seed_ganying_db(gdb)
    (rdir / "pool_001_receipt.json").write_text(
        json.dumps({"schema": "wm-receipt/1.2", "track": "demo_t", "pool_seq": 1}),
        encoding="utf-8",
    )

    dry = cs.sync_citta(ganying_db=gdb, zodiac_db=zdb, receipts_dir=rdir, dry_run=True)
    assert dry["ok"] and dry["events_matched"] == 2 and dry["receipts_synced"] == 1
    assert not zdb.exists()

    live = cs.sync_citta(ganying_db=gdb, zodiac_db=zdb, receipts_dir=rdir, dry_run=False)
    assert live["ok"] and live["anchors_projected"] == 3 and live["cursor_after"] == 3

    again = cs.sync_citta(ganying_db=gdb, zodiac_db=zdb, receipts_dir=rdir, dry_run=False)
    assert again["events_scanned"] == 0 and again["cursor_before"] == 3


def test_sangha_dispatch_wave_gc_and_locks(tmp_path: Path):
    if not (SHARED / "wm_sangha_dispatch.py").is_file():
        pytest.skip("wm_sangha_dispatch.py missing")
    sd = _load_mod("wm_sangha_dispatch_v24b", SHARED / "wm_sangha_dispatch.py")
    assert sd._is_disallowed_model("claude-sonnet-4") is True
    assert sd._is_disallowed_model("grok-4.7") is True
    assert sd._is_disallowed_model("vertex-gemini-pro") is True
    assert sd._is_disallowed_model("gemini-helium-medium") is False
    assert sd._model_cliff_threshold("gemini-4-neon-high") == 115_000
    assert sd._model_cliff_threshold("gemini-helium-high") == 130_000
    assert sd._role_default_model(role="worker", prefer_helium=True) == "gemini-helium-medium"
    assert sd._role_default_model(role="verifier", prefer_helium=True) == "gemini-helium-low"

    # Unsealed track GC dry-run vs apply
    wf = tmp_path / "wf"
    (wf / "sealed_t").mkdir(parents=True)
    (wf / "sealed_t" / "LATEST_TURN0_CRYSTAL.md").write_text("ok", encoding="utf-8")
    (wf / "shadow_t").mkdir(parents=True)
    (wf / "shadow_t" / "DRAFT_SHADOW_META.json").write_text("{}", encoding="utf-8")
    (wf / "bare_t").mkdir(parents=True)
    findings = sd._scan_unsealed_tracks(wf)
    assert {f["track"] for f in findings} == {"shadow_t", "bare_t"}
