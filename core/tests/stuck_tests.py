"""Says in the test log what a run knows before it ends.

A run that hangs is stopped by the limit of its CI step, and pytest prints names, errors and durations only at
its end. `conftest.py` registers two plugins, which only print and never change a result:

- `StuckTestWatch`, in every process that runs tests: a test that is still running after `STUCK_AFTER_SEC`
  gets its name and the stacks of all threads printed, and again each time that long has passed.
- `FailedAtOnce`, in the process that prints the results: a failed test is named with its error at once.

pytest's own `faulthandler_timeout` is not enough: it cancels its timer when a test fails, so a test that
fails and then hangs in its teardown prints nothing. It does not name the test either, and in a fixture the
stacks do not show it.
"""

from __future__ import annotations

import contextlib
import faulthandler
import os
import sys
import tempfile
import threading
from collections.abc import Generator

import pytest

STUCK_AFTER_SEC = 300.0
"""Clearly above the slowest test of the passed core jobs looked at (155 s, 2026-12-28)."""


def _stderr_copy() -> int:
    """Return an own copy of the run's error output, which stays open and which pytest's capture leaves alone.

    Call it while pytest is being configured, when nothing is captured. `sys.stderr` comes first: in a
    pytest-xdist worker on Windows descriptor 2 leads nowhere, and only `sys.stderr` still leads to the log.
    """
    for stream in (sys.stderr, sys.__stderr__):
        with contextlib.suppress(AttributeError, OSError, ValueError):
            if stream is not None:
                return os.dup(stream.fileno())
    return os.dup(2)


class StuckTestWatch:
    """Prints the name and all stacks of a test that runs longer than `limit` seconds, teardown included."""

    def __init__(self, limit: float = STUCK_AFTER_SEC) -> None:
        self._limit = limit
        self._out = _stderr_copy()
        self._stacks = tempfile.TemporaryFile()  # noqa: SIM115  (open for the whole run)
        self._changed = threading.Condition()
        self._test: str | None = None
        self._count = 0  # tells two runs of the same test apart
        self._closed = False
        # One thread for the whole run, so that no test sees a thread come or go.
        self._thread = threading.Thread(target=self._watch, name="stuck-test-watch", daemon=True)
        self._thread.start()

    def _set(self, test: str | None) -> None:
        with self._changed:
            self._test = test
            self._count += 1
            self._changed.notify_all()

    def _watch(self) -> None:
        with self._changed:
            while not self._closed:
                count, after = self._count, 0.0
                while not self._changed.wait_for(
                    lambda count=count: self._closed or self._count != count,  # type: ignore[misc]
                    self._limit if self._test is not None else None,
                ):
                    after += self._limit
                    self._report(after)

    def _report(self, after: float) -> None:
        # `PYTEST_CURRENT_TEST` ends with the phase: (setup), (call) or (teardown).
        phase = os.environ.get("PYTEST_CURRENT_TEST", "").rpartition(" ")[2]
        head = f"\nSTILL RUNNING after {after:g} s: {self._test} {phase} (stacks of all threads follow)\n"
        end = f"End of the stacks of {self._test}\n"
        with contextlib.suppress(OSError):  # the output is gone: nobody is left to tell
            # `dump_traceback` writes in many small pieces, which mix with those of another worker that
            # reports at the same time. So they go to a file first, and then out in one write.
            self._stacks.seek(0)
            self._stacks.truncate()
            faulthandler.dump_traceback(file=self._stacks, all_threads=True)
            self._stacks.seek(0)
            stacks = self._stacks.read()
            os.write(
                self._out,
                head.encode("utf-8", "backslashreplace") + stacks + end.encode("utf-8", "backslashreplace"),
            )

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_protocol(self, item: pytest.Item) -> Generator[None, object, object]:
        """Watch one test from its setup to the end of its teardown."""
        self._set(item.nodeid)
        try:
            return (yield)
        finally:
            self._set(None)

    def pytest_unconfigure(self) -> None:
        """End the thread and give the copy of the error output back."""
        with self._changed:
            self._closed = True
            self._changed.notify_all()
        self._thread.join(10)
        if not self._thread.is_alive():
            os.close(self._out)
            self._stacks.close()


class FailedAtOnce:
    """Prints a failed test with its error when its result arrives; pytest repeats it at the end."""

    def __init__(self, config: pytest.Config) -> None:
        self._config = config

    @pytest.hookimpl(trylast=True)
    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        """Name the test, the phase that failed and the error, after pytest's own letter for it."""
        reporter = self._config.pluginmanager.get_plugin("terminalreporter")
        if not report.failed or reporter is None:
            return
        # Always a new line: with pytest-xdist the reporter does not know that its line has begun.
        reporter.write_line(f"\nFAILED NOW: {report.nodeid} ({report.when})")
        # Line by line: pytest escapes a text the output cannot encode as a whole, its line breaks too.
        for line in report.longreprtext.split("\n"):
            reporter.write_line(line)
        reporter.flush()


def register(config: pytest.Config, limit: float = STUCK_AFTER_SEC) -> None:
    """Add the plugins this process needs: a pytest-xdist worker prints no results, its main process does."""
    config.pluginmanager.register(StuckTestWatch(limit), "komadirector-stuck-test-watch")
    if not hasattr(config, "workerinput"):
        config.pluginmanager.register(FailedAtOnce(config), "komadirector-failed-at-once")
