#!/usr/bin/env python3
"""Unit tests for v4.12.0 wm-handoff safe CWD fallback and wm3 noise_class sanitization."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
HANDOFF_BIN = KIT / "bin" / "wm-handoff"


def _load_handoff_module():
    loader = SourceFileLoader("wm_handoff_v412_test", str(HANDOFF_BIN))
    spec = importlib.util.spec_from_loader("wm_handoff_v412_test", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _write_fake_wm3(directory: Path) -> tuple[Path, Path]:
    log_path = directory / "wm3_calls.jsonl"
    fake_wm3 = directory / "wm3"
    fake_wm3.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        f"Path({str(log_path)!r}).open('a', encoding='utf-8').write(json.dumps(args) + '\\n')\n"
        "if 'remember' not in args:\n"
        "    sys.exit(0)\n"
        "kind = args[args.index('--kind') + 1] if '--kind' in args else ''\n"
        "content = args[-1]\n"
        "if (\n"
        "    '## Verbatim Latest Diagnostic Lines' in content\n"
        "    or 'Traceback' in content\n"
        "    or '<USER_REQUEST>' in content\n"
        "    or '<ADDITIONAL_METADATA>' in content\n"
        "):\n"
        "    sys.stderr.write('Remember refused: noise_class\\n')\n"
        "    sys.exit(1)\n"
        "if kind == 'system' and 'TRIGGER_SYSTEM_NOISE_CLASS' in content:\n"
        "    sys.stderr.write('Remember refused: noise_class\\n')\n"
        "    sys.exit(1)\n"
        "print('OK')\n",
        encoding="utf-8",
    )
    fake_wm3.chmod(0o755)
    return fake_wm3, log_path


def _write_diagnostic_transcript(path: Path, goal_text: str) -> None:
    rows = [
        {"type": "USER_INPUT", "content": goal_text},
        {
            "type": "PLANNER_RESPONSE",
            "model": "gemini-4-hydrogen-high",
            "input_tokens": 12000,
            "cache_read_tokens": 96000,
            "created_at": "2026-12-01T12:00:00Z",
            "tool_calls": [
                {"name": "edit_file", "args": {"Path": "bin/wm-handoff"}},
            ],
        },
        {
            "type": "GENERIC",
            "content": "Traceback (most recent call last):\nFAIL: AssertionError: expected 0 got 1",
        },
    ]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


class WmHandoffV412Tests(unittest.TestCase):
    def test_safe_cwd_normal_and_missing_cwd(self) -> None:
        mod = _load_handoff_module()
        self.assertEqual(mod._safe_cwd(), os.getcwd())
        home = os.path.expanduser("~")
        with mock.patch.object(os, "getcwd", side_effect=FileNotFoundError("deleted cwd")):
            self.assertEqual(mod._safe_cwd(), home)
        with mock.patch.object(os, "getcwd", side_effect=OSError("stale cwd")):
            self.assertEqual(mod._safe_cwd(), home)

    def test_main_uses_safe_cwd_when_getcwd_raises_file_not_found(self) -> None:
        mod = _load_handoff_module()
        with tempfile.TemporaryDirectory(prefix="wm-ho-cwd-") as tmp:
            td = Path(tmp)
            tp = td / "transcript.jsonl"
            out_md = td / "crystal.md"
            _write_diagnostic_transcript(tp, "Check safe cwd fallback")
            with (
                mock.patch.object(os, "getcwd", side_effect=FileNotFoundError("cwd gone")),
                mock.patch.object(sys, "argv", ["wm-handoff", "--transcript", str(tp), "--out", str(out_md)]),
            ):
                mod.main()
            self.assertTrue(out_md.is_file())
            self.assertIn("Check safe cwd fallback", out_md.read_text(encoding="utf-8"))

    def test_sanitize_crystal_for_wm3_preserves_signal_and_strips_noise(self) -> None:
        mod = _load_handoff_module()
        raw = (
            "# Verbatim Handoff Crystal (CliffCompaction | source=abc12345 | surface=cli)\n"
            "- **Prior Session:** `abc123456789` (`cli`) | model=`gemini-4-hydrogen-high` | ctx=`108,000` tok\n\n"
            "## Verbatim Recent User Objectives\n"
            "- <USER_REQUEST>Fix wm-handoff noise_class rejection</USER_REQUEST>\n"
            "<ADDITIONAL_METADATA>\n"
            "- preserve git summary\n"
            "</ADDITIONAL_METADATA>\n\n"
            "## Files Modified in Prior Session\n"
            "- `bin/wm-handoff`\n\n"
            "## Git Working State (`main`)\n"
            "Recent commits:\n```\nabc1234 chore: baseline\n```\n\n"
            "## Verbatim Latest Diagnostic Lines (Do Not Rephrase)\n"
            "- `Traceback (most recent call last): | FAIL: AssertionError`\n"
            "- `Command exited with code 1`\n\n"
            "`crystal_sha256=deadbeef1234 | est_tokens~180`\n"
        )
        sanitized = mod._sanitize_crystal_for_wm3(raw)
        self.assertIn("Fix wm-handoff noise_class rejection", sanitized)
        self.assertIn("- preserve git summary", sanitized)
        self.assertIn("`bin/wm-handoff`", sanitized)
        self.assertIn("## Git Working State (`main`)", sanitized)
        self.assertIn("abc1234 chore: baseline", sanitized)
        self.assertIn("`crystal_sha256=deadbeef1234 | est_tokens~180`", sanitized)
        self.assertNotIn("## Verbatim Latest Diagnostic Lines", sanitized)
        self.assertNotIn("Traceback", sanitized)
        self.assertNotIn("FAIL: AssertionError", sanitized)
        self.assertNotIn("<USER_REQUEST>", sanitized)
        self.assertNotIn("</USER_REQUEST>", sanitized)
        self.assertNotIn("<ADDITIONAL_METADATA>", sanitized)
        self.assertNotIn("</ADDITIONAL_METADATA>", sanitized)

    def test_save_wm3_keeps_full_crystal_and_sanitizes_for_wm3(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wm-ho-save-") as tmp:
            td = Path(tmp)
            tp = td / "transcript.jsonl"
            out_md = td / "crystal.md"
            receipt_js = td / "receipt.json"
            spool_file = td / "pending_crystals.jsonl"
            store_dir = td / "store"
            store_dir.mkdir()
            fake_wm3, log_path = _write_fake_wm3(td)
            _write_diagnostic_transcript(
                tp,
                "<USER_REQUEST>Ship v4.12 handoff fix</USER_REQUEST><ADDITIONAL_METADATA></ADDITIONAL_METADATA>",
            )

            env = {
                **os.environ,
                "WM3_BIN": str(fake_wm3),
                "WM3_STORE": str(store_dir),
                "WM_PENDING_CRYSTALS": str(spool_file),
                "WM_GRIMOIRE_PROFILE": str(td / "missing_grimoire.json"),
            }
            proc = subprocess.run(
                [
                    sys.executable,
                    "-S",
                    str(HANDOFF_BIN),
                    "--transcript",
                    str(tp),
                    "--cwd",
                    str(KIT),
                    "--out",
                    str(out_md),
                    "--emit-receipt",
                    str(receipt_js),
                    "--save-wm3",
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            self.assertIn("Saved handoff crystal to WhiteMagic Gen3", proc.stderr)
            self.assertFalse(spool_file.exists(), "successful --save-wm3 should not spool")

            full_md = out_md.read_text(encoding="utf-8")
            self.assertIn("## Verbatim Latest Diagnostic Lines (Do Not Rephrase)", full_md)
            self.assertIn("Traceback (most recent call last):", full_md)
            self.assertIn("crystal_sha256=", full_md)

            receipt = json.loads(receipt_js.read_text(encoding="utf-8"))
            self.assertEqual(receipt["crystal_bytes"], len(full_md.encode("utf-8")))
            self.assertIn(receipt["crystal_sha256"], full_md)

            calls = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(calls), 1)
            self.assertIn("--source", calls[0])
            self.assertEqual(calls[0][calls[0].index("--source") + 1], "tool:wm-handoff")
            self.assertEqual(calls[0][calls[0].index("--kind") + 1], "system")
            sent_content = calls[0][-1]
            self.assertNotIn("## Verbatim Latest Diagnostic Lines", sent_content)
            self.assertNotIn("<USER_REQUEST>", sent_content)
            self.assertIn("Ship v4.12 handoff fix", sent_content)
            self.assertIn("crystal_sha256=", sent_content)

    def test_save_wm3_kind_reported_fallback_on_system_noise_class(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wm-ho-kind-") as tmp:
            td = Path(tmp)
            tp = td / "transcript.jsonl"
            out_md = td / "crystal.md"
            spool_file = td / "pending_crystals.jsonl"
            store_dir = td / "store"
            store_dir.mkdir()
            fake_wm3, log_path = _write_fake_wm3(td)
            _write_diagnostic_transcript(tp, "TRIGGER_SYSTEM_NOISE_CLASS fallback test")

            env = {
                **os.environ,
                "WM3_BIN": str(fake_wm3),
                "WM3_STORE": str(store_dir),
                "WM_PENDING_CRYSTALS": str(spool_file),
                "WM_GRIMOIRE_PROFILE": str(td / "missing_grimoire.json"),
            }
            proc = subprocess.run(
                [
                    sys.executable,
                    "-S",
                    str(HANDOFF_BIN),
                    "--transcript",
                    str(tp),
                    "--cwd",
                    str(KIT),
                    "--out",
                    str(out_md),
                    "--save-wm3",
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            calls = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0][calls[0].index("--kind") + 1], "system")
            self.assertEqual(calls[1][calls[1].index("--kind") + 1], "reported")
            self.assertEqual(calls[1][calls[1].index("--source") + 1], "tool:wm-handoff")

    def test_flush_pending_crystals_sanitizes_legacy_and_falls_back_kind(self) -> None:
        mod = _load_handoff_module()
        with tempfile.TemporaryDirectory(prefix="wm-ho-flush-") as tmp:
            td = Path(tmp)
            spool_file = td / "pending_crystals.jsonl"
            store_dir = td / "store"
            store_dir.mkdir()
            fake_wm3, log_path = _write_fake_wm3(td)

            legacy_raw = (
                "# Verbatim Handoff Crystal (CliffCompaction | source=11111111 | surface=ide)\n"
                "- **Prior Session:** `111111111111` (`ide`)\n\n"
                "## Verbatim Recent User Objectives\n"
                "- <USER_REQUEST>Flush legacy raw crystal</USER_REQUEST>\n\n"
                "## Verbatim Latest Diagnostic Lines (Do Not Rephrase)\n"
                "- `Traceback (most recent call last): | FAIL: boom`\n\n"
                "`crystal_sha256=aaaa1111bbbb | est_tokens~40`\n"
            )
            kind_fallback_raw = (
                "# Verbatim Handoff Crystal (CliffCompaction | source=22222222 | surface=cli)\n"
                "- **Prior Session:** `222222222222` (`cli`)\n\n"
                "## Verbatim Recent User Objectives\n"
                "- TRIGGER_SYSTEM_NOISE_CLASS retry as reported\n\n"
                "`crystal_sha256=cccc2222dddd | est_tokens~35`\n"
            )
            records = [
                {
                    "schema": "wm-crystal-spool/1.0",
                    "source": "wm-handoff",
                    "crystal_sha256": hashlib.sha256(legacy_raw.encode("utf-8")).hexdigest()[:12],
                    "content": legacy_raw,
                },
                {
                    "schema": "wm-crystal-spool/1.0",
                    "source": "wm-handoff",
                    "crystal_sha256": hashlib.sha256(kind_fallback_raw.encode("utf-8")).hexdigest()[:12],
                    "content": kind_fallback_raw,
                },
            ]
            spool_file.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

            with mock.patch.dict(
                os.environ,
                {
                    "WM3_BIN": str(fake_wm3),
                    "WM3_STORE": str(store_dir),
                    "WM_PENDING_CRYSTALS": str(spool_file),
                },
            ):
                res = mod.flush_pending_crystals(dry_run=False, store_override=str(store_dir))

            self.assertTrue(res["ok"], res)
            self.assertEqual(res["flushed"], 2)
            self.assertEqual(res["failed"], 0)
            self.assertEqual(res["remaining"], 0)
            self.assertEqual(spool_file.read_text(encoding="utf-8"), "")

            calls = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(calls), 3)
            self.assertEqual(calls[0][calls[0].index("--kind") + 1], "system")
            self.assertNotIn("Traceback", calls[0][-1])
            self.assertNotIn("<USER_REQUEST>", calls[0][-1])
            self.assertEqual(calls[1][calls[1].index("--kind") + 1], "system")
            self.assertEqual(calls[2][calls[2].index("--kind") + 1], "reported")
            self.assertEqual(calls[2][calls[2].index("--source") + 1], "tool:wm-handoff")

    def test_flush_pending_crystals_treats_duplicate_exact_as_idempotent_skip(self) -> None:
        mod = _load_handoff_module()
        with tempfile.TemporaryDirectory(prefix="wm-ho-dup-") as tmp:
            td = Path(tmp)
            spool_file = td / "pending_crystals.jsonl"
            store_dir = td / "store"
            store_dir.mkdir()
            dup_wm3 = td / "fake_dup_wm3"
            dup_wm3.write_text(
                "#!/usr/bin/env python3\nimport sys\nsys.stderr.write('Remember refused: duplicate_exact\\n')\nsys.exit(1)\n",
                encoding="utf-8",
            )
            dup_wm3.chmod(0o755)
            spool_file.write_text(
                json.dumps({"crystal_sha256": "dup123456789", "source": "stop_telemetry", "content": "# Already saved\n\n`crystal_sha256=dup123456789`\n"}) + "\n",
                encoding="utf-8",
            )
            with mock.patch.dict(
                os.environ,
                {"WM3_BIN": str(dup_wm3), "WM3_STORE": str(store_dir), "WM_PENDING_CRYSTALS": str(spool_file)},
            ):
                res = mod.flush_pending_crystals(dry_run=False, store_override=str(store_dir))
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["flushed"], 0)
            self.assertEqual(res["skipped_dup"], 1)
            self.assertEqual(res["failed"], 0)
            self.assertEqual(res["remaining"], 0)
            self.assertEqual(spool_file.read_text(encoding="utf-8"), "")


if __name__ == "__main__":
    unittest.main()
