"""Job submission, queue and run-history routes."""

from __future__ import annotations

import dataclasses
import logging
import secrets
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, cast

from fastapi import APIRouter, Request
from pydantic import JsonValue, ValidationError

from .. import plugins as pl
from ..assistant.grants import Effects
from ..jobs import (
    DATA_UNDELIVERED,
    FILLS_GAP,
    ClearedJobs,
    JobError,
    JobInfo,
    JobNotFoundError,
    JobState,
    Stage,
    map_input_paths,
)
from ..jobs import JobRequest as QueuedRequest
from ..project import gaps as gap_ops
from ..project import store
from ..project import timeline as timeline_ops
from ..project.errors import ProjectError
from ..project.model import (
    check_relative,
)
from ..runs import RUNS_FOLDER, GapRoute, RecordGapClass, RunRecord
from ..stages import preview_overrides, settings_diff
from .models import (
    CancelJobsRequest,
    CancelJobsView,
    FinalizeRequest,
    JobRequest,
    JobsClearedView,
    JobsView,
    JobView,
    QueueView,
    RunsView,
)
from .route_support import (
    Auth,
    PluginNotFoundError,
    follow_save_as,
    job_view,
    note_effects,
    project_changed,
)
from .state import (
    OPENING_NONE,
    CoreState,
)

log = logging.getLogger(__name__)


def in_scope(info: JobInfo, scope: str | None) -> bool:
    """Whether a job belongs in the job list of the project opening `scope`: it was submitted
    there, or outside any project opening."""
    return info.scope is None or info.scope == scope


def rebase_request(request: QueuedRequest, op: store.OpenProject) -> QueuedRequest:
    """Map a job submitted before Save as copied the project to the open folder.

    Its input files and output folder named the old folder; they become the same project-relative paths
    in the open one. A request already for the open folder, or one with a path outside its old folder, is
    returned as it is (the caller then refuses it).
    """
    runs = op.resolve(RUNS_FOLDER).resolve()
    if request.output_root.resolve() == runs:
        return request
    old_root = request.output_root.parent

    def moved(path: Path) -> Path:
        return op.resolve(path.relative_to(old_root).as_posix())

    try:
        rebased = map_input_paths(request.input, moved)
    except (ValueError, ProjectError):
        return request
    return dataclasses.replace(request, input=rebased, output_root=runs)


def _reused(result: pl.Result) -> pl.Result:
    """An earlier run's result for a cache hit, without where that run's export was saved."""
    dropped = (timeline_ops.DATA_DESTINATION, DATA_UNDELIVERED)
    data = {k: v for k, v in result.data.items() if k not in dropped}
    return result.model_copy(update={"data": data})


def _check_timeline_images(op: store.OpenProject, timeline: Path) -> None:
    """Every file of a render timeline (images; clips and backdrops in v2) is an existing file
    inside the project folder."""
    try:
        files = pl.load_render_timeline(timeline).files()
    except (OSError, ValueError) as e:
        raise JobError(f"invalid render timeline: {e}") from None
    for file in files:
        try:
            rel = file.resolve().relative_to(op.folder.resolve()).as_posix()
            check_relative(rel)
            path = op.resolve(rel)
        except (ValueError, ProjectError):
            raise JobError(f"timeline file is outside the project folder: {file}") from None
        if not path.is_file():
            raise JobError(f"timeline file not found: {rel}")


def resolve_job_input(op: store.OpenProject, role: pl.Role, raw: dict[str, JsonValue]) -> pl.JobInput:
    """Validate a role input from the API and turn its project-relative paths into absolute ones."""
    try:
        parsed = pl.ROLE_INPUTS[role].model_validate(raw)
    except ValidationError as e:
        raise JobError(f"invalid {role} input: {e}") from None

    def resolve(value: object) -> Path:
        if not isinstance(value, str):
            raise JobError(f"input path must be a string: {value!r}")
        try:
            check_relative(value)
        except ValueError as e:
            raise JobError(str(e)) from None
        path = op.resolve(value)
        if not path.is_file():
            raise JobError(f"input file not found: {value}")
        return path

    updates: dict[str, Any] = {}
    for name in type(parsed).model_fields:
        value = getattr(parsed, name)
        if isinstance(value, Path):
            updates[name] = resolve(raw[name])
        elif isinstance(value, tuple) and value and all(isinstance(v, Path) for v in value):
            items = raw[name]
            assert isinstance(items, list)
            updates[name] = tuple(resolve(v) for v in items)
    result = parsed.model_copy(update=updates)
    if isinstance(result, pl.RenderInput):
        _check_timeline_images(op, result.timeline)
    return result  # type: ignore[return-value]


