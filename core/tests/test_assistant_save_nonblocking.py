"""Tests points 3 and 4: non-blocking conversation saves and deleted conversations staying gone.

Point 3: While a conversation is being written (at session start or end of turn), the core answers
unrelated requests and Stop at once (202, authority revoked immediately); writes of one conversation
stay serialized in order (one write at a time, older never replaces newer); switches, Save as, quit
and session end still wait for the last write.

Point 4: Deleting a conversation holds against any late retry (`_save_retired`, `retry_unsaved`,
`flush_unsaved`), deletes nothing else, and keeps a conversation continued under the same id.
"""

from __future__ import annotations

import asyncio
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
from komadirector.assistant import service
from komadirector.assistant.history import ThreadRecord, ThreadStore, new_id
from komadirector.assistant.service import AssistantThread, Authorization, _StartTimer
from komadirector.project import untitled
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


def until(done: Callable[[], object], what: str, seconds: float = DEFAULT_WAIT) -> None:
    """Wait until `done()` is truthy, failing after `seconds`."""
    deadline = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < deadline, f"timed out after {seconds:g}s waiting for {what}"
        time.sleep(0.01)


class HeldAgent:
    """Stands in for the agent's connection: each turn ends when `answer` is set or cancelled."""

    def __init__(self, session_id: str = "acp-session-1") -> None:
        self.session_id = session_id
        self.asked = threading.Event()
        self.answer = asyncio.Event()

    async def initialize(self, **_: Any) -> Any:
        return SimpleNamespace(agent_info=None, agent_capabilities=None)

    async def new_session(self, **_: Any) -> Any:
        return SimpleNamespace(session_id=self.session_id, config_options=None)

    async def prompt(self, **_: Any) -> Any:
        self.asked.set()
        await self.answer.wait()
        return SimpleNamespace(stop_reason="end_turn")


