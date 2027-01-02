"""Gap management (FR-8, FR-9): prompts, candidate selection, run history, and discarding.

Every mutating operation validates the whole project before saving atomically, rolling back the
in-memory project if validation or disk write fails.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import re
from collections.abc import Callable
from itertools import pairwise
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from PIL import Image, UnidentifiedImageError
from pydantic import ValidationError

from ..fileio import replace_file
from ..plugins.contract import (
    DATA_FPS,
    DATA_FRAMES,
    DATA_HEIGHT,
    DATA_WIDTH,
    GapClass,
    Intent,
    MotionLimits,
    Role,
)
from . import timing
from .errors import ProjectError
from .model import (
    CLIP_MEDIA_TYPES,
    ClipUpscale,
    Gap,
    GapClassInfo,
    GapClip,
    GapTransition,
    Key,
    PairNote,
    Project,
    Prompt,
    Run,
    TimelineItem,
    check_relative,
    retime_items,
)
from .store import OpenProject, PromptField, PromptWrite

if TYPE_CHECKING:
    from ..runs import RunRecord

log = logging.getLogger(__name__)

CANDIDATE_FOLDERS = ("runs", "gaps")
MASK_MAX_BYTES = 32 * 1024 * 1024
"""Largest mask upload accepted, in bytes (a single-channel PNG of a large cut is far smaller)."""
MASK_MAX_PIXELS = 64 * 1024 * 1024
"""Largest mask accepted, in pixels."""


class GapError(ProjectError):
    """A gap operation was given bad input (unknown cut, invalid path, failed run, ...)."""


class IntentConflictError(GapError):
    """A field of a gap's intent is not what the change was made from any more; nothing was written."""


def require_pair(project: Project, after: str, before: str) -> None:
    """Ensure `after` and `before` identify two distinct cuts in `project`."""
    known = {c.id for c in project.cuts} | {key.id for key in project.keys}
    for ref in (after, before):
        if ref not in known:
            raise GapError(f"unknown cut {ref!r}")
    if after == before:
        raise GapError(f"gap from cut {after!r} to itself")


def end_image(
    ref: str,
    cut: Callable[[str], tuple[str, str | None] | None],
    key: Callable[[str], str | None],
) -> str | None:
    """The image a job gets for one end of a gap; None when there is no such cut or key.

    For a cut its preprocessed image if it has one, else its own; for a key its accepted output, or the
    image of the cut it stands for. `cut` gives a cut's (image, preprocessed image) and `key` what a key's
    `source` names. The assistant's tools look them up in the core's answer and the approval check in the
    project, by this one rule.
    """
    images = cut(ref)
    if images is None:
        source = key(ref)
        if source is None:
            return None
        images = cut(source)
        if images is None:
            return source
    return images[1] or images[0]


def find_gap(project: Project, after: str, before: str) -> Gap | None:
    """Return the gap for `(after, before)`, or None if none exists yet."""
    return next((g for g in project.all_gaps() if g.after == after and g.before == before), None)


def _commit_gaps(op: OpenProject, gaps: list[Gap], timeline: list[TimelineItem] | None = None) -> Project:
    """Validate the whole project with `gaps` (and `timeline`), save atomically, and roll back on failure."""
    previous = op.project
    update: dict[str, object] = {"gaps": gaps}
    if timeline is not None:
        update["timeline"] = timeline
    try:
        new = Project.model_validate({**previous.model_dump(), **update})
    except ValidationError as e:
        raise GapError(str(e)) from e
    op.project = new
    try:
        op.save()
    except BaseException:
        op.project = previous
        raise
    return new


def _update_gap(
    op: OpenProject,
    after: str,
    before: str,
    transform: Callable[[Gap], Gap],
    timeline: list[TimelineItem] | None = None,
) -> Project:
    """Validate `(after, before)`, apply `transform` to an existing or new gap, and save (with `timeline`).

    Nothing is saved when `transform` returns the gap it was given and there is no `timeline`.
    """
    require_pair(op.project, after, before)
    same = False

    def transformed(gap: Gap) -> Gap:
        nonlocal same
        new = transform(gap)
        same = new is gap and timeline is None
        return new

    def update(gaps: list[Gap]) -> tuple[list[Gap], bool]:
        out: list[Gap] = []
        found = False
        for existing in gaps:
            if existing.after == after and existing.before == before:
                out.append(transformed(existing))
                found = True
            else:
                children, child_found = update(existing.children)
                found |= child_found
                out.append(existing.model_copy(update={"children": children}) if child_found else existing)
        return out, found

    gaps, found = update(list(op.project.gaps))
    if found:
        return op.project if same else _commit_gaps(op, gaps, timeline)
    key_ids = {key.id for key in op.project.keys}
    if after in key_ids or before in key_ids:
        raise GapError(f"unknown child gap {after!r} -> {before!r}")
    gaps.append(transformed(Gap(after=after, before=before)))
    return op.project if same else _commit_gaps(op, gaps, timeline)


