"""The agent's stderr is read to its end, however long a line is, so the agent never blocks on it.

A pipe holds little. When nobody reads it the agent stops in its next write, and since `asyncio` tells the end
of a process only once its pipes are closed, the core would not notice its exit either.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import tracemalloc
from collections import deque
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from agent_wait import step_in, wait_for_agent
from direct_python import PYTHON
from fake_acp_agent import LONG
from fastapi.testclient import TestClient

from komadirector import logs
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import OPENING_HEADER, CoreState
from komadirector.assistant.service import AssistantService

TOKEN = "test-token"
AGENT = [PYTHON, str(Path(__file__).with_name("fake_acp_agent.py"))]
START_LIMIT = 60.0
LIMIT = 20.0
"""Seconds for what follows once the agent is ready: a blocked agent never gets there."""


class App:
    """A core with the scripted agent running."""

    def __init__(self, client: TestClient, state: CoreState) -> None:
        self.client, self.assistant = client, state.assistant
        self.assistant.base_url = "http://127.0.0.1:1"
        self.opening = {OPENING_HEADER: state.current_opening()}
        r = client.post("/assistant/start", json={"command": AGENT}, headers=self.opening)
        assert r.status_code == 200, r.text
        self.wait("agent that is ready", lambda s: s["state"] == "ready", START_LIMIT)

    def wait(self, what: str, done: Callable[[dict[str, Any]], bool], limit: float = LIMIT) -> dict[str, Any]:
        return wait_for_agent(
            lambda: self.client.get("/assistant").json(), what, done, limit, step_in(self.assistant)
        )

    def say(self, text: str) -> None:
        r = self.client.post("/assistant/prompt", json={"text": text}, headers=self.opening)
        assert r.status_code == 204, r.text

    def turn(self, text: str) -> None:
        self.say(text)
        s = self.wait("end of the turn", lambda s: s["state"] in ("ready", "error"))
        assert s["entries"][-1]["text"] == "written", s

    def tail(self) -> list[str]:
        return list(self.assistant._stderr)


@pytest.fixture
def app() -> Iterator[App]:
    state = CoreState()
    api = create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state)
    with TestClient(api, headers={"Authorization": f"Bearer {TOKEN}"}) as client:
        yield App(client, state)


def note(size: int) -> str:
    return f"(a line of {size} bytes, not logged)"


def test_an_agent_goes_on_after_a_line_over_the_limit(app: App) -> None:
    app.turn("stderr lines")
    app.wait("last line", lambda _: app.tail()[-1] == "the end")
    app.turn("stderr lines")


def test_an_agent_goes_on_after_much_output_without_a_line_break(app: App) -> None:
    app.turn("stderr unbroken")


def test_the_exit_of_an_agent_in_a_long_line_is_told_with_its_code(app: App) -> None:
    app.say("stderr exit")
    s = app.wait("end of the agent", lambda s: s["state"] == "error")
    assert s["message"] == "the agent exited (code 5)"
    assert note(LONG) in s["entries"][-1]["text"]


def closed(caplog: pytest.LogCaptureFixture) -> bool:
    """The agent's process was closed in the ordinary way, not given up by a cancelled session."""
    return any(r.getMessage() == "assistant agent stopped" for r in caplog.records)


def test_stop_ends_an_agent_that_writes_without_end(app: App, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, "komadirector.assistant")
    app.turn("stderr endless")
    r = app.client.post("/assistant/stop", headers=app.opening)
    assert r.status_code == 202, r.text
    app.wait("agent that is stopped", lambda s: s["state"] == "stopped")
    assert closed(caplog)


def test_quit_ends_with_an_agent_that_writes_without_end(app: App, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, "komadirector.assistant")
    app.turn("stderr endless")
    portal, done = app.client.portal, threading.Event()
    assert portal is not None
    portal.start_task_soon(app.assistant.stop).add_done_callback(lambda _: done.set())
    assert done.wait(LIMIT), "quit waits for the agent"
    task = app.assistant._thread.task
    assert task is not None and task.done()
    assert closed(caplog)


# ------------------------------------------------------------------ the reader alone


def read(feed: Callable[[asyncio.StreamReader], Any], limit: int = 100) -> list[str]:
    """What the reader keeps of a stream that `feed` fills."""
    service = AssistantService.__new__(AssistantService)
    service._stderr = deque(maxlen=20)

    async def drain() -> None:
        stream = asyncio.StreamReader(limit=limit)
        reading = asyncio.create_task(service._drain(stream, "acp:test"))
        await feed(stream)
        stream.feed_eof()
        await reading

    asyncio.run(drain())
    return list(service._stderr)


@pytest.mark.parametrize("piece", [1, 7, 64, 100_000])
def test_only_the_length_of_a_long_line_is_kept_and_only_once(
    piece: int, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """However the bytes arrive; the lines around it are kept as they are."""
    monkeypatch.setattr(logs, "_diagnostic", True)
    caplog.set_level(logging.DEBUG, "komadirector.assistant")
    data = b"before\n" + b"secret" * 100 + b"\r\nafter\n" + b"y" * 100 + b"\n" + b"secret" * 50

    async def feed(stream: asyncio.StreamReader) -> None:
        for i in range(0, len(data), piece):
            stream.feed_data(data[i : i + piece])
            await asyncio.sleep(0)

    expected = ["before", note(600), "after", "y" * 100, note(300)]
    assert read(feed) == expected
    assert [r.getMessage() for r in caplog.records] == expected


def test_the_stream_is_read_on_while_the_process_is_closed_but_nothing_is_kept() -> None:
    """The next agent may be on screen by then: its tail must not get lines of the one before."""
    service = AssistantService.__new__(AssistantService)
    service._stderr = deque(maxlen=20)

    async def drain() -> bool:
        stream, closing = asyncio.StreamReader(limit=100), asyncio.Event()
        reading = asyncio.create_task(service._drain(stream, "acp:test", closing))
        stream.feed_data(b"kept\n")
        await asyncio.sleep(0)
        closing.set()
        stream.feed_data(b"x" * 1000 + b"\nlate\n")
        stream.feed_eof()
        await reading
        return stream.at_eof()

    assert asyncio.run(drain())
    assert list(service._stderr) == ["kept"]


def test_a_line_without_end_takes_little_memory() -> None:
    pieces, size = 2_000, 10_000

    async def feed(stream: asyncio.StreamReader) -> None:
        for _ in range(pieces):
            stream.feed_data(b"x" * size)
            await asyncio.sleep(0)

    tracemalloc.start()
    try:
        assert read(feed, limit=1 << 16) == [note(pieces * size)]
        assert tracemalloc.get_traced_memory()[1] < 2_000_000
    finally:
        tracemalloc.stop()
