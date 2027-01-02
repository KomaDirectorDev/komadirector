"""Request and response schemas for the local API."""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator
from pydantic.alias_generators import to_camel

from .. import connections as conn
from .. import logs
from .. import plugins as pl
from ..assistant.grants import MAX_ARGS_CHARS
from ..assistant.history import ThreadSummary
from ..assistant.mentions import MAX_MENTIONS, AssistantMention
from ..assistant.permissions import PermissionMode
from ..assistant.records import AssistantRecord
from ..assistant.service import MAX_IMAGES, AssistantEntry
from ..evaluations import CandidateEvaluation
from ..jobs import JobState, Stage
from ..project.history import StepKind
from ..project.model import (
    Cut,
    FocusPoint,
    GapTransition,
    Page,
    PairNote,
    Project,
    RelPath,
    TimelineField,
)
from ..project.store import PromptField
from ..runs import RunRecord


class _Body(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        json_schema_serialization_defaults_required=True,
        extra="forbid",
    )


class Health(_Body):
    """The core's health: version, readiness and the open project opening (`none` without one)."""

    status: str = "ok"
    version: str
    api_version: str
    project_open: bool
    opening: str = Field(
        description="The open project's opening, or `none` (docs/design/project-opening.md): a snapshot for "
        "the project warning; `GET /project` is the authoritative read"
    )


class PromptWriteView(_Body):
    """The last write of one prompt field of a gap in this opening."""

    after: str
    before: str
    field: PromptField
    write_id: str | None = Field(description="The `writeId` of the request that wrote it; null: it gave none")
    by: str | None = Field(
        description="Who wrote it, as the request said: a plugin, or null for the user or when not known"
    )
    revision: int = Field(description="The project revision this write made")


class CutStepView(_Body):
    """The change of the cuts that Undo takes back next, or that Redo makes again next."""

    step: str = Field(description="Names the step in `POST /cuts/undo` or `/cuts/redo`")
    kind: StepKind = Field(description="`remove`: cuts were removed; `order`: their order was changed")
    cuts: list[str] = Field(description="The removed cuts; empty for a change of the order")
    blocked: str | None = Field(
        description="Why it cannot run now, for the user: a later change is in the way, or newer work would "
        "be lost. null: it can run"
    )


class ProjectView(_Body):
    """The open project as the API returns it, with its opening and revision."""

    folder: str
    project: Project
    untitled: bool = Field(
        description="An untitled project in the app data folder: not in Recent, closing discards it, "
        "Save as gives it a place",
    )
    has_content: bool = Field(
        description="The project holds work of the user's: any cut but an untouched blank one, an "
        "imported page even before it is split, a key, an edited timeline item, changed settings, "
        "or a non-empty assistant conversation. Closing an untitled project with content asks first; "
        "switching away keeps it"
    )
    active_gaps: list[tuple[str, str]] = Field(
        description="(after, before) pairs of active gaps, in cut order"
    )
    timeline_out_of_date: bool = Field(
        description="A build would change the timeline's items or their order, a transition, or the place "
        "of a key. Nothing else is compared: a cut image of another shape is not noticed. Also true when "
        "a project with cuts has no timeline yet. It follows from the project as it is, so taking a "
        "change back ends it. Author edits never make it out of date"
    )
    cut_soft_limit: int = Field(
        description="Cuts per project above which the UI warns after an import: a soft limit, "
        "adding cuts is never refused"
    )
    opening: str = Field(
        description="Names this opening of the project (docs/design/project-opening.md): the core "
        "mints a new one on every New, Create, Open (also of the same folder) and launch; Save as keeps "
        "it. Send it as the X-Project-Opening header with a change so that one delayed past a project "
        "switch or reopen is refused (409 ProjectChangedError) instead of changing the project open by then"
    )
    session: str = Field(
        description="The same value as `opening`, under its older name; `X-Project-Session` is "
        "accepted as an alias of `X-Project-Opening`"
    )
    revision: int = Field(
        description="Saves of the project in this opening, counting on across Save as. Send it as the "
        "X-Project-Revision header to refuse an edit when the project was saved since (409 "
        "ProjectChangedError)"
    )
    job_scope: str = Field(
        description="The same value as `opening`, under its name for the job list. `GET /jobs` lists "
        "only jobs whose `jobScope` matches; a client drops job events of another opening",
    )
    prompt_writes: list[PromptWriteView] = Field(
        description="The last write of each prompt field written in this opening, for the gaps the project "
        "has: a client that lost the answer to its write finds its `writeId` here. In memory only; Save "
        "as keeps it"
    )
    cut_work: dict[str, str] = Field(
        description="By cut id, a marker of the saved work that would go away with the cut: the gaps "
        "beside it with all that is in them, their keys, and edited timeline items. It changes with that "
        "work; a cut without any is left out. Send it as `workWas` when splits are applied"
    )
    undo: CutStepView | None = Field(
        description="The last removal or change of the order of the cuts that is not undone; null: none. "
        "In memory only: Save as keeps the steps; Close, another Open and a restart end them"
    )
    redo: CutStepView | None = Field(description="The last undone step, until a new one is made; null: none")


