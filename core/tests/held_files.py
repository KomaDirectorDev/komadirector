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
    """`time.monotonic` and `time.sleep` of the test: sleeping only moves the clock."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = 0.0
        monkeypatch.setattr(time, "monotonic", lambda: self.now)
        monkeypatch.setattr(time, "sleep", self.sleep)

    def sleep(self, seconds: float) -> None:
        self.now += seconds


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
