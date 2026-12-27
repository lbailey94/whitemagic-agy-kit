#!/usr/bin/env python3
"""braid_oracle — Braid v3.3 Phase 1 Opt-In Model-Agnostic BraidOracle Shim.

Strictly opt-in behind ``WM_BRAID_ORACLE_ENABLE=1`` (default OFF = ``0``:
100% zero behavior change and zero trace side effects when unset or ``0``).

Provides:
- Model-agnostic ``BraidOracle`` protocol (``weave``, ``shadow_crystal_update``,
  ``diff_reconcile``) with a deterministic $0 (zero marginal cost) local CPU
  fallback backend (pure Python stdlib, always armed).
- Privacy & secret redaction engine (``wm-redact/1.0``) scrubbing home paths,
  credentials/keys/tokens, and email/IP PII before digesting or logging.
- Deterministic verifier scorer (``deterministic_verifier_score``) enforcing
  schema, byte budgets, sibling-track isolation, strict NO-CLAUDE policy,
  CPR integrity, and redaction completeness.
- Versioned JSONL distillation trace logger strictly conforming to
  ``braid_oracle_trace.schema.json`` (0600 perms, ``fcntl.flock`` append).
- Grok 4.7 teacher adapter stub/hook (``wm-grok-fleet`` / ``cursor-agent``,
  strictly NO-CLAUDE, zero-tool presets) degrading cleanly to the deterministic
  $0 CPU fallback when offline, disabled, budget-blocked, or failing.
"""

from __future__ import annotations

import argparse
import fcntl
import glob
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol, runtime_checkable

SCHEMA_VERSION = "braid-oracle-trace/1.0"
REDACTION_VERSION = "wm-redact/1.0"

DEFAULT_DAILY_USD_CAP = 3.00
HARD_DAILY_USD_CAP = 3.00
DEFAULT_TEACHER_TIMEOUT_S = 25.0
MAX_TEACHER_TIMEOUT_S = 45.0
DEFAULT_LOCAL_TIMEOUT_S = 12.0

WEAVE_MAX_BYTES = 2048
SHADOW_MAX_BYTES = 1600
DIFF_MAX_BYTES = 8500
DIFF_CPR_MAX_BYTES = 600
OLLAMA_TESTIMONY_MAX_BYTES = 1600
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_OLLAMA_MODEL = "gemma3:1b"
OLLAMA_NUM_CTX = 2048
OLLAMA_NUM_PREDICT = 256

LOCAL_GATE_THERMAL_TRIP_C = 85.0
LOCAL_GATE_THERMAL_REARM_C = 80.0
LOCAL_GATE_THERMAL_COOLDOWN_S = 60.0
LOCAL_GATE_PSI_MEM_SOME_MAX = 5.0
LOCAL_GATE_PSI_MEM_FULL_MAX = 1.0
LOCAL_GATE_PSI_IO_SOME_MAX = 25.0
LOCAL_GATE_PSI_IO_FULL_MAX = 15.0
LOCAL_GATE_MEM_AVAIL_MIN_MIB = 3072.0

# Strict NO-CLAUDE policy regex (matches schema `not.pattern: [Cc][Ll][Aa][Uu][Dd][Ee]`)
FORBIDDEN_MODEL_RE = re.compile(r"claude|anthropic", re.IGNORECASE)
APPROVED_GROK_MODEL_RE = re.compile(
    r"^(?:cursor-)?grok-\d+\.\d+(?:-(?:low|medium|high|xhigh))?(?:-fast)?$"
)
APPROVED_LOCAL_MODEL_IDS = frozenset(
    {"deterministic-cpu-v1", "muninn-v3", "valkyrie-m4", "gemma3:1b"}
)
ALLOWED_TEACHER_PRESETS = ("synthesis", "fast", "dataset")
GROK_SHORTHAND_TO_MODEL = {
    "low": "grok-4.7-low",
    "medium": "grok-4.7-medium",
    "high": "grok-4.7-high",
    "xhigh": "grok-4.7-xhigh",
    "low-fast": "grok-4.7-low-fast",
    "medium-fast": "grok-4.7-medium-fast",
    "high-fast": "grok-4.7-high-fast",
}

VALID_BACKENDS = frozenset(
    {"grok_4_7_teacher", "muninn_v3", "valkyrie_m4", "ollama_local", "deterministic_cpu"}
)
VALID_OPERATIONS = frozenset({"weave", "shadow_crystal_update", "diff_reconcile"})
VALID_THERMAL_REGIMES = frozenset({"COOL", "WARM", "HOT", "CRITICAL", "UNKNOWN"})
VALID_REDACTED_CATEGORIES = frozenset(
    {
        "home_dir",
        "api_key",
        "bearer_token",
        "csrf_token",
        "hmac_key",
        "ssh_key",
        "aws_credential",
        "email_or_ip",
    }
)

_SLUG_CLEAN_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_GIT_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_SPECIAL_TOKENS = ("[BOS]", "[EOS]", "[PAD]", "[CPR_SEAL]")

