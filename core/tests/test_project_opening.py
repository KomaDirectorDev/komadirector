"""One opening for the open project (docs/design/project-opening.md: core and assistant).

The core mints an opening id whenever it installs a project, keeps it across Save as, and checks a
request's expected opening (`X-Project-Opening`, its alias `X-Project-Session`, or the opening an
assistant token was authorized for) under its lock where the change commits. These tests pin each
boundary of that check, and a seeded interleaving test checks the invariant across them: no change
lands in an opening other than the one the request named, refusals leave the state untouched, a
grant step is spent once and only by a change that committed.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import io
import os
import random
import secrets
import sys
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from approval_world import issued
from fastapi.testclient import TestClient
from komadirector_fake.render import FakeGifRender
from PIL import Image
from pydantic import BaseModel
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from komadirector import logs
from komadirector import plugins as pl
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import OPENING_NONE, CoreState
from komadirector.api.timeline_routes import _save_export_to
from komadirector.assistant.service import Authorization, AuthResult, Grant
from komadirector.jobs import JobError, JobInfo
from komadirector.project import cuts, store, untitled
from komadirector.project import timeline as timeline_ops
from komadirector.project.errors import ProjectChangedError

TOKEN = "t"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
AGENT_TOKEN = "agent-token"
OPENING = "X-Project-Opening"
SESSION = "X-Project-Session"


# ------------------------------------------------------------------ fixtures and helpers


class NoSettings(BaseModel):
    pass


class Gate:
    """A generate plugin that finishes when the test lets it, ignoring cancel like a stuck native call."""

    id = "generate.fake-gate"
    version = "1"
    role = pl.Role.GENERATE
    capabilities: frozenset[str] = frozenset()
    settings_schema = NoSettings
    started = threading.Event()
    release = threading.Event()

    def health(self) -> pl.Health:
        return pl.Health.ok()

    def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
        self.started.set()
        self.release.wait(10)
        out = job.output_dir / "key.png"
        Image.new("RGB", (8, 8), "blue").save(out)
        return pl.Result.success([out], seed=job.seed)


class Instant:
    """A generate plugin that finishes after a short random delay, whatever happened meanwhile."""

    id = "generate.fake-instant"
    version = "1"
    role = pl.Role.GENERATE
    capabilities: frozenset[str] = frozenset()
    settings_schema = NoSettings

    def health(self) -> pl.Health:
        return pl.Health.ok()

    def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
        time.sleep(random.random() * 0.03)
        out = job.output_dir / "key.png"
        Image.new("RGB", (8, 8), "green").save(out)
        return pl.Result.success([out], seed=job.seed)


class Quick:
    """A prompt plugin that succeeds at once."""

    id = "prompt.fake-quick"
    version = "1"
    role = pl.Role.PROMPT
    capabilities: frozenset[str] = frozenset()
    settings_schema = NoSettings

    def health(self) -> pl.Health:
        return pl.Health.ok()

    def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
        return pl.Result.success(data={"prompt": "x"})


request_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("test_request", default=None)
on_response_start: list[Callable[[], None]] = []
"""Called (once each) as the next answer starts, after the route's checks: a change "right after"."""


