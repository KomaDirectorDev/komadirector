"""The plugin contract. Plugins depend on this module and nothing else in the core.

A plugin is any object with the attributes and methods of `Plugin`:

    class Blend:
        id = "generate.fake-blend"          # "<role>.<name>", lower case
        version = "1.0.0"
        role = Role.GENERATE
        capabilities = frozenset({"two_references"})
        settings_schema = BlendSettings     # a pydantic model; the UI form is generated from it
        def health(self) -> Health: ...
        def run(self, job: Job, settings: BlendSettings, progress: Progress) -> Result: ...

Rules (plugins/AGENTS.md): inputs and outputs are file paths; write outputs only into
`job.output_dir`; report progress and call `progress.check_cancelled()` regularly; return failures
as `Result.failure(...)` and never fall back silently; take secrets as an environment variable
*name* in settings; put the seed and the actual model used into the result.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from collections.abc import Callable, Iterable
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, JsonValue, field_validator, model_validator
from pydantic.alias_generators import to_camel

log = logging.getLogger(__name__)

CONTRACT_VERSION = "2"
"""History: 1 = initial; 2 = author's intent and key timing on prompt, generate, motion and evaluate
inputs, proposed settings from prompt plugins, checklist results from evaluate plugins."""


class Role(StrEnum):
    SEGMENT = "segment"
    PREPROCESS = "preprocess"
    PROMPT = "prompt"
    GENERATE = "generate"
    MOTION = "motion"
    EVALUATE = "evaluate"
    RENDER = "render"
    UPSCALE = "upscale"


class ModelLicence(BaseModel):
    """A plugin author's declaration for a model or service used by the plugin."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )

    status: Literal["declared", "none", "unknown"] = "declared"
    name: str | None = Field(default=None, min_length=1)
    url: HttpUrl | None = None
    non_commercial: bool | None = None
    no_service_use: bool | None = None
    attribution_required: bool | None = None
    notes: str | None = None

    @model_validator(mode="after")
    def _check_declaration(self) -> ModelLicence:
        if self.status == "declared" and not (self.name and self.name.strip()):
            raise ValueError("a declared licence needs a name")
        if self.status != "declared" and any(
            value is not None
            for value in (
                self.name,
                self.url,
                self.non_commercial,
                self.no_service_use,
                self.attribution_required,
            )
        ):
            raise ValueError("only a declared licence can specify a name, URL or restriction flags")
        return self

    def to_json(self) -> dict[str, JsonValue]:
        return self.model_dump(mode="json", by_alias=True)


DATA_MODEL_LICENCE = "modelLicence"
"""An optional Result.data entry for the licence actually used, overriding the default declaration."""


def model_licence(plugin: object) -> ModelLicence | None:
    licence = getattr(plugin, "model_licence", None)
    return licence if isinstance(licence, ModelLicence) else None


def declared_network(plugin: object) -> bool | None:
    """What a plugin says about its optional `network` attribute.

    `True`: its jobs may send data off the device. `False`: they do not. A plugin object loaded in the
    core's process counts as `False` without it, as documented; for one that runs elsewhere a missing
    flag is unknown, which counts as reaching outside.

    Args:
        plugin: Plugin object or external plugin proxy.

    Returns:
        The declared boolean, or None when the attribute is missing or is not a boolean.
    """
    value = getattr(plugin, "network", None)
    return value if isinstance(value, bool) else None


KNOWN_CAPABILITIES = frozenset(
    {
        "two_references",
        "mask",
        "img2img",
        "batch",
        "video_out",
        "intent",
        "key_timing",
        "references",
        "intent_steps",
        "gap_class",
        "route_same_shot",
        "route_cut",
        "route_large_motion",
    }
)
"""Capabilities the UI understands. Plugins may declare others; the UI ignores those.

`intent`, `key_timing` and `references` say that the plugin *uses* the author's intent, the key's time
position, or the reference images / sketch / neighbouring keys. The core fills these input fields for
every plugin; one that does not declare the capability simply ignores them.

`gap_class` says that a prompt plugin returns `data["gap_class"]` (`DATA_GAP_CLASS`). `route_same_shot`,
`route_cut` and `route_large_motion` say that a generate or motion plugin suits gaps of that class; the
Fill workspace suggests such a plugin for the gap."""

