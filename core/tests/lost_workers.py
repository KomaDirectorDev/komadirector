"""Fails a parallel run that lost a pytest-xdist worker, or the coverage data of one.

pytest-xdist replaces a worker that ends early. When that worker had no test at that moment every test still
passes, and so does the run. pytest-cov only names a worker that handed over no coverage data in its report.
`conftest.py` registers `LostWorkers` in the process that leads the run. Its `pytest_testnodedown` is called
by pytest-xdist alone, so a run in one process is never changed. Warnings are no sign of a loss and are not
looked at: coverage warns of every module a run does not import, which is normal for a part of the tests.
"""

from __future__ import annotations

from collections.abc import Generator
from typing import Any

import pytest

COVERAGE_RECEIPT = "cov_worker_node_id"
"""What pytest-cov puts into a worker's output once the worker's coverage data is saved. If a later version
names it differently, every parallel run with coverage fails: that is noticed, a lost worker is not."""


class LostWorkers:
    """Notes lost workers as they go down, and fails the session at its end if there was one."""

    def __init__(self, config: pytest.Config) -> None:
        self._config = config
        self._lost: dict[str, str] = {}

    def _coverage_is_on(self) -> bool:
        return self._config.pluginmanager.hasplugin("_cov") and not self._config.getoption("no_cov")

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node: Any, error: object | None) -> None:
        """Note a worker that ended with an error, or without the receipt for its coverage data."""
        if error:
            reason = f"ended early ({(str(error).strip().splitlines() or ['no reason given'])[-1]})"
        elif self._coverage_is_on() and COVERAGE_RECEIPT not in getattr(node, "workeroutput", {}):
            reason = "handed over no coverage data"
        else:
            return
        worker = node.gateway.id
        self._lost[worker] = reason
        reporter = self._config.pluginmanager.get_plugin("terminalreporter")
        if reporter is not None:
            reporter.write_line(f"\nLOST WORKER: {worker} {reason}")
            reporter.flush()

    @pytest.hookimpl(wrapper=True)
    def pytest_runtestloop(self, session: pytest.Session) -> Generator[None, object, object]:
        """Count a loss as a failure here, as pytest-cov does for its floor: pytest reads the count right
        after the loop, before `pytest_sessionfinish`."""
        result = yield
        if self._lost:
            session.testsfailed += 1
        return result

    def pytest_terminal_summary(self, terminalreporter: pytest.TerminalReporter) -> None:
        """Name the lost workers again at the end, where a failed run is read first."""
        if not self._lost:
            return
        terminalreporter.section("lost workers: the run failed")
        for worker, reason in self._lost.items():
            terminalreporter.write_line(f"LOST WORKER: {worker} {reason}")


def register(config: pytest.Config) -> None:
    """Add the check to the process that leads the run; a pytest-xdist worker does not check itself."""
    if not hasattr(config, "workerinput"):
        config.pluginmanager.register(LostWorkers(config), "komadirector-lost-workers")
