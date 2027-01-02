"""A pytest-xdist worker that is lost, or that hands over no coverage data, fails the run."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from direct_python import PYTHON
from hidden_env import HiddenEnv

HERE = Path(__file__).parent

CONFTEST = """
import os
import pytest
import lost_workers

def pytest_configure(config):
    lost_workers.register(config)
    if this_worker(config) and os.environ["LOSE"] == "coverage":
        config.pluginmanager.unregister(name="_cov")

def this_worker(config):
    return getattr(config, "workerinput", {}).get("workerid") == "gw1"

@pytest.hookimpl(tryfirst=True)
def pytest_sessionfinish(session):
    # Every test is done and reported: the worker ends with no test of its own.
    if this_worker(session.config) and os.environ["LOSE"] == "worker":
        os._exit(0)
"""

INNER = """
import measured

def test_one():
    assert measured.one() == 1

def test_two():
    assert measured.one() == 1
"""

PARALLEL = ("-n", "2")
COVERAGE = ("--cov=measured", "--cov=never_imported")


def run_inner(folder: Path, *options: str, lose: str = "") -> tuple[int, str]:
    """Run two passing tests in their own pytest and return its exit code and its output.

    A parallel run is skipped where pytest-xdist is not installed."""
    if "-n" in options:
        pytest.importorskip("xdist")
    (folder / "conftest.py").write_text(CONFTEST, encoding="utf-8")
    (folder / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (folder / "measured.py").write_text("def one():\n    return 1\n", encoding="utf-8")
    (folder / "test_inner.py").write_text(INNER, encoding="utf-8")
    env = HiddenEnv(os.environ)
    for name in [n for n in env if n.startswith(("PYTEST_", "COV_", "COVERAGE_"))]:
        del env[name]
    env["PYTHONPATH"] = os.pathsep.join((str(HERE), str(folder)))
    env["LOSE"] = lose
    command = [PYTHON, "-m", "pytest", "-p", "no:cacheprovider", "--basetemp", str(folder / "temp"), *options]
    done = subprocess.run(
        command, cwd=folder, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120
    )
    log = done.stdout.decode("utf-8", "replace").replace("\r\n", "\n")
    assert "2 passed" in log, log
    return done.returncode, log


@pytest.mark.parametrize("coverage", [(), COVERAGE], ids=["plain", "coverage"])
def test_a_worker_that_ends_without_a_test_fails_the_run(tmp_path: Path, coverage: tuple[str, ...]) -> None:
    """Every test passed and was reported, but one worker ended before it had finished its session."""
    code, log = run_inner(tmp_path, *PARALLEL, *coverage, lose="worker")
    assert code == 1, log
    assert log.count("LOST WORKER: gw1 ended early") == 2, log  # at once, and in the summary
    assert "LOST WORKER: gw0" not in log and "LOST WORKER: gw2" not in log, log


def test_a_worker_without_coverage_data_fails_the_run(tmp_path: Path) -> None:
    """The worker ends as it should, but never says that its coverage data is saved."""
    code, log = run_inner(tmp_path, *PARALLEL, *COVERAGE, lose="coverage")
    assert code == 1, log
    assert log.count("LOST WORKER: gw1 handed over no coverage data") == 2, log
    assert "LOST WORKER: gw0" not in log, log


@pytest.mark.parametrize(
    "options",
    [
        PARALLEL,
        (*PARALLEL, *COVERAGE),
        (*PARALLEL, *COVERAGE, "--no-cov"),
        COVERAGE,
        ("-p", "no:xdist"),
        ("-p", "no:xdist", "-p", "no:pytest_cov"),
    ],
    ids=["workers", "workers-coverage", "workers-no-cov", "serial-coverage", "no-xdist", "no-plugins"],
)
def test_a_complete_run_passes(tmp_path: Path, options: tuple[str, ...]) -> None:
    """Nothing is lost: the run passes, also in one process, where coverage warns of a module not imported."""
    code, log = run_inner(tmp_path, *options)
    assert code == 0, log
    assert "LOST WORKER" not in log, log
    if options == COVERAGE:
        assert "never_imported was never imported" in log, log


def test_this_run_is_watched(request: pytest.FixtureRequest) -> None:
    """`conftest.py` registers the check in the process that leads the run, and only there."""
    registered = request.config.pluginmanager.hasplugin("komadirector-lost-workers")
    assert registered is not hasattr(request.config, "workerinput")
