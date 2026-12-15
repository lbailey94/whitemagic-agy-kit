#!/usr/bin/env python3
"""wm_system0 — Pure-stdlib System-0 Deterministic Compute Engine & Pre-Filter CLI.

Extracted strictly read-only from ILLIUM/illium_sim/system0_compute.py (+ pure-stdlib
counterparts of polymarket_fees, proper_betting, polytope_consistency, and
specialist_router) with ZERO third-party dependencies (stdlib only).

Capabilities ($0.00 CU, 0 LLM calls, deterministic SHA-256 provenance receipt):
  1. Restricted safe Decimal AST evaluator (`metric = <expr>` and standalone arithmetic)
  2. Deterministic unit conversions (bytes/IEC, time, bps/%/decimal, temperature)
  3. JSON structure & numeric-array/key evaluation
  4. Markdown/CSV table aggregation (`count`, `sum`, `mean`, `min`, `max`, `median`, `p95`)
  5. Log-stat evaluation (line counts, severity counts, HTTP status classes, latency quantiles)
  6. Quant/prediction-market state compute (`spread_bps`, `midpoint`, `breakeven_edge_bps`,
     `pct_delta`, `bps_delta`, `taker_fee`, `net_ev`, `bregman_divergence`, `kelly_bet`,
     PAVA isotonic projection, simplex arbitrage gap) with T1->T2 supersession & revocation guards
  7. Deterministic fast-path classifier & `wm-quota-router`-compatible JSON API (`route`/`classify`)

Policy: NO_CLAUDE=1, ZERO_EA=1, NO_GROK=1.
"""

from __future__ import annotations

import argparse
import ast
import csv
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import io
import json
import math
import re
import statistics
import sys
from typing import Any, Mapping, Optional, Sequence

POLICY_INVARIANTS: dict[str, bool] = {
    "NO_CLAUDE": True,
    "ZERO_EA": True,
    "NO_GROK": True,
}

_NUMBER_TOKEN_RE = re.compile(r"[-+]?\d[\d,]*(?:\.\d+)?")
_PLACEHOLDER_RE = re.compile(r"<[A-Za-z_][A-Za-z0-9_]*>")
_NON_MATH_PREFIX_RE = re.compile(r"FAILED_PATCH:|```python|\[CODE_PY\]", flags=re.I)

_REVOKED_LINE_RE = re.compile(
    r"\b(?:revoked|retracted|deprecated|invalidated|obsolete|superseded_by)\b",
    flags=re.I,
)
_ACTIVE_OVERRIDE_RE = re.compile(
    r"\b(?:replaces|supersedes|new_value|override|active)\b",
    flags=re.I,
)
_FOREIGN_LINE_RE = re.compile(
    r"\[track:\s*(?:foreign_lane|detached_lane)\b|FOREIGN_DECISION|DETACHED_LANE",
    flags=re.I,
)

_EXPLICIT_QUANT_RE = re.compile(
    r"\b(?:"
    r"spread_bps|breakeven_edge_bps|taker_fee|taker\s+fee|polymarket\s+fee|"
    r"bregman_divergence|bregman\s+divergence|bregman|"
    r"proper_bet|proper\s+bet|kelly_bet|kelly\s+bet|kelly_fraction|kelly\s+stake|kelly|"
    r"polytope|isotonic|sum_to_1|sum-to-1|arbitrage_free_gap|l1_violation|max_violation|"
    r"pct_delta|percent_change|percentage_delta|percentage\s+delta|percentage\s+change|"
    r"bps_delta|delta_bps|basis_point_delta|basis-point\s+delta|"
    r"net_ev|net_payout|net_profit|breakeven_prob|net_breakeven|midpoint|spread"
    r")\b",
    flags=re.I,
)

_STRUCTURED_STATE_HINT_RE = re.compile(
    r"\[(?:MARKET_SNAPSHOT|MARKET_TICK|MARKET_DELTA|KALSHI_DELTA|POLYMARKET_DELTA|FORECAST_GENOME|"
    r"Kalshi\s+[^\]]+|Polymarket\s+[^\]]+)\]|"
    r"\b(?:best_bid|best_ask|spread_bps|fee_bps|market_id|polymarket|kalshi|"
    r"shares|price|category|fee_rate|feeRate|p_star|true_prob|forecast_prob|"
    r"markets|probs|values|old_value|new_value)\b",
    flags=re.I,
)

# ---------------------------------------------------------------------------
# Polymarket Nov-20 Fee Schedule (exact Decimal rates, pure stdlib)
# ---------------------------------------------------------------------------
_FEE_QUANTUM = Decimal("0.00001")
_MIN_FEE_USDC = Decimal("0.00001")

_CATEGORY_TAKER_RATES: dict[str, Decimal] = {
    "crypto_btc_5m_15m": Decimal("0.05"),
    "btc_5m": Decimal("0.05"),
    "btc_15m": Decimal("0.05"),
    "crypto_btc_5m": Decimal("0.05"),
    "crypto_btc_15m": Decimal("0.05"),
    "crypto_other": Decimal("0.01"),
    "crypto_all_other": Decimal("0.01"),
    "sports": Decimal("0.05"),
    "finance": Decimal("0.05"),
    "tech": Decimal("0.05"),
    "politics_elections": Decimal("0.05"),
    "elections": Decimal("0.05"),
    "politics_other": Decimal("0.01"),
    "politics": Decimal("0.01"),
    "economics": Decimal("0.01"),
    "culture": Decimal("0.01"),
    "weather": Decimal("0.01"),
    "mentions": Decimal("0.01"),
    "geopolitics": Decimal("0"),
    "combos": Decimal("0.05"),
    "combo": Decimal("0.05"),
    "other": Decimal("0.05"),
    "general": Decimal("0.05"),
}


@dataclass(frozen=True)
class System0ComputeResult:
    """Deterministic System-0 computation output with SHA-256 provenance receipt."""

    handled: bool
    operation: str
    answer_text: str
    numeric_value: Optional[float]
    value: Any
    inputs: dict[str, Any]
    formula: str
    provenance_sha256: str
    reason: str
    cost_usd: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _compute_provenance_sha256(
    *,
    prompt: str,
    operation: str,
    inputs: Mapping[str, Any],
    formula: str,
    answer_text: str,
) -> str:
    payload = {
        "prompt_sha256": hashlib.sha256(str(prompt).encode("utf-8")).hexdigest(),
        "operation": operation,
        "inputs": dict(inputs),
        "formula": formula,
        "answer_text": answer_text,
    }
    encoded = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _to_decimal_safe(val: Any) -> Optional[Decimal]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, Decimal):
        return val if val.is_finite() else None
    if isinstance(val, (int, float)):
        if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
            return None
        return Decimal(str(val))
    s = str(val).strip().replace(",", "").lstrip("$")
    if not s:
        return None
    if s.endswith("%"):
        try:
            return Decimal(s[:-1]) / Decimal("100")
        except InvalidOperation:
            return None
    try:
        d = Decimal(s)
        return d if d.is_finite() else None
    except InvalidOperation:
        return None


def _format_decimal(val: Decimal) -> str:
    if val == 0:
        return "0"
    fixed = format(val, "f")
    if "." in fixed:
        fixed = fixed.rstrip("0").rstrip(".")
    return fixed or "0"


def _format_float(val: float, precision: int = 8) -> str:
    rounded = round(float(val), precision)
    if abs(rounded) < 1e-12:
        return "0"
    if float(rounded).is_integer() and abs(rounded) < 1e15:
        return str(int(rounded))
    s = f"{rounded:.{precision}f}".rstrip("0").rstrip(".")
    return s or "0"


def _format_answer_text(prompt: str, value_str: str) -> str:
    if "####" in prompt and "FINAL_ANSWER:" not in prompt:
        return f"#### {value_str}"
    return f"FINAL_ANSWER: {value_str}"


