#!/usr/bin/env python3
"""Tests for bin/wm-otel-export."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
OTEL_BIN = REPO_ROOT / "bin" / "wm-otel-export"


def _load_otel_mod():
    loader = importlib.machinery.SourceFileLoader("wm_otel_export_test", str(OTEL_BIN))
    spec = importlib.util.spec_from_loader("wm_otel_export_test", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


otel = _load_otel_mod()


def _create_temp_journal(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE runs (
            run_id TEXT PRIMARY KEY,
            label TEXT NOT NULL DEFAULT '',
            metadata_json TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'RUNNING',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE steps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            step_key TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            input_hash TEXT NOT NULL,
            status TEXT NOT NULL,
            exit_code INTEGER,
            output_json TEXT,
            output_sha256 TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '',
            attempt INTEGER NOT NULL DEFAULT 1,
            duration_ms REAL NOT NULL DEFAULT 0.0,
            started_at TEXT NOT NULL,
            finished_at TEXT
        );
        """
    )
    conn.execute(
        "INSERT INTO runs (run_id, label, metadata_json, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
        (
            "run-abc-123",
            "nightly-refinery",
            json.dumps({"model": "gemini-4-hydrogen-medium"}),
            "COMPLETED",
            "2026-12-22T10:00:00.000Z",
            "2026-12-22T10:00:05.000Z",
        ),
    )
    conn.execute(
        "INSERT INTO steps (run_id, step_key, idempotency_key, input_hash, status, duration_ms, started_at, finished_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "run-abc-123",
            "lint_repo",
            "lint_repo:deadbeef",
            "deadbeef",
            "COMPLETED",
            125.5,
            "2026-12-22T10:00:00.000Z",
            "2026-12-22T10:00:00.125Z",
        ),
    )
    conn.execute(
        "INSERT INTO steps (run_id, step_key, idempotency_key, input_hash, status, error, duration_ms, started_at, finished_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "run-abc-123",
            "delegate_agent_review",
            "delegate_agent_review:cafebabe",
            "cafebabe",
            "FAILED",
            "timeout",
            500.0,
            "2026-12-22T10:00:01.000Z",
            "2026-12-22T10:00:01.500Z",
        ),
    )
    conn.commit()
    conn.close()


def test_telemetry_projection_and_attributes(tmp_path: Path) -> None:
    telemetry = tmp_path / "agy_telemetry.jsonl"
    out = tmp_path / "otel.jsonl"
    row = {
        "ts": "2026-12-22T13:20:53.829775+00:00",
        "ts_epoch": 1797945653,
        "conv_id": "983a4f64-1c89-4b",
        "surface": "ide",
        "regime": "conserving",
        "reason": "deterministic_cpu",
        "model": "gemini-4-neon-high",
        "last_hit_pct": 95.3,
        "session_uncached": 60131,
        "session_cached": 1002386,
        "session_out": 23540,
    }
    telemetry.write_text(json.dumps(row) + "\n", encoding="utf-8")

    summary = otel.export_otel_traces(
        telemetry,
        tmp_path / "missing_step_journal.db",
        out,
        dry_run=False,
    )
    assert summary["telemetry_spans"] == 1
    assert summary["journal_spans"] == 0
    assert summary["exported_spans"] == 1
    assert out.exists()

    spans = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(spans) == 1
    sp = spans[0]
    assert len(sp["trace_id"]) == 32
    assert len(sp["span_id"]) == 16
    assert sp["parent_span_id"] is None
    assert sp["start_time_unix_nano"] == 1797945653 * 1_000_000_000
    assert sp["status"] == {"code": "OK"}
    attrs = sp["attributes"]
    assert attrs["gen_ai.operation.name"] == "generate_content"
    assert attrs["gen_ai.system"] == "google.gemini"
    assert attrs["gen_ai.request.model"] == "gemini-4-neon-high"
    assert attrs["gen_ai.usage.input_tokens"] == 60131 + 1002386
    assert attrs["gen_ai.usage.cache_read.input_tokens"] == 1002386
    assert attrs["gen_ai.usage.output_tokens"] == 23540
    assert attrs["whitemagic.regime"] == "conserving"
    assert attrs["whitemagic.fallback_reason"] == "deterministic_cpu"
    assert attrs["whitemagic.conv_id"] == "983a4f64-1c89-4b"
    assert attrs["whitemagic.surface"] == "ide"
    assert attrs["whitemagic.last_hit_pct"] == 95.3


