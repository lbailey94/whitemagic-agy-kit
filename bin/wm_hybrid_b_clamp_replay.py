#!/usr/bin/env python3
"""Hybrid B: AST-Snapped Byte-Budget Clamping & Inaugural $0 Catuskoti
DialecticalTension A/B Replay vs Flat <=80L Line Clamping (Blueprint §8.2).

Strictly read-only against agy_telemetry.jsonl, wm_fast_stats.jsonl,
sim_ledger.jsonl, and workspace source files.
"""
from __future__ import annotations

import ast
import hashlib
import json
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

DEFAULT_TELEMETRY = "/home/lucas/.local/share/whitemagic/agy_telemetry.jsonl"
DEFAULT_FAST_STATS = "/home/lucas/.local/share/whitemagic/wm_fast_stats.jsonl"
DEFAULT_SIM_LEDGER = "/home/lucas/.local/share/whitemagic/sim_ledger.jsonl"

FLAT_CLAMP_LINES = 80
JSONL_MAX_LINES = 40
AST_SNAP_SLACK_LINES = 20

# Regime UTF-8 byte budgets
BUDGET_NOMINAL_BYTES = 16 * 1024   # <120k ctx
BUDGET_ELEVATED_BYTES = 10 * 1024  # 120k-160k ctx
BUDGET_HIGH_BYTES = 6 * 1024       # >=160k ctx

WIDE_EXTENSIONS = frozenset({".jsonl", ".log", ".ndjson"})
CODE_EXTENSIONS = frozenset({".py", ".rs", ".ts", ".tsx", ".js", ".jsx", ".go", ".sh"})
DOC_EXTENSIONS = frozenset({".md", ".rst", ".txt", ".toml", ".yaml", ".yml"})

_HEADING_RE = re.compile(r"^\s*(?:#{1,6}\s+|(?:pub\s+)?(?:async\s+)?(?:fn|struct|enum|impl|class|def|function|export\s+(?:default\s+)?(?:function|class))\s+)")


@dataclass
class ClampResult:
    policy: str
    file_class: str
    start_line: int
    end_line: int
    returned_lines: int
    returned_bytes: int
    est_tokens: int
    snapped_to_boundary: bool
    chopped_mid_block: bool
    extra_round_trips: int


def regime_byte_budget(ctx_tokens: int) -> int:
    if ctx_tokens >= 160_000:
        return BUDGET_HIGH_BYTES
    if ctx_tokens >= 120_000:
        return BUDGET_ELEVATED_BYTES
    return BUDGET_NOMINAL_BYTES


def classify_file(path: str) -> str:
    ext = Path(path).suffix.lower()
    if ext in WIDE_EXTENSIONS:
        return "wide_jsonl"
    if ext in CODE_EXTENSIONS:
        return "source_code"
    if ext in DOC_EXTENSIONS:
        return "doc"
    return "other"


