#!/usr/bin/env python3
"""
wm_session_restore_rd.py — Phase 4 R&D:
  1. Artifact / File-Link Graph Extractor & IDF Related-Session Queries
  2. $0 Hybrid BM25 + Local Semantic Reranker (RRF over bge-small embeddings)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None  # type: ignore

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import wm_session_restore_core as core  # noqa: E402

DEFAULT_DB = core.DEFAULT_DB
DEFAULT_EMBEDDER_ENDPOINT = os.environ.get("WM_EMBEDDER_ENDPOINT") or "http://127.0.0.1:18899/v1/embeddings"
DEFAULT_EMBED_MODEL = os.environ.get("WM_EMBED_MODEL") or "bge-small"
MAX_CARD_CHARS = 1200

RD_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS session_file_links (
    session_id TEXT NOT NULL,
    path TEXT NOT NULL,
    basename TEXT NOT NULL,
    link_kind TEXT NOT NULL,
    mentions INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY(session_id, path, link_kind)
);
CREATE INDEX IF NOT EXISTS idx_sfl_path ON session_file_links(path);
CREATE INDEX IF NOT EXISTS idx_sfl_basename ON session_file_links(basename);
CREATE INDEX IF NOT EXISTS idx_sfl_session ON session_file_links(session_id);

CREATE TABLE IF NOT EXISTS session_embeddings (
    session_id TEXT PRIMARY KEY,
    model TEXT NOT NULL,
    dim INTEGER NOT NULL,
    vec BLOB NOT NULL,
    text_hash TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
"""

FILE_URI_RE = re.compile(r"file://(/[^\s\)\]\'\"<>`,;]+)")
BRAIN_REF_RE = re.compile(r"(?:^|[\s\(\[\'\"`])((?:\.gemini/antigravity(?:-cli)?/)?brain/[0-9a-fA-F-]{8,36}/[^\s\)\]\'\"<>`,;]+)")
ABS_LUCAS_RE = re.compile(r"(?<![A-Za-z0-9_])(/home/lucas/[^\s\)\]\'\"<>`,;]+)")

NOISE_SUBSTRINGS = (
    "__pycache__",
    "/node_modules/",
    "/.git/",
    "/tmp/",
    "/proc/",
    "/dev/",
    "<cid>",
    "<conversation-id>",
    "<appDataDir>",
    "...",
    "*",
)

NOISE_EXACT = {
    "/home/lucas",
    "/home/lucas/",
    "/home/lucas/.gemini",
    "/home/lucas/.gemini/antigravity",
    "/home/lucas/.gemini/antigravity-cli",
    "/home/lucas/.local",
    "/home/lucas/.local/share",
    "/home/lucas/.local/share/whitemagic",
    "/home/lucas/.cache",
}


