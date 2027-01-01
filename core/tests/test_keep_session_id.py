"""A conversation's file keeps the agent session it belongs to, however the agent ended (point 1).

Each test has a conversation with the scripted agent, ends the agent in one way, and continues: the
agent must be asked to load the same session. The agent writes down which sessions it was asked for.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any

import pytest
from agent_wait import step_in, wait_for_agent
from direct_python import PYTHON
from fastapi.testclient import TestClient

from komadirector.api import ApiConfig, create_app
from komadirector.api.state import OPENING_HEADER, CoreState, ProjectChangedError
from komadirector.assistant import service
from komadirector.assistant.history import ThreadRecord, ThreadStore

TOKEN = "test-token"
FAKE_AGENT = [PYTHON, str(Path(__file__).with_name("fake_acp_agent.py").resolve())]
OTHER_AGENT = [FAKE_AGENT[0], "-X", "utf8", *FAKE_AGENT[1:]]
WAIT = 30.0


def until(done: Callable[[], object], what: str, seconds: float = WAIT) -> None:
    """Wait until `done()` is truthy, failing after `seconds`."""
    deadline = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < deadline, what
        time.sleep(0.02)


class App:
    """One launch of the core with the scripted agent; `folder` is the open project."""

    def __init__(self, client: TestClient, state: CoreState, control: Path, config: Path) -> None:
        self.client, self.state, self.control = client, state, control
        self.store = ThreadStore(config)
        self.folder = Path()

    def post(self, url: str, body: dict[str, Any] | None = None, status: int = 200) -> Any:
        r = self.client.post(url, json=body, headers={OPENING_HEADER: self.state.current_opening()})
        assert r.status_code == status, r.text
        return r.json() if r.content else None

    def open(self, folder: Path, *, create: bool = False) -> None:
        self.post("/project/create" if create else "/project/open", {"folder": str(folder)})
        self.folder = folder

    def status(self) -> dict[str, Any]:
        view: dict[str, Any] = self.client.get("/assistant").json()
        return view

    def wait(self, *states: str) -> None:
        self._wait_for(f"agent that is {' or '.join(states)}", lambda s: s["state"] in states)

    def _wait_for(self, what: str, done: Callable[[dict[str, Any]], bool]) -> None:
        step = step_in(self.state.assistant)
        wait_for_agent(self.status, what, done, lambda took: took >= WAIT, step, pause=0.02)

    def start(
        self, resume: str | None = None, command: list[str] = FAKE_AGENT, cwd: Path | None = None
    ) -> None:
        body: dict[str, Any] = {"command": command}
        if resume is not None:
            body["resume"] = resume
        if cwd is not None:
            body["cwd"] = str(cwd)
        self.post("/assistant/start", body)

    def say(self, text: str) -> None:
        self.post("/assistant/prompt", {"text": text}, status=204)

    def turn(self, text: str) -> str:
        """Send a message and return the agent's reply to it."""

        def replies() -> list[str]:
            return [str(e["text"]) for e in self.status()["entries"] if e["kind"] == "agent"]

        before = len(replies())
        self.say(text)
        self._wait_for("reply", lambda s: s["state"] == "ready" and len(replies()) > before)
        return replies()[-1]

    def stop(self) -> None:
        self.post("/assistant/stop", status=202)
        self.wait("stopped", "error")

    def talk(self) -> tuple[str, str]:
        """Have a conversation; its thread id and the agent's session id. The agent still runs."""
        self.start()
        self.wait("ready")
        session = self.turn("session").removeprefix("session: ")
        return str(self.status()["threadId"]), session

    def settled(self) -> None:
        """Wait until every thread that ended was saved."""
        service = self.state.assistant
        until(lambda: not service._cleanups and not service._retiring, "the ended thread was not settled")

    def record(self, thread_id: str) -> ThreadRecord:
        record = self.store.get(self.folder, thread_id)
        assert record is not None
        return record

    def loads(self) -> list[str]:
        """The sessions agents were asked to load, in order."""
        file = self.control / "loads.txt"
        return file.read_text(encoding="utf-8").split() if file.exists() else []

    def refuse(self, then: str) -> None:
        (self.control / "refuse-load").write_text(then, encoding="utf-8")

    def allow(self) -> None:
        (self.control / "refuse-load").unlink()

    def hold(self) -> None:
        """Hold the next agent back in its first answer, so that a Continue stays in its start."""
        (self.control / "held-agent").unlink(missing_ok=True)
        (self.control / "hold-agent").touch()

    def held(self) -> None:
        until((self.control / "held-agent").exists, "the agent was not held")

    def release(self) -> None:
        (self.control / "hold-agent").unlink(missing_ok=True)

    def hold_load(self) -> None:
        """Hold the next agent back once it was asked to load a session."""
        (self.control / "hold-load").touch()

    def held_load(self) -> None:
        until((self.control / "held-load").exists, "the agent was not held in the load")

    def release_load_once_ended(self) -> threading.Thread:
        """Let the held agent answer only after the current thread was stopped or retired."""
        thread = self.state.assistant._thread

        def release() -> None:
            try:
                until(lambda: thread.stopping or thread.retired, "the thread was not ended")
            finally:
                (self.control / "hold-load").unlink(missing_ok=True)

        releaser = threading.Thread(target=release, daemon=True)
        releaser.start()
        return releaser

    def notices(self) -> list[str]:
        return [str(e["title"]) for e in self.status()["entries"] if e["kind"] == "notice"]

    def fails(self, thread_id: str, how: str) -> None:
        """Continue with an agent that fails in its start in the way `how` names."""
        self.refuse(how)
        self.start(resume=thread_id)
        self.wait("error")
        self.settled()

    def continues(self, thread_id: str, session: str) -> None:
        """Continue: the agent must be asked for exactly `session`, and run it."""
        self.settled()
        assert self.record(thread_id).session_id == session, "the file lost the session"
        before = self.loads()
        self.start(resume=thread_id)
        self.wait("ready")
        assert self.loads() == [*before, session]
        assert self.turn("session") == f"session: {session}"


