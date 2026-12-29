"""What one approval lets the agent's token do.

The user approves one app tool call with its arguments. The agent holds the assistant token itself (it
starts the MCP server), so it could ask for an approval of one thing and then send something else. The
core therefore does not trust the caller: `TOOL_STEPS` lists, for each tool, the requests that tool
makes, and each request is checked against the approved arguments (path parameters and JSON body) and
is allowed once.

A request body is compared with the exact body the tool sends, built from the approved arguments by the
functions below (the MCP server builds its requests with the same functions), so a field the user never
saw (for example another spelling of a field name, or a job input the approval did not show) cannot
ride along. The values nobody knows at approval time, the prompt and the negative prompt a prompt plugin
drafts, are bound to the job the same grant started: only that job's answer may be written (`Done.jobs`),
both texts in one request. What an approval must say before the user is asked, and what the change
may replace, is the table in `approval_rules.py`.

The record of the change (`POST /assistant/records`) comes last, only after a change step of the grant
was allowed, and the core writes it from the grant and from what its own routes saw (`Effects`), never
from the agent's request body.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from itertools import accumulate
from pathlib import Path
from typing import Any

from ..plugins.contract import DATA_NEGATIVE_PROMPT
from .records import SettingChange

MAX_ARGS_CHARS = 32_000
"""Longest arguments of an app tool call the user is asked to approve: they are shown in full, so a longer
call is refused, never cut short."""

Args = Mapping[str, Any]
Params = Mapping[str, str]


@dataclass(frozen=True)
class Done:
    """What the core itself saw of an approved tool call so far (never what the agent says)."""

    changes: int = 0
    """Change steps of the grant already allowed (the record is not one)."""
    left: int = 0
    """Change steps of the grant not made yet: a call that changed only a part has no record."""
    jobs: tuple[Mapping[str, Any], ...] = ()
    """The jobs the grant started, as `GET /jobs/{id}` shows them (camelCase)."""


Check = Callable[[Args, Params, Any, Done], bool]


@dataclass
class Effects:
    """What the approved requests did, as the core's routes saw it. The record is written from this."""

    runs: list[str] = field(default_factory=list)
    """Jobs started with the grant (their run records carry the same ids)."""
    keys: list[str] = field(default_factory=list)
    cuts: list[str] = field(default_factory=list)
    """Cuts the grant added (import_cuts)."""
    outputs: list[str] = field(default_factory=list)
    base_run: str | None = None
    base_settings: dict[str, Any] | None = None
    """Settings a generate run is compared with (the gap's last run of that plugin, or its defaults)."""
    settings_diff: dict[str, SettingChange] = field(default_factory=dict)
    before_workflow_hash: str | None = None
    after_workflow_hash: str | None = None
    before_mapping_hash: str | None = None
    after_mapping_hash: str | None = None
    workflow_revision: str | None = None
    workflow_diff: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Step:
    """One request an approved tool call may make, once."""

    method: str
    route: str
    check: Check

    def allows(self, method: str, route: str, args: Args, params: Params, body: Any, done: Done) -> bool:
        if (method, route) != (self.method, self.route):
            return False
        try:
            return bool(self.check(args, params, body, done))
        except (KeyError, TypeError, AttributeError):
            return False  # an argument the tool always sends is missing, or the body has another shape


# ------------------------------------------------------------------ arguments too long to show

_PART_NAMES = {
    "input.prompt": "the gap's prompt (with the intent's text, for a plugin that does not use the intent)",
    "input.negative_prompt": "the gap's negative prompt",
    "input.intent": "the gap's intent",
}

_NAME_SHOWN = 60
"""The name of a setting is cut to this length: the agent chooses it."""

_PARTS_NAMED = 3
"""So many parts are named; the others are counted."""


def _json_chars(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False))


def too_long(args: Args) -> str | None:
    """What of a tool call's arguments is too long to be approved, for the agent; None when all of it fits.

    Names the longest parts that have to be shortened, at most `_PARTS_NAMED`, and repeats none of their text.
    """
    over = _json_chars(args) - MAX_ARGS_CHARS
    if over <= 0:
        return None
    parts: list[tuple[int, str]] = []
    for key, value in args.items():
        if key in ("input", "settings") and isinstance(value, Mapping):
            for name, inner in value.items():
                short = f"{name[:_NAME_SHOWN]}…" if len(name) > _NAME_SHOWN else name
                label = (
                    f"the setting {short}" if key == "settings" else _PART_NAMES.get(f"{key}.{name}", short)
                )
                parts.append((_json_chars(name) + _json_chars(inner), label))
        else:
            parts.append((_json_chars(value), key))
    parts.sort(key=lambda part: -part[0])
    # As many as it takes until the rest fits.
    needed = parts[: 1 + sum(freed < over for freed in accumulate(size for size, _ in parts))]
    named = [f"{label} ({size:,} characters)" for size, label in needed[:_PARTS_NAMED]]
    more = f" and {len(needed) - len(named)} more" if len(needed) > len(named) else ""
    return (
        f"An approval shows everything it covers and holds at most {MAX_ARGS_CHARS:,} characters. "
        f"Too long: {', '.join(named)}{more}. Nothing was cut short; it has to be made shorter first."
    )


