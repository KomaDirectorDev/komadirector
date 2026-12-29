"""connections.json, trusted-workflows.json and the Save as journal while they cannot be read."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from held_files import Clock, Refusal, content, held, windows_only
from komadirector_comfyui import plugin as comfyui_plugin
from komadirector_comfyui.pack import load_bundled_packs
from komadirector_comfyui.plugin import ComfyUIPlugin
from PIL import Image
from test_workflow_editing import FakeWorkflowPlugin

from komadirector import connections as conn
from komadirector.__main__ import _open_on_launch
from komadirector.api import ApiConfig, CoreState, create_app, workflow_routes
from komadirector.fileio import REPLACE_RETRY_SECONDS
from komadirector.plugins import PluginRegistry, Source
from komadirector.plugins import trust as tr
from komadirector.project import store, untitled
from komadirector.project.errors import ProjectWriteError

URL = "KOMADIRECTOR_COMFYUI_URL"
AGENT = "KOMADIRECTOR_ACP_AGENT_COMMAND"
SECRET = "dummy-token"
STORED = {"version": 1, "comfyuiUrl": "http://stored:1", "comfyuiPacksDir": None, "acpAgentCommand": "agent"}


@pytest.fixture(autouse=True)
def clean_env() -> Iterator[None]:
    """No managed variable leaks in from the machine or out to other tests."""
    saved = {n: os.environ.pop(n) for n in conn.MANAGED_ENV if n in os.environ}
    yield
    for n in conn.MANAGED_ENV:
        os.environ.pop(n, None)
    os.environ.update(saved)
    conn._applied.clear()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return Clock(monkeypatch)


@pytest.fixture
def cfg(isolated_config_dir: Path) -> Path:
    return isolated_config_dir


def client_of(state: CoreState) -> TestClient:
    app = create_app(ApiConfig(token="t", allowed_hosts=["testserver"]), state)
    return TestClient(app, headers={"Authorization": "Bearer t"})


def change(client: TestClient, state: CoreState, method: str, url: str, body: Any = None) -> Any:
    """A change named for the open project, as the UI sends it."""
    return client.request(method, url, json=body, headers={"X-Project-Opening": state.current_opening()})


def refuse_moves(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """No broken file can be moved aside, until the returned function is called."""
    real = os.replace

    def refuse(src: Any, dst: Any) -> None:
        if ".bad-" in str(dst):
            raise PermissionError(13, "held")
        real(src, dst)

    monkeypatch.setattr(os, "replace", refuse)
    return lambda: monkeypatch.setattr(os, "replace", real)


# ------------------------------------------------------------------ connections.json


def write_connections(cfg: Path) -> Path:
    path = cfg / conn.CONNECTIONS_FILE
    path.write_text(json.dumps(STORED), encoding="utf-8")
    return path


@windows_only
def test_held_connections_are_kept_and_used_when_let_go(cfg: Path, clock: Clock) -> None:
    path = write_connections(cfg)
    before = content(path)
    with held(path) as let_go:
        store_ = conn.ConnectionsStore()  # the core starts
        assert clock.now >= REPLACE_RETRY_SECONDS
        assert store_.get() == conn.Connections() and URL not in os.environ
        with pytest.raises(ProjectWriteError):
            store_.update({"comfyui_url": "http://new:2"})
        let_go()
    assert content(path) == before
    assert [p.name for p in cfg.iterdir()] == [path.name]
    store_.refresh()
    assert os.environ[URL] == "http://stored:1"


@windows_only
def test_connections_refused_for_a_moment_are_read_at_start(
    cfg: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_connections(cfg)
    refused = Refusal(monkeypatch, conn.CONNECTIONS_FILE)
    refused.on_try = lambda: refused.free() if refused.tries == 3 else None
    assert conn.ConnectionsStore().get().comfyui_url == "http://stored:1"
    assert clock.now < REPLACE_RETRY_SECONDS


def test_unread_connections_refuse_a_change_and_come_back(
    cfg: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, clock: Clock
) -> None:
    path = write_connections(cfg)
    before = content(path)
    refused = Refusal(monkeypatch, conn.CONNECTIONS_FILE)
    state = CoreState()
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(state.events, "publish", events.append)
    restarts: list[int] = []
    monkeypatch.setattr(state, "restart_process_plugins", lambda: restarts.append(1))
    with client_of(state) as client, caplog.at_level(logging.DEBUG):
        assert client.get("/connections").json()["comfyuiUrl"]["value"] is None
        r = client.put("/connections", json={"comfyuiUrl": "http://user-typed:2"})
        assert r.status_code == 500
        assert "nothing was changed" in r.json()["error"]["message"]
        assert client.put("/connections", json={"comfyuiUrl": None}).status_code == 500  # no silent clear
        assert content(path) == before and URL not in os.environ
        assert not events and not restarts

        refused.free()
        assert client.get("/connections").json()["comfyuiUrl"]["value"] == "http://stored:1"
        assert os.environ[URL] == "http://stored:1" and os.environ[AGENT] == "agent"
        assert events == [{"type": "connections.changed"}] and restarts == [1]
        client.get("/connections")
        assert len(events) == 1
    assert "cannot be read" in caplog.text
    for private in ("user-typed", "stored:1", str(cfg), cfg.name):
        assert private not in caplog.text


@pytest.mark.parametrize("url", ["/plugins", "/runtime/env"])
def test_other_requests_take_the_connections_too(
    cfg: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock, url: str
) -> None:
    write_connections(cfg)
    refused = Refusal(monkeypatch, conn.CONNECTIONS_FILE)
    state = CoreState(plugins=PluginRegistry())
    with client_of(state) as client:
        assert state.connections.get() == conn.Connections()
        refused.free()
        r = client.put(url, json={}) if url == "/runtime/env" else client.get(url)
        assert r.status_code == 200
    assert os.environ[URL] == "http://stored:1"


def test_a_job_takes_the_connections_before_it_picks_its_plugin(
    cfg: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    write_connections(cfg)
    refused = Refusal(monkeypatch, conn.CONNECTIONS_FILE)
    state = CoreState(plugins=PluginRegistry())
    with client_of(state) as client:
        change(client, state, "POST", "/project/create", {"folder": str(tmp_path / "p")}).raise_for_status()
        assert state.connections.get() == conn.Connections()
        refused.free()
        r = change(client, state, "POST", "/jobs", {"pluginId": "generate.none", "input": {}})
        assert r.status_code == 404, r.text
    assert os.environ[URL] == "http://stored:1"


def test_a_change_is_applied_to_the_values_read_late(
    cfg: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    path = write_connections(cfg)
    refused = Refusal(monkeypatch, conn.CONNECTIONS_FILE)
    store_ = conn.ConnectionsStore()
    told: list[list[str]] = []
    store_.on_late_values = told.append
    refused.free()
    store_.update({"comfyui_url": "http://new:2"})
    assert json.loads(content(path)) == {**STORED, "comfyuiUrl": "http://new:2"}
    assert os.environ[AGENT] == "agent" and os.environ[URL] == "http://new:2"
    assert len(told) == 1 and set(told[0]) == {URL, AGENT}


def test_values_read_late_are_told_also_when_the_save_fails(
    cfg: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    write_connections(cfg)
    refused = Refusal(monkeypatch, conn.CONNECTIONS_FILE)
    store_ = conn.ConnectionsStore()
    told: list[list[str]] = []
    store_.on_late_values = told.append
    refused.free()

    def full(*_: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(conn, "replace_file", full)
    with pytest.raises(OSError, match="No space"):
        store_.update({"comfyui_url": "http://new:2"})
    assert len(told) == 1 and os.environ[URL] == "http://stored:1"


def test_a_real_variable_still_wins_over_values_read_late(
    cfg: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    write_connections(cfg)
    monkeypatch.setenv(URL, "http://real:9")
    refused = Refusal(monkeypatch, conn.CONNECTIONS_FILE)
    store_ = conn.ConnectionsStore()
    refused.free()
    store_.refresh()
    assert os.environ[URL] == "http://real:9" and os.environ[AGENT] == "agent"


def test_broken_connections_that_cannot_be_moved_do_not_stop_the_start(
    cfg: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    path = cfg / conn.CONNECTIONS_FILE
    path.write_text("{broken", encoding="utf-8")
    allow = refuse_moves(monkeypatch)
    store_ = conn.ConnectionsStore()
    with pytest.raises(ProjectWriteError):
        store_.update({"comfyui_url": "http://new:2"})
    assert content(path) == b"{broken"
    allow()
    store_.update({"comfyui_url": "http://new:2"})
    assert json.loads(content(path))["comfyuiUrl"] == "http://new:2"
    assert [p.read_bytes() for p in cfg.glob("connections.json.bad-*")] == [b"{broken"]


def test_a_token_waits_for_its_address_in_health_checks_and_jobs(
    cfg: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plugin would send it to its default address, where the user's server is not."""
    write_connections(cfg)
    monkeypatch.setattr(conn, "REPLACE_RETRY_SECONDS", 0)
    refused = Refusal(monkeypatch, conn.CONNECTIONS_FILE)
    sent: set[tuple[str, str | None]] = set()

    def answer(request: httpx.Request) -> httpx.Response:
        sent.add((f"{request.url.host}:{request.url.port}", request.headers.get("Authorization")))
        return httpx.Response(503)

    pack = next(p for p in load_bundled_packs() if p.mapping.id == "generate.comfyui-t2i")
    registry = PluginRegistry()
    registry.add(ComfyUIPlugin(pack, transport=httpx.MockTransport(answer)), Source.BUILTIN, "test")
    state = CoreState(plugins=registry)
    state._connections = conn.ConnectionsStore(wait=0)
    state._connections.on_late_values = state.connections_changed
    at_restart: list[tuple[str | None, str | None]] = []
    monkeypatch.setattr(
        state,
        "restart_process_plugins",
        lambda: at_restart.append((os.environ.get(URL), os.environ.get(conn.COMFYUI_TOKEN))),
    )
    picture = tmp_path / "a.png"
    Image.new("RGB", (8, 8)).save(picture)

    def use_plugin(client: TestClient) -> set[tuple[str, str | None]]:
        """What the plugin sends in a health check, and then in a job (each has to send something)."""
        seen: set[tuple[str, str | None]] = set()
        client.get("/plugins/generate.comfyui-t2i/health").raise_for_status()
        assert sent
        seen |= sent
        sent.clear()
        a, b = client.get("/project").json()["project"]["cuts"][:2]
        job = {"pluginId": "generate.comfyui-t2i", "input": {"cut_a": a["src"], "cut_b": b["src"]}}
        r = change(client, state, "POST", "/jobs", {**job, "useCache": False})
        assert r.status_code == 200, r.text
        state.jobs.wait(r.json()["id"], 20)
        assert sent
        seen |= sent
        sent.clear()
        return seen

    with client_of(state) as client:
        change(client, state, "POST", "/project/create", {"folder": str(tmp_path / "p")}).raise_for_status()
        paths = {"files": [str(picture), str(picture)]}
        change(client, state, "POST", "/cuts/import", paths).raise_for_status()
        view = client.put("/runtime/env", json={conn.COMFYUI_TOKEN: SECRET}).json()
        assert view["secrets"][conn.COMFYUI_TOKEN]["source"] == "stored"
        assert use_plugin(client) == {("127.0.0.1:8188", None)}
        assert not at_restart

        refused.free()
        client.get("/plugins").raise_for_status()
        sent.clear()
        assert at_restart == [("http://stored:1", SECRET)]
        assert use_plugin(client) == {("stored:1", f"Bearer {SECRET}")}