Launch = Callable[[], AbstractContextManager[App]]


@pytest.fixture
def launch(tmp_path: Path, isolated_config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Launch:
    """Return a function that gives a context manager for one launch of the core."""
    control = tmp_path / "control"
    control.mkdir()
    monkeypatch.setenv("KOMADIRECTOR_TEST_LOADS", str(control))
    monkeypatch.setenv("KOMADIRECTOR_TEST_RECORD", str(control))

    @contextmanager
    def run() -> Iterator[App]:
        state = CoreState()
        api = create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state)
        with TestClient(api, headers={"Authorization": f"Bearer {TOKEN}"}) as client:
            state.assistant.base_url = "http://127.0.0.1:1"
            app = App(client, state, control, isolated_config_dir)
            try:
                yield app
            finally:
                app.release()

    return run


@pytest.fixture
def app(launch: Launch, tmp_path: Path) -> Iterator[App]:
    """A running core with a new project open."""
    with launch() as running:
        running.open(tmp_path / "project", create=True)
        yield running


def test_agent_that_ends_by_itself_in_a_turn(app: App) -> None:
    """The agent's process ends in the middle of a turn (a crash)."""
    thread, session = app.talk()
    app.say("exit")
    app.wait("error")
    app.continues(thread, session)


def test_agent_that_ends_by_itself_between_turns(app: App) -> None:
    """The agent's process ends while nobody waits for it."""
    thread, session = app.talk()
    app.say("exitsoon")
    app.wait("error")
    app.continues(thread, session)


def test_stop(app: App) -> None:
    """Stop of a ready agent, then Stop in the middle of a turn."""
    thread, session = app.talk()
    app.stop()
    app.continues(thread, session)
    app.say("wait")
    app.wait("busy")
    app.stop()
    app.continues(thread, session)


def test_stop_while_continue_starts(app: App) -> None:
    """Stop before the agent has confirmed the session: the file keeps the old one."""
    thread, session = app.talk()
    app.stop()
    app.settled()
    app.hold()
    app.start(resume=thread)
    app.held()
    app.post("/assistant/stop", status=202)
    app.release()
    app.wait("stopped", "error")
    app.continues(thread, session)


def test_stopped_start_keeps_the_folder_of_the_session(app: App, tmp_path: Path) -> None:
    """A Continue started in another folder and stopped: the file keeps the folder of its session."""
    thread, session = app.talk()
    app.stop()
    app.settled()
    folder = app.record(thread).agent_folder
    other = app.store.agent_folder(tmp_path / "other")
    assert folder is not None and app.store.agent_folder_key(other) not in (None, folder)
    app.hold()
    app.start(resume=thread, cwd=other)
    app.held()
    app.post("/assistant/stop", status=202)
    app.release()
    app.wait("stopped", "error")
    app.settled()
    assert app.record(thread).agent_folder == folder
    app.continues(thread, session)


