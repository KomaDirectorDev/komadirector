"""Reading-order panel sorting (RTL or LTR, top to bottom) via recursive XY-cut."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal, Protocol

DEFAULT_TOLERANCE = 12
ROW_BUCKET_RATIO = 0.2
ReadingOrder = Literal["rtl", "ltr"]


class Boxed(Protocol):
    """Any panel-like object exposing a ``(x, y, w, h)`` bbox and logical ``region``."""

    @property
    def bbox(self) -> tuple[int, int, int, int]: ...

    @property
    def region(self) -> int: ...


def sort_panels[T: Boxed](
    panels: Sequence[T],
    tolerance: int = DEFAULT_TOLERANCE,
    reading_order: ReadingOrder = "rtl",
) -> list[T]:
    """Order panels for reading. Regions (spread halves) are never interleaved."""
    ordered: list[T] = []
    for region in sorted({panel.region for panel in panels}):
        ordered.extend(_xy_cut([p for p in panels if p.region == region], tolerance, reading_order))
    return ordered


def _horiz_key(panel: Boxed, reading_order: ReadingOrder) -> int:
    x, _, w, _ = panel.bbox
    return -(x + w) if reading_order == "rtl" else x


def _xy_cut[T: Boxed](panels: list[T], tolerance: int, reading_order: ReadingOrder) -> list[T]:
    if len(panels) <= 1:
        return list(panels)
    for split in (_split_rows, _split_columns):
        groups = split(panels, tolerance, reading_order)
        if len(groups) > 1:
            return [panel for group in groups for panel in _xy_cut(group, tolerance, reading_order)]
    return _overlap_order(panels, tolerance, reading_order)


def _split_rows[T: Boxed](panels: list[T], tolerance: int, reading_order: ReadingOrder) -> list[list[T]]:
    """Groups separated by horizontal cut lines, top to bottom."""
    ordered = sorted(panels, key=lambda p: (p.bbox[1], _horiz_key(p, reading_order), p.bbox))
    groups: list[list[T]] = [[ordered[0]]]
    top = ordered[0].bbox[1]
    bottom = top + ordered[0].bbox[3]
    for panel in ordered[1:]:
        _, y, _, h = panel.bbox
        if y >= bottom - tolerance and y > top + tolerance:
            groups.append([panel])
            top, bottom = y, y + h
        else:
            groups[-1].append(panel)
            bottom = max(bottom, y + h)
    return groups


def _split_columns[T: Boxed](panels: list[T], tolerance: int, reading_order: ReadingOrder) -> list[list[T]]:
    """Groups separated by vertical cut lines, ordered by ``reading_order``."""
    ordered = sorted(panels, key=lambda p: (_horiz_key(p, reading_order), p.bbox[1], p.bbox))
    groups: list[list[T]] = [[ordered[0]]]
    left = ordered[0].bbox[0]
    right = left + ordered[0].bbox[2]
    for panel in ordered[1:]:
        x, _, w, _ = panel.bbox
        if reading_order == "rtl":
            new_col = x + w <= left + tolerance and x + w < right - tolerance
        else:
            new_col = x >= right - tolerance and x > left + tolerance
        if new_col:
            groups.append([panel])
            left, right = x, x + w
        else:
            groups[-1].append(panel)
            if reading_order == "rtl":
                left = min(left, x)
            else:
                right = max(right, x + w)
    return groups


def _overlap_order[T: Boxed](panels: list[T], tolerance: int, reading_order: ReadingOrder) -> list[T]:
    """Deterministic order for overlapping panels: top Y bucket, then horizontal reading edge.

    The bucket height scales with the smallest panel so that neighbours whose top
    edges differ only because of a slanted gutter still count as the same row.
    """
    bucket_height = max(tolerance, round(min(p.bbox[3] for p in panels) * ROW_BUCKET_RATIO))
    by_top = sorted(panels, key=lambda p: (p.bbox[1], p.bbox))
    bucket_of: dict[int, int] = {}
    bucket, anchor = 0, by_top[0].bbox[1]
    for index, panel in enumerate(by_top):
        if panel.bbox[1] - anchor > bucket_height:
            bucket, anchor = bucket + 1, panel.bbox[1]
        bucket_of[index] = bucket
    keyed = sorted(
        enumerate(by_top),
        key=lambda item: (bucket_of[item[0]], _horiz_key(item[1], reading_order), item[1].bbox),
    )
    return [panel for _, panel in keyed]
