"""What each change tool of the assistant must say, may do, and replaces: one table, `RULES`.

The agent holds the assistant token, so it can ask for an approval itself, with any arguments. For each
tool the table therefore names, in one place:

- **forms**: exactly the arguments an approval is asked with. Unknown, missing or wrongly typed ones are
  refused before a card, an Always allow or a mode is looked at (`checked_args`).
- **steps**: the requests the approved call may make (`grants.py`).
- **words**: what the call changes, in the core's words and with the names the core knows. The card shows
  them apart from the agent's arguments. A target that is not in the project has no words, so no card.
- **covers**: what of the project the call replaces (`Replaces`), or that it only adds (`AddsOnly`). What is
  replaced is read when the grant is issued and compared before the write: if the user changed it in
  between, the write is refused and the approval ends.

Every field is required and a tool that is not in the table gets no approval, so a new tool that forgets
one of them is refused, not let through.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from itertools import pairwise
from pathlib import PurePath
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError

from ..plugins.workflow import WorkflowPackRead
from ..project import gaps, timing
from ..project.cuts import CUT_SOFT_LIMIT, untouched_blank_cut
from ..project.generation import generation_input, saved_intent
from ..project.model import Gap, Key, Project
from ..workflows import StagedProposal
from .grants import RECORD, TOOL_STEPS, Args, Step

MAX_NAME_CHARS = 1000
"""Longest id or project path in an approval: they are names, not places for a text."""

SHOWN_NAME_CHARS = 60
"""A cut's name is cut to this length in the card's words."""


@dataclass(frozen=True)
class World:
    """What the core knows as an approval is described, issued or used (never what the agent says)."""

    project: Project | None = None
    pack: Callable[[str], WorkflowPackRead | None] = lambda plugin_id: None
    """A plugin's workflow pack as it is now (it may ask a remote plugin), None when it has none."""
    proposal: Callable[[str], StagedProposal | None] = lambda proposal_id: None
    """A validated workflow edit that waits for its approval."""
    uses_intent: Callable[[str], bool] = lambda plugin_id: False
    """Whether a plugin uses the intent itself (capability `intent`); an unknown plugin does not."""


@dataclass(frozen=True)
class Replaces:
    """The tool overwrites something: `read` gives exactly that, so an unrelated edit refuses nothing."""

    read: Callable[[Args, World], Any]
    where: Literal["project", "workflow"]
    """"workflow": the plugin's store compares it itself as it writes (`expected`, `WorkflowBase`)."""


@dataclass(frozen=True)
class AddsOnly:
    """The tool replaces nothing the user has, so nothing is compared."""

    why: str


class _Form(BaseModel):
    """The exact arguments of a tool: every field must be there unless it says otherwise."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


def _is_name(value: str) -> str:
    if not (0 < len(value) <= MAX_NAME_CHARS and value.isprintable()):
        raise ValueError("not a name")
    return value


Name = Annotated[str, AfterValidator(_is_name)]
"""An id, a hash or a project path: short, on one line."""
FilePath = Annotated[str, Field(min_length=1)]
"""A path on this computer or in a zip: any name a file can have."""


# ------------------------------------------------------------------ the arguments


class _ImportFiles(_Form):
    files: Annotated[list[FilePath], Field(min_length=1)]
    index: int | None


class _ImportFolder(_Form):
    folder: FilePath
    images: Annotated[list[FilePath], Field(min_length=1)]
    index: int | None


class _ImportZip(_Form):
    zip: FilePath
    images: Annotated[list[FilePath], Field(min_length=1)]
    sha256: Name
    index: int | None


class _Order(_Form):
    order: list[Name]


class _Move(_Form):
    ids: Annotated[list[Name], Field(min_length=1)]
    index: int


class _Gap(_Form):
    after: Name
    before: Name


class _Prompt(_Gap):
    text: str


class _IntentStep(_Form):
    at: Annotated[float, Field(ge=0, le=1)]
    text: Annotated[str, Field(min_length=1)]


class _StoredIntent(_Form):
    """The gap's intent as a job gets it."""

    description: str = ""
    steps: list[_IntentStep] = []
    camera: str = ""
    keep: list[str] = []
    avoid: list[str] = []