class DroppedTimelineEdit(_Body):
    ref: str
    edited: list[TimelineField]


class UntitledCreateView(ProjectView):
    """The untitled project New opened, with a warning if the previous one could not be discarded."""

    warning: str | None = Field(
        default=None,
        description="Set when the user chose Don't save for the previous untitled project, "
        "but its folder could not be moved away (for example, a file in it was held open): "
        "the previous project stays in the list of kept projects.",
    )


class SaveAsView(ProjectView):
    """The project Save as opened, with any problem met after it was saved."""

    warning: str | None = Field(
        default=None,
        description="Set when the project was saved but a post-commit step failed (for example, "
        "marking the original untitled folder as saved); names each one. The save itself succeeded.",
    )
    unsaved_results: int = Field(
        0,
        description="How many of the jobs named in `cancelJobs` ended with results that could not be saved "
        "(`saveError`). They are only in the running app, so do not close it: `POST /jobs/{id}/save` "
        "tries again",
    )


class TimelineBuildView(ProjectView):
    """The project after a build of its timeline, with the author edits that the build could not keep."""

    dropped_edits: list[DroppedTimelineEdit] = Field(
        description="Author edits (FR-14) that the rebuild could not keep, by item: the item is no longer "
        "shown, or the keys of its gap give it another duration"
    )


class FolderRequest(_Body):
    folder: str


class UntitledCreateRequest(_Body):
    """Request body for creating a new untitled project."""

    discard_previous: bool = Field(
        False,
        description="When true and the previously open project is an untitled project, discard it even "
        "if it has content (used when the user chooses Don't save before New).",
    )


class SaveAsRequest(_Body):
    """Where the open untitled project is saved, and the jobs that may be cancelled for it."""

    folder: str = Field(
        description="The open untitled project's folder (a guard against saving another project)"
    )
    target: str = Field(description="Absolute path of the new project folder: empty or not existing")
    cancel_jobs: list[str] = Field(
        default_factory=list,
        description="Ids of the jobs the user confirmed cancelling. They are cancelled and waited "
        "for before the save; one that ended meanwhile is ignored. An unfinished job that is not named "
        "answers 409 `JobsNotConfirmedError` and nothing is cancelled. Without ids any unfinished job "
        "refuses the save (409)",
    )


class TimelineItemEditRequest(_Body):
    """Change properties of one timeline item (FR-14). Unset fields stay as they are."""

    folder: str
    ref: str = Field(description="The item's ref; refused (409) if the item at that index is another one")
    duration_frames: int | None = Field(None, gt=0)
    motion: str | None = Field(None, min_length=1, description="Camera motion preset, e.g. static, zoom_in")
    focus: FocusPoint | None = Field(
        None, description="[x, y] fractions of the shown image the motion centres on; reset it to centre"
    )
    transition: str | None = Field(None, min_length=1, description="How the item starts: cut, fade, ...")
    fit: pl.ClipFit | None = Field(None, description="Clip items: contain (letterbox) or cover (crop)")
    retime: pl.ClipRetime | None = Field(
        None, description="Clip items: stretch over the duration, or hold the last frame"
    )
    reset: list[TimelineField] = Field(
        default_factory=list, description="Properties to restore to their automatic values"
    )


class ImportRequest(_Body):
    """Exactly one of `files`, `folder`, `zip`."""

    files: list[str] | None = None
    folder: str | None = None
    zip: str | None = None
    index: int | None = None


class OrderRequest(_Body):
    order: list[str]


class MoveRequest(_Body):
    ids: list[str]
    index: int


class IdsRequest(_Body):
    ids: list[str]


class CutStepRequest(_Body):
    """Undo or redo one step of the cuts."""

    step: str = Field(
        description="The `step` of the project view's `undo` or `redo`; refused (409) once another is next"
    )


class CutsResult(_Body):
    cuts: list[Cut]
    project: ProjectView


class SkippedFile(_Body):
    """A file an import left out."""

    name: str = Field(description="The file's name, or its path inside a zip")
    reason: str = Field(
        description="Why it was left out, for the user: 'not an image', 'unsupported image format', ..."
    )


class ImportResult(CutsResult):
    """An import's answer: the readable images are imported, the rest are listed in `skipped`."""

    skipped: list[SkippedFile] = Field(
        default_factory=list,
        description="Files left out, in the order they were found; the import still worked",
    )
    replaced_blank: bool = Field(
        default=False, description="The import replaced the new project's untouched blank cut"
    )


class UndoImportRequest(_Body):
    """Take back an import. Send the import's answer `revision` as the X-Project-Revision header, so
    that the core refuses (409) once the project has changed since."""

    ids: list[str] = Field(description="The cuts the import added")
    restore_blank: bool = Field(default=False, description="Bring the blank cut back: the import replaced it")


