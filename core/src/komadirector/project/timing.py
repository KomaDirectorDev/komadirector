"""Gap-tree timing helpers (docs/plan.md §7).

Pure functions over ``Project``, ``Gap``, ``Key`` and ``TimelineItem``:
- A root gap ``(after, before)`` runs from the end of cut ``after`` to the start of cut ``before``.
- A key's ``time_frames`` is an offset in frames from the start of its immediate parent gap.
- When a root gap's leftmost leaf has no chosen images before the first key, the left cut holds
  until that key (a static hold item with ``ref = after``), so there are no blank frames and the
  key appears at its offset.
- Chosen images that are not keys share their leaf gap's span evenly by default.
- Every image gets at least one frame: a build moves a key that is too early for the images before it.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise

from .model import Gap, Key, Project, TimelineItem

CANDIDATE_SECONDS = 0.5
"""Automatic length of a chosen image inside a gap."""


def image_frames(fps: int) -> int:
    """Automatic length in frames of a chosen image inside a gap, at ``fps``."""
    return max(1, round(CANDIDATE_SECONDS * fps))


@dataclass(frozen=True)
class GapItemSpec:
    """One item laid out inside a root gap."""

    ref: str
    duration_frames: int
    is_hold: bool = False
    key_id: str | None = None
    leaf_id: tuple[str, str] = ("", "")


def cut_item_indices(project: Project, timeline: Sequence[TimelineItem] | None = None) -> dict[str, int]:
    """Index of each cut's own timeline item (matching cuts in order, skipping hold items)."""
    items = project.timeline if timeline is None else timeline
    cuts = [cut.id for cut in project.cuts]
    indices: dict[str, int] = {}
    cut_pos = 0
    for idx, item in enumerate(items):
        if cut_pos >= len(cuts):
            break
        if item.ref == cuts[cut_pos]:
            indices[cuts[cut_pos]] = idx
            cut_pos += 1
    return indices


def root_gap_slice(
    project: Project,
    after: str,
    before: str,
    timeline: Sequence[TimelineItem] | None = None,
) -> tuple[int, int] | None:
    """Return ``(start_index, end_index)`` of the timeline items inside root gap ``(after, before)``.

    Returns ``None`` when ``(after, before)`` are not adjacent cuts or do not both appear in order
    on ``timeline``. When the gap has no items on the timeline, ``start_index == end_index``.
    """
    if (after, before) not in pairwise(cut.id for cut in project.cuts):
        return None
    indices = cut_item_indices(project, timeline)
    i_after = indices.get(after)
    i_before = indices.get(before)
    if i_after is None or i_before is None or i_after >= i_before:
        return None
    return i_after + 1, i_before


def root_gap_span(
    project: Project,
    after: str,
    before: str,
    timeline: Sequence[TimelineItem] | None = None,
) -> int | None:
    """Length in frames of root gap ``(after, before)`` on ``timeline``, or ``None`` if it has no items."""
    items = project.timeline if timeline is None else timeline
    bounds = root_gap_slice(project, after, before, items)
    if bounds is None or bounds[0] == bounds[1]:
        return None
    return sum(item.duration_frames for item in items[bounds[0] : bounds[1]])


def find_root_and_path(project: Project, target: Gap) -> tuple[Gap, list[tuple[Gap, str]]] | None:
    """Find the root gap containing ``target`` and the ``(parent, 'left'|'right')`` steps to reach it."""

    def walk(gap: Gap, path: list[tuple[Gap, str]]) -> list[tuple[Gap, str]] | None:
        if gap.after == target.after and gap.before == target.before:
            return path
        split = gap.split_children()
        if split is None:
            return None
        left, right = split
        found = walk(left, [*path, (gap, "left")])
        if found is not None:
            return found
        return walk(right, [*path, (gap, "right")])

    for root in project.gaps:
        path = walk(root, [])
        if path is not None:
            return root, path
    return None


def find_key_parent(project: Project, key_id: str) -> tuple[Gap, Gap] | None:
    """Return ``(root_gap, parent_gap)`` for the gap split by ``key_id``, or ``None``."""

    def walk(gap: Gap) -> Gap | None:
        split = gap.split_children()
        if split is None:
            return None
        left, right = split
        if left.before == key_id:
            return gap
        return walk(left) or walk(right)

    for root in project.gaps:
        parent = walk(root)
        if parent is not None:
            return root, parent
    return None


