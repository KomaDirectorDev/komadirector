"""Starts the process of a plugin so that everything it starts ends with it.

A plugin's process may be a launcher that runs the real Python as its child, and a plugin may start programs
of its own. `start` returns a `Popen` with a thread that waits for the end of the process and then ends what
is left of that tree, whatever the process's pipes and requests do meanwhile. `kill` ends all of it at once.

- Windows: a job object of its own. The process starts suspended and runs only once it is in the job, so
  nothing it starts can be missed. The system also ends the tree when the core is gone, crashed or not. One
  gap: a core that crashes before the process is in the job leaves it behind, suspended.
- Linux and macOS: a session of its own, whose process group gets the signal. Such a group has the number of
  its first process. That number is not given to anybody else while this process has not been collected, so
  the signal is only sent before that. When the core crashes, the plugin's own process ends as its input
  closes; programs it started may stay.

One rule says who ends the tree: whoever notices the end of the process, once. That is the thread. When the
system refuses the thread or its wait, it is the next `poll` or `wait` on Windows, where the job outlives the
process; elsewhere the process is collected by then and nothing is signalled. When there is no job object, the
process starts and stops like a plain `Popen`. Each of these gives a warning.

A program that leaves the job (`CREATE_BREAKAWAY_FROM_JOB`) or the session (`setsid`, or a process group of
its own) on purpose is not followed.
"""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

