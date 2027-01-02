"""Segmented page management and polygon split editing (FR-3).

Source pages are copied into `pages/p<NNN>.<ext>` and never modified. Splits are stored on the
`Page` as polygons in upright page pixel coordinates. Applying splits crops each polygon into
`cuts/c<NNN>.png`, preserving existing cuts (and their gaps, keys, derived images and timeline
items) when a split is unchanged or edited in place, and replacing removed splits atomically.
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from PIL import Image, ImageChops, ImageDraw, ImageOps

from .cuts import MAX_IMAGE_BYTES, _check_index, _commit, _next_ids, sniff_format, untouched_blank_cut
from .errors import ProjectError
from .gaps import clear_computed_classes
from .model import Cut, Gap, Key, Page, PageSplit, Project
from .store import OpenProject

if TYPE_CHECKING:
    from ..runs import RunRecord

log = logging.getLogger(__name__)
_PAGE_ID_RE = re.compile(r"^p(\d+)$")
Polygon = list[tuple[float, float]]


class PageError(ProjectError):
    """A page or split operation was given bad input."""


class SplitsConflictError(PageError):
    """The page's saved splits are not what this Apply was made from any more; nothing was written."""


class SplitsCutsConflictError(PageError):
    """Work on a removed cut, or the order of the cuts, is not what this Apply was made from.

    Nothing was written.
    """


class SplitsJobError(PageError):
    """An unfinished job makes something for a cut or gap the splits would remove; nothing was written."""


@dataclass(frozen=True)
class CutSeen:
    """One cut as whoever applies splits saw it."""

    id: str
    steps: list[tuple[str, dict[str, Any], bool]] = field(default_factory=list)
    """What the user set of each preprocessing step: plugin id, settings, and whether it is enabled."""


def _next_page_id(op: OpenProject) -> str:
    names = [p.id for p in op.project.pages]
    pages_dir = op.resolve("pages")
    if pages_dir.is_dir():
        names += [p.stem for p in pages_dir.iterdir()]
    numbers = [int(m.group(1)) for n in names if (m := _PAGE_ID_RE.match(n))]
    return f"p{max(numbers, default=0) + 1:03d}"


def _find_page(op: OpenProject, page_id: str) -> tuple[int, Page]:
    for idx, page in enumerate(op.project.pages):
        if page.id == page_id:
            return idx, page
    raise PageError(f"unknown page {page_id!r}")


def _polygon_key(poly: Sequence[Sequence[float]]) -> tuple[tuple[float, float], ...]:
    return tuple((round(float(pt[0]), 2), round(float(pt[1]), 2)) for pt in poly)


def _validate_polygon(raw: Sequence[Sequence[float]], width: int, height: int, index: int) -> Polygon:
    if len(raw) < 3:
        raise PageError(f"split {index + 1}: polygon needs at least 3 vertices")
    pts: Polygon = []
    for pair in raw:
        if len(pair) != 2:
            raise PageError(f"split {index + 1}: each vertex must be [x, y]")
        x, y = float(pair[0]), float(pair[1])
        if not (math.isfinite(x) and math.isfinite(y)):
            raise PageError(f"split {index + 1}: vertex coordinates must be finite")
        cx = round(min(float(width), max(0.0, x)), 2)
        cy = round(min(float(height), max(0.0, y)), 2)
        pts.append((cx, cy))
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    left = max(0, math.floor(min(xs)))
    top = max(0, math.floor(min(ys)))
    right = min(width, math.ceil(max(xs)))
    bottom = min(height, math.ceil(max(ys)))
    if right - left < 1 or bottom - top < 1:
        raise PageError(f"split {index + 1}: polygon has zero area")
    return pts


def _is_axis_aligned_rect(
    poly: Sequence[tuple[float, float]], left: int, top: int, right: int, bottom: int
) -> bool:
    if len(poly) != 4:
        return False
    eps = 0.51
    corners = {(left, top), (right, top), (right, bottom), (left, bottom)}
    matched: set[tuple[int, int]] = set()
    for x, y in poly:
        hit = next((c for c in corners if abs(x - c[0]) <= eps and abs(y - c[1]) <= eps), None)
        if hit is None:
            return False
        matched.add(hit)
    return len(matched) == 4


