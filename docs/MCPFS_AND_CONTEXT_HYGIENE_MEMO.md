# `openai/mcpfs` & Adaptive Context Hygiene Memo

**Date:** 2026-12-08  
**Scope:** Architectural evaluation of `openai/mcpfs` (Rust FUSE virtual filesystem for MCP) and adaptive context hygiene alignment (NVIDIA NOOA Context API & Microsoft FreeHand) against `whitemagic-agy-kit` v4.7+.

---

## 1. `openai/mcpfs` vs. `whitemagic-agy-kit` Lazy-Schema + 5-Tool Eager MCP

### Architectural Comparison

| Dimension | `openai/mcpfs` (Rust FUSE VFS) | `whitemagic-agy-kit` (Lazy Disk Schemas + 5-Tool Eager MCP) |
| :--- | :--- | :--- |
| **Discovery mechanism** | Mounts MCP tool schemas & resources as a POSIX FUSE virtual filesystem; agents read files via `cat`/`ls`/`rg`. | Materializes per-tool schemas on disk under `~/.gemini/antigravity/mcp/<server>/<tool>.json` (e.g. `whitemagic/*.json`, `whitemagic-agy-kit_fast/*.json`), paired with 5 consolidated eager verbs (`batch_search`, `apply_edits`, `read_slices`, `run_checks`, `code_graph`). |
| **Turn-0 context tax** | Near-zero for unmounted/lazy schemas; shifts discovery into filesystem read turns. | Tight Turn-0 surface via 5 consolidated eager verbs + `wm-sim audit --scope-plugins` (`.agents/plugins.json`) + `PreToolUse` MCP auto-budgeting. |
| **Runtime & OS deps** | Requires kernel FUSE (`/dev/fuse` + `libfuse3` on Linux; macFUSE/FUSE-T kext/system extension on macOS), mount daemon lifecycle, and stale-mount cleanup. | **0 kernel/FUSE dependencies**; pure JSON files + stdio Node/Rust MCP (`0 ms` mount setup, works identically on Linux, macOS, CI, and `bwrap` sandboxes). |
| **Latency per lookup** | FUSE kernel/userspace context switches per `stat`/`open`/`read`. | `~0 ms` direct local JSON file read or immediate eager schema availability with zero extra discovery hop for the 5 core verbs. |

### Decision: Skip Invasive FUSE Mounts Now

We intentionally **skip adding an invasive FUSE kernel/mount dependency** right now because:

1. **We already have lazy-schema-on-disk + 5-tool consolidation at ~0 ms / 0 deps.** Antigravity already writes individual tool schemas to `~/.gemini/antigravity/mcp/*.json`, and `whitemagic-agy-kit_fast` collapses high-frequency codebase operations into 5 eager tools (`batch_search`, `apply_edits`, `read_slices`, `run_checks`, `code_graph`) rather than 30+ granular tools.
2. **Cross-platform & sandbox friction:** macOS Apple Silicon requires third-party FUSE extensions, and confined `bwrap` / container workers frequently restrict `/dev/fuse` or `CAP_SYS_ADMIN`, breaking `install.sh`'s zero-dependency standalone guarantee.
3. **Hidden multi-turn discovery tax:** Offloading core editing/search tools behind filesystem schema discovery adds extra turns when an agent has to `ls`/`read_file` a schema before invoking a routine search or edit.

### Objective Trigger Criteria for Revisiting `mcpfs` (FUSE) Later

Revisit a FUSE-backed MCP projection only if **at least two** of these measurable thresholds occur in live telemetry (`agy-token-audit`):

1. **Dynamic resource/blob dominance:** Agents regularly inspect large, dynamic MCP resource trees (live DB tables, multi-MB logs, remote object stores) where POSIX `rg`/`head`/`tail` over mounted MCP resources cuts `>30%` of tool-call turns in controlled A/B runs.
2. **High-server schema bloat:** Lazy-loaded schema lookup across `>=50` dynamically changing MCP servers causes `>50 ms` p95 lookup latency or `>5,000` wasted discovery tokens/session.
3. **Portable unprivileged mount support:** Both Linux and macOS targets (including `bwrap` sandboxes) support clean, rootless, zero-hang mount/unmount lifecycle without manual kernel extension prompts.

---

## 2. Adaptive Context Hygiene: NOOA & FreeHand Alignment with Lakshmi + Crystal Waterfall

Both **NVIDIA NOOA Context API** (model-curated hierarchical span folding) and **Microsoft FreeHand** (lightweight, task-boundary-aware context hygiene) converge on a core principle: **guide compaction smoothly around natural reasoning boundaries rather than fighting mid-reasoning turns prematurely.**

### Clean Mapping onto Existing `whitemagic-agy-kit` Primitives

| External Principle | `whitemagic-agy-kit` Primitive | How It Works Without Fighting Mid-Turn Reasoning |
| :--- | :--- | :--- |
| **Lakshmi Homeostatic Telemetry** | `lakshmi-vitals/1.0` (`vitals.json` & `vitals_<conv>.json` in `stop_telemetry.py` / `longevity_hud.py`) | Continuously tracks `ctx_tok`, `warn_tok` (`100k` Neon / `120k` Hydrogen), `cliff_tok` (`120k` Neon / `200k` Hydrogen), `cache_hit_pct`, `ttl_remaining_sec`, `model_flips`, and `valve_stage`. |
| **FreeHand Non-Intrusive Guidance** | `pre_tool_guard.py` + `longevity_hud.py` soft thresholds | Above `warn_tok`, hooks clamp *new* oversized reads (`<=150L` at `>=120k`, `<=100L` at `>=160k`) and surface crisp HUD advisories **without** rewriting prior history or halting active tool chains (preserving KV prefix cache per *The Physical Cost of Context*). |
| **NOOA Span Folding** | `wm-waterfall fold-span` + `--prune-unused` (`bin/wm-waterfall`, Waterfall v3) | Replaces verbose intermediate diagnostic tails with model-curated chain indices while preserving immutable `[EPOCH_SPINE]` pins and active invariants. |
| **Quiescent Boundary Compaction** | `evaluate_lakshmi_valve()` (`stop_telemetry.py`) | Three-stage Quiescent Auto-Waterfall Valve (`amber_shadow` -> `orange_rollover`) explicitly blocks rollover (`orange_blocked`) when `fullyIdle is False`, `terminationReason` indicates active tool calls, `active_tasks > 0`, `git_index_lock` is held, or a Neon operator question is pending—acting strictly at clean stop/quiescent boundaries (`WM_AUTO_WATERFALL=0` override). |

### Design Guardrail Going Forward

- **Never compact or mutate history mid-turn:** Preserve birth-time compression (`wm-squeeze`, `read_slices`, `code_graph`) so prompt prefixes stay cache-hit-clean until a natural boundary.
- **Keep hooks advisory during active reasoning, decisive at stop boundaries:** Emit compact `vitals.json` signals and pre-stage shadow crystals (`amber_shadow`) while work is in flight; trigger `/compact` or `wm-waterfall` rollover (`orange_rollover`) only once the turn reaches a quiescent boundary.