log = logging.getLogger(__name__)

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _CREATE_SUSPENDED = 0x0000_0004
    _LIMIT_BREAKAWAY_OK = 0x0000_0800
    _LIMIT_KILL_ON_JOB_CLOSE = 0x0000_2000
    _EXTENDED_LIMIT_INFORMATION = 9
    _SNAP_THREADS = 0x0000_0004
    _THREAD_SUSPEND_RESUME = 0x0002
    _INVALID_HANDLE = ctypes.c_void_p(-1).value

    class _BasicLimits(ctypes.Structure):
        _fields_ = (
            ("process_time", ctypes.c_int64),
            ("job_time", ctypes.c_int64),
            ("flags", wintypes.DWORD),
            ("min_working_set", ctypes.c_size_t),
            ("max_working_set", ctypes.c_size_t),
            ("active_processes", wintypes.DWORD),
            ("affinity", ctypes.c_size_t),
            ("priority", wintypes.DWORD),
            ("scheduling", wintypes.DWORD),
        )

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = (
            ("basic", _BasicLimits),
            ("io", ctypes.c_uint64 * 6),
            ("memory", ctypes.c_size_t * 4),
        )

    class _ThreadEntry(ctypes.Structure):
        _fields_ = (
            ("size", wintypes.DWORD),
            ("usage", wintypes.DWORD),
            ("thread", wintypes.DWORD),
            ("process", wintypes.DWORD),
            ("base_priority", wintypes.LONG),
            ("delta_priority", wintypes.LONG),
            ("flags", wintypes.DWORD),
        )

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _kernel32.Thread32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ThreadEntry)]
    _kernel32.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ThreadEntry)]
    _kernel32.OpenThread.restype = wintypes.HANDLE
    _kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.ResumeThread.restype = wintypes.DWORD
    _kernel32.ResumeThread.argtypes = [wintypes.HANDLE]

    def _failure() -> OSError:
        return ctypes.WinError(ctypes.get_last_error())

    def _create() -> int:
        """A new job object: its handle, which no child inherits. Closing it ends the job's processes."""
        job = _kernel32.CreateJobObjectW(None, None)
        if not job:
            raise _failure()
        limits = _ExtendedLimits()
        # Breakaway only for a program that is started with the flag for it: without this limit such a start
        # would fail in the plugin. Everything else stays in the job, also below a launcher's own job.
        limits.basic.flags = _LIMIT_KILL_ON_JOB_CLOSE | _LIMIT_BREAKAWAY_OK
        if not _kernel32.SetInformationJobObject(
            job, _EXTENDED_LIMIT_INFORMATION, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            error = _failure()
            _kernel32.CloseHandle(job)
            raise error
        return int(job)

    def _assign(job: int, process: int) -> None:
        if not _kernel32.AssignProcessToJobObject(job, process):
            raise _failure()

    def _resume(pid: int) -> None:
        """Let a process that was started suspended run. `Popen` keeps no handle of its thread, so the thread
        is looked up in a list of all threads and opened by its number."""
        snapshot = _kernel32.CreateToolhelp32Snapshot(_SNAP_THREADS, 0)
        if snapshot == _INVALID_HANDLE:
            raise _failure()
        resumed = False
        try:
            entry = _ThreadEntry(size=ctypes.sizeof(_ThreadEntry))
            more = _kernel32.Thread32First(snapshot, ctypes.byref(entry))
            while more:
                if entry.process == pid:
                    thread = _kernel32.OpenThread(_THREAD_SUSPEND_RESUME, False, entry.thread)
                    if not thread:
                        raise _failure()
                    try:
                        # The count before the call: 1 for the thread that now runs, 0 if it ran before.
                        resumed = _kernel32.ResumeThread(thread) == 1 or resumed
                    finally:
                        _kernel32.CloseHandle(thread)
                more = _kernel32.Thread32Next(snapshot, ctypes.byref(entry))
        finally:
            _kernel32.CloseHandle(snapshot)
        if not resumed:
            raise OSError("the process has no suspended thread")


class PluginProcess(subprocess.Popen[bytes]):
    """A plugin's process that takes what it started with it when it ends. Made by `start`.

    While it is watched (`watch`), one thread alone collects the process, after it has ended the tree; `poll`
    and `wait` report the end only once that is done. Otherwise they collect it themselves, and then end the
    tree.

    Args:
        command: The program and its arguments.
        cwd: The folder it runs in.
        env: Its environment; None for the core's own.
        name: The plugin's id, for the log.
        job: Windows: the handle of its job object, which it owns from now on, or None for none.
        suspended: Windows: start it suspended.
    """

    def __init__(
        self,
        command: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str] | None,
        name: str,
        job: int | None = None,
        suspended: bool = False,
    ) -> None:
        self._name = name
        self._job = job
        self._job_ended = False
        self._tree_lock = threading.RLock()  # the end of the tree, and collecting the process after it
        self._unwatched = threading.Event()  # set while no thread waits
        self._unwatched.set()
        flags = 0
        if sys.platform == "win32":
            flags = subprocess.CREATE_NO_WINDOW | (_CREATE_SUSPENDED if suspended else 0)
        super().__init__(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=env,
            creationflags=flags,  # no console window on Windows
            start_new_session=sys.platform != "win32",
        )

    def watch(self) -> None:
        """Start the thread that ends the tree with the process. It never keeps the core from quitting.

        Raises:
            RuntimeError: If no thread can be started; `poll` and `wait` then notice the end.
        """
        self._unwatched.clear()
        try:
            threading.Thread(target=self._watch, name=f"plugin-process-{self.pid}", daemon=True).start()
        except RuntimeError:
            self._unwatched.set()
            raise

    def _watch(self) -> None:
        error: Exception | None = None
        try:
            self._await_end()
        except Exception as e:
            error = e
        with self._tree_lock:
            try:
                if error is None:
                    self._end_tree()
                code = super().poll()
                if code is not None:
                    self._end_tree()  # after a failed wait
            finally:
                self._unwatched.set()
        if error is None:
            log.info("plugin process ended: %s (pid %s, exit code %s)", self._name, self.pid, code)
        else:
            _warn(self._name, error)

    def _await_end(self) -> None:
        """Wait until the process has ended; on Linux and macOS without collecting it."""
        if sys.platform == "win32":
            super().wait()
        else:
            _wait_uncollected(self.pid)

    def _end_tree(self) -> bool:
        """End every process of the tree; False when there is no way to. Call with `_tree_lock` held.

        On Windows this closes the job's handle, once; later calls do nothing. On Linux and macOS it signals
        only for a watched process that is not collected: its number, which is the group's, belongs to nobody
        else then.
        """
        if sys.platform == "win32":
            if self._job is None:
                return False
            if not self._job_ended:
                self._job_ended = True
                _kernel32.TerminateJobObject(self._job, 1)
                _kernel32.CloseHandle(self._job)
            return True
        if self._unwatched.is_set() or self.returncode is not None:
            return False
        # Nobody left to signal; macOS answers PermissionError for a group of ended processes.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self.pid, signal.SIGKILL)
        return True

    def poll(self) -> int | None:
        """The exit code, or None while it runs. Once it has ended, so has what it started."""
        if not self._unwatched.is_set():
            return None
        code = super().poll()
        if code is not None:
            with self._tree_lock:
                self._end_tree()
        return code

    def wait(self, timeout: float | None = None) -> int:
        """Wait for the end of the process and of what it started."""
        started = time.monotonic()
        if not self._unwatched.wait(timeout):
            raise subprocess.TimeoutExpired(self.args, timeout or 0.0)
        code = super().wait(None if timeout is None else max(0.0, timeout - (time.monotonic() - started)))
        with self._tree_lock:
            self._end_tree()
        return code

    def kill(self) -> None:
        """End the process and everything it started, now."""
        with self._tree_lock:
            if self.returncode is None and not self._end_tree():
                super().kill()


