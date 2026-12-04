#!/usr/bin/env python3
"""Tests for GEM_BRIEF_03 Workstream B: Typed Code Mode Runner & Waterfall v3."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest

KIT = Path(__file__).resolve().parents[1]
CODEMODE_PY = KIT / "tools" / "wm-codemode" / "wm_codemode.py"
CODEMODE_BIN = Path.home() / ".local" / "bin" / "wm-codemode"
WATERFALL_BIN = KIT / "bin" / "wm-waterfall"
LOCAL_WATERFALL_BIN = Path.home() / ".local" / "bin" / "wm-waterfall"


def _load_module(name: str, path: Path):
    loader = SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


cm = _load_module("wm_codemode_mod", CODEMODE_PY)
wf = _load_module("wm_waterfall_v3_mod", WATERFALL_BIN)


# ---------------------------------------------------------------------------
# 1. Typed Code Mode AST Security Sandbox & Real Binary Execution
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_script",
    [
        "import os\nemit('x', 1)",
        "from subprocess import run\nemit('x', 1)",
        "__import__('os').system('id')",
        "open('/etc/passwd').read()",
        "exec('x = 1')",
        "eval('1 + 1')",
        "x = ().__class__.__bases__[0].__subclasses__()",
        "x = graph.__class__.__dict__",
        "x = '{0.__class__}'.format(graph)",
        "def evil():\n    return 1\nemit('x', evil())",
        "while True:\n    pass",
        "getattr(graph, 'overview')",
    ],
)
def test_codemode_ast_security_blocks(bad_script: str) -> None:
    with pytest.raises(cm.CodeModeSecurityError):
        cm.run_codemode(bad_script, root=str(KIT))


def test_codemode_squeeze_denylist_blocks_destructive_ops() -> None:
    with pytest.raises(cm.CodeModeSecurityError):
        cm.run_codemode("squeeze.check('rm -rf /tmp/foo')", root=str(KIT))
    with pytest.raises(cm.CodeModeSecurityError):
        cm.run_codemode("squeeze.check('git status; rm -rf /')", root=str(KIT))
    with pytest.raises(cm.CodeModeSecurityError):
        cm.run_codemode("squeeze.check('git push origin main')", root=str(KIT))


def test_codemode_real_pipeline_and_8kb_bound() -> None:
    script = """
