"""A slow save of one conversation holds back no other one, and everything the locks protect stays.

`held_write` blocks the last step of a save, the replacing of the file, so the locks of both
`AssistantService` and `ThreadStore` are held as on a disk that does not answer.
"""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from direct_python import PYTHON
from test_assistant_save_nonblocking import DEFAULT_WAIT, App, app, until

from komadirector import fileio
from komadirector.assistant import history
from komadirector.assistant.history import ConversationLocks, ThreadRecord, ThreadStore, new_id

__all__ = ["app"]  # fixture

Hold = Callable[[str], tuple[threading.Event, threading.Event]]


@pytest.fixture
def held_write(monkeypatch: pytest.MonkeyPatch) -> Iterator[Hold]:
    """`hold(thread_id)` blocks the next write of that conversation: (it is there, let it go on)."""
    holds: dict[str, tuple[threading.Event, threading.Event]] = {}
    releases: list[threading.Event] = []
    real = fileio.replace_file

    def replace_file(src: Any, dst: Any) -> None:
        held = holds.pop(Path(dst).stem, None)
        if held is not None:
            held[0].set()
            assert held[1].wait(60), "the test did not let the write go on"
        real(src, dst)

    monkeypatch.setattr(history, "replace_file", replace_file)

    def hold(thread_id: str) -> tuple[threading.Event, threading.Event]:
        holds[thread_id] = (threading.Event(), threading.Event())
        releases.append(holds[thread_id][1])
        return holds[thread_id]

    yield hold
    for release in releases:
        release.set()


def record(folder: Path, text: str, *, thread_id: str | None = None, updated: float = 1.0) -> ThreadRecord:
    return ThreadRecord(
        id=thread_id or new_id(),
        title=text,
        created=1.0,
        updated=updated,
        messages=1,
        project=str(folder),
        entries=[{"id": "e1", "kind": "user", "text": text}],
    )


def texts(saved: ThreadRecord | None) -> list[Any]:
    assert saved is not None, "the conversation has no file"
    return [e["text"] for e in saved.entries]


def background(call: Callable[[], Any]) -> threading.Thread:
    worker = threading.Thread(target=call, daemon=True)
    worker.start()
    return worker


def unsaved(app: App, folder: Path, text: str, instance: int, updated: float = 1.0) -> ThreadRecord:
    """A conversation whose saves all failed, kept in memory."""
    kept = record(folder, text, updated=updated)
    with app.assistant._lock:
        app.assistant._unsaved_records[instance] = kept
        app.assistant._unsaved[instance] = folder
    return kept


def test_a_new_conversation_works_while_the_last_one_is_still_written(app: App, held_write: Hold) -> None:
    """Start, message, answer and the end of the turn, all while the earlier project's save hangs."""
    first, other = app.folder, app.tmp_path / "other"
    _, agent, _, slow = app.start_session()
    writes, release = held_write(slow)
    sender = background(lambda: app.post("/assistant/prompt", {"text": "slow"}, seconds=60))
    assert writes.wait(DEFAULT_WAIT), "the first conversation was not written"
    app.switch("/project/create", {"folder": str(other)})

    _, quick_agent, _, quick = app.start_session(folder=other)
    app.say(quick_agent, "quick")
    app.assistant._new("agent", text="answer")
    app.finish_turn(quick_agent)
    assert texts(app.saved(quick, other)) == ["quick", "answer"]
    assert not release.is_set() and app.saved(slow, first) is None, "the first one is still being written"

    release.set()
    app.portal_call(agent.answer.set, what="ending the first conversation")
    sender.join(DEFAULT_WAIT)
    until(lambda: not app.assistant._retiring, "the first conversation to end")
    assert texts(app.saved(slow, first)) == ["slow"]
    assert not app.assistant.holds_unsaved(first) and not app.assistant.holds_unsaved(other)