class _NewIntent(_Form):
    """The intent set_intent writes: whole, so nothing is replaced unseen."""

    description: str
    steps: list[_IntentStep]
    camera: str
    keep: list[str]
    avoid: list[str]


class _Timing(_Form):
    """The time of the picture to make, in seconds."""

    time_sec: Annotated[float, Field(ge=0)]
    prev_time_sec: float | None = None
    next_time_sec: float | None = None


class _PromptInput(_Form):
    cut_a: Name
    cut_b: Name
    intent: _StoredIntent | None = None


class _GenerateInput(_PromptInput):
    prompt: str
    negative_prompt: str
    timing: _Timing | None = None
    count: Annotated[int, Field(ge=1, le=64)]


class _Draft(_Gap):
    plugin: Name
    input: _PromptInput


class _Generate(_Gap):
    plugin: Name
    seed: int | None
    settings: dict[str, Any]
    input: _GenerateInput


class _Choose(_Gap):
    paths: list[Name]


class _Accept(_Gap):
    path: Name
    time_frames: int | None


class _Subdivide(_Accept):
    chosen: list[Name]


class _KeyTime(_Form):
    key_id: Name
    time_frames: int


class _SetIntent(_Gap):
    intent: _NewIntent
    key_ids: list[Name | None]


class _Apply(_Form):
    plugin_id: Name
    proposal_id: Name
    workflow_hash: Name
    mapping_hash: Name
    note: str


class _Create(_Form):
    pack_id: Name
    role: Name
    proposal_id: Name
    workflow_hash: Name
    mapping_hash: Name
    base_plugin_id: Name | None
    provider_plugin_id: Name | None
    note: str


class _Revert(_Form):
    plugin_id: Name
    revision_id: Name | None


# ------------------------------------------------------------------ the words


def _project(world: World) -> Project:
    if world.project is None:
        raise ValueError("no project is open")
    return world.project


def _shown(name: str) -> str:
    """A name inside the core's words: one short line in quotes it cannot close."""
    line = "".join(c if c.isprintable() and c not in "“”" else " " for c in name)
    return f"“{line if len(line) <= SHOWN_NAME_CHARS else line[: SHOWN_NAME_CHARS - 1] + '…'}”"


def _end(project: Project, ref: str) -> str:
    """One end of a gap, a cut or a key, as the user knows it."""
    for number, cut in enumerate(project.cuts, 1):
        if cut.id == ref:
            return f"cut {number} {_shown(cut.name)}" if cut.name else f"cut {number}"
    if any(key.id == ref for key in project.keys):
        return f"key {_shown(ref)}"
    raise ValueError("a cut or key is not in the project")


def _between(args: Args, world: World) -> str:
    project = _project(world)
    after, before = args["after"], args["before"]
    ends = f"between {_end(project, after)} and {_end(project, before)}"
    neighbours = (after, before) in pairwise(cut.id for cut in project.cuts)
    if not neighbours and gaps.find_gap(project, after, before) is None:
        raise ValueError("there is no such gap in the project")
    return ends


def _place(project: Project, index: int | None) -> str:
    """Where cuts land: a position in the list as it is now."""
    count = len(project.cuts)
    if index is not None and not 0 <= index <= count:
        raise ValueError("index is not a place in the list of cuts")
    if index is None or index == count:
        return "at the end"
    return f"before {_end(project, project.cuts[index].id)}"


def _import_words(args: Args, world: World) -> str:
    project = _project(world)
    adding = len(args["files"] if "files" in args else args["images"])
    if "folder" in args and any(PurePath(name).name != name for name in args["images"]):
        raise ValueError("images must be names of files directly in the folder")
    words = f"the list of cuts: adds {adding} {_place(project, args['index'])}"
    # The untouched blank cut of a new project is replaced by the import, so it does not count.
    # Not `hasContent`: an imported page counts as work but leaves the blank cut to be replaced.
    count = (0 if untouched_blank_cut(project) is not None else len(project.cuts)) + adding
    if count > CUT_SOFT_LIMIT:
        words += (
            f". This import takes the project to {count} cuts, above the soft limit of {CUT_SOFT_LIMIT}. "
            "It still works; a project this large may be slow, so consider splitting the work into several "
            "projects."
        )
    return words


