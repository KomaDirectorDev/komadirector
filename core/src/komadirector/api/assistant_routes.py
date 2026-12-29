"""Assistant session, approval and record routes."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

import anyio
from fastapi import APIRouter, Request, Response

from ..assistant import AssistantError
from ..assistant import records as assistant_records
from ..assistant.history import ThreadStore, ThreadSummary
from ..assistant.mentions import MentionError
from ..assistant.mentions import resolve as resolve_mentions
from ..assistant.permissions import PermissionMode
from ..assistant.records import AssistantRecord
from ..assistant.records import settings_diff as changed_settings
from ..assistant.service import AssistantEntry, AssistantStatus
from ..jobs import JobNotFoundError
from ..project.errors import ProjectError
from .models import (
    AssistantApproveRequest,
    AssistantAutoApproveRequest,
    AssistantDecisionRequest,
    AssistantGrant,
    AssistantModeRequest,
    AssistantOptionRequest,
    AssistantPromptRequest,
    AssistantRecordsView,
    AssistantStartRequest,
    AssistantStopRequest,
    AssistantThreadsView,
    AssistantThreadView,
    AssistantUiRequest,
)
from .opqueue import Kind
from .route_support import (
    Auth,
    ModeRevision,
    job_view,
    settings_changed,
)
from .security import bearer_token
from .state import (
    OPENING_NONE,
    CoreState,
    request_scope,
)

log = logging.getLogger(__name__)

T = TypeVar("T")


def create_router(state: CoreState) -> APIRouter:
    """The assistant routes (start, prompt, controls, approvals, grants, records).

    Each is checked against the expected opening.
    """
    router = APIRouter()

    assistant = state.assistant

    async def in_slot(name: str, fn: Callable[[], T], *, allow_saving: bool = False) -> T:
        """Run `fn` as one change operation in the open opening's slot (`CoreState.run`).

        A control is a queued message of its opening: it orders with project switches, Save as and
        the changes ahead of it, and a request for an opening that is gone is refused (409) before it
        runs (docs/design/project-opening-queue.md).
        """
        return await anyio.to_thread.run_sync(
            lambda: state.run(name, fn, kind=Kind.WRITE, allow_saving=allow_saving)
        )

    def commit_in(name: str, *, allow_saving: bool = False) -> Callable[[Callable[[], Any]], Awaitable[Any]]:
        """The `commit` callable the service runs its commit steps through (`service.Commit`)."""

        async def commit(step: Callable[[], Any]) -> Any:
            return await in_slot(name, step, allow_saving=allow_saving)

        return commit

    @router.get("/assistant", dependencies=[Auth], tags=["assistant"])
    async def assistant_status() -> AssistantStatus:
        """The agent's status, read after the request's opening check (another opening: 409)."""
        with state.guard(write=False):
            return assistant.status()

    @router.post("/assistant/start", dependencies=[Auth], tags=["assistant"])
    async def assistant_start(body: AssistantStartRequest) -> AssistantStatus:
        """Start the agent in the open project (or with none). The opening the request was checked
        against is pinned and checked again when the agent's token is installed."""
        with state.guard() as op:
            project = op.folder if op is not None else None
            opening = op.opening if op is not None else OPENING_NONE
        resume, from_ended = None, False
        if body.resume is not None:
            # The conversation on screen goes on as shown, also when the disk refused to save it.
            resume, from_ended = assistant.to_continue(project, body.resume, opening)
            if resume is None:
                raise AssistantError(f"no past thread {body.resume!r} in the open project")
        # Never the project folder: the agent's own shell and edit tools are outside the app's approvals
        # and could change project.json there unasked and unrecorded. When continuing a saved
        # thread, reuse its validated core-managed agent folder so agents that key sessions by cwd
        # keep their memory after Save as.
        if body.cwd is not None:
            cwd = Path(body.cwd)
            if project is not None and cwd.is_absolute() and cwd.resolve().is_relative_to(project.resolve()):
                raise AssistantError("the agent's working folder must be outside the project folder")
        elif resume is not None:
            cwd = threads().resolve_agent_folder(project, resume.agent_folder)
        else:
            cwd = threads().agent_folder(project)
        # The most restrictive of the requested mode and this project session's choice (when none, a
        # saved Plan, else manual), and Auto or Accept edits only for a request that names the
        # session (X-Project-Session): a mode cached from an earlier project, a start sent before a
        # newer Plan, or a headerless start of an older client never runs more permissively
        # (`AssistantService.start`).
        mode: PermissionMode = body.mode or ("auto" if body.auto_approve else "manual")
        scope = request_scope.get()
        scoped = scope is not None and bool(scope.opening)
        log.info("assistant start requested (opening %s)", opening)
        # Checked here, installed in one step in the opening's slot (`commit_start`).
        return await assistant.start(
            body.command,
            cwd,
            mode,
            project,
            resume,
            allow_session_modes=scoped,
            opening=opening,
            from_ended=from_ended,
            commit=commit_in("assistant.start"),
        )

    def project_folder(*, write: bool = False) -> Path | None:
        """The open project's folder (None: none open), after the request's opening check."""
        with state.guard(write=write) as op:
            return op.folder if op is not None else None

    def threads() -> ThreadStore:
        assert assistant.history is not None
        return assistant.history

    @router.get("/assistant/threads", dependencies=[Auth], tags=["assistant"])
    async def assistant_threads() -> AssistantThreadsView:
        """Past threads of the open project, kept in app data (never in the project folder)."""
        project = project_folder()
        return AssistantThreadsView(threads=threads().list(project) if project is not None else [])

    @router.get("/assistant/threads/{thread_id}", dependencies=[Auth], tags=["assistant"])
    async def assistant_thread(thread_id: str) -> AssistantThreadView:
        project = project_folder()
        record = threads().get(project, thread_id) if project is not None else None
        if record is None:
            raise AssistantError(f"no past thread {thread_id!r} in the open project")
        entries = []
        for raw in record.entries:
            try:
                entries.append(AssistantEntry.model_validate(raw))
            except ValueError:
                continue
        return AssistantThreadView(
            **record.model_dump(include=set(ThreadSummary.model_fields)), entries=entries
        )

    @router.delete("/assistant/threads/{thread_id}", dependencies=[Auth], tags=["assistant"], status_code=204)
    @state.operation("assistant.delete_thread")
    def assistant_delete_thread(thread_id: str) -> None:
        """Delete a past thread of the open project (not the open thread), in the opening's slot."""
        project = project_folder(write=True)
        if not assistant.delete_thread(project, thread_id):
            raise AssistantError(f"no past thread {thread_id!r} in the open project")

    @router.post("/assistant/prompt", dependencies=[Auth], tags=["assistant"], status_code=204)
    async def assistant_prompt(body: AssistantPromptRequest) -> None:
        """Sends the user's message to the thread that is current when it arrives.

        The thread is taken at ingress, under the request's opening check: with `threadId` (a plan's
        Run as) only while that thread (and `threadInstance`, when given) is still current. Its
        attachments are read privately; then, in the opening's slot, the message is added and queued
        only while that same thread is still the current, live one, so a message never reaches a
        thread started since or another opening's thread.
        """
        try:
            with state.guard() as op:
                resolved = resolve_mentions(body.mentions, op.project if op is not None else None)
                target = assistant.prompt_target(body.thread_id, body.thread_instance)
        except MentionError as e:
            raise AssistantError(str(e)) from None
        await assistant.prompt(
            body.text,
            [Path(p) for p in body.images],
            resolved,
            thread=target,
            commit=commit_in("assistant.prompt"),
            client_id=body.client_id,
        )

    @router.post("/assistant/cancel", dependencies=[Auth], tags=["assistant"], status_code=204)
    async def assistant_cancel() -> None:
        """Cancel the agent's turn: the session is taken in the opening's slot, cancelled after."""
        target = await in_slot("assistant.cancel", assistant.cancel_target, allow_saving=True)
        log.info("assistant cancel %s", "sent" if target is not None else "had no turn to cancel")
        await assistant.cancel_session(target)

    @router.post(
        "/assistant/stop",
        dependencies=[Auth],
        tags=["assistant"],
        status_code=202,
        responses={202: {"description": "Stopping: the stopped status event says when it ended"}},
    )
    async def assistant_stop(body: AssistantStopRequest | None = None) -> Response:
        """Stop the agent: always answers 202 ("stopping") immediately.

        At ingress the request is admitted (another opening 409, an unnamed one 428 in strict mode,
        else pinned to the opening then). Then, on the event loop and under the assistant lock, never
        queued and never on a worker thread, the thread's token, grants and Always allow are revoked
        and its one cleanup owner is created (`AssistantService.stop_thread`): a long operation, a
        full or sealed queue or a busy worker pool can neither delay nor refuse it. The answer never
        waits for the agent's changes in flight. Completion is reported only by the `assistant.changed`
        event that says the thread stopped: the owner waits until the last change of the thread that
        passed its grant check ended, then retires the thread (its pending approvals are cancelled,
        its view and history kept), ends its ACP session and publishes that status, each once. A
        retry, or a Stop after the agent exited, joins that owner; `threadInstance` names the thread
        meant, so a successor is never stopped. Stopping preserves the permission mode and the
        session choice. Switching projects resets them.
        """
        opening = state.admission_check(allow_saving=True)
        instance = body.thread_instance if body is not None else None
        outcome = assistant.stop_thread(opening, instance)
        log.info("assistant stop: %s", outcome)
        return Response(status_code=202)

    @router.put("/assistant/auto-approve", dependencies=[Auth], tags=["assistant"], status_code=204)
    def assistant_auto_approve(body: AssistantAutoApproveRequest, revision: ModeRevision = None) -> None:
        """Older clients: on is mode auto, off is mode manual, chosen like `PUT /assistant/mode`. On needs
        the open project's opening (X-Project-Opening, or its older name X-Project-Session) and
        X-Assistant-Mode-Revision. Off applies without the header or with the open opening (Save as keeps
        it); with an opening that is gone it is refused (409) and changes nothing."""
        # The one authoritative choice: stored, and applied to a running or starting agent.
        state.choose_assistant_mode("auto" if body.on else "manual", revision=revision)
        settings_changed(state)

    @router.put("/assistant/mode", dependencies=[Auth], tags=["assistant"], status_code=204)
    def assistant_mode(body: AssistantModeRequest, revision: ModeRevision = None) -> None:
        """The permission mode the user chose (the core enforces it). It is the same choice as the
        `assistant.mode` setting: stored there, kept for the next thread, and applied at once to an agent
        that is running or starting.

        Downgrades: manual and plan only take permission away, so the revision header is not read for
        them. They are in force at once without X-Project-Opening (X-Project-Session) or with the open
        opening, which Save as keeps; with an opening that is gone (another project, or after New, Open
        or Close) they are refused (409), nothing changes, and the UI reads the mode again
        (docs/design/project-opening.md). auto and accept_edits need the open opening and the current
        `modeRevision` (X-Assistant-Mode-Revision), or they are refused (409): a mode chosen since, or a
        project switch, means the choice must be made again."""
        state.choose_assistant_mode(body.mode, revision=revision)
        settings_changed(state)

    @router.put("/assistant/options/{option_id}", dependencies=[Auth], tags=["assistant"], status_code=204)
    async def assistant_option(option_id: str, body: AssistantOptionRequest) -> None:
        """Sets one of the agent's session settings it offers (`agentOptions`: model, effort).

        The thread and its session are taken in the opening's slot; the agent's answer is applied only
        while that thread is still the current, live one.
        """
        target = await in_slot(
            "assistant.option", lambda: assistant.option_target(option_id, body.value), allow_saving=True
        )
        await assistant.set_option(option_id, body.value, target)
        log.info("assistant setting %s sent to the agent", option_id)

    @router.post("/assistant/approvals/{entry_id}", dependencies=[Auth], tags=["assistant"], status_code=204)
    async def assistant_decide(entry_id: str, body: AssistantDecisionRequest) -> None:
        """The user's answer to an approval. Checked against the expected opening, and refused (409)
        while Save as copies, so the approval stays pending and can be answered after it. The answer
        is a message in the opening's slot. It names the card's thread instance: an answer for another
        thread instance is refused (409) and answers nothing."""
        await in_slot(
            "assistant.decide",
            lambda: assistant.decide(entry_id, body.allow, body.always, thread_instance=body.thread_instance),
        )
        log.info("assistant approval %s answered", entry_id)

    @router.post("/assistant/ui", dependencies=[Auth], tags=["assistant"], status_code=204)
    async def assistant_ui(body: AssistantUiRequest) -> None:
        """For the agent's tools: the UI follows with a `ui.command` event, sent only while the opening
        the agent was authorized for is open. The event names the opening the request was checked
        against."""
        opening = state.admission_check(allow_saving=True)
        assistant.ui_command(body.command, dict(body.args), opening=opening)
        log.info("assistant ui command %s sent (opening %s)", body.command, opening)

    @router.post("/assistant/approve", dependencies=[Auth], tags=["assistant"])
    async def assistant_approve(body: AssistantApproveRequest, request: Request) -> AssistantGrant:
        """For the agent's tools: waits for the user's decision.

        A grant lets that tool call, with these arguments, make each of its requests once. It is issued
        in the opening's slot, only for the token and opening this request was authorized with, and
        only while the thread that asked is still the current, live one. "no_project": no project is
        open, so there is nothing to change.
        """
        with state.guard(write=False):
            pass
        scope = request_scope.get()
        authorized: tuple[str | None, str | None] | None = None
        if scope is not None and scope.assistant:
            opening = scope.opening if scope.opening != OPENING_NONE else None
            authorized = (bearer_token(request), opening)

        async def issue(step: Callable[[], Any]) -> Any:
            try:
                return await in_slot("assistant.grant", step, allow_saving=True)
            except ProjectError as e:
                log.info("assistant grant for %s not issued: %s", body.tool, type(e).__name__)
                return None

        grant, reason = await assistant.request_grant(
            body.tool, dict(body.args), authorized=authorized, issue=issue
        )
        return AssistantGrant(granted=grant is not None, grant=grant, reason=reason)

    @router.post("/assistant/records", dependencies=[Auth], tags=["assistant"])
    @state.operation("assistant.record")
    def assistant_record(request: Request) -> AssistantRecord:
        """For the agent's tools: records the change it made with a grant, after that change.

        Takes no body: the tool, the user's request and the arguments come from the grant, and the
        runs, outputs, keys and settings differences from what the core's routes did with it.
        """
        info = assistant.grant_info(request.headers.get("x-komadirector-grant"))
        if info is None:
            raise AssistantError("recording a change needs the grant of that change")
        effects = info.effects
        outputs, diff = list(effects.outputs), dict(effects.settings_diff)
        for run_id in effects.runs:
            try:
                job = state.jobs.get(run_id)
            except JobNotFoundError:
                continue
            if job.state == "succeeded":
                outputs += job_view(job).outputs
            run = state.runs().get(run_id)
            if effects.base_settings is not None and run is not None:
                diff = changed_settings(effects.base_settings, run.settings)
        record = AssistantRecord(
            id=assistant_records.new_id(),
            created_at=datetime.now(UTC),
            tool=info.tool,
            request=info.request,
            agent=assistant.agent_label(),
            args=info.args,
            base_run=effects.base_run,
            settings_diff=diff,
            runs=list(effects.runs),
            outputs=outputs,
            keys=list(effects.keys),
            cuts=list(effects.cuts),
            before_workflow_hash=effects.before_workflow_hash,
            after_workflow_hash=effects.after_workflow_hash,
            before_mapping_hash=effects.before_mapping_hash,
            after_mapping_hash=effects.after_mapping_hash,
            workflow_revision=effects.workflow_revision,
            workflow_diff=list(effects.workflow_diff),
        )
        with state.project() as op:
            folder, opening = op.folder, op.opening
            try:
                assistant_records.write(folder, record)
            except OSError:
                # Spent only when the record may exist (an unknown outcome counts as written); a write
                # that failed before publishing anything gives the step back.
                if assistant_records.path_of(folder, record.id).exists():
                    state.commit_effect()
                log.warning("assistant record %s could not be written", record.id)
                raise
            state.commit_effect()
        log.info("assistant record %s written for %s", record.id, info.tool)
        state.events.publish({"type": "assistant.record", "id": record.id, "opening": opening})
        return record

    @router.get("/assistant/records", dependencies=[Auth], tags=["assistant"])
    def assistant_record_list() -> AssistantRecordsView:
        """The changes assistant agents made to the open project, oldest first."""
        with state.project(read_only=True) as op:
            folder = op.folder
        return AssistantRecordsView(records=assistant_records.read_all(folder))

    return router
