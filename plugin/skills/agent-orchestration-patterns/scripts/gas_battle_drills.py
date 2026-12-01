#!/usr/bin/env python3
"""GAS-v2 Reusable Battle Drills (builder_verifier, clean_lanes, grok_sweep).

Zero-external-dependency orchestrator & `run_workflow` drill generator grounded in
WhiteMagic GAS-v2 laws:
  1. Edict-first handoff with strict disjoint `scope_paths` validation.
  2. Qin 20-Rank empirical merit routing via `wm-fleet merit` & `wm-fleet route`
     (respecting Lakshmi `vitals.json` Critical refusal & No-Flip-Above-80k).
  3. `gas-beacon/1.0` append-only JSONL state emission to `fleet_beacons.jsonl`.
  4. `<=150`-token CPR pointer returns (never raw inline logs).
  5. Fresh `<60k`-ctx fixer retry branch on red `verify_cmd` (never fork bloated ctx).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

BEACON_SCHEMA = "gas-beacon/1.0"
MAX_CPR_CHARS = 600  # ~150 tokens at 4 chars/tok
DEFAULT_MAX_CTX_TOK = 80_000
FRESH_FIXER_MAX_CTX_TOK = 60_000

COLD_START_PRIORS: dict[str, tuple[str, float, float]] = {
    "tier0-tricameral": ("huginn-s0", 0.90, 0.0),
    "tier1-local": ("local-shell", 0.88, 0.0),
    "tier2-grok": ("grok-4.7", 0.84, 6.0),
    "tier2-hydrogen": ("gemini-4-hydrogen-high", 0.86, 18.0),
    "tier3-neon": ("gemini-4-neon-high", 0.92, 55.0),
}


def default_beacons_path() -> Path:
    env_p = os.environ.get("WM_FLEET_BEACONS", "").strip()
    if env_p:
        return Path(env_p)
    return Path.home() / ".local" / "share" / "whitemagic" / "fleet_beacons.jsonl"


def find_wm_fleet(explicit: str | None = None) -> str | None:
    if explicit and Path(explicit).is_file():
        return explicit
    repo_rel = Path(__file__).resolve().parents[4] / "tools" / "wm-fleet" / "target" / "release" / "wm-fleet"
    if repo_rel.is_file() and os.access(repo_rel, os.X_OK):
        return str(repo_rel)
    local_bin = Path.home() / ".local" / "bin" / "wm-fleet"
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return str(local_bin)
    return shutil.which("wm-fleet")


# ---------- Minimal Zero-Dep YAML / JSON Edict Loader ----------


def _strip_comment(line: str) -> str:
    in_s = False
    in_d = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_d:
            in_s = not in_s
        elif ch == '"' and not in_s and (idx == 0 or line[idx - 1] != "\\"):
            in_d = not in_d
        elif ch == "#" and not in_s and not in_d and (idx == 0 or line[idx - 1].isspace()):
            return line[:idx]
    return line


def _unquote(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            return json.loads(s)
        except json.JSONDecodeError:
            return s[1:-1]
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1].replace("''", "'")
    return s


def _parse_scalar(raw: str) -> Any:
    s = raw.strip()
    if not s or s in ("null", "~"):
        return None
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1]
        items: list[str] = []
        buf: list[str] = []
        in_s = False
        in_d = False
        for ch in inner:
            if ch == "'" and not in_d:
                in_s = not in_s
                buf.append(ch)
            elif ch == '"' and not in_s:
                in_d = not in_d
                buf.append(ch)
            elif ch == "," and not in_s and not in_d:
                tok = "".join(buf).strip()
                if tok:
                    items.append(_unquote(tok))
                buf = []
            else:
                buf.append(ch)
        tok = "".join(buf).strip()
        if tok:
            items.append(_unquote(tok))
        return items
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        return _unquote(s)
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    try:
        return int(s)
    except ValueError:
        pass
    try:
        return float(s)
    except ValueError:
        return s


def _split_kv(text: str) -> tuple[str, str] | None:
    for idx, ch in enumerate(text):
        if ch == ":" and (idx + 1 == len(text) or text[idx + 1].isspace()):
            key = text[:idx].strip()
            return (key, text[idx + 1 :].strip()) if key else None
        if not (ch.isalnum() or ch in ("_", "-")):
            return None
    return None


def parse_edict_text(raw: str) -> dict[str, Any]:
    stripped = raw.lstrip()
    if stripped.startswith("{"):
        data = json.loads(stripped)
        if not isinstance(data, dict):
            raise ValueError("JSON edict root must be an object")
        return data

    root: dict[str, Any] = {}
    lanes: list[dict[str, Any]] = []
    in_lanes = False
    active_list_key: tuple[int, str] | None = None

    for line_no, orig in enumerate(raw.splitlines(), start=1):
        indent = len(orig) - len(orig.lstrip(" "))
        clean = _strip_comment(orig).rstrip()
        trimmed = clean.strip()
        if not trimmed or trimmed in ("---", "..."):
            continue

        if active_list_key is not None:
            list_indent, key = active_list_key
            if indent >= list_indent and trimmed.startswith("- "):
                if lanes:
                    lanes[-1].setdefault(key, []).append(_unquote(trimmed[2:].strip()))
                continue
            if indent <= list_indent:
                active_list_key = None

        if indent == 0:
            in_lanes = False
            kv = _split_kv(trimmed)
            if kv is None:
                raise ValueError(f"YAML syntax error at line {line_no}: {trimmed}")
            k, v = kv
            if k == "lanes":
                in_lanes = v != "[]"
            else:
                root[k] = _parse_scalar(v)
            continue

        if not in_lanes:
            raise ValueError(f"Unexpected indented line {line_no}: {trimmed}")

        if trimmed.startswith("- ") or trimmed == "-":
            lane: dict[str, Any] = {}
            rest = trimmed[2:].strip() if trimmed.startswith("- ") else ""
            if rest:
                kv = _split_kv(rest)
                if kv is None:
                    raise ValueError(f"Invalid lane entry at line {line_no}: {trimmed}")
                k, v = kv
                if v == "":
                    lane[k] = []
                    lanes.append(lane)
                    active_list_key = (indent + 2, k)
                    continue
                lane[k] = _parse_scalar(v)
            lanes.append(lane)
        else:
            kv = _split_kv(trimmed)
            if kv is None or not lanes:
                raise ValueError(f"Invalid lane field at line {line_no}: {trimmed}")
            k, v = kv
            if v == "":
                lanes[-1][k] = []
                active_list_key = (indent, k)
            else:
                lanes[-1][k] = _parse_scalar(v)

    root["lanes"] = lanes
    return root


def load_edict(path: Path) -> dict[str, Any]:
    raw = path.read_text(encoding="utf-8")
    edict = parse_edict_text(raw)
    if not edict.get("lanes"):
        raise ValueError(f"Edict {path} has no lanes")
    return edict


# ---------- Disjoint Scope Validator (Parity with wm-fleet) ----------


def normalize_scope_path(raw: str) -> str:
    s = raw.strip().replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    while "//" in s:
        s = s.replace("//", "/")
    while True:
        if s.endswith("/**"):
            s = s[:-3]
        elif s.endswith("/*"):
            s = s[:-2]
        elif len(s) > 1 and s.endswith("/"):
            s = s[:-1]
        else:
            break
    return "." if s in ("", "/", ".") else s


def scopes_overlap(a: str, b: str) -> bool:
    na, nb = normalize_scope_path(a), normalize_scope_path(b)
    if na in (".", "*") or nb in (".", "*") or na == nb:
        return True
    return nb.startswith(f"{na}/") or na.startswith(f"{nb}/")


def validate_disjoint_scopes(lanes: list[dict[str, Any]]) -> list[str]:
    conflicts: list[str] = []
    for i in range(len(lanes)):
        sa = lanes[i].get("scope_paths") or []
        if isinstance(sa, str):
            sa = [sa]
        for j in range(i + 1, len(lanes)):
            sb = lanes[j].get("scope_paths") or []
            if isinstance(sb, str):
                sb = [sb]
            for pa in sa:
                for pb in sb:
                    if scopes_overlap(pa, pb):
                        conflicts.append(
                            f"Overlap between lane '{lanes[i].get('name', i)}' ('{pa}') "
                            f"and lane '{lanes[j].get('name', j)}' ('{pb}')"
                        )
    return conflicts


# ---------- Merit Router & Beacon Bus Helpers ----------


def query_wm_fleet_merit(
    archetype: str,
    wm_fleet_bin: str | None,
    allow_neon_above_80k: bool = False,
) -> dict[str, Any]:
    if wm_fleet_bin:
        cmd = [wm_fleet_bin, "merit", "--archetype", archetype, "--json"]
        if allow_neon_above_80k:
            cmd.append("--allow-neon-above-80k")
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
            if proc.returncode == 0 and proc.stdout.strip():
                return json.loads(proc.stdout)
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            pass

    # Deterministic cold-start fallback matching wm-fleet formula
    rankings = []
    for tier, (model, pr, uk) in COLD_START_PRIORS.items():
        score = round(pr * (1.0 / (1.0 + uk / 100.0)), 4)
        rankings.append(
            {
                "tier": tier,
                "model": model,
                "archetype": archetype,
                "pass_rate": pr,
                "avg_uncached_k": uk,
                "merit_score": score,
                "eligible_now": tier != "tier3-neon",
            }
        )
    rankings.sort(key=lambda r: r["merit_score"], reverse=True)
    return {
        "ok": True,
        "archetype": archetype,
        "vitals": {"regime": "nominal", "ctx_tok": 0, "critical": False, "neon_allowed": False},
        "rankings": rankings,
    }


def query_wm_fleet_route(
    lane: dict[str, Any],
    wm_fleet_bin: str | None,
    allow_neon_above_80k: bool = False,
    preferred_override: str | None = None,
) -> dict[str, Any]:
    arch = str(lane.get("archetype") or "general")
    pref = preferred_override or str(lane.get("preferred_tier") or "auto")
    task = str(lane.get("task") or "")

    if wm_fleet_bin:
        cmd = [
            wm_fleet_bin,
            "route",
            "--task",
            task,
            "--archetype",
            arch,
            "--preferred-tier",
            pref,
            "--json",
        ]
        if allow_neon_above_80k:
            cmd.append("--allow-neon-above-80k")
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
            if proc.stdout.strip():
                return json.loads(proc.stdout)
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            pass

    merit = query_wm_fleet_merit(arch, None, allow_neon_above_80k)
    chosen = "tier2-grok" if pref in ("auto", "") and arch in ("synthesis", "audit", "dataset", "sweep") else (
        pref if pref not in ("auto", "") else "tier2-hydrogen"
    )
    row = next((r for r in merit["rankings"] if r["tier"] == chosen), merit["rankings"][0])
    return {
        "ok": True,
        "selected_tier": row["tier"],
        "model": row["model"],
        "merit_score": row["merit_score"],
        "blocked": False,
        "diagnostics": [],
    }


def emit_gas_beacon(
    beacons_path: Path,
    *,
    run_id: str,
    lane: str,
    tier: str,
    model: str,
    state: str,
    uncached_tok: int = 0,
    wall_sec: float = 0.0,
    verify_exit: int | None = None,
    diff_sha: str = "",
    merit_score: float = 0.0,
    archetype: str = "general",
    write: bool = True,
) -> dict[str, Any]:
    beacon = {
        "schema": BEACON_SCHEMA,
        "ts_epoch": int(time.time()),
        "run_id": run_id,
        "lane": lane,
        "tier": tier,
        "model": model,
        "state": state,
        "uncached_tok": int(uncached_tok),
        "wall_sec": round(float(wall_sec), 3),
        "verify_exit": verify_exit,
        "diff_sha": diff_sha,
        "merit_score": round(float(merit_score), 4),
        "archetype": archetype,
    }
    if write:
        beacons_path.parent.mkdir(parents=True, exist_ok=True)
        with beacons_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(beacon, separators=(",", ":")) + "\n")
    return beacon


def format_cpr_pointer(
    *,
    edict_id: str,
    lane: str,
    tier: str,
    scope_paths: list[str],
    verify_cmd: str,
    verify_exit: int | None,
    diff_sha: str,
) -> str:
    scopes = ", ".join(scope_paths[:4]) + (" ..." if len(scope_paths) > 4 else "")
    status = "PASS" if verify_exit == 0 else ("PENDING" if verify_exit is None else f"FAIL({verify_exit})")
    cpr = (
        f"CPR[{edict_id}/{lane}] {status} | tier={tier} | sha={diff_sha or 'pending'} | "
        f"scopes=[{scopes}] | verify=`{verify_cmd}`"
    )
    if len(cpr) > MAX_CPR_CHARS:
        cpr = cpr[: MAX_CPR_CHARS - 3] + "..."
    return cpr


def build_fresh_fixer_prompt(
    lane: dict[str, Any],
    verify_cmd: str,
    verify_exit: int,
    failure_excerpt: str,
) -> dict[str, Any]:
    scopes = lane.get("scope_paths") or []
    clipped = "\n".join(failure_excerpt.splitlines()[-40:])[:1600]
    return {
        "mode": "fresh_fixer_retry",
        "max_ctx_tok": FRESH_FIXER_MAX_CTX_TOK,
        "workspace": "share",
        "fork_allowed": False,
        "model": "gemini-4-hydrogen-high",
        "scope_paths": scopes,
        "verify_cmd": verify_cmd,
        "prompt": (
            f"FRESH <60k FIXER RETRY (do NOT fork parent context).\n"
            f"Strict ownership: ONLY edit {scopes}.\n"
            f"Verification command `{verify_cmd}` failed with exit={verify_exit}.\n"
            f"Failure tail:\n{clipped}\n\n"
            f"Fix the root cause cleanly, re-run `{verify_cmd}` until exit 0, and return a "
            f"<=150-token CPR pointer receipt (files, symbols, exit code, diff_sha)."
        ),
    }


# ---------- Three GAS-v2 Battle Drills ----------


def build_drill_plan(
    drill: str,
    edict: dict[str, Any],
    *,
    wm_fleet_bin: str | None,
    beacons_path: Path,
    emit_beacons: bool,
    execute_verify: bool,
) -> dict[str, Any]:
    lanes = edict.get("lanes") or []
    conflicts = validate_disjoint_scopes(lanes)
    if conflicts:
        raise ValueError("Disjoint scope gate FAILED:\n  - " + "\n  - ".join(conflicts))

    edict_id = str(edict.get("edict_id") or f"edict-{int(time.time())}")
    run_id = f"gas-{drill}-{int(time.time())}-{os.getpid()}"
    allow_neon = bool(edict.get("allow_neon_above_80k", False))
    global_verify = str(edict.get("verify_cmd") or "")
    repo = str(edict.get("repo") or ".")

    routed_lanes: list[dict[str, Any]] = []
    emitted_beacons: list[dict[str, Any]] = []
    fixer_retries: list[dict[str, Any]] = []

    for lane in lanes:
        name = str(lane.get("name") or "lane")
        arch = str(lane.get("archetype") or "general")
        scopes = lane.get("scope_paths") or []
        if isinstance(scopes, str):
            scopes = [scopes]
        vcmd = str(lane.get("verify_cmd") or global_verify)

        pref_override = None
        if drill == "grok_sweep" and str(lane.get("preferred_tier") or "auto") == "auto":
            pref_override = "tier2-grok"

        merit_table = query_wm_fleet_merit(arch, wm_fleet_bin, allow_neon)
        route = query_wm_fleet_route(lane, wm_fleet_bin, allow_neon, preferred_override=pref_override)
        tier = str(route.get("selected_tier") or "tier2-hydrogen")
        model = str(route.get("model") or "gemini-4-hydrogen-high")
        mscore = float(route.get("merit_score") or 0.0)
        blocked = bool(route.get("blocked", False))

        if blocked:
            emitted_beacons.append(
                emit_gas_beacon(
                    beacons_path,
                    run_id=run_id,
                    lane=name,
                    tier=tier,
                    model=model,
                    state="BLOCKED",
                    verify_exit=3,
                    merit_score=mscore,
                    archetype=arch,
                    write=emit_beacons,
                )
            )
        else:
            emitted_beacons.append(
                emit_gas_beacon(
                    beacons_path,
                    run_id=run_id,
                    lane=name,
                    tier=tier,
                    model=model,
                    state="RUNNING",
                    verify_exit=None,
                    merit_score=mscore,
                    archetype=arch,
                    write=emit_beacons,
                )
            )

        verify_exit: int | None = None
        diff_sha = ""
        wall_sec = 0.0
        if execute_verify and not blocked and vcmd:
            t0 = time.monotonic()
            proc = subprocess.run(
                ["/bin/bash", "-c", vcmd],
                cwd=repo if Path(repo).is_dir() else ".",
                capture_output=True,
                text=True,
                timeout=120,
            )
            wall_sec = time.monotonic() - t0
            verify_exit = proc.returncode
            out_blob = (proc.stdout or "") + "\n" + (proc.stderr or "")
            diff_sha = hashlib.sha256(out_blob.encode("utf-8", errors="replace")).hexdigest()[:12]
            emitted_beacons.append(
                emit_gas_beacon(
                    beacons_path,
                    run_id=run_id,
                    lane=name,
                    tier=tier,
                    model=model,
                    state="PASS" if verify_exit == 0 else "FAIL",
                    uncached_tok=0,
                    wall_sec=wall_sec,
                    verify_exit=verify_exit,
                    diff_sha=diff_sha,
                    merit_score=mscore,
                    archetype=arch,
                    write=emit_beacons,
                )
            )
            if verify_exit != 0:
                fixer_retries.append(build_fresh_fixer_prompt(lane, vcmd, verify_exit, out_blob))

        cpr = format_cpr_pointer(
            edict_id=edict_id,
            lane=name,
            tier=tier,
            scope_paths=scopes,
            verify_cmd=vcmd,
            verify_exit=verify_exit,
            diff_sha=diff_sha,
        )
        routed_lanes.append(
            {
                "lane": name,
                "archetype": arch,
                "scope_paths": scopes,
                "selected_tier": tier,
                "model": model,
                "merit_score": mscore,
                "blocked": blocked,
                "diagnostics": route.get("diagnostics") or [],
                "workspace": "share",
                "fork_allowed": False,
                "max_return_tokens": 150,
                "verify_cmd": vcmd,
                "verify_exit": verify_exit,
                "cpr_pointer": cpr,
                "merit_top": (merit_table.get("rankings") or [])[:3],
                "fresh_fixer_policy": build_fresh_fixer_prompt(lane, vcmd, 1, "<red verify_cmd stderr tail>"),
            }
        )

    drill_meta: dict[str, Any] = {
        "builder_verifier": {
            "pattern": "Builder (merit-routed, pinned single model) + Fresh Read-Only Verifier (<60k ctx, never forked) + Fresh <60k Fixer on red verify_cmd",
            "verifier_policy": {
                "role": "fresh-verifier",
                "type_name": "research",
                "max_ctx_tok": FRESH_FIXER_MAX_CTX_TOK,
                "fork_allowed": False,
                "return_cap_tokens": 150,
            },
        },
        "clean_lanes": {
            "pattern": "Disjoint Parallel Clean-Lanes (workspace='share', merit-routed per archetype) + Integration verify_cmd + Fresh <60k Fixer on red",
            "integration_verify_cmd": global_verify,
            "workspace": "share",
            "fork_allowed": False,
        },
        "grok_sweep": {
            "pattern": "Grok 4.7 Parallel Sweep (grok_dispatch zero-tool presets: dataset/synthesis/blueprint or confined worktree) + <=150-tok CPR synthesis + Fresh <60k Fixer on red",
            "grok_presets": {"dataset": "low-cost 0-tool", "synthesis": "medium 0-tool", "blueprint": "high-fast 0-tool"},
            "empty_cwd_default": True,
        },
    }[drill]

    return {
        "ok": all(not rl["blocked"] for rl in routed_lanes),
        "drill": drill,
        "run_id": run_id,
        "edict_id": edict_id,
        "goal": edict.get("goal", ""),
        "repo": repo,
        "disjoint_scopes": True,
        "max_ctx_tok": int(edict.get("max_ctx_tok", DEFAULT_MAX_CTX_TOK)),
        "allow_neon_above_80k": allow_neon,
        "drill_spec": drill_meta,
        "lanes": routed_lanes,
        "beacons_emitted": emitted_beacons,
        "active_fixer_retries": fixer_retries,
    }


def render_run_workflow_script(plan: dict[str, Any]) -> str:
    """Generate a ready-to-run `run_workflow` script enforcing GAS-v2 contracts."""
    drill = plan["drill"]
    lanes_json = json.dumps(plan["lanes"], indent=2)
    global_verify = json.dumps(plan["drill_spec"].get("integration_verify_cmd", ""))
    return f'''"""Auto-generated GAS-v2 run_workflow script ({drill}) for edict {plan["edict_id"]}."""
import json

LANES = {lanes_json}
GLOBAL_VERIFY = {global_verify}

phase("GAS-v2 Dispatch: {drill}")
results = await parallel(
    LANES,
    lambda ln: agent(
        f"GAS-v2 Lane {{ln['lane']}} (tier={{ln['selected_tier']}}, model={{ln['model']}}).\\n"
        f"STRICT OWNERSHIP: edit ONLY {{ln['scope_paths']}}.\\n"
        f"Run verify_cmd: `{{ln['verify_cmd']}}`.\\n"
        f"Return ONLY a <=150-token CPR pointer receipt (files, symbols, verify exit, diff_sha).",
        schema={{"type": "string"}},
        role=f"GAS-v2 {{ln['lane']}}",
        workspace="share",
    ),
)
for ln, res in zip(LANES, results):
    log(f"[{{ln['lane']}}] {{res}}")

phase("Fresh Read-Only Verifier (<60k ctx, never forked)")
verdict = await agent(
    f"You are a fresh <60k read-only verifier. Do NOT edit files.\\n"
    f"Inspect git diff and verify `{{GLOBAL_VERIFY or 'lane verify_cmds'}}` passes cleanly.\\n"
    f"Return JSON {{approved, verify_exit, issues, cpr_pointer}} (<=150 tok).",
    schema={{
        "type": "object",
        "properties": {{
            "approved": {{"type": "boolean"}},
            "verify_exit": {{"type": "integer"}},
            "issues": {{"type": "array", "items": {{"type": "string"}}}},
            "cpr_pointer": {{"type": "string"}},
        }},
        "required": ["approved", "verify_exit", "issues", "cpr_pointer"],
    }},
    role="fresh-verifier",
    type_name="research",
)
log("Verifier:", verdict)
if not verdict.get("approved") or verdict.get("verify_exit", 1) != 0:
    phase("Fresh <60k Fixer Retry (on red verify_cmd)")
    fix = await agent(
        f"FRESH <60k FIXER RETRY (never fork parent ctx).\\n"
        f"Fix issues: {{verdict.get('issues')}}. Re-run verify_cmd until exit 0.\\n"
        f"Return <=150-token CPR pointer receipt.",
        schema={{"type": "string"}},
        role="fresh-fixer",
        workspace="share",
    )
    log("Fixer:", fix)
print(json.dumps({{"drill": "{drill}", "verdict": verdict}}, indent=2))
'''


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="gas_battle_drills.py",
        description="GAS-v2 Battle Drill generator & runner (builder_verifier, clean_lanes, grok_sweep)",
    )
    parser.add_argument(
        "--drill",
        choices=("builder_verifier", "clean_lanes", "grok_sweep"),
        default="clean_lanes",
        help="Orchestration drill pattern to build/run (default: clean_lanes)",
    )
    parser.add_argument("--edict", required=True, help="Path to YAML/JSON GAS-v2 edict file")
    parser.add_argument("--wm-fleet", default=None, help="Optional explicit path to wm-fleet binary")
    parser.add_argument("--beacons-path", default=None, help="Override gas-beacon/1.0 JSONL path")
    parser.add_argument("--emit-beacons", action="store_true", help="Append gas-beacon/1.0 entries to beacons file")
    parser.add_argument("--execute-verify", action="store_true", help="Run each lane verify_cmd locally & emit PASS/FAIL beacons")
    parser.add_argument("--emit-workflow", default=None, help="Optional path to write generated run_workflow .py script")
    parser.add_argument("--dry-run", action="store_true", help="Plan only; do not run verify_cmd or write beacons")
    parser.add_argument("--json", action="store_true", help="Emit full machine-readable JSON plan")
    ns = parser.parse_args(argv)

    edict_p = Path(ns.edict)
    if not edict_p.is_file():
        print(f"Error: edict file not found: {edict_p}", file=sys.stderr)
        return 1

    try:
        edict = load_edict(edict_p)
        beacons_p = Path(ns.beacons_path) if ns.beacons_path else default_beacons_path()
        plan = build_drill_plan(
            ns.drill,
            edict,
            wm_fleet_bin=find_wm_fleet(ns.wm_fleet),
            beacons_path=beacons_p,
            emit_beacons=ns.emit_beacons and not ns.dry_run,
            execute_verify=ns.execute_verify and not ns.dry_run,
        )
    except ValueError as exc:
        print(f"[GAS-v2 Gate Blocked] {exc}", file=sys.stderr)
        return 1

    if ns.emit_workflow:
        wf_path = Path(ns.emit_workflow)
        wf_path.parent.mkdir(parents=True, exist_ok=True)
        wf_path.write_text(render_run_workflow_script(plan), encoding="utf-8")

    if ns.json:
        print(json.dumps(plan, indent=2))
    else:
        print(
            f"GAS-v2 Drill [{plan['drill']}] edict={plan['edict_id']} "
            f"lanes={len(plan['lanes'])} disjoint=True ok={plan['ok']}"
        )
        for rl in plan["lanes"]:
            print(
                f"  - {rl['lane']:18} | {rl['selected_tier']:16} ({rl['model']}) "
                f"| merit={rl['merit_score']:.4f} | {rl['cpr_pointer']}"
            )
        if plan["active_fixer_retries"]:
            print(f"  [!] Triggered {len(plan['active_fixer_retries'])} fresh <60k fixer retry plan(s)")
    return 0 if plan["ok"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