class JobSubmission:
    """Submit jobs and keep delivery callbacks available for retry."""

    def __init__(self, state: CoreState) -> None:
        self.state = state
        self.deliveries: dict[str, Callable[[JobInfo], Mapping[str, JsonValue]]] = {}

    def submit(
        self,
        plugin_id: str,
        job_input: Callable[[store.OpenProject, pl.Role], pl.JobInput],
        settings_values: dict[str, Any],
        seed: int,
        tag: str,
        *,
        gap: tuple[str, str] | None = None,
        use_cache: bool = True,
        retry_of: str | None = None,
        previous_settings: dict[str, Any] | None = None,
        stage: Stage = "final",
        preview_values: dict[str, Any] | None = None,
        final_settings: dict[str, Any] | None = None,
        follows: str | None = None,
        suggested_plugin: str | None = None,
        deliver: Callable[[JobInfo], Mapping[str, JsonValue]] | None = None,
    ) -> JobInfo:
        """Queue a job for the open project opening; call in its owner's slot (a W operation).

        Everything runs in that one slot (docs/design/project-opening-queue.md): owned lookup, trust,
        input selection and hashing, then admission with the exact plugin instance selected here, so
        nothing can change in between. The job runs in private storage; its
        completion is a message to this owner, which publishes the outputs and run record only while
        the owner is live.

        A job of the assistant without the user's consent to an external job is held to the facts its
        grant was given for (`CoreState.job_limit`), from here to its run.
        """
        state = self.state
        state.connections.refresh()  # the job uses the saved values if they can be read by now
        with state.project() as op:
            entry = state.plugins.get_entry(plugin_id)
            if entry is None:
                raise PluginNotFoundError(f"no plugin {plugin_id!r}")
            plugin = entry.plugin
            state.check_job_plugin(entry)
            local_only = state.job_limit()
            if local_only is not None:
                pl.require_local(plugin, local_only)
            if entry.source is pl.Source.PROJECT and pl.is_workflow_editable(plugin):
                safety = cast(pl.WorkflowEditable, plugin).check_workflow_safety()
                if not safety.ok:
                    blocked = ", ".join(f"{n.class_type} ({n.reason})" for n in safety.blocked_nodes)
                    raise JobError(
                        f"project-local workflow pack {plugin_id!r} cannot run because it contains "
                        f"blocked nodes: {blocked}"
                    )
                if not state.trust.is_trusted(plugin_id, safety.workflow_hash, safety.mapping_hash):
                    overrides = state.plugins.base_get(plugin_id) is not None
                    role_desc = (
                        f"Project-local workflow pack {plugin_id!r} replaces the base plugin"
                        if overrides
                        else f"Project-local workflow pack {plugin_id!r}"
                    )
                    raise pl.ProjectPluginUntrustedError(
                        f"{role_desc} and has not been confirmed on this machine yet. "
                        f"Contents: {safety.summary}. "
                        f"Confirm it via POST /plugins/{plugin_id}/trust before running."
                    )
            diff: dict[str, JsonValue] = {}
            try:
                settings = pl.validate_settings(plugin, settings_values, local_only=local_only)
                if stage == "preview":
                    # The final's settings are what the caller asked for; the preview's differ in what the
                    # plugin (and the caller) declare cheaper. Both are validated before anything is queued.
                    final_settings = settings.model_dump(mode="json")
                    preview = {**final_settings, **preview_overrides(plugin), **(preview_values or {})}
                    settings = pl.validate_settings(plugin, preview, local_only=local_only)
                    settings_values = settings.model_dump(mode="json")
                    diff = settings_diff(settings_values, final_settings)
                elif follows is not None:
                    diff = settings_diff(previous_settings or {}, settings.model_dump(mode="json"))
            except ValidationError as e:
                raise JobError(f"invalid settings for {plugin_id}: {e}") from None
            inp = job_input(op, pl.Role(plugin.role))
            limits = pl.motion_limits(plugin)
            # Refuse before queueing what the model cannot make, not after a long run.
            if (
                limits is not None
                and isinstance(inp, pl.MotionInput)
                and (problems := limits.problems(inp.duration_frames))
            ):
                raise JobError(f"{plugin_id}: {'; '.join(problems)}")
            if isinstance(inp, pl.RenderInput) and (
                problems := pl.render_problems(plugin.capabilities, pl.load_render_timeline(inp.timeline))
            ):
                # A renderer that cannot read clips would fail at the end or, worse, skip them.
                raise JobError(f"{plugin_id}: {'; '.join(problems)}")
            if getattr(inp, "mask", None) is not None and "mask" not in plugin.capabilities:
                # A plugin without the capability would ignore the mask and redo the whole image.
                raise JobError(f"{plugin_id} cannot regenerate a masked area (no `mask` capability)")
            route: GapRoute | None = None
            if gap is not None:
                gap_ops.require_pair(op.project, gap[0], gap[1])
                if tag == "":
                    tag = f"gap {gap[0]}→{gap[1]}"
                if plugin.role in (pl.Role.GENERATE, pl.Role.MOTION):
                    # The class the author saw when choosing the engine, not the one when it finishes.
                    target = gap_ops.find_gap(op.project, gap[0], gap[1])
                    route = GapRoute(
                        gap=gap,
                        gap_class=RecordGapClass.model_validate(target.gap_class.model_dump())
                        if target is not None and target.gap_class is not None
                        else None,
                        suggested=suggested_plugin,
                        chosen=plugin_id,
                        followed=None if suggested_plugin is None else suggested_plugin == plugin_id,
                    )
            runs = state.runs()
            opening = op.opening
            try:
                key = runs.cache_key(plugin, inp, settings, seed)
            except FileNotFoundError as e:
                raise JobError(
                    "a job input disappeared while the job was being prepared; submit it again"
                ) from e
            hit = runs.lookup(key.key) if use_cache else None
            if hit is not None and not runs.outputs_available(hit):
                hit = None

            def record(info: JobInfo) -> None:
                # In this opening's slot (the completion message, or saving the results again): the owner
                # is live. Its run records are looked up now: Save as may have changed the folder since
                # the job was admitted.
                with state.project() as current_op:
                    rec = state.runs().record(info, plugin, key, route)
                    if (
                        gap is not None
                        and info.role is pl.Role.PROMPT
                        and info.state is JobState.SUCCEEDED
                        and "gap_class" in plugin.capabilities  # only a declared classifier sets the class
                    ):
                        classify(current_op, rec, gap)
                    if (
                        gap is not None
                        and stage == "final"  # a preview is a candidate only when the author keeps it
                        and info.state is JobState.SUCCEEDED
                        and rec.outputs
                        and info.role in FILLS_GAP
                    ):
                        project = current_op.project
                        known = {c.id for c in project.cuts} | {k.id for k in project.keys}
                        if gap[0] in known and gap[1] in known and gap[0] != gap[1]:
                            gap_ops.attach_run_record(current_op, gap[0], gap[1], rec)
                            project_changed(state, "gaps.run", opening=opening)

            def classify(current_op: store.OpenProject, rec: RunRecord, gap: tuple[str, str]) -> None:
                """A prompt plugin's `gap_class` becomes the gap's class unless the author set one."""
                value = rec.data.get(pl.DATA_GAP_CLASS)
                if value not in pl.GAP_CLASSES:
                    return
                project = current_op.project
                known = {c.id for c in project.cuts} | {k.id for k in project.keys}
                if gap[0] not in known or gap[1] not in known or gap[0] == gap[1]:
                    return
                before = current_op.project
                gap_ops.set_gap_class(
                    current_op,
                    gap[0],
                    gap[1],
                    value,
                    by=f"{rec.plugin_id}@{rec.plugin_version}",
                    run_id=rec.id,
                )
                if current_op.project is not before:
                    project_changed(state, "gaps.class", opening=opening)

            info = state.jobs.submit(
                plugin_id,
                inp,
                output_root=state.job_private_root(),
                settings=settings_values,
                seed=seed,
                tag=tag,
                gap=gap,
                cached=_reused(runs.cached_result(hit)) if hit else None,
                cached_from=hit.id if hit else None,
                retry_of=retry_of,
                stage=stage,
                follows=follows,
                settings_diff=diff,
                final_settings=final_settings,
                suggested_plugin=suggested_plugin,
                on_finished=record,
                deliver=deliver,
                scope=opening,
                plugin=plugin,
                publish_root=op.resolve(RUNS_FOLDER),
                publisher=state.completion_publisher(),
                local_only=local_only,
            )
            log.info("jobs: %s admitted for %s", info.id, plugin_id)
            state.commit_effect()  # an admitted job is the change: an assistant step is spent by it
            if deliver is not None:
                self.deliveries[info.id] = deliver
            return info


