"""Interpret the ACP options for a single permission request."""

from __future__ import annotations

import functools
import re
from typing import Literal

from acp.schema import (
    AllowedOutcome,
    DeniedOutcome,
    PermissionOption,
    RequestPermissionResponse,
    ToolCallUpdate,
)

MCP_SERVER_NAME = "komadirector"
"""Name of the app's MCP server as the agent sees it (tool titles often carry it)."""


@functools.cache
def _app_tool_label() -> re.Pattern[str]:
    """The whole label an agent gives one of the app's MCP tools, in the forms known from ACP adapters
    and the usual `server.tool` spellings:
    `mcp__komadirector__get_project`, `get_project (komadirector MCP Server)`, `komadirector.get_project`,
    `komadirector/get_project`, `komadirector__get_project` or `komadirector: get_project`, optionally after
    `Tool: `. Built on first use to avoid importing the MCP server during ACP setup."""
    from .mcp_server import TOOL_NAMES

    server = re.escape(MCP_SERVER_NAME)
    tool = "(?:" + "|".join(map(re.escape, TOOL_NAMES)) + ")"
    forms = (
        f"mcp__{server}__{tool}",
        rf"{tool} \({server} MCP Server\)",
        rf"{server}(?:\.|/|__|: ){tool}",
    )
    return re.compile("(?:Tool: )?(?:" + "|".join(forms) + ")")


def permission_option(options: list[PermissionOption], allowed: bool | None) -> PermissionOption | None:
    """The agent's option that matches the user's answer exactly: `allow_once` or `reject_once`.

    The user answers the agent's own requests once (`AssistantService.decide` refuses "Always allow" for
    them), so an `allow_always` or `reject_always` option is never chosen: it would record one answer
    in the agent's own settings for good. None: no matching option, or the user cancelled."""
    if allowed is None:
        return None
    kind = "allow_once" if allowed else "reject_once"
    return next((o for o in options if o.kind == kind), None)


def permission_response(option: PermissionOption | None) -> RequestPermissionResponse:
    """Selects `option`, or answers "cancelled" (the request is not run) when there is none."""
    if option is None:
        return RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled"))
    return RequestPermissionResponse(outcome=AllowedOutcome(outcome="selected", option_id=option.option_id))


def is_app_tool(tool_call: ToolCallUpdate) -> bool:
    """A request for one of the app's MCP tools, as far as the agent's own labels can say.

    Title, name and kind all come from the agent, so they are never searched for a mention of the
    app: the title or the name must be exactly one of the forms agents give an MCP tool of our
    server (`_app_tool_label`), and the kind one that does not run or edit anything. A shell
    command, a file name or a search that merely contains a tool's name is never auto-allowed. An
    agent that labels the app's tools some other way is asked about like any other request.
    Allowing app tools here gives nothing away: the app's tools ask the user themselves for changes.
    """
    if tool_call.kind not in (None, "other", "read", "search", "think"):
        return False
    return any(
        label is not None and _app_tool_label().fullmatch(label.strip()) is not None
        for label in (tool_call.title, tool_call.name)
    )


def permission_action(
    tool_call: ToolCallUpdate, allow: PermissionOption | None
) -> Literal["refuse", "allow", "ask"]:
    """Refuse without an allow-once option, otherwise let app tools request their own grants."""
    if allow is None:
        return "refuse"
    return "allow" if is_app_tool(tool_call) else "ask"
