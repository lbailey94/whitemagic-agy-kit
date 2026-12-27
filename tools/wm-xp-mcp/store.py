"""SQLite WAL and host telemetry helpers for wm-xp-mcp."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

AP_MULTIPLIERS: dict[str, float] = {
    "optimal": 1.0,
    "conserve": 0.6,
    "critical": 0.3,
    "unknown": 0.5,
}
POSTURE_MODIFIERS: dict[str, float] = {"on_clock": 1.0, "off_clock": 1.25}
XP_DOMAIN_BASE: dict[str, int] = {
    "read_audit": 2,
    "cow_draft": 5,
    "sandboxed_exec": 10,
    "milestone": 20,
    "amber_escalation": 20,
}
MAX_BASE_AP = 40
FROZEN_DAYS_SECONDS = 7 * 86400


def resolve_lakshmi_dir(lakshmi_dir: str | Path | None = None) -> Path:
    if lakshmi_dir is not None:
        return Path(lakshmi_dir).expanduser()
    env = os.environ.get("WM_LAKSHMI_DIR") or os.environ.get("MANDALA_LAKSHMI_DIR")
    return Path(env).expanduser() if env else (Path.home() / ".local" / "share" / "lakshmi")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_iso(ts: float | None = None) -> str:
    dt = _utc_now() if ts is None else datetime.fromtimestamp(ts, tz=timezone.utc)
    return dt.isoformat()


def xp_required(level: int) -> int:
    lvl = max(1, int(level))
    return int(round(100.0 * (lvl ** 1.6)))


def _connect(db_path: Path, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
    else:
        con = sqlite3.connect(str(db_path), timeout=2.0)
        con.execute("PRAGMA journal_mode=WAL;")
    con.row_factory = sqlite3.Row
    return con


def _jload(raw: Any, default: Any) -> Any:
    if not isinstance(raw, str) or not raw:
        return default
    try:
        return json.loads(raw)
    except ValueError:
        return default


def read_host_homeostat(lakshmi_dir: Path) -> dict[str, Any]:
    """Read live ~/.local/share/lakshmi/latest.json without duplicating telemetry readers."""
    latest = lakshmi_dir / "latest.json"
    if not latest.is_file():
        return {"feed_ok": False, "regime": "unknown", "harmony_score": None, "ap_multiplier": 0.5, "dims": {}}
    try:
        payload = json.loads(latest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"feed_ok": False, "regime": "unknown", "harmony_score": None, "ap_multiplier": 0.5, "dims": {}}
    written_at = payload.get("written_at")
    age_s = max(0.0, time.time() - float(written_at)) if isinstance(written_at, (int, float)) else None
    stale = age_s is None or age_s > 90.0
    snap = payload.get("snapshot") if isinstance(payload.get("snapshot"), dict) else {}
    harmony = snap.get("harmony_score")
    raw_dims = snap.get("dims") if isinstance(snap.get("dims"), dict) else {}
    dims = {k: (v.get("score") if isinstance(v, dict) else v) for k, v in raw_dims.items() if isinstance(v, (dict, int, float))}
    resp, stab, energy = dims.get("responsiveness"), dims.get("stability"), dims.get("energy")
    if stale or not isinstance(harmony, (int, float)):
        regime = "unknown"
    elif harmony < 0.45 or (isinstance(stab, (int, float)) and stab < 0.60):
        regime = "critical"
    elif harmony < 0.70 or (isinstance(resp, (int, float)) and resp < 0.40) or (isinstance(energy, (int, float)) and energy < 0.60):
        regime = "conserve"
    else:
        regime = "optimal"
    return {
        "feed_ok": True,
        "stale": stale,
        "age_seconds": round(age_s, 1) if age_s is not None else None,
        "regime": regime,
        "harmony_score": round(float(harmony), 4) if isinstance(harmony, (int, float)) else None,
        "ap_multiplier": AP_MULTIPLIERS[regime],
        "dims": dims,
    }


def compute_effective_ap(base_max: int, ap_multiplier: float, posture: str) -> int:
    pmod = POSTURE_MODIFIERS.get(posture, 1.0)
    return max(1, int(int(base_max) * float(ap_multiplier) * pmod))


def _row_to_sheet(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "schema": row["schema_version"],
        "agent_id": row["agent_id"],
        "peer_tier": row["peer_tier"],
        "level": int(row["level"]),
        "xp_total": int(row["xp_total"]),
        "xp_next_level": int(row["xp_next_level"]),
        "sphere_tier": int(row["sphere_tier"]),
        "unlocked_nodes": _jload(row["unlocked_nodes_json"], []),
        "equipped_ap_nodes": _jload(row["equipped_ap_nodes_json"], []),
        "posture": row["posture"],
        "ap": {
            "base_max": int(row["ap_base_max"]),
            "lakshmi_multiplier": float(row["ap_lakshmi_multiplier"]),
            "posture_modifier": float(row["ap_posture_modifier"]),
            "effective_max": int(row["ap_effective_max"]),
            "used_session": int(row["ap_used_session"]),
            "host_regime": row["host_regime"],
        },
        "stats": _jload(row["stats_json"], {}),
        "alignment": _jload(row["alignment_json"], {}),
        "streak": _jload(row["streak_json"], {}),
        "key_spheres_held": _jload(row["key_spheres_json"], []),
        "last_cpr_sha256": row["last_cpr_sha256"],
        "last_demotion": _jload(row["last_demotion_json"], None),
        "updated_at": row["updated_at"],
    }


def load_sphere_grid(lakshmi_dir: Path) -> dict[str, Any]:
    p = lakshmi_dir / "sphere_grid_v1.json"
    if not p.is_file():
        return {"schema": "lakshmi-sphere-grid/1.0", "tiers": [], "constellations": [], "nodes": []}
    return json.loads(p.read_text(encoding="utf-8"))


def get_snapshot(agent_id: str = "hydrogen-builder", lakshmi_dir: str | Path | None = None) -> dict[str, Any]:
    base = resolve_lakshmi_dir(lakshmi_dir)
    host = read_host_homeostat(base)
    agents, key_spheres, queue = [], [], []
    adb = base / "agent_sheets.db"
    if adb.is_file():
        con = _connect(adb, readonly=True)
        try:
            agents = [_row_to_sheet(r) for r in con.execute("SELECT * FROM agent_sheets ORDER BY xp_total DESC").fetchall()]
            for r in con.execute("SELECT * FROM key_spheres ORDER BY created_at DESC LIMIT 25").fetchall():
                d = dict(r)
                d["allowed_operations"] = _jload(d.pop("allowed_operations_json", "[]"), [])
                d["net_allowlist"] = _jload(d.pop("net_allowlist_json", "[]"), [])
                key_spheres.append(d)
        finally:
            con.close()
    pdb = base / "pattern_ledger.db"
    if pdb.is_file():
        pcon = _connect(pdb, readonly=True)
        try:
            queue = [dict(r) for r in pcon.execute("SELECT * FROM shadow_observations ORDER BY id DESC LIMIT 30").fetchall()]
        finally:
            pcon.close()
    active = next((a for a in agents if a["agent_id"] == agent_id), agents[0] if agents else None)
    return {
        "schema": "wm.xp.snapshot.v1",
        "host_homeostat": host,
        "active_agent": active,
        "agents": agents,
        "sphere_grid": load_sphere_grid(base),
        "novelty_queue": queue,
        "key_spheres": key_spheres,
    }
