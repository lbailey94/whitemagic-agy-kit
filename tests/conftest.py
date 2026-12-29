#!/usr/bin/env python3
"""Pytest session isolation for Waterfall and Gen3 store directories.

Prevents tests from creating tmp* track directories in
~/.local/share/whitemagic/waterfall/ or writing test checkpoints/memories into
the live ~/.local/share/whitemagic/gen3 store unless explicitly overridden.
"""
from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

import pytest

_SESSION_TMP: Path | None = None
_ORIG_ENV: dict[str, str | None] = {}


def pytest_configure(config: pytest.Config) -> None:
    global _SESSION_TMP
    _SESSION_TMP = Path(tempfile.mkdtemp(prefix="wm_pytest_wf_"))
    wf_dir = _SESSION_TMP / "waterfall"
    gen3_dir = _SESSION_TMP / "gen3"
    lakshmi_dir = _SESSION_TMP / "lakshmi"
    wf_dir.mkdir(parents=True, exist_ok=True)
    gen3_dir.mkdir(parents=True, exist_ok=True)
    lakshmi_dir.mkdir(parents=True, exist_ok=True)
    for k in ("WM_WATERFALL_ROOT", "WM_WATERFALL_DIR"):
        _ORIG_ENV[k] = os.environ.get(k)
        os.environ[k] = str(wf_dir)
    for k in ("WM3_STORE", "WM_GEN3_STORE"):
        _ORIG_ENV[k] = os.environ.get(k)
        os.environ[k] = str(gen3_dir)
    _ORIG_ENV["WM_LAKSHMI_DIR"] = os.environ.get("WM_LAKSHMI_DIR")
    os.environ["WM_LAKSHMI_DIR"] = str(lakshmi_dir)
    _ORIG_ENV["WM_SIM_LEDGER"] = os.environ.get("WM_SIM_LEDGER")
    os.environ["WM_SIM_LEDGER"] = str(_SESSION_TMP / "sim_ledger.jsonl")
    _ORIG_ENV["WM_TEST_MODE"] = os.environ.get("WM_TEST_MODE")
    os.environ["WM_TEST_MODE"] = "1"
    for pk in ("NO_PROXY", "no_proxy"):
        _ORIG_ENV[pk] = os.environ.get(pk)
        cur = [x.strip() for x in (os.environ.get(pk) or "").split(",") if x.strip()]
        for host in ("127.0.0.1", "localhost", "::1"):
            if host not in cur:
                cur.append(host)
        os.environ[pk] = ",".join(cur)


def pytest_unconfigure(config: pytest.Config) -> None:
    for k, orig in _ORIG_ENV.items():
        if orig is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = orig
    _ORIG_ENV.clear()
    if _SESSION_TMP is not None:
        shutil.rmtree(_SESSION_TMP, ignore_errors=True)


@pytest.fixture(scope="session", autouse=True)
def _isolate_waterfall_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if _SESSION_TMP is not None:
        return _SESSION_TMP / "waterfall"
    wf_dir = tmp_path_factory.mktemp("wm_waterfall_session")
    gen3_dir = tmp_path_factory.mktemp("wm_gen3_session")
    lakshmi_dir = tmp_path_factory.mktemp("wm_lakshmi_session")
    os.environ.setdefault("WM_WATERFALL_ROOT", str(wf_dir))
    os.environ.setdefault("WM_WATERFALL_DIR", str(wf_dir))
    os.environ.setdefault("WM3_STORE", str(gen3_dir))
    os.environ.setdefault("WM_GEN3_STORE", str(gen3_dir))
    os.environ.setdefault("WM_LAKSHMI_DIR", str(lakshmi_dir))
    os.environ.setdefault("WM_SIM_LEDGER", str(lakshmi_dir.parent / "sim_ledger.jsonl"))
    os.environ.setdefault("WM_TEST_MODE", "1")
    return wf_dir
