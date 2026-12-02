# Alchemical Zodiacal Round — Cross-Generation WhiteMagic (Gen 1–4) & Unification Plane v1 Blueprint

> **Track:** `sangha_army_firecracker` (Waterfall Pool #3 · Chained from Checkpoint `#471822`)  
> **Method:** Primary-source audit across Gen 1–4 repos/memories + `$0` Local Tricameral (`Huginn-3`/`Muninn-6`) + Zero-Tool Grok 4.7 Blueprint/Synthesis  
> **Constitutional Grounding:** Nine Articles ([GOLDEN_THREAD.md](file:///home/lucas/SharedWorkspace/GOLDEN_THREAD.md#L13-L26)) · Boundary Physics ([ganying.rs](file:///home/lucas/Desktop/front%20burner/repos/WHITEMAGIC/WMv10/crates/wm-gen3-core/src/ganying.rs#L1-L25)) · Continuity Receipt `0.5.3`

---

## 1. Cross-Generation Primary-Source Inventory (Gen 1 → Gen 4)

| Generation | Primary Sources Audited | High-Signal Primitives Retained | Legacy Failure Modes Retired |
| :--- | :--- | :--- | :--- |
| **Gen 1** | `gen1:galaxy:*` (`#341848` Grimoire Truth Table, `#327630` Session Synthesis), [gen1_gems.rs](file:///home/lucas/Desktop/front%20burner/repos/WHITEMAGIC/WMv10/crates/wm-gen3-core/src/gen1_gems.rs) | Gan Ying resonance concept; 28-fold Gana/Garden/Wu Xing taxonomy; Yin-Yang work/rest pacing; 4D/5D holographic galaxies + Satkona 5-signal fusion (Novelty 35%, Yin-IDF 25%, PageRank 20%, Alignment 10%, Frequency 10%); 50 Gems in 12 Landlocked packs; Shadow Clone speculation | Unbounded async pub/sub feedback storms; 72 overlapping Python engine classes; shared mutable global state |
| **Gen 2** | [FLEET.md](file:///home/lucas/SharedWorkspace/FLEET.md), [GOLDEN_THREAD.md](file:///home/lucas/SharedWorkspace/GOLDEN_THREAD.md), [CANON.md](file:///home/lucas/Desktop/front%20burner/CANON.md) | Nine Articles; Sangha Agora (`board/` + `.seq.lock` + scoped claims/leases + 4 provenance tags `computed\|fetched\|recalled\|testimony`); Sangha Chat (`:8787`); Syncthing bytes; Port 7369 signed P2P mesh | Unstructured prose coordination; implicit claims; unverified cross-device store copies |
| **Gen 3** | [WMv10](file:///home/lucas/Desktop/front%20burner/repos/WHITEMAGIC/WMv10/crates/wm-gen3-core/src), [THE_SUTRA_COMPILER_AND_LOGOGLYPHIC_CANON.md](file:///home/lucas/SharedWorkspace/THE_SUTRA_COMPILER_AND_LOGOGLYPHIC_CANON.md), [whitemagic-agy-kit](file:///home/lucas/Desktop/front%20burner/repos/whitemagic-agy-kit), [MANDALA_OS](file:///home/lucas/Desktop/front%20burner/repos/MANDALA_OS) | LMDB + Tantivy + Tacit Vault + Model2Vec System 0.5 (`potion-base-32M`, 1.2 µs DSL); `ganying.rs` 5 Boundary Laws (`CommitCapability` unexportable); 12-Glyph Sutra Canon + Action Skeletons; `$0` Tricameral (`Huginn-3` S0, `Muninn-6` S1, `Valkyrie-M3` S2); Waterfall v2 Merkle crystals + SIM ledger + `wm-squeeze`; `homeostasis.rs` Lakshmi/Ashby chambers; `legion.rs` GAS Shadow Clones + Cho-Han settlement; Firecracker zero-NIC KVM (7 ms restore, `vsock:5253` allowlist, `OP_SEED_RNG`/`OP_SET_TIME`) + dual Python+Rust CPR 0.5.3 | Redundant cold SHA-256 re-hashing of 128 MiB snapshots; double Kekkai-Trinity screening; IDE-specific tool sprawl |
| **Gen 4** | [WMgen4/README.md](file:///home/lucas/Desktop/front%20burner/repos/WHITEMAGIC/WMgen4/README.md), live `whitemagic_gen4` v0.6 (`gen4_status`), Bio-CUA (`huginn-3-cua`) | 3 Concentric Bayt Shells (5,376 Nonary synapses in L1) + Navamsha D-9 Poincaré honeycomb + **Agni `360/7` ergodic prime stride** (anti-thrashing); Lane A DeepSeek Engram $O(1)$ prefix table (12,288 preloaded anchors); `0*` Curiosity Wellspring probes; Z80 algebraic spec-distillation; Dream Resolve & Plasmoid Pinch-Off; Intrinsic CPR gate; Bio-CUA 3-tier browser router (`Firecrawl/extract` → `CUA delta/@e1` → fresh vision) | Untyped dream artifacts leaking into production state; raw screenshot loops bloating context |

---

## 2. The 12-Gate Alchemical Zodiacal Round

One unified runtime; twelve deterministic gates mapping George Ripley's 12 Gates / [zodiac_arcana.rs](file:///home/lucas/Desktop/front%20burner/repos/WHITEMAGIC/WMv10/crates/wm-gen3-core/src/zodiac_arcana.rs) directly onto the verified Gen 1–4 stack. Every gate has one canonical primitive, one Sutra glyph, one I/O contract, and one failure-mode safeguard:

| # | Gate · Seat | Canonical Primitive (Gen 1–4) | Sutra Glyph | Trigger → Output Contract | Failure-Mode Safeguard |
| :-: | :--- | :--- | :---: | :--- | :--- |
| 1 | **Calcination** · Aries | Gen 4 Z80 Spec-Distillation + Gen 3 `wm-squeeze` CoACT | **清** *Clean* | Noisy turn / raw log → typed residue + spill pointer | Raw history hits append-only log first; receipts are incompressible |
| 2 | **Congelation** · Taurus | Gen 3 Waterfall v2 Merkle Turn-0 Crystals + LMDB commit + CPR 0.5.3 | **證** *Verify* | Validated state delta → Merkle crystal + dual receipt | Python & Rust CPR verifiers must agree; failed receipt aborts commit |
| 3 | **Fixation** · Gemini | Gen 2 One-Writer `.seq.lock` + Gen 3 `ganying.rs` Ed25519 `CommitCapability` | **合** *Unify* | Concurrent claims on one scope → single scoped lease or refusal | Second writer refused; `CommitCapability` is affine & unexportable |
| 4 | **Solution** · Cancer | **Gan Ying v2** dampened UDS/SQLite WAL bus + Gen 1 Satkona (35/25/20/10/10) via `potion-base-32M` | **應** *Resonate* | Local event/stimulus → `<=512 B` frame + fused relevance score | Token bucket + `hop<=3` + `dedup_hash` + Lakshmi regime throttle |
| 5 | **Digestion** · Leo | Gen 3 `legion.rs` Cho-Han losers + replay expiry + SIM negative-knowledge compost | **息** *Quiesce* | Lost speculative branch or `critical` regime → hot-path prune + SIM lesson | Agora, crystals, and SIM ledger preserved; quiesce only prunes hot cache |
| 6 | **Distillation** · Virgo | Gen 3 Kekkai-Trinity + Gen 2 Provenance (`computed\|fetched\|recalled\|testimony`) + Noise Quarantine | **界** *Kekkai* | Boundary crossing → admit with provenance tag or quarantine | `testimony` cannot self-promote to `computed`; Trinity gates pre-execution |
| 7 | **Sublimation** · Libra | Gen 1 Wu Xing + Yin-Yang pacing governed by Gen 3 Lakshmi/Ashby + Gen 4 Agni `360/7` stride | **遠** *Horizon* | Context/thermal/RAM pressure → phase & dose sizing | `critical` forces `wm_pour`; `>120k` ctx clamps reads & queues waterfall |
| 8 | **Filtration** · Scorpio | Gen 3 `$0` Tricameral ladder (`Huginn-3` S0 → `Muninn-6` S1 → `Valkyrie-M3` S2) + Bio-CUA 3-tier router | **觀** *Survey* | Unclassified task / page → graded route or delta extraction | S2 requires S0/S1 escalation; vision requires extract/delta first |
| 9 | **Ceration** · Sagittarius | Gen 4 `0*` Curiosity Wellspring + Dream Resolve + Plasmoid Pinch-Off | **生** *Evolve* | Idle/saturated probe set → Z80-typed open question or discard | Intrinsic CPR gate: probes are hypotheses, never write commitments |
| 10 | **Fermentation** · Capricorn | Gen 4 Engram $O(1)$ (12,288 anchors) + 3-Shell Bayt (5,376 synapses) + Navamsha D-9 | **鏡** *Mirror* | Hot prefix lookup → $O(1)$ anchor hit or explicit miss | Anchors version-pinned; Agni prevents thrash; miss falls through to Tantivy |
| 11 | **Multiplication** · Aquarius | Gen 3 GAS Shadow Clone Legion + `wm-army-daemon` on Firecracker KVM (`vsock:5253`) + Sangha `:8787` | **根** *Lineage* | Sealed replicable task → $N$ lineage-tagged clones + single settler | Zero host writes, zero NIC, allowlisted egress only; single Gen3 writer |
| 12 | **Projection** · Pisces | Gen 3 Action Skeletons + Sutra Codons (`⟪ 證 · 行 · 鏡 ⟫`) + Bio-CUA / fleet handoff + CPR closure | **行** *Execute* | Verified skeleton → deterministic world delta + CPR + Gan Ying emit | Projection cannot mint capability; external side-effects require verification |

---

## 3. Keep / Consolidate / Retire Ledger

- **KEEP & PROMOTE (Canonical Spine):** Nine Articles; 12 Sutra Glyphs; LMDB + Tantivy + Tacit Vault; Gen 4 Bayt/Engram/Curiosity/Z80; Lakshmi/Ashby homeostasis; Waterfall v2 + SIM + `wm-squeeze`; Mandala Firecracker KVM + dual Python/Rust CPR 0.5.3; Sangha Agora/Chat/leases/provenance; `$0` Tricameral TM7B v7 + Bio-CUA; **Gan Ying v2** dampened bus.
- **CONSOLIDATE (Collapse Surface Area):** Collapse 72 legacy Gen 1 engines & multi-IDE harness scripts behind the **4-Tool Universal MCP (`wm_boot`, `wm_dispatch`, `wm_verify`, `wm_pour`)** and one portable `sovereign-workflow/SKILL.md`. Consolidate duplicate Kekkai-Trinity calls in `wm-fleet` (`army.rs` + `containment.rs`) into a single pre-screened receipt token. Consolidate repeated cold snapshot SHA-256 passes in `kvm_exec.py` behind stat-validated `PROVENANCE.json` caching.
- **RETIRE / ARCHIVE (Zero-Delete per Article 8):** Legacy unbounded Gen 1 async Gan Ying pub/sub; direct host-shell fallback for untrusted verification; IDE-locked prompt sprawl.

### Top 5 Immediate Compounding Synergies (Ranked `#1` by `$0` Local Tricameral)
1. **Gan Ying v2 + Boundary Physics + Lakshmi + CPR 0.5.3** *(Tricameral `#1` pick)*: Restores cross-organ resonance across IDE/CLI sessions while mathematically preventing Gen 1 feedback storms and authority escalation.
2. **4-Tool Portable MCP (`wm_boot`, `wm_dispatch`, `wm_verify`, `wm_pour`)**: Drops Turn-0 tool schema overhead to `<1,200` tokens across Antigravity, Claude Code, Codex, Cursor, and Opencode.
3. **Agni `360/7` Prime Stride + Yin-Yang/Wu Xing + Lakshmi/Ashby**: Eliminates cyclic agent thrashing and forces graceful `wm_pour` transitions before context collapse.
4. **Gen 4 Engram $O(1)$ + Curiosity Wellspring + SIM Ledger**: Feeds fast negative-knowledge checks and open probes directly into Action Skeleton selection.
5. **Shadow Clone Legion + Firecracker KVM Hot-Path (`~1.2–1.5s`)**: Makes dual-verified CPR 0.5.3 execution fast enough for every interactive edit-verify loop.

---

## 4. Unification Plane v1 Technical Specification

### A. Gan Ying v2 — Dampened Local Resonance Bus
- **Transport:** Dual-path: non-blocking Unix Domain Socket (`$XDG_RUNTIME_DIR/whitemagic/ganying.sock`, line-delimited JSON fanout, `EAGAIN` drops without blocking) + durable SQLite WAL ring (`~/.local/share/whitemagic/ganying_v2.db`, `journal_mode=WAL`, `synchronous=NORMAL`). SQLite is the source of truth; UDS is best-effort live push.
- **Hard Frame Contract (`<= 512` UTF-8 bytes compact JSON):**
  `{"v":2,"seq":N,"ts_ms":T,"topic":"...","src":"...","sutra":"...","prov":"computed|fetched|recalled|testimony","sha":"<16hex>","cpr":"<16hex:pass|fail|skip|absent>","hop":0..3,"parent":null|seq,"msg":"..."}`
  - **Sovereignty Invariant:** Frames are stimuli only; they never carry secrets, key paths, or `CommitCapability`.
  - **Anti-Storm Damping:**
    1. Per-`src|topic` token bucket (`capacity=8`, `refill=2.0 * scale / s`).
    2. Causal hop cap (`0 <= hop <= 3`), live parent check when `hop > 0`, and cycle/dedup rejection if `sha` appears in ancestor chain or last 1,024 rows of the same `topic`.
    3. **Lakshmi Homeostatic Throttle** (reads `vitals.json`): `nominal` (`scale=1.0`), `conserving` (`scale=0.5`), `stressed` (admits `critical|verify|safety|pour_warn` only), `critical` (drops non-safety resonance; rate-limits `pour_warn` to 1/10s).
    4. Ring retention: prune `seq < max(seq) - 8192` and age `>24h`, keeping `safety|verify|pour_warn` for `72h`.

### B. 4-Tool Universal IDE/CLI-Portable MCP (`wm-unify-mcp`)
| Tool | Sutra | Bounded Input | Underlying WhiteMagic Organs | Output Cap |
| :--- | :---: | :--- | :--- | :---: |
| **`wm_boot`** | **觀** | `{track?, query?, consumer?, since_seq?, include_sim?}` | Waterfall Turn-0 crystal + Gen3 `session_continuity` + SIM query + Lakshmi `vitals.json` + Gan Ying v2 unread tail | `<= 4 KB` |
| **`wm_dispatch`** | **行** | `{lane: "tricameral\|grok\|army\|gen4\|cua\|ganying", intent, payload?, sutra?, prov?}` | Local `$0` Tricameral / Grok 4.7 / `wm-army-daemon` / Gen4 `wm4-mcp` / Bio-CUA / Gan Ying v2 `emit` | `<= 4 KB` |
| **`wm_verify`** | **證** | `{mode: "kvm\|cpr\|kekkai\|checks", workspace?, cmd?, egress_allow?, receipt_path?, require_rust?}` | `mandala-ctl kvm-exec` (dual Python+Rust CPR 0.5.3) / `wm-kekkai-trinity` / `wm-squeeze` checks + emits Gan Ying `verify` event | `<= 4 KB` |
| **`wm_pour`** | **息** | `{track, summary, next_queue?, sim_lesson?, commit?, dry_run?}` | Waterfall v2 crystal + Gen3 checkpoint + SIM log + Gan Ying v2 `pour` resonance frame | `<= 4 KB` |

> **Observational Note from Live Probe:** During Turn-3 routing, `Huginn-3 School-v4` (`tricameral_dispatch` `sutra`/`route`) raised false-positive `[VETO_NEG0]` refusals on architectural prose mentioning binary frame widths (`512 byte frames`) and tool catalogs, whereas `recall_rank` ran cleanly and picked Gan Ying v2 as `#1`. `wm_dispatch` should therefore reserve Huginn-3 S0 for short command/intent classification and escalate dense architectural synthesis to Muninn-6 S1 / Grok 4.7.