ID_PATTERN = re.compile(r"^[a-z]+\.[a-z0-9][a-z0-9-]*(\.[a-z0-9][a-z0-9-]*)*$")
CAPABILITY_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")

RESOURCE_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")
DEFAULT_RESOURCE = "cpu"
"""A plugin may set an optional `resource` attribute naming the pool it runs in ("cpu", "gpu",
"remote", ...). The job queue limits how many jobs of one pool run at once (GPU usually 1)."""

MOTION_LIMITS_ATTRIBUTE = "motion_limits"
"""A motion plugin may set an optional `motion_limits` attribute (`MotionLimits`): its native output
sizes, frame range and frame rate. Without it the plugin makes any size and frame count."""

USES_SEED_DEFAULT = True
"""A plugin may set `uses_seed = False` when its output does not depend on the seed (templates,
deterministic preprocessing). The result cache then ignores the seed for it."""

CACHE_TAG_DEFAULT = ""
"""A plugin may define `cache_tag() -> str` when its output depends on something its version does not
name (a runtime it starts, a model file it loads). The string goes into the result cache key, so a
change to it runs the job again instead of reusing an earlier result."""

SCHEMA_EXTENSION = "x-komadirector"
"""JSON Schema key with KomaDirector hints for the UI form (e.g. `"env-var"`)."""

PREVIEW_EXTENSION = "x-komadirector-preview"
"""Settings-schema field extension: the value to use for this field in a preview."""

CAPABILITY_EXTENSION = "x-komadirector-capability"
"""Settings-schema field extension: capability required for the UI to show this field."""

KNOWN_SCHEMA_EXTENSIONS: frozenset[str] = frozenset(
    {
        SCHEMA_EXTENSION,
        PREVIEW_EXTENSION,
        CAPABILITY_EXTENSION,
    }
)
"""JSON Schema `x-` extension keys that KomaDirector understands."""

EnvVarName = Annotated[
    str,
    Field(
        pattern=r"^[A-Za-z_][A-Za-z0-9_]*$",
        description="Name of the environment variable that holds the secret (never the secret itself)",
        json_schema_extra={SCHEMA_EXTENSION: "env-var"},
    ),
]
"""Use for any setting that refers to a secret (API key, token): settings hold names, not values."""


# ------------------------------------------------------------------ the author's intent


class IntentStep(BaseModel):
    """One beat of what happens between two keys."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    at: float = Field(ge=0, le=1, description="Position inside the gap: 0 = key A, 1 = key B")
    text: str = Field(min_length=1, description="What happens at that position")


class Intent(BaseModel):
    """What the author wants from a key or a gap, in their own words.

    Self-contained and free of file paths, so it can be stored in a project file, sent over the wire
    and hashed into the cache key as plain JSON. A sketch is a file and therefore travels beside it, as
    the `sketch` field of the role input.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    description: str = Field("", description="Free-text description of the scene")
    steps: tuple[IntentStep, ...] = Field((), description="Timed beats, in the order they happen")
    camera: str = Field("", description="Camera work, e.g. 'slow zoom in'")
    keep: tuple[str, ...] = Field((), description="Things that must stay as they are")
    avoid: tuple[str, ...] = Field((), description="Things that must not appear")

    def is_empty(self) -> bool:
        return not (self.description.strip() or self.steps or self.camera.strip() or self.keep or self.avoid)

    def checklist(self) -> list[ChecklistItem]:
        """The items an evaluate plugin judges. Ids are stable: `step:0`, `camera`, `keep:1`, `avoid:0`."""
        items = [
            ChecklistItem(id=f"step:{i}", text=f"{s.text} (at {s.at:g})") for i, s in enumerate(self.steps)
        ]
        if self.camera.strip():
            items.append(ChecklistItem(id="camera", text=self.camera.strip()))
        items += [ChecklistItem(id=f"keep:{i}", text=f"keep: {t}") for i, t in enumerate(self.keep)]
        items += [ChecklistItem(id=f"avoid:{i}", text=f"avoid: {t}") for i, t in enumerate(self.avoid)]
        return items

    def as_text(self) -> str:
        """The intent as plain lines, for plugins that feed it to a text or image model."""
        lines: list[str] = []
        if self.description.strip():
            lines.append(self.description.strip())
        lines += [f"At {s.at:g}: {s.text}" for s in self.steps]
        if self.camera.strip():
            lines.append(f"Camera: {self.camera.strip()}")
        if self.keep:
            lines.append("Keep: " + "; ".join(self.keep))
        if self.avoid:
            lines.append("Avoid: " + "; ".join(self.avoid))
        return "\n".join(lines)


