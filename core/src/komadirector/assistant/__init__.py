"""Assistant: lets an LLM agent operate the app.

The core starts an agent chosen by the user and speaks the Agent Client Protocol (ACP) to it. The agent
gets the app's tools through an MCP server (`mcp_server.py`) that calls the core's own HTTP API with a
limited token. Only the generic protocols appear here: no agent, model or vendor name
(`AGENTS.md`, principle 1).
"""

from .service import (
    ASSISTANT_ROUTES,
    AssistantError,
    AssistantService,
    Authorization,
    AuthResult,
    GrantUse,
    RouteKind,
)

__all__ = [
    "ASSISTANT_ROUTES",
    "AssistantError",
    "AssistantService",
    "AuthResult",
    "Authorization",
    "GrantUse",
    "RouteKind",
]