class Disk:
    """Controls `ThreadStore.save` with queued holds, failure injection, and recorded write order."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.full = False
        self._lock = threading.Lock()
        self._holds: list[tuple[Callable[[ThreadRecord], bool], threading.Event, threading.Event]] = []
        self.writes: list[tuple[str, int]] = []
        self.active_writes = 0
        self.max_concurrent = 0
        real = ThreadStore.save

        def save(store_self: ThreadStore, project: Path, record: ThreadRecord) -> None:
            matched: tuple[threading.Event, threading.Event] | None = None
            with self._lock:
                self.active_writes += 1
                self.max_concurrent = max(self.max_concurrent, self.active_writes)
                for idx, (pred, entered, release) in enumerate(self._holds):
                    if pred(record):
                        self._holds.pop(idx)
                        matched = (entered, release)
                        break
            try:
                if matched is not None:
                    entered, release = matched
                    entered.set()
                    assert release.wait(30.0), "timed out waiting for test to release held write"
                if self.full:
                    raise OSError(28, "No space left on device")
                real(store_self, project, record)
                with self._lock:
                    self.writes.append((record.id, len(record.entries)))
            finally:
                with self._lock:
                    self.active_writes -= 1

        monkeypatch.setattr(ThreadStore, "save", save)

    def hold_next(
        self, predicate: Callable[[ThreadRecord], bool] = lambda _: True
    ) -> tuple[threading.Event, threading.Event]:
        """Hold the next `ThreadStore.save` matching `predicate`; returns `(entered, release)`."""
        entered = threading.Event()
        release = threading.Event()
        with self._lock:
            self._holds.append((predicate, entered, release))
        return entered, release


class App:
    """Core app with an untitled project and bounded helpers for held sessions."""

    def __init__(self, client: TestClient, state: CoreState, tmp_path: Path) -> None:
        self.client, self.state, self.tmp_path = client, state, tmp_path
        self.assistant = state.assistant
        self.agents: list[HeldAgent] = []
        self.sessions: list[Future[None]] = []
        state.set_project(untitled.create())
        self.folder = Path(self.get("/project").json()["folder"])
        self.thread_store = ThreadStore(config_dir())

    def get(self, url: str, *, seconds: float = DEFAULT_WAIT) -> Any:
        return run_bounded(lambda: self.client.get(url), f"GET {url}", seconds=seconds)

    def post(self, url: str, body: dict[str, Any] | None = None, *, seconds: float = DEFAULT_WAIT) -> Any:
        return run_bounded(
            lambda: self.client.post(url, json=body, headers={OPENING_HEADER: self.state.current_opening()}),
            f"POST {url}",
            seconds=seconds,
        )

    def delete(self, url: str, *, seconds: float = DEFAULT_WAIT) -> Any:
        return run_bounded(
            lambda: self.client.delete(url, headers={OPENING_HEADER: self.state.current_opening()}),
            f"DELETE {url}",
            seconds=seconds,
        )

    def portal_call(
        self, fn: Callable[..., Any], *args: Any, what: str, seconds: float = DEFAULT_WAIT
    ) -> Any:
        assert self.client.portal is not None
        portal = self.client.portal
        return run_bounded(lambda: portal.call(fn, *args), what, seconds=seconds)

    def switch(self, url: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        r = self.post(url, body)
        assert r.status_code == 200, r.text
        view: dict[str, Any] = r.json()
        return view

    def start_session(
        self,
        *,
        thread_id: str | None = None,
        folder: Path | None = None,
        resume_record: ThreadRecord | None = None,
        wait_ready: bool = True,
    ) -> tuple[AssistantThread, HeldAgent, Future[None], str]:
        """Start a held session on the core's event loop."""
        s = self.assistant
        agent = HeldAgent()
        self.agents.append(agent)
        project = folder or self.folder
        tid = resume_record.id if resume_record is not None else (thread_id or new_id())
        with s._lock:
            s._thread_instance += 1
            token = f"assistant-tok-{s._thread_instance}"
            thread = AssistantThread(
                s._opening,
                s._thread_instance,
                token=token,
                prompts=asyncio.Queue(),
            )
            s._token = token
            s._thread = thread
            s._project = project
            s._thread_id = tid
            if resume_record is not None:
                s._thread_created = resume_record.created
                s._entries = [service.AssistantEntry.model_validate(e) for e in resume_record.entries]
                nums = [int(e.id[1:]) for e in s._entries if e.id[:1] == "e" and e.id[1:].isdigit()]
                s._counter = max([s._counter, *nums])
            else:
                s._thread_created = time.time()
                s._entries = []
            s._set_state("starting", "starting", thread=thread)

        async def run() -> None:
            thread.loop, thread.task = asyncio.get_running_loop(), asyncio.current_task()
            exited: asyncio.Task[Any] = asyncio.create_task(asyncio.Event().wait())
            unused: Any = None
            timer = _StartTimer(thread.instance)
            try:
                await s._session(thread, agent, exited, unused, unused, timer)
            finally:
                timer.ended()
                exited.cancel()

        assert self.client.portal is not None
        fut = self.client.portal.start_task_soon(run)
        self.sessions.append(fut)
        if wait_ready:
            until(lambda: s.status().state == "ready", "the session to start")
        return thread, agent, fut, tid

    def say(self, agent: HeldAgent, text: str) -> None:
        agent.asked.clear()
        r = self.post("/assistant/prompt", {"text": text})
        assert r.status_code == 204, r.text
        assert agent.asked.wait(DEFAULT_WAIT), "timed out waiting for the agent to receive the message"

    def finish_turn(self, agent: HeldAgent) -> None:
        self.portal_call(agent.answer.set, what="releasing the agent to end its turn")
        until(lambda: self.assistant.status().state == "ready", "the turn to end")
        self.portal_call(agent.answer.clear, what="resetting agent event")

    def saved(self, thread_id: str, folder: Path | None = None) -> ThreadRecord | None:
        return self.thread_store.get(folder or self.folder, thread_id)


@pytest.fixture
def disk(monkeypatch: pytest.MonkeyPatch) -> Disk:
    return Disk(monkeypatch)


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[App]:
    state = CoreState()
    core = create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state)
    client = TestClient(core, headers={"Authorization": f"Bearer {TOKEN}"})
    run_bounded(client.__enter__, "TestClient startup")
    test_app = App(client, state, tmp_path)
    try:
        yield test_app
    finally:
        monkeypatch.setattr(service, "SHUTDOWN_GRACE_SEC", 0.1)
        try:
            for agent in test_app.agents:
                test_app.portal_call(agent.answer.set, what="releasing held agent in teardown")
        finally:
            run_bounded(lambda: client.__exit__(None, None, None), "TestClient shutdown", seconds=15.0)


