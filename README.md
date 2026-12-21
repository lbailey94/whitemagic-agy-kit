# WhiteMagic AGY Turbo Kit (`whitemagic-agy-kit` v4.7.0 — Live Context Cockpit, Neon Rollover & Lock-Free IDE Crystal Spool)

Cross-platform (**macOS Apple Silicon/Intel + Linux**) Antigravity App 2.0, Antigravity IDE, and CLI (`agy 1.5.14+`), Codex, and Cursor optimization suite fusing `whitemagic-agy-kit` and `INK-Q/agy-fast` (MIT) into a single unified plugin — **works standalone with zero external dependencies** (plus optional WhiteMagic Gen3 & Tricameral integrations):
- **Ultra-Efficiency Cockpit, Turn-0 Trim & Lock-Free IDE Crystal Spool (`v4.7.0`):** Upgrades `wm-sidecar` Aux-Pane (`GET /api/live` + 2s poll) into a Cursor-style live context progress meter (`green <90k`, `amber 90–120k`, `red >=120k` / `200k` cliff), live Neon KV TTL warmth countdown (`0–30s` warm / `30–60s` cooling / `60s+` cold), real-time 5-bucket uncached burn decomposition (`Flips`, `TTL Expiries`, `Warm Work`, `Partial/Compactions`, `Turn-0`), active swarm worker token table, and one-click loopback POST actions (**Crystallize & Copy `<=150`-tok Handoff**, **Copy `/compact`**, **Audit Turn-0 Bloat**, **Flush Spool**, and zero-LLM-token read-only **WhiteMagic Memory Recall**); adds `agy-token-audit --breakdown [--session ID] [--json]`; enforces lean Turn-0 eager MCP defaults (`session_checkpoint`, `firecrawl_scrape`, `research_hunt`, `research_daydream` lazy) + Neon `100k` warn / `120k` rollover across `wm-squeeze --hud`, `longevity_hud.py`, `stop_telemetry.py`, and `statusline.py`; and adds lock-free `pending_crystals.jsonl` + single-writer-safe `wm-handoff --flush-wm3`.
- **Multi-Host Codex/Cursor, Grimoire v2 & Mandala CPR (`v4.6.0`):** Multi-host `--hosts agy,codex,cursor` installer, per-host `grimoire_profile.json` adaptive clamping, `--mandala-exec` / `--mandala-guard` signed `mandala-cpr-pointer/0.5` bus, and Declarative WebMCP controls.
- **Resident Sidecar UI, Sangha CPR Bridge & Turn-0 Plugin Scoping (`v4.5.1`):** Stdlib-only loopback auxiliary-pane sidecar (`plugin/sidecars/wm-sidecar/`, `22.3 MB` RSS, `1.24 ms /healthz`) showing live cache-hit/model-flip telemetry, ready handoff crystals, and CPR receipts; unified `wm-cpr-bridge` (`verify`, `pointer`, `publish`, `tail`) compressing `wm-receipt/1.2` dispatches to **`292 B` (~`73` tok, `-83.8%`)** with `sha256`/HMAC tamper rejection (`rc=2`), `wm-handoff --publish-sangha`, and fail-open local/sidecar fallback; plus `wm-sim audit --scope-plugins` saving **`~1,004` Turn-0 tokens** per systems/CLI repo via `.agents/plugins.json`.
- **Rust `PreToolUse`, Auto-Crystal & Swarm Guards (`v4.5.0`):** Compiled zero-dep Rust `wm-squeeze --pre-tool` hot path (**`2.3–2.5 ms`** median, **`39.5–43.7×`** faster than Python with `100%` parity); `>=160k` ctx `<=100L` `read_file` clamp; `/swarm` & `invoke_subagent` cost guards (`fork` block at `>=80k`, omitted-model Neon guard, `>6 KB` brief / `>4 KB` board bloat guard, `research` inherit-on-Neon guard); safe `python3 tests/test_*.py` / `bench_*.py` & read-only `for` loop squeezing; `Orchestrator Ping-Pong Alert` (`>=2` flips) + safe `fullyIdle` `Stop` auto-crystal (`wm-handoff --emit-receipt` canonical `wm-receipt/1.2` + optional HMAC-SHA256) + `wm-reset` fresh session launcher; `wm-handoff --swarm-map` (`<=600` tok shared codemap); **3 native plugin agents** (`hydrogen-builder`, `fresh-verifier`, `swarm-coordinator`); and `agy-token-audit` orchestration cadence / cross-session dup-read telemetry.
- **Self-Healing & Sub-3ms Rust `--post-tool` (`v4.4.2`):** Automatic `PreToolUse` recovery of inverted/line-count `read_file` ranges (`10/10` historical failures self-healed) and `[Path Hint]` sibling/parent suggestions on missing files; compiled zero-dep Rust `wm-squeeze --post-tool` (`2.6 ms` median, `22.8×` faster than Python); lazy-import `pre_tool_guard.py` fallback (`-22.9%` `read_file` latency); windowed legacy-filtered `wm-dream` (`stops` vs `spills`); word-boundary-safe `session_start_brief.py`; and quoted-`cd`-with-spaces heredoc, backslash-newline continuation, and read-only `xargs` spill capture (`1,286` squeezed across `3,140` replayed cmds, `+169.0%` vs `v4.3.0`).
- **Compound Spill Shield & Rust HUD (`v4.4.1`):** Compound/multiline read-only bash, uncapped pipeline, and complex heredoc (`cd ... && python3 - <<'PY'`) `wm-squeeze --pipe` wrapping (zero false `SIGPIPE` via `(set +o pipefail ...)`), compiled zero-dep Rust `wm-squeeze --hud` `PostInvocation` hook with idle-gap attribution, JSON-encoded `transcript.jsonl` arg unwrapping across companion CLIs, and disabled-plugin rule filtering in `wm-sim audit`.
- **App/IDE Parity & Longevity Shield (`v4.4.0`):** Quote-aware `PreToolUse` `wm-squeeze` (`+38.6%` more commands squeezed across `3,497` real commands, eliminating quoted `rg`/`find` bypasses), standalone `python3 -c` `wm-squeeze --pipe` wrapping, wide-line JSON/JSONL `<=50L` `read_file` clamping, Firecrawl/Research Engine MCP auto-budgeting, zero-token `PostInvocation` App/IDE Longevity HUD (`0` model tokens), multi-surface (`app`+`ide`+`cli`) companion CLIs, hardened Node/MCP wiring, deduplicated `AGENTS.md` (`-37.0%` vs `v4.3.0`), and [`benchmarks/RESULTS_2026-11-25_v44.md`](./benchmarks/RESULTS_2026-11-25_v44.md).
- **Token-Burn Shield (`v4.1.0`):** Forensic `agy-token-audit` CLI (`--recent`, `--conv`, `--swarm`, `--report-md`), wide-span & burst `read_file` auto-clamping (`>250L` / `150L` above `120k` ctx / `120L` burst), multiline inline `python3 - <<'PY'` heredoc `wm-squeeze --pipe` auto-wrapping, portable `[Env-Write Guard]` (`force_ask` on `.env*` secrets, fixing AGY sandbox relative deny-rule errors), and automatic user/plugin skill deduplication.
- **5-Tool Eager Stdio MCP (`whitemagic-agy-kit_fast`):** `batch_search` (auto-collapses lockfile diffs), `apply_edits` (safe unique line-drift auto-relocate + trailing-whitespace unique fallback + `wm-squeeze` inline `verify`), `read_slices`, `run_checks` (CoACT `wm-squeeze` compression + 300s git-aware cache in `compact` mode), and `code_graph` (`wm-codegraph` AST/call-graph).
- **Unified Zero-Jitter `SessionStart` (`session_start_brief.py`):** Single `<2.6 KB` Turn-0 digest combining cached preflight brief + SIM ledger + Dream digest + compact workspace snapshot (suppressing `$HOME` noise).
- **Deterministic `PreToolUse` Guards, `wm-squeeze v3`, `wm-handoff` + `wm-reset` + `wm-cpr-bridge`, `Tricameral CyberBrain`, & SIM Memory.**

