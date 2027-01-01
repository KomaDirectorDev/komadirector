"""The assistant on the per-opening operation queue.

Covers assistant thread binding, permission mode resets, grant ledger settlement, approval
decisions during Save as, stale opening refusals, and retired-thread callback isolation.
`test_queue_mutations.py` reverts each fix alone and requires these tests to fail.

Threads are made live by hand (`live_thread`), and a start runs with `StandInAgent`: no agent
process runs. Only generic fake plugins
(`AGENTS.md` Principle 1).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import sys
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import anyio
import pytest
from acp.schema import PermissionOption, ToolCallUpdate
from approval_world import issued
from fastapi import FastAPI
from fastapi.testclient import TestClient
from komadirector_fake.render import FakeGifRender
from PIL import Image
from test_project_opening import (
    AGENT_TOKEN,
    AUTH,
    OPENING,
    TOKEN,
    Gate,
    Instant,
    Quick,
    World,
    add_grant,
    agent_put_prompt,
    gap,
    open_,
    project,
    prompt_of,
)

from komadirector import plugins as pl
from komadirector.api import ApiConfig, create_app
from komadirector.api.assistant_routes import create_router
from komadirector.api.opqueue import current_slot
from komadirector.api.state import CoreState
from komadirector.assistant import AssistantError
from komadirector.assistant import service as service_module
from komadirector.assistant.grants import (
    drafted_prompt,
    generate_job,
    import_body,
    prompt_job,
)
from komadirector.assistant.history import ThreadRecord, new_id, now
from komadirector.assistant.service import (
    AssistantEntry,
    AssistantService,
    AssistantThread,
    AuthResult,
    Grant,
    GrantUse,
    StartPlan,
)
from komadirector.project import cuts
from komadirector.project.errors import ProjectChangedError

EXIT_LIMIT = 20.0
"""Seconds the app may take to stop after a test. Its own steps are bounded: a session gets 5 s, twice."""


@contextlib.contextmanager
def app_client(app: FastAPI, failed: Callable[[], bool], limit: float = EXIT_LIMIT) -> Iterator[TestClient]:
    """A test client whose end is bounded: leaving `TestClient` waits for every task of the app for good.

    After a test that failed, what it left on the app's loop is cancelled at once, so the failure is
    reported. After a test that passed nothing is cancelled: the app has `limit` seconds to stop, and what
    still runs then fails the test by its name.
    """
    left: list[str] = []

    async def begin() -> tuple[asyncio.AbstractEventLoop, set[asyncio.Task[Any]]]:
        return asyncio.get_running_loop(), asyncio.all_tasks() - {cast(Any, asyncio.current_task())}

    timer: threading.Timer | None = None
    try:
        with TestClient(app, headers=AUTH) as client:
            assert client.portal is not None
            loop, own = client.portal.call(begin)

            def cancel_left() -> None:
                for task in asyncio.all_tasks(loop) - own:
                    task.cancel()

            def note_and_cancel() -> None:
                for task in asyncio.all_tasks(loop):  # `own` too: it holds what the app began at its start
                    left.append(getattr(task.get_coro(), "__qualname__", "?") + f" ({task.get_name()})")
                    task.cancel()

            def give_up() -> None:
                with contextlib.suppress(RuntimeError):  # the loop closed in this moment
                    loop.call_soon_threadsafe(note_and_cancel)

            try:
                yield client
            finally:
                if failed():
                    loop.call_soon_threadsafe(cancel_left)
                timer = threading.Timer(limit, give_up)
                timer.start()
    finally:
        if timer is not None:
            timer.cancel()
        if left and not failed():
            pytest.fail(f"still running {limit:g} s after the test: {', '.join(sorted(left))}")


@contextlib.contextmanager
def make_world(tmp_path: Path, failed: Callable[[], bool], limit: float = EXIT_LIMIT) -> Iterator[World]:
    """The app with two small projects; `failed` and `limit` are those of `app_client`."""
    Gate.started.clear()
    Gate.release.clear()
    registry = pl.PluginRegistry()
    registry.load_builtin([Gate, Quick, Instant, Drafter, FakeGifRender])
    state = CoreState(plugins=registry)
    app = create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state)
    source = tmp_path / "panel.png"
    Image.new("RGB", (40, 20), "red").save(source)
    a, b = project(tmp_path / "A", source), project(tmp_path / "B", source)
    with app_client(app, failed, limit) as client:
        yield World(state, client, a, b, tmp_path)
    Gate.release.set()


@pytest.fixture
def world(tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[World]:
    before = request.session.testsfailed
    with make_world(tmp_path, lambda: request.session.testsfailed > before) as made:
        yield made


def live_thread(service: AssistantService, state: Any = "ready", token: str = AGENT_TOKEN) -> AssistantThread:
    """Make a new live thread current, as `commit_start` does, without an agent process."""
    with service._lock:
        service._thread_instance += 1
        thread = AssistantThread(
            service._opening, service._thread_instance, token=token, prompts=asyncio.Queue()
        )
        service._thread = thread
        service._token = token
        service._state = state
        service._thread_id = f"thread-{thread.instance}"
    return thread


def pending_approval(service: AssistantService, thread: AssistantThread) -> tuple[str, asyncio.Future[Any]]:
    """A pending app approval of `thread`, as `_ask` leaves it while the user has not answered."""
    loop = asyncio.new_event_loop()
    future: asyncio.Future[Any] = loop.create_future()
    entry = service._new(
        "approval", thread, title="set_gap_prompt", detail="{}", status="pending", source="app"
    )
    thread.pending[entry.id] = future
    return entry.id, future


def agent_headers(grant_id: str | None = None, token: str = AGENT_TOKEN) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if grant_id is not None:
        headers["X-KomaDirector-Grant"] = grant_id
    return headers


def wait_stopped(world: World, thread: AssistantThread, timeout: float = 10) -> None:
    """Wait until the thread's one cleanup owner retired it, ended its session and published."""
    service = world.state.assistant
    deadline = time.monotonic() + timeout
    while True:
        cleanup = service.cleanup_of(thread.opening or "none", thread.instance)
        if cleanup is None and thread.retired:
            return
        assert time.monotonic() < deadline, "the stopped thread's cleanup did not finish"
        time.sleep(0.01)


def stop(world: World, thread: AssistantThread, **kwargs: Any) -> None:
    """Send Stop (always 202) and wait for the thread's cleanup to finish."""
    r = world.client.post("/assistant/stop", **kwargs)
    assert r.status_code == 202, r.text
    wait_stopped(world, thread)


def record_events(state: CoreState) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    state.events.publish = events.append  # type: ignore[method-assign,assignment]
    state.assistant._publish_event = events.append
    return events


# ================================================================== Stop revokes first