def _find_python_blocks(text: str) -> List[Tuple[int, int]]:
    """Return 1-based inclusive (start, end) ranges for top-level/class defs."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    blocks: List[Tuple[int, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            end = getattr(node, "end_lineno", None)
            if end is not None and end >= node.lineno:
                blocks.append((node.lineno, end))
    blocks.sort(key=lambda r: (r[0], -(r[1] - r[0])))
    return blocks


def _find_heuristic_blocks(lines: Sequence[str]) -> List[Tuple[int, int]]:
    """Find section/function blocks via headings or def/fn/class declarations."""
    starts: List[int] = []
    for idx, line in enumerate(lines, 1):
        if _HEADING_RE.match(line):
            starts.append(idx)
    if not starts:
        return []
    blocks: List[Tuple[int, int]] = []
    n = len(lines)
    for i, s in enumerate(starts):
        e = starts[i + 1] - 1 if (i + 1 < len(starts)) else n
        if e >= s:
            blocks.append((s, e))
    return blocks


def _slice_bytes(lines: Sequence[str], start_line: int, end_line: int) -> int:
    lo = max(0, start_line - 1)
    hi = min(len(lines), end_line)
    return sum(len(lines[i].encode("utf-8")) for i in range(lo, hi))


def _is_inside_block(line: int, blocks: Sequence[Tuple[int, int]]) -> Optional[Tuple[int, int]]:
    """Return smallest enclosing block containing `line` strictly inside (not exact boundary)."""
    best: Optional[Tuple[int, int]] = None
    for s, e in blocks:
        if s < line < e:
            if best is None or (e - s) < (best[1] - best[0]):
                best = (s, e)
    return best


def clamp_flat_80l(
    lines: Sequence[str],
    req_start: int,
    req_end: int,
    file_path: str,
    blocks: Optional[Sequence[Tuple[int, int]]] = None,
) -> ClampResult:
    """Baseline policy: flat <=80L cap regardless of byte size or AST boundaries."""
    n = len(lines)
    s = max(1, min(req_start, max(1, n)))
    raw_e = max(s, min(req_end, n))
    e = min(raw_e, s + FLAT_CLAMP_LINES - 1)
    nbytes = _slice_bytes(lines, s, e)
    fclass = classify_file(file_path)
    blk_list = blocks if blocks is not None else []
    chopped = False
    extra_rt = 0
    if fclass != "wide_jsonl" and e < n:
        enc = _is_inside_block(e, blk_list)
        if enc is not None:
            chopped = True
            # Need at least 1 continuation read per truncated enclosing block span
            rem_lines = enc[1] - e
            extra_rt = max(1, int(math.ceil(rem_lines / float(FLAT_CLAMP_LINES))))
    return ClampResult(
        policy="flat_80l",
        file_class=fclass,
        start_line=s,
        end_line=e,
        returned_lines=max(0, e - s + 1) if n else 0,
        returned_bytes=nbytes,
        est_tokens=(nbytes + 3) // 4,
        snapped_to_boundary=False,
        chopped_mid_block=chopped,
        extra_round_trips=extra_rt,
    )


def clamp_hybrid_b(
    lines: Sequence[str],
    req_start: int,
    req_end: int,
    file_path: str,
    ctx_tokens: int,
    blocks: Optional[Sequence[Tuple[int, int]]] = None,
) -> ClampResult:
    """Hybrid B: UTF-8 byte-budget primary + file-class split + AST/section snap (±20L)."""
    n = len(lines)
    fclass = classify_file(file_path)
    budget = regime_byte_budget(ctx_tokens)
    s = max(1, min(req_start, max(1, n)))
    target_e = max(s, min(req_end, n))

    if fclass == "wide_jsonl":
        # Hard line clamp <=40L AND byte budget on wide JSONL/logs
        e = min(target_e, s + JSONL_MAX_LINES - 1)
        cur_bytes = 0
        final_e = s - 1
        for ln in range(s, e + 1):
            lb = len(lines[ln - 1].encode("utf-8"))
            if final_e >= s and cur_bytes + lb > budget:
                break
            cur_bytes += lb
            final_e = ln
        if final_e < s and n >= s:
            final_e = s
            cur_bytes = min(budget, len(lines[s - 1].encode("utf-8")))
        return ClampResult(
            policy="hybrid_b",
            file_class=fclass,
            start_line=s,
            end_line=final_e,
            returned_lines=max(0, final_e - s + 1) if n else 0,
            returned_bytes=cur_bytes,
            est_tokens=(cur_bytes + 3) // 4,
            snapped_to_boundary=False,
            chopped_mid_block=False,
            extra_round_trips=0,
        )

    # Source code / docs: fill up to UTF-8 byte budget, then snap cleanly to AST/section boundary (±20L)
    cur_bytes = 0
    e = s - 1
    for ln in range(s, target_e + 1):
        lb = len(lines[ln - 1].encode("utf-8"))
        if e >= s and cur_bytes + lb > budget:
            break
        cur_bytes += lb
        e = ln
    if e < s and n >= s:
        e = s
        cur_bytes = len(lines[s - 1].encode("utf-8"))

    blk_list = blocks if blocks is not None else []
    snapped = False
    chopped = False
    extra_rt = 0

    if e < n and blk_list:
        enc = _is_inside_block(e, blk_list)
        if enc is not None:
            blk_s, blk_e = enc
            # Try snapping forward up to +AST_SNAP_SLACK_LINES to close the enclosing block cleanly
            if blk_e - e <= AST_SNAP_SLACK_LINES:
                snap_bytes = _slice_bytes(lines, s, blk_e)
                # Allow small slack (+15%) to preserve edit anchor integrity
                if snap_bytes <= int(budget * 1.15):
                    e = blk_e
                    cur_bytes = snap_bytes
                    snapped = True
            if not snapped:
                # Try snapping backward to the block start (if it stays valid and >=5 lines)
                back_e = max(s, blk_s - 1)
                if e - back_e <= AST_SNAP_SLACK_LINES and back_e >= s + 4:
                    e = back_e
                    cur_bytes = _slice_bytes(lines, s, e)
                    snapped = True
                else:
                    chopped = True
                    extra_rt = 1

    return ClampResult(
        policy="hybrid_b",
        file_class=fclass,
        start_line=s,
        end_line=e,
        returned_lines=max(0, e - s + 1) if n else 0,
        returned_bytes=cur_bytes,
        est_tokens=(cur_bytes + 3) // 4,
        snapped_to_boundary=snapped,
        chopped_mid_block=chopped,
        extra_round_trips=extra_rt,
    )


def _load_corpus_files(repo_root: str) -> List[Tuple[str, List[str], List[Tuple[int, int]]]]:
    """Load real Python/Markdown files from the repo for realistic AST snapping."""
    corpus: List[Tuple[str, List[str], List[Tuple[int, int]]]] = []
    root = Path(repo_root)
    py_files = sorted(list((root / "bin").glob("*.py")) + list((root / "tests").glob("test_*.py")))
    for fp in py_files[:20]:
        try:
            text = fp.read_text(encoding="utf-8", errors="replace")
            lines = text.splitlines(keepends=True)
            if len(lines) >= 120:
                corpus.append((str(fp), lines, _find_python_blocks(text)))
        except Exception:
            continue
    return corpus


def _load_jsonl_sample(path: str, max_lines: int = 200) -> Tuple[str, List[str], List[Tuple[int, int]]]:
    lines: List[str] = []
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for i, ln in enumerate(f):
                if i >= max_lines:
                    break
                lines.append(ln)
    return (path, lines, [])


def run_ab_replay(
    telemetry_path: str = DEFAULT_TELEMETRY,
    fast_stats_path: str = DEFAULT_FAST_STATS,
    sim_ledger_path: str = DEFAULT_SIM_LEDGER,
    repo_root: Optional[str] = None,
    n_trajectories: int = 50,
) -> Dict[str, Any]:
    if repo_root is None:
        repo_root = str(Path(__file__).resolve().parent.parent)

    # Load 50 historical trajectories (prefer recent entries with ctx + turns)
    trajs: List[Dict[str, Any]] = []
    if os.path.isfile(telemetry_path):
        with open(telemetry_path, "r", encoding="utf-8", errors="replace") as f:
            all_rows = []
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    d = json.loads(ln)
                except Exception:
                    continue
                if d.get("sampled_turns", 0) and d.get("last_ctx", 0):
                    all_rows.append(d)
            # Sample evenly across the most recent 250 trajectories to capture all regimes
            tail = all_rows[-250:] if len(all_rows) > 250 else all_rows
            step = max(1, len(tail) // max(1, n_trajectories))
            trajs = tail[::step][:n_trajectories]

    # Empirical apply_edits failures from sim_ledger.jsonl
    sim_apply_edits_fails = 0
    sim_hunk_drift_fails = 0
    if os.path.isfile(sim_ledger_path):
        with open(sim_ledger_path, "r", encoding="utf-8", errors="replace") as f:
            for ln in f:
                low = ln.lower()
                if "apply_edits" in low:
                    if '"failed"' in low or '"reverted"' in low or "not found" in low or "aborted" in low:
                        sim_apply_edits_fails += 1
                    if "hunk" in low or "target text not" in low or "drift" in low:
                        sim_hunk_drift_fails += 1

    # Empirical tool latency/stats from wm_fast_stats.jsonl
    fast_apply_err = 0
    fast_apply_total = 0
    if os.path.isfile(fast_stats_path):
        with open(fast_stats_path, "r", encoding="utf-8", errors="replace") as f:
            for ln in f:
                if "apply_edits" in ln:
                    try:
                        d = json.loads(ln)
                    except Exception:
                        continue
                    fast_apply_total += 1
                    if d.get("err"):
                        fast_apply_err += 1

    corpus = _load_corpus_files(repo_root)
    jsonl_sample = _load_jsonl_sample(telemetry_path, max_lines=200)

    flat_tokens = 0
    hyb_tokens = 0
    flat_jsonl_bytes = 0
    hyb_jsonl_bytes = 0
    flat_chopped = 0
    hyb_chopped = 0
    flat_rt = 0
    hyb_rt = 0
    hyb_snapped = 0
    total_reads = 0
    code_reads = 0
    jsonl_reads = 0

    for i, tr in enumerate(trajs):
        ctx = int(tr.get("last_ctx") or tr.get("max_ctx") or 90_000)
        # Simulate realistic read mix per trajectory: 3 source code reads + 1 wide JSONL read
        if corpus:
            for r_off in range(3):
                fpath, lines, blocks = corpus[(i * 3 + r_off) % len(corpus)]
                req_start = 1 + ((i * 37 + r_off * 53) % max(1, len(lines) - 160))
                req_end = min(len(lines), req_start + 180)
                f_res = clamp_flat_80l(lines, req_start, req_end, fpath, blocks)
                h_res = clamp_hybrid_b(lines, req_start, req_end, fpath, ctx, blocks)
                flat_tokens += f_res.est_tokens
                hyb_tokens += h_res.est_tokens
                flat_chopped += 1 if f_res.chopped_mid_block else 0
                hyb_chopped += 1 if h_res.chopped_mid_block else 0
                flat_rt += 1 + f_res.extra_round_trips
                hyb_rt += 1 + h_res.extra_round_trips
                hyb_snapped += 1 if h_res.snapped_to_boundary else 0
                code_reads += 1
                total_reads += 1

        if jsonl_sample[1]:
            fpath, lines, _ = jsonl_sample
            req_start = 1 + (i % max(1, len(lines) - 90))
            req_end = min(len(lines), req_start + 90)
            f_res = clamp_flat_80l(lines, req_start, req_end, fpath, [])
            h_res = clamp_hybrid_b(lines, req_start, req_end, fpath, ctx, [])
            flat_tokens += f_res.est_tokens
            hyb_tokens += h_res.est_tokens
            flat_jsonl_bytes += f_res.returned_bytes
            hyb_jsonl_bytes += h_res.returned_bytes
            flat_rt += 1
            hyb_rt += 1
            jsonl_reads += 1
            total_reads += 1

    flat_drift_rate = flat_chopped / max(1, code_reads)
    hyb_drift_rate = hyb_chopped / max(1, code_reads)
    token_delta_pct = (100.0 * (hyb_tokens - flat_tokens) / max(1, flat_tokens))
    jsonl_byte_delta_pct = (100.0 * (hyb_jsonl_bytes - flat_jsonl_bytes) / max(1, flat_jsonl_bytes))
    rt_delta_pct = (100.0 * (hyb_rt - flat_rt) / max(1, flat_rt))
    drift_reduction_pct = (100.0 * (flat_drift_rate - hyb_drift_rate) / max(1e-9, flat_drift_rate)) if flat_drift_rate > 0 else 0.0

    # Determine Catuskoti verdict: BOTH -> TRUE if Hybrid B improves boundary integrity & JSONL safety
    # without blowing up round-trips or blowing past byte budgets
    hybrid_wins = (hyb_drift_rate < flat_drift_rate) and (hyb_jsonl_bytes < flat_jsonl_bytes) and (hyb_rt <= flat_rt)
    verdict = "TRUE" if hybrid_wins else "BOTH"

    payload_for_sha = f"{len(trajs)}:{code_reads}:{jsonl_reads}:{flat_drift_rate:.4f}:{hyb_drift_rate:.4f}:{jsonl_byte_delta_pct:.2f}:{rt_delta_pct:.2f}:{verdict}"
    receipt_sha = hashlib.sha256(payload_for_sha.encode("utf-8")).hexdigest()[:16]

    return {
        "catuskoti_receipt": {
            "transition": f"BOTH -> {verdict}",
            "slot_key": "slot:hook:pre_tool_guard:read_clamp_policy",
            "tension_id": "tension:c088:flat_80l_vs_batch_efficiency",
            "thesis": "Flat <=80L caps prevent wide JSONL context blowups",
            "antithesis": "Flat <=80L chops AST blocks mid-function, inflating round-trips and apply_edits hunk-drift",
            "synthesis": "Hybrid B: UTF-8 byte budget (16/10/6 KB) + JSONL <=40L + source AST/section snap (±20L)",
            "verdict": verdict,
            "cpr_ref": f"{receipt_sha}:{'pass' if verdict == 'TRUE' else 'review'}",
            "promotion_lane": "AMBER" if verdict == "TRUE" else "GREEN",
        },
        "trajectories_replayed": len(trajs),
        "total_reads": total_reads,
        "code_reads": code_reads,
        "jsonl_reads": jsonl_reads,
        "empirical_ledger": {
            "sim_ledger_apply_edits_fails": sim_apply_edits_fails,
            "sim_ledger_hunk_drift_refs": sim_hunk_drift_fails,
            "wm_fast_apply_edits_total": fast_apply_total,
            "wm_fast_apply_edits_err": fast_apply_err,
        },
        "metrics": {
            "flat_80l": {
                "total_tokens": flat_tokens,
                "jsonl_bytes": flat_jsonl_bytes,
                "total_round_trips": flat_rt,
                "chopped_mid_block": flat_chopped,
                "hunk_drift_risk_rate": round(flat_drift_rate, 4),
            },
            "hybrid_b": {
                "total_tokens": hyb_tokens,
                "jsonl_bytes": hyb_jsonl_bytes,
                "total_round_trips": hyb_rt,
                "chopped_mid_block": hyb_chopped,
                "snapped_to_boundary": hyb_snapped,
                "hunk_drift_risk_rate": round(hyb_drift_rate, 4),
            },
            "deltas": {
                "total_tokens_pct": round(token_delta_pct, 2),
                "jsonl_bytes_pct": round(jsonl_byte_delta_pct, 2),
                "round_trips_pct": round(rt_delta_pct, 2),
                "drift_risk_reduction_pct": round(drift_reduction_pct, 2),
            },
        },
    }


def main() -> None:
    res = run_ab_replay()
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
