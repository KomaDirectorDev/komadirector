"""The app's MCP server: the tools an assistant agent uses to operate KomaDirector.

The agent starts this as a stdio MCP server (`python -m komadirector mcp`) with the core's address and the
assistant token in its environment (`KOMADIRECTOR_URL`, `KOMADIRECTOR_ASSISTANT_TOKEN`). Every tool calls the
core's HTTP API, so the agent can do nothing the API does not allow that token to do (`service.py`).

Tools that change the project first ask for a grant (`POST /assistant/approve`), which waits for the user.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import os
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

import httpx
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field

from ..plugins.contract import Intent
from ..plugins.describe import env_var_settings
from ..project.cuts import CutError, folder_images, zip_images
from ..project.gaps import end_image
from ..project.generation import generation_input, saved_intent
from ..project.model import Project
from .agent_permissions import MCP_SERVER_NAME
from .grants import (
    apply_workflow_body,
    create_workflow_body,
    drafted_prompt,
    file_sha256,
    generate_job,
    import_body,
    prompt_job,
    revert_workflow_body,
    too_long,
)
from .records import settings_diff

READ_TOOLS = (
    "get_project",
    "get_gap",
    "list_plugins",
    "list_jobs",
    "compare_runs",
    "list_changes",
    "view_cut",
    "view_image",
    "read_workflow_pack",
    "list_workflow_nodes",
    "validate_workflow_edit",
)
UI_TOOLS = ("show_workspace", "select_gap", "set_compare_mode")
CHANGE_TOOLS = (
    "import_cuts",
    "reorder_cuts",
    "move_cuts",
    "set_gap_prompt",
    "draft_gap_prompt",
    "generate_candidates",
    "choose_candidates",
    "accept_as_key",
    "subdivide_gap",
    "set_key_time",
    "set_intent",
    "apply_workflow_edit",
    "create_workflow_pack",
    "revert_workflow_pack",
)
TOOL_NAMES = READ_TOOLS + UI_TOOLS + CHANGE_TOOLS

JOB_TIMEOUT = 15 * 60.0
APPROVAL_TIMEOUT = 30 * 60.0
OUTDATED = "ApprovalOutdatedError"
"""The core's error when what a change replaces was changed after its approval."""
RECENT_RUNS = 5
"""Runs of a gap that get_gap returns with their full settings."""
INTENT_FIELDS = frozenset({*Intent.model_fields, "keyIds"})
"""What the record of a set_intent lists as changed."""

INSTRUCTIONS = (
    "Tools of the KomaDirector desktop app. A project is an ordered list of cuts (comic panels); the gap "
    "between two neighbouring cuts (after → before) gets a prompt, generated candidate images and an "
    "ordered list of chosen candidates. A chosen candidate can be accepted as a key: it splits its gap into "
    "two child gaps (after → key, key → before) that are filled the same way, coarse to fine. Call "
    "get_project first: it gives cut and key ids and the gap tree. import_cuts brings images in as cuts "
    "(files, a folder or a zip by absolute path); no tool removes cuts. list_plugins describes every setting "
    "(meaning, range, default); get_gap gives the settings of a gap's recent runs, so a request like "
    "'the same as last time but less noise' changes only that setting. It leaves out settings that name an "
    "environment variable (settingsLeftOut): do not set one unless the user gives you the name. "
    "set_intent stores what the author wants in a gap (description, timed steps, "
    "camera, keep, avoid); generate and prompt tools pass it on "
    "to the plugin. Changing tools wait for the user's "
    "approval, and every change is recorded with the user's request."
)


class IntentStepArg(BaseModel):
    """One timed beat of a gap's intent, as the agent gives it."""

    at: float = Field(ge=0, le=1, description="Position inside the gap: 0 = first end, 1 = second end")
    text: str = Field(min_length=1, description="What happens at that position")
    key_id: str | None = Field(
        None, description="Optional accepted key inside this gap (or at its ends) that shows this step"
    )


class ToolDenied(Exception):
    """The change was not approved: the user denied it, or the permission mode refuses changes (`reason`
    "plan"). `str()` is what the tool tells the agent."""

    def __init__(self, tool: str, reason: str | None = None) -> None:
        self.tool, self.reason = tool, reason
        super().__init__(_denied(tool, reason))


class CoreRefusal(ToolError):
    """The core answered a request with an error; `type` is the error's name in the core's answer."""

    def __init__(self, message: str, type: str | None = None) -> None:
        self.type = type
        super().__init__(message)


