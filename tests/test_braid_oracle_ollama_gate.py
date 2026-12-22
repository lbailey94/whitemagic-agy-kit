"""Unit tests for W2.2-B pre-flight gate & on-demand Ollama gemma3:1b adapter.

Covers:
1. _check_local_inference_gate() <2ms pure-stdlib execution & nominal pass
2. Thermal >=85C trip, <80C re-arm hysteresis, and 60s cooldown re-arm
3. Linux PSI memory (some>=5.0 / full>=1.0) & IO (some>=25.0 / full>=15.0) trips
4. MemAvailable < 3072 MiB trip
5. Lakshmi vitals.json stressed/critical advisory gate trip
6. OllamaLocalAdapter (gemma3:1b, keep_alive=0, 12s timeout, num_ctx=2048,
   num_predict=256, unsigned prov=testimony <=1600B) + trace schema validation
7. Clean deterministic_cpu fallback on every gate trip, timeout, HTTP/connect
   error, invalid JSON, >1600B testimony overflow, and forbidden claude ref.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import socket
import sys
import urllib.error
from pathlib import Path
from typing import Any

import jsonschema
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
ORACLE_BIN = REPO_ROOT / "bin" / "braid_oracle.py"
SCHEMA_PATH = REPO_ROOT / "schemas" / "braid_oracle_trace.schema.json"


def _load_oracle(name: str = "braid_oracle_w22b") -> Any:
    if name in sys.modules:
        return sys.modules[name]
    bin_dir = str(REPO_ROOT / "bin")
    added = bin_dir not in sys.path
    if added:
        sys.path.insert(0, bin_dir)
    try:
        loader = importlib.machinery.SourceFileLoader(name, str(ORACLE_BIN))
        spec = importlib.util.spec_from_loader(name, loader)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        if added and bin_dir in sys.path:
            sys.path.remove(bin_dir)


def _write_gate_fixtures(
    tmp_path: Path,
    *,
    temp_mc: int = 65000,
    psi_mem_some: float = 0.2,
    psi_mem_full: float = 0.0,
    psi_io_some: float = 5.0,
    psi_io_full: float = 1.0,
    mem_avail_kb: int = 8_000_000,
    lakshmi_regime: str = "nominal",
) -> dict[str, Path]:
    tdir = tmp_path / "thermal"
    tdir.mkdir(exist_ok=True)
    (tdir / "thermal_zone0_temp").write_text(f"{temp_mc}\n", encoding="utf-8")

    psi_mem = tmp_path / "psi_memory"
    psi_mem.write_text(
        f"some avg10={psi_mem_some:.2f} avg60=0.10 avg300=0.05 total=100\n"
        f"full avg10={psi_mem_full:.2f} avg60=0.00 avg300=0.00 total=10\n",
        encoding="utf-8",
    )

    psi_io = tmp_path / "psi_io"
    psi_io.write_text(
        f"some avg10={psi_io_some:.2f} avg60=1.00 avg300=1.00 total=200\n"
        f"full avg10={psi_io_full:.2f} avg60=0.50 avg300=0.50 total=20\n",
        encoding="utf-8",
    )

    meminfo = tmp_path / "meminfo"
    meminfo.write_text(
        "MemTotal:       16248456 kB\n"
        f"MemAvailable:   {mem_avail_kb} kB\n",
        encoding="utf-8",
    )

    vitals = tmp_path / "vitals.json"
    vitals.write_text(
        json.dumps({"schema": "lakshmi-vitals/1.0", "regime": lakshmi_regime}),
        encoding="utf-8",
    )

    state = tmp_path / "thermal_state.json"
    return {
        "thermal_glob": str(tdir / "thermal_zone*_temp"),  # type: ignore[dict-item]
        "psi_mem_path": psi_mem,
        "psi_io_path": psi_io,
        "meminfo_path": meminfo,
        "vitals_path": vitals,
        "thermal_state_path": state,
    }


@pytest.fixture
def clean_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for k in list(os.environ):
        if k.startswith("WM_BRAID_ORACLE_") or k in (
            "WM_THERMAL_GLOB",
            "WM_THERMAL_REGIME",
            "WM_OLLAMA_URL",
            "WM_LAKSHMI_VITALS_PATH",
        ):
            monkeypatch.delenv(k, raising=False)
    trace_dir = tmp_path / "traces"
    monkeypatch.setenv("WM_BRAID_ORACLE_TRACE_DIR", str(trace_dir))
    return trace_dir


def test_gate_nominal_under_2ms_and_hysteresis(clean_env: Path, tmp_path: Path) -> None:
    bo = _load_oracle("braid_oracle_gate_hyst")
    fx = _write_gate_fixtures(tmp_path, temp_mc=72000)

    res = bo._check_local_inference_gate(**fx, now_ts=1000.0)
    assert res["ok"] is True
    assert res["fallback_reason"] is None
    assert res["elapsed_ms"] < 2.0

    # Trip at 85.0C
    fx_hot = _write_gate_fixtures(tmp_path, temp_mc=85000)
    res_hot = bo._check_local_inference_gate(**fx_hot, now_ts=1010.0)
    assert res_hot["ok"] is False
    assert res_hot["fallback_reason"] == "thermal_gate"

    # Drop to 82.0C within <60s -> stays latched due to <80C hysteresis
    fx_warm = _write_gate_fixtures(tmp_path, temp_mc=82000)
    res_latch = bo._check_local_inference_gate(**fx_warm, now_ts=1030.0)
    assert res_latch["ok"] is False
    assert res_latch["fallback_reason"] == "thermal_gate"
    assert res_latch.get("hysteresis_latched") is True

    # Drop below 80.0C -> re-arms immediately
    fx_cool = _write_gate_fixtures(tmp_path, temp_mc=79500)
    res_rearm = bo._check_local_inference_gate(**fx_cool, now_ts=1035.0)
    assert res_rearm["ok"] is True

    # Re-trip at 86.0C, then wait >=60s at 82.0C -> cooldown re-arms
    bo._check_local_inference_gate(**_write_gate_fixtures(tmp_path, temp_mc=86000), now_ts=2000.0)
    res_cd = bo._check_local_inference_gate(**_write_gate_fixtures(tmp_path, temp_mc=82000), now_ts=2065.0)
    assert res_cd["ok"] is True


@pytest.mark.parametrize(
    "overrides,expected_reason",
    [
        ({"psi_mem_some": 5.0}, "psi_mem_gate"),
        ({"psi_mem_full": 1.0}, "psi_mem_gate"),
        ({"psi_io_some": 25.0}, "psi_io_gate"),
        ({"psi_io_full": 15.0}, "psi_io_gate"),
        ({"mem_avail_kb": 3071 * 1024}, "mem_avail_gate"),
        ({"lakshmi_regime": "stressed"}, "lakshmi_gate"),
        ({"lakshmi_regime": "critical"}, "lakshmi_gate"),
    ],
)
def test_gate_trips_all_signals(
    clean_env: Path,
    tmp_path: Path,
    overrides: dict[str, Any],
    expected_reason: str,
) -> None:
    bo = _load_oracle("braid_oracle_gate_trips")
    fx = _write_gate_fixtures(tmp_path, **overrides)
    res = bo._check_local_inference_gate(**fx, now_ts=5000.0)
    assert res["ok"] is False
    assert res["fallback_reason"] == expected_reason


def test_ollama_adapter_happy_path_and_schema_validation(
    clean_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bo = _load_oracle("braid_oracle_ollama_ok")
    monkeypatch.setenv("WM_BRAID_ORACLE_ENABLE", "1")
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))

    seen_calls: list[tuple[str, dict[str, Any], float]] = []

    def fake_requester(url: str, body: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        seen_calls.append((url, body, timeout_s))
        return {
            "response": json.dumps(
                {
                    "goal": "Stage W2.2-B on-demand local inference",
                    "completed": ["Added pre-flight PSI/thermal gate"],
                    "next_actions": ["Run systemd-socket-proxyd smoke test"],
                    "blockers": [],
                }
            ),
            "prompt_eval_count": 42,
            "eval_count": 28,
        }

    oracle = bo.DefaultBraidOracle(
        backend="ollama",
        ollama_requester=fake_requester,
        gate_checker=lambda: {"ok": True, "fallback_reason": None, "elapsed_ms": 0.4},
    )
    res = oracle.shadow_crystal_update(
        bo.ShadowCrystalRequest(
            track="w22b",
            conv_id="conv-w22b",
            transcript_tail="Implemented gate",
        )
    )

    assert len(seen_calls) == 1
    url, body, timeout_s = seen_calls[0]
    assert url == "http://127.0.0.1:11434/api/generate"
    assert body["model"] == "gemma3:1b"
    assert body["keep_alive"] == 0
    assert body["stream"] is False
    assert body["format"] == "json"
    assert body["options"] == {"num_ctx": 2048, "num_predict": 256}
    assert timeout_s == 12.0

    assert res.ok is True
    assert res.backend == "ollama_local"
    assert res.model_id == "gemma3:1b"
    assert res.prov == "testimony"
    assert res.utf8_bytes <= 1600
    assert res.fallback_used is False
    assert res.cost_usd == 0.0
    assert res.trace_path is not None

    rec = json.loads(Path(res.trace_path).read_text(encoding="utf-8").strip())
    jsonschema.validate(instance=rec, schema=schema)
    assert rec["prov"] == "testimony"


def test_ollama_gate_trip_never_calls_endpoint_and_falls_back(
    clean_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bo = _load_oracle("braid_oracle_ollama_gate_trip")
    monkeypatch.setenv("WM_BRAID_ORACLE_ENABLE", "1")
    called = False

    def should_not_run(url: str, body: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        nonlocal called
        called = True
        return {}

    oracle = bo.DefaultBraidOracle(
        backend="ollama",
        ollama_requester=should_not_run,
        gate_checker=lambda: {"ok": False, "fallback_reason": "psi_io_gate", "elapsed_ms": 0.3},
    )
    res = oracle.weave(bo.WeaveRequest(track="w22b", mission="check gate short-circuit"))
    assert called is False
    assert res.ok is True
    assert res.backend == "deterministic_cpu"
    assert res.fallback_used is True
    assert res.fallback_reason == "psi_io_gate"
    assert res.prov == "deterministic"


@pytest.mark.parametrize(
    "exc_or_resp,expected_reason",
    [
        (socket.timeout("timed out"), "ollama_timeout"),
        (urllib.error.URLError("connection refused"), "ollama_connect_error"),
        (urllib.error.HTTPError("http://127.0.0.1:11434/api/generate", 503, "busy", {}, None), "ollama_http_503"),
        ({"response": "not-json-at-all"}, "schema_reject"),
        ({"response": json.dumps({"goal": "ok", "completed": ["x" * 1700], "next_actions": [], "blockers": []})}, "schema_reject"),
        ({"response": json.dumps({"goal": "claude-sonnet", "completed": [], "next_actions": [], "blockers": []})}, "schema_reject"),
    ],
)
def test_ollama_failure_modes_fallback_cleanly(
    clean_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    exc_or_resp: Any,
    expected_reason: str,
) -> None:
    bo = _load_oracle("braid_oracle_ollama_fail")
    monkeypatch.setenv("WM_BRAID_ORACLE_ENABLE", "1")

    def fake_requester(url: str, body: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        if isinstance(exc_or_resp, Exception):
            raise exc_or_resp
        return exc_or_resp

    oracle = bo.DefaultBraidOracle(
        backend="ollama",
        ollama_requester=fake_requester,
        gate_checker=lambda: {"ok": True, "fallback_reason": None, "elapsed_ms": 0.2},
    )
    res = oracle.shadow_crystal_update(
        bo.ShadowCrystalRequest(track="w22b", transcript_tail="fallback check")
    )
    assert res.backend == "deterministic_cpu"
    assert res.fallback_used is True
    assert res.fallback_reason == expected_reason
    if "claude-sonnet" in str(exc_or_resp):
        assert res.ok is False
        assert res.verifier_score["checks"]["zero_claude_ref"] is False
    else:
        assert res.ok is True
