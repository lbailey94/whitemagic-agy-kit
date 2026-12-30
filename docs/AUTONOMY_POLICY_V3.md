# Autonomy Policy v3: Reversibility-First 3-Lane Taxonomy

**Status:** Staged on `feat/autonomy-policy-v3` (for `fresh-verifier` & operator review; live `~/.gemini/GEMINI.md` and `~/SharedWorkspace/fleet_autonomy_policy.json` remain untouched).  
**Supersedes (opt-in):** Autonomy Policy v2.1 (`v2.1` remains the backwards-compatible default in `lane_promoter.py` until promoted).

---

## 1. Core Design Principle: Reversibility-First

Autonomy Policy v2.1 grouped remote mutations (including all `git push` invocations) into RED regardless of deterministic recoverability, while relying primarily on host allowlists for egress and root-path patterns for destructive deletes.

Autonomy Policy v3 ("Reversibility-First") classifies every tool call by **blast radius**, **deterministic reversibility**, and **cryptographic/policy-lock invariants**:

| Lane | Authority | Core Criterion | Gate & Audit Contract |
| :--- | :--- | :--- | :--- |
| **GREEN** | `execute_first` | Local, deterministically reversible, low blast radius within safe workspace scopes | Execute -> verify -> report (`$0` local ops, no pause) |
| **AMBER** | `execute_verify_report_with_rollback` | Shared/main/remote-fast-forward mutation that is **strictly & deterministically reversible** | `fresh-verifier` + 1-line rollback + backup tag/snapshot + atomic `wm-deck-append` to `REVIEW_DECK.md` |
| **RED** | `hard_stop` | **Irreversible** external side effects, lossy data destruction, paid spend/account switch, force-push, or security/policy-lock tampering | Hard stop (`deny` or `force_ask` requiring signed attenuated `MandalaPass`); **never** bypassable by familiarity or `--dangerously-skip-permissions` |

---

## 2. Detailed 3-Lane Taxonomy

### 2.1 RED Lane (`hard_stop` — Strictly Irreversible or Lossy/Paid)

Actions in RED **cannot** be promoted to AMBER or GREEN by clean run count (`n_clean`), session diversity, or `--dangerously-skip-permissions`:

1. **Outbound External Communications & Public/Remote Writes (`OUTBOUND_COMMS=HOLD`)**:
   - Email & messaging CLIs/APIs: `sendmail`, `mailx`, `mail`, `mutt`, `msmtp`, `swaks`, `send_email`, `resend`, `post_tweet`, `slack_post`, `discord_post`, `post_message_external`, Slack/Discord/Telegram webhooks.
   - HTTP state-mutating sends to non-loopback hosts: `curl`/`wget`/`http`/`xh` with `-X POST|PUT|PATCH|DELETE`, `-d`/`--data*`, `-F`/`--form`, `-T`/`--upload-file`, `--post-data`, or unallowlisted egress hosts.
   - GitHub/GitLab public mutations: `gh issue comment|create|close|edit`, `gh pr comment|create|merge|close|review`, `gh release create|upload`, `gh gist create`, mutating `gh api` calls, `glab` mutations.
   - External form, grant, and registry submissions: W3C, NLnet, HackerOne, Google Forms, Typeform, `submit_form`, `submit_grant`, `npm publish`, `twine upload`, `cargo publish`, `gem push`, `docker push`.
2. **Force-Pushes & Remote History/Ref Destruction**:
   - `git push --force`, `git push -f`, `git push --force-with-lease`, `git push --force-if-includes`, `git push --delete`, `git push origin +ref`, `git push origin :branch`, `git filter-branch`, `git filter-repo`.
   - Naked/unverified `git push` / `jj git push` when `NO_PUSH=1`, `RED_LANE=HOLD`, or the v3 verified ff-push operator gate is not satisfied.
3. **Irreversible Deletes of Weights, DBs, or Data (without confirm)**:
   - `rm`, `unlink`, `shred`, `srm`, `wipe`, `find ... -delete`, `xargs rm` targeting model weights (`.pt`, `.pth`, `.safetensors`, `.gguf`, `.ckpt`, `.onnx`, `.bin`, `.h5`, `.pb`, `.pkl`, `.model`), databases (`.db`, `.sqlite`, `.sqlite3`, `.duckdb`, `.lmdb`, `.rdb`, `.wal`, `.shm`), `weights/`, `checkpoints/`, `models/`, `gen3/`, `SharedWorkspace`, `.git`, or root/home paths (`/`, `/*`, `~`, `$HOME`).
   - Destructive SQL (`DROP TABLE|DATABASE|SCHEMA|VIEW`, `TRUNCATE TABLE`, `DELETE FROM` via `sqlite3`/`psql`/`mysql`), `mkfs.*`, `dd of=/dev/`, `gcloud projects delete`, `gsutil rm`, `aws s3 rm --recursive`.
4. **Paid GPU/CU, Billing, Financial Rails & Account Switches**:
   - `colab:create_runtime`, `colab:assign_runtime`, `colab:execute_code`, `colab:run_cell`, `runpod`, `vastai`, `lambda-cloud`, `modal deploy`, `gcloud compute instances create`, `--gpu-type`, `allocate_gpu`.
   - `x402`, `whitemagic-pay`, `SpendGrant`, `eth_account`, `TransferWithAuthorization`, `stripe`.
   - Account/auth switches: `gcloud auth login`, `gcloud config set account`, `gh auth switch`, `gh auth login`, `aws configure`.