Built from empirical offline forensics across `50` real sessions (`12,740` turns, `2.27B` input tokens), controlled 4-level live `agy -p` A/B benchmarks ([`benchmarks/RESULTS_2026-11-21.md`](./benchmarks/RESULTS_2026-11-21.md)), and live 19-session `/swarm` before/after telemetry ([`benchmarks/AGY_SWARM_TOKEN_TELEMETRY_REPORT_2026-11-23.md`](./benchmarks/AGY_SWARM_TOKEN_TELEMETRY_REPORT_2026-11-23.md)), designed strictly within Antigravity's documented extension interfaces (`plugin.json`, `hooks.json`, `mcp_config.json`, `rules/AGENTS.md`, `agents/*.md`, `sidecars/*/sidecar.json`, `statusLine`, and `--model` / `--settings`).

---

## Dec 8 Hardening & R&D Upgrades

- **Work Efficiently Serial-Call Guard & `AGENTS.md` Audit:** Stateful low-noise serial-call detector in both Rust `wm-squeeze --post-tool` (`tools/wm-squeeze/src/main.rs`) and `plugin/hooks/post_tool_sim.py` (`WM_SERIAL_GUARD_OFF=1`, `WM_SERIAL_COOLDOWN_SEC`), nudging after `>=3` spaced single-call read/search/shell turns while resetting on parallel calls or batch verbs (`batch_search`, `read_slices`, `apply_edits`, `run_checks`, `code_graph`), paired with deduplicated Work Efficiently invariants in `plugin/rules/AGENTS.md`.
- **Opt-In `AGY_ENABLE_SHARED_SERVER=1` & RSS Watchdog ([`docs/SHARED_SERVER.md`](./docs/SHARED_SERVER.md)):** Stdlib-only read-only process/RSS watchdog (`bin/wm-shared-server status|doctor|rss-check|snippet [--apply|--rollback]`, `WM_AGY_RSS_WARN_MB=2048`, `WM_AGY_RSS_CRIT_MB=4096`) wired fail-open into `session_start_brief.py` and `longevity_hud.py` (`vitals.json`, zero Turn-0 overhead when off and healthy).
  - **LAN opt-in / rollback:** `export AGY_ENABLE_SHARED_SERVER=1` (or `bin/wm-shared-server snippet --apply` writing `~/.config/whitemagic/agy_shared_server.env`); rollback with `unset AGY_ENABLE_SHARED_SERVER` (or `bin/wm-shared-server snippet --rollback`).
