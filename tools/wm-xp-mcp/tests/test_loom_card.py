#!/usr/bin/env python3
"""Unit, security validation, MCP schema, and JS syntax tests for W8 Interactive Loom Card."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

MCP_DIR = Path(__file__).resolve().parent.parent
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

import engine  # noqa: E402
import server  # noqa: E402

SAMPLE_OPEN_LOOPS = """# Open Loops — Human Exocortex (`wm-loom`)
> **Pulse:** `734` open · `3` resolved (7d) · `100.0%` noise-filtered · `3` DB delta · Updated `2026-12-28T01:02:35Z`
> **Dream:** `2026-12-27 18:09 UTC, 7d` · AGY `94.3%` hit · squeeze `85%` saved · `0 contra` · [dream_digest.md](file:///home/lucas/.local/share/whitemagic/dream_digest.md)

## 1. Stalled >48h (max 3)
- **`loom-20261208-adc272`** (0.89, `ml-ple`, 19d) **When Do Prophets Profit?** — Market calibration review. [prophet.md](file:///tmp/prophet.md)

## 2. Open Conclusions (max 3)
- **`loom-20261227-ec0a69`** (0.71, `whitemagic-gen3`, 1h) **RFC: Open-Thread Loom** — Dispatched by C-072. [rfc.md](file:///tmp/rfc.md)

## 3. Forgotten Diamonds (max 4)
- **`loom-20261227-586a10`** (0.73, `whitemagic-gen3`, 19h) **Stage-2 Real-Gen3 Dataset Spec** — DeBERTa distillation spec without link

## 4. Lateral / Non-Core R&D (Resurfaced)
- **`loom-20261221-e28fdf`** (0.71, `lateral-creative`, 6d) **`Valkyrie-M4-Artist` (`TM7B v8`) — Creative Direction Spinoff** — Artist report. [artist.md](file:///tmp/artist.md)

## 5. Recently Auto-Closed (7d, max 5)
- `loom-20261225-6d03bd` Wave 14C : Collect Colab L4 *(ref: `sim:sim-e0482654fd`)*
"""


class InteractiveLoomCardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wm-loom-card-")
        self.tmp_dir = Path(self._tmp.name)
        self.lakshmi_dir = self.tmp_dir / "lakshmi"
        engine.ensure_lakshmi_dbs(self.lakshmi_dir)
        self.loops_md = self.tmp_dir / "OPEN_LOOPS.md"
        self.loops_md.write_text(SAMPLE_OPEN_LOOPS, encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_parse_open_loops_and_graceful_empty_fallback(self) -> None:
        parsed = engine.read_open_loops(self.loops_md)
        self.assertTrue(parsed["available"])
        self.assertEqual(parsed["schema"], "wm-open-loops/1.0")
        self.assertEqual(parsed["updated_at"], "2026-12-28T01:02:35Z")
        self.assertIn("734 open", parsed["pulse_summary"])
        self.assertIn("AGY 94.3% hit", parsed["dream_summary"])
        self.assertEqual(len(parsed["items"]), 4)
        self.assertEqual(len(parsed["recently_closed"]), 1)
        self.assertEqual(parsed["ring_counts"], {
            "stalled": 1,
            "conclusions": 1,
            "diamonds": 1,
            "lateral": 1,
            "total_active": 4,
            "recently_closed": 1,
        })

        by_id = {it["id"]: it for it in parsed["items"]}
        self.assertEqual(by_id["loom-20261208-adc272"]["ring"], "stalled")
        self.assertEqual(by_id["loom-20261208-adc272"]["stamp"], "RAZOR_EDGE")
        self.assertIn("engineering", by_id["loom-20261208-adc272"]["lenses"])
        self.assertEqual(by_id["loom-20261227-ec0a69"]["stamp"], "LOCKED")
        self.assertEqual(by_id["loom-20261227-586a10"]["stamp"], "SENSITIVE")
        self.assertIn("lateral", by_id["loom-20261221-e28fdf"]["lenses"])
        self.assertIn("dreams", by_id["loom-20261221-e28fdf"]["lenses"])

        # Missing file -> graceful fallback
        missing = engine.read_open_loops(self.tmp_dir / "DOES_NOT_EXIST.md")
        self.assertFalse(missing["available"])
        self.assertEqual(missing["items"], [])
        self.assertEqual(missing["ring_counts"]["total_active"], 0)

        # Empty file -> graceful fallback
        empty_md = self.tmp_dir / "EMPTY_LOOPS.md"
        empty_md.write_text("", encoding="utf-8")
        empty = engine.read_open_loops(empty_md)
        self.assertTrue(empty["available"])
        self.assertEqual(empty["items"], [])

    def test_loom_action_validation_and_no_shell_injection(self) -> None:
        # Reject non-allowlisted actions
        for bad_action in ("archive", "delete", "rm", "promote;id", ""):
            res = engine.loom_action("loom-20261208-adc272", bad_action, open_loops_path=self.loops_md)
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "ERR_INVALID_LOOM_ACTION")

        # Reject unsafe thread IDs
        for bad_id in ("", "loom-1;rm -rf /", "../etc/passwd", "-flag", "id with spaces", "a`id`"):
            res = engine.loom_action(bad_id, "promote", open_loops_path=self.loops_md)
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "ERR_INVALID_LOOM_ID")

        # Reject invalid snooze days and resolve refs
        for bad_days in (0, -3, 366, True, "7"):
            res = engine.loom_action(
                "loom-20261208-adc272",
                "snooze",
                days=bad_days,  # type: ignore[arg-type]
                open_loops_path=self.loops_md,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "ERR_INVALID_LOOM_ARG")

        bad_ref = engine.loom_action(
            "loom-20261208-adc272",
            "resolve",
            ref="bad ref; echo pwn",
            open_loops_path=self.loops_md,
        )
        self.assertFalse(bad_ref["ok"])
        self.assertEqual(bad_ref["code"], "ERR_INVALID_LOOM_ARG")

        # Dry-run passes without executing external binary
        dry = engine.loom_action(
            "loom-20261208-adc272",
            "snooze",
            days=3,
            dry_run=True,
            open_loops_path=self.loops_md,
        )
        self.assertTrue(dry["ok"])
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["cmd"][-3:], ["snooze", "loom-20261208-adc272", "3"])

        # Mocked runner captures exact argv for promote, snooze, resolve
        calls: list[list[str]] = []

        def fake_runner(cmd: list[str]) -> tuple[int, str, str]:
            calls.append(cmd)
            return 0, f"OK {' '.join(cmd[1:])}", ""

        for act, kwargs, tail in (
            ("promote", {}, ["promote", "loom-20261208-adc272"]),
            ("snooze", {"days": 5}, ["snooze", "loom-20261208-adc272", "5"]),
            ("resolve", {"ref": "sim:sim-123"}, ["resolve", "loom-20261208-adc272", "sim:sim-123"]),
        ):
            res = engine.loom_action(
                "loom-20261208-adc272",
                act,
                open_loops_path=self.loops_md,
                runner=fake_runner,
                **kwargs,
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(calls[-1][-len(tail):], tail)
            self.assertEqual(res["loom"]["ring_counts"]["total_active"], 4)

        # Real subprocess execution against a temp executable stub via WM_LOOM_BIN
        stub = self.tmp_dir / "wm-loom-stub"
        argv_log = self.tmp_dir / "argv.json"
        stub.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            f"open({str(argv_log)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
            "print('[wm-loom] promote OK: ' + sys.argv[2])\n",
            encoding="utf-8",
        )
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
        sub_res = engine.loom_action(
            "loom-20261227-ec0a69",
            "promote",
            wm_loom_bin=stub,
            open_loops_path=self.loops_md,
        )
        self.assertTrue(sub_res["ok"], sub_res)
        self.assertEqual(json.loads(argv_log.read_text(encoding="utf-8")), ["promote", "loom-20261227-ec0a69"])

        # Non-zero exit code surfaces ERR_WM_LOOM_FAILED
        fail_res = engine.loom_action(
            "loom-20261227-ec0a69",
            "resolve",
            open_loops_path=self.loops_md,
            runner=lambda _cmd: (1, "", "[wm-loom] ERROR: Unknown thread_id"),
        )
        self.assertFalse(fail_res["ok"])
        self.assertEqual(fail_res["code"], "ERR_WM_LOOM_FAILED")
        self.assertIn("Unknown thread_id", fail_res["error"])

    def test_mcp_loom_tools_and_snapshot_integration(self) -> None:
        tools = {t["name"]: t for t in server.tool_definitions()}
        self.assertIn("wm_xp_get_loom", tools)
        self.assertIn("wm_xp_loom_action", tools)
        self.assertEqual(tools["wm_xp_get_loom"]["_meta"]["ui"]["visibility"], ["app"])
        self.assertEqual(tools["wm_xp_loom_action"]["_meta"]["ui"]["visibility"], ["app"])
        self.assertEqual(
            tools["wm_xp_loom_action"]["inputSchema"]["properties"]["action"]["enum"],
            ["promote", "snooze", "resolve"],
        )

        old_loops_env = os.environ.get("WM_OPEN_LOOPS_PATH")
        try:
            os.environ["WM_OPEN_LOOPS_PATH"] = str(self.loops_md)
            snap_res = server.handle_tool_call("wm_xp_get_snapshot", {}, lakshmi_dir=self.lakshmi_dir)
            self.assertIn("loom", snap_res["structuredContent"])
            self.assertEqual(len(snap_res["structuredContent"]["loom"]["items"]), 4)

            get_loom = server.handle_tool_call("wm_xp_get_loom", {}, lakshmi_dir=self.lakshmi_dir)
            self.assertEqual(get_loom["structuredContent"]["ring_counts"]["total_active"], 4)

            dry_act = server.handle_tool_call(
                "wm_xp_loom_action",
                {"thread_id": "loom-20261208-adc272", "action": "promote", "dry_run": True},
                lakshmi_dir=self.lakshmi_dir,
            )
            self.assertFalse(dry_act["isError"])
            self.assertTrue(dry_act["structuredContent"]["ok"])

            bad_act = server.handle_tool_call(
                "wm_xp_loom_action",
                {"thread_id": "bad;id", "action": "promote", "dry_run": True},
                lakshmi_dir=self.lakshmi_dir,
            )
            self.assertTrue(bad_act["isError"])
            self.assertEqual(bad_act["structuredContent"]["code"], "ERR_INVALID_LOOM_ID")
        finally:
            if old_loops_env is None:
                os.environ.pop("WM_OPEN_LOOPS_PATH", None)
            else:
                os.environ["WM_OPEN_LOOPS_PATH"] = old_loops_env

    def test_app_html_csp_clean_and_js_syntax(self) -> None:
        html = server.load_app_html()
        self.assertIn("default-src 'none'", html)
        urls = re.findall(r"https?://[^\s'\"<>]+", html, flags=re.IGNORECASE)
        self.assertEqual(
            [u for u in urls if u != "http://www.w3.org/2000/svg"],
            [],
            f"Unexpected external URLs in ui/app.html: {urls}",
        )
        self.assertNotRegex(html, re.compile(r"<script[^>]+src=", re.IGNORECASE))
        self.assertNotRegex(html, re.compile(r"<link[^>]+href=", re.IGNORECASE))
        for marker in ("tab-loom", "loom-svg", "loom-cards", "wm_xp_loom_action", "wm_xp_get_loom"):
            self.assertIn(marker, html)

        match = re.search(r"<script>([\s\S]*?)</script>", html)
        self.assertIsNotNone(match, "Expected inline <script> block in ui/app.html")
        js_code = match.group(1)  # type: ignore[union-attr]
        js_path = self.tmp_dir / "app_inline.js"
        js_path.write_text(js_code, encoding="utf-8")
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node is required to validate inline JS syntax")
        proc = subprocess.run(
            [node_bin, "--check", str(js_path)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
