# WhiteMagic AGY Turbo+Fast Directives (v4.11.0)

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
- **Longevity & CPR:** Keep Turn-0 fixed (`wm-sim audit --scope-plugins`). Watch HUD Neon 100k/120k rollover & ping-pong (`>=2` flips). Non-Neon lanes hit a hard `105k` ceiling: hand off with `wm-fleet immortal` (retry offload at `>=2` failures) or `wm-waterfall pour` + `wm-sangha-dispatch self-rollover` before the 200k cliff. Flush `pending_crystals.jsonl` (`wm-handoff --flush-wm3`), publish `<=150`-tok CPRs (`wm-cpr-bridge`), or self-rollover via native `run_command` (`ANTIGRAVITY_LS_ADDRESS` set): `wm-sangha-dispatch self-rollover --source <cid8> --track <track> --workspace <cwd>` (fallback `wm-reset`).
- **Swarm, GAS & Neon Lock:** Boot `General -> Officer (Hydrogen XHigh) -> Soldiers (Hydrogen High) + Verifier (Hydrogen Low)` via `wm-swarm-boot` + `WM_SWARM_ALLOWED_PATHS` leases, `wm-handoff --swarm-map .` (<=600 tok), `workspace="share"` (no `fork` >=80k), `<=4 KB` board posts. Neon `invoke_subagent(inherit)` is locked—use `swarm(action="add", model="gemini-4-hydrogen-high")` or `wm-grok-fleet` (`hydrogen-builder`, `fresh-verifier`, `swarm-coordinator`).
- **4-Tier & Async Grok (Strict No-Claude Policy):** `tricameral_dispatch` ($0) -> `whitemagic-agy-kit_fast` / `Hydrogen (High)` -> async `wm-grok-fleet --preset patch --confined` (over sync `grok_dispatch` for heavy/multi worktrees) -> `Neon (High)` (`<80k` plan, `>100k` pin `/model`, `/btw`). At `>=105k` non-Neon context, or when a command has been retried `>=2` times, offload with `wm-fleet immortal` or `wm-grok-fleet --preset patch --confined`. **NEVER** use, spawn, or route to any Claude model under any circumstances.
- **Lakshmi & Spill Guard:** `vitals.json` clamps `>=200k` reads (`<=80L`), clamps `>=120k` or `<75s` TTL `run_command` (`WaitMsBeforeAsync=2000` at `>=100k`), guards `stressed`/`critical` bloat, and gates `>25 KB` `write_file` spills (`force_ask`).
- **CUA-First Browser:** Use `firecrawl_scrape`/`wm-page-to-spec` or `cua_dispatch` delta+batch `@e1` over `webview_browser` (fresh `<60k` subagent only); never solo `update_steps`—batch with work.

## 3. SIM Continuity & Safety
- Query `wm-sim query "<topic>" --include-failures` before harness/prompt/benchmark edits; log outcomes via `wm-sim log`.
- Check `session_continuity()`, checkpoint via `session_checkpoint`, confirm destructive edits, keep `file://` links.