def test_a_token_never_goes_with_the_address_from_before_it(
    cfg: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    """The core takes the file right after the plugin's first look at its environment."""
    write_connections(cfg)
    refused = Refusal(monkeypatch, conn.CONNECTIONS_FILE)
    store_ = conn.ConnectionsStore()
    store_.set_secrets({conn.COMFYUI_TOKEN: SECRET})
    looks: list[str] = []

    class Environ:
        def get(self, name: str, default: str | None = None) -> str | None:
            value = os.environ.get(name, default)
            looks.append(name)
            if len(looks) == 1:
                refused.free()
                store_.refresh()
            return value

    monkeypatch.setattr(comfyui_plugin, "os", SimpleNamespace(environ=Environ()))
    pack = next(p for p in load_bundled_packs() if p.mapping.id == "generate.comfyui-t2i")
    client = ComfyUIPlugin(pack)._client()
    assert set(looks) == {URL, conn.COMFYUI_TOKEN} and os.environ[conn.COMFYUI_TOKEN] == SECRET
    assert client.base_url == "http://stored:1" or client._headers() == {}


@pytest.mark.parametrize("first", ["read", "change"])
def test_the_address_is_in_the_environment_before_the_token(
    cfg: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock, first: str
) -> None:
    write_connections(cfg)
    refused = Refusal(monkeypatch, conn.CONNECTIONS_FILE)
    store_ = conn.ConnectionsStore()
    store_.set_secrets({conn.COMFYUI_TOKEN: SECRET})
    address_at_token: list[str | None] = []
    environ = type(os.environ)
    real = environ.__setitem__

    def setitem(self: Any, name: str, value: str) -> None:
        if name == conn.COMFYUI_TOKEN:
            address_at_token.append(os.environ.get(URL))
        real(self, name, value)

    monkeypatch.setattr(environ, "__setitem__", setitem)
    refused.free()
    if first == "read":
        store_.refresh()
    else:
        store_.update({"acp_agent_command": "other"})
    assert address_at_token == ["http://stored:1"]


@pytest.mark.parametrize("known", ["no file", "real variable"])
def test_a_token_whose_address_is_known_is_not_held_back(
    cfg: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock, known: str
) -> None:
    if known == "real variable":
        write_connections(cfg)
        monkeypatch.setenv(URL, "http://real:9")
        Refusal(monkeypatch, conn.CONNECTIONS_FILE)
    store_ = conn.ConnectionsStore()
    assert store_.set_secrets({conn.COMFYUI_TOKEN: SECRET}) == [conn.COMFYUI_TOKEN]
    assert os.environ[conn.COMFYUI_TOKEN] == SECRET


def test_a_secret_without_an_address_of_the_users_is_not_held_back(
    cfg: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    write_connections(cfg)
    Refusal(monkeypatch, conn.CONNECTIONS_FILE)
    assert conn.ConnectionsStore().set_secrets({conn.GEMINI_API_KEY: SECRET}) == [conn.GEMINI_API_KEY]


# ------------------------------------------------------------------ trusted-workflows.json


def trusted_file(cfg: Path) -> tuple[tr.ProjectPluginTrustStore, Path]:
    """A store with one record, `one`."""
    trust = tr.ProjectPluginTrustStore()
    trust.trust("one", "w", "m")
    return trust, cfg / tr.TRUST_FILE


def test_a_refused_trust_file_trusts_nothing_and_loses_nothing(
    cfg: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    trust, path = trusted_file(cfg)
    before = content(path)
    refused = Refusal(monkeypatch, tr.TRUST_FILE)
    assert not trust.is_trusted("one", "w", "m")
    with pytest.raises(ProjectWriteError, match="nothing was changed"):
        trust.trust("two", "w", "m")
    with pytest.raises(ProjectWriteError, match="nothing was changed"):
        trust.revoke("one")
    assert content(path) == before
    assert str(cfg) not in caplog.text
    refused.free()
    assert trust.is_trusted("one", "w", "m") and not trust.is_trusted("two", "w", "m")
    trust.trust("two", "w", "m")
    assert trust.is_trusted("one", "w", "m")
    assert trust.revoke("one") == 1 and not trust.is_trusted("one", "w", "m")


@windows_only
def test_a_held_trust_file_is_kept(cfg: Path, clock: Clock) -> None:
    trust, path = trusted_file(cfg)
    before = content(path)
    with held(path):
        assert not trust.is_trusted("one", "w", "m")
        with pytest.raises(ProjectWriteError):
            trust.trust("two", "w", "m")
    assert content(path) == before
    assert trust.is_trusted("one", "w", "m")


@windows_only
def test_trust_checks_wait_once_until_the_file_is_read(
    cfg: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    trust, _ = trusted_file(cfg)
    refused = Refusal(monkeypatch, tr.TRUST_FILE)
    refused.on_try = lambda: refused.free() if refused.tries == 3 else None
    assert trust.is_trusted("one", "w", "m")  # refused for a moment only

    refused.on, refused.on_try = True, lambda: None
    start = clock.now
    assert not trust.is_trusted("one", "w", "m")
    waited = clock.now - start
    assert waited >= tr.CHECK_WAIT_SECONDS
    assert not trust.is_trusted("one", "w", "m")
    assert clock.now - start == waited


def test_a_broken_trust_file_is_replaced_as_before(cfg: Path) -> None:
    (cfg / tr.TRUST_FILE).write_text("{broken", encoding="utf-8")
    trust = tr.ProjectPluginTrustStore()
    assert not trust.is_trusted("one", "w", "m")
    trust.trust("one", "w", "m")
    assert trust.is_trusted("one", "w", "m")


def test_the_api_never_says_trusted_when_it_was_not_stored(
    cfg: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    """Confirming is refused; an approved Apply is written, and its pack stays unconfirmed, which it says."""
    plugin = FakeWorkflowPlugin("generate.pack")
    registry = PluginRegistry()
    registry.add(FakeWorkflowPlugin("generate.pack"), Source.BUILTIN, "test-base")
    registry.register_project_loader(lambda folder: [plugin], origin="test-project")
    state = CoreState(plugins=registry)
    trust, path = trusted_file(cfg)
    before = content(path)
    notes: list[list[str]] = []
    real_note = workflow_routes._note

    def note(state: CoreState, request: Any, written: Any, diff: list[str]) -> None:
        notes.append(diff)
        real_note(state, request, written, diff)

    monkeypatch.setattr(workflow_routes, "_note", note)
    base = "/plugins/generate.pack"
    with client_of(state) as client:
        r = change(client, state, "POST", "/project/create", {"folder": str(tmp_path / "p")})
        assert r.status_code == 200, r.text
        refused = Refusal(monkeypatch, tr.TRUST_FILE)
        view = client.get(f"{base}/trust").json()
        hashes = {k: view[k] for k in ("workflowHash", "mappingHash")}
        r = change(client, state, "POST", f"{base}/trust", hashes)
        assert r.status_code == 500 and "nothing was changed" in r.json()["error"]["message"]

        ops = {"ops": [{"op": "set_input", "node_id": "1", "input": "steps", "value": 30}]}
        staged = change(client, state, "POST", f"{base}/workflow/validate", ops).json()
        body = {k: staged[k] for k in ("proposalId", "workflowHash", "mappingHash")}
        r = change(client, state, "POST", f"{base}/workflow/apply", body)
        assert r.status_code == 200, r.text
        assert "confirm it" in notes[0][-1]
        assert content(path) == before
        refused.free()
        assert not state.trust.is_trusted("generate.pack", staged["workflowHash"], staged["mappingHash"])
        assert trust.is_trusted("one", "w", "m")


# ------------------------------------------------------------------ the Save as journal


class Interrupted:
    """A Save as that published its copy and then stopped: `source` is not marked, the journal is left."""

    def __init__(self, tmp_path: Path) -> None:
        self.source = untitled.create().folder.resolve()
        (self.source / "notes.txt").write_text("the user's", encoding="utf-8")  # so New keeps the folder
        self.target = (tmp_path / "saved").resolve()
        untitled.move_or_copy(self.source, self.target)
        self.journal = untitled.save_as_journal_path()
        self.age(self.source, -10)

    def age(self, folder: Path, seconds: float) -> None:
        """Set the project's time to that of the journal plus `seconds`."""
        at = self.journal.stat().st_mtime + seconds
        os.utime(folder / store.PROJECT_FILE, (at, at))


@pytest.fixture
def interrupted(tmp_path: Path) -> Interrupted:
    return Interrupted(tmp_path)


def recent(state: CoreState) -> list[Path]:
    return [Path(r.folder) for r in state.settings.get().recent_projects]


@windows_only
def test_a_held_journal_waits_for_the_next_start(interrupted: Interrupted, clock: Clock) -> None:
    before = content(interrupted.journal)
    with held(interrupted.journal):
        _open_on_launch(CoreState())  # the core starts
    assert content(interrupted.journal) == before
    assert not untitled.is_saved(interrupted.source)
    state = CoreState()
    _open_on_launch(state)
    assert untitled.is_saved(interrupted.source) and not interrupted.journal.exists()
    assert recent(state)[0] == interrupted.target


@windows_only
def test_a_journal_refused_for_a_moment_is_used(
    interrupted: Interrupted, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    refused = Refusal(monkeypatch, untitled.SAVE_AS_JOURNAL_FILE)
    refused.on_try = lambda: refused.free() if refused.tries == 3 else None
    recovered = untitled.reconcile_save_as()
    assert recovered is not None and recovered.completed


def test_a_new_save_as_never_replaces_a_journal_that_was_not_read(
    interrupted: Interrupted, tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    refused = Refusal(monkeypatch, untitled.SAVE_AS_JOURNAL_FILE)
    before = content(interrupted.journal)
    state = CoreState()
    _open_on_launch(state)
    with client_of(state) as client:
        r = change(client, state, "POST", "/project/untitled")
        assert r.status_code == 200, r.text
        source = Path(r.json()["folder"])
        assert source.resolve() != interrupted.source
        body = {"folder": str(source), "target": str(tmp_path / "second")}
        r = change(client, state, "POST", "/project/save-as", body)
        assert r.status_code == 500 and "not saved" in r.json()["error"]["message"]
        assert content(interrupted.journal) == before and not (tmp_path / "second").exists()

        refused.free()
        r = change(client, state, "POST", "/project/save-as", body)
        assert r.status_code == 200, r.text
    assert untitled.is_saved(interrupted.source) and not interrupted.journal.exists()
    assert recent(state)[:2] == [(tmp_path / "second").resolve(), interrupted.target]


def test_a_source_worked_on_since_is_not_marked_saved(interrupted: Interrupted) -> None:
    """The journal was kept over a session in which the user went on in the untitled project."""
    interrupted.age(interrupted.source, 10)
    recovered = untitled.reconcile_save_as()
    assert recovered is not None and not recovered.completed
    assert recovered.folder == interrupted.source
    assert not untitled.is_saved(interrupted.source) and not interrupted.journal.exists()


def test_the_open_project_is_not_marked_saved_by_an_old_journal(interrupted: Interrupted) -> None:
    recovered = untitled.reconcile_save_as(interrupted.source)
    assert recovered is not None and not recovered.completed
    assert not untitled.is_saved(interrupted.source)


@pytest.mark.parametrize("why", ["open", "newer"])
def test_an_original_that_does_not_open_right_now_is_not_marked_saved(
    interrupted: Interrupted, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    if why == "newer":
        interrupted.age(interrupted.source, 10)
    real = store.open_project

    def refuse(folder: Path, *args: Any, **kwargs: Any) -> store.OpenProject:
        if Path(folder).resolve() == interrupted.source:
            raise PermissionError(13, "held")
        return real(folder, *args, **kwargs)

    monkeypatch.setattr(store, "open_project", refuse)
    recovered = untitled.reconcile_save_as(interrupted.source if why == "open" else None)
    assert recovered is not None and not recovered.completed
    assert not untitled.is_saved(interrupted.source)


def test_a_save_as_whose_original_is_gone_is_completed_as_before(interrupted: Interrupted) -> None:
    (interrupted.source / store.PROJECT_FILE).unlink()
    recovered = untitled.reconcile_save_as(interrupted.source)
    assert recovered is not None and recovered.completed and recovered.folder == interrupted.target
