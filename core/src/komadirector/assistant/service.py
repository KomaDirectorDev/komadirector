"""The assistant session: one ACP agent process, its transcript, approvals and the agent's API access.

Everything here runs on the API server's event loop. `authorize` is called by the auth dependency and
only touches the token and the grant table, under a lock.

Safety model:
- The agent never gets the core's main token. It gets an assistant token that is valid on the routes in
  `ASSISTANT_ROUTES` only, and only while the session runs.
- Routes that change the project (`RouteKind.CHANGE`) also need a grant: the MCP tool asks for one at
  `POST /assistant/approve`, which waits for the user's decision in the UI (or approves at once when the
  user turned on auto-approve). A grant is valid for `GRANT_TTL` seconds, and only for the requests of
  that one tool call with the arguments the user saw: each request is checked against them and allowed
  once (`grants.py`). The agent holds the assistant token, so nothing it sends is taken on trust.
- The client offers no file system or terminal capability, so the agent cannot read or write files or run
  commands through the app. The agent's own permission requests go to the user, except requests for the
  app's own tools (already gated by grants).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import io
import json
import logging
import os
import secrets
import shutil
import sys
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from enum import Enum, StrEnum
from pathlib import Path
from typing import Any, Literal, cast

from acp import PROTOCOL_VERSION, Client, RequestError
from acp.schema import (
    AgentMessageChunk,
    AgentPlanUpdate,
    AgentThoughtChunk,
    ClientCapabilities,
    ConfigOptionUpdate,
    EnvVariable,
    FileSystemCapabilities,
    ImageContentBlock,
    Implementation,
    McpServerStdio,
    PermissionOption,
    RequestPermissionResponse,
    SessionConfigOptionSelect,
    SessionConfigSelectGroup,
    SessionUpdateNotice,
    TextContentBlock,
    ToolCallProgress,
    ToolCallStart,
    ToolCallUpdate,
    UsageUpdate,
)
from acp.stdio import spawn_agent_process
from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from .. import __version__, logs
from .. import plugins as pl
from ..connections import without_secrets
from ..fileio import retry_refused
from ..project.errors import ProjectChangedError
from .agent_permissions import MCP_SERVER_NAME, permission_action, permission_option, permission_response
from .approval_rules import RULES, Replaces, World, checked_args, steps_of
from .grants import MAX_ARGS_CHARS, RECORD, Done, Effects
from .history import ConversationLocks, MoveResult, ThreadRecord, ThreadStore, new_id, now, project_key
from .mentions import context_text
from .permissions import (
    MODE_RANK,
    MODES,
    PLAN_NOTE,
    WORKFLOW_TOOLS,
    PermissionMode,
    job_plugin,
    start_mode,
)
from .permissions import decide as mode_decision

log = logging.getLogger(__name__)

GRANT_TTL = 16 * 60.0
"""Seconds a user approval lets one tool call change the project (long enough for one generate job)."""

AUTH_REQUIRED = -32000
"""ACP's error code for an agent the user has to log in to first."""
STARTUP_TIMEOUT = 120.0
"""Seconds for the agent to answer `initialize` and `session/new` (first runs may download things)."""

SHUTDOWN_GRACE_SEC = 5.0
"""How long a retired thread's ACP session gets to end, and again after it was cancelled."""

NOTIFICATION_TASK = "acp.Connection.notification"
"""The task name the ACP SDK gives each incoming notification handler (`acp.connection.Connection`)."""

UPDATE_SETTLE_TIMEOUT = 5.0
"""Seconds a finished turn waits for the agent's last updates to be handled (`_settle_updates`)."""

HISTORY_MOVE_WAIT = 2.0
"""Seconds opening a project waits for conversations an earlier Save as left behind."""
DELETE_SAVE_WAIT = HISTORY_MOVE_WAIT
"""Seconds deleting a conversation waits for an in-flight save of it (`_saving`) before refusing so it
does not hold the opening's operation queue behind a slow write."""
FILE_IN_USE = (32, 33)
"""Windows' error numbers for a file that another program has open or has locked a part of."""
UNSAVED_QUIT_TIMEOUT = 2.0
"""Seconds quitting waits while retrying conversations whose earlier saves all failed."""
MAX_ENTRIES = 500

MAX_IMAGES = 4
"""Images the user may attach to one message."""

SLOW_PROMPT_S = 5.0
"""A message that takes longer than this to be queued is logged as a warning."""

SLOW_START_S = 20.0
"""An agent that takes longer than this to be ready is logged as a warning."""

SLOW_SAVE_S = 5.0
"""Saving a conversation, or waiting for the save lock, for longer than this is logged as a warning."""

SLOW_ANSWER_S = 20.0
"""A message that the agent has sent no update for after this time is logged as a warning."""

MAX_DETAIL_CHARS = 40_000
"""Longest approval detail shown in full. The agent's own permission requests can be longer; then the
entry says how many characters it leaves out. An app tool's arguments (`MAX_ARGS_CHARS`) always fit."""

IMAGE_MAX_SIDE = 1568
"""Attached images are scaled down to this longest side before they go to the agent."""

IMAGE_MAX_BYTES = 50 * 1024 * 1024
"""Attached files larger than this are refused before they are decoded."""

INTRO = (
    "You are the assistant inside KomaDirector, a desktop app that lays out comic panels (cuts), fills the "
    "gaps between neighbouring cuts with generated in-between images, and builds a video. Operate the app "
    f"only through the `{MCP_SERVER_NAME}` MCP tools: read the project with get_project before changing it, "
    "and use the UI tools to show the user what you are working on. Tools that change the project wait for "
    "the user's approval; if one is denied, do not retry it, ask the user instead. Keep replies short."
)


class AssistantError(Exception):
    """The request does not fit the assistant's state (for example: no agent running)."""


class RouteKind(StrEnum):
    READ = "read"
    UI = "ui"
    CHANGE = "change"
    APPROVE = "approve"


ASSISTANT_ROUTES: dict[tuple[str, str], RouteKind] = {
    ("GET", "/project"): RouteKind.READ,
    ("GET", "/plugins"): RouteKind.READ,
    ("GET", "/jobs"): RouteKind.READ,
    ("GET", "/jobs/{job_id}"): RouteKind.READ,
    ("GET", "/runs/{run_id}"): RouteKind.READ,
    ("GET", "/plugins/{plugin_id}"): RouteKind.READ,
    ("GET", "/plugins/{plugin_id}/workflow"): RouteKind.READ,
    ("GET", "/plugins/{plugin_id}/workflow/nodes"): RouteKind.READ,
    ("POST", "/plugins/{plugin_id}/workflow/validate"): RouteKind.READ,
    ("GET", "/assistant/records"): RouteKind.READ,
    ("GET", "/img/cut/{cut_id}"): RouteKind.READ,
    ("GET", "/img/file/{rel:path}"): RouteKind.READ,
    ("POST", "/cuts/import"): RouteKind.CHANGE,
    ("PUT", "/cuts/order"): RouteKind.CHANGE,
    ("POST", "/cuts/move"): RouteKind.CHANGE,
    ("PUT", "/gaps/{after}/{before}/prompt"): RouteKind.CHANGE,
    ("PUT", "/gaps/{after}/{before}/chosen"): RouteKind.CHANGE,
    ("POST", "/gaps/{after}/{before}/keys"): RouteKind.CHANGE,
    ("PUT", "/keys/{key_id}/time"): RouteKind.CHANGE,
    ("PUT", "/gaps/{after}/{before}/intent"): RouteKind.CHANGE,
    ("POST", "/plugins/{plugin_id}/workflow/apply"): RouteKind.CHANGE,
    ("POST", "/workflows"): RouteKind.CHANGE,
    ("POST", "/plugins/{plugin_id}/workflow/revert"): RouteKind.CHANGE,
    ("POST", "/assistant/records"): RouteKind.CHANGE,
    ("POST", "/jobs"): RouteKind.CHANGE,
    ("POST", "/assistant/ui"): RouteKind.UI,
    ("POST", "/assistant/approve"): RouteKind.APPROVE,
}
"""What the agent's token may call. Nothing that deletes, discards or touches files or settings."""


UNREAD: Any = object()
"""`Grant.baseline` of a grant nobody read one for: its change is refused if it replaces something."""


@dataclass
class Grant:
    """What the user approved: one app tool call, while the agent answered one request."""

    expires: float
    tool: str
    summary: str
    request: str
    args: dict[str, Any] = field(default_factory=dict)
    used: set[int] = field(default_factory=set)
    """Indexes of the tool's steps (`approval_rules.steps_of`) already spent; each request is allowed once."""
    reserved: set[int] = field(default_factory=set)
    """Indexes of steps a request in flight holds (`GrantUse`): spent when its operation committed an
    effect, given back when the request ends without one. A reserved step cannot be used by a
    second copy."""
    effects: Effects = field(default_factory=Effects)
    """What the allowed requests did, noted by the core's routes; the change record is written from it."""
    opening: str | None = None
    """The project opening this grant was issued in; checked on every use, and the only opening a
    request made with it can change (docs/design/project-opening.md)."""
    auto_mode: PermissionMode | None = None
    """The mode that allowed this grant on its own (None: the user allowed it, by answering or by a
    standing Always allow for the tool). A later choice of a more restrictive mode revokes it."""
    baseline: Any = UNREAD
    """What the change replaces (`approval_rules.Replaces`), as it was when the grant was issued, or after
    the last approved change of the same conversation since. Compared before the change."""
    stale: bool = False
    """What the change replaces was changed by the user, or by nobody known, after the grant was issued.
    Never false again, also when it was put back or an approved change came after it."""
    external_consent: bool = False
    """The user allowed a job on a card that said it may reach outside the computer."""
    local_only: pl.PluginFacts | None = None
    """For a job without that consent (let through by a mode or an Always allow, or allowed on a card that
    did not say external): the facts for which its plugin counted as local. The job runs only while they
    are still true (`CoreState.job_limit`)."""
    plugin: pl.PluginIdentity | None = None
    """For a job: the plugin its approval was given for. Another one under the same id, or an edited
    workflow pack, does not run with it (`CoreState.check_job_plugin`)."""
    on_card: bool = False
    """The user saw this call on a card and allowed it there (also with Always allow as the answer). False
    when the core issued the grant without asking: a mode, or an Always allow given for an earlier call.
    Only the core sets it; an edited or new workflow pack is trusted only with it
    (`CoreState.seen_by_user`)."""


class Authorization(Enum):
    """What `AssistantService.authorize_request` decided for a request made with the agent's token."""

    OK = "ok"
    DENIED = "denied"
    NEEDS_GRANT = "needs_grant"
    NOT_APPROVED = "not_approved"
    """The grant is valid, but this request is not (or no longer) part of what the user approved."""
    NO_PROJECT = "no_project"
    """A change with no project open: there is no authorized opening to change (403 10b)."""


class GrantUse:
    """One step of a grant that one request holds.

    `AssistantService.authorize_request` reserves the step under the service lock, so two copies of a
    request cannot both use it. The core's ledger settles it (`CoreState.commit_effect`): the step is
    spent when the request's operation committed an effect (a project save, a job admitted, a workflow
    or record write, also one whose outcome is unknown), together with the effects the route noted,
    as the operation ends in its slot. A request that ends without committing anything (refused at
    admission, a Save as copying, a validation error) gives it back (`release`), so the tool can try
    again with the same grant. A refusal that is final ends the whole grant (`withdraw`). Before a
    commit the core asks `live`: a grant that expired, was revoked
    (stop, a downgrade, a project switch) or belongs to another opening since the reservation commits
    nothing.
    """

    def __init__(self, service: AssistantService, grant_id: str, grant: Grant, step: int, token: str) -> None:
        self._service = service
        self.grant_id = grant_id
        self.grant = grant
        self.step = step
        self._token = token
        self.state: Literal["reserved", "released", "spent"] = "reserved"
        self.changing = False
        """Inside a change block: passed its live check and not yet ended (`enter` / `leave`)."""

    def release(self) -> None:
        """Give the step back: the request ended without committing a change."""
        self._service._settle(self, spend=False)

    def spend(self) -> None:
        """Spend the step: the request's change committed, or may have (unknown counts as committed)."""
        self._service._settle(self, spend=True)

    def withdraw(self) -> None:
        """End the whole grant: the request was refused for good, so no step of it is ever allowed again."""
        self._service._withdraw(self)

    def outdated(self, world: World) -> bool:
        """Whether what this change replaces is not what it was at the approval (`Replaces`)."""
        return self._service._outdated(self, world)

    def live(self) -> bool:
        """Whether the grant still allows this step now: same token, not revoked or expired, same opening."""
        return self._service._grant_live(self, self._token)

    def enter(self) -> bool:
        """The live check of a change block, and its registration in the same look.

        True: the grant is live, and the step counts as changing until `leave`, so a Stop that revokes
        the grant now delays completion until the change ends, while answering 202 at once. False: the
        grant is gone; nothing is registered. Calling it again while changing checks again.
        """
        return self._service._enter_change(self, self._token)

    def leave(self) -> None:
        """The change block's operation ended (also when it raised); idempotent."""
        self._service._leave_change(self, self._token)


@dataclass(eq=False)
class StopCleanup:
    """The one owner of a stopped thread's cleanup, keyed by its opening and thread instance.

    Created under the service lock when the thread is stopped (Stop, or its agent
    ending on its own), and never a second time for the same thread: a retried Stop, the agent's exit or a
    late result joins it. It waits until the last change of the thread's token that passed its grant check
    left (`drained`, set from `GrantUse.leave` through the loop, never a worker thread), then retires the
    thread, ends its ACP session and publishes the stopped status, each once. It does not depend on the
    ACP process, on any request or on the operation queue.
    """

    thread: AssistantThread
    why: str
    loop: asyncio.AbstractEventLoop
    drained: asyncio.Event = field(default_factory=asyncio.Event)
    failure: str | None = None
    interrupted: bool = False
    task: asyncio.Task[None] | None = None
    done: bool = False
    """True once retirement, shutdown and the stopped status were done (or found done)."""


@dataclass(frozen=True)
class AuthResult:
    """What `AssistantService.authorize_request` decided, all from one look under the service lock.

    The answer, the opening the agent's token is bound to (None: no project is open), and for a change
    the reserved grant step (never a second lookup of the grant afterwards).
    """

    kind: Authorization
    opening: str | None = None
    use: GrantUse | None = None


# ------------------------------------------------------------------ view models (API and events)


class _View(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, json_schema_serialization_defaults_required=True
    )


AssistantState = Literal["stopped", "starting", "ready", "busy", "error"]
EntryKind = Literal["user", "agent", "thought", "tool", "approval", "plan", "notice"]


class AgentInfo(_View):
    name: str
    title: str | None = None
    version: str


class WorkflowApprovalView(_View):
    """Workflow change, safety tiers and model licence for the approval card."""

    action: Literal["apply", "create", "revert"]
    plugin_id: str
    target_pack_id: str
    live_checked: bool = False
    live_skipped_reason: str | None = None
    uses_only_builtin_nodes: bool = False
    adds_unknown_licence_model: bool = False
    model_licence: pl.ModelLicence = Field(default_factory=lambda: pl.ModelLicence(status="unknown"))
    diff: pl.WorkflowDiffView = Field(default_factory=pl.WorkflowDiffView)
    custom_nodes: list[pl.WorkflowNodeSafety] = Field(default_factory=list)
    blocked_nodes: list[pl.WorkflowNodeSafety] = Field(default_factory=list)
    workflow_hash: str | None = None
    mapping_hash: str | None = None
    before_workflow_hash: str | None = None
    before_mapping_hash: str | None = None
    revision_id: str | None = None
    note: str = Field("", description="The agent's own text about the change: show it as the agent's")
    base_plugin_id: str | None = Field(
        None, description="The pack a new one starts from, as the agent says: not checked by the core"
    )
    provider_plugin_id: str | None = Field(
        None, description="The plugin that makes a new pack, as the agent named it (none: the validating one)"
    )


def _omit_optional_entry_fields(schema: dict[str, Any]) -> None:
    """Keep optional backward-compatible fields out of `AssistantEntry`'s OpenAPI `required` list."""
    required = schema.get("required")
    if isinstance(required, list):
        for name in ("threadInstance", "clientId"):
            if name in required:
                required.remove(name)


class AssistantEntry(_View):
    """One transcript item. The UI replaces the item with the same id when it changes."""

    # Older clients and saved conversation files can omit these. Keep other response defaults required.
    model_config = ConfigDict(json_schema_extra=_omit_optional_entry_fields)

    id: str
    kind: EntryKind
    text: str = ""
    title: str = ""
    status: str = Field(
        "",
        description=(
            "tool: pending/in_progress/completed/failed; approval: pending/allowed/always/denied/cancelled/"
            "auto/refused/outdated (always: allowed, and later calls of the same app tool need no approval "
            "this session; auto: allowed by the permission mode or an earlier Always allow; refused: Plan "
            "mode; outdated: the user allowed it, but what the card showed had changed, so it was not run)"
        ),
    )
    detail: str = Field(
        "",
        description=(
            "tool: arguments or result (shortened); approval: everything the approval covers, in full "
            "(an agent request past 40 000 characters says how many it leaves out)"
        ),
    )
    external: bool = Field(
        False,
        description=(
            "approval: a job on a plugin that may reach outside the computer or use a key; asked in every "
            "mode, and never allowed for the rest of the session"
        ),
    )
    source: Literal["agent", "app", ""] = Field(
        "", description="approval: who asks (the agent, or an app tool)"
    )
    attachments: list[str] = Field(
        default_factory=list, description="user: names of the images attached to the message"
    )
    attachment_paths: list[str] = Field(
        default_factory=list,
        description=(
            "user: absolute paths of the images attached to the message, in the order of `attachments` "
            '(the dock\'s "Add these as cuts" imports them)'
        ),
    )
    mentions: list[str] = Field(
        default_factory=list,
        description="user: short labels of what the message refers to (cuts, gaps, timeline items, files)",
    )
    writes: str = Field(
        "",
        description=(
            "approval: what an app tool changes, in the core's words and with the names it knows, never the "
            "agent's; empty for the agent's own requests"
        ),
    )
    workflow_approval: WorkflowApprovalView | None = Field(
        None,
        description=("approval: core-computed workflow diff, custom-node warnings and model licence status"),
    )
    thread_instance: int = Field(
        0,
        description=(
            "approval: the thread instance (`AssistantStatus.threadInstance`) the card was asked in. "
            "`POST /assistant/approvals/{id}` names it, so an answer never reaches another thread's "
            "approval"
        ),
    )
    client_id: str | None = Field(
        None,
        description=(
            "user: optional client-made label echoed from POST /assistant/prompt on the live "
            "transcript entry; not written to conversation files"
        ),
    )