def _has_alpha(im: Image.Image) -> bool:
    return im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info


def _crop_polygon(page_img: Image.Image, poly: Sequence[tuple[float, float]]) -> Image.Image:
    width, height = page_img.size
    xs = [p[0] for p in poly]
    ys = [p[1] for p in poly]
    left = max(0, math.floor(min(xs)))
    top = max(0, math.floor(min(ys)))
    right = min(width, math.ceil(max(xs)))
    bottom = min(height, math.ceil(max(ys)))
    crop = page_img.crop((left, top, right, bottom))
    if _is_axis_aligned_rect(poly, left, top, right, bottom):
        return crop
    mask = Image.new("L", crop.size, 0)
    local_pts = [(x - left, y - top) for x, y in poly]
    ImageDraw.Draw(mask).polygon(local_pts, fill=255)
    if crop.mode == "RGBA":
        canvas = Image.new("RGBA", crop.size, (0, 0, 0, 0))
        combined_alpha = ImageChops.multiply(crop.getchannel("A"), mask)
        masked = crop.copy()
        masked.putalpha(combined_alpha)
        canvas.paste(masked, (0, 0), mask)
        return canvas
    canvas = Image.new("RGB", crop.size, (255, 255, 255))
    canvas.paste(crop, (0, 0), mask)
    return canvas


def import_page(op: OpenProject, path: Path) -> Page:
    """Copy a source page image into `pages/` and register it in the project."""
    path = Path(path)
    if not path.is_file():
        raise PageError(f"not a file: {path}")
    page_id = _next_page_id(op)
    written: Path | None = None
    try:
        with path.open("rb") as f:
            head = f.read(16)
            fmt = sniff_format(head)
            if fmt is None:
                raise PageError(f"{path.name}: not a png, jpeg or webp image")
            suffix = ".jpg" if fmt == "jpeg" else f".{fmt}"
            rel = f"pages/{page_id}{suffix}"
            target = op.resolve(rel)
            if target.exists():
                raise PageError(f"{rel} already exists in the project folder")
            target.parent.mkdir(parents=True, exist_ok=True)
            written = target
            copied = len(head)
            with target.open("wb") as out:
                out.write(head)
                while chunk := f.read(1024 * 1024):
                    copied += len(chunk)
                    if copied > MAX_IMAGE_BYTES:
                        raise PageError(f"{path.name}: larger than {MAX_IMAGE_BYTES} bytes")
                    out.write(chunk)
        try:
            with Image.open(target) as raw_im:
                upright = ImageOps.exif_transpose(raw_im)
                width, height = upright.size
        except (OSError, Image.DecompressionBombError) as exc:
            raise PageError(f"cannot read page {path.name}: {exc}") from exc
        if width <= 0 or height <= 0:
            raise PageError(f"page {path.name} has invalid dimensions {width}x{height}")
        page = Page(id=page_id, src=rel, name=path.name, width=width, height=height)
        _commit(
            op,
            cuts=list(op.project.cuts),
            gaps=list(op.project.gaps),
            timeline=list(op.project.timeline),
            pages=[*op.project.pages, page],
        )
    except BaseException:
        if written is not None:
            written.unlink(missing_ok=True)
        raise
    return page


