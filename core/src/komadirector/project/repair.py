"""Repair a project that an earlier version saved with images of 0 frames, while it is opened (#127).

A build used to give an image before an early key 0 frames and saved it, and the loader refuses such an
item. Only that damage is repaired, in memory; the file changes on the next save, as with a migration.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Set
from itertools import accumulate
from typing import Any

from pydantic import ValidationError

from . import timing
from .model import Gap, Key, Project

log = logging.getLogger(__name__)


def _root_gap_around(project: Project, index: int) -> Gap | None:
    """The root gap of the two cuts around timeline item `index`, also when they are no longer adjacent."""
    cuts = {cut.id for cut in project.cuts}
    refs = [item.ref for item in project.timeline]
    if refs[index] in cuts:
        return None
    after = next((ref for ref in reversed(refs[:index]) if ref in cuts), None)
    before = next((ref for ref in refs[index + 1 :] if ref in cuts), None)
    return next((gap for gap in project.gaps if (gap.after, gap.before) == (after, before)), None)


def _follow_timeline(project: Project, root: Gap, keys: Mapping[str, Key], empty: Set[int]) -> dict[str, Key]:
    """The keys of `root` whose offsets change, now that the items `empty` have one frame instead of none.

    A key that the saved timeline plays at its offset moves with its item. That item is found by the key's
    place in the gap tree, never by its image, which can occur more than once: the gap is laid out again as
    the build did, and the images up to the key must be those of the timeline. Any other key keeps its
    offset: one without an offset, and one that was made or moved after the last build.
    """
    refs = [item.ref for item in project.timeline]
    first, end = refs.index(root.after) + 1, refs.index(root.before)
    now = [item.duration_frames for item in project.timeline[first:end]]
    saved = [0 if first + i in empty else count for i, count in enumerate(now)]
    places: dict[str, tuple[int, int]] = {}  # key -> its item's start in the saved timeline, and now
    starts = zip(refs[first:end], accumulate(saved, initial=0), accumulate(now, initial=0), strict=False)
    layout = timing.layout_timed_gap(root, root.after, sum(saved), keys)
    for spec, (ref, old, new) in zip(layout, starts, strict=False):
        if spec.ref != ref:
            break  # not built like this: from here on no place is certain
        if spec.key_id is not None:
            places[spec.key_id] = old, new
    changed: dict[str, Key] = {}

    def walk(gap: Gap, old_start: int, new_start: int) -> None:
        split = gap.split_children()
        key = keys.get(split[0].before) if split is not None else None
        if split is None or key is None:
            return
        old, new = old_start + key.time_frames, new_start + key.time_frames
        played, plays = places.get(key.id, (None, new))
        if played == old and plays != new:
            new = plays
            changed[key.id] = key.model_copy(update={"time_frames": new - new_start})
        walk(split[0], old_start, new_start)
        walk(split[1], old, new)

    walk(root, 0, 0)
    return changed


def _with_keys(project: Project, keys: Mapping[str, Key]) -> Project:
    """`project` with `keys`, after the whole check of the loader (ValidationError when it fails)."""
    update = {"keys": [keys[key.id] for key in project.keys]}
    return Project.model_validate(project.model_copy(update=update).to_json_dict())


def repair_zero_frames(doc: dict[str, Any]) -> Project | None:
    """Open `doc`, a document of the current version, with one frame for each image that has 0.

    Every such item must be an image in a gap with a timed key, and nothing else may be wrong. The keys
    after such an image move with it, so their offsets agree with the repaired timeline. If the loader
    refuses that, the keys get the smallest offsets that fit instead, as a build places them
    (`timing.fit_key_times`). All other durations, edits, images and texts stay as they are.

    Args:
        doc: The migrated content of `project.json`; it is not changed.

    Returns:
        The repaired project, which passed the whole check of the loader; None when it is not this damage.
    """
    items = doc.get("timeline")
    if not isinstance(items, list):
        return None
    empty = [
        index
        for index, item in enumerate(items)
        if isinstance(item, dict)
        and type(item.get("durationFrames")) is int
        and item["durationFrames"] == 0
        and item.get("kind", "image") == "image"
    ]
    if not empty:
        return None
    filled = list(items)
    for index in empty:
        filled[index] = {**items[index], "durationFrames": 1}
    try:
        project = Project.model_validate({**doc, "timeline": filled})
        keys = {key.id: key for key in project.keys}
        followed = dict(keys)
        fitted = keys
        for index in empty:
            gap = _root_gap_around(project, index)
            if gap is None or not timing.gap_has_timed_keys(gap, keys):
                return None
            followed.update(_follow_timeline(project, gap, keys, set(empty)))
            fitted = timing.fit_key_times(gap, fitted, timing.image_frames(project.settings.fps))
        try:
            rule, placed = "timeline", followed
            repaired = _with_keys(project, placed)
        except ValidationError:
            rule, placed = "smallest offset", fitted
            repaired = _with_keys(project, placed)
    except ValidationError:
        return None
    moved = sum(placed[key_id] != key for key_id, key in keys.items())
    log.warning(
        "project repaired while opening: %d images had 0 frames, %d keys moved (rule: %s)",
        len(empty),
        moved,
        rule,
    )
    return repaired
