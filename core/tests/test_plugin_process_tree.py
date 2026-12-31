"""What a process plugin started ends with it, and nothing else does (`plugins/process_tree.py`)."""

from __future__ import annotations

import errno
import json
import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from direct_python import PYTHON
from process_identity import Known, note, noted

from komadirector import plugins as pl
from komadirector.jobs import JobQueue, JobState
from komadirector.plugins import process_tree
from komadirector.plugins.runners import ProcessPlugin, load_manifest

PLUGIN = """
import os, subprocess, sys, threading, time
from pathlib import Path
from process_identity import note
from pydantic import BaseModel
from komadirector.plugins import Cancelled, Health, Result, Role

HERE = Path(__file__).parent
NUL = subprocess.DEVNULL
# Breakaway from the job, and no share in the plugin's console, which ends with the plugin.
LEAVE = {"creationflags": 0x09000000} if sys.platform == "win32" else {"start_new_session": True}

def helper(**how):
    how = {"stdin": NUL, "stdout": NUL, "stderr": NUL, **how}
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], **how)
    note(HERE / "helper.pid", child.pid)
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
        note(HERE / "host.pid", os.getpid())
        if settings.do == "stay":  # a thread that is no daemon: the process does not end by itself
            helper()
            threading.Thread(target=time.sleep, args=(120,), daemon=False).start()
        elif settings.do == "helper":  # and ends by itself when told to
            helper()
        elif settings.do == "leave":
            helper(**LEAVE)
        elif settings.do == "crash":  # the helper holds the plugin's own output open where it inherits it
            helper(stdout=None, stderr=None)
            os._exit(3)
        elif settings.do == "crash later":  # after a good run, with nothing asked of the plugin any more
            helper()
            threading.Timer(0.5, os._exit, (3,)).start()
            return Result.success([], data={"last": "x" * 200_000})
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


def gone(process: Known, within: float = 5.0) -> bool:
    """Whether the process ends in time: the system may take a moment after the plugin's own end."""
    deadline = time.monotonic() + within
    while process.alive():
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
                {
                    "id": "preprocess.fake-tree",
                    "runner": "process",
                    "target": "tree.py:Plugin",
                    "pythonPath": [str(Path(__file__).parent)],  # for `process_identity`
                    **manifest,
                }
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

    def process(self, name: str) -> Known:
        path = self.folder / f"{name}.pid"
        deadline = time.monotonic() + 30
        while not path.exists():
            assert time.monotonic() < deadline, f"no {name} process was started"
            time.sleep(0.01)
        return noted(path)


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
                noted(path).end()


def test_a_forced_stop_ends_the_helper_too(world: World) -> None:
    """A plugin that does not end when told to is ended with what it started."""
    plugin = world.plugin()
    queue, job = world.job(plugin, "stay")
    assert queue.wait(job, 60).state is JobState.SUCCEEDED
    helper, host = world.process("helper"), world.process("host")
    assert helper.alive() and host.alive()
    started = time.monotonic()
    plugin.close()
    assert time.monotonic() - started >= 4.5  # its own way to end keeps its time
    assert gone(host) and gone(helper)


def test_an_unload_during_a_run_ends_the_program_of_the_run(world: World) -> None:
    """The host ends by itself before the run's cleanup gets its turn: the program must not stay."""
    plugin = world.plugin()
    queue, job = world.job(plugin, "native")
    helper = world.process("helper")
    assert helper.alive()
    plugin.close()
    assert gone(helper)
    assert queue.wait(job, 60).state is JobState.FAILED


def test_a_crash_ends_the_helper_and_fails_the_run(world: World) -> None:
    """Also when the helper holds the plugin's output open, which hides the crash from the reader."""
    plugin = world.plugin()
    queue, job = world.job(plugin, "crash")
    info = queue.wait(job, 60)
    assert info.state is JobState.FAILED and "exit code 3" in (info.error or "")
    assert gone(world.process("helper"))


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
    proc, host = plugin._proc, world.process("host")
    assert proc is not None and proc.pid != host.pid and host.alive()
    plugin.close()
    assert gone(host) and gone(world.process("helper"))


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
        assert world.process("helper").alive()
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