def _make_result(
    *,
    prompt: str,
    handled: bool,
    operation: str,
    value_str: str = "",
    numeric_value: Optional[float] = None,
    value: Any = None,
    inputs: Optional[dict[str, Any]] = None,
    formula: str = "",
    reason: str = "",
) -> System0ComputeResult:
    inputs_dict = dict(inputs or {})
    answer_text = _format_answer_text(prompt, value_str) if (handled and value_str != "") else ""
    sha = _compute_provenance_sha256(
        prompt=prompt,
        operation=operation,
        inputs=inputs_dict,
        formula=formula,
        answer_text=answer_text,
    )
    return System0ComputeResult(
        handled=handled,
        operation=operation,
        answer_text=answer_text,
        numeric_value=numeric_value,
        value=value if value is not None else numeric_value,
        inputs=inputs_dict,
        formula=formula,
        provenance_sha256=sha,
        reason=reason,
        cost_usd=0.0,
    )


# ---------------------------------------------------------------------------
# Restricted Safe Decimal AST Evaluator
# ---------------------------------------------------------------------------

def safe_eval_decimal_ast(expr: str, env: Mapping[str, Decimal] | None = None) -> Optional[Decimal]:
    """Evaluate a pure arithmetic expression over bound Decimal variables using AST."""
    env_map = {str(k).lower(): v for k, v in (env or {}).items()}
    try:
        tree = ast.parse(expr.strip(), mode="eval")
    except SyntaxError:
        return None

    def _eval_node(node: ast.AST) -> Optional[Decimal]:
        if isinstance(node, ast.Expression):
            return _eval_node(node.body)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
                return _to_decimal_safe(node.value)
            return None
        if isinstance(node, ast.Name):
            return env_map.get(node.id.lower())
        if isinstance(node, ast.UnaryOp):
            operand = _eval_node(node.operand)
            if operand is None:
                return None
            if isinstance(node.op, ast.UAdd):
                return operand
            if isinstance(node.op, ast.USub):
                return -operand
            return None
        if isinstance(node, ast.BinOp):
            left = _eval_node(node.left)
            right = _eval_node(node.right)
            if left is None or right is None:
                return None
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.Div):
                return None if right == 0 else left / right
            if isinstance(node.op, ast.FloorDiv):
                return None if right == 0 else left // right
            if isinstance(node.op, ast.Mod):
                return None if right == 0 else left % right
            if isinstance(node.op, ast.Pow):
                if abs(right) > Decimal("12"):
                    return None
                try:
                    return _to_decimal_safe(float(left) ** float(right))
                except Exception:
                    return None
            return None
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
            fn = node.func.id.lower()
            args = [_eval_node(a) for a in node.args]
            if any(a is None for a in args):
                return None
            clean = [a for a in args if a is not None]
            if fn == "round" and len(clean) == 1:
                return Decimal(str(round(float(clean[0]))))
            if fn == "round" and len(clean) == 2:
                return Decimal(str(round(float(clean[0]), int(clean[1]))))
            if fn == "abs" and len(clean) == 1:
                return abs(clean[0])
            if fn == "min" and clean:
                return min(clean)
            if fn == "max" and clean:
                return max(clean)
            if fn == "sum" and clean:
                return sum(clean, Decimal("0"))
            if fn == "sqrt" and len(clean) == 1 and clean[0] >= 0:
                return clean[0].sqrt()
            return None
        return None

    return _eval_node(tree)


# ---------------------------------------------------------------------------
# Pure-Stdlib Quant Primitives (PAVA, Simplex, Bregman, Kelly, Polymarket Fees)
# ---------------------------------------------------------------------------

def project_isotonic_nondecreasing(values: Sequence[float]) -> list[float]:
    """Pure-stdlib PAVA weighted L2 isotonic projection (nondecreasing, clipped to [0, 1])."""
    n = len(values)
    if n == 0:
        return []
    blocks: list[list[float]] = []
    for v in values:
        blocks.append([float(v), 1.0, 1.0])
        while len(blocks) >= 2 and blocks[-2][0] > blocks[-1][0]:
            b2 = blocks.pop()
            b1 = blocks[-1]
            tot = b1[1] + b2[1]
            b1[0] = (b1[0] * b1[1] + b2[0] * b2[1]) / tot
            b1[1] = tot
            b1[2] += b2[2]
    out: list[float] = []
    for val, _, count in blocks:
        clamped = min(1.0, max(0.0, val))
        out.extend([clamped] * int(count))
    return out


def project_isotonic_nonincreasing(values: Sequence[float]) -> list[float]:
    """Pure-stdlib PAVA nonincreasing projection."""
    rev = project_isotonic_nondecreasing([-float(v) for v in values])
    # Re-project negated directly without [0, 1] clamp on negated values:
    n = len(values)
    if n == 0:
        return []
    blocks: list[list[float]] = []
    for v in values:
        blocks.append([-float(v), 1.0, 1.0])
        while len(blocks) >= 2 and blocks[-2][0] > blocks[-1][0]:
            b2 = blocks.pop()
            b1 = blocks[-1]
            tot = b1[1] + b2[1]
            b1[0] = (b1[0] * b1[1] + b2[0] * b2[1]) / tot
            b1[1] = tot
            b1[2] += b2[2]
    out: list[float] = []
    for val, _, count in blocks:
        clamped = min(1.0, max(0.0, -val))
        out.extend([clamped] * int(count))
    return out


def project_simplex(values: Sequence[float], *, exhaustive: bool = True) -> list[float]:
    """Euclidean projection onto probability simplex (sum==1 if exhaustive else sum<=1)."""
    v = [min(1.0, max(0.0, float(x))) for x in values]
    n = len(v)
    if n == 0:
        return []
    if not exhaustive and sum(v) <= 1.0 + 1e-12:
        return v
    u = sorted(v, reverse=True)
    cssv = 0.0
    rho = -1
    for i, ui in enumerate(u):
        cssv += ui
        t = (cssv - 1.0) / (i + 1)
        if ui - t > 0:
            rho = i
    theta = (sum(u[: rho + 1]) - 1.0) / (rho + 1) if rho >= 0 else 0.0
    return [max(0.0, x - theta) for x in v]


def _normalize_simplex(probs: Sequence[float], *, clip_eps: float = 1e-12) -> list[float]:
    arr = [max(0.0, float(x)) for x in probs]
    if len(arr) < 2:
        raise ValueError("Probability vector must have at least 2 outcomes.")
    tot = sum(arr)
    if tot <= 0.0:
        raise ValueError("Probability vector sum must be positive.")
    arr = [x / tot for x in arr]
    if any(x < clip_eps for x in arr):
        arr = [max(clip_eps, x) for x in arr]
        tot2 = sum(arr)
        arr = [x / tot2 for x in arr]
    return arr


def bregman_divergence(q: Sequence[float], p: Sequence[float], rule: str = "brier") -> float:
    """Pure-stdlib Bregman divergence D_G(q, p) for brier, log, or spherical rules."""
    if len(q) != len(p):
        raise ValueError("Dimension mismatch between q and p.")
    r = rule.strip().lower()
    if r == "logarithmic":
        r = "log"
    qv = _normalize_simplex(q)
    pv = _normalize_simplex(p)
    if r == "brier":
        return sum((qi - pi) ** 2 for qi, pi in zip(qv, pv))
    if r == "log":
        val = sum(qi * math.log(qi / pi) - (qi - pi) for qi, pi in zip(qv, pv))
        return max(0.0, val)
    if r == "spherical":
        norm_p = math.sqrt(sum(pi * pi for pi in pv))
        norm_q = math.sqrt(sum(qi * qi for qi in qv))
        dot = sum(pi * qi for pi, qi in zip(pv, qv))
        return max(0.0, norm_q - dot / max(norm_p, 1e-12))
    raise ValueError(f"Unsupported rule {rule!r}")


