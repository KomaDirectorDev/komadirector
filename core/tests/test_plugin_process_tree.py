"""What a process plugin started ends with it, and nothing else does (`plugins/process_tree.py`)."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from direct_python import PYTHON

from komadirector import plugins as pl
from komadirector.jobs import JobQueue, JobState
from komadirector.plugins import process_tree
from komadirector.plugins.runners import ProcessPlugin, load_manifest

PLUGIN = """
import os, subprocess, sys, threading, time
from pathlib import Path
from pydantic import BaseModel
from komadirector.plugins import Cancelled, Health, Result, Role

HERE = Path(__file__).parent
NUL = subprocess.DEVNULL
# Breakaway from the job, and no share in the plugin's console, which ends with the plugin.
LEAVE = {"creationflags": 0x09000000} if sys.platform == "win32" else {"start_new_session": True}

def note(name, pid):
    part = HERE / (name + ".part")
    part.write_text(str(pid))
    os.replace(part, HERE / (name + ".pid"))

def helper(name="helper", **how):
    how = {"stdin": NUL, "stdout": NUL, "stderr": NUL, **how}
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], **how)
    note(name, child.pid)
    return child

class Settings(BaseModel):
    do: str = ""

class Plugin:
    id = "preprocess.fake-tree"
    version = "1.0"
    role = Role.PREPROCESS
    capabilities = frozenset()
    settings_schema = Settings
    uses_seed = False
    network = False

    def health(self):
        return Health.ok("ready")

    def run(self, job, settings, progress):
        note("host", os.getpid())
        if settings.do == "stay":  # a thread that is no daemon: the process does not end by itself
            helper()
            threading.Thread(target=time.sleep, args=(120,), daemon=False).start()
        elif settings.do == "leave":
            helper(**LEAVE)
        elif settings.do == "crash":  # the helper holds the plugin's own output open where it inherits it
            helper(stdout=None, stderr=None)
            os._exit(3)
        elif settings.do == "native":  # the loop of a plugin that runs a program and ends it on cancel
            child = helper()
            try:
                while child.poll() is None:
                    if progress.cancelled:
                        raise Cancelled()
                    progress.report(0, "running")
                    time.sleep(0.1)
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait()
        return Result.success([])

PLUGINS = [Plugin]
"""

LAUNCHER = """
import subprocess, sys
sys.exit(subprocess.call([sys.executable, *sys.argv[1:]]))
"""
"""A launcher that starts the real Python as a child and does not end it when it is ended itself."""


def alive(pid: int) -> bool:
    """Whether the process runs; one that has ended but was not collected yet does not."""
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.OpenProcess.restype = ctypes.c_void_p
        handle = ctypes.c_void_p(kernel32.OpenProcess(0x0010_0000, False, pid))  # SYNCHRONIZE
        if not handle:
            return False
        try:
            return bool(kernel32.WaitForSingleObject(handle, 0) == 0x102)  # WAIT_TIMEOUT
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    with contextlib.suppress(OSError):
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
    return True


def gone(pid: int, within: float = 5.0) -> bool:
    """Whether the process ends in time: the system may take a moment after the plugin's own end."""
    deadline = time.monotonic() + within
    while alive(pid):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.02)
    return True