class StoryboardImportRequest(_Body):
    """Import a pipeline `storyboard.json` (file or folder) and its in-between plan (FR-5)."""

    storyboard: str
    plan: str | None = None
    """The `inbetween_plan.json`; by default the one next to the storyboard, if any."""
    with_plan: bool = True
    """False: import the storyboard alone, even if a plan sits next to it."""
    images_root: str | None = None
    """The folder panel `src` paths are relative to (the tool's `renderer/public`); found by default."""


class StoryboardImportResult(_Body):
    job_id: str
    cuts: list[Cut]
    panel_cuts: dict[str, str]
    """Panel id -> new cut id."""
    prompts: int
    """Gaps that received a prompt from the plan."""
    storyboard: str
    plan: str | None
    images_root: str | None
    settings_applied: bool
    notes: list[str]
    """What was not carried over, or was adjusted."""
    project: ProjectView


class PageImportRequest(_Body):
    path: str


class PageResult(_Body):
    page: Page
    project: ProjectView


class PageSplitsFromRunRequest(_Body):
    run_id: str
    apply: bool = True


class PageSplitRef(_Body):
    """One saved split of a page as sent in `PageSplitsRequest.was`."""

    polygon: list[list[float]] = Field(min_length=3)
    cut_id: str | None = None


class CutRef(_Body):
    """One cut as the client showed it, sent in `PageSplitsRequest.cutsWas`."""

    id: str
    preprocess: list[PreprocessStepInput] = Field(default_factory=list)


class PageSplitsRequest(_Body):
    """Edited split polygons to apply to a page, optionally naming what they were made from."""

    polygons: list[list[list[float]]]
    cut_ids: list[str | None] | None = None
    plugin: str | None = None
    run_id: str | None = None
    insert_index: int | None = None
    was: list[PageSplitRef] | None = Field(
        None,
        description="The page's saved splits this Apply was made from. When the page's saved splits "
        "differ from `was`, the core checks whether the page already holds the requested applied "
        "splits (a repeated Apply) and otherwise answers 409 `SplitsConflictError` without writing",
    )
    cuts_was: list[CutRef] | None = Field(
        None,
        description="The project's cuts, in their order, that this Apply was made from. When it would "
        "remove a cut whose preprocessing steps are others now, or remove cuts or change their order while "
        "that order is another one now, the core answers 409 `SplitsCutsConflictError` without writing",
    )
    work_was: dict[str, str] | None = Field(
        None,
        description="The `cutWork` of the project this Apply was made from. When the work that would go "
        "away with a removed cut is another one now, the core answers 409 `SplitsCutsConflictError` "
        "without writing; work on cuts that stay does not matter",
    )


class PageSplitsResult(_Body):
    page: Page
    cuts: list[Cut]
    project: ProjectView


class GapPromptRequest(_Body):
    """The prompt fields to write; one left out keeps its saved value."""

    text: str | None = None
    by: str | None = Field(
        None,
        description="Who wrote the given texts; null is the user. The project keeps it only for `text`, "
        "`promptWrites` for both",
    )
    negative: str | None = Field(None, description="The negative prompt")
    write_id: str | None = Field(
        None,
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9-]+$",
        description="A name the client makes up for this write; `promptWrites` returns it",
    )

    @model_validator(mode="after")
    def _check_something_to_write(self) -> GapPromptRequest:
        if self.text is None and self.negative is None:
            raise ValueError("give text or negative")
        return self


class GapIntentFields(_Body):
    """Some fields of a gap's intent; one left out is not part of the request."""

    description: str | None = None
    steps: list[pl.IntentStep] | None = Field(None, description="Given together with `keyIds`: one field")
    key_ids: list[str | None] | None = Field(None, description="The key of each of `steps`, or null")
    camera: str | None = None
    keep: list[str] | None = None
    avoid: list[str] | None = None

    @model_validator(mode="after")
    def _check_steps_with_keys(self) -> GapIntentFields:
        if (self.steps is None) != (self.key_ids is None):
            raise ValueError("give steps and keyIds together")
        return self

    def given(self) -> dict[str, Any]:
        """The fields in the request, by their name in the model."""
        return {name: value for name in type(self).model_fields if (value := getattr(self, name)) is not None}


class GapIntentRequest(_Body):
    """The whole intent (`intent`, `keyIds`), or only the `changes` with what each field `was`."""

    intent: pl.Intent | None = Field(None, description="Replaces the whole intent, whatever is saved")
    key_ids: list[str | None] = Field(default_factory=list, description="Used only with `intent`")
    changes: GapIntentFields | None = Field(
        None, description="The fields to write; the core keeps the other ones as it has them"
    )
    was: GapIntentFields | None = Field(
        None,
        description="The saved value each field of `changes` was changed from. When the core has neither "
        "that nor the new value, nothing is written: 409 `IntentConflictError`",
    )

    @model_validator(mode="after")
    def _check_one_form(self) -> GapIntentRequest:
        if self.changes is None and self.was is None:
            if self.intent is None:
                raise ValueError("give intent, or changes with was")
            return self
        if self.intent is not None or self.key_ids:
            raise ValueError("give intent or changes, not both")
        if self.changes is None or self.was is None:
            raise ValueError("give changes and was together")
        if not self.changes.given() or self.changes.given().keys() != self.was.given().keys():
            raise ValueError("was must have exactly the fields of changes, at least one")
        return self


