"""End-to-end tests for bin/wm-refinery and tools/wm-refinery on real jj (0.48+) & git repos."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
REFINERY_BIN = REPO_ROOT / "bin" / "wm-refinery"
PKG_DIR = REPO_ROOT / "tools" / "wm-refinery"

# Load wm_refinery package directly from worktree
_SPEC = importlib.util.spec_from_file_location(
    "wm_refinery",
    str(PKG_DIR / "__init__.py"),
    submodule_search_locations=[str(PKG_DIR)],
)
assert _SPEC is not None and _SPEC.loader is not None
_PKG = importlib.util.module_from_spec(_SPEC)
sys.modules["wm_refinery"] = _PKG
_SPEC.loader.exec_module(_PKG)

from wm_refinery import (  # noqa: E402
    RefineryConfig,
    WorktreeRefinery,
    build_cpr_v1_receipt,
    evaluate_catuskoti_conflicts,
    lint_cpr,
)
from wm_refinery.vcs import resolve_jj_bin  # noqa: E402

JJ_BIN = resolve_jj_bin()


def _run(cmd: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, check=check, capture_output=True, text=True)


def _init_git_repo(root: Path, *, colocate_jj: bool = False) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], root)
    _run(["git", "config", "user.email", "refinery-test@example.invalid"], root)
    _run(["git", "config", "user.name", "Refinery Test"], root)
    (root / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
    (root / "test_app.py").write_text(
        "from app import greet\n\ndef test_greet():\n    assert greet() == 'hello'\n",
        encoding="utf-8",
    )
    _run(["git", "add", "app.py", "test_app.py"], root)
    _run(["git", "commit", "-m", "init main"], root)

    if colocate_jj:
        assert JJ_BIN is not None
        _run([JJ_BIN, "git", "init", "--colocate"], root)
        _run([JJ_BIN, "config", "set", "--repo", "user.name", "Refinery Test"], root)
        _run([JJ_BIN, "config", "set", "--repo", "user.email", "refinery-test@example.invalid"], root)
    return root


def _add_branch(root: Path, branch: str, files: dict[str, str], *, colocate_jj: bool = False) -> None:
    _run(["git", "checkout", "-b", branch, "main"], root)
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        _run(["git", "add", rel], root)
    _run(["git", "commit", "-m", f"commit on {branch}"], root)
    _run(["git", "checkout", "main"], root)
    if colocate_jj and JJ_BIN:
        _run([JJ_BIN, "git", "import"], root)


class TestGitWorktreeRefinery:
    def test_git_enqueue_dry_run_land_and_rollback(self, tmp_path: Path):
        repo = _init_git_repo(tmp_path / "git_repo", colocate_jj=False)
        _add_branch(repo, "feat/lane-a", {"mod_a.py": "def alpha():\n    return 1\n"})
        _add_branch(repo, "feat/lane-b", {"mod_b.py": "def beta():\n    return 2\n"})
        gy_db = tmp_path / "ganying.db"

        cfg = RefineryConfig(
            repo_root=repo,
            base_branch="main",
            backend="git",
            ganying_db=gy_db,
            verify_cmds=([sys.executable, "-m", "pytest", "-q", "test_app.py"],),
            emit_phases=True,
        )
        ref = WorktreeRefinery(cfg)
        assert ref.enqueue("feat/lane-a", lane="a")["ok"] is True
        assert ref.enqueue("feat/lane-b", lane="b")["ok"] is True

        pre_main = ref.vcs.resolve_ref("main")
        dry = ref.dry_run()
        assert dry["ok"] is True
        assert dry["mode"] == "dry-run"
        assert dry["backend"] == "git"
        assert dry["catuskoti"]["corner"] == "K4"
        assert dry["cpr_lint"]["valid"] is True
        assert dry["cpr_lint"]["byte_size"] <= 600
        # Dry-run must NOT mutate main
        assert ref.vcs.resolve_ref("main") == pre_main
        assert not (repo / "mod_a.py").exists()

        landed = ref.land()
        assert landed["ok"] is True
        assert landed["mode"] == "land"
        assert landed["pushed"] is False
        assert (repo / "mod_a.py").is_file()
        assert (repo / "mod_b.py").is_file()
        assert ref.vcs.resolve_ref("main") != pre_main
        assert landed["manifest"]["manifest_sha256"]
        assert (ref.state_dir / "bitemporal_chain.jsonl").is_file()

        # Verify Gan Ying v2 events emitted
        conn = sqlite3.connect(str(gy_db))
        topics = [r[0] for r in conn.execute("SELECT topic FROM events ORDER BY seq ASC").fetchall()]
        conn.close()
        assert "refinery.queued" in topics
        assert "refinery.dry_run" in topics
        assert "refinery.landed" in topics

        # 1-command rollback restores pre_main cleanly
        rb = ref.rollback()
        assert rb["ok"] is True
        assert ref.vcs.resolve_ref("main") == pre_main
        assert not (repo / "mod_a.py").exists()

    def test_git_conflict_detection_blocks_cleanly(self, tmp_path: Path):
        repo = _init_git_repo(tmp_path / "git_conflict", colocate_jj=False)
        _add_branch(repo, "feat/c1", {"app.py": "def greet():\n    return 'hi-1'\n"})
        _add_branch(repo, "feat/c2", {"app.py": "def greet():\n    return 'hi-2'\n"})
        gy_db = tmp_path / "gy_conflict.db"

        ref = WorktreeRefinery(RefineryConfig(repo_root=repo, backend="git", ganying_db=gy_db))
        pre_main = ref.vcs.resolve_ref("main")
        res = ref.land(branches=["feat/c1", "feat/c2"])
        assert res["ok"] is False
        assert res["failed_stage"] == "isolated_staging"
        assert "app.py" in res.get("conflicted_files", [])
        assert ref.vcs.resolve_ref("main") == pre_main

        conn = sqlite3.connect(str(gy_db))
        topics = [r[0] for r in conn.execute("SELECT topic FROM events").fetchall()]
        conn.close()
        assert "refinery.rejected" in topics

    def test_symbol_precheck_strict_blocks_same_symbol(self, tmp_path: Path):
        repo = _init_git_repo(tmp_path / "git_sym", colocate_jj=False)
        _add_branch(repo, "feat/s1", {"app.py": "def greet():\n    return 'one'\n"})
        _add_branch(repo, "feat/s2", {"app.py": "def greet():\n    return 'two'\n"})
        ref = WorktreeRefinery(RefineryConfig(repo_root=repo, backend="git", strict_symbols=True))
        res = ref.dry_run(branches=["feat/s1", "feat/s2"])
        assert res["ok"] is False
        assert res["failed_stage"] == "path_symbol_precheck"
        assert "app.py::greet" in res["precheck"]["overlapping_symbols"]


@pytest.mark.skipif(JJ_BIN is None, reason="jj binary not installed")
class TestJujutsuColocatedRefinery:
    def test_jj_megamerge_dry_run_land_and_op_restore_rollback(self, tmp_path: Path):
        repo = _init_git_repo(tmp_path / "jj_repo", colocate_jj=True)
        _add_branch(repo, "feat/jj-a", {"jj_a.py": "VAL_A = 10\n"}, colocate_jj=True)
        _add_branch(repo, "feat/jj-b", {"jj_b.py": "VAL_B = 20\n"}, colocate_jj=True)
        gy_db = tmp_path / "jj_gy.db"

        ref = WorktreeRefinery(
            RefineryConfig(
                repo_root=repo,
                base_branch="main",
                backend="jj",
                ganying_db=gy_db,
                verify_cmds=([sys.executable, "-c", "import jj_a, jj_b; assert jj_a.VAL_A + jj_b.VAL_B == 30"],),
                emit_phases=True,
            )
        )
        assert ref.vcs.backend == "jj"
        pre_main = ref.vcs.resolve_ref("main")

        dry = ref.dry_run(branches=["feat/jj-a", "feat/jj-b"])
        assert dry["ok"] is True
        assert dry["backend"] == "jj"
        assert ref.vcs.resolve_ref("main") == pre_main

        landed = ref.land(branches=["feat/jj-a", "feat/jj-b"])
        assert landed["ok"] is True
        assert landed["backend"] == "jj"
        assert landed["pre_op_id"]
        assert landed["landed_sha"] != pre_main

        # Verify both files exist in landed main commit tree
        ls_tree = _run(["git", "ls-tree", "--name-only", "main"], repo)
        assert "jj_a.py" in ls_tree.stdout
        assert "jj_b.py" in ls_tree.stdout

        # 1-command rollback via jj op restore
        rb = ref.rollback()
        assert rb["ok"] is True
        assert rb["backend"] == "jj"
        assert "jj op restore" in rb["command"]
        assert ref.vcs.resolve_ref("main") == pre_main

    def test_jj_conflict_detection_blocks_and_cleans_up(self, tmp_path: Path):
        repo = _init_git_repo(tmp_path / "jj_conflict", colocate_jj=True)
        _add_branch(repo, "feat/jc1", {"app.py": "def greet():\n    return 'jj-1'\n"}, colocate_jj=True)
        _add_branch(repo, "feat/jc2", {"app.py": "def greet():\n    return 'jj-2'\n"}, colocate_jj=True)
        ref = WorktreeRefinery(RefineryConfig(repo_root=repo, backend="jj"))
        pre_main = ref.vcs.resolve_ref("main")
        res = ref.dry_run(branches=["feat/jc1", "feat/jc2"])
        assert res["ok"] is False
        assert res["failed_stage"] == "isolated_staging"
        assert "app.py" in res.get("conflicted_files", [])
        assert ref.vcs.resolve_ref("main") == pre_main


class TestCatuskotiAndCprAndGen123:
    def test_catuskoti_detects_k3_contradiction_and_k2_lock_violation(self):
        # K3: Contradiction across branches
        k3 = evaluate_catuskoti_conflicts(
            {
                "lane-a": [("cfg.yaml", "allow_neon_above_80k: false")],
                "lane-b": [("cfg.yaml", "allow_neon_above_80k: true")],
            }
        )
        assert k3["corner"] == "K3"
        assert k3["ok"] is False
        assert k3["blocked"] is True

        # K2: Immutable policy lock violated
        k2 = evaluate_catuskoti_conflicts({"lane-bad": [("env.sh", "NO_CLAUDE=0")]})
        assert k2["corner"] == "K2"
        assert k2["ok"] is False

        # K1: Consistent policy assertion
        k1 = evaluate_catuskoti_conflicts(
            {
                "lane-a": [("env.sh", "NO_CLAUDE=1")],
                "lane-b": [("env.sh", "NO_CLAUDE=1")],
            }
        )
        assert k1["corner"] == "K1"
        assert k1["ok"] is True

    def test_cpr_v1_lint_budget_sha256_and_rust_verifier(self, tmp_path: Path, monkeypatch):
        built = build_cpr_v1_receipt(
            lane="lane4",
            branch="feat/c070-worktree-refinery-jj",
            verdict="PASS",
            commit_sha="abc123456789",
            summary="Refinery jj+git verified",
            hmac_key="unit-test-key",
        )
        assert built["byte_size"] <= 600
        ok_res = lint_cpr(built["receipt"], hmac_key="unit-test-key")
        assert ok_res["valid"] is True
        assert ok_res["byte_size"] <= 600
        assert ok_res["sig_status"] == "hmac-verified"

        # Tampered SHA-256 fails closed
        tampered = dict(built["receipt"])
        tampered["summary"] = "tampered summary"
        bad_sha = lint_cpr(tampered, hmac_key="unit-test-key")
        assert bad_sha["valid"] is False
        assert any("SHA256_MISMATCH" in e for e in bad_sha["errors"])

        # >600B receipt fails closed
        oversized = {"schema": "cpr-v1", "summary": "x" * 650, "sha256": "0" * 64}
        bad_len = lint_cpr(oversized)
        assert bad_len["valid"] is False
        assert any("CPR_EXCEEDS_600B" in e for e in bad_len["errors"])

        # Rust continuity-receipt-verify-rs integration (mocked fail-closed UNTRUSTED & TRUSTED)
        fake_rs = tmp_path / "continuity-receipt-verify-rs"
        fake_rs.write_text(
            "#!/usr/bin/env python3\nimport json\nprint(json.dumps({'verdict':'UNTRUSTED','errors':['bad sig']}))\n",
            encoding="utf-8",
        )
        fake_rs.chmod(fake_rs.stat().st_mode | stat.S_IXUSR)
        bundle = tmp_path / "bundle.json"
        bundle.write_text(json.dumps({"spec": "continuity-receipt/0.7", "task_id": "t1", "receipts": [{"id": 1}]}))
        res_untrusted = lint_cpr(bundle, rust_verify_bin=fake_rs)
        assert res_untrusted["valid"] is False
        assert res_untrusted["sig_status"] == "rust-untrusted"

        fake_rs.write_text(
            "#!/usr/bin/env python3\nimport json\nprint(json.dumps({'verdict':'TRUSTED','errors':[]}))\n",
            encoding="utf-8",
        )
        res_trusted = lint_cpr(bundle, rust_verify_bin=fake_rs)
        assert res_trusted["valid"] is True
        assert res_trusted["sig_status"] == "rust-trusted"

    def test_cli_enforces_no_push_and_turn0_crystal_pinning(self, tmp_path: Path):
        repo = _init_git_repo(tmp_path / "cli_repo", colocate_jj=False)
        _add_branch(repo, "feat/c", {"c.py": "C = 1\n"})
        crystal = tmp_path / "LATEST_TURN0_CRYSTAL.md"
        crystal.write_text("# Turn 0\nsha pinned\n", encoding="utf-8")

        env = dict(os.environ)
        env["NO_PUSH"] = "1"
        env["WM_GANYING_DB"] = str(tmp_path / "cli_gy.db")

        # --allow-push under NO_PUSH=1 fails closed
        p_push = subprocess.run(
            [sys.executable, str(REFINERY_BIN), "--repo", str(repo), "land", "--branch", "feat/c", "--allow-push"],
            env=env,
            capture_output=True,
            text=True,
        )
        assert p_push.returncode == 2
        assert "ERR_NO_PUSH_POLICY_LOCK" in p_push.stdout

        # Valid Turn-0 crystal pin passes dry-run via CLI
        p_ok = subprocess.run(
            [
                sys.executable,
                str(REFINERY_BIN),
                "--repo",
                str(repo),
                "--json",
                "dry-run",
                "--branch",
                "feat/c",
                "--pin-crystal",
                str(crystal),
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        assert p_ok.returncode == 0, p_ok.stdout + p_ok.stderr
        payload = json.loads(p_ok.stdout)
        assert payload["ok"] is True

        # Wrong Turn-0 crystal SHA fails closed
        p_bad = subprocess.run(
            [
                sys.executable,
                str(REFINERY_BIN),
                "--repo",
                str(repo),
                "--json",
                "dry-run",
                "--branch",
                "feat/c",
                "--pin-crystal",
                str(crystal),
                "--pin-crystal-sha",
                "deadbeef",
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        assert p_bad.returncode == 2
        assert json.loads(p_bad.stdout)["failed_stage"] == "turn0_crystal_pin"

    def test_landlock_sandbox_verifier_wrapper(self, tmp_path: Path):
        from wm_refinery.gen123 import resolve_sandbox_bin

        sbin = resolve_sandbox_bin()
        if not sbin:
            pytest.skip("wm-sandbox binary not available")
        repo = _init_git_repo(tmp_path / "sb_repo", colocate_jj=False)
        _add_branch(repo, "feat/sb", {"sb.py": "OK = True\n"})
        ref = WorktreeRefinery(
            RefineryConfig(
                repo_root=repo,
                backend="git",
                state_dir=tmp_path / "state",
                ganying_db=tmp_path / "gy.db",
                verify_cmds=([sys.executable, "-c", "import sb; assert sb.OK is True"],),
                sandbox=True,
                require_sandbox=True,
            )
        )
        res = ref.dry_run(branches=["feat/sb"])
        assert res["ok"] is True, res
        assert res["verifier"]["sandboxed"] is True
