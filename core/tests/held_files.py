"""App-data files that cannot be read right now, really held (Windows) or by a stand-in."""

from __future__ import annotations

import contextlib
import ctypes
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest


def content(path: Path) -> bytes:
    """The file's bytes, also while `Refusal` refuses the core's reads."""
    with open(path, "rb") as f:
        return f.read()


class Refusal:
    """A stand-in for a system that refuses to open the file `name` for reading, until `free`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
        self.on = True
        self.tries = 0
        self.on_try: Callable[[], None] = lambda: None
        real = Path.open

        def refusing(path: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
            if self.on and path.name == name and "r" in mode:
                self.tries += 1
                self.on_try()
                raise PermissionError(13, "Permission denied", str(path))
            return real(path, mode, *args, **kwargs)

        monkeypatch.setattr(Path, "open", refusing)

    def free(self) -> None:
        self.on = False


class Clock:
    """`time.monotonic` and `time.sleep` of the test: sleeping only moves the clock.

    Only the thread that created the clock and threads started from those threads use the fake
    clock; any pre-existing thread (such as a daemon thread left by another test) keeps the real
    `time.monotonic` and `time.sleep` so it cannot spin or advance `self.now`.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = 0.0
        self._lock = threading.Lock()
        self._owned: set[int] = {threading.get_ident()}
        self._real_monotonic = time.monotonic
        self._real_sleep = time.sleep
        real_start = threading.Thread.start

        def start(thread: threading.Thread) -> None:
            with self._lock:
                owned = threading.get_ident() in self._owned
            if owned:
                orig_run = thread.run

                def tracked_run() -> None:
                    ident = threading.get_ident()
                    with self._lock:
                        self._owned.add(ident)
                    try:
                        orig_run()
                    finally:
                        with self._lock:
                            self._owned.discard(ident)

                thread.run = tracked_run  # type: ignore[method-assign]
            real_start(thread)

        monkeypatch.setattr(threading.Thread, "start", start)
        monkeypatch.setattr(time, "monotonic", self.monotonic)
        monkeypatch.setattr(time, "sleep", self.sleep)

    def monotonic(self) -> float:
        """Return the fake clock for this test's threads and the real clock for other threads."""
        with self._lock:
            if threading.get_ident() in self._owned:
                return self.now
        return self._real_monotonic()

    def sleep(self, seconds: float) -> None:
        """Advance the fake clock for this test's threads; sleep for real on other threads."""
        with self._lock:
            if threading.get_ident() in self._owned:
                self.now += seconds
                return
        self._real_sleep(seconds)


@contextlib.contextmanager
def held(path: Path) -> Iterator[Callable[[], None]]:
    """Open `path` without sharing it, as another program on Windows may; needs no special rights.
    Yields what lets it go."""
    if sys.platform != "win32":
        raise OSError("files are only held on Windows")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel32.CreateFileW(str(path), 0x80000000, 0, None, 3, 0, None)  # GENERIC_READ, OPEN_EXISTING
    assert handle != ctypes.c_void_p(-1).value, ctypes.get_last_error()
    gone = threading.Event()

    def let_go() -> None:
        if not gone.is_set():
            gone.set()
            kernel32.CloseHandle(handle)

    try:
        yield let_go
    finally:
        let_go()


windows_only = pytest.mark.skipif(sys.platform != "win32", reason="files are only held on Windows")
