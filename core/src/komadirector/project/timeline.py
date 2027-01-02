"""Build a saved timeline from the current cut order and gap choices: cuts, chosen stills and gap clips."""

from __future__ import annotations

import contextlib
import hashlib
import logging
import math
import os
import secrets
import shutil
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from itertools import accumulate, groupby, pairwise
from pathlib import Path
from typing import Any, cast, get_args

from PIL import Image, ImageSequence
from pydantic import ValidationError

from ..fileio import replace_file
from ..images import MEDIA_TYPES, upright_size
from ..plugins import (
    ClipEntry,
    ClipFit,
    ClipRetime,
    ImageEntry,
    RenderTimeline,
    RenderTimelineV2,
    TimelineEntry,
)
from . import timing
from .errors import ProjectError
from .gaps import GapError, set_transition
from .model import (
    CLIP_FIELDS,
    IMAGE_FIELDS,
    Gap,
    GapClip,
    GapTransition,
    Key,
    Project,
    TimelineField,
    TimelineItem,
    retime_items,
)
from .pages import cut_work
from .store import OpenProject

log = logging.getLogger(__name__)

WIDE_ASPECT = 1.35
TALL_ASPECT = 0.65
SMALL_AREA = 0.12
CLIP_SECONDS = 2.0
"""Automatic length of a clip whose frame count or fps is unknown."""
CLIP_FIT: ClipFit = "contain"
CLIP_RETIME: ClipRetime = "stretch"


class TimelineError(ProjectError):
    """The project cannot currently be built into an image timeline, or an edit is invalid."""


class TimelineConflictError(TimelineError):
    """A timeline edit names an item that is not at that position any more."""


def _cut_preset(aspect: float, area_ratio: float, fps: int) -> tuple[str, int]:
    """Automatic duration and camera motion of a cut, from its aspect ratio and its share of the page."""
    seconds = 1.4 + 2.2 * math.sqrt(max(0.0, min(area_ratio, 1.0)))
    if aspect >= WIDE_ASPECT:
        motion = "pan_rtl"
        seconds += min(1.0, (aspect - WIDE_ASPECT) * 0.5)
    elif aspect <= TALL_ASPECT:
        motion = "tilt_down"
        seconds += min(1.0, (1 / aspect - 1 / TALL_ASPECT) * 0.5)
    elif area_ratio < SMALL_AREA:
        motion = "static"
    else:
        motion = "zoom_in"
    return motion, round(max(1.5, min(seconds, 5.0)) * fps)


def _gap_refs(gap: Gap, keys: Mapping[str, Key]) -> Iterator[str]:
    if not gap.children:
        yield from gap.chosen
        return

    split = gap.split_children()
    key = keys.get(split[0].before) if split is not None else None
    if split is None or key is None:
        raise TimelineError(f"cannot follow the key split between {gap.after!r} and {gap.before!r}")
    left, right = split

    # The parent retains its chosen list after a split. Use the accepted item as the
    # anchor, expanding its child gaps on either side without placing the key twice.
    if key.source in gap.chosen:
        anchor = gap.chosen.index(key.source)
        yield from gap.chosen[:anchor]
        remaining = gap.chosen[anchor + 1 :]
    else:
        remaining = gap.chosen
    yield from _gap_refs(left, keys)
    yield key.source
    yield from _gap_refs(right, keys)
    yield from remaining


def _image_aspect(op: OpenProject, rel: str, *, still: bool) -> float:
    try:
        with Image.open(op.resolve(rel)) as image:
            if image.format not in MEDIA_TYPES or (still and getattr(image, "is_animated", False)):
                raise TimelineError(f"unsupported timeline image: {rel!r}")
            width, height = upright_size(image)
    except (OSError, Image.DecompressionBombError) as e:
        raise TimelineError(f"cannot read timeline image {rel!r}: {e}") from e
    return width / height


def _gap_span_for_build(project: Project, gap: Gap, keys: Mapping[str, Key], default_frames: int) -> int:
    """Span in frames for a root gap with timed keys during timeline build."""
    existing = timing.root_gap_span(project, gap.after, gap.before)
    if existing is not None and timing.validate_gap_keys(gap, existing, keys, check_leaf_items=True) is None:
        return existing
    return timing.default_gap_span(gap, keys, default_frames)


@dataclass(frozen=True)
class _PlannedItem:
    ref: str
    transition: str
    duration_frames: int | None = None
    is_hold: bool = False
    timed_gap: tuple[str, str] | None = None
    """The root gap `(after, before)` of an item whose place follows the offsets of the gap's keys."""
    is_key: bool = False
    key_moves: bool = False
    """A key that a build gives another offset than the saved one."""


def _placed_keys(project: Project) -> dict[str, Key]:
    """Every key by id, placed as a build plays it: see `timing.fit_key_times`.

    Only keys of gaps that play key-timed stills can move; the others are not shown.
    """
    keys = {key.id: key for key in project.keys}
    for gap in project.active_gaps():
        if gap.transition is None and gap.clip is None and timing.gap_has_timed_keys(gap, keys):
            keys = timing.fit_key_times(
                gap,
                keys,
                timing.image_frames(project.settings.fps),
                span=timing.root_gap_span(project, gap.after, gap.before),
            )
    return keys


