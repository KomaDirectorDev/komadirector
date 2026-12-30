"""Tests points 1 and 2: late retired-thread saves and retrying unsaved conversations.

Point 1: A late save never overwrites a conversation of the same id that is live or whose file is
newer. If the old record has messages the newer one lacks, it is saved as a separate conversation
under a new id, once, without taking over the continued conversation's agent session or working
folder. If it has none, nothing is written and it counts as saved.

Point 2: When every save fails until the session ends, the record is kept in memory with its
project and retried when that project is opened and when the app quits (bounded on quit), using
the same rule as point 1. Discard drops the record. Nothing goes to another project's folder.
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
from direct_python import PYTHON
from fastapi.testclient import TestClient

from komadirector.api import ApiConfig, create_app
from komadirector.api.state import OPENING_HEADER, REVISION_HEADER, CoreState
from komadirector.assistant import service
from komadirector.assistant.history import ThreadRecord, ThreadStore, new_id
from komadirector.assistant.service import AssistantThread, _StartTimer
from komadirector.project import untitled
from komadirector.settings import config_dir

TOKEN = "test-token"
FAKE_AGENT = [PYTHON, str(Path(__file__).with_name("fake_acp_agent.py"))]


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


def until(done: Callable[[], object], what: str, seconds: float = 10.0) -> None:
    """Wait until `done()` is truthy, failing after `seconds`."""
    deadline = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < deadline, what
        time.sleep(0.01)


class Disk:
    """Controls `ThreadStore.save` in tests: fail, hold, or count writes."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.full = False
        self.hold: threading.Event | None = None
        self.holding = threading.Event()
        self.in_hold = threading.Event()
        self.writes: list[tuple[Path, str]] = []
        self.attempts = 0
        real = ThreadStore.save

        def save(store_self: ThreadStore, project: Path, record: ThreadRecord) -> None:
            self.attempts += 1
            hold, self.hold = self.hold, None
            if hold is not None:
                self.in_hold.set()
                self.holding.set()
                try:
                    hold.wait(30.0)
                finally:
                    self.in_hold.clear()
            if self.full:
                raise OSError(28, "No space left on device")
            real(store_self, project, record)
            self.writes.append((project, record.id))

        monkeypatch.setattr(ThreadStore, "save", save)


class App:
    """Core app with an untitled project and helpers for held sessions."""

    def __init__(self, client: TestClient, state: CoreState, tmp_path: Path) -> None:
        self.client, self.state, self.tmp_path = client, state, tmp_path
        self.assistant = state.assistant
        self.agents: list[HeldAgent] = []
        self.sessions: list[Future[None]] = []
        state.set_project(untitled.create())
        self.folder = Path(self.project()["folder"])
        self.thread_store = ThreadStore(config_dir())

    def project(self) -> dict[str, Any]:
        r = self.client.get("/project")
        assert r.status_code == 200, r.text
        view: dict[str, Any] = r.json()
        return view

    def post(
        self, url: str, body: dict[str, Any] | None = None, *, headers: dict[str, str] | None = None
    ) -> Any:
        merged = {OPENING_HEADER: self.state.current_opening(), **(headers or {})}
        return self.client.post(url, json=body, headers=merged)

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
        session_id: str = "acp-session-1",
        resume_record: ThreadRecord | None = None,
    ) -> tuple[AssistantThread, HeldAgent, Future[None]]:
        """Start a held session on the core's event loop and wait until ready."""
        s = self.assistant
        agent = HeldAgent(session_id=session_id)
        self.agents.append(agent)
        project = folder or self.folder
        agent_cwd = self.thread_store.agent_folder(project)
        agent_key = self.thread_store.agent_folder_key(agent_cwd)
        with s._lock:
            s._thread_instance += 1
            thread = AssistantThread(
                s._opening,
                s._thread_instance,
                agent_folder=agent_key,
                prompts=asyncio.Queue(),
            )
            s._thread = thread
            s._project = project
            if resume_record is not None:
                s._thread_id = resume_record.id
                s._thread_created = resume_record.created
                s._entries = [service.AssistantEntry.model_validate(e) for e in resume_record.entries]
                nums = [int(e.id[1:]) for e in s._entries if e.id[:1] == "e" and e.id[1:].isdigit()]
                s._counter = max([s._counter, *nums])
            else:
                s._thread_id = thread_id or new_id()
                s._thread_created = time.time()
                s._entries = []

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
        until(lambda: s.status().state == "ready", "the session did not start")
        return thread, agent, fut

    def say(self, agent: HeldAgent, text: str) -> None:
        agent.asked.clear()
        r = self.post("/assistant/prompt", {"text": text})
        assert r.status_code == 204, r.text
        assert agent.asked.wait(10.0), "the agent did not get the message"

    def finish_turn(self, agent: HeldAgent) -> None:
        assert self.client.portal is not None
        self.client.portal.call(agent.answer.set)
        until(lambda: self.assistant.status().state == "ready", "the turn did not end")
        self.client.portal.call(agent.answer.clear)

    def release_agent(self, agent: HeldAgent) -> None:
        assert self.client.portal is not None
        self.client.portal.call(agent.answer.set)

    def threads(self, folder: Path | None = None) -> list[ThreadRecord]:
        target = folder or self.folder
        summaries = self.thread_store.list(target)
        out: list[ThreadRecord] = []
        for summary in summaries:
            rec = self.thread_store.get(target, summary.id)
            if rec is not None:
                out.append(rec)
        return out


@pytest.fixture
def disk(monkeypatch: pytest.MonkeyPatch) -> Disk:
    return Disk(monkeypatch)


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[App]:
    state = CoreState()
    core = create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state)
    with TestClient(core, headers={"Authorization": f"Bearer {TOKEN}"}) as client:
        harness = App(client, state, tmp_path)
        yield harness
        monkeypatch.setattr(service, "SHUTDOWN_GRACE_SEC", 0.1)
        assert client.portal is not None
        for agent in harness.agents:
            client.portal.call(agent.answer.set)


# ------------------------------------------------------------------ Point 1: late save never overwrites


