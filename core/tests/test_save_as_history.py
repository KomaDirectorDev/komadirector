"""Save as counts as saved from the moment the new folder is open.

What follows (moving the assistant's past conversations, Recent, the original's saved mark, the
events) may fail step by step: every other step still runs, the request succeeds with a warning, and
a conversation that could not be moved stays where it was until its project is opened again.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from komadirector.__main__ import _open_on_launch
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import CoreState
from komadirector.assistant import history, service
from komadirector.assistant.history import MoveResult, ThreadRecord, ThreadStore
from komadirector.project import untitled

TOKEN = "test-token"
A, B, C = "a" * 16, "b" * 16, "c" * 16


def record(thread_id: str, project: Path, updated: float = 1.0, title: str = "t") -> ThreadRecord:
    return ThreadRecord(id=thread_id, title=title, created=1.0, updated=updated, project=str(project))


def ids(store: ThreadStore, project: Path) -> list[str]:
    return sorted(t.id for t in store.list(project))


def block(store: ThreadStore, project: Path) -> Path:
    """Put a plain file where the project's thread folder belongs, so every write there really fails."""
    path = store.root / history.THREADS_DIR / history.project_key(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("in the way", encoding="utf-8")
    return path


@dataclass
class App:
    state: CoreState
    client: TestClient
    tmp: Path
    events: list[dict[str, Any]] = field(default_factory=list)
    shell: list[Path | None] = field(default_factory=list)

    @property
    def store(self) -> ThreadStore:
        assert self.state.assistant.history is not None
        return self.state.assistant.history

    def change(self, method: str, url: str, body: dict[str, Any] | None = None) -> Response:
        """A change as the UI sends it: named for the project opening it is made in."""
        opening = {"X-Project-Opening": self.state.current_opening()}
        return self.client.request(method, url, json=body, headers=opening)

    def untitled(self) -> Path:
        response = self.change("POST", "/project/untitled")
        assert response.status_code == 200, response.text
        return Path(response.json()["folder"])

    def save_as(self, source: Path, target: Path) -> dict[str, Any]:
        self.events.clear()
        self.shell.clear()
        response = self.change("POST", "/project/save-as", {"folder": str(source), "target": str(target)})
        assert response.status_code == 200, response.text
        body: dict[str, Any] = response.json()
        return body

    def ops(self) -> list[str]:
        return [str(e.get("op") or e["type"]) for e in self.events]


@pytest.fixture
def app(tmp_path: Path) -> Iterator[App]:
    state = CoreState()
    api = create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state)
    with TestClient(api, headers={"Authorization": f"Bearer {TOKEN}"}) as client:
        a = App(state, client, tmp_path)
        real = state.events.publish

        def publish(event: dict[str, Any]) -> None:
            a.events.append(event)
            real(event)

        state.events.publish = publish  # type: ignore[method-assign]
        state.on_project_switched = a.shell.append
        yield a


def recent(app: App) -> list[Path]:
    return [Path(r["folder"]) for r in app.client.get("/settings").json()["recentProjects"]]


def test_save_as_succeeds_with_a_warning_when_the_history_cannot_be_moved(app: App) -> None:
    """The old code answered with a failure and skipped Recent, the shell, the mark and the event."""
    source, target = app.untitled(), app.tmp / "saved"
    app.store.save(source, record(A, source))
    in_the_way = block(app.store, target)

    body = app.save_as(source, target)

    assert "still with the original project. Opening the saved project again tries" in body["warning"]
    assert Path(app.client.get("/project").json()["folder"]) == target
    assert recent(app)[0] == target
    assert app.shell == [target]
    assert untitled.is_saved(source)
    assert untitled.read_save_as_journal() is None
    assert "project.save-as" in app.ops() and "settings.changed" in app.ops()
    assert not app.state.is_saving
    assert ids(app.store, source) == [A]  # still where it was

    # Opening the project again moves it, once the folder can be written.
    app.change("POST", "/project/close").raise_for_status()
    in_the_way.unlink()
    app.change("POST", "/project/open", {"folder": str(target)}).raise_for_status()
    assert ids(app.store, target) == [A]
    assert ids(app.store, source) == []
    moved = app.store.get(target, A)
    assert moved is not None and moved.project == str(target)