class KeyTiming(BaseModel):
    """Where the key being made sits on the timeline, in seconds."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    time_sec: float = Field(ge=0, description="Time of the key to make (or of the clip start for motion)")
    prev_time_sec: float | None = Field(None, ge=0, description="Time of the previous key (cut A)")
    next_time_sec: float | None = Field(None, ge=0, description="Time of the next key (cut B)")

    @property
    def fraction(self) -> float | None:
        """Position between the previous and next key, 0..1; None when either is unknown or equal."""
        if self.prev_time_sec is None or self.next_time_sec is None:
            return None
        span = self.next_time_sec - self.prev_time_sec
        if span <= 0:
            return None
        return min(1.0, max(0.0, (self.time_sec - self.prev_time_sec) / span))


class ChecklistStatus(StrEnum):
    SATISFIED = "satisfied"
    MISSED = "missed"
    UNSURE = "unsure"


class ChecklistItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    text: str


class ChecklistResult(BaseModel):
    """An evaluate plugin's verdict on one `Intent.checklist()` item (`Result.data["checklist"]`)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    status: ChecklistStatus
    reason: str = ""


DATA_PROMPT = "prompt"
DATA_NEGATIVE_PROMPT = "negative_prompt"
DATA_SETTINGS = "settings"
"""`Result.data` keys of a prompt plugin. `settings` is a map keyed by the field names of the *target*
generate plugin's settings schema, proposed by the prompt plugin. They are only proposals: the caller
validates them (`validate_settings`) before using them, and never applies them silently."""
DATA_CHECKLIST = "checklist"
"""`Result.data` key of an evaluate plugin: a list of `ChecklistResult` as JSON, one per checklist item."""
DATA_SCORE = "score"
DATA_COMMENT = "comment"
"""`Result.data` keys of an evaluate plugin: a number (0..1, higher is better) and a short text. The UI
shows them on the judged candidate and sorts candidates by score (FR-13)."""
DATA_FRAMES = "frames"
DATA_FPS = "fps"
DATA_WIDTH = "width"
DATA_HEIGHT = "height"
"""`Result.data` keys of a motion plugin, describing its first output (the clip): frame count, frames
per second and size in pixels. The core copies them into the gap's clip when the author uses it."""


_MOTION_CONFIG = ConfigDict(extra="forbid", frozen=True, alias_generator=to_camel, populate_by_name=True)
"""Plugins build limits with field names; JSON (wire, API) uses camelCase like every other wire key."""


class MotionSize(BaseModel):
    """One output size a motion model produces natively, in pixels."""

    model_config = _MOTION_CONFIG

    width: int = Field(gt=0)
    height: int = Field(gt=0)


class MotionLimits(BaseModel):
    """What a motion plugin can make: declared next to `capabilities` as `motion_limits`.

    Open interpolation and image-to-video models make small clips of fixed sizes and frame counts. The
    core refuses a job outside the frame range before it runs, and the UI shows the native sizes so the
    author sees how the clip will have to be fitted into the timeline.
    JSON keys: `sizes` (`[{width, height}]`), `minFrames`, `maxFrames`, `fps`.
    """

    model_config = _MOTION_CONFIG

    sizes: tuple[MotionSize, ...] = ()
    """Native output sizes; the aspect ratios follow from them. Empty: the size follows the input."""
    min_frames: int = Field(1, ge=1)
    max_frames: int | None = Field(None, ge=1)
    """Most frames in one clip; None: no limit."""
    fps: int | None = Field(None, ge=1)
    """Frame rate the model is trained for; None: any `MotionInput.fps`."""

    @model_validator(mode="after")
    def _check_range(self) -> MotionLimits:
        if self.max_frames is not None and self.max_frames < self.min_frames:
            raise ValueError(f"max_frames ({self.max_frames}) is below min_frames ({self.min_frames})")
        return self

    def to_json(self) -> dict[str, Any]:
        """The camelCase JSON form sent over the wire."""
        return self.model_dump(mode="json", by_alias=True)

    def problems(self, frames: int) -> list[str]:
        """Why a clip of `frames` frames cannot be made (empty when it can)."""
        if frames < self.min_frames:
            return [f"at least {self.min_frames} frames are needed, {frames} were asked for"]
        if self.max_frames is not None and frames > self.max_frames:
            return [f"at most {self.max_frames} frames can be made, {frames} were asked for"]
        return []


