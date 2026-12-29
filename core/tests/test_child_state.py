"""What the tests say about a child process that did not start or end in time."""

from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import child_state
import pytest
from core_record import core_stacks
from direct_python import PYTHON
from held_files import held

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="processes are read on Windows only")

SECRET = "a-word-only-on-the-command-line"


@pytest.fixture
def sleeper() -> Iterator[subprocess.Popen[bytes]]:
    """A child without a window that prints nothing and would go on for a minute."""
    proc = subprocess.Popen(
        [PYTHON, "-c", "import time; time.sleep(60)", SECRET],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    yield proc
    proc.kill()
    proc.wait(10)


@pytest.fixture
def short(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(child_state, "END_WITHIN", 0.2)
    monkeypatch.setattr(child_state, "LATER", 0.3)


def ignored() -> None:
    """An end that the child does not follow."""


@windows_only
def test_a_child_that_does_not_come_up_is_described(sleeper: subprocess.Popen[bytes]) -> None:
    state = child_state.child_state(sleeper)
    assert f"process {sleeper.pid}: alive, no exit code yet" in state
    assert " s old, cpu " in state and " threads: " in state
    assert " MB of memory free, " in state and " processes" in state
    assert SECRET not in state and str(Path.home()) not in state and str(Path(PYTHON).parent) not in state


@windows_only
def test_its_own_children_are_named_with_their_age() -> None:
    code = (
        "import subprocess, sys; p = subprocess.Popen([sys.argv[1], '-c', 'input()'], stdin=subprocess.PIPE)"
    )
    proc = subprocess.Popen(
        [PYTHON, "-c", code + "; print('up', flush=True); sys.stdin.read()", PYTHON],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        assert proc.stdout is not None and proc.stdin is not None
        assert proc.stdout.readline().strip() == b"up"
        deadline = time.monotonic() + 10
        while "threads: " not in (state := child_state.child_state(proc)) or "waiting (" not in state:
            assert time.monotonic() < deadline, state  # it is about to wait for its input
        assert any(line.startswith("  child ") and line.endswith(" s old") for line in state.splitlines()), (
            state
        )
    finally:
        proc.communicate(timeout=20)  # its input ends, so it does, and then its child's


def test_a_child_that_has_ended_shows_its_exit_code() -> None:
    proc = subprocess.Popen(
        [PYTHON, "-c", "raise SystemExit(3)"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )
    proc.wait(60)
    assert f"process {proc.pid}: ended, exit code 3" in child_state.child_state(proc)


@pytest.mark.usefixtures("short")
def test_a_child_that_does_not_end_fails_with_its_state(sleeper: subprocess.Popen[bytes]) -> None:
    with pytest.raises(AssertionError) as failed:
        child_state.stop_child(sleeper, "the sleeper", end=ignored)
    message = str(failed.value)
    assert message.startswith(
        "the sleeper did not end within 0.2 s after it was told to\n--- state of the child"
    )
    assert "\nstill there " in message and SECRET not in message
    assert failed.value.__cause__ is None


def test_a_slow_end_is_told_from_none(
    sleeper: subprocess.Popen[bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(child_state, "END_WITHIN", 0.2)
    monkeypatch.setattr(child_state, "LATER", 30.0)
    real = child_state.child_state

    def then_it_ends(proc: subprocess.Popen[bytes], record: Path | None = None) -> str:
        state = real(proc, record)
        proc.kill()
        return state

    monkeypatch.setattr(child_state, "child_state", then_it_ends)
    with pytest.raises(AssertionError, match=r"\nit ended late, [\d.]+ s after it was told to \(exit code"):
        child_state.stop_child(sleeper, end=ignored)


@pytest.mark.usefixtures("short")
def test_the_first_error_is_still_the_one_reported(sleeper: subprocess.Popen[bytes]) -> None:
    with pytest.raises(ValueError) as failed:
        try:
            raise ValueError("the first error")
        finally:
            child_state.stop_child(sleeper, "the sleeper", end=ignored)
    assert str(failed.value) == "the first error"
    assert failed.value.__notes__[0].startswith("the sleeper did not end within 0.2 s")
    assert "the sleeper did not end" in failed.exconly()  # what pytest prints


@pytest.mark.usefixtures("short")
def test_a_skip_does_not_hide_a_child_that_stays(sleeper: subprocess.Popen[bytes]) -> None:
    with pytest.raises(AssertionError, match="did not end"):
        try:
            pytest.skip("half way")
        finally:
            child_state.stop_child(sleeper, end=ignored)


def test_a_child_that_ends_in_time_says_nothing(sleeper: subprocess.Popen[bytes]) -> None:
    child_state.stop_child(sleeper)
    assert sleeper.returncode is not None


def test_describing_has_a_limit_and_never_raises(
    sleeper: subprocess.Popen[bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused() -> dict[int, child_state.Process]:
        raise OSError("C:\\a\\path")

    monkeypatch.setattr(child_state, "processes", refused)
    state = child_state.child_state(sleeper)
    assert "processes not read: OSError" in state and "path" not in state

    monkeypatch.setattr(child_state, "STATE_LIMIT", 1.0)
    monkeypatch.setattr(child_state, "processes", lambda: time.sleep(3))
    state = child_state.child_state(sleeper)
    assert "alive" in state and state.endswith("(stopped after 1 s)")


def test_the_stacks_of_a_recorded_core_come_without_folders(
    sleeper: subprocess.Popen[bytes], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`recorded_core.py` writes them with full paths."""
    monkeypatch.setattr(
        child_state, "core_stacks", lambda record, within: f'  File "{tmp_path / "state.py"}", line 7 in wait'
    )
    state = child_state.child_state(sleeper, tmp_path)
    assert '  File "state.py", line 7 in wait' in state and tmp_path.name not in state


@windows_only
def test_stacks_of_an_earlier_read_are_never_shown_as_the_present_ones(tmp_path: Path) -> None:
    """A slow request had the stacks written; at the end of the same core nobody writes new ones."""
    old = tmp_path / "stacks.txt"
    old.write_text("the old stacks", encoding="utf-8")
    with held(old):
        refused = core_stacks(tmp_path, 0.3)
    assert "no new stacks" in refused and "the old stacks" not in refused and tmp_path.name not in refused
    none = core_stacks(tmp_path, 0.3)
    assert "none within" in none and "the old stacks" not in none
