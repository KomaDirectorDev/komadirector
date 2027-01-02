from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from approval_world import world_of
from fastapi.testclient import TestClient
from held_files import held, windows_only

from komadirector import fileio
from komadirector import settings as st
from komadirector.api import ApiConfig, CoreState, create_app
from komadirector.assistant.permissions import PermissionMode
from komadirector.assistant.service import AssistantThread, StartPlan

TOKEN = "t"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def store(tmp_path: Path) -> st.SettingsStore:
    return st.SettingsStore(tmp_path / "cfg")


# ------------------------------------------------------------------ location


def test_config_dir_follows_the_override(isolated_config_dir: Path) -> None:
    assert st.config_dir() == isolated_config_dir


@pytest.mark.parametrize(
    ("platform", "expected"),
    [
        ("win32", ("roaming", "komadirector")),
        ("darwin", ("home", "Library", "Application Support", "komadirector")),
        ("linux", ("xdg", "komadirector")),
    ],
)
def test_config_dir_os_convention(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, platform: str, expected: tuple[str, ...]
) -> None:
    monkeypatch.delenv(st.CONFIG_ENV)
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path / "home"))
    assert st.config_dir() == tmp_path.joinpath(*expected)


# ------------------------------------------------------------------ store


def test_defaults_without_a_file(store: st.SettingsStore) -> None:
    s = store.get()
    assert s.recent_projects == [] and s.values == {}
    assert not store.path.exists()  # reading never writes


def test_values_round_trip_and_persist(store: st.SettingsStore) -> None:
    store.set_value("layout.fill", {"cutListWidth": 220, "panels": ["props", "timeline"]})
    store.set_value("theme", "dark")
    store.delete_value("theme")
    again = st.SettingsStore(store.folder)
    assert again.get().values == {"layout.fill": {"cutListWidth": 220, "panels": ["props", "timeline"]}}
    saved = json.loads(store.path.read_text(encoding="utf-8"))
    assert saved["version"] == 1 and "recentProjects" in saved


@pytest.mark.parametrize("key", ["", "has space", "slash/key", "café", "x" * 129])
def test_bad_keys(store: st.SettingsStore, key: str) -> None:
    with pytest.raises(st.SettingsError):
        store.set_value(key, 1)


