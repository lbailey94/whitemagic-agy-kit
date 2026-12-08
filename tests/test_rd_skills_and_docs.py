"""Tests for Dec 8 R&D skill pack, mcpfs/context-hygiene memo, and README upgrades."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_PATH = REPO_ROOT / "plugin" / "skills" / "ambition-and-optimization" / "SKILL.md"
MEMO_PATH = REPO_ROOT / "docs" / "MCPFS_AND_CONTEXT_HYGIENE_MEMO.md"
README_PATH = REPO_ROOT / "README.md"

BANNED_POLICY_TERMS = (
    "claude-",
    "anthropic",
    "corrigibility",
    "lightcone",
    "lesswrong",
    "effective altruism",
)


def _parse_frontmatter(md_text: str) -> tuple[dict, str]:
    match = re.match(r"^---\n(.*?)\n---\n(.*)$", md_text, flags=re.DOTALL)
    assert match, "SKILL.md must begin with valid YAML frontmatter delimited by ---"
    meta = yaml.safe_load(match.group(1))
    assert isinstance(meta, dict), "YAML frontmatter must parse to a mapping"
    return meta, match.group(2)


def _extract_dec8_readme_section(readme_text: str) -> str:
    match = re.search(
        r"^## Dec 8 Hardening & R&D Upgrades\n(.*?)(?=\n---|\n## |\Z)",
        readme_text,
        flags=re.DOTALL | re.MULTILINE,
    )
    assert match, "README.md must contain '## Dec 8 Hardening & R&D Upgrades' section"
    return match.group(0)


def test_ambition_and_optimization_skill_contract() -> None:
    assert SKILL_PATH.is_file(), f"Missing skill file: {SKILL_PATH}"
    text = SKILL_PATH.read_text(encoding="utf-8")
    meta, body = _parse_frontmatter(text)

    assert meta.get("name") == "ambition-and-optimization"
    desc = meta.get("description")
    assert isinstance(desc, str) and len(desc.strip()) > 0
    assert len(desc.strip()) <= 220, f"Skill description exceeds 220 chars: {len(desc.strip())}"

    for required in (
        "/ambition",
        "/be-delusional",
        "/move-37",
        "DuoDiscover",
        "Adversarial Kill Log",
        "yardstick",
    ):
        assert required in body, f"Missing '{required}' in {SKILL_PATH}"


def test_mcpfs_and_context_hygiene_memo_coverage() -> None:
    assert MEMO_PATH.is_file(), f"Missing memo file: {MEMO_PATH}"
    text = MEMO_PATH.read_text(encoding="utf-8")
    for required in ("mcpfs", "NOOA", "FreeHand", "Lakshmi"):
        assert required in text, f"Missing '{required}' in {MEMO_PATH}"
    assert "vitals.json" in text
    assert "Crystal Waterfall" in text


def test_readme_dec8_upgrades_section() -> None:
    assert README_PATH.is_file()
    text = README_PATH.read_text(encoding="utf-8")
    section = _extract_dec8_readme_section(text)
    for required in (
        "AGY_ENABLE_SHARED_SERVER=1",
        "bin/wm-shared-server",
        "bin/wm-compress-audit",
        "ambition-and-optimization",
        "git pull && ./install.sh --hosts agy",
        "serial-call",
    ):
        assert required.lower() in section.lower(), f"Missing '{required}' in README Dec 8 section"


def test_zero_banned_policy_terms_in_new_and_edited_content() -> None:
    skill_text = SKILL_PATH.read_text(encoding="utf-8").lower()
    memo_text = MEMO_PATH.read_text(encoding="utf-8").lower()
    readme_dec8 = _extract_dec8_readme_section(README_PATH.read_text(encoding="utf-8")).lower()
    readme_full = README_PATH.read_text(encoding="utf-8").lower()

    for label, content in (
        ("SKILL.md", skill_text),
        ("MCPFS_AND_CONTEXT_HYGIENE_MEMO.md", memo_text),
        ("README.md (Dec 8 section)", readme_dec8),
    ):
        for term in BANNED_POLICY_TERMS:
            assert term not in content, f"Banned policy term '{term}' found in {label}"

    for term in tuple(t for t in BANNED_POLICY_TERMS if t != "anthropic"):
        assert term not in readme_full, f"Banned policy term '{term}' found in README.md"
