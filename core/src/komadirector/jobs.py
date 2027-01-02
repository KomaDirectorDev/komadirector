"""The job queue: runs plugin jobs in the background.

- Jobs start in submission order, limited per resource pool (`plugin.resource`, default "cpu";
  GPU plugins usually run one at a time). A full pool does not hold up jobs of other pools.
- Progress and state changes are reported through `on_event`, which may be called from any thread.
- Cancelling a queued job removes it at once; a running job is asked to stop through its
  `Progress` and ends as cancelled when the plugin returns or raises `Cancelled`.
- Pausing the queue stops queued jobs from starting; running jobs go on. Resuming starts them.
- Failure isolation: an exception or a failed `Result` marks the job failed; the core keeps running.
  Each job writes into its own new output folder, which is deleted when the job does not succeed,
  so a failed or cancelled job leaves nothing behind. Outputs outside that folder are a failure.

A job can be submitted with a cached result (`cached`): it then succeeds at once without running
the plugin. `on_finished` is called once per job with its final snapshot (the API writes the run
record there). Only after it returns does the job read as finished, through `get` and the final
`job.changed` event, so a finished job always has its record. When the hook raises (a full disk),
the job keeps its state and outputs but carries `save_error`: what it produced is on disk, its record or
the gap's link to it is not. `save_again` runs the hook again once the cause is fixed, without running the
plugin again; `follow_project` first points the job at the folder Save as gave its project meanwhile.
Before the hook, a succeeded job's `deliver`
hook (if any) may hand its outputs on, for example copy an export to where the user chose: what
it returns is added to the result's `data`, and when it raises, the job fails with that reason.

A failed or cancelled job can be retried: `request` returns what it was submitted with, and the
new job carries `retry_of`.

A job submitted with a `publish_root` runs in private output storage (its `output_root`, outside the
project) and is published only by its completion: its folder is moved to `publish_root/<job id>`
before the finish hook writes the record. A `publisher` runs that completion (delivery, publication,
finish hook) in the slot of the project opening the job belongs to (docs/design/project-opening-queue.md);
when that opening was retired first it raises `ResultDiscarded`, and the job's private output is
removed and it ends cancelled: nothing it made reaches a project that is no longer open.

Each job may carry a `scope`: an opaque name for the project opening it was submitted in. The
queue only stores it; the API lists and counts jobs by it, so a switched-away project's jobs do not
show or block in the next one (`unfinished`).

A job that nobody agreed to as an external one carries `local_only`: the facts for which it was taken
as a job that stays on this computer. It runs only while its plugin is still that; else it fails with
`PluginChangedError` before the plugin does anything, and the queue goes on.

The queue knows plugins only through the contract; it names no model or service.
"""

from __future__ import annotations

import builtins
import contextlib
import logging
import os
import secrets
import shutil
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue
from pydantic.alias_generators import to_camel

from . import logs
from .fileio import rename_folder
from .plugins import (
    DEFAULT_RESOURCE,
    Cancelled,
    Job,
    JobInput,
    Plugin,
    PluginFacts,
    PluginRegistry,
    Progress,
    Result,
    Role,
    require_local,
    run_plugin,
    validate_settings,
)
from .project.errors import ProjectError

log = logging.getLogger(__name__)

DEFAULT_LIMITS: Mapping[str, int] = {"cpu": 2, "gpu": 1, "remote": 4}
UNKNOWN_POOL_LIMIT = 1
PROGRESS_INTERVAL = 0.1
"""Seconds between progress events of one job (state changes are always sent)."""
MAX_FINISHED = 500
"""Finished jobs kept for listing; older ones are forgotten (their outputs stay on disk). Jobs whose results
are not saved are kept on top of these."""

FILLS_GAP = (Role.GENERATE, Role.MOTION, Role.UPSCALE)
"""The roles whose job makes images or clips for the gap it was submitted for."""

Stage = Literal["preview", "final"]


class JobError(ProjectError):
    """A job request was invalid."""


class JobNotFoundError(JobError):
    pass


DATA_UNDELIVERED = "undelivered"
"""Result data key: why a succeeded job's delivery was refused (`DeliveryRefused`)."""


class ResultDiscarded(JobError):
    """The project opening a job belongs to was retired before its result could be published."""


class DeliveryRefused(JobError):
    """A `deliver` hook refused for a reason outside the job, such as its project opening closing.

    The job still succeeded: it keeps its outputs and its run record, and its result data carries the
    reason under `DATA_UNDELIVERED` instead of a delivery (docs/design/project-opening.md: an
    undelivered render under the old opening).
    """


class JobState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def finished(self) -> bool:
        return self in (JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED)