CORE = """
import os, sys
from pathlib import Path
from komadirector.plugins import process_tree
from process_identity import note
command = [sys.executable, "-c", "import time; time.sleep(120)"]
proc = process_tree.start(command, cwd=Path(), env=None, name="x")
note(Path("host.pid"), proc.pid)
"""


def _here() -> dict[str, str]:
    return {**os.environ, "PYTHONPATH": str(Path(__file__).parent)}


@pytest.mark.skipif(sys.platform != "win32", reason="job objects exist on Windows only")
def test_the_tree_ends_when_the_core_crashes(tmp_path: Path) -> None:
    """The system closes the job object of a core that is gone, which ends the plugin's processes."""
    core = CORE + "os._exit(9)"
    done = subprocess.run([PYTHON, "-c", core], cwd=tmp_path, env=_here(), capture_output=True, timeout=60)
    assert done.returncode == 9, done.stderr
    process = noted(tmp_path / "host.pid")
    try:
        assert gone(process)
    finally:
        process.end()


def test_the_waiting_thread_does_not_keep_the_core(tmp_path: Path) -> None:
    """A core that quits while a plugin's process still runs does not wait for it."""
    try:
        done = subprocess.run(
            [PYTHON, "-c", CORE], cwd=tmp_path, env=_here(), capture_output=True, timeout=60
        )
        assert done.returncode == 0, done.stderr
    finally:
        noted(tmp_path / "host.pid").end()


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
    warnings = [r.getMessage() for r in caplog.records if "may outlive it" in r.getMessage()]
    assert len(warnings) == 1 and "preprocess.fake-tree" in warnings[0] and "refused" not in warnings[0]
    assert plugin.health().status is pl.HealthStatus.OK
    proc = plugin._proc
    plugin.close()
    assert proc is not None and proc.returncode == 0


@pytest.mark.parametrize("fails", ["the wait", "the thread"])
def test_without_a_watch_the_plugin_still_works(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, fails: str
) -> None:
    """The system refuses to tell of the end of a process, or a thread: one warning, no signal to a group.

    On Windows whoever notices the end then ends the tree and closes the job's handle, once.
    """

    def refuse(*_args: object) -> None:
        raise OSError(errno.EMFILE, "refused")

    real_start = threading.Thread.start

    def start(thread: threading.Thread) -> None:
        if thread.name.startswith("plugin-process-"):
            raise RuntimeError("refused")
        real_start(thread)

    if fails == "the wait":
        monkeypatch.setattr(process_tree.PluginProcess, "_await_end", refuse)
    else:
        monkeypatch.setattr(threading.Thread, "start", start)
    closed: list[int] = []
    if sys.platform == "win32":
        real_close = process_tree._kernel32.CloseHandle

        def close(handle: int) -> object:
            closed.append(handle)
            return real_close(handle)

        monkeypatch.setattr(process_tree._kernel32, "CloseHandle", close)
    else:
        monkeypatch.setattr(os, "killpg", lambda *_: pytest.fail("a group was signalled"))
    with caplog.at_level(logging.WARNING, logger="komadirector"):
        plugin = world.plugin()
    warnings = [r.getMessage() for r in caplog.records if "may outlive it" in r.getMessage()]
    assert len(warnings) == 1 and "refused" not in warnings[0]
    for do, by_itself in (("helper", True), ("stay", False)):
        (world.folder / "helper.pid").unlink(missing_ok=True)
        queue, job = world.job(plugin, do)
        assert queue.wait(job, 60).state is JobState.SUCCEEDED
        proc, helper = plugin._proc, world.process("helper")
        assert proc is not None and proc.poll() is None and helper.alive()  # asked, but it still runs
        closed.clear()  # those of the start
        plugin.close()
        assert (proc.returncode == 0) is by_itself and not plugin.loaded
        assert proc.poll() == proc.wait() == proc.returncode
        if sys.platform == "win32":
            assert isinstance(proc, process_tree.PluginProcess)
            assert closed == [proc._job]
            assert gone(helper)
        else:
            helper.end()


