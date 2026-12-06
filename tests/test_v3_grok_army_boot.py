#!/usr/bin/env python3
"""Fleet Evolution v3-B: Grok Army boot flags, Battlefield Map, and brief budget."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
BOOT = KIT / "bin" / "wm-swarm-boot"
MAX_BRIEF_CHARS = 600 * 4

PLAYBOOK = (
    "## Grok Army Playbook",
    "wm-grok-fleet --auto-slice --preset patch --confined",
    "wm-fleet immortal",
    "0% Neon",
    "<80k Hydrogen ctx",
    "<=150-tok CPR",
    "strict NO-CLAUDE policy",
)

_FLEET_STUB = r"""#!/bin/sh
out=
prev=
for arg in "$@"; do
  if [ "$prev" = "--out" ]; then
    out=$arg
  fi
  prev=$arg
done
if [ "$1" = "scouts" ] && [ -n "$out" ]; then
  printf '%s\n' '# Battlefield Map (wm-fleet scouts)' 'latency: 28ms' > "$out"
  exit 0
fi
exit 1
"""


def _write_edict(path: Path, *, goal: str, lanes: list[dict] | None = None) -> None:
    if lanes is None:
        lanes = [
            {
                "name": "soldier-a",
                "role": "soldier",
                "workspace": "share",
                "scope_paths": ["bin/wm-swarm-boot"],
                "verify_cmd": "true",
                "task": "Own the boot CLI",
            }
        ]
    path.write_text(
        json.dumps(
            {
                "edict_id": "edict-v3b-grok-army",
                "goal": goal,
                "lanes": lanes,
            }
        ),
        encoding="utf-8",
    )


def _quiet_env(tmp: Path, *, fleet_stub: bool = False) -> dict[str, str]:
    bin_dir = tmp / "stub-bin"
    bin_dir.mkdir(exist_ok=True)
    sim = bin_dir / "wm-sim"
    sim.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    sim.chmod(0o755)
    if fleet_stub:
        fleet = bin_dir / "wm-fleet"
        fleet.write_text(_FLEET_STUB, encoding="utf-8")
        fleet.chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    return env


def _boot(
    tmp: Path,
    *args: str,
    goal: str = "Boot the Grok Army slice",
    lanes: list[dict] | None = None,
    fleet_stub: bool = False,
) -> tuple[dict, str, Path]:
    edict = tmp / "edict.json"
    _write_edict(edict, goal=goal, lanes=lanes)
    out = tmp / "out"
    proc = subprocess.run(
        [
            sys.executable,
            str(BOOT),
            "--edict",
            str(edict),
            "--repo",
            str(KIT),
            "--out-dir",
            str(out),
            "--json",
            *args,
        ],
        capture_output=True,
        text=True,
        timeout=40,
        cwd=str(KIT),
        env=_quiet_env(tmp, fleet_stub=fleet_stub),
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    summary = json.loads(proc.stdout)
    brief = (out / "officer_brief.md").read_text(encoding="utf-8")
    return summary, brief, out


def _assert_budget(summary: dict, brief: str) -> None:
    assert len(brief) <= MAX_BRIEF_CHARS
    assert len(brief) // 4 <= 600
    assert summary["brief_tokens"] <= 600


def _assert_playbook(brief: str) -> None:
    for marker in PLAYBOOK:
        assert marker in brief, marker


def _assert_map(out: Path, brief: str) -> None:
    map_path = out / "swarm_map.md"
    assert map_path.is_file()
    assert map_path.stat().st_size > 0
    assert "swarm_map.md" in brief
    assert "Battlefield Map" in brief
    assert "wm-fleet scouts" in brief
    assert "28ms" in brief


def test_grok_army_defaults_on_for_hydrogen_officer(tmp_path: Path) -> None:
    summary, brief, out = _boot(tmp_path)
    assert summary["officer_model"] == "gemini-4-hydrogen-xhigh"
    assert "hydrogen" in summary["officer_model"]
    assert summary["grok_army"] is True
    _assert_playbook(brief)
    _assert_map(out, brief)
    _assert_budget(summary, brief)


def test_no_grok_army_opts_out_hydrogen_officer(tmp_path: Path) -> None:
    summary, brief, out = _boot(tmp_path, "--no-grok-army")
    assert "hydrogen" in summary["officer_model"]
    assert summary["grok_army"] is False
    assert "## Grok Army Playbook" not in brief
    assert "wm-grok-fleet --auto-slice --preset patch --confined" not in brief
    _assert_map(out, brief)
    _assert_budget(summary, brief)


def test_explicit_grok_army_enables_non_hydrogen_officer(tmp_path: Path) -> None:
    summary, brief, out = _boot(
        tmp_path,
        "--grok-army",
        "--officer-model",
        "gemini-4-flash",
    )
    assert "hydrogen" not in summary["officer_model"].lower()
    assert summary["grok_army"] is True
    _assert_playbook(brief)
    _assert_map(out, brief)
    _assert_budget(summary, brief)


def test_non_hydrogen_officer_defaults_grok_army_off(tmp_path: Path) -> None:
    summary, brief, out = _boot(tmp_path, "--officer-model", "gemini-4-flash")
    assert summary["grok_army"] is False
    assert "## Grok Army Playbook" not in brief
    _assert_map(out, brief)
    _assert_budget(summary, brief)


def test_battlefield_map_playbook_and_token_budget(tmp_path: Path) -> None:
    lanes = [
        {
            "name": f"soldier-{idx}",
            "role": "soldier",
            "workspace": "share",
            "scope_paths": [f"area_{idx}/lib.rs"],
            "verify_cmd": "echo " + ("pad-" * 40),
            "task": "hold the lease",
        }
        for idx in range(14)
    ]
    summary, brief, out = _boot(
        tmp_path,
        goal="Grok Army battlefield " + ("scope " * 80),
        lanes=lanes,
        fleet_stub=True,
    )
    assert summary["grok_army"] is True
    assert summary["swarm_map_source"] == "wm-fleet-scouts"
    map_text = (out / "swarm_map.md").read_text(encoding="utf-8")
    assert map_text.startswith("# Battlefield Map (wm-fleet scouts)")
    assert "28ms" in map_text
    _assert_playbook(brief)
    _assert_map(out, brief)
    _assert_budget(summary, brief)