def known_gap_span(
    project: Project,
    gap: Gap,
    timeline: Sequence[TimelineItem] | None = None,
) -> int | None:
    """Known span in frames of ``gap`` (from the timeline and/or ancestor key offsets), or ``None``."""
    located = find_root_and_path(project, gap)
    if located is None:
        return root_gap_span(project, gap.after, gap.before, timeline)
    root, path = located
    keys = {k.id: k for k in project.keys}
    span = root_gap_span(project, root.after, root.before, timeline)
    for parent, side in path:
        split = parent.split_children()
        if split is None:
            return None
        key = keys.get(split[0].before)
        if key is None or key.time_frames <= 0:
            return None
        span = key.time_frames if side == "left" else (span - key.time_frames if span is not None else None)
    return span


def gap_has_timed_keys(gap: Gap, keys: Mapping[str, Key]) -> bool:
    """Whether any key splitting ``gap`` or its descendants has ``time_frames > 0``."""
    split = gap.split_children()
    if split is None:
        return False
    left, right = split
    key = keys.get(left.before)
    if key is not None and key.time_frames > 0:
        return True
    return gap_has_timed_keys(left, keys) or gap_has_timed_keys(right, keys)


def gap_all_keys_timed(gap: Gap, keys: Mapping[str, Key]) -> bool:
    """Whether every key splitting ``gap`` or its descendants has ``time_frames > 0``.

    Args:
        gap: Root or child gap to inspect.
        keys: Mapping of key IDs to keys.

    Returns:
        ``True`` if no key in ``gap`` or its descendants has an unset (``<= 0``) offset.
    """
    split = gap.split_children()
    if split is None:
        return True
    left, right = split
    key = keys.get(left.before)
    if key is None:
        return True
    if key.time_frames <= 0:
        return False
    return gap_all_keys_timed(left, keys) and gap_all_keys_timed(right, keys)


def _split_chosen(gap: Gap, key: Key) -> tuple[list[str], list[str]]:
    if key.source in gap.chosen:
        anchor = gap.chosen.index(key.source)
        return list(gap.chosen[:anchor]), list(gap.chosen[anchor + 1 :])
    return [], list(gap.chosen)


def _min_gap_frames(
    gap: Gap,
    keys: Mapping[str, Key],
    *,
    check_leaf_items: bool,
    extra_before: Sequence[str] = (),
    extra_after: Sequence[str] = (),
) -> int:
    """Fewest frames ``gap`` needs so every key stays in order and inside its gap."""
    split = gap.split_children()
    key = keys.get(split[0].before) if split is not None else None
    if split is None or key is None:
        if not check_leaf_items:
            return 1
        count = len(extra_before) + len(gap.chosen) + len(extra_after) + (1 if gap.after in keys else 0)
        return max(1, count)
    left, right = split
    before_k, after_k = _split_chosen(gap, key)
    left_min = _min_gap_frames(
        left, keys, check_leaf_items=check_leaf_items, extra_before=[*extra_before, *before_k]
    )
    right_min = _min_gap_frames(
        right, keys, check_leaf_items=check_leaf_items, extra_after=[*after_k, *extra_after]
    )
    if key.time_frames > 0:
        return max(key.time_frames, left_min) + right_min
    return left_min + right_min


