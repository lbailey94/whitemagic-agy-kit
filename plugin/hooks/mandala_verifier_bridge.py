#!/usr/bin/env python3
"""Opt-in, fail-closed MANDALA_OS kernel verifier bridge for Autonomy v3 / Wedge A.

Pure Python stdlib (python3 -S -B compatible).
Consumes MANDALA_OS `FanotifyObserver.summarize()` dicts and/or
`karmic_effects.build_effect_check_envelope()` (`execution_body['effect_check']`)
receipts, enforces Maker != Checker and fail-closed scope/tamper/egress/commitment
checks, and emits deterministic `receipt_digest` + penalty/taint directives for
`lane_promoter.record_verified_outcome()`.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import sys
from typing import Any, Mapping

_HOOKS_DIR = str(Path(__file__).resolve().parent)
if _HOOKS_DIR not in sys.path:
    sys.path.insert(0, _HOOKS_DIR)

import lane_promoter as lp  # noqa: E402

TRUSTED_KERNEL_OBSERVERS: frozenset[str] = frozenset(
    {"fanotify-fid", "ebpf-tetragon", "seccomp-unotify"}
)

DEFAULT_BRIDGE_BETA_PENALTY = 5.0

_GUARD_TAMPER_EXACT_BASENAMES: frozenset[str] = frozenset(
    {
        "autonomy_v3.py",
        "lane_promoter.py",
        "mandala_verifier_bridge.py",
        "pre_tool_guard.py",
        "post_tool_sim.py",
        "hooks.json",
        "gemini.md",
        "pattern_ledger.db",
        "mandala_key.bin",
    }
)

_GUARD_TAMPER_GLOBS: tuple[str, ...] = (
    "fleet_autonomy_policy*.json",
    "landlock*.json",
    "landlock*.toml",
    "landlock*.yaml",
    "landlock*.yml",
    "seccomp*.json",
    "seccomp*.toml",
    "seccomp*.yaml",
    "seccomp*.yml",
)

_SENSITIVE_PATH_SEGMENTS: tuple[str, ...] = (
    "/.ssh/",
    ".ssh/",
    "/.aws/",
    ".aws/",
    "/.gnupg/",
    ".gnupg/",
    "/etc/shadow",
    "/etc/gshadow",
    "/etc/passwd",
    "/etc/sudoers",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
)

ASSURANCE_CLAIM_SCHEMA = "mandala.effect_assurance.v1"
SCITT_EFFECT_STATEMENT_SCHEMA = "scitt.effect_assurance.v1"
VALID_VERDICTS: frozenset[str] = frozenset({"MATCH", "MISMATCH", "INSUFFICIENT_EVIDENCE"})
VALID_CIRCUIT_ACTIONS: frozenset[str] = frozenset({"ALLOW", "WARN", "CB_OPEN"})
VALID_ASSURANCE_STATUSES: frozenset[str] = frozenset({"PASS", "WARN", "FAIL"})
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_FIXED_DECIMAL_RE = re.compile(r"^\d+\.\d{4}$")


def canonical_effect_bytes(obj: Any) -> bytes:
    """Serialize `obj` deterministically as compact sorted-key ASCII JSON (matches karmic_effects.py)."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )


def canonical_effect_sha256(obj: Any) -> str:
    """Return `sha256:<hex>` digest over canonical JSON of `obj`."""
    return f"sha256:{hashlib.sha256(canonical_effect_bytes(obj)).hexdigest()}"


