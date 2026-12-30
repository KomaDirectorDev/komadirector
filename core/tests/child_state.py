"""What a child process was doing when it did not start or end in time.

`child_state` describes it, `stop_child` ends one and describes it when it stays. The words are those of
`app-state.ps1`, which does the same for a frozen app. Nothing is installed: Windows itself lists its
processes and their threads. Everything here has a time limit, and a part that cannot be read says so
instead of raising.

Of other processes only the child's own children are named. No command line, environment or path is printed.
"""

from __future__ import annotations

import contextlib
import ctypes
import re
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from core_record import core_stacks
from direct_python import PYTHON

END_WITHIN = 10.0
"""Seconds a child has to end after it was told to."""

LATER = 3.0
"""Seconds a child that did not end is watched after that, only to say whether it ended late or not at all."""

STATE_LIMIT = 3.0
"""Seconds describing a child may take."""

STACKS_WITHIN = 2.0

THREAD_STATES = (
    "initialized",
    "ready",
    "running",
    "standby",
    "terminated",
    "waiting",
    "transition",
    "deferred ready",
    "gate wait",
    "waiting for process in swap",
)
# KWAIT_REASON; those from 7 on are the same again, for another kind of wait
WAIT_REASONS = """
Executive FreePage PageIn PoolAllocation DelayExecution Suspended UserRequest WrExecutive WrFreePage
WrPageIn WrPoolAllocation WrDelayExecution WrSuspended WrUserRequest WrEventPair WrQueue WrLpcReceive
WrLpcReply WrVirtualMemory WrPageOut WrRendezvous WrKeyedEvent WrTerminated WrProcessInSwap WrCpuRateControl
WrCalloutStack WrKernel WrResource WrPushLock WrMutex WrQuantumEnd WrDispatchInt WrPreempted
WrYieldExecution WrFastMutex WrGuardedMutex WrRundown WrAlertByThreadId WrDeferredPreempt
""".split()  # noqa: SIM905


class _UnicodeString(ctypes.Structure):
    _fields_ = (("length", ctypes.c_ushort), ("maximum", ctypes.c_ushort), ("buffer", ctypes.c_void_p))


class _ProcessInfo(ctypes.Structure):
    """SYSTEM_PROCESS_INFORMATION; its threads follow it."""

    _fields_ = (
        ("next", ctypes.c_uint32),
        ("thread_count", ctypes.c_uint32),
        ("_a", ctypes.c_uint32 * 6),
        ("created", ctypes.c_int64),
        ("user", ctypes.c_int64),
        ("kernel", ctypes.c_int64),
        ("name", _UnicodeString),
        ("priority", ctypes.c_int32),
        ("pid", ctypes.c_size_t),
        ("parent", ctypes.c_size_t),
        ("_b", ctypes.c_uint32 * 2),
        ("_c", ctypes.c_size_t * 3),
        ("page_faults", ctypes.c_uint32),
        ("_d", ctypes.c_size_t * 9),
        ("_e", ctypes.c_int64 * 6),
    )


class _ThreadInfo(ctypes.Structure):
    """SYSTEM_THREAD_INFORMATION."""

    _fields_ = (
        ("times", ctypes.c_int64 * 3),
        ("wait_time", ctypes.c_uint32),
        ("start", ctypes.c_void_p),
        ("ids", ctypes.c_size_t * 2),
        ("priorities", ctypes.c_int32 * 2),
        ("switches", ctypes.c_uint32),
        ("state", ctypes.c_uint32),
        ("reason", ctypes.c_uint32),
    )


class _Memory(ctypes.Structure):
    """MEMORYSTATUSEX."""

    _fields_ = (
        ("size", ctypes.c_uint32),
        ("load", ctypes.c_uint32),
        ("total", ctypes.c_uint64),
        ("free", ctypes.c_uint64),
        ("_a", ctypes.c_uint64 * 5),
    )