@pytest.mark.skipif(sys.platform == "win32", reason="process groups exist on Linux and macOS only")
def test_no_signal_after_the_process_was_collected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The group is signalled once, before the process is collected; a late `kill` sends nothing."""
    if sys.platform != "win32":
        collected: list[int | None] = []
        proc = process_tree.start([PYTHON, "-c", "input()"], cwd=tmp_path, env=None, name="x")
        monkeypatch.setattr(os, "killpg", lambda *_: collected.append(proc.returncode))
        with proc:
            proc.communicate(b"\n", timeout=30)
            proc.kill()
        assert collected == [None]


def test_the_end_after_a_good_run_is_noticed_by_itself(world: World) -> None:
    """Nothing asks for the plugin any more: its helper still ends, and the run's result is whole."""
    plugin = world.plugin(idleSec=0)
    queue, job = world.job(plugin, "crash later")
    helper = world.process("helper")
    info = queue.wait(job, 60)
    assert info.state is JobState.SUCCEEDED
    assert info.data["last"] == "x" * 200_000
    assert gone(helper)
    assert not plugin.loaded


def test_the_last_output_arrives(tmp_path: Path) -> None:
    """All that a process wrote before its end can be read, also when a helper held its output open."""
    code = (
        "import os, subprocess, sys; "
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], stdin=subprocess.DEVNULL); "
        "os.write(1, b'x' * 3000); os._exit(0)"
    )
    with process_tree.start([PYTHON, "-c", code], cwd=tmp_path, env=None, name="x") as proc:
        assert proc.wait(30) == 0  # nothing was read before the end
        assert proc.stdout is not None and proc.stdout.read() == b"x" * 3000


def test_everything_at_once(world: World) -> None:
    """The process ends by itself while it is closed, restarted and asked: no error, and no helper stays."""
    plugin = world.plugin(idleSec=0)
    for delay in (0.4, 0.45, 0.5, 0.55):
        (world.folder / "helper.pid").unlink(missing_ok=True)
        queue, job = world.job(plugin, "crash later")
        helper = world.process("helper")
        assert queue.wait(job, 60).state is JobState.SUCCEEDED
        errors: list[BaseException] = []

        def do(act: object, errors: list[BaseException] = errors, delay: float = delay) -> None:
            time.sleep(delay)
            try:
                assert callable(act)
                act()
            except BaseException as e:
                errors.append(e)

        acts = (plugin.close, plugin.restart_when_idle, plugin.close, lambda: plugin.loaded)
        threads = [threading.Thread(target=do, args=(act,)) for act in acts]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        assert not any(thread.is_alive() for thread in threads) and errors == []
        assert gone(helper)
        assert plugin.health().status is pl.HealthStatus.OK


def test_kill_without_a_job_object(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The process itself is still ended by force."""
    if sys.platform == "win32":

        def refuse() -> None:
            raise OSError("refused")

        monkeypatch.setattr(process_tree, "_create", refuse)
    with process_tree.start(
        [PYTHON, "-c", "import time; time.sleep(120)"], cwd=tmp_path, env=None, name="x"
    ) as proc:
        proc.kill()
        assert proc.wait(30) != 0


def test_a_number_given_to_another_process_is_left_alone(tmp_path: Path) -> None:
    """The cleanup of these tests ends only the process that was written down, never a later one."""
    nul = subprocess.DEVNULL
    other = subprocess.Popen([PYTHON, "-c", "input()"], stdin=subprocess.PIPE, stdout=nul, stderr=nul)
    with other:
        note(tmp_path / "other.pid", other.pid)
        real = noted(tmp_path / "other.pid")
        earlier = real._replace(start="1")
        assert real.alive() and not earlier.alive()
        earlier.end()
        time.sleep(0.2)
        assert other.poll() is None
        real.end()
        assert other.wait(30) != 0
