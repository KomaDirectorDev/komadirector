"""What the user points at in an assistant message: cuts, gaps, timeline items and files.

The UI sends references, never text the agent should trust: the core checks each one against the open
project (or, for a file, that the path exists) and writes the line the agent reads itself, with the ids
the app's tools take. The user's transcript entry shows only the short labels.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from ..project.model import Project

MAX_MENTIONS = 20
"""References one message may carry."""


class AssistantMention(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    kind: Literal["cut", "gap", "timeline", "file"]
    id: str | None = Field(None, description="cut: the cut id")
    after: str | None = Field(None, description="gap: the id of the cut before the gap")
    before: str | None = Field(None, description="gap: the id of the cut after the gap")
    index: int | None = Field(None, ge=0, description="timeline: the item's index on the main track")
    path: str | None = Field(None, description="file: an absolute path (an image, a folder or a zip)")


class MentionError(ValueError):
    """A reference that does not fit the open project (or a file that is not there)."""


def resolve(mentions: list[AssistantMention], project: Project | None) -> list[tuple[str, str]]:
    """(label for the transcript, line for the agent) per reference, in order, without duplicates."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for m in mentions:
        label, line = _resolve(m, project)
        if line not in seen:
            seen.add(line)
            out.append((label, line))
    return out


def _cut_name(project: Project, cut_id: str) -> str:
    cut = next((c for c in project.cuts if c.id == cut_id), None)
    if cut is None:
        raise MentionError(f"no cut {cut_id!r} in the project")
    return cut.name or cut.id


def _resolve(m: AssistantMention, project: Project | None) -> tuple[str, str]:
    if m.kind == "file":
        if not m.path:
            raise MentionError("a file reference needs a path")
        path = Path(m.path)
        if not path.is_absolute() or not path.exists():
            raise MentionError(f"file not found: {m.path}")
        what = "folder" if path.is_dir() else "file"
        return path.name or str(path), f'{what} "{path}" (a path on this computer the user attached)'
    if project is None:
        raise MentionError("no project is open")
    if m.kind == "cut":
        if not m.id:
            raise MentionError("a cut reference needs an id")
        name = _cut_name(project, m.id)
        return name, f'cut "{name}" (cut id: {m.id})'
    if m.kind == "gap":
        if not m.after or not m.before:
            raise MentionError("a gap reference needs after and before")
        a, b = _cut_name(project, m.after), _cut_name(project, m.before)
        ids = [c.id for c in project.cuts]
        if ids.index(m.before) != ids.index(m.after) + 1:
            raise MentionError(f"cuts {m.after!r} and {m.before!r} are not neighbours")
        return f"{a} → {b}", f'gap between cut "{a}" and cut "{b}" (after: {m.after}, before: {m.before})'
    if m.index is None:
        raise MentionError("a timeline reference needs an index")
    if m.index >= len(project.timeline):
        raise MentionError(f"no timeline item {m.index}")
    ref = project.timeline[m.index].ref
    shown = next((c.name or c.id for c in project.cuts if c.id == ref), ref)
    return (
        f"#{m.index + 1} {shown}",
        f'timeline item {m.index} (index: {m.index}, shows "{shown}", ref: {ref})',
    )


def context_text(lines: list[str]) -> str:
    """The text block sent to the agent after the user's message."""
    return "The user's message refers to:\n" + "\n".join(f"- {line}" for line in lines)