@dataclass
class Process:
    """One process of the PC at one moment."""

    pid: int
    parent: int
    name: str
    created: float
    cpu: float
    threads: list[str]

    def age(self) -> str:
        """How long ago it was started."""
        return f"{time.time() - self.created:.1f} s old"


def _word(words: tuple[str, ...] | list[str], number: int) -> str:
    return words[number] if number < len(words) else str(number)


def processes() -> dict[int, Process]:
    """Every process of the PC by its ID, in one call to Windows."""
    if sys.platform != "win32":
        raise OSError("read on Windows only")
    query = ctypes.WinDLL("ntdll").NtQuerySystemInformation
    query.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)]
    query.restype = ctypes.c_int32
    size, needed = 1 << 20, ctypes.c_uint32()
    while True:
        buffer = ctypes.create_string_buffer(size)
        status = query(5, buffer, size, ctypes.byref(needed))  # SystemProcessInformation
        if status & 0xFFFFFFFF != 0xC0000004:  # STATUS_INFO_LENGTH_MISMATCH
            break
        size = max(size, needed.value) + (1 << 18)  # more can start meanwhile
    if status < 0:
        raise OSError(f"Windows refused: 0x{status & 0xFFFFFFFF:08x}")
    found: dict[int, Process] = {}
    at = 0
    while True:
        info = _ProcessInfo.from_buffer(buffer, at)
        threads = (_ThreadInfo * info.thread_count).from_buffer(buffer, at + ctypes.sizeof(_ProcessInfo))
        found[info.pid] = Process(
            pid=info.pid,
            parent=info.parent,
            name=ctypes.wstring_at(info.name.buffer, info.name.length // 2) if info.name.buffer else "",
            created=info.created / 1e7 - 11_644_473_600,  # from 1601 to 1970
            cpu=(info.user + info.kernel) / 1e7,
            threads=[
                "waiting (" + _word(WAIT_REASONS, t.reason) + ")"
                if t.state == 5
                else _word(THREAD_STATES, t.state)
                for t in threads
            ],
        )
        if not info.next:
            return found
        at += info.next


def _children(all_: dict[int, Process], parent: Process) -> list[Process]:
    # A reused parent ID may point at an older, unrelated process: a child is never older than its parent.
    return [
        p
        for p in all_.values()
        if p.parent == parent.pid and p.pid != p.parent and p.created >= parent.created
    ]


def _tree(all_: dict[int, Process], parent: Process, depth: int = 1) -> list[str]:
    lines = []
    for child in _children(all_, parent):
        lines.append(f"{'  ' * depth}child {child.pid} {child.name}, {child.age()}")
        lines += _tree(all_, child, depth + 1)
    return lines


def _threads(process: Process) -> str:
    counted = Counter(process.threads).most_common()
    return f"{len(process.threads)} threads: " + (
        ", ".join(f"{n} {what}" for what, n in counted) or "none left"
    )


def _main_line(process: Process) -> str:
    return f"{process.pid} {process.name}, {process.age()}, cpu {process.cpu:.2f} s, {_threads(process)}"


def _pc(all_: dict[int, Process]) -> str:
    if sys.platform != "win32":
        raise OSError("read on Windows only")
    memory = _Memory(size=ctypes.sizeof(_Memory))
    ok = ctypes.WinDLL("kernel32").GlobalMemoryStatusEx(ctypes.byref(memory))
    return f"the PC: {memory.free >> 20 if ok else '?'} MB of memory free, {len(all_)} processes"


def _alive(proc: subprocess.Popen[Any]) -> str:
    if sys.platform == "win32":
        import _winapi

        code = _winapi.GetExitCodeProcess(int(proc._handle))  # type: ignore[attr-defined]
        if code != 259:  # STILL_ACTIVE
            return f"alive, though Windows has its exit code {code}: its end has begun"
    return "alive, no exit code yet"


def _describe(proc: subprocess.Popen[Any], record: Path | None, say: Callable[[str], None]) -> None:
    code = proc.poll()
    say(f"process {proc.pid}: " + (_alive(proc) if code is None else f"ended, exit code {code}"))
    try:
        all_ = processes()
        own = all_.get(proc.pid) if code is None else None
        if own is not None:
            say(_main_line(own))
            # The `python.exe` of a virtual environment only starts the real Python: that one is what matters.
            if sys.executable != PYTHON and isinstance(proc.args, list) and proc.args[0] == sys.executable:
                real = [p for p in _children(all_, own) if p.name == own.name]
                say(
                    f"the Python it started: {_main_line(real[0])}"
                    if real
                    else "no Python started by it is there (not started yet, or already ended)"
                )
            for line in _tree(all_, own):
                say(line)
        elif code is None:
            say("Windows does not list it any more")
        say(_pc(all_))
    except Exception as e:
        say(f"processes not read: {type(e).__name__}")
    if record is not None and code is None:
        stacks = core_stacks(record, STACKS_WITHIN)
        say(re.sub(r'File "[^"\n]*[\\/]', 'File "', stacks))  # the names of the files, not their folders


def child_state(proc: subprocess.Popen[Any], record: Path | None = None) -> str:
    """Describe a child now: alive or its exit code, age, CPU time, threads, children, and the PC.

    Never raises and takes at most `STATE_LIMIT`; what was read until then is returned.

    Args:
        proc: The child as the test started it.
        record: The folder a `recorded_core.py` watches; with it, the stacks of its threads too.
    """
    lines: list[str] = []

    def describe() -> None:
        try:
            _describe(proc, record, lines.append)
        except Exception as e:
            lines.append(f"not read: {type(e).__name__}")

    try:
        reader = threading.Thread(target=describe, name="child-state", daemon=True)
        reader.start()
        reader.join(STATE_LIMIT)
        late = [f"(stopped after {STATE_LIMIT:g} s)"] if reader.is_alive() else []
        return "\n".join(["--- state of the child process", *lines, *late])
    except Exception as e:
        return f"--- state of the child process\nnot read: {type(e).__name__}"


def _ended_later(proc: subprocess.Popen[Any], asked: float) -> str:
    """Whether a child that did not end in time does so within `LATER`: a slow end, or none."""
    try:
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=LATER)
            took = time.monotonic() - asked
            return f"it ended late, {took:.1f} s after it was told to (exit code {proc.returncode})"
        return f"still there {time.monotonic() - asked:.1f} s after it was told to end\n{child_state(proc)}"
    except Exception as e:
        return f"not known whether it ended later: {type(e).__name__}"


