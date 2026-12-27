#!/usr/bin/env python3
"""SEP-1865 stdio MCP server for wm-xp-cockpit (Lakshmi RPG Sheet, Sphere Grid & Triage)."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import engine

APP_URI = "ui://wm-xp-cockpit/app.html"
APP_MIME = "text/html;profile=mcp-app"
APP_HTML_PATH = Path(__file__).resolve().parent / "ui" / "app.html"
SERVER_INFO = {"name": "wm-xp-mcp", "version": "0.1.0"}
PROTOCOL_VERSION = "2024-11-05"

RESOURCE_META = {
    "ui": {
        "prefersBorder": False,
        "csp": {"connectDomains": [], "resourceDomains": []},
    }
}

TOOL_DEFS: list[dict[str, Any]] = [
    {
        "name": "wm_xp_status_card",
        "title": "Lakshmi XP Status Card",
        "description": "Render compact RPG status card (level, AP budget, surprise lane, scenic amber count).",
        "inputSchema": {
            "type": "object",
            "properties": {"agent_id": {"type": "string", "description": "Optional agent_id"}},
            "additionalProperties": False,
        },
        "_meta": {"ui": {"resourceUri": APP_URI}},
    },
    {
        "name": "wm_xp_open_cockpit",
        "title": "Lakshmi RPG & Sphere Grid Cockpit",
        "description": "Open Lakshmi RPG Character Sheet, Scenic Triage Queue, and interactive FFX Sphere Grid.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string"},
                "view": {"type": "string", "enum": ["auto", "aux_pane", "global"]},
            },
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
        "description": "App-only full snapshot of agent sheets, Sphere Grid DAG, homeostasis, and novelty queue.",
        "inputSchema": {
            "type": "object",
            "properties": {"agent_id": {"type": "string"}},
            "additionalProperties": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "wm_xp_triage_decision",
        "title": "Record Scenic Amber Triage Decision",
        "description": "App-only mutation: Once / Promote / Deny on a canonical pattern hash.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string"},
                "pattern_hash": {"type": "string"},
                "decision": {"type": "string", "enum": ["once", "promote", "deny"]},
                "observation_id": {"type": "integer"},
            },
            "required": ["agent_id", "pattern_hash", "decision"],
            "additionalProperties": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "wm_xp_update_loadout",
        "title": "Update NaviCust AP Loadout",
        "description": "App-only mutation: validate and persist equipped AP nodes and on_clock/off_clock posture.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string"},
                "equipped_ap_nodes": {"type": "array", "items": {"type": "string"}},
                "posture": {"type": "string", "enum": ["on_clock", "off_clock"]},
            },
            "required": ["agent_id"],
            "additionalProperties": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "wm_xp_mint_key_sphere",
        "title": "Prepare Key Sphere Draft",
        "description": "App-only Red-lane draft: prepare bounded MandalaPass for local hardware signing.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string"},
                "allowed_operations": {"type": "array", "items": {"type": "string"}},
                "scope_root": {"type": "string"},
                "net_allowlist": {"type": "array", "items": {"type": "string"}},
                "max_spend_usdc": {"type": "number"},
                "ttl_s": {"type": "integer"},
            },
            "required": ["agent_id", "allowed_operations", "scope_root"],
            "additionalProperties": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
]


def load_app_html() -> str:
    return APP_HTML_PATH.read_text(encoding="utf-8")


def call_tool(name: str, args: dict[str, Any] | None = None, *, lakshmi_dir: str | Path | None = None) -> dict[str, Any]:
    a = dict(args or {})
    agent_id = str(a.get("agent_id") or "hydrogen-builder")

    if name in ("wm_xp_status_card", "wm_xp_open_cockpit", "wm_xp_get_snapshot"):
        snap = engine.get_snapshot(agent_id=agent_id, lakshmi_dir=lakshmi_dir)
        if name == "wm_xp_open_cockpit" and a.get("view"):
            snap["requested_view"] = str(a["view"])
        active = snap.get("active_agent") or {}
        ap = active.get("ap") or {}
        amber_n = sum(1 for item in snap.get("novelty_queue", []) if item.get("lane") == "amber" and item.get("triage_status") == "pending")
        summary = (
            f"{active.get('agent_id', agent_id)} Lv.{active.get('level', 1)} T{active.get('sphere_tier', 0)} "
            f"AP:{ap.get('used_session', 0)}/{ap.get('effective_max', 0)} "
            f"regime={snap['host_homeostat'].get('regime', 'unknown')} amber_pending={amber_n}"
        )
        return {"content": [{"type": "text", "text": summary}], "structuredContent": snap, "isError": False}

    if name == "wm_xp_triage_decision":
        res = engine.triage_decision(
            agent_id=agent_id,
            pattern_hash=str(a["pattern_hash"]),
            decision=str(a["decision"]),
            observation_id=a.get("observation_id"),
            lakshmi_dir=lakshmi_dir,
        )
        return {"content": [{"type": "text", "text": json.dumps(res)}], "structuredContent": res, "isError": not bool(res.get("ok"))}

    if name == "wm_xp_update_loadout":
        res = engine.update_loadout(
            agent_id=agent_id,
            equipped_ap_nodes=a.get("equipped_ap_nodes"),
            posture=a.get("posture"),
            lakshmi_dir=lakshmi_dir,
        )
        return {"content": [{"type": "text", "text": json.dumps(res)}], "structuredContent": res, "isError": not bool(res.get("ok"))}

    if name == "wm_xp_mint_key_sphere":
        res = engine.mint_key_sphere_draft(
            agent_id=agent_id,
            allowed_operations=list(a.get("allowed_operations") or []),
            scope_root=str(a.get("scope_root") or ""),
            net_allowlist=a.get("net_allowlist"),
            max_spend_usdc=float(a.get("max_spend_usdc") or 0.0),
            ttl_s=int(a.get("ttl_s") or 900),
            lakshmi_dir=lakshmi_dir,
        )
        return {"content": [{"type": "text", "text": json.dumps(res)}], "structuredContent": res, "isError": not bool(res.get("ok"))}

    return {"content": [{"type": "text", "text": f"Unknown tool: {name}"}], "isError": True}


def handle_rpc_request(req: dict[str, Any], *, lakshmi_dir: str | Path | None = None) -> dict[str, Any] | None:
    method = req.get("method")
    req_id = req.get("id")
    params = req.get("params") or {}

    if method == "notifications/initialized" or req_id is None:
        return None

    if method == "initialize":
        result = {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}, "resources": {}},
            "serverInfo": SERVER_INFO,
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOL_DEFS}
    elif method == "tools/call":
        result = call_tool(str(params.get("name") or ""), params.get("arguments"), lakshmi_dir=lakshmi_dir)
    elif method == "resources/list":
        result = {
            "resources": [
                {
                    "uri": APP_URI,
                    "name": "Lakshmi XP Cockpit",
                    "description": "SEP-1865 single-file RPG Sheet, Sphere Grid, and Scenic Triage UI",
                    "mimeType": APP_MIME,
                    "_meta": RESOURCE_META,
                }
            ]
        }
    elif method == "resources/read":
        uri = str(params.get("uri") or "")
        if uri != APP_URI:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32002, "message": f"Resource not found: {uri}"}}
        result = {
            "contents": [
                {"uri": APP_URI, "mimeType": APP_MIME, "text": load_app_html(), "_meta": RESOURCE_META}
            ]
        }
    else:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}

    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def main() -> int:
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            break
        text = line.decode("utf-8", errors="replace").strip()
        if not text:
            continue
        if text.lower().startswith("content-length:"):
            length = int(text.split(":", 1)[1].strip())
            while True:
                hdr = sys.stdin.buffer.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = sys.stdin.buffer.read(length).decode("utf-8", errors="replace")
            req = json.loads(body)
            resp = handle_rpc_request(req)
            if resp is not None:
                payload = json.dumps(resp, separators=(",", ":")).encode("utf-8")
                sys.stdout.buffer.write(f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii") + payload)
                sys.stdout.buffer.flush()
        else:
            req = json.loads(text)
            resp = handle_rpc_request(req)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, separators=(",", ":")) + "\n")
                sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