def validate_gap_keys(
    gap: Gap,
    span: int | None,
    keys: Mapping[str, Key],
    *,
    check_leaf_items: bool = False,
    allow_unset: bool = False,
    extra_before: Sequence[str] = (),
    extra_after: Sequence[str] = (),
) -> str | None:
    """Check rule (3): every key stays strictly inside its gap and in order.

    Args:
        gap: Root or child gap to validate.
        span: Known length of ``gap`` in frames, or ``None`` if not yet known.
        keys: Mapping of key IDs to keys.
        check_leaf_items: When ``True``, also require every leaf to hold at least one frame per item.
        allow_unset: When ``True``, allow keys with ``time_frames == 0`` (not yet placed by a build)
            provided ``span`` still leaves enough frames for them and their descendants.
        extra_before: Chosen images inherited from ancestor gaps before ``gap``.
        extra_after: Chosen images inherited from ancestor gaps after ``gap``.

    Returns:
        An error message naming the offending key, or ``None`` when valid.
    """
    split = gap.split_children()
    if split is None:
        if check_leaf_items and span is not None:
            needed = len(extra_before) + len(gap.chosen) + len(extra_after) + (1 if gap.after in keys else 0)
            if needed > 0 and span < needed:
                return (
                    f"gap {gap.after!r} -> {gap.before!r} needs at least {needed} frames "
                    f"for its {needed} items (got {span})"
                )
        return None
    left, right = split
    key = keys.get(left.before)
    if key is None:
        return None
    if key.time_frames < 0 or (key.time_frames == 0 and not allow_unset):
        return f"key {key.id!r} offset ({key.time_frames}) must be greater than 0 (after {gap.after!r})"
    before_k, after_k = _split_chosen(gap, key)
    if key.time_frames == 0:
        left_err = validate_gap_keys(
            left,
            None,
            keys,
            check_leaf_items=check_leaf_items,
            allow_unset=True,
            extra_before=[*extra_before, *before_k],
        )
        if left_err is not None:
            return left_err
        right_err = validate_gap_keys(
            right,
            None,
            keys,
            check_leaf_items=check_leaf_items,
            allow_unset=True,
            extra_after=[*after_k, *extra_after],
        )
        if right_err is not None:
            return right_err
        if span is not None:
            needed = _min_gap_frames(
                gap,
                keys,
                check_leaf_items=check_leaf_items,
                extra_before=extra_before,
                extra_after=extra_after,
            )
            if span < needed:
                return (
                    f"gap {gap.after!r} -> {gap.before!r} needs at least {needed} frames "
                    f"for key {key.id!r} (got {span}); choose an offset that leaves room for it"
                )
        return None
    if span is not None and key.time_frames >= span:
        return (
            f"key {key.id!r} at offset {key.time_frames} must be inside gap "
            f"{gap.after!r} -> {gap.before!r} (length {span})"
        )
    left_err = validate_gap_keys(
        left,
        key.time_frames,
        keys,
        check_leaf_items=check_leaf_items,
        allow_unset=allow_unset,
        extra_before=[*extra_before, *before_k],
    )
    if left_err is not None:
        return left_err
    right_span = span - key.time_frames if span is not None else None
    return validate_gap_keys(
        right,
        right_span,
        keys,
        check_leaf_items=check_leaf_items,
        allow_unset=allow_unset,
        extra_after=[*after_k, *extra_after],
    )


def distribute_even(span: int, count: int) -> list[int]:
    """Split ``span`` frames across ``count`` items as evenly as possible (each >= 1)."""
    if count <= 0:
        return []
    base, rem = divmod(span, count)
    return [base + (1 if i < rem else 0) for i in range(count)]


def default_gap_span(
    gap: Gap,
    keys: Mapping[str, Key],
    default_frames: int,
    *,
    extra_before: Sequence[str] = (),
    extra_after: Sequence[str] = (),
) -> int:
    """Automatic length in frames of a gap tree when no timeline span is saved yet."""
    split = gap.split_children()
    if split is None:
        count = len(extra_before) + len(gap.chosen) + len(extra_after) + (1 if gap.after in keys else 0)
        return count * default_frames
    left, right = split
    key = keys.get(left.before)
    if key is None:
        return 0
    before_k, after_k = _split_chosen(gap, key)
    right_span = default_gap_span(right, keys, default_frames, extra_after=[*after_k, *extra_after])
    if key.time_frames > 0:
        return key.time_frames + max(default_frames, right_span)
    left_span = default_gap_span(left, keys, default_frames, extra_before=[*extra_before, *before_k])
    return left_span + max(default_frames, right_span)


