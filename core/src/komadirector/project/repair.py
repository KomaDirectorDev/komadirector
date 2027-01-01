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

    A key that was where the saved timeline played it stays with its image, so its offset is the start the
    image really has now. A key that was not (made or moved after the last build) keeps its offset.
    """
    refs = [item.ref for item in project.timeline]
    first, end = refs.index(root.after) + 1, refs.index(root.before)
    items = project.timeline[first:end]
    frames = [item.duration_frames for item in items]
    saved = [0 if first + i in empty else count for i, count in enumerate(frames)]
    # Start in the saved timeline -> start now, by image. Of equal ones the last is the key: it has frames.
    starts = {
        (item.ref, old): new
        for item, old, new in zip(
            items, accumulate(saved, initial=0), accumulate(frames, initial=0), strict=False
        )
    }
    changed: dict[str, Key] = {}

    def walk(gap: Gap, old_start: int, new_start: int) -> None:
        split = gap.split_children()
        key = keys.get(split[0].before) if split is not None else None
        if split is None or key is None:
            return
        old = old_start + key.time_frames
        new = starts.get((key.source, old), new_start + key.time_frames)
        if new - new_start != key.time_frames:
            changed[key.id] = key.model_copy(update={"time_frames": new - new_start})
        walk(split[0], old_start, new_start)
        walk(split[1], old, new)

    walk(root, 0, 0)
    return changed


def repair_zero_frames(doc: dict[str, Any]) -> Project | None:
    """Open `doc`, a document of the current version, with one frame for each image that has 0.

    Every such item must be an image in a gap with a timed key, and nothing else may be wrong. The keys
    after such an image move with it, so their offsets agree with the repaired timeline. All other
    durations, edits, images and texts stay as they are.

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
        placed = dict(keys)
        for index in empty:
            gap = _root_gap_around(project, index)
            if gap is None or not timing.gap_has_timed_keys(gap, keys):
                return None
            placed.update(_follow_timeline(project, gap, keys, set(empty)))
        moved = sum(placed[key_id] != key for key_id, key in keys.items())
        update = {"keys": list(placed.values())}
        repaired = Project.model_validate(project.model_copy(update=update).to_json_dict())
    except ValidationError:
        return None
    log.warning("project repaired while opening: %d images had 0 frames, %d keys moved", len(empty), moved)
    return repaired