# ------------------------------------------------------------------ Point 3


def test_slow_turn_save_answers_health_and_stop_immediately(app: App, disk: Disk) -> None:
    """While an end-of-turn save is held, /health and Stop answer at once; Stop still waits to settle."""
    thread, agent, _, tid = app.start_session()
    app.say(agent, "hello")
    app.assistant._new("agent", text="reply")

    entered, release = disk.hold_next(lambda rec: rec.id == tid and len(rec.entries) == 2)
    try:
        app.portal_call(agent.answer.set, what="releasing agent to trigger turn save")
        assert entered.wait(DEFAULT_WAIT), "timed out waiting for end-of-turn save to start"

        health = app.get("/health", seconds=DEFAULT_WAIT)
        assert health.status_code == 200, health.text

        stop = app.post("/assistant/stop", seconds=DEFAULT_WAIT)
        assert stop.status_code == 202, stop.text

        # Both answered while the write is still held; authority is revoked at once, while stopped waits.
        assert disk.active_writes == 1
        assert thread.token is not None
        auth = app.assistant.authorize_request(thread.token, "GET", "/project", None)
        assert auth.kind is Authorization.DENIED
        assert app.assistant.status().state != "stopped"
    finally:
        release.set()

    until(lambda: app.assistant.status().state == "stopped", "cleanup to publish stopped after write")
    saved = app.saved(tid)
    assert saved is not None
    assert [(e["kind"], e["text"]) for e in saved.entries] == [("user", "hello"), ("agent", "reply")]


def test_slow_resume_start_save_answers_health_and_stop_immediately(app: App, disk: Disk) -> None:
    """While the post-session-open save of a resumed thread is held, /health and Stop answer at once."""
    tid = new_id()
    initial = ThreadRecord(
        id=tid,
        title="hello",
        created=time.time() - 5,
        updated=time.time() - 5,
        messages=1,
        project=str(app.folder),
        entries=[{"id": "e1", "kind": "user", "text": "hello"}],
    )
    app.thread_store.save(app.folder, initial)

    entered, release = disk.hold_next(lambda rec: rec.id == tid)
    try:
        app.start_session(resume_record=initial, wait_ready=False)
        assert entered.wait(DEFAULT_WAIT), "timed out waiting for resume start save"

        assert app.get("/health", seconds=DEFAULT_WAIT).status_code == 200
        assert app.post("/assistant/stop", seconds=DEFAULT_WAIT).status_code == 202
        assert disk.active_writes == 1
    finally:
        release.set()

    until(lambda: app.assistant.status().state == "stopped", "resumed session to settle stopped")


def test_two_held_writes_keep_their_order(app: App, disk: Disk) -> None:
    """Two writes of one conversation run one at a time and keep their order when held and released."""
    _, agent, _, tid = app.start_session()
    entered_1, release_1 = disk.hold_next(lambda rec: rec.id == tid and len(rec.entries) == 1)
    entered_2, release_2 = disk.hold_next(lambda rec: rec.id == tid and len(rec.entries) == 2)
    sender_error: list[BaseException] = []

    def send_message() -> None:
        try:
            app.say(agent, "first")
        except BaseException as exc:
            sender_error.append(exc)

    sender = threading.Thread(target=send_message, daemon=True)
    sender.start()
    try:
        assert entered_1.wait(DEFAULT_WAIT), "timed out waiting for first write to be held"
        assert agent.asked.wait(DEFAULT_WAIT), "agent did not receive message while first write was held"
        app.assistant._new("agent", text="answer")
        app.portal_call(agent.answer.set, what="releasing agent to trigger second write")

        # Core still answers requests while write 1 is held, and write 2 waits for write 1.
        assert app.get("/health", seconds=DEFAULT_WAIT).status_code == 200
        assert disk.active_writes == 1
        assert not entered_2.wait(0.2), "second write must wait until first write finishes"

        release_1.set()
        assert entered_2.wait(DEFAULT_WAIT), "timed out waiting for second write after first released"
        mid = app.saved(tid)
        assert mid is not None and len(mid.entries) == 1
    finally:
        release_1.set()
        release_2.set()
        sender.join(DEFAULT_WAIT)
        assert not sender.is_alive(), "timed out waiting for sender thread"

    if sender_error:
        raise sender_error[0]
    until(lambda: app.assistant.status().state == "ready", "turn to finish after second write")
    final = app.saved(tid)
    assert final is not None
    assert [(e["kind"], e["text"]) for e in final.entries] == [("user", "first"), ("agent", "answer")]
    assert disk.max_concurrent == 1
    assert [count for wid, count in disk.writes if wid == tid] == [1, 2]