- **Read-Only `bin/wm-compress-audit` & Top Friction Fixes:** Strictly read-only audit CLI (`bin/wm-compress-audit --json|--markdown`) quantifying Turn-0 tax, stale `flt-*` / skill-bloat inventory, reclaimable Cargo `target/` & `.git/worktrees` disk, and 7-day Dream Digest friction; paired with `run_checks` detached-subshell stdio-drain timeout protection and `pre_tool_guard.py` read-only `whitemagic` MCP mutation blocking (`WM_ALLOW_RO_MCP_MUTATION=1`).
- **On-Demand R&D Skill & Context Hygiene Memo:** Compact zero-bloat [`plugin/skills/ambition-and-optimization/SKILL.md`](./plugin/skills/ambition-and-optimization/SKILL.md) (`description <= 220` chars: `/ambition` & `/be-delusional` 4-part scope gate, `/move-37` 5-axis divergence + Adversarial Kill Log, and DuoDiscover yardstick/clean-room verifier loop) plus [`docs/MCPFS_AND_CONTEXT_HYGIENE_MEMO.md`](./docs/MCPFS_AND_CONTEXT_HYGIENE_MEMO.md) (`openai/mcpfs` vs. lazy-schema-on-disk + 5-tool eager MCP, and NOOA / FreeHand alignment with Lakshmi `vitals.json` + Crystal Waterfall).
- **LAN Quick Update:** `git pull && ./install.sh --hosts agy`

---

## Headline Empirical Results ([v4.5.1 Benchmarks](./benchmarks/RESULTS_2026-11-25_v451.md) · [v4.5.0 Benchmarks](./benchmarks/RESULTS_2026-11-25_v450.md) · [v4.4.2 Benchmarks](./benchmarks/RESULTS_2026-11-25_v442.md) · [v4.4.1 Benchmarks](./benchmarks/RESULTS_2026-11-25_v441.md) · [v4.4.0 Benchmarks](./benchmarks/RESULTS_2026-11-25_v44.md) · [v3/Wave4 Benchmarks](./benchmarks/RESULTS_2026-11-21.md))

