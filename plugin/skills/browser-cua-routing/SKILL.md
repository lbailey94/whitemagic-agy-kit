---
name: browser-cua-routing
description: CUA-first 3-tier browser routing hierarchy (Firecrawl/extract -> CUA delta+batch/@e1 -> fresh-subagent vision/webview) to avoid +7-12k tok/step screenshot bloat and ~50x browser turn latency.
---

# Browser CUA-First Routing (`browser-cua-routing`)

Route every web/browser task to the **lowest tier that solves it**. Serial screenshot loops (`webview_browser` / inline PNG reads) add `+7–12k` tokens/step and trigger Gemini 4 prompt-cache cliffs.

## 3-Tier Browser Hierarchy

### Tier 0 — Zero-Screenshot Read (1 turn, 0 vision tokens)
- **Use for:** docs, articles, API references, changelogs, static pages, or turning web specs into repo markdown.
- **Tools:**
  - `firecrawl_scrape(url=..., onlyMainContent=true)`
  - `cua_dispatch(action="extract", url=...)`
  - `wm-page-to-spec <url|file> [--edict]` -> generates `specs/<slug>.md` (+ optional `edict.yaml` stub) at **0 LLM tokens**.

### Tier 1 — Adaptive Delta + Batched DOM (~50x faster than screenshots)
- **Use for:** interactive web apps, forms, dashboards, tables, SPA navigation, and authenticated flows.
- **Tools:**
  - Observe compactly: `cua_dispatch(action="observe", mode="delta")` (`<1.5 KB` diff) instead of full DOM dumps or screenshots.
  - Batch DOM actions in one call via Shadow-DOM `@e1` refs:
    `cua_dispatch(action="act", params={"steps": [{"op": "type", "ref": "@e3", "text": "..."}, {"op": "click", "ref": "@e7"}]})`
  - Reuse or mint UI Crystals for recurring sites so future runs skip DOM rediscovery:
    `cua_dispatch(action="crystal", op="list"|"mint"|"heal", crystal="<slug>")`

### Tier 2 — Visual QA / Canvas (Strict Fresh-Subagent Isolation)
- **Use for:** Canvas, WebGL, pixel-layout QA, charts, or non-DOM visual verification only.
- **Tools:** `cua_dispatch(action="vision", op="analyze"|"ocr")` or `webview_browser`.
- **Hard Guardrail:** **NEVER** invoke `webview_browser` inside a `>120k` Neon parent, `>=180k` context, or Lakshmi `stressed`/`critical` regime (`PreToolUse` Lakshmi Browser Guard denies it). Delegate Tier-2 visual inspection to a fresh `<60k` subagent returning text-only findings + coordinates.

## High-Context Discipline
- Never burn a solo `update_steps` turn at `>=100k` context; always batch `update_steps` in parallel with work tools (`read_file`, `apply_edits`, `run_checks`, `cua_dispatch`).

## Headless / `wm-sangha-dispatch` Routing & Multi-Session Isolation
- **NEVER** call `webview_browser` or `invoke_subagent(TypeName="browser")` from headless, CLI, swarm, or `wm-sangha-dispatch`-spawned sessions — `PreToolUse` Headless Browser Guard denies them (`HUB_WINDOW_REQUIRED`, override: `WM_ALLOW_WEBVIEW_HEADLESS=1`).
- **Multi-Session Profile Isolation:** Before starting or navigating, run `cua_dispatch(action="status")` to inspect active `daemons`. Always pass an explicit `profile` (or `headless=True`) for your own workflow so you **never** attach to or stomp another session's browser profile:
  - `profile="protonmail"` for ProtonMail Primary triage (`protonmail-primary` crystal, `DISPLAY=:1`).
  - `profile="cybersec-ops"` for HackerOne / ZDI / GoodGrants / Mozilla triage (`hackerone-zdi-triage` crystal, `DISPLAY=:1`).
  - Ephemeral / scratch research: use `headless=True` with a dedicated `profile` slug (or omit persistent profile).
- For cold-start inbox awareness without launching a browser, prefer the atomic local caches:
  - `~/.local/state/whitemagic/inbox-cache.json` (Resend 48h)
  - `~/.local/state/whitemagic/proton-cache.json` (ProtonMail Primary unread, populated read-only via `wm-cua-proton-sweep`).

## Kekkai Read-Only Portal Lock & `OPERATOR_HANDOFF_REQUIRED`
- **Protected Read-Only Portal Domains:** `mail.proton.me`, `hackerone.com`, `www.zerodayinitiative.com`, `zerodayinitiative.com`, `app.goodgrants.com`, `fellowships.mozillafoundation.org`.
  - Read-only actions (`observe`, `extract`, `scroll`, `hover`, `wait_for`, `tabs`, non-mutating open/filter/read clicks) are **allowed**.
  - Mutating actions (`send`, `reply`, `reply all`, `forward`, `delete`, `trash`, `archive`, `move to trash`, `mark as spam`, `new message`, `compose`, `submit`, `post comment`, `close report`, `withdraw`, `save changes`, `confirm submit`, `upload`, or `Enter` submit inside compose/comment fields) are **hard-blocked** with HTTP `403` (`reason: "kekkai-readonly-portal-lock"`, `handoffStatus: "OPERATOR_HANDOFF_REQUIRED"`) unless `allowMutate: true` is explicitly passed.
- **Auth / 2FA / KYC Handoff Flow:**
  - Landing on or targeting `account.proton.me`, `mail.proton.me/login`, `hackerone.com/users/sign_in`, `zerodayinitiative.com/portal/login`, `app.goodgrants.com/login` (plus 2FA/Veriff/CAPTCHA/payment routes) immediately triggers `operatorRequired: true` (`handoffStatus: "OPERATOR_HANDOFF_REQUIRED"`).
  - Never attempt login/2FA/CAPTCHA automation. Instruct the operator to complete login/2FA or red-lane actions interactively in Brave on `DISPLAY=:1`, then call `cua_dispatch(action="handoff", op="resume")`.

## UI Crystals (`wm.cua.crystal/1.0`)
- `protonmail-primary` (`~/.local/share/whitemagic/cua/crystals/protonmail-primary.json`) — `mail.proton.me` Primary tab, Unread pill, message rows/body, `readonly_default: true`.
- `hackerone-zdi-triage` (`~/.local/share/whitemagic/cua/crystals/hackerone-zdi-triage.json`) — HackerOne reports (`Needs more info`, `Affected URL`, `Affected Version(s)`, attachments) & ZDI `my_cases` rows, `readonly_default: true`.
