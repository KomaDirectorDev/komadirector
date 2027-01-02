"""Project data model (project.json).

JSON keys are camelCase (`durationFrames`, `elapsedSec`), Python attributes snake_case.
Every path stored in a project is relative to the project folder and uses forward slashes,
so a project still opens after its folder is moved (`AGENTS.md`, principle 5).
"""

from __future__ import annotations

import itertools
import math
from functools import lru_cache
from pathlib import PurePosixPath, PureWindowsPath
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.alias_generators import to_camel

from ..plugins.contract import ClipFit, ClipRetime, GapClass, Intent


@lru_cache(maxsize=16384)  # every save checks every path of the project again
def check_relative(value: str) -> str:
    """Accept only a relative path that stays inside the project folder."""
    if not value:
        raise ValueError("path is empty")
    if "\\" in value:
        raise ValueError(f"path must use forward slashes: {value!r}")
    if (
        PurePosixPath(value).is_absolute()
        or PureWindowsPath(value).is_absolute()
        or PureWindowsPath(value).drive
    ):
        raise ValueError(f"path must be relative to the project folder: {value!r}")
    if any(part == ".." for part in PurePosixPath(value).parts):
        raise ValueError(f"path must not leave the project folder: {value!r}")
    return value


RelPath = Annotated[str, AfterValidator(check_relative)]
"""A path relative to the project folder, with forward slashes."""

PairNote = Literal["boils", "drifts", "ok"]
GapTransition = Literal["cut", "fade", "zoom"]
"""A plain timeline transition that stands in for generated frames (FR-14)."""


class _Model(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        json_schema_serialization_defaults_required=True,
        extra="forbid",
        validate_assignment=True,
    )


class ProjectSettings(_Model):
    width: int = Field(1080, gt=0)
    height: int = Field(1920, gt=0)
    fps: int = Field(30, gt=0)


class PreprocessStep(_Model):
    """One preprocessing step in a cut's pipeline (FR-11)."""

    id: str = Field(min_length=1)
    plugin_id: str = Field(min_length=1)
    settings: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True
    output: RelPath | None = None
    """Project-relative path in `derived/` produced by the last run of this step."""
    run_id: str | None = None
    """Run id that produced `output`."""


class Cut(_Model):
    id: str = Field(min_length=1)
    src: RelPath
    """The project's copy of the original image (never modified)."""
    name: str | None = None
    """Display name, usually the original file name."""
    derived: RelPath | None = None
    preprocess: list[PreprocessStep] = Field(default_factory=list)
    """Ordered per-cut preprocessing pipeline (FR-11)."""

    @model_validator(mode="after")
    def _check_preprocess_ids(self) -> Cut:
        step_ids = [s.id for s in self.preprocess]
        duplicates = sorted({i for i in step_ids if step_ids.count(i) > 1})
        if duplicates:
            raise ValueError(f"duplicate preprocess step ids on cut {self.id!r}: {duplicates}")
        return self


class Prompt(_Model):
    """The texts a gap is generated from, written by the user or drafted by a prompt plugin."""

    text: str = ""
    by: str | None = None
    """Who wrote `text`: None for the user, or a plugin reference such as "template@1"."""
    negative: str = ""
    """What must not appear in the generated frames (format v11)."""


class Run(_Model):
    """One generation run (FR-19). The plugin is referenced as "<id>@<version>"."""

    plugin: str = Field(min_length=1)
    settings: dict[str, Any] = Field(default_factory=dict)
    seed: int | None = None
    outputs: list[RelPath] = Field(default_factory=list)
    elapsed_sec: float | None = Field(None, ge=0)


class GapClassInfo(_Model):
    """A gap's class and where it came from."""

    value: GapClass
    by: str | None = None
    """None when the author set it; otherwise the plugin that computed it, as "<id>@<version>"."""
    run_id: str | None = None
    """The run that computed it (its record is `runs/<run id>.json`)."""


class Key(_Model):
    """A cut or accepted run output located in its parent gap."""

    id: str = Field(min_length=1)
    kind: Literal["cut", "output"] = "output"
    """What `source` names: a cut id, or a project-relative path to an accepted run output."""
    source: str = Field(min_length=1)
    run_id: str | None = None
    parent_gap_id: str | None = None
    depth: int = Field(0, ge=0)
    time_frames: int = Field(0, ge=0)

    @model_validator(mode="after")
    def _validate_source(self) -> Key:
        if self.kind == "output":
            check_relative(self.source)
        return self


