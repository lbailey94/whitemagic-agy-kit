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
    "/etc/passwd",
    "/etc/sudoers",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
)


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
    incomplete_reasons: tuple[str, ...] = (),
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
        "incomplete_reasons": list(incomplete_reasons),
    }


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

    effect_check = (
        receipt.get("effect_check")
        if isinstance(receipt.get("effect_check"), Mapping)
        else (
            receipt["execution_body"]["effect_check"]
            if isinstance(receipt.get("execution_body"), Mapping)
            and isinstance(receipt["execution_body"].get("effect_check"), Mapping)
            else {}
        )
    )
    fan_summary = (
        receipt.get("fanotify_summary")
        if isinstance(receipt.get("fanotify_summary"), Mapping)
        else {}
    )

    def _pick(key: str, default: Any = None) -> Any:
        if key in receipt and receipt[key] is not None:
            return receipt[key]
        if key in fan_summary and fan_summary[key] is not None:
            return fan_summary[key]
        if key in effect_check and effect_check[key] is not None:
            return effect_check[key]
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

    digest_payload = {
        "agent_id": agent_id,
        "checker_id": checker_id,
        "declared_effect_sha256": declared_effect_sha256,
        "egress_events": real_egress,
        "new_dir_race": new_dir_race,
        "nonce": str(_pick("run_id", "") or _pick("nonce", "") or ""),
        "observer": observer,
        "observer_incomplete": observer_incomplete,
        "overflow": overflow,
        "pattern_hash": skel["pattern_hash"],
        "read_paths": sorted(read_paths),
        "read_set_sha256": read_set_sha256,
        "tool_name": tool_name,
        "upstream_verdict": upstream_verdict,
        "write_paths": sorted(write_paths),
    }
    receipt_digest = canonical_effect_sha256(digest_payload)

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
            read_paths=read_paths,
            write_paths=write_paths,
            incomplete_reasons=incomplete_reasons,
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
            read_paths=read_paths,
            write_paths=write_paths,
            incomplete_reasons=incomplete_reasons,
        )

    violations: list[dict[str, Any]] = []
    force_taint = False
    force_non_promotable = False
    ws_resolved = Path(workspace_root).resolve() if workspace_root is not None else None

    if overflow:
        force_taint = True
        violations.append({"rule": "observer_overflow", "detail": "kernel observer event queue overflowed"})
    if new_dir_race:
        force_taint = True
        violations.append({"rule": "observer_new_dir_race", "detail": "new directory created before mark attached"})

    for p in (*read_paths, *write_paths):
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

    for p in (*read_paths, *write_paths):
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
            read_paths=read_paths,
            write_paths=write_paths,
            incomplete_reasons=incomplete_reasons,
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
            read_paths=read_paths,
            write_paths=write_paths,
            incomplete_reasons=incomplete_reasons,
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
            read_paths=read_paths,
            write_paths=write_paths,
            incomplete_reasons=incomplete_reasons,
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
        "incomplete_reasons": list(incomplete_reasons),
    }
