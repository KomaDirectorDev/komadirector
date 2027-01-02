"""Shared authentication, views and project events for API routes."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Annotated, Any, cast

from fastapi import Depends, Header, Request
from pydantic import BaseModel

from .. import plugins as pl
from ..assistant.grants import Effects
from ..jobs import JobError, JobInfo
from ..project import cuts as cut_ops
from ..project import pages as page_ops
from ..project import store, untitled
from ..project import timeline as timeline_ops
from ..project import undo as undo_ops
from ..project.errors import (
    ProjectError,
)
from ..project.history import CutStep
from ..project.model import (
    Gap,
)
from ..runs import RUNS_FOLDER
from . import security
from .models import (
    CutStepView,
    JobView,
    ProjectView,
    PromptWriteView,
)
from .state import (
    CoreState,
)

log = logging.getLogger(__name__)

Auth = Depends(security.require_token)
QueryAuth = Depends(security.require_token_or_query)


class PluginNotFoundError(ProjectError):
    """No plugin with that id is registered."""


def require_confirmed(state: CoreState, entry: pl.Registered) -> None:
    """Refuse a run on a workflow pack of the project that is unsafe or that the user has not confirmed.

    Every route that queues a job calls this in the slot that admits it, before anything of the run
    happens, and then queues exactly `entry.plugin`; the queue itself checks nothing. Built-in and user
    plugins, and plugins without a workflow pack, pass.

    Args:
        state: Running core state.
        entry: The registry entry that would run the job.

    Raises:
        JobError: The pack contains blocked nodes.
        ProjectPluginUntrustedError: This machine has no confirmation for exactly this pack.
    """
    plugin = entry.plugin
    if entry.source is not pl.Source.PROJECT or not pl.is_workflow_editable(plugin):
        return
    safety = cast(pl.WorkflowEditable, plugin).check_workflow_safety()
    if not safety.ok:
        log.warning("job refused: a workflow pack of the project contains blocked nodes")
        blocked = ", ".join(f"{n.class_type} ({n.reason})" for n in safety.blocked_nodes)
        raise JobError(
            f"project-local workflow pack {plugin.id!r} cannot run because it contains "
            f"blocked nodes: {blocked}"
        )
    if not state.trust.is_trusted(plugin.id, safety.workflow_hash, safety.mapping_hash):
        log.info("job refused: a workflow pack of the project is not confirmed on this machine")
        overrides = state.plugins.base_get(plugin.id) is not None
        role_desc = (
            f"Project-local workflow pack {plugin.id!r} replaces the base plugin"
            if overrides
            else f"Project-local workflow pack {plugin.id!r}"
        )
        raise pl.ProjectPluginUntrustedError(
            f"{role_desc} and has not been confirmed on this machine yet. "
            f"Contents: {safety.summary}. "
            "It has to be confirmed in the app before it runs; starting the job again does not help."
        )


class KeyNameNotSavedError(JobError):
    """A step's settings name an environment variable that the user of this machine did not choose."""


def require_saved_key_names(
    state: CoreState, plugin: pl.Plugin, settings: BaseModel, sent: dict[str, Any], step: str
) -> None:
    """Refuse settings from the project that name another environment variable than the plugin's default.

    The name decides which secret the plugin reads and sends. It passes once the user has saved the step's
    settings in the app on this machine (`KeyNameStore`).

    Args:
        state: Running core state.
        plugin: The plugin that would run.
        settings: The validated settings it would run with.
        sent: The step's settings before validation.
        step: The step, for the message.

    Raises:
        KeyNameNotSavedError: Some name is neither the default nor saved on this machine.
    """
    chosen = pl.chosen_key_names(plugin, settings)
    missing = state.key_names.not_saved(plugin.id, chosen)
    if missing:
        shown = pl.shown_key_names(plugin, {name: chosen[name] for name in missing}, sent)
        made = ", ".join(repr(name) for name in missing if name not in shown)
        what_to_do = []
        if shown:
            what_to_do.append(
                "Open the step's settings, check the names, and choose Save settings to allow them."
            )
        if made:
            what_to_do.append(
                f"Save settings cannot allow {made}: the plugin changes the value or makes it from another "
                "setting, so the form does not show what the plugin would read. Enter the full name in that "
                "setting itself; a plugin that changes this name too can only run with its default."
            )
        log.info("step refused: %s names %d key variable(s) not saved here", plugin.id, len(missing))
        raise KeyNameNotSavedError(
            f"{step} did not run: its settings {', '.join(map(repr, missing))} name environment variables "
            f"that are not the plugin's defaults and were not chosen on this computer. {' '.join(what_to_do)}"
        )


def intent_fields(gap: Gap | None) -> dict[str, Any]:
    """A gap's intent and step key links as one flat dict, to compare before and after a change."""
    if gap is None:
        return {"keyIds": []}
    intent = gap.intent.model_dump(mode="json", by_alias=True) if gap.intent is not None else {}
    return {**intent, "keyIds": list(gap.intent_key_ids)}


def has_live_conversation(state: CoreState, op: store.OpenProject) -> bool:
    """Return whether the assistant holds a message the user wrote in `op`, saved or not.

    Covers what the conversation files do not show: the open thread, and a message whose save failed
    or is not done yet, also from an earlier opening of the same folder.

    Args:
        state: Running core state.
        op: Open project to check.

    Returns:
        `True` when a message sent in this folder is not saved yet, or the assistant's active thread
        belongs to `op.opening` and has a user entry.
    """
    if state.assistant.holds_unsaved(op.folder):
        return True
    if state.assistant.opening != op.opening:
        return False
    return any(entry.kind == "user" for entry in state.assistant.status().entries)