def _auto_plan(op: OpenProject) -> list[_PlannedItem]:
    """What the automatic timeline shows, in order, with transitions and key-timed spans.

    The cut order with the chosen gap images. A gap filled by a plain transition plays no
    frames; its transition goes into cut `before` instead. A gap with a clip plays the clip
    instead of its chosen stills, which stay in the gap. No image is read.
    """
    project = op.project
    keys = _placed_keys(project)
    moved = {key.id for key in project.keys if keys[key.id] != key}
    gaps = {gap.after: gap for gap in project.active_gaps()}
    default_frames = timing.image_frames(project.settings.fps)
    plan: list[_PlannedItem] = []
    entering = "cut"
    for cut in project.cuts:
        plan.append(_PlannedItem(ref=cut.id, transition=entering))
        entering = "cut"
        gap = gaps.get(cut.id)
        if gap is None:
            continue
        if gap.transition is not None:
            # The chosen frames stay in the gap but do not play; cut `before` comes next.
            entering = gap.transition
        elif gap.clip is not None:
            plan.append(_PlannedItem(ref=gap.clip.path, transition="cut"))
        elif timing.gap_has_timed_keys(gap, keys):
            span = _gap_span_for_build(project, gap, keys, default_frames)
            for spec in timing.layout_timed_gap(gap, cut.id, span, keys):
                plan.append(
                    _PlannedItem(
                        ref=spec.ref,
                        transition="cut",
                        duration_frames=spec.duration_frames,
                        is_hold=spec.is_hold,
                        timed_gap=(gap.after, gap.before),
                        is_key=spec.key_id is not None,
                        key_moves=spec.key_id in moved,
                    )
                )
        else:
            plan.extend(_PlannedItem(ref=ref, transition="cut") for ref in _gap_refs(gap, keys))
    return plan


def clip_gaps(project: Project) -> dict[str, Gap]:
    """Gaps with a clip, by the clip's path: a timeline ref that is one of these is a clip item."""
    return {gap.clip.path: gap for gap in project.all_gaps() if gap.clip is not None}


def _clip_frames(op: OpenProject, clip: GapClip) -> int:
    """Automatic length of a clip item: its own playback time at the project's fps."""
    fps = op.project.settings.fps
    if clip.frames is None or clip.fps is None:
        return max(1, round(CLIP_SECONDS * fps))
    return rescale_frames(clip.frames, fps, clip.fps)


def _auto_item(op: OpenProject, ref: str, transition: str = "cut", *, read: bool = True) -> TimelineItem:
    """The automatic item for `ref` (at frame 0), timed by the storyboard presets. Reads its image.

    Without `read` no image is read, and a cut gets one frame and no motion instead of its own.

    A gap's clip is a clip item that lasts the clip's own playback time, letterboxed and stretched.
    """
    fps = op.project.settings.fps
    clip_gap = clip_gaps(op.project).get(ref)
    if clip_gap is not None and clip_gap.clip is not None:
        return TimelineItem(
            ref=ref,
            kind="clip",
            duration_frames=_clip_frames(op, clip_gap.clip),
            transition=transition,
            fit=CLIP_FIT,
            retime=CLIP_RETIME,
        )
    cut = next((cut for cut in op.project.cuts if cut.id == ref), None)
    if cut is not None and not read:
        motion, duration = "static", 1
    elif cut is not None:
        aspect = _image_aspect(op, cut.derived or cut.src, still=False)
        # Imported cuts have no source page geometry. Treat each as a whole panel.
        motion, duration = _cut_preset(aspect, 1.0, fps)
    else:
        if read:
            _image_aspect(op, ref, still=True)
        motion, duration = "static", timing.image_frames(fps)
    return TimelineItem(ref=ref, duration_frames=duration, motion=motion, transition=transition)


def _auto_items(op: OpenProject, plan: Iterable[_PlannedItem], *, read: bool = True) -> list[TimelineItem]:
    """The automatic timeline items of `plan` without the author's edits (`read` as in `_auto_item`)."""
    items: list[TimelineItem] = []
    for entry in plan:
        if entry.is_hold and entry.duration_frames is not None:
            items.append(
                TimelineItem(
                    ref=entry.ref,
                    duration_frames=entry.duration_frames,
                    motion="static",
                    transition=entry.transition,
                )
            )
        else:
            item = _auto_item(op, entry.ref, entry.transition, read=read)
            if entry.duration_frames is not None:
                item = item.model_copy(update={"duration_frames": entry.duration_frames})
            items.append(item)
    return items


def _keys(refs: Iterable[str]) -> Iterator[tuple[str, int]]:
    """Key each ref by itself and how many equal refs come before it."""
    seen: dict[str, int] = {}
    for ref in refs:
        count = seen.get(ref, 0)
        seen[ref] = count + 1
        yield ref, count


def _occurrences(items: list[TimelineItem]) -> Iterator[tuple[tuple[str, int], TimelineItem]]:
    """Key each item by its ref and how many items with that ref come before it."""
    return zip(_keys(item.ref for item in items), items, strict=True)


_ATTRS: dict[TimelineField, str] = {
    "durationFrames": "duration_frames",
    "motion": "motion",
    "focus": "focus",
    "transition": "transition",
    "fit": "fit",
    "retime": "retime",
}
"""JSON name -> attribute of each editable timeline property."""


def _with_edits(item: TimelineItem, source: TimelineItem, fields: Iterable[TimelineField]) -> TimelineItem:
    """`item` with `fields` taken from `source`, recorded as edited by the author."""
    fields = list(fields)
    update: dict[str, Any] = {_ATTRS[field]: getattr(source, _ATTRS[field]) for field in fields}
    update["edited"] = [field for field in _ATTRS if field in fields]
    return item.model_copy(update=update)


def _save_timeline(
    op: OpenProject,
    timeline: list[TimelineItem],
    keys: list[Key] | None = None,
) -> bool:
    timeline = retime_items(timeline)
    if timeline == op.project.timeline and (keys is None or keys == op.project.keys):
        return False
    update: dict[str, Any] = {"timeline": timeline}
    if keys is not None:
        update["keys"] = keys
    updated = op.project.model_copy(update=update)
    op.replace(updated)
    return True


