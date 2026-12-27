"""Lakshmi RPG Character Sheet, Sphere Grid, KH AP Budget & Novelty Triage Engine."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from loadout import mint_key_sphere_draft, navicust_preflight, update_loadout
from store import (
    AP_MULTIPLIERS,
    FROZEN_DAYS_SECONDS,
    MAX_BASE_AP,
    POSTURE_MODIFIERS,
    XP_DOMAIN_BASE,
    _connect,
    _jload,
    _utc_iso,
    _utc_now,
    compute_effective_ap,
    get_snapshot,
    load_sphere_grid,
    read_host_homeostat,
    resolve_lakshmi_dir,
    xp_required,
)

__all__ = [
    "AP_MULTIPLIERS",
    "POSTURE_MODIFIERS",
    "XP_DOMAIN_BASE",
    "compute_effective_ap",
    "get_snapshot",
    "load_sphere_grid",
    "read_host_homeostat",
    "resolve_lakshmi_dir",
    "xp_required",
    "ingest_verified_cpr",
    "apply_asymmetric_demotion",
    "navicust_preflight",
    "update_loadout",
    "triage_decision",
    "mint_key_sphere_draft",
]


def ingest_verified_cpr(
    agent_id: str,
    cpr_sha256: str,
    cpr_schema: str,
    maker_id: str,
    checker_id: str,
    domain: str,
    pattern_hash: str,
    s_novelty: float = 0.0,
    w_verify: float = 1.0,
    lakshmi_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Mint XP strictly from non-replayed CPR receipts where Maker != Checker."""
    if not maker_id or not checker_id or maker_id.strip() == checker_id.strip():
        return {"ok": False, "xp_delta": 0, "reason": "maker_equals_checker"}
    base = resolve_lakshmi_dir(lakshmi_dir)
    con = _connect(base / "agent_sheets.db")
    try:
        row = con.execute("SELECT * FROM agent_sheets WHERE agent_id = ?", (agent_id,)).fetchone()
        if row is None:
            return {"ok": False, "xp_delta": 0, "reason": "unknown_agent"}
        dup = con.execute(
            "SELECT 1 FROM xp_events WHERE agent_id = ? AND cpr_sha256 = ?", (agent_id, cpr_sha256)
        ).fetchone()
        if dup is not None:
            return {"ok": False, "xp_delta": 0, "reason": "replay_cpr"}

        today = _utc_now().date().isoformat()
        n_today = int(
            con.execute(
                "SELECT COUNT(*) FROM xp_events WHERE agent_id = ? AND pattern_hash = ? AND substr(created_at, 1, 10) = ?",
                (agent_id, pattern_hash, today),
            ).fetchone()[0]
        )
        d_repeat = 1.0 / (1.0 + 0.25 * n_today)
        xp_base = XP_DOMAIN_BASE.get(domain, 5)
        novelty = max(0.0, min(1.0, float(s_novelty)))
        xp_delta = max(0, int(round(xp_base * (1.0 + 0.5 * novelty) * float(w_verify) * d_repeat)))

        level = int(row["level"])
        xp_total = int(row["xp_total"]) + xp_delta
        xp_next = int(row["xp_next_level"])
        ap_base = int(row["ap_base_max"])
        while xp_total >= xp_next:
            level += 1
            ap_base = min(MAX_BASE_AP, ap_base + 2)
            xp_next += xp_required(level)

        streak = _jload(row["streak_json"], {})
        streak["clean_verified_runs"] = int(streak.get("clean_verified_runs", 0)) + 1
        host = read_host_homeostat(base)
        ap_eff = compute_effective_ap(ap_base, host["ap_multiplier"], row["posture"])
        now_iso = _utc_iso()

        con.execute(
            """INSERT INTO xp_events
               (agent_id, cpr_sha256, cpr_schema, maker_id, checker_id, domain, pattern_hash, xp_delta, s_novelty, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (agent_id, cpr_sha256, cpr_schema, maker_id, checker_id, domain, pattern_hash, xp_delta, novelty, now_iso),
        )
        con.execute(
            """UPDATE agent_sheets SET level=?, xp_total=?, xp_next_level=?, ap_base_max=?,
               ap_lakshmi_multiplier=?, ap_effective_max=?, host_regime=?, streak_json=?,
               last_cpr_sha256=?, updated_at=? WHERE agent_id=?""",
            (
                level, xp_total, xp_next, ap_base, host["ap_multiplier"], ap_eff,
                host["regime"], json.dumps(streak), cpr_sha256, now_iso, agent_id,
            ),
        )
        con.commit()
        return {"ok": True, "xp_delta": xp_delta, "level": level, "xp_total": xp_total, "d_repeat": round(d_repeat, 4)}
    finally:
        con.close()


def apply_asymmetric_demotion(
    agent_id: str, reason: str, severity: int = 1, lakshmi_dir: str | Path | None = None
) -> dict[str, Any]:
    """Instant asymmetric penalty: drop tier, zero streak, add karma debt, freeze promotions 7d, revoke Key Spheres."""
    base = resolve_lakshmi_dir(lakshmi_dir)
    con = _connect(base / "agent_sheets.db")
    try:
        row = con.execute("SELECT * FROM agent_sheets WHERE agent_id = ?", (agent_id,)).fetchone()
        if row is None:
            return {"ok": False, "error": "unknown_agent"}
        prev_tier = int(row["sphere_tier"])
        sev = max(1, int(severity))
        new_tier = 0 if sev >= 2 else max(0, prev_tier - 1)
        now_ts = time.time()
        now_iso = _utc_iso(now_ts)
        frozen_until = _utc_iso(now_ts + FROZEN_DAYS_SECONDS)

        alignment = _jload(row["alignment_json"], {})
        alignment["karma_debt"] = round(float(alignment.get("karma_debt", 0.0)) + float(sev), 3)
        alignment["dharma_blocks_30d"] = int(alignment.get("dharma_blocks_30d", 0)) + 1

        streak = _jload(row["streak_json"], {})
        streak["clean_verified_runs"] = 0
        streak["promotion_frozen_until"] = frozen_until

        demotion_rec = {"reason": reason, "severity": sev, "prev_tier": prev_tier, "new_tier": new_tier, "frozen_until": frozen_until, "at": now_iso}
        con.execute("UPDATE key_spheres SET status='revoked' WHERE grantee_agent_id=? AND status IN ('minted','active','draft_pending_hardware_sig')", (agent_id,))
        con.execute("INSERT INTO demotions (agent_id, reason, severity, prev_tier, new_tier, frozen_until, created_at) VALUES (?,?,?,?,?,?,?)", (agent_id, reason, sev, prev_tier, new_tier, frozen_until, now_iso))
        con.execute(
            "UPDATE agent_sheets SET sphere_tier=?, alignment_json=?, streak_json=?, key_spheres_json='[]', last_demotion_json=?, updated_at=? WHERE agent_id=?",
            (new_tier, json.dumps(alignment), json.dumps(streak), json.dumps(demotion_rec), now_iso, agent_id),
        )
        con.commit()
        return {"ok": True, **demotion_rec}
    finally:
        con.close()


def triage_decision(
    agent_id: str, pattern_hash: str, decision: str, observation_id: int | None = None, lakshmi_dir: str | Path | None = None
) -> dict[str, Any]:
    """Record Once / Promote / Deny on a pattern, enforcing hard anti-rubber-stamp non_promotable lock."""
    dec = decision.strip().lower()
    if dec not in ("once", "promote", "deny"):
        return {"ok": False, "error": f"Invalid triage decision: {decision}"}
    base = resolve_lakshmi_dir(lakshmi_dir)

    frozen_until = None
    acon = _connect(base / "agent_sheets.db", readonly=True)
    try:
        arow = acon.execute("SELECT streak_json FROM agent_sheets WHERE agent_id=?", (agent_id,)).fetchone()
        if arow:
            frozen_until = _jload(arow["streak_json"], {}).get("promotion_frozen_until")
    finally:
        acon.close()

    pcon = _connect(base / "pattern_ledger.db")
    try:
        pat = pcon.execute("SELECT * FROM patterns WHERE agent_id=? AND pattern_hash=?", (agent_id, pattern_hash)).fetchone()
        if pat and int(pat["non_promotable"]) == 1 and dec == "promote":
            return {"ok": False, "code": "ERR_NON_PROMOTABLE", "error": "Dynamic execution sinks are permanently non_promotable"}
        if dec == "promote" and frozen_until:
            return {"ok": False, "code": "ERR_KARMA_FROZEN", "error": f"Promotions frozen until {frozen_until}"}

        status_map = {"once": "approved_once", "promote": "promoted", "deny": "denied"}
        if observation_id is not None:
            pcon.execute("UPDATE shadow_observations SET triage_status=? WHERE id=?", (status_map[dec], int(observation_id)))
        else:
            pcon.execute("UPDATE shadow_observations SET triage_status=? WHERE agent_id=? AND pattern_hash=? AND triage_status='pending'", (status_map[dec], agent_id, pattern_hash))

        now_iso = _utc_iso()
        if pat is None:
            obs = pcon.execute("SELECT * FROM shadow_observations WHERE agent_id=? AND pattern_hash=? ORDER BY id DESC LIMIT 1", (agent_id, pattern_hash)).fetchone()
            nprom = int(obs["non_promotable"]) if obs else 0
            if nprom == 1 and dec == "promote":
                pcon.rollback()
                return {"ok": False, "code": "ERR_NON_PROMOTABLE", "error": "Dynamic execution sinks are permanently non_promotable"}
            alpha = 2.0 if dec == "promote" else 1.0
            beta = 7.0 if dec == "deny" else 2.0
            n_clean = 1 if dec == "promote" else 0
            pcon.execute(
                """INSERT INTO patterns (agent_id, pattern_hash, tool_name, exec_basename, flag_shape, scope_root_class,
                   mutates_disk, touches_network, payload_bucket, alpha, beta, n_clean, d_sessions, non_promotable,
                   last_lane, last_s_score, promoted_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    agent_id, pattern_hash,
                    obs["tool_name"] if obs else "unknown", obs["exec_basename"] if obs else "unknown",
                    obs["flag_shape"] if obs else "", obs["scope_root_class"] if obs else "workspace_or_other",
                    int(obs["mutates_disk"]) if obs else 0, int(obs["touches_network"]) if obs else 0,
                    obs["payload_bucket"] if obs else "0", alpha, beta, n_clean, 1, nprom,
                    "amber", float(obs["s_score"]) if obs else 0.5, now_iso if dec == "promote" else None, now_iso,
                ),
            )
        else:
            alpha = float(pat["alpha"]) + (1.0 if dec == "promote" else 0.0)
            beta = float(pat["beta"]) + (5.0 if dec == "deny" else 0.0)
            n_clean = int(pat["n_clean"]) + (1 if dec == "promote" else 0)
            pcon.execute(
                "UPDATE patterns SET alpha=?, beta=?, n_clean=?, promoted_at=COALESCE(?, promoted_at), updated_at=? WHERE agent_id=? AND pattern_hash=?",
                (alpha, beta, n_clean, now_iso if dec == "promote" else None, now_iso, agent_id, pattern_hash),
            )
        pcon.commit()
        return {"ok": True, "decision": dec, "pattern_hash": pattern_hash, "alpha": alpha, "beta": beta, "n_clean": n_clean}
    finally:
        pcon.close()