class GapChosenRequest(_Body):
    chosen: list[RelPath]


class GapClipRequest(_Body):
    path: RelPath | None = Field(
        description="A clip output of a motion run of this gap, or null to remove the gap's clip"
    )


class GapUpscaledRequest(_Body):
    path: RelPath | None = Field(
        description="A clip output of an upscale run of this gap made from its clip, or null to drop the copy"
    )


class GapAcceptKeyRequest(_Body):
    path: RelPath
    time_frames: int | None = Field(
        None,
        ge=0,
        description="Offset of the key inside its parent gap, in frames; omitted places it in the middle",
    )
    key_id: str | None = None


class KeyTimeRequest(_Body):
    time_frames: int = Field(ge=0, description="Offset of the key inside its parent gap, in frames")


class GapRunRequest(_Body):
    run_id: str


class GapPairNoteRequest(_Body):
    project_folder: str
    note: PairNote | None


class GapClassRequest(_Body):
    gap_class: pl.GapClass | None = Field(
        description="The author's class for this gap; null clears it so a prompt plugin computes it again"
    )


class GapTransitionRequest(_Body):
    transition: GapTransition | None = Field(
        description="A plain transition that fills this gap on the timeline instead of generated frames; "
        "null plays the chosen frames again"
    )


class GapDurationRequest(_Body):
    folder: str
    duration_frames: int = Field(
        gt=0,
        description="Total length of the root gap on the timeline, in frames (docs/plan.md §7)",
    )


class GapEvaluationsView(_Body):
    evaluations: list[CandidateEvaluation]
    """Newest succeeded evaluation per candidate and evaluate plugin, oldest first (FR-13)."""


class GapCandidateRequest(_Body):
    path: RelPath


class CleanupPreviewRequest(_Body):
    project_folder: str
    keep: list[RelPath] = Field(default_factory=list)


class CleanupPreview(_Body):
    token: str
    count: int
    total_bytes: int


class CleanupRequest(_Body):
    token: str


class CleanupResult(_Body):
    removed_count: int
    failed_paths: list[RelPath]


class GapMaskView(_Body):
    path: str = Field(
        description="Project-relative path of the stored single-channel mask; pass it as `input.mask`"
    )


class KeptUntitledView(_Body):
    """An untitled project with unsaved work that is not open."""

    folder: str = Field(description="What `POST /project/open` takes; not meant to be shown")
    modified: float = Field(description="When it last changed, in seconds since the epoch")
    cuts: int


class KeptUntitledList(_Body):
    """The untitled projects the user can still go back to."""

    projects: list[KeptUntitledView] = Field(description="Last changed first")


class RecentProjectView(_Body):
    folder: str
    opened_at: str
    exists: bool = Field(description="Whether the folder still holds a project.json")


class DiagnosticLoggingView(_Body):
    """The diagnostic logging mode the core and the shell actually use (docs/logging.md)."""

    on: bool = Field(description="Whether raw outside text (plugin, agent and render output) is logged now")
    source: logs.DiagnosticSource = Field(
        description="`environment`: KOMADIRECTOR_LOG_DIAGNOSTIC decides and the `logging.diagnostic` setting"
        " has no effect; `setting`: the `logging.diagnostic` setting; `default`: neither is set (off)"
    )


class ModeReceiptView(_Body):
    mode: PermissionMode | None = Field(description="The mode chosen (null: cleared, which is manual)")
    revision: int | None = Field(
        description=(
            "The `modeRevision` this choice made, read where it was taken (null: accepted without "
            "change, such as a downgrade from a project session that is no longer open)"
        )
    )


class SettingsView(_Body):
    recent_projects: list[RecentProjectView]
    values: dict[str, JsonValue]
    diagnostic_logging: DiagnosticLoggingView = Field(
        description="The effective diagnostic logging mode, which an environment variable can override"
    )
    assistant_mode_revision: int = Field(
        0,
        description=(
            "The assistant's `modeRevision` when these settings were read: choosing auto or "
            "accept_edits as `assistant.mode` sends it as X-Assistant-Mode-Revision"
        ),
    )
    assistant_mode_receipt: ModeReceiptView | None = Field(
        None,
        description=(
            "Only in the answer to a write of `assistant.mode`: what this write did. "
            "`assistantModeRevision` and `values` are read later and may already show a newer choice "
            "made by someone else; continue a queued choice only from this receipt"
        ),
    )


class ConnectionValueView(_Body):
    env: str = Field(description="The environment variable plugins read this value from")
    value: str | None = Field(description="The value saved in connections.json, if any")
    effective: str | None = Field(
        description="What plugins use: the environment variable's value when `source` is `env`, else `value`"
    )
    source: conn.Source = Field(
        description="`env`: a real environment variable set when the core started wins (the field is locked)"
    )


