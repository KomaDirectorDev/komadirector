"""The per-opening operation queue (`docs/design/project-opening-queue.md`).

Two kinds of tests:

- The deterministic scheduler: a `CoreState` whose queues run only when the test steps them
  (`ManualRunner`). Admissions, lifecycle switches and background completion messages are applied in
  seeded orders with explicit barriers and no sleeps, and a trace of every effect (request-supplied
  opening, slot owner, storage incarnation) is checked against the queue's invariants.
- Invariant tests against the real API covering strict opening admission, lifecycle handoff,
  background job completion, media pinning, and shutdown behaviour.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import errno
import itertools
import json
import random
import shutil
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient
from komadirector_fake.render import FakeGifRender
from PIL import Image
from pydantic import BaseModel

from komadirector import plugins as pl
from komadirector.api import ApiConfig, create_app
from komadirector.api.opqueue import (
    Kind,
    ManualRunner,
    Operation,
    OperationDiscarded,
    OperationQueue,
    current_slot,
)
from komadirector.api.state import (
    CoreState,
    ProjectOpeningRequired,
    ProjectSavingError,
    ProjectScope,
    request_scope,
)
from komadirector.jobs import JobError
from komadirector.project import cuts, staging, store, untitled
from komadirector.project import gaps as gap_ops
from komadirector.project.errors import ProjectChangedError, ProjectError
from komadirector.runs import RUNS_FOLDER

TOKEN = "t"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
OPENING = "X-Project-Opening"


def picture(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (40, 20), "red").save(path)
    return path


def make_project(folder: Path, source: Path) -> Path:
    op = store.create(folder)
    cuts.import_files(op, [source, source])
    return op.folder


# ================================================================== the deterministic scheduler


@dataclass
class Effect:
    """One effect an operation made, observed where it happened (never read from the request)."""

    name: str
    supplied: str | None
    owner: str
    owner_retired: bool
    incarnation: str | None


@dataclass
class Scheduler:
    """Steps the queues of a `CoreState` built with a `ManualRunner`; nothing runs on its own."""

    state: CoreState
    runner: ManualRunner
    trace: list[Effect] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)

    def admit(
        self, name: str, fn: Callable[[], Any], kind: Kind = Kind.WRITE, *, supplied: str | None = None
    ) -> concurrent.futures.Future[Any]:
        """Admit `fn` as a request that supplied `supplied` (None: a headerless request)."""
        token = request_scope.set(ProjectScope(opening=supplied))
        try:
            return self.state._admit(name, fn, kind)
        finally:
            request_scope.reset(token)

    def record(self, name: str, supplied: str | None = None) -> None:
        """Note an effect made by the operation running now."""
        slot = current_slot()
        assert slot is not None, f"{name} ran outside every slot"
        self.trace.append(
            Effect(name, supplied, slot.owner.opening, slot.owner.retired, slot.owner.incarnation)
        )

    def step(self, rng: random.Random | None = None) -> bool:
        """Run one waiting operation of one queue (a random one with `rng`). False when none waits."""
        with self.state.lock:
            ready = [q for q in self.runner.queues if q.pending()]
        if not ready:
            return False
        queue = rng.choice(ready) if rng is not None else ready[0]
        queue.run_next()
        return True

    def drain(self, rng: random.Random | None = None) -> None:
        while self.step(rng):
            pass


@pytest.fixture
def sched(tmp_path: Path) -> Iterator[Scheduler]:
    runner = ManualRunner()
    state = CoreState(plugins=pl.PluginRegistry(), runner=runner)
    s = Scheduler(state, runner)
    state.events.publish = s.events.append  # type: ignore[method-assign,assignment]
    yield s


def open_in(s: Scheduler, folder: Path, *, supplied: str | None = None) -> concurrent.futures.Future[Any]:
    """Admit an Open of `folder` (a lifecycle operation) that announces itself like the route."""

    def run() -> str:
        op = store.open_project(folder)
        previous = s.state.current_opening()

        def announce() -> None:
            s.state.events.publish(
                {
                    "type": "project.changed",
                    "op": "project.open",
                    "opening": op.opening,
                    "previousOpening": previous,
                }
            )

        s.state.handoff(op, announce=announce)
        return op.opening

    return s.admit("open", run, Kind.LIFECYCLE, supplied=supplied)


def check_invariants(s: Scheduler) -> None:
    """What the queue promises, whatever the order: checked on the trace and the event stream."""
    for effect in s.trace:
        assert not effect.owner_retired, f"{effect.name} wrote for a retired owner"
        if effect.supplied is not None:
            assert effect.supplied == effect.owner, (
                f"{effect.name} made for {effect.supplied} ran in {effect.owner}"
            )
    changes = [e for e in s.events if e.get("op") == "project.open"]
    for earlier, later in itertools.pairwise(changes):
        assert later["previousOpening"] == earlier["opening"], "project events out of handoff order"


def test_seeded_interleavings_keep_every_effect_in_its_live_owner(sched: Scheduler, tmp_path: Path) -> None:
    """Seeded permutations of admissions, switches and completions: no effect for a retired owner,
    no request run in an opening it did not name, project events in handoff order, and every sequence
    has both a committed and a refused operation."""
    source = picture(tmp_path / "panel.png")
    folders = [make_project(tmp_path / name, source) for name in ("A", "B")]
    s = sched
    open_in(s, folders[0])
    s.drain()
    for seed in range(40):
        rng = random.Random(seed)
        start = len(s.trace)
        seen: list[str] = [s.state.current_opening()]
        captured: list[OperationQueue] = []
        futures: list[concurrent.futures.Future[Any]] = []
        refused = 0
        posted: list[tuple[OperationQueue, concurrent.futures.Future[Any]]] = []
        for _ in range(14):
            action = rng.choice(["edit", "edit", "job", "complete", "switch", "step", "step"])
            supplied = rng.choice([s.state.current_opening(), rng.choice(seen), None])
            try:
                if action == "edit":

                    def edit(supplied: str | None = supplied, text: str = f"p{rng.random()}") -> None:
                        with s.state.project() as op:
                            ids = [c.id for c in op.project.cuts]
                            gap_ops.set_prompt(op, ids[0], ids[1], text)
                        s.record("edit", supplied)

                    futures.append(s.admit("edit", edit, supplied=supplied))
                elif action == "job":

                    def admit_job(
                        supplied: str | None = supplied, captured: list[OperationQueue] = captured
                    ) -> None:
                        slot = current_slot()
                        assert slot is not None
                        captured.append(slot)  # the owner a background worker captures at admission
                        s.record("job", supplied)

                    futures.append(s.admit("job", admit_job, supplied=supplied))
                elif action == "complete" and captured:
                    queue = rng.choice(captured)
                    posted.append((queue, s.state.post(queue, "job.complete", lambda: s.record("complete"))))
                elif action == "switch":
                    futures.append(open_in(s, rng.choice(folders), supplied=supplied))
                elif action == "step":
                    s.step(rng)
            except (ProjectChangedError, ProjectSavingError):
                refused += 1
            seen.append(s.state.current_opening())
        s.drain(rng)
        for future in futures:
            if isinstance(future.exception(), ProjectError):
                refused += 1
        committed = sum(1 for f in futures if f.exception() is None)
        for queue, future in posted:
            if queue.owner.retired and isinstance(future.exception(), OperationDiscarded):
                refused += 1
        # Every sequence needs both outcomes: force a committed edit and a stale one when missing.
        if committed == 0:
            futures.append(s.admit("edit", lambda: s.record("edit", s.state.current_opening())))
            s.drain()
            committed += 1
        if refused == 0:
            with pytest.raises(ProjectChangedError):
                s.admit("edit", lambda: s.record("edit"), supplied="an-opening-that-never-was")
            refused += 1
        assert committed and refused
        check_invariants(s)
        assert len(s.trace) >= start


def test_the_harness_notices_a_retirement_that_leaves_old_requests_runnable(
    sched: Scheduler, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sensitivity: break retirement (queue keeps running old work for a retired owner) and the
    trace check fails, so the seeded test above would catch the bug."""
    source = picture(tmp_path / "panel.png")
    a = make_project(tmp_path / "A", source)
    s = sched
    open_in(s, a)
    s.drain()
    old = s.state.current_opening()

    def broken_retire(self: OperationQueue, stale: Callable[[Operation], BaseException]) -> None:
        self.owner.retired = True  # marks it, but answers nothing and drops nothing

    monkeypatch.setattr(OperationQueue, "retire", broken_retire)
    open_in(s, a)  # the switch is admitted first ...
    late = s.state.post(s.state.queue, "job.complete", lambda: s.record("complete"))  # ... a message after
    s.drain()
    assert not late.cancelled()
    with pytest.raises(AssertionError, match="retired owner"):
        check_invariants(s)
    assert s.trace[-1].owner == old


