"""An HTTP client for tests that drive a real core process, naming the project opening on each change.

The core refuses a change that names no opening (strict W, docs/design/project-opening.md). The app's
own clients capture the opening when the user acts; a test that sets up state through the API acts on
whatever is open, so this client reads the open project's opening right before each change and names
it. A request that names an opening or a project session itself is sent as it is, so tests of a late
or stale change still say exactly what they mean.
"""

from __future__ import annotations

import logging

import httpx

OPENING_HEADER = "X-Project-Opening"
SESSION_HEADER = "X-Project-Session"

log = logging.getLogger(__name__)


def current_opening(base_url: str, token: str) -> str:
    """The opening the core at `base_url` has open now (`none` when no project is open)."""
    r = httpx.get(f"{base_url}/project", headers={"Authorization": f"Bearer {token}"}, timeout=30)
    named = r.headers.get(OPENING_HEADER)
    if named:
        return str(named)
    if r.status_code != 200:
        return "none"
    return str(r.json()["opening"])


def following_client(base_url: str, token: str, timeout: float = 30) -> httpx.Client:
    """A client whose changes name the opening open when they go out, unless the request names one."""

    def name_opening(request: httpx.Request) -> None:
        if request.method in ("GET", "HEAD"):
            return
        if OPENING_HEADER in request.headers or SESSION_HEADER in request.headers:
            return
        request.headers[OPENING_HEADER] = current_opening(base_url, token)
        log.debug("named the open opening on %s %s", request.method, request.url.path)

    return httpx.Client(
        base_url=base_url,
        headers={"Authorization": f"Bearer {token}"},
        timeout=timeout,
        event_hooks={"request": [name_opening]},
    )