class _RequestIds:
    """Puts the test's `X-Test-Request` header in a context variable the commit probes read."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        value = None
        if scope["type"] == "http":
            value = dict(scope["headers"]).get(b"x-test-request", b"").decode() or None
        token = request_id.set(value)

        async def starting(message: Message) -> None:
            if message["type"] == "http.response.start":
                while on_response_start:
                    on_response_start.pop(0)()
            await send(message)

        try:
            await self.app(scope, receive, starting)
        finally:
            request_id.reset(token)


@dataclass
class World:
    state: CoreState
    client: TestClient
    a: Path
    b: Path
    tmp: Path


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    Gate.started.clear()
    Gate.release.clear()
    registry = pl.PluginRegistry()
    registry.load_builtin([Gate, Quick, Instant, FakeGifRender])
    state = CoreState(plugins=registry)
    app = create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state)
    app.add_middleware(_RequestIds)
    source = tmp_path / "panel.png"
    Image.new("RGB", (40, 20), "red").save(source)
    a, b = project(tmp_path / "A", source), project(tmp_path / "B", source)
    with TestClient(app, headers=AUTH) as client:
        yield World(state, client, a, b, tmp_path)
    Gate.release.set()


def project(folder: Path, source: Path) -> Path:
    op = store.create(folder)
    cuts.import_files(op, [source, source])
    return op.folder


def open_(w: World, folder: Path, headers: dict[str, str] | None = None) -> dict[str, Any]:
    response = w.client.post("/project/open", json={"folder": str(folder)}, headers=headers or {})
    response.raise_for_status()
    body: dict[str, Any] = response.json()
    return body


def gap(w: World) -> tuple[str, str]:
    ids = [c["id"] for c in w.client.get("/project").json()["project"]["cuts"]]
    return ids[0], ids[1]


def prompt_of(folder: Path) -> str:
    op = store.open_project(folder)
    return " ".join(g.prompt.text for g in op.project.gaps if g.prompt is not None)


def add_grant(state: CoreState, after: str, before: str, text: str) -> tuple[str, Grant]:
    """A `set_gap_prompt` grant the user allowed in the open opening, as `request_grant` makes it."""
    service = state.assistant
    with service._lock:
        opening = service._opening
    # Match production lock order (`CoreState.lock` before `AssistantService._lock`):
    # `issued` reads `approval_world()` under `CoreState.lock`, so call it outside `service._lock`.
    grant = Grant(
        time.monotonic() + 60,
        "set_gap_prompt",
        "{}",
        "",
        {"after": after, "before": before, "text": text},
        opening=opening,
    )
    bound = issued(service, grant)
    grant_id = secrets.token_hex(4)
    with service._lock:
        service._token = AGENT_TOKEN
        service._grants[grant_id] = bound
    return grant_id, grant


def agent_put_prompt(
    w: World, grant_id: str, after: str, before: str, text: str, extra: dict[str, str] | None = None
) -> Any:
    headers = {"Authorization": f"Bearer {AGENT_TOKEN}", "X-KomaDirector-Grant": grant_id, **(extra or {})}
    return w.client.put(f"/gaps/{after}/{before}/prompt", json={"text": text, "by": None}, headers=headers)


def switch_after_authorize(w: World, folder: Path) -> None:
    """Opens `folder` right after the assistant authorized a request, before the route runs."""
    service = w.state.assistant
    real = service.authorize_request

    def racing(*args: Any, **kwargs: Any) -> AuthResult:
        result = real(*args, **kwargs)
        service.authorize_request = real  # type: ignore[method-assign]
        w.state.set_project(store.open_project(folder))
        return result

    service.authorize_request = racing  # type: ignore[method-assign]


# ------------------------------------------------------------------ identity and lifetime


def test_open_mints_a_new_opening_even_for_the_same_folder_and_save_as_keeps_it(world: World) -> None:
    first = open_(world, world.a)
    second = open_(world, world.a)
    assert first["opening"] != second["opening"]
    assert first["session"] == first["opening"] == first["jobScope"]

    untitled_view = world.client.post("/project/untitled").json()
    opening, revision = untitled_view["opening"], untitled_view["revision"]
    target = world.tmp / "saved"
    saved = world.client.post(
        "/project/save-as",
        json={"folder": untitled_view["folder"], "target": str(target)},
        headers={OPENING: opening},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["opening"] == opening
    assert saved.json()["revision"] > revision  # the revision sequence carries on across Save as
    # A request made for the opening before Save as still applies to it after.
    edit = world.client.put("/cuts/order", json={"order": ["c000"]}, headers={OPENING: opening})
    assert edit.status_code == 200, edit.text


def test_discovery_reads_name_the_opening(world: World) -> None:
    world.client.post("/project/close").raise_for_status()
    empty = world.client.get("/project")
    assert empty.status_code == 409
    assert empty.headers[OPENING] == OPENING_NONE
    assert world.client.get("/health").json()["opening"] == OPENING_NONE
    view = open_(world, world.a)
    read = world.client.get("/project")
    assert read.headers[OPENING] == view["opening"]
    assert world.client.get("/health").json()["opening"] == view["opening"]


def test_conflicting_opening_headers_are_refused(world: World) -> None:
    view = open_(world, world.a)
    both = world.client.put(
        "/cuts/order", json={"order": ["c001", "c002"]}, headers={OPENING: view["opening"], SESSION: "other"}
    )
    assert both.status_code == 400
    agree = world.client.put(
        "/cuts/order",
        json={"order": [c["id"] for c in view["project"]["cuts"]]},
        headers={OPENING: view["opening"], SESSION: view["opening"]},
    )
    assert agree.status_code == 200, agree.text


def test_a_media_url_names_its_opening_and_a_stale_one_is_refused(world: World) -> None:
    old = open_(world, world.a)
    cut = old["project"]["cuts"][0]["id"]
    assert world.client.get(f"/img/cut/{cut}?opening={old['opening']}").status_code == 200
    open_(world, world.a)
    assert world.client.get(f"/img/cut/{cut}?opening={old['opening']}").status_code == 409
    disagree = world.client.get(f"/img/cut/{cut}?opening=x", headers={OPENING: "y"})
    assert disagree.status_code == 400


def test_a_change_must_name_its_opening_once_required(world: World) -> None:
    view = open_(world, world.a)
    world.state.require_opening = True
    order = {"order": [c["id"] for c in view["project"]["cuts"]]}
    missing = world.client.put("/cuts/order", json=order)
    assert missing.status_code == 428
    assert missing.json()["error"]["type"] == "ProjectOpeningRequired"
    assert world.client.get("/project").status_code == 200  # reads stay unbound
    assert world.client.put("/cuts/order", json=order, headers={OPENING: view["opening"]}).status_code == 200


# ------------------------------------------------------------------ lifecycle (L)


def test_a_late_close_cannot_close_the_project_opened_since(world: World) -> None:
    """Close (or the shell's Don't save) made for A, delivered after B opened."""
    a = open_(world, world.a)
    b = open_(world, world.b)
    late = world.client.post("/project/close", headers={OPENING: a["opening"]})
    assert late.status_code == 409
    assert late.json()["error"]["type"] == "ProjectChangedError"
    assert world.client.get("/project").json()["opening"] == b["opening"]


def test_a_late_new_dont_save_cannot_discard_the_untitled_project_opened_since(world: World) -> None:
    """New with discardPrevious made for A must not discard the untitled project open by then."""
    a = open_(world, world.a)
    shelved = world.client.post("/project/untitled").json()
    before = sorted(p.name for p in untitled.root().iterdir())
    late = world.client.post(
        "/project/untitled", json={"discardPrevious": True}, headers={OPENING: a["opening"]}
    )
    assert late.status_code == 409
    assert Path(shelved["folder"]).is_dir()
    assert world.client.get("/project").json()["opening"] == shelved["opening"]
    # The untitled folder the refused request had prepared is gone again.
    assert sorted(p.name for p in untitled.root().iterdir()) == before


def test_an_expected_empty_state_acts_only_on_an_empty_state(world: World) -> None:
    open_(world, world.a)
    refused = world.client.post(
        "/project/open", json={"folder": str(world.b)}, headers={OPENING: OPENING_NONE}
    )
    assert refused.status_code == 409
    world.client.post("/project/close").raise_for_status()
    opened = world.client.post(
        "/project/open", json={"folder": str(world.b)}, headers={OPENING: OPENING_NONE}
    )
    assert opened.status_code == 200, opened.text


def test_a_refused_create_removes_the_project_it_prepared(world: World) -> None:
    a = open_(world, world.a)
    open_(world, world.b)
    target = world.tmp / "new"
    refused = world.client.post(
        "/project/create", json={"folder": str(target)}, headers={OPENING: a["opening"]}
    )
    assert refused.status_code == 409
    assert not target.exists()


def test_transitions_announce_the_opening_and_the_previous_one(world: World) -> None:
    a = open_(world, world.a)
    with world.client.websocket_connect(f"/events?token={TOKEN}") as ws:
        hello = ws.receive_json()
        assert hello["type"] == "hello" and hello["opening"] == a["opening"]
        b = open_(world, world.b)
        event = ws.receive_json()
        while event["type"] != "project.changed":
            event = ws.receive_json()
        assert event["opening"] == b["opening"]
        assert event["previousOpening"] == a["opening"]


# ------------------------------------------------------------------ assistant authorization (A)


def test_a_switch_between_authorize_and_scope_cannot_change_the_new_project(world: World) -> None:
    """the agent of A was authorized, then B opened before the route ran: 409, B untouched."""
    open_(world, world.a)
    after, before = gap(world)
    grant_id, _ = add_grant(world.state, after, before, "WRITTEN BY A")
    switch_after_authorize(world, world.b)

    response = agent_put_prompt(world, grant_id, after, before, "WRITTEN BY A")

    assert response.status_code == 409, response.text
    assert response.json()["error"]["type"] == "ProjectChangedError"
    assert "WRITTEN BY A" not in prompt_of(world.b)
    assert "WRITTEN BY A" not in prompt_of(world.a)


def test_a_grant_of_another_opening_is_not_honoured(world: World) -> None:
    """A grant is honoured only in the opening it was issued in, even if it outlived its switch."""
    open_(world, world.a)
    after, before = gap(world)
    grant_id, issued = add_grant(world.state, after, before, "FROM A GONE OPENING")
    grant = replace(issued, opening="an-opening-that-is-gone")
    world.state.assistant._grants[grant_id] = grant

    response = agent_put_prompt(world, grant_id, after, before, "FROM A GONE OPENING")

    assert response.status_code == 403, response.text
    assert "FROM A GONE OPENING" not in prompt_of(world.a)
    assert grant.used == set() and grant.reserved == set()


def test_an_assistant_start_for_another_opening_is_refused(world: World) -> None:
    """The agent starts only in the opening its start request was checked against."""
    open_(world, world.a)
    service = world.state.assistant
    with pytest.raises(ProjectChangedError):
        asyncio.run(service.start([sys.executable], world.a, opening="an-opening-that-is-gone"))
    assert service._token is None and service.status().state == "stopped"


def test_an_agent_read_is_bound_to_its_authorized_opening(world: World) -> None:
    open_(world, world.a)
    world.state.assistant._token = AGENT_TOKEN
    switch_after_authorize(world, world.b)
    read = world.client.get("/project", headers={"Authorization": f"Bearer {AGENT_TOKEN}"})
    assert read.status_code == 409


def test_an_agent_read_naming_another_opening_is_refused(world: World) -> None:
    """The agent's token decides its opening: a read that names another one answers 400."""
    open_(world, world.a)
    world.state.assistant._token = AGENT_TOKEN
    read = world.client.get(
        "/project", headers={"Authorization": f"Bearer {AGENT_TOKEN}", OPENING: "someone-else"}
    )
    assert read.status_code == 400, read.text