def set_prompt(
    op: OpenProject,
    after: str,
    before: str,
    text: str | None = None,
    by: str | None = None,
    *,
    negative: str | None = None,
    write_id: str | None = None,
) -> Project:
    """Set the prompt and the negative prompt for gap `(after, before)`, creating the gap if needed.

    None keeps what the gap has, so a client that writes one of them never replaces the other with an old
    value. In the project `by` credits `text` and is used only with it. Once saved, the write is noted in
    `op.prompt_writes` for each field it gave, with `write_id` and `by`, also when the words are the same.
    """

    def update(gap: Gap) -> Gap:
        old = gap.prompt
        prompt = Prompt(
            text=old.text if text is None else text,
            by=old.by if text is None else by,
            negative=old.negative if negative is None else negative,
        )
        return gap.model_copy(update={"prompt": prompt})

    try:
        project = _update_gap(op, after, before, update)
    except ValidationError as e:
        raise GapError(str(e)) from e
    written = PromptWrite(write_id, by, op.revision)
    fields: tuple[tuple[PromptField, str | None], ...] = (("text", text), ("negative", negative))
    op.prompt_writes = {
        **op.prompt_writes,
        **{(after, before, name): written for name, value in fields if value is not None},
    }
    # Only which fields were written: a prompt is the user's text and never goes to the log.
    log.debug("gap prompt saved (text: %s, negative: %s)", text is not None, negative is not None)
    return project


def set_pair_note(op: OpenProject, after: str, before: str, note: PairNote | None) -> Project:
    """Annotate a playback transition. A split pair keeps its historical note."""
    gap = find_gap(op.project, after, before)
    cuts = [cut.id for cut in op.project.cuts]
    active = (
        (after, before) in pairwise(cuts)
        if gap is None
        else not gap.children and gap in Project._walk_gaps(op.project.active_gaps())
    )
    if not active:
        raise GapError(f"keys {after!r} and {before!r} are not an adjacent pair")
    if (gap.pair_note if gap is not None else None) == note:
        return op.project
    return _update_gap(op, after, before, lambda g: g.model_copy(update={"pair_note": note}))


def set_gap_class(
    op: OpenProject,
    after: str,
    before: str,
    value: GapClass | None,
    *,
    by: str | None = None,
    run_id: str | None = None,
) -> Project:
    """Set the class of gap `(after, before)`; `by=None` means the author set it.

    `value=None` clears the class, so the next computed one is stored again. A computed class
    (`by` set) never replaces one the author set.
    """
    existing = find_gap(op.project, after, before)
    current = existing.gap_class if existing is not None else None
    if by is not None and current is not None and current.by is None:
        return op.project
    try:
        info = GapClassInfo(value=value, by=by, run_id=run_id) if value is not None else None
    except ValidationError as e:
        raise GapError(str(e)) from e
    if existing is not None and current == info:
        return op.project
    return _update_gap(op, after, before, lambda g: g.model_copy(update={"gap_class": info}))


def set_transition(
    op: OpenProject,
    after: str,
    before: str,
    transition: GapTransition | None,
    timeline: list[TimelineItem] | None = None,
) -> Project:
    """Fill gap `(after, before)` with a plain timeline transition instead of generated frames.

    Only a root gap between two adjacent cuts takes a transition: the timeline plays it into cut
    `before` instead of everything inside the gap, accepted keys included. The chosen candidates
    and keys are kept, so clearing the transition plays them again. Clearing is always allowed.

    The gap is the one source of the transition into `before`: the timeline item of cut
    `before` takes the new value (`cut` when cleared) and loses a transition the author set on the
    item; a hold of that cut before a later key is left alone. `timeline`, when given, is the
    timeline to save with it (an edit made in the Timeline inspector); otherwise the saved one.
    """
    require_pair(op.project, after, before)
    existing = find_gap(op.project, after, before)
    if timeline is None and (existing.transition if existing is not None else None) == transition:
        return op.project
    if transition is not None:
        if existing is not None and existing not in op.project.gaps:
            raise GapError("a transition fills a whole gap between two cuts, not a gap between keys")
        if (after, before) not in pairwise(c.id for c in op.project.cuts):
            raise GapError(f"cuts {after!r} and {before!r} are not adjacent")
    # Only an active gap (its cuts adjacent) plays into cut `before`; clearing an inactive one leaves
    # the timeline alone.
    active = (after, before) in pairwise(c.id for c in op.project.cuts)
    saved = op.project.timeline if timeline is None else timeline
    entered = next((i for i, item in enumerate(saved) if item.ref == before), None) if active else None
    items = [
        item.model_copy(
            update={
                "transition": transition or "cut",
                "edited": [field for field in item.edited if field != "transition"],
            }
        )
        if index == entered
        else item
        for index, item in enumerate(saved)
    ]
    return _update_gap(op, after, before, lambda g: g.model_copy(update={"transition": transition}), items)


