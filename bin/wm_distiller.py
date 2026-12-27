#!/usr/bin/env python3
"""wm_distiller — Opt-in $0 local CPU distillation helper & CLI via valkyrie-m4-engine.

Disabled by default; enabled ONLY when `enable=True` (`--distill`) or `WM_DISTILLER_ENABLE=1`.
Enforces thermal guard (>=85C / HOT / allow_bg_distill=False unless force_distill=True),
bounded timeout (default 12.0s), strict JSON schema + 1600-byte UTF-8 budget, and zero
foreign sibling-track leak validation, returning a deterministic fallback dict on any skip
or validation failure.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

MAX_JSON_UTF8_BYTES = 1600
DEFAULT_TIMEOUT_S = 12.0
DEFAULT_MAX_NEW = 220
SPECIAL_TOKENS = ("[BOS]", "[EOS]", "[PAD]", "[CPR_SEAL]")


def _models_dir() -> Path:
    return Path(
        os.environ.get(
            "WM_MODELS_DIR",
            str(Path.home() / ".local" / "share" / "whitemagic" / "models"),
        )
    ).expanduser()


def is_distiller_enabled(enable: bool = False) -> bool:
    """Opt-in gate: disabled by default unless enable=True or WM_DISTILLER_ENABLE=1."""
    if enable:
        return True
    env_val = os.environ.get("WM_DISTILLER_ENABLE", "").strip().lower()
    return env_val in ("1", "true", "yes")


def resolve_weights(weights: str | Path | None = None) -> Path | None:
    """Resolve distiller TM7B weights (2sh default, 3sh fallback, or WM_DISTILLER_WEIGHTS)."""
    if weights is not None and str(weights).strip():
        p = Path(str(weights)).expanduser()
        return p if p.is_file() else None
    env_w = os.environ.get("WM_DISTILLER_WEIGHTS", "").strip()
    if env_w:
        p = Path(env_w).expanduser()
        return p if p.is_file() else None
    mdir = _models_dir()
    for name in ("muninn_m4_distiller_2sh.tm7b", "muninn_m4_distiller_3sh.tm7b"):
        cand = mdir / name
        if cand.is_file():
            return cand
    return None


def resolve_engine(engine: str | Path | None = None) -> Path | None:
    """Resolve valkyrie-m4-engine binary."""
    if engine is not None and str(engine).strip():
        p = Path(str(engine)).expanduser()
        return p if (p.is_file() and os.access(p, os.X_OK)) else None
    env_e = os.environ.get("WM_VALKYRIE_ENGINE", "").strip()
    if env_e:
        p = Path(env_e).expanduser()
        return p if (p.is_file() and os.access(p, os.X_OK)) else None
    default_bin = Path.home() / ".local" / "bin" / "valkyrie-m4-engine"
    if default_bin.is_file() and os.access(default_bin, os.X_OK):
        return default_bin
    which_bin = shutil.which("valkyrie-m4-engine")
    if which_bin:
        p = Path(which_bin)
        if p.is_file() and os.access(p, os.X_OK):
            return p
    return None


def resolve_socket(sock_path: str | Path | None = None) -> Path | None:
    """Return Unix socket Path if WM_DISTILLER_SOCK (or explicit arg) is set and exists."""
    raw = str(sock_path).strip() if sock_path else os.environ.get("WM_DISTILLER_SOCK", "").strip()
    if not raw:
        return None
    p = Path(raw).expanduser()
    return p if p.exists() else None


def read_local_thermal_info(thermal_glob: str | None = None) -> dict[str, Any]:
    """Read /sys/class/thermal/thermal_zone*/temp to check >=85C HOT guard."""
    tglob = thermal_glob or os.environ.get("WM_THERMAL_GLOB") or "/sys/class/thermal/thermal_zone*/temp"
    temps: list[float] = []
    for p in sorted(glob.glob(tglob)):
        try:
            raw = float(Path(p).read_text(encoding="utf-8").strip())
            temp_c = raw / 1000.0 if raw > 200.0 else raw
            if 25.0 <= temp_c <= 115.0:
                temps.append(temp_c)
        except Exception:
            continue
    max_temp_c = round(max(temps), 1) if temps else None
    hot = max_temp_c is not None and max_temp_c >= 85.0
    return {
        "regime": "HOT" if hot else "COOL",
        "max_temp_c": max_temp_c,
        "sensor_count": len(temps),
        "allow_bg_distill": not hot,
    }


def check_thermal_guard(
    thermal_info: dict[str, Any] | None = None,
    force_distill: bool = False,
) -> tuple[bool, dict[str, Any]]:
    """Return (allowed, thermal_dict). Skips if HOT or allow_bg_distill is False unless forced."""
    info = dict(thermal_info) if thermal_info is not None else read_local_thermal_info()
    if force_distill:
        return True, info
    regime = str(info.get("regime") or "").upper()
    allow_bg = info.get("allow_bg_distill")
    max_temp = info.get("max_temp_c")
    temp_hot = False
    if max_temp is not None:
        try:
            temp_hot = float(max_temp) >= 85.0
        except (TypeError, ValueError):
            temp_hot = False
    if regime == "HOT" or allow_bg is False or temp_hot:
        return False, info
    return True, info


def _effective_timeout(timeout_s: float | None = None) -> float:
    if timeout_s is not None:
        return max(0.5, float(timeout_s))
    env_t = os.environ.get("WM_DISTILLER_TIMEOUT_S", "").strip()
    if env_t:
        try:
            return max(0.5, float(env_t))
        except ValueError:
            pass
    return DEFAULT_TIMEOUT_S


def _send_unix_json(sock_path: Path, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    """Send newline-delimited JSON request over AF_UNIX stream socket (wm-huginn protocol)."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(str(sock_path))
        s.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    if not buf.strip():
        raise ValueError("empty socket response")
    return json.loads(buf.decode("utf-8", errors="replace"))