- **Sidecar UI, Sangha CPR Bridge & Turn-0 Scoping (`v4.5.1`, [RESULTS_2026-11-25_v451.md](./benchmarks/RESULTS_2026-11-25_v451.md)):**
  - **Resident Sidecar (`plugin/sidecars/wm-sidecar/`):** `221.5 ms` cold start · **`22.3 MB` RSS** · `GET /healthz` **`1.24 ms`** median (`2.0 ms` p95) · `GET /api/status` **`9.31 ms`** median (`11.55 ms` p95).
  - **Sangha CPR Pointer (`wm-cpr-bridge`) & Turn-0 Plugin Scoping:** Compresses `wm-receipt/1.2` board pointers to **`292 B` (~`73` tok)** vs `1,807 B` full crystal (**`-83.8%`** wire size) with fail-closed SHA-256 + HMAC verification (`rc=2`); `wm-sim audit --scope-plugins .` flags unmatched domain plugins saving **`~1,004` Turn-0 tokens**.
  - **Full Regression & Validation:** `tests/test_wave3.py` passes **`216/216`** twice idempotently (`2×` clean), `agy plugin validate plugin --strict` passes (`skills 8 · agents 3 · rules 1 · hooks 5 · mcpServers 1 · sidecars 1`), and live `agy --model gemini-4-hydrogen-high --effort high -p ...` passes (`V451_OK`).
- **Rust `PreToolUse`, Ping-Pong Auto-Crystal & Orchestration Replay (`v4.5.0`, [RESULTS_2026-11-25_v450.md](./benchmarks/RESULTS_2026-11-25_v450.md)):**
  - **Rust `wm-squeeze --pre-tool` vs Python (`30` runs each, exact parity=`True`):** `read_file` **`2.4 ms`** vs `93.7 ms` (**`39.5×`**), `mcp_noop` **`2.5 ms`** vs `104.4 ms` (**`41.2×`**), `swarm_add` **`2.3 ms`** vs `99.0 ms` (**`42.2×`**), `run_command` **`2.3 ms`** vs `102.4 ms` (**`43.7×`**).
  - **19-Session Orchestration & Auto-Crystal Corpus Replay:** Identified **`216` cross-model flips (`39.03M` uncached tokens burned)** across `10/19` ping-pong sessions, `11/19` auto-crystal eligible sessions (`wm-receipt/1.2`), `111` `exit_plan_mode` transitions (`22` 1-turn Neon plans), and `86` cross-session duplicate read paths; `wm-handoff --swarm-map .` emits a SHA-256-pinned codebase map in **`2,108 B` (~`527` tokens)**.
- **Self-Healing, Sub-3ms Rust Hooks & 4-Way Replay (`v4.4.2`, [RESULTS_2026-11-25_v442.md](./benchmarks/RESULTS_2026-11-25_v442.md)):**
  - **4-Way 22-Session Replay (`3,140` `run_command` calls):** `478` (`v4.3.0`) → `681` (`v4.4.0`) → `1,232` (`v4.4.1`) → **`1,286` (`v4.4.2+`, `+169.0%` vs `v4.3.0`)** commands auto-squeezed (`107/202` historical spill cmds caught).
  - **`read_file` Self-Heal & Latency:** **`10/10` (`100%`)** historical `invalid line range` crashes self-healed; Rust `wm-squeeze --post-tool` runs in **`2.6 ms` median (`3.4 ms` p95)** vs Python `58.9 ms` (**`22.8×` faster**); Rust `wm-squeeze --hud` runs in **`3.2 ms` median (`4.4 ms` p95)** vs Python `85.4 ms` (**`27.1×` faster**, `0` model tokens, `2.64%` alert rate across `6,625` turns).

- **Live 19-Session `/swarm` Before vs. After (`v4.1.0` Token-Burn Shield, `agy-token-audit --swarm`):**
  - **Avg uncached input / worker:** `0.57M → 0.175M` (**`-69.4%`**) · **Avg total input / worker:** `8.99M → 1.89M` (**`-79.0%`**) · **Avg output / worker:** `111.5k → 52.6k` (**`-52.8%`**)
  - **Peak single-turn uncached spike:** `384.2k → 34.7k` (**`-91.0%`**) · **Auto-compactions:** `4 → 0` (**`-100%`**) · **Cross-model flips:** `14 → 0` (**`-100%`**)
  - **Verifier head-to-head (identical 6-check rigor):** `66 → 11` turns (**`-83.3%`**), `0.90M → 0.10M` uncached (**`-88.9%`**), `16.1M → 0.66M` total input (**`-95.9%`**)

