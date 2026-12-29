"""The job queue: ordering, concurrency, cancellation, failure isolation."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Literal

import pytest
from pydantic import BaseModel

from komadirector import plugins as pl
from komadirector.jobs import JobError, JobInfo, JobNotFoundError, JobQueue, JobState

Behaviour = Literal["ok", "fail", "raise", "escape", "missing", "ignore_cancel", "not_result"]


class Controls(BaseModel):
    name: str = "job"
    behaviour: Behaviour = "ok"
    steps: int = 3


class Controlled:
    """A preprocess plugin whose jobs wait at a gate until the test releases them."""

    version = "1"
    role = pl.Role.PREPROCESS
    capabilities: frozenset[str] = frozenset()
    settings_schema = Controls

    def __init__(self, id: str = "preprocess.fake-gate", resource: str = "cpu") -> None:
        self.id = id
        self.resource = resource
        self.gates: dict[str, threading.Event] = {}
        self.started: list[str] = []
        self.running: set[str] = set()
        self.peak = 0
        self._lock = threading.Lock()

    def gate(self, name: str) -> threading.Event:
        with self._lock:
            return self.gates.setdefault(name, threading.Event())

    def release(self, *names: str) -> None:
        for n in names:
            self.gate(n).set()

    def health(self) -> pl.Health:
        return pl.Health.ok()

    def run(self, job: pl.Job, settings: Controls, progress: pl.Progress) -> Any:
        gate = self.gate(settings.name)
        with self._lock:
            self.started.append(settings.name)
            self.running.add(settings.name)
            self.peak = max(self.peak, len(self.running))
        try:
            while not gate.wait(0.005):
                if settings.behaviour != "ignore_cancel":
                    progress.check_cancelled()
            out = job.output_dir / "out.txt"
            out.write_text(settings.name, encoding="utf-8")
            for i in range(settings.steps):
                progress.report((i + 1) / settings.steps, f"step {i + 1}")
            match settings.behaviour:
                case "fail":
                    return pl.Result.failure("model refused")
                case "raise":
                    raise RuntimeError("CUDA out of memory")
                case "escape":
                    return pl.Result.success([job.output_dir.parent / "elsewhere.txt"])
                case "missing":
                    return pl.Result.success([job.output_dir / "never-written.png"])
                case "not_result":
                    return {"ok": True}
            return pl.Result.success([out], data={"name": settings.name}, seed=job.seed, model="gate@1")
        finally:
            with self._lock:
                self.running.discard(settings.name)


class Events:
    def __init__(self) -> None:
        self.items: list[tuple[str, JobInfo]] = []
        self._lock = threading.Lock()

    def __call__(self, kind: str, info: JobInfo) -> None:
        with self._lock:
            self.items.append((kind, info))

    def states(self, job_id: str) -> list[JobState]:
        with self._lock:
            return [i.state for k, i in self.items if k == "job.changed" and i.id == job_id]


def until(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        time.sleep(0.005)


@pytest.fixture
def setup(tmp_path: Path) -> Iterator[tuple[JobQueue, Controlled, Controlled, Events, Path]]:
    cpu = Controlled()
    gpu = Controlled("preprocess.fake-gpu", resource="gpu")
    registry = pl.PluginRegistry()
    registry.load_builtin([lambda: [cpu, gpu]])
    events = Events()
    queue = JobQueue(registry, on_event=events, limits={"cpu": 2, "gpu": 1})
    image = tmp_path / "in.png"
    image.write_bytes(b"x")
    yield queue, cpu, gpu, events, tmp_path
    for p in (cpu, gpu):
        p.release(*list(p.gates))
    queue.shutdown(timeout=5)


def submit(
    queue: JobQueue, root: Path, name: str, plugin: str = "preprocess.fake-gate", **settings: Any
) -> str:
    info = queue.submit(
        plugin,
        pl.PreprocessInput(image=root / "in.png"),
        output_root=root / "runs",
        settings={"name": name, **settings},
        tag=f"tag-{name}",
    )
    return info.id


def test_a_job_runs_to_success(setup: Any) -> None:
    queue, cpu, _gpu, events, root = setup
    job_id = submit(queue, root, "a", steps=4)
    cpu.release("a")
    info = queue.wait(job_id, 5)
    assert info.state is JobState.SUCCEEDED and info.progress == 1.0
    assert info.output_dir == root / "runs" / job_id
    assert [p.read_text(encoding="utf-8") for p in info.outputs] == ["a"]
    assert info.data == {"name": "a"} and info.model == "gate@1" and info.tag == "tag-a"
    assert 0 <= info.seed < 2**32 and info.started_at and info.finished_at
    assert events.states(job_id) == [JobState.QUEUED, JobState.RUNNING, JobState.SUCCEEDED]
    progress = [i.progress for k, i in events.items if k == "job.progress"]
    assert progress and progress[-1] == 1.0  # throttled, but the final report always goes out


def test_given_seed_is_passed_through(setup: Any) -> None:
    queue, cpu, _gpu, _events, root = setup
    cpu.release("s")
    info = queue.submit(
        "preprocess.fake-gate",
        pl.PreprocessInput(image=root / "in.png"),
        output_root=root / "runs",
        settings={"name": "s"},
        seed=1234,
    )
    assert queue.wait(info.id, 5).seed == 1234


@pytest.mark.parametrize(
    ("behaviour", "error"),
    [
        ("fail", "model refused"),
        ("raise", "RuntimeError: CUDA out of memory"),
        ("escape", "output outside the job folder"),
        ("missing", "output file missing"),
        ("not_result", "returned dict, not Result"),
    ],
)
def test_failures_are_isolated(setup: Any, behaviour: str, error: str) -> None:
    queue, cpu, _gpu, _events, root = setup
    bad = submit(queue, root, "bad", behaviour=behaviour)
    cpu.release("bad")
    info = queue.wait(bad, 5)
    assert info.state is JobState.FAILED
    assert info.error is not None and error in info.error
    assert info.outputs == [] and not info.output_dir.exists()  # nothing left behind
    good = submit(queue, root, "good")  # the queue keeps working
    cpu.release("good")
    assert queue.wait(good, 5).state is JobState.SUCCEEDED


def test_cancel_a_queued_job(setup: Any) -> None:
    queue, _cpu, gpu, events, root = setup
    first = submit(queue, root, "first", plugin="preprocess.fake-gpu")
    second = submit(queue, root, "second", plugin="preprocess.fake-gpu")
    until(lambda: gpu.started == ["first"])
    info = queue.cancel(second)
    assert info.state is JobState.CANCELLED and info.cancel_requested
    gpu.release("first", "second")
    queue.wait(first, 5)
    assert gpu.started == ["first"]  # the cancelled job never ran
    assert events.states(second) == [JobState.QUEUED, JobState.CANCELLED]
    assert not (root / "runs" / second).exists()


def test_cancel_a_running_job(setup: Any) -> None:
    queue, cpu, _gpu, _events, root = setup
    job_id = submit(queue, root, "long")
    until(lambda: cpu.started == ["long"])
    assert queue.get(job_id).state is JobState.RUNNING
    queue.cancel(job_id)
    info = queue.wait(job_id, 5)
    assert info.state is JobState.CANCELLED and info.error is None
    assert not info.output_dir.exists()
    assert queue.cancel(job_id).state is JobState.CANCELLED  # cancelling again is harmless


def test_a_plugin_that_ignores_cancel_still_ends_cancelled(setup: Any) -> None:
    queue, cpu, _gpu, _events, root = setup
    job_id = submit(queue, root, "stubborn", behaviour="ignore_cancel")
    until(lambda: cpu.started == ["stubborn"])
    queue.cancel(job_id)
    cpu.release("stubborn")  # it finishes normally...
    info = queue.wait(job_id, 5)
    assert info.state is JobState.CANCELLED  # ...but its result is discarded
    assert info.outputs == [] and not info.output_dir.exists()


def test_order_is_submission_order_within_a_pool(setup: Any) -> None:
    queue, _cpu, gpu, _events, root = setup
    ids = [submit(queue, root, n, plugin="preprocess.fake-gpu") for n in ("a", "b", "c", "d")]
    for name in ("a", "b", "c", "d"):
        until(lambda name=name: gpu.started[-1:] == [name])  # type: ignore[misc]
        gpu.release(name)
    for i in ids:
        queue.wait(i, 5)
    assert gpu.started == ["a", "b", "c", "d"] and gpu.peak == 1


def test_pools_limit_concurrency_independently(setup: Any) -> None:
    queue, cpu, gpu, _events, root = setup
    g1 = submit(queue, root, "g1", plugin="preprocess.fake-gpu")
    g2 = submit(queue, root, "g2", plugin="preprocess.fake-gpu")
    c = [submit(queue, root, f"c{i}") for i in range(3)]
    until(lambda: len(cpu.running) == 2 and gpu.started == ["g1"])
    assert queue.get(g2).state is JobState.QUEUED  # the GPU pool is full...
    assert [queue.get(i).state for i in c] == [JobState.RUNNING, JobState.RUNNING, JobState.QUEUED]
    cpu.release("c0")  # ...and a full GPU pool does not hold up CPU jobs
    until(lambda: queue.get(c[2]).state is JobState.RUNNING)
    cpu.release("c1", "c2")
    gpu.release("g1", "g2")
    for i in (g1, g2, *c):
        assert queue.wait(i, 5).state is JobState.SUCCEEDED
    assert cpu.peak == 2 and gpu.peak == 1


def test_submit_rejects_bad_requests(setup: Any) -> None:
    queue, _cpu, _gpu, _events, root = setup
    image = pl.PreprocessInput(image=root / "in.png")
    with pytest.raises(JobError, match="no plugin"):
        queue.submit("preprocess.nope", image, output_root=root)
    with pytest.raises(JobError, match="got segment input"):
        queue.submit("preprocess.fake-gate", pl.SegmentInput(page=root / "in.png"), output_root=root)
    with pytest.raises(JobError, match="invalid settings"):
        queue.submit("preprocess.fake-gate", image, output_root=root, settings={"steps": "many"})
    with pytest.raises(JobNotFoundError):
        queue.get("nope")
    assert queue.list() == []


def test_shutdown_cancels_everything(setup: Any) -> None:
    queue, cpu, _gpu, _events, root = setup
    running = submit(queue, root, "r1")
    submit(queue, root, "r2")
    queued = submit(queue, root, "q")
    until(lambda: len(cpu.running) == 2)
    queue.shutdown(timeout=5)
    assert {i.state for i in queue.list()} == {JobState.CANCELLED}
    assert queue.get(queued).started_at is None and queue.get(running).finished_at
    with pytest.raises(JobError, match="shut down"):
        submit(queue, root, "late")


def test_a_broken_listener_does_not_break_the_queue(tmp_path: Path) -> None:
    plugin = Controlled()
    plugin.release("x")
    registry = pl.PluginRegistry()
    registry.load_builtin([lambda: plugin])

    def boom(kind: str, info: JobInfo) -> None:
        raise RuntimeError("listener bug")

    queue = JobQueue(registry, on_event=boom)
    (tmp_path / "in.png").write_bytes(b"x")
    assert queue.wait(submit(queue, tmp_path, "x"), 5).state is JobState.SUCCEEDED


@pytest.mark.parametrize("ending", ["ok", "fail", "cancel_queued"])
def test_a_job_reads_finished_only_after_its_finish_hook(setup: Any, ending: str) -> None:
    # Whoever sees a job finished (GET /jobs, the event) must also be able to read its run record,
    # which the API writes in the finish hook. A test saw a failed job without a record once.
    queue, cpu, _gpu, _events, root = setup
    in_hook = threading.Event()
    leave_hook = threading.Event()
    seen_in_hook: list[JobInfo] = []

    def hook(info: JobInfo) -> None:
        seen_in_hook.append(info)
        in_hook.set()
        assert leave_hook.wait(5)

    if ending == "cancel_queued":
        blockers = [submit(queue, root, f"b{i}") for i in range(2)]  # fill the cpu pool
    info = queue.submit(
        "preprocess.fake-gate",
        pl.PreprocessInput(image=root / "in.png"),
        output_root=root / "runs",
        settings={"name": "h", "behaviour": "fail" if ending == "fail" else "ok"},
        on_finished=hook,
    )
    if ending == "cancel_queued":
        threading.Thread(target=queue.cancel, args=(info.id,), daemon=True).start()
    else:
        cpu.release("h")
    assert in_hook.wait(5)
    during = queue.get(info.id)
    assert not during.state.finished and during.finished_at is None
    assert queue.cancel(info.id).state is during.state  # a cancel now changes nothing
    leave_hook.set()
    final = queue.wait(info.id, 5)
    expected = {"ok": JobState.SUCCEEDED, "fail": JobState.FAILED, "cancel_queued": JobState.CANCELLED}
    assert final.state is expected[ending] and final.finished_at is not None
    assert seen_in_hook[0].state is final.state and seen_in_hook[0].finished_at == final.finished_at
    if ending == "cancel_queued":
        cpu.release(*blockers)
        assert cpu.started.count("h") == 0  # never started while its cancel was being recorded


def test_a_paused_queue_starts_nothing_until_resumed(setup: Any) -> None:
    queue, cpu, _gpu, _events, root = setup
    running = submit(queue, root, "running")
    until(lambda: cpu.started == ["running"])
    queue.pause()
    assert queue.paused
    waiting = submit(queue, root, "waiting")
    cpu.release("running", "waiting")
    assert queue.wait(running, 5).state is JobState.SUCCEEDED  # a running job goes on
    time.sleep(0.05)
    assert queue.get(waiting).state is JobState.QUEUED and cpu.started == ["running"]
    queue.resume()
    assert not queue.paused
    assert queue.wait(waiting, 5).state is JobState.SUCCEEDED


def test_clear_finished_keeps_unfinished_jobs(setup: Any) -> None:
    queue, cpu, _gpu, _events, root = setup
    done = submit(queue, root, "done")
    cpu.release("done")
    queue.wait(done, 5)
    open_job = submit(queue, root, "open")
    cleared = queue.clear_finished()
    assert cleared.removed == [done] and cleared.kept_unsaved == 0
    assert [i.id for i in queue.list()] == [open_job]
    with pytest.raises(JobNotFoundError):
        queue.get(done)


class FullDisk:
    """A finish hook that cannot save anything until `full` is False."""

    full = True

    def __call__(self, info: JobInfo) -> None:
        if self.full:
            raise OSError(28, "No space left on device")


def submit_on(disk: FullDisk, queue: JobQueue, root: Path, name: str, **settings: Any) -> str:
    return queue.submit(
        "preprocess.fake-gate",
        pl.PreprocessInput(image=root / "in.png"),
        output_root=root / "runs",
        settings={"name": name, **settings},
        on_finished=disk,
    ).id


def test_clear_finished_keeps_jobs_with_unsaved_results(setup: Any) -> None:
    """only the job can save its results again, so it stays until they are saved. A failed or
    cancelled job has no results: it goes even when its run record could not be written."""
    queue, cpu, _gpu, _events, root = setup
    disk = FullDisk()
    lost = submit_on(disk, queue, root, "lost")
    failed = submit_on(disk, queue, root, "failed", behaviour="fail")
    cpu.release("lost", "failed")
    assert queue.wait(lost, 5).state is JobState.SUCCEEDED
    assert queue.wait(failed, 5).state is JobState.FAILED
    cancelled = submit_on(disk, queue, root, "cancelled", behaviour="ignore_cancel")
    until(lambda: "cancelled" in cpu.started)
    queue.cancel(cancelled)
    cpu.release("cancelled")  # the plugin ignores the cancel and returns a result: it is dropped
    assert queue.wait(cancelled, 5).state is JobState.CANCELLED
    assert all(queue.get(i).save_error is not None for i in (lost, failed, cancelled))

    cleared = queue.clear_finished()
    assert cleared.removed == [failed, cancelled] and cleared.kept_unsaved == 1
    assert [i.id for i in queue.list()] == [lost]
    assert queue.save_again(lost).save_error is not None  # still full: it stays
    assert queue.clear_finished().kept_unsaved == 1

    disk.full = False
    assert queue.save_again(lost).save_error is None
    cleared = queue.clear_finished()
    assert cleared.removed == [lost] and cleared.kept_unsaved == 0
    assert queue.list() == []


def test_old_jobs_with_unsaved_results_are_not_forgotten(setup: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """the limit of finished jobs neither forgets such a job nor counts it."""
    monkeypatch.setattr("komadirector.jobs.MAX_FINISHED", 1)
    queue, cpu, _gpu, _events, root = setup
    disk = FullDisk()

    def run(name: str, **settings: Any) -> str:
        job_id = submit_on(disk, queue, root, name, **settings)
        cpu.release(name)
        queue.wait(job_id, 5)
        return job_id

    lost = run("lost")
    run("old", behaviour="fail")
    newer = run("newer", behaviour="fail")
    last = submit_on(disk, queue, root, "last")  # a submission forgets the old ones
    assert [i.id for i in queue.list()] == [lost, newer, last]

    disk.full = False
    queue.save_again(lost)
    cpu.release("last")
    queue.wait(last, 5)
    after = submit_on(disk, queue, root, "after")
    assert [i.id for i in queue.list()] == [last, after]  # saved: forgotten like any other


def test_only_failed_or_cancelled_jobs_can_be_submitted_again(setup: Any) -> None:
    queue, cpu, _gpu, _events, root = setup
    failed = submit(queue, root, "f", behaviour="fail")
    cpu.release("f")
    queue.wait(failed, 5)
    request = queue.request(failed)
    original = queue.get(failed)
    assert request.plugin_id == "preprocess.fake-gate" and request.seed == original.seed
    assert request.settings == {"name": "f", "behaviour": "fail", "steps": 3} and request.tag == "tag-f"
    assert request.output_root == root / "runs"
    again = queue.submit(
        request.plugin_id,
        request.input,
        request.output_root,
        request.settings,
        request.seed,
        request.tag,
        retry_of=failed,
    )
    assert again.retry_of == failed and again.seed == original.seed
    queue.wait(again.id, 5)
    running = submit(queue, root, "r")
    with pytest.raises(JobError, match="only failed or cancelled"):
        queue.request(running)
    queue.cancel(running)
    queue.wait(running, 5)
    assert queue.request(running).tag == "tag-r"


def test_deliver_adds_data_or_fails_the_job(setup: Any) -> None:
    """a succeeded job's outputs are handed on before it reads as finished."""
    queue, cpu, _gpu, events, root = setup
    seen: list[JobInfo] = []

    def deliver(info: JobInfo) -> dict[str, Any]:
        seen.append(info)
        if info.tag == "tag-bad":
            raise OSError("disk full")
        return {"saved": "elsewhere"}

    def run(name: str) -> JobInfo:
        cpu.release(name)
        info = queue.submit(
            "preprocess.fake-gate",
            pl.PreprocessInput(image=root / "in.png"),
            output_root=root / "runs",
            settings={"name": name},
            tag=f"tag-{name}",
            deliver=deliver,
        )
        done: JobInfo = queue.wait(info.id, 5)
        return done

    good = run("good")
    assert good.state is JobState.SUCCEEDED and good.data == {"name": "good", "saved": "elsewhere"}
    assert queue.get(good.id).data == good.data
    bad = run("bad")
    assert bad.state is JobState.FAILED and bad.error == "disk full"
    assert bad.outputs == [] and not bad.output_dir.exists()
    assert events.states(bad.id)[-1] is JobState.FAILED
    assert JobState.SUCCEEDED not in events.states(bad.id), "never announced as succeeded"
    assert [i.state for i in seen] == [JobState.SUCCEEDED, JobState.SUCCEEDED]
