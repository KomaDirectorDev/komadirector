"""Compose the core's local HTTP and WebSocket API."""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from http import HTTPMethod, HTTPStatus
from types import CodeType
from typing import Any
from urllib.parse import parse_qsl

import anyio
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .. import __version__, logs
from .. import plugins as pl
from ..assistant import AssistantError, GrantUse
from ..assistant.history import ThreadStore
from ..assistant.permissions import local_facts
from ..assistant.service import WorkflowApprovalView
from ..images import ImageError, ImageNotFoundError
from ..jobs import JobError, JobNotFoundError
from ..project import cleanup as cleanup_ops
from ..project import cuts as cut_ops
from ..project import gaps as gap_ops
from ..project import pages as page_ops
from ..project import timeline as timeline_ops
from ..project import undo as undo_ops
from ..project.errors import (
    CorruptProjectError,
    DiscardNotConfirmedError,
    JobsNotConfirmedError,
    ProjectError,
    ProjectNotFoundError,
    ProjectWriteError,
    UnopenableProjectError,
    UnsupportedVersionError,
)
from ..settings import SettingsError, config_dir
from . import (
    assistant_routes,
    cut_routes,
    gap_routes,
    job_routes,
    media_routes,
    page_routes,
    plugin_routes,
    project_routes,
    security,
    settings_routes,
    timeline_routes,
    workflow_routes,
)
from .job_routes import JobSubmission
from .models import (
    ErrorBody,
    ErrorResponse,
    Health,
)
from .route_support import (
    MODE_REVISION_HEADER,
    Auth,
    PluginNotFoundError,
    job_view,
)
from .state import (
    OPENING_HEADER,
    OPENING_NONE,
    REVISION_HEADER,
    SESSION_HEADER,
    WARNING_HEADER,
    ApiConfig,
    ApprovalOutdatedError,
    ConflictingOpeningError,
    CoreState,
    GrantWithdrawnError,
    NoProjectOpenError,
    ProjectChangedError,
    ProjectOpeningRequired,
    ProjectSavingError,
    ProjectScope,
    request_scope,
)

log = logging.getLogger(__name__)

API_VERSION = "3"


def create_app(config: ApiConfig, state: CoreState | None = None) -> FastAPI:
    """Build the core's FastAPI app: routes, auth, CORS, the opening middleware and the event stream."""
    state = state or CoreState()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        state.events.bind(asyncio.get_running_loop())
        yield
        await state.assistant.stop()
        await asyncio.to_thread(state.shutdown)

    app = FastAPI(
        title="KomaDirector core",
        version=API_VERSION,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,  # the spec is exported to a file instead of served
        # Every error has the same body; 422 replaces FastAPI's own validation error model.
        responses={
            400: {"model": ErrorResponse},
            401: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
            500: {"model": ErrorResponse},
        },
    )
    app.state.config = config
    app.state.core = state
    app.add_middleware(_ProjectScopeHeaders)
    app.add_middleware(_InternalErrors)  # inside CORS, so its 500 still gets the CORS headers
    app.add_middleware(
        CORSMiddleware,
        allow_origins=config.allowed_origins,
        allow_methods=["GET", "POST", "PUT", "DELETE"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "If-None-Match",
            OPENING_HEADER,
            SESSION_HEADER,
            REVISION_HEADER,
            MODE_REVISION_HEADER,  # an upgrade of the assistant mode names the revision it saw
        ],
        expose_headers=["ETag", OPENING_HEADER, WARNING_HEADER],
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=config.allowed_hosts)
    _add_error_handlers(app)
    _add_routes(app, state)
    return app