def ensure_rd_schema(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA busy_timeout=5000")
    conn.executescript(RD_SCHEMA_SQL)
    conn.commit()


def normalize_file_path(raw: str) -> Optional[str]:
    if not raw:
        return None
    s = raw.strip()
    if s.startswith("file://"):
        s = urllib.parse.unquote(s[7:])
    # Strip markdown/line fragments (#L123-L145 or #section)
    if "#" in s:
        s = s.split("#", 1)[0]
    # Strip trailing punctuation
    s = s.rstrip(".,;:!?)'\"`]>")
    # Strip :line or :line:col suffix if present on a file path
    m_line = re.match(r"^(.+\.[A-Za-z0-9_]{1,10}):\d+(?::\d+)?$", s)
    if m_line:
        s = m_line.group(1)
    if not s or len(s) < 4:
        return None
    for bad in NOISE_SUBSTRINGS:
        if bad in s:
            return None
    if s in NOISE_EXACT or s.endswith("/"):
        return None
    # Normalize redundant slashes
    s = re.sub(r"/+", "/", s)
    base = os.path.basename(s)
    if not base or base in (".", ".."):
        return None
    # Require either a file extension or a known non-extension binary/script path under bin/
    if "." not in base and "/bin/" not in s and "/systemd/" not in s:
        return None
    return s


def extract_file_links_from_text(text: str) -> List[Tuple[str, str]]:
    if not text:
        return []
    found: List[Tuple[str, str]] = []
    for m in FILE_URI_RE.finditer(text):
        norm = normalize_file_path("file://" + m.group(1))
        if norm:
            found.append((norm, "file_uri"))
    for m in BRAIN_REF_RE.finditer(text):
        raw_b = m.group(1)
        norm = normalize_file_path(raw_b)
        if norm:
            found.append((norm, "brain_ref"))
    for m in ABS_LUCAS_RE.finditer(text):
        norm = normalize_file_path(m.group(1))
        if norm:
            found.append((norm, "abs_path"))
    return found


def sync_file_graph(
    db_path: Path = DEFAULT_DB,
    force: bool = False,
) -> dict:
    t0 = time.perf_counter()
    conn = core.open_db(db_path, readonly=False)
    ensure_rd_schema(conn)

    if force:
        conn.execute("DELETE FROM session_file_links")
        last_sync_ts = 0
    else:
        row = conn.execute("SELECT updated_at FROM sync_meta WHERE source_key = 'rd_file_graph'").fetchone()
        existing_cnt = conn.execute("SELECT COUNT(*) FROM session_file_links").fetchone()[0]
        last_sync_ts = int(row["updated_at"]) if (row and existing_cnt > 0) else 0

    sess_rows = conn.execute(
        "SELECT session_id, artifacts_json, waterfall_crystal, summary, updated_at FROM sessions"
    ).fetchall()

    counts: Dict[Tuple[str, str, str], int] = defaultdict(int)
    touched_sessions: set[str] = set()

    for sr in sess_rows:
        sid = sr["session_id"]
        upd = int(sr["updated_at"] or 0)
        if not force and last_sync_ts > 0 and upd > 0 and upd < last_sync_ts:
            continue
        touched_sessions.add(sid)

        if sr["artifacts_json"]:
            try:
                arts = json.loads(sr["artifacts_json"])
                if isinstance(arts, list):
                    for a in arts:
                        if isinstance(a, str):
                            norm = normalize_file_path(a)
                            if norm:
                                counts[(sid, norm, "artifact")] += 1
            except Exception:
                pass

        if sr["waterfall_crystal"]:
            norm = normalize_file_path(str(sr["waterfall_crystal"]))
            if norm:
                counts[(sid, norm, "crystal")] += 1

        if sr["summary"]:
            for norm, kind in extract_file_links_from_text(str(sr["summary"])):
                counts[(sid, norm, kind)] += 1

    # Stream turns for touched sessions (or all if force / initial)
    if force or last_sync_ts == 0:
        cur = conn.execute("SELECT session_id, content FROM turns WHERE content IS NOT NULL AND content != ''")
        for tr in cur:
            sid = tr["session_id"]
            for norm, kind in extract_file_links_from_text(tr["content"]):
                counts[(sid, norm, kind)] += 1
    elif touched_sessions:
        for sid in touched_sessions:
            cur = conn.execute(
                "SELECT content FROM turns WHERE session_id = ? AND content IS NOT NULL AND content != ''",
                (sid,),
            )
            for tr in cur:
                for norm, kind in extract_file_links_from_text(tr["content"]):
                    counts[(sid, norm, kind)] += 1

    if not force and touched_sessions:
        for sid in touched_sessions:
            conn.execute("DELETE FROM session_file_links WHERE session_id = ?", (sid,))

    rows_to_insert = [
        (sid, path, os.path.basename(path), kind, cnt)
        for (sid, path, kind), cnt in counts.items()
    ]
    conn.executemany(
        """
        INSERT INTO session_file_links(session_id, path, basename, link_kind, mentions)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(session_id, path, link_kind) DO UPDATE SET mentions = excluded.mentions
        """,
        rows_to_insert,
    )

    now_ts = int(time.time())
    conn.execute(
        """
        INSERT INTO sync_meta(source_key, mtime_ns, size_bytes, updated_at, extra_json)
        VALUES ('rd_file_graph', 0, ?, ?, ?)
        ON CONFLICT(source_key) DO UPDATE SET
            size_bytes = excluded.size_bytes,
            updated_at = excluded.updated_at,
            extra_json = excluded.extra_json
        """,
        (len(rows_to_insert), now_ts, json.dumps({"edges": len(rows_to_insert)})),
    )
    conn.commit()

    total_edges = conn.execute("SELECT COUNT(*) FROM session_file_links").fetchone()[0]
    distinct_paths = conn.execute("SELECT COUNT(DISTINCT path) FROM session_file_links").fetchone()[0]
    distinct_sessions = conn.execute("SELECT COUNT(DISTINCT session_id) FROM session_file_links").fetchone()[0]
    conn.close()

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "ok": True,
        "force": force,
        "edges_written": len(rows_to_insert),
        "total_edges": total_edges,
        "distinct_paths": distinct_paths,
        "distinct_sessions": distinct_sessions,
        "elapsed_ms": elapsed_ms,
    }