def kelly_bet(
    p: Sequence[float],
    q: Sequence[float],
    *,
    budget: float = 1.0,
    fraction: float = 1.0,
) -> list[float]:
    """Pure-stdlib Kelly shares s_i = fraction * budget * (p_i / q_i - 1) + baseline."""
    pv = _normalize_simplex(p)
    qv = _normalize_simplex(q)
    if len(pv) != len(qv):
        raise ValueError("Dimension mismatch between p and q.")
    return [float(fraction) * float(budget) * (pi / qi) for pi, qi in zip(pv, qv)]


def proper_bet(
    p: Sequence[float],
    q: Sequence[float],
    *,
    rule: str = "brier",
    scale: float = 1.0,
) -> list[float]:
    """Pure-stdlib proper betting vector s_G(p, q) = scale * (grad G(p) - grad G(q))."""
    r = rule.strip().lower()
    if r == "logarithmic":
        r = "log"
    pv = _normalize_simplex(p)
    qv = _normalize_simplex(q)
    if len(pv) != len(qv):
        raise ValueError("Dimension mismatch between p and q.")
    if r == "brier":
        gp = [2.0 * x for x in pv]
        gq = [2.0 * x for x in qv]
    elif r == "log":
        gp = [math.log(x) + 1.0 for x in pv]
        gq = [math.log(x) + 1.0 for x in qv]
    elif r == "spherical":
        np_ = max(math.sqrt(sum(x * x for x in pv)), 1e-12)
        nq_ = max(math.sqrt(sum(x * x for x in qv)), 1e-12)
        gp = [x / np_ for x in pv]
        gq = [x / nq_ for x in qv]
    else:
        raise ValueError(f"Unsupported rule {rule!r}")
    return [float(scale) * (a - b) for a, b in zip(gp, gq)]


def calculate_taker_fee_decimal(
    shares: Decimal,
    price: Decimal,
    category_or_rate: str | Decimal,
    *,
    exponent: int = 1,
    fee_holiday: bool = False,
) -> Decimal:
    """Exact Nov 20 Polymarket taker fee rounded to 5 decimal places."""
    if isinstance(category_or_rate, Decimal):
        rate = category_or_rate
    else:
        key = str(category_or_rate).strip().lower()
        if key in _CATEGORY_TAKER_RATES:
            rate = _CATEGORY_TAKER_RATES[key]
        else:
            parsed = _to_decimal_safe(key)
            if parsed is None:
                raise ValueError(f"Unknown fee category/rate: {category_or_rate!r}")
            rate = parsed
    if fee_holiday or rate == Decimal("0") or shares == Decimal("0") or price in (Decimal("0"), Decimal("1")):
        return Decimal("0.00000")
    raw_fee = shares * rate * ((price * (Decimal("1") - price)) ** exponent)
    rounded = raw_fee.quantize(_FEE_QUANTUM, rounding=ROUND_HALF_UP)
    return Decimal("0.00000") if rounded < _MIN_FEE_USDC else rounded


# ---------------------------------------------------------------------------
# Unit Conversions
# ---------------------------------------------------------------------------

_STORAGE_UNITS: dict[str, Decimal] = {
    "b": Decimal("1"),
    "byte": Decimal("1"),
    "bytes": Decimal("1"),
    "kb": Decimal("1000"),
    "mb": Decimal("1000") ** 2,
    "gb": Decimal("1000") ** 3,
    "tb": Decimal("1000") ** 4,
    "kib": Decimal("1024"),
    "mib": Decimal("1024") ** 2,
    "gib": Decimal("1024") ** 3,
    "tib": Decimal("1024") ** 4,
}

_TIME_UNITS: dict[str, Decimal] = {
    "ns": Decimal("1e-9"),
    "us": Decimal("1e-6"),
    "ms": Decimal("0.001"),
    "s": Decimal("1"),
    "sec": Decimal("1"),
    "secs": Decimal("1"),
    "second": Decimal("1"),
    "seconds": Decimal("1"),
    "min": Decimal("60"),
    "mins": Decimal("60"),
    "minute": Decimal("60"),
    "minutes": Decimal("60"),
    "h": Decimal("3600"),
    "hr": Decimal("3600"),
    "hrs": Decimal("3600"),
    "hour": Decimal("3600"),
    "hours": Decimal("3600"),
    "d": Decimal("86400"),
    "day": Decimal("86400"),
    "days": Decimal("86400"),
}

_RATIO_UNITS: dict[str, Decimal] = {
    "bps": Decimal("0.0001"),
    "bp": Decimal("0.0001"),
    "%": Decimal("0.01"),
    "pct": Decimal("0.01"),
    "percent": Decimal("0.01"),
    "decimal": Decimal("1"),
    "ratio": Decimal("1"),
}

_TEMP_ALIASES: dict[str, str] = {
    "c": "c",
    "celsius": "c",
    "degc": "c",
    "f": "f",
    "fahrenheit": "f",
    "degf": "f",
    "k": "k",
    "kelvin": "k",
}

_CONVERT_RE = re.compile(
    r"\bconvert\s+([-+]?\d[\d,]*(?:\.\d+)?)\s*([A-Za-z%]+)\s+(?:to|in|into)\s+([A-Za-z%]+)(?![A-Za-z0-9_%])",
    flags=re.I,
)


def _try_unit_conversion(prompt: str) -> Optional[System0ComputeResult]:
    m = _CONVERT_RE.search(prompt)
    if not m:
        return None
    val_d = _to_decimal_safe(m.group(1))
    if val_d is None:
        return None
    src_raw = m.group(2).strip()
    dst_raw = m.group(3).strip()
    src = src_raw.lower()
    dst = dst_raw.lower()

    for family_name, table in (
        ("storage", _STORAGE_UNITS),
        ("time", _TIME_UNITS),
        ("ratio", _RATIO_UNITS),
    ):
        if src in table and dst in table:
            out_d = (val_d * table[src]) / table[dst]
            val_str = _format_decimal(out_d)
            return _make_result(
                prompt=prompt,
                handled=True,
                operation=f"unit_convert_{family_name}",
                value_str=val_str,
                numeric_value=float(out_d),
                value=float(out_d),
                inputs={"value": str(val_d), "from": src_raw, "to": dst_raw},
                formula=f"{val_d} * ({table[src]} / {table[dst]})",
                reason=f"solved_unit_conversion_{family_name}",
            )

    if src in _TEMP_ALIASES and dst in _TEMP_ALIASES:
        sc = _TEMP_ALIASES[src]
        dc = _TEMP_ALIASES[dst]
        if sc == "c":
            c_val = val_d
        elif sc == "f":
            c_val = (val_d - Decimal("32")) * Decimal("5") / Decimal("9")
        else:
            c_val = val_d - Decimal("273.15")

        if dc == "c":
            out_d = c_val
        elif dc == "f":
            out_d = (c_val * Decimal("9") / Decimal("5")) + Decimal("32")
        else:
            out_d = c_val + Decimal("273.15")
        val_str = _format_decimal(out_d.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP))
        return _make_result(
            prompt=prompt,
            handled=True,
            operation="unit_convert_temperature",
            value_str=val_str,
            numeric_value=float(out_d),
            value=float(out_d),
            inputs={"value": str(val_d), "from": src_raw, "to": dst_raw},
            formula=f"temp({sc}->{dc})",
            reason="solved_unit_conversion_temperature",
        )
    return None


# ---------------------------------------------------------------------------
# State Grounding (Supersession, Revocation & Foreign Quarantine)
# ---------------------------------------------------------------------------

def _is_line_revoked_or_foreign(line: str) -> bool:
    if _FOREIGN_LINE_RE.search(line):
        return True
    if _REVOKED_LINE_RE.search(line) and not _ACTIVE_OVERRIDE_RE.search(line):
        return True
    low = line.lower()
    if '"status": "revoked"' in low or '"status":"revoked"' in low:
        return True
    return False


