"""CLI entrypoint for `wm-refinery`."""
from __future__ import annotations

import argparse
import json
import shlex
import sys
from pathlib import Path
from typing import Any

from .cpr import lint_cpr
from .engine import RefineryConfig, WorktreeRefinery, is_no_push_locked


def _parse_branches(raw_list: list[str] | None) -> list[str] | None:
    if not raw_list:
        return None
    out: list[str] = []
    for item in raw_list:
        for tok in item.split(","):
            tok = tok.strip()
            if tok:
                out.append(tok)
    return out or None


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return
    if "valid" in payload and "byte_size" in payload and "schema" in payload:
        status = "PASS" if payload["valid"] else "FAIL"
        print(
            f"[cpr-lint:{status}] schema={payload['schema']} bytes={payload['byte_size']}/{payload['max_bytes']} "
            f"tok~={payload['est_tokens']} sig={payload['sig_status']} digest={payload['digest'][:23]}"
        )
        for err in payload.get("errors") or []:
            print(f"  ERROR: {err}")
        return
    if "mode" in payload and "landing_id" in payload:
        status = "PASS" if payload.get("ok") else f"REJECTED({payload.get('failed_stage')})"
        print(
            f"[wm-refinery:{payload['mode']}] {status} | backend={payload['backend']} | "
            f"base={payload['base_branch']} | branches={','.join(payload.get('branches') or [])}"
        )
        if payload.get("landed_sha"):
            print(f"  landed_sha={payload['landed_sha'][:12]} pre_op={payload.get('pre_op_id') or '-'} backup={payload.get('backup_ref')}")
        if payload.get("reason"):
            print(f"  reason={payload['reason']}")
        return
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def _build_config(args: argparse.Namespace) -> RefineryConfig:
    verify_cmds = tuple(shlex.split(c) for c in (getattr(args, "verify_cmd", None) or []) if c.strip())
    return RefineryConfig(
        repo_root=Path(getattr(args, "repo", ".")).resolve(),
        base_branch=getattr(args, "base", "main"),
        backend=getattr(args, "backend", "auto"),
        state_dir=Path(args.state_dir).resolve() if getattr(args, "state_dir", None) else None,
        ganying_db=Path(args.ganying_db).resolve() if getattr(args, "ganying_db", None) else None,
        verify_cmds=verify_cmds,
        verify_timeout_sec=int(getattr(args, "timeout", 120)),
        strategy=getattr(args, "strategy", "auto"),
        strict_symbols=bool(getattr(args, "strict_symbols", False)),
        strict_catuskoti=bool(getattr(args, "strict_catuskoti", False)),
        sandbox=bool(getattr(args, "sandbox", False)),
        require_sandbox=bool(getattr(args, "require_sandbox", False)),
        require_rust_cpr=bool(getattr(args, "require_rust_cpr", False)),
        catuskoti_quads=Path(args.catuskoti_quads).resolve() if getattr(args, "catuskoti_quads", None) else None,
        pin_crystal=Path(args.pin_crystal).resolve() if getattr(args, "pin_crystal", None) else None,
        pin_crystal_sha=getattr(args, "pin_crystal_sha", None),
        allow_push=bool(getattr(args, "allow_push", False)),
        emit_phases=bool(getattr(args, "emit_phases", False)),
    )