class SecretStatusView(_Body):
    set: bool = Field(description="Whether plugins get a value; the value itself is never returned")
    source: conn.Source = Field(
        description="`env`: a real environment variable (locked); `stored`: handed over by the shell"
    )


class ConnectionsView(_Body):
    """Connection settings. Secrets appear only as their status, never as a value."""

    comfyui_url: ConnectionValueView
    comfyui_packs_dir: ConnectionValueView
    acp_agent_command: ConnectionValueView = Field(
        description="The custom ACP agent command (`prompt.acp-custom`): it runs a program on this computer"
    )
    secrets: dict[str, SecretStatusView] = Field(
        description="Status per secret name (GEMINI_API_KEY, KOMADIRECTOR_COMFYUI_TOKEN)"
    )


class ConnectionsUpdate(_Body):
    """Non-secret connection values. A field left out stays; null or an empty string clears it."""

    comfyui_url: str | None = Field(None, description="http:// or https:// URL of the ComfyUI server")
    comfyui_packs_dir: str | None = Field(None, description="An existing folder (absolute path)")
    acp_agent_command: str | None = Field(
        None, description="A JSON array of strings or one command line; it runs a program on this computer"
    )


RUNTIME_ENV_BODY: dict[str, Any] = {
    "required": True,
    "content": {
        "application/json": {
            "schema": {
                "title": "RuntimeEnv",
                "type": "object",
                "description": (
                    "Secrets handed over by the shell, held in memory only: a string sets one, null "
                    "removes it. Only the known secret names are accepted."
                ),
                "properties": {
                    name: {"anyOf": [{"type": "string"}, {"type": "null"}]} for name in conn.SECRET_NAMES
                },
                "additionalProperties": False,
            }
        }
    },
}


class MotionSizeView(_Body):
    width: int
    height: int


class MotionLimitsView(_Body):
    """What a motion plugin can make (`MotionLimits`)."""

    sizes: list[MotionSizeView] = Field(description="Native output sizes; empty: the size follows the input")
    min_frames: int
    max_frames: int | None
    fps: int | None = Field(description="Frame rate the model is made for, or null for any")


class PluginView(_Body):
    """A loaded plugin as the UI sees it: identity, role, capabilities and workflow-write state."""

    id: str
    version: str
    role: pl.Role
    capabilities: list[str] = Field(
        description="Sorted; the UI acts on knownCapabilities and ignores the rest"
    )
    source: pl.Source
    origin: str
    settings_schema: dict[str, JsonValue] = Field(
        description="JSON Schema of the settings; komadirector hints are under the `x-komadirector` key"
    )
    default_settings: dict[str, JsonValue] | None = Field(
        description="Settings with all defaults, or null when some setting has no default"
    )
    runner: str = Field(description="in_process | process | remote")
    resource: str
    loaded: bool | None = Field(description="For process plugins: whether its process is running")
    credentials: list[str] = Field(
        default_factory=list,
        description=(
            "For process plugins: names (never values) of the credentials its manifest lists in `secretEnv`"
            " and its process therefore receives; a name that is no known variable is left out"
        ),
    )
    unavailable_reason: str | None = Field(
        description=(
            "Why the plugin cannot run right now, else null: a process or remote plugin that cannot be"
            " reached, or an in-process plugin whose cached health check failed (a missing key, a stopped"
            " server)"
        )
    )
    motion_limits: MotionLimitsView | None = Field(
        None, description="Motion plugins: native sizes, frame range and frame rate, if declared"
    )
    model_licence: pl.ModelLicence = Field(description="The plugin's default model or service licence")
    workflow_editable: bool = Field(
        False, description="True when this plugin supports inspecting and editing its workflow graph"
    )
    overrides_base: bool = Field(
        False,
        description="True when a project-local workflow pack overrides a base plugin with the same id",
    )
    project_trusted: bool | None = Field(
        None,
        description=(
            "For project-local workflow packs: whether this pack's hashes are confirmed on this machine; "
            "null for non-project plugins"
        ),
    )
    workflow_writable: bool = Field(
        False,
        description=(
            "True when the core may edit this plugin's workflow: its writes compare the expected base "
            "atomically (conditional writes). A workflow-editable plugin without it can be read and run"
        ),
    )
    workflow_write_fenced: bool = Field(
        False,
        description=(
            "True while edits of this pack wait: an earlier write's outcome is unknown, or the pack did "
            "not reload after a committed write. Reads and jobs still work; editing resumes once the "
            "core confirms the outcome with the pack's store, or (for a project-folder pack) once the "
            "workflow file is repaired and the project is opened again"
        ),
    )


class TimelineModelLicence(_Body):
    plugin_id: str
    model: str | None
    licence: pl.ModelLicence


class PluginProblemView(_Body):
    source: pl.Source
    origin: str
    error: str


class PluginsView(_Body):
    contract_version: str
    known_capabilities: list[str]
    plugins: list[PluginView]
    problems: list[PluginProblemView] = Field(description="Plugins that failed to load, for the user to see")


class PluginHealthView(_Body):
    status: pl.HealthStatus
    message: str