CLIP_MEDIA_TYPES = {
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
}
"""File types a gap's clip may have (FR-15), by lower-case extension; `GET /clip/file` serves these."""


class ClipUpscale(_Model):
    """An enlarged copy of a gap's clip: one output of an `upscale` run of that gap, made from the clip.

    Export uses it in place of the clip; the clip itself stays, so removing the copy plays the original.
    """

    path: RelPath
    """Project-relative clip file of an upscale run, of a type in `CLIP_MEDIA_TYPES`."""
    plugin: str
    """The upscale plugin that made it, as "<id>@<version>"."""
    run_id: str | None = None
    frames: int | None = Field(None, gt=0)
    fps: int | None = Field(None, gt=0)
    width: int | None = Field(None, gt=0)
    height: int | None = Field(None, gt=0)


class GapClip(_Model):
    """The video clip that fills a gap (FR-15): one output of a motion run of that gap.

    Frame count, frame rate and size come from the motion plugin's result (`DATA_FRAMES`, ...) and are
    None when the plugin did not report them. When the plugin is registered, they were checked against its
    `MotionLimits` when the clip was set. On the timeline it is a `clip` item.
    """

    path: RelPath
    """Project-relative clip file, inside `runs/` or `gaps/`, of a type in `CLIP_MEDIA_TYPES`."""
    plugin: str | None = None
    """The motion plugin that made it, as "<id>@<version>"."""
    run_id: str | None = None
    frames: int | None = Field(None, gt=0)
    fps: int | None = Field(None, gt=0)
    width: int | None = Field(None, gt=0)
    height: int | None = Field(None, gt=0)
    upscaled: ClipUpscale | None = None
    """An enlarged copy that export uses instead (format v10)."""


class Gap(_Model):
    """The gap between cut `after` and cut `before`.

    A gap belongs to that pair of cuts. It is active while the two are adjacent in the cut order;
    after a reorder it is kept but inactive (its candidates no longer fit), and becomes active
    again if the pair is adjacent again.
    """

    after: str = Field(min_length=1)
    before: str = Field(min_length=1)
    prompt: Prompt = Field(default_factory=Prompt)
    runs: list[Run] = Field(default_factory=list)
    chosen: list[RelPath] = Field(default_factory=list)
    """Chosen candidates in playback order (FR-9)."""
    id: str | None = None
    parent_id: str | None = None
    left_key: str | None = None
    right_key: str | None = None
    children: list[Gap] = Field(default_factory=list)
    intent: Intent | None = None
    """The author's structured intent, stored with the gap."""
    intent_key_ids: list[str | None] = Field(default_factory=list)
    """Optional key links, indexed by intent step. Plugin inputs remain path-free."""
    pair_note: PairNote | None = None
    gap_class: GapClassInfo | None = None
    """same-shot | cut | large-motion, computed by a prompt plugin or set by the author."""
    transition: GapTransition | None = None
    """When set, the timeline plays this transition into cut `before` instead of the chosen frames."""
    clip: GapClip | None = None
    """The video clip that fills this gap instead of (or in addition to) chosen stills (format v9)."""

    def split_children(self) -> tuple[Gap, Gap] | None:
        """Return the children in playback order if they form a continuous split."""
        if len(self.children) != 2:
            return None
        left, right = self.children
        if left.after != self.after:
            left, right = right, left
        if left.after == self.after and left.before == right.after and right.before == self.before:
            return left, right
        return None


UnitFloat = Annotated[float, Field(ge=0, le=1)]
FocusPoint = Annotated[list[UnitFloat], Field(min_length=2, max_length=2)]
"""``[x, y]`` as fractions of an image's width and height."""
TimelineField = Literal["durationFrames", "motion", "focus", "transition", "fit", "retime"]
"""A timeline item property the author can edit (FR-14), by its JSON name. `motion` and `focus`
belong to image items, `fit` and `retime` to clip items."""
TimelineItemKind = Literal["image", "clip"]
IMAGE_FIELDS: frozenset[TimelineField] = frozenset({"motion", "focus"})
CLIP_FIELDS: frozenset[TimelineField] = frozenset({"fit", "retime"})


