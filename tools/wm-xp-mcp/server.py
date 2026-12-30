#!/usr/bin/env python3
"""SEP-1865 MCP App stdio server for Lakshmi XP, FFX Sphere Grid & KH AP Cockpit."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import engine  # noqa: E402

APP_URI = "ui://wm-xp-cockpit/app.html"
APP_MIME = "text/html;profile=mcp-app"
APP_HTML_PATH = HERE / "ui" / "app.html"
SERVER_INFO = {"name": "wm-xp-mcp", "version": "1.0.0"}
SUPPORTED_PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")


def load_app_html() -> str:
    return APP_HTML_PATH.read_text(encoding="utf-8")


def tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": "wm_xp_status_card",
            "title": "Lakshmi XP Status Card",
            "description": "Compact inline card showing agent Level, Sphere Tier, AP budget, and Amber triage action.",
            "inputSchema": {
                "type": "object",
                "properties": {"agent_id": {"type": "string"}},
                "additionalProperties": False,
            },
            "_meta": {"ui": {"resourceUri": APP_URI}},
        },
        {
            "name": "wm_xp_open_cockpit",
            "title": "Lakshmi RPG & Sphere Grid Cockpit",
            "description": "Open the Lakshmi RPG Cockpit (aux_pane) and 2D Sphere Grid & AP Loadout Studio (global).",
            "inputSchema": {
                "type": "object",
                "properties": {"agent_id": {"type": "string"}},
                "additionalProperties": False,
            },
            "_meta": {
                "ui": {"resourceUri": APP_URI},
                "com.google.antigravity/ui": {
                    "entrypoints": [
                        {"type": "aux_pane", "title": "Lakshmi RPG & Triage"},
                        {"type": "global", "title": "Sphere Grid & AP Studio"},
                    ]
                },
            },
        },
        {
            "name": "wm_xp_get_snapshot",
            "title": "Get XP Cockpit Snapshot",
            "description": "App-only tool returning agent_sheets, Sphere Grid DAG, host Lakshmi vitals, and novelty queue.",
            "inputSchema": {
                "type": "object",
                "properties": {"agent_id": {"type": "string"}},
                "additionalProperties": False,
            },
            "_meta": {"ui": {"visibility": ["app"]}},
        },
        {
            "name": "wm_xp_triage_decision",
            "title": "Record Scenic Triage Decision",
            "description": "App-only tool recording Once, Promote, or Deny on an Amber pattern.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "agent_id": {"type": "string"},
                    "pattern_hash": {"type": "string"},
                    "decision": {"type": "string", "enum": ["once", "promote", "deny"]},
                    "obs_id": {"type": ["integer", "null"]},
                },
                "required": ["agent_id", "pattern_hash", "decision"],
                "additionalProperties": False,
            },
            "_meta": {"ui": {"visibility": ["app"]}},
        },
        {
            "name": "wm_xp_update_loadout",
            "title": "Update NaviCust AP Loadout",
            "description": "App-only tool running deterministic NaviCust preflight (dry_run supported) and updating equipped nodes or posture.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "agent_id": {"type": "string"},
                    "equipped_ap_nodes": {"type": "array", "items": {"type": "string"}},
                    "posture": {"type": "string", "enum": ["on_clock", "off_clock"]},
                    "dry_run": {"type": "boolean"},
                },
                "required": ["agent_id"],
                "additionalProperties": False,
            },
            "_meta": {"ui": {"visibility": ["app"]}},
        },
        {
            "name": "wm_xp_mint_key_sphere",
            "title": "Draft Red-Lane Key Sphere",
            "description": "App-only tool preparing a bounded MandalaPass draft for hardware signing.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "agent_id": {"type": "string"},
                    "allowed_operations": {"type": "array", "items": {"type": "string"}},
                    "scope_root": {"type": "string"},
                    "ttl_s": {"type": "integer"},
                    "max_spend_usdc": {"type": "number"},
                    "maker_id": {"type": "string"},
                    "checker_id": {"type": "string"},
                    "cpr_pointer": {"type": "string"},
                    "evidence_claims": {"type": "array", "items": {"type": "string"}},
                    "simulated": {"type": "boolean"},
                    "lineage_node_id": {"type": "string"},
                },
                "required": ["agent_id", "allowed_operations", "scope_root"],
                "additionalProperties": False,
            },
            "_meta": {"ui": {"visibility": ["app"]}},
        },
        {
            "name": "wm_xp_get_loom",
            "title": "Get OPEN_LOOPS Loom Constellation",
            "description": "App-only tool returning parsed OPEN_LOOPS.md constellation items, ACI state, epistemic stamps, and opt-in overflow/starfield.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "include_all": {"type": "boolean"},
                    "include_stars": {"type": "boolean"},
                },
                "additionalProperties": False,
            },
            "_meta": {"ui": {"visibility": ["app"]}},
        },
        {
            "name": "wm_xp_loom_action",
            "title": "Execute OPEN_LOOPS Loom Action",
            "description": "App-only tool executing validated promote, snooze, resolve, or archive via wm-loom.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "thread_id": {"type": "string"},
                    "action": {"type": "string", "enum": ["promote", "snooze", "resolve", "archive"]},
                    "days": {"type": "integer", "minimum": 1, "maximum": 365},
                    "ref": {"type": "string"},
                    "dry_run": {"type": "boolean"},
                },
                "required": ["thread_id", "action"],
                "additionalProperties": False,
            },
            "_meta": {"ui": {"visibility": ["app"]}},
        },
    ]


def resource_definitions() -> list[dict[str, Any]]:
    return [
        {
            "uri": APP_URI,
            "name": "Lakshmi XP & Sphere Grid Cockpit",
            "description": "Self-contained SEP-1865 MCP App HTML UI for Lakshmi RPG Sheet, Sphere Grid, and Scenic Triage.",
            "mimeType": APP_MIME,
            "_meta": {
                "ui": {
                    "prefersBorder": False,
                    "csp": {
                        "connectDomains": [],
                        "resourceDomains": [],
                        "frameDomains": [],
                        "baseUriDomains": [],
                    },
                }
            },
        }
    ]


def handle_tool_call(name: str, args: dict[str, Any], lakshmi_dir: Path | None = None) -> dict[str, Any]:
    agent_id = str(args.get("agent_id") or "hydrogen-builder")
    if name in ("wm_xp_status_card", "wm_xp_open_cockpit", "wm_xp_get_snapshot"):
        snap = engine.get_snapshot(agent_id=agent_id, lakshmi_dir=lakshmi_dir)
        active = snap["active_agent"]
        ap = active["ap"]
        loom_items = len((snap.get("loom") or {}).get("items") or [])
        prop = snap.get("proprioception") or {}
        if prop.get("text"):
            summary = str(prop["text"])
        else:
            summary = (
                f"{active['agent_id']} Lv.{active['level']} T{active['sphere_tier']} | "
                f"AP {ap['used_session']}/{ap['effective_max']} ({ap['host_regime']}) | "
                f"Queue: {len(snap['novelty_queue'])} | Loops: {loom_items}"
            )
        return {
            "content": [{"type": "text", "text": summary}],
            "structuredContent": snap,
        }

    if name == "wm_xp_get_loom":
        loom = engine.read_open_loops(
            include_all=bool(args.get("include_all", False)),
            include_stars=bool(args.get("include_stars", False)),
        )
        return {
            "content": [{"type": "text", "text": json.dumps(loom)}],
            "structuredContent": loom,
        }

    if name == "wm_xp_loom_action":
        raw_days = args.get("days")
        if raw_days is not None and not isinstance(raw_days, bool):
            try:
                raw_days = int(raw_days)
            except (TypeError, ValueError):
                pass
        res = engine.loom_action(
            thread_id=str(args.get("thread_id") or ""),
            action=str(args.get("action") or ""),
            days=raw_days,
            ref=args.get("ref"),
            dry_run=bool(args.get("dry_run", False)),
        )
        return {
            "content": [{"type": "text", "text": json.dumps(res)}],
            "structuredContent": res,
            "isError": not bool(res.get("ok")),
        }

    if name == "wm_xp_triage_decision":
        res = engine.triage_decision(
            agent_id=agent_id,
            pattern_hash=str(args.get("pattern_hash") or ""),
            decision=str(args.get("decision") or ""),
            obs_id=args.get("obs_id"),
            lakshmi_dir=lakshmi_dir,
        )
        return {
            "content": [{"type": "text", "text": json.dumps(res)}],
            "structuredContent": res,
            "isError": not bool(res.get("ok")),
        }

    if name == "wm_xp_update_loadout":
        res = engine.update_loadout(
            agent_id=agent_id,
            equipped_ap_nodes=args.get("equipped_ap_nodes"),
            posture=args.get("posture"),
            dry_run=bool(args.get("dry_run", False)),
            lakshmi_dir=lakshmi_dir,
        )
        return {
            "content": [{"type": "text", "text": json.dumps(res)}],
            "structuredContent": res,
            "isError": not bool(res.get("ok")),
        }

    if name == "wm_xp_mint_key_sphere":
        res = engine.mint_key_sphere(
            agent_id=agent_id,
            allowed_operations=list(args.get("allowed_operations") or []),
            scope_root=str(args.get("scope_root") or ""),
            net_allowlist=list(args.get("net_allowlist") or []),
            ttl_s=int(args.get("ttl_s") or 900),
            max_spend_usdc=float(args.get("max_spend_usdc") or 0.0),
            maker_id=args.get("maker_id"),
            checker_id=args.get("checker_id"),
            cpr_pointer=args.get("cpr_pointer"),
            evidence_claims=args.get("evidence_claims"),
            simulated=bool(args.get("simulated", False)),
            lineage_node_id=args.get("lineage_node_id"),
            lakshmi_dir=lakshmi_dir,
        )
        return {
            "content": [{"type": "text", "text": json.dumps(res)}],
            "structuredContent": res,
            "isError": not bool(res.get("ok")),
        }

    raise KeyError(f"Unknown tool: {name}")


def dispatch_rpc(req: dict[str, Any], lakshmi_dir: Path | None = None) -> dict[str, Any] | None:
    req_id = req.get("id")
    method = req.get("method")
    params = req.get("params") or {}

    # Notifications have no id -> no response
    if req_id is None:
        return None

    try:
        if method == "initialize":
            client_proto = str(params.get("protocolVersion") or "2025-03-26")
            proto = client_proto if client_proto in SUPPORTED_PROTOCOLS else "2025-03-26"
            result = {
                "protocolVersion": proto,
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": SERVER_INFO,
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": tool_definitions()}
        elif method == "resources/list":
            result = {"resources": resource_definitions()}
        elif method == "resources/read":
            uri = str(params.get("uri") or "")
            if uri != APP_URI:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32002, "message": f"Resource not found: {uri}"},
                }
            result = {
                "contents": [
                    {
                        "uri": APP_URI,
                        "mimeType": APP_MIME,
                        "text": load_app_html(),
                        "_meta": resource_definitions()[0]["_meta"],
                    }
                ]
            }
        elif method == "tools/call":
            tname = str(params.get("name") or "")
            targs = params.get("arguments") or {}
            if not isinstance(targs, dict):
                targs = {}
            result = handle_tool_call(tname, targs, lakshmi_dir=lakshmi_dir)
        else:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        return {"jsonrpc": "2.0", "id": req_id, "result": result}
    except KeyError as exc:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": str(exc)}}
    except Exception as exc:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": str(exc)}}


def serve_stdio() -> int:
    lakshmi_dir = Path(os.environ["WM_LAKSHMI_DIR"]).expanduser() if os.environ.get("WM_LAKSHMI_DIR") else None
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
            continue
        resp = dispatch_rpc(req, lakshmi_dir=lakshmi_dir)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(serve_stdio())
