"""A test that hangs, and one that fails, are in the log before the run ends."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
import stuck_tests
from direct_python import PYTHON
from hidden_env import HiddenEnv

HERE = Path(__file__).parent

CONFTEST = """
import stuck_tests

def pytest_configure(config):
    stuck_tests.register(config, limit=1)
"""

INNER = """
import threading
import pytest

@pytest.fixture
def slow_end():
    yield
    threading.Event().wait(3)

def test_fails_and_hangs_in_its_teardown(slow_end):
    assert "left" == "right", "the reason \uc774\uc720"

def test_hangs():
    threading.Event().wait(3)

def test_is_quick():
    pass
"""


@pytest.mark.parametrize("workers", [0, 2])
def test_the_log_names_what_hangs_and_what_failed(tmp_path: Path, workers: int) -> None:
    """With and without pytest-xdist workers: names, phases, stacks and the error, and the result stays."""
    if workers:
        pytest.importorskip("xdist")
    (tmp_path / "conftest.py").write_text(CONFTEST, encoding="utf-8")
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "test_inner.py").write_text(INNER, encoding="utf-8")
    env = HiddenEnv(os.environ)
    for name in [n for n in env if n.startswith(("PYTEST_", "COV_", "COVERAGE_"))]:
        del env[name]
    env["PYTHONPATH"] = str(HERE)
    env["PYTHONIOENCODING"] = "ascii"  # the reason has letters that this output cannot show
    command = [PYTHON, "-m", "pytest", "-p", "no:cacheprovider", "--basetemp", str(tmp_path / "temp")]
    command += ["-n", str(workers), "--dist", "worksteal"] if workers else []
    done = subprocess.run(
        command, cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120
    )
    log = done.stdout.decode("utf-8", "replace").replace("\r\n", "\n")
    file = "test_inner.py::"

    # On a slow machine the first report can come in an earlier phase; the hang itself lasts for several.
    for stuck in (r"test_fails_and_hangs_in_its_teardown \(teardown\)", r"test_hangs \(call\)"):
        assert re.search(rf"STILL RUNNING after \d+ s: {file}{stuck}", log), log
    assert " in slow_end\n" in log and " in test_hangs\n" in log, log

    at_once, _, at_the_end = log.partition("= FAILURES =")
    assert f"\nFAILED NOW: {file}test_fails_and_hangs_in_its_teardown (call)\n" in at_once, log
    assert re.search(r"\nE +AssertionError: the reason .*\n", at_once), log
    assert "1 failed, 2 passed" in at_the_end, log
    assert done.returncode == 1, log


def test_this_run_is_watched(request: pytest.FixtureRequest) -> None:
    """`conftest.py` registers the watch, with a limit well inside the limit of the CI step."""
    watch = request.config.pluginmanager.get_plugin("komadirector-stuck-test-watch")
    assert isinstance(watch, stuck_tests.StuckTestWatch)
    assert watch._limit == stuck_tests.STUCK_AFTER_SEC == 300