def test_late_save_does_not_overwrite_ended_continued_conversation(app: App, disk: Disk) -> None:
    """Point 1: after two failed saves and a switch, late retry saves missing messages under a new id."""
    thread_id = new_id()
    t1, a1, fut1 = app.start_session(thread_id=thread_id, session_id="sess-original")
    app.say(a1, "first message")
    app.assistant._new("agent", text="first answer")
    app.finish_turn(a1)
    saved1 = app.thread_store.get(app.folder, thread_id)
    assert saved1 is not None and len(saved1.entries) == 2
    orig_agent_folder = saved1.agent_folder
    assert orig_agent_folder is not None

    # Second message fails on accept AND on first retired save after project switch.
    disk.full = True
    app.say(a1, "missing from newer")
    other = app.tmp_path / "other"
    app.switch("/project/create", {"folder": str(other)})
    # Wait until the first _save_retired attempt during shutdown has failed while session is still ending.
    until(lambda: disk.attempts >= 4, "first retired save did not run")
    assert not fut1.done(), "old session should still be ending"

    # Reopen while disk still refuses (so reopen retry cannot save t1 yet), then disk comes back.
    # User continues the same conversation, sends a new message, and finishes it before t1's late retry.
    app.switch("/project/open", {"folder": str(app.folder)})
    disk.full = False
    t2, a2, _ = app.start_session(thread_id=thread_id, session_id="sess-continued", resume_record=saved1)
    app.say(a2, "new continued message")
    app.assistant._new("agent", text="new answer")
    app.finish_turn(a2)
    # End the continued conversation so it is no longer live (file on disk is newer).
    app.switch("/project/open", {"folder": str(other)})
    app.release_agent(a2)
    until(lambda: t2.retired and t2.record is None, "continued thread did not save")

    # Now let the old session finish and run its late _save_retired retry.
    app.release_agent(a1)
    fut1.result(timeout=10.0)
    until(lambda: t1.record is None, "old thread late save did not settle")

    # Continued conversation keeps its id, new messages, session_id, and agent_folder.
    continued = app.thread_store.get(app.folder, thread_id)
    assert continued is not None
    texts = [e["text"] for e in continued.entries]
    assert "new continued message" in texts
    assert "new answer" in texts
    assert continued.session_id == "sess-continued"
    assert continued.agent_folder == orig_agent_folder

    # Missing message from the old record was saved as a separate conversation under a new id,
    # without taking over session_id or agent_folder.
    all_threads = app.threads()
    assert len(all_threads) == 2
    copies = [r for r in all_threads if r.id != thread_id]
    assert len(copies) == 1
    copy = copies[0]
    assert "missing from newer" in [e["text"] for e in copy.entries]
    assert copy.session_id is None
    assert copy.agent_folder is None
    assert not app.assistant.holds_unsaved(app.folder)


def test_late_save_does_not_overwrite_live_continued_conversation(app: App, disk: Disk) -> None:
    """Live resumed thread whose file on disk is still older is never overwritten."""
    thread_id = new_id()
    t1, a1, fut1 = app.start_session(thread_id=thread_id, session_id="sess-original")
    app.say(a1, "first message")
    app.finish_turn(a1)
    saved1 = app.thread_store.get(app.folder, thread_id)
    assert saved1 is not None

    disk.full = True
    app.say(a1, "old unsaved message")
    other = app.tmp_path / "other"
    app.switch("/project/create", {"folder": str(other)})
    until(lambda: disk.attempts >= 4, "first retired save did not run")

    # Reopen while disk still refuses, then disk returns. Install a resumed thread via commit_start
    # (live, state="starting") WITHOUT writing a newer file to disk: the file on disk is still older
    # than t1.record, so only the live-conversation check prevents overwriting thread_id.
    app.switch("/project/open", {"folder": str(app.folder)})
    disk.full = False
    plan = service.StartPlan(
        exe="fake",
        args=[],
        command=["fake"],
        cwd=app.thread_store.agent_folder(app.folder),
        mode="manual",
        project=app.folder,
        resume=saved1,
        entries=service._parse_resume_entries(saved1),
        allow_session_modes=True,
        opening=app.state.current_opening(),
    )
    assert app.client.portal is not None
    t2 = app.client.portal.call(lambda: app.assistant.commit_start(plan, asyncio.get_running_loop()))
    assert not t2.retired
    assert t1.record is not None
    assert saved1.updated < t1.record.updated

    # Let old session end while t2 is live: old record must NOT overwrite thread_id on disk.
    app.release_agent(a1)
    fut1.result(timeout=10.0)
    until(lambda: t1.record is None, "old thread late save did not settle")

    original = app.thread_store.get(app.folder, thread_id)
    assert original is not None
    assert [e["text"] for e in original.entries] == ["first message"]

    all_threads = app.threads()
    assert len(all_threads) == 2
    copy = next(r for r in all_threads if r.id != thread_id)
    assert "old unsaved message" in [e["text"] for e in copy.entries]
    assert copy.session_id is None
    assert copy.agent_folder is None


def test_late_save_skips_write_when_nothing_missing_in_newer(app: App, disk: Disk) -> None:
    """Point 1: when the newer one has all messages, nothing is written and it counts saved."""
    thread_id = new_id()
    t1, a1, fut1 = app.start_session(thread_id=thread_id, session_id="sess-1")
    app.say(a1, "first message")
    app.finish_turn(a1)
    saved1 = app.thread_store.get(app.folder, thread_id)
    assert saved1 is not None

    # Switch while disk is full so t1's retired save fails, even though saved1 already has all entries.
    disk.full = True
    other = app.tmp_path / "other"
    app.switch("/project/create", {"folder": str(other)})
    until(lambda: t1.retired, "t1 did not retire")
    # Ensure t1 has a record whose entries are already in saved1.
    assert t1.record is not None

    # Reopen while disk still refuses, then disk returns; user continues thread_id and adds a message.
    app.switch("/project/open", {"folder": str(app.folder)})
    disk.full = False
    _, a2, _ = app.start_session(thread_id=thread_id, session_id="sess-2", resume_record=saved1)
    app.say(a2, "continued message")
    app.finish_turn(a2)

    writes_before = len(disk.writes)
    app.assistant._save_retired(t1)
    assert t1.record is None, "t1 should settle as saved without writing"
    assert len(disk.writes) == writes_before, "nothing should be written when newer has all messages"
    assert len(app.threads()) == 1
    assert not app.assistant.holds_unsaved(app.folder)
    app.release_agent(a1)
    fut1.result(timeout=10.0)
    app.release_agent(a2)


