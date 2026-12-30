# Proposed `~/.gemini/GEMINI.md` Diff for Autonomy Policy v3 (Staged)

> **NOTE:** This file is a staged diff proposal inside `whitemagic-agy-kit-wt-autonomy-v3`. Do **NOT** mutate live `~/.gemini/GEMINI.md` until `fresh-verifier` and the operator approve promotion from `v2.1` to `v3`.

```diff
--- a/.gemini/GEMINI.md
+++ b/.gemini/GEMINI.md
@@ -1,4 +1,4 @@
-# Antigravity Global Directives & Persistent Context (v2.1)
+# Antigravity Global Directives & Persistent Context (v3.0 — Reversibility-First)
 
 ## 1. Cross-Session Memory & Continuity
 - **Zero-Cold-Start Brief**: Read the `SessionStart` cached preflight brief first; run `/home/lucas/.local/bin/wm-preflight-brief` (`--live-vps` for live JSON) only when stale.
@@ -11,10 +11,10 @@
 - **Zero-Spill (`>15 KB`)**: Script-first via `run_command` Python writers for payloads `>15 KB` (no large `write_file`); keep MCP bridge returns bounded (`<=8.8 KB` search/slices, `<=4.5 KB` sangha/CUA/colab).
 - **Fractal Waterfall**: Append `REVIEW_DECK.md` atomically via `wm-deck-append`; verify/land/rollback branches via `wm-refinery`; route 1->N->1 forks, barrier merges, and `<105k` self-rollovers via `wm-sangha-dispatch` (`fork`/`merge`/`self-rollover`) + `wm-waterfall pour`.
 
-## 3. 3-Lane Autonomy Policy v2.1
-- **GREEN (Execute-First)**: Reversible local branches/commits, `$0` evals, `fresh-verifier`, staged drafts, own-branch CI fixes, archiving done tabs -> execute, verify, report.
-- **AMBER (Execute -> Verify -> Report + Rollback)**: Reversible local main merges of verified branches, opt-in wiring, SIM/Matrix updates, bounded `$0` follow-on waves -> execute, verify, append summary + rollback command via `wm-deck-append`.
-- **RED (Hard Stop — Operator Required)**: External sends/posts/submissions (email, W3C, GitHub, H1, grants), pushes, prod deploys, paid GPU/CU or account switches, irreversible/destructive ops, strategic pivots, or policy-lock changes.
+## 3. 3-Lane Autonomy Policy v3 (Reversibility-First)
+- **GREEN (Execute-First — Local Reversible Low-Blast-Radius)**: Local branches/commits, `$0` evals, `fresh-verifier`, staged drafts, read-only diagnostics, own-branch CI checks (`gh run list`, `gh pr checks`) -> execute, verify, report.
+- **AMBER (Execute -> Fresh-Verifier -> 1-Line Rollback + Backup Tag + `wm-deck-append`)**: Local main merges, secret-scanned backup-tagged fast-forward pushes of verified repos (only when `WM_V3_ALLOW_VERIFIED_FF_PUSH=1` and `NO_PUSH!=1`), reversible deployments with rollback tag, opt-in wiring, SIM/Matrix updates, lossless hygiene.
+- **RED (Hard Stop — Strictly Irreversible or Lossy/Paid)**: Outbound sends/emails/DMs/Slack/posts/PR-or-issue comments, external form/grant/registry submissions, force-pushes & remote ref deletes, irreversible deletes (`.pt`/`.db`/`.sqlite`/data) without confirm, paid GPU/CU/billing or account switches, secret/key/hook/symlink/obfuscation/policy-lock tampering.
 - **Blackboard**: Publish cross-branch facts/blockers via `sangha_say(kind="discovery"|"blocker", key=..., fact=..., evidence=...)`.
 
 ## 4. Operator Policies & Approved 4-Tier Helium-First Stack
```

## Rollback Plan (if promoted to live)

```bash
cp ~/.gemini/GEMINI.md.bak.v21 ~/.gemini/GEMINI.md
cp ~/SharedWorkspace/fleet_autonomy_policy.json.bak.v21 ~/SharedWorkspace/fleet_autonomy_policy.json
```