_STATUS: list[tuple[type[Exception], int]] = [
    (NoProjectOpenError, status.HTTP_409_CONFLICT),
    (ProjectChangedError, status.HTTP_409_CONFLICT),
    (ProjectSavingError, status.HTTP_409_CONFLICT),
    (DiscardNotConfirmedError, status.HTTP_409_CONFLICT),
    (JobsNotConfirmedError, status.HTTP_409_CONFLICT),
    (ProjectOpeningRequired, status.HTTP_428_PRECONDITION_REQUIRED),
    (ConflictingOpeningError, status.HTTP_400_BAD_REQUEST),
    (GrantWithdrawnError, status.HTTP_403_FORBIDDEN),
    (ProjectNotFoundError, status.HTTP_404_NOT_FOUND),
    (ImageNotFoundError, status.HTTP_404_NOT_FOUND),
    (PluginNotFoundError, status.HTTP_404_NOT_FOUND),
    (JobNotFoundError, status.HTTP_404_NOT_FOUND),
    (JobError, status.HTTP_400_BAD_REQUEST),
    (UnsupportedVersionError, status.HTTP_409_CONFLICT),
    (cleanup_ops.CleanupConflict, status.HTTP_409_CONFLICT),
    (cut_ops.ImportConflictError, status.HTTP_409_CONFLICT),
    (cut_ops.CutJobError, status.HTTP_409_CONFLICT),
    (undo_ops.UndoConflictError, status.HTTP_409_CONFLICT),
    (timeline_ops.TimelineConflictError, status.HTTP_409_CONFLICT),
    (gap_ops.IntentConflictError, status.HTTP_409_CONFLICT),
    (page_ops.SplitsConflictError, status.HTTP_409_CONFLICT),
    (page_ops.SplitsCutsConflictError, status.HTTP_409_CONFLICT),
    (page_ops.SplitsJobError, status.HTTP_409_CONFLICT),
    (ApprovalOutdatedError, status.HTTP_409_CONFLICT),
    (CorruptProjectError, status.HTTP_422_UNPROCESSABLE_CONTENT),
    (ProjectWriteError, status.HTTP_500_INTERNAL_SERVER_ERROR),  # the disk, not the request
    (UnopenableProjectError, status.HTTP_500_INTERNAL_SERVER_ERROR),  # a defect of the core, not the request
    (ImageError, status.HTTP_400_BAD_REQUEST),
    (SettingsError, status.HTTP_400_BAD_REQUEST),
    (ProjectError, status.HTTP_400_BAD_REQUEST),
]


def _error_response(
    type_: str, message: str, code: int, headers: Mapping[str, str] | None = None
) -> JSONResponse:
    body = ErrorResponse(error=ErrorBody(type=type_, message=message))
    return JSONResponse(body.model_dump(by_alias=True), status_code=code, headers=headers)


def _http_error_type(code: int) -> str:
    """`404` -> `NotFoundError`: the type of an error the framework answers (routing, auth)."""
    try:
        phrase = HTTPStatus(code).phrase
    except ValueError:
        return "HTTPError"
    return "".join(word[:1].upper() + word[1:] for word in phrase.replace("-", " ").split()) + "Error"


def _validation_message(errors: Sequence[Any]) -> str:
    """Pydantic's errors as one line, `body.text: String should have at most 20000 characters; ...`.

    Only where and what, never the input: a rejected value may be a secret.
    """
    parts = []
    for error in errors:
        loc = ".".join(str(p) for p in error.get("loc", ()))
        msg = str(error.get("msg", "invalid"))
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(parts) or "invalid request"


MEDIA_PREFIXES = ("/img/", "/clip/")
"""Routes a browser element loads: they may name the opening as the `opening` query (design)."""


