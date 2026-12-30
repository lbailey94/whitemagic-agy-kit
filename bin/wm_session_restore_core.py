#!/usr/bin/env python3
"""
wm_session_restore_core.py — SQLite WAL + FTS5 session retrieval, export & resume core.
"""
from __future__ import annotations

import datetime as dt
import io
import json
import os
import re
import shlex
import sqlite3
import subprocess
import tarfile
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

AGY_NS = uuid.uuid5(uuid.NAMESPACE_URL, "whitemagic:agy-bridge")

DEFAULT_DB = Path(os.environ.get("WM_SESSION_RESTORE_DB") or os.path.expanduser("~/.local/share/whitemagic/session_restore.db"))
DEFAULT_SESSION_LOG = Path(os.path.expanduser("~/.local/share/whitemagic/gen3/session_log.jsonl"))
DEFAULT_IDE_ROOT = Path(os.path.expanduser("~/.gemini/antigravity"))
DEFAULT_CLI_ROOT = Path(os.path.expanduser("~/.gemini/antigravity-cli"))
DEFAULT_ID_MAP = Path(os.path.expanduser("~/.local/share/whitemagic/agy_id_map.json"))
DEFAULT_VAULT_MANIFEST = Path(os.path.expanduser("~/.local/share/whitemagic/agy_vault/manifest.jsonl"))
DEFAULT_WATERFALL_DIR = Path(os.path.expanduser("~/.local/share/whitemagic/waterfall"))
DEFAULT_CAPSULE_DIR = Path(os.path.expanduser("~/.local/state/whitemagic/restore_capsules"))

AGY_TITLE_RE = re.compile(r"^\[agy:([^\]]+)\]")
UUID_PREFIX_RE = re.compile(r"^[0-9a-fA-F-]{4,36}$")


def deterministic_wm_sid(cid: str) -> str:
    return str(uuid.uuid5(AGY_NS, f"agy:{cid}"))


MIN_VALID_TS = 946684800  # 2000-01-01T00:00:00Z (filters Go zero-time 0001-01-01)


def parse_timestamp(val: Any) -> Optional[int]:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        v = float(val)
        if v <= 0:
            return None
        if v > 1e16:
            ts = int(v / 1e9)
        elif v > 1e13:
            ts = int(v / 1e6)
        elif v > 1e10:
            ts = int(v / 1e3)
        else:
            ts = int(v)
        return ts if ts >= MIN_VALID_TS else None
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        if s.isdigit():
            return parse_timestamp(int(s))
        # Handle YYYY-MM-DD or ISO-8601 with nanoseconds
        s_norm = s.replace("Z", "+00:00")
        # Truncate fractional seconds > 6 digits for fromisoformat
        m = re.match(r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})(\.\d+)?([+-]\d{2}:\d{2})?$", s_norm)
        if m:
            base, frac, tz = m.groups()
            frac6 = (frac[:7] if frac else "")
            s_norm = f"{base}{frac6}{tz or ''}"
        try:
            d = dt.datetime.fromisoformat(s_norm)
            if d.tzinfo is None:
                d = d.replace(tzinfo=dt.timezone.utc)
            ts = int(d.timestamp())
            return ts if ts >= MIN_VALID_TS else None
        except ValueError:
            try:
                d = dt.datetime.strptime(s[:10], "%Y-%m-%d").replace(tzinfo=dt.timezone.utc)
                ts = int(d.timestamp())
                return ts if ts >= MIN_VALID_TS else None
            except ValueError:
                return None
    return None


def fmt_ts(ts: Optional[int]) -> str:
    if not ts or ts < MIN_VALID_TS:
        return "unknown"
    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")


def extract_track_from_title(title: Optional[str]) -> Optional[str]:
    if not title:
        return None
    m = AGY_TITLE_RE.match(title.strip())
    if m:
        t = m.group(1).strip()
        if t and t != "agy":
            return t
    return None


def open_db(db_path: Path, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        if not db_path.exists():
            raise FileNotFoundError(f"Database not found: {db_path}")
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA mmap_size=268435456")
        conn.execute("PRAGMA cache_size=-65536")
        return conn
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA mmap_size=268435456")
    conn.execute("PRAGMA cache_size=-65536")
    return conn


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    ide_conversation_id TEXT,
    source_store TEXT,
    title TEXT,
    track TEXT,
    started_at INTEGER,
    updated_at INTEGER,
    turn_count INTEGER DEFAULT 0,
    brain_dir TEXT,
    vault_bundle_path TEXT,
    vault_sha256 TEXT,
    summary TEXT,
    artifacts_json TEXT,
    waterfall_crystal TEXT,
    metadata_json TEXT
);

CREATE TABLE IF NOT EXISTS turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    role TEXT,
    turn_type TEXT,
    timestamp INTEGER,
    content TEXT,
    UNIQUE(session_id, seq)
);

