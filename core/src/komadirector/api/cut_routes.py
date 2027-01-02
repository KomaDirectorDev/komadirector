"""Cut import, ordering and preprocessing routes."""

from __future__ import annotations

import functools
import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, ParamSpec, TypeVar

from fastapi import APIRouter, Request
from pydantic import BaseModel, ValidationError

from .. import plugins as pl
from ..assistant.grants import Effects
from ..jobs import JobError, JobInfo, JobState
from ..project import cuts as cut_ops
from ..project import preprocess as preprocess_ops
from ..project import storyboard_import as sb_import
from ..project import undo as undo_ops
from ..project.errors import ProjectError
from ..project.store import OpenProject
from ..runs import RUNS_FOLDER
from .models import (
    CutsResult,
    CutStepRequest,
    IdsRequest,
    ImportRequest,
    ImportResult,
    MoveRequest,
    OrderRequest,
    PreprocessRunRequest,
    PreprocessRunResult,
    PreprocessStepsRequest,
    ProjectView,
    SkippedFile,
    StoryboardImportRequest,
    StoryboardImportResult,
    UndoImportRequest,
)
from .route_support import (
    Auth,
    PluginNotFoundError,
    job_view,
    note_effects,
    project_changed,
    project_view,
    require_confirmed,
    require_saved_key_names,
)
from .state import (
    CoreState,
    ProjectChangedError,
)

logger = logging.getLogger(__name__)

P = ParamSpec("P")
T = TypeVar("T")


