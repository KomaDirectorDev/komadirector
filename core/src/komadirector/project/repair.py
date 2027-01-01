"""Repair a project that an earlier version saved with images of 0 frames, while it is opened (#127).

A build used to give an image before an early key 0 frames and saved it, and the loader refuses such an
item. Only that damage is repaired, in memory; the file changes on the next save, as with a migration.
"""

from __future__ import annotations

import logging
from typing import Any

from pydantic import ValidationError

from . import timing
from .model import Gap, Project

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


def repair_zero_frames(doc: dict[str, Any]) -> Project | None:
    """Open `doc`, a document of the current version, with one frame for each image that has 0.

    Every such item must be an image in a gap with a timed key, and nothing else may be wrong. The keys of
    those gaps are placed by the rule of the build (`timing.fit_key_times`), so they agree with the
    timeline. All other durations, edits, images and texts stay as they are.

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
        for index in empty:
            gap = _root_gap_around(project, index)
            if gap is None or not timing.gap_has_timed_keys(gap, keys):
                return None
            keys = timing.fit_key_times(gap, keys, timing.image_frames(project.settings.fps))
        placed = [keys[key.id] for key in project.keys]
        moved = sum(new != old for new, old in zip(placed, project.keys, strict=True))
        repaired = Project.model_validate(project.model_copy(update={"keys": placed}).to_json_dict())
    except ValidationError:
        return None
    log.warning("project repaired while opening: %d images had 0 frames, %d keys moved", len(empty), moved)
    return repaired
