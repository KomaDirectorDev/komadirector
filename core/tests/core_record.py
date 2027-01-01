"""What a core was doing when a request to it took too long.

A time-out alone does not say whether the request was slow or would never have been answered. So the same
request goes on for a while past its limit: `LateWatch` reads the core's threads when the limit is over, and
the request's own answer, late or missing, says the rest. The test fails either way.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path

log = logging.getLogger(__name__)

STACKS_WITHIN = 10.0
"""Seconds the core has to write its stacks."""

LOG_LINES = 40


def read_soon(path: Path, within: float) -> str | None:
    """The file's text once it is there, or None when it is not within `within` seconds.

    Windows can refuse to open a file that was replaced a moment ago: that is tried again too.
    """
    start = time.monotonic()
    while True:
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except (FileNotFoundError, PermissionError) as e:
            if time.monotonic() - start > within:
                if isinstance(e, PermissionError):
                    raise
                return None
        time.sleep(0.1)


def _part(title: str, read: Callable[[], str]) -> str:
    """One part of the record. A part that fails says so: it must not hide the failure it belongs to."""
    try:
        return f"--- {title}\n{read()}"
    except Exception as e:
        log.warning("could not record %s (%s)", title, type(e).__name__)
        return f"--- {title}\ncould not be read: {type(e).__name__}"  # its text can have a path


def _removed(path: Path, within: float) -> bool:
    """Whether the file is gone, tried for `within` seconds: Windows can refuse it for a moment."""
    start = time.monotonic()
    while True:
        try:
            path.unlink(missing_ok=True)
            return True
        except OSError:
            if time.monotonic() - start > within:
                return False
        time.sleep(0.1)


def _stacks(record: Path, who: str, suffix: str, within: float = STACKS_WITHIN) -> str:
    def read() -> str:
        start = time.monotonic()
        written = record / f"stacks{suffix}.txt"
        if not _removed(written, within):  # those of an earlier read must not pass for the present ones
            return "no new stacks: the file of an earlier read could not be removed"
        (record / f"dump{suffix}").touch()
        stacks = read_soon(written, within - (time.monotonic() - start))
        return stacks or (
            f"none within {within:.0f} s: the {who} had not started its watcher thread, had ended, "
            "or was too slow to write them"
        )

    return _part(f"threads of the {who} when the limit was over", read)


def core_stacks(record: Path, within: float = STACKS_WITHIN) -> str:
    """The stacks of the core's threads now (`recorded_core.py` writes them). Never raises."""
    return _stacks(record, "core", "", within)


def agent_stacks(record: Path) -> str:
    """The same for the scripted agent. None: it did not reach its imports, had ended or was too slow."""
    return _stacks(record, "agent", "-agent")


def core_log_tail(logs: Path) -> str:
    """The end of the core's log. Never raises."""

    def read() -> str:
        files = sorted(logs.glob("core-*.log"), key=lambda p: p.stat().st_mtime)
        if not files:
            return "no log file"
        return "\n".join((read_soon(files[-1], 5) or "").splitlines()[-LOG_LINES:])

    return _part("end of the core's log", read)


class LateWatch:
    """Reads the core's threads once a request's limit is over, while the request goes on.

    `limit_over(answered)` waits for the limit and says whether it was reached; it returns False when
    `answered` is set first. `after_stacks` is called once the stacks are read (a test of this record lets
    a held request go on there).
    """

    def __init__(
        self,
        record: Path,
        limit_over: Callable[[threading.Event], bool],
        after_stacks: Callable[[], None] | None = None,
    ) -> None:
        self.stacks = "--- threads of the core\nnot read: the watch did not end"
        self.late = False
        self._answered = threading.Event()

        def watch() -> None:
            if not limit_over(self._answered):
                return
            self.late = True
            self.stacks = core_stacks(record)
            if after_stacks is not None:
                after_stacks()

        self._thread = threading.Thread(target=watch, name="late-watch", daemon=True)
        self._thread.start()

    def answered(self) -> bool:
        """The request ended with an answer or an error: whether that was after the limit."""
        self._answered.set()
        self._thread.join()
        return self.late

    def gave_up(self) -> None:
        """The request had no answer at all: waits until the stacks are read."""
        self._thread.join(timeout=60)
