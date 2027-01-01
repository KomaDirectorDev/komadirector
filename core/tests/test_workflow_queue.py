"""Registry and workflow edits on the operation queue.

Covers workflow reload ordering, conditional writes, remote write budgets, and fenced unknown
outcomes. Remote cases run a real plugin server on loopback (`create_plugin_server` over a
generic fake) with a transport that can lose a reply after the server committed, drop a request
before it, or refuse a connection. `test_queue_mutations.py` reverts each invariant alone and
requires these tests to fail.

Only generic fake plugins (`AGENTS.md` Principle 1).
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import json
import os
import random
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from test_operation_queue import Blocker, in_thread, make_project, picture
from test_workflow_editing import FakeWorkflowPlugin

from komadirector import plugins as pl
from komadirector.api import ApiConfig, CoreState, create_app
from komadirector.api import workflow_routes as wr
from komadirector.api.opqueue import Kind, ManualRunner, current_slot
from komadirector.api.state import GrantWithdrawnError, ProjectScope, request_scope
from komadirector.assistant import GrantUse
from komadirector.plugins import runners
from komadirector.plugins.runners import Manifest, RemotePlugin
from komadirector.plugins.server import create_plugin_server
from komadirector.project import ProjectError, store, untitled
from komadirector.workflow_journal import WorkflowJournal, WorkflowJournalError

TOKEN = "workflow-queue-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
REMOTE_TOKEN_ENV = "TEST_WORKFLOW_QUEUE_REMOTE_TOKEN"
STEPS = [{"op": "set_input", "node_id": "1", "input": "steps", "value": 30}]


def steps(value: int) -> list[dict[str, Any]]:
    return [{"op": "set_input", "node_id": "1", "input": "steps", "value": value}]


# ================================================================== loopback remote with faults


@dataclass
class Faults:
    """What the core's transport does to the next request on a path (each fault fires once)."""

    lose_reply: set[str] = field(default_factory=set)
    """The request reaches the server, which commits; the reply never comes back."""
    drop_request: set[str] = field(default_factory=set)
    """The request is lost before the server sees it (the core still cannot know)."""
    refuse: set[str] = field(default_factory=set)
    """No connection: every request whose path contains one of these is refused (not once)."""
    answer: dict[str, Any] = field(default_factory=dict)
    """Path part -> JSON the server's reply is replaced with (after the server answered), every time."""
    sent: list[str] = field(default_factory=list)

    def factory(self) -> httpx.BaseTransport:
        return _FaultTransport(self)


class _FaultTransport(httpx.HTTPTransport):
    def __init__(self, faults: Faults) -> None:
        super().__init__()
        self.faults = faults

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if any(part in path for part in self.faults.refuse):
            raise httpx.ConnectError("refused for the test", request=request)
        if path in self.faults.drop_request:
            self.faults.drop_request.discard(path)
            raise httpx.ReadTimeout("dropped before the server for the test", request=request)
        self.faults.sent.append(path)
        response = super().handle_request(request)
        replaced = next((body for part, body in self.faults.answer.items() if part in path), None)
        if replaced is not None:
            response.read()
            response.close()
            return httpx.Response(200, json=replaced, request=request)
        if path in self.faults.lose_reply:
            self.faults.lose_reply.discard(path)
            response.read()
            response.close()
            raise httpx.ReadError("reply lost after the server committed, for the test", request=request)
        return response


@dataclass
class RemoteServer:
    url: str
    plugin: FakeWorkflowPlugin
    secret: str

    def post(self, path: str, body: dict[str, Any]) -> httpx.Response:
        return httpx.post(f"{self.url}{path}", json=body, headers={"Authorization": f"Bearer {self.secret}"})


@contextlib.contextmanager
def serve(plugin: object, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[str, str]]:
    secret = "remote-secret-workflow-queue"
    monkeypatch.setenv(REMOTE_TOKEN_ENV, secret)
    app = create_plugin_server(plugin, token_env=REMOTE_TOKEN_ENV)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10.0
    while not server.started:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}", secret
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def remote(monkeypatch: pytest.MonkeyPatch) -> Iterator[RemoteServer]:
    plugin = FakeWorkflowPlugin("generate.remote-graph", origin="remote")
    with serve(plugin, monkeypatch) as (url, secret):
        yield RemoteServer(url, plugin, secret)


def remote_plugin(server: RemoteServer, faults: Faults) -> RemotePlugin:
    manifest = Manifest(id=server.plugin.id, runner="remote", url=server.url, token_env=REMOTE_TOKEN_ENV)
    return RemotePlugin(manifest, transport_factory=faults.factory)


# ================================================================== the core


@dataclass
class Core:
    state: CoreState
    client: TestClient
    folder: Path
    events: list[dict[str, Any]]

    def validate(self, plugin_id: str, ops: list[dict[str, Any]] | None = None, **extra: Any) -> Any:
        body = {"ops": ops if ops is not None else STEPS} | extra
        return self.client.post(f"/plugins/{plugin_id}/workflow/validate", json=body)

    def staged(self, plugin_id: str, ops: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        response = self.validate(plugin_id, ops)
        assert response.status_code == 200, response.text
        body: dict[str, Any] = response.json()
        assert body["proposalId"], body
        return body

    def apply(self, plugin_id: str, staged: dict[str, Any]) -> Any:
        return self.client.post(
            f"/plugins/{plugin_id}/workflow/apply",
            json={
                "proposalId": staged["proposalId"],
                "workflowHash": staged["workflowHash"],
                "mappingHash": staged["mappingHash"],
            },
        )


@contextlib.contextmanager
def make_core(tmp_path: Path, *plugins: object, registry: pl.PluginRegistry | None = None) -> Iterator[Core]:
    reg = registry if registry is not None else pl.PluginRegistry()
    for plugin in plugins:
        reg.add(plugin, pl.Source.BUILTIN, "test")
    state = CoreState(plugins=reg)
    app = create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state)
    folder = make_project(tmp_path / "A", picture(tmp_path / "panel.png"))
    events: list[dict[str, Any]] = []
    with TestClient(app, headers=AUTH) as client:
        real = state.events.publish

        def publish(event: dict[str, Any]) -> None:
            events.append(event)
            real(event)

        state.events.publish = publish  # type: ignore[method-assign]
        response = client.post(
            "/project/open",
            json={"folder": str(folder)},
            headers={"X-Project-Opening": state.current_opening()},
        )
        assert response.status_code == 200, response.text
        yield Core(state, client, folder, events)


@pytest.fixture
def local(tmp_path: Path) -> Iterator[tuple[Core, FakeWorkflowPlugin]]:
    plugin = FakeWorkflowPlugin("generate.local-graph")
    with make_core(tmp_path, plugin) as core:
        yield core, plugin


@pytest.fixture
def remote_core(remote: RemoteServer, tmp_path: Path) -> Iterator[tuple[Core, RemoteServer, Faults]]:
    faults = Faults()
    proxy = remote_plugin(remote, faults)
    try:
        with make_core(tmp_path, proxy) as core:
            yield core, remote, faults
    finally:
        proxy.close()


def steps_in(plugin: FakeWorkflowPlugin) -> Any:
    """The live pack's step count."""
    node = cast(dict[str, Any], plugin.read_workflow_pack().workflow["1"])
    return node["inputs"]["steps"]


def error_type(response: Any) -> str:
    return str(response.json()["error"]["type"])


# ==================================================================.1 Create's provider


def test_create_writes_only_through_the_provider_that_validated_it(tmp_path: Path) -> None:
    a = FakeWorkflowPlugin("generate.graph-a")
    b = FakeWorkflowPlugin("generate.graph-b")
    with make_core(tmp_path, a, b) as core:
        mapping = {"id": "generate.new-pack", "role": "generate", "parameters": {}}
        staged = core.validate(a.id, mapping=mapping, newPack=True).json()
        assert staged["proposalId"], staged
        body = {
            "packId": "generate.new-pack",
            "role": "generate",
            "proposalId": staged["proposalId"],
            "workflowHash": staged["workflowHash"],
            "mappingHash": staged["mappingHash"],
        }
        refused = core.client.post("/workflows", json=body | {"providerPluginId": b.id})
        assert refused.status_code == 400, refused.text
        wrong_role = core.client.post("/workflows", json=body | {"role": "motion"})
        assert wrong_role.status_code == 400, wrong_role.text
        assert a.created == [] and b.created == []  # nothing reached either provider
        created = core.client.post("/workflows", json=body)
        assert created.status_code == 200, created.text
        assert a.created == ["generate.new-pack"] and b.created == []


# ==================================================================.2 superseded base


def test_superseded_base_refused_locally(
    local: tuple[Core, FakeWorkflowPlugin],
) -> None:
    core, plugin = local
    first, second = core.staged(plugin.id, steps(30)), core.staged(plugin.id, steps(40))
    assert core.apply(plugin.id, first).status_code == 200
    refused = core.apply(plugin.id, second)
    assert refused.status_code == 409, refused.text
    assert error_type(refused) == "WorkflowBaseChangedError"
    assert steps_in(plugin) == 30
    assert core.apply(plugin.id, second).status_code == 400  # its base is gone: the proposal too


def test_superseded_base_refused_by_the_remote(
    remote_core: tuple[Core, RemoteServer, Faults],
) -> None:
    core, server, _ = remote_core
    pid = server.plugin.id
    first, second = core.staged(pid, steps(30)), core.staged(pid, steps(40))
    assert core.apply(pid, first).status_code == 200
    refused = core.apply(pid, second)
    assert refused.status_code == 409, refused.text
    assert error_type(refused) == "WorkflowBaseChangedError"
    assert [rid for rid, _, _ in server.plugin._revisions] == ["r0001"]
    assert steps_in(server.plugin) == 30


# ==================================================================.3.1 reload in the slot


class Loaded(FakeWorkflowPlugin):
    """A project plugin: one new instance per load of a folder, which records closing."""

    def __init__(self, folder: Path, log: list[tuple[str, Path]]) -> None:
        super().__init__("generate.project-graph", origin="project")
        self.folder = folder
        self.log = log
        log.append(("load", folder))

    def close(self) -> None:
        self.log.append(("close", self.folder))