class JobInfo(BaseModel):
    """A snapshot of one job."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        json_schema_serialization_defaults_required=True,
        frozen=True,
    )

    id: str
    plugin_id: str
    plugin_version: str
    role: Role
    resource: str
    tag: str
    state: JobState
    cancel_requested: bool
    progress: float
    message: str
    seed: int
    output_dir: Path
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    outputs: list[Path]
    data: dict[str, JsonValue]
    model: str | None
    error: str | None
    cached_from: str | None
    """Id of the earlier run whose result was reused (no plugin ran)."""
    retry_of: str | None
    """Id of the failed or cancelled job this one retries."""
    elapsed_sec: float | None
    stage: Stage = "final"
    """`preview`: a quick low-cost run that is not a candidate unless the author keeps it."""
    follows: str | None = None
    """Id of the preview job this final run finalizes (same plugin, input and seed)."""
    settings_diff: dict[str, JsonValue] = Field(default_factory=dict)
    """Settings that differ between a preview and its final: `{name: {"preview": v, "final": v}}`."""
    scope: str | None = None
    """The project opening this job was submitted in; None: submitted outside any."""
    gap: tuple[str, str] | None = None
    """The two ends of the gap the job was submitted for."""
    cut_id: str | None = None
    """The cut a preprocessing job runs on; None for other jobs."""
    save_error: str | None = None
    """Why the finish hook (run record, gap attachment) failed; None when it succeeded. The
    job's outputs are kept: `JobQueue.save_again` tries the hook again."""
    publish_root: Path | None = Field(default=None, exclude=True)
    """Where the job's output folder is published (`<project>/runs`); None for a job that writes
    there directly. Its outputs live in the private `output_dir` until they are published."""


@dataclass(frozen=True)
class JobRequest:
    """What a job was submitted with, to submit it again (`JobQueue.request`)."""

    plugin_id: str
    input: JobInput
    output_root: Path
    settings: dict[str, Any]
    seed: int
    tag: str
    gap: tuple[str, str] | None = None
    cut_id: str | None = None
    stage: Stage = "final"
    final_settings: dict[str, Any] | None = None
    """For a preview: the settings its final run uses (the preview's own differ, `settings_diff`)."""
    suggested_plugin: str | None = None
    """The plugin the UI suggested for the gap's class, recorded with the run."""
    scope: str | None = None
    """The project opening the job was submitted in."""
    publish_root: Path | None = None
    """Where the job's outputs were to be published (`<project>/runs`), when it ran privately."""


EventHandler = Callable[[str, JobInfo], None]
"""Called with ("job.changed" | "job.progress", snapshot)."""

Publisher = Callable[[Callable[[], "JobInfo"]], "JobInfo"]
"""Runs a job's completion in the slot of the project opening it belongs to and returns what it
returned; raises `ResultDiscarded` when that opening was retired first."""


@dataclass(frozen=True)
class ClearedJobs:
    """What `JobQueue.clear_finished` did."""

    removed: list[str]
    """Ids of the jobs that were forgotten."""
    kept_unsaved: int
    """How many finished jobs stayed because their results are not saved."""


@dataclass
class _Entry:
    id: str
    plugin: Plugin
    resource: str
    job: Job
    settings: BaseModel
    tag: str
    created_at: datetime
    cancel: threading.Event = field(default_factory=threading.Event)
    state: JobState = JobState.QUEUED
    progress: float = 0.0
    message: str = ""
    started_at: datetime | None = None
    finished_at: datetime | None = None
    result: Result | None = None
    error: str | None = None
    last_progress_event: float = 0.0
    thread: threading.Thread | None = None
    done: threading.Event = field(default_factory=threading.Event)
    cached_from: str | None = None
    retry_of: str | None = None
    gap: tuple[str, str] | None = None
    cut_id: str | None = None
    stage: Stage = "final"
    follows: str | None = None
    settings_diff: dict[str, JsonValue] = field(default_factory=dict)
    final_settings: dict[str, Any] | None = None
    suggested_plugin: str | None = None
    scope: str | None = None
    on_finished: Callable[[JobInfo], None] | None = None
    deliver: Callable[[JobInfo], Mapping[str, JsonValue]] | None = None
    publish_root: Path | None = None
    publisher: Publisher | None = None
    local_only: PluginFacts | None = None
    """The facts the plugin must still have when the job runs; None: no such limit."""
    finishing: bool = False
    """The final state is decided but not visible yet: the finish hook is still running."""
    error_kind: str = ""
    """What kind of failure, for the log: an exception type, `plugin failure` or `delivery`."""
    save_error: str | None = None
    """Why the finish hook failed, until `save_again` succeeds."""
    saving: bool = False
    """`save_again` is running the finish hook."""

    @property
    def holds_unsaved_results(self) -> bool:
        """Whether forgetting this job would lose results: only the job can save them again.

        A failed or cancelled job has none: its output folder was removed and its snapshot lists no
        outputs, so all that could not be written is its run record.
        """
        return self.save_error is not None and self.state is JobState.SUCCEEDED

    def info(self) -> JobInfo:
        r = self.result
        return JobInfo(
            id=self.id,
            plugin_id=self.plugin.id,
            plugin_version=self.plugin.version,
            role=self.job.role,
            resource=self.resource,
            tag=self.tag,
            state=self.state,
            cancel_requested=self.cancel.is_set(),
            progress=self.progress,
            message=self.message,
            seed=self.job.seed if self.job.seed is not None else 0,
            output_dir=self.job.output_dir,
            created_at=self.created_at,
            started_at=self.started_at,
            finished_at=self.finished_at,
            outputs=list(r.outputs) if r and self.state is JobState.SUCCEEDED else [],
            data=dict(r.data) if r and self.state is JobState.SUCCEEDED else {},
            model=r.model if r else None,
            error=self.error,
            cached_from=self.cached_from,
            retry_of=self.retry_of,
            elapsed_sec=(self.finished_at - self.started_at).total_seconds()
            if self.started_at and self.finished_at
            else None,
            stage=self.stage,
            follows=self.follows,
            settings_diff=dict(self.settings_diff),
            scope=self.scope,
            gap=self.gap,
            cut_id=self.cut_id,
            save_error=self.save_error,
            publish_root=self.publish_root,
        )


