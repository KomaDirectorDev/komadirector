"""File system helpers shared by the core's atomic writes and folder moves."""

from __future__ import annotations

import logging
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path

log = logging.getLogger(__name__)

REPLACE_RETRY_SECONDS = 2.0
"""How long `replace_file` and `rename_folder` keep retrying what Windows refuses while a file is open.

Longer waits are for single uses of `rename_folder`. The others keep this one: Save as,
discarding an untitled project on switch/Close, and putting back a folder that cannot be read
hold up every image request meanwhile (`CoreState.pin_gate`), and the new project at launch counts
toward the 30 s the shell gives the core to start."""

NEW_PROJECT_RENAME_SECONDS = 4.0
"""How long New and Create wait for the rename of the new project's folder. Meanwhile the core refuses
edits and a quit at once, so the user can only wait. Whether it has to be longer is decided from the times
`rename_folder` logs."""

PUT_BACK_RENAME_SECONDS = 10.0
"""How long putting the open project's folder back after a refused switch waits. Edits and
a quit are refused meanwhile, as for New, but giving up leaves the open project's folder moved away."""

_RETRY_INTERVAL = 0.05


def replace_file(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
    """`os.replace` that tolerates a target briefly held open by another process on Windows.

    Windows refuses to replace a file while any process has it open without delete sharing (a
    reader in the core or the UI, a virus scanner, the search indexer). That lock lasts milliseconds,
    so the replace is retried for up to `REPLACE_RETRY_SECONDS` before the error is raised. Other
    platforms replace open files freely and never retry.
    """
    deadline = time.monotonic() + REPLACE_RETRY_SECONDS
    while True:
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if sys.platform != "win32" or time.monotonic() >= deadline or not Path(src).exists():
                raise
            time.sleep(_RETRY_INTERVAL)


def retry_refused[T](deadline: float, action: Callable[[], T]) -> T:
    """`action()`, tried again until `deadline` (`time.monotonic`) while the system refuses it.

    As `replace_file` does: on Windows, where another program may have the file open for a moment. A
    missing file is no refusal. For the app-data files that must not be taken as broken or empty when
    they only cannot be read right now.

    Raises:
        OSError: The last refusal, or that the file is missing (`FileNotFoundError`, `NotADirectoryError`).
    """
    while True:
        try:
            return action()
        except (FileNotFoundError, NotADirectoryError):
            raise
        except OSError:
            if sys.platform != "win32" or time.monotonic() >= deadline:
                raise
        time.sleep(_RETRY_INTERVAL)


def rename_folder(src: Path, dst: Path, *, wait: float = REPLACE_RETRY_SECONDS) -> None:
    """Rename a folder to a free name, tolerating a file in it that is briefly open on Windows.

    Windows refuses to rename a folder (`WinError 5`) while any process has a file in it open, also one
    that shares the file for deletion. A refused rename is tried again for up to `wait` seconds,
    then the error is raised. A real permission error looks the same, so it is reported only after that
    time; New, Create and Save as have made their staging folder in the same parent by then, which fails
    at once where the user may not write. Nothing is ever replaced or deleted: a folder that takes the
    name `dst` meanwhile ends the retries. Other platforms never retry.

    Args:
        src: Folder to rename.
        dst: Its new path, in the same drive; must not exist.
        wait: How long to keep trying, in seconds. What else waits meanwhile decides it (see the constants).

    Raises:
        OSError: If the rename still fails; `src` is then where it was.
    """
    started = time.monotonic()
    refused = 0
    while True:
        try:
            src.rename(dst)
        except PermissionError as e:
            refused += 1
            waited = time.monotonic() - started
            if sys.platform != "win32" or dst.exists() or not src.exists():
                raise
            if waited >= wait:
                log.warning(
                    "folder rename still refused after %d tries in %.2f s, limit %.0f s (WinError %s)",
                    refused,
                    waited,
                    wait,
                    getattr(e, "winerror", None),
                )
                raise
            time.sleep(_RETRY_INTERVAL)
        else:
            if refused:
                log.info(
                    "folder renamed after %.2f s, limit %.0f s (%d refused by Windows)",
                    time.monotonic() - started,
                    wait,
                    refused,
                )
            return
