#!/usr/bin/env python3
"""Hybrid A: <25 ms Resonant Turn-0 Ranker with L3-Resident int8/fp16 Vector Cache
and Mandatory Wildcard Bisociation Echo (C-088 Blueprint §4, §6 W2, §8.1).

Strictly read-only against session_restore.db, ide_chat.db, and waterfall/.
No synchronous HTTP calls on the hot path; graceful <15 ms cold-track fallback.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import numpy as np

DEFAULT_SESSION_DB = "/home/lucas/.local/share/whitemagic/session_restore.db"
DEFAULT_IDE_CHAT_DB = "/home/lucas/.local/state/sangha/ide_chat.db"
DEFAULT_WATERFALL_DIR = "/home/lucas/.local/share/whitemagic/waterfall"

ZONE1_MAX_TOKENS = 450
ZONE1_MAX_BYTES = 1800
WILDCARD_MAX_TOKENS = 75
WILDCARD_MAX_BYTES = 300
WILDCARD_MIN_AGE_DAYS = 30.0
WILDCARD_COOLDOWN_SEC = 30 * 86400

DOMAIN_CODEX = "codex"
DOMAIN_CREATIVE_LORE = "creative:lore"
_ALLOWED_DOMAINS = frozenset({DOMAIN_CODEX, DOMAIN_CREATIVE_LORE})
_DEFAULT_DOMAIN_FENCE_KEY = b"wm/turn0-domain-fence/v1"

# Mean-centered antithetic bisociation band & encoder calibration hook
# (arXiv:2606.29571v1: top-1 PC variance ratio predicts cosine failure at r=0.940)
BISOC_CCOS_LOW = 0.35
BISOC_CCOS_HIGH = 0.65
BISOC_CALIBRATION_R = 0.940

_STOPWORDS = frozenset({
    "the", "and", "for", "that", "this", "with", "from", "have", "are", "was",
    "were", "will", "into", "your", "about", "track", "pool", "crystal", "turn",
    "next", "action", "goal", "file", "home", "lucas", "local", "share", "md",
    "py", "json", "jsonl", "none", "true", "false", "null", "using", "via",
})
_TOK_RE = re.compile(r"[a-zA-Z0-9_]{3,}")
_PATH_RE = re.compile(r"(?:/home/lucas/[^\s`'\")\]]+|[a-zA-Z0-9_.-]+/[a-zA-Z0-9_./-]+\.(?:py|rs|ts|tsx|js|md|sh|toml|json|yaml|yml))")


def estimate_tokens(text: str) -> int:
    """Conservative UTF-8 byte-based token estimate matching Turn-0 budgets."""
    if not text:
        return 0
    return (len(text.encode("utf-8")) + 3) // 4


def tokenize(text: str) -> Set[str]:
    if not text:
        return set()
    return {t.lower() for t in _TOK_RE.findall(text) if t.lower() not in _STOPWORDS}


def lexical_overlap(a: Set[str], b: Set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    return inter / float(min(len(a), len(b)))


def _era_span_bonus(age_days: float) -> float:
    if age_days < WILDCARD_MIN_AGE_DAYS:
        return 0.0
    return 1.0 + min(0.5, (age_days - WILDCARD_MIN_AGE_DAYS) / 360.0)


def compute_domain_fence_tag(domain: str, secret: Optional[bytes] = None) -> str:
    """Cryptographic Turn-0 domain fence tag (HMAC-SHA256) preventing cross-domain KV radix sharing."""
    if domain not in _ALLOWED_DOMAINS:
        raise ValueError(f"Unsupported domain fence: {domain!r}")
    key = secret if secret is not None else _DEFAULT_DOMAIN_FENCE_KEY
    mac = hmac.new(key, f"wm/turn0/v1/{domain}".encode("utf-8"), hashlib.sha256).hexdigest()
    return mac[:16]


def calibrate_encoder_band(
    top1_pc_var_ratio: float,
    base_low: float = BISOC_CCOS_LOW,
    base_high: float = BISOC_CCOS_HIGH,
) -> Tuple[float, float]:
    """Per-encoder top-1 PC variance-ratio calibration hook (r=0.940 predictor, arXiv:2606.29571v1).

    For well-spread encoders (top1_pc_var_ratio <= 0.25), returns the nominal [0.35, 0.65] band.
    For crowded/anisotropic encoders (>0.25), nudges the lower bound slightly down to preserve recall
    while keeping the upper bound <= 0.65 to exclude near-duplicate clones (>0.95).
    """
    if top1_pc_var_ratio <= 0.25:
        return base_low, base_high
    shift = min(0.10, max(0.0, (top1_pc_var_ratio - 0.25) * 0.25))
    return round(max(0.20, base_low - shift), 4), base_high


def _estimate_top1_pc_var_ratio(mat: np.ndarray) -> float:
    """Fast power-iteration estimate of top-1 principal variance ratio of centered matrix."""
    if mat.shape[0] < 4 or mat.shape[1] < 2:
        return 0.0
    centered = mat - mat.mean(axis=0, keepdims=True)
    total_var = float(np.sum(centered * centered))
    if total_var <= 1e-12:
        return 0.0
    v = np.ones(centered.shape[1], dtype=np.float32)
    v /= float(np.linalg.norm(v))
    for _ in range(6):
        proj = centered @ v
        v_next = centered.T @ proj
        nrm = float(np.linalg.norm(v_next))
        if nrm <= 1e-12:
            return 0.0
        v = v_next / nrm
    top1_var = float(np.sum((centered @ v) ** 2))
    return min(1.0, max(0.0, top1_var / total_var))


@dataclass
class QueryFingerprint:
    track_slug: str
    goal_text: str
    active_files: List[str] = field(default_factory=list)
    spine_sha: str = ""
    now_ts: float = field(default_factory=time.time)
    cooldown_map: Dict[str, float] = field(default_factory=dict)
    domain: str = DOMAIN_CODEX
    domain_secret: Optional[bytes] = None


@dataclass
class DiscoveryEntry:
    disc_id: int
    key: str
    fact: str
    domain: str
    evidence: str
    status: str
    created_ts: float
    tokens: Set[str]
    file_basenames: Set[str]
    is_blocker: bool


@dataclass
class RankedCandidate:
    kind: str  # "discovery" | "session" | "wildcard"
    item_id: str
    track: str
    title: str
    snippet: str
    score: float
    file_idf: float
    cosine: float
    recency_qual: float
    age_days: float
    status: str = ""
    evidence: str = ""
    bisociation: float = 0.0
    domain: str = DOMAIN_CODEX
    source_files: Tuple[str, ...] = ()
    first_seen_order: int = 0


@dataclass
class ResonantPacket:
    track_slug: str
    latency_ms: float
    stage1_ms: float
    stage2_ms: float
    cold_fallback: bool
    discoveries: List[RankedCandidate]
    sessions: List[RankedCandidate]
    wildcard: Optional[RankedCandidate]
    markdown: str
    est_tokens: int
    wildcard_tokens: int
    cache_bytes: int
    domain: str = DOMAIN_CODEX
    domain_tag: str = ""


def _parse_iso_ts(val: Any) -> float:
    if val is None:
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    if not s:
        return 0.0
    try:
        from datetime import datetime, timezone
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


class QuantizedVectorCache:
    """L3-resident int8/fp16 quantized embedding matrix + IDF file graph."""

    def __init__(self, quant: str = "int8") -> None:
        if quant not in ("int8", "fp16"):
            raise ValueError(f"Unsupported quant mode: {quant}")
        self.quant = quant
        self.session_ids: List[str] = []
        self.id_to_idx: Dict[str, int] = {}
        self.tracks: List[str] = []
        self.titles: List[str] = []
        self.summaries: List[str] = []
        self.updated_ts: np.ndarray = np.zeros(0, dtype=np.float64)
        self.tokens: List[Set[str]] = []
        self.q_mat: np.ndarray = np.zeros((0, 384), dtype=np.int8 if quant == "int8" else np.float16)
        self.scales: np.ndarray = np.zeros(0, dtype=np.float32)
        self.track_centroids: Dict[str, np.ndarray] = {}
        self.track_indices: Dict[str, List[int]] = defaultdict(list)

        # File-graph IDF
        self.file_to_sessions: Dict[str, List[int]] = defaultdict(list)
        self.basename_to_sessions: Dict[str, List[int]] = defaultdict(list)
        self.file_idf: Dict[str, float] = {}
        self.basename_idf: Dict[str, float] = {}
        self.session_files: Dict[int, Set[str]] = defaultdict(set)
        self.session_basenames: Dict[int, Set[str]] = defaultdict(set)

        # Live fleet_discoveries
        self.discoveries: List[DiscoveryEntry] = []
        self.inverted_tokens: Dict[str, List[int]] = defaultdict(list)
        self.token_idf: Dict[str, float] = {}
        self.dim: int = 384

        # Mean-centered bisociation state (sessions)
        self.corpus_mean: Optional[np.ndarray] = None
        self.centered_q_mat: np.ndarray = np.zeros((0, 384), dtype=np.int8 if quant == "int8" else np.float16)
        self.centered_scales: np.ndarray = np.zeros(0, dtype=np.float32)
        self.top1_pc_var_ratio: float = 0.0

        # Optional read-only archive_echoes.db state (strictly creative:lore domain)
        self.echo_ids: List[str] = []
        self.echo_titles: List[str] = []
        self.echo_snippets: List[str] = []
        self.echo_source_files: List[Tuple[str, ...]] = []
        self.echo_first_seen_order: List[int] = []
        self.echo_mtimes: np.ndarray = np.zeros(0, dtype=np.float64)
        self.echo_tokens: List[Set[str]] = []
        self.echo_domains: List[str] = []
        self.echo_q_mat: np.ndarray = np.zeros((0, 384), dtype=np.int8)
        self.echo_scales: np.ndarray = np.zeros(0, dtype=np.float32)
        self.echo_mean: Optional[np.ndarray] = None
        self.echo_centered_q_mat: np.ndarray = np.zeros((0, 384), dtype=np.int8)
        self.echo_centered_scales: np.ndarray = np.zeros(0, dtype=np.float32)
        self.echo_top1_pc_var_ratio: float = 0.0

    @property
    def matrix_nbytes(self) -> int:
        return int(
            self.q_mat.nbytes
            + self.scales.nbytes
            + self.echo_q_mat.nbytes
            + self.echo_scales.nbytes
        )

    def load(
        self,
        session_db: str = DEFAULT_SESSION_DB,
        ide_chat_db: str = DEFAULT_IDE_CHAT_DB,
        archive_echoes_db: Optional[str] = None,
    ) -> Dict[str, Any]:
        t0 = time.perf_counter()
        conn = sqlite3.connect(f"file:{session_db}?mode=ro", uri=True)
        rows = conn.execute(
            """
            SELECT e.session_id, e.dim, e.vec,
                   COALESCE(s.track, ''), COALESCE(s.title, ''), COALESCE(s.summary, ''),
                   COALESCE(s.updated_at, s.started_at, 0)
            FROM session_embeddings e
            LEFT JOIN sessions s ON s.session_id = e.session_id
            """
        ).fetchall()

        raw_vecs: List[np.ndarray] = []
        ts_list: List[float] = []
        df_tok: Counter = Counter()

        for sid, dim, blob, track, title, summary, upd in rows:
            if not blob:
                continue
            v = np.frombuffer(blob, dtype=np.float32)
            if v.shape[0] != int(dim):
                continue
            self.dim = int(dim)
            norm = float(np.linalg.norm(v))
            if norm > 1e-12:
                v = v / norm
            idx = len(self.session_ids)
            self.session_ids.append(str(sid))
            self.id_to_idx[str(sid)] = idx
            t_str = str(track or "").strip()
            self.tracks.append(t_str)
            self.titles.append(str(title or "")[:160])
            self.summaries.append(str(summary or "")[:320])
            ts_list.append(_parse_iso_ts(upd))
            toks = tokenize(f"{t_str} {title or ''} {(summary or '')[:220]}")
            self.tokens.append(toks)
            for tok in toks:
                self.inverted_tokens[tok].append(idx)
                df_tok[tok] += 1
            if t_str:
                self.track_indices[t_str].append(idx)
            raw_vecs.append(v)

        n = len(raw_vecs)
        self.updated_ts = np.array(ts_list, dtype=np.float64)
        if n > 0:
            mat = np.vstack(raw_vecs).astype(np.float32)
            if self.quant == "int8":
                max_abs = np.maximum(np.max(np.abs(mat), axis=1), 1e-6)
                self.scales = (max_abs / 127.0).astype(np.float32)
                self.q_mat = np.rint(mat / self.scales[:, None]).clip(-127, 127).astype(np.int8)
            else:
                self.q_mat = mat.astype(np.float16)
                self.scales = np.ones(n, dtype=np.float32)

            # Build track centroids (cached normalized mean vectors)
            for trk, idxs in self.track_indices.items():
                sub = mat[idxs]
                c = sub.mean(axis=0)
                cn = float(np.linalg.norm(c))
                if cn > 1e-12:
                    self.track_centroids[trk] = (c / cn).astype(np.float32)

            # Precompute corpus mean & centered quantized matrix for bisociation
            self.corpus_mean = mat.mean(axis=0).astype(np.float32)
            self.top1_pc_var_ratio = _estimate_top1_pc_var_ratio(mat)
            c_mat = mat - self.corpus_mean[None, :]
            c_norms = np.linalg.norm(c_mat, axis=1, keepdims=True)
            c_norms = np.where(c_norms > 1e-12, c_norms, 1.0)
            c_mat = (c_mat / c_norms).astype(np.float32)
            if self.quant == "int8":
                c_max = np.maximum(np.max(np.abs(c_mat), axis=1), 1e-6)
                self.centered_scales = (c_max / 127.0).astype(np.float32)
                self.centered_q_mat = np.rint(c_mat / self.centered_scales[:, None]).clip(-127, 127).astype(np.int8)
            else:
                self.centered_q_mat = c_mat.astype(np.float16)
                self.centered_scales = np.ones(n, dtype=np.float32)

            for tok, df in df_tok.items():
                self.token_idf[tok] = math.log((n + 1.0) / (df + 1.0)) + 1.0

        # Load file-link graph
        f_rows = conn.execute("SELECT session_id, path, basename FROM session_file_links").fetchall()
        conn.close()

        for sid, path, basename in f_rows:
            idx = self.id_to_idx.get(str(sid))
            if idx is None:
                continue
            p = str(path or "").strip()
            b = str(basename or "").strip().lower()
            if p and p not in self.session_files[idx]:
                self.session_files[idx].add(p)
                self.file_to_sessions[p].append(idx)
            if b and b not in self.session_basenames[idx]:
                self.session_basenames[idx].add(b)
                self.basename_to_sessions[b].append(idx)

        denom = max(n, 1)
        for p, idxs in self.file_to_sessions.items():
            self.file_idf[p] = math.log((denom + 1.0) / (len(idxs) + 1.0)) + 1.0
        for b, idxs in self.basename_to_sessions.items():
            # Down-weight very generic basenames slightly via sqrt
            base_idf = math.log((denom + 1.0) / (len(idxs) + 1.0)) + 1.0
            self.basename_idf[b] = base_idf * 0.65

        # Load live fleet_discoveries (optional if db missing)
        self.discoveries = []
        if ide_chat_db and os.path.isfile(ide_chat_db):
            c2 = sqlite3.connect(f"file:{ide_chat_db}?mode=ro", uri=True)
            now = time.time()
            d_rows = c2.execute(
                """
                SELECT id, key, fact, domain, evidence, status, created_at, expires_at
                FROM fleet_discoveries
                WHERE status IN ('verified', 'tentative')
                ORDER BY id DESC
                """
            ).fetchall()
            c2.close()
            for did, key, fact, domain, ev, status, cat, exp in d_rows:
                exp_ts = _parse_iso_ts(exp) if exp else 0.0
                if exp_ts and exp_ts < now:
                    continue
                fact_s = str(fact or "")
                key_s = str(key or "")
                ev_s = str(ev or "")
                dom_s = str(domain or "")
                toks = tokenize(f"{key_s} {dom_s} {fact_s} {ev_s}")
                bnames = {Path(m).name.lower() for m in _PATH_RE.findall(f"{fact_s} {ev_s}")}
                is_blk = "blocker" in key_s.lower() or "blocker" in fact_s.lower() or "blocked" in dom_s.lower()
                self.discoveries.append(DiscoveryEntry(
                    disc_id=int(did),
                    key=key_s,
                    fact=fact_s,
                    domain=dom_s,
                    evidence=ev_s,
                    status=str(status),
                    created_ts=_parse_iso_ts(cat),
                    tokens=toks,
                    file_basenames=bnames,
                    is_blocker=is_blk,
                ))

        # Load optional read-only archive_echoes.db (creative:lore domain only)
        if archive_echoes_db and os.path.isfile(archive_echoes_db):
            c3 = sqlite3.connect(f"file:{archive_echoes_db}?mode=ro", uri=True)
            e_rows = c3.execute(
                """
                SELECT echo_id, title, snippet, source_files, first_seen_order,
                       source_mtime, domain, dim, vec_int8, vec_scale
                FROM echoes
                ORDER BY first_seen_order ASC
                """
            ).fetchall()
            c3.close()
            e_vecs: List[np.ndarray] = []
            e_mtimes: List[float] = []
            for eid, title, snippet, sfiles_json, fs_order, smtime, dom, edim, vblob, vscale in e_rows:
                if not vblob or int(edim) != self.dim:
                    continue
                q_arr = np.frombuffer(vblob, dtype=np.int8)
                if q_arr.shape[0] != self.dim:
                    continue
                f_vec = q_arr.astype(np.float32) * float(vscale)
                fnorm = float(np.linalg.norm(f_vec))
                if fnorm > 1e-12:
                    f_vec /= fnorm
                self.echo_ids.append(str(eid))
                self.echo_titles.append(str(title or "")[:64])
                self.echo_snippets.append(str(snippet or "")[:240])
                try:
                    sf = tuple(json.loads(sfiles_json)) if sfiles_json else ()
                except Exception:
                    sf = ()
                self.echo_source_files.append(sf)
                self.echo_first_seen_order.append(int(fs_order))
                e_mtimes.append(float(smtime or 0.0))
                self.echo_domains.append(str(dom or DOMAIN_CREATIVE_LORE))
                self.echo_tokens.append(tokenize(f"{title or ''} {snippet or ''}"))
                e_vecs.append(f_vec)
            if e_vecs:
                emat = np.vstack(e_vecs).astype(np.float32)
                e_max = np.maximum(np.max(np.abs(emat), axis=1), 1e-6)
                self.echo_scales = (e_max / 127.0).astype(np.float32)
                self.echo_q_mat = np.rint(emat / self.echo_scales[:, None]).clip(-127, 127).astype(np.int8)
                self.echo_mtimes = np.array(e_mtimes, dtype=np.float64)
                self.echo_mean = emat.mean(axis=0).astype(np.float32)
                self.echo_top1_pc_var_ratio = _estimate_top1_pc_var_ratio(emat)
                ec_mat = emat - self.echo_mean[None, :]
                ec_norms = np.linalg.norm(ec_mat, axis=1, keepdims=True)
                ec_norms = np.where(ec_norms > 1e-12, ec_norms, 1.0)
                ec_mat = (ec_mat / ec_norms).astype(np.float32)
                ec_max = np.maximum(np.max(np.abs(ec_mat), axis=1), 1e-6)
                self.echo_centered_scales = (ec_max / 127.0).astype(np.float32)
                self.echo_centered_q_mat = np.rint(ec_mat / self.echo_centered_scales[:, None]).clip(-127, 127).astype(np.int8)

        load_ms = (time.perf_counter() - t0) * 1000.0
        return {
            "sessions": n,
            "tracks": len(self.track_centroids),
            "file_links": len(f_rows),
            "discoveries": len(self.discoveries),
            "archive_echoes": len(self.echo_ids),
            "quant": self.quant,
            "matrix_bytes": self.matrix_nbytes,
            "load_ms": round(load_ms, 2),
        }

    def cosine_all(self, query_vec: np.ndarray) -> np.ndarray:
        """Vectorized cosine similarity against L3-resident quantized matrix."""
        if self.q_mat.shape[0] == 0:
            return np.zeros(0, dtype=np.float32)
        q = query_vec.astype(np.float32)
        qn = float(np.linalg.norm(q))
        if qn > 1e-12:
            q = q / qn
        if self.quant == "int8":
            # int8 dot float32 -> fast BLAS/vectorized multiply scaled per row
            dots = self.q_mat.astype(np.float32) @ q
            return (dots * self.scales).astype(np.float32)
        else:
            return (self.q_mat.astype(np.float32) @ q).astype(np.float32)

    def centered_cosine_all(self, query_vec: np.ndarray) -> np.ndarray:
        """Mean-centered cosine similarity (ccos) against corpus-centered quantized matrix."""
        if self.centered_q_mat.shape[0] == 0 or self.corpus_mean is None:
            return np.zeros(0, dtype=np.float32)
        q = query_vec.astype(np.float32)
        qn = float(np.linalg.norm(q))
        if qn > 1e-12:
            q = q / qn
        q_c = q - self.corpus_mean
        q_cn = float(np.linalg.norm(q_c))
        if q_cn > 1e-12:
            q_c = q_c / q_cn
        if self.quant == "int8":
            dots = self.centered_q_mat.astype(np.float32) @ q_c
            return (dots * self.centered_scales).astype(np.float32)
        return (self.centered_q_mat.astype(np.float32) @ q_c).astype(np.float32)

    def echo_centered_cosine_all(self, query_vec: np.ndarray) -> np.ndarray:
        """Mean-centered cosine similarity (ccos) against archive_echoes.db quantized matrix."""
        if self.echo_centered_q_mat.shape[0] == 0 or self.echo_mean is None:
            return np.zeros(0, dtype=np.float32)
        q = query_vec.astype(np.float32)
        qn = float(np.linalg.norm(q))
        if qn > 1e-12:
            q = q / qn
        q_c = q - self.echo_mean
        q_cn = float(np.linalg.norm(q_c))
        if q_cn > 1e-12:
            q_c = q_c / q_cn
        dots = self.echo_centered_q_mat.astype(np.float32) @ q_c
        return (dots * self.echo_centered_scales).astype(np.float32)

    def _file_idf_scores(self, active_files: Sequence[str], candidate_indices: Optional[Set[int]] = None) -> Dict[int, float]:
        if not active_files:
            return {}
        q_paths = {f.strip() for f in active_files if f.strip()}
        q_bnames = {Path(f).name.lower() for f in q_paths if Path(f).name}
        denom = sum(self.file_idf.get(p, 2.0) for p in q_paths)
        if denom <= 1e-9:
            denom = sum(self.basename_idf.get(b, 1.0) for b in q_bnames) + 1e-9
        raw: Dict[int, float] = defaultdict(float)
        for p in q_paths:
            w = self.file_idf.get(p)
            if w is None:
                continue
            for idx in self.file_to_sessions.get(p, ()):
                if candidate_indices is None or idx in candidate_indices:
                    raw[idx] += w
        for b in q_bnames:
            w = self.basename_idf.get(b)
            if w is None:
                continue
            for idx in self.basename_to_sessions.get(b, ()):
                if candidate_indices is None or idx in candidate_indices:
                    # Add basename bonus only if not already counted via exact path
                    if not (self.session_files.get(idx, set()) & q_paths):
                        raw[idx] += w
        return {idx: min(1.0, v / denom) for idx, v in raw.items()}

    def _bm25_scores(self, q_tokens: Set[str]) -> Dict[int, float]:
        if not q_tokens:
            return {}
        scores: Dict[int, float] = defaultdict(float)
        max_possible = sum(self.token_idf.get(t, 1.0) for t in q_tokens) + 1e-9
        for t in q_tokens:
            idf = self.token_idf.get(t, 0.0)
            if idf <= 0.0:
                continue
            idxs = self.inverted_tokens.get(t)
            if not idxs or len(idxs) > 800:
                continue
            for idx in idxs:
                scores[idx] += idf
        return {idx: min(1.0, v / max_possible) for idx, v in scores.items()}

    def rank_resonant(self, q: QueryFingerprint, top_k_stage1: int = 60) -> ResonantPacket:
        t_start = time.perf_counter()
        domain = q.domain if q.domain in _ALLOWED_DOMAINS else DOMAIN_CODEX
        domain_tag = compute_domain_fence_tag(domain, q.domain_secret)
        q_tokens = tokenize(f"{q.track_slug} {q.goal_text}")
        q_bnames = {Path(f).name.lower() for f in q.active_files if f.strip()}
        exclude_idxs = set(self.track_indices.get(q.track_slug, ()))

        # Stage 1 (< 8 ms): File-Graph IDF + BM25 Top-60 candidates
        file_scores = self._file_idf_scores(q.active_files)
        bm25_scores = self._bm25_scores(q_tokens)
        merged_keys = set(file_scores.keys()) | set(bm25_scores.keys())
        for ex in exclude_idxs:
            merged_keys.discard(ex)

        stage1_ranked = sorted(
            merged_keys,
            key=lambda i: 0.60 * file_scores.get(i, 0.0) + 0.40 * bm25_scores.get(i, 0.0),
            reverse=True,
        )[:top_k_stage1]
        t_s1 = time.perf_counter()

        # Stage 2 (< 14 ms): Cached centroid cosine scan + Wildcard Bisociation
        centroid = self.track_centroids.get(q.track_slug)
        cold_fallback = centroid is None
        cos_vec: Optional[np.ndarray] = None
        ccos_vec: Optional[np.ndarray] = None
        echo_ccos_vec: Optional[np.ndarray] = None
        if centroid is not None:
            cos_vec = self.cosine_all(centroid)
            ccos_vec = self.centered_cosine_all(centroid)
            if domain == DOMAIN_CREATIVE_LORE and self.echo_centered_q_mat.shape[0] > 0:
                echo_ccos_vec = self.echo_centered_cosine_all(centroid)

        # Rank sibling sessions
        session_cands: List[RankedCandidate] = []
        pool_idxs = stage1_ranked
        if not pool_idxs and cos_vec is not None:
            order = np.argsort(-cos_vec)[:top_k_stage1]
            pool_idxs = [int(i) for i in order if int(i) not in exclude_idxs]

        for idx in pool_idxs:
            trk = self.tracks[idx]
            if trk == q.track_slug:
                continue
            if domain != DOMAIN_CREATIVE_LORE and trk.startswith(DOMAIN_CREATIVE_LORE):
                continue
            f_sc = file_scores.get(idx, 0.0)
            c_sc = max(0.0, float(cos_vec[idx])) if cos_vec is not None else bm25_scores.get(idx, 0.0)
            age_d = max(0.0, (q.now_ts - float(self.updated_ts[idx])) / 86400.0)
            rec = math.exp(-math.log(2.0) * age_d / 14.0)
            total = 0.40 * f_sc + 0.35 * c_sc + 0.25 * rec
            snippet = (self.summaries[idx] or self.titles[idx]).replace("\n", " ").strip()[:130]
            session_cands.append(RankedCandidate(
                kind="session",
                item_id=self.session_ids[idx],
                track=trk or self.session_ids[idx][:8],
                title=self.titles[idx][:80],
                snippet=snippet,
                score=total,
                file_idf=f_sc,
                cosine=c_sc,
                recency_qual=rec,
                age_days=age_d,
            ))
        session_cands.sort(key=lambda c: c.score, reverse=True)
        # Deduplicate by track
        dedup_sessions: List[RankedCandidate] = []
        seen_tracks: Set[str] = set()
        for sc in session_cands:
            if sc.track in seen_tracks:
                continue
            seen_tracks.add(sc.track)
            dedup_sessions.append(sc)
            if len(dedup_sessions) >= 2:
                break

        # Fail-closed domain fence on discoveries: never leak creative:lore into codex
        disc_cands: List[RankedCandidate] = []
        for d in self.discoveries:
            if domain != DOMAIN_CREATIVE_LORE and d.domain == DOMAIN_CREATIVE_LORE:
                continue
            if q.track_slug and q.track_slug.lower() in d.key.lower():
                continue
            f_ov = len(q_bnames & d.file_basenames) / float(len(q_bnames)) if (q_bnames and d.file_basenames) else 0.0
            t_ov = lexical_overlap(q_tokens, d.tokens)
            age_d = max(0.0, (q.now_ts - d.created_ts) / 86400.0) if d.created_ts else 30.0
            rec = math.exp(-math.log(2.0) * age_d / 3.0)
            qual = min(1.0, (0.35 if d.status == "verified" else 0.15) + (0.40 if d.is_blocker else 0.0) + 0.25 * rec)
            total = 0.40 * f_ov + 0.35 * t_ov + 0.25 * qual
            if total < 0.08:
                continue
            disc_cands.append(RankedCandidate(
                kind="discovery",
                item_id=f"disc:{d.disc_id}",
                track=d.domain or d.key,
                title=d.key[:48],
                snippet=d.fact.replace("\n", " ").strip()[:135],
                score=total,
                file_idf=f_ov,
                cosine=t_ov,
                recency_qual=qual,
                age_days=age_d,
                status="blocker" if d.is_blocker else d.status,
                evidence=d.evidence[:40],
            ))
        disc_cands.sort(key=lambda c: c.score, reverse=True)
        top_discs = disc_cands[:3]

        # Mandatory Wildcard Bisociation Echo (>=30d old, 30d cooldown, shared_sessions == 0)
        shared_file_idxs = set(file_scores.keys())
        wildcard = self._pick_wildcard(
            q,
            q_tokens,
            exclude_idxs | shared_file_idxs,
            cos_vec,
            ccos_vec,
            echo_ccos_vec,
            cold_fallback,
            domain=domain,
        )
        t_s2 = time.perf_counter()

        md, est_tok, wc_tok = render_turn0_packet(
            top_discs,
            dedup_sessions,
            wildcard,
            cold_fallback,
            domain=domain,
            domain_tag=domain_tag,
        )
        return ResonantPacket(
            track_slug=q.track_slug,
            latency_ms=(t_s2 - t_start) * 1000.0,
            stage1_ms=(t_s1 - t_start) * 1000.0,
            stage2_ms=(t_s2 - t_s1) * 1000.0,
            cold_fallback=cold_fallback,
            discoveries=top_discs,
            sessions=dedup_sessions,
            wildcard=wildcard,
            markdown=md,
            est_tokens=est_tok,
            wildcard_tokens=wc_tok,
            cache_bytes=self.matrix_nbytes,
            domain=domain,
            domain_tag=domain_tag,
        )

    def _pick_wildcard(
        self,
        q: QueryFingerprint,
        q_tokens: Set[str],
        exclude_idxs: Set[int],
        cos_vec: Optional[np.ndarray],
        ccos_vec: Optional[np.ndarray],
        echo_ccos_vec: Optional[np.ndarray],
        cold_fallback: bool,
        domain: str = DOMAIN_CODEX,
    ) -> Optional[RankedCandidate]:
        n = len(self.session_ids)
        best_idx = -1
        best_is_echo = False
        best_score = -1.0
        best_cos = 0.0
        best_age = 0.0

        # 1. Session-store candidates (exclude creative:lore tracks when domain != creative:lore)
        if n > 0:
            ages = (q.now_ts - self.updated_ts) / 86400.0
            min_valid_ts = 1_577_836_800.0  # 2020-01-01T00:00:00Z
            has_substance = np.array([
                bool((self.summaries[i] or "").strip()) or (
                    bool((self.titles[i] or "").strip())
                    and not (self.titles[i] or "").startswith("Antigravity IDE session ")
                    and len((self.titles[i] or "").strip()) >= 14
                )
                for i in range(n)
            ], dtype=bool)
            domain_ok = np.array([
                domain == DOMAIN_CREATIVE_LORE or not self.tracks[i].startswith(DOMAIN_CREATIVE_LORE)
                for i in range(n)
            ], dtype=bool)
            eligible_mask = (
                (self.updated_ts >= min_valid_ts)
                & (ages >= WILDCARD_MIN_AGE_DAYS)
                & has_substance
                & domain_ok
            )
            if not np.any(eligible_mask):
                eligible_mask = (ages >= WILDCARD_MIN_AGE_DAYS) & domain_ok

            if np.any(eligible_mask):
                if ccos_vec is not None and not cold_fallback:
                    band_low, band_high = calibrate_encoder_band(self.top1_pc_var_ratio)
                    in_band = eligible_mask & (ccos_vec >= band_low) & (ccos_vec <= band_high)
                    cand_idxs = np.flatnonzero(in_band)
                    use_raw_fallback = len(cand_idxs) == 0 and n < 16 and cos_vec is not None
                    if use_raw_fallback:
                        cand_idxs = np.flatnonzero(eligible_mask & (cos_vec > 0.05) & (cos_vec <= 0.95))
                    for idx_np in cand_idxs:
                        idx = int(idx_np)
                        if idx in exclude_idxs:
                            continue
                        sid = self.session_ids[idx]
                        last_shown = q.cooldown_map.get(sid, 0.0)
                        if last_shown and (q.now_ts - last_shown) < WILDCARD_COOLDOWN_SEC:
                            continue
                        age_d = float(ages[idx])
                        bonus = _era_span_bonus(age_d)
                        lex_ov = lexical_overlap(q_tokens, self.tokens[idx])
                        c_val = float(cos_vec[idx]) if use_raw_fallback else float(ccos_vec[idx])
                        bisoc = c_val * (1.0 - lex_ov) * bonus
                        if bisoc > best_score:
                            best_score = bisoc
                            best_idx = idx
                            best_is_echo = False
                            best_cos = c_val
                            best_age = age_d
                else:
                    elig_idxs = np.flatnonzero(eligible_mask)
                    order = elig_idxs[np.argsort(-ages[elig_idxs])][:120]
                    for idx_np in order:
                        idx = int(idx_np)
                        if idx in exclude_idxs:
                            continue
                        sid = self.session_ids[idx]
                        last_shown = q.cooldown_map.get(sid, 0.0)
                        if last_shown and (q.now_ts - last_shown) < WILDCARD_COOLDOWN_SEC:
                            continue
                        age_d = float(ages[idx])
                        lex_ov = lexical_overlap(q_tokens, self.tokens[idx])
                        bisoc = 0.5 * (1.0 - lex_ov) * _era_span_bonus(age_d)
                        if bisoc > best_score:
                            best_score = bisoc
                            best_idx = idx
                            best_is_echo = False
                            best_cos = 0.0
                            best_age = age_d

        # 2. archive_echoes.db candidates (ONLY when domain == DOMAIN_CREATIVE_LORE; fail closed otherwise)
        if (
            domain == DOMAIN_CREATIVE_LORE
            and echo_ccos_vec is not None
            and not cold_fallback
            and len(self.echo_ids) > 0
        ):
            eb_low, eb_high = calibrate_encoder_band(self.echo_top1_pc_var_ratio)
            e_in_band = np.flatnonzero((echo_ccos_vec >= eb_low) & (echo_ccos_vec <= eb_high))
            for e_idx_np in e_in_band:
                e_idx = int(e_idx_np)
                eid = self.echo_ids[e_idx]
                last_shown = q.cooldown_map.get(eid, 0.0)
                if last_shown and (q.now_ts - last_shown) < WILDCARD_COOLDOWN_SEC:
                    continue
                age_d = max(WILDCARD_MIN_AGE_DAYS, (q.now_ts - float(self.echo_mtimes[e_idx])) / 86400.0)
                lex_ov = lexical_overlap(q_tokens, self.echo_tokens[e_idx])
                c_val = float(echo_ccos_vec[e_idx])
                bisoc = c_val * (1.0 - lex_ov) * _era_span_bonus(age_d)
                if bisoc > best_score:
                    best_score = bisoc
                    best_idx = e_idx
                    best_is_echo = True
                    best_cos = c_val
                    best_age = age_d

        if best_idx < 0:
            return None
        if best_is_echo:
            title = self.echo_titles[best_idx]
            snippet = self.echo_snippets[best_idx]
            return RankedCandidate(
                kind="wildcard",
                item_id=self.echo_ids[best_idx],
                track=f"echo:{self.echo_first_seen_order[best_idx]}",
                title=title[:64],
                snippet=snippet[:180],
                score=best_score,
                file_idf=0.0,
                cosine=best_cos,
                recency_qual=0.0,
                age_days=best_age,
                bisociation=best_score,
                domain=self.echo_domains[best_idx],
                source_files=self.echo_source_files[best_idx],
                first_seen_order=self.echo_first_seen_order[best_idx],
            )

        title = (self.titles[best_idx] or self.tracks[best_idx] or self.session_ids[best_idx][:8]).replace("\n", " ").strip()
        summary = (self.summaries[best_idx] or "").replace("\n", " ").strip()
        snippet = f"{title}: {summary}" if summary and summary != title else title
        return RankedCandidate(
            kind="wildcard",
            item_id=self.session_ids[best_idx],
            track=self.tracks[best_idx] or f"era_{int(best_age)}d",
            title=title[:64],
            snippet=snippet[:180],
            score=best_score,
            file_idf=0.0,
            cosine=best_cos,
            recency_qual=0.0,
            age_days=best_age,
            bisociation=best_score,
            domain=DOMAIN_CODEX,
        )


def _trim_to_bytes(text: str, max_bytes: int) -> str:
    b = text.encode("utf-8")
    if len(b) <= max_bytes:
        return text
    cut = b[: max(0, max_bytes - 3)].decode("utf-8", errors="ignore").rstrip()
    return cut + "..."


def render_turn0_packet(
    discoveries: Sequence[RankedCandidate],
    sessions: Sequence[RankedCandidate],
    wildcard: Optional[RankedCandidate],
    cold_fallback: bool,
    immutable_cache_safe: bool = True,
    domain: str = DOMAIN_CODEX,
    domain_tag: str = "",
) -> Tuple[str, int, int]:
    mode_tag = "cold-bm25" if cold_fallback else "int8-l3"
    fence_part = f" · {domain}:{domain_tag}" if domain_tag else f" · {domain}"
    lines: List[str] = [
        f"### Resonant Cross-Track Context (v3.5 · {mode_tag}{fence_part} · <=450 tok · Immutable)"
    ]
    if discoveries:
        lines.append("- **Sibling Discoveries:**")
        for i, d in enumerate(discoveries[:3], 1):
            snip = _trim_to_bytes(d.snippet, 125)
            if immutable_cache_safe:
                # Zero dynamic floats/timestamps so Turn-0 KV prefix cache stays warm
                lines.append(f"  {i}. `[{d.status}]` `{d.title}`: {snip}")
            else:
                lines.append(f"  {i}. `[{d.status}|f={d.file_idf:.2f}|t={d.cosine:.2f}]` `{d.title}`: {snip}")
    if sessions:
        lines.append("- **Related Tracks:**")
        for i, s in enumerate(sessions[:2], 1):
            snip = _trim_to_bytes(s.snippet, 115)
            if immutable_cache_safe:
                lines.append(f"  {i}. `{s.track}`: {snip}")
            else:
                lines.append(f"  {i}. `[f={s.file_idf:.2f}|c={s.cosine:.2f}]` `{s.track}`: {snip}")

    wc_line = ""
    if wildcard is not None:
        if immutable_cache_safe:
            # Stable identifier only (no ticking age_days or float scores)
            head = f"- **Wildcard Echo (`{wildcard.track}`):** "
        else:
            head = f"- **Wildcard Echo (`{int(wildcard.age_days)}d`, bisoc={wildcard.bisociation:.2f}, cos={wildcard.cosine:.2f}):** "
        rem = max(40, WILDCARD_MAX_BYTES - len(head.encode("utf-8")))
        wc_line = head + _trim_to_bytes(wildcard.snippet, rem)
        lines.append(wc_line)

    md = "\n".join(lines)
    if len(md.encode("utf-8")) > ZONE1_MAX_BYTES:
        md = _trim_to_bytes(md, ZONE1_MAX_BYTES)
    return md, estimate_tokens(md), estimate_tokens(wc_line)


def extract_pool_fingerprints(waterfall_dir: str = DEFAULT_WATERFALL_DIR, limit: int = 20) -> Tuple[List[QueryFingerprint], Dict[str, List[str]]]:
    """Parse up to `limit` historical Waterfall crystals and their alphabetical baselines."""
    root = Path(waterfall_dir)
    if not root.is_dir():
        return [], {}
    crystals = sorted(p for p in root.glob("*/LATEST_TURN0_CRYSTAL.md") if p.is_file())
    # Prioritize tracks that have non-empty next actions and file paths
    fps: List[QueryFingerprint] = []
    baselines: Dict[str, List[str]] = {}
    for cp in crystals:
        track = cp.parent.name
        try:
            text = cp.read_text(encoding="utf-8", errors="replace")[:8000]
        except Exception:
            continue
        goal = ""
        m = re.search(r"### Immediate Next Action\s*\n(.+?)(?:\n###|\n##|\Z)", text, re.S)
        if m:
            goal = m.group(1).strip().replace("\n", " ")[:400]
        if not goal:
            continue
        files = list(dict.fromkeys(_PATH_RE.findall(text)))[:16]
        # Extract alphabetical Sibling Tracks listed in baseline crystal
        alpha: List[str] = []
        ms = re.search(r"### Sibling Tracks[^\n]*\n((?:- .+\n?)+)", text)
        if ms:
            alpha = re.findall(r"^- `([^`]+)`", ms.group(1), re.M)[:5]
        fps.append(QueryFingerprint(track_slug=track, goal_text=goal, active_files=files))
        baselines[track] = alpha
        if len(fps) >= limit:
            break
    return fps, baselines


def benchmark_waterfall_pools(
    session_db: str = DEFAULT_SESSION_DB,
    ide_chat_db: str = DEFAULT_IDE_CHAT_DB,
    waterfall_dir: str = DEFAULT_WATERFALL_DIR,
    limit: int = 20,
    quant: str = "int8",
) -> Dict[str, Any]:
    cache = QuantizedVectorCache(quant=quant)
    load_stats = cache.load(session_db, ide_chat_db)
    fps_all, baselines = extract_pool_fingerprints(waterfall_dir, limit=250)
    # Prioritize warm tracks that have cached centroids so warm p50/p95 & bge-small echoes are measured faithfully
    warm_fps = [fp for fp in fps_all if fp.track_slug in cache.track_centroids]
    cold_fps = [fp for fp in fps_all if fp.track_slug not in cache.track_centroids]
    fps = (warm_fps + cold_fps)[:limit]

    latencies: List[float] = []
    cold_latencies: List[float] = []
    tok_counts: List[int] = []
    wc_tok_counts: List[int] = []
    res_rels: List[float] = []
    alpha_rels: List[float] = []
    wildcards_sample: List[Dict[str, Any]] = []
    cooldown_map: Dict[str, float] = {}

    for fp in fps:
        fp.cooldown_map = dict(cooldown_map)
        pkt = cache.rank_resonant(fp)
        latencies.append(pkt.latency_ms)
        tok_counts.append(pkt.est_tokens)
        wc_tok_counts.append(pkt.wildcard_tokens)
        if pkt.wildcard is not None:
            cooldown_map[pkt.wildcard.item_id] = fp.now_ts
            if len(wildcards_sample) < 10:
                wildcards_sample.append({
                    "query_track": fp.track_slug,
                    "echo_track": pkt.wildcard.track,
                    "echo_id": pkt.wildcard.item_id[:8],
                    "age_days": round(pkt.wildcard.age_days, 1),
                    "cos": round(pkt.wildcard.cosine, 4),
                    "bisociation": round(pkt.wildcard.bisociation, 4),
                    "snippet": pkt.wildcard.snippet[:120],
                    "tokens": pkt.wildcard_tokens,
                })

        # Relevance score of resonant top-2 sibling tracks vs alphabetical baseline
        if pkt.sessions:
            res_rels.append(sum(s.score for s in pkt.sessions) / len(pkt.sessions))
        else:
            res_rels.append(0.0)

        a_tracks = baselines.get(fp.track_slug, [])
        if a_tracks:
            c = cache.track_centroids.get(fp.track_slug)
            cos_all = cache.cosine_all(c) if c is not None else None
            a_scores: List[float] = []
            f_scores = cache._file_idf_scores(fp.active_files)
            for at in a_tracks:
                idxs = cache.track_indices.get(at, [])
                if not idxs:
                    a_scores.append(0.0)
                    continue
                best = 0.0
                for i in idxs:
                    f_s = f_scores.get(i, 0.0)
                    c_s = max(0.0, float(cos_all[i])) if cos_all is not None else 0.0
                    age_d = max(0.0, (fp.now_ts - float(cache.updated_ts[i])) / 86400.0)
                    r_s = math.exp(-math.log(2.0) * age_d / 14.0)
                    best = max(best, 0.40 * f_s + 0.35 * c_s + 0.25 * r_s)
                a_scores.append(best)
            alpha_rels.append(sum(a_scores) / len(a_scores))
        else:
            alpha_rels.append(0.0)

        # Also measure cold-track fallback latency
        cold_fp = QueryFingerprint(track_slug="__cold_brand_new_track__", goal_text=fp.goal_text, active_files=fp.active_files)
        cold_pkt = cache.rank_resonant(cold_fp)
        cold_latencies.append(cold_pkt.latency_ms)

    latencies.sort()
    cold_latencies.sort()

    def pct(arr: List[float], p: float) -> float:
        if not arr:
            return 0.0
        idx = min(len(arr) - 1, int(math.ceil(p * len(arr))) - 1)
        return round(arr[max(0, idx)], 2)

    mean_res = sum(res_rels) / len(res_rels) if res_rels else 0.0
    mean_alpha = sum(alpha_rels) / len(alpha_rels) if alpha_rels else 0.0
    lift = (mean_res / mean_alpha) if mean_alpha > 1e-6 else float("inf")

    return {
        "load_stats": load_stats,
        "pools_evaluated": len(fps),
        "warm_p50_ms": pct(latencies, 0.50),
        "warm_p95_ms": pct(latencies, 0.95),
        "warm_max_ms": round(max(latencies), 2) if latencies else 0.0,
        "cold_p50_ms": pct(cold_latencies, 0.50),
        "cold_p95_ms": pct(cold_latencies, 0.95),
        "max_packet_tokens": max(tok_counts) if tok_counts else 0,
        "mean_packet_tokens": round(sum(tok_counts) / len(tok_counts), 1) if tok_counts else 0.0,
        "zone1_budget_compliance_pct": round(100.0 * sum(1 for t in tok_counts if t <= ZONE1_MAX_TOKENS) / max(len(tok_counts), 1), 1),
        "max_wildcard_tokens": max(wc_tok_counts) if wc_tok_counts else 0,
        "wildcard_budget_compliance_pct": round(100.0 * sum(1 for t in wc_tok_counts if t <= WILDCARD_MAX_TOKENS) / max(len(wc_tok_counts), 1), 1),
        "mean_resonant_relevance": round(mean_res, 4),
        "mean_alphabetical_relevance": round(mean_alpha, 4),
        "relevance_lift_x": round(lift, 2) if math.isfinite(lift) else None,
        "wildcard_echoes_sample": wildcards_sample,
    }


def main() -> None:
    res = benchmark_waterfall_pools()
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