- **Live 4-Level Controlled A/B (`agy -p`, incremental on top of Wave 1/2 rules):**
  - **100% elimination of `run_command` disk spills** (`0` spills across all Wave 4 runs vs `4` on controls)
  - **L1 Simple:** `-12.4%` credit index, `-23%` wall-time (`43.9s → 33.7s`), `5 → 4` turns
  - **L2 Medium (2-hop cross-file refactor):** **`-18.2%`** credit, **`-51%`** wall-time (`49.4s → 24.4s`) with `Hydrogen`
  - **L3 Complex (65 KB noisy CI log + 3 bugs):** **`-15.7%`** credit (`Neon`), **`-43%`** wall-time (`Hydrogen`)
  - **L4 Hard Rust Crate (`220` noisy `cargo test` + 3 bugs):** **`-28.1%`** cold (`Hydrogen`, `-40%` wall-time, `-50%` tool bytes), **`-26.9%` cold-adjusted / `-46.6%` with verified 85.2% Turn-0 cross-session prefix cache hit** (`Neon`)
  - **L5 Long-Horizon 5-Phase Monorepo Stress (`17–20` continuous turns, Python+Rust + 80 KB log + 50 KB `Cargo.lock` diff):** **`-50.2%` wall-time (`244s → 122s`, `2.01×` faster)**, **`-43%` tool calls (`37 → 21`)**, **`-25%` tool bytes**, **`-16.7%` uncached tokens**, **`-12.2%` credit** (`Hydrogen`, incremental on top of Wave 1/2 rules), and **`678`-token `wm-handoff` crystal (`-98.6%` vs `48k` cold resume)**
- **Component Micro-Benchmarks & Full 2.27B-Token Corpus Forensics:**
  - `wm-squeeze v3`: **`-98.8%`** noisy `cargo test`, **`-99.5%`** lockfile `git diff`, **`-80.1%`** 420-diagnostic linter output, **`31.1×`** faster repeat checks via content-addressed cache (`9.2 ms`)
  - `wm-codegraph`: **`-99.65%` (`289×`)** token reduction tracing all 14 2-hop callers across a 13.4k-line Rust harness in `6.0 ms` (`133,468 → 462` tokens)
  - `wm-handoff` (*CliffCompaction*): targets **`30.5%` (`45.10M` uncached tokens)** of all historical uncached burn lost to cold `>=5m` user-idle session resumes
  - `agy-mode longevity`: `Gemini 4 Hydrogen (XHigh)` averages **`11.0k` uncached/turn (`94.7%` hit)** vs `Neon` **`34.4k` (`86.9%` hit)** — **`3.13×`** higher credit longevity

---

## What's Included (Core Architecture — v4.5.1)

1. **`wm-squeeze` — Zero-Dependency Rust CoACT CLI Compressor, Cache & Lifecycle Engine (`tools/wm-squeeze/`):**
   - Single stripped `std`-only Rust binary wired via `PreToolUse`, `PostToolUse`, and `PostInvocation` (`2.3–2.5 ms` `PreToolUse`, `2.6 ms` `PostToolUse`, `3.2 ms` `PostInvocation`).
   - Compresses allowlisted commands via `--safe` (`execvp`, no `sh -c`) and wraps safe compound/multiline/read-only `for` loops, `xargs`, `python3 -c`, `python3 tests/test_*.py`, and quoted-`cd` Python heredocs (`--pipe`).
   - Content-addressed git-aware result cache (`300s` TTL) prevents build/test wait gaps from evicting Gemini 4's prefix cache.
2. **`wm-codegraph` — Zero-Dependency Rust Incremental Symbol & Call-Graph Engine (`tools/wm-codegraph/`):**
   - Indexes Rust, Python, TS/JS, Go, C/C++, and Shell incrementally (`~/.cache/wm-codegraph/`).
   - Runs as CLI (`wm-codegraph overview|defs|callers|callees|impact|skeleton <target>`) or inside the 5-tool eager MCP (`code_graph`).