GapClass = Literal["same-shot", "cut", "large-motion"]
"""What kind of change a gap between two keys is: `same-shot` (same camera and background, a small
change: interpolation fits), `cut` (a scene or camera change: an editorial transition or a bridging still
fits better), `large-motion` (the same scene with a big change: an image-to-video model with a prompt)."""
GAP_CLASSES: tuple[GapClass, ...] = ("same-shot", "cut", "large-motion")
DATA_GAP_CLASS = "gap_class"
"""`Result.data` key of a prompt plugin with the `gap_class` capability: one of `GAP_CLASSES`. The core
stores it on the gap the job was submitted for, unless the author has set the class."""
ROUTE_CAPABILITIES: dict[GapClass, str] = {
    "same-shot": "route_same_shot",
    "cut": "route_cut",
    "large-motion": "route_large_motion",
}
"""The capability a generate or motion plugin declares to be suggested for gaps of a class."""


# ------------------------------------------------------------------ inputs per role


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    role: ClassVar[Role]


class SegmentInput(_Input):
    role = Role.SEGMENT
    page: Path


class PreprocessInput(_Input):
    role = Role.PREPROCESS
    image: Path


class PromptInput(_Input):
    role = Role.PROMPT
    cut_a: Path
    cut_b: Path
    intent: Intent | None = None
    """What the author wants; capability `intent`."""
    timing: KeyTiming | None = None


class GenerateInput(_Input):
    role = Role.GENERATE
    cut_a: Path
    cut_b: Path
    prompt: str = ""
    negative_prompt: str = ""
    mask: Path | None = None
    """Regenerate only the white area of this single-channel mask (capability `mask`)."""
    base: Path | None = None
    """Image the mask applies to, usually an earlier candidate."""
    count: int = Field(1, ge=1, le=64)
    intent: Intent | None = None
    """What the author wants (capability `intent`)."""
    timing: KeyTiming | None = None
    """Time position of the key to make (capability `key_timing`)."""
    references: tuple[Path, ...] = ()
    """Images that fix identity, e.g. a character sheet (capability `references`)."""
    sketch: Path | None = None
    """The author's rough layout or cut-out arrangement for the key (capability `references`)."""
    neighbor_before: Path | None = None
    """The key before `cut_a`, for context."""
    neighbor_after: Path | None = None
    """The key after `cut_b`, for context."""


class MotionInput(_Input):
    role = Role.MOTION
    cut_a: Path
    cut_b: Path
    middle: tuple[Path, ...] = ()
    duration_frames: int = Field(24, ge=1)
    fps: int = Field(30, ge=1)
    prompt: str = ""
    negative_prompt: str = ""
    """What happens in the clip, for image-to-video models."""
    intent: Intent | None = None
    timing: KeyTiming | None = None
    """Time position of the clip start (`prev_time_sec` is cut A, `next_time_sec` cut B)."""
    references: tuple[Path, ...] = ()
    neighbor_before: Path | None = None
    neighbor_after: Path | None = None


class EvaluateInput(_Input):
    role = Role.EVALUATE
    cut_a: Path
    cut_b: Path
    candidate: Path
    prompt: str = ""
    intent: Intent | None = None
    """When set, the plugin returns one `ChecklistResult` per `intent.checklist()` item."""
    timing: KeyTiming | None = None


class UpscaleInput(_Input):
    """A clip to enlarge. `width` x `height` is the size the clip is drawn at in the output frame
    (the core computes it from the clip's fit), keeping the clip's aspect ratio. The plugin writes one clip,
    `outputs[0]`, with the same frames at the same fps, and reports what it wrote in `DATA_FRAMES`,
    `DATA_FPS`, `DATA_WIDTH`, `DATA_HEIGHT`. It may stop at its own native factor: the renderer scales
    the rest."""

    role = Role.UPSCALE
    clip: Path
    width: int = Field(gt=0)
    height: int = Field(gt=0)


_Fraction = Annotated[float, Field(ge=0, le=1)]


class TimelineEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    image: Path
    """Absolute path of the image shown (a cut, its derived image, or a chosen candidate)."""
    duration_frames: int = Field(ge=1)
    motion: str = "static"
    """Motion preset name, e.g. static, zoom_in, pan_left; renderers ignore names they do not know."""
    transition: str = "cut"
    """How this entry starts: cut, fade, ..."""
    focus: tuple[_Fraction, _Fraction] | None = None
    """Camera target as fractions of the image's width and height; centre when absent."""


class RenderTimeline(BaseModel):
    """The content of `RenderInput.timeline`, written by the core: format version 1, images only.

    A v1 file has no `version` key. The core writes it whenever the timeline holds no clip, so every
    renderer keeps working; a timeline with clips is a `RenderTimelineV2`.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    items: list[TimelineEntry] = Field(min_length=1)

    @classmethod
    def load(cls, path: Path) -> RenderTimeline:
        return cls.model_validate_json(Path(path).read_bytes())

    def to_json(self) -> str:
        return self.model_dump_json(indent=2, exclude_none=True)

    def write(self, path: Path) -> None:
        Path(path).write_text(self.to_json(), encoding="utf-8")

    def files(self) -> list[Path]:
        """Every file the timeline names, in order."""
        return [item.image for item in self.items]


# ------------------------------------------------------------------ render timeline v2

TIMELINE_V2 = "timeline_v2"
"""Capability of a render plugin that reads `RenderTimelineV2` files. The core refuses to submit a v2
timeline to a renderer without it."""

CLIP_CAPABILITIES: dict[str, str] = {
    ".gif": "clip_gif",
    ".webp": "clip_webp",
    ".mp4": "clip_mp4",
    ".webm": "clip_webm",
}
"""Clip file suffix -> the capability a render plugin declares to decode clips of that type."""

ClipFit = Literal["contain", "cover"]
"""How a clip fills its region: `contain` scales it to fit inside (the rest shows the backdrop, or
black), `cover` scales it to fill and crops the overflow around `focus`."""

ClipRetime = Literal["stretch", "hold"]
"""How the clip's frames map onto the entry's `duration_frames`: `stretch` plays every source frame
spread evenly over the duration (faster or slower than the source fps); `hold` plays the clip at its
own fps and holds its last frame (or stops early when the entry is shorter)."""


class ImageEntry(TimelineEntry):
    """A still image, as in format v1 (`TimelineEntry`) with its `type`."""

    type: Literal["image"] = "image"


class ClipRegion(BaseModel):
    """A rectangle of the output frame, in fractions of its width and height."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    x: float = Field(ge=0, le=1)
    y: float = Field(ge=0, le=1)
    width: float = Field(gt=0, le=1)
    height: float = Field(gt=0, le=1)

    @model_validator(mode="after")
    def _inside(self) -> ClipRegion:
        if self.x + self.width > 1 + 1e-9 or self.y + self.height > 1 + 1e-9:
            raise ValueError("the region must lie inside the frame")
        return self


class ClipEntry(BaseModel):
    """A video clip (a gap filled by a motion plugin) played for `duration_frames`.

    Motion presets do not apply to clips; a renderer draws the clip's own frames.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    type: Literal["clip"] = "clip"
    clip: Path
    """Absolute path of the clip (GIF, WebP, MP4 or WebM; `CLIP_CAPABILITIES`)."""
    duration_frames: int = Field(ge=1)
    """How long the entry plays, in frames at `RenderInput.fps`."""
    frames: int = Field(ge=1)
    """Frames in the clip file. A renderer that decodes another count fails the job."""
    fps: int = Field(ge=1)
    """The clip's own frame rate."""
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    """The clip's size in pixels, before fitting."""
    fit: ClipFit = "contain"
    focus: tuple[float, float] | None = None
    """For `cover`: the point of the clip (fractions of its width and height) kept in view; centre when
    absent."""
    region: ClipRegion | None = None
    """Where in the output frame the clip is drawn (whole frame when absent): the inverse of a crop made
    before motion, so a clip of part of a tall panel goes back over that part."""
    backdrop: Path | None = None
    """An image drawn over the whole frame (letterboxed like an image entry) under the clip, e.g. the cut
    the clip was cropped from. Black when absent."""
    retime: ClipRetime = "stretch"
    transition: str = "cut"
    """How this entry starts, as for images."""
    source: tuple[str, str] | None = None
    """The project refs (cut or key) the clip goes from and to, for records and messages only."""

    @field_validator("focus")
    @classmethod
    def _fraction(cls, value: tuple[float, float] | None) -> tuple[float, float] | None:
        if value is not None and not all(0 <= v <= 1 for v in value):
            raise ValueError("focus is a pair of fractions between 0 and 1")
        return value

    def source_frame(self, frame: int, fps: int) -> int:
        """The clip frame (0-based) shown at output frame `frame` of this entry, at render `fps`."""
        if self.retime == "hold":
            index = frame * self.fps // fps
        else:
            index = frame * self.frames // self.duration_frames
        return max(0, min(self.frames - 1, index))