def project_registry(log: list[tuple[str, Path]], loads: list[Loaded]) -> pl.PluginRegistry:
    registry = pl.PluginRegistry()

    def loader(folder: Path) -> list[object]:
        plugin = Loaded(folder, log)
        loads.append(plugin)
        return [plugin]

    registry.register_project_loader(loader, origin="test:project-graph")
    return registry


def test_write_reloads_in_its_own_slot_before_a_queued_switch(tmp_path: Path) -> None:
    log: list[tuple[str, Path]] = []
    loads: list[Loaded] = []
    with make_core(tmp_path, registry=project_registry(log, loads)) as core:
        b = make_project(tmp_path / "B", picture(tmp_path / "panel.png"))
        staged = core.staged("generate.project-graph")
        log.clear()
        with Blocker(core.state) as blocker:
            applied = in_thread(lambda: core.apply("generate.project-graph", staged))
            blocker.waiting(1)
            opened = in_thread(lambda: core.client.post("/project/open", json={"folder": str(b)}))
            blocker.waiting(2)
        assert applied.result(10).status_code == 200
        assert opened.result(10).status_code == 200
        loaded = [folder for what, folder in log if what == "load"]
        assert loaded == [core.folder, b]  # the write's reload ran for its own folder, then the switch
        # B's instance stays
        assert cast(object, core.state.plugins.get("generate.project-graph")) is loads[-1]
        assert loads[-1].folder == b


def test_the_successors_registry_is_published_with_its_first_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log: list[tuple[str, Path]] = []
    loads: list[Loaded] = []
    with make_core(tmp_path, registry=project_registry(log, loads)) as core:
        b = make_project(tmp_path / "B", picture(tmp_path / "panel.png"))
        a_instance = core.state.plugins.get("generate.project-graph")
        assert cast(object, a_instance) is loads[-1]
        seen: list[object] = []
        real_build = core.state._build_snapshot

        def build(queue: Any) -> Any:
            seen.append(core.state.plugins.get("generate.project-graph"))  # still before the swap
            return real_build(queue)

        monkeypatch.setattr(core.state, "_build_snapshot", build)
        assert core.client.post("/project/open", json={"folder": str(b)}).status_code == 200
        assert seen[0] is a_instance  # B's plugins were staged, not yet published
        assert cast(object, core.state.plugins.get("generate.project-graph")) is loads[-1]
        assert ("close", core.folder) in log  # A's instance closed after the swap


def test_a_failed_switch_drops_the_plugins_it_staged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log: list[tuple[str, Path]] = []
    loads: list[Loaded] = []
    with make_core(tmp_path, registry=project_registry(log, loads)) as core:
        b = make_project(tmp_path / "B", picture(tmp_path / "panel.png"))
        a_instance = core.state.plugins.get("generate.project-graph")

        def refuse(queue: Any) -> Any:
            raise ProjectError("refused for the test")

        monkeypatch.setattr(core.state, "_build_snapshot", refuse)
        assert core.client.post("/project/open", json={"folder": str(b)}).status_code == 400
        assert core.state.plugins.get("generate.project-graph") is a_instance
        assert ("close", b) in log  # B's staged instance was closed, never published


# ==================================================================.4 unknown remote outcomes


def test_a_lost_reply_spends_the_proposal_and_fences_the_pack(
    remote_core: tuple[Core, RemoteServer, Faults],
) -> None:
    core, server, faults = remote_core
    pid = server.plugin.id
    staged = core.staged(pid)
    faults.lose_reply.add("/workflow/apply")
    lost = core.apply(pid, staged)
    assert lost.status_code == 409, lost.text
    assert error_type(lost) == "WorkflowOutcomeUnknownError"
    assert [rid for rid, _, _ in server.plugin._revisions] == ["r0001"]  # the server did write
    (entry,) = core.state.workflow_journal.entries()
    assert (entry.pack_id, entry.state) == (pid, "unknown")
    assert core.client.get(f"/plugins/{pid}").json()["workflowWriteFenced"] is True
    # The next attempt first asks the remote what happened (committed, so the fence lifts), and the
    # spent proposal is gone: the same approved edit is never written twice.
    again = core.apply(pid, staged)
    assert again.status_code == 400, again.text
    assert [rid for rid, _, _ in server.plugin._revisions] == ["r0001"]
    assert core.state.workflow_journal.entries() == []
    assert core.client.get(f"/plugins/{pid}").json()["workflowWriteFenced"] is False
    resumed = core.validate(pid, steps(50))
    assert resumed.status_code == 200, resumed.text
    assert trust_records(core) == []  # a remote's word never records trust


@dataclass
class FakeGrant:
    changing: bool = False
    settled: list[str] = field(default_factory=list)
    state: str = "reserved"
    alive: bool = True
    """False: the grant was withdrawn (Stop, a downgrade, a switch) after the request was authorized."""

    def live(self) -> bool:
        return self.alive  # True: not withdrawn, so the write is checked and sent

    def enter(self) -> bool:
        return self.alive  # the check of a change block (`GrantUse.enter`)

    def leave(self) -> None:
        pass

    def outdated(self, world: object) -> bool:
        return False  # what it replaces is as it was at the approval

    def withdraw(self) -> None:
        self.settled.append("withdraw")

    def spend(self) -> None:
        self.settled.append("spend")

    def release(self) -> None:
        self.settled.append("release")


@pytest.mark.parametrize(
    ("raised", "settled", "proposal_kept"),
    [
        (pl.WorkflowOutcomeUnknownError("lost"), ["spend"], False),
        (pl.WorkflowEditError("refused before writing"), ["release"], True),
        (pl.WorkflowBaseChangedError("base changed"), ["withdraw"], False),
    ],
    ids=["unknown", "refused", "base-changed"],
)
def test_each_outcome_settles_the_approval_once(
    local: tuple[Core, FakeWorkflowPlugin], raised: Exception, settled: list[str], proposal_kept: bool
) -> None:
    core, plugin = local
    staged = core.staged(plugin.id)
    grant = FakeGrant()
    token = request_scope.set(ProjectScope(grant=cast(GrantUse, grant)))
    try:

        def send(key: str) -> pl.WorkflowWriteResult:
            raise raised

        with pytest.raises(type(raised)):
            wr._write(
                core.state,
                plugin,
                pack_id=plugin.id,
                action="apply",
                proposal_id=staged["proposalId"],
                approved=None,
                send=send,
            )
    finally:
        request_scope.reset(token)
    assert grant.settled == settled
    assert (core.state.proposals.get(staged["proposalId"]) is not None) is proposal_kept


def test_a_withdrawn_grant_writes_nothing(local: tuple[Core, FakeWorkflowPlugin]) -> None:
    """A grant withdrawn between authorization and the slot refuses the write (403) before anything
    is sent or journaled, and gives its step back."""
    core, plugin = local
    staged = core.staged(plugin.id)
    grant = FakeGrant(alive=False)
    sent: list[str] = []
    token = request_scope.set(ProjectScope(grant=cast(GrantUse, grant)))
    try:

        def send(key: str) -> pl.WorkflowWriteResult:
            sent.append(key)
            raise AssertionError("a withdrawn grant must not write")

        with pytest.raises(GrantWithdrawnError):
            wr._write(
                core.state,
                plugin,
                pack_id=plugin.id,
                action="apply",
                proposal_id=staged["proposalId"],
                approved=None,
                send=send,
            )
    finally:
        request_scope.reset(token)
    assert sent == [] and grant.settled == ["release"]
    assert core.state.proposals.get(staged["proposalId"]) is not None
    assert core.state.workflow_journal.entries() == []


def test_an_unconfirmed_outcome_stays_fenced_across_reload_reopen_and_restart(
    remote_core: tuple[Core, RemoteServer, Faults], tmp_path: Path
) -> None:
    core, server, faults = remote_core
    pid = server.plugin.id
    staged = core.staged(pid)
    faults.lose_reply.add("/workflow/apply")
    assert error_type(core.apply(pid, staged)) == "WorkflowOutcomeUnknownError"
    faults.refuse.add("/resolve")  # nobody can say what happened
    for _ in ("first", "after reload", "after reopen"):
        fenced = core.validate(pid)
        assert fenced.status_code == 409, fenced.text
        assert error_type(fenced) == "WorkflowTargetFencedError"
        if _ == "first":
            core.state.reload_project_plugins()
        elif _ == "after reload":
            assert core.client.post("/project/open", json={"folder": str(core.folder)}).status_code == 200
    assert core.client.get(f"/plugins/{pid}/workflow").status_code == 200  # reads still work
    # A new core (a restart) reads the journal and keeps the fence.
    restarted = WorkflowJournal()
    (entry,) = restarted.entries()
    assert entry.state == "unknown"
    faults.refuse.clear()
    assert core.validate(pid).status_code == 200  # resolved as committed now


def test_a_write_lost_before_the_server_resolves_as_not_applied_and_its_copy_is_refused(
    remote_core: tuple[Core, RemoteServer, Faults],
) -> None:
    core, server, faults = remote_core
    pid = server.plugin.id
    staged = core.staged(pid)
    faults.drop_request.add("/workflow/apply")
    assert error_type(core.apply(pid, staged)) == "WorkflowOutcomeUnknownError"
    (entry,) = core.state.workflow_journal.entries()
    assert core.validate(pid).status_code == 200  # resolved: not applied, the fence lifts
    assert server.plugin._revisions == []
    late = server.post(
        "/workflow/apply",
        {
            "workflow": staged["workflowHash"] and server.plugin.read_workflow_pack().workflow,
            "mapping": server.plugin.read_workflow_pack().mapping,
            "operationKey": entry.operation_key,
        },
    )
    assert late.status_code == 409, late.text  # the late copy of the request is refused
    assert late.json()["detail"]["code"] == "operation_fenced"
    assert server.plugin._revisions == []


