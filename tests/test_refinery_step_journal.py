"""Comprehensive unit & integration tests for bin/wm-step-journal and refinery_mav.py."""
from __future__ import annotations

import ast
import importlib.machinery
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
JOURNAL_BIN = REPO_ROOT / "bin" / "wm-step-journal"
REFINERY_SCRIPT = (
    REPO_ROOT / "plugin" / "skills" / "agent-orchestration-patterns" / "scripts" / "refinery_mav.py"
)
SUTRA_BIN = REPO_ROOT / "bin" / "wm-sutra-cpr"


def _load_module(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    loader.exec_module(mod)
    return mod


sj = _load_module("wm_step_journal_test", JOURNAL_BIN)
ref = _load_module("refinery_mav_test", REFINERY_SCRIPT)
sutra = _load_module("wm_sutra_cpr_for_refinery_test", SUTRA_BIN)


def _init_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "bot" + "@" + "example.invalid"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test Bot"], cwd=path, check=True)
    (path / "README.md").write_text("# test repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)
    return path


class TestStepJournal:
    def test_wal_mode_and_synchronous_full(self, tmp_path: Path):
        db = tmp_path / "journal.db"
        journal = sj.StepJournal(db)
        info = journal.init_schema()
        assert info["journal_mode"] == "wal"
        assert info["synchronous"] == 2  # FULL
        assert db.is_file()

    def test_run_scoping_and_idempotent_recording(self, tmp_path: Path):
        db = tmp_path / "journal.db"
        j = sj.StepJournal(db)
        r1 = j.open_run("run-a", label="alpha", metadata={"lane": "a"})
        assert r1["created"] is True
        r1_dup = j.open_run("run-a", label="alpha")
        assert r1_dup["created"] is False

        first = j.record_step("run-a", "build", status="COMPLETED", input_data={"k": 1}, output={"ok": True}, exit_code=0)
        assert first["cached"] is False
        assert first["replayed"] is False
        assert first["step"]["attempt"] == 1

        # Re-recording same (run_id, step_key, idempotency_key) replays without mutating output
        second = j.record_step("run-a", "build", status="FAILED", input_data={"k": 1}, output={"ok": False}, exit_code=9)
        assert second["cached"] is True
        assert second["replayed"] is True
        assert second["step"]["status"] == "COMPLETED"
        assert second["step"]["output"] == {"ok": True}
        assert second["step"]["exit_code"] == 0

        # Same step_key in a different run_id is isolated
        other = j.record_step("run-b", "build", status="COMPLETED", input_data={"k": 1}, output={"run": "b"}, exit_code=0)
        assert other["cached"] is False
        assert other["step"]["output"] == {"run": "b"}

        # Different input produces a different idempotency key
        diff_in = j.record_step("run-a", "build", status="COMPLETED", input_data={"k": 2}, output={"k": 2}, exit_code=0)
        assert diff_in["cached"] is False

        st_a = j.status("run-a")
        assert st_a["total_steps"] == 2
        assert st_a["cache_hits"] == 1
        st_all = j.status()
        assert st_all["total_runs"] == 2
        assert st_all["total_steps"] == 3

    def test_crash_recovery_and_replay_plan(self, tmp_path: Path):
        db = tmp_path / "journal.db"
        j = sj.StepJournal(db)
        j.open_run("run-crash")
        j.record_step("run-crash", "step1", status="COMPLETED", input_data={"n": 1}, output={"v": 42})
        begun = j.begin_step("run-crash", "step2", input_data={"n": 2})
        assert begun["step"]["status"] == "RUNNING"

        # Simulate crash leaving step2 in RUNNING
        plan_before = j.replay_plan("run-crash")
        assert len(plan_before["replayable_steps"]) == 1
        assert len(plan_before["retry_needed_steps"]) == 1
        assert plan_before["all_replayable"] is False

        rec = j.recover_stale("run-crash", reason="sigkill")
        assert rec["recovered_count"] == 1
        assert rec["steps"][0]["step_key"] == "step2"
        assert rec["steps"][0]["status"] == "FAILED"

        # step1 still replays from cache; step2 restarts at attempt=2
        s1 = j.begin_step("run-crash", "step1", input_data={"n": 1})
        assert s1["replayed"] is True and s1["cached"] is True
        assert s1["step"]["output"] == {"v": 42}

        s2 = j.begin_step("run-crash", "step2", input_data={"n": 2})
        assert s2["replayed"] is False and s2["step"]["attempt"] == 2
        j.record_step("run-crash", "step2", status="COMPLETED", input_data={"n": 2}, output={"v": 99})

        plan_after = j.replay_plan("run-crash")
        assert plan_after["all_replayable"] is True

    def test_command_step_exec_replays_cached_output(self, tmp_path: Path):
        db = tmp_path / "journal.db"
        marker = tmp_path / "counter.txt"
        cmd = [
            sys.executable,
            "-c",
            f"from pathlib import Path; p=Path({str(marker)!r}); "
            "n=int(p.read_text()) if p.exists() else 0; p.write_text(str(n+1)); print(f'count={n+1}')",
        ]
        j = sj.StepJournal(db)
        first = j.run_command_step("run-exec", "bump", cmd)
        assert first["cached"] is False
        assert first["step"]["exit_code"] == 0
        assert "count=1" in first["step"]["output"]["stdout"]

        second = j.run_command_step("run-exec", "bump", cmd)
        assert second["cached"] is True
        assert second["replayed"] is True
        assert "count=1" in second["step"]["output"]["stdout"]
        assert marker.read_text() == "1"

    def test_export_deterministic_sha256_and_close(self, tmp_path: Path):
        db = tmp_path / "journal.db"
        j = sj.StepJournal(db)
        j.open_run("run-exp", label="export-test")
        j.record_step("run-exp", "s1", status="COMPLETED", input_data={"x": 1}, output={"y": 2})
        j.close_run("run-exp", status="COMPLETED", metadata={"verdict": "PASS"})
        exp1 = j.export_run("run-exp")
        exp2 = j.export_run("run-exp")
        assert exp1["export_sha256"] == exp2["export_sha256"]
        assert len(exp1["export_sha256"]) == 64
        assert exp1["run"]["status"] == "COMPLETED"
        assert len(exp1["events"]) >= 3

        runs = j.list_runs(status="COMPLETED")
        assert [r["run_id"] for r in runs] == ["run-exp"]

    def test_cli_roundtrip(self, tmp_path: Path):
        db = tmp_path / "cli.db"
        base = [sys.executable, str(JOURNAL_BIN), "--db", str(db)]
        r_init = subprocess.run(base + ["init"], capture_output=True, text=True, check=True)
        assert json.loads(r_init.stdout)["journal_mode"] == "wal"

        subprocess.run(base + ["open", "--run-id", "cli-1", "--label", "smoke"], check=True, capture_output=True)
        r_exec = subprocess.run(
            base + ["exec", "--run-id", "cli-1", "--step", "echo", "--", sys.executable, "-c", "print('ok')"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert json.loads(r_exec.stdout)["cached"] is False
        r_replay = subprocess.run(
            base + ["exec", "--run-id", "cli-1", "--step", "echo", "--", sys.executable, "-c", "print('ok')"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert json.loads(r_replay.stdout)["cached"] is True
        out_json = tmp_path / "export.json"
        subprocess.run(base + ["export", "--run-id", "cli-1", "--out", str(out_json)], check=True, capture_output=True)
        loaded = json.loads(out_json.read_text(encoding="utf-8"))
        assert loaded["run"]["run_id"] == "cli-1"
        assert len(loaded["steps"]) == 1


class TestRefineryMAV:
    def test_git_worktree_all_3_aspects_pass_and_emit_cpr(self, tmp_path: Path):
        wt = _init_git_repo(tmp_path / "wt-pass")
        (wt / "src").mkdir()
        (wt / "src" / "mod.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
        db = tmp_path / "refinery.db"
        cfg = ref.RefineryConfig(
            worktree=wt,
            track="c052",
            lane="refinery",
            allowed_paths=("src/",),
            test_cmds=([sys.executable, "-c", "import sys; sys.path.insert(0, 'src'); import mod; assert mod.add(2,3)==5"],),
            journal_db=db,
            run_id="mav-pass-1",
            ref_path="plugin/scripts/refinery_mav.py",
        )
        res = ref.run_refinery(cfg)
        assert res["verdict"] == "PASS"
        assert res["passed"] is True
        assert res["attempts"] == 1
        assert len(res["aspects"]) == 3
        assert all(a["passed"] for a in res["aspects"])

        cpr = res["sutra_cpr"]
        assert cpr["valid"] is True
        assert cpr["byte_size"] <= 350
        lint = sutra.lint_wire(cpr["wire"], max_bytes=350)
        assert lint["valid"] is True
        assert lint["parsed"]["verdict"] == "PASS"

        # Re-running same run_id replays cached aspect results from SQLite WAL journal
        res2 = ref.run_refinery(cfg)
        assert res2["passed"] is True
        assert all(a["replayed"] for a in res2["aspects"])
        journal = sj.StepJournal(db)
        assert journal.status("mav-pass-1")["cache_hits"] == 4  # 3 aspects + sutra_cpr

    def test_scope_ast_lease_catches_out_of_scope_forbidden_symlink_and_syntax(self, tmp_path: Path):
        wt = _init_git_repo(tmp_path / "wt-scope")
        (wt / "src").mkdir()
        (wt / "src" / "bad.py").write_text("def broken(:\n", encoding="utf-8")
        (wt / "other.txt").write_text("nope\n", encoding="utf-8")
        (wt / ".env").write_text("SECRET=1\n", encoding="utf-8")
        outside = tmp_path / "outside.txt"
        outside.write_text("ext\n", encoding="utf-8")
        os.symlink(outside, wt / "src" / "escape.py")

        changed = ["src/bad.py", "other.txt", ".env", "src/escape.py", "../evil.py"]
        cfg = ref.RefineryConfig(worktree=wt, allowed_paths=("src/",))
        asp = ref.check_scope_ast_lease(cfg, changed)
        assert asp["passed"] is False
        joined = "\n".join(asp["reasons"])
        assert "AST_SYNTAX_ERROR" in joined
        assert "OUT_OF_SCOPE" in joined
        assert "FORBIDDEN_PATH" in joined
        assert "SYMLINK_ESCAPE" in joined
        assert "PATH_TRAVERSAL" in joined

    def test_policy_zero_pii_and_regression_scanner(self):
        fake_home = "/" + "ho" + "me/alice/secret"
        fake_key = "-----" + "BEGIN RSA PRIVATE KEY" + "-----"
        fake_aws = "AK" + "IA" + "0123456789ABCDEF"
        fake_model = "cl" + "aude-3-5-sonnet"
        fake_push = "git " + "push origin main"
        fake_ea = "Corri" + "gibility " + "R2 proposal"
        fake_email = "user" + "@" + "realdomain.example"
        fake_ip = "192." + "168." + "1.42"
        lines = [
            ("src/a.py", f"p = '{fake_home}'"),
            ("src/a.py", f"k = '{fake_key}'"),
            ("src/a.py", f"a = '{fake_aws}'"),
            ("src/a.py", f"e = '{fake_email}'"),
            ("src/a.py", f"ip = '{fake_ip}'"),
            ("src/a.py", "loop = '127.0.0.1'"),
            ("src/a.py", f"m = '{fake_model}'"),
            ("src/a.py", fake_push),
            ("docs/note.md", fake_ea),
        ]
        findings = ref.scan_added_lines_for_policy_and_pii(lines)
        blob = "\n".join(findings)
        assert "HOME_PATH_LEAK" in blob
        assert "PRIVATE_KEY_LEAK" in blob
        assert "AWS_KEY_LEAK" in blob
        assert "EMAIL_PII" in blob
        assert "IPV4_PII" in blob
        assert "NO_CLAUDE_POLICY" in blob
        assert "RED_LANE_PUSH_POLICY" in blob
        assert "ZERO_EA_POLICY" in blob

        # Loopback-only clean snippet passes
        assert ref.scan_added_lines_for_policy_and_pii([("src/ok.py", "url = 'http://127.0.0.1:8787'")]) == []

    def test_ralph_bounded_stateless_retry_loop_recovers(self, tmp_path: Path):
        wt = _init_git_repo(tmp_path / "wt-retry")
        (wt / "src").mkdir()
        target = wt / "src" / "calc.py"
        target.write_text("VALUE = 1\n", encoding="utf-8")

        seen_packets: list[str] = []

        def fixer(backpressure: str, attempt: int) -> bool:
            seen_packets.append(backpressure)
            assert "deterministic_tests" in backpressure
            assert attempt == 1
            target.write_text("VALUE = 42\n", encoding="utf-8")
            return True

        cfg = ref.RefineryConfig(
            worktree=wt,
            track="c052",
            lane="retry",
            allowed_paths=("src/",),
            test_cmds=([sys.executable, "-c", "import sys; sys.path.insert(0, 'src'); import calc; assert calc.VALUE==42"],),
            max_retries=2,
            journal_db=tmp_path / "retry.db",
            run_id="mav-retry-1",
        )
        res = ref.run_refinery(cfg, fixer_fn=fixer)
        assert res["verdict"] == "PASS"
        assert res["attempts"] == 2
        assert len(seen_packets) == 1
        assert res["sutra_cpr"]["valid"] is True
        assert res["sutra_cpr"]["byte_size"] <= 350

    def test_ralph_retry_loop_exhausts_and_fails(self, tmp_path: Path):
        wt = _init_git_repo(tmp_path / "wt-fail")
        calls = 0

        def noop_fixer(backpressure: str, attempt: int) -> bool:
            nonlocal calls
            calls += 1
            return True

        cfg = ref.RefineryConfig(
            worktree=wt,
            test_cmds=([sys.executable, "-c", "import sys; sys.exit(7)"],),
            max_retries=2,
        )
        res = ref.run_refinery(cfg, fixer_fn=noop_fixer)
        assert res["verdict"] == "FAIL"
        assert res["attempts"] == 3  # 1 initial + 2 retries
        assert calls == 2
        assert "deterministic_tests" in res["backpressure"]
        assert "rc=7" in res["backpressure"]
        assert res["sutra_cpr"]["valid"] is True
        assert res["sutra_cpr"]["byte_size"] <= 350

    def test_render_run_workflow_script_is_valid_python(self, tmp_path: Path):
        cfg = ref.RefineryConfig(
            worktree=tmp_path / "wt",
            track="c052",
            lane="wf",
            allowed_paths=("bin/", "tests/"),
            test_cmds=(["pytest", "-q"],),
            max_retries=3,
        )
        script = ref.render_run_workflow_script(cfg)
        assert "parallel(" in script
        assert "phase(" in script
        assert "scope_ast_lease" in script
        assert "deterministic_tests" in script
        assert "policy_zero_pii_regression" in script
        assert "Stateless Ralph Fresh-Context Fixer" in script
        # Top-level await is allowed in run_workflow; verify by wrapping in async def
        wrapped = "async def _wf():\n" + "\n".join("    " + ln for ln in script.splitlines())
        ast.parse(wrapped)

    @pytest.mark.skipif(shutil.which("jj") is None, reason="jj binary not installed")
    def test_jj_worktree_detection_and_pass(self, tmp_path: Path):
        wt = tmp_path / "wt-jj"
        wt.mkdir()
        subprocess.run(["jj", "git", "init"], cwd=wt, check=True, capture_output=True)
        (wt / "ok.py").write_text("X = 7\n", encoding="utf-8")
        assert ref.detect_vcs(wt) == "jj"
        cfg = ref.RefineryConfig(
            worktree=wt,
            track="c052",
            lane="jj",
            allowed_paths=("ok.py",),
            test_cmds=([sys.executable, "-c", "import ok; assert ok.X == 7"],),
        )
        res = ref.run_refinery(cfg)
        assert res["vcs"] == "jj"
        assert res["passed"] is True
        assert res["sutra_cpr"]["valid"] is True
        assert res["sutra_cpr"]["byte_size"] <= 350

    def test_refinery_cli_cpr_only(self, tmp_path: Path):
        wt = _init_git_repo(tmp_path / "wt-cli")
        (wt / "app.py").write_text("OK = True\n", encoding="utf-8")
        proc = subprocess.run(
            [
                sys.executable,
                str(REFINERY_SCRIPT),
                "--worktree",
                str(wt),
                "--track",
                "c052",
                "--lane",
                "cli",
                "--allow-path",
                "app.py",
                "--test-cmd",
                f"{sys.executable} -c 'import app; assert app.OK'",
                "--cpr-only",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        wire = proc.stdout
        assert len(wire.encode("utf-8")) <= 350
        assert sutra.lint_wire(wire, max_bytes=350)["valid"] is True
