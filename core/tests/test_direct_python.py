"""`direct_python.PYTHON` is the tests' own Python in one process instead of two."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import Any

import pytest
from direct_python import LAUNCHER_ENV, PYTHON

REPORT = """
import importlib.metadata, json, os, sys
import komadirector, pydantic
print(json.dumps({
    "executable": sys.executable,
    "base": sys._base_executable,
    "prefixes": [sys.prefix, sys.exec_prefix, sys.base_prefix],
    "version": sys.version,
    "path": sys.path,
    "packages": sorted(f"{d.name} {d.version}" for d in importlib.metadata.distributions()),
    "files": [komadirector.__file__, pydantic.__file__],
    "environment": sorted(os.environ),
    "parent": os.getppid(),
}))
"""


def _report(python: str) -> dict[str, Any]:
    done = subprocess.run([python, "-c", REPORT], capture_output=True, text=True, check=True, timeout=120)
    return dict(json.loads(done.stdout))


def test_the_child_is_the_same_python() -> None:
    """Packages, version, prefixes, import path and environment are those of a start with `sys.executable`."""
    usual, direct = _report(sys.executable), _report(PYTHON)
    assert direct.pop("parent") == os.getpid()
    usual.pop("parent")  # the launcher, in a virtual environment on Windows
    assert direct == usual
    assert direct["prefixes"][0] == sys.prefix
    assert LAUNCHER_ENV not in direct["environment"]


@pytest.mark.skipif(sys.platform != "win32" or sys.prefix == sys.base_prefix, reason="no launcher here")
def test_the_launcher_is_left_out() -> None:
    assert PYTHON == sys._base_executable != sys.executable  # type: ignore[attr-defined]
