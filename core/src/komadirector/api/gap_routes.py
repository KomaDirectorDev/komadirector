"""Gap, key and candidate routes."""

from __future__ import annotations

from pathlib import PurePosixPath

import anyio
from fastapi import APIRouter, Request, status
from starlette.exceptions import HTTPException as StarletteHTTPException

from .. import plugins as pl
from ..assistant.grants import Effects
from ..assistant.records import settings_diff as changed_settings
from ..evaluations import evaluations_for, gap_candidates
from ..jobs import JobNotFoundError
from ..project import gaps as gap_ops
from ..runs import RUNS_FOLDER
from .models import (
    GapAcceptKeyRequest,
    GapCandidateRequest,
    GapChosenRequest,
    GapClassRequest,
    GapClipRequest,
    GapEvaluationsView,
    GapIntentRequest,
    GapMaskView,
    GapPairNoteRequest,
    GapPromptRequest,
    GapRunRequest,
    GapTransitionRequest,
    GapUpscaledRequest,
    KeyTimeRequest,
    ProjectView,
)
from .route_support import (
    Auth,
    intent_fields,
    note_effects,
    project_changed,
    project_view,
)
from .state import (
    CoreState,
)


def create_router(state: CoreState) -> APIRouter:
    """The gap and key routes, each checked against the expected opening where it commits."""
    router = APIRouter()

    @router.put("/gaps/{after}/{before}/prompt", dependencies=[Auth], tags=["gaps"])
    @state.operation("gaps.set_gap_prompt")
    def set_gap_prompt(after: str, before: str, body: GapPromptRequest) -> ProjectView:
        with state.project() as op:
            gap_ops.set_prompt(
                op, after, before, body.text, body.by, negative=body.negative, write_id=body.write_id
            )
            view = project_view(op)
        project_changed(state, "gaps.prompt", opening=op.opening)
        return view

    @router.put("/gaps/{after}/{before}/intent", dependencies=[Auth], tags=["gaps"])
    @state.operation("gaps.set_gap_intent")
    def set_gap_intent(after: str, before: str, body: GapIntentRequest, request: Request) -> ProjectView:
        """Write the gap's whole intent, or only its changed fields.

        A field that something else changed since it was read answers 409 `IntentConflictError`, and
        nothing is written.
        """
        with state.project() as op:
            old = gap_ops.find_gap(op.project, after, before)
            was = intent_fields(old)
            if body.changes is not None and body.was is not None:
                gap_ops.change_intent(op, after, before, body.changes.given(), body.was.given())
            elif body.intent is not None:
                gap_ops.set_intent(op, after, before, body.intent, body.key_ids)
            now = intent_fields(gap_ops.find_gap(op.project, after, before))
            view = project_view(op)

        def note(effects: Effects) -> None:
            effects.settings_diff = changed_settings(was, now)
            effects.keys = [k for k in body.key_ids if k]

        note_effects(state, request, note)
        project_changed(state, "gaps.intent", opening=op.opening)
        return view

    @router.put("/gaps/{after}/{before}/chosen", dependencies=[Auth], tags=["gaps"])
    @state.operation("gaps.set_gap_chosen")
    def set_gap_chosen(after: str, before: str, body: GapChosenRequest) -> ProjectView:
        with state.project() as op:
            gap_ops.set_chosen(op, after, before, body.chosen)
            view = project_view(op)
        project_changed(state, "gaps.chosen", opening=op.opening)
        return view

    @router.put("/gaps/{after}/{before}/clip", dependencies=[Auth], tags=["gaps"])
    @state.operation("gaps.set_gap_clip")
    def set_gap_clip(after: str, before: str, body: GapClipRequest) -> ProjectView:
        """Fill the gap with a clip made by a motion plugin (FR-15), or remove its clip."""
        with state.project() as op:
            record = None
            limits = None
            if body.path is not None:
                rel = PurePosixPath(body.path)  # normalized, so `./runs/<id>/...` keeps its run
                if len(rel.parts) > 2 and rel.parts[0] == RUNS_FOLDER:
                    record = state.runs().get(rel.parts[1])
                gap = gap_ops.find_gap(op.project, after, before)
                run = next((r for r in (gap.runs if gap else []) if rel.as_posix() in r.outputs), None)
                plugin = state.plugins.get(run.plugin.rsplit("@", 1)[0]) if run is not None else None
                # Checked only against the same plugin version: limits may change between versions.
                if plugin is not None and run is not None and run.plugin == f"{plugin.id}@{plugin.version}":
                    limits = pl.motion_limits(plugin)
            gap_ops.set_clip(op, after, before, body.path, record, limits)
            view = project_view(op)
        project_changed(state, "gaps.clip", opening=op.opening)
        return view

    @router.put("/gaps/{after}/{before}/clip/upscaled", dependencies=[Auth], tags=["gaps"])
    @state.operation("gaps.set_gap_clip_upscaled")
    def set_gap_clip_upscaled(after: str, before: str, body: GapUpscaledRequest) -> ProjectView:
        """Use an upscale run's output as the enlarged copy of the gap's clip that export plays,
        or drop the copy."""
        with state.project() as op:
            record = None
            if body.path is not None:
                rel = PurePosixPath(body.path)
                if len(rel.parts) > 2 and rel.parts[0] == RUNS_FOLDER:
                    record = state.runs().get(rel.parts[1])
            gap_ops.set_upscaled(op, after, before, body.path, record)
            view = project_view(op)
        project_changed(state, "gaps.clip", opening=op.opening)
        return view

    @router.post("/gaps/{after}/{before}/keys", dependencies=[Auth], tags=["gaps"])
    @state.operation("gaps.accept_gap_key")
    def accept_gap_key(after: str, before: str, body: GapAcceptKeyRequest, request: Request) -> ProjectView:
        grant = getattr(request.state, "assistant_grant", None)
        approval = state.assistant.grant_info(grant)
        if grant and approval is None:
            raise StarletteHTTPException(status.HTTP_403_FORBIDDEN, "the approval expired")
        chosen = (
            approval.args["chosen"] if approval is not None and approval.tool == "subdivide_gap" else None
        )
        with state.project() as op:
            known = {k.id for k in op.project.keys}
            gap_ops.accept_key(
                op,
                after,
                before,
                body.path,
                time_frames=body.time_frames,
                key_id=body.key_id,
                approved_chosen=chosen,
            )
            new = [k for k in op.project.keys if k.id not in known]
            view = project_view(op)

        def note(effects: Effects) -> None:
            effects.keys += [k.id for k in new]
            effects.outputs += [k.source for k in new]

        note_effects(state, request, note)
        project_changed(state, "gaps.key.accepted", opening=op.opening)
        return view

    @router.put("/keys/{key_id}/time", dependencies=[Auth], tags=["gaps"])
    @state.operation("gaps.set_key_time")
    def set_key_time(key_id: str, body: KeyTimeRequest, request: Request) -> ProjectView:
        with state.project() as op:
            gap_ops.set_key_time(op, key_id, body.time_frames)
            view = project_view(op)
        note_effects(state, request, lambda effects: effects.keys.append(key_id))
        project_changed(state, "keys.time", opening=op.opening)
        return view

    @router.put("/gaps/{after}/{before}/pair-note", dependencies=[Auth], tags=["gaps"])
    @state.operation("gaps.set_gap_pair_note")
    def set_gap_pair_note(after: str, before: str, body: GapPairNoteRequest) -> ProjectView:
        with state.project() as op:
            if str(op.folder) != body.project_folder:
                raise gap_ops.GapError("the open project changed")
            gap_ops.set_pair_note(op, after, before, body.note)
            view = project_view(op)
        project_changed(state, "gaps.pair-note", opening=op.opening)
        return view

    @router.put("/gaps/{after}/{before}/class", dependencies=[Auth], tags=["gaps"])
    @state.operation("gaps.set_gap_class")
    def set_gap_class(after: str, before: str, body: GapClassRequest) -> ProjectView:
        """Set the gap's class as the author; null clears it."""
        with state.project() as op:
            gap_ops.set_gap_class(op, after, before, body.gap_class)
            view = project_view(op)
        project_changed(state, "gaps.class", opening=op.opening)
        return view

    @router.put("/gaps/{after}/{before}/transition", dependencies=[Auth], tags=["gaps"])
    @state.operation("gaps.set_gap_transition")
    def set_gap_transition(after: str, before: str, body: GapTransitionRequest) -> ProjectView:
        """Fill the gap with a plain timeline transition instead of generated frames."""
        with state.project() as op:
            gap_ops.set_transition(op, after, before, body.transition)
            view = project_view(op)
        project_changed(state, "gaps.transition", opening=op.opening)
        return view

    @router.post("/gaps/{after}/{before}/runs", dependencies=[Auth], tags=["gaps"])
    @state.operation("gaps.attach_gap_run")
    def attach_gap_run(after: str, before: str, body: GapRunRequest) -> ProjectView:
        with state.project() as op:
            record = state.runs().get(body.run_id)
            if record is None:
                raise JobNotFoundError(f"no run {body.run_id!r}")
            gap_ops.attach_run_record(op, after, before, record)
            view = project_view(op)
        project_changed(state, "gaps.run", opening=op.opening)
        return view

    @router.get("/gaps/{after}/{before}/evaluations", dependencies=[Auth], tags=["gaps"])
    def gap_evaluations(after: str, before: str) -> GapEvaluationsView:
        """Scores and comments of `evaluate` runs on this gap's candidates, read from the run records."""
        with state.project(read_only=True) as op:
            gap_ops.require_pair(op.project, after, before)
            candidates = gap_candidates(gap_ops.find_gap(op.project, after, before))
            runs = state.runs()
        # Reading run records can take a while: not under the project lock.
        return GapEvaluationsView(evaluations=evaluations_for(candidates, runs.list()))

    @router.put(
        "/gaps/{after}/{before}/mask",
        dependencies=[Auth],
        tags=["gaps"],
        openapi_extra={
            "requestBody": {
                "required": True,
                "description": "The mask as an image file (PNG); white is the area to regenerate",
                "content": {"image/png": {"schema": {"type": "string", "format": "binary"}}},
            }
        },
    )
    async def put_gap_mask(after: str, before: str, request: Request) -> GapMaskView:
        """Store a mask drawn in the UI (FR-10) as a single-channel PNG inside the project.

        The mask is the one image the UI makes itself, so there is no file path to pass: its bytes
        come once, as the request body (never JSON). Use the returned path as a generate job's `mask`.
        """
        declared = request.headers.get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > gap_ops.MASK_MAX_BYTES:
            raise gap_ops.GapError(f"mask is larger than {gap_ops.MASK_MAX_BYTES} bytes")
        data = bytearray()
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data) > gap_ops.MASK_MAX_BYTES:
                raise gap_ops.GapError(f"mask is larger than {gap_ops.MASK_MAX_BYTES} bytes")

        def save() -> str:
            with state.project() as op:
                return gap_ops.save_mask(op, after, before, bytes(data))

        return GapMaskView(path=await anyio.to_thread.run_sync(lambda: state.run("gaps.mask", save)))

    @router.post("/gaps/{after}/{before}/candidates/discard", dependencies=[Auth], tags=["gaps"])
    @state.operation("gaps.discard_gap_candidate")
    def discard_gap_candidate(after: str, before: str, body: GapCandidateRequest) -> ProjectView:
        with state.project() as op:
            gap_ops.discard_candidate(op, after, before, body.path)
            view = project_view(op)
        project_changed(state, "gaps.discard", opening=op.opening)
        return view

    return router
