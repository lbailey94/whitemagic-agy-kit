---
name: sovereign-workflow
description: Portable 4-verb WhiteMagic sovereign workflow (`wm_boot` -> `wm_dispatch` -> `wm_verify` -> `wm_pour`) backed by Gan Ying v2 dampened resonance, Lakshmi homeostasis, and dual-verified Mandala CPR 0.5.3 receipts. Works identically across Antigravity, Claude Code, Codex, Cursor, and Opencode.
---

# Sovereign Workflow — Unification Plane v1

One portable execution loop across every IDE and CLI harness, collapsing 4 generations of WhiteMagic primitives behind **4 bounded MCP verbs** (`<= 4 KB` per reply, `< 950` Turn-0 schema tokens) and the **Gan Ying v2** dampened local resonance bus (`<= 512 B` frames).

---

## The 4-Verb Loop (`觀 → 行 → 證 → 息`)

### 1. `wm_boot` (**觀** Survey — Turn 0 / Cold Start)
- Loads the track's Waterfall Turn-0 Merkle crystal (`LATEST_TURN0_CRYSTAL.md`), queries the SIM negative-knowledge ledger for past failure traces, reads Lakshmi homeostatic vitals (`nominal | conserving | stressed | critical`), and tails unread Gan Ying v2 frames for your consumer cursor.
- **Invariant (Nine Articles #1 & #5):** Read-only; never mutates stores or self-reports presence.
- **Lakshmi Gate:** If `lakshmi.regime == "critical"` (`>= 200k` context or severe pressure), do NOT start new deep edits—skip straight to `wm_pour`.

### 2. `wm_dispatch` (**行** Execute — Tiered Routing & Resonance)
- Routes work down the 4-Tier Sovereign Compute Pyramid:
  - `ganying`: Emit a `<= 512 B` provenance-tagged stimulus (`computed | fetched | recalled | testimony`) onto the local SQLite WAL + UDS resonance bus.
  - `tricameral`: `$0` local Safe-Rust micro-organs (`Huginn-3` S0, `Muninn-6` S1, `Valkyrie-M3` S2) for ranking, compression, and fast classification.
  - `grok` / `army`: Parallel isolated worktrees (`wm-grok-fleet`, `wm-army-daemon`, GAS Shadow Clones).
  - `gen4` / `cua`: Gen 4 Engram $O(1)$ / Curiosity Wellspring / Z80 Spec-Distillation or 3-tier Bio-CUA browser routing.
- **Sovereignty Invariant (`ganying.rs`):** A bus frame is a stimulus, NEVER an unverified write capability (`CommitCapability` stays local).

### 3. `wm_verify` (**證** Verify — Deterministic Proof & CPR 0.5.3)
- Executes verification in the strongest appropriate mode:
  - `kvm`: Zero-NIC Firecracker KVM microVM (`mandala-ctl kvm-exec`, optional `--egress-allow host:port` over `vsock:5253`) with dual Python + Rust Continuity Receipt `0.5.3` attestation.
  - `cpr`: Standalone dual/Rust verification of an existing CPR `0.5.3` bundle.
  - `kekkai`: Fail-closed 3-organ `wm-kekkai-trinity shell` pre-screen.
  - `checks`: Bounded local test/lint verification.
- Automatically emits a `verify` Gan Ying v2 frame pinned to `cpr=<16hex>:<pass|fail>`.

### 4. `wm_pour` (**息** Quiesce — Clean Waterfall Handoff)
- Before context rollover (`>= 120k` stressed or milestone completion), seals the session's verified summary + ordered `next_queue`, emits a `pour` frame onto Gan Ying v2, and records the Waterfall pulse + Gen3 continuity checkpoint.

---

## Anti-Storm & Hygiene Rules (Non-Negotiable)
1. **Frame Cap (`<= 512 B`):** Never push raw logs, diffs, or secrets over Gan Ying v2; carry SHA-256 pointers and `<= 160 B` summaries.
2. **Causal Damping:** `hop <= 3`, live `parent` chain cycle checks, 1,024-row topic dedup, per-`src|topic` token bucket (`cap=8`, `2*scale/s`), and automatic Lakshmi throttling (`stressed` admits `verify|safety|critical|pour*` only).
3. **One Writer per Scope:** Claim shared repo leases before editing (`sangha claim` / `sangha_lease`) and release on `wm_pour`.
4. **Zero-Delete Archive:** Supersede and archive stale artifacts; never silently destroy history.
