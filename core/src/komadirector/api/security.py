"""Who may call the local API.

- The server binds to 127.0.0.1 only (see `serve`).
- Every request carries the per-launch token: `Authorization: Bearer <token>`. Image URLs and the
  event WebSocket may pass it as `?token=` instead, because `<img>` and the browser WebSocket API
  cannot set headers.
- The Host header must be 127.0.0.1 or localhost, so a web page cannot reach the API through
  DNS rebinding.
- Browsers may call only from the origins the shell allows (CORS). WebSockets are not covered by
  CORS, so their Origin header is checked here.
- An assistant agent gets its own token instead of the main one. It is valid only on the routes
  the assistant allows, and routes that change the project also need a grant the user approved
  (`X-KomaDirector-Grant`; see `assistant/service.py`).
"""

from __future__ import annotations

import hmac
import logging
import secrets

from fastapi import HTTPException, Request, WebSocket, status

from ..assistant import AssistantService, Authorization, GrantUse
from .state import OPENING_NONE, ProjectScope, request_scope

log = logging.getLogger(__name__)

GRANT_USES = "komadirector.grant_uses"
"""ASGI scope key of the grant steps a request holds; settled before its answer starts (app.py)."""

LOCAL_HOSTS = ("127.0.0.1", "localhost")


def new_token() -> str:
    return secrets.token_urlsafe(32)


def _matches(given: str | None, token: str) -> bool:
    return given is not None and hmac.compare_digest(given.encode(), token.encode())


def _bearer(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    scheme, _, value = header.partition(" ")
    return value if scheme.lower() == "bearer" and value else None


def bearer_token(request: Request) -> str | None:
    """The request's bearer token (None: none sent). Never log it."""
    return _bearer(request)


async def _assistant(request: Request) -> None:
    """The assistant agent's token: allowed routes only, and a user grant for changes. Else 401/403.

    A grant covers one approved tool call, so the request's path parameters and JSON body go to the
    assistant, which checks them against what the user approved. The answer, the opening the token
    is bound to and the reserved grant step come from one decision: the request is then scoped
    to that opening, whatever header it sent (a different one is refused with 400), so the route's
    opening check refuses it if the project changed since, and a refusal there gives the step back.
    """
    service: AssistantService | None = getattr(getattr(request.app.state, "core", None), "assistant", None)
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    if service is None or path is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing or wrong token")
    grant = request.headers.get("x-komadirector-grant")
    body: object = None
    if grant:
        try:
            body = await request.json()  # cached by the request, so the route still reads it
        except ValueError:
            body = None
    result = service.authorize_request(
        _bearer(request), request.method, path, grant, request.path_params, body
    )
    if result.kind is Authorization.NO_PROJECT:
        # A project change with no project open has no authorized opening to change.
        raise HTTPException(status.HTTP_403_FORBIDDEN, "no project is open, so there is nothing to change")
    if result.kind is Authorization.NEEDS_GRANT:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "this change needs the user's approval")
    if result.kind is Authorization.NOT_APPROVED:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "this request is not what the user approved, or that approval was already used",
        )
    if result.kind is not Authorization.OK:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing or wrong token")
    use = result.use
    if use is not None:
        # Settled by the grant ledger before the answer starts (`_ProjectScopeHeaders`): spent when the
        # request committed an effect, else given back.
        uses: list[GrantUse] = request.scope.setdefault(GRANT_USES, [])
        uses.append(use)
        # The grant allowed this request: the route notes what it did, and the change record is
        # written from that (never from the agent's own account).
        request.state.assistant_grant = grant
    opening = result.opening or OPENING_NONE
    # The HTTP layer always sets a scope; a bare app (no middleware) gets one here.
    claimed = request_scope.get() or ProjectScope()
    if claimed.opening is not None and claimed.opening != opening:
        log.warning("assistant request refused: it names another opening than its token's")
        if use is not None:
            use.release()
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "the request names another project opening than the agent's"
        )
    # The same object the HTTP layer holds, so the opening the answer was served for reaches it.
    claimed.opening = opening
    claimed.assistant = True
    claimed.grant = use
    request_scope.set(claimed)


async def require_token(request: Request) -> None:
    """Header token only (all API calls)."""
    if not _matches(_bearer(request), request.app.state.config.token):
        await _assistant(request)


async def require_token_or_query(request: Request) -> None:
    """Header token, or `?token=` (image URLs)."""
    token = request.app.state.config.token
    if not (_matches(_bearer(request), token) or _matches(request.query_params.get("token"), token)):
        await _assistant(request)


def websocket_allowed(ws: WebSocket) -> bool:
    config = ws.app.state.config
    if not _matches(ws.query_params.get("token"), config.token):
        return False
    origin = ws.headers.get("origin")
    return origin is None or origin in config.allowed_origins