def query_file_sessions(
    path_or_basename: str,
    db_path: Path = DEFAULT_DB,
    limit: int = 20,
) -> dict:
    t0 = time.perf_counter()
    q = path_or_basename.strip()
    conn = core.open_db(db_path, readonly=True)

    # Check table exists
    has_tbl = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_file_links'"
    ).fetchone()
    if not has_tbl:
        conn.close()
        return {"query": q, "count": 0, "results": [], "error": "session_file_links table not initialized; run graph-sync"}

    norm_q = normalize_file_path(q) or q
    base_q = os.path.basename(norm_q)

    rows = conn.execute(
        """
        SELECT
            s.session_id,
            s.ide_conversation_id,
            s.title,
            s.track,
            s.updated_at,
            s.source_store,
            SUM(l.mentions) AS total_mentions,
            GROUP_CONCAT(DISTINCT l.path) AS matched_paths,
            GROUP_CONCAT(DISTINCT l.link_kind) AS link_kinds
        FROM session_file_links l
        JOIN sessions s ON s.session_id = l.session_id
        WHERE l.path = ? OR l.basename = ? OR l.path LIKE ?
        GROUP BY s.session_id
        ORDER BY total_mentions DESC, COALESCE(s.updated_at, 0) DESC
        LIMIT ?
        """,
        (norm_q, base_q, f"%/{q}", limit),
    ).fetchall()
    conn.close()

    results = []
    for r in rows:
        results.append({
            "session_id": r["session_id"],
            "ide_conversation_id": r["ide_conversation_id"],
            "title": r["title"],
            "track": r["track"],
            "source_store": r["source_store"],
            "updated_at": r["updated_at"],
            "updated_iso": core.fmt_ts(r["updated_at"]),
            "mentions": int(r["total_mentions"] or 0),
            "matched_paths": (r["matched_paths"] or "").split(",")[:5],
            "link_kinds": (r["link_kinds"] or "").split(","),
        })
    return {
        "query": q,
        "count": len(results),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "results": results,
    }