def _keys_out_of_place(plan: Sequence[_PlannedItem], items: Sequence[TimelineItem]) -> bool:
    """Whether a build would move a key of one key-timed gap, or the end of the gap.

    `plan` and `items` are the same images of that gap. Only the keys and the gap's length count: how
    the images between two keys share their frames can be an edit of the author's.
    """
    planned = shown = 0
    for entry, item in zip(plan, items, strict=True):
        if entry.is_key and (entry.key_moves or planned != shown):
            return True
        planned += entry.duration_frames or 0
        shown += item.duration_frames
    return planned != shown


def out_of_date(op: OpenProject) -> bool:
    """Whether a build would change the items, transitions or key places of the saved timeline.

    Compares the timeline with what it is built from, never with a list of changes, so taking a change
    back (an undo) also ends it. It is out of date when a build would change

    - its items or their order (cuts, chosen images, clips, accepted keys),
    - a transition,
    - where a key of a gap starts, its saved offset, or the length of a gap with such keys,

    and when a project with cuts has no timeline yet. Author edits never make it out of date: a build keeps
    them where nothing of this list changed. No image is read, because every project view asks this: a cut
    whose image got another shape is not noticed, although a build can give it another automatic duration
    and motion. A project whose gaps cannot be followed (a broken key split) counts as out of date: a build
    reports why.
    """
    items = op.project.timeline
    try:
        plan = _auto_plan(op)
    except TimelineError:
        return True
    if [item.ref for item in items] != [entry.ref for entry in plan]:
        return True
    pairs = list(zip(plan, items, strict=True))
    if any("transition" not in item.edited and item.transition != entry.transition for entry, item in pairs):
        return True
    for gap, group in groupby(pairs, key=lambda pair: pair[0].timed_gap):
        entries, shown = zip(*group, strict=True)
        if gap is not None and _keys_out_of_place(entries, shown):
            return True
    return False


@dataclass(frozen=True)
class DroppedEdit:
    """Author edits of one item that a rebuild could not keep: `edited` names the properties.

    The item is no longer on the timeline, or the keys of its gap give it another duration.
    """

    ref: str
    edited: list[TimelineField]


@dataclass(frozen=True)
class TimelineBuild:
    changed: bool
    """Whether the saved project changed."""
    dropped: list[DroppedEdit]


def _gap_ranges(project: Project, items: Sequence[TimelineItem]) -> dict[tuple[str, str], range]:
    """The items between each two cuts that follow each other on `items`, whatever their order is now.

    A later item of the same cut is a hold inside a gap.
    """
    cut_ids = {cut.id for cut in project.cuts}
    places: dict[str, int] = {}
    for index, item in enumerate(items):
        if item.ref in cut_ids:
            places.setdefault(item.ref, index)
    return {(a, b): range(places[a] + 1, places[b]) for a, b in pairwise(places)}


def _sources(project: Project, old: Sequence[TimelineItem], new: Sequence[TimelineItem]) -> dict[int, int]:
    """Which item of `old` each item of `new` continues, by index.

    An item continues one with the same ref: a cut itself, else one in the gap between the same two cuts,
    else any that is left. Equal refs are taken in their order.
    """
    old_gaps, new_gaps = _gap_ranges(project, old), _gap_ranges(project, new)
    inside_old = {index for indices in old_gaps.values() for index in indices}
    inside_new = {index for indices in new_gaps.values() for index in indices}
    found: dict[int, int] = {}

    def match(new_indices: Iterable[int], old_indices: Iterable[int]) -> None:
        used = set(found.values())
        free: dict[str, list[int]] = {}
        for index in old_indices:
            if index not in used:
                free.setdefault(old[index].ref, []).append(index)
        for index in new_indices:
            if index not in found and free.get(new[index].ref):
                found[index] = free[new[index].ref].pop(0)

    match(
        (i for i in range(len(new)) if i not in inside_new),
        (i for i in range(len(old)) if i not in inside_old),
    )
    for pair, indices in new_gaps.items():
        match(indices, old_gaps.get(pair, ()))
    match(range(len(new)), range(len(old)))
    return found


def _saved_by_author(op: OpenProject) -> list[TimelineItem]:
    """The saved timeline, with the durations marked as edited that come from a gap length set earlier.

    `set_gap_duration` marks them itself now. Earlier versions did not, but spread the length evenly: a gap
    without timed keys and without any marked duration, that lasts longer or shorter than by itself and is
    spread exactly like that, got its length from the author. Nothing else is taken for an edit.
    """
    items = list(op.project.timeline)
    keys = {key.id: key for key in op.project.keys}
    roots = {(gap.after, gap.before): gap for gap in op.project.gaps}
    clips = clip_gaps(op.project)
    cut_ids = {cut.id for cut in op.project.cuts}
    for pair, indices in _gap_ranges(op.project, items).items():
        inside = [items[i] for i in indices]
        root = roots.get(pair)
        if any("durationFrames" in item.edited for item in inside):
            continue
        if root is not None and timing.gap_has_timed_keys(root, keys):
            continue
        if any(item.kind == "clip" and item.ref not in clips for item in inside):
            continue  # the clip was replaced: how long it was by itself is not known any more
        if any(item.ref in cut_ids for item in inside):
            continue  # a hold: the keys of a gap that is gone made it
        automatic = [_auto_item(op, item.ref, read=False).duration_frames for item in inside]
        durations = [item.duration_frames for item in inside]
        total = sum(durations)
        if total != sum(automatic) and durations == timing.distribute_even(total, len(durations)):
            for index in indices:
                items[index] = _with_duration_edited(items[index])
    return items