class _ProjectScopeHeaders:
    """Hands a request's expected opening and revision to the core's opening check.

    `X-Project-Opening` names the opening the request was made for; `X-Project-Session` is its older
    name and must agree when both are sent; an image or clip URL may carry it as the `opening` query.
    Disagreeing values answer 400, also when one header is sent twice. The open project is checked
    against them under the project lock, where the change happens; the value travels in a context
    variable, which the thread a sync route runs in inherits. Every request gets a `ProjectScope`,
    so one that names no opening is pinned to the one its first check saw. The answer carries the
    opening that check saw as `X-Project-Opening` unless the route set it. The middleware also settles
    the assistant grant steps the request holds (`security.GRANT_USES`) by the grant ledger before its
    answer starts: spent when one of the request's operations committed an effect
    (`ProjectScope.committed`, `CoreState.commit_effect`), else given back, so a request that ended
    without a change (a validation error, a refusal) leaves the approved step usable.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        # Every value of both names: a header sent twice must not collapse into its last copy.
        names = (OPENING_HEADER.lower().encode("latin-1"), SESSION_HEADER.lower().encode("latin-1"))
        values: list[str | None] = [v.decode("latin-1") for k, v in scope["headers"] if k.lower() in names]
        if str(scope.get("path", "")).startswith(MEDIA_PREFIXES):
            query = scope.get("query_string", b"").decode("latin-1")
            values += [v for k, v in parse_qsl(query, keep_blank_values=True) if k == "opening"]
        # An empty value is how the UI names "no project was open" (`originHeader`): the same as `none`.
        named = {v or OPENING_NONE for v in values if v is not None}
        if len(named) > 1:
            log.warning("request refused: it names %d different project openings", len(named))
            response = _error_response(
                ConflictingOpeningError.__name__,
                "the request names two different project openings",
                status.HTTP_400_BAD_REQUEST,
            )
            await response(scope, receive, send)
            return
        opening = next(iter(named), None)
        revision = headers.get(REVISION_HEADER.lower())
        uses: list[GrantUse] = []
        scope[security.GRANT_USES] = uses
        project_scope = ProjectScope(opening=opening, revision=revision)

        def settle() -> None:
            # A step is settled once: no-op for one the slot already spent or a refusal gave back.
            for use in uses:
                if project_scope.committed:
                    use.spend()
                else:
                    use.release()
                use.leave()  # no change block of this request is in flight any more

        async def settled(message: Message) -> None:
            if message["type"] == "http.response.start":
                settle()  # before the agent can read the answer and send its next request
                served = project_scope.served
                if served is not None:
                    raw = MutableHeaders(scope=message)
                    if OPENING_HEADER not in raw:
                        raw[OPENING_HEADER] = served
            await send(message)

        token = request_scope.set(project_scope)
        try:
            await self.app(scope, receive, settled)
        finally:
            settle()
            request_scope.reset(token)


_CLIENT_GONE = (ClientDisconnect, WebSocketDisconnect)
"""What the framework raises in a route whose client closed the connection."""


def _forwarding(*calls: Callable[..., object]) -> set[CodeType]:
    """The code of middleware calls and of the functions in them that only pass a message on."""
    inner = {"settled", "tracked", "heard"}
    consts = [c for call in calls for c in (call.__code__, *call.__code__.co_consts)]
    return {c for c in consts if isinstance(c, CodeType) and c.co_name in {"__call__", *inner}}


def _route_name(scope: Scope) -> str:
    """The request's route for the log: its template, never the path (or method) the client sent."""
    path = getattr(scope.get("route"), "path", None)
    if path is None:
        return "(no route)"
    if scope["type"] != "http":
        return f"WebSocket {path}"
    return f"{scope['method'] if scope['method'] in set(HTTPMethod) else '(other method)'} {path}"


class _InternalErrors:
    """Logs an unhandled exception and answers it as a 500 `ErrorResponse`.

    Starlette's own catch-all sits outside every middleware, so its plain-text 500 has no CORS headers
    and the renderer sees a network error. This one sits inside CORS. The message names only the
    exception type: its text may carry paths or values that do not belong in a reply.

    The core's log gets one line, also for a WebSocket route and once the answer has begun: the route
    template, the type and the place in the core's own code. The exception is raised on, and the
    server logs it with its text and traceback. That is a library's record, written in diagnostic mode
    only, so there is no second one here. Nothing is sent twice because the response has started. A
    failure to make or write the line changes neither the answer nor what is raised.

    An error that says only that the client went away gives a debug line, if the server reported that
    too: as a disconnect message, or as the `OSError` of a send (ASGI). The server's own error is raised
    on, which the server handles; the framework's ends here.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        started = left = False
        refused: OSError | None = None  # the server's answer to a send, with no other error before it

        def only_left(error: BaseException | None) -> bool:
            """Whether `error` and all it was raised over say only that the client went away."""
            for _ in range(logs.MAX_FAILURE_ERRORS):  # a chain may be a loop
                if error is None or error is refused:
                    return left or error is not None
                if type(error) not in _CLIENT_GONE:
                    return False
                error = error.__cause__ or error.__context__
            return False

        async def heard() -> Message:
            nonlocal left
            message = await receive()
            left = left or message["type"] in ("http.disconnect", "websocket.disconnect")
            return message

        async def tracked(message: Message) -> None:
            nonlocal started, refused
            if message["type"] == "http.response.start":
                started = True
            before = sys.exception()
            try:
                await send(message)
            except OSError as e:
                if before is None or only_left(before):
                    refused = e
                raise

        try:
            await self.app(scope, heard, tracked)
        except Exception as exc:
            gone = False
            try:
                gone = only_left(exc)
                text = _route_name(scope)
                if not gone:
                    text += f": {logs.describe_failure(exc, _PASSING)}"
            except Exception:
                text = "a request (its details could not be read)"
            with suppress(Exception):
                if gone:
                    log.debug("the client went away: %s", text)
                else:
                    log.error("unexpected error in %s", text)
            if gone and exc is not refused:
                return
            if scope["type"] == "http" and not started:
                response = _error_response(
                    "InternalServerError",
                    f"unexpected {type(exc).__name__} in the core; see the core log",
                    status.HTTP_500_INTERNAL_SERVER_ERROR,
                )
                await response(scope, receive, send)
            raise


_PASSING = _forwarding(_ProjectScopeHeaders.__call__, _InternalErrors.__call__)
"""The middlewares' calls of the rest of the app and of the server: they say nothing about the place."""


