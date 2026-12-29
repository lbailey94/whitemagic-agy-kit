#!/usr/bin/env python3
"""Unit tests for v4.15.0 Lakshmi cross-tab vitals isolation and Crystal Waterfall v2 wiring."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
STATUSLINE_BIN = KIT / "bin" / "statusline.py"
HANDOFF_BIN = KIT / "bin" / "wm-handoff"
RESET_BIN = KIT / "bin" / "wm-reset"
WATERFALL_BIN = KIT / "bin" / "wm-waterfall"


def _load_module(name: str, path: Path):
    loader = SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _write_transcript(path: Path, ctx_tok: int, goal: str = "Verify waterfall v2") -> None:
    inp = max(1, ctx_tok // 5)
    cac = ctx_tok - inp
    rows = [
        {"type": "USER_INPUT", "content": goal},
        {
            "type": "PLANNER_RESPONSE",
            "model": "gemini-4-hydrogen-high",
            "input_tokens": inp,
            "cache_read_tokens": cac,
            "created_at": "2026-12-01T18:00:00Z",
            "tool_calls": [
                {"name": "edit_file", "args": {"Path": "bin/wm-handoff"}},
            ],
        },
    ]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


class V415LakshmiWaterfallTests(unittest.TestCase):
    def setUp(self) -> None:
        self._iso_tmp = tempfile.TemporaryDirectory(prefix="v415-iso-")
        self._orig_env = {
            k: os.environ.get(k) for k in ("WM_LAKSHMI_DIR", "WM_SIM_LEDGER", "WM_TEST_MODE")
        }
        os.environ.setdefault("WM_LAKSHMI_DIR", str(Path(self._iso_tmp.name) / "lakshmi"))
        os.environ.setdefault("WM_SIM_LEDGER", str(Path(self._iso_tmp.name) / "sim_ledger.jsonl"))
        os.environ["WM_TEST_MODE"] = "1"

    def tearDown(self) -> None:
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._iso_tmp.cleanup()

    def test_01_statusline_cross_tab_vitals_rejection(self) -> None:
        sl = _load_module("wm_statusline_v415_test", STATUSLINE_BIN)
        with tempfile.TemporaryDirectory(prefix="v415-sl-") as tmp:
            hdir = Path(tmp)
            now = int(time.time())
            with mock.patch.dict(os.environ, {"WM_HANDOFF_CACHE_DIR": str(hdir)}):
                # 1. Global vitals.json belongs to critical sibling tab_other -> rejected for tab_mine
                (hdir / "vitals.json").write_text(
                    json.dumps(
                        {
                            "schema": "lakshmi-vitals/1.0",
                            "ts_epoch": now,
                            "conv_id": "tab_other_9999",
                            "regime": "critical",
                            "model_flips": 3,
                            "ctx_tok": 214_000,
                        }
                    ),
                    encoding="utf-8",
                )
                self.assertEqual(sl.read_vitals_flips_and_regime("tab_mine_1234"), (0, ""))

                # 2. Global vitals.json with matching conversation_id -> accepted
                (hdir / "vitals.json").write_text(
                    json.dumps(
                        {
                            "schema": "lakshmi-vitals/1.0",
                            "ts_epoch": now,
                            "conversation_id": "tab_mine_1234",
                            "regime": "stressed",
                            "model_flips": 2,
                            "ctx_tok": 140_000,
                        }
                    ),
                    encoding="utf-8",
                )
                self.assertEqual(sl.read_vitals_flips_and_regime("tab_mine_1234"), (2, "stressed"))

                # 3. Per-conv nominal vitals_<san>.json wins over critical global vitals.json
                (hdir / "vitals.json").write_text(
                    json.dumps(
                        {
                            "schema": "lakshmi-vitals/1.0",
                            "ts_epoch": now,
                            "conv_id": "tab_other_9999",
                            "regime": "critical",
                            "model_flips": 4,
                        }
                    ),
                    encoding="utf-8",
                )
                cid = "tab_fresh_0123456789_extra"
                san = "tab_fresh_0123456789"
                (hdir / f"vitals_{san}.json").write_text(
                    json.dumps(
                        {
                            "schema": "lakshmi-vitals/1.0",
                            "ts_epoch": now,
                            "conv_id": cid,
                            "regime": "nominal",
                            "model_flips": 0,
                        }
                    ),
                    encoding="utf-8",
                )
                self.assertEqual(sl.read_vitals_flips_and_regime(cid), (0, "nominal"))

                # 4. Global vitals.json without conv_id still works as fallback
                (hdir / "vitals.json").write_text(
                    json.dumps(
                        {
                            "schema": "lakshmi-vitals/1.0",
                            "ts_epoch": now,
                            "regime": "critical",
                            "model_flips": 2,
                        }
                    ),
                    encoding="utf-8",
                )
                self.assertEqual(sl.read_vitals_flips_and_regime("unknown_tab_abc"), (2, "critical"))

    def test_02_wm_handoff_waterfall_default_no_waterfall_and_recursion_guard(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v415-ho-") as tmp:
            td = Path(tmp)
            wf_dir = td / "waterfall"
            cache_dir = td / "cache"
            cache_dir.mkdir()
            tp_long = td / "long_tx" / ".system_generated" / "logs" / "transcript.jsonl"
            tp_long.parent.mkdir(parents=True)
            _write_transcript(tp_long, 92_000, goal="Test default waterfall routing at 92k")

            tp_short = td / "short_tx" / ".system_generated" / "logs" / "transcript.jsonl"
            tp_short.parent.mkdir(parents=True)
            _write_transcript(tp_short, 25_000, goal="Test short session raw routing")

            base_env = {
                **os.environ,
                "WM_WATERFALL_DIR": str(wf_dir),
                "WM_WATERFALL_BIN": str(WATERFALL_BIN),
                "WM_HANDOFF_CACHE_DIR": str(cache_dir),
                "WM_AGY_TELEMETRY": str(td / "agy_telemetry.jsonl"),
                "WM_SIM_BIN": str(td / "no_sim"),
                "WM3_BIN": str(td / "no_wm3"),
            }
            base_env.pop("WM_WATERFALL_INNER", None)
            base_env.pop("WM_HANDOFF_WATERFALL", None)
            base_env["WM_BRAID_ORACLE_ENABLE"] = "0"
            base_env["WM_DISTILLER_ENABLE"] = "0"

            # 1. Long session (>=85k) routes to wm-waterfall automatically and forwards pins/anti-patterns/next
            out_wf = td / "long_crystal.md"
            p_long = subprocess.run(
                [
                    sys.executable,
                    "-S",
                    str(HANDOFF_BIN),
                    "--transcript",
                    str(tp_long),
                    "--cwd",
                    str(KIT),
                    "--pin",
                    "immutable:GATE=passed",
                    "--anti-pattern",
                    "NO_REC=Never recurse into wm-waterfall",
                    "--next",
                    "Continue Phase 2",
                    "--out",
                    str(out_wf),
                ],
                capture_output=True,
                text=True,
                env=base_env,
                timeout=20,
                check=False,
            )
            self.assertEqual(p_long.returncode, 0, p_long.stderr or p_long.stdout)
            txt_wf = out_wf.read_text(encoding="utf-8")
            self.assertIn("[EPOCH_SPINE]", txt_wf)
            self.assertIn("[POOL_DELTA]", txt_wf)
            self.assertIn("GATE", txt_wf)
            self.assertIn("NO_REC", txt_wf)
            self.assertIn("Continue Phase 2", txt_wf)
            self.assertTrue((wf_dir / "whitemagic-agy-kit" / "LATEST_TURN0_CRYSTAL.md").is_file())

            # 2. --no-waterfall forces raw CliffCompaction even on >=85k session
            out_raw = td / "raw_crystal.md"
            p_raw = subprocess.run(
                [
                    sys.executable,
                    "-S",
                    str(HANDOFF_BIN),
                    "--transcript",
                    str(tp_long),
                    "--cwd",
                    str(KIT),
                    "--no-waterfall",
                    "--out",
                    str(out_raw),
                ],
                capture_output=True,
                text=True,
                env=base_env,
                timeout=20,
                check=False,
            )
            self.assertEqual(p_raw.returncode, 0, p_raw.stderr or p_raw.stdout)
            txt_raw = out_raw.read_text(encoding="utf-8")
            self.assertTrue(txt_raw.startswith("# Verbatim Handoff Crystal (CliffCompaction"))
            self.assertNotIn("[EPOCH_SPINE]", txt_raw)

            # 3. WM_WATERFALL_INNER=1 guard blocks waterfall even with --track / --waterfall
            out_inner = td / "inner_crystal.md"
            p_inner = subprocess.run(
                [
                    sys.executable,
                    "-S",
                    str(HANDOFF_BIN),
                    "--transcript",
                    str(tp_long),
                    "--cwd",
                    str(KIT),
                    "--track",
                    "guard_track",
                    "--waterfall",
                    "--out",
                    str(out_inner),
                ],
                capture_output=True,
                text=True,
                env={**base_env, "WM_WATERFALL_INNER": "1"},
                timeout=20,
                check=False,
            )
            self.assertEqual(p_inner.returncode, 0, p_inner.stderr or p_inner.stdout)
            self.assertFalse((wf_dir / "guard_track").exists())
            self.assertNotIn("[EPOCH_SPINE]", out_inner.read_text(encoding="utf-8"))

            # 4. Short session (<85k) without --track/--waterfall stays raw CliffCompaction
            out_short = td / "short_crystal.md"
            p_short = subprocess.run(
                [
                    sys.executable,
                    "-S",
                    str(HANDOFF_BIN),
                    "--transcript",
                    str(tp_short),
                    "--cwd",
                    str(KIT),
                    "--out",
                    str(out_short),
                ],
                capture_output=True,
                text=True,
                env=base_env,
                timeout=20,
                check=False,
            )
            self.assertEqual(p_short.returncode, 0, p_short.stderr or p_short.stdout)
            self.assertNotIn("[EPOCH_SPINE]", out_short.read_text(encoding="utf-8"))

            # 5. End-to-end wm-waterfall pour calling wm-handoff internally does NOT recurse
            fake_home = td / "fake_home"
            fake_tp = (
                fake_home
                / ".gemini"
                / "antigravity-cli"
                / "brain"
                / "conv_e2e_rec"
                / ".system_generated"
                / "logs"
                / "transcript.jsonl"
            )
            fake_tp.parent.mkdir(parents=True)
            _write_transcript(fake_tp, 110_000, goal="E2E non-recursive pour")
            p_wf = subprocess.run(
                [
                    sys.executable,
                    "-S",
                    str(WATERFALL_BIN),
                    "pour",
                    "--track",
                    "e2e_rec_track",
                    "--conv",
                    "conv_e2e_rec",
                    "--cwd",
                    str(KIT),
                    "--no-gen3",
                    "--no-siblings",
                ],
                capture_output=True,
                text=True,
                env={**base_env, "HOME": str(fake_home), "WM_HANDOFF_BIN": str(HANDOFF_BIN)},
                timeout=20,
                check=False,
            )
            self.assertEqual(p_wf.returncode, 0, p_wf.stderr or p_wf.stdout)
            entry = json.loads(p_wf.stdout)
            self.assertEqual(entry["pool_seq"], 1)
            raw_md = Path(entry["raw_handoff_path"]).read_text(encoding="utf-8")
            self.assertTrue(raw_md.startswith("# Verbatim Handoff Crystal (CliffCompaction"))
            self.assertNotIn("[EPOCH_SPINE]", raw_md)

    def test_03_wm_reset_waterfall_default_and_legacy_opt_out(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v415-rst-") as tmp:
            td = Path(tmp)
            wf_dir = td / "waterfall"
            cache_dir = td / "cache"
            cache_dir.mkdir()
            tp = td / "conv_rst" / ".system_generated" / "logs" / "transcript.jsonl"
            tp.parent.mkdir(parents=True)
            _write_transcript(tp, 102_000, goal="Reset waterfall test")

            # Seed cache receipt & crystal for conv_rst
            (cache_dir / "latest_conv_rst.md").write_text(
                "# Verbatim Handoff Crystal (CliffCompaction | source=conv_rst | surface=cli)\n"
                "- **Prior Session:** `conv_rst` (`cli`) | ctx=`102,000` tok\n\n"
                "`crystal_sha256=abc123def456 | est_tokens~40`\n",
                encoding="utf-8",
            )
            (cache_dir / "latest_conv_rst.receipt.json").write_text(
                json.dumps(
                    {
                        "schema": "wm-receipt/1.2",
                        "conv_id": "conv_rst",
                        "last_ctx": 102_000,
                        "crystal_sha256": "abc123def456",
                        "transcript_path": str(tp),
                    }
                ),
                encoding="utf-8",
            )

            env = {
                **os.environ,
                "WM_WATERFALL_DIR": str(wf_dir),
                "WM_WATERFALL_BIN": str(WATERFALL_BIN),
                "WM_HANDOFF_BIN": str(HANDOFF_BIN),
                "WM_HANDOFF_CACHE_DIR": str(cache_dir),
                "WM_AGY_TELEMETRY": str(td / "agy_telemetry.jsonl"),
                "WM_SIM_BIN": str(td / "no_sim"),
                "WM3_BIN": str(td / "no_wm3"),
            }

            # 1. Default wm-reset --dry-run pours Waterfall v2 pool and prints crystal path + pulse/recall cmds
            r_def = subprocess.run(
                [
                    sys.executable,
                    "-S",
                    str(RESET_BIN),
                    "--conv",
                    "conv_rst",
                    "--cwd",
                    str(KIT),
                    "--pin",
                    "immutable:RESET_PIN=ok",
                    "--dry-run",
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=20,
                check=False,
            )
            self.assertEqual(r_def.returncode, 0, r_def.stderr or r_def.stdout)
            j_def = json.loads(r_def.stdout)
            self.assertTrue(j_def.get("waterfall_enabled"), j_def)
            self.assertEqual(j_def.get("waterfall_track"), "whitemagic-agy-kit")
            self.assertTrue(Path(j_def["waterfall_crystal_path"]).is_file())
            self.assertIn("wm-waterfall pulse --track whitemagic-agy-kit", j_def.get("waterfall_pulse_cmd", ""))
            self.assertIn("wm-waterfall recall --track whitemagic-agy-kit", j_def.get("waterfall_recall_cmd", ""))
            self.assertIn("Turn-0 Crystal:", r_def.stderr)
            self.assertIn("wm-waterfall pulse", r_def.stderr)
            self.assertIn("wm-waterfall recall", r_def.stderr)

            crystal_txt = Path(j_def["crystal_path"]).read_text(encoding="utf-8")
            self.assertIn("[EPOCH_SPINE]", crystal_txt)
            self.assertIn("RESET_PIN", crystal_txt)
            self.assertIn("crystal_sha256=", crystal_txt)

            # 2. --legacy / --no-waterfall skips waterfall pour
            r_leg = subprocess.run(
                [
                    sys.executable,
                    "-S",
                    str(RESET_BIN),
                    "--conv",
                    "conv_rst",
                    "--cwd",
                    str(KIT),
                    "--legacy",
                    "--dry-run",
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=20,
                check=False,
            )
            self.assertEqual(r_leg.returncode, 0, r_leg.stderr or r_leg.stdout)
            j_leg = json.loads(r_leg.stdout)
            self.assertFalse(j_leg.get("waterfall_enabled"))
            self.assertEqual(j_leg["crystal_path"], str(cache_dir / "latest_conv_rst.md"))

    def test_04_lakshmi_per_conv_vitals_ttl_gc_and_enoent_safety(self) -> None:
        loader = SourceFileLoader("stop_telemetry_mod", str(KIT / "plugin" / "hooks" / "stop_telemetry.py"))
        spec = importlib.util.spec_from_loader("stop_telemetry_mod", loader)
        assert spec is not None
        st_mod = importlib.util.module_from_spec(spec)
        loader.exec_module(st_mod)

        with tempfile.TemporaryDirectory(prefix="v417-vitals-gc-") as tmp:
            td = Path(tmp)
            now = 200_000.0
            ttl = 86_400
            active_cid = "active_conv_1234567890_extra"
            active_san = st_mod._CONV_ID_SANITIZE_RE.sub("", active_cid)[:20]

            # Global vitals.json (ancient) -> preserved
            (td / "vitals.json").write_text(json.dumps({"ts_epoch": 100}), encoding="utf-8")
            # Active session's own vitals_<san>.json (ancient) -> preserved
            (td / f"vitals_{active_san}.json").write_text(
                json.dumps({"ts_epoch": 100, "conv_id": active_cid}), encoding="utf-8"
            )
            # Fresh sibling (< TTL) -> preserved
            (td / "vitals_fresh_tab.json").write_text(
                json.dumps({"ts_epoch": int(now - 300), "conv_id": "fresh_tab"}), encoding="utf-8"
            )
            # Stale sibling (>= TTL) -> pruned
            (td / "vitals_stale_tab.json").write_text(
                json.dumps({"ts_epoch": int(now - ttl - 60), "conv_id": "stale_tab"}), encoding="utf-8"
            )

            removed = st_mod.gc_stale_vitals(td, active_conv_id=active_cid, now_epoch=now, ttl_secs=ttl)
            self.assertEqual(removed, 1)
            self.assertTrue((td / "vitals.json").is_file())
            self.assertTrue((td / f"vitals_{active_san}.json").is_file())
            self.assertTrue((td / "vitals_fresh_tab.json").is_file())
            self.assertFalse((td / "vitals_stale_tab.json").exists())

            # Rate-limited: second call within 300s skips GC
            (td / "vitals_stale_2.json").write_text(json.dumps({"ts_epoch": 100}), encoding="utf-8")
            self.assertEqual(
                st_mod.gc_stale_vitals(td, active_conv_id=active_cid, now_epoch=now + 10, ttl_secs=ttl),
                0,
            )
            self.assertTrue((td / "vitals_stale_2.json").is_file())

            # After interval elapses (and honoring WM_VITALS_TTL_SECS=600 -> fresh_tab age 505<600 stays, stale_2 pruned)
            with mock.patch.dict(os.environ, {"WM_VITALS_TTL_SECS": "700"}, clear=False):
                self.assertEqual(
                    st_mod.gc_stale_vitals(td, active_conv_id=active_cid, now_epoch=now + 305),
                    1,
                )
            self.assertTrue((td / "vitals_fresh_tab.json").is_file())
            self.assertFalse((td / "vitals_stale_2.json").exists())

            # ENOENT race resilience: unlinking a file mid-iteration does not crash
            race_p = td / "vitals_race_tab.json"
            race_p.write_text(json.dumps({"ts_epoch": 100}), encoding="utf-8")
            orig_unlink = os.unlink

            def _racy_unlink(path):
                orig_unlink(path)
                raise FileNotFoundError(2, "No such file or directory", str(path))

            with mock.patch("os.unlink", side_effect=_racy_unlink):
                rc_race = st_mod.gc_stale_vitals(
                    td, active_conv_id=active_cid, now_epoch=now + 700, ttl_secs=60, rate_limit_secs=0
                )
            self.assertEqual(rc_race, 0)
            self.assertFalse(race_p.exists())


if __name__ == "__main__":
    unittest.main()