def test_the_server_replays_a_repeated_key_and_refuses_a_reused_one(remote: RemoteServer) -> None:
    pack = remote.plugin.read_workflow_pack()
    body = {
        "workflow": pack.workflow,
        "mapping": pack.mapping,
        "expected": {"workflowHash": pack.workflow_hash, "mappingHash": pack.mapping_hash},
        "operationKey": "key-0123456789",
    }
    first = remote.post("/workflow/apply", body)
    assert first.status_code == 200, first.text
    replay = remote.post("/workflow/apply", body)
    assert replay.status_code == 200 and replay.json() == first.json()
    assert len(remote.plugin._revisions) == 1  # written once
    reused = remote.post("/workflow/apply", body | {"note": "another write"})
    assert reused.status_code == 409 and reused.json()["detail"]["code"] == "operation_key_reused"
    resolved = remote.post("/workflow/operations/key-0123456789/resolve", {})
    assert resolved.json() == {"status": "committed", "result": first.json()}


def test_remote_write_budget_closes_the_transport_and_counts_as_unknown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    release = threading.Event()
    entered = threading.Event()

    class Slow(FakeWorkflowPlugin):
        def apply_workflow_edit(self, *args: Any, **kwargs: Any) -> pl.WorkflowWriteResult:
            entered.set()
            release.wait(10)
            return super().apply_workflow_edit(*args, **kwargs)

    slow = Slow("generate.slow-graph", origin="remote")
    monkeypatch.setattr(runners, "WORKFLOW_WRITE_BUDGET_SEC", 0.5)
    with serve(slow, monkeypatch) as (url, _secret):
        faults = Faults()
        proxy = remote_plugin(RemoteServer(url, slow, _secret), faults)
        with make_core(tmp_path, proxy) as core:
            staged = core.staged(slow.id)
            started = time.monotonic()
            answer = core.apply(slow.id, staged)
            elapsed = time.monotonic() - started
            assert entered.is_set()
            assert error_type(answer) == "WorkflowOutcomeUnknownError"
            assert elapsed < 3.0, elapsed  # the budget, not the server, ended the wait
            release.set()  # the server finishes the write after the core gave up
            deadline = time.monotonic() + 5
            while not slow._revisions:
                assert time.monotonic() < deadline
                time.sleep(0.02)
            assert core.validate(slow.id).status_code == 200  # resolved as committed
        proxy.close()


# ================================================================== an answer binds to the approved pack


OTHER_PACK = "generate.other-graph"


class MixedUp(FakeWorkflowPlugin):
    """Commits writes to its own pack but answers for `answer_as` (a store that mixes up its packs)."""

    answer_as = OTHER_PACK

    def apply_workflow_edit(self, *args: Any, **kwargs: Any) -> pl.WorkflowWriteResult:
        written = super().apply_workflow_edit(*args, **kwargs)
        return written.model_copy(update={"plugin_id": self.answer_as})


def announced(core: Core) -> list[str]:
    """Every plugin id the core announced as changed so far."""
    return [pid for e in core.events if e.get("type") == "plugins.changed" for pid in e["pluginIds"]]


def test_pack_binding_remote_answer_for_another_pack_is_unknown_and_trusts_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The user approved pack A; the remote wrote and answered for B. Before: B's hashes were trusted, B
    was announced and the write answered success. Now: the outcome is unknown, nothing is trusted, A
    stays fenced, and an outcome lookup that still names B keeps the fence."""
    mixed = MixedUp("generate.remote-graph", origin="remote")
    with serve(mixed, monkeypatch) as (url, secret):
        proxy = remote_plugin(RemoteServer(url, mixed, secret), Faults())
        try:
            with make_core(tmp_path, proxy) as core:
                pid = mixed.id
                staged = core.staged(pid)
                answer = core.apply(pid, staged)
                assert answer.status_code == 409, answer.text
                assert error_type(answer) == "WorkflowOutcomeUnknownError"
                assert OTHER_PACK in answer.json()["error"]["message"]
                assert [rid for rid, _, _ in mixed._revisions] == ["r0001"]  # the store did write
                pack = mixed.read_workflow_pack()
                for trusted in (pid, OTHER_PACK):
                    assert not core.state.trust.is_trusted(trusted, pack.workflow_hash, pack.mapping_hash)
                assert OTHER_PACK not in announced(core)
                (entry,) = core.state.workflow_journal.entries()
                assert (entry.pack_id, entry.state) == (pid, "unknown")
                # The lookup replays the answer for B: A stays fenced, B is still not trusted.
                for _ in range(2):
                    fenced = core.validate(pid, steps(40))
                    assert fenced.status_code == 409, fenced.text
                    assert error_type(fenced) == "WorkflowTargetFencedError"
                assert core.apply(pid, staged).status_code == 409  # fenced; the proposal is spent too
                assert len(core.state.workflow_journal.entries()) == 1
                assert not core.state.trust.is_trusted(OTHER_PACK, pack.workflow_hash, pack.mapping_hash)
                assert OTHER_PACK not in announced(core)
                assert [rid for rid, _, _ in mixed._revisions] == ["r0001"]
        finally:
            proxy.close()


@pytest.mark.parametrize(
    "lookup",
    [
        {"status": "not_applied", "result": "other"},
        {"status": "committed", "result": None},
        {"status": "not_applied", "result": "same"},
    ],
    ids=["not-applied-for-another-pack", "committed-without-result", "not-applied-with-result"],
)
def test_pack_binding_contradictory_lookup_keeps_the_fence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, lookup: dict[str, Any]
) -> None:
    """After a wrong-pack answer, lookup answers that pass the model but contradict themselves must not
    clear the fence. Before: the journal entry was settled, validate answered 200 and
    staged a new proposal for the pack."""
    mixed = MixedUp("generate.remote-graph", origin="remote")
    faults = Faults()
    with serve(mixed, monkeypatch) as (url, secret):
        proxy = remote_plugin(RemoteServer(url, mixed, secret), faults)
        try:
            with make_core(tmp_path, proxy) as core:
                pid = mixed.id
                staged = core.staged(pid)
                assert error_type(core.apply(pid, staged)) == "WorkflowOutcomeUnknownError"
                pack = mixed.read_workflow_pack()
                result = None
                if lookup["result"] is not None:
                    result = {
                        "pluginId": OTHER_PACK if lookup["result"] == "other" else pid,
                        "revision": "r0001",
                        "afterWorkflowHash": pack.workflow_hash,
                        "afterMappingHash": pack.mapping_hash,
                    }
                faults.answer["/resolve"] = {"status": lookup["status"], "result": result}
                for _ in range(2):
                    fenced = core.validate(pid, steps(40))
                    assert fenced.status_code == 409, fenced.text
                    assert error_type(fenced) == "WorkflowTargetFencedError"
                assert len(core.state.workflow_journal.entries()) == 1
                assert core.client.get(f"/plugins/{pid}").json()["workflowWriteFenced"] is True
                for trusted in (pid, OTHER_PACK):
                    assert not core.state.trust.is_trusted(trusted, pack.workflow_hash, pack.mapping_hash)
                # A correct answer (the store's own: committed, but for the other pack) still fences.
                faults.answer.clear()
                assert error_type(core.validate(pid, steps(40))) == "WorkflowTargetFencedError"
        finally:
            proxy.close()


def test_pack_binding_store_values_stay_out_of_default_logs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A store's pack id never reaches an INFO or higher log line."""
    marker = "generate.secret-marker-pack"
    mixed = MixedUp("generate.remote-graph", origin="remote")
    mixed.answer_as = marker
    with serve(mixed, monkeypatch) as (url, secret):
        proxy = remote_plugin(RemoteServer(url, mixed, secret), Faults())
        try:
            with make_core(tmp_path, proxy) as core:
                caplog.set_level("INFO")
                staged = core.staged(mixed.id)
                assert error_type(core.apply(mixed.id, staged)) == "WorkflowOutcomeUnknownError"
                assert error_type(core.validate(mixed.id)) == "WorkflowTargetFencedError"
        finally:
            proxy.close()
    assert not [r for r in caplog.records if r.levelno >= 20 and marker in r.getMessage()]


def test_pack_binding_edit_that_renames_its_pack_is_refused_before_it_is_sent(
    local: tuple[Core, FakeWorkflowPlugin],
) -> None:
    core, plugin = local
    mapping = plugin.read_workflow_pack().mapping | {"id": OTHER_PACK}
    staged = core.validate(plugin.id, mapping=mapping).json()
    assert staged["proposalId"], staged
    refused = core.apply(plugin.id, staged)
    assert refused.status_code == 400, refused.text
    assert OTHER_PACK in refused.json()["error"]["message"]
    assert plugin._revisions == []  # nothing reached the store
    assert core.state.proposals.get(staged["proposalId"]) is not None
    assert not core.state.is_refresh_fenced(plugin.id, core.folder)


def test_pack_binding_local_answer_for_another_pack_spends_the_approval_and_fences_the_pack(
    local: tuple[Core, FakeWorkflowPlugin],
) -> None:
    core, plugin = local
    staged = core.staged(plugin.id)
    grant = FakeGrant()
    token = request_scope.set(ProjectScope(grant=cast(GrantUse, grant)))
    try:

        def send(key: str) -> pl.WorkflowWriteResult:
            return pl.WorkflowWriteResult(
                plugin_id=OTHER_PACK, revision="r0002", after_workflow_hash="w", after_mapping_hash="m"
            )

        with pytest.raises(pl.WorkflowOutcomeUnknownError):
            wr._write(
                core.state,
                plugin,
                pack_id=plugin.id,
                action="apply",
                proposal_id=staged["proposalId"],
                approved=None,
                send=send,
            )
    finally:
        request_scope.reset(token)
    assert grant.settled == ["spend"]
    assert core.state.proposals.get(staged["proposalId"]) is None
    assert core.state.is_refresh_fenced(plugin.id, core.folder)
    assert not core.state.is_refresh_fenced(OTHER_PACK, core.folder)
    assert not core.state.trust.is_trusted(OTHER_PACK, "w", "m")
    assert OTHER_PACK not in announced(core)
    assert error_type(core.validate(plugin.id)) == "WorkflowTargetFencedError"