def _save_error(error: BaseException) -> str:
    """The text a job's `save_error` shows for a failed finish hook: the OS's reason for a file error
    (no path), else the exception's type and message."""
    if isinstance(error, OSError) and error.strerror:
        return f"the results could not be saved: {error.strerror} ({type(error).__name__} {error.errno})"
    return f"the results could not be saved: {type(error).__name__}: {error}"


def map_input_paths(job_input: JobInput, moved: Callable[[Path], Path]) -> JobInput:
    """A copy of `job_input` with `moved` applied to every file it names (a path or a tuple of paths)."""
    updates: dict[str, Any] = {}
    for name in type(job_input).model_fields:
        value = getattr(job_input, name)
        if isinstance(value, Path):
            updates[name] = moved(value)
        elif isinstance(value, tuple) and value and all(isinstance(v, Path) for v in value):
            updates[name] = tuple(moved(v) for v in value)
    return job_input.model_copy(update=updates)


def _copy_folder(source: Path, target: Path) -> None:
    """Copy a folder to the new folder `target`, ending at the first file that cannot be copied.

    `shutil.copytree` would go on with the other files on a full disk, and its error lists full paths in
    place of the reason.
    """
    target.mkdir()
    for item in source.iterdir():
        if item.is_dir():
            _copy_folder(item, target / item.name)
        else:
            shutil.copy2(item, target / item.name)


def _now() -> datetime:
    return datetime.now(UTC)