# Redaction patterns ordered from most specific to general
_SSH_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.MULTILINE,
)
_AWS_KEY_ID_RE = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
_AWS_SECRET_RE = re.compile(
    r"(?i)(aws_secret_access_key\s*[:=]\s*['\"]?)([A-Za-z0-9/+=]{20,})(['\"]?)"
)
_CSRF_RE = re.compile(
    r"(?i)(\b(?:ANTIGRAVITY_CSRF_TOKEN|X-CSRF-Token|CSRF_TOKEN)\b\s*[:=]\s*['\"]?)([A-Za-z0-9._~+/=-]{8,})(['\"]?)"
)
_HMAC_RE = re.compile(
    r"(?i)(\b(?:WM_CONFINEMENT_SIGNING_KEY|WM_CPR_HMAC_KEY|HMAC_SECRET|SIGNING_KEY)\b\s*[:=]\s*['\"]?)([A-Za-z0-9._~+/=-]{8,})(['\"]?)"
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_API_KEY_RE = re.compile(
    r"\b(?:sk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{20,}|"
    r"ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"xai-[A-Za-z0-9_-]{16,}|glpat-[A-Za-z0-9_-]{16,})\b"
)
_GENERIC_HOME_RE = re.compile(r"(?:/home/[a-zA-Z0-9._-]+|/Users/[a-zA-Z0-9._-]+)")
_EMAIL_RE = re.compile(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b")
_IPV4_RE = re.compile(
    r"\b(?:(?:25[0-5]|2[0-4]\d|[01]?\d\d?)\.){3}(?:25[0-5]|2[0-4]\d|[01]?\d\d?)\b"
)
_SAFE_LOOPBACK_IPS = frozenset({"127.0.0.1", "0.0.0.0"})


# ---------------------------------------------------------------------------
# Gate, paths, model & thermal helpers
# ---------------------------------------------------------------------------


def is_oracle_enabled(enable: bool | None = None) -> bool:
    """Strict opt-in gate: OFF by default unless enable=True or WM_BRAID_ORACLE_ENABLE=1."""
    if enable is not None:
        return bool(enable)
    val = os.environ.get("WM_BRAID_ORACLE_ENABLE", "0").strip().lower()
    return val in ("1", "true", "yes")


def default_schema_path() -> Path:
    repo_schema = Path(__file__).resolve().parent.parent / "schemas" / "braid_oracle_trace.schema.json"
    if repo_schema.is_file():
        return repo_schema
    share_schema = (
        Path.home() / ".local" / "share" / "whitemagic" / "schemas" / "braid_oracle_trace.schema.json"
    )
    return share_schema


def resolve_trace_dir(trace_dir: str | Path | None = None) -> Path:
    if trace_dir is not None and str(trace_dir).strip():
        return Path(str(trace_dir)).expanduser()
    env_dir = os.environ.get("WM_BRAID_ORACLE_TRACE_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".local" / "share" / "whitemagic" / "braid_oracle" / "traces" / "v1"


def is_allowed_model(model_id: str) -> bool:
    """Enforce strict NO-CLAUDE policy and approved model manifest."""
    cand = (model_id or "").strip()
    if not cand or len(cand) > 128:
        return False
    if FORBIDDEN_MODEL_RE.search(cand):
        return False
    if cand in APPROVED_LOCAL_MODEL_IDS:
        return True
    if APPROVED_GROK_MODEL_RE.match(cand):
        return True
    if cand.startswith(("muninn", "valkyrie")) and not FORBIDDEN_MODEL_RE.search(cand):
        return True
    return False


def normalize_grok_model(model: str | None) -> str:
    raw = (model or os.environ.get("WM_BRAID_ORACLE_TEACHER_MODEL") or "grok-4.7-medium").strip()
    if FORBIDDEN_MODEL_RE.search(raw):
        return raw  # Preserve so gate explicitly catches & rejects it
    return GROK_SHORTHAND_TO_MODEL.get(raw, raw)


def read_local_thermal_info(thermal_glob: str | None = None) -> dict[str, Any]:
    """Read local thermal sensors without heavy external processes."""
    env_regime = os.environ.get("WM_THERMAL_REGIME", "").strip().upper()
    if env_regime in VALID_THERMAL_REGIMES and not thermal_glob and not os.environ.get("WM_THERMAL_GLOB"):
        return {
            "regime": env_regime,
            "max_temp_c": 90.0 if env_regime == "HOT" else (96.0 if env_regime == "CRITICAL" else None),
            "sensor_count": 0,
            "allow_bg_distill": env_regime not in ("HOT", "CRITICAL"),
        }

    tglob = thermal_glob or os.environ.get("WM_THERMAL_GLOB") or "/sys/class/thermal/thermal_zone*/temp"
    temps: list[float] = []
    for p in sorted(glob.glob(tglob)):
        try:
            raw = float(Path(p).read_text(encoding="utf-8").strip())
            temp_c = raw / 1000.0 if raw > 200.0 else raw
            if 20.0 <= temp_c <= 120.0:
                temps.append(temp_c)
        except Exception:
            continue

    if not temps:
        return {
            "regime": "UNKNOWN",
            "max_temp_c": None,
            "sensor_count": 0,
            "allow_bg_distill": True,
        }

    max_temp = round(max(temps), 1)
    if max_temp >= 95.0:
        regime = "CRITICAL"
    elif max_temp >= 85.0:
        regime = "HOT"
    elif max_temp >= 72.0:
        regime = "WARM"
    else:
        regime = "COOL"
    return {
        "regime": regime,
        "max_temp_c": max_temp,
        "sensor_count": len(temps),
        "allow_bg_distill": regime not in ("HOT", "CRITICAL"),
    }


def _parse_psi_file(path: Path) -> dict[str, dict[str, float]] | None:
    """Parse /proc/pressure/{memory,io} in pure stdlib (<0.1ms)."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    out: dict[str, dict[str, float]] = {}
    for line in text.splitlines():
        parts = line.split()
        if not parts or parts[0] not in ("some", "full"):
            continue
        bucket: dict[str, float] = {}
        for tok in parts[1:]:
            if "=" not in tok:
                continue
            k, v = tok.split("=", 1)
            try:
                bucket[k] = float(v)
            except ValueError:
                continue
        out[parts[0]] = bucket
    return out


def _read_mem_available_mib(meminfo_path: Path) -> float | None:
    """Read MemAvailable in MiB from /proc/meminfo without external calls."""
    try:
        text = meminfo_path.read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("MemAvailable:"):
            parts = line.split()
            if len(parts) >= 2:
                try:
                    return round(float(parts[1]) / 1024.0, 2)
                except ValueError:
                    return None
    return None


def _default_vitals_path() -> Path | None:
    env_p = os.environ.get("WM_LAKSHMI_VITALS_PATH", "").strip()
    if env_p:
        return Path(env_p).expanduser()
    for cand in (
        Path.home() / ".cache" / "wm-handoff" / "vitals.json",
        Path.home() / ".local" / "share" / "whitemagic" / "vitals.json",
    ):
        if cand.is_file():
            return cand
    return None


def _default_thermal_state_path() -> Path:
    env_p = os.environ.get("WM_BRAID_ORACLE_THERMAL_STATE", "").strip()
    if env_p:
        return Path(env_p).expanduser()
    return Path.home() / ".cache" / "wm-handoff" / "braid_oracle_thermal_gate.json"


def _read_thermal_gate_state(path: Path) -> dict[str, Any]:
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {"tripped": False, "tripped_at": 0.0, "max_temp_c": None}


def _write_thermal_gate_state(path: Path, state: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
    except Exception:
        pass


def _check_local_inference_gate(
    *,
    thermal_glob: str | None = None,
    psi_mem_path: str | Path = "/proc/pressure/memory",
    psi_io_path: str | Path = "/proc/pressure/io",
    meminfo_path: str | Path = "/proc/meminfo",
    vitals_path: str | Path | None = None,
    thermal_state_path: str | Path | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Pure-stdlib <2ms pre-flight gate before waking on-demand local inference.

    Rejects cleanly (flipping caller to deterministic_cpu) on:
    - thermal >= 85.0C (with <80.0C re-arm hysteresis or 60s cooldown) -> thermal_gate
    - Linux PSI memory some>=5.0 or full>=1.0 -> psi_mem_gate
    - Linux PSI IO some>=25.0 or full>=15.0 -> psi_io_gate
    - MemAvailable < 3072 MiB -> mem_avail_gate
    - Lakshmi vitals.json regime in ("stressed", "critical") -> lakshmi_gate
    """
    t0 = time.perf_counter()
    now = float(now_ts) if now_ts is not None else time.time()

    # 1. Thermal + hysteresis check
    thermal = read_local_thermal_info(thermal_glob=thermal_glob)
    max_temp_c = thermal.get("max_temp_c")
    state_p = Path(thermal_state_path).expanduser() if thermal_state_path else _default_thermal_state_path()
    state = _read_thermal_gate_state(state_p)
    tripped = bool(state.get("tripped", False))
    tripped_at = float(state.get("tripped_at") or 0.0)

    if thermal.get("regime") in ("HOT", "CRITICAL") or (
        max_temp_c is not None and float(max_temp_c) >= LOCAL_GATE_THERMAL_TRIP_C
    ):
        _write_thermal_gate_state(
            state_p,
            {"tripped": True, "tripped_at": now, "max_temp_c": max_temp_c},
        )
        return {
            "ok": False,
            "fallback_reason": "thermal_gate",
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "thermal": thermal,
        }

    if tripped:
        rearm_by_temp = max_temp_c is not None and float(max_temp_c) < LOCAL_GATE_THERMAL_REARM_C
        rearm_by_cooldown = (now - tripped_at) >= LOCAL_GATE_THERMAL_COOLDOWN_S and (
            max_temp_c is None or float(max_temp_c) < LOCAL_GATE_THERMAL_TRIP_C
        )
        if rearm_by_temp or rearm_by_cooldown:
            _write_thermal_gate_state(
                state_p,
                {"tripped": False, "tripped_at": 0.0, "max_temp_c": max_temp_c},
            )
        else:
            return {
                "ok": False,
                "fallback_reason": "thermal_gate",
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                "thermal": thermal,
                "hysteresis_latched": True,
            }

    # 2. Linux PSI memory
    psi_mem = _parse_psi_file(Path(psi_mem_path))
    if psi_mem is not None:
        mem_some = float(psi_mem.get("some", {}).get("avg10", 0.0))
        mem_full = float(psi_mem.get("full", {}).get("avg10", 0.0))
        if mem_some >= LOCAL_GATE_PSI_MEM_SOME_MAX or mem_full >= LOCAL_GATE_PSI_MEM_FULL_MAX:
            return {
                "ok": False,
                "fallback_reason": "psi_mem_gate",
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                "psi_mem": psi_mem,
            }

    # 3. Linux PSI IO
    psi_io = _parse_psi_file(Path(psi_io_path))
    if psi_io is not None:
        io_some = float(psi_io.get("some", {}).get("avg10", 0.0))
        io_full = float(psi_io.get("full", {}).get("avg10", 0.0))
        if io_some >= LOCAL_GATE_PSI_IO_SOME_MAX or io_full >= LOCAL_GATE_PSI_IO_FULL_MAX:
            return {
                "ok": False,
                "fallback_reason": "psi_io_gate",
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                "psi_io": psi_io,
            }

    # 4. MemAvailable >= 3072 MiB
    mem_avail_mib = _read_mem_available_mib(Path(meminfo_path))
    if mem_avail_mib is not None and mem_avail_mib < LOCAL_GATE_MEM_AVAIL_MIN_MIB:
        return {
            "ok": False,
            "fallback_reason": "mem_avail_gate",
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "mem_avail_mib": mem_avail_mib,
        }

    # 5. Lakshmi vitals.json advisory regime check (respects WM_ACTUATION=0)
    vp = Path(vitals_path).expanduser() if vitals_path else _default_vitals_path()
    lakshmi_regime = "unknown"
    if vp is not None and vp.is_file():
        try:
            vdata = json.loads(vp.read_text(encoding="utf-8"))
            if isinstance(vdata, dict):
                lakshmi_regime = str(vdata.get("regime") or "unknown").strip().lower()
                if lakshmi_regime in ("stressed", "critical"):
                    return {
                        "ok": False,
                        "fallback_reason": "lakshmi_gate",
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                        "lakshmi_regime": lakshmi_regime,
                    }
        except Exception:
            pass

    return {
        "ok": True,
        "fallback_reason": None,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        "thermal": thermal,
        "psi_mem": psi_mem,
        "psi_io": psi_io,
        "mem_avail_mib": mem_avail_mib,
        "lakshmi_regime": lakshmi_regime,
    }


def _sanitize_track(track: str, fallback: str = "default") -> str:
    cleaned = _SLUG_CLEAN_RE.sub("_", (track or "").strip()).strip("._-")
    if not cleaned:
        cleaned = fallback
    return cleaned[:128]


def _sanitize_conv_id(conv_id: str) -> str:
    cleaned = _SLUG_CLEAN_RE.sub("_", (conv_id or "").strip())
    return cleaned[:64]


def _sanitize_siblings(siblings: Iterable[Any] | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in siblings or ():
        raw = item.get("track") if isinstance(item, dict) else item
        s = _SLUG_CLEAN_RE.sub("_", str(raw or "").strip())[:128]
        if s and s not in seen:
            seen.add(s)
            out.append(s)
        if len(out) >= 64:
            break
    return out


def _est_tokens(utf8_bytes: int) -> int:
    if utf8_bytes <= 0:
        return 0
    return max(1, (utf8_bytes + 3) // 4)


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# Privacy & secret redaction (wm-redact/1.0)
# ---------------------------------------------------------------------------


def redact_text(text: str, *, home_dir: str | None = None) -> tuple[str, dict[str, Any]]:
    """Scrub home paths, credentials, tokens, keys, and email/IP PII (wm-redact/1.0)."""
    if not text:
        return "", {"redaction_count": 0, "redacted_categories": [], "pii_scrubbed": True}

    out = text
    count = 0
    cats: set[str] = set()

    def _sub(pattern: re.Pattern[str], repl: Any, category: str) -> None:
        nonlocal out, count
        out, n = pattern.subn(repl, out)
        if n > 0:
            count += n
            cats.add(category)

    _sub(_SSH_KEY_RE, "[REDACTED:ssh_key]", "ssh_key")
    _sub(_AWS_KEY_ID_RE, "[REDACTED:aws_credential]", "aws_credential")
    _sub(_AWS_SECRET_RE, r"\1[REDACTED:aws_credential]\3", "aws_credential")
    _sub(_CSRF_RE, r"\1[REDACTED:csrf_token]\3", "csrf_token")
    _sub(_HMAC_RE, r"\1[REDACTED:hmac_key]\3", "hmac_key")
    _sub(_BEARER_RE, "Bearer [REDACTED:bearer_token]", "bearer_token")
    _sub(_JWT_RE, "[REDACTED:bearer_token]", "bearer_token")
    _sub(_API_KEY_RE, "[REDACTED:api_key]", "api_key")

    home_val = (home_dir if home_dir is not None else str(Path.home())).rstrip("/")
    if home_val and home_val != "/" and home_val in out:
        home_re = re.compile(re.escape(home_val) + r"(?=/|\b|[\s'\"`:;,\)\]])")
        out, n = home_re.subn("~", out)
        if n > 0:
            count += n
            cats.add("home_dir")
    _sub(_GENERIC_HOME_RE, "~", "home_dir")

    _sub(_EMAIL_RE, "[REDACTED:email_or_ip]", "email_or_ip")

    def _ip_repl(match: re.Match[str]) -> str:
        nonlocal count
        ip = match.group(0)
        if ip in _SAFE_LOOPBACK_IPS:
            return ip
        count += 1
        cats.add("email_or_ip")
        return "[REDACTED:email_or_ip]"

    out = _IPV4_RE.sub(_ip_repl, out)

    return out, {
        "redaction_count": count,
        "redacted_categories": sorted(cats),
        "pii_scrubbed": True,
    }


def redact_structure(obj: Any, *, home_dir: str | None = None) -> tuple[Any, dict[str, Any]]:
    """Recursively redact all string values in nested dicts/lists."""
    total_count = 0
    cats: set[str] = set()

    def _walk(node: Any) -> Any:
        nonlocal total_count
        if isinstance(node, str):
            red, meta = redact_text(node, home_dir=home_dir)
            total_count += meta["redaction_count"]
            cats.update(meta["redacted_categories"])
            return red
        if isinstance(node, list):
            return [_walk(v) for v in node]
        if isinstance(node, tuple):
            return [_walk(v) for v in node]
        if isinstance(node, dict):
            res: dict[str, Any] = {}
            for k, v in node.items():
                rk = _walk(str(k)) if isinstance(k, str) else k
                res[rk] = _walk(v)
            return res
        return node

    redacted_obj = _walk(obj)
    return redacted_obj, {
        "redaction_count": total_count,
        "redacted_categories": sorted(cats),
        "pii_scrubbed": True,
    }


def find_unredacted_secrets(text: str, *, home_dir: str | None = None) -> list[str]:
    """Secondary scan verifying no raw secrets or home paths survived redaction."""
    if not text:
        return []
    hits: list[str] = []
    if _SSH_KEY_RE.search(text):
        hits.append("ssh_key")
    for m in _AWS_SECRET_RE.finditer(text):
        if not m.group(2).startswith("[REDACTED:"):
            hits.append("aws_credential")
            break
    if _AWS_KEY_ID_RE.search(text):
        hits.append("aws_credential")
    for m in _CSRF_RE.finditer(text):
        if not m.group(2).startswith("[REDACTED:"):
            hits.append("csrf_token")
            break
    for m in _HMAC_RE.finditer(text):
        if not m.group(2).startswith("[REDACTED:"):
            hits.append("hmac_key")
            break
    for m in _BEARER_RE.finditer(text):
        if "[REDACTED:bearer_token]" not in m.group(0):
            hits.append("bearer_token")
            break
    if _JWT_RE.search(text):
        hits.append("bearer_token")
    if _API_KEY_RE.search(text):
        hits.append("api_key")
    home_val = (home_dir if home_dir is not None else str(Path.home())).rstrip("/")
    if (home_val and home_val != "/" and re.search(re.escape(home_val) + r"(?=/|\b)", text)) or _GENERIC_HOME_RE.search(text):
        hits.append("home_dir")
    if _EMAIL_RE.search(text):
        hits.append("email_or_ip")
    return sorted(set(hits))


# ---------------------------------------------------------------------------
# Request / Result Contracts & Protocol
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class WeaveRequest:
    track: str
    conv_id: str = ""
    pool_seq: int = 0
    handoffs: list[Any] = field(default_factory=list)
    discoveries: list[Any] = field(default_factory=list)
    idle_watches: list[Any] = field(default_factory=list)
    spine_sha256: str = ""
    mission: str = ""
    sibling_tracks: list[str] = field(default_factory=list)
    git_head_sha: str = ""
    cpr_refs: list[str] = field(default_factory=list)
    max_output_bytes: int = WEAVE_MAX_BYTES


@dataclass(slots=True)
class ShadowCrystalRequest:
    track: str
    conv_id: str = ""
    pool_seq: int = 0
    transcript_steps: list[str] = field(default_factory=list)
    transcript_tail: str = ""
    invariants: Any = field(default_factory=dict)
    sibling_tracks: list[str] = field(default_factory=list)
    spine_sha256: str = ""
    git_head_sha: str = ""
    cpr_refs: list[str] = field(default_factory=list)
    max_output_bytes: int = SHADOW_MAX_BYTES


@dataclass(slots=True)
class DiffReconcileRequest:
    track: str
    conv_id: str = ""
    pool_seq: int = 0
    branch_deltas: list[Any] = field(default_factory=list)
    invariant_conflicts: list[Any] = field(default_factory=list)
    git_diff_stat: str = ""
    git_diff_hunks: str = ""
    cpr_receipts: list[Any] = field(default_factory=list)
    sibling_tracks: list[str] = field(default_factory=list)
    spine_sha256: str = ""
    merkle_root_sha256: str = ""
    git_head_sha: str = ""
    cpr_refs: list[str] = field(default_factory=list)
    max_output_bytes: int = DIFF_MAX_BYTES
    max_cpr_bytes: int = DIFF_CPR_MAX_BYTES


@dataclass(slots=True)
class OracleResult:
    ok: bool
    operation: str
    backend: str
    model_id: str
    status: str
    payload: dict[str, Any]
    utf8_bytes: int
    fallback_used: bool
    fallback_reason: str | None
    trace_id: str
    trace_path: str | None
    verifier_score: dict[str, Any]
    privacy_redaction: dict[str, Any]
    latency_ms: dict[str, float]
    token_counts: dict[str, Any]
    cost_usd: float = 0.0
    error: str | None = None
    prov: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out = {
            "ok": self.ok,
            "operation": self.operation,
            "backend": self.backend,
            "model_id": self.model_id,
            "status": self.status,
            "payload": self.payload,
            "utf8_bytes": self.utf8_bytes,
            "fallback_used": self.fallback_used,
            "fallback_reason": self.fallback_reason,
            "trace_id": self.trace_id,
            "trace_path": self.trace_path,
            "verifier_score": self.verifier_score,
            "privacy_redaction": self.privacy_redaction,
            "latency_ms": self.latency_ms,
            "token_counts": self.token_counts,
            "cost_usd": self.cost_usd,
            "error": self.error,
        }
        if self.prov is not None:
            out["prov"] = self.prov
        return out


@runtime_checkable
class BraidOracle(Protocol):
    def weave(self, req: WeaveRequest) -> OracleResult: ...
    def shadow_crystal_update(self, req: ShadowCrystalRequest) -> OracleResult: ...
    def diff_reconcile(self, req: DiffReconcileRequest) -> OracleResult: ...


# ---------------------------------------------------------------------------
# Payload Schema / Budget Helpers & Deterministic $0 CPU Backend
# ---------------------------------------------------------------------------


def _clip_utf8(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    if max_bytes <= 3:
        return raw[:max_bytes].decode("utf-8", errors="ignore")
    clipped = raw[: max_bytes - 3].decode("utf-8", errors="ignore")
    return clipped.rstrip() + "..."


def _fit_list_budget(
    build_fn: Callable[[list[list[str]]], dict[str, Any]],
    lists: list[list[str]],
    max_bytes: int,
) -> dict[str, Any]:
    """Deterministically trim list items until serialized JSON fits max_bytes."""
    working = [list(lst) for lst in lists]
    payload = build_fn(working)
    while len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) > max_bytes:
        longest_idx = max(range(len(working)), key=lambda i: len(working[i]), default=-1)
        if longest_idx < 0 or not working[longest_idx]:
            break
        working[longest_idx].pop()
        payload = build_fn(working)
    return payload


def _item_text(item: Any, cap: int = 160) -> str:
    if isinstance(item, dict):
        summary = (
            item.get("summary")
            or item.get("fact")
            or item.get("message")
            or item.get("title")
            or item.get("mission")
            or item.get("conflict")
            or item.get("key")
            or json.dumps(item, ensure_ascii=False, sort_keys=True)
        )
        prefix = str(item.get("cid") or item.get("track") or item.get("id") or "").strip()
        txt = f"[{prefix}] {summary}" if prefix and prefix not in str(summary) else str(summary)
    else:
        txt = str(item)
    return _clip_utf8(re.sub(r"\s+", " ", txt).strip(), cap)


def _extract_cid(item: Any) -> str:
    if isinstance(item, dict):
        for k in ("cid", "target_cid", "conv_id", "session_id"):
            val = str(item.get(k) or "").strip()
            if val:
                return val[:64]
    m = re.search(r"\b([0-9a-f]{8}(?:-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})?)\b", str(item))
    return m.group(1) if m else ""


class DeterministicCpuBackend:
    """Tier-0 $0 deterministic local CPU backend (zero external calls, <25 ms)."""

    backend_name = "deterministic_cpu"
    model_id = "deterministic-cpu-v1"
    preset = "deterministic"

    def weave(self, req: WeaveRequest) -> dict[str, Any]:
        max_b = max(64, min(int(req.max_output_bytes), WEAVE_MAX_BYTES))
        priority_actions: list[str] = []
        blockers: list[str] = []
        cids: list[str] = []
        seen_cids: set[str] = set()

        def _add_cid(c: str) -> None:
            if c and c not in seen_cids:
                seen_cids.add(c)
                cids.append(c)

        for item in req.handoffs:
            _add_cid(_extract_cid(item))
            line = _item_text(item, 150)
            if not line:
                continue
            low = line.lower()
            if any(w in low for w in ("blocker", "blocked", "unlanded", "fail", "error")):
                blockers.append(line)
            else:
                priority_actions.append(line)

        for item in req.discoveries:
            _add_cid(_extract_cid(item))
            line = _item_text(item, 140)
            if not line:
                continue
            kind = str(item.get("kind") or "").lower() if isinstance(item, dict) else ""
            if kind == "blocker" or "blocker" in line.lower():
                blockers.append(line)
            else:
                priority_actions.append(line)

        for item in req.idle_watches:
            _add_cid(_extract_cid(item))
            line = _item_text(item, 120)
            if line:
                priority_actions.append(f"wake:{line}")

        if not priority_actions and req.mission.strip():
            priority_actions.append(_clip_utf8(f"Resume mission: {req.mission.strip()}", 150))

        spine_ref = req.spine_sha256.strip()
        mission_snip = _clip_utf8(re.sub(r"\s+", " ", req.mission.strip()), 180)
        brief_parts = [f"track={req.track}"]
        if mission_snip:
            brief_parts.append(f"mission={mission_snip}")
        brief_parts.append(f"actions={len(priority_actions)} blockers={len(blockers)} cids={len(cids)}")
        wake_brief = _clip_utf8(" | ".join(brief_parts), 360)

        def _build(lsts: list[list[str]]) -> dict[str, Any]:
            pa, bl, tc = lsts
            return {
                "priority_actions": pa,
                "blockers": bl,
                "target_cids": tc,
                "wake_brief": wake_brief,
                "spine_sha_ref": spine_ref,
            }

        payload = _fit_list_budget(_build, [priority_actions[:8], blockers[:6], cids[:12]], max_b)
        if len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) > max_b:
            payload["wake_brief"] = _clip_utf8(f"track={req.track} actions={len(payload['priority_actions'])}", 96)
        return payload

    def shadow_crystal_update(self, req: ShadowCrystalRequest) -> dict[str, Any]:
        max_b = max(64, min(int(req.max_output_bytes), SHADOW_MAX_BYTES))
        steps: list[str] = []
        for s in req.transcript_steps:
            t = re.sub(r"\s+", " ", str(s or "")).strip()
            if t:
                steps.append(t)
        if req.transcript_tail.strip():
            for ln in req.transcript_tail.splitlines():
                t = re.sub(r"\s+", " ", ln).strip()
                if t:
                    steps.append(t)

        goal = ""
        if isinstance(req.invariants, dict):
            for k in ("goal", "mission", "objective"):
                v = req.invariants.get(k)
                val = v.get("value") if isinstance(v, dict) else v
                if isinstance(val, str) and val.strip():
                    goal = _clip_utf8(val.strip(), 180)
                    break
        if not goal:
            goal = f"Continue track {req.track}" + (f" (pool {req.pool_seq})" if req.pool_seq else "")

        completed: list[str] = []
        next_actions: list[str] = []
        blockers: list[str] = []
        for st in steps[-16:]:
            if "[GENERIC]" in st and ("Created At:" in st or "Completed At:" in st):
                continue
            if re.match(r"^\s*(?:-\s*)?(?:\[GENERIC\]\s*)?(?:Created At:|Completed At:)\s*", st, re.IGNORECASE):
                continue
            low = st.lower()
            clipped = _clip_utf8(st, 150)
            if any(w in low for w in ("blocker", "blocked", "failed", "error:", "exception")):
                if clipped not in blockers:
                    blockers.append(clipped)
            elif any(w in low for w in ("next:", "todo", "pending", "remaining", "follow-up")):
                if clipped not in next_actions:
                    next_actions.append(clipped)
            else:
                if clipped not in completed:
                    completed.append(clipped)

        if not next_actions:
            next_actions.append(f"Resume {req.track} from LATEST_TURN0_CRYSTAL.md")

        def _build(lsts: list[list[str]]) -> dict[str, Any]:
            comp, nxt, blk = lsts
            return {
                "goal": goal,
                "completed": comp,
                "next_actions": nxt,
                "blockers": blk,
            }

        return _fit_list_budget(_build, [completed[-6:], next_actions[:5], blockers[:4]], max_b)

    def diff_reconcile(self, req: DiffReconcileRequest) -> dict[str, Any]:
        max_b = max(64, min(int(req.max_output_bytes), DIFF_MAX_BYTES))
        max_cpr = max(64, min(int(req.max_cpr_bytes), DIFF_CPR_MAX_BYTES))

        resolved: list[str] = []
        unresolved: list[str] = []
        patch_order: list[str] = []

        for delta in req.branch_deltas:
            txt = _item_text(delta, 180)
            if txt:
                patch_order.append(txt)

        for conf in req.invariant_conflicts:
            txt = _item_text(conf, 180)
            if not txt:
                continue
            if isinstance(conf, dict) and conf.get("resolved") is True:
                resolved.append(txt)
            else:
                unresolved.append(txt)

        if not patch_order and req.git_diff_stat.strip():
            for ln in req.git_diff_stat.strip().splitlines()[:8]:
                s = ln.strip()
                if s and "|" in s:
                    patch_order.append(_clip_utf8(s, 140))

        rcpt_digests: list[str] = []
        for rcpt in req.cpr_receipts[:6]:
            if isinstance(rcpt, dict):
                d = str(rcpt.get("crystal_sha256") or rcpt.get("receipt_sha256") or rcpt.get("bundle_sha256") or "").strip()
                if d:
                    rcpt_digests.append(d[:16])
            elif str(rcpt).strip():
                rcpt_digests.append(str(rcpt).strip()[:24])

        mission_txt = (
            f"track={req.track} | deltas={len(req.branch_deltas)} | "
            f"resolved={len(resolved)} | conflicts={len(unresolved)}"
        )
        if req.merkle_root_sha256:
            mission_txt += f" | merkle={req.merkle_root_sha256[:12]}"
        converged_mission = _clip_utf8(mission_txt, 260)

        cpr_parts = [f"[CPR|braid-oracle|track={req.track}|backend=deterministic_cpu"]
        if req.git_head_sha:
            cpr_parts.append(f"head={req.git_head_sha[:12]}")
        if rcpt_digests:
            cpr_parts.append("rcpts=" + ",".join(rcpt_digests[:3]))
        cpr_parts.append(f"resolved={len(resolved)} conflicts={len(unresolved)}]")
        cpr_pointer = _clip_utf8(" ".join(cpr_parts), max_cpr)

        def _build(lsts: list[list[str]]) -> dict[str, Any]:
            res_l, unres_l, ord_l = lsts
            return {
                "resolved_invariants": res_l,
                "unresolved_conflicts": unres_l,
                "patch_order": ord_l,
                "converged_mission": converged_mission,
                "cpr_pointer": cpr_pointer,
            }

        return _fit_list_budget(_build, [resolved[:16], unresolved[:16], patch_order[:16]], max_b)


# ---------------------------------------------------------------------------
# Output validation & Deterministic Verifier Score
# ---------------------------------------------------------------------------


def _strip_special_tokens(text: str) -> str:
    out = text or ""
    for tok in _SPECIAL_TOKENS:
        out = out.replace(tok, "")
    return out


def extract_json_object(raw_text: str) -> dict[str, Any] | None:
    cleaned = _strip_special_tokens(raw_text)
    if "[AST]" in cleaned:
        cleaned = cleaned.rsplit("[AST]", 1)[-1]
    cleaned = re.sub(r"^\s*```(?:json)?\s*", "", cleaned.strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```\s*$", "", cleaned).strip()
    decoder = json.JSONDecoder()
    idx = 0
    while idx < len(cleaned):
        brace = cleaned.find("{", idx)
        if brace < 0:
            break
        try:
            obj, _ = decoder.raw_decode(cleaned[brace:])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        idx = brace + 1
    return None


def validate_operation_payload(operation: str, payload: Any) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    if not isinstance(payload, dict):
        return False, ["payload must be a JSON object"]

    if operation == "weave":
        for k in ("priority_actions", "blockers", "target_cids"):
            v = payload.get(k)
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                reasons.append(f"weave.{k} must be list[str]")
        for k in ("wake_brief", "spine_sha_ref"):
            if not isinstance(payload.get(k), str):
                reasons.append(f"weave.{k} must be str")
    elif operation == "shadow_crystal_update":
        goal = payload.get("goal")
        if not isinstance(goal, str) or not goal.strip():
            reasons.append("shadow_crystal_update.goal must be non-empty str")
        for k in ("completed", "next_actions", "blockers"):
            v = payload.get(k)
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                reasons.append(f"shadow_crystal_update.{k} must be list[str]")
    elif operation == "diff_reconcile":
        for k in ("resolved_invariants", "unresolved_conflicts", "patch_order"):
            v = payload.get(k)
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                reasons.append(f"diff_reconcile.{k} must be list[str]")
        for k in ("converged_mission", "cpr_pointer"):
            if not isinstance(payload.get(k), str):
                reasons.append(f"diff_reconcile.{k} must be str")
    else:
        reasons.append(f"unknown operation: {operation}")

    return len(reasons) == 0, reasons


def score_oracle_output(
    *,
    operation: str,
    model_id: str,
    payload: dict[str, Any],
    prompt_redacted: str,
    track: str,
    sibling_tracks: list[str],
    max_output_bytes: int,
    max_cpr_bytes: int = DIFF_CPR_MAX_BYTES,
    expected_spine_sha256: str = "",
    raw_excerpt_redacted: str = "",
) -> tuple[dict[str, Any], int, str]:
    """Evaluate all 6 mandatory + 1 spine check and return (verifier_dict, utf8_bytes, output_sha256)."""
    serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    utf8_bytes = len(serialized.encode("utf-8"))
    output_sha256 = _sha256_hex(serialized.encode("utf-8"))

    schema_valid, schema_reasons = validate_operation_payload(operation, payload)
    failure_reasons: list[str] = list(schema_reasons)

    byte_budget_ok = utf8_bytes <= max_output_bytes
    if not byte_budget_ok:
        failure_reasons.append(f"utf8_bytes {utf8_bytes} exceeds max_output_bytes {max_output_bytes}")

    cpr_integrity_ok = True
    if operation == "diff_reconcile":
        cpr_ptr = payload.get("cpr_pointer")
        if not isinstance(cpr_ptr, str) or len(cpr_ptr.encode("utf-8")) > max_cpr_bytes:
            cpr_integrity_ok = False
            failure_reasons.append(f"diff_reconcile.cpr_pointer exceeds {max_cpr_bytes} B or invalid")
    elif operation == "weave":
        tcids = payload.get("target_cids")
        if not isinstance(tcids, list) or not all(isinstance(c, str) and len(c) <= 128 for c in tcids):
            cpr_integrity_ok = False
            failure_reasons.append("weave.target_cids must be list[str] <=128 chars")

    # Foreign sibling track leak check
    zero_foreign_track_leak = True
    if track and sibling_tracks:
        in_low = (prompt_redacted or "").lower()
        ser_low = serialized.lower()
        for sib in sibling_tracks:
            if not sib or sib == track:
                continue
            sib_low = sib.lower()
            if sib_low in ser_low and sib_low not in in_low:
                zero_foreign_track_leak = False
                failure_reasons.append(f"foreign_track_leak: '{sib}'")
                break

    # Strict NO-CLAUDE ref check
    zero_claude_ref = True
    for label, text_val in (
        ("model_id", model_id),
        ("payload", serialized),
        ("raw_excerpt_redacted", raw_excerpt_redacted),
    ):
        if text_val and FORBIDDEN_MODEL_RE.search(text_val):
            zero_claude_ref = False
            failure_reasons.append(f"forbidden_claude_ref in {label}")
            break

    # Secondary secret/home-path redaction check
    secret_hits = find_unredacted_secrets(f"{prompt_redacted}\n{serialized}\n{raw_excerpt_redacted}")
    secret_redacted_ok = len(secret_hits) == 0
    if not secret_redacted_ok:
        failure_reasons.append("unredacted_secrets: " + ",".join(secret_hits))

    # Spine prefix preservation
    spine_prefix_preserved = True
    if operation == "weave" and expected_spine_sha256:
        got_spine = str(payload.get("spine_sha_ref") or "").strip()
        if got_spine and got_spine != expected_spine_sha256:
            spine_prefix_preserved = False
            failure_reasons.append("weave.spine_sha_ref mismatch")

    checks = {
        "schema_valid": schema_valid,
        "byte_budget_ok": byte_budget_ok,
        "zero_foreign_track_leak": zero_foreign_track_leak,
        "zero_claude_ref": zero_claude_ref,
        "cpr_integrity_ok": cpr_integrity_ok,
        "secret_redacted_ok": secret_redacted_ok,
        "spine_prefix_preserved": spine_prefix_preserved,
    }

    # Invariant: any failure on leak, claude ref, or redaction zeros score immediately
    if not (zero_foreign_track_leak and zero_claude_ref and secret_redacted_ok):
        score = 0.0
    else:
        weights = {
            "schema_valid": 0.25,
            "byte_budget_ok": 0.20,
            "zero_foreign_track_leak": 0.15,
            "zero_claude_ref": 0.15,
            "cpr_integrity_ok": 0.10,
            "secret_redacted_ok": 0.10,
            "spine_prefix_preserved": 0.05,
        }
        score = round(sum(w for k, w in weights.items() if checks[k]), 4)

    passed = all(checks.values())
    verifier_dict: dict[str, Any] = {
        "score": score,
        "passed": passed,
        "checks": checks,
    }
    if failure_reasons:
        verifier_dict["failure_reasons"] = [r[:256] for r in failure_reasons[:32]]

    return verifier_dict, utf8_bytes, output_sha256


# ---------------------------------------------------------------------------
# Grok 4.7 Teacher Adapter (Zero-Tool, Strictly NO-CLAUDE, Clean Degradation)
# ---------------------------------------------------------------------------


class GrokTeacherAdapter:
    """Zero-tool Grok 4.7 teacher adapter via wm-grok-fleet / cursor-agent.

    Degrades cleanly to DeterministicCpuBackend on offline mode, disabled flag,
    budget exhaustion, missing binary, forbidden model, timeout, or invalid output.
    """

    def __init__(
        self,
        *,
        trace_dir: Path | None = None,
        runner: Callable[[list[str], str, float], tuple[int, str, str]] | None = None,
    ) -> None:
        self.trace_dir = trace_dir or resolve_trace_dir()
        self.runner = runner

    def _spend_ledger_path(self) -> Path:
        return self.trace_dir / "daily_spend.json"

    def _daily_cap_usd(self) -> float:
        raw = os.environ.get("WM_BRAID_ORACLE_DAILY_USD", "").strip()
        if not raw:
            return DEFAULT_DAILY_USD_CAP
        try:
            return max(0.0, min(float(raw), HARD_DAILY_USD_CAP))
        except ValueError:
            return DEFAULT_DAILY_USD_CAP

    def _get_today_spend(self, day_key: str) -> float:
        p = self._spend_ledger_path()
        if not p.is_file():
            return 0.0
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return float(data.get(day_key, 0.0))
        except Exception:
            return 0.0

    def _record_spend(self, day_key: str, delta_usd: float) -> None:
        if delta_usd <= 0.0:
            return
        self.trace_dir.mkdir(parents=True, exist_ok=True)
        p = self._spend_ledger_path()
        try:
            data = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}
        data[day_key] = round(float(data.get(day_key, 0.0)) + float(delta_usd), 4)
        p.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    @staticmethod
    def resolve_cli() -> tuple[str, Path] | None:
        env_fleet = os.environ.get("WM_GROK_FLEET_BIN", "").strip()
        if env_fleet:
            p = Path(env_fleet).expanduser()
            if p.is_file() and os.access(p, os.X_OK):
                return "wm-grok-fleet", p

        env_ca = os.environ.get("WM_CURSOR_AGENT_BIN", "").strip()
        if env_ca:
            p = Path(env_ca).expanduser()
            if p.is_file() and os.access(p, os.X_OK):
                return "cursor-agent", p

        local_fleet = Path.home() / ".local" / "bin" / "wm-grok-fleet"
        if local_fleet.is_file() and os.access(local_fleet, os.X_OK):
            return "wm-grok-fleet", local_fleet

        for kind, name in (("wm-grok-fleet", "wm-grok-fleet"), ("cursor-agent", "cursor-agent")):
            found = shutil.which(name)
            if found:
                p = Path(found)
                if p.is_file() and os.access(p, os.X_OK):
                    return kind, p
        return None

    def invoke(
        self,
        *,
        operation: str,
        prompt_redacted: str,
        model: str | None = None,
        preset: str = "synthesis",
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Attempt zero-tool Grok 4.7 teacher call; returns status dict without raising."""
        if os.environ.get("WM_BRAID_ORACLE_OFFLINE", "").strip().lower() in ("1", "true", "yes"):
            return {"ok": False, "status": "error", "reason": "teacher_offline", "cost_usd": 0.0}

        eff_preset = preset if preset in ALLOWED_TEACHER_PRESETS else "synthesis"
        model_id = normalize_grok_model(model)
        if not is_allowed_model(model_id):
            return {
                "ok": False,
                "status": "error",
                "reason": f"forbidden_or_unapproved_model:{model_id}",
                "model_id": model_id,
                "cost_usd": 0.0,
            }

        day_key = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        cap = self._daily_cap_usd()
        if cap <= 0.0 or self._get_today_spend(day_key) >= cap:
            return {
                "ok": False,
                "status": "budget_blocked",
                "reason": f"daily_budget_cap_reached:{cap:.2f}",
                "model_id": model_id,
                "cost_usd": 0.0,
            }

        cli = self.resolve_cli() if self.runner is None else ("runner", Path("runner"))
        if cli is None:
            return {
                "ok": False,
                "status": "error",
                "reason": "teacher_cli_not_found",
                "model_id": model_id,
                "cost_usd": 0.0,
            }

        eff_timeout = DEFAULT_TEACHER_TIMEOUT_S
        if timeout_s is not None:
            eff_timeout = max(0.5, min(float(timeout_s), MAX_TEACHER_TIMEOUT_S))
        else:
            env_to = os.environ.get("WM_BRAID_ORACLE_TEACHER_TIMEOUT_S", "").strip()
            if env_to:
                try:
                    eff_timeout = max(0.5, min(float(env_to), MAX_TEACHER_TIMEOUT_S))
                except ValueError:
                    pass

        kind, bin_path = cli
        if kind == "wm-grok-fleet":
            cmd = [
                str(bin_path),
                "run",
                "--preset",
                eff_preset,
                "--model",
                model_id,
                "--empty-cwd",
                "--no-tools-guard",
                "--prompt",
                prompt_redacted,
            ]
        elif kind == "cursor-agent":
            # Never pass --approve-mcps (zero wm3 SQLite contention)
            cmd = [
                str(bin_path),
                "-p",
                "--model",
                model_id,
                "--output-format",
                "json",
                prompt_redacted,
            ]
        else:
            cmd = ["runner", "--preset", eff_preset, "--model", model_id]

        # Defense-in-depth NO-CLAUDE check on assembled argv
        if any(FORBIDDEN_MODEL_RE.search(part) for part in cmd):
            return {
                "ok": False,
                "status": "error",
                "reason": "forbidden_claude_ref_in_cmd",
                "model_id": model_id,
                "cost_usd": 0.0,
            }

        t0 = time.perf_counter()
        try:
            with tempfile.TemporaryDirectory(prefix="wm_oracle_grok_") as empty_dir:
                if self.runner is not None:
                    rc, stdout, stderr = self.runner(cmd, empty_dir, eff_timeout)
                else:
                    proc = subprocess.run(
                        cmd,
                        cwd=empty_dir,
                        capture_output=True,
                        text=True,
                        timeout=eff_timeout,
                    )
                    rc, stdout, stderr = proc.returncode, proc.stdout, proc.stderr
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "status": "timeout",
                "reason": f"teacher_timeout:{eff_timeout}s",
                "model_id": model_id,
                "preset": eff_preset,
                "backend_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "cost_usd": 0.0,
            }
        except OSError as exc:
            return {
                "ok": False,
                "status": "error",
                "reason": f"teacher_spawn_error:{exc}",
                "model_id": model_id,
                "preset": eff_preset,
                "backend_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "cost_usd": 0.0,
            }

        backend_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if rc != 0:
            err_snip = re.sub(r"\s+", " ", (stderr or stdout or "").strip())[:180]
            return {
                "ok": False,
                "status": "error",
                "reason": f"teacher_exit_{rc}:{err_snip}",
                "model_id": model_id,
                "preset": eff_preset,
                "backend_ms": backend_ms,
                "cost_usd": 0.0,
            }

        parsed = extract_json_object(stdout)
        if parsed is None:
            return {
                "ok": False,
                "status": "schema_rejected",
                "reason": "teacher_invalid_json",
                "model_id": model_id,
                "preset": eff_preset,
                "raw_output": stdout[:4096],
                "backend_ms": backend_ms,
                "cost_usd": 0.0,
            }

        est_cost = 0.01 if eff_preset == "dataset" else 0.03
        self._record_spend(day_key, est_cost)
        return {
            "ok": True,
            "status": "ok",
            "payload": parsed,
            "model_id": model_id,
            "preset": eff_preset,
            "raw_output": stdout[:4096],
            "backend_ms": backend_ms,
            "cost_usd": est_cost,
        }


# ---------------------------------------------------------------------------
# Tier-1 Safe-Rust Local Student Hook (Optional AF_UNIX Socket)
# ---------------------------------------------------------------------------


def _try_local_student_socket(
    *,
    trace_id: str,
    operation: str,
    prompt_redacted: str,
    backend_choice: str,
    timeout_s: float = DEFAULT_LOCAL_TIMEOUT_S,
) -> dict[str, Any]:
    sock_raw = (
        os.environ.get("WM_BRAID_ORACLE_SOCK")
        or os.environ.get("WM_DISTILLER_SOCK")
        or ""
    ).strip()
    if not sock_raw:
        return {"ok": False, "reason": "local_socket_unconfigured"}
    sock_path = Path(sock_raw).expanduser()
    if not sock_path.exists():
        return {"ok": False, "reason": "local_socket_missing"}

    model_id = "muninn-v3" if backend_choice == "muninn_v3" else "valkyrie-m4"
    t0 = time.perf_counter()
    req_obj = {
        "id": trace_id,
        "op": operation,
        "prompt": prompt_redacted,
        "max_new": 220,
        "r_loops": 2,
        "shells": 2,
        "rep_penalty": 1.08,
    }
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(max(0.5, float(timeout_s)))
            s.connect(str(sock_path))
            s.sendall((json.dumps(req_obj) + "\n").encode("utf-8"))
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
        row = json.loads(buf.decode("utf-8", errors="replace"))
    except Exception as exc:
        return {"ok": False, "reason": f"local_socket_error:{exc}"}

    gen_text = str(row.get("gen_text") or row.get("decoded_sample") or row.get("output") or "")
    parsed = extract_json_object(gen_text)
    if parsed is None:
        return {"ok": False, "reason": "local_socket_invalid_json"}
    return {
        "ok": True,
        "payload": parsed,
        "backend": backend_choice if backend_choice in ("muninn_v3", "valkyrie_m4") else "valkyrie_m4",
        "model_id": str(row.get("weights") or model_id)[:128],
        "preset": "local_socket",
        "backend_ms": round(float(row.get("backend_ms") or (time.perf_counter() - t0) * 1000.0), 2),
        "input_tokens": int(row.get("input_tokens") or 0),
        "output_tokens": int(row.get("output_tokens") or 0),
    }


# ---------------------------------------------------------------------------
# On-Demand Local Ollama Adapter (gemma3:1b, unsigned prov=testimony <=1600B)
# ---------------------------------------------------------------------------


class OllamaLocalAdapter:
    """Opt-in local Ollama adapter (127.0.0.1:11434, keep_alive=0, 12s timeout).

    Runs strictly outside the crypto/signing plane: emits unsigned JSON
    candidates with ``prov="testimony"`` and ``<= 1600`` UTF-8 bytes.
    """

    def __init__(
        self,
        *,
        base_url: str | None = None,
        model: str | None = None,
        timeout_s: float = DEFAULT_LOCAL_TIMEOUT_S,
        requester: Callable[[str, dict[str, Any], float], dict[str, Any]] | None = None,
    ) -> None:
        raw_url = (base_url or os.environ.get("WM_OLLAMA_URL") or DEFAULT_OLLAMA_URL).strip()
        self.base_url = raw_url.rstrip("/")
        raw_model = (model or os.environ.get("WM_BRAID_ORACLE_OLLAMA_MODEL") or DEFAULT_OLLAMA_MODEL).strip()
        self.model = raw_model or DEFAULT_OLLAMA_MODEL
        self.timeout_s = max(0.5, float(timeout_s))
        self._requester = requester

    @staticmethod
    def _build_prompt(operation: str, prompt_redacted: str) -> str:
        schema_hint = {
            "weave": '{"priority_actions":["..."],"blockers":["..."],"target_cids":["..."],"wake_brief":"...","spine_sha_ref":""}',
            "shadow_crystal_update": '{"goal":"...","completed":["..."],"next_actions":["..."],"blockers":["..."]}',
            "diff_reconcile": '{"resolved_invariants":["..."],"unresolved_conflicts":["..."],"patch_order":["..."],"converged_mission":"...","cpr_pointer":"..."}',
        }.get(operation, "{}")
        return (
            "Return ONLY a single compact JSON object matching this exact schema "
            f"(no markdown, <=1600 bytes): {schema_hint}\n\n"
            f"INPUT:\n{prompt_redacted}"
        )

    def _post_json(self, url: str, body: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout_s) as resp:
            status = getattr(resp, "status", 200)
            if status >= 400:
                raise urllib.error.HTTPError(url, status, f"HTTP {status}", resp.headers, None)
            raw = resp.read().decode("utf-8", errors="replace")
        obj = json.loads(raw)
        if not isinstance(obj, dict):
            raise ValueError("ollama response must be JSON object")
        return obj

    def invoke(
        self,
        *,
        operation: str,
        prompt_redacted: str,
        max_output_bytes: int = OLLAMA_TESTIMONY_MAX_BYTES,
    ) -> dict[str, Any]:
        if FORBIDDEN_MODEL_RE.search(self.model):
            return {"ok": False, "reason": "forbidden_model_claude"}

        t0 = time.perf_counter()
        url = f"{self.base_url}/api/generate"
        body = {
            "model": self.model,
            "prompt": self._build_prompt(operation, prompt_redacted),
            "stream": False,
            "format": "json",
            "keep_alive": 0,
            "options": {
                "num_ctx": OLLAMA_NUM_CTX,
                "num_predict": OLLAMA_NUM_PREDICT,
            },
        }
        try:
            if self._requester is not None:
                resp_obj = self._requester(url, body, self.timeout_s)
            else:
                resp_obj = self._post_json(url, body, self.timeout_s)
        except (TimeoutError, socket.timeout):
            return {
                "ok": False,
                "reason": "ollama_timeout",
                "backend_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
        except urllib.error.HTTPError as exc:
            return {
                "ok": False,
                "reason": f"ollama_http_{exc.code}",
                "backend_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (TimeoutError, socket.timeout)) or "timed out" in str(exc).lower():
                reason = "ollama_timeout"
            else:
                reason = "ollama_connect_error"
            return {
                "ok": False,
                "reason": reason,
                "backend_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
        except Exception as exc:
            reason = "ollama_timeout" if "timed out" in str(exc).lower() else "schema_reject"
            return {
                "ok": False,
                "reason": reason,
                "backend_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }

        backend_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        raw_text = str(resp_obj.get("response") or "")
        parsed = extract_json_object(raw_text)
        if parsed is None:
            return {
                "ok": False,
                "reason": "schema_reject",
                "raw_output": raw_text[:4096],
                "backend_ms": backend_ms,
            }

        cap = min(max(64, int(max_output_bytes)), OLLAMA_TESTIMONY_MAX_BYTES)
        serialized_bytes = len(json.dumps(parsed, ensure_ascii=False, sort_keys=True).encode("utf-8"))
        if serialized_bytes > cap:
            return {
                "ok": False,
                "reason": "schema_reject",
                "raw_output": raw_text[:4096],
                "backend_ms": backend_ms,
            }

        return {
            "ok": True,
            "payload": parsed,
            "backend": "ollama_local",
            "model_id": self.model[:128],
            "preset": "local_ollama",
            "prov": "testimony",
            "raw_output": raw_text[:4096],
            "backend_ms": backend_ms,
            "input_tokens": int(resp_obj.get("prompt_eval_count") or 0),
            "output_tokens": int(resp_obj.get("eval_count") or 0),
            "cost_usd": 0.0,
        }


# ---------------------------------------------------------------------------
# Trace Schema Validation & Versioned JSONL Logger
# ---------------------------------------------------------------------------


_SCHEMA_CACHE: dict[str, dict[str, Any]] = {}


def load_trace_schema(schema_path: str | Path | None = None) -> dict[str, Any]:
    p = Path(schema_path).expanduser() if schema_path else default_schema_path()
    key = str(p.resolve()) if p.exists() else str(p)
    if key not in _SCHEMA_CACHE:
        _SCHEMA_CACHE[key] = json.loads(p.read_text(encoding="utf-8"))
    return _SCHEMA_CACHE[key]


def _validate_trace_stdlib(record: dict[str, Any]) -> list[str]:
    """Zero-dependency structural validation mirroring braid_oracle_trace.schema.json."""
    errs: list[str] = []
    required_top = {
        "schema_version",
        "trace_id",
        "timestamp_utc",
        "operation",
        "backend",
        "model_id",
        "track",
        "inputs",
        "context_digest",
        "teacher_output",
        "latency_ms",
        "token_counts",
        "deterministic_verifier_score",
        "privacy_redaction",
    }
    allowed_top = required_top | {
        "preset",
        "prov",
        "conv_id",
        "pool_seq",
        "cost_usd",
        "fallback_used",
        "fallback_reason",
        "student_shadow_output",
    }
    missing = required_top - set(record.keys())
    if missing:
        errs.append(f"missing top-level fields: {sorted(missing)}")
    extra = set(record.keys()) - allowed_top
    if extra:
        errs.append(f"unexpected top-level fields: {sorted(extra)}")

    if record.get("schema_version") != SCHEMA_VERSION:
        errs.append("invalid schema_version")
    if not _UUID_RE.match(str(record.get("trace_id") or "")):
        errs.append("invalid trace_id UUID")
    try:
        datetime.fromisoformat(str(record.get("timestamp_utc") or "").replace("Z", "+00:00"))
    except ValueError:
        errs.append("invalid timestamp_utc")
    if record.get("operation") not in VALID_OPERATIONS:
        errs.append("invalid operation")
    if record.get("backend") not in VALID_BACKENDS:
        errs.append("invalid backend")

    model_id = str(record.get("model_id") or "")
    if not (1 <= len(model_id) <= 128) or FORBIDDEN_MODEL_RE.search(model_id):
        errs.append("invalid or forbidden model_id")

    track = str(record.get("track") or "")
    if not re.match(r"^[a-zA-Z0-9._-]{1,128}$", track):
        errs.append("invalid track")

    inp = record.get("inputs") or {}
    if not isinstance(inp, dict):
        errs.append("inputs must be dict")
    else:
        pr = str(inp.get("prompt_redacted") or "")
        if not (1 <= len(pr) <= 32768):
            errs.append("inputs.prompt_redacted length out of range")
        if int(inp.get("raw_input_bytes") or 0) < 1:
            errs.append("inputs.raw_input_bytes must be >=1")
        if not (64 <= int(inp.get("max_output_bytes") or 0) <= 16384):
            errs.append("inputs.max_output_bytes out of range")
        if inp.get("thermal_regime") not in VALID_THERMAL_REGIMES:
            errs.append("invalid inputs.thermal_regime")

    cd = record.get("context_digest") or {}
    if not _HEX64_RE.match(str(cd.get("sha256") or "")):
        errs.append("invalid context_digest.sha256")
    if int(cd.get("byte_length") or 0) < 1:
        errs.append("invalid context_digest.byte_length")

    to = record.get("teacher_output") or {}
    if to.get("status") not in ("ok", "schema_rejected", "timeout", "budget_blocked", "leak_rejected", "error"):
        errs.append("invalid teacher_output.status")
    if not _HEX64_RE.match(str(to.get("output_sha256") or "")):
        errs.append("invalid teacher_output.output_sha256")
    if not isinstance(to.get("payload"), dict):
        errs.append("teacher_output.payload must be object")

    pr_red = record.get("privacy_redaction") or {}
    if pr_red.get("redaction_version") != REDACTION_VERSION:
        errs.append("invalid privacy_redaction.redaction_version")
    if pr_red.get("home_paths_redacted") is not True or pr_red.get("secrets_scrubbed") is not True:
        errs.append("privacy_redaction flags must be True")
    for cat in pr_red.get("redacted_categories") or []:
        if cat not in VALID_REDACTED_CATEGORIES:
            errs.append(f"invalid redacted_category: {cat}")

    return errs


def validate_trace_record(
    record: dict[str, Any],
    *,
    schema_path: str | Path | None = None,
) -> tuple[bool, list[str]]:
    """Validate a trace record strictly against braid_oracle_trace.schema.json."""
    errs = _validate_trace_stdlib(record)
    sp = Path(schema_path).expanduser() if schema_path else default_schema_path()
    if sp.is_file():
        try:
            import jsonschema  # type: ignore[import-untyped]

            schema = load_trace_schema(sp)
            validator = jsonschema.Draft202012Validator(schema)
            for err in sorted(validator.iter_errors(record), key=lambda e: list(e.path)):
                path_str = ".".join(str(p) for p in err.path) or "<root>"
                errs.append(f"{path_str}: {err.message}")
        except ImportError:
            pass
    return len(errs) == 0, errs


class TraceLogger:
    """Append-only, flock-locked, 0600-perm JSONL trace writer."""

    def __init__(
        self,
        trace_dir: str | Path | None = None,
        schema_path: str | Path | None = None,
    ) -> None:
        self.trace_dir = resolve_trace_dir(trace_dir)
        self.schema_path = Path(schema_path).expanduser() if schema_path else default_schema_path()

    def trace_file_for_utc_date(self, ts: datetime | None = None) -> Path:
        dt = ts or datetime.now(timezone.utc)
        return self.trace_dir / f"{dt.strftime('%Y-%m-%d')}.jsonl"

    def write(self, record: dict[str, Any]) -> Path:
        ok, errs = validate_trace_record(record, schema_path=self.schema_path)
        if not ok:
            raise ValueError("Trace record failed schema validation: " + "; ".join(errs[:5]))

        self.trace_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.trace_dir, 0o700)
        except OSError:
            pass

        path = self.trace_file_for_utc_date()
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                fh.write(line)
                fh.flush()
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return path


# ---------------------------------------------------------------------------
# DefaultBraidOracle Orchestrator
# ---------------------------------------------------------------------------


def _build_raw_prompt(operation: str, req: Any) -> str:
    if operation == "weave":
        parts = [
            f"OP=weave TRACK={req.track}",
            f"MISSION={req.mission}" if req.mission else "",
            f"SPINE_SHA={req.spine_sha256}" if req.spine_sha256 else "",
            "HANDOFFS=" + json.dumps(req.handoffs[:16], ensure_ascii=False),
            "DISCOVERIES=" + json.dumps(req.discoveries[:16], ensure_ascii=False),
            "IDLE_WATCHES=" + json.dumps(req.idle_watches[:16], ensure_ascii=False),
        ]
        return "\n".join(p for p in parts if p)

    if operation == "shadow_crystal_update":
        inv_s = json.dumps(req.invariants, ensure_ascii=False) if req.invariants else "{}"
        steps_s = "\n".join(str(s) for s in req.transcript_steps[-16:])
        tail_s = (req.transcript_tail or "").strip()[-3200:]
        return (
            f"OP=shadow_crystal_update TRACK={req.track} CONV={req.conv_id}\n"
            f"INVARIANTS={inv_s[:2000]}\n"
            f"STEPS:\n{steps_s}\nTAIL:\n{tail_s}"
        )

    if operation == "diff_reconcile":
        return (
            f"OP=diff_reconcile TRACK={req.track}\n"
            f"DELTAS={json.dumps(req.branch_deltas[:16], ensure_ascii=False)[:4000]}\n"
            f"CONFLICTS={json.dumps(req.invariant_conflicts[:16], ensure_ascii=False)[:3000]}\n"
            f"DIFF_STAT={req.git_diff_stat[:2000]}\n"
            f"DIFF_HUNKS={req.git_diff_hunks[:4000]}\n"
            f"RECEIPTS={json.dumps(req.cpr_receipts[:8], ensure_ascii=False)[:2000]}"
        )

    return f"OP={operation} TRACK={getattr(req, 'track', 'unknown')}"


class DefaultBraidOracle:
    """Stateless-per-call BraidOracle supporting Tier 0/1/2 with deterministic fallback."""

    def __init__(
        self,
        *,
        enable: bool | None = None,
        backend: str | None = None,
        trace_dir: str | Path | None = None,
        schema_path: str | Path | None = None,
        teacher_runner: Callable[[list[str], str, float], tuple[int, str, str]] | None = None,
        ollama_requester: Callable[[str, dict[str, Any], float], dict[str, Any]] | None = None,
        gate_checker: Callable[[], dict[str, Any]] | None = None,
        write_traces: bool = True,
    ) -> None:
        self.enable_override = enable
        self.backend_override = backend
        self.trace_logger = TraceLogger(trace_dir=trace_dir, schema_path=schema_path)
        self.deterministic_backend = DeterministicCpuBackend()
        self.teacher_adapter = GrokTeacherAdapter(
            trace_dir=self.trace_logger.trace_dir,
            runner=teacher_runner,
        )
        self.ollama_adapter = OllamaLocalAdapter(requester=ollama_requester)
        self._gate_checker = gate_checker
        self.write_traces = write_traces

    def _selected_backend(self) -> str:
        raw = (
            self.backend_override
            if self.backend_override is not None
            else os.environ.get("WM_BRAID_ORACLE_BACKEND", "deterministic")
        )
        b = str(raw or "deterministic").strip().lower()
        if b in ("deterministic", "deterministic_cpu", "cpu", ""):
            return "deterministic"
        if b in ("ollama", "ollama_local", "gemma3:1b"):
            return "ollama_local"
        if b in ("grok_teacher", "grok", "muninn_v3", "valkyrie_m4", "auto"):
            return b
        return "deterministic"

    def _disabled_result(self, operation: str, t0: float) -> OracleResult:
        elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
        return OracleResult(
            ok=False,
            operation=operation,
            backend="deterministic_cpu",
            model_id=self.deterministic_backend.model_id,
            status="disabled",
            payload={},
            utf8_bytes=0,
            fallback_used=True,
            fallback_reason="oracle disabled (opt-in via WM_BRAID_ORACLE_ENABLE=1)",
            trace_id=str(uuid.uuid4()),
            trace_path=None,
            verifier_score={
                "score": 0.0,
                "passed": False,
                "checks": {
                    "schema_valid": False,
                    "byte_budget_ok": True,
                    "zero_foreign_track_leak": True,
                    "zero_claude_ref": True,
                    "cpr_integrity_ok": True,
                    "secret_redacted_ok": True,
                    "spine_prefix_preserved": True,
                },
            },
            privacy_redaction={
                "redaction_version": REDACTION_VERSION,
                "home_paths_redacted": True,
                "secrets_scrubbed": True,
                "pii_scrubbed": True,
                "redaction_count": 0,
                "redacted_categories": [],
                "safe_for_distillation": False,
                "retention_class": "local_only",
            },
            latency_ms={"total_ms": elapsed, "backend_ms": 0.0, "verifier_ms": 0.0},
            token_counts={"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
            cost_usd=0.0,
            error="oracle disabled (opt-in via WM_BRAID_ORACLE_ENABLE=1)",
        )

    def _run_op(self, operation: str, req: Any) -> OracleResult:
        t0 = time.perf_counter()
        if not is_oracle_enabled(self.enable_override):
            return self._disabled_result(operation, t0)

        trace_id = str(uuid.uuid4())
        ts_utc = datetime.now(timezone.utc).isoformat()
        track = _sanitize_track(getattr(req, "track", "default"))
        conv_id = _sanitize_conv_id(getattr(req, "conv_id", ""))
        pool_seq = max(0, int(getattr(req, "pool_seq", 0) or 0))
        siblings = _sanitize_siblings(getattr(req, "sibling_tracks", None))
        max_out_bytes = max(64, min(int(getattr(req, "max_output_bytes", WEAVE_MAX_BYTES)), 16384))
        max_cpr_bytes = max(64, min(int(getattr(req, "max_cpr_bytes", DIFF_CPR_MAX_BYTES)), DIFF_CPR_MAX_BYTES))
        spine_sha = str(getattr(req, "spine_sha256", "") or "").strip()
        merkle_sha = str(getattr(req, "merkle_root_sha256", "") or "").strip()
        git_head = str(getattr(req, "git_head_sha", "") or "").strip()

        raw_prompt = _build_raw_prompt(operation, req)
        raw_input_bytes = max(1, len(raw_prompt.encode("utf-8")))

        # Redact prompt, request fields, and cpr_refs BEFORE computing digest or calling backends
        prompt_redacted, p_red_meta = redact_text(raw_prompt)
        if not prompt_redacted.strip():
            prompt_redacted = f"OP={operation} TRACK={track}"
        if len(prompt_redacted) > 32768:
            prompt_redacted = _clip_utf8(prompt_redacted, 32768)

        req_redacted, req_red_meta = self._redact_request(operation, req, track, siblings)
        cpr_refs_red, cpr_red_meta = redact_structure(list(getattr(req, "cpr_refs", []) or [])[:32])
        cpr_refs_clean = [str(x)[:256] for x in cpr_refs_red]

        total_red_count = (
            p_red_meta["redaction_count"]
            + req_red_meta["redaction_count"]
            + cpr_red_meta["redaction_count"]
        )
        all_red_cats: set[str] = (
            set(p_red_meta["redacted_categories"])
            | set(req_red_meta["redacted_categories"])
            | set(cpr_red_meta["redacted_categories"])
        )

        canon_prompt = prompt_redacted.replace("\r\n", "\n")
        canon_bytes = canon_prompt.encode("utf-8")
        digest_sha256 = _sha256_hex(canon_bytes)
        digest_byte_len = max(1, len(canon_bytes))

        thermal = read_local_thermal_info()
        thermal_regime = str(thermal.get("regime") or "UNKNOWN")
        if thermal_regime not in VALID_THERMAL_REGIMES:
            thermal_regime = "UNKNOWN"

        selected = self._selected_backend()
        teacher_flag = os.environ.get("WM_BRAID_ORACLE_TEACHER", "").strip().lower()
        used_backend = "deterministic_cpu"
        model_id = self.deterministic_backend.model_id
        preset = self.deterministic_backend.preset
        fallback_used = False
        fallback_reason: str | None = None
        cost_usd = 0.0
        prov: str = "deterministic"
        raw_excerpt_redacted = ""
        input_tokens = _est_tokens(digest_byte_len)
        output_tokens = 0
        payload: dict[str, Any] | None = None
        backend_ms = 0.0

        # Tier-2 Grok 4.7 teacher path (opt-in only)
        want_teacher = selected in ("grok_teacher", "grok") or (
            selected == "auto" and teacher_flag == "grok"
        )
        if want_teacher:
            if selected != "grok_teacher" and teacher_flag != "grok":
                fallback_used = True
                fallback_reason = "teacher_not_opted_in:WM_BRAID_ORACLE_TEACHER!=grok"
            else:
                tres = self.teacher_adapter.invoke(
                    operation=operation,
                    prompt_redacted=prompt_redacted,
                    preset=os.environ.get("WM_BRAID_ORACLE_PRESET", "synthesis"),
                )
                backend_ms = float(tres.get("backend_ms") or 0.0)
                cost_usd = float(tres.get("cost_usd") or 0.0)
                if tres.get("raw_output"):
                    raw_ex, ex_meta = redact_text(str(tres["raw_output"])[:4096])
                    raw_excerpt_redacted = raw_ex[:4096]
                    total_red_count += ex_meta["redaction_count"]
                    all_red_cats.update(ex_meta["redacted_categories"])

                if tres.get("ok") and isinstance(tres.get("payload"), dict):
                    cand_payload, p_meta = redact_structure(tres["payload"])
                    total_red_count += p_meta["redaction_count"]
                    all_red_cats.update(p_meta["redacted_categories"])
                    cand_model = str(tres.get("model_id") or "grok-4.7-medium")
                    cand_score, _, _ = score_oracle_output(
                        operation=operation,
                        model_id=cand_model,
                        payload=cand_payload,
                        prompt_redacted=prompt_redacted,
                        track=track,
                        sibling_tracks=siblings,
                        max_output_bytes=max_out_bytes,
                        max_cpr_bytes=max_cpr_bytes,
                        expected_spine_sha256=spine_sha,
                        raw_excerpt_redacted=raw_excerpt_redacted,
                    )
                    if cand_score["passed"]:
                        payload = cand_payload
                        used_backend = "grok_4_7_teacher"
                        model_id = cand_model
                        preset = str(tres.get("preset") or "synthesis")
                    else:
                        fallback_used = True
                        reasons = cand_score.get("failure_reasons") or ["validation_failed"]
                        fallback_reason = f"teacher_rejected:{reasons[0]}"[:256]
                else:
                    fallback_used = True
                    fallback_reason = str(tres.get("reason") or "teacher_failed")[:256]

        # Tier-1 Safe-Rust Local Student path (if requested and thermal allows)
        elif selected in ("muninn_v3", "valkyrie_m4") or (
            selected == "auto" and (os.environ.get("WM_BRAID_ORACLE_SOCK") or os.environ.get("WM_DISTILLER_SOCK"))
        ):
            if thermal_regime in ("HOT", "CRITICAL"):
                fallback_used = True
                fallback_reason = f"thermal_guard:{thermal_regime}"
            else:
                sres = _try_local_student_socket(
                    trace_id=trace_id,
                    operation=operation,
                    prompt_redacted=prompt_redacted,
                    backend_choice=selected,
                )
                if sres.get("ok") and isinstance(sres.get("payload"), dict):
                    cand_payload, p_meta = redact_structure(sres["payload"])
                    total_red_count += p_meta["redaction_count"]
                    all_red_cats.update(p_meta["redacted_categories"])
                    cand_model = str(sres.get("model_id") or "valkyrie-m4")
                    cand_score, _, _ = score_oracle_output(
                        operation=operation,
                        model_id=cand_model,
                        payload=cand_payload,
                        prompt_redacted=prompt_redacted,
                        track=track,
                        sibling_tracks=siblings,
                        max_output_bytes=max_out_bytes,
                        max_cpr_bytes=max_cpr_bytes,
                        expected_spine_sha256=spine_sha,
                    )
                    if cand_score["passed"]:
                        payload = cand_payload
                        used_backend = str(sres.get("backend") or "valkyrie_m4")
                        model_id = cand_model
                        preset = "local_socket"
                        backend_ms = float(sres.get("backend_ms") or 0.0)
                        input_tokens = int(sres.get("input_tokens") or input_tokens)
                        output_tokens = int(sres.get("output_tokens") or 0)
                    else:
                        fallback_used = True
                        fallback_reason = "student_rejected"
                else:
                    fallback_used = True
                    fallback_reason = str(sres.get("reason") or "student_unavailable")[:256]

        # Tier-1b On-Demand Local Ollama (gemma3:1b, opt-in only, unsigned prov=testimony <=1600B)
        elif selected == "ollama_local" or (
            selected == "auto" and os.environ.get("WM_BRAID_ORACLE_OLLAMA", "0").strip().lower() in ("1", "true", "yes", "on")
        ):
            gate_res = self._gate_checker() if self._gate_checker is not None else _check_local_inference_gate()
            if not gate_res.get("ok"):
                fallback_used = True
                fallback_reason = str(gate_res.get("fallback_reason") or "thermal_gate")[:256]
            else:
                ores = self.ollama_adapter.invoke(
                    operation=operation,
                    prompt_redacted=prompt_redacted,
                    max_output_bytes=min(max_out_bytes, OLLAMA_TESTIMONY_MAX_BYTES),
                )
                backend_ms = float(ores.get("backend_ms") or 0.0)
                if ores.get("raw_output"):
                    raw_ex, ex_meta = redact_text(str(ores["raw_output"])[:4096])
                    raw_excerpt_redacted = raw_ex[:4096]
                    total_red_count += ex_meta["redaction_count"]
                    all_red_cats.update(ex_meta["redacted_categories"])

                if ores.get("ok") and isinstance(ores.get("payload"), dict):
                    cand_payload, p_meta = redact_structure(ores["payload"])
                    total_red_count += p_meta["redaction_count"]
                    all_red_cats.update(p_meta["redacted_categories"])
                    cand_model = str(ores.get("model_id") or DEFAULT_OLLAMA_MODEL)
                    cand_score, _, _ = score_oracle_output(
                        operation=operation,
                        model_id=cand_model,
                        payload=cand_payload,
                        prompt_redacted=prompt_redacted,
                        track=track,
                        sibling_tracks=siblings,
                        max_output_bytes=min(max_out_bytes, OLLAMA_TESTIMONY_MAX_BYTES),
                        max_cpr_bytes=max_cpr_bytes,
                        expected_spine_sha256=spine_sha,
                        raw_excerpt_redacted=raw_excerpt_redacted,
                    )
                    if cand_score["passed"]:
                        payload = cand_payload
                        used_backend = "ollama_local"
                        model_id = cand_model
                        preset = "local_ollama"
                        prov = str(ores.get("prov") or "testimony")
                        input_tokens = int(ores.get("input_tokens") or input_tokens)
                        output_tokens = int(ores.get("output_tokens") or 0)
                    else:
                        fallback_used = True
                        fallback_reason = "schema_reject"
                else:
                    fallback_used = True
                    fallback_reason = str(ores.get("reason") or "ollama_connect_error")[:256]

        # Tier-0 Deterministic $0 CPU Backend (always armed primary/fallback)
        if payload is None:
            tb0 = time.perf_counter()
            raw_fb = getattr(self.deterministic_backend, operation)(req_redacted)
            payload, fb_red_meta = redact_structure(raw_fb)
            total_red_count += fb_red_meta["redaction_count"]
            all_red_cats.update(fb_red_meta["redacted_categories"])
            backend_ms = round(backend_ms + (time.perf_counter() - tb0) * 1000.0, 2)
            used_backend = "deterministic_cpu"
            model_id = self.deterministic_backend.model_id
            preset = self.deterministic_backend.preset

        tv0 = time.perf_counter()
        verifier_score, utf8_bytes, output_sha256 = score_oracle_output(
            operation=operation,
            model_id=model_id,
            payload=payload,
            prompt_redacted=prompt_redacted,
            track=track,
            sibling_tracks=siblings,
            max_output_bytes=max_out_bytes,
            max_cpr_bytes=max_cpr_bytes,
            expected_spine_sha256=spine_sha,
            raw_excerpt_redacted=raw_excerpt_redacted,
        )
        verifier_ms = round((time.perf_counter() - tv0) * 1000.0, 2)
        if output_tokens <= 0:
            output_tokens = _est_tokens(utf8_bytes)

        output_status = "ok"
        if not verifier_score["checks"]["zero_foreign_track_leak"]:
            output_status = "leak_rejected"
        elif not verifier_score["checks"]["schema_valid"] or not verifier_score["checks"]["byte_budget_ok"]:
            output_status = "schema_rejected"

        safe_for_distillation = bool(
            verifier_score["passed"] and output_status == "ok" and not fallback_used
        )
        privacy_redaction = {
            "redaction_version": REDACTION_VERSION,
            "home_paths_redacted": True,
            "secrets_scrubbed": True,
            "pii_scrubbed": True,
            "redaction_count": total_red_count,
            "redacted_categories": sorted(c for c in all_red_cats if c in VALID_REDACTED_CATEGORIES),
            "safe_for_distillation": safe_for_distillation,
            "retention_class": "local_only",
        }

        total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        latency_dict = {
            "total_ms": total_ms,
            "backend_ms": round(max(0.0, backend_ms), 2),
            "verifier_ms": verifier_ms,
        }
        token_dict = {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
        }

        inputs_record: dict[str, Any] = {
            "prompt_redacted": prompt_redacted,
            "raw_input_bytes": raw_input_bytes,
            "max_output_bytes": max_out_bytes,
            "sibling_tracks": siblings,
            "thermal_regime": thermal_regime,
        }
        if _GIT_SHA_RE.match(git_head):
            inputs_record["git_head_sha"] = git_head
        if cpr_refs_clean:
            inputs_record["cpr_refs"] = cpr_refs_clean

        digest_record: dict[str, Any] = {
            "sha256": digest_sha256,
            "canonicalization": "utf8-lf-v1",
            "byte_length": digest_byte_len,
        }
        if _HEX64_RE.match(spine_sha):
            digest_record["epoch_spine_sha256"] = spine_sha
        if _HEX64_RE.match(merkle_sha):
            digest_record["merkle_root_sha256"] = merkle_sha

        teacher_out_record: dict[str, Any] = {
            "status": output_status,
            "utf8_bytes": utf8_bytes,
            "output_sha256": output_sha256,
            "payload": payload,
        }
        if raw_excerpt_redacted:
            teacher_out_record["raw_excerpt_redacted"] = raw_excerpt_redacted

        trace_record: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "trace_id": trace_id,
            "timestamp_utc": ts_utc,
            "operation": operation,
            "backend": used_backend,
            "model_id": model_id,
            "preset": preset,
            "prov": prov,
            "track": track,
            "conv_id": conv_id,
            "pool_seq": pool_seq,
            "cost_usd": round(max(0.0, cost_usd), 4),
            "fallback_used": fallback_used,
            "inputs": inputs_record,
            "context_digest": digest_record,
            "teacher_output": teacher_out_record,
            "latency_ms": latency_dict,
            "token_counts": token_dict,
            "deterministic_verifier_score": verifier_score,
            "privacy_redaction": privacy_redaction,
        }
        if fallback_reason:
            trace_record["fallback_reason"] = fallback_reason[:256]

        trace_path_str: str | None = None
        if self.write_traces:
            written = self.trace_logger.write(trace_record)
            trace_path_str = str(written)

        return OracleResult(
            ok=verifier_score["passed"] and output_status == "ok",
            operation=operation,
            backend=used_backend,
            model_id=model_id,
            status=output_status,
            payload=payload,
            utf8_bytes=utf8_bytes,
            fallback_used=fallback_used,
            fallback_reason=fallback_reason,
            trace_id=trace_id,
            trace_path=trace_path_str,
            verifier_score=verifier_score,
            privacy_redaction=privacy_redaction,
            latency_ms=latency_dict,
            token_counts=token_dict,
            cost_usd=round(max(0.0, cost_usd), 4),
            error=None if verifier_score["passed"] else "; ".join(verifier_score.get("failure_reasons") or []),
            prov=prov,
        )

    @staticmethod
    def _redact_request(
        operation: str,
        req: Any,
        track: str,
        siblings: list[str],
    ) -> tuple[Any, dict[str, Any]]:
        total_c = 0
        cats: set[str] = set()

        def _r(val: Any) -> Any:
            nonlocal total_c
            out, m = redact_structure(val)
            total_c += m["redaction_count"]
            cats.update(m["redacted_categories"])
            return out

        if operation == "weave":
            red_req = WeaveRequest(
                track=track,
                conv_id=_sanitize_conv_id(req.conv_id),
                pool_seq=req.pool_seq,
                handoffs=_r(list(req.handoffs)),
                discoveries=_r(list(req.discoveries)),
                idle_watches=_r(list(req.idle_watches)),
                spine_sha256=req.spine_sha256,
                mission=_r(req.mission),
                sibling_tracks=siblings,
                git_head_sha=req.git_head_sha,
                cpr_refs=_r(list(req.cpr_refs)),
                max_output_bytes=req.max_output_bytes,
            )
        elif operation == "shadow_crystal_update":
            red_req = ShadowCrystalRequest(
                track=track,
                conv_id=_sanitize_conv_id(req.conv_id),
                pool_seq=req.pool_seq,
                transcript_steps=_r(list(req.transcript_steps)),
                transcript_tail=_r(req.transcript_tail),
                invariants=_r(req.invariants),
                sibling_tracks=siblings,
                spine_sha256=req.spine_sha256,
                git_head_sha=req.git_head_sha,
                cpr_refs=_r(list(req.cpr_refs)),
                max_output_bytes=req.max_output_bytes,
            )
        else:
            red_req = DiffReconcileRequest(
                track=track,
                conv_id=_sanitize_conv_id(req.conv_id),
                pool_seq=req.pool_seq,
                branch_deltas=_r(list(req.branch_deltas)),
                invariant_conflicts=_r(list(req.invariant_conflicts)),
                git_diff_stat=_r(req.git_diff_stat),
                git_diff_hunks=_r(req.git_diff_hunks),
                cpr_receipts=_r(list(req.cpr_receipts)),
                sibling_tracks=siblings,
                spine_sha256=req.spine_sha256,
                merkle_root_sha256=req.merkle_root_sha256,
                git_head_sha=req.git_head_sha,
                cpr_refs=_r(list(req.cpr_refs)),
                max_output_bytes=req.max_output_bytes,
                max_cpr_bytes=req.max_cpr_bytes,
            )
        return red_req, {"redaction_count": total_c, "redacted_categories": sorted(cats)}

    def weave(self, req: WeaveRequest) -> OracleResult:
        return self._run_op("weave", req)

    def shadow_crystal_update(self, req: ShadowCrystalRequest) -> OracleResult:
        return self._run_op("shadow_crystal_update", req)

    def diff_reconcile(self, req: DiffReconcileRequest) -> OracleResult:
        return self._run_op("diff_reconcile", req)


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def main() -> int:
    ap = argparse.ArgumentParser(
        prog="braid_oracle",
        description="Braid v3.3 BraidOracle opt-in shim (default OFF via WM_BRAID_ORACLE_ENABLE=0).",
    )
    ap.add_argument(
        "--op",
        choices=("weave", "shadow_crystal_update", "diff_reconcile"),
        required=True,
        help="Oracle operation to execute",
    )
    ap.add_argument("--track", default="default", help="Track slug")
    ap.add_argument("--conv-id", default="", help="Conversation ID")
    ap.add_argument("--mission", default="", help="Mission summary")
    ap.add_argument("--input-json", default=None, help="Optional JSON file with operation request fields")
    ap.add_argument("--enable", action="store_true", help="Explicitly opt in for this invocation")
    ap.add_argument("--backend", default=None, help="Backend override (deterministic|auto|grok_teacher|muninn_v3|valkyrie_m4)")
    ap.add_argument("--json", action="store_true", help="Emit JSON result")
    args = ap.parse_args()

    extra: dict[str, Any] = {}
    if args.input_json:
        extra = json.loads(Path(args.input_json).expanduser().read_text(encoding="utf-8"))
    elif not sys.stdin.isatty():
        raw_stdin = sys.stdin.read().strip()
        if raw_stdin:
            try:
                extra = json.loads(raw_stdin)
            except json.JSONDecodeError:
                extra = {"transcript_tail": raw_stdin}

    oracle = DefaultBraidOracle(
        enable=True if args.enable else None,
        backend=args.backend,
    )
    if args.op == "weave":
        req: Any = WeaveRequest(
            track=str(extra.get("track") or args.track),
            conv_id=str(extra.get("conv_id") or args.conv_id),
            pool_seq=int(extra.get("pool_seq") or 0),
            handoffs=list(extra.get("handoffs") or []),
            discoveries=list(extra.get("discoveries") or []),
            idle_watches=list(extra.get("idle_watches") or []),
            spine_sha256=str(extra.get("spine_sha256") or ""),
            mission=str(extra.get("mission") or args.mission),
            sibling_tracks=list(extra.get("sibling_tracks") or []),
            git_head_sha=str(extra.get("git_head_sha") or ""),
            cpr_refs=list(extra.get("cpr_refs") or []),
        )
        res = oracle.weave(req)
    elif args.op == "shadow_crystal_update":
        req = ShadowCrystalRequest(
            track=str(extra.get("track") or args.track),
            conv_id=str(extra.get("conv_id") or args.conv_id),
            pool_seq=int(extra.get("pool_seq") or 0),
            transcript_steps=list(extra.get("transcript_steps") or []),
            transcript_tail=str(extra.get("transcript_tail") or ""),
            invariants=extra.get("invariants") or {},
            sibling_tracks=list(extra.get("sibling_tracks") or []),
            spine_sha256=str(extra.get("spine_sha256") or ""),
            git_head_sha=str(extra.get("git_head_sha") or ""),
            cpr_refs=list(extra.get("cpr_refs") or []),
        )
        res = oracle.shadow_crystal_update(req)
    else:
        req = DiffReconcileRequest(
            track=str(extra.get("track") or args.track),
            conv_id=str(extra.get("conv_id") or args.conv_id),
            pool_seq=int(extra.get("pool_seq") or 0),
            branch_deltas=list(extra.get("branch_deltas") or []),
            invariant_conflicts=list(extra.get("invariant_conflicts") or []),
            git_diff_stat=str(extra.get("git_diff_stat") or ""),
            git_diff_hunks=str(extra.get("git_diff_hunks") or ""),
            cpr_receipts=list(extra.get("cpr_receipts") or []),
            sibling_tracks=list(extra.get("sibling_tracks") or []),
            spine_sha256=str(extra.get("spine_sha256") or ""),
            merkle_root_sha256=str(extra.get("merkle_root_sha256") or ""),
            git_head_sha=str(extra.get("git_head_sha") or ""),
            cpr_refs=list(extra.get("cpr_refs") or []),
        )
        res = oracle.diff_reconcile(req)

    if args.json:
        print(json.dumps(res.to_dict(), indent=2, ensure_ascii=False))
    else:
        print(
            f"[braid_oracle | op={res.operation} | backend={res.backend} | "
            f"status={res.status} | score={res.verifier_score.get('score')} | "
            f"fallback={res.fallback_used}]"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