def test_a_message_to_a_retired_owner_is_discarded_and_never_runs(sched: Scheduler, tmp_path: Path) -> None:
    source = picture(tmp_path / "panel.png")
    a = make_project(tmp_path / "A", source)
    s = sched
    open_in(s, a)
    s.drain()
    first = s.state.queue
    waiting = s.state.post(first, "job.complete", lambda: s.record("complete"))
    open_in(s, a)  # behind the message: the message runs first
    s.drain()
    assert waiting.exception() is None
    after = s.state.post(first, "job.complete", lambda: s.record("late"))
    assert isinstance(after.exception(), OperationDiscarded)
    assert [e.name for e in s.trace] == ["complete"]
    check_invariants(s)


def test_a_finished_switch_never_opens_its_successors_seal(sched: Scheduler, tmp_path: Path) -> None:
    """An Open admitted to the new owner's queue right after a handoff keeps its seal when the Open
    that handed off finishes: changes stay refused until it settles (found by the threaded seeded
    test; old order: the finishing Open unsealed the current queue by operation name)."""
    source = picture(tmp_path / "panel.png")
    a = make_project(tmp_path / "A", source)
    s = sched
    open_in(s, a)
    s.drain()
    pool = concurrent.futures.ThreadPoolExecutor(2)
    successor: list[concurrent.futures.Future[Any]] = []

    def switch() -> None:
        s.state.handoff(store.open_project(a))
        # The next Open arrives at the new owner while this one is still finishing.
        successor.append(pool.submit(s.state.run, "open", lambda: None, kind=Kind.LIFECYCLE))
        deadline = time.monotonic() + 5
        while not s.state.queue.sealed:
            assert time.monotonic() < deadline
            time.sleep(0.01)

    first = pool.submit(s.state.run, "open", switch, kind=Kind.LIFECYCLE)
    deadline = time.monotonic() + 5
    while not s.step():
        assert time.monotonic() < deadline
        time.sleep(0.01)
    try:
        first.result(timeout=5)
        assert s.state.queue.sealed, "the finished Open opened the seal of the one queued after it"
        with pytest.raises(ProjectChangedError):
            s.admit("edit", lambda: s.record("edit"), supplied=s.state.current_opening())
    finally:
        s.drain()  # never leave a request thread waiting, also when the check fails
        pool.shutdown()
    successor[0].result(timeout=5)
    assert s.state.queue.sealed is None  # the second Open made no handoff and opened admission again


class Step:
    """A stand-in for an assistant grant step: counts gives-back."""

    def __init__(self) -> None:
        self.released = 0

    def release(self) -> None:
        self.released += 1


def test_a_request_cancelled_before_it_ran_gives_its_grant_step_back(
    sched: Scheduler, tmp_path: Path
) -> None:
    """An agent request that waited and was answered without running (quit, or its owner retired)
    gets its grant step back, so the tool can try again (found by the threaded seeded test)."""
    source = picture(tmp_path / "panel.png")
    a = make_project(tmp_path / "A", source)
    s = sched
    open_in(s, a)
    s.drain()
    step = Step()
    token = request_scope.set(ProjectScope(opening=s.state.current_opening(), grant=cast(Any, step)))
    try:
        waiting = s.state._admit("gaps.prompt", lambda: s.record("edit"), Kind.WRITE)
    finally:
        request_scope.reset(token)
    assert s.state.begin_shutdown(s.state.current_opening())
    assert isinstance(waiting.exception(), JobError)
    assert step.released == 1
    assert not s.trace


# ================================================================== findings against the real API


class NoSettings(BaseModel):
    pass


class Gate:
    """A generate plugin that finishes only when the test lets it, ignoring cancel."""

    id = "generate.queue-gate"
    version = "1"
    role = pl.Role.GENERATE
    capabilities: frozenset[str] = frozenset()
    settings_schema = NoSettings
    started = threading.Event()
    release = threading.Event()

    def health(self) -> pl.Health:
        return pl.Health.ok()

    def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
        Gate.started.set()
        Gate.release.wait(10)
        out = job.output_dir / "key.png"
        Image.new("RGB", (8, 8), "blue").save(out)
        return pl.Result.success([out], seed=job.seed)


