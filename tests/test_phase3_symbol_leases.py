#!/usr/bin/env python3
"""Phase 3 tests: AST symbol leases (WM_SWARM_ALLOWED_SYMBOLS) & dispatch-envelope-v1."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

KIT = Path(__file__).resolve().parents[1]
BOOT = KIT / "bin" / "wm-swarm-boot"
PRE_TOOL_GUARD = KIT / "plugin" / "hooks" / "pre_tool_guard.py"


def _load_boot_module():
    loader = importlib.machinery.SourceFileLoader("wm_swarm_boot", str(BOOT))
    spec = importlib.util.spec_from_loader("wm_swarm_boot", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


_CODEGRAPH_STUB = """#!/usr/bin/env python3
import sys

sym = sys.argv[2] if len(sys.argv) > 2 else ""
defs = {
    "func_alpha": "- [fn] `func_alpha` @ `src/mod.py:L10-L30` :: def func_alpha():",
    "func_beta": "- [fn] `func_beta` @ `src/mod.py:L40-L60` :: def func_beta():",
    "func_overlap": "- [fn] `func_overlap` @ `src/mod.py:L25-L45` :: def func_overlap():",
    "helper_x": "- [fn] `helper_x` @ `src/other.py:L5-L20` :: def helper_x():",
}
if sym in defs:
    print(f"# Definitions matching `{sym}` (1 exact)")
    print(defs[sym])
    sys.exit(0)