def test_project_switch_shutdown_waits_for_held_turn_save(app: App, disk: Disk) -> None:
    """A project switch's shutdown still waits for an in-flight turn save to finish."""
    _, agent, _, tid = app.start_session()
    app.say(agent, "keep me")
    app.assistant._new("agent", text="kept")

    entered, release = disk.hold_next(lambda rec: rec.id == tid and len(rec.entries) == 2)
    try:
        app.portal_call(agent.answer.set, what="releasing agent to trigger turn save")
        assert entered.wait(DEFAULT_WAIT), "timed out waiting for turn save"

        app.switch("/project/create", {"folder": str(app.tmp_path / "other")})
        stop_fut = app.state._assistant_stop
        assert stop_fut is not None
        assert not stop_fut.done(), "switch shutdown finished before held save was released"
    finally:
        release.set()

    run_bounded(lambda: stop_fut.result(DEFAULT_WAIT), "switch shutdown to finish after release")
    saved = app.saved(tid, app.folder)
    assert saved is not None and len(saved.entries) == 2


def test_quit_waits_for_held_turn_save(app: App, disk: Disk) -> None:
    """Quitting (`assistant.stop`) still waits for an in-flight turn save to finish."""
    _, agent, _, tid = app.start_session()
    app.say(agent, "keep on quit")
    app.assistant._new("agent", text="kept")

    entered, release = disk.hold_next(lambda rec: rec.id == tid and len(rec.entries) == 2)
    quit_done = threading.Event()
    quit_error: list[BaseException] = []

    def do_quit() -> None:
        try:
            app.portal_call(app.assistant.stop, what="assistant.stop on quit")
        except BaseException as exc:
            quit_error.append(exc)
        finally:
            quit_done.set()

    quitter = threading.Thread(target=do_quit, daemon=True)
    try:
        app.portal_call(agent.answer.set, what="releasing agent to trigger turn save")
        assert entered.wait(DEFAULT_WAIT), "timed out waiting for turn save"
        quitter.start()
        assert not quit_done.wait(0.2), "quit returned before held save finished"
    finally:
        release.set()
        quitter.join(DEFAULT_WAIT)
        assert not quitter.is_alive(), "timed out waiting for quit thread"

    if quit_error:
        raise quit_error[0]
    saved = app.saved(tid, app.folder)
    assert saved is not None and len(saved.entries) == 2


# ------------------------------------------------------------------ Point 4


def test_deleted_conversation_does_not_come_back_after_retiring_retry(app: App, disk: Disk) -> None:
    """After a failed save, switch away and back, and delete before the earlier session ends, the retry
    does not write the deleted conversation again."""
    _, agent, session_fut, tid = app.start_session()
    app.say(agent, "msg1")
    app.finish_turn(agent)
    assert app.saved(tid) is not None

    disk.full = True
    app.say(agent, "msg2")
    assert app.assistant.holds_unsaved(app.folder)

    # Switch away and back while the earlier session is still shutting down (agent held).
    app.switch("/project/create", {"folder": str(app.tmp_path / "other")})
    assert not session_fut.done(), "earlier session should still be shutting down"
    app.switch("/project/open", {"folder": str(app.folder)})

    r = app.delete(f"/assistant/threads/{tid}")
    assert r.status_code == 204, r.text
    assert app.saved(tid) is None

    # Disk recovers and earlier session finishes: the deleted conversation must stay gone.
    disk.full = False
    app.portal_call(agent.answer.set, what="releasing earlier session")
    run_bounded(lambda: session_fut.result(DEFAULT_WAIT), "earlier session to finish")
    until(lambda: not app.assistant._retiring, "retiring thread list to drain")

    assert app.saved(tid) is None
    assert not app.assistant.holds_unsaved(app.folder)