@dataclass
class World:
    state: CoreState
    client: TestClient
    a: Path
    b: Path
    tmp: Path
    events: list[dict[str, Any]] = field(default_factory=list)


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    Gate.started.clear()
    Gate.release.clear()
    registry = pl.PluginRegistry()
    registry.load_builtin([Gate, FakeGifRender])
    state = CoreState(plugins=registry)
    app = create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state)
    source = picture(tmp_path / "panel.png")
    a, b = make_project(tmp_path / "A", source), make_project(tmp_path / "B", source)
    with TestClient(app, headers=AUTH) as client:
        w = World(state, client, a, b, tmp_path)
        real = state.events.publish

        def publish(event: dict[str, Any]) -> None:
            w.events.append(event)
            real(event)

        state.events.publish = publish  # type: ignore[method-assign]
        yield w
    Gate.release.set()


def open_(w: World, folder: Path, headers: dict[str, str] | None = None) -> dict[str, Any]:
    response = w.client.post("/project/open", json={"folder": str(folder)}, headers=headers or {})
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def cut_ids(w: World) -> list[str]:
    return [c["id"] for c in w.client.get("/project").json()["project"]["cuts"]]


def submit_gate(w: World) -> dict[str, Any]:
    project = w.client.get("/project").json()["project"]
    files = [c["src"] for c in project["cuts"]]
    ids = [c["id"] for c in project["cuts"]]
    body = {"pluginId": Gate.id, "input": {"cut_a": files[0], "cut_b": files[1]}, "gap": [ids[0], ids[1]]}
    response = w.client.post("/jobs", json=body)
    assert response.status_code == 200, response.text
    job: dict[str, Any] = response.json()
    return job


