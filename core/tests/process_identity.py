"""A process named so that a test never ends somebody else's: by its number and the time it started.

The system gives the number of a process that has ended to a new one, whenever it likes. A test that ends a
process only by a number it wrote down may so end a program of the person at the computer.

Only the standard library: a plugin in its own process loads this module too.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    _kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _ACCESS = 0x0010_0000 | 0x1000 | 0x0001  # synchronize, query, terminate

    @contextlib.contextmanager
    def _opened(pid: int) -> Iterator[tuple[int, str] | None]:
        """The running process with this number: a handle, which keeps the number taken, and its start."""
        handle = _kernel32.OpenProcess(_ACCESS, False, pid)
        if not handle:
            yield None
            return
        try:
            times = [wintypes.FILETIME() for _ in range(4)]
            read = _kernel32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times))
            runs = _kernel32.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT
            start = times[0].dwHighDateTime << 32 | times[0].dwLowDateTime
            yield (handle, str(start)) if read and runs else None
        finally:
            _kernel32.CloseHandle(handle)


def _start_of(pid: int) -> str | None:
    """When the running process with this number started, in the system's own words; None without one."""
    if sys.platform == "win32":
        with _opened(pid) as found:
            return found[1] if found else None
    if sys.platform == "linux":
        try:
            fields = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
        except OSError:
            return None
        return None if fields[0] == "Z" else fields[19]  # ended but not collected; else its start in ticks
    asked = subprocess.run(["ps", "-o", "stat=,lstart=", "-p", str(pid)], capture_output=True, text=True)
    state, _, start = asked.stdout.strip().partition(" ")
    return start.strip() if state and not state.startswith("Z") else None


class Known(NamedTuple):
    """One process."""

    pid: int
    start: str

    def alive(self) -> bool:
        """Whether it still runs. A later process with its number does not count."""
        return _start_of(self.pid) == self.start

    def end(self) -> None:
        """End it by force if it still runs, and nothing else.

        On Windows and Linux the number cannot change hands between the look and the end. Elsewhere there is
        only the moment between the two.
        """
        if sys.platform == "win32":
            with _opened(self.pid) as found:
                if found and found[1] == self.start:
                    _kernel32.TerminateProcess(found[0], 1)
            return
        with contextlib.suppress(ProcessLookupError):
            if sys.platform == "linux":
                held = os.pidfd_open(self.pid)
                try:
                    if self.alive():
                        signal.pidfd_send_signal(held, signal.SIGKILL)
                finally:
                    os.close(held)
            elif self.alive():
                os.kill(self.pid, signal.SIGKILL)


def note(path: Path, pid: int) -> None:
    """Write down a process that runs now. The caller is its parent, or the process itself."""
    part = path.with_suffix(".part")
    part.write_text(f"{pid} {_start_of(pid)}")
    os.replace(part, path)


def noted(path: Path) -> Known:
    """The process that `note` wrote down."""
    pid, _, start = path.read_text().partition(" ")
    return Known(int(pid), start)