if sys.platform != "win32":

    def _wait_uncollected(pid: int) -> None:
        """Wait until a child has ended, without collecting it: its number stays taken."""
        if sys.platform == "darwin":  # Python 3.12 has no `os.waitid` there
            import select

            exit_of = select.kevent(pid, select.KQ_FILTER_PROC, select.KQ_EV_ADD, select.KQ_NOTE_EXIT)
            with contextlib.closing(select.kqueue()) as events:
                answer = events.control([exit_of], 1, None)[0]
            # A process that has ended already cannot be watched (ESRCH).
            if answer.flags & select.KQ_EV_ERROR and answer.data != errno.ESRCH:
                raise OSError(answer.data, os.strerror(answer.data))
        else:
            os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)


def start(command: Sequence[str], *, cwd: Path, env: Mapping[str, str] | None, name: str) -> PluginProcess:
    """Start a plugin's process, with pipes for its input and output, in a tree of its own.

    When the system refuses a tree or the thread that watches it, it starts all the same, with a warning:
    programs it starts may outlive it.

    Args:
        command: The program and its arguments.
        cwd: The folder it runs in.
        env: Its environment; None for the core's own.
        name: The plugin's id, for the log.

    Returns:
        The running process.

    Raises:
        OSError: If the program cannot be started.
    """
    if sys.platform == "win32":
        try:
            job = _create()
        except OSError as e:
            _warn(name, e)
            return PluginProcess(command, cwd=cwd, env=env, name=name)
        try:
            proc = PluginProcess(command, cwd=cwd, env=env, name=name, job=job, suspended=True)
        except BaseException:
            _kernel32.CloseHandle(job)
            raise
        try:
            _assign(job, int(proc._handle))  # type: ignore[attr-defined]
            _watch(proc, name)
            _resume(proc.pid)
            return proc
        except BaseException as e:
            # It has not run yet: end it, and start it again without a job.
            subprocess.Popen.kill(proc)
            with proc:  # waits for it and closes its pipes
                pass
            with proc._tree_lock:
                proc._end_tree()  # closes the job
            if not isinstance(e, OSError):
                raise
            _warn(name, e)
            return PluginProcess(command, cwd=cwd, env=env, name=name)
    proc = PluginProcess(command, cwd=cwd, env=env, name=name)
    _watch(proc, name)
    return proc


def _watch(proc: PluginProcess, name: str) -> None:
    try:
        proc.watch()
    except RuntimeError as e:
        _warn(name, e)


def _warn(name: str, error: Exception) -> None:
    log.warning(
        "plugin %s: its process tree cannot be watched (%s, code %s): programs it starts may outlive it",
        name,
        type(error).__name__,
        getattr(error, "winerror", None) or getattr(error, "errno", None),
    )
