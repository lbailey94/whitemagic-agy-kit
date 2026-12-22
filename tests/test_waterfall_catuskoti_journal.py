from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
WATERFALL_BIN = REPO_ROOT / "bin" / "wm-waterfall"
REFINERY_BIN = Path.home() / ".local" / "bin" / "wm-refinery"


def _load_waterfall(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("WM_WATERFALL_ROOT", str(tmp_path / "waterfall"))
    monkeypatch.setenv("WM_GANYING_DISABLE", "1")
    monkeypatch.setenv("WM_STEP_JOURNAL_DB", str(tmp_path / "step_journal.db"))
    mod_name = f"wm_waterfall_test_{tmp_path.name}"
    loader = importlib.machinery.SourceFileLoader(mod_name, str(WATERFALL_BIN))
    spec = importlib.util.spec_from_loader(mod_name, loader)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    sys_path_before = list(sys.path)
    spec.loader.exec_module(mod)
    sys.path[:] = sys_path_before
    return mod


def test_catuskoti_gate_k3_blocks_fail_closed_and_k1_passes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wf = _load_waterfall(monkeypatch, tmp_path)

    # 1) K3 contradiction must block fail-closed BEFORE sealing any pool
    k3_quads = tmp_path / "k3_quads.json"
    k3_quads.write_text(
        json.dumps(
            [
                {
                    "id": "synth_k3_block",
                    "domain": "epistemic_eval",
                    "positive_evidence": 0.95,
                    "negative_evidence": 0.80,
                }
            ]
        ),
        encoding="utf-8",
    )
    with pytest.raises(wf.CatuskotiGateBlockedError) as exc_info:
        wf.do_pour(
            track="catuskoti_block_track",
            conv_prefix=None,
            pins=["IMM=ok"],
            next_action="next",
            save_gen3=False,
            include_siblings=False,
            synthetic_raw_md="# raw\n",
            catuskoti_gate=True,
            catuskoti_quads=k3_quads,
        )
    assert exc_info.value.report.get("counts", {}).get("K3") == 1
    assert not (tmp_path / "waterfall" / "catuskoti_block_track" / "chain.jsonl").exists()

    # CLI exit code 2 check
    env = dict(os.environ)
    env["WM_WATERFALL_ROOT"] = str(tmp_path / "waterfall")
    env["WM_GANYING_DISABLE"] = "1"
    proc = subprocess.run(
        [
            str(WATERFALL_BIN),
            "pour",
            "--track",
            "catuskoti_cli_block",
            "--no-gen3",
            "--no-siblings",
            "--catuskoti-gate",
            "--catuskoti-quads",
            str(k3_quads),
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    assert proc.returncode == 2
    assert not (tmp_path / "waterfall" / "catuskoti_cli_block" / "chain.jsonl").exists()

    # 2) K1 clean pass allows pour and records catuskoti_gate report
    k1_quads = tmp_path / "k1_quads.json"
    k1_quads.write_text(
        json.dumps(
            [
                {
                    "id": "synth_k1_pass",
                    "domain": "epistemic_eval",
                    "positive_evidence": 0.95,
                    "negative_evidence": 0.05,
                }
            ]
        ),
        encoding="utf-8",
    )
    entry = wf.do_pour(
        track="catuskoti_pass_track",
        conv_prefix=None,
        pins=["IMM=ok"],
        next_action="next",
        save_gen3=False,
        include_siblings=False,
        synthetic_raw_md="# raw\n",
        catuskoti_gate=True,
        catuskoti_quads=k1_quads,
    )
    assert entry["catuskoti_gate"]["gate_pass"] is True
    assert entry["catuskoti_gate"]["counts"]["K1"] == 1


def test_waterfall_preserves_a1_air_lint_and_06_07_receipt_autoverify(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wf = _load_waterfall(monkeypatch, tmp_path)
    tdir = wf._track_dir("a1_preserve_track")
    rec_path = tdir / "pool_001_handoff_receipt.json"
    rec_path.write_text(
        json.dumps(
            {
                "spec": "continuity-receipt/0.6",
                "track": "a1_preserve_track",
                "summary": "compact receipt",
            }
        ),
        encoding="utf-8",
    )
    entry = wf.do_pour(
        track="a1_preserve_track",
        conv_prefix=None,
        pins=["A1=preserved"],
        next_action="verify",
        save_gen3=False,
        include_siblings=False,
        synthetic_raw_md="# raw\n",
        prune_unused=True,
    )
    assert entry["cpr_air_lint"]["max_bytes"] == 600
    assert entry["rust_cpr_verifier"]["available"] is True
    assert entry["rust_cpr_verifier"]["verified_status"].startswith("rust-")


def test_waterfall_pour_step_journal_records_and_replays_cached(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wf = _load_waterfall(monkeypatch, tmp_path)
    jdb = tmp_path / "step_journal.db"
    run_id = "pour-recovery-wave-1"

    probe_target = tmp_path / "probe_ok.txt"
    probe_target.write_text("ok\n", encoding="utf-8")

    # First pour: records steps as COMPLETED
    e1 = wf.do_pour(
        track="sj_replay_track",
        conv_prefix=None,
        pins=[f"PROBE_OK=exists:{probe_target}"],
        next_action="step1",
        save_gen3=False,
        include_siblings=False,
        synthetic_raw_md="# raw\n",
        journal_db=jdb,
        run_id=run_id,
    )
    assert jdb.is_file()
    assert e1["step_journal"]["run_id"] == run_id
    assert e1["step_journal"]["steps"]["reality_probes"] == "COMPLETED"
    assert e1["step_journal"]["steps"]["pool_seal"] == "COMPLETED"
    assert e1["step_journal"]["replayed_steps"] == []

    # Second pour with same run_id & identical probe/crystal: replays CACHED steps
    e2 = wf.do_pour(
        track="sj_replay_track",
        conv_prefix=None,
        pins=[f"PROBE_OK=exists:{probe_target}"],
        next_action="step1",
        save_gen3=False,
        include_siblings=False,
        synthetic_raw_md="# raw\n",
        journal_db=jdb,
        run_id=run_id,
        force=True,
    )
    assert e2["step_journal"]["steps"]["reality_probes"] == "CACHED"
    assert "reality_probes" in e2["step_journal"]["replayed_steps"]

    conn = sqlite3.connect(str(jdb))
    rows = conn.execute(
        "SELECT step_key, status FROM steps WHERE run_id = ? ORDER BY step_key", (run_id,)
    ).fetchall()
    conn.close()
    assert ("reality_probes", "COMPLETED") in rows
    assert ("pool_seal", "COMPLETED") in rows


def test_wm_refinery_symlink_and_step_journal_default_replay(tmp_path: Path) -> None:
    assert REFINERY_BIN.is_symlink() or REFINERY_BIN.is_file()
    wt = tmp_path / "wt"
    wt.mkdir()
    subprocess.run(["git", "init", str(wt)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(wt), "config", "user.email", "t@t.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(wt), "config", "user.name", "t"], check=True, capture_output=True)
    (wt / "ok.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(wt), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(wt), "commit", "-m", "init"], check=True, capture_output=True)
    (wt / "ok.py").write_text("x = 2\n", encoding="utf-8")

    jdb = tmp_path / "step_journal.db"
    env = dict(os.environ)
    env["WM_STEP_JOURNAL_DB"] = str(jdb)

    cmd = [
        str(REFINERY_BIN),
        "--worktree",
        str(wt),
        "--track",
        "pilot",
        "--lane",
        "w1",
        "--run-id",
        "refinery-replay-1",
        "--test-cmd",
        "python3 -c 'print(1)'",
    ]
    r1 = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=20)
    assert r1.returncode == 0, r1.stderr
    d1 = json.loads(r1.stdout)
    assert d1["passed"] is True
    assert jdb.is_file()
    assert all(a["replayed"] is False for a in d1["aspects"])

    r2 = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=20)
    assert r2.returncode == 0, r2.stderr
    d2 = json.loads(r2.stdout)
    assert d2["passed"] is True
    assert all(a["replayed"] is True for a in d2["aspects"])
