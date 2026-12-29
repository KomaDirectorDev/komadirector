"""A conversation is saved with its first message, before the agent answers.

The session runs without an agent process: `HeldAgent` answers in its place, when the test says so.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from komadirector.api import ApiConfig, create_app
from komadirector.api.state import OPENING_HEADER, CoreState
from komadirector.assistant import history, service
from komadirector.assistant.history import ThreadRecord, ThreadStore, new_id, project_references
from komadirector.assistant.service import AssistantThread, _StartTimer
from komadirector.project import store, untitled
from komadirector.settings import config_dir

TOKEN = "test-token"
DEFAULT_WAIT = 10.0


def run_bounded[T](fn: Callable[[], T], what: str, seconds: float = DEFAULT_WAIT) -> T:
    """Run `fn` in a daemon thread with a time limit; fail naming `what` if it does not finish."""
    result: list[T] = []
    error: list[BaseException] = []

    def target() -> None:
        try:
            result.append(fn())
        except BaseException as exc:
            error.append(exc)

    worker = threading.Thread(target=target, name=f"test-wait:{what}", daemon=True)
    worker.start()
    worker.join(seconds)
    assert not worker.is_alive(), f"timed out after {seconds:g}s waiting for {what}"
    if error:
        raise error[0]
    return result[0]


class DaemonRun:
    """Runs a test helper on a daemon thread and joins it with a bounded wait."""

    def __init__(self, fn: Callable[[], None], what: str) -> None:
        self._what = what
        self._error: BaseException | None = None

        def target() -> None:
            try:
                fn()
            except BaseException as exc:
                self._error = exc

        self._thread = threading.Thread(target=target, name=f"test-bg:{what}", daemon=True)
        self._thread.start()

    def join(self, seconds: float = DEFAULT_WAIT) -> None:
        self._thread.join(seconds)
        assert not self._thread.is_alive(), f"timed out after {seconds:g}s waiting for {self._what}"
        if self._error is not None:
            raise self._error


class HeldAgent:
    """Stands in for the agent's connection: a turn ends when `answer` is set, or when it is cancelled."""

    def __init__(self) -> None:
        self.asked = threading.Event()
        self.answer = asyncio.Event()

    async def initialize(self, **_: Any) -> Any:
        return SimpleNamespace(agent_info=None, agent_capabilities=None)

    async def new_session(self, **_: Any) -> Any:
        return SimpleNamespace(session_id="s", config_options=None)

    async def prompt(self, **_: Any) -> Any:
        self.asked.set()
        await self.answer.wait()
        return SimpleNamespace(stop_reason="end_turn")


def until(done: Callable[[], object], what: str, seconds: float = DEFAULT_WAIT) -> None:
    """Wait until `done()` is true."""
    deadline = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < deadline, f"timed out after {seconds:g}s waiting for {what}"
        time.sleep(0.01)


