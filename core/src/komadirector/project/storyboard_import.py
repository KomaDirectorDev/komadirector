"""Import a `storyboard.json` and its `inbetween_plan.json` (FR-5).

Both are plain JSON files that a storyboard tool writes: a storyboard lists the panels of a comic in
reading order with their camera preset, and an in-between plan describes each boundary between two
consecutive panels, with a prompt.

What is carried over:

- each panel becomes a cut (its crop is copied into `cuts/`, the original is never touched);
- each panel's `durationFrames`, `motion`, `transition` and `focus` become a timeline item, back to
  back, with those properties marked as the author's (`edited`, FR-14), so a rebuild keeps them and
  "Auto" in the Timeline inspector replaces one with the automatic value; a `fade` (or another gap
  transition) between two imported panels is stored on the gap between their cuts instead, where
  Fill shows it too;
- the storyboard's `fps`, `width` and `height` become the project settings when the project has no
  cuts yet;
- each boundary of the plan with a prompt becomes the prompt of the gap between its two cuts.

What has no place in `project.json` yet is reported in `StoryboardImport.notes` instead of being
dropped silently (shake, panel polygons, the plan's budget and per-boundary numbers). A focus
outside the image is not imported either; that item is centred, and a note says so.

Panel `src` paths are relative to the tool's `renderer/public` folder, which usually is not the
folder holding `storyboard.json`. Unless `images_root` is given, the crops are looked up below the
storyboard's folder and its parents, directly or under `renderer/public` or `public`, and finally as
`crops/<file name>` next to the storyboard.

The import is one operation: both files and the whole new project are validated before anything is
saved, and copied files are removed again if it fails.
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, cast, get_args

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .cuts import CutError, _commit, _copy_sources, _file_opener, _next_ids, _Source, untouched_blank_cut
from .model import (
    Cut,
    Gap,
    GapTransition,
    ProjectSettings,
    Prompt,
    TimelineField,
    TimelineItem,
    check_relative,
)
from .store import OpenProject

STORYBOARD_FILE = "storyboard.json"
PLAN_FILE = "inbetween_plan.json"
PROMPT_BY_PREFIX = "inbetween_plan"
"""An imported prompt has `by` = `inbetween_plan:<source>` (vlm, template); a manual one is the user's."""


class StoryboardImportError(CutError):
    """A storyboard or in-between plan cannot be imported."""


class _Doc(BaseModel):
    # Unknown keys are ignored, so the output of a newer pipeline still imports.
    model_config = ConfigDict(extra="ignore")


class _Panel(_Doc):
    id: str = Field(min_length=1)
    src: str = Field(min_length=1)
    durationFrames: int = Field(gt=0)
    motion: str = Field(min_length=1)
    transition: str = Field(min_length=1)
    focus: tuple[float, float] | None = None
    shake: bool = False
    polygon: list[tuple[float, float]] | None = None


def _focus(panel: _Panel) -> list[float] | None:
    """The panel's camera focus, if it lies in the image (fractions 0..1)."""
    if panel.focus is None or not all(0 <= v <= 1 for v in panel.focus):
        return None
    return list(panel.focus)


class _Storyboard(_Doc):
    jobId: str = Field(min_length=1)
    fps: int = Field(gt=0)
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    panels: list[_Panel] = Field(min_length=1)


class _Boundary(_Doc):
    id: str = ""
    aId: str = Field(min_length=1)
    bId: str = Field(min_length=1)
    prompt: str = ""
    promptSource: str | None = None
    selected: bool = True


class _Plan(_Doc):
    jobId: str = Field(min_length=1)
    promptSource: str | None = None
    boundaries: list[_Boundary] = Field(default_factory=list)


@dataclass(frozen=True)
class StoryboardImport:
    """What an import added to the project."""

    job_id: str
    cuts: list[Cut]
    panel_cuts: dict[str, str]
    """Panel id -> new cut id."""
    prompts: int
    """Gaps that received a prompt from the plan."""
    storyboard: Path
    plan: Path | None
    images_root: Path | None
    """The folder panel `src` paths were resolved against (None: the `crops/` fallback)."""
    settings_applied: bool
    notes: list[str] = field(default_factory=list)


def _read[D: _Doc](path: Path, model: type[D], what: str) -> D:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as e:
        raise StoryboardImportError(f"cannot read {what} {path}: {e}") from e
    try:
        data: Any = json.loads(text)
    except json.JSONDecodeError as e:
        raise StoryboardImportError(f"{path} is not valid JSON: {e}") from e
    try:
        return model.model_validate(data)
    except ValidationError as e:
        raise StoryboardImportError(f"{path} is not a {what}: {e}") from e