class World:
    """One plugin in its own folder, with the ids its processes wrote down."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        (folder / "tree.py").write_text(PLUGIN, encoding="utf-8")
        self.plugins: list[ProcessPlugin] = []

    def plugin(self, **manifest: object) -> ProcessPlugin:
        path = self.folder / "tree.plugin.json"
        path.write_text(
            json.dumps(
                {"id": "preprocess.fake-tree", "runner": "process", "target": "tree.py:Plugin", **manifest}
            ),
            encoding="utf-8",
        )
        plugin = load_manifest(path)
        assert isinstance(plugin, ProcessPlugin)
        self.plugins.append(plugin)
        return plugin

    def job(self, plugin: ProcessPlugin, do: str) -> tuple[JobQueue, str]:
        registry = pl.PluginRegistry()
        registry.load_builtin([lambda: [plugin]])
        queue = JobQueue(registry, limits={"cpu": 1})
        image = self.folder / "input.bin"
        image.write_bytes(b"abc")
        info = queue.submit(
            plugin.id,
            pl.PreprocessInput(image=image),
            output_root=self.folder / "runs",
            settings={"do": do},
            seed=1,
        )
        return queue, info.id

    def pid(self, name: str) -> int:
        path = self.folder / f"{name}.pid"
        deadline = time.monotonic() + 30
        while not path.exists():
            assert time.monotonic() < deadline, f"no {name} process was started"
            time.sleep(0.01)
        return int(path.read_text())


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    """Ends every process the plugins of a test wrote down, also after a failure."""
    made = World(tmp_path)
    try:
        yield made
    finally:
        try:
            for plugin in made.plugins:
                plugin.close()
        finally:
            for path in tmp_path.glob("*.pid"):
                pid = int(path.read_text())
                if alive(pid):
                    with contextlib.suppress(OSError):
                        os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))  # Windows has only one


def test_a_forced_stop_ends_the_helper_too(world: World) -> None:
    """A plugin that does not end when told to is ended with what it started."""
    plugin = world.plugin()
    queue, job = world.job(plugin, "stay")
    assert queue.wait(job, 60).state is JobState.SUCCEEDED
    helper, host = world.pid("helper"), world.pid("host")
    assert alive(helper) and alive(host)
    started = time.monotonic()
    plugin.close()
    assert time.monotonic() - started >= 4.5  # its own way to end keeps its time
    assert gone(host) and gone(helper)


def test_an_unload_during_a_run_ends_the_program_of_the_run(world: World) -> None:
    """The host ends by itself before the run's cleanup gets its turn: the program must not stay."""
    plugin = world.plugin()
    queue, job = world.job(plugin, "native")
    helper = world.pid("helper")
    assert alive(helper)
    plugin.close()
    assert gone(helper)
    assert queue.wait(job, 60).state is JobState.FAILED


def test_a_crash_ends_the_helper_and_fails_the_run(world: World) -> None:
    """Also when the helper holds the plugin's output open, which hides the crash from the reader."""
    plugin = world.plugin()
    queue, job = world.job(plugin, "crash")
    info = queue.wait(job, 60)
    assert info.state is JobState.FAILED and "exit code 3" in (info.error or "")
    assert gone(world.pid("helper"))


def test_a_launcher_that_leaves_its_child_behind(world: World) -> None:
    """The real Python ends with the plugin when its launcher would leave it (not every launcher ends it)."""
    (world.folder / "launcher.py").write_text(LAUNCHER, encoding="utf-8")
    plugin = world.plugin()
    real = plugin._command
    launched = [PYTHON, str(world.folder / "launcher.py")]
    plugin.close()
    plugin._command = lambda: [*launched, *real()[1:]]  # type: ignore[method-assign]
    queue, job = world.job(plugin, "stay")
    assert queue.wait(job, 60).state is JobState.SUCCEEDED
    proc, host = plugin._proc, world.pid("host")
    assert proc is not None and proc.pid != host and alive(host)
    plugin.close()
    assert gone(host) and gone(world.pid("helper"))


def test_other_processes_stay(world: World) -> None:
    """One the test started, one of another plugin, and one that left the plugin's tree on purpose."""
    nul = subprocess.DEVNULL
    other = subprocess.Popen(
        [PYTHON, "-c", "import time; time.sleep(120)"], stdin=nul, stdout=nul, stderr=nul
    )
    try:
        plugin, second = world.plugin(), world.plugin()
        queue, job = world.job(plugin, "leave")
        assert queue.wait(job, 60).state is JobState.SUCCEEDED
        assert second.loaded
        plugin.close()
        time.sleep(0.5)
        assert other.poll() is None
        assert second.loaded and second.health().status is pl.HealthStatus.OK
        assert alive(world.pid("helper"))
    finally:
        other.kill()
        other.wait()


def test_a_normal_stop_takes_no_longer(world: World) -> None:
    """With nothing left behind, a stop only waits for the plugin's own end."""
    plugin = world.plugin()
    started = time.monotonic()
    plugin.close()
    assert time.monotonic() - started < 4.5  # far below the time after which it is ended by force
    assert not plugin.loaded