def clear_computed_classes(gaps: list[Gap], cut_ids: set[str]) -> list[Gap]:
    """Gaps with the computed class (`by` set) removed wherever an endpoint is one of `cut_ids`.

    Called when a cut's image changes (a preprocess output, a page re-split): the class was computed
    from the old image. A class the author set stays.
    """

    def clear(gap: Gap) -> Gap:
        children = [clear(child) for child in gap.children]
        stale = (
            gap.gap_class is not None
            and gap.gap_class.by is not None
            and not {gap.after, gap.before}.isdisjoint(cut_ids)
        )
        if not stale and all(a is b for a, b in zip(children, gap.children, strict=True)):
            return gap
        return gap.model_copy(update={"children": children, **({"gap_class": None} if stale else {})})

    return [clear(gap) for gap in gaps]


CLIP_ROLES = (Role.MOTION.value, Role.UPSCALE.value)


def _clip_outputs(gap: Gap | None) -> set[str]:
    """Outputs of the gap's motion and upscale runs: clips, which go on the timeline only as the gap's
    clip (`set_clip`), never as chosen stills or keys."""
    if gap is None:
        return set()
    return {o for run in gap.runs if run.plugin.split(".", 1)[0] in CLIP_ROLES for o in run.outputs}


def set_intent(
    op: OpenProject, after: str, before: str, intent: Intent, key_ids: list[str | None]
) -> Project:
    """Save the author's intent and step-to-key links as one project update."""

    def update(gap: Gap) -> Gap:
        _check_step_keys(op, gap, len(intent.steps), key_ids)
        return gap.model_copy(update={"intent": intent, "intent_key_ids": key_ids})

    return _update_gap(op, after, before, update)


def _check_step_keys(op: OpenProject, gap: Gap, steps: int, key_ids: list[str | None]) -> None:
    """Refuse step key links that do not fit the number of `steps` or name a key outside `gap`."""
    if key_ids and len(key_ids) != steps:
        raise GapError("intent key links must match the number of steps")
    endpoints = {gap.after, gap.before}
    pending = list(gap.children)
    while pending:
        child = pending.pop()
        endpoints.update((child.after, child.before))
        pending.extend(child.children)
    known_keys = {key.id for key in op.project.keys}
    if any(key is not None and key not in (endpoints & known_keys) for key in key_ids):
        raise GapError("intent step key must belong to this gap")