def _check_src(src: str) -> str:
    try:
        check_relative(src)
    except ValueError as e:
        raise StoryboardImportError(f"panel src {src!r}: {e}") from e
    if ":" in src:
        raise StoryboardImportError(f"panel src {src!r}: must be a relative path")
    return src


def _below(root: Path, src: str) -> Path | None:
    path = root.joinpath(*PurePosixPath(src).parts)
    try:
        if path.resolve().is_relative_to(root.resolve()) and path.is_file():
            return path
    except OSError:
        return None
    return None


def candidate_roots(storyboard: Path) -> list[Path]:
    """Folders a storyboard's panel `src` paths may be relative to, most likely first."""
    roots: list[Path] = []
    for folder in [storyboard.parent, *storyboard.parent.parents]:
        roots += [folder, folder / "renderer" / "public", folder / "public"]
    return roots


def resolve_images(
    storyboard: Path, srcs: Sequence[str], images_root: Path | None = None
) -> tuple[Path | None, list[Path]]:
    """Find the crop file of every panel `src`; the module docstring gives the search order."""
    roots = [images_root] if images_root is not None else candidate_roots(storyboard)
    for root in roots:
        found = [_below(root, src) for src in srcs]
        if all(p is not None for p in found):
            return root, [p for p in found if p is not None]
    if images_root is None:
        flat = [storyboard.parent / "crops" / PurePosixPath(src).name for src in srcs]
        names = [p.name for p in flat]
        if len(set(names)) == len(names) and all(p.is_file() for p in flat):
            return None, flat
    where = f"in {images_root}" if images_root is not None else f"below {storyboard.parent} or its parents"
    missing = next(src for src in srcs if not any(_below(r, src) for r in roots))
    raise StoryboardImportError(
        f"panel image {missing!r} not found {where}; give the folder the panel paths are relative to "
        "(the storyboard tool's renderer/public folder)"
    )


def _find_plan(storyboard: Path, plan: Path | None, with_plan: bool) -> Path | None:
    if plan is not None:
        if not plan.is_file():
            raise StoryboardImportError(f"in-between plan not found: {plan}")
        return plan
    sibling = storyboard.parent / PLAN_FILE
    return sibling if with_plan and sibling.is_file() else None


def _check_plan(plan: _Plan, board: _Storyboard) -> None:
    if plan.jobId != board.jobId:
        raise StoryboardImportError(f"the plan is for job {plan.jobId!r}, the storyboard for {board.jobId!r}")
    known = {p.id for p in board.panels}
    for b in plan.boundaries:
        for ref in (b.aId, b.bId):
            if ref not in known:
                raise StoryboardImportError(f"plan boundary {b.id or b.aId} refers to unknown panel {ref!r}")
        if b.aId == b.bId:
            raise StoryboardImportError(f"plan boundary {b.id or b.aId} joins panel {b.aId!r} to itself")
    pairs = [(b.aId, b.bId) for b in plan.boundaries]
    if len(set(pairs)) != len(pairs):
        raise StoryboardImportError("plan has more than one boundary for the same pair of panels")


def _plan_gaps(plan: _Plan, panel_cuts: dict[str, str]) -> list[Gap]:
    gaps: list[Gap] = []
    for b in plan.boundaries:
        text = b.prompt.strip()
        if not text:
            continue
        source = b.promptSource or plan.promptSource
        by = None if source in (None, "manual") else f"{PROMPT_BY_PREFIX}:{source}"
        gaps.append(Gap(after=panel_cuts[b.aId], before=panel_cuts[b.bId], prompt=Prompt(text=text, by=by)))
    return gaps


def _plan_notes(plan: _Plan, panel_ids: Sequence[str]) -> list[str]:
    notes: list[str] = []
    adjacent = set(itertools.pairwise(panel_ids))
    apart = sum(1 for b in plan.boundaries if (b.aId, b.bId) not in adjacent)
    if apart:
        notes.append(f"{apart} plan boundar(ies) join panels that are not adjacent; their gaps stay inactive")
    unselected = sum(1 for b in plan.boundaries if not b.selected)
    if unselected:
        notes.append(f"{unselected} boundar(ies) not selected in the plan were imported like the others")
    notes.append(
        "not imported from the plan: budget, category, similarity, nKeys, insertFrames and estimates "
        "(no place in project.json yet)"
    )
    return notes