def test_quitting_saves_the_conversation_on_screen_while_another_write_hangs(
    app: App, held_write: Hold
) -> None:
    """The app can be ended by force as soon as this one is saved: it must not wait behind the other."""
    first, other = app.folder, app.tmp_path / "other"
    _, agent, _, slow = app.start_session()
    app.say(agent, "slow")
    writes, release = held_write(slow)
    app.switch("/project/create", {"folder": str(other)})
    assert writes.wait(DEFAULT_WAIT), "the end of the first conversation was not written"
    _, _, _, quick = app.start_session(folder=other)
    assert app.post("/assistant/prompt", {"text": "quick"}).status_code == 204
    app.assistant._new("agent", text="half an answer")
    quitting = background(lambda: app.portal_call(app.assistant.stop, what="quit", seconds=60))
    until(lambda: len(texts(app.saved(quick, other))) == 2, "the conversation on screen to be saved")
    assert texts(app.saved(quick, other)) == ["quick", "half an answer"]
    assert texts(app.saved(slow, first)) == ["slow"], "what it had on disk before stays whole"
    assert not release.is_set()
    release.set()
    for held in app.agents:
        app.portal_call(held.answer.set, what="ending a session")
    quitting.join(3 * DEFAULT_WAIT)
    assert not quitting.is_alive()


def test_another_conversation_is_deleted_while_one_is_written(app: App, held_write: Hold) -> None:
    old = record(app.folder, "old")
    app.thread_store.save(app.folder, old)
    _, _, _, slow = app.start_session()
    writes, release = held_write(slow)
    sender = background(lambda: app.post("/assistant/prompt", {"text": "slow"}, seconds=60))
    assert writes.wait(DEFAULT_WAIT), "the conversation was not written"
    assert app.delete(f"/assistant/threads/{old.id}").status_code == 204
    assert app.saved(old.id) is None
    release.set()
    sender.join(DEFAULT_WAIT)
    assert texts(app.saved(slow)) == ["slow"]


@pytest.mark.parametrize("how", ["quit", "reopen"])
def test_a_save_that_hangs_holds_back_no_other_unsaved_conversation(
    app: App, held_write: Hold, how: str
) -> None:
    """The worst end: one conversation's write never ends. The others are on disk all the same."""
    hangs = unsaved(app, app.folder, "hangs", 901, updated=3.0)
    others = [unsaved(app, app.folder, f"kept {i}", 902 + i, updated=2.0 - i) for i in range(2)]
    writes, _ = held_write(hangs.id)

    def save() -> None:
        with app.assistant._saving.hold(hangs.id):
            app.thread_store.save(app.folder, hangs)

    saver = background(save)
    assert writes.wait(DEFAULT_WAIT)
    if how == "quit":
        app.assistant.flush_unsaved(timeout=0.5)
    else:
        app.assistant.retry_unsaved(app.folder, timeout=0.5)
    assert [texts(app.saved(r.id)) for r in others] == [["kept 0"], ["kept 1"]]
    assert list(app.assistant._unsaved_records.values()) == [hangs], "the one that hangs is still kept"
    assert app.assistant.holds_unsaved(app.folder)
    assert saver.is_alive()


def test_a_retry_that_waited_does_not_bring_a_deleted_conversation_back(app: App) -> None:
    kept = unsaved(app, app.folder, "deleted", 901)
    app.thread_store.save(app.folder, kept)
    with app.assistant._saving.hold(kept.id):
        retry = background(lambda: app.assistant.flush_unsaved(timeout=DEFAULT_WAIT))
        until(lambda: app.assistant._saving._locks[kept.id][1] > 1, "the retry to wait for the lock")
        assert app.assistant.delete_thread(app.folder, kept.id)
    retry.join(DEFAULT_WAIT)
    assert app.saved(kept.id) is None
    assert not app.assistant.holds_unsaved(app.folder)


