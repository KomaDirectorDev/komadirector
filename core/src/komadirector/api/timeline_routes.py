"""Timeline editing and export routes."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from fastapi import APIRouter
from pydantic import JsonValue

from .. import plugins as pl
from ..jobs import DeliveryRefused, JobError, JobInfo, JobNotFoundError, JobState
from ..project import timeline as timeline_ops
from ..project.model import (
    TimelineField,
)
from ..runs import RUNS_FOLDER
from .job_routes import JobSubmission, resolve_job_input
from .models import (
    DroppedTimelineEdit,
    ErrorResponse,
    FolderRequest,
    GapDurationRequest,
    JobView,
    ProjectView,
    SavedTimelineExport,
    SaveTimelineExportRequest,
    TimelineBuildView,
    TimelineExportRequest,
    TimelineItemEditRequest,
    TimelineModelLicence,
)
from .route_support import (
    Auth,
    PluginNotFoundError,
    follow_save_as,
    job_view,
    project_changed,
    project_view,
)
from .state import (
    CoreState,
)

logger = logging.getLogger(__name__)


def _save_export_to(state: CoreState, destination: Path) -> Callable[[JobInfo], Mapping[str, JsonValue]]:
    """A job's `deliver` hook that saves its video at `destination`.

    It runs in the completion operation of the opening that asked for it, so a render finishing after
    a switch or reopen never reaches here (its result is discarded). The copy is staged beside the
    destination and published by an atomic rename inside that operation.
    """

    def deliver(info: JobInfo) -> Mapping[str, JsonValue]:
        if not info.outputs:
            raise JobError("the render made no file to save")
        if not state.in_slot():
            logger.warning("export not delivered: its project opening is no longer open")
            raise DeliveryRefused("the project changed while the video was rendered; it was not saved")
        saved = timeline_ops.save_export(info.outputs[0], destination)
        logger.info("export delivered: %s", saved.name)
        return {timeline_ops.DATA_DESTINATION: str(saved)}

    return deliver


def create_router(state: CoreState, submission: JobSubmission) -> APIRouter:
    """The timeline routes: build, item edits, export and saving a finished export."""
    router = APIRouter()

    @router.post("/timeline/build", dependencies=[Auth], tags=["project"])
    @state.operation("timeline.build")
    def build_timeline(body: FolderRequest) -> TimelineBuildView:
        """Replace the saved timeline with the current cut order and chosen still images.

        Author edits are kept; `droppedEdits` lists edited items that are no longer on the timeline."""
        with state.project() as op:
            if body.folder != str(op.folder):
                raise timeline_ops.TimelineError("the open project changed")
            rebuilt = timeline_ops.build_timeline(op)
            view = project_view(op)
        if rebuilt.changed:
            project_changed(state, "timeline.build", opening=op.opening)
        dropped = [DroppedTimelineEdit(ref=d.ref, edited=d.edited) for d in rebuilt.dropped]
        return TimelineBuildView(**dict(view), dropped_edits=dropped)

    @router.put("/timeline/items/{index}", dependencies=[Auth], tags=["project"])
    @state.operation("timeline.edit")
    def edit_timeline_item(index: int, body: TimelineItemEditRequest) -> ProjectView:
        """Set or reset the duration, motion, focus and transition of one timeline item (FR-14), or the
        fit and retime of a clip item.

        Edited properties are saved in project.json and kept when the timeline is rebuilt."""
        values: dict[TimelineField, Any] = {
            "durationFrames": body.duration_frames,
            "motion": body.motion,
            "focus": body.focus,
            "transition": body.transition,
            "fit": body.fit,
            "retime": body.retime,
        }
        changes = {field: value for field, value in values.items() if value is not None}
        with state.project() as op:
            if body.folder != str(op.folder):
                raise timeline_ops.TimelineConflictError("the open project changed")
            edited = timeline_ops.edit_item(op, index, body.ref, changes, body.reset)
            view = project_view(op)
        if edited:
            project_changed(state, "timeline.edit", opening=op.opening)
        return view

    @router.put("/gaps/{after}/{before}/duration", dependencies=[Auth], tags=["project"])
    @state.operation("timeline.gap-duration")
    def set_gap_duration(after: str, before: str, body: GapDurationRequest) -> ProjectView:
        """Set the total length of a root gap on the timeline (docs/plan.md §7, rule 1 & 3).

        Later items ripple by the difference while accepted keys keep their offsets inside the gap.
        Refuses shortening that pushes any key outside its gap or out of order."""
        with state.project() as op:
            if body.folder != str(op.folder):
                raise timeline_ops.TimelineConflictError("the open project changed")
            edited = timeline_ops.set_gap_duration(op, after, before, body.duration_frames)
            view = project_view(op)
        if edited:
            project_changed(state, "timeline.edit", opening=op.opening)
        return view

    @router.get("/timeline/model-licences", dependencies=[Auth], tags=["project"])
    def timeline_model_licences() -> list[TimelineModelLicence]:
        """Read the recorded model or service licences for the media on the saved timeline."""
        with state.project(read_only=True) as op:
            paths = timeline_ops.render_image_paths(op.project)
            copied_from = {
                step.output: step.run_id
                for cut in op.project.cuts
                for step in cut.preprocess
                if step.output and step.run_id
            }
            runs = state.runs()
        dependencies = {
            (record.plugin_id, record.model, record.model_licence or pl.ModelLicence(status="unknown"))
            for record in runs.media_provenance(paths, copied_from)
        }
        return [
            TimelineModelLicence(plugin_id=plugin_id, model=model, licence=licence)
            for plugin_id, model, licence in sorted(
                dependencies, key=lambda entry: (entry[0], entry[1] or "", entry[2].model_dump_json())
            )
            if licence.status != "none"
        ]

    @router.post("/timeline/export", dependencies=[Auth], tags=["project"])
    @state.operation("timeline.export")
    def export_timeline(body: TimelineExportRequest) -> JobView:
        """Render the saved timeline with a `render` plugin (FR-17): a job whose output is the video.

        The core writes the timeline as a `RenderTimeline` under `renders/` and submits it with the
        project's size and fps unless the request gives others. Another fps keeps each item's
        playback time: durations are rescaled to whole frames at that fps. Progress, cancel and the result
        come through the job API like any other job. With `destination` the finished video is also
        saved there before the job reads as succeeded; when that fails, the job fails with the reason.

        One operation: the manifest is prepared, published as this admission's own immutable file and
        enqueued together; a refused admission removes only that file.
        """
        destination = timeline_ops.export_destination(body.destination) if body.destination else None
        with state.project() as op:
            if body.folder != str(op.folder):
                raise timeline_ops.TimelineError("the open project changed")
            plugin = state.plugins.get(body.plugin_id)
            if plugin is None:
                raise PluginNotFoundError(f"no plugin {body.plugin_id!r}")
            if pl.Role(plugin.role) is not pl.Role.RENDER:
                raise JobError(f"{body.plugin_id} is a {plugin.role} plugin, expected render")
            project_settings = op.project.settings
            fps = body.fps or project_settings.fps
            content_rel, text = timeline_ops.render_timeline_text(op, fps)
            rel = timeline_ops.publish_admission_manifest(op, content_rel, text)
            raw: dict[str, JsonValue] = {
                "timeline": rel,
                "width": body.width or project_settings.width,
                "height": body.height or project_settings.height,
                "fps": fps,
            }
            try:
                info = submission.submit(
                    body.plugin_id,
                    lambda current, role: resolve_job_input(current, role, raw),
                    body.settings,
                    0,  # render plugins do not use the seed; a fixed one keeps the cache key stable
                    body.tag,
                    use_cache=body.use_cache,
                    deliver=_save_export_to(state, destination) if destination else None,
                )
            except BaseException:
                op.resolve(rel).unlink(missing_ok=True)  # only this admission's own manifest
                logger.info("export refused: the render timeline it wrote was removed")
                raise
        return job_view(info)

    @router.post(
        "/timeline/export/{job_id}/save",
        dependencies=[Auth],
        tags=["project"],
        responses={404: {"model": ErrorResponse, "description": "Render job not found"}},
    )
    @state.operation("timeline.export-save")
    def save_timeline_export(job_id: str, body: SaveTimelineExportRequest) -> SavedTimelineExport:
        """Save a finished render at the exact destination confirmed by the user."""
        destination = timeline_ops.export_destination(body.destination)
        # File names only: a full path names the user and their folders (docs/logging.md).
        logger.info("saving timeline export job=%s destination=%s", job_id, destination.name)
        with state.project() as op:
            if body.folder != str(op.folder):
                logger.warning("save timeline export refused: open project changed job=%s", job_id)
                raise timeline_ops.TimelineError("the open project changed")
            record = state.runs().get(job_id)
            if record is not None:
                if record.role != pl.Role.RENDER or record.state != JobState.SUCCEEDED or not record.outputs:
                    logger.warning(
                        "save timeline export refused: run record not savable job=%s role=%s state=%s",
                        job_id,
                        record.role,
                        record.state,
                    )
                    raise timeline_ops.TimelineError("the job has no finished render to save")
                output = op.resolve(record.outputs[0])
                source = "run_record"
            else:
                job = state.jobs.get(job_id)
                if job.scope is not None and job.scope != op.opening:
                    logger.warning("save timeline export refused: job of another opening job=%s", job_id)
                    raise JobNotFoundError(f"no job {job_id!r}")
                if job.role != pl.Role.RENDER or job.state != JobState.SUCCEEDED or not job.outputs:
                    logger.warning(
                        "save timeline export refused: job not savable job=%s role=%s state=%s",
                        job_id,
                        job.role,
                        job.state,
                    )
                    raise timeline_ops.TimelineError("the job has no finished render to save")
                output = follow_save_as(state, op, job).outputs[0]
                source = "job"
            if not output.resolve().is_relative_to(op.folder.resolve() / RUNS_FOLDER):
                logger.warning("save timeline export refused: outside open project job=%s", job_id)
                raise timeline_ops.TimelineError("the render does not belong to the open project")
            if not output.is_file():
                logger.warning("save timeline export refused: output file missing job=%s", job_id)
                raise timeline_ops.TimelineError("the rendered video file is no longer in the project")
            saved = timeline_ops.save_export(output, destination, exact=True)
        logger.info("saved timeline export job=%s source=%s destination=%s", job_id, source, saved.name)
        return SavedTimelineExport(destination=str(saved))

    return router