def _split_context_and_question(prompt: str) -> tuple[str, str]:
    lines = str(prompt or "").splitlines()
    marker_idx = -1
    for idx, ln in enumerate(lines):
        low = ln.strip().lower()
        if low.startswith(("question:", "[usr]")):
            marker_idx = idx
    if marker_idx >= 0:
        return "\n".join(lines[:marker_idx]), "\n".join(lines[marker_idx:])
    return str(prompt or ""), str(prompt or "")


def _parse_json_fragments(text: str) -> list[Any]:
    objs: list[Any] = []
    for raw_ln in str(text or "").splitlines():
        ln = raw_ln.strip()
        if not ln or _is_line_revoked_or_foreign(ln):
            continue
        first_obj = ln.find("{")
        first_arr = ln.find("[")
        starts = [x for x in (first_obj, first_arr) if x >= 0]
        if not starts:
            continue
        candidate = ln[min(starts) :]
        try:
            parsed = json.loads(candidate)
        except Exception:
            continue
        if isinstance(parsed, dict):
            status = str(parsed.get("status") or "").strip().lower()
            if status in {"revoked", "retracted", "deprecated", "invalidated", "obsolete"}:
                continue
            objs.append(parsed)
        elif isinstance(parsed, list):
            objs.append(parsed)

    if not objs:
        stripped = text.strip()
        for opener, closer in (("{", "}"), ("[", "]")):
            i0 = stripped.find(opener)
            i1 = stripped.rfind(closer)
            if i0 >= 0 and i1 > i0:
                try:
                    parsed = json.loads(stripped[i0 : i1 + 1])
                    if isinstance(parsed, (dict, list)):
                        objs.append(parsed)
                        break
                except Exception:
                    pass
    return objs


def _extract_state_from_prompt(prompt: str) -> tuple[dict[str, Any], list[Any], set[str]]:
    ctx_text, _q_text = _split_context_and_question(prompt)
    json_objs = _parse_json_fragments(ctx_text)
    if not json_objs and ctx_text != prompt:
        json_objs = _parse_json_fragments(prompt)

    state: dict[str, Any] = {}
    for ln in ctx_text.splitlines():
        if _is_line_revoked_or_foreign(ln):
            continue
        for m in re.finditer(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*[:=]\s*([^\s,;]+)", ln):
            k = m.group(1).strip().lower()
            v = m.group(2).strip().rstrip(",;")
            state[k] = v

    for obj in json_objs:
        if isinstance(obj, dict):
            for k, v in obj.items():
                state[str(k).strip().lower()] = v

    raw_numbers = {m.group(0).replace(",", "") for m in _NUMBER_TOKEN_RE.finditer(ctx_text)}
    return state, json_objs, raw_numbers


def _get_decimal(state: Mapping[str, Any], *keys: str) -> Optional[Decimal]:
    for k in keys:
        if k in state:
            d = _to_decimal_safe(state[k])
            if d is not None:
                return d
    return None


def _get_float_list(state: Mapping[str, Any], *keys: str) -> Optional[list[float]]:
    for k in keys:
        v = state.get(k)
        if isinstance(v, list) and v:
            out: list[float] = []
            ok = True
            for item in v:
                d = _to_decimal_safe(item)
                if d is None:
                    ok = False
                    break
                out.append(float(d))
            if ok:
                return out
    return None


# ---------------------------------------------------------------------------
# JSON / Table / Log-Stat Evaluators (Pure Stdlib)
# ---------------------------------------------------------------------------

def _try_json_eval(prompt: str, json_objs: list[Any], q_text: str) -> Optional[System0ComputeResult]:
    q_low = q_text.lower()
    if not json_objs or not any(
        tok in q_low for tok in ("json", "key", "keys", "length", "count", "sum", "field", "extract")
    ):
        return None
    # Avoid intercepting explicit quant/market queries
    if _EXPLICIT_QUANT_RE.search(q_low):
        return None

    target = json_objs[-1]
    if isinstance(target, dict):
        m_field = re.search(
            r"\b(?:(?:extract|get)\s+(?:field|key)|field|key|extract|get)\s+[`'\"]?([A-Za-z0-9_.-]+)[`'\"]?",
            q_text,
            flags=re.I,
        )
        if m_field:
            path = m_field.group(1).split(".")
            cur: Any = target
            for part in path:
                if isinstance(cur, dict) and part in cur:
                    cur = cur[part]
                else:
                    cur = None
                    break
            if cur is not None:
                if isinstance(cur, (int, float)) and not isinstance(cur, bool):
                    num = float(cur)
                    return _make_result(
                        prompt=prompt,
                        handled=True,
                        operation="json_extract",
                        value_str=_format_float(num),
                        numeric_value=num,
                        value=cur,
                        inputs={"path": m_field.group(1)},
                        formula=f"json[{m_field.group(1)!r}]",
                        reason="solved_json_extract",
                    )
                val_str = json.dumps(cur, sort_keys=True) if isinstance(cur, (dict, list)) else str(cur)
                return _make_result(
                    prompt=prompt,
                    handled=True,
                    operation="json_extract",
                    value_str=val_str,
                    numeric_value=None,
                    value=cur,
                    inputs={"path": m_field.group(1)},
                    formula=f"json[{m_field.group(1)!r}]",
                    reason="solved_json_extract",
                )
        if "keys" in q_low and ("count" in q_low or "how many" in q_low or "len" in q_low):
            cnt = len(target)
            return _make_result(
                prompt=prompt,
                handled=True,
                operation="json_key_count",
                value_str=str(cnt),
                numeric_value=float(cnt),
                value=cnt,
                inputs={"n_keys": cnt},
                formula="len(json_obj.keys())",
                reason="solved_json_key_count",
            )
    elif isinstance(target, list):
        if "count" in q_low or "length" in q_low or "how many" in q_low:
            cnt = len(target)
            return _make_result(
                prompt=prompt,
                handled=True,
                operation="json_array_len",
                value_str=str(cnt),
                numeric_value=float(cnt),
                value=cnt,
                inputs={"len": cnt},
                formula="len(json_array)",
                reason="solved_json_array_len",
            )
        if "sum" in q_low and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in target):
            tot = sum(Decimal(str(x)) for x in target)
            return _make_result(
                prompt=prompt,
                handled=True,
                operation="json_array_sum",
                value_str=_format_decimal(tot),
                numeric_value=float(tot),
                value=float(tot),
                inputs={"len": len(target)},
                formula="sum(json_array)",
                reason="solved_json_array_sum",
            )
    return None


def _parse_table_rows(ctx_text: str) -> tuple[list[str], list[list[str]]]:
    lines = [ln.strip() for ln in ctx_text.splitlines() if ln.strip()]
    md_lines = [ln for ln in lines if ln.startswith("|") and ln.endswith("|")]
    if len(md_lines) >= 2:
        parsed: list[list[str]] = []
        for ln in md_lines:
            cells = [c.strip() for c in ln.strip("|").split("|")]
            if all(re.fullmatch(r":?-{2,}:?", c or "") for c in cells):
                continue
            parsed.append(cells)
        if len(parsed) >= 2:
            return [h.lower() for h in parsed[0]], parsed[1:]

    csv_lines = [ln for ln in lines if "," in ln and not ln.startswith("{") and not ln.startswith("[")]
    if len(csv_lines) >= 2:
        reader = list(csv.reader(io.StringIO("\n".join(csv_lines))))
        if len(reader) >= 2 and len(reader[0]) >= 2:
            width = len(reader[0])
            if all(len(r) == width for r in reader[1:]):
                return [h.strip().lower() for h in reader[0]], [[c.strip() for c in r] for r in reader[1:]]
    return [], []


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    idx = (len(sorted_vals) - 1) * (pct / 100.0)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (idx - lo)


