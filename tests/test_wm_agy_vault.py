import hashlib
import importlib.machinery
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "bin" / "wm-agy-vault"


def _load_module():
    loader = importlib.machinery.SourceFileLoader("wm_agy_vault", str(SCRIPT_PATH))
    spec = importlib.util.spec_from_loader("wm_agy_vault", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["wm_agy_vault"] = mod
    loader.exec_module(mod)
    return mod


def _make_summary_db(db_path: Path, rows: list[tuple[str, str, str]]) -> None:
    con = sqlite3.connect(db_path)
    con.execute(
        """
        CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY,
            title TEXT NOT NULL DEFAULT "",
            last_modified_time TEXT NOT NULL DEFAULT ""
        )
        """
    )
    con.executemany(
        "INSERT INTO conversation_summaries (conversation_id, title, last_modified_time) VALUES (?, ?, ?)",
        rows,
    )
    con.commit()
    con.close()


def _set_mtime_tree(path: Path, ts: float) -> None:
    for root, dirs, files in os.walk(path):
        for fn in files:
            os.utime(os.path.join(root, fn), (ts, ts))
        for dn in dirs:
            os.utime(os.path.join(root, dn), (ts, ts))
    os.utime(path, (ts, ts))


@pytest.fixture()
def synthetic_stores(tmp_path: Path):
    ide_root = tmp_path / "ide"
    cli_root = tmp_path / "cli"
    vault_dir = tmp_path / "vault"

    now = time.time()
    old_ts = now - (10 * 86400)
    fresh_ts = now - (1 * 86400)

    ide_old = "11111111-1111-1111-1111-111111111111"
    ide_fresh = "22222222-2222-2222-2222-222222222222"
    cli_old = "33333333-3333-3333-3333-333333333333"

    # IDE old conversation (eligible)
    b1 = ide_root / "brain" / ide_old
    (b1 / ".system_generated" / "logs").mkdir(parents=True)
    (b1 / ".system_generated" / "steps").mkdir(parents=True)
    (b1 / ".system_generated" / "logs" / "transcript_full.jsonl").write_text(
        json.dumps({"created_at": "2026-12-01T10:00:00Z", "type": "USER_INPUT", "content": "hello"}) + "\n"
    )
    (b1 / ".system_generated" / "logs" / "00000000.jsonl").write_text("duplicate chunk\n")
    (b1 / ".system_generated" / "steps" / "output.txt").write_text("step noise\n")
    (b1 / "notes.md").write_text("# Old IDE Notes\n" + ("detail line\n" * 50))
    # Oversized binary > 1MB when tested with --max-file-mb 1
    (b1 / "big_blob.png").write_bytes(b"\x89PNG" + b"\x00" * (1200 * 1024))
    _set_mtime_tree(b1, old_ts)

    # Small conv db (< 5MB)
    (ide_root / "conversations").mkdir(parents=True)
    small_db = ide_root / "conversations" / f"{ide_old}.db"
    small_db.write_bytes(b"SQLite format 3\x00" + b"x" * 1024)
    os.utime(small_db, (old_ts, old_ts))

    # IDE fresh conversation (excluded by age-days 5)
    b2 = ide_root / "brain" / ide_fresh
    (b2 / ".system_generated" / "logs").mkdir(parents=True)
    (b2 / ".system_generated" / "logs" / "transcript.jsonl").write_text('{"content": "recent"}\n')
    (b2 / "plan.md").write_text("# Fresh Plan\n")
    _set_mtime_tree(b2, fresh_ts)

    # CLI old conversation (eligible) with large conv db (>= 5MB -> skipped by default)
    b3 = cli_root / "brain" / cli_old
    (b3 / ".system_generated" / "logs").mkdir(parents=True)
    (b3 / ".system_generated" / "logs" / "transcript_full.jsonl").write_text(
        json.dumps({"created_at": "2026-12-02T12:00:00Z", "content": "cli work"}) + "\n"
    )
    (b3 / "summary.txt").write_text("CLI summary text\n" * 20)
    _set_mtime_tree(b3, old_ts)

    (cli_root / "conversations").mkdir(parents=True)
    big_db = cli_root / "conversations" / f"{cli_old}.db"
    big_db.write_bytes(b"0" * (5 * 1024 * 1024 + 128))
    os.utime(big_db, (old_ts, old_ts))

    _make_summary_db(
        ide_root / "conversation_summaries.db",
        [
            (ide_old, "Old IDE Session", "2026-12-01T10:30:00Z"),
            (ide_fresh, "Fresh IDE Session", "2026-12-29T10:00:00Z"),
        ],
    )
    _make_summary_db(
        cli_root / "conversation_summaries.db",
        [(cli_old, "Old CLI Session", "2026-12-02T12:30:00Z")],
    )

    return {
        "ide_root": ide_root,
        "cli_root": cli_root,
        "vault_dir": vault_dir,
        "ide_old": ide_old,
        "ide_fresh": ide_fresh,
        "cli_old": cli_old,
    }


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
    )


def test_wm_sid_determinism():
    mod = _load_module()
    cid = "a545a126-4700-50ad-b22c-9a868141b651"
    expected = str(uuid.uuid5(uuid.uuid5(uuid.NAMESPACE_URL, "whitemagic:agy-bridge"), f"agy:{cid}"))
    assert mod.compute_wm_sid(cid) == expected