@pytest.mark.parametrize("step", ["history", "recent", "shell", "mark", "event"])
def test_one_failing_step_after_the_save_does_not_stop_the_others(
    app: App, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """Any error, not only a disk one: the others are done and the answer says what was not."""
    source, target = app.untitled(), app.tmp / "saved"
    app.store.save(source, record(A, source))

    def boom(*_: Any, **__: Any) -> None:
        raise RuntimeError("a step after the save failed for the test")

    if step == "history":
        monkeypatch.setattr(app.store, "move_project", boom)
    elif step == "recent":
        monkeypatch.setattr(app.state.settings, "touch_recent", boom)
    elif step == "shell":
        app.state.on_project_switched = boom
    elif step == "mark":
        monkeypatch.setattr(untitled, "mark_saved", boom)
    else:
        import komadirector.api.project_routes as project_routes

        monkeypatch.setattr(project_routes, "project_changed", boom)

    assert app.save_as(source, target)["warning"]

    assert (ids(app.store, target) == [A]) == (step != "history")
    assert (target in recent(app)) == (step != "recent")
    assert (app.shell == [target]) == (step != "shell")
    assert untitled.is_saved(source) == (step != "mark")
    assert ("project.save-as" in app.ops()) == (step != "event")
    assert "settings.changed" in app.ops()
    assert untitled.read_save_as_journal() is None
    assert not app.state.is_saving
    assert app.change("PUT", "/settings/values/ui.projectViews", {"x": 1}).status_code == 200


def test_several_failing_steps_are_all_named(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    source, target = app.untitled(), app.tmp / "saved"
    app.store.save(source, record(A, source))
    block(app.store, target)

    def refuse(*_: Any) -> None:
        raise PermissionError("refused for the test")

    monkeypatch.setattr(untitled, "mark_saved", refuse)
    monkeypatch.setattr(app.state.settings, "touch_recent", refuse)
    warning = app.save_as(source, target)["warning"]
    assert "conversations" in warning and "original untitled folder" in warning and "Recent" in warning


def test_a_launch_that_finishes_a_save_as_survives_a_history_that_cannot_be_moved(app: App) -> None:
    """The core stopped after the copy was published: the next launch opens the saved project."""
    source, target = app.untitled(), app.tmp / "saved"
    app.store.save(source, record(A, source))
    journal = untitled.save_as_journal_path()
    kept: list[str] = []
    real = untitled.clear_save_as_journal

    def keep_first() -> None:
        kept.append(journal.read_text(encoding="utf-8"))
        real()

    with pytest.MonkeyPatch.context() as m:
        m.setattr(untitled, "clear_save_as_journal", keep_first)
        m.setattr(app.store, "move_project", lambda *_: MoveResult())
        app.save_as(source, target)
    app.change("POST", "/project/close").raise_for_status()
    journal.write_text(kept[0], encoding="utf-8")
    in_the_way = block(app.store, target)

    _open_on_launch(app.state)
    assert Path(app.client.get("/project").json()["folder"]) == target
    assert ids(app.store, source) == [A]

    in_the_way.unlink()
    app.change("POST", "/project/close").raise_for_status()
    _open_on_launch(app.state)
    assert ids(app.store, target) == [A]


def note_of(store: ThreadStore, source: Path) -> Path:
    return store.root / history.THREADS_DIR / history.project_key(source) / history.MOVE_NOTE


@pytest.mark.parametrize("why", ["no note", "older", "unreadable"])
def test_the_warning_promises_another_try_only_when_there_is_one(
    app: App, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    source, target = app.untitled(), app.tmp / "saved"
    app.store.save(source, record(A, source, updated=2))
    if why == "no note":
        block(app.store, target)

        def full(*_: Any) -> None:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(history, "replace_file", full)
    else:
        app.store.save(target, record(A, target, updated=1))
        if why == "unreadable":
            (app.store._folder(target) / f"{A}.json").write_text("not a thread", encoding="utf-8")
    warning = app.save_as(source, target)["warning"]
    assert "still with the original project" in warning
    assert "again" not in warning
    assert ids(app.store, source) == [A]
    assert note_of(app.store, source).exists() == (why != "no note")
    assert not list(app.store._folder(source).glob("*.tmp"))


def test_the_history_is_complete_before_the_open_is_announced(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client reads the list as soon as the event comes; it must not see it without the rest."""
    source, target = app.untitled(), app.tmp / "saved"
    app.store.save(source, record(A, source))
    in_the_way = block(app.store, target)
    app.save_as(source, target)
    app.change("POST", "/project/close").raise_for_status()
    in_the_way.unlink()

    seen: list[list[str]] = []
    publish = app.state.events.publish

    def look(event: dict[str, Any]) -> None:
        if event.get("op") == "project.open":
            seen.append(ids(app.store, target))
        publish(event)

    monkeypatch.setattr(app.state.events, "publish", look)
    app.change("POST", "/project/open", {"folder": str(target)}).raise_for_status()
    assert seen == [[A]]


@pytest.mark.parametrize("how", ["slow", "failing"])
def test_a_slow_or_failing_later_move_does_not_keep_the_project_from_opening(
    app: App, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    source, target = app.untitled(), app.tmp / "saved"
    app.save_as(source, target)
    app.change("POST", "/project/close").raise_for_status()
    go_on, ended = threading.Event(), threading.Event()

    def finish_move(_: Path) -> int:
        if how == "failing":
            raise RuntimeError("the later move failed for the test")
        go_on.wait(30)
        ended.set()
        return 0

    monkeypatch.setattr(service, "HISTORY_MOVE_WAIT", 0.05)
    monkeypatch.setattr(app.store, "finish_move", finish_move)
    try:
        app.change("POST", "/project/open", {"folder": str(target)}).raise_for_status()
        assert not ended.is_set()
        assert Path(app.client.get("/project").json()["folder"]) == target
        assert app.change("PUT", "/settings/values/ui.projectViews", {"x": 1}).status_code == 200
    finally:
        go_on.set()
    assert how == "failing" or ended.wait(5)


# ------------------------------------------------------------------ the store


def test_a_conversation_that_cannot_be_written_does_not_hold_back_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, source, target = ThreadStore(tmp_path), tmp_path / "s", tmp_path / "t"
    for thread_id in (A, B, C):
        store.save(source, record(thread_id, source))
    real = ThreadStore.save

    def save(self: ThreadStore, project: Path, rec: ThreadRecord) -> None:
        if rec.id == B:
            raise PermissionError("refused for the test")
        real(self, project, rec)

    with monkeypatch.context() as m:
        m.setattr(ThreadStore, "save", save)
        assert store.move_project(source, target).left == 1
    assert ids(store, target) == [A, C]
    assert ids(store, source) == [B]

    assert store.finish_move(tmp_path / "other") == 0  # another project takes nothing
    assert ids(store, source) == [B]
    assert store.finish_move(target) == 0
    assert ids(store, target) == [A, B, C]
    assert not (store.root / history.THREADS_DIR / history.project_key(source)).exists()


def test_a_later_try_takes_only_what_the_save_left_behind(tmp_path: Path) -> None:
    """The original can be opened again and talked in: those conversations are its own."""
    store, source, target = ThreadStore(tmp_path), tmp_path / "s", tmp_path / "t"
    store.save(source, record(A, source))
    in_the_way = block(store, target)
    assert store.move_project(source, target).left == 1
    store.save(source, record(B, source, updated=history.now() + 60))
    assert store.finish_move(target) == 1  # still refused: the note stays for the next time

    in_the_way.unlink()
    assert store.finish_move(target) == 0
    assert ids(store, target) == [A]
    assert ids(store, source) == [B]
    assert store.finish_move(target) == 0
    assert ids(store, source) == [B]


def test_a_move_never_replaces_or_deletes_a_conversation_the_target_has(tmp_path: Path) -> None:
    store, source, target = ThreadStore(tmp_path), tmp_path / "s", tmp_path / "t"
    store.save(source, record(A, source, updated=1, title="before"))
    store.save(source, record(B, source))
    store.save(source, record(C, source, updated=2, title="newer"))
    store.save(target, record(A, target, updated=2, title="went on"))
    store.save(target, record(C, target, updated=1, title="older"))
    unreadable = store.root / history.THREADS_DIR / history.project_key(target) / f"{B}.json"
    unreadable.write_text("not a thread", encoding="utf-8")

    for left in (store.move_project(source, target).left, store.finish_move(target)):
        assert left == 2  # B and C; the target's copy of A has it all
        assert {t.id: t.title for t in store.list(target)} == {A: "went on", C: "older"}
        assert unreadable.read_text(encoding="utf-8") == "not a thread"
        assert {t.id: t.title for t in store.list(source)} == {A: "before", B: "t", C: "newer"}


def test_an_earlier_copy_that_stays_is_not_tried_again(tmp_path: Path) -> None:
    """The live conversation reached the new folder by itself: its old copy stays, and that is all."""
    store, source, target = ThreadStore(tmp_path), tmp_path / "s", tmp_path / "t"
    store.save(source, record(A, source, updated=1))
    in_the_way = block(store, target)
    assert store.move_project(source, target).left == 1
    in_the_way.unlink()
    store.save(target, record(A, target, updated=2))
    note = store.root / history.THREADS_DIR / history.project_key(source) / history.MOVE_NOTE
    assert note.exists()

    assert store.finish_move(target) == 0
    assert not note.exists()
    assert ids(store, source) == ids(store, target) == [A]  # each project lists it once


def test_a_failing_later_try_leaves_the_note_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The disk is still full: writing the note again could empty it, and nothing would try any more."""
    store, source, target = ThreadStore(tmp_path), tmp_path / "s", tmp_path / "t"
    store.save(source, record(A, source))
    in_the_way = block(store, target)
    store.move_project(source, target)
    note = note_of(store, source)
    before = (note.read_bytes(), note.stat().st_mtime_ns)
    real = Path.write_text

    def emptied(self: Path, *args: Any, **kwargs: Any) -> int:
        if self == note:
            real(self, "", encoding="utf-8")
            raise OSError(28, "No space left on device")
        return real(self, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(Path, "write_text", emptied)
        assert store.finish_move(target) == 1
    assert (note.read_bytes(), note.stat().st_mtime_ns) == before
    in_the_way.unlink()
    assert store.finish_move(target) == 0
    assert ids(store, target) == [A]


def test_a_thread_the_limit_drops_at_the_target_stays_with_the_original(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(history, "MAX_THREADS", 2)
    store, source, target = ThreadStore(tmp_path), tmp_path / "s", tmp_path / "t"
    store.save(source, record(A, source, updated=1))
    for thread_id in (B, C):
        store.save(target, record(thread_id, target, updated=5))

    assert store.move_project(source, target) == MoveResult(left=1, retry=False)
    assert store.finish_move(target) == 1
    assert ids(store, source) == [A]
    assert ids(store, target) == [B, C]


def test_a_moved_thread_is_not_dropped_by_the_next_one_moved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Oldest first, B's save dropped A from the target after A was gone from the original."""
    monkeypatch.setattr(history, "MAX_THREADS", 2)
    store, source, target = ThreadStore(tmp_path), tmp_path / "s", tmp_path / "t"
    store.save(target, record(C, target, updated=9))
    store.save(source, record(A, source, updated=1))
    store.save(source, record(B, source, updated=5))

    assert store.move_project(source, target).left == 1
    assert ids(store, source) == [A]
    assert ids(store, target) == [B, C]


def test_another_save_waits_for_one_moved_thread_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, source, target = ThreadStore(tmp_path), tmp_path / "s", tmp_path / "t"
    for i in range(20):
        store.save(source, record(f"{i:016x}", source))
    real, moved, started = store._move_thread, [0], threading.Event()

    def slow(path: Path, to: Path, before: float) -> bool:
        time.sleep(0.03)
        started.set()
        moved[0] += 1
        return real(path, to, before)

    monkeypatch.setattr(store, "_move_thread", slow)
    mover = threading.Thread(target=store.move_project, args=(source, target))
    mover.start()
    assert started.wait(5)
    store.save(tmp_path / "other", record(A, tmp_path / "other"))
    at_save = moved[0]
    mover.join(10)
    assert moved[0] == 20
    assert at_save < 10  # it got in between, instead of after the last one


def test_a_finished_move_leaves_the_note_of_another_save_as(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The original was saved elsewhere while a slow move still ran, and left its own note."""
    store, source, target = ThreadStore(tmp_path), tmp_path / "s", tmp_path / "t"
    store.save(source, record(A, source))
    in_the_way = block(store, target)
    store.move_project(source, target)
    in_the_way.unlink()
    other = history._MoveNote(target=history.project_key(tmp_path / "other"), before=1)
    real = store._move_thread

    def meanwhile(path: Path, to: Path, before: float) -> bool:
        store._write_note(path.parent, other)
        return real(path, to, before)

    monkeypatch.setattr(store, "_move_thread", meanwhile)
    assert store.finish_move(target) == 0
    assert store._read_note(note_of(store, source)) == other