def _fail(status: str, error: str, t0: float, **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": False,
        "fallback": True,
        "distiller_status": status,
        "error": error,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }
    out.update(extra)
    return out


def _strip_special_tokens(text: str) -> str:
    cleaned = text
    for tok in SPECIAL_TOKENS:
        cleaned = cleaned.replace(tok, "")
    return cleaned


def extract_and_validate_json(
    raw_output: str,
    *,
    input_text: str = "",
    track: str = "",
    sibling_tracks: Iterable[Any] | None = None,
    max_bytes: int = MAX_JSON_UTF8_BYTES,
) -> tuple[dict[str, Any] | None, str | None, str | None, str | None]:
    """Extract JSON from engine output and validate schema, UTF-8 budget, and track isolation.

    Returns (data_dict, serialized_json, fail_status, fail_error).
    """
    cleaned = _strip_special_tokens(raw_output or "")
    if "[AST]" in cleaned:
        cleaned = cleaned.rsplit("[AST]", 1)[-1]
    cleaned = re.sub(r"^\s*```(?:json)?\s*", "", cleaned.strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```\s*$", "", cleaned).strip()

    decoder = json.JSONDecoder()
    parsed: dict[str, Any] | None = None
    idx = 0
    while idx < len(cleaned):
        brace = cleaned.find("{", idx)
        if brace < 0:
            break
        try:
            obj, _ = decoder.raw_decode(cleaned[brace:])
            if isinstance(obj, dict):
                parsed = obj
                break
        except json.JSONDecodeError:
            pass
        idx = brace + 1

    if parsed is None:
        return None, None, "invalid_json", "no valid JSON object found in distiller output"

    goal = parsed.get("goal")
    completed = parsed.get("completed")
    next_actions = parsed.get("next_actions")
    blockers = parsed.get("blockers")

    if not isinstance(goal, str) or not goal.strip():
        return None, None, "schema_invalid", "field 'goal' must be a non-empty string"
    for fname, fval in (
        ("completed", completed),
        ("next_actions", next_actions),
        ("blockers", blockers),
    ):
        if not isinstance(fval, list) or not all(isinstance(item, str) for item in fval):
            return None, None, "schema_invalid", f"field '{fname}' must be a list[str]"

    serialized = json.dumps(parsed, ensure_ascii=False)
    utf8_len = len(serialized.encode("utf-8"))
    if utf8_len > max_bytes:
        return None, None, "budget_exceeded", f"serialized JSON {utf8_len} B exceeds {max_bytes} B limit"

    if track and sibling_tracks:
        track_clean = track.strip()
        in_lower = (input_text or "").lower()
        ser_lower = serialized.lower()
        for sib in sibling_tracks:
            sib_name = str(sib.get("track") if isinstance(sib, dict) else sib).strip()
            if not sib_name or sib_name == track_clean:
                continue
            sib_low = sib_name.lower()
            if sib_low in ser_lower and sib_low not in in_lower:
                return (
                    None,
                    None,
                    "foreign_track_leak",
                    f"foreign sibling track '{sib_name}' appeared in distilled output",
                )

    return parsed, serialized, None, None


def _run_distill_prompt(
    prompt: str,
    *,
    input_text: str,
    track: str = "",
    sibling_tracks: Iterable[Any] | None = None,
    enable: bool = False,
    force_distill: bool = False,
    thermal_info: dict[str, Any] | None = None,
    timeout_s: float | None = None,
    weights: str | Path | None = None,
    engine: str | Path | None = None,
    sock_path: str | Path | None = None,
    max_new: int = DEFAULT_MAX_NEW,
) -> dict[str, Any]:
    t0 = time.perf_counter()

    if not is_distiller_enabled(enable):
        return _fail("disabled", "distiller disabled (opt-in via --distill or WM_DISTILLER_ENABLE=1)", t0)

    if not (input_text or "").strip():
        return _fail("empty_input", "empty input text", t0)

    th_ok, th_info = check_thermal_guard(thermal_info=thermal_info, force_distill=force_distill)
    if not th_ok:
        return _fail(
            "thermal_hot",
            f"thermal guard blocked distillation (regime={th_info.get('regime')}, temp={th_info.get('max_temp_c')}C)",
            t0,
            thermal=th_info,
        )

    eff_timeout = _effective_timeout(timeout_s)
    sock = resolve_socket(sock_path)
    raw_output = ""
    transport = "cli"
    weights_label = str(weights or "")

    if sock is not None:
        transport = "unix_socket"
        req = {
            "id": "wm_distiller",
            "prompt": prompt,
            "max_new": int(max_new),
            "r_loops": 2,
            "shells": 2,
            "rep_penalty": 1.08,
        }
        try:
            row = _send_unix_json(sock, req, timeout=eff_timeout)
        except socket.timeout:
            return _fail("timeout", f"distiller socket timed out after {eff_timeout}s", t0, transport=transport)
        except Exception as exc:
            return _fail("socket_error", f"distiller socket failed: {exc}", t0, transport=transport)
        raw_output = str(row.get("gen_text") or row.get("decoded_sample") or row.get("output") or "")
    else:
        engine_bin = resolve_engine(engine)
        if engine_bin is None:
            return _fail("missing_engine", "valkyrie-m4-engine binary not found", t0)
        weights_path = resolve_weights(weights)
        if weights_path is None:
            return _fail("missing_weights", "muninn_m4_distiller TM7B weights not found", t0)
        weights_label = str(weights_path)

        fd, tmp_rcpt = tempfile.mkstemp(prefix="wm_distill_rcpt_", suffix=".json")
        os.close(fd)
        rcpt_path = Path(tmp_rcpt)
        try:
            cmd = [
                str(engine_bin),
                "--weights", str(weights_path),
                "--prompt", prompt,
                "--max-new", str(int(max_new)),
                "--r-loops", "2",
                "--shells", "2",
                "--skip-parity",
                "--receipt", str(rcpt_path),
            ]
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=eff_timeout,
                )
            except subprocess.TimeoutExpired:
                return _fail("timeout", f"valkyrie-m4-engine timed out after {eff_timeout}s", t0, transport=transport)
            except OSError as exc:
                return _fail("engine_error", f"failed to launch valkyrie-m4-engine: {exc}", t0, transport=transport)

            if proc.returncode != 0:
                err_snip = (proc.stderr or proc.stdout or "").strip()[:240]
                return _fail(
                    "engine_error",
                    f"valkyrie-m4-engine exited rc={proc.returncode}: {err_snip}",
                    t0,
                    transport=transport,
                )

            rcpt_data: dict[str, Any] = {}
            if rcpt_path.is_file():
                try:
                    rcpt_txt = rcpt_path.read_text(encoding="utf-8", errors="replace").strip()
                    if rcpt_txt:
                        rcpt_data = json.loads(rcpt_txt)
                except Exception:
                    rcpt_data = {}
            if not rcpt_data and proc.stdout.strip():
                try:
                    rcpt_data = json.loads(proc.stdout.strip())
                except Exception:
                    rcpt_data = {}

            raw_output = str(
                rcpt_data.get("decoded_sample")
                or rcpt_data.get("gen_text")
                or rcpt_data.get("output")
                or proc.stdout
                or ""
            )
        finally:
            try:
                rcpt_path.unlink(missing_ok=True)
            except OSError:
                pass

    data, serialized, fail_status, fail_err = extract_and_validate_json(
        raw_output,
        input_text=input_text,
        track=track,
        sibling_tracks=sibling_tracks,
    )
    if fail_status is not None or data is None or serialized is None:
        return _fail(
            fail_status or "invalid_json",
            fail_err or "distiller validation failed",
            t0,
            transport=transport,
        )

    return {
        "ok": True,
        "fallback": False,
        "distiller_status": "used",
        "data": data,
        "json_text": serialized,
        "utf8_bytes": len(serialized.encode("utf-8")),
        "weights": weights_label,
        "transport": transport,
        "thermal": th_info,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }


def _build_shadow_prompt(
    transcript_tail: str,
    *,
    track: str = "",
    conv_id: str = "",
    invariants: dict[str, Any] | list[str] | None = None,
) -> tuple[str, str]:
    inv_lines: list[str] = []
    if isinstance(invariants, dict):
        for k, v in list(invariants.items())[:12]:
            val = v.get("value", "") if isinstance(v, dict) else v
            inv_lines.append(f"- {k}: {str(val)[:140]}")
    elif isinstance(invariants, list):
        for item in invariants[:12]:
            inv_lines.append(f"- {str(item)[:140]}")
    inv_block = "\n".join(inv_lines)
    tail_trimmed = (transcript_tail or "").strip()[-3200:]
    combined_input = f"TRACK: {track}\nCONV: {conv_id}\nINVARIANTS:\n{inv_block}\nTRANSCRIPT_TAIL:\n{tail_trimmed}"
    prompt = (
        "[USR] Distill the session state into STRICT JSON only (<=1600 UTF-8 bytes) with exact keys: "
        '{"goal": str, "completed": [str], "next_actions": [str], "blockers": [str]}. '
        "Stay strictly on this track; never mention unrelated sibling tracks.\n"
        f"{combined_input}\n[AST]\n"
    )
    return prompt, combined_input


def _build_context_prompt(context: str, query: str = "", source: str = "", track: str = "") -> tuple[str, str]:
    ctx_trimmed = (context or "").strip()[:3600]
    combined_input = f"SOURCE: {source}\nTRACK: {track}\nQUERY: {query}\nCONTEXT:\n{ctx_trimmed}"
    prompt = (
        "[USR] Answer the query using ONLY the provided context and emit STRICT JSON only (<=1600 UTF-8 bytes) with exact keys: "
        '{"goal": str, "completed": [str], "next_actions": [str], "blockers": [str]}.\n'
        f"{combined_input}\n[AST]\n"
    )
    return prompt, combined_input


def distill_shadow_delta(
    transcript_tail: str,
    *,
    track: str = "",
    conv_id: str = "",
    invariants: dict[str, Any] | list[str] | None = None,
    sibling_tracks: Iterable[Any] | None = None,
    enable: bool = False,
    force_distill: bool = False,
    thermal_info: dict[str, Any] | None = None,
    timeout_s: float | None = None,
    weights: str | Path | None = None,
    engine: str | Path | None = None,
    sock_path: str | Path | None = None,
) -> dict[str, Any]:
    """Distill bounded transcript tail + invariants into validated shadow-crystal JSON."""
    if os.environ.get("WM_BRAID_ORACLE_ENABLE", "").strip().lower() in ("1", "true", "yes"):
        try:
            import braid_oracle  # type: ignore[import-not-found]

            oracle = braid_oracle.DefaultBraidOracle(enable=True)
            ores = oracle.shadow_crystal_update(
                braid_oracle.ShadowCrystalRequest(
                    track=track or "default",
                    conv_id=conv_id or "",
                    transcript_tail=transcript_tail,
                    invariants=invariants or {},
                    sibling_tracks=[
                        str(s.get("track") if isinstance(s, dict) else s)
                        for s in (sibling_tracks or [])
                    ],
                )
            )
            if ores.ok:
                ser = json.dumps(ores.payload, ensure_ascii=False)
                return {
                    "ok": True,
                    "fallback": ores.fallback_used,
                    "distiller_status": f"oracle_{ores.backend}",
                    "data": ores.payload,
                    "json_text": ser,
                    "utf8_bytes": len(ser.encode("utf-8")),
                    "weights": ores.model_id,
                    "transport": ores.backend,
                    "trace_id": ores.trace_id,
                    "trace_path": ores.trace_path,
                    "elapsed_ms": ores.latency_ms.get("total_ms", 0.0),
                }
        except Exception:
            pass
    prompt, combined_input = _build_shadow_prompt(
        transcript_tail,
        track=track,
        conv_id=conv_id,
        invariants=invariants,
    )
    return _run_distill_prompt(
        prompt,
        input_text=combined_input,
        track=track,
        sibling_tracks=sibling_tracks,
        enable=enable,
        force_distill=force_distill,
        thermal_info=thermal_info,
        timeout_s=timeout_s,
        weights=weights,
        engine=engine,
        sock_path=sock_path,
    )


def distill_context(
    context: str,
    query: str = "",
    *,
    source: str = "",
    track: str = "",
    sibling_tracks: Iterable[Any] | None = None,
    enable: bool = False,
    force_distill: bool = False,
    thermal_info: dict[str, Any] | None = None,
    timeout_s: float | None = None,
    weights: str | Path | None = None,
    engine: str | Path | None = None,
    sock_path: str | Path | None = None,
) -> dict[str, Any]:
    """Distill ranked context + query into validated structured JSON."""
    prompt, combined_input = _build_context_prompt(
        context,
        query=query,
        source=source,
        track=track,
    )
    return _run_distill_prompt(
        prompt,
        input_text=combined_input,
        track=track,
        sibling_tracks=sibling_tracks,
        enable=enable,
        force_distill=force_distill,
        thermal_info=thermal_info,
        timeout_s=timeout_s,
        weights=weights,
        engine=engine,
        sock_path=sock_path,
    )


_TOOL_WRAPPER_NOISE_RE = re.compile(
    r"^\s*(?:-\s*)?(?:\[GENERIC\]\s*)?(?:Created At:|Completed At:)\s*",
    re.IGNORECASE,
)


def _is_tool_wrapper_noise(item: str) -> bool:
    """Return True if a line is raw [GENERIC] Created At: / Completed At: tool-wrapper metadata."""
    s = str(item or "").strip()
    if not s:
        return True
    if _TOOL_WRAPPER_NOISE_RE.match(s):
        return True
    if "[GENERIC]" in s and ("Created At:" in s or "Completed At:" in s):
        return True
    return False


def format_crystal_markdown(
    data: dict[str, Any],
    *,
    track: str,
    conv_id: str | None = None,
    est_tokens: int = 0,
) -> str:
    """Format validated distiller JSON into ShadowDraft crystal markdown."""
    now_utc = datetime.now(timezone.utc).isoformat()
    lines = [
        f"# Verbatim Handoff Crystal (ShadowDraft | track={track} | conv={conv_id or 'unknown'})",
        f"- **Generated (UTC):** `{now_utc}` · **Est Source Tokens:** `{int(est_tokens):,}` · **Generator:** `wm_distiller`",
        "",
        "## Goal",
        f"- {str(data.get('goal', '')).strip()}",
        "",
        "## Completed",
    ]
    raw_completed = data.get("completed") or []
    completed = [str(item).strip() for item in raw_completed if not _is_tool_wrapper_noise(str(item))]
    lines.extend([f"- {item}" for item in completed] if completed else ["- (none)"])
    lines.extend(["", "## Next Actions"])
    next_actions = data.get("next_actions") or []
    lines.extend([f"- {item}" for item in next_actions] if next_actions else ["- (none)"])
    lines.extend(["", "## Blockers"])
    blockers = data.get("blockers") or []
    lines.extend([f"- {item}" for item in blockers] if blockers else ["- (none)"])
    lines.append("")
    return "\n".join(lines)


def distill_braid_traces(
    traces_dir: Path | None = None,
    distilled_dir: Path | None = None,
    *,
    dry_run: bool = False,
    max_per_run: int = 500,
) -> dict[str, Any]:
    """Idempotently and incrementally distill Braid Oracle v1 JSONL traces into distilled/."""
    tdir = traces_dir or Path(
        os.environ.get("WM_BRAID_TRACES_DIR")
        or str(Path.home() / ".local" / "share" / "whitemagic" / "braid_oracle" / "traces" / "v1")
    )
    ddir = distilled_dir or Path(
        os.environ.get("WM_BRAID_DISTILLED_DIR")
        or str(Path.home() / ".local" / "share" / "whitemagic" / "braid_oracle" / "distilled")
    )
    if not tdir.is_dir():
        return {"ok": True, "distilled_total": 0, "new_distilled": 0, "files_scanned": 0}

    manifest_path = ddir / "manifest.json"
    manifest: dict[str, Any] = {"version": 1, "files": {}, "seen_ids": [], "distilled_total": 0}
    if manifest_path.is_file():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                manifest = loaded
        except Exception:
            pass

    files_meta = manifest.get("files") if isinstance(manifest.get("files"), dict) else {}
    seen_list = manifest.get("seen_ids") if isinstance(manifest.get("seen_ids"), list) else []
    seen_ids = set(str(x) for x in seen_list[-5000:])
    distilled_total = int(manifest.get("distilled_total") or len(seen_ids))
    new_distilled = 0
    files_scanned = 0
    out_rows: list[str] = []

    for fpath in sorted(tdir.glob("*.jsonl")):
        try:
            st = fpath.stat()
        except OSError:
            continue
        f_sig = {"mtime_ns": st.st_mtime_ns, "size": st.st_size}
        if files_meta.get(fpath.name) == f_sig:
            continue
        files_scanned += 1
        try:
            lines = fpath.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for raw in lines:
            raw = raw.strip()
            if not raw or not raw.startswith("{"):
                continue
            try:
                rec = json.loads(raw)
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue
            tid = str(rec.get("trace_id") or "").strip()
            if not tid:
                tid = f"{fpath.name}:{hash(raw)}"
            if tid in seen_ids:
                continue
            seen_ids.add(tid)
            seen_list.append(tid)
            new_distilled += 1
            distilled_total += 1
            if not dry_run and len(out_rows) < max_per_run:
                compact = {
                    "trace_id": tid,
                    "ts": str(rec.get("timestamp_utc") or ""),
                    "op": str(rec.get("operation") or ""),
                    "track": str(rec.get("track") or ""),
                    "backend": str(rec.get("backend") or ""),
                }
                out_rows.append(json.dumps(compact, ensure_ascii=False))
        files_meta[fpath.name] = f_sig

    if not dry_run and (new_distilled > 0 or files_scanned > 0):
        ddir.mkdir(parents=True, exist_ok=True)
        if out_rows:
            out_file = ddir / "distilled_traces.jsonl"
            with out_file.open("a", encoding="utf-8") as fh:
                fh.write("\n".join(out_rows) + "\n")
        manifest["version"] = 1
        manifest["files"] = files_meta
        manifest["seen_ids"] = seen_list[-5000:]
        manifest["distilled_total"] = distilled_total
        manifest["updated_at"] = datetime.now(timezone.utc).isoformat()
        tmp = manifest_path.with_name(f".{manifest_path.name}.tmp.{os.getpid()}")
        tmp.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, manifest_path)

    return {
        "ok": True,
        "distilled_total": distilled_total,
        "new_distilled": new_distilled,
        "files_scanned": files_scanned,
    }


def main() -> int:
    ap = argparse.ArgumentParser(
        prog="wm_distiller",
        description="Opt-in $0 local CPU distillation helper via valkyrie-m4-engine.",
    )
    ap.add_argument("--file", "-f", default=None, help="Input file path (reads stdin if omitted)")
    ap.add_argument("--query", "-q", default="", help="Targeted query or distillation instruction")
    ap.add_argument("--track", default="", help="Current track slug for isolation check")
    ap.add_argument("--distill", action="store_true", help="Enable $0 local CPU distillation (opt-in)")
    ap.add_argument("--force-distill", action="store_true", help="Bypass thermal guard (>=85C / HOT)")
    ap.add_argument("--timeout", type=float, default=None, help="Bounded timeout in seconds (default 12.0)")
    ap.add_argument("--weights", default=None, help="Override TM7B weights path")
    ap.add_argument("--json", action="store_true", help="Emit structured JSON output")
    args = ap.parse_args()

    if args.file:
        p = Path(args.file).expanduser()
        if not p.is_file():
            err_res = {
                "ok": False,
                "fallback": True,
                "distiller_status": "file_not_found",
                "error": f"file not found: {p}",
            }
            if args.json:
                print(json.dumps(err_res, indent=2))
            else:
                sys.stderr.write(f"wm_distiller: file not found: {p}\n")
            return 1
        text = p.read_text(encoding="utf-8", errors="replace")
        src = p.name
    else:
        text = sys.stdin.read() if not sys.stdin.isatty() else ""
        src = "stdin"

    res = distill_context(
        text,
        query=args.query,
        source=src,
        track=args.track,
        enable=bool(args.distill),
        force_distill=bool(args.force_distill),
        timeout_s=args.timeout,
        weights=args.weights,
    )

    if args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    if res.get("ok"):
        print(
            f"[wm_distiller | status={res['distiller_status']} | transport={res.get('transport')} | "
            f"{res.get('utf8_bytes')} B | {res.get('elapsed_ms')} ms]"
        )
        print(json.dumps(res["data"], indent=2, ensure_ascii=False))
    else:
        print(
            f"[wm_distiller | fallback=True | status={res['distiller_status']} | {res.get('error', '')}]"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