def query_related_sessions(
    id_or_prefix: str,
    db_path: Path = DEFAULT_DB,
    limit: int = 10,
) -> dict:
    t0 = time.perf_counter()
    conn = core.open_db(db_path, readonly=True)
    has_tbl = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_file_links'"
    ).fetchone()
    if not has_tbl:
        conn.close()
        return {"found": False, "query": id_or_prefix, "error": "session_file_links table not initialized; run graph-sync"}

    sess, candidates = core.resolve_session(conn, id_or_prefix)
    if not sess:
        conn.close()
        return {
            "found": False,
            "query": id_or_prefix,
            "candidates": [c["session_id"] for c in candidates],
            "results": [],
        }

    target_sid = sess["session_id"]
    total_graph_sessions = conn.execute(
        "SELECT COUNT(DISTINCT session_id) FROM session_file_links"
    ).fetchone()[0] or 1

    # Paths touched by target session, aggregated across link_kinds
    target_paths = conn.execute(
        """
        SELECT path, basename, SUM(mentions) AS m
        FROM session_file_links
        WHERE session_id = ?
        GROUP BY path
        """,
        (target_sid,),
    ).fetchall()

    if not target_paths:
        conn.close()
        return {
            "found": True,
            "session_id": target_sid,
            "title": sess.get("title"),
            "count": 0,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "results": [],
        }

    path_list = [r["path"] for r in target_paths]
    target_mentions = {r["path"]: int(r["m"]) for r in target_paths}
    placeholders = ",".join("?" for _ in path_list)

    # Document frequency for each target path
    df_rows = conn.execute(
        f"""
        SELECT path, COUNT(DISTINCT session_id) AS df
        FROM session_file_links
        WHERE path IN ({placeholders})
        GROUP BY path
        """,
        path_list,
    ).fetchall()
    idf_map: Dict[str, float] = {}
    for r in df_rows:
        df = int(r["df"] or 1)
        idf_map[r["path"]] = math.log((total_graph_sessions + 1.0) / (df + 1.0))

    # Other sessions sharing any of these paths
    peer_rows = conn.execute(
        f"""
        SELECT l.session_id, l.path, l.basename, SUM(l.mentions) AS m
        FROM session_file_links l
        WHERE l.path IN ({placeholders}) AND l.session_id != ?
        GROUP BY l.session_id, l.path
        """,
        [*path_list, target_sid],
    ).fetchall()

    peer_scores: Dict[str, float] = defaultdict(float)
    peer_files: Dict[str, List[Tuple[float, str]]] = defaultdict(list)
    for r in peer_rows:
        psid = r["session_id"]
        p = r["path"]
        idf = idf_map.get(p, 0.0)
        if idf <= 0.0:
            continue
        m_min = min(target_mentions.get(p, 1), int(r["m"] or 1))
        weight = idf * (1.0 + 0.25 * math.log1p(m_min))
        peer_scores[psid] += weight
        peer_files[psid].append((idf, r["basename"]))

    top_peers = sorted(peer_scores.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    results = []
    if top_peers:
        top_sids = [sid for sid, _ in top_peers]
        ph2 = ",".join("?" for _ in top_sids)
        meta_rows = {
            r["session_id"]: dict(r)
            for r in conn.execute(f"SELECT * FROM sessions WHERE session_id IN ({ph2})", top_sids)
        }
        for psid, score in top_peers:
            m = meta_rows.get(psid, {})
            shared_sorted = sorted(peer_files[psid], key=lambda x: x[0], reverse=True)
            results.append({
                "session_id": psid,
                "ide_conversation_id": m.get("ide_conversation_id"),
                "title": m.get("title"),
                "track": m.get("track"),
                "updated_iso": core.fmt_ts(m.get("updated_at")),
                "idf_score": round(score, 4),
                "shared_count": len(shared_sorted),
                "shared_files": [name for _, name in shared_sorted[:6]],
            })
    conn.close()
    return {
        "found": True,
        "session_id": target_sid,
        "title": sess.get("title"),
        "count": len(results),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "results": results,
    }


def _urlopen_embedder(req: urllib.request.Request, timeout: float) -> bytes:
    parsed = urllib.parse.urlparse(req.full_url)
    if parsed.hostname in ("127.0.0.1", "localhost", "::1"):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            return resp.read()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _post_embeddings(
    texts: List[str],
    endpoint: str = DEFAULT_EMBEDDER_ENDPOINT,
    model: str = DEFAULT_EMBED_MODEL,
    timeout: float = 15.0,
) -> List[List[float]]:
    payload = json.dumps({"model": model, "input": texts}).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    raw = _urlopen_embedder(req, timeout=timeout)
    data = json.loads(raw.decode("utf-8"))
    items = sorted(data.get("data", []), key=lambda x: x.get("index", 0))
    vecs = [item["embedding"] for item in items]
    if len(vecs) != len(texts):
        raise ValueError(f"Expected {len(texts)} embeddings, got {len(vecs)}")
    return vecs


def _l2_normalize(vec: List[float]) -> List[float]:
    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 1e-12:
        return vec
    return [v / norm for v in vec]


def build_session_card(sess: sqlite3.Row, top_basenames: List[str]) -> str:
    parts: List[str] = []
    title = (sess["title"] or "").strip()
    track = (sess["track"] or "").strip()
    summary = (sess["summary"] or "").strip()
    if title:
        parts.append(f"Title: {title}")
    if track:
        parts.append(f"Track: {track}")
    if top_basenames:
        parts.append("Artifacts: " + ", ".join(top_basenames[:8]))
    if summary:
        parts.append(f"Summary: {summary}")
    card = "\n".join(parts).strip()
    if not card:
        card = f"Session {sess['session_id']}"
    return card[:MAX_CARD_CHARS]


def embed_sync(
    db_path: Path = DEFAULT_DB,
    endpoint: str = DEFAULT_EMBEDDER_ENDPOINT,
    model: str = DEFAULT_EMBED_MODEL,
    batch_size: int = 32,
    force: bool = False,
    limit: Optional[int] = None,
) -> dict:
    t0 = time.perf_counter()
    conn = core.open_db(db_path, readonly=False)
    ensure_rd_schema(conn)

    # Preload top artifact/file basenames per session
    basenames_map: Dict[str, List[str]] = defaultdict(list)
    for r in conn.execute(
        """
        SELECT session_id, basename, SUM(mentions) AS m
        FROM session_file_links
        GROUP BY session_id, basename
        ORDER BY session_id, m DESC
        """
    ):
        if len(basenames_map[r["session_id"]]) < 8:
            basenames_map[r["session_id"]].append(r["basename"])

    existing_hashes = {
        r["session_id"]: (r["model"], r["text_hash"])
        for r in conn.execute("SELECT session_id, model, text_hash FROM session_embeddings")
    }

    sql = "SELECT session_id, title, track, summary, artifacts_json FROM sessions ORDER BY COALESCE(updated_at, 0) DESC"
    if limit is not None and limit > 0:
        sql += f" LIMIT {int(limit)}"
    sessions = conn.execute(sql).fetchall()

    to_embed: List[Tuple[str, str, str]] = []
    skipped = 0
    for sr in sessions:
        sid = sr["session_id"]
        bnames = list(basenames_map.get(sid, []))
        if not bnames and sr["artifacts_json"]:
            try:
                arts = json.loads(sr["artifacts_json"])
                if isinstance(arts, list):
                    bnames = [os.path.basename(a) for a in arts[:8] if isinstance(a, str)]
            except Exception:
                pass
        card = build_session_card(sr, bnames)
        thash = hashlib.sha256(card.encode("utf-8")).hexdigest()[:16]
        if not force and existing_hashes.get(sid) == (model, thash):
            skipped += 1
            continue
        to_embed.append((sid, card, thash))

    embedded = 0
    now_ts = int(time.time())
    for i in range(0, len(to_embed), batch_size):
        batch = to_embed[i : i + batch_size]
        vecs = _post_embeddings([b[1] for b in batch], endpoint=endpoint, model=model)
        rows = []
        for (sid, _card, thash), raw_vec in zip(batch, vecs):
            norm_vec = _l2_normalize(raw_vec)
            dim = len(norm_vec)
            blob = struct.pack(f"<{dim}f", *norm_vec)
            rows.append((sid, model, dim, blob, thash, now_ts))
        conn.executemany(
            """
            INSERT INTO session_embeddings(session_id, model, dim, vec, text_hash, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                model = excluded.model,
                dim = excluded.dim,
                vec = excluded.vec,
                text_hash = excluded.text_hash,
                updated_at = excluded.updated_at
            """,
            rows,
        )
        conn.commit()
        embedded += len(batch)

    total_embedded = conn.execute("SELECT COUNT(*) FROM session_embeddings").fetchone()[0]
    conn.close()
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "ok": True,
        "model": model,
        "endpoint": endpoint,
        "embedded_now": embedded,
        "skipped": skipped,
        "total_embedded": total_embedded,
        "elapsed_ms": elapsed_ms,
    }


