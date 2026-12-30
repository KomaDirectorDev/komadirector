"""settings.json that cannot be read when the core starts, with the real store."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from held_files import Clock, Refusal, content, held, windows_only

from komadirector import settings as st
from komadirector.__main__ import _log_settings, _open_on_launch
from komadirector.api import ApiConfig, CoreState, create_app
from komadirector.assistant.service import StartPlan
from komadirector.fileio import REPLACE_RETRY_SECONDS

AUTH = {"Authorization": "Bearer t"}
MODE = st.ASSISTANT_MODE_KEY
RECENT = [{"folder": "C:/projects/one", "openedAt": "2026-12-01T00:00:00Z"}]


def stored(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def write(folder: Path, **values: object) -> Path:
    """A settings.json with one recent project and `values`."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / st.SETTINGS_FILE
    data = {"version": 1, "recentProjects": RECENT, "values": values}
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@pytest.fixture
def refused(monkeypatch: pytest.MonkeyPatch) -> Refusal:
    return Refusal(monkeypatch, st.SETTINGS_FILE)


@pytest.fixture
def cfg(tmp_path: Path) -> Path:
    return tmp_path / "cfg"


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return Clock(monkeypatch)


def on_refused_read(monkeypatch: pytest.MonkeyPatch, action: Callable[[], None]) -> list[OSError]:
    """Run `action` after each read of settings.json the system itself refuses; returns the refusals."""
    refusals: list[OSError] = []
    real = Path.open

    def spy(path: Path, *args: Any, **kwargs: Any) -> Any:
        try:
            return real(path, *args, **kwargs)
        except PermissionError as e:
            if path.name == st.SETTINGS_FILE:
                refusals.append(e)
                action()
            raise

    monkeypatch.setattr(Path, "open", spy)
    return refusals


def in_memory(store: st.SettingsStore) -> dict[str, Any]:
    """The values in memory, without the read's own try of the file."""
    with store._writing:
        return store.get().values


