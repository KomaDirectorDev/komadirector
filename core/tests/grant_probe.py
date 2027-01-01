"""The app's MCP server for one tool call, as `fake_acp_agent.py` starts it for a grant test.

`python grant_probe.py <json: [method, path, changes]>`. Before the tool's real request reaches the core, the
same request goes out with a changed body: the core must refuse it, and the grant must still be good after.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Any

import httpx

from komadirector.assistant.mcp_server import CoreApi, build_server


class GrantProbe(httpx.AsyncHTTPTransport):
    """Try a changed body with the tool's live grant before the real request consumes it."""

    def __init__(self, method: str, path: str, changes: dict[str, Any]) -> None:
        super().__init__()
        self.method = method
        self.path = path
        self.changes = changes
        self.checked = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/assistant/records":
            assert self.checked, f"the tool never sent {self.method} {self.path}"
        if (request.method, request.url.path) == (self.method, self.path):
            body = json.loads(request.content)
            assert all(body[key] != value for key, value in self.changes.items())
            mismatched = httpx.Request(
                request.method,
                request.url,
                headers={name: request.headers[name] for name in ("Authorization", "X-KomaDirector-Grant")},
                json={**body, **self.changes},
            )
            refusal = await super().handle_async_request(mismatched)
            try:
                await refusal.aread()
                assert refusal.status_code == 403 and "not what the user approved" in refusal.text, (
                    refusal.text
                )
            finally:
                await refusal.aclose()
            self.checked = True
        return await super().handle_async_request(request)


if __name__ == "__main__":
    api = CoreApi(
        os.environ["KOMADIRECTOR_URL"],
        os.environ["KOMADIRECTOR_ASSISTANT_TOKEN"],
        transport=GrantProbe(*json.loads(sys.argv[1])),
    )
    asyncio.run(build_server(api).run_stdio_async())