def polygons_from_segment_data(data: dict[str, Any], width: int, height: int) -> list[Polygon]:
    """Extract upright page-pixel polygons from a `segment` plugin's `Result.data`."""
    raw_cuts = data.get("cuts")
    if not isinstance(raw_cuts, list):
        return []
    polygons: list[Polygon] = []
    for entry in raw_cuts:
        if not isinstance(entry, dict):
            continue
        box = entry.get("box")
        raw_poly = entry.get("polygon")
        pts: Polygon | None = None
        if isinstance(raw_poly, list) and len(raw_poly) >= 3:
            pairs: list[tuple[float, float]] = []
            valid = True
            for item in raw_poly:
                if (
                    isinstance(item, (list, tuple))
                    and len(item) == 2
                    and isinstance(item[0], (int, float))
                    and isinstance(item[1], (int, float))
                ):
                    pairs.append((float(item[0]), float(item[1])))
                else:
                    valid = False
                    break
            if valid and pairs:
                if (
                    isinstance(box, (list, tuple))
                    and len(box) == 4
                    and all(isinstance(v, (int, float)) for v in box)
                    and all(0.0 <= x <= 1.0 and 0.0 <= y <= 1.0 for x, y in pairs)
                    and (float(box[2]) > 1.0 or float(box[3]) > 1.0)
                ):
                    bx, by, bw, bh = (float(v) for v in box)
                    sx = max(1.0, bw - 1.0)
                    sy = max(1.0, bh - 1.0)
                    pts = [(bx + nx * sx, by + ny * sy) for nx, ny in pairs]
                else:
                    pts = pairs
        if (
            pts is None
            and isinstance(box, (list, tuple))
            and len(box) == 4
            and all(isinstance(v, (int, float)) for v in box)
        ):
            bx, by, bw, bh = (float(v) for v in box)
            pts = [(bx, by), (bx + bw, by), (bx + bw, by + bh), (bx, by + bh)]
        if pts is None:
            continue
        clamped = [
            (
                round(min(float(width), max(0.0, x)), 2),
                round(min(float(height), max(0.0, y)), 2),
            )
            for x, y in pts
        ]
        xs = [p[0] for p in clamped]
        ys = [p[1] for p in clamped]
        if math.ceil(max(xs)) - math.floor(min(xs)) >= 1 and math.ceil(max(ys)) - math.floor(min(ys)) >= 1:
            polygons.append(clamped)
    return polygons


def _validate_was(was: Sequence[PageSplit]) -> list[tuple[tuple[tuple[float, float], ...], str | None]]:
    """Validate and normalise the `was` split list to compare against `page.splits`."""
    checked: list[tuple[tuple[tuple[float, float], ...], str | None]] = []
    for i, split in enumerate(was):
        if len(split.polygon) < 3:
            raise PageError(f"was split {i + 1}: polygon needs at least 3 vertices")
        pts: list[tuple[float, float]] = []
        for pair in split.polygon:
            if len(pair) != 2:
                raise PageError(f"was split {i + 1}: each vertex must be [x, y]")
            x, y = float(pair[0]), float(pair[1])
            if not (math.isfinite(x) and math.isfinite(y)):
                raise PageError(f"was split {i + 1}: vertex coordinates must be finite")
            pts.append((round(x, 2), round(y, 2)))
        checked.append((tuple(pts), split.cut_id))
    return checked


def _holds_requested(
    page: Page,
    cuts_by_id: dict[str, Cut],
    validated: Sequence[Polygon],
    cut_ids: Sequence[str | None] | None,
    plugin: str | None,
    run_id: str | None,
) -> bool:
    """Whether `page` already holds these applied splits and cuts (repeated Apply)."""
    if len(page.splits) != len(validated):
        return False
    if plugin is not None and plugin != page.plugin:
        return False
    if run_id is not None and run_id != page.run_id:
        return False
    for i, (saved, poly) in enumerate(zip(page.splits, validated, strict=True)):
        if saved.cut_id is None or saved.cut_id not in cuts_by_id:
            return False
        if _polygon_key(saved.polygon) != _polygon_key(poly):
            return False
        if cut_ids is not None and cut_ids[i] is not None and cut_ids[i] != saved.cut_id:
            return False
    return True


def _with_children(gap: Gap) -> list[Gap]:
    """`gap` and every gap inside it."""
    return [gap, *(inner for child in gap.children for inner in _with_children(child))]


def _outputs_of(gaps: Iterable[Gap], keys: Iterable[Key]) -> set[str]:
    """The images and clips that go away with `gaps` and `keys`."""
    return {path for g in gaps for path in [*g.chosen, *(o for r in g.runs for o in r.outputs)]} | {
        key.source for key in keys
    }


def _without_computed_class(gap: Gap) -> Gap:
    """`gap` without the classes a plugin computed, in it or in a gap inside it: they are made anew."""
    own = gap.gap_class if gap.gap_class is not None and gap.gap_class.by is None else None
    if own is gap.gap_class and not gap.children:
        return gap
    children = [_without_computed_class(child) for child in gap.children]
    return gap.model_copy(update={"gap_class": own, "children": children})


