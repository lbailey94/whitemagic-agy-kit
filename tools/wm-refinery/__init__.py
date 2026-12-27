"""WhiteMagic Worktree Refinery (`wm-refinery`) — Jujutsu + Git Worktree Merger & Verifier.

Integrates co-located Jujutsu (`jj`) workspaces/megamerge/op-log rollback with
`git worktree` fallback, `wm-codegraph` symbol conflict pre-checks, `$0` Landlock
sandboxed verification, Catuskoti 4-valued policy conflict gates, `<=600B` CPR
auto-lint + cryptographic verification, Gan Ying v2 events, and Gen1/Gen2/Gen3
holographic, Wu Xing, and bitemporal workflows.
"""
from __future__ import annotations

from .conflicts import evaluate_catuskoti_conflicts, precheck_conflicts
from .cpr import build_cpr_v1_receipt, emit_ganying_event, lint_cpr
from .engine import RefineryConfig, WorktreeRefinery
from .gen123 import (
    WU_XING_PHASES,
    build_constellation_manifest,
    compost_worktrees,
    pin_turn0_crystal,
    wrap_with_sandbox,
)
from .vcs import detect_backend

__all__ = [
    "RefineryConfig",
    "WU_XING_PHASES",
    "WorktreeRefinery",
    "build_constellation_manifest",
    "build_cpr_v1_receipt",
    "compost_worktrees",
    "detect_backend",
    "emit_ganying_event",
    "evaluate_catuskoti_conflicts",
    "lint_cpr",
    "pin_turn0_crystal",
    "precheck_conflicts",
    "wrap_with_sandbox",
]