def test_project_switch_while_ready_and_while_continue_starts(app: App, tmp_path: Path) -> None:
    """Another project is opened while the agent is ready, then while a Continue starts."""
    project = app.folder
    thread, session = app.talk()
    app.open(tmp_path / "other", create=True)
    app.open(project)
    app.settled()
    assert app.record(thread).session_id == session
    app.hold()
    app.start(resume=thread)
    app.held()
    app.post("/project/open", {"folder": str(tmp_path / "other")})
    app.release()
    app.open(project)
    app.continues(thread, session)


def test_quit_while_ready_and_while_continue_starts(launch: Launch, tmp_path: Path) -> None:
    """The app quits while the agent is ready, then while a Continue starts."""
    project = tmp_path / "project"
    with launch() as first:
        first.open(project, create=True)
        thread, session = first.talk()
    with launch() as second:
        second.open(project)
        assert second.record(thread).session_id == session
        second.hold()
        second.start(resume=thread)
        second.held()
    second.release()
    with launch() as third:
        third.open(project)
        third.continues(thread, session)


def test_refused_session_is_replaced_once_the_new_one_runs(app: App) -> None:
    """The agent refuses the session: a new one starts, says so, and is what the file keeps."""
    thread, session = app.talk()
    app.stop()
    app.settled()
    app.refuse("new")
    app.start(resume=thread)
    app.wait("ready")
    assert app.loads() == [session]
    assert app.notices()[-1] == "The agent could not reload this thread"
    fresh = app.turn("session").removeprefix("session: ")
    assert fresh != session
    # The new session is confirmed: neither its agent's end nor one failed load later loses it.
    app.say("exit")
    app.wait("error")
    app.settled()
    app.fails(thread, "crash")
    app.allow()
    app.continues(thread, fresh)


@pytest.mark.parametrize("how", ["crash", "exit", "broken"])
def test_second_failed_load_in_a_row_drops_the_session(app: App, how: str) -> None:
    """One failed Continue keeps the session; after the second the third starts without memory."""
    thread, session = app.talk()
    app.stop()
    app.settled()
    app.fails(thread, how)
    assert app.record(thread).session_id == session
    app.fails(thread, how)
    assert app.record(thread).session_id is None
    assert app.loads() == [session, session]
    app.start(resume=thread)
    app.wait("ready")
    assert app.loads() == [session, session]
    assert app.notices()[-1] == "A new session"
    assert app.turn("hello") == "Hello"


