# WhiteMagic AGY Turbo+Fast Directives (v4.7.0)

## 1. Tool Routing & Latency Hygiene (5 Eager Tools + Fast Built-ins)

| Task | Preferred Tool | Why |
| :--- | :--- | :--- |
| >=2 searches, globs, or read-only `git` | `batch_search` | 1 remote check + concurrent `rg`/git (<70ms), <=8.8 KB |
| Symbol defs, callers, impact, skeleton | `code_graph` | <6ms Rust AST/call-graph, saves 85-99% tokens |
| Outline unknown >300L files (10-20/batch) | `read_slices({ outlines })` | Maps exact line ranges in 1 call; <=120L slices |
| Read 1-4 small files (<300L) or <=200L | `read_file` (parallel, bounded) | Local allowlist (~7ms, 0 remote check, 46 KB cap) |
| >=2 edits, multi-file, or edit + verify | `apply_edits` (`bestEffort: true` >=3) | Atomic hunks + drift relocate + squeezed `verify` |
| >=2 build/lint/test or noisy commands | `run_checks` (`compact` default) | Concurrent execution + `wm-squeeze` + 300s git cache |

## 2. Context, Cache & Swarm Orchestration
- **PreToolUse & Squeeze:** `wm-squeeze --pre-tool` clamps >250L reads (<=150L >=120k, <=100L >=160k, <=80L >=200k, <=50L wide JSONL), wraps noisy/for/heredoc cmds, and dedups re-reads.
- **Longevity & CPR:** Keep Turn-0 fixed (`wm-sim audit --scope-plugins`). Watch HUD Neon 100k/120k rollover & ping-pong (`>=2` flips); flush `pending_crystals.jsonl` (`wm-handoff --flush-wm3`), publish `<=150`-tok CPRs (`wm-cpr-bridge`), reset via `wm-reset`.
- **Swarm & Agents:** Use `wm-handoff --swarm-map .` (<=600 tok); dispatch `hydrogen-builder`, `fresh-verifier` (<60k), `swarm-coordinator` (<80k) with `model="gemini-4-hydrogen-high"` + `workspace="share"` (no `fork` >=80k); board posts <=4 KB.
- **4-Tier Pyramid:** `tricameral_dispatch` ($0 local) -> `whitemagic-agy-kit_fast` / `Hydrogen` -> `grok_dispatch` -> `Neon` (plan `<80k`, pin `>100k` via `/model`, `/btw`).
- **Lakshmi Interoception:** `vitals.json` / regime reflexes clamp `>=200k` reads (`<=80L`), clamp `>=120k` long-wait `run_command` (`WaitMsBeforeAsync=2000`), and guard `stressed`/`critical` bloat.
- **CUA-First Browser:** Use `firecrawl_scrape`/`wm-page-to-spec` or `cua_dispatch` delta+batch `@e1` over `webview_browser` (fresh `<60k` subagent only); never solo `update_steps`—batch with work.

## 3. SIM Continuity & Safety
- Query `wm-sim query "<topic>" --include-failures` before harness/prompt/benchmark edits; log outcomes via `wm-sim log`.
- Check `session_continuity()`, checkpoint via `session_checkpoint`, confirm destructive edits, keep `file://` links.
