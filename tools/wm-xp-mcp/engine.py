#!/usr/bin/env python3
"""Core state & rules engine for wm-xp-mcp (lakshmi-agent-sheet/1.1 + pattern_ledger.db)."""

from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

LAKSHMI_REGIME_MULTIPLIER = {
    "optimal": 1.0,
    "conserve": 0.6,
    "critical": 0.3,
    "unknown": 0.5,
}

POSTURE_MULTIPLIER = {
    "on_clock": 1.0,
    "off_clock": 1.25,
}

XP_BASE_BY_DOMAIN = {
    "read": 2,
    "audit": 2,
    "draft": 5,
    "refactor": 5,
    "test": 10,
    "build": 10,
    "milestone": 20,
    "amber_escalation": 20,
}

NON_PROMOTABLE_SINKS = (
    "bash -c",
    "sh -c",
    "zsh -c",
    "python -c",
    "python3 -c",
    "node -e",
    "eval",
    "| sh",
    "| bash",
    "|sh",
    "|bash",
    "sudo",
)


def default_lakshmi_dir() -> Path:
    env = os.environ.get("WM_LAKSHMI_DIR")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".local" / "share" / "lakshmi"


def xp_required_for_level(level: int) -> int:
    return int(round(100.0 * (max(1, int(level)) ** 1.6)))