def cut_work(project: Project) -> dict[str, str]:
    """A marker, by cut id, of the saved work that would go away with that cut; a cut without any is left out.

    It is another one as soon as a gap beside the cut, a key in such a gap, or an edited timeline
    item of the cut or of such a gap changes. What the app makes by itself does not count: a
    computed gap class, and the automatic values of the timeline. Preprocessing steps are not in it.
    """
    keys_in: dict[str, list[Key]] = defaultdict(list)
    for key in project.keys:
        if key.parent_gap_id is not None:
            keys_in[key.parent_gap_id].append(key)
    edits: dict[str, list[str]] = defaultdict(list)
    for item in project.timeline:
        if item.edited:
            values = item.model_dump(mode="json", by_alias=True)
            edits[item.ref].append(repr([item.ref, *((name, values[name]) for name in item.edited)]))
    work: dict[str, list[str]] = defaultdict(list)
    for cut in project.cuts:
        if cut.id in edits:
            work[cut.id] += edits[cut.id]
    for gap in project.gaps:
        tree = _with_children(gap)
        keys = [key for g in tree if g.id is not None for key in keys_in.get(g.id, ())]
        refs = _outputs_of(tree, keys) | {key.id for key in keys}
        edited = [edit for ref in sorted(refs) if ref in edits for edit in edits[ref]]
        own = _without_computed_class(gap)
        bare = Gap(after=gap.after, before=gap.before, id=gap.id)
        if own == bare and not keys and not edited:
            continue  # Fill makes one only to keep a computed class
        found = [own.model_dump_json(), *(key.model_dump_json() for key in keys), *edited]
        for end in (gap.after, gap.before):
            work[end] += found
    return {
        cut_id: hashlib.sha256("\n".join(found).encode()).hexdigest()[:16] for cut_id, found in work.items()
    }


def _check_cuts_seen(
    project: Project, own: Collection[str], kept: Sequence[str], seen: Sequence[CutSeen]
) -> None:
    """Refuse splits that would take away steps or an order of the cuts that `seen` does not have.

    `own`: the cuts of the page now; `kept`: those that stay, in the order of the new splits. A
    change that these splits leave as it is does not matter.
    """
    order = [c.id for c in project.cuts]
    gone = set(own) - set(kept)
    steps_seen = {c.id: c.steps for c in seen}
    for cut in project.cuts:
        steps = [(s.plugin_id, s.settings, s.enabled) for s in cut.preprocess]
        if cut.id in gone and steps != steps_seen.get(cut.id, []):
            log.info("page splits refused: the preprocessing steps of cut %s changed since", cut.id)
            raise SplitsCutsConflictError(
                "the preprocessing steps of a cut these splits remove changed meanwhile; nothing was saved"
            )
    first = next((i for i, cut_id in enumerate(order) if cut_id in own), len(order))
    left = [*order[:first], *kept, *(cut_id for cut_id in order[first:] if cut_id not in own)]
    if not gone and left == order:
        return
    present = set(order)
    if [c.id for c in seen if c.id in present] != [cut_id for cut_id in order if cut_id in steps_seen]:
        log.info("page splits refused: the order of the cuts changed since")
        raise SplitsCutsConflictError("the order of the cuts changed meanwhile; nothing was saved")
    last = max((i for i, cut_id in enumerate(order) if cut_id in own), default=-1)
    if [cut_id for cut_id in order if cut_id not in gone] != left and any(
        cut_id not in steps_seen for cut_id in order[first + 1 : last]
    ):
        log.info("page splits refused: a cut was inserted between this page's cuts since")
        raise SplitsCutsConflictError("the order of the cuts changed meanwhile; nothing was saved")