def change_intent(
    op: OpenProject, after: str, before: str, changes: dict[str, Any], was: dict[str, Any]
) -> Project:
    """Write only the `changes` of a gap's intent, each made from the value in `was`.

    The steps and their key links (`steps`, `key_ids`) are one field. A missing intent has empty fields.
    The fields are compared and written in one project update, so call it in the owner's slot. A field
    that already holds its new value is no conflict: a save sent again after its answer was lost ends well.

    Args:
        op: Open project.
        after: The cut or key the gap starts at.
        before: The cut or key the gap ends at.
        changes: New values by field name; `steps` and `key_ids` come together.
        was: The value each field of `changes` was changed from.

    Returns:
        The project, unchanged when every field already holds its new value.

    Raises:
        IntentConflictError: A field holds neither value. Nothing is written.
        GapError: The gap or a linked key does not exist, or the links do not fit the steps.
    """

    def value(fields: dict[str, Any], name: str) -> Any:
        """One field as compared: lists by content, steps with a link (or None) each."""
        if name != "steps":
            return fields[name] if isinstance(fields[name], str) else list(fields[name])
        steps, links = list(fields["steps"]), list(fields["key_ids"])
        return steps, links or [None] * len(steps)

    names = [name for name in changes if name != "key_ids"]
    written: list[str] = []

    def update(gap: Gap) -> Gap:
        intent = gap.intent or Intent()
        saved = {**{name: getattr(intent, name) for name in names}, "key_ids": gap.intent_key_ids}
        written[:] = [name for name in names if value(saved, name) != value(changes, name)]
        conflicts = [name for name in written if value(saved, name) != value(was, name)]
        if conflicts:
            log.info("intent change refused: %s changed since it was read", ", ".join(conflicts))
            raise IntentConflictError(
                f"the saved intent changed meanwhile ({', '.join(conflicts)}); nothing was saved"
            )
        if not written:
            return gap
        update: dict[str, Any] = {}
        if "steps" in written:
            _check_step_keys(op, gap, len(changes["steps"]), changes["key_ids"])
            update["intent_key_ids"] = list(changes["key_ids"])
        new = {name: changes[name] for name in written}
        update["intent"] = Intent.model_validate({**intent.model_dump(), **new})
        return gap.model_copy(update=update)

    project = _update_gap(op, after, before, update)
    log.debug("gap intent saved (fields: %s)", ", ".join(written) or "none, already saved")
    return project


def _validate_candidate(op: OpenProject, path: str) -> str:
    try:
        check_relative(path)
    except ValueError as e:
        raise GapError(str(e)) from e
    parts = PurePosixPath(path).parts
    if len(parts) < 2 or parts[0] not in CANDIDATE_FOLDERS:
        raise GapError(f"candidate must be inside runs/ or gaps/: {path!r}")
    if not op.resolve(path).is_file():
        raise GapError(f"candidate file not found: {path!r}")
    return PurePosixPath(path).as_posix()


def _validate_chosen(op: OpenProject, gap: Gap | None, chosen: list[str]) -> list[str]:
    clips = _clip_outputs(gap)
    selected: list[str] = []
    for path in chosen:
        normalized = _validate_candidate(op, path)
        if normalized in clips:
            raise GapError(
                f"{normalized!r} is a clip; a clip fills its gap as the gap's clip, it is not chosen"
            )
        if normalized in selected:
            raise GapError(f"duplicate candidate path: {path!r}")
        selected.append(normalized)  # stored as checked, so later comparisons match
    return selected


def set_chosen(op: OpenProject, after: str, before: str, chosen: list[str]) -> Project:
    """Set the ordered list of chosen candidates for gap `(after, before)`."""
    require_pair(op.project, after, before)
    selected = _validate_chosen(op, find_gap(op.project, after, before), chosen)
    return _update_gap(op, after, before, lambda g: g.model_copy(update={"chosen": selected}))


def _positive_int(data: dict[str, object], key: str) -> int | None:
    value = data.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _limit_problems(clip: GapClip, limits: MotionLimits) -> list[str]:
    """How a clip's reported frames, fps and size disagree with what its plugin declares it makes."""
    problems = limits.problems(clip.frames) if clip.frames is not None else []
    if limits.fps is not None and clip.fps is not None and clip.fps != limits.fps:
        problems.append(f"{clip.fps} fps, the plugin declares {limits.fps}")
    size = (clip.width, clip.height)
    if limits.sizes and None not in size and all((s.width, s.height) != size for s in limits.sizes):
        native = ", ".join(f"{s.width}x{s.height}" for s in limits.sizes)
        problems.append(f"size {clip.width}x{clip.height}, the plugin declares {native}")
    return problems