def _try_table_eval(prompt: str, ctx_text: str, q_text: str) -> Optional[System0ComputeResult]:
    headers, rows = _parse_table_rows(ctx_text)
    if not headers or not rows:
        return None
    q_low = q_text.lower()
    op = None
    for cand in ("sum", "total", "mean", "average", "avg", "min", "max", "median", "p95", "count"):
        if re.search(rf"\b{cand}\b", q_low):
            op = cand
            break
    if op is None:
        return None
    if op == "count":
        cnt = len(rows)
        return _make_result(
            prompt=prompt,
            handled=True,
            operation="table_count",
            value_str=str(cnt),
            numeric_value=float(cnt),
            value=cnt,
            inputs={"rows": cnt},
            formula="len(table_rows)",
            reason="solved_table_count",
        )

    col_idx = None
    for i, h in enumerate(headers):
        if h and h in q_low:
            col_idx = i
            break
    if col_idx is None:
        for i in range(len(headers)):
            if all(_to_decimal_safe(r[i]) is not None for r in rows):
                col_idx = i
                break
    if col_idx is None:
        return None

    vals: list[Decimal] = []
    for r in rows:
        d = _to_decimal_safe(r[col_idx])
        if d is not None:
            vals.append(d)
    if not vals:
        return None

    col_name = headers[col_idx]
    fvals = sorted(float(v) for v in vals)
    if op in ("sum", "total"):
        res_d = sum(vals, Decimal("0"))
        val_str = _format_decimal(res_d)
        num = float(res_d)
        norm_op = "table_sum"
    elif op in ("mean", "average", "avg"):
        res_d = sum(vals, Decimal("0")) / Decimal(len(vals))
        val_str = _format_decimal(res_d.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP))
        num = float(res_d)
        norm_op = "table_mean"
    elif op == "min":
        res_d = min(vals)
        val_str = _format_decimal(res_d)
        num = float(res_d)
        norm_op = "table_min"
    elif op == "max":
        res_d = max(vals)
        val_str = _format_decimal(res_d)
        num = float(res_d)
        norm_op = "table_max"
    elif op == "median":
        num = statistics.median(fvals)
        val_str = _format_float(num, 6)
        norm_op = "table_median"
    else:  # p95
        num = _percentile(fvals, 95.0)
        val_str = _format_float(num, 6)
        norm_op = "table_p95"

    return _make_result(
        prompt=prompt,
        handled=True,
        operation=norm_op,
        value_str=val_str,
        numeric_value=num,
        value=num,
        inputs={"column": col_name, "n": len(vals)},
        formula=f"{norm_op}({col_name})",
        reason=f"solved_{norm_op}",
    )


_LOG_LINE_HINT_RE = re.compile(r"\b(?:INFO|WARN|WARNING|ERROR|FATAL|DEBUG|status=\d{3}|latency_ms=)\b")
_LATENCY_RE = re.compile(r"\b(?:latency_ms|duration_ms|elapsed_ms)\s*[:=]\s*(\d+(?:\.\d+)?)\b|(\d+(?:\.\d+)?)\s*ms\b", re.I)
_STATUS_CODE_RE = re.compile(r"\b(?:status|code|http)\s*[:=]\s*([1-5]\d{2})\b", re.I)


def _try_log_stat_eval(prompt: str, ctx_text: str, q_text: str) -> Optional[System0ComputeResult]:
    q_low = q_text.lower()
    if not any(tok in q_low for tok in ("log", "error_count", "errors", "warn", "p95", "p50", "latency", "status")):
        return None
    log_lines = [ln for ln in ctx_text.splitlines() if ln.strip() and _LOG_LINE_HINT_RE.search(ln)]
    if len(log_lines) < 2:
        return None

    err_cnt = sum(1 for ln in log_lines if re.search(r"\b(?:ERROR|FATAL)\b", ln))
    warn_cnt = sum(1 for ln in log_lines if re.search(r"\b(?:WARN|WARNING)\b", ln))
    status_2xx = status_4xx = status_5xx = 0
    latencies: list[float] = []
    for ln in log_lines:
        ms = _STATUS_CODE_RE.search(ln)
        if ms:
            code = int(ms.group(1))
            if 200 <= code < 300:
                status_2xx += 1
            elif 400 <= code < 500:
                status_4xx += 1
            elif 500 <= code < 600:
                status_5xx += 1
        ml = _LATENCY_RE.search(ln)
        if ml:
            raw_num = ml.group(1) or ml.group(2)
            if raw_num:
                latencies.append(float(raw_num))

    summary: dict[str, Any] = {
        "total_lines": len(log_lines),
        "error_count": err_cnt,
        "warn_count": warn_cnt,
        "status_2xx": status_2xx,
        "status_4xx": status_4xx,
        "status_5xx": status_5xx,
    }
    if latencies:
        s_lat = sorted(latencies)
        summary["latency_min_ms"] = round(s_lat[0], 3)
        summary["latency_p50_ms"] = round(_percentile(s_lat, 50.0), 3)
        summary["latency_p95_ms"] = round(_percentile(s_lat, 95.0), 3)
        summary["latency_max_ms"] = round(s_lat[-1], 3)

    if "error_count" in q_low or "how many error" in q_low or "error count" in q_low:
        return _make_result(
            prompt=prompt,
            handled=True,
            operation="log_error_count",
            value_str=str(err_cnt),
            numeric_value=float(err_cnt),
            value=err_cnt,
            inputs=summary,
            formula="count(ERROR|FATAL lines)",
            reason="solved_log_error_count",
        )
    if "p95" in q_low and latencies:
        p95 = summary["latency_p95_ms"]
        return _make_result(
            prompt=prompt,
            handled=True,
            operation="log_latency_p95",
            value_str=_format_float(p95, 3),
            numeric_value=float(p95),
            value=p95,
            inputs=summary,
            formula="percentile(latencies, 95)",
            reason="solved_log_latency_p95",
        )
    return _make_result(
        prompt=prompt,
        handled=True,
        operation="log_summary",
        value_str=json.dumps(summary, sort_keys=True),
        numeric_value=None,
        value=summary,
        inputs={"total_lines": len(log_lines)},
        formula="log_stats(lines)",
        reason="solved_log_summary",
    )


# ---------------------------------------------------------------------------
# Main System-0 Deterministic Solver
# ---------------------------------------------------------------------------

def _extract_t1_t2_pair(prompt: str, state: Mapping[str, Any], q_low: str) -> Optional[tuple[Decimal, Decimal, str]]:
    old_d = _get_decimal(state, "old_value", "prev_value", "t1_value", "before", "initial", "old", "prev")
    new_d = _get_decimal(state, "new_value", "curr_value", "t2_value", "after", "current", "new", "curr")
    if old_d is not None and new_d is not None:
        return old_d, new_d, "value"

    preferred = next((k for k in state if k in q_low and _to_decimal_safe(state[k]) is not None), None)
    for ln in str(prompt or "").splitlines():
        m_sup = re.search(
            r"\b([A-Za-z_][A-Za-z0-9_]*)\s*[:=]\s*([-+]?\d+(?:\.\d+)?)\s*#\s*(?:supersedes|replaces)\s*([-+]?\d+(?:\.\d+)?)",
            ln,
            flags=re.I,
        )
        if m_sup:
            fld = m_sup.group(1).lower()
            if preferred is None or fld == preferred:
                n_d = _to_decimal_safe(m_sup.group(2))
                o_d = _to_decimal_safe(m_sup.group(3))
                if o_d is not None and n_d is not None:
                    return o_d, n_d, fld
    return None


