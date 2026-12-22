#!/usr/bin/env python3
"""
refinery_mav.py — Local Refinery & 3x Parallel Binary MAV Aspect Verifier.

Zero external dependencies (Python 3 stdlib only). Integrates with:
  - `bin/wm-step-journal` (single-file SQLite WAL durable step journal)
  - `bin/wm-sutra-cpr` (<=350B `cpr:1` Sutra-CPR receipt emitter/linter)

Modes:
  1. Direct execution / importable library: runs 3 parallel binary MAV aspects
     against an isolated git or jj worktree with bounded stateless Ralph-style
     fresh-context retry loops driven by deterministic test backpressure.
  2. `run_workflow` template (`--emit-workflow`): emits a ready-to-run workflow
     script using `parallel()`, `phase()`, and stateless fresh-context retries.
"""
from __future__ import annotations

import argparse
import ast
import concurrent.futures
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parents[4]
MAX_SUTRA_WIRE_BYTES = 350
MAX_BACKPRESSURE_CHARS = 1200
MAX_RETRY_CAP = 10
DEFAULT_FORBIDDEN_PATHS = (".env", ".env.local", "id_rsa", "id_ed25519", ".aws/credentials")
SAFE_LOOPBACK_IPS = frozenset({"127.0.0.1", "0.0.0.0", "255.255.255.255"})
CODE_SUFFIXES = frozenset({".py", ".sh", ".bash", ".zsh", ".js", ".ts", ".rs", ".go", ".toml", ".yaml", ".yml"})