ov = graph.overview()
df = graph.defs("home_dir")
cl = graph.callers("home_dir", depth=2)
ce = graph.callees("home_dir")
im = graph.impact("home_dir")
sk = graph.skeleton("tools/wm-codegraph/src/main.rs")
sq = squeeze.check("git status -s")
rt = fleet.route("worker", 12000)
emit("pipeline", {
    "files": ov["files"],
    "defs": df["count"],
    "callers": cl["count"],
    "callees": ce["count"],
    "impacted_files": len(im["impacted_files"]),
    "skeleton_syms": sk["symbol_count"],
    "squeeze_ok": sq["ok"],
    "route_model": rt.get("model"),
})
"""
    res = cm.run_codemode(script, root=str(KIT))
    assert res["ok"] is True
    assert res["stats"]["client_calls"] == 8
    assert res["stats"]["output_bytes"] <= 8192
    p = res["emitted"]["pipeline"]
    assert p["files"] > 50
    assert p["defs"] >= 1
    assert p["callers"] >= 10
    assert p["impacted_files"] >= 1
    assert p["skeleton_syms"] >= 5
    assert p["squeeze_ok"] is True
    assert isinstance(p["route_model"], str) and len(p["route_model"]) > 0

    # Verify 8 KB output cap holds even when emitting huge payloads
    big_res = cm.run_codemode(
        "for i in range(40):\n    emit(f'k_{i}', 'X' * 1500)\n",
        root=str(KIT),
    )
    encoded = json.dumps(big_res["emitted"], separators=(",", ":")).encode("utf-8")
    assert len(encoded) <= 8192


def test_codemode_cli_symlink_and_benchmark_reduction() -> None:
    assert CODEMODE_BIN.is_symlink()
    assert CODEMODE_BIN.resolve() == CODEMODE_PY.resolve()

    proc = subprocess.run(
        [
            str(CODEMODE_BIN),
            "--root",
            str(KIT),
            "--script",
            "ov = graph.overview(); emit('files', ov['files'])",
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["emitted"]["files"] > 50

    bench = cm.run_benchmark(root=str(KIT), target="home_dir")
    assert bench["token_reduction_pct"] >= 30.0
    assert bench["wm_codemode"]["total_tokens"] < bench["mcp_multiturn"]["total_tokens"]


# ---------------------------------------------------------------------------
# 2. Waterfall v3: HKUST Unused-Lesson Pruning & NOOA Span Folding
# ---------------------------------------------------------------------------


def test_waterfall_sync_between_repo_and_local_bin() -> None:
    assert WATERFALL_BIN.read_bytes() == LOCAL_WATERFALL_BIN.read_bytes()


def test_waterfall_v3_prune_unused_preserves_pins_and_drops_noise(tmp_path: Path) -> None:
    wf_dir = tmp_path / "wf"
    raw_file_p1 = tmp_path / "raw_p1.md"
    raw_file_p2 = tmp_path / "raw_p2.md"

    raw_file_p1.write_text(
        "# Verbatim Handoff Crystal (CliffCompaction | source=conv1 | surface=cli)\n"
        "## Files Modified in Prior Session\n"
        "- `tools/wm-codemode/wm_codemode.py`\n"
        "- `/home/lucas/.gemini/antigravity/brain/abc/scratch/tmp_probe_1.py`\n",
        encoding="utf-8",
    )

    noisy_raw_p2 = (
        "# Verbatim Handoff Crystal (CliffCompaction | source=conv2 | surface=cli)\n"
        "- **Prior Session:** `conv2` (`cli`) | model=`gemini-4-hydrogen-high` | ctx=`95,000` tok\n\n"
        "## Verbatim Recent User Objectives\n"
        "- <USER_REQUEST> Verify Code Mode and Waterfall v3 </USER_REQUEST>\n\n"
        "## Files Modified in Prior Session\n"
        "- `tools/wm-codemode/wm_codemode.py`\n"
        "- `tools/wm-codemode/wm_codemode.py`\n"
        "- `/home/lucas/.gemini/antigravity/brain/abc/scratch/unused_helper_99.py`\n"
        "- `/home/lucas/.gemini/antigravity/brain/abc/scratch/kept_pinned_script.py`\n\n"
        "## Verbatim Latest Diagnostic Lines (Do Not Rephrase)\n"
        "- `Command exited with code 2.`\n"
        "- `Command exited with code 1.`\n"
        "- `## [FAIL (exit 1)] recent_chat (1311ms) | SyntaxError: unexpected character after line continuation character`\n"
        "- `## [FAIL (exit 1)] live_15m_pulse (760ms)`\n"
        "- `28: except ImportError:`\n\n"
        "`crystal_sha256=deadbeef1234 | est_tokens~180`\n"
    )
    raw_file_p2.write_text(noisy_raw_p2, encoding="utf-8")

    env = {
        **os.environ,
        "WM_WATERFALL_DIR": str(wf_dir),
        "WM_GANYING_DISABLE": "1",
        "WM_AGY_TELEMETRY": str(tmp_path / "telemetry.jsonl"),
        "WM_SIM_BIN": str(tmp_path / "no_sim"),
        "WM3_BIN": str(tmp_path / "no_wm3"),
    }

    # Pool 1: seed immutable pin, referenced artifact pin, one used lesson, one unused old lesson
    p1 = subprocess.run(
        [
            sys.executable,
            "-S",
            str(WATERFALL_BIN),
            "pour",
            "--track",
            "v3_prune_test",
            "--raw-file",
            str(raw_file_p1),
            "--pin",
            "immutable:CORE_INVARIANT=keep_forever_sha1234",
            "--pin",
            "versioned:ACTIVE_SCRATCH=kept_pinned_script.py",
            "--anti-pattern",
            "KEEP_CODEMODE=Always validate wm_codemode AST before exec",
            "--anti-pattern",
            "UNUSED_STALE=Old completely unrelated legacy browser quirk",
            "--next",
            "Inspect wm_codemode.py and kept_pinned_script.py",
            "--no-gen3",
            "--no-siblings",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
        check=False,
    )
    assert p1.returncode == 0, p1.stderr

    # Pool 2 with --prune-unused
    p2 = subprocess.run(
        [
            sys.executable,
            "-S",
            str(WATERFALL_BIN),
            "pour",
            "--track",
            "v3_prune_test",
            "--raw-file",
            str(raw_file_p2),
            "--next",
            "Inspect wm_codemode.py and kept_pinned_script.py",
            "--no-gen3",
            "--no-siblings",
            "--prune-unused",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
        check=False,
    )
    assert p2.returncode == 0, p2.stderr
    ent2 = json.loads(p2.stdout)
    assert ent2["schema_version"] == "waterfall/3.0"
    assert ent2["prune_unused"] is True
    assert ent2["pruned_count"] >= 5
    assert ent2["tokens_saved"] > 0

    crystal_txt = Path(ent2["crystal_path"]).read_text(encoding="utf-8")
    # Immutable pin & referenced artifacts/lessons preserved strictly
    assert "CORE_INVARIANT" in crystal_txt
    assert "keep_forever_sha1234" in crystal_txt
    assert "wm_codemode.py" in crystal_txt
    assert "kept_pinned_script.py" in crystal_txt
    assert "KEEP_CODEMODE" in crystal_txt
    # Diagnostic noise, unreferenced scratch, and unused lesson pruned
    assert "Command exited with code 2." not in crystal_txt
    assert "unused_helper_99.py" not in crystal_txt
    assert "UNUSED_STALE" not in crystal_txt

    # Receipt records pruned_items and tokens_saved
    rec = json.loads((wf_dir / "v3_prune_test" / "pool_002_handoff_receipt.json").read_text(encoding="utf-8"))
    assert rec["tokens_saved"] == ent2["tokens_saved"]
    assert len(rec["pruned_items"]) == ent2["pruned_count"]


def test_waterfall_v3_fold_span_preserves_prefix_and_suffix(tmp_path: Path) -> None:
    wf_dir = tmp_path / "wf"
    env = {
        **os.environ,
        "WM_WATERFALL_DIR": str(wf_dir),
        "WM_GANYING_DISABLE": "1",
        "WM_AGY_TELEMETRY": str(tmp_path / "telemetry.jsonl"),
        "WM_SIM_BIN": str(tmp_path / "no_sim"),
        "WM3_BIN": str(tmp_path / "no_wm3"),
    }

    for hop in range(1, 6):
        raw_p = tmp_path / f"hop_{hop}.md"
        raw_p.write_text(
            f"# Verbatim Handoff Crystal (CliffCompaction | source=hop{hop} | surface=cli)\n"
            f"## Hop {hop} Details\n"
            + "\n".join(f"- Hop {hop} detail line {j}: payload_{hop}_{j}_verified" for j in range(1, 8))
            + f"\n`crystal_sha256=hop{hop:04d} | est_tokens~90`\n",
            encoding="utf-8",
        )
        pins = ["immutable:SPINE_ANCHOR=v3_immutable_prefix_999"] if hop == 1 else []
        r = subprocess.run(
            [
                sys.executable,
                "-S",
                str(WATERFALL_BIN),
                "pour",
                "--track",
                "fold_test",
                "--raw-file",
                str(raw_p),
                *(sum([["--pin", p] for p in pins], [])),
                "--next",
                f"Continue from Hop #{hop}",
                "--no-gen3",
                "--no-siblings",
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=20,
            check=False,
        )
        assert r.returncode == 0, r.stderr

    spine_before = (wf_dir / "fold_test" / "LATEST_EPOCH_SPINE.md").read_text(encoding="utf-8")

    # 1. Dry-run first: must NOT mutate files
    dr = subprocess.run(
        [
            sys.executable,
            "-S",
            str(WATERFALL_BIN),
            "fold-span",
            "--track",
            "fold_test",
            "--start",
            "1",
            "--end",
            "3",
            "--pin",
            "Hops 1-3 completed core infra & baseline checks",
            "--dry-run",
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
        check=False,
    )
    assert dr.returncode == 0, dr.stderr
    dr_j = json.loads(dr.stdout)
    assert dr_j["dry_run"] is True
    assert dr_j["spine_preserved"] is True
    assert dr_j["suffix_preserved"] is True
    assert dr_j["folded_pool_seqs"] == [1, 2, 3]
    assert dr_j["suffix_pool_seqs"] == [4, 5]
    assert dr_j["span_tokens_saved"] > 0
    assert not (wf_dir / "fold_test" / "folded_spans.json").exists()

    # 2. Live fold-span on temp track
    live = subprocess.run(
        [
            sys.executable,
            "-S",
            str(WATERFALL_BIN),
            "fold-span",
            "--track",
            "fold_test",
            "--start",
            "1",
            "--end",
            "3",
            "--pin",
            "Hops 1-3 completed core infra & baseline checks",
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
        check=False,
    )
    assert live.returncode == 0, live.stderr
    live_j = json.loads(live.stdout)
    assert live_j["dry_run"] is False
    assert live_j["spine_preserved"] is True
    assert live_j["suffix_preserved"] is True
    assert live_j["spine_sha_before"] == live_j["spine_sha_after"]
    assert live_j["suffix_sha_before"] == live_j["suffix_sha_after"]

    spine_after = (wf_dir / "fold_test" / "LATEST_EPOCH_SPINE.md").read_text(encoding="utf-8")
    assert spine_before == spine_after

    latest_crystal = (wf_dir / "fold_test" / "LATEST_TURN0_CRYSTAL.md").read_text(encoding="utf-8")
    assert latest_crystal.startswith(spine_before.rstrip())
    assert "[NOOA_FOLDED_SPAN pools=`#1..#3`]" in latest_crystal
    assert "Hops 1-3 completed core infra & baseline checks" in latest_crystal
    assert "pool_004_turn0_crystal.md" in latest_crystal
    assert "pool_005_turn0_crystal.md" in latest_crystal
    assert "Hop 5 detail line 7: payload_5_7_verified" in latest_crystal

    # Merkle chain verification still passes after fold-span
    vf = subprocess.run(
        [sys.executable, "-S", str(WATERFALL_BIN), "verify", "--track", "fold_test"],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
        check=False,
    )
    assert vf.returncode == 0, vf.stderr
    assert json.loads(vf.stdout)["merkle_chain_valid"] is True