def test_the_exit_code_is_the_plugins_own(tmp_path: Path) -> None:
    """Ending the tree does not change how the process ended, whoever asks first."""
    for ask in (lambda p: p.wait(30), _poll_until_ended):
        proc = process_tree.start([PYTHON, "-c", "raise SystemExit(7)"], cwd=tmp_path, env=None, name="x")
        with proc:
            assert ask(proc) == 7
            assert proc.poll() == proc.wait() == 7
            proc.kill()  # after the end: nothing happens
            assert proc.returncode == 7


def _poll_until_ended(proc: subprocess.Popen[bytes]) -> int | None:
    deadline = time.monotonic() + 30
    while (code := proc.poll()) is None and time.monotonic() < deadline:
        time.sleep(0.01)
    return code


def test_wait_keeps_its_limit(tmp_path: Path) -> None:
    """A process that still runs raises after the time given, and several threads see the same end."""
    with process_tree.start(
        [PYTHON, "-c", "import time; time.sleep(120)"], cwd=tmp_path, env=None, name="x"
    ) as proc:
        try:
            with pytest.raises(subprocess.TimeoutExpired):
                proc.wait(0.05)
            codes: list[int] = []
            waiting = [threading.Thread(target=lambda: codes.append(proc.wait(30))) for _ in range(3)]
            for thread in waiting:
                thread.start()
        finally:
            proc.kill()
        for thread in waiting:
            thread.join(30)
        assert len(codes) == 3 and set(codes) == {proc.returncode}


@pytest.mark.skipif(sys.platform != "win32", reason="job objects exist on Windows only")
def test_the_tree_ends_when_the_core_crashes(tmp_path: Path) -> None:
    """The system closes the job object of a core that is gone, which ends the plugin's processes."""
    core = (
        "import os, sys; from pathlib import Path; from komadirector.plugins import process_tree\n"
        "command = [sys.executable, '-c', 'import time; time.sleep(120)']\n"
        "proc = process_tree.start(command, cwd=Path(), env=None, name='x')\n"
        "Path('host.pid').write_text(str(proc.pid)); os._exit(9)"
    )
    done = subprocess.run([PYTHON, "-c", core], cwd=tmp_path, capture_output=True, timeout=60)
    assert done.returncode == 9, done.stderr
    pid = int((tmp_path / "host.pid").read_text())
    try:
        assert gone(pid)
    finally:
        if alive(pid):
            os.kill(pid, signal.SIGTERM)


@pytest.mark.skipif(sys.platform == "win32", reason="sessions exist on Linux and macOS only")
def test_a_plugin_has_a_session_of_its_own(world: World) -> None:
    """So a signal to its group cannot reach the core's."""
    plugin = world.plugin()
    assert plugin._proc is not None
    if sys.platform != "win32":
        assert os.getsid(plugin._proc.pid) == os.getpgid(plugin._proc.pid) == plugin._proc.pid
        assert os.getpgrp() != plugin._proc.pid


@pytest.mark.skipif(sys.platform != "win32", reason="job objects exist on Windows only")
@pytest.mark.parametrize("step", ["_create", "_assign", "_resume"])
def test_without_a_job_object_the_plugin_still_works(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, step: str
) -> None:
    """Whatever step fails: the plugin starts and stops as before, with one warning."""

    def refuse(*_args: object) -> None:
        raise PermissionError(13, "refused", None, 5)

    monkeypatch.setattr(process_tree, step, refuse)
    with caplog.at_level(logging.WARNING, logger="komadirector"):
        plugin = world.plugin()
    warnings = [r.getMessage() for r in caplog.records if "job object" in r.getMessage()]
    assert len(warnings) == 1 and "preprocess.fake-tree" in warnings[0] and "refused" not in warnings[0]
    assert plugin.health().status is pl.HealthStatus.OK
    proc = plugin._proc
    plugin.close()
    assert proc is not None and proc.returncode == 0


def test_kill_without_a_job_object(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The process itself is still ended by force."""
    if sys.platform == "win32":

        def refuse() -> None:
            raise OSError("refused")

        monkeypatch.setattr(process_tree, "_create", refuse)
    with process_tree.start(
        [PYTHON, "-c", "import time; time.sleep(120)"], cwd=tmp_path, env=None, name="x"
    ) as proc:
        stop: Callable[[], None] = proc.kill
        stop()
        assert proc.wait(30) != 0