class App:
    """The core with an untitled project open, and a conversation in it once `talk` was called."""

    def __init__(self, client: TestClient, state: CoreState, tmp_path: Path) -> None:
        self.client, self.state, self.tmp_path = client, state, tmp_path
        self.assistant = state.assistant
        self.agent = HeldAgent()
        self.thread_id = new_id()
        self.session: Future[None] | None = None
        state.set_project(untitled.create())
        self.folder = Path(self.project()["folder"])

    def get(self, url: str) -> Any:
        return run_bounded(lambda: self.client.get(url), f"GET {url}")

    def project(self) -> dict[str, Any]:
        r = self.get("/project")
        assert r.status_code == 200, r.text
        view: dict[str, Any] = r.json()
        return view

    def post(self, url: str, body: dict[str, Any] | None = None) -> Any:
        return run_bounded(
            lambda: self.client.post(url, json=body, headers={OPENING_HEADER: self.state.current_opening()}),
            f"POST {url}",
        )

    def portal_call[T](self, fn: Callable[..., T], *args: Any, what: str, seconds: float = DEFAULT_WAIT) -> T:
        assert self.client.portal is not None
        portal = self.client.portal
        return run_bounded(lambda: portal.call(fn, *args), what, seconds=seconds)

    def switch(self, url: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        r = self.post(url, body)
        assert r.status_code == 200, r.text
        view: dict[str, Any] = r.json()
        return view

    def kept(self) -> list[Path]:
        return [Path(p["folder"]) for p in self.get("/project/untitled/kept").json()["projects"]]

    def talk(self) -> None:
        """Start a session on the core's event loop and wait until it takes messages."""
        s = self.assistant
        with s._lock:
            s._thread_instance += 1
            thread = AssistantThread(s._opening, s._thread_instance, prompts=asyncio.Queue())
            s._thread, s._thread_id, s._project = thread, self.thread_id, self.folder

        async def run() -> None:
            thread.loop, thread.task = asyncio.get_running_loop(), asyncio.current_task()
            exited: asyncio.Task[Any] = asyncio.create_task(asyncio.Event().wait())
            unused: Any = None  # the agent's folder and MCP server: only a real agent needs them
            timer = _StartTimer(thread.instance)
            try:
                await s._session(thread, self.agent, exited, unused, unused, timer)
            finally:
                timer.ended()
                exited.cancel()

        assert self.client.portal is not None
        self.session = self.client.portal.start_task_soon(run)
        until(lambda: s.status().state == "ready", "the session to start")

    def say(self, text: str = "private words") -> None:
        """Send a message, which the core accepts, and wait until the agent has it."""
        r = self.post("/assistant/prompt", {"text": text})
        assert r.status_code == 204, r.text
        assert self.agent.asked.wait(DEFAULT_WAIT), "timed out waiting for the agent to receive the message"

    def answer(self) -> None:
        self.portal_call(self.agent.answer.set, what="the agent to finish its turn")
        until(lambda: self.assistant.status().state == "ready", "the turn to end")

    def saved(self, folder: Path | None = None) -> ThreadRecord | None:
        return ThreadStore(config_dir()).get(folder or self.folder, self.thread_id)


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[App]:
    state = CoreState()
    core = create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state)
    client = TestClient(core, headers={"Authorization": f"Bearer {TOKEN}"})
    run_bounded(client.__enter__, "TestClient startup")
    app = App(client, state, tmp_path)
    try:
        yield app
    finally:
        # Whether the test passed or not: the agent lets go, and the app does not wait long if it cannot.
        monkeypatch.setattr(service, "SHUTDOWN_GRACE_SEC", 0.1)
        try:
            app.portal_call(app.agent.answer.set, what="releasing the agent in teardown")
        finally:
            run_bounded(lambda: client.__exit__(None, None, None), "TestClient shutdown", seconds=15.0)