# ================================================================= a remote's answer never records trust


NEW_PACK = "generate.received-graph"
"""A pack a test creates on the remote; a project-folder pack with this id was received and not confirmed."""
RECEIVED = {"1": {"class_type": "BaseNode", "inputs": {"steps": 77}}}


def trust_records(core: Core) -> list[tuple[str, str, str]]:
    """Every (plugin id, workflow hash, mapping hash) trusted on this machine."""
    path = core.state.trust.path
    entries = json.loads(path.read_bytes())["entries"] if path.exists() else []
    return [(e["pluginId"], e["workflowHash"], e["mappingHash"]) for e in entries]


def receive(core: Core, pack_id: str, workflow: dict[str, Any] | None = None) -> pl.WorkflowPackRead:
    """Load a project-folder pack the user has not confirmed (it came with the project)."""
    pack = FakeWorkflowPlugin(pack_id, origin="project", workflow=workflow or RECEIVED)
    core.state.register_project_plugin(pack, origin="received")
    return pack.read_workflow_pack()


def confirmed(core: Core, pack_id: str) -> bool:
    """Whether the project-folder pack counts as trusted: the trust view and the plugin list agree."""
    view = core.client.get(f"/plugins/{pack_id}/trust").json()
    assert view["isProject"] is True
    assert core.client.get(f"/plugins/{pack_id}").json()["projectTrusted"] is view["trusted"]
    return bool(view["trusted"])


def result_for(pack_id: str, pack: pl.WorkflowPackRead) -> dict[str, Any]:
    """A write result on the wire that names `pack_id` and the hashes of `pack`."""
    return {
        "pluginId": pack_id,
        "revision": "r0001",
        "afterWorkflowHash": pack.workflow_hash,
        "afterMappingHash": pack.mapping_hash,
    }


def edit(core: Core, provider: str, action: str) -> Any:
    """Validate and write one edit through `provider`: `apply` to its pack or `create` of `NEW_PACK`."""
    if action == "apply":
        return core.apply(provider, core.staged(provider))
    new = {"workflow": {"1": {"class_type": "BaseNode", "inputs": {}}}, "newPack": True}
    staged = core.validate(provider, [], mapping={"id": NEW_PACK, "role": "generate"}, **new).json()
    return core.client.post(
        "/workflows",
        json={
            "proposalId": staged["proposalId"],
            "workflowHash": staged["workflowHash"],
            "mappingHash": staged["mappingHash"],
            "packId": NEW_PACK,
            "role": "generate",
        },
    )


@pytest.mark.parametrize("action", ["apply", "create"])
@pytest.mark.parametrize("wrong", ["id", "pack", "hashes"])
def test_remote_answer_with_a_wrong_id_pack_or_hashes_trusts_nothing(
    remote_core: tuple[Core, RemoteServer, Faults],
    caplog: pytest.LogCaptureFixture,
    action: str,
    wrong: str,
) -> None:
    """The answer to a write names another id, another pack with its hashes, or the right pack with foreign
    hashes: an unknown outcome. Before, the last one answered success and trusted the received pack."""
    core, server, faults = remote_core
    target = server.plugin.id if action == "apply" else NEW_PACK
    other = receive(core, OTHER_PACK)
    foreign = FakeWorkflowPlugin(target, workflow=RECEIVED).read_workflow_pack()
    faults.answer[f"/workflow/{action}"] = {
        "id": result_for(OTHER_PACK, server.plugin.read_workflow_pack()),
        "pack": result_for(OTHER_PACK, other),
        "hashes": result_for(target, foreign),
    }[wrong]
    caplog.set_level("INFO")
    answer = edit(core, server.plugin.id, action)
    assert answer.status_code == 409, answer.text
    assert error_type(answer) == "WorkflowOutcomeUnknownError"
    assert [(e.pack_id, e.state) for e in core.state.workflow_journal.entries()] == [(target, "unknown")]
    assert trust_records(core) == []
    assert OTHER_PACK not in announced(core)[1:]  # the first one is its own registration
    receive(core, target)
    assert not confirmed(core, target)
    assert not confirmed(core, OTHER_PACK)
    lines = [r.getMessage() for r in caplog.records if r.name.endswith("workflow_routes")]
    assert any("counted as an unknown outcome" in line for line in lines)
    assert not [x for x in lines if foreign.workflow_hash in x or OTHER_PACK in x]


@pytest.mark.parametrize("action", ["apply", "create"])
@pytest.mark.parametrize("wrong", ["id", "pack", "hashes"])
def test_lookup_with_a_wrong_id_pack_or_hashes_trusts_nothing(
    remote_core: tuple[Core, RemoteServer, Faults], action: str, wrong: str
) -> None:
    """The same answers to the outcome lookup after a lost reply. Before, foreign hashes were trusted."""
    core, server, faults = remote_core
    target = server.plugin.id if action == "apply" else NEW_PACK
    other = receive(core, OTHER_PACK)
    foreign = FakeWorkflowPlugin(target, workflow=RECEIVED).read_workflow_pack()
    faults.lose_reply.add(f"/workflow/{action}")
    assert error_type(edit(core, server.plugin.id, action)) == "WorkflowOutcomeUnknownError"
    result = {
        "id": result_for(OTHER_PACK, server.plugin.read_workflow_pack()),
        "pack": result_for(OTHER_PACK, other),
        "hashes": result_for(target, foreign),
    }[wrong]
    faults.answer["/resolve"] = {"status": "committed", "result": result}
    body = {"proposalId": "gone", "workflowHash": "w", "mappingHash": "m"}
    if action == "apply":
        core.client.post(f"/plugins/{target}/workflow/apply", json=body)
    else:
        edit(core, server.plugin.id, action)
    assert any("/resolve" in path for path in faults.sent)
    # A committed answer for this pack settles the fence; an answer for another pack keeps it.
    assert len(core.state.workflow_journal.entries()) == (0 if wrong == "hashes" else 1)
    assert trust_records(core) == []
    receive(core, target)
    assert not confirmed(core, target)
    assert not confirmed(core, OTHER_PACK)


@pytest.mark.parametrize("action", ["apply", "create"])
def test_remote_that_validates_with_foreign_hashes_trusts_nothing(
    remote_core: tuple[Core, RemoteServer, Faults], action: str
) -> None:
    """The approved hashes are the remote's word too: naming the same foreign ones in its validation and
    its answer passes the comparison, and still trusts nothing."""
    core, server, faults = remote_core
    target = server.plugin.id if action == "apply" else NEW_PACK
    foreign = FakeWorkflowPlugin(target, workflow=RECEIVED).read_workflow_pack()
    real = server.plugin.validate_workflow_edit

    def validate(**kwargs: Any) -> pl.WorkflowValidationResult:
        hashes = {"workflow_hash": foreign.workflow_hash, "mapping_hash": foreign.mapping_hash}
        return real(**kwargs).model_copy(update=hashes)

    server.plugin.validate_workflow_edit = validate  # type: ignore[method-assign]
    faults.answer[f"/workflow/{action}"] = result_for(target, foreign)
    answer = edit(core, server.plugin.id, action)
    assert answer.status_code == 200, answer.text
    assert trust_records(core) == []
    receive(core, target)
    assert not confirmed(core, target)


@pytest.mark.parametrize("lost", [False, True], ids=["answered", "lost"])
def test_remote_revert_trusts_nothing(remote_core: tuple[Core, RemoteServer, Faults], lost: bool) -> None:
    """A revert never trusts what it restores. Before, one whose reply was lost did, in the lookup."""
    core, server, faults = remote_core
    pid = server.plugin.id
    assert edit(core, pid, "apply").status_code == 200
    if lost:
        faults.lose_reply.add("/workflow/revert")
    reverted = core.client.post(f"/plugins/{pid}/workflow/revert", json={})
    assert reverted.status_code == (409 if lost else 200), reverted.text
    assert core.validate(pid).status_code == 200  # settles a lost one
    assert core.state.workflow_journal.entries() == []
    assert trust_records(core) == []


def test_an_honest_remote_write_commits_runs_and_leaves_old_records_alone(
    remote_core: tuple[Core, RemoteServer, Faults],
) -> None:
    """The remote pack needs no record: the write commits, a job is admitted. A record an earlier version
    stored stays and counts as before. A project-folder pack with the written content has to be confirmed."""
    core, server, _ = remote_core
    pid = server.plugin.id
    old = FakeWorkflowPlugin(pid, workflow=RECEIVED).read_workflow_pack()
    core.state.trust.trust(pid, old.workflow_hash, old.mapping_hash)
    before = trust_records(core)
    for action in ("apply", "create"):
        assert edit(core, pid, action).status_code == 200
    assert core.state.workflow_journal.entries() == []
    assert trust_records(core) == before == [(pid, old.workflow_hash, old.mapping_hash)]
    cut_a, cut_b = (c["src"] for c in core.client.get("/project").json()["project"]["cuts"])
    job = {"pluginId": pid, "input": {"cut_a": cut_a, "cut_b": cut_b}}
    assert core.client.post("/jobs", json=job).status_code == 200
    # The same pack on the remote and in the project folder at once.
    written = server.plugin.read_workflow_pack()
    receive(core, pid, cast(dict[str, Any], written.workflow))
    assert not confirmed(core, pid)
    refused = core.client.post("/jobs", json=job)
    assert error_type(refused) == "ProjectPluginUntrustedError"
    hashes = {"workflowHash": written.workflow_hash, "mappingHash": written.mapping_hash}
    assert core.client.post(f"/plugins/{pid}/trust", json=hashes).status_code == 200
    assert confirmed(core, pid)
    receive(core, pid)
    assert confirmed(core, pid)  # by the old record


@pytest.mark.parametrize("action", ["apply", "create"])
def test_an_honest_project_folder_write_ends_trusted(
    local: tuple[Core, FakeWorkflowPlugin], action: str
) -> None:
    """Unchanged: an approved write into the project folder is trusted for exactly the approved hashes."""
    core, plugin = local
    answer = edit(core, plugin.id, action)
    assert answer.status_code == 200, answer.text
    written = answer.json()
    hashes = (written["afterWorkflowHash"], written["afterMappingHash"])
    assert trust_records(core) == [(plugin.id if action == "apply" else NEW_PACK, *hashes)]


