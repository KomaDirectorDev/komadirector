"""Permission modes of the assistant: what the core does when an app tool asks to change the project.

The UI only selects a mode; the core decides here, for every change tool call, before a grant exists:

- ``manual`` (default): ask the user for every change.
- ``accept_edits``: reversible edits of the project (order, prompts, choices, keys, intent) go through;
  tools that start jobs (generation, prompt drafting) and ``import_cuts`` (which brings files from
  elsewhere on the computer into the project) still ask.
- ``plan``: read only. Change tools are refused, and the agent is told to answer with a plan; the user
  approves the plan by switching to another mode.
- ``auto``: every app tool goes through.

In every mode a job on a plugin that may reach outside the computer (a remote runner, a pool that is not
local, a setting that names a secret, a plugin that says it uses the network, or a process plugin that
does not say whether it does) asks the user: no mode covers external access or keys. The agent's own
permission requests always go to the user, and an allowed change is still a grant bound to the arguments
of that one call (`grants.py`). There is no mode that skips approvals altogether.
"""

from __future__ import annotations

from typing import Any, Literal

from ..plugins.contract import DEFAULT_RESOURCE
from ..plugins.describe import schema_requires_external, settings_schema
from ..plugins.runners import ExternalPlugin, runner_of

PermissionMode = Literal["manual", "accept_edits", "plan", "auto"]
MODES: tuple[PermissionMode, ...] = ("manual", "accept_edits", "plan", "auto")
SESSION_MODES: frozenset[PermissionMode] = frozenset({"accept_edits", "auto"})
"""Modes that let changes through without asking: each is for one project session. A client's
cached choice from an earlier project is never honoured; the next project starts in manual."""

MODE_RANK: dict[PermissionMode, int] = {"auto": 0, "accept_edits": 1, "manual": 2, "plan": 3}
"""How restrictive each mode is (higher: lets less through on its own). Manual and Plan only take
permission away from Auto and Accept edits; Plan, read only, also refuses what Manual would ask."""


def start_mode(
    requested: PermissionMode, choice: PermissionMode | None, session_named: bool
) -> PermissionMode:
    """The mode a start runs in: the most restrictive of the requested mode and the project
    session's choice (manual when none was made). Without the project session named, never a
    `SESSION_MODES` mode."""
    mode = max(requested, choice or "manual", key=MODE_RANK.__getitem__)
    if mode in SESSION_MODES and not session_named:
        return "manual"
    return mode


Decision = Literal["ask", "allow", "refuse"]

EDIT_TOOLS = frozenset(
    {
        "reorder_cuts",
        "move_cuts",
        "set_gap_prompt",
        "choose_candidates",
        "accept_as_key",
        "subdivide_gap",
        "set_key_time",
        "set_intent",
    }
)
"""Change tools that only edit the project (each can be changed back by hand); no job, no plugin, and no
file from outside the project (``IMPORT_TOOLS``)."""

JOB_TOOLS = frozenset({"generate_candidates", "draft_gap_prompt"})
"""Change tools that start a plugin job (cost, time, and possibly a service outside the computer)."""

IMPORT_TOOLS = frozenset({"import_cuts"})
"""Change tools that bring files from elsewhere on the computer into the project. Accept edits asks
for them: the agent picks the paths, and the user sees each file before it comes in."""

WORKFLOW_TOOLS = frozenset({"apply_workflow_edit", "create_workflow_pack", "revert_workflow_pack"})
"""Change tools that edit, create or revert workflow packs. Refused in plan mode; asked in manual
and accept_edits; in auto mode allowed only when the edit uses built-in nodes only and adds no
unknown-licence model."""

LOCAL_RESOURCES = frozenset({"cpu", "gpu", "render"})
"""Job pools that run on this computer. Anything else ("remote", "agent", a pool a plugin names) counts
as outside."""

PLAN_NOTE = (
    "The user chose Plan mode: do not change the project. Read what you need, then reply with a short "
    "numbered plan of the app tool calls you would make, and wait. Tools that change the project are "
    "refused in this mode."
)


def decide(
    mode: PermissionMode,
    tool: str,
    external: bool,
    always: bool = False,
    *,
    workflow_auto_safe: bool = False,
) -> Decision:
    """What happens to one change tool call. `external`: a job on a plugin that may reach outside;
    `always`: the user chose "Always allow" for this tool earlier in the session;
    `workflow_auto_safe`: for `WORKFLOW_TOOLS`, True only when every node is built-in and no
    unknown-licence model is added."""
    if mode == "plan":
        return "refuse"
    if external:
        return "ask"
    if tool in WORKFLOW_TOOLS:
        if mode == "auto" and workflow_auto_safe:
            return "allow"
        if always and workflow_auto_safe:
            return "allow"
        return "ask"
    if mode == "auto" or always:
        return "allow"
    if mode == "accept_edits" and tool in EDIT_TOOLS:
        return "allow"
    return "ask"


def job_plugin(tool: str, args: dict[str, Any]) -> str | None:
    """The plugin a job tool call runs, or None for a tool that starts no job."""
    if tool not in JOB_TOOLS:
        return None
    plugin = args.get("plugin")
    return plugin if isinstance(plugin, str) else ""


def reaches_outside(
    runner: str,
    resource: str,
    settings_schema: Any,
    network: bool | None,
    *,
    described: bool = True,
) -> bool:
    """Whether a plugin may reach outside the computer, use a key, or declare unknown schema hints.

    Undescribed external plugins, an unknown `network` flag, non-object schema roots, unresolved
    `$ref` pointers, unrecognized `x-...` extension keys in schema position, and any error during
    inspection are treated as external so Auto and Always allow ask the user instead of silently
    allowing a job.

    Args:
        runner: Runner kind (`in_process`, `process`, or `remote`).
        resource: Concurrency pool name (`cpu`, `gpu`, `render`, `remote`, etc.).
        settings_schema: Plugin settings JSON Schema value.
        network: The plugin's `network` flag. Only `False` counts as local: None (unknown) and
            values that are not a boolean count as reaching outside.
        described: False when an external plugin has not yet been described successfully.

    Returns:
        True when jobs on this plugin must ask the user in every non-Plan mode.
    """
    if not described or network is not False or runner == "remote" or resource not in LOCAL_RESOURCES:
        return True
    try:
        return schema_requires_external(settings_schema)
    except Exception:
        return True


def plugin_reaches_outside(plugin: Any) -> bool:
    """Return whether a registered plugin object must be treated as external.

    Fail-closed: an undescribed external plugin, one whose description has no usable `network` flag, a
    non-object schema root, or any error while reading or inspecting the plugin's description
    returns True. Only an in-process plugin object may leave `network` out (it then means False).

    Args:
        plugin: Registered plugin or external plugin proxy.

    Returns:
        True when jobs on this plugin must ask the user in every non-Plan mode.
    """
    try:
        if isinstance(plugin, ExternalPlugin):
            if not plugin.is_described:
                return True
            schema: Any = plugin.raw_settings_schema
            network: Any = plugin.network
            described = True
        else:
            schema = settings_schema(plugin)
            network = getattr(plugin, "network", False)
            described = True
        return reaches_outside(
            runner_of(plugin),
            str(getattr(plugin, "resource", DEFAULT_RESOURCE)),
            schema,
            network,
            described=described,
        )
    except Exception:
        return True