CREATE TABLE IF NOT EXISTS sync_meta (
    source_key TEXT PRIMARY KEY,
    mtime_ns INTEGER DEFAULT 0,
    size_bytes INTEGER DEFAULT 0,
    updated_at INTEGER DEFAULT 0,
    extra_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_sessions_ide_cid ON sessions(ide_conversation_id);
CREATE INDEX IF NOT EXISTS idx_sessions_track ON sessions(track);
CREATE INDEX IF NOT EXISTS idx_sessions_updated_at ON sessions(updated_at);
CREATE INDEX IF NOT EXISTS idx_sessions_source_store ON sessions(source_store);
CREATE INDEX IF NOT EXISTS idx_turns_session_seq ON turns(session_id, seq);

CREATE VIRTUAL TABLE IF NOT EXISTS sessions_fts USING fts5(
    session_id,
    ide_conversation_id,
    title,
    track,
    summary,
    artifacts_text,
    tokenize='porter unicode61'
);

CREATE VIRTUAL TABLE IF NOT EXISTS turns_fts USING fts5(
    content,
    content='turns',
    content_rowid='id',
    tokenize='porter unicode61'
);
"""

TRIGGERS_SQL = """
CREATE TRIGGER IF NOT EXISTS turns_ai AFTER INSERT ON turns BEGIN
    INSERT INTO turns_fts(rowid, content) VALUES (new.id, new.content);
END;
CREATE TRIGGER IF NOT EXISTS turns_ad AFTER DELETE ON turns BEGIN
    INSERT INTO turns_fts(turns_fts, rowid, content) VALUES ('delete', old.id, old.content);
END;
CREATE TRIGGER IF NOT EXISTS turns_au AFTER UPDATE ON turns BEGIN
    INSERT INTO turns_fts(turns_fts, rowid, content) VALUES ('delete', old.id, old.content);
    INSERT INTO turns_fts(rowid, content) VALUES (new.id, new.content);
END;
"""

DROP_TRIGGERS_SQL = """
DROP TRIGGER IF EXISTS turns_ai;
DROP TRIGGER IF EXISTS turns_ad;
DROP TRIGGER IF EXISTS turns_au;
"""


def init_schema(conn: sqlite3.Connection, with_triggers: bool = True) -> None:
    conn.executescript(SCHEMA_SQL)
    if with_triggers:
        conn.executescript(TRIGGERS_SQL)
    conn.commit()


def load_id_map(id_map_path: Path) -> Tuple[Dict[str, dict], Dict[str, dict]]:
    by_wm: Dict[str, dict] = {}
    by_cid: Dict[str, dict] = {}
    if not id_map_path.exists():
        return by_wm, by_cid
    try:
        data = json.loads(id_map_path.read_text(encoding="utf-8"))
        if isinstance(data.get("by_wm_sid"), dict):
            by_wm.update(data["by_wm_sid"])
        if isinstance(data.get("by_ide_cid"), dict):
            by_cid.update(data["by_ide_cid"])
        for entry in data.get("entries", []):
            if not isinstance(entry, dict):
                continue
            wsid = entry.get("wm_sid")
            cid = entry.get("ide_conversation_id")
            if wsid and wsid not in by_wm:
                by_wm[wsid] = entry
            if cid and cid not in by_cid:
                by_cid[cid] = entry
    except Exception:
        pass
    return by_wm, by_cid


def load_vault_manifest(manifest_path: Path) -> Dict[str, dict]:
    """Return mapping keyed by both cid and wm_sid."""
    by_key: Dict[str, dict] = {}
    if not manifest_path.exists():
        return by_key
    try:
        with manifest_path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                cid = rec.get("cid")
                wsid = rec.get("wm_sid")
                if cid:
                    by_key[cid] = rec
                if wsid:
                    by_key[wsid] = rec
    except Exception:
        pass
    return by_key


def scan_waterfall_crystals(waterfall_dir: Path) -> Tuple[Dict[str, Path], Dict[str, Path]]:
    """Return (by_track, by_cid_or_prefix) crystal paths."""
    by_track: Dict[str, Path] = {}
    by_cid: Dict[str, Path] = {}
    if not waterfall_dir.exists():
        return by_track, by_cid
    uuid_re = re.compile(r"\b([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b")
    for crystal in waterfall_dir.glob("*/LATEST_TURN0_CRYSTAL.md"):
        track = crystal.parent.name
        by_track[track] = crystal
        try:
            head = crystal.read_text(encoding="utf-8", errors="replace")[:4096]
            for m in uuid_re.findall(head):
                by_cid.setdefault(m, crystal)
                by_cid.setdefault(m[:8], crystal)
        except Exception:
            pass
    return by_track, by_cid


def scan_brain_dirs(ide_root: Path, cli_root: Path) -> Dict[str, Tuple[str, Path, List[str]]]:
    """Return {cid: (source_store, brain_path, artifact_paths)}."""
    found: Dict[str, Tuple[str, Path, List[str]]] = {}
    for store, root in [("ide", ide_root), ("cli", cli_root)]:
        broot = root / "brain"
        if not broot.exists():
            continue
        try:
            with os.scandir(broot) as it:
                for entry in it:
                    if not entry.is_dir():
                        continue
                    cid = entry.name
                    if len(cid) < 8:
                        continue
                    cpath = Path(entry.path)
                    artifacts: List[str] = []
                    try:
                        with os.scandir(cpath) as sub:
                            for fentry in sub:
                                if fentry.is_file() and fentry.name.endswith((".md", ".txt", ".json")):
                                    artifacts.append(fentry.path)
                    except Exception:
                        pass
                    found[cid] = (store, cpath, sorted(artifacts))
        except Exception:
            pass
    return found


def read_summary_db(db_path: Path) -> List[dict]:
    rows: List[dict] = []
    if not db_path.exists():
        return rows
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        cur = conn.execute(
            "SELECT conversation_id, title, preview, step_count, last_modified_time, "
            "workspace_uris, source, agent_name, last_user_input_time FROM conversation_summaries"
        )
        for r in cur:
            rows.append(dict(r))
        conn.close()
    except Exception:
        pass
    return rows


def _get_sync_meta(conn: sqlite3.Connection, key: str) -> Optional[dict]:
    row = conn.execute("SELECT mtime_ns, size_bytes, updated_at, extra_json FROM sync_meta WHERE source_key=?", (key,)).fetchone()
    if not row:
        return None
    extra = {}
    if row["extra_json"]:
        try:
            extra = json.loads(row["extra_json"])
        except Exception:
            pass
    return {"mtime_ns": row["mtime_ns"], "size_bytes": row["size_bytes"], "updated_at": row["updated_at"], "extra": extra}


def _set_sync_meta(conn: sqlite3.Connection, key: str, mtime_ns: int, size_bytes: int, extra: Optional[dict] = None) -> None:
    conn.execute(
        "INSERT INTO sync_meta(source_key, mtime_ns, size_bytes, updated_at, extra_json) "
        "VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(source_key) DO UPDATE SET mtime_ns=excluded.mtime_ns, size_bytes=excluded.size_bytes, "
        "updated_at=excluded.updated_at, extra_json=excluded.extra_json",
        (key, mtime_ns, size_bytes, int(time.time()), json.dumps(extra or {})),
    )


def _merge_session(sessions_map: Dict[str, dict], sid: str, patch: dict) -> dict:
    cur = sessions_map.get(sid)
    if cur is None:
        cur = {
            "session_id": sid,
            "ide_conversation_id": None,
            "source_store": None,
            "title": None,
            "track": None,
            "started_at": None,
            "updated_at": None,
            "turn_count": 0,
            "brain_dir": None,
            "vault_bundle_path": None,
            "vault_sha256": None,
            "summary": None,
            "artifacts": [],
            "waterfall_crystal": None,
            "metadata": {},
        }
        sessions_map[sid] = cur
    for k, v in patch.items():
        if v is None or v == "":
            continue
        if k == "started_at":
            if v < MIN_VALID_TS:
                continue
            if cur["started_at"] is None or v < cur["started_at"]:
                cur["started_at"] = v
        elif k == "updated_at":
            if v < MIN_VALID_TS:
                continue
            if cur["updated_at"] is None or v > cur["updated_at"]:
                cur["updated_at"] = v
        elif k == "turn_count":
            if v > (cur["turn_count"] or 0):
                cur["turn_count"] = v
        elif k == "artifacts":
            existing = set(cur["artifacts"])
            for a in v:
                if a not in existing:
                    cur["artifacts"].append(a)
                    existing.add(a)
        elif k == "metadata":
            cur["metadata"].update(v)
        elif k == "source_store":
            # Prefer specific ide/cli over gen3/unknown
            if cur["source_store"] in (None, "", "gen3", "unknown") or v in ("ide", "cli"):
                if cur["source_store"] not in ("ide", "cli") or v in ("ide", "cli"):
                    cur["source_store"] = v
        else:
            if not cur.get(k):
                cur[k] = v
    return cur


def index_corpus(
    db_path: Path = DEFAULT_DB,
    session_log: Path = DEFAULT_SESSION_LOG,
    ide_root: Path = DEFAULT_IDE_ROOT,
    cli_root: Path = DEFAULT_CLI_ROOT,
    id_map_path: Path = DEFAULT_ID_MAP,
    vault_manifest_path: Path = DEFAULT_VAULT_MANIFEST,
    waterfall_dir: Path = DEFAULT_WATERFALL_DIR,
    full: bool = False,
) -> dict:
    t0 = time.perf_counter()
    conn = open_db(db_path, readonly=False)
    init_schema(conn, with_triggers=not full)

    if full:
        conn.executescript(DROP_TRIGGERS_SQL)
        conn.execute("DELETE FROM turns")
        conn.execute("DELETE FROM sessions")
        conn.execute("DELETE FROM sessions_fts")
        conn.execute("DELETE FROM sync_meta")
        conn.commit()

    by_wm_map, by_cid_map = load_id_map(id_map_path)
    vault_map = load_vault_manifest(vault_manifest_path)
    crystals_by_track, crystals_by_cid = scan_waterfall_crystals(waterfall_dir)
    brain_dirs = scan_brain_dirs(ide_root, cli_root)

    sessions_map: Dict[str, dict] = {}
    if not full:
        for r in conn.execute("SELECT * FROM sessions"):
            arts = []
            if r["artifacts_json"]:
                try:
                    arts = json.loads(r["artifacts_json"])
                except Exception:
                    pass
            meta = {}
            if r["metadata_json"]:
                try:
                    meta = json.loads(r["metadata_json"])
                except Exception:
                    pass
            sessions_map[r["session_id"]] = {
                "session_id": r["session_id"],
                "ide_conversation_id": r["ide_conversation_id"],
                "source_store": r["source_store"],
                "title": r["title"],
                "track": r["track"],
                "started_at": r["started_at"],
                "updated_at": r["updated_at"],
                "turn_count": r["turn_count"] or 0,
                "brain_dir": r["brain_dir"],
                "vault_bundle_path": r["vault_bundle_path"],
                "vault_sha256": r["vault_sha256"],
                "summary": r["summary"],
                "artifacts": arts,
                "waterfall_crystal": r["waterfall_crystal"],
                "metadata": meta,
            }

    # 1. Process session_log.jsonl (incremental by byte offset when possible)
    turns_inserted = 0
    sl_bytes_read = 0
    if session_log.exists():
        st = session_log.stat()
        meta = None if full else _get_sync_meta(conn, "session_log")
        start_offset = 0
        if meta and meta["extra"].get("byte_offset") and st.st_size >= meta["extra"]["byte_offset"]:
            if st.st_mtime_ns == meta["mtime_ns"] and st.st_size == meta["size_bytes"]:
                start_offset = st.st_size
            else:
                start_offset = int(meta["extra"]["byte_offset"])

        if start_offset < st.st_size:
            seq_counters: Dict[str, int] = {}
            if start_offset > 0:
                for r in conn.execute("SELECT session_id, COALESCE(MAX(seq), 0) AS mseq FROM turns GROUP BY session_id"):
                    seq_counters[r["session_id"]] = int(r["mseq"])

            turn_batch: List[Tuple[str, int, str, str, Optional[int], str]] = []
            with session_log.open("rb") as f:
                f.seek(start_offset)
                while True:
                    raw = f.readline()
                    if not raw:
                        break
                    sl_bytes_read += len(raw)
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    sid = obj.get("session_id")
                    if not sid:
                        continue
                    ts = parse_timestamp(obj.get("timestamp"))
                    rec_type = obj.get("type") or obj.get("turn_type")
                    title = obj.get("title")
                    track = obj.get("track") or extract_track_from_title(title)
                    cid = obj.get("ide_conversation_id")
                    s_store = obj.get("source_store")
                    b_dir = obj.get("brain_dir")

                    if rec_type == "session_start":
                        _merge_session(sessions_map, sid, {
                            "ide_conversation_id": cid,
                            "source_store": s_store or "gen3",
                            "title": title,
                            "track": track,
                            "started_at": ts,
                            "updated_at": ts,
                            "brain_dir": b_dir,
                        })
                    else:
                        seq = obj.get("seq")
                        if seq is None:
                            seq = seq_counters.get(sid, 0) + 1
                        else:
                            seq = int(seq)
                        if seq > seq_counters.get(sid, 0):
                            seq_counters[sid] = seq
                        content = obj.get("content") or ""
                        role = obj.get("role") or "unknown"
                        ttype = obj.get("turn_type") or "turn"
                        _merge_session(sessions_map, sid, {
                            "ide_conversation_id": cid,
                            "source_store": s_store or "gen3",
                            "track": track,
                            "started_at": ts,
                            "updated_at": ts,
                            "brain_dir": b_dir,
                        })
                        if sid in sessions_map:
                            sessions_map[sid]["turn_count"] = max(sessions_map[sid]["turn_count"] or 0, seq)
                        turn_batch.append((sid, seq, role, ttype, ts, content))
                        if len(turn_batch) >= 5000:
                            conn.executemany(
                                "INSERT OR IGNORE INTO turns(session_id, seq, role, turn_type, timestamp, content) "
                                "VALUES (?, ?, ?, ?, ?, ?)",
                                turn_batch,
                            )
                            turns_inserted += len(turn_batch)
                            turn_batch.clear()
                end_offset = f.tell()
            if turn_batch:
                conn.executemany(
                    "INSERT OR IGNORE INTO turns(session_id, seq, role, turn_type, timestamp, content) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    turn_batch,
                )
                turns_inserted += len(turn_batch)
                turn_batch.clear()
            _set_sync_meta(conn, "session_log", st.st_mtime_ns, st.st_size, {"byte_offset": end_offset})

    # 2. IDE & CLI conversation_summaries.db
    for store, root in [("ide", ide_root), ("cli", cli_root)]:
        cdb = root / "conversation_summaries.db"
        if not cdb.exists():
            continue
        st = cdb.stat()
        meta = None if full else _get_sync_meta(conn, f"summary_db:{store}")
        if meta and meta["mtime_ns"] == st.st_mtime_ns and meta["size_bytes"] == st.st_size:
            continue
        for row in read_summary_db(cdb):
            cid = row.get("conversation_id")
            if not cid:
                continue
            mapped = by_cid_map.get(cid)
            wsid = (mapped.get("wm_sid") if mapped else None) or deterministic_wm_sid(cid)
            ts = parse_timestamp(row.get("last_modified_time")) or parse_timestamp(row.get("last_user_input_time"))
            _merge_session(sessions_map, wsid, {
                "ide_conversation_id": cid,
                "source_store": store,
                "title": row.get("title") or f"Antigravity {store.upper()} session {cid[:8]}",
                "updated_at": ts,
                "started_at": ts,
                "turn_count": int(row.get("step_count") or 0),
                "summary": row.get("preview") or None,
                "metadata": {
                    "workspace_uris": row.get("workspace_uris"),
                    "agent_name": row.get("agent_name"),
                    "source": row.get("source"),
                },
            })
        _set_sync_meta(conn, f"summary_db:{store}", st.st_mtime_ns, st.st_size)

    # 3. Brain dirs
    for cid, (store, bpath, artifacts) in brain_dirs.items():
        mapped = by_cid_map.get(cid)
        wsid = (mapped.get("wm_sid") if mapped else None) or deterministic_wm_sid(cid)
        _merge_session(sessions_map, wsid, {
            "ide_conversation_id": cid,
            "source_store": store,
            "brain_dir": str(bpath),
            "artifacts": artifacts,
        })

    # 4. ID map enrichment
    for wsid, entry in by_wm_map.items():
        cid = entry.get("ide_conversation_id")
        _merge_session(sessions_map, wsid, {
            "ide_conversation_id": cid,
            "source_store": entry.get("source_store"),
            "title": entry.get("title"),
            "brain_dir": entry.get("brain_dir"),
            "track": entry.get("track"),
        })

    # 5. Vault manifest enrichment
    for key, vrec in vault_map.items():
        wsid = vrec.get("wm_sid") or (deterministic_wm_sid(vrec["cid"]) if vrec.get("cid") else None)
        if not wsid:
            continue
        _merge_session(sessions_map, wsid, {
            "ide_conversation_id": vrec.get("cid"),
            "source_store": vrec.get("source_store"),
            "title": vrec.get("title"),
            "started_at": parse_timestamp(vrec.get("created_at")),
            "updated_at": parse_timestamp(vrec.get("updated_at")),
            "vault_bundle_path": vrec.get("bundle_path"),
            "vault_sha256": vrec.get("sha256"),
            "artifacts": vrec.get("artifact_paths") or [],
        })

    # 6. Waterfall crystals linking
    for sid, s in sessions_map.items():
        if s.get("waterfall_crystal"):
            continue
        track = s.get("track")
        cid = s.get("ide_conversation_id")
        crystal = None
        if track and track in crystals_by_track:
            crystal = crystals_by_track[track]
        elif cid and cid in crystals_by_cid:
            crystal = crystals_by_cid[cid]
        elif cid and cid[:8] in crystals_by_cid:
            crystal = crystals_by_cid[cid[:8]]
        if crystal:
            s["waterfall_crystal"] = str(crystal)

    # 7. Persist sessions
    sess_rows = []
    fts_rows = []
    for sid, s in sessions_map.items():
        arts = s.get("artifacts") or []
        arts_json = json.dumps(arts)
        meta_json = json.dumps(s.get("metadata") or {})
        sess_rows.append((
            sid,
            s.get("ide_conversation_id"),
            s.get("source_store") or "gen3",
            s.get("title"),
            s.get("track"),
            s.get("started_at"),
            s.get("updated_at"),
            int(s.get("turn_count") or 0),
            s.get("brain_dir"),
            s.get("vault_bundle_path"),
            s.get("vault_sha256"),
            s.get("summary"),
            arts_json,
            s.get("waterfall_crystal"),
            meta_json,
        ))
        arts_text = " ".join(Path(a).name for a in arts)
        fts_rows.append((
            sid,
            s.get("ide_conversation_id") or "",
            s.get("title") or "",
            s.get("track") or "",
            s.get("summary") or "",
            arts_text,
        ))

    conn.executemany(
        "INSERT INTO sessions(session_id, ide_conversation_id, source_store, title, track, "
        "started_at, updated_at, turn_count, brain_dir, vault_bundle_path, vault_sha256, "
        "summary, artifacts_json, waterfall_crystal, metadata_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(session_id) DO UPDATE SET "
        "ide_conversation_id=COALESCE(excluded.ide_conversation_id, sessions.ide_conversation_id), "
        "source_store=COALESCE(excluded.source_store, sessions.source_store), "
        "title=COALESCE(excluded.title, sessions.title), "
        "track=COALESCE(excluded.track, sessions.track), "
        "started_at=COALESCE(excluded.started_at, sessions.started_at), "
        "updated_at=NULLIF(MAX(COALESCE(sessions.updated_at,0), COALESCE(excluded.updated_at,0)), 0), "
        "turn_count=MAX(COALESCE(sessions.turn_count,0), COALESCE(excluded.turn_count,0)), "
        "brain_dir=COALESCE(excluded.brain_dir, sessions.brain_dir), "
        "vault_bundle_path=COALESCE(excluded.vault_bundle_path, sessions.vault_bundle_path), "
        "vault_sha256=COALESCE(excluded.vault_sha256, sessions.vault_sha256), "
        "summary=COALESCE(excluded.summary, sessions.summary), "
        "artifacts_json=excluded.artifacts_json, "
        "waterfall_crystal=COALESCE(excluded.waterfall_crystal, sessions.waterfall_crystal), "
        "metadata_json=excluded.metadata_json",
        sess_rows,
    )

    conn.execute("DELETE FROM sessions_fts")
    conn.executemany(
        "INSERT INTO sessions_fts(session_id, ide_conversation_id, title, track, summary, artifacts_text) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        fts_rows,
    )

    if full:
        conn.execute("INSERT INTO turns_fts(turns_fts) VALUES ('rebuild')")
        conn.executescript(TRIGGERS_SQL)

    conn.commit()
    total_sessions = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
    total_turns = conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
    conn.close()
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "status": "ok",
        "mode": "full" if full else "incremental",
        "sessions_total": total_sessions,
        "turns_total": total_turns,
        "turns_added": turns_inserted,
        "session_log_bytes_read": sl_bytes_read,
        "elapsed_ms": elapsed_ms,
        "db_path": str(db_path),
    }


def _sanitize_fts_query(query: str) -> str:
    q = query.strip()
    if not q:
        return ""
    tokens = re.findall(r'"[^"]+"|[^\s]+', q)
    safe_parts: List[str] = []
    for tok in tokens:
        if tok in ("AND", "OR", "NOT") and safe_parts:
            safe_parts.append(tok)
            continue
        if tok.startswith('"') and tok.endswith('"') and len(tok) >= 2:
            inner = tok[1:-1].replace('"', '""')
            safe_parts.append(f'"{inner}"')
            continue
        prefix = tok.endswith("*") and len(tok) > 1
        clean = tok[:-1] if prefix else tok
        if re.match(r"^[A-Za-z0-9_]+$", clean):
            safe_parts.append(f"{clean}*" if prefix else clean)
        else:
            escaped = clean.replace('"', '""')
            safe_parts.append(f'"{escaped}"*' if prefix else f'"{escaped}"')
    return " ".join(safe_parts)


def _make_snippet(text: str, terms: List[str], width: int = 180) -> str:
    if not text:
        return ""
    flat = " ".join(text.split())
    if len(flat) <= width:
        return flat
    lower = flat.lower()
    idx = -1
    for t in terms:
        t_clean = t.strip('"*').lower()
        if len(t_clean) >= 2:
            pos = lower.find(t_clean)
            if pos != -1:
                idx = pos
                break
    if idx == -1:
        return flat[:width] + "..."
    start = max(0, idx - width // 3)
    end = min(len(flat), start + width)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(flat) else ""
    return f"{prefix}{flat[start:end]}{suffix}"


def search_sessions(
    query: str,
    db_path: Path = DEFAULT_DB,
    source: str = "all",
    since: Optional[str] = None,
    until: Optional[str] = None,
    track: Optional[str] = None,
    limit: int = 10,
) -> dict:
    t0 = time.perf_counter()
    fts_q = _sanitize_fts_query(query)
    if not fts_q:
        return {"query": query, "results": [], "count": 0, "elapsed_ms": 0.0}

    since_ts = parse_timestamp(since) if since else None
    until_ts = parse_timestamp(until) if until else None
    terms = [t for t in re.findall(r'"[^"]+"|[^\s]+', query) if t not in ("AND", "OR", "NOT")]

    conn = open_db(db_path, readonly=True)

    filter_clauses: List[str] = []
    filter_params: List[Any] = []
    if source and source != "all":
        if source == "vault":
            filter_clauses.append("s.vault_bundle_path IS NOT NULL")
        else:
            filter_clauses.append("s.source_store = ?")
            filter_params.append(source)
    if track:
        filter_clauses.append("s.track = ?")
        filter_params.append(track)
    if since_ts is not None:
        filter_clauses.append("COALESCE(s.updated_at, s.started_at, 0) >= ?")
        filter_params.append(since_ts)
    if until_ts is not None:
        filter_clauses.append("COALESCE(s.updated_at, s.started_at, 0) <= ?")
        filter_params.append(until_ts)

    where_extra = (" AND " + " AND ".join(filter_clauses)) if filter_clauses else ""

    # 1. Search sessions_fts (fast metadata match)
    sess_limit = max(limit * 4, 40)
    sql_sess = f"""
        SELECT s.*, sf.score
        FROM (
            SELECT session_id, bm25(sessions_fts, 0.5, 0.5, 3.0, 2.0, 1.5, 1.0) AS score
            FROM sessions_fts
            WHERE sessions_fts MATCH ?
            ORDER BY score
            LIMIT ?
        ) sf
        JOIN sessions s ON s.session_id = sf.session_id
        WHERE 1=1 {where_extra}
        LIMIT ?
    """
    sess_hits: Dict[str, dict] = {}
    for r in conn.execute(sql_sess, [fts_q, sess_limit, *filter_params, limit * 2]):
        d = dict(r)
        d["match_source"] = "session_meta"
        d["snippet"] = _make_snippet(d.get("summary") or d.get("title") or "", terms)
        sess_hits[d["session_id"]] = d

    # 2. Search turns_fts (pre-limit rowids before joining turns & sessions for <50ms p99)
    has_filters = bool(filter_clauses)
    turn_cand_limit = max(limit * (25 if has_filters else 12), 150 if has_filters else 80)
    sql_turns = f"""
        SELECT s.*, th.best_score AS score, t.content AS matched_content, t.seq AS matched_seq, t.role AS matched_role
        FROM (
            SELECT t.session_id, MIN(tf.score) AS best_score, t.id AS best_turn_id
            FROM (
                SELECT rowid, bm25(turns_fts) AS score
                FROM turns_fts
                WHERE turns_fts MATCH ?
                ORDER BY score
                LIMIT ?
            ) tf
            JOIN turns t ON t.id = tf.rowid
            GROUP BY t.session_id
        ) th
        JOIN turns t ON t.id = th.best_turn_id
        JOIN sessions s ON s.session_id = th.session_id
        WHERE 1=1 {where_extra}
        ORDER BY th.best_score
        LIMIT ?
    """
    for r in conn.execute(sql_turns, [fts_q, turn_cand_limit, *filter_params, limit * 2]):
        d = dict(r)
        sid = d["session_id"]
        snippet = _make_snippet(d.pop("matched_content", "") or "", terms)
        matched_seq = d.pop("matched_seq", None)
        matched_role = d.pop("matched_role", None)
        if sid not in sess_hits or d["score"] < sess_hits[sid]["score"]:
            d["match_source"] = f"turn:{matched_seq}({matched_role})"
            d["snippet"] = snippet
            sess_hits[sid] = d

    conn.close()

    ranked = sorted(sess_hits.values(), key=lambda x: x["score"])[:limit]
    results = []
    for r in ranked:
        results.append({
            "session_id": r["session_id"],
            "ide_conversation_id": r.get("ide_conversation_id"),
            "source_store": r.get("source_store"),
            "title": r.get("title"),
            "track": r.get("track"),
            "started_at": r.get("started_at"),
            "updated_at": r.get("updated_at"),
            "updated_iso": fmt_ts(r.get("updated_at")),
            "turn_count": r.get("turn_count"),
            "has_brain": bool(r.get("brain_dir") and Path(r["brain_dir"]).exists()),
            "has_vault": bool(r.get("vault_bundle_path")),
            "vault_bundle_path": r.get("vault_bundle_path"),
            "waterfall_crystal": r.get("waterfall_crystal"),
            "score": round(float(r["score"]), 4),
            "match_source": r.get("match_source"),
            "snippet": r.get("snippet"),
        })
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {"query": query, "fts_query": fts_q, "count": len(results), "elapsed_ms": elapsed_ms, "results": results}


def resolve_session(conn: sqlite3.Connection, id_or_prefix: str) -> Tuple[Optional[dict], List[dict]]:
    q = id_or_prefix.strip()
    row = conn.execute(
        "SELECT * FROM sessions WHERE session_id = ? OR ide_conversation_id = ? LIMIT 1",
        (q, q),
    ).fetchone()
    if row:
        return dict(row), []
    like_q = f"{q}%"
    rows = conn.execute(
        "SELECT * FROM sessions WHERE session_id LIKE ? OR ide_conversation_id LIKE ? ORDER BY updated_at DESC LIMIT 10",
        (like_q, like_q),
    ).fetchall()
    if len(rows) == 1:
        return dict(rows[0]), []
    return None, [dict(r) for r in rows]


def _read_jsonl_transcript(path: Path) -> List[dict]:
    turns: List[dict] = []
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for idx, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            role = obj.get("source") or obj.get("role") or "unknown"
            ttype = obj.get("type") or obj.get("turn_type") or "turn"
            ts = parse_timestamp(obj.get("created_at") or obj.get("timestamp"))
            content = obj.get("content") or ""
            if not content and obj.get("thinking"):
                content = f"[thinking] {obj['thinking']}"
            if obj.get("tool_calls"):
                tc_names = [tc.get("name", "?") for tc in obj["tool_calls"] if isinstance(tc, dict)]
                if tc_names:
                    content = (content + f"\n[tool_calls: {', '.join(tc_names)}]").strip()
            turns.append({
                "seq": obj.get("step_index", idx),
                "role": role,
                "turn_type": ttype,
                "timestamp": ts,
                "content": content,
            })
    return turns


def _read_vault_bundle_transcript(bundle_path: Path) -> Tuple[List[dict], List[str]]:
    turns: List[dict] = []
    artifacts: List[str] = []
    if not bundle_path.exists():
        return turns, artifacts
    proc = subprocess.run(["zstd", "-dc", str(bundle_path)], capture_output=True, check=True)
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as tf:
        members = tf.getmembers()
        names = {m.name: m for m in members if m.isfile()}
        for name in names:
            if name.endswith((".md", ".txt", ".json")) and "logs/" not in name and name != "metadata.json":
                artifacts.append(name)
        chosen = None
        for cand in ("transcript_full.jsonl", "transcript.jsonl"):
            best_rank = None
            best_member = None
            for name, member in names.items():
                norm = name.lstrip("./")
                is_subagent = "subagent" in norm.lower()
                if norm == f".system_generated/logs/{cand}":
                    rank = (0, 0, len(norm))
                elif norm == f"logs/{cand}":
                    rank = (1, 0, len(norm))
                elif norm == cand:
                    rank = (2, 0, len(norm))
                elif norm.endswith(f"/.system_generated/logs/{cand}") and not is_subagent:
                    rank = (3, norm.count("/"), len(norm))
                elif norm.endswith(f"/logs/{cand}") and not is_subagent:
                    rank = (4, norm.count("/"), len(norm))
                elif (norm == cand or norm.endswith(f"/{cand}")) and not is_subagent:
                    rank = (5, norm.count("/"), len(norm))
                elif norm == cand or norm.endswith(f"/{cand}"):
                    rank = (6, norm.count("/"), len(norm))
                else:
                    continue
                if best_rank is None or rank < best_rank:
                    best_rank = rank
                    best_member = member
            if best_member is not None:
                chosen = best_member
                break
        if chosen:
            raw = tf.extractfile(chosen).read().decode("utf-8", errors="replace")
            for idx, line in enumerate(raw.splitlines(), 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                role = obj.get("source") or obj.get("role") or "unknown"
                ttype = obj.get("type") or obj.get("turn_type") or "turn"
                ts = parse_timestamp(obj.get("created_at") or obj.get("timestamp"))
                content = obj.get("content") or ""
                turns.append({"seq": obj.get("step_index", idx), "role": role, "turn_type": ttype, "timestamp": ts, "content": content})
    return turns, artifacts


def show_session(id_or_prefix: str, db_path: Path = DEFAULT_DB, turns_limit: int = 10) -> dict:
    conn = open_db(db_path, readonly=True)
    sess, candidates = resolve_session(conn, id_or_prefix)
    if not sess:
        conn.close()
        return {"found": False, "query": id_or_prefix, "candidates": [c["session_id"] for c in candidates]}
    turns = [
        dict(r)
        for r in conn.execute(
            "SELECT seq, role, turn_type, timestamp, content FROM turns WHERE session_id = ? ORDER BY seq ASC LIMIT ?",
            (sess["session_id"], turns_limit),
        )
    ]
    conn.close()
    artifacts = json.loads(sess["artifacts_json"]) if sess.get("artifacts_json") else []
    return {
        "found": True,
        "session_id": sess["session_id"],
        "ide_conversation_id": sess.get("ide_conversation_id"),
        "source_store": sess.get("source_store"),
        "title": sess.get("title"),
        "track": sess.get("track"),
        "started_at": fmt_ts(sess.get("started_at")),
        "updated_at": fmt_ts(sess.get("updated_at")),
        "turn_count": sess.get("turn_count"),
        "brain_dir": sess.get("brain_dir"),
        "vault_bundle_path": sess.get("vault_bundle_path"),
        "vault_sha256": sess.get("vault_sha256"),
        "waterfall_crystal": sess.get("waterfall_crystal"),
        "artifacts": artifacts,
        "summary": sess.get("summary"),
        "turns_sample": turns,
    }


def export_markdown(
    id_or_prefix: str,
    db_path: Path = DEFAULT_DB,
    out_path: Optional[Path] = None,
    max_turns: Optional[int] = None,
    include_vault: bool = True,
) -> dict:
    conn = open_db(db_path, readonly=True)
    sess, candidates = resolve_session(conn, id_or_prefix)
    if not sess:
        conn.close()
        raise KeyError(f"Session not found for {id_or_prefix!r} (candidates: {[c['session_id'] for c in candidates]})")

    db_turns = [
        dict(r)
        for r in conn.execute(
            "SELECT seq, role, turn_type, timestamp, content FROM turns WHERE session_id = ? ORDER BY seq ASC",
            (sess["session_id"],),
        )
    ]
    conn.close()

    turns: List[dict] = []
    transcript_source = "gen3_db"
    brain_dir = Path(sess["brain_dir"]) if sess.get("brain_dir") else None
    if brain_dir and brain_dir.exists():
        for cand in (
            brain_dir / ".system_generated" / "logs" / "transcript_full.jsonl",
            brain_dir / ".system_generated" / "logs" / "transcript.jsonl",
        ):
            if cand.exists():
                turns = _read_jsonl_transcript(cand)
                transcript_source = str(cand)
                break

    vault_artifacts: List[str] = []
    if not turns and include_vault and sess.get("vault_bundle_path"):
        vpath = Path(sess["vault_bundle_path"])
        if vpath.exists():
            turns, vault_artifacts = _read_vault_bundle_transcript(vpath)
            transcript_source = f"vault:{vpath}"

    if not turns:
        turns = db_turns

    if max_turns is not None and max_turns > 0:
        turns = turns[:max_turns]

    artifacts = json.loads(sess["artifacts_json"]) if sess.get("artifacts_json") else []
    crystal_path = sess.get("waterfall_crystal")
    crystal_md = f"[LATEST_TURN0_CRYSTAL.md](file://{crystal_path})" if crystal_path else "N/A"
    lines = [
        f"# {sess.get('title') or sess['session_id']}",
        "",
        "## Session Metadata",
        f"- **Gen3 Session ID**: `{sess['session_id']}`",
        f"- **IDE Conversation ID**: `{sess.get('ide_conversation_id') or 'N/A'}`",
        f"- **Source Store**: `{sess.get('source_store') or 'unknown'}`",
        f"- **Track**: `{sess.get('track') or 'none'}`",
        f"- **Started**: {fmt_ts(sess.get('started_at'))}",
        f"- **Updated**: {fmt_ts(sess.get('updated_at'))}",
        f"- **Turn Count**: {sess.get('turn_count') or len(turns)}",
        f"- **Transcript Source**: `{transcript_source}`",
        f"- **Brain Dir**: `{sess.get('brain_dir') or 'N/A'}`",
        f"- **Vault Bundle**: `{sess.get('vault_bundle_path') or 'N/A'}`",
        f"- **Waterfall Crystal**: {crystal_md}",
        "",
    ]
    if artifacts or vault_artifacts:
        lines.append("## Artifacts")
        for a in artifacts:
            p = Path(a)
            lines.append(f"- [{p.name}](file://{p})")
        for va in vault_artifacts:
            lines.append(f"- `{va}` (vault)")
        lines.append("")

    if sess.get("summary"):
        lines.extend(["## Summary", "", sess["summary"], ""])

    lines.extend(["## Transcript", ""])
    for t in turns:
        ts_str = fmt_ts(t.get("timestamp"))
        lines.append(f"### Turn {t.get('seq')} — `{t.get('role')}` ({t.get('turn_type')}) [{ts_str}]")
        lines.append("")
        lines.append(t.get("content") or "_(empty)_")
        lines.append("")

    md_text = "\n".join(lines)
    if out_path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(md_text, encoding="utf-8")
    return {
        "session_id": sess["session_id"],
        "ide_conversation_id": sess.get("ide_conversation_id"),
        "transcript_source": transcript_source,
        "turns_exported": len(turns),
        "bytes": len(md_text.encode("utf-8")),
        "out_path": str(out_path) if out_path else None,
        "markdown": None if out_path else md_text,
    }


def resume_session(
    id_or_prefix: str,
    db_path: Path = DEFAULT_DB,
    track: Optional[str] = None,
    prompt: Optional[str] = None,
    dry_run: bool = False,
    capsule_dir: Path = DEFAULT_CAPSULE_DIR,
) -> dict:
    conn = open_db(db_path, readonly=True)
    sess, candidates = resolve_session(conn, id_or_prefix)
    if not sess:
        conn.close()
        raise KeyError(f"Session not found for {id_or_prefix!r} (candidates: {[c['session_id'] for c in candidates]})")
    recent_turns = [
        dict(r)
        for r in conn.execute(
            "SELECT seq, role, turn_type, timestamp, content FROM turns WHERE session_id = ? ORDER BY seq DESC LIMIT 5",
            (sess["session_id"],),
        )
    ]
    conn.close()
    recent_turns.reverse()

    eff_track = track or sess.get("track") or f"restore_{sess['session_id'][:8]}"
    cid = sess.get("ide_conversation_id")
    id8 = (cid or sess["session_id"])[:8]

    capsule_dir.mkdir(parents=True, exist_ok=True)
    capsule_path = capsule_dir / f"{id8}.md"
    cap_lines = [
        f"# Recovery Capsule: {sess.get('title') or id8}",
        f"- **Gen3 SID**: `{sess['session_id']}`",
        f"- **IDE CID**: `{cid or 'N/A'}`",
        f"- **Track**: `{eff_track}`",
        f"- **Updated**: {fmt_ts(sess.get('updated_at'))}",
        f"- **Crystal**: `{sess.get('waterfall_crystal') or 'N/A'}`",
        "",
    ]
    if sess.get("summary"):
        cap_lines.extend(["## Summary", sess["summary"][:600], ""])
    if recent_turns:
        cap_lines.append("## Recent Turns")
        for rt in recent_turns:
            snippet = " ".join((rt.get("content") or "").split())[:240]
            cap_lines.append(f"- **#{rt['seq']} ({rt['role']})**: {snippet}")
        cap_lines.append("")
    if prompt:
        cap_lines.extend(["## Resume Prompt", prompt, ""])

    capsule_path.write_text("\n".join(cap_lines), encoding="utf-8")

    eff_prompt = prompt or f"Resume session {id8} ({sess.get('title') or 'restored'}). Read recovery capsule: {capsule_path}"
    eff_title = sess.get("title") or f"Resume {id8}"
    if cid:
        cmd = [
            "wm-sangha-dispatch", "dispatch",
            "--target", cid,
            "--track", eff_track,
            "--title", eff_title,
            "--prompt", eff_prompt,
        ]
    else:
        cmd = [
            "wm-sangha-dispatch", "spawn",
            "--track", eff_track,
            "--title", eff_title,
            "--prompt", eff_prompt,
        ]
    if dry_run:
        cmd.append("--dry-run")

    exec_result = None
    if not dry_run:
        proc = subprocess.run(cmd, capture_output=True, text=True)
        exec_result = {"returncode": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}

    return {
        "session_id": sess["session_id"],
        "ide_conversation_id": cid,
        "track": eff_track,
        "capsule_path": str(capsule_path),
        "command": " ".join(shlex.quote(c) for c in cmd),
        "argv": cmd,
        "dry_run": dry_run,
        "exec_result": exec_result,
    }


def get_stats(db_path: Path = DEFAULT_DB) -> dict:
    conn = open_db(db_path, readonly=True)
    total_sessions = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
    total_turns = conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
    by_store = {
        r["source_store"] or "unknown": r["cnt"]
        for r in conn.execute("SELECT source_store, COUNT(*) AS cnt FROM sessions GROUP BY source_store")
    }
    with_vault = conn.execute("SELECT COUNT(*) FROM sessions WHERE vault_bundle_path IS NOT NULL").fetchone()[0]
    with_brain = conn.execute("SELECT COUNT(*) FROM sessions WHERE brain_dir IS NOT NULL").fetchone()[0]
    with_crystal = conn.execute("SELECT COUNT(*) FROM sessions WHERE waterfall_crystal IS NOT NULL").fetchone()[0]
    with_ide_cid = conn.execute("SELECT COUNT(*) FROM sessions WHERE ide_conversation_id IS NOT NULL").fetchone()[0]
    sync_meta = [dict(r) for r in conn.execute("SELECT source_key, size_bytes, updated_at FROM sync_meta")]
    conn.close()
    size_bytes = db_path.stat().st_size if db_path.exists() else 0
    return {
        "db_path": str(db_path),
        "db_size_bytes": size_bytes,
        "db_size_mb": round(size_bytes / (1024 * 1024), 2),
        "sessions_total": total_sessions,
        "turns_total": total_turns,
        "by_source_store": by_store,
        "with_ide_cid": with_ide_cid,
        "with_brain_dir": with_brain,
        "with_vault_bundle": with_vault,
        "with_waterfall_crystal": with_crystal,
        "sync_meta": sync_meta,
    }


def _normalize_file_query(raw: str) -> Tuple[Optional[str], Optional[str]]:
    """Return (normalized_path, basename) for file-link graph lookup."""
    if not raw or not isinstance(raw, str):
        return None, None
    s = raw.strip()
    if s.startswith("file://"):
        s = s[7:]
    if "#" in s:
        s = s.split("#", 1)[0]
    s = s.rstrip(".,;:!?)'\"`]>")
    m_line = re.match(r"^(.+\.[A-Za-z0-9_]{1,10}):\d+(?::\d+)?$", s)
    if m_line:
        s = m_line.group(1)
    s = re.sub(r"/+", "/", s).strip()
    if not s or len(s) < 2:
        return None, None
    base = os.path.basename(s.rstrip("/"))
    if not base or base in (".", ".."):
        return None, None
    return s, base


def get_health_summary(
    db_path: Path = DEFAULT_DB,
    manifest_path: Path = DEFAULT_VAULT_MANIFEST,
) -> dict:
    """Fast (<15ms), read-only health summary of session_restore.db and vault manifest."""
    t0 = time.perf_counter()
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = open_db(db_path, readonly=True)
        row = conn.execute(
            """
            SELECT
                COUNT(*) AS sessions,
                COALESCE(SUM(CASE WHEN vault_bundle_path IS NOT NULL THEN 1 ELSE 0 END), 0) AS with_vault_bundle,
                COALESCE(SUM(CASE WHEN brain_dir IS NOT NULL THEN 1 ELSE 0 END), 0) AS with_brain_dir,
                COALESCE(SUM(CASE WHEN waterfall_crystal IS NOT NULL THEN 1 ELSE 0 END), 0) AS with_waterfall_crystal
            FROM sessions
            """
        ).fetchone()
        turns_cnt = conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('session_file_links', 'session_embeddings')"
            )
        }
        file_edges = (
            conn.execute("SELECT COUNT(*) FROM session_file_links").fetchone()[0]
            if "session_file_links" in tables
            else 0
        )
        embeddings = (
            conn.execute("SELECT COUNT(*) FROM session_embeddings").fetchone()[0]
            if "session_embeddings" in tables
            else 0
        )
        size_bytes = db_path.stat().st_size if db_path.exists() else 0
        vault_manifest_count = 0
        if manifest_path.exists():
            with manifest_path.open("rb") as mf:
                vault_manifest_count = sum(1 for ln in mf if ln.strip())
        return {
            "ok": True,
            "db_path": str(db_path),
            "db_size_mb": round(size_bytes / (1024 * 1024), 2),
            "sessions": int(row["sessions"] or 0),
            "turns": int(turns_cnt or 0),
            "with_vault_bundle": int(row["with_vault_bundle"] or 0),
            "with_brain_dir": int(row["with_brain_dir"] or 0),
            "with_waterfall_crystal": int(row["with_waterfall_crystal"] or 0),
            "file_edges": int(file_edges or 0),
            "embeddings": int(embeddings or 0),
            "vault_manifest_count": int(vault_manifest_count),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }
    except Exception as exc:
        return {
            "ok": False,
            "db_path": str(db_path),
            "error": str(exc),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def query_context_bounded(
    query: str = "",
    files: Optional[List[str]] = None,
    exclude_cid: Optional[str] = None,
    track: Optional[str] = None,
    limit: int = 5,
    max_bytes: int = 4096,
    db_path: Path = DEFAULT_DB,
) -> dict:
    """Read-only FTS5 + session_file_links lookup strictly bounded to max_bytes UTF-8 JSON."""
    t0 = time.perf_counter()
    eff_limit = max(1, min(int(limit), 20))
    eff_max_bytes = max(256, int(max_bytes))
    conn: Optional[sqlite3.Connection] = None

    def _fit_json(payload: dict) -> dict:
        def _byte_len(obj: dict) -> int:
            return len(json.dumps(obj).encode("utf-8"))

        payload["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
        payload["bytes"] = 9999  # reserve up to 4 digits before final measurement
        if _byte_len(payload) <= eff_max_bytes:
            b = _byte_len(payload)
            payload["bytes"] = b
            b2 = _byte_len(payload)
            if b2 != b:
                payload["bytes"] = b2
            return payload

        payload["truncated"] = True
        fts = payload.get("fts_hits") or []
        fgraph = payload.get("file_graph_hits") or []

        for snip_cap, title_cap in ((140, 96), (72, 64), (32, 48), (0, 36)):
            for h in fts:
                if h.get("snippet"):
                    s = h["snippet"]
                    h["snippet"] = (s[: max(0, snip_cap - 3)] + "...") if snip_cap > 3 and len(s) > snip_cap else ("" if snip_cap == 0 else s[:snip_cap])
                if h.get("title") and len(h["title"]) > title_cap:
                    h["title"] = h["title"][: max(0, title_cap - 3)] + "..."
            for h in fgraph:
                if h.get("title") and len(h["title"]) > title_cap:
                    h["title"] = h["title"][: max(0, title_cap - 3)] + "..."
                if isinstance(h.get("matched_paths"), list) and len(h["matched_paths"]) > 1:
                    h["matched_paths"] = h["matched_paths"][:1]
            if _byte_len(payload) <= eff_max_bytes:
                break

        while _byte_len(payload) > eff_max_bytes and (fts or fgraph):
            if len(fts) >= len(fgraph) and fts:
                fts.pop()
            elif fgraph:
                fgraph.pop()
            else:
                fts.pop()

        payload["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
        b = _byte_len(payload)
        payload["bytes"] = b
        b2 = _byte_len(payload)
        if b2 != b:
            payload["bytes"] = b2
        return payload

    try:
        conn = open_db(db_path, readonly=True)
        fts_hits: List[dict] = []
        file_graph_hits: List[dict] = []

        q_clean = (query or "").strip()
        if q_clean:
            sr = search_sessions(
                q_clean,
                db_path=db_path,
                track=track,
                limit=eff_limit + (2 if exclude_cid else 0),
            )
            for r in sr.get("results") or []:
                if exclude_cid and (r.get("ide_conversation_id") == exclude_cid or r.get("session_id") == exclude_cid):
                    continue
                fts_hits.append({
                    "session_id": r.get("session_id"),
                    "ide_conversation_id": r.get("ide_conversation_id"),
                    "title": r.get("title"),
                    "track": r.get("track"),
                    "updated_iso": r.get("updated_iso"),
                    "score": r.get("score"),
                    "match_source": r.get("match_source"),
                    "snippet": r.get("snippet") or "",
                })
                if len(fts_hits) >= eff_limit:
                    break

        if files:
            has_sfl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_file_links'"
            ).fetchone()
            if has_sfl:
                norm_paths: List[str] = []
                basenames: List[str] = []
                seen_p = set()
                seen_b = set()
                for raw_f in files[:16]:
                    np, bp = _normalize_file_query(raw_f)
                    if np and np not in seen_p:
                        seen_p.add(np)
                        norm_paths.append(np)
                    if bp and bp not in seen_b:
                        seen_b.add(bp)
                        basenames.append(bp)

                clauses: List[str] = []
                params: List[Any] = []
                if norm_paths:
                    ph = ",".join("?" for _ in norm_paths)
                    clauses.append(f"l.path IN ({ph})")
                    params.extend(norm_paths)
                if basenames:
                    ph = ",".join("?" for _ in basenames)
                    clauses.append(f"l.basename IN ({ph})")
                    params.extend(basenames)

                if clauses:
                    excl_sql = ""
                    if exclude_cid:
                        excl_sql = "AND COALESCE(s.ide_conversation_id, '') != ? AND s.session_id != ?"
                        params.extend([exclude_cid, exclude_cid])
                    sql_fg = f"""
                        SELECT
                            s.session_id,
                            s.ide_conversation_id,
                            s.title,
                            s.track,
                            s.updated_at,
                            SUM(l.mentions) AS total_mentions,
                            GROUP_CONCAT(DISTINCT l.path) AS matched_paths
                        FROM session_file_links l
                        JOIN sessions s ON s.session_id = l.session_id
                        WHERE ({" OR ".join(clauses)}) {excl_sql}
                        GROUP BY s.session_id
                        ORDER BY total_mentions DESC, COALESCE(s.updated_at, 0) DESC
                        LIMIT ?
                    """
                    params.append(eff_limit)
                    for r in conn.execute(sql_fg, params):
                        mpaths = [p for p in (r["matched_paths"] or "").split(",") if p][:3]
                        file_graph_hits.append({
                            "session_id": r["session_id"],
                            "ide_conversation_id": r["ide_conversation_id"],
                            "title": r["title"],
                            "track": r["track"],
                            "updated_iso": fmt_ts(r["updated_at"]),
                            "mentions": int(r["total_mentions"] or 0),
                            "matched_paths": mpaths,
                        })

        return _fit_json({
            "ok": True,
            "elapsed_ms": 0.0,
            "bytes": 0,
            "fts_hits": fts_hits,
            "file_graph_hits": file_graph_hits,
            "truncated": False,
        })
    except Exception as exc:
        err_payload = {
            "ok": False,
            "error": str(exc)[:180],
            "elapsed_ms": 0.0,
            "bytes": 0,
            "fts_hits": [],
            "file_graph_hits": [],
            "truncated": False,
        }
        return _fit_json(err_payload)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