def solve_system0(prompt: str) -> System0ComputeResult:
    """Attempt deterministic $0 System-0 resolution on `prompt`."""
    text = str(prompt or "")
    if not text.strip() or _NON_MATH_PREFIX_RE.search(text):
        return _make_result(prompt=text, handled=False, operation="none", reason="empty_or_code_prompt")

    ctx_text, q_text = _split_context_and_question(text)
    q_low = q_text.lower()
    text_low = text.lower()
    state, json_objs, _raw_nums = _extract_state_from_prompt(text)

    # 1. Unit Conversions
    unit_res = _try_unit_conversion(q_text if q_text != text else text)
    if unit_res is not None:
        return unit_res

    # 2. Table / CSV / Markdown Aggregation
    tbl_res = _try_table_eval(text, ctx_text, q_text)
    if tbl_res is not None:
        return tbl_res

    # 3. Log-Stat Evaluation
    log_res = _try_log_stat_eval(text, ctx_text, q_text)
    if log_res is not None:
        return log_res

    # 4. JSON Extraction / Count / Sum
    json_res = _try_json_eval(text, json_objs, q_text)
    if json_res is not None:
        return json_res

    # 5. Polytope / Isotonic / Simplex Projection (pure stdlib)
    if any(tok in q_low or tok in text_low for tok in ("polytope", "isotonic", "sum_to_1", "sum-to-1", "arbitrage_free_gap", "simplex")):
        vals = _get_float_list(state, "values", "probs", "probabilities")
        if vals is not None:
            if "isotonic" in q_low or "monotonic" in q_low:
                noninc = bool(re.search(r"\b(?:nonincreasing|non-increasing|decreasing|above)\b", q_low))
                proj = project_isotonic_nonincreasing(vals) if noninc else project_isotonic_nondecreasing(vals)
                proj_list = [round(x, 6) for x in proj]
                return _make_result(
                    prompt=text,
                    handled=True,
                    operation="isotonic_projection",
                    value_str=json.dumps(proj_list),
                    numeric_value=None,
                    value=proj_list,
                    inputs={"values": vals, "nonincreasing": noninc},
                    formula="pava_nonincreasing" if noninc else "pava_nondecreasing",
                    reason="solved_isotonic_projection",
                )
            exhaustive = bool(state.get("exhaustive", True))
            if "non_exhaustive" in q_low or "non-exhaustive" in q_low:
                exhaustive = False
            if "projected" in q_low or ("simplex" in q_low and "gap" not in q_low and "arbitrage" not in q_low):
                proj = [round(x, 6) for x in project_simplex(vals, exhaustive=exhaustive)]
                return _make_result(
                    prompt=text,
                    handled=True,
                    operation="simplex_projection",
                    value_str=json.dumps(proj),
                    numeric_value=None,
                    value=proj,
                    inputs={"probs": vals, "exhaustive": exhaustive},
                    formula="project_simplex(probs)",
                    reason="solved_simplex_projection",
                )
            ps = sum(vals)
            gap = abs(ps - 1.0) if exhaustive else max(0.0, ps - 1.0)
            return _make_result(
                prompt=text,
                handled=True,
                operation="sum_to_1_arbitrage_gap",
                value_str=_format_float(gap, 6),
                numeric_value=float(gap),
                value=float(gap),
                inputs={"probs": vals, "exhaustive": exhaustive},
                formula="abs(sum(probs) - 1.0)" if exhaustive else "max(0.0, sum(probs) - 1.0)",
                reason="solved_sum_to_1_arbitrage",
            )

    # 6. Bregman Divergence / Kelly / Proper Bet
    if any(tok in q_low or tok in text_low for tok in ("bregman", "proper_bet", "proper bet", "kelly")):
        p_vec = _get_float_list(state, "p", "forecast", "forecast_prob", "p_forecast")
        q_vec = _get_float_list(state, "q", "market_prob", "midpoint", "market_price", "price")
        rule = str(state.get("rule") or state.get("scoring_rule") or "brier").lower()
        for cand in ("brier", "logarithmic", "log", "spherical"):
            if cand in q_low:
                rule = cand
                break
        if p_vec is not None and q_vec is not None and len(p_vec) == len(q_vec):
            if "bregman" in q_low:
                div = bregman_divergence(q_vec, p_vec, rule=rule)
                return _make_result(
                    prompt=text,
                    handled=True,
                    operation="bregman_divergence",
                    value_str=_format_float(div, 8),
                    numeric_value=float(div),
                    value=float(div),
                    inputs={"q": q_vec, "p": p_vec, "rule": rule},
                    formula=f"bregman_divergence(q, p, rule={rule!r})",
                    reason="solved_bregman_divergence",
                )
            if "kelly" in q_low:
                budget = float(_get_decimal(state, "budget", "bankroll") or Decimal("1.0"))
                fraction = float(_get_decimal(state, "kelly_fraction", "fraction") or Decimal("1.0"))
                shares = [round(x, 8) for x in kelly_bet(p_vec, q_vec, budget=budget, fraction=fraction)]
                return _make_result(
                    prompt=text,
                    handled=True,
                    operation="kelly_bet",
                    value_str=json.dumps(shares),
                    numeric_value=None,
                    value=shares,
                    inputs={"p": p_vec, "q": q_vec, "budget": budget, "fraction": fraction},
                    formula="kelly_bet(p, q, budget, fraction)",
                    reason="solved_kelly_bet",
                )
            if "proper_bet" in q_low or "proper bet" in q_low:
                scale = float(_get_decimal(state, "scale") or Decimal("1.0"))
                shares = [round(x, 8) for x in proper_bet(p_vec, q_vec, rule=rule, scale=scale)]
                return _make_result(
                    prompt=text,
                    handled=True,
                    operation="proper_bet",
                    value_str=json.dumps(shares),
                    numeric_value=None,
                    value=shares,
                    inputs={"p": p_vec, "q": q_vec, "rule": rule, "scale": scale},
                    formula=f"proper_bet(p, q, rule={rule!r}, scale={scale})",
                    reason="solved_proper_bet",
                )

    # 7. Polymarket Taker Fee & Net-of-Fee EV / Breakeven
    if any(
        tok in q_low or tok in text_low
        for tok in ("taker_fee", "taker fee", "polymarket fee", "net_ev", "net_payout", "net_profit", "breakeven_prob", "net_breakeven")
    ):
        shares_d = _get_decimal(state, "shares", "contracts", "size", "c")
        price_d = _get_decimal(state, "price", "p", "fill_price", "entry_price")
        if price_d is None:
            b_d = _get_decimal(state, "best_bid", "bid")
            a_d = _get_decimal(state, "best_ask", "ask")
            if b_d is not None and a_d is not None:
                price_d = (b_d + a_d) / Decimal("2")
        cat = state.get("category") or state.get("market_category") or state.get("fee_category")
        rate_d = _get_decimal(state, "fee_rate", "feerate", "taker_fee_rate")
        cat_or_rate: str | Decimal | None = str(cat) if cat is not None else rate_d
        fee_d = _get_decimal(state, "fee", "fee_usdc", "taker_fee")
        if fee_d is None and shares_d is not None and price_d is not None and cat_or_rate is not None:
            exp_d = _get_decimal(state, "exponent")
            fee_d = calculate_taker_fee_decimal(
                shares_d,
                price_d,
                cat_or_rate,
                exponent=int(exp_d) if exp_d is not None else 1,
            )
        if fee_d is not None and any(tok in q_low for tok in ("taker_fee", "taker fee", "polymarket fee")) and "net_" not in q_low and "breakeven" not in q_low:
            return _make_result(
                prompt=text,
                handled=True,
                operation="polymarket_taker_fee",
                value_str=_format_decimal(fee_d),
                numeric_value=float(fee_d),
                value=float(fee_d),
                inputs={"shares": str(shares_d), "price": str(price_d), "category_or_rate": str(cat_or_rate)},
                formula="round(C * feeRate * p * (1 - p), 5)",
                reason="solved_polymarket_taker_fee",
            )
        if shares_d is not None and price_d is not None and fee_d is not None and shares_d > 0:
            if "breakeven_prob" in q_low or "net_breakeven" in q_low:
                be = price_d + (fee_d / shares_d)
                return _make_result(
                    prompt=text,
                    handled=True,
                    operation="net_breakeven_prob",
                    value_str=_format_decimal(be.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)),
                    numeric_value=float(be),
                    value=float(be),
                    inputs={"shares": str(shares_d), "price": str(price_d), "fee": str(fee_d)},
                    formula="(shares * price + fee) / shares",
                    reason="solved_net_breakeven_prob",
                )
            if "net_payout" in q_low:
                npay = shares_d - fee_d
                return _make_result(
                    prompt=text,
                    handled=True,
                    operation="net_payout",
                    value_str=_format_decimal(npay),
                    numeric_value=float(npay),
                    value=float(npay),
                    inputs={"shares": str(shares_d), "fee": str(fee_d)},
                    formula="shares - fee",
                    reason="solved_net_payout",
                )
            if "net_profit" in q_low:
                nprof = shares_d * (Decimal("1") - price_d) - fee_d
                return _make_result(
                    prompt=text,
                    handled=True,
                    operation="net_profit",
                    value_str=_format_decimal(nprof),
                    numeric_value=float(nprof),
                    value=float(nprof),
                    inputs={"shares": str(shares_d), "price": str(price_d), "fee": str(fee_d)},
                    formula="shares * (1 - price) - fee",
                    reason="solved_net_profit",
                )
            tp = _get_decimal(state, "true_prob", "forecast_prob", "p_star", "win_prob")
            if tp is not None and "net_ev" in q_low:
                nev = shares_d * (tp - price_d) - fee_d
                return _make_result(
                    prompt=text,
                    handled=True,
                    operation="net_ev",
                    value_str=_format_decimal(nev),
                    numeric_value=float(nev),
                    value=float(nev),
                    inputs={"shares": str(shares_d), "price": str(price_d), "true_prob": str(tp), "fee": str(fee_d)},
                    formula="shares * (true_prob - price) - fee",
                    reason="solved_net_ev",
                )

    # 8. Quote Metrics (spread_bps, midpoint, breakeven_edge_bps, spread)
    bid_d = _get_decimal(state, "best_bid", "bid")
    ask_d = _get_decimal(state, "best_ask", "ask")
    spread_bps_d = _get_decimal(state, "spread_bps")
    fee_bps_d = _get_decimal(state, "fee_bps")

    if "spread_bps" in q_low and bid_d is not None and ask_d is not None:
        raw_bps = (ask_d - bid_d) * Decimal("10000")
        rbps = Decimal(str(round(float(raw_bps))))
        return _make_result(
            prompt=text,
            handled=True,
            operation="spread_bps",
            value_str=_format_decimal(rbps),
            numeric_value=float(rbps),
            value=float(rbps),
            inputs={"best_bid": str(bid_d), "best_ask": str(ask_d)},
            formula="round((best_ask - best_bid) * 10000)",
            reason="solved_spread_bps",
        )
    if "midpoint" in q_low and bid_d is not None and ask_d is not None:
        mid_d = (bid_d + ask_d) / Decimal("2")
        return _make_result(
            prompt=text,
            handled=True,
            operation="midpoint",
            value_str=_format_decimal(mid_d),
            numeric_value=float(mid_d),
            value=float(mid_d),
            inputs={"best_bid": str(bid_d), "best_ask": str(ask_d)},
            formula="(best_bid + best_ask) / 2",
            reason="solved_midpoint",
        )
    if "breakeven_edge_bps" in q_low:
        eff_sp = spread_bps_d if spread_bps_d is not None else ((ask_d - bid_d) * Decimal("10000") if bid_d is not None and ask_d is not None else None)
        if eff_sp is not None and fee_bps_d is not None:
            be_d = (eff_sp / Decimal("2")) + fee_bps_d
            return _make_result(
                prompt=text,
                handled=True,
                operation="breakeven_edge_bps",
                value_str=_format_decimal(be_d),
                numeric_value=float(be_d),
                value=float(be_d),
                inputs={"spread_bps": str(eff_sp), "fee_bps": str(fee_bps_d)},
                formula="spread_bps / 2 + fee_bps",
                reason="solved_breakeven_edge_bps",
            )
    if re.search(r"\bspread\b", q_low) and "spread_bps" not in q_low and bid_d is not None and ask_d is not None:
        sp_d = ask_d - bid_d
        return _make_result(
            prompt=text,
            handled=True,
            operation="spread",
            value_str=_format_decimal(sp_d),
            numeric_value=float(sp_d),
            value=float(sp_d),
            inputs={"best_bid": str(bid_d), "best_ask": str(ask_d)},
            formula="best_ask - best_bid",
            reason="solved_spread",
        )

    # 9. Percentage & Basis-Point Deltas
    if any(tok in q_low for tok in ("pct_delta", "percent_change", "percentage_delta", "percentage change", "bps_delta", "delta_bps")):
        pair = _extract_t1_t2_pair(text, state, q_low)
        if pair is not None:
            old_d, new_d, fld = pair
            if any(tok in q_low for tok in ("bps_delta", "delta_bps")):
                delta_d = ((new_d - old_d) / old_d * Decimal("10000")) if ("relative" in q_low and old_d != 0) else ((new_d - old_d) * Decimal("10000"))
                return _make_result(
                    prompt=text,
                    handled=True,
                    operation="bps_delta",
                    value_str=_format_decimal(delta_d),
                    numeric_value=float(delta_d),
                    value=float(delta_d),
                    inputs={"field": fld, "old": str(old_d), "new": str(new_d)},
                    formula="delta_bps",
                    reason="solved_bps_delta",
                )
            if old_d != 0:
                pct_d = ((new_d - old_d) / old_d) * Decimal("100")
                return _make_result(
                    prompt=text,
                    handled=True,
                    operation="pct_delta",
                    value_str=_format_decimal(pct_d),
                    numeric_value=float(pct_d),
                    value=float(pct_d),
                    inputs={"field": fld, "old": str(old_d), "new": str(new_d)},
                    formula=f"(({fld}_new - {fld}_old) / {fld}_old) * 100",
                    reason="solved_pct_delta",
                )

    # 10. Restricted Safe AST Formula (`metric = <expr>` or standalone math expression)
    env: dict[str, Decimal] = {}
    for k, v in state.items():
        d = _to_decimal_safe(v)
        if d is not None:
            env[str(k).lower()] = d

    m_formula = re.search(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([^\n.?]+)", q_text)
    if m_formula:
        target_name = m_formula.group(1).strip().lower()
        expr_str = re.split(r"\s+(?:for|from|in|where|reply|return)\b", m_formula.group(2).strip(), maxsplit=1, flags=re.I)[0].strip()
        val_d = safe_eval_decimal_ast(expr_str, env)
        if val_d is not None:
            return _make_result(
                prompt=text,
                handled=True,
                operation=target_name,
                value_str=_format_decimal(val_d),
                numeric_value=float(val_d),
                value=float(val_d),
                inputs={k: str(v) for k, v in env.items()},
                formula=expr_str,
                reason="solved_ast_formula",
            )

    # Standalone arithmetic expression e.g. "eval: (12 + 8) * 3" or "calculate 2 + 2" or pure expr
    expr_cand = q_text.strip()
    m_prefix = re.match(r"^(?:question:\s*)?(?:eval(?:uate)?|calc(?:ulate)?|compute|what\s+is)\s*[:=]?\s*(.+?)[?.!]*$", expr_cand, flags=re.I)
    if m_prefix:
        expr_cand = m_prefix.group(1).strip()
    if expr_cand and re.search(r"[+\-*/%()]|\b(?:round|abs|min|max|sum|sqrt)\s*\(", expr_cand):
        val_d = safe_eval_decimal_ast(expr_cand, env)
        if val_d is not None:
            return _make_result(
                prompt=text,
                handled=True,
                operation="ast_math",
                value_str=_format_decimal(val_d),
                numeric_value=float(val_d),
                value=float(val_d),
                inputs={k: str(v) for k, v in env.items()},
                formula=expr_cand,
                reason="solved_ast_math",
            )

    return _make_result(prompt=text, handled=False, operation="none", reason="not_system0_deterministic")


# ---------------------------------------------------------------------------
# Blind Arithmetic Reply Verifier & wm-quota-router Compatible Classifier
# ---------------------------------------------------------------------------

def verify_system0_reply(reply: str, prompt: str) -> tuple[bool, str]:
    """Verify candidate reply against deterministic System-0 ground truth."""
    cleaned = str(reply or "").strip()
    if not cleaned:
        return False, "empty_reply"
    if _PLACEHOLDER_RE.search(cleaned):
        return False, "placeholder_echo"
    res = solve_system0(prompt)
    if not res.handled:
        return True, "not_system0_query"
    if res.numeric_value is None:
        if str(res.value) in cleaned:
            return True, "verified_system0_exact"
        return False, "value_mismatch"
    m_num = _NUMBER_TOKEN_RE.search(cleaned.replace("FINAL_ANSWER:", "").replace("####", ""))
    if m_num is None:
        return False, "missing_numeric_answer"
    cand_d = _to_decimal_safe(m_num.group(0))
    if cand_d is None:
        return False, "invalid_numeric_answer"
    tol = max(1e-6, 1e-5 * abs(res.numeric_value))
    if abs(float(cand_d) - res.numeric_value) <= tol:
        return True, "verified_system0_match"
    return False, "arithmetic_mismatch"


def _heuristic_escalation_tier(prompt: str) -> str:
    low = prompt.lower()
    if any(k in low for k in ("architecture", "design", "rfc", "roadmap", "synthesize", "coordinate")):
        return "S4"
    if any(k in low for k in ("multi-file", "deadlock", "race condition", "root cause", "refactor")):
        return "S3-high"
    if any(k in low for k in ("implement", "patch", "fix", "pytest", "cargo", "edit")):
        return "S3-medium"
    if any(k in low for k in ("verify", "audit", "review", "lint", "diff")):
        return "S3-low"
    return "S1"


def route_system0_prefilter(
    prompt: str,
    *,
    track: str = "",
    title: str = "",
    ctx_tok: int = 0,
) -> dict[str, Any]:
    """Fast-path pre-filter returning a `wm-quota-router`-compatible decision dict at $0."""
    res = solve_system0(prompt)
    if res.handled:
        return {
            "ok": True,
            "router": "system0_v1",
            "tier": "S0",
            "sub_tier": "S0-system0",
            "model": "system0_compute",
            "backend": "system0",
            "cost_usd": 0.0,
            "ctx_tok": int(ctx_tok),
            "track": track,
            "title": title,
            "handled": True,
            "escalate": False,
            "operation": res.operation,
            "answer_text": res.answer_text,
            "value": res.value,
            "numeric_value": res.numeric_value,
            "inputs": res.inputs,
            "formula": res.formula,
            "provenance_sha256": res.provenance_sha256,
            "reason": res.reason,
            "policy": dict(POLICY_INVARIANTS),
        }

    esc_tier = _heuristic_escalation_tier(prompt)
    return {
        "ok": True,
        "router": "system0_v1",
        "tier": "escalate",
        "sub_tier": esc_tier,
        "model": None,
        "backend": "escalate",
        "cost_usd": 0.0,
        "ctx_tok": int(ctx_tok),
        "track": track,
        "title": title,
        "handled": False,
        "escalate": True,
        "recommended_tier": esc_tier,
        "operation": "none",
        "answer_text": "",
        "value": None,
        "numeric_value": None,
        "inputs": {},
        "formula": "",
        "provenance_sha256": res.provenance_sha256,
        "reason": f"escalate_to_{esc_tier}:{res.reason}",
        "policy": dict(POLICY_INVARIANTS),
    }


def _read_prompt_arg(prompt: Optional[str], use_stdin: bool) -> str:
    if use_stdin or prompt == "-":
        return sys.stdin.read()
    if prompt is not None:
        return prompt
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise SystemExit("Error: --prompt or --stdin is required.")


def _run_self_test() -> dict[str, Any]:
    cases = [
        ("eval: (12 + 8) * 3 - 10", 50.0, "ast_math"),
        ("convert 2048 MiB to GiB", 2.0, "unit_convert_storage"),
        ("best_bid: 0.40, best_ask: 0.44\nQuestion: what is spread_bps?", 400.0, "spread_bps"),
        ("| item | cost |\n| --- | --- |\n| a | 10 |\n| b | 20 |\n| c | 30 |\nQuestion: sum of cost?", 60.0, "table_sum"),
    ]
    passed = 0
    for prompt, expected_num, expected_op in cases:
        r = solve_system0(prompt)
        if r.handled and r.operation == expected_op and r.numeric_value is not None and abs(r.numeric_value - expected_num) < 1e-6:
            passed += 1
    return {
        "ok": passed == len(cases),
        "passed": passed,
        "total": len(cases),
        "policy": dict(POLICY_INVARIANTS),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="wm-system0", description="Pure-stdlib System-0 Deterministic Compute & Pre-Filter")
    sub = parser.add_subparsers(dest="command", required=True)

    for cmd_name in ("solve", "classify", "route"):
        p = sub.add_parser(cmd_name, help=f"{cmd_name} prompt deterministically at $0")
        p.add_argument("--prompt", default=None, help="Input prompt text (or '-' for stdin)")
        p.add_argument("--stdin", action="store_true", help="Read prompt from stdin")
        p.add_argument("--track", default="", help="Optional track slug (quota-router compat)")
        p.add_argument("--title", default="", help="Optional title (quota-router compat)")
        p.add_argument("--ctx-tok", type=int, default=0, help="Context token count (quota-router compat)")
        p.add_argument("--json", action="store_true", help="Emit JSON output")

    p_ver = sub.add_parser("verify", help="Verify a reply against System-0 ground truth")
    p_ver.add_argument("--prompt", required=True, help="Original prompt")
    p_ver.add_argument("--reply", required=True, help="Candidate reply")
    p_ver.add_argument("--json", action="store_true", help="Emit JSON output")

    p_st = sub.add_parser("self-test", help="Run built-in $0 self-test suite")
    p_st.add_argument("--json", action="store_true", help="Emit JSON output")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "self-test":
        out = _run_self_test()
        if args.json:
            print(json.dumps(out, indent=2))
        else:
            print(f"self-test: {out['passed']}/{out['total']} passed (ok={out['ok']})")
        return 0 if out["ok"] else 1

    if args.command == "verify":
        ok, reason = verify_system0_reply(args.reply, args.prompt)
        out = {"ok": ok, "reason": reason, "policy": dict(POLICY_INVARIANTS)}
        if args.json:
            print(json.dumps(out, indent=2))
        else:
            print(f"verify: ok={ok} reason={reason}")
        return 0 if ok else 1

    prompt = _read_prompt_arg(args.prompt, args.stdin)
    if args.command == "solve":
        res = solve_system0(prompt)
        if args.json:
            print(json.dumps({"ok": True, **res.to_dict(), "policy": dict(POLICY_INVARIANTS)}, indent=2))
        else:
            print(res.answer_text if res.handled else f"UNHANDLED ({res.reason})")
        return 0

    dec = route_system0_prefilter(prompt, track=args.track, title=args.title, ctx_tok=args.ctx_tok)
    if args.json:
        print(json.dumps(dec, indent=2))
    else:
        if dec["handled"]:
            print(f"[S0] system0_compute ({dec['operation']}) -> {dec['answer_text']} | sha={dec['provenance_sha256'][:12]}")
        else:
            print(f"[escalate] -> {dec['recommended_tier']} | {dec['reason']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
