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
from datetime import datetime, timezone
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
        for bad_action in ("delete", "rm", "promote;id", ""):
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
            ("archive", {}, ["archive", "loom-20261208-adc272"]),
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
            ["promote", "snooze", "resolve", "archive"],
        )
        self.assertIn("include_all", tools["wm_xp_get_loom"]["inputSchema"]["properties"])
        self.assertIn("include_stars", tools["wm_xp_get_loom"]["inputSchema"]["properties"])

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

    def test_epistemic_stamps_red_hold_and_echo_270d(self) -> None:
        md = self.tmp_dir / "LOOPS_STAMPS.md"
        md.write_text(
            "# Open Loops\n"
            "> **Pulse:** `4` open · Updated `2026-12-29T10:00:00Z`\n\n"
            "## 1. Stalled >48h\n"
            "- **`loom-20261229-red001`** (0.91, `strategy`, 2h) **Grant Send RED_LANE=HOLD** — External submission blocked. [grant.md](file:///tmp/grant.md)\n"
            "## 2. Open Conclusions\n"
            "- **`loom-20261229-con001`** (0.75, `whitemagic-gen3`, 1h) **Linked Conclusion** — Needs inspection. [rfc.md](file:///tmp/rfc.md)\n"
            "## 3. Forgotten Diamonds\n"
            "- **`loom-echo-20260401-abc`** (0.68, `lateral-lore`, 3d) **Recall Bridge** — Matches h3/m6 echo thread.\n"
            "## 4. Lateral\n"
            "- **`loom-20261201-old001`** (0.62, `ml-ple`, 20d) **Old Linked** — Stale primary artifact. [old.md](file:///tmp/old.md)\n",
            encoding="utf-8",
        )
        parsed = engine.read_open_loops(
            md,
            aci_path=self.tmp_dir / "missing_aci.json",
            now=datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc),
        )
        by_id = {it["id"]: it for it in parsed["items"]}

        # RED_HOLD overrides primary stamp and exposes tooltip formula
        red = by_id["loom-20261229-red001"]
        self.assertTrue(red["red_hold"])
        self.assertEqual(red["stamp"], "RED_HOLD")
        self.assertIn("RED_HOLD", red["stamps"])
        self.assertIn("LOCKED", red["stamps"])
        self.assertEqual(red["stamp_schema"], "wm-epistemic/1.0")
        self.assertIn("RED_LANE=HOLD", red["stamp_tooltip"])
        self.assertEqual(red["formula"], red["stamp_tooltip"])

        # Linked conclusion keeps backwards-compatible primary LOCKED + adds SENSITIVE in stamps
        con = by_id["loom-20261229-con001"]
        self.assertEqual(con["stamp"], "LOCKED")
        self.assertIn("LOCKED", con["stamps"])
        self.assertIn("SENSITIVE", con["stamps"])
        self.assertIn("ring=conclusions", con["stamp_tooltip"])

        # ECHO_270D unlinked item
        echo = by_id["loom-echo-20260401-abc"]
        self.assertTrue(echo["echo_270d"])
        self.assertEqual(echo["stamp"], "SENSITIVE")
        self.assertIn("ECHO_270D", echo["stamps"])

        # RAZOR_EDGE (>168h with link)
        old = by_id["loom-20261201-old001"]
        self.assertEqual(old["stamp"], "RAZOR_EDGE")
        self.assertIn("RAZOR_EDGE", old["stamps"])
        self.assertIn(">168", old["stamp_tooltip"])

        # RED_HOLD blocks promote, resolve, archive; allows snooze
        for blocked_act in ("promote", "resolve", "archive"):
            res = engine.loom_action(
                "loom-20261229-red001",
                blocked_act,
                dry_run=True,
                open_loops_path=md,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "ERR_RED_HOLD_BLOCKED")
        snooze_ok = engine.loom_action(
            "loom-20261229-red001",
            "snooze",
            days=3,
            dry_run=True,
            open_loops_path=md,
        )
        self.assertTrue(snooze_ok["ok"])
        self.assertTrue(snooze_ok["dry_run"])

        # Archive dry_run works cleanly on non-RED_HOLD item
        arch_dry = engine.loom_action(
            "loom-20261201-old001",
            "archive",
            dry_run=True,
            open_loops_path=md,
        )
        self.assertTrue(arch_dry["ok"])
        self.assertEqual(arch_dry["cmd"][-2:], ["archive", "loom-20261201-old001"])

    def test_aci_state_and_stale_threshold(self) -> None:
        aci_file = self.tmp_dir / "aci_state.json"
        aci_file.write_text(
            json.dumps({
                "schema": "wm.loom.aci.v1",
                "alpha_t": 0.065,
                "last_eff_k": 7,
                "last_threshold": 0.862,
                "updates": 3,
                "updated_at": "2026-12-29T15:21:17Z",
            }),
            encoding="utf-8",
        )
        # Fresh (<= 36h)
        fresh = engine.read_open_loops(
            self.loops_md,
            aci_path=aci_file,
            now=datetime(2026, 12, 29, 10, 0, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(fresh["aci"]["status"], "ok")
        self.assertAlmostEqual(fresh["aci"]["alpha_t"], 0.065)
        self.assertEqual(fresh["aci"]["eff_k"], 7)
        self.assertAlmostEqual(fresh["aci"]["last_threshold"], 0.862)
        self.assertEqual(fresh["aci"]["updates"], 3)
        self.assertEqual(fresh["aci"]["pill"], "α=0.065 k=7 τ=0.862")
        self.assertFalse(fresh["stale"])
        self.assertLessEqual(fresh["age_h"], 36.0)

        # Stale (> 36h)
        stale = engine.read_open_loops(
            self.loops_md,
            aci_path=aci_file,
            now=datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc),
        )
        self.assertTrue(stale["stale"])
        self.assertGreater(stale["age_h"], 36.0)

        # Missing aci_state.json -> uninit
        missing_aci = engine.read_open_loops(
            self.loops_md,
            aci_path=self.tmp_dir / "no_aci.json",
            now=datetime(2026, 12, 29, 10, 0, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(missing_aci["aci"]["status"], "uninit")

        # Corrupt aci_state.json -> uninit (never raises)
        corrupt_aci = self.tmp_dir / "corrupt_aci.json"
        corrupt_aci.write_text("{not valid json", encoding="utf-8")
        bad_aci = engine.read_open_loops(
            self.loops_md,
            aci_path=corrupt_aci,
            now=datetime(2026, 12, 29, 10, 0, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(bad_aci["aci"]["status"], "uninit")

    def test_include_all_overflow_and_error_handling(self) -> None:
        # Default include_all=False does not call runner
        called = {"n": 0}

        def _should_not_run(_cmd: list[str]) -> tuple[int, str, str]:
            called["n"] += 1
            return 0, "[]", ""

        base = engine.read_open_loops(self.loops_md, runner=_should_not_run)
        self.assertEqual(called["n"], 0)
        self.assertFalse(base["include_all"])
        self.assertEqual(base["overflow_items"], [])
        self.assertEqual(base["all_count"], 4)

        # include_all=True merges & deduplicates overflow items with stamps
        payload = [
            {"thread_id": "loom-20261208-adc272", "title": "Duplicate", "score": 0.89},
            {
                "thread_id": "loom-echo-20261229-xyz",
                "title": "Echo Overflow",
                "summary": "RED_LANE=HOLD draft awaiting signoff",
                "bucket": "stalled_hook",
                "galaxy": "strategy",
                "score": 0.77,
                "last_touched": "2026-12-29T08:00:00Z",
                "sources": [{"kind": "draft", "ref": "file:///tmp/echo.md"}],
            },
        ]
        seen_cmds: list[list[str]] = []

        def _fake_list(cmd: list[str]) -> tuple[int, str, str]:
            seen_cmds.append(cmd)
            return 0, json.dumps(payload), ""

        full = engine.read_open_loops(
            self.loops_md,
            include_all=True,
            now=datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc),
            runner=_fake_list,
        )
        self.assertTrue(full["include_all"])
        self.assertEqual(seen_cmds[0][-3:], ["list", "--all", "--json"])
        self.assertEqual(len(full["overflow_items"]), 1)
        self.assertEqual(full["all_count"], 5)
        ov = full["overflow_items"][0]
        self.assertTrue(ov["overflow"])
        self.assertTrue(ov["red_hold"])
        self.assertTrue(ov["echo_270d"])
        self.assertIn("RED_HOLD", ov["stamps"])
        self.assertIn("ECHO_270D", ov["stamps"])

        # CLI failure degrades gracefully
        err = engine.read_open_loops(
            self.loops_md,
            include_all=True,
            runner=lambda _c: (1, "", "boom"),
        )
        self.assertEqual(err["overflow_items"], [])
        self.assertIn("ERR_WM_LOOM_FAILED", err["overflow_error"])

        # Malformed JSON degrades gracefully
        bad_json = engine.read_open_loops(
            self.loops_md,
            include_all=True,
            runner=lambda _c: (0, "{bad", ""),
        )
        self.assertEqual(bad_json["overflow_items"], [])
        self.assertIn("ERR_WM_LOOM_JSON", bad_json["overflow_error"])

    def test_include_stars_privacy_and_degradation(self) -> None:
        galaxy = self.tmp_dir / "galaxy_6d.json"
        points = [
            {
                "id": i,
                "x": float(i),
                "y": float(i * 2),
                "z": 10.0,
                "tau": 1.2,
                "sigma": 0.8,
                "omega": 5,
                "constellation": i % 6,
                "sutra_glyph": "secret-glyph",
                "preview": "TOP_SECRET_MEMORY_TEXT",
                "source": "/home/lucas/private/note.md",
            }
            for i in range(400)
        ]
        galaxy.write_text(json.dumps(points), encoding="utf-8")

        # Default off -> empty
        off = engine.read_open_loops(self.loops_md, galaxy_path=galaxy)
        self.assertFalse(off["include_stars"])
        self.assertEqual(off["stars"], [])

        # Opt-in -> capped at 250 normalized numeric 4-tuples, ZERO private strings
        on = engine.read_open_loops(self.loops_md, galaxy_path=galaxy, include_stars=True)
        self.assertTrue(on["include_stars"])
        stars = on["stars"]
        self.assertEqual(len(stars), 250)
        raw_dump = json.dumps(stars)
        self.assertNotIn("TOP_SECRET_MEMORY_TEXT", raw_dump)
        self.assertNotIn("secret-glyph", raw_dump)
        self.assertNotIn("private/note.md", raw_dump)
        for pt in stars:
            self.assertEqual(len(pt), 4)
            nx, ny, c, s = pt
            self.assertIsInstance(nx, float)
            self.assertIsInstance(ny, float)
            self.assertIsInstance(c, int)
            self.assertIsInstance(s, float)
            self.assertTrue(0.0 <= nx <= 1.0)
            self.assertTrue(0.0 <= ny <= 1.0)

        # Missing & corrupt degrade cleanly to []
        missing = engine.read_open_loops(
            self.loops_md, galaxy_path=self.tmp_dir / "missing_galaxy.json", include_stars=True
        )
        self.assertEqual(missing["stars"], [])
        corrupt = self.tmp_dir / "corrupt_galaxy.json"
        corrupt.write_text("not json", encoding="utf-8")
        bad = engine.read_open_loops(self.loops_md, galaxy_path=corrupt, include_stars=True)
        self.assertEqual(bad["stars"], [])

    def test_s2_wedge_b_ui_contract_and_guards(self) -> None:
        html = server.load_app_html()
        # Size budget: < 2 MiB
        self.assertLess(len(html.encode("utf-8")), 2 * 1024 * 1024)

        # Dual-frame Polar <-> Ledger toggle + Rewind + Overflow + Stars
        for marker in (
            "loom-ledger",
            "btn-loom-view",
            "btn-loom-rewind",
            "btn-loom-stars",
            "btn-loom-overflow",
            "loom-aci-pill",
            "loom-stale-pill",
            "loom-status-banner",
            "loom-overflow-badge",
            "loom-kbd-bar",
        ):
            self.assertIn(marker, html, f"Missing S2 DOM marker: {marker}")

        # Epistemic stamp classes & tooltips
        for stamp_cls in ("stamp-locked", "stamp-razor", "stamp-sensitive", "stamp-red-hold", "stamp-echo"):
            self.assertIn(stamp_cls, html)
        self.assertIn("ACI: uninit", html)
        self.assertIn("stamp_tooltip", html)

        # Action lifecycle, 2-click archive, resolve ref validation, RED_HOLD guard
        for tok in (
            "loomCardState",
            "loomArchiveArmedId",
            "Confirm Archive?",
            "ERR_RED_HOLD_BLOCKED",
            "LOOM_REF_RE",
            "cockpit-ui",
            "include_all",
            "include_stars",
            "loomHistory",
            "rewindLoomSelection",
            "prefers-reduced-motion",
            "loom-spinner",
            "loom-skeleton",
        ):
            self.assertIn(tok, html, f"Missing S2 logic token: {tok}")

        # Zero localStorage reliance in app.html
        self.assertNotIn("localStorage", html)

        # Zero external HTTP/HTTPS URLs (other than SVG namespace)
        urls = re.findall(r"https?://[^\s'\"<>]+", html, flags=re.IGNORECASE)
        self.assertEqual([u for u in urls if u != "http://www.w3.org/2000/svg"], [])

        # Keyboard shortcuts wired
        for key_case in ("key === 'j'", "key === 'k'", "key === 'p'", "key === 's'", "key === 'a'", "key === 'r'", "key === 'v'", "key === 'z'", "key === 'Escape'"):
            self.assertIn(key_case, html, f"Missing shortcut handler: {key_case}")


if __name__ == "__main__":
    unittest.main()