def refuse_moves(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """No broken file can be moved aside, until the returned function is called."""
    real = os.replace

    def refuse(src: Any, dst: Any) -> None:
        if ".bad-" in str(dst):
            raise PermissionError(13, "held")
        real(src, dst)

    monkeypatch.setattr(os, "replace", refuse)
    return lambda: monkeypatch.setattr(os, "replace", real)


def open_store(folder: Path) -> st.SettingsStore:
    """A store that gives up at once, for tests that are not about the wait."""
    return st.SettingsStore(folder, wait=0)


def bad_files(folder: Path) -> list[Path]:
    return list(folder.glob("settings.json.bad-*"))


# ------------------------------------------------------------------ a file that is really held


@windows_only
def test_a_file_held_for_a_moment_is_read(cfg: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write(cfg, **{"ui.theme": "dark"})
    before = content(path)
    with held(path) as let_go:
        refusals = on_refused_read(monkeypatch, let_go)
        store = st.SettingsStore(cfg)
    assert len(refusals) == 1 and store._in_step  # the start itself tried again
    assert in_memory(store) == {"ui.theme": "dark"} and len(store.get().recent_projects) == 1
    assert content(path) == before and not bad_files(cfg)


def test_a_foreign_thread_does_not_move_the_fake_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """A pre-existing thread keeps real sleep and monotonic and cannot advance `Clock.now`."""
    stop = threading.Event()
    ticked = threading.Event()

    def foreign() -> None:
        while not stop.is_set():
            time.sleep(0.005)
            ticked.set()

    other = threading.Thread(target=foreign, daemon=True)
    other.start()
    try:
        assert ticked.wait(5.0)
        clock = Clock(monkeypatch)
        # Let the foreign thread run several real sleeps while the fake clock is installed.
        ticked.clear()
        assert ticked.wait(5.0)
        assert clock.now == 0.0
        # The test's own thread and a child it starts still advance the fake clock.
        time.sleep(0.25)
        child_done = threading.Event()

        def own_child() -> None:
            time.sleep(0.1)
            child_done.set()

        child = threading.Thread(target=own_child, daemon=True)
        child.start()
        assert child_done.wait(5.0)
        child.join(5.0)
        assert clock.now == pytest.approx(0.35)
    finally:
        stop.set()
        other.join(5.0)


@windows_only
def test_a_file_held_for_longer_keeps_its_values_and_takes_a_later_change(cfg: Path, clock: Clock) -> None:
    path = write(cfg, **{"ui.theme": "dark"})
    before = content(path)
    with held(path):
        store = st.SettingsStore(cfg, wait=0.3)
        assert 0.3 <= clock.now < 0.4
        assert store.get().recent_projects == [] and "ui.theme" not in store.get().values
        with pytest.raises(st.SettingsUnreadableError):
            store.set_value("k", 1)
    assert content(path) == before and not bad_files(cfg)
    assert sorted(p.name for p in cfg.iterdir()) == [st.SETTINGS_FILE]  # no temporary file either
    store.set_value("k", 1)  # before any read
    assert stored(path)["values"] == {"ui.theme": "dark", "k": 1}
    assert len(stored(path)["recentProjects"]) == 1
    assert store.get().values == {"ui.theme": "dark", "k": 1}


@windows_only
def test_a_file_held_during_a_change_waits_for_it(
    cfg: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write(cfg, **{"ui.theme": "dark"})
    with held(path) as let_go:
        store = open_store(cfg)
        store._wait = 2.0
        refusals = on_refused_read(monkeypatch, let_go)
        store.set_value("k", 1)
    assert len(refusals) == 1
    assert stored(path)["values"] == {"ui.theme": "dark", "k": 1}


# ------------------------------------------------------------------ the read


def test_the_read_is_tried_again_only_on_windows_and_for_a_limited_time(
    cfg: Path, refused: Refusal, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(cfg)
    monkeypatch.setattr(sys, "platform", "linux")
    st.SettingsStore(cfg)
    assert refused.tries == 1
    monkeypatch.setattr(sys, "platform", "win32")
    st.SettingsStore(cfg)
    assert REPLACE_RETRY_SECONDS <= clock.now < REPLACE_RETRY_SECONDS + 0.1


def test_a_read_after_the_start_takes_the_values_as_soon_as_it_can(
    cfg: Path, refused: Refusal, caplog: pytest.LogCaptureFixture
) -> None:
    write(cfg, **{"ui.theme": "dark"})
    with caplog.at_level(logging.INFO, logger="komadirector"):
        store = open_store(cfg)
        assert "ui.theme" not in store.get().values
        assert store.project_to_reopen() is None
        refused.free()
        assert store.project_to_reopen() == Path("C:/projects/one")
        assert store.get().values == {"ui.theme": "dark"}
    assert "unreadable" in caplog.text and "values are in use" in caplog.text
    assert str(cfg) not in caplog.text


def test_reads_never_wait(cfg: Path, refused: Refusal, monkeypatch: pytest.MonkeyPatch) -> None:
    write(cfg)
    store = open_store(cfg)
    store._wait = 2.0
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("a read waited"))
    store.get()
    with store._writing:  # nor for a write on its way
        store.get()
    assert store.project_to_reopen() is None


def test_no_disk_work_under_the_values_lock(cfg: Path, refused: Refusal) -> None:
    write(cfg)
    store = open_store(cfg)

    def check() -> None:
        assert not store._lock.locked()

    refused.on_try = check
    store.get()
    changes: list[Callable[[], None]] = [
        lambda: store.set_value("k", 1),
        lambda: store.keep_assistant_mode("plan"),
        store.save_reset_assistant_mode,
    ]
    for change in changes:
        with pytest.raises(st.SettingsUnreadableError):
            change()


# ------------------------------------------------------------------ broken and missing files


@pytest.mark.parametrize("text", [b"{broken", b"[]", b'{"version": 99}', b'{"version": 1, "x": 1}', b"\xff"])
def test_a_broken_file_found_later_is_moved_aside_by_a_change(
    cfg: Path, refused: Refusal, text: bytes
) -> None:
    path = write(cfg)
    path.write_bytes(text)
    store = open_store(cfg)
    refused.free()
    assert store.get().values == {MODE: "plan"}
    assert content(path) == text and not bad_files(cfg)  # a read moves nothing
    store.set_value("k", 1)
    assert [p.read_bytes() for p in bad_files(cfg)] == [text]
    assert stored(path)["values"] == {"k": 1}  # the Plan that stood in for the file is not stored
    assert store.get().values == {"k": 1} == st.SettingsStore(cfg).get().values


def test_a_broken_file_that_cannot_be_moved_is_never_written_over(
    cfg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write(cfg)
    path.write_text("{broken", encoding="utf-8")
    allow_moves = refuse_moves(monkeypatch)
    store = open_store(cfg)
    assert in_memory(store) == {MODE: "plan"} and store.get().recent_projects == []
    with pytest.raises(OSError):
        store.set_value("k", 1)
    assert store.get().values == {MODE: "plan"}
    assert path.read_text(encoding="utf-8") == "{broken"
    allow_moves()
    store.set_value("k", 1)
    assert stored(path)["values"] == {"k": 1} and len(bad_files(cfg)) == 1


@pytest.mark.parametrize("chosen", ["plan", "manual", None])
def test_a_mode_chosen_while_a_broken_file_is_there_is_stored(
    cfg: Path, monkeypatch: pytest.MonkeyPatch, chosen: str | None
) -> None:
    path = write(cfg)
    path.write_text("{broken", encoding="utf-8")
    allow_moves = refuse_moves(monkeypatch)
    store = open_store(cfg)
    with pytest.raises(OSError):
        store.keep_assistant_mode(chosen)
    allow_moves()
    store.set_value("k", 1)
    expected = {"k": 1} if chosen is None else {MODE: chosen, "k": 1}
    assert stored(path)["values"] == expected == store.get().values


def test_a_missing_file_means_defaults_and_is_made_by_a_change(cfg: Path) -> None:
    store = st.SettingsStore(cfg)
    assert store.get() == st.AppSettings() and not cfg.exists()
    store.set_value("k", 1)
    assert stored(cfg / st.SETTINGS_FILE)["values"] == {"k": 1}


@pytest.mark.parametrize("read_first", [True, False])
def test_a_file_that_appears_after_the_start_is_not_written_over(cfg: Path, read_first: bool) -> None:
    store = st.SettingsStore(cfg)
    assert store.get().values == {}
    path = write(cfg, **{"ui.theme": "dark", MODE: "auto"})
    if read_first:
        assert store.get().values == {"ui.theme": "dark", MODE: "manual"}
    store.set_value("k", 1)
    assert stored(path)["values"] == {"ui.theme": "dark", MODE: "manual", "k": 1}
    assert len(stored(path)["recentProjects"]) == 1


def test_a_file_that_appears_and_is_refused_reads_as_plan(cfg: Path, refused: Refusal) -> None:
    refused.free()
    store = st.SettingsStore(cfg)
    assert store.get().values == {}
    write(cfg, **{MODE: "plan"})
    refused.on = True
    store.get()
    assert in_memory(store) == {MODE: "plan"}


def test_a_change_waiting_for_a_file_that_appeared_reads_as_plan(
    cfg: Path, refused: Refusal, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before the wait, not after it: an agent may start meanwhile."""
    monkeypatch.setattr(sys, "platform", "win32")
    refused.free()
    store = st.SettingsStore(cfg)
    write(cfg, **{MODE: "plan"})
    refused.on = True
    seen: list[dict[str, Any]] = []

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        seen.append(store.get().values)  # does not wait for the change, which holds `_writing`

    monkeypatch.setattr(time, "sleep", sleep)
    with pytest.raises(st.SettingsUnreadableError):
        store.set_value("k", 1)
    assert seen and all(values == {MODE: "plan"} for values in seen)


def test_a_change_that_finds_a_broken_file_it_cannot_move_reads_as_plan(
    cfg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = open_store(cfg)
    write(cfg).write_text("{broken", encoding="utf-8")
    refuse_moves(monkeypatch)
    with pytest.raises(st.SettingsUnreadableError):
        store.set_value("k", 1)
    assert in_memory(store) == {MODE: "plan"}


def test_a_file_deleted_while_unread_leaves_the_mode_at_plan(cfg: Path, refused: Refusal) -> None:
    path = write(cfg, **{MODE: "plan"})
    store = open_store(cfg)
    refused.free()
    path.unlink()
    assert store.get().values == {MODE: "plan"}
    store.set_value("k", 1)
    assert stored(path)["values"] == {MODE: "plan", "k": 1}


# ------------------------------------------------------------------ the assistant's mode


@pytest.mark.parametrize(
    ("saved", "after"),
    [("plan", "plan"), ("manual", "manual"), (None, None), ("auto", "manual"), ("accept_edits", "manual")],
)
@pytest.mark.parametrize("switch", ["none", "before", "after"])
def test_the_mode_is_plan_until_the_file_is_read_and_never_auto_after(
    cfg: Path, refused: Refusal, saved: str | None, after: str | None, switch: str
) -> None:
    path = write(cfg, **({} if saved is None else {MODE: saved}))
    store = open_store(cfg)
    assert store.get().values == {MODE: "plan"}
    if switch == "before":
        store.reset_session_assistant_mode()
    refused.free()
    assert store.get().values.get(MODE) == after
    if switch == "after":  # the file's values are in memory by now
        assert store.reset_session_assistant_mode() is False
        assert store.get().values.get(MODE) == after
    store.set_value("k", 1)
    assert stored(path)["values"].get(MODE) == after


@pytest.mark.parametrize("saved", ["plan", "manual", "auto"])
@pytest.mark.parametrize("chosen", ["plan", "manual", None])
def test_a_choice_made_while_unread_stays(
    cfg: Path, refused: Refusal, saved: str, chosen: str | None
) -> None:
    path = write(cfg, **{MODE: saved, "ui.theme": "dark"})
    before = content(path)
    store = open_store(cfg)
    with pytest.raises(OSError):
        store.keep_assistant_mode(chosen)
    assert store.get().values.get(MODE) == chosen
    refused.free()
    assert content(path) == before
    assert store.get().values.get(MODE) == chosen
    store.set_value("k", 1)
    values = stored(path)["values"]
    assert values.get(MODE) == chosen and values["ui.theme"] == "dark"


def test_auto_is_not_chosen_while_the_file_is_unread(cfg: Path, refused: Refusal) -> None:
    write(cfg, **{MODE: "manual"})
    store = open_store(cfg)
    with pytest.raises(st.SettingsUnreadableError):
        store.set_value(MODE, "auto")
    assert store.get().values[MODE] == "plan"
    refused.free()
    assert store.get().values[MODE] == "manual"


# ------------------------------------------------------------------ the UI's project views


VIEWS = st.PROJECT_VIEWS_KEY


def view(workspace: str) -> dict[str, Any]:
    return {"workspace": workspace, "gap": None}


def test_project_views_made_from_defaults_keep_the_stored_ones(cfg: Path, refused: Refusal) -> None:
    path = write(cfg, **{VIEWS: {"C:/a": view("fill"), "C:/b": view("timeline")}, MODE: "auto"})
    store = open_store(cfg)
    with pytest.raises(st.SettingsUnreadableError):
        store.set_value(VIEWS, {"C:/c": view("arrange")})
    refused.free()
    store.set_value(VIEWS, {"C:/c": view("arrange"), "C:/b": view("fill")})
    expected = {"C:/c": view("arrange"), "C:/b": view("fill"), "C:/a": view("fill")}
    assert stored(path)["values"] == {VIEWS: expected, MODE: "manual"}
    assert list(stored(path)["values"][VIEWS]) == ["C:/c", "C:/b", "C:/a"]  # most recent first
    assert store.get().values[VIEWS] == expected
    store.set_value(VIEWS, {"C:/d": view("fill")})  # an ordinary write again
    assert stored(path)["values"][VIEWS] == {"C:/d": view("fill")}


def test_late_project_views_keep_to_the_limit_and_the_newest(cfg: Path, refused: Refusal) -> None:
    path = write(cfg, **{VIEWS: {f"C:/{i}": view("fill") for i in range(st.MAX_PROJECT_VIEWS)}})
    store = open_store(cfg)
    refused.free()
    store.set_value(VIEWS, {"C:/new": view("arrange")})
    kept = [f"C:/{i}" for i in range(st.MAX_PROJECT_VIEWS - 1)]
    assert list(stored(path)["values"][VIEWS]) == ["C:/new", *kept]


def test_a_late_write_of_too_many_project_views_is_cut_to_the_limit(cfg: Path, refused: Refusal) -> None:
    path = write(cfg, **{VIEWS: {"C:/3": view("fill"), "C:/old": view("fill")}})
    store = open_store(cfg)
    refused.free()
    sent: dict[str, Any] = {f"C:/{i}": view("arrange") for i in range(st.MAX_PROJECT_VIEWS + 5)}
    store.set_value(VIEWS, sent)
    first = dict(list(sent.items())[: st.MAX_PROJECT_VIEWS])
    assert stored(path)["values"][VIEWS] == first == store.get().values[VIEWS]
    store.set_value(VIEWS, sent)  # an ordinary write is stored as it is
    assert stored(path)["values"][VIEWS] == sent


@pytest.mark.parametrize("wrong", [None, 3, "text", [view("fill")]])
def test_stored_project_views_of_the_wrong_shape_are_replaced(
    cfg: Path, refused: Refusal, wrong: object
) -> None:
    path = write(cfg, **{VIEWS: wrong})
    store = open_store(cfg)
    refused.free()
    store.set_value(VIEWS, {"C:/c": view("fill")})
    assert stored(path)["values"][VIEWS] == {"C:/c": view("fill")}


def test_only_project_views_are_merged_and_only_by_the_write_that_reads_the_file(
    cfg: Path, refused: Refusal
) -> None:
    path = write(cfg, **{VIEWS: {"C:/a": view("fill")}, "other": {"x": 1}})
    store = open_store(cfg)
    refused.free()
    store.set_value("other", {"y": 2})
    assert stored(path)["values"]["other"] == {"y": 2}
    store.set_value(VIEWS, {"C:/c": view("fill")})
    assert stored(path)["values"][VIEWS] == {"C:/c": view("fill")}


# ------------------------------------------------------------------ telling the UI


@pytest.mark.parametrize("by", ["read", "launch", "change", "recent", "mode", "failed write"])
def test_clients_are_told_once_when_the_values_are_taken_late(
    cfg: Path, refused: Refusal, monkeypatch: pytest.MonkeyPatch, by: str
) -> None:
    write(cfg, **{"ui.theme": "dark"})
    state = CoreState(settings=open_store(cfg))
    store = state.settings
    told: list[tuple[str, object]] = []

    def publish(event: dict[str, Any]) -> None:
        assert not store._lock.locked() and not store._writing.locked()
        told.append((event["type"], store.get().values.get("ui.theme")))

    monkeypatch.setattr(state.events, "publish", publish)
    store.get()
    with pytest.raises(OSError):
        store.set_value("k", 1)
    assert told == []
    refused.free()
    if by == "failed write":
        with monkeypatch.context() as m:

            def full(settings: st.AppSettings) -> None:
                raise OSError("disk full")

            m.setattr(store, "_save", full)
            with pytest.raises(OSError):
                store.set_value("k", 1)
    else:
        ways: dict[str, Callable[[], object]] = {
            "read": store.get,
            "launch": store.project_to_reopen,
            "change": lambda: store.set_value("k", 1),
            "recent": lambda: store.touch_recent(cfg),
            "mode": lambda: store.keep_assistant_mode("manual"),
        }
        ways[by]()
    assert told == [("settings.changed", "dark")]  # by that step itself, not by a later one
    store.get()
    store.set_value("k", 2)
    assert told == [("settings.changed", "dark")]


class PausedRelease:
    """The store's `_writing`, whose first release is followed by a pause of the thread that made it."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._first = True
        self.released, self.go_on = threading.Event(), threading.Event()
        self.locked = self._lock.locked
        self.acquire = self._lock.acquire

    def release(self) -> None:
        first, self._first = self._first, False
        self._lock.release()
        if first:
            self.released.set()
            assert self.go_on.wait(30)

    def __enter__(self) -> None:
        self.acquire()

    def __exit__(self, *_: object) -> None:
        self.release()


@pytest.mark.parametrize("first", ["refused write", "read of a missing file"])
def test_only_the_writer_that_took_the_values_tells_of_them_and_after_its_save(
    cfg: Path, refused: Refusal, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    """Another turn that ends just before must not tell of values whose write is still on its way."""
    if first == "refused write":
        write(cfg, **{"ui.theme": "dark"})
    else:
        refused.free()
    store = open_store(cfg)
    told: list[tuple[str, dict[str, Any]]] = []
    store.on_late_values = lambda: told.append((threading.current_thread().name, store.get().values))
    turn = PausedRelease()
    monkeypatch.setattr(store, "_writing", turn)
    saving, save = threading.Event(), threading.Event()
    real_save = store._save

    def paused_save(settings: st.AppSettings) -> None:
        saving.set()
        assert save.wait(30)
        real_save(settings)

    monkeypatch.setattr(store, "_save", paused_save)

    def earlier() -> None:
        if first == "refused write":
            with contextlib.suppress(st.SettingsUnreadableError):
                store.set_value("x", 1)
        else:
            store.get()

    one = threading.Thread(target=earlier, name="earlier", daemon=True)
    two = threading.Thread(target=store.set_value, args=("y", 2), name="writer", daemon=True)
    try:
        one.start()
        assert turn.released.wait(30)
        refused.free()
        if first != "refused write":
            write(cfg, **{"ui.theme": "dark"})
        two.start()
        assert saving.wait(30)  # it has taken the values and not saved yet
        turn.go_on.set()
        one.join(30)
        assert not one.is_alive() and told == []
    finally:
        turn.go_on.set()
        save.set()
    two.join(30)
    assert told == [("writer", {"ui.theme": "dark", "y": 2})]


# ------------------------------------------------------------------ the core


def test_the_api_while_the_file_is_unread(
    cfg: Path, tmp_path: Path, refused: Refusal, caplog: pytest.LogCaptureFixture
) -> None:
    """Reads answer, a change is refused with a plain message, an agent starts in Plan, and a project
    switch before the file is free leaves no way back for a stored Auto."""
    path = write(cfg, **{"ui.theme": "dark", MODE: "auto"})
    before = content(path)
    state = CoreState(settings=open_store(cfg))
    with TestClient(create_app(ApiConfig(token="t", allowed_hosts=["testserver"]), state)) as client:
        assert client.get("/settings", headers=AUTH).json()["values"] == {MODE: "plan"}
        r = client.put("/settings/values/k", json=1, headers=AUTH)
        assert r.status_code == 500
        assert r.json()["error"] == {
            "type": "SettingsUnreadableError",
            "message": "the app settings file cannot be read right now; try again later",
        }
        opening = {**AUTH, "X-Project-Opening": "none"}
        made = client.post("/project/create", json={"folder": str(tmp_path / "a")}, headers=opening)
        assert made.status_code == 200, made.text  # only Recent misses it
        plan = StartPlan(
            exe="agent",
            args=[],
            command=["agent"],
            cwd=tmp_path,
            mode="auto",
            project=None,
            resume=None,
            entries=[],
            allow_session_modes=True,
            opening=client.get("/project", headers=AUTH).json()["session"],
        )
        loop = asyncio.new_event_loop()
        try:
            state.assistant.commit_start(plan, loop)
        finally:
            loop.close()
        assert state.assistant.status(entries=False).mode == "plan"
        assert content(path) == before
        refused.free()
        assert client.get("/settings", headers=AUTH).json()["values"] == {"ui.theme": "dark", MODE: "manual"}
        assert client.put("/settings/values/k", json=1, headers=AUTH).status_code == 200
    assert stored(path)["values"] == {"ui.theme": "dark", MODE: "manual", "k": 1}
    assert str(path) not in caplog.text


def test_the_core_opens_a_project_at_launch_while_the_file_is_unread(
    isolated_config_dir: Path, refused: Refusal, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write(isolated_config_dir, **{"logging.level": "debug"})
    before = content(path)
    monkeypatch.setattr("komadirector.__main__.LOG_SETTINGS_WAIT_SECONDS", 0)
    assert _log_settings() == (None, None)
    core = CoreState(settings=open_store(isolated_config_dir))
    _open_on_launch(core)
    assert core.open_project_or_none() is not None
    assert content(path) == before and not bad_files(isolated_config_dir)