def create_router(state: CoreState, submission: JobSubmission) -> APIRouter:
    """The job routes: submit, list, pause, retry, cancel, finalize, save again, run history.

    Each is scoped to the open project opening (docs/design/project-opening.md).
    """
    router = APIRouter()

    def queue_changed(opening: str) -> None:
        # The pause is global; the opening names where the command came from.
        state.events.publish({"type": "queue.changed", "paused": state.jobs.paused, "opening": opening})

    def opening_of(op: store.OpenProject | None) -> str:
        return op.opening if op is not None else OPENING_NONE

    def owned_job(job_id: str, op: store.OpenProject | None) -> JobInfo:
        """A job of the open opening (or of none); another opening's job is not found (404)."""
        info = state.jobs.get(job_id)
        if info.scope is not None and info.scope != opening_of(op):
            log.info("jobs: job %s is of another project opening", job_id)
            raise JobNotFoundError(f"no job {job_id!r}")
        return info

    @router.post("/jobs", dependencies=[Auth], tags=["jobs"])
    @state.operation("jobs.submit")
    def submit_job(body: JobRequest, request: Request) -> JobView:
        if body.suggested_plugin is not None and state.plugins.get(body.suggested_plugin) is None:
            raise JobError(f"suggested plugin {body.suggested_plugin!r} is not installed")
        base_run, base_settings = None, None
        if body.gap is not None and getattr(request.state, "assistant_grant", None):
            # What an assistant's generate run is compared with in its record: the gap's last run of
            # the same plugin, or the plugin's defaults.
            base_run, base_settings = _base_run(body.plugin_id, body.gap)
        info = submission.submit(
            body.plugin_id,
            lambda op, role: resolve_job_input(op, role, body.input),
            body.settings,
            body.seed if body.seed is not None else secrets.randbelow(2**32),
            body.tag,
            gap=body.gap,
            use_cache=body.use_cache,
            stage=body.stage,
            preview_values=body.preview_settings,
            suggested_plugin=body.suggested_plugin if body.gap is not None else None,
        )

        def note(effects: Effects) -> None:
            effects.runs.append(info.id)
            if body.gap is not None:
                effects.base_run, effects.base_settings = base_run, base_settings

        note_effects(state, request, note)
        return job_view(info)

    def _base_run(plugin_id: str, gap: tuple[str, str]) -> tuple[str | None, dict[str, Any] | None]:
        with state.project() as op:
            target = gap_ops.find_gap(op.project, gap[0], gap[1])
        runs = [r for r in (target.runs if target else []) if r.plugin.rsplit("@", 1)[0] == plugin_id]
        parts = runs[-1].outputs[0].split("/") if runs and runs[-1].outputs else []  # runs/<job id>/...
        record = state.runs().get(parts[1]) if len(parts) > 2 and parts[0] == RUNS_FOLDER else None
        if record is not None:
            return record.id, dict(record.settings)
        plugin = state.plugins.get(plugin_id)
        return None, (pl.default_settings(plugin) or {}) if plugin is not None else {}

    def listed() -> JobsView:
        """The jobs of the open project opening, and whether the queue is paused."""
        jobs = state.jobs
        with state.guard(write=False) as op:
            scope = op.opening if op is not None else None
        return JobsView(jobs=[job_view(i) for i in jobs.list() if in_scope(i, scope)], paused=jobs.paused)

    @router.get("/jobs", dependencies=[Auth], tags=["jobs"])
    def list_jobs() -> JobsView:
        """Jobs of the open project opening (`jobScope`): a previous project's jobs are not listed."""
        return listed()

    @router.post("/jobs/pause", dependencies=[Auth], tags=["jobs"])
    def pause_queue() -> QueueView:
        """Queued jobs stay queued until the queue is resumed; running jobs go on. The pause is global:
        the request is validated at admission (an expected opening, or `none`, that is no longer open
        answers 409), then paused at once."""
        jobs = state.jobs
        opening = state.admission_check(allow_saving=True)
        jobs.pause()
        log.info("jobs: queue paused")
        queue_changed(opening)
        return QueueView(paused=True)

    @router.post("/jobs/resume", dependencies=[Auth], tags=["jobs"])
    def resume_queue() -> QueueView:
        """Queued jobs start again. Global, checked against the expected opening like pause."""
        jobs = state.jobs
        opening = state.admission_check(allow_saving=True)
        jobs.resume()
        log.info("jobs: queue resumed")
        queue_changed(opening)
        return QueueView(paused=False)

    @router.post("/jobs/clear", dependencies=[Auth], tags=["jobs"])
    @state.operation("jobs.clear", allow_saving=True)
    def clear_finished_jobs() -> JobsClearedView:
        """Remove the open opening's finished jobs from the list; their outputs and run records stay.
        Jobs whose results are not saved stay listed and are counted in `keptUnsaved`: save their
        results again (`POST /jobs/{id}/save`), then clear them. Another opening's finished
        jobs stay, and with no project open nothing is removed."""
        jobs = state.jobs
        with state.guard(allow_saving=True) as op:
            cleared = jobs.clear_finished(op.opening) if op is not None else ClearedJobs([], 0)
        log.info(
            "jobs: %d finished job(s) cleared, %d kept with unsaved results",
            len(cleared.removed),
            cleared.kept_unsaved,
        )
        state.events.publish({"type": "jobs.cleared", "ids": cleared.removed, "opening": opening_of(op)})
        now = listed()
        return JobsClearedView(jobs=now.jobs, paused=now.paused, kept_unsaved=cleared.kept_unsaved)

    def _same_inputs(request: QueuedRequest, job_id: str, op: store.OpenProject) -> QueuedRequest:
        """A job is submitted again only in its own project and while its inputs still exist. A job of
        this opening made before Save as runs in the open folder. Returns the request to submit."""
        if request.scope is not None and request.scope != op.opening:
            log.info("jobs: job %s refused: it belongs to another project opening", job_id)
            raise JobError(f"job {job_id} belongs to another project")
        if request.scope is not None:
            rebased = rebase_request(request, op)
            if rebased is not request:
                log.info("jobs: job %s runs again in the folder Save as gave the project", job_id)
            request = rebased
        if request.output_root.resolve() != op.resolve(RUNS_FOLDER).resolve():
            raise JobError(f"job {job_id} belongs to another project")
        for name in type(request.input).model_fields:  # inputs may have been deleted since
            value = getattr(request.input, name)
            paths = value if isinstance(value, tuple) else (value,)
            for path in paths:
                if isinstance(path, Path) and not path.is_file():
                    raise JobError(f"cannot submit job {job_id} again: input {path.name!r} no longer exists")
        return request

    @router.post("/jobs/{job_id}/retry", dependencies=[Auth], tags=["jobs"])
    @state.operation("jobs.retry")
    def retry_job(job_id: str) -> JobView:
        """Submit a failed or cancelled job again: same plugin, input, settings and seed. Only a job of
        the open project opening (`jobScope`) can be retried; one from before Save as runs in the new
        folder. Another opening's job answers 404 before anything about it is read. The job is
        selected and the retry admitted in one operation, so a clear or switch cannot come between
        ."""
        with state.guard() as op:
            owned_job(job_id, op)
            request = state.jobs.request(job_id)
        log.info("jobs: retry of %s requested", job_id)

        def same_project(op: store.OpenProject, role: pl.Role) -> pl.JobInput:
            return _same_inputs(request, job_id, op).input

        # A preview is submitted again from its final settings, with the settings it ran with as its
        # preview values: the retry runs the same preview and its finalize the same final.
        preview = request.stage == "preview" and request.final_settings is not None
        info = submission.submit(
            request.plugin_id,
            same_project,
            dict(request.final_settings or {}) if preview else request.settings,
            request.seed,
            request.tag,
            gap=request.gap,
            retry_of=job_id,
            stage=request.stage,
            preview_values=request.settings if preview else None,
            suggested_plugin=request.suggested_plugin,
            deliver=submission.deliveries.get(job_id),  # an export is saved where its first try was to be
        )
        return job_view(info)

    @router.post("/jobs/cancel", dependencies=[Auth], tags=["jobs"])
    @state.operation("jobs.cancel", allow_saving=True)
    def cancel_jobs(body: CancelJobsRequest) -> CancelJobsView:
        """Cancel many jobs at once; `queuedOnly` is "stop after current". Only jobs of the open
        project opening are cancelled."""
        jobs = state.jobs
        with state.guard(allow_saving=True) as op:
            # With no project open there is no opening whose jobs could be cancelled.
            ids = (
                jobs.cancel_all(queued_only=body.queued_only, gap=body.gap, scope=op.opening)
                if op is not None
                else []
            )
        log.info("jobs: cancel requested for %d job(s)", len(ids))
        return CancelJobsView(cancelled=ids, jobs=[job_view(jobs.get(i)) for i in ids])

    @router.post("/jobs/{job_id}/finalize", dependencies=[Auth], tags=["jobs"])
    @state.operation("jobs.finalize")
    def finalize_job(job_id: str, body: FinalizeRequest) -> JobView:
        """Run the final of a succeeded preview: same plugin, input and seed, full settings.
        Another opening's job answers 404 before anything about it is read; the preview is selected
        and the final admitted in one operation."""
        with state.guard() as op:
            diff = owned_job(job_id, op).settings_diff
            request = state.jobs.preview_request(job_id)
        # What the preview ran with: the final's settings, except where the preview differed.
        previous = {**request.settings, **{k: v["preview"] for k, v in diff.items() if isinstance(v, dict)}}

        def same_project(op: store.OpenProject, role: pl.Role) -> pl.JobInput:
            return _same_inputs(request, job_id, op).input

        info = submission.submit(
            request.plugin_id,
            same_project,
            {**request.settings, **body.settings},
            request.seed,
            request.tag,
            gap=request.gap,
            use_cache=body.use_cache,
            follows=job_id,
            previous_settings=previous,
            suggested_plugin=request.suggested_plugin,
        )
        return job_view(info)

    @router.get("/jobs/{job_id}", dependencies=[Auth], tags=["jobs"])
    def get_job(job_id: str) -> JobView:
        """One job of the open opening; another opening's job answers 404."""
        with state.guard(write=False) as op:
            return job_view(owned_job(job_id, op))

    @router.post("/jobs/{job_id}/save", dependencies=[Auth], tags=["jobs"])
    @state.operation("jobs.save")
    def save_job_results(job_id: str) -> JobView:
        """Save a finished job's results again: write its run record and attach its outputs to
        its gap, after an earlier attempt failed (`saveError`, e.g. a full disk). The plugin does not
        run again. Only a job of the open project opening (`jobScope`); one from before Save as is saved
        in the new folder, or refused when its files are not there. The answer's `saveError` is
        null when saving succeeded this time."""
        log.info("jobs: saving the results of %s again requested", job_id)
        # In the owner's slot to the end: no switch, discard or Save as comes between the checks and
        # the hook's writes.
        with state.project() as op:
            info = state.jobs.get(job_id)
            if info.scope is not None and info.scope != op.job_scope:
                log.info("jobs: save of %s refused: it belongs to another project opening", job_id)
                raise JobError(f"job {job_id} belongs to another project")
            info = follow_save_as(state, op, info)
            runs_root = info.publish_root if info.publish_root is not None else info.output_dir.parent
            if runs_root.resolve() != op.resolve(RUNS_FOLDER).resolve():
                log.info("jobs: save of %s refused: its outputs are not in the open folder", job_id)
                raise JobError(f"job {job_id} belongs to another project")
            saved = state.jobs.save_again(job_id)
        if saved.save_error is not None:
            log.warning("jobs: saving the results of %s failed again", job_id)
        return job_view(saved)

    @router.post("/jobs/{job_id}/cancel", dependencies=[Auth], tags=["jobs"])
    @state.operation("jobs.cancel-one", allow_saving=True)
    def cancel_job(job_id: str) -> JobView:
        """Cancel one job of the open opening; a late id from another opening answers 404."""
        jobs = state.jobs
        with state.guard(allow_saving=True) as op:
            owned_job(job_id, op)
            info = jobs.cancel(job_id)
        log.info("jobs: cancel of %s requested", job_id)
        return job_view(info)

    @router.get("/runs", dependencies=[Auth], tags=["jobs"])
    def list_runs(role: pl.Role | None = None) -> RunsView:
        runs = state.runs().list()
        if role is not None:
            runs = [r for r in runs if r.role == role]
        return RunsView(runs=runs)

    @router.get("/runs/{run_id}", dependencies=[Auth], tags=["jobs"])
    def get_run(run_id: str) -> RunRecord:
        record = state.runs().get(run_id)
        if record is None:
            raise JobNotFoundError(f"no run {run_id!r}")
        return record

    return router
