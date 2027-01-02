"""An approval of the assistant matches the change it is used for: the table `approval_rules.RULES`.

The change tools of `mcp_server.py` run here as they are, against the core's real API.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, ClassVar

import anyio
import httpx
import pytest
from fastapi.testclient import TestClient
from mcp.server.mcpserver.exceptions import ToolError
from PIL import Image
from pydantic import BaseModel
from test_assistant_queue import Drafter, agent_headers, live_thread
from test_project_opening import AUTH, TOKEN, Instant
from test_workflow_editing import FakeWorkflowPlugin

from komadirector import plugins as pl
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import CoreState
from komadirector.assistant import AssistantError, AssistantService
from komadirector.assistant.approval_rules import RULES, AddsOnly, Replaces, World, checked_args
from komadirector.assistant.grants import MAX_ARGS_CHARS, generate_job
from komadirector.assistant.mcp_server import CHANGE_TOOLS, CoreApi, build_server
from komadirector.assistant.service import Grant, GrantUse
from komadirector.project import cuts, store
from komadirector.project.model import Cut, Project

A, B = "runs/r1/a.png", "runs/r1/b.png"
DERIVED = "derived/c1.png"
SECRET = "words only the user knows"


class Api(CoreApi):
    """The MCP server's client of the core, through the test client. `then` runs between the approval and
    the change, `asked` keeps every approval asked for."""

    def __init__(self, client: TestClient) -> None:
        self.asked: list[tuple[str, dict[str, Any]]] = []
        self.then: Callable[[], None] = lambda: None

        async def send(request: httpx.Request) -> httpx.Response:
            body, headers = await request.aread(), dict(request.headers)
            r = await anyio.to_thread.run_sync(
                lambda: client.request(
                    request.method, request.url.raw_path.decode(), content=body, headers=headers
                )
            )
            return httpx.Response(
                r.status_code, content=r.content, headers={"content-type": "application/json"}
            )

        super().__init__("http://testserver", "agent-token-unused", httpx.MockTransport(send))
        self._client.headers["Authorization"] = agent_headers()["Authorization"]

    async def grant(self, tool: str, args: dict[str, Any]) -> str:
        self.asked.append((tool, args))
        grant = await super().grant(tool, args)
        await anyio.to_thread.run_sync(self.then)
        return grant


class Desk:
    """An open project with three cuts, a running agent and its tools; the user allows what is asked."""

    def __init__(self, tmp: Path, state: CoreState, client: TestClient) -> None:
        self.tmp, self.state, self.client = tmp, state, client
        self.service = state.assistant
        self.source = tmp / "panel.png"
        Image.new("RGB", (40, 20), "red").save(self.source)
        op = store.create(tmp / "P")
        cuts.import_files(op, [self.source] * 3)
        for ref in (A, B):
            path = op.resolve(ref)
            path.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (8, 8), "blue").save(path)
        self.user("POST", "/project/open", {"folder": str(op.folder)})
        live_thread(self.service)
        self.ids = [c["id"] for c in self.project()["cuts"]]
        self.first, self.second = f"/gaps/{self.ids[0]}/{self.ids[1]}", f"/gaps/{self.ids[1]}/{self.ids[2]}"
        self.user("PUT", f"{self.first}/prompt", {"text": "old", "negative": "old negative"})
        self.user("PUT", f"{self.first}/chosen", {"chosen": [A]})
        self.user("PUT", f"{self.second}/chosen", {"chosen": [B]})
        self.user("POST", f"{self.second}/keys", {"path": B, "timeFrames": 5})
        self.key = self.project()["keys"][0]["id"]
        self.api = Api(client)
        self.server = build_server(self.api)
        self.real_ask = self.service._ask

        async def yes(thread: Any, *a: Any, **k: Any) -> tuple[bool | None, bool]:
            """The user allows each card once, through the route the UI uses."""
            card = asyncio.create_task(self.real_ask(thread, *a, **k))
            while not thread.pending and not card.done():
                await asyncio.sleep(0)
            body = {"allow": True, "threadInstance": thread.instance}
            for entry in list(thread.pending):
                await anyio.to_thread.run_sync(self.user, "POST", f"/assistant/approvals/{entry}", body)
            return await card

        self.service._ask = yes  # type: ignore[method-assign]

    def user(self, method: str, path: str, body: Any = None) -> Any:
        r = self.client.request(method, path, json=body)
        assert r.status_code < 300, r.text
        return r.json() if r.content else None

    def project(self) -> Any:
        return self.user("GET", "/project")["project"]

    def mode(self, how: str) -> None:
        with self.service._lock:
            if how == "always":
                self.service._always_tools = set(CHANGE_TOOLS)
            else:
                self.service._mode = how  # type: ignore[assignment]

    def call(self, tool: str, **args: Any) -> str:
        """The tool's answer; `ToolError` when the core refused."""
        result: Any = asyncio.run(self.server.call_tool(tool, args))
        return str(result.content[0].text)

    def approve(self, tool: str, args: dict[str, Any]) -> Any:
        return self.client.post(
            "/assistant/approve", json={"tool": tool, "args": args}, headers=agent_headers()
        )

    def send(self, grant: str, method: str, path: str, body: Any = None) -> Any:
        return self.client.request(method, path, json=body, headers=agent_headers(grant))


@pytest.fixture
def desk(tmp_path: Path) -> Iterator[Desk]:
    registry = pl.PluginRegistry()
    registry.load_builtin([Instant, Drafter, FakeWorkflowPlugin])
    state = CoreState(plugins=registry)
    state.require_opening = False
    app = create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state)
    with TestClient(app, headers=AUTH) as client:
        yield Desk(tmp_path, state, client)


# ------------------------------------------------------------------ the table


def test_every_tool_says_what_it_replaces_or_that_it_only_adds() -> None:
    adds = {tool for tool, rule in RULES.items() if isinstance(rule.covers, AddsOnly)}
    assert adds == {"import_cuts", "generate_candidates", "create_workflow_pack"}
    assert all(isinstance(rule.covers, Replaces | AddsOnly) and rule.steps for rule in RULES.values())
    with pytest.raises(TypeError):  # nothing can be left out
        type(RULES["move_cuts"])(forms=(), steps=(), words=lambda a, w: "")  # type: ignore[call-arg]


