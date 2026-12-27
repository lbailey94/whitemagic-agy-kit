"""Core WorktreeRefinery orchestrator and SQLite WAL queue/ledger."""
from __future__ import annotations

import hashlib
import json
import os
import shlex
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .conflicts import evaluate_catuskoti_conflicts, precheck_conflicts
from .cpr import build_cpr_v1_receipt, emit_ganying_event, lint_cpr
from .gen123 import (
    WU_XING_PHASES,
    append_bitemporal_receipt,
    build_constellation_manifest,
    compost_worktrees,
    emit_wuxing_phase,
    pin_turn0_crystal,
    wrap_with_sandbox,
)
from .vcs import VCSAdapter, run_cmd


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def default_state_dir(repo_root: Path) -> Path:
    env_d = (os.environ.get("WM_REFINERY_STATE_DIR") or "").strip()
    if env_d:
        return Path(env_d).expanduser()
    repo_hash = hashlib.sha256(str(repo_root.resolve()).encode("utf-8")).hexdigest()[:12]
    return Path.home() / ".local" / "share" / "whitemagic" / "refinery" / repo_hash


def is_no_push_locked() -> bool:
    for var in ("NO_PUSH", "WM_NO_PUSH"):
        val = (os.environ.get(var) or "").strip().lower()
        if val in ("1", "true", "yes", "on"):
            return True
    return False


