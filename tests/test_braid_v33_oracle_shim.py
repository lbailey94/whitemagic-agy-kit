"""Unit tests for Braid v3.3 Phase 1 BraidOracle opt-in shim.

Lightweight single-threaded tests covering:
1. Default-off zero-regression (WM_BRAID_ORACLE_ENABLE unset or 0)
2. Deterministic $0 local CPU backend for weave, shadow_crystal_update, diff_reconcile
3. Strict braid_oracle_trace.schema.json JSONL conformance & 0600 permissions
4. wm-redact/1.0 PII/secret redaction invariant + verifier zeroing on leak/claude
5. Grok 4.7 teacher adapter (NO-CLAUDE gate, clean degradation when offline/disabled/failing)
6. Opt-in wiring in wm_distiller.py and wm-waterfall
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import jsonschema
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
ORACLE_BIN = REPO_ROOT / "bin" / "braid_oracle.py"
DISTILLER_BIN = REPO_ROOT / "bin" / "wm_distiller.py"
WATERFALL_BIN = REPO_ROOT / "bin" / "wm-waterfall"
SCHEMA_PATH = REPO_ROOT / "schemas" / "braid_oracle_trace.schema.json"


def _load_mod(path: Path, name: str) -> Any:
    bin_dir = str(REPO_ROOT / "bin")
    added = bin_dir not in sys.path
    if added:
        sys.path.insert(0, bin_dir)
    try:
        loader = importlib.machinery.SourceFileLoader(name, str(path))
        spec = importlib.util.spec_from_loader(name, loader)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        if added and bin_dir in sys.path:
            sys.path.remove(bin_dir)


@pytest.fixture
def clean_oracle_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for k in list(os.environ):
        if k.startswith("WM_BRAID_ORACLE_") or k in (
            "WM_DISTILLER_ENABLE",
            "WM_DISTILLER_SOCK",
            "WM_GROK_FLEET_BIN",
            "WM_CURSOR_AGENT_BIN",
            "WM_THERMAL_GLOB",
            "WM_THERMAL_REGIME",
        ):
            monkeypatch.delenv(k, raising=False)
    trace_dir = tmp_path / "oracle_traces"
    monkeypatch.setenv("WM_BRAID_ORACLE_TRACE_DIR", str(trace_dir))
    monkeypatch.setenv("WM_THERMAL_REGIME", "COOL")
    return trace_dir


def test_default_off_zero_regression(clean_oracle_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bo = _load_mod(ORACLE_BIN, "braid_oracle_t_off")
    dist = _load_mod(DISTILLER_BIN, "wm_distiller_t_off")
    wf = _load_mod(WATERFALL_BIN, "wm_waterfall_t_off")

    assert bo.is_oracle_enabled() is False

    # Unset -> disabled, no trace files created
    oracle = bo.DefaultBraidOracle()
    for fn, req in (
        (oracle.weave, bo.WeaveRequest(track="t_off", mission="check default off")),
        (oracle.shadow_crystal_update, bo.ShadowCrystalRequest(track="t_off", transcript_tail="step 1")),
        (oracle.diff_reconcile, bo.DiffReconcileRequest(track="t_off", git_diff_stat="a.py | 2 +")),
    ):
        res = fn(req)
        assert res.ok is False
        assert res.status == "disabled"
        assert res.fallback_used is True
        assert res.trace_path is None
    assert not clean_oracle_env.exists()

    # Explicitly "0" -> still disabled & zero regression in wm_distiller + wm-waterfall
    monkeypatch.setenv("WM_BRAID_ORACLE_ENABLE", "0")
    assert bo.is_oracle_enabled() is False

    dres = dist.distill_shadow_delta("recent step", track="t_off", enable=False)
    assert dres["ok"] is False
    assert dres["distiller_status"] == "disabled"

    wf_md, wf_status = wf._try_distill_shadow_crystal("t_off", "conv-1", None, {"est_tokens": 100}, [], distill=False)
    assert wf_md == ""
    assert wf_status == "disabled"
    assert not clean_oracle_env.exists()


def test_deterministic_cpu_all_three_ops_and_schema_validation(
    clean_oracle_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bo = _load_mod(ORACLE_BIN, "braid_oracle_t_det")
    monkeypatch.setenv("WM_BRAID_ORACLE_ENABLE", "1")
    monkeypatch.setenv("WM_BRAID_ORACLE_BACKEND", "deterministic")
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))

    oracle = bo.DefaultBraidOracle()
    spine_sha = "a" * 64
    merkle_sha = "b" * 64

    # 1. weave
    wres = oracle.weave(
        bo.WeaveRequest(
            track="braid_v33",
            conv_id="conv1234",
            pool_seq=2,
            handoffs=[{"cid": "11112222-3333-4444-5555-666677778888", "summary": "Land phase 1 shim"}],
            discoveries=[{"kind": "blocker", "fact": "Verify trace schema"}],
            idle_watches=[{"cid": "deadbeef", "summary": "watch idle"}],
            spine_sha256=spine_sha,
            mission="Implement Phase 1 BraidOracle",
            git_head_sha="11fc896",
        )
    )
    assert wres.ok is True
    assert wres.backend == "deterministic_cpu"
    assert wres.cost_usd == 0.0
    assert wres.utf8_bytes <= 2048
    assert wres.payload["spine_sha_ref"] == spine_sha
    assert "11112222-3333-4444-5555-666677778888" in wres.payload["target_cids"]
    assert wres.verifier_score["passed"] is True
    assert wres.verifier_score["score"] == 1.0

    # 2. shadow_crystal_update (with oversized steps to verify deterministic budget trimming)
    big_steps = [f"Completed step {i}: " + ("x" * 180) for i in range(20)]
    sres = oracle.shadow_crystal_update(
        bo.ShadowCrystalRequest(
            track="braid_v33",
            conv_id="conv1234",
            pool_seq=3,
            transcript_steps=big_steps,
            invariants={"goal": "Keep shadow crystal under 1600 B"},
        )
    )
    assert sres.ok is True
    assert sres.utf8_bytes <= 1600
    assert set(sres.payload.keys()) == {"goal", "completed", "next_actions", "blockers"}
    assert sres.verifier_score["passed"] is True

    # 3. diff_reconcile (verify <= 8500 B synthesis AND <= 600 B CPR pointer)
    dres = oracle.diff_reconcile(
        bo.DiffReconcileRequest(
            track="braid_v33",
            conv_id="conv1234",
            branch_deltas=[{"track": "feat/braid", "summary": "Added bin/braid_oracle.py"}],
            invariant_conflicts=[{"key": "no_claude", "resolved": True, "summary": "Enforced"}],
            git_diff_stat="bin/braid_oracle.py | 500 +++\n",
            cpr_receipts=[{"crystal_sha256": "c" * 16}],
            merkle_root_sha256=merkle_sha,
            git_head_sha="11fc896",
        )
    )
    assert dres.ok is True
    assert dres.utf8_bytes <= 8500
    assert len(dres.payload["cpr_pointer"].encode("utf-8")) <= 600
    assert dres.verifier_score["passed"] is True

    # Verify JSONL trace file perms & strict Draft 2020-12 schema conformance
    trace_files = sorted(clean_oracle_env.glob("*.jsonl"))
    assert len(trace_files) == 1
    mode = stat.S_IMODE(trace_files[0].stat().st_mode)
    assert mode == 0o600

    lines = [json.loads(ln) for ln in trace_files[0].read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 3
    for rec in lines:
        jsonschema.Draft202012Validator(schema).validate(rec)
        ok_v, errs_v = bo.validate_trace_record(rec, schema_path=SCHEMA_PATH)
        assert ok_v, errs_v


def test_redaction_and_verifier_zeroing_invariants(
    clean_oracle_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bo = _load_mod(ORACLE_BIN, "braid_oracle_t_red")
    monkeypatch.setenv("WM_BRAID_ORACLE_ENABLE", "1")
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))

    secret_tail = (
        f"Path {Path.home()}/secrets.txt and /home/alice/.ssh/id_rsa\n"
        "OPENAI=sk-proj-abc1234567890abcdef123456\n"
        "XAI=xai-secretkey1234567890abcdef\n"
        "GH=ghp_1234567890abcdefghij123456\n"
        "AUTH=Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3OCJ9.sig123456789\n"
        "ANTIGRAVITY_CSRF_TOKEN=csrf_super_secret_token_999\n"
        "WM_CONFINEMENT_SIGNING_KEY=hmac_super_secret_key_888\n"
        "AWS=AKIAIOSFODNN7EXAMPLE\n"
        "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAAB3NzaC1yc2EAAAADAQAB\n-----END OPENSSH PRIVATE KEY-----\n"
        "Contact operator@example.com from 192.168.10.42 (keep 127.0.0.1)\n"
    )
    oracle = bo.DefaultBraidOracle()
    res = oracle.shadow_crystal_update(
        bo.ShadowCrystalRequest(
            track="redaction_test",
            transcript_tail=secret_tail,
        )
    )
    assert res.ok is True
    assert res.privacy_redaction["redaction_version"] == "wm-redact/1.0"
    assert res.privacy_redaction["home_paths_redacted"] is True
    assert res.privacy_redaction["secrets_scrubbed"] is True
    assert res.privacy_redaction["pii_scrubbed"] is True
    assert res.privacy_redaction["redaction_count"] >= 9
    assert set(
        ["home_dir", "api_key", "bearer_token", "csrf_token", "hmac_key", "ssh_key", "aws_credential", "email_or_ip"]
    ).issubset(set(res.privacy_redaction["redacted_categories"]))

    trace_rec = json.loads(Path(res.trace_path).read_text(encoding="utf-8").splitlines()[-1])
    jsonschema.Draft202012Validator(schema).validate(trace_rec)
    serialized_trace = json.dumps(trace_rec)
    for forbidden in (
        "sk-proj-abc",
        "xai-secretkey",
        "ghp_123456",
        "csrf_super_secret_token_999",
        "hmac_super_secret_key_888",
        "AKIAIOSFODNN7EXAMPLE",
        "BEGIN OPENSSH PRIVATE KEY",
        "operator@example.com",
        "192.168.10.42",
        "/home/alice",
    ):
        assert forbidden not in serialized_trace
    assert "127.0.0.1" in serialized_trace

    # Verify zeroing invariant on foreign track leak and claude ref
    leak_score, _, _ = bo.score_oracle_output(
        operation="shadow_crystal_update",
        model_id="grok-4.7-medium",
        payload={"goal": "Discuss secret_other_track", "completed": [], "next_actions": ["x"], "blockers": []},
        prompt_redacted="Current track work",
        track="my_track",
        sibling_tracks=["secret_other_track"],
        max_output_bytes=1600,
    )
    assert leak_score["passed"] is False
    assert leak_score["score"] == 0.0
    assert leak_score["checks"]["zero_foreign_track_leak"] is False

    claude_score, _, _ = bo.score_oracle_output(
        operation="shadow_crystal_update",
        model_id="claude-3-7-sonnet",
        payload={"goal": "OK", "completed": [], "next_actions": ["x"], "blockers": []},
        prompt_redacted="Current track work",
        track="my_track",
        sibling_tracks=[],
        max_output_bytes=1600,
    )
    assert claude_score["passed"] is False
    assert claude_score["score"] == 0.0
    assert claude_score["checks"]["zero_claude_ref"] is False


def test_grok_teacher_adapter_no_claude_and_clean_degradation(
    clean_oracle_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bo = _load_mod(ORACLE_BIN, "braid_oracle_t_grok")
    monkeypatch.setenv("WM_BRAID_ORACLE_ENABLE", "1")
    monkeypatch.setenv("WM_BRAID_ORACLE_BACKEND", "grok_teacher")
    monkeypatch.setenv("WM_BRAID_ORACLE_TEACHER", "grok")
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))

    # 1. Offline -> clean degradation to deterministic_cpu
    monkeypatch.setenv("WM_BRAID_ORACLE_OFFLINE", "1")
    oracle_off = bo.DefaultBraidOracle()
    res_off = oracle_off.weave(bo.WeaveRequest(track="grok_test", mission="offline fallback"))
    assert res_off.ok is True
    assert res_off.backend == "deterministic_cpu"
    assert res_off.fallback_used is True
    assert "teacher_offline" in (res_off.fallback_reason or "")
    assert res_off.cost_usd == 0.0
    monkeypatch.delenv("WM_BRAID_ORACLE_OFFLINE", raising=False)

    # 2. Forbidden Claude model -> rejected before spawn, clean fallback
    monkeypatch.setenv("WM_BRAID_ORACLE_TEACHER_MODEL", "claude-opus-4")
    called = {"n": 0}

    def _never_called(cmd: list[str], cwd: str, timeout: float) -> tuple[int, str, str]:
        called["n"] += 1
        return 0, "{}", ""

    oracle_claude = bo.DefaultBraidOracle(teacher_runner=_never_called)
    res_claude = oracle_claude.weave(bo.WeaveRequest(track="grok_test", mission="reject forbidden model"))
    assert called["n"] == 0
    assert res_claude.ok is True
    assert res_claude.backend == "deterministic_cpu"
    assert res_claude.fallback_used is True
    assert "forbidden_or_unapproved_model" in (res_claude.fallback_reason or "")
    monkeypatch.setenv("WM_BRAID_ORACLE_TEACHER_MODEL", "grok-4.7-medium")

    # 3. Budget cap 0.0 -> budget_blocked clean fallback
    monkeypatch.setenv("WM_BRAID_ORACLE_DAILY_USD", "0")
    res_cap = oracle_claude.weave(bo.WeaveRequest(track="grok_test", mission="cap fallback"))
    assert res_cap.ok is True
    assert res_cap.backend == "deterministic_cpu"
    assert res_cap.fallback_used is True
    assert "daily_budget_cap_reached" in (res_cap.fallback_reason or "")
    monkeypatch.setenv("WM_BRAID_ORACLE_DAILY_USD", "3.00")

    # 4. Valid mocked Grok 4.7 teacher response -> grok_4_7_teacher recorded & schema-valid
    good_payload = {
        "priority_actions": ["Run verifier"],
        "blockers": [],
        "target_cids": ["abcd1234"],
        "wake_brief": "Grok 4.7 synthesized weave brief",
        "spine_sha_ref": "e" * 64,
    }

    def _ok_grok(cmd: list[str], cwd: str, timeout: float) -> tuple[int, str, str]:
        assert "grok-4.7-medium" in cmd
        assert "--approve-mcps" not in cmd
        return 0, json.dumps(good_payload), ""

    oracle_ok = bo.DefaultBraidOracle(teacher_runner=_ok_grok)
    res_ok = oracle_ok.weave(
        bo.WeaveRequest(track="grok_test", spine_sha256="e" * 64, mission="grok teacher test")
    )
    assert res_ok.ok is True
    assert res_ok.backend == "grok_4_7_teacher"
    assert res_ok.model_id == "grok-4.7-medium"
    assert res_ok.fallback_used is False
    assert res_ok.privacy_redaction["safe_for_distillation"] is True

    last_rec = json.loads(Path(res_ok.trace_path).read_text(encoding="utf-8").splitlines()[-1])
    jsonschema.Draft202012Validator(schema).validate(last_rec)


def test_opt_in_cli_and_caller_wiring(clean_oracle_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dist = _load_mod(DISTILLER_BIN, "wm_distiller_t_optin")
    wf = _load_mod(WATERFALL_BIN, "wm_waterfall_t_optin")

    monkeypatch.setenv("WM_BRAID_ORACLE_ENABLE", "1")
    dres = dist.distill_shadow_delta("Completed phase 1", track="optin_track", enable=False)
    assert dres["ok"] is True
    assert dres["distiller_status"] == "oracle_deterministic_cpu"
    assert dres["data"]["goal"]

    wf_md, wf_status = wf._try_distill_shadow_crystal(
        "optin_track",
        "conv-99",
        None,
        {"est_tokens": 200},
        [{"invariants": {"goal": {"value": "Opt-in waterfall test"}}}],
        distill=False,
    )
    assert wf_status == "oracle_deterministic_cpu"
    assert "Opt-in waterfall test" in wf_md

    # CLI default off vs --enable
    cp_off = subprocess.run(
        [sys.executable, "-S", str(ORACLE_BIN), "--op", "weave", "--track", "cli_t", "--json"],
        capture_output=True,
        text=True,
        env={**os.environ, "WM_BRAID_ORACLE_ENABLE": "0"},
        timeout=10,
    )
    assert cp_off.returncode == 0
    assert json.loads(cp_off.stdout)["status"] == "disabled"

    cp_on = subprocess.run(
        [sys.executable, "-S", str(ORACLE_BIN), "--op", "weave", "--track", "cli_t", "--enable", "--json"],
        capture_output=True,
        text=True,
        env={**os.environ, "WM_BRAID_ORACLE_ENABLE": "0", "WM_BRAID_ORACLE_TRACE_DIR": str(clean_oracle_env)},
        timeout=10,
    )
    assert cp_on.returncode == 0
    out_on = json.loads(cp_on.stdout)
    assert out_on["ok"] is True
    assert out_on["backend"] == "deterministic_cpu"