class Disk:
    """Refuses or holds what the conversation store writes."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.full = False
        self.hold: threading.Event | None = None
        self.holding = threading.Event()
        real = ThreadStore.save

        def save(store: ThreadStore, project: Path, record: ThreadRecord) -> None:
            hold, self.hold = self.hold, None
            if hold is not None:
                self.holding.set()
                hold.wait(10)
            if self.full:
                raise OSError(28, "No space left on device")
            real(store, project, record)

        monkeypatch.setattr(ThreadStore, "save", save)


@pytest.fixture
def disk(monkeypatch: pytest.MonkeyPatch) -> Disk:
    return Disk(monkeypatch)


# ------------------------------------------------------------------ points 1 and 2


def test_the_first_message_is_saved_before_the_agent_answers(app: App) -> None:
    app.talk()
    assert app.saved() is None, "a start without a message is no conversation"
    assert app.project()["hasContent"] is False

    app.say()
    early = app.saved()
    assert early is not None, "a crash now would lose the message"
    assert [(e["kind"], e["text"]) for e in early.entries] == [("user", "private words")]

    app.assistant._new("agent", text="an answer")
    app.answer()
    until(lambda: (r := app.saved()) is not None and len(r.entries) == 2, "the turn was not saved")
    after = app.saved()
    assert after is not None and after.messages == 1
    assert [e["id"] for e in after.entries] == [e.id for e in app.assistant.status().entries]
    assert len(ThreadStore(config_dir()).list(app.folder)) == 1


def test_leaving_in_the_first_answer_and_new_after_reopening_keeps_the_project(app: App) -> None:
    app.talk()
    app.say()
    app.switch("/project/create", {"folder": str(app.tmp_path / "other")})
    assert app.session is not None and not app.session.done(), "the agent is still ending"
    assert app.switch("/project/open", {"folder": str(app.folder)})["hasContent"] is True
    assert app.post("/project/close").status_code == 409  # asks first
    app.switch("/project/untitled", {})
    assert app.folder.is_dir()
    assert app.folder in app.kept()


def test_a_message_that_cannot_be_saved_reaches_the_agent_and_protects_the_project(
    app: App, disk: Disk, caplog: pytest.LogCaptureFixture
) -> None:
    app.talk()
    disk.full = True
    app.say()  # accepted, and the agent works on it
    assert app.saved() is None
    messages = [r.getMessage() for r in caplog.records if "not saved" in r.getMessage()]
    assert messages and not any("private" in m or str(app.folder) in m for m in messages)

    app.switch("/project/create", {"folder": str(app.tmp_path / "other")})
    assert app.folder in app.kept()
    assert app.switch("/project/open", {"folder": str(app.folder)})["hasContent"] is True
    assert app.project()["hasContent"] is True
    app.switch("/project/untitled", {})
    assert app.folder.is_dir()

    disk.full = False  # the last try, when the session has ended
    app.portal_call(app.agent.answer.set, what="the agent to end its turn")
    until(lambda: app.saved() is not None, "the conversation to be tried again")
    until(lambda: not app.assistant.holds_unsaved(app.folder), "unsaved mark to clear")


def test_a_failed_save_is_made_up_for_after_the_turn(app: App, disk: Disk) -> None:
    app.talk()
    disk.full = True
    app.say()
    assert app.assistant.holds_unsaved(app.folder)
    disk.full = False
    app.answer()
    until(lambda: app.saved() is not None, "the turn was not saved")
    until(lambda: not app.assistant.holds_unsaved(app.folder), "still counted as not saved")


def test_a_slow_first_save_does_not_replace_the_finished_turn(app: App, disk: Disk) -> None:
    app.talk()
    disk.hold = release = threading.Event()
    sender = DaemonRun(app.say, "the sender thread to finish")
    try:
        assert disk.holding.wait(DEFAULT_WAIT), "timed out waiting for the first save to be held"
        assert app.agent.asked.wait(DEFAULT_WAIT), "a slow save must not hold up the agent"
        app.assistant._new("agent", text="an answer")
        app.portal_call(app.agent.answer.set, what="releasing the agent to finish the turn")
        time.sleep(0.2)  # the turn ends and comes to its own save
    finally:
        release.set()
        sender.join()
    until(lambda: app.assistant.status().state == "ready", "the turn to end")
    until(lambda: (r := app.saved()) is not None and len(r.entries) == 2, "the answer to be saved")
    time.sleep(0.1)
    record = app.saved()
    assert record is not None and len(record.entries) == 2


# ------------------------------------------------------------------ the same cause elsewhere


@pytest.mark.parametrize("way", ["stop", "switch"])
def test_what_the_agent_said_is_saved_without_waiting_for_it_to_end(app: App, way: str) -> None:
    app.talk()
    app.say()
    app.assistant._new("agent", text="half an ans")
    if way == "stop":
        assert app.post("/assistant/stop").status_code == 202
    else:
        app.switch("/project/create", {"folder": str(app.tmp_path / "other")})
    until(lambda: (r := app.saved()) is not None and len(r.entries) == 2, "not saved", seconds=3)
    assert app.session is not None and not app.session.done(), "the agent is still ending"


def test_save_as_in_the_first_answer_takes_the_conversation_along(app: App) -> None:
    app.talk()
    app.say()
    target = app.tmp_path / "target"
    app.switch("/project/save-as", {"folder": str(app.folder), "target": str(target)})
    assert app.saved(target) is not None
    assert app.saved() is None
    app.assistant._new("agent", text="an answer")
    app.answer()
    until(lambda: (r := app.saved(target)) is not None and len(r.entries) == 2, "the turn was not saved")


def test_save_as_while_the_first_message_is_written(app: App, disk: Disk) -> None:
    app.talk()
    disk.hold = release = threading.Event()
    sender = DaemonRun(app.say, "the sender thread to finish")
    target = app.tmp_path / "target"
    try:
        assert disk.holding.wait(DEFAULT_WAIT), "timed out waiting for the first save to be held"
        app.switch("/project/save-as", {"folder": str(app.folder), "target": str(target)})
        assert app.saved(target) is None
        assert app.assistant.holds_unsaved(target)
    finally:
        release.set()
        sender.join()
    assert app.saved(target) is not None, "a crash now would leave the message with the original"


# ------------------------------------------------------------------ point 3


def elsewhere(project: str, key: str = "0" * 32, **fields: Any) -> Path:
    """A conversation about `project` as an app-data folder that was moved here holds it."""
    record = ThreadRecord(
        id=new_id(), title='"project": "x"', created=1, updated=1, messages=1, project=project, **fields
    )
    file = config_dir() / history.THREADS_DIR / key / f"{record.id}.json"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps(record.model_dump(mode="json", by_alias=True)), encoding="utf-8")
    return file


def launch(tmp_path: Path) -> None:
    """Launch with a last saved project, so every empty untitled folder is there to be cleaned up."""
    last = tmp_path / "last"
    if not last.exists():
        store.create(last)
    assert untitled.open_on_launch(last).folder == last


@pytest.mark.parametrize("old", ["D:\\Old data\\untitled\\{}", "/home/me/.config/untitled/{}", "C:\\x\\{}\\"])
def test_launch_keeps_an_untitled_folder_a_moved_conversation_names(tmp_path: Path, old: str) -> None:
    named, empty = untitled.create().folder, untitled.create().folder
    file = elsewhere(old.format(named.name.upper()))
    launch(tmp_path)
    assert named.is_dir() and file.is_file()
    assert not empty.exists(), "an empty one nothing refers to is still cleaned up"


def test_new_keeps_an_untitled_folder_a_moved_conversation_names(app: App) -> None:
    """The launch opens the kept folder when there is no Recent project: New then leaves it."""
    elsewhere(f"D:\\old\\untitled\\{app.folder.name}")
    app.switch("/project/untitled", {})
    assert app.folder.is_dir()


def test_launch_keeps_untitled_folders_when_a_conversation_does_not_say_whose_it_is(tmp_path: Path) -> None:
    empty = untitled.create().folder
    file = elsewhere("D:\\old\\untitled\\another")
    launch(tmp_path)
    assert not empty.exists()
    empty = untitled.create().folder
    file.write_text('{"id": "x", "title": "cut off he', encoding="utf-8")
    launch(tmp_path)
    assert empty.is_dir()


def test_a_damaged_conversation_still_names_its_project(tmp_path: Path) -> None:
    named, empty = untitled.create().folder, untitled.create().folder
    file = elsewhere(f"D:\\old\\untitled\\{named.name}", entries=[{"kind": "user", "text": "hi"}])
    file.write_bytes(file.read_bytes()[:-20] + b"\xff")
    launch(tmp_path)
    assert named.is_dir()
    assert not empty.exists()


def test_a_conversation_without_a_message_at_the_present_path_keeps_nothing(tmp_path: Path) -> None:
    empty = untitled.create().folder
    record = ThreadRecord(id=new_id(), title="t", created=1, updated=1, project=str(empty))
    ThreadStore(config_dir()).save(empty, record)
    launch(tmp_path)
    assert not empty.exists()


def test_launch_reads_the_conversations_once_and_only_to_remove_a_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[Path] = []

    def counted(root: Path) -> history.ProjectReferences:
        reads.append(root)
        return project_references(root)

    monkeypatch.setattr(untitled, "project_references", counted)
    launch(tmp_path)
    assert not reads
    folders = [untitled.create().folder for _ in range(3)]
    launch(tmp_path)
    assert len(reads) == 1
    assert not any(f.exists() for f in folders)


def test_one_readable_file_per_folder_is_enough(monkeypatch: pytest.MonkeyPatch) -> None:
    for _ in range(5):
        elsewhere("D:\\old\\untitled\\a")
    opened: list[Path] = []
    real = history._project_name

    def counted(file: Path) -> str | None:
        opened.append(file)
        return real(file)

    monkeypatch.setattr(history, "_project_name", counted)
    found = project_references(config_dir())
    assert found.complete and set(found.names) == {"a"}
    assert len(opened) == 1


# ------------------------------------------------------------------ point 6


def test_bounded_wait_times_out_naming_what_it_waited_for() -> None:
    held = threading.Event()
    try:
        with pytest.raises(AssertionError, match="a held disk write"):
            run_bounded(held.wait, "a held disk write", seconds=0.05)
    finally:
        held.set()


def test_daemon_run_times_out_naming_what_it_waited_for() -> None:
    held = threading.Event()

    def wait_held() -> None:
        held.wait(DEFAULT_WAIT)

    worker = DaemonRun(wait_held, "a held sender")
    assert worker._thread.daemon is True
    try:
        with pytest.raises(AssertionError, match="a held sender"):
            worker.join(0.05)
    finally:
        held.set()
        worker.join()
