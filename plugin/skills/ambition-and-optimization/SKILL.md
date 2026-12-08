---
name: ambition-and-optimization
description: >-
  On-demand R&D playbooks: /ambition & /be-delusional scope-expansion gate,
  /move-37 5-axis divergence + Adversarial Kill Log, and DuoDiscover
  proxy-yardstick + clean-room verifier loop.
---

# Ambition & Optimization Playbooks (`ambition-and-optimization`)

Compact, on-demand R&D protocols for breaking local-optimum plateaus without unverified scope creep. Load only when executing architectural leaps, non-obvious algorithm pivots, or autonomous optimization loops.

---

## 1. `/ambition` & `/be-delusional` Scope-Expansion Gate

*(Inspired by `sorrycc/skills` MIT & `DannyMac180/skills` MIT.)*

Default to bounded, surgical edits. Only expand scope to a 10x–100x redesign after writing down **all four** gate fields before modifying code:

1. **Modest ceiling:** What the incremental fix achieves and the concrete bottleneck where it plateaus.
2. **10x–100x lever:** The single architectural, algorithmic, or representation multiplier that eliminates that bottleneck.
3. **Non-negotiable invariant:** Correctness, schema/API compatibility, memory cap, latency budget, or determinism contract that must not regress.
4. **Objective proving check:** Exact runnable command, benchmark, or falsifiable pass criterion proving the expanded design beats the modest baseline.

**Gate rule:** If any of the 4 items is vague or unmeasurable, reject scope expansion and ship the bounded baseline fix first.

---

## 2. `/move-37` Orthogonal Divergence Protocol

*(Inspired by `DannyMac180/skills` MIT.)*

When hill-climbing stalls or standard patterns converge to a suboptimal design, generate at least one concrete candidate along each of the **5 orthogonal axes**:

1. **Substrate / Representation:** Change the storage plane, memory layout, or serialization (e.g., flat bytes, `mmap`, content-addressed cache, SQLite WAL vs in-memory object graphs).
2. **Algorithm / Data-Structure:** Replace $O(n)$ scans, polling, or coarse locks with $O(1)$ indices, streaming automata, bitsets, or lock-free append spools.
3. **Boundary / Architecture:** Move work across process, host/tool, or birth-time vs post-hoc boundaries (e.g., `PreToolUse` birth-time compression vs post-hoc history rewriting).
4. **Failure-Mode Inversion:** Make invalid states unrepresentable or turn the dominant failure mode into the primary fast-path signal.
5. **Incentive / Operational Constraint:** Exploit real system physics—KV-cache TTL windows, Turn-0 token budgets, zero-dep stdlib startup, or single-writer invariants.

### Mandatory Adversarial Kill Log (Before Writing Code)

Before implementing any `/move-37` candidate, write a compact kill table:

| Candidate | Axis | Kill Reason (Why It Fails / Hidden Tax) | Verdict |
| :--- | :--- | :--- | :--- |
| `<idea-A>` | `<axis>` | `<specific failure mode, race, or dependency tax>` | `KILL` |
| `<idea-B>` | `<axis>` | `<survives stress checks; bounded by check X>` | `SURVIVE` |

Never implement a candidate until at least 2 plausible alternatives have been explicitly falsified and killed on paper.

---

## 3. DuoDiscover Yardstick Loop (`arXiv:2610.17184`)

*(Dual-evaluator autonomous codebase and kernel optimization loop.)*

Never optimize directly against a slow end-to-end suite (too few iterations) or solely against a synthetic micro-bench (Goodhart drift). Pair two strictly separated evaluators:

1. **Fast Proxy Yardstick (20–50x faster):**
   - Deterministic local micro-bench, trace replay corpus, or simulator running in `<= 2–10s`.
   - Drives rapid `propose -> probe -> keep/revert` iterations with fixed inputs, pinned seeds, and zero network/UI jitter.
2. **Clean-Room Anti-Drift Verifier:**
   - Full real-world test, schema/parity, and integration suite executed out-of-band on surviving candidates.
   - **Isolation rule:** Never share proxy fixtures, shortcuts, mocked caches, or relaxed tolerances with the yardstick.
3. **Promotion & Negative-Knowledge Rule:**
   - Promote a change only when it improves the yardstick **and** passes the clean-room verifier with zero invariant regressions.
   - Log rejected/reverted candidates via `wm-sim log` so future loops do not replay falsified hypotheses.
