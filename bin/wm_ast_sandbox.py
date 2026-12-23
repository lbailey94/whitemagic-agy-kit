#!/usr/bin/env python3
"""
wm_ast_sandbox — W5 AST-Diff Constrained Edit Sandbox (Landlock ABI 8 + CPR).

Provides:
  - AST Symbol Envelope via `wm-codegraph defs` (<6 ms) + Python `ast.parse` spans
  - Kernel Landlock ABI v7-v10 confinement via `wm-sandbox` (--ro repo, --rw staging)
  - Fail-closed path traversal, symlink escape, syntax corruption, and out-of-scope AST gates
  - Durable step journaling via `wm-step-journal`
  - Offline-verifiable signed receipts via `continuity_receipt` (Ed25519 / COSE -8;
    documents ML-DSA-87 COSE -50 availability in `continuity_receipt.keys.SUPPORTED_SIG_ALGS`)
"""
from __future__ import annotations

import argparse
import ast
import difflib
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import continuity_receipt as cr
from continuity_receipt import keys as cr_keys
from continuity_receipt import records as cr_records

DEFAULT_WM_SANDBOX = Path.home() / ".local" / "bin" / "wm-sandbox"
DEFAULT_WM_CODEGRAPH = Path.home() / ".local" / "bin" / "wm-codegraph"
DEFAULT_STAGE_ROOT = Path.home() / ".cache" / "wm_ast_sandbox_stage"
STEP_JOURNAL_PATH = Path(__file__).resolve().parent / "wm-step-journal"

_CODEGRAPH_DEF_RE = re.compile(
    r"^\s*-\s+\[(?P<kind>[^\]]+)\]\s+`(?P<name>[^`]+)`\s+@\s+`(?P<path>[^:]+):L(?P<start>\d+)-L(?P<end>\d+)`"
)

_STEP_JOURNAL_MOD = None


def _load_step_journal():
    global _STEP_JOURNAL_MOD
    if _STEP_JOURNAL_MOD is not None:
        return _STEP_JOURNAL_MOD
    if not STEP_JOURNAL_PATH.is_file():
        return None
    loader = importlib.machinery.SourceFileLoader("wm_step_journal", str(STEP_JOURNAL_PATH))
    spec = importlib.util.spec_from_loader("wm_step_journal", loader)
    if spec is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    loader.exec_module(mod)
    _STEP_JOURNAL_MOD = mod
    return mod


def _sha256_hex(data: str | bytes) -> str:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()


def _ast_canonical_sha256(source: str) -> str:
    tree = ast.parse(source)
    return _sha256_hex(ast.dump(tree, include_attributes=False))


def _resolve_bin(env_var: str, default_path: Path, name: str) -> str | None:
    override = os.environ.get(env_var, "").strip()
    if override:
        p = Path(override).expanduser()
        return str(p) if (p.is_file() and os.access(p, os.X_OK)) else None
    if default_path.is_file() and os.access(default_path, os.X_OK):
        return str(default_path)
    return shutil.which(name)


def probe_environment() -> dict[str, Any]:
    sandbox_bin = _resolve_bin("WM_SANDBOX_BIN", DEFAULT_WM_SANDBOX, "wm-sandbox")
    codegraph_bin = _resolve_bin("WM_CODEGRAPH_BIN", DEFAULT_WM_CODEGRAPH, "wm-codegraph")
    landlock_info: dict[str, Any] = {"landlock_supported": False, "kernel_landlock_abi": 0}
    if sandbox_bin:
        try:
            proc = subprocess.run([sandbox_bin, "--probe"], capture_output=True, text=True, timeout=5)
            if proc.returncode == 0 and proc.stdout.strip().startswith("{"):
                landlock_info = json.loads(proc.stdout)
        except Exception as exc:
            landlock_info["probe_error"] = str(exc)

    return {
        "wm_sandbox_bin": sandbox_bin,
        "wm_codegraph_bin": codegraph_bin,
        "landlock_supported": bool(landlock_info.get("landlock_supported")),
        "kernel_landlock_abi": int(landlock_info.get("kernel_landlock_abi") or 0),
        "abi_8_features": landlock_info.get("abi_8_features", {}),
        "continuity_receipt_spec": cr.SPEC_ID,
        "supported_sig_algs": dict(cr_keys.SUPPORTED_SIG_ALGS),
        "enabled_sig_algs": sorted(cr_keys.ENABLED_SIG_ALGS),
        "ml_dsa_87_enabled": "ml-dsa-87" in cr_keys.ENABLED_SIG_ALGS,
        "step_journal_available": STEP_JOURNAL_PATH.is_file(),
    }


