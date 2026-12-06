#!/usr/bin/env python3
"""Braid v3.2 item (5) unit tests for wm-grok-fleet patch tool budget (140) & soft wrap-up warning (110)."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
FLEET_BIN = REPO_ROOT / "bin" / "wm-grok-fleet"


def _load_fleet_mod() -> ModuleType:
    prev = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        loader = importlib.machinery.SourceFileLoader("wm_grok_fleet_v32_budget_mod", str(FLEET_BIN))
        spec = importlib.util.spec_from_loader("wm_grok_fleet_v32_budget_mod", loader)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.dont_write_bytecode = prev


def _make_counting_stub_cursor(tmp_path: Path, count: int, capture_prompt: Path) -> Path:
    stub = tmp_path / f"stub_cursor_{count}"
    stub.write_text(
        f'''#!/usr/bin/env python3
import json
import sys
from pathlib import Path

args = sys.argv[1:]
prompt = args[-1] if args else ""
Path({str(capture_prompt)!r}).write_text(prompt, encoding="utf-8")

def emit(obj):
    print(json.dumps(obj), flush=True)

sid = "stub-v32-budget"
emit({{"type": "system", "subtype": "init", "session_id": sid, "model": "grok-4.7-high"}})
for idx in range({int(count)}):
    emit({{"type": "tool_call", "subtype": "started", "call_index": idx + 1, "session_id": sid}})
    emit({{"type": "tool_call", "subtype": "completed", "call_index": idx + 1, "session_id": sid}})
emit({{"type": "assistant", "message": {{"role": "assistant", "content": [{{"type": "text", "text": "done"}}]}}, "session_id": sid}})
emit({{
    "type": "result",
    "subtype": "success",
    "duration_ms": 100,
    "duration_api_ms": 90,
    "is_error": False,
    "result": "done",
    "session_id": sid,
    "usage": {{"inputTokens": 200, "cacheReadTokens": 0, "cacheWriteTokens": 0, "outputTokens": 50, "reasoningTokens": 20}},
}})
''',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    return stub


def test_patch_preset_budget_and_warn_threshold() -> None:
    gf = _load_fleet_mod()
    assert gf.FLEET_PRESETS["patch"]["max_tool_calls"] == 140
    assert gf._tool_budget_warn_at(140) == 110
    assert gf._tool_budget_warn_at(280) == 220
    assert gf._tool_budget_warn_at(120) == int(120 * 110 / 140)
    assert gf._tool_budget_warn_at(80) is None
    assert gf._tool_budget_warn_at(15) is None
    assert gf._tool_budget_warn_at(0) is None
    assert gf._tool_budget_warn_at(-1) is None


def test_soft_warn_at_110_emits_structured_event_without_aborting(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gf = _load_fleet_mod()
    captured_prompt = tmp_path / "prompt_115.txt"
    stub = _make_counting_stub_cursor(tmp_path, 115, captured_prompt)
    prompt_path = tmp_path / "p.txt"
    prompt_path.write_text("Apply small fix", encoding="utf-8")

    res = gf.exec_stream_worker(
        {
            "campaign_id": "c_v32_warn",
            "id": "j_115",
            "action": "ask",
            "model": "high",
            "cwd": str(tmp_path),
            "prompt_path": str(prompt_path),
        },
        attempt=1,
        cursor_bin=str(stub),
        artifact_dir=tmp_path / "artifacts",
        stall_timeout_sec=10,
        wall_timeout_sec=15,
        max_tool_calls=140,
    )

    err = capsys.readouterr().err
    assert res["ok"] is True
    assert res["tool_calls"] == 115
    assert res["tool_warn_at"] == 110
    assert res["tool_budget_warned"] is True

    sent_prompt = captured_prompt.read_text(encoding="utf-8")
    assert sent_prompt.startswith("[TOOL BUDGET: <= 140 tool calls.")
    assert "Begin edits by call 84" in sent_prompt
    assert "Soft wrap-up warning at call 110" in sent_prompt

    assert "[tool-budget-warn]" in err
    assert "tool_calls=110/140" in err

    stream_lines = [
        json.loads(line)
        for line in Path(res["stream_log_path"]).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    warn_events = [
        ev for ev in stream_lines if ev.get("type") == "fleet_warning" and ev.get("subtype") == "tool_budget_soft_wrap"
    ]
    assert len(warn_events) == 1
    assert warn_events[0]["tool_calls"] == 110
    assert warn_events[0]["warn_at"] == 110
    assert warn_events[0]["max_tool_calls"] == 140


def test_below_warn_threshold_does_not_emit_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gf = _load_fleet_mod()
    captured_prompt = tmp_path / "prompt_109.txt"
    stub = _make_counting_stub_cursor(tmp_path, 109, captured_prompt)
    prompt_path = tmp_path / "p.txt"
    prompt_path.write_text("Apply concise fix", encoding="utf-8")

    res = gf.exec_stream_worker(
        {
            "campaign_id": "c_v32_nowarn",
            "id": "j_109",
            "action": "ask",
            "model": "high",
            "cwd": str(tmp_path),
            "prompt_path": str(prompt_path),
        },
        attempt=1,
        cursor_bin=str(stub),
        artifact_dir=tmp_path / "artifacts",
        stall_timeout_sec=10,
        wall_timeout_sec=15,
        max_tool_calls=140,
    )

    err = capsys.readouterr().err
    assert res["ok"] is True
    assert res["tool_calls"] == 109
    assert res["tool_warn_at"] == 110
    assert res["tool_budget_warned"] is False
    assert "[tool-budget-warn]" not in err

    stream_lines = [
        json.loads(line)
        for line in Path(res["stream_log_path"]).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert not any(ev.get("type") == "fleet_warning" for ev in stream_lines)


def test_hard_abort_only_after_exceeding_140(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gf = _load_fleet_mod()
    captured_prompt = tmp_path / "prompt_145.txt"
    stub = _make_counting_stub_cursor(tmp_path, 145, captured_prompt)
    prompt_path = tmp_path / "p.txt"
    prompt_path.write_text("Runaway tool loop", encoding="utf-8")

    res = gf.exec_stream_worker(
        {
            "campaign_id": "c_v32_abort",
            "id": "j_145",
            "action": "ask",
            "model": "high",
            "cwd": str(tmp_path),
            "prompt_path": str(prompt_path),
        },
        attempt=1,
        cursor_bin=str(stub),
        artifact_dir=tmp_path / "artifacts",
        stall_timeout_sec=10,
        wall_timeout_sec=15,
        max_tool_calls=140,
    )

    err = capsys.readouterr().err
    assert res["ok"] is False
    assert res["tool_budget_warned"] is True
    assert res["tool_calls"] == 141
    assert "tool budget exceeded (141 > 140)" in (res["error"] or "")
    assert "[tool-budget-warn]" in err