3. **Deterministic `PreToolUse` Safety, Self-Healing & Swarm/Anti-Bloat Engine (`wm-squeeze --pre-tool` + `plugin/hooks/pre_tool_guard.py`):**
   - Data-Loss & `.env*` secret guards (`force_ask`), **self-healing `read_file` line ranges**, `[Path Hint]` sibling/parent suggestions, context-aware `read_file` auto-clamp (`>250L`, `<=150L >=120k`, `<=100L >=160k`, `<=50L` wide JSON/JSONL), duplicate-read dedup (`deny`), `>=150k` multimodal guard, `/swarm` & `invoke_subagent` cost/fork/bloat guards, and MCP auto-budgeting.
4. **Resident Aux-Pane Sidecar UI (`plugin/sidecars/wm-sidecar/`), `wm-handoff`, `wm-reset` & Sangha CPR Bridge (`bin/wm-cpr-bridge`):**
   - Stdlib-only loopback sidecar (`127.0.0.1`, `22.3 MB` RSS) exposing live cache-hit/model-flip telemetry, `wm-squeeze` savings, ready handoff crystals, and verified CPR ledger (`POST /api/receipt`).
   - `wm-cpr-bridge` verifies `wm-receipt/1.2` `sha256` + HMAC-SHA256 receipts, compresses pointers to `<=150` tok (`292 B`), updates the local ledger + sidecar, and posts cleanly to Sangha Whiteboard (`--publish-sangha`, fail-open standalone).
5. **Native Plugin Agents (`plugin/agents/`), Turn-0 Plugin Scoping (`wm-sim audit --scope-plugins`), `SessionStart`, `statusLine` & Multi-Surface CLIs:**
   - Preconfigured `hydrogen-builder`, `fresh-verifier`, and `swarm-coordinator` agents; `wm-sim audit --scope-plugins` `.agents/plugins.json` generator; `agy-token-audit` orchestration & cross-session read auditing; `agy-mode`; `wm-local-digest`; `wm-dream`; and `216`-check regression suite (`tests/test_wave3.py` + `81` `agy-turbo-mcp` TS tests).

---

## What's New in v3.1.0 (Portable Tricameral Edition)

