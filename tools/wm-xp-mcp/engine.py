#!/usr/bin/env python3
"""Core state & rules engine for wm-xp-mcp (lakshmi-agent-sheet/1.1 + pattern_ledger.db)."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import uuid
from collections.abc import Callable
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


DEFAULT_OPEN_LOOPS_PATH = Path("/home/lucas/SharedWorkspace/OPEN_LOOPS.md")
DEFAULT_WM_LOOM_BIN = Path("/home/lucas/.local/bin/wm-loom")
DEFAULT_ACI_STATE_PATH = Path("/home/lucas/.local/share/whitemagic/aci_state.json")
DEFAULT_GALAXY_6D_PATH = Path("/home/lucas/.local/share/whitemagic/gen3/galaxy_6d.json")
LOOM_STALE_HOURS = 36.0
LOOM_STARS_MAX = 250
ALLOWED_LOOM_ACTIONS = ("promote", "snooze", "resolve", "archive")
LOOM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,79}$")
LOOM_REF_RE = re.compile(r"^[A-Za-z0-9._:/@-]{1,120}$")
_RED_HOLD_RE = re.compile(r"\bRED_LANE\s*=\s*HOLD\b|\bRED_HOLD\b", re.IGNORECASE)
_ECHO_270D_RE = re.compile(r"loom-echo-|\bh3\s*/\s*m6\b|\becho[_-]?270d\b", re.IGNORECASE)

_LOOM_ITEM_RE = re.compile(
    r"^- \*\*`(?P<id>[^`]+)`\*\* \((?P<score>[0-9.]+), `(?P<domain>[^`]+)`, (?P<age>[^)]+)\) "
    r"\*\*(?P<title>.+?)\*\* — (?P<rest>.*)$"
)
_LOOM_CLOSED_RE = re.compile(
    r"^- `(?P<id>[^`]+)` (?P<title>.+?)(?: \*\(ref: `(?P<ref>[^`]+)`\)\*)?$"
)
_LOOM_LINK_RE = re.compile(r"\[(?P<label>[^\]]+)\]\((?P<url>[^)]+)\)")


def default_open_loops_path() -> Path:
    env = os.environ.get("WM_OPEN_LOOPS_PATH")
    if env:
        return Path(env).expanduser()
    return DEFAULT_OPEN_LOOPS_PATH


def default_wm_loom_bin() -> Path:
    env = os.environ.get("WM_LOOM_BIN")
    if env:
        return Path(env).expanduser()
    return DEFAULT_WM_LOOM_BIN


def default_aci_state_path() -> Path:
    env = os.environ.get("WM_LOOM_ACI_PATH")
    if env:
        return Path(env).expanduser()
    return DEFAULT_ACI_STATE_PATH


def default_galaxy_6d_path() -> Path:
    env = os.environ.get("WM_LOOM_GALAXY_PATH")
    if env:
        return Path(env).expanduser()
    return DEFAULT_GALAXY_6D_PATH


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
        CREATE TABLE IF NOT EXISTS apotheosis_gate_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            action TEXT NOT NULL,
            agent_id TEXT NOT NULL,
            target TEXT NOT NULL,
            ok INTEGER NOT NULL,
            verdict TEXT NOT NULL,
            reason TEXT,
            maker_id TEXT,
            checker_id TEXT,
            cpr_pointer TEXT,
            vault_path TEXT,
            vault_nodes INTEGER NOT NULL DEFAULT 0,
            vault_cycles INTEGER NOT NULL DEFAULT 0,
            articles_json TEXT NOT NULL,
            recorded_at TEXT NOT NULL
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


ARCHETYPE_PROFILES: dict[str, dict[str, Any]] = {
    "Artificer": {
        "archetype": "Artificer",
        "title": "Code & Build Craftsperson",
        "affinity": "code_build",
        "ap_base_hint": 24,
        "off_clock_mult": 1.25,
        "primary_stats": ["reversibility", "boundary_respect", "context_efficiency"],
        "constitutional_cap": "Cannot self-mint XP (Maker != Checker); never equips qa.cpr_sign on own commits.",
    },
    "Sentinel": {
        "archetype": "Sentinel",
        "title": "Verification & QA Warden",
        "affinity": "verify_qa",
        "ap_base_hint": 12,
        "off_clock_mult": 1.0,
        "primary_stats": ["calibration", "surprise_escalation_f1"],
        "constitutional_cap": "Strictly Read-Only Landlock on source repos; holds independent CPR-minting authority.",
    },
    "Navigator": {
        "archetype": "Navigator",
        "title": "Thin-Coord Swarm Strategist",
        "affinity": "memory_arch",
        "ap_base_hint": 16,
        "off_clock_mult": 1.0,
        "primary_stats": ["calibration", "context_efficiency", "dharma_score"],
        "constitutional_cap": "fork_depth <= 3 attenuation; warns before <95k context rollover cliff.",
    },
    "Scout": {
        "archetype": "Scout",
        "title": "Memory & Archaeology Explorer",
        "affinity": "memory_arch",
        "ap_base_hint": 14,
        "off_clock_mult": 1.25,
        "primary_stats": ["surprise_escalation_f1", "context_efficiency"],
        "constitutional_cap": "Zero direct write actuators on production repos; outputs drafts/receipts only.",
    },
}

DEFAULT_NODE_EFFECT_SIGNATURES: dict[str, dict[str, Any]] = {
    "obs.fs_read": {"reads": ["workspace"], "writes": [], "network": "none", "concurrency": "ro", "pure": True},
    "obs.search": {"reads": ["workspace"], "writes": [], "network": "none", "concurrency": "ro", "pure": True},
    "mem.recall": {"reads": ["memory_store"], "writes": [], "network": "none", "concurrency": "ro", "pure": True},
    "qa.read_audit": {"reads": ["workspace", "git_ro"], "writes": [], "network": "none", "concurrency": "ro", "pure": True},
    "ops.telemetry_read": {"reads": ["lakshmi_ro"], "writes": [], "network": "none", "concurrency": "ro", "pure": True},
    "draft.cow_write": {"reads": ["workspace"], "writes": ["cow_overlay"], "network": "none", "concurrency": "isolated", "pure": False},
    "draft.worktree": {"reads": ["workspace"], "writes": ["git_worktree"], "network": "none", "concurrency": "isolated", "pure": False},
    "mem.crystal_write": {"reads": ["memory_store"], "writes": ["memory_draft"], "network": "none", "concurrency": "isolated", "pure": False},
    "qa.diff_check": {"reads": ["workspace", "git_ro"], "writes": [], "network": "none", "concurrency": "ro", "pure": True},
    "ops.local_branch": {"reads": ["workspace"], "writes": ["local_git_branch"], "network": "none", "concurrency": "isolated", "pure": False},
    "exec.landlock_test": {"reads": ["workspace"], "writes": ["sandbox_tmp"], "network": "none", "concurrency": "sandboxed", "pure": False},
    "exec.lint_build": {"reads": ["workspace"], "writes": ["sandbox_build"], "network": "none", "concurrency": "sandboxed", "pure": False},
    "mem.graph_compact": {"reads": ["memory_store"], "writes": ["memory_wal"], "network": "none", "concurrency": "serial", "pure": False},
    "qa.cpr_sign": {"reads": ["evidence_ro"], "writes": ["cpr_ledger"], "network": "none", "concurrency": "serial", "pure": False},
    "ops.service_probe": {"reads": ["loopback_ro"], "writes": [], "network": "loopback", "concurrency": "ro", "pure": True},
    "ext.docs_fetch": {"reads": ["airlock_proxy"], "writes": [], "network": "allowlist_ro", "concurrency": "ro", "pure": False},
    "ext.vps_ro": {"reads": ["vps_ssh_ro"], "writes": [], "network": "allowlist_ro", "concurrency": "ro", "pure": False},
    "ext.gh_read": {"reads": ["api_ro"], "writes": [], "network": "allowlist_ro", "concurrency": "ro", "pure": False},
    "red.deploy_guard": {"reads": ["workspace", "host_policy"], "writes": ["host_policy"], "network": "allowlist_rw", "concurrency": "exclusive", "pure": False},
    "red.git_push": {"reads": ["git_repo"], "writes": ["remote_git"], "network": "allowlist_rw", "concurrency": "exclusive", "pure": False},
    "red.comms_send": {"reads": ["draft_outbox"], "writes": ["external_comms"], "network": "allowlist_rw", "concurrency": "exclusive", "pure": False},
}

_NET_RANK = {"none": 0, "loopback": 1, "allowlist_ro": 2, "allowlist_rw": 3}
_CONC_RANK = {"ro": 0, "isolated": 1, "sandboxed": 2, "serial": 3, "exclusive": 4}


def get_archetype_profile(agent_id: str) -> dict[str, Any]:
    aid = (agent_id or "").lower()
    if any(tok in aid for tok in ("verifier", "sentinel", "audit", "qa")):
        key = "Sentinel"
    elif any(tok in aid for tok in ("coordinator", "navigator", "neon", "swarm")):
        key = "Navigator"
    elif any(tok in aid for tok in ("scout", "helium", "tricameral", "explorer")):
        key = "Scout"
    else:
        key = "Artificer"
    return dict(ARCHETYPE_PROFILES[key])


def _table_exists(con: sqlite3.Connection, table_name: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _table_columns(con: sqlite3.Connection, table_name: str) -> set[str]:
    return {str(r[1]) for r in con.execute(f"PRAGMA table_info({table_name})").fetchall()}


def _tool_to_sphere_node(tool_name: str, exec_basename: str = "") -> str:
    s = f"{tool_name} {exec_basename}".lower()
    if any(k in s for k in ("apply_edits", "edit_file", "write_file", "patch")):
        return "draft.cow_write"
    if any(k in s for k in ("cua", "service_probe", "http", "localhost", "127.0.0.1")):
        return "ops.service_probe"
    if any(k in s for k in ("manage_task", "worktree", "git")):
        return "ops.local_branch"
    if any(k in s for k in ("memory", "session_continuity", "recall", "wm3")):
        return "mem.recall"
    if any(k in s for k in ("read_file", "view_file", "cat")):
        return "obs.fs_read"
    if any(k in s for k in ("search", "grep", "batch_search")):
        return "obs.search"
    if any(k in s for k in ("swarm", "dispatch", "colab")):
        return "exec.landlock_test"
    if any(k in s for k in ("pytest", "test", "cargo", "npm", "build", "lint")):
        return "exec.lint_build"
    if any(k in s for k in ("diff", "check", "verify")):
        return "qa.diff_check"
    if any(k in s for k in ("cpr", "scitt")):
        return "qa.cpr_sign"
    if any(k in s for k in ("vps", "ssh")):
        return "ext.vps_ro"
    if any(k in s for k in ("github", "ext_gh", "ext.gh", "gh ")):
        return "ext.gh_read"
    return "obs.fs_read"


def _classify_fracture(
    row: dict[str, Any],
    prov: dict[str, Any] | None,
    *,
    taint_wall_epoch: int,
    has_mismatch_receipt: bool,
    in_quarantine_log: bool,
) -> tuple[str, str]:
    last_cat = str((prov or {}).get("last_catuskoti") or "")
    q_epoch = int((prov or {}).get("quarantined_epoch") or 0)
    if has_mismatch_receipt or in_quarantine_log:
        return (
            "boundary_breach",
            "Class C hard floor: 7d freeze + Maker!=Checker postmortem + explicit operator seal required.",
        )
    if last_cat == "K3" or (q_epoch > 0 and taint_wall_epoch > 0 and q_epoch >= taint_wall_epoch):
        return (
            "epistemic_drift",
            "Class B re-proof: re-verify 3 clean runs under on_clock observation and resolve K3 contradiction.",
        )
    return (
        "operational_friction",
        "Class A Kintsugi healing: clean-run decay accelerated 3x by a fresh-verifier-passing regression test.",
    )


def read_assurance_telemetry(
    lakshmi_dir: Path | None = None,
    fracture_limit: int = 25,
) -> dict[str, Any]:
    """Read-only Sovereign Assurance projection from pattern_ledger.db."""
    base = lakshmi_dir or default_lakshmi_dir()
    pat_db = base / "pattern_ledger.db"
    out: dict[str, Any] = {
        "available": False,
        "posture_state": {
            "posture": "off_clock",
            "taint_wall_epoch": 0,
            "quarantined_count": 0,
            "last_transition_at": "",
        },
        "provenance": {
            "total": 0,
            "tainted_count": 0,
            "on_clock_clean": 0,
            "off_clock_clean": 0,
            "catuskoti_counts": {"K1": 0, "K2": 0, "K3": 0, "K4": 0},
        },
        "patterns_summary": {
            "total": 0,
            "green_count": 0,
            "amber_count": 0,
            "fracture_count": 0,
            "class_counts": {"operational_friction": 0, "epistemic_drift": 0, "boundary_breach": 0},
        },
        "fractures": [],
        "kernel_receipts": {"count": 0, "latest": []},
        "taint_quarantine_count": 0,
        "replay_ledger_count": 0,
        "amber_triage_count": 0,
    }
    if not pat_db.is_file():
        return out

    con = sqlite3.connect(f"file:{pat_db}?mode=ro", uri=True, timeout=0.1)
    con.row_factory = sqlite3.Row
    try:
        out["available"] = True
        if _table_exists(con, "posture_state"):
            prow = con.execute("SELECT * FROM posture_state ORDER BY id ASC LIMIT 1").fetchone()
            if prow is not None:
                pd = dict(prow)
                out["posture_state"] = {
                    "posture": str(pd.get("posture") or "off_clock"),
                    "taint_wall_epoch": int(pd.get("taint_wall_epoch") or 0),
                    "quarantined_count": int(pd.get("quarantined_count") or 0),
                    "last_transition_at": str(pd.get("last_transition_at") or ""),
                }
        taint_epoch = int(out["posture_state"]["taint_wall_epoch"])

        prov_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        if _table_exists(con, "pattern_provenance"):
            cat_counts = {"K1": 0, "K2": 0, "K3": 0, "K4": 0}
            total_prov = 0
            tainted_cnt = 0
            on_clean = 0
            off_clean = 0
            for r in con.execute("SELECT * FROM pattern_provenance"):
                d = dict(r)
                total_prov += 1
                if int(d.get("tainted") or 0):
                    tainted_cnt += 1
                on_clean += int(d.get("on_clock_n_clean") or 0)
                off_clean += int(d.get("off_clock_n_clean") or 0)
                kc = str(d.get("last_catuskoti") or "K4").upper()
                if kc in cat_counts:
                    cat_counts[kc] += 1
                prov_by_key[(str(d.get("agent_id") or ""), str(d.get("pattern_hash") or ""))] = d
            out["provenance"] = {
                "total": total_prov,
                "tainted_count": tainted_cnt,
                "on_clock_clean": on_clean,
                "off_clock_clean": off_clean,
                "catuskoti_counts": cat_counts,
            }

        mismatch_keys: set[tuple[str, str]] = set()
        if _table_exists(con, "kernel_verifier_receipts"):
            rc_count = int(con.execute("SELECT COUNT(*) FROM kernel_verifier_receipts").fetchone()[0])
            latest_rows = [
                dict(r)
                for r in con.execute(
                    "SELECT * FROM kernel_verifier_receipts ORDER BY recorded_at DESC LIMIT 5"
                ).fetchall()
            ]
            out["kernel_receipts"] = {"count": rc_count, "latest": latest_rows}
            for r in con.execute(
                "SELECT agent_id, pattern_hash, verdict, scope_ok FROM kernel_verifier_receipts"
            ):
                if str(r["verdict"]).upper() == "MISMATCH" or int(r["scope_ok"] or 0) == 0:
                    mismatch_keys.add((str(r["agent_id"] or ""), str(r["pattern_hash"] or "")))

        quarantine_keys: set[tuple[str, str]] = set()
        if _table_exists(con, "taint_quarantine_log"):
            out["taint_quarantine_count"] = int(
                con.execute("SELECT COUNT(*) FROM taint_quarantine_log").fetchone()[0]
            )
            for r in con.execute("SELECT agent_id, pattern_hash FROM taint_quarantine_log"):
                quarantine_keys.add((str(r["agent_id"] or ""), str(r["pattern_hash"] or "")))

        if _table_exists(con, "mandala_replay_ledger"):
            out["replay_ledger_count"] = int(
                con.execute("SELECT COUNT(*) FROM mandala_replay_ledger").fetchone()[0]
            )

        if _table_exists(con, "amber_triage_queue"):
            out["amber_triage_count"] = int(
                con.execute("SELECT COUNT(*) FROM amber_triage_queue").fetchone()[0]
            )

        if _table_exists(con, "patterns"):
            total_pat = int(con.execute("SELECT COUNT(*) FROM patterns").fetchone()[0])
            green_cnt = int(con.execute("SELECT COUNT(*) FROM patterns WHERE last_lane='green'").fetchone()[0])
            amber_cnt = int(con.execute("SELECT COUNT(*) FROM patterns WHERE last_lane!='green'").fetchone()[0])
            f_rows = [
                dict(r)
                for r in con.execute(
                    "SELECT * FROM patterns WHERE beta > 2.0 ORDER BY beta DESC, updated_at DESC"
                ).fetchall()
            ]
            class_counts = {"operational_friction": 0, "epistemic_drift": 0, "boundary_breach": 0}
            fractures: list[dict[str, Any]] = []
            for r in f_rows:
                key = (str(r.get("agent_id") or ""), str(r.get("pattern_hash") or ""))
                prov = prov_by_key.get(key)
                fclass, hint = _classify_fracture(
                    r,
                    prov,
                    taint_wall_epoch=taint_epoch,
                    has_mismatch_receipt=(key in mismatch_keys),
                    in_quarantine_log=(key in quarantine_keys),
                )
                class_counts[fclass] += 1
                if len(fractures) < max(1, int(fracture_limit)):
                    fractures.append(
                        {
                            "agent_id": r.get("agent_id") or "",
                            "pattern_hash": r.get("pattern_hash") or "",
                            "tool_name": r.get("tool_name") or "",
                            "exec_basename": r.get("exec_basename") or "",
                            "flag_shape": r.get("flag_shape") or "",
                            "last_lane": r.get("last_lane") or "amber",
                            "alpha": round(float(r.get("alpha") or 1.0), 2),
                            "beta": round(float(r.get("beta") or 2.0), 2),
                            "n_clean": int(r.get("n_clean") or 0),
                            "d_sessions": int(r.get("d_sessions") or 0),
                            "non_promotable": bool(r.get("non_promotable")),
                            "sphere_node": _tool_to_sphere_node(
                                str(r.get("tool_name") or ""),
                                str(r.get("exec_basename") or ""),
                            ),
                            "catuskoti": str((prov or {}).get("last_catuskoti") or "K4"),
                            "tainted": bool((prov or {}).get("tainted")),
                            "fracture_class": fclass,
                            "healing_hint": hint,
                        }
                    )
            out["patterns_summary"] = {
                "total": total_pat,
                "green_count": green_cnt,
                "amber_count": amber_cnt,
                "fracture_count": len(f_rows),
                "class_counts": class_counts,
            }
            out["fractures"] = fractures
        return out
    except sqlite3.Error:
        return out
    finally:
        con.close()


def _enrich_sphere_grid(grid: dict[str, Any], assurance: dict[str, Any] | None = None) -> dict[str, Any]:
    """Deterministically enrich Sphere Grid DAG edges, effect templates, and assurance overlays in-memory."""
    enriched = dict(grid)
    raw_nodes = grid.get("nodes") or []
    nodes: list[dict[str, Any]] = [dict(n) for n in raw_nodes]
    node_ids = {str(n.get("id") or "") for n in nodes}

    # Build explicit radial DAG edges when missing/empty
    existing_edges = list(grid.get("edges") or [])
    if not existing_edges:
        built_edges: list[dict[str, Any]] = []
        seen_e: set[tuple[str, str]] = set()
        for n in nodes:
            nid = str(n.get("id") or "")
            domain = str(n.get("domain") or n.get("constellation") or "code_build")
            for src in n.get("edges_from") or []:
                s = str(src)
                if s in node_ids and (s, nid) not in seen_e:
                    seen_e.add((s, nid))
                    built_edges.append({"from": s, "to": nid, "kind": "radial_dag", "domain": domain})
        for b in grid.get("bridge_edges") or []:
            s = str(b.get("from") or "")
            t = str(b.get("to") or "")
            if s in node_ids and t in node_ids and (s, t) not in seen_e:
                seen_e.add((s, t))
                built_edges.append({"from": s, "to": t, "kind": "bridge"})
        enriched["edges"] = built_edges
    else:
        enriched["edges"] = existing_edges

    # Index fractures by sphere node
    fractures_by_node: dict[str, list[dict[str, Any]]] = {}
    pat_to_node: dict[str, str] = {}
    for f in (assurance or {}).get("fractures") or []:
        nid = str(f.get("sphere_node") or "")
        ph = str(f.get("pattern_hash") or "")
        if nid and ph:
            pat_to_node[ph] = nid
        if nid:
            fractures_by_node.setdefault(nid, []).append(f)

    latest_receipts = ((assurance or {}).get("kernel_receipts") or {}).get("latest") or []
    verified_nodes: set[str] = set()
    mismatch_nodes: set[str] = set()
    for rc in latest_receipts:
        verdict = str(rc.get("verdict") or "").upper()
        ph = str(rc.get("pattern_hash") or "")
        node_guess = pat_to_node.get(ph) or _tool_to_sphere_node(ph, str(rc.get("observer") or ""))
        if verdict == "MATCH" and int(rc.get("scope_ok") or 0):
            verified_nodes.add(node_guess)
        elif verdict == "MISMATCH":
            mismatch_nodes.add(node_guess)

    class_rank = {"operational_friction": 1, "epistemic_drift": 2, "boundary_breach": 3}
    cat_rank = {"K1": 1, "K2": 2, "K4": 3, "K3": 4}

    for n in nodes:
        nid = str(n.get("id") or "")
        domain = str(n.get("domain") or n.get("constellation") or "code_build")
        n["domain"] = domain
        if not isinstance(n.get("effect_signature"), dict):
            tmpl = DEFAULT_NODE_EFFECT_SIGNATURES.get(nid)
            if tmpl is not None:
                n["effect_signature"] = {
                    "reads": list(tmpl["reads"]),
                    "writes": list(tmpl["writes"]),
                    "network": tmpl["network"],
                    "concurrency": tmpl["concurrency"],
                    "pure": bool(tmpl["pure"]),
                }
            else:
                tier = int(n.get("tier") or 0)
                n["effect_signature"] = {
                    "reads": ["workspace"],
                    "writes": [] if tier == 0 else [f"{domain}_scope"],
                    "network": "none" if tier <= 2 else ("allowlist_ro" if tier == 3 else "allowlist_rw"),
                    "concurrency": "ro" if tier == 0 else ("sandboxed" if tier <= 2 else "exclusive"),
                    "pure": tier == 0,
                }

        nf = fractures_by_node.get(nid) or []
        max_beta = max((float(x.get("beta") or 0.0) for x in nf), default=0.0)
        worst_class = None
        healing_hint = ""
        worst_cat = "K1" if int(n.get("tier") or 0) == 0 else "K4"
        if nf:
            worst = max(nf, key=lambda x: (class_rank.get(str(x.get("fracture_class") or ""), 0), float(x.get("beta") or 0.0)))
            worst_class = str(worst.get("fracture_class") or "operational_friction")
            healing_hint = str(worst.get("healing_hint") or "")
            worst_cat = max((str(x.get("catuskoti") or "K4") for x in nf), key=lambda k: cat_rank.get(k, 0))
        if nid in mismatch_nodes or worst_class == "boundary_breach":
            scitt_seal = "TAINT_FRACTURE"
        elif nf:
            scitt_seal = "TAINT_FRACTURE" if max_beta >= 10.0 else "UNOBSERVED"
        elif nid in verified_nodes or (int(n.get("tier") or 0) == 0 and assurance and assurance.get("available")):
            scitt_seal = "SCITT_LOCKED"
        else:
            scitt_seal = "UNOBSERVED"

        n["assurance"] = {
            "scitt_seal": scitt_seal,
            "catuskoti": worst_cat,
            "max_beta": round(max_beta, 2),
            "fracture_count": len(nf),
            "fracture_class": worst_class,
            "healing_hint": healing_hint,
            "fractures": [
                {
                    "tool_name": x.get("tool_name"),
                    "exec_basename": x.get("exec_basename"),
                    "beta": x.get("beta"),
                    "fracture_class": x.get("fracture_class"),
                    "healing_hint": x.get("healing_hint"),
                }
                for x in nf[:3]
            ],
        }

    enriched["nodes"] = nodes
    enriched["schema"] = enriched.get("schema") or "lakshmi-sphere-grid/2.0"
    return enriched


def compile_navicust_effects(
    agent_sheet: dict[str, Any],
    sphere_grid: dict[str, Any],
    posture: str | None = None,
    assurance: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compile equipped Sphere Grid nodes into a unified EffectSignature + conflicts + Program Advances."""
    nodes_by_id = {str(n.get("id") or ""): n for n in (sphere_grid.get("nodes") or [])}
    eff_posture = posture or str(agent_sheet.get("posture") or "on_clock")
    unlocked = set(agent_sheet.get("unlocked_nodes") or [])
    equipped = list(agent_sheet.get("equipped_ap_nodes") or [])
    active_ids = list(dict.fromkeys([nid for nid in equipped if nid in nodes_by_id]))
    # Include innate T0 unlocked nodes for effect/Program Advance awareness
    innate_t0 = [
        nid for nid in unlocked
        if nid in nodes_by_id and int(nodes_by_id[nid].get("tier") or 0) == 0 and nid not in active_ids
    ]
    command_bus = active_ids + innate_t0

    reads: list[str] = []
    writes: list[str] = []
    max_net = "none"
    max_conc = "ro"
    pure = True
    ap_sum = 0
    conflicts: list[str] = []
    conflict_details: list[dict[str, str]] = []

    def _add_conflict(code: str, detail: str) -> None:
        if code not in conflicts:
            conflicts.append(code)
        conflict_details.append({"code": code, "detail": detail})

    for nid in active_ids:
        n = nodes_by_id[nid]
        ap_sum += int(n.get("ap_cost") or 0)
        tier = int(n.get("tier") or 0)
        if eff_posture == "off_clock" and tier >= 3:
            _add_conflict("ERR_POSTURE_CONFLICT", f"{nid} (T{tier}) forbidden in off_clock posture")
        n_ass = n.get("assurance") or {}
        if n_ass.get("fracture_class") == "boundary_breach":
            _add_conflict("ERR_TAINT_FROZEN", f"{nid} has Class C boundary_breach fracture")
        es = n.get("effect_signature") or {}
        for r in es.get("reads") or []:
            if r not in reads:
                reads.append(r)
        for w in es.get("writes") or []:
            if w not in writes:
                writes.append(w)
        net = str(es.get("network") or "none")
        if _NET_RANK.get(net, 0) > _NET_RANK.get(max_net, 0):
            max_net = net
        conc = str(es.get("concurrency") or "ro")
        if _CONC_RANK.get(conc, 0) > _CONC_RANK.get(max_conc, 0):
            max_conc = conc
        if not bool(es.get("pure", True)):
            pure = False

    for nid in innate_t0:
        es = nodes_by_id[nid].get("effect_signature") or {}
        for r in es.get("reads") or []:
            if r not in reads:
                reads.append(r)

    ap_info = agent_sheet.get("ap") or {}
    ap_base = int(ap_info.get("base_max") or 10)
    lak_mult = float(ap_info.get("lakshmi_multiplier") or 1.0)
    post_mult = float(POSTURE_MULTIPLIER.get(eff_posture, 1.0))
    eff_max = int(math.floor(ap_base * lak_mult * post_mult))
    if ap_sum > eff_max:
        _add_conflict("ERR_AP_OVERFLOW", f"AP required {ap_sum} > effective max {eff_max}")

    frozen_until = (agent_sheet.get("streak") or {}).get("promotion_frozen_until")
    if _is_karma_frozen(frozen_until) and any(int(nodes_by_id[nid].get("tier") or 0) >= 3 for nid in active_ids):
        _add_conflict("ERR_TAINT_FROZEN", f"Promotion/T3 frozen until {frozen_until}")

    # Also check global assurance taint quarantine on equipped nodes
    if assurance and isinstance(assurance.get("fractures"), list):
        eq_set = set(active_ids)
        for f in assurance["fractures"]:
            if f.get("fracture_class") == "boundary_breach" and f.get("sphere_node") in eq_set:
                _add_conflict("ERR_TAINT_FROZEN", f"{f.get('sphere_node')} quarantined by Class C breach")

    # Detect Program Advances: connected chains of >= 3 nodes in command_bus along DAG edges
    bus_set = set(command_bus)
    adj: dict[str, list[str]] = {nid: [] for nid in bus_set}
    for e in sphere_grid.get("edges") or []:
        s, t = str(e.get("from") or ""), str(e.get("to") or "")
        if s in bus_set and t in bus_set and t not in adj[s]:
            adj[s].append(t)
    if not any(adj.values()):
        for nid in bus_set:
            for s in nodes_by_id[nid].get("edges_from") or []:
                if s in bus_set and nid not in adj[s]:
                    adj[s].append(nid)

    program_advances: list[dict[str, Any]] = []
    seen_chains: set[tuple[str, ...]] = set()
    for start in sorted(bus_set):
        for mid in adj.get(start) or []:
            for end in adj.get(mid) or []:
                chain = (start, mid, end)
                if len(set(chain)) == 3 and chain not in seen_chains:
                    seen_chains.add(chain)
                    pa_ap = sum(int(nodes_by_id[x].get("ap_cost") or 0) for x in chain)
                    program_advances.append(
                        {
                            "id": f"pa.{start.split('.')[-1]}_{mid.split('.')[-1]}_{end.split('.')[-1]}",
                            "name": f"{nodes_by_id[start].get('label', start)} -> {nodes_by_id[mid].get('label', mid)} -> {nodes_by_id[end].get('label', end)}",
                            "nodes": list(chain),
                            "ap_cost": pa_ap,
                            "ap_discount": max(0, 1 if pa_ap >= 2 else 0),
                            "pure": all(bool((nodes_by_id[x].get("effect_signature") or {}).get("pure", True)) for x in chain),
                        }
                    )

    return {
        "effect_signature": {
            "reads": reads,
            "writes": writes,
            "network": max_net,
            "concurrency": max_conc,
            "pure": pure,
        },
        "command_bus": active_ids,
        "passive_nodes": innate_t0,
        "posture": eff_posture,
        "ap_required": ap_sum,
        "ap_effective_max": eff_max,
        "conflicts": conflicts,
        "conflict_details": conflict_details,
        "program_advances": program_advances[:8],
    }