def _with_duration_edited(item: TimelineItem) -> TimelineItem:
    """`item` with its duration marked as set by the author."""
    return _with_edits(item, item, {*item.edited, "durationFrames"})


def _with_author_edits(
    op: OpenProject, plan: Sequence[_PlannedItem], rebuilt: Sequence[TimelineItem]
) -> tuple[list[TimelineItem], list[DroppedEdit], dict[int, int]]:
    """The items `rebuilt` from `plan` with the author's edits, the edits that are lost, and `_sources`."""
    saved = _saved_by_author(op)
    sources = _sources(op.project, saved, rebuilt)
    before = _gap_ranges(op.project, saved)
    same: set[int] = set()
    """Items of gaps in which nothing changed that decides their durations."""
    resized: set[int] = set()
    """Saved last items whose edit set the length of a gap with keys that now gets another one."""
    for pair, indices in _gap_ranges(op.project, rebuilt).items():
        entries = [plan[i] for i in indices]
        shown = [saved[i] for i in before.get(pair, ())]
        timed = any(entry.timed_gap for entry in entries)
        length = sum(rebuilt[i].duration_frames for i in indices)
        if timed and shown and length != sum(item.duration_frames for item in shown):
            resized.add(before[pair][-1])
        if [entry.ref for entry in entries] != [item.ref for item in shown]:
            continue
        if not timed or not _keys_out_of_place(entries, shown):
            same.update(indices)
    timeline: list[TimelineItem] = []
    dropped: list[DroppedEdit] = []
    for index, (entry, item) in enumerate(zip(plan, rebuilt, strict=True)):
        if index not in sources:
            timeline.append(item)
            continue
        source = saved[sources[index]]
        fields = list(source.edited)
        if index in same:
            item = item.model_copy(update={"duration_frames": source.duration_frames})
        elif (
            entry.timed_gap is not None
            and "durationFrames" in fields
            and (item.duration_frames != source.duration_frames or sources[index] in resized)
        ):
            # Inside a key-timed gap, durations follow key offsets and leaf spans.
            fields.remove("durationFrames")
            dropped.append(DroppedEdit(item.ref, ["durationFrames"]))
        timeline.append(_with_edits(item, source, fields) if fields else item)
    kept = set(sources.values())
    dropped += [
        DroppedEdit(item.ref, list(item.edited))
        for index, item in enumerate(saved)
        if item.edited and index not in kept
    ]
    return timeline, dropped, sources


def _after_build(op: OpenProject) -> tuple[Project, dict[int, int]]:
    """The project as a build would leave it, and `_sources` of its timeline. Reads no image, so cuts last
    one frame: for checks inside gaps only."""
    plan = _auto_plan(op)
    timeline, _, sources = _with_author_edits(op, plan, _auto_items(op, plan, read=False))
    placed = _placed_keys(op.project)
    keys = [placed[key.id] for key in op.project.keys]
    return op.project.model_copy(update={"timeline": retime_items(timeline), "keys": keys}), sources


def _refusal(
    op: OpenProject, refused: TimelineError, again: Callable[[Project, dict[int, int]], object]
) -> TimelineError:
    """What to tell the user about an edit that the saved timeline does not allow.

    On a timeline that is out of date `refused` can be about places that the user cannot see. Then `again`
    makes the same edit on the project as a build would leave it (`_after_build`): when that works, a build
    is what helps, and otherwise its reason is the one that stays true.
    """
    if not out_of_date(op):
        return refused
    try:
        planned, sources = _after_build(op)
    except TimelineError:
        return refused  # a build fails as well, and says why
    try:
        again(planned, sources)
    except TimelineError as reason:
        log.info("timeline edit refused: a build would not allow it either")
        return reason
    log.info("timeline edit refused: it needs a build first")
    return TimelineError(
        "The timeline is out of date, and this change does not fit until it is built again. "
        "Rebuild the timeline, then make this change again. Nothing was changed."
    )


def build_timeline(op: OpenProject) -> TimelineBuild:
    """Replace the timeline atomically.

    Properties the author edited (FR-14) are kept for every item that is still on the rebuilt
    timeline (`_sources`). A gap that plays the same images between the same cuts, with its keys in the
    same places and its length unchanged, keeps all its durations. Elsewhere the keys of a gap decide.
    A key that is too early for the images before it moves later, so that each has a frame; its new
    offset is saved with the timeline (docs/plan.md §7, rule 5).
    Edits that cannot be kept (an image no longer chosen, a gap filled by a transition, another duration
    between keys) are reported in `dropped`.
    """
    plan = _auto_plan(op)
    timeline, dropped, _ = _with_author_edits(op, plan, _auto_items(op, plan))
    placed = _placed_keys(op.project)
    saved_keys = [placed[key.id] for key in op.project.keys]
    moved = sum(new != old for new, old in zip(saved_keys, op.project.keys, strict=True))
    project = op.project
    changed = _save_timeline(op, timeline, saved_keys)
    if moved and op.history.redo:
        # Only the offsets that this build gives its keys: a Redo of a removal is not refused for them.
        placed_only = project.model_copy(update={"keys": saved_keys})
        op.history = op.history.keys_placed(cut_work(project), cut_work(placed_only))
    if dropped:
        log.info("timeline build could not keep the edits of %d items", len(dropped))
    if moved:
        log.info("timeline build moved %d keys to make room for the images before them", moved)
    return TimelineBuild(changed, dropped)