# ------------------------------------------------------------------ the bodies the tools send


def generate_job(args: Args) -> dict[str, Any]:
    """The `POST /jobs` body of an approved generate_candidates call."""
    body: dict[str, Any] = {
        "pluginId": args["plugin"],
        "gap": [args["after"], args["before"]],
        "input": args["input"],
        "settings": args["settings"],
        "tag": f"assistant: gap {args['after']}→{args['before']}",
    }
    if args["seed"] is not None:
        body["seed"] = args["seed"]
    return body


def prompt_job(args: Args) -> dict[str, Any]:
    """The `POST /jobs` body of an approved draft_gap_prompt call."""
    return {
        "pluginId": args["plugin"],
        "input": args["input"],
        "tag": f"assistant: prompt {args['after']}→{args['before']}",
    }


def drafted_prompt(job: Mapping[str, Any]) -> dict[str, Any]:
    """The prompt write of draft_gap_prompt: the finished prompt job's answer, credited to its plugin.

    The drafted negative prompt goes with it. A draft without one (none, or blank) leaves `negative` out,
    so the gap keeps its own, as Draft prompt in Fill does.
    """
    data = job.get("data") or {}
    body = {"text": str(data.get("prompt", "")), "by": f"{job['pluginId']}@{job['pluginVersion']}"}
    negative = data.get(DATA_NEGATIVE_PROMPT)
    if isinstance(negative, str) and negative.strip():
        body["negative"] = negative
    return body


def import_body(args: Args) -> dict[str, Any]:
    """The `POST /cuts/import` body of an approved import_cuts call.

    The user approves the image files themselves: a folder is sent as the list of its images the user saw
    (so a file added to the folder after the approval is not imported), a zip by its path (its image list
    and SHA-256 are part of the approval and checked again before the import, `_import`).
    """
    if args.get("zip") is not None:
        return {"zip": args["zip"], "index": args["index"]}
    if args.get("folder") is not None:
        folder = Path(args["folder"])
        return {"files": [str(folder / name) for name in args["images"]], "index": args["index"]}
    return {"files": args["files"], "index": args["index"]}


def apply_workflow_body(args: Args) -> dict[str, Any]:
    """The `POST /plugins/{plugin_id}/workflow/apply` body of an approved apply_workflow_edit call."""
    return {
        "proposalId": args["proposal_id"],
        "workflowHash": args["workflow_hash"],
        "mappingHash": args["mapping_hash"],
        "note": args.get("note", ""),
    }


def create_workflow_body(args: Args) -> dict[str, Any]:
    """The `POST /workflows` body of an approved create_workflow_pack call."""
    return {
        "packId": args["pack_id"],
        "role": args["role"],
        "proposalId": args["proposal_id"],
        "workflowHash": args["workflow_hash"],
        "mappingHash": args["mapping_hash"],
        "basePluginId": args.get("base_plugin_id"),
        "providerPluginId": args.get("provider_plugin_id"),
        "note": args.get("note", ""),
    }


def revert_workflow_body(args: Args) -> dict[str, Any]:
    """The `POST /plugins/{plugin_id}/workflow/revert` body of an approved revert_workflow_pack call."""
    return {"revisionId": args.get("revision_id")}


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ------------------------------------------------------------------ checks


def _gap(args: Args, params: Params) -> bool:
    return bool(params["after"] == args["after"] and params["before"] == args["before"])


def _order(args: Args, params: Params, body: Any, done: Done) -> bool:
    return bool(body == {"order": args["order"]})


def _move(args: Args, params: Params, body: Any, done: Done) -> bool:
    return bool(body == {"ids": args["ids"], "index": args["index"]})


def _prompt(args: Args, params: Params, body: Any, done: Done) -> bool:
    return _gap(args, params) and body == {"text": args["text"], "by": None}