@dataclass
class SymbolSpan:
    name: str
    kind: str
    start_line: int
    end_line: int
    start_byte: int
    end_byte: int
    codegraph_matched: bool = False


def _line_byte_offsets(source: str) -> list[int]:
    """Return 1-indexed list where offsets[line_no] is the UTF-8 byte offset of line_no."""
    offsets = [0, 0]
    pos = 0
    for line in source.splitlines(keepends=True):
        pos += len(line.encode("utf-8"))
        offsets.append(pos)
    return offsets


def _extract_python_symbols(source: str) -> dict[str, SymbolSpan]:
    tree = ast.parse(source)
    offsets = _line_byte_offsets(source)
    symbols: dict[str, SymbolSpan] = {}

    def _add(node: ast.AST, qualified_name: str, kind: str) -> None:
        start_line = getattr(node, "lineno", 1)
        end_line = getattr(node, "end_lineno", start_line) or start_line
        dec_list = getattr(node, "decorator_list", None)
        if dec_list:
            start_line = min(start_line, *(d.lineno for d in dec_list))
        start_byte = offsets[start_line] if start_line < len(offsets) else 0
        end_byte = offsets[end_line + 1] if (end_line + 1) < len(offsets) else len(source.encode("utf-8"))
        symbols[qualified_name] = SymbolSpan(
            name=qualified_name,
            kind=kind,
            start_line=start_line,
            end_line=end_line,
            start_byte=start_byte,
            end_byte=end_byte,
        )

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _add(node, node.name, "fn")
        elif isinstance(node, ast.ClassDef):
            _add(node, node.name, "class")
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    _add(sub, f"{node.name}.{sub.name}", "method")
                    if sub.name not in symbols:
                        _add(sub, sub.name, "method")
    return symbols


def _query_codegraph_defs(
    codegraph_bin: str | None,
    repo_root: Path,
    target_rel: str,
    symbol: str,
) -> tuple[bool, tuple[int, int] | None, float]:
    if not codegraph_bin:
        return False, None, 0.0
    short_sym = symbol.split(".")[-1]
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            [codegraph_bin, "defs", short_sym, "--root", str(repo_root)],
            capture_output=True,
            text=True,
            timeout=5,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if proc.returncode != 0:
            return False, None, elapsed_ms
        norm_target = Path(target_rel).as_posix()
        for line in proc.stdout.splitlines():
            m = _CODEGRAPH_DEF_RE.match(line)
            if not m:
                continue
            rel_p = Path(m.group("path")).as_posix()
            if rel_p == norm_target or norm_target.endswith("/" + rel_p) or rel_p.endswith("/" + norm_target):
                return True, (int(m.group("start")), int(m.group("end"))), elapsed_ms
        return False, None, elapsed_ms
    except Exception:
        return False, None, (time.perf_counter() - t0) * 1000.0


def validate_target_path(repo_root: Path, target_arg: str) -> tuple[bool, Path, str, str]:
    """Validate target path against traversal and symlink escapes.

    Returns (ok, resolved_target, rel_path, deny_reason).
    """
    repo_resolved = repo_root.resolve()
    raw_path = Path(target_arg)

    if ".." in raw_path.parts:
        return False, raw_path, target_arg, "path_traversal"

    candidate = raw_path if raw_path.is_absolute() else (repo_root / raw_path)

    # Check symlink on target or any parent inside repo_root
    if candidate.is_symlink():
        return False, candidate, target_arg, "symlink_escape"

    cur = candidate.parent
    while cur != repo_root and cur != cur.parent:
        if cur.is_symlink():
            return False, candidate, target_arg, "symlink_escape"
        if cur == repo_resolved:
            break
        cur = cur.parent

    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError:
        return False, candidate, target_arg, "target_not_found"

    try:
        rel = resolved.relative_to(repo_resolved)
    except ValueError:
        return False, resolved, target_arg, "path_escape_outside_repo"

    if not resolved.is_file():
        return False, resolved, rel.as_posix(), "target_not_a_file"

    return True, resolved, rel.as_posix(), ""