def _reorder_words(args: Args, world: World) -> str:
    cuts = [cut.id for cut in _project(world).cuts]
    if sorted(args["order"]) != sorted(cuts):
        raise ValueError("order must have every cut of the project exactly once")
    return f"the order of all {len(cuts)} cuts"


def _move_words(args: Args, world: World) -> str:
    project = _project(world)
    known = {cut.id for cut in project.cuts}
    if not known.issuperset(args["ids"]):
        raise ValueError("a cut is not in the project")
    first = [_end(project, ref) for ref in args["ids"][:5]]
    more = len(args["ids"]) - len(first)
    moved = ", ".join(first) + (f" and {more} more" if more else "")
    return f"the order of the cuts: moves {moved} to a place {_place(project, args['index'])}"


def _prompt_words(args: Args, world: World) -> str:
    return f"the prompt {_between(args, world)}"


def _check_images(args: Args, world: World) -> None:
    """The job gets the images of the gap's two ends: the card names cuts, so another image goes unseen."""
    project = _project(world)
    images = {cut.id: (cut.src, cut.derived) for cut in project.cuts}
    keys = {key.id: key.source for key in project.keys}
    for name, end in (("cut_a", "after"), ("cut_b", "before")):
        if args["input"][name] != gaps.end_image(args[end], images.get, keys.get):
            raise ValueError("the input images must be the images of the two ends of the gap as they are now")


def _check_intent(sent: Mapping[str, Any], saved: dict[str, Any] | None) -> None:
    """The intent must be the saved one; none, an empty and a default one are the same."""
    if _StoredIntent.model_validate(sent.get("intent") or {}) != _StoredIntent.model_validate(saved or {}):
        raise ValueError("the input intent must be the intent saved with the gap now")


def _draft_words(args: Args, world: World) -> str:
    _check_images(args, world)
    between = _between(args, world)
    _check_intent(args["input"], saved_intent(_project(world), args["after"], args["before"]))
    return f"the prompt {between}, and its negative prompt when the draft has one"


def _generate_words(args: Args, world: World) -> str:
    _check_images(args, world)
    between = _between(args, world)
    # What the user saved, never what the agent chose, also when nobody is asked: the same
    # input as Generate in Fill sends for the gap.
    sent, uses_intent = args["input"], world.uses_intent(args["plugin"])
    saved = generation_input(
        _project(world), args["after"], args["before"], uses_intent=uses_intent, count=sent["count"]
    )
    if sent["negative_prompt"] != saved["negative_prompt"]:
        raise ValueError("the input negative_prompt must be the negative prompt saved with the gap now")
    _check_intent(sent, saved["intent"])
    if sent["prompt"] != saved["prompt"]:
        added = "" if uses_intent else ", followed by the intent's text: this plugin does not use the intent"
        raise ValueError(f"the input prompt must be the prompt saved with the gap now{added}")
    if (sent.get("timing") or None) != saved.get("timing"):
        raise ValueError("the input timing must be the gap's place on the timeline now")
    return f"the candidates {between}: adds new images"


def _choose_words(args: Args, world: World) -> str:
    return f"the chosen candidates {_between(args, world)}"


def _split_words(args: Args, world: World) -> str:
    between = _between(args, world)
    gap = _gap_now(args, world)
    if gap.children:
        raise ValueError("the gap is already split")
    words = f"the gap {between}: splits it in two at a new key"
    if "chosen" in args and args["chosen"] != gap.chosen:
        words += ", and changes its chosen candidates"
    return f"{words}. Its clip is removed" if gap.clip is not None else words


def _key_time_words(args: Args, world: World) -> str:
    key = _key(args, world)
    if key is None:
        raise ValueError("the key is not in the project")
    return (
        f"the time of key {_shown(key.id)}, now {key.time_frames} frames into its gap, and how long the "
        "pictures of that gap play"
    )


