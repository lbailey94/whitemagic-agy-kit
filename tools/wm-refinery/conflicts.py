"""Path/Symbol conflict pre-check (Stage a) and Catuskoti 4-valued conflict gate (Stage d)."""
from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .vcs import VCSAdapter

CODEGRAPH_LINE_RE = re.compile(r"^\s*L(\d+)-L(\d+)\s+\[([^\]]+)\]\s+(.+?)(?:\s*//.*)?$")
GENERIC_SYM_RE = re.compile(
    r"^\s*(?:export\s+)?(?:async\s+)?(?:def|class|fn|pub\s+fn|function|func|const|let|type|interface)\s+([A-Za-z_][A-Za-z0-9_]*)"
)

# Policy / Rule assertion extractors for Catuskoti 4-valued contradiction detection
ENV_LOCK_RE = re.compile(r"\b(NO_CLAUDE|NO_GROK|ZERO_EA|NO_VERTEX|ZERO_GPU_COLLISION|NO_PUSH|OUTBOUND_COMMS|WM_[A-Z0-9_]{2,40})\s*=\s*([A-Za-z0-9._:/-]+)")
YAML_BOOL_RE = re.compile(r"^\s*([a-zA-Z][a-zA-Z0-9_.-]{2,48})\s*:\s*(true|false|yes|no|on|off|0|1|hold|allow|deny)\s*(?:#.*)?$", re.IGNORECASE)
RULE_DIRECTIVE_RE = re.compile(r"\b(MUST|NEVER|FORBID|ALLOW|REQUIRE)\s+([a-zA-Z0-9_.:/-]{3,40})\b")

IMMUTABLE_LOCKS: dict[str, set[str]] = {
    "NO_CLAUDE": {"1", "true", "yes"},
    "NO_GROK": {"1", "true", "yes"},
    "ZERO_EA": {"1", "true", "yes"},
    "NO_VERTEX": {"1", "true", "yes"},
    "NO_PUSH": {"1", "true", "yes"},
    "OUTBOUND_COMMS": {"hold", "HOLD"},
}


def resolve_codegraph_bin(explicit: str | Path | None = None) -> str | None:
    candidates: list[Path] = []
    if explicit is not None:
        candidates.append(Path(explicit).expanduser())
    env_b = (os.environ.get("WM_CODEGRAPH_BIN") or "").strip()
    if env_b:
        candidates.append(Path(env_b).expanduser())
    w = shutil.which("wm-codegraph")
    if w:
        candidates.append(Path(w))
    candidates.append(Path.home() / ".local" / "bin" / "wm-codegraph")
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def _python_symbol_spans(path: Path) -> list[tuple[int, int, str]]:
    try:
        src = path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(src, filename=str(path))
    except (SyntaxError, OSError):
        return []
    spans: list[tuple[int, int, str]] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            spans.append((node.lineno, getattr(node, "end_lineno", node.lineno) or node.lineno, node.name))
        elif isinstance(node, ast.ClassDef):
            spans.append((node.lineno, getattr(node, "end_lineno", node.lineno) or node.lineno, node.name))
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    spans.append(
                        (sub.lineno, getattr(sub, "end_lineno", sub.lineno) or sub.lineno, f"{node.name}.{sub.name}")
                    )
    return spans


def _generic_symbol_spans(path: Path) -> list[tuple[int, int, str]]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    hits: list[tuple[int, str]] = []
    for idx, line in enumerate(lines, start=1):
        m = GENERIC_SYM_RE.match(line)
        if m:
            hits.append((idx, m.group(1)))
    spans: list[tuple[int, int, str]] = []
    for i, (start, name) in enumerate(hits):
        end = hits[i + 1][0] - 1 if i + 1 < len(hits) else len(lines)
        spans.append((start, max(start, end), name))
    return spans