def stop_child(
    proc: subprocess.Popen[Any],
    what: str = "the core",
    *,
    end: Callable[[], None] | None = None,
    record: Path | None = None,
) -> None:
    """End a child in a test's `finally` and wait `END_WITHIN` for it; when it stays, fail with its state.

    An error the test already failed with stays the one that is reported, with the state as a note. So inside
    `pytest.raises` a child that stays is only a note on the expected error, and the test passes. An error
    raised by ending the child itself is the one reported, with the first one as its context.

    Args:
        proc: The child.
        what: Its name in the message.
        end: How to end it; `proc.terminate` when left out.
        record: As for `child_state`.

    Raises:
        AssertionError: The child did not end in time.
    """
    __tracebackhide__ = True  # pytest would print `proc` with its command line
    first = sys.exception()
    (end or proc.terminate)()
    asked = time.monotonic()
    try:
        proc.wait(timeout=END_WITHIN)
        return
    except subprocess.TimeoutExpired:
        report = (
            f"{what} did not end within {END_WITHIN:g} s after it was told to\n{child_state(proc, record)}"
        )
    report += f"\n{_ended_later(proc, asked)}"
    failed = isinstance(first, Exception | pytest.fail.Exception) and not isinstance(
        first, pytest.xfail.Exception
    )
    if first is not None and failed:
        first.add_note(report)
        raise first
    raise AssertionError(report)