def _intent_words(args: Args, world: World) -> str:
    return f"the whole intent {_between(args, world)}"


def _proposal(args: Args, world: World, *, new_pack: bool) -> StagedProposal:
    """The validated edit the arguments name, when every one of them agrees with it."""
    staged = world.proposal(args["proposal_id"])
    if (
        staged is None
        or staged.new_pack != new_pack
        or (staged.workflow_hash, staged.mapping_hash) != (args["workflow_hash"], args["mapping_hash"])
    ):
        raise ValueError("there is no such validated workflow edit; validate it again")
    return staged


def _apply_words(args: Args, world: World) -> str:
    if _proposal(args, world, new_pack=False).plugin_id != args["plugin_id"]:
        raise ValueError("the workflow edit was validated for another plugin")
    return f"the workflow pack {_shown(args['plugin_id'])}: the edit below"


def _create_words(args: Args, world: World) -> str:
    staged = _proposal(args, world, new_pack=True)
    if staged.target_pack_id != args["pack_id"] or staged.mapping.get("role", args["role"]) != args["role"]:
        raise ValueError("the workflow pack was validated with another id or role")
    if args["provider_plugin_id"] not in (None, staged.plugin_id):
        raise ValueError("the workflow pack was validated by another plugin")
    return f"the project's workflow packs: adds {_shown(args['pack_id'])}"


def _revert_words(args: Args, world: World) -> str:
    pack = world.pack(args["plugin_id"])
    if pack is None:
        raise ValueError("the plugin has no workflow pack")
    revision = args["revision_id"]
    if revision is None:
        return f"the workflow pack {_shown(args['plugin_id'])}: back to the base pack"
    if revision not in {known.id for known in pack.revisions}:
        raise ValueError("the workflow pack has no such revision")
    return f"the workflow pack {_shown(args['plugin_id'])}: back to revision {_shown(revision)}"


# ------------------------------------------------------------------ what is replaced


def _gap_now(args: Args, world: World) -> Gap:
    """The gap as it is; one without a record yet is an empty one."""
    found = gaps.find_gap(_project(world), args["after"], args["before"])
    return found if found is not None else Gap(after=args["after"], before=args["before"])


def _key(args: Args, world: World) -> Key | None:
    return next((key for key in _project(world).keys if key.id == args["key_id"]), None)


def _cut_order(args: Args, world: World) -> Any:
    return [cut.id for cut in _project(world).cuts]


def _prompt_text(args: Args, world: World) -> Any:
    return _gap_now(args, world).prompt.text


def _prompt_texts(args: Args, world: World) -> Any:
    prompt = _gap_now(args, world).prompt
    return prompt.text, prompt.negative


def _chosen(args: Args, world: World) -> Any:
    return list(_gap_now(args, world).chosen)


def _split(args: Args, world: World) -> Any:
    gap = _gap_now(args, world)
    return list(gap.chosen), gap.clip.model_dump() if gap.clip is not None else None, bool(gap.children)


def _intent(args: Args, world: World) -> Any:
    gap = _gap_now(args, world)
    return gap.intent.model_dump() if gap.intent is not None else None, list(gap.intent_key_ids)


def _key_time(args: Args, world: World) -> Any:
    """The key's time, and the lengths on the timeline that `gaps.set_key_time` lays out again with it."""
    project, key = _project(world), _key(args, world)
    if key is None:
        return None
    located = timing.find_key_parent(project, key.id)
    bounds = timing.root_gap_slice(project, located[0].after, located[0].before) if located else None
    items = project.timeline[slice(*bounds)] if bounds is not None else []
    return key.time_frames, [(i.ref, i.duration_frames, "durationFrames" in i.edited) for i in items]


def _pack_hashes(args: Args, world: World) -> Any:
    pack = world.pack(args["plugin_id"])
    return (pack.workflow_hash, pack.mapping_hash) if pack is not None else None


def _proposal_base(args: Args, world: World) -> Any:
    staged = world.proposal(args["proposal_id"])
    return (staged.before_workflow_hash, staged.before_mapping_hash) if staged is not None else None


# ------------------------------------------------------------------ the table