def project_view(op: store.OpenProject, *, has_conversation: bool = False) -> ProjectView:
    """The API view of an open project, with its opening (`session` and `jobScope` are aliases).

    Args:
        op: Open project to serialize.
        has_conversation: Whether a live assistant thread for `op` already holds a user message.

    Returns:
        Serialized `ProjectView` for the API response.
    """
    work = page_ops.cut_work(op.project)
    return ProjectView(
        folder=str(op.folder),
        project=op.project,
        untitled=untitled.is_untitled(op.folder),
        has_content=has_conversation or bool(op.history.undo) or untitled.has_content(op.project, op.folder),
        active_gaps=[(g.after, g.before) for g in op.project.active_gaps()],
        timeline_out_of_date=timeline_ops.out_of_date(op),
        cut_soft_limit=cut_ops.CUT_SOFT_LIMIT,
        opening=op.opening,
        session=op.opening,
        revision=op.revision,
        job_scope=op.opening,
        prompt_writes=[
            PromptWriteView(
                after=after,
                before=before,
                field=name,
                write_id=write.write_id,
                by=write.by,
                revision=write.revision,
            )
            for (after, before, name), write in op.prompt_writes.items()
        ],
        cut_work=work,
        undo=_step_view(op.history.undo, undo_ops.undo_blocked(op)),
        redo=_step_view(op.history.redo, undo_ops.redo_blocked(op, work)),
    )


def _step_view(steps: tuple[CutStep, ...], blocked: str | None) -> CutStepView | None:
    """The newest of `steps`, which is the one a request can name."""
    if not steps:
        return None
    step = steps[-1]
    cuts = [cut.id for cut in step.removed.cuts] if step.removed is not None else []
    return CutStepView(step=step.id, kind=step.kind, cuts=cuts, blocked=blocked)


def follow_save_as(state: CoreState, op: store.OpenProject, info: JobInfo) -> JobInfo:
    """A finished job of this opening, pointed at the open folder when Save as changed it.

    Call in the owner's slot. A job of another opening, or of none, is returned as it is: the caller's
    folder check then refuses it. Raises `JobError` when the job's results are not in the open folder.
    """
    if info.scope is None or info.scope != op.opening:
        return info
    return state.jobs.follow_project(info.id, op.resolve(RUNS_FOLDER))


def job_view(info: JobInfo) -> JobView:
    """The API view of a job snapshot.

    With project-relative output paths, `saveError` and the opening it was submitted in.
    """
    base = f"{RUNS_FOLDER}/{info.id}"
    # Jobs publish into <project>/runs; until then their outputs sit in private storage.
    runs_root = info.publish_root if info.publish_root is not None else info.output_dir.parent
    project_root = runs_root.parent.resolve()
    own = info.output_dir.resolve()

    def relative(path: Any) -> str:
        resolved = path.resolve()
        if resolved.is_relative_to(own):  # the job's own folder, published or still private
            return f"{base}/{resolved.relative_to(own).as_posix()}"
        return str(resolved.relative_to(project_root).as_posix())  # a cached result's earlier run

    def stamp(d: Any) -> str | None:
        return d.isoformat() if d else None

    return JobView(
        id=info.id,
        plugin_id=info.plugin_id,
        plugin_version=info.plugin_version,
        role=info.role,
        resource=info.resource,
        tag=info.tag,
        state=info.state,
        cancel_requested=info.cancel_requested,
        progress=info.progress,
        message=info.message,
        seed=info.seed,
        output_dir=base,
        created_at=info.created_at.isoformat(),
        started_at=stamp(info.started_at),
        finished_at=stamp(info.finished_at),
        outputs=[relative(p) for p in info.outputs],
        data=info.data,
        model=info.model,
        error=info.error,
        cached_from=info.cached_from,
        retry_of=info.retry_of,
        stage=info.stage,
        follows=info.follows,
        settings_diff=info.settings_diff,
        elapsed_sec=info.elapsed_sec,
        job_scope=info.scope,
        save_error=info.save_error,
        opening=info.scope,
        cut_id=info.cut_id,
    )


def project_changed(
    state: CoreState, op_name: str, *, opening: str | None = None, previous: str | None = None
) -> None:
    """Announce a project change, tagged with the opening it happened in (`none`: no project).

    A transition passes the `opening` it installed and the `previous` one it replaced, captured where
    it committed; an edit, called right after its commit, is tagged with the open opening.
    """
    state.commit()  # in the slot: the read this event prompts sees the change
    event: dict[str, Any] = {
        "type": "project.changed",
        "op": op_name,
        "opening": opening if opening is not None else state.current_opening(),
    }
    if previous is not None:
        event["previousOpening"] = previous
    if op_name.startswith("project."):  # create, open, close, save-as, cleanup: not every edit
        log.info("%s (opening %s)", op_name, event["opening"])
    state.events.publish(event)


def note_effects(state: CoreState, request: Request, note: Callable[[Effects], None]) -> None:
    """After a change the assistant's grant allowed: notes what it did, for the change record."""
    grant = getattr(request.state, "assistant_grant", None)
    if grant:
        state.assistant.note(grant, note)


def settings_changed(state: CoreState) -> None:
    state.events.publish({"type": "settings.changed"})


MODE_REVISION_HEADER = "X-Assistant-Mode-Revision"
ModeRevision = Annotated[
    str | None,
    Header(
        alias=MODE_REVISION_HEADER,
        description=(
            "The assistant's `modeRevision` (`GET /assistant`; `assistantModeRevision` of "
            "`GET /settings`) the client read when the user chose. Choosing auto or accept_edits "
            "needs it, and answers 409 when it is missing, not a number, or a mode choice was taken "
            "since; manual, plan and clearing ignore it, whatever it holds."
        ),
    ),
]
"""The `X-Assistant-Mode-Revision` header of the routes that choose the assistant's mode."""