def test_an_agent_request_naming_another_opening_is_refused_and_keeps_its_step(world: World) -> None:
    open_(world, world.a)
    after, before = gap(world)
    grant_id, grant = add_grant(world.state, after, before, "hi")
    refused = agent_put_prompt(world, grant_id, after, before, "hi", {OPENING: "someone-else"})
    assert refused.status_code == 400
    assert grant.used == set() and grant.reserved == set()
    assert agent_put_prompt(world, grant_id, after, before, "hi").status_code == 200


def test_a_save_as_refusal_gives_the_grant_step_back(world: World) -> None:
    """(core): an allowed request that meets the Save as copy is refused before any change; the
    same grant works once the copy is over, and only once."""
    open_(world, world.a)
    after, before = gap(world)
    grant_id, grant = add_grant(world.state, after, before, "after the copy")
    world.state.set_saving(True)
    try:
        refused = agent_put_prompt(world, grant_id, after, before, "after the copy")
    finally:
        world.state.set_saving(False)
    assert refused.status_code == 409
    assert refused.json()["error"]["type"] == "ProjectSavingError"
    assert grant.used == set() and grant.reserved == set()

    assert agent_put_prompt(world, grant_id, after, before, "after the copy").status_code == 200
    assert grant.used == {0}
    assert agent_put_prompt(world, grant_id, after, before, "after the copy").status_code == 403


def test_a_reserved_step_cannot_be_used_by_a_second_copy(world: World) -> None:
    open_(world, world.a)
    after, before = gap(world)
    grant_id, _ = add_grant(world.state, after, before, "once")
    held = world.state.assistant.authorize_request(
        AGENT_TOKEN,
        "PUT",
        "/gaps/{after}/{before}/prompt",
        grant_id,
        {"after": after, "before": before},
        {"text": "once", "by": None},
    )
    assert held.kind is Authorization.OK and held.use is not None
    assert agent_put_prompt(world, grant_id, after, before, "once").status_code == 403
    held.use.release()
    assert agent_put_prompt(world, grant_id, after, before, "once").status_code == 200