def test_late_save_retry_run_twice_creates_only_one_copy(app: App, disk: Disk) -> None:
    """Point 1: running the late retry twice creates at most one separate copy."""
    thread_id = new_id()
    t1, a1, fut1 = app.start_session(thread_id=thread_id, session_id="sess-1")
    app.say(a1, "first message")
    app.finish_turn(a1)
    saved1 = app.thread_store.get(app.folder, thread_id)
    assert saved1 is not None

    disk.full = True
    app.say(a1, "extra message")
    other = app.tmp_path / "other"
    app.switch("/project/create", {"folder": str(other)})
    until(lambda: disk.attempts >= 4, "first retired save did not run")

    app.switch("/project/open", {"folder": str(app.folder)})
    disk.full = False
    _, a2, _ = app.start_session(thread_id=thread_id, session_id="sess-2", resume_record=saved1)
    app.say(a2, "newer message")
    app.finish_turn(a2)

    # First retry via _save_retired, then call _save_retired again explicitly.
    app.assistant._save_retired(t1)
    app.assistant._save_retired(t1)
    app.release_agent(a1)
    fut1.result(timeout=10.0)

    all_threads = app.threads()
    assert len(all_threads) == 2, f"expected 1 continued + 1 copy, got {len(all_threads)}"
    app.release_agent(a2)


def test_no_gap_between_late_save_check_and_write_when_continuing(app: App, disk: Disk) -> None:
    """Point 1: continuing a conversation while a late save is in progress leaves no overwrite gap."""
    thread_id = new_id()
    t1, a1, fut1 = app.start_session(thread_id=thread_id, session_id="sess-1")
    app.say(a1, "first message")
    app.finish_turn(a1)
    saved1 = app.thread_store.get(app.folder, thread_id)
    assert saved1 is not None

    disk.full = True
    app.say(a1, "extra from old")
    other = app.tmp_path / "other"
    app.switch("/project/create", {"folder": str(other)})
    until(lambda: disk.attempts >= 4, "first retired save did not run")

    # Reopen while disk still refuses, then disk returns; hold the late save's disk write while
    # a concurrent /assistant/start resumes thread_id.
    app.assistant.base_url = "http://127.0.0.1:1"
    app.switch("/project/open", {"folder": str(app.folder)})
    disk.full = False
    disk.hold = release = threading.Event()
    late_saver = threading.Thread(target=app.assistant._save_retired, args=(t1,), daemon=True)
    late_saver.start()
    assert disk.holding.wait(10.0), "late save did not reach disk write"

    start_result: dict[str, Any] = {}

    def start_resume() -> None:
        r = app.post("/assistant/start", {"command": FAKE_AGENT, "resume": thread_id})
        start_result["status"] = r.status_code
        start_result["body"] = r.json()

    resumer = threading.Thread(target=start_resume, daemon=True)
    resumer.start()
    try:
        # Give commit_start time to block on _saving while late_saver holds the write.
        time.sleep(0.15)
        assert resumer.is_alive(), "commit_start must wait for the in-progress late save"
    finally:
        release.set()
        late_saver.join(10.0)
        resumer.join(10.0)

    assert start_result.get("status") == 200, start_result
    # Because late_saver finished before commit_start installed the resumed thread, commit_start
    # must have loaded the updated entries including "extra from old" so nothing is lost.
    entry_texts = [e["text"] for e in start_result["body"]["entries"]]
    assert "extra from old" in entry_texts
    app.release_agent(a1)
    fut1.result(timeout=10.0)


# ------------------------------------------------------------------ Point 2: keep and retry unsaved records


def test_reopen_with_disk_back_saves_lost_conversation_and_clears_unsaved(app: App, disk: Disk) -> None:
    """Point 2: when every save fails until session ends, reopening with disk back saves it."""
    thread_id = new_id()
    t1, a1, fut1 = app.start_session(thread_id=thread_id, session_id="sess-lost")
    disk.full = True
    app.say(a1, "never saved while running")

    other = app.tmp_path / "other"
    app.switch("/project/create", {"folder": str(other)})
    app.release_agent(a1)
    fut1.result(timeout=10.0)
    until(lambda: t1 not in app.assistant._retiring, "session did not finish retiring")

    # Every save failed and the session has ended; nothing on disk yet, still marked unsaved.
    assert app.thread_store.get(app.folder, thread_id) is None
    assert app.assistant.holds_unsaved(app.folder)
    assert app.threads(other) == [], "nothing may go to another project's folder"

    # Disk comes back; opening another project does NOT save app.folder's conversation there.
    disk.full = False
    third = app.tmp_path / "third"
    app.switch("/project/create", {"folder": str(third)})
    assert app.threads(third) == []
    assert app.thread_store.get(app.folder, thread_id) is None
    assert app.assistant.holds_unsaved(app.folder)

    # Reopening app.folder saves the kept record and clears the unsaved mark.
    view = app.switch("/project/open", {"folder": str(app.folder)})
    assert view["hasContent"] is True
    saved = app.thread_store.get(app.folder, thread_id)
    assert saved is not None
    assert [e["text"] for e in saved.entries] == ["never saved while running"]
    assert not app.assistant.holds_unsaved(app.folder)