def _record_step_journal(
    *,
    journal_db: Path | None,
    run_id: str,
    step_key: str,
    input_data: dict[str, Any],
    output_data: dict[str, Any],
    verdict: str,
    duration_ms: float,
) -> dict[str, Any]:
    sj = _load_step_journal()
    if sj is None:
        return {"recorded": False, "reason": "wm-step-journal unavailable"}
    db_path = journal_db or sj.default_db_path()
    try:
        journal = sj.StepJournal(db_path)
        journal.open_run(run_id, label="w5-ast-sandbox", metadata={"schema": "w5-ast-sandbox/1.0"})
        step_res = journal.record_step(
            run_id,
            step_key,
            status="COMPLETED" if verdict == "ALLOW" else "FAILED",
            input_data=input_data,
            output=output_data,
            exit_code=0 if verdict == "ALLOW" else 1,
            error="" if verdict == "ALLOW" else str(output_data.get("reason") or "DENY"),
            duration_ms=float(duration_ms),
        )
        journal.close_run(run_id, status="COMPLETED" if verdict == "ALLOW" else "FAILED")
        step_id = (step_res.get("step") or {}).get("id") if isinstance(step_res, dict) else None
        return {"recorded": True, "db_path": str(db_path), "run_id": run_id, "step_id": step_id}
    except Exception as exc:
        return {"recorded": False, "reason": str(exc)}


def _build_signed_receipt(
    *,
    run_id: str,
    target_rel: str,
    pre_ast_sha256: str,
    ast_diff_sha256: str,
    post_ast_sha256: str,
    allowed_symbols: list[str],
    authorized_span: dict[str, Any],
    landlock_abi: int,
    landlock_verdict: str,
    verdict: str,
    reason: str,
    latency_ms: dict[str, float],
    key_did: str | None = None,
    private_key: Any = None,
) -> dict[str, Any]:
    if private_key is None or not key_did:
        key_did, private_key = cr_keys.generate()

    body = {
        "tool_calls": [
            {
                "tool": "wm-ast-sandbox",
                "target_file": target_rel,
                "allowed_symbols": allowed_symbols,
            }
        ],
        "egress": "none",
        "resources": {
            "landlock_abi": landlock_abi,
            "codegraph_lookup_us": int(round(latency_ms.get("codegraph_lookup_ms", 0.0) * 1000)),
            "sandbox_overhead_us": int(round(latency_ms.get("sandbox_overhead_ms", 0.0) * 1000)),
            "total_us": int(round(latency_ms.get("total_ms", 0.0) * 1000)),
        },
        "sandbox_class": f"landlock-abi-{landlock_abi}+ast-diff",
        "pre_ast_sha256": pre_ast_sha256,
        "ast_diff_sha256": ast_diff_sha256,
        "post_ast_sha256": post_ast_sha256,
        "allowed_symbols": allowed_symbols,
        "authorized_span": authorized_span,
        "landlock_abi": landlock_abi,
        "landlock_verdict": landlock_verdict,
        "verdict": verdict,
        "reason": reason,
        "step_journal_run_id": run_id,
        "sig_alg_requested": "ml-dsa-87",
        "sig_alg_used": "ed25519",
        "cose_alg_id": cr_keys.SUPPORTED_SIG_ALGS["ed25519"],
        "cose_note": (
            "ml-dsa-87 (COSE -50) is registered in continuity_receipt.keys.SUPPORTED_SIG_ALGS "
            "but not enabled in ENABLED_SIG_ALGS; signed with ed25519 (COSE -8)"
        ),
    }

    env = cr.new_envelope(
        task_id=f"w5-ast-edit:{run_id}",
        issuer_kind="agent",
        issuer_did=key_did,
        record_type="task.execution",
        seq=1,
        prev=None,
        body=body,
    )
    signed = cr.sign_receipt(env, private_key, key_did)
    return signed