def _add_error_handlers(app: FastAPI) -> None:
    """Every error answers `{"error": {"type", "message"}}` with its status code."""

    async def project_error(request: Request, exc: Exception) -> JSONResponse:
        code = next(c for t, c in _STATUS if isinstance(exc, t))
        # The empty state is a discovery answer too: it names the opening a client then expects.
        headers = {OPENING_HEADER: OPENING_NONE} if isinstance(exc, NoProjectOpenError) else None
        return _error_response(type(exc).__name__, str(exc), code, headers)

    async def plugin_unavailable(request: Request, exc: Exception) -> JSONResponse:
        return _error_response(type(exc).__name__, str(exc), status.HTTP_503_SERVICE_UNAVAILABLE)

    async def assistant_error(request: Request, exc: Exception) -> JSONResponse:
        return _error_response(type(exc).__name__, str(exc), status.HTTP_409_CONFLICT)

    async def workflow_edit_error(request: Request, exc: Exception) -> JSONResponse:
        return _error_response(type(exc).__name__, str(exc), status.HTTP_400_BAD_REQUEST)

    async def workflow_conflict(request: Request, exc: Exception) -> JSONResponse:
        """A changed base, a fenced pack or an unknown outcome: read the pack again (409)."""
        return _error_response(type(exc).__name__, str(exc), status.HTTP_409_CONFLICT)

    async def untrusted_project_plugin(request: Request, exc: Exception) -> JSONResponse:
        return _error_response(type(exc).__name__, str(exc), status.HTTP_409_CONFLICT)

    async def http_error(request: Request, exc: Exception) -> Response:
        assert isinstance(exc, StarletteHTTPException)
        code = exc.status_code
        if code < 400:  # not an error (a 304 raised by a route): no body
            return Response(status_code=code, headers=exc.headers)
        return _error_response(_http_error_type(code), str(exc.detail), code, exc.headers)

    async def validation_error(request: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, RequestValidationError)
        return _error_response(
            "RequestValidationError", _validation_message(exc.errors()), status.HTTP_422_UNPROCESSABLE_CONTENT
        )

    app.add_exception_handler(ProjectError, project_error)
    app.add_exception_handler(AssistantError, assistant_error)
    app.add_exception_handler(pl.WorkflowEditError, workflow_edit_error)
    app.add_exception_handler(pl.WorkflowBaseChangedError, workflow_conflict)
    app.add_exception_handler(pl.WorkflowTargetFencedError, workflow_conflict)
    app.add_exception_handler(pl.WorkflowOutcomeUnknownError, workflow_conflict)
    app.add_exception_handler(pl.ProjectPluginUntrustedError, untrusted_project_plugin)
    app.add_exception_handler(pl.PluginUnavailableError, plugin_unavailable)
    app.add_exception_handler(pl.PluginChangedError, assistant_error)
    app.add_exception_handler(StarletteHTTPException, http_error)
    app.add_exception_handler(RequestValidationError, validation_error)


