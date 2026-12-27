"""NaviCust AP loadout preflight validator and Key Sphere draft minter."""
from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any

from store import (
    POSTURE_MODIFIERS,
    _connect,
    _jload,
    _row_to_sheet,
    _utc_iso,
    compute_effective_ap,
    load_sphere_grid,
    read_host_homeostat,
    resolve_lakshmi_dir,
)


def navicust_preflight(
    agent_id: str, equipped_ap_nodes: list[str], posture: str, lakshmi_dir: str | Path | None = None
) -> dict[str, Any]:
    """Deterministic preflight validator: checks AP overflow, posture conflict, tier lock & karma freeze."""
    base = resolve_lakshmi_dir(lakshmi_dir)
    grid = load_sphere_grid(base)
    nodes_by_id = {n["id"]: n for n in grid.get("nodes", []) if isinstance(n, dict) and "id" in n}
    con = _connect(base / "agent_sheets.db", readonly=True)
    try:
        row = con.execute("SELECT * FROM agent_sheets WHERE agent_id = ?", (agent_id,)).fetchone()
        if row is None:
            return {"ok": False, "code": "ERR_UNKNOWN_AGENT", "error": "Unknown agent_id"}
        sheet = _row_to_sheet(row)
    finally:
        con.close()

    if posture not in POSTURE_MODIFIERS:
        return {"ok": False, "code": "ERR_INVALID_POSTURE", "error": f"Unknown posture: {posture}"}
    frozen_until = sheet["streak"].get("promotion_frozen_until")
    total_ap = 0
    for nid in equipped_ap_nodes:
        node = nodes_by_id.get(nid)
        if node is None:
            return {"ok": False, "code": "ERR_UNKNOWN_NODE", "error": f"Unknown node: {nid}"}
        if int(node.get("tier", 0)) > sheet["sphere_tier"]:
            return {"ok": False, "code": "ERR_LOCK_SPHERE_REQUIRED", "error": f"Node {nid} requires tier {node['tier']}"}
        if posture == "off_clock" and node.get("constellation") == "external_ops" and int(node.get("tier", 0)) >= 3:
            return {"ok": False, "code": "ERR_POSTURE_CONFLICT", "error": f"off_clock cannot equip external write node {nid}"}
        if frozen_until and int(node.get("tier", 0)) >= 3:
            return {"ok": False, "code": "ERR_KARMA_FROZEN", "error": f"Promotions/high-tier nodes frozen until {frozen_until}"}
        total_ap += int(node.get("ap_cost", 0))

    host = read_host_homeostat(base)
    ap_eff = compute_effective_ap(sheet["ap"]["base_max"], host["ap_multiplier"], posture)
    if total_ap > ap_eff:
        return {"ok": False, "code": "ERR_AP_OVERFLOW", "error": f"Loadout AP {total_ap} exceeds effective max {ap_eff}", "total_ap": total_ap, "effective_max": ap_eff}
    return {"ok": True, "code": "OK", "total_ap": total_ap, "effective_max": ap_eff, "posture": posture}


def update_loadout(
    agent_id: str, equipped_ap_nodes: list[str] | None = None, posture: str | None = None, lakshmi_dir: str | Path | None = None
) -> dict[str, Any]:
    base = resolve_lakshmi_dir(lakshmi_dir)
    con = _connect(base / "agent_sheets.db")
    try:
        row = con.execute("SELECT * FROM agent_sheets WHERE agent_id = ?", (agent_id,)).fetchone()
        if row is None:
            return {"ok": False, "code": "ERR_UNKNOWN_AGENT", "error": "Unknown agent_id"}
        target_nodes = _jload(row["equipped_ap_nodes_json"], []) if equipped_ap_nodes is None else list(equipped_ap_nodes)
        target_posture = row["posture"] if posture is None else posture
    finally:
        con.close()

    check = navicust_preflight(agent_id, target_nodes, target_posture, lakshmi_dir=base)
    if not check["ok"]:
        return check

    host = read_host_homeostat(base)
    con = _connect(base / "agent_sheets.db")
    try:
        con.execute(
            "UPDATE agent_sheets SET equipped_ap_nodes_json=?, posture=?, ap_lakshmi_multiplier=?, ap_posture_modifier=?, ap_effective_max=?, host_regime=?, updated_at=? WHERE agent_id=?",
            (json.dumps(target_nodes), target_posture, host["ap_multiplier"], POSTURE_MODIFIERS[target_posture], check["effective_max"], host["regime"], _utc_iso(), agent_id),
        )
        con.commit()
    finally:
        con.close()
    return {"ok": True, "agent_id": agent_id, "equipped_ap_nodes": target_nodes, "posture": target_posture, "ap_effective_max": check["effective_max"]}


def mint_key_sphere_draft(
    agent_id: str,
    allowed_operations: list[str],
    scope_root: str,
    net_allowlist: list[str] | None = None,
    max_spend_usdc: float = 0.0,
    ttl_s: int = 900,
    issuer_did: str = "did:key:lucas-hardware-pending",
    lakshmi_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Prepare a bounded MandalaPass Key Sphere draft (never auto-signs inside iframe)."""
    if not allowed_operations or any("*" in op for op in allowed_operations):
        return {"ok": False, "code": "ERR_WILDCARD_OP", "error": "Exact allowed_operations required; wildcards forbidden"}
    base = resolve_lakshmi_dir(lakshmi_dir)
    pass_id = f"ks-{uuid.uuid4().hex[:12]}"
    jti = f"jti-{uuid.uuid4().hex}"
    now_ts = time.time()
    now_iso = _utc_iso(now_ts)
    exp_iso = _utc_iso(now_ts + max(60, int(ttl_s)))
    con = _connect(base / "agent_sheets.db")
    try:
        con.execute(
            """INSERT INTO key_spheres (pass_id, jti, issuer_did, grantee_agent_id, allowed_operations_json,
               scope_root, net_allowlist_json, max_spend_usdc, ttl_s, fork_depth, status, created_at, expires_at, consumed_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (pass_id, jti, issuer_did, agent_id, json.dumps(list(allowed_operations)), scope_root, json.dumps(list(net_allowlist or [])), float(max_spend_usdc), int(ttl_s), 0, "draft_pending_hardware_sig", now_iso, exp_iso, None),
        )
        con.commit()
    finally:
        con.close()
    return {
        "ok": True,
        "pass_id": pass_id,
        "jti": jti,
        "status": "draft_pending_hardware_sig",
        "grantee_agent_id": agent_id,
        "allowed_operations": list(allowed_operations),
        "scope_root": scope_root,
        "ttl_s": int(ttl_s),
        "expires_at": exp_iso,
    }
