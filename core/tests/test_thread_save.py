"""The assistant's conversation is saved after each turn, also while its file is open elsewhere.

Windows refuses to replace a file that another program reads. The session runs without an agent process:
`Agent` answers in its place.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from collections.abc import Iterator
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from komadirector import fileio
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import CoreState
from komadirector.assistant.history import new_id
from komadirector.assistant.service import AssistantThread, _StartTimer

TOKEN = "test-token"

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="only Windows refuses it")


class Agent:
    """Stands in for the agent's connection: every turn ends at once."""

    async def initialize(self, **_: Any) -> Any:
        return SimpleNamespace(agent_info=None, agent_capabilities=None)

    async def new_session(self, **_: Any) -> Any:
        return SimpleNamespace(session_id="s", config_options=None)

    async def prompt(self, **_: Any) -> Any:
        return SimpleNamespace(stop_reason="end_turn")


class Conversation:
    """A live thread in an open project, with its session running on the core's event loop."""

    def __init__(self, client: TestClient, state: CoreState, folder: Path) -> None:
        self.client, self.id, self.folder = client, new_id(), folder
        self.service = service = state.assistant
        with service._lock:
            service._thread_instance += 1
            self.thread = AssistantThread(service._opening, service._thread_instance, prompts=asyncio.Queue())
            service._thread, service._thread_id, service._project = self.thread, self.id, folder
        assert client.portal is not None
        self.portal = client.portal
        self.session: Future[None] = self.portal.start_task_soon(self._run)
        self.until_ready()

    async def _run(self) -> None:
        self.thread.loop = asyncio.get_running_loop()
        exited: asyncio.Task[Any] = asyncio.create_task(asyncio.Event().wait())
        unused: Any = None  # the agent's folder and MCP server: only a real agent needs them
        timer = _StartTimer(self.thread.instance)
        try:
            await self.service._session(self.thread, Agent(), exited, unused, unused, timer)
        finally:
            timer.ended()
            exited.cancel()

    def until_ready(self) -> None:
        deadline = time.monotonic() + 30
        while self.client.get("/assistant").json()["state"] != "ready":
            assert not self.session.done(), self.session.exception()
            assert time.monotonic() < deadline, "the turn did not end"
            time.sleep(0.01)

    def turn(self) -> None:
        """Send a message and wait for the turn's end, as a client sees it."""
        r = self.client.post("/assistant/prompt", json={"text": "private words"})
        assert r.status_code == 204, r.text
        self.until_ready()

    def saved(self) -> int:
        """How many of the user's messages the saved conversation has."""
        return int(self.client.get(f"/assistant/threads/{self.id}").json()["messages"])

    def file(self) -> Path:
        assert self.service.history is not None
        return self.service.history._file(self.folder, self.id)

    def end(self) -> None:
        assert self.thread.prompts is not None
        self.portal.call(self.thread.prompts.put_nowait, None)
        self.session.result(10)


@pytest.fixture
def talk(tmp_path: Path) -> Iterator[Conversation]:
    state = CoreState()
    app = create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state)
    with TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"}) as client:
        folder = tmp_path / "project"
        opening = {"X-Project-Opening": state.current_opening()}
        r = client.post("/project/create", json={"folder": str(folder)}, headers=opening)
        assert r.status_code == 200, r.text
        client.headers["X-Project-Opening"] = state.current_opening()
        conversation = Conversation(client, state, folder)
        yield conversation
        conversation.end()


def test_a_turn_is_saved_although_its_file_was_open_for_a_moment(
    talk: Conversation, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other program closes the file right after Windows refused the first try: no clock decides."""
    talk.turn()
    assert talk.saved() == 1
    file, real, refused = talk.file(), os.replace, 0
    reader = file.open("rb")

    def replace(src: Any, dst: Any) -> None:
        nonlocal refused
        try:
            real(src, dst)
        except PermissionError:
            if Path(dst) == file:
                refused += 1
                reader.close()
            raise

    monkeypatch.setattr(os, "replace", replace)
    with reader:
        talk.turn()
    assert refused >= 1  # the file really was in the way
    assert talk.saved() == 2


def test_a_turn_that_cannot_be_saved_is_logged_and_saved_with_the_next(
    talk: Conversation, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    talk.turn()
    file = talk.file()
    with monkeypatch.context() as m, file.open("rb"):
        m.setattr(fileio, "REPLACE_RETRY_SECONDS", 0.1)
        talk.turn()
    assert talk.saved() == 1
    assert list(file.parent.iterdir()) == [file]  # no temporary file is left
    warnings = [r for r in caplog.records if "not saved" in r.getMessage()]
    assert len(warnings) == 2  # with the message and after the turn
    for warning in warnings:
        assert warning.levelno == logging.WARNING and not warning.exc_info  # its text would name the file
        assert warning.getMessage() == (
            f"assistant thread {talk.thread.instance}: conversation not saved (PermissionError)"
        )
    talk.turn()  # the session went on
    assert talk.saved() == 3
