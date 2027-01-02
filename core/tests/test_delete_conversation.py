"""Deleting a conversation: one that is only in memory goes too, and a file in use is named as the reason."""

from __future__ import annotations

import logging
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from test_assistant_save_nonblocking import DEFAULT_WAIT, App, Disk, app, disk, until

from komadirector.assistant import service

__all__ = ["app", "disk"]  # fixtures


def ended(app: App, disk: Disk, text: str, *, on_disk: bool) -> str:
    """A conversation of the open project whose agent ended; its last message is in no file."""
    _, agent, _, tid = app.start_session()
    if on_disk:
        app.say(agent, "saved")
        app.finish_turn(agent)
    disk.full = True
    app.say(agent, text)
    app.portal_call(agent.answer.set, what="ending the turn")
    assert app.post("/assistant/stop").status_code == 202
    until(lambda: app.assistant.status().state == "stopped", "the conversation to end")
    until(lambda: not app.assistant._retiring, "its session to end")
    assert app.assistant.holds_unsaved(app.folder)
    return tid


def test_a_conversation_that_is_only_in_memory_is_deleted(app: App, disk: Disk) -> None:
    tid = ended(app, disk, "never saved", on_disk=False)
    assert app.saved(tid) is None
    assert app.delete(f"/assistant/threads/{tid}").status_code == 204
    assert not app.assistant.holds_unsaved(app.folder)
    disk.full = False
    app.assistant.flush_unsaved()
    assert app.saved(tid) is None, "the next try wrote the deleted conversation"
    assert app.delete(f"/assistant/threads/{tid}").status_code == 409, "there is nothing left to delete"


def test_an_unknown_conversation_deletes_nothing(app: App, disk: Disk) -> None:
    tid = ended(app, disk, "kept", on_disk=False)
    r = app.delete(f"/assistant/threads/{'0' * 16}")
    assert r.status_code == 409 and "no past thread" in r.json()["error"]["message"]
    disk.full = False
    app.assistant.flush_unsaved()
    assert app.saved(tid) is not None


def refuse_delete(monkeypatch: pytest.MonkeyPatch, tid: str, error: OSError, times: int = 10**9) -> list[int]:
    """The file of `tid` cannot be deleted `times` times."""
    tries: list[int] = []
    real = Path.unlink

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name == f"{tid}.json":
            tries.append(1)
            if len(tries) <= times:
                raise error
        real(self, missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    return tries


def in_use() -> OSError:
    error = PermissionError(13, "sharing violation", "C:/private/path")
    error.winerror = 32  # type: ignore[attr-defined, unused-ignore]
    return error


def test_a_file_in_use_is_named_as_the_reason_and_nothing_is_lost(
    app: App, disk: Disk, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(service, "DELETE_SAVE_WAIT", 0.2)
    tid = ended(app, disk, "unsaved", on_disk=True)
    with monkeypatch.context() as patch:
        refuse_delete(patch, tid, in_use())
        with caplog.at_level(logging.DEBUG, "komadirector.assistant"):
            r = app.delete(f"/assistant/threads/{tid}")
    assert r.status_code == 409, r.text
    message = r.json()["error"]["message"]
    assert "another program is using" in message and "private" not in message
    assert any("delete refused" in r.getMessage() for r in caplog.records)
    # Neither the file nor what is only in memory went: the next save still brings the last message.
    assert app.saved(tid) is not None and app.assistant.holds_unsaved(app.folder)
    disk.full = False
    app.assistant.flush_unsaved()
    saved = app.saved(tid)
    assert saved is not None and [e["text"] for e in saved.entries] == ["saved", "unsaved"]
    assert app.delete(f"/assistant/threads/{tid}").status_code == 204
    assert app.saved(tid) is None


def test_a_refusal_for_another_reason_does_not_blame_a_program(
    app: App, disk: Disk, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "DELETE_SAVE_WAIT", 0.2)
    tid = ended(app, disk, "unsaved", on_disk=True)
    refuse_delete(monkeypatch, tid, OSError(5, "I/O error", "C:/private/path"))
    r = app.delete(f"/assistant/threads/{tid}")
    message = r.json()["error"]["message"]
    assert r.status_code == 409 and "could not be deleted" in message
    assert "program" not in message and "private" not in message


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows refuses to delete an open file")
def test_a_file_that_is_really_open_elsewhere(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """As a reader without delete sharing does it; once it is closed in time, the deletion works."""
    _, agent, _, tid = app.start_session()
    app.say(agent, "saved")
    app.finish_turn(agent)
    assert app.post("/assistant/stop").status_code == 202
    until(lambda: app.assistant.status().state == "stopped", "the conversation to end")
    file = app.thread_store._file(app.folder, tid)
    monkeypatch.setattr(service, "DELETE_SAVE_WAIT", 0.2)
    with file.open("rb"):
        r = app.delete(f"/assistant/threads/{tid}")
        assert r.status_code == 409 and "another program is using" in r.json()["error"]["message"]
    monkeypatch.setattr(service, "DELETE_SAVE_WAIT", DEFAULT_WAIT)
    reader: Any = file.open("rb")
    timer = threading.Timer(0.3, reader.close)
    timer.start()
    try:
        assert app.delete(f"/assistant/threads/{tid}").status_code == 204
    finally:
        timer.join()
    assert app.saved(tid) is None