def set_clip(
    op: OpenProject,
    after: str,
    before: str,
    path: str | None,
    record: RunRecord | None = None,
    limits: MotionLimits | None = None,
) -> Project:
    """Fill gap `(after, before)` with the clip at `path` (FR-15), or remove its clip (`None`).

    The clip must be a file of a type in `CLIP_MEDIA_TYPES`, output by a motion run recorded on this gap,
    and the gap must be an active leaf: its cuts adjacent and no accepted key splitting it. `record` is the
    run record that owns the file (`runs/<id>/...`; for a cache hit, the originating run); its result data
    gives the frame count, frame rate and size. With `limits` (the plugin's `MotionLimits`, when it is
    registered), a clip whose reported values disagree with them is refused.
    """
    require_pair(op.project, after, before)
    gap = find_gap(op.project, after, before)
    if path is None:
        if gap is None or gap.clip is None:
            return op.project
        return _update_gap(op, after, before, lambda g: g.model_copy(update={"clip": None}))
    normalized = _validate_candidate(op, path)
    if PurePosixPath(normalized).suffix.lower() not in CLIP_MEDIA_TYPES:
        kinds = ", ".join(sorted(CLIP_MEDIA_TYPES))
        raise GapError(f"{normalized!r} is not a clip file ({kinds})")
    if gap is None or gap.children or gap not in Project._walk_gaps(op.project.active_gaps()):
        raise GapError(f"gap {after!r} -> {before!r} is not an active gap without accepted keys")
    run = next(
        (r for r in gap.runs if normalized in r.outputs and r.plugin.split(".", 1)[0] == Role.MOTION.value),
        None,
    )
    if run is None:
        raise GapError(f"{normalized!r} is not a clip of a motion run of gap {after!r} -> {before!r}")
    data: dict[str, object] = dict(record.data) if record is not None else {}
    first = record is not None and record.outputs[:1] == [normalized]
    try:
        clip = GapClip(
            path=normalized,
            plugin=run.plugin,
            run_id=record.id if record is not None else None,
            # The result data describes the first output, the clip.
            frames=_positive_int(data, DATA_FRAMES) if first else None,
            fps=_positive_int(data, DATA_FPS) if first else None,
            width=_positive_int(data, DATA_WIDTH) if first else None,
            height=_positive_int(data, DATA_HEIGHT) if first else None,
        )
    except ValidationError as e:
        raise GapError(str(e)) from e
    if limits is not None and (problems := _limit_problems(clip, limits)):
        raise GapError(f"the clip does not match what {run.plugin} declares it makes: {'; '.join(problems)}")
    if gap.clip is not None and gap.clip.path == normalized:
        clip = clip.model_copy(update={"upscaled": gap.clip.upscaled})  # the same clip keeps its copy
    return _update_gap(op, after, before, lambda g: g.model_copy(update={"clip": clip}))


def set_upscaled(
    op: OpenProject, after: str, before: str, path: str | None, record: RunRecord | None = None
) -> Project:
    """Use the clip at `path` as the enlarged copy of the gap's clip, or drop the copy (`None`).

    `path` must be an output of an `upscale` run recorded on this gap whose input was the gap's
    current clip; `record` is the run record that owns the file. Export plays the copy in place of the
    clip. A copy with another frame count than the clip is refused.
    """
    require_pair(op.project, after, before)
    gap = find_gap(op.project, after, before)
    if gap is None or gap.clip is None:
        if path is None:
            return op.project
        raise GapError(f"gap {after!r} -> {before!r} has no clip to upscale")
    clip = gap.clip
    if path is None:
        if clip.upscaled is None:
            return op.project
        return _update_gap(
            op,
            after,
            before,
            lambda g: g.model_copy(update={"clip": clip.model_copy(update={"upscaled": None})}),
        )
    normalized = _validate_candidate(op, path)
    if PurePosixPath(normalized).suffix.lower() not in CLIP_MEDIA_TYPES:
        kinds = ", ".join(sorted(CLIP_MEDIA_TYPES))
        raise GapError(f"{normalized!r} is not a clip file ({kinds})")
    run = next(
        (r for r in gap.runs if normalized in r.outputs and r.plugin.split(".", 1)[0] == Role.UPSCALE.value),
        None,
    )
    if run is None:
        raise GapError(f"{normalized!r} is not an output of an upscale run of gap {after!r} -> {before!r}")
    if record is None or record.input.get("clip") != clip.path:
        raise GapError(f"{normalized!r} was not made from the gap's clip {clip.path!r}")
    data: dict[str, object] = dict(record.data)
    first = record.outputs[:1] == [normalized]
    try:
        upscaled = ClipUpscale(
            path=normalized,
            plugin=run.plugin,
            run_id=record.id,
            frames=_positive_int(data, DATA_FRAMES) if first else None,
            fps=_positive_int(data, DATA_FPS) if first else None,
            width=_positive_int(data, DATA_WIDTH) if first else None,
            height=_positive_int(data, DATA_HEIGHT) if first else None,
        )
    except ValidationError as e:
        raise GapError(str(e)) from e
    if upscaled.frames is not None and clip.frames is not None and upscaled.frames != clip.frames:
        raise GapError(f"the upscaled clip has {upscaled.frames} frames, the clip has {clip.frames}")
    return _update_gap(
        op,
        after,
        before,
        lambda g: g.model_copy(update={"clip": clip.model_copy(update={"upscaled": upscaled})}),
    )