def test_agent_that_hangs_in_the_load_counts(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """An agent that never answers the load is a failed load too: kept once, dropped the second time."""
    thread, session = app.talk()
    app.stop()
    app.settled()
    limit = service.STARTUP_TIMEOUT
    for kept in (session, None):
        app.refuse("hang")
        app.hold()
        app.start(resume=thread)
        app.held()
        monkeypatch.setattr(service, "STARTUP_TIMEOUT", 1.0)  # only for the load: the start is under way
        app.release()
        app.wait("error")
        app.settled()
        monkeypatch.setattr(service, "STARTUP_TIMEOUT", limit)
        assert app.record(thread).session_id == kept
    assert app.loads() == [session, session]


def test_confirmed_session_clears_the_count(app: App) -> None:
    """Two failed loads with a working Continue between them are not two in a row."""
    thread, session = app.talk()
    app.stop()
    app.settled()
    for _ in range(2):
        app.fails(thread, "crash")
        app.allow()
        app.continues(thread, session)
        app.stop()
        app.settled()


def test_failed_loads_count_for_each_conversation(app: App) -> None:
    """Two conversations that fail in turn each get their second try."""
    first, first_session = app.talk()
    app.stop()
    second, second_session = app.talk()
    app.stop()
    app.settled()
    app.fails(first, "crash")
    app.fails(second, "crash")
    assert app.record(first).session_id == first_session
    assert app.record(second).session_id == second_session
    app.fails(first, "crash")
    assert app.record(first).session_id is None
    app.allow()
    app.continues(second, second_session)


@pytest.mark.parametrize("end", ["stop", "switch"])
def test_stop_or_switch_during_the_load_does_not_count(app: App, tmp_path: Path, end: str) -> None:
    """The user ends the start and only then the agent fails: a later failed load is the first one."""
    project = app.folder
    thread, session = app.talk()
    app.stop()
    app.settled()
    app.refuse("broken")
    app.hold_load()
    app.start(resume=thread)
    app.held_load()
    releaser = app.release_load_once_ended()
    if end == "stop":
        app.stop()
    else:
        app.open(tmp_path / "other", create=True)
        app.open(project)
    releaser.join(WAIT)
    app.settled()
    app.fails(thread, "broken")
    app.allow()
    app.continues(thread, session)


def test_quit_during_the_load_does_not_count(launch: Launch, tmp_path: Path) -> None:
    """The app quits and only then the agent fails: that is no failed load."""
    project = tmp_path / "project"
    with launch() as app:
        app.open(project, create=True)
        thread, session = app.talk()
        app.stop()
        app.settled()
        app.refuse("broken")
        app.hold_load()
        app.start(resume=thread)
        app.held_load()
        releaser = app.release_load_once_ended()
    releaser.join(WAIT)
    # The count is in memory only, so a new launch cannot show it.
    assert app.state.assistant._failed_loads == {}
    assert app.record(thread).session_id == session


@pytest.mark.parametrize("how", ["login", "login-late"])
def test_agent_that_needs_a_login_keeps_the_session(app: App, how: str) -> None:
    """A login that is missing says nothing about the session: after it, the session is loaded."""
    thread, session = app.talk()
    app.stop()
    app.settled()
    for _ in range(2):  # it never counts, however often
        app.fails(thread, how)
    app.allow()
    app.continues(thread, session)


def test_other_agent_never_gets_the_session(app: App) -> None:
    """Another command is not asked for the session; stopped in its start, it does not take it over."""
    thread, session = app.talk()
    app.stop()
    app.settled()
    before = app.record(thread)
    app.hold()
    app.start(resume=thread, command=OTHER_AGENT)
    app.held()
    app.post("/assistant/stop", status=202)
    app.release()
    app.wait("stopped", "error")
    app.settled()
    kept = app.record(thread)
    assert (kept.command, kept.session_id, kept.agent, kept.agent_folder) == (
        FAKE_AGENT,
        session,
        before.agent,
        before.agent_folder,
    )
    # The status names the command the conversation belongs to, not the one that was stopped.
    assert app.status()["command"] == FAKE_AGENT
    # Started again, it still is not asked for it, and once it runs the file has its own session.
    app.start(resume=thread, command=OTHER_AGENT)
    app.wait("ready")
    assert app.loads() == []
    own = app.turn("session").removeprefix("session: ")
    assert own != session
    app.stop()
    app.settled()
    kept = app.record(thread)
    assert (kept.command, kept.session_id) == (OTHER_AGENT, own)
    assert app.status()["command"] == OTHER_AGENT


# ------------------------------------------- the conversation on screen, continued by the next message


def refuse_saves(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the disk refuse every conversation file until `monkeypatch` is undone."""

    def save(store: ThreadStore, project: Path, record: ThreadRecord) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(ThreadStore, "save", save)


def said(view: dict[str, Any]) -> list[str]:
    """What the user said in the conversation on screen."""
    return [str(e["text"]) for e in view["entries"] if e["kind"] == "user"]


@pytest.mark.parametrize("saved_once", [False, True])
def test_unsaved_conversation_on_screen_continues_whole(app: App, saved_once: bool) -> None:
    """The disk refused its last messages (or all): it continues as shown, and is kept once."""
    with pytest.MonkeyPatch.context() as disk:
        if not saved_once:
            refuse_saves(disk)
        thread, session = app.talk()
        if saved_once:
            refuse_saves(disk)
        app.turn("hello")
        app.say("exit")
        app.wait("error")
        app.settled()
        assert app.state.assistant.holds_unsaved(app.folder)
        shown = app.status()
        app.start(resume=thread)
        app.wait("ready")
        assert app.loads() == [session]
        assert app.status()["entries"] == shown["entries"]
        assert app.state.assistant.holds_unsaved(app.folder)
    assert app.turn("session") == f"session: {session}"
    app.stop()
    app.settled()
    assert not app.state.assistant.holds_unsaved(app.folder)
    app.state.assistant.flush_unsaved()
    assert [t.id for t in app.store.list(app.folder)] == [thread]
    assert app.record(thread).session_id == session
    assert app.record(thread).messages == 4


def test_failed_start_keeps_an_unsaved_conversation(app: App) -> None:
    """A Continue that fails, twice, loses no message of a conversation the disk never took."""
    with pytest.MonkeyPatch.context() as disk:
        refuse_saves(disk)
        thread, session = app.talk()
        app.stop()
        app.settled()
        app.post("/assistant/start", {"command": ["no-such-agent-command"], "resume": thread}, status=409)
        assert app.status()["threadId"] == thread
        assert said(app.status()) == ["session"]
        app.fails(thread, "crash")
        app.fails(thread, "crash")
        assert said(app.status()) == ["session"]
        app.allow()
        app.start(resume=thread)
        app.wait("ready")
        assert app.loads() == [session, session], "the second failure in a row drops the session"
        assert said(app.status()) == ["session"]
    app.stop()
    app.settled()
    assert [t.id for t in app.store.list(app.folder)] == [thread]


def test_conversation_without_a_project_continues(launch: Launch) -> None:
    """With no project open nothing is saved; the conversation on screen still goes on."""
    with launch() as app:
        thread, session = app.talk()
        app.say("exit")
        app.wait("error")
        app.settled()
        app.start(resume=thread)
        app.wait("ready")
        assert app.loads() == [session]
        assert said(app.status()) == ["session", "exit"]
        assert app.turn("session") == f"session: {session}"


def test_unsaved_conversation_of_another_opening_is_not_continued(app: App, tmp_path: Path) -> None:
    """What only the last opening's screen had is not offered in another project, nor without one."""
    with pytest.MonkeyPatch.context() as disk:
        refuse_saves(disk)
        thread, _ = app.talk()
        app.stop()
        app.settled()
        app.open(tmp_path / "other", create=True)
        app.post("/assistant/start", {"command": FAKE_AGENT, "resume": thread}, status=409)
        app.post("/project/close", status=204)
        app.post("/assistant/start", {"command": FAKE_AGENT, "resume": thread}, status=409)
        assert app.loads() == []


def test_newer_file_wins_over_the_screen(app: App) -> None:
    """Another app has continued the conversation since: its newer file is what goes on."""
    thread, session = app.talk()
    app.stop()
    app.settled()
    record = app.record(thread)
    more = {**record.entries[0], "id": "e900", "text": "said in the other app"}
    app.store.save(
        app.folder,
        record.model_copy(update={"updated": record.updated + 60, "entries": [*record.entries, more]}),
    )
    app.start(resume=thread)
    app.wait("ready")
    assert said(app.status()) == ["session", "said in the other app"]
    assert app.loads() == [session]


def test_stop_then_continue_gives_nothing_back(app: App) -> None:
    """The next start has its own token; Always allow and the grants of the stopped agent stay gone."""
    thread, _ = app.talk()
    assistant = app.state.assistant
    old = assistant._thread.token
    with assistant._lock:
        assistant._always_tools.add("set_prompt")
    app.stop()
    app.settled()
    app.start(resume=thread)
    app.wait("ready")
    assert assistant._thread.token not in (None, old)
    assert not assistant._always_tools and not assistant._always and not assistant._grants
    assert app.status()["mode"] == "manual"


@pytest.mark.parametrize("change", ["open and close", "another thread"])
def test_start_of_a_conversation_no_longer_on_screen_is_refused(
    launch: Launch, tmp_path: Path, change: str
) -> None:
    """The screen changed between a start's check and its commit, in the same opening by name."""
    with launch() as app:
        thread, _ = app.talk()
        app.stop()
        app.settled()
        assistant = app.state.assistant
        resume, from_ended = assistant.to_continue(None, thread, "none")
        assert resume is not None and from_ended
        folder = app.store.agent_folder(None)
        plan = assistant.prepare_start(
            FAKE_AGENT, folder, resume=resume, opening="none", from_ended=from_ended
        )
        if change == "open and close":
            app.open(tmp_path / "project", create=True)
            app.post("/project/close", status=204)
        else:
            app.start()
            app.wait("ready")
            app.stop()
        app.settled()
        before = app.status()
        with pytest.raises(ProjectChangedError):
            assistant.commit_start(plan, asyncio.new_event_loop())
        assert app.status() == before


@pytest.mark.parametrize("damaged", ["while the agent runs", "after Stop"])
def test_damaged_file_is_kept_and_the_conversation_goes_on(app: App, damaged: str) -> None:
    """A file that cannot be read is never replaced: the conversation goes on under one other id."""
    thread, session = app.talk()
    file = app.store._file(app.folder, thread)
    if damaged == "after Stop":
        app.stop()
        app.settled()
    file.write_bytes(b"\xff{damaged")
    if damaged == "while the agent runs":
        app.stop()
        app.settled()
    copies = [t.id for t in app.store.list(app.folder)]
    assert len(copies) == (1 if damaged == "while the agent runs" else 0)
    app.start(resume=thread)
    app.wait("ready")
    assert app.loads() == [session]
    assert app.turn("session") == f"session: {session}"
    going_on = str(app.status()["threadId"])
    assert going_on != thread
    app.stop()
    app.continues(going_on, session)
    app.stop()
    app.settled()
    assert file.read_bytes() == b"\xff{damaged"
    assert [t.id for t in app.store.list(app.folder)] == (copies or [going_on])
    assert app.record(going_on).messages == 3