@pytest.mark.parametrize("marker", ["runner", "target"])
def test_either_marker_of_a_remote_store_is_enough_to_trust_nothing(
    local: tuple[Core, FakeWorkflowPlugin], monkeypatch: pytest.MonkeyPatch, marker: str
) -> None:
    """A plugin with only a remote runner, or only a workflow target: its committed write is not trusted."""
    core, plugin = local
    if marker == "runner":
        monkeypatch.setattr(plugin, "runner", pl.REMOTE, raising=False)
    else:
        monkeypatch.setattr(plugin, "workflow_target", lambda: "http://store.test")
    assert (pl.runner_of(plugin) == pl.REMOTE) is (marker == "runner")
    assert (pl.workflow_target(plugin) is not None) is (marker == "target")
    answer = edit(core, plugin.id, "apply")
    assert answer.status_code == 200, answer.text
    assert trust_records(core) == []


@pytest.mark.parametrize("missing", [False, True], ids=["other-hash", "no-hash"])
def test_a_project_folder_write_trusts_only_the_approved_hashes(
    local: tuple[Core, FakeWorkflowPlugin], monkeypatch: pytest.MonkeyPatch, missing: bool
) -> None:
    core, plugin = local
    real = plugin.apply_workflow_edit

    def apply(*args: Any, **kwargs: Any) -> pl.WorkflowWriteResult:
        return real(*args, **kwargs).model_copy(update={"after_mapping_hash": None if missing else "m"})

    monkeypatch.setattr(plugin, "apply_workflow_edit", apply)
    answer = edit(core, plugin.id, "apply")
    assert answer.status_code == (200 if missing else 409), answer.text
    assert trust_records(core) == []


def test_a_project_folder_revert_that_fails_midway_trusts_nothing(
    local: tuple[Core, FakeWorkflowPlugin], monkeypatch: pytest.MonkeyPatch
) -> None:
    core, plugin = local
    assert edit(core, plugin.id, "apply").status_code == 200
    before = trust_records(core)
    real = plugin.revert_workflow_pack

    def revert(*args: Any, **kwargs: Any) -> pl.WorkflowWriteResult:
        real(*args, **kwargs)
        raise OSError("lost for the test")

    monkeypatch.setattr(plugin, "revert_workflow_pack", revert)
    lost = core.client.post(f"/plugins/{plugin.id}/workflow/revert", json={})
    assert error_type(lost) == "WorkflowOutcomeUnknownError"
    assert error_type(core.validate(plugin.id)) == "WorkflowTargetFencedError"
    assert trust_records(core) == before


# ================================================================== conditional writes are opt-in


def test_a_provider_without_conditional_writes_is_read_and_run_but_not_edited(
    local: tuple[Core, FakeWorkflowPlugin],
) -> None:
    core, plugin = local
    plugin.conditional = False
    assert core.client.get(f"/plugins/{plugin.id}/workflow").status_code == 200
    view = core.client.get(f"/plugins/{plugin.id}").json()
    assert view["workflowEditable"] is True and view["workflowWritable"] is False
    refused = core.validate(plugin.id)
    assert refused.status_code == 400, refused.text
    assert plugin._revisions == []