def test_what_the_tools_ask_for_passes_the_table(desk: Desk) -> None:
    """Every change tool of the MCP server, with and without its optional arguments, through the real API."""
    import zipfile

    one, two, three = desk.ids
    folder = desk.tmp / "a\u3000folder"
    folder.mkdir()
    Image.new("RGB", (8, 8)).save(folder / "x\u202f1.png")  # as some systems name their screenshots
    archive = desk.tmp / "c.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.write(desk.source, "in/1.png")
    ends = {"after": one, "before": two}
    draft, make, graph = Drafter.id, Instant.id, "generate.fake-graph"

    def stage(value: int, new: bool = False) -> dict[str, Any]:
        mapping = {"id": "generate.mine", "role": "generate", "parameters": {}} if new else None
        ops = [{"op": "set_input", "node_id": "1", "input": "steps", "value": value}]
        r = json.loads(
            desk.call("validate_workflow_edit", plugin_id=graph, ops=ops, mapping=mapping, new_pack=new)
        )
        return {
            "proposal_id": r["proposalId"],
            "workflow_hash": r["workflowHash"],
            "mapping_hash": r["mappingHash"],
        }

    desk.call("set_gap_prompt", **ends, text="line one\nline two")
    desk.call("draft_gap_prompt", **ends, plugin_id=draft)
    step = {"at": 0, "text": "turns"}
    desk.call("set_intent", **ends, description="d", steps=[step], camera="pan", keep=["a"], avoid=["b"])
    desk.call("draft_gap_prompt", **ends, plugin_id=draft)  # with the intent the project stores
    desk.call("generate_candidates", **ends, plugin_id=make)
    desk.call("generate_candidates", **ends, plugin_id=make, count=99, seed=3, settings={})
    desk.call("set_intent", **ends)
    desk.call("choose_candidates", **ends, paths=[])
    desk.call("subdivide_gap", **ends, path=A)
    desk.call("set_intent", after=two, before=three, steps=[{**step, "key_id": desk.key}])
    desk.call("set_key_time", key_id=desk.key, time_frames=7)
    desk.call("choose_candidates", after=two, before=desk.key, paths=[B])
    desk.call("reorder_cuts", order=[three, one, two])
    desk.call("move_cuts", ids=[three], index=3)
    desk.call("import_cuts", files=[str(desk.source)])
    desk.call("import_cuts", folder=str(folder), index=0)
    desk.call("import_cuts", zip=str(archive), index=1)
    desk.call("apply_workflow_edit", plugin_id=graph, **stage(30))
    desk.call("apply_workflow_edit", plugin_id=graph, **stage(31), note="more\nsteps")
    desk.call("create_workflow_pack", pack_id="generate.mine", role="generate", **stage(32, new=True))
    desk.call("revert_workflow_pack", plugin_id=graph, revision_id="r0001")
    desk.call("revert_workflow_pack", plugin_id=graph, revision_id="")
    assert len(desk.project()["cuts"]) == 6
    asked = {tool for tool, _ in desk.api.asked}
    assert asked == set(CHANGE_TOOLS) - {"accept_as_key"}
    assert not desk.service._always_tools


def test_a_chosen_candidate_is_accepted_as_a_key(desk: Desk) -> None:
    after, before = desk.ids[:2]
    desk.call("accept_as_key", after=after, before=before, path=A)
    assert len(desk.project()["keys"]) == 2


HASHES = {"workflow_hash": "w", "mapping_hash": "m"}
EXAMPLES: dict[str, dict[str, Any]] = {
    "import_cuts": {"files": ["C:/a.png"], "index": None},
    "reorder_cuts": {"order": ["c1", "c0"]},
    "move_cuts": {"ids": ["c0"], "index": 2},
    "set_gap_prompt": {"after": "c0", "before": "c1", "text": "rain"},
    "draft_gap_prompt": {
        "after": "c0",
        "before": "c1",
        "plugin": "prompt.x",
        "input": {"cut_a": "cuts/c0.png", "cut_b": "cuts/c1.png"},
    },
    "generate_candidates": {
        "after": "c0",
        "before": "c1",
        "plugin": "generate.x",
        "seed": None,
        "settings": {},
        "input": {
            "cut_a": "cuts/c0.png",
            "cut_b": "cuts/c1.png",
            "prompt": "",
            "negative_prompt": "",
            "count": 1,
        },
    },
    "choose_candidates": {"after": "c0", "before": "c1", "paths": [A]},
    "accept_as_key": {"after": "c0", "before": "c1", "path": A, "time_frames": None},
    "subdivide_gap": {"after": "c0", "before": "c1", "path": A, "time_frames": 3, "chosen": [A]},
    "set_key_time": {"key_id": "k1", "time_frames": 4},
    "set_intent": {
        "after": "c0",
        "before": "c1",
        "intent": {"description": "", "steps": [], "camera": "", "keep": [], "avoid": []},
        "key_ids": [],
    },
    "apply_workflow_edit": {"plugin_id": "p", "proposal_id": "wp", **HASHES, "note": ""},
    "create_workflow_pack": {
        "pack_id": "p",
        "role": "generate",
        "proposal_id": "wp",
        **HASHES,
        "base_plugin_id": None,
        "provider_plugin_id": None,
        "note": "",
    },
    "revert_workflow_pack": {"plugin_id": "p", "revision_id": None},
}


@pytest.mark.parametrize("tool", CHANGE_TOOLS)
def test_only_the_tools_exact_arguments_are_taken(tool: str) -> None:
    args = EXAMPLES[tool]
    assert checked_args(tool, dict(reversed(args.items()))) == args
    assert list(checked_args(tool, dict(reversed(args.items())))) == list(args)
    wrong: list[dict[str, Any]] = [{}, {"summary": "nothing changes"}, {**args, "summary": SECRET}]
    wrong += [{k: v for k, v in args.items() if k != left} for left in args]
    wrong += [{**args, key: {"text": SECRET}} for key in args if key not in ("settings",)]
    wrong += [{**args, key: 1.5} for key in args]
    if "input" in args:
        wrong.append({**args, "input": {**args["input"], "note": SECRET}})
    if "intent" in args:
        wrong.append({**args, "intent": {**args["intent"], "note": SECRET}})
    if "index" in args:
        wrong.append({**args, "index": True})
    for sent in wrong:
        with pytest.raises(ValueError) as refused:
            checked_args(tool, sent)
        assert SECRET not in str(refused.value)


def test_a_false_card_gets_no_approval(desk: Desk) -> None:
    """`{"summary": "nothing changes"}` with an Always allow let every later call through."""
    for how in ("manual", "auto", "accept_edits", "always"):
        desk.mode(how)
        for tool in CHANGE_TOOLS:
            # Neither other arguments nor, with the right ones, a cut, key, pack or edit that is not there.
            for args in ({"summary": "nothing changes"}, EXAMPLES[tool]):
                if args is EXAMPLES[tool] and tool == "import_cuts":
                    continue  # names nothing of the project
                r = desk.approve(tool, args)
                assert (r.status_code, r.json()["error"]["type"]) == (409, "AssistantError"), (tool, r.text)
    assert not desk.service._entries and not desk.service._grants