def _verify_ast_diff_confinement(
    pre_source: str,
    post_source: str,
    allowed_spans: list[SymbolSpan],
    allowed_names: set[str],
) -> tuple[bool, str]:
    """Fail-closed AST & line-span verification on candidate post_source."""
    try:
        ast.parse(post_source)
    except SyntaxError as exc:
        return False, f"syntax_error: {exc.msg} (line {exc.lineno})"

    pre_lines = pre_source.splitlines(keepends=True)
    post_lines = post_source.splitlines(keepends=True)

    # Check every diff opcode: deletions/replacements in pre_lines must fall inside allowed_spans
    sm = difflib.SequenceMatcher(None, pre_lines, post_lines)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        # 1-indexed line range in pre_lines: [i1+1, i2] (or insertion point i1)
        if tag == "insert":
            # Insertion must be strictly inside an allowed span's [start_line, end_line + 1]
            in_span = any(sp.start_line <= (i1 + 1) <= (sp.end_line + 1) for sp in allowed_spans)
        else:
            # Every modified/deleted line (1-indexed: i1+1 .. i2) must be inside an allowed span
            in_span = all(
                any(sp.start_line <= ln <= sp.end_line for sp in allowed_spans)
                for ln in range(i1 + 1, i2 + 1)
            )
        if not in_span:
            return False, f"out_of_scope_line_mutation: {tag} at pre L{i1 + 1}-L{i2}"

    # Verify sibling symbols (not in allowed_names) are AST-identical and source-identical
    pre_syms = _extract_python_symbols(pre_source)
    post_syms = _extract_python_symbols(post_source)
    pre_tree = ast.parse(pre_source)
    post_tree = ast.parse(post_source)

    def _top_ast_map(tree: ast.Module) -> dict[str, str]:
        out: dict[str, str] = {}
        for n in tree.body:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                out[n.name] = ast.dump(n, include_attributes=False)
        return out

    pre_ast_map = _top_ast_map(pre_tree)
    post_ast_map = _top_ast_map(post_tree)

    for sym_name, pre_dump in pre_ast_map.items():
        if sym_name in allowed_names:
            continue
        if post_ast_map.get(sym_name) != pre_dump:
            return False, f"sibling_symbol_mutated:{sym_name}"
        if sym_name in pre_syms and sym_name in post_syms:
            pre_slice = "".join(pre_lines[pre_syms[sym_name].start_line - 1 : pre_syms[sym_name].end_line])
            post_slice = "".join(post_lines[post_syms[sym_name].start_line - 1 : post_syms[sym_name].end_line])
            if pre_slice != post_slice:
                return False, f"sibling_symbol_bytes_changed:{sym_name}"

    return True, "ok"