def transition_gap(op: OpenProject, timeline: list[TimelineItem], index: int) -> tuple[str, str] | None:
    """The gap `(after, before)` that sets the transition into item `index`, if any.

    That is the gap between the previous item and this one when both are adjacent cuts, so the gap
    plays no frames between them: it is empty, or filled by a plain transition. Editing that item's
    transition edits the gap, so Fill and the timeline show one value.
    """
    if index <= 0 or index >= len(timeline):
        return None
    pair = (timeline[index - 1].ref, timeline[index].ref)
    return pair if pair in set(pairwise(cut.id for cut in op.project.cuts)) else None


def _with_duration(
    project: Project, index: int, duration_frames: int
) -> tuple[list[TimelineItem], list[Key] | None]:
    """The timeline of `project` with item `index` lasting `duration_frames`, and its keys when one moves.

    Raises:
        TimelineError: The gap of the item or its keys do not allow it (docs/plan.md §7).
    """
    timeline = list(project.timeline)
    delta = duration_frames - timeline[index].duration_frames
    timeline[index] = timeline[index].model_copy(update={"duration_frames": duration_frames})
    gap_info = timing.timeline_item_gap(project, index, timeline)
    if gap_info is None:
        return timeline, None
    root_gap, gap_start, gap_end = gap_info
    updated_keys: list[Key] | None = None
    keys_map = {k.id: k for k in project.keys}
    if timing.gap_has_timed_keys(root_gap, keys_map) and not timing.gap_all_keys_timed(root_gap, keys_map):
        raise TimelineError(
            f"gap {root_gap.after!r} -> {root_gap.before!r} has a key without an offset; "
            "rebuild the timeline first"
        )
    old_span = sum(it.duration_frames for it in project.timeline[gap_start:gap_end])
    if index == gap_end - 1:
        # Rule (2): editing the last item moves the gap's end and ripples.
        new_span = old_span + delta
        if timing.gap_has_timed_keys(root_gap, keys_map):
            err = timing.validate_gap_keys(root_gap, new_span, keys_map)
            if err is not None:
                raise TimelineError(err)
    else:
        # Rule (2) & (4): move only the next boundary in this gap; gap length stays fixed.
        next_item = timeline[index + 1]
        next_dur = next_item.duration_frames - delta
        next_key = next(
            (
                k
                for k in project.keys
                if k.source == next_item.ref
                and (parent_info := timing.find_key_parent(project, k.id)) is not None
                and parent_info[0].after == root_gap.after
                and parent_info[0].before == root_gap.before
            ),
            None,
        )
        if next_dur < 1:
            if next_key is not None:
                raise TimelineError(
                    f"cannot move key {next_key.id!r}: not enough frames before the next boundary"
                )
            raise TimelineError("cannot lengthen item: next item in gap needs at least 1 frame")
        timeline[index + 1] = next_item.model_copy(update={"duration_frames": next_dur})
        # In a gap whose keys no build has given an offset (0), the keys follow the images.
        if next_key is not None and timing.gap_has_timed_keys(root_gap, keys_map):
            shifted_children = set(timing.keys_starting_at(root_gap, next_key.id, keys_map))
            updated_keys = []
            for k in project.keys:
                if k.id == next_key.id:
                    updated_keys.append(k.model_copy(update={"time_frames": k.time_frames + delta}))
                elif k.id in shifted_children:
                    updated_keys.append(k.model_copy(update={"time_frames": k.time_frames - delta}))
                else:
                    updated_keys.append(k)
            updated_map = {k.id: k for k in updated_keys}
            err = timing.validate_gap_keys(root_gap, old_span, updated_map)
            if err is not None:
                raise TimelineError(err)
    return timeline, updated_keys


