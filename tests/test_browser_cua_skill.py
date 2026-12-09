"""Regression tests for browser-cua-routing SKILL.md fast-path and 2FA checklist."""
from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_PATH = REPO_ROOT / "plugin" / "skills" / "browser-cua-routing" / "SKILL.md"


def test_browser_cua_routing_skill_contract() -> None:
    text = SKILL_PATH.read_text(encoding="utf-8")
    m = re.match(r"^---\n(.*?)\n---\n(.*)$", text, flags=re.DOTALL)
    assert m, "SKILL.md must have YAML frontmatter"
    meta = yaml.safe_load(m.group(1))
    assert meta["name"] == "browser-cua-routing"
    desc = meta["description"].strip()
    assert 0 < len(desc) <= 220

    body = m.group(2)
    for req in (
        "Interactive-Auth IDE Browser Fast-Path",
        "hackerone.com",
        "zerodayinitiative.com",
        "npmjs.com",
        "mzl.la",
        "flash",
        "Single-Pass DOM Extraction + Field-Editability Pre-Check",
        "Publishing & 2FA Resilience Checklist",
        "whitemagic-mcp",
        "OIDC Trusted Publishing",
    ):
        assert req in body, f"Missing {req!r} in browser-cua-routing/SKILL.md"

    lowered = text.lower()
    for banned in ("claude-", "corrigibility", "lightcone", "lesswrong", "effective altruism"):
        assert banned not in lowered