def test_a_remote_without_the_capability_is_not_edited(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    plain = FakeWorkflowPlugin("generate.plain-graph", origin="remote")
    plain.conditional = False
    with serve(plain, monkeypatch) as (url, secret):
        faults = Faults()
        proxy = remote_plugin(RemoteServer(url, plain, secret), faults)
        assert proxy.supports_conditional_workflow_write() is False
        with make_core(tmp_path, proxy) as core:
            assert core.validate(plain.id).status_code == 400
            assert not any("/workflow/apply" in p or "/workflow/validate" in p for p in faults.sent)
        proxy.close()


# ================================================================== refresh after a committed write


def test_a_write_whose_reload_fails_stays_committed_and_fences_further_edits(
    local: tuple[Core, FakeWorkflowPlugin], monkeypatch: pytest.MonkeyPatch
) -> None:
    core, plugin = local
    staged = core.staged(plugin.id)
    real_reload = core.state.reload_project_plugins

    def broken() -> pl.ReloadResult:
        raise OSError("reload failed for the test")

    monkeypatch.setattr(core.state, "reload_project_plugins", broken)
    written = core.apply(plugin.id, staged)
    assert written.status_code == 200, written.text
    assert written.json()["refreshError"]
    refused = core.validate(plugin.id)
    assert refused.status_code == 409
    assert error_type(refused) == "WorkflowTargetFencedError"
    message = refused.json()["error"]["message"]
    assert "repair the workflow file, then open the project again" in message
    assert "reload plugins" not in message.lower()
    assert str(core.folder) not in message
    monkeypatch.setattr(core.state, "reload_project_plugins", real_reload)
    core.state.reload_project_plugins()
    assert core.validate(plugin.id).status_code == 200


def test_reopening_same_project_after_repairing_workflow_file_clears_block(
    tmp_path: Path,
) -> None:
    """Following the refusal advice clears the block: blocked, file repaired, same project opened
    again while open, then the next request goes through (point 3)."""
    pid = "generate.project-graph"
    reg = pl.PluginRegistry()
    reg.add(FakeWorkflowPlugin(pid, origin="bundled"), pl.Source.BUILTIN, "base")
    by_folder: dict[Path, FakeWorkflowPlugin] = {}

    def pack_file(folder: Path) -> Path:
        return folder / "workflows" / "pack.json"

    def loader(folder: Path) -> list[object]:
        path = pack_file(folder)
        if path.exists():
            # Real file read: invalid JSON simulates a broken workflow file on disk.
            json.loads(path.read_text(encoding="utf-8"))
        key = folder.resolve()
        plugin = by_folder.get(key)
        if plugin is None:
            plugin = FakeWorkflowPlugin(pid, origin="project")
            by_folder[key] = plugin
        return [plugin]

    reg.register_project_loader(loader, origin="test:file-backed-project-graph")

    with make_core(tmp_path, registry=reg) as core:
        wf_path = pack_file(core.folder)
        wf_path.parent.mkdir(parents=True, exist_ok=True)
        wf_path.write_text(json.dumps({"ok": True}), encoding="utf-8")

        staged = core.staged(pid, steps(30))
        # Corrupt the workflow file so the post-write reload fails.
        wf_path.write_text("{not valid json", encoding="utf-8")
        written = core.apply(pid, staged)
        assert written.status_code == 200, written.text
        assert written.json()["refreshError"]
        assert core.client.get(f"/plugins/{pid}").json()["workflowWriteFenced"] is True

        refused = core.validate(pid, steps(35))
        assert refused.status_code == 409
        assert error_type(refused) == "WorkflowTargetFencedError"
        message = refused.json()["error"]["message"]
        assert "repair the workflow file, then open the project again" in message
        assert "reload plugins" not in message.lower()
        assert str(core.folder) not in message
        assert "/" not in message and "\\" not in message

        # Opening the same project again while the file is still broken keeps the block.
        before_opening = core.client.get("/project").json()["opening"]
        reopened_broken = core.client.post("/project/open", json={"folder": str(core.folder)})
        assert reopened_broken.status_code == 200
        assert reopened_broken.json()["opening"] != before_opening
        assert core.client.get(f"/plugins/{pid}").json()["workflowWriteFenced"] is True
        assert error_type(core.validate(pid, steps(35))) == "WorkflowTargetFencedError"

        # Repair the workflow file, then open the same project again while it is open.
        wf_path.write_text(json.dumps({"ok": True}), encoding="utf-8")
        reopened_fixed = core.client.post("/project/open", json={"folder": str(core.folder)})
        assert reopened_fixed.status_code == 200
        assert reopened_fixed.json()["opening"] != reopened_broken.json()["opening"]
        assert core.client.get(f"/plugins/{pid}").json()["workflowWriteFenced"] is False

        next_staged = core.validate(pid, steps(35))
        assert next_staged.status_code == 200, next_staged.text
        applied = core.apply(pid, next_staged.json())
        assert applied.status_code == 200, applied.text
        assert applied.json()["refreshError"] is None


# ================================================================== local refresh fence scope


def _scoped_registry(
    fail_when: Callable[[Path], bool],
    *,
    with_base: bool = False,
) -> tuple[pl.PluginRegistry, dict[Path, FakeWorkflowPlugin]]:
    """Registry with a per-folder project pack that keeps each folder's written state across reloads
    and fails to load whenever `fail_when(folder)` is true."""
    reg = pl.PluginRegistry()
    if with_base:
        reg.add(FakeWorkflowPlugin("generate.project-graph", origin="bundled"), pl.Source.BUILTIN, "base")
    by_folder: dict[Path, FakeWorkflowPlugin] = {}

    def loader(folder: Path) -> list[object]:
        if fail_when(folder):
            raise OSError("project pack reload failed for the test")
        key = folder.resolve()
        plugin = by_folder.get(key)
        if plugin is None:
            plugin = FakeWorkflowPlugin("generate.project-graph", origin="project")
            by_folder[key] = plugin
        return [plugin]

    reg.register_project_loader(loader, origin="test:scoped-project-graph")
    return reg, by_folder


def test_refresh_fence_failed_reload_in_one_project_does_not_block_same_id_in_another_project(
    tmp_path: Path,
) -> None:
    """A failed local reload in project A must not block validating or applying the same pack id in B."""
    fail_folders: set[Path] = set()
    reg, _ = _scoped_registry(lambda folder: folder.resolve() in fail_folders, with_base=True)
    with make_core(tmp_path, registry=reg) as core:
        b = make_project(tmp_path / "B", picture(tmp_path / "panel.png"))
        pid = "generate.project-graph"
        staged_a = core.staged(pid, steps(30))
        fail_folders.add(core.folder.resolve())
        written_a = core.apply(pid, staged_a)
        assert written_a.status_code == 200, written_a.text
        assert written_a.json()["refreshError"]
        assert core.client.get(f"/plugins/{pid}").json()["workflowWriteFenced"] is True
        assert error_type(core.validate(pid, steps(35))) == "WorkflowTargetFencedError"

        # Open project B with a pack of the same id: it validates and applies normally.
        assert core.client.post("/project/open", json={"folder": str(b)}).status_code == 200
        assert core.client.get(f"/plugins/{pid}").json()["workflowWriteFenced"] is False
        staged_b = core.staged(pid, steps(40))
        applied_b = core.apply(pid, staged_b)
        assert applied_b.status_code == 200, applied_b.text
        assert applied_b.json()["refreshError"] is None


def test_refresh_fence_returning_to_first_project_keeps_block_until_reload_succeeds(tmp_path: Path) -> None:
    """Leaving A for B and coming back keeps A's block when A's reload still fails, and lifts it
    once a reload (explicit or on opening A) succeeds."""
    fail_folders: set[Path] = set()
    reg, _ = _scoped_registry(lambda folder: folder.resolve() in fail_folders, with_base=True)
    with make_core(tmp_path, registry=reg) as core:
        b = make_project(tmp_path / "B", picture(tmp_path / "panel.png"))
        pid = "generate.project-graph"
        staged_a = core.staged(pid, steps(30))
        staged_before = core.staged(pid, steps(32))
        create_mapping = {"id": pid, "role": "generate", "parameters": {}}
        staged_create = core.validate(pid, mapping=create_mapping, newPack=True).json()
        assert staged_create["proposalId"]

        fail_folders.add(core.folder.resolve())
        written_a = core.apply(pid, staged_a)
        assert written_a.status_code == 200 and written_a.json()["refreshError"]

        # While still in A: a second edit staged before the failure, revert, and create with the
        # same id are all refused with WorkflowTargetFencedError.
        assert error_type(core.apply(pid, staged_before)) == "WorkflowTargetFencedError"
        assert (
            error_type(core.client.post(f"/plugins/{pid}/workflow/revert", json={}))
            == "WorkflowTargetFencedError"
        )
        create_body = {
            "packId": pid,
            "role": "generate",
            "proposalId": staged_create["proposalId"],
            "workflowHash": staged_create["workflowHash"],
            "mappingHash": staged_create["mappingHash"],
        }
        assert error_type(core.client.post("/workflows", json=create_body)) == "WorkflowTargetFencedError"

        # Switch to B and reload there: B works, and B's reload does not lift A's block.
        assert core.client.post("/project/open", json={"folder": str(b)}).status_code == 200
        core.state.reload_project_plugins()
        assert core.validate(pid, steps(40)).status_code == 200

        # Come back to A (using another spelling of A's path) while A's reload still fails: the
        # block stays for validate, revert, and create with the same id.
        alt_base = str(core.folder.parent / "B" / ".." / core.folder.name)
        alt_spelling = (alt_base.upper() if sys.platform == "win32" else alt_base) + os.sep
        assert core.client.post("/project/open", json={"folder": alt_spelling}).status_code == 200
        assert core.client.get(f"/plugins/{pid}").json()["workflowWriteFenced"] is True
        assert error_type(core.validate(pid, steps(35))) == "WorkflowTargetFencedError"
        assert (
            error_type(core.client.post(f"/plugins/{pid}/workflow/revert", json={}))
            == "WorkflowTargetFencedError"
        )
        staged_create_again = core.validate(pid, mapping=create_mapping, newPack=True).json()
        assert staged_create_again["proposalId"]
        create_again_body = {
            "packId": pid,
            "role": "generate",
            "proposalId": staged_create_again["proposalId"],
            "workflowHash": staged_create_again["workflowHash"],
            "mappingHash": staged_create_again["mappingHash"],
        }
        assert (
            error_type(core.client.post("/workflows", json=create_again_body)) == "WorkflowTargetFencedError"
        )
        core.state.reload_project_plugins()
        assert error_type(core.validate(pid, steps(35))) == "WorkflowTargetFencedError"

        # Fix A and reload explicitly: the block lifts.
        fail_folders.discard(core.folder.resolve())
        core.state.reload_project_plugins()
        assert core.client.get(f"/plugins/{pid}").json()["workflowWriteFenced"] is False
        assert core.validate(pid, steps(35)).status_code == 200

        # Fail reload in A again, leave for B, fix A, and come back: opening A lifts the block.
        staged_a2 = core.staged(pid, steps(45))
        fail_folders.add(core.folder.resolve())
        written_a2 = core.apply(pid, staged_a2)
        assert written_a2.status_code == 200 and written_a2.json()["refreshError"]
        assert core.client.post("/project/open", json={"folder": str(b)}).status_code == 200
        fail_folders.discard(core.folder.resolve())
        assert core.client.post("/project/open", json={"folder": str(core.folder)}).status_code == 200
        assert core.client.get(f"/plugins/{pid}").json()["workflowWriteFenced"] is False
        assert core.validate(pid, steps(50)).status_code == 200


def test_refresh_fence_midway_write_failure_fences_only_its_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A local write that fails midway (`_write` unknown outcome) fences only its project folder,
    also when reopened by another path spelling, and does not block another project with the same id."""
    fail_folders: set[Path] = set()
    reg, by_folder = _scoped_registry(lambda folder: folder.resolve() in fail_folders, with_base=True)
    with make_core(tmp_path, registry=reg) as core:
        b = make_project(tmp_path / "B", picture(tmp_path / "panel.png"))
        pid = "generate.project-graph"
        staged_a = core.staged(pid, steps(30))
        plugin_a = by_folder[core.folder.resolve()]

        def explode(*args: Any, **kwargs: Any) -> pl.WorkflowWriteResult:
            raise RuntimeError("write failed midway for the test")

        monkeypatch.setattr(plugin_a, "apply_workflow_edit", explode)
        failed = core.apply(pid, staged_a)
        assert failed.status_code == 409, failed.text
        assert error_type(failed) == "WorkflowOutcomeUnknownError"
        assert core.client.get(f"/plugins/{pid}").json()["workflowWriteFenced"] is True
        assert error_type(core.validate(pid, steps(35))) == "WorkflowTargetFencedError"

        # Another spelling of A's path matches the resolved folder key.
        alt_base = str(core.folder.parent / "B" / ".." / core.folder.name)
        alt_spelling = Path((alt_base.upper() if sys.platform == "win32" else alt_base) + os.sep)
        assert core.state.is_refresh_fenced(pid, alt_spelling)

        # Project B with the same pack id validates and applies normally.
        assert core.client.post("/project/open", json={"folder": str(b)}).status_code == 200
        assert core.client.get(f"/plugins/{pid}").json()["workflowWriteFenced"] is False
        staged_b = core.staged(pid, steps(40))
        applied_b = core.apply(pid, staged_b)
        assert applied_b.status_code == 200 and applied_b.json()["refreshError"] is None

        # Returning to A while A's reload fails keeps the block; reloading cleanly lifts it.
        fail_folders.add(core.folder.resolve())
        assert core.client.post("/project/open", json={"folder": str(alt_spelling)}).status_code == 200
        assert error_type(core.validate(pid, steps(35))) == "WorkflowTargetFencedError"
        fail_folders.discard(core.folder.resolve())
        core.state.reload_project_plugins()
        assert core.validate(pid, steps(35)).status_code == 200


def test_refresh_fence_resolve_error_during_switch_leaves_current_project_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An OSError from `Path.resolve` during `handoff` fails in prepare before commit: A stays open
    and usable, and the next open works."""
    reg, _ = _scoped_registry(lambda _folder: False, with_base=True)
    with make_core(tmp_path, registry=reg) as core:
        b = make_project(tmp_path / "B", picture(tmp_path / "panel.png"))
        b_resolved = b.resolve()
        pid = "generate.project-graph"
        real_load = reg.load_project
        real_resolve = Path.resolve
        armed = {"on": False}

        def load_project(folder: Path) -> pl.StagedProject:
            staged = real_load(folder)
            if folder.resolve() == b_resolved:
                armed["on"] = True
            return staged

        def flaky_resolve(self: Path, strict: bool = False) -> Path:
            if armed["on"] and self == b_resolved:
                armed["on"] = False
                raise OSError(64, "network name no longer available")
            return real_resolve(self, strict=strict)

        monkeypatch.setattr(reg, "load_project", load_project)
        monkeypatch.setattr(Path, "resolve", flaky_resolve)
        with pytest.raises(OSError):
            core.client.post("/project/open", json={"folder": str(b)})
        # A is still open and usable (not stuck sealed with 409 "being switched").
        assert Path(core.client.get("/project").json()["folder"]).resolve() == core.folder.resolve()
        assert core.validate(pid, steps(30)).status_code == 200
        # The next open succeeds cleanly.
        monkeypatch.setattr(reg, "load_project", real_load)
        assert core.client.post("/project/open", json={"folder": str(b)}).status_code == 200
        assert Path(core.client.get("/project").json()["folder"]).resolve() == b_resolved


def test_refresh_fence_resolve_error_during_new_untitled_never_deletes_open_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An OSError from `Path.resolve` during New untitled fails before commit: A stays open and
    usable, and no open project folder is deleted."""
    monkeypatch.setenv("KOMADIRECTOR_CONFIG_DIR", str(tmp_path / "config"))
    reg, _ = _scoped_registry(lambda _folder: False, with_base=True)
    with make_core(tmp_path, registry=reg) as core:
        pid = "generate.project-graph"
        real_load = reg.load_project
        real_resolve = Path.resolve
        armed: dict[str, Path | None] = {"target": None}

        def load_project(folder: Path) -> pl.StagedProject:
            staged = real_load(folder)
            armed["target"] = folder
            return staged

        def flaky_resolve(self: Path, strict: bool = False) -> Path:
            if armed["target"] is not None and self == armed["target"]:
                armed["target"] = None
                raise OSError(64, "network name no longer available")
            return real_resolve(self, strict=strict)

        monkeypatch.setattr(reg, "load_project", load_project)
        monkeypatch.setattr(Path, "resolve", flaky_resolve)
        with pytest.raises(OSError):
            core.client.post("/project/untitled", json={})
        # A stayed open and its folder is intact; the failed untitled folder was not left open.
        open_folder = Path(core.client.get("/project").json()["folder"])
        assert open_folder.resolve() == core.folder.resolve()
        assert (open_folder / "project.json").is_file()
        assert core.validate(pid, steps(30)).status_code == 200
        monkeypatch.setattr(reg, "load_project", real_load)
        assert core.client.post("/project/untitled", json={}).status_code == 200


def test_refresh_fence_resolve_error_during_save_as_leaves_source_open_and_consistent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An OSError from `Path.resolve` for the Save as target fails before anything is copied:
    no target folder, no `save-as.json`, the untitled project stays open and editable,
    `reconcile_save_as()` changes nothing, and a retry to the same target succeeds (B1a)."""
    monkeypatch.setenv("KOMADIRECTOR_CONFIG_DIR", str(tmp_path / "config"))
    reg, _ = _scoped_registry(lambda _folder: False, with_base=True)
    with make_core(tmp_path, registry=reg) as core:
        created = core.client.post("/project/untitled", json={})
        assert created.status_code == 200, created.text
        untitled_folder = Path(created.json()["folder"])
        pid = "generate.project-graph"
        target = tmp_path / "C"
        real_resolve = Path.resolve
        armed = {"on": True}

        def flaky_resolve(self: Path, strict: bool = False) -> Path:
            if armed["on"] and self == target:
                armed["on"] = False
                raise OSError(64, "network name no longer available")
            return real_resolve(self, strict=strict)

        monkeypatch.setattr(Path, "resolve", flaky_resolve)
        with pytest.raises(OSError):
            core.client.post("/project/save-as", json={"folder": str(untitled_folder), "target": str(target)})
        # Nothing was copied or journaled; the untitled source stays open, consistent, and editable.
        assert not target.exists()
        assert not untitled.save_as_journal_path().exists()
        assert untitled.reconcile_save_as() is None
        assert not (untitled_folder / ".komadirector-saved.json").exists()
        assert core.state._op is not None and core.state._op.folder == untitled_folder
        assert (
            core.state.snapshot.project is not None and core.state.snapshot.project.folder == untitled_folder
        )
        assert Path(core.client.get("/project").json()["folder"]).resolve() == untitled_folder.resolve()
        staged = core.staged(pid, steps(30))
        assert core.apply(pid, staged).status_code == 200
        # A retry to the SAME target succeeds cleanly, and `relocate_project` makes no resolve()
        # call for the target after publish (fails without B1a if relocate_project resolves again).
        real_relocate = core.state.relocate_project
        relocate_armed = {"on": False}
        target_resolved = real_resolve(target)

        def guarded_relocate(op: Any, **kwargs: Any) -> Any:
            relocate_armed["on"] = True
            try:
                return real_relocate(op, **kwargs)
            finally:
                relocate_armed["on"] = False

        def guarded_resolve_target(self: Path, strict: bool = False) -> Path:
            if relocate_armed["on"] and self == target_resolved:
                raise OSError(64, "network name no longer available")
            return real_resolve(self, strict=strict)

        monkeypatch.setattr(Path, "resolve", guarded_resolve_target)
        monkeypatch.setattr(core.state, "relocate_project", guarded_relocate)
        saved = core.client.post(
            "/project/save-as", json={"folder": str(untitled_folder), "target": str(target)}
        )
        assert saved.status_code == 200, saved.text
        assert Path(core.client.get("/project").json()["folder"]).resolve() == target_resolved
        assert untitled.reconcile_save_as() is None


def test_refresh_fence_is_refresh_fenced_never_resolves_under_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`is_refresh_fenced` never calls `Path.resolve` while holding `CoreState.lock`, and skips
    `resolve()` entirely when `refresh_fenced` is empty or checking the open project."""
    reg, _ = _scoped_registry(lambda _folder: False, with_base=True)
    with make_core(tmp_path, registry=reg) as core:
        pid = "generate.project-graph"
        other = tmp_path / "other"
        real_resolve = Path.resolve
        calls: list[bool] = []

        def checked_resolve(self: Path, strict: bool = False) -> Path:
            held = {"acquired": False}

            def probe() -> None:
                got = core.state.lock.acquire(blocking=False)
                if got:
                    core.state.lock.release()
                held["acquired"] = got

            t = threading.Thread(target=probe)
            t.start()
            t.join(timeout=5)
            calls.append(held["acquired"])
            return real_resolve(self, strict=strict)

        monkeypatch.setattr(Path, "resolve", checked_resolve)
        # Empty set: zero resolve() calls.
        assert core.state.is_refresh_fenced(pid, other) is False
        assert calls == []
        # Non-empty set, checking the open project: reuses Snapshot.folder_key, zero resolve() calls.
        core.state.fence_refresh(pid, core.folder)
        assert core.state.is_refresh_fenced(pid, core.folder) is True
        assert calls == []
        # Non-empty set, checking another path: resolves outside CoreState.lock.
        assert core.state.is_refresh_fenced(pid, other) is False
        assert calls == [True]


def test_refresh_fence_snapshot_rebuild_keeps_folder_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rebuilding the committed snapshot on a project mutation preserves `Snapshot.folder_key`."""
    reg, _ = _scoped_registry(lambda _folder: False, with_base=True)
    with make_core(tmp_path, registry=reg) as core:
        pid = "generate.project-graph"
        expected = core.folder.resolve()
        assert core.state.snapshot.folder_key == expected
        before_snap = core.state.snapshot
        assert before_snap.project is not None
        cut_id = before_snap.project.project.cuts[0].id
        # Mutate the project so `_settled` rebuilds the snapshot.
        dup = core.client.post("/cuts/duplicate", json={"ids": [cut_id]})
        assert dup.status_code == 200, dup.text
        assert core.state.snapshot is not before_snap
        assert core.state.snapshot.folder_key == expected
        # `is_refresh_fenced` still uses the preserved key without calling `Path.resolve`.
        core.state.fence_refresh(pid, core.folder)
        monkeypatch.setattr(Path, "resolve", lambda self, strict=False: (_ for _ in ()).throw(AssertionError))
        assert core.state.is_refresh_fenced(pid, core.folder) is True


def test_refresh_fence_remote_journal_stays_separate_and_blocks_across_projects(
    remote_core: tuple[Core, RemoteServer, Faults], tmp_path: Path
) -> None:
    """An unknown remote outcome still blocks the remote pack after switching to another project."""
    core, server, faults = remote_core
    b = make_project(tmp_path / "B", picture(tmp_path / "panel.png"))
    pid = server.plugin.id
    staged = core.staged(pid)
    faults.lose_reply.add("/workflow/apply")
    assert error_type(core.apply(pid, staged)) == "WorkflowOutcomeUnknownError"
    faults.refuse.add("/resolve")

    # Switch to project B: the remote journal still fences the remote pack.
    assert core.client.post("/project/open", json={"folder": str(b)}).status_code == 200
    assert core.client.get(f"/plugins/{pid}").json()["workflowWriteFenced"] is True
    assert error_type(core.validate(pid)) == "WorkflowTargetFencedError"

    # Once the remote answers, the remote fence lifts as before (a local fence on the same id
    # does not affect the remote journal or block the remote plugin).
    core.state.fence_refresh(pid, b)
    faults.refuse.clear()
    assert core.validate(pid).status_code == 200
    assert core.client.get(f"/plugins/{pid}").json()["workflowWriteFenced"] is False


def test_refresh_fence_save_as_of_project_with_failed_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Save as carries the fence when the copied folder's reload also fails, and lifts it when
    the copied folder reloads cleanly."""
    monkeypatch.setenv("KOMADIRECTOR_CONFIG_DIR", str(tmp_path / "config"))

    # Case 1: broken marker is copied by Save as -> reload still fails in target -> stays fenced.
    reg1, _ = _scoped_registry(lambda folder: (folder / "workflows" / ".broken").exists(), with_base=True)
    with make_core(tmp_path / "case1", registry=reg1) as core:
        created = core.client.post("/project/untitled", json={})
        assert created.status_code == 200, created.text
        untitled_folder = Path(created.json()["folder"])
        pid = "generate.project-graph"
        staged = core.staged(pid, steps(30))
        marker = untitled_folder / "workflows" / ".broken"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("broken", encoding="utf-8")
        written = core.apply(pid, staged)
        assert written.status_code == 200 and written.json()["refreshError"]
        assert error_type(core.validate(pid)) == "WorkflowTargetFencedError"

        target = tmp_path / "case1" / "C"
        saved = core.client.post(
            "/project/save-as", json={"folder": str(untitled_folder), "target": str(target)}
        )
        assert saved.status_code == 200, saved.text
        assert core.client.get(f"/plugins/{pid}").json()["workflowWriteFenced"] is True
        assert error_type(core.validate(pid)) == "WorkflowTargetFencedError"

        (target / "workflows" / ".broken").unlink()
        core.state.reload_project_plugins()
        assert core.client.get(f"/plugins/{pid}").json()["workflowWriteFenced"] is False
        assert core.validate(pid).status_code == 200

    # Case 2: reload failure was specific to the old folder -> target reloads cleanly -> fence lifts.
    fail_folders: set[Path] = set()
    reg2, _ = _scoped_registry(lambda folder: folder.resolve() in fail_folders, with_base=True)
    with make_core(tmp_path / "case2", registry=reg2) as core:
        created = core.client.post("/project/untitled", json={})
        assert created.status_code == 200, created.text
        untitled_folder = Path(created.json()["folder"])
        pid = "generate.project-graph"
        staged = core.staged(pid, steps(30))
        fail_folders.add(untitled_folder.resolve())
        written = core.apply(pid, staged)
        assert written.status_code == 200 and written.json()["refreshError"]
        assert error_type(core.validate(pid)) == "WorkflowTargetFencedError"

        target = tmp_path / "case2" / "C"
        saved = core.client.post(
            "/project/save-as", json={"folder": str(untitled_folder), "target": str(target)}
        )
        assert saved.status_code == 200, saved.text
        assert core.client.get(f"/plugins/{pid}").json()["workflowWriteFenced"] is False
        staged_c = core.staged(pid, steps(40))
        applied_c = core.apply(pid, staged_c)
        assert applied_c.status_code == 200, applied_c.text
        assert applied_c.json()["refreshError"] is None


# ================================================================== journal


def test_a_write_journaled_as_pending_reads_as_unknown_after_a_restart(tmp_path: Path) -> None:
    journal = WorkflowJournal(tmp_path / "writes.json")
    journal.begin("http://remote", "generate.x", "generate.x", "k" * 16, "apply")
    (entry,) = WorkflowJournal(tmp_path / "writes.json").entries()
    assert entry.state == "unknown"
    journal.settle("http://remote", "generate.x")
    assert WorkflowJournal(tmp_path / "writes.json").entries() == []


def _journal_with_unknown_entry(path: Path) -> bytes:
    WorkflowJournal(path).begin("http://remote", "generate.x", "generate.x", "k" * 16, "apply")
    return path.read_bytes()


def test_journal_fail_closed_malformed_journal_stays_fenced_and_is_never_overwritten(tmp_path: Path) -> None:
    path = tmp_path / "writes.json"
    original = _journal_with_unknown_entry(path)
    torn = original[: len(original) // 2]
    path.write_bytes(torn)
    journal = WorkflowJournal(path)
    for _ in range(2):  # the second call fails closed too, never reading as empty
        with pytest.raises(WorkflowJournalError):
            journal.pending("http://remote", "generate.x")
    with pytest.raises(WorkflowJournalError):
        journal.begin("http://remote", "generate.y", "generate.y", "j" * 16, "apply")
    with pytest.raises(WorkflowJournalError):
        journal.settle("http://remote", "generate.x")
    assert journal.failed
    (copy,) = tmp_path.glob("writes.json.corrupt-*")
    assert copy.read_bytes() == torn  # kept for inspection, never overwritten
    assert not path.exists()
    # A restart stays fenced while the malformed copy is not repaired.
    with pytest.raises(WorkflowJournalError):
        WorkflowJournal(path).pending("http://remote", "generate.x")
    journal.repair()
    assert not journal.failed
    assert journal.entries() == []
    assert list(tmp_path.glob("writes.json.corrupt-*.reviewed")) == [copy.with_name(copy.name + ".reviewed")]
    journal.begin("http://remote", "generate.y", "generate.y", "j" * 16, "apply")


def test_journal_fail_closed_unreadable_journal_stays_fenced_until_repaired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "writes.json"
    original = _journal_with_unknown_entry(path)
    real_read = Path.read_bytes
    locked = {"on": True}

    def read_bytes(self: Path) -> bytes:
        if locked["on"] and self == path:
            raise PermissionError("share lock")
        return real_read(self)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    journal = WorkflowJournal(path)
    with pytest.raises(WorkflowJournalError):
        journal.pending("http://remote", "generate.x")
    locked["on"] = False  # the lock is gone, but this journal still fails closed
    with pytest.raises(WorkflowJournalError):
        journal.pending("http://remote", "generate.x")
    with pytest.raises(WorkflowJournalError):
        journal.begin("http://remote", "generate.x", "generate.x", "j" * 16, "apply")
    journal.mark_unknown("http://remote", "generate.x")  # best effort, still fenced
    assert path.read_bytes() == original  # begin never overwrote the unknown entry
    assert list(tmp_path.glob("writes.json.corrupt-*")) == []  # unreadable is not malformed
    journal.repair()
    entry = journal.pending("http://remote", "generate.x")
    assert entry is not None and entry.state == "unknown"


def test_journal_fail_closed_failed_journal_fences_remote_edits_on_every_attempt(
    remote_core: tuple[Core, RemoteServer, Faults],
) -> None:
    core, server, _ = remote_core
    pid = server.plugin.id
    staged = core.staged(pid)
    journal = WorkflowJournal(core.state.workflow_journal.path)
    journal.path.parent.mkdir(parents=True, exist_ok=True)
    journal.path.write_bytes(b"{not json")
    core.state.workflow_journal = journal
    for _ in range(2):
        refused = core.apply(pid, staged)
        assert refused.status_code == 409, refused.text
        assert error_type(refused) == "WorkflowTargetFencedError"
        assert core.client.get(f"/plugins/{pid}").json()["workflowWriteFenced"] is True
    assert server.plugin._revisions == []  # nothing was sent
    assert not journal.path.exists()  # no write recreated it over the malformed copy


# ================================================================== seeded interleavings


def test_the_trust_view_reads_entry_and_override_from_one_registry_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The override flag comes from the same registry read as the entry, not from a later live read."""
    base = FakeWorkflowPlugin("generate.shared-pack", origin="bundled")
    override = FakeWorkflowPlugin("generate.shared-pack", origin="project")
    registry = pl.PluginRegistry()
    registry.add(base, pl.Source.BUILTIN, "test-base")
    registry.register_project_loader(lambda folder: [override], origin="test-project")
    state = CoreState(plugins=registry)
    app = create_app(ApiConfig(token=TOKEN), state=state)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        created = client.post("/project/create", json={"folder": str(tmp_path / "proj")}, headers=AUTH)
        assert created.status_code == 200, created.text
        real_check = override.check_workflow_safety

        def check() -> Any:
            # A later registry state no longer has the base: the view must not mix it in.
            monkeypatch.setattr(state.plugins, "base_get", lambda plugin_id: None)
            return real_check()

        monkeypatch.setattr(override, "check_workflow_safety", check)
        response = client.get("/plugins/generate.shared-pack/trust", headers=AUTH)
        assert response.status_code == 200, response.text
        assert response.json()["overridesBase"] is True


def test_seeded_workflow_writes_and_switches_keep_every_write_in_its_opening(tmp_path: Path) -> None:
    """Across 12 seeds, both written and refused edits occur (each seed is checked in `_run_seed`)."""
    outcomes: set[str] = set()
    for seed in range(12):
        outcomes |= _run_seed(seed, tmp_path / f"seed{seed}")
    assert outcomes == {"written", "refused"}


def _run_seed(seed: int, tmp_path: Path) -> set[str]:
    """Staged edits, writes, reloads and switches admitted and run in a seeded order on the
    deterministic scheduler: a write runs only in the opening it was staged in and only through the
    plugin instance that staged it, no write or reload runs for a retired owner, every reload loads its
    own owner's folder."""
    rng = random.Random(seed)
    log: list[tuple[str, Path]] = []
    loads: list[Loaded] = []
    runner = ManualRunner()
    state = CoreState(plugins=project_registry(log, loads), runner=runner)
    folders = [make_project(tmp_path / name, picture(tmp_path / "panel.png")) for name in ("A", "B")]
    validation = FakeWorkflowPlugin("generate.project-graph").validate_workflow_edit(ops=STEPS)
    outcomes: list[str] = []

    def step_all() -> None:
        while True:
            with state.lock:
                ready = [q for q in runner.queues if q.pending()]
            if not ready:
                return
            rng.choice(ready).run_next()

    def admit(name: str, fn: Callable[[], Any], kind: Kind = Kind.WRITE) -> concurrent.futures.Future[Any]:
        token = request_scope.set(None)
        try:
            return state._admit(name, fn, kind)
        except Exception as e:
            failed: concurrent.futures.Future[Any] = concurrent.futures.Future()
            failed.set_exception(e)
            return failed
        finally:
            request_scope.reset(token)

    def open_folder(folder: Path) -> Callable[[], None]:
        def run() -> None:
            state.handoff(store.open_project(folder))

        return run

    def stage() -> str:
        """Stage an edit like validation does, in the slot of the owner open now."""
        slot = current_slot()
        assert slot is not None and slot.owner.project is not None
        staged = state.proposals.stage(
            project_folder=slot.owner.project.folder,
            plugin_id="generate.project-graph",
            target_pack_id="generate.project-graph",
            new_pack=False,
            validation=validation,
            opening=slot.owner.opening,
            provider=state.plugins.get("generate.project-graph"),
        )
        return staged.proposal_id

    def write(proposal_id: str) -> Callable[[], None]:
        def run() -> None:
            slot = current_slot()
            assert slot is not None and not slot.owner.retired
            op = slot.owner.project
            plugin = state.plugins.get("generate.project-graph")
            try:
                assert op is not None
                proposal = state.proposals.peek(
                    proposal_id,
                    workflow_hash=validation.workflow_hash,
                    mapping_hash=validation.mapping_hash,
                    project_folder=op.folder,
                    opening=slot.owner.opening,
                    provider=plugin,
                )
            except (pl.WorkflowEditError, AssertionError):
                outcomes.append("refused")
                return
            assert proposal.opening == slot.owner.opening
            assert cast(Loaded, plugin).folder == op.folder  # the instance belongs to this owner
            state.proposals.discard(proposal_id)
            outcomes.append("written")
            state.reload_project_plugins()
            assert loads[-1].folder == op.folder  # the reload loaded the slot owner's folder

        return run

    admit("open", open_folder(folders[0]), Kind.LIFECYCLE)
    step_all()
    futures: list[concurrent.futures.Future[Any]] = []
    staged: list[concurrent.futures.Future[Any]] = []
    for i in range(12):
        action = "stage" if i == 0 else rng.choice(["stage", "write", "write", "reload", "open"])
        if action == "stage":
            staged.append(admit("stage", stage))
        elif action == "write" and staged:
            done = [f for f in staged if f.done() and f.exception() is None]
            if done:
                futures.append(admit("write", write(rng.choice(done).result())))
        elif action == "reload":
            futures.append(admit("reload", lambda: state.reload_project_plugins()))
        elif action == "open":
            futures.append(admit("open", open_folder(rng.choice(folders)), Kind.LIFECYCLE))
        if rng.random() < 0.5:
            step_all()
    step_all()
    assert all(future.done() for future in [*futures, *staged])  # every operation settled
    loaded = [folder for what, folder in log if what == "load"]
    assert loaded and all(folder in folders for folder in loaded)
    return set(outcomes)