def _next_key_id(keys: list[Key]) -> str:
    """The next `kNNNN` id, above every existing one so a delete never makes an id repeat."""
    numbers = [int(m.group(1)) for k in keys if (m := re.fullmatch(r"k(\d+)", k.id))]
    return f"k{max(numbers, default=0) + 1:04d}"


def accept_key(
    op: OpenProject,
    after: str,
    before: str,
    path: str,
    *,
    time_frames: int | None = None,
    key_id: str | None = None,
    approved_chosen: list[str] | None = None,
) -> Project:
    """Split a gap at a chosen candidate, optionally choosing it in the same save."""
    if time_frames is not None and time_frames < 0:
        raise GapError("time_frames must be non-negative")
    parent = find_gap(op.project, after, before)
    new_root = parent is None
    if parent is None:
        if approved_chosen is None or (after, before) not in pairwise(cut.id for cut in op.project.cuts):
            raise GapError(f"unknown gap {after!r} -> {before!r}")
        parent = Gap(after=after, before=before)
    if parent.children:
        raise GapError(f"gap {after!r} -> {before!r} is already split; select a child gap")
    normalized = _validate_candidate(op, path)
    chosen = parent.chosen
    if approved_chosen is not None:
        expected = chosen if path in chosen else [*chosen, path]
        if approved_chosen != expected:
            raise GapError("the chosen candidates changed before subdivision")
        if approved_chosen != chosen:
            chosen = _validate_chosen(op, parent, approved_chosen)
    if normalized not in chosen:
        raise GapError(f"candidate is not chosen for gap {after!r} -> {before!r}")
    if normalized in _clip_outputs(parent):
        raise GapError(f"{normalized!r} is a clip; a key is a still image")
    if any(k.source == normalized for k in op.project.keys):
        raise GapError(f"candidate is already an accepted key: {normalized!r}")
    taken = [*op.project.keys, *op.history.keys()]
    new_id = key_id or _next_key_id(taken)
    if any(k.id == new_id for k in taken):
        raise GapError(f"duplicate key id: {new_id!r}")
    parent_span = timing.known_gap_span(op.project, parent)
    if time_frames is None:
        if parent_span is not None:
            if parent_span < 2:
                raise GapError(
                    f"gap {after!r} -> {before!r} (length {parent_span}) "
                    f"is too short to split with key {new_id!r}"
                )
            resolved_time = max(1, parent_span // 2)
        else:
            resolved_time = 0
    else:
        if parent_span is not None and not (0 < time_frames < parent_span):
            raise GapError(
                f"key {new_id!r} offset ({time_frames}) must be inside gap "
                f"{after!r} -> {before!r} (1..{parent_span - 1})"
            )
        resolved_time = time_frames
    parent_id = parent.id or f"{after}:{before}"
    endpoint_depths = [key.depth for key in op.project.keys if key.id in (after, before)]
    depth = max(endpoint_depths, default=-1) + 1
    parts = normalized.split("/")
    run_id = parts[1] if parts[0] == "runs" and len(parts) > 2 else None
    key = Key(
        id=new_id,
        kind="output",
        source=normalized,
        run_id=run_id,
        parent_gap_id=parent_id,
        depth=depth,
        time_frames=resolved_time,
    )
    left = Gap(id=f"{new_id}:left", after=after, before=new_id, parent_id=parent_id, intent=parent.intent)
    right = Gap(id=f"{new_id}:right", after=new_id, before=before, parent_id=parent_id, intent=parent.intent)
    # A clip fills the whole gap; once a key splits it, the clip no longer fits and is dropped.
    replacement = parent.model_copy(
        update={
            "id": parent_id,
            "left_key": after,
            "right_key": before,
            "children": [left, right],
            "chosen": chosen,
            "clip": None,
        }
    )

    def replace(gaps: list[Gap]) -> list[Gap]:
        out: list[Gap] = []
        for gap in gaps:
            if gap is parent:
                out.append(replacement)
            else:
                out.append(gap.model_copy(update={"children": replace(gap.children)}))
        return out

    previous = op.project
    new_gaps = [*previous.gaps, replacement] if new_root else replace(previous.gaps)
    try:
        new = Project.model_validate(
            {**previous.model_dump(), "gaps": new_gaps, "keys": [*previous.keys, key]}
        )
    except ValidationError as e:
        raise GapError(str(e)) from e
    op.replace(new)
    return new


def record_run(op: OpenProject, after: str, before: str, run: Run) -> Project:
    """Append `run` to gap `(after, before)`, ignoring an identical `(plugin, seed, outputs)` entry."""
    require_pair(op.project, after, before)
    try:
        validated = Run.model_validate(run.model_dump())
    except ValidationError as e:
        raise GapError(str(e)) from e
    existing = find_gap(op.project, after, before)
    if existing is not None and any(
        r.plugin == validated.plugin and r.seed == validated.seed and r.outputs == validated.outputs
        for r in existing.runs
    ):
        return op.project
    return _update_gap(
        op,
        after,
        before,
        lambda g: g.model_copy(update={"runs": [*g.runs, validated]}),
    )


def attach_run_record(op: OpenProject, after: str, before: str, record: RunRecord) -> Project:
    """Convert a succeeded `RunRecord` with outputs to a `Run` and attach it to gap `(after, before)`."""
    from ..jobs import JobState

    if record.state is not JobState.SUCCEEDED:
        raise GapError(f"cannot attach {record.state} run {record.id!r} to a gap")
    outputs = [path for path in record.outputs if op.resolve(path).is_file()]
    if not outputs:
        raise GapError(f"run {record.id!r} has no outputs on disk to attach")
    try:
        run = Run(
            plugin=f"{record.plugin_id}@{record.plugin_version}",
            settings=dict(record.settings),
            seed=record.seed,
            outputs=outputs,
            elapsed_sec=record.elapsed_sec,
        )
    except ValidationError as e:
        raise GapError(str(e)) from e
    return record_run(op, after, before, run)


def discard_candidate(op: OpenProject, after: str, before: str, path: str) -> Project:
    """Remove `path` from gap `(after, before)` chosen and run outputs without deleting files on disk.

    A run left without outputs stays in the gap on purpose: the Fill inspector's run history
    reuses its plugin, settings and seed (kept intentionally, not a leak).
    """
    require_pair(op.project, after, before)
    try:
        check_relative(path)
    except ValueError as e:
        raise GapError(str(e)) from e
    target = PurePosixPath(path).as_posix()
    existing = find_gap(op.project, after, before)
    if existing is None:
        return op.project

    def without_path(gap: Gap) -> Gap:
        chosen = [p for p in gap.chosen if PurePosixPath(p).as_posix() != target]
        runs = [
            r.model_copy(update={"outputs": [o for o in r.outputs if PurePosixPath(o).as_posix() != target]})
            for r in gap.runs
        ]
        clip = gap.clip if gap.clip is None or PurePosixPath(gap.clip.path).as_posix() != target else None
        return gap.model_copy(update={"chosen": chosen, "runs": runs, "clip": clip})

    return _update_gap(op, after, before, without_path)


def _folder_part(ref: str) -> str:
    """A cut or key id made safe for a folder name; the mask file name is content-addressed anyway."""
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", ref)
    return safe[:64] or "_"


def save_mask(op: OpenProject, after: str, before: str, data: bytes) -> str:
    """Store an image as the single-channel mask of gap `(after, before)` and return its project path.

    White is the area to regenerate (FR-10). Any image Pillow reads is accepted and converted to one
    channel (`L`); an alpha channel is ignored. The file is named by the SHA-256 of the stored PNG, so
    the same mask is stored once and a job with it hits the run cache. The project file does not
    change: the mask is an input of the run that uses it, recorded in that run's record.
    """
    require_pair(op.project, after, before)
    if len(data) > MASK_MAX_BYTES:
        raise GapError(f"mask is larger than {MASK_MAX_BYTES} bytes")
    try:
        with Image.open(io.BytesIO(data)) as im:
            if im.width * im.height > MASK_MAX_PIXELS:
                raise GapError(f"mask is larger than {MASK_MAX_PIXELS} pixels")
            if im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info):
                mask = im.convert("RGBA").convert("RGB").convert("L")  # drop alpha, then take the luminance
            else:
                mask = im.convert("L")
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as e:
        raise GapError(f"mask is not a readable image: {e}") from None
    buffer = io.BytesIO()
    mask.save(buffer, format="PNG", optimize=True)
    encoded = buffer.getvalue()
    digest = hashlib.sha256(encoded).hexdigest()[:32]
    rel = f"gaps/{_folder_part(after)}~{_folder_part(before)}/masks/{digest}.png"
    path = op.resolve(rel)
    if not path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_bytes(encoded)
        replace_file(tmp, path)
    return rel