def test_deleted_conversation_does_not_come_back_on_reopen_or_quit(app: App, disk: Disk) -> None:
    """Deleting a conversation also cancels retries kept in `_unsaved_records` for reopen and quit."""
    proj = app.tmp_path / "proj"
    app.switch("/project/create", {"folder": str(proj)})
    _, agent, session_fut, tid = app.start_session(folder=proj)
    app.say(agent, "msg1")
    app.finish_turn(agent)

    disk.full = True
    app.say(agent, "msg2")
    app.portal_call(agent.answer.set, what="releasing agent so session ends while disk is full")
    app.switch("/project/create", {"folder": str(app.tmp_path / "other")})
    run_bounded(lambda: session_fut.result(DEFAULT_WAIT), "earlier session to finish")
    until(lambda: bool(app.assistant._unsaved_records), "unsaved record to be kept")

    # Reopen while disk is still full (retry fails), then disk recovers and user deletes it.
    app.switch("/project/open", {"folder": str(proj)})
    disk.full = False
    r = app.delete(f"/assistant/threads/{tid}")
    assert r.status_code == 204, r.text
    assert app.saved(tid, proj) is None

    # Neither another reopen (`retry_unsaved`) nor quit (`flush_unsaved`) writes it back.
    app.switch("/project/open", {"folder": str(app.tmp_path / "other")})
    app.switch("/project/open", {"folder": str(proj)})
    app.assistant.flush_unsaved()

    assert app.saved(tid, proj) is None
    assert not app.assistant.holds_unsaved(proj)