def _codegraph_symbol_spans(codegraph_bin: str, repo_root: Path, rel_path: str) -> list[tuple[int, int, str]]:
    try:
        proc = subprocess.run(
            [codegraph_bin, "skeleton", rel_path, "--root", str(repo_root)],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0:
            return []
        spans: list[tuple[int, int, str]] = []
        for ln in proc.stdout.splitlines():
            m = CODEGRAPH_LINE_RE.match(ln)
            if not m:
                continue
            s_line, e_line, _kind, sig = int(m.group(1)), int(m.group(2)), m.group(3), m.group(4).strip()
            # Extract compact symbol name from signature
            sym_m = re.search(r"\b(?:fn|def|class|struct|enum|function|func|const|type)\s+([A-Za-z_][A-Za-z0-9_]*)", sig)
            sym_name = sym_m.group(1) if sym_m else sig.split("(", 1)[0].split(":", 1)[0].strip()[:48]
            if sym_name:
                spans.append((s_line, e_line, sym_name))
        return spans
    except (OSError, subprocess.SubprocessError):
        return []


def touched_symbols_for_branch(
    vcs: VCSAdapter,
    *,
    base: str,
    branch: str,
    codegraph_bin: str | None = None,
) -> dict[str, Any]:
    """Compute changed files, modified line map, and touched symbols for one branch."""
    changed = vcs.changed_files(base, branch)
    line_map, added_lines = vcs.changed_line_map_and_added(base, branch)
    cg = resolve_codegraph_bin(codegraph_bin)
    sym_map: dict[str, set[str]] = {}
    used_codegraph = False

    for rel in changed:
        lines_hit = line_map.get(rel, set())
        fp = vcs.repo_root / rel
        spans: list[tuple[int, int, str]] = []
        if cg and fp.is_file():
            spans = _codegraph_symbol_spans(cg, vcs.repo_root, rel)
            if spans:
                used_codegraph = True
        if not spans and fp.is_file():
            if fp.suffix == ".py":
                spans = _python_symbol_spans(fp)
            else:
                spans = _generic_symbol_spans(fp)
        for s_line, e_line, name in spans:
            if any(s_line <= ln <= e_line for ln in lines_hit):
                sym_map.setdefault(rel, set()).add(name)

    return {
        "branch": branch,
        "changed_files": changed,
        "line_map": {k: sorted(v) for k, v in line_map.items()},
        "symbols": {k: sorted(v) for k, v in sym_map.items()},
        "added_lines": added_lines,
        "used_codegraph": used_codegraph,
    }


def precheck_conflicts(
    vcs: VCSAdapter,
    *,
    base: str,
    branches: list[str],
    codegraph_bin: str | None = None,
    strict_symbols: bool = False,
) -> dict[str, Any]:
    """Stage (a): Path and symbol conflict pre-check across branches & target."""
    branch_info: dict[str, dict[str, Any]] = {}
    for br in branches:
        branch_info[br] = touched_symbols_for_branch(vcs, base=base, branch=br, codegraph_bin=codegraph_bin)

    file_owners: dict[str, list[str]] = {}
    symbol_owners: dict[str, list[str]] = {}
    for br, info in branch_info.items():
        for f in info["changed_files"]:
            file_owners.setdefault(f, []).append(br)
        for f, syms in info["symbols"].items():
            for sym in syms:
                symbol_owners.setdefault(f"{f}::{sym}", []).append(br)

    overlapping_files = {f: owners for f, owners in sorted(file_owners.items()) if len(owners) > 1}
    overlapping_symbols = {s: owners for s, owners in sorted(symbol_owners.items()) if len(owners) > 1}

    blocked = bool(strict_symbols and overlapping_symbols)
    return {
        "stage": "path_symbol_precheck",
        "ok": not blocked,
        "strict_symbols": strict_symbols,
        "codegraph_used": any(v["used_codegraph"] for v in branch_info.values()),
        "overlapping_files": overlapping_files,
        "overlapping_symbols": overlapping_symbols,
        "branches": {
            br: {
                "changed_files": info["changed_files"],
                "symbols": info["symbols"],
            }
            for br, info in branch_info.items()
        },
        "_added_lines_by_branch": {br: info["added_lines"] for br, info in branch_info.items()},
    }


def _extract_assertions(added_lines: list[tuple[str, str]]) -> tuple[dict[str, set[str]], list[str]]:
    """Extract normalized policy/rule assertions and frame errors from added lines."""
    assertions: dict[str, set[str]] = {}
    frame_errors: list[str] = []

    for rel, line in added_lines:
        if "\x00" in line:
            frame_errors.append(f"K0b:null_byte:{rel}")
            continue
        stripped = line.strip()
        if not stripped:
            continue

        for m in ENV_LOCK_RE.finditer(line):
            k, v = m.group(1), m.group(2).lower()
            assertions.setdefault(f"env:{k}", set()).add(v)

        ym = YAML_BOOL_RE.match(line)
        if ym:
            k, v = ym.group(1).lower(), ym.group(2).lower()
            if v in ("true", "yes", "on", "1"):
                v_norm = "true"
            elif v in ("false", "no", "off", "0"):
                v_norm = "false"
            else:
                v_norm = v
            assertions.setdefault(f"cfg:{k}", set()).add(v_norm)

        for rm in RULE_DIRECTIVE_RE.finditer(line):
            pol, topic = rm.group(1).upper(), rm.group(2).lower()
            polarity = "allow" if pol in ("MUST", "ALLOW", "REQUIRE") else "forbid"
            assertions.setdefault(f"rule:{topic}", set()).add(polarity)

    return assertions, frame_errors


def _run_external_catuskoti_gate(quads_path: Path) -> dict[str, Any] | None:
    gate_candidates = [
        Path.home() / ".local" / "bin" / "wm_catuskoti_gate.py",
        Path(__file__).resolve().parents[2] / "bin" / "wm_catuskoti_gate.py",
    ]
    for cand in gate_candidates:
        if cand.is_file():
            try:
                proc = subprocess.run(
                    ["python3", str(cand), "--quads", str(quads_path), "--json"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                if proc.stdout.strip().startswith("{"):
                    return json.loads(proc.stdout)
            except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
                return None
    return None


def evaluate_catuskoti_conflicts(
    added_lines_by_branch: dict[str, list[tuple[str, str]]],
    *,
    strict: bool = False,
    quads_path: str | Path | None = None,
    explicit_status: str | None = None,
) -> dict[str, Any]:
    """Stage (d): Catuskoti 4-valued conflict gate (`K1|K2|K3|K4|K0a|K0b`).

    - K1: Confirmed consistent policy assertions across branches (`t=1, f=0`)
    - K2: Negated / immutable policy lock violated (`t=0, f=1`) -> BLOCK
    - K3: Contradiction across branches or rules (`t=1, f=1`) -> BLOCK
    - K4: Neither / novel (no policy assertions touched) (`t=0, f=0`) -> PASS (unless strict=True)
    - K0a / K0b: Frame rejection (malformed input / null byte) -> BLOCK
    """
    if explicit_status and explicit_status in ("K1", "K2", "K3", "K4", "K0a", "K0b"):
        blocked = explicit_status in ("K2", "K3", "K0a", "K0b") or (strict and explicit_status == "K4")
        return {
            "stage": "catuskoti_gate",
            "corner": explicit_status,
            "ok": not blocked,
            "blocked": blocked,
            "contradictions": [],
            "negations": [],
            "frame_errors": [],
            "reason": f"explicit:{explicit_status}",
        }

    if quads_path is not None:
        ext = _run_external_catuskoti_gate(Path(quads_path))
        if ext is not None:
            blocked = bool(ext.get("blocked", False))
            counts = ext.get("counts") or {}
            corner = "K3" if counts.get("K3", 0) else ("K0a" if counts.get("K0a", 0) else ("K0b" if counts.get("K0b", 0) else "K1"))
            return {
                "stage": "catuskoti_gate",
                "corner": corner,
                "ok": not blocked,
                "blocked": blocked,
                "external_gate": ext,
                "contradictions": ext.get("blocked_items") or [],
                "negations": [],
                "frame_errors": [],
                "reason": "external:wm_catuskoti_gate",
            }

    if not added_lines_by_branch:
        return {
            "stage": "catuskoti_gate",
            "corner": "K0a" if strict else "K4",
            "ok": not strict,
            "blocked": strict,
            "contradictions": [],
            "negations": [],
            "frame_errors": ["K0a:empty_branch_map"] if strict else [],
            "reason": "empty_branch_map",
        }

    global_assertions: dict[str, dict[str, set[str]]] = {}
    negations: list[dict[str, Any]] = []
    frame_errors: list[str] = []
    total_assertions = 0

    for br, lines in added_lines_by_branch.items():
        br_asserts, errs = _extract_assertions(lines)
        frame_errors.extend(f"{br}:{e}" for e in errs)
        for key, vals in br_asserts.items():
            total_assertions += len(vals)
            global_assertions.setdefault(key, {})[br] = vals
            # Check immutable locks
            if key.startswith("env:"):
                env_name = key[4:]
                if env_name in IMMUTABLE_LOCKS:
                    allowed = {v.lower() for v in IMMUTABLE_LOCKS[env_name]}
                    bad = [v for v in vals if v.lower() not in allowed]
                    if bad:
                        negations.append({"branch": br, "key": key, "values": sorted(bad), "expected": sorted(allowed)})

    contradictions: list[dict[str, Any]] = []
    for key, per_branch in sorted(global_assertions.items()):
        all_vals: set[str] = set()
        for vals in per_branch.values():
            all_vals.update(vals)
        if len(all_vals) > 1:
            contradictions.append(
                {
                    "key": key,
                    "values": sorted(all_vals),
                    "branches": {br: sorted(vs) for br, vs in sorted(per_branch.items())},
                }
            )

    if frame_errors:
        corner = "K0b" if any("K0b" in e for e in frame_errors) else "K0a"
        blocked = True
        reason = "frame_error"
    elif contradictions:
        corner = "K3"
        blocked = True
        reason = f"contradictory_policy_assertions:{len(contradictions)}"
    elif negations:
        corner = "K2"
        blocked = True
        reason = f"immutable_lock_negated:{len(negations)}"
    elif total_assertions > 0:
        corner = "K1"
        blocked = False
        reason = "consistent_policy_assertions"
    else:
        corner = "K4"
        blocked = bool(strict)
        reason = "novel_neutral_no_policy_assertions"

    return {
        "stage": "catuskoti_gate",
        "corner": corner,
        "ok": not blocked,
        "blocked": blocked,
        "contradictions": contradictions,
        "negations": negations,
        "frame_errors": frame_errors,
        "assertions_checked": total_assertions,
        "reason": reason,
    }