def _sync_gap_timeline(
    project: Project,
    root: Gap,
    keys_map: dict[str, Key],
) -> list[TimelineItem] | None:
    """Update ``root``'s slice of ``project.timeline`` after a key move, preserving gap length."""
    bounds = timing.root_gap_slice(project, root.after, root.before)
    if bounds is None or bounds[0] == bounds[1]:
        return None
    start_idx, end_idx = bounds
    span = sum(item.duration_frames for item in project.timeline[start_idx:end_idx])
    if not timing.gap_has_timed_keys(root, keys_map) or not timing.gap_all_keys_timed(root, keys_map):
        return None
    existing_slice = project.timeline[start_idx:end_idx]
    seen: dict[str, int] = {}
    existing_by_occ: dict[tuple[str, int], TimelineItem] = {}
    for item in existing_slice:
        occ = seen.get(item.ref, 0)
        seen[item.ref] = occ + 1
        existing_by_occ[(item.ref, occ)] = item

    new_seen: dict[str, int] = {}
    new_slice: list[TimelineItem] = []
    for spec in timing.layout_timed_gap(root, root.after, span, keys_map):
        occ = new_seen.get(spec.ref, 0)
        new_seen[spec.ref] = occ + 1
        prev = existing_by_occ.get((spec.ref, occ))
        if prev is not None:
            edited = [f for f in prev.edited if f != "durationFrames"]
            new_slice.append(
                prev.model_copy(update={"duration_frames": spec.duration_frames, "edited": edited})
            )
        else:
            new_slice.append(
                TimelineItem(
                    ref=spec.ref,
                    duration_frames=spec.duration_frames,
                    motion="static",
                    transition="cut",
                )
            )
    updated = [*project.timeline[:start_idx], *new_slice, *project.timeline[end_idx:]]
    return retime_items(updated)