def _cosine_scan(
    conn: sqlite3.Connection,
    query_vec: List[float],
    model: str,
    top_k: int,
    source: str = "all",
    track: Optional[str] = None,
    since_ts: Optional[int] = None,
    until_ts: Optional[int] = None,
) -> Tuple[List[Tuple[str, float]], Dict[str, dict]]:
    filter_clauses: List[str] = ["e.model = ?"]
    params: List[Any] = [model]
    if source and source != "all":
        if source == "vault":
            filter_clauses.append("s.vault_bundle_path IS NOT NULL")
        else:
            filter_clauses.append("s.source_store = ?")
            params.append(source)
    if track:
        filter_clauses.append("s.track = ?")
        params.append(track)
    if since_ts is not None:
        filter_clauses.append("COALESCE(s.updated_at, s.started_at, 0) >= ?")
        params.append(since_ts)
    if until_ts is not None:
        filter_clauses.append("COALESCE(s.updated_at, s.started_at, 0) <= ?")
        params.append(until_ts)

    where_sql = " AND ".join(filter_clauses)
    rows = conn.execute(
        f"""
        SELECT e.session_id, e.dim, e.vec,
               s.ide_conversation_id, s.source_store, s.title, s.track,
               s.started_at, s.updated_at, s.turn_count, s.brain_dir,
               s.vault_bundle_path, s.waterfall_crystal, s.summary
        FROM session_embeddings e
        JOIN sessions s ON s.session_id = e.session_id
        WHERE {where_sql}
        """,
        params,
    ).fetchall()

    if not rows:
        return [], {}

    q_norm = _l2_normalize(query_vec)
    dim = len(q_norm)
    meta_map: Dict[str, dict] = {}
    sids: List[str] = []

    if np is not None:
        valid_vecs = []
        for r in rows:
            if int(r["dim"]) != dim:
                continue
            sids.append(r["session_id"])
            meta_map[r["session_id"]] = dict(r)
            valid_vecs.append(np.frombuffer(r["vec"], dtype=np.float32))
        if not valid_vecs:
            return [], {}
        mat = np.vstack(valid_vecs)
        q_arr = np.asarray(q_norm, dtype=np.float32)
        scores = mat @ q_arr
        k = min(top_k, len(sids))
        top_idx = np.argpartition(scores, -k)[-k:]
        top_idx = top_idx[np.argsort(-scores[top_idx])]
        ranked = [(sids[int(i)], float(scores[int(i)])) for i in top_idx]
        return ranked, meta_map

    # Pure-Python fallback
    scored: List[Tuple[str, float]] = []
    for r in rows:
        if int(r["dim"]) != dim:
            continue
        vec = struct.unpack(f"<{dim}f", r["vec"])
        sim = sum(a * b for a, b in zip(q_norm, vec))
        sid = r["session_id"]
        meta_map[sid] = dict(r)
        scored.append((sid, sim))
    scored.sort(key=lambda x: x[1], reverse=True)
    return scored[:top_k], meta_map