def apply_splits(
    op: OpenProject,
    page_id: str,
    polygons: Sequence[Sequence[Sequence[float]]],
    *,
    cut_ids: Sequence[str | None] | None = None,
    plugin: str | None = None,
    run_id: str | None = None,
    insert_index: int | None = None,
    was: Sequence[PageSplit] | None = None,
    cuts_was: Sequence[CutSeen] | None = None,
    work_was: Mapping[str, str] | None = None,
    filling: Collection[tuple[str, ...]] = (),
) -> tuple[Page, list[Cut]]:
    """Apply edited split polygons to `page_id`, cropping cuts into `cuts/` and updating the project.

    When `cut_ids` is provided (aligned with `polygons`), an edited polygon keeps its existing cut
    id (preserving its gaps, keys, derived image, and timeline items) and writes a fresh crop file
    in `cuts/`. Unchanged polygons reuse their existing `Cut` without re-cropping. Removed splits
    drop their old cuts (and any gaps/keys/timeline items on those cuts).

    When `was` is provided (the saved splits this Apply was made from), the core compares
    `page_id`'s saved splits against `was` inside this operation: when they match, the Apply runs
    as normal; when they differ, if `page_id` already holds the requested applied splits (a
    repeated Apply after a lost answer), nothing is written and the existing cuts are returned;
    otherwise `SplitsConflictError` is raised without writing anything. `cuts_was` guards the
    preprocessing steps of removed cuts and the order of the cuts in the same way, and `work_was`
    the other work that goes away with removed cuts.

    Args:
        op: Open project.
        page_id: Target page identifier.
        polygons: Ordered cut polygons in upright page pixel coordinates.
        cut_ids: Optional cut IDs aligned with `polygons` to keep existing cuts in place.
        plugin: Optional segmentation plugin reference (`<id>@<version>`).
        run_id: Optional segmentation run identifier.
        insert_index: Optional cut insertion index when the page has no existing cuts.
        was: Optional saved splits of the page this Apply was made from.
        cuts_was: Optional cuts of the project, in their order, this Apply was made from.
        work_was: Optional `cut_work` of the project this Apply was made from.
        filling: The gaps and cuts, each by its endpoint ids (or `(cut_id,)`), that an unfinished job
            makes something for.

    Returns:
        Updated `(page, cuts)` tuple.

    Raises:
        SplitsConflictError: `was` was given and the page's saved splits changed meanwhile.
        SplitsCutsConflictError: `cuts_was` or `work_was` was given, and something it does not
            have would go.
        SplitsJobError: A cut or gap in `filling` would go away with a removed cut.
        PageError: The page, polygons, or cut IDs are invalid.
    """
    page_idx, page = _find_page(op, page_id)
    validated = [_validate_polygon(raw, page.width, page.height, i) for i, raw in enumerate(polygons)]
    if cut_ids is not None and len(cut_ids) != len(validated):
        raise PageError(f"cut_ids length ({len(cut_ids)}) must match polygons length ({len(validated)})")

    if cut_ids is not None:
        seen_ids: set[str] = set()
        for cid in cut_ids:
            if cid is None:
                continue
            if cid in seen_ids:
                raise PageError(f"duplicate cut id {cid!r} in cut_ids")
            seen_ids.add(cid)

    cuts_by_id = {c.id: c for c in op.project.cuts}
    if was is not None:
        expected = _validate_was(was)
        saved_key = [(_polygon_key(s.polygon), s.cut_id) for s in page.splits]
        if saved_key != expected:
            if _holds_requested(page, cuts_by_id, validated, cut_ids, plugin, run_id):
                log.debug("page splits already saved for page %s; nothing written", page_id)
                return page, [cuts_by_id[s.cut_id] for s in page.splits if s.cut_id is not None]
            log.info("page splits refused: page %s changed since it was read", page_id)
            raise SplitsConflictError("the saved splits of this page changed meanwhile; nothing was saved")

    old_splits_by_cut_id: dict[str, PageSplit] = {}
    reusable_by_poly: dict[tuple[tuple[float, float], ...], list[Cut]] = defaultdict(list)
    old_cut_ids: set[str] = set()
    for s in page.splits:
        if s.cut_id and s.cut_id in cuts_by_id:
            old_cut_ids.add(s.cut_id)
            old_splits_by_cut_id[s.cut_id] = s
            reusable_by_poly[_polygon_key(s.polygon)].append(cuts_by_id[s.cut_id])

    # Validate explicit cut_ids: must belong to this page's existing cuts.
    if cut_ids is not None:
        for cid in cut_ids:
            if cid is not None and cid not in old_cut_ids:
                raise PageError(f"cut {cid!r} does not belong to page {page.id!r}")

    # Plan each split: (polygon, existing_cut_to_keep_id_of, needs_crop)
    plan: list[tuple[Polygon, Cut | None, bool]] = []
    reused_ids: set[str] = set()
    recropped_ids: set[str] = set()
    """Reused cuts that get a new image: their computed gap classes are stale."""
    to_crop_count = 0

    if cut_ids is not None:
        for poly, cid in zip(validated, cut_ids, strict=True):
            if cid is not None:
                existing = cuts_by_id[cid]
                reused_ids.add(cid)
                unchanged = _polygon_key(poly) == _polygon_key(old_splits_by_cut_id[cid].polygon)
                plan.append((poly, existing, not unchanged))
                if not unchanged:
                    to_crop_count += 1
            else:
                plan.append((poly, None, True))
                to_crop_count += 1
    else:
        for poly in validated:
            key = _polygon_key(poly)
            bucket = reusable_by_poly.get(key)
            if bucket:
                existing = bucket.pop(0)
                reused_ids.add(existing.id)
                plan.append((poly, existing, False))
            else:
                plan.append((poly, None, True))
                to_crop_count += 1

    if cuts_was is not None:
        _check_cuts_seen(op.project, old_cut_ids, [c.id for _, c, _ in plan if c is not None], cuts_was)

    # Gaps, keys, and timeline references of cuts that are removed (not reused) go with them.
    gone = old_cut_ids - reused_ids
    if gone:
        if work_was is not None:
            now = cut_work(op.project)
            if any(now.get(cut_id) != work_was.get(cut_id) for cut_id in gone):
                log.info("page splits refused: work on a cut they remove changed since")
                raise SplitsCutsConflictError(
                    "work on a cut these splits remove changed meanwhile; nothing was saved"
                )
        removed = [g for g in op.project.gaps if g.after in gone or g.before in gone]
        removed_tree = [item for root in removed for item in _with_children(root)]
        removed_gap_ids = {g.id for g in removed_tree}
        removed_keys = {key.id for key in op.project.keys if key.parent_gap_id in removed_gap_ids}
        if any(end in gone or end in removed_keys for ends in filling for end in ends):
            log.info("page splits refused: a job for a cut or gap they remove has not finished")
            raise SplitsJobError(
                "a job for a cut or gap these splits remove has not finished; wait for it or cancel it. "
                "Nothing was saved"
            )
        gaps = [g for g in op.project.gaps if g not in removed]
        dropped_outputs = _outputs_of(removed_tree, [k for k in op.project.keys if k.id in removed_keys])
        keys = [key for key in op.project.keys if key.id not in removed_keys]
        timeline = [
            t
            for t in op.project.timeline
            if t.ref not in gone | removed_keys and t.ref not in dropped_outputs
        ]
    else:
        gaps = list(op.project.gaps)
        keys = list(op.project.keys)
        timeline = list(op.project.timeline)

    fresh_ids = iter(_next_ids(op, to_crop_count)) if to_crop_count else iter(())
    page_stem = PurePosixPath(page.name or page.id).stem
    written: list[Path] = []
    page_cuts: list[Cut] = []
    new_splits: list[PageSplit] = []

    try:
        upright: Image.Image | None = None
        if to_crop_count > 0:
            src_path = op.resolve(page.src)
            if not src_path.is_file():
                raise PageError(f"source page image is missing: {page.src}")
            with Image.open(src_path) as raw_im:
                transposed = ImageOps.exif_transpose(raw_im)
                upright = transposed.convert("RGBA" if _has_alpha(transposed) else "RGB")
        try:
            for i, (poly, existing_cut, needs_crop) in enumerate(plan):
                if existing_cut is not None and not needs_crop:
                    page_cuts.append(existing_cut)
                    new_splits.append(PageSplit(polygon=[[x, y] for x, y in poly], cut_id=existing_cut.id))
                    continue
                assert upright is not None
                file_id = next(fresh_ids)
                rel = f"cuts/{file_id}.png"
                target = op.resolve(rel)
                if target.exists():
                    raise PageError(f"{rel} already exists in the project folder")
                target.parent.mkdir(parents=True, exist_ok=True)
                cropped = _crop_polygon(upright, poly)
                written.append(target)
                cropped.save(target, format="PNG")
                if existing_cut is not None:
                    # Keep the cut's id, name, and derived image so gaps/keys/timeline stay attached.
                    cut = existing_cut.model_copy(update={"src": rel})
                    recropped_ids.add(cut.id)
                else:
                    cut = Cut(id=file_id, src=rel, name=f"{page_stem}_cut_{i + 1:02d}.png")
                page_cuts.append(cut)
                new_splits.append(PageSplit(polygon=[[x, y] for x, y in poly], cut_id=cut.id))
        finally:
            if upright is not None:
                upright.close()

        # The page's first cuts replace the untouched blank cut a new project starts with.
        blank = untouched_blank_cut(op.project) if page_cuts else None
        # Place the page's cuts at the position of its first previous cut, or at insert_index / end.
        existing_cuts = [c for c in op.project.cuts if blank is None or c.id != blank.id]
        first_old = next((idx for idx, c in enumerate(existing_cuts) if c.id in old_cut_ids), None)
        remaining = [c for c in existing_cuts if c.id not in old_cut_ids]
        if first_old is not None:
            at = sum(1 for c in existing_cuts[:first_old] if c.id not in old_cut_ids)
        else:
            at = 0 if blank is not None else _check_index(insert_index, len(remaining))
        new_cuts = [*remaining[:at], *page_cuts, *remaining[at:]]

        if blank is not None:
            timeline = [t for t in timeline if t.ref != blank.id]
        # A re-cropped cut has a new image: a class computed from the old one is stale.
        gaps = clear_computed_classes(gaps, recropped_ids)

        updated_page = page.model_copy(
            update={
                "splits": new_splits,
                "plugin": plugin if plugin is not None else page.plugin,
                "run_id": run_id if run_id is not None else page.run_id,
            }
        )
        new_pages = list(op.project.pages)
        new_pages[page_idx] = updated_page

        _commit(
            op,
            cuts=new_cuts,
            gaps=gaps,
            timeline=timeline,
            keys=keys,
            pages=new_pages,
        )
    except BaseException:
        for path in written:
            path.unlink(missing_ok=True)
        raise

    return updated_page, page_cuts


