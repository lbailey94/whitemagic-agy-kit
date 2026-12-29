#!/usr/bin/env python3
"""v4.12 beacons: pre_tool_guard swarm SPAWNED/DONE and stop_telemetry STOP beacons."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
PRE_GUARD = KIT / "plugin" / "hooks" / "pre_tool_guard.py"
STOP_HOOK = KIT / "plugin" / "hooks" / "stop_telemetry.py"


def _write_transcript(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n",
        encoding="utf-8",
    )
    return path


class PreToolGuardBeaconTests(unittest.TestCase):
    def _env(self, root: Path, beacon_path: Path) -> dict[str, str]:
        env = os.environ.copy()
        for key in (
            "WM_SWARM_GUARD_OFF",
            "WM_AGY_BENCH_VANILLA",
            "WM_SWARM_ALLOWED_PATHS",
            "WM_SWARM_HOP",
        ):
            env.pop(key, None)
        env["WM_SQUEEZE_NO_STATS"] = "1"
        env["WM_HOOK_STATE_DIR"] = str(root / "state")
        env["WM_HANDOFF_CACHE_DIR"] = str(root / "hcache")
        env["WM_LAKSHMI_DIR"] = str(root / "lakshmi")
        env["WM_SIM_LEDGER"] = str(root / "sim_ledger.jsonl")
        env["WM_TEST_MODE"] = "1"
        env["WM_FLEET_BEACONS_PATH"] = str(beacon_path)
        return env

    def _run_guard(self, payload: dict, env: dict[str, str]) -> dict:
        proc = subprocess.run(
            [sys.executable, "-S", "-B", str(PRE_GUARD)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=5,
            env=env,
            cwd=str(KIT),
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_swarm_add_emits_enriched_spawned_beacon(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v412-spawn-") as tmp:
            root = Path(tmp)
            beacon = root / "fleet_beacons.jsonl"
            decision = self._run_guard(
                {
                    "conversationId": "coord-conv-001",
                    "toolCall": {
                        "name": "swarm",
                        "args": {
                            "action": "add",
                            "name": "soldier-2",
                            "model": "gemini-4-hydrogen-high",
                            "brief": "implement beacons",
                        },
                    },
                },
                self._env(root, beacon),
            )
            self.assertEqual(decision.get("decision"), "allow")
            lines = [json.loads(x) for x in beacon.read_text(encoding="utf-8").splitlines() if x.strip()]
            self.assertEqual(len(lines), 1)
            rec = lines[0]
            self.assertEqual(rec["schema"], "gas-beacon/1.0")
            self.assertTrue(rec.get("ts"))
            self.assertIsInstance(rec.get("ts_epoch"), int)
            self.assertEqual(rec["run_id"], "coord-conv-001")
            self.assertEqual(rec["lane"], "soldier-2")
            self.assertEqual(rec["tier"], "tier2-hydrogen")
            self.assertEqual(rec["model"], "gemini-4-hydrogen-high")
            self.assertEqual(rec["state"], "SPAWNED")
            self.assertEqual(rec["status"], "SPAWNED")
            self.assertEqual(rec["source"], "swarm")

    def test_swarm_kill_enriches_from_members_and_worker_transcript(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v412-kill-") as tmp:
            root = Path(tmp)
            beacon = root / "fleet_beacons.jsonl"
            brain = root / "brain"
            coord_dir = brain / "coord-conv-111"
            worker_dir = brain / "worker-conv-222"

            coord_tp = _write_transcript(
                coord_dir / ".system_generated" / "logs" / "transcript.jsonl",
                [
                    {
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-neon-medium",
                        "input_tokens": 5000,
                        "cache_read_tokens": 35000,
                    }
                ],
            )
            _write_transcript(
                worker_dir / ".system_generated" / "logs" / "transcript.jsonl",
                [
                    {
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-hydrogen-high",
                        "input_tokens": 3000,
                        "cache_read_tokens": 39000,
                    }
                ],
            )
            members_path = coord_dir / ".system_generated" / "swarm" / "members.json"
            members_path.parent.mkdir(parents=True, exist_ok=True)
            members_path.write_text(
                json.dumps(
                    {
                        "title": "test swarm",
                        "members": {
                            "coordinator": {
                                "conversation_id": "coord-conv-111",
                                "role": "coordinator",
                                "model": "gemini-4-neon-medium",
                            },
                            "soldier-2": {
                                "conversation_id": "worker-conv-222",
                                "role": "worker",
                                "model": "gemini-4-hydrogen-high",
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )

            decision = self._run_guard(
                {
                    "conversationId": "coord-conv-111",
                    "transcriptPath": str(coord_tp),
                    "toolCall": {
                        "name": "swarm",
                        "args": {"action": "kill", "name": "soldier-2"},
                    },
                },
                self._env(root, beacon),
            )
            self.assertEqual(decision.get("decision"), "allow")
            lines = [json.loads(x) for x in beacon.read_text(encoding="utf-8").splitlines() if x.strip()]
            self.assertEqual(len(lines), 1)
            rec = lines[0]
            self.assertEqual(rec["schema"], "gas-beacon/1.0")
            self.assertEqual(rec["run_id"], "coord-conv-111")
            self.assertEqual(rec["lane"], "soldier-2")
            self.assertEqual(rec["tier"], "tier2-hydrogen")
            self.assertEqual(rec["model"], "gemini-4-hydrogen-high")
            self.assertEqual(rec["state"], "DONE")
            self.assertEqual(rec["status"], "DONE")
            self.assertEqual(rec["reason"], "killed")
            self.assertEqual(rec["source"], "swarm")
            self.assertEqual(rec["ctx_tok"], 42000)
            self.assertEqual(rec["cache_hit_pct"], 92.9)

    def test_swarm_kill_without_members_never_blocks(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v412-kill-missing-") as tmp:
            root = Path(tmp)
            beacon = root / "fleet_beacons.jsonl"
            decision = self._run_guard(
                {
                    "conversationId": "coord-conv-999",
                    "transcriptPath": str(root / "missing" / "transcript.jsonl"),
                    "toolCall": {
                        "name": "swarm",
                        "args": {"action": "kill", "name": "ghost-worker"},
                    },
                },
                self._env(root, beacon),
            )
            self.assertEqual(decision.get("decision"), "allow")
            lines = [json.loads(x) for x in beacon.read_text(encoding="utf-8").splitlines() if x.strip()]
            self.assertEqual(len(lines), 1)
            self.assertEqual(lines[0]["state"], "DONE")
            self.assertEqual(lines[0]["reason"], "killed")
            self.assertEqual(lines[0]["model"], "inherit")


class StopTelemetryBeaconTests(unittest.TestCase):
    def _env(
        self,
        root: Path,
        beacon_path: Path,
        extra: dict[str, str] | None = None,
    ) -> dict[str, str]:
        env = os.environ.copy()
        for key in (
            "WM_AGY_BENCH_VANILLA",
            "WM_SWARM_LANE",
            "WM_SWARM_RUN_ID",
            "WM_SWARM_BEACON_STATE",
            "WM_EMIT_STOP_BEACON",
            "WM_BRAIN_ROOT",
        ):
            env.pop(key, None)
        env["WM_AGY_TELEMETRY"] = str(root / "agy_telemetry.jsonl")
        env["WM_HANDOFF_CACHE_DIR"] = str(root / "hcache")
        env["WM_FLEET_BEACONS_PATH"] = str(beacon_path)
        env["WM_AUTO_CRYSTAL_OFF"] = "1"
        if extra:
            env.update(extra)
        return env

    def _run_stop(self, payload: dict, env: dict[str, str]) -> dict:
        proc = subprocess.run(
            [sys.executable, "-S", "-B", str(STOP_HOOK)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=5,
            env=env,
            cwd=str(KIT),
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_stop_emits_beacon_when_matched_via_members_json(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v412-stop-members-") as tmp:
            root = Path(tmp)
            beacon = root / "fleet_beacons.jsonl"
            brain = root / "brain"
            coord_dir = brain / "coord-conv-abc"
            worker_dir = brain / "worker-conv-xyz"

            members_path = coord_dir / ".system_generated" / "swarm" / "members.json"
            members_path.parent.mkdir(parents=True, exist_ok=True)
            members_path.write_text(
                json.dumps(
                    {
                        "title": "v4.12 swarm",
                        "members": {
                            "coordinator": {
                                "conversation_id": "coord-conv-abc",
                                "role": "coordinator",
                                "model": "gemini-4-neon-high",
                            },
                            "soldier-2": {
                                "conversation_id": "worker-conv-xyz",
                                "role": "worker",
                                "model": "gemini-4-hydrogen-high",
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )

            worker_tp = _write_transcript(
                worker_dir / ".system_generated" / "logs" / "transcript.jsonl",
                [
                    {
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-hydrogen-high",
                        "input_tokens": 1800,
                        "cache_read_tokens": 20000,
                        "output_tokens": 300,
                    },
                    {
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-hydrogen-high",
                        "input_tokens": 2940,
                        "cache_read_tokens": 39060,
                        "output_tokens": 450,
                    },
                ],
            )

            decision = self._run_stop(
                {
                    "conversationId": "worker-conv-xyz",
                    "transcriptPath": str(worker_tp),
                    "terminationReason": "NO_TOOL_CALL",
                },
                self._env(root, beacon),
            )
            self.assertEqual(decision.get("decision"), "allow")
            self.assertTrue(beacon.is_file(), "stop_telemetry did not emit swarm beacon")
            lines = [json.loads(x) for x in beacon.read_text(encoding="utf-8").splitlines() if x.strip()]
            self.assertEqual(len(lines), 1)
            rec = lines[0]
            self.assertEqual(rec["schema"], "gas-beacon/1.0")
            self.assertTrue(rec.get("ts"))
            self.assertIsInstance(rec.get("ts_epoch"), int)
            self.assertEqual(rec["run_id"], "coord-conv-abc")
            self.assertEqual(rec["lane"], "soldier-2")
            self.assertEqual(rec["tier"], "tier2-hydrogen")
            self.assertEqual(rec["model"], "gemini-4-hydrogen-high")
            self.assertEqual(rec["state"], "STOP")
            self.assertEqual(rec["ctx_tok"], 42000)
            self.assertEqual(rec["cache_hit_pct"], 93.0)
            self.assertEqual(rec["uncached_tok"], 4740)
            self.assertEqual(rec["source"], "swarm_stop")

    def test_stop_emits_beacon_via_env_lane_and_state_override(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v412-stop-env-") as tmp:
            root = Path(tmp)
            beacon = root / "fleet_beacons.jsonl"
            tp = _write_transcript(
                root / "solo" / "transcript.jsonl",
                [
                    {
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-neon-medium",
                        "input_tokens": 2500,
                        "cache_read_tokens": 47500,
                        "output_tokens": 200,
                    }
                ],
            )
            decision = self._run_stop(
                {
                    "conversationId": "env-worker-777",
                    "transcriptPath": str(tp),
                },
                self._env(
                    root,
                    beacon,
                    extra={
                        "WM_SWARM_LANE": "gas-officer",
                        "WM_SWARM_BEACON_STATE": "DONE",
                    },
                ),
            )
            self.assertEqual(decision.get("decision"), "allow")
            lines = [json.loads(x) for x in beacon.read_text(encoding="utf-8").splitlines() if x.strip()]
            self.assertEqual(len(lines), 1)
            rec = lines[0]
            self.assertEqual(rec["lane"], "gas-officer")
            self.assertEqual(rec["run_id"], "env-worker-777")
            self.assertEqual(rec["tier"], "tier3-neon")
            self.assertEqual(rec["model"], "gemini-4-neon-medium")
            self.assertEqual(rec["state"], "DONE")
            self.assertEqual(rec["ctx_tok"], 50000)
            self.assertEqual(rec["cache_hit_pct"], 95.0)
            self.assertEqual(rec["uncached_tok"], 2500)
            self.assertEqual(rec["source"], "swarm_stop")

    def test_stop_does_not_emit_for_non_worker(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v412-stop-nonworker-") as tmp:
            root = Path(tmp)
            beacon = root / "fleet_beacons.jsonl"
            brain = root / "brain"
            coord_dir = brain / "coord-conv-only"
            members_path = coord_dir / ".system_generated" / "swarm" / "members.json"
            members_path.parent.mkdir(parents=True, exist_ok=True)
            members_path.write_text(
                json.dumps(
                    {
                        "members": {
                            "coordinator": {
                                "conversation_id": "coord-conv-only",
                                "role": "coordinator",
                                "model": "gemini-4-neon-high",
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            coord_tp = _write_transcript(
                coord_dir / ".system_generated" / "logs" / "transcript.jsonl",
                [
                    {
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 1000,
                        "cache_read_tokens": 9000,
                    }
                ],
            )
            decision = self._run_stop(
                {
                    "conversationId": "coord-conv-only",
                    "transcriptPath": str(coord_tp),
                },
                self._env(root, beacon),
            )
            self.assertEqual(decision.get("decision"), "allow")
            self.assertFalse(beacon.exists(), "coordinator should not emit worker STOP beacon")


if __name__ == "__main__":
    unittest.main()