def import_storyboard(
    op: OpenProject,
    storyboard: Path,
    *,
    plan: Path | None = None,
    with_plan: bool = True,
    images_root: Path | None = None,
) -> StoryboardImport:
    """Append the panels of `storyboard` as cuts, with timeline items and the plan's gap prompts.

    `storyboard` may be the file or the folder holding it. `plan` defaults to `inbetween_plan.json`
    next to the storyboard when `with_plan` is true.
    """
    storyboard = Path(storyboard)
    if storyboard.is_dir():
        storyboard = storyboard / STORYBOARD_FILE
    if not storyboard.is_file():
        raise StoryboardImportError(f"storyboard not found: {storyboard}")
    board = _read(storyboard, _Storyboard, "storyboard")
    panel_ids = [p.id for p in board.panels]
    if len(set(panel_ids)) != len(panel_ids):
        raise StoryboardImportError("storyboard has duplicate panel ids")
    srcs = [_check_src(p.src) for p in board.panels]

    plan_path = _find_plan(storyboard, plan, with_plan)
    plan_doc = _read(plan_path, _Plan, "in-between plan") if plan_path is not None else None
    if plan_doc is not None:
        _check_plan(plan_doc, board)

    root, files = resolve_images(storyboard, srcs, images_root)

    project = op.project
    # The storyboard replaces the untouched blank cut a new project starts with.
    blank = untouched_blank_cut(project)
    kept_cuts = [] if blank is not None else list(project.cuts)
    notes: list[str] = []
    settings_applied = not kept_cuts
    wanted = ProjectSettings(width=board.width, height=board.height, fps=board.fps)
    settings = wanted if settings_applied else project.settings
    if not settings_applied and wanted != settings:
        notes.append(
            f"project settings kept ({settings.width}x{settings.height} @ {settings.fps} fps); "
            f"the storyboard uses {board.width}x{board.height} @ {board.fps} fps"
        )

    ids = _next_ids(op, len(board.panels))
    panel_cuts = dict(zip(panel_ids, ids, strict=True))
    timeline = [t for t in project.timeline if blank is None or t.ref != blank.id]
    # The transition between two imported (adjacent) cuts belongs to their gap, the one
    # value Fill and the Timeline inspector both show; `cut` is the gap's default and needs nothing.
    gap_transitions: dict[tuple[str, str], GapTransition] = {}
    previous: str | None = None
    for panel, cut_id in zip(board.panels, ids, strict=True):
        edited: list[TimelineField] = ["durationFrames", "motion"]
        if _focus(panel) is not None:
            edited.append("focus")
        if previous is not None and panel.transition in get_args(GapTransition):
            if panel.transition != "cut":
                gap_transitions[(previous, cut_id)] = cast(GapTransition, panel.transition)
        else:
            edited.append("transition")
        timeline.append(
            TimelineItem(
                ref=cut_id,
                duration_frames=panel.durationFrames,
                motion=panel.motion,
                transition=panel.transition,
                focus=_focus(panel),
                edited=edited,
            )
        )
        previous = cut_id

    new_gaps = _plan_gaps(plan_doc, panel_cuts) if plan_doc is not None else []
    new_gaps = [
        gap.model_copy(update={"transition": gap_transitions.pop((gap.after, gap.before))})
        if (gap.after, gap.before) in gap_transitions
        else gap
        for gap in new_gaps
    ] + [
        Gap(after=after, before=before, transition=value)
        for (after, before), value in gap_transitions.items()
    ]
    if plan_doc is not None:
        notes += _plan_notes(plan_doc, panel_ids)
    dropped = [
        name
        for name, used in (
            ("shake", any(p.shake for p in board.panels)),
            ("polygon", any(p.polygon for p in board.panels)),
        )
        if used
    ]
    if dropped:
        notes.append(
            f"not imported from the storyboard: panel {', '.join(dropped)} (no place in project.json yet)"
        )
    outside = [p.id for p in board.panels if p.focus is not None and _focus(p) is None]
    if outside:
        notes.append(f"panel focus outside the image, centred instead: {', '.join(outside)}")

    sources = [
        _Source(PurePosixPath(src).name, _file_opener(path)) for src, path in zip(srcs, files, strict=True)
    ]
    written: list[Path] = []
    try:
        new_cuts = _copy_sources(op, ids, sources, written=written)
        _commit(
            op,
            cuts=[*kept_cuts, *new_cuts],
            gaps=[*project.gaps, *new_gaps],
            timeline=timeline,
            settings=settings,
        )
    except BaseException as e:
        for path in written:
            path.unlink(missing_ok=True)
        if isinstance(e, ValidationError):
            raise StoryboardImportError(str(e)) from e
        raise
    return StoryboardImport(
        job_id=board.jobId,
        cuts=new_cuts,
        panel_cuts=panel_cuts,
        prompts=sum(1 for gap in new_gaps if gap.prompt.text),
        storyboard=storyboard,
        plan=plan_path,
        images_root=root,
        settings_applied=settings_applied,
        notes=notes,
    )