def hybrid_search(
    query: str,
    db_path: Path = DEFAULT_DB,
    limit: int = 10,
    bm25_k: int = 40,
    alpha: float = 0.5,
    rrf_k: int = 60,
    endpoint: str = DEFAULT_EMBEDDER_ENDPOINT,
    model: str = DEFAULT_EMBED_MODEL,
    source: str = "all",
    since: Optional[str] = None,
    until: Optional[str] = None,
    track: Optional[str] = None,
) -> dict:
    t0 = time.perf_counter()
    alpha = max(0.0, min(1.0, float(alpha)))

    # Stage 1a: Fast FTS5 BM25 candidates
    bm25_res = core.search_sessions(
        query=query,
        db_path=db_path,
        source=source,
        since=since,
        until=until,
        track=track,
        limit=bm25_k,
    )
    bm25_hits = bm25_res.get("results", [])
    bm25_rank_map: Dict[str, int] = {}
    bm25_item_map: Dict[str, dict] = {}
    for idx, item in enumerate(bm25_hits, start=1):
        sid = item["session_id"]
        bm25_rank_map[sid] = idx
        bm25_item_map[sid] = item

    # Stage 1b: Local semantic cosine scan
    sem_rank_map: Dict[str, int] = {}
    sem_sim_map: Dict[str, float] = {}
    sem_meta_map: Dict[str, dict] = {}
    mode = "hybrid_rrf"
    fallback_reason: Optional[str] = None

    since_ts = core.parse_timestamp(since) if since else None
    until_ts = core.parse_timestamp(until) if until else None

    try:
        conn = core.open_db(db_path, readonly=True)
        has_emb = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_embeddings'"
        ).fetchone()
        if not has_emb:
            mode = "bm25_fallback"
            fallback_reason = "session_embeddings table not initialized"
        else:
            q_vec = _post_embeddings([query], endpoint=endpoint, model=model, timeout=3.0)[0]
            sem_k = max(bm25_k, limit * 4)
            sem_ranked, sem_meta_map = _cosine_scan(
                conn,
                q_vec,
                model=model,
                top_k=sem_k,
                source=source,
                track=track,
                since_ts=since_ts,
                until_ts=until_ts,
            )
            if not sem_ranked:
                mode = "bm25_fallback"
                fallback_reason = "no cached embeddings for model"
            else:
                for idx, (sid, sim) in enumerate(sem_ranked, start=1):
                    sem_rank_map[sid] = idx
                    sem_sim_map[sid] = sim
        conn.close()
    except (urllib.error.URLError, OSError, TimeoutError, ValueError, KeyError) as exc:
        mode = "bm25_fallback"
        fallback_reason = f"embedder unavailable: {exc}"

    # Stage 2: Reciprocal Rank Fusion (RRF)
    all_sids = set(bm25_rank_map.keys()) | set(sem_rank_map.keys())
    fused: List[Tuple[str, float]] = []
    w_bm25 = 1.0 - alpha if mode == "hybrid_rrf" else 1.0
    w_sem = alpha if mode == "hybrid_rrf" else 0.0

    for sid in all_sids:
        score = 0.0
        if sid in bm25_rank_map:
            score += w_bm25 / (rrf_k + bm25_rank_map[sid])
        if sid in sem_rank_map:
            score += w_sem / (rrf_k + sem_rank_map[sid])
        fused.append((sid, score))

    fused.sort(key=lambda x: x[1], reverse=True)
    results = []
    for sid, rrf_score in fused[:limit]:
        if sid in bm25_item_map:
            base = dict(bm25_item_map[sid])
        else:
            m = sem_meta_map[sid]
            base = {
                "session_id": sid,
                "ide_conversation_id": m.get("ide_conversation_id"),
                "source_store": m.get("source_store"),
                "title": m.get("title"),
                "track": m.get("track"),
                "started_at": m.get("started_at"),
                "updated_at": m.get("updated_at"),
                "updated_iso": core.fmt_ts(m.get("updated_at")),
                "turn_count": m.get("turn_count"),
                "has_brain": bool(m.get("brain_dir") and Path(m["brain_dir"]).exists()),
                "has_vault": bool(m.get("vault_bundle_path")),
                "vault_bundle_path": m.get("vault_bundle_path"),
                "waterfall_crystal": m.get("waterfall_crystal"),
                "score": None,
                "match_source": "semantic",
                "snippet": core._make_snippet(m.get("summary") or m.get("title") or "", query.split()),
            }
        base["rrf_score"] = round(rrf_score, 6)
        base["bm25_rank"] = bm25_rank_map.get(sid)
        base["sem_rank"] = sem_rank_map.get(sid)
        base["cosine_sim"] = round(sem_sim_map[sid], 4) if sid in sem_sim_map else None
        results.append(base)

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    out: Dict[str, Any] = {
        "query": query,
        "mode": mode,
        "alpha": alpha,
        "bm25_k": bm25_k,
        "count": len(results),
        "elapsed_ms": elapsed_ms,
        "results": results,
    }
    if fallback_reason:
        out["fallback_reason"] = fallback_reason
    return out


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="wm-session-restore-rd", description="Phase 4 R&D: File-Link Graph + Hybrid Semantic Reranker")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_gs = sub.add_parser("graph-sync", help="Extract artifact/file-link graph into session_restore.db")
    p_gs.add_argument("--db", type=Path, default=DEFAULT_DB)
    p_gs.add_argument("--force", action="store_true")
    p_gs.add_argument("--json", action="store_true")

    p_fs = sub.add_parser("file-sessions", help="Find sessions touching a file path or basename")
    p_fs.add_argument("path_or_basename")
    p_fs.add_argument("--db", type=Path, default=DEFAULT_DB)
    p_fs.add_argument("--limit", type=int, default=20)
    p_fs.add_argument("--json", action="store_true")

    p_rel = sub.add_parser("related", help="Find sessions sharing non-generic files/artifacts (IDF weighted)")
    p_rel.add_argument("session_id")
    p_rel.add_argument("--db", type=Path, default=DEFAULT_DB)
    p_rel.add_argument("--limit", type=int, default=10)
    p_rel.add_argument("--json", action="store_true")

    p_es = sub.add_parser("embed-sync", help="Sync $0 local bge-small session card embeddings")
    p_es.add_argument("--db", type=Path, default=DEFAULT_DB)
    p_es.add_argument("--endpoint", default=DEFAULT_EMBEDDER_ENDPOINT)
    p_es.add_argument("--model", default=DEFAULT_EMBED_MODEL)
    p_es.add_argument("--batch-size", type=int, default=32)
    p_es.add_argument("--limit", type=int, default=None)
    p_es.add_argument("--force", action="store_true")
    p_es.add_argument("--json", action="store_true")

    p_hs = sub.add_parser("hybrid-search", help="Hybrid BM25 + semantic RRF search")
    p_hs.add_argument("query")
    p_hs.add_argument("--db", type=Path, default=DEFAULT_DB)
    p_hs.add_argument("--limit", type=int, default=10)
    p_hs.add_argument("--bm25-k", type=int, default=40)
    p_hs.add_argument("--alpha", type=float, default=0.5)
    p_hs.add_argument("--endpoint", default=DEFAULT_EMBEDDER_ENDPOINT)
    p_hs.add_argument("--model", default=DEFAULT_EMBED_MODEL)
    p_hs.add_argument("--source", default="all")
    p_hs.add_argument("--track", default=None)
    p_hs.add_argument("--since", default=None)
    p_hs.add_argument("--until", default=None)
    p_hs.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    if args.cmd == "graph-sync":
        res = sync_file_graph(db_path=args.db, force=args.force)
    elif args.cmd == "file-sessions":
        res = query_file_sessions(args.path_or_basename, db_path=args.db, limit=args.limit)
    elif args.cmd == "related":
        res = query_related_sessions(args.session_id, db_path=args.db, limit=args.limit)
    elif args.cmd == "embed-sync":
        res = embed_sync(
            db_path=args.db,
            endpoint=args.endpoint,
            model=args.model,
            batch_size=args.batch_size,
            force=args.force,
            limit=args.limit,
        )
    elif args.cmd == "hybrid-search":
        res = hybrid_search(
            query=args.query,
            db_path=args.db,
            limit=args.limit,
            bm25_k=args.bm25_k,
            alpha=args.alpha,
            endpoint=args.endpoint,
            model=args.model,
            source=args.source,
            since=args.since,
            until=args.until,
            track=args.track,
        )
    else:  # pragma: no cover
        return 2

    if getattr(args, "json", False):
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
