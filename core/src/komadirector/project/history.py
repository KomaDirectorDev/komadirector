"""The steps that Undo and Redo of the cuts go through (#121): removals and changes of the order.

A step holds the order of the cuts before and after it and, for a removal, the parts that went away with
their places, never the whole project: what changes elsewhere meanwhile stays as it is. `project/undo.py`
applies the steps. They are kept in memory with the open project (`OpenProject.history`) and never saved.
"""

from __future__ import annotations

import dataclasses
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from .model import Cut, Gap, Key, PageSplit, Project, TimelineItem

if TYPE_CHECKING:
    from .store import PromptWrites

MAX_STEPS = 50
"""Steps kept for Undo; the oldest one goes when another is added."""

StepKind = Literal["remove", "order"]
"""What a step did: removed cuts, or changed the order of the cuts."""


@dataclass(frozen=True)
class SplitLink:
    """A page split whose cut was removed, by its place."""

    page_id: str
    index: int
    split: PageSplit
    """The split as it was, with its cut id."""


@dataclass(frozen=True)
class RemovedParts:
    """All that left the project with removed cuts, each part with the index it had in its list."""

    cuts: tuple[Cut, ...]
    gaps: tuple[tuple[int, Gap], ...]
    keys: tuple[tuple[int, Key], ...]
    timeline: tuple[tuple[int, TimelineItem], ...]
    timeline_left: tuple[str, ...]
    """The refs of the timeline items that stayed, in their order."""
    splits: tuple[SplitLink, ...]
    prompt_writes: PromptWrites


@dataclass(frozen=True)
class CutStep:
    """One change that Undo takes back, or that Redo makes again."""

    kind: StepKind
    before: tuple[str, ...]
    """The ids of the cuts in their order before the change."""
    after: tuple[str, ...]
    """And after it."""
    removed: RemovedParts | None = None
    work: Mapping[str, str] = field(default_factory=dict)
    """A step for Redo: `pages.cut_work` of the cuts it removes, as the undo left them."""
    id: str = field(default_factory=lambda: secrets.token_hex(8))
    """Names the step in a request. A step that was undone or done again has a new one."""

    def renewed(self, work: Mapping[str, str] | None = None) -> CutStep:
        """The same step under a new id, for the other side of the history."""
        return dataclasses.replace(self, id=secrets.token_hex(8), work=work or {})

    def files(self) -> set[str]:
        """The project-relative files that undoing this step brings back into use."""
        if self.removed is None:
            return set()
        found = {path for cut in self.removed.cuts for path in (cut.src, cut.derived) if path is not None}
        for gap in (inner for _, root in self.removed.gaps for inner in Project.gaps_within(root)):
            found.update(gap.chosen)
            found.update(path for run in gap.runs for path in run.outputs)
            if gap.clip is not None:
                found.add(gap.clip.path)
                if gap.clip.upscaled is not None:
                    found.add(gap.clip.upscaled.path)
        found.update(key.source for _, key in self.removed.keys if key.kind == "output")
        return found | {item.ref for _, item in self.removed.timeline}


@dataclass(frozen=True)
class CutHistory:
    """The steps of one opening, newest last. Replaced, never changed in place: snapshots share it."""

    undo: tuple[CutStep, ...] = ()
    redo: tuple[CutStep, ...] = ()

    def done(self, step: CutStep) -> CutHistory:
        """After a new change: it can be undone, and nothing can be done again."""
        return CutHistory((*self.undo, step)[-MAX_STEPS:])

    def undone(self, work: Mapping[str, str]) -> CutHistory:
        """After an undo of the newest step."""
        return CutHistory(self.undo[:-1], (*self.redo, self.undo[-1].renewed(work)))

    def redone(self, step: CutStep) -> CutHistory:
        """After the newest undone step was made again as `step`."""
        return CutHistory((*self.undo, step)[-MAX_STEPS:], self.redo[:-1])

    def keys_placed(self, before: Mapping[str, str], after: Mapping[str, str]) -> CutHistory:
        """After a build moved keys: where a step for Redo knew the work on a cut, it knows it still.

        `before` and `after` are `pages.cut_work` without and with the new offsets, and nothing else
        changed. A cut whose work had changed already keeps its old marker, so its Redo stays refused.
        """
        redo = tuple(
            dataclasses.replace(
                step,
                work={
                    cut_id: after.get(cut_id, mark) if before.get(cut_id) == mark else mark
                    for cut_id, mark in step.work.items()
                },
            )
            for step in self.redo
        )
        return dataclasses.replace(self, redo=redo)

    def files(self) -> set[str]:
        """The project-relative files that an Undo would bring back into use: cleanup keeps them."""
        return {path for step in self.undo for path in step.files()}

    def keys(self) -> list[Key]:
        """The keys an Undo would bring back: a new key must not take the id of one."""
        return [key for step in self.undo if step.removed is not None for _, key in step.removed.keys]


__all__ = ["MAX_STEPS", "CutHistory", "CutStep", "RemovedParts", "SplitLink", "StepKind"]
