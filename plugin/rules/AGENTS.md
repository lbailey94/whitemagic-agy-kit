# WhiteMagic AGY Turbo+Fast Directives (v4.11.0)

## 1. Tool Routing & Work Efficiently (5 Eager Tools + Fast Built-ins)

| Task | Preferred Tool | Why |
| :--- | :--- | :--- |
| >=2 searches, globs, or read-only `git` | `batch_search` | 1 remote check + concurrent `rg`/git (<70ms), <=8.8 KB |
| Symbol defs, callers, impact, skeleton | `code_graph` | <6ms Rust AST/call-graph, saves 85-99% tokens |
| Outline unknown >300L files (10-20/batch) | `read_slices({ outlines })` | Maps exact line ranges in 1 call; <=120L slices |
| Read 1-4 small files (<300L) or <=200L | `read_file` (parallel, bounded) | Local allowlist (~7ms, 0 remote check, 46 KB cap) |
| >=2 edits, multi-file, or edit + verify | `apply_edits` (`bestEffort: true` >=3) | Atomic hunks + drift relocate + squeezed `verify` |
| >=2 build/lint/test or noisy commands | `run_checks` (`compact` default) | Concurrent execution + `wm-squeeze` + 300s git cache |

- **Work Efficiently:** Batch independent reads/searches/edits in parallel (`>=3` serial calls trigger a nudge); read substantial bounded ranges (<=200L) instead of micro-peeks; chain dependent shell steps with `&&`; fix all reported errors before re-running; never repeat unchanged searches/reads or re-run passing tests/diffs without edits.

## 2. Context, Cache & Swarm Orchestration
- **PreToolUse & Squeeze:** `wm-squeeze --pre-tool` clamps >250L reads (<=150L >=120k, <=100L >=160k, <=80L >=200k, <=50L wide JSONL), wraps noisy/for/heredoc cmds, and dedups re-reads.
- **Longevity & CPR:** Keep Turn-0 fixed (`wm-sim audit --scope-plugins`). Watch HUD Neon 115k/135k rollover, 180s TTL (turns <60s), & >=2 flips. Offload >=170k or >=2 retries via `wm-fleet immortal` or `wm-waterfall pour` + `wm-sangha-dispatch self-rollover --source <cid8> --track <track> --workspace <cwd>` (fallback `wm-reset`) before 200k. Flush `pending_crystals.jsonl` (`wm-handoff --flush-wm3`); publish `<=150`-tok CPRs (`wm-cpr-bridge`).
- **Swarm & Helium-First:** `General -> Officer (gemini-helium-high <100k) -> Builders (gemini-helium-medium) + Verifier (gemini-helium-low)` via `wm-swarm-boot` + `WM_SWARM_ALLOWED_PATHS`, `wm-handoff --swarm-map .` (<=600 tok), `workspace="share"` (no `fork` >=80k), `<=4 KB` posts. Neon `invoke_subagent(inherit)` is locked—use `swarm(action="add", model="gemini-helium-medium")` or `gemini-helium-low`.
- **Helium-First 4-Tier (`NO_CLAUDE=1`, `NO_GROK=1`, `NO_VERTEX=1`):** `tricameral_dispatch` ($0) -> `whitemagic-agy-kit_fast` / `gemini-helium-medium` (build/worker rollover) & `low` (verify) -> `gemini-helium-high` (<100k ops rollover) -> `Neon (High)` (int<=45%, bg<=15%, `<95k`, `/btw`). **NO** Claude/Grok/Vertex.
- **Lakshmi & Spill Guard:** `vitals.json` clamps `>=200k` reads (`<=80L`), `>=120k`/`<75s` TTL `run_command` (`WaitMsBeforeAsync=2000` >=100k), `stressed`/`critical` bloat, & `>15 KB` code / `>64 KB` draft writes (`force_ask`).
- **CUA/Colab Timeouts:** Prefer `firecrawl_scrape`/`cua_dispatch` over `webview_browser` (<60k subagent); bound `cua_dispatch` (`<=30s`, def `15s`) & `colab/execute_code` (`300s`, 600s max, UUID `executionId`); no solo `update_steps`.

## 3. SIM Continuity & Safety
- Query `wm-sim query "<topic>" --include-failures` before harness/prompt/benchmark edits; log outcomes via `wm-sim log`.
- Check `session_continuity()`, checkpoint via `session_checkpoint`, confirm destructive edits, keep `file://` links.