def edit_item(
    op: OpenProject,
    index: int,
    ref: str,
    changes: Mapping[TimelineField, Any],
    reset: Iterable[TimelineField] = (),
) -> bool:
    """Set (`changes`) or restore to automatic (`reset`) properties of timeline item `index` (FR-14).

    `ref` must match the item, so an edit made against an outdated timeline is refused. A changed
    duration moves every later item by the difference. The transition into a cut that directly
    follows its gap is the gap's (`transition_gap`): it is saved on the gap, and a reset clears it.
    Return whether the saved project changed.
    """
    reset = list(dict.fromkeys(reset))
    changes = dict(changes)
    timeline = list(op.project.timeline)
    if not 0 <= index < len(timeline) or timeline[index].ref != ref:
        raise TimelineConflictError(f"timeline item {index} is not {ref!r}; reload the timeline")
    if not changes and not reset:
        raise TimelineError("nothing to change")
    both = sorted(set(changes) & set(reset))
    if both:
        raise TimelineError(f"cannot both set and reset {', '.join(both)}")

    is_clip = timeline[index].kind == "clip"
    wrong = sorted((set(changes) | set(reset)) & (IMAGE_FIELDS if is_clip else CLIP_FIELDS))
    if wrong:
        raise TimelineError(f"{'a clip' if is_clip else 'an image'} item has no {', '.join(wrong)}")

    gap = transition_gap(op, timeline, index)
    gap_transition: str | None = None
    to_gap = gap is not None and ("transition" in changes or "transition" in reset)
    if to_gap:
        gap_transition = changes.pop("transition", None)
        reset = [field for field in reset if field != "transition"]
        if gap_transition is not None and gap_transition not in get_args(GapTransition):
            allowed = ", ".join(get_args(GapTransition))
            raise TimelineError(f"the transition between two cuts is set on their gap: one of {allowed}")
        if gap_transition == "cut":
            # A plain cut between two cuts is what an unset gap plays: clear the gap's transition, so
            # it does not keep hiding the gap's chosen frames and can be set again from Fill.
            gap_transition = None

    old_item = timeline[index]
    item = old_item
    if reset:
        key = list(_occurrences(timeline))[index][0]
        plan = _auto_plan(op)
        plan_by_occ = dict(zip(_keys(entry.ref for entry in plan), plan, strict=True))
        if key not in plan_by_occ:
            raise TimelineError(
                f"{ref!r} is not on the automatic timeline any more; rebuild the timeline first"
            )
        planned = plan_by_occ[key]
        if planned.is_hold and planned.duration_frames is not None:
            auto = TimelineItem(
                ref=ref,
                duration_frames=planned.duration_frames,
                motion="static",
                transition=planned.transition,
            )
        else:
            # Only this item's image is read, so another unreadable image does not block the reset.
            auto = _auto_item(op, ref, planned.transition)
            if planned.duration_frames is not None:
                auto = auto.model_copy(update={"duration_frames": planned.duration_frames})
        restored = {_ATTRS[field]: getattr(auto, _ATTRS[field]) for field in reset}
        item = item.model_copy(update=restored)
    kept = [field for field in item.edited if field not in reset]
    item = item.model_copy(update={_ATTRS[field]: value for field, value in changes.items()})
    try:
        item = TimelineItem.model_validate(_with_edits(item, item, [*kept, *changes]).model_dump())
    except ValidationError as e:
        raise TimelineError(str(e)) from e

    updated_keys: list[Key] | None = None
    if item.duration_frames != old_item.duration_frames:
        frames = item.duration_frames

        def again(planned: Project, sources: dict[int, int]) -> None:
            at = next((new for new, old in sources.items() if old == index), None)
            if at is None:
                raise TimelineError(
                    f"{ref!r} is no longer part of its gap: the next build takes it off the timeline"
                )
            _with_duration(planned, at, frames)

        try:
            timeline, updated_keys = _with_duration(op.project, index, frames)
        except TimelineError as e:
            raise _refusal(op, e, again) from e

    timeline[index] = item
    if to_gap and gap is not None:
        before = op.project
        try:
            set_transition(op, *gap, cast(GapTransition | None, gap_transition), timeline)
        except GapError as e:
            raise TimelineError(str(e)) from e
        return op.project != before
    return _save_timeline(op, timeline, updated_keys)


def _with_gap_duration(project: Project, after: str, before: str, duration_frames: int) -> list[TimelineItem]:
    """The timeline of `project` with root gap `(after, before)` lasting `duration_frames`.

    Raises:
        TimelineError: The gap is not on the timeline, or its keys or images do not allow it.
    """
    timeline = list(project.timeline)
    bounds = timing.root_gap_slice(project, after, before, timeline)
    if bounds is None:
        raise TimelineError(f"gap {after!r} -> {before!r} is not on the timeline; build the timeline first")
    gap_start, gap_end = bounds
    if gap_start == gap_end:
        raise TimelineError(f"gap {after!r} -> {before!r} has no items on the timeline")

    root_gap = next((g for g in project.gaps if g.after == after and g.before == before), None)
    keys_map = {k.id: k for k in project.keys}
    if root_gap is not None and timing.gap_has_timed_keys(root_gap, keys_map):
        err = timing.validate_gap_keys(root_gap, duration_frames, keys_map, check_leaf_items=True)
        if err is not None:
            raise TimelineError(err)

    old_span = sum(item.duration_frames for item in timeline[gap_start:gap_end])
    if duration_frames == old_span:
        return timeline
    delta = duration_frames - old_span

    # Find the last leaf slice: starts at the last accepted key inside this gap, or at gap_start.
    key_sources = {
        k.source
        for k in project.keys
        if root_gap is not None
        and (parent_info := timing.find_key_parent(project, k.id)) is not None
        and parent_info[0].after == root_gap.after
        and parent_info[0].before == root_gap.before
    }
    last_leaf_start = gap_start
    for idx in range(gap_end - 1, gap_start - 1, -1):
        if timeline[idx].ref in key_sources:
            last_leaf_start = idx
            break

    leaf_items = timeline[last_leaf_start:gap_end]
    leaf_span = sum(it.duration_frames for it in leaf_items)
    new_leaf_span = leaf_span + delta
    if new_leaf_span < len(leaf_items):
        min_gap = old_span - leaf_span + len(leaf_items)
        raise TimelineError(
            f"gap {after!r} -> {before!r} needs at least {min_gap} frames "
            f"for its items (got {duration_frames})"
        )

    marked = ["durationFrames" in it.edited for it in leaf_items]
    even = [it.duration_frames for it in leaf_items] == timing.distribute_even(leaf_span, len(leaf_items))
    if not any(marked) or (all(marked) and even) or leaf_items[-1].duration_frames + delta < 1:
        durations = timing.distribute_even(new_leaf_span, len(leaf_items))
    else:
        # The author trimmed these images: only the last one changes.
        last_leaf_start = gap_end - 1
        durations = [leaf_items[-1].duration_frames + delta]
    timeline[last_leaf_start:gap_end] = [
        _with_duration_edited(it.model_copy(update={"duration_frames": dur}))
        for it, dur in zip(timeline[last_leaf_start:gap_end], durations, strict=True)
    ]
    return timeline


