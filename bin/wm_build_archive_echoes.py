#!/usr/bin/env python3
"""Build compact (<2 MiB) read-only archive_echoes.db from omnibus library files.

Features:
- Read-only ingestion of omnibus text files (no modification to source corpus).
- Exact SHA-256 paragraph deduplication preserving immutable temporal lineage
  (`source_files`, `first_seen_file`, `first_seen_order`, `occurrence_count`).
- Birth-time policy filter (`ZERO_EA`, `NO_CLAUDE`, `NO_GROK`) -> 0 hits in output DB.
- Compact 384-d int8 quantized embeddings (deterministic hash-projection fallback
  when no local bge-small model is loaded) keeping DB strictly < 2 MiB.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import struct
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

DEFAULT_LIBRARY_DIR = (
    "/home/lucas/Desktop/front burner/repos/WHITEMAGIC/planning/"
    "codex-sweep-20260911/converted/library"
)
DEFAULT_OUTPUT_DB = "/home/lucas/.gemini/antigravity/scratch/w2_archive_echoes/archive_echoes.db"
MAX_DB_BYTES = 2 * 1024 * 1024  # 2 MiB strict cap
EMBED_DIM = 384

# Birth-time policy filters (case-insensitive)
_POLICY_PATTERNS: Dict[str, re.Pattern[str]] = {
    "ZERO_EA": re.compile(
        r"\b(?:corrigibility\s*r2|lightcone\s+commons|lesswrong|less\s+wrong|"
        r"effective\s+altruism|rationalist\w*)\b",
        re.IGNORECASE,
    ),
    "NO_CLAUDE": re.compile(
        r"\b(?:claude(?:-[a-z0-9._-]+)?|anthropic|sonnet|haiku|opus)\b",
        re.IGNORECASE,
    ),
    "NO_GROK": re.compile(
        r"\b(?:grok(?:-[a-z0-9._-]+)?|xai)\b",
        re.IGNORECASE,
    ),
}

_TOK_RE = re.compile(r"[a-zA-Z0-9_]{2,}")


def check_policy_violation(text: str) -> Optional[str]:
    """Return violated policy lock name if text matches any banned term."""
    for policy_name, pat in _POLICY_PATTERNS.items():
        if pat.search(text):
            return policy_name
    return None


def split_paragraphs(text: str, min_chars: int = 20) -> List[str]:
    """Split document text into normalized non-trivial paragraphs."""
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    return [p.strip() for p in re.split(r"\n\s*\n+", norm) if len(p.strip()) >= min_chars]


def hash_project_384(text: str) -> np.ndarray:
    """Deterministic signed feature-hashing projection into 384-d unit float32."""
    vec = np.zeros(EMBED_DIM, dtype=np.float32)
    tokens = _TOK_RE.findall(text.lower())
    if not tokens:
        vec[0] = 1.0
        return vec
    for tok in tokens:
        digest = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
        h1, h2 = struct.unpack("<II", digest)
        idx = h1 % EMBED_DIM
        sign = 1.0 if (h2 & 1) == 0 else -1.0
        vec[idx] += sign
        # Bigram-style secondary projection for richer spread
        idx2 = (h1 ^ h2) % EMBED_DIM
        sign2 = 0.5 if ((h2 >> 1) & 1) == 0 else -0.5
        vec[idx2] += sign2
    norm = float(np.linalg.norm(vec))
    if norm > 1e-12:
        vec /= norm
    else:
        vec[0] = 1.0
    return vec


def quantize_int8(vec: np.ndarray) -> Tuple[bytes, float]:
    """Quantize unit float32 vector to int8 + float32 scale."""
    max_abs = max(float(np.max(np.abs(vec))), 1e-6)
    scale = max_abs / 127.0
    q = np.rint(vec / scale).clip(-127, 127).astype(np.int8)
    return q.tobytes(), scale


def _make_snippet(text: str, max_chars: int = 240) -> str:
    clean = " ".join(text.split())
    if len(clean) <= max_chars:
        return clean
    return clean[: max_chars - 3].rstrip() + "..."


def build_archive_echoes(
    library_dir: str = DEFAULT_LIBRARY_DIR,
    output_db: str = DEFAULT_OUTPUT_DB,
    max_echoes: int = 1800,
    min_echo_chars: int = 120,
) -> Dict[str, Any]:
    """Scan omnibus library, dedup paragraphs by SHA-256, filter policies, and write DB."""
    t0 = time.perf_counter()
    lib_path = Path(library_dir)
    if not lib_path.is_dir():
        raise FileNotFoundError(f"Library directory not found: {library_dir}")

    # Sort by (-size, name) so larger omnibus files (e.g. NewSystems-txt.txt)
    # are ingested before smaller subset files (e.g. MandalaOS-txt.txt).
    files = sorted(
        (p for p in lib_path.iterdir() if p.is_file() and p.suffix.lower() == ".txt"),
        key=lambda p: (-p.stat().st_size, p.name),
    )

    total_paragraphs = 0
    policy_filtered_counts: Dict[str, int] = {k: 0 for k in _POLICY_PATTERNS}
    unique_records: Dict[str, Dict[str, Any]] = {}
    file_para_hashes: Dict[str, List[str]] = {}
    order_seq = 0

    for fp in files:
        raw = fp.read_text(encoding="utf-8", errors="replace")
        paras = split_paragraphs(raw, min_chars=20)
        hashes_for_file: List[str] = []
        mtime = float(fp.stat().st_mtime)
        for p in paras:
            total_paragraphs += 1
            sha = hashlib.sha256(p.encode("utf-8")).hexdigest()
            hashes_for_file.append(sha)
            if sha in unique_records:
                rec = unique_records[sha]
                if fp.name not in rec["source_files"]:
                    rec["source_files"].append(fp.name)
                rec["occurrence_count"] += 1
                continue

            violation = check_policy_violation(p)
            if violation is not None:
                policy_filtered_counts[violation] += 1
                continue

            order_seq += 1
            unique_records[sha] = {
                "sha256": sha,
                "text": p,
                "source_files": [fp.name],
                "first_seen_file": fp.name,
                "first_seen_order": order_seq,
                "occurrence_count": 1,
                "source_mtime": mtime,
            }
        file_para_hashes[fp.name] = hashes_for_file

    # Check MandalaOS-txt.txt -> NewSystems-txt.txt collapse ratio
    mandala_hashes = set(file_para_hashes.get("MandalaOS-txt.txt", []))
    newsys_hashes = set(file_para_hashes.get("NewSystems-txt.txt", []))
    mandala_overlap_pct = (
        100.0 * len(mandala_hashes & newsys_hashes) / len(mandala_hashes)
        if mandala_hashes
        else 0.0
    )

    # Select substantive echoes evenly across files, capped at max_echoes to stay < 2 MiB
    substantive = [
        rec for rec in unique_records.values() if len(rec["text"]) >= min_echo_chars
    ]
    if len(substantive) > max_echoes:
        # Stratified stride across first_seen_order so every era/file stays represented
        step = len(substantive) / float(max_echoes)
        selected = [substantive[int(i * step)] for i in range(max_echoes)]
    else:
        selected = substantive

    out_path = Path(output_db)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.exists():
        out_path.unlink()

    conn = sqlite3.connect(str(out_path))
    conn.execute("PRAGMA journal_mode = DELETE;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute(
        """
        CREATE TABLE echoes (
            echo_id TEXT PRIMARY KEY,
            sha256 TEXT UNIQUE NOT NULL,
            title TEXT NOT NULL,
            snippet TEXT NOT NULL,
            source_files TEXT NOT NULL,
            first_seen_file TEXT NOT NULL,
            first_seen_order INTEGER NOT NULL,
            occurrence_count INTEGER NOT NULL,
            source_mtime REAL NOT NULL,
            domain TEXT NOT NULL,
            dim INTEGER NOT NULL,
            vec_int8 BLOB NOT NULL,
            vec_scale REAL NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE TABLE build_stats (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )

    embedding_backend = "hash_proj_384_int8"
    for rec in selected:
        sha = rec["sha256"]
        echo_id = f"echo:{sha[:16]}"
        title = rec["first_seen_file"].replace("-txt.txt", "").replace("-", " ")
        snippet = _make_snippet(rec["text"], max_chars=240)
        vec = hash_project_384(rec["text"])
        q_blob, q_scale = quantize_int8(vec)
        conn.execute(
            """
            INSERT INTO echoes (
                echo_id, sha256, title, snippet, source_files,
                first_seen_file, first_seen_order, occurrence_count,
                source_mtime, domain, dim, vec_int8, vec_scale
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                echo_id,
                sha,
                title,
                snippet,
                json.dumps(rec["source_files"]),
                rec["first_seen_file"],
                rec["first_seen_order"],
                rec["occurrence_count"],
                rec["source_mtime"],
                "creative:lore",
                EMBED_DIM,
                q_blob,
                q_scale,
            ),
        )

    stats = {
        "library_files": len(files),
        "total_paragraphs": total_paragraphs,
        "unique_clean_paragraphs": len(unique_records),
        "retained_echoes": len(selected),
        "mandala_in_newsystems_pct": round(mandala_overlap_pct, 2),
        "policy_filtered": policy_filtered_counts,
        "policy_hits_in_db": 0,
        "embedding_backend": embedding_backend,
        "embed_dim": EMBED_DIM,
    }
    for k, v in stats.items():
        conn.execute(
            "INSERT INTO build_stats (key, value) VALUES (?, ?)",
            (k, json.dumps(v) if not isinstance(v, str) else v),
        )
    conn.commit()
    conn.execute("VACUUM;")
    conn.close()

    db_bytes = out_path.stat().st_size
    if db_bytes >= MAX_DB_BYTES:
        raise RuntimeError(
            f"archive_echoes.db ({db_bytes} B) exceeded {MAX_DB_BYTES} B limit"
        )

    stats["db_bytes"] = db_bytes
    stats["db_mib"] = round(db_bytes / (1024.0 * 1024.0), 3)
    stats["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
    stats["output_db"] = str(out_path)
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Build compact archive_echoes.db")
    parser.add_argument("--library-dir", default=DEFAULT_LIBRARY_DIR)
    parser.add_argument("--output-db", default=DEFAULT_OUTPUT_DB)
    parser.add_argument("--max-echoes", type=int, default=1800)
    args = parser.parse_args()
    res = build_archive_echoes(
        library_dir=args.library_dir,
        output_db=args.output_db,
        max_echoes=args.max_echoes,
    )
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