def test_values_size_limit(store: st.SettingsStore, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(st, "MAX_VALUES_BYTES", 100)
    store.set_value("a", "x" * 50)
    with pytest.raises(st.SettingsError, match="limit"):
        store.set_value("b", "y" * 60)
    assert store.get().values == {"a": "x" * 50}


def test_recent_projects_order_dedupe_and_limit(store: st.SettingsStore, tmp_path: Path) -> None:
    folders = [tmp_path / f"p{i}" for i in range(12)]
    for f in folders:
        store.touch_recent(f)
    store.touch_recent(folders[3])
    recent = [Path(r.folder).name for r in store.get().recent_projects]
    assert recent[0] == "p3"
    assert len(recent) == st.MAX_RECENT
    assert recent.count("p3") == 1
    store.forget_recent(str(folders[3]))
    assert "p3" not in [Path(r.folder).name for r in store.get().recent_projects]


@pytest.mark.skipif(os.name != "nt", reason="case-insensitive paths")
def test_recent_dedupe_ignores_case_on_windows(store: st.SettingsStore, tmp_path: Path) -> None:
    store.touch_recent(tmp_path / "Proj")
    store.touch_recent(tmp_path / "proj")
    assert len(store.get().recent_projects) == 1


def test_corrupt_file_is_moved_aside(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    folder = tmp_path / "cfg"
    folder.mkdir()
    (folder / st.SETTINGS_FILE).write_text("{broken", encoding="utf-8")
    store = st.SettingsStore(folder)
    assert store.get().values == {}
    assert len(list(folder.glob("settings.json.bad-*"))) == 1
    assert "unreadable" in caplog.text and str(tmp_path) not in caplog.text
    store.set_value("k", 1)  # and it works afterwards
    assert st.SettingsStore(folder).get().values == {"k": 1}


def test_newer_settings_version_is_moved_aside(tmp_path: Path) -> None:
    folder = tmp_path / "cfg"
    folder.mkdir()
    (folder / st.SETTINGS_FILE).write_text('{"version": 99}', encoding="utf-8")
    assert st.SettingsStore(folder).get().version == 1
    assert list(folder.glob("settings.json.bad-*"))


def test_get_returns_a_copy(store: st.SettingsStore) -> None:
    store.set_value("k", {"a": 1})
    s = store.get()
    s.values["k"] = "changed"
    assert store.get().values == {"k": {"a": 1}}


# ------------------------------------------------------------------ API


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    state = CoreState(settings=st.SettingsStore(tmp_path / "cfg"))
    config = ApiConfig(token=TOKEN, allowed_hosts=["testserver"])
    with TestClient(create_app(config, state)) as c:
        yield c


def test_settings_api(client: TestClient, tmp_path: Path) -> None:
    assert client.get("/settings").status_code == 401
    assert client.get("/settings", headers=AUTH).json() == {
        "recentProjects": [],
        "values": {},
        "diagnosticLogging": {"on": False, "source": "default"},
        "assistantModeRevision": 0,
        "assistantModeReceipt": None,
    }
    r = client.put("/settings/values/layout.fill", json={"cutListWidth": 240}, headers=AUTH)
    assert r.json()["values"] == {"layout.fill": {"cutListWidth": 240}}
    assert client.put("/settings/values/flag", json=True, headers=AUTH).json()["values"]["flag"] is True
    assert client.delete("/settings/values/flag", headers=AUTH).json()["values"] == {
        "layout.fill": {"cutListWidth": 240}
    }
    bad = client.put("/settings/values/bad key", json=1, headers=AUTH)
    assert bad.status_code == 400
    assert bad.json()["error"]["type"] == "SettingsError"


def test_opening_projects_updates_recent(client: TestClient, tmp_path: Path) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    client.post("/project/create", json={"folder": str(a)}, headers=AUTH)
    client.post("/project/create", json={"folder": str(b)}, headers=AUTH)
    client.post("/project/open", json={"folder": str(a)}, headers=AUTH)
    recent = client.get("/settings", headers=AUTH).json()["recentProjects"]
    assert [Path(r["folder"]).name for r in recent] == ["a", "b"]
    assert all(r["exists"] for r in recent)
    (b / "project.json").unlink()
    recent = client.get("/settings", headers=AUTH).json()["recentProjects"]
    assert [r["exists"] for r in recent] == [True, False]
    after = client.post("/settings/recent/forget", json={"folder": str(b)}, headers=AUTH).json()
    assert [Path(r["folder"]).name for r in after["recentProjects"]] == ["a"]


# ------------------------------------------------------------------ assistant mode on project switch


def scoped(client: TestClient) -> dict[str, str]:
    """The open project's session header and the core's current mode revision, as the dock sends them
    with a mode choice."""
    return {
        **AUTH,
        "X-Project-Session": client.get("/project", headers=AUTH).json()["session"],
        REVISION: str(client.get("/settings", headers=AUTH).json()["assistantModeRevision"]),
    }


REVISION = "X-Assistant-Mode-Revision"


def test_reset_session_assistant_mode_touches_only_auto_and_accept_edits(store: st.SettingsStore) -> None:
    assert store.reset_session_assistant_mode() is False
    assert not store.path.exists()  # nothing stored: nothing written
    for mode in ("manual", "plan"):
        store.set_value(st.ASSISTANT_MODE_KEY, mode)
        assert store.reset_session_assistant_mode() is False
        assert store.get().values[st.ASSISTANT_MODE_KEY] == mode
    for mode in ("auto", "accept_edits"):
        store.set_value(st.ASSISTANT_MODE_KEY, mode)
        assert store.reset_session_assistant_mode() is True
        assert store.get().values[st.ASSISTANT_MODE_KEY] == "manual"
        store.save_reset_assistant_mode()
        assert st.SettingsStore(store.folder).get().values[st.ASSISTANT_MODE_KEY] == "manual"


def test_reset_session_assistant_mode_fails_closed_when_the_file_cannot_be_written(
    store: st.SettingsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """a failed write still leaves manual in memory, and the error reaches the caller."""
    store.set_value(st.ASSISTANT_MODE_KEY, "auto")

    def fail(_: st.AppSettings) -> None:
        raise PermissionError("settings.json is read only")

    monkeypatch.setattr(store, "_save", fail)
    assert store.reset_session_assistant_mode() is True
    with pytest.raises(OSError, match="read only"):
        store.save_reset_assistant_mode()
    assert store.get().values[st.ASSISTANT_MODE_KEY] == "manual"


@pytest.mark.parametrize("chosen", ["plan", "auto", None])
def test_the_late_write_of_a_mode_reset_keeps_a_mode_chosen_since(
    store: st.SettingsStore, chosen: str | None
) -> None:
    """the file is written after the switch was announced; it never undoes a newer choice."""
    store.set_value(st.ASSISTANT_MODE_KEY, "auto")
    assert store.reset_session_assistant_mode() is True
    if chosen == "auto":
        store.set_value(st.ASSISTANT_MODE_KEY, chosen)
    else:
        store.keep_assistant_mode(chosen)
    store.save_reset_assistant_mode()
    for now in (store.get(), st.SettingsStore(store.folder).get()):
        assert now.values.get(st.ASSISTANT_MODE_KEY) == chosen


def test_a_mode_reset_neither_waits_for_a_write_nor_is_undone_by_it(
    store: st.SettingsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """a project switch resets the mode under the core's lock, so it must not wait for another
    setting's write to a slow disk; that write, begun with Auto, must not bring Auto back."""
    store.set_value(st.ASSISTANT_MODE_KEY, "auto")
    real_save = store._save
    writing, go_on = threading.Event(), threading.Event()

    def slow(settings: st.AppSettings) -> None:
        writing.set()
        assert go_on.wait(30)
        real_save(settings)

    monkeypatch.setattr(store, "_save", slow)
    other = threading.Thread(target=store.set_value, args=("ui.theme", "dark"), daemon=True)
    other.start()
    assert writing.wait(30)
    reset: list[bool] = []
    switch = threading.Thread(target=lambda: reset.append(store.reset_session_assistant_mode()), daemon=True)
    switch.start()
    switch.join(10)
    try:
        assert reset == [True], "the reset waited for the write"
        assert store.get().values[st.ASSISTANT_MODE_KEY] == "manual"
    finally:
        go_on.set()
    other.join(30)
    expected = {st.ASSISTANT_MODE_KEY: "manual", "ui.theme": "dark"}
    assert store.get().values == expected
    store.save_reset_assistant_mode()
    assert st.SettingsStore(store.folder).get().values == expected


def test_project_switch_fails_closed_when_the_mode_reset_cannot_be_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """the switch completes, the dock reads manual, the agent cannot start in Auto, and the
    failure is logged."""
    state = CoreState(settings=st.SettingsStore(tmp_path / "cfg"))
    config = ApiConfig(token=TOKEN, allowed_hosts=["testserver"])
    with TestClient(create_app(config, state)) as client:
        client.post("/project/create", json={"folder": str(tmp_path / "a")}, headers=AUTH).raise_for_status()
        client.put(
            f"/settings/values/{st.ASSISTANT_MODE_KEY}", json="auto", headers=scoped(client)
        ).raise_for_status()

        def fail(_: st.AppSettings) -> None:
            raise PermissionError("settings.json is read only")

        monkeypatch.setattr(state.settings, "_save", fail)
        with caplog.at_level(logging.ERROR):
            assert client.post("/project/close", headers=AUTH).status_code == 204
        assert client.get("/settings", headers=AUTH).json()["values"][st.ASSISTANT_MODE_KEY] == "manual"
        assert client.get("/assistant", headers=AUTH).json()["mode"] == "manual"
        assert state.assistant._session_choice is None  # a start with a cached "auto" runs manual
    assert "could not save the assistant mode reset to manual" in caplog.text


def test_open_completes_when_the_settings_cannot_be_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """(pre-existing): Open switched the core to B, then failed with 500 when Recent could not be
    saved, before the UI heard of the switch. The switch now completes and the failure is logged."""
    state = CoreState(settings=st.SettingsStore(tmp_path / "cfg"))
    config = ApiConfig(token=TOKEN, allowed_hosts=["testserver"])
    with TestClient(create_app(config, state)) as client:
        b = tmp_path / "b"
        client.post("/project/create", json={"folder": str(b)}, headers=AUTH).raise_for_status()
        client.post("/project/create", json={"folder": str(tmp_path / "a")}, headers=AUTH).raise_for_status()
        client.put(
            f"/settings/values/{st.ASSISTANT_MODE_KEY}", json="auto", headers=scoped(client)
        ).raise_for_status()

        def fail(_: st.AppSettings) -> None:
            raise PermissionError("settings.json is read only")

        monkeypatch.setattr(state.settings, "_save", fail)
        with caplog.at_level(logging.ERROR):
            r = client.post("/project/open", json={"folder": str(b)}, headers=AUTH)
        assert r.status_code == 200, r.text
        assert Path(client.get("/project", headers=AUTH).json()["folder"]).name == "b"
        assert client.get("/assistant", headers=AUTH).json()["mode"] == "manual"
    assert "could not add the project to Recent" in caplog.text


@pytest.mark.parametrize("switch", ["create", "open", "close"])
def test_project_switch_turns_a_stored_auto_mode_back_to_manual(
    client: TestClient, tmp_path: Path, switch: str
) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    assert client.post("/project/create", json={"folder": str(b)}, headers=AUTH).status_code == 200
    assert client.post("/project/create", json={"folder": str(a)}, headers=AUTH).status_code == 200
    client.put(
        f"/settings/values/{st.ASSISTANT_MODE_KEY}", json="auto", headers=scoped(client)
    ).raise_for_status()
    if switch == "create":
        r = client.post("/project/create", json={"folder": str(tmp_path / "c")}, headers=AUTH)
    elif switch == "open":
        r = client.post("/project/open", json={"folder": str(b)}, headers=AUTH)
    else:
        r = client.post("/project/close", headers=AUTH)
    assert r.status_code in (200, 204), r.text
    assert client.get("/settings", headers=AUTH).json()["values"][st.ASSISTANT_MODE_KEY] == "manual"
    assert client.get("/assistant", headers=AUTH).json()["mode"] == "manual"


@pytest.mark.parametrize("mode", ["auto", "accept_edits"])
@pytest.mark.parametrize("switch", ["create", "close"])
def test_the_mode_is_reset_before_a_switch_is_announced(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, switch: str
) -> None:
    """the events of a switch make clients read the settings, and nothing tells them to read again
    later. So Auto must be gone by then, or the next project keeps showing it. The file is written after,
    outside the core's lock."""
    state: CoreState = client.app.state.core  # type: ignore[attr-defined]
    client.post("/project/create", json={"folder": str(tmp_path / "a")}, headers=AUTH).raise_for_status()
    client.put(
        f"/settings/values/{st.ASSISTANT_MODE_KEY}", json=mode, headers=scoped(client)
    ).raise_for_status()
    seen: list[tuple[str, object]] = []
    real_publish, real_save = state.events.publish, state.settings._save

    def publish(event: dict[str, object]) -> None:
        if event["type"] in ("project.changed", "settings.changed"):
            seen.append((str(event["type"]), state.settings.get().values[st.ASSISTANT_MODE_KEY]))
        real_publish(event)

    def save(settings: st.AppSettings) -> None:
        seen.append(("file written under the core's lock", state.lock._is_owned()))  # type: ignore[attr-defined]
        real_save(settings)

    monkeypatch.setattr(state.events, "publish", publish)
    monkeypatch.setattr(state.settings, "_save", save)
    if switch == "create":
        r = client.post("/project/create", json={"folder": str(tmp_path / "b")}, headers=AUTH)
    else:
        r = client.post("/project/close", headers=AUTH)
    assert r.status_code < 300, r.text
    assert seen[:2] == [("project.changed", "manual"), ("settings.changed", "manual")]
    assert ("file written under the core's lock", False) in seen
    assert ("file written under the core's lock", True) not in seen
    assert st.SettingsStore(state.settings.folder).get().values[st.ASSISTANT_MODE_KEY] == "manual"


def test_project_switch_resets_accept_edits_and_keeps_plan(client: TestClient, tmp_path: Path) -> None:
    """Accept edits lets reversible edits through, so it is reset like Auto; Plan grants
    nothing and stays as the user chose it."""
    client.post("/project/create", json={"folder": str(tmp_path / "a")}, headers=AUTH).raise_for_status()
    for mode, after in (("accept_edits", "manual"), ("plan", "plan")):
        client.put(
            f"/settings/values/{st.ASSISTANT_MODE_KEY}", json=mode, headers=scoped(client)
        ).raise_for_status()
        client.post("/project/create", json={"folder": str(tmp_path / mode)}, headers=AUTH).raise_for_status()
        assert client.get("/settings", headers=AUTH).json()["values"][st.ASSISTANT_MODE_KEY] == after


@pytest.mark.parametrize(
    ("saved", "asked", "starts"),
    [
        ("plan", "manual", "plan"),
        ("plan", "auto", "plan"),
        ("plan", "plan", "plan"),
        ("manual", "manual", "manual"),
        ("manual", "auto", "manual"),
        # Never loosened by what is saved: only Plan counts, and only a choice made here allows more.
        ("auto", "auto", "manual"),
        ("accept_edits", "accept_edits", "manual"),
        ("nonsense", "manual", "manual"),
        (["plan"], "manual", "manual"),
        (None, "manual", "manual"),
    ],
)
def test_after_a_restart_only_a_saved_plan_counts_as_the_choice(
    tmp_path: Path, saved: object, asked: PermissionMode, starts: PermissionMode
) -> None:
    """a core started anew, with no mode chosen yet, reads a saved Plan from settings.json and
    starts the agent in it whatever the client sends. No other saved value changes a start."""
    folder = tmp_path / "cfg"
    folder.mkdir()
    values = {} if saved is None else {st.ASSISTANT_MODE_KEY: saved}
    (folder / st.SETTINGS_FILE).write_text(json.dumps({"version": 1, "values": values}), encoding="utf-8")
    service = CoreState(settings=st.SettingsStore(folder)).assistant
    plan = StartPlan(
        exe="agent",
        args=[],
        command=["agent"],
        cwd=tmp_path,
        mode=asked,
        project=None,
        resume=None,
        entries=[],
        allow_session_modes=True,
        opening="none",
    )
    loop = asyncio.new_event_loop()
    try:
        service.commit_start(plan, loop)
    finally:
        loop.close()
    status = service.status(entries=False)
    assert (status.mode, status.requested_mode) == (starts, asked if starts != asked else None)


@pytest.mark.parametrize("switch", ["open", "close"])
def test_a_late_mode_choice_from_an_earlier_project_session_is_refused(
    client: TestClient, tmp_path: Path, switch: str
) -> None:
    """Auto chosen in project A whose request arrives after a switch to B (or a Close) must not
    come back: the dock setting, PUT /assistant/mode and the older auto-approve route refuse it. A late
    clear is refused too (409) and the UI reads again (`docs/design/project-opening.md`)."""
    a, b = tmp_path / "a", tmp_path / "b"
    client.post("/project/create", json={"folder": str(b)}, headers=AUTH).raise_for_status()
    client.post("/project/create", json={"folder": str(a)}, headers=AUTH).raise_for_status()
    session_a = client.get("/project", headers=AUTH).json()["session"]
    if switch == "open":
        client.post("/project/open", json={"folder": str(b)}, headers=AUTH).raise_for_status()
    else:
        assert client.post("/project/close", headers=AUTH).status_code == 204
    late = {**AUTH, "X-Project-Session": session_a}
    for mode in ("auto", "accept_edits"):
        r = client.put(f"/settings/values/{st.ASSISTANT_MODE_KEY}", json=mode, headers=late)
        assert r.status_code == 409, r.text
        assert client.put("/assistant/mode", json={"mode": mode}, headers=late).status_code == 409
    assert client.put("/assistant/auto-approve", json={"on": True}, headers=late).status_code == 409
    assert client.get("/assistant", headers=AUTH).json()["mode"] == "manual"
    state: CoreState = client.app.state.core  # type: ignore[attr-defined]
    assert state.assistant._session_choice is None
    assert client.delete(f"/settings/values/{st.ASSISTANT_MODE_KEY}", headers=late).status_code == 409
    assert st.ASSISTANT_MODE_KEY not in client.get("/settings", headers=AUTH).json()["values"]
    assert client.get("/assistant", headers=AUTH).json()["mode"] == "manual"

    if switch == "close":
        # With no project open, Auto is never taken: it would grant it in the next project.
        for headers in (AUTH, {**AUTH, "X-Project-Session": ""}):
            r = client.put(f"/settings/values/{st.ASSISTANT_MODE_KEY}", json="auto", headers=headers)
            assert r.status_code == 409, r.text
        assert state.assistant._session_choice is None  # the late clear changed nothing
        return
    # A choice made for the project open now is taken.
    r = client.put(f"/settings/values/{st.ASSISTANT_MODE_KEY}", json="auto", headers=scoped(client))
    assert r.status_code == 200, r.text
    assert state.assistant._session_choice == "auto"


PERMISSIVE_WRITES = [
    ("put", f"/settings/values/{st.ASSISTANT_MODE_KEY}", "auto"),
    ("put", f"/settings/values/{st.ASSISTANT_MODE_KEY}", "accept_edits"),
    ("put", "/assistant/mode", {"mode": "auto"}),
    ("put", "/assistant/mode", {"mode": "accept_edits"}),
    ("put", "/assistant/auto-approve", {"on": True}),
]


@pytest.mark.parametrize(("method", "path", "body"), PERMISSIVE_WRITES)
def test_a_permissive_mode_without_the_open_session_is_refused(
    client: TestClient, tmp_path: Path, method: str, path: str, body: object
) -> None:
    """Auto and Accept edits need the open project's X-Project-Session. A choice without it
    (an older client, or one made on the No Project screen and delivered after B opened) would grant the
    mode in whatever project is open when it arrives."""
    state: CoreState = client.app.state.core  # type: ignore[attr-defined]
    # No project: refused with or without the (empty) header.
    for headers in (AUTH, {**AUTH, "X-Project-Session": ""}):
        assert client.request(method, path, json=body, headers=headers).status_code == 409
    client.post("/project/create", json={"folder": str(tmp_path / "b")}, headers=AUTH).raise_for_status()
    # A project is open: the choice from the No Project screen (empty header) or one without a header
    # is still refused.
    for headers in (AUTH, {**AUTH, "X-Project-Session": ""}):
        r = client.request(method, path, json=body, headers=headers)
        assert r.status_code == 409, r.text
    assert client.get("/settings", headers=AUTH).json()["values"].get(st.ASSISTANT_MODE_KEY) in (
        None,
        "manual",
    )
    assert client.get("/assistant", headers=AUTH).json()["mode"] == "manual"
    assert state.assistant._session_choice is None
    # With the open session but no revision (an older client): refused too.
    no_revision = {k: v for k, v in scoped(client).items() if k != REVISION}
    assert client.request(method, path, json=body, headers=no_revision).status_code == 409
    # With the open session and the current revision it is taken.
    assert client.request(method, path, json=body, headers=scoped(client)).status_code in (200, 204)
    assert state.assistant._session_choice in ("auto", "accept_edits")


def test_a_downgrade_needs_no_header(client: TestClient, tmp_path: Path) -> None:
    """Manual and Plan only take permission away: an older client's unscoped write is always
    taken, whatever revision it carries."""
    client.post("/project/create", json={"folder": str(tmp_path / "b")}, headers=AUTH).raise_for_status()
    state: CoreState = client.app.state.core  # type: ignore[attr-defined]
    client.put("/assistant/mode", json={"mode": "auto"}, headers=scoped(client)).raise_for_status()
    r = client.put("/assistant/mode", json={"mode": "manual"}, headers=AUTH)
    assert r.status_code == 204, r.text  # the text names the Windows error, should a save be refused
    assert client.get("/assistant", headers=AUTH).json()["mode"] == "manual"
    r = client.put(f"/settings/values/{st.ASSISTANT_MODE_KEY}", json="plan", headers=AUTH)
    assert r.status_code == 200, r.text
    assert state.assistant._session_choice == "plan"
    # Without a session header, with any revision: taken.
    client.put("/assistant/mode", json={"mode": "auto"}, headers=scoped(client)).raise_for_status()
    r = client.put(
        f"/settings/values/{st.ASSISTANT_MODE_KEY}", json="manual", headers={**AUTH, REVISION: "0"}
    )
    assert r.status_code == 200, r.text
    assert client.get("/assistant", headers=AUTH).json()["mode"] == "manual"


def test_every_assistant_mode_write_goes_through_the_session_check(
    client: TestClient, tmp_path: Path
) -> None:
    """An invalid value, from a closed session or the open one, is refused (400) and changes
    nothing; a clear (DELETE) is Manual, for the next start and the live mode alike."""
    state: CoreState = client.app.state.core  # type: ignore[attr-defined]
    client.post("/project/create", json={"folder": str(tmp_path / "a")}, headers=AUTH).raise_for_status()
    late = scoped(client)
    client.post("/project/create", json={"folder": str(tmp_path / "b")}, headers=AUTH).raise_for_status()
    key = f"/settings/values/{st.ASSISTANT_MODE_KEY}"
    client.put(key, json="accept_edits", headers=scoped(client)).raise_for_status()
    for value in ("bogus", 3):
        r = client.put(key, json=value, headers=late)
        assert r.status_code == 400, r.text
    r = client.put(key, json="bogus", headers=scoped(client))
    assert r.status_code == 400, r.text
    assert r.json()["error"]["type"] == "SettingsError"
    assert client.get("/settings", headers=AUTH).json()["values"][st.ASSISTANT_MODE_KEY] == "accept_edits"
    assert state.assistant._session_choice == "accept_edits"
    assert client.get("/assistant", headers=AUTH).json()["mode"] == "accept_edits"
    # DELETE clears the stored choice: Manual, live too.
    assert client.delete(key, headers=AUTH).status_code == 200
    assert st.ASSISTANT_MODE_KEY not in client.get("/settings", headers=AUTH).json()["values"]
    assert state.assistant.status(entries=False).mode == "manual"  # the choice, in force
    assert client.get("/assistant", headers=AUTH).json()["mode"] == "manual"


def test_an_upgrade_needs_the_current_revision_and_downgrades_always_win(
    client: TestClient, tmp_path: Path
) -> None:
    """The saved setting and the live mode are one choice, ordered by the core's own
    revision. An Auto that saw an older revision (delivered after a newer Manual, on either route) is
    refused, so the stored mode, the session's choice and the live mode stay Manual. Nothing a client
    sends can poison the order: a made-up high revision is refused, and Manual always goes through."""
    state: CoreState = client.app.state.core  # type: ignore[attr-defined]
    client.post("/project/create", json={"folder": str(tmp_path / "a")}, headers=AUTH).raise_for_status()
    key = f"/settings/values/{st.ASSISTANT_MODE_KEY}"
    seen = scoped(client)  # what the dock read before the user chose Auto
    r = client.put(key, json="auto", headers=seen)
    assert r.status_code == 200, r.text
    assert r.json()["assistantModeRevision"] == int(seen[REVISION]) + 1
    # Manual, with an old revision, a made-up one or none: always taken, at once.
    for revision in (seen[REVISION], "999999", None):
        headers = {k: v for k, v in seen.items() if k != REVISION}
        if revision is not None:
            headers[REVISION] = revision
        r = client.put("/assistant/mode", json={"mode": "manual"}, headers=headers)
        assert r.status_code == 204, r.text
        assert client.get("/assistant", headers=AUTH).json()["mode"] == "manual"
    assert client.get("/settings", headers=AUTH).json()["values"][st.ASSISTANT_MODE_KEY] == "manual"
    # The older Auto, delivered late on either route, and a made-up revision: refused.
    for late in ((key, "auto"), ("/assistant/mode", {"mode": "auto"})):
        for revision in (seen[REVISION], "999999"):
            r = client.put(late[0], json=late[1], headers={**seen, REVISION: revision})
            assert r.status_code == 409, r.text
    assert client.get("/settings", headers=AUTH).json()["values"][st.ASSISTANT_MODE_KEY] == "manual"
    assert client.get("/assistant", headers=AUTH).json()["mode"] == "manual"
    assert state.assistant._session_choice == "manual"
    # The current revision is taken; a project switch moves it on, so the old one is refused after.
    client.put(key, json="accept_edits", headers=scoped(client)).raise_for_status()
    before_switch = scoped(client)
    client.post("/project/create", json={"folder": str(tmp_path / "b")}, headers=AUTH).raise_for_status()
    stale = {**scoped(client), REVISION: before_switch[REVISION]}
    assert client.put(key, json="auto", headers=stale).status_code == 409
    client.put(key, json="auto", headers=scoped(client)).raise_for_status()
    assert client.get("/assistant", headers=AUTH).json()["mode"] == "auto"
    assert client.get("/assistant", headers=AUTH).json()["modeRevision"] == int(scoped(client)[REVISION])


def test_a_downgrade_stays_in_force_when_it_cannot_be_saved(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Manual takes effect in memory before settings.json is written. When the file cannot
    be written the user is told (500), the live mode, the session's choice and the settings read all
    stay Manual, and an upgrade that cannot be saved changes nothing."""
    state: CoreState = client.app.state.core  # type: ignore[attr-defined]
    client.post("/project/create", json={"folder": str(tmp_path / "a")}, headers=AUTH).raise_for_status()
    key = f"/settings/values/{st.ASSISTANT_MODE_KEY}"
    client.put(key, json="auto", headers=scoped(client)).raise_for_status()

    def unwritable(settings: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(state.settings, "_save", unwritable)
    for route, body in ((key, "manual"), ("/assistant/mode", {"mode": "plan"})):
        r = client.put(route, json=body, headers=AUTH)
        assert r.status_code == 500, r.text
        assert "could not be written" in r.json()["error"]["message"]
    assert client.get("/assistant", headers=AUTH).json()["mode"] == "plan"
    assert state.assistant._session_choice == "plan"
    assert client.get("/settings", headers=AUTH).json()["values"][st.ASSISTANT_MODE_KEY] == "plan"
    assert client.delete(key, headers=AUTH).status_code == 500
    assert client.get("/assistant", headers=AUTH).json()["mode"] == "manual"
    # An upgrade is stored first: it fails and changes nothing.
    assert client.put(key, json="auto", headers=scoped(client)).status_code == 500
    assert client.get("/assistant", headers=AUTH).json()["mode"] == "manual"
    assert state.assistant.status(entries=False).mode == "manual"  # the choice, in force


def stand_in(path: Path, monkeypatch: pytest.MonkeyPatch) -> contextlib.AbstractContextManager[object]:
    """Refuse every replacement of `path` as Windows does, on any system."""
    real = os.replace

    def refuse(src: Any, dst: Any) -> None:
        if Path(dst) == path:
            raise PermissionError(13, "Access is denied", str(dst))
        real(src, dst)

    monkeypatch.setattr(fileio, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(os, "replace", refuse)
    return contextlib.nullcontext()


def really_held(path: Path, monkeypatch: pytest.MonkeyPatch) -> contextlib.AbstractContextManager[object]:
    """Hold `path` open without sharing it, so that Windows itself refuses."""
    return held(path)


@pytest.mark.parametrize("refused", [stand_in, pytest.param(really_held, marks=windows_only)])
@pytest.mark.parametrize("route", ["/assistant/mode", f"/settings/values/{st.ASSISTANT_MODE_KEY}"])
def test_manual_is_enforced_while_windows_refuses_to_replace_the_settings(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    refused: Callable[[Path, pytest.MonkeyPatch], contextlib.AbstractContextManager[object]],
) -> None:
    """settings.json cannot be replaced for longer than `REPLACE_RETRY_SECONDS`: the user is told (500),
    and Manual counts all the same, from before the first try on. What Auto let through on its own is taken
    back and the agent's next change asks. The file still says Auto, which no later start takes up
    (`test_after_a_restart_only_a_saved_plan_counts_as_the_choice`)."""
    state: CoreState = client.app.state.core  # type: ignore[attr-defined]
    service = state.assistant
    client.post("/project/create", json={"folder": str(tmp_path / "a")}, headers=AUTH).raise_for_status()
    client.put("/assistant/mode", json={"mode": "auto"}, headers=scoped(client)).raise_for_status()
    # A running agent, without its process.
    service.approval_world = lambda: world_of("c0", "c1")
    with service._lock:
        service._opening, service._token, service._state = "o", "agent-token", "ready"
        service._thread = AssistantThread("o", 1, token="agent-token")
    change = {"order": ["c1", "c0"]}
    by_auto, _ = asyncio.run(asyncio.wait_for(service.request_grant("reorder_cuts", change), 30))
    assert by_auto is not None and service.grant_info(by_auto) is not None

    # Only the clock of the retries: sleeping moves it.
    now = 0.0

    def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    monkeypatch.setattr(fileio, "time", SimpleNamespace(monotonic=lambda: now, sleep=sleep))
    path = state.settings.path
    body = {"mode": "manual"} if route == "/assistant/mode" else "manual"
    at_each_try: list[tuple[str, bool]] = []  # the mode, and whether Auto's grant still counts
    with refused(path, monkeypatch):
        refusing = os.replace

        def replace(src: Any, dst: Any) -> None:
            if Path(dst) == path:
                kept = service.grant_info(by_auto) is not None
                at_each_try.append((service.status(entries=False).mode, kept))
            refusing(src, dst)

        monkeypatch.setattr(os, "replace", replace)
        r = client.put(route, json=body, headers=AUTH)
    assert now >= fileio.REPLACE_RETRY_SECONDS
    assert r.status_code == 500, r.text
    assert "manual is in force, but settings.json could not be written" in r.json()["error"]["message"]
    assert at_each_try[0] == ("manual", False)  # before anything was refused
    assert set(at_each_try) == {("manual", False)}
    assert client.get("/assistant", headers=AUTH).json()["mode"] == "manual"
    assert client.get("/settings", headers=AUTH).json()["values"][st.ASSISTANT_MODE_KEY] == "manual"
    assert service._session_choice == "manual"
    assert json.loads(path.read_text(encoding="utf-8"))["values"][st.ASSISTANT_MODE_KEY] == "auto"
    assert [p.name for p in path.parent.glob(".settings.*")] == []

    async def next_change() -> str | None:
        async with asyncio.timeout(30):  # to the end of the request
            asked = asyncio.create_task(service.request_grant("reorder_cuts", change))
            while not asked.done() and service._entries[-1].status != "pending":
                await asyncio.sleep(0.01)
            assert not asked.done(), "the change did not ask"
            service.decide(service._entries[-1].id, False, thread_instance=1)
            return (await asked)[0]

    assert service.grant_info(by_auto) is None
    assert asyncio.run(next_change()) is None


def test_mode_refusal_logs_never_carry_the_raw_value(
    client: TestClient, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """an invalid value may carry anything the client put there; logs name fixed reasons only."""
    client.post("/project/create", json={"folder": str(tmp_path / "a")}, headers=AUTH).raise_for_status()
    late = scoped(client)
    client.post("/project/create", json={"folder": str(tmp_path / "b")}, headers=AUTH).raise_for_status()
    marker = {"secret": "MARKER-311"}
    key = f"/settings/values/{st.ASSISTANT_MODE_KEY}"
    with caplog.at_level(logging.INFO, logger="komadirector"):
        assert client.put(key, json=marker, headers=scoped(client)).status_code == 400
        assert client.put(key, json="auto", headers=late).status_code == 409
        assert client.put(key, json="manual", headers=scoped(client)).status_code == 200
    assert "MARKER-311" not in caplog.text
    # Another opening is refused by the central check of a change.
    assert "refused: not_a_mode" in caplog.text and "refused: ProjectChangedError" in caplog.text
    assert "assistant mode chosen: manual" in caplog.text


def test_serve_emits_the_cores_info_records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """with serve's logging setup (`logs.setup_logging`) the core's INFO records for choices,
    starts and resets are written whatever uvicorn's `--log-level`; set up again, one set of handlers."""
    from komadirector import logs

    monkeypatch.delenv(logs.LOG_LEVEL_ENV, raising=False)
    root = logging.getLogger()
    saved = (root.level, list(root.handlers))
    try:
        path = logs.setup_logging(folder=tmp_path, stderr=False)
        logs.setup_logging(folder=tmp_path, stderr=False)  # idempotent: the earlier handlers are replaced
        assert len(logs._installed) == 1
        assert logging.getLogger("komadirector.api.state").isEnabledFor(logging.INFO)
        logging.getLogger("komadirector.api.state").info("assistant mode chosen: manual (revision 1)")
        for handler in logs._installed:
            handler.flush()
        assert path is not None
        assert any(
            "assistant mode chosen: manual" in f.read_text(encoding="utf-8")
            for f in tmp_path.glob("core-*.log")
        )
    finally:
        for handler in list(logs._installed):
            root.removeHandler(handler)
            handler.close()
        logs._installed.clear()
        root.setLevel(saved[0])
        root.handlers[:] = saved[1]


@pytest.mark.parametrize("bad", ["", "abc", "-1", "1.5", "  "])
def test_a_malformed_revision_never_blocks_a_downgrade(client: TestClient, tmp_path: Path, bad: str) -> None:
    """Manual, plan, auto-approve off and a clear ignore X-Assistant-Mode-Revision whatever it
    holds, on all three routes; an upgrade with a malformed revision answers 409 (not 422)."""
    client.post("/project/create", json={"folder": str(tmp_path / "a")}, headers=AUTH).raise_for_status()
    key = f"/settings/values/{st.ASSISTANT_MODE_KEY}"
    downgrades = [
        (key, "manual", "manual"),
        ("/assistant/mode", {"mode": "plan"}, "plan"),
        ("/assistant/auto-approve", {"on": False}, "manual"),
    ]
    for route, body, after in downgrades:
        client.put(key, json="auto", headers=scoped(client)).raise_for_status()
        r = client.put(route, json=body, headers={**scoped(client), REVISION: bad})
        assert r.status_code in (200, 204), r.text
        assert client.get("/assistant", headers=AUTH).json()["mode"] == after
    upgrades = [
        (key, "auto"),
        ("/assistant/mode", {"mode": "accept_edits"}),
        ("/assistant/auto-approve", {"on": True}),
    ]
    for route, body in upgrades:
        r = client.put(route, json=body, headers={**scoped(client), REVISION: bad})
        assert r.status_code == 409, r.text
    assert client.get("/assistant", headers=AUTH).json()["mode"] == "manual"


def test_a_late_downgrade_from_another_project_opening_is_refused(
    client: TestClient, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Plan, Manual or a clear made in A and delivered after B opened is refused with 409 and changes
    nothing in B: no stored choice, no live mode, no revision (`docs/design/project-opening.md`).
    The refusal is logged."""
    state: CoreState = client.app.state.core  # type: ignore[attr-defined]
    key = f"/settings/values/{st.ASSISTANT_MODE_KEY}"
    client.post("/project/create", json={"folder": str(tmp_path / "a")}, headers=AUTH).raise_for_status()
    late = {**AUTH, "X-Project-Session": client.get("/project", headers=AUTH).json()["session"]}
    client.post("/project/create", json={"folder": str(tmp_path / "b")}, headers=AUTH).raise_for_status()
    for b_choice in (None, "plan"):
        if b_choice is not None:
            client.put(key, json=b_choice, headers=scoped(client)).raise_for_status()
        before = client.get("/settings", headers=AUTH).json()
        with caplog.at_level(logging.INFO, logger="komadirector"):
            for route, body in (
                (key, "plan"),
                ("/assistant/mode", {"mode": "manual"}),
                ("/assistant/auto-approve", {"on": False}),
            ):
                assert client.put(route, json=body, headers=late).status_code == 409
            assert client.delete(key, headers=late).status_code == 409
        after = client.get("/settings", headers=AUTH).json()
        assert after["values"].get(st.ASSISTANT_MODE_KEY) == before["values"].get(st.ASSISTANT_MODE_KEY)
        assert after["assistantModeRevision"] == before["assistantModeRevision"]
        assert client.get("/assistant", headers=AUTH).json()["mode"] == (b_choice or "manual")
        assert state.assistant._session_choice == b_choice
        assert "refused" in caplog.text
    # A downgrade made with no project open (empty header) and delivered in B: the same.
    client.put(key, json="auto", headers=scoped(client)).raise_for_status()
    assert client.put(key, json="manual", headers={**AUTH, "X-Project-Session": ""}).status_code == 409
    assert client.get("/assistant", headers=AUTH).json()["mode"] == "auto"


@pytest.mark.parametrize("change", ["none", "resumed", "other_project"])
def test_a_thread_bound_message_is_checked_again_after_its_attachments_are_read(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """A message bound to a thread (a plan's Run as) is checked again right before it is added,
    after its images are read. A stop and resume of the same thread meanwhile (another `threadInstance`)
    or another project opening answers 409 and adds nothing."""
    import threading

    from acp.schema import TextContentBlock

    from komadirector.assistant import service as service_module

    state: CoreState = client.app.state.core  # type: ignore[attr-defined]
    client.post("/project/create", json={"folder": str(tmp_path / "a")}, headers=AUTH).raise_for_status()
    assistant = state.assistant

    def running_thread() -> None:
        # What `commit_start` installs for thread t1, without an agent process.
        with assistant._lock:
            assistant._thread_instance += 1
            assistant._thread = AssistantThread(
                assistant._opening, assistant._thread_instance, prompts=asyncio.Queue()
            )
            assistant._state, assistant._image_prompts, assistant._thread_id = "ready", True, "t1"

    running_thread()
    instance = assistant.status(entries=False).thread_instance
    reading, release = threading.Event(), threading.Event()

    def held_image(path: Path) -> object:
        reading.set()
        assert release.wait(10)
        return TextContentBlock(type="text", text="image")

    monkeypatch.setattr(service_module, "_image_block", held_image)
    image = tmp_path / "cut.png"
    image.write_bytes(b"png")
    body = {"text": "run it", "images": [str(image)], "threadId": "t1", "threadInstance": instance}
    headers = scoped(client)
    answer: list[int] = []
    sender = threading.Thread(
        target=lambda: answer.append(client.post("/assistant/prompt", json=body, headers=headers).status_code)
    )
    sender.start()
    assert reading.wait(10)
    if change == "resumed":
        assistant.retire_current()  # stopped, and the same thread resumed
        running_thread()
    elif change == "other_project":
        client.post("/project/create", json={"folder": str(tmp_path / "b")}, headers=AUTH).raise_for_status()
        running_thread()
    release.set()
    sender.join(10)
    users = [e for e in assistant.status().entries if e.kind == "user"]
    if change == "none":
        assert answer == [204]
        assert len(users) == 1
    else:
        assert answer == [409]
        assert users == []


def test_a_mode_write_answers_with_the_receipt_of_its_own_choice(client: TestClient, tmp_path: Path) -> None:
    """(round 6 B1): the answer to a mode write is built after the choice; another client's Manual can
    commit in between. The answer's `assistantModeReceipt` is read where the choice was taken, so it names
    this write's own revision and mode, while `assistantModeRevision` and `values` already show the Manual."""
    import threading

    state: CoreState = client.app.state.core  # type: ignore[attr-defined]
    client.post("/project/create", json={"folder": str(tmp_path / "a")}, headers=AUTH).raise_for_status()
    key = f"/settings/values/{st.ASSISTANT_MODE_KEY}"
    headers = scoped(client)
    chosen_at = int(headers[REVISION]) + 1
    publish = state.events.publish
    paused, resume = threading.Event(), threading.Event()

    def held_publish(event: dict[str, object]) -> None:
        if event.get("type") == "settings.changed" and not paused.is_set():
            paused.set()  # the Accept edits choice is taken; its answer is not built yet
            assert resume.wait(10)
        publish(event)

    state.events.publish = held_publish  # type: ignore[method-assign]
    answer: list[dict[str, object]] = []
    writer = threading.Thread(
        target=lambda: answer.append(client.put(key, json="accept_edits", headers=headers).json())
    )
    writer.start()
    assert paused.wait(10)
    # Another client chooses Manual (no session header: it applies).
    assert client.put("/assistant/mode", json={"mode": "manual"}, headers=AUTH).status_code == 204
    resume.set()
    writer.join(10)
    view = answer[0]
    assert view["assistantModeReceipt"] == {"mode": "accept_edits", "revision": chosen_at}
    assert view["assistantModeRevision"] == chosen_at + 1
    assert view["values"][st.ASSISTANT_MODE_KEY] == "manual"  # type: ignore[index]
    # Continued from the receipt (not the answer's later revision), an upgrade is refused.
    assert client.put(key, json="auto", headers={**headers, REVISION: str(chosen_at)}).status_code == 409
    assert client.get("/assistant", headers=AUTH).json()["mode"] == "manual"
    # A stale downgrade is refused (409); other settings have no receipt.
    late = {**AUTH, "X-Project-Session": "gone"}
    assert client.put(key, json="plan", headers=late).status_code == 409
    assert client.put("/settings/values/flag", json=True, headers=AUTH).json()["assistantModeReceipt"] is None


def test_an_oversized_revision_is_refused_not_an_error(client: TestClient, tmp_path: Path) -> None:
    """(round 6 S2): a revision of thousands of digits (beyond int()'s limit) answers 409 on an
    upgrade, never 500; a downgrade ignores it."""
    client.post("/project/create", json={"folder": str(tmp_path / "a")}, headers=AUTH).raise_for_status()
    key = f"/settings/values/{st.ASSISTANT_MODE_KEY}"
    huge = "9" * 4301
    for digits in (huge, "1" * 19):
        r = client.put(key, json="accept_edits", headers={**scoped(client), REVISION: digits})
        assert r.status_code == 409, r.text
    assert client.put(key, json="manual", headers={**scoped(client), REVISION: huge}).status_code == 200