print(f"# Definitions matching `{sym}` (0 exact)")
sys.exit(0)
"""


def _stub_bin_env(tmp_path: Path, *, with_codegraph: bool = True, fail_codegraph: bool = False) -> dict[str, str]:
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir(exist_ok=True)
    sim = bin_dir / "wm-sim"
    sim.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    sim.chmod(0o755)
    if with_codegraph:
        cg = bin_dir / "wm-codegraph"
        if fail_codegraph:
            cg.write_text("#!/bin/sh\nexit 2\n", encoding="utf-8")
        else:
            cg.write_text(_CODEGRAPH_STUB, encoding="utf-8")
        cg.chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}" if with_codegraph else "/usr/bin:/bin"
    return env


def _run_boot(tmp_path: Path, lanes: list[dict], *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    edict = tmp_path / "edict.json"
    edict.write_text(
        json.dumps({"edict_id": "phase3-test-wave", "goal": "Verify AST symbol leases", "lanes": lanes}),
        encoding="utf-8",
    )
    out_dir = tmp_path / "out"
    return subprocess.run(
        [
            sys.executable,
            str(BOOT),
            "--edict",
            str(edict),
            "--repo",
            str(KIT),
            "--out-dir",
            str(out_dir),
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        cwd=str(KIT),
        env=env or _stub_bin_env(tmp_path),
        check=False,
    )


def _run_pre_tool(payload: dict, env_overrides: dict[str, str] | None = None, *, path_env: str | None = None) -> dict:
    env = os.environ.copy()
    for k in (
        "WM_AGY_BENCH_VANILLA",
        "WM_ALLOW_JJ_PUSH",
        "WM_ALLOW_RO_MCP_MUTATION",
        "RED_LANE",
        "WM_READ_ONLY",
        "WM_SWARM_ALLOWED_PATHS",
        "WM_SWARM_ALLOWED_SYMBOLS",
        "WM_SWARM_SYMBOL_SPANS",
        "WM_SWARM_LANE",
    ):
        env.pop(k, None)
    env["WM_TRICAMERAL_AMBIENT_OFF"] = "1"
    env["WM_SECRET_PREFLIGHT_OFF"] = "1"
    env["WM_CITADEL_IOC_OFF"] = "1"
    env["WM_MCP_CONFIG_PATH"] = "/nonexistent/mcp_config.json"
    if path_env is not None:
        env["PATH"] = path_env
    if env_overrides:
        env.update(env_overrides)
    proc = subprocess.run(
        [sys.executable, "-S", "-B", str(PRE_TOOL_GUARD)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        cwd=str(KIT),
        timeout=5,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    return json.loads(proc.stdout or "{}")


def test_parse_symbol_leases_formats() -> None:
    boot = _load_boot_module()
    parsed = boot.parse_symbol_leases(
        "plugin/hooks/pre_tool_guard.py::[_check_jj_git_push_guard,check_bash]; src/other.py::[helper_x]"
    )
    assert parsed == {
        "plugin/hooks/pre_tool_guard.py": ["_check_jj_git_push_guard", "check_bash"],
        "src/other.py": ["helper_x"],
    }
    parsed_comma = boot.parse_symbol_leases(
        "src/mod.py::[func_alpha,func_beta], src/other.py::[helper_x]"
    )
    assert parsed_comma == {
        "src/mod.py": ["func_alpha", "func_beta"],
        "src/other.py": ["helper_x"],
    }
    with pytest.raises(ValueError):
        boot.parse_symbol_leases("src/mod.py::[func_alpha")
    with pytest.raises(ValueError):
        boot.parse_symbol_leases("missing_colons")


def test_boot_allows_disjoint_symbol_leases_on_shared_file(tmp_path: Path) -> None:
    lanes = [
        {
            "name": "soldier-alpha",
            "role": "soldier",
            "scope_paths": ["src/mod.py"],
            "scope_symbols": "src/mod.py::[func_alpha]",
            "verify_cmd": "pytest -q",
        },
        {
            "name": "soldier-beta",
            "role": "soldier",
            "scope_paths": ["src/mod.py"],
            "scope_symbols": ["src/mod.py::[func_beta]"],
            "verify_cmd": "pytest -q",
        },
    ]
    proc = _run_boot(tmp_path, lanes)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    summary = json.loads(proc.stdout)
    assert summary["ok"] is True
    assert summary["lanes"][0]["wm_swarm_allowed_symbols"] == "src/mod.py::[func_alpha]"
    assert summary["lanes"][0]["symbol_spans"] == {"src/mod.py": {"func_alpha": [[10, 30]]}}
    assert summary["lanes"][1]["wm_swarm_allowed_symbols"] == "src/mod.py::[func_beta]"
    assert summary["lanes"][1]["symbol_spans"] == {"src/mod.py": {"func_beta": [[40, 60]]}}


def test_boot_fails_closed_on_overlapping_symbol_spans(tmp_path: Path) -> None:
    lanes = [
        {
            "name": "soldier-alpha",
            "role": "soldier",
            "scope_paths": ["src/mod.py"],
            "scope_symbols": "src/mod.py::[func_alpha]",
            "verify_cmd": "true",
        },
        {
            "name": "soldier-overlap",
            "role": "soldier",
            "scope_paths": ["src/mod.py"],
            "scope_symbols": "src/mod.py::[func_overlap]",
            "verify_cmd": "true",
        },
    ]
    proc = _run_boot(tmp_path, lanes)
    assert proc.returncode == 2
    err = json.loads(proc.stdout)
    assert err["ok"] is False
    assert any("Symbol span overlap" in c for c in err["conflicts"])


def test_boot_fails_closed_when_only_one_lane_has_symbol_lease(tmp_path: Path) -> None:
    lanes = [
        {
            "name": "soldier-alpha",
            "role": "soldier",
            "scope_paths": ["src/mod.py"],
            "scope_symbols": "src/mod.py::[func_alpha]",
            "verify_cmd": "true",
        },
        {
            "name": "soldier-whole-file",
            "role": "soldier",
            "scope_paths": ["src/mod.py"],
            "verify_cmd": "true",
        },
    ]
    proc = _run_boot(tmp_path, lanes)
    assert proc.returncode == 2


def test_boot_fails_closed_on_unresolved_symbol_or_codegraph_error(tmp_path: Path) -> None:
    lanes = [
        {
            "name": "soldier-missing",
            "role": "soldier",
            "scope_paths": ["src/mod.py"],
            "scope_symbols": "src/mod.py::[does_not_exist]",
            "verify_cmd": "true",
        }
    ]
    proc = _run_boot(tmp_path, lanes)
    assert proc.returncode == 2

    lanes_ok = [
        {
            "name": "soldier-alpha",
            "role": "soldier",
            "scope_paths": ["src/mod.py"],
            "scope_symbols": "src/mod.py::[func_alpha]",
            "verify_cmd": "true",
        }
    ]
    proc_fail = _run_boot(tmp_path, lanes_ok, env=_stub_bin_env(tmp_path, fail_codegraph=True))
    assert proc_fail.returncode == 2


def test_pre_tool_guard_symbol_lease_enforcement(tmp_path: Path) -> None:
    env_base = _stub_bin_env(tmp_path)
    lease_env = {
        "WM_SWARM_LANE": "soldier-alpha",
        "WM_SWARM_ALLOWED_PATHS": "src/mod.py",
        "WM_SWARM_ALLOWED_SYMBOLS": "src/mod.py::[func_alpha]",
    }

    # Allow apply_edits inside func_alpha (L10-L30)
    ok_apply = _run_pre_tool(
        {
            "toolCall": {
                "name": "apply_edits",
                "args": {
                    "edits": [
                        {"path": "src/mod.py", "startLine": 12, "endLine": 20, "newText": "pass"}
                    ]
                },
            }
        },
        lease_env,
        path_env=env_base["PATH"],
    )
    assert ok_apply["decision"] == "allow", ok_apply

    # Deny apply_edits outside func_alpha (L40-L50 is func_beta)
    bad_apply = _run_pre_tool(
        {
            "toolCall": {
                "name": "apply_edits",
                "args": {
                    "edits": [
                        {"path": "src/mod.py", "startLine": 40, "endLine": 50, "newText": "pass"}
                    ]
                },
            }
        },
        lease_env,
        path_env=env_base["PATH"],
    )
    assert bad_apply["decision"] == "deny"
    assert "outside leased symbol spans" in bad_apply["reason"]

    # Deny apply_edits missing line bounds
    no_bounds_apply = _run_pre_tool(
        {
            "toolCall": {
                "name": "apply_edits",
                "args": {"edits": [{"path": "src/mod.py", "newText": "pass"}]},
            }
        },
        lease_env,
        path_env=env_base["PATH"],
    )
    assert no_bounds_apply["decision"] == "deny"
    assert "line bounds" in no_bounds_apply["reason"].lower()

    # Allow edit_file inside span, deny outside span, deny missing bounds
    ok_edit = _run_pre_tool(
        {
            "toolCall": {
                "name": "edit_file",
                "args": {"Path": "src/mod.py", "StartLine": 10, "EndLine": 30, "Replacement": "x"},
            }
        },
        lease_env,
        path_env=env_base["PATH"],
    )
    assert ok_edit["decision"] == "allow", ok_edit

    bad_edit = _run_pre_tool(
        {
            "toolCall": {
                "name": "edit_file",
                "args": {"Path": "src/mod.py", "StartLine": 5, "EndLine": 15, "Replacement": "x"},
            }
        },
        lease_env,
        path_env=env_base["PATH"],
    )
    assert bad_edit["decision"] == "deny"

    no_bounds_edit = _run_pre_tool(
        {
            "toolCall": {
                "name": "edit_file",
                "args": {"Path": "src/mod.py", "Replacement": "x"},
            }
        },
        lease_env,
        path_env=env_base["PATH"],
    )
    assert no_bounds_edit["decision"] == "deny"


def test_dispatch_envelope_v1_offset0_prefix_and_tail_delta(tmp_path: Path) -> None:
    boot = _load_boot_module()
    lanes = [
        {
            "name": "soldier-alpha",
            "role": "soldier",
            "scope_paths": ["src/mod.py"],
            "scope_symbols": "src/mod.py::[func_alpha]",
            "verify_cmd": "pytest -q",
        },
        {
            "name": "soldier-beta",
            "role": "soldier",
            "scope_paths": ["src/mod.py"],
            "scope_symbols": "src/mod.py::[func_beta]",
            "verify_cmd": "pytest -q",
        },
    ]
    proc = _run_boot(tmp_path, lanes)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    brief = (tmp_path / "out" / "officer_brief.md").read_text(encoding="utf-8")

    # Byte offset 0 must start with dispatch-envelope-v1 YAML header
    assert brief.startswith('---\nschema: "dispatch-envelope-v1"\n')
    assert 'wave_id: "phase3-test-wave"' in brief
    assert 'policy: ["NO_CLAUDE=1", "ZERO_EA=1", "NO_GROK=1", "ZERO_DATA_LOSS=1", "WM_ACTUATION=0"]' in brief
    assert 'capability: "WRITE_LEASE"' in brief
    assert 'sandbox: "landlock-default"' in brief
    assert "cpr_max_bytes: 600" in brief
    assert "max_turns: 18" in brief
    assert 'lane: "soldier-alpha"' in brief
    assert 'owned_symbols: ["src/mod.py::[func_alpha]"]' in brief
    assert "## Grok Army Playbook" in brief
    assert len(brief) <= 2400

    # Per-worker envelopes share the exact byte-for-byte offset-0 prefix
    env_a = boot.build_dispatch_envelope("phase3-test-wave", lanes, lane_name="soldier-alpha")
    env_b = boot.build_dispatch_envelope("phase3-test-wave", lanes, lane_name="soldier-beta")
    prefix = boot.build_dispatch_envelope_prefix(wave_id="phase3-test-wave", capability="WRITE_LEASE")
    assert env_a.startswith(prefix)
    assert env_b.startswith(prefix)
    assert env_a[len(prefix) :] != env_b[len(prefix) :]