def test_reopen_with_disk_still_refusing_keeps_record_and_unsaved_mark(app: App, disk: Disk) -> None:
    """Point 2: if disk still refuses on reopen, keep record and unsaved mark; leaving still asks."""
    thread_id = new_id()
    t1, a1, fut1 = app.start_session(thread_id=thread_id)
    disk.full = True
    app.say(a1, "still blocked")

    other = app.tmp_path / "other"
    app.switch("/project/create", {"folder": str(other)})
    app.release_agent(a1)
    fut1.result(timeout=10.0)
    until(lambda: t1 not in app.assistant._retiring, "session did not finish retiring")

    # Reopen while disk still refuses.
    view = app.switch("/project/open", {"folder": str(app.folder)})
    assert view["hasContent"] is True
    assert app.assistant.holds_unsaved(app.folder)
    assert app.post("/project/close").status_code == 409, "leaving without confirmation must still ask"

    # Disk returns on a later reopen -> now it saves!
    disk.full = False
    app.switch("/project/open", {"folder": str(other)})
    app.switch("/project/open", {"folder": str(app.folder)})
    saved = app.thread_store.get(app.folder, thread_id)
    assert saved is not None
    assert [e["text"] for e in saved.entries] == ["still blocked"]
    assert not app.assistant.holds_unsaved(app.folder)


def test_discard_drops_unsaved_record_and_clears_mark(app: App, disk: Disk) -> None:
    """Point 2: choosing Don't save (discard) drops the kept record and clears the unsaved mark."""
    thread_id = new_id()
    t1, a1, fut1 = app.start_session(thread_id=thread_id)
    disk.full = True
    app.say(a1, "to be discarded")

    other = app.tmp_path / "other"
    app.switch("/project/create", {"folder": str(other)})
    app.release_agent(a1)
    fut1.result(timeout=10.0)
    until(lambda: t1 not in app.assistant._retiring, "session did not finish retiring")
    assert app.assistant.holds_unsaved(app.folder)

    # Reopen and discard with confirmed revision.
    view = app.switch("/project/open", {"folder": str(app.folder)})
    r = app.post(
        "/project/close",
        headers={REVISION_HEADER: str(view["revision"])},
    )
    assert r.status_code == 204, r.text
    assert not app.folder.exists()
    assert not app.assistant.holds_unsaved(app.folder)

    # Disk returns and app stops: discarded record must NOT be written anywhere.
    disk.full = False
    writes_before = len(disk.writes)
    assert app.client.portal is not None
    app.client.portal.call(app.assistant.stop)
    assert len(disk.writes) == writes_before


def test_quit_with_disk_back_saves_kept_record(tmp_path: Path, disk: Disk) -> None:
    """Point 2: quitting with disk back saves the kept record to its own project folder."""
    state = CoreState()
    core = create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state)
    thread_id = new_id()
    project_folder: Path
    other_folder = tmp_path / "other"
    with TestClient(core, headers={"Authorization": f"Bearer {TOKEN}"}) as client:
        harness = App(client, state, tmp_path)
        project_folder = harness.folder
        t1, a1, fut1 = harness.start_session(thread_id=thread_id)
        disk.full = True
        harness.say(a1, "save on quit")
        harness.switch("/project/create", {"folder": str(other_folder)})
        harness.release_agent(a1)
        fut1.result(timeout=10.0)
        until(lambda: t1 not in harness.assistant._retiring, "session did not finish retiring")
        assert harness.thread_store.get(project_folder, thread_id) is None
        assert harness.assistant.holds_unsaved(project_folder)
        # Disk comes back right before quitting (lifespan exit).
        disk.full = False

    ts = ThreadStore(config_dir())
    saved = ts.get(project_folder, thread_id)
    assert saved is not None
    assert [e["text"] for e in saved.entries] == ["save on quit"]
    assert ts.list(other_folder) == []
    assert not state.assistant.holds_unsaved(project_folder)