class JobQueue:
    def __init__(
        self,
        registry: PluginRegistry,
        on_event: EventHandler | None = None,
        limits: Mapping[str, int] | None = None,
    ) -> None:
        self._registry = registry
        self._on_event = on_event
        self._limits = dict(DEFAULT_LIMITS if limits is None else limits)
        self._lock = threading.RLock()
        self._jobs: dict[str, _Entry] = {}  # insertion order = submission order
        self._closed = False
        self._paused = False

    # -------------------------------------------------------------- submitting

    def submit(
        self,
        plugin_id: str,
        job_input: JobInput,
        output_root: Path,
        settings: Mapping[str, Any] | None = None,
        seed: int | None = None,
        tag: str = "",
        *,
        gap: tuple[str, str] | None = None,
        cut_id: str | None = None,
        cached: Result | None = None,
        cached_from: str | None = None,
        retry_of: str | None = None,
        stage: Stage = "final",
        follows: str | None = None,
        settings_diff: Mapping[str, JsonValue] | None = None,
        final_settings: Mapping[str, Any] | None = None,
        suggested_plugin: str | None = None,
        on_finished: Callable[[JobInfo], None] | None = None,
        deliver: Callable[[JobInfo], Mapping[str, JsonValue]] | None = None,
        scope: str | None = None,
        plugin: Plugin | None = None,
        publish_root: Path | None = None,
        publisher: Publisher | None = None,
        local_only: PluginFacts | None = None,
    ) -> JobInfo:
        """Validate and queue a job. Its outputs go to a new folder `output_root/<job id>`.

        With `publish_root`, `output_root` is private storage and the folder is moved to
        `publish_root/<job id>` when the job completes; `publisher` runs the completion in the slot
        of the opening it belongs to (see the module docstring).

        With `cached` (a successful earlier result, outputs as absolute paths) the job succeeds at
        once and the plugin does not run. `deliver` is called with a succeeded job's final snapshot
        before `on_finished`; what it returns is added to the result's `data`, and an exception from
        it fails the job with its message (`DeliveryRefused`: the job keeps its result, undelivered).
        `scope` names the project opening it belongs to. `plugin` is the implementation the
        caller validated the job for: it runs exactly that one instead of looking the id up again.
        `local_only` holds the job to those facts, now and when it runs (`PluginChangedError`).
        """
        if plugin is None:
            plugin = self._registry.get(plugin_id)
            if plugin is None:
                raise JobError(f"no plugin {plugin_id!r}")
        elif plugin.id != plugin_id:
            raise JobError(f"plugin {plugin.id!r} was given for job of {plugin_id!r}")
        if job_input.role is not Role(plugin.role):
            raise JobError(f"{plugin_id} is a {plugin.role} plugin but got {job_input.role} input")
        if local_only is not None:
            require_local(plugin, local_only)
        try:
            parsed = validate_settings(plugin, dict(settings or {}), local_only=local_only)
        except ValueError as e:  # pydantic.ValidationError is a ValueError
            raise JobError(f"invalid settings for {plugin_id}: {e}") from None
        job_id = uuid.uuid4().hex[:12]
        output_dir = Path(output_root) / job_id
        job = Job(
            id=job_id,
            input=job_input,
            output_dir=output_dir,
            seed=seed if seed is not None else secrets.randbelow(2**32),
        )
        entry = _Entry(
            id=job_id,
            plugin=plugin,
            resource=getattr(plugin, "resource", DEFAULT_RESOURCE),
            job=job,
            settings=parsed,
            tag=tag,
            created_at=_now(),
            cached_from=cached_from,
            retry_of=retry_of,
            gap=gap,
            cut_id=cut_id,
            stage=stage,
            follows=follows,
            settings_diff=dict(settings_diff or {}),
            final_settings=dict(final_settings) if final_settings is not None else None,
            suggested_plugin=suggested_plugin,
            scope=scope,
            on_finished=on_finished,
            deliver=deliver,
            publish_root=Path(publish_root) if publish_root is not None else None,
            publisher=publisher,
            local_only=local_only,
        )
        if cached is not None and not cached.ok:
            raise JobError("only a successful result can be reused")
        with self._lock:
            if self._closed:
                raise JobError("the job queue is shut down")
            self._jobs[job_id] = entry
            self._forget_old()
            if cached is not None:
                entry.started_at = entry.created_at
                entry.result = cached
                entry.progress = 1.0
                info = self._finish(entry, JobState.SUCCEEDED)
            else:
                info = entry.info()
        if cached is not None:
            return self._finished(entry, info)
        self._emit("job.changed", info)
        self._dispatch()
        return info

    def record_failed(
        self,
        plugin: Plugin,
        job_input: JobInput,
        *,
        output_root: Path,
        settings: BaseModel,
        seed: int = 0,
        tag: str = "",
        cut_id: str | None = None,
        error: str,
        scope: str | None = None,
    ) -> JobInfo:
        """Record an immediately failed job (e.g. a chained pipeline step that could not start).

        `scope` names the project opening it belongs to.
        """
        job_id = uuid.uuid4().hex[:12]
        output_dir = Path(output_root) / job_id
        now = _now()
        job = Job(id=job_id, input=job_input, output_dir=output_dir, seed=seed)
        entry = _Entry(
            id=job_id,
            plugin=plugin,
            resource=getattr(plugin, "resource", DEFAULT_RESOURCE),
            job=job,
            settings=settings,
            tag=tag,
            cut_id=cut_id,
            created_at=now,
            started_at=now,
            finished_at=now,
            state=JobState.FAILED,
            error=error,
            scope=scope,
        )
        entry.done.set()
        with self._lock:
            self._jobs[job_id] = entry
            self._forget_old()
            info = entry.info()
        self._emit("job.changed", info)
        return info

    # -------------------------------------------------------------- queries

    def get(self, job_id: str) -> JobInfo:
        with self._lock:
            return self._entry(job_id).info()

    def list(self) -> list[JobInfo]:
        with self._lock:
            return [e.info() for e in self._jobs.values()]

    def unfinished(self, scope: str | None) -> builtins.list[JobInfo]:
        """Jobs that keep the project with `scope` busy: every unfinished job, except those of
        another scope whose cancel was already requested or whose final state is already decided. A
        project switch cancels the previous project's jobs; one still winding down does not block the
        next project. Jobs without a scope always count."""
        with self._lock:
            return [
                e.info()
                for e in self._jobs.values()
                if not e.state.finished
                and (e.scope is None or e.scope == scope or not (e.cancel.is_set() or e.finishing))
            ]

    def request(self, job_id: str) -> JobRequest:
        """What a job was submitted with. Only a failed or cancelled job may be submitted again."""
        with self._lock:
            entry = self._entry(job_id)
            if entry.finishing or entry.state not in (JobState.FAILED, JobState.CANCELLED):
                raise JobError(f"job {job_id} is {entry.state}: only failed or cancelled jobs can be retried")
            return JobRequest(
                plugin_id=entry.plugin.id,
                input=entry.job.input,
                output_root=entry.publish_root or entry.job.output_dir.parent,
                settings=entry.settings.model_dump(mode="json"),
                seed=entry.job.seed if entry.job.seed is not None else 0,
                tag=entry.tag,
                gap=entry.gap,
                cut_id=entry.cut_id,
                stage=entry.stage,
                final_settings=entry.final_settings,
                suggested_plugin=entry.suggested_plugin,
                scope=entry.scope,
            )

    def preview_request(self, job_id: str) -> JobRequest:
        """What a succeeded preview was submitted with, to run its final. The seed is the same."""
        with self._lock:
            entry = self._entry(job_id)
            if entry.stage != "preview":
                raise JobError(f"job {job_id} is not a preview")
            if entry.finishing or entry.state is not JobState.SUCCEEDED:
                raise JobError(f"job {job_id} is {entry.state}: only a succeeded preview can be finalized")
            return JobRequest(
                plugin_id=entry.plugin.id,
                input=entry.job.input,
                output_root=entry.publish_root or entry.job.output_dir.parent,
                settings=dict(entry.final_settings or entry.settings.model_dump(mode="json")),
                seed=entry.job.seed if entry.job.seed is not None else 0,
                tag=entry.tag,
                gap=entry.gap,
                cut_id=entry.cut_id,
                stage="final",
                suggested_plugin=entry.suggested_plugin,
                scope=entry.scope,
            )

    def wait(self, job_id: str, timeout: float | None = None) -> JobInfo:
        """Block until the job finishes (for tests and scripts)."""
        with self._lock:
            entry = self._entry(job_id)
        if not entry.done.wait(timeout):
            raise TimeoutError(f"job {job_id} did not finish in {timeout} s")
        return self.get(job_id)

    def _entry(self, job_id: str) -> _Entry:
        entry = self._jobs.get(job_id)
        if entry is None:
            raise JobNotFoundError(f"no job {job_id!r}")
        return entry

    # -------------------------------------------------------------- pausing, clearing

    @property
    def paused(self) -> bool:
        with self._lock:
            return self._paused

    def pause(self) -> None:
        """Queued jobs stay queued until `resume`; running jobs go on."""
        with self._lock:
            self._paused = True

    def resume(self) -> None:
        with self._lock:
            self._paused = False
        self._dispatch()

    def clear_finished(self, scope: str | None = None) -> ClearedJobs:
        """Forget finished jobs; their outputs and run records stay.

        A job whose results are not saved stays listed: without it `save_again` could not save them.

        Args:
            scope: Only this project opening's jobs (and jobs without one); None for every job.

        Returns:
            The ids of the forgotten jobs and how many stayed because of unsaved results.
        """
        with self._lock:
            finished = [
                e
                for e in self._jobs.values()
                if e.state.finished and (scope is None or e.scope is None or e.scope == scope)
            ]
            removed = [e.id for e in finished if not e.holds_unsaved_results]
            for job_id in removed:
                del self._jobs[job_id]
        return ClearedJobs(removed=removed, kept_unsaved=len(finished) - len(removed))

    # -------------------------------------------------------------- cancelling

    def cancel(self, job_id: str) -> JobInfo:
        with self._lock:
            entry = self._entry(job_id)
            if entry.state.finished or entry.finishing:
                return entry.info()
            entry.cancel.set()
            was_queued = entry.state is JobState.QUEUED
            info = self._finish(entry, JobState.CANCELLED) if was_queued else entry.info()
        if was_queued:
            self._finished(entry, info)
        else:
            self._emit("job.changed", info)
        self._dispatch()
        return info

    def cancel_all(
        self,
        *,
        queued_only: bool = False,
        gap: tuple[str, str] | None = None,
        scope: str | None = None,
    ) -> builtins.list[str]:
        """Cancel every unfinished job (batch cancel) and return their ids.

        `queued_only` is "stop after current": jobs that already run finish, the rest never start.
        `gap` limits it to the jobs of one gap, `scope` to the jobs of one project opening.
        """
        with self._lock:
            ids = [
                e.id
                for e in self._jobs.values()
                if not e.state.finished
                and not e.finishing
                and (not queued_only or e.state is JobState.QUEUED)
                and (gap is None or e.gap == gap)
                and (scope is None or e.scope == scope)
            ]
        for job_id in ids:
            self.cancel(job_id)
        return ids

    def close_if_idle(self, scope: str | None) -> bool:
        """Prevent new work from starting if no job keeps the project with `scope` busy, and say so.

        A job counts as `unfinished(scope)` does: a job of another project opening whose
        cancel was already requested, or whose final state is already decided, is only winding down
        after a switch and does not block; `shutdown` still awaits its thread. A job of `scope`, or
        without a scope, also counts while its final state is being recorded.

        Args:
            scope: The job scope of the open project opening, or None when none is open.

        Returns:
            True when the queue was idle and is now closed.
        """
        with self._lock:
            busy = [
                e
                for e in self._jobs.values()
                if (not e.state.finished or e.finishing)
                and (e.scope is None or e.scope == scope or not (e.cancel.is_set() or e.finishing))
            ]
            if busy:
                log.info("idle close refused: %d busy job(s) for scope %s", len(busy), scope)
                return False
            self._closed = True
            log.info("job queue closed while idle (scope %s)", scope)
            return True

    def shutdown(self, timeout: float = 10.0) -> None:
        """Close the queue, cancel everything and wait for running jobs to stop.

        Waits up to `timeout` seconds in total for running jobs to stop and record their final
        state; 0 cancels without waiting.

        Args:
            timeout: Seconds to wait in total for the running jobs.
        """
        with self._lock:
            self._closed = True
        cancelled = self.cancel_all()
        if cancelled:
            log.info("queue shutdown: %d job(s) cancelled", len(cancelled))
        deadline = time.monotonic() + timeout
        with self._lock:
            threads = [e.thread for e in self._jobs.values() if e.thread]
        for t in threads:
            t.join(max(0.0, deadline - time.monotonic()))

    # -------------------------------------------------------------- scheduling

    def _limit(self, resource: str) -> int:
        return self._limits.get(resource, UNKNOWN_POOL_LIMIT)

    def _dispatch(self) -> None:
        started: list[_Entry] = []
        with self._lock:
            running: dict[str, int] = {}
            for e in self._jobs.values():
                if e.state is JobState.RUNNING:
                    running[e.resource] = running.get(e.resource, 0) + 1
            for e in self._jobs.values():
                if e.state is not JobState.QUEUED or e.finishing or self._closed or self._paused:
                    continue
                if running.get(e.resource, 0) >= self._limit(e.resource):
                    continue
                running[e.resource] = running.get(e.resource, 0) + 1
                e.state = JobState.RUNNING
                e.started_at = _now()
                e.thread = threading.Thread(target=self._run, args=(e,), name=f"job-{e.id}", daemon=True)
                started.append(e)
            infos = [e.info() for e in started]
        for e, info in zip(started, infos, strict=True):
            self._emit("job.changed", info)
            assert e.thread is not None
            e.thread.start()

    def _run(self, entry: _Entry) -> None:
        state, result, error = JobState.FAILED, None, None
        try:
            # Private storage may need its whole path; a project folder is never made again (one level).
            entry.job.output_dir.parent.mkdir(parents=entry.publish_root is not None, exist_ok=True)
            entry.job.output_dir.mkdir()
            progress = Progress(lambda f, m: self._report(entry, f, m), entry.cancel)
            progress.check_cancelled()
            with logs.log_context(job=entry.id):  # what the plugin logs carries the job id
                log.info("job started: %s (%s)", entry.plugin.id, entry.resource)
                returned: object = run_plugin(
                    entry.plugin, entry.job, entry.settings, progress, entry.local_only
                )
            if not isinstance(returned, Result):
                raise TypeError(f"run() returned {type(returned).__name__}, not Result")
            result = returned
            if entry.cancel.is_set():
                state = JobState.CANCELLED
            elif not result.ok:
                error = result.error or "the plugin reported a failure without a message"
                entry.error_kind = "plugin failure"
            else:
                result = result.model_copy(update={"outputs": _check_outputs(result, entry.job.output_dir)})
                state = JobState.SUCCEEDED
        except Cancelled:
            state = JobState.CANCELLED
        except Exception as e:  # failure isolation: any plugin error ends only this job
            error = f"{type(e).__name__}: {e}"
            entry.error_kind = type(e).__name__
        if state is not JobState.SUCCEEDED:
            shutil.rmtree(entry.job.output_dir, ignore_errors=True)
        with self._lock:
            entry.result = result
            entry.error = error
            if state is JobState.SUCCEEDED:
                entry.progress = 1.0
            info = self._finish(entry, state)
        self._finished(entry, info)
        self._dispatch()

    def _finished(self, entry: _Entry, info: JobInfo) -> JobInfo:
        """Outside the lock: complete the job, make the final state visible, announce and return it.

        The completion (delivery, publication of private outputs, finish hook) runs through the job's
        `publisher` in its opening's slot when it has one. Until it returns the job still reads as
        queued or running, so whoever sees it finished can also read its run record.
        """
        if entry.publisher is not None:
            try:
                info = entry.publisher(lambda: self._complete(entry, info))
            except ResultDiscarded as e:
                info = self._discard(entry, str(e))
        else:
            info = self._complete(entry, info)
        with self._lock:
            entry.state = info.state
            entry.finished_at = info.finished_at
            entry.save_error = info.save_error
            entry.finishing = False
        self._emit("job.changed", info)
        with logs.log_context(job=info.id):
            if info.state is JobState.FAILED:
                # The error text may hold a plugin's or a service's own words: diagnostic mode only.
                log.warning("job failed: %s (%s)", entry.plugin.id, entry.error_kind or "failed")
                log.warning("job error: %s", info.error, extra={"raw": True})
            else:
                log.info(
                    "job %s: %s%s", info.state, entry.plugin.id, " (cached)" if entry.cached_from else ""
                )
        entry.done.set()  # `wait` returns only after the record is written
        return info

    def _discard(self, entry: _Entry, reason: str) -> JobInfo:
        """Its opening was retired before the completion ran: remove the private output, end cancelled."""
        with logs.log_context(job=entry.id):
            log.info("job result discarded: its project opening closed before it was published")
        if entry.publish_root is not None:
            shutil.rmtree(entry.job.output_dir, ignore_errors=True)
        with self._lock:
            entry.result = None
            entry.error = reason or "the project closed before the result was saved"
            entry.error_kind = "discarded"
            return self._finish(entry, JobState.CANCELLED)

    def _complete(self, entry: _Entry, info: JobInfo) -> JobInfo:
        """The completion: deliver, publish private outputs, run the finish hook (in the owner's slot)."""
        if entry.deliver and info.state is JobState.SUCCEEDED:
            try:
                delivered = dict(entry.deliver(info))
            except DeliveryRefused as e:
                # Its project is gone, not its result: kept, with the run record, reporting why.
                with logs.log_context(job=info.id):
                    log.info("job result kept but not delivered: its delivery was refused")
                with self._lock:
                    assert entry.result is not None
                    entry.result = entry.result.model_copy(
                        update={"data": {**entry.result.data, DATA_UNDELIVERED: str(e) or "not delivered"}}
                    )
                    info = self._finish(entry, JobState.SUCCEEDED)
            except Exception as e:
                with self._lock:
                    entry.error = str(e) or type(e).__name__
                    entry.error_kind = f"delivery {type(e).__name__}"
                    info = self._finish(entry, JobState.FAILED)
                # Only the job's own folder: a cached result's outputs belong to the earlier run.
                shutil.rmtree(entry.job.output_dir, ignore_errors=True)
            else:
                with self._lock:
                    assert entry.result is not None
                    entry.result = entry.result.model_copy(
                        update={"data": {**entry.result.data, **delivered}}
                    )
                    info = self._finish(entry, JobState.SUCCEEDED)
        if entry.on_finished or entry.publish_root is not None:
            info, save_error = self._run_hook(entry, info)
            if save_error is not None:
                # Outputs stay; the job reads finished but says its results are not saved.
                info = info.model_copy(update={"save_error": save_error})
        return info

    def _publish_outputs(self, entry: _Entry, info: JobInfo) -> JobInfo:
        """Move a succeeded job's private output folder to `publish_root/<job id>` (once).

        `publish_root/<job id>` appears whole or not at all, and a failure leaves the private files, so
        `save_again` can do it anew. A failed copy from another drive is removed again; what cannot
        be removed (a file in it is open) stays under its own `.copying-` name, is never read as a result
        and does not block the next try.
        """
        root = entry.publish_root
        private = entry.job.output_dir
        if root is None or info.state is not JobState.SUCCEEDED or entry.cached_from is not None:
            return info
        public = root / entry.id
        if private == public:
            return info
        public.parent.mkdir(exist_ok=True)  # `runs/` of an existing project folder; never the project
        private_resolved = private.resolve()
        try:
            os.rename(private, public)
        except OSError:
            # Private storage on another drive: copy beside the final place, and give the copy its name
            # once it is whole. Its own name is new each time, so what is removed is only this copy.
            staged = root / f".{entry.id}.copying-{uuid.uuid4().hex[:8]}"
            try:
                _copy_folder(private, staged)
                rename_folder(staged, public)  # waits for a file that is briefly open, e.g. scanned
            except BaseException:
                shutil.rmtree(staged, ignore_errors=True)
                left = "part of the copy is still in runs/" if staged.exists() else "the copy was removed"
                with logs.log_context(job=entry.id):
                    log.warning("job outputs could not be copied into the project; %s", left)
                raise
            shutil.rmtree(private, ignore_errors=True)
        with self._lock:
            assert entry.result is not None
            outputs = [public / Path(o).relative_to(private_resolved) for o in entry.result.outputs]
            entry.result = entry.result.model_copy(update={"outputs": outputs})
            entry.job = entry.job.model_copy(update={"output_dir": public})
        # Only where the files are changes: when the job finished is decided already, also when
        # `save_again` publishes long after it.
        info = info.model_copy(update={"outputs": outputs, "output_dir": public})
        with logs.log_context(job=entry.id):
            log.info("job outputs published into the project")
        return info

    def _run_hook(self, entry: _Entry, info: JobInfo) -> tuple[JobInfo, str | None]:
        """Publish private outputs and run the finish hook; return the snapshot and None when both
        succeeded, else the job's `save_error`."""
        try:
            info = self._publish_outputs(entry, info)
            if entry.on_finished is not None:
                entry.on_finished(info)
        except Exception as e:  # recording problems must not break the queue
            with logs.log_context(job=info.id):
                log.warning("job %s: saving its results failed (%s)", info.state, logs.describe_error(e))
                logs.log_error_detail(log, e)
            return info, _save_error(e)
        return info, None

    def follow_project(self, job_id: str, runs_root: Path) -> JobInfo:
        """Point a finished job at its project's new folder, `runs_root`'s parent.

        Save as copies a project and keeps its opening, but its jobs were submitted for the old folder.
        This maps where the job publishes, its outputs and its inputs to the same project-relative paths
        in the new folder. Outputs still in private storage stay there, to be published into the new
        folder. No file is written, moved or removed. A job already of that folder is left as it is.

        Call in the slot of the opening the job belongs to, after checking that it is the job's own:
        this does not know whose job it is.

        Args:
            job_id: A finished job of the open project opening.
            runs_root: The open project's `runs` folder.

        Returns:
            The job's snapshot afterwards.

        Raises:
            JobError: The job is not finished or is being saved, or one of its outputs is not in the new
                folder; nothing is changed then.
        """
        with self._lock:
            entry = self._entry(job_id)
            if not entry.state.finished or entry.finishing or entry.saving:
                raise JobError(f"job {job_id} is not finished")
            info, job, result = entry.info(), entry.job, entry.result
        old_runs = info.publish_root if info.publish_root is not None else info.output_dir.parent
        if old_runs.resolve() == runs_root.resolve():
            return info
        old_folder, new_folder = old_runs.parent.resolve(), runs_root.parent

        def moved(path: Path) -> Path:
            resolved = Path(path).resolve()
            if not resolved.is_relative_to(old_folder):  # private storage: not part of the project
                return path
            return new_folder / resolved.relative_to(old_folder)

        if result is not None and info.state is JobState.SUCCEEDED:
            outputs = [moved(Path(o)) for o in result.outputs]
            missing = [o.name for o in outputs if not o.exists()]
            if missing:
                with logs.log_context(job=job_id):
                    log.warning("job not moved to its project's new folder: %d file(s) missing", len(missing))
                raise JobError(
                    f"the results of job {job_id} cannot be used: {missing[0]!r} is not in the project folder"
                )
            result = result.model_copy(update={"outputs": outputs})
        job = job.model_copy(
            update={"input": map_input_paths(job.input, moved), "output_dir": moved(job.output_dir)}
        )
        with self._lock:
            entry.job, entry.result = job, result
            if entry.publish_root is not None:
                entry.publish_root = runs_root
            info = entry.info()
        with logs.log_context(job=job_id):
            log.info("job now belongs to the folder Save as gave its project")
        return info

    def save_again(self, job_id: str) -> JobInfo:
        """Run a finished job's finish hook again.

        This writes its run record and attaches its outputs once the cause of the failure (a full
        disk) is fixed. The plugin does not run again.

        Args:
            job_id: A finished job whose `save_error` is set.

        Returns:
            The job's snapshot afterwards: `save_error` is None when saving succeeded this time.

        Raises:
            JobError: The job's results are saved already, or are being saved.
        """
        with self._lock:
            entry = self._entry(job_id)
            if (
                entry.finishing
                or entry.save_error is None
                or (entry.on_finished is None and entry.publish_root is None)
            ):
                raise JobError(f"job {job_id} has no unsaved results")
            if entry.saving:
                raise JobError(f"the results of job {job_id} are being saved")
            entry.saving = True
            info = entry.info()
        with logs.log_context(job=job_id):
            log.info("job %s: saving its results again", info.state)
        save_error: str | None = info.save_error
        try:
            info, save_error = self._run_hook(entry, info)
        finally:
            with self._lock:
                entry.saving = False
                entry.save_error = save_error
                info = entry.info()
        if save_error is None:
            with logs.log_context(job=job_id):
                log.info("job %s: results saved", info.state)
        self._emit("job.changed", info)
        return info

    def _finish(self, entry: _Entry, state: JobState) -> JobInfo:
        """Under the lock: decide the final state and return the final snapshot (see `_finished`)."""
        entry.finishing = True
        visible = entry.state
        entry.state, entry.finished_at = state, _now()
        info = entry.info()
        entry.state, entry.finished_at = visible, None
        return info

    def _report(self, entry: _Entry, fraction: float, message: str) -> None:
        now = time.monotonic()
        with self._lock:
            entry.progress = fraction
            entry.message = message
            if now - entry.last_progress_event < PROGRESS_INTERVAL and fraction < 1.0:
                return
            entry.last_progress_event = now
            info = entry.info()
        self._emit("job.progress", info)

    def _forget_old(self) -> None:
        """Under the lock: forget the oldest finished jobs beyond `MAX_FINISHED`.

        Jobs with unsaved results are neither forgotten nor counted: counting them would push out
        newer jobs instead.
        """
        finished = [e.id for e in self._jobs.values() if e.state.finished and not e.holds_unsaved_results]
        for job_id in finished[: max(0, len(finished) - MAX_FINISHED)]:
            del self._jobs[job_id]

    def _emit(self, kind: str, info: JobInfo) -> None:
        if self._on_event:
            with contextlib.suppress(Exception):  # a broken listener must not break the queue
                self._on_event(kind, info)


def _check_outputs(result: Result, output_dir: Path) -> list[Path]:
    """Absolute output paths; raise if one is missing or outside the job folder."""
    root = output_dir.resolve()
    checked = []
    for out in result.outputs:
        path = (output_dir / out).resolve() if not out.is_absolute() else out.resolve()
        if not path.is_relative_to(root):
            raise ValueError(f"output outside the job folder: {out}")
        if not path.is_file():
            raise ValueError(f"output file missing: {out}")
        checked.append(path)
    return checked
