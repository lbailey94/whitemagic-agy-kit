---
name: agent-orchestration-patterns
description: >-
  Five research-backed multi-agent orchestration patterns for Antigravity CLI (`run_workflow` &
  subagents) plus Gemini 4 implicit prefix-cache discipline. Use when deciding whether a task
  benefits from a single thread vs parallel agents, running Builder+Verifier diffs, splitting work
  into clean non-overlapping lanes, running Best-of-N worktree optimization, convening a blind
  Council of Models, or dispatching specialized read-only reviewer teams.
---

# Research-Backed Agent Orchestration Patterns (`run_workflow`)

Empirical findings (Google Cloud / MIT / SWE benchmarks) show multi-agent orchestration beats a single
agent **only when matched to the task structure**: overlapping file edits drop success ~30%, and
sequential planning dependencies drop 39–70% under naive parallelism.

## Decision Matrix: Single Thread vs. Pattern

| Task Shape | Best Pattern | Script Template |
|---|---|---|
| Tightly coupled sequential edit or small bug fix | **Single thread** (do not fan out) | N/A |
| Non-trivial change needing unbiased diff audit | **1. Builder + Fresh Read-Only Verifier** | [builder_verifier.py](./scripts/builder_verifier.py) |
| Cleanly separable directories (`web/`, `api/`, `docs/`) | **2. Clean-Lane Split** (`workspace="share"`) | [lane_split.py](./scripts/lane_split.py) |
| Hard optimization / bug with automated test suite | **3. Best of N** (`workspace="branch"`) | [best_of_n.py](./scripts/best_of_n.py) |
| Architecture / UX / strategy with no automated test | **4. Blind Council of Models** | [council_of_models.py](./scripts/council_of_models.py) |
| Pre-merge / release audit across orthogonal risks | **5. Specialized Reviewer Team** (+35% bugs) | [reviewer_team.py](./scripts/reviewer_team.py) |

## Running a Template with `run_workflow`

Invoke `run_workflow` with `ScriptPath` pointing to one of the scripts in `./scripts/` and pass `Args`:
- `builder_verifier.py`: `{"task": "...", "diff_cmd": "git diff"}`
- `lane_split.py`: `{"lanes": [{"name": "api", "scope": "src/api/", "task": "..."}], "integration_cmd": "pytest"}`
- `best_of_n.py`: `{"task": "...", "eval_cmd": "cargo test --release", "n": 3}`
- `council_of_models.py`: `{"prompt": "...", "criteria": ["correctness", "simplicity", "sovereignty"]}`
- `reviewer_team.py`: `{"target": "git diff HEAD~1", "roles": ["security", "edge_cases", "performance", "simplicity"]}`

## Gemini 4 Prefix-Cache & Orchestrator Discipline (v4.5.0)

1. **`<80k` Plan / `>100k` Pin (`Orchestrator -> Hydrogen`):** Use `/model` or `agy-mode orchestrator` for bounded planning below `80k` context; switch/pin directly to a single model (`gemini-4-hydrogen-high` or `/compact` -> `wm-reset`) once context crosses `100k` or after `>=2` ping-pong flips.
2. **Use `/btw` for Side-Channel Checks:** Ask clarification or status questions with `/btw` so ephemeral asides never mutate or bust the main prefix cache.
3. **Shared Codemap & Pointer Receipts (`<=150` tok):** Generate one shared codebase map with `wm-handoff --swarm-map .` (`<=600` tok), assign workers `workspace="share"` + explicit `model: "gemini-4-hydrogen-high"` (never `fork` at `>=80k`), and post `<=150`-token CPR pointers on the board instead of inline logs (`>4 KB`).
4. **Native Plugin Agents (`plugin/agents/`):** Dispatch `hydrogen-builder` for cache-pinned coding, `fresh-verifier` for unbiased read-only diff/test checks (`<60k` ctx, never forked), and `swarm-coordinator` for multi-worker swarm orchestration.
5. **Inter-Turn Gaps:** Implicit caching drops sharply past `30s` idle gaps on Neon/Carbon; batch independent reads/commands in parallel and run `>10s` commands asynchronously. See [references/gemini4_cache_discipline.md](./references/gemini4_cache_discipline.md).

## GAS-v2 Orchestration Protocol (Edict · Merit · Lakshmi · Beacons)

Grounded in our Nov 2026 transcript forensics (stopping Neon `>80k` execution, 300k model ping-pong, and overlapping-scope regressions), `wm-fleet` enforces four machine-checked contracts:

