# Phase 4 R&D: File-Link Graph, $0 Hybrid Reranker & MCP Server Benchmark

## 1. Live Corpus & Infrastructure
- **Database**: `/home/lucas/.local/share/whitemagic/session_restore.db` (`3,033` sessions, `112,192` turns, SQLite WAL + FTS5)
- **Local Embedder**: `wm-embed-server.service` at `http://127.0.0.1:18899/v1/embeddings` (`bge-small-en-v1.5-q8_0.gguf`, 384-dim, `$0` local CPU)
- **CLI / Library**: [wm_session_restore_rd.py](file:///home/lucas/Desktop/front%20burner/repos/whitemagic-agy-kit/bin/wm_session_restore_rd.py) (`~/.local/bin/wm-session-restore-rd`)
- **MCP Server**: [wm-session-restore-mcp](file:///home/lucas/Desktop/front%20burner/repos/whitemagic-agy-kit/bin/wm-session-restore-mcp) (`~/.local/bin/wm-session-restore-mcp`)

## 2. Sync Performance (Live 3,033-Session Corpus)
| Operation | Count / Scope | Elapsed Time | Cost |
|---|---|---|---|
| `graph-sync` | `30,334` edges, `9,740` distinct paths, `1,762` sessions | `9.68 s` (`9,683.57 ms`) | `$0` |
| `embed-sync` (initial, batch=32) | `3,033 / 3,033` session cards (`<=1200` chars, 384-dim float32) | `402.18 s` (`402,181.85 ms`) | `$0` |
| `file-sessions wm_system0.py` | `3` matching sessions | `329.13 ms` | `$0` |
| `related 49ff349c` (IDF-weighted) | `3` related sessions (`idf_score=63.48`, 9 shared files) | `13.58 ms` | `$0` |

## 3. Retrieval Latency & Recall Comparison (12 Queries: 6 Semantic + 6 Exact)
- **Pure BM25 (`core.search_sessions`)**: `p50 = 21.53 ms`, `p99 = 90.09 ms` (0 results on 3/12 queries)
- **Hybrid RRF (`rd.hybrid_search`, `bm25_k=40`, `alpha=0.5`)**: `p50 = 170.17 ms`, `p99 = 260.61 ms` (5/5 results on 12/12 queries; graceful automatic fallback to BM25 when embedder is unreachable)

| Type | Query | BM25 ms (hits) | BM25 Top Result | Hybrid ms (hits) | Hybrid Top Result (cosine_sim) |
|---|---|---|---|---|---|
| semantic | `daily cron dropping resumed conversation history` | 14.01 (0) | *none* | 155.38 (5) | `[agy:t4800-s] Resuming Previous Chat Sessions` (`0.7801`) |
| semantic | `pre-prune zstd archive` | 71.63 (0) | *none* | 131.64 (5) | `[codex:t4800-s] ... clean up space without loss` (`0.7272`) |
| semantic | `local embedding model reranking` | 77.55 (5) | `Codex session 01a16ee3...` | 169.24 (5) | `[devin:t4800-s] Review WhiteMagic Research Conversations...` (`0.6182`) |
| semantic | `agent handoff memory continuity` | 53.86 (5) | `T3: W3C UC-10 Unresolvable Digest Reply` | 247.58 (5) | `[devin:t4800-s] Continue from Handoff: Review Authd Drift...` (`0.6867`) |
| semantic | `preventing accidental file deletion` | 21.16 (2) | `[codex:t4800-s] # Files pasted by the user...` | 171.11 (5) | `[codex:t4800-s] # Files pasted by the user...` (`0.6307`) |
| semantic | `compact context window rollover` | 14.02 (5) | `whitemagic.dev Wave 3...` | 127.66 (5) | `rollover_27dc1e56 (Pool #1)` (`0.7170`) |
| exact | `PS-B` | 6.73 (3) | `Neon High: Sci-Fi Dossier Review...` | 163.08 (5) | `PS-B Follow-Up (Neon High): Sovereign Robotics R&D...` (`0.6828`) |
| exact | `Wedge A` | 19.09 (5) | `Wave v2.4 Branch A (P0): Wedge A...` | 192.40 (5) | `Wave v2.4 Branch A (P0): Wedge A...` (`0.6828`) |
| exact | `Landlock` | 13.54 (5) | `wave_dec15_lane4_system0_landlock (Pool #1)` | 141.69 (5) | `wave_dec15_lane4_system0_landlock (Pool #1)` (`0.7040`) |
| exact | `Sangha Whiteboard` | 21.91 (5) | `Valkyrie Projects Status Review` | 254.56 (5) | `Sangha Board Notifications Exploration` (`0.7049`) |
| exact | `wm-agy-vault` | 90.09 (0) | *none* | 180.95 (5) | `C2: whitemagic-agy-kit (+A1 bf49f59)...` (`0.7760`) |
| exact | `tricameral` | 43.59 (5) | `Lane 2: Adaptive Router v1 + Ambient Tricameral...` | 260.61 (5) | `Lane 2: Adaptive Router v1 + Ambient Tricameral...` (`n/a`) |

## 4. Opt-In MCP Server Configuration (`mcp_config.json` Snippet)
Do **not** auto-enable; add the following under `mcpServers` in `~/.gemini/antigravity/mcp_config.json` to opt in:

```json
{
  "mcpServers": {
    "wm-session-restore": {
      "command": "/home/lucas/.local/bin/wm-session-restore-mcp",
      "args": [],
      "env": {
        "WM_SESSION_RESTORE_DB": "/home/lucas/.local/share/whitemagic/session_restore.db",
        "WM_EMBEDDER_ENDPOINT": "http://127.0.0.1:18899/v1/embeddings"
      }
    }
  }
}
```

Exposed tools (all bounded `<= 8 KB`):
- `session_restore_search` (FTS5 BM25)
- `session_restore_hybrid_search` (BM25 + `bge-small` RRF)
- `session_restore_show` (session details, IDs, vault/brain status)
- `session_restore_file_graph` (`file_sessions` or IDF-weighted `related`)

## 5. Verification
- `pytest -v tests/test_wm_session_restore_rd.py`: **3 passed in 1.63s** (file-link graph + IDF related query, hybrid RRF + mocked embedder + BM25 fallback, full JSON-RPC 2.0 stdio MCP roundtrip).