def test_scan_counts_and_size_breakdown(synthetic_stores):
    s = synthetic_stores
    res = _run_cli(
        "scan",
        "--ide-root", str(s["ide_root"]),
        "--cli-root", str(s["cli_root"]),
        "--vault-dir", str(s["vault_dir"]),
        "--age-days", "5",
        "--max-file-mb", "1",
        "--json",
    )
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout)
    assert data["eligible_total"] == 2
    assert data["eligible_ide"] == 1
    assert data["eligible_cli"] == 1
    assert data["breakdown"]["conv_dbs_included_bytes"] > 0
    assert data["breakdown"]["conv_dbs_skipped_bytes"] >= 5 * 1024 * 1024
    assert data["breakdown"]["skipped_large_bytes"] > 1000 * 1024


def test_archive_idempotent_verify_extract_and_nondestructive(synthetic_stores, tmp_path: Path):
    s = synthetic_stores
    mirror_idx = tmp_path / "INDEX.md"

    # Snapshot source file mtimes/sizes before archive
    ide_notes = s["ide_root"] / "brain" / s["ide_old"] / "notes.md"
    before_stat = (ide_notes.stat().st_size, ide_notes.stat().st_mtime)

    res1 = _run_cli(
        "archive",
        "--ide-root", str(s["ide_root"]),
        "--cli-root", str(s["cli_root"]),
        "--vault-dir", str(s["vault_dir"]),
        "--age-days", "5",
        "--max-file-mb", "1",
        "--mirror-index", str(mirror_idx),
        "--json",
    )
    assert res1.returncode == 0, res1.stderr
    d1 = json.loads(res1.stdout)
    assert d1["archived"] == 2
    assert d1["skipped_idempotent"] == 0

    # Non-destructive check
    after_stat = (ide_notes.stat().st_size, ide_notes.stat().st_mtime)
    assert before_stat == after_stat
    assert (s["ide_root"] / "brain" / s["ide_fresh"] / "plan.md").is_file()

    # Manifest contract check
    manifest_path = s["vault_dir"] / "manifest.jsonl"
    lines = [json.loads(ln) for ln in manifest_path.read_text().splitlines() if ln.strip()]
    assert len(lines) == 2
    required_keys = {
        "cid", "wm_sid", "source_store", "title", "created_at", "updated_at",
        "archived_at", "bundle_path", "raw_bytes", "compressed_bytes",
        "ratio", "sha256", "file_count", "artifact_paths",
    }
    for rec in lines:
        assert required_keys.issubset(rec.keys())
        assert Path(rec["bundle_path"]).is_file()

    # Mirror index check
    idx_text = mirror_idx.read_text()
    assert "Old IDE Session" in idx_text
    assert "Old CLI Session" in idx_text

    # Idempotency check (second run skips both)
    res2 = _run_cli(
        "archive",
        "--ide-root", str(s["ide_root"]),
        "--cli-root", str(s["cli_root"]),
        "--vault-dir", str(s["vault_dir"]),
        "--age-days", "5",
        "--max-file-mb", "1",
        "--json",
    )
    assert res2.returncode == 0, res2.stderr
    d2 = json.loads(res2.stdout)
    assert d2["archived"] == 0
    assert d2["skipped_idempotent"] == 2

    # Force re-archive check
    res_force = _run_cli(
        "archive",
        "--ide-root", str(s["ide_root"]),
        "--cli-root", str(s["cli_root"]),
        "--vault-dir", str(s["vault_dir"]),
        "--age-days", "5",
        "--max-file-mb", "1",
        "--force",
        "--json",
    )
    assert res_force.returncode == 0, res_force.stderr
    df = json.loads(res_force.stdout)
    assert df["archived"] == 2
    assert df["skipped_idempotent"] == 0

    # Verify subcommand
    res_ver = _run_cli("verify", "--vault-dir", str(s["vault_dir"]), "--json")
    assert res_ver.returncode == 0, res_ver.stderr
    dv = json.loads(res_ver.stdout)
    assert dv["passed"] == 2
    assert dv["failed"] == []

    # Status subcommand
    res_st = _run_cli("status", "--vault-dir", str(s["vault_dir"]), "--json")
    assert res_st.returncode == 0, res_st.stderr
    ds = json.loads(res_st.stdout)
    assert ds["bundles_total"] == 2
    assert ds["bundles_ide"] == 1
    assert ds["bundles_cli"] == 1

    # Extract subcommand
    out_dir = tmp_path / "extracted"
    res_ext = _run_cli("extract", s["ide_old"], "--vault-dir", str(s["vault_dir"]), "--out", str(out_dir))
    assert res_ext.returncode == 0, res_ext.stderr
    meta = json.loads((out_dir / "metadata.json").read_text())
    assert meta["cid"] == s["ide_old"]
    assert len(meta["skipped_files"]) == 1
    assert (out_dir / "logs" / "transcript_full.jsonl").is_file()
    assert (out_dir / "artifacts" / "notes.md").is_file()
    assert not (out_dir / "artifacts" / "big_blob.png").exists()
    assert (out_dir / "conversations" / f"{s['ide_old']}.db").is_file()

    # Tamper test -> verify must fail
    bp = Path(lines[0]["bundle_path"])
    bp.write_bytes(b"corrupted")
    res_ver_fail = _run_cli("verify", "--vault-dir", str(s["vault_dir"]), "--json")
    assert res_ver_fail.returncode == 1
    dvf = json.loads(res_ver_fail.stdout)
    assert len(dvf["failed"]) == 1


def test_disk_free_guard_aborts(synthetic_stores):
    s = synthetic_stores
    res = _run_cli(
        "archive",
        "--ide-root", str(s["ide_root"]),
        "--cli-root", str(s["cli_root"]),
        "--vault-dir", str(s["vault_dir"]),
        "--min-free-gib", "9999999",
    )
    assert res.returncode == 2
    assert "aborting" in res.stderr.lower()
    assert not (s["vault_dir"] / "manifest.jsonl").exists()