def ensure_lakshmi_dbs(lakshmi_dir: Path | None = None) -> Path:
    base = lakshmi_dir or default_lakshmi_dir()
    base.mkdir(parents=True, exist_ok=True)
    agent_db = base / "agent_sheets.db"
    pat_db = base / "pattern_ledger.db"

    acon = sqlite3.connect(agent_db)
    acon.execute("PRAGMA journal_mode=WAL;")
    acon.execute("PRAGMA synchronous=NORMAL;")
    acon.executescript(
        """
        CREATE TABLE IF NOT EXISTS agent_sheets (
            agent_id TEXT PRIMARY KEY,
            schema_version TEXT NOT NULL DEFAULT 'lakshmi-agent-sheet/1.1',
            peer_tier TEXT NOT NULL DEFAULT 'local',
            level INTEGER NOT NULL DEFAULT 1,
            xp_total INTEGER NOT NULL DEFAULT 0,
            xp_next_level INTEGER NOT NULL DEFAULT 100,
            sphere_tier INTEGER NOT NULL DEFAULT 0,
            unlocked_nodes_json TEXT NOT NULL DEFAULT '[]',
            equipped_ap_nodes_json TEXT NOT NULL DEFAULT '[]',
            posture TEXT NOT NULL DEFAULT 'on_clock',
            ap_base_max INTEGER NOT NULL DEFAULT 10,
            ap_lakshmi_multiplier REAL NOT NULL DEFAULT 1.0,
            ap_posture_modifier REAL NOT NULL DEFAULT 1.0,
            ap_effective_max INTEGER NOT NULL DEFAULT 10,
            ap_used_session INTEGER NOT NULL DEFAULT 0,
            host_regime TEXT NOT NULL DEFAULT 'optimal',
            stats_json TEXT NOT NULL DEFAULT '{}',
            alignment_json TEXT NOT NULL DEFAULT '{}',
            streak_json TEXT NOT NULL DEFAULT '{}',
            key_spheres_json TEXT NOT NULL DEFAULT '[]',
            last_cpr_sha256 TEXT,
            last_demotion_json TEXT,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS xp_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_id TEXT NOT NULL,
            cpr_sha256 TEXT NOT NULL UNIQUE,
            cpr_schema TEXT NOT NULL,
            maker_id TEXT NOT NULL,
            checker_id TEXT NOT NULL,
            domain TEXT NOT NULL,
            pattern_hash TEXT,
            xp_delta INTEGER NOT NULL,
            s_novelty REAL NOT NULL DEFAULT 0.0,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS key_spheres (
            pass_id TEXT PRIMARY KEY,
            jti TEXT NOT NULL UNIQUE,
            issuer_did TEXT NOT NULL,
            grantee_agent_id TEXT NOT NULL,
            allowed_operations_json TEXT NOT NULL,
            scope_root TEXT NOT NULL,
            net_allowlist_json TEXT NOT NULL DEFAULT '[]',
            max_spend_usdc REAL NOT NULL DEFAULT 0.0,
            ttl_s INTEGER NOT NULL DEFAULT 900,
            fork_depth INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            consumed_at TEXT
        );
        CREATE TABLE IF NOT EXISTS demotions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_id TEXT NOT NULL,
            reason TEXT NOT NULL,
            severity REAL NOT NULL,
            prev_tier INTEGER NOT NULL,
            new_tier INTEGER NOT NULL,
            frozen_until TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """
    )
    acon.commit()
    acon.close()

    pcon = sqlite3.connect(pat_db)
    pcon.execute("PRAGMA journal_mode=WAL;")
    pcon.execute("PRAGMA synchronous=NORMAL;")
    pcon.executescript(
        """
        CREATE TABLE IF NOT EXISTS patterns (
            agent_id TEXT NOT NULL,
            pattern_hash TEXT NOT NULL,
            tool_name TEXT NOT NULL,
            exec_basename TEXT NOT NULL,
            flag_shape TEXT NOT NULL,
            scope_root_class TEXT NOT NULL,
            mutates_disk INTEGER NOT NULL DEFAULT 0,
            touches_network INTEGER NOT NULL DEFAULT 0,
            payload_bucket TEXT NOT NULL,
            alpha REAL NOT NULL DEFAULT 1.0,
            beta REAL NOT NULL DEFAULT 2.0,
            n_clean INTEGER NOT NULL DEFAULT 0,
            d_sessions INTEGER NOT NULL DEFAULT 0,
            non_promotable INTEGER NOT NULL DEFAULT 0,
            last_session_id TEXT,
            last_lane TEXT NOT NULL DEFAULT 'amber',
            last_s_score REAL NOT NULL DEFAULT 0.5,
            promoted_at TEXT,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (agent_id, pattern_hash)
        );
        CREATE TABLE IF NOT EXISTS shadow_observations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            agent_id TEXT NOT NULL,
            session_id TEXT,
            pattern_hash TEXT NOT NULL,
            tool_name TEXT NOT NULL,
            exec_basename TEXT NOT NULL,
            flag_shape TEXT NOT NULL,
            scope_root_class TEXT NOT NULL,
            mutates_disk INTEGER NOT NULL,
            touches_network INTEGER NOT NULL,
            payload_bucket TEXT NOT NULL,
            non_promotable INTEGER NOT NULL,
            s_score REAL NOT NULL,
            lane TEXT NOT NULL,
            triage_status TEXT NOT NULL DEFAULT 'pending',
            preview TEXT
        );
        CREATE TABLE IF NOT EXISTS pattern_session_days (
            agent_id TEXT NOT NULL,
            pattern_hash TEXT NOT NULL,
            session_date TEXT NOT NULL,
            PRIMARY KEY (agent_id, pattern_hash, session_date)
        );
        """
    )
    pcon.commit()
    pcon.close()
    return base


def load_sphere_grid(lakshmi_dir: Path | None = None) -> dict[str, Any]:
    base = lakshmi_dir or default_lakshmi_dir()
    grid_file = base / "sphere_grid_v1.json"
    if grid_file.is_file():
        return json.loads(grid_file.read_text(encoding="utf-8"))
    return {
        "schema": "lakshmi-sphere-grid/1.0",
        "version": "1.0.0",
        "center_node": "obs.fs_read",
        "constellations": [],
        "nodes": [
            {"id": "obs.fs_read", "label": "Workspace Read", "constellation": "code_build", "tier": 0, "ap_cost": 0, "edges_from": []},
            {"id": "draft.cow_write", "label": "CoW Write", "constellation": "code_build", "tier": 1, "ap_cost": 1, "edges_from": ["obs.fs_read"]},
            {"id": "exec.landlock_test", "label": "Landlock Test", "constellation": "code_build", "tier": 2, "ap_cost": 2, "edges_from": ["draft.cow_write"]},
            {"id": "ext.gh_read", "label": "Vetted API Read", "constellation": "external_ops", "tier": 3, "ap_cost": 5, "edges_from": ["exec.landlock_test"]},
        ],
    }