def _drafted_prompt(args: Args, params: Params, body: Any, done: Done) -> bool:
    # The texts are the prompt plugin's answer, unknown at approval time: only the answer of the one job
    # this grant started (and that succeeded) may be written, whole.
    if len(done.jobs) != 1 or done.jobs[0].get("state") != "succeeded":
        return False
    return _gap(args, params) and body == drafted_prompt(done.jobs[0])


def _prompt_job(args: Args, params: Params, body: Any, done: Done) -> bool:
    return bool(body == prompt_job(args))


def _generate_job(args: Args, params: Params, body: Any, done: Done) -> bool:
    return bool(body == generate_job(args))


def _chosen(args: Args, params: Params, body: Any, done: Done) -> bool:
    return _gap(args, params) and body == {"chosen": args["paths"]}


def _key(args: Args, params: Params, body: Any, done: Done) -> bool:
    return _gap(args, params) and body == {"path": args["path"], "timeFrames": args["time_frames"]}


def _subdivide(args: Args, params: Params, body: Any, done: Done) -> bool:
    chosen = args.get("chosen")
    return (
        _key(args, params, body, done)
        and isinstance(chosen, list)
        and all(isinstance(p, str) for p in chosen)
    )


def _key_time(args: Args, params: Params, body: Any, done: Done) -> bool:
    return bool(params["key_id"] == args["key_id"] and body == {"timeFrames": args["time_frames"]})


def _intent(args: Args, params: Params, body: Any, done: Done) -> bool:
    return _gap(args, params) and body == {"intent": args["intent"], "keyIds": args["key_ids"]}


def _import(args: Args, params: Params, body: Any, done: Done) -> bool:
    if body != import_body(args):
        return False
    if args.get("zip") is None:
        return True
    # The archive the user saw: the same images in it, and the same bytes.
    from ..project.cuts import CutError, zip_images

    try:
        return (
            zip_images(Path(args["zip"])) == list(args["images"])
            and file_sha256(Path(args["zip"])) == args["sha256"]
        )
    except (CutError, OSError):
        return False


def _apply_workflow(args: Args, params: Params, body: Any, done: Done) -> bool:
    return bool(params["plugin_id"] == args["plugin_id"] and body == apply_workflow_body(args))


def _create_workflow(args: Args, params: Params, body: Any, done: Done) -> bool:
    return bool(body == create_workflow_body(args))


def _revert_workflow(args: Args, params: Params, body: Any, done: Done) -> bool:
    return bool(params["plugin_id"] == args["plugin_id"] and body == revert_workflow_body(args))


def _record(args: Args, params: Params, body: Any, done: Done) -> bool:
    # Only after the whole change (a draft's job alone changed no prompt): the core takes everything
    # it writes from the grant and its own routes.
    return done.changes > 0 and done.left == 0


RECORD = Step("POST", "/assistant/records", _record)

TOOL_STEPS: dict[str, tuple[Step, ...]] = {
    "import_cuts": (Step("POST", "/cuts/import", _import),),
    "reorder_cuts": (Step("PUT", "/cuts/order", _order),),
    "move_cuts": (Step("POST", "/cuts/move", _move),),
    "set_gap_prompt": (Step("PUT", "/gaps/{after}/{before}/prompt", _prompt),),
    "draft_gap_prompt": (
        Step("POST", "/jobs", _prompt_job),
        Step("PUT", "/gaps/{after}/{before}/prompt", _drafted_prompt),
    ),
    "generate_candidates": (Step("POST", "/jobs", _generate_job),),
    "choose_candidates": (Step("PUT", "/gaps/{after}/{before}/chosen", _chosen),),
    "accept_as_key": (Step("POST", "/gaps/{after}/{before}/keys", _key),),
    "subdivide_gap": (Step("POST", "/gaps/{after}/{before}/keys", _subdivide),),
    "set_key_time": (Step("PUT", "/keys/{key_id}/time", _key_time),),
    "set_intent": (Step("PUT", "/gaps/{after}/{before}/intent", _intent),),
    "apply_workflow_edit": (Step("POST", "/plugins/{plugin_id}/workflow/apply", _apply_workflow),),
    "create_workflow_pack": (Step("POST", "/workflows", _create_workflow),),
    "revert_workflow_pack": (Step("POST", "/plugins/{plugin_id}/workflow/revert", _revert_workflow),),
}
"""The requests each change tool makes with its grant (the record comes on top); read through
`approval_rules.RULES`, which has the rest of each tool's rule."""