def test_delete_waits_for_in_flight_late_save_and_holds(
    app: App, disk: Disk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delete that arrives while a late retry is writing waits for it, removes the file, and holds."""
    monkeypatch.setattr(service, "DELETE_SAVE_WAIT", DEFAULT_WAIT)
    _, agent, session_fut, tid = app.start_session()
    app.say(agent, "msg1")
    app.finish_turn(agent)

    disk.full = True
    app.say(agent, "msg2")
    app.switch("/project/create", {"folder": str(app.tmp_path / "other")})
    app.switch("/project/open", {"folder": str(app.folder)})

    disk.full = False
    entered, release = disk.hold_next(lambda rec: rec.id == tid)
    delete_result: list[int] = []
    delete_error: list[BaseException] = []

    def do_delete() -> None:
        try:
            delete_result.append(app.delete(f"/assistant/threads/{tid}").status_code)
        except BaseException as exc:
            delete_error.append(exc)

    deleter = threading.Thread(target=do_delete, daemon=True)
    try:
        app.portal_call(agent.answer.set, what="releasing earlier session to trigger late save")
        assert entered.wait(DEFAULT_WAIT), "timed out waiting for late save to enter"
        deleter.start()
        time.sleep(0.1)
    finally:
        release.set()
        deleter.join(DEFAULT_WAIT)
        assert not deleter.is_alive(), "timed out waiting for delete thread"

    if delete_error:
        raise delete_error[0]
    run_bounded(lambda: session_fut.result(DEFAULT_WAIT), "earlier session to finish")
    until(lambda: not app.assistant._retiring, "the late save to end")
    app.assistant.flush_unsaved()

    assert delete_result == [204]
    assert app.saved(tid) is None
    assert not app.assistant.holds_unsaved(app.folder)


def test_delete_refuses_within_limit_when_other_save_is_held(
    app: App, disk: Disk, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """B1: deleting while another conversation's write is held refuses within `DELETE_SAVE_WAIT`,
    leaves the file intact, lets the next queued request run while the write is still held, and
    succeeds once the write ends."""
    monkeypatch.setattr(service, "DELETE_SAVE_WAIT", 0.2)
    # Conversation 1: saved and ended.
    _, agent1, fut1, tid1 = app.start_session()
    app.say(agent1, "conv1")
    app.finish_turn(agent1)
    assert app.post("/assistant/stop").status_code == 202
    until(lambda: app.assistant.status().state == "stopped", "conv1 to stop")
    run_bounded(lambda: fut1.result(DEFAULT_WAIT), "conv1 session to finish")
    assert app.saved(tid1) is not None

    # Conversation 2: hold its first-message save.
    _, agent2, _, tid2 = app.start_session()
    entered, release = disk.hold_next(lambda rec: rec.id == tid2)
    sender_error: list[BaseException] = []

    def send_conv2() -> None:
        try:
            app.say(agent2, "conv2 slow")
        except BaseException as exc:
            sender_error.append(exc)

    sender = threading.Thread(target=send_conv2, daemon=True)
    sender.start()
    try:
        assert entered.wait(DEFAULT_WAIT), "timed out waiting for conv2 save to be held"

        # Delete of conv1 refuses within the limit while conv2's write is still held.
        resp = app.delete(f"/assistant/threads/{tid1}", seconds=DEFAULT_WAIT)
        assert resp.status_code == 409, resp.text
        assert "still being saved" in resp.json()["error"]["message"]
        assert disk.active_writes == 1, "conv2 save should still be held after delete refused"
        assert app.saved(tid1) is not None, "refused delete must leave the file intact"
        assert any("delete refused" in r.getMessage() for r in caplog.records)

        # Next request in the opening's queue (cancel) is answered while conv2's write is still held.
        cancel = app.post("/assistant/cancel", seconds=DEFAULT_WAIT)
        assert cancel.status_code == 204, cancel.text
        assert disk.active_writes == 1, "cancel should complete while conv2 save is still held"
    finally:
        release.set()
        sender.join(DEFAULT_WAIT)
        assert not sender.is_alive(), "timed out waiting for conv2 sender thread"

    if sender_error:
        raise sender_error[0]
    # Once the write ends, deleting conv1 works.
    ok = app.delete(f"/assistant/threads/{tid1}")
    assert ok.status_code == 204, ok.text
    assert app.saved(tid1) is None


def test_delete_in_project_b_keeps_same_id_unsaved_in_project_a(app: App, disk: Disk) -> None:
    """B2: deleting a conversation in project B never drops an unsaved record with the same id in A."""
    proj_a = app.tmp_path / "proj_a"
    proj_b = app.tmp_path / "proj_b"
    app.switch("/project/create", {"folder": str(proj_a)})
    _, agent, fut, tid = app.start_session(folder=proj_a)
    app.say(agent, "project A saved")
    app.finish_turn(agent)

    disk.full = True
    app.say(agent, "project A unsaved")
    app.portal_call(agent.answer.set, what="releasing project A agent")
    app.switch("/project/create", {"folder": str(proj_b)})
    run_bounded(lambda: fut.result(DEFAULT_WAIT), "project A session to finish")
    until(lambda: bool(app.assistant._unsaved_records), "project A unsaved record to be kept")

    # Put a conversation with the same id into project B and delete it there.
    disk.full = False
    app.thread_store.save(
        proj_b,
        ThreadRecord(
            id=tid,
            title="project B copy",
            created=time.time(),
            updated=time.time(),
            messages=1,
            project=str(proj_b),
            entries=[{"id": "e1", "kind": "user", "text": "project B copy"}],
        ),
    )
    assert app.delete(f"/assistant/threads/{tid}").status_code == 204
    assert app.saved(tid, proj_b) is None

    # Flushing unsaved records still writes project A's unsaved text and keeps project B deleted.
    app.assistant.flush_unsaved()
    assert app.saved(tid, proj_b) is None
    saved_a = app.saved(tid, proj_a)
    assert saved_a is not None
    assert any(e["text"] == "project A unsaved" for e in saved_a.entries)


def test_delete_does_not_remove_other_or_continued_conversations(app: App, disk: Disk) -> None:
    """Deleting one conversation leaves other pending conversations intact, and a continued live
    conversation under the same id cannot be deleted and keeps its text."""
    # Conversation 1: saved once, then fails, kept as unsaved.
    _, agent1, fut1, tid1 = app.start_session()
    app.say(agent1, "first conv")
    app.finish_turn(agent1)
    disk.full = True
    app.say(agent1, "first conv unsaved")
    app.portal_call(agent1.answer.set, what="releasing agent1")
    app.switch("/project/create", {"folder": str(app.tmp_path / "other")})
    run_bounded(lambda: fut1.result(DEFAULT_WAIT), "session 1 to finish")

    # Conversation 2 in the same project: also saved once, then fails, kept as unsaved.
    app.switch("/project/open", {"folder": str(app.folder)})
    disk.full = False
    _, agent2, fut2, tid2 = app.start_session()
    app.say(agent2, "second conv")
    app.finish_turn(agent2)
    disk.full = True
    app.say(agent2, "second conv unsaved")
    app.portal_call(agent2.answer.set, what="releasing agent2")
    app.switch("/project/open", {"folder": str(app.tmp_path / "other")})
    run_bounded(lambda: fut2.result(DEFAULT_WAIT), "session 2 to finish")

    # Reopen project A, delete tid1 only, then flush: tid1 stays gone, tid2 saves its second message.
    app.switch("/project/open", {"folder": str(app.folder)})
    disk.full = False
    assert app.delete(f"/assistant/threads/{tid1}").status_code == 204
    app.assistant.flush_unsaved()

    assert app.saved(tid1) is None
    saved2 = app.saved(tid2)
    assert saved2 is not None and any(e["text"] == "second conv unsaved" for e in saved2.entries)

    # Continue tid2 under the same id: deleting while live is refused and keeps its text.
    _, agent3, _, _ = app.start_session(resume_record=saved2)
    assert app.delete(f"/assistant/threads/{tid2}").status_code == 409
    app.say(agent3, "continued message")
    app.finish_turn(agent3)
    continued = app.saved(tid2)
    assert continued is not None
    assert any(e["text"] == "continued message" for e in continued.entries)


# ------------------------------------------------------------------ clientId echo


def test_prompt_client_id_echoed_live_and_not_written_to_history(app: App, disk: Disk) -> None:
    """`POST /assistant/prompt` echoes `clientId` on the live user entry, works without one, and never
    writes `clientId` into saved conversation files."""
    _, agent, _, tid = app.start_session()
    entered, release = disk.hold_next()

    def send_with_id() -> Any:
        return app.post("/assistant/prompt", {"text": "hello", "clientId": "msg-01_a.b"})

    result: list[Any] = []
    worker = threading.Thread(target=lambda: result.append(send_with_id()), daemon=True)
    worker.start()
    try:
        assert entered.wait(DEFAULT_WAIT), "timed out waiting for held save"
        status = app.get("/assistant").json()
        user_entries = [e for e in status["entries"] if e["kind"] == "user"]
        assert len(user_entries) == 1
        assert user_entries[0]["clientId"] == "msg-01_a.b"
    finally:
        release.set()
        worker.join(DEFAULT_WAIT)
    assert result and result[0].status_code == 204
    app.finish_turn(agent)

    # Saved conversation file must not store clientId, and reading it back leaves clientId None.
    saved = app.saved(tid)
    assert saved is not None
    saved_users = [e for e in saved.entries if e.get("kind") == "user"]
    assert len(saved_users) == 1
    assert "clientId" not in saved_users[0]

    # A request without clientId works as before and reports clientId None.
    r = app.post("/assistant/prompt", {"text": "second without id"})
    assert r.status_code == 204
    app.finish_turn(agent)
    status = app.get("/assistant").json()
    user_entries = [e for e in status["entries"] if e["kind"] == "user"]
    assert len(user_entries) == 2
    assert user_entries[1]["clientId"] is None


@pytest.mark.parametrize("bad_id", ["", "a" * 65, "has space", "slash/id", "bad$char"])
def test_prompt_rejects_bad_client_id(app: App, bad_id: str) -> None:
    """`POST /assistant/prompt` rejects empty, overlong, or non-plain `clientId` values with 422."""
    app.start_session()
    r = app.post("/assistant/prompt", {"text": "hello", "clientId": bad_id})
    assert r.status_code == 422
    status = app.get("/assistant").json()
    assert status["state"] == "ready"
    assert [e for e in status["entries"] if e["kind"] == "user"] == []


def test_prompt_failure_after_entry_still_fails_request(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """If an unexpected error occurs after the user entry is emitted, `POST /assistant/prompt` fails
    instead of returning 204 so the UI keeps the draft named and in the box."""
    app.start_session()

    def boom(_thread: Any) -> None:
        raise RuntimeError("save thread crashed")

    monkeypatch.setattr(app.assistant, "_save_thread", boom)
    with pytest.raises(RuntimeError, match="save thread crashed"):
        app.post("/assistant/prompt", {"text": "fails after entry", "clientId": "fail-after-1"})

    status = app.get("/assistant").json()
    user_entries = [e for e in status["entries"] if e["kind"] == "user"]
    assert len(user_entries) == 1
    assert user_entries[0]["clientId"] == "fail-after-1"