class CoreApi:
    """The core's HTTP API with the assistant token."""

    def __init__(self, base_url: str, token: str, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._client = httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=httpx.Timeout(30.0, read=APPROVAL_TIMEOUT),
            transport=transport,
        )

    async def request(self, method: str, path: str, grant: str | None = None, **kwargs: Any) -> Any:
        """The core's answer: JSON, bytes or None. An error answer raises `CoreRefusal`."""
        headers = {"X-KomaDirector-Grant": grant} if grant else {}
        r = await self._client.request(method, path, headers=headers, **kwargs)
        if r.status_code >= 400:
            error, kind = r.text, None
            try:
                body = r.json()
            except ValueError:
                pass
            else:  # every core error is {"error": {"type", "message"}}
                found = body.get("error") if isinstance(body, dict) else None
                if isinstance(found, dict):
                    kind = str(found.get("type"))
                    error = f"{kind}: {found.get('message')}"
            if kind == OUTDATED:  # the core's own words, which say what to do
                raise CoreRefusal(error, kind)
            raise CoreRefusal(f"{method} {path} failed ({r.status_code}): {error}", kind)
        if not r.content:
            return None
        if r.headers.get("content-type", "").startswith("application/json"):
            return r.json()
        return r.content

    async def record(self, grant: str) -> dict[str, Any]:
        """Has the core write the record of the change just made with `grant`, and returns it.

        The core writes it from the grant and from what its routes did (args, runs, outputs, keys,
        settings differences); nothing in it comes from this tool.
        """
        record: dict[str, Any] = await self.request("POST", "/assistant/records", grant=grant)
        return record

    async def grant(self, tool: str, args: dict[str, Any]) -> str:
        """The grant of an approved call; `ToolDenied` without one, `ToolError` for a text too long."""
        if long := too_long(args):
            raise ToolError(f"{tool} was not run. {long}")
        result = await self.request("POST", "/assistant/approve", json={"tool": tool, "args": args})
        if not result or not result.get("granted"):
            reason = result.get("reason") if result else None
            raise ToolDenied(tool, reason if isinstance(reason, str) else None)
        return str(result["grant"])

    async def wait_job(self, job_id: str) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + JOB_TIMEOUT
        while True:
            job: dict[str, Any] = await self.request("GET", f"/jobs/{job_id}")
            if job["state"] in ("succeeded", "failed", "cancelled"):
                return job
            if loop.time() > deadline:
                raise ToolError(f"job {job_id} did not finish in {JOB_TIMEOUT:.0f} s")
            await asyncio.sleep(0.5)

    async def aclose(self) -> None:
        await self._client.aclose()


def _pairs(view: dict[str, Any]) -> list[tuple[str, str]]:
    """The gaps between neighbouring cuts, in order (a gap may have no stored record yet)."""
    ids = [c["id"] for c in view["project"].get("cuts", [])]
    return list(itertools.pairwise(ids))


