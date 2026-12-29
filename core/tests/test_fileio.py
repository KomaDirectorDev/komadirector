"""replace_file: retries a replace Windows refuses while the target is briefly open."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from komadirector import fileio


def _flaky_replace(failures: int) -> tuple[list[int], object]:
    calls = [0]
    real = os.replace

    def replace(src: str, dst: str) -> None:
        calls[0] += 1
        if calls[0] <= failures:
            raise PermissionError(5, "Access is denied")
        real(src, dst)

    return calls, replace


def test_retries_a_briefly_locked_target_on_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src, dst = tmp_path / "new.tmp", tmp_path / "project.json"
    src.write_text("new")
    dst.write_text("old")
    calls, replace = _flaky_replace(3)
    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(sys, "platform", "win32")
    fileio.replace_file(src, dst)
    assert dst.read_text() == "new"
    assert calls[0] == 4


def test_gives_up_after_the_retry_window(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src, dst = tmp_path / "new.tmp", tmp_path / "project.json"
    src.write_text("new")
    _, replace = _flaky_replace(10_000)
    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(fileio, "REPLACE_RETRY_SECONDS", 0.2)
    with pytest.raises(PermissionError):
        fileio.replace_file(src, dst)


def test_never_retries_off_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src, dst = tmp_path / "new.tmp", tmp_path / "project.json"
    src.write_text("new")
    calls, replace = _flaky_replace(1)
    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(PermissionError):
        fileio.replace_file(src, dst)
    assert calls[0] == 1