TimelineEntryV2 = Annotated[ImageEntry | ClipEntry, Field(discriminator="type")]
"""An entry of a v2 timeline. An unknown `type` is a validation error: renderers report it."""


class RenderTimelineV2(BaseModel):
    """Format version 2 of `RenderInput.timeline`: images and clips back to back in list order.

    Only renderers with the `timeline_v2` capability get one. A v1 renderer loading it with
    `RenderTimeline.load` fails on the `version` key instead of skipping the clips.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[2] = 2
    items: list[TimelineEntryV2] = Field(min_length=1)

    @classmethod
    def load(cls, path: Path) -> RenderTimelineV2:
        return cls.model_validate_json(Path(path).read_bytes())

    def to_json(self) -> str:
        # Keep the original entry shape for stills with no focus override.
        return self.model_dump_json(
            indent=2,
            exclude={
                "items": {
                    i: {"focus"}
                    for i, item in enumerate(self.items)
                    if isinstance(item, ImageEntry) and item.focus is None
                }
            },
        )

    def write(self, path: Path) -> None:
        Path(path).write_text(self.to_json(), encoding="utf-8")

    def files(self) -> list[Path]:
        """Every file the timeline names, in order: images, clips and backdrops."""
        paths: list[Path] = []
        for item in self.items:
            if isinstance(item, ImageEntry):
                paths.append(item.image)
            else:
                paths.append(item.clip)
                if item.backdrop is not None:
                    paths.append(item.backdrop)
        return paths

    def clip_suffixes(self) -> set[str]:
        return {item.clip.suffix.lower() for item in self.items if isinstance(item, ClipEntry)}


AnyRenderTimeline = RenderTimeline | RenderTimelineV2


def load_render_timeline(path: Path) -> AnyRenderTimeline:
    """Read a render timeline of either format: a file with `"version": 2` is v2, one without is v1.

    Raises ValueError (pydantic's ValidationError is one) for another version or an invalid file.
    """
    raw = json.loads(Path(path).read_bytes())
    if isinstance(raw, dict) and "version" in raw:
        if raw["version"] != 2:
            raise ValueError(f"unknown render timeline version {raw['version']!r}")
        return RenderTimelineV2.model_validate(raw)
    return RenderTimeline.model_validate(raw)


def render_problems(capabilities: frozenset[str] | set[str], timeline: AnyRenderTimeline) -> list[str]:
    """Why a renderer with `capabilities` cannot play `timeline` (empty when it can)."""
    if isinstance(timeline, RenderTimeline):
        return []
    if TIMELINE_V2 not in capabilities:
        return ["the timeline holds video clips and this renderer reads only still images (no `timeline_v2`)"]
    problems: list[str] = []
    for suffix in sorted(timeline.clip_suffixes()):
        capability = CLIP_CAPABILITIES.get(suffix)
        if capability is None:
            problems.append(f"{suffix or 'a file without a suffix'} is not a clip type")
        elif capability not in capabilities:
            problems.append(f"this renderer cannot decode {suffix} clips (no `{capability}`)")
    return problems


class RenderInput(_Input):
    role = Role.RENDER
    timeline: Path
    """A JSON file holding a `RenderTimeline` (absolute image paths), written by the core; a
    `RenderTimelineV2` with clips only for a renderer with the `timeline_v2` capability. Read it
    with `load_render_timeline`."""
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    fps: int = Field(gt=0)


ROLE_INPUTS: dict[Role, type[_Input]] = {
    m.role: m
    for m in (
        SegmentInput,
        PreprocessInput,
        PromptInput,
        GenerateInput,
        MotionInput,
        EvaluateInput,
        RenderInput,
        UpscaleInput,
    )
}

JobInput = (
    SegmentInput
    | PreprocessInput
    | PromptInput
    | GenerateInput
    | MotionInput
    | EvaluateInput
    | RenderInput
    | UpscaleInput
)


# ------------------------------------------------------------------ job, result, health


class Job(BaseModel):
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    id: str
    input: JobInput
    output_dir: Path
    """The only place the plugin may write. It exists and is empty when `run` starts."""
    seed: int | None = None

    @property
    def role(self) -> Role:
        return self.input.role


class Result(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    outputs: list[Path] = Field(default_factory=list)
    """Files written into `job.output_dir`, in a meaningful order (e.g. candidate order)."""
    data: dict[str, JsonValue] = Field(default_factory=dict)
    """Role-specific values: prompt text, scores and comments, cut boxes, ..."""
    error: str | None = None
    seed: int | None = None
    """The seed actually used."""
    model: str | None = None
    """The model or service actually used, with its version, for reproducibility."""

    @classmethod
    def success(cls, outputs: list[Path] | None = None, **kwargs: Any) -> Result:
        return cls(ok=True, outputs=outputs or [], **kwargs)

    @classmethod
    def failure(cls, error: str, **kwargs: Any) -> Result:
        return cls(ok=False, error=error, **kwargs)


class HealthStatus(StrEnum):
    OK = "ok"
    UNAVAILABLE = "unavailable"
    """Cannot run right now (service offline, model not downloaded, no GPU)."""
    ERROR = "error"


class Health(BaseModel):
    status: HealthStatus
    message: str = ""

    @classmethod
    def ok(cls, message: str = "") -> Health:
        return cls(status=HealthStatus.OK, message=message)


# ------------------------------------------------------------------ progress


class Cancelled(Exception):
    """Raised by `Progress.check_cancelled()` when the job was cancelled."""


class Progress:
    """Handed to `run`: report progress, and stop when cancellation is requested."""

    def __init__(
        self,
        on_report: Callable[[float, str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        self._on_report = on_report
        self._cancel = cancel_event or threading.Event()

    def report(self, fraction: float, message: str = "") -> None:
        """`fraction` is 0..1 (clamped)."""
        if self._on_report:
            self._on_report(min(1.0, max(0.0, fraction)), message)

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def check_cancelled(self) -> None:
        if self._cancel.is_set():
            raise Cancelled()


# ------------------------------------------------------------------ the plugin protocol


@runtime_checkable
class Plugin(Protocol):
    id: str
    version: str
    role: Role
    capabilities: frozenset[str]
    settings_schema: type[BaseModel]

    def health(self) -> Health: ...

    def run(self, job: Job, settings: Any, progress: Progress) -> Result: ...


class PluginContractError(Exception):
    """An object does not satisfy the plugin contract."""


def motion_limits(plugin: object) -> MotionLimits | None:
    """The plugin's declared `MotionLimits`, or None."""
    limits = getattr(plugin, MOTION_LIMITS_ATTRIBUTE, None)
    return limits if isinstance(limits, MotionLimits) else None


ASK_THE_AUTHOR = "the plugin's author has to correct this"
"""Who has to act when the core cannot use what a plugin says of itself."""

MAX_SCHEMA_DEPTH = 64
"""How many levels of objects and lists a settings schema may have. The API cannot send one of about 97."""
MAX_SCHEMA_CONTAINERS = 10_000
"""How many objects and lists a settings schema may hold, counted as they are written out as JSON."""

NO_SETTINGS_HINT = 'a plugin without settings sends {"type": "object", "properties": {}}'


def schema_problem(schema: object) -> str | None:
    """Say why the core cannot use a settings schema, in words that quote nothing of it.

    Args:
        schema: What a plugin gave as its settings JSON Schema.

    Returns:
        The rest of a sentence that starts with "the settings schema", or None when it can be used.
    """
    if not isinstance(schema, dict):
        return f"is not a JSON object ({NO_SETTINGS_HINT})"
    properties = schema.get("properties", {})
    if not isinstance(properties, dict) or not all(isinstance(p, dict) for p in properties.values()):
        return 'has "properties" that are not an object with a schema for each setting'
    required = schema.get("required", [])
    if not isinstance(required, (list, tuple)) or not all(isinstance(name, str) for name in required):
        return 'has a "required" that is not a list of setting names'
    count = 0
    stack: list[tuple[object, int]] = [(schema, 1)]
    while stack:
        value, depth = stack.pop()
        if isinstance(value, dict):
            inner: Iterable[object] = value.values()
        elif isinstance(value, (list, tuple)):
            inner = value
        else:
            continue
        count += 1
        if depth > MAX_SCHEMA_DEPTH:
            return f"is nested more than {MAX_SCHEMA_DEPTH} levels deep"
        if count > MAX_SCHEMA_CONTAINERS:
            return f"has more than {MAX_SCHEMA_CONTAINERS:,} objects and lists"
        stack.extend((v, depth + 1) for v in inner if isinstance(v, (dict, list, tuple)))
    return None


def _log_text(plugin_id: str, error: Exception) -> None:
    """Log the text of a plugin's exception for diagnostic mode; the plugin's code makes it and may fail."""
    try:
        text = str(error)
    except Exception as e:
        log.warning("plugin %s: the text of its error cannot be read (%s)", plugin_id, type(e).__name__)
        return
    log.warning("plugin %s: %s", plugin_id, text, extra={"raw": True})


def check_plugin(obj: object) -> Plugin:
    """Return `obj` as a Plugin, or raise PluginContractError saying what is wrong."""
    missing = [a for a in ("id", "version", "role", "capabilities", "settings_schema") if not hasattr(obj, a)]
    missing += [m for m in ("health", "run") if not callable(getattr(obj, m, None))]
    if missing:
        raise PluginContractError(f"{obj!r} lacks {', '.join(missing)}")
    p: Plugin = obj  # type: ignore[assignment]
    if not isinstance(p.id, str) or not ID_PATTERN.match(p.id):
        raise PluginContractError(f"bad plugin id {p.id!r}: use '<role>.<name>' in lower case")
    try:
        role = Role(p.role)
    except ValueError:
        raise PluginContractError(f"{p.id}: unknown role {p.role!r}") from None
    if p.id.split(".", 1)[0] != role.value:
        raise PluginContractError(f"{p.id}: id must start with its role '{role.value}.'")
    if not isinstance(p.version, str) or not p.version.strip():
        raise PluginContractError(f"{p.id}: version must be a non-empty string")
    if not isinstance(p.capabilities, (set, frozenset)) or not all(
        isinstance(c, str) and CAPABILITY_PATTERN.match(c) for c in p.capabilities
    ):
        raise PluginContractError(f"{p.id}: capabilities must be a set of lower_snake_case names")
    if not (isinstance(p.settings_schema, type) and issubclass(p.settings_schema, BaseModel)):
        raise PluginContractError(f"{p.id}: settings_schema must be a pydantic model class")
    resource = getattr(obj, "resource", DEFAULT_RESOURCE)
    if not isinstance(resource, str) or not RESOURCE_PATTERN.match(resource):
        raise PluginContractError(f"{p.id}: resource must be a lower_snake_case name like 'gpu'")
    if not isinstance(getattr(obj, "uses_seed", USES_SEED_DEFAULT), bool):
        raise PluginContractError(f"{p.id}: uses_seed must be True or False")
    licence = getattr(obj, "model_licence", None)
    if licence is not None and not isinstance(licence, ModelLicence):
        raise PluginContractError(f"{p.id}: model_licence must be a ModelLicence")
    limits = getattr(obj, MOTION_LIMITS_ATTRIBUTE, None)
    if limits is not None:
        if role is not Role.MOTION:
            raise PluginContractError(f"{p.id}: only motion plugins declare motion_limits")
        if not isinstance(limits, MotionLimits):
            raise PluginContractError(f"{p.id}: motion_limits must be a MotionLimits")
    try:
        schema = p.settings_schema.model_json_schema()
    except Exception as e:
        kind = type(e).__name__
        log.warning("plugin %s: its settings schema cannot be exported (%s)", p.id, kind)
        _log_text(p.id, e)
        raise PluginContractError(
            f"{p.id}: settings_schema cannot be exported as JSON Schema ({kind}); {ASK_THE_AUTHOR}"
        ) from None
    if (problem := schema_problem(schema)) is not None:
        raise PluginContractError(f"{p.id}: the settings schema {problem}; {ASK_THE_AUTHOR}")
    return p