class TimelineItem(_Model):
    ref: str = Field(min_length=1)
    """A cut id, or a relative path to a chosen candidate."""
    duration_frames: int = Field(gt=0)
    motion: str = "static"
    """Camera motion preset (static, zoom_in, pan_rtl, tilt_down, ...); renderers ignore unknown names."""
    transition: str = "cut"
    """How this item starts: cut, fade, ..."""
    focus: FocusPoint | None = None
    """The point the camera motion centres on, as ``[x, y]`` fractions of the shown image; None: centre."""
    time_frames: int = Field(0, ge=0)
    edited: list[TimelineField] = Field(default_factory=list)
    """Properties the author set (FR-14). A rebuilt timeline keeps them instead of the automatic values."""
    kind: TimelineItemKind = "image"
    """`clip` (format v10): `ref` is the clip of a gap (`Gap.clip.path`), played for `duration_frames`
    with `fit` and `retime`; it has no camera motion or focus."""
    fit: ClipFit | None = None
    """Clip items: `contain` (letterbox) or `cover` (fill and crop). None on image items."""
    retime: ClipRetime | None = None
    """Clip items: `stretch` (all frames over the duration) or `hold` (own fps, last frame held)."""

    @model_validator(mode="after")
    def _check_edited(self) -> TimelineItem:
        if len(self.edited) != len(set(self.edited)):
            raise ValueError("timeline item lists an edited property twice")
        if self.kind == "clip":
            if self.fit is None or self.retime is None:
                raise ValueError("a clip item needs fit and retime")
            if self.motion != "static" or self.focus is not None or IMAGE_FIELDS & set(self.edited):
                raise ValueError("a clip item has no camera motion or focus")
        elif self.fit is not None or self.retime is not None or CLIP_FIELDS & set(self.edited):
            raise ValueError("fit and retime belong to clip items")
        return self


def retime_items(items: list[TimelineItem]) -> list[TimelineItem]:
    """Place timeline items back to back from frame zero, preserving their durations and edits."""
    starts = itertools.accumulate((item.duration_frames for item in items), initial=0)
    return [
        item if item.time_frames == start else item.model_copy(update={"time_frames": start})
        for item, start in zip(items, starts, strict=False)
    ]


class PageSplit(_Model):
    """One cut polygon on a segmented source page, in upright page pixel coordinates (FR-3)."""

    polygon: list[list[float]] = Field(min_length=3)
    """Ordered vertices ``[[x, y], ...]`` in pixels of the upright source page."""
    cut_id: str | None = None
    """The cut id in ``project.cuts`` produced from this split, if applied."""


class Page(_Model):
    """A source page imported for segmentation and split editing (FR-3)."""

    id: str = Field(min_length=1)
    src: RelPath
    """The project's copy of the source page under ``pages/`` (never modified)."""
    name: str | None = None
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    plugin: str | None = None
    """Segmentation plugin reference (``<id>@<version>``) that produced the splits, if any."""
    run_id: str | None = None
    """Job/run id of the segmentation run, for reproducibility."""
    splits: list[PageSplit] = Field(default_factory=list)