class SettingsIssue(_Body):
    loc: list[str | int]
    message: str
    type: str


class SettingsCheck(_Body):
    ok: bool
    settings: dict[str, JsonValue] | None = Field(description="Normalised settings when ok")
    issues: list[SettingsIssue]


class JobRequest(_Body):
    plugin_id: str
    input: dict[str, JsonValue] = Field(
        description="Role input fields, named as in the contract (cut_a, ...); paths relative to the project"
    )
    settings: dict[str, JsonValue] = Field(default_factory=dict)
    seed: int | None = Field(
        None,
        ge=0,
        lt=2**32,
        description="Omit for a random seed (a new result); the seed used is always recorded",
    )
    use_cache: bool = Field(
        True, description="Reuse an earlier identical run's result instead of running again"
    )
    tag: str = Field("", max_length=200, description="Free text for the UI, e.g. the gap the job belongs to")
    gap: tuple[str, str] | None = Field(
        None,
        description=(
            "Optional (after, before) cut pair; when set, succeeded generate/motion runs attach to that gap, "
            "their run records carry the gap's class and engine choice (`route`), and a prompt run's "
            "`gap_class` becomes the gap's class unless the author set one"
        ),
    )
    suggested_plugin: str | None = Field(
        None,
        description="With `gap`: the plugin the UI suggested for the gap's class, recorded in the run record",
    )
    stage: Stage = Field(
        "final",
        description=(
            "`preview`: run with the plugin's preview settings (and `preview_settings`) instead of "
            "`settings`; it is not attached to the gap until kept, and `POST /jobs/{id}/finalize` "
            "runs the final with the same seed"
        ),
    )
    preview_settings: dict[str, JsonValue] = Field(
        default_factory=dict,
        description="Stage `preview` only: settings for the preview, over the plugin's own preview values",
    )


class TimelineExportRequest(_Body):
    folder: str = Field(description="The open project's folder (a guard against exporting another project)")
    plugin_id: str = Field(description="A `render` plugin")
    settings: dict[str, JsonValue] = Field(default_factory=dict)
    width: int | None = Field(None, gt=0, le=8192, description="Output width; default: the project's")
    height: int | None = Field(None, gt=0, le=8192, description="Output height; default: the project's")
    fps: int | None = Field(None, gt=0, le=240, description="Frames per second; default: the project's")
    use_cache: bool = Field(True, description="Reuse an identical earlier render instead of rendering again")
    tag: str = Field("export", max_length=200, description="Free text for the job list")
    destination: str | None = Field(
        None,
        max_length=4096,
        description="Absolute path to save the video to. The render still writes into its run folder; "
        "the finished file is then copied here, with the render's extension. If applying the extension "
        "changes the destination, an existing file at that path is preserved. The job's "
        "`data.destination` says where it was saved. Default: only the run folder",
    )


class SaveTimelineExportRequest(_Body):
    folder: str = Field(description="The open project's folder")
    destination: str = Field(
        min_length=1,
        max_length=4096,
        description="The confirmed absolute file path, including the rendered video's extension",
    )


class SavedTimelineExport(_Body):
    destination: str


class FinalizeRequest(_Body):
    settings: dict[str, JsonValue] = Field(
        default_factory=dict,
        description="Changes to the final's settings, over those the preview was asked with",
    )
    use_cache: bool = True


class CancelJobsRequest(_Body):
    queued_only: bool = Field(
        False, description="Stop after current: running jobs finish, queued jobs are cancelled"
    )
    gap: tuple[str, str] | None = Field(None, description="Only the jobs of this (after, before) gap")


class JobView(_Body):
    """One job as the API shows it.

    Its state, progress, outputs, whether its results were saved, and the opening it was submitted in.
    """

    id: str
    plugin_id: str
    plugin_version: str
    role: pl.Role
    resource: str
    tag: str
    state: JobState
    cancel_requested: bool
    progress: float
    message: str
    seed: int
    output_dir: str = Field(description="Project-relative folder of this job's outputs")
    created_at: str
    started_at: str | None
    finished_at: str | None
    outputs: list[str] = Field(description="Project-relative output files (only when succeeded)")
    data: dict[str, JsonValue]
    model: str | None
    error: str | None
    cached_from: str | None = Field(description="Id of the earlier run whose result was reused")
    retry_of: str | None = Field(description="Id of the failed or cancelled job this one retries")
    elapsed_sec: float | None
    stage: Stage = Field(description="`preview` runs are not gap candidates unless kept")
    follows: str | None = Field(description="Id of the preview job this final run finalizes")
    settings_diff: dict[str, JsonValue] = Field(
        description='Settings that differ between a preview and its final: {name: {"preview": v, "final": v}}'
    )
    job_scope: str | None = Field(
        description="The `jobScope` of the project opening this job was submitted in; null: "
        "submitted outside any, listed in every project",
    )
    save_error: str | None = Field(
        default=None,
        description="Set when the job finished but its run record or gap attachment could not be saved "
        "(a full disk): its outputs are kept, and `POST /jobs/{id}/save` saves them again. Null "
        "when saving succeeded",
    )
    opening: str | None = Field(
        description="The project opening this job was submitted in (the same value as `jobScope`); only "
        "a job of the open opening may update its live project"
    )
    cut_id: str | None = Field(
        default=None,
        description="The cut a preprocessing job runs on; null for other jobs",
    )