OPTION_CATEGORIES = ("model", "thought_level")
"""The agent's session settings the dock offers (ACP `category`): its model and its reasoning effort."""


class AgentChoice(_View):
    value: str
    name: str


class AgentOption(_View):
    """A setting the agent offers for its session (ACP session config option), shown only when offered."""

    id: str
    name: str
    category: str = Field(description="model or thought_level (the agent's reasoning effort)")
    current_value: str
    choices: list[AgentChoice]


class ContextUsage(_View):
    used: int = Field(description="Tokens in the agent's context")
    size: int = Field(description="The agent's context window in tokens")


class AssistantStatus(_View):
    """The assistant as clients see it: state, agent, permission mode, thread and transcript."""

    state: AssistantState
    message: str = ""
    command: list[str] = Field(default_factory=list)
    agent: AgentInfo | None = None
    mode: PermissionMode = Field(
        "manual",
        description=(
            "What the core does with the agent's project changes: manual asks for each one, accept_edits "
            "allows edits but asks for jobs, plan refuses changes, auto allows app tools. A job on a plugin "
            "that may reach outside the computer or use a key always asks."
        ),
    )
    auto_approve: bool = Field(False, description="mode is auto (kept for older clients)")
    requested_mode: PermissionMode | None = Field(
        None,
        description=(
            "The mode the last start asked for, when the agent started in another one (`mode`, the mode "
            "applied): auto and accept_edits apply only when chosen in the open project session "
            "(`PUT /assistant/mode` or the `assistant.mode` setting with its X-Project-Session), "
            "otherwise the agent starts in manual, or in plan while that is the saved mode"
        ),
    )
    thread_instance: int = Field(
        0,
        description=(
            "Changes with every start and stop: the same `threadId` resumed later is another instance. "
            "A thread-bound message (`POST /assistant/prompt` `threadInstance`) names it"
        ),
    )
    core_instance: str = Field(
        "",
        description="Names this core process: `revision` and `modeRevision` count within one instance",
    )
    mode_revision: int = Field(
        0,
        description=(
            "Counts the permission mode choices the core took (and project switches), in this core "
            "process. Choosing auto or accept_edits must send it as X-Assistant-Mode-Revision: a choice "
            "made since answers 409. Also `assistantModeRevision` of `GET /settings`"
        ),
    )
    revision: int = Field(
        0,
        description=(
            "Grows with every change of this status in this core process: a snapshot with a lower "
            "revision than one already seen is older"
        ),
    )
    agent_options: list[AgentOption] = Field(
        default_factory=list, description="The agent's model and effort settings, when it offers them"
    )
    image_prompts: bool = Field(False, description="The agent accepts images in prompts")
    thread_id: str | None = Field(None, description="The thread being shown (`GET /assistant/threads`)")
    usage: ContextUsage | None = Field(None, description="Context use, when the agent reports it")
    entries: list[AssistantEntry] = Field(default_factory=list)


TITLE_CHARS = 80


def thread_title(entries: list[AssistantEntry]) -> str:
    """The first line of the user's first message, like the dock's header."""
    first = next((e.text for e in entries if e.kind == "user" and e.text.strip()), "")
    line = first.strip().splitlines()[0].strip() if first.strip() else "New thread"
    return line if len(line) <= TITLE_CHARS else line[: TITLE_CHARS - 1] + "…"


def stopped_texts(error: BaseException, tail: Iterable[str]) -> tuple[str, str]:
    """The "Agent stopped" notice (which the thread keeps) and the error state for a stopped agent.

    `error` is what stopped it; `tail` is its stderr, already kept by `logs.keep_child_line`.
    The error's text can quote what the agent sent, so it is kept like its stderr
    (`logs.retained_text`), split only where registration splits a value.
    """
    said = logs.retained_text(str(error))
    kept = "\n".join(tail)
    notice = _short(f"{said}\n{kept}".strip(), 2000)
    return notice, _short(said or type(error).__name__, 300)


def _short(value: Any, limit: int = 600) -> str:
    if value is None:
        return ""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _approval_detail(value: Any) -> str:
    """Everything an approval is about, readable; past `MAX_DETAIL_CHARS` it says what it leaves out."""
    if value is None:
        return ""
    if isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, ensure_ascii=False, indent=2, default=str)
        if len(text) > MAX_DETAIL_CHARS:  # indentation can make long lists much longer
            text = json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= MAX_DETAIL_CHARS:
        return text
    left = len(text) - MAX_DETAIL_CHARS
    return f"{text[:MAX_DETAIL_CHARS]}\n… {left} more characters not shown. Deny if you need to see them."


class _PromptTimer:
    """Logs how long a user's message took to be queued, by step.

    Usually one debug line. Over `SLOW_PROMPT_S` it is a warning, and another one is written while the
    message still waits, so a request that never answers leaves its step in the log too. Only times and
    the number of images are logged, never the text, a file name or a path.
    """

    def __init__(self, images: int) -> None:
        self.images = images
        self.images_done = 0
        self.step = "images"
        self._start = self._images_end = time.monotonic()
        self._slot: float | None = None
        self._watch: asyncio.TimerHandle | None = None

    def __enter__(self) -> _PromptTimer:
        self._watch = asyncio.get_running_loop().call_later(SLOW_PROMPT_S, self._still_waiting)
        return self

    def __exit__(self, kind: type[BaseException] | None, *exc: object) -> None:
        if self._watch is not None:
            self._watch.cancel()
        end = time.monotonic()
        images_end = end if self.step == "images" else self._images_end
        slot = self._slot if self._slot is not None else end
        log.log(
            logging.WARNING if end - self._start > SLOW_PROMPT_S else logging.DEBUG,
            "assistant message %s after %.2f s: %d of %d image(s) %.2f s, operation queue %.2f s",
            "queued" if kind is None else f"refused ({kind.__name__})",
            end - self._start,
            self.images_done,
            self.images,
            images_end - self._start,
            max(0.0, slot - images_end),
        )

    def waiting_for_slot(self) -> None:
        """The images are done; the message now waits for its turn in the operation queue."""
        self.step, self._images_end = "operation queue", time.monotonic()

    def in_slot(self) -> None:
        """The message's turn came."""
        self.step, self._slot = "adding the message", time.monotonic()

    def _still_waiting(self) -> None:
        log.warning(
            "assistant message still not queued after %.0f s: step %s, %d of %d image(s) done",
            SLOW_PROMPT_S,
            self.step,
            self.images_done,
            self.images,
        )


class _StartTimer:
    """Logs how long an agent took to be ready, by step.

    Usually one debug line. Over `SLOW_START_S` it is a warning, and another one is written while the
    agent is still not ready, so a start that never ends leaves its step in the log too. Only the
    thread's number and times are logged, never the command, a path or anything the agent said.
    """

    def __init__(self, instance: int) -> None:
        self._instance = instance
        self._start = self._step_start = time.monotonic()
        self._step = "starting the process"
        self._done: list[str] = []
        self._watch: asyncio.TimerHandle | None = asyncio.get_running_loop().call_later(
            SLOW_START_S, self._still_starting
        )

    def next(self, step: str) -> None:
        """The step so far ended; the start now waits for `step`."""
        now_ = time.monotonic()
        self._done.append(f"{self._step} {now_ - self._step_start:.2f} s")
        self._step, self._step_start = step, now_

    def ready(self) -> None:
        """The agent is ready for messages."""
        self._end("ready")

    def ended(self) -> None:
        """The start is over: says so when the agent was never ready, else does nothing."""
        self._end("ended before it was ready")

    def _end(self, how: str) -> None:
        if self._watch is None:
            return
        self._watch.cancel()
        self._watch = None
        self.next("")
        took = time.monotonic() - self._start
        level = logging.WARNING if took > SLOW_START_S else logging.DEBUG
        log.log(
            level,
            "assistant thread %d: agent %s after %.2f s: %s",
            self._instance,
            how,
            took,
            ", ".join(self._done),
        )

    def _still_starting(self) -> None:
        log.warning(
            "assistant thread %d: agent still not ready after %.0f s: %s",
            self._instance,
            SLOW_START_S,
            self.so_far(),
        )

    def so_far(self) -> str:
        """The steps that ended, with their times, and the present one."""
        return ", ".join([*self._done, f"now {self._step}"] if self._watch is not None else self._done)


class _SaveTimer:
    """Logs how long one save of a conversation took, by step.

    Usually one debug line. Over `SLOW_SAVE_S` it is a warning, and another one is written while the save
    is still not done, so a disk that never answers leaves its step in the log too. Only the thread's
    number, what the save followed and times are logged. `next` is called by the thread that saves.
    """

    def __init__(self, instance: int, after: str) -> None:
        self._instance, self._after = instance, after
        self._start = self._step_start = time.monotonic()
        self._step = "waiting for a free thread"
        self._done: list[str] = []
        self._watch: asyncio.TimerHandle | None = None
        self._warned = False
        """The warning was given: the last line is one too. The timer may fire a little early, so the
        whole time alone does not say it."""

    def __enter__(self) -> _SaveTimer:
        self._watch = asyncio.get_running_loop().call_later(SLOW_SAVE_S, self._still_saving)
        return self

    def next(self, step: str) -> None:
        """The step so far ended; the save goes on with `step`."""
        now_ = time.monotonic()
        self._done.append(f"{self._step} {now_ - self._step_start:.2f} s")
        self._step, self._step_start = step, now_

    def __exit__(self, *exc: object) -> None:
        if self._watch is not None:
            self._watch.cancel()
        self.next("")
        took = time.monotonic() - self._start
        log.log(
            logging.WARNING if self._warned or took > SLOW_SAVE_S else logging.DEBUG,
            "assistant thread %d: save after %s took %.2f s: %s",
            self._instance,
            self._after,
            took,
            ", ".join(self._done),
        )

    def _still_saving(self) -> None:
        self._warned = True
        log.warning(
            "assistant thread %d: save after %s still not done after %.0f s: now %s",
            self._instance,
            self._after,
            SLOW_SAVE_S,
            self._step,
        )


class _TurnTimer:
    """Logs how long the agent took for one message: until its first update, and until the turn ended.

    Both count from the moment the message was queued. A turn may take long, so only a late first update
    is a warning; it is logged once while nothing has come yet, and again with the turn's end. Only the
    thread's number and times are logged.
    """

    def __init__(self, instance: int, queued: float) -> None:
        self._instance, self._start = instance, queued
        self._first: float | None = None
        self._watch: asyncio.TimerHandle | None = None
        self._warned = False
        """As in `_SaveTimer`: the warning was given, so the last line is one too."""

    def __enter__(self) -> _TurnTimer:
        left = max(0.0, self._start + SLOW_ANSWER_S - time.monotonic())
        self._watch = asyncio.get_running_loop().call_later(left, self._still_nothing)
        return self

    def update(self) -> None:
        """The agent sent an update or asked for a permission."""
        if self._first is None:
            self._first = time.monotonic() - self._start
            if self._watch is not None:
                self._watch.cancel()

    def __exit__(self, kind: type[BaseException] | None, *exc: object) -> None:
        if self._watch is not None:
            self._watch.cancel()
        took = time.monotonic() - self._start
        quiet = took if self._first is None else self._first
        log.log(
            logging.WARNING if self._warned or quiet > SLOW_ANSWER_S else logging.DEBUG,
            "assistant thread %d: turn %s after %.2f s: %s",
            self._instance,
            "ended" if kind is None else "broken off",
            took,
            "no update" if self._first is None else f"first update after {self._first:.2f} s",
        )

    def _still_nothing(self) -> None:
        self._warned = True
        log.warning(
            "assistant thread %d: no update from the agent %.0f s after its message",
            self._instance,
            SLOW_ANSWER_S,
        )


def _image_block(path: Path) -> ImageContentBlock:
    """An attached image as an ACP image block: decoded, scaled down, re-encoded (PNG or JPEG)."""
    from PIL import Image, ImageOps, UnidentifiedImageError

    if not path.is_absolute():
        raise AssistantError(f"image path must be absolute: {path}")
    try:
        if path.stat().st_size > IMAGE_MAX_BYTES:
            raise AssistantError(f"image is too large: {path.name}")
        with Image.open(path) as opened:
            image = ImageOps.exif_transpose(opened)
            image.thumbnail((IMAGE_MAX_SIDE, IMAGE_MAX_SIDE))
            alpha = image.mode in ("RGBA", "LA", "P")
            image = image.convert("RGBA" if alpha else "RGB")
            buffer = io.BytesIO()
            image.save(buffer, format="PNG" if alpha else "JPEG", quality=90)
    except FileNotFoundError:
        raise AssistantError(f"image not found: {path}") from None
    except (UnidentifiedImageError, OSError) as e:
        raise AssistantError(f"not a readable image: {path.name} ({e})") from None
    return ImageContentBlock(
        type="image",
        data=base64.b64encode(buffer.getvalue()).decode("ascii"),
        mime_type="image/png" if alpha else "image/jpeg",
    )


def _agent_options(options: list[Any] | None) -> list[AgentOption]:
    """The agent's model and effort selects (ACP session config options), groups flattened; other
    settings and other kinds of option are left out."""
    out: list[AgentOption] = []
    for option in options or []:
        root = getattr(option, "root", option)
        if not isinstance(root, SessionConfigOptionSelect) or root.category not in OPTION_CATEGORIES:
            continue
        choices: list[AgentChoice] = []
        for item in root.options:
            values = item.options if isinstance(item, SessionConfigSelectGroup) else [item]
            choices += [AgentChoice(value=v.value, name=v.name) for v in values]
        if choices:
            out.append(
                AgentOption(
                    id=root.id,
                    name=root.name,
                    category=str(root.category),
                    current_value=root.current_value,
                    choices=choices,
                )
            )
    return out


def _content_text(blocks: Any) -> str:
    """Text of ACP tool-call content (a list of `{type: content, content: {type: text, text}}`)."""
    parts: list[str] = []
    for item in blocks or []:
        inner = getattr(item, "content", None)
        text = getattr(inner, "text", None)
        if isinstance(text, str):
            parts.append(text)
    return "\n".join(parts)


# ------------------------------------------------------------------ the ACP client side