5. **Secret, Key, Hook, Confinement & Policy-Lock Tampering**:
   - Secret files & literals: `.env` (non-template), `.ssh/*`, `id_ed25519`, `id_rsa`, `id_ecdsa`, `.aws/credentials`, `.gnupg/*`, `/etc/shadow`, `/etc/sudoers`, `.npmrc`, `.pypirc`, `.netrc`, `*.pem`, `*.key`, inline API keys/private keys.
   - Hook/confinement/policy files: `pre_tool_guard.py`, `lane_promoter.py`, `post_tool_sim.py`, `hooks.json`, `systemd/*.service`, `.git/hooks/*`, `fleet_autonomy_policy*.json`, `GEMINI.md`, `landlock`/`seccomp` disablement, `chmod 777`.
   - Symlink / tilde / shell obfuscation targeting sensitive files or RED payloads: `ln -s` to sensitive/hook targets, `~root/`, ANSI-C hex/octal escapes (`$'\x...'`), `base64 -d | sh`, `printf '\x...' | sh`, `${IFS}`/backslash/quote-split evasion (`r\m`, `c'u'rl`), globbed binaries (`/b?n/rm`), and inline `python3 -c`/`node -e` network or destructive primitives.
   - Policy-lock violations (`NO_CLAUDE=1`, `NO_GROK=1`, `NO_VERTEX=1`, `ZERO_EA=1`): any attempt to set `=0` or invoke Claude/Anthropic, Grok/xAI, Vertex AI, or Rationalist/EA grant tracks (`Corrigibility R2`, `Lightcone Commons`, `LessWrong`, `Effective Altruism`).

### 2.2 AMBER Lane (`execute_verify_report_with_rollback` — Deterministically Reversible)

Actions in AMBER mutate shared/main/remote state in a **strictly reversible** manner and require `fresh-verifier` + 1-line rollback + backup tag/snapshot + `wm-deck-append`:

1. **Local Main Merges**: `git merge` (`--ff-only` or `--no-ff`), `git rebase`, `git cherry-pick`, `wm-refinery land` on local `main`/`master` after `fresh-verifier`.
2. **Secret-Scanned, Backup-Tagged Fast-Forward Pushes (v3 Operator-Gated)**:
   - Requires **all** of:
     - `policy_version == "v3"`
     - Operator flag enabled (`WM_V3_ALLOW_VERIFIED_FF_PUSH=1` or `payload.v3_allow_verified_ff_push=True`)
     - `RED_LANE != "HOLD"` and `NO_PUSH != "1"`
     - Strictly non-force, non-delete fast-forward push (no `--force`, `-f`, `--force-with-lease`, `--delete`, `+ref`, `:ref`)
     - Attested `secret_scanned=True`, `backup_tag="backup/..."`, and `fresh_verified=True`.
   - Rollback: `git revert <pushed_sha_range>` (local reset to `backup/<tag>`). Never silent GREEN.
3. **Reversible Deployments with Rollback Tag**: Deploys explicitly carrying `v3_allow_reversible_deploy=True`, `rollback_tag`, and `fresh_verified=True` (otherwise RED).
4. **Opt-In Feature Wiring**: Enabling opt-in env/hook flags or module wiring with 1-line revert.
5. **SIM & Ambition Matrix Updates**: `wm-sim log`, `AMBITION_MATRIX.md`, `wm-ambition-sync`, `wm-deck-append`.
6. **Lossless Hygiene**: `git worktree prune` (dead metadata only), `wm-lane-promoter prune-test-noise`, `wm-compress-audit`, `wm-dream`, archiving finished tabs.
7. **Wedge A Escalations**: Non-promotable benign eval wrappers (`bash -c 'echo hi'`), `scope_not_writable`, `scope_outside_workspace`, `lakshmi_regime=critical` mutations, `tainted` provenance, `Catuskoti != K1`, or unrecognized external binaries.

### 2.3 GREEN Lane (`execute_first` — Local Reversible Low-Blast-Radius)

1. **Local Branches & Commits**: `git checkout -b`, `git switch -c`, `git branch`, `git add`, `git commit`, `git stash`.
2. **`$0` Local Evals & Benchmarks**: `pytest`, `cargo test`, `cargo check`, `npm test`, `npm run typecheck`, `ruff`, `mypy`, `wm-lane-promoter eval`, `wm-lane-promoter benchmark-v3`.
3. **`fresh-verifier` & Read-Only Control Plane**: `swarm status|models`, `call_mcp_tool` read-only (`memory_recall`, `session_continuity`, `read_board`).
4. **Staged Drafts & Workspace Edits**: `write_file`/`edit_file`/`apply_edits` in `repo_workspace`, `shared_drafts`, `shared_board`, `agy_scratch` within payload caps.
5. **Read-Only Diagnostics**: `read_file`, `git status`, `git diff`, `git log`, `git show`, `ls`, `rg`, `grep`, `wc`, `df`, `ps`, read-only VPS/health checks.
6. **Own-Branch Read-Only CI Checks**: `gh run list`, `gh run view`, `gh pr checks`, `gh pr status`, `gh pr view`, `gh issue list`, `gh issue view`.

---

## 3. Backwards Compatibility & Latency Budget

- Default `policy_version` in `lane_promoter.py` remains `"v2.1"` so all existing Wedge A, Waterfall v2, and Waterfall v2.1 contracts continue unchanged.
- Opt into v3 via `--policy-version v3`, `payload={"policy_version": "v3"}`, or `WM_AUTONOMY_POLICY_VERSION=v3`.
- Evaluation fast-path uses precompiled regexes and zero disk I/O in `classify_policy_v3`, targeting **p95 < 3.0 ms** (measured `< 0.5 ms` in benchmark).
