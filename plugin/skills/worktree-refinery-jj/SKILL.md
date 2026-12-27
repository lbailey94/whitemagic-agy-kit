---
name: worktree-refinery-jj
description: Local Worktree Refinery combining co-located Jujutsu (`jj` workspaces, megamerge, `jj op restore` rollback) and `git worktree` fallback with WhiteMagic Gen1/Gen2/Gen3 workflows, Catuskoti 4-valued conflict gating, `<=600B` CPR cryptographic linting, and Gan Ying v2 resonance.
---

# Worktree Refinery + Jujutsu (`wm-refinery`) — Gen1 / Gen2 / Gen3 Workflows

Deterministic, local-first merge refinery (`bin/wm-refinery` + `tools/wm-refinery/`) for verifying and landing parallel agent worktrees without collisions, silent overwrites, or unverified policy drift.

---

## 1. 6-Stage Refinery Pipeline (`enqueue` -> `dry-run` -> `land` / `rollback`)

Every `dry-run` or `land` run executes six deterministic stages:

1. **(a) Path & Symbol Conflict Pre-Check:** Computes `base..branch` diffs across all queued branches and maps modified lines to symbol spans via `wm-codegraph skeleton` (with Python AST + generic regex fallback) to surface file and symbol overlaps early (`--strict-symbols` fails closed).
2. **(b) Isolated Staging Rebase / Megamerge:**
   - **Co-located Jujutsu (`jj`):** Spawns an isolated `jj workspace add`, runs `jj new <base> <branches...>` megamerge (or `jj rebase`), and verifies `conflict=false` via `jj log` + `jj resolve --list`.
   - **Standard `git worktree` fallback:** Spawns a detached `git worktree`, merges or cherry-pick-rebases onto `<base>`, and fails closed on any `UU` conflict.
3. **(c) `$0` Verifier Execution (+ Optional Landlock):** Executes `--verify-cmd` inside the isolated staging tree; with `--sandbox`, wraps execution via `wm-sandbox` (Landlock ABI 8 + zero-egress) with `--ro` host libs and `--rw` staging dir.
4. **(d) Catuskoti 4-Valued Conflict Gate (`K1 | K2 | K3 | K4 | K0a | K0b`):** Scans added policy/config/rule assertions across branches:
   - `K1`: Consistent policy assertions across branches (PASS).
   - `K2`: Immutable policy lock violated (`NO_CLAUDE=0`, `NO_PUSH=0`, `ZERO_EA=0`, etc.) (BLOCK).
   - `K3`: Contradictory policy/rule assertions between branches (`t=1, f=1`) (BLOCK).
   - `K4`: Novel / neutral diff with no policy assertions (PASS unless `--strict-catuskoti`).
   - `K0a` / `K0b`: Frame error / null byte (BLOCK).
5. **(e) `cpr-v1` `<=600B` Auto-Lint + Cryptographic Verification:** Validates `cpr-v1`, `cpr:1`/`cpr:1b`, `wm-receipt/1.2`, and `continuity-receipt/*` receipts against the `<=600B` (`<=150` est tokens) budget, recomputes SHA-256 / HMAC-SHA256 digests, and invokes `continuity-receipt-verify-rs` when verifying `continuity-receipt/*` bundles.
6. **(f) Gan Ying v2 Resonance Emit:** Emits a `<=512B` frame (`refinery.landed`, `refinery.rejected`, `refinery.dry_run`, `refinery.queued`, `refinery.rollback`) pinned with `cpr=<16hex>:<pass|fail>`.

---

## 2. WhiteMagic Gen1 + Gen2 + Gen3 Workflows

### Gen1 (Holographic / Akashic): Constellation Manifests & Lineage Seeds
- Command: `wm-refinery --repo <path> manifest --branches b1,b2`
- Produces a content-addressed `refinery.constellation/1.0` JSON manifest in `<state_dir>/manifests/<sha12>.json` recording per-branch git tree/blob hashes, `lineage_seed`, and chained `parent_seed_sha256`.

### Gen2 (Resonance / Wu Xing / Catuskoti): 5-Phase Wave Cadence
Enable `--emit-phases` on `dry-run` or `land` to drive the Wu Xing cadence onto Gan Ying v2:

| Element | Phase | Sutra | Refinery Action |
| :--- | :--- | :---: | :--- |
| Wood | `scout` | 芽 | `enqueue`, constellation manifest, path/symbol pre-check |
| Fire | `build` | 行 | Isolated `jj`/`git` staging megamerge/rebase + `$0` verifier |
| Earth | `verify` | 合 | Catuskoti 4-valued gate + `<=600B` CPR SHA-256 / Rust lint |
| Metal | `land` | 證 | Atomic local `jj bookmark` / `git` advance + `refinery.landed` emit |
| Water | `compost` | 息 | Non-destructive worktree/workspace pruning (`wm-refinery compost`) |

### Gen3 (Bitemporal / CPR / Landlock / Waterfall)
- **Immutable `jj op log` + Bitemporal Receipt Chain:** Every `land` records `(valid_time, tx_time, pre_op_id, pre_land_sha, landed_sha, prev_chain_sha256, entry_sha256)` in `<state_dir>/bitemporal_chain.jsonl` and enables 1-command `wm-refinery rollback` (`jj op restore` or `git` backup ref).
- **Turn-0 Crystal Pinning:** Pass `--pin-crystal <path> [--pin-crystal-sha <prefix>]` to verify Waterfall Turn-0 crystal integrity before landing.
- **Landlock Confinement:** Pass `--sandbox` (`--require-sandbox` to fail closed) to confine `$0` verifier commands inside `wm-sandbox`.
- **Immutable `NO_PUSH=1` Guard:** `land` is always local-only by default; `--allow-push` fails closed whenever `NO_PUSH=1` or `WM_NO_PUSH=1`.

---

## 3. CLI Quick Reference & C-071 Dogfood Command

```bash
# 1. Enqueue & inspect status
wm-refinery --repo /path/to/repo enqueue feat/lane2 --lane lane2 --verify-cmd "pytest -q"
wm-refinery --repo /path/to/repo status --json

# 2. C-071 Dogfood Dry-Run for C-070 Lanes 2, 3, and 4 (NO_PUSH=1)
NO_PUSH=1 /tmp/wm-wt-c070-lane4/bin/wm-refinery \
  --repo "/home/lucas/Desktop/front burner/repos/whitemagic-agy-kit" \
  --base main \
  dry-run \
  --branches feat/c070-spills-distiller-fast,feat/c070-neon-share-routing,feat/c070-worktree-refinery-jj \
  --verify-cmd "pytest -q tests/test_wm_refinery.py" \
  --emit-phases --json

# 3. Local AMBER Land (after dry-run PASS) & 1-Command Rollback
NO_PUSH=1 /tmp/wm-wt-c070-lane4/bin/wm-refinery \
  --repo "/home/lucas/Desktop/front burner/repos/whitemagic-agy-kit" \
  --base main \
  land \
  --branches feat/c070-spills-distiller-fast,feat/c070-neon-share-routing,feat/c070-worktree-refinery-jj \
  --verify-cmd "pytest -q tests/test_wm_refinery.py" \
  --emit-phases --json

wm-refinery --repo "/home/lucas/Desktop/front burner/repos/whitemagic-agy-kit" rollback --json

# 4. Standalone <=600B CPR Lint
wm-refinery cpr-lint /path/to/receipt.json --json
```