- **macOS Apple Silicon + Gen3 Parity (PR #1):** Atomic `install_bin` (`cp` + `mv -f`) fixes Apple Silicon AMFI `SIGKILL` (`exit 137`) & Linux `ETXTBSY`; `wm-codegraph --mcp` honors `depth`; official `whitemagic-plugins` Gen3 (`wm-gen3` / `whitemagic_gen3`) auto-budgeting + eager promotion; `rm -fr` guard; `wm-local-digest` Ollama fallback; `wm-handoff --save-wm3`.
- **Vendored Safe-Rust Tricameral Engine (`tools/wm-tricameral-engine/` -> `muninn-engine`):** Cross-platform (`x86_64` AVX2 + `aarch64` Apple Silicon scalar fallback) `T-MAC` 4-bit LUT inference engine with a 24-entry **Unified Radix Cache (URC)** and zero-cold-load `--daemon <unix_socket>`.
- **Portable Sovereign Micro-Organ CLIs & 1-Tool Eager MCP (`wm-huginn`, `wm-muninn`, `wm-tricameral`, `wm-tricameral-mcp`):**
  - `Huginn-1 School-S3` (`S0`, ~122 MB RSS): `100%` 6-System score (`-93.8%` tokens) — 6D Galactic recall reranking, 12-token Sutra glyphs, `[UPD_ERASE]` state compression, `.hms` estate holograms, and `< 175 ms` `PreToolUse` Kekkai neural guard (100% fail-open when daemon is off).
  - `Muninn-4 School-v2-S3` (`S1`, ~357 MB RSS): `100%` 6-Layer Hippocampal score (`-97.4%` tokens) — episodic crystallization, Catuskoti conflict reconciliation, SIM auditing, `1.31 MB` `.hms` session handoff, and executable file-filter synthesis.
  - `tricameral_dispatch`: Single ultra-compact eager Stdio MCP tool wired automatically alongside `code_graph` (`-98.5%` / `66.25×` token reduction across 6 chained workflows).
- **Zero-Bloat Weight Registry (`models/manifest.json` + `wm-models`):** Keeps git `< 1 MB`; pulls `.tm7b` spores cleanly on Mac/Linux via HuggingFace (`HF_TOKEN` for private repos or public URLs) or `rclone` (`--source gdrive`).

---

## Standalone Quickstart & Upgrading (App, IDE & CLI — Zero WhiteMagic Required)

Works out-of-the-box for any Antigravity App 2.0, Antigravity IDE, or `agy` CLI user on **macOS** & **Linux** (Rust `cargo`/`rustc` optional for native binaries; Node >=20 optional for the 5-tool MCP):

```bash
# 1. Clone & install (automatically wires App, IDE & CLI via ~/.gemini/config/)
git clone https://github.com/lbailey94/whitemagic-agy-kit.git ~/.local/src/whitemagic-agy-kit
cd ~/.local/src/whitemagic-agy-kit
./install.sh --skip-tricameral-engine   # standalone AGY kit (omit flag to include Tricameral engine)

# 2. Upgrading later (1-command sync)
git pull && ./install.sh --skip-tricameral-engine

# Optional: pull local Tricameral micro-organ spores (~122 MB for Huginn, ~479 MB for both Ravens)
wm-models pull huginn            # set HF_TOKEN=... for private HF repo, or add --source gdrive
wm-models list

# Standalone Cursor CLI / Grok 4.7+ Fleet ONLY (~1s, zero Rust/Node/AGY/WhiteMagic deps; macOS & Linux)
./install.sh --cursor-fleet-only --wire-cursor-mcp
cursor-fleet doctor
cursor-fleet map --preset synthesis --files "src/**/*.py" --batch-size 4 --dry-run \
  --instruction "List concrete bugs as JSON"
```

See [**`docs/CURSOR_FLEET.md`**](./docs/CURSOR_FLEET.md) for the complete standalone Cursor / Grok Fleet guide (`doctor`, `ask --text-out`, `map --reduce`, `race`, `council`, `pipeline`, `retry`, `campaigns`, `inspect`, `report`, `patches`, 7 presets incl. `dataset`/`blueprint`, `--streaming-grace`, `--timeout-fallback-model auto`, `--state-dir`, `--dry-run` cost estimator, crash-safe quota resume, and 1-tool `wm-grok-mcp`) and [**`benchmarks/RESULTS_2026-11-27_cursor_fleet.md`**](./benchmarks/RESULTS_2026-11-27_cursor_fleet.md) for live empirical benchmarks (`363.3×` `bwrap`-confined race speedup, `146`-worker `4.77h` 5-lane R&D campaign at `13.8×` speedup & `51.9%` cache hit, `8/8` execution-verified synthetic pipeline at `$0.029/task`, `39/39` `7.4×` map sweep).

> **Turn-0 Context Tip:** Disable domain-specific marketplace plugins globally (e.g., `chrome-devtools-plugin`, `modern-web-guidance-plugin`, `google-antigravity-sdk` ≈ `~1,003` Turn-0 tokens) and re-enable them only in web/SDK repos via `.agents/plugins.json`.

Verify and benchmark offline or live:

```bash
python3 tests/test_wave3.py
python3 benchmarks/run_progressive_bench.py --track1
agy-token-audit --recent 10
agy-bench --credits --recent 30
wm-sim prefix-hash
wm-squeeze --stats
```

---

## Credits, Provenance & Upstream Research

This repository stands on the shoulders of open-source tool builders, community benchmarkers, and systems researchers. We are transparent about what is **installed from upstream**, **bundled**, **inspired clean-room code**, and **original engineering**:

| Upstream Project / Author / Paper | Relationship | Specific Contribution Credited |
| :--- | :--- | :--- |
| **[`INK-Q/agy-fast`](https://github.com/INK-Q/agy-fast)** (`@star_flow_ai`, MIT) | **Installed from upstream** by `install.sh` (unmodified) + parsed by `agy-bench` | Built the 4-tool eager Stdio MCP (`batch_search`, `apply_edits`, `read_slices`, `run_checks`), `SessionStart` workspace snapshot, `dist/benchmark.mjs`, and the 6-finding empirical Antigravity latency analysis (`ANALYSIS_REPORT.md`). |
| **[`sybil-solutions/inference-optimisation-skill`](https://github.com/sybil-solutions/inference-optimisation-skill)** (`@0xSero`) | **Bundled upstream skill** under `plugin/skills/inference-optimisation/` | Hardware-ceiling-first (`ceiling.py`) + thermally interleaved A/B (`queue.sh`) local inference optimization methodology. |
| **[`@leoshen0`](https://x.com/leoshen0/status/2123861275486945745)** | **Inspired rules & `read_file` guard** | Diagnosed AGY's built-in speculative pre-read reflex and empirically demonstrated the 3-line narrow-search / `<=200`-line ranged-read / shell-throttling rule (`-43%` cost, `-75.9%` uncached input). |
| **[`rtk-ai/rtk`](https://github.com/rtk-ai/rtk)** (Rust Token Killer) | **Inspired clean-room design** | Pioneered deterministic command-aware CLI output compression via `PreToolUse` hooks. `wm-squeeze` is an independent, clean-room, zero-dependency Rust implementation built for AGY's `PreToolUse` `overwrite` contract, `--safe` `execvp` allowlist, and content-addressed git caching. |
| **[`@bebuu_ai`](https://x.com/bebuu_ai/status/2123414001912861014)** & **[`@dheeraja486`](https://x.com/dheeraja486/status/2123432395374514516)** | **Research & telemetry inspiration** | Identified Gemini 4 implicit prefix-cache decay across inter-turn gaps (`Neon`/`Carbon` vs `Hydrogen`), guiding our 50-session forensics, `statusline.py` cache-warmth timer, and `agy-mode`. |
| **Yu et al. — *The Physical Cost of Context*** ([`arXiv:2610.34763`](https://arxiv.org/abs/2610.34763), Oct 2026) | **Theoretical foundation** | Proved post-hoc history masking breaks KV-cache prefixes (`+608.5%` uncached prefill), directly motivating append-only **birth-time** compression (`wm-squeeze`, `read_file` clamp, `wm-codegraph`, MCP auto-budget). |
| **Chen et al. — *CoACT*** ([`arXiv:2607.02911`](https://arxiv.org/abs/2607.02911)) & **Nguyen, Dettmers et al. — *CliffCompaction*** ([`arXiv:2609.26779`](https://arxiv.org/abs/2609.26779)) | **Research inspiration** | Action-preserving diagnostic grouping (`wm-squeeze v3`) and zero-paraphrase truncation-only handoffs (`wm-handoff`). |
| **Google Cloud (`@googlecloud`)**, **Google Research ([`Harness²`](https://github.com/google-research/harness2), `arXiv:2610.14224`)**, **Google SIM (`arXiv:2611.18856`)**, & **GAIR-NLP (*No Second Run / Model 801*)** | **Research inspiration** | 5 multi-agent orchestration patterns (`plugin/skills/agent-orchestration-patterns/`), structured continual self-improvement memory (`wm-sim`), and negative-knowledge failure capture (`post_tool_sim.py`). |
| **Alex Zhang / RLM (`@a1zhang` / `@himanshutwtxs`)**, **Anthropic `/dream`**, **`@mary_nekyia`**, **`@u1`**, & **`@Astronaut_1216`** | **Research inspiration** | Externalized corpus querying (`wm-local-digest`), offline consolidation (`wm-dream`), `AGENTS.md` hygiene auditing, and Planner/Executor routing (`agy-mode`). |

**Original to `whitemagic-agy-kit`:** `wm-squeeze v3` (clean-room zero-dependency Rust `--safe` `execvp` compressor + git content-addressed cache), `wm-codegraph v3` (clean-room zero-dependency Rust incremental symbol/call-graph CLI + 1-tool MCP), `wm-handoff` (CliffCompaction verbatim crystalizer), unified `PreToolUse` `overwrite` guard, zero-jitter `SessionStart` + `wm-sim prefix-hash` (`ContextCacheToken`), cache-warmth `statusline.py`, `stop_telemetry.py`, `agy-bench --credits`, `agy-mode`, `wm-local-digest`, `wm-dream`, cross-platform `install.sh`, 34-test verification suite, and the progressive 4-level benchmark harness (`benchmarks/run_progressive_bench.py`).

## License

MIT (see bundled upstream skills for their respective upstream licenses).

---

## Links

Docs & ecosystem: [whitemagic.dev](https://www.whitemagic.dev) · [`whitemagic`](https://github.com/lbailey94/whitemagic) · [`continuity-receipt`](https://github.com/lbailey94/continuity-receipt) · [`mandala`](https://github.com/lbailey94/mandala)