def _walk(gaps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [g for gap in gaps for g in [gap, *_walk(gap.get("children", []))]]


def _run_id(run: dict[str, Any]) -> str | None:
    """A gap run's job id: its outputs live in `runs/<job id>/`."""
    for output in run.get("outputs", []):
        parts = str(output).split("/")
        if len(parts) > 2 and parts[0] == "runs":
            return parts[1]
    return None


def _image_of(view: dict[str, Any], ref: str) -> str | None:
    """The image of a gap endpoint: a cut (its derived image if any) or an accepted key."""
    project = view["project"]
    cuts = {str(c["id"]): (str(c["src"]), c.get("derived")) for c in project.get("cuts", [])}
    keys = {str(k["id"]): str(k["source"]) for k in project.get("keys", [])}
    return end_image(ref, cuts.get, keys.get)


def _saved_negative(gap: dict[str, Any]) -> str:
    """The gap's saved negative prompt exactly as saved, empty when it has none."""
    return str((gap.get("prompt") or {}).get("negative", ""))


def _gap_summary(gap: dict[str, Any], after: str, before: str) -> dict[str, Any]:
    out: dict[str, Any] = {
        "after": after,
        "before": before,
        "prompt": (gap.get("prompt") or {}).get("text", ""),
        "negative_prompt": _saved_negative(gap),
        "candidates": [o for run in gap.get("runs", []) for o in run.get("outputs", [])],
        "chosen": gap.get("chosen", []),
        "runs": [
            {
                "run": _run_id(r),
                "plugin": r.get("plugin"),
                "seed": r.get("seed"),
                "outputs": len(r.get("outputs", [])),
            }
            for r in gap.get("runs", [])
        ],
    }
    if gap.get("intent"):
        out["intent"] = gap["intent"]
    children = gap.get("children", [])
    if children:
        out["children"] = [_gap_summary(c, c["after"], c["before"]) for c in children]
    return out


def _summary(view: dict[str, Any]) -> dict[str, Any]:
    """The project in a form that fits an agent's context: no settings blobs (see get_gap for those)."""
    project = view["project"]
    gaps = {(g["after"], g["before"]): g for g in project.get("gaps", [])}
    cuts = [
        {"index": i, "id": c["id"], "name": c.get("name"), "image": c.get("derived") or c["src"]}
        for i, c in enumerate(project.get("cuts", []))
    ]
    keys = [
        {
            "id": k["id"],
            "image": _image_of(view, k["id"]),
            "parentGap": k.get("parentGapId"),
            "depth": k.get("depth", 0),
            "timeFrames": k.get("timeFrames", 0),
        }
        for k in project.get("keys", [])
    ]
    active = [_gap_summary(gaps.get((a, b)) or {}, a, b) for a, b in _pairs(view)]
    out: dict[str, Any] = {
        "folder": view["folder"],
        "timelineOutOfDate": view["timelineOutOfDate"],
        "cuts": cuts,
        "gaps": active,
    }
    if keys:
        out["keys"] = keys
    return out


def _parameters(schema: dict[str, Any]) -> dict[str, Any]:
    """A plugin's settings as the agent needs them: meaning, type, range, choices and default.

    The core passes on what plugins write below the settings, so a definition or an alternative that is no
    schema is left out here: one plugin must not take the list of the others away.
    """
    defs = schema.get("$defs")
    required = set(schema.get("required", []))
    out: dict[str, Any] = {}
    for name, raw in schema.get("properties", {}).items():
        prop = dict(raw)
        ref = prop.pop("$ref", None)
        if isinstance(ref, str):
            target = defs.get(ref.rsplit("/", 1)[-1]) if isinstance(defs, dict) else None
            prop = {**(target if isinstance(target, dict) else {}), **prop}
        listed = prop.pop("anyOf", None)
        options = [o for o in listed if isinstance(o, dict)] if isinstance(listed, list) else []
        if options:
            kinds = [o for o in options if o.get("type") != "null"]
            if len(kinds) == 1:
                prop = {**kinds[0], **prop}
            prop["nullable"] = len(kinds) < len(options)
        param = {
            k: prop[k]
            for k in (
                "type",
                "description",
                "default",
                "minimum",
                "maximum",
                "exclusiveMinimum",
                "exclusiveMaximum",
                "enum",
                "minLength",
                "maxLength",
                "pattern",
                "nullable",
                "x-komadirector",
            )
            if k in prop
        }
        if name in required:
            param["required"] = True
        out[name] = param
    return out


def _without_key_names(schema: Any, settings: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Settings of a saved run without those that may hold the name of an environment variable.

    A run is saved in the project, which may come from someone else, and the agent repeats what it reads:
    the name decides which secret is sent. Returns the other settings, and the names of those left out.
    """
    hidden = env_var_settings(schema, settings)
    return {k: v for k, v in settings.items() if k not in hidden}, sorted(hidden)


def _shown_change(record: dict[str, Any], schema: Any) -> dict[str, Any]:
    """The record of a change without the settings that may hold the name of an environment variable.

    Records are files of the project like runs are, so they may also come from someone else. `schema` is the
    settings schema of the plugin the record names, None when it names none the core knows. The settings are
    in the arguments (the agent's own) and in the differences (also those of the run compared with).
    """
    args, diff = dict(record.get("args") or {}), record.get("settingsDiff") or {}
    hidden: set[str] = set()
    if isinstance(settings := args.get("settings"), dict):
        args["settings"], left_out = _without_key_names(schema, settings)
        hidden.update(left_out)
    elif "settings" in args:
        del args["settings"]
        hidden.add("settings")
    if record.get("tool") == "set_intent":  # its differences are those of the intent, not of settings
        hidden.update(k for k in diff if k not in INTENT_FIELDS)
    else:
        hidden.update(_without_key_names(schema, diff)[1])
    shown = {**record, "args": args, "settingsDiff": {k: v for k, v in diff.items() if k not in hidden}}
    return {**shown, "settingsLeftOut": sorted(hidden)} if hidden else shown


def _plugin_info(p: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": p["id"],
        "role": p["role"],
        "version": p["version"],
        "available": p.get("unavailableReason") is None,
        "capabilities": p.get("capabilities", []),
        "parameters": _parameters(p.get("settingsSchema") or {}),
    }


CONFIRM_FIRST = (
    "The pack does not run yet: the user has to confirm it in the app first. Tell the user so, "
    "and do not start a job on it before they did."
)
"""Added to the answer of a tool that wrote a workflow pack which is not confirmed on this machine."""


def _denied(tool: str, reason: str | None = None) -> str:
    """The tool result for a change that got no grant, by the core's reason (none: the user said no)."""
    if reason == "no_project":
        return (
            f"{tool} was not run: no project is open, so there is nothing to change. Ask the user to "
            "open or create a project first."
        )
    if reason == "plan":
        return (
            f"{tool} was not run: the user chose Plan mode, so nothing in the project may change yet. "
            "Do not retry it. Finish your plan (the tool calls you would make, in order) and wait for the "
            "user to approve it."
        )
    if reason == "outdated":
        return (
            f"{tool} was not run: what its approval showed, or the plugin of its job, changed before the "
            "user answered. Read the project again, and ask the user before you try it with what is there "
            "now."
        )
    return f"The user denied {tool}. Do not retry it; ask the user what to do instead."


def _local_path(path: str) -> Path:
    """An absolute path as the user will see it in the approval: `..` and links resolved."""
    if not Path(path).is_absolute():
        raise ToolError(f"give an absolute path: {path}")
    return Path(path).resolve()


def import_args(
    files: list[str] | None, folder: str | None, zip: str | None, index: int | None
) -> dict[str, Any]:
    """What the user approves for import_cuts: every image it will bring in, by its full path.

    A folder or a zip is listed here, on this computer, with the core's own rules (`project/cuts.py`); the
    core imports a folder as exactly these files and checks a zip's list and SHA-256 again (`grants.py`).
    """
    given = [x for x in (files, folder, zip) if x is not None]
    if len(given) != 1:
        raise ToolError("give exactly one of files, folder, zip")
    if index is not None and index < 0:
        raise ToolError("index must be 0 or more (or left out: after the last cut)")
    try:
        if files is not None:
            if not files:
                raise ToolError("files is empty")
            return {"files": [str(_local_path(f)) for f in files], "index": index}
        if folder is not None:
            where = _local_path(folder)
            images = [p.name for p in folder_images(where)]
            if not images:
                raise ToolError(f"no supported images (PNG, JPEG, WebP) directly in {where}")
            return {"folder": str(where), "images": images, "index": index}
        assert zip is not None
        archive = _local_path(zip)
        images = zip_images(archive)
        if not images:
            raise ToolError(f"no supported images (PNG, JPEG, WebP) in {archive}")
        return {"zip": str(archive), "images": images, "sha256": file_sha256(archive), "index": index}
    except (CutError, OSError) as e:
        raise ToolError(str(e)) from e


def build_server(api: CoreApi) -> MCPServer:
    """The MCP server with the app's tools, each of which calls the core through `api`."""
    server = MCPServer(name=MCP_SERVER_NAME, instructions=INSTRUCTIONS)

    async def find_gap(after: str, before: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """The open project's view and a gap's stored record ({} for a root gap not stored yet)."""
        view = await api.request("GET", "/project")
        for ref in (after, before):
            if _image_of(view, ref) is None:
                raise ToolError(f"unknown cut or key id: {ref}")
        gap = next(
            (g for g in _walk(view["project"]["gaps"]) if g["after"] == after and g["before"] == before), None
        )
        if gap is None:
            if (after, before) not in _pairs(view):
                raise ToolError(f"{after} → {before} is not a gap (not neighbouring cuts, nor a child gap)")
            gap = {}
        return view, gap

    async def uses_intent(plugin_id: str) -> bool:
        """Whether the plugin has the capability `intent`; one the core does not know has not.

        No error for an unknown one: the approval asks the user about it, as the approval check expects.
        """
        try:
            plugin = await api.request("GET", f"/plugins/{quote(plugin_id, safe='')}")
        except CoreRefusal as refusal:
            if refusal.type != "PluginNotFoundError":
                raise
            return False
        return "intent" in plugin["capabilities"]

    async def confirmation(pack_id: str) -> str | None:
        """`CONFIRM_FIRST` when the written pack is not confirmed on this machine, else None.

        The pack is written by now, so a pack that cannot be read is no error: the note in the record
        says what the write left open.
        """
        try:
            plugin = await api.request("GET", f"/plugins/{quote(pack_id, safe='')}")
        except ToolError:
            return None
        return CONFIRM_FIRST if plugin.get("projectTrusted") is False else None

    async def full_run(run_id: str | None) -> dict[str, Any] | None:
        if run_id is None:
            return None
        try:
            run: dict[str, Any] = await api.request("GET", f"/runs/{run_id}")
        except ToolError:
            return None
        return run

    async def settings_schema(plugin_id: str) -> Any:
        """The plugin's settings schema; None, which tells nothing, for one the core does not know."""
        try:
            plugin = await api.request("GET", f"/plugins/{quote(plugin_id, safe='')}")
        except CoreRefusal:
            return None
        return plugin.get("settingsSchema") if isinstance(plugin, dict) else None

    # -------------------------------------------------------------- read

    @server.tool(
        description=(
            "The project: cuts in order (id, name, image path) and active gaps with prompt, "
            "negative prompt, candidates and chosen images."
        )
    )
    async def get_project() -> str:
        return json.dumps(_summary(await api.request("GET", "/project")), ensure_ascii=False)

    @server.tool(
        description=(
            "One gap in detail: prompt, negative prompt, intent, candidates, chosen images, child gaps, "
            f"and its {RECENT_RUNS} most recent runs with run id, plugin, seed and settings. Use it to "
            "repeat or adjust an earlier run. settingsLeftOut lists settings whose values are not shown, "
            "because they are or may hold the name of an environment variable."
        )
    )
    async def get_gap(after: str, before: str) -> str:
        _, gap = await find_gap(after, before)
        out = _gap_summary(gap, after, before)
        recent = []
        schemas: dict[str, Any] = {}
        for run in gap.get("runs", [])[-RECENT_RUNS:]:
            run_id = _run_id(run)
            full = await full_run(run_id)
            plugin_id = str(run.get("plugin")).rsplit("@", 1)[0]
            if plugin_id not in schemas:
                schemas[plugin_id] = await settings_schema(plugin_id)
            settings, left_out = _without_key_names(
                schemas[plugin_id], (full or {}).get("settings", run.get("settings", {}))
            )
            recent.append(
                {
                    "run": run_id,
                    "plugin": run.get("plugin"),
                    "seed": run.get("seed"),
                    "settings": settings,
                    **({"settingsLeftOut": left_out} if left_out else {}),
                    "outputs": run.get("outputs", []),
                }
            )
        out["recentRuns"] = recent
        return json.dumps(out, ensure_ascii=False)

    @server.tool(
        description=(
            "Installed plugins, optionally of one role (prompt, generate, segment, ...) or one plugin id. "
            "Each lists its parameters: meaning, type, range (minimum/maximum), choices (enum) and default."
        )
    )
    async def list_plugins(role: str | None = None, plugin_id: str | None = None) -> str:
        if plugin_id is not None:
            return json.dumps([_plugin_info(await api.request("GET", f"/plugins/{plugin_id}"))])
        plugins = (await api.request("GET", "/plugins"))["plugins"]
        out = [_plugin_info(p) for p in plugins if role is None or p["role"] == role]
        return json.dumps(out, ensure_ascii=False)

    @server.tool(
        description=(
            "Compare two runs (run ids from get_gap or get_project) and report what differs: plugin, "
            "seed, prompt and each setting that changed. settingsLeftOut lists changed settings whose values "
            "are not shown, because they are or may hold the name of an environment variable."
        )
    )
    async def compare_runs(run_a: str, run_b: str) -> str:
        a = await api.request("GET", f"/runs/{run_a}")
        b = await api.request("GET", f"/runs/{run_b}")
        out: dict[str, Any] = {"runA": run_a, "runB": run_b}
        for field in ("pluginId", "pluginVersion", "seed"):
            if a.get(field) != b.get(field):
                out[field] = {"a": a.get(field), "b": b.get(field)}
        inputs_a, inputs_b = a.get("input") or {}, b.get("input") or {}
        for name in sorted(set(inputs_a) | set(inputs_b)):
            if name not in ("cut_a", "cut_b") and inputs_a.get(name) != inputs_b.get(name):
                out.setdefault("input", {})[name] = {"a": inputs_a.get(name), "b": inputs_b.get(name)}
        diff = settings_diff(a.get("settings"), b.get("settings"))
        hidden = set()
        for run in (a, b):
            own = {k: v for k, v in diff.items() if k in (run.get("settings") or {})}
            hidden.update(_without_key_names(await settings_schema(str(run.get("pluginId"))), own)[1])
        out["settings"] = {k: {"a": v.before, "b": v.after} for k, v in diff.items() if k not in hidden}
        out["same"] = len(out) == 3 and not diff
        if hidden:
            out["settingsLeftOut"] = sorted(hidden)
        return json.dumps(out, ensure_ascii=False)

    @server.tool(
        description=(
            "Changes made with these tools in this project: tool, request, settings diff. settingsLeftOut "
            "lists settings whose values are not shown, because they are or may hold the name of an "
            "environment variable."
        )
    )
    async def list_changes(limit: int = 20) -> str:
        records = (await api.request("GET", "/assistant/records"))["records"]
        out = []
        schemas: dict[str, Any] = {}
        for record in records[-max(1, limit) :]:
            plugin_id = (record.get("args") or {}).get("plugin")
            if isinstance(plugin_id, str) and plugin_id not in schemas:
                schemas[plugin_id] = await settings_schema(plugin_id)
            out.append(_shown_change(record, schemas[plugin_id] if isinstance(plugin_id, str) else None))
        return json.dumps(out, ensure_ascii=False)

    @server.tool(description="Jobs in the queue: running, queued and finished, with state and progress.")
    async def list_jobs() -> str:
        jobs = (await api.request("GET", "/jobs"))["jobs"]
        out = [
            {k: j.get(k) for k in ("id", "pluginId", "tag", "state", "progress", "message", "error")}
            for j in jobs
        ]
        return json.dumps(out, ensure_ascii=False)

    @server.tool(description="Look at a cut's image (only useful if you can see images).")
    async def view_cut(cut_id: str, width: int = 512) -> Image:
        data = await api.request("GET", f"/img/cut/{cut_id}", params={"w": width})
        return Image(data=data, format="png")

    @server.tool(description="Look at a project image by its path, such as a candidate from get_project.")
    async def view_image(path: str, width: int = 512) -> Image:
        data = await api.request("GET", f"/img/file/{path}", params={"w": width})
        return Image(data=data, format="png")

    # -------------------------------------------------------------- UI

    @server.tool(description="Switch the app's workspace.")
    async def show_workspace(workspace: Literal["arrange", "fill", "timeline"]) -> str:
        await api.request(
            "POST", "/assistant/ui", json={"command": "show_workspace", "args": {"workspace": workspace}}
        )
        return f"showing {workspace}"

    @server.tool(description="Open the Fill workspace on the gap between two neighbouring cuts.")
    async def select_gap(after: str, before: str) -> str:
        await find_gap(after, before)
        await api.request(
            "POST",
            "/assistant/ui",
            json={"command": "select_gap", "args": {"after": after, "before": before}},
        )
        return f"selected gap {after} → {before}"

    @server.tool(description="How the Fill workspace compares a candidate with the two cuts.")
    async def set_compare_mode(mode: Literal["side-by-side", "flip", "onion"]) -> str:
        await api.request(
            "POST", "/assistant/ui", json={"command": "set_compare_mode", "args": {"mode": mode}}
        )
        return f"compare mode {mode}"

    # -------------------------------------------------------------- change (each needs the user's approval)

    @server.tool(
        description=(
            "Import images as cuts: image files (in the given order), a folder (the PNG, JPEG and WebP "
            "images directly in it, in natural name order) or a zip archive. Give exactly one of files, "
            "folder or zip, as absolute paths on this computer. index: where the first new cut goes "
            "(0 = before the first cut; leave it out to add after the last cut). A new project's untouched "
            "blank cut is replaced. The user sees every image path before the import. Returns the new cuts."
        )
    )
    async def import_cuts(
        files: list[str] | None = None,
        folder: str | None = None,
        zip: str | None = None,
        index: int | None = None,
    ) -> str:
        args = import_args(files, folder, zip, index)
        try:
            grant = await api.grant("import_cuts", args)
        except ToolDenied as denied:
            return str(denied)
        result = await api.request("POST", "/cuts/import", grant=grant, json=import_body(args))
        await api.record(grant)
        order = [c["id"] for c in result["project"]["project"]["cuts"]]
        new = [
            {"id": c["id"], "name": c.get("name"), "index": order.index(c["id"])}
            for c in result["cuts"]
            if c["id"] in order
        ]
        answer: dict[str, Any] = {"imported": new, "cutCount": len(order)}
        limit = int(result["project"]["cutSoftLimit"])
        if len(order) > limit:
            answer["warning"] = (
                f"The project has {len(order)} cuts, above the soft limit of {limit}. "
                "Tell the user; suggest splitting the work into several projects."
            )
        return json.dumps(answer, ensure_ascii=False)

    @server.tool(description="Put the cuts in this order. Give every cut id exactly once.")
    async def reorder_cuts(order: list[str]) -> str:
        try:
            grant = await api.grant("reorder_cuts", {"order": order})
        except ToolDenied as denied:
            return str(denied)
        view = await api.request("PUT", "/cuts/order", grant=grant, json={"order": order})
        await api.record(grant)
        return json.dumps([c["id"] for c in view["project"]["cuts"]])

    @server.tool(description="Move some cuts, keeping their order, so the first lands at this index.")
    async def move_cuts(ids: list[str], index: int) -> str:
        try:
            grant = await api.grant("move_cuts", {"ids": ids, "index": index})
        except ToolDenied as denied:
            return str(denied)
        view = await api.request("POST", "/cuts/move", grant=grant, json={"ids": ids, "index": index})
        await api.record(grant)
        return json.dumps([c["id"] for c in view["project"]["cuts"]])

    @server.tool(description="Write the prompt of a gap.")
    async def set_gap_prompt(after: str, before: str, text: str) -> str:
        await find_gap(after, before)
        try:
            grant = await api.grant("set_gap_prompt", {"after": after, "before": before, "text": text})
        except ToolDenied as denied:
            return str(denied)
        await api.request(
            "PUT", f"/gaps/{after}/{before}/prompt", grant=grant, json={"text": text, "by": None}
        )
        await api.record(grant)
        return "saved"

    @server.tool(
        description=(
            "Draft a gap's prompt with a prompt plugin (see list_plugins role=prompt) and save it. This also "
            "replaces the gap's negative prompt when the draft has one; negative_prompt in the answer is the "
            "one saved, or null when the draft had none and the gap kept its own. Nothing is saved when the "
            "gap's prompt or negative prompt was changed after the approval: the answer then has "
            "saved=false and the draft."
        )
    )
    async def draft_gap_prompt(after: str, before: str, plugin_id: str) -> str:
        view, _ = await find_gap(after, before)
        intent = saved_intent(Project.model_validate(view["project"]), after, before)
        # The user approves the job's whole input; the drafted texts, unknown until the job ends, can
        # only be that job's answer (`grants.py`).
        args = {
            "after": after,
            "before": before,
            "plugin": plugin_id,
            "input": {
                "cut_a": _image_of(view, after),
                "cut_b": _image_of(view, before),
                **({"intent": intent} if intent is not None else {}),
            },
        }
        try:
            grant = await api.grant("draft_gap_prompt", args)
        except ToolDenied as denied:
            return str(denied)
        job = await api.request("POST", "/jobs", grant=grant, json=prompt_job(args))
        done = await api.wait_job(job["id"])
        if done["state"] != "succeeded":
            return f"the prompt job {done['state']}: {done.get('error') or ''}"
        prompt = drafted_prompt(done)
        answer = {"prompt": prompt["text"], "by": prompt["by"], "negative_prompt": prompt.get("negative")}
        try:
            await api.request("PUT", f"/gaps/{after}/{before}/prompt", grant=grant, json=prompt)
        except CoreRefusal as refusal:
            if refusal.type != OUTDATED:
                raise
            reason = (
                "The gap's prompt or negative prompt was changed after the approval, so neither text "
                "was saved and this approval has ended. Do not save the draft yourself; show it to the user "
                "and ask what to do."
            )
            return json.dumps({"saved": False, "reason": reason, **answer}, ensure_ascii=False)
        await api.record(grant)
        return json.dumps(answer, ensure_ascii=False)

    @server.tool(
        description=(
            "Generate candidate images for a gap with a generate plugin (see list_plugins "
            "role=generate), using the gap's saved prompt, negative prompt and intent (get_gap shows them) "
            "and its place on the timeline, as Generate in the app does; no argument changes them. A plugin "
            "without the capability intent gets the intent's text at the end of the prompt. Where a workflow "
            "pack also has a negative prompt among its own settings, the saved one is used unless it is "
            "empty. Waits until the job finishes and returns the candidate paths. settingsLeftOut lists "
            "changed settings whose values are not shown, because they are or may hold the name of an "
            "environment variable."
        )
    )
    async def generate_candidates(
        after: str,
        before: str,
        plugin_id: str,
        count: int = 4,
        seed: int | None = None,
        settings: dict[str, Any] | None = None,
    ) -> str:
        view, _ = await find_gap(after, before)
        # The user approves the whole job input: what Generate in Fill sends for the gap.
        args = {
            "after": after,
            "before": before,
            "plugin": plugin_id,
            "seed": seed,
            "settings": settings or {},
            "input": generation_input(
                Project.model_validate(view["project"]),
                after,
                before,
                uses_intent=await uses_intent(plugin_id),
                count=max(1, min(16, count)),
            ),
        }
        try:
            grant = await api.grant("generate_candidates", args)
        except ToolDenied as denied:
            return str(denied)
        job = await api.request("POST", "/jobs", grant=grant, json=generate_job(args))
        done = await api.wait_job(job["id"])
        if done["state"] != "succeeded":
            return f"the generate job {done['state']}: {done.get('error') or ''}"
        # The core compares the run with the gap's last run of this plugin (or the plugin's defaults).
        record = await api.record(grant)
        changed, left_out = _without_key_names(await settings_schema(plugin_id), record["settingsDiff"])
        return json.dumps(
            {
                "run": done["id"],
                "seed": done["seed"],
                "candidates": done["outputs"],
                "changedSettings": {
                    k: {"from": v.get("before"), "to": v.get("after")} for k, v in changed.items()
                },
                **({"settingsLeftOut": left_out} if left_out else {}),
                "comparedWith": record["baseRun"] or "plugin defaults",
            },
            ensure_ascii=False,
        )

    @server.tool(description="Set the gap's chosen candidates, in playback order (paths from get_project).")
    async def choose_candidates(after: str, before: str, paths: list[str]) -> str:
        await find_gap(after, before)
        try:
            grant = await api.grant("choose_candidates", {"after": after, "before": before, "paths": paths})
        except ToolDenied as denied:
            return str(denied)
        await api.request("PUT", f"/gaps/{after}/{before}/chosen", grant=grant, json={"chosen": paths})
        await api.record(grant)
        return "saved"

    async def split(
        tool: str, after: str, before: str, path: str, time_frames: int | None, choose: bool
    ) -> str:
        _, gap = await find_gap(after, before)
        if gap.get("children"):
            raise ToolError(f"gap {after} → {before} is already split; select a child gap")
        chosen = list(gap.get("chosen", []))
        if path not in chosen and not choose:
            raise ToolError(f"{path} is not chosen for {after} → {before}; choose it or use subdivide_gap")
        args: dict[str, Any] = {"after": after, "before": before, "path": path, "time_frames": time_frames}
        if choose:
            # The user sees the gap's whole chosen list as it will be (`grants.py` binds it exactly).
            args["chosen"] = chosen if path in chosen else [*chosen, path]
        try:
            grant = await api.grant(tool, args)
        except ToolDenied as denied:
            return str(denied)
        body = {"path": path, "timeFrames": time_frames}
        view = await api.request("POST", f"/gaps/{after}/{before}/keys", grant=grant, json=body)
        record = await api.record(grant)
        key = next(k for k in view["project"]["keys"] if k["id"] == record["keys"][0])
        return json.dumps(
            {
                "key": key["id"],
                "timeFrames": key.get("timeFrames", time_frames),
                "childGaps": [{"after": after, "before": key["id"]}, {"after": key["id"], "before": before}],
            }
        )

    @server.tool(
        description=(
            "Accept a chosen candidate of an unsplit gap as a key at time_frames (or the middle of the "
            "gap when omitted). The gap splits into two child gaps (after → key, key → before). "
            "The candidate must already be chosen."
        )
    )
    async def accept_as_key(after: str, before: str, path: str, time_frames: int | None = None) -> str:
        return await split("accept_as_key", after, before, path, time_frames, choose=False)

    @server.tool(
        description=(
            "Subdivide an unsplit gap at a candidate: choose the candidate (if not chosen yet) and "
            "accept it as a key at time_frames (or the middle of the gap when omitted), so the gap "
            "splits into two child gaps that can be filled next (coarse to fine). Returns the new key "
            "and child gaps."
        )
    )
    async def subdivide_gap(after: str, before: str, path: str, time_frames: int | None = None) -> str:
        return await split("subdivide_gap", after, before, path, time_frames, choose=True)

    @server.tool(description="Move an accepted key in time: its offset inside its parent gap, in frames.")
    async def set_key_time(key_id: str, time_frames: int) -> str:
        args = {"key_id": key_id, "time_frames": time_frames}
        try:
            grant = await api.grant("set_key_time", args)
        except ToolDenied as denied:
            return str(denied)
        view = await api.request("PUT", f"/keys/{key_id}/time", grant=grant, json={"timeFrames": time_frames})
        key = next(k for k in view["project"]["keys"] if k["id"] == key_id)
        await api.record(grant)
        return json.dumps({"key": key_id, "timeFrames": key.get("timeFrames", time_frames)})

    @server.tool(
        description=(
            "Store what the author wants in a gap: a description, timed steps (at = 0..1 inside the gap, "
            "optionally linked to an accepted key of this gap), camera work, things to keep and things to "
            "avoid. Replaces the gap's whole intent; read it first with get_gap and keep what the user did "
            "not ask to change. Generate and prompt tools pass it to plugins that use intent."
        )
    )
    async def set_intent(
        after: str,
        before: str,
        description: str = "",
        steps: list[IntentStepArg] | None = None,
        camera: str = "",
        keep: list[str] | None = None,
        avoid: list[str] | None = None,
    ) -> str:
        await find_gap(after, before)
        ordered = sorted(steps or [], key=lambda step: step.at)
        intent: dict[str, Any] = {
            "description": description.strip(),
            "steps": [{"at": step.at, "text": step.text.strip()} for step in ordered],
            "camera": camera.strip(),
            "keep": [t.strip() for t in keep or [] if t.strip()],
            "avoid": [t.strip() for t in avoid or [] if t.strip()],
        }
        key_ids = [step.key_id for step in ordered]
        links = key_ids if any(key_ids) else []
        args = {"after": after, "before": before, "intent": intent, "key_ids": links}
        try:
            grant = await api.grant("set_intent", args)
        except ToolDenied as denied:
            return str(denied)
        view = await api.request(
            "PUT", f"/gaps/{after}/{before}/intent", grant=grant, json={"intent": intent, "keyIds": links}
        )
        saved = next(
            g for g in _walk(view["project"]["gaps"]) if g["after"] == after and g["before"] == before
        )
        record = await api.record(grant)
        return json.dumps(
            {
                "intent": saved.get("intent"),
                "keyIds": saved.get("intentKeyIds", []),
                "changed": sorted(record["settingsDiff"]),
            },
            ensure_ascii=False,
        )

    # -------------------------------------------------------------- workflow editing

    @server.tool(
        description=(
            "Read a workflow-editable plugin's active workflow graph, mapping, hashes, origin and "
            "project-local revision history (read-only)."
        )
    )
    async def read_workflow_pack(plugin_id: str) -> str:
        pack = await api.request("GET", f"/plugins/{plugin_id}/workflow")
        return json.dumps(pack, ensure_ascii=False)

    @server.tool(
        description=(
            "Search available workflow nodes for a workflow-editable plugin (filtered and paginated so "
            "the full catalog never overflows context). Pass include_choices_for to list installed model "
            "or combo choices for specific node classes (read-only)."
        )
    )
    async def list_workflow_nodes(
        plugin_id: str,
        query: str = "",
        category: str = "",
        input_type: str = "",
        output_type: str = "",
        tiers: list[str] | None = None,
        offset: int = 0,
        limit: int = 20,
        include_choices_for: list[str] | None = None,
    ) -> str:
        params: list[tuple[str, str]] = [
            ("query", query),
            ("category", category),
            ("input_type", input_type),
            ("output_type", output_type),
            ("offset", str(offset)),
            ("limit", str(limit)),
        ]
        for t in tiers or []:
            params.append(("tier", t))
        for cls in include_choices_for or []:
            params.append(("include_choices_for", cls))
        page = await api.request("GET", f"/plugins/{plugin_id}/workflow/nodes", params=params)
        return json.dumps(page, ensure_ascii=False)

    @server.tool(
        description=(
            "Validate a candidate workflow edit (or a new pack with new_pack=true) against static and "
            "live server checks, compute the plain-language diff, and stage it in memory without writing "
            "to disk (read-only). When ok=true, returns proposalId, workflowHash and mappingHash to pass "
            "to apply_workflow_edit or create_workflow_pack."
        )
    )
    async def validate_workflow_edit(
        plugin_id: str,
        workflow: dict[str, Any] | None = None,
        mapping: dict[str, Any] | None = None,
        ops: list[dict[str, Any]] | None = None,
        new_pack: bool = False,
    ) -> str:
        body: dict[str, Any] = {"newPack": new_pack}
        if workflow is not None:
            body["workflow"] = workflow
        if mapping is not None:
            body["mapping"] = mapping
        if ops is not None:
            body["ops"] = ops
        staged = await api.request("POST", f"/plugins/{plugin_id}/workflow/validate", json=body)
        return json.dumps(staged, ensure_ascii=False)

    @server.tool(
        description=(
            "Apply a previously validated and staged workflow edit as a project-local revision. "
            "Requires the proposal_id, workflow_hash and mapping_hash returned by validate_workflow_edit. "
            "Waits for the user's approval and records before/after hashes and revision. When the answer "
            "has a confirmation text, the user has to confirm the pack in the app before it runs."
        )
    )
    async def apply_workflow_edit(
        plugin_id: str,
        proposal_id: str,
        workflow_hash: str,
        mapping_hash: str,
        note: str = "",
    ) -> str:
        args: dict[str, Any] = {
            "plugin_id": plugin_id,
            "proposal_id": proposal_id,
            "workflow_hash": workflow_hash,
            "mapping_hash": mapping_hash,
            "note": note,
        }
        try:
            grant = await api.grant("apply_workflow_edit", args)
        except ToolDenied as denied:
            return str(denied)
        written = await api.request(
            "POST",
            f"/plugins/{plugin_id}/workflow/apply",
            grant=grant,
            json=apply_workflow_body(args),
        )
        record = await api.record(grant)
        return json.dumps(
            {
                "pluginId": written["pluginId"],
                "revision": written.get("revision"),
                "beforeWorkflowHash": record.get("beforeWorkflowHash"),
                "afterWorkflowHash": record.get("afterWorkflowHash"),
                "beforeMappingHash": record.get("beforeMappingHash"),
                "afterMappingHash": record.get("afterMappingHash"),
                "diff": record.get("workflowDiff", []),
                "confirmation": await confirmation(written["pluginId"]),
            },
            ensure_ascii=False,
        )

    @server.tool(
        description=(
            "Create a new project-local workflow pack from a previously validated and staged proposal "
            "(validated with new_pack=true). Waits for the user's approval. When the answer has a "
            "confirmation text, the user has to confirm the pack in the app before it runs."
        )
    )
    async def create_workflow_pack(
        pack_id: str,
        role: str,
        proposal_id: str,
        workflow_hash: str,
        mapping_hash: str,
        base_plugin_id: str | None = None,
        provider_plugin_id: str | None = None,
        note: str = "",
    ) -> str:
        args: dict[str, Any] = {
            "pack_id": pack_id,
            "role": role,
            "proposal_id": proposal_id,
            "workflow_hash": workflow_hash,
            "mapping_hash": mapping_hash,
            # Some agents send an empty text for "none".
            "base_plugin_id": base_plugin_id or None,
            "provider_plugin_id": provider_plugin_id or None,
            "note": note,
        }
        try:
            grant = await api.grant("create_workflow_pack", args)
        except ToolDenied as denied:
            return str(denied)
        written = await api.request(
            "POST",
            "/workflows",
            grant=grant,
            json=create_workflow_body(args),
        )
        record = await api.record(grant)
        return json.dumps(
            {
                "pluginId": written["pluginId"],
                "revision": written.get("revision"),
                "afterWorkflowHash": record.get("afterWorkflowHash"),
                "afterMappingHash": record.get("afterMappingHash"),
                "diff": record.get("workflowDiff", []),
                "confirmation": await confirmation(written["pluginId"]),
            },
            ensure_ascii=False,
        )

    @server.tool(
        description=(
            "Revert a project-local workflow pack to an earlier revision_id, or omit revision_id to "
            "deactivate the project-local override and fall back to the base pack. Snapshots stay "
            "intact for historical runs. Waits for the user's approval."
        )
    )
    async def revert_workflow_pack(
        plugin_id: str,
        revision_id: str | None = None,
    ) -> str:
        args: dict[str, Any] = {"plugin_id": plugin_id, "revision_id": revision_id or None}
        try:
            grant = await api.grant("revert_workflow_pack", args)
        except ToolDenied as denied:
            return str(denied)
        written = await api.request(
            "POST",
            f"/plugins/{plugin_id}/workflow/revert",
            grant=grant,
            json=revert_workflow_body(args),
        )
        record = await api.record(grant)
        return json.dumps(
            {
                "pluginId": written["pluginId"],
                "revision": written.get("revision"),
                "deactivated": written.get("deactivated", False),
                "beforeWorkflowHash": record.get("beforeWorkflowHash"),
                "afterWorkflowHash": record.get("afterWorkflowHash"),
                "diff": record.get("workflowDiff", []),
                "confirmation": await confirmation(written["pluginId"]),
            },
            ensure_ascii=False,
        )

    return server


def main() -> None:
    """Start the MCP server with the endpoint and assistant token supplied by the core."""
    base_url = os.environ.get("KOMADIRECTOR_URL")
    token = os.environ.get("KOMADIRECTOR_ASSISTANT_TOKEN")
    if not base_url or not token:
        raise SystemExit(
            "KOMADIRECTOR_URL and KOMADIRECTOR_ASSISTANT_TOKEN must be set (the app passes them to the agent)"
        )
    server = build_server(CoreApi(base_url, token))
    asyncio.run(server.run_stdio_async())
