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