def set_key_time(op: OpenProject, key_id: str, time_frames: int) -> Project:
    """Move an accepted key in time: its offset, in frames, inside its parent gap (docs/plan.md §7).

    Other keys in the same gap tree whose offsets are still unset (``0``, made before the first
    build) are allowed as long as the move leaves room for them; the timeline slice is synced only
    once every key in the root gap has an offset.

    Args:
        op: Open project.
        key_id: Identifier of the key to move.
        time_frames: New positive offset in frames from the start of the key's parent gap.

    Returns:
        The updated project.

    Raises:
        GapError: If the key is unknown, ``time_frames <= 0``, or the move violates key order or
            leaves too few frames for keys or timeline items.
    """
    previous = op.project
    if not any(k.id == key_id for k in previous.keys):
        raise GapError(f"unknown key {key_id!r}")
    if time_frames <= 0:
        raise GapError(f"key {key_id!r} offset ({time_frames}) must be greater than 0")
    keys = [k.model_copy(update={"time_frames": time_frames}) if k.id == key_id else k for k in previous.keys]
    keys_map = {k.id: k for k in keys}
    located = timing.find_key_parent(previous, key_id)
    new_timeline: list[TimelineItem] | None = None
    if located is not None:
        root, _parent = located
        span = timing.root_gap_span(previous, root.after, root.before)
        err = timing.validate_gap_keys(
            root, span, keys_map, check_leaf_items=(span is not None), allow_unset=True
        )
        if err is not None:
            raise GapError(err)
        if span is not None:
            new_timeline = _sync_gap_timeline(previous, root, keys_map)
    update: dict[str, object] = {"keys": [k.model_dump() for k in keys]}
    if new_timeline is not None:
        update["timeline"] = [item.model_dump() for item in new_timeline]
    try:
        new = Project.model_validate({**previous.model_dump(), **update})
    except ValidationError as e:
        raise GapError(str(e)) from e
    op.project = new
    try:
        op.save()
    except BaseException:
        op.project = previous
        raise
    log.debug("key %s moved to frame %d (timeline synced: %s)", key_id, time_frames, new_timeline is not None)
    return new


__all__ = [
    "CANDIDATE_FOLDERS",
    "MASK_MAX_BYTES",
    "GapError",
    "attach_run_record",
    "clear_computed_classes",
    "discard_candidate",
    "find_gap",
    "record_run",
    "require_pair",
    "save_mask",
    "set_chosen",
    "set_clip",
    "set_gap_class",
    "set_key_time",
    "set_pair_note",
    "set_prompt",
    "set_transition",
]