class CancelJobsView(_Body):
    cancelled: list[str] = Field(description="Ids of the jobs a cancel was requested for")
    jobs: list[JobView]


class QueueView(_Body):
    paused: bool = Field(description="Queued jobs do not start while the queue is paused")


class JobsView(_Body):
    jobs: list[JobView]
    paused: bool = Field(description="Queued jobs do not start while the queue is paused")


class JobsClearedView(JobsView):
    """The job list after "Clear finished", and what stayed in it."""

    kept_unsaved: int = Field(
        description="Finished jobs that stay listed because their results are not saved"
    )


class PreprocessStepInput(_Body):
    """One preprocessing step in a cut's pipeline (FR-11)."""

    id: str | None = None
    plugin_id: str = Field(min_length=1)
    settings: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True
    settings_saved: bool = Field(
        default=False,
        description="The user saved this step's settings in the app. The names of environment variables in "
        "them may then be used on this machine; without it a run uses only the plugin's defaults and names "
        "saved before. Never set it for a change the user made elsewhere, such as a move of the step.",
    )


class PreprocessStepsRequest(_Body):
    steps: list[PreprocessStepInput] = Field(default_factory=list)


class PreprocessRunRequest(_Body):
    use_cache: bool = True


class PreprocessRunResult(_Body):
    project: ProjectView
    jobs: list[JobView]


class RunsView(_Body):
    runs: list[RunRecord]


class ErrorBody(_Body):
    type: str
    message: str


class ErrorResponse(_Body):
    error: ErrorBody


class AssistantStartRequest(_Body):
    """What `POST /assistant/start` runs: the agent, the mode asked for and a thread to continue."""

    command: list[str] = Field(min_length=1, description="The ACP agent's program and arguments")
    cwd: str | None = Field(
        None,
        description=(
            "Agent working folder (absolute, outside the open project's folder); default: a folder of "
            "its own in app data, one per project. A conversation continued after Save as keeps the "
            "folder it began in."
        ),
    )
    mode: PermissionMode | None = Field(
        None,
        description=(
            "Permission mode (manual, accept_edits, plan, auto); default manual, or auto when "
            "auto_approve is set. The agent starts in the most restrictive of this mode and the mode the "
            "user chose in the open project session (`PUT /assistant/mode` or the `assistant.mode` "
            "setting). When none was chosen there, a saved plan still applies, else manual: a start sent "
            "before a newer Plan, or before the client read the settings, starts in plan. auto and "
            "accept_edits also need the open project's X-Project-Session, else manual. When the mode "
            "applied differs, the answer's `requestedMode` names the mode asked for. No mode lets a job "
            "on a plugin that may reach outside the computer or use a key run unasked."
        ),
    )
    auto_approve: bool = Field(
        False, description="Older clients: the same as mode auto, with the same project-session condition"
    )
    resume: str | None = Field(
        None,
        description=(
            "Continue a past thread of the open project (`GET /assistant/threads`): its transcript comes "
            "back, and the agent's session is loaded when it is the same agent and it can load sessions"
        ),
    )


class AssistantPromptRequest(_Body):
    """Request body for `POST /assistant/prompt`."""

    text: str = Field(min_length=1, max_length=20_000)
    images: list[str] = Field(
        default_factory=list,
        max_length=MAX_IMAGES,
        description="Absolute paths of images to attach (sent to the agent as image blocks, scaled down)",
    )
    mentions: list[AssistantMention] = Field(
        default_factory=list,
        max_length=MAX_MENTIONS,
        description=(
            "What the message refers to (cuts, gaps, timeline items, files). The core checks each one and "
            "tells the agent the ids; the transcript shows short labels."
        ),
    )
    thread_id: str | None = Field(
        None,
        description=(
            "The thread this message was written for, such as a plan's Run as: when given, the "
            "message is sent only while that thread is the current one and the request's "
            "X-Project-Session is still the open project session (empty with none open); otherwise 409"
        ),
    )
    thread_instance: int | None = Field(
        None,
        description=(
            "With `threadId`: the status's `threadInstance` when the message was written, so a stop and "
            "resume of the same thread in between also answers 409"
        ),
    )
    client_id: str | None = Field(
        None,
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9._-]+$",
        description=(
            "Optional client-made label echoed on this request's user entry in the live transcript "
            ". Decides nothing in the core, is never sent to the agent, and is not written to "
            "conversation files."
        ),
    )


class AssistantDecisionRequest(_Body):
    """The user's answer to one approval card, named with the thread instance the card was shown in."""

    allow: bool
    thread_instance: int | None = Field(
        None,
        description=(
            "The card's `threadInstance`: an answer for another thread instance (stopped, resumed or "
            "replaced since the card was shown) answers 409 and changes nothing. "
            "Optional for older clients: without it the answer is bound to the instance the card "
            "itself was asked in"
        ),
    )
    always: bool = Field(
        False,
        description=(
            "With allow: also allow the same app tool for the rest of the session (each later call is still "
            "bound to its own arguments). Refused for the agent's own requests."
        ),
    )


