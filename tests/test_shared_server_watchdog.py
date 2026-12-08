#!/usr/bin/env python3
"""Tests for opt-in AGY_ENABLE_SHARED_SERVER=1 support, bin/wm-shared-server, and RSS watchdog hooks."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

KIT = Path(__file__).resolve().parents[1]
BIN = KIT / "bin" / "wm-shared-server"
SESSION_START_HOOK = KIT / "plugin" / "hooks" / "session_start_brief.py"
LONGEVITY_HUD_HOOK = KIT / "plugin" / "hooks" / "longevity_hud.py"
DOC_PATH = KIT / "docs" / "SHARED_SERVER.md"


def _make_fake_proc(proc_root: Path, entries: list[tuple[int, str, list[str], int]]) -> None:
    """Create synthetic Linux /proc/<pid>/{comm,cmdline,statm,status} entries (RSS in MiB)."""
    page_size = os.sysconf("SC_PAGESIZE")
    proc_root.mkdir(parents=True, exist_ok=True)
    for pid, comm, argv, rss_mb in entries:
        pdir = proc_root / str(pid)
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "comm").write_text(comm + "\n", encoding="utf-8")
        (pdir / "cmdline").write_bytes(b"\x00".join(a.encode("utf-8") for a in argv) + b"\x00")
        rss_kb = int(rss_mb * 1024)
        rss_pages = int((rss_kb * 1024) // page_size)
        (pdir / "statm").write_text(f"{rss_pages * 2} {rss_pages} 100 10 0 100 0\n", encoding="utf-8")
        (pdir / "status").write_text(f"Name:\t{comm}\nVmRSS:\t{rss_kb} kB\n", encoding="utf-8")


def _base_env(tmp_path: Path, proc_root: Path | None = None) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "XDG_CACHE_HOME": str(tmp_path / ".cache"),
        "XDG_STATE_HOME": str(tmp_path / ".local" / "state"),
        "WM_SQUEEZE_NO_STATS": "1",
    }
    if proc_root is not None:
        env["WM_PROC_ROOT"] = str(proc_root)
    return env


def test_wm_shared_server_status_filters_and_reports(tmp_path: Path) -> None:
    proc_root = tmp_path / "proc"
    _make_fake_proc(
        proc_root,
        [
            (1001, "language_server", ["/opt/antigravity/bin/language_server", "--override_ide_name", "antigravity"], 600),
            (1002, "agy", ["agy", "shared-server", "--port", "0"], 300),
            # Should be ignored: Electron renderer, unrelated LS, interactive CLI, transient help
            (1003, "antigravity", ["/opt/antigravity/antigravity", "--type=renderer"], 950),
            (1004, "language_server", ["/usr/bin/language_server_rust"], 500),
            (1005, "agy", ["agy"], 180),
            (1006, "agy", ["agy", "--help"], 50),
        ],
    )
    env = _base_env(tmp_path, proc_root)
    res = subprocess.run([sys.executable, "-S", str(BIN), "status", "--json"], capture_output=True, text=True, env=env, check=False)
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout)
    assert data["enabled"] is False
    assert data["env_enabled"] is False
    assert data["profile_enabled"] is False
    assert data["count"] == 2
    assert {p["pid"] for p in data["processes"]} == {1001, 1002}
    assert data["total_rss_mb"] == pytest.approx(900.0, abs=1.0)
    assert data["max_rss_mb"] == pytest.approx(600.0, abs=1.0)
    assert data["health"] == "ok"

    # With AGY_ENABLE_SHARED_SERVER=1
    env["AGY_ENABLE_SHARED_SERVER"] = "1"
    res2 = subprocess.run([sys.executable, "-S", str(BIN), "status", "--json"], capture_output=True, text=True, env=env, check=False)
    assert res2.returncode == 0
    data2 = json.loads(res2.stdout)
    assert data2["enabled"] is True
    assert data2["env_enabled"] is True


def test_wm_shared_server_rss_check_exit_codes(tmp_path: Path) -> None:
    proc_root = tmp_path / "proc"
    _make_fake_proc(
        proc_root,
        [
            (2001, "language_server", ["/opt/antigravity/language_server", "--app_data_dir", "antigravity"], 1500),
            (2002, "agy-server", ["agy-server", "--shared"], 700),
        ],
    )
    env = _base_env(tmp_path, proc_root)

    # Total ~2200 MiB, max ~1500 MiB:
    # 1) ok when warn=2500 crit=4000
    r_ok = subprocess.run(
        [sys.executable, "-S", str(BIN), "rss-check", "--warn-mb", "2500", "--crit-mb", "4000", "--json"],
        capture_output=True, text=True, env=env, check=False,
    )
    assert r_ok.returncode == 0
    assert json.loads(r_ok.stdout)["health"] == "ok"

    # 2) warn when default warn=2048 crit=4096 (2200 >= 2048)
    r_warn = subprocess.run(
        [sys.executable, "-S", str(BIN), "rss-check", "--json"],
        capture_output=True, text=True, env=env, check=False,
    )
    assert r_warn.returncode == 1
    assert json.loads(r_warn.stdout)["health"] == "warn"

    # 3) critical when crit=2100
    r_crit = subprocess.run(
        [sys.executable, "-S", str(BIN), "rss-check", "--warn-mb", "1024", "--crit-mb", "2100", "--json"],
        capture_output=True, text=True, env=env, check=False,
    )
    assert r_crit.returncode == 2
    assert json.loads(r_crit.stdout)["health"] == "critical"


def test_wm_shared_server_doctor_with_agy_versions_and_missing(tmp_path: Path) -> None:
    proc_root = tmp_path / "proc"
    _make_fake_proc(proc_root, [])

    # 1) agy 1.5.25 present
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_agy = fake_bin / "agy"
    fake_agy.write_text("#!/bin/sh\necho '1.5.25'\n", encoding="utf-8")
    fake_agy.chmod(0o755)
    env = _base_env(tmp_path, proc_root)
    env["WM_AGY_BIN"] = str(fake_agy)
    env["AGY_ENABLE_SHARED_SERVER"] = "1"
    r1 = subprocess.run([sys.executable, "-S", str(BIN), "doctor", "--json"], capture_output=True, text=True, env=env, check=False)
    assert r1.returncode == 0
    d1 = json.loads(r1.stdout)
    assert d1["agy"]["found"] is True
    assert d1["agy"]["version"] == "1.5.25"
    assert d1["agy"]["supports_shared_server"] is True
    assert d1["ok"] is True

    # 2) older agy 1.5.20
    fake_agy.write_text("#!/bin/sh\necho '1.5.20'\n", encoding="utf-8")
    r2 = subprocess.run([sys.executable, "-S", str(BIN), "doctor", "--json"], capture_output=True, text=True, env=env, check=False)
    d2 = json.loads(r2.stdout)
    assert d2["agy"]["supports_shared_server"] is False
    assert d2["ok"] is False
    assert any("1.5.25" in rec for rec in d2["recommendations"])

    # 3) missing agy (safe fail-open)
    env_missing = _base_env(tmp_path, proc_root)
    env_missing["PATH"] = str(tmp_path / "empty_bin")
    r3 = subprocess.run([sys.executable, "-S", str(BIN), "doctor", "--json"], capture_output=True, text=True, env=env_missing, check=False)
    assert r3.returncode == 0
    d3 = json.loads(r3.stdout)
    assert d3["agy"]["found"] is False
    assert d3["ok"] is False


def test_wm_shared_server_snippet_apply_rollback_never_touches_bashrc(tmp_path: Path) -> None:
    bashrc = tmp_path / ".bashrc"
    bashrc_orig = "# existing bashrc\nexport FOO=bar\n"
    bashrc.write_text(bashrc_orig, encoding="utf-8")
    managed = tmp_path / ".config" / "whitemagic" / "agy_shared_server.env"
    env = _base_env(tmp_path)

    # Plain snippet prints opt-in and rollback
    r_print = subprocess.run([sys.executable, "-S", str(BIN), "snippet"], capture_output=True, text=True, env=env, check=False)
    assert r_print.returncode == 0
    assert "export AGY_ENABLE_SHARED_SERVER=1" in r_print.stdout
    assert "unset AGY_ENABLE_SHARED_SERVER" in r_print.stdout
    assert not managed.exists()

    # --apply --dry-run does not write managed file or bashrc
    r_dry = subprocess.run([sys.executable, "-S", str(BIN), "snippet", "--apply", "--dry-run"], capture_output=True, text=True, env=env, check=False)
    assert r_dry.returncode == 0
    assert "agy_shared_server.env" in r_dry.stdout
    assert not managed.exists()
    assert bashrc.read_text(encoding="utf-8") == bashrc_orig

    # --apply writes only managed file
    r_app = subprocess.run([sys.executable, "-S", str(BIN), "snippet", "--apply"], capture_output=True, text=True, env=env, check=False)
    assert r_app.returncode == 0
    assert managed.is_file()
    assert "export AGY_ENABLE_SHARED_SERVER=1" in managed.read_text(encoding="utf-8")
    assert bashrc.read_text(encoding="utf-8") == bashrc_orig

    # status sees profile_enabled=True
    r_st = subprocess.run([sys.executable, "-S", str(BIN), "status", "--json"], capture_output=True, text=True, env=env, check=False)
    assert json.loads(r_st.stdout)["profile_enabled"] is True

    # --rollback updates managed file to unset, leaves bashrc untouched
    r_rb = subprocess.run([sys.executable, "-S", str(BIN), "snippet", "--rollback"], capture_output=True, text=True, env=env, check=False)
    assert r_rb.returncode == 0
    assert "unset AGY_ENABLE_SHARED_SERVER" in managed.read_text(encoding="utf-8")
    assert bashrc.read_text(encoding="utf-8") == bashrc_orig
    r_st2 = subprocess.run([sys.executable, "-S", str(BIN), "status", "--json"], capture_output=True, text=True, env=env, check=False)
    assert json.loads(r_st2.stdout)["profile_enabled"] is False


def test_session_start_brief_shared_ls_zero_overhead_and_alerts(tmp_path: Path) -> None:
    pf = tmp_path / "PREFLIGHT.md"
    pf.write_text("# Header\n> Release: test\n", encoding="utf-8")
    proc_empty = tmp_path / "proc_empty"
    proc_healthy = tmp_path / "proc_healthy"
    proc_warn = tmp_path / "proc_warn"
    _make_fake_proc(proc_empty, [])
    _make_fake_proc(proc_healthy, [(3001, "language_server", ["/opt/antigravity/language_server", "--override_ide_name", "antigravity"], 512)])
    _make_fake_proc(proc_warn, [(3002, "language_server", ["/opt/antigravity/language_server", "--override_ide_name", "antigravity"], 2400)])

    def _run_start(proc_root: Path, extra: dict[str, str] | None = None) -> str:
        env = {
            **_base_env(tmp_path, proc_root),
            "WM_PREFLIGHT_PATH": str(pf),
            "WM_SIM_LEDGER": str(tmp_path / "none_sim.jsonl"),
            "WM_DREAM_DIGEST": str(tmp_path / "none_dream.md"),
            "WM_SESSION_START_SKIP_GEN3": "1",
            "WM_SESSION_START_SKIP_WATERFALL": "1",
            "WM_SESSION_START_SKIP_DISCOVERIES": "1",
        }
        if extra:
            env.update(extra)
        p = subprocess.run(
            [sys.executable, "-S", "-B", str(SESSION_START_HOOK)],
            input=json.dumps({"conversationId": "ss-ls-test"}),
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        assert p.returncode == 0, p.stderr
        d = json.loads(p.stdout)
        return d["injectSteps"][0]["systemMessage"]["systemMessage"]

    msg_empty = _run_start(proc_empty)
    msg_healthy_off = _run_start(proc_healthy)
    # 0-byte overhead when off & healthy
    assert msg_healthy_off == msg_empty
    assert "SharedLS" not in msg_healthy_off

    # Active flag surfaces compact SharedLS token
    msg_on = _run_start(proc_healthy, {"AGY_ENABLE_SHARED_SERVER": "1"})
    assert "SharedLS: on (RSS 512 MiB)" in msg_on
    assert len(msg_on.encode("utf-8")) <= 1450

    # High RSS surfaces WARN even when AGY_ENABLE_SHARED_SERVER is unset
    msg_warn = _run_start(proc_warn)
    assert "SharedLS RSS WARN: 2400 MiB" in msg_warn
    assert len(msg_warn.encode("utf-8")) <= 1450


def test_longevity_hud_vitals_fields_and_rss_warn(tmp_path: Path) -> None:
    proc_healthy = tmp_path / "proc_h"
    proc_warn = tmp_path / "proc_w"
    _make_fake_proc(proc_healthy, [(4001, "language_server", ["/opt/antigravity/language_server", "--override_ide_name", "antigravity"], 640)])
    _make_fake_proc(proc_warn, [(4002, "language_server", ["/opt/antigravity/language_server", "--override_ide_name", "antigravity"], 2500)])

    tr = tmp_path / ".gemini" / "antigravity" / "brain" / "hud-rss-1" / ".system_generated" / "logs" / "transcript.jsonl"
    tr.parent.mkdir(parents=True)
    tr.write_text(
        json.dumps({"type": "PLANNER_RESPONSE", "input_tokens": 5000, "cache_read_tokens": 45000, "model": "gemini-4-hydrogen-high", "step_index": 1}) + "\n",
        encoding="utf-8",
    )

    hdir = tmp_path / "handoff_cache"
    sdir = tmp_path / "hook_state"
    env_h = {
        **_base_env(tmp_path, proc_healthy),
        "WM_HANDOFF_CACHE_DIR": str(hdir),
        "WM_HOOK_STATE_DIR": str(sdir),
        "AGY_ENABLE_SHARED_SERVER": "1",
    }
    p1 = subprocess.run(
        [sys.executable, "-S", "-B", str(LONGEVITY_HUD_HOOK)],
        input=json.dumps({"conversationId": "hud-rss-conv-1", "transcriptPath": str(tr), "invocationNum": 1}),
        capture_output=True, text=True, env=env_h, check=False,
    )
    assert p1.returncode == 0, p1.stderr
    assert json.loads(p1.stdout) == {}
    v_global = json.loads((hdir / "vitals.json").read_text(encoding="utf-8"))
    v_conv = json.loads((hdir / "vitals_hud-rss-conv-1.json").read_text(encoding="utf-8"))
    for v in (v_global, v_conv):
        assert v["ls_rss_mb"] == pytest.approx(640.0, abs=1.0)
        assert v["shared_server_enabled"] is True

    # Append turn + cross RSS warn threshold -> emits [LS RSS WARN: 2500 MiB] suffix
    tr.write_text(
        tr.read_text(encoding="utf-8")
        + json.dumps({"type": "PLANNER_RESPONSE", "input_tokens": 5000, "cache_read_tokens": 125000, "model": "gemini-4-hydrogen-high", "step_index": 2}) + "\n",
        encoding="utf-8",
    )
    env_w = {
        **_base_env(tmp_path, proc_warn),
        "WM_HANDOFF_CACHE_DIR": str(hdir),
        "WM_HOOK_STATE_DIR": str(sdir),
    }
    p2 = subprocess.run(
        [sys.executable, "-S", "-B", str(LONGEVITY_HUD_HOOK)],
        input=json.dumps({"conversationId": "hud-rss-conv-1", "transcriptPath": str(tr), "invocationNum": 2}),
        capture_output=True, text=True, env=env_w, check=False,
    )
    assert p2.returncode == 0
    out2 = json.loads(p2.stdout)
    um = out2["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
    assert "[LS RSS WARN: 2500 MiB]" in um
    v2 = json.loads((hdir / "vitals.json").read_text(encoding="utf-8"))
    assert v2["ls_rss_mb"] == pytest.approx(2500.0, abs=1.0)
    assert v2["shared_server_enabled"] is False


def test_doc_and_no_banned_policy_terms() -> None:
    assert DOC_PATH.is_file()
    doc_txt = DOC_PATH.read_text(encoding="utf-8")
    assert "AGY_ENABLE_SHARED_SERVER=1" in doc_txt
    assert "WM_AGY_RSS_WARN_MB" in doc_txt
    assert "WM_AGY_RSS_CRIT_MB" in doc_txt
    banned = ("claude-", "anthropic", "corrigibility", "lightcone", "lesswrong", "effective altruism")
    for p in (BIN, DOC_PATH, SESSION_START_HOOK, LONGEVITY_HUD_HOOK):
        low = p.read_text(encoding="utf-8").lower()
        for term in banned:
            assert term not in low, f"banned term {term!r} in {p}"
