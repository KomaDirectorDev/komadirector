"""Optional generic workflow-editing plugin interface.

Plugins that are backed by an editable node-graph workflow pack implement `WorkflowEditable` so the
core can read packs, search available nodes, validate/stage edits, apply/create/revert project-local
packs, and run pre-execution safety checks without knowing anything about a specific backend
(`AGENTS.md` Principle 1).

Additive to contract v2 (no `CONTRACT_VERSION` bump). Remote plugins advertise
`WIRE_CAPABILITY_WORKFLOW_EDIT` in `wireCapabilities` on `GET /describe`.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, JsonValue
from pydantic.alias_generators import to_camel

from .contract import ModelLicence

WIRE_CAPABILITY_WORKFLOW_EDIT = "workflow_edit"
"""Additive wire capability advertised in `GET /describe` (`wireCapabilities`) when a remote plugin
supports the workflow-editing endpoints."""

WIRE_CAPABILITY_WORKFLOW_CONDITIONAL_WRITE = "workflow_conditional_write"
"""Additive wire capability: the remote compares the expected base with the live pack and writes in
one step under its own mutation lock (across all its clients), binds each write to the caller's
operation key, replays a repeated key and answers `POST /workflow/operations/{key}/resolve`. The core
edits a remote workflow only when the remote advertises it; without it the pack stays readable and
its jobs run ()."""

WORKFLOW_WRITE_BUDGET_SEC = 5.0
"""Wall-clock budget of one mutating remote workflow call: connection, transfer and parsing of the
answer (). Past it the transport is closed and the outcome is unknown."""


class WorkflowEditError(ValueError):
    """A workflow-editing operation failed validation or could not be completed.

    Raised before the write reached the pack (a confirmed refusal): nothing changed, so the caller may
    try the same approved edit again.
    """


class WorkflowBaseChangedError(WorkflowEditError):
    """The pack is no longer the base the edit was validated against (or a new pack's id is taken).

    A confirmed refusal by the store that holds the pack, made under its own lock: nothing changed.
    Validate the edit again against the current pack.
    """


class WorkflowOutcomeUnknownError(RuntimeError):
    """A mutating workflow call was sent and its outcome is unknown (timeout, lost or malformed reply).

    The write may have happened. The core spends the approval, drops the proposal and fences further
    writes to that pack until the remote confirms what happened (`resolve_workflow_operation`).
    """


class WorkflowTargetFencedError(WorkflowEditError):
    """Writes to a pack are held until an earlier uncertain write is reconciled.

    The hold follows an unknown outcome, or a failed refresh after a committed write. Reads and jobs
    still work. Nothing was sent.
    """


class _WorkflowModel(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        json_schema_serialization_defaults_required=True,
        extra="forbid",
    )


NodeSafetyTier = Literal["builtin", "custom", "blocked", "missing"]
PackOriginKind = Literal["bundled", "user", "project", "remote"]


class WorkflowNodeSafety(_WorkflowModel):
    class_type: str
    tier: NodeSafetyTier
    python_module: str | None = None
    package: str | None = None
    reason: str = ""


class WorkflowSafetyReport(_WorkflowModel):
    """Pre-run safety check of a workflow pack (blocked nodes refused, custom nodes warned)."""

    ok: bool = Field(description="False when any node is blocked by safety policy")
    live_checked: bool = False
    live_skipped_reason: str | None = None
    workflow_hash: str
    mapping_hash: str
    blocked_nodes: list[WorkflowNodeSafety] = Field(default_factory=list)
    custom_nodes: list[WorkflowNodeSafety] = Field(default_factory=list)
    node_count: int = 0
    models: list[dict[str, JsonValue]] = Field(default_factory=list)
    model_licence: ModelLicence = Field(default_factory=lambda: ModelLicence(status="unknown"))
    summary: str = ""
    contents: list[str] = Field(
        default_factory=list,
        description="Everything in the pack as plain-language lines, for the user who confirms it",
    )


class WorkflowRevisionSummary(_WorkflowModel):
    id: str
    parent: str | None = None
    created_at: str
    workflow_hash: str
    mapping_hash: str
    note: str = ""


class WorkflowPackRead(_WorkflowModel):
    plugin_id: str
    role: str
    origin: PackOriginKind
    workflow: dict[str, JsonValue]
    mapping: dict[str, JsonValue]
    workflow_hash: str
    mapping_hash: str
    revision: str | None = None
    revisions: list[WorkflowRevisionSummary] = Field(default_factory=list)


class WorkflowValidationIssue(_WorkflowModel):
    severity: Literal["error", "warning"]
    code: str
    message: str
    node_id: str | None = None
    class_type: str | None = None
    input: str | None = None
    value: JsonValue = None
    available_count: int | None = None
    suggestions: list[str] = Field(default_factory=list)


class WorkflowDiffChange(_WorkflowModel):
    section: str
    action: str
    subject: str
    text: str
    before: JsonValue = None
    after: JsonValue = None


class WorkflowDiffView(_WorkflowModel):
    summary: str = "No changes"
    lines: list[str] = Field(default_factory=list)
    changes: list[WorkflowDiffChange] = Field(default_factory=list)
    changes_models: bool = False


class WorkflowValidationResult(_WorkflowModel):
    ok: bool
    live_checked: bool
    live_skipped_reason: str | None = None
    uses_only_builtin_nodes: bool
    adds_unknown_licence_model: bool = False
    model_licence: ModelLicence = Field(default_factory=lambda: ModelLicence(status="unknown"))
    nodes: list[WorkflowNodeSafety] = Field(default_factory=list)
    issues: list[WorkflowValidationIssue] = Field(default_factory=list)
    diff: WorkflowDiffView = Field(default_factory=WorkflowDiffView)
    workflow: dict[str, JsonValue] = Field(default_factory=dict)
    mapping: dict[str, JsonValue] = Field(default_factory=dict)
    workflow_hash: str = ""
    mapping_hash: str = ""
    before_workflow_hash: str | None = None
    before_mapping_hash: str | None = None


class WorkflowNodeSearchResult(_WorkflowModel):
    total: int
    offset: int
    limit: int
    next_offset: int | None = None
    items: list[dict[str, JsonValue]] = Field(default_factory=list)


class WorkflowWriteResult(_WorkflowModel):
    """What a committed workflow write did.

    Normalize during validation: the answer to an Apply or Create must name exactly the hashes the
    validation returned, or leave them out (then nothing is trusted); any other hash is an unknown outcome
    and the pack is fenced.
    """

    plugin_id: str
    revision: str | None = None
    deactivated: bool = False
    before_workflow_hash: str | None = None
    after_workflow_hash: str | None = None
    before_mapping_hash: str | None = None
    after_mapping_hash: str | None = None
    workflow_snapshot: str | None = None
    mapping_snapshot: str | None = None
    refresh_error: str | None = Field(
        default=None,
        description=(
            "Set by the core when the write committed but reloading the pack afterwards failed: the "
            "pack keeps running its last loaded version, and further edits wait until the workflow file "
            "is repaired and the project is opened again"
        ),
    )


class WorkflowBase(_WorkflowModel):
    """The pack a conditional write expects to find: its hashes, or no pack at all (`absent`)."""

    workflow_hash: str | None = None
    mapping_hash: str | None = None
    absent: bool = False

    def matches(self, workflow_hash: str | None, mapping_hash: str | None) -> bool:
        """Whether a live pack with these hashes (None, None: no pack) is the expected base."""
        if self.absent:
            return workflow_hash is None and mapping_hash is None
        return (
            workflow_hash is not None
            and workflow_hash == self.workflow_hash
            and mapping_hash == self.mapping_hash
        )


WorkflowOperationStatus = Literal["committed", "not_applied"]


class WorkflowOperationOutcome(_WorkflowModel):
    """The authoritative outcome of a keyed write (`resolve_workflow_operation`).

    `committed` carries the write's result. `not_applied` means the write never took effect and the
    key is now fenced, so a copy of the request that arrives late is refused.
    """

    status: WorkflowOperationStatus
    result: WorkflowWriteResult | None = None


@runtime_checkable
class WorkflowEditable(Protocol):
    """Optional protocol implemented by plugins whose workflow graph can be inspected and edited."""

    def read_workflow_pack(self, project_folder: Path | None = None) -> WorkflowPackRead: ...

    def list_workflow_nodes(
        self,
        *,
        query: str = "",
        category: str = "",
        input_type: str = "",
        output_type: str = "",
        tiers: Sequence[str] | None = None,
        offset: int = 0,
        limit: int = 20,
        include_choices_for: Sequence[str] = (),
    ) -> WorkflowNodeSearchResult: ...

    def validate_workflow_edit(
        self,
        *,
        workflow: dict[str, Any] | None = None,
        mapping: dict[str, Any] | None = None,
        ops: Sequence[dict[str, Any]] | None = None,
        new_pack: bool = False,
    ) -> WorkflowValidationResult: ...

    def apply_workflow_edit(
        self,
        project_folder: Path | None,
        workflow: dict[str, Any],
        mapping: dict[str, Any],
        *,
        diff: dict[str, Any] | None = None,
        note: str = "",
    ) -> WorkflowWriteResult: ...

    def create_workflow_pack(
        self,
        project_folder: Path | None,
        pack_id: str,
        role: str,
        workflow: dict[str, Any],
        mapping: dict[str, Any],
        *,
        base_plugin_id: str | None = None,
        diff: dict[str, Any] | None = None,
        note: str = "",
    ) -> WorkflowWriteResult: ...

    def revert_workflow_pack(
        self,
        project_folder: Path | None,
        revision_id: str | None = None,
    ) -> WorkflowWriteResult: ...

    def check_workflow_safety(self) -> WorkflowSafetyReport: ...


def is_workflow_editable(plugin: object) -> bool:
    """Whether `plugin` supports the optional workflow-editing interface right now."""
    supports = getattr(plugin, "supports_workflow_edit", None)
    if callable(supports):
        return bool(supports())
    return isinstance(plugin, WorkflowEditable)


@runtime_checkable
class ConditionalWorkflowWriter(Protocol):
    """Optional: a `WorkflowEditable` whose writes compare an expected base atomically.

    Its `apply_workflow_edit`, `create_workflow_pack` and `revert_workflow_pack` then accept two more
    keyword arguments: `expected` (`WorkflowBase`), compared with the live pack under the store's own
    lock (`WorkflowBaseChangedError` when it differs, before anything is written), and
    `operation_key`, a key the caller made for this one logical write. A remote provider binds the key
    to the request, replays it, and resolves it (`resolve_workflow_operation`); `workflow_target`
    names the store the pack lives in (a remote URL), or None for packs in the project folder, whose
    writes always have a confirmed outcome.

    Normalize during validation: the answer to an Apply or Create must name exactly the hashes the
    validation returned, or leave them out (then nothing is trusted); any other hash is an unknown outcome
    and the pack is fenced.
    """

    def supports_conditional_workflow_write(self) -> bool:
        """Whether this instance compares and writes atomically (a remote negotiates it)."""
        ...

    def workflow_target(self) -> str | None:
        """The remote store the pack lives in, or None for packs in the project folder."""
        ...

    def resolve_workflow_operation(self, operation_key: str) -> WorkflowOperationOutcome:
        """Ask the store whether the write keyed `operation_key` committed, without writing."""
        ...


def supports_conditional_write(plugin: object) -> bool:
    """Whether the core may edit `plugin`'s workflow: it compares and writes atomically (opt-in)."""
    supports = getattr(plugin, "supports_conditional_workflow_write", None)
    return callable(supports) and bool(supports()) and is_workflow_editable(plugin)


def workflow_target(plugin: object) -> str | None:
    """The remote store `plugin`'s pack lives in (None: the project folder or the plugin itself)."""
    target = getattr(plugin, "workflow_target", None)
    return target() if callable(target) else None