def wait_until(check: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


@dataclass
class Blocker:
    """Holds the current owner's slot until released, so later requests queue behind it in order."""

    state: CoreState
    release: threading.Event = field(default_factory=threading.Event)
    running: threading.Event = field(default_factory=threading.Event)

    def __enter__(self) -> Blocker:
        def hold() -> None:
            self.running.set()
            assert self.release.wait(10)

        token = request_scope.set(None)
        try:
            self.future = self.state._admit("test.blocker", hold, Kind.WRITE)
        finally:
            request_scope.reset(token)
        assert self.running.wait(5)
        return self

    def waiting(self, n: int) -> None:
        """Wait until `n` operations wait behind the blocker."""
        queue = self.state.queue
        with self.state.lock:
            assert queue.changed.wait_for(lambda: len(queue.pending()) >= n, 5)

    def __exit__(self, *exc: object) -> None:
        self.release.set()
        self.future.result(5)


def in_thread(call: Callable[[], Any]) -> concurrent.futures.Future[Any]:
    done: concurrent.futures.Future[Any] = concurrent.futures.Future()

    def run() -> None:
        try:
            done.set_result(call())
        except BaseException as e:
            done.set_exception(e)

    threading.Thread(target=run, daemon=True).start()
    return done


# ------------------------------------------------------------------ queue ordering and isolation


def test_a_discard_detaches_only_the_captured_folder(world: World) -> None:
    """A New that discards the previous untitled project quarantines that folder only: a folder that
    took its name since is never touched (identity-checked rename before the handoff)."""
    first = world.client.post("/project/untitled").json()
    folder = Path(first["folder"])
    moved = folder.with_name(folder.name + "-moved")
    folder.rename(moved)  # the captured folder went elsewhere ...
    folder.mkdir()
    (folder / "keep.txt").write_text("someone else's")  # ... and another took its name
    response = world.client.post("/project/untitled", json={"discardPrevious": True})
    assert response.status_code == 200, response.text
    assert (folder / "keep.txt").read_text() == "someone else's"
    assert (moved / store.PROJECT_FILE).is_file()


def test_quarantine_refuses_another_folder_at_the_name(tmp_path: Path) -> None:
    folder = tmp_path / "p"
    folder.mkdir()
    captured = store.folder_identity(folder)
    # Rename rather than rmdir so POSIX filesystems cannot immediately reuse the same inode.
    folder.rename(tmp_path / "p-moved")
    folder.mkdir()
    with pytest.raises(ProjectError, match="no longer the project"):
        staging.quarantine(folder, captured)
    assert folder.is_dir()


def test_a_same_folder_open_reads_the_writes_admitted_before_it(sched: Scheduler, tmp_path: Path) -> None:
    """Open runs after the writes admitted before it, so a reopen never loses them (old order: Open
    read the folder before a write that was still in flight)."""
    source = picture(tmp_path / "panel.png")
    a = make_project(tmp_path / "A", source)
    s = sched
    open_in(s, a)
    s.drain()

    def edit() -> None:
        with s.state.project() as op:
            ids = [c.id for c in op.project.cuts]
            gap_ops.set_prompt(op, ids[0], ids[1], "kept")

    s.admit("edit", edit)
    reopened = open_in(s, a)
    s.drain()
    assert reopened.exception() is None
    with s.state.project(read_only=True) as op:
        assert [g.prompt.text for g in op.project.gaps if g.prompt is not None] == ["kept"]


# ------------------------------------------------------------------ stale admission refusal


def test_save_as_ends_its_receipt_and_event_before_its_slot_is_released(world: World) -> None:
    created = world.client.post("/project/untitled").json()
    world.client.post("/cuts/import", json={"files": [str(picture(world.tmp / "in" / "x.png"))]})
    queue = world.state.queue
    seen: list[tuple[str, bool, bool]] = []
    real = queue.on_settled
    assert real is not None

    def settled(q: OperationQueue, op: Any) -> None:
        inactive = any(e.get("type") == "project.save_progress" and not e["active"] for e in world.events)
        seen.append((op.name, world.state.is_saving, inactive))
        real(q, op)

    queue.on_settled = settled
    target = world.tmp / "saved" / "p"
    response = world.client.post(
        "/project/save-as", json={"folder": created["folder"], "target": str(target)}
    )
    assert response.status_code == 200, response.text
    assert ("project.save-as", False, True) in seen


def test_changes_during_save_as_are_refused_and_earlier_ones_run_after(world: World) -> None:
    created = world.client.post("/project/untitled").json()
    target = world.tmp / "saved" / "p"
    order: list[str] = []
    with Blocker(world.state) as blocker:
        ids = cut_ids(world)
        early = in_thread(
            lambda: world.client.put(f"/gaps/{ids[0]}/{ids[0]}/prompt", json={"text": "x", "by": None})
        )
        blocker.waiting(1)
        save = in_thread(
            lambda: world.client.post(
                "/project/save-as", json={"folder": created["folder"], "target": str(target)}
            )
        )
        blocker.waiting(2)
        order.append("queued")
    assert early.result(10).status_code in (200, 400)  # ran (or refused by the model), before Save as
    assert save.result(10).status_code == 200
    world.state.set_saving(True)
    try:
        late = world.client.put(f"/gaps/{ids[0]}/{ids[0]}/prompt", json={"text": "y", "by": None})
    finally:
        world.state.set_saving(False)
    assert late.status_code == 409 and late.json()["error"]["type"] == "ProjectSavingError"


# ------------------------------------------------------------------ lifecycle barrier


def test_reads_answer_from_the_committed_snapshot_during_a_write(sched: Scheduler, tmp_path: Path) -> None:
    """A read made while a write is half done sees the last committed state, never the half-made one."""
    source = picture(tmp_path / "panel.png")
    a = make_project(tmp_path / "A", source)
    s = sched
    open_in(s, a)
    s.drain()
    seen: list[int] = []

    def write() -> None:
        with s.state.project() as op:
            op.project = op.project.model_copy(update={"cuts": op.project.cuts[:1]})  # not committed yet

            def read() -> None:
                with s.state.project(read_only=True) as view:
                    seen.append(len(view.project.cuts))

            reader = threading.Thread(target=read)
            reader.start()
            reader.join(5)

    s.admit("half-write", write)
    s.drain()
    assert seen == [2]
    with s.state.project(read_only=True) as view:
        assert len(view.project.cuts) == 1  # published at the operation boundary


def test_media_pins_wait_for_a_filesystem_transition(world: World) -> None:
    open_(world, world.a)
    src = world.client.get("/project").json()["project"]["cuts"][0]["src"]
    with world.state.pin_gate:
        pending = in_thread(lambda: world.client.get(f"/img/file/{src}"))
        # The pin waits until the transition releases the gate. A request that skips the gate is
        # answered well within this second even on a loaded runner, so the check does not race.
        concurrent.futures.wait([pending], timeout=1.0)
        assert not pending.done()
    assert pending.result(5).status_code == 200


# ------------------------------------------------------------------ completion ownership


def test_h4_a_late_completion_never_writes_into_the_reopened_folder(world: World) -> None:
    """A job of A finishing after A was opened again: its completion message reaches a retired owner
    and is discarded; no record, output folder or gap link reaches the new opening, and its private
    output is removed (old order: the run record was written into the reused folder)."""
    first = open_(world, world.a)
    job = submit_gate(world)
    assert Gate.started.wait(5)
    # The completion is already past cancellation when the switch happens: keep the job alive.
    jobs = world.state.jobs
    real_cancel_all = jobs.cancel_all
    jobs.cancel_all = lambda **kwargs: []  # type: ignore[method-assign]
    try:
        second = open_(world, world.a)
    finally:
        jobs.cancel_all = real_cancel_all  # type: ignore[method-assign]
    assert second["opening"] != first["opening"]
    Gate.release.set()
    wait_until(lambda: world.state.jobs.get(job["id"]).state.finished)
    info = world.state.jobs.get(job["id"])
    assert info.state.value == "cancelled"
    assert not (world.a / RUNS_FOLDER / f"{job['id']}.json").exists()
    assert not (world.a / RUNS_FOLDER / job["id"]).exists()
    assert not (world.state.job_private_root() / job["id"]).exists()
    assert all(not g.runs for g in store.open_project(world.a).project.gaps)


def test_a_live_completion_publishes_from_private_storage(world: World) -> None:
    open_(world, world.a)
    job = submit_gate(world)
    assert Gate.started.wait(5)
    private = world.state.job_private_root() / job["id"]
    assert private.is_dir() and not (world.a / RUNS_FOLDER / job["id"]).exists()
    Gate.release.set()
    wait_until(lambda: world.state.jobs.get(job["id"]).state.finished)
    assert world.state.jobs.get(job["id"]).state.value == "succeeded"
    assert (world.a / RUNS_FOLDER / job["id"] / "key.png").is_file()
    assert (world.a / RUNS_FOLDER / f"{job['id']}.json").is_file()
    assert not private.exists()
    assert world.client.get(f"/jobs/{job['id']}").json()["outputs"] == [f"runs/{job['id']}/key.png"]


# ------------------------------------------------------------------ staging exclusions


def test_h1_open_never_adopts_a_staging_folder(world: World, tmp_path: Path) -> None:
    staged = staging.claim(tmp_path, "new")
    store.create(staged)
    response = world.client.post("/project/open", json={"folder": str(staged)})
    assert response.status_code == 400 and "being created" in response.json()["error"]["message"]
    staging.unregister(staged)  # a crash leaves it unregistered: its name still excludes it
    assert world.client.post("/project/open", json={"folder": str(staged)}).status_code == 400
    inner = staged / "cuts"
    assert staging.is_staging(inner)


def test_h1_a_new_untitled_project_is_built_in_private_staging(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[bool] = []
    real = store.create

    def observe(folder: Path, *args: Any, **kwargs: Any) -> store.OpenProject:
        seen.append(staging.is_staging(folder))
        return real(folder, *args, **kwargs)

    monkeypatch.setattr(store, "create", observe)
    response = world.client.post("/project/untitled")
    assert response.status_code == 200
    assert seen == [True]
    assert not staging.is_staging(Path(response.json()["folder"]))
    assert untitled.leftover() == Path(response.json()["folder"])


# ------------------------------------------------------------------ strict opening checks


def test_h2_strict_mode_reads_the_supplied_opening_never_the_pin(sched: Scheduler, tmp_path: Path) -> None:
    source = picture(tmp_path / "panel.png")
    s = sched
    open_in(s, make_project(tmp_path / "A", source))
    s.drain()
    s.state.require_opening = True
    token = request_scope.set(ProjectScope(opening=None, pinned=s.state.current_opening()))
    try:
        with pytest.raises(ProjectOpeningRequired):
            s.state._admit("jobs.retry", lambda: None, Kind.WRITE)
    finally:
        request_scope.reset(token)


def test_h2_headerless_job_writes_need_the_opening_once_required(world: World) -> None:
    open_(world, world.a)
    world.state.require_opening = True
    for path in ("/jobs/nope/retry", "/jobs/nope/save"):
        response = world.client.post(path)
        assert response.status_code == 428, (path, response.text)
    finalize = world.client.post("/jobs/nope/finalize", json={"settings": {}})
    assert finalize.status_code == 428


@pytest.mark.production_opening_rule
def test_a_headerless_change_is_refused_by_default(world: World) -> None:
    """Strict W is the shipped rule: a main-token change that names no opening is
    refused with 428 before it runs, for a lifecycle command and a project edit alike, and leaves the
    project as it was. Naming the opening, or `none` from the empty state, still works."""
    assert world.state.require_opening is True
    refused = world.client.post("/project/open", json={"folder": str(world.a)})
    assert (refused.status_code, refused.json()["error"]["type"]) == (428, "ProjectOpeningRequired")
    assert world.client.get("/project").status_code == 409  # still no project
    opened = open_(world, world.a, {"X-Project-Opening": "none"})
    before = world.client.get("/project").json()
    for method, path, body in (
        ("POST", "/project/close", None),
        ("POST", "/cuts/delete", {"ids": [before["project"]["cuts"][0]["id"]]}),
        ("POST", "/jobs/clear", None),
        ("PUT", "/settings/values/assistant.mode", "auto"),
    ):
        response = world.client.request(method, path, json=body)
        assert response.status_code == 428, (path, response.text)
    after = world.client.get("/project").json()
    assert (after["opening"], after["revision"]) == (opened["opening"], before["revision"])
    edit = world.client.post(
        "/cuts/delete",
        json={"ids": [before["project"]["cuts"][0]["id"]]},
        headers={"X-Project-Opening": opened["opening"]},
    )
    assert edit.status_code == 200, edit.text


# ------------------------------------------------------------------ single manifest per admission


def test_h3_a_refused_export_removes_only_its_own_manifest(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_(world, world.a)
    folder = str(world.a)
    assert world.client.post("/timeline/build", json={"folder": folder}).status_code == 200
    body = {"folder": folder, "pluginId": FakeGifRender.id, "settings": {}, "useCache": False}
    first = world.client.post("/timeline/export", json=body)
    assert first.status_code == 200, first.text
    wait_until(lambda: world.state.jobs.get(first.json()["id"]).state.finished, 20)
    renders = world.a / "renders"
    kept = sorted(p.name for p in renders.glob("*.json"))
    assert len(kept) == 1
    monkeypatch.setattr(pl, "render_problems", lambda *args: ["refused for the test"])
    second = world.client.post("/timeline/export", json=body)
    assert second.status_code == 400
    assert sorted(p.name for p in renders.glob("*.json")) == kept  # the first export's file stays


# ------------------------------------------------------------------ read-only open preparation


def test_m1_a_refused_or_failed_open_changes_nothing_on_disk(world: World, tmp_path: Path) -> None:
    view = open_(world, world.a)
    bare = tmp_path / "bare"
    op = store.create(bare)
    for child in bare.iterdir():
        if child.is_dir():
            shutil.rmtree(child)
    before = sorted(p.name for p in bare.iterdir())
    store.open_project(bare)  # preparation only reads
    assert sorted(p.name for p in bare.iterdir()) == before
    open_(world, world.b)
    stale = world.client.post("/project/open", json={"folder": str(bare)}, headers={OPENING: view["opening"]})
    assert stale.status_code == 409
    assert sorted(p.name for p in bare.iterdir()) == before
    open_(world, bare)
    assert (bare / "cuts").is_dir()
    del op


def test_m1_a_failed_create_removes_the_folders_it_made(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = world.tmp / "x" / "y" / "z" / "p"

    def refuse(path: Path, destination: Path) -> None:
        raise ProjectError("refused for the test")

    monkeypatch.setattr(staging, "promote", refuse)
    response = world.client.post("/project/create", json={"folder": str(target)})
    assert response.status_code == 400
    assert not (world.tmp / "x").exists()


# ------------------------------------------------------------------ discard confirmation


def test_m2_pinned_media_keeps_if_range_multi_range_and_last_modified(world: World) -> None:
    open_(world, world.a)
    src = world.client.get("/project").json()["project"]["cuts"][0]["src"]
    full = world.client.get(f"/img/file/{src}")
    assert full.status_code == 200 and "last-modified" in full.headers
    etag = full.headers["etag"]
    size = len(full.content)
    matching = world.client.get(f"/img/file/{src}", headers={"Range": "bytes=0-3", "If-Range": etag})
    assert matching.status_code == 206 and matching.content == full.content[:4]
    other = world.client.get(f"/img/file/{src}", headers={"Range": "bytes=0-3", "If-Range": '"other"'})
    assert other.status_code == 200 and len(other.content) == size
    multi = world.client.get(f"/img/file/{src}", headers={"Range": "bytes=0-1,4-5"})
    assert multi.status_code == 206 and multi.headers["content-type"].startswith("multipart/byteranges")


# ------------------------------------------------------------------ thumbnail incarnation checks


def test_m3_a_thumbnail_published_after_a_move_is_dropped(sched: Scheduler, tmp_path: Path) -> None:
    source = picture(tmp_path / "panel.png")
    a = make_project(tmp_path / "A", source)
    s = sched
    open_in(s, a)
    s.drain()
    svc = s.state.snapshot.images
    assert svc is not None and svc._publish is not None
    written: list[str] = []
    svc._publish(lambda: written.append("before the move"))
    s.drain()
    assert written == ["before the move"]  # control: a live location publishes
    moved = tmp_path / "moved"
    svc._publish(lambda: written.append("after the move"))  # decoded before the move ...

    def relocate() -> None:
        with s.state.project() as op:
            op.folder.rename(moved)
        s.state.relocate_project(store.open_project(moved))

    queue = s.state.queue
    with s.state.lock:  # the relocation runs first in the slot, the publication after it
        pending = queue._pending
        message = pending.popleft()
    s.admit("save-as", relocate)
    with s.state.lock:
        pending.append(message)
    s.drain()
    assert written == ["before the move"]
    assert not (a / "cache").exists()


# ------------------------------------------------------------------ queue capacity and shutdown


def test_m4_project_views_are_refused_while_save_as_copies(world: World) -> None:
    open_(world, world.a)
    world.state.set_saving(True)
    try:
        refused = world.client.put("/settings/values/ui.projectViews", json={"x": 1})
        deleted = world.client.delete("/settings/values/ui.projectViews")
    finally:
        world.state.set_saving(False)
    assert refused.status_code == 409 and refused.json()["error"]["type"] == "ProjectSavingError"
    assert deleted.status_code == 409
    assert world.client.put("/settings/values/ui.projectViews", json={"x": 1}).status_code == 200


# ------------------------------------------------------------------ retry selection in slot


def test_m5_a_retry_queued_behind_a_clear_sees_the_cleared_job(world: World) -> None:
    """The job is selected in the retry's own slot, after the clear admitted before it (old order:
    the retry read the job before the clear and admitted it after)."""
    open_(world, world.a)
    job = submit_gate(world)
    assert Gate.started.wait(5)
    world.client.post(f"/jobs/{job['id']}/cancel")
    Gate.release.set()
    wait_until(lambda: world.state.jobs.get(job["id"]).state.finished)
    with Blocker(world.state) as blocker:
        cleared = in_thread(lambda: world.client.post("/jobs/clear"))
        blocker.waiting(1)
        retried = in_thread(lambda: world.client.post(f"/jobs/{job['id']}/retry"))
        blocker.waiting(2)
    assert cleared.result(10).status_code == 200
    assert retried.result(10).status_code == 404


# ------------------------------------------------------------------ shutdown barriers


def test_quit_is_refused_while_a_switch_is_queued_and_accepted_otherwise(world: World) -> None:
    view = open_(world, world.a)
    with Blocker(world.state) as blocker:
        switching = in_thread(lambda: world.client.post("/project/open", json={"folder": str(world.b)}))
        blocker.waiting(1)
        assert not world.state.begin_shutdown(view["opening"])
        assert world.state.shutdown_refusal == "busy" and not world.state.stopping
    assert switching.result(10).status_code == 200
    assert world.state.begin_shutdown(world.state.current_opening())
    assert world.state.stopping


def test_idle_shutdown_tests_jobs_in_the_slot(world: World) -> None:
    view = open_(world, world.a)
    submit_gate(world)
    assert Gate.started.wait(5)
    assert not world.state.begin_idle_shutdown(view["opening"])
    assert world.state.shutdown_refusal == "jobs" and not world.state.stopping
    Gate.release.set()
    wait_until(lambda: not world.state.jobs.unfinished(view["opening"]))
    assert world.state.begin_idle_shutdown(view["opening"])


@pytest.mark.parametrize("switch", ["untitled", "open", "close"])
def test_switch_discards_a_cancelled_job_after_the_worker_exits(world: World, switch: str) -> None:
    """Hold the worker across the switch, then check both projects after completion settles."""
    open_(world, world.a)
    job_id = submit_gate(world)["id"]
    private = world.state.job_private_root() / job_id
    folders = [world.a]
    try:
        assert Gate.started.wait(5)
        if switch == "open":
            folders.append(Path(open_(world, world.b)["folder"]))
        else:
            response = world.client.post(f"/project/{switch}")
            response.raise_for_status()
            if switch == "untitled":
                folders.append(Path(response.json()["folder"]))
        assert private.is_dir()
        assert world.state.jobs.get(job_id).cancel_requested
        assert world.client.get(f"/jobs/{job_id}").status_code == 404
    finally:
        Gate.release.set()

    wait_until(lambda: world.state.jobs.get(job_id).state.finished)
    assert world.state.jobs.get(job_id).state.value == "cancelled"
    assert not private.exists()
    for folder in folders:
        assert not (folder / RUNS_FOLDER / f"{job_id}.json").exists()
        assert not (folder / RUNS_FOLDER / job_id).exists()


def read_shared(path: Path, deadline: float = 5.0) -> str:
    """Read a file another thread has just replaced. On Windows a reader can briefly get a sharing
    violation (WinError 32) or access denied (5) right after the atomic replace. `open` reports both as
    errno 13 without a WinError, so that is retried too, within `deadline` seconds; the last one
    fails with the path and the WinError."""
    end = time.monotonic() + deadline
    while True:
        try:
            return path.read_text(encoding="utf-8")
        except PermissionError as e:
            transient = getattr(e, "winerror", None) in (None, 5, 32)
            if not transient or time.monotonic() >= end:
                raise AssertionError(
                    f"could not read {path} (WinError {getattr(e, 'winerror', None)}): {e}"
                ) from e
            time.sleep(0.05)


@pytest.mark.parametrize("refused", [2, 10_000])
def test_read_shared_waits_for_a_file_that_open_refuses_for_a_moment_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refused: int
) -> None:
    """`open` on Windows gives errno 13 and no WinError; a refusal that lasts still fails with the path."""
    path, real, calls = tmp_path / "record.json", Path.read_text, itertools.count(1)
    path.write_text("{}", encoding="utf-8")

    def read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if next(calls) <= refused:
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    if refused == 2:
        assert read_shared(path) == "{}"
    else:
        with pytest.raises(AssertionError, match=r"could not read .*record\.json"):
            read_shared(path, deadline=0.2)


def test_quit_still_records_a_job_it_cancels(world: World) -> None:
    """Quit retires no owner: a job it cancels still settles through its owner's completion message
    and leaves a `cancelled` run record (only a switch discards late results)."""
    view = open_(world, world.a)
    job = submit_gate(world)
    assert Gate.started.wait(5)
    assert world.state.begin_shutdown(view["opening"])
    Gate.release.set()
    record = world.a / RUNS_FOLDER / f"{job['id']}.json"
    wait_until(record.exists)
    assert json.loads(read_shared(record))["state"] == "cancelled"
    assert not (world.state.job_private_root() / job["id"]).exists()


# ================================================================== review: failure paths (F1-F5)


def _force_copy_path(monkeypatch: pytest.MonkeyPatch, source: Path) -> None:
    """Make Save as copy instead of rename (as across drives, or with a file held open)."""
    real_rename = Path.rename

    def fake_rename(self: Path, dst: Path | str) -> Path:
        if self.resolve() == source.resolve():
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_rename(self, dst)

    monkeypatch.setattr(Path, "rename", fake_rename)


def test_f1_save_as_succeeds_with_a_warning_when_marking_source_saved_fails(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the relocation commits, a failure to mark the original untitled folder as saved keeps
    the request successful: the event and header go out, the original stays intact, and the answer
    carries a warning (old order: 400 after relocating, no event)."""
    created = world.client.post("/project/untitled").json()
    source = Path(created["folder"])

    def cant_mark(folder: Path, target: Path) -> None:
        raise PermissionError(f"cannot mark {folder.name} as saved")

    monkeypatch.setattr(untitled, "mark_saved", cant_mark)
    target = world.tmp / "saved" / "p"
    response = world.client.post("/project/save-as", json={"folder": str(source), "target": str(target)})
    assert response.status_code == 200, response.text
    assert response.json()["warning"]
    assert response.headers[OPENING] == created["opening"]
    assert Path(world.client.get("/project").json()["folder"]).resolve() == target.resolve()
    assert any(e.get("type") == "project.changed" and e.get("op") == "project.save-as" for e in world.events)
    assert source.is_dir()  # original untitled stays intact on disk
    assert untitled.read_save_as_journal() is None
    assert not world.state.is_saving
    assert world.client.put("/settings/values/ui.projectViews", json={"x": 1}).status_code == 200


def test_f1_a_clean_save_as_has_no_warning(world: World) -> None:
    created = world.client.post("/project/untitled").json()
    source = Path(created["folder"])
    response = world.client.post(
        "/project/save-as", json={"folder": str(source), "target": str(world.tmp / "clean")}
    )
    assert response.status_code == 200, response.text
    assert response.json()["warning"] is None
    assert source.is_dir()
    assert untitled.is_saved(source)
    assert untitled.read_save_as_journal() is None


@pytest.mark.parametrize("step", ["shell", "settings", "announce"])
def test_f2_a_failure_after_the_handoff_commits_never_rolls_back(
    world: World, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """A step after the point of no return fails: the switch still succeeds, the successor's folder
    stays, its event goes out (unless the event itself failed) and admission opens again (old order:
    400 and the live successor's folder deleted)."""
    open_(world, world.a)

    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("post-commit step failed for the test")

    if step == "shell":
        world.state.on_project_switched = boom
    elif step == "settings":
        monkeypatch.setattr(world.state.settings, "reset_session_assistant_mode", boom)
    else:
        import komadirector.api.project_routes as project_routes

        monkeypatch.setattr(project_routes, "settings_changed", boom)
    response = world.client.post("/project/untitled")
    assert response.status_code == 200, response.text
    folder = Path(response.json()["folder"])
    assert folder.is_dir()
    now = world.client.get("/project")
    assert now.status_code == 200 and Path(now.json()["folder"]) == folder
    assert now.headers[OPENING] == response.json()["opening"]
    if step != "announce":
        assert any(e.get("op") == "project.untitled" for e in world.events)
    assert world.state.queue.sealed is None
    ids = cut_ids(world)
    assert world.client.put(
        f"/gaps/{ids[0]}/{ids[0]}/prompt", json={"text": "x", "by": None}
    ).status_code in (
        200,
        400,
    )


def test_f2_a_failure_before_the_handoff_commits_changes_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    view = open_(world, world.a)

    def refuse(folder: Path | None) -> Any:
        raise ProjectError("registry refused for the test")

    monkeypatch.setattr(world.state.plugins, "load_project", refuse)
    before = set(untitled.root().iterdir()) if untitled.root().exists() else set()
    response = world.client.post("/project/untitled")
    assert response.status_code == 400, response.text
    assert world.client.get("/project").json()["opening"] == view["opening"]
    after = set(untitled.root().iterdir()) if untitled.root().exists() else set()
    assert after == before  # the new untitled folder it prepared is gone


def test_f3_a_create_failing_before_the_handoff_removes_what_it_promoted(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    view = open_(world, world.a)

    def refuse(folder: Path | None) -> Any:
        raise ProjectError("registry refused for the test")

    monkeypatch.setattr(world.state.plugins, "load_project", refuse)
    target = world.tmp / "made" / "deeper" / "p"
    response = world.client.post("/project/create", json={"folder": str(target)})
    assert response.status_code == 400, response.text
    assert not (world.tmp / "made").exists()  # the project and the folders above it it made
    assert world.client.get("/project").json()["opening"] == view["opening"]


def test_f3_a_create_whose_staging_claim_fails_answers_400_and_removes_its_parents(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def denied(parent: Path, name: str, tag: str = staging.CREATING_TAG) -> Path:
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(staging, "claim", denied)
    target = world.tmp / "denied" / "deeper" / "p"
    response = world.client.post("/project/create", json={"folder": str(target)})
    assert response.status_code == 400, response.text
    assert not (world.tmp / "denied").exists()


def test_f4_idle_shutdown_answers_busy_instead_of_waiting_behind_a_long_operation(world: World) -> None:
    view = open_(world, world.a)
    with Blocker(world.state) as blocker:
        began = time.monotonic()
        assert not world.state.begin_idle_shutdown(view["opening"], wait=0.2)
        assert time.monotonic() - began < 2.0
        assert world.state.shutdown_refusal == "busy" and not world.state.stopping
        del blocker
    world.state.queue.wait_idle(5)
    assert not world.state.stopping  # the withdrawn barrier never ran
    assert world.state.queue.sealed is None
    assert world.state.begin_idle_shutdown(view["opening"])


def test_f4_a_batched_import_stops_at_a_file_boundary_when_the_app_quits(tmp_path: Path) -> None:
    op = store.create(tmp_path / "p")
    files = [picture(tmp_path / "in" / f"{n}.png") for n in range(4)]
    asked: list[int] = []

    def should_stop() -> bool:
        asked.append(1)
        return len(asked) > 2  # two files, then the quit

    result = cuts.import_batched(
        lambda: contextlib.nullcontext(op), files=files, batch_files=1, should_stop=should_stop
    )
    assert len(result.cuts) == 2
    assert len(op.project.cuts) == 2
    assert not list((op.folder / "cuts").glob(".importing-*"))


def test_f4_save_as_stops_copying_when_the_app_quits(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    created = world.client.post("/project/untitled").json()
    source = Path(created["folder"])
    _force_copy_path(monkeypatch, source)
    world.state.stop_requested.set()
    try:
        target = world.tmp / "never" / "p"
        response = world.client.post("/project/save-as", json={"folder": str(source), "target": str(target)})
    finally:
        world.state.stop_requested.clear()
    assert response.status_code == 400, response.text
    assert "quitting" in response.json()["error"]["message"]
    assert not target.exists()
    assert (source / store.PROJECT_FILE).is_file()
    assert untitled.read_save_as_journal() is None
    assert not world.state.is_saving


def test_f5_pinned_media_sends_the_handle_bytes_not_the_path(tmp_path: Path) -> None:
    """The pin is the handle: a file replaced at the path after pinning never reaches the answer."""
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.routing import Route

    from komadirector.api.media_routes import PinnedFileResponse

    pinned, replaced = tmp_path / "pinned.bin", tmp_path / "replaced.bin"
    pinned.write_bytes(b"pinned-bytes")
    replaced.write_bytes(b"other-bytes-of-another-length")

    def serve(request: Request) -> PinnedFileResponse:
        # The path names the replacement; only the handle names the pinned file.
        return PinnedFileResponse(pinned.open("rb"), replaced, "application/octet-stream", {})

    with TestClient(Starlette(routes=[Route("/f", serve)])) as client:
        whole = client.get("/f")
        part = client.get("/f", headers={"Range": "bytes=0-5"})
    assert whole.content == b"pinned-bytes"
    assert part.status_code == 206 and part.content == b"pinned"


def test_f5_starlette_still_opens_files_through_the_hook_the_pin_overrides() -> None:
    """`PinnedFileResponse` replaces `FileResponse._open_file`; if Starlette stops calling it, the pin
    would silently read the path again."""
    import inspect

    from starlette.responses import FileResponse

    assert "_open_file" in vars(FileResponse)
    assert "self._open_file(" in inspect.getsource(FileResponse)


def test_f5_a_completion_for_replaced_storage_is_discarded(world: World) -> None:
    """The owner is live but its storage incarnation changed since the job was admitted: the result
    is discarded, never published into the new storage."""
    open_(world, world.a)
    job = submit_gate(world)
    assert Gate.started.wait(5)

    def replace_storage() -> None:
        slot = current_slot()
        assert slot is not None
        slot.owner.incarnation = store.new_incarnation()

    world.state.run("test.replace-storage", replace_storage)
    Gate.release.set()
    wait_until(lambda: world.state.jobs.get(job["id"]).state.finished)
    assert world.state.jobs.get(job["id"]).state.value == "cancelled"
    assert not (world.a / RUNS_FOLDER / f"{job['id']}.json").exists()
    assert not (world.state.job_private_root() / job["id"]).exists()


ALLOWED_STATUSES = {200, 204, 400, 404, 409, 428}


@pytest.mark.parametrize("seed", [11, 12, 13, 14])
def test_f5_seeded_interleavings_over_the_real_routes(world: World, seed: int) -> None:
    """Threads send seeded mixes of real requests: lifecycle switches, Save as of an untitled
    project, edits, imports and jobs, some naming stale openings. Afterwards: no answer
    is a server error, project events chain in handoff order, the open project's folder exists and
    its committed view matches its file, and no job's private output or run record is left behind
    for an opening that was retired before it ended."""
    Gate.release.set()  # jobs end at once; their completions race the switches
    image = picture(world.tmp / f"in-{seed}" / "x.png")
    seen: list[str] = [open_(world, world.a)["opening"]]
    lock = threading.Lock()
    answers: list[tuple[str, int, str]] = []

    def act(worker: int, n: int, r: random.Random) -> None:
        with lock:
            stale = r.choice(seen)
        current = world.client.get("/health").json()["opening"]
        expected = r.choice([current, current, stale, None])
        headers = {OPENING: expected} if expected is not None else {}
        action = r.choice(
            ["open_a", "open_b", "untitled", "close", "save_as", "prompt", "prompt", "import", "job", "job"]
        )
        c = world.client
        if action == "open_a":
            response = c.post("/project/open", json={"folder": str(world.a)}, headers=headers)
        elif action == "open_b":
            response = c.post("/project/open", json={"folder": str(world.b)}, headers=headers)
        elif action == "untitled":
            response = c.post("/project/untitled", headers=headers)
        elif action == "close":
            response = c.post("/project/close", headers=headers)
        elif action == "save_as":
            view = c.get("/project")
            if view.status_code != 200 or not view.json()["untitled"]:
                return
            target = world.tmp / f"saved-{seed}-{worker}-{n}"
            response = c.post(
                "/project/save-as",
                json={"folder": view.json()["folder"], "target": str(target)},
                headers=headers,
            )
        elif action == "prompt":
            view = c.get("/project")
            if view.status_code != 200:
                return
            ids = [cut["id"] for cut in view.json()["project"]["cuts"]]
            response = c.put(
                f"/gaps/{ids[0]}/{ids[-1]}/prompt",
                json={"text": f"{worker}-{n}", "by": None},
                headers=headers,
            )
        elif action == "import":
            response = c.post("/cuts/import", json={"files": [str(image)]}, headers=headers)
        elif action == "job":
            view = c.get("/project")
            if view.status_code != 200 or len(view.json()["project"]["cuts"]) < 2:
                return
            cuts_ = view.json()["project"]["cuts"]
            body = {
                "pluginId": Gate.id,
                "input": {"cut_a": cuts_[0]["src"], "cut_b": cuts_[1]["src"]},
                "gap": [cuts_[0]["id"], cuts_[1]["id"]],
                "useCache": False,
            }
            response = c.post("/jobs", json=body, headers=headers)
        else:
            return
        opening = response.headers.get(OPENING)
        with lock:
            answers.append((action, response.status_code, response.text[:200]))
            if opening and opening not in seen:
                seen.append(opening)

    def worker(index: int) -> None:
        r = random.Random(seed * 100 + index)
        for n in range(12):
            act(index, n, r)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(120)
    assert not any(t.is_alive() for t in threads), "a request hung"
    assert world.state.jobs is not None
    wait_until(lambda: not world.state.jobs.unfinished(None), 20)
    world.state.queue.wait_idle(5)

    errors = [a for a in answers if a[1] not in ALLOWED_STATUSES]
    assert not errors, errors
    assert any(status == 200 for _, status, _ in answers)
    assert any(status == 409 for _, status, _ in answers)
    changes = [e for e in world.events if e.get("type") == "project.changed" and "previousOpening" in e]
    for earlier, later in itertools.pairwise(changes):
        assert later["previousOpening"] == earlier["opening"], "project events out of handoff order"
    now = world.client.get("/project")
    if now.status_code == 200:
        folder = Path(now.json()["folder"])
        assert (folder / store.PROJECT_FILE).is_file()
        on_disk = json.loads((folder / store.PROJECT_FILE).read_text(encoding="utf-8"))
        assert [c["id"] for c in on_disk["cuts"]] == [c["id"] for c in now.json()["project"]["cuts"]]
    private = world.state.job_private_root()
    assert not private.exists() or not any(private.iterdir()), "a job left its private output"
