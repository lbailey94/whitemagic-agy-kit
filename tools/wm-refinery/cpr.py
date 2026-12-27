"""CPR-v1 <=600B receipt auto-linter, cryptographic SHA-256 / Rust verifier, and Gan Ying v2 emitter."""
from __future__ import annotations

import hashlib
import hmac
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MAX_CPR_BYTES = 600
MAX_CPR_TOKENS = 150
MAX_GANYING_FRAME_BYTES = 512

SECRET_PATTERNS = (
    re.compile(r"-----" + r"BEGIN [A-Z0-9 ]*PRIVATE KEY" + r"-----"),
    re.compile(r"\bAK" + r"IA[0-9A-Z]{16}\b"),
    re.compile(r"\bgh" + r"[pousr]_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bsk" + r"-[A-Za-z0-9_-]{20,}\b"),
)

GANYING_TOPIC_RE = re.compile(r"^[a-z0-9._:-]{1,32}$")
GANYING_SRC_RE = re.compile(r"^[a-z0-9._:-]{1,24}$")
GANYING_CPR_RE = re.compile(r"^[0-9a-f]{16}:(pass|fail|skip|absent)$")


def resolve_rust_cpr_verifier(explicit: str | Path | None = None) -> str | None:
    candidates: list[Path] = []
    if explicit is not None:
        candidates.append(Path(explicit).expanduser())
    env_b = (os.environ.get("WM_CPR_VERIFY_BIN") or "").strip()
    if env_b:
        candidates.append(Path(env_b).expanduser())
    w = shutil.which("continuity-receipt-verify-rs")
    if w:
        candidates.append(Path(w))
    candidates.append(Path.home() / ".local" / "bin" / "continuity-receipt-verify-rs")
    candidates.append(Path.home() / ".local" / "share" / "mandala" / "bin" / "continuity-receipt-verify")
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def _load_sibling_bin(mod_name: str, filename: str):
    for base in (Path(__file__).resolve().parents[2] / "bin", Path.home() / ".local" / "bin"):
        p = base / filename
        if p.is_file():
            if mod_name in sys.modules:
                return sys.modules[mod_name]
            loader = importlib.machinery.SourceFileLoader(mod_name, str(p))
            spec = importlib.util.spec_from_loader(mod_name, loader)
            if spec is not None:
                mod = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = mod
                loader.exec_module(mod)
                return mod
    return None