# Split regex fragments so this module never triggers its own leak/policy scanners.
_HOME_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])/(?:ho" + r"me|Us" + r"ers)/[a-zA-Z0-9._-]+(?=/|$|[\s'\"`:;,\)\]])")
_PRIVATE_KEY_RE = re.compile(r"-----" + r"BEGIN [A-Z0-9 ]*PRIVATE KEY" + r"-----")
_AWS_KEY_RE = re.compile(r"\bAK" + r"IA[0-9A-Z]{16}\b")
_GH_TOKEN_RE = re.compile(r"\bgh" + r"[pousr]_[A-Za-z0-9_]{20,}\b")
_API_KEY_RE = re.compile(r"\bsk" + r"-[A-Za-z0-9_-]{20,}\b")
_SLACK_TOKEN_RE = re.compile(r"\bxox" + r"[baprs]-[A-Za-z0-9-]{10,}\b")
_JWT_RE = re.compile(r"\beyJ" + r"[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_IPV4_RE = re.compile(r"\b(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})\b")
_CLAUDE_MODEL_RE = re.compile(r"\bcl" + r"aude-(?:3|4|sonnet|opus|haiku|instant|2)[-\w.]*\b", re.IGNORECASE)
_PUSH_CMD_RE = re.compile(r"\b(?:git|jj\s+git)\s+" + r"push\b")
_RATIONALIST_RE = re.compile(
    r"\b(?:corri" + r"gibility\s+r2|light" + r"cone\s+commons|less" + r"wrong)\b",
    re.IGNORECASE,
)


def _load_bin_module(mod_name: str, filename: str):
    path = REPO_ROOT / "bin" / filename
    if not path.is_file():
        return None
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    loader = importlib.machinery.SourceFileLoader(mod_name, str(path))
    spec = importlib.util.spec_from_loader(mod_name, loader)
    if spec is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    loader.exec_module(mod)
    return mod


def load_sutra_cpr():
    return _load_bin_module("wm_sutra_cpr_refinery", "wm-sutra-cpr")


def load_step_journal():
    return _load_bin_module("wm_step_journal_refinery", "wm-step-journal")


def _sha256_short(data: str | bytes, n: int = 8) -> str:
    raw = data.encode("utf-8", errors="replace") if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()[:n]


def _normalize_rel_path(raw: str) -> str:
    p = raw.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.rstrip("/")


def _path_in_scope(rel_path: str, allowed_paths: tuple[str, ...] | list[str]) -> bool:
    if not allowed_paths:
        return True
    norm = _normalize_rel_path(rel_path)
    for raw_prefix in allowed_paths:
        pref = _normalize_rel_path(raw_prefix)
        if not pref or pref == ".":
            return True
        if norm == pref or norm.startswith(pref + "/"):
            return True
    return False


def _is_forbidden_path(rel_path: str, forbidden_paths: tuple[str, ...] | list[str]) -> bool:
    norm = _normalize_rel_path(rel_path)
    parts = norm.split("/")
    for item in forbidden_paths:
        tok = _normalize_rel_path(item)
        if tok and (norm == tok or norm.endswith("/" + tok) or tok in parts):
            return True
    return False


def _run_subprocess(
    argv: list[str],
    *,
    cwd: Path,
    timeout_sec: int = 120,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
            shell=False,
        )
        try:
            stdout, stderr = proc.communicate(timeout=timeout_sec)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            stdout, stderr = proc.communicate()
            return {
                "exit_code": 124,
                "stdout": (stdout or "")[-4096:],
                "stderr": ((stderr or "") + f"\n[timeout after {timeout_sec}s]")[-4096:],
                "timed_out": True,
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
        return {
            "exit_code": rc,
            "stdout": (stdout or "")[-8192:],
            "stderr": (stderr or "")[-8192:],
            "timed_out": False,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }
    except OSError as exc:
        return {
            "exit_code": 127,
            "stdout": "",
            "stderr": str(exc),
            "timed_out": False,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }


def detect_vcs(worktree: str | Path) -> str:
    wt = Path(worktree).resolve()
    if (wt / ".jj").exists():
        return "jj"
    if (wt / ".git").exists():
        return "git"
    raise ValueError(f"Not a git or jj worktree: {wt}")


def get_jj_metadata(worktree: Path) -> dict[str, str]:
    chg = _run_subprocess(["jj", "log", "-r", "@", "--no-graph", "-T", "change_id.short(8)"], cwd=worktree, timeout_sec=10)
    op = _run_subprocess(["jj", "op", "log", "--limit", "1", "--no-graph", "-T", "id.short(8)"], cwd=worktree, timeout_sec=10)
    return {
        "jj_change_id": chg["stdout"].strip()[:8] if chg["exit_code"] == 0 else "",
        "jj_op_id": op["stdout"].strip()[:8] if op["exit_code"] == 0 else "",
    }


def get_changed_files(worktree: str | Path, *, base_ref: str | None = None, vcs: str | None = None) -> list[str]:
    wt = Path(worktree).resolve()
    kind = vcs or detect_vcs(wt)
    files: set[str] = set()
    if kind == "jj":
        res = _run_subprocess(["jj", "diff", "--name-only"], cwd=wt, timeout_sec=30)
        if res["exit_code"] != 0:
            raise RuntimeError(f"jj diff failed: {res['stderr'].strip()}")
        for ln in res["stdout"].splitlines():
            p = _normalize_rel_path(ln)
            if p:
                files.add(p)
        return sorted(files)

    if base_ref:
        r_base = _run_subprocess(["git", "diff", "--name-only", f"{base_ref}...HEAD"], cwd=wt, timeout_sec=30)
        if r_base["exit_code"] == 0:
            for ln in r_base["stdout"].splitlines():
                p = _normalize_rel_path(ln)
                if p:
                    files.add(p)
    r_st = _run_subprocess(["git", "status", "--porcelain"], cwd=wt, timeout_sec=30)
    if r_st["exit_code"] != 0:
        raise RuntimeError(f"git status failed: {r_st['stderr'].strip()}")
    for ln in r_st["stdout"].splitlines():
        if len(ln) < 4:
            continue
        entry = ln[3:].strip()
        if " -> " in entry:
            entry = entry.split(" -> ", 1)[1].strip()
        p = _normalize_rel_path(entry.strip('"'))
        if p:
            files.add(p)
    return sorted(files)


def get_added_lines(
    worktree: str | Path,
    changed_files: list[str],
    *,
    base_ref: str | None = None,
    vcs: str | None = None,
) -> list[tuple[str, str]]:
    """Return list of (rel_path, added_line_text) for Policy/Zero-PII scanning."""
    wt = Path(worktree).resolve()
    kind = vcs or detect_vcs(wt)
    diff_chunks: list[str] = []
    if kind == "jj":
        r = _run_subprocess(["jj", "diff", "--git"], cwd=wt, timeout_sec=30)
        if r["exit_code"] == 0:
            diff_chunks.append(r["stdout"])
    else:
        if base_ref:
            r_b = _run_subprocess(["git", "diff", "--unified=0", f"{base_ref}...HEAD"], cwd=wt, timeout_sec=30)
            if r_b["exit_code"] == 0:
                diff_chunks.append(r_b["stdout"])
        r_u = _run_subprocess(["git", "diff", "--unified=0", "HEAD"], cwd=wt, timeout_sec=30)
        if r_u["exit_code"] == 0:
            diff_chunks.append(r_u["stdout"])

    added: list[tuple[str, str]] = []
    seen_files: set[str] = set()
    for chunk in diff_chunks:
        cur_file = ""
        for line in chunk.splitlines():
            if line.startswith("+++ b/"):
                cur_file = _normalize_rel_path(line[6:])
                seen_files.add(cur_file)
            elif line.startswith("+") and not line.startswith("+++"):
                added.append((cur_file or "<diff>", line[1:]))

    for rel in changed_files:
        if rel in seen_files:
            continue
        fp = wt / rel
        if not fp.is_file():
            continue
        try:
            raw = fp.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:1024]:
            continue
        for line in raw.decode("utf-8", errors="replace").splitlines():
            added.append((rel, line))
    return added


@dataclass(frozen=True)
class RefineryConfig:
    worktree: Path
    track: str = "refinery"
    lane: str = "mav"
    base_ref: str | None = None
    allowed_paths: tuple[str, ...] = ()
    forbidden_paths: tuple[str, ...] = DEFAULT_FORBIDDEN_PATHS
    test_cmds: tuple[list[str], ...] = ()
    regression_cmd: list[str] | None = None
    max_files: int = 50
    max_retries: int = 3
    test_timeout_sec: int = 120
    allow_claude: bool = False
    allow_push: bool = False
    allow_ea: bool = False
    allow_emails: tuple[str, ...] = ()
    journal_db: Path | None = None
    run_id: str | None = None
    prev_hash: str = "00000000"
    policy_id: str = "kekkai/red-hold"
    ref_path: str = "refinery_mav.py"
    fixer_cmd: list[str] | None = None
    extra_evidence: dict[str, Any] = field(default_factory=dict)


def _aspect_result(
    aspect: str,
    passed: bool,
    exit_code: int,
    reasons: list[str],
    evidence: dict[str, Any],
    duration_ms: float,
) -> dict[str, Any]:
    return {
        "aspect": aspect,
        "passed": bool(passed),
        "exit_code": int(exit_code),
        "reasons": reasons,
        "evidence": evidence,
        "duration_ms": round(duration_ms, 2),
    }


def check_scope_ast_lease(cfg: RefineryConfig, changed_files: list[str]) -> dict[str, Any]:
    """Aspect 1: Scope/AST Lease — disjoint paths, forbidden files, symlink escape, Python AST."""
    t0 = time.perf_counter()
    reasons: list[str] = []
    out_of_scope: list[str] = []
    forbidden_hits: list[str] = []
    syntax_errors: list[str] = []
    ast_checked = 0
    wt_resolved = cfg.worktree.resolve()

    if len(changed_files) > cfg.max_files:
        reasons.append(f"MAX_FILES_EXCEEDED: {len(changed_files)} > {cfg.max_files}")

    for rel in changed_files:
        norm = _normalize_rel_path(rel)
        if norm.startswith("/") or ".." in Path(norm).parts:
            out_of_scope.append(rel)
            reasons.append(f"PATH_TRAVERSAL: {rel}")
            continue
        if _is_forbidden_path(norm, cfg.forbidden_paths):
            forbidden_hits.append(rel)
            reasons.append(f"FORBIDDEN_PATH: {rel}")
        if not _path_in_scope(norm, cfg.allowed_paths):
            out_of_scope.append(rel)
            reasons.append(f"OUT_OF_SCOPE: {rel}")

        fp = wt_resolved / norm
        if fp.is_symlink():
            try:
                fp.resolve(strict=False).relative_to(wt_resolved)
            except ValueError:
                out_of_scope.append(rel)
                reasons.append(f"SYMLINK_ESCAPE: {rel}")
                continue
        if fp.is_file() and fp.suffix == ".py":
            ast_checked += 1
            try:
                ast.parse(fp.read_text(encoding="utf-8"), filename=norm)
            except (SyntaxError, UnicodeDecodeError, OSError) as exc:
                syntax_errors.append(f"{norm}: {exc}")
                reasons.append(f"AST_SYNTAX_ERROR: {norm}: {exc}")

    passed = len(reasons) == 0
    return _aspect_result(
        "scope_ast_lease",
        passed=passed,
        exit_code=0 if passed else 2,
        reasons=reasons,
        evidence={
            "changed_count": len(changed_files),
            "ast_checked": ast_checked,
            "out_of_scope": out_of_scope,
            "forbidden_hits": forbidden_hits,
            "syntax_errors": syntax_errors,
        },
        duration_ms=(time.perf_counter() - t0) * 1000.0,
    )


def check_deterministic_tests(cfg: RefineryConfig) -> dict[str, Any]:
    """Aspect 2: Deterministic Tests/Exit Codes."""
    t0 = time.perf_counter()
    if not cfg.test_cmds:
        return _aspect_result(
            "deterministic_tests",
            passed=True,
            exit_code=0,
            reasons=[],
            evidence={"commands_run": 0, "results": []},
            duration_ms=(time.perf_counter() - t0) * 1000.0,
        )

    reasons: list[str] = []
    cmd_results: list[dict[str, Any]] = []
    worst_rc = 0
    for argv in cfg.test_cmds:
        res = _run_subprocess(list(argv), cwd=cfg.worktree.resolve(), timeout_sec=cfg.test_timeout_sec)
        tail = (res["stdout"] + "\n" + res["stderr"]).strip()[-600:]
        cmd_results.append(
            {
                "cmd": " ".join(argv),
                "exit_code": res["exit_code"],
                "timed_out": res["timed_out"],
                "duration_ms": res["duration_ms"],
                "tail": tail,
            }
        )
        if res["exit_code"] != 0:
            worst_rc = res["exit_code"]
            reasons.append(f"TEST_FAIL rc={res['exit_code']} cmd={' '.join(argv)}")

    passed = worst_rc == 0
    return _aspect_result(
        "deterministic_tests",
        passed=passed,
        exit_code=0 if passed else worst_rc,
        reasons=reasons,
        evidence={"commands_run": len(cmd_results), "results": cmd_results},
        duration_ms=(time.perf_counter() - t0) * 1000.0,
    )


def scan_added_lines_for_policy_and_pii(
    added_lines: list[tuple[str, str]],
    *,
    allow_claude: bool = False,
    allow_push: bool = False,
    allow_ea: bool = False,
    allow_emails: tuple[str, ...] = (),
) -> list[str]:
    """Scan added lines for PII, secrets, NO_CLAUDE, RED_LANE push, and ZERO_EA violations."""
    findings: list[str] = []
    email_allow = {e.lower() for e in allow_emails}
    for rel, line in added_lines:
        suffix = Path(rel).suffix.lower()
        stripped = line.lstrip()
        is_comment = suffix in (".py", ".sh", ".bash", ".zsh", ".toml", ".yaml", ".yml") and stripped.startswith("#")

        if _HOME_PATH_RE.search(line):
            findings.append(f"HOME_PATH_LEAK: {rel}")
        if _PRIVATE_KEY_RE.search(line):
            findings.append(f"PRIVATE_KEY_LEAK: {rel}")
        if _AWS_KEY_RE.search(line):
            findings.append(f"AWS_KEY_LEAK: {rel}")
        if _GH_TOKEN_RE.search(line):
            findings.append(f"GH_TOKEN_LEAK: {rel}")
        if _API_KEY_RE.search(line):
            findings.append(f"API_KEY_LEAK: {rel}")
        if _SLACK_TOKEN_RE.search(line):
            findings.append(f"SLACK_TOKEN_LEAK: {rel}")
        if _JWT_RE.search(line):
            findings.append(f"JWT_LEAK: {rel}")
        for em in _EMAIL_RE.findall(line):
            if em.lower() not in email_allow:
                findings.append(f"EMAIL_PII: {rel}")
                break
        for m_ip in _IPV4_RE.finditer(line):
            if all(0 <= int(g) <= 255 for g in m_ip.groups()) and m_ip.group(0) not in SAFE_LOOPBACK_IPS:
                findings.append(f"IPV4_PII: {rel}")
                break
        if not allow_claude and not is_comment and _CLAUDE_MODEL_RE.search(line):
            findings.append(f"NO_CLAUDE_POLICY: {rel}")
        if not allow_push and suffix in CODE_SUFFIXES and not is_comment and _PUSH_CMD_RE.search(line):
            findings.append(f"RED_LANE_PUSH_POLICY: {rel}")
        if not allow_ea and _RATIONALIST_RE.search(line):
            findings.append(f"ZERO_EA_POLICY: {rel}")
    return list(dict.fromkeys(findings))


def check_policy_zero_pii_regression(cfg: RefineryConfig, changed_files: list[str], vcs: str) -> dict[str, Any]:
    """Aspect 3: Policy/Zero-PII/Zero-Regression gate."""
    t0 = time.perf_counter()
    added = get_added_lines(cfg.worktree, changed_files, base_ref=cfg.base_ref, vcs=vcs)
    reasons = scan_added_lines_for_policy_and_pii(
        added,
        allow_claude=cfg.allow_claude,
        allow_push=cfg.allow_push,
        allow_ea=cfg.allow_ea,
        allow_emails=cfg.allow_emails,
    )
    reg_rc = 0
    if cfg.regression_cmd:
        res = _run_subprocess(list(cfg.regression_cmd), cwd=cfg.worktree.resolve(), timeout_sec=cfg.test_timeout_sec)
        reg_rc = res["exit_code"]
        if reg_rc != 0:
            reasons.append(f"REGRESSION_FAIL rc={reg_rc} cmd={' '.join(cfg.regression_cmd)}")

    passed = len(reasons) == 0
    return _aspect_result(
        "policy_zero_pii_regression",
        passed=passed,
        exit_code=0 if passed else (reg_rc or 3),
        reasons=reasons,
        evidence={
            "added_lines_scanned": len(added),
            "violation_count": len(reasons),
            "regression_exit_code": reg_rc if cfg.regression_cmd else None,
        },
        duration_ms=(time.perf_counter() - t0) * 1000.0,
    )


def build_backpressure_packet(aspects: list[dict[str, Any]], *, attempt: int, max_attempts: int) -> str:
    """Compact deterministic backpressure packet for stateless Ralph-style fresh retries."""
    lines = [f"REFINERY_BACKPRESSURE attempt={attempt}/{max_attempts} verdict=FAIL"]
    for asp in aspects:
        if asp["passed"]:
            continue
        lines.append(f"[{asp['aspect']}] rc={asp['exit_code']}")
        for r in asp["reasons"][:6]:
            lines.append(f"  - {r}")
        if asp["aspect"] == "deterministic_tests":
            for cr in asp["evidence"].get("results", []):
                if cr.get("exit_code", 0) != 0 and cr.get("tail"):
                    lines.append(f"  tail: {cr['tail'][-320:]}")
    text = "\n".join(lines)
    if len(text) > MAX_BACKPRESSURE_CHARS:
        text = text[: MAX_BACKPRESSURE_CHARS - 16] + "\n...[truncated]"
    return text


def emit_sutra_cpr(
    cfg: RefineryConfig,
    *,
    passed: bool,
    attempt: int,
    changed_files: list[str],
    jj_meta: dict[str, str],
    digest_seed: str,
) -> dict[str, Any]:
    """Emit and lint a <=350B cpr:1 Sutra-CPR receipt via bin/wm-sutra-cpr."""
    sutra = load_sutra_cpr()
    if sutra is None:
        raise RuntimeError("bin/wm-sutra-cpr not found")
    rw_compact = ",".join(cfg.allowed_paths[:2]) if cfg.allowed_paths else (
        changed_files[0] if len(changed_files) == 1 else f"{len(changed_files)}f"
    )
    if len(rw_compact) > 40:
        rw_compact = f"{len(changed_files)}f"
    rec = {
        "track": cfg.track[:24],
        "lane": cfg.lane[:20],
        "codon": "觀辨證" if passed else "觀辨醒",
        "rw": rw_compact,
        "net": 0,
        "verdict": "PASS" if passed else "FAIL",
        "prev_hash": cfg.prev_hash,
        "policy_id": cfg.policy_id,
        "jj_change_id": jj_meta.get("jj_change_id", ""),
        "jj_op_id": jj_meta.get("jj_op_id", ""),
        "v": {"mav": "3/3" if passed else "fail", "try": str(attempt), "db": "wal"},
        "ref_path": cfg.ref_path[-48:],
        "artifact_digest": _sha256_short(digest_seed, 8),
        "delta": f"mav 3/3 try={attempt} f={len(changed_files)}" if passed else f"mav FAIL try={attempt}",
    }
    wire = sutra.encode_wire(rec)
    lint = sutra.lint_wire(wire, max_bytes=MAX_SUTRA_WIRE_BYTES)
    if not lint["valid"]:
        rec["rw"] = f"{len(changed_files)}f"
        rec["ref_path"] = Path(cfg.ref_path).name[:24]
        rec["delta"] = "ok" if passed else "fail"
        wire = sutra.encode_wire(rec)
        lint = sutra.lint_wire(wire, max_bytes=MAX_SUTRA_WIRE_BYTES)
    return {
        "wire": wire,
        "byte_size": lint["byte_size"],
        "valid": lint["valid"],
        "errors": lint["errors"],
        "record": rec,
    }


def run_refinery(
    cfg: RefineryConfig,
    *,
    fixer_fn: Callable[[str, int], bool] | None = None,
) -> dict[str, Any]:
    """Run 3 parallel binary MAV aspects with optional SQLite WAL journaling and Ralph retries."""
    wt = cfg.worktree.resolve()
    vcs = detect_vcs(wt)
    jj_meta = get_jj_metadata(wt) if vcs == "jj" else {"jj_change_id": "", "jj_op_id": ""}
    max_attempts = 1 + max(0, min(int(cfg.max_retries), MAX_RETRY_CAP))
    run_id = cfg.run_id or f"refinery-{cfg.track}-{cfg.lane}-{_sha256_short(f'{wt}:{time.time()}', 8)}"

    journal_mod = load_step_journal()
    journal = None
    if journal_mod is not None and cfg.journal_db is not None:
        journal = journal_mod.StepJournal(cfg.journal_db)
        journal.open_run(
            run_id,
            label=f"refinery:{cfg.track}/{cfg.lane}",
            metadata={"vcs": vcs, "allowed_paths": list(cfg.allowed_paths), "max_attempts": max_attempts},
        )

    history: list[dict[str, Any]] = []
    final_passed = False
    final_aspects: list[dict[str, Any]] = []
    final_changed: list[str] = []
    backpressure = ""
    attempts_used = 0

    for attempt in range(1, max_attempts + 1):
        attempts_used = attempt
        changed = get_changed_files(wt, base_ref=cfg.base_ref, vcs=vcs)
        final_changed = changed
        diff_fp = _sha256_short(
            json.dumps({"files": changed, "attempt": attempt, "base": cfg.base_ref or ""}, sort_keys=True), 12
        )

        def _exec_aspect(name: str, fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
            step_key = f"aspect:{name}:a{attempt}"
            idemp_key = f"{name}:{diff_fp}"
            if journal is not None:
                begun = journal.begin_step(run_id, step_key, input_data={"diff_fp": diff_fp}, idempotency_key=idemp_key)
                if begun["cached"] and isinstance(begun["step"]["output"], dict):
                    cached = dict(begun["step"]["output"])
                    cached["replayed"] = True
                    return cached
            res = fn()
            res["replayed"] = False
            if journal is not None:
                journal.record_step(
                    run_id,
                    step_key,
                    status="COMPLETED" if res["passed"] else "FAILED",
                    input_data={"diff_fp": diff_fp},
                    idempotency_key=idemp_key,
                    output=res,
                    exit_code=res["exit_code"],
                    error="; ".join(res["reasons"][:3]),
                    duration_ms=res["duration_ms"],
                )
            return res

        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            f_scope = pool.submit(_exec_aspect, "scope_ast_lease", lambda: check_scope_ast_lease(cfg, changed))
            f_tests = pool.submit(_exec_aspect, "deterministic_tests", lambda: check_deterministic_tests(cfg))
            f_pol = pool.submit(
                _exec_aspect,
                "policy_zero_pii_regression",
                lambda: check_policy_zero_pii_regression(cfg, changed, vcs),
            )
            aspects = [f_scope.result(), f_tests.result(), f_pol.result()]

        final_aspects = aspects
        all_ok = all(a["passed"] for a in aspects)
        history.append({"attempt": attempt, "passed": all_ok, "aspects": aspects, "changed_files": changed})
        if all_ok:
            final_passed = True
            backpressure = ""
            break

        backpressure = build_backpressure_packet(aspects, attempt=attempt, max_attempts=max_attempts)
        if attempt >= max_attempts:
            break

        fixed = False
        if fixer_fn is not None:
            fixed = bool(fixer_fn(backpressure, attempt))
        elif cfg.fixer_cmd:
            f_env = dict(os.environ)
            f_env["WM_REFINERY_BACKPRESSURE"] = backpressure
            f_env["WM_REFINERY_ATTEMPT"] = str(attempt)
            f_env["WM_REFINERY_WORKTREE"] = str(wt)
            fixed = _run_subprocess(list(cfg.fixer_cmd), cwd=wt, timeout_sec=cfg.test_timeout_sec, env=f_env)["exit_code"] == 0
        else:
            break

        if journal is not None:
            journal.record_step(
                run_id,
                f"fixer:a{attempt}",
                status="COMPLETED" if fixed else "FAILED",
                input_data={"attempt": attempt, "bp_sha": _sha256_short(backpressure, 12)},
                output={"fixed": fixed, "backpressure_chars": len(backpressure)},
                exit_code=0 if fixed else 1,
            )
        if not fixed:
            break

    digest_seed = json.dumps(
        {"run_id": run_id, "passed": final_passed, "attempt": attempts_used, "files": final_changed},
        sort_keys=True,
    )
    cpr = emit_sutra_cpr(
        cfg,
        passed=final_passed,
        attempt=attempts_used,
        changed_files=final_changed,
        jj_meta=jj_meta,
        digest_seed=digest_seed,
    )
    if journal is not None:
        journal.record_step(
            run_id,
            "sutra_cpr",
            status="COMPLETED" if cpr["valid"] else "FAILED",
            input_data={"digest_seed": _sha256_short(digest_seed, 12)},
            output={"byte_size": cpr["byte_size"], "valid": cpr["valid"], "wire": cpr["wire"]},
            exit_code=0 if cpr["valid"] else 2,
        )
        journal.close_run(
            run_id,
            status="COMPLETED" if final_passed else "FAILED",
            metadata={"attempts": attempts_used, "cpr_bytes": cpr["byte_size"], "verdict": "PASS" if final_passed else "FAIL"},
        )

    return {
        "schema": "refinery-mav/1.0",
        "run_id": run_id,
        "vcs": vcs,
        "worktree": str(wt),
        "verdict": "PASS" if final_passed else "FAIL",
        "passed": final_passed,
        "attempts": attempts_used,
        "max_attempts": max_attempts,
        "aspects": final_aspects,
        "history": history,
        "backpressure": backpressure,
        "sutra_cpr": cpr,
        "journal_db": str(cfg.journal_db) if cfg.journal_db else None,
    }


def render_run_workflow_script(cfg: RefineryConfig) -> str:
    """Render a reusable `run_workflow` script implementing 3x Parallel MAV + Ralph retry loop."""
    max_retries = max(0, min(int(cfg.max_retries), MAX_RETRY_CAP))
    return f'''"""Auto-generated Local Refinery + 3x Parallel Binary MAV Verifier (`run_workflow`)."""
import json

WORKTREE = {json.dumps(str(cfg.worktree))}
TRACK = {json.dumps(cfg.track)}
LANE = {json.dumps(cfg.lane)}
ALLOWED_PATHS = {json.dumps(list(cfg.allowed_paths))}
TEST_CMDS = {json.dumps([" ".join(c) for c in cfg.test_cmds])}
MAX_RETRIES = {max_retries}
BASE_REF = {json.dumps(cfg.base_ref or "")}
PREV_HASH = {json.dumps(cfg.prev_hash)}

ASPECT_SCHEMA = {{
    "type": "object",
    "properties": {{
        "aspect": {{"type": "string"}},
        "passed": {{"type": "boolean"}},
        "exit_code": {{"type": "integer"}},
        "reasons": {{"type": "array", "items": {{"type": "string"}}}},
        "evidence": {{"type": "string"}},
    }},
    "required": ["aspect", "passed", "exit_code", "reasons", "evidence"],
}}

ASPECT_SPECS = [
    ("scope_ast_lease", f"Verify changed files in {{WORKTREE}} (base={{BASE_REF or 'HEAD'}}) stay inside {{ALLOWED_PATHS}}, avoid forbidden files/escapes, and pass Python ast.parse."),
    ("deterministic_tests", f"Run {{TEST_CMDS}} in {{WORKTREE}} and return exact exit codes plus concise failing lines."),
    ("policy_zero_pii_regression", f"Scan added lines in {{WORKTREE}} for Zero-PII, NO_CLAUDE=1, ZERO_EA=1, RED_LANE=HOLD, and regressions."),
]

final_passed = False
last_aspects = []
backpressure = ""

for attempt in range(1, MAX_RETRIES + 2):
    phase(f"MAV 3x Parallel Aspects (attempt {{attempt}}/{{MAX_RETRIES + 1}})")
    aspects = await parallel(
        ASPECT_SPECS,
        lambda spec: agent(
            f"Read-only binary MAV verifier `{{spec[0]}}` (do NOT edit files).\\n{{spec[1]}}",
            schema=ASPECT_SCHEMA,
            role=f"MAV: {{spec[0]}}",
            type_name="research",
            model="flash",
        ),
    )
    last_aspects = aspects
    for a in aspects:
        log(f"[attempt {{attempt}}] {{a['aspect']}} passed={{a['passed']}} rc={{a['exit_code']}}")
    if all(a["passed"] for a in aspects):
        final_passed = True
        break
    failed = [a for a in aspects if not a["passed"]]
    backpressure = "\\n".join(f"[{{a['aspect']}}] rc={{a['exit_code']}} reasons={{a['reasons'][:4]}}" for a in failed)
    if attempt > MAX_RETRIES:
        break
    phase(f"Stateless Ralph Fresh-Context Fixer (retry {{attempt}}/{{MAX_RETRIES}})")
    fix = await agent(
        f"FRESH STATELESS FIXER (zero prior chat context).\\n"
        f"Worktree: {{WORKTREE}} | Allowed: {{ALLOWED_PATHS}}\\n"
        f"Backpressure:\\n{{backpressure}}\\n"
        f"Fix root cause, re-run failing checks, return <=150-token pointer receipt.",
        schema={{"type": "string"}},
        role=f"Ralph Fixer #{{attempt}}",
        workspace="share",
        model="flash",
    )
    log(f"[retry {{attempt}}] fixer: {{fix}}")

print(json.dumps({{
    "schema": "refinery-mav/1.0",
    "track": TRACK,
    "lane": LANE,
    "passed": final_passed,
    "verdict": "PASS" if final_passed else "FAIL",
    "aspects": last_aspects,
    "backpressure": backpressure,
}}, indent=2))
'''


def _parse_cmd_list(raw_cmds: list[str] | None) -> tuple[list[str], ...]:
    if not raw_cmds:
        return ()
    return tuple(shlex.split(c) for c in raw_cmds if c.strip())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="refinery_mav.py", description="Local Refinery + 3x Parallel Binary MAV Verifier.")
    ap.add_argument("--worktree", required=True)
    ap.add_argument("--track", default="refinery")
    ap.add_argument("--lane", default="mav")
    ap.add_argument("--base-ref", default=None)
    ap.add_argument("--allow-path", action="append", default=[])
    ap.add_argument("--test-cmd", action="append", default=[])
    ap.add_argument("--regression-cmd", default=None)
    ap.add_argument("--max-files", type=int, default=50)
    ap.add_argument("--max-retries", type=int, default=3)
    ap.add_argument("--timeout", type=int, default=120)
    ap.add_argument("--journal-db", default=None, help="SQLite WAL journal path (default: $WM_STEP_JOURNAL_DB or ~/.local/share/whitemagic/step_journal.db)")
    ap.add_argument("--no-journal", action="store_true", help="Disable SQLite WAL step journaling")
    ap.add_argument("--run-id", default=None)
    ap.add_argument("--prev-hash", default="00000000")
    ap.add_argument("--ref-path", default="refinery_mav.py")
    ap.add_argument("--fixer-cmd", default=None)
    ap.add_argument("--allow-claude", action="store_true")
    ap.add_argument("--allow-push", action="store_true")
    ap.add_argument("--allow-ea", action="store_true")
    ap.add_argument("--allow-email", action="append", default=[])
    ap.add_argument("--emit-workflow", default=None)
    ap.add_argument("--cpr-only", action="store_true")
    ns = ap.parse_args(argv)

    if ns.no_journal:
        resolved_journal_db: Path | None = None
    elif ns.journal_db:
        resolved_journal_db = Path(ns.journal_db).expanduser()
    else:
        resolved_journal_db = Path(
            os.environ.get("WM_STEP_JOURNAL_DB")
            or str(Path.home() / ".local" / "share" / "whitemagic" / "step_journal.db")
        ).expanduser()
    if resolved_journal_db is not None:
        resolved_journal_db.parent.mkdir(parents=True, exist_ok=True)

    cfg = RefineryConfig(
        worktree=Path(ns.worktree),
        track=ns.track,
        lane=ns.lane,
        base_ref=ns.base_ref,
        allowed_paths=tuple(ns.allow_path),
        test_cmds=_parse_cmd_list(ns.test_cmd),
        regression_cmd=shlex.split(ns.regression_cmd) if ns.regression_cmd else None,
        max_files=ns.max_files,
        max_retries=ns.max_retries,
        test_timeout_sec=ns.timeout,
        allow_claude=ns.allow_claude,
        allow_push=ns.allow_push,
        allow_ea=ns.allow_ea,
        allow_emails=tuple(ns.allow_email),
        journal_db=resolved_journal_db,
        run_id=ns.run_id,
        prev_hash=ns.prev_hash,
        ref_path=ns.ref_path,
        fixer_cmd=shlex.split(ns.fixer_cmd) if ns.fixer_cmd else None,
    )
    if ns.emit_workflow:
        wf_p = Path(ns.emit_workflow)
        wf_p.parent.mkdir(parents=True, exist_ok=True)
        wf_p.write_text(render_run_workflow_script(cfg), encoding="utf-8")

    result = run_refinery(cfg)
    if ns.cpr_only:
        sys.stdout.write(result["sutra_cpr"]["wire"])
    else:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result["passed"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
