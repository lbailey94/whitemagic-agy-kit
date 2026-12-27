"""VCS backend abstraction for co-located Jujutsu (`jj`) and `git worktree` fallback."""
from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def resolve_jj_bin(explicit: str | Path | None = None) -> str | None:
    """Locate the `jj` binary, checking explicit path, env, PATH, and ~/.local/bin."""
    candidates: list[Path] = []
    if explicit is not None:
        candidates.append(Path(explicit).expanduser())
    env_b = (os.environ.get("WM_JJ_BIN") or "").strip()
    if env_b:
        candidates.append(Path(env_b).expanduser())
    w = shutil.which("jj")
    if w:
        candidates.append(Path(w))
    candidates.append(Path.home() / ".local" / "bin" / "jj")
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def run_cmd(
    argv: list[str],
    *,
    cwd: Path,
    timeout_sec: int = 120,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Execute a subprocess safely (shell=False) with process-group timeout cleanup."""
    t0 = time.perf_counter()
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
            shell=False,
        )
        try:
            stdout, stderr = proc.communicate(timeout=timeout_sec)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            stdout, stderr = proc.communicate()
            return {
                "exit_code": 124,
                "stdout": (stdout or "")[-8192:],
                "stderr": ((stderr or "") + f"\n[timeout after {timeout_sec}s]")[-8192:],
                "timed_out": True,
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
        return {
            "exit_code": rc,
            "stdout": (stdout or "")[-16384:],
            "stderr": (stderr or "")[-16384:],
            "timed_out": False,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }
    except OSError as exc:
        return {
            "exit_code": 127,
            "stdout": "",
            "stderr": str(exc),
            "timed_out": False,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }


def detect_backend(repo: str | Path, preferred: str = "auto", jj_bin: str | None = None) -> str:
    """Detect active VCS backend (`jj` or `git`)."""
    root = Path(repo).resolve()
    pref = (preferred or "auto").strip().lower()
    has_jj_dir = (root / ".jj").is_dir()
    has_git_dir = (root / ".git").exists()
    jj_exe = resolve_jj_bin(jj_bin)

    if pref == "jj":
        if not has_jj_dir:
            raise ValueError(f"Requested jj backend but .jj directory not found in {root}")
        if not jj_exe:
            raise ValueError("Requested jj backend but `jj` binary was not found")
        return "jj"
    if pref == "git":
        if not has_git_dir:
            raise ValueError(f"Requested git backend but .git not found in {root}")
        return "git"
    if has_jj_dir and jj_exe:
        return "jj"
    if has_git_dir:
        return "git"
    raise ValueError(f"Not a git or jj repository: {root}")


def parse_unified_diff(diff_text: str) -> tuple[dict[str, set[int]], list[tuple[str, str]]]:
    """Parse git-style unified diff into {rel_path: set(added_line_numbers)} and added lines."""
    line_map: dict[str, set[int]] = {}
    added_lines: list[tuple[str, str]] = []
    cur_file = ""
    cur_line = 0
    for raw in diff_text.splitlines():
        if raw.startswith("+++ "):
            path_part = raw[4:].strip()
            if path_part.startswith("b/"):
                path_part = path_part[2:]
            cur_file = "" if path_part == "/dev/null" else path_part.lstrip("./")
            continue
        m = HUNK_RE.match(raw)
        if m:
            cur_line = int(m.group(1))
            continue
        if raw.startswith("+") and not raw.startswith("+++"):
            if cur_file:
                line_map.setdefault(cur_file, set()).add(cur_line)
                added_lines.append((cur_file, raw[1:]))
            cur_line += 1
        elif raw.startswith("-") and not raw.startswith("---"):
            continue
        elif raw.startswith(" "):
            cur_line += 1
    return line_map, added_lines


@dataclass
class StagingContext:
    backend: str
    repo_root: Path
    base_branch: str
    branches: list[str]
    staging_dir: Path
    workspace_name: str
    pre_op_id: str
    pre_land_sha: str
    staged_sha: str
    strategy: str
    has_conflict: bool
    conflicted_files: list[str]
    error: str = ""
    jj_bin: str | None = None

    def cleanup(self, *, restore_jj_op: bool = False) -> None:
        """Tear down isolated staging workspace/worktree cleanly."""
        if self.backend == "jj" and self.jj_bin:
            if restore_jj_op and self.pre_op_id:
                run_cmd([self.jj_bin, "op", "restore", self.pre_op_id], cwd=self.repo_root, timeout_sec=30)
            else:
                run_cmd([self.jj_bin, "workspace", "forget", self.workspace_name], cwd=self.repo_root, timeout_sec=30)
        elif self.backend == "git":
            run_cmd(["git", "worktree", "remove", "--force", str(self.staging_dir)], cwd=self.repo_root, timeout_sec=30)
            run_cmd(["git", "worktree", "prune"], cwd=self.repo_root, timeout_sec=20)
        if self.staging_dir.exists():
            shutil.rmtree(self.staging_dir, ignore_errors=True)


class VCSAdapter:
    """Unified adapter over co-located Jujutsu (`jj`) and `git worktree`."""

    def __init__(self, repo_root: str | Path, *, backend: str = "auto", jj_bin: str | None = None) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.jj_bin = resolve_jj_bin(jj_bin)
        self.backend = detect_backend(self.repo_root, preferred=backend, jj_bin=self.jj_bin)

    # ---- Metadata / Inspection ----

    def current_op_or_sha(self, ref: str = "HEAD") -> dict[str, str]:
        if self.backend == "jj" and self.jj_bin:
            op = run_cmd(
                [self.jj_bin, "op", "log", "--limit", "1", "--no-graph", "-T", "id.short(12)"],
                cwd=self.repo_root,
                timeout_sec=15,
            )
            chg = run_cmd(
                [self.jj_bin, "log", "-r", "@", "--no-graph", "-T", 'change_id.short(8) ++ ":" ++ commit_id.short(12)'],
                cwd=self.repo_root,
                timeout_sec=15,
            )
            parts = (chg["stdout"].strip() or ":").split(":", 1)
            return {
                "backend": "jj",
                "jj_op_id": op["stdout"].strip() if op["exit_code"] == 0 else "",
                "jj_change_id": parts[0] if len(parts) > 0 else "",
                "head_sha": parts[1] if len(parts) > 1 else self.resolve_ref(ref),
            }
        return {
            "backend": "git",
            "jj_op_id": "",
            "jj_change_id": "",
            "head_sha": self.resolve_ref(ref),
        }

    def resolve_ref(self, ref: str) -> str:
        if self.backend == "jj" and self.jj_bin:
            r = run_cmd(
                [self.jj_bin, "log", "-r", ref, "--no-graph", "-T", "commit_id"],
                cwd=self.repo_root,
                timeout_sec=15,
            )
            if r["exit_code"] == 0 and r["stdout"].strip():
                return r["stdout"].strip().splitlines()[0].strip()
        r = run_cmd(["git", "rev-parse", ref], cwd=self.repo_root, timeout_sec=15)
        if r["exit_code"] != 0:
            raise RuntimeError(f"Unknown ref '{ref}': {r['stderr'].strip()}")
        return r["stdout"].strip()

    def ref_exists(self, ref: str) -> bool:
        try:
            self.resolve_ref(ref)
            return True
        except RuntimeError:
            return False

    def list_worktrees(self) -> list[dict[str, str]]:
        if self.backend == "jj" and self.jj_bin:
            r = run_cmd([self.jj_bin, "workspace", "list"], cwd=self.repo_root, timeout_sec=15)
            out: list[dict[str, str]] = []
            if r["exit_code"] == 0:
                for ln in r["stdout"].splitlines():
                    ln = ln.strip()
                    if not ln:
                        continue
                    name = ln.split(":", 1)[0].strip()
                    out.append({"name": name, "raw": ln})
            return out
        r = run_cmd(["git", "worktree", "list", "--porcelain"], cwd=self.repo_root, timeout_sec=15)
        items: list[dict[str, str]] = []
        cur: dict[str, str] = {}
        for ln in r["stdout"].splitlines():
            if not ln.strip():
                if cur:
                    items.append(cur)
                    cur = {}
                continue
            if " " in ln:
                k, v = ln.split(" ", 1)
                cur[k.strip()] = v.strip()
            else:
                cur[ln.strip()] = "1"
        if cur:
            items.append(cur)
        return items

    def _find_checked_out_worktree(self, branch: str) -> Path | None:
        """Return worktree path where `refs/heads/<branch>` is checked out, if any."""
        target_ref = f"refs/heads/{branch}"
        r = run_cmd(["git", "worktree", "list", "--porcelain"], cwd=self.repo_root, timeout_sec=15)
        if r["exit_code"] != 0:
            return None
        cur_wt = ""
        for ln in r["stdout"].splitlines():
            if ln.startswith("worktree "):
                cur_wt = ln[9:].strip()
            elif ln.startswith("branch ") and ln[7:].strip() == target_ref and cur_wt:
                return Path(cur_wt)
        return None

    def changed_files(self, base: str, branch: str) -> list[str]:
        if self.backend == "jj" and self.jj_bin:
            r = run_cmd(
                [self.jj_bin, "diff", "-r", f"{base}..{branch}", "--name-only"],
                cwd=self.repo_root,
                timeout_sec=30,
            )
            if r["exit_code"] == 0:
                return sorted({ln.strip().lstrip("./") for ln in r["stdout"].splitlines() if ln.strip()})
        r = run_cmd(["git", "diff", "--name-only", f"{base}...{branch}"], cwd=self.repo_root, timeout_sec=30)
        if r["exit_code"] != 0:
            raise RuntimeError(f"diff --name-only failed for {base}...{branch}: {r['stderr'].strip()}")
        return sorted({ln.strip().lstrip("./") for ln in r["stdout"].splitlines() if ln.strip()})

    def unified_diff(self, base: str, branch: str) -> str:
        if self.backend == "jj" and self.jj_bin:
            r = run_cmd(
                [self.jj_bin, "diff", "-r", f"{base}..{branch}", "--git"],
                cwd=self.repo_root,
                timeout_sec=30,
            )
            if r["exit_code"] == 0:
                return r["stdout"]
        r = run_cmd(["git", "diff", "--unified=0", f"{base}...{branch}"], cwd=self.repo_root, timeout_sec=30)
        if r["exit_code"] != 0:
            raise RuntimeError(f"git diff failed for {base}...{branch}: {r['stderr'].strip()}")
        return r["stdout"]

    def changed_line_map_and_added(self, base: str, branch: str) -> tuple[dict[str, set[int]], list[tuple[str, str]]]:
        return parse_unified_diff(self.unified_diff(base, branch))

    # ---- Isolated Staging & Megamerge / Rebase ----

    def stage(
        self,
        *,
        base: str,
        branches: list[str],
        strategy: str = "auto",
    ) -> StagingContext:
        """Create an isolated staging workspace/worktree and merge/rebase branches onto `base`."""
        if not branches:
            raise ValueError("At least one branch must be provided for staging")
        pre_meta = self.current_op_or_sha(base)
        pre_op_id = pre_meta["jj_op_id"]
        pre_land_sha = self.resolve_ref(base)
        staging_parent = Path(tempfile.mkdtemp(prefix="wm-refinery-stage-"))
        staging_dir = staging_parent / "wt"
        ws_name = f"wm_ref_{int(time.time() * 1000) % 10_000_000}"

        if self.backend == "jj" and self.jj_bin:
            return self._stage_jj(
                base=base,
                branches=branches,
                staging_dir=staging_dir,
                ws_name=ws_name,
                pre_op_id=pre_op_id,
                pre_land_sha=pre_land_sha,
                strategy=strategy,
            )
        return self._stage_git(
            base=base,
            branches=branches,
            staging_dir=staging_dir,
            ws_name=ws_name,
            pre_land_sha=pre_land_sha,
            strategy=strategy,
        )

    def _stage_jj(
        self,
        *,
        base: str,
        branches: list[str],
        staging_dir: Path,
        ws_name: str,
        pre_op_id: str,
        pre_land_sha: str,
        strategy: str,
    ) -> StagingContext:
        assert self.jj_bin is not None
        add_r = run_cmd(
            [self.jj_bin, "workspace", "add", str(staging_dir), "--name", ws_name, "--revision", base],
            cwd=self.repo_root,
            timeout_sec=45,
        )
        if add_r["exit_code"] != 0:
            return StagingContext(
                backend="jj",
                repo_root=self.repo_root,
                base_branch=base,
                branches=list(branches),
                staging_dir=staging_dir,
                workspace_name=ws_name,
                pre_op_id=pre_op_id,
                pre_land_sha=pre_land_sha,
                staged_sha="",
                strategy=strategy,
                has_conflict=True,
                conflicted_files=[],
                error=f"jj workspace add failed: {add_r['stderr'].strip()}",
                jj_bin=self.jj_bin,
            )

        chosen = "megamerge" if (strategy in ("auto", "megamerge") and len(branches) > 1) else (
            "rebase" if strategy == "rebase" else "megamerge"
        )
        if chosen == "rebase" and len(branches) == 1:
            # Isolated rebase of a single branch onto base in staging workspace
            reb_r = run_cmd(
                [self.jj_bin, "rebase", "-b", branches[0], "-d", base],
                cwd=staging_dir,
                timeout_sec=45,
            )
            if reb_r["exit_code"] != 0:
                return StagingContext(
                    backend="jj",
                    repo_root=self.repo_root,
                    base_branch=base,
                    branches=list(branches),
                    staging_dir=staging_dir,
                    workspace_name=ws_name,
                    pre_op_id=pre_op_id,
                    pre_land_sha=pre_land_sha,
                    staged_sha="",
                    strategy="rebase",
                    has_conflict=True,
                    conflicted_files=[],
                    error=f"jj rebase failed: {reb_r['stderr'].strip()}",
                    jj_bin=self.jj_bin,
                )
            new_r = run_cmd(
                [self.jj_bin, "new", branches[0], "-m", f"refinery: stage rebase {branches[0]}"],
                cwd=staging_dir,
                timeout_sec=30,
            )
            target_rev = branches[0]
        else:
            # Megamerge (or 2-parent merge) onto base
            msg = f"refinery: megamerge {', '.join(branches)} -> {base}"
            new_r = run_cmd(
                [self.jj_bin, "new", base, *branches, "-m", msg],
                cwd=staging_dir,
                timeout_sec=45,
            )
            target_rev = "@"

        if new_r["exit_code"] != 0:
            return StagingContext(
                backend="jj",
                repo_root=self.repo_root,
                base_branch=base,
                branches=list(branches),
                staging_dir=staging_dir,
                workspace_name=ws_name,
                pre_op_id=pre_op_id,
                pre_land_sha=pre_land_sha,
                staged_sha="",
                strategy=chosen,
                has_conflict=True,
                conflicted_files=[],
                error=f"jj new merge failed: {new_r['stderr'].strip()}",
                jj_bin=self.jj_bin,
            )

        # Check conflict bit and conflicted file list
        chk = run_cmd(
            [self.jj_bin, "log", "-r", target_rev, "--no-graph", "-T", 'commit_id ++ ":" ++ conflict'],
            cwd=staging_dir,
            timeout_sec=15,
        )
        out_line = chk["stdout"].strip().splitlines()[0] if chk["stdout"].strip() else ":"
        staged_sha, conflict_flag = (out_line.split(":", 1) + ["false"])[:2]
        has_conflict = conflict_flag.strip().lower() == "true"

        conflicted_files: list[str] = []
        if has_conflict:
            res_l = run_cmd([self.jj_bin, "resolve", "--list", "-r", target_rev], cwd=staging_dir, timeout_sec=15)
            for ln in res_l["stdout"].splitlines():
                tok = ln.strip().split()[0] if ln.strip() else ""
                if tok:
                    conflicted_files.append(tok)

        return StagingContext(
            backend="jj",
            repo_root=self.repo_root,
            base_branch=base,
            branches=list(branches),
            staging_dir=staging_dir,
            workspace_name=ws_name,
            pre_op_id=pre_op_id,
            pre_land_sha=pre_land_sha,
            staged_sha=staged_sha.strip(),
            strategy=chosen,
            has_conflict=has_conflict,
            conflicted_files=conflicted_files,
            error=("Merge conflict detected in jj staging revision" if has_conflict else ""),
            jj_bin=self.jj_bin,
        )

    def _stage_git(
        self,
        *,
        base: str,
        branches: list[str],
        staging_dir: Path,
        ws_name: str,
        pre_land_sha: str,
        strategy: str,
    ) -> StagingContext:
        add_r = run_cmd(
            ["git", "worktree", "add", "--detach", str(staging_dir), base],
            cwd=self.repo_root,
            timeout_sec=45,
        )
        if add_r["exit_code"] != 0:
            return StagingContext(
                backend="git",
                repo_root=self.repo_root,
                base_branch=base,
                branches=list(branches),
                staging_dir=staging_dir,
                workspace_name=ws_name,
                pre_op_id="",
                pre_land_sha=pre_land_sha,
                staged_sha="",
                strategy=strategy,
                has_conflict=True,
                conflicted_files=[],
                error=f"git worktree add failed: {add_r['stderr'].strip()}",
            )

        chosen = "rebase" if (strategy == "rebase" and len(branches) == 1) else "merge"
        git_identity = ["-c", "user.name=WhiteMagic Refinery", "-c", "user.email=refinery@whitemagic.local"]

        for br in branches:
            if chosen == "rebase" and len(branches) == 1:
                # Rebase branch commits onto detached staging HEAD (which is at `base`)
                # Use cherry-pick of base..br onto detached HEAD so the source branch ref is untouched
                rev_list = run_cmd(["git", "rev-list", "--reverse", f"{base}..{br}"], cwd=staging_dir, timeout_sec=20)
                commits = [c.strip() for c in rev_list["stdout"].splitlines() if c.strip()]
                if commits:
                    cp_r = run_cmd(["git", *git_identity, "cherry-pick", *commits], cwd=staging_dir, timeout_sec=45)
                    if cp_r["exit_code"] != 0:
                        cfiles = self._git_conflicted_files(staging_dir)
                        run_cmd(["git", "cherry-pick", "--abort"], cwd=staging_dir, timeout_sec=15)
                        return StagingContext(
                            backend="git",
                            repo_root=self.repo_root,
                            base_branch=base,
                            branches=list(branches),
                            staging_dir=staging_dir,
                            workspace_name=ws_name,
                            pre_op_id="",
                            pre_land_sha=pre_land_sha,
                            staged_sha="",
                            strategy=chosen,
                            has_conflict=True,
                            conflicted_files=cfiles,
                            error=f"git rebase/cherry-pick conflict for {br}: {(cp_r['stderr'] or cp_r['stdout']).strip()[:300]}",
                        )
            else:
                mg_r = run_cmd(
                    ["git", *git_identity, "merge", "--no-ff", "-m", f"refinery: merge {br} into {base}", br],
                    cwd=staging_dir,
                    timeout_sec=45,
                )
                if mg_r["exit_code"] != 0:
                    cfiles = self._git_conflicted_files(staging_dir)
                    run_cmd(["git", "merge", "--abort"], cwd=staging_dir, timeout_sec=15)
                    return StagingContext(
                        backend="git",
                        repo_root=self.repo_root,
                        base_branch=base,
                        branches=list(branches),
                        staging_dir=staging_dir,
                        workspace_name=ws_name,
                        pre_op_id="",
                        pre_land_sha=pre_land_sha,
                        staged_sha="",
                        strategy=chosen,
                        has_conflict=True,
                        conflicted_files=cfiles,
                        error=f"git merge conflict for {br}: {(mg_r['stderr'] or mg_r['stdout']).strip()[:300]}",
                    )

        head_r = run_cmd(["git", "rev-parse", "HEAD"], cwd=staging_dir, timeout_sec=15)
        staged_sha = head_r["stdout"].strip() if head_r["exit_code"] == 0 else ""
        return StagingContext(
            backend="git",
            repo_root=self.repo_root,
            base_branch=base,
            branches=list(branches),
            staging_dir=staging_dir,
            workspace_name=ws_name,
            pre_op_id="",
            pre_land_sha=pre_land_sha,
            staged_sha=staged_sha,
            strategy=chosen,
            has_conflict=False,
            conflicted_files=[],
        )

    @staticmethod
    def _git_conflicted_files(cwd: Path) -> list[str]:
        st = run_cmd(["git", "diff", "--name-only", "--diff-filter=U"], cwd=cwd, timeout_sec=15)
        return [ln.strip() for ln in st["stdout"].splitlines() if ln.strip()]

    # ---- Commit / Land / Rollback ----

    def land_staged(self, ctx: StagingContext, *, landing_id: str) -> dict[str, Any]:
        """Advance local target branch/bookmark to the verified staged revision."""
        if ctx.has_conflict or not ctx.staged_sha:
            raise RuntimeError("Cannot land conflicted or unstaged context")

        if self.backend == "jj" and self.jj_bin:
            rev = ctx.branches[0] if (ctx.strategy == "rebase" and len(ctx.branches) == 1) else "@"
            set_r = run_cmd(
                [self.jj_bin, "bookmark", "set", ctx.base_branch, "-r", rev],
                cwd=ctx.staging_dir,
                timeout_sec=30,
            )
            if set_r["exit_code"] != 0:
                raise RuntimeError(f"jj bookmark set failed: {set_r['stderr'].strip()}")
            # Forget staging workspace while keeping landed revision intact
            run_cmd([self.jj_bin, "workspace", "forget", ctx.workspace_name], cwd=self.repo_root, timeout_sec=30)
            if ctx.staging_dir.exists():
                shutil.rmtree(ctx.staging_dir, ignore_errors=True)
            post_meta = self.current_op_or_sha(ctx.base_branch)
            landed_sha = self.resolve_ref(ctx.base_branch)
            return {
                "backend": "jj",
                "base_branch": ctx.base_branch,
                "pre_op_id": ctx.pre_op_id,
                "post_op_id": post_meta["jj_op_id"],
                "pre_land_sha": ctx.pre_land_sha,
                "landed_sha": landed_sha,
                "backup_ref": f"jj:op:{ctx.pre_op_id}",
            }

        # Git mode: create non-destructive backup ref first
        backup_ref = f"refs/wm-refinery/backup/{landing_id}"
        bk_r = run_cmd(["git", "update-ref", backup_ref, ctx.pre_land_sha], cwd=self.repo_root, timeout_sec=15)
        if bk_r["exit_code"] != 0:
            raise RuntimeError(f"Failed to record backup ref {backup_ref}: {bk_r['stderr'].strip()}")

        checked_wt = self._find_checked_out_worktree(ctx.base_branch)
        if checked_wt is not None:
            dirty = run_cmd(["git", "status", "--porcelain"], cwd=checked_wt, timeout_sec=15)
            if dirty["stdout"].strip():
                raise RuntimeError(
                    f"Target branch '{ctx.base_branch}' is checked out with dirty working tree at {checked_wt}; refusing to overwrite"
                )
            ff_r = run_cmd(["git", "merge", "--ff-only", ctx.staged_sha], cwd=checked_wt, timeout_sec=30)
            if ff_r["exit_code"] != 0:
                raise RuntimeError(f"git merge --ff-only failed at {checked_wt}: {ff_r['stderr'].strip()}")
        else:
            up_r = run_cmd(
                ["git", "update-ref", f"refs/heads/{ctx.base_branch}", ctx.staged_sha, ctx.pre_land_sha],
                cwd=self.repo_root,
                timeout_sec=15,
            )
            if up_r["exit_code"] != 0:
                raise RuntimeError(f"git update-ref failed: {up_r['stderr'].strip()}")

        ctx.cleanup(restore_jj_op=False)
        landed_sha = self.resolve_ref(ctx.base_branch)
        return {
            "backend": "git",
            "base_branch": ctx.base_branch,
            "pre_op_id": "",
            "post_op_id": "",
            "pre_land_sha": ctx.pre_land_sha,
            "landed_sha": landed_sha,
            "backup_ref": backup_ref,
        }

    def rollback(
        self,
        *,
        base_branch: str,
        pre_op_id: str = "",
        pre_land_sha: str = "",
        rollback_id: str = "manual",
    ) -> dict[str, Any]:
        """One-command non-destructive rollback via `jj op restore` or git branch restore."""
        if self.backend == "jj" and self.jj_bin:
            if pre_op_id:
                r = run_cmd([self.jj_bin, "op", "restore", pre_op_id], cwd=self.repo_root, timeout_sec=30)
                cmd_used = f"jj op restore {pre_op_id}"
            else:
                r = run_cmd([self.jj_bin, "undo", "--allow-cross-workspace"], cwd=self.repo_root, timeout_sec=30)
                cmd_used = "jj undo --allow-cross-workspace"
            if r["exit_code"] != 0:
                raise RuntimeError(f"{cmd_used} failed: {r['stderr'].strip()}")
            post_meta = self.current_op_or_sha(base_branch)
            return {
                "ok": True,
                "backend": "jj",
                "command": cmd_used,
                "restored_op_id": post_meta["jj_op_id"],
                "head_sha": self.resolve_ref(base_branch),
            }

        if not pre_land_sha:
            raise ValueError("git rollback requires pre_land_sha from landing record")

        cur_sha = self.resolve_ref(base_branch)
        pre_rb_ref = f"refs/wm-refinery/pre-rollback/{rollback_id}"
        run_cmd(["git", "update-ref", pre_rb_ref, cur_sha], cwd=self.repo_root, timeout_sec=15)

        checked_wt = self._find_checked_out_worktree(base_branch)
        if checked_wt is not None:
            dirty = run_cmd(["git", "status", "--porcelain"], cwd=checked_wt, timeout_sec=15)
            if dirty["stdout"].strip():
                raise RuntimeError(
                    f"Target branch '{base_branch}' has dirty working tree at {checked_wt}; refusing rollback"
                )
            rs_r = run_cmd(["git", "reset", "--hard", pre_land_sha], cwd=checked_wt, timeout_sec=30)
            if rs_r["exit_code"] != 0:
                raise RuntimeError(f"git reset --hard failed: {rs_r['stderr'].strip()}")
        else:
            up_r = run_cmd(
                ["git", "update-ref", f"refs/heads/{base_branch}", pre_land_sha, cur_sha],
                cwd=self.repo_root,
                timeout_sec=15,
            )
            if up_r["exit_code"] != 0:
                raise RuntimeError(f"git update-ref rollback failed: {up_r['stderr'].strip()}")

        return {
            "ok": True,
            "backend": "git",
            "command": f"git reset/update-ref {base_branch} -> {pre_land_sha[:12]}",
            "pre_rollback_backup_ref": pre_rb_ref,
            "head_sha": self.resolve_ref(base_branch),
        }