1. **Edict-First Handoffs (`wm-fleet edict` / `--edict`):** Declare `{edict_id, goal, repo, verify_cmd, max_uncached_tok, max_ctx_tok, allow_neon_above_80k: false, lanes: [...]}` in YAML/JSON (see [examples/edict.example.yaml](./examples/edict.example.yaml)). `wm-fleet` validates **disjoint `scope_paths`** fail-closed before spawning any lane.
2. **Qin 20-Rank Empirical Merit Routing (`wm-fleet merit` & `wm-fleet route`):** Computes `merit = pass_rate * (1 / (1 + avg_uncached_k / 100))` from `sim_ledger.jsonl`, `agy_telemetry.jsonl`, and `fleet_beacons.jsonl`, with cold-start priors `tricameral $0 > local $0 > grok-4.7 > hydrogen-high > neon <80k`.
3. **Lakshmi Interoception (`vitals.json`) & No-Flip-Above-80k:** Reads `~/.cache/wm-handoff/vitals.json`. If parent regime is `critical` (`>=200k`), `wm-fleet` **refuses** Neon spawns (exit 3 / auto-downgrade to `tier2-hydrogen`). Past `80k` ctx, paid LLM lanes pin to the active model tier to stop mid-session model ping-pong.
4. **GAS-v2 Beacon Bus (`gas-beacon/1.0`):** Every lane transition (`RUNNING` -> `PASS|FAIL|BLOCKED`) appends a compact JSONL event to `~/.local/share/whitemagic/fleet_beacons.jsonl`. Inspect with zero LLM tokens via `wm-fleet beacons --tail 20`.
5. **Reusable GAS-v2 Battle Drills ([scripts/gas_battle_drills.py](./scripts/gas_battle_drills.py)):** Generates/runs `builder_verifier`, `clean_lanes`, and `grok_sweep` drills from an `edict.yaml` with `wm-fleet merit` routing, `<=150`-token CPR pointer returns, and automatic **fresh `<60k` fixer retry** on red `verify_cmd`:
   - `python3 plugin/skills/agent-orchestration-patterns/scripts/gas_battle_drills.py --drill clean_lanes --edict plugin/skills/agent-orchestration-patterns/examples/edict.example.yaml --dry-run`

## v4.11.0 GAS `/swarm` Hierarchy & `wm-swarm-boot`

To prevent Neon cost blowups (`invoke_subagent(inherit)` silently inheriting `gemini-4-neon-high` at ~3.1x burn) and overlapping edits across parallel workers, v4.11.0 separates planning from execution via a four-tier GAS `/swarm` chain:

1. **Command Chain:** **General** (`<45k` Neon, plans & boots) -> **Officer** (`gemini-4-hydrogen-xhigh`, `<80k`, holds shared codemap & coordinates) -> **Soldiers** (`gemini-4-hydrogen-high`, `workspace="share"`, disjoint `WM_SWARM_ALLOWED_PATHS` write leases) -> **Verifier** (`gemini-4-hydrogen-low`, read-only fresh diff & test check).
2. **`swarm` Explicit-Model Rule:** Always pass an explicit `model` on every `swarm(action="add", ...)` call (e.g., `gemini-4-hydrogen-xhigh` for Officer, `gemini-4-hydrogen-high` for Soldiers, `gemini-4-hydrogen-low` for Verifier). Never omit `model` when the coordinator is on Neon (`pre_tool_guard.py` forces confirmation because omitting `model` inherits Neon), and never call `invoke_subagent(..., Model="inherit")` from Neon (`hydrogen-builder` / `swarm-coordinator` are blocked; `research` / `fresh-verifier` rewrite to `flash`). For heavy multi-file worktrees, prefer backgrounded `wm-grok-fleet --preset patch --confined` over synchronous `grok_dispatch`.
3. **Fail-Closed Boot (`bin/wm-swarm-boot`):** Run `bin/wm-swarm-boot` against a YAML/JSON hierarchy edict such as [examples/edict_gas_hierarchy.yaml](./examples/edict_gas_hierarchy.yaml) before spawning workers. It validates disjoint `scope_paths` (exit `2` on shared or nested prefixes), generates `swarm_map.md` and an `<=600`-token `officer_brief.md` with per-lane `WM_SWARM_ALLOWED_PATHS` leases, and optionally emits a `--write-swarm-plan` JSON:
   - `bin/wm-swarm-boot --edict plugin/skills/agent-orchestration-patterns/examples/edict_gas_hierarchy.yaml --repo . --out-dir /tmp/swarm-boot --write-swarm-plan /tmp/swarm-boot/plan.json --json`
4. **CPR Receipts & Guardrails:** Workers return only `<=150`-token CPR pointer receipts (files, symbols, verify exit, byte/pass counts) on the board (`<=4 KB`), while `pre_tool_guard.py` enforces `WM_SWARM_ALLOWED_PATHS` write leases, `>25 KB` `write_file` spill prompts, and `<75s` Lakshmi TTL `WaitMsBeforeAsync` clamping at `>=100k` context.
