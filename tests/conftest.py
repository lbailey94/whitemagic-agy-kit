#!/usr/bin/env python3
"""Pytest session isolation for Waterfall directories.

Prevents tests from creating tmp* track directories or rows in
~/.local/share/whitemagic/waterfall/ unless explicitly overridden.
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
    wf_dir.mkdir(parents=True, exist_ok=True)
    for k in ("WM_WATERFALL_ROOT", "WM_WATERFALL_DIR"):
        _ORIG_ENV[k] = os.environ.get(k)
        if not os.environ.get(k):
            os.environ[k] = str(wf_dir)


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
    os.environ.setdefault("WM_WATERFALL_ROOT", str(wf_dir))
    os.environ.setdefault("WM_WATERFALL_DIR", str(wf_dir))
    return wf_dir