def create_router(state: CoreState) -> APIRouter:
    """The cut routes (import, order, edit, preprocess).

    Each is checked against the expected opening where it commits.
    """
    router = APIRouter()
    import_lock = threading.Lock()

    def one_import(route: Callable[P, T]) -> Callable[P, T]:
        """Refuse a second import at once with 409 while one is queued or running, before it is
        admitted to the queue, where it would otherwise wait behind the first."""

        @functools.wraps(route)
        def guarded(*args: P.args, **kwargs: P.kwargs) -> T:
            if not import_lock.acquire(blocking=False):
                logger.warning("import rejected: another import is already running")
                raise cut_ops.ImportConflictError("another import is already running")
            try:
                return route(*args, **kwargs)
            finally:
                import_lock.release()

        return guarded

    @router.post("/cuts/import", dependencies=[Auth], tags=["cuts"])
    @one_import
    @state.operation("cuts.import_cuts")
    def import_cuts(body: ImportRequest, request: Request) -> ImportResult:
        """Import cut images in batches; each batch commits on its own.

        An assistant's import step is spent by its first committed batch, and the cuts every committed
        batch added are noted on its grant also when a later batch fails, so the change record names
        exactly the cuts that were imported. Progress events carry the opening.
        """
        given = [x for x in (body.files, body.folder, body.zip) if x is not None]
        if len(given) != 1:
            raise cut_ops.CutError("give exactly one of files, folder, zip")
        initial_opening: str | None = None
        with state.project(read_only=True) as before:
            initial_ids = {c.id for c in before.project.cuts}

        @contextmanager
        def locked_project() -> Iterator[OpenProject]:
            nonlocal initial_opening
            with state.project() as op:
                if initial_opening is None:
                    initial_opening = op.opening
                elif op.opening != initial_opening:
                    logger.warning("cut import aborted: open project changed mid-import")
                    raise ProjectChangedError(
                        "the open project changed: this request was made for a project that is no longer open"
                    )
                yield op

        def on_batch(progress: cut_ops.ImportProgress, committed: int) -> None:
            if committed > 0:
                project_changed(state, "cuts.import", opening=initial_opening)
            state.events.publish(
                {
                    "type": "import.progress",
                    "done": progress.done,
                    "total": progress.total,
                    "imported": progress.imported,
                    "skipped": progress.skipped,
                    "opening": initial_opening,
                }
            )

        try:
            result = cut_ops.import_batched(
                locked_project,
                files=[Path(p) for p in body.files] if body.files is not None else None,
                folder=Path(body.folder) if body.folder is not None else None,
                zip_path=Path(body.zip) if body.zip is not None else None,
                index=body.index,
                on_batch=on_batch,
                should_stop=state.stop_requested.is_set,  # a quit stops it at the next file
            )
        finally:
            # The cuts the committed batches added, read in this slot before the grant step is
            # settled: also after a failed later batch (nothing else runs in between).
            try:
                with state.project(read_only=True) as after:
                    new = [c for c in after.project.cuts if c.id not in initial_ids]
            except ProjectError:  # the opening was retired: nothing of it is recorded any more
                new = []
            if new:

                def note(effects: Effects) -> None:
                    effects.cuts += [c.id for c in new]
                    effects.outputs += [c.src for c in new]

                note_effects(state, request, note)
                logger.info("cut import: %d committed cut(s) noted", len(new))
        with locked_project() as op:
            view = project_view(op)
        return ImportResult(
            cuts=result.cuts,
            project=view,
            skipped=[SkippedFile(name=s.name, reason=s.reason) for s in result.skipped],
            replaced_blank=result.replaced_blank,
        )

    @router.post("/cuts/import/undo", dependencies=[Auth], tags=["cuts"])
    @state.operation("cuts.undo_import")
    def undo_import(body: UndoImportRequest) -> ProjectView:
        """Take back an import; send its answer's revision as X-Project-Revision."""
        with state.project() as op:
            cut_ops.undo_import(op, body.ids, restore_blank=body.restore_blank)
            view = project_view(op)
        project_changed(state, "cuts.import-undo", opening=op.opening)
        return view

    @router.post("/cuts/import-storyboard", dependencies=[Auth], tags=["cuts"])
    @one_import
    @state.operation("cuts.import_storyboard")
    def import_storyboard(body: StoryboardImportRequest) -> StoryboardImportResult:
        with state.project() as op:
            result = sb_import.import_storyboard(
                op,
                Path(body.storyboard),
                plan=Path(body.plan) if body.plan is not None else None,
                with_plan=body.with_plan,
                images_root=Path(body.images_root) if body.images_root is not None else None,
            )
            view = project_view(op)
        project_changed(state, "cuts.import-storyboard", opening=op.opening)
        return StoryboardImportResult(
            job_id=result.job_id,
            cuts=result.cuts,
            panel_cuts=result.panel_cuts,
            prompts=result.prompts,
            storyboard=str(result.storyboard),
            plan=str(result.plan) if result.plan is not None else None,
            images_root=str(result.images_root) if result.images_root is not None else None,
            settings_applied=result.settings_applied,
            notes=result.notes,
            project=view,
        )

    @router.put("/cuts/order", dependencies=[Auth], tags=["cuts"])
    @state.operation("cuts.reorder_cuts")
    def reorder_cuts(body: OrderRequest) -> ProjectView:
        with state.project() as op:
            cut_ops.reorder(op, body.order)
            view = project_view(op)
        project_changed(state, "cuts.reorder", opening=op.opening)
        return view

    @router.post("/cuts/move", dependencies=[Auth], tags=["cuts"])
    @state.operation("cuts.move_cuts")
    def move_cuts(body: MoveRequest) -> ProjectView:
        with state.project() as op:
            cut_ops.move(op, body.ids, body.index)
            view = project_view(op)
        project_changed(state, "cuts.move", opening=op.opening)
        return view

    @router.post("/cuts/delete", dependencies=[Auth], tags=["cuts"])
    @state.operation("cuts.delete_cuts")
    def delete_cuts(body: IdsRequest) -> ProjectView:
        """Remove cuts, which `POST /cuts/undo` takes back.

        While an unfinished job makes something for a gap that would go, the answer is 409 `CutJobError`,
        which names the job, and nothing is removed.
        """
        with state.project() as op:
            cut_ops.delete(op, body.ids, state.gaps_being_filled())
            view = project_view(op)
        project_changed(state, "cuts.delete", opening=op.opening)
        return view

    @router.post("/cuts/undo", dependencies=[Auth], tags=["cuts"])
    @state.operation("cuts.undo")
    def undo_cuts(body: CutStepRequest) -> ProjectView:
        """Take back the last removal or change of the order of the cuts; other later edits stay.

        Answers 409 `UndoConflictError` with the reason, and changes nothing, when `step` is not the
        last one or a later change is in the way.
        """
        with state.project() as op:
            undo_ops.undo(op, body.step)
            view = project_view(op)
        project_changed(state, "cuts.undo", opening=op.opening)
        return view

    @router.post("/cuts/redo", dependencies=[Auth], tags=["cuts"])
    @state.operation("cuts.redo")
    def redo_cuts(body: CutStepRequest) -> ProjectView:
        """Make the last undone change of the cuts again.

        Answers 409 `UndoConflictError` when `step` is not the last undone one or newer work would be
        lost, and 409 `CutJobError` as a removal does. Nothing is changed then.
        """
        with state.project() as op:
            undo_ops.redo(op, body.step, state.gaps_being_filled())
            view = project_view(op)
        project_changed(state, "cuts.redo", opening=op.opening)
        return view

    @router.post("/cuts/duplicate", dependencies=[Auth], tags=["cuts"])
    @state.operation("cuts.duplicate_cuts")
    def duplicate_cuts(body: IdsRequest) -> CutsResult:
        with state.project() as op:
            new = cut_ops.duplicate(op, body.ids)
            view = project_view(op)
        project_changed(state, "cuts.duplicate", opening=op.opening)
        return CutsResult(cuts=new, project=view)

    def save_key_names(plugin_id: str, settings: dict[str, Any]) -> None:
        """Remember the key variables the user saw in settings they saved; none in invalid settings."""
        entry = state.plugins.get_entry(plugin_id)
        if entry is None:
            return
        try:
            parsed = pl.validate_settings(entry.plugin, settings)
        except ValidationError:
            return
        names = pl.chosen_key_names(entry.plugin, parsed)
        state.key_names.save(plugin_id, pl.shown_key_names(entry.plugin, names, settings))

    @router.put("/cuts/{cut_id}/preprocess", dependencies=[Auth], tags=["cuts"])
    @state.operation("cuts.set_cut_preprocess")
    def set_cut_preprocess(cut_id: str, body: PreprocessStepsRequest) -> ProjectView:
        specs = [
            preprocess_ops.StepSpec(
                id=s.id,
                plugin_id=s.plugin_id,
                settings=dict(s.settings),
                enabled=s.enabled,
            )
            for s in body.steps
        ]
        with state.project() as op:
            preprocess_ops.check_steps(op, cut_id, specs)
            for s in body.steps:
                if s.settings_saved:
                    save_key_names(s.plugin_id, s.settings)  # first: if it fails, nothing was changed
            preprocess_ops.set_steps(op, cut_id, specs)
            view = project_view(op)
        project_changed(state, "cuts.preprocess", opening=op.opening)
        return view

    @router.post("/cuts/{cut_id}/preprocess/run", dependencies=[Auth], tags=["cuts"])
    @state.operation("cuts.run_cut_preprocess")
    def run_cut_preprocess(
        cut_id: str,
        body: PreprocessRunRequest | None = None,
    ) -> PreprocessRunResult:
        req = body or PreprocessRunRequest()
        with state.project() as op:
            cut = next((c for c in op.project.cuts if c.id == cut_id), None)
            if cut is None:
                raise cut_ops.CutError(f"unknown cut {cut_id!r}")
            enabled_steps = [s for s in cut.preprocess if s.enabled]
            # Named by its place in the panel, which also lists the steps that are off.
            labels = [f"step {i} ({s.plugin_id})" for i, s in enumerate(cut.preprocess, 1) if s.enabled]
            if not enabled_steps:
                preprocess_ops.clear_derived(op, cut_id)
                view = project_view(op)
                project_changed(state, "cuts.preprocess", opening=op.opening)
                return PreprocessRunResult(project=view, jobs=[])
            validated: list[tuple[pl.Plugin, dict[str, Any], BaseModel]] = []
            for step, label in zip(enabled_steps, labels, strict=True):
                entry = state.plugins.get_entry(step.plugin_id)
                if entry is None:
                    raise PluginNotFoundError(f"no plugin {step.plugin_id!r}")
                plugin = entry.plugin
                require_confirmed(state, entry)  # every step, before the first one runs
                if pl.Role(plugin.role) is not pl.Role.PREPROCESS:
                    raise JobError(f"{step.plugin_id} is a {plugin.role} plugin, expected preprocess")
                try:
                    parsed_settings = pl.validate_settings(plugin, step.settings)
                except ValidationError as e:
                    raise JobError(f"invalid settings for {step.plugin_id}: {e}") from None
                require_saved_key_names(state, plugin, parsed_settings, step.settings, label)
                validated.append((plugin, dict(step.settings), parsed_settings))
            # Later steps and their completions belong to this opening only: a reopen of the same folder
            # is a new opening, and must not receive them.
            expected_opening = op.opening
            initial_input = cut.src

        submitted: list[JobInfo | None] = []
        total = len(enabled_steps)

        def start_step(step_idx: int, input_rel: str) -> None:
            """Admit one step in this opening's slot: the route's own, or the completion of the step
            before it (a message to the same owner), so a later step never reaches another opening."""
            step = enabled_steps[step_idx]
            plugin, settings_values, fallback_settings = validated[step_idx]
            # Fixed seed so unchanged steps reuse cached runs even when plugin.uses_seed is True.
            seed = 0
            tag = f"preprocess {cut_id} ({step_idx + 1}/{total})"
            try:
                with state.project() as cur:
                    live = state.plugins.get_entry(step.plugin_id)
                    if live is None:
                        raise PluginNotFoundError(f"no plugin {step.plugin_id!r}")
                    live_plugin = live.plugin
                    require_confirmed(state, live)  # the pack may have changed since the route checked it
                    if pl.Role(live_plugin.role) is not pl.Role.PREPROCESS:
                        raise JobError(
                            f"{step.plugin_id} is a {live_plugin.role} plugin, expected preprocess"
                        )
                    try:
                        settings_model = pl.validate_settings(live_plugin, settings_values)
                    except ValidationError as e:
                        raise JobError(f"invalid settings for {step.plugin_id}: {e}") from None
                    require_saved_key_names(
                        state, live_plugin, settings_model, settings_values, labels[step_idx]
                    )
                    inp = pl.PreprocessInput(image=cur.resolve(input_rel))
                    runs = state.runs()
                    key = runs.cache_key(live_plugin, inp, settings_model, seed)
                    hit = runs.lookup(key.key) if req.use_cache else None
                    if hit is not None and not runs.outputs_available(hit):
                        hit = None

                    def on_finished(info: JobInfo) -> None:
                        # In this opening's slot (the completion message, or saving the results again).
                        # The run records are looked up now: Save as may have changed the folder.
                        with state.project() as live_op:
                            state.runs().record(info, live_plugin, key)
                            if info.state is not JobState.SUCCEEDED or not info.outputs:
                                return
                            derived_rel = preprocess_ops.copy_to_derived(
                                live_op, cut_id, step.id, info.id, info.outputs[0]
                            )
                            recorded = preprocess_ops.record_step_output(
                                live_op,
                                cut_id,
                                step.id,
                                info.id,
                                derived_rel,
                                expected_plugin_id=step.plugin_id,
                                expected_settings=settings_values,
                            )
                        if recorded:
                            project_changed(state, "cuts.preprocess", opening=expected_opening)
                            if step_idx + 1 < total:
                                start_step(step_idx + 1, derived_rel)

                    slot = len(submitted)
                    submitted.append(None)
                    info = state.jobs.submit(
                        step.plugin_id,
                        inp,
                        output_root=state.job_private_root(),
                        settings=settings_values,
                        seed=seed,
                        tag=tag,
                        cut_id=cut_id,
                        cached=runs.cached_result(hit) if hit else None,
                        cached_from=hit.id if hit else None,
                        on_finished=on_finished,
                        scope=cur.opening,
                        plugin=live_plugin,
                        publish_root=cur.resolve(RUNS_FOLDER),
                        publisher=state.completion_publisher(),
                    )
                    submitted[slot] = info
                    logger.info("preprocess step %d of %s admitted as %s", step_idx + 1, cut_id, info.id)
            except Exception as exc:
                if step_idx == 0:
                    raise
                # Later steps start in the completion of the step before; surface start errors as a
                # failed job (visible in GET /jobs, Job Drawer, and Arrange Preprocess panel via job.changed).
                logger.info(
                    "preprocess step %d of %s could not start (%s)", step_idx + 1, cut_id, type(exc).__name__
                )
                with state.project() as cur:
                    fallback_input = pl.PreprocessInput(image=cur.resolve(input_rel))
                    failed_info = state.jobs.record_failed(
                        plugin,
                        fallback_input,
                        output_root=cur.resolve(RUNS_FOLDER),
                        settings=fallback_settings,
                        seed=seed,
                        tag=tag,
                        cut_id=cut_id,
                        error=str(exc),
                        scope=cur.opening,
                    )
                submitted.append(failed_info)

        start_step(0, initial_input)
        with state.project() as op:
            view = project_view(op)
        return PreprocessRunResult(
            project=view,
            jobs=[job_view(j) for j in submitted if j is not None],
        )

    return router