def test_quit_with_disk_still_refusing_does_not_hang_and_keeps_mark(
    tmp_path: Path, disk: Disk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Point 2: quitting while disk refuses or hangs finishes within the quit limit."""
    monkeypatch.setattr(service, "UNSAVED_QUIT_TIMEOUT", 0.3, raising=False)
    state = CoreState()
    core = create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state)
    thread_id = new_id()
    project_folder: Path
    release = threading.Event()
    started = 0.0
    try:
        with TestClient(core, headers={"Authorization": f"Bearer {TOKEN}"}) as client:
            harness = App(client, state, tmp_path)
            project_folder = harness.folder
            t1, a1, fut1 = harness.start_session(thread_id=thread_id)
            disk.full = True
            harness.say(a1, "refused on quit")
            harness.switch("/project/create", {"folder": str(tmp_path / "other")})
            harness.release_agent(a1)
            fut1.result(timeout=10.0)
            until(lambda: t1 not in harness.assistant._retiring, "session did not finish retiring")
            # Hold the quit retry to verify the timeout bound, and keep disk full after release.
            disk.hold = release
            started = time.monotonic()
    finally:
        # Wait for the quit retry worker to reach Disk.save with its own limit (not UNSAVED_QUIT_TIMEOUT)
        # before releasing it, so a slow pre-save read never causes a timing flake.
        reached = disk.holding.wait(5.0)
        release.set()
    elapsed = time.monotonic() - started
    assert reached, "quit must attempt to retry the unsaved record"
    assert elapsed < 3.0, f"quit hung for {elapsed:.2f}s"
    assert ThreadStore(config_dir()).get(project_folder, thread_id) is None
    assert state.assistant.holds_unsaved(project_folder)


def test_quit_with_disk_refusing_errors_cleanly_and_keeps_mark(tmp_path: Path, disk: Disk) -> None:
    """Point 2: quitting while disk immediately refuses retries once, logs without raising, and keeps mark."""
    state = CoreState()
    core = create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state)
    thread_id = new_id()
    project_folder: Path
    attempts_before_quit = 0
    with TestClient(core, headers={"Authorization": f"Bearer {TOKEN}"}) as client:
        harness = App(client, state, tmp_path)
        project_folder = harness.folder
        t1, a1, fut1 = harness.start_session(thread_id=thread_id)
        disk.full = True
        harness.say(a1, "refused immediately on quit")
        harness.switch("/project/create", {"folder": str(tmp_path / "other")})
        harness.release_agent(a1)
        fut1.result(timeout=10.0)
        until(lambda: t1 not in harness.assistant._retiring, "session did not finish retiring")
        attempts_before_quit = disk.attempts

    assert disk.attempts > attempts_before_quit, "quit must retry saving the unsaved record"
    assert ThreadStore(config_dir()).get(project_folder, thread_id) is None
    assert state.assistant.holds_unsaved(project_folder)


# ------------------------------------------------------------------ Late-save edge cases


@pytest.mark.parametrize("trigger", ["reopen", "quit"])
def test_two_kept_records_of_one_conversation_keep_both_messages(
    tmp_path: Path, disk: Disk, trigger: str
) -> None:
    """B1: two unsaved records of one conversation keep both messages (older as separate copy)."""
    state = CoreState()
    core = create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state)
    thread_id = new_id()
    other = tmp_path / "other"
    project_folder: Path
    with TestClient(core, headers={"Authorization": f"Bearer {TOKEN}"}) as client:
        harness = App(client, state, tmp_path)
        project_folder = harness.folder
        t1, a1, fut1 = harness.start_session(thread_id=thread_id, session_id="sess-1")
        harness.say(a1, "msg1")
        harness.finish_turn(a1)
        saved1 = harness.thread_store.get(project_folder, thread_id)
        assert saved1 is not None

        # Disk refuses: send msg2, switch, let t1 end -> kept in _unsaved_records.
        disk.full = True
        harness.say(a1, "msg2")
        harness.switch("/project/create", {"folder": str(other)})
        harness.release_agent(a1)
        fut1.result(timeout=10.0)
        until(lambda: t1 not in harness.assistant._retiring, "t1 did not finish retiring")

        # Come back while disk still refuses: continue thread_id, send msg3, switch, let t2 end.
        harness.switch("/project/open", {"folder": str(project_folder)})
        t2, a2, fut2 = harness.start_session(thread_id=thread_id, session_id="sess-2", resume_record=saved1)
        harness.say(a2, "msg3")
        harness.switch("/project/open", {"folder": str(other)})
        harness.release_agent(a2)
        fut2.result(timeout=10.0)
        until(lambda: t2 not in harness.assistant._retiring, "t2 did not finish retiring")

        # Disk recovers; trigger retry on reopen or on quit.
        disk.full = False
        if trigger == "reopen":
            harness.switch("/project/open", {"folder": str(project_folder)})

    ts = ThreadStore(config_dir())
    all_threads = [r for s in ts.list(project_folder) if (r := ts.get(project_folder, s.id)) is not None]
    assert len(all_threads) == 2
    main = ts.get(project_folder, thread_id)
    assert main is not None
    assert "msg3" in [e["text"] for e in main.entries]
    assert main.session_id == "sess-2"
    copy = next(r for r in all_threads if r.id != thread_id)
    assert "msg2" in [e["text"] for e in copy.entries]
    assert copy.session_id is None
    assert copy.agent_folder is None
    assert not state.assistant.holds_unsaved(project_folder)


def test_continued_and_left_without_new_message_keeps_earlier_unsaved_message(app: App, disk: Disk) -> None:
    """Continuing and leaving without writing anything still preserves the earlier message once."""
    thread_id = new_id()
    t1, a1, fut1 = app.start_session(thread_id=thread_id, session_id="sess-1")
    app.say(a1, "msg1")
    app.finish_turn(a1)
    saved1 = app.thread_store.get(app.folder, thread_id)
    assert saved1 is not None

    # Disk refuses: send msg2, switch, let t1 end.
    disk.full = True
    app.say(a1, "msg2")
    other = app.tmp_path / "other"
    app.switch("/project/create", {"folder": str(other)})
    app.release_agent(a1)
    fut1.result(timeout=10.0)
    until(lambda: t1 not in app.assistant._retiring, "t1 did not finish retiring")

    # Reopen while disk still refuses, continue thread_id, send NO new message, and leave.
    app.switch("/project/open", {"folder": str(app.folder)})
    t2, a2, fut2 = app.start_session(thread_id=thread_id, session_id="sess-2", resume_record=saved1)
    app.switch("/project/open", {"folder": str(other)})
    app.release_agent(a2)
    fut2.result(timeout=10.0)
    until(lambda: t2 not in app.assistant._retiring, "t2 did not finish retiring")

    # Disk recovers; reopen -> msg2 must end up in a file, once, and unsaved mark clears.
    disk.full = False
    app.switch("/project/open", {"folder": str(app.folder)})
    all_threads = app.threads()
    with_msg2 = [r for r in all_threads if any(e.get("text") == "msg2" for e in r.entries)]
    assert len(with_msg2) == 1
    assert not app.assistant.holds_unsaved(app.folder)


def test_open_unrelated_project_does_not_wait_and_kept_retry_is_bounded(
    app: App, disk: Disk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B2: opening an unrelated project skips `_saving`, and retrying a slow kept save is bounded.

    Verified by execution order rather than a tight wall-clock threshold: each switch returns while
    the held save is still blocked in `Disk.save`, with a generous 10 s anti-hang limit.
    """

    def start_switch(url: str, body: dict[str, Any]) -> tuple[threading.Thread, list[BaseException]]:
        err: list[BaseException] = []

        def run() -> None:
            try:
                app.switch(url, body)
            except BaseException as exc:
                err.append(exc)

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        return worker, err

    def finish_switch(worker: threading.Thread, err: list[BaseException], what: str) -> None:
        worker.join(10.0)
        assert not worker.is_alive(), f"timed out after 10s waiting for {what}"
        if err:
            raise err[0]

    # Part 1: unrelated create finishes while another save is held, even with a 30 s retry budget.
    monkeypatch.setattr(service, "HISTORY_MOVE_WAIT", 30.0)
    _t1, a1, fut1 = app.start_session(session_id="sess-slow")
    disk.hold = release1 = threading.Event()
    sender = threading.Thread(target=app.say, args=(a1, "slow msg"), daemon=True)
    sender.start()
    switch1: threading.Thread | None = None
    try:
        assert disk.holding.wait(10.0), "first save did not reach Disk.save"
        other = app.tmp_path / "other"
        switch1, err1 = start_switch("/project/create", {"folder": str(other)})
        finish_switch(switch1, err1, "unrelated project create")
        assert disk.in_hold.is_set(), "unrelated create waited for the held save to finish"
    finally:
        release1.set()
        sender.join(10.0)
        if switch1 is not None:
            switch1.join(10.0)
    app.release_agent(a1)
    fut1.result(timeout=10.0)

    # Part 2: create a kept unsaved record for app.folder, hold its reopen retry, and verify open
    # returns while the retry is still held.
    monkeypatch.setattr(service, "HISTORY_MOVE_WAIT", 2.0)
    app.switch("/project/open", {"folder": str(app.folder)})
    t2, a2, fut2 = app.start_session(session_id="sess-kept")
    disk.full = True
    app.say(a2, "kept slow retry")
    app.switch("/project/open", {"folder": str(other)})
    app.release_agent(a2)
    fut2.result(timeout=10.0)
    until(lambda: t2 not in app.assistant._retiring, "t2 did not finish retiring")

    disk.full = False
    disk.holding.clear()
    disk.hold = release2 = threading.Event()
    switch2: threading.Thread | None = None
    try:
        switch2, err2 = start_switch("/project/open", {"folder": str(app.folder)})
        finish_switch(switch2, err2, "reopen with slow kept retry")
        assert disk.holding.wait(5.0), "reopen must attempt the kept retry"
        assert disk.in_hold.is_set(), "reopen waited for the held retry to finish"
    finally:
        release2.set()
        if switch2 is not None:
            switch2.join(10.0)


def test_transient_read_lock_retries_without_creating_second_conversation(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B3: a briefly locked file retries before treating it as unreadable, avoiding a duplicate."""
    thread_id = new_id()
    t1, a1, fut1 = app.start_session(thread_id=thread_id, session_id="sess-lock")
    app.say(a1, "first message")
    app.finish_turn(a1)
    app.say(a1, "second message")
    app.assistant._new("agent", text="reply before switch")

    target_name = f"{thread_id}.json"
    real_read_text = Path.read_text
    blocked_calls = 0
    locked = True

    def flaky_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        nonlocal blocked_calls, locked
        if self.name == target_name and locked:
            blocked_calls += 1
            if blocked_calls >= 3:
                locked = False
            raise PermissionError(13, "sharing violation")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", flaky_read_text)
    other = app.tmp_path / "other"
    app.switch("/project/create", {"folder": str(other)})
    app.release_agent(a1)
    fut1.result(timeout=10.0)
    until(lambda: t1.record is None, "t1 did not finish saving")
    # Release the lock before listing so a missing retry cannot hide the original file behind it.
    locked = False

    assert blocked_calls > 0, "test must actually hit the transient read lock"
    all_threads = app.threads()
    assert len(all_threads) == 1, f"expected 1 conversation after transient lock, got {len(all_threads)}"
    assert "reply before switch" in [e["text"] for e in all_threads[0].entries]


def test_late_save_does_not_overwrite_unreadable_file(app: App) -> None:
    """B4: a damaged/unreadable existing file is never overwritten; late save writes a separate copy."""
    thread_id = new_id()
    t1, a1, fut1 = app.start_session(thread_id=thread_id, session_id="sess-unreadable")
    app.say(a1, "saved before corruption")
    app.finish_turn(a1)
    app.say(a1, "unsaved after corruption")

    other = app.tmp_path / "other"
    path = app.thread_store._file(app.folder, thread_id)
    # Corrupt the file on disk before switching so _save_retired sees an unreadable file.
    path.write_text("{damaged json", encoding="utf-8")
    app.switch("/project/create", {"folder": str(other)})
    app.release_agent(a1)
    fut1.result(timeout=10.0)
    until(lambda: t1.record is None, "t1 did not settle")

    assert path.read_text(encoding="utf-8") == "{damaged json", "damaged file must stay untouched"
    all_threads = app.threads()
    assert len(all_threads) == 1
    copy = all_threads[0]
    assert copy.id != thread_id
    assert "unsaved after corruption" in [e["text"] for e in copy.entries]
    assert copy.session_id is None
    assert copy.agent_folder is None


def test_late_save_compares_entry_text_when_ids_match(app: App, disk: Disk) -> None:
    """B4: when entry ids match but the old record has longer text, late save writes a separate copy."""
    thread_id = new_id()
    t1, a1, fut1 = app.start_session(thread_id=thread_id, session_id="sess-stream")
    app.say(a1, "hello")
    stream_entry = app.assistant._new("agent", text="partial")
    app.finish_turn(a1)
    saved1 = app.thread_store.get(app.folder, thread_id)
    assert saved1 is not None

    # Extend the same entry id with more text while disk refuses, then switch and let the
    # background retirement attempts fail before disk recovers.
    disk.full = True
    app.assistant._put(stream_entry.model_copy(update={"text": "partial and full streamed answer"}), t1)
    other = app.tmp_path / "other"
    app.switch("/project/create", {"folder": str(other)})
    fut1.result(timeout=10.0)
    until(lambda: t1 not in app.assistant._retiring, "t1 did not finish retiring")
    assert t1.retired and t1.record is not None

    # Write a newer file on disk that still has the shorter text for the same entry id.
    disk.full = False
    newer = saved1.model_copy(update={"updated": t1.record.updated + 5.0})
    app.thread_store.save(app.folder, newer)

    app.assistant._save_retired(t1)
    until(lambda: t1.record is None, "t1 did not settle")

    all_threads = app.threads()
    assert len(all_threads) == 2, "longer text on matching entry id must be kept as a separate copy"
    copy = next(r for r in all_threads if r.id != thread_id)
    assert any(e.get("text") == "partial and full streamed answer" for e in copy.entries)
    assert copy.session_id is None
    assert copy.agent_folder is None


def test_save_as_after_stop_moves_kept_unsaved_conversation_to_saved_project(app: App, disk: Disk) -> None:
    """C1: Save as after Stop moves kept unsaved records to the saved project so its list shows them."""
    thread_id = new_id()
    t1, a1, fut1 = app.start_session(thread_id=thread_id, session_id="sess-stop")
    disk.full = True
    app.say(a1, "kept after stop")

    assert app.post("/assistant/stop").status_code == 202
    app.release_agent(a1)
    fut1.result(timeout=10.0)
    until(
        lambda: t1 not in app.assistant._retiring and app.assistant.status().state == "stopped",
        "stopped thread did not settle",
    )
    assert app.thread_store.get(app.folder, thread_id) is None
    assert app.assistant.holds_unsaved(app.folder)

    # Disk recovers and user chooses Save as: the kept conversation must appear in target's history.
    disk.full = False
    target = app.tmp_path / "saved-after-stop"
    app.switch("/project/save-as", {"folder": str(app.folder), "target": str(target)})

    saved = app.thread_store.get(target, thread_id)
    assert saved is not None
    assert [e["text"] for e in saved.entries] == ["kept after stop"]
    assert app.thread_store.get(app.folder, thread_id) is None
    assert not app.assistant.holds_unsaved(app.folder)
    assert not app.assistant.holds_unsaved(target)


# ------------------------------------------------------------------ Additional late-save edge cases


def test_stop_at_max_entries_or_replaced_card_does_not_split_conversation(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review 2 A1: trimming at MAX_ENTRIES or replacing a card never splits a healthy conversation."""
    monkeypatch.setattr(service, "MAX_ENTRIES", 4)
    thread_id = new_id()
    t1, a1, fut1 = app.start_session(thread_id=thread_id, session_id="sess-trim")
    app.say(a1, "m1")
    app.assistant._new("agent", text="a1")
    app.finish_turn(a1)
    app.say(a1, "m2")
    app.assistant._new("agent", text="a2")
    app.finish_turn(a1)
    # Now at MAX_ENTRIES (4). Send m3 and stop during the answer so the oldest entry is trimmed.
    app.say(a1, "m3")
    app.assistant._new("agent", text="partial a3")
    assert app.post("/assistant/stop").status_code == 202
    app.release_agent(a1)
    fut1.result(timeout=10.0)
    until(lambda: t1.record is None and app.assistant.status().state == "stopped", "t1 did not stop")
    assert len(app.threads()) == 1, "trimming at MAX_ENTRIES must not create a second conversation"

    # Also test replacing a tool/plan card before the next save.
    thread_id2 = new_id()
    t2, a2, fut2 = app.start_session(thread_id=thread_id2, session_id="sess-card")
    app.say(a2, "use tool")
    card = service.AssistantEntry(id="tool-1", kind="tool", title="t", detail="old detail", status="pending")
    app.assistant._put(card, t2)
    app.finish_turn(a2)
    app.assistant._put(card.model_copy(update={"detail": "replaced detail", "status": "completed"}), t2)
    assert app.post("/assistant/stop").status_code == 202
    app.release_agent(a2)
    fut2.result(timeout=10.0)
    until(lambda: t2.record is None and app.assistant.status().state == "stopped", "t2 did not stop")
    assert len(app.threads()) == 2, "replacing a card must not split its conversation"


def test_save_as_moves_newer_saved_and_older_kept_conversations_without_warning(app: App, disk: Disk) -> None:
    """Review 2 B1: move_history runs before relocate_unsaved so both conversations move with no warning."""
    thread_id = new_id()
    t1, a1, fut1 = app.start_session(thread_id=thread_id, session_id="sess-1")
    app.say(a1, "msg1")
    app.finish_turn(a1)
    saved1 = app.thread_store.get(app.folder, thread_id)
    assert saved1 is not None

    # Disk refuses: send msg2 and Stop -> kept in _unsaved_records.
    disk.full = True
    app.say(a1, "msg2")
    assert app.post("/assistant/stop").status_code == 202
    app.release_agent(a1)
    fut1.result(timeout=10.0)
    until(
        lambda: t1 not in app.assistant._retiring and app.assistant.status().state == "stopped",
        "t1 did not stop",
    )

    # Disk recovers: continue the conversation with msg3 and Stop -> saved under thread_id.
    disk.full = False
    t2, a2, fut2 = app.start_session(thread_id=thread_id, session_id="sess-2", resume_record=saved1)
    app.say(a2, "msg3")
    app.finish_turn(a2)
    assert app.post("/assistant/stop").status_code == 202
    app.release_agent(a2)
    fut2.result(timeout=10.0)
    until(
        lambda: t2 not in app.assistant._retiring and app.assistant.status().state == "stopped",
        "t2 did not stop",
    )

    # Save as: both conversations (msg3 on thread_id, msg2 on separate copy) must move with no warning.
    target = app.tmp_path / "saved-both"
    view = app.switch("/project/save-as", {"folder": str(app.folder), "target": str(target)})
    assert view["warning"] is None, f"unexpected Save as warning: {view['warning']}"
    moved = app.threads(target)
    assert len(moved) == 2
    texts = [e.get("text") for r in moved for e in r.entries]
    assert "msg3" in texts and "msg2" in texts
    assert not app.assistant.holds_unsaved(target)
    assert not app.assistant.holds_unsaved(app.folder)


def test_invalid_utf8_file_ends_session_and_saves_separate_copy(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review 2 B2: non-UTF-8 bytes in an existing file never abort shutdown; session ends and copy saves."""
    monkeypatch.setattr(service, "SHUTDOWN_GRACE_SEC", 0.3)
    thread_id = new_id()
    t1, a1, fut1 = app.start_session(thread_id=thread_id, session_id="sess-utf8")
    app.say(a1, "before bad bytes")
    app.finish_turn(a1)
    app.say(a1, "saved as copy")

    path = app.thread_store._file(app.folder, thread_id)
    path.write_bytes(b"\xff\xfe\xfd\x80")

    other = app.tmp_path / "other"
    app.switch("/project/create", {"folder": str(other)})
    until(lambda: fut1.done(), "session did not end after invalid UTF-8 file", seconds=5.0)
    until(lambda: t1 not in app.assistant._retiring and t1.record is None, "shutdown did not finish")

    assert path.read_bytes() == b"\xff\xfe\xfd\x80", "corrupted file must stay untouched"
    all_threads = app.threads()
    assert len(all_threads) == 1
    assert all_threads[0].id != thread_id
    assert "saved as copy" in [e["text"] for e in all_threads[0].entries]
    assert not app.assistant.holds_unsaved(app.folder)


def test_slow_retry_does_not_clear_record_relocated_by_save_as(
    app: App, disk: Disk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review 2 C1: a slow retry writing to the old folder does not clear a record relocated by Save as."""
    monkeypatch.setattr(service, "HISTORY_MOVE_WAIT", 0.2)
    thread_id = new_id()
    t1, a1, fut1 = app.start_session(thread_id=thread_id, session_id="sess-c1")
    disk.full = True
    app.say(a1, "relocated during slow retry")
    other = app.tmp_path / "other"
    app.switch("/project/create", {"folder": str(other)})
    app.release_agent(a1)
    fut1.result(timeout=10.0)
    until(lambda: t1 not in app.assistant._retiring, "t1 did not finish retiring")

    # Reopen with a held slow retry; open returns after 0.2 s while the retry is still in Disk.save.
    disk.full = False
    disk.hold = release = threading.Event()
    target = app.tmp_path / "saved-c1"
    try:
        app.switch("/project/open", {"folder": str(app.folder)})
        assert disk.holding.wait(5.0), "slow retry did not reach Disk.save"
        # Save as while slow retry holds _saving; relocate_unsaved repoints the kept record to target
        # and its own retry waits on _saving for at most 0.2 s.
        app.switch("/project/save-as", {"folder": str(app.folder), "target": str(target)})
    finally:
        release.set()

    # After the slow retry finishes writing to old folder, it must NOT have cleared target's record/mark.
    # Reopening target saves it into target (or relocate_unsaved's worker already did once released).
    app.switch("/project/open", {"folder": str(other)})
    app.switch("/project/open", {"folder": str(target)})
    saved = app.thread_store.get(target, thread_id)
    assert saved is not None, "relocated record must survive the stale slow retry and save to target"
    assert [e["text"] for e in saved.entries] == ["relocated during slow retry"]
    assert not app.assistant.holds_unsaved(target)


def test_older_late_save_respects_newer_kept_record_in_memory(app: App, disk: Disk) -> None:
    """Review 2: removing the newer_pending check fails when the older retired thread retries first."""
    thread_id = new_id()
    t1, a1, fut1 = app.start_session(thread_id=thread_id, session_id="sess-1")
    app.say(a1, "msg1")
    app.finish_turn(a1)
    saved1 = app.thread_store.get(app.folder, thread_id)
    assert saved1 is not None

    disk.full = True
    app.say(a1, "msg2")
    other = app.tmp_path / "other"
    app.switch("/project/create", {"folder": str(other)})
    app.release_agent(a1)
    fut1.result(timeout=10.0)
    until(lambda: t1 not in app.assistant._retiring, "t1 did not finish retiring")

    # Continue and leave with msg3 while disk still refuses -> newer record is kept in memory.
    app.switch("/project/open", {"folder": str(app.folder)})
    t2, a2, fut2 = app.start_session(thread_id=thread_id, session_id="sess-2", resume_record=saved1)
    app.say(a2, "msg3")
    app.switch("/project/open", {"folder": str(other)})
    app.release_agent(a2)
    fut2.result(timeout=10.0)
    until(lambda: t2 not in app.assistant._retiring, "t2 did not finish retiring")

    # Disk recovers; explicitly run the OLDER record's late save BEFORE the newer one writes to disk.
    disk.full = False
    app.assistant._save_retired(t1)
    app.assistant._save_retired(t2)
    app.assistant.flush_unsaved()

    all_threads = app.threads()
    assert len(all_threads) == 2
    texts = [e.get("text") for r in all_threads for e in r.entries]
    assert "msg2" in texts and "msg3" in texts


def test_retry_and_discard_do_not_resolve_paths_under_service_lock(
    app: App, disk: Disk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review 2: holding Path.resolve during retry_unsaved or discard_project never blocks status()."""
    t1, a1, fut1 = app.start_session(session_id="sess-lock-check")
    disk.full = True
    app.say(a1, "kept for lock check")
    other = app.tmp_path / "other"
    app.switch("/project/create", {"folder": str(other)})
    app.release_agent(a1)
    fut1.result(timeout=10.0)
    until(lambda: t1 not in app.assistant._retiring, "t1 did not finish retiring")

    real_resolve = Path.resolve
    in_resolve = threading.Event()
    release_resolve = threading.Event()
    armed = {"on": False}

    def slow_resolve(self: Path, strict: bool = False) -> Path:
        if armed["on"] and self == app.folder:
            armed["on"] = False
            in_resolve.set()
            release_resolve.wait(5.0)
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", slow_resolve)

    # Check retry_unsaved does not hold _lock while resolving paths.
    armed["on"] = True
    worker = threading.Thread(target=app.assistant.retry_unsaved, args=(other,), daemon=True)
    worker.start()
    try:
        assert in_resolve.wait(5.0), "retry_unsaved did not call Path.resolve"
        done = threading.Event()

        def read_status() -> None:
            app.assistant.status(entries=False)
            done.set()

        reader = threading.Thread(target=read_status, daemon=True)
        reader.start()
        assert done.wait(1.0), "status() blocked on _lock while retry_unsaved resolved a path"
        reader.join(1.0)
    finally:
        release_resolve.set()
        worker.join(5.0)

    # Check discard_project does not hold _lock while resolving paths (pass a different casing/path so
    # `_same_project` invokes `Path.resolve()`).
    in_resolve.clear()
    release_resolve.clear()
    armed["on"] = True
    worker2 = threading.Thread(target=app.assistant.discard_project, args=(other,), daemon=True)
    worker2.start()
    try:
        assert in_resolve.wait(5.0), "discard_project did not call Path.resolve"
        done2 = threading.Event()

        def read_status2() -> None:
            app.assistant.status(entries=False)
            done2.set()

        reader2 = threading.Thread(target=read_status2, daemon=True)
        reader2.start()
        assert done2.wait(1.0), "status() blocked on _lock while discard_project resolved a path"
        reader2.join(1.0)
    finally:
        release_resolve.set()
        worker2.join(5.0)