def _add_routes(app: FastAPI, state: CoreState) -> None:
    def assistant_job_view(job_id: str) -> dict[str, Any] | None:
        try:
            return job_view(state.jobs.get(job_id)).model_dump(mode="json", by_alias=True)
        except JobNotFoundError:
            return None

    state.assistant.job_view = assistant_job_view
    state.assistant.history = ThreadStore(config_dir())

    def plugin_local(plugin_id: str) -> pl.PluginFacts | None:
        plugin = state.plugins.get(plugin_id)
        return local_facts(plugin) if plugin is not None else None

    state.assistant.plugin_local = plugin_local

    def plugin_identity(plugin_id: str) -> pl.PluginIdentity | None:
        entry = state.plugins.get_entry(plugin_id)
        return state.plugin_identity(entry) if entry is not None else None

    state.assistant.plugin_identity = plugin_identity

    def edits_pack_in_core(plugin_id: object, provider: object) -> bool:
        """Whether `provider`, which validated an edit, still has the id and keeps its pack in the core.

        Only `provider` can write the edit (`WorkflowProposalStore.peek`), so what holds for it here
        holds for the write, whichever plugin has the id by then.
        """
        plugin = state.plugins.get(plugin_id) if isinstance(plugin_id, str) else None
        if plugin is None:
            return False
        if plugin is not provider:
            log.info("workflow edit not allowed without a card: another plugin instance validated it")
            return False
        return pl.runner_of(plugin) == pl.IN_PROCESS and pl.workflow_target(plugin) is None

    def workflow_auto_safe(tool: str, args: Mapping[str, Any]) -> bool:
        if tool not in ("apply_workflow_edit", "create_workflow_pack"):
            return False
        proposal_id = args.get("proposal_id")
        if not isinstance(proposal_id, str) or not proposal_id:
            return False
        proposal = state.proposals.get(proposal_id)
        if proposal is None:
            return False
        if proposal.workflow_hash != args.get("workflow_hash") or proposal.mapping_hash != args.get(
            "mapping_hash"
        ):
            return False
        # A job in the queue runs a remote pack as it is when the job starts. A new pack changes none: it
        # is written only where no pack is yet (`WorkflowBase.absent`).
        if tool == "apply_workflow_edit" and not edits_pack_in_core(args.get("plugin_id"), proposal.provider):
            return False
        return proposal.auto_safe

    state.assistant.workflow_auto_safe = workflow_auto_safe

    def workflow_approval_info(tool: str, args: Mapping[str, Any]) -> WorkflowApprovalView | None:
        if tool == "revert_workflow_pack":
            pid = str(args.get("plugin_id") or "")
            rev = args.get("revision_id")
            rev_id = str(rev) if isinstance(rev, str) and rev else None
            summary = (
                f"Revert {pid} to revision {rev_id}"
                if rev_id
                else f"Revert {pid} to base pack (remove project override)"
            )
            return WorkflowApprovalView(
                action="revert",
                plugin_id=pid,
                target_pack_id=pid,
                diff=pl.WorkflowDiffView(summary=summary),
                revision_id=rev_id,
            )
        if tool not in ("apply_workflow_edit", "create_workflow_pack"):
            return None
        proposal_id = args.get("proposal_id")
        if not isinstance(proposal_id, str) or not proposal_id:
            return None
        proposal = state.proposals.get(proposal_id)
        if proposal is None:
            return None
        if proposal.workflow_hash != args.get("workflow_hash") or proposal.mapping_hash != args.get(
            "mapping_hash"
        ):
            return None
        return WorkflowApprovalView(
            action="create" if tool == "create_workflow_pack" else "apply",
            plugin_id=proposal.plugin_id,
            target_pack_id=proposal.target_pack_id,
            live_checked=proposal.live_checked,
            live_skipped_reason=proposal.live_skipped_reason,
            uses_only_builtin_nodes=proposal.uses_only_builtin_nodes,
            adds_unknown_licence_model=proposal.adds_unknown_licence_model,
            model_licence=proposal.model_licence,
            diff=proposal.diff,
            custom_nodes=[n for n in proposal.nodes if n.tier == "custom"],
            blocked_nodes=[n for n in proposal.nodes if n.tier == "blocked"],
            workflow_hash=proposal.workflow_hash,
            mapping_hash=proposal.mapping_hash,
            before_workflow_hash=proposal.before_workflow_hash,
            before_mapping_hash=proposal.before_mapping_hash,
            note=str(args.get("note") or ""),
            base_plugin_id=args.get("base_plugin_id"),
            provider_plugin_id=args.get("provider_plugin_id"),
        )

    state.assistant.workflow_approval_info = workflow_approval_info

    def project_changed_on_disk() -> str | None:
        op = state.open_project_or_none()
        return op.changed_on_disk() if op is not None else None

    state.assistant.project_changed_on_disk = project_changed_on_disk

    @app.get("/health", dependencies=[Auth], tags=["core"])
    def health() -> Health:
        """The core's version and the open opening. A request naming another opening answers 409."""
        with state.guard(write=False) as op:  # one snapshot: open and opening agree
            opening = op.opening if op is not None else OPENING_NONE
        return Health(
            version=__version__,
            api_version=API_VERSION,
            project_open=opening != OPENING_NONE,
            opening=opening,
        )

    # -------------------------------------------------------------- project

    state.on_job_event = lambda info: job_view(info).model_dump(mode="json", by_alias=True)
    submission = JobSubmission(state)
    project_router, cleanup_router = project_routes.create_routers(state)
    # Preserve the route order in the generated OpenAPI document.
    app.include_router(project_router)
    app.include_router(timeline_routes.create_router(state, submission))
    app.include_router(cleanup_router)
    app.include_router(cut_routes.create_router(state))
    app.include_router(page_routes.create_router(state))
    app.include_router(gap_routes.create_router(state))
    app.include_router(settings_routes.create_router(state))
    app.include_router(media_routes.create_router(state))
    app.include_router(assistant_routes.create_router(state))
    app.include_router(job_routes.create_router(state, submission))
    app.include_router(plugin_routes.create_router(state))
    app.include_router(workflow_routes.create_router(state))

    @app.websocket("/events")
    async def events(ws: WebSocket) -> None:
        if not security.websocket_allowed(ws):
            await ws.close(code=status.WS_1008_POLICY_VIOLATION)
            return
        await ws.accept()
        subscription, hello = state.subscribe_events(API_VERSION)
        if subscription.closed.is_set():
            return
        try:
            # A task group, not bare asyncio tasks: when the server (or a test client) cancels this
            # handler, the cancellation must reach both tasks and end here, not escape half-handled.
            async with anyio.create_task_group() as tg:
                sending = anyio.CancelScope()

                async def forward() -> None:
                    try:
                        with sending:
                            await ws.send_json(hello)
                            while not subscription.overflowed.is_set():
                                await ws.send_json(await subscription.queue.get())
                        # A new connection's hello tells the client to refetch its snapshots.
                        await ws.close(code=status.WS_1013_TRY_AGAIN_LATER, reason="Event stream overflow")
                    except (WebSocketDisconnect, RuntimeError):
                        pass  # the client is gone (RuntimeError: sending after close)
                    tg.cancel_scope.cancel()

                async def until_overflow() -> None:
                    # Interrupt a send that is waiting for a stalled socket before sending the close.
                    await subscription.overflowed.wait()
                    sending.cancel()

                async def until_closed() -> None:
                    # End the handler as soon as the core accepts shutdown so uvicorn does not wait
                    # out `timeout_graceful_shutdown` for a half-closed WebSocket.
                    await subscription.closed.wait()
                    tg.cancel_scope.cancel()

                async def until_disconnect() -> None:
                    # Clients send nothing; reading is how a closed connection is noticed. Without it
                    # the handler would wait on the queue forever, leaking the subscription.
                    try:
                        while (await ws.receive())["type"] != "websocket.disconnect":
                            pass
                    except (WebSocketDisconnect, RuntimeError):
                        pass
                    tg.cancel_scope.cancel()

                tg.start_soon(forward)
                tg.start_soon(until_overflow)
                tg.start_soon(until_closed)
                tg.start_soon(until_disconnect)
        finally:
            state.events.unsubscribe(subscription)


def openapi_spec(app: FastAPI) -> dict[str, Any]:
    from fastapi.openapi.utils import get_openapi

    return get_openapi(title=app.title, version=app.version, routes=app.routes)