def _add_pipeline_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--branch", "-b", action="append", help="Branch(es) or comma-separated branches (defaults to QUEUED)")
    p.add_argument("--branches", action="append", help="Alias for --branch")
    p.add_argument("--verify-cmd", action="append", default=[], help="$0 verifier command (repeatable)")
    p.add_argument("--cpr", default=None, help="Path to CPR receipt JSON/wire to lint & verify")
    p.add_argument("--strategy", choices=("auto", "megamerge", "rebase", "merge"), default="auto")
    p.add_argument("--strict-symbols", action="store_true", help="Fail pre-check on overlapping modified symbols")
    p.add_argument("--strict-catuskoti", action="store_true", help="Require K1 (block K4 novel)")
    p.add_argument("--catuskoti-quads", default=None, help="Optional epistemic quadruples JSONL path")
    p.add_argument("--sandbox", action="store_true", help="Wrap verifier commands in wm-sandbox Landlock confinement")
    p.add_argument("--require-sandbox", action="store_true", help="Fail closed if wm-sandbox is unavailable")
    p.add_argument("--require-rust-cpr", action="store_true", help="Fail closed if continuity-receipt-verify-rs unavailable")
    p.add_argument("--pin-crystal", default=None, help="Gen3 Turn-0 crystal markdown path to pin & verify")
    p.add_argument("--pin-crystal-sha", default=None, help="Expected Turn-0 crystal SHA-256 prefix")
    p.add_argument("--emit-phases", action="store_true", help="Emit Gen2 Wu Xing phase signals to Gan Ying v2")
    p.add_argument("--timeout", type=int, default=120, help="Verifier command timeout (seconds)")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="wm-refinery",
        description="WhiteMagic Local Worktree Refinery (Jujutsu + Git Worktree + Gen1/2/3 Workflows).",
    )
    ap.add_argument("--repo", default=".", help="Target repository root (default: .)")
    ap.add_argument("--base", default="main", help="Base branch / jj bookmark (default: main)")
    ap.add_argument("--backend", choices=("auto", "jj", "git"), default="auto", help="VCS backend (default: auto)")
    ap.add_argument("--state-dir", default=None, help="Override refinery state directory (default: <repo>/.wm-refinery)")
    ap.add_argument("--ganying-db", default=None, help="Override Gan Ying v2 SQLite DB path")
    ap.add_argument("--json", action="store_true", help="Emit machine-readable JSON")

    sub_common = argparse.ArgumentParser(add_help=False)
    sub_common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit machine-readable JSON")

    sub = ap.add_subparsers(dest="cmd", required=True)

    p_enq = sub.add_parser("enqueue", parents=[sub_common], help="Enqueue a branch/bookmark for refinery verification and landing")
    p_enq.add_argument("branch", help="Branch or jj bookmark name")
    p_enq.add_argument("--lane", default="", help="Optional lane label (e.g. lane2)")
    p_enq.add_argument("--verify-cmd", default="", help="Default $0 verifier command for this branch")
    p_enq.add_argument("--cpr", default="", help="Optional CPR receipt path for this branch")

    p_st = sub.add_parser("status", parents=[sub_common], help="Show refinery queue, backend, and recent landings")
    p_st.add_argument("--limit", type=int, default=10)

    p_dry = sub.add_parser("dry-run", parents=[sub_common], help="Run full 6-stage pipeline in isolated staging without mutating base")
    _add_pipeline_flags(p_dry)

    p_land = sub.add_parser("land", parents=[sub_common], help="Run full 6-stage pipeline and land locally onto base branch")
    _add_pipeline_flags(p_land)
    p_land.add_argument("--allow-push", action="store_true", help="Explicit push opt-in (blocked when NO_PUSH=1)")

    p_rb = sub.add_parser("rollback", parents=[sub_common], help="One-command rollback via jj op restore / git backup ref")
    p_rb.add_argument("--landing-id", default=None, help="Specific landing_id to roll back (default: latest LANDED)")

    p_cpr = sub.add_parser("cpr-lint", parents=[sub_common], help="Lint <=600B cpr-v1 / sutra-cpr / continuity-receipt & verify SHA-256/Rust")
    p_cpr.add_argument("receipt", help="Receipt file path, JSON string, or cpr:1 wire string")
    p_cpr.add_argument("--max-bytes", type=int, default=600)
    p_cpr.add_argument("--require-rust", action="store_true")

    p_man = sub.add_parser("manifest", parents=[sub_common], help="Gen1: Build content-addressed worktree constellation manifest")
    p_man.add_argument("--branch", "-b", action="append")
    p_man.add_argument("--no-write", action="store_true")

    p_cmp = sub.add_parser("compost", parents=[sub_common], help="Gen2 Water: Prune stale refinery staging worktrees/workspaces")
    p_cmp.add_argument("--dry-run", action="store_true")

    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)

    if args.cmd == "cpr-lint":
        res = lint_cpr(
            args.receipt,
            max_bytes=args.max_bytes,
            require_rust_verify=args.require_rust,
        )
        _emit(res, as_json=args.json)
        return 0 if res["valid"] else 2

    if args.cmd == "land" and args.allow_push and is_no_push_locked():
        err = {"ok": False, "error": "ERR_NO_PUSH_POLICY_LOCK: NO_PUSH=1 forbids --allow-push"}
        _emit(err, as_json=True)
        return 2

    try:
        cfg = _build_config(args)
        ref = WorktreeRefinery(cfg)
        if args.cmd == "enqueue":
            res = ref.enqueue(args.branch, lane=args.lane, verify_cmd=args.verify_cmd, cpr_path=args.cpr)
            _emit(res, as_json=args.json)
            return 0
        if args.cmd == "status":
            res = ref.status(limit=args.limit)
            _emit(res, as_json=args.json)
            return 0
        if args.cmd == "dry-run":
            branches = _parse_branches((args.branch or []) + (args.branches or []))
            res = ref.dry_run(branches=branches, cpr_path=args.cpr)
            _emit(res, as_json=args.json)
            return 0 if res.get("ok") else 2
        if args.cmd == "land":
            branches = _parse_branches((args.branch or []) + (args.branches or []))
            res = ref.land(branches=branches, cpr_path=args.cpr)
            _emit(res, as_json=args.json)
            return 0 if res.get("ok") else 2
        if args.cmd == "rollback":
            res = ref.rollback(landing_id=args.landing_id)
            _emit(res, as_json=args.json)
            return 0 if res.get("ok") else 2
        if args.cmd == "manifest":
            branches = _parse_branches(args.branch)
            res = ref.manifest(branches=branches, write=not args.no_write)
            _emit(res, as_json=args.json)
            return 0
        if args.cmd == "compost":
            res = ref.compost(dry_run=args.dry_run)
            _emit(res, as_json=args.json)
            return 0
    except Exception as exc:
        _emit({"ok": False, "error": str(exc)}, as_json=args.json)
        return 2
    return 1


if __name__ == "__main__":
    sys.exit(main())
