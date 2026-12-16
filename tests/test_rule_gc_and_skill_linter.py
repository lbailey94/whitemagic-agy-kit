"""Tests for #267 Rule-Bloat TTL/Pruning GC & #154 4-Bucket Skill Linter in bin/wm-sim."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import subprocess
import sys
import tempfile
from pathlib import Path

KIT = Path(__file__).resolve().parent.parent
WM_SIM_PATH = KIT / "bin" / "wm-sim"
REPO_SKILLS_DIR = KIT / "plugin" / "skills"


def _load_wm_sim():
    loader = importlib.machinery.SourceFileLoader("wm_sim_mod", str(WM_SIM_PATH))
    spec = importlib.util.spec_from_loader("wm_sim_mod", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def test_rule_bloat_gc_prevents_monotonic_growth_across_10_rsi_cycles() -> None:
    wm_sim = _load_wm_sim()

    # Start with 2 pinned core rules; simulate 10 RSI cycles each proposing 6 new rules
    # (including duplicates, superseded rules, and unpinned ephemeral rules).
    active: list[dict] = [
        {
            "rule_id": "core-1",
            "text": "## Core Safety\n- Never push without explicit approval.",
            "clean_text": "Core Safety Never push without explicit approval.",
            "bytes": 62,
            "cycle": 0,
            "ttl_cycles": None,
            "supersedes": [],
            "pinned": True,
            "priority": 10.0,
        },
        {
            "rule_id": "core-2",
            "text": "## Core Tests\n- Run pytest before committing.",
            "clean_text": "Core Tests Run pytest before committing.",
            "bytes": 52,
            "cycle": 0,
            "ttl_cycles": None,
            "supersedes": [],
            "pinned": True,
            "priority": 10.0,
        },
    ]

    max_rules_cap = 12
    max_bytes_cap = 2_400
    counts_per_cycle: list[int] = []
    bytes_per_cycle: list[int] = []

    for cycle in range(1, 11):
        # Propose 6 candidate rules in this RSI cycle
        for j in range(6):
            rid = f"rsi-c{cycle}-{j}"
            supersedes = [f"rsi-c{cycle - 1}-0"] if (cycle > 1 and j == 0) else []
            if j == 1:
                # Deliberate duplicate text of an earlier rule
                body = f"## Rule Batch\n- Always batch search queries in cycle pattern alpha."
            else:
                body = (
                    f"## Rule {rid}\n- Heuristic {cycle}.{j}: verify deterministic step "
                    f"bounds and cache alignment token_{cycle}_{j}."
                )
            active.append(
                {
                    "rule_id": rid,
                    "text": body,
                    "clean_text": body,
                    "bytes": len(body.encode("utf-8")),
                    "cycle": cycle,
                    "ttl_cycles": 2,
                    "supersedes": supersedes,
                    "pinned": False,
                    "priority": 1.0 + (0.5 if j == 0 else 0.0),
                }
            )

        res = wm_sim.gc_rule_records(
            active,
            always_on_max_bytes=max_bytes_cap,
            max_rules=max_rules_cap,
            default_ttl_cycles=2,
            current_cycle=cycle,
        )
        active = res["kept"]
        counts_per_cycle.append(res["kept_count"])
        bytes_per_cycle.append(res["kept_bytes"])

        assert res["kept_count"] <= max_rules_cap
        assert res["kept_bytes"] <= max_bytes_cap
        kept_ids = {r["rule_id"] for r in active}
        assert {"core-1", "core-2"} <= kept_ids

    # Total proposed was 2 + 60 = 62 rules; GC keeps count strictly bounded (0 monotonic bloat)
    assert max(counts_per_cycle) <= max_rules_cap
    assert max(bytes_per_cycle) <= max_bytes_cap
    assert counts_per_cycle[-1] <= max_rules_cap


def test_gc_rules_cli_dry_run_vs_apply() -> None:
    with tempfile.TemporaryDirectory(prefix="wm-sim-gc-") as tmp:
        rdir = Path(tmp) / "rules"
        rdir.mkdir()
        rules_md = rdir / "rsi_rules.md"
        rules_md.write_text(
            "## Keep Pinned\n<!-- rule-id: pin-1 pinned: true cycle: 0 -->\n- Keep invariant.\n\n"
            "## Old Expired\n<!-- rule-id: old-1 cycle: 0 ttl-cycles: 2 -->\n- Stale heuristic one.\n\n"
            "## Superseded\n<!-- rule-id: old-2 cycle: 4 -->\n- Legacy check alpha.\n\n"
            "## Fresh Replacement\n<!-- rule-id: new-2 cycle: 5 supersedes: old-2 -->\n- Upgraded check beta.\n",
            encoding="utf-8",
        )
        before_txt = rules_md.read_text(encoding="utf-8")

        # Default dry-run MUST NOT modify files on disk
        dry = subprocess.run(
            [sys.executable, str(WM_SIM_PATH), "gc-rules", "--rules-dir", str(rdir), "--cycle", "5", "--json"],
            capture_output=True,
            text=True,
            check=True,
        )
        dry_json = json.loads(dry.stdout)
        assert dry_json["dry_run"] is True
        assert dry_json["pruned_count"] == 2
        assert dry_json["pruned_by_reason"]["ttl_expired"] == 1
        assert dry_json["pruned_by_reason"]["superseded"] == 1
        assert rules_md.read_text(encoding="utf-8") == before_txt

        # With --apply, pruned rules are removed cleanly
        app = subprocess.run(
            [sys.executable, str(WM_SIM_PATH), "gc-rules", "--rules-dir", str(rdir), "--cycle", "5", "--apply", "--json"],
            capture_output=True,
            text=True,
            check=True,
        )
        app_json = json.loads(app.stdout)
        assert app_json["dry_run"] is False
        after_txt = rules_md.read_text(encoding="utf-8")
        assert "pin-1" in after_txt
        assert "new-2" in after_txt
        assert "old-1" not in after_txt
        assert "## Superseded" not in after_txt
        assert "Legacy check alpha" not in after_txt


def test_4bucket_skill_linter_passes_on_repo_plugin_skills() -> None:
    proc = subprocess.run(
        [sys.executable, str(WM_SIM_PATH), "lint-skills", "--skills-dir", str(REPO_SKILLS_DIR), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    rep = json.loads(proc.stdout)
    assert rep["ok"] is True
    assert rep["total"] >= 11
    assert rep["bucket_counts"]["stale_unused"] == 0
    assert rep["bucket_counts"]["bloated_overlap"] == 0
    assert (
        rep["bucket_counts"]["core_procedural"] + rep["bucket_counts"]["domain_reference"]
        == rep["total"]
    )


def test_4bucket_skill_linter_catches_bloated_stale_and_duplicate_fixtures() -> None:
    with tempfile.TemporaryDirectory(prefix="wm-sim-lint-") as tmp:
        sdir = Path(tmp) / "skills"
        sdir.mkdir()

        # 1. core_procedural (valid)
        p_ok = sdir / "fast-triage"
        p_ok.mkdir()
        (p_ok / "SKILL.md").write_text(
            "---\nname: fast-triage\ndescription: Run fast CLI triage sweep.\n---\n"
            "# Fast Triage\n## Usage\n```bash\nwm-triage\n```\n",
            encoding="utf-8",
        )

        # 2. domain_reference (valid)
        p_ref = sdir / "gpu-ceilings"
        p_ref.mkdir()
        (p_ref / "SKILL.md").write_text(
            "---\nname: gpu-ceilings\ndescription: Reference memory bandwidth ceilings.\n---\n"
            "# Ceilings\nBandwidth formula table.\n",
            encoding="utf-8",
        )

        # 3. stale_unused (dangling ref + deprecated status)
        p_stale = sdir / "old-helper"
        p_stale.mkdir()
        (p_stale / "SKILL.md").write_text(
            "---\nname: old-helper\ndescription: Deprecated helper.\nstatus: deprecated\n---\n"
            "See [missing](./scripts/missing.py).\n",
            encoding="utf-8",
        )

        # 4. bloated_overlap (description > cap + >200 body lines)
        p_bloat = sdir / "giant-skill"
        p_bloat.mkdir()
        long_desc = "x" * 350
        long_body = "\n".join(f"line {i}" for i in range(215))
        (p_bloat / "SKILL.md").write_text(
            f"---\nname: giant-skill\ndescription: {long_desc}\n---\n{long_body}\n",
            encoding="utf-8",
        )

        # 5 & 6. duplicate overlap pair
        dup_body = (
            "---\nname: dup-alpha\ndescription: Coordinate swarm workers with shared codemap and verifier gates.\n---\n"
            "# Swarm\nUse wm-swarm-boot and hydrogen-builder with disjoint paths.\n"
        )
        (sdir / "dup-alpha").mkdir()
        (sdir / "dup-alpha" / "SKILL.md").write_text(dup_body, encoding="utf-8")
        (sdir / "dup-beta").mkdir()
        (sdir / "dup-beta" / "SKILL.md").write_text(
            dup_body.replace("name: dup-alpha", "name: dup-beta"), encoding="utf-8"
        )

        proc = subprocess.run(
            [sys.executable, str(WM_SIM_PATH), "lint-skills", "--skills-dir", str(sdir), "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 1
        rep = json.loads(proc.stdout)
        assert rep["ok"] is False
        buckets = {s["name"]: s["bucket"] for s in rep["skills"]}
        assert buckets["fast-triage"] == "core_procedural"
        assert buckets["gpu-ceilings"] == "domain_reference"
        assert buckets["old-helper"] == "stale_unused"
        assert buckets["giant-skill"] == "bloated_overlap"
        assert buckets["dup-alpha"] == "bloated_overlap"
        assert buckets["dup-beta"] == "bloated_overlap"
        assert len(rep["overlaps"]) == 1
