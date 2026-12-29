#!/usr/bin/env python3
"""Regression tests for Dec 8 AGY Efficiency remaining 3 gaps:
1. PreToolUse schedule() Anti-Poll Guard (Python + Rust wm-squeeze parity)
2. Untracked-session 190k Neon / 195k Hydrogen Pre-200k 2x Billing Cliff Alert (HUD + stop_telemetry)
3. wm-grok-fleet doctor auth check when cursor-agent prints 'Not logged in' with exit code 0
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
PRE_TOOL = KIT / "plugin" / "hooks" / "pre_tool_guard.py"
HUD_PY = KIT / "plugin" / "hooks" / "longevity_hud.py"
STOP_PY = KIT / "plugin" / "hooks" / "stop_telemetry.py"
GROK_FLEET = KIT / "bin" / "wm-grok-fleet"
WM_SQUEEZE_BIN = KIT / "tools" / "wm-squeeze" / "target" / "release" / "wm-squeeze"


def _make_transcript(path: Path, model: str, ctx_tok: int, cache_hit: float = 0.92) -> Path:
    cac = int(ctx_tok * cache_hit)
    unc = ctx_tok - cac
    rec = {
        "step_index": 20,
        "type": "PLANNER_RESPONSE",
        "model": model,
        "input_tokens": unc,
        "cache_read_tokens": cac,
        "output_tokens": 500,
        "created_at": "2026-12-08T21:00:00Z",
    }
    path.write_text(json.dumps(rec) + "\n", encoding="utf-8")
    return path


def _run_hook(cmd: list[str], payload: dict, env_extra: dict[str, str]) -> dict:
    env = os.environ.copy()
    env.update(env_extra)
    p = subprocess.run(cmd, input=json.dumps(payload), text=True, capture_output=True, env=env, timeout=15)
    assert p.returncode == 0, f"cmd={cmd} rc={p.returncode} stderr={p.stderr}"
    return json.loads(p.stdout or "{}")


def test_hooks_json_includes_schedule_matcher() -> None:
    hooks = json.loads((KIT / "plugin" / "hooks.json").read_text(encoding="utf-8"))
    matcher = hooks["data-loss-and-token-guard"]["PreToolUse"][0]["matcher"]
    assert "|schedule|" in f"|{matcher}|"


def test_schedule_anti_poll_guard_py_and_rust_parity(tmp_path: Path) -> None:
    tp_hi = _make_transcript(tmp_path / "hi.jsonl", "gemini-4-hydrogen-high", 65_000)
    tp_lo = _make_transcript(tmp_path / "lo.jsonl", "gemini-4-hydrogen-high", 32_000)

    runners = [("py", [sys.executable, "-S", "-B", str(PRE_TOOL)])]
    if WM_SQUEEZE_BIN.is_file():
        runners.append(("rust", [str(WM_SQUEEZE_BIN), "--pre-tool", "--py", str(PRE_TOOL)]))

    for label, cmd in runners:
        sdir = tmp_path / f"state_{label}"
        hdir = tmp_path / f"handoff_{label}"
        sdir.mkdir(parents=True, exist_ok=True)
        hdir.mkdir(parents=True, exist_ok=True)
        env = {"WM_HOOK_STATE_DIR": str(sdir), "WM_HANDOFF_CACHE_DIR": str(hdir)}

        # 1. >=120s at >=50k ctx -> immediately denied with bash waiter redirect
        out = _run_hook(
            cmd,
            {
                "conversationId": f"{label}-conv-long",
                "stepIdx": 10,
                "transcriptPath": str(tp_hi),
                "toolCall": {"name": "schedule", "args": {"DurationSeconds": 300, "Prompt": "check log"}},
            },
            env,
        )
        assert out.get("decision") == "deny", f"{label}: {out}"
        assert "[Schedule Anti-Poll Guard]" in out.get("reason", "")
        assert "while kill -0" in out.get("reason", "")

        # 2. <120s at >=50k ctx: 1st allowed, 2nd denied as repeated poll
        out1 = _run_hook(
            cmd,
            {
                "conversationId": f"{label}-conv-short",
                "stepIdx": 10,
                "transcriptPath": str(tp_hi),
                "toolCall": {"name": "schedule", "args": {"DurationSeconds": 60, "Prompt": "brief check"}},
            },
            env,
        )
        assert out1.get("decision") == "allow", f"{label}: {out1}"
        out2 = _run_hook(
            cmd,
            {
                "conversationId": f"{label}-conv-short",
                "stepIdx": 14,
                "transcriptPath": str(tp_hi),
                "toolCall": {"name": "schedule", "args": {"DurationSeconds": 60, "Prompt": "brief check 2"}},
            },
            env,
        )
        assert out2.get("decision") == "deny", f"{label}: {out2}"
        assert "repeated schedule() poll #2" in out2.get("reason", "")

        # 3. Standing IsDaemon=true cron -> allowed even at >=50k ctx
        out_daemon = _run_hook(
            cmd,
            {
                "conversationId": f"{label}-conv-daemon",
                "stepIdx": 10,
                "transcriptPath": str(tp_hi),
                "toolCall": {
                    "name": "schedule",
                    "args": {"CronExpression": "0 9 * * *", "IsDaemon": True, "Prompt": "morning digest"},
                },
            },
            env,
        )
        assert out_daemon.get("decision") == "allow", f"{label}: {out_daemon}"

        # 4. Below 50k ctx: 1st & 2nd >=120s allowed, 3rd denied as repeated poll loop
        for idx, exp in [(1, "allow"), (2, "allow"), (3, "deny")]:
            res = _run_hook(
                cmd,
                {
                    "conversationId": f"{label}-conv-lo",
                    "stepIdx": 10 + idx * 5,
                    "transcriptPath": str(tp_lo),
                    "toolCall": {"name": "schedule", "args": {"DurationSeconds": 300, "Prompt": "loop"}},
                },
                env,
            )
            assert res.get("decision") == exp, f"{label} #{idx}: {res}"

        # 5. Opt-out via WM_SCHEDULE_POLL_GUARD_OFF=1
        out_opt = _run_hook(
            cmd,
            {
                "conversationId": f"{label}-conv-opt",
                "stepIdx": 10,
                "transcriptPath": str(tp_hi),
                "toolCall": {"name": "schedule", "args": {"DurationSeconds": 360, "Prompt": "manual"}},
            },
            {**env, "WM_SCHEDULE_POLL_GUARD_OFF": "1"},
        )
        assert out_opt.get("decision") == "allow", f"{label}: {out_opt}"

        # 6. Event-driven short timer (TimerCondition != "never" and DurationSeconds < 120) allowed repeatedly
        for idx in range(3):
            out_ev = _run_hook(
                cmd,
                {
                    "conversationId": f"{label}-conv-ev",
                    "stepIdx": 10 + idx * 2,
                    "transcriptPath": str(tp_hi),
                    "toolCall": {
                        "name": "schedule",
                        "args": {"DurationSeconds": 60, "TimerCondition": "any", "Prompt": "wake on msg"},
                    },
                },
                env,
            )
            assert out_ev.get("decision") == "allow", f"{label} ev#{idx}: {out_ev}"


def test_untracked_pre200k_cliff_alert_hud_py_and_rust(tmp_path: Path) -> None:
    wf = tmp_path / "waterfall"
    wf.mkdir()
    runners = [("py", [sys.executable, "-S", "-B", str(HUD_PY)])]
    if WM_SQUEEZE_BIN.is_file():
        runners.append(("rust", [str(WM_SQUEEZE_BIN), "--hud"]))

    for label, cmd in runners:
        sdir = tmp_path / f"hud_state_{label}"
        hdir = tmp_path / f"hud_cache_{label}"
        sdir.mkdir(parents=True, exist_ok=True)
        hdir.mkdir(parents=True, exist_ok=True)
        env = {
            "WM_HOOK_STATE_DIR": str(sdir),
            "WM_HANDOFF_CACHE_DIR": str(hdir),
            "WM_WATERFALL_ROOT": str(wf),
            "WM_VALVE_TRACK": "",
        }

        # Untracked Neon at 192k -> fires crisp Pre-200k 2x Billing Cliff alert even after 135k
        tp_n1 = _make_transcript(tmp_path / f"n1_{label}.jsonl", "gemini-4-neon-high", 140_000)
        _run_hook(cmd, {"conversationId": f"d5c8075a-{label}", "invocationNum": 1, "transcriptPath": str(tp_n1)}, env)
        tp_n2 = _make_transcript(tmp_path / f"n2_{label}.jsonl", "gemini-4-neon-high", 192_000)
        out_n = _run_hook(
            cmd, {"conversationId": f"d5c8075a-{label}", "invocationNum": 2, "transcriptPath": str(tp_n2)}, env
        )
        steps = out_n.get("injectSteps") or []
        assert steps, f"{label}: expected Pre-200k HUD alert on untracked 192k Neon, got {out_n}"
        md = steps[0]["systemMessage"]["metadata"].get("user_markdown", "")
        sys_msg = steps[0]["systemMessage"].get("systemMessage", "")
        assert "Pre-200k 2× Billing Cliff" in md and "UNTRACKED" in md, f"{label}: {md}"
        assert "PRE-200K UNTRACKED" in sys_msg, f"{label}: {sys_msg}"

        # Untracked Hydrogen at 196k -> fires Pre-200k 2x Billing Cliff alert before 200k
        tp_h = _make_transcript(tmp_path / f"h_{label}.jsonl", "gemini-4-hydrogen-high", 196_000)
        out_h = _run_hook(
            cmd, {"conversationId": f"hyd196-{label}", "invocationNum": 1, "transcriptPath": str(tp_h)}, env
        )
        md_h = (out_h.get("injectSteps") or [{}])[0].get("systemMessage", {}).get("metadata", {}).get("user_markdown", "")
        assert "Pre-200k 2× Billing Cliff" in md_h and "Hydrogen" in md_h and "UNTRACKED" in md_h, f"{label}: {md_h}"


def test_stop_telemetry_emits_untracked_pre200k_alert(tmp_path: Path) -> None:
    wf = tmp_path / "wf_stop"
    wf.mkdir()
    tp = _make_transcript(tmp_path / "neon192.jsonl", "gemini-4-neon-high", 192_000)
    env = {
        "WM_HOOK_STATE_DIR": str(tmp_path / "st"),
        "WM_HANDOFF_CACHE_DIR": str(tmp_path / "hc"),
        "WM_WATERFALL_ROOT": str(wf),
        "WM_VALVE_REQUIRE_TRACK": "1",
        "WM_VALVE_TRACK": "",
        "WM_AGY_TELEM_PATH": str(tmp_path / "telem.jsonl"),
    }
    out = _run_hook(
        [sys.executable, "-S", "-B", str(STOP_PY)],
        {
            "conversationId": "untracked-human-9999-test",
            "transcriptPath": str(tp),
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "cwd": str(tmp_path),
        },
        env,
    )
    assert out.get("decision") == "allow"
    assert "Pre-200k 2× Billing Cliff" in out.get("systemMessage", "")
    assert "UNTRACKED" in out.get("systemMessage", "")


def test_grok_fleet_doctor_detects_logged_out_cursor_agent(tmp_path: Path) -> None:
    fake_ca = tmp_path / "cursor-agent"
    fake_ca.write_text(
        "#!/usr/bin/env bash\n"
        'if [ "$1" = "--version" ]; then echo "2026.12.04-fake"; exit 0; fi\n'
        'if [ "$1" = "status" ]; then echo "Not logged in"; exit 0; fi\n'
        "exit 0\n",
        encoding="utf-8",
    )
    fake_ca.chmod(0o755)
    p = subprocess.run(
        [sys.executable, str(GROK_FLEET), "doctor", "--cursor-bin", str(fake_ca), "--fast", "--json"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert p.returncode == 1, f"expected rc=1 when Not logged in, got rc={p.returncode} out={p.stdout}"
    rep = json.loads(p.stdout)
    assert rep["auth_ok"] is False
    assert rep["ok"] is False
    assert any("cursor-agent login" in h for h in rep.get("hints", []))