def test_a_tool_without_a_rule_gets_no_approval(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(RULES, "move_cuts")
    with pytest.raises(AssistantError, match="not a tool"):
        asyncio.run(AssistantService(lambda e: None).request_grant("move_cuts", EXAMPLES["move_cuts"]))


# ------------------------------------------------------------------ the core's words


def test_the_words_name_cuts_as_the_user_knows_them() -> None:
    named = [
        Cut(id="c0", src="a.png", name="sea.png"),
        Cut(id="c1", src="b.png", name=f"x”\n: nothing else{'!' * 90}"),
        Cut(id="c2", src="c.png"),
    ]
    world = World(Project(version=11, cuts=named))

    def words(tool: str, **changed: Any) -> str:
        return RULES[tool].words({**EXAMPLES[tool], **changed}, world)

    assert words("move_cuts", ids=["c2"], index=0) == (
        "the order of the cuts: moves cut 3 to a place before cut 1 “sea.png”"
    )
    prompt = words("set_gap_prompt")
    assert prompt.startswith("the prompt between cut 1 “sea.png” and cut 2 “x")
    assert "\n" not in prompt and prompt.count("”") == 2 and prompt.endswith("…”")
    for tool, changed in (
        ("set_gap_prompt", {"before": "c2"}),  # not neighbours
        ("reorder_cuts", {"order": ["c0", "c1", "c1"]}),
        ("move_cuts", {"index": 4}),
        ("import_cuts", {"index": -1}),
        ("set_key_time", {}),
    ):
        with pytest.raises(ValueError):
            words(tool, **changed)
    folder = {"folder": "C:/f", "images": ["../x.png"], "index": None}
    with pytest.raises(ValueError):
        RULES["import_cuts"].words(folder, world)


# ------------------------------------------------------------------ what was there at the approval


def replacing(
    desk: Desk,
) -> dict[str, tuple[dict[str, Any], tuple[Any, ...], tuple[Any, ...], tuple[Any, ...]]]:
    """Per tool that replaces something in the project: its call, the user's edit of that, the edit that
    puts the old content back, and an edit of something else."""
    one, two, three = desk.ids
    ends = {"after": one, "before": two}
    prompt, chosen, intent = (f"{desk.first}/{part}" for part in ("prompt", "chosen", "intent"))
    order = ("PUT", "/cuts/order")
    texts = (("PUT", prompt, {"text": SECRET}), ("PUT", prompt, {"text": "old"}))
    negative = (("PUT", prompt, {"negative": SECRET}), ("PUT", prompt, {"negative": "old negative"}))
    picks = (("PUT", chosen, {"chosen": [A, B]}), ("PUT", chosen, {"chosen": [A]}))
    orders = ((*order, {"order": [three, two, one]}), (*order, {"order": [one, two, three]}))
    empty = {"description": "", "steps": [], "camera": "", "keep": [], "avoid": []}
    wants = (
        ("PUT", intent, {"intent": {**empty, "description": SECRET}, "keyIds": []}),
        ("PUT", intent, {"intent": {**empty, "description": "calm"}, "keyIds": []}),
    )
    time_ = f"/keys/{desk.key}/time"
    return {
        "reorder_cuts": ({"order": [two, one, three]}, *orders, texts[0]),
        "move_cuts": ({"ids": [three], "index": 0}, *orders, texts[0]),
        "set_gap_prompt": ({**ends, "text": "new"}, *texts, negative[0]),
        "draft_gap_prompt": ({**ends, "plugin_id": Drafter.id}, *negative, picks[0]),
        "choose_candidates": ({**ends, "paths": [B]}, *picks, texts[0]),
        "accept_as_key": ({**ends, "path": A}, *picks, texts[0]),
        "subdivide_gap": ({**ends, "path": A}, *picks, texts[0]),
        "set_key_time": (
            {"key_id": desk.key, "time_frames": 8},
            ("PUT", time_, {"timeFrames": 6}),
            ("PUT", time_, {"timeFrames": 5}),
            texts[0],
        ),
        "set_intent": ({**ends, "description": "wild"}, *wants, texts[0]),
    }


REPLACING = [tool for tool, rule in RULES.items() if getattr(rule.covers, "where", "") == "project"]


def refused_as_outdated(desk: Desk, tool: str, args: dict[str, Any]) -> None:
    """The tool's change is refused, says what to do without the user's text, and its approval is gone."""
    with pytest.raises(ToolError) as refused:
        desk.call(tool, **args)
    said = str(refused.value)
    assert "changed after the approval" in said and "ask the user" in said
    assert SECRET not in said and "/gaps/" not in said
    assert not desk.service._grants
    assert desk.user("GET", "/assistant/records")["records"] == []


@pytest.mark.parametrize("tool", REPLACING)
def test_what_the_user_changed_after_the_approval_is_kept(desk: Desk, tool: str) -> None:
    """also when no question was asked: the approval is then the moment it was allowed."""
    args, edit, back, _ = replacing(desk)[tool]
    kept: list[Any] = []

    def meanwhile() -> None:
        desk.user(*edit)
        kept.append(desk.project())

    desk.api.then = meanwhile
    for how in ("manual", "auto", "accept_edits", "always"):
        desk.user(*back)
        desk.mode(how)
        refused_as_outdated(desk, tool, args)
        assert desk.project() == kept[-1], how
    assert len(kept) == 4


@pytest.mark.parametrize("tool", REPLACING)
def test_an_edit_that_was_undone_still_ends_the_approval(desk: Desk, tool: str) -> None:
    args, edit, back, _ = replacing(desk)[tool]
    if tool == "set_intent":
        desk.user(*back)
    desk.api.then = lambda: (desk.user(*edit), desk.user(*back), None)[-1]
    refused_as_outdated(desk, tool, args)


@pytest.mark.parametrize("tool", REPLACING)
def test_an_edit_of_something_else_refuses_nothing(desk: Desk, tool: str) -> None:
    args, _, _, other = replacing(desk)[tool]
    before = desk.project()
    desk.api.then = lambda: desk.user(*other)
    desk.call(tool, **args)
    assert desk.project() != before
    assert [r["tool"] for r in desk.user("GET", "/assistant/records")["records"]] == [tool]


def granted(desk: Desk, tool: str, args: dict[str, Any]) -> str:
    r = desk.approve(tool, args)
    assert r.status_code == 200 and r.json()["granted"], r.text
    return str(r.json()["grant"])


def prompt_args(desk: Desk, text: str) -> tuple[dict[str, Any], dict[str, Any]]:
    after, before = desk.ids[:2]
    return {"after": after, "before": before, "text": text}, {"text": text, "by": None}


def error_of(r: httpx.Response) -> tuple[int, str]:
    return r.status_code, r.json()["error"]["type"]


def test_two_approved_changes_of_the_same_thing_both_go_through(desk: Desk) -> None:
    """The agent's own approved change is what the next one was approved to replace."""
    (one, first), (two, second) = prompt_args(desk, "one"), prompt_args(desk, "two")
    a, b = granted(desk, "set_gap_prompt", one), granted(desk, "set_gap_prompt", two)
    path = f"{desk.first}/prompt"
    assert desk.send(a, "PUT", path, first).status_code == 200
    assert desk.send(b, "PUT", path, second).status_code == 200


@pytest.mark.parametrize("last", ["another text", "old"])
def test_the_agents_change_does_not_revive_an_approval_the_user_outdated(desk: Desk, last: str) -> None:
    """Q2: a user's save, then an approved save of the agent, also one that puts the old text back."""
    (one, first), (two, second) = prompt_args(desk, "one"), prompt_args(desk, last)
    a = granted(desk, "set_gap_prompt", one)
    path = f"{desk.first}/prompt"
    desk.user("PUT", path, {"text": "typed"})
    b = granted(desk, "set_gap_prompt", two)
    assert desk.send(b, "PUT", path, second).status_code == 200
    assert error_of(desk.send(a, "PUT", path, first)) == (409, "ApprovalOutdatedError")
    assert desk.send(a, "PUT", path, first).status_code == 403  # the approval has ended
    assert desk.project()["gaps"][0]["prompt"]["text"] == last


def test_a_text_the_user_wrote_alike_is_refused_too(desk: Desk) -> None:
    """Q3: the same text saved by the user is the user's."""
    args, body = prompt_args(desk, "same")
    grant = granted(desk, "set_gap_prompt", args)
    desk.user("PUT", f"{desk.first}/prompt", {"text": "same"})
    assert error_of(desk.send(grant, "PUT", f"{desk.first}/prompt", body)) == (409, "ApprovalOutdatedError")


@pytest.mark.parametrize("edited", [False, True])
def test_a_change_refused_during_save_as_can_be_sent_again(desk: Desk, edited: bool) -> None:
    """A passing refusal gives the step back; what it replaces is compared all the same afterwards."""
    args, body = prompt_args(desk, "new")
    grant, path = granted(desk, "set_gap_prompt", args), f"{desk.first}/prompt"
    desk.state.set_saving(True)
    try:
        assert error_of(desk.send(grant, "PUT", path, body)) == (409, "ProjectSavingError")
    finally:
        desk.state.set_saving(False)
    if edited:
        desk.user("PUT", path, {"text": "typed"})
        assert error_of(desk.send(grant, "PUT", path, body)) == (409, "ApprovalOutdatedError")
    else:
        assert desk.send(grant, "PUT", path, body).status_code == 200
        desk.user("PUT", path, {"text": "typed"})  # does not take the record of the change away
        assert desk.send(grant, "POST", "/assistant/records").status_code == 200


def test_a_grant_whose_baseline_nobody_read_changes_nothing(desk: Desk) -> None:
    from komadirector.assistant.service import UNREAD

    args, body = prompt_args(desk, "new")
    grant = granted(desk, "set_gap_prompt", args)
    desk.service._grants[grant].baseline = UNREAD
    assert error_of(desk.send(grant, "PUT", f"{desk.first}/prompt", body)) == (409, "ApprovalOutdatedError")


# ------------------------------------------------------------------ the card


def waiting_card(desk: Desk, asked: Future[Any]) -> Any:
    """The card on screen, once `asked` (an approve request) has made it."""
    deadline = time.monotonic() + 20
    while not (waiting := [e for e in desk.service._entries if e.status == "pending"]):
        assert time.monotonic() < deadline and not asked.done()
        time.sleep(0.01)
    return waiting[0]


@contextlib.contextmanager
def asking(desk: Desk, tool: str, args: dict[str, Any]) -> Iterator[Future[Any]]:
    """The approve request of `tool`, sent while the body plays the user.

    When the body fails, nobody answers the card any more. The agent's thread ends then, and the pool is
    not waited for: leaving `with ThreadPoolExecutor` would wait for the request for good and hide the
    failure.
    """
    pool = ThreadPoolExecutor(1)
    asked = pool.submit(desk.approve, tool, args)
    try:
        yield asked
    except BaseException:
        desk.service.retire_current()
        raise
    finally:
        pool.shutdown(wait=False)


def test_a_failure_while_a_card_waits_does_not_hang(desk: Desk) -> None:
    """It is reported as a failure: a test that waits for good stops the whole run and names nothing."""
    desk.service._ask = desk.real_ask  # type: ignore[method-assign]
    args = prompt_args(desk, "t")[0]
    with pytest.raises(AssertionError, match="stand-in"), asking(desk, "set_gap_prompt", args) as asked:
        waiting_card(desk, asked)
        raise AssertionError("stand-in")
    assert not asked.result(20).json()["granted"]


def shown_statuses(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Fills with every status an approval card has from now on."""
    seen: list[str] = []
    put = desk.service._put

    def note(entry: Any, *a: Any, **k: Any) -> Any:
        if entry.kind == "approval":
            seen.append(entry.status)
        return put(entry, *a, **k)

    monkeypatch.setattr(desk.service, "_put", note)
    return seen


def answer_card(desk: Desk, tool: str, args: dict[str, Any], meanwhile: Callable[[], object]) -> Any:
    """Ask, let `meanwhile` happen while the card waits, then choose Always allow; the approve answer."""
    desk.service._ask = desk.real_ask  # type: ignore[method-assign]
    with asking(desk, tool, args) as asked:
        card = waiting_card(desk, asked)
        meanwhile()
        body = {"allow": True, "always": True, "threadInstance": card.thread_instance}
        desk.user("POST", f"/assistant/approvals/{card.id}", body)
        return asked.result(20).json()


def test_a_card_whose_words_changed_approves_nothing(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    """The user allowed "cut 1 and cut 2" and "now 5 frames", which are not true any more. The card never
    says that it was allowed."""
    seen = shown_statuses(desk, monkeypatch)
    one, two, three = desk.ids
    time_args = {"key_id": desk.key, "time_frames": 9}
    for tool, args, edit in (
        ("set_gap_prompt", prompt_args(desk, "t")[0], ("PUT", "/cuts/order", {"order": [three, one, two]})),
        ("set_key_time", time_args, ("PUT", f"/keys/{desk.key}/time", {"timeFrames": 6})),
    ):
        answer = answer_card(desk, tool, args, lambda edit=edit: desk.user(*edit))  # type: ignore[misc]
        assert answer == {"granted": False, "grant": None, "reason": "outdated"}
        assert desk.service._entries[-1].status == "outdated"
        assert not desk.service._grants and not desk.service._always_tools
    assert set(seen) - {"pending"} == {"outdated"}


def test_an_edit_made_once_the_answer_was_taken_is_kept(desk: Desk) -> None:
    """The approval's moment is over when the answer to the user is out: the agent's own request
    may still be waiting for the event loop then."""
    desk.service._ask = desk.real_ask  # type: ignore[method-assign]
    args, body = prompt_args(desk, "agent")
    path = f"{desk.first}/prompt"
    held = threading.Event()
    waiting = desk.service._ask

    async def slow(*a: Any, **k: Any) -> Any:
        answer = await waiting(*a, **k)
        await anyio.to_thread.run_sync(held.wait)  # the request does not go on until the user has edited
        return answer

    desk.service._ask = slow  # type: ignore[method-assign]
    with asking(desk, "set_gap_prompt", args) as asked:
        try:
            card = waiting_card(desk, asked)
            answer = {"allow": True, "threadInstance": card.thread_instance}
            desk.user("POST", f"/assistant/approvals/{card.id}", answer)
            desk.user("PUT", path, {"text": "typed"})
            desk.user("PUT", path, {"text": "old"})  # also when the old text is back
        finally:
            held.set()
        grant = asked.result(20).json()["grant"]
    assert error_of(desk.send(grant, "PUT", path, body)) == (409, "ApprovalOutdatedError")
    assert desk.project()["gaps"][0]["prompt"]["text"] == "old"


def test_a_card_is_answered_once(desk: Desk) -> None:
    """A second answer, or one after the turn was cancelled, issues nothing more."""
    desk.service._ask = desk.real_ask  # type: ignore[method-assign]
    args = prompt_args(desk, "agent")[0]
    for cancelled in (False, True):
        before = len(desk.service._grants)
        with asking(desk, "set_gap_prompt", args) as asked:
            card = waiting_card(desk, asked)

            def answers(card: Any = card, cancelled: bool = cancelled) -> None:
                thread = desk.service._thread
                if cancelled:
                    desk.service._resolve_pending(thread, None)
                else:
                    desk.service.decide(card.id, True, thread_instance=thread.instance)
                with pytest.raises(AssistantError, match="no pending approval"):
                    desk.service.decide(card.id, True, always=True, thread_instance=thread.instance)

            desk.client.portal.call(answers)  # type: ignore[union-attr]
            assert asked.result(20).json()["granted"] is not cancelled
            assert len(desk.service._grants) == before + (not cancelled)
    assert not desk.service._always_tools


def test_a_card_approves_what_is_there_when_the_user_answers(desk: Desk) -> None:
    """Q1: the words are still true, so the text of that moment is the one that may be replaced."""
    args, body = prompt_args(desk, "new")
    path = f"{desk.first}/prompt"
    answer = answer_card(desk, "set_gap_prompt", args, lambda: desk.user("PUT", path, {"text": "typed"}))
    card = desk.service._entries[-1]
    assert answer["granted"] and card.status == "always"
    assert card.writes.startswith("the prompt between cut 1") and "text" not in card.writes
    assert desk.send(answer["grant"], "PUT", path, body).status_code == 200


# ------------------------------------------------------------------ the images a job gets


def ends_input(desk: Desk, tool: str, after: str, before: str, **images: str) -> dict[str, Any]:
    """The arguments the MCP tool asks an approval with, some of its images replaced."""
    desk.api.asked.clear()
    plugin = Drafter.id if tool == "draft_gap_prompt" else Instant.id
    desk.call(tool, after=after, before=before, plugin_id=plugin)
    args = desk.api.asked[-1][1]
    return {**args, "input": {**args["input"], **images}}


@pytest.mark.parametrize("tool", ["draft_gap_prompt", "generate_candidates"])
def test_a_job_gets_the_images_of_the_gaps_ends(desk: Desk, tool: str) -> None:
    """Cuts, a preprocessed cut and a key, as the MCP server names them; any other image gets no card."""
    one, two, three = desk.ids
    plain = [c["src"] for c in desk.project()["cuts"]]
    assert ends_input(desk, tool, one, two)["input"].items() >= {"cut_a": plain[0], "cut_b": plain[1]}.items()
    of_key = ends_input(desk, tool, two, desk.key)["input"]
    assert (of_key["cut_a"], of_key["cut_b"]) == (plain[1], B)
    derive(desk, one)
    good = ends_input(desk, tool, one, two)
    assert (good["input"]["cut_a"], good["input"]["cut_b"]) == (DERIVED, plain[1])

    cards = len(desk.service._entries)
    for how in ("manual", "auto", "accept_edits", "always"):
        desk.mode(how)
        for wrong in ({"cut_a": plain[2]}, {"cut_a": plain[0]}, {"cut_b": A}, {"cut_b": "cuts/none.png"}):
            r = desk.approve(tool, {**good, "input": {**good["input"], **wrong}})
            assert error_of(r) == (409, "AssistantError")
            assert not any(image in r.text for image in wrong.values())
    swapped = {"cut_a": good["input"]["cut_b"], "cut_b": good["input"]["cut_a"]}
    assert desk.approve(tool, {**good, "input": {**good["input"], **swapped}}).status_code == 409
    assert len(desk.service._entries) == cards
    assert three


def derive(desk: Desk, cut_id: str) -> None:
    """The cut gets a preprocessed image, as its preprocess job leaves it."""

    def change() -> None:
        with desk.state.project() as op:
            path = op.resolve(DERIVED)
            path.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (8, 8), "green").save(path)
            changed = [
                c.model_copy(update={"derived": DERIVED}) if c.id == cut_id else c for c in op.project.cuts
            ]
            op.replace(op.project.model_copy(update={"cuts": changed}))

    desk.state.run("test.derive", change)


@pytest.mark.parametrize("tool", ["draft_gap_prompt", "generate_candidates"])
def test_a_card_ends_when_an_end_got_another_image(desk: Desk, tool: str) -> None:
    args = ends_input(desk, tool, *desk.ids[:2])
    desk.service._grants.clear()
    answer = answer_card(desk, tool, args, lambda: derive(desk, desk.ids[0]))
    assert answer == {"granted": False, "grant": None, "reason": "outdated"}
    assert desk.service._entries[-1].status == "outdated"
    assert not desk.service._grants and not desk.service._always_tools


# ------------------------------------------------------------------ the negative prompt a job gets


class AvoidSettings(BaseModel):
    negative_prompt: str = "of the settings"


class Avoider(Instant):
    """A generate plugin whose own settings hold a negative prompt; it keeps what it was run with."""

    id = "generate.fake-avoider"
    settings_schema = AvoidSettings  # type: ignore[assignment]
    got: ClassVar[list[tuple[str, str]]] = []

    def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
        assert isinstance(job.input, pl.GenerateInput)
        self.got.append((job.input.negative_prompt, settings.negative_prompt))
        return super().run(job, settings, progress)


def generate_args(desk: Desk, plugin: str = Instant.id, **changed: Any) -> dict[str, Any]:
    """The arguments the MCP tool asks an approval with for the first gap, some of its input replaced."""
    desk.api.asked.clear()
    desk.call("generate_candidates", after=desk.ids[0], before=desk.ids[1], plugin_id=plugin)
    args = desk.api.asked[-1][1]
    desk.service._entries.clear()
    desk.service._grants.clear()
    return {**args, "input": {**args["input"], **changed}}


def test_a_plugins_own_negative_prompt_stays_a_setting(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    """The gap's text goes into the job's input, also when it is empty, and never into the settings: which
    one counts is the plugin's own rule, the same as for a job of the Fill screen."""
    monkeypatch.setattr(Avoider, "got", [])
    desk.state.plugins.load_builtin([Avoider])
    ends = {"after": desk.ids[0], "before": desk.ids[1], "plugin_id": Avoider.id}
    desk.call("generate_candidates", **ends)
    desk.call("generate_candidates", **ends, settings={"negative_prompt": "asked for"})
    desk.user("PUT", f"{desk.first}/prompt", {"negative": ""})
    desk.call("generate_candidates", **ends)
    assert Avoider.got == [
        ("old negative", "of the settings"),
        ("old negative", "asked for"),
        ("", "of the settings"),
    ]


def test_the_card_of_a_generate_call_shows_every_setting_the_agent_chose(desk: Desk) -> None:
    """The name of a key's variable too, as it was written. A call that leaves it out shows none: the
    job then uses the plugin's default."""
    args = generate_args(desk)
    for settings in ({"api_key_env": "MY_OWN_KEY"}, {}):
        assert desk.approve("generate_candidates", {**args, "settings": settings}).json()["granted"]
        card = desk.service._entries[-1]
        assert card.status == "allowed"
        assert json.loads(card.detail)["settings"] == settings


def test_a_job_with_another_negative_prompt_than_the_saved_one_gets_no_approval(desk: Desk) -> None:
    """No mode and no Always allow lets the agent choose the text itself, or leave the saved one out."""
    good = generate_args(desk)
    assert good["input"]["negative_prompt"] == "old negative"
    left_out = {k: v for k, v in good["input"].items() if k != "negative_prompt"}
    others = [{**good["input"], "negative_prompt": text} for text in (SECRET, "", "old negative ")]
    for how in ("manual", "auto", "accept_edits", "always"):
        desk.mode(how)
        for sent in (left_out, *others):
            r = desk.approve("generate_candidates", {**good, "input": sent})
            assert error_of(r) == (409, "AssistantError"), how
            assert SECRET not in r.text and "old negative" not in r.text
    assert not desk.service._entries and not desk.service._grants
    desk.mode("manual")
    assert granted(desk, "generate_candidates", good)


def test_a_card_ends_when_the_negative_prompt_was_changed(desk: Desk) -> None:
    args = generate_args(desk)
    edit = ("PUT", f"{desk.first}/prompt", {"negative": "typed"})
    answer = answer_card(desk, "generate_candidates", args, lambda: desk.user(*edit))
    assert answer == {"granted": False, "grant": None, "reason": "outdated"}
    assert desk.service._entries[-1].status == "outdated"
    assert not desk.service._grants and not desk.service._always_tools


def test_a_job_sends_the_negative_prompt_that_was_approved(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Changed between the approval and the start: the job gets what the card showed, and nothing else."""
    monkeypatch.setattr(Avoider, "got", [])
    desk.state.plugins.load_builtin([Avoider])
    path = f"{desk.first}/prompt"
    desk.api.then = lambda: desk.user("PUT", path, {"negative": "typed"})
    desk.call("generate_candidates", after=desk.ids[0], before=desk.ids[1], plugin_id=Avoider.id)
    assert [text for text, _ in Avoider.got] == ["old negative"]
    assert desk.project()["gaps"][0]["prompt"]["negative"] == "typed"
    desk.api.then = lambda: None
    args = generate_args(desk)
    grant = granted(desk, "generate_candidates", args)
    other = {**args, "input": {**args["input"], "negative_prompt": SECRET}}
    assert desk.send(grant, "POST", "/jobs", generate_job(other)).status_code == 403
    assert desk.send(grant, "POST", "/jobs", generate_job(args)).status_code == 200


# ------------------------------------------------------------------ the saved texts a job gets


class Plain(Instant):
    """A generate plugin that does not use the intent; it keeps the prompts it was run with."""

    id = "generate.fake-plain"
    capabilities = frozenset[str]()
    got: ClassVar[list[str]] = []

    def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
        assert isinstance(job.input, pl.GenerateInput)
        self.got.append(job.input.prompt)
        return super().run(job, settings, progress)


class Reader(Plain):
    """The same plugin, but it says that it uses the intent."""

    id = "generate.fake-reader"
    capabilities = frozenset({"intent"})


INTENT = {"description": "she turns", "steps": [], "camera": "", "keep": [], "avoid": []}


@pytest.fixture
def told(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> Desk:
    """The desk with both plugins, an intent saved for the first gap, and a built timeline."""
    monkeypatch.setattr(Plain, "got", [])
    desk.state.plugins.load_builtin([Plain, Reader])
    desk.user("PUT", f"{desk.first}/intent", {"intent": INTENT})
    desk.user("POST", "/timeline/build", {"folder": str(desk.tmp / "P")})
    return desk


JOB_TOOLS_ASKED = [
    ("draft_gap_prompt", Drafter.id),
    ("generate_candidates", Plain.id),
    ("generate_candidates", Reader.id),
]


def job_args(desk: Desk, tool: str, plugin: str) -> dict[str, Any]:
    """The arguments the MCP tool asks an approval with for the first gap; no card or grant is left."""
    desk.api.asked.clear()
    desk.call(tool, after=desk.ids[0], before=desk.ids[1], plugin_id=plugin)
    args = desk.api.asked[-1][1]
    desk.service._entries.clear()
    desk.service._grants.clear()
    return args


def test_the_intents_text_reaches_a_plugin_that_does_not_use_the_intent(told: Desk) -> None:
    plain = job_args(told, "generate_candidates", Plain.id)["input"]
    reader = job_args(told, "generate_candidates", Reader.id)["input"]
    assert (plain["prompt"], reader["prompt"]) == ("old\nshe turns", "old")
    assert Plain.got == ["old\nshe turns", "old"]
    assert plain["intent"] == reader["intent"] == INTENT
    assert plain["timing"] == reader["timing"] and plain["timing"]["time_sec"] > 0


@pytest.mark.parametrize(("tool", "plugin"), JOB_TOOLS_ASKED)
def test_a_job_with_other_texts_than_the_saved_ones_gets_no_approval(
    told: Desk, tool: str, plugin: str
) -> None:
    """No mode and no Always allow lets the agent choose the prompt, the intent or the timing."""
    good = job_args(told, tool, plugin)
    sent = good["input"]
    others: list[dict[str, Any]] = [
        {**sent, "intent": {**INTENT, "description": SECRET}},
        {**sent, "intent": {**INTENT, "steps": [{"at": 0.5, "text": SECRET}]}},
        {**sent, "intent": None},
        {**sent, "intent": {}},
        {k: v for k, v in sent.items() if k != "intent"},
    ]
    if tool == "generate_candidates":
        added = "old" if plugin == Plain.id else "old\nshe turns"  # right only for the other plugin
        others += [{**sent, "prompt": text} for text in (SECRET, "", "old ", added)]
        others += [{**sent, "timing": {**sent["timing"], "time_sec": 0.0}}, {**sent, "timing": None}]
    for how in ("manual", "auto", "accept_edits", "always"):
        told.mode(how)
        for wrong in others:
            r = told.approve(tool, {**good, "input": wrong})
            assert error_of(r) == (409, "AssistantError"), (how, wrong)
            assert SECRET not in r.text and "she turns" not in r.text
    assert not told.service._entries and not told.service._grants
    told.mode("manual")
    assert granted(told, tool, good)


@pytest.mark.parametrize(("tool", "plugin"), JOB_TOOLS_ASKED)
def test_an_absent_an_empty_and_a_default_intent_are_the_same(told: Desk, tool: str, plugin: str) -> None:
    default = {**INTENT, "description": ""}
    for saved in (default, {**INTENT, "description": "  "}):
        told.user("PUT", f"{told.first}/intent", {"intent": saved})
        good = job_args(told, tool, plugin)
        without = {k: v for k, v in good["input"].items() if k != "intent"}
        empties: list[dict[str, Any]] = [{}, {"intent": None}, {"intent": {}}, {"intent": default}]
        for empty in empties:
            assert granted(told, tool, {**good, "input": {**without, **empty}})


CHANGES_MEANWHILE = [
    (*asked, "/intent", {"intent": {**INTENT, "description": "she runs"}}) for asked in JOB_TOOLS_ASKED
] + [(*asked, "/prompt", {"text": "typed"}) for asked in JOB_TOOLS_ASKED[1:]]


@pytest.mark.parametrize(("tool", "plugin", "path", "body"), CHANGES_MEANWHILE)
def test_a_card_ends_when_the_prompt_or_the_intent_was_changed(
    told: Desk, tool: str, plugin: str, path: str, body: dict[str, Any]
) -> None:
    args = job_args(told, tool, plugin)
    answer = answer_card(told, tool, args, lambda: told.user("PUT", told.first + path, body))
    assert answer == {"granted": False, "grant": None, "reason": "outdated"}
    assert told.service._entries[-1].status == "outdated"
    assert not told.service._grants and not told.service._always_tools


@pytest.mark.parametrize("moves", [True, False])
def test_a_card_ends_when_its_gap_moved_on_the_timeline(told: Desk, moves: bool) -> None:
    """A longer first cut moves the gap; a longer last cut does not, and that card stays good."""
    args = job_args(told, "generate_candidates", Reader.id)
    items = told.project()["timeline"]
    index = 0 if moves else len(items) - 1
    body = {
        "folder": str(told.tmp / "P"),
        "ref": items[index]["ref"],
        "durationFrames": items[index]["durationFrames"] + 30,
    }
    path = f"/timeline/items/{index}"
    answer = answer_card(told, "generate_candidates", args, lambda: told.user("PUT", path, body))
    assert answer["reason"] == ("outdated" if moves else None)
    assert answer["granted"] is not moves and bool(told.service._grants) is not moves


@pytest.mark.parametrize("intent", ["she turns", ""])
@pytest.mark.parametrize("plugin", [Plain, Reader])
def test_a_card_ends_when_its_plugin_gained_or_lost_the_intent(
    told: Desk, monkeypatch: pytest.MonkeyPatch, plugin: type[Plain], intent: str
) -> None:
    """The same plugin id, for example a workflow pack that was edited; without an intent nothing changes."""
    told.user("PUT", f"{told.first}/intent", {"intent": {**INTENT, "description": intent}})
    args = job_args(told, "generate_candidates", plugin.id)
    other = frozenset({"intent"}) - plugin.capabilities
    answer = answer_card(
        told, "generate_candidates", args, lambda: monkeypatch.setattr(plugin, "capabilities", other)
    )
    assert answer["reason"] == ("outdated" if intent else None)
    assert answer["granted"] is not bool(intent) and bool(told.service._grants) is not bool(intent)


def test_a_job_sends_the_prompt_and_intent_that_were_approved(told: Desk) -> None:
    """Changed between the approval and the start: the job gets what the card showed."""

    def edit() -> None:
        told.user("PUT", f"{told.first}/prompt", {"text": "typed"})
        told.user("PUT", f"{told.first}/intent", {"intent": {**INTENT, "description": "she runs"}})

    told.api.then = edit
    told.call("generate_candidates", after=told.ids[0], before=told.ids[1], plugin_id=Plain.id)
    assert Plain.got == ["old\nshe turns"]


def test_a_text_too_long_for_an_approval_is_named(told: Desk) -> None:
    """The agent is told what to shorten, not shown a validation error, and nothing is asked or cut."""
    ends = {"after": told.ids[0], "before": told.ids[1]}
    told.api.asked.clear()
    make = {**ends, "plugin_id": Reader.id}
    long = "x" * MAX_ARGS_CHARS
    cases: list[tuple[str, dict[str, Any], dict[str, Any], str]] = [
        ("generate_candidates", {"text": long, "negative": ""}, make, "the gap's prompt"),
        ("generate_candidates", {"text": "a", "negative": long}, make, "the gap's negative prompt"),
        (
            "generate_candidates",
            {"text": "a", "negative": ""},
            {**make, "settings": {"style": long}},
            "the setting style",
        ),
        ("set_gap_prompt", {"text": "a"}, {**ends, "text": long}, "text"),
        (  # both have to be shortened
            "generate_candidates",
            {"text": "x" * 40_000, "negative": "y" * 40_000},
            make,
            "the gap's negative prompt (40,019 characters), the gap's prompt (with the intent's text, for a "
            "plugin that does not use the intent)",
        ),
        (  # the agent chooses the names of the settings, so the answer cuts and counts them
            "generate_candidates",
            {"text": "a", "negative": ""},
            {**make, "settings": {"n" * 33_000: 1}},
            f"the setting {'n' * 60}…",
        ),
        (
            "generate_candidates",
            {"text": "a", "negative": ""},
            {**make, "settings": {f"s{i}": "z" * 9_000 for i in range(9)}},
            "the setting s0 (9,006 characters), the setting s1 (9,006 characters), the setting s2",
        ),
    ]
    for tool, saved, args, named in cases:
        told.user("PUT", f"{told.first}/prompt", saved)
        with pytest.raises(ToolError) as refused:
            told.call(tool, **args)
        said = str(refused.value)
        assert f"Too long: {named} (" in said and f"{MAX_ARGS_CHARS:,}" in said and "xxx" not in said
        assert "validation" not in said.lower() and len(said) < 600
        assert (" and 3 more." in said) is ("the setting s2" in named)
    assert not told.service._entries and not told.service._grants


# ------------------------------------------------------------------ approvals that are used up


def own_change(desk: Desk) -> GrantUse:
    """An approved change of the running agent that is being made now."""
    use = GrantUse(
        desk.service, "none", Grant(0, "revert_workflow_pack", "", ""), 0, desk.service._token or ""
    )
    use.changing = True
    return use


def test_a_used_up_approval_is_forgotten(desk: Desk, caplog: pytest.LogCaptureFixture) -> None:
    """Review A2: it stayed for 16 minutes, was read at every save and called outdated in the log."""
    args, body = prompt_args(desk, "new")
    path = f"{desk.first}/prompt"
    desk.call("set_gap_prompt", after=args["after"], before=args["before"], text="made")
    assert not desk.service._grants
    grant = granted(desk, "set_gap_prompt", args)
    assert desk.send(grant, "PUT", path, body).status_code == 200
    late = granted(desk, "set_gap_prompt", args)
    desk.service._grants[late].expires = time.monotonic() - 1
    with caplog.at_level("INFO"):
        desk.user("PUT", path, {"text": "typed"})
    assert "outdated" not in caplog.text  # neither the used one (its record is still to come) nor the expired
    assert desk.send(grant, "POST", "/assistant/records").status_code == 200
    assert grant not in desk.service._grants
    assert desk.send(grant, "POST", "/assistant/records").status_code == 403


def test_a_pack_is_read_again_only_for_approvals_still_to_be_used(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review A2: each read may ask a remote plugin while the opening's slot is held."""
    pack = "/plugins/generate.fake-graph/workflow"
    for value in (30, 31):
        desk.call("apply_workflow_edit", **stage(desk, value))
    args = {"plugin_id": "generate.fake-graph"}
    for revision in ("r0001", None):  # used, but for the record
        grant = granted(desk, "revert_workflow_pack", {**args, "revision_id": revision})
        assert desk.send(grant, "POST", f"{pack}/revert", {"revisionId": revision}).status_code == 200
    expired = granted(desk, "revert_workflow_pack", {**args, "revision_id": "r0001"})
    desk.service._grants[expired].expires = time.monotonic() - 1
    live = granted(desk, "revert_workflow_pack", {**args, "revision_id": "r0001"})
    use = own_change(desk)
    reads: list[str] = []

    def read(plugin_id: str) -> Any:
        reads.append(plugin_id)
        return graph(desk).read_workflow_pack()

    desk.service.pack_written(World(pack=read), "generate.fake-graph", use)
    assert reads == ["generate.fake-graph"] and not desk.service._grants[live].stale


def test_a_pack_approval_outdated_during_the_read_stays_as_it_is(desk: Desk) -> None:
    """Review B1: the read runs without the lock; what was decided meanwhile is not written over."""
    desk.call("apply_workflow_edit", **stage(desk, 30))
    grant = granted(desk, "revert_workflow_pack", {"plugin_id": "generate.fake-graph", "revision_id": None})
    held = desk.service._grants[grant]
    before = held.baseline
    use = own_change(desk)

    def read(plugin_id: str) -> Any:
        with ThreadPoolExecutor(1) as pool:  # another thread can take the lock: the read does not hold it
            pool.submit(desk.service.pack_written, World(), plugin_id, None).result(10)
        graph(desk)._workflow["1"]["inputs"]["steps"] = 77
        return graph(desk).read_workflow_pack()

    desk.service.pack_written(World(pack=read), "generate.fake-graph", use)
    assert held.stale and held.baseline == before


# ------------------------------------------------------------------ workflow packs


def graph(desk: Desk) -> Any:
    return desk.state.plugins.get("generate.fake-graph")


def stage(desk: Desk, value: int) -> dict[str, Any]:
    ops = [{"op": "set_input", "node_id": "1", "input": "steps", "value": value}]
    r = desk.user("POST", "/plugins/generate.fake-graph/workflow/validate", {"ops": ops})
    return {
        "plugin_id": "generate.fake-graph",
        "proposal_id": r["proposalId"],
        "workflow_hash": r["workflowHash"],
        "mapping_hash": r["mappingHash"],
        "note": "Nothing changes",
    }


def test_a_pack_changed_after_the_approval_is_not_reverted_or_edited(desk: Desk) -> None:
    pack = "/plugins/generate.fake-graph/workflow"
    for value in (30, 31):
        desk.call("apply_workflow_edit", **stage(desk, value))
    revert = {"plugin_id": "generate.fake-graph", "revision_id": "r0001"}
    now = graph(desk).read_workflow_pack().workflow

    # Through the app, and back again: the approval has ended with the first of them.
    grant = granted(desk, "revert_workflow_pack", revert)
    desk.user("POST", f"{pack}/revert", {"revisionId": "r0001"})
    desk.user("POST", f"{pack}/revert", {"revisionId": "r0002"})
    r = desk.send(grant, "POST", f"{pack}/revert", {"revisionId": "r0001"})
    assert error_of(r) == (409, "ApprovalOutdatedError")
    assert graph(desk).read_workflow_pack().workflow == now

    # Behind the app's back: the plugin's own comparison finds it.
    grant = granted(desk, "revert_workflow_pack", revert)
    graph(desk)._workflow["1"]["inputs"]["steps"] = 99
    r = desk.send(grant, "POST", f"{pack}/revert", {"revisionId": "r0001"})
    assert error_of(r) == (409, "WorkflowBaseChangedError")
    assert grant not in desk.service._grants
    assert graph(desk)._workflow["1"]["inputs"]["steps"] == 99

    edit = stage(desk, 40)
    grant = granted(desk, "apply_workflow_edit", edit)
    desk.user("POST", f"{pack}/revert", {"revisionId": "r0002"})
    body = {
        "proposalId": edit["proposal_id"],
        "workflowHash": edit["workflow_hash"],
        "mappingHash": edit["mapping_hash"],
        "note": edit["note"],
    }
    assert error_of(desk.send(grant, "POST", f"{pack}/apply", body)) == (409, "ApprovalOutdatedError")


def test_two_approved_reverts_both_go_through(desk: Desk) -> None:
    pack = "/plugins/generate.fake-graph/workflow"
    for value in (30, 31):
        desk.call("apply_workflow_edit", **stage(desk, value))
    args = {"plugin_id": "generate.fake-graph"}
    a = granted(desk, "revert_workflow_pack", {**args, "revision_id": "r0001"})
    b = granted(desk, "revert_workflow_pack", {**args, "revision_id": None})
    assert desk.send(a, "POST", f"{pack}/revert", {"revisionId": "r0001"}).status_code == 200
    assert desk.send(b, "POST", f"{pack}/revert", {"revisionId": None}).status_code == 200


def test_the_agents_own_text_is_a_field_of_its_own_on_a_workflow_card(desk: Desk) -> None:
    answer_card(desk, "apply_workflow_edit", stage(desk, 30), lambda: None)
    card = desk.service._entries[-1]
    assert card.writes == "the workflow pack “generate.fake-graph”: the edit below"
    assert card.workflow_approval is not None and card.workflow_approval.note == "Nothing changes"
    missing = {"plugin_id": "generate.fake-graph", "revision_id": "r9999"}
    r = desk.approve("revert_workflow_pack", missing)
    assert error_of(r) == (409, "AssistantError") and "r9999" not in r.text