class _Client:
    """What the agent may call on us. File system, terminal and extension methods are refused.

    One client per thread: every callback names the thread it came from, so a thread that was stopped
    or whose opening was retired never reaches the service's transcript, status or approvals.
    """

    def __init__(self, service: AssistantService, thread: AssistantThread) -> None:
        self._service = service
        self._thread = thread

    def on_connect(self, conn: Any) -> None:
        pass

    async def session_update(self, session_id: str, update: Any, **kwargs: Any) -> None:
        self._service._on_update(self._thread, update)

    async def request_permission(
        self, session_id: str, tool_call: ToolCallUpdate, options: list[PermissionOption], **kwargs: Any
    ) -> RequestPermissionResponse:
        return await self._service._on_permission(self._thread, tool_call, options)

    async def read_text_file(self, *args: Any, **kwargs: Any) -> Any:
        raise RequestError.method_not_found("fs/read_text_file")

    async def write_text_file(self, *args: Any, **kwargs: Any) -> Any:
        raise RequestError.method_not_found("fs/write_text_file")

    async def create_terminal(self, *args: Any, **kwargs: Any) -> Any:
        raise RequestError.method_not_found("terminal/create")

    async def terminal_output(self, *args: Any, **kwargs: Any) -> Any:
        raise RequestError.method_not_found("terminal/output")

    async def release_terminal(self, *args: Any, **kwargs: Any) -> Any:
        raise RequestError.method_not_found("terminal/release")

    async def wait_for_terminal_exit(self, *args: Any, **kwargs: Any) -> Any:
        raise RequestError.method_not_found("terminal/wait_for_exit")

    async def kill_terminal(self, *args: Any, **kwargs: Any) -> Any:
        raise RequestError.method_not_found("terminal/kill")

    async def ext_method(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        raise RequestError.method_not_found(method)

    async def ext_notification(self, method: str, params: dict[str, Any]) -> None:
        return None


# ------------------------------------------------------------------ the thread owner

Prompt = tuple[str, list[TextContentBlock | ImageContentBlock]]


@dataclass(eq=False)
class ToolCard:
    """The card of an app tool: what the user's Allow does, and what came of it."""

    issue: Callable[[bool], object]
    """Called by the answer itself (`decide`, in the opening's slot; its argument: Always allow), so the
    approval is over when the user's answer is out: an edit made after it is never taken for approved."""
    outcome: object = None
    """The grant, `_OUTDATED`, or None: nothing was issued."""


@dataclass(frozen=True)
class ConfirmedSession:
    """The last agent session known to belong to a conversation, as its file keeps it.

    The four belong together: the session id means something only to the agent command it came from,
    in the working folder it ran in, so none of them is replaced without the others.
    """

    command: list[str]
    agent: str | None
    session_id: str | None
    agent_folder: str | None


@dataclass(eq=False)
class AssistantThread:
    """One assistant thread and what only it uses.

    See docs/design/project-opening-queue.md, "Assistant authority and remote outcomes". `opening`
    and `instance` are fixed when the thread starts. Its ACP connection, session, prompt queue,
    pending approvals and session task belong to it alone. Every control (prompt, cancel, option,
    approval answer) takes the thread at ingress and acts only on it, and every ACP callback carries
    it. Under the service lock, `stopping` immediately blocks controls, callbacks and permissions.
    Retirement follows drain or a project switch and precedes ACP shutdown. Only the cleanup owner
    can report a failure for a stopping thread while it is still current.
    """

    opening: str | None
    instance: int
    loop: asyncio.AbstractEventLoop | None = None
    stopping: bool = False
    retired: bool = False
    task: asyncio.Task[None] | None = None
    conn: Any = None
    session_id: str | None = None
    """The session of the live connection; None once the agent ended (`confirmed` stays)."""
    confirmed: ConfirmedSession | None = None
    """What the conversation's file says about its session. A continued conversation begins with what its
    file had; the session this agent runs replaces it once the agent confirmed it."""
    load_unsettled: bool = False
    """The agent was asked to load `resume_session` and runs no session yet: if its start fails now, that
    is a failed load (`_note_failed_load`). A missing login says nothing about the session and
    clears this."""
    agent_folder: str | None = None
    """32-hex key of the core-managed `agent-folders/<key>` directory this session actually runs in."""
    token: str | None = None
    """The agent token this thread's agent was given (never logged)."""
    prompts: asyncio.Queue[Prompt | None] | None = None
    pending: dict[str, asyncio.Future[bool | None]] = field(default_factory=dict)
    """The approvals nobody answered yet, by card. An answer takes its card out at once: one answer each."""
    cards: dict[str, ToolCard] = field(default_factory=dict)
    """What allowing the app's own cards among `pending` does."""
    record: ThreadRecord | None = None
    """Its history record as it was when it retired, until its shutdown has saved it."""
    ended: ThreadRecord | None = None
    """The conversation as it was when its agent ended, kept while it is the one on screen, saved or not:
    the user goes on from what is shown (`to_continue`). Its `project` is empty with none open."""
    copy_id: str | None = None
    """The separate conversation a late save wrote `ended` to, when it had to leave the file alone."""
    resume_session: str | None = None
    """A past thread's agent session to load instead of starting a new one."""
    resuming: bool = False
    loading: bool = False
    """True while the agent replays a loaded session: its updates are already in the transcript."""
    closing: bool = False
    """Its ACP shutdown was claimed (`shutdown`): it runs once whoever asks."""
    start_timer: _StartTimer | None = None
    """How far its agent's start came."""
    start_save: asyncio.Task[None] | None = None
    """The save beside the start of a continued conversation; kept here so that it is not collected."""
    queued: float = 0.0
    """When the message the agent works on, or will next, was queued (`time.monotonic`)."""
    turn: _TurnTimer | None = None
    """The turn that runs now."""
    messages: int = 0
    """How many messages of the user's it accepted: a save clears the unsaved mark only when it wrote
    all of them (`_write_record`)."""


_Described = tuple[str, WorkflowApprovalView | None, pl.PluginIdentity | None]
"""What an approval is given for: the card's words, a workflow edit's summary, and the plugin of a job."""
_STALE = object()
"""`request_grant`'s issuance found a mode chosen since the automatic decision: decide again."""
_OUTDATED = object()
"""What `issue_now` answers when the user allowed words that are no longer true."""


def _parse_resume_entries(record: ThreadRecord) -> list[AssistantEntry]:
    """Validate transcript entries from a saved thread record, cancelling any pending approvals."""
    entries: list[AssistantEntry] = []
    for raw in record.entries:
        with contextlib.suppress(ValueError):
            entries.append(AssistantEntry.model_validate(raw))
    return [e.model_copy(update={"status": "cancelled"}) if e.status == "pending" else e for e in entries]


def _same_project(left: Path, right: Path) -> bool:
    """Return whether two project paths refer to the same folder (case-insensitive on Windows)."""
    if left == right:
        return True
    try:
        return project_key(left) == project_key(right)
    except OSError:
        return False


def _has_missing_entries(
    old_entries: list[dict[str, object]], newer_entries: list[dict[str, object]]
) -> bool:
    """Return whether `old_entries` has any entry or message content that `newer_entries` lacks."""
    by_id: dict[str, dict[str, object]] = {}
    for item in newer_entries:
        eid = item.get("id")
        if isinstance(eid, str):
            by_id[eid] = item
    for entry in old_entries:
        eid = entry.get("id")
        if not isinstance(eid, str):
            if entry not in newer_entries:
                return True
            continue
        other = by_id.get(eid)
        if other is None:
            return True
        if entry.get("kind") != other.get("kind"):
            return True
        for text_field in ("text", "detail"):
            old_val = entry.get(text_field) or ""
            new_val = other.get(text_field) or ""
            if old_val and (
                not isinstance(old_val, str)
                or not isinstance(new_val, str)
                or not new_val.startswith(old_val)
            ):
                return True
        for exact_field in ("title", "attachments", "mentions"):
            old_val = entry.get(exact_field)
            if old_val and old_val != other.get(exact_field):
                return True
    return False


def _settle_future(future: asyncio.Future[bool | None], value: bool | None) -> None:
    if not future.done():
        future.set_result(value)


def _running_loop() -> asyncio.AbstractEventLoop | None:
    """The event loop running in this thread, if any."""
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _on_loop(loop: asyncio.AbstractEventLoop | None, call: Callable[..., object], *args: Any) -> None:
    """Run `call(*args)` on the thread's event loop: at once when already on it, else scheduled."""
    try:
        running: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if loop is None or running is loop:
        call(*args)
        return
    with contextlib.suppress(RuntimeError):  # the loop closed: nothing waits any more
        loop.call_soon_threadsafe(call, *args)


@dataclass(frozen=True)
class StartPlan:
    """A start checked before anything changed (`AssistantService.prepare_start`)."""

    exe: str
    args: list[str]
    command: list[str]
    cwd: Path
    mode: PermissionMode
    project: Path | None
    resume: ThreadRecord | None
    entries: list[AssistantEntry]
    allow_session_modes: bool
    opening: str | None
    from_ended: bool = False
    """`resume` came from the screen, not from a file: it counts only while it is still there."""


Commit = Callable[[Callable[[], Any]], Awaitable[Any]]
"""Runs a commit step in the owning opening's operation slot (`CoreState.run`); see `AssistantService`."""


# ------------------------------------------------------------------ the service


class AssistantService:
    """The assistant session of the open opening.

    Controls follow docs/design/project-opening-queue.md: a route takes the thread it acts on at
    ingress, and the commit step of each control (start, prompt, stop, approval issuance) runs through
    the `commit` callable the route passes, which runs it in the opening's operation slot. Called
    without one (tests, shutdown), the step runs inline.
    """

    def __init__(
        self, publish: Callable[[dict[str, Any]], None], mcp_command: list[str] | None = None
    ) -> None:
        self._publish_event = publish
        self.mcp_command = mcp_command or [sys.executable, "-m", "komadirector", "mcp"]
        """How the agent starts the app's MCP server (the agent launches it; stdio)."""
        self.base_url: str | None = None
        """The core's own address, for the MCP server; set by `serve` once the port is known."""
        self._lock = threading.RLock()
        """Guards authority (token, grants, mode) and the view (status, transcript). Lock order: the
        core's dispatcher lock, then this one, never the reverse."""
        self._changing: dict[str, set[int]] = {}
        """Per agent token: the grant steps inside a change block (`GrantUse.enter`), by object id."""
        self._cleanups: dict[tuple[str, int], StopCleanup] = {}
        """The cleanup owner of each stopped thread, by (opening, instance) (`StopCleanup`)."""
        self._token: str | None = None
        self._grants: dict[str, Grant] = {}
        self._opening: str | None = None
        """The open project's opening (`OpenProject.opening`), set by the core under its lock on every
        switch; Save as keeps it. Tokens, grants and approvals belong to it."""
        self._request = ""
        """The user's message the agent is answering (recorded with each change it makes)."""
        self.plan_saved: Callable[[], bool] = lambda: False
        """Whether the user's saved permission mode is Plan, which outlives a project switch and a
        restart; set by the API. It may take the core's lock: never call it under `_lock`."""
        self._state: AssistantState = "stopped"
        self._message = ""
        self._command: list[str] = []
        self._agent: AgentInfo | None = None
        self._mode: PermissionMode = "manual"
        self._session_choice: PermissionMode | None = None
        """The mode the user last chose in this project session; cleared on every project
        switch. A start never runs more permissively than this choice (`start_mode`), nor, while there
        is none, than a saved Plan (`plan_saved`)."""
        self._requested_mode: PermissionMode | None = None
        """The mode the last start asked for when it started in another one."""
        self._mode_revision = 0
        """Bumped by every mode choice taken and every project switch: `mode_revision`."""
        self._revision = 0
        """Bumped by every status change published (`AssistantStatus.revision`)."""
        self._thread_instance = 0
        """Bumped by every start and stop: a resumed thread with the same id is another instance."""
        self._thread = AssistantThread(None, 0, retired=True)
        """The thread the view shows and controls act on; replaced at every start and project switch."""
        self._retiring: list[AssistantThread] = []
        """Retired threads whose ACP shutdown has not ended yet (`stop_for_project_switch`, `stop`)."""
        self._core_instance = secrets.token_hex(8)
        """Names this core process (`AssistantStatus.core_instance`): revisions restart with it."""
        self._agent_options: list[AgentOption] = []
        self._image_prompts = False
        self.history: ThreadStore | None = None
        """Where past threads are kept (app data); set by the API."""
        self._saving = ConversationLocks()
        """One for each conversation, by its id. Held from taking a thread's record until it is written, so
        an older record never replaces a newer one, while installing a resumed thread so no late save races
        it, and while deleting a conversation so that none brings it back. Taken before `_lock`, never
        while holding it, and never wait for one while holding another."""
        self._unsaved: dict[int, Path] = {}
        """The project folder of each thread instance that has a message of the user's no save has
        kept yet (`holds_unsaved`). Keyed by thread instance so a resumed thread never
        clears an earlier retired thread's unsaved mark."""
        self._unsaved_records: dict[int, ThreadRecord] = {}
        """Retired threads' records whose saves all failed, keyed by thread instance. Retried
        when their project is opened and when the app quits; dropped when the project is discarded."""
        self._failed_loads: dict[str, str] = {}
        """By conversation, the session its last Continue asked for and failed to start with. In
        memory only; gone once an agent confirmed a session for the conversation."""
        self._project: Path | None = None
        """The project the thread belongs to (None: no project was open, so it is not kept)."""
        self._thread_id: str | None = None
        self._thread_created = 0.0
        self._usage: ContextUsage | None = None
        self._entries: list[AssistantEntry] = []
        self._counter = 0
        self._open_stream: str | None = None  # entry id that agent/thought chunks append to
        self._always: set[str] = set()
        """Approval ids the user answered with "Always allow" (read once by `_ask`)."""
        self._always_tools: set[str] = set()
        """App tools the user allowed for the rest of this session: later calls are approved at once, each
        still bound to its own arguments by its grant."""
        self._plan_id: str | None = None
        """The current turn's plan entry: the agent's plan updates replace it (ACP sends the whole plan)."""
        self.job_view: Callable[[str], Mapping[str, Any] | None] = lambda job_id: None
        """A job as `GET /jobs/{id}` shows it (None when unknown); set by the API. Grants read the jobs
        they started through it (`grants.Done`)."""
        self.plugin_local: Callable[[str], pl.PluginFacts | None] = lambda plugin_id: None
        """The facts for which a plugin's jobs stay on this computer (`permissions.local_facts`), None when
        they may reach outside or use a key; set by the API. Unknown plugins count as outside, so no mode
        lets their jobs run unasked."""
        self.plugin_identity: Callable[[str], pl.PluginIdentity | None] = lambda plugin_id: None
        """Which plugin an id stands for now (`plugins.plugin_identity`), None for an unknown one; set by
        the API. A card is good only for the plugin that was there when it was shown."""
        self.workflow_auto_safe: Callable[[str, Mapping[str, Any]], bool] = lambda tool, args: False
        """Whether a staged workflow edit uses only built-in nodes, adds no unknown-licence model and does
        not change the pack of a remote plugin (a job in the queue would run the edited one);
        set by the API from the staged proposal and the registry, never trusted from the agent."""
        self.workflow_approval_info: Callable[[str, Mapping[str, Any]], WorkflowApprovalView | None] = (
            lambda tool, args: None
        )
        """Core-computed diff, safety and licence summary for a workflow-edit approval card;
        set by the API from the staged proposal, never trusted from the agent."""
        self.approval_world: Callable[[], World] = World
        """What the core knows now: the live project inside a slot, else the last committed one; set by the
        API. Without it no change tool finds its target, so none is approved."""
        self.project_changed_on_disk: Callable[[], str | None] = lambda: None
        """The open project's `project.json` hash when the file on disk is not what the core last read
        or wrote (`OpenProject.changed_on_disk`); set by the API, checked after each turn."""
        self._disk_change: str | None = None
        """The last such change reported in the transcript, so one change is reported once."""
        self._stderr: deque[str] = deque(maxlen=20)

    # -------------------------------------------------------------- views and events

    def _owns(self, thread: AssistantThread | None) -> bool:
        """Whether `thread` may still change the view and authority: it is the current, live thread.

        Call under `self._lock`. None stands for a caller acting on the current thread itself.
        """
        return thread is None or (thread is self._thread and not thread.retired and not thread.stopping)

    def _publish(self, event: dict[str, Any], opening: str | None = None) -> None:
        """Sends an assistant event tagged with the opening it belongs to (`none`: no project), so a
        client drops one from an opening it no longer shows. Default: the open one."""
        self._publish_event({**event, "opening": opening or self._opening or "none"})

    def _publish_entry(self, entry: AssistantEntry) -> None:
        """Sends a transcript entry, tagged with the opening its thread was started in."""
        self._publish(
            {"type": "assistant.entry", "entry": entry.model_dump(mode="json", by_alias=True)},
            self._thread.opening or "none",
        )

    @property
    def opening(self) -> str | None:
        """The project opening the assistant's token, grants and approvals belong to."""
        with self._lock:
            return self._opening

    def status(self, entries: bool = True) -> AssistantStatus:
        """The agent's status (and transcript, with `entries`), read in one step under the lock."""
        with self._lock:
            return AssistantStatus(
                state=self._state,
                message=self._message,
                command=self._command,
                agent=self._agent,
                mode=self._mode,
                auto_approve=self._mode == "auto",
                requested_mode=self._requested_mode,
                mode_revision=self._mode_revision,
                revision=self._revision,
                thread_instance=self._thread_instance,
                core_instance=self._core_instance,
                agent_options=list(self._agent_options),
                image_prompts=self._image_prompts,
                thread_id=self._thread_id,
                usage=self._usage,
                entries=list(self._entries) if entries else [],
            )

    def _set_state(
        self, state: AssistantState, message: str = "", *, thread: AssistantThread | None = None
    ) -> None:
        """Change the status and publish it; a `thread` that is no longer current changes nothing."""
        with self._lock:
            if not self._owns(thread):
                return
            self._state, self._message = state, message
            self._revision += 1
            view = self.status(entries=False).model_dump(mode="json", by_alias=True, exclude={"entries"})
            self._publish({"type": "assistant.changed", "assistant": view})

    def publish_status(self) -> None:
        """Publish the current status, tagged with the open opening (after a project switch)."""
        with self._lock:
            view = self.status(entries=False).model_dump(mode="json", by_alias=True, exclude={"entries"})
            opening = self._opening
        self._publish({"type": "assistant.changed", "assistant": view}, opening or "none")

    def _put(self, entry: AssistantEntry, thread: AssistantThread | None = None) -> AssistantEntry:
        with self._lock:
            if not self._owns(thread):
                return entry  # a retired thread's late output: never shown as the current thread's
            for i, e in enumerate(self._entries):
                if e.id == entry.id:
                    self._entries[i] = entry
                    break
            else:
                self._entries.append(entry)
                del self._entries[:-MAX_ENTRIES]
            self._publish_entry(entry)
            return entry

    def _new(self, kind: EntryKind, thread: AssistantThread | None = None, **fields: Any) -> AssistantEntry:
        with self._lock:
            if not self._owns(thread):
                return AssistantEntry(id="", kind=kind, **fields)
            self._counter += 1
            if kind not in ("agent", "thought"):
                self._open_stream = None
            if kind == "approval":
                # The card names its thread, so its answer is refused on any other.
                fields.setdefault("thread_instance", (thread or self._thread).instance)
            return self._put(AssistantEntry(id=f"e{self._counter}", kind=kind, **fields))

    def _get(self, entry_id: str) -> AssistantEntry | None:
        return next((e for e in self._entries if e.id == entry_id), None)

    # -------------------------------------------------------------- access for the agent's token

    def authorize(
        self,
        token: str | None,
        method: str,
        route: str,
        grant: str | None,
        params: Mapping[str, str] | None = None,
        body: Any = None,
    ) -> Authorization:
        """`authorize_request` for a caller that settles at once: a step it allows is spent."""
        result = self.authorize_request(token, method, route, grant, params, body)
        if result.use is not None:
            result.use.spend()
        return result.kind

    def authorize_request(
        self,
        token: str | None,
        method: str,
        route: str,
        grant: str | None,
        params: Mapping[str, str] | None = None,
        body: Any = None,
    ) -> AuthResult:
        """Called by the auth dependency for requests that do not carry the main token.

        A change is allowed only as one unused step of the approved tool call, with the approved
        arguments (`params`: the route's path parameters, `body`: the parsed JSON body), in the opening
        the grant was issued in. The answer, the agent's opening and the reserved step are decided
        together under the service lock and returned together; the step is reserved, not spent
        (`GrantUse`). With no project open there is nothing to change: `NO_PROJECT` (403).
        """
        with self._lock:
            current = self._token
            if token is None or current is None or not hmac.compare_digest(token.encode(), current.encode()):
                return AuthResult(Authorization.DENIED)
            kind = ASSISTANT_ROUTES.get((method, route))
            if kind is None:
                return AuthResult(Authorization.DENIED)
            opening = self._opening
            if kind is not RouteKind.CHANGE:
                return AuthResult(Authorization.OK, opening)
            if opening is None:
                log.info("assistant change refused: no project is open")
                return AuthResult(Authorization.NO_PROJECT)
            now = time.monotonic()
            self._grants = {g: v for g, v in self._grants.items() if v.expires > now}
            approved = self._grants.get(grant) if grant else None
            if approved is None:
                return AuthResult(Authorization.NEEDS_GRANT, opening)
            # A grant issued with no project open is bound to none: the commit check then refuses it
            # once a project opened (its scope names `none`).
            if approved.opening != opening:
                log.info("assistant change refused: the grant is not for the open project opening")
                return AuthResult(Authorization.NOT_APPROVED, opening)
            runs = tuple(approved.effects.runs)
        # The grant's jobs are read without this lock: `job_view` takes the core's project lock, which a
        # mode write holds while it takes this one (`set_mode`), so holding both here could deadlock
        # One lock order: the core's lock, then this one, never the reverse.
        jobs = tuple(j for j in map(self.job_view, runs) if j is not None)
        with self._lock:
            # Checked again: the token, grant and opening may have changed meanwhile.
            if self._token != current or (self._grants.get(grant) if grant else None) is not approved:
                return AuthResult(Authorization.NOT_APPROVED, self._opening)
            if self._opening != opening or approved.opening != opening:
                return AuthResult(Authorization.NOT_APPROVED, self._opening)
            if approved.expires <= time.monotonic():
                return AuthResult(Authorization.NOT_APPROVED, opening)
            steps = steps_of(approved.tool) or ()
            changes = sum(1 for i in approved.used if steps[i] is not RECORD)
            left = sum(1 for step in steps if step is not RECORD) - changes
            done = Done(changes=changes, left=left, jobs=jobs)
            for i, step in enumerate(steps):
                if i in approved.used or i in approved.reserved:
                    continue
                if step.allows(method, route, approved.args, params or {}, body, done):
                    approved.reserved.add(i)
                    assert grant is not None
                    return AuthResult(Authorization.OK, opening, GrantUse(self, grant, approved, i, current))
            return AuthResult(Authorization.NOT_APPROVED, opening)

    def _grant_live(self, use: GrantUse, token: str) -> bool:
        """`GrantUse.live`, under the service lock: same token, not revoked or expired, same opening."""
        with self._lock:
            current = self._token
            live = (
                current is not None
                and hmac.compare_digest(token.encode(), current.encode())
                and self._grants.get(use.grant_id) is use.grant
                and use.grant.expires > time.monotonic()
                and use.grant.opening == self._opening
            )
        if not live:
            log.warning(
                "assistant grant step %d of %s refused at its commit: the grant is gone",
                use.step,
                use.grant.tool,
            )
        return live

    def _enter_change(self, use: GrantUse, token: str) -> bool:
        """`GrantUse.enter`: the live check and the registration in one look under the service lock."""
        with self._lock:
            live = self._grant_live(use, token)
            if live and not use.changing:
                use.changing = True
                self._changing.setdefault(token, set()).add(id(use))
        return live

    def _leave_change(self, use: GrantUse, token: str) -> None:
        """`GrantUse.leave`: the step's change block ended; the last one of a token wakes its cleanup."""
        with self._lock:
            if not use.changing:
                return
            use.changing = False
            active = self._changing.get(token)
            if active is None:
                return
            active.discard(id(use))
            if active:
                return
            del self._changing[token]
            waiting = [c for c in self._cleanups.values() if c.thread.token == token and not c.done]
        for cleanup in waiting:
            log.info("assistant thread %d: its last change in flight ended", cleanup.thread.instance)
            cleanup.loop.call_soon_threadsafe(cleanup.drained.set)

    def _settle(self, use: GrantUse, *, spend: bool) -> None:
        """Spend or give back a reserved step (`GrantUse`); a step is settled once."""
        with self._lock:
            if use.state != "reserved":
                return
            use.grant.reserved.discard(use.step)
            if spend:
                use.grant.used.add(use.step)
                use.state = "spent"
                used_up = len(use.grant.used) == len(steps_of(use.grant.tool) or ())
                if used_up and self._grants.get(use.grant_id) is use.grant:
                    del self._grants[use.grant_id]  # nothing is left to allow, the record included
            else:
                use.state = "released"
        log.info(
            "assistant grant step %d of %s %s",
            use.step,
            use.grant.tool,
            "spent" if spend else "given back: nothing was committed",
        )

    def _withdraw(self, use: GrantUse) -> None:
        """Drop the grant of `use` (`GrantUse.withdraw`); its reserved step is settled, never given back."""
        with self._lock:
            if self._grants.get(use.grant_id) is use.grant:
                del self._grants[use.grant_id]
        self._settle(use, spend=True)
        log.info("assistant grant of %s ended: its change was refused for good", use.grant.tool)

    def _outdated(self, use: GrantUse, world: World) -> bool:
        """`GrantUse.outdated`, in the opening's slot. The record comes after the change, so it is never.

        A workflow pack is not read here: the plugin's store compares it with the baseline as it writes.
        """
        grant = use.grant
        covers = RULES[grant.tool].covers
        if (steps_of(grant.tool) or ())[use.step] is RECORD or not isinstance(covers, Replaces):
            return False
        if grant.stale or grant.baseline is UNREAD:
            return True
        if covers.where == "workflow":
            return False
        return world.project is None or bool(covers.read(grant.args, world) != grant.baseline)

    def _made_by(self, use: GrantUse | None) -> bool:
        """Under the lock: whether a change block of `use` is this conversation's approved change."""
        return use is not None and use.changing and use._token == self._token

    def _replacing(self, where: Literal["project", "workflow"]) -> list[tuple[Grant, Replaces]]:
        """Under the lock: the approvals whose change of a `where` is still to come.

        Not the expired ones, those already stale, nor those with only the change record left.
        """
        now = time.monotonic()
        return [
            (grant, covers)
            for grant in self._grants.values()
            if isinstance(covers := RULES[grant.tool].covers, Replaces)
            and covers.where == where
            and not grant.stale
            and grant.expires > now
            and any(i not in grant.used for i, s in enumerate(steps_of(grant.tool) or ()) if s is not RECORD)
        ]

    def project_saved(self, world: World, use: GrantUse | None) -> None:
        """In the slot, after every save: looks at what the outstanding approvals would replace.

        `use` is the grant step the save was made with. Changed by an approved change of the same
        conversation: that is the new baseline. By anyone else (the user, a job, unknown): the approval is
        stale for good, also when the old content comes back before it is used.
        """
        with self._lock:
            ours = self._made_by(use)
            for grant, covers in self._replacing("project"):
                if grant.baseline is UNREAD or grant.opening != self._opening:
                    continue
                now = covers.read(grant.args, world)
                if now == grant.baseline:
                    continue
                if ours:
                    grant.baseline = now
                else:
                    grant.stale = True
                    log.info("assistant approval of %s is outdated: its target was changed", grant.tool)

    def pack_written(self, world: World, plugin_id: str, use: GrantUse | None) -> None:
        """`project_saved` for a workflow pack that was written, or may have been (`use` None then)."""
        with self._lock:
            ours = self._made_by(use)
            held = [
                (grant, covers)
                for grant, covers in self._replacing("workflow")
                if grant.args["plugin_id"] == plugin_id
            ]
            if not ours:
                for grant, _ in held:
                    grant.stale = True
        if not ours:
            if held:
                log.info(
                    "%d assistant approval(s) of a workflow pack are outdated: it was changed", len(held)
                )
            return
        for grant, covers in held:
            if use is not None and grant is use.grant:
                continue  # its change is made
            unread = ""
            baseline: Any = UNREAD
            try:  # not under the lock: a remote plugin is asked
                baseline = covers.read(grant.args, world)
            except (pl.WorkflowEditError, pl.PluginUnavailableError) as e:
                unread = type(e).__name__
            with self._lock:
                if grant.stale:
                    continue  # somebody else changed the pack during the read: for good
                if unread:
                    grant.stale = True
                else:
                    grant.baseline = baseline
            if unread:
                log.info("assistant approval of %s is outdated: %s", grant.tool, unread)

    async def request_grant(
        self,
        tool: str,
        args: dict[str, Any],
        *,
        authorized: tuple[str | None, str | None] | None = None,
        issue: Commit | None = None,
    ) -> tuple[str | None, str | None]:
        """Decides, by the permission mode (`permissions.py`), whether an app tool may change the project.

        Asks the user when the mode does not settle it. Returns (grant, reason): no grant with reason
        "plan" when the mode refuses changes, "no_project" when no project is open (there is nothing to
        change), "outdated" when the card's words were no longer true as the user allowed it.

        `authorized` is the (token, opening) the approve request was authorized with; the route passes
        it, a direct caller gets the current ones, read once. The thread is taken here too. The grant
        is issued in one step through `issue` (the route runs it in the opening's slot, so it orders
        with Save as and with Stop) and only while that thread is still the current, live one and that
        token and opening are still the service's.

        Arguments that are not exactly the tool's, or name something that is not there, are refused before
        anyone is asked (`approval_rules.py`). The user sees all of `args` (never cut short)
        beside the core's words for the change, and the grant is good for exactly that tool call
        (`grants.py`), whichever way it was allowed. What the call replaces is read as the grant is issued,
        together with the words: a grant is never issued for words the user did not see, nor for a job on
        a plugin that was replaced or edited since they were shown. The user's own
        answer issues it (`ToolCard`, `decide`); `issue` is for what a mode or an Always allow settles.
        """
        if steps_of(tool) is None:
            raise AssistantError(f"{tool!r} is not a tool of this app that changes the project")
        try:
            args = checked_args(tool, args)
        except ValueError as e:
            log.warning("assistant approval of %s refused: its arguments are not the tool's", tool)
            raise AssistantError(f"no approval for {tool}: {e}") from None
        summary = json.dumps(args, ensure_ascii=False)
        if len(summary) > MAX_ARGS_CHARS:
            raise AssistantError(f"the arguments of {tool} are longer than {MAX_ARGS_CHARS} characters")
        with self._lock:
            thread = self._thread
            running = self._state in ("ready", "busy")
            token, opening = authorized if authorized is not None else (self._token, self._opening)
            current = token is not None and self._token == token and self._opening == opening
        if not running:
            return None, None
        if not current:
            log.info("assistant grant for %s not asked: the request is not the running session's", tool)
            return None, None
        if opening is None:
            log.info("assistant grant for %s refused: no project is open", tool)
            return None, "no_project"
        detail = _approval_detail(args)
        plugin = job_plugin(tool, args)
        workflow_approval: WorkflowApprovalView | None = None
        local: pl.PluginFacts | None = None
        covers = RULES[tool].covers

        def describe() -> _Described:
            """What the card says of the change, from what the core knows now, and the plugin of a job."""
            shown = self.workflow_approval_info(tool, args) if tool in WORKFLOW_TOOLS else None
            target = self.plugin_identity(plugin) if plugin is not None else None
            return RULES[tool].words(args, self.approval_world()), shown, target

        while True:
            try:
                # A workflow pack may be read from a remote plugin: not on the event loop.
                described = await asyncio.to_thread(describe) if tool in WORKFLOW_TOOLS else describe()
            except ValueError as e:
                log.warning("assistant approval of %s refused: its target is not there", tool)
                raise AssistantError(f"no approval for {tool}: {e}") from None
            writes, workflow_approval, target = described
            with self._lock:
                mode = self._mode
                revision = self._mode_revision
                always_allowed = tool in self._always_tools
            if tool in WORKFLOW_TOOLS:
                auto_safe = self.workflow_auto_safe(tool, args)
                external = not auto_safe
                decision = mode_decision(
                    mode,
                    tool,
                    external=external,
                    always=always_allowed,
                    workflow_auto_safe=auto_safe,
                )
            else:
                local = self.plugin_local(plugin) if plugin is not None else None
                external = plugin is not None and local is None
                decision = mode_decision(mode, tool, external, always_allowed)
            if decision == "refuse":
                self._new(
                    "approval",
                    thread,
                    title=tool,
                    detail=detail,
                    status="refused",
                    source="app",
                    workflow_approval=workflow_approval,
                    writes=writes,
                )
                return None, "plan"
            automatic = decision == "allow"

            def issue_now(
                always: bool = False,
                mode: PermissionMode = mode,
                revision: int = revision,
                automatic: bool = automatic,
                always_allowed: bool = always_allowed,
                described: _Described = described,
                local: pl.PluginFacts | None = local,
                target: pl.PluginIdentity | None = target,
            ) -> object:
                # Read before the lock (a remote plugin may be asked): nothing else changes the project
                # while this holds the opening's slot.
                baseline = None
                try:
                    same = describe() == described
                    if same and isinstance(covers, Replaces):
                        baseline = covers.read(args, self.approval_world())
                except (ValueError, pl.WorkflowEditError, pl.PluginUnavailableError):
                    same = False
                with self._lock:
                    # The thread, token and opening the request was authorized with, never newer ones:
                    # nothing is issued once the thread was stopped or its opening retired. Save as
                    # keeps the opening; the slot orders this after its copy.
                    if not self._owns(thread) or self._token != token or self._opening != opening:
                        log.info("assistant grant for %s not issued: the thread or the opening changed", tool)
                        return None
                    # A mode allowed it without asking: if the user chose a mode since, decide
                    # again with that mode, so a grant is never issued under a mode no longer in force.
                    if automatic and self._mode_revision != revision:
                        return _STALE
                    if not same:
                        return _STALE if automatic else _OUTDATED
                    if always:
                        self._always_tools.add(tool)
                    grant_id = secrets.token_urlsafe(16)
                    self._grants[grant_id] = Grant(
                        time.monotonic() + GRANT_TTL,
                        tool,
                        summary,
                        self._request,
                        dict(args),
                        opening=opening,
                        # Allowed by the mode alone: not when the user's Always allow covers it.
                        auto_mode=mode if automatic and not always_allowed else None,
                        baseline=baseline,
                        # A job is external only when the card the user allowed said so.
                        external_consent=plugin is not None and local is None,
                        local_only=local,
                        plugin=target,
                        on_card=not automatic,
                    )
                    return grant_id

            if automatic:
                outcome = await issue(issue_now) if issue is not None else issue_now()
            else:
                card = ToolCard(issue_now)
                allowed, _ = await self._ask(
                    thread,
                    "app",
                    tool,
                    detail,
                    external,
                    workflow_approval=workflow_approval,
                    writes=writes,
                    card=card,
                )
                outcome = card.outcome if allowed or card.outcome is _OUTDATED else None
            if outcome is _STALE:
                log.info(
                    "assistant mode or target of %s changed while %s allowed it: deciding again", tool, mode
                )
                continue
            if outcome is _OUTDATED:
                log.info("assistant approval of %s ended as outdated: what its card said has changed", tool)
                return None, "outdated"
            if not isinstance(outcome, str):
                return None, None
            grant = outcome
            break
        log.info("assistant grant for %s issued (%s)", tool, "by the mode" if automatic else "by the user")
        if automatic:
            self._new(
                "approval",
                thread,
                title=tool,
                detail=detail,
                status="auto",
                source="app",
                workflow_approval=workflow_approval,
                writes=writes,
            )
        return grant, None

    def note(self, grant: str, change: Callable[[Effects], None]) -> None:
        """Called by a change route the grant was allowed on: notes what the route did (`Effects`)."""
        with self._lock:
            info = self._grants.get(grant)
            if info is not None:
                change(info.effects)

    def grant_info(self, grant: str | None) -> Grant | None:
        """The approval behind a (still valid) grant: which tool, and the request it answered."""
        with self._lock:
            info = self._grants.get(grant) if grant else None
        return info if info is not None and info.expires > time.monotonic() else None

    def agent_label(self) -> str | None:
        """The running agent's name and version, for change records."""
        return f"{self._agent.name} {self._agent.version}" if self._agent else None

    def ui_command(self, command: str, args: dict[str, Any], opening: str | None = None) -> None:
        """Asks the UI to follow the agent (`ui.command`).

        The event is tagged with the opening the request was checked against (default: the open one).
        """
        self._publish({"type": "ui.command", "command": command, "args": args}, opening)

    # -------------------------------------------------------------- user actions

    async def start(
        self,
        command: list[str],
        cwd: Path,
        mode: PermissionMode = "manual",
        project: Path | None = None,
        resume: ThreadRecord | None = None,
        *,
        allow_session_modes: bool = True,
        opening: str | None = None,
        from_ended: bool = False,
        commit: Commit | None = None,
    ) -> AssistantStatus:
        """Starts the agent on a new thread, or on a past one (`resume`).

        A past thread's transcript comes back, and the agent's session is loaded when the agent can
        load sessions and is the same agent.

        The agent starts in the most restrictive of `mode` and this project session's choice
        (`start_mode`; when none was made, plan if that is the saved mode, else manual), and
        in `auto` or `accept_edits` only with `allow_session_modes` (the request named the open project
        session). When it starts in another mode, `requested_mode` says what was asked for.

        Everything is checked first (`prepare_start`) and nothing changes until the start commits in
        one step (`commit_start`, run through `commit` in the opening's slot): `opening` (the opening
        the request was checked against, `none` for no project) must still be the core's, or
        `ProjectChangedError` refuses the start, and the thread, its token and its view are installed
        together. The session task starts after, unless the thread was stopped
        meanwhile.
        """
        plan = self.prepare_start(
            command,
            cwd,
            mode,
            project,
            resume,
            allow_session_modes=allow_session_modes,
            opening=opening,
            from_ended=from_ended,
        )
        loop = asyncio.get_running_loop()
        thread = (
            await commit(lambda: self.commit_start(plan, loop)) if commit else self.commit_start(plan, loop)
        )
        self._launch(thread, plan)
        return self.status()

    def prepare_start(
        self,
        command: list[str],
        cwd: Path,
        mode: PermissionMode = "manual",
        project: Path | None = None,
        resume: ThreadRecord | None = None,
        *,
        allow_session_modes: bool = True,
        opening: str | None = None,
        from_ended: bool = False,
    ) -> StartPlan:
        """Check a start without changing anything; raises `AssistantError` or `ProjectChangedError`."""
        with self._lock:
            if opening is not None and (self._opening or "none") != opening:
                log.warning("assistant start refused: the project opening changed")
                raise ProjectChangedError("the open project changed since the agent was started")
            if self._state in ("starting", "ready", "busy"):
                raise AssistantError("an agent is already running; stop it first")
        if not command or not command[0].strip():
            raise AssistantError("give the agent's command")
        if self.base_url is None:
            raise AssistantError(
                "the core's address is unknown, so the agent could not reach the app's tools"
            )
        exe = shutil.which(command[0])
        if exe is None:
            raise AssistantError(f"agent command not found: {command[0]!r}")
        if not cwd.is_absolute() or not cwd.is_dir():
            raise AssistantError(f"working folder must be an existing absolute path: {cwd}")
        entries = _parse_resume_entries(resume) if resume is not None else []
        return StartPlan(
            exe,
            command[1:],
            list(command),
            cwd,
            mode,
            project,
            resume,
            entries,
            allow_session_modes,
            opening,
            from_ended,
        )

    def to_continue(
        self, project: Path | None, thread_id: str, opening: str
    ) -> tuple[ThreadRecord | None, bool]:
        """The conversation `thread_id` as a start in `opening` continues it.

        That is its file, or, for the conversation on screen, what was there when its agent ended: the
        file can be older, or missing, while the disk refuses to save, and there is none without a
        project. A file that is newer still goes first: another app can have continued the conversation.
        Nothing of another opening is ever returned: its view went with it. Also returns whether it came
        from the screen (`StartPlan.from_ended`).
        """
        saved = self.history.get(project, thread_id) if self.history is not None and project else None
        with self._lock:
            ended = self._thread.ended if (self._opening or "none") == opening else None
        if ended is None or ended.id != thread_id or (saved is not None and saved.updated > ended.updated):
            return saved, False
        return ended, True

    def commit_start(self, plan: StartPlan, loop: asyncio.AbstractEventLoop) -> AssistantThread:
        """Install the planned thread, its token and its view in one step (no awaits, under the lock).

        Raises `ProjectChangedError` when the opening changed since the start was checked and
        `AssistantError` when an agent started meanwhile; then nothing changed.

        A saved Plan counts as the choice while none was made in this project session: only a
        choice (`set_mode`) replaces it, never the mode the request names, which may come from a client
        that has not read the settings yet. It is read before the lock is taken: a choice made in
        between is this session's choice then, and goes first.

        A conversation whose file is there but cannot be read goes on under another id, so that its saves
        never replace that file: the id of the copy a late save made of it, else a new one.
        """
        plan_saved = self.plan_saved()
        resume = plan.resume
        entries = plan.entries
        ended = plan.resume if plan.from_ended else None
        # Hold the conversation's save lock when continuing it so a late save of it cannot slip between
        # checking whether the conversation is live and writing its file.
        save_guard = self._save_lock("a start", resume.id) if resume is not None else contextlib.nullcontext()
        with save_guard:
            if resume is not None and plan.project is not None and self.history is not None:
                fresh, exists = self.history.read_for_save(plan.project, resume.id)
                with self._lock:
                    copy_id = (
                        self._thread.copy_id if ended is not None and self._thread.ended is ended else None
                    )
                if fresh is not None and fresh.updated > resume.updated:
                    resume, ended = fresh, None
                    entries = _parse_resume_entries(fresh)
                elif fresh is None and (exists or copy_id is not None):
                    log.warning("assistant: the conversation goes on under another id: file unreadable")
                    resume = resume.model_copy(update={"id": copy_id or new_id()})
            return self._commit_start_locked(plan, loop, resume, entries, plan_saved, ended)

    def _commit_start_locked(
        self,
        plan: StartPlan,
        loop: asyncio.AbstractEventLoop,
        resume: ThreadRecord | None,
        entries: list[AssistantEntry],
        plan_saved: bool,
        ended: ThreadRecord | None,
    ) -> AssistantThread:
        """Install the planned thread under `_lock` (called by `commit_start`).

        `ended` is the record of the conversation on screen that `resume` goes on with, if it does.
        """
        with self._lock:
            if plan.opening is not None and (self._opening or "none") != plan.opening:
                log.warning("assistant start refused: the project opening changed while preparing")
                raise ProjectChangedError("the open project changed since the agent was started")
            if self._state in ("starting", "ready", "busy"):
                raise AssistantError("an agent is already running; stop it first")
            if ended is not None and ended is not self._thread.ended:
                # The opening does not tell: "none" is the same one again after Open and Close.
                log.warning("assistant start refused: the conversation on screen changed while preparing")
                raise ProjectChangedError("the conversation on screen changed since the agent was started")
            requested = plan.mode
            choice = self._session_choice or ("plan" if plan_saved else None)
            mode = start_mode(requested, choice, plan.allow_session_modes)
            self._requested_mode = requested if mode != requested else None
            if mode != requested:
                # A mode cached by the client from an earlier project, never chosen here, a start
                # that does not name the project session, one sent before a more restrictive choice
                # or without knowing the saved Plan: the most restrictive of them applies.
                log.warning(
                    "assistant start asked for %s (choice: %s, saved plan: %s, "
                    "project session named: %s): starting %s",
                    requested,
                    self._session_choice or "none",
                    plan_saved,
                    plan.allow_session_modes,
                    mode,
                )
            self._mode = mode
            self._always_tools.clear()
            self._always.clear()
            self._token = secrets.token_urlsafe(32)
            logs.register_secret(self._token)
            self._grants.clear()
            self._thread_instance += 1
            previous = self._thread
            thread = AssistantThread(
                self._opening,
                self._thread_instance,
                loop=loop,
                agent_folder=self.history.agent_folder_key(plan.cwd) if self.history is not None else None,
                token=self._token,
                prompts=asyncio.Queue(),
            )
            self._thread = thread
            self._command = plan.command
            self._agent_options = []
            self._plan_id = None
            self._agent = None
            self._image_prompts = False
            self._usage = None
            self._disk_change = None
            self._entries.clear()
            self._open_stream = None
            self._project = plan.project
            thread.resuming = resume is not None
            if resume is None:
                self._thread_id, self._thread_created = new_id(), now()
            else:
                self._thread_id, self._thread_created = resume.id, resume.created
                if ended is not None and plan.project is not None:
                    # All of it goes on here, so what no save has kept is this thread's to save now. Left
                    # with the ended one, a retry could keep it a second time as a copy.
                    self._unsaved_records.pop(previous.instance, None)
                    if self._unsaved.pop(previous.instance, None) is not None:
                        self._unsaved[thread.instance] = plan.project
                same_agent = resume.command == plan.command
                thread.resume_session = resume.session_id if same_agent else None
                thread.confirmed = ConfirmedSession(
                    resume.command, resume.agent, resume.session_id, resume.agent_folder
                )
                self._entries = list(entries)
                numbers = [int(e.id[1:]) for e in self._entries if e.id[:1] == "e" and e.id[1:].isdigit()]
                # Never lowered: an id is shown once per core process, so an answer to an old card can
                # never name an entry of a later thread.
                self._counter = max([self._counter, *numbers])
            self._stderr.clear()
            self._set_state("starting", "starting the agent")
            for entry in self._entries:  # a past thread: "starting" cleared the dock, so send it again
                self._publish_entry(entry)
        log.info("assistant thread %d started in mode %s (opening %s)", thread.instance, mode, thread.opening)
        return thread

    def _launch(self, thread: AssistantThread, plan: StartPlan) -> None:
        """Start the thread's session task on the event loop, unless it was stopped meanwhile."""
        with self._lock:
            if not self._owns(thread):
                log.info("assistant thread %d stopped before its agent started", thread.instance)
                return
            thread.task = asyncio.create_task(self._run(thread, plan.exe, plan.args, plan.cwd))

    def prompt_target(
        self, thread_id: str | None = None, thread_instance: int | None = None
    ) -> AssistantThread:
        """The thread a message goes to, taken at ingress (under the caller's opening check).

        With `thread_id` (a plan's Run as) only while that thread (and `thread_instance`) is
        still the current one: else `ProjectChangedError`. `AssistantError` when no agent is ready.
        """
        with self._lock:
            thread = self._thread
            if thread_id is not None and (
                self._thread_id != thread_id
                or (thread_instance is not None and self._thread_instance != thread_instance)
            ):
                log.warning("assistant message for another thread refused")
                raise ProjectChangedError("the assistant thread changed since this message was written")
            if not self._owns(thread) or self._state != "ready":
                raise AssistantError(
                    "the agent is not ready" if self._state != "busy" else "the agent is still working"
                )
            return thread

    async def prompt(
        self,
        text: str,
        images: list[Path] | None = None,
        mentions: list[tuple[str, str]] | None = None,
        *,
        thread: AssistantThread | None = None,
        commit: Commit | None = None,
        client_id: str | None = None,
    ) -> None:
        """Sends the user's message to `thread` (taken at ingress, `prompt_target`; default: now).

        `mentions` are (label, line) pairs the API resolved against the project (`mentions.resolve`):
        the agent reads the lines after the message, the transcript shows the labels. Attachments are
        decoded privately first; then, in one step run through `commit` (the opening's slot), the
        message is added and queued only while that same thread is still the current, live one: a
        Stop and a new Start meanwhile refuse it with `ProjectChangedError`.

        The conversation is then saved at once, not only when the turn ends. The agent has the
        message by then, so a slow or failed save neither holds it up nor refuses the message; until
        one succeeds the project counts as holding the user's work (`holds_unsaved`).
        """
        if thread is None:
            thread = self.prompt_target()
        if not text.strip():
            raise AssistantError("empty message")
        images = images or []
        if images and not self._image_prompts:
            raise AssistantError("this agent does not accept images")
        if len(images) > MAX_IMAGES:
            raise AssistantError(f"attach at most {MAX_IMAGES} images to one message")
        mentions = mentions or []
        blocks: list[TextContentBlock | ImageContentBlock] = []
        if mentions:
            blocks.append(TextContentBlock(type="text", text=context_text([line for _, line in mentions])))
        target = thread
        timer = _PromptTimer(len(images))

        def commit_now() -> None:
            timer.in_slot()
            with self._lock:
                if not self._owns(target):
                    log.warning("assistant message refused: its thread was stopped or replaced")
                    raise ProjectChangedError("the assistant thread changed since this message was written")
                if self._state != "ready":
                    raise AssistantError("the agent is no longer ready")
                self._new(
                    "user",
                    text=text,
                    attachments=[p.name for p in images],
                    attachment_paths=[str(p) for p in images],
                    mentions=[label for label, _ in mentions],
                    client_id=client_id,
                )
                target.messages += 1
                if self.history is not None and self._project is not None and self._thread_id is not None:
                    self._unsaved[target.instance] = self._project
                self._plan_id = None
                self._request = text
                try:
                    self._set_state("busy", "working")
                    target.queued = time.monotonic()
                    self._hand_over(target, (text, blocks))
                except Exception as e:
                    self._not_handed_over(target, e)
                    raise AssistantError("the message did not reach the agent; send it again") from e
            log.info("assistant message queued for thread %d", target.instance)

        with timer:
            for path in images:
                blocks.append(await asyncio.to_thread(_image_block, path))
                timer.images_done += 1
            timer.waiting_for_slot()
            if commit is not None:
                await commit(commit_now)
            else:
                commit_now()
        await self._save_beside_loop(target, "a message")

    @staticmethod
    def _hand_over(thread: AssistantThread, message: Prompt) -> None:
        """Queue `message` for the agent. Unlike `_on_loop` this fails when the thread's loop is closed:
        nobody would ever take the message."""
        assert thread.prompts is not None
        if thread.loop is None or thread.loop is _running_loop():
            thread.prompts.put_nowait(message)
        else:
            thread.loop.call_soon_threadsafe(thread.prompts.put_nowait, message)

    def _not_handed_over(self, thread: AssistantThread, error: Exception) -> None:
        """Under the lock: nothing runs for the message just accepted, so the user can send again.

        The message stays in the conversation, with a notice, and counts as unsaved until a save has it:
        the next turn's, or the one at the thread's end. Never raises: the request fails with its reason.
        """
        log.warning(
            "assistant thread %d: a message could not be handed to the agent (%s)",
            thread.instance,
            logs.describe_error(error),
        )
        logs.log_error_detail(log, error)
        try:
            self._set_state("ready", thread=thread)
            self._new(
                "notice",
                thread,
                title="Not sent",
                text="The message above did not reach the agent. You can send it again.",
            )
        except Exception as e:  # the state is set before it is announced; a client reads it again
            log.warning("assistant status after a failed message not sent (%s)", logs.describe_error(e))

    def cancel_target(self) -> tuple[Any, str] | None:
        """What `cancel_session` acts on, taken now (under the caller's opening check).

        The current busy thread's connection and session id, after its pending approvals are answered
        "no". None: nothing to cancel.
        """
        with self._lock:
            thread = self._thread
            if (
                not self._owns(thread)
                or self._state != "busy"
                or thread.conn is None
                or thread.session_id is None
            ):
                return None
            self._resolve_pending(thread, None)
            return thread.conn, thread.session_id

    async def cancel(self) -> None:
        """Cancel the agent's turn now."""
        await self.cancel_session(self.cancel_target())

    async def cancel_session(self, target: tuple[Any, str] | None) -> None:
        """Cancel the turn of the session `cancel_target` took (None: nothing to cancel)."""
        if target is None:
            return
        conn, session_id = target
        with self._lock:
            thread = self._thread
            if not self._owns(thread) or thread.conn is not conn or thread.session_id != session_id:
                log.info("assistant cancel dropped after revocation or replacement")
                return
        with contextlib.suppress(Exception):
            await conn.cancel(session_id=session_id)

    def decide(
        self, approval_id: str, allow: bool, always: bool = False, *, thread_instance: int | None
    ) -> None:
        """The user's answer to a pending approval of the current thread.

        `thread_instance` is the card's (`AssistantEntry.thread_instance`): an answer for another
        thread instance, one stopped, resumed or replaced since the card was shown, is refused with
        `ProjectChangedError` (409) and answers nothing, so the client reads the assistant again.
        None (an older client that does not send it): the instance
        is the one the card itself was bound to when it was asked, never the current thread's; a card
        that is not shown any more is not answered.

        `always` (with `allow`) also allows the same app tool for the rest of the
        session; the agent's own requests are always answered once (the core cannot tell what a later
        request of the agent would do from its title). The answer reaches the waiting request on the
        thread's event loop; a thread stopped or retired since has no pending approvals.

        Allowing an app tool's card issues its grant here, before this returns (`ToolCard`): the
        caller holds the opening's slot, so no edit comes between the comparison and the answer. A card
        whose words are no longer true ends as outdated and allows nothing, also not for the session.
        """
        with self._lock:
            thread = self._thread
            if thread_instance is None:
                card = self._get(approval_id)
                if card is None or card.kind != "approval":
                    raise AssistantError(f"no pending approval {approval_id!r}")
                thread_instance = card.thread_instance
                log.info("assistant approval answer without a thread instance: bound to its card's")
            if thread.instance != thread_instance:
                log.warning("assistant approval answer refused: it was shown in another thread instance")
                raise ProjectChangedError("the assistant thread changed since this approval was shown")
            future = thread.pending.get(approval_id) if self._owns(thread) else None
            if future is None or future.done():
                raise AssistantError(f"no pending approval {approval_id!r}")
            if always:
                entry = self._get(approval_id)
                if not allow or entry is None or entry.source != "app":
                    raise AssistantError("only an app tool can be allowed for the rest of the session")
                if entry.external:
                    raise AssistantError(
                        "a job that may reach outside the computer or use a key is approved one call "
                        "at a time"
                    )
            tool_card = thread.cards.get(approval_id) if allow else None
            thread.pending.pop(approval_id)
            if tool_card is None:
                # A refusal, or a request of the agent's own. Never an Always allow: only an app tool's
                # card takes one (above), and `_ask` adds and drops its `ToolCard` together with the
                # pending answer. Were there one, it would be a plain single answer.
                _on_loop(thread.loop, _settle_future, future, allow)
                return
        answer: bool | None = None
        try:  # without the lock: a workflow pack may be read from a remote plugin
            tool_card.outcome = tool_card.issue(always)
            answer = True if isinstance(tool_card.outcome, str) else None
        finally:
            with self._lock:
                if always and answer:
                    self._always.add(approval_id)
            _on_loop(thread.loop, _settle_future, future, answer)

    @property
    def mode_revision(self) -> int:
        """The current mode choice revision (`AssistantStatus.mode_revision`)."""
        with self._lock:
            return self._mode_revision

    def set_mode(self, mode: PermissionMode) -> None:
        """The user's choice of mode.

        It is this project session's choice for the next start, and in force at once for a running or
        starting agent, from the next change it asks for (a pending approval keeps waiting for the
        user). Bumps `mode_revision`.

        Grants a more permissive mode issued without asking the user, and not yet spent, are revoked: a
        downgrade takes back what the old mode let through on its own (an agent mid-tool is refused the
        rest of it and asks again, 403 `GrantWithdrawnError` where its change would commit). Grants the
        user allowed are kept.
        """
        if mode not in MODES:
            raise AssistantError(f"unknown permission mode {mode!r}")
        with self._lock:
            self._mode = mode
            self._session_choice = mode
            self._mode_revision += 1
            rank = MODE_RANK[mode]
            revoked = [
                g
                for g, v in self._grants.items()
                if v.auto_mode is not None and MODE_RANK[v.auto_mode] < rank
            ]
            for g in revoked:
                del self._grants[g]
            self._set_state(self._state, self._message)
        if revoked:
            log.info("assistant mode %s revoked %d grant(s) a looser mode allowed", mode, len(revoked))

    def option_target(self, option_id: str, value: str) -> tuple[AssistantThread, Any, str]:
        """What `set_option` acts on, checked and taken now (under the caller's opening check).

        Returns the current thread with its connection and session id. Raises `AssistantError` for an
        unknown setting or value, or when no agent runs.
        """
        with self._lock:
            option = next((o for o in self._agent_options if o.id == option_id), None)
            if option is None:
                raise AssistantError(f"the agent offers no setting {option_id!r}")
            if value not in {c.value for c in option.choices}:
                raise AssistantError(f"{value!r} is not one of the values the agent offers for {option.name}")
            thread = self._thread
            if not self._owns(thread) or thread.conn is None or thread.session_id is None:
                raise AssistantError("the agent is not running")
            return thread, thread.conn, thread.session_id

    async def set_option(
        self, option_id: str, value: str, target: tuple[AssistantThread, Any, str] | None = None
    ) -> None:
        """Changes one of the agent's session settings (model, effort) to one of the values it offers.

        Sent to the session `option_target` took (default: take it now); the answer updates the options
        only while that thread is still the current, live one, never a thread started since and never
        after its opening was retired.
        """
        if target is None:
            target = self.option_target(option_id, value)
        thread, conn, session_id = target
        with self._lock:
            if not self._owns(thread):
                raise AssistantError("the agent is not running")
        try:
            result = await conn.set_config_option(config_id=option_id, session_id=session_id, value=value)
        except RequestError as e:
            raise AssistantError(f"the agent refused the setting: {e}") from None
        with self._lock:
            if not self._owns(thread):
                log.info("assistant setting answered after its thread was stopped or replaced: not applied")
                return
            options = getattr(result, "config_options", None)
            if options is not None:
                self._set_options(options, thread)
            else:
                self._agent_options = [
                    o.model_copy(update={"current_value": value}) if o.id == option_id else o
                    for o in self._agent_options
                ]
                self._set_state(self._state, self._message, thread=thread)

    def _set_options(self, options: list[Any] | None, thread: AssistantThread | None = None) -> None:
        with self._lock:
            if not self._owns(thread):
                return
            self._agent_options = _agent_options(options)
            self._set_state(self._state, self._message, thread=thread)

    # -------------------------------------------------------------- retirement

    def _thread_record(self) -> ThreadRecord | None:
        """Under the lock: the current thread as its history keeps it, once the user sent a message."""
        return self._shown_record() if self._goes_to_history() else None

    def _goes_to_history(self) -> bool:
        """Under the lock: a project is open and the user has said something in the current thread."""
        return self._project is not None and any(e.kind == "user" for e in self._entries)

    def _shown_record(self) -> ThreadRecord | None:
        """Under the lock: the conversation on screen as a record, also when nothing of it is saved.

        Its session is the last one an agent confirmed (`ConfirmedSession`), also after the agent ended
        and while a Continue still starts.
        """
        if self._thread_id is None:
            return None
        session = self._thread.confirmed or self._running_session(self._thread)
        return ThreadRecord(
            id=self._thread_id,
            title=thread_title(self._entries),
            created=self._thread_created,
            updated=now(),
            agent=session.agent,
            messages=sum(1 for e in self._entries if e.kind == "user"),
            project=str(self._project) if self._project is not None else "",
            command=session.command,
            session_id=session.session_id,
            agent_folder=session.agent_folder,
            # A pending approval cannot be answered from a past thread; client_id is live-only.
            entries=[
                (e.model_copy(update={"status": "cancelled"}) if e.status == "pending" else e).model_dump(
                    mode="json", by_alias=True, exclude={"client_id"}
                )
                for e in self._entries
            ],
        )

    def _running_session(self, thread: AssistantThread) -> ConfirmedSession:
        """Under the lock: the session the current `thread`'s agent runs now."""
        return ConfirmedSession(self._command, self.agent_label(), thread.session_id, thread.agent_folder)

    def _revoke_authority(self) -> None:
        """Under the lock: the current thread's token, grants and Always allow are gone."""
        self._token = None
        self._grants.clear()
        self._always_tools.clear()
        self._always.clear()

    def _retire(self, thread: AssistantThread, why: str) -> bool:
        """Under the lock: retire `thread` before its ACP shutdown (design: "Stop first marks the
        thread stopping ... revokes token and grants and cancels pending decisions").

        The thread is marked retired and, when it is the current thread, its token, grants and Always
        allow are revoked first, so nothing after can leave it able to act. Then its
        pending approvals are answered "cancelled" (and their cards show it) and its history record is
        taken as it is now; a failure there is logged and only loses the record. Returns False when it
        was already retired.
        """
        if thread.retired:
            return False
        current = thread is self._thread
        thread.retired = True
        if current:
            self._revoke_authority()
        thread.record = None
        try:
            self._resolve_pending(thread, None)
        except Exception as e:  # its answers can no longer issue a grant: the thread is retired
            log.warning(
                "assistant thread %d: pending approvals not answered (%s)",
                thread.instance,
                logs.describe_error(e),
            )
        if current:
            # Its open approval cards read "cancelled" in the view that stays shown, whatever happens to
            # the record or the events; the answer that reaches `_ask` later no longer
            # writes into the view.
            cancelled: list[AssistantEntry] = []
            for i, entry in enumerate(self._entries):
                if entry.kind == "approval" and entry.status == "pending":
                    self._entries[i] = entry.model_copy(update={"status": "cancelled"})
                    cancelled.append(self._entries[i])
            try:
                thread.ended = self._shown_record()
                thread.record = thread.ended if self._goes_to_history() else None
                if thread.record is not None and thread.instance in self._unsaved:
                    self._unsaved_records[thread.instance] = thread.record
                if thread.confirmed is not None:
                    # Another agent stopped in its start has not taken the conversation over: the status
                    # names the command the conversation belongs to, as its file does.
                    self._command = thread.confirmed.command
            except Exception as e:  # authority is already gone; only the record is lost
                log.warning(
                    "assistant thread %d retired without its history record (%s)",
                    thread.instance,
                    logs.describe_error(e),
                )
            for entry in cancelled:
                try:
                    self._publish_entry(entry)
                except Exception as e:  # the view is right; a client reads it again
                    log.warning("assistant card update not sent (%s)", logs.describe_error(e))
        if thread.task is not None or thread.loop is not None:
            self._retiring.append(thread)
        log.info("assistant thread %d retired (%s): its token and grants are revoked", thread.instance, why)
        return True

    def stop_thread(self, opening: str, thread_instance: int | None = None) -> str:
        """Stop's only step in the request: never waits, never queues.

        `opening` is the one the request was admitted for at ingress (`CoreState.admission_check`);
        `thread_instance` the thread the client meant (None: the current one, older clients). Under
        the service lock: when that thread is the live current thread of the opening, its token,
        pending decisions, grants and Always allow are revoked at once and its cleanup owner is created
        (`StopCleanup`); when it already has one, the Stop joins it; otherwise nothing runs that it
        could stop, and the current status is published again. A successor thread is never selected
        or retired. Stopping preserves the permission mode and the session choice. Returns what it did,
        for the log: `stopping`, `joined` or `nothing`.
        """
        with self._lock:
            thread = self._thread
            if opening != (self._opening or "none"):
                log.info("assistant stop: the opening changed since admission; nothing to stop")
                return "nothing"
            instance = thread.instance if thread_instance is None else thread_instance
            cleanup = self._cleanups.get((opening, instance))
            if cleanup is not None:
                log.info("assistant stop joins thread %d's cleanup", instance)
                outcome = "joined"
            elif thread.instance != instance or thread.retired:
                log.info("assistant stop: thread %d is not running", instance)
                outcome = "nothing"
            else:
                self._revoke_authority()
                self._begin_cleanup(thread, "stopped")
                log.info("assistant thread %d: token and grants revoked at Stop", thread.instance)
                return "stopping"
            if cleanup is not None and not cleanup.done:
                return outcome
        try:
            self.publish_status()
        except Exception as e:
            log.warning("assistant status replay failed (%s)", logs.describe_error(e))
        return outcome

    def _begin_cleanup(self, thread: AssistantThread, why: str) -> StopCleanup:
        """Under the lock: create the thread's one cleanup owner and start it on the running loop."""
        key = (thread.opening or "none", thread.instance)
        existing = self._cleanups.get(key)
        if existing is not None:
            return existing
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # called off the loop: the thread's own loop runs the owner
            if thread.loop is None:
                raise
            loop = thread.loop
        thread.stopping = True
        self._resolve_pending(thread, None)
        cleanup = StopCleanup(thread, why, loop)
        if thread.token is None or thread.token not in self._changing:
            cleanup.drained.set()
        self._cleanups[key] = cleanup
        if loop.is_running() and _running_loop() is loop:
            cleanup.task = loop.create_task(self._clean_up(cleanup))
        else:

            def launch() -> None:
                cleanup.task = loop.create_task(self._clean_up(cleanup))

            loop.call_soon_threadsafe(launch)
        log.info("assistant thread %d: cleanup started (%s)", thread.instance, why)
        return cleanup

    def cleanup_of(self, opening: str, instance: int) -> StopCleanup | None:
        """The cleanup owner of the thread `instance` of `opening`, while cleanup is active."""
        with self._lock:
            return self._cleanups.get((opening, instance))

    async def _clean_up(self, cleanup: StopCleanup) -> None:
        """The cleanup owner's work (`StopCleanup`): wait, retire, shut down, publish; each once."""
        thread = cleanup.thread
        try:
            if not cleanup.drained.is_set():
                log.info("assistant thread %d: waiting for its change in flight", thread.instance)
                await cleanup.drained.wait()
            with self._lock:
                if thread is self._thread:
                    try:
                        self._retire(thread, cleanup.why)
                    except Exception as e:
                        # Authority was revoked at ingress. Never let a retry own this thread again.
                        thread.retired = True
                        cleanup.failure = (
                            cleanup.failure or "The assistant could not finish retiring the thread."
                        )
                        log.error(
                            "assistant thread %d: retirement failed (%s)",
                            thread.instance,
                            logs.describe_error(e),
                        )
                else:
                    log.info("assistant thread %d was replaced before its cleanup", thread.instance)
            await self.shutdown(thread)
        except asyncio.CancelledError:
            cleanup.interrupted = True
            log.warning("assistant thread %d: cleanup interrupted", thread.instance)
            raise
        except Exception as e:
            cleanup.failure = cleanup.failure or "The assistant could not finish shutting down."
            log.error("assistant thread %d: cleanup failed (%s)", thread.instance, logs.describe_error(e))
        finally:
            with self._lock:
                if cleanup.interrupted or thread in self._retiring:
                    if thread.task is not None and not thread.task.done():
                        thread.task.cancel()
                    thread.closing = False
                    if thread in self._retiring:
                        self._retiring.remove(thread)
                if not cleanup.interrupted:
                    self._finish_cleanup(cleanup)
                key = (thread.opening or "none", thread.instance)
                if self._cleanups.get(key) is cleanup:
                    del self._cleanups[key]

    def _finish_cleanup(self, cleanup: StopCleanup) -> None:
        """Under the lock, settle even a failed cleanup without touching a replacement thread."""
        thread = cleanup.thread
        if thread is self._thread:
            thread.retired = True
            self._thread_instance += 1
            try:
                # _set_state commits the view before building or publishing the event. GET can
                # recover the terminal status even if the publisher fails.
                if cleanup.failure is None:
                    self._set_state("stopped")
                else:
                    self._set_state("error", cleanup.failure)
            except Exception as e:
                log.warning("assistant stopped status not sent (%s)", logs.describe_error(e))
        cleanup.done = True
        log.info("assistant thread %d cleanup settled", thread.instance)

    def retire_current(self) -> AssistantThread | None:
        """Retire the current thread at once and show it stopped (quit, tests; Stop uses its cleanup).

        Its ACP shutdown (`shutdown`) runs after, on the thread returned (None: nothing was running).
        The permission mode and the session choice stay; the transcript stays
        shown.
        """
        with self._lock:
            thread = self._thread
            if thread.stopping or not self._retire(thread, "stopped"):
                return None
            self._thread_instance += 1
            if self._state != "error":
                self._set_state("stopped")
            else:
                self._set_state(self._state, self._message)
            return thread

    async def shutdown(self, thread: AssistantThread | None) -> None:
        """End a retired thread's ACP session and keep its history; never touches the view.

        Runs once per thread whoever asks (its cleanup owner, a switch, quit): a later call returns at
        once. Bounded: the session gets 5 s to end, then is cancelled and gets 5 s more; a session that
        ignores the cancellation is left to end on its own (logged), never awaited without a bound.
        """
        if thread is None:
            return
        with self._lock:
            if thread.closing:
                log.info("assistant thread %d: shutdown already done or running", thread.instance)
                return
            thread.closing = True
        task = thread.task
        if task is not None and not task.done():
            if thread.prompts is not None:
                thread.prompts.put_nowait(None)
            # The record is complete since the thread retired: ending the session can take 10 s.
            await asyncio.to_thread(self._save_retired, thread)
            done, _ = await asyncio.wait({task}, timeout=SHUTDOWN_GRACE_SEC)
            if not done:
                task.cancel()
                done, _ = await asyncio.wait({task}, timeout=SHUTDOWN_GRACE_SEC)
                if not done:
                    log.error("assistant thread %d: its session ignored cancellation", thread.instance)
        try:
            await asyncio.to_thread(self._save_retired, thread)
        finally:
            with self._lock:
                if thread in self._retiring:
                    self._retiring.remove(thread)
        log.info("assistant thread %d shut down", thread.instance)

    async def stop(self, instance: int | None = None) -> None:
        """Stop the agent (the thread `instance`; default: the current one) and end its session.

        A thread started since is left alone. Also ends the session of every thread retired before
        (a project switch's, at shutdown). Join active cleanup owners within the shutdown budget.
        """
        if instance is not None and instance != self._thread_instance:
            log.info("assistant stop skipped: the thread it was for was replaced")
            return
        thread = self.retire_current()
        early: asyncio.Task[None] | None = None
        if instance is None:
            # Beside the shutdown, which waits for this thread's own save without a limit.
            on_screen = thread.record.id if thread is not None and thread.record is not None else None
            early = asyncio.create_task(self._flush_beside_quit(on_screen))
        await self.shutdown(thread)
        # Only lifespan shutdown joins owners. Switches can proceed independently.
        await asyncio.sleep(0)  # launch any owner scheduled from another thread
        with self._lock:
            tasks = {c.task for c in self._cleanups.values() if c.task is not None}
            owned = {id(c.thread) for c in self._cleanups.values()}
            retiring = [t for t in self._retiring if id(t) not in owned]
        if tasks:
            log.info("assistant shutdown joins %d cleanup(s)", len(tasks))
            _, pending = await asyncio.wait(tasks, timeout=2 * SHUTDOWN_GRACE_SEC + 0.5)
            for owner in pending:
                owner.cancel()
            if pending:
                await asyncio.wait(pending, timeout=SHUTDOWN_GRACE_SEC)
        for old in retiring:
            await self.shutdown(old)
        if early is not None:
            await early
            await asyncio.to_thread(self.flush_unsaved)

    async def _flush_beside_quit(self, on_screen: str | None) -> None:
        """Save the unsaved conversations other than `on_screen`, which `shutdown` saves itself.

        Never raises: an error is logged, and quitting tries all of them once more at its end.
        """
        try:
            await asyncio.to_thread(self.flush_unsaved, skip=on_screen)
        except Exception as e:
            log.error(
                "assistant history: saving unsaved conversations beside quitting failed (%s)",
                logs.describe_error(e),
            )
            logs.log_error_detail(log, e)

    def stop_target(self) -> int:
        """The thread instance `stop` acts on, taken now."""
        return self._thread_instance

    def revoke_for_project_switch(self, opening: str | None) -> None:
        """Retire the opening's thread and revoke its authority when the open project changes.

        Called under `CoreState.lock` in the handoff with the new opening (None: no project): the
        thread is marked retired, its token, grants, Always allow and pending decisions are revoked, and
        the new opening gets an empty, stopped view and the manual mode, all in one step, so no
        in-flight agent request, control or callback of the previous opening can reach the new one.
        Its ACP shutdown runs later (`stop_for_project_switch`); the
        new status is published once the old session ended (`stop_for_project_switch`).
        """
        with self._lock:
            previous = self._opening
            # Authority first, before anything that could fail: the token, grants,
            # Always allow and the mode the old opening chose. `_retire` then takes the record.
            self._revoke_authority()
            self._mode = "manual"
            self._session_choice = None
            self._requested_mode = None
            self._mode_revision += 1
            self._retire(self._thread, "project switch")
            self._opening = opening
            self._thread_instance += 1
            self._thread = AssistantThread(opening, self._thread_instance, retired=True)
            self._entries.clear()
            self._thread_id = None
            self._project = None
            self._agent = None
            self._agent_options = []
            self._image_prompts = False
            self._usage = None
            self._plan_id = None
            self._open_stream = None
            self._disk_change = None
            self._state, self._message = "stopped", ""
            self._revision += 1
        log.info("assistant: opening changed (%s -> %s), token and grants revoked", previous, opening)

    def relocate(self, new_folder: Path) -> None:
        """Save as moved the open project to a new folder; the opening stays the same.

        The session, transcript, mode, Always allow and grants stay as they are. Only the thread's
        folder changes; no authority is rebound. The saved history follows in `move_history`, which
        may fail without undoing this.
        """
        with self._lock:
            if self._project is not None:
                self._project = new_folder
                if self._thread.instance in self._unsaved:
                    self._unsaved[self._thread.instance] = new_folder

    def move_history(self, old_folder: Path, new_folder: Path) -> MoveResult:
        """Move the saved threads after a Save as; says what had to stay (`ThreadStore`)."""
        if self.history is None:
            return MoveResult()
        return self.history.move_project(old_folder, new_folder)

    def finish_history_move(self, folder: Path) -> None:
        """`folder` is being opened: try again to move what a Save as to it left behind.

        Never raises and never holds the open up for longer than `HISTORY_MOVE_WAIT`: a slower move
        goes on by itself, and its threads show the next time the list is read.
        """
        store = self.history
        if store is None:
            return

        def move() -> None:
            try:
                store.finish_move(folder)
            except Exception as e:
                log.error("assistant history: the later move failed (%s)", logs.describe_error(e))
                logs.log_error_detail(log, e)

        # A daemon, so quitting does not wait for it either; every file is replaced whole or not at all.
        mover = threading.Thread(target=move, name="assistant-history-move", daemon=True)
        mover.start()
        mover.join(HISTORY_MOVE_WAIT)
        if mover.is_alive():
            log.warning("assistant history: the later move is slow; the project opens without waiting")

    async def stop_for_project_switch(self) -> None:
        """End the ACP sessions of the threads a project switch (or Stop) retired, on the event loop.

        The new opening's view was set when the switch retired them; nothing here changes it. It is
        published once the old sessions ended, as a Stop's is, so a client that sees the stopped
        status after a switch also sees the switch's answer soon after (the route waits for this).
        """
        with self._lock:
            owned = {id(c.thread) for c in self._cleanups.values()}
            retiring = [t for t in self._retiring if id(t) not in owned]  # their owner ends them
        for thread in retiring:
            await self.shutdown(thread)
        self.publish_status()

    # -------------------------------------------------------------- the session task

    async def _run(self, thread: AssistantThread, exe: str, args: list[str], cwd: Path) -> None:
        mcp = McpServerStdio(
            name=MCP_SERVER_NAME,
            command=self.mcp_command[0],
            args=self.mcp_command[1:],
            env=[
                EnvVariable(name="KOMADIRECTOR_URL", value=self.base_url or ""),
                EnvVariable(name="KOMADIRECTOR_ASSISTANT_TOKEN", value=thread.token or ""),
            ],
        )
        failure = None
        drain: asyncio.Task[None] | None = None
        closing = asyncio.Event()
        timer = thread.start_timer = _StartTimer(thread.instance)
        try:
            # The agent inherits the user's environment: it reads its own API keys and login from there.
            # The app's secrets and the core's tokens are left out.
            async with spawn_agent_process(
                cast(Client, _Client(self, thread)), exe, *args, env=without_secrets(os.environ), cwd=cwd
            ) as (
                conn,
                proc,
            ):
                log.info("assistant agent started: %s (pid %s)", Path(exe).name, proc.pid)
                drain = asyncio.create_task(self._drain(proc.stderr, f"acp:{Path(exe).stem}", closing))
                exited = asyncio.create_task(proc.wait())
                try:
                    await self._session(thread, conn, exited, cwd, mcp, timer)
                finally:
                    timer.ended()  # before the process is closed: that is not part of the start
                    # Its stderr is still read while the process is closed: asyncio tells the end of a
                    # process only once its pipes are closed. With a full one that nobody reads, every step of
                    # the closing waits for its limit.
                    closing.set()
                    exited.cancel()
            log.info("assistant agent stopped")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("assistant agent stopped (%s)", logs.describe_error(e))
            logs.log_error_detail(log, e)
            failure = stopped_texts(e, self._stderr)
            self._note_failed_load(thread)
        finally:
            timer.ended()  # the process could not be started
            if drain is not None:
                drain.cancel()
            thread.conn = None
            thread.session_id = None
            self._agent_ended(thread, failure)

    def _note_failed_load(self, thread: AssistantThread) -> None:
        """The agent's start failed: count it when the agent had been asked to load a session.

        Whether the agent ended, hung or refused, the first time may be a passing problem and keeps the
        session. The second in a row for the same conversation and session drops it, so that the third
        Continue starts without memory instead of failing for good. The user's own Stop, a project
        switch and a quit are no failure of the agent and never count.
        """
        with self._lock:
            if not thread.load_unsettled or not self._owns(thread):
                return
            conversation = self._thread_id
            session = thread.confirmed.session_id if thread.confirmed is not None else None
            if conversation is None or thread.confirmed is None or session is None:
                return
            again = self._failed_loads.get(conversation) == session
            if again:
                del self._failed_loads[conversation]
                thread.confirmed = replace(thread.confirmed, session_id=None)
            else:
                self._failed_loads[conversation] = session
        log.warning(
            "assistant thread %d: its session could not be loaded (%s)",
            thread.instance,
            "second time in a row: not kept" if again else "kept for another try",
        )

    def _agent_ended(self, thread: AssistantThread, failure: tuple[str, str] | None = None) -> None:
        """The thread's session task ended (its agent exited, failed or was shut down); on the loop.

        A thread that has a cleanup owner is left to it: the agent's exit never creates a second one,
        retires it early or publishes twice. A live current thread whose agent ended on its own loses
        its authority now, and its one cleanup owner retires it once its changes in flight ended,
        keeping the state shown. Pending approvals are answered "cancelled".
        """
        with self._lock:
            key = (thread.opening or "none", thread.instance)
            if key in self._cleanups:
                log.info("assistant thread %d: its agent ended; its cleanup retires it", thread.instance)
            elif self._owns(thread):
                self._revoke_authority()
                self._begin_cleanup(thread, "the agent ended")
            owner = self._cleanups.get(key)
            if failure is not None and owner is not None and thread is self._thread:
                notice, owner.failure = failure
                try:
                    self._new("notice", title="Agent stopped", text=notice)
                except Exception as e:
                    log.warning("assistant failure notice not sent (%s)", logs.describe_error(e))

    async def _session(
        self,
        thread: AssistantThread,
        conn: Any,
        exited: asyncio.Task[int],
        cwd: Path,
        mcp: McpServerStdio,
        timer: _StartTimer,
    ) -> None:
        timer.next("waiting for its first answer")
        init = await self._race(
            conn.initialize(
                protocol_version=PROTOCOL_VERSION,
                client_capabilities=ClientCapabilities(
                    fs=FileSystemCapabilities(read_text_file=False, write_text_file=False), terminal=False
                ),
                client_info=Implementation(name="komadirector", title="KomaDirector", version=__version__),
            ),
            exited,
            STARTUP_TIMEOUT,
        )
        caps = init.agent_capabilities
        with self._lock:
            if not self._owns(thread):
                return  # stopped while the agent started: its handshake exposes nothing
            if init.agent_info is not None:
                info = init.agent_info
                self._agent = AgentInfo(name=info.name, title=info.title, version=info.version)
            self._image_prompts = bool(caps and caps.prompt_capabilities and caps.prompt_capabilities.image)
        timer.next("opening its session")
        session_id, options = await self._open_session(thread, conn, exited, cwd, mcp, init)
        thread.conn, thread.session_id = conn, session_id
        with self._lock:
            if not self._owns(thread):
                return
            thread.confirmed, thread.load_unsettled = self._running_session(thread), False
            if self._thread_id is not None:
                self._failed_loads.pop(self._thread_id, None)
            self._agent_options = _agent_options(options)
            # Ready does not wait for the save, which may wait for a late one of the same conversation: each
            # takes the thread as it is by then. If the thread ends first, its record is saved instead.
            if self._goes_to_history():
                thread.start_save = asyncio.create_task(self._save_start(thread))
            self._set_state("ready", thread=thread)
        timer.ready()
        first = True
        assert thread.prompts is not None
        while True:
            getter = asyncio.create_task(thread.prompts.get())
            done, _ = await asyncio.wait({getter, exited}, return_when=asyncio.FIRST_COMPLETED)
            if exited in done:
                getter.cancel()
                raise AssistantError(f"the agent exited (code {exited.result()})")
            message = getter.result()
            if message is None:
                return
            with self._lock:
                if not self._owns(thread):
                    log.info("assistant dropped a queued prompt after revocation")
                    return
            text, images = message
            blocks: list[TextContentBlock | ImageContentBlock] = (
                [TextContentBlock(type="text", text=INTRO)] if first else []
            )
            if self._mode == "plan":
                # The core refuses changes in Plan mode anyway; the note saves the agent the attempt.
                blocks.append(TextContentBlock(type="text", text=PLAN_NOTE))
            blocks.append(TextContentBlock(type="text", text=text))
            blocks.extend(images)
            first = False
            with _TurnTimer(thread.instance, thread.queued) as thread.turn:
                try:
                    result = await self._race(conn.prompt(session_id=session_id, prompt=blocks), exited, None)
                except RequestError as e:
                    # The agent answered the turn with an error (no model access, bad request, ...): the
                    # session itself is still alive, so report it and wait for the next message.
                    await self._settle_updates()
                    self._finish_open_tools(thread, cancelled=True)
                    detail = f"{e} ({e.code})"
                    if e.data:
                        detail += "\n" + _short(e.data, 1500)
                    self._new("notice", thread, title="The agent reported an error", text=detail)
                else:
                    await self._settle_updates()
                    self._finish_open_tools(thread, cancelled=result.stop_reason == "cancelled")
                    if result.stop_reason != "end_turn":
                        self._new(
                            "notice", thread, title="Turn ended", text=f"stop reason: {result.stop_reason}"
                        )
            thread.turn = None
            self._check_project_file(thread)  # reads the project outside this service's lock
            with self._lock:
                if not self._owns(thread):
                    continue  # a retired thread's turn ended: nothing of it is shown
                self._open_stream = None
            await self._save_beside_loop(thread, "a turn")
            with self._lock:
                if not self._owns(thread):
                    continue
                self._set_state("ready", thread=thread)

    def _check_project_file(self, thread: AssistantThread) -> None:
        """Tells the user when `project.json` changed on disk outside the app during the turn.

        The agent's own shell and edit tools are outside the app's approvals: the core cannot stop them,
        only notice what they did to the project file."""
        try:
            change = self.project_changed_on_disk()
        except Exception:  # the check must never end the session
            return
        with self._lock:
            if change is None or change == self._disk_change or not self._owns(thread):
                return
            self._disk_change = change
        self._new(
            "notice",
            thread,
            title="project.json was changed outside the app",
            text=(
                "The project file on disk no longer matches what the app last saved, for example because "
                "the agent used its own file or shell tools. That change had no approval and has no change "
                "record. The open project does not show it, and the app's next save overwrites it; reopen "
                "the project to load it instead."
            ),
        )

    async def _open_session(
        self,
        thread: AssistantThread,
        conn: Any,
        exited: asyncio.Task[int],
        cwd: Path,
        mcp: McpServerStdio,
        init: Any,
    ) -> tuple[str, Any]:
        """A new session, or the past thread's session loaded (its replay is not shown twice).

        When the agent refuses to load it, the user is told and a new session starts in its place.
        """
        caps = init.agent_capabilities
        resume = thread.resume_session

        async def ask(request: Awaitable[Any]) -> Any:
            try:
                return await request
            except RequestError as e:
                # Noted here: `_race` reports only the exit of an agent that ends after its answer.
                if e.code == AUTH_REQUIRED:
                    thread.load_unsettled = False
                log.warning("assistant thread %d: no session (code %s)", thread.instance, e.code)
                raise

        if resume is not None and caps is not None and caps.load_session:
            thread.loading = thread.load_unsettled = True
            try:
                loaded = await self._race(
                    ask(conn.load_session(cwd=str(cwd), mcp_servers=[mcp], session_id=resume)),
                    exited,
                    STARTUP_TIMEOUT,
                )
                await self._settle_updates()
                return resume, getattr(loaded, "config_options", None)
            except RequestError as e:
                self._new(
                    "notice", thread, title="The agent could not reload this thread", text=f"{e} ({e.code})"
                )
            finally:
                thread.loading = False
        elif thread.resuming:
            self._new(
                "notice",
                thread,
                title="A new session",
                text=(
                    "This agent cannot reload this thread's session, so it does not remember the messages "
                    "above."
                ),
            )
        session = await self._race(
            ask(conn.new_session(cwd=str(cwd), mcp_servers=[mcp])), exited, STARTUP_TIMEOUT
        )
        return session.session_id, getattr(session, "config_options", None)

    @contextlib.contextmanager
    def _save_lock(self, who: str, thread_id: str) -> Iterator[None]:
        """Hold the save lock of the conversation `thread_id`.

        A wait over `SLOW_SAVE_S` is logged, once while it lasts and once at its end.
        """
        start = time.monotonic()
        if not self._saving.acquire(thread_id, SLOW_SAVE_S):
            log.warning("assistant: %s still waiting for the save lock after %.0f s", who, SLOW_SAVE_S)
            self._saving.acquire(thread_id)
            log.warning("assistant: %s got the save lock after %.2f s", who, time.monotonic() - start)
        try:
            yield
        finally:
            self._saving.release(thread_id)

    async def _save_beside_loop(self, thread: AssistantThread, after: str) -> None:
        """Save the thread in a pool thread (`_save_thread`), and log how long that took.

        A thread with nothing to save waits for nothing, not even for a pool thread. What it gets to save
        later, a message, asks for its own save.
        """
        with self._lock:
            if not self._owns(thread) or not self._goes_to_history():
                return
        with _SaveTimer(thread.instance, after) as timer:
            await asyncio.to_thread(self._save_thread, thread, timer)

    async def _save_start(self, thread: AssistantThread) -> None:
        """Save a continued conversation beside its start. Nobody waits for it, so its error is logged."""
        try:
            await self._save_beside_loop(thread, "its start")
        except Exception as e:  # the next turn, or the thread's end, saves it
            log.warning(
                "assistant thread %d: save at its start failed (%s)", thread.instance, logs.describe_error(e)
            )
            logs.log_error_detail(log, e)

    def _save_thread(self, thread: AssistantThread, timer: _SaveTimer) -> None:
        """Keeps the thread in app data once the user has sent a message (`history.py`); only the
        current, live thread's view is its own to keep. A failure is tried again after the turn, after
        the next one and when the thread ends."""
        with self._lock:
            thread_id = self._thread_id if self._owns(thread) else None
        if thread_id is None:
            return  # it ended meanwhile: its end saves it
        timer.next("waiting for the save lock")
        with self._saving.hold(thread_id):
            timer.next("writing")
            while True:
                with self._lock:
                    record = self._thread_record() if self._owns(thread) else None
                    messages = thread.messages
                if record is None or not self._write_record(thread, record, messages):
                    return
                with self._lock:
                    if not self._owns(thread) or self._project == Path(record.project):
                        return
                # Save as moved the project, and its conversations, while this one was being written.
                log.info("assistant thread %d: saved again in the project's new folder", thread.instance)

    def _save_retired(self, thread: AssistantThread) -> None:
        """Keeps a retired thread's record without overwriting a live or newer conversation."""
        with self._lock:
            record = thread.record
        if record is None:
            return
        with self._save_lock(f"thread {thread.instance}", record.id):
            with self._lock:
                record = thread.record  # a Save as moved it or a deletion dropped it meanwhile
            if record is None:
                return
            if self._save_late_record(thread.instance, record):
                with self._lock:
                    if thread.record is record:
                        thread.record = None
                        self._clear_unsaved_if_unchanged(thread.instance, record)
            else:
                with self._lock:
                    # Keep for retry on project open or quit unless discarded meanwhile.
                    if thread.record is record:
                        self._unsaved_records[thread.instance] = record
                        self._unsaved[thread.instance] = Path(record.project)

    def _clear_unsaved_if_unchanged(self, instance: int, record: ThreadRecord) -> None:
        """Under `_lock`: clear unsaved state for `instance` only while `record` is still current."""
        kept = self._unsaved_records.get(instance)
        if kept is not None and kept is not record:
            return
        if kept is record:
            self._unsaved_records.pop(instance, None)
        replaced = False
        for t in self._retiring:
            if t.instance == instance and t.record is not None:
                if t.record is record:
                    t.record = None
                else:
                    replaced = True
        for cleanup in self._cleanups.values():
            if cleanup.thread.instance == instance and cleanup.thread.record is not None:
                if cleanup.thread.record is record:
                    cleanup.thread.record = None
                else:
                    replaced = True
        if not replaced:
            self._unsaved.pop(instance, None)

    def _save_late_record(self, instance: int, record: ThreadRecord) -> bool:
        """Under the conversation's `_saving`: save `record` without overwriting a live or newer conversation.

        When a conversation of the same id is live, has a newer pending record in memory, or its
        file on disk is newer, diverged, or unreadable (after retrying a brief lock), never
        overwrites it: if `record` holds messages the newer one lacks, saves it once as a separate
        conversation under a new id with `session_id=None` and `agent_folder=None`; otherwise
        writes nothing and returns `True` (counts as saved). Never resolves paths under `_lock` and
        never raises.
        """
        if self.history is None:
            return False
        project = Path(record.project)
        with self._lock:
            live_project: Path | None = None
            live_entries: list[dict[str, object]] | None = None
            if not self._thread.retired and self._thread_id == record.id and self._project is not None:
                live_project = self._project
                live_entries = [
                    (e.model_copy(update={"status": "cancelled"}) if e.status == "pending" else e).model_dump(
                        mode="json", by_alias=True, exclude={"client_id"}
                    )
                    for e in self._entries
                ]
            other_pending: list[ThreadRecord] = [
                rec for inst, rec in self._unsaved_records.items() if inst != instance and rec.id == record.id
            ]
            for t in self._retiring:
                if t.instance != instance and t.record is not None and t.record.id == record.id:
                    other_pending.append(t.record)
            for cleanup in self._cleanups.values():
                t = cleanup.thread
                if t.instance != instance and t.record is not None and t.record.id == record.id:
                    other_pending.append(t.record)
        if live_project is not None and not _same_project(live_project, project):
            live_entries = None
        newer_pending = [
            rec
            for rec in other_pending
            if _same_project(Path(rec.project), project)
            and (
                rec.updated > record.updated
                or (rec.updated == record.updated and _has_missing_entries(rec.entries, record.entries))
            )
        ]
        existing, file_exists = self.history.read_for_save(project, record.id)
        separate = False
        if live_entries is not None:
            if not _has_missing_entries(record.entries, live_entries):
                log.info(
                    "assistant thread %d: late save skipped; live conversation has all messages", instance
                )
                return True
            to_write = record.model_copy(update={"id": new_id(), "session_id": None, "agent_folder": None})
            separate = True
        elif newer_pending:
            newest = max(newer_pending, key=lambda r: r.updated)
            if not _has_missing_entries(record.entries, newest.entries):
                log.info(
                    "assistant thread %d: late save skipped; newer kept record has all messages", instance
                )
                return True
            to_write = record.model_copy(update={"id": new_id(), "session_id": None, "agent_folder": None})
            separate = True
        elif existing is not None:
            file_newer = existing.updated > record.updated or (
                existing.updated == record.updated and _has_missing_entries(existing.entries, record.entries)
            )
            if file_newer:
                if not _has_missing_entries(record.entries, existing.entries):
                    log.info("assistant thread %d: late save skipped; newer file has all messages", instance)
                    return True
                to_write = record.model_copy(
                    update={"id": new_id(), "session_id": None, "agent_folder": None}
                )
                separate = True
            elif existing.updated == record.updated and not _has_missing_entries(
                record.entries, existing.entries
            ):
                log.info("assistant thread %d: late save skipped; file already has all messages", instance)
                return True
            else:
                to_write = record
        elif file_exists:
            to_write = record.model_copy(update={"id": new_id(), "session_id": None, "agent_folder": None})
            separate = True
        else:
            to_write = record
        try:
            self.history.save(project, to_write)
        except Exception as e:  # no path or text in the log
            log.warning("assistant thread %d: conversation not saved (%s)", instance, logs.describe_error(e))
            return False
        if separate:
            with self._lock:
                if self._thread.instance == instance:
                    self._thread.copy_id = to_write.id
            log.info(
                "assistant thread %d: late save kept missing messages as a separate conversation", instance
            )
        return True

    def retry_unsaved(self, folder: Path, *, timeout: float | None = None) -> None:
        """Retry saving unsaved conversations kept in memory for `folder`.

        Snapshots kept records under `_lock`, compares folders outside `_lock`, and returns at
        once without taking a save lock when none match. Matching records are retried (`_retry_records`) in
        a daemon thread bounded by `timeout` (defaults to `HISTORY_MOVE_WAIT`) so opening a project
        never waits without a limit.

        Args:
            folder: Project folder being opened.
            timeout: Maximum seconds to wait for retries before letting open proceed.
        """
        if self.history is None:
            return
        with self._lock:
            snapshot = list(self._unsaved_records.items())
        if not any(_same_project(Path(rec.project), folder) for _, rec in snapshot):
            return
        limit = HISTORY_MOVE_WAIT if timeout is None else timeout
        deadline = time.monotonic() + limit

        worker = threading.Thread(
            target=self._retry_records_logged,
            args=(deadline, folder),
            name="assistant-unsaved-retry",
            daemon=True,
        )
        worker.start()
        worker.join(limit)
        if worker.is_alive():
            log.warning(
                "assistant history: retrying unsaved conversations is slow; the project opens without waiting"
            )

    def flush_unsaved(self, *, timeout: float | None = None, skip: str | None = None) -> None:
        """Retry saving all unsaved conversations kept in memory before quitting.

        Bounded by `timeout` (defaults to `UNSAVED_QUIT_TIMEOUT`) in a daemon thread so a slow or
        refusing disk never hangs quit. Each record is written only to its own project folder.

        Args:
            timeout: Maximum seconds to wait for retries before letting quit proceed.
            skip: Id of a conversation to leave alone, because its own shutdown saves it.
        """
        if self.history is None:
            return
        with self._lock:
            if all(rec.id == skip for rec in self._unsaved_records.values()):
                return
        limit = UNSAVED_QUIT_TIMEOUT if timeout is None else timeout
        deadline = time.monotonic() + limit

        worker = threading.Thread(
            target=self._retry_records_logged,
            args=(deadline, None, skip),
            name="assistant-unsaved-flush",
            daemon=True,
        )
        worker.start()
        worker.join(limit)
        if worker.is_alive():
            log.warning("assistant history: saving unsaved conversations on quit timed out")

    def _retry_records_logged(
        self, deadline: float, folder: Path | None = None, skip: str | None = None
    ) -> None:
        """Run `_retry_records` as the body of a thread: an error is logged and ends only this try."""
        try:
            self._retry_records(deadline, folder, skip)
        except Exception as e:
            log.error("assistant history: retrying unsaved conversations failed (%s)", logs.describe_error(e))
            logs.log_error_detail(log, e)

    def _retry_records(self, deadline: float, folder: Path | None = None, skip: str | None = None) -> None:
        """Save the unsaved records kept in memory (of the project in `folder`, if given) until `deadline`.

        One conversation after the other, the newest first. One whose save lock is taken comes last, so a
        write that hangs holds back no other conversation, and is left for the next try at `deadline`.
        Those wait in turns, so one that stays locked does not use up the time of the others. The
        conversation `skip` is left out.
        """
        with self._lock:
            kept = list(self._unsaved_records.values())
        kept.sort(key=lambda rec: rec.updated, reverse=True)
        ids = list(
            dict.fromkeys(
                rec.id
                for rec in kept
                if rec.id != skip and (folder is None or _same_project(Path(rec.project), folder))
            )
        )
        taken: list[str] = []
        for thread_id in ids:
            if time.monotonic() >= deadline:
                return
            if self._saving.acquire(thread_id, 0):
                self._retry_conversation(thread_id, deadline, folder)
            else:
                taken.append(thread_id)
        while taken and (left := deadline - time.monotonic()) > 0:
            thread_id = taken.pop(0)
            if self._saving.acquire(thread_id, min(left, 0.05)):
                self._retry_conversation(thread_id, deadline, folder)
            else:
                taken.append(thread_id)
        if taken:
            log.warning(
                "assistant history: %d unsaved conversation(s) still being written; not retried", len(taken)
            )

    def _retry_conversation(self, thread_id: str, deadline: float, folder: Path | None) -> None:
        """Save the kept records of one conversation, the newest first, and give back its save lock.

        They are read once the caller has the lock: a deletion drops them under it.
        """
        try:
            with self._lock:
                kept = [(inst, rec) for inst, rec in self._unsaved_records.items() if rec.id == thread_id]
            kept.sort(key=lambda item: item[1].updated, reverse=True)
            for inst, rec in kept:
                if folder is not None and not _same_project(Path(rec.project), folder):
                    continue
                if time.monotonic() >= deadline:
                    return
                if self._save_late_record(inst, rec):
                    with self._lock:
                        if self._unsaved_records.get(inst) is rec:
                            self._clear_unsaved_if_unchanged(inst, rec)
        finally:
            self._saving.release(thread_id)

    def relocate_unsaved(self, old_folder: Path, new_folder: Path) -> None:
        """Move kept unsaved conversations from `old_folder` to `new_folder` after Save as.

        Compares paths outside `_lock`, repoints matching unsaved records, marks, and retiring
        thread records to `new_folder`, and retries saving them into `new_folder` so they appear
        in the saved project's thread list immediately.

        Args:
            old_folder: Original untitled project folder.
            new_folder: New saved project folder.
        """
        with self._lock:
            rec_snap = list(self._unsaved_records.items())
            mark_snap = list(self._unsaved.items())
            retiring_snap = [(t, t.record) for t in self._retiring if t.record is not None] + [
                (c.thread, c.thread.record) for c in self._cleanups.values() if c.thread.record is not None
            ]
        match_recs = {inst for inst, rec in rec_snap if _same_project(Path(rec.project), old_folder)}
        match_marks = {inst for inst, proj in mark_snap if _same_project(proj, old_folder)}
        match_threads = {t for t, rec in retiring_snap if _same_project(Path(rec.project), old_folder)}
        if not match_recs and not match_marks and not match_threads:
            return
        new_str = str(new_folder)
        with self._lock:
            for inst in match_recs:
                rec = self._unsaved_records.get(inst)
                if rec is not None:
                    self._unsaved_records[inst] = rec.model_copy(update={"project": new_str})
            for inst in match_marks:
                if inst in self._unsaved:
                    self._unsaved[inst] = new_folder
            for t in match_threads:
                if t.record is not None:
                    t.record = t.record.model_copy(update={"project": new_str})
        self.retry_unsaved(new_folder)

    def discard_project(self, folder: Path) -> None:
        """Drop unsaved conversation records and marks for a discarded untitled project.

        Snapshots entries under `_lock` and compares folders outside `_lock` so no disk I/O runs
        under `_lock`.

        Args:
            folder: Untitled project folder that was discarded.
        """
        with self._lock:
            rec_snap = list(self._unsaved_records.items())
            mark_snap = list(self._unsaved.items())
            retiring_snap = [(t, t.record) for t in self._retiring if t.record is not None] + [
                (c.thread, c.thread.record) for c in self._cleanups.values() if c.thread.record is not None
            ]
        drop_records = [inst for inst, rec in rec_snap if _same_project(Path(rec.project), folder)]
        drop_marks = [inst for inst, proj in mark_snap if _same_project(proj, folder)]
        drop_threads = [t for t, rec in retiring_snap if _same_project(Path(rec.project), folder)]
        if not drop_records and not drop_marks and not drop_threads:
            return
        with self._lock:
            for inst in drop_records:
                self._unsaved_records.pop(inst, None)
            for inst in drop_marks:
                self._unsaved.pop(inst, None)
            for t in drop_threads:
                t.record = None
        if drop_records or drop_marks:
            log.info(
                "assistant history: dropped %d unsaved conversation(s) for discarded project",
                max(len(drop_records), len(drop_marks)),
            )

    def delete_thread(self, project: Path | None, thread_id: str) -> bool:
        """Delete a past conversation and cancel any pending late retries for it.

        Takes the conversation's save lock with a limit (`DELETE_SAVE_WAIT`) so no late save of it
        (`_save_retired`, `retry_unsaved`, `flush_unsaved`) can race with the deletion and write it
        back, while a slow one cannot hold the opening's operation queue without bound. When the wait
        expires, refuses with `AssistantError` without deleting the file or dropping any pending record.
        The same goes for a file that another program still has open at that time.

        A conversation that no save has kept yet is only in memory: its records go, and that counts.

        Args:
            project: Open project folder, or `None` when no project is open.
            thread_id: Conversation id to delete.

        Returns:
            `True` when the conversation was deleted, `False` when there is none with this id.

        Raises:
            AssistantError: If it is open, still being saved, or its file cannot be deleted.
        """
        deadline = time.monotonic() + DELETE_SAVE_WAIT
        if not self._saving.acquire(thread_id, DELETE_SAVE_WAIT):
            log.warning("assistant past thread delete refused: a save of it is still running")
            raise AssistantError("this conversation is still being saved; try again")
        try:
            with self._lock:
                if self._thread_id == thread_id and self._state in ("starting", "ready", "busy"):
                    raise AssistantError("this thread is open; stop the agent or start a new thread first")
            if project is None or self.history is None:
                return False
            had_file = self._delete_file(self.history, project, thread_id, deadline)
            # Only now: what is in memory stays when the file does.
            if not self._drop_pending_thread(project, thread_id) and not had_file:
                return False
        finally:
            self._saving.release(thread_id)
        log.info("assistant past thread deleted")
        return True

    @staticmethod
    def _delete_file(history: ThreadStore, project: Path, thread_id: str, deadline: float) -> bool:
        """Delete the conversation's file, trying until `deadline` while Windows refuses it; False: no file.

        Raises `AssistantError` in plain words, without the path that the system's own message has.
        """
        try:
            return retry_refused(deadline, lambda: history.delete(project, thread_id))
        except OSError as e:
            log.warning("assistant past thread delete refused: its file stays (%s)", logs.describe_error(e))
            logs.log_error_detail(log, e)
            if getattr(e, "winerror", None) in FILE_IN_USE:
                raise AssistantError(
                    "another program is using this conversation's file, so it was not deleted; "
                    "close that program or try again in a moment"
                ) from e
            raise AssistantError("this conversation's file could not be deleted; try again") from e

    def _drop_pending_thread(self, project: Path, thread_id: str) -> bool:
        """Under the conversation's `_saving`: drop kept and retiring records for `(project, thread_id)`.

        Returns whether there was any.
        """
        with self._lock:
            rec_snap = [(inst, rec) for inst, rec in self._unsaved_records.items() if rec.id == thread_id]
            retiring_snap = [
                (t, t.record) for t in self._retiring if t.record is not None and t.record.id == thread_id
            ] + [
                (c.thread, c.thread.record)
                for c in self._cleanups.values()
                if c.thread.record is not None and c.thread.record.id == thread_id
            ]
        drop_records = [inst for inst, rec in rec_snap if _same_project(Path(rec.project), project)]
        drop_threads = [t for t, rec in retiring_snap if _same_project(Path(rec.project), project)]
        if not drop_records and not drop_threads:
            return False
        with self._lock:
            for inst in drop_records:
                rec = self._unsaved_records.get(inst)
                if rec is not None and rec.id == thread_id:
                    self._unsaved_records.pop(inst, None)
                    self._unsaved.pop(inst, None)
            for t in drop_threads:
                if t.record is not None and t.record.id == thread_id:
                    t.record = None
                    self._unsaved.pop(t.instance, None)
        log.info("assistant history: cancelled pending late save(s) for deleted conversation")
        return True

    def _write_record(self, thread: AssistantThread, record: ThreadRecord, messages: int) -> bool:
        """Under the conversation's `_saving`: write `record` to its project's history; False if that failed.

        `messages` is the thread's count when `record` was taken. The unsaved mark is cleared only when
        no message came since and the project is still in the folder written to: else the user's last
        words are in no file there yet, and the save that brings them may fail.

        Never raises: the message was accepted, whatever happens to its file.
        """
        if self.history is None:
            return False
        try:
            self.history.save(Path(record.project), record)
        except Exception as e:  # no path or text in the log
            log.warning(
                "assistant thread %d: conversation not saved (%s)", thread.instance, logs.describe_error(e)
            )
            return False
        with self._lock:
            if thread.messages == messages and self._unsaved.get(thread.instance) == Path(record.project):
                self._unsaved.pop(thread.instance)
        return True

    def holds_unsaved(self, folder: Path) -> bool:
        """Return whether a message the user sent in the project is in no conversation file yet.

        True from the moment a message is accepted until a save succeeds, also after its thread ended
        and when the project was closed and opened again. A folder that cannot be compared counts too.

        Args:
            folder: Project folder to check.

        Returns:
            `True` while the project holds a message that exists only in memory.
        """
        with self._lock:
            unsaved = set(self._unsaved.values()) | {Path(r.project) for r in self._unsaved_records.values()}
        if not unsaved:
            return False
        try:
            key = project_key(folder)
            return any(project_key(project) == key for project in unsaved)
        except OSError as e:
            log.warning("assistant: could not compare project folders (%s); keeping", logs.describe_error(e))
            return True

    @staticmethod
    async def _settle_updates() -> None:
        """Lets the agent's last `session/update` notifications land before the turn is closed.

        The ACP connection handles each notification in its own task but resolves a request's
        response directly, so the prompt result can arrive while the turn's final message chunks are
        still queued. Those tasks were all created before the response was read (the connection
        reads in order), so waiting for them keeps the reply in one message and the state `busy`
        until it is complete.
        """
        pending = [t for t in asyncio.all_tasks() if t.get_name() == NOTIFICATION_TASK and not t.done()]
        if pending:
            await asyncio.wait(pending, timeout=UPDATE_SETTLE_TIMEOUT)

    @staticmethod
    async def _race(work: Any, exited: asyncio.Task[int], timeout: float | None) -> Any:
        """Awaits `work`, failing when the agent process exits first."""
        task = asyncio.ensure_future(work)
        done, _ = await asyncio.wait({task, exited}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            if task.exception() is not None:
                # A dead agent first shows up as a closed connection: report the exit instead.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(exited), timeout=2)
                if exited.done():
                    raise AssistantError(f"the agent exited (code {exited.result()})")
            return task.result()
        task.cancel()
        if exited in done:
            raise AssistantError(f"the agent exited (code {exited.result()})")
        raise AssistantError("the agent did not answer in time")

    async def _drain(
        self, stream: asyncio.StreamReader | None, source: str, closing: asyncio.Event | None = None
    ) -> None:
        """Read the agent's stderr to its end, keeping and logging its lines (nothing once `closing`).

        A line over the stream's limit is dropped piece by piece as it comes and noted once, by its length,
        when it ends: the agent must never block on a pipe that nobody reads.
        """
        if stream is None:
            return

        def keep(text: str) -> None:
            if closing is not None and closing.is_set():
                return
            # The tail becomes the "Agent stopped" notice, which the thread keeps: redacted (and
            # unparseable lines as notes) as it is kept, like every child tail.
            logs.keep_child_line(self._stderr, text)
            logs.log_child_line(log, source, text)

        dropped, last = 0, b""  # bytes of the present line, when it is too long, and the end of them
        ended = False
        while not ended:
            try:
                line = await stream.readuntil(b"\n")
            except asyncio.LimitOverrunError as e:
                piece = await stream.readexactly(e.consumed)  # in the buffer already
                dropped, last = dropped + len(piece), piece[-1:]
                continue
            except asyncio.IncompleteReadError as e:
                line, ended = e.partial, True
            if dropped:
                size = dropped + len(line) - len(last + line) + len((last + line).rstrip(b"\r\n"))
                keep(f"(a line of {size} bytes, not logged)")
                dropped = 0
            elif line:
                keep(line.decode("utf-8", "replace").rstrip())

    # -------------------------------------------------------------- agent → client

    def _on_update(self, thread: AssistantThread, update: Any) -> None:
        with self._lock:
            if not self._owns(thread):
                return  # a retired thread's output never reaches the current view
            if thread.turn is not None:
                thread.turn.update()
            if thread.loading:
                return  # the replay of a loaded session: the transcript already holds it
            self._apply_update(thread, update)

    def _apply_update(self, thread: AssistantThread, update: Any) -> None:
        if isinstance(update, AgentMessageChunk | AgentThoughtChunk):
            text = getattr(update.content, "text", None)
            if not isinstance(text, str):
                return
            kind: EntryKind = "agent" if isinstance(update, AgentMessageChunk) else "thought"
            current = self._get(self._open_stream) if self._open_stream else None
            if current is not None and current.kind == kind:
                self._put(current.model_copy(update={"text": current.text + text}), thread)
            else:
                self._open_stream = self._new(kind, thread, text=text).id
        elif isinstance(update, ToolCallStart):
            self._open_stream = None
            self._put(
                AssistantEntry(
                    id=f"tool-{update.tool_call_id}",
                    kind="tool",
                    title=update.title,
                    status=update.status or "pending",
                    detail=_short(update.raw_input),
                ),
                thread,
            )
        elif isinstance(update, ToolCallProgress):
            entry = self._get(f"tool-{update.tool_call_id}")
            if entry is None:
                entry = AssistantEntry(
                    id=f"tool-{update.tool_call_id}", kind="tool", title=update.title or "tool"
                )
            changes: dict[str, Any] = {}
            if update.title:
                changes["title"] = update.title
            if update.status:
                changes["status"] = update.status
            output = _content_text(update.content) or (_short(update.raw_output) if update.raw_output else "")
            if output:
                changes["detail"] = _short(output)
            self._put(entry.model_copy(update=changes), thread)
        elif isinstance(update, AgentPlanUpdate):
            lines = [f"[{e.status}] {e.content}" for e in update.entries]
            current = self._get(self._plan_id) if self._plan_id else None
            if current is not None:
                self._put(current.model_copy(update={"text": "\n".join(lines)}), thread)
            else:
                self._plan_id = self._new("plan", thread, text="\n".join(lines)).id
        elif isinstance(update, SessionUpdateNotice):
            self._new("notice", thread, title=update.title or "", text=update.description or "")
        elif isinstance(update, ConfigOptionUpdate):
            self._set_options(update.config_options, thread)
        elif isinstance(update, UsageUpdate):
            self._usage = ContextUsage(used=update.used, size=update.size)
            self._set_state(self._state, self._message, thread=thread)

    def _finish_open_tools(self, thread: AssistantThread, cancelled: bool) -> None:
        with self._lock:
            if not self._owns(thread):
                return
            for e in list(self._entries):
                if e.kind == "tool" and e.status in ("pending", "in_progress"):
                    self._put(e.model_copy(update={"status": "failed" if cancelled else "completed"}), thread)

    async def _on_permission(
        self, thread: AssistantThread, tool_call: ToolCallUpdate, options: list[PermissionOption]
    ) -> RequestPermissionResponse:
        title = tool_call.title or tool_call.name or "tool"
        allow = permission_option(options, True)
        with self._lock:
            retired = not self._owns(thread)
        if retired:
            # A stopped or retired thread asks nobody: its requests are refused.
            return permission_response(permission_option(options, False))
        if thread.turn is not None:
            thread.turn.update()
        action = permission_action(tool_call, allow)
        if action == "refuse":
            # The user answers the agent's requests one at a time (`decide`), so an agent that offers no
            # one-time approval cannot be allowed: its "always" options would outlast the user's answer.
            self._new(
                "notice",
                thread,
                title=f"Not run: {title}",
                text="The agent offered no way to allow this request just once, so it was refused.",
            )
            return permission_response(permission_option(options, False))
        if action == "allow":
            # The app's own tools ask the user themselves when they change something (grants).
            decision: bool | None = True
        else:
            decision, _ = await self._ask(thread, "agent", title, _approval_detail(tool_call.raw_input))
        with self._lock:
            if not self._owns(thread):
                log.info("assistant permission withdrawn before delivery")
                decision = None
            return permission_response(permission_option(options, decision))

    async def _ask(
        self,
        thread: AssistantThread,
        source: Literal["agent", "app"],
        title: str,
        detail: str,
        external: bool = False,
        *,
        workflow_approval: WorkflowApprovalView | None = None,
        writes: str = "",
        card: ToolCard | None = None,
    ) -> tuple[bool | None, bool]:
        """Waits for the user's answer: (allowed, or None when cancelled or outdated; "Always allow").

        `card` is what allowing it does, for a tool of the app.

        The approval belongs to `thread`: one retired meanwhile (or already) is answered None, and its
        card is never written into a later thread's transcript.
        """
        loop = asyncio.get_running_loop()
        with self._lock:
            if not self._owns(thread):
                return None, False
            if thread.loop is None:
                thread.loop = loop
            entry = self._new(
                "approval",
                thread,
                title=title,
                detail=detail,
                status="pending",
                source=source,
                external=external,
                workflow_approval=workflow_approval,
                writes=writes,
            )
            if card is not None:
                thread.cards[entry.id] = card
            future: asyncio.Future[bool | None] = loop.create_future()
            thread.pending[entry.id] = future
        try:
            decision = await future
        finally:
            with self._lock:
                thread.pending.pop(entry.id, None)
                thread.cards.pop(entry.id, None)
        with self._lock:
            if not self._owns(thread):
                return None, False
            always = decision is True and entry.id in self._always
            self._always.discard(entry.id)
            if card is not None and card.outcome is _OUTDATED:
                status = "outdated"
            elif decision is None:
                status = "cancelled"
            else:
                status = ("always" if always else "allowed") if decision else "denied"
            current = self._get(entry.id) or entry
            self._put(current.model_copy(update={"status": status}), thread)
            return decision, always

    def _resolve_pending(self, thread: AssistantThread, value: bool | None) -> None:
        """Answer every pending approval of `thread` (on its event loop); no later answer finds it."""
        futures = list(thread.pending.values())
        thread.pending.clear()
        for future in futures:
            _on_loop(thread.loop, _settle_future, future, value)
