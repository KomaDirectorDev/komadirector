"""A start does not wait for a save: an agent that answered is ready, whatever is being written.

Each conversation has its own save lock. A new conversation has nothing to save at its start; a continued one
is saved beside its start, which waits while an earlier save of the same conversation is under way.
Nothing the user or the agent wrote may be lost or replaced by something older, however the conversation goes
on or ends meanwhile.
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from acp.schema import AgentMessageChunk, TextContentBlock, ToolCallUpdate
from agent_wait import step_in, wait_for_agent
from direct_python import PYTHON
from test_assistant_save_nonblocking import (
    DEFAULT_WAIT,
    App,
    Disk,
    app,
    disk,
    until,
)

from komadirector.assistant import service
from komadirector.assistant.history import ThreadRecord, new_id

__all__ = ["app", "disk"]  # fixtures

SECRET = "private words"
Hold = Callable[..., tuple[threading.Event, threading.Event]]
FAKE_AGENT = [PYTHON, str(Path(__file__).with_name("fake_acp_agent.py"))]


@contextmanager
def lock_held(app: App, thread_id: str) -> Iterator[None]:
    """The save lock of the conversation `thread_id` is held, as by a slow save of it."""
    held, release = threading.Event(), threading.Event()

    def hold() -> None:
        with app.assistant._saving.hold(thread_id):
            held.set()
            release.wait(60)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    assert held.wait(DEFAULT_WAIT)
    try:
        yield
    finally:
        release.set()
        holder.join(DEFAULT_WAIT)


@pytest.fixture
def hold(disk: Disk) -> Iterator[Hold]:
    """`Disk.hold_next`, whose writes go on at the latest when the test is over."""
    releases: list[threading.Event] = []

    def hold_next(
        which: Callable[[ThreadRecord], bool] = lambda _: True,
    ) -> tuple[threading.Event, threading.Event]:
        entered, release = disk.hold_next(which)
        releases.append(release)
        return entered, release

    yield hold_next
    for release in releases:
        release.set()


def past(app: App) -> ThreadRecord:
    """A saved conversation of the open project, whose agent session is an old one."""
    record = ThreadRecord(
        id=new_id(),
        title="hello",
        created=time.time() - 5,
        updated=time.time() - 5,
        messages=1,
        project=str(app.folder),
        session_id="old-session",
        entries=[{"id": "e1", "kind": "user", "text": "hello"}],
    )
    app.thread_store.save(app.folder, record)
    return record


def texts(record: ThreadRecord | None) -> list[Any]:
    assert record is not None, "the conversation has no file"
    return [e["text"] for e in record.entries]


def send(app: App, text: str) -> threading.Thread:
    """Send a message from another thread: its answer waits for the save."""
    sender = threading.Thread(target=lambda: app.post("/assistant/prompt", {"text": text}), daemon=True)
    sender.start()
    return sender


def test_a_new_conversation_is_ready_while_another_one_is_saved(app: App) -> None:
    with lock_held(app, past(app).id):
        app.start_session()  # waits until ready


def test_the_scripted_agent_is_ready_while_another_conversation_is_saved(app: App) -> None:
    """The same through `POST /assistant/start` and a real agent process."""
    app.assistant.base_url = "http://127.0.0.1:1"
    with lock_held(app, past(app).id):
        r = app.post("/assistant/start", {"command": FAKE_AGENT})
        assert r.status_code == 200, r.text
        wait_for_agent(
            lambda: app.get("/assistant").json(),
            "agent that is ready",
            lambda s: s["state"] == "ready",
            60,
            step_in(app.assistant),
        )


def test_a_new_conversation_is_ready_while_every_pool_thread_is_busy(app: App) -> None:
    release = threading.Event()

    async def fill() -> None:
        for _ in range(64):
            asyncio.get_running_loop().run_in_executor(None, release.wait, 60)

    app.portal_call(fill, what="filling the thread pool")
    try:
        app.start_session()
    finally:
        release.set()


def test_a_continued_conversation_is_ready_before_it_is_saved(app: App, disk: Disk) -> None:
    record = past(app)
    disk.writes.clear()
    with lock_held(app, record.id):
        app.start_session(resume_record=record)
        assert disk.writes == []
    until(lambda: disk.writes, "the save beside the start")
    saved = app.saved(record.id)
    assert saved is not None and saved.session_id == "acp-session-1"
    assert texts(saved) == ["hello"]


def test_a_message_sent_before_the_start_was_saved_is_kept_in_order(app: App, disk: Disk) -> None:
    record = past(app)
    disk.writes.clear()
    with lock_held(app, record.id):
        _, agent, _, _ = app.start_session(resume_record=record)
        sender = send(app, "more")
        assert agent.asked.wait(DEFAULT_WAIT), "the agent did not get the message"
    sender.join(DEFAULT_WAIT)
    app.assistant._new("agent", text="answer")
    app.finish_turn(agent)
    assert texts(app.saved(record.id)) == ["hello", "more", "answer"]
    counts = [n for _, n in disk.writes]
    assert counts == sorted(counts), "an older state was written after a newer one"
    assert disk.max_concurrent == 1


@pytest.mark.parametrize("how", ["stop", "switch", "quit"])
def test_a_conversation_that_ends_before_its_start_was_saved_is_kept(app: App, disk: Disk, how: str) -> None:
    """Its end takes the record and saves it; the late save of the start writes nothing over that."""
    record, folder = past(app), app.folder
    disk.writes.clear()
    with lock_held(app, record.id):
        thread, agent, _, _ = app.start_session(resume_record=record)
        sender = send(app, "more")
        assert agent.asked.wait(DEFAULT_WAIT), "the agent did not get the message"
        if how == "stop":
            assert app.post("/assistant/stop").status_code == 202
        elif how == "switch":
            app.switch("/project/create", {"folder": str(app.tmp_path / "other")})
        else:
            quitter = threading.Thread(
                target=lambda: app.portal_call(app.assistant.stop, what="quit", seconds=30), daemon=True
            )
            quitter.start()
        until(lambda: thread.retired, "the conversation to end")
    sender.join(DEFAULT_WAIT)
    until(lambda: thread not in app.assistant._retiring, "the end to be saved", 30)
    saved = app.saved(record.id, folder)
    assert texts(saved) == ["hello", "more"]
    assert saved is not None and saved.session_id == "acp-session-1"
    assert not app.assistant.holds_unsaved(folder)
    assert [i for i, _ in disk.writes] == [record.id] * len(disk.writes), "a second copy was written"


def test_save_as_before_the_start_was_saved_keeps_the_conversation(app: App) -> None:
    record, target = past(app), app.tmp_path / "saved"
    with lock_held(app, record.id):
        app.start_session(resume_record=record)
        app.switch("/project/save-as", {"folder": str(app.folder), "target": str(target)})
    until(
        lambda: (r := app.saved(record.id, target)) is not None and r.session_id == "acp-session-1",
        "the save in the new folder",
    )
    assert texts(app.saved(record.id, target)) == ["hello"]


def test_a_start_whose_save_fails_is_ready_and_saved_with_the_next_turn(app: App, disk: Disk) -> None:
    record = past(app)
    disk.full = True
    _, agent, _, _ = app.start_session(resume_record=record)
    app.say(agent, "more")
    assert app.assistant.holds_unsaved(app.folder)
    disk.full = False
    app.finish_turn(agent)
    assert texts(app.saved(record.id)) == ["hello", "more"]
    assert not app.assistant.holds_unsaved(app.folder)


@pytest.mark.parametrize("then", ["turn", "stop"])
def test_a_save_clears_the_mark_only_for_the_messages_it_wrote(
    app: App, disk: Disk, hold: Hold, then: str
) -> None:
    """The save of the start took its record before the message: its success keeps nothing of that."""
    record, folder = past(app), app.folder
    start_writes, release_start = hold()
    _, agent, _, _ = app.start_session(resume_record=record)
    assert start_writes.wait(DEFAULT_WAIT), "the start was not saved"
    message_writes, release_message = hold(lambda r: len(r.entries) == 2)
    sender = send(app, "more")
    assert agent.asked.wait(DEFAULT_WAIT), "the agent did not get the message"
    release_start.set()
    assert message_writes.wait(DEFAULT_WAIT), "the message was not saved"
    assert texts(app.saved(record.id)) == ["hello"]
    assert app.assistant.holds_unsaved(folder), "the message is on no disk yet"
    disk.full = True
    release_message.set()
    sender.join(DEFAULT_WAIT)
    assert app.assistant.holds_unsaved(folder), "the save of the message failed"
    if then == "turn":
        app.finish_turn(agent)
        assert app.assistant.holds_unsaved(folder), "the save after the turn failed too"
        disk.full = False
        app.say(agent, "again")
        assert texts(app.saved(record.id)) == ["hello", "more", "again"]
    else:
        assert app.post("/assistant/stop").status_code == 202
        until(lambda: app.assistant.status().state == "stopped", "the conversation to end")
        assert app.assistant.holds_unsaved(folder), "the save at the end failed too"
        disk.full = False
        app.assistant.retry_unsaved(folder)
        assert texts(app.saved(record.id)) == ["hello", "more"]
    assert not app.assistant.holds_unsaved(folder)


def test_a_save_in_the_folder_before_save_as_does_not_clear_the_mark(
    app: App, disk: Disk, hold: Hold
) -> None:
    """The project moved while the message was written: only the save in the new folder keeps it."""
    target = app.tmp_path / "saved"
    _, agent, _, tid = app.start_session()
    old_writes, release_old = hold()
    sender = send(app, "more")
    assert old_writes.wait(DEFAULT_WAIT), "the message was not saved"
    app.switch("/project/save-as", {"folder": str(app.folder), "target": str(target)})
    new_writes, release_new = hold(lambda r: Path(r.project) == target)
    release_old.set()
    assert new_writes.wait(DEFAULT_WAIT), "nothing was saved in the new folder"
    assert app.assistant.holds_unsaved(target), "the new folder has no file with the message yet"
    disk.full = True
    release_new.set()
    sender.join(DEFAULT_WAIT)
    assert app.assistant.holds_unsaved(target), "the save in the new folder failed"
    disk.full = False
    app.finish_turn(agent)
    assert texts(app.saved(tid, target)) == ["more"]
    assert not app.assistant.holds_unsaved(target)


# ------------------------------------------------------------------ what the log says


def lines(caplog: pytest.LogCaptureFixture, part: str) -> list[logging.LogRecord]:
    found = [r for r in list(caplog.records) if part in r.getMessage()]
    for r in found:
        assert SECRET not in r.getMessage()
    return found


@pytest.mark.parametrize("slow", [False, True])
def test_a_save_logs_its_steps_and_warns_only_when_slow(
    app: App, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, slow: bool
) -> None:
    monkeypatch.setattr(service, "SLOW_SAVE_S", 0.05 if slow else 3600.0)
    caplog.set_level(logging.DEBUG, "komadirector.assistant")
    _, agent, _, tid = app.start_session()
    assert not lines(caplog, "save after"), "there was nothing to save"
    if slow:
        with lock_held(app, tid):
            sender = send(app, SECRET)
            until(lambda: lines(caplog, "still not done"), "the warning while the save waits")
        sender.join(DEFAULT_WAIT)
    else:
        app.say(agent, SECRET)
    (done,) = lines(caplog, "save after a message took")
    assert done.levelno == (logging.WARNING if slow else logging.DEBUG)
    steps = "waiting for a free thread N s, waiting for the save lock N s, writing N s"
    assert re.sub(r"\d+\.\d\d", "N", done.getMessage()).endswith("a message took N s: " + steps)
    waiting = lines(caplog, "still not done")
    assert [r.levelno for r in waiting] == ([logging.WARNING] if slow else [])
    assert all(r.getMessage().endswith("now waiting for the save lock") for r in waiting)


def test_a_slow_wait_for_the_save_lock_is_logged(
    app: App, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The end of a conversation waits for the lock too, without the timer of a save beside the loop."""
    monkeypatch.setattr(service, "SLOW_SAVE_S", 0.05)
    caplog.set_level(logging.DEBUG, "komadirector.assistant")
    thread, agent, _, tid = app.start_session()
    app.say(agent, SECRET)
    with lock_held(app, tid):
        assert app.post("/assistant/stop").status_code == 202
        until(lambda: lines(caplog, "still waiting for the save lock"), "the warning while it waits")
    until(lambda: lines(caplog, "got the save lock after"), "the line with the whole wait")
    assert {r.levelno for r in lines(caplog, "the save lock after")} == {logging.WARNING}
    until(lambda: thread not in app.assistant._retiring, "the end to be saved")