class Project(_Model):
    version: int
    settings: ProjectSettings = Field(default_factory=ProjectSettings)
    cuts: list[Cut] = Field(default_factory=list)
    gaps: list[Gap] = Field(default_factory=list)
    timeline: list[TimelineItem] = Field(default_factory=list)
    keys: list[Key] = Field(default_factory=list)
    pages: list[Page] = Field(default_factory=list)

    @field_validator("timeline")
    @classmethod
    def _retime_timeline(cls, items: list[TimelineItem]) -> list[TimelineItem]:
        # Starts are derived data. Repair stale starts in existing files and after filtering items.
        return retime_items(items)

    @model_validator(mode="after")
    def _check_references(self) -> Project:
        ids = [c.id for c in self.cuts]
        duplicates = sorted({i for i in ids if ids.count(i) > 1})
        if duplicates:
            raise ValueError(f"duplicate cut ids: {duplicates}")
        known = set(ids)
        for key in self.keys:
            if key.kind == "cut" and key.source not in known:
                raise ValueError(f"key refers to unknown cut {key.source!r}")
        pairs = [(g.after, g.before) for g in self.gaps]
        gaps = self.all_gaps()
        for gap in gaps:
            for ref in (gap.after, gap.before):
                if ref not in known and not any(k.id == ref for k in self.keys):
                    raise ValueError(f"gap refers to unknown cut or key {ref!r}")
            if gap.after == gap.before:
                raise ValueError(f"gap from key {gap.after!r} to itself")
        if len(pairs) != len(set(pairs)):
            raise ValueError("more than one root gap for the same pair of cuts")
        key_ids = [key.id for key in self.keys]
        if len(key_ids) != len(set(key_ids)):
            raise ValueError("duplicate key ids")
        gap_ids = [gap.id for gap in gaps if gap.id is not None]
        if len(gap_ids) != len(set(gap_ids)):
            raise ValueError("duplicate gap ids")
        known_keys = set(key_ids)
        for gap in gaps:
            for child in gap.children:
                if child.parent_id != gap.id:
                    raise ValueError("child gap parent_id does not match its parent")
                if child.after not in known_keys and child.after not in known:
                    raise ValueError(f"child gap refers to unknown key {child.after!r}")
                if child.before not in known_keys and child.before not in known:
                    raise ValueError(f"child gap refers to unknown key {child.before!r}")
        page_ids = [page.id for page in self.pages]
        dup_pages = sorted({i for i in page_ids if page_ids.count(i) > 1})
        if dup_pages:
            raise ValueError(f"duplicate page ids: {dup_pages}")
        seen_split_cuts: set[str] = set()
        for page in self.pages:
            for split in page.splits:
                for pt in split.polygon:
                    if len(pt) != 2:
                        raise ValueError(f"page {page.id!r} split vertex must be [x, y]")
                    x, y = pt
                    if not (math.isfinite(x) and math.isfinite(y)):
                        raise ValueError(f"page {page.id!r} split vertex must be finite")
                    if not (0 <= x <= page.width and 0 <= y <= page.height):
                        raise ValueError(
                            f"page {page.id!r} split vertex ({x}, {y}) outside {page.width}x{page.height}"
                        )
                if split.cut_id is not None:
                    if split.cut_id not in known:
                        raise ValueError(f"page {page.id!r} split refers to unknown cut {split.cut_id!r}")
                    if split.cut_id in seen_split_cuts:
                        raise ValueError(f"cut {split.cut_id!r} is referenced by more than one page split")
                    seen_split_cuts.add(split.cut_id)
        return self

    def key_tree_problems(self) -> list[str]:
        """Describe output keys whose declared parent splits are missing or unreachable."""
        # Older files can omit parentGapId.
        output_keys = [key for key in self.keys if key.kind == "output" and key.parent_gap_id is not None]
        if not output_keys:
            return []
        known_cuts = {cut.id for cut in self.cuts}
        known_keys = {key.id for key in self.keys}
        known_gaps = {gap.id for gap in self.all_gaps()}
        # Include inactive cut pairs so a reorder can preserve their trees for later playback.
        pending = [gap for gap in self.gaps if gap.after in known_cuts and gap.before in known_cuts]
        reachable_splits: set[tuple[str | None, str]] = set()
        while pending:
            gap = pending.pop()
            children = gap.split_children()
            if children is not None and children[0].before in known_keys:
                reachable_splits.add((gap.id, children[0].before))
                pending.extend(children)
        problems: list[str] = []
        for key in output_keys:
            parent = key.parent_gap_id
            if parent not in known_gaps:
                problems.append(f"key {key.id!r} refers to unknown parent gap {parent!r}")
            elif (parent, key.id) not in reachable_splits:
                problems.append(f"key {key.id!r} is not reachable in its parent gap {parent!r}")
        return problems

    @staticmethod
    def _walk_gaps(gaps: list[Gap]) -> list[Gap]:
        return [g for gap in gaps for g in [gap, *Project._walk_gaps(gap.children)]]

    @staticmethod
    def gaps_within(gap: Gap) -> list[Gap]:
        """`gap` and every gap inside it."""
        return Project._walk_gaps([gap])

    def active_gaps(self) -> list[Gap]:
        """Gaps whose two cuts are adjacent in the current order, in cut order."""
        by_pair = {(g.after, g.before): g for g in self.gaps}
        ids = [c.id for c in self.cuts]
        return [by_pair[p] for p in itertools.pairwise(ids) if p in by_pair]

    def all_gaps(self) -> list[Gap]:
        return self._walk_gaps(self.gaps)

    def to_json_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json", by_alias=True, exclude_none=True)