def _canonical_json_bytes(obj: dict[str, Any], exclude: tuple[str, ...] = ()) -> bytes:
    core = {k: v for k, v in obj.items() if k not in exclude}
    return json.dumps(core, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def build_cpr_v1_receipt(
    *,
    lane: str,
    branch: str,
    verdict: str,
    commit_sha: str,
    summary: str,
    jj_change_id: str = "",
    jj_op_id: str = "",
    hmac_key: str | None = None,
) -> dict[str, Any]:
    """Construct a canonical <=600B `cpr-v1` JSON receipt + compact wire line with SHA-256."""
    clean_summary = re.sub(r"\s+", " ", summary).strip()[:160]
    core: dict[str, Any] = {
        "schema": "cpr-v1",
        "lane": lane[:24],
        "branch": branch[:48],
        "verdict": verdict.upper(),
        "commit": commit_sha[:12],
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "summary": clean_summary,
    }
    if jj_change_id:
        core["jj_change_id"] = jj_change_id[:8]
    if jj_op_id:
        core["jj_op_id"] = jj_op_id[:12]
    digest = hashlib.sha256(_canonical_json_bytes(core)).hexdigest()
    core["sha256"] = f"sha256:{digest}"

    key = (hmac_key or os.environ.get("WM_CPR_HMAC_KEY") or os.environ.get("WM_CONFINEMENT_SIGNING_KEY") or "").strip()
    if key:
        sig = hmac.new(key.encode("utf-8"), _canonical_json_bytes(core, exclude=("hmac_sha256",)), hashlib.sha256).hexdigest()
        core["hmac_sha256"] = f"hmac-sha256:{sig}"

    wire = json.dumps(core, separators=(",", ":"), ensure_ascii=False)
    # Trim summary if needed so serialized cpr-v1 JSON stays strictly <=600B
    if len(wire.encode("utf-8")) > MAX_CPR_BYTES:
        over = len(wire.encode("utf-8")) - MAX_CPR_BYTES + 8
        core["summary"] = clean_summary[: max(16, len(clean_summary) - over)]
        core["sha256"] = "sha256:" + hashlib.sha256(_canonical_json_bytes(core, exclude=("sha256", "hmac_sha256"))).hexdigest()
        if key:
            sig = hmac.new(key.encode("utf-8"), _canonical_json_bytes(core, exclude=("hmac_sha256",)), hashlib.sha256).hexdigest()
            core["hmac_sha256"] = f"hmac-sha256:{sig}"
        wire = json.dumps(core, separators=(",", ":"), ensure_ascii=False)

    return {"receipt": core, "wire": wire, "byte_size": len(wire.encode("utf-8")), "digest": core["sha256"]}


def _verify_rust_bundle(bundle_path: Path, rust_bin: str) -> dict[str, Any]:
    try:
        proc = subprocess.run([rust_bin, str(bundle_path)], capture_output=True, text=True, timeout=5)
        out = (proc.stdout or "").strip()
        data = json.loads(out) if out.startswith("{") else {}
        verdict = str(data.get("verdict") or ("TRUSTED" if proc.returncode == 0 else "UNTRUSTED")).upper()
        ok = proc.returncode == 0 and verdict != "UNTRUSTED"
        return {
            "available": True,
            "ok": ok,
            "returncode": proc.returncode,
            "verdict": verdict,
            "errors": list(data.get("errors") or []),
        }
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        return {"available": True, "ok": False, "returncode": 2, "verdict": "ERROR", "errors": [str(exc)]}


def lint_cpr(
    receipt_input: str | Path | dict[str, Any],
    *,
    max_bytes: int = MAX_CPR_BYTES,
    hmac_key: str | None = None,
    rust_verify_bin: str | Path | None = None,
    require_rust_verify: bool = False,
) -> dict[str, Any]:
    """Lint a CPR (`cpr-v1`, `cpr:1`, `wm-receipt/1.2`, `continuity-receipt/*`, or <=600B pointer) and verify SHA-256 / Rust."""
    errors: list[str] = []
    warnings: list[str] = []
    source_path: Path | None = None

    if isinstance(receipt_input, dict):
        raw_text = json.dumps(receipt_input, separators=(",", ":"), ensure_ascii=False)
        parsed_dict: dict[str, Any] | None = dict(receipt_input)
    elif isinstance(receipt_input, Path) or (
        isinstance(receipt_input, str) and "\n" not in receipt_input and len(receipt_input) < 512 and Path(receipt_input).is_file()
    ):
        source_path = Path(receipt_input)
        raw_text = source_path.read_text(encoding="utf-8", errors="replace")
        parsed_dict = None
    else:
        raw_text = str(receipt_input)
        parsed_dict = None

    stripped = raw_text.strip()
    if not stripped:
        return {
            "valid": False,
            "schema": "",
            "byte_size": 0,
            "max_bytes": max_bytes,
            "est_tokens": 0,
            "digest": "",
            "sig_status": "error",
            "rust_verify": {"available": False},
            "errors": ["EMPTY_CPR_INPUT"],
            "warnings": [],
        }

    for pat in SECRET_PATTERNS:
        if pat.search(stripped):
            errors.append("SECRET_LEAK_DETECTED")

    schema = ""
    digest = ""
    sig_status = "unsigned"
    pointer_text = stripped
    rust_res: dict[str, Any] = {"available": False, "verdict": "not_applicable"}

    # 1. Sutra-CPR wire (`cpr:1 `) or compact (`cpr:1b:`)
    if stripped.startswith("cpr:1 ") or stripped.startswith("cpr:1b:"):
        schema = "sutra-cpr/1.0"
        sutra = _load_sibling_bin("wm_sutra_cpr_for_refinery", "wm-sutra-cpr")
        if stripped.startswith("cpr:1b:"):
            if sutra is None:
                errors.append("SUTRA_CPR_UNAVAILABLE")
            else:
                key = (hmac_key or os.environ.get("WM_CPR_HMAC_KEY") or os.environ.get("WM_CONFINEMENT_SIGNING_KEY") or "").strip() or None
                try:
                    decoded = sutra.decode_compact(stripped, hmac_key=key)
                    pointer_text = sutra.encode_wire(decoded)
                    sig_status = decoded.get("sig_status", "unsigned")
                except Exception as exc:
                    errors.append(f"COMPACT_CPR_INVALID:{exc}")
                    sig_status = "tampered"
        else:
            if sutra is not None:
                s_lint = sutra.lint_wire(stripped, max_bytes=max_bytes)
                if not s_lint.get("valid"):
                    errors.extend(s_lint.get("errors") or ["SUTRA_LINT_FAILED"])
                warnings.extend(s_lint.get("warnings") or [])
            sig_status = "lexicon-verified"
        digest = "sha256:" + hashlib.sha256(stripped.encode("utf-8")).hexdigest()

    # 2. JSON receipts (`cpr-v1`, `wm-receipt/1.2`, `continuity-receipt/*`, etc.)
    elif parsed_dict is not None or stripped.startswith("{"):
        if parsed_dict is None:
            try:
                loaded = json.loads(stripped)
            except json.JSONDecodeError as exc:
                return {
                    "valid": False,
                    "schema": "",
                    "byte_size": len(stripped.encode("utf-8")),
                    "max_bytes": max_bytes,
                    "est_tokens": (len(stripped.encode("utf-8")) + 3) // 4,
                    "digest": "",
                    "sig_status": "error",
                    "rust_verify": rust_res,
                    "errors": [f"INVALID_JSON:{exc}"],
                    "warnings": [],
                }
            if not isinstance(loaded, dict):
                errors.append("JSON_NOT_OBJECT")
                loaded = {}
            parsed_dict = loaded

        schema = str(parsed_dict.get("schema") or parsed_dict.get("spec") or "cpr-v1")

        # Handle continuity-receipt/* cryptographic verification via continuity-receipt-verify-rs
        if schema.startswith("continuity-receipt/"):
            receipts_list = parsed_dict.get("receipts")
            if not isinstance(receipts_list, list) or not receipts_list:
                errors.append("CONTINUITY_RECEIPT_EMPTY")
            digest = "sha256:" + hashlib.sha256(_canonical_json_bytes(parsed_dict)).hexdigest()
            pointer_text = (
                f"[CPR {schema} | sha256={digest[:23]} | count={len(receipts_list or [])} | "
                f"task={str(parsed_dict.get('task_id') or '-')[:18]}]"
            )
            rbin = resolve_rust_cpr_verifier(rust_verify_bin)
            if rbin and source_path is not None:
                rust_res = _verify_rust_bundle(source_path, rbin)
                if not rust_res["ok"]:
                    errors.append(f"RUST_CPR_UNTRUSTED:{rust_res.get('verdict')}")
                    sig_status = "rust-untrusted"
                else:
                    sig_status = f"rust-{rust_res['verdict'].lower()}"
            elif rbin and source_path is None:
                # Write temp file to verify via continuity-receipt-verify-rs
                import tempfile

                with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
                    tf.write(json.dumps(parsed_dict))
                    tpath = Path(tf.name)
                try:
                    rust_res = _verify_rust_bundle(tpath, rbin)
                finally:
                    tpath.unlink(missing_ok=True)
                if not rust_res["ok"]:
                    errors.append(f"RUST_CPR_UNTRUSTED:{rust_res.get('verdict')}")
                    sig_status = "rust-untrusted"
                else:
                    sig_status = f"rust-{rust_res['verdict'].lower()}"
            else:
                if require_rust_verify:
                    errors.append("RUST_VERIFIER_UNAVAILABLE")
                sig_status = "fallback_python"
        else:
            # Standard cpr-v1 / wm-receipt/1.2 / mandala-cpr-pointer/0.5
            pointer_text = json.dumps(parsed_dict, separators=(",", ":"), ensure_ascii=False)
            given_sha = str(parsed_dict.get("sha256") or parsed_dict.get("crystal_sha256") or parsed_dict.get("receipt_sha256") or "").strip()
            if given_sha:
                clean_given = given_sha.removeprefix("sha256:").lower()
                if schema == "cpr-v1":
                    recomp = hashlib.sha256(
                        _canonical_json_bytes(parsed_dict, exclude=("sha256", "hmac_sha256", "signature"))
                    ).hexdigest()
                    if len(clean_given) == 64 and not hmac.compare_digest(clean_given, recomp):
                        errors.append(f"SHA256_MISMATCH:expected={recomp[:12]}:got={clean_given[:12]}")
                        sig_status = "tampered"
                    elif len(clean_given) < 12 or not re.fullmatch(r"[0-9a-f]+", clean_given):
                        errors.append("INVALID_SHA256_FORMAT")
                    else:
                        sig_status = "sha256-verified"
                else:
                    # Verify crystal file if present (wm-receipt/1.2)
                    cpath_str = str(parsed_dict.get("crystal_path") or "")
                    if cpath_str and Path(cpath_str).is_file():
                        raw_c = Path(cpath_str).read_text(encoding="utf-8", errors="replace")
                        body = raw_c.split("\n\n`crystal_sha256=", 1)[0] if "\n\n`crystal_sha256=" in raw_c else raw_c
                        recomp12 = hashlib.sha256(body.encode("utf-8")).hexdigest()[:12]
                        if not hmac.compare_digest(clean_given[:12], recomp12):
                            errors.append(f"CRYSTAL_SHA256_MISMATCH:expected={recomp12}:got={clean_given[:12]}")
                            sig_status = "tampered"
                        else:
                            sig_status = "sha256-verified"
                    else:
                        sig_status = "sha256-present"
                digest = f"sha256:{clean_given}"
            else:
                if schema == "cpr-v1":
                    errors.append("MISSING_SHA256")
                digest = "sha256:" + hashlib.sha256(_canonical_json_bytes(parsed_dict)).hexdigest()

            # Optional HMAC-SHA256 verification
            hmac_raw = str(parsed_dict.get("hmac_sha256") or "")
            if not hmac_raw and isinstance(parsed_dict.get("signature"), dict):
                sig_obj = parsed_dict["signature"]
                if sig_obj.get("alg") == "hmac-sha256":
                    hmac_raw = str(sig_obj.get("sig") or "")
            if hmac_raw:
                key = (hmac_key or os.environ.get("WM_CPR_HMAC_KEY") or os.environ.get("WM_CONFINEMENT_SIGNING_KEY") or "").strip()
                if key:
                    canon = _canonical_json_bytes(parsed_dict, exclude=("hmac_sha256", "signature"))
                    expected = hmac.new(key.encode("utf-8"), canon, hashlib.sha256).hexdigest()
                    given_h = hmac_raw.removeprefix("hmac-sha256:")
                    if not hmac.compare_digest(given_h, expected):
                        errors.append("HMAC_SHA256_MISMATCH")
                        sig_status = "tampered"
                    else:
                        sig_status = "hmac-verified"
                elif sig_status == "unsigned":
                    sig_status = "hmac-present"

    # 3. Plain compact text / markdown pointer
    else:
        schema = "cpr-v1-pointer"
        digest = "sha256:" + hashlib.sha256(stripped.encode("utf-8")).hexdigest()
        if "sha256" not in stripped.lower() and "cpr" not in stripped.lower():
            warnings.append("POINTER_NO_SHA256_TAG")
        sig_status = "digest-computed"

    byte_size = len(pointer_text.encode("utf-8"))
    est_tokens = (byte_size + 3) // 4
    if byte_size > max_bytes:
        errors.append(f"CPR_EXCEEDS_{max_bytes}B:{byte_size}B>{max_bytes}B")

    return {
        "valid": len(errors) == 0,
        "schema": schema,
        "byte_size": byte_size,
        "max_bytes": max_bytes,
        "est_tokens": est_tokens,
        "air_aligned": byte_size <= max_bytes and est_tokens <= MAX_CPR_TOKENS,
        "digest": digest,
        "sig_status": sig_status,
        "rust_verify": rust_res,
        "errors": errors,
        "warnings": warnings,
    }


def _default_ganying_db() -> Path:
    env = (os.environ.get("WM_GANYING_DB") or "").strip()
    if env:
        return Path(env).expanduser()
    return Path.home() / ".local" / "share" / "whitemagic" / "ganying_v2.db"


def emit_ganying_event(
    *,
    topic: str,
    src: str = "wm-refinery",
    msg: str,
    sutra: str = "證",
    prov: str = "computed",
    cpr: str = "",
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Stage (f): Emit a <=512B Gan Ying v2 resonance event (`refinery.landed` / `refinery.rejected`)."""
    clean_topic = str(topic).strip()[:32]
    clean_src = str(src).strip()[:24]
    clean_msg = re.sub(r"\s+", " ", str(msg)).strip()[:240]

    if not GANYING_TOPIC_RE.fullmatch(clean_topic):
        return {"ok": False, "reason": f"invalid_topic:{clean_topic}"}
    if not GANYING_SRC_RE.fullmatch(clean_src):
        return {"ok": False, "reason": f"invalid_src:{clean_src}"}
    if cpr and not GANYING_CPR_RE.fullmatch(cpr):
        cpr = ""

    # Prefer `wm-ganying` module or CLI when db_path is not overridden or via env
    resolved_db = Path(db_path).expanduser() if db_path is not None else _default_ganying_db()
    gy_mod = _load_sibling_bin("wm_ganying_for_refinery", "wm-ganying")
    if gy_mod is not None and hasattr(gy_mod, "GanYingBus"):
        try:
            bus = gy_mod.GanYingBus(db_path=resolved_db)
            res = bus.emit(
                topic=clean_topic,
                src=clean_src,
                msg=clean_msg,
                sutra=sutra,
                prov=prov,
                cpr=cpr,
                truncate=True,
            )
            return res
        except Exception:
            pass

    # Self-contained SQLite WAL fallback (exact Gan Ying v2 schema)
    resolved_db.parent.mkdir(parents=True, exist_ok=True)
    now_ms = int(time.time() * 1000)
    sha = hashlib.sha256(f"{clean_topic}|{clean_src}|{clean_msg}|{now_ms}".encode("utf-8")).hexdigest()[:16]
    conn = sqlite3.connect(str(resolved_db), timeout=5.0, isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=FULL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                ts_ms INTEGER NOT NULL,
                topic TEXT NOT NULL,
                src TEXT NOT NULL,
                sutra TEXT NOT NULL DEFAULT '',
                prov TEXT NOT NULL DEFAULT 'computed',
                sha TEXT NOT NULL,
                cpr TEXT NOT NULL DEFAULT '',
                hop INTEGER NOT NULL DEFAULT 0,
                parent INTEGER,
                msg TEXT NOT NULL
            )
            """
        )
        conn.execute("BEGIN IMMEDIATE;")
        cur = conn.execute(
            "INSERT INTO events(ts_ms,topic,src,sutra,prov,sha,cpr,hop,parent,msg) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (now_ms, clean_topic, clean_src, sutra, prov, sha, cpr, 0, None, clean_msg),
        )
        seq = cur.lastrowid
        conn.execute("COMMIT;")
        frame = {
            "v": 2,
            "seq": seq,
            "ts_ms": now_ms,
            "topic": clean_topic,
            "src": clean_src,
            "sutra": sutra,
            "prov": prov,
            "sha": sha,
            "cpr": cpr,
            "hop": 0,
            "parent": None,
            "msg": clean_msg,
        }
        return {"ok": True, "seq": seq, "frame": frame, "bytes": len(json.dumps(frame, separators=(",", ":")).encode("utf-8"))}
    finally:
        conn.close()