def test_concurrent_copies_of_a_grant_commit_once(world: World) -> None:
    open_(world, world.a)
    after, before = gap(world)
    grant_id, grant = add_grant(world.state, after, before, "race")
    results: list[int] = []
    barrier = threading.Barrier(4)

    def send() -> None:
        barrier.wait()
        results.append(agent_put_prompt(world, grant_id, after, before, "race").status_code)

    threads = [threading.Thread(target=send) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == [200, 403, 403, 403]
    assert grant.used == {0} and grant.reserved == set()


def test_save_as_keeps_grants_without_rebinding(world: World) -> None:
    view = world.client.post("/project/untitled").json()
    panel = str(world.tmp / "panel.png")
    world.client.post("/cuts/import", json={"files": [panel, panel]}).raise_for_status()
    after, before = gap(world)
    grant_id, grant = add_grant(world.state, after, before, "kept")
    target = world.tmp / "saved"
    world.client.post(
        "/project/save-as", json={"folder": view["folder"], "target": str(target)}
    ).raise_for_status()
    assert grant.opening == view["opening"] == world.state.current_opening()
    assert agent_put_prompt(world, grant_id, after, before, "kept").status_code == 200
    assert "kept" in prompt_of(target)


# ------------------------------------------------------------------ assistant mode


def test_a_stale_mode_downgrade_is_refused(world: World) -> None:
    a = open_(world, world.a)
    open_(world, world.b)
    stale = world.client.put("/assistant/mode", json={"mode": "plan"}, headers={OPENING: a["opening"]})
    assert stale.status_code == 409
    assert world.state.assistant.status().mode == "manual"
    current = world.client.put(
        "/assistant/mode", json={"mode": "plan"}, headers={OPENING: world.state.current_opening()}
    )
    assert current.status_code == 204
    assert world.state.assistant.status().mode == "plan"


# ------------------------------------------------------------------ jobs and export


def pair_input(w: World, after: str, before: str) -> dict[str, str]:
    files = {c["id"]: c["src"] for c in w.client.get("/project").json()["project"]["cuts"]}
    return {"cut_a": files[after], "cut_b": files[before]}


def submit_gate(w: World, after: str, before: str) -> dict[str, Any]:
    body = {"pluginId": Gate.id, "input": pair_input(w, after, before), "gap": [after, before]}
    response = w.client.post("/jobs", json=body)
    assert response.status_code == 200, response.text
    job: dict[str, Any] = response.json()
    return job


def test_a_late_completion_does_not_attach_to_a_reopened_project(world: World) -> None:
    """a job of A finishing after A was opened again never attaches to the new opening: its
    result is discarded (), so it leaves no run in the folder either."""
    open_(world, world.a)
    after, before = gap(world)
    job = submit_gate(world, after, before)
    assert Gate.started.wait(5)
    # The completion is already past cancellation when the switch happens: keep the job alive.
    jobs = world.state.jobs
    real_cancel_all = jobs.cancel_all
    jobs.cancel_all = lambda **kwargs: []  # type: ignore[method-assign]
    try:
        reopened = open_(world, world.a)
    finally:
        jobs.cancel_all = real_cancel_all  # type: ignore[method-assign]
    assert reopened["opening"] != job["opening"]
    Gate.release.set()
    assert jobs.wait(job["id"], timeout=5).state.value == "cancelled"
    op = store.open_project(world.a)
    assert all(not g.runs for g in op.project.gaps)
    assert not (world.a / "runs" / job["id"]).exists()
    assert world.client.get(f"/runs/{job['id']}").status_code == 404


def test_queue_controls_stay_in_their_opening(world: World) -> None:
    a = open_(world, world.a)
    after, before = gap(world)
    first = world.client.post(
        "/jobs", json={"pluginId": Quick.id, "input": pair_input(world, after, before)}
    ).json()
    deadline = time.monotonic() + 5
    while world.state.jobs.get(first["id"]).state.value != "succeeded":
        assert time.monotonic() < deadline
        time.sleep(0.01)
    open_(world, world.b)
    second = world.client.post(
        "/jobs", json={"pluginId": Quick.id, "input": pair_input(world, after, before)}
    ).json()
    while world.state.jobs.get(second["id"]).state.value != "succeeded":
        assert time.monotonic() < deadline
        time.sleep(0.01)
    assert world.client.get(f"/jobs/{first['id']}").status_code == 404
    assert world.client.post(f"/jobs/{first['id']}/cancel").status_code == 404
    cleared = world.client.post("/jobs/clear").json()
    assert [j["id"] for j in cleared["jobs"]] == []
    assert {j.id for j in world.state.jobs.list()} == {first["id"]}  # A's finished job is not B's to clear
    stale = world.client.post("/jobs/pause", headers={OPENING: a["opening"]})
    assert stale.status_code == 409
    assert not world.state.jobs.paused


def test_an_export_finishing_after_a_switch_is_not_delivered(world: World, tmp_path: Path) -> None:
    """Delivery happens only in the completion operation of the opening that asked for it."""
    open_(world, world.a)
    video = tmp_path / "render.gif"
    video.write_bytes(b"GIF89a")
    destination = tmp_path / "out" / "movie.gif"
    deliver = _save_export_to(world.state, destination)
    rendered = cast(JobInfo, SimpleNamespace(outputs=[video]))
    with pytest.raises(JobError, match="not saved"):
        deliver(rendered)  # outside every slot: its opening is gone
    assert not destination.exists()
    assert not destination.parent.exists() or list(destination.parent.iterdir()) == []
    assert world.state.run("test.deliver", lambda: deliver(rendered)) == {
        timeline_ops.DATA_DESTINATION: str(destination)
    }


def test_shell_shutdown_names_its_opening(world: World) -> None:
    view = open_(world, world.a)
    assert not world.state.begin_idle_shutdown("stale-opening")
    assert world.state.shutdown_refusal == "stale"
    assert not world.state.begin_shutdown("stale-opening")
    assert world.state.shutdown_refusal == "stale" and not world.state.stopping
    assert world.state.begin_idle_shutdown(view["opening"])
    assert world.state.stopping


def test_a_switch_while_a_job_is_prepared_waits_and_then_cancels_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An Open made while a job is prepared queues behind the submission: the job is admitted for the
    opening it was prepared in, and the switch's handoff then cancels it (never runs it for B)."""
    from komadirector.runs import RunStore

    open_(world, world.a)
    after, before = gap(world)
    body = {"pluginId": Gate.id, "input": pair_input(world, after, before)}
    real = RunStore.cache_key
    pool = ThreadPoolExecutor(1)
    switching: list[Future[dict[str, Any]]] = []

    def switch_while_hashing(self: RunStore, *args: Any, **kwargs: Any) -> Any:
        switching.append(pool.submit(open_, world, world.b))
        time.sleep(0.1)
        assert not switching[0].done(), "a switch ran inside a job submission"
        return real(self, *args, **kwargs)

    monkeypatch.setattr(RunStore, "cache_key", switch_while_hashing)
    response = world.client.post("/jobs", json=body)
    assert response.status_code == 200, response.text
    switched = switching[0].result(timeout=10)
    pool.shutdown()
    Gate.release.set()
    assert switched["opening"] != response.json()["opening"]
    assert world.state.jobs.wait(response.json()["id"], timeout=5).state.value == "cancelled"


# ------------------------------------------------------------------ seeded interleavings


@dataclass
class Probe:
    """What landed where, observed at the effect, never read from the request's own scope.

    Every project save, switch, queue admission, run attachment and folder discard is noted with the
    test request that caused it (`X-Test-Request`, or the job it belongs to) and the opening open at
    that moment. The checks compare them with what the test itself sent (`Step.expected`).
    """

    state: CoreState
    commits: list[tuple[str | None, str, str]] = field(default_factory=list)
    transitions: list[tuple[str | None, str]] = field(default_factory=list)
    installed: set[str] = field(default_factory=set)
    admissions: list[tuple[str | None, str, str | None, str]] = field(default_factory=list)
    """(request, job id, job opening, open opening) for every job the queue accepted."""
    attaches: list[tuple[str, str, str]] = field(default_factory=list)
    """(job id, opening it attached to, open opening) for every run attached to a gap."""
    discards: list[tuple[str | None, Path, Path | None]] = field(default_factory=list)
    """(request, folder discarded, folder open at that moment: the project being left)."""
    lock: threading.Lock = field(default_factory=threading.Lock)


@pytest.fixture
def probe(world: World, monkeypatch: pytest.MonkeyPatch) -> Probe:
    from komadirector.jobs import JobQueue
    from komadirector.project import gaps as gap_ops

    p = Probe(world.state)
    real_save, real_replace = store.OpenProject.save, store.OpenProject.replace
    real_handoff, real_relocate = world.state.handoff, world.state.relocate_project
    real_submit, real_attach, real_detach = JobQueue.submit, gap_ops.attach_run_record, untitled.detach

    # The core's lock is taken before the probe's, never inside it (a save may run under the core's lock).
    def note(op: store.OpenProject) -> None:
        current = p.state.current_opening()
        with p.lock:
            p.commits.append((request_id.get(), op.opening, current))

    def save(self: store.OpenProject) -> None:
        note(self)
        real_save(self)

    def replace(self: store.OpenProject, project: Any) -> None:
        note(self)
        real_replace(self, project)

    def handoff(
        op: store.OpenProject | None,
        announce: Callable[[], None] | None = None,
        *,
        discarded: Path | None = None,
    ) -> None:
        current = p.state.current_opening()
        with p.lock:
            p.transitions.append((request_id.get(), current))
        real_handoff(op, announce, discarded=discarded)
        if op is not None:
            with p.lock:
                p.installed.add(op.opening)

    def submit(self: JobQueue, *args: Any, **kwargs: Any) -> JobInfo:
        current = p.state.current_opening()
        info = real_submit(self, *args, **kwargs)
        with p.lock:
            p.admissions.append((request_id.get(), info.id, info.scope, current))
        return info

    def attach(op: store.OpenProject, after: str, before: str, rec: Any) -> Any:
        current = p.state.current_opening()
        with p.lock:
            p.attaches.append((rec.id, op.opening, current))
        return real_attach(op, after, before, rec)

    def detach(folder: Path, identity: Any = None, *, wait: float | None = None) -> Any:
        live = p.state.open_project_or_none()
        with p.lock:
            p.discards.append((request_id.get(), folder.resolve(), live.folder.resolve() if live else None))
        return real_detach(folder, identity, wait=wait)

    monkeypatch.setattr(store.OpenProject, "save", save)
    monkeypatch.setattr(store.OpenProject, "replace", replace)
    monkeypatch.setattr(world.state, "handoff", handoff)
    monkeypatch.setattr(world.state, "relocate_project", real_relocate)
    monkeypatch.setattr(JobQueue, "submit", submit)
    monkeypatch.setattr(gap_ops, "attach_run_record", attach)
    monkeypatch.setattr(untitled, "detach", detach)
    return p


@dataclass
class Step:
    request: str
    worker: int
    action: str
    expected: str | None
    """The opening the test sent (or the agent token's): the expectation, kept by the test itself."""
    status: int = 0
    error: str = ""
    grant: Grant | None = None


REFUSALS = {"ProjectChangedError", "ProjectSavingError", "ProjectOpeningRequired", "ConflictingOpeningError"}


def run_interleaving(w: World, p: Probe, seed: int, workers: int = 4, steps: int = 30) -> list[Step]:
    trace: list[Step] = []
    trace_lock = threading.Lock()
    known: list[str] = [w.state.current_opening()]
    saved = [0]
    failures: list[BaseException] = []

    def act(rng: random.Random, worker: int, n: int) -> None:
        current = w.client.get("/health").json()["opening"]
        with trace_lock:
            if current not in known:
                known.append(current)
            pool = list(known)
        expected = rng.choice([current, current, rng.choice(pool), OPENING_NONE, None])
        action = rng.choice(
            ["prompt", "prompt", "order", "open_a", "open_a", "open_b", "untitled", "close", "save_as",
             "clear", "pause", "mode", "agent", "agent", "job", "job", "job"]
        )  # fmt: skip
        step = Step(f"{seed}-{worker}-{n}", worker, action, expected)
        headers = {"X-Test-Request": step.request}
        if expected is not None:
            headers[OPENING] = expected
        c = w.client
        if action in ("prompt", "agent"):
            after, before = "c001", "c002"
            text = f"{step.request}"
            if action == "agent":
                grant_id, step.grant = add_grant(w.state, after, before, text)
                step.expected = step.grant.opening or OPENING_NONE  # the token's, as the user approved
                headers.pop(OPENING, None)  # the agent's opening comes from its token
                agent = {"Authorization": f"Bearer {AGENT_TOKEN}", "X-KomaDirector-Grant": grant_id}
                r = c.put(
                    f"/gaps/{after}/{before}/prompt",
                    json={"text": text, "by": None},
                    headers={**headers, **agent},
                )
            else:
                r = c.put(f"/gaps/{after}/{before}/prompt", json={"text": text, "by": None}, headers=headers)
        elif action == "order":
            r = c.put("/cuts/order", json={"order": ["c002", "c001"]}, headers=headers)
        elif action == "job":
            body = {
                "pluginId": Instant.id,
                "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png"},
                "gap": ["c001", "c002"],
                "useCache": False,
            }
            r = c.post("/jobs", json=body, headers=headers)
        elif action in ("open_a", "open_b"):
            r = c.post(
                "/project/open", json={"folder": str(w.a if action == "open_a" else w.b)}, headers=headers
            )
        elif action == "untitled":
            r = c.post("/project/untitled", json={"discardPrevious": rng.random() < 0.5}, headers=headers)
        elif action == "close":
            r = c.post("/project/close", headers=headers)
        elif action == "save_as":
            view = c.get("/project")
            folder = view.json().get("folder", "") if view.status_code == 200 else ""
            with trace_lock:
                saved[0] += 1
                target = w.tmp / f"saved-{seed}-{saved[0]}"
            r = c.post("/project/save-as", json={"folder": folder, "target": str(target)}, headers=headers)
        elif action == "clear":
            r = c.post("/jobs/clear", headers=headers)
        elif action == "pause":
            r = c.post("/jobs/pause", headers=headers)
            c.post("/jobs/resume")
        else:
            r = c.put("/assistant/mode", json={"mode": rng.choice(["manual", "plan"])}, headers=headers)
        step.status = r.status_code
        if r.status_code >= 400:
            step.error = r.json().get("error", {}).get("type", "")
        with trace_lock:
            trace.append(step)

    def worker_run(worker: int) -> None:
        rng = random.Random(seed * 1000 + worker)
        try:
            for n in range(steps):
                act(rng, worker, n)
        except BaseException as e:  # a worker's failure fails the test, never a silently shorter trace
            with trace_lock:
                failures.append(e)

    threads = [threading.Thread(target=worker_run, args=(i,)) for i in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(120)
    assert not [t for t in threads if t.is_alive()], "a worker did not finish"
    assert not failures, f"a worker failed: {failures[0]!r}"
    assert len(trace) == workers * steps
    # Every job has finished, its completion hook included, before the effects are checked.
    for info in w.state.jobs.list():
        w.state.jobs.wait(info.id, timeout=30)
    return trace


def check_invariants(p: Probe, trace: list[Step]) -> list[str]:
    problems: list[str] = []
    by_request = {s.request: s for s in trace}

    def expected_of(req: str | None) -> str | None:
        step = by_request.get(req or "")
        return step.expected if step is not None else None

    seen: dict[str, set[str]] = {}
    for req, target, live in p.commits:
        if req is None:
            continue
        seen.setdefault(req, set()).add(target)
        # A save to a project that was installed must be to the live one, and the one named.
        if target in p.installed and target != live:
            problems.append(f"{req}: saved opening {target} while {live} was open")
        expected = expected_of(req)
        if target in p.installed and expected is not None and expected != target:
            problems.append(f"{req}: named {expected} but saved {target}")
    for req, previous in p.transitions:
        expected = expected_of(req)
        if req is not None and expected is not None and expected != previous:
            problems.append(f"{req}: named {expected} but switched away from {previous}")
    job_opening: dict[str, str | None] = {}
    for req, job_id, scope, live in p.admissions:
        job_opening[job_id] = scope
        if req is None:
            continue
        seen.setdefault(req, set()).add(scope or OPENING_NONE)
        if (scope or OPENING_NONE) != live:
            problems.append(f"{req}: job {job_id} admitted for {scope} while {live} was open")
        expected = expected_of(req)
        if expected is not None and (scope or OPENING_NONE) != expected:
            problems.append(f"{req}: named {expected} but its job was admitted for {scope}")
    for req, openings in seen.items():
        if len(openings) > 1:  # one request acts in one opening, also when it names none
            problems.append(f"{req}: acted in {len(openings)} openings")
    for job_id, target, live in p.attaches:
        if target != live or job_opening.get(job_id) != target:
            problems.append(f"job {job_id} of {job_opening.get(job_id)} attached to {target} ({live} open)")
    # A discard detaches the project being left in its own slot, before the handoff: the folder it
    # takes must never be the one open once the run settles.
    final = p.state.open_project_or_none()
    for req, gone, _left in p.discards:
        if final is not None and gone == final.folder.resolve():
            problems.append(f"{req}: discarded the folder of the open project")
        if gone.exists():
            problems.append(f"{req}: discarded {gone.name}, which exists again after the run")
    touched = {req for req, target, _ in p.commits if req is not None and target in p.installed}
    touched |= {req for req, _ in p.transitions if req} | {req for req, *_ in p.admissions if req}
    for step in trace:
        refused = step.error in REFUSALS or (step.status == 409 and step.error == "NoProjectOpenError")
        if refused and step.request in touched:
            problems.append(f"{step.request} ({step.action}) was refused ({step.error}) but changed state")
        if step.grant is not None:
            if step.status == 200 and step.grant.used != {0}:
                problems.append(f"{step.request}: committed without spending its step")
            if refused and step.grant.used:
                problems.append(f"{step.request}: refused before committing but its step was spent")
            if step.grant.reserved:
                problems.append(f"{step.request}: its step is still reserved after the answer")
    assert by_request  # the run did something
    return problems


@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5, 6])
def test_seeded_interleavings_never_change_another_opening(world: World, probe: Probe, seed: int) -> None:
    open_(world, world.a)
    trace = run_interleaving(world, probe, seed)
    problems = check_invariants(probe, trace)
    lines = [f"{s.request} {s.action} expected={s.expected} -> {s.status} {s.error}" for s in trace]
    assert not problems, f"seed {seed}:\n" + "\n".join(problems) + "\ntrace:\n" + "\n".join(lines)
    # Commits and refusals of stale requests were both exercised. Whether a job lands depends on the
    # threads' timing (switches queued ahead of it refuse it); the deterministic scheduler in
    # test_operation_queue.py covers admitted and discarded jobs for every seed.
    assert any(s.status == 200 for s in trace)
    assert any(s.error == "ProjectChangedError" for s in trace)
    assert any(s.action == "job" for s in trace)