def apply_segment_run(
    op: OpenProject,
    page_id: str,
    record: RunRecord,
    *,
    apply: bool = True,
    filling: Collection[tuple[str, ...]] = (),
) -> tuple[Page, list[Cut]]:
    """Populate `page_id` splits from a succeeded `segment` run record (`filling` as in `apply_splits`)."""
    if record.role != "segment":
        raise PageError(f"run {record.id!r} has role {record.role!r}, expected 'segment'")
    if record.state != "succeeded":
        raise PageError(f"run {record.id!r} did not succeed (state: {record.state!r})")
    page_idx, page = _find_page(op, page_id)
    run_page = record.input.get("page")
    if run_page != page.src:
        raise PageError(f"run {record.id!r} was made for {run_page!r}, not {page.src!r}")
    polygons = polygons_from_segment_data(record.data, page.width, page.height)
    if not polygons:
        raise PageError(f"segment run {record.id!r} produced no cut polygons")
    plugin_ref = f"{record.plugin_id}@{record.plugin_version}"
    if apply:
        return apply_splits(op, page_id, polygons, plugin=plugin_ref, run_id=record.id, filling=filling)
    if any(s.cut_id is not None for s in page.splits):
        raise PageError(f"page {page.id!r} already has applied cuts; use apply=true to replace them cleanly")
    updated_page = page.model_copy(
        update={
            "splits": [PageSplit(polygon=[[x, y] for x, y in poly], cut_id=None) for poly in polygons],
            "plugin": plugin_ref,
            "run_id": record.id,
        }
    )
    new_pages = list(op.project.pages)
    new_pages[page_idx] = updated_page
    _commit(
        op,
        cuts=list(op.project.cuts),
        gaps=list(op.project.gaps),
        timeline=list(op.project.timeline),
        pages=new_pages,
    )
    return updated_page, []


__all__ = [
    "CutSeen",
    "PageError",
    "Polygon",
    "SplitsConflictError",
    "SplitsCutsConflictError",
    "SplitsJobError",
    "apply_segment_run",
    "apply_splits",
    "cut_work",
    "import_page",
    "polygons_from_segment_data",
]