def fit_key_times(
    gap: Gap,
    keys: Mapping[str, Key],
    default_frames: int,
    *,
    span: int | None = None,
) -> dict[str, Key]:
    """Place every key of ``gap`` so that each image before it can have a frame (rule 5).

    A key whose offset is too small for the images before it gets the smallest offset that fits them, and
    a key without an offset gets the automatic length of what comes before it, capped to the room its
    placed outer key or known root ``span`` leaves (at least one frame per image) so neither a placed key
    nor a known gap length moves when everything fits. All other keys keep theirs; those in a right child
    gap are relative to their parent's key, so they move with it. ``layout_timed_gap`` then never makes an
    item of 0 frames and never leaves out a child gap.

    Args:
        gap: Root gap to place the keys of.
        keys: Every key, by id.
        default_frames: Automatic length of one image.
        span: Known length in frames of ``gap`` on the timeline, or ``None`` if not yet built.

    Returns:
        Every key, by id, with the new offsets.
    """
    fitted = dict(keys)

    def fit(
        gap: Gap,
        extra_before: Sequence[str],
        extra_after: Sequence[str],
        limit: int | None,
    ) -> int:
        """Place the keys below ``gap`` and return the fewest frames it can have."""
        split = gap.split_children()
        key = keys.get(split[0].before) if split is not None else None
        if split is None or key is None:
            count = len(extra_before) + len(gap.chosen) + len(extra_after) + (1 if gap.after in keys else 0)
            return max(1, count)  # an empty leaf holds the cut before it
        left, right = split
        before_k, after_k = _split_chosen(gap, key)
        before = [*extra_before, *before_k]
        after = [*after_k, *extra_after]
        if key.time_frames > 0:
            needed = fit(left, before, (), key.time_frames)
            offset = max(key.time_frames, needed)
        else:
            right_min = (
                _min_gap_frames(right, keys, check_leaf_items=True, extra_after=after)
                if limit is not None
                else 0
            )
            left_limit = limit - right_min if limit is not None else None
            needed = fit(left, before, (), left_limit)
            auto = default_gap_span(left, fitted, default_frames, extra_before=before)
            offset = max(needed, min(auto, left_limit) if left_limit is not None else auto)
        if offset != key.time_frames:
            fitted[key.id] = key.model_copy(update={"time_frames": offset})
        right_limit = limit - offset if limit is not None else None
        return offset + fit(right, (), after, right_limit)

    root_limit = (
        span if span is not None and _min_gap_frames(gap, keys, check_leaf_items=True) <= span else None
    )
    fit(gap, (), (), root_limit)
    return fitted


def layout_timed_gap(
    gap: Gap,
    root_cut_id: str,
    span: int,
    keys: Mapping[str, Key],
    *,
    extra_before: Sequence[str] = (),
    extra_after: Sequence[str] = (),
) -> Iterator[GapItemSpec]:
    """Lay out a gap tree over ``span`` frames using key offsets and even leaf splits (rules 2a, 2b, 4)."""
    split = gap.split_children()
    if split is not None:
        left, right = split
        key = keys.get(left.before)
        if key is not None and 0 < key.time_frames < span:
            before_k, after_k = _split_chosen(gap, key)
            yield from layout_timed_gap(
                left,
                root_cut_id,
                key.time_frames,
                keys,
                extra_before=[*extra_before, *before_k],
            )
            yield from layout_timed_gap(
                right,
                root_cut_id,
                span - key.time_frames,
                keys,
                extra_after=[*after_k, *extra_after],
            )
            return

    refs: list[tuple[str, str | None]] = []
    if gap.after in keys:
        refs.append((keys[gap.after].source, gap.after))
    refs.extend((path, None) for path in extra_before)
    refs.extend((path, None) for path in gap.chosen)
    refs.extend((path, None) for path in extra_after)

    leaf_id = (gap.after, gap.before)
    if not refs:
        if span > 0:
            yield GapItemSpec(ref=root_cut_id, duration_frames=span, is_hold=True, leaf_id=leaf_id)
        return

    durations = distribute_even(span, len(refs))
    for (ref, key_id), dur in zip(refs, durations, strict=True):
        yield GapItemSpec(ref=ref, duration_frames=dur, is_hold=False, key_id=key_id, leaf_id=leaf_id)


def keys_starting_at(root: Gap, endpoint_id: str, keys: Mapping[str, Key]) -> list[str]:
    """Return ids of keys whose immediate parent gap has ``after == endpoint_id``."""
    result: list[str] = []

    def walk(gap: Gap) -> None:
        split = gap.split_children()
        if split is None:
            return
        left, right = split
        if gap.after == endpoint_id and left.before in keys:
            result.append(left.before)
        walk(left)
        walk(right)

    walk(root)
    return result


def timeline_item_gap(
    project: Project,
    index: int,
    timeline: Sequence[TimelineItem] | None = None,
) -> tuple[Gap, int, int] | None:
    """If item ``index`` lies inside an active root gap, return ``(root_gap, start_idx, end_idx)``."""
    items = project.timeline if timeline is None else timeline
    if not 0 <= index < len(items):
        return None
    gaps_by_pair = {(g.after, g.before): g for g in project.gaps}
    for after, before in pairwise(cut.id for cut in project.cuts):
        bounds = root_gap_slice(project, after, before, items)
        if bounds is not None and bounds[0] <= index < bounds[1]:
            gap = gaps_by_pair.get((after, before))
            if gap is not None:
                return gap, bounds[0], bounds[1]
    return None