def test_reverting_the_opening_check_is_caught(
    world: World, probe: Probe, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The invariant checker finds the bug it is for: without the comparison, a stale request lands."""

    def unchecked(self: CoreState, queue: Any, kind: Any, *, allow_saving: bool = False) -> None:
        return None

    monkeypatch.setattr(CoreState, "_admission_check", unchecked)
    a = open_(world, world.a)
    open_(world, world.b)
    late = world.client.put(
        "/cuts/order",
        json={"order": ["c002", "c001"]},
        headers={OPENING: a["opening"], "X-Test-Request": "late"},
    )
    assert late.status_code == 200
    assert check_invariants(probe, [Step("late", 0, "order", a["opening"], 200)])


# ------------------------------------------------------------------ lifecycle


def test_a_discarded_untitled_folder_cannot_be_reopened_before_its_discard(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Close retires and deletes the untitled folder in one transition: an Open of that folder made
    while Close finishes its post-commit steps waits too, and then finds no project, instead of
    opening a folder that Close deletes right after."""
    view = world.client.post("/project/untitled").json()
    folder = Path(view["folder"])
    waiting, go = threading.Event(), threading.Event()
    real_wait = untitled.remove_detached

    def slow_wait(quarantine: Any) -> None:
        waiting.set()
        go.wait(10)
        real_wait(quarantine)

    monkeypatch.setattr(untitled, "remove_detached", slow_wait)
    results: dict[str, int] = {}

    def close() -> None:
        results["close"] = world.client.post("/project/close").status_code

    def reopen() -> None:
        results["open"] = world.client.post("/project/open", json={"folder": str(folder)}).status_code

    closer = threading.Thread(target=close)
    closer.start()
    assert waiting.wait(5)
    monkeypatch.setattr(untitled, "remove_detached", real_wait)
    opener = threading.Thread(target=reopen)
    opener.start()
    time.sleep(0.2)  # the Open is waiting for the Close's transition to end
    go.set()
    closer.join(10)
    opener.join(10)
    assert results["close"] == 204
    assert results["open"] == 404  # the folder was gone by the time Open read it
    assert world.state.open_project_or_none() is None
    assert not folder.exists()


def test_create_stages_privately_and_leaves_a_refused_destination_as_it_was(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Create makes the project next to its destination and moves it in only at install: an Open of the
    destination meanwhile finds nothing, and a file that arrived there meanwhile is kept, never
    deleted by the refused Create."""
    open_(world, world.a)
    target = world.tmp / "empty"
    target.mkdir()
    seen: dict[str, int] = {}
    real_add = cuts.add_blank_cut

    def add_while_watched(op: store.OpenProject) -> Any:
        seen["open"] = world.client.post("/project/open", json={"folder": str(target)}).status_code
        (target / "notes.txt").write_text("the user's", encoding="utf-8")
        return real_add(op)

    monkeypatch.setattr(cuts, "add_blank_cut", add_while_watched)
    refused = world.client.post("/project/create", json={"folder": str(target)})
    assert seen["open"] == 404  # nothing to open in the destination while it was being made
    assert refused.status_code == 400, refused.text
    assert [p.name for p in target.iterdir()] == ["notes.txt"]
    assert not [p for p in world.tmp.iterdir() if ".komadirector-creating-" in p.name]
    monkeypatch.setattr(cuts, "add_blank_cut", real_add)
    (target / "notes.txt").unlink()
    created = world.client.post("/project/create", json={"folder": str(target)})
    assert created.status_code == 200, created.text
    assert created.headers[OPENING] == created.json()["opening"]
    assert (target / store.PROJECT_FILE).is_file()


def test_save_as_clears_its_journal_before_it_ends_its_reservation(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    view = world.client.post("/project/untitled").json()
    saving_when_cleared: list[bool] = []
    real_clear = untitled.clear_save_as_journal

    def clear() -> None:
        saving_when_cleared.append(world.state.is_saving)
        real_clear()

    monkeypatch.setattr(untitled, "clear_save_as_journal", clear)
    saved = world.client.post(
        "/project/save-as", json={"folder": view["folder"], "target": str(world.tmp / "kept")}
    )
    assert saved.status_code == 200, saved.text
    assert saving_when_cleared == [True]
    assert not world.state.is_saving
    assert saved.headers[OPENING] == view["opening"]


def test_transition_events_go_out_in_commit_order(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A transition announces itself before the next one installs."""
    a = open_(world, world.a)
    waiting, go = threading.Event(), threading.Event()
    real_wait = untitled.remove_detached

    def slow_once(quarantine: Any) -> None:
        monkeypatch.setattr(untitled, "remove_detached", real_wait)
        waiting.set()
        go.wait(10)
        real_wait(quarantine)

    monkeypatch.setattr(untitled, "remove_detached", slow_once)
    with world.client.websocket_connect(f"/events?token={TOKEN}") as ws:
        assert ws.receive_json()["type"] == "hello"
        first = threading.Thread(target=lambda: open_(world, world.b))
        first.start()
        assert waiting.wait(5)
        second = threading.Thread(target=lambda: open_(world, world.a))
        second.start()
        time.sleep(0.2)
        go.set()
        first.join(10)
        second.join(10)
        changed: list[dict[str, Any]] = []
        while len(changed) < 2:
            event = ws.receive_json()
            if event["type"] == "project.changed":
                changed.append(event)
    assert changed[0]["previousOpening"] == a["opening"]
    assert changed[1]["previousOpening"] == changed[0]["opening"]


def test_repeated_opening_headers_must_agree(world: World) -> None:
    view = open_(world, world.a)
    order = {"order": [c["id"] for c in view["project"]["cuts"]]}
    twice = world.client.put("/cuts/order", json=order, headers=[(OPENING, view["opening"]), (OPENING, "x")])
    assert twice.status_code == 400
    assert twice.json()["error"]["type"] == "ConflictingOpeningError"


def test_project_views_delete_is_checked_like_its_put(world: World) -> None:
    a = open_(world, world.a)
    world.client.put("/settings/values/ui.projectViews", json={"x": 1}).raise_for_status()
    open_(world, world.b)
    stale = world.client.delete("/settings/values/ui.projectViews", headers={OPENING: a["opening"]})
    assert stale.status_code == 409
    assert world.client.get("/settings").json()["values"].get("ui.projectViews") == {"x": 1}


# ------------------------------------------------------------------ reads


def test_reads_are_checked_and_name_the_opening_they_were_served_for(world: World) -> None:
    a = open_(world, world.a)
    for path in ("/runs", "/plugins", "/jobs", "/settings", "/assistant", "/health"):
        fresh = world.client.get(path, headers={OPENING: a["opening"]})
        assert fresh.status_code == 200, (path, fresh.text)
        assert fresh.headers[OPENING] == a["opening"], path
    headerless = world.client.get("/runs")
    assert headerless.headers[OPENING] == a["opening"]
    b = open_(world, world.b)
    for path in ("/runs", "/plugins", "/settings", "/assistant", "/health"):
        stale = world.client.get(path, headers={OPENING: a["opening"]})
        assert stale.status_code == 409, path
    closed = world.client.post("/project/close", headers={OPENING: b["opening"]})
    assert closed.headers[OPENING] == OPENING_NONE


def test_an_image_answer_is_the_bytes_its_check_saw(world: World) -> None:
    """The media routes open the file under the read check: a reopen of the folder and a replaced file
    after the check do not change what this answer sends."""
    view = open_(world, world.a)
    rel = view["project"]["cuts"][0]["src"]
    path = world.a / rel
    original = path.read_bytes()
    other = world.tmp / "other.png"
    Image.new("RGB", (40, 20), "yellow").save(other)

    def reopen_and_replace() -> None:
        world.state.set_project(store.open_project(world.a))
        # Refused on Windows while the answer holds the file open; replaced elsewhere.
        with contextlib.suppress(PermissionError):
            os.replace(other, path)

    on_response_start.append(reopen_and_replace)
    try:
        served = world.client.get(f"/img/file/{rel}?opening={view['opening']}")
    finally:
        on_response_start.clear()
    assert served.status_code == 200, served.text
    assert served.content == original


def test_a_resize_finishing_after_a_reopen_is_not_cached(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from komadirector import images

    open_(world, world.a)
    Image.new("RGB", (300, 100), "red").save(world.a / "cuts" / "big.png")
    real_resize = images._resize_to_bytes

    def resize_during_reopen(src: Any, width: int, suffix: str) -> bytes:
        open_(world, world.a)  # the service that decodes is retired meanwhile
        return real_resize(src, width, suffix)

    monkeypatch.setattr(images, "_resize_to_bytes", resize_during_reopen)
    served = world.client.get("/img/file/cuts/big.png?w=100")
    assert served.status_code == 200
    assert Image.open(io.BytesIO(served.content)).width == 128
    assert not list((world.a / images.CACHE_FOLDER).glob("*_128_*"))
    monkeypatch.setattr(images, "_resize_to_bytes", real_resize)
    again = world.client.get("/img/file/cuts/big.png?w=100")
    assert again.content == served.content
    world.state.queue.wait_idle(5)  # the cache write is a message to the owner
    assert list((world.a / images.CACHE_FOLDER).glob("*_128_*"))  # cached by the live service


def test_a_clip_answers_a_byte_range(world: World) -> None:
    open_(world, world.a)
    clip = world.a / "runs" / "j1" / "clip.gif"
    clip.parent.mkdir(parents=True)
    clip.write_bytes(b"GIF89a" + bytes(range(100)))
    whole = world.client.get("/clip/file/runs/j1/clip.gif")
    assert whole.status_code == 200 and whole.content == clip.read_bytes()
    part = world.client.get("/clip/file/runs/j1/clip.gif", headers={"Range": "bytes=2-9"})
    assert part.status_code == 206
    assert part.content == clip.read_bytes()[2:10]
    assert part.headers["Content-Range"] == f"bytes 2-9/{clip.stat().st_size}"
    past = world.client.get("/clip/file/runs/j1/clip.gif", headers={"Range": "bytes=999-"})
    assert past.status_code == 416


# ------------------------------------------------------------------ jobs


def test_a_plugin_reloaded_while_a_job_is_prepared_runs_after_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The job runs the implementation its settings, cache key and record were made for: a reload of
    the plugin queues behind the submission."""
    from komadirector.runs import RunStore

    open_(world, world.a)
    after, before = gap(world)
    body = {"pluginId": Quick.id, "input": pair_input(world, after, before)}
    real = RunStore.cache_key
    pinned = world.state.plugins.get(Quick.id)
    pool = ThreadPoolExecutor(1)
    reloading: list[Future[Any]] = []

    def reload_while_hashing(self: RunStore, *args: Any, **kwargs: Any) -> Any:
        reloading.append(pool.submit(world.state.register_project_plugin, Quick(), origin="test"))
        time.sleep(0.1)
        assert not reloading[0].done(), "a plugin reload ran inside a job submission"
        return real(self, *args, **kwargs)

    monkeypatch.setattr(RunStore, "cache_key", reload_while_hashing)
    accepted = world.client.post("/jobs", json=body)
    assert accepted.status_code == 200, accepted.text
    reloading[0].result(timeout=10)
    pool.shutdown()
    assert world.state.jobs._entry(accepted.json()["id"]).plugin is pinned
    assert world.state.plugins.get(Quick.id) is not pinned


def test_retry_and_finalize_of_another_openings_job_are_not_found(world: World) -> None:
    open_(world, world.a)
    after, before = gap(world)
    job = world.client.post(
        "/jobs", json={"pluginId": Quick.id, "input": pair_input(world, after, before)}
    ).json()
    world.state.jobs.wait(job["id"], timeout=5)
    open_(world, world.b)
    for path in (f"/jobs/{job['id']}/retry", f"/jobs/{job['id']}/finalize"):
        response = world.client.post(path, json={"settings": {}})
        assert response.status_code == 404, (path, response.text)


def test_saving_results_again_runs_in_the_owners_slot(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Save again runs its hook in one operation: no switch or Save as can come between."""
    open_(world, world.a)
    after, before = gap(world)
    job = world.client.post(
        "/jobs", json={"pluginId": Quick.id, "input": pair_input(world, after, before)}
    ).json()
    jobs = world.state.jobs
    jobs.wait(job["id"], timeout=5)
    held: list[bool] = []

    def save_again(job_id: str) -> JobInfo:
        held.append(world.state.in_slot())
        return jobs.get(job_id)

    monkeypatch.setattr(jobs, "save_again", save_again)
    world.client.post(f"/jobs/{job['id']}/save").raise_for_status()
    assert held == [True]


def test_a_late_completion_does_not_make_a_discarded_untitled_folder_again(world: World) -> None:
    """A job of an untitled project that finishes after the project was closed (and discarded) writes
    no run record there, so the folder is not made again."""
    view = world.client.post("/project/untitled").json()
    folder = Path(view["folder"])
    blank = view["project"]["cuts"][0]
    (folder / "cuts" / "x.png").parent.mkdir(exist_ok=True)
    Image.new("RGB", (8, 8)).save(folder / "cuts" / "x.png")
    body = {"pluginId": Gate.id, "input": {"cut_a": "cuts/x.png", "cut_b": "cuts/x.png"}}
    job = world.client.post("/jobs", json=body)
    assert job.status_code == 200, job.text
    assert Gate.started.wait(5)
    jobs = world.state.jobs
    real_cancel_all = jobs.cancel_all
    jobs.cancel_all = lambda **kwargs: []  # type: ignore[method-assign]
    # Confirmed like Don't save: x.png is a user file, which an unconfirmed Close keeps.
    confirmed = {"X-Project-Revision": str(world.client.get("/project").json()["revision"])}
    try:
        world.client.post("/project/close", headers=confirmed).raise_for_status()
    finally:
        jobs.cancel_all = real_cancel_all  # type: ignore[method-assign]
    assert not folder.exists()
    Gate.release.set()
    jobs.wait(job.json()["id"], timeout=5)
    assert not folder.exists(), blank


def test_a_render_finishing_after_a_reopen_is_discarded(world: World, tmp_path: Path) -> None:
    """An export whose opening closed before its completion ran is discarded:
    nothing is delivered, no run record is written, and its private output is removed."""
    view = open_(world, world.a)
    world.client.post("/timeline/build", json={"folder": str(world.a)}).raise_for_status()
    destination = tmp_path / "out" / "movie.gif"
    jobs = world.state.jobs
    real_submit = jobs.submit
    started, go = threading.Event(), threading.Event()
    private: list[Path] = []

    def held(*args: Any, **kwargs: Any) -> JobInfo:
        publisher = kwargs["publisher"]

        def late(complete: Any) -> Any:
            started.set()
            go.wait(10)
            return publisher(complete)

        info = real_submit(*args, **{**kwargs, "publisher": late})
        private.append(info.output_dir)
        return info

    jobs.submit = held  # type: ignore[method-assign]
    body = {"folder": str(world.a), "pluginId": FakeGifRender.id, "destination": str(destination)}
    job = world.client.post("/timeline/export", json=body, headers={OPENING: view["opening"]}).json()
    jobs.submit = real_submit  # type: ignore[method-assign]
    assert started.wait(10)
    open_(world, world.a)  # reopened before the completion ran
    go.set()
    info = jobs.wait(job["id"], timeout=10)
    assert info.state.value == "cancelled"
    assert not destination.exists()
    assert not private[0].exists()
    assert not (world.a / "runs" / job["id"]).exists()
    assert world.client.get(f"/runs/{job['id']}").status_code == 404


def test_two_new_untitled_projects_at_the_same_moment_get_their_own_folders(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """New claims its folder before it writes into it: a second New at the same moment (same time
    stamp) gets another folder, so a refused one never discards the folder the other opened (found
    by the seeded test's discard probe)."""
    from datetime import UTC, datetime

    fixed = datetime(2026, 12, 19, tzinfo=UTC)
    monkeypatch.setattr(untitled, "datetime", SimpleNamespace(now=lambda tz=None: fixed))
    real_create = store.create
    inner: list[store.OpenProject] = []
    started = [False]

    def create_meanwhile(folder: Path, *args: Any, **kwargs: Any) -> store.OpenProject:
        if not started[0]:  # another New picks its name before this one writes
            started[0] = True
            inner.append(untitled.create())
        return real_create(folder, *args, **kwargs)

    monkeypatch.setattr(store, "create", create_meanwhile)
    outer = untitled.create()
    assert outer.folder != inner[0].folder
    assert (outer.folder / store.PROJECT_FILE).is_file() and (inner[0].folder / store.PROJECT_FILE).is_file()


class _OrderedLock:
    """The core lock, recording every time a thread takes it while it holds the diagnostic lock."""

    def __init__(self, inner: Any, inverted: list[str]) -> None:
        self.inner = inner
        self.inverted = inverted

    def _note(self) -> None:
        if logs._mode_lock._is_owned() and not self.inner._is_owned():  # type: ignore[attr-defined]
            self.inverted.append(threading.current_thread().name)

    def acquire(self, *args: Any, **kwargs: Any) -> bool:
        self._note()
        return bool(self.inner.acquire(*args, **kwargs))

    def release(self) -> None:
        self.inner.release()

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *exc: object) -> None:
        self.release()

    def _is_owned(self) -> bool:
        return bool(self.inner._is_owned())


def test_the_settings_routes_never_take_the_core_lock_inside_the_diagnostic_lock(tmp_path: Path) -> None:
    """`GET /settings` holds the core lock (its opening check) and then takes the diagnostic lock, so
    nothing may take them the other way round: a `logging.diagnostic` change that reached the core
    lock inside the diagnostic lock deadlocked with it, and the whole core stopped answering
    (local app CI)."""
    from komadirector import settings as st

    state = CoreState(settings=st.SettingsStore(tmp_path / "cfg"))
    inverted: list[str] = []
    state.lock = cast(Any, _OrderedLock(state.lock, inverted))
    key = f"/settings/values/{logs.DIAGNOSTIC_SETTING}"
    with TestClient(
        create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state), headers=AUTH
    ) as c:
        assert c.put(key, json=True).status_code == 200
        assert c.get("/settings").status_code == 200
        assert c.put(key, json=False).status_code == 200
        assert c.delete(key).status_code == 200
        assert c.post("/settings/recent/forget", json={"folder": str(tmp_path / "x")}).status_code == 200
    assert inverted == []
