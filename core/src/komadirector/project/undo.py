"""Undo and Redo of removing cuts and of changing their order (#121).

Both act on the newest step of `OpenProject.history` and are all or nothing: what the step needs is checked
first, then the whole new project is validated and saved once. An undo puts back only what the step took
away, so later edits elsewhere stay. When a later change is in the way, or newer work would be lost, it is
refused with the reason and nothing is written; once that change is taken back, the step works again.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping, Sequence

from .cuts import CutError, Filling, _commit, remove_cuts
from .model import Page, PageSplit, Project
from .pages import cut_work
from .store import OpenProject

logger = logging.getLogger(__name__)


class UndoConflictError(CutError):
    """An Undo or Redo that does not fit the project any more, or that names another step (HTTP 409)."""


def undo_blocked(op: OpenProject) -> str | None:
    """Why the newest step cannot be undone now, for the user; None when it can, or when there is none."""
    if not op.history.undo:
        return None
    step = op.history.undo[-1]
    project = op.project
    if reason := _order_changed(project, step.after):
        return f"Cannot undo: {reason}"
    parts = step.removed
    if parts is None:
        return None
    if parts.timeline and tuple(item.ref for item in project.timeline) != parts.timeline_left:
        return "Cannot undo: the timeline was rebuilt or has other items since"
    pages = {page.id: page for page in project.pages}
    for link in parts.splits:
        splits = pages[link.page_id].splits if link.page_id in pages else []
        if link.index >= len(splits) or splits[link.index] != _unlinked(link.split):
            return "Cannot undo: the splits of a page the cuts came from changed since"
    return None


def redo_blocked(op: OpenProject, work: Mapping[str, str] | None = None) -> str | None:
    """Why the newest undone step cannot be made again now, for the user; None when it can, or there is none.

    `work` is `cut_work` of the project, when the caller has it.
    """
    if not op.history.redo:
        return None
    step = op.history.redo[-1]
    if reason := _order_changed(op.project, step.before):
        return f"Cannot redo: {reason}"
    if step.removed is None:
        return None
    now = cut_work(op.project) if work is None else work
    cuts = {cut.id: cut for cut in op.project.cuts}
    if any(cuts[cut.id] != cut or now.get(cut.id) != step.work.get(cut.id) for cut in step.removed.cuts):
        return (
            "Cannot redo: a cut it would remove, or a gap beside it, was changed since, "
            "by an edit or by a rebuild of the timeline"
        )
    return None


def undo(op: OpenProject, step_id: str) -> None:
    """Take back the newest step, which must be `step_id`.

    Raises:
        UndoConflictError: Another step is the newest one, or a later change is in the way. Nothing changed.
    """
    step = op.history.undo[-1] if op.history.undo else None
    if step is None or step.id != step_id:
        raise _another_step("undo")
    if reason := undo_blocked(op):
        logger.info("undo of a %s step refused: the project changed since", step.kind)
        raise UndoConflictError(reason)
    project = op.project
    history = op.history
    cuts = {cut.id: cut for cut in project.cuts}
    parts = step.removed
    if parts is None:
        _commit(
            op,
            cuts=[cuts[i] for i in step.before],
            gaps=list(project.gaps),
            timeline=list(project.timeline),
        )
        op.history = history.undone({})
    else:
        cuts |= {cut.id: cut for cut in parts.cuts}
        _commit(
            op,
            cuts=[cuts[i] for i in step.before],
            gaps=_put_back(project.gaps, parts.gaps),
            timeline=_put_back(project.timeline, parts.timeline),
            keys=_put_back(project.keys, parts.keys),
            pages=[
                _with_splits(
                    page, {link.index: link.split for link in parts.splits if link.page_id == page.id}
                )
                for page in project.pages
            ],
        )
        op.prompt_writes = {**op.prompt_writes, **parts.prompt_writes}
        work = cut_work(op.project)
        op.history = history.undone({cut.id: work[cut.id] for cut in parts.cuts if cut.id in work})
    logger.info(
        "%s step undone: cuts=%d more=%d", step.kind, len(parts.cuts) if parts else 0, len(op.history.undo)
    )


def redo(op: OpenProject, step_id: str, filling: Filling | None = None) -> None:
    """Make the newest undone step again, which must be `step_id`. `filling` as in `cuts.delete`.

    Raises:
        UndoConflictError: Another step is the newest one, or newer work would be lost. Nothing changed.
        CutJobError: An unfinished job makes something for a gap that would go. Nothing changed.
    """
    step = op.history.redo[-1] if op.history.redo else None
    if step is None or step.id != step_id:
        raise _another_step("redo")
    if reason := redo_blocked(op):
        logger.info("redo of a %s step refused: the project changed since", step.kind)
        raise UndoConflictError(reason)
    history = op.history
    if step.removed is None:
        cuts = {cut.id: cut for cut in op.project.cuts}
        _commit(
            op,
            cuts=[cuts[i] for i in step.after],
            gaps=list(op.project.gaps),
            timeline=list(op.project.timeline),
        )
        op.history = history.redone(step.renewed())
    else:
        op.history = history.redone(remove_cuts(op, [cut.id for cut in step.removed.cuts], filling))
    logger.info("%s step done again: more=%d", step.kind, len(op.history.redo))


def _another_step(what: str) -> UndoConflictError:
    logger.info("%s refused: the request names a step that is not the newest one", what)
    return UndoConflictError(f"Cannot {what}: that is not the last change any more")


def _order_changed(project: Project, expected: Sequence[str]) -> str | None:
    now = [cut.id for cut in project.cuts]
    if now == list(expected):
        return None
    if set(now) != set(expected):
        return "cuts were added or removed since"
    return "the order of the cuts changed since"


def _put_back[T](now: Iterable[T], removed: Iterable[tuple[int, T]]) -> list[T]:
    """`now` with each removed part at the index it had; later additions follow."""
    items = list(now)
    for index, part in removed:
        items.insert(index, part)
    return items


def _unlinked(split: PageSplit) -> PageSplit:
    return split.model_copy(update={"cut_id": None})


def _with_splits(page: Page, links: Mapping[int, PageSplit]) -> Page:
    if not links:
        return page
    return page.model_copy(update={"splits": [links.get(i, split) for i, split in enumerate(page.splits)]})


__all__ = ["UndoConflictError", "redo", "redo_blocked", "undo", "undo_blocked"]