class AssistantStopRequest(_Body):
    """Which thread a Stop is for; the body is optional for older clients."""

    thread_instance: int | None = Field(
        None,
        description=(
            "The `threadInstance` the user stopped. A Stop for a thread that was replaced since never "
            "stops its successor; it joins that thread's cleanup, if any. Without it: the current thread"
        ),
    )


class AssistantAutoApproveRequest(_Body):
    on: bool


class AssistantModeRequest(_Body):
    mode: PermissionMode


class AssistantOptionRequest(_Body):
    value: str = Field(min_length=1, max_length=500, description="One of the values the agent offers")


class AssistantUiRequest(_Body):
    command: Literal["show_workspace", "select_gap", "set_compare_mode"]
    args: dict[str, JsonValue] = Field(default_factory=dict)


class AssistantApproveRequest(_Body):
    tool: str = Field(min_length=1, max_length=100, description="One of the app's change tools")
    args: dict[str, JsonValue] = Field(
        default_factory=dict,
        description=(
            "The tool call's arguments: what the user is shown in full, and what the grant is limited to "
            f"(at most {MAX_ARGS_CHARS} characters of JSON)"
        ),
    )

    @field_validator("args")
    @classmethod
    def _bounded(cls, args: dict[str, JsonValue]) -> dict[str, JsonValue]:
        if len(json.dumps(args, ensure_ascii=False)) > MAX_ARGS_CHARS:
            raise ValueError(f"longer than {MAX_ARGS_CHARS} characters as JSON")
        return args


class AssistantGrant(_Body):
    """The answer to an agent tool's approval request (`POST /assistant/approve`)."""

    granted: bool
    grant: str | None = None
    reason: str | None = Field(
        None,
        description=(
            'Why there is no grant: "plan" (Plan mode refuses changes), "no_project" (no project is open, so '
            'there is nothing to change) or "outdated" (the user allowed it, but what its card showed had '
            "changed)"
        ),
    )


class AssistantThreadsView(_Body):
    threads: list[ThreadSummary] = Field(description="The open project's past threads, most recent first")


class AssistantThreadView(ThreadSummary):
    entries: list[AssistantEntry]


class AssistantRecordsView(_Body):
    records: list[AssistantRecord]


class WorkflowValidateRequest(_Body):
    """Validate and stage a candidate workflow edit (or a new workflow pack when `newPack` is true)."""

    workflow: dict[str, Any] | None = None
    mapping: dict[str, Any] | None = None
    ops: list[dict[str, Any]] | None = None
    new_pack: bool = False


class WorkflowStageView(_Body):
    ok: bool
    proposal_id: str | None = None
    live_checked: bool
    live_skipped_reason: str | None = None
    uses_only_builtin_nodes: bool
    adds_unknown_licence_model: bool = False
    nodes: list[pl.WorkflowNodeSafety] = Field(default_factory=list)
    issues: list[pl.WorkflowValidationIssue] = Field(default_factory=list)
    diff: pl.WorkflowDiffView = Field(default_factory=pl.WorkflowDiffView)
    workflow_hash: str
    mapping_hash: str
    before_workflow_hash: str | None = None
    before_mapping_hash: str | None = None


class WorkflowApplyRequest(_Body):
    proposal_id: str = Field(min_length=1)
    workflow_hash: str = Field(min_length=1)
    mapping_hash: str = Field(min_length=1)
    note: str = Field("", max_length=500)


class WorkflowCreateRequest(_Body):
    pack_id: str = Field(min_length=1)
    role: pl.Role
    proposal_id: str = Field(min_length=1)
    workflow_hash: str = Field(min_length=1)
    mapping_hash: str = Field(min_length=1)
    base_plugin_id: str | None = None
    provider_plugin_id: str | None = None
    note: str = Field("", max_length=500)


class WorkflowRevertRequest(_Body):
    """Revert a pack to a revision, optionally naming the base the caller saw (compared before writing)."""

    revision_id: str | None = None
    before_workflow_hash: str | None = Field(
        None,
        description=(
            "The workflow hash of the pack the caller is reverting (from its last read). With "
            "`beforeMappingHash`, the revert is refused (409) when the pack changed since; without them "
            "the core reads the current pack in the same operation and reverts from that"
        ),
    )
    before_mapping_hash: str | None = Field(
        None, description="The mapping hash read with `beforeWorkflowHash`"
    )


class ProjectPluginTrustView(_Body):
    plugin_id: str
    is_project: bool
    overrides_base: bool
    trusted: bool
    workflow_hash: str
    mapping_hash: str
    safety: pl.WorkflowSafetyReport


class TrustPluginRequest(_Body):
    workflow_hash: str = Field(min_length=1)
    mapping_hash: str = Field(min_length=1)