def canonical_pattern_record(
    tool_name: str,
    exec_basename: str,
    flag_shape: str,
    scope_root_class: str,
    mutates_disk: bool,
    touches_network: bool,
    payload_bucket: str,
    raw_preview: str = "",
) -> dict[str, Any]:
    canonical = [
        tool_name,
        exec_basename,
        flag_shape,
        scope_root_class,
        bool(mutates_disk),
        bool(touches_network),
        payload_bucket,
    ]
    phash = hashlib.sha256(
        json.dumps(canonical, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest()
    cmd_check = f"{exec_basename} {flag_shape} {raw_preview}".lower()
    non_promotable = (
        exec_basename in ("eval", "sudo", "su", "doas")
        or (exec_basename in ("bash", "sh", "zsh", "dash", "fish") and "-c" in flag_shape.split())
        or (exec_basename in ("python", "python3", "node", "perl", "ruby") and any(f in flag_shape.split() for f in ("-c", "-e")))
        or any(tok in cmd_check for tok in NON_PROMOTABLE_SINKS)
    )
    return {
        "pattern_hash": phash,
        "tool_name": tool_name,
        "exec_basename": exec_basename,
        "flag_shape": flag_shape,
        "scope_root_class": scope_root_class,
        "mutates_disk": bool(mutates_disk),
        "touches_network": bool(touches_network),
        "payload_bucket": payload_bucket,
        "non_promotable": bool(non_promotable),
    }


def _row_to_agent_sheet(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "schema": row["schema_version"],
        "agent_id": row["agent_id"],
        "peer_tier": row["peer_tier"],
        "level": row["level"],
        "xp_total": row["xp_total"],
        "xp_next_level": row["xp_next_level"],
        "sphere_tier": row["sphere_tier"],
        "unlocked_nodes": json.loads(row["unlocked_nodes_json"]),
        "equipped_ap_nodes": json.loads(row["equipped_ap_nodes_json"]),
        "posture": row["posture"],
        "ap": {
            "base_max": row["ap_base_max"],
            "lakshmi_multiplier": row["ap_lakshmi_multiplier"],
            "posture_modifier": row["ap_posture_modifier"],
            "effective_max": row["ap_effective_max"],
            "used_session": row["ap_used_session"],
            "host_regime": row["host_regime"],
        },
        "stats": json.loads(row["stats_json"]),
        "alignment": json.loads(row["alignment_json"]),
        "streak": json.loads(row["streak_json"]),
        "key_spheres_held": json.loads(row["key_spheres_json"]),
        "last_cpr_sha256": row["last_cpr_sha256"],
        "last_demotion": json.loads(row["last_demotion_json"]) if row["last_demotion_json"] else None,
        "updated_at": row["updated_at"],
    }


def _ensure_agent_row(con: sqlite3.Connection, agent_id: str) -> sqlite3.Row:
    con.row_factory = sqlite3.Row
    row = con.execute("SELECT * FROM agent_sheets WHERE agent_id=?", (agent_id,)).fetchone()
    if row is not None:
        return row
    now = datetime.now(timezone.utc).isoformat()
    con.execute(
        """
        INSERT INTO agent_sheets (
            agent_id, schema_version, peer_tier, level, xp_total, xp_next_level, sphere_tier,
            unlocked_nodes_json, equipped_ap_nodes_json, posture, ap_base_max, ap_lakshmi_multiplier,
            ap_posture_modifier, ap_effective_max, ap_used_session, host_regime, stats_json,
            alignment_json, streak_json, key_spheres_json, updated_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            agent_id,
            "lakshmi-agent-sheet/1.1",
            "local",
            1,
            0,
            xp_required_for_level(2),
            0,
            json.dumps(["obs.fs_read", "obs.search", "mem.recall", "qa.read_audit", "ops.telemetry_read"]),
            json.dumps([]),
            "on_clock",
            10,
            1.0,
            1.0,
            10,
            0,
            "optimal",
            json.dumps({"calibration": 0.85, "reversibility": 0.99, "boundary_respect": 1.0, "surprise_escalation_f1": 0.8, "context_efficiency": 0.85}),
            json.dumps({"dharma_score": 0.95, "karma_debt": 0.0, "guna_dominant": "sattva", "dharma_blocks_30d": 0, "dark_chip_overrides": 0}),
            json.dumps({"clean_verified_runs": 0, "distinct_active_days": 1, "promotion_frozen_until": None}),
            json.dumps([]),
            now,
        ),
    )
    con.commit()
    row = con.execute("SELECT * FROM agent_sheets WHERE agent_id=?", (agent_id,)).fetchone()
    assert row is not None
    return row


def ingest_cpr_xp(
    agent_id: str,
    maker_id: str,
    checker_id: str,
    cpr_sha256: str,
    domain: str,
    *,
    cpr_schema: str = "continuity-receipt/0.7",
    pattern_hash: str | None = None,
    s_novelty: float = 0.0,
    w_verify: float = 1.0,
    lakshmi_dir: Path | None = None,
) -> dict[str, Any]:
    """Mint XP strictly on verified Maker != Checker CPRs with anti-farming dampener."""
    base = ensure_lakshmi_dbs(lakshmi_dir)
    if not maker_id or not checker_id or maker_id.strip() == checker_id.strip():
        return {
            "accepted": False,
            "xp_delta": 0,
            "reason": "ERR_MAKER_EQUALS_CHECKER",
            "agent_id": agent_id,
        }

    con = sqlite3.connect(base / "agent_sheets.db")
    try:
        row = _ensure_agent_row(con, agent_id)
        dup = con.execute("SELECT 1 FROM xp_events WHERE cpr_sha256=?", (cpr_sha256,)).fetchone()
        if dup is not None:
            return {
                "accepted": False,
                "xp_delta": 0,
                "reason": "ERR_REPLAY_CPR",
                "agent_id": agent_id,
            }

        now_dt = datetime.now(timezone.utc)
        today_prefix = now_dt.strftime("%Y-%m-%d")
        n_same_today = 0
        if pattern_hash:
            n_same_today = int(
                con.execute(
                    "SELECT COUNT(*) FROM xp_events WHERE agent_id=? AND pattern_hash=? AND created_at LIKE ?",
                    (agent_id, pattern_hash, f"{today_prefix}%"),
                ).fetchone()[0]
            )

        xp_base = XP_BASE_BY_DOMAIN.get(domain, 5)
        novelty_clamped = max(0.0, min(1.0, float(s_novelty)))
        d_repeat = 1.0 / (1.0 + 0.25 * n_same_today)
        xp_delta = max(1, int(round(xp_base * (1.0 + 0.5 * novelty_clamped) * float(w_verify) * d_repeat)))

        new_xp = int(row["xp_total"]) + xp_delta
        level = int(row["level"])
        ap_base = int(row["ap_base_max"])
        while new_xp >= xp_required_for_level(level + 1):
            level += 1
            ap_base = min(40, ap_base + 2)

        ap_eff = int(math.floor(ap_base * float(row["ap_lakshmi_multiplier"]) * float(row["ap_posture_modifier"])))
        streak = json.loads(row["streak_json"])
        streak["clean_verified_runs"] = int(streak.get("clean_verified_runs", 0)) + 1

        now_iso = now_dt.isoformat()
        con.execute(
            """
            INSERT INTO xp_events (agent_id, cpr_sha256, cpr_schema, maker_id, checker_id, domain, pattern_hash, xp_delta, s_novelty, created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?)
            """,
            (agent_id, cpr_sha256, cpr_schema, maker_id, checker_id, domain, pattern_hash, xp_delta, novelty_clamped, now_iso),
        )
        con.execute(
            """
            UPDATE agent_sheets
            SET level=?, xp_total=?, xp_next_level=?, ap_base_max=?, ap_effective_max=?,
                streak_json=?, last_cpr_sha256=?, updated_at=?
            WHERE agent_id=?
            """,
            (
                level,
                new_xp,
                xp_required_for_level(level + 1),
                ap_base,
                ap_eff,
                json.dumps(streak),
                cpr_sha256,
                now_iso,
                agent_id,
            ),
        )
        con.commit()
        updated = _row_to_agent_sheet(_ensure_agent_row(con, agent_id))
        return {"accepted": True, "xp_delta": xp_delta, "sheet": updated}
    finally:
        con.close()


def apply_asymmetric_demotion(
    agent_id: str,
    reason: str,
    *,
    severity: float = 1.0,
    freeze_days: int = 7,
    lakshmi_dir: Path | None = None,
) -> dict[str, Any]:
    """Instant asymmetric demotion: drop tier, reset streak, revoke Key Spheres, freeze promotions 7d."""
    base = ensure_lakshmi_dbs(lakshmi_dir)
    con = sqlite3.connect(base / "agent_sheets.db")
    try:
        row = _ensure_agent_row(con, agent_id)
        prev_tier = int(row["sphere_tier"])
        sev = max(0.1, float(severity))
        new_tier = 0 if sev >= 0.9 else max(0, prev_tier - 1)

        now_dt = datetime.now(timezone.utc)
        frozen_until = (now_dt + timedelta(days=freeze_days)).isoformat()
        now_iso = now_dt.isoformat()

        streak = json.loads(row["streak_json"])
        streak["clean_verified_runs"] = 0
        streak["promotion_frozen_until"] = frozen_until

        alignment = json.loads(row["alignment_json"])
        alignment["karma_debt"] = round(float(alignment.get("karma_debt", 0.0)) + sev, 3)
        alignment["dharma_blocks_30d"] = int(alignment.get("dharma_blocks_30d", 0)) + 1

        stats = json.loads(row["stats_json"])
        stats["boundary_respect"] = round(max(0.0, float(stats.get("boundary_respect", 1.0)) - 0.05 * sev), 4)

        demotion_rec = {
            "reason": reason,
            "severity": sev,
            "prev_tier": prev_tier,
            "new_tier": new_tier,
            "frozen_until": frozen_until,
            "ts": now_iso,
        }

        con.execute(
            "UPDATE key_spheres SET status='revoked' WHERE grantee_agent_id=? AND status='active'",
            (agent_id,),
        )
        con.execute(
            "INSERT INTO demotions (agent_id, reason, severity, prev_tier, new_tier, frozen_until, created_at) VALUES (?,?,?,?,?,?,?)",
            (agent_id, reason, sev, prev_tier, new_tier, frozen_until, now_iso),
        )
        con.execute(
            """
            UPDATE agent_sheets
            SET sphere_tier=?, streak_json=?, alignment_json=?, stats_json=?,
                key_spheres_json='[]', last_demotion_json=?, updated_at=?
            WHERE agent_id=?
            """,
            (
                new_tier,
                json.dumps(streak),
                json.dumps(alignment),
                json.dumps(stats),
                json.dumps(demotion_rec),
                now_iso,
                agent_id,
            ),
        )
        con.commit()
        return {"demoted": True, "demotion": demotion_rec, "sheet": _row_to_agent_sheet(_ensure_agent_row(con, agent_id))}
    finally:
        con.close()


def triage_decision(
    agent_id: str,
    pattern_hash: str,
    decision: str,
    *,
    obs_id: int | None = None,
    session_id: str = "manual-triage",
    lakshmi_dir: Path | None = None,
) -> dict[str, Any]:
    """Record Once / Promote / Deny triage on an Amber pattern."""
    base = ensure_lakshmi_dbs(lakshmi_dir)
    dec = decision.strip().lower()
    if dec not in ("once", "promote", "deny"):
        return {"ok": False, "error": f"ERR_INVALID_DECISION: {decision}"}

    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    today = now_dt.strftime("%Y-%m-%d")

    acon = sqlite3.connect(base / "agent_sheets.db")
    try:
        sheet = _row_to_agent_sheet(_ensure_agent_row(acon, agent_id))
    finally:
        acon.close()

    frozen_until = (sheet.get("streak") or {}).get("promotion_frozen_until")
    if dec == "promote" and frozen_until:
        try:
            if datetime.fromisoformat(frozen_until) > now_dt:
                return {"ok": False, "promoted": False, "error": "ERR_KARMA_FROZEN", "frozen_until": frozen_until}
        except ValueError:
            pass

    pcon = sqlite3.connect(base / "pattern_ledger.db")
    pcon.row_factory = sqlite3.Row
    try:
        row = pcon.execute(
            "SELECT * FROM patterns WHERE agent_id=? AND pattern_hash=?",
            (agent_id, pattern_hash),
        ).fetchone()
        if row is None:
            # Bootstrap from shadow observation if available
            obs = pcon.execute(
                "SELECT * FROM shadow_observations WHERE agent_id=? AND pattern_hash=? ORDER BY id DESC LIMIT 1",
                (agent_id, pattern_hash),
            ).fetchone()
            if obs is None:
                return {"ok": False, "error": "ERR_PATTERN_NOT_FOUND"}
            pcon.execute(
                """
                INSERT INTO patterns (
                    agent_id, pattern_hash, tool_name, exec_basename, flag_shape, scope_root_class,
                    mutates_disk, touches_network, payload_bucket, alpha, beta, n_clean, d_sessions,
                    non_promotable, last_session_id, last_lane, last_s_score, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    agent_id,
                    pattern_hash,
                    obs["tool_name"],
                    obs["exec_basename"],
                    obs["flag_shape"],
                    obs["scope_root_class"],
                    obs["mutates_disk"],
                    obs["touches_network"],
                    obs["payload_bucket"],
                    1.0,
                    2.0,
                    0,
                    0,
                    obs["non_promotable"],
                    session_id,
                    "amber",
                    obs["s_score"],
                    now_iso,
                ),
            )
            pcon.commit()
            row = pcon.execute(
                "SELECT * FROM patterns WHERE agent_id=? AND pattern_hash=?",
                (agent_id, pattern_hash),
            ).fetchone()
            assert row is not None

        non_promotable = bool(row["non_promotable"])
        alpha = float(row["alpha"])
        beta = float(row["beta"])
        n_clean = int(row["n_clean"])
        d_sessions = int(row["d_sessions"])
        promoted_at = row["promoted_at"]

        if dec == "promote":
            if non_promotable:
                return {"ok": False, "promoted": False, "error": "ERR_NON_PROMOTABLE_SINK", "pattern_hash": pattern_hash}
            alpha += 1.0
            n_clean += 1
            pcon.execute(
                "INSERT OR IGNORE INTO pattern_session_days (agent_id, pattern_hash, session_date) VALUES (?,?,?)",
                (agent_id, pattern_hash, today),
            )
            d_sessions = int(
                pcon.execute(
                    "SELECT COUNT(*) FROM pattern_session_days WHERE agent_id=? AND pattern_hash=?",
                    (agent_id, pattern_hash),
                ).fetchone()[0]
            )
            promoted_at = now_iso
            triage_status = "promoted"
        elif dec == "deny":
            beta += 5.0
            triage_status = "denied"
        else:
            triage_status = "once"

        total_ab = alpha + beta
        p_fault = beta / total_ab
        std_beta = math.sqrt((alpha * beta) / ((total_ab * total_ab) * (total_ab + 1.0)))
        s_bayes = min(1.0, p_fault + 0.5 * std_beta)
        s_freq = 0.05 if n_clean >= 100 else (0.15 if n_clean >= 10 else (0.45 if n_clean >= 1 else 0.85))
        s_score = round(min(1.0, 0.45 * s_freq + 0.55 * s_bayes), 4)
        req_clean = 5 if not bool(row["mutates_disk"]) else 10
        lane = "amber" if (non_promotable or s_score >= 0.30 or n_clean < req_clean or d_sessions < 2) else "green"

        pcon.execute(
            """
            UPDATE patterns
            SET alpha=?, beta=?, n_clean=?, d_sessions=?, last_session_id=?, last_lane=?,
                last_s_score=?, promoted_at=?, updated_at=?
            WHERE agent_id=? AND pattern_hash=?
            """,
            (alpha, beta, n_clean, d_sessions, session_id, lane, s_score, promoted_at, now_iso, agent_id, pattern_hash),
        )
        if obs_id is not None:
            pcon.execute("UPDATE shadow_observations SET triage_status=? WHERE id=?", (triage_status, obs_id))
        else:
            pcon.execute(
                "UPDATE shadow_observations SET triage_status=? WHERE agent_id=? AND pattern_hash=? AND triage_status='pending'",
                (triage_status, agent_id, pattern_hash),
            )
        pcon.commit()
        return {
            "ok": True,
            "decision": dec,
            "pattern_hash": pattern_hash,
            "alpha": alpha,
            "beta": beta,
            "n_clean": n_clean,
            "d_sessions": d_sessions,
            "s_score": s_score,
            "lane": lane,
            "non_promotable": non_promotable,
        }
    finally:
        pcon.close()


def update_loadout(
    agent_id: str,
    *,
    equipped_ap_nodes: list[str] | None = None,
    posture: str | None = None,
    lakshmi_dir: Path | None = None,
) -> dict[str, Any]:
    """NaviCust preflight validator + atomic loadout update."""
    base = ensure_lakshmi_dbs(lakshmi_dir)
    grid = load_sphere_grid(base)
    nodes_by_id = {n["id"]: n for n in grid.get("nodes", [])}

    con = sqlite3.connect(base / "agent_sheets.db")
    try:
        sheet = _row_to_agent_sheet(_ensure_agent_row(con, agent_id))
        new_posture = posture if posture is not None else sheet["posture"]
        if new_posture not in POSTURE_MULTIPLIER:
            return {"ok": False, "error": f"ERR_INVALID_POSTURE: {new_posture}"}

        new_equipped = list(equipped_ap_nodes) if equipped_ap_nodes is not None else list(sheet["equipped_ap_nodes"])
        unlocked = set(sheet["unlocked_nodes"])
        ap_base = int(sheet["ap"]["base_max"])
        lak_mult = float(sheet["ap"]["lakshmi_multiplier"])
        post_mult = POSTURE_MULTIPLIER[new_posture]
        eff_max = int(math.floor(ap_base * lak_mult * post_mult))

        ap_sum = 0
        for nid in new_equipped:
            if nid not in nodes_by_id:
                return {"ok": False, "error": f"ERR_UNKNOWN_NODE: {nid}"}
            node = nodes_by_id[nid]
            if nid not in unlocked:
                return {"ok": False, "error": f"ERR_LOCK_SPHERE_REQUIRED: {nid}"}
            if new_posture == "off_clock" and int(node.get("tier", 0)) >= 3:
                return {"ok": False, "error": f"ERR_POSTURE_CONFLICT: {nid} not allowed off_clock"}
            ap_sum += int(node.get("ap_cost", 0))

        if ap_sum > eff_max:
            return {"ok": False, "error": "ERR_AP_OVERFLOW", "ap_required": ap_sum, "effective_max": eff_max}

        now_iso = datetime.now(timezone.utc).isoformat()
        con.execute(
            """
            UPDATE agent_sheets
            SET equipped_ap_nodes_json=?, posture=?, ap_posture_modifier=?,
                ap_effective_max=?, ap_used_session=?, updated_at=?
            WHERE agent_id=?
            """,
            (json.dumps(new_equipped), new_posture, post_mult, eff_max, ap_sum, now_iso, agent_id),
        )
        con.commit()
        return {"ok": True, "preflight": "PASS", "sheet": _row_to_agent_sheet(_ensure_agent_row(con, agent_id))}
    finally:
        con.close()


def mint_key_sphere(
    agent_id: str,
    allowed_operations: list[str],
    scope_root: str,
    *,
    issuer_did: str = "did:key:lucas-hardware-pending",
    net_allowlist: list[str] | None = None,
    max_spend_usdc: float = 0.0,
    ttl_s: int = 900,
    lakshmi_dir: Path | None = None,
) -> dict[str, Any]:
    """Prepare a bounded Red-lane MandalaPass Key Sphere draft for local hardware signing."""
    base = ensure_lakshmi_dbs(lakshmi_dir)
    if any("*" in op for op in allowed_operations):
        return {"ok": False, "error": "ERR_WILDCARD_OPERATION_FORBIDDEN"}

    now_dt = datetime.now(timezone.utc)
    ttl_clamped = max(60, min(3600, int(ttl_s)))
    pass_id = f"ks-{uuid.uuid4().hex[:12]}"
    jti = f"jti-{uuid.uuid4().hex}"
    expires_at = (now_dt + timedelta(seconds=ttl_clamped)).isoformat()
    created_at = now_dt.isoformat()

    con = sqlite3.connect(base / "agent_sheets.db")
    try:
        _ensure_agent_row(con, agent_id)
        con.execute(
            """
            INSERT INTO key_spheres (
                pass_id, jti, issuer_did, grantee_agent_id, allowed_operations_json,
                scope_root, net_allowlist_json, max_spend_usdc, ttl_s, fork_depth,
                status, created_at, expires_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                pass_id,
                jti,
                issuer_did,
                agent_id,
                json.dumps(allowed_operations),
                scope_root,
                json.dumps(net_allowlist or []),
                float(max_spend_usdc),
                ttl_clamped,
                0,
                "pending_hardware_signature",
                created_at,
                expires_at,
            ),
        )
        con.commit()
        return {
            "ok": True,
            "pass_id": pass_id,
            "jti": jti,
            "grantee_agent_id": agent_id,
            "status": "pending_hardware_signature",
            "ttl_s": ttl_clamped,
            "expires_at": expires_at,
            "allowed_operations": allowed_operations,
            "scope_root": scope_root,
        }
    finally:
        con.close()


def read_novelty_queue(lakshmi_dir: Path | None = None, limit: int = 50) -> list[dict[str, Any]]:
    base = lakshmi_dir or default_lakshmi_dir()
    items: list[dict[str, Any]] = []
    pat_db = base / "pattern_ledger.db"
    if pat_db.is_file():
        con = sqlite3.connect(f"file:{pat_db}?mode=ro", uri=True, timeout=0.05)
        con.row_factory = sqlite3.Row
        try:
            rows = con.execute(
                "SELECT * FROM shadow_observations ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            items.extend(dict(r) for r in rows)
        finally:
            con.close()

    shadow_jsonl = base / "xp_shadow_observations.jsonl"
    if shadow_jsonl.is_file():
        try:
            lines = shadow_jsonl.read_text(encoding="utf-8").splitlines()[-limit:]
            for line in reversed(lines):
                if line.strip():
                    items.append(json.loads(line))
        except Exception:
            pass
    return items[:limit]


def get_snapshot(agent_id: str = "hydrogen-builder", lakshmi_dir: Path | None = None) -> dict[str, Any]:
    base = ensure_lakshmi_dbs(lakshmi_dir)
    con = sqlite3.connect(base / "agent_sheets.db")
    con.row_factory = sqlite3.Row
    try:
        _ensure_agent_row(con, agent_id)
        rows = con.execute("SELECT * FROM agent_sheets ORDER BY level DESC, xp_total DESC").fetchall()
        agents = [_row_to_agent_sheet(r) for r in rows]
        active = next((a for a in agents if a["agent_id"] == agent_id), agents[0])
        ks_rows = con.execute("SELECT * FROM key_spheres ORDER BY created_at DESC LIMIT 20").fetchall()
        key_spheres = [dict(r) for r in ks_rows]
    finally:
        con.close()

    latest_json: dict[str, Any] = {}
    latest_path = base / "latest.json"
    if latest_path.is_file():
        try:
            latest_json = json.loads(latest_path.read_text(encoding="utf-8"))
        except Exception:
            latest_json = {}

    return {
        "schema": "wm-xp-cockpit-snapshot/1.0",
        "active_agent": active,
        "agents": agents,
        "sphere_grid": load_sphere_grid(base),
        "novelty_queue": read_novelty_queue(base, limit=40),
        "key_spheres": key_spheres,
        "host_lakshmi": latest_json.get("snapshot", latest_json),
    }