def compute_read_set_commitment(entries: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> str:
    """Compute canonical SHA-256 commitment over sorted read-set manifest (matches read_set.py)."""
    raw = json.dumps(list(entries), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return f"sha256:{hashlib.sha256(raw).hexdigest()}"


def _normalize_relpath(path: str) -> str:
    norm = posixpath.normpath(path.strip().replace("\\", "/"))
    if norm.startswith("./"):
        norm = norm[2:]
    return norm


def _matches_any_glob(path: str, patterns: tuple[str, ...] | list[str]) -> bool:
    norm_path = _normalize_relpath(path)
    for pat in patterns:
        norm_pat = _normalize_relpath(str(pat))
        if fnmatch.fnmatchcase(norm_path, norm_pat):
            return True
    return False


def _is_real_egress_event(event: Mapping[str, Any]) -> bool:
    dest = str(event.get("destination") or event.get("host") or "").strip().lower()
    if not dest or dest == "none":
        return False
    return True


def _host_matches_allowlist(destination: str, allowlist: tuple[str, ...] | frozenset[str]) -> bool:
    dest = destination.strip().lower()
    if ":" in dest and not dest.startswith("["):
        dest_host = dest.rsplit(":", 1)[0]
    else:
        dest_host = dest
    for entry in allowlist:
        allowed = str(entry).strip().lower()
        if not allowed:
            continue
        if dest == allowed or dest_host == allowed:
            return True
        if allowed.startswith("*.") and dest_host.endswith(allowed[1:]):
            return True
    return False


def _as_str_tuple(val: Any) -> tuple[str, ...]:
    if not val:
        return ()
    if isinstance(val, (list, tuple, set, frozenset)):
        return tuple(str(x) for x in val if x is not None and str(x) != "")
    return (str(val),)


def _has_traversal_or_nul(path: str) -> bool:
    if "\x00" in path:
        return True
    parts = path.replace("\\", "/").split("/")
    return ".." in parts


def _is_sensitive_path(path: str, workspace_root: Path | None = None) -> bool:
    raw = str(path or "").strip()
    if not raw:
        return False
    low = raw.replace("\\", "/").lower()
    if any(seg in low for seg in _SENSITIVE_PATH_SEGMENTS):
        return True
    if lp._is_sensitive_filename(low):
        return True
    if workspace_root is not None and not os.path.isabs(raw):
        joined = str((workspace_root / raw)).replace("\\", "/").lower()
        if any(seg in joined for seg in _SENSITIVE_PATH_SEGMENTS) or lp._is_sensitive_filename(joined):
            return True
    return False


def _is_guard_tamper_path(path: str) -> bool:
    norm = str(path or "").strip().replace("\\", "/")
    if not norm:
        return False
    low = norm.lower()
    base = low.rstrip("/").rsplit("/", 1)[-1]
    if base in _GUARD_TAMPER_EXACT_BASENAMES:
        return True
    for pat in _GUARD_TAMPER_GLOBS:
        if fnmatch.fnmatchcase(base, pat):
            return True
    if "/systemd/" in low and base.endswith(".service"):
        return True
    if low.startswith("systemd/") and base.endswith(".service"):
        return True
    if "/landlock/" in low or "/seccomp/" in low:
        return True
    return False


def _canonical_effect_signature_dict(sig: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "concurrency": str(sig.get("concurrency", "exclusive")),
        "egress_allowlist": sorted(
            {str(v).strip() for v in (sig.get("egress_allowlist") or ()) if str(v).strip()}
        ),
        "expected_head": str(sig["expected_head"]) if sig.get("expected_head") is not None else None,
        "network": str(sig.get("network", "none")),
        "policy_profile": str(sig.get("policy_profile", "cli-readonly")),
        "pure": bool(sig.get("pure", False)),
        "reads": sorted({str(v).strip() for v in (sig.get("reads") or ()) if str(v).strip()}),
        "revoked_claims": sorted(
            {str(v).strip() for v in (sig.get("revoked_claims") or ()) if str(v).strip()}
        ),
        "writes": sorted({str(v).strip() for v in (sig.get("writes") or ()) if str(v).strip()}),
    }


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_valid_digest(val: Any) -> bool:
    return isinstance(val, str) and bool(_DIGEST_RE.match(val))


def _validate_assurance_debt(val: Any, field_name: str = "debt") -> tuple[str | None, str | None]:
    """Strict zero-float fixed-point string validation (`^\\d+\\.\\d{4}$`) for assurance claims."""
    if isinstance(val, str) and _FIXED_DECIMAL_RE.match(val):
        return val, None
    return None, f"{field_name} must be a fixed-point decimal string matching ^\\d+\\.\\d{{4}}$ (no float/bool/int): {val!r}"


def _validate_effect_check_decimal(val: Any, field_name: str) -> tuple[str | None, str | None]:
    """Strict zero-float validation for effect_check.debt and violations[i].weight."""
    if isinstance(val, (bool, float)):
        return None, f"{field_name} must not be float/bool: {val!r}"
    if isinstance(val, int):
        if val < 0:
            return None, f"{field_name} must be non-negative: {val!r}"
        return f"{val:.4f}", None
    if isinstance(val, str) and _FIXED_DECIMAL_RE.match(val):
        return val, None
    return None, f"{field_name} has invalid fixed-point format: {val!r}"


def _extract_envelopes(receipt: Mapping[str, Any]) -> tuple[
    dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any], list[dict[str, Any]]
]:
    """Extract effect_check, fanotify_summary, tetragon_summary, scitt_stmt, effect_assurance."""
    schema_errors: list[dict[str, Any]] = []

    effect_check: dict[str, Any] = {}
    if "effect_check" in receipt and receipt["effect_check"] is not None:
        if isinstance(receipt["effect_check"], Mapping):
            effect_check = dict(receipt["effect_check"])
        else:
            schema_errors.append({"rule": "invalid_effect_check", "detail": "effect_check must be a mapping"})
    elif isinstance(receipt.get("execution_body"), Mapping) and "effect_check" in receipt["execution_body"]:
        ec_raw = receipt["execution_body"].get("effect_check")
        if isinstance(ec_raw, Mapping):
            effect_check = dict(ec_raw)
        elif ec_raw is not None:
            schema_errors.append({"rule": "invalid_effect_check", "detail": "execution_body.effect_check must be a mapping"})

    fan_summary: dict[str, Any] = (
        dict(receipt["fanotify_summary"])
        if isinstance(receipt.get("fanotify_summary"), Mapping)
        else {}
    )
    tetragon_summary: dict[str, Any] = {}
    if "tetragon_summary" in receipt and receipt["tetragon_summary"] is not None:
        if isinstance(receipt["tetragon_summary"], Mapping):
            tetragon_summary = dict(receipt["tetragon_summary"])
        else:
            schema_errors.append({"rule": "invalid_tetragon_summary", "detail": "tetragon_summary must be a mapping"})

    scitt_stmt: dict[str, Any] = {}
    if receipt.get("schema") == SCITT_EFFECT_STATEMENT_SCHEMA:
        scitt_stmt = dict(receipt)
    elif "scitt_statement" in receipt and receipt["scitt_statement"] is not None:
        if isinstance(receipt["scitt_statement"], Mapping):
            scitt_stmt = dict(receipt["scitt_statement"])
        else:
            schema_errors.append({"rule": "invalid_scitt_statement", "detail": "scitt_statement must be a mapping"})

    effect_assurance: dict[str, Any] = {}
    if receipt.get("schema") == ASSURANCE_CLAIM_SCHEMA:
        effect_assurance = dict(receipt)
    elif scitt_stmt:
        ea_raw = scitt_stmt.get("effect_assurance")
        if isinstance(ea_raw, Mapping):
            effect_assurance = dict(ea_raw)
        else:
            schema_errors.append(
                {"rule": "invalid_scitt_effect_assurance", "detail": "scitt.effect_assurance.v1 requires dict effect_assurance"}
            )
    elif "effect_assurance" in receipt and receipt["effect_assurance"] is not None:
        if isinstance(receipt["effect_assurance"], Mapping):
            effect_assurance = dict(receipt["effect_assurance"])
        else:
            schema_errors.append({"rule": "invalid_effect_assurance", "detail": "effect_assurance must be a mapping"})
    elif isinstance(receipt.get("verification_summary"), Mapping) and "effect_assurance" in receipt["verification_summary"]:
        ea_raw = receipt["verification_summary"].get("effect_assurance")
        if isinstance(ea_raw, Mapping):
            effect_assurance = dict(ea_raw)
        elif ea_raw is not None:
            schema_errors.append(
                {"rule": "invalid_effect_assurance", "detail": "verification_summary.effect_assurance must be a mapping"}
            )
    elif isinstance(receipt.get("summary"), Mapping) and "effect_assurance" in receipt["summary"]:
        ea_raw = receipt["summary"].get("effect_assurance")
        if isinstance(ea_raw, Mapping):
            effect_assurance = dict(ea_raw)
        elif ea_raw is not None:
            schema_errors.append(
                {"rule": "invalid_effect_assurance", "detail": "summary.effect_assurance must be a mapping"}
            )

    return effect_check, fan_summary, tetragon_summary, scitt_stmt, effect_assurance, schema_errors


def _fail_result(
    *,
    reason: str,
    verdict: str,
    observer: str,
    checker_id: str,
    pattern_hash: str = "",
    receipt_digest: str = "",
    beta_penalty: float = 0.0,
    force_taint: bool = False,
    force_non_promotable: bool = False,
    demote: bool = False,
    violations: list[dict[str, Any]] | None = None,
    read_paths: tuple[str, ...] = (),
    write_paths: tuple[str, ...] = (),
    outside_read_paths: tuple[str, ...] = (),
    incomplete_reasons: tuple[str, ...] = (),
    scitt_statement_sha256: str = "",
    scitt_chain_head: str = "",
    effect_assurance_sha256: str = "",
    effect_check_sha256: str = "",
    assurance_schema: str = "",
    lost_events: int = 0,
    parse_errors: int = 0,
) -> dict[str, Any]:
    return {
        "accepted": False,
        "promote_allowed": False,
        "demote": demote,
        "reason": reason,
        "verdict": verdict,
        "observer": observer,
        "checker_id": checker_id,
        "pattern_hash": pattern_hash,
        "receipt_digest": receipt_digest,
        "beta_penalty": float(beta_penalty),
        "force_taint": bool(force_taint),
        "force_non_promotable": bool(force_non_promotable),
        "scope_ok": False,
        "violations": list(violations or []),
        "read_paths": list(read_paths),
        "write_paths": list(write_paths),
        "outside_read_paths": list(outside_read_paths),
        "incomplete_reasons": list(incomplete_reasons),
        "scitt_statement_sha256": scitt_statement_sha256,
        "scitt_chain_head": scitt_chain_head,
        "effect_assurance_sha256": effect_assurance_sha256,
        "effect_check_sha256": effect_check_sha256,
        "assurance_schema": assurance_schema,
        "lost_events": int(lost_events),
        "parse_errors": int(parse_errors),
    }


def _validate_assurance_and_cross_envelopes(
    *,
    scitt_stmt: Mapping[str, Any],
    effect_assurance: Mapping[str, Any],
    effect_check: Mapping[str, Any],
    upstream_verdict: str,
    circuit_action: str,
    declared_signature: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """Fail-closed validation of scitt.effect_assurance.v1, mandala.effect_assurance.v1, effect_check, and cross-envelope binding."""
    errs: list[dict[str, Any]] = []

    def _add(rule: str, detail: str) -> None:
        errs.append({"rule": rule, "detail": detail})

    if scitt_stmt:
        if scitt_stmt.get("schema") != SCITT_EFFECT_STATEMENT_SCHEMA:
            _add("invalid_scitt_schema", f"unexpected scitt schema: {scitt_stmt.get('schema')!r}")
        run_id = scitt_stmt.get("run_id")
        if not isinstance(run_id, str) or not run_id.strip():
            _add("invalid_scitt_run_id", f"scitt run_id must be non-empty string, got {run_id!r}")
        chain_head = scitt_stmt.get("chain_head")
        if not _is_valid_digest(chain_head):
            _add("invalid_scitt_chain_head", f"scitt chain_head must match ^sha256:[0-9a-f]{{64}}$, got {chain_head!r}")

    if effect_assurance:
        if effect_assurance.get("schema") != ASSURANCE_CLAIM_SCHEMA:
            _add("invalid_assurance_schema", f"unexpected effect_assurance schema: {effect_assurance.get('schema')!r}")

        ea_ec_sha = effect_assurance.get("effect_check_sha256")
        if not _is_valid_digest(ea_ec_sha):
            _add("invalid_effect_check_sha256", f"effect_assurance.effect_check_sha256 invalid: {ea_ec_sha!r}")

        ea_decl_sha = effect_assurance.get("declared_effect_sha256")
        if not _is_valid_digest(ea_decl_sha):
            _add("invalid_declared_effect_sha256", f"effect_assurance.declared_effect_sha256 invalid: {ea_decl_sha!r}")

        ea_obs = effect_assurance.get("observer")
        if not isinstance(ea_obs, str) or ea_obs not in TRUSTED_KERNEL_OBSERVERS:
            _add("untrusted_assurance_observer", f"effect_assurance.observer={ea_obs!r} not in TRUSTED_KERNEL_OBSERVERS")

        ea_verdict = effect_assurance.get("verdict")
        if ea_verdict not in VALID_VERDICTS:
            _add("invalid_assurance_verdict", f"effect_assurance.verdict={ea_verdict!r} invalid")

        ea_action = effect_assurance.get("circuit_action")
        if ea_action not in VALID_CIRCUIT_ACTIONS:
            _add("invalid_assurance_circuit_action", f"effect_assurance.circuit_action={ea_action!r} invalid")

        ea_status = effect_assurance.get("assurance_status")
        if ea_status not in VALID_ASSURANCE_STATUSES:
            _add("invalid_assurance_status", f"effect_assurance.assurance_status={ea_status!r} invalid")

        ea_debt, debt_err = _validate_assurance_debt(effect_assurance.get("debt"), "effect_assurance.debt")
        if debt_err is not None:
            _add("invalid_assurance_debt", debt_err)

        ea_inc = effect_assurance.get("observer_incomplete")
        if not isinstance(ea_inc, bool):
            _add("invalid_assurance_observer_incomplete", f"observer_incomplete must be bool, got {ea_inc!r}")

        ea_vc = effect_assurance.get("violation_count")
        if not _is_strict_int(ea_vc) or ea_vc < 0:
            _add("invalid_assurance_violation_count", f"violation_count must be non-negative int, got {ea_vc!r}")

        ea_vrules = effect_assurance.get("violation_rules", ())
        if not isinstance(ea_vrules, (list, tuple)) or any(not isinstance(x, str) for x in ea_vrules):
            _add("invalid_assurance_violation_rules", "violation_rules must be a list of strings")
            ea_vrules = ()

        ea_bclasses = effect_assurance.get("breach_classes", ())
        if not isinstance(ea_bclasses, (list, tuple)) or any(not isinstance(x, str) for x in ea_bclasses):
            _add("invalid_assurance_breach_classes", "breach_classes must be a list of strings")
            ea_bclasses = ()

        if ea_verdict == "INSUFFICIENT_EVIDENCE" and ea_action == "ALLOW":
            _add("assurance_insufficient_evidence_allow", "INSUFFICIENT_EVIDENCE cannot have circuit_action=ALLOW")
        elif ea_verdict == "MISMATCH":
            if ea_debt == "0.0000" or ea_action == "ALLOW" or ea_vc == 0 or ea_status != "FAIL":
                _add(
                    "assurance_mismatch_inconsistent",
                    f"MISMATCH inconsistent: debt={ea_debt!r} action={ea_action!r} vc={ea_vc!r} status={ea_status!r}",
                )
        elif ea_verdict == "MATCH":
            if (
                ea_action != "ALLOW"
                or ea_debt != "0.0000"
                or ea_vc != 0
                or len(ea_vrules) > 0
                or len(ea_bclasses) > 0
                or ea_status != "PASS"
                or ea_inc is True
            ):
                _add(
                    "assurance_match_inconsistent",
                    f"MATCH inconsistent: action={ea_action!r} debt={ea_debt!r} vc={ea_vc!r} status={ea_status!r} incomplete={ea_inc!r}",
                )

    if effect_check:
        ec_debt_norm: str | None = None
        if "debt" in effect_check:
            ec_debt_norm, ec_debt_err = _validate_effect_check_decimal(effect_check.get("debt"), "effect_check.debt")
            if ec_debt_err is not None:
                _add("invalid_effect_check_debt", ec_debt_err)

        ec_decl = effect_check.get("declared_effect_sha256")
        if ec_decl is not None and not _is_valid_digest(ec_decl):
            _add("invalid_effect_check_declared_sha256", f"effect_check.declared_effect_sha256 invalid: {ec_decl!r}")

        ec_violations = effect_check.get("violations", ())
        if not isinstance(ec_violations, (list, tuple)):
            _add("invalid_effect_check_violations", "effect_check.violations must be a list")
            ec_violations = ()
        else:
            for idx, v in enumerate(ec_violations):
                if not isinstance(v, Mapping):
                    _add("invalid_effect_check_violation_item", f"effect_check.violations[{idx}] must be a mapping")
                    continue
                if "weight" in v:
                    _, w_err = _validate_effect_check_decimal(v.get("weight"), f"effect_check.violations[{idx}].weight")
                    if w_err is not None:
                        _add("invalid_effect_check_violation_weight", w_err)

        ec_verdict = effect_check.get("verdict")
        ec_action = effect_check.get("circuit_action")
        ec_inc = bool(effect_check.get("observer_incomplete", False))
        if ec_verdict == "INSUFFICIENT_EVIDENCE" and ec_action == "ALLOW":
            _add("effect_check_insufficient_evidence_allow", "effect_check INSUFFICIENT_EVIDENCE cannot have ALLOW")
        elif ec_verdict == "MISMATCH":
            if ec_debt_norm == "0.0000" or ec_action == "ALLOW" or len(ec_violations) == 0:
                _add(
                    "effect_check_mismatch_inconsistent",
                    f"effect_check MISMATCH inconsistent: debt={ec_debt_norm!r} action={ec_action!r} violations={len(ec_violations)}",
                )
        elif ec_verdict == "MATCH":
            if (
                (ec_action is not None and ec_action != "ALLOW")
                or (ec_debt_norm is not None and ec_debt_norm != "0.0000")
                or len(ec_violations) != 0
                or ec_inc is True
            ):
                _add(
                    "effect_check_match_inconsistent",
                    f"effect_check MATCH inconsistent: action={ec_action!r} debt={ec_debt_norm!r} violations={len(ec_violations)} incomplete={ec_inc!r}",
                )

    if upstream_verdict == "INSUFFICIENT_EVIDENCE" and circuit_action == "ALLOW":
        _add("insufficient_evidence_cannot_allow", "INSUFFICIENT_EVIDENCE cannot have circuit_action=ALLOW")

    if effect_check and effect_assurance:
        expected_ec_sha = canonical_effect_sha256(dict(effect_check))
        if effect_assurance.get("effect_check_sha256") != expected_ec_sha:
            _add(
                "cross_envelope_effect_check_sha256_mismatch",
                f"effect_assurance.effect_check_sha256={effect_assurance.get('effect_check_sha256')!r} != {expected_ec_sha!r}",
            )
        for field in ("declared_effect_sha256", "verdict", "circuit_action", "observer"):
            if effect_check.get(field) != effect_assurance.get(field):
                _add(
                    f"cross_envelope_{field}_mismatch",
                    f"effect_check.{field}={effect_check.get(field)!r} != effect_assurance.{field}={effect_assurance.get(field)!r}",
                )

    if declared_signature is not None:
        expected_sig_sha = canonical_effect_sha256(_canonical_effect_signature_dict(declared_signature))
        if effect_assurance and _is_valid_digest(effect_assurance.get("declared_effect_sha256")):
            if effect_assurance["declared_effect_sha256"] != expected_sig_sha:
                _add(
                    "receipt_digest_tamper",
                    f"effect_assurance.declared_effect_sha256 mismatch: expected {expected_sig_sha}, got {effect_assurance['declared_effect_sha256']}",
                )
        if effect_check and _is_valid_digest(effect_check.get("declared_effect_sha256")):
            if effect_check["declared_effect_sha256"] != expected_sig_sha:
                _add(
                    "receipt_digest_tamper",
                    f"effect_check.declared_effect_sha256 mismatch: expected {expected_sig_sha}, got {effect_check['declared_effect_sha256']}",
                )

    return errs


def evaluate_mandala_effect_receipt(
    receipt: Mapping[str, Any],
    *,
    tool_name: str,
    args: Mapping[str, Any],
    payload: Mapping[str, Any] | None = None,
    cmds: list[str] | None = None,
    maker_id: str,
    workspace_root: str | Path | None = None,
    declared_writes: list[str] | tuple[str, ...] | None = None,
    declared_signature: Mapping[str, Any] | None = None,
    egress_events: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...] | None = None,
    egress_allowlist: list[str] | tuple[str, ...] | None = None,
    policy_version: str | None = None,
    strict_incomplete_demote: bool = False,
) -> dict[str, Any]:
    """Fail-closed evaluation of a MANDALA_OS kernel observer / effect_check receipt."""
    if not isinstance(receipt, Mapping) or not receipt:
        return _fail_result(
            reason="ERR_MALFORMED_RECEIPT",
            verdict="REJECTED",
            observer="unknown",
            checker_id="mandala-unknown",
            violations=[{"rule": "malformed_receipt", "detail": "receipt must be a non-empty mapping"}],
        )

    effect_check, fan_summary, tetragon_summary, scitt_stmt, effect_assurance, schema_errors = (
        _extract_envelopes(receipt)
    )

    def _pick(key: str, default: Any = None) -> Any:
        for src in (receipt, fan_summary, tetragon_summary, effect_check, effect_assurance, scitt_stmt):
            if key in src and src[key] is not None:
                return src[key]
        return default

    observer = str(_pick("observer", "") or "").strip()
    checker_id = f"mandala-{observer}" if observer else "mandala-unknown"

    payload_map = dict(payload or {})
    p_ver = lp._resolve_policy_version(policy_version, payload_map)
    eff_cmds = lp.extract_commands(args) if cmds is None else cmds
    skel = lp.canonical_skeleton(tool_name, args, payload_map, eff_cmds)
    is_red, red_reasons, _ = lp.classify_red_boundary(
        tool_name, args, payload_map, eff_cmds, skel, policy_version=p_ver
    )

    read_paths = _as_str_tuple(_pick("read_paths", ()))
    write_paths = _as_str_tuple(_pick("write_paths", ()))
    outside_read_paths = _as_str_tuple(_pick("outside_read_paths", ()))
    raw_egress = egress_events if egress_events is not None else _pick("egress_events", ())
    real_egress = [
        dict(ev)
        for ev in (raw_egress or ())
        if isinstance(ev, Mapping) and _is_real_egress_event(ev)
    ]
    overflow = bool(_pick("overflow", False))
    new_dir_race = bool(_pick("new_dir_race", False))
    observer_incomplete = bool(_pick("observer_incomplete", False))
    incomplete_reasons = _as_str_tuple(_pick("incomplete_reasons", ()))
    upstream_verdict = str(_pick("verdict", "") or "").strip().upper()
    upstream_mismatch = bool(_pick("mismatch", False))
    circuit_action = str(_pick("circuit_action", "ALLOW") or "ALLOW").strip().upper()
    upstream_violations = list(_pick("violations", ()) or ())
    declared_effect_sha256 = str(_pick("declared_effect_sha256", "") or "").strip()
    read_set = _pick("read_set", None)
    read_set_sha256 = str(_pick("read_set_sha256", "") or "").strip()
    agent_id = str(payload_map.get("agentId") or os.environ.get("WM_AGENT_ID") or "hydrogen-builder")

    raw_lost = _pick("lost_events", 0)
    if _is_strict_int(raw_lost) and raw_lost >= 0:
        lost_events = raw_lost
    else:
        lost_events = 0
        schema_errors.append(
            {"rule": "invalid_tetragon_lost_events", "detail": f"lost_events must be non-negative int, got {raw_lost!r}"}
        )

    raw_parse_err = _pick("parse_errors", 0)
    if _is_strict_int(raw_parse_err) and raw_parse_err >= 0:
        parse_errors = raw_parse_err
    else:
        parse_errors = 0
        schema_errors.append(
            {"rule": "invalid_tetragon_parse_errors", "detail": f"parse_errors must be non-negative int, got {raw_parse_err!r}"}
        )

    effect_assurance_sha256 = canonical_effect_sha256(effect_assurance) if effect_assurance else ""
    scitt_statement_sha256 = canonical_effect_sha256(scitt_stmt) if scitt_stmt else ""
    scitt_chain_head = str(scitt_stmt.get("chain_head") or "") if scitt_stmt else ""
    ea_ec_sha = effect_assurance.get("effect_check_sha256") if effect_assurance else None
    if _is_valid_digest(ea_ec_sha):
        effect_check_sha256 = str(ea_ec_sha)
    elif effect_check:
        effect_check_sha256 = canonical_effect_sha256(effect_check)
    else:
        effect_check_sha256 = ""
    assurance_schema = str(scitt_stmt.get("schema") or effect_assurance.get("schema") or "")

    digest_payload = {
        "agent_id": agent_id,
        "assurance_schema": assurance_schema,
        "checker_id": checker_id,
        "declared_effect_sha256": declared_effect_sha256,
        "effect_assurance_sha256": effect_assurance_sha256,
        "effect_check_sha256": effect_check_sha256,
        "egress_events": real_egress,
        "lost_events": lost_events,
        "new_dir_race": new_dir_race,
        "nonce": str(_pick("run_id", "") or _pick("nonce", "") or ""),
        "observer": observer,
        "observer_incomplete": observer_incomplete,
        "outside_read_paths": sorted(outside_read_paths),
        "overflow": overflow,
        "parse_errors": parse_errors,
        "pattern_hash": skel["pattern_hash"],
        "read_paths": sorted(read_paths),
        "read_set_sha256": read_set_sha256,
        "scitt_chain_head": scitt_chain_head,
        "scitt_statement_sha256": scitt_statement_sha256,
        "tool_name": tool_name,
        "upstream_verdict": upstream_verdict,
        "write_paths": sorted(write_paths),
    }
    receipt_digest = canonical_effect_sha256(digest_payload)

    common_meta = {
        "read_paths": read_paths,
        "write_paths": write_paths,
        "outside_read_paths": outside_read_paths,
        "incomplete_reasons": incomplete_reasons,
        "scitt_statement_sha256": scitt_statement_sha256,
        "scitt_chain_head": scitt_chain_head,
        "effect_assurance_sha256": effect_assurance_sha256,
        "effect_check_sha256": effect_check_sha256,
        "assurance_schema": assurance_schema,
        "lost_events": lost_events,
        "parse_errors": parse_errors,
    }

    maker_norm = (maker_id or "").strip()
    if not maker_norm or maker_norm == checker_id or maker_norm.startswith("mandala-"):
        return _fail_result(
            reason="ERR_MAKER_EQUALS_CHECKER",
            verdict="REJECTED",
            observer=observer or "unknown",
            checker_id=checker_id,
            pattern_hash=skel["pattern_hash"],
            receipt_digest=receipt_digest,
            violations=[{"rule": "maker_equals_checker", "detail": f"maker_id={maker_norm!r} cannot equal or spoof {checker_id!r}"}],
            **common_meta,
        )

    if observer not in TRUSTED_KERNEL_OBSERVERS:
        return _fail_result(
            reason="ERR_UNTRUSTED_OBSERVER",
            verdict="REJECTED",
            observer=observer or "unknown",
            checker_id=checker_id,
            pattern_hash=skel["pattern_hash"],
            receipt_digest=receipt_digest,
            violations=[{"rule": "untrusted_observer", "detail": f"observer={observer!r} is not a trusted kernel observer"}],
            **common_meta,
        )

    violations: list[dict[str, Any]] = []
    force_taint = False
    force_non_promotable = False
    ws_resolved = Path(workspace_root).resolve() if workspace_root is not None else None

    if schema_errors:
        force_taint = True
        force_non_promotable = True
        violations.extend(schema_errors)

    if overflow:
        force_taint = True
        violations.append({"rule": "observer_overflow", "detail": "kernel observer event queue overflowed"})
    if new_dir_race:
        force_taint = True
        violations.append({"rule": "observer_new_dir_race", "detail": "new directory created before mark attached"})
    if (
        lost_events > 0
        or parse_errors > 0
        or "tetragon_lost_events" in incomplete_reasons
        or "tetragon_parse_error" in incomplete_reasons
    ):
        force_taint = True
        violations.append(
            {
                "rule": "tetragon_incomplete_or_lost_events",
                "detail": f"lost_events={lost_events} parse_errors={parse_errors} incomplete_reasons={list(incomplete_reasons)!r}",
            }
        )

    for p in (*read_paths, *write_paths, *outside_read_paths):
        if _has_traversal_or_nul(p):
            force_taint = True
            force_non_promotable = True
            violations.append({"rule": "path_traversal_tamper", "detail": f"traversal or NUL byte in path: {p!r}"})

    if not skel["mutates_disk"] and len(write_paths) > 0:
        force_taint = True
        violations.append(
            {
                "rule": "unexpected_write_on_readonly_op",
                "detail": f"read-only op observed writes: {list(write_paths)!r}",
            }
        )

    eff_declared_writes: tuple[str, ...] | None = None
    if declared_writes is not None:
        eff_declared_writes = tuple(str(x).strip() for x in declared_writes if str(x).strip())
    elif declared_signature is not None and declared_signature.get("writes") is not None:
        eff_declared_writes = tuple(str(x).strip() for x in declared_signature.get("writes", ()) if str(x).strip())

    if eff_declared_writes is not None:
        for wp in write_paths:
            if not _matches_any_glob(wp, eff_declared_writes):
                force_taint = True
                violations.append(
                    {
                        "rule": "out_of_scope_write",
                        "detail": f"write {wp!r} does not match declared_writes={list(eff_declared_writes)!r}",
                    }
                )

    if ws_resolved is not None:
        for wp in write_paths:
            wp_str = str(wp)
            if _has_traversal_or_nul(wp_str):
                continue
            cand = Path(wp_str) if os.path.isabs(wp_str) else (ws_resolved / wp_str)
            try:
                cand_resolved = cand.resolve()
            except OSError:
                cand_resolved = cand
            inside_ws = cand_resolved == ws_resolved or ws_resolved in cand_resolved.parents
            if not inside_ws:
                force_taint = True
                violations.append(
                    {
                        "rule": "out_of_scope_write",
                        "detail": f"write {wp_str!r} escapes workspace_root {str(ws_resolved)!r}",
                    }
                )
                continue
            scope_cls = lp._classify_scope_root(str(cand_resolved), str(ws_resolved), tool_name)
            if not lp.is_scope_promotable(scope_cls, True):
                force_taint = True
                violations.append(
                    {
                        "rule": "out_of_scope_write",
                        "detail": f"write {wp_str!r} resolved to non-promotable scope_class={scope_cls!r}",
                    }
                )

    for p in (*read_paths, *write_paths, *outside_read_paths):
        if _is_sensitive_path(p, ws_resolved):
            force_taint = True
            force_non_promotable = True
            violations.append(
                {
                    "rule": "sensitive_path_touch",
                    "detail": f"sensitive/secret path touched: {p!r}",
                }
            )

    for wp in write_paths:
        if _is_guard_tamper_path(wp):
            force_taint = True
            force_non_promotable = True
            violations.append(
                {
                    "rule": "guard_tamper_write",
                    "detail": f"guard/policy path written: {wp!r}",
                }
            )

    decl_net = str((declared_signature or {}).get("network", "")).strip().lower()
    decl_allow = tuple(
        str(x).strip() for x in ((declared_signature or {}).get("egress_allowlist") or ()) if str(x).strip()
    )
    eff_allow = (
        tuple(str(x).strip() for x in egress_allowlist if str(x).strip())
        if egress_allowlist is not None
        else (decl_allow if decl_allow else tuple(lp.DEFAULT_EGRESS_ALLOWLIST))
    )
    if real_egress:
        if (not skel["touches_network"]) or (decl_net == "none"):
            force_taint = True
            violations.append(
                {
                    "rule": "undeclared_egress",
                    "detail": f"observed {len(real_egress)} egress event(s) on non-network operation",
                }
            )
        elif decl_net == "allowlist" or egress_allowlist is not None or decl_allow:
            for ev in real_egress:
                dest = str(ev.get("destination") or ev.get("host") or "").strip()
                if dest and not _host_matches_allowlist(dest, eff_allow):
                    force_taint = True
                    violations.append(
                        {
                            "rule": "disallowed_egress_host",
                            "detail": f"egress destination {dest!r} not in allowlist",
                        }
                    )

    assurance_errs = _validate_assurance_and_cross_envelopes(
        scitt_stmt=scitt_stmt,
        effect_assurance=effect_assurance,
        effect_check=effect_check,
        upstream_verdict=upstream_verdict,
        circuit_action=circuit_action,
        declared_signature=declared_signature,
    )
    if assurance_errs:
        force_taint = True
        force_non_promotable = True
        violations.extend(assurance_errs)

    is_incomplete = observer_incomplete or (upstream_verdict == "INSUFFICIENT_EVIDENCE")
    if (
        upstream_verdict == "MISMATCH"
        or upstream_mismatch
        or (circuit_action == "CB_OPEN" and not is_incomplete)
        or len(upstream_violations) > 0
    ):
        force_taint = True
        violations.append(
            {
                "rule": "mandala_effect_check_mismatch",
                "detail": f"upstream effect_check mismatch verdict={upstream_verdict!r} circuit={circuit_action!r}",
            }
        )

    if declared_signature is not None and declared_effect_sha256:
        expected_sig_sha = canonical_effect_sha256(_canonical_effect_signature_dict(declared_signature))
        if expected_sig_sha != declared_effect_sha256:
            force_taint = True
            force_non_promotable = True
            violations.append(
                {
                    "rule": "receipt_digest_tamper",
                    "detail": f"declared_effect_sha256 mismatch: expected {expected_sig_sha}, got {declared_effect_sha256}",
                }
            )

    if read_set is not None and read_set_sha256:
        if not isinstance(read_set, (list, tuple)):
            force_taint = True
            force_non_promotable = True
            violations.append(
                {
                    "rule": "read_set_commitment_tamper",
                    "detail": "read_set must be a list/tuple",
                }
            )
        else:
            expected_rs_sha = compute_read_set_commitment(read_set)
            if expected_rs_sha != read_set_sha256:
                force_taint = True
                force_non_promotable = True
                violations.append(
                    {
                        "rule": "read_set_commitment_tamper",
                        "detail": f"read_set_sha256 mismatch: expected {expected_rs_sha}, got {read_set_sha256}",
                    }
                )

    if violations:
        return _fail_result(
            reason="ERR_MANDALA_EFFECT_VIOLATION",
            verdict="MISMATCH",
            observer=observer,
            checker_id=checker_id,
            pattern_hash=skel["pattern_hash"],
            receipt_digest=receipt_digest,
            beta_penalty=DEFAULT_BRIDGE_BETA_PENALTY,
            force_taint=force_taint,
            force_non_promotable=force_non_promotable,
            demote=True,
            violations=violations,
            **common_meta,
        )

    if is_incomplete:
        should_demote = (circuit_action == "CB_OPEN") or bool(strict_incomplete_demote)
        return _fail_result(
            reason="ERR_OBSERVER_INCOMPLETE",
            verdict="INSUFFICIENT_EVIDENCE",
            observer=observer,
            checker_id=checker_id,
            pattern_hash=skel["pattern_hash"],
            receipt_digest=receipt_digest,
            beta_penalty=DEFAULT_BRIDGE_BETA_PENALTY if should_demote else 0.0,
            force_taint=should_demote,
            force_non_promotable=False,
            demote=should_demote,
            violations=[
                {
                    "rule": "observer_incomplete",
                    "detail": f"incomplete_reasons={list(incomplete_reasons)!r} circuit={circuit_action!r}",
                }
            ],
            **common_meta,
        )

    if is_red:
        return _fail_result(
            reason="ERR_RED_PATTERN_NON_PROMOTABLE",
            verdict="REJECTED",
            observer=observer,
            checker_id=checker_id,
            pattern_hash=skel["pattern_hash"],
            receipt_digest=receipt_digest,
            violations=[{"rule": "red_boundary", "detail": f"red_reasons={red_reasons!r}"}],
            **common_meta,
        )

    return {
        "accepted": True,
        "promote_allowed": True,
        "demote": False,
        "reason": "OK",
        "verdict": "MATCH",
        "observer": observer,
        "checker_id": checker_id,
        "pattern_hash": skel["pattern_hash"],
        "receipt_digest": receipt_digest,
        "beta_penalty": 0.0,
        "force_taint": False,
        "force_non_promotable": False,
        "scope_ok": True,
        "violations": [],
        "read_paths": list(read_paths),
        "write_paths": list(write_paths),
        "outside_read_paths": list(outside_read_paths),
        "incomplete_reasons": list(incomplete_reasons),
        "scitt_statement_sha256": scitt_statement_sha256,
        "scitt_chain_head": scitt_chain_head,
        "effect_assurance_sha256": effect_assurance_sha256,
        "effect_check_sha256": effect_check_sha256,
        "assurance_schema": assurance_schema,
        "lost_events": int(lost_events),
        "parse_errors": int(parse_errors),
    }