def set_gap_duration(op: OpenProject, after: str, before: str, duration_frames: int) -> bool:
    """Set the total length of root gap ``(after, before)`` on the timeline (docs/plan.md §7, rule 1 & 3).

    Every later item ripples by the difference and accepted keys keep their offsets inside the gap.
    Refuses shortening that puts any key outside its gap or out of order, naming the key. The items that
    share the new length, or only the last one where the author trimmed some, count as edited, so a rebuild
    keeps it or reports it.
    """
    if duration_frames <= 0:
        raise TimelineError("gap duration must be at least 1 frame")

    def again(planned: Project, _sources: dict[int, int]) -> None:
        bounds = timing.root_gap_slice(planned, after, before)
        if bounds is None or bounds[0] == bounds[1]:
            raise TimelineError("this gap has no length to set: the next build plays nothing in it")
        _with_gap_duration(planned, after, before, duration_frames)

    try:
        timeline = _with_gap_duration(op.project, after, before, duration_frames)
    except TimelineError as e:
        raise _refusal(op, e, again) from e
    return _save_timeline(op, timeline)


RENDERS_FOLDER = "renders"


def rescale_frames(duration_frames: int, fps: int, project_fps: int) -> int:
    """A duration in project frames as frames at `fps`, so playback time stays the same.

    Rounds half up and never returns less than one frame.
    """
    return max(1, (2 * duration_frames * fps + project_fps) // (2 * project_fps))


def rescale_sequence(durations: list[int], fps: int, project_fps: int) -> list[int]:
    """Back-to-back durations in project frames as frames at `fps`, keeping the total time.

    Rounding each item on its own drifts: 100 items of 3 frames at 30 fps would be 100 * 2 = 200
    frames at 24 fps instead of 240. So the cumulative end of each item is rounded (half up) and an
    item lasts from the previous end to its own, which keeps every end within half a frame of its
    exact time and the total within half a frame of the exact total (while no item needs lengthening).

    Every item still gets at least one frame. When an item would round to nothing it takes one frame
    and the items after it give that frame back as soon as they can, so the total stays
    `max(rescale_frames(total), len(durations))`: when there are fewer output frames than items,
    every item gets exactly one frame and the sequence is longer than its time.
    """
    count = len(durations)
    if count == 0:
        return []
    total = max(rescale_frames(sum(durations), fps, project_fps), count)
    ends: list[int] = []
    previous = 0
    for index, elapsed in enumerate(accumulate(durations)):
        rounded = (2 * elapsed * fps + project_fps) // (2 * project_fps)
        # At least one frame for this item, and at least one frame left for each item after it.
        end = min(max(rounded, previous + 1), total - (count - 1 - index))
        ends.append(end)
        previous = end
    return [end - start for start, end in zip([0, *ends[:-1]], ends, strict=True)]


def _rendered_clip(clip: GapClip) -> GapClip:
    """The clip as export plays it: its upscaled copy when it has one."""
    up = clip.upscaled
    if up is None:
        return clip
    return GapClip(
        path=up.path,
        plugin=up.plugin,
        run_id=up.run_id,
        frames=up.frames if up.frames is not None else clip.frames,
        fps=up.fps if up.fps is not None else clip.fps,
        width=up.width,
        height=up.height,
    )


def render_image_paths(project: Project) -> list[str]:
    """Project-relative media the rendered video is made from, in timeline order: cut images, chosen
    stills, and for a clip the clip and, when it has one, the upscaled copy the renderer reads."""
    cuts = {cut.id: cut.derived or cut.src for cut in project.cuts}
    clips = clip_gaps(project)
    paths: list[str] = []
    for item in project.timeline:
        gap = clips.get(item.ref) if item.kind == "clip" else None
        paths.append(cuts.get(item.ref, item.ref))
        if gap is not None and gap.clip is not None and gap.clip.upscaled is not None:
            paths.append(gap.clip.upscaled.path)
    return paths


def _probe_clip(path: Path) -> tuple[int, int, int, int] | None:
    """Frames, fps, width and height of a GIF or WebP clip, read with Pillow; None for other types."""
    try:
        with Image.open(path) as clip:
            if clip.format not in ("GIF", "WEBP"):
                return None
            durations = [int(frame.info.get("duration", 0)) for frame in ImageSequence.Iterator(clip)]
            width, height = clip.size
    except (OSError, Image.DecompressionBombError):
        return None
    mean = sum(durations) / len(durations) if durations else 0
    return len(durations), max(1, round(1000 / mean)) if mean > 0 else 10, width, height


def _file(op: OpenProject, item: TimelineItem, rel: str) -> Path:
    try:
        path = op.resolve(rel)
    except ProjectError as e:
        raise TimelineError(f"timeline item {item.ref!r}: {e}") from e
    if not path.is_file():
        raise TimelineError(f"timeline {item.kind} not found: {rel!r}; rebuild the timeline")
    return path


def _clip_entry(op: OpenProject, item: TimelineItem, gap: Gap | None, duration_frames: int) -> ClipEntry:
    if gap is None or gap.clip is None:
        raise TimelineError(
            f"timeline clip {item.ref!r} is not the clip of a gap any more; rebuild the timeline"
        )
    clip = _rendered_clip(gap.clip)
    path = _file(op, item, clip.path)
    known = (clip.frames, clip.fps, clip.width, clip.height)
    if None in known:
        probed = _probe_clip(path)
        if probed is None:
            raise TimelineError(
                f"the frame count, fps or size of clip {clip.path!r} is unknown"
                " (its plugin did not report them)"
            )
        known = tuple(k if k is not None else p for k, p in zip(known, probed, strict=True))  # type: ignore[assignment]
    frames, clip_fps, width, height = (int(v or 0) for v in known)
    assert item.fit is not None and item.retime is not None  # a clip item has both
    return ClipEntry(
        clip=path,
        duration_frames=duration_frames,
        frames=frames,
        fps=clip_fps,
        width=width,
        height=height,
        fit=item.fit,
        retime=item.retime,
        transition=item.transition,
        source=(gap.after, gap.before),
    )


def write_render_timeline(op: OpenProject, fps: int | None = None) -> str:
    """Write the saved timeline as a render timeline file and return its project-relative path.

    `render_timeline_text` makes the file's text and name; `publish_render_timeline` writes it.
    """
    rel, text = render_timeline_text(op, fps)
    publish_render_timeline(op, rel, text)
    return rel


def render_timeline_text(op: OpenProject, fps: int | None = None) -> tuple[str, str]:
    """The render timeline file for the saved timeline: its project-relative path and its text.

    Items play back to back in list order. Durations are in frames at `fps` (default: the
    project's): the sequence keeps its playback time, rounded to whole frames by `rescale_sequence`
    (each item ends within half a frame of its exact end).
    A cut shows its derived image when it has one. A timeline without clips is written as format v1
    (`RenderTimeline`), so every renderer plays it; one with a clip is format v2 (`RenderTimelineV2`),
    which only renderers with `timeline_v2` accept. A clip plays its upscaled copy when it has
    one. The file
    is named by its content (`renders/timeline-<sha256 prefix>.json`), so an unchanged timeline
    reuses the same file and a file a queued render reads is never rewritten.
    """
    project = op.project
    if not project.timeline:
        raise TimelineError("the timeline is empty; build it first")
    project_fps = project.settings.fps
    out_fps = fps or project_fps
    cuts = {cut.id: cut.derived or cut.src for cut in project.cuts}
    clips = clip_gaps(project)
    entries: list[ImageEntry | ClipEntry] = []
    durations = rescale_sequence([item.duration_frames for item in project.timeline], out_fps, project_fps)
    for item, duration in zip(project.timeline, durations, strict=True):
        if item.kind == "clip":
            entries.append(_clip_entry(op, item, clips.get(item.ref), duration))
        else:
            entries.append(
                ImageEntry(
                    image=_file(op, item, cuts.get(item.ref, item.ref)),
                    duration_frames=duration,
                    motion=item.motion,
                    transition=item.transition,
                    focus=(item.focus[0], item.focus[1]) if item.focus is not None else None,
                )
            )
    if all(isinstance(entry, ImageEntry) for entry in entries):
        v1 = [TimelineEntry.model_validate(entry.model_dump(exclude={"type"})) for entry in entries]
        text = RenderTimeline(items=v1).to_json()
    else:
        text = RenderTimelineV2(items=entries).to_json()
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    return f"{RENDERS_FOLDER}/timeline-{digest}.json", text


def publish_render_timeline(op: OpenProject, rel: str, text: str) -> bool:
    """Write a render timeline file made by `render_timeline_text` unless it is there already.

    Returns True when this call wrote it. The name follows the content, so a file a queued render
    reads is never rewritten.
    """
    path = op.resolve(rel)
    if path.is_file():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(text, encoding="utf-8")
    replace_file(tmp, path)
    return True


def publish_admission_manifest(op: OpenProject, rel: str, text: str) -> str:
    """Write the render timeline `text` as a new file owned by one export admission; return its path.

    The name is the content name from `render_timeline_text` with a token added, so every admission
    publishes its own immutable file and a refused admission removes only that file, never one another
    export reads. The cache key follows the content, not the name.
    """
    stem = rel.removesuffix(".json")
    while True:
        owned = f"{stem}-{secrets.token_hex(4)}.json"
        path = op.resolve(owned)
        if not path.exists():
            break
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(text, encoding="utf-8")
    replace_file(tmp, path)
    return owned


DATA_DESTINATION = "destination"
"""Job data key: the absolute path an export was saved to."""


def export_destination(value: str) -> Path:
    """Check a requested export destination: an absolute path that is not a folder."""
    path = Path(value)
    if not path.is_absolute():
        raise TimelineError(f"the export destination must be an absolute path: {value!r}")
    if path.is_dir():
        raise TimelineError(f"the export destination is a folder: {value!r}")
    return path


def save_export(
    output: Path,
    destination: Path,
    *,
    exact: bool = False,
    publishing: Callable[[], AbstractContextManager[object]] | None = None,
) -> Path:
    """Copy a finished render to where the user chose and return the path it was saved to.

    The render plugin writes only into its run folder; that copy stays the run's own output. The
    saved file keeps the render's extension. Only the exact destination may be replaced.
    The copy is written beside the destination so incomplete video is never published. With
    `publishing`, the final rename runs inside the context it returns, which may refuse it (the
    project opening changed): the staged copy is then removed and nothing is published.
    """
    publish = publishing or contextlib.nullcontext
    target = (
        destination
        if destination.suffix.lower() == output.suffix.lower()
        else destination.with_suffix(output.suffix)
    )
    if exact and target != destination:
        raise TimelineError(f"Choose a destination with the rendered video's {output.suffix} extension.")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f".{target.stem}.", suffix=".part", dir=target.parent)
        os.close(fd)
        try:
            shutil.copyfile(output, tmp)
            with publish():
                if target == destination:
                    replace_file(tmp, target)
                else:
                    try:
                        if os.name == "nt":
                            os.rename(tmp, target)  # Windows rename refuses an existing destination.
                        else:
                            os.link(tmp, target)
                    except FileExistsError as e:
                        raise TimelineError(
                            f"Choose {target} explicitly to replace the existing file."
                        ) from e
        finally:
            Path(tmp).unlink(missing_ok=True)
    except OSError as e:
        raise TimelineError(f"could not save the video to {target}: {e.strerror or e}") from e
    return target