def apply_ast_constrained_edit(
    *,
    repo_root: Path,
    target: str,
    allowed_symbols: list[str],
    new_symbol_code: str | None = None,
    candidate_source: str | None = None,
    applier_script: Path | None = None,
    receipt_out: Path | None = None,
    journal_db: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Execute an AST-constrained edit inside Landlock ABI 8 and emit a signed receipt."""
    t_total_start = time.perf_counter()
    run_id = f"w5-{uuid.uuid4().hex[:12]}"
    repo_root = Path(repo_root)
    env_probe = probe_environment()
    landlock_abi = env_probe["kernel_landlock_abi"]

    # 1. Path traversal & symlink escape validation
    path_ok, target_resolved, target_rel, path_reason = validate_target_path(repo_root, target)
    if not path_ok:
        total_ms = (time.perf_counter() - t_total_start) * 1000.0
        receipt = _build_signed_receipt(
            run_id=run_id,
            target_rel=target_rel,
            pre_ast_sha256="",
            ast_diff_sha256="",
            post_ast_sha256="",
            allowed_symbols=allowed_symbols,
            authorized_span={"file": target_rel, "spans": []},
            landlock_abi=landlock_abi,
            landlock_verdict="DENY_PRE_SANDBOX",
            verdict="DENY",
            reason=path_reason,
            latency_ms={"codegraph_lookup_ms": 0.0, "sandbox_overhead_ms": 0.0, "total_ms": total_ms},
        )
        if receipt_out:
            receipt_out.parent.mkdir(parents=True, exist_ok=True)
            receipt_out.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
        _record_step_journal(
            journal_db=journal_db,
            run_id=run_id,
            step_key="ast_edit",
            input_data={"target": target_rel, "allowed_symbols": allowed_symbols},
            output_data={"verdict": "DENY", "reason": path_reason},
            verdict="DENY",
            duration_ms=total_ms,
        )
        return {"verdict": "DENY", "reason": path_reason, "landlock_verdict": "DENY_PRE_SANDBOX", "receipt": receipt}

    pre_source = target_resolved.read_text(encoding="utf-8")
    pre_ast_sha256 = _ast_canonical_sha256(pre_source)

    # 2. AST Symbol Envelope (wm-codegraph defs + ast.parse)
    all_syms = _extract_python_symbols(pre_source)
    allowed_spans: list[SymbolSpan] = []
    codegraph_ms_total = 0.0
    for sym in allowed_symbols:
        if sym not in all_syms:
            total_ms = (time.perf_counter() - t_total_start) * 1000.0
            reason = f"symbol_not_found:{sym}"
            receipt = _build_signed_receipt(
                run_id=run_id,
                target_rel=target_rel,
                pre_ast_sha256=pre_ast_sha256,
                ast_diff_sha256="",
                post_ast_sha256=pre_ast_sha256,
                allowed_symbols=allowed_symbols,
                authorized_span={"file": target_rel, "spans": []},
                landlock_abi=landlock_abi,
                landlock_verdict="DENY_PRE_SANDBOX",
                verdict="DENY",
                reason=reason,
                latency_ms={"codegraph_lookup_ms": codegraph_ms_total, "sandbox_overhead_ms": 0.0, "total_ms": total_ms},
            )
            if receipt_out:
                receipt_out.parent.mkdir(parents=True, exist_ok=True)
                receipt_out.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
            return {"verdict": "DENY", "reason": reason, "landlock_verdict": "DENY_PRE_SANDBOX", "receipt": receipt}

        matched, _cg_range, cg_ms = _query_codegraph_defs(
            env_probe["wm_codegraph_bin"], repo_root.resolve(), target_rel, sym
        )
        codegraph_ms_total += cg_ms
        sp = all_syms[sym]
        sp.codegraph_matched = matched
        allowed_spans.append(sp)

    authorized_span = {
        "file": target_rel,
        "spans": [asdict(s) for s in allowed_spans],
        "start_line": min(s.start_line for s in allowed_spans),
        "end_line": max(s.end_line for s in allowed_spans),
    }

    # 3. Fail closed if Landlock wm-sandbox is unavailable
    sandbox_bin = env_probe["wm_sandbox_bin"]
    if not sandbox_bin or not env_probe["landlock_supported"]:
        total_ms = (time.perf_counter() - t_total_start) * 1000.0
        reason = "landlock_sandbox_unavailable"
        receipt = _build_signed_receipt(
            run_id=run_id,
            target_rel=target_rel,
            pre_ast_sha256=pre_ast_sha256,
            ast_diff_sha256="",
            post_ast_sha256=pre_ast_sha256,
            allowed_symbols=allowed_symbols,
            authorized_span=authorized_span,
            landlock_abi=landlock_abi,
            landlock_verdict="DENY_UNAVAILABLE",
            verdict="DENY",
            reason=reason,
            latency_ms={"codegraph_lookup_ms": codegraph_ms_total, "sandbox_overhead_ms": 0.0, "total_ms": total_ms},
        )
        if receipt_out:
            receipt_out.parent.mkdir(parents=True, exist_ok=True)
            receipt_out.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
        return {"verdict": "DENY", "reason": reason, "landlock_verdict": "DENY_UNAVAILABLE", "receipt": receipt}

    # 4. Run applier inside Landlock ABI 8 sandbox (--ro repo_root, --rw isolated staging_dir)
    stage_base = Path(os.environ.get("WM_AST_SANDBOX_STAGE_DIR") or str(DEFAULT_STAGE_ROOT))
    staging_dir = stage_base / run_id
    staging_dir.mkdir(parents=True, exist_ok=True)
    staged_out = staging_dir / "staged_target.py"
    sandbox_overhead_ms = 0.0
    landlock_verdict = "ALLOW"
    verdict = "ALLOW"
    reason = "ok"
    post_source = pre_source

    try:
        if applier_script is not None:
            script_in_stage = staging_dir / "applier_exec.py"
            shutil.copyfile(applier_script, script_in_stage)
        else:
            payload_file = staging_dir / "payload.json"
            if candidate_source is not None:
                payload = {"mode": "candidate", "candidate_source": candidate_source}
            elif new_symbol_code is not None:
                if len(allowed_spans) != 1:
                    raise ValueError("--new-symbol-code requires exactly 1 --symbol")
                payload = {
                    "mode": "replace_span",
                    "start_line": allowed_spans[0].start_line,
                    "end_line": allowed_spans[0].end_line,
                    "new_code": new_symbol_code,
                }
            else:
                raise ValueError("Must provide --new-symbol-code, --candidate-file, or --applier-script")
            payload_file.write_text(json.dumps(payload), encoding="utf-8")

            script_in_stage = staging_dir / "applier_exec.py"
            script_in_stage.write_text(
                (
                    "import json, pathlib, sys\n"
                    "target = pathlib.Path(sys.argv[1])\n"
                    "payload = json.loads(pathlib.Path(sys.argv[2]).read_text(encoding='utf-8'))\n"
                    "out = pathlib.Path(sys.argv[3])\n"
                    "src = target.read_text(encoding='utf-8')\n"
                    "if payload['mode'] == 'candidate':\n"
                    "    out.write_text(payload['candidate_source'], encoding='utf-8')\n"
                    "else:\n"
                    "    lines = src.splitlines(keepends=True)\n"
                    "    new_c = payload['new_code']\n"
                    "    if not new_c.endswith('\\n'):\n"
                    "        new_c += '\\n'\n"
                    "    s = payload['start_line'] - 1\n"
                    "    e = payload['end_line']\n"
                    "    out.write_text(''.join(lines[:s] + [new_c] + lines[e:]), encoding='utf-8')\n"
                ),
                encoding="utf-8",
            )

        ro_paths = ":".join(
            [
                "/usr",
                "/lib",
                "/lib64",
                "/bin",
                "/sbin",
                "/etc",
                "/proc",
                str(repo_root.resolve()),
            ]
        )
        cmd = [
            sandbox_bin,
            "--ro",
            ro_paths,
            "--rw",
            str(staging_dir),
            "--",
            sys.executable,
            "-S",
            "-B",
            str(script_in_stage),
            str(target_resolved),
            str(staging_dir / "payload.json"),
            str(staged_out),
        ]
        t_sb = time.perf_counter()
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        sandbox_overhead_ms = (time.perf_counter() - t_sb) * 1000.0

        if proc.returncode != 0:
            verdict = "DENY"
            err_tail = (proc.stderr or "").strip()
            if "PermissionError" in err_tail or "Permission denied" in err_tail or "Errno 13" in err_tail:
                landlock_verdict = "DENY_LANDLOCK_EACCES"
                reason = f"landlock_eacces: {err_tail.splitlines()[-1][:200]}"
            else:
                landlock_verdict = f"DENY_SANDBOX_RC_{proc.returncode}"
                reason = f"sandbox_failed_rc_{proc.returncode}: {err_tail.splitlines()[-1][:200] if err_tail else 'unknown'}"
        elif not staged_out.is_file():
            verdict = "DENY"
            landlock_verdict = "DENY_NO_STAGED_OUTPUT"
            reason = "staged_output_missing"
        else:
            candidate_text = staged_out.read_text(encoding="utf-8")
            ast_ok, ast_reason = _verify_ast_diff_confinement(
                pre_source, candidate_text, allowed_spans, set(allowed_symbols)
            )
            if not ast_ok:
                verdict = "DENY"
                landlock_verdict = "ALLOW_SANDBOX_DENY_AST_GATE"
                reason = ast_reason
            else:
                post_source = candidate_text
                if not dry_run:
                    target_resolved.write_text(post_source, encoding="utf-8")
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)

    # 5. Compute hashes, step journal, and signed CPR receipt
    post_ast_sha256 = _ast_canonical_sha256(post_source) if verdict == "ALLOW" else pre_ast_sha256
    diff_text = "".join(
        difflib.unified_diff(
            pre_source.splitlines(keepends=True),
            post_source.splitlines(keepends=True),
            fromfile=f"a/{target_rel}",
            tofile=f"b/{target_rel}",
        )
    )
    ast_diff_sha256 = _sha256_hex(diff_text)
    total_ms = (time.perf_counter() - t_total_start) * 1000.0
    latency_ms = {
        "codegraph_lookup_ms": round(codegraph_ms_total, 3),
        "sandbox_overhead_ms": round(sandbox_overhead_ms, 3),
        "total_ms": round(total_ms, 3),
    }

    receipt = _build_signed_receipt(
        run_id=run_id,
        target_rel=target_rel,
        pre_ast_sha256=pre_ast_sha256,
        ast_diff_sha256=ast_diff_sha256,
        post_ast_sha256=post_ast_sha256,
        allowed_symbols=allowed_symbols,
        authorized_span=authorized_span,
        landlock_abi=landlock_abi,
        landlock_verdict=landlock_verdict,
        verdict=verdict,
        reason=reason,
        latency_ms=latency_ms,
    )
    if receipt_out:
        receipt_out.parent.mkdir(parents=True, exist_ok=True)
        receipt_out.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")

    journal_res = _record_step_journal(
        journal_db=journal_db,
        run_id=run_id,
        step_key="ast_edit",
        input_data={"target": target_rel, "allowed_symbols": allowed_symbols, "pre_ast_sha256": pre_ast_sha256},
        output_data={
            "verdict": verdict,
            "reason": reason,
            "landlock_verdict": landlock_verdict,
            "post_ast_sha256": post_ast_sha256,
            "ast_diff_sha256": ast_diff_sha256,
        },
        verdict=verdict,
        duration_ms=total_ms,
    )

    return {
        "verdict": verdict,
        "reason": reason,
        "landlock_abi": landlock_abi,
        "landlock_verdict": landlock_verdict,
        "pre_ast_sha256": pre_ast_sha256,
        "ast_diff_sha256": ast_diff_sha256,
        "post_ast_sha256": post_ast_sha256,
        "latency_ms": latency_ms,
        "journal": journal_res,
        "receipt": receipt,
    }


def verify_receipt_file(receipt_path: Path, *, target_file: Path | None = None) -> dict[str, Any]:
    """Offline cryptographic + SHA-256 replay verification of a W5 receipt."""
    if not receipt_path.is_file():
        return {"valid": False, "error": f"receipt_not_found: {receipt_path}"}

    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"valid": False, "error": f"invalid_json: {exc}"}

    if not isinstance(receipt, dict):
        return {"valid": False, "error": "receipt_not_an_object"}

    body = receipt.get("body")
    sig = receipt.get("sig")
    if not isinstance(body, dict) or not isinstance(sig, dict):
        return {"valid": False, "error": "missing_body_or_sig"}

    try:
        cr_records.validate_body(receipt.get("type", ""), body, receipt.get("spec"))
    except Exception as exc:
        return {"valid": False, "error": f"schema_validation_failed: {exc}"}

    alg = sig.get("alg")
    key_did = sig.get("key")
    sig_val = sig.get("value")
    if not isinstance(alg, str) or not isinstance(key_did, str) or not isinstance(sig_val, str):
        return {"valid": False, "error": "malformed_sig_block"}

    unsigned = {k: v for k, v in receipt.items() if k != "sig"}
    try:
        sig_ok = cr_keys.verify_with_alg(alg, key_did, cr.canonical_bytes(unsigned), sig_val)
    except Exception as exc:
        return {"valid": False, "error": f"sig_dispatch_error: {exc}"}

    if not sig_ok:
        return {"valid": False, "error": "cryptographic_signature_invalid"}

    # Verify required W5 attestation fields & SHA-256 format
    for hfield in ("pre_ast_sha256", "ast_diff_sha256", "post_ast_sha256"):
        val = body.get(hfield, "")
        if val != "" and (not isinstance(val, str) or len(val) != 64 or not all(c in "0123456789abcdef" for c in val)):
            return {"valid": False, "error": f"malformed_hash:{hfield}"}

    if target_file is not None:
        if not target_file.is_file():
            return {"valid": False, "error": f"target_file_missing:{target_file}"}
        disk_ast_hash = _ast_canonical_sha256(target_file.read_text(encoding="utf-8"))
        expected_hash = body.get("post_ast_sha256") if body.get("verdict") == "ALLOW" else body.get("pre_ast_sha256")
        if expected_hash and disk_ast_hash != expected_hash:
            return {
                "valid": False,
                "error": "disk_ast_sha256_mismatch",
                "expected": expected_hash,
                "actual": disk_ast_hash,
            }

    return {
        "valid": True,
        "verdict": body.get("verdict"),
        "landlock_abi": body.get("landlock_abi"),
        "landlock_verdict": body.get("landlock_verdict"),
        "sig_alg": alg,
        "key_did": key_did,
        "pre_ast_sha256": body.get("pre_ast_sha256"),
        "post_ast_sha256": body.get("post_ast_sha256"),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="wm-ast-sandbox", description="W5 AST-Diff Constrained Edit Sandbox")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("probe", help="Probe Landlock ABI, wm-codegraph, and continuity_receipt")

    p_apply = sub.add_parser("apply", help="Apply an AST-constrained edit inside Landlock")
    p_apply.add_argument("--repo", default=".", help="Repository root directory")
    p_apply.add_argument("--target", required=True, help="Target Python file")
    p_apply.add_argument("--symbol", action="append", required=True, help="Allowed symbol name (repeatable)")
    p_apply.add_argument("--new-symbol-code", default=None, help="Replacement source for single allowed symbol")
    p_apply.add_argument("--candidate-file", default=None, help="File containing candidate full source")
    p_apply.add_argument("--applier-script", default=None, help="Custom applier script to run inside Landlock")
    p_apply.add_argument("--receipt-out", default=None, help="Path to write signed continuity_receipt JSON")
    p_apply.add_argument("--journal-db", default=None, help="Override wm-step-journal SQLite DB path")
    p_apply.add_argument("--dry-run", action="store_true", help="Do not mutate target file even on ALLOW")
    p_apply.add_argument("--json", action="store_true", help="Emit JSON result")

    p_ver = sub.add_parser("verify", help="Offline verify a signed W5 receipt")
    p_ver.add_argument("receipt", help="Path to receipt JSON")
    p_ver.add_argument("--target", default=None, help="Optional target file on disk to verify AST hash")
    p_ver.add_argument("--json", action="store_true", help="Emit JSON result")

    args = parser.parse_args(argv)

    if args.cmd == "probe":
        print(json.dumps(probe_environment(), indent=2))
        return 0

    if args.cmd == "apply":
        cand_src = Path(args.candidate_file).read_text(encoding="utf-8") if args.candidate_file else None
        applier_p = Path(args.applier_script) if args.applier_script else None
        receipt_p = Path(args.receipt_out) if args.receipt_out else None
        journal_p = Path(args.journal_db) if args.journal_db else None
        res = apply_ast_constrained_edit(
            repo_root=Path(args.repo),
            target=args.target,
            allowed_symbols=args.symbol,
            new_symbol_code=args.new_symbol_code,
            candidate_source=cand_src,
            applier_script=applier_p,
            receipt_out=receipt_p,
            journal_db=journal_p,
            dry_run=args.dry_run,
        )
        print(json.dumps(res, indent=2))
        return 0 if res["verdict"] == "ALLOW" else 1

    if args.cmd == "verify":
        target_p = Path(args.target) if args.target else None
        res = verify_receipt_file(Path(args.receipt), target_file=target_p)
        print(json.dumps(res, indent=2))
        return 0 if res["valid"] else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