@dataclass
class RefineryConfig:
    repo_root: Path
    base_branch: str = "main"
    backend: str = "auto"
    state_dir: Path | None = None
    ganying_db: Path | None = None
    verify_cmds: tuple[list[str], ...] = ()
    verify_timeout_sec: int = 120
    strategy: str = "auto"
    strict_symbols: bool = False
    strict_catuskoti: bool = False
    sandbox: bool = False
    require_sandbox: bool = False
    require_rust_cpr: bool = False
    catuskoti_quads: Path | None = None
    pin_crystal: Path | None = None
    pin_crystal_sha: str | None = None
    allow_push: bool = False
    emit_phases: bool = False
    jj_bin: str | None = None
    codegraph_bin: str | None = None
    rust_cpr_bin: str | None = None
    sandbox_bin: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    branch TEXT NOT NULL UNIQUE,
    lane TEXT NOT NULL DEFAULT '',
    base_branch TEXT NOT NULL DEFAULT 'main',
    verify_cmd TEXT NOT NULL DEFAULT '',
    cpr_path TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'QUEUED',
    enqueued_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS landings (
    landing_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    backend TEXT NOT NULL,
    base_branch TEXT NOT NULL,
    branches_json TEXT NOT NULL,
    status TEXT NOT NULL,
    strategy TEXT NOT NULL,
    pre_op_id TEXT NOT NULL DEFAULT '',
    post_op_id TEXT NOT NULL DEFAULT '',
    pre_land_sha TEXT NOT NULL DEFAULT '',
    landed_sha TEXT NOT NULL DEFAULT '',
    backup_ref TEXT NOT NULL DEFAULT '',
    catuskoti_corner TEXT NOT NULL DEFAULT 'K4',
    cpr_digest TEXT NOT NULL DEFAULT '',
    manifest_sha256 TEXT NOT NULL DEFAULT '',
    report_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
"""


class WorktreeRefinery:
    """Local Worktree Refinery supporting co-located Jujutsu (`jj`) and `git worktree`."""

    def __init__(self, cfg: RefineryConfig) -> None:
        self.cfg = cfg
        self.repo_root = Path(cfg.repo_root).resolve()
        self.state_dir = (cfg.state_dir or default_state_dir(self.repo_root)).resolve()
        self.db_path = self.state_dir / "refinery.db"
        self.vcs = VCSAdapter(self.repo_root, backend=cfg.backend, jj_bin=cfg.jj_bin)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=FULL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            if conn.in_transaction:
                conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._tx() as conn:
            conn.executescript(SCHEMA_SQL)

    # ---- Subcommand: enqueue ----

    def enqueue(
        self,
        branch: str,
        *,
        lane: str = "",
        base_branch: str | None = None,
        verify_cmd: str = "",
        cpr_path: str = "",
    ) -> dict[str, Any]:
        """Enqueue a branch/bookmark into the refinery queue."""
        base = base_branch or self.cfg.base_branch
        if not self.vcs.ref_exists(branch):
            raise RuntimeError(f"Branch/ref does not exist in {self.repo_root}: {branch}")
        if not self.vcs.ref_exists(base):
            raise RuntimeError(f"Base branch/ref does not exist in {self.repo_root}: {base}")
        now = _utc_now()
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO queue(branch, lane, base_branch, verify_cmd, cpr_path, status, enqueued_at, updated_at)
                VALUES(?,?,?,?,?,'QUEUED',?,?)
                ON CONFLICT(branch) DO UPDATE SET
                    lane=excluded.lane,
                    base_branch=excluded.base_branch,
                    verify_cmd=excluded.verify_cmd,
                    cpr_path=excluded.cpr_path,
                    status='QUEUED',
                    updated_at=excluded.updated_at
                """,
                (branch, lane, base, verify_cmd, cpr_path, now, now),
            )
        emit_ganying_event(
            topic="refinery.queued",
            src="wm-refinery",
            msg=f"queued {branch} -> {base} ({self.vcs.backend})",
            sutra="芽",
            db_path=self.cfg.ganying_db,
        )
        return {
            "ok": True,
            "branch": branch,
            "lane": lane,
            "base_branch": base,
            "backend": self.vcs.backend,
            "status": "QUEUED",
        }

    # ---- Subcommand: status ----

    def status(self, *, limit: int = 10) -> dict[str, Any]:
        conn = self._connect()
        try:
            q_rows = [dict(r) for r in conn.execute("SELECT * FROM queue ORDER BY id ASC").fetchall()]
            l_rows = [
                {
                    "landing_id": r["landing_id"],
                    "mode": r["mode"],
                    "backend": r["backend"],
                    "base_branch": r["base_branch"],
                    "branches": json.loads(r["branches_json"]),
                    "status": r["status"],
                    "pre_op_id": r["pre_op_id"],
                    "pre_land_sha": r["pre_land_sha"],
                    "landed_sha": r["landed_sha"],
                    "catuskoti_corner": r["catuskoti_corner"],
                    "cpr_digest": r["cpr_digest"],
                    "created_at": r["created_at"],
                }
                for r in conn.execute("SELECT * FROM landings ORDER BY rowid DESC LIMIT ?", (limit,)).fetchall()
            ]
        finally:
            conn.close()

        meta = self.vcs.current_op_or_sha(self.cfg.base_branch)
        return {
            "ok": True,
            "repo_root": str(self.repo_root),
            "backend": self.vcs.backend,
            "base_branch": self.cfg.base_branch,
            "head": meta,
            "no_push_locked": is_no_push_locked(),
            "queue": q_rows,
            "recent_landings": l_rows,
            "worktrees": self.vcs.list_worktrees(),
            "wuxing_phases": [p["phase"] for p in WU_XING_PHASES],
        }

    def _resolve_target_branches(self, branches: list[str] | None) -> tuple[list[str], dict[str, dict[str, str]]]:
        """Resolve branch list from explicit args or QUEUED rows in SQLite."""
        conn = self._connect()
        try:
            q_map = {r["branch"]: dict(r) for r in conn.execute("SELECT * FROM queue ORDER BY id ASC").fetchall()}
        finally:
            conn.close()

        if branches:
            selected = list(dict.fromkeys(branches))
        else:
            selected = [b for b, row in q_map.items() if row["status"] == "QUEUED"]
        if not selected:
            raise ValueError("No queued or explicit branches specified")
        for br in selected:
            if not self.vcs.ref_exists(br):
                raise RuntimeError(f"Branch/ref not found: {br}")
        return selected, q_map

    # ---- Shared 6-Stage Pipeline (dry-run & land) ----

    def _run_verifier(self, staging_dir: Path, cmds: list[list[str]]) -> dict[str, Any]:
        if not cmds:
            return {"ok": True, "commands_run": 0, "sandboxed": False, "results": []}
        results: list[dict[str, Any]] = []
        all_ok = True
        any_sandboxed = False
        for raw_argv in cmds:
            argv = list(raw_argv)
            sb_info: dict[str, Any] = {"sandboxed": False}
            if self.cfg.sandbox:
                argv, sb_info = wrap_with_sandbox(
                    argv,
                    staging_dir=staging_dir,
                    repo_root=self.repo_root,
                    sandbox_bin=self.cfg.sandbox_bin,
                    require_sandbox=self.cfg.require_sandbox,
                )
                any_sandboxed = any_sandboxed or bool(sb_info.get("sandboxed"))
            res = run_cmd(argv, cwd=staging_dir, timeout_sec=self.cfg.verify_timeout_sec)
            results.append(
                {
                    "cmd": " ".join(raw_argv),
                    "sandbox": sb_info,
                    "exit_code": res["exit_code"],
                    "timed_out": res["timed_out"],
                    "duration_ms": res["duration_ms"],
                    "output_tail": (res["stdout"] + "\n" + res["stderr"]).strip()[-800:],
                }
            )
            if res["exit_code"] != 0:
                all_ok = False
        return {"ok": all_ok, "commands_run": len(results), "sandboxed": any_sandboxed, "results": results}

    def _execute_pipeline(
        self,
        *,
        mode: str,
        branches: list[str] | None = None,
        cpr_path: str | Path | None = None,
        verify_cmds: list[list[str]] | None = None,
    ) -> dict[str, Any]:
        if mode == "land" and self.cfg.allow_push and is_no_push_locked():
            raise PermissionError("NO_PUSH=1 policy lock active: --allow-push is strictly forbidden")
        if self.cfg.allow_push and is_no_push_locked():
            raise PermissionError("NO_PUSH=1 policy lock active: --allow-push is strictly forbidden")

        selected, q_map = self._resolve_target_branches(branches)
        landing_id = f"land-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"
        base = self.cfg.base_branch

        # Gen3 optional Turn-0 crystal pinning check
        crystal_sha = ""
        if self.cfg.pin_crystal is not None:
            pin_res = pin_turn0_crystal(self.cfg.pin_crystal, self.cfg.pin_crystal_sha)
            if not pin_res["ok"]:
                return self._record_rejection(
                    landing_id=landing_id,
                    mode=mode,
                    base=base,
                    branches=selected,
                    stage="turn0_crystal_pin",
                    reason=pin_res["error"],
                    extra={"crystal_pin": pin_res},
                )
            crystal_sha = pin_res["sha256"]

        # Gen1 Constellation Manifest
        manifest = build_constellation_manifest(
            self.vcs,
            base=base,
            branches=selected,
            state_dir=self.state_dir,
            write=True,
        )
        if self.cfg.emit_phases:
            emit_wuxing_phase("scout", msg=f"{mode} {len(selected)} branches", ganying_db=self.cfg.ganying_db)

        # Stage (a): Path / Symbol Conflict Pre-check
        precheck = precheck_conflicts(
            self.vcs,
            base=base,
            branches=selected,
            codegraph_bin=self.cfg.codegraph_bin,
            strict_symbols=self.cfg.strict_symbols,
        )
        added_by_branch = precheck.pop("_added_lines_by_branch")
        if not precheck["ok"]:
            return self._record_rejection(
                landing_id=landing_id,
                mode=mode,
                base=base,
                branches=selected,
                stage="path_symbol_precheck",
                reason=f"Overlapping symbols detected: {list(precheck['overlapping_symbols'].keys())}",
                manifest_sha=manifest["manifest_sha256"],
                extra={"precheck": precheck},
            )

        # Stage (b): Isolated Staging Rebase / Megamerge
        if self.cfg.emit_phases:
            emit_wuxing_phase("build", msg=f"staging {','.join(selected)}", ganying_db=self.cfg.ganying_db)
        staging = self.vcs.stage(base=base, branches=selected, strategy=self.cfg.strategy)
        if staging.has_conflict:
            err_msg = staging.error or f"Staging conflict on {staging.conflicted_files}"
            staging.cleanup(restore_jj_op=(self.vcs.backend == "jj"))
            return self._record_rejection(
                landing_id=landing_id,
                mode=mode,
                base=base,
                branches=selected,
                stage="isolated_staging",
                reason=err_msg,
                manifest_sha=manifest["manifest_sha256"],
                pre_op_id=staging.pre_op_id,
                pre_land_sha=staging.pre_land_sha,
                extra={"precheck": precheck, "conflicted_files": staging.conflicted_files},
            )

        # Collect verifier commands (explicit > config > queued row)
        effective_cmds: list[list[str]] = list(verify_cmds or self.cfg.verify_cmds)
        if not effective_cmds:
            for br in selected:
                vcmd = (q_map.get(br, {}).get("verify_cmd") or "").strip()
                if vcmd:
                    effective_cmds.append(shlex.split(vcmd))

        # Stage (c): $0 Verifier Execution (optional Landlock wm-sandbox)
        try:
            verify_res = self._run_verifier(staging.staging_dir, effective_cmds)
        except Exception as exc:
            staging.cleanup(restore_jj_op=(self.vcs.backend == "jj"))
            return self._record_rejection(
                landing_id=landing_id,
                mode=mode,
                base=base,
                branches=selected,
                stage="verifier",
                reason=str(exc),
                manifest_sha=manifest["manifest_sha256"],
                pre_op_id=staging.pre_op_id,
                pre_land_sha=staging.pre_land_sha,
                extra={"precheck": precheck},
            )

        if not verify_res["ok"]:
            staging.cleanup(restore_jj_op=(self.vcs.backend == "jj"))
            return self._record_rejection(
                landing_id=landing_id,
                mode=mode,
                base=base,
                branches=selected,
                stage="verifier",
                reason="Verifier command failed in isolated staging",
                manifest_sha=manifest["manifest_sha256"],
                pre_op_id=staging.pre_op_id,
                pre_land_sha=staging.pre_land_sha,
                extra={"precheck": precheck, "verifier": verify_res},
            )

        # Stage (d): Catuskoti 4-Valued Policy Conflict Gate
        if self.cfg.emit_phases:
            emit_wuxing_phase("verify", msg=f"catuskoti+cpr {','.join(selected)}", ganying_db=self.cfg.ganying_db)
        catuskoti = evaluate_catuskoti_conflicts(
            added_by_branch,
            strict=self.cfg.strict_catuskoti,
            quads_path=self.cfg.catuskoti_quads,
        )
        if not catuskoti["ok"]:
            staging.cleanup(restore_jj_op=(self.vcs.backend == "jj"))
            return self._record_rejection(
                landing_id=landing_id,
                mode=mode,
                base=base,
                branches=selected,
                stage="catuskoti_gate",
                reason=f"Catuskoti {catuskoti['corner']}: {catuskoti['reason']}",
                manifest_sha=manifest["manifest_sha256"],
                pre_op_id=staging.pre_op_id,
                pre_land_sha=staging.pre_land_sha,
                catuskoti_corner=catuskoti["corner"],
                extra={"precheck": precheck, "verifier": verify_res, "catuskoti": catuskoti},
            )

        # Stage (e): <=600B CPR-v1 Auto-Lint + Cryptographic SHA-256 / Rust Verifier
        cpr_target: Any = cpr_path
        if cpr_target is None:
            for br in selected:
                qp = (q_map.get(br, {}).get("cpr_path") or "").strip()
                if qp:
                    cpr_target = qp
                    break
        generated_cpr: dict[str, Any] | None = None
        if cpr_target is None:
            generated_cpr = build_cpr_v1_receipt(
                lane="refinery",
                branch=",".join(selected),
                verdict="PASS",
                commit_sha=staging.staged_sha,
                summary=f"{mode} {len(selected)} branch(es) verified ({catuskoti['corner']})",
                jj_op_id=staging.pre_op_id,
            )
            cpr_target = generated_cpr["receipt"]

        cpr_res = lint_cpr(
            cpr_target,
            rust_verify_bin=self.cfg.rust_cpr_bin,
            require_rust_verify=self.cfg.require_rust_cpr,
        )
        if not cpr_res["valid"]:
            staging.cleanup(restore_jj_op=(self.vcs.backend == "jj"))
            return self._record_rejection(
                landing_id=landing_id,
                mode=mode,
                base=base,
                branches=selected,
                stage="cpr_lint",
                reason=f"CPR lint failed: {'; '.join(cpr_res['errors'])}",
                manifest_sha=manifest["manifest_sha256"],
                pre_op_id=staging.pre_op_id,
                pre_land_sha=staging.pre_land_sha,
                catuskoti_corner=catuskoti["corner"],
                extra={"precheck": precheck, "verifier": verify_res, "catuskoti": catuskoti, "cpr_lint": cpr_res},
            )

        cpr_hex16 = cpr_res["digest"].removeprefix("sha256:")[:16].ljust(16, "0")
        cpr_tag = f"{cpr_hex16}:pass"

        if mode == "dry-run":
            staged_sha = staging.staged_sha
            pre_op_id = staging.pre_op_id
            pre_land_sha = staging.pre_land_sha
            staging.cleanup(restore_jj_op=(self.vcs.backend == "jj"))
            gy_res = emit_ganying_event(
                topic="refinery.dry_run",
                src="wm-refinery",
                msg=f"dry-run PASS {','.join(selected)}->{base} ({catuskoti['corner']})",
                sutra="擬",
                cpr=cpr_tag,
                db_path=self.cfg.ganying_db,
            )
            report = {
                "ok": True,
                "mode": "dry-run",
                "landing_id": landing_id,
                "backend": self.vcs.backend,
                "base_branch": base,
                "branches": selected,
                "staged_sha": staged_sha,
                "pre_op_id": pre_op_id,
                "pre_land_sha": pre_land_sha,
                "manifest": manifest,
                "precheck": precheck,
                "verifier": verify_res,
                "catuskoti": catuskoti,
                "cpr_lint": cpr_res,
                "ganying": gy_res,
                "generated_cpr": generated_cpr,
            }
            self._save_landing_row(
                landing_id=landing_id,
                mode="dry-run",
                base=base,
                branches=selected,
                status="DRY_RUN_PASS",
                strategy=staging.strategy,
                pre_op_id=pre_op_id,
                post_op_id="",
                pre_land_sha=pre_land_sha,
                landed_sha="",
                backup_ref="",
                corner=catuskoti["corner"],
                cpr_digest=cpr_res["digest"],
                manifest_sha=manifest["manifest_sha256"],
                report=report,
            )
            return report

        # Stage (f) / Land: Advance local target branch (NEVER pushes under NO_PUSH=1 / default)
        if self.cfg.emit_phases:
            emit_wuxing_phase("land", msg=f"landing {','.join(selected)}->{base}", cpr=cpr_tag, ganying_db=self.cfg.ganying_db)

        land_info = self.vcs.land_staged(staging, landing_id=landing_id)
        tx_time = _utc_now()
        bitemporal = append_bitemporal_receipt(
            self.state_dir,
            landing_id=landing_id,
            valid_time=tx_time,
            tx_time=tx_time,
            backend=self.vcs.backend,
            base_branch=base,
            branches=selected,
            op_id=land_info.get("post_op_id") or land_info.get("pre_op_id") or land_info["landed_sha"][:12],
            pre_land_sha=land_info["pre_land_sha"],
            landed_sha=land_info["landed_sha"],
            cpr_digest=cpr_res["digest"],
            crystal_sha256=crystal_sha,
        )
        gy_res = emit_ganying_event(
            topic="refinery.landed",
            src="wm-refinery",
            msg=f"landed {','.join(selected)}->{base}@{land_info['landed_sha'][:8]}",
            sutra="證",
            cpr=cpr_tag,
            db_path=self.cfg.ganying_db,
        )
        if self.cfg.emit_phases:
            emit_wuxing_phase("compost", msg=f"composted {landing_id}", cpr=cpr_tag, ganying_db=self.cfg.ganying_db)

        with self._tx() as conn:
            for br in selected:
                conn.execute(
                    "UPDATE queue SET status='LANDED', updated_at=? WHERE branch=?",
                    (_utc_now(), br),
                )

        report = {
            "ok": True,
            "mode": "land",
            "landing_id": landing_id,
            "backend": self.vcs.backend,
            "base_branch": base,
            "branches": selected,
            "pushed": False,
            "no_push_locked": is_no_push_locked(),
            **land_info,
            "manifest": manifest,
            "precheck": precheck,
            "verifier": verify_res,
            "catuskoti": catuskoti,
            "cpr_lint": cpr_res,
            "bitemporal_receipt": bitemporal,
            "ganying": gy_res,
            "generated_cpr": generated_cpr,
        }
        self._save_landing_row(
            landing_id=landing_id,
            mode="land",
            base=base,
            branches=selected,
            status="LANDED",
            strategy=staging.strategy,
            pre_op_id=land_info.get("pre_op_id", ""),
            post_op_id=land_info.get("post_op_id", ""),
            pre_land_sha=land_info["pre_land_sha"],
            landed_sha=land_info["landed_sha"],
            backup_ref=land_info["backup_ref"],
            corner=catuskoti["corner"],
            cpr_digest=cpr_res["digest"],
            manifest_sha=manifest["manifest_sha256"],
            report=report,
        )
        return report

    def _save_landing_row(
        self,
        *,
        landing_id: str,
        mode: str,
        base: str,
        branches: list[str],
        status: str,
        strategy: str,
        pre_op_id: str,
        post_op_id: str,
        pre_land_sha: str,
        landed_sha: str,
        backup_ref: str,
        corner: str,
        cpr_digest: str,
        manifest_sha: str,
        report: dict[str, Any],
    ) -> None:
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO landings(
                    landing_id, mode, backend, base_branch, branches_json, status, strategy,
                    pre_op_id, post_op_id, pre_land_sha, landed_sha, backup_ref,
                    catuskoti_corner, cpr_digest, manifest_sha256, report_json, created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    landing_id,
                    mode,
                    self.vcs.backend,
                    base,
                    json.dumps(branches),
                    status,
                    strategy,
                    pre_op_id,
                    post_op_id,
                    pre_land_sha,
                    landed_sha,
                    backup_ref,
                    corner,
                    cpr_digest,
                    manifest_sha,
                    json.dumps(report, ensure_ascii=False),
                    _utc_now(),
                ),
            )

    def _record_rejection(
        self,
        *,
        landing_id: str,
        mode: str,
        base: str,
        branches: list[str],
        stage: str,
        reason: str,
        manifest_sha: str = "",
        pre_op_id: str = "",
        pre_land_sha: str = "",
        catuskoti_corner: str = "K4",
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cpr_fail = build_cpr_v1_receipt(
            lane="refinery",
            branch=",".join(branches),
            verdict="FAIL",
            commit_sha=pre_land_sha or "00000000",
            summary=f"{stage}: {reason}",
            jj_op_id=pre_op_id,
        )
        cpr_hex16 = cpr_fail["digest"].removeprefix("sha256:")[:16].ljust(16, "0")
        gy_res = emit_ganying_event(
            topic="refinery.rejected",
            src="wm-refinery",
            msg=f"rejected {','.join(branches)} at {stage}: {reason[:90]}",
            sutra="辨",
            cpr=f"{cpr_hex16}:fail",
            db_path=self.cfg.ganying_db,
        )
        report = {
            "ok": False,
            "mode": mode,
            "landing_id": landing_id,
            "backend": self.vcs.backend,
            "base_branch": base,
            "branches": branches,
            "failed_stage": stage,
            "reason": reason,
            "catuskoti_corner": catuskoti_corner,
            "manifest_sha256": manifest_sha,
            "ganying": gy_res,
            **(extra or {}),
        }
        self._save_landing_row(
            landing_id=landing_id,
            mode=mode,
            base=base,
            branches=branches,
            status="REJECTED",
            strategy=self.cfg.strategy,
            pre_op_id=pre_op_id,
            post_op_id="",
            pre_land_sha=pre_land_sha,
            landed_sha="",
            backup_ref="",
            corner=catuskoti_corner,
            cpr_digest=cpr_fail["digest"],
            manifest_sha=manifest_sha,
            report=report,
        )
        return report

    def dry_run(
        self,
        *,
        branches: list[str] | None = None,
        cpr_path: str | Path | None = None,
        verify_cmds: list[list[str]] | None = None,
    ) -> dict[str, Any]:
        """Run full 6-stage verification pipeline without mutating target branch."""
        return self._execute_pipeline(
            mode="dry-run",
            branches=branches,
            cpr_path=cpr_path,
            verify_cmds=verify_cmds,
        )

    def land(
        self,
        *,
        branches: list[str] | None = None,
        cpr_path: str | Path | None = None,
        verify_cmds: list[list[str]] | None = None,
    ) -> dict[str, Any]:
        """Run full 6-stage pipeline and land verified branch(es) locally."""
        return self._execute_pipeline(
            mode="land",
            branches=branches,
            cpr_path=cpr_path,
            verify_cmds=verify_cmds,
        )

    def rollback(self, *, landing_id: str | None = None) -> dict[str, Any]:
        """One-command rollback of the latest (or specified) landing."""
        conn = self._connect()
        try:
            if landing_id:
                row = conn.execute("SELECT * FROM landings WHERE landing_id=?", (landing_id,)).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM landings WHERE status='LANDED' ORDER BY rowid DESC LIMIT 1"
                ).fetchone()
        finally:
            conn.close()

        if row is None:
            if self.vcs.backend == "jj":
                rb = self.vcs.rollback(base_branch=self.cfg.base_branch)
                emit_ganying_event(
                    topic="refinery.rollback",
                    src="wm-refinery",
                    msg=f"jj undo rollback on {self.cfg.base_branch}",
                    sutra="息",
                    db_path=self.cfg.ganying_db,
                )
                return rb
            raise RuntimeError("No LANDED record found in refinery ledger to roll back")

        rb = self.vcs.rollback(
            base_branch=row["base_branch"],
            pre_op_id=row["pre_op_id"],
            pre_land_sha=row["pre_land_sha"],
            rollback_id=row["landing_id"],
        )
        with self._tx() as conn:
            conn.execute("UPDATE landings SET status='ROLLED_BACK' WHERE landing_id=?", (row["landing_id"],))
            for br in json.loads(row["branches_json"]):
                conn.execute("UPDATE queue SET status='QUEUED', updated_at=? WHERE branch=?", (_utc_now(), br))
        emit_ganying_event(
            topic="refinery.rollback",
            src="wm-refinery",
            msg=f"rolled back {row['landing_id']} -> {rb['head_sha'][:8]}",
            sutra="息",
            db_path=self.cfg.ganying_db,
        )
        return {"landing_id": row["landing_id"], **rb}

    def manifest(self, *, branches: list[str] | None = None, write: bool = True) -> dict[str, Any]:
        selected, _ = self._resolve_target_branches(branches)
        return build_constellation_manifest(
            self.vcs,
            base=self.cfg.base_branch,
            branches=selected,
            state_dir=self.state_dir,
            write=write,
        )

    def compost(self, *, dry_run: bool = False) -> dict[str, Any]:
        return compost_worktrees(self.vcs, dry_run=dry_run)