def test_a_conversation_being_written_is_not_dropped_as_the_oldest(
    tmp_path: Path, held_write: Hold, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its file is the oldest until the write ends; dropping it then would take the new text."""
    monkeypatch.setattr(history, "MAX_THREADS", 2)
    store, project = ThreadStore(tmp_path / "config"), tmp_path / "project"
    old = record(project, "old", updated=1.0)
    store.save(project, old)
    writes, release = held_write(old.id)
    newer = old.model_copy(update={"updated": 9.0, "title": "newer"})
    saver = background(lambda: store.save(project, newer))
    assert writes.wait(DEFAULT_WAIT)
    for i in range(3):
        store.save(project, record(project, f"t{i}", updated=2.0 + i))
    assert texts(store.get(project, old.id)) == ["old"], "an app that ended now would have lost it"
    release.set()
    saver.join(DEFAULT_WAIT)
    assert [t.title for t in store.list(project)] == ["newer", "t2"]


def test_a_conversation_saved_since_it_was_listed_is_not_dropped(tmp_path: Path) -> None:
    store, project = ThreadStore(tmp_path / "config"), tmp_path / "project"
    store.save(project, record(project, "old", thread_id="0" * 16))
    (listed,) = store.list(project)
    store.save(project, record(project, "newer", thread_id="0" * 16, updated=2.0))
    store._drop_old(project, listed)
    assert texts(store.get(project, "0" * 16)) == ["newer"]


def test_an_old_conversation_that_cannot_be_dropped_does_not_fail_the_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(history, "MAX_THREADS", 1)
    store, project = ThreadStore(tmp_path / "config"), tmp_path / "project"
    old, new = record(project, "old"), record(project, "new", updated=2.0)
    store.save(project, old)

    def refused(*_: Any, **__: Any) -> None:
        raise PermissionError(13, "in use")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", refused)
        store.save(project, new)
    assert texts(store.get(project, new.id)) == ["new"] and texts(store.get(project, old.id)) == ["old"]
    assert any("was not dropped (PermissionError" in r.getMessage() for r in caplog.records)
    store.save(project, new)
    assert [t.id for t in store.list(project)] == [new.id], "the next save drops it"


KILLED_WHILE_WRITING = """
import sys, threading, time
from pathlib import Path
from komadirector.assistant import history
from komadirector.assistant.history import ThreadRecord, ThreadStore

store, project, done, held = ThreadStore(Path(sys.argv[1])), Path(sys.argv[2]), sys.argv[3], sys.argv[4]
real = history.replace_file
waiting = threading.Event()

def replace_file(src, dst):
    if Path(dst).stem == held:
        waiting.set()
        time.sleep(600)
    real(src, dst)

history.replace_file = replace_file

def write(thread_id):
    old = store.get(project, thread_id)
    entries = [*old.entries, {"id": "e2", "kind": "user", "text": "more"}]
    store.save(project, old.model_copy(update={"entries": entries, "updated": 2.0}))

threading.Thread(target=write, args=(held,), daemon=True).start()
waiting.wait(60)
write(done)
print("written", flush=True)
time.sleep(600)
"""


def test_the_app_killed_while_two_conversations_are_written_keeps_both_whole(tmp_path: Path) -> None:
    """The one that was done has its new text; the one under way still has all it had before."""
    store, project = ThreadStore(tmp_path / "config"), tmp_path / "project"
    done, held = record(project, "done"), record(project, "held")
    for r in (done, held):
        store.save(project, r)
    child = subprocess.Popen(
        [PYTHON, "-c", KILLED_WHILE_WRITING, str(store.root), str(project), done.id, held.id],
        stdout=subprocess.PIPE,
        text=True,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "written"
    finally:
        child.kill()
        child.communicate(timeout=DEFAULT_WAIT)
    assert texts(store.get(project, done.id)) == ["done", "more"]
    assert texts(store.get(project, held.id)) == ["held"]
    assert history.has_conversation(store.root, project)


def test_locks_are_apart_for_each_conversation_and_gone_when_unused() -> None:
    locks = ConversationLocks()
    got: list[bool] = []

    def tries(thread_id: str, timeout: float) -> None:
        background(lambda: got.append(locks.acquire(thread_id, timeout))).join(DEFAULT_WAIT)

    with locks.hold("a"):
        with locks.hold("a"):  # again by the same thread
            tries("a", 0)
            tries("a", 0.05)
        assert got == [False, False]
        with locks.hold("b"):
            pass
        assert list(locks._locks) == ["a"]
    assert locks._locks == {}
    assert locks.acquire("a", 0)
    locks.release("a")
    assert locks._locks == {}


def test_the_writes_of_one_conversation_keep_their_order(app: App, held_write: Hold) -> None:
    """The end of a conversation waits for its own write under way and is written after it."""
    thread, agent, _, tid = app.start_session()
    writes, release = held_write(tid)
    sender = background(lambda: app.post("/assistant/prompt", {"text": "first"}, seconds=60))
    assert writes.wait(DEFAULT_WAIT)
    app.assistant._new("agent", text="answer")
    assert app.post("/assistant/stop").status_code == 202
    until(lambda: thread.retired, "the conversation to end")
    time.sleep(0.1)
    assert app.saved(tid) is None and thread in app.assistant._retiring
    release.set()
    sender.join(DEFAULT_WAIT)
    app.portal_call(agent.answer.set, what="ending the turn")
    until(lambda: thread not in app.assistant._retiring, "the end to be saved")
    assert texts(app.saved(tid)) == ["first", "answer"]