@dataclass(frozen=True)
class ToolRule:
    """The whole rule of one change tool. No field has a default: see the module's text."""

    forms: tuple[type[_Form], ...]
    """The shapes its arguments may have, told apart by their keys."""
    steps: tuple[Step, ...]
    """The requests the call makes, each once (the change record comes on top)."""
    words: Callable[[Args, World], str]
    """What it changes; `ValueError` when its target is not there."""
    covers: Replaces | AddsOnly


RULES: dict[str, ToolRule] = {
    "import_cuts": ToolRule(
        (_ImportFiles, _ImportFolder, _ImportZip),
        TOOL_STEPS["import_cuts"],
        _import_words,
        AddsOnly("new cuts beside the others"),
    ),
    "reorder_cuts": ToolRule(
        (_Order,), TOOL_STEPS["reorder_cuts"], _reorder_words, Replaces(_cut_order, "project")
    ),
    "move_cuts": ToolRule((_Move,), TOOL_STEPS["move_cuts"], _move_words, Replaces(_cut_order, "project")),
    "set_gap_prompt": ToolRule(
        (_Prompt,), TOOL_STEPS["set_gap_prompt"], _prompt_words, Replaces(_prompt_text, "project")
    ),
    "draft_gap_prompt": ToolRule(
        (_Draft,), TOOL_STEPS["draft_gap_prompt"], _draft_words, Replaces(_prompt_texts, "project")
    ),
    "generate_candidates": ToolRule(
        (_Generate,),
        TOOL_STEPS["generate_candidates"],
        _generate_words,
        AddsOnly("new candidates beside the others"),
    ),
    "choose_candidates": ToolRule(
        (_Choose,), TOOL_STEPS["choose_candidates"], _choose_words, Replaces(_chosen, "project")
    ),
    "accept_as_key": ToolRule(
        (_Accept,), TOOL_STEPS["accept_as_key"], _split_words, Replaces(_split, "project")
    ),
    "subdivide_gap": ToolRule(
        (_Subdivide,), TOOL_STEPS["subdivide_gap"], _split_words, Replaces(_split, "project")
    ),
    "set_key_time": ToolRule(
        (_KeyTime,), TOOL_STEPS["set_key_time"], _key_time_words, Replaces(_key_time, "project")
    ),
    "set_intent": ToolRule(
        (_SetIntent,), TOOL_STEPS["set_intent"], _intent_words, Replaces(_intent, "project")
    ),
    "apply_workflow_edit": ToolRule(
        (_Apply,), TOOL_STEPS["apply_workflow_edit"], _apply_words, Replaces(_proposal_base, "workflow")
    ),
    "create_workflow_pack": ToolRule(
        (_Create,),
        TOOL_STEPS["create_workflow_pack"],
        _create_words,
        AddsOnly("a pack that is not there yet"),
    ),
    "revert_workflow_pack": ToolRule(
        (_Revert,), TOOL_STEPS["revert_workflow_pack"], _revert_words, Replaces(_pack_hashes, "workflow")
    ),
}
"""Every change tool of `mcp_server.py`."""


def steps_of(tool: str) -> tuple[Step, ...] | None:
    """The requests an approval of `tool` allows, the record last; None if it is not one of the table."""
    rule = RULES.get(tool)
    return None if rule is None else (*rule.steps, RECORD)


def checked_args(tool: str, args: Mapping[str, Any]) -> dict[str, Any]:
    """The arguments an approval of `tool` is asked for and bound to, in the core's order.

    `ValueError` when they are not exactly the tool's; the message never repeats what was sent.
    """
    forms = RULES[tool].forms
    form = next((f for f in forms if set(f.model_fields) == set(args)), None)
    if form is None:
        shapes = " or ".join(", ".join(f.model_fields) for f in forms)
        raise ValueError(f"the arguments must be exactly {shapes}")
    try:
        form.model_validate(dict(args))
    except ValidationError as e:
        wrong = sorted({str(error["loc"][0]) for error in e.errors(include_input=False) if error["loc"]})
        raise ValueError(f"wrong value for {', '.join(wrong)}") from None
    return {key: args[key] for key in form.model_fields}
