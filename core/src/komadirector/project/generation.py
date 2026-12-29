"""What a generation sends for a gap: the input Generate in Fill builds, from what is saved.

The assistant's `generate_candidates` builds its job with these functions, and the approval check compares
that job with them (`assistant/approval_rules.py`), so the agent can send nothing else. The page has the same
rule in `generationInput` (`app/ui/src/workspaces/fill/model.ts`), because it also covers edits not saved yet.
Both are tested with one table, `core/tests/fixtures/generation-input.json`: change the rule there first.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from . import timing
from .gaps import end_image, find_gap
from .model import Gap, Project

_BLANKS = "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
_BLANKS += "\u2028\u2029\u202f\u205f\u3000\ufeff"
"""What the page's `trim()` takes off; `str.strip()` alone takes other characters."""


@dataclass(frozen=True)
class _Place:
    """Where a gap is, in frames."""

    start: int | None
    """From the start of the timeline; None when it is not on it, or a key above has no time yet."""
    end: int | None
    span: int | None
    """The gap's length; None when it is not known or nothing."""
    keys: dict[str, int]
    """The keys inside the gap, by id: frames from the gap's start."""


def _place(project: Project, gap: Gap) -> _Place:
    located = timing.find_root_and_path(project, gap)
    root, path = located if located is not None else (gap, [])
    items = timing.cut_item_indices(project)
    left, right = items.get(root.after), items.get(root.before)
    start = end = None
    if left is not None:
        start = project.timeline[left].time_frames + project.timeline[left].duration_frames
    if right is not None:
        end = project.timeline[right].time_frames
    times = {key.id: key.time_frames for key in project.keys}
    span = end - start if start is not None and end is not None else None
    for parent, side in path:
        offset = times.get(parent.children[0].before, 0)
        if offset <= 0:
            start = end = span = None
            break
        if side == "left":
            end = start + offset if start is not None else end
            span = offset
        else:
            start = start + offset if start is not None else None
            span = span - offset if span is not None else None

    offsets: dict[str, int] = {}
    starts = {gap.after: 0}
    pending = [gap]
    while pending:
        inside = pending.pop()
        for key in project.keys:
            if key.parent_gap_id is not None and key.parent_gap_id == inside.id:
                starts[key.id] = offsets[key.id] = starts.get(inside.after, 0) + key.time_frames
        pending.extend(inside.children)
    return _Place(start, end, span if span is not None and span > 0 else None, offsets)


def _saved_gap(project: Project, after: str, before: str) -> Gap:
    """The gap as it is saved; one without a record yet is an empty one."""
    return find_gap(project, after, before) or Gap(after=after, before=before)


def _linked_key(gap: Gap, step: int, place: _Place) -> int | None:
    """Where the key linked to an intent step is, in frames from the gap's start; None without one."""
    key = gap.intent_key_ids[step] if step < len(gap.intent_key_ids) else None
    return place.keys.get(key) if key is not None else None


def saved_intent(project: Project, after: str, before: str) -> dict[str, Any] | None:
    """The gap's saved intent as a job gets it; None when nothing is written in it.

    Without blanks around the texts, and with a step that is linked to a key where that key is now.
    """
    gap = _saved_gap(project, after, before)
    if gap.intent is None:
        return None
    place = _place(project, gap)
    steps = []
    for index, step in enumerate(gap.intent.steps):
        if not (text := step.text.strip(_BLANKS)):
            continue
        frames = _linked_key(gap, index, place)
        linked = frames is not None and place.span is not None and frames <= place.span
        steps.append({"at": frames / place.span if linked else step.at, "text": text})  # type: ignore[operator]

    def lines(values: tuple[str, ...]) -> list[str]:
        return [line for one in "\n".join(values).split("\n") if (line := one.strip(_BLANKS))]

    intent = {
        "description": gap.intent.description.strip(_BLANKS),
        "steps": steps,
        "camera": gap.intent.camera.strip(_BLANKS),
        "keep": lines(gap.intent.keep),
        "avoid": lines(gap.intent.avoid),
    }
    return intent if any(intent.values()) else None


def _percent(at: float) -> int:
    """`at` in whole percent, half a percent up as `Math.round` on the page: `round()` takes the even number,
    and adding 0.5 first turns the number just below a half into a whole one."""
    percent = at * 100
    whole = math.floor(percent)
    return whole + (percent - whole >= 0.5)


def _intent_text(intent: dict[str, Any]) -> str:
    """The intent as lines of a prompt, for a plugin that does not use the intent itself."""
    lines = [
        intent["description"],
        *(f"At {_percent(step['at'])}%: {step['text']}" for step in intent["steps"]),
        f"Camera: {intent['camera']}" if intent["camera"] else "",
        f"Keep: {', '.join(intent['keep'])}" if intent["keep"] else "",
        f"Avoid: {', '.join(intent['avoid'])}" if intent["avoid"] else "",
    ]
    return "\n".join(line for line in lines if line)


def _key_timing(project: Project, gap: Gap) -> dict[str, float | None] | None:
    """The time of the picture to make, in seconds: at the first step of the intent, else in the middle.

    None when the gap is not on the timeline or has no length there, unless that step is linked to a key.
    """
    place = _place(project, gap)
    if place.start is None:
        return None
    steps = gap.intent.steps if gap.intent is not None else ()
    first = next((i for i, step in enumerate(steps) if step.text.strip(_BLANKS)), None)
    offset: float | None = _linked_key(gap, first, place) if first is not None else None
    if offset is None:
        if place.end is None or place.end <= place.start:
            return None
        offset = (place.end - place.start) * (steps[first].at if first is not None else 0.5)
    fps = project.settings.fps
    return {
        "time_sec": (place.start + offset) / fps,
        "prev_time_sec": place.start / fps,
        "next_time_sec": place.end / fps if place.end is not None else None,
    }


def generation_input(
    project: Project, after: str, before: str, *, uses_intent: bool, count: int
) -> dict[str, Any]:
    """The input of a generate job for a gap, from what is saved with it.

    `uses_intent`: the plugin has the capability `intent`. One that has not gets the intent's text at the
    end of the prompt. The negative prompt goes along as it is saved, also when it is empty.
    """
    gap = _saved_gap(project, after, before)
    cuts = {cut.id: (cut.src, cut.derived) for cut in project.cuts}
    keys = {key.id: key.source for key in project.keys}
    intent = saved_intent(project, after, before)
    prompt = gap.prompt.text
    if intent is not None and not uses_intent:
        prompt = "\n".join(text for text in (prompt, _intent_text(intent)) if text)
    when = _key_timing(project, gap)
    return {
        "cut_a": end_image(after, cuts.get, keys.get),
        "cut_b": end_image(before, cuts.get, keys.get),
        "intent": intent,
        **({"timing": when} if when is not None else {}),
        "prompt": prompt,
        "negative_prompt": gap.prompt.negative,
        "count": count,
    }
