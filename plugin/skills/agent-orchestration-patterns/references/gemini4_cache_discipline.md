# Gemini 4 Implicit Prefix-Cache & Credit-Longevity Discipline

Empirical telemetry across **40 local Antigravity CLI sessions (`9,221` turns, `1.81B` input tokens)** + `@bebuu_ai` (`2,031` calls):
- Gemini 4 uses **implicit prefix caching** (no explicit TTL cache objects).
- **Per-Model Empirical Longevity (40 local sessions):**
  - **Gemini 4 Hydrogen (XHigh)**: **`94.7%` cache hit**, **`11.0k` uncached tokens/turn** — **3.15× better credit longevity** on mixed tool loops.
  - **Gemini 4 Argon (High)**: **`93.1%` overall**, holding **`97.7%` even across `30–60s` gaps**.
  - **Gemini 4 Neon (XHigh)**: **`86.8%` overall**, **`34.6k` uncached tokens/turn** (`94.9%` at `<15s` → `88.9%` at `30–60s` → `36.1%` at `>=180s`).
- **Inter-Turn Gap Cliff (all models, prior context `>=25k`):**
  - `<15s`: `95.6%` | `15–30s`: `94.8%` | `30–60s`: `85.2%` | `60–180s`: `83.5%` | `>=180s`: **`38.5%`** (`60.4%` miss rate).

## Practical Rules for Antigravity CLI (`agy 1.5.14+`)

1. **Match model profile to workload (`agy-mode`):**
   - `agy-mode longevity` (**Hydrogen XHigh**): long investigative sessions, multi-minute builds, or heavy R&D loops.
   - `agy-mode orchestrator` (**agy 1.5.14 Planner + Executor split**): frontier Planner paired with high-cache Executor (`/model` → `Orchestrator`).
   - `agy-mode deep` (**Argon High**): deep reasoning with 30–60s tool intervals.
   - `agy-mode turbo` (**Neon XHigh**): rapid `<15s` coding bursts.
2. **Batch independent tool calls & compress noisy shell outputs:**
   - Use `agy-fast` (`batch_search`, `apply_edits`, `read_slices`, `run_checks`) and let `PreToolUse` route noisy read-only shell commands through `wm-squeeze --safe` (`<8.2 KB` inline, zero `output.txt` spills).
3. **Never block foreground turns past `~10–15s` (Async `>3 min` TTL-Cliff Contract):**
   - Background heavy builds/benchmarks (`WaitMsBeforeAsync: 500–2000` + `NotificationTimeoutSeconds`) and wait via reactive wakeup or `schedule`.
   - `PreToolUse` (`check_async_3min_ttl_guard`) clamps `WaitMsBeforeAsync > 180000` → `2000` and gates synchronous `sleep > 180s` stalls so turns never expire the 5-min (`300s`) cache TTL.
4. **Keep prefixes immutable & offload giant logs locally (`$0` — Jan 12 `LazySweep` + `PORTAL KV`):**
   - **Zero eager intra-session compaction:** Jan 12 pricing adds a **`1.25×` cache-write surcharge** (`25×` write-to-read ratio) with a **5-min minimum TTL**. Never rewrite offset-0 `[EPOCH_SPINE]` or prior turns mid-session.
   - **PORTAL KV + `LazySweep`:** Compress raw stdout *before* append via `wm-squeeze --safe`; hold warm prefixes (`>=85%` hit, `<300s` idle) via `lazysweep_policy="hold"` in `longevity_hud.py` / `stop_telemetry.py` / `wm-waterfall sweep-idle` until `idle_s >= 300s` or context rollover.
   - Inject startup state once via `SessionStart` (`<1.8 KB`), never rewrite `GEMINI.md` mid-session, isolate screenshots at `>=150k` ctx, and digest >20 KB logs locally via `wm-local-digest` (`:18898`).

## Empirical Swarm Telemetry (14-Agent Audit, `478 turns | 8.83M uncached | 100.54M cached | 1.434M output`)

- **Cross-Model Flip Cliff (`Orchestrator` inside `/swarm`):** Flipping `Neon <-> Hydrogen` across `152k–327k` coordinator contexts produced **`0` cache hits on 7 turns** (`2.30M` uncached tokens = `26%` of total uncached burn). Pin `/swarm` coordinators to a single model (`agy-mode longevity`).
- **Script-First vs. Inline-JSON Workers (`~10×` savings):** Writing large structured outputs via Python scripts (`consolidator`: **9 turns, `0.17M` uncached, `58.9k` output**) vs. hand-emitting `55–80 KB` JSON inside `write_file` args (`46–50 turns`, `170–181k` output tokens) cuts output quota burn ~10×.
- **Fresh Per-Wave Verifiers:** Carrying one verifier across 3 waves bloated context to `66 turns / 320.6k` before hitting `429`. Kill and respawn verifiers per wave.
- **Wide-Span Reads & Un-Squeezed Heredocs (`v4.1` Fix):** `PreToolUse` v4.1 clamps explicit wide `read_file` spans (`>250L`, `150L` above `120k` ctx) and wraps multiline `python3 - <<'PY'` heredocs through `wm-squeeze --pipe`; inspect any session or swarm post-run with `agy-token-audit`.