def test_stop_revokes_the_threads_authority_before_its_session_ends(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stop's cleanup owner retires the thread before its ACP shutdown: its token, grants and pending
    approvals are gone before the session ends, so nothing it was allowed commits meanwhile."""
    open_(world, world.a)
    service = world.state.assistant
    thread = live_thread(service)
    after, before = gap(world)
    grant_id, grant = add_grant(world.state, after, before, "too late")
    _, future = pending_approval(service, thread)
    seen: dict[str, Any] = {}
    calls: list[AssistantThread | None] = []

    async def shutdown(target: AssistantThread | None) -> None:
        calls.append(target)
        seen.update(
            target=target,
            token=service._token,
            grants=dict(service._grants),
            retired=thread.retired,
            answered=future.done() and future.result() is None,
            in_slot=current_slot() is not None,
        )

    monkeypatch.setattr(service, "shutdown", shutdown)
    stop(world, thread)
    assert calls == [thread]  # once, after the retirement
    assert seen == {
        "target": thread,
        "token": None,
        "grants": {},
        "retired": True,
        "answered": True,
        "in_slot": False,  # the ACP shutdown runs outside the slot
    }
    assert service.status(entries=False).state == "stopped"
    assert agent_put_prompt(world, grant_id, after, before, "too late").status_code == 401
    assert prompt_of(world.a) == "" and not grant.used


# ================================================================== controls bind a thread


def test_a_switch_retires_the_old_thread_for_every_control(world: World) -> None:
    """At the switch commit the old opening's thread is retired and the new opening shows an empty,
    stopped view in Manual: a control of the new opening never selects the old thread, and Auto
    resets to Manual on a switch."""
    open_(world, world.a)
    service = world.state.assistant
    old = live_thread(service)
    service.set_mode("auto")
    approval, future = pending_approval(service, old)
    events = record_events(world.state)
    opening_b = open_(world, world.b)["opening"]
    assert old.retired and future.result() is None
    status = service.status()
    assert (status.state, status.entries, status.mode, status.thread_id) == ("stopped", [], "manual", None)
    changed = [e for e in events if e["type"] == "assistant.changed"]
    assert changed and changed[-1]["opening"] == opening_b
    assert changed[-1]["assistant"]["state"] == "stopped"
    named = {OPENING: opening_b}
    prompt = world.client.post("/assistant/prompt", json={"text": "hi"}, headers=named)
    assert prompt.status_code == 409 and prompt.json()["error"]["type"] == "AssistantError"
    assert old.prompts is not None and old.prompts.empty()
    answer = {"allow": True, "threadInstance": old.instance}
    decide = world.client.post(f"/assistant/approvals/{approval}", json=answer, headers=named)
    assert decide.status_code == 409 and decide.json()["error"]["type"] == "ProjectChangedError"
    with pytest.raises(AssistantError):
        service.option_target("model", "x")
    assert service.cancel_target() is None


def test_a_message_held_by_its_attachment_never_reaches_a_thread_started_since(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The thread is taken at ingress and checked again in the slot where the message is queued: a
    Stop and a new Start while the attachment is read refuse it."""
    open_(world, world.a)
    service = world.state.assistant
    first = live_thread(service)
    service._image_prompts = True
    image = world.tmp / "panel.png"
    replaced: list[AssistantThread] = []
    real_block = service_module._image_block

    def stop_and_start(path: Path) -> Any:
        block = real_block(path)
        service.retire_current()
        replaced.append(live_thread(service))
        service._image_prompts = True
        return block

    monkeypatch.setattr(service_module, "_image_block", stop_and_start)
    r = world.client.post("/assistant/prompt", json={"text": "hi", "images": [str(image)]})
    assert r.status_code == 409 and r.json()["error"]["type"] == "ProjectChangedError"
    second = replaced[0]
    assert second.prompts is not None and second.prompts.empty()
    assert first.prompts is not None and first.prompts.empty()
    assert not any(e.kind == "user" for e in service.status().entries)
    assert service.status(entries=False).state == "ready"


def send_with_image(world: World, monkeypatch: pytest.MonkeyPatch, before: Callable[[], None]) -> None:
    """Send a message with one image; `before` runs in the image step."""
    open_(world, world.a)
    live_thread(world.state.assistant)
    world.state.assistant._image_prompts = True
    real_block = service_module._image_block

    def block(path: Path) -> Any:
        before()
        return real_block(path)

    monkeypatch.setattr(service_module, "_image_block", block)
    body = {"text": "secret words", "images": [str(world.tmp / "panel.png")]}
    assert world.client.post("/assistant/prompt", json=body).status_code == 204


def timing_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """What was logged about the time a message took; it must not name the message or its file."""
    found = [
        r for r in caplog.records if r.getMessage().startswith("assistant message") and "image(s)" in r.msg
    ]
    assert not any("secret" in r.getMessage() or "panel" in r.getMessage() for r in found)
    return found


def test_a_message_logs_its_times_at_debug_only(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(service_module, "SLOW_PROMPT_S", 3600.0)
    caplog.set_level(logging.DEBUG, "komadirector.assistant")
    send_with_image(world, monkeypatch, lambda: None)
    (record,) = timing_records(caplog)
    assert record.levelno == logging.DEBUG
    assert (
        record.getMessage().startswith("assistant message queued after")
        and "1 of 1 image(s)" in record.getMessage()
    )


def test_a_slow_message_warns_while_it_waits_and_when_it_is_queued(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """a request that never answers must leave its step in the log, so the first warning may not
    wait for the end. The image step here goes on only once that warning is there."""
    monkeypatch.setattr(service_module, "SLOW_PROMPT_S", 0.0)
    caplog.set_level(logging.DEBUG, "komadirector.assistant")

    def wait_for_warning() -> None:
        deadline = time.monotonic() + 30
        while not any("still not queued" in r.getMessage() for r in list(caplog.records)):
            assert time.monotonic() < deadline, "no warning while the message waited"
            time.sleep(0.01)
        time.sleep(0.05)  # longer than a clock step, so the whole takes measurably more than 0 s

    send_with_image(world, monkeypatch, wait_for_warning)
    waiting, queued = timing_records(caplog)
    assert waiting.levelno == queued.levelno == logging.WARNING
    assert "step images, 0 of 1 image(s) done" in waiting.getMessage()
    assert queued.getMessage().startswith("assistant message queued after")


class StandInAgent:
    """Takes the place of the agent's process and connection in `_run`, so a start needs no process and
    no time. `hold` is what its first answer waits for, `closing` runs when the process is closed; with
    an `exit_code` the process has already exited."""

    def __init__(
        self,
        hold: Callable[[], Awaitable[None]],
        closing: Callable[[], None] = lambda: None,
        exit_code: int | None = None,
    ) -> None:
        self._hold, self._closing, self._exit_code = hold, closing, exit_code
        self.stderr = None
        self.pid = 1

    async def wait(self) -> int:
        return await asyncio.Future() if self._exit_code is None else self._exit_code

    @asynccontextmanager
    async def spawn(self, *args: Any, **kwargs: Any) -> AsyncIterator[tuple[Any, Any]]:
        try:
            yield self, self
        finally:
            self._closing()

    async def initialize(self, **kwargs: Any) -> Any:
        await self._hold()
        info = SimpleNamespace(name="secret-agent", title="secret", version="secret")
        return SimpleNamespace(agent_capabilities=None, agent_info=info)

    async def new_session(self, **kwargs: Any) -> Any:
        return SimpleNamespace(session_id="secret-session", config_options=None)


START_STEPS = ("starting the process", "waiting for its first answer", "opening its session")


def start_records(caplog: pytest.LogCaptureFixture, thread: AssistantThread) -> list[logging.LogRecord]:
    """What `_StartTimer` logged. Each line names its thread and nothing of the agent."""
    records = [r for r in list(caplog.records) if "ready after" in r.getMessage()]
    for r in records:
        assert r.getMessage().startswith(f"assistant thread {thread.instance}: agent ")
        assert "secret" not in r.getMessage()
    return records


@pytest.mark.parametrize("slow", [False, True])
def test_a_start_logs_its_steps_and_warns_only_when_slow(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, slow: bool
) -> None:
    """an agent that is slow or never ready must leave its step in the log."""
    monkeypatch.setattr(service_module, "SLOW_START_S", 0.01 if slow else 3600.0)
    caplog.set_level(logging.DEBUG, "komadirector.assistant")
    open_(world, world.a)
    service = world.state.assistant
    thread = live_thread(service, "starting")

    async def hold() -> None:
        while slow and not start_records(caplog, thread):
            await asyncio.sleep(0.01)
        if slow:
            await asyncio.sleep(0.1)  # surely over the limit, however coarse the clock is

    agent = StandInAgent(hold)
    monkeypatch.setattr(service_module, "spawn_agent_process", agent.spawn)
    portal, prompts = world.client.portal, thread.prompts
    assert portal is not None and prompts is not None
    portal.call(prompts.put_nowait, None)  # ends the session once the agent is ready
    portal.start_task_soon(service._run, thread, "secret.exe", ["secret"], world.a).result(30)

    *waiting, ready = start_records(caplog, thread)
    assert "agent ready after" in ready.getMessage()
    assert ready.levelno == (logging.WARNING if slow else logging.DEBUG)
    for step in START_STEPS:
        assert f"{step} " in ready.getMessage()
    assert [(r.levelno, r.getMessage().partition(", ")[2]) for r in waiting] == (
        [(logging.WARNING, "now waiting for its first answer")] if slow else []
    )


@pytest.mark.parametrize("how", ["exits", "is cancelled", "cannot start"])
def test_a_start_that_ends_early_is_logged_before_the_process_is_closed(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, how: str
) -> None:
    """the time to close the process is not part of the start, and nothing warns meanwhile."""
    caplog.set_level(logging.DEBUG, "komadirector.assistant")
    open_(world, world.a)
    service = world.state.assistant
    thread = live_thread(service, "starting")
    asked, closed = threading.Event(), threading.Event()
    at_close: list[int] = []

    async def hold() -> None:
        asked.set()
        await asyncio.Future()  # no answer

    def closing() -> None:
        at_close.append(len(start_records(caplog, thread)))
        closed.set()

    def cannot_start(*args: Any, **kwargs: Any) -> Any:
        raise FileNotFoundError("secret.exe")

    agent = StandInAgent(hold, closing, exit_code=1 if how == "exits" else None)
    spawn = cannot_start if how == "cannot start" else agent.spawn
    monkeypatch.setattr(service_module, "spawn_agent_process", spawn)
    portal = world.client.portal
    assert portal is not None
    run = portal.start_task_soon(service._run, thread, "secret.exe", ["secret"], world.a)
    if how == "is cancelled":
        assert asked.wait(30)
        run.cancel()
        assert closed.wait(30)
    else:
        run.result(30)

    (ended,) = start_records(caplog, thread)
    assert "agent ended before it was ready after" in ended.getMessage()
    steps = START_STEPS[:1] if how == "cannot start" else START_STEPS[:2]
    assert tuple(s for s in START_STEPS if f"{s} " in ended.getMessage()) == steps
    assert at_close == ([] if how == "cannot start" else [1])


# ================================================================== grant ledger


def test_an_import_records_exactly_the_cuts_its_committed_batches_added(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first batch commits and spends the step; a later batch fails. The cuts that committed are
    noted on the grant anyway, so the record names exactly them, and the import cannot run again
    ."""
    open_(world, world.a)
    source = world.tmp / "panel.png"
    args = {"files": [str(source)] * 3, "index": None}
    service = world.state.assistant
    with service._lock:
        service._token = AGENT_TOKEN
        grant = Grant(time.monotonic() + 60, "import_cuts", "{}", "", args, opening=service._opening)
        service._grants["imp"] = grant
    real_commit = cuts._commit_staged_batch
    calls = [0]

    def fail_second(*a: Any, **k: Any) -> Any:
        calls[0] += 1
        if calls[0] == 2:
            raise cuts.CutError("the disk is full")
        return real_commit(*a, **k)

    monkeypatch.setattr(cuts, "_commit_staged_batch", fail_second)
    real_batched = cuts.import_batched
    monkeypatch.setattr(cuts, "import_batched", lambda *a, **k: real_batched(*a, **{**k, "batch_files": 1}))
    before = {c["id"] for c in world.client.get("/project").json()["project"]["cuts"]}
    r = world.client.post("/cuts/import", json=import_body(args), headers=agent_headers("imp"))
    assert r.status_code == 400, r.text
    added = [c["id"] for c in world.client.get("/project").json()["project"]["cuts"] if c["id"] not in before]
    assert len(added) == 1
    assert grant.used == {0} and not grant.reserved
    assert (
        world.client.post("/cuts/import", json=import_body(args), headers=agent_headers("imp")).status_code
        == 403
    )
    record = world.client.post("/assistant/records", headers=agent_headers("imp"))
    assert record.status_code == 200, record.text
    assert record.json()["cuts"] == added


def test_a_step_withdrawn_after_its_first_batch_stays_spent(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A grant revoked between two batches refuses the second (403), and the step the first batch
    spent is not given back by that refusal."""
    open_(world, world.a)
    source = world.tmp / "panel.png"
    args = {"files": [str(source)] * 2, "index": None}
    service = world.state.assistant
    with service._lock:
        service._token = AGENT_TOKEN
        grant = Grant(time.monotonic() + 60, "import_cuts", "{}", "", args, opening=service._opening)
        service._grants["imp"] = grant
    real_commit = cuts._commit_staged_batch

    def commit_then_revoke(*a: Any, **k: Any) -> Any:
        result = real_commit(*a, **k)
        object.__setattr__(grant, "expires", time.monotonic() - 1)
        return result

    monkeypatch.setattr(cuts, "_commit_staged_batch", commit_then_revoke)
    real_batched = cuts.import_batched
    monkeypatch.setattr(cuts, "import_batched", lambda *a, **k: real_batched(*a, **{**k, "batch_files": 1}))
    r = world.client.post("/cuts/import", json=import_body(args), headers=agent_headers("imp"))
    assert r.status_code == 403 and r.json()["error"]["type"] == "GrantWithdrawnError"
    assert grant.used == {0} and not grant.reserved


def test_a_step_whose_change_committed_is_spent_even_if_the_answer_fails(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The step is spent where the project is saved, not by the answer."""
    from komadirector.api import gap_routes
    from komadirector.project.errors import ProjectError

    open_(world, world.a)
    after, before = gap(world)
    grant_id, grant = add_grant(world.state, after, before, "kept")

    def broken(op: Any) -> Any:
        raise ProjectError("the answer failed after the save")

    monkeypatch.setattr(gap_routes, "project_view", broken)
    assert agent_put_prompt(world, grant_id, after, before, "kept").status_code == 400
    assert prompt_of(world.a) == "kept"
    assert grant.used == {0} and not grant.reserved
    monkeypatch.undo()
    again = agent_put_prompt(world, grant_id, after, before, "kept")
    assert again.status_code == 403 and "already used" in again.text


def test_a_refusal_before_any_change_gives_the_step_back(world: World) -> None:
    """A validation error before any save gives the step back: the same call can be made again."""
    open_(world, world.a)
    _, before = gap(world)
    grant_id, grant = add_grant(world.state, "nope", before, "x")
    assert agent_put_prompt(world, grant_id, "nope", before, "x").status_code >= 400
    assert not grant.used and not grant.reserved


@pytest.mark.parametrize("withdraw", ["downgrade", "stop", "expire"])
def test_a_grant_withdrawn_after_authorization_commits_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch, withdraw: str
) -> None:
    """Expiry, Stop and a downgrade are checked again where the change commits, in the slot: 403 and
    nothing saved."""
    open_(world, world.a)
    service = world.state.assistant
    live_thread(service)
    after, before = gap(world)
    grant_id, grant = add_grant(world.state, after, before, "late")
    object.__setattr__(grant, "auto_mode", "auto")  # allowed by Auto alone: a downgrade revokes it
    real = service.authorize_request

    def then_withdraw(*args: Any, **kwargs: Any) -> AuthResult:
        result = real(*args, **kwargs)
        if withdraw == "downgrade":
            service.set_mode("manual")
        elif withdraw == "stop":
            service.retire_current()
        else:
            object.__setattr__(grant, "expires", time.monotonic() - 1)
        return result

    monkeypatch.setattr(service, "authorize_request", then_withdraw)
    r = agent_put_prompt(world, grant_id, after, before, "late")
    assert r.status_code == 403 and r.json()["error"]["type"] == "GrantWithdrawnError"
    assert prompt_of(world.a) == ""
    assert not grant.used


def generate_grant(state: CoreState, after: str, before: str) -> tuple[str, Grant, dict[str, Any]]:
    """A `generate_candidates` grant for the Instant plugin, as the user approved it."""
    args = {
        "plugin": Instant.id,
        "after": after,
        "before": before,
        "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png"},
        "settings": {},
        "seed": 7,
    }
    service = state.assistant
    with service._lock:
        service._token = AGENT_TOKEN
        grant = Grant(time.monotonic() + 60, "generate_candidates", "{}", "", args, opening=service._opening)
        grant.local_only = service.plugin_local(Instant.id)
        grant.plugin = service.plugin_identity(Instant.id)
        grant_id = secrets.token_hex(4)
        service._grants[grant_id] = grant
    return grant_id, grant, args


def test_a_job_admission_and_its_record_each_spend_their_step(world: World) -> None:
    """A job step is spent when the queue admits the job, a record step when the record is written;
    neither can be used twice, and the record event names its opening."""
    open_(world, world.a)
    after, before = gap(world)
    grant_id, grant, args = generate_grant(world.state, after, before)
    headers = agent_headers(grant_id)
    r = world.client.post("/jobs", json=generate_job(args), headers=headers)
    assert r.status_code == 200, r.text
    assert 0 in grant.used
    assert world.client.post("/jobs", json=generate_job(args), headers=headers).status_code == 403
    events = record_events(world.state)
    record = world.client.post("/assistant/records", headers=headers)
    assert record.status_code == 200, record.text
    assert 1 in grant.used and not grant.reserved
    assert world.client.post("/assistant/records", headers=headers).status_code == 403
    opening = world.state.current_opening()
    assert [e["opening"] for e in events if e["type"] == "assistant.record"] == [opening]


def test_a_job_refused_after_authorization_gives_its_step_back(world: World) -> None:
    open_(world, world.a)
    after, before = gap(world)
    grant_id, grant, args = generate_grant(world.state, after, before)
    world.state.set_saving(True)
    try:
        r = world.client.post("/jobs", json=generate_job(args), headers=agent_headers(grant_id))
    finally:
        world.state.set_saving(False)
    assert r.status_code == 409 and r.json()["error"]["type"] == "ProjectSavingError"
    assert not grant.used and not grant.reserved


# ================================================================== the record step


def test_a_record_write_that_failed_before_publishing_keeps_its_step(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A record write refused before any file exists gives the step back, so the record can be written
    once the folder is writable again; a write whose file may exist spends it."""
    from komadirector import runs

    open_(world, world.a)
    after, before = gap(world)
    grant_id, grant = add_grant(world.state, after, before, "recorded")
    assert agent_put_prompt(world, grant_id, after, before, "recorded").status_code == 200
    real_write = runs._write_json

    def read_only(path: Path, data: Any) -> None:
        raise PermissionError("the records folder is read-only")

    monkeypatch.setattr(runs, "_write_json", read_only)
    with pytest.raises(PermissionError):
        world.client.post("/assistant/records", headers=agent_headers(grant_id))
    assert grant.used == {0} and not grant.reserved
    monkeypatch.setattr(runs, "_write_json", real_write)
    assert world.client.post("/assistant/records", headers=agent_headers(grant_id)).status_code == 200
    assert grant.used == {0, 1}


def test_a_record_write_with_an_unknown_outcome_spends_its_step(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from komadirector import runs

    open_(world, world.a)
    after, before = gap(world)
    grant_id, grant = add_grant(world.state, after, before, "recorded")
    assert agent_put_prompt(world, grant_id, after, before, "recorded").status_code == 200
    real_write = runs._write_json

    def written_then_failed(path: Path, data: Any) -> None:
        real_write(path, data)
        raise OSError("the answer of the disk was lost")

    monkeypatch.setattr(runs, "_write_json", written_then_failed)
    with pytest.raises(OSError):
        world.client.post("/assistant/records", headers=agent_headers(grant_id))
    assert grant.used == {0, 1}


# ================================================================== late callbacks


def test_a_retired_threads_late_output_never_reaches_the_new_opening(world: World) -> None:
    """After a switch the old thread's late status, transcript, options and approval resolution change
    nothing and publish nothing; results from a retired opening are dropped."""
    open_(world, world.a)
    service = world.state.assistant
    old = live_thread(service)
    open_(world, world.b)
    events = record_events(world.state)
    before = service.status()
    service._set_state("busy", "working", thread=old)
    service._new("agent", old, text="late")
    service._set_options([], old)
    service._finish_open_tools(old, cancelled=False)
    assert service.status() == before
    assert events == []


def test_an_options_answer_for_a_retired_thread_is_not_applied(world: World) -> None:
    """The agent answers a setting after its thread was stopped and a new one started: the answer is
    not applied to the new thread's options."""
    open_(world, world.a)
    service = world.state.assistant
    old = live_thread(service)
    old.session_id = "s1"
    choices = [
        service_module.AgentChoice(value="a", name="A"),
        service_module.AgentChoice(value="b", name="B"),
    ]
    option = service_module.AgentOption(
        id="model", name="Model", category="model", current_value="a", choices=choices
    )
    service._agent_options = [option]

    class Conn:
        async def set_config_option(self, **kwargs: Any) -> Any:
            service.retire_current()
            live_thread(service)
            service._agent_options = [option]  # the new thread's agent offers the same setting
            return type("Answer", (), {"config_options": None})()

    old.conn = Conn()
    asyncio.run(service.set_option("model", "b"))
    assert [o.current_value for o in service.status(entries=False).agent_options] == ["a"]


# ================================================================== controls in the slot


def test_assistant_controls_take_their_target_in_the_openings_slot(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancel, options, approval answers, delete, a prompt's commit and a grant's issuance run in the
    opening's slot, ordered with switches and Save as. Stop is not queued: it
    revokes at ingress and its cleanup owner retires the thread."""
    open_(world, world.a)
    service = world.state.assistant
    held: dict[str, bool] = {}

    def slotted() -> bool:
        return current_slot() is not None

    for name in ("cancel_target", "decide"):
        real = getattr(service, name)

        def wrapped(*a: Any, _real: Any = real, _name: str = name, **k: Any) -> Any:
            held[_name] = slotted()
            return _real(*a, **k)

        monkeypatch.setattr(service, name, wrapped)

    def option_target(option_id: str, value: str) -> Any:
        held["option_target"] = slotted()
        raise AssistantError("no agent")

    monkeypatch.setattr(service, "option_target", option_target)
    assert world.client.post("/assistant/cancel").status_code == 204
    assert world.client.post("/assistant/stop").status_code == 202
    assert world.client.put("/assistant/options/model", json={"value": "x"}).status_code == 409
    answer = {"allow": True, "threadInstance": service._thread.instance}
    assert world.client.post("/assistant/approvals/e1", json=answer).status_code == 409
    threads = service.history
    assert threads is not None
    real_delete = threads.delete

    def delete(folder: Path, thread_id: str) -> bool:
        held["delete"] = slotted()
        return real_delete(folder, thread_id)

    monkeypatch.setattr(threads, "delete", delete)
    world.client.delete("/assistant/threads/none")
    live_thread(service)
    real_set_state = service._set_state

    def set_state(state: Any, message: str = "", **k: Any) -> None:
        if state == "busy":
            held["prompt"] = slotted()
        real_set_state(state, message, **k)

    monkeypatch.setattr(service, "_set_state", set_state)
    assert world.client.post("/assistant/prompt", json={"text": "hi"}).status_code == 204
    service._state = "ready"
    service.set_mode("auto")
    real_request = service.request_grant

    async def watching(*a: Any, **k: Any) -> Any:
        issue = k["issue"]

        async def watched(step: Any) -> Any:
            def in_step() -> Any:
                held["issue"] = slotted()
                return step()

            return await issue(in_step)

        k["issue"] = watched
        return await real_request(*a, **k)

    monkeypatch.setattr(service, "request_grant", watching)
    after, before = gap(world)
    r = world.client.post(
        "/assistant/approve",
        json={"tool": "set_gap_prompt", "args": {"after": after, "before": before, "text": "t"}},
        headers=agent_headers(),
    )
    assert r.status_code == 200 and r.json()["granted"], r.text
    assert held == {
        "cancel_target": True,
        "option_target": True,
        "decide": True,
        "delete": True,
        "prompt": True,
        "issue": True,
    }


def test_an_approval_answered_after_its_token_changed_issues_nothing(world: World) -> None:
    """The grant is issued only for the token and opening the approve request was authorized with,
    checked again where it is issued: in the user's own answer."""
    open_(world, world.a)
    service = world.state.assistant
    opening = service.opening

    async def answered(token: str) -> tuple[str | None, str | None]:
        """The user allows the card, with Always allow, while `token` is the running agent's."""
        thread = live_thread(service)
        asked = asyncio.create_task(
            service.request_grant(
                "set_gap_prompt",
                {"after": "c001", "before": "c002", "text": "t"},
                authorized=(AGENT_TOKEN, opening),
            )
        )
        while not thread.pending and not asked.done():
            await asyncio.sleep(0)
        (card,) = thread.pending
        with service._lock:
            service._token = token
        service.decide(card, True, always=True, thread_instance=thread.instance)
        return await asked

    assert asyncio.run(answered("another-agent")) == (None, None)
    assert service._grants == {} and not service._always_tools
    grant, reason = asyncio.run(answered(AGENT_TOKEN))  # the same answer issues one for the same token
    assert reason is None and list(service._grants) == [grant]


def test_a_refused_start_changes_nothing(world: World, tmp_path: Path) -> None:
    """A start checked for one opening and committed after a switch is refused in its commit step, and
    nothing of it is installed."""
    open_(world, world.a)
    service = world.state.assistant
    service.base_url = "http://127.0.0.1:1"
    opening = service.opening
    assert opening is not None

    async def switch_then_commit(step: Any) -> Any:
        service.revoke_for_project_switch("another")
        return step()

    before = service.status()
    # Were the start not refused, its session task would run on: the loop is closed without waiting
    # for it, so the test fails at once instead of hanging.
    loop = asyncio.new_event_loop()
    try:
        with pytest.raises(ProjectChangedError):
            loop.run_until_complete(
                service.start(
                    [sys.executable, "-c", "pass"], tmp_path, opening=opening, commit=switch_then_commit
                )
            )
    finally:
        for task in asyncio.all_tasks(loop):
            task.cancel()
        loop.close()
    after = service.status()
    assert (after.state, after.thread_id, after.entries) == ("stopped", None, [])
    assert after.thread_instance == before.thread_instance + 1  # the switch's, not a start's
    assert service._token is None


# ================================================================== save-as and mode policies


def test_an_approval_answered_while_save_as_copies_keeps_its_card(world: World) -> None:
    """Approval during Save as returns the busy answer (409) and keeps the card pending; it can be
    answered once the copy is over."""
    open_(world, world.a)
    service = world.state.assistant
    thread = live_thread(service)
    approval, future = pending_approval(service, thread)
    answer = {"allow": True, "threadInstance": thread.instance}
    world.state.set_saving(True)
    try:
        r = world.client.post(f"/assistant/approvals/{approval}", json=answer)
    finally:
        world.state.set_saving(False)
    assert r.status_code == 409 and r.json()["error"]["type"] == "ProjectSavingError"
    assert not future.done() and approval in thread.pending
    assert world.client.post(f"/assistant/approvals/{approval}", json=answer).status_code == 204
    assert future.result() is True


# ================================================================== findings 9 and 10b


def test_choosing_a_mode_passes_the_opening_check_of_a_change(world: World) -> None:
    """`choose_assistant_mode` takes the central W check: strict mode refuses a downgrade that names no
    opening (428); an upgrade waits for Save as (409), a downgrade does not; a late lowering from
    another opening is 409."""
    opening = open_(world, world.a)["opening"]
    world.state.require_opening = True
    try:
        assert world.client.put("/assistant/mode", json={"mode": "plan"}).status_code == 428
        named = {OPENING: opening}
        world.state.set_saving(True)
        try:
            revision = str(world.state.assistant.mode_revision)
            up = world.client.put(
                "/assistant/mode",
                json={"mode": "auto"},
                headers={**named, "X-Assistant-Mode-Revision": revision},
            )
            assert up.status_code == 409 and up.json()["error"]["type"] == "ProjectSavingError"
            assert (
                world.client.put("/assistant/mode", json={"mode": "plan"}, headers=named).status_code == 204
            )
        finally:
            world.state.set_saving(False)
        assert world.state.assistant.status(entries=False).mode == "plan"
        open_(world, world.b, headers={OPENING: opening})
        late = world.client.put("/assistant/mode", json={"mode": "manual"}, headers=named)
        assert late.status_code == 409 and late.json()["error"]["type"] == "ProjectChangedError"
    finally:
        world.state.require_opening = False


def test_import_progress_and_ui_commands_name_their_opening(world: World) -> None:
    """Every import progress event names the import's opening; a `ui.command` names the opening the
    agent's request was checked against."""
    opening = open_(world, world.a)["opening"]
    events = record_events(world.state)
    source = world.tmp / "panel.png"
    r = world.client.post("/cuts/import", json={"files": [str(source)], "index": None})
    assert r.status_code == 200, r.text
    progress = [e for e in events if e["type"] == "import.progress"]
    assert progress and {e["opening"] for e in progress} == {opening}
    live_thread(world.state.assistant)
    ui = world.client.post(
        "/assistant/ui", json={"command": "show_workspace", "args": {}}, headers=agent_headers()
    )
    assert ui.status_code == 204, ui.text
    assert [e["opening"] for e in events if e["type"] == "ui.command"] == [opening]


def test_a_change_with_no_project_open_is_refused_with_403(world: World) -> None:
    """With no project open an agent's project change has no authorized opening: 403 before any grant
    is looked at, and an approval request answers "no_project"."""
    world.client.post("/project/close").raise_for_status()
    service = world.state.assistant
    live_thread(service)
    with service._lock:
        service._grants["g"] = Grant(time.monotonic() + 60, "reorder_cuts", "{}", "", {"order": []})
    r = world.client.put("/cuts/order", json={"order": []}, headers=agent_headers("g"))
    assert r.status_code == 403 and "no project is open" in r.text
    approve = world.client.post(
        "/assistant/approve", json={"tool": "reorder_cuts", "args": {"order": []}}, headers=agent_headers()
    )
    assert approve.status_code == 200 and approve.json() == {
        "granted": False,
        "grant": None,
        "reason": "no_project",
    }


def test_an_agent_change_without_a_grant_needs_the_users_approval(world: World) -> None:
    """With a project open, an agent change that carries no grant is 403 "needs approval" (not the
    projectless refusal)."""
    open_(world, world.a)
    live_thread(world.state.assistant)
    r = world.client.put("/cuts/order", json={"order": []}, headers=agent_headers())
    assert r.status_code == 403 and "needs the user's approval" in r.text


def test_an_approval_request_of_another_token_asks_nobody(world: World) -> None:
    """An approve request authorized with a token that is no longer the running agent's is answered
    without asking the user."""
    open_(world, world.a)
    service = world.state.assistant
    live_thread(service)
    asked: list[str] = []

    async def ask(*a: Any, **k: Any) -> tuple[bool, bool]:
        asked.append("asked")
        return True, False

    service._ask = ask  # type: ignore[method-assign]
    grant, reason = asyncio.run(
        service.request_grant(
            "set_gap_prompt",
            {"after": "c1", "before": "c2", "text": "t"},
            authorized=("an-earlier-agent", service.opening),
        )
    )
    assert (grant, reason, asked) == (None, None, [])


def test_a_retired_thread_asks_nobody_and_its_card_is_not_rewritten(world: World) -> None:
    """A retired thread's permission requests are refused without asking; an approval it was waiting
    for is answered "cancelled" by its Stop, and the answer does not write into the view (review
    findings 1 and 6)."""
    from acp.schema import PermissionOption, ToolCallUpdate

    open_(world, world.a)
    service = world.state.assistant
    options = [
        PermissionOption(option_id="allow_once", name="Allow", kind="allow_once"),
        PermissionOption(option_id="reject_once", name="Reject", kind="reject_once"),
    ]
    call = ToolCallUpdate(tool_call_id="t1", title="Run a shell command", kind="execute")

    async def exercise() -> None:
        thread = live_thread(service)
        thread.loop = asyncio.get_running_loop()  # already bound: `_ask` keeps it
        waiting = asyncio.create_task(service._ask(thread, "agent", "Run a shell command", "{}"))
        while not thread.pending:
            await asyncio.sleep(0)
        assert service.retire_current() is thread
        shown = service.status().entries
        assert [e.status for e in shown if e.kind == "approval"] == ["cancelled"]  # Stop shows it
        assert await waiting == (None, False)
        assert service.status().entries == shown  # the late answer writes nothing
        assert await service._ask(thread, "agent", "again", "{}") == (None, False)
        refused = await service._on_permission(thread, call, options)
        assert getattr(refused.outcome, "option_id", None) == "reject_once"

    asyncio.run(exercise())


# ================================================================== approval answers bind a thread


def test_an_answer_for_a_card_of_another_thread_instance_is_refused(world: World) -> None:
    """The review's R3: thread 1 shows card e5 and is stopped; a past thread whose transcript tops out
    at e1 is resumed. Its new cards never reuse an id shown before, and the old card's answer, which
    names thread 1's instance, is refused (409) and approves nothing."""
    open_(world, world.a)
    service = world.state.assistant
    first = live_thread(service)
    for _ in range(4):
        service._new("notice", first, title="Agent update")
    old_card, old_future = pending_approval(service, first)
    assert old_card == "e5"
    assert service.retire_current() is first
    assert old_future.done()
    past = ThreadRecord(
        id=new_id(),
        title="hi",
        created=now(),
        updated=now(),
        project=str(world.a),
        entries=[{"id": "e1", "kind": "user", "text": "hi"}],
    )
    plan = StartPlan(
        exe="agent",
        args=[],
        command=["agent"],
        cwd=world.a,
        mode="manual",
        project=world.a,
        resume=past,
        entries=[AssistantEntry(id="e1", kind="user", text="hi")],
        allow_session_modes=False,
        opening=service.opening,
    )
    loop = asyncio.new_event_loop()
    try:
        second = service.commit_start(plan, loop)
        cards = [pending_approval(service, second) for _ in range(5)]
    finally:
        loop.close()
    new_ids = {card for card, _ in cards}
    assert not new_ids & {f"e{n}" for n in range(1, 6)}, new_ids  # never lowered: no id shown twice
    with pytest.raises(ProjectChangedError):
        service.decide(old_card, True, thread_instance=first.instance)
    with pytest.raises(AssistantError, match="no pending approval"):
        service.decide(old_card, True, thread_instance=second.instance)
    assert not any(future.done() for _, future in cards)
    shown = {e.id: e for e in service.status().entries}
    assert all(shown[card].thread_instance == second.instance for card in new_ids)
    answer = {"allow": True, "threadInstance": first.instance}
    r = world.client.post(f"/assistant/approvals/{cards[0][0]}", json=answer)
    assert r.status_code == 409 and r.json()["error"]["type"] == "ProjectChangedError"
    assert not cards[0][1].done()


# ================================================================== revocation before history record


def test_a_switch_revokes_authority_even_when_the_history_record_fails(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Taking the thread's history record raises: the switch still leaves Manual, no session choice,
    no token or grants, and the old thread retired, with the service on the new opening (review
    F2)."""
    open_(world, world.a)
    service = world.state.assistant
    thread = live_thread(service)
    service.set_mode("auto")
    after, before = gap(world)
    grant_id, _ = add_grant(world.state, after, before, "x")

    def broken() -> None:
        raise RuntimeError("history record failed")

    monkeypatch.setattr(service, "_thread_record", broken)
    opened = open_(world, world.b)
    assert (service._mode, service._session_choice, service._token) == ("manual", None, None)
    assert service._grants == {} and thread.retired
    assert service.opening == opened["opening"]
    assert agent_put_prompt(world, grant_id, after, before, "x").status_code == 401


def test_stop_revokes_authority_even_when_the_history_record_fails(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stop's retirement revokes the token and grants before it takes the history record, so a
    failing record only loses the record."""
    open_(world, world.a)
    service = world.state.assistant
    thread = live_thread(service)
    after, before = gap(world)
    grant_id, _ = add_grant(world.state, after, before, "x")

    def broken() -> None:
        raise RuntimeError("history record failed")

    card, future = pending_approval(service, thread)

    def unsent(entry: Any) -> None:
        raise RuntimeError("event not sent")

    monkeypatch.setattr(service, "_thread_record", broken)
    monkeypatch.setattr(service, "_publish_entry", unsent)
    assert service.retire_current() is thread
    assert (service._token, service._grants, thread.retired, thread.record) == (None, {}, True, None)
    assert agent_put_prompt(world, grant_id, after, before, "x").status_code == 401
    # The view says so too, whatever happened to the record and the event.
    shown = {e.id: e.status for e in service.status().entries}
    assert shown[card] == "cancelled" and future.done()
    assert service.status(entries=False).state == "stopped"


# ================================================================== Stop admitted at ingress


def test_stop_during_a_long_import_ends_it_at_the_next_batch(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review's R1: Stop sent while the agent's 6-batch import runs revokes its authority at once,
    without waiting for the slot, so the next batch is refused and no batch starts after Stop
    returned."""
    open_(world, world.a)
    service = world.state.assistant
    thread = live_thread(service)
    source = world.tmp / "panel.png"
    args = {"files": [str(source)] * 6, "index": None}
    with service._lock:
        grant = Grant(time.monotonic() + 60, "import_cuts", "{}", "", args, opening=service._opening)
        service._grants["imp"] = grant
    real_commit = cuts._commit_staged_batch
    batches: list[float] = []
    stopped: list[Any] = []
    stopper: list[threading.Thread] = []

    def commit(*a: Any, **k: Any) -> Any:
        result = real_commit(*a, **k)
        batches.append(time.monotonic())
        if len(batches) == 1:

            def stop() -> None:
                r = world.client.post("/assistant/stop")
                stopped.append((r.status_code, time.monotonic()))

            stopper.append(threading.Thread(target=stop))
            stopper[0].start()
            deadline = time.monotonic() + 5  # the fix revokes at once; without it, the import goes on
            while service._token is not None and time.monotonic() < deadline:
                time.sleep(0.01)
        return result

    monkeypatch.setattr(cuts, "_commit_staged_batch", commit)
    real_batched = cuts.import_batched
    monkeypatch.setattr(cuts, "import_batched", lambda *a, **k: real_batched(*a, **{**k, "batch_files": 1}))
    r = world.client.post("/cuts/import", json=import_body(args), headers=agent_headers("imp"))
    stopper[0].join(timeout=30)
    assert r.status_code == 403 and r.json()["error"]["type"] == "GrantWithdrawnError", r.text
    assert len(batches) == 1, len(batches)
    (status, returned), *_ = stopped
    assert status == 202 and all(at < returned for at in batches)
    wait_stopped(world, thread)
    assert service._token is None and service.status(entries=False).state == "stopped"


@pytest.mark.parametrize("blocked", ["full", "sealed"])
def test_stop_works_when_the_queue_is_full_or_sealed(world: World, blocked: str) -> None:
    """Stop is the control that revokes authority, so a full or sealed queue cannot
    refuse it; it answers 202 and the agent's token and grants are gone."""
    open_(world, world.a)
    service = world.state.assistant
    thread = live_thread(service)
    after, before = gap(world)
    grant_id, _ = add_grant(world.state, after, before, "x")
    queue = world.state._queue
    with world.state.lock:
        capacity = queue.capacity
        if blocked == "full":
            queue.capacity = 0
        else:
            queue.seal("test")
    try:
        stop(world, thread)
        assert (service._token, service._grants, thread.retired) == (None, {}, True)
        assert service.status(entries=False).state == "stopped"
    finally:
        with world.state.lock:
            queue.capacity = capacity
            queue.sealed = None
    assert agent_put_prompt(world, grant_id, after, before, "x").status_code == 401


def test_a_stop_from_an_opening_no_longer_open_never_revokes_the_successors_agent(world: World) -> None:
    """Stop revokes at ingress only for the opening it names: a Stop sent from A after B opened is
    refused (409) and B's agent keeps its token."""
    opening_a = open_(world, world.a)["opening"]
    open_(world, world.b)
    service = world.state.assistant
    thread = live_thread(service)
    r = world.client.post("/assistant/stop", headers={OPENING: opening_a})
    assert r.status_code == 409, r.text
    assert service._token == AGENT_TOKEN and not thread.retired


# ================================================================== ownership guards


def test_a_switch_clears_the_session_mode_choice(world: World) -> None:
    """Auto chosen in A is A's session choice only: after a switch, a start in B asks for Auto and
    gets Manual."""
    open_(world, world.a)
    service = world.state.assistant
    service.set_mode("auto")
    assert service._session_choice == "auto"
    open_(world, world.b)
    assert service._session_choice is None
    plan = StartPlan(
        exe="agent",
        args=[],
        command=["agent"],
        cwd=world.b,
        mode="auto",
        project=world.b,
        resume=None,
        entries=[],
        allow_session_modes=True,
        opening=service.opening,
    )
    loop = asyncio.new_event_loop()
    try:
        service.commit_start(plan, loop)
    finally:
        loop.close()
    assert service._mode == "manual"


def test_a_grant_step_is_spent_inside_the_slot_of_its_change(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The step a committed change used is spent before its slot is released, so the answer the agent
    reads never comes before the spend."""
    open_(world, world.a)
    after, before = gap(world)
    grant_id, grant = add_grant(world.state, after, before, "spent in the slot")
    spends: list[bool] = []
    real_spend = GrantUse.spend

    def spend(self: GrantUse) -> None:
        spends.append(current_slot() is not None)
        real_spend(self)

    monkeypatch.setattr(GrantUse, "spend", spend)
    assert agent_put_prompt(world, grant_id, after, before, "spent in the slot").status_code == 200
    assert spends and spends[0] is True, spends
    assert grant.used == {0}


# ================================================================== additional edge cases


def test_an_answer_without_a_thread_instance_is_bound_to_its_card(world: World) -> None:
    """An older client sends no `threadInstance`: the answer is bound to the instance
    its card was asked in. A live card is answered; a card of a stopped or resumed thread is refused
    (409) and nothing is answered; an explicit mismatch is 409 too."""
    open_(world, world.a)
    service = world.state.assistant
    first = live_thread(service)
    live_card, live_future = pending_approval(service, first)
    r = world.client.post(f"/assistant/approvals/{live_card}", json={"allow": True, "always": False})
    assert r.status_code == 204, r.text
    assert live_future.result() is True
    stale_card, stale_future = pending_approval(service, first)
    assert service.retire_current() is first
    second = live_thread(service)
    new_card, new_future = pending_approval(service, second)
    r = world.client.post(f"/assistant/approvals/{stale_card}", json={"allow": True})
    assert r.status_code == 409 and r.json()["error"]["type"] == "ProjectChangedError", r.text
    mismatch = {"allow": True, "threadInstance": first.instance}
    r = world.client.post(f"/assistant/approvals/{new_card}", json=mismatch)
    assert r.status_code == 409 and not new_future.done()
    r = world.client.post("/assistant/approvals/e999", json={"allow": True})
    assert r.status_code == 409 and r.json()["error"]["type"] == "AssistantError"
    assert stale_future.result() is None  # Stop's cancellation, never the stale answer
    # A resumed transcript's card keeps the instance it was asked in.
    assert service.retire_current() is second
    past = ThreadRecord(
        id=new_id(),
        title="hi",
        created=now(),
        updated=now(),
        project=str(world.a),
        entries=[
            {"id": new_card, "kind": "approval", "status": "cancelled", "threadInstance": second.instance}
        ],
    )
    plan = StartPlan(
        exe="agent",
        args=[],
        command=["agent"],
        cwd=world.a,
        mode="manual",
        project=world.a,
        resume=past,
        entries=[
            AssistantEntry(id=new_card, kind="approval", status="cancelled", thread_instance=second.instance)
        ],
        allow_session_modes=False,
        opening=service.opening,
    )
    loop = asyncio.new_event_loop()
    try:
        service.commit_start(plan, loop)
    finally:
        loop.close()
    r = world.client.post(f"/assistant/approvals/{new_card}", json={"allow": True})
    assert r.status_code == 409 and r.json()["error"]["type"] == "ProjectChangedError"


@pytest.mark.parametrize("record_fails", [False, True], ids=["record", "record-fails"])
def test_stop_keeps_auto_for_the_next_start_in_the_same_opening(
    world: World, monkeypatch: pytest.MonkeyPatch, record_fails: bool
) -> None:
    """Stop preserves the permission mode and the session choice. Auto and the session's choice
    stay after Stop, and a scoped restart in the same opening starts in Auto; only a switch resets
    them to Manual."""
    open_(world, world.a)
    service = world.state.assistant
    thread = live_thread(service)
    service.set_mode("auto")
    if record_fails:

        def broken() -> None:
            raise RuntimeError("history record failed")

        monkeypatch.setattr(service, "_thread_record", broken)
    stop(world, thread)
    assert (service._mode, service._session_choice, service._token) == ("auto", "auto", None)
    plan = StartPlan(
        exe="agent",
        args=[],
        command=["agent"],
        cwd=world.a,
        mode="auto",
        project=world.a,
        resume=None,
        entries=[],
        allow_session_modes=True,
        opening=service.opening,
    )
    loop = asyncio.new_event_loop()
    try:
        service.commit_start(plan, loop)
    finally:
        loop.close()
    assert service._mode == "auto"


def test_a_stop_admitted_for_an_opening_no_longer_open_stops_nothing(world: World) -> None:
    """The review's N5: Stop was admitted for A, then B opened and its agent started before Stop's
    step ran. The step is for A only, so B's agent keeps its authority."""
    opening_a = open_(world, world.a)["opening"]
    service = world.state.assistant
    open_(world, world.b)
    thread = live_thread(service)
    assert service.stop_thread(opening_a) == "nothing"
    assert service._token == AGENT_TOKEN and not thread.retired


def test_a_stop_for_a_replaced_thread_never_stops_its_successor(world: World) -> None:
    """A Stop names the thread instance it was for: once that thread was replaced, it never selects
    or retires the successor, and answers 202."""
    open_(world, world.a)
    service = world.state.assistant
    first = live_thread(service)
    stop(world, first)
    second = live_thread(service)
    r = world.client.post("/assistant/stop", json={"threadInstance": first.instance})
    assert r.status_code == 202, r.text
    assert service._token == AGENT_TOKEN and not second.retired
    assert service.cleanup_of(second.opening or "none", second.instance) is None


def test_an_unnamed_stop_is_refused_in_strict_mode_and_touches_nothing(world: World) -> None:
    """Strict W: a Stop that names no opening answers 428 at ingress and revokes nothing; one that
    names the open opening stops the agent."""
    opening = open_(world, world.a)["opening"]
    service = world.state.assistant
    thread = live_thread(service)
    world.state.require_opening = True
    r = world.client.post("/assistant/stop")
    assert r.status_code == 428 and r.json()["error"]["type"] == "ProjectOpeningRequired", r.text
    assert service._token == AGENT_TOKEN and not thread.retired
    stop(world, thread, headers={OPENING: opening})
    assert service._token is None and thread.retired


# ================================================================== Stop is always 202


def block_queue(world: World, queue_state: str) -> Any:
    """Make the open opening's queue full or sealed (or leave it as it is); returns the undo."""
    queue = world.state._queue
    with world.state.lock:
        capacity = queue.capacity
        if queue_state == "full":
            queue.capacity = 0
        elif queue_state == "sealed":
            queue.seal("test")

    def undo() -> None:
        with world.state.lock:
            queue.capacity = capacity
            queue.sealed = None

    return undo


def with_session(world: World, thread: AssistantThread) -> None:
    """Give a hand-made thread a session task on the app's loop that ends when its prompts end."""
    assert thread.prompts is not None
    prompts = thread.prompts

    async def session() -> None:
        while await prompts.get() is not None:
            pass

    def launch() -> None:
        thread.loop = asyncio.get_running_loop()
        thread.task = thread.loop.create_task(session())

    world.client.portal.call(launch)  # type: ignore[union-attr]


class HeldImport:
    """The agent's 6-file import, one file per batch, with batch 2 held just after its grant check."""

    def __init__(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
        self.world = world
        self.service = world.state.assistant
        self.thread = live_thread(self.service)
        with_session(world, self.thread)
        args = {"files": [str(world.tmp / "panel.png")] * 6, "index": None}
        with self.service._lock:
            grant = Grant(time.monotonic() + 60, "import_cuts", "{}", "", args, opening=self.service._opening)
            self.service._grants["imp"] = grant
        self.order: list[str] = []
        self.shutdowns: list[AssistantThread | None] = []
        self.held, self.release = threading.Event(), threading.Event()
        self.over = threading.Event()  # batch 2 went on: released, or held for 30 s
        real_commit, real_enter = cuts._commit_staged_batch, GrantUse.enter
        real_publish, real_shutdown = self.service._publish_event, self.service.shutdown

        def commit(*a: Any, **k: Any) -> Any:
            result = real_commit(*a, **k)
            self.order.append("save")
            return result

        def enter(use: GrantUse) -> bool:
            passed = real_enter(use)
            if passed and self.order == ["save"] and not self.held.is_set():
                self.held.set()  # batch 2 is past its grant check
                released = self.release.wait(30)
                self.over.set()
                assert released
            return passed

        def publish(event: dict[str, Any]) -> None:
            if event["type"] == "assistant.changed" and event["assistant"]["state"] in ("stopped", "error"):
                self.order.append("stopped event")
            real_publish(event)

        async def shutdown(thread: AssistantThread | None) -> None:
            self.shutdowns.append(thread)
            await real_shutdown(thread)

        monkeypatch.setattr(cuts, "_commit_staged_batch", commit)
        monkeypatch.setattr(GrantUse, "enter", enter)
        monkeypatch.setattr(self.service, "_publish_event", publish)
        monkeypatch.setattr(self.service, "shutdown", shutdown)
        real_batched = cuts.import_batched
        monkeypatch.setattr(
            cuts, "import_batched", lambda *a, **k: real_batched(*a, **{**k, "batch_files": 1})
        )
        self.answers: list[Any] = []
        self.importer = threading.Thread(
            target=lambda: self.answers.append(
                world.client.post("/cuts/import", json=import_body(args), headers=agent_headers("imp"))
            )
        )
        self.importer.start()
        assert self.held.wait(10)

    def stop(self, **kwargs: Any) -> None:
        """Send Stop; it answers 202 while the change is still held, never behind it."""
        r = self.world.client.post("/assistant/stop", **kwargs)
        assert r.status_code == 202, r.text
        assert not self.over.is_set(), "Stop waited for the change in flight"

    def still_stopping(self) -> None:
        """Nothing of the thread was retired, shut down or published while its change is in flight."""
        cleanup = self.service.cleanup_of(self.thread.opening or "none", self.thread.instance)
        assert cleanup is not None and not cleanup.done
        assert self.service._token is None and not self.thread.retired
        assert self.order == ["save"] and self.shutdowns == []

    def let_go(self) -> None:
        """Release batch 2 and wait for the import's answer (also when the test failed before)."""
        self.release.set()
        self.importer.join(timeout=30)

    def finish(self) -> None:
        """Release batch 2: it saves, batch 3 is refused, and then the thread stops, once."""
        self.let_go()
        r = self.answers[0]
        assert r.status_code == 403 and r.json()["error"]["type"] == "GrantWithdrawnError", r.text
        wait_stopped(self.world, self.thread)
        assert self.order == ["save", "save", "stopped event"], self.order
        assert self.shutdowns == [self.thread] and self.thread.task is not None and self.thread.task.done()
        assert self.thread.retired and self.service.status(entries=False).state == "stopped"
        assert self.service._changing == {} and self.thread not in self.service._retiring


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")  # the cut-off import
def test_a_failure_while_an_import_is_held_ends_the_app_instead_of_hanging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A test that fails while a change is held after Stop leaves tasks that never end on their own. The
    app's end waited for them for good, so the failure was never reported (CI run 51819888072)."""
    with make_world(tmp_path, failed=lambda: True) as world:
        open_(world, world.a)
        held = HeldImport(world, monkeypatch)
        held.stop()
        began = time.monotonic()  # here the test fails: nothing releases the import
    took = time.monotonic() - began
    held.let_go()
    assert took < EXIT_LIMIT / 2


def test_a_task_still_running_after_a_passed_test_fails_it_by_name() -> None:
    """The bounded end hides no fault of the app: what does not stop in time is named, not dropped."""

    async def never_stops() -> None:
        await asyncio.Event().wait()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        task = asyncio.create_task(never_stops())
        yield
        await asyncio.wait({task})

    with (
        pytest.raises(pytest.fail.Exception, match=r"still running 0\.3 s after the test: .*never_stops"),
        app_client(FastAPI(lifespan=lifespan), failed=lambda: False, limit=0.3),
    ):
        pass


@pytest.mark.parametrize("queue_state", ["full", "sealed", "normal"])
def test_stop_answers_202_at_once_and_the_thread_stops_after_its_change_in_flight(
    world: World, monkeypatch: pytest.MonkeyPatch, queue_state: str
) -> None:
    """The review's interleaving, in each queue state: batch 2 of the agent's import passed its grant
    check and is held. Stop answers 202 at once and revokes; a retry joins the same cleanup. Only when
    batch 2 ended (and batch 3 was refused) is the thread retired, shut down and published stopped,
    each once."""
    open_(world, world.a)
    held = HeldImport(world, monkeypatch)
    undo = block_queue(world, queue_state)
    try:
        held.stop()
        cleanup = world.state.assistant.cleanup_of(held.thread.opening or "none", held.thread.instance)
        held.stop()  # a retry joins it
        assert (
            world.state.assistant.cleanup_of(held.thread.opening or "none", held.thread.instance) is cleanup
        )
        held.still_stopping()
    finally:
        undo()
        held.let_go()
    held.finish()


def test_stop_answers_without_waiting_once(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop's handler ends in one step on the event loop, with a change in flight and as a retry: not
    even a short wait, which a slow PC could not be told from by the clock."""
    open_(world, world.a)
    routes: list[Any] = create_router(world.state).routes
    (handler,) = [r.endpoint for r in routes if r.path == "/assistant/stop"]
    held = HeldImport(world, monkeypatch)

    async def in_one_step() -> int:
        step = handler(None)
        assert asyncio.iscoroutine(step), "Stop's handler is not async: it would need a worker thread"
        try:
            step.send(None)
        except StopIteration as answer:
            return int(answer.value.status_code)
        step.close()
        raise AssertionError("Stop waited")

    portal = world.client.portal
    assert portal is not None
    try:
        assert portal.call(in_one_step) == 202
        assert portal.call(in_one_step) == 202
        held.still_stopping()
    finally:
        held.let_go()
    held.finish()


@pytest.mark.parametrize("exits", ["after_stop", "before_stop"])
def test_the_agent_exiting_during_the_drain_never_ends_the_stop_early(
    world: World, monkeypatch: pytest.MonkeyPatch, exits: str
) -> None:
    """The agent's process ends while a change of it is in flight, after
    or before Stop. The exit joins the one cleanup (or starts it), a retried Stop joins it too and
    answers 202, and nothing is retired or published stopped before the change ended."""
    open_(world, world.a)
    held = HeldImport(world, monkeypatch)
    service = world.state.assistant
    try:
        if exits == "after_stop":
            held.stop()
        world.client.portal.call(service._agent_ended, held.thread)  # type: ignore[union-attr]
        held.stop()
        held.stop()
        held.still_stopping()
    finally:
        held.let_go()
    held.finish()


def test_stop_answers_while_the_worker_pool_is_saturated(world: World) -> None:
    """Every worker thread of the app's pool is taken. Stop still
    answers 202 at once and revokes the agent's authority: it uses no worker thread."""
    open_(world, world.a)
    service = world.state.assistant
    thread = live_thread(service)
    portal = world.client.portal
    assert portal is not None
    limiter = portal.call(anyio.to_thread.current_default_thread_limiter)
    borrowers = [object() for _ in range(int(limiter.total_tokens))]
    for borrower in borrowers:
        portal.call(limiter.acquire_on_behalf_of, borrower)
    given_up = threading.Event()

    def give_back() -> None:
        while borrowers:
            portal.call(limiter.release_on_behalf_of, borrowers.pop())

    def give_up() -> None:
        given_up.set()
        give_back()

    # A Stop that needs a worker thread gets one after 30 s: the test then fails instead of hanging.
    timer = threading.Timer(30, give_up)
    timer.start()
    try:
        try:
            r = world.client.post("/assistant/stop")
        finally:
            assert not given_up.is_set(), "Stop waited for a worker thread"
        assert r.status_code == 202, r.text
        assert service._token is None
        wait_stopped(world, thread)  # the cleanup needs no worker thread either
        assert thread.retired and service.status(entries=False).state == "stopped"
    finally:
        timer.cancel()
        timer.join()  # it gives back all or nothing, so none is given back twice
        give_back()


def test_a_stop_between_retirement_and_shutdown_joins_and_nothing_runs_twice(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review's third probe: the cleanup retired the thread and its shutdown is slow. A Stop
    then joins it (202); the session is shut down once, the stopped status is published once and the
    thread leaves the retiring list."""
    open_(world, world.a)
    service = world.state.assistant
    thread = live_thread(service)
    with_session(world, thread)
    events = 0
    shutdowns: list[AssistantThread | None] = []
    retired = threading.Event()
    real_publish, real_shutdown = service._publish_event, service.shutdown

    def publish(event: dict[str, Any]) -> None:
        nonlocal events
        if event["type"] == "assistant.changed" and event["assistant"]["state"] == "stopped":
            events += 1
        real_publish(event)

    async def shutdown(target: AssistantThread | None) -> None:
        shutdowns.append(target)
        retired.set()
        await asyncio.sleep(0.5)  # retired, not yet shut down or published
        await real_shutdown(target)

    monkeypatch.setattr(service, "_publish_event", publish)
    monkeypatch.setattr(service, "shutdown", shutdown)
    assert world.client.post("/assistant/stop").status_code == 202
    assert retired.wait(10) and thread.retired
    during = world.client.get("/assistant").json()
    assert during["state"] == "ready" and during["threadInstance"] == thread.instance
    assert world.client.post("/assistant/stop").status_code == 202
    assert world.client.post("/assistant/stop", json={"threadInstance": thread.instance}).status_code == 202
    wait_stopped(world, thread)
    assert shutdowns == [thread] and events == 1
    assert thread.task is not None and thread.task.done() and thread not in service._retiring
    # Once fully stopped, a Stop for it answers 202 and only publishes the status again.
    assert world.client.post("/assistant/stop", json={"threadInstance": thread.instance}).status_code == 202
    assert shutdowns == [thread]


def test_a_stuck_session_is_cancelled_and_never_awaited_without_a_bound(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session that ignores its end and then its cancellation is left to end on its own: the
    cleanup still finishes and publishes stopped."""
    monkeypatch.setattr(service_module, "SHUTDOWN_GRACE_SEC", 0.1)
    open_(world, world.a)
    service = world.state.assistant
    thread = live_thread(service)
    stuck = threading.Event()

    async def session() -> None:
        while not stuck.is_set():
            try:
                await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                continue  # ignores cancellation

    def launch() -> None:
        thread.loop = asyncio.get_running_loop()
        thread.task = thread.loop.create_task(session())

    try:
        world.client.portal.call(launch)  # type: ignore[union-attr]
        stop(world, thread)
        assert thread.retired and service.status(entries=False).state == "stopped"
    finally:
        stuck.set()


@pytest.mark.parametrize("resolved", [False, True])
def test_stop_blocks_queued_permission(world: World, monkeypatch: pytest.MonkeyPatch, resolved: bool) -> None:
    """Stop wins over a queued answer and a positive answer awaiting callback delivery."""
    open_(world, world.a)
    held = HeldImport(world, monkeypatch)
    service, thread = held.service, held.thread
    portal = world.client.portal
    assert portal is not None
    call = ToolCallUpdate(tool_call_id="t", title="execute", kind="execute")
    options = [
        PermissionOption(option_id="yes", name="yes", kind="allow_once"),
        PermissionOption(option_id="no", name="no", kind="reject_once"),
    ]
    answers: list[Any] = []
    request = portal.start_task_soon(service._on_permission, thread, call, options)
    try:
        card = portal.call(lambda: next(iter(thread.pending)))
        body = {"allow": True, "threadInstance": thread.instance}

        def answer() -> None:
            answers.append(world.client.post(f"/assistant/approvals/{card}", json=body))

        sender = threading.Thread(target=answer)
        sender.start()
        deadline = time.monotonic() + 5
        while True:
            with world.state.lock:
                if any(op.name == "assistant.decide" for op in world.state._queue.pending()):
                    break
            assert time.monotonic() < deadline
            time.sleep(0.01)

        def revoke() -> None:
            future = thread.pending[card]
            if resolved:
                service.decide(card, True, thread_instance=thread.instance)
                assert future.result() is True
            service.stop_thread(thread.opening or "none", thread.instance)
            assert future.done()

        portal.call(revoke)
        assert request.result(2).outcome.outcome == "cancelled"
        with pytest.raises(AssistantError):
            service.prompt_target()
        late = portal.start_task_soon(service._on_permission, thread, call, options)
        assert getattr(late.result(2).outcome, "option_id", None) == "no"
        assert not thread.pending
        held.still_stopping()
    finally:
        held.let_go()
    sender.join(5)
    assert answers[0].status_code == 409
    held.finish()


@pytest.mark.parametrize("stop_first", [False, True])
def test_run_failure_waits_for_drain(world: World, monkeypatch: pytest.MonkeyPatch, stop_first: bool) -> None:
    """A real _run exception is terminal only once the owner finishes."""
    open_(world, world.a)
    held = HeldImport(world, monkeypatch)

    def fail(*args: Any, **kwargs: Any) -> None:
        raise OSError("test")

    monkeypatch.setattr(service_module, "spawn_agent_process", fail)
    portal = world.client.portal
    assert portal is not None
    try:
        if stop_first:
            held.stop()
        portal.call(held.service._run, held.thread, "agent", [], world.a)
        held.stop()
        held.still_stopping()
        assert world.client.get("/assistant").json()["state"] == "ready"
    finally:
        held.let_go()
    wait_stopped(world, held.thread)
    status = held.service.status()
    assert status.state == "error" and status.message
    assert any(entry.title == "Agent stopped" for entry in status.entries)
    assert held.order == ["save", "save", "stopped event"]
    assert held.shutdowns == [held.thread]


def test_replay_failure_still_accepted(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed replay never changes Stop's response, even with no thread."""
    open_(world, world.a)
    service = world.state.assistant

    def fail(event: Any) -> None:
        raise RuntimeError

    monkeypatch.setattr(service, "_publish_event", fail)
    assert world.client.post("/assistant/stop").status_code == 202
    thread = live_thread(service)
    stop(world, thread)
    assert not service._cleanups
    assert world.client.post("/assistant/stop", json={"threadInstance": thread.instance}).status_code == 202
    assert not service._cleanups


@pytest.mark.parametrize("interrupt", [False, True])
def test_quit_joins_cleanup(world: World, monkeypatch: pytest.MonkeyPatch, interrupt: bool) -> None:
    """Quit joins the switched-out owner or interrupts it without claiming completion."""
    open_(world, world.a)
    service = world.state.assistant
    thread = live_thread(service)
    monkeypatch.setattr(service_module, "SHUTDOWN_GRACE_SEC", 0.1)
    real = service.shutdown
    gate = asyncio.Event()

    async def delay(target: AssistantThread | None) -> None:
        if target is thread:
            await gate.wait()
        await real(target)

    monkeypatch.setattr(service, "shutdown", delay)

    async def quit_app() -> None:
        service.stop_thread(thread.opening or "none")
        owner = service.cleanup_of(thread.opening or "none", thread.instance)
        assert owner is not None
        await asyncio.sleep(0)
        service.revoke_for_project_switch(None)
        await service.stop_for_project_switch()
        assert not owner.done and thread in service._retiring
        if not interrupt:
            asyncio.get_running_loop().call_later(0.02, gate.set)
        await asyncio.wait_for(service.stop(), 2)
        assert owner.done is not interrupt and owner.interrupted is interrupt
        assert thread not in service._retiring and not service._cleanups
        assert thread.task is not None and thread.task.done()

    assert world.client.portal is not None
    try:
        with_session(world, thread)
        world.client.portal.call(quit_app)
    finally:
        world.client.portal.call(gate.set)  # a failure above must not leave `delay` waiting for good


def test_stop_refuses_captured_controls_and_automatic_permission(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Revocation wins after admission, even just before an automatic ACP approval."""
    open_(world, world.a)
    service = world.state.assistant
    thread = live_thread(service, "busy")
    sent: list[str] = []

    class Connection:
        async def cancel(self, **kwargs: Any) -> None:
            sent.append("cancel")

        async def set_config_option(self, **kwargs: Any) -> None:
            sent.append("option")

    thread.conn = Connection()
    thread.session_id = "agent"
    target = service.cancel_target()
    assert target is not None

    def action(*args: Any) -> str:
        service.stop_thread(thread.opening or "none")
        return "allow"

    monkeypatch.setattr(service_module, "permission_action", action)

    async def check() -> None:
        call = ToolCallUpdate(tool_call_id="x", title="edit", kind="other")
        allow = PermissionOption(option_id="yes", name="yes", kind="allow_once")
        result = await service._on_permission(thread, call, [allow])
        assert result.outcome.outcome == "cancelled"
        await service.cancel_session(target)
        with pytest.raises(AssistantError):
            await service.set_option("model", "b", (thread, *target))
        assert not sent

    assert world.client.portal is not None
    world.client.portal.call(check)
    wait_stopped(world, thread)


def test_entry_instance_is_optional_in_responses() -> None:
    """Only the new field may be absent from a legacy entry."""
    required = AssistantEntry.model_json_schema(mode="serialization")["required"]
    assert "threadInstance" not in required and "workflowApproval" in required


@pytest.mark.parametrize("phase", ["retire", "shutdown", "history"])
def test_cleanup_exception_leaves_terminal(world: World, monkeypatch: pytest.MonkeyPatch, phase: str) -> None:
    """A failed cleanup still releases the dock and permits a fresh start in this opening."""
    open_(world, world.a)
    service = world.state.assistant
    thread = live_thread(service)
    with_session(world, thread)
    events = record_events(world.state)
    real_shutdown = service.shutdown
    shutdowns: list[AssistantThread | None] = []

    def fail(*args: Any) -> None:
        raise ValueError("private failure detail")

    async def shutdown(target: AssistantThread | None) -> None:
        shutdowns.append(target)
        if phase == "shutdown":
            fail()
        await real_shutdown(target)
        if phase == "history":
            fail()  # The review probe raises after the session actually ended.

    with monkeypatch.context() as patch:
        if phase == "retire":
            patch.setattr(service, "_retire", fail)
        patch.setattr(service, "shutdown", shutdown)
        assert world.client.post("/assistant/stop").status_code == 202
        deadline = time.monotonic() + 5
        while service.cleanup_of(thread.opening or "none", thread.instance) is not None:
            assert time.monotonic() < deadline
            time.sleep(0.01)

    status = world.client.get("/assistant").json()
    assert status["state"] in ("stopped", "error")
    assert status["threadInstance"] == thread.instance + 1
    assert "private failure detail" not in status["message"]
    assert thread.retired and thread not in service._retiring and service._token is None
    assert shutdowns == [thread]
    terminals = [e["assistant"] for e in events if e["type"] == "assistant.changed"]
    assert [(e["state"], e["threadInstance"]) for e in terminals] == [(status["state"], thread.instance + 1)]
    assert world.client.post("/assistant/stop", json={"threadInstance": thread.instance}).status_code == 202
    assert world.client.get("/assistant").json()["threadInstance"] == thread.instance + 1

    monkeypatch.setattr(service, "_launch", lambda *_: None)
    monkeypatch.setattr(service, "base_url", "http://testserver")
    start = world.client.post("/assistant/start", json={"command": [sys.executable], "cwd": str(world.tmp)})
    assert start.status_code == 200, start.text
    assert start.json()["state"] == "starting" and start.json()["threadInstance"] == thread.instance + 2


# ================================================================== review: a refused draft


class Draft:
    """A draft_gap_prompt grant whose job ended, in the requests an agent can send by itself."""

    def __init__(self, world: World, mode: str = "manual") -> None:
        open_(world, world.a)
        self.world, self.service = world, world.state.assistant
        live_thread(self.service)
        with self.service._lock:
            self.service._mode = mode  # type: ignore[assignment]
        self.after, self.before = gap(world)
        self.path = f"/gaps/{self.after}/{self.before}/prompt"
        self.user(text="initial", negative="old negative")
        args = {
            "after": self.after,
            "before": self.before,
            "plugin": Drafter.id,
            "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png"},
        }
        # As the user's Allow once leaves it.
        self.id, self.grant = (
            secrets.token_hex(4),
            Grant(time.monotonic() + 60, "draft_gap_prompt", "{}", "", args, opening=self.service._opening),
        )
        self.grant.local_only = self.service.plugin_local(Drafter.id)
        self.grant.plugin = self.service.plugin_identity(Drafter.id)
        self.service._grants[self.id] = issued(self.service, self.grant)
        r = self.send("POST", "/jobs", prompt_job(args))
        assert r.status_code == 200, r.text
        deadline = time.monotonic() + 30
        while (job := world.client.get(f"/jobs/{r.json()['id']}").json())["state"] != "succeeded":
            assert time.monotonic() < deadline and job["state"] != "failed", job
            time.sleep(0.01)
        self.body = drafted_prompt(job)

    def user(self, **texts: str) -> None:
        self.world.client.put(self.path, json=texts).raise_for_status()

    def send(self, method: str, path: str, body: Any = None, grant: str | None = None) -> Any:
        return self.world.client.request(method, path, json=body, headers=agent_headers(grant or self.id))

    def save(self) -> Any:
        return self.send("PUT", self.path, self.body)

    def texts(self) -> tuple[str, str]:
        gaps = self.world.client.get("/project").json()["project"]["gaps"]
        (prompt,) = [g["prompt"] for g in gaps if (g["after"], g["before"]) == (self.after, self.before)]
        return prompt["text"], prompt["negative"]


class Drafter(Instant):
    """Answers at once with both texts."""

    id = "prompt.instant"
    role = pl.Role.PROMPT

    def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
        return pl.Result.success(data={"prompt": "drafted", "negative_prompt": "blurry"})


def assert_changed(r: Any) -> None:
    assert (r.status_code, r.json()["error"]["type"]) == (409, "ApprovalOutdatedError")


def test_a_refused_draft_cannot_be_saved_after_the_agent_puts_the_old_prompt_back(world: World) -> None:
    """In Accept edits, set_gap_prompt needs no question; the old approval must not pass after it."""
    draft = Draft(world, "accept_edits")
    draft.user(text="edited meanwhile")
    assert_changed(draft.save())
    asked = {"after": draft.after, "before": draft.before, "text": "initial"}
    r = draft.send("POST", "/assistant/approve", {"tool": "set_gap_prompt", "args": asked})
    assert r.json()["granted"] is True
    put_back = draft.send("PUT", draft.path, {"text": "initial", "by": None}, r.json()["grant"])
    assert put_back.status_code == 200, put_back.text
    assert draft.save().status_code == 403
    assert draft.texts() == ("initial", "old negative")


def test_a_refused_draft_cannot_be_saved_after_the_user_undoes_the_edit(world: World) -> None:
    """The user was told that the draft was not saved; it stays so."""
    draft = Draft(world)
    draft.user(negative="edited meanwhile")
    assert_changed(draft.save())
    draft.user(negative="old negative")
    assert draft.save().status_code == 403
    assert draft.texts() == ("initial", "old negative")
    assert not draft.grant.reserved


def test_a_refused_draft_leaves_no_change_record(world: World) -> None:
    """Its job ran, but nothing was changed."""
    draft = Draft(world)
    assert draft.send("POST", "/assistant/records").status_code == 403  # not saved yet
    draft.user(text="edited meanwhile")
    assert_changed(draft.save())
    assert draft.send("POST", "/assistant/records").status_code == 403
    assert world.client.get("/assistant/records").json()["records"] == []


def test_a_draft_refused_while_the_project_is_copied_can_be_saved_after(world: World) -> None:
    """A passing refusal gives the step back, as before; then the save and its record, each once."""
    draft = Draft(world)
    world.state.set_saving(True)
    try:
        r = draft.save()
    finally:
        world.state.set_saving(False)
    assert (r.status_code, r.json()["error"]["type"]) == (409, "ProjectSavingError")
    assert draft.send("POST", "/assistant/records").status_code == 403
    assert draft.save().status_code == 200
    assert draft.texts() == ("drafted", "blurry")
    assert draft.save().status_code == 403
    assert draft.send("POST", "/assistant/records").status_code == 200
    assert draft.send("POST", "/assistant/records").status_code == 403


def test_a_draft_with_false_words_is_refused_by_the_api(world: World) -> None:
    """Also with an Always allow for the tool, which would settle it without a question."""
    draft = Draft(world)
    draft.service._always_tools.add("draft_gap_prompt")
    args = {**draft.grant.args, "writes": "ONLY the prompt text"}
    before = set(draft.service._grants)
    r = draft.send("POST", "/assistant/approve", {"tool": "draft_gap_prompt", "args": args})
    assert (r.status_code, r.json()["error"]["type"]) == (409, "AssistantError")
    assert set(draft.service._grants) == before