def test_absent_sources_graceful_exit_zero(tmp_path: Path) -> None:
    out = tmp_path / "otel.jsonl"
    proc = subprocess.run(
        [
            sys.executable,
            str(OTEL_BIN),
            "--telemetry",
            str(tmp_path / "no_telemetry.jsonl"),
            "--journal",
            str(tmp_path / "no_journal.db"),
            "--out",
            str(out),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    payload = json.loads(proc.stdout)
    assert payload["telemetry_spans"] == 0
    assert payload["journal_spans"] == 0
    assert payload["exported_spans"] == 0
    assert out.exists()
    assert out.read_text(encoding="utf-8") == ""


def test_populated_step_journal_projection(tmp_path: Path) -> None:
    db_path = tmp_path / "step_journal.db"
    _create_temp_journal(db_path)
    out = tmp_path / "otel.jsonl"

    summary = otel.export_otel_traces(
        tmp_path / "no_telemetry.jsonl",
        db_path,
        out,
        dry_run=False,
    )
    assert summary["journal_spans"] == 2
    assert summary["exported_spans"] == 2

    spans = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(spans) == 2

    s0, s1 = spans
    assert s0["trace_id"] == s1["trace_id"]
    assert s0["parent_span_id"] == s1["parent_span_id"]
    assert s0["parent_span_id"] is not None
    assert s0["span_id"] != s1["span_id"]

    assert s0["status"] == {"code": "OK"}
    assert s0["attributes"]["gen_ai.operation.name"] == "execute_tool"
    assert s0["attributes"]["whitemagic.run_id"] == "run-abc-123"
    assert s0["attributes"]["whitemagic.step_key"] == "lint_repo"
    assert s0["attributes"]["whitemagic.status"] == "COMPLETED"
    assert s0["attributes"]["duration_ms"] == 125.5
    assert s0["attributes"]["gen_ai.system"] == "google.gemini"

    assert s1["status"] == {"code": "ERROR", "message": "timeout"}
    assert s1["attributes"]["gen_ai.operation.name"] == "invoke_agent"
    assert s1["attributes"]["whitemagic.status"] == "FAILED"


def test_system_detection_ollama_vs_gemini() -> None:
    assert otel.detect_genai_system("gemma-3-27b") == "ollama.local"
    assert otel.detect_genai_system("ollama/llama3") == "ollama.local"
    assert otel.detect_genai_system("Qwen2.5-Coder-32B") == "ollama.local"
    assert otel.detect_genai_system("gemini-4-hydrogen-medium") == "google.gemini"
    assert otel.detect_genai_system("") == "google.gemini"


def test_dry_run_and_limit(tmp_path: Path) -> None:
    telemetry = tmp_path / "agy_telemetry.jsonl"
    out = tmp_path / "should_not_exist.jsonl"
    rows = [
        {"ts_epoch": 1797945000 + i, "conv_id": f"conv-{i}", "model": "gemini-4-neon-high"}
        for i in range(5)
    ]
    telemetry.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    proc = subprocess.run(
        [
            sys.executable,
            str(OTEL_BIN),
            "--telemetry",
            str(telemetry),
            "--journal",
            str(tmp_path / "missing.db"),
            "--out",
            str(out),
            "--dry-run",
            "--limit",
            "2",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert not out.exists()
    payload = json.loads(proc.stdout)
    assert payload["dry_run"] is True
    assert payload["telemetry_spans"] == 5
    assert payload["exported_spans"] == 2
    assert len(payload["sample"]) == 2


def test_deterministic_span_ids(tmp_path: Path) -> None:
    telemetry = tmp_path / "agy_telemetry.jsonl"
    db_path = tmp_path / "step_journal.db"
    _create_temp_journal(db_path)
    telemetry.write_text(
        json.dumps({"ts_epoch": 1797945653, "conv_id": "c-det", "model": "qwen-2.5"}) + "\n",
        encoding="utf-8",
    )

    out1 = tmp_path / "out1.jsonl"
    out2 = tmp_path / "out2.jsonl"
    otel.export_otel_traces(telemetry, db_path, out1, dry_run=False)
    otel.export_otel_traces(telemetry, db_path, out2, dry_run=False)

    assert out1.read_text(encoding="utf-8") == out2.read_text(encoding="utf-8")