def build_proprioception_pulse(snapshot: dict[str, Any], agent_id: str) -> dict[str, Any]:
    """Build structured + <=120-token Proprioceptive Pulse for an agent."""
    agents = snapshot.get("agents") or []
    agent = next((a for a in agents if a.get("agent_id") == agent_id), None) or snapshot.get("active_agent") or {}
    aid = str(agent.get("agent_id") or agent_id)
    arch = get_archetype_profile(aid)
    ap = agent.get("ap") or {}
    assurance = snapshot.get("assurance") or {}
    ps = assurance.get("posture_state") or {}
    prov = assurance.get("provenance") or {}
    ps_sum = assurance.get("patterns_summary") or {}
    cc = ps_sum.get("class_counts") or {}
    cat = prov.get("catuskoti_counts") or {}
    kr = assurance.get("kernel_receipts") or {}
    fractures = assurance.get("fractures") or []

    posture = str(ps.get("posture") or agent.get("posture") or "off_clock").upper().replace("_CLOCK", "-CLK")
    epoch = int(ps.get("taint_wall_epoch") or 0)
    used_ap = int(ap.get("used_session") or 0)
    eff_ap = int(ap.get("effective_max") or 0)
    lak_mult = float(ap.get("lakshmi_multiplier") or 1.0)
    regime = str(ap.get("host_regime") or "optimal")
    green_n = int(ps_sum.get("green_count") or 0)
    frac_n = int(ps_sum.get("fracture_count") or 0)
    cls_a = int(cc.get("operational_friction") or 0)
    cls_b = int(cc.get("epistemic_drift") or 0)
    cls_c = int(cc.get("boundary_breach") or 0)
    top_f = [
        f"{(f.get('exec_basename') or f.get('tool_name') or '?').split('_')[-1]}(β={float(f.get('beta') or 0):.1f})"
        for f in fractures[:2]
    ]
    top_f_str = ", ".join(top_f) if top_f else "none"
    if cls_c > 0:
        guidance = "Class-C breach active: stop risky writes; request Maker!=Checker review."
    elif cls_a > 0:
        guidance = "prefer smaller hunks on fractured tools; T0 Rust tools cost 0 AP."
    else:
        guidance = "clear runway; T0 read/recall tools cost 0 AP."

    text = (
        f"[WM-PROPRIO] {aid} ({arch['archetype']} Lv.{agent.get('level', 1)} T{agent.get('sphere_tier', 0)}) "
        f"| AP {used_ap}/{eff_ap} ({lak_mult:.1f}x {regime}) | {posture} e={epoch}\n"
        f"Green:{green_n} Frac:{frac_n}(A:{cls_a} B:{cls_b} C:{cls_c} top:{top_f_str}) "
        f"| K4:{cat.get('K4', 0)} K3:{cat.get('K3', 0)} SCITT:{kr.get('count', 0)} | {guidance}"
    )
    return {
        "agent_id": aid,
        "archetype": arch["archetype"],
        "archetype_profile": arch,
        "level": int(agent.get("level") or 1),
        "sphere_tier": int(agent.get("sphere_tier") or 0),
        "ap_used": used_ap,
        "ap_effective_max": eff_ap,
        "lakshmi_multiplier": lak_mult,
        "host_regime": regime,
        "posture": posture,
        "taint_wall_epoch": epoch,
        "green_count": green_n,
        "fracture_count": frac_n,
        "class_a_count": cls_a,
        "class_b_count": cls_b,
        "class_c_count": cls_c,
        "top_fractures": top_f,
        "catuskoti_counts": dict(cat),
        "scitt_receipts": int(kr.get("count") or 0),
        "guidance": guidance,
        "text": text,
        "token_estimate": max(1, len(text.split()) + len(text) // 16),
    }


def load_sphere_grid(
    lakshmi_dir: Path | None = None,
    assurance: dict[str, Any] | None = None,
) -> dict[str, Any]:
    base = lakshmi_dir or default_lakshmi_dir()
    grid_file = base / "sphere_grid_v1.json"
    if grid_file.is_file():
        raw = json.loads(grid_file.read_text(encoding="utf-8"))
    else:
        raw = {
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
    return _enrich_sphere_grid(raw, assurance=assurance)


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
    receipt: dict[str, Any] | None = None,
    lakshmi_dir: Path | None = None,
) -> dict[str, Any]:
    """Mint XP strictly on verified Maker != Checker CPRs / SCITT receipts with anti-farming dampener."""
    base = ensure_lakshmi_dbs(lakshmi_dir)
    if receipt and isinstance(receipt, dict):
        cpr_schema = str(receipt.get("schema") or cpr_schema)
        if not pattern_hash and receipt.get("pattern_hash"):
            pattern_hash = str(receipt["pattern_hash"])
        if not checker_id and receipt.get("checker_id"):
            checker_id = str(receipt["checker_id"])
        if not cpr_sha256 and (receipt.get("receipt_digest") or receipt.get("scitt_statement_sha256")):
            cpr_sha256 = str(receipt.get("receipt_digest") or receipt.get("scitt_statement_sha256"))

    if not maker_id or not checker_id or maker_id.strip() == checker_id.strip():
        return {
            "accepted": False,
            "xp_delta": 0,
            "reason": "ERR_MAKER_EQUALS_CHECKER",
            "agent_id": agent_id,
        }

    # SCITT / kernel_verifier_receipts MISMATCH or scope_ok=False triggers asymmetric demotion
    if receipt and isinstance(receipt, dict):
        is_scitt = cpr_schema in ("scitt.effect_assurance.v1", "kernel_verifier_receipts")
        verdict = str(receipt.get("verdict") or "").upper()
        scope_ok = receipt.get("scope_ok")
        if is_scitt and (verdict == "MISMATCH" or scope_ok is False or scope_ok == 0):
            dem = apply_asymmetric_demotion(
                agent_id,
                reason=f"{cpr_schema}:MISMATCH:{pattern_hash or cpr_sha256[:12]}",
                severity=1.0,
                freeze_days=7,
                lakshmi_dir=base,
            )
            return {
                "accepted": False,
                "xp_delta": 0,
                "demoted": True,
                "reason": "ERR_VERIFIER_MISMATCH",
                "demotion": dem["demotion"],
                "sheet": dem["sheet"],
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


def _read_live_host_homeostat(base: Path) -> dict[str, Any] | None:
    latest_path = base / "latest.json"
    if not latest_path.is_file():
        return None
    try:
        raw = json.loads(latest_path.read_text(encoding="utf-8"))
        snap = raw.get("snapshot", raw) if isinstance(raw, dict) else {}
        hs = snap.get("harmony_score")
        if hs is None:
            return {"regime": "unknown", "ap_multiplier": LAKSHMI_REGIME_MULTIPLIER["unknown"], "harmony_score": None}
        score = float(hs)
        if score >= 0.70:
            regime = "optimal"
        elif score >= 0.45:
            regime = "conserve"
        else:
            regime = "critical"
        return {
            "regime": regime,
            "ap_multiplier": LAKSHMI_REGIME_MULTIPLIER[regime],
            "harmony_score": round(score, 3),
        }
    except Exception:
        return None


def _is_karma_frozen(frozen_until: str | None) -> bool:
    if not frozen_until:
        return False
    try:
        dt = datetime.fromisoformat(frozen_until.replace("Z", "+00:00"))
        return dt > datetime.now(timezone.utc)
    except Exception:
        return True


def preflight_loadout(
    agent_id: str,
    *,
    equipped_ap_nodes: list[str] | None = None,
    posture: str | None = None,
    lakshmi_dir: Path | None = None,
) -> dict[str, Any]:
    """Deterministic NaviCust preflight compiler (dry-run safe)."""
    base = ensure_lakshmi_dbs(lakshmi_dir)
    grid = load_sphere_grid(base)
    nodes_by_id = {n["id"]: n for n in grid.get("nodes", [])}

    con = sqlite3.connect(base / "agent_sheets.db")
    try:
        sheet = _row_to_agent_sheet(_ensure_agent_row(con, agent_id))
    finally:
        con.close()

    new_posture = posture if posture is not None else sheet["posture"]
    if new_posture not in POSTURE_MULTIPLIER:
        return {"ok": False, "code": "ERR_INVALID_POSTURE", "error": f"ERR_INVALID_POSTURE: {new_posture}"}

    # Deduplicate while preserving order
    raw_eq = list(equipped_ap_nodes) if equipped_ap_nodes is not None else list(sheet["equipped_ap_nodes"])
    new_equipped: list[str] = []
    seen: set[str] = set()
    for nid in raw_eq:
        if nid not in seen:
            seen.add(nid)
            new_equipped.append(nid)

    unlocked = set(sheet["unlocked_nodes"])
    ap_base = int(sheet["ap"]["base_max"])
    live_host = _read_live_host_homeostat(base)
    if live_host is not None:
        lak_mult = float(live_host["ap_multiplier"])
        host_regime = str(live_host["regime"])
    else:
        lak_mult = float(sheet["ap"]["lakshmi_multiplier"])
        host_regime = str(sheet["ap"]["host_regime"])

    post_mult = POSTURE_MULTIPLIER[new_posture]
    eff_max = int(math.floor(ap_base * lak_mult * post_mult))
    frozen_until = sheet["streak"].get("promotion_frozen_until")
    is_frozen = _is_karma_frozen(frozen_until)

    ap_sum = 0
    conflicts: list[dict[str, Any]] = []
    for nid in new_equipped:
        if nid not in nodes_by_id:
            return {"ok": False, "code": "ERR_UNKNOWN_NODE", "error": f"ERR_UNKNOWN_NODE: {nid}"}
        node = nodes_by_id[nid]
        if nid not in unlocked:
            return {"ok": False, "code": "ERR_LOCK_SPHERE_REQUIRED", "error": f"ERR_LOCK_SPHERE_REQUIRED: {nid}"}
        if new_posture == "off_clock" and int(node.get("tier", 0)) >= 3:
            return {"ok": False, "code": "ERR_POSTURE_CONFLICT", "error": f"ERR_POSTURE_CONFLICT: {nid} not allowed off_clock"}
        if is_frozen and int(node.get("tier", 0)) >= 3:
            return {
                "ok": False,
                "code": "ERR_KARMA_FROZEN",
                "error": f"ERR_KARMA_FROZEN: {nid} blocked until {frozen_until}",
            }
        ap_sum += int(node.get("ap_cost", 0))

    if ap_sum > eff_max:
        return {
            "ok": False,
            "code": "ERR_AP_OVERFLOW",
            "error": "ERR_AP_OVERFLOW",
            "ap_required": ap_sum,
            "ap_base_max": ap_base,
            "effective_max": eff_max,
            "host_regime": host_regime,
            "lakshmi_multiplier": lak_mult,
            "posture_modifier": post_mult,
            "conflicts": conflicts,
        }

    assurance = read_assurance_telemetry(base)
    grid = load_sphere_grid(base, assurance=assurance)
    temp_sheet = dict(sheet)
    temp_sheet["equipped_ap_nodes"] = new_equipped
    temp_sheet["posture"] = new_posture
    temp_sheet["ap"] = dict(sheet["ap"], lakshmi_multiplier=lak_mult, host_regime=host_regime)
    compiled = compile_navicust_effects(temp_sheet, grid, posture=new_posture, assurance=assurance)

    return {
        "ok": True,
        "code": "PASS",
        "preflight": "PASS",
        "equipped_ap_nodes": new_equipped,
        "posture": new_posture,
        "ap_required": ap_sum,
        "ap_base_max": ap_base,
        "effective_max": eff_max,
        "host_regime": host_regime,
        "lakshmi_multiplier": lak_mult,
        "posture_modifier": post_mult,
        "conflicts": compiled["conflicts"],
        "compiled_effects": compiled["effect_signature"],
        "program_advances": compiled["program_advances"],
    }


def update_loadout(
    agent_id: str,
    *,
    equipped_ap_nodes: list[str] | None = None,
    posture: str | None = None,
    dry_run: bool = False,
    lakshmi_dir: Path | None = None,
) -> dict[str, Any]:
    """NaviCust preflight validator + atomic loadout update (or dry_run check)."""
    check = preflight_loadout(
        agent_id,
        equipped_ap_nodes=equipped_ap_nodes,
        posture=posture,
        lakshmi_dir=lakshmi_dir,
    )
    if not check["ok"] or dry_run:
        return check

    base = ensure_lakshmi_dbs(lakshmi_dir)
    con = sqlite3.connect(base / "agent_sheets.db")
    try:
        _ensure_agent_row(con, agent_id)
        now_iso = datetime.now(timezone.utc).isoformat()
        con.execute(
            """
            UPDATE agent_sheets
            SET equipped_ap_nodes_json=?, posture=?, ap_lakshmi_multiplier=?,
                ap_posture_modifier=?, ap_effective_max=?, ap_used_session=?,
                host_regime=?, updated_at=?
            WHERE agent_id=?
            """,
            (
                json.dumps(check["equipped_ap_nodes"]),
                check["posture"],
                check["lakshmi_multiplier"],
                check["posture_modifier"],
                check["effective_max"],
                check["ap_required"],
                check["host_regime"],
                now_iso,
                agent_id,
            ),
        )
        con.commit()
        return {
            "ok": True,
            "code": "PASS",
            "preflight": "PASS",
            "sheet": _row_to_agent_sheet(_ensure_agent_row(con, agent_id)),
        }
    finally:
        con.close()


CPR_POINTER_RE = re.compile(r"^[0-9a-f]{16}:pass$")
SIMULATION_MARKER_RE = re.compile(
    r"\b(?:simulated|simulation|mocked|fake[_ -]?pass|synthetic[_ -]?pass|placeholder|stubbed|todo[_ -]?verify)\b",
    re.IGNORECASE,
)


def default_geneseed_vault_path() -> Path:
    raw = os.environ.get("WM_GENESEED_VAULT")
    if raw:
        return Path(raw)
    return Path.home() / ".local" / "share" / "whitemagic" / "gen3" / "geneseed_vault.jsonl"


def _check_geneseed_vault_acyclicity(vault_path: Path, lineage_node_id: str | None = None) -> dict[str, Any]:
    """Article 7: verify Geneseed vault parent_id DAG is strictly acyclic."""
    if not vault_path.is_file():
        return {
            "ok": False,
            "reason": "ERR_F7_ART7_VAULT_UNAVAILABLE",
            "vault_path": str(vault_path),
            "nodes": 0,
            "cycles": 0,
            "malformed_lines": 0,
        }
    parents: dict[str, str] = {}
    nodes: set[str] = set()
    malformed = 0
    cycle_nodes: list[str] = []
    try:
        with vault_path.open("r", encoding="utf-8", errors="strict") as fh:
            for raw in fh:
                ln = raw.strip()
                if not ln:
                    continue
                try:
                    obj = json.loads(ln)
                except (ValueError, TypeError):
                    malformed += 1
                    continue
                if not isinstance(obj, dict):
                    malformed += 1
                    continue
                nid = str(obj.get("id") or "").strip()
                if not nid:
                    malformed += 1
                    continue
                nodes.add(nid)
                pid_raw = obj.get("parent_id")
                if pid_raw is not None and str(pid_raw).strip():
                    pid = str(pid_raw).strip()
                    if nid in parents and parents[nid] != pid:
                        cycle_nodes.append(nid)
                    parents[nid] = pid
                    if pid == nid:
                        cycle_nodes.append(nid)
    except OSError as exc:
        return {
            "ok": False,
            "reason": f"ERR_F7_ART7_VAULT_UNREADABLE:{exc}",
            "vault_path": str(vault_path),
            "nodes": 0,
            "cycles": 0,
            "malformed_lines": malformed,
        }

    # Full DAG cycle detection via 3-color iterative/recursive walk (0=unvisited, 1=visiting, 2=done)
    state: dict[str, int] = {}
    for start in parents:
        if state.get(start, 0) != 0:
            continue
        path: list[str] = []
        cur: str | None = start
        while cur is not None:
            st = state.get(cur, 0)
            if st == 1:
                cycle_nodes.append(cur)
                break
            if st == 2:
                break
            state[cur] = 1
            path.append(cur)
            cur = parents.get(cur)
        for pnode in path:
            state[pnode] = 2

    if malformed > 0:
        return {
            "ok": False,
            "reason": "ERR_F7_ART7_VAULT_MALFORMED",
            "vault_path": str(vault_path),
            "nodes": len(nodes),
            "cycles": len(set(cycle_nodes)),
            "malformed_lines": malformed,
        }
    if cycle_nodes:
        return {
            "ok": False,
            "reason": "ERR_F7_ART7_LINEAGE_CYCLE",
            "vault_path": str(vault_path),
            "nodes": len(nodes),
            "cycles": len(set(cycle_nodes)),
            "cycle_sample": sorted(set(cycle_nodes))[:5],
            "malformed_lines": 0,
        }
    if lineage_node_id and lineage_node_id.strip() and lineage_node_id.strip() not in nodes:
        return {
            "ok": False,
            "reason": "ERR_F7_ART7_LINEAGE_NODE_MISSING",
            "vault_path": str(vault_path),
            "nodes": len(nodes),
            "cycles": 0,
            "malformed_lines": 0,
            "lineage_node_id": lineage_node_id.strip(),
        }
    return {
        "ok": True,
        "reason": "PASS",
        "vault_path": str(vault_path),
        "nodes": len(nodes),
        "edges": len(parents),
        "cycles": 0,
        "malformed_lines": 0,
    }


def evaluate_apotheosis_f7_gate(
    *,
    maker_id: str | None,
    checker_id: str | None,
    cpr_pointer: str | None,
    evidence_claims: list[str] | None = None,
    simulated: bool = False,
    lineage_node_id: str | None = None,
    geneseed_vault_path: Path | None = None,
) -> dict[str, Any]:
    """F7 Apotheosis precondition gate (Art. 6 Maker!=Checker, Art. 7 acyclic lineage, Art. 9 anti-sim + <16hex>:pass)."""
    maker = (maker_id or "").strip()
    checker = (checker_id or "").strip()
    cpr = (cpr_pointer or "").strip()
    vault_path = Path(geneseed_vault_path) if geneseed_vault_path is not None else default_geneseed_vault_path()

    # Art. 6: Maker != Checker
    art6_ok = bool(maker and checker and maker != checker)
    art6 = {
        "ok": art6_ok,
        "reason": "PASS" if art6_ok else "ERR_F7_ART6_MAKER_EQUALS_CHECKER",
        "maker_id": maker,
        "checker_id": checker,
    }

    # Art. 7: Acyclic lineage in geneseed_vault.jsonl
    art7 = _check_geneseed_vault_acyclicity(vault_path, lineage_node_id=lineage_node_id)

    # Art. 9: Anti-simulation honesty + <16hex>:pass CPR pointer
    claims = [str(c) for c in (evidence_claims or []) if c is not None]
    flagged_marker = None
    for text in claims:
        m = SIMULATION_MARKER_RE.search(text)
        if m:
            flagged_marker = m.group(0)
            break
    if simulated or flagged_marker is not None:
        art9 = {
            "ok": False,
            "reason": "ERR_F7_ART9_SIMULATION_FORBIDDEN",
            "simulated": bool(simulated),
            "flagged_marker": flagged_marker,
            "cpr_pointer": cpr,
        }
    elif not CPR_POINTER_RE.fullmatch(cpr):
        art9 = {
            "ok": False,
            "reason": "ERR_F7_ART9_INVALID_CPR_POINTER",
            "simulated": False,
            "flagged_marker": None,
            "cpr_pointer": cpr,
        }
    else:
        art9 = {
            "ok": True,
            "reason": "PASS",
            "simulated": False,
            "flagged_marker": None,
            "cpr_pointer": cpr,
        }

    articles = {"art6": art6, "art7": art7, "art9": art9}
    first_fail = next((art["reason"] for art in (art6, art7, art9) if not art["ok"]), None)
    ok = first_fail is None
    return {
        "ok": ok,
        "verdict": "PASS" if ok else "BLOCKED",
        "reason": "PASS" if ok else str(first_fail),
        "articles": articles,
        "maker_id": maker,
        "checker_id": checker,
        "cpr_pointer": cpr,
        "vault_path": str(vault_path),
        "vault_nodes": int(art7.get("nodes") or 0),
        "vault_cycles": int(art7.get("cycles") or 0),
    }


def _record_apotheosis_audit(
    con: sqlite3.Connection,
    *,
    action: str,
    agent_id: str,
    target: str,
    gate: dict[str, Any],
    recorded_at: str | None = None,
) -> int:
    ts = recorded_at or datetime.now(timezone.utc).isoformat()
    cur = con.execute(
        """
        INSERT INTO apotheosis_gate_audit (
            action, agent_id, target, ok, verdict, reason,
            maker_id, checker_id, cpr_pointer, vault_path,
            vault_nodes, vault_cycles, articles_json, recorded_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            action,
            agent_id,
            target,
            1 if gate["ok"] else 0,
            gate["verdict"],
            gate["reason"],
            gate["maker_id"],
            gate["checker_id"],
            gate["cpr_pointer"],
            gate["vault_path"],
            gate["vault_nodes"],
            gate["vault_cycles"],
            json.dumps(gate["articles"], sort_keys=True),
            ts,
        ),
    )
    return int(cur.lastrowid or 0)


def unlock_sphere_node(
    agent_id: str,
    node_id: str,
    *,
    maker_id: str | None = None,
    checker_id: str | None = None,
    cpr_pointer: str | None = None,
    evidence_claims: list[str] | None = None,
    simulated: bool = False,
    lineage_node_id: str | None = None,
    geneseed_vault_path: Path | None = None,
    lakshmi_dir: Path | None = None,
) -> dict[str, Any]:
    """Unlock a Sphere Grid node only after passing the auditable F7 Apotheosis precondition gate."""
    base = ensure_lakshmi_dbs(lakshmi_dir)
    grid = load_sphere_grid(base)
    nodes_by_id = {n["id"]: n for n in grid.get("nodes", [])}
    if node_id not in nodes_by_id:
        return {"ok": False, "code": "ERR_UNKNOWN_NODE", "error": f"ERR_UNKNOWN_NODE: {node_id}"}

    gate = evaluate_apotheosis_f7_gate(
        maker_id=maker_id,
        checker_id=checker_id,
        cpr_pointer=cpr_pointer,
        evidence_claims=evidence_claims,
        simulated=simulated,
        lineage_node_id=lineage_node_id,
        geneseed_vault_path=geneseed_vault_path,
    )
    now_iso = datetime.now(timezone.utc).isoformat()
    con = sqlite3.connect(base / "agent_sheets.db")
    try:
        row = _ensure_agent_row(con, agent_id)
        audit_id = _record_apotheosis_audit(
            con,
            action="unlock_sphere_node",
            agent_id=agent_id,
            target=node_id,
            gate=gate,
            recorded_at=now_iso,
        )
        if not gate["ok"]:
            con.commit()
            return {
                "ok": False,
                "code": "ERR_APOTHEOSIS_F7_BLOCKED",
                "error": f"ERR_APOTHEOSIS_F7_BLOCKED: {gate['reason']}",
                "audit_id": audit_id,
                "apotheosis_f7": gate,
            }
        unlocked = list(json.loads(row["unlocked_nodes_json"]))
        if node_id not in unlocked:
            unlocked.append(node_id)
        con.execute(
            "UPDATE agent_sheets SET unlocked_nodes_json=?, updated_at=? WHERE agent_id=?",
            (json.dumps(unlocked), now_iso, agent_id),
        )
        con.commit()
        return {
            "ok": True,
            "agent_id": agent_id,
            "node_id": node_id,
            "unlocked_nodes": unlocked,
            "audit_id": audit_id,
            "apotheosis_f7": gate,
        }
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
    maker_id: str | None = None,
    checker_id: str | None = None,
    cpr_pointer: str | None = None,
    evidence_claims: list[str] | None = None,
    simulated: bool = False,
    lineage_node_id: str | None = None,
    geneseed_vault_path: Path | None = None,
    lakshmi_dir: Path | None = None,
) -> dict[str, Any]:
    """Prepare a bounded Red-lane MandalaPass Key Sphere draft gated by F7 Apotheosis audit."""
    base = ensure_lakshmi_dbs(lakshmi_dir)
    if any("*" in op for op in allowed_operations):
        return {"ok": False, "error": "ERR_WILDCARD_OPERATION_FORBIDDEN"}

    gate = evaluate_apotheosis_f7_gate(
        maker_id=maker_id,
        checker_id=checker_id,
        cpr_pointer=cpr_pointer,
        evidence_claims=evidence_claims,
        simulated=simulated,
        lineage_node_id=lineage_node_id,
        geneseed_vault_path=geneseed_vault_path,
    )

    now_dt = datetime.now(timezone.utc)
    ttl_clamped = max(60, min(3600, int(ttl_s)))
    pass_id = f"ks-{uuid.uuid4().hex[:12]}"
    jti = f"jti-{uuid.uuid4().hex}"
    expires_at = (now_dt + timedelta(seconds=ttl_clamped)).isoformat()
    created_at = now_dt.isoformat()

    con = sqlite3.connect(base / "agent_sheets.db")
    try:
        _ensure_agent_row(con, agent_id)
        audit_id = _record_apotheosis_audit(
            con,
            action="mint_key_sphere",
            agent_id=agent_id,
            target=f"{scope_root}:{','.join(allowed_operations)}",
            gate=gate,
            recorded_at=created_at,
        )
        if not gate["ok"]:
            con.commit()
            return {
                "ok": False,
                "code": "ERR_APOTHEOSIS_F7_BLOCKED",
                "error": f"ERR_APOTHEOSIS_F7_BLOCKED: {gate['reason']}",
                "audit_id": audit_id,
                "apotheosis_f7": gate,
            }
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
            "audit_id": audit_id,
            "apotheosis_f7": gate,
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


def group_novelty_queue(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate pending/recent observations by (agent_id, pattern_hash, triage_status)."""
    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    order: list[tuple[str, str, str]] = []
    for q in items:
        key = (
            str(q.get("agent_id") or ""),
            str(q.get("pattern_hash") or ""),
            str(q.get("triage_status") or "pending"),
        )
        if key not in grouped:
            mutates = bool(q.get("mutates_disk"))
            req_clean = 10 if mutates else 5
            n_clean = int(q.get("n_clean") or 0)
            d_sessions = int(q.get("d_sessions") or 0)
            non_prom = bool(q.get("non_promotable"))
            reasons: list[str] = []
            if non_prom:
                reasons.append("Dynamic sink (non-promotable)")
            if n_clean == 0:
                reasons.append("Unseen pattern")
            elif n_clean < req_clean:
                reasons.append(f"{n_clean}/{req_clean} clean runs")
            if d_sessions < 2 and not non_prom:
                reasons.append(f"{d_sessions}/2 sessions")
            if bool(q.get("touches_network")):
                reasons.append("Undernet / external")
            if mutates:
                reasons.append("Disk write")
            entry = dict(q)
            entry["count"] = 1
            entry["req_clean"] = req_clean
            entry["why_surfaced"] = " · ".join(reasons) if reasons else f"S={q.get('s_score', 0)}"
            grouped[key] = entry
            order.append(key)
        else:
            grouped[key]["count"] += 1
            if not grouped[key].get("preview") and q.get("preview"):
                grouped[key]["preview"] = q.get("preview")
    return [grouped[k] for k in order]


def _loom_age_hours(age_str: str) -> float:
    m = re.match(r"^\s*([0-9.]+)\s*([hdm])\s*$", age_str)
    if not m:
        return 24.0
    n, u = float(m.group(1)), m.group(2)
    return n * {"h": 1.0, "d": 24.0, "m": 1.0 / 60.0}[u]


def _parse_iso_dt(ts: str) -> datetime | None:
    raw = str(ts or "").strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _read_aci_state(aci_path: Path | None = None) -> dict[str, Any]:
    path = aci_path or default_aci_state_path()
    uninit: dict[str, Any] = {
        "status": "uninit",
        "schema": "",
        "alpha_t": None,
        "eff_k": None,
        "last_eff_k": None,
        "last_threshold": None,
        "updates": 0,
        "updated_at": "",
        "pill": "ACI uninit",
        "tooltip": f"aci_state.json unavailable ({path.name}); using default view",
    }
    if not path.is_file():
        return uninit
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return uninit
    if not isinstance(data, dict):
        return uninit

    def _opt_float(val: Any) -> float | None:
        if isinstance(val, bool) or val is None:
            return None
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    def _opt_int(val: Any) -> int | None:
        if isinstance(val, bool) or val is None:
            return None
        try:
            return int(val)
        except (TypeError, ValueError):
            return None

    alpha_t = _opt_float(data.get("alpha_t"))
    eff_k = _opt_int(data.get("last_eff_k"))
    last_threshold = _opt_float(data.get("last_threshold"))
    updates = _opt_int(data.get("updates"))
    updated_at = str(data.get("updated_at") or "").strip()
    schema = str(data.get("schema") or "").strip()

    parts: list[str] = []
    if alpha_t is not None:
        parts.append(f"α={alpha_t:.3f}")
    if eff_k is not None:
        parts.append(f"k={eff_k}")
    if last_threshold is not None:
        parts.append(f"τ={last_threshold:.3f}")
    pill = " ".join(parts) if parts else "ACI ok"
    tooltip = (
        f"ACI_CAP: {pill} · updates={updates if updates is not None else 0}"
        + (f" · updated={updated_at}" if updated_at else "")
    )
    return {
        "status": "ok",
        "schema": schema,
        "alpha_t": alpha_t,
        "eff_k": eff_k,
        "last_eff_k": eff_k,
        "last_threshold": last_threshold,
        "updates": updates if updates is not None else 0,
        "updated_at": updated_at,
        "pill": pill,
        "tooltip": tooltip,
    }


def _project_galaxy_stars(galaxy_path: Path | None = None, max_points: int = LOOM_STARS_MAX) -> list[list[float | int]]:
    """Privacy-safe numeric-only 4-tuple projection [nx, ny, c, s] from galaxy_6d.json."""
    path = galaxy_path or default_galaxy_6d_path()
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return []
    if not isinstance(raw, list) or not raw:
        return []

    pts: list[tuple[float, float, int, float]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        try:
            x = float(entry["x"])
            y = float(entry["y"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (math.isfinite(x) and math.isfinite(y)):
            continue
        c_raw = entry.get("constellation", 0)
        try:
            c = int(c_raw) if not isinstance(c_raw, bool) else 0
        except (TypeError, ValueError):
            c = 0
        try:
            sigma = float(entry.get("sigma", 0.5))
        except (TypeError, ValueError):
            sigma = 0.5
        try:
            omega = float(entry.get("omega", 0.0))
        except (TypeError, ValueError):
            omega = 0.0
        size = round(max(0.4, min(3.0, sigma * 1.4 + min(1.0, max(0.0, omega) / 10.0))), 3)
        pts.append((x, y, c, size))

    if not pts:
        return []

    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    span_x = (max_x - min_x) or 1.0
    span_y = (max_y - min_y) or 1.0

    cap = max(1, min(int(max_points), LOOM_STARS_MAX))
    if len(pts) > cap:
        if cap == 1:
            selected = [pts[0]]
        else:
            selected = [pts[(i * (len(pts) - 1)) // (cap - 1)] for i in range(cap)]
    else:
        selected = pts

    out: list[list[float | int]] = []
    for x, y, c, size in selected:
        nx = 0.5 if max_x == min_x else round(max(0.0, min(1.0, (x - min_x) / span_x)), 4)
        ny = 0.5 if max_y == min_y else round(max(0.0, min(1.0, (y - min_y) / span_y)), 4)
        out.append([nx, ny, c, size])
    return out


def _loom_stamp_epistemic(has_primary_link: bool, age_h: float, ring: str) -> str:
    """Backwards-compatible base stamp under wm-epistemic/1.0."""
    if has_primary_link and age_h <= 168.0:
        return "LOCKED"
    if has_primary_link and age_h > 168.0:
        return "RAZOR_EDGE"
    return "SENSITIVE"


def _loom_epistemic_bundle(
    has_primary_link: bool,
    age_h: float,
    ring: str,
    *,
    thread_id: str = "",
    text: str = "",
    source_url: str = "",
) -> dict[str, Any]:
    base_stamp = _loom_stamp_epistemic(has_primary_link, age_h, ring)
    haystack = f"{thread_id} {text} {source_url}"
    red_hold = bool(_RED_HOLD_RE.search(haystack))
    echo_270d = bool(_ECHO_270D_RE.search(haystack))

    age_disp = round(age_h, 1)
    stamp_details: dict[str, str] = {}
    stamps: list[str] = []

    if base_stamp == "LOCKED":
        stamps.append("LOCKED")
        stamp_details["LOCKED"] = f"has_primary_link=True && age_h={age_disp}<=168"
    elif base_stamp == "RAZOR_EDGE":
        stamps.append("RAZOR_EDGE")
        stamp_details["RAZOR_EDGE"] = f"has_primary_link=True && age_h={age_disp}>168"
    else:
        stamps.append("SENSITIVE")
        stamp_details["SENSITIVE"] = (
            "ring=conclusions" if ring == "conclusions" and has_primary_link else f"has_primary_link={has_primary_link}"
        )

    if ring == "conclusions" and "SENSITIVE" not in stamps:
        stamps.append("SENSITIVE")
        stamp_details["SENSITIVE"] = "ring=conclusions"

    if echo_270d:
        stamps.append("ECHO_270D")
        stamp_details["ECHO_270D"] = "id/text/link matches loom-echo- or h3/m6"

    if red_hold:
        stamps.append("RED_HOLD")
        stamp_details["RED_HOLD"] = "matches RED_LANE=HOLD / RED_HOLD; read-only in Wedge B"

    formula = " | ".join(f"{name}: {stamp_details[name]}" for name in stamps)
    primary_stamp = "RED_HOLD" if red_hold else base_stamp

    return {
        "stamp": primary_stamp,
        "stamps": stamps,
        "stamp_schema": "wm-epistemic/1.0",
        "red_hold": red_hold,
        "echo_270d": echo_270d,
        "stamp_tooltip": formula,
        "formula": formula,
        "stamp_details": stamp_details,
    }


def _loom_lens_tags(domain: str, ring: str) -> list[str]:
    tags = ["all"]
    d = domain.lower()
    if any(k in d for k in ("scitt", "gen3", "mandala", "ml-", "x402")):
        tags.append("engineering")
    if any(k in d for k in ("strategy", "exocortex", "compass")):
        tags.append("compass")
    if any(k in d for k in ("lateral", "creative", "illium", "lore")):
        tags.append("lateral")
    if ring in ("diamonds", "lateral") or "artist" in d or "dream" in d:
        tags.append("dreams")
    return sorted(set(tags))


def _loom_bucket_to_ring(bucket: str) -> str:
    b = str(bucket or "").lower()
    if "stalled" in b:
        return "stalled"
    if "conclusion" in b:
        return "conclusions"
    if "lateral" in b:
        return "lateral"
    return "diamonds"


def _loom_format_age(age_h: float) -> str:
    if age_h < 1.0:
        return f"{max(1, int(round(age_h * 60.0)))}m"
    if age_h < 48.0:
        return f"{int(round(age_h))}h"
    return f"{int(round(age_h / 24.0))}d"


def _load_overflow_items(
    existing_ids: set[str],
    *,
    wm_loom_bin: Path | None = None,
    ref_now: datetime,
    runner: Callable[[list[str]], tuple[int, str, str]] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    loom_bin = wm_loom_bin or default_wm_loom_bin()
    if os.access(loom_bin, os.X_OK):
        cmd = [str(loom_bin), "list", "--all", "--json"]
    else:
        cmd = [sys.executable, str(loom_bin), "list", "--all", "--json"]

    if runner is not None:
        rc, stdout, stderr = runner(cmd)
    else:
        if not loom_bin.is_file():
            return [], f"ERR_WM_LOOM_NOT_FOUND: {loom_bin}"
        try:
            proc = subprocess.run(
                cmd,
                shell=False,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            rc, stdout, stderr = proc.returncode, proc.stdout, proc.stderr
        except (OSError, subprocess.SubprocessError) as exc:
            return [], f"ERR_WM_LOOM_EXEC: {exc}"

    if rc != 0:
        return [], f"ERR_WM_LOOM_FAILED: {(stderr or stdout or f'exit {rc}').strip()}"

    try:
        parsed = json.loads(stdout)
    except (json.JSONDecodeError, ValueError) as exc:
        return [], f"ERR_WM_LOOM_JSON: {exc}"

    if isinstance(parsed, dict):
        raw_items = parsed.get("items") or parsed.get("threads") or []
    elif isinstance(parsed, list):
        raw_items = parsed
    else:
        return [], "ERR_WM_LOOM_JSON: unexpected payload type"

    overflow: list[dict[str, Any]] = []
    seen = set(existing_ids)
    for row in raw_items:
        if not isinstance(row, dict):
            continue
        tid = str(row.get("thread_id") or row.get("id") or "").strip()
        if not tid or tid in seen:
            continue
        seen.add(tid)

        ring = str(row.get("ring") or _loom_bucket_to_ring(str(row.get("bucket") or "")))
        domain = str(row.get("galaxy") or row.get("domain") or "general").strip()
        title = str(row.get("title") or tid).strip()
        summary = str(row.get("summary") or "").strip()
        try:
            score = float(row.get("score") or 0.0)
        except (TypeError, ValueError):
            score = 0.0

        sources = row.get("sources") if isinstance(row.get("sources"), list) else []
        source_url = str(row.get("source_url") or "")
        source_label = str(row.get("source_label") or "")
        source_refs: list[str] = []
        for s in sources:
            if isinstance(s, dict) and s.get("ref"):
                sref = str(s["ref"])
                source_refs.append(sref)
                if not source_url:
                    source_url = sref
                    source_label = Path(sref.replace("file://", "")).name or str(s.get("kind") or "source")
            elif isinstance(s, str) and s.strip():
                source_refs.append(s.strip())
                if not source_url:
                    source_url = s.strip()

        dt = _parse_iso_dt(str(row.get("last_touched") or row.get("first_seen") or ""))
        if dt is not None:
            age_h = max(0.0, (ref_now - dt).total_seconds() / 3600.0)
            age_str = _loom_format_age(age_h)
        elif row.get("age"):
            age_str = str(row["age"])
            age_h = _loom_age_hours(age_str)
        else:
            age_h = 24.0
            age_str = "24h"

        meta_text = " ".join(
            [
                title,
                summary,
                str(row.get("bucket") or ""),
                str(row.get("status") or ""),
                str(row.get("hologram_cluster") or ""),
                " ".join(source_refs),
            ]
        )
        ep = _loom_epistemic_bundle(
            bool(source_url),
            age_h,
            ring,
            thread_id=tid,
            text=meta_text,
            source_url=source_url,
        )
        overflow.append({
            "id": tid,
            "score": round(score, 3),
            "domain": domain,
            "age": age_str,
            "age_hours": round(age_h, 1),
            "ring": ring,
            "status": str(row.get("status") or "open"),
            "title": title,
            "summary": summary[:220],
            "source_label": source_label,
            "source_url": source_url,
            "lenses": _loom_lens_tags(domain, ring),
            "overflow": True,
            **ep,
        })

    return overflow, ""


def read_open_loops(
    open_loops_path: Path | None = None,
    *,
    aci_path: Path | None = None,
    galaxy_path: Path | None = None,
    wm_loom_bin: Path | None = None,
    include_all: bool = False,
    include_stars: bool = False,
    now: datetime | None = None,
    runner: Callable[[list[str]], tuple[int, str, str]] | None = None,
) -> dict[str, Any]:
    """Parse OPEN_LOOPS.md + aci_state.json with wm-epistemic/1.0 stamps and opt-in overflow/stars."""
    path = open_loops_path or default_open_loops_path()
    ref_now = (now.astimezone(timezone.utc) if now is not None and now.tzinfo is not None else (now.replace(tzinfo=timezone.utc) if now is not None else datetime.now(timezone.utc)))
    aci = _read_aci_state(aci_path)
    stars = _project_galaxy_stars(galaxy_path) if include_stars else []

    empty_counts = {
        "stalled": 0,
        "conclusions": 0,
        "diamonds": 0,
        "lateral": 0,
        "total_active": 0,
        "recently_closed": 0,
    }
    if not path.is_file():
        aci_dt = _parse_iso_dt(aci.get("updated_at", ""))
        age_h = round(max(0.0, (ref_now - aci_dt).total_seconds() / 3600.0), 1) if aci_dt else None
        stale = bool(age_h is not None and age_h > LOOM_STALE_HOURS)
        overflow_items: list[dict[str, Any]] = []
        overflow_error = ""
        if include_all:
            overflow_items, overflow_error = _load_overflow_items(
                set(), wm_loom_bin=wm_loom_bin, ref_now=ref_now, runner=runner
            )
        out: dict[str, Any] = {
            "schema": "wm-open-loops/1.0",
            "available": False,
            "source": str(path),
            "updated_at": "",
            "pulse_summary": "",
            "dream_summary": "",
            "items": [],
            "recently_closed": [],
            "ring_counts": empty_counts,
            "aci": aci,
            "age_h": age_h,
            "stale": stale,
            "stale_threshold_h": LOOM_STALE_HOURS,
            "include_all": bool(include_all),
            "overflow_items": overflow_items,
            "all_count": len(overflow_items),
            "include_stars": bool(include_stars),
            "stars": stars,
        }
        if overflow_error:
            out["overflow_error"] = overflow_error
        return out

    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return {
            "schema": "wm-open-loops/1.0",
            "available": False,
            "source": str(path),
            "updated_at": "",
            "pulse_summary": "",
            "dream_summary": "",
            "items": [],
            "recently_closed": [],
            "ring_counts": empty_counts,
            "aci": aci,
            "age_h": None,
            "stale": False,
            "stale_threshold_h": LOOM_STALE_HOURS,
            "include_all": bool(include_all),
            "overflow_items": [],
            "all_count": 0,
            "include_stars": bool(include_stars),
            "stars": stars,
            "error": str(exc),
        }

    pulse_line = ""
    dream_line = ""
    updated_at = ""
    section = ""
    items: list[dict[str, Any]] = []
    closed: list[dict[str, Any]] = []

    sec_map = {
        "## 1. Stalled": "stalled",
        "## 2. Open Conclusions": "conclusions",
        "## 3. Forgotten Diamonds": "diamonds",
        "## 4. Lateral": "lateral",
        "## 5. Recently Auto-Closed": "closed",
    }

    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("> **Pulse:**"):
            pulse_line = re.sub(r"[>`*]", "", line).replace("Pulse:", "").strip()
            m_u = re.search(r"Updated\s+([0-9TZ:\-]+)", pulse_line)
            if m_u:
                updated_at = m_u.group(1)
            continue
        if line.startswith("> **Dream:**"):
            dream_line = re.sub(r"[>`*]", "", line).replace("Dream:", "").strip()
            continue

        matched_sec = None
        for prefix, slug in sec_map.items():
            if line.startswith(prefix):
                matched_sec = slug
                break
        if matched_sec is not None:
            section = matched_sec
            continue
        if not line.startswith("- "):
            continue

        if section == "closed":
            mc = _LOOM_CLOSED_RE.match(line)
            if mc:
                closed.append({
                    "id": mc.group("id"),
                    "title": mc.group("title").strip(),
                    "ref": mc.group("ref") or "",
                })
            continue

        m = _LOOM_ITEM_RE.match(line)
        if not m:
            continue
        rest = m.group("rest").strip()
        link_m = _LOOM_LINK_RE.search(rest)
        source_label = link_m.group("label") if link_m else ""
        source_url = link_m.group("url") if link_m else ""
        summary = _LOOM_LINK_RE.sub("", rest).strip(" —-*`")
        age_h = _loom_age_hours(m.group("age"))
        ring = section or "diamonds"
        title = m.group("title").strip()
        ep = _loom_epistemic_bundle(
            bool(source_url),
            age_h,
            ring,
            thread_id=m.group("id"),
            text=f"{title} {rest} {m.group('domain')}",
            source_url=source_url,
        )

        items.append({
            "id": m.group("id"),
            "score": float(m.group("score")),
            "domain": m.group("domain"),
            "age": m.group("age"),
            "age_hours": round(age_h, 1),
            "ring": ring,
            "title": title,
            "summary": summary[:220],
            "source_label": source_label,
            "source_url": source_url,
            "lenses": _loom_lens_tags(m.group("domain"), ring),
            **ep,
        })

    ref_dt = _parse_iso_dt(updated_at) or _parse_iso_dt(aci.get("updated_at", ""))
    if ref_dt is None:
        try:
            ref_dt = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            ref_dt = None
    doc_age_h = round(max(0.0, (ref_now - ref_dt).total_seconds() / 3600.0), 1) if ref_dt is not None else None
    stale = bool(doc_age_h is not None and doc_age_h > LOOM_STALE_HOURS)

    overflow_items = []
    overflow_error = ""
    if include_all:
        existing_ids = {it["id"] for it in items}
        overflow_items, overflow_error = _load_overflow_items(
            existing_ids, wm_loom_bin=wm_loom_bin, ref_now=ref_now, runner=runner
        )

    ring_counts = {
        "stalled": sum(1 for it in items if it["ring"] == "stalled"),
        "conclusions": sum(1 for it in items if it["ring"] == "conclusions"),
        "diamonds": sum(1 for it in items if it["ring"] == "diamonds"),
        "lateral": sum(1 for it in items if it["ring"] == "lateral"),
        "total_active": len(items),
        "recently_closed": len(closed),
    }

    result: dict[str, Any] = {
        "schema": "wm-open-loops/1.0",
        "available": True,
        "source": str(path),
        "updated_at": updated_at,
        "pulse_summary": pulse_line,
        "dream_summary": dream_line,
        "items": items,
        "recently_closed": closed,
        "ring_counts": ring_counts,
        "aci": aci,
        "age_h": doc_age_h,
        "stale": stale,
        "stale_threshold_h": LOOM_STALE_HOURS,
        "include_all": bool(include_all),
        "overflow_items": overflow_items,
        "all_count": len(items) + len(overflow_items),
        "include_stars": bool(include_stars),
        "stars": stars,
    }
    if overflow_error:
        result["overflow_error"] = overflow_error
    return result


def loom_action(
    thread_id: str,
    action: str,
    *,
    days: int | None = None,
    ref: str | None = None,
    dry_run: bool = False,
    wm_loom_bin: Path | None = None,
    open_loops_path: Path | None = None,
    runner: Callable[[list[str]], tuple[int, str, str]] | None = None,
) -> dict[str, Any]:
    """Execute a validated wm-loom one-click action (promote/snooze/resolve/archive) with zero shell."""
    act = str(action or "").strip().lower()
    if act not in ALLOWED_LOOM_ACTIONS:
        return {
            "ok": False,
            "code": "ERR_INVALID_LOOM_ACTION",
            "error": f"ERR_INVALID_LOOM_ACTION: {action!r} not in {ALLOWED_LOOM_ACTIONS}",
        }

    tid = str(thread_id or "").strip()
    if not LOOM_ID_RE.match(tid):
        return {
            "ok": False,
            "code": "ERR_INVALID_LOOM_ID",
            "error": f"ERR_INVALID_LOOM_ID: invalid thread_id {thread_id!r}",
        }

    # RED_HOLD guard: allow only snooze/inspection on RED_LANE=HOLD items
    if act != "snooze":
        current = read_open_loops(open_loops_path)
        for item in current.get("items") or []:
            if item.get("id") == tid and item.get("red_hold"):
                return {
                    "ok": False,
                    "code": "ERR_RED_HOLD_BLOCKED",
                    "error": f"ERR_RED_HOLD_BLOCKED: {tid} is marked RED_LANE=HOLD; only snooze or inspection allowed",
                    "action": act,
                    "thread_id": tid,
                }

    sub_args: list[str] = [act, tid]
    days_val: int | None = None
    ref_val: str | None = None
    if act == "snooze":
        raw_days = 7 if days is None else days
        if isinstance(raw_days, bool) or not isinstance(raw_days, int):
            return {
                "ok": False,
                "code": "ERR_INVALID_LOOM_ARG",
                "error": "ERR_INVALID_LOOM_ARG: snooze days must be an integer (1..365)",
            }
        if raw_days < 1 or raw_days > 365:
            return {
                "ok": False,
                "code": "ERR_INVALID_LOOM_ARG",
                "error": f"ERR_INVALID_LOOM_ARG: snooze days out of range (1..365): {raw_days}",
            }
        days_val = raw_days
        sub_args.append(str(days_val))
    elif act == "resolve":
        raw_ref = "cockpit-ui" if ref is None or not str(ref).strip() else str(ref).strip()
        if not LOOM_REF_RE.match(raw_ref):
            return {
                "ok": False,
                "code": "ERR_INVALID_LOOM_ARG",
                "error": f"ERR_INVALID_LOOM_ARG: invalid resolve ref {ref!r}",
            }
        ref_val = raw_ref
        sub_args.append(ref_val)

    loom_bin = wm_loom_bin or default_wm_loom_bin()
    if os.access(loom_bin, os.X_OK):
        cmd = [str(loom_bin), *sub_args]
    else:
        cmd = [sys.executable, str(loom_bin), *sub_args]

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "action": act,
            "thread_id": tid,
            "days": days_val,
            "ref": ref_val,
            "cmd": cmd,
            "loom": read_open_loops(open_loops_path),
        }

    if runner is not None:
        rc, stdout, stderr = runner(cmd)
    else:
        if not loom_bin.is_file():
            return {
                "ok": False,
                "code": "ERR_WM_LOOM_NOT_FOUND",
                "error": f"ERR_WM_LOOM_NOT_FOUND: {loom_bin}",
            }
        try:
            proc = subprocess.run(
                cmd,
                shell=False,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            rc, stdout, stderr = proc.returncode, proc.stdout, proc.stderr
        except (OSError, subprocess.SubprocessError) as exc:
            return {
                "ok": False,
                "code": "ERR_WM_LOOM_EXEC",
                "error": f"ERR_WM_LOOM_EXEC: {exc}",
            }

    if rc != 0:
        msg = (stderr or stdout or f"wm-loom exited with code {rc}").strip()
        return {
            "ok": False,
            "code": "ERR_WM_LOOM_FAILED",
            "error": msg,
            "returncode": rc,
            "action": act,
            "thread_id": tid,
        }

    return {
        "ok": True,
        "dry_run": False,
        "action": act,
        "thread_id": tid,
        "days": days_val,
        "ref": ref_val,
        "stdout": stdout.strip(),
        "loom": read_open_loops(open_loops_path),
    }


def get_snapshot(
    agent_id: str = "hydrogen-builder",
    lakshmi_dir: Path | None = None,
    open_loops_path: Path | None = None,
) -> dict[str, Any]:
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

    live_host = _read_live_host_homeostat(base)
    if live_host is not None:
        for ag in agents:
            ap = ag["ap"]
            ap["host_regime"] = live_host["regime"]
            ap["lakshmi_multiplier"] = live_host["ap_multiplier"]
            ap["effective_max"] = int(math.floor(ap["base_max"] * live_host["ap_multiplier"] * ap["posture_modifier"]))

    raw_queue = read_novelty_queue(base, limit=60)
    assurance = read_assurance_telemetry(base)
    sphere_grid = load_sphere_grid(base, assurance=assurance)

    snapshot: dict[str, Any] = {
        "schema": "wm-xp-cockpit-snapshot/1.0",
        "active_agent": active,
        "agents": agents,
        "sphere_grid": sphere_grid,
        "novelty_queue": raw_queue[:40],
        "novelty_queue_grouped": group_novelty_queue(raw_queue),
        "key_spheres": key_spheres,
        "host_lakshmi": latest_json.get("snapshot", latest_json),
        "loom": read_open_loops(open_loops_path),
        "assurance": assurance,
    }

    for ag in agents:
        ag["archetype"] = get_archetype_profile(ag["agent_id"])
        ag["proprioception"] = build_proprioception_pulse(snapshot, ag["agent_id"])
        ag["navicust_compiled"] = compile_navicust_effects(ag, sphere_grid, posture=ag.get("posture"), assurance=assurance)

    snapshot["proprioception"] = active["proprioception"]
    snapshot["navicust_compiled"] = active["navicust_compiled"]
    return snapshot