@pytest.mark.parametrize("slow", [False, True])
def test_a_turn_logs_its_first_update_and_its_end(
    app: App, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, slow: bool
) -> None:
    monkeypatch.setattr(service, "SLOW_ANSWER_S", 0.05 if slow else 3600.0)
    caplog.set_level(logging.DEBUG, "komadirector.assistant")
    thread, agent, _, _ = app.start_session()
    app.say(agent, SECRET)
    if slow:
        until(lambda: lines(caplog, "no update from the agent"), "the warning while nothing comes")
    chunk = AgentMessageChunk(
        session_update="agent_message_chunk", content=TextContentBlock(type="text", text=SECRET)
    )
    app.portal_call(app.assistant._on_update, thread, chunk, what="an update of the agent")
    app.finish_turn(agent)
    (end,) = lines(caplog, "turn ended after")
    assert re.search(r"turn ended after \d+\.\d\d s: first update after \d+\.\d\d s$", end.getMessage())
    assert end.levelno == (logging.WARNING if slow else logging.DEBUG)
    waiting = lines(caplog, "no update from the agent")
    assert [r.levelno for r in waiting] == ([logging.WARNING] if slow else [])


@pytest.mark.parametrize("kind", ["save", "turn"])
def test_a_warning_while_waiting_makes_the_last_line_a_warning(
    app: App, caplog: pytest.LogCaptureFixture, kind: str
) -> None:
    """A timer may fire a little early, so the whole time can be under the limit after the warning."""
    caplog.set_level(logging.DEBUG, "komadirector.assistant")

    async def run() -> None:
        if kind == "save":
            with service._SaveTimer(1, "a test") as save:
                save._still_saving()
        else:
            with service._TurnTimer(1, time.monotonic()) as turn:
                turn._still_nothing()
                turn.update()

    app.portal_call(run, what="the timer")
    found = lines(caplog, "save after a test" if kind == "save" else "turn ended after")
    found += lines(caplog, "no update from the agent")
    assert [r.levelno for r in found] == [logging.WARNING] * 2


def test_a_permission_request_counts_as_the_first_update(app: App, caplog: pytest.LogCaptureFixture) -> None:
    """While the user is asked, nobody waits for the agent: that must not read as a silent agent."""
    caplog.set_level(logging.DEBUG, "komadirector.assistant")
    thread, agent, _, _ = app.start_session()
    app.say(agent, SECRET)
    call = ToolCallUpdate(tool_call_id="t1", title="shell")  # no one-time option: refused without a card
    app.portal_call(app.assistant._on_permission, thread, call, [], what="a permission request")
    app.finish_turn(agent)
    (end,) = lines(caplog, "turn ended after")
    assert "first update after" in end.getMessage()


def test_a_turn_cut_off_by_the_end_of_the_agent_is_logged_without_an_update(
    app: App, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, "komadirector.assistant")
    _, agent, session, _ = app.start_session()
    app.say(agent, SECRET)
    session.cancel()
    until(lambda: lines(caplog, "turn broken off after"), "the end of the turn")
    (end,) = lines(caplog, "turn broken off after")
    assert end.getMessage().endswith("s: no update")
