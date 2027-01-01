"""Assistant: a real core (`komadirector serve`, through `recorded_core.py`), a scripted ACP agent
(`fake_acp_agent.py`) and the app's MCP server, which that agent starts the way a real agent would."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import recorded_core
from acp.schema import PermissionOption, ToolCallUpdate
from agent_wait import Late, step_in_log, wait_for_agent
from approval_world import issued, world_of
from child_state import stop_child
from core_record import LateWatch, agent_stacks, core_log_tail, core_stacks
from direct_python import PYTHON
from fastapi.testclient import TestClient
from opening_client import OPENING_HEADER, current_opening, following_client
from PIL import Image
from websockets.sync.client import connect

from komadirector.api import ApiConfig, create_app
from komadirector.assistant import AssistantService, Authorization, history, permissions
from komadirector.assistant.agent_permissions import MCP_SERVER_NAME, is_app_tool, permission_action
from komadirector.assistant.service import NOTIFICATION_TASK, AssistantThread, Grant, ToolCard

FAKE_AGENT = [PYTHON, str(Path(__file__).with_name("fake_acp_agent.py"))]
TOKEN = "test-token-assistant"

PROMPT_LIMIT = 30.0
"""Seconds the core has to answer a message; a later answer fails the test too."""

PROMPT_GIVE_UP = 90.0
"""Seconds after which a message without an answer counts as not answered."""

START_LIMIT = 60.0
"""Seconds an agent has to be ready; one that is ready later fails the test too."""

START_GIVE_UP = 150.0
"""Seconds after which an agent counts as not ready: the core gives up a step after 120 s."""


class Core:
    def __init__(self, port: int, record: Path, logs: Path) -> None:
        self.port = port
        self.record = record
        self.logs = logs
        # Strict W: every change names the project opening it was made for.
        self.http = following_client(f"http://127.0.0.1:{port}", TOKEN)
        self.events: list[dict[str, Any]] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._listen, daemon=True)
        self._thread.start()

    def _listen(self) -> None:
        with connect(f"ws://127.0.0.1:{self.port}/events?token={TOKEN}") as ws:
            while not self._stop.is_set():
                try:
                    self.events.append(json.loads(ws.recv(timeout=0.2)))
                except TimeoutError:
                    continue

    def status(self) -> dict[str, Any]:
        r = self.http.get("/assistant")
        r.raise_for_status()
        return dict(r.json())

    def until(self, what: str, done: Callable[[dict[str, Any]], bool], timeout: float = 60) -> dict[str, Any]:
        return wait_for_agent(self.status, what, done, timeout, step_in_log(self.logs), pause=0.1)

    def scoped(self) -> dict[str, str]:
        """The open project's X-Project-Session and the core's current mode revision, as the UI sends
        them with a choice or a start."""
        r = self.http.get("/project")
        revision = str(self.http.get("/settings").json()["assistantModeRevision"])
        session = {"X-Project-Session": r.json()["session"]} if r.status_code == 200 else {}
        return {**session, "X-Assistant-Mode-Revision": revision}

    def choose(self, mode: str) -> None:
        """Chooses the dock's mode in the open project session, as the dock does."""
        self.http.put("/settings/values/assistant.mode", json=mode, headers=self.scoped()).raise_for_status()

    def entries(self, kind: str | None = None) -> list[dict[str, Any]]:
        return [e for e in self.status()["entries"] if kind is None or e["kind"] == kind]

    def start(
        self,
        auto_approve: bool = False,
        *,
        mode: str | None = None,
        resume: str | None = None,
        command: list[str] | None = None,
        grant_probe: tuple[str, str, dict[str, Any]] | None = None,
        limit_over: Callable[[float], bool] = lambda took: took > START_LIMIT,
        give_up: float = START_GIVE_UP,
        after_stacks: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        if command is None:
            command = FAKE_AGENT if grant_probe is None else [*FAKE_AGENT, json.dumps(grant_probe)]
        chosen = mode or ("auto" if auto_approve else None)
        if chosen in ("auto", "accept_edits"):
            # As the dock does: the mode is chosen in this project session before the agent starts.
            self.choose(chosen)
        body: dict[str, Any] = {"command": command, "autoApprove": auto_approve}
        if mode is not None:
            body["mode"] = mode
        if resume is not None:
            body["resume"] = resume
        r = self.http.post("/assistant/start", json=body, headers=self.scoped())
        assert r.status_code == 200, r.text
        return self._until_ready(limit_over, give_up, after_stacks)

    def _until_ready(
        self,
        limit_over: Callable[[float], bool],
        give_up: float,
        after_stacks: Callable[[], None] | None,
    ) -> dict[str, Any]:
        """Waits for the agent; the test fails when it is not ready within the limit.

        The same start then goes on until `give_up` seconds, so the failure says whether the agent was
        ready late or not at all, and what the core and the agent did when the limit was over.
        """

        def at_limit() -> str:
            stacks = f"{core_stacks(self.record)}\n{agent_stacks(self.record)}"
            if after_stacks is not None:
                after_stacks()
            return stacks

        late = Late(
            at_limit, give_up, lambda s: s["state"] == "starting", at_end=lambda: core_log_tail(self.logs)
        )
        return wait_for_agent(
            self.status,
            "agent that is ready",
            lambda s: s["state"] == "ready",
            limit_over,
            step_in_log(self.logs),
            pause=0.1,
            late=late,
        )

    def prompt(
        self,
        body: dict[str, Any],
        *,
        limit_over: Callable[[threading.Event], bool] = lambda answered: not answered.wait(PROMPT_LIMIT),
        give_up: float = PROMPT_GIVE_UP,
        after_stacks: Callable[[], None] | None = None,
    ) -> httpx.Response:
        """Sends a message; the test fails when the core takes longer than `PROMPT_LIMIT`.

        The same request then goes on until `give_up` seconds, so the failure says whether the answer
        came late or not at all, and what the core's threads did when the limit was over.
        """
        try:
            opening = current_opening(f"http://127.0.0.1:{self.port}", TOKEN)
        except httpx.TimeoutException as e:
            e.add_note("the core did not answer GET /project; the message was not sent")
            e.add_note(core_stacks(self.record))
            e.add_note(core_log_tail(self.logs))
            raise
        before = len(self.events)

        def seen() -> str:
            """For reference only: the event stream can be cut off while the core is stuck."""
            entries = [e["entry"] for e in self.events[before:] if e["type"] == "assistant.entry"]
            found = any(e["kind"] == "user" and e["text"] == body["text"] for e in entries)
            return f"the message was {'' if found else 'not '}seen on the event stream"

        start = time.monotonic()
        watch = LateWatch(self.record, limit_over, after_stacks)
        try:
            r = self.http.post(
                "/assistant/prompt", json=body, headers={OPENING_HEADER: opening}, timeout=give_up
            )
        except httpx.ReadTimeout as e:
            watch.gave_up()
            e.add_note(f"NOT ANSWERED: POST /assistant/prompt within {give_up:.0f} s; {seen()}")
            e.add_note(watch.stacks)
            e.add_note(core_log_tail(self.logs))
            raise
        finally:
            took = time.monotonic() - start
            late = watch.answered()
        if late:
            raise AssertionError(
                f"ANSWERED LATE: POST /assistant/prompt with {r.status_code} after {took:.1f} s; {seen()}\n"
                f"{watch.stacks}\n{core_log_tail(self.logs)}"
            )
        return r

    def say(self, text: str) -> None:
        r = self.prompt({"text": text})
        assert r.status_code == 204, r.text

    def turn(self, text: str, timeout: float = 90) -> str:
        """Sends a prompt, waits for the turn to end, and returns the agent's last message."""
        before = len(self.entries("agent"))
        self.say(text)
        self.until("turn end", lambda s: s["state"] in ("ready", "error"), timeout)
        agent = self.entries("agent")
        assert len(agent) > before, self.status()
        return str(agent[-1]["text"])

    def pending_approval(self, source: str) -> dict[str, Any]:
        s = self.until(
            "an approval",
            lambda s: any(e["kind"] == "approval" and e["status"] == "pending" for e in s["entries"]),
        )
        entry = next(e for e in s["entries"] if e["kind"] == "approval" and e["status"] == "pending")
        assert entry["source"] == source
        return dict(entry)

    def decide(self, entry_id: str, allow: bool, always: bool = False) -> None:
        """Answer the card `entry_id` for the thread instance it was shown in."""
        entries = self.http.get("/assistant").json()["entries"]
        shown = next(e for e in entries if e["id"] == entry_id)
        body = {"allow": allow, "always": always, "threadInstance": shown["threadInstance"]}
        r = self.http.post(f"/assistant/approvals/{entry_id}", json=body)
        assert r.status_code == 204, r.text

    def stop(self) -> int:
        """Stop the agent: 202 at once; waits until the status says it stopped."""
        r = self.http.post("/assistant/stop")
        if r.status_code == 202:
            self.until("stopped", lambda s: s["state"] not in ("starting", "ready", "busy"))
        return r.status_code

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        self.http.close()


def start_core(tmp_path: Path) -> Iterator[Core]:
    """A real core with a project of 3 cuts; stops the agent and the core afterwards."""
    record, logs = tmp_path / "record", tmp_path / "core-logs"
    record.mkdir()
    proc = subprocess.Popen(
        [PYTHON, str(Path(recorded_core.__file__)), "serve"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env={
            **os.environ,
            "KOMADIRECTOR_TOKEN": TOKEN,
            "KOMADIRECTOR_LOG_DIR": str(logs),
            recorded_core.RECORD_ENV: str(record),
        },
        text=True,
    )
    try:
        assert proc.stdout is not None
        ready = json.loads(proc.stdout.readline())
        c = Core(int(ready["port"]), record, logs)
        project = tmp_path / "project"
        c.http.post("/project/create", json={"folder": str(project)}).raise_for_status()
        images = []
        for i, colour in enumerate(["red", "green", "blue"]):
            path = tmp_path / f"cut{i + 1}.png"
            Image.new("RGB", (64, 96), colour).save(path)
            images.append(str(path))
        c.http.post("/cuts/import", json={"files": images}).raise_for_status()
        yield c
        c.stop()
        c.close()
    finally:
        stop_child(proc, record=record)


@pytest.fixture
def core(tmp_path: Path) -> Iterator[Core]:
    yield from start_core(tmp_path)


def cut_ids(core: Core) -> list[str]:
    return [c["id"] for c in core.http.get("/project").json()["project"]["cuts"]]


# ------------------------------------------------------------------ session


def test_start_reports_agent_and_streams_one_message(core: Core) -> None:
    s = core.start()
    assert s["agent"] == {"name": "fake-acp-agent", "title": "Fake agent", "version": "0.0.1"}
    assert s["imagePrompts"] is True
    assert core.turn("hello") == "Hello"  # two chunks, one entry
    assert [e["text"] for e in core.entries("user")] == ["hello"]
    assert any(e["type"] == "assistant.entry" for e in core.events)
    assert any(e["type"] == "assistant.changed" and e["assistant"]["state"] == "busy" for e in core.events)


def test_turn_end_waits_for_queued_message_chunks() -> None:
    """A prompt result can be read before the turn's last `session/update` handlers have run."""
    import asyncio

    async def scenario() -> list[str]:
        order: list[str] = []

        async def late_chunk() -> None:
            await asyncio.sleep(0.05)
            order.append("chunk")

        task = asyncio.create_task(late_chunk(), name=NOTIFICATION_TASK)
        await AssistantService._settle_updates()
        order.append("turn end")
        await task
        return order

    assert asyncio.run(scenario()) == ["chunk", "turn end"]


def test_the_agent_does_not_inherit_the_core_token(core: Core) -> None:
    # The core's own token opens every route, approvals included; the agent only gets the assistant token.
    core.start()
    assert core.turn("env PATH") == "env: set"  # the user's environment is still there
    assert core.turn("env KOMADIRECTOR_TOKEN") == "env: unset"


def test_start_errors(core: Core) -> None:
    r = core.http.post("/assistant/start", json={"command": ["no-such-agent-komadirector"]})
    assert r.status_code == 409 and "not found" in r.json()["error"]["message"]
    core.start()
    r = core.http.post("/assistant/start", json={"command": FAKE_AGENT})
    assert r.status_code == 409  # one session at a time
    assert core.http.post("/assistant/prompt", json={"text": "hello"}).status_code == 204
    core.until("ready", lambda s: s["state"] == "ready")


def test_prompt_without_agent_is_refused(core: Core) -> None:
    r = core.http.post("/assistant/prompt", json={"text": "hello"})
    assert r.status_code == 409


# ------------------------------------------------------------------ app tools over MCP


def test_read_tool_returns_the_project(core: Core) -> None:
    core.start()
    reply = core.turn("tool get_project {}")
    project = json.loads(reply.removeprefix("result: "))
    assert [c["id"] for c in project["cuts"]] == cut_ids(core)
    assert len(project["gaps"]) == 2
    tool = core.entries("tool")[-1]
    assert tool["status"] == "completed" and "get_project" in tool["title"]
    assert core.entries("approval") == []  # reading needs no approval


def test_ui_tools_send_ui_commands(core: Core) -> None:
    core.start()
    a, b, _ = cut_ids(core)
    assert "selected gap" in core.turn(f'tool select_gap {{"after": "{a}", "before": "{b}"}}')
    assert "showing arrange" in core.turn('tool show_workspace {"workspace": "arrange"}')
    # Each event names the opening it was sent in (docs/design/project-opening.md); not pinned here.
    commands = [
        {k: v for k, v in e.items() if k != "opening"} for e in core.events if e["type"] == "ui.command"
    ]
    assert {"type": "ui.command", "command": "select_gap", "args": {"after": a, "before": b}} in commands
    assert {"type": "ui.command", "command": "show_workspace", "args": {"workspace": "arrange"}} in commands


def test_change_tool_waits_for_the_user(core: Core) -> None:
    core.start()
    before = cut_ids(core)
    order = list(reversed(before))
    args = json.dumps({"order": order})

    core.say(f"tool reorder_cuts {args}")
    entry = core.pending_approval("app")
    assert entry["title"] == "reorder_cuts" and order[0] in entry["detail"]
    core.decide(entry["id"], False)
    core.until("turn end", lambda s: s["state"] == "ready")
    assert "denied" in core.entries("agent")[-1]["text"]
    assert cut_ids(core) == before

    core.say(f"tool reorder_cuts {args}")
    core.decide(core.pending_approval("app")["id"], True)
    core.until("turn end", lambda s: s["state"] == "ready")
    assert cut_ids(core) == order
    statuses = [e["status"] for e in core.entries("approval")]
    assert statuses == ["denied", "allowed"]


def test_auto_approve_changes_without_asking(core: Core) -> None:
    core.start(auto_approve=True)
    a, b, _ = cut_ids(core)
    reply = core.turn(f'tool set_gap_prompt {{"after": "{a}", "before": "{b}", "text": "rain starts"}}')
    assert reply == "result: saved"
    gap = next(g for g in core.http.get("/project").json()["project"]["gaps"] if g["after"] == a)
    assert gap["prompt"]["text"] == "rain starts"
    assert [e["status"] for e in core.entries("approval")] == ["auto"]


def test_always_allow_covers_the_same_app_tool_for_the_session(core: Core) -> None:
    core.start()
    a, b, c = cut_ids(core)
    prompt = 'tool set_gap_prompt {{"after": "{}", "before": "{}", "text": "{}"}}'
    core.say(prompt.format(a, b, "rain"))
    core.decide(core.pending_approval("app")["id"], True, always=True)
    core.until("turn end", lambda s: s["state"] == "ready")
    # The same tool again: allowed at once (its own arguments, its own grant); another tool still asks.
    assert core.turn(prompt.format(b, c, "snow")) == "result: saved"
    gaps = {g["after"]: g["prompt"]["text"] for g in core.http.get("/project").json()["project"]["gaps"]}
    assert gaps == {a: "rain", b: "snow"}
    core.say(f"tool reorder_cuts {json.dumps({'order': [c, b, a]})}")
    core.decide(core.pending_approval("app")["id"], False)
    core.until("turn end", lambda s: s["state"] == "ready")
    assert [e["status"] for e in core.entries("approval")] == ["always", "auto", "denied"]

    # A new session forgets it.
    core.stop()
    core.start()
    core.say(prompt.format(a, b, "fog"))
    core.decide(core.pending_approval("app")["id"], False)
    core.until("turn end", lambda s: s["state"] == "ready")


def test_always_allow_is_refused_for_the_agents_own_requests(core: Core) -> None:
    core.start()
    core.say("permit Run a shell command")
    entry = core.pending_approval("agent")
    r = core.http.post(
        f"/assistant/approvals/{entry['id']}",
        json={"allow": True, "always": True, "threadInstance": entry["threadInstance"]},
    )
    assert r.status_code == 409, r.text
    core.decide(entry["id"], True)
    core.until("turn end", lambda s: s["state"] == "ready")
    assert core.entries("agent")[-1]["text"] == "permission: yes"
    assert core.entries("approval")[-1]["status"] == "allowed"


def test_a_plan_update_replaces_the_turns_plan(core: Core) -> None:
    core.start()
    assert core.turn("plan") == "planned"
    plans = core.entries("plan")
    assert len(plans) == 1
    assert plans[0]["text"] == "[completed] Import the cuts\n[pending] Fill the gaps"
    core.turn("plan")
    assert len(core.entries("plan")) == 2  # a new turn has its own plan


def test_mentions_reach_the_agent_with_ids_and_show_as_labels(core: Core, tmp_path: Path) -> None:
    core.start()
    a, b, _ = cut_ids(core)
    folder = tmp_path / "ep01"
    folder.mkdir()
    mentions = [
        {"kind": "cut", "id": a},
        {"kind": "gap", "after": a, "before": b},
        {"kind": "file", "path": str(folder)},
        {"kind": "cut", "id": a},  # a duplicate is sent once
    ]
    r = core.http.post("/assistant/prompt", json={"text": "context", "mentions": mentions})
    assert r.status_code == 204, r.text
    core.until("turn end", lambda s: s["state"] == "ready" and len(core.entries("agent")) > 0)
    reply = core.entries("agent")[-1]["text"]
    names = {c["id"]: c["name"] for c in core.http.get("/project").json()["project"]["cuts"]}
    assert reply == (
        "context: The user's message refers to:\n"
        f'- cut "{names[a]}" (cut id: {a})\n'
        f'- gap between cut "{names[a]}" and cut "{names[b]}" (after: {a}, before: {b})\n'
        f'- folder "{folder}" (a path on this computer the user attached)'
    )
    user = core.entries("user")[-1]
    assert user["text"] == "context"
    assert user["mentions"] == [names[a], f"{names[a]} → {names[b]}", "ep01"]
    assert core.turn("context") == "context: none"


def test_mentions_that_do_not_fit_the_project_are_refused(core: Core, tmp_path: Path) -> None:
    core.start()
    a, _, c = cut_ids(core)
    for mention in (
        {"kind": "cut", "id": "nope"},
        {"kind": "gap", "after": a, "before": c},  # not neighbours
        {"kind": "timeline", "index": 99},
        {"kind": "file", "path": str(tmp_path / "missing")},
        {"kind": "file", "path": "relative/path"},
    ):
        r = core.http.post("/assistant/prompt", json={"text": "context", "mentions": [mention]})
        assert r.status_code == 409, (mention, r.text)
    assert core.entries("user") == []


def test_generate_and_choose_through_tools(core: Core) -> None:
    core.start(auto_approve=True)
    a, b, _ = cut_ids(core)
    gap = json.dumps({"after": a, "before": b})
    generated = core.turn(
        f'tool generate_candidates {{"after": "{a}", "before": "{b}", "plugin_id": "generate.fake-blend", '
        '"count": 2, "seed": 7}'
    )
    result = json.loads(generated.removeprefix("result: "))
    assert result["seed"] == 7 and len(result["candidates"]) == 2
    chosen = list(reversed(result["candidates"]))
    core.turn(f"tool choose_candidates {json.dumps({**json.loads(gap), 'paths': chosen})}")
    saved = next(g for g in core.http.get("/project").json()["project"]["gaps"] if g["after"] == a)
    assert saved["chosen"] == chosen
    assert saved["runs"][0]["seed"] == 7


# ------------------------------------------------------------------ permission modes


def test_mode_decisions() -> None:
    from komadirector.assistant.mcp_server import CHANGE_TOOLS

    edit, job = "set_gap_prompt", "generate_candidates"
    assert [permissions.decide("manual", t, False) for t in (edit, job)] == ["ask", "ask"]
    assert [permissions.decide("accept_edits", t, False) for t in (edit, job)] == ["allow", "ask"]
    assert [permissions.decide("plan", t, False, always=True) for t in (edit, job)] == ["refuse", "refuse"]
    assert [permissions.decide("auto", t, False) for t in (edit, job)] == ["allow", "allow"]
    assert permissions.decide("manual", edit, False, always=True) == "allow"
    # Outside access or keys: asked in every mode, whatever was allowed before.
    for mode in ("manual", "accept_edits", "auto"):
        assert permissions.decide(mode, job, True, always=True) == "ask"
    groups = (
        permissions.EDIT_TOOLS,
        permissions.JOB_TOOLS,
        permissions.IMPORT_TOOLS,
        permissions.WORKFLOW_TOOLS,
    )
    assert set().union(*groups) == set(CHANGE_TOOLS)
    assert sum(map(len, groups)) == len(CHANGE_TOOLS)  # each change tool in exactly one group
    assert permissions.job_plugin(edit, {"plugin": "x"}) is None
    assert permissions.job_plugin(job, {"plugin": "x"}) == "x"

    local: dict[str, Any] = {"type": "object", "properties": {"steps": {"type": "integer"}}}
    secret: dict[str, Any] = {"properties": {"key": {"type": "string", "x-komadirector": "env-var"}}}
    assert not permissions.reaches_outside("in_process", "cpu", local, False)
    assert not permissions.reaches_outside("process", "gpu", local, False)
    assert permissions.reaches_outside("remote", "gpu", local, False)
    assert permissions.reaches_outside("process", "remote", local, False)
    assert permissions.reaches_outside("process", "agent", local, False)
    assert permissions.reaches_outside("process", "gpu", secret, False)
    assert permissions.reaches_outside("process", "gpu", local, True)


def test_accept_edits_allows_edits_and_asks_for_jobs(core: Core) -> None:
    status = core.start(mode="accept_edits")
    assert status["mode"] == "accept_edits" and status["autoApprove"] is False
    a, b, _ = cut_ids(core)
    reply = core.turn(f'tool set_gap_prompt {{"after": "{a}", "before": "{b}", "text": "rain"}}')
    assert reply == "result: saved"
    core.say(
        f'tool generate_candidates {{"after": "{a}", "before": "{b}", "plugin_id": "generate.fake-blend"}}'
    )
    entry = core.pending_approval("app")
    assert entry["title"] == "generate_candidates" and entry["external"] is False
    core.decide(entry["id"], False)
    core.until("turn end", lambda s: s["state"] == "ready")
    assert [e["status"] for e in core.entries("approval")] == ["auto", "denied"]


def test_plan_mode_refuses_changes_until_the_user_switches(core: Core) -> None:
    core.start(mode="plan")
    order = cut_ids(core)
    assert core.turn("mode") == "mode: plan"
    reply = core.turn(f"tool reorder_cuts {json.dumps({'order': list(reversed(order))})}")
    assert "Plan mode" in reply and "Do not retry" in reply
    assert cut_ids(core) == order
    assert [e["status"] for e in core.entries("approval")] == ["refused"]
    # The user approves the plan by choosing how it runs.
    r = core.http.put("/assistant/mode", json={"mode": "auto"}, headers=core.scoped())
    assert r.status_code == 204, r.text
    assert core.status()["mode"] == "auto" and core.status()["autoApprove"] is True
    assert core.turn("mode") == "mode: none"
    core.turn(f"tool reorder_cuts {json.dumps({'order': list(reversed(order))})}")
    assert cut_ids(core) == list(reversed(order))
    assert core.http.put("/assistant/mode", json={"mode": "bypass"}).status_code == 422


def test_no_mode_covers_a_plugin_that_may_reach_outside(core: Core) -> None:
    core.start(mode="auto")
    a, b, _ = cut_ids(core)
    # Not a plugin the core knows: it cannot tell where it would send the project, so it asks.
    core.say(
        f'tool generate_candidates {{"after": "{a}", "before": "{b}", "plugin_id": "generate.elsewhere"}}'
    )
    entry = core.pending_approval("app")
    assert entry["external"] is True
    r = core.http.post(
        f"/assistant/approvals/{entry['id']}",
        json={"allow": True, "always": True, "threadInstance": entry["threadInstance"]},
    )
    assert r.status_code == 409, r.text  # one call at a time, never for the rest of the session
    core.decide(entry["id"], False)
    core.until("turn end", lambda s: s["state"] == "ready")
    assert [e["status"] for e in core.entries("approval")] == ["denied"]


def test_older_clients_auto_approve_is_mode_auto(core: Core) -> None:
    assert core.start(auto_approve=True)["mode"] == "auto"
    assert core.http.put("/assistant/auto-approve", json={"on": False}).status_code == 204
    assert core.status()["mode"] == "manual"
    # On needs the open project's session, like the mode routes.
    assert core.http.put("/assistant/auto-approve", json={"on": True}).status_code == 409
    assert core.status()["mode"] == "manual"
    assert (
        core.http.put("/assistant/auto-approve", json={"on": True}, headers=core.scoped()).status_code == 204
    )
    assert core.status()["mode"] == "auto"


def test_model_and_effort_follow_what_the_agent_offers(core: Core) -> None:
    status = core.start()
    options = {o["id"]: o for o in status["agentOptions"]}
    assert set(options) == {"model", "effort"}  # the agent's own mode select is not offered
    assert options["model"]["category"] == "model" and options["model"]["currentValue"] == "fast-model"
    assert [c["value"] for c in options["model"]["choices"]] == [
        "fast-model",
        "deep-model",
    ]  # groups flattened
    assert options["effort"]["category"] == "thought_level"
    assert [c["name"] for c in options["effort"]["choices"]] == ["Low", "Medium", "High"]

    assert core.http.put("/assistant/options/effort", json={"value": "high"}).status_code == 204
    assert core.turn("options") == "options: model=fast-model effort=high"
    effort = next(o for o in core.status()["agentOptions"] if o["id"] == "effort")
    assert effort["currentValue"] == "high"
    for option_id, value in (("effort", "max"), ("agent-mode", "yolo"), ("nothing", "x")):
        r = core.http.put(f"/assistant/options/{option_id}", json={"value": value})
        assert r.status_code == 409, (option_id, r.text)

    # The agent changes a setting itself: the dock follows.
    assert core.turn("setoption model deep-model") == "set"
    model = next(o for o in core.status()["agentOptions"] if o["id"] == "model")
    assert model["currentValue"] == "deep-model"


# ------------------------------------------------------------------ thread history


def test_thread_store_keys_prunes_and_refuses_bad_ids(tmp_path: Path) -> None:
    store = history.ThreadStore(tmp_path / "config")
    project = tmp_path / "project"
    project.mkdir()
    assert history.project_key(project) == history.project_key(project / ".")
    assert history.project_key(project) != history.project_key(tmp_path)

    def record(i: int) -> history.ThreadRecord:
        return history.ThreadRecord(id=f"{i:016x}", title=f"t{i}", created=i, updated=i, project=str(project))

    for i in range(history.MAX_THREADS + 3):
        store.save(project, record(i))
    listed = store.list(project)
    assert len(listed) == history.MAX_THREADS
    assert listed[0].title == f"t{history.MAX_THREADS + 2}"  # most recent first; the oldest were dropped
    assert store.get(project, f"{0:016x}") is None
    assert store.list(tmp_path) == []  # another folder, another history
    for bad in ("../../x", "ABCDEF0123456789", ""):
        assert store.get(project, bad) is None
        assert store.delete(project, bad) is False
    assert not any(project.iterdir())  # nothing in the project folder


def test_threads_are_kept_per_project_and_continue(core: Core, isolated_config_dir: Path) -> None:
    core.start()
    first = core.status()["threadId"]
    old_session = core.turn("session").removeprefix("session: ")
    assert core.status()["usage"] == {"used": 1000, "size": 200000}
    threads = core.http.get("/assistant/threads").json()["threads"]
    assert [(t["id"], t["title"], t["messages"]) for t in threads] == [(first, "session", 1)]
    assert threads[0]["agent"] == "fake-acp-agent 0.0.1"
    assert list((isolated_config_dir / "threads").iterdir())  # app data, not the project folder

    # A new thread: a new id and session; both are listed, most recent first.
    core.stop()
    core.start()
    second = core.status()["threadId"]
    assert second != first
    assert core.turn("session") != f"session: {old_session}"
    assert [t["id"] for t in core.http.get("/assistant/threads").json()["threads"]] == [second, first]
    shown = core.http.get(f"/assistant/threads/{first}").json()
    assert [e["kind"] for e in shown["entries"]] == ["user", "agent"]
    assert core.http.delete(f"/assistant/threads/{second}").status_code == 409  # it is open

    # Continue the first: its transcript comes back and the agent loads its session (the replay is not
    # shown twice).
    core.stop()
    core.start(resume=first)
    assert core.status()["threadId"] == first
    assert [e["text"] for e in core.entries("agent")] == [f"session: {old_session}"]
    assert core.turn("session") == f"session: {old_session}"
    assert len(core.entries("user")) == 2
    assert core.http.get(f"/assistant/threads/{first}").json()["messages"] == 2

    # Another agent command cannot load it: a new session, and the transcript says so.
    core.stop()
    core.start(resume=first, command=[FAKE_AGENT[0], "-X", "utf8", *FAKE_AGENT[1:]])
    assert core.entries("notice")[-1]["title"] == "A new session"
    assert core.turn("session") != f"session: {old_session}"

    core.stop()
    assert core.http.delete(f"/assistant/threads/{second}").status_code == 204
    assert [t["id"] for t in core.http.get("/assistant/threads").json()["threads"]] == [first]
    for missing in (second, "nothing"):
        assert core.http.get(f"/assistant/threads/{missing}").status_code == 409
        r = core.http.post("/assistant/start", json={"command": FAKE_AGENT, "resume": missing})
        assert r.status_code == 409, r.text


# ------------------------------------------------------------------ the agent's own requests


def test_agent_permission_goes_to_the_user(core: Core) -> None:
    core.start(auto_approve=True)  # auto-approve covers the app's tools only, never the agent's own
    core.say("permit Run rm -rf /")
    entry = core.pending_approval("agent")
    assert entry["title"] == "Run rm -rf /"
    core.decide(entry["id"], False)
    core.until("turn end", lambda s: s["state"] == "ready")
    assert core.entries("agent")[-1]["text"] == "permission: no"

    core.say("permit Fetch a page")
    core.decide(core.pending_approval("agent")["id"], True)
    core.until("turn end", lambda s: s["state"] == "ready")
    assert core.entries("agent")[-1]["text"] == "permission: yes"


def test_the_agent_starts_outside_the_project_folder(core: Core, isolated_config_dir: Path) -> None:
    project = Path(core.http.get("/project").json()["folder"])
    core.start()
    where = json.loads(core.turn("cwd"))
    cwd = Path(where["cwd"])
    assert not cwd.resolve().is_relative_to(project.resolve())
    assert cwd.resolve().is_relative_to(isolated_config_dir.resolve())
    assert where["entries"] == []  # no project files to edit there
    assert core.stop() == 202
    core.start()  # the same folder again, so an agent that keeps sessions by folder can load them
    assert json.loads(core.turn("cwd"))["cwd"] == where["cwd"]
    assert core.stop() == 202

    for inside in (project, project / "cuts"):
        r = core.http.post("/assistant/start", json={"command": FAKE_AGENT, "cwd": str(inside)})
        assert r.status_code == 409 and "outside the project folder" in r.text, r.text


def test_a_change_to_project_json_outside_the_app_is_reported(core: Core) -> None:
    project_file = Path(core.http.get("/project").json()["folder"]) / "project.json"
    core.start()
    core.turn("hello")
    assert core.entries("notice") == []
    core.turn(f"write {project_file} x")  # the agent's own edit tool: no approval, no record
    notices = [e for e in core.entries("notice") if "outside the app" in e["title"]]
    assert len(notices) == 1 and "no approval" in notices[0]["text"]
    core.turn("hello")  # the same change is reported once
    assert len([e for e in core.entries("notice") if "outside the app" in e["title"]]) == 1
    # Once the app saves again the file is its own again; a new outside change is reported again.
    core.http.put("/cuts/order", json={"order": list(reversed(cut_ids(core)))}).raise_for_status()
    core.turn("hello")
    assert len([e for e in core.entries("notice") if "outside the app" in e["title"]]) == 1
    core.turn(f"write {project_file} y")
    assert len([e for e in core.entries("notice") if "outside the app" in e["title"]]) == 2


def test_file_system_is_refused(core: Core) -> None:
    core.start()
    assert core.turn("readfile") == "fs: refused"


def test_cancel_ends_the_turn(core: Core) -> None:
    core.start()
    core.say("wait")
    core.until("busy", lambda s: s["state"] == "busy")
    assert core.http.post("/assistant/cancel").status_code == 204
    s = core.until("turn end", lambda s: s["state"] == "ready")
    assert any("cancelled" in e["text"] for e in s["entries"] if e["kind"] == "notice")


def test_agent_error_keeps_the_session(core: Core) -> None:
    core.start()
    core.say("fail")
    s = core.until("turn end", lambda s: s["state"] != "busy")
    assert s["state"] == "ready"
    notice = core.entries("notice")[-1]
    assert notice["title"] == "The agent reported an error" and "no quota left" in notice["text"]
    assert core.turn("hello") == "Hello"


def test_agent_exit_is_an_error_and_stop_works(core: Core) -> None:
    core.start()
    core.say("exit")
    s = core.until("error", lambda s: s["state"] == "error")
    assert "exited" in s["message"]
    core.start()  # a new session after an error
    assert core.stop() == 202
    assert core.status()["state"] == "stopped"


# ------------------------------------------------------------------ the agent's token (no agent needed)


def test_assistant_token_scope() -> None:
    app = create_app(ApiConfig(token="main", allowed_hosts=["127.0.0.1", "localhost", "testserver"]))
    service = app.state.core.assistant
    service._token = "agent-token"  # what start() issues
    with TestClient(app) as client:
        agent = {"Authorization": "Bearer agent-token"}
        assert client.get("/project", headers=agent).status_code == 409  # allowed (no project open)
        assert client.post("/cuts/delete", headers=agent, json={"ids": ["c001"]}).status_code == 401
        assert client.get("/settings", headers=agent).status_code == 401
        assert client.post("/assistant/start", headers=agent, json={"command": ["x"]}).status_code == 401
        assert (
            client.put("/cuts/order", headers=agent, json={"order": []}).status_code == 403
        )  # needs a grant
        forged = {**agent, "X-KomaDirector-Grant": "made-up"}
        assert client.put("/cuts/order", headers=forged, json={"order": []}).status_code == 403
        assert client.get("/project", headers={"Authorization": "Bearer wrong"}).status_code == 401
    service._token = None
    assert service.authorize("agent-token", "GET", "/project", None) is Authorization.DENIED


def test_grant_allows_change_routes() -> None:
    service = AssistantService(lambda e: None)
    service._token = "t"
    service._opening = "o"  # a project is open: changes need one
    order = {"order": ["c002", "c001"]}
    service._grants["g"] = Grant(time.monotonic() + 60, "reorder_cuts", "{}", "", order, opening="o")
    assert service.authorize("t", "PUT", "/cuts/order", "g", {}, order) is Authorization.OK
    service._grants["old"] = Grant(time.monotonic() - 1, "reorder_cuts", "{}", "", order, opening="o")
    assert service.authorize("t", "PUT", "/cuts/order", "old", {}, order) is Authorization.NEEDS_GRANT


def test_a_grant_covers_only_the_approved_tool_call() -> None:
    """The agent holds the assistant token, so it could send something else than it asked approval for."""
    service = AssistantService(lambda e: None)
    service._token = "t"
    service._opening = "o"  # a project is open: changes need one
    gap = {"after": "c001", "before": "c002"}
    key_time = "/keys/{key_id}/time"

    def grant(tool: str, args: dict[str, Any]) -> str:
        service._grants[tool] = Grant(time.monotonic() + 60, tool, "{}", "", args, opening="o")
        return tool

    def call(g: str, method: str, route: str, params: dict[str, str], body: Any) -> Authorization:
        return service.authorize("t", method, route, g, params, body)

    # Other arguments, another key, another route: refused, and the grant is not spent by the attempt.
    # Nor can the record come first: only a change of the grant can be recorded.
    g = grant("set_key_time", {"key_id": "k0001", "time_frames": 12})
    assert call(g, "POST", "/assistant/records", {}, None) is Authorization.NOT_APPROVED
    assert call(g, "PUT", key_time, {"key_id": "k0001"}, {"timeFrames": 99}) is Authorization.NOT_APPROVED
    assert call(g, "PUT", key_time, {"key_id": "k0002"}, {"timeFrames": 12}) is Authorization.NOT_APPROVED
    assert call(g, "POST", "/jobs", {}, {"pluginId": "generate.x"}) is Authorization.NOT_APPROVED
    assert call(g, "PUT", "/cuts/order", {}, {"order": []}) is Authorization.NOT_APPROVED
    # The approved request passes once; then only its record is left, also once.
    assert call(g, "PUT", key_time, {"key_id": "k0001"}, {"timeFrames": 12}) is Authorization.OK
    assert call(g, "PUT", key_time, {"key_id": "k0001"}, {"timeFrames": 12}) is Authorization.NOT_APPROVED
    assert call(g, "POST", "/assistant/records", {}, {}) is Authorization.OK
    assert g not in service._grants  # used up: forgotten
    assert call(g, "POST", "/assistant/records", {}, {}) is Authorization.NEEDS_GRANT

    # A generate job must be the approved plugin, gap, input (prompt and intent included), seed and
    # settings, with no other field.
    job_input = {
        "cut_a": "cuts/a.png",
        "cut_b": "cuts/b.png",
        "prompt": "p",
        "negative_prompt": "n",
        "count": 2,
    }
    args = {**gap, "plugin": "generate.x", "seed": 7, "settings": {"steps": 4}, "input": job_input}
    job = {
        "pluginId": "generate.x",
        "gap": ["c001", "c002"],
        "input": job_input,
        "settings": {"steps": 4},
        "seed": 7,
        "tag": "assistant: gap c001→c002",
    }
    for changed in (
        {"pluginId": "generate.paid"},
        {"gap": ["c002", "c003"]},
        {"input": {**job_input, "count": 16}},
        {"input": {**job_input, "prompt": "something the user never saw"}},
        {"input": {**job_input, "negative_prompt": "something the user never saw"}},
        {"input": {**job_input, "intent": {"description": "unseen"}}},
        {"input": {**job_input, "cut_b": "cuts/other.png"}},
        {"settings": {"steps": 400}},
        {"seed": 8},
        {"tag": "anything"},
        {"plugin_id": "generate.paid"},  # another spelling of a field the API also accepts
        {"previewSettings": {"steps": 400}},
    ):
        g = grant("generate_candidates", args)
        assert call(g, "POST", "/jobs", {}, {**job, **changed}) is Authorization.NOT_APPROVED, changed
    g = grant("generate_candidates", args)
    assert call(g, "POST", "/jobs", {}, job) is Authorization.OK
    assert call(g, "POST", "/jobs", {}, job) is Authorization.NOT_APPROVED  # one job per approval

    # Subdivision takes the chosen list only from the grant and spends it on one key request.
    chosen_route = "/gaps/{after}/{before}/chosen"
    key_route = "/gaps/{after}/{before}/keys"
    seen = ["runs/j1/1.png", "runs/j1/0.png"]
    split = {**gap, "path": "runs/j1/0.png", "time_frames": 0, "chosen": seen}
    g = grant("subdivide_gap", split)
    body = {"path": split["path"], "timeFrames": 0}
    assert call(g, "PUT", chosen_route, gap, {"chosen": seen}) is Authorization.NOT_APPROVED
    assert call(g, "POST", key_route, gap, {**body, "chosen": seen}) is Authorization.NOT_APPROVED
    assert call(g, "POST", key_route, gap, body) is Authorization.OK
    assert call(g, "POST", key_route, gap, body) is Authorization.NOT_APPROVED
    g = grant("subdivide_gap", {**split, "chosen": "not a list"})
    assert call(g, "POST", key_route, gap, body) is Authorization.NOT_APPROVED

    # A body that is no JSON object, or a grant whose arguments lack what the tool always sends.
    g = grant("reorder_cuts", {})
    assert call(g, "PUT", "/cuts/order", {}, {"order": []}) is Authorization.NOT_APPROVED
    g = grant("set_intent", {**gap, "intent": {}, "key_ids": []})
    assert call(g, "PUT", "/gaps/{after}/{before}/intent", gap, None) is Authorization.NOT_APPROVED
    assert call(g, "PUT", "/gaps/{after}/{before}/intent", gap, [1]) is Authorization.NOT_APPROVED
    # The user approves the whole intent; the page's form for single fields is not covered by it.
    fields: dict[str, Any] = {"changes": {"description": "x"}, "was": {"description": ""}}
    for form in (fields, {"intent": {}, "keyIds": [], **fields}):
        assert call(g, "PUT", "/gaps/{after}/{before}/intent", gap, form) is Authorization.NOT_APPROVED


def test_a_drafted_prompt_is_bound_to_the_job_the_grant_started() -> None:
    """draft_gap_prompt: the approved job input exactly, then only that job's answer."""
    from komadirector.assistant.grants import drafted_prompt, prompt_job

    service = AssistantService(lambda e: None)
    service._token = "t"
    service._opening = "o"  # a project is open: changes need one
    jobs: dict[str, dict[str, Any]] = {}
    service.job_view = jobs.get
    gap = {"after": "c001", "before": "c002"}
    args = {
        **gap,
        "plugin": "prompt.x",
        "input": {"cut_a": "a.png", "cut_b": "b.png"},
    }
    service._grants["g"] = Grant(time.monotonic() + 60, "draft_gap_prompt", "{}", "", args, opening="o")
    prompt_route = "/gaps/{after}/{before}/prompt"

    def call(method: str, route: str, params: dict[str, str], body: Any) -> Authorization:
        return service.authorize("t", method, route, "g", params, body)

    job_body = prompt_job(args)
    assert call("POST", "/jobs", {}, {**job_body, "input": {"cut_a": "x.png"}}) is Authorization.NOT_APPROVED
    assert call("POST", "/jobs", {}, {**job_body, "tag": "x"}) is Authorization.NOT_APPROVED
    # The write cannot come before the job (or with a text the agent picked).
    assert call("PUT", prompt_route, gap, {"text": "x", "by": None}) is Authorization.NOT_APPROVED
    assert call("POST", "/jobs", {}, job_body) is Authorization.OK
    service.note("g", lambda effects: effects.runs.append("j1"))  # what the /jobs route notes
    job = {"id": "j1", "state": "running", "pluginId": "prompt.x", "pluginVersion": "1", "data": {}}
    jobs["j1"] = job
    answer = {"text": "rain starts", "by": "prompt.x@1", "negative": "text, blur"}
    assert call("PUT", prompt_route, gap, answer) is Authorization.NOT_APPROVED  # not finished yet
    jobs["j1"] = {
        **job,
        "state": "succeeded",
        "data": {"prompt": "rain starts", "negative_prompt": "text, blur"},
    }
    assert drafted_prompt(jobs["j1"]) == answer
    for forged in (
        {**answer, "text": "something else"},
        {**answer, "by": "me"},
        {**answer, "negative": "something else"},  # not the job's negative prompt
        {**answer, "negative": None},
        {"text": "rain starts", "by": "prompt.x@1"},  # one of the two texts alone
        {"negative": "text, blur"},
    ):
        assert call("PUT", prompt_route, gap, forged) is Authorization.NOT_APPROVED
    assert (
        call("PUT", prompt_route, {"after": "c002", "before": "c003"}, answer) is Authorization.NOT_APPROVED
    )
    assert call("PUT", prompt_route, gap, answer) is Authorization.OK
    assert call("PUT", prompt_route, gap, answer) is Authorization.NOT_APPROVED  # once only
    assert call("POST", "/assistant/records", {}, None) is Authorization.OK


@pytest.mark.parametrize("negative", [None, "", "  \n", 7])
def test_a_draft_without_a_negative_prompt_cannot_write_one(negative: Any) -> None:
    """the gap then keeps its own, and neither a blank nor a text of the agent may replace it."""
    from komadirector.assistant.grants import TOOL_STEPS, Done, drafted_prompt

    data = (
        {"prompt": "rain starts"}
        if negative is None
        else {"prompt": "rain starts", "negative_prompt": negative}
    )
    job = {"id": "j1", "state": "succeeded", "pluginId": "prompt.x", "pluginVersion": "1", "data": data}
    answer = {"text": "rain starts", "by": "prompt.x@1"}
    assert drafted_prompt(job) == answer
    gap = {"after": "c001", "before": "c002"}
    args = {**gap, "plugin": "prompt.x", "input": {}}
    write = TOOL_STEPS["draft_gap_prompt"][1]

    def allowed(body: Any) -> bool:
        return write.allows(write.method, write.route, args, gap, body, Done(changes=1, jobs=(job,)))

    assert allowed(answer)
    for text in ("", "of the agent", negative):
        assert not allowed({**answer, "negative": text})


def test_a_written_prompt_cannot_take_a_negative_prompt_along() -> None:
    """set_gap_prompt was approved for its text only does not widen it."""
    from komadirector.assistant.grants import TOOL_STEPS, Done

    gap = {"after": "c001", "before": "c002"}
    (write,) = TOOL_STEPS["set_gap_prompt"]
    body = {"text": "rain", "by": None}
    for sent, allowed in (
        (body, True),
        ({**body, "negative": "blur"}, False),
        ({**body, "negative": None}, False),
    ):
        assert write.allows(write.method, write.route, {**gap, "text": "rain"}, gap, sent, Done()) is allowed


def test_every_change_route_belongs_to_a_tool_and_only_known_tools_get_grants() -> None:
    import asyncio

    from komadirector.assistant import ASSISTANT_ROUTES, AssistantError, RouteKind
    from komadirector.assistant.approval_rules import RULES, steps_of
    from komadirector.assistant.grants import TOOL_STEPS
    from komadirector.assistant.mcp_server import CHANGE_TOOLS, TOOL_NAMES

    change = {route for route, kind in ASSISTANT_ROUTES.items() if kind is RouteKind.CHANGE}
    covered = {(s.method, s.route) for tool in RULES for s in steps_of(tool) or ()}
    assert covered == change  # a new change route needs a rule, and a rule needs an allowed route
    assert set(RULES) <= set(TOOL_NAMES)
    assert set(RULES) == set(TOOL_STEPS) == set(CHANGE_TOOLS)  # every change tool has its whole rule
    with pytest.raises(AssistantError):
        asyncio.run(AssistantService(lambda e: None).request_grant("delete_everything", {}))


def test_the_api_refuses_what_was_not_approved() -> None:
    app = create_app(ApiConfig(token="main", allowed_hosts=["127.0.0.1", "localhost", "testserver"]))
    service = app.state.core.assistant
    service._token = "agent-token"
    service._grants["g"] = Grant(time.monotonic() + 60, "reorder_cuts", "{}", "", {"order": ["a", "b"]})
    with TestClient(app) as client:
        agent = {"Authorization": "Bearer agent-token", "X-KomaDirector-Grant": "g"}
        # No project is open: a change has no authorized opening, so even the approved body is refused
        # (403) before its grant is looked at, and nothing is reserved or spent.
        for r in (
            client.put("/cuts/order", headers=agent, json={"order": ["b", "a"]}),
            client.put("/keys/k0001/time", headers=agent, json={"timeFrames": 1}),
            client.put("/cuts/order", headers=agent, content=b"{not json"),
            client.put("/cuts/order", headers=agent, json={"order": ["a", "b"]}),
        ):
            assert r.status_code == 403 and "no project is open" in r.text
        assert not service._grants["g"].used and not service._grants["g"].reserved
        r = client.post("/assistant/approve", headers=agent, json={"tool": "rm", "args": {}})
        assert r.status_code == 409
    service._token = None


@pytest.mark.parametrize(
    ("title", "kind", "ours"),
    [
        (f"reorder_cuts ({MCP_SERVER_NAME} MCP Server)", "other", True),
        (f"mcp__{MCP_SERVER_NAME}__get_project", None, True),
        (f"Tool: {MCP_SERVER_NAME}/get_project", "other", True),
        (f"{MCP_SERVER_NAME}.select_gap", "read", True),
        (f"Run python -m {MCP_SERVER_NAME} reorder_cuts", "execute", False),  # a shell command
        ("reorder_cuts", "other", False),  # another server's tool of the same name
        ("Write file", "edit", False),
        # Agent-reported strings that merely contain an app tool's name are not app tools.
        (f"Read mcp__{MCP_SERVER_NAME}__get_project.txt", "read", False),
        (f"grep reorder_cuts ({MCP_SERVER_NAME} MCP Server)", "search", False),
        (f"cat {MCP_SERVER_NAME}.get_project", None, False),
        (f"mcp__{MCP_SERVER_NAME}__rm", "other", False),  # not one of the app's tools
        (f"mcp__{MCP_SERVER_NAME}__reorder_cuts", "execute", False),  # a kind that runs something
    ],
)
def test_app_tool_detection(title: str, kind: str | None, ours: bool) -> None:
    call = ToolCallUpdate(tool_call_id="x", title=title, kind=kind)  # type: ignore[arg-type]
    assert is_app_tool(call) is ours


@pytest.mark.parametrize(
    "form",
    [
        "mcp__{server}__{tool}",
        "{tool} ({server} MCP Server)",
        "{server}.{tool}",
        "{server}/{tool}",
        "{server}__{tool}",
        "{server}: {tool}",
        "Tool: {server}/{tool}",
    ],
)
@pytest.mark.parametrize("tool", ["get_project", "reorder_cuts"])
def test_only_the_present_server_name_marks_an_app_tool(form: str, tool: str) -> None:
    """The name is spelled out: agents see it, so the one sent and the one compared change together.

    The server's former name, and any other, is asked about and never allowed.
    """
    allow = PermissionOption(option_id="yes", name="Allow", kind="allow_once")

    def action(server: str) -> str:
        label = form.format(server=server, tool=tool)
        by_title = ToolCallUpdate(tool_call_id="x", title=label, kind="other")
        by_name = ToolCallUpdate(tool_call_id="x", title="Tool", name=label, kind="other")
        answers = {permission_action(by_title, allow), permission_action(by_name, allow)}
        assert len(answers) == 1
        return answers.pop()

    assert action("komadirector") == "allow"
    for other in ("koma_director", "koma-director", "KomaDirector", "komadirector_", "my_komadirector"):
        assert action(other) == "ask", other


@pytest.mark.parametrize(
    ("app_tool", "has_allow_once", "expected"),
    [
        (False, False, "refuse"),
        (True, False, "refuse"),
        (False, True, "ask"),
        (True, True, "allow"),
    ],
)
def test_agent_permission_action(app_tool: bool, has_allow_once: bool, expected: str) -> None:
    title = f"{MCP_SERVER_NAME}.get_project" if app_tool else "Read a file"
    call = ToolCallUpdate(tool_call_id="x", title=title, kind="read")
    allow = PermissionOption(option_id="yes", name="Allow", kind="allow_once") if has_allow_once else None
    assert permission_action(call, allow) == expected


# ------------------------------------------------------------------ schemas, settings, keys, records


def gap_of(core: Core, after: str, before: str) -> dict[str, Any]:
    def walk(gaps: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [g for gap in gaps for g in [gap, *walk(gap.get("children", []))]]

    gaps = walk(core.http.get("/project").json()["project"]["gaps"])
    return next(g for g in gaps if g["after"] == after and g["before"] == before)


def records(core: Core) -> list[dict[str, Any]]:
    r = core.http.get("/assistant/records")
    assert r.status_code == 200, r.text
    return list(r.json()["records"])


def test_move_cuts_through_tool(core: Core) -> None:
    a, b, c = cut_ids(core)
    args = {"ids": [c, b], "index": 0}
    request = f"tool move_cuts {json.dumps(args)}"
    core.start(grant_probe=("POST", "/cuts/move", {"index": 1}))

    core.say(request)
    approval = core.pending_approval("app")
    assert approval["title"] == "move_cuts"
    assert json.loads(approval["detail"]) == args
    assert cut_ids(core) == [a, b, c]
    assert records(core) == []

    core.decide(approval["id"], True)
    core.until("turn end", lambda s: s["state"] == "ready")
    reply = core.entries("agent")[-1]["text"]
    assert json.loads(reply.removeprefix("result: ")) == [b, c, a], reply
    assert cut_ids(core) == [b, c, a]
    (record,) = records(core)
    assert record["tool"] == "move_cuts"
    assert record["request"] == request and record["args"] == args


def images_in(folder: Path, *names: str) -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        Image.new("RGB", (64, 96), "yellow").save(folder / name)
    return [folder / name for name in names]


def test_import_cuts_through_tool_shows_every_path_and_is_recorded(core: Core, tmp_path: Path) -> None:
    """a folder by path, inserted at an index. The user sees each image and approves those files."""
    before = cut_ids(core)
    folder = tmp_path / "ep01"
    images_in(folder, "p10.png", "p2.png")
    (folder / "notes.txt").write_text("not an image")
    request = f"tool import_cuts {json.dumps({'folder': str(folder), 'index': 1})}"
    core.start(grant_probe=("POST", "/cuts/import", {"files": [str(tmp_path / "cut1.png")]}))

    core.say(request)
    approval = core.pending_approval("app")
    assert approval["title"] == "import_cuts"
    args = {"folder": str(folder.resolve()), "images": ["p2.png", "p10.png"], "index": 1}
    assert json.loads(approval["detail"]) == args
    # A file put into the folder after the user saw the list is not part of the import.
    images_in(folder, "p3.png")
    assert cut_ids(core) == before
    core.decide(approval["id"], True)
    core.until("turn end", lambda s: s["state"] == "ready")

    reply = core.entries("agent")[-1]["text"]
    result = json.loads(reply.removeprefix("result: "))
    new = [c["id"] for c in result["imported"]]
    assert [c["name"] for c in result["imported"]] == ["p2.png", "p10.png"]
    assert [c["index"] for c in result["imported"]] == [1, 2] and result["cutCount"] == 5
    assert cut_ids(core) == [before[0], *new, *before[1:]]
    (record,) = records(core)
    assert record["tool"] == "import_cuts" and record["request"] == request and record["args"] == args
    assert record["cuts"] == new and len(record["outputs"]) == 2


def test_import_cuts_files_and_zip_through_tool(core: Core, tmp_path: Path) -> None:
    import zipfile

    files = images_in(tmp_path / "loose", "b.png", "a.png")
    archive = tmp_path / "cuts.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.write(files[0], "x/2.png")
        zf.write(files[1], "x/10.png")
        zf.writestr("readme.txt", "hi")
    core.start(auto_approve=True)
    before = cut_ids(core)

    reply = core.turn(f"tool import_cuts {json.dumps({'files': [str(f) for f in files]})}")
    assert [c["name"] for c in json.loads(reply.removeprefix("result: "))["imported"]] == ["b.png", "a.png"]
    reply = core.turn(f"tool import_cuts {json.dumps({'zip': str(archive), 'index': 0})}")
    imported = json.loads(reply.removeprefix("result: "))["imported"]
    assert [c["index"] for c in imported] == [0, 1]
    assert len(cut_ids(core)) == len(before) + 4
    detail = json.loads(core.entries("approval")[-1]["detail"])
    assert detail["zip"] == str(archive.resolve()) and detail["images"] == ["x/2.png", "x/10.png"]
    assert len(detail["sha256"]) == 64

    # Paths the user could not place, or nothing to import: the tool says so and nothing is asked.
    for bad in (
        {"files": ["relative.png"]},
        {"folder": str(tmp_path / "empty")},
        {},
        {"files": [], "zip": "x"},
    ):
        (tmp_path / "empty").mkdir(exist_ok=True)
        reply = core.turn(f"tool import_cuts {json.dumps(bad)}")
        assert "error" in reply.lower(), (bad, reply)
    assert len(core.entries("approval")) == 2


def test_import_cuts_grant_covers_the_files_the_user_saw(tmp_path: Path) -> None:
    import zipfile

    from komadirector.assistant.grants import file_sha256, import_body

    service = AssistantService(lambda e: None)
    service._token = "t"
    service._opening = "o"  # a project is open: changes need one

    def grant(args: dict[str, Any]) -> str:
        service._grants["g"] = Grant(time.monotonic() + 60, "import_cuts", "{}", "", args, opening="o")
        return "g"

    def call(body: Any) -> Authorization:
        return service.authorize("t", "POST", "/cuts/import", "g", {}, body)

    folder = tmp_path / "f"
    a, b = images_in(folder, "a.png", "b.png")
    seen = {"folder": str(folder), "images": ["a.png", "b.png"], "index": None}
    assert import_body(seen) == {"files": [str(a), str(b)], "index": None}
    grant(seen)
    for other in (
        {"folder": str(folder), "index": None},  # the folder as it is now, not as the user saw it
        {"files": [str(a)], "index": None},
        {"files": [str(a), str(b), str(tmp_path / "secret.png")], "index": None},
        {"files": [str(a), str(b)], "index": 0},
    ):
        assert call(other) is Authorization.NOT_APPROVED, other
    assert call(import_body(seen)) is Authorization.OK

    archive = tmp_path / "c.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.write(a, "1.png")
    zipped = {"zip": str(archive), "images": ["1.png"], "sha256": file_sha256(archive), "index": 2}
    grant(zipped)
    assert call({"zip": str(archive), "index": 2}) is Authorization.OK
    # The archive changed after the approval: another image in it, or other bytes.
    with zipfile.ZipFile(archive, "a") as zf:
        zf.write(b, "2.png")
    grant(zipped)
    assert call({"zip": str(archive), "index": 2}) is Authorization.NOT_APPROVED
    grant({**zipped, "images": ["1.png", "2.png"]})
    assert call({"zip": str(archive), "index": 2}) is Authorization.NOT_APPROVED
    grant({**zipped, "zip": str(tmp_path / "gone.zip")})
    assert call({"zip": str(tmp_path / "gone.zip"), "index": 2}) is Authorization.NOT_APPROVED


def test_import_cuts_approval_warns_above_the_soft_limit() -> None:
    """the approval says when the import takes the project above 500 cuts; it still imports."""
    from komadirector.assistant.approval_rules import RULES, World
    from komadirector.project.model import Cut, Page, Project

    def words(cuts: int, adding: int, blank: bool = False, pages: int = 0) -> str:
        cut_list = (
            [Cut(id="c000", src="cuts/blank.png", name="blank.png")]
            if blank
            else [Cut(id=f"c{i + 1:03d}", src=f"cuts/c{i + 1:03d}.png") for i in range(cuts)]
        )
        paged = [Page(id=f"p{i}", src=f"pages/p{i}.png", width=10, height=10) for i in range(pages)]
        project = Project(version=11, cuts=cut_list, pages=paged)
        args = {"files": ["a"] * adding, "index": None}
        return RULES["import_cuts"].words(args, World(project))

    assert words(498, 2) == "the list of cuts: adds 2 at the end"
    assert "501 cuts" in words(499, 2) and "500" in words(499, 2)
    # A new project's untouched blank cut is replaced by the import.
    assert "limit" not in words(1, 500, blank=True)
    assert "limit" in words(1, 501, blank=True)
    # An imported page leaves the blank cut to be replaced: it still does not count.
    assert "limit" not in words(1, 500, blank=True, pages=1)


def test_import_cuts_asks_in_accept_edits_and_is_refused_in_plan() -> None:
    assert permissions.decide("accept_edits", "import_cuts", external=False) == "ask"
    assert permissions.decide("manual", "import_cuts", external=False) == "ask"
    assert permissions.decide("auto", "import_cuts", external=False) == "allow"
    assert permissions.decide("plan", "import_cuts", external=False) == "refuse"
    assert "import_cuts" in permissions.IMPORT_TOOLS


def test_draft_gap_prompt_through_tool(core: Core) -> None:
    cut_a, cut_b, _ = core.http.get("/project").raise_for_status().json()["project"]["cuts"]
    a, b = cut_a["id"], cut_b["id"]
    plugin = "prompt.fake-template"
    path = f"/gaps/{a}/{b}/prompt"
    old_prompt = {"text": "Original prompt", "by": None, "negative": "old negative"}
    core.http.put(path, json=old_prompt).raise_for_status()
    core.start(grant_probe=("PUT", path, {"text": "A different draft"}))

    request = f"tool draft_gap_prompt {json.dumps({'after': a, 'before': b, 'plugin_id': plugin})}"
    core.say(request)
    approval = core.pending_approval("app")
    assert approval["title"] == "draft_gap_prompt"
    assert "negative prompt" in approval["writes"]
    approved = {
        "after": a,
        "before": b,
        "plugin": plugin,
        "input": {"cut_a": cut_a["src"], "cut_b": cut_b["src"]},
    }
    assert json.loads(approval["detail"]) == approved
    assert core.http.get("/jobs").raise_for_status().json()["jobs"] == []
    assert gap_of(core, a, b)["prompt"] == old_prompt
    assert records(core) == []

    core.decide(approval["id"], True)
    core.until("turn end", lambda s: s["state"] == "ready")
    reply = core.entries("agent")[-1]["text"]
    (job,) = core.http.get("/jobs").raise_for_status().json()["jobs"]
    assert job["state"] == "succeeded" and job["pluginId"] == plugin, job
    text = job["data"]["prompt"]
    assert text and text != old_prompt["text"]
    by = f"{plugin}@{job['pluginVersion']}"
    negative = job["data"]["negative_prompt"]
    assert negative and negative != old_prompt["negative"]
    answer = {"prompt": text, "by": by, "negative_prompt": negative}
    assert json.loads(reply.removeprefix("result: ")) == answer, reply
    assert gap_of(core, a, b)["prompt"] == {"text": text, "by": by, "negative": negative}
    (record,) = records(core)
    assert record["tool"] == "draft_gap_prompt"
    assert record["request"] == request and record["args"] == approved
    assert record["runs"] == [job["id"]]


@pytest.mark.parametrize("edit", [{"text": "typed meanwhile"}, {"negative": "typed meanwhile"}])
def test_a_draft_does_not_replace_what_the_user_saved_while_it_was_made(
    core: Core, edit: dict[str, str]
) -> None:
    """a change of either text during the job keeps both; one made before the approval does not."""
    a, b, _ = cut_ids(core)
    path = f"/gaps/{a}/{b}/prompt"
    core.start()
    core.say(
        f"tool draft_gap_prompt {json.dumps({'after': a, 'before': b, 'plugin_id': 'prompt.fake-template'})}"
    )
    approval = core.pending_approval("app")
    # While the card waits: the draft may replace these, the user approves with them in place.
    at_start = {"text": "at the approval", "by": None, "negative": "old negative"}
    core.http.put(path, json=at_start).raise_for_status()
    core.http.post("/jobs/pause").raise_for_status()  # the draft takes as long as the test needs
    core.decide(approval["id"], True)
    deadline = time.monotonic() + 30
    while not core.http.get("/jobs").raise_for_status().json()["jobs"]:
        assert time.monotonic() < deadline, "the prompt job was not submitted"
        time.sleep(0.02)
    core.http.put(path, json=edit).raise_for_status()
    core.http.post("/jobs/resume").raise_for_status()
    core.until("turn end", lambda s: s["state"] == "ready")

    assert gap_of(core, a, b)["prompt"] == {**at_start, **edit}
    (job,) = core.http.get("/jobs").raise_for_status().json()["jobs"]
    answer = json.loads(core.entries("agent")[-1]["text"].removeprefix("result: "))
    assert answer["saved"] is False and "Do not save the draft yourself" in answer["reason"]
    assert answer["prompt"] == job["data"]["prompt"]
    assert answer["negative_prompt"] == job["data"]["negative_prompt"]
    assert records(core) == []  # nothing was changed


def test_a_draft_replaces_what_the_user_saved_before_the_approval(core: Core) -> None:
    """the texts compared are the ones the core read as the user approved."""
    a, b, _ = cut_ids(core)
    core.start()
    core.say(
        f"tool draft_gap_prompt {json.dumps({'after': a, 'before': b, 'plugin_id': 'prompt.fake-template'})}"
    )
    approval = core.pending_approval("app")
    edit = {"text": "typed while the card waited", "negative": "also typed"}
    core.http.put(f"/gaps/{a}/{b}/prompt", json=edit).raise_for_status()
    core.decide(approval["id"], True)
    core.until("turn end", lambda s: s["state"] == "ready")
    (job,) = core.http.get("/jobs").raise_for_status().json()["jobs"]
    saved = gap_of(core, a, b)["prompt"]
    assert (saved["text"], saved["negative"]) == (job["data"]["prompt"], job["data"]["negative_prompt"])


def test_a_blank_drafted_negative_prompt_keeps_the_gaps_own(core: Core) -> None:
    """whole way: a plugin that answers a blank one, the MCP tool, the grant and the save."""
    a, b, _ = cut_ids(core)
    (core.record / "blank-negative").touch()  # `recorded_core.py`
    core.http.put(
        f"/gaps/{a}/{b}/prompt", json={"text": "old", "negative": "the user's own"}
    ).raise_for_status()
    core.start(auto_approve=True)
    args = {"after": a, "before": b, "plugin_id": "prompt.fake-template"}
    answer = json.loads(core.turn(f"tool draft_gap_prompt {json.dumps(args)}").removeprefix("result: "))
    (job,) = core.http.get("/jobs").raise_for_status().json()["jobs"]
    assert job["data"]["negative_prompt"].strip() == "" and job["data"]["prompt"]
    assert answer["prompt"] == job["data"]["prompt"] and answer["negative_prompt"] is None
    saved = gap_of(core, a, b)["prompt"]
    assert (saved["text"], saved["negative"]) == (job["data"]["prompt"], "the user's own")
    (record,) = records(core)
    assert record["tool"] == "draft_gap_prompt"


def generate(core: Core, after: str, before: str, **extra: Any) -> dict[str, Any]:
    args = {"after": after, "before": before, "plugin_id": "generate.fake-blend", "count": 2, **extra}
    reply = core.turn(f"tool generate_candidates {json.dumps(args)}")
    return dict(json.loads(reply.removeprefix("result: ")))


@pytest.mark.parametrize("negative", ["blurry, extra fingers", "", "  "])
def test_a_generation_gets_the_saved_negative_prompt_as_in_fill(core: Core, negative: str) -> None:
    """the same gap gives the same job input whoever starts it; the card and get_gap show the text."""
    a, b, _ = cut_ids(core)
    core.http.put(f"/gaps/{a}/{b}/prompt", json={"text": "rain", "negative": negative}).raise_for_status()
    core.start()
    shown = json.loads(core.turn(f"tool get_gap {json.dumps({'after': a, 'before': b})}")[len("result: ") :])
    listed = json.loads(core.turn("tool get_project {}").removeprefix("result: "))["gaps"]
    assert (shown["prompt"], shown["negative_prompt"]) == ("rain", negative)
    assert [g["negative_prompt"] for g in listed] == [negative, ""]

    call = {"after": a, "before": b, "plugin_id": "generate.fake-blend", "count": 2, "seed": 7}
    core.say(f"tool generate_candidates {json.dumps(call)}")
    card = core.pending_approval("app")
    assert json.loads(card["detail"])["input"]["negative_prompt"] == negative
    core.decide(card["id"], True)
    core.until("turn end", lambda s: s["state"] == "ready")
    (by_agent,) = core.http.get("/runs").raise_for_status().json()["runs"]

    images = [c["src"] for c in core.http.get("/project").json()["project"]["cuts"]]
    fill = {  # what Generate in Fill sends (`generationInput` in `FillInspector.tsx`)
        "pluginId": "generate.fake-blend",
        "gap": [a, b],
        "input": {
            "cut_a": images[0],
            "cut_b": images[1],
            "intent": None,
            "prompt": "rain",
            "negative_prompt": negative,
            "count": 2,
        },
        "seed": 7,
    }
    job = core.http.post("/jobs", json=fill).raise_for_status().json()["id"]
    deadline = time.monotonic() + 30
    while core.http.get(f"/jobs/{job}").json()["state"] != "succeeded":
        assert time.monotonic() < deadline, "the job did not succeed"
        time.sleep(0.05)
    by_user = core.http.get(f"/runs/{job}").raise_for_status().json()
    assert by_agent["input"]["negative_prompt"] == negative
    assert by_agent["input"] == by_user["input"]


@pytest.mark.parametrize("uses_intent", [True, False])
def test_a_generation_gets_the_saved_intent_and_timing_as_in_fill(core: Core, uses_intent: bool) -> None:
    """the card shows what is sent, and it is what Generate in Fill sends for the same gap."""
    if not uses_intent:
        (core.record / "no-intent").touch()  # `recorded_core.py`
    a, b, _ = cut_ids(core)
    core.start(auto_approve=True)
    made = generate(core, a, b)["candidates"]
    core.http.put(f"/gaps/{a}/{b}/chosen", json={"chosen": made}).raise_for_status()
    folder = core.http.get("/project").json()["folder"]
    core.http.post("/timeline/build", json={"folder": folder}).raise_for_status()
    steps = [{"at": 0.125, "text": "looks up"}]
    intent = {"description": "she turns", "steps": steps, "camera": "", "keep": ["hat"], "avoid": []}
    core.http.put(f"/gaps/{a}/{b}/prompt", json={"text": "rain", "negative": "fog"}).raise_for_status()
    core.http.put(f"/gaps/{a}/{b}/intent", json={"intent": intent}).raise_for_status()

    core.choose("manual")
    call = {"after": a, "before": b, "plugin_id": "generate.fake-blend", "count": 2, "seed": 7}
    core.say(f"tool generate_candidates {json.dumps(call)}")
    card = core.pending_approval("app")
    core.decide(card["id"], True)
    core.until("turn end", lambda s: s["state"] == "ready")
    project = core.http.get("/project").json()["project"]
    items = {item["ref"]: item for item in project["timeline"]}
    start = items[a]["timeFrames"] + items[a]["durationFrames"]
    end, fps = items[b]["timeFrames"], project["settings"]["fps"]
    assert end > start
    added = "" if uses_intent else "\nshe turns\nAt 13%: looks up\nKeep: hat"
    fill = {
        "cut_a": project["cuts"][0]["src"],
        "cut_b": project["cuts"][1]["src"],
        "intent": intent,
        "timing": {
            "time_sec": (start + (end - start) * 0.125) / fps,
            "prev_time_sec": start / fps,
            "next_time_sec": end / fps,
        },
        "prompt": f"rain{added}",
        "negative_prompt": "fog",
        "count": 2,
    }
    assert json.loads(card["detail"])["input"] == fill
    runs = core.http.get("/runs").raise_for_status().json()["runs"]
    assert fill.items() <= next(run for run in runs if run["seed"] == 7)["input"].items()


def test_list_plugins_describes_each_parameter(core: Core) -> None:
    core.start()
    reply = core.turn('tool list_plugins {"role": "generate"}')
    plugins = {p["id"]: p for p in json.loads(reply.removeprefix("result: "))}
    noise = plugins["generate.fake-blend"]["parameters"]["noise"]
    assert noise["minimum"] == 0 and noise["maximum"] == 0.5 and noise["default"] == 0.06
    assert noise["type"] == "number" and "texture" in noise["description"]
    one = json.loads(
        core.turn('tool list_plugins {"plugin_id": "generate.fake-blend"}').removeprefix("result: ")
    )
    assert [p["id"] for p in one] == ["generate.fake-blend"]


def test_agent_changes_one_parameter_and_the_record_keeps_the_request(core: Core, tmp_path: Path) -> None:
    """Done-when: the agent reads a schema, changes one parameter, the change is recorded."""
    core.start(auto_approve=True)
    a, b, _ = cut_ids(core)
    first = generate(core, a, b, seed=7)
    assert first["comparedWith"] == "plugin defaults" and first["changedSettings"] == {}

    request = f"retune {a} {b} generate.fake-blend noise 0.2"
    reply = core.turn(request)
    result = json.loads(reply.removeprefix("retuned: "))
    assert result["seed"] == 7
    assert result["comparedWith"] == first["run"]
    assert result["changedSettings"] == {"noise": {"from": 0.06, "to": 0.2}}
    titles = [e["title"] for e in core.entries("tool")]
    assert any("list_plugins" in t for t in titles) and any("get_gap" in t for t in titles)

    record = records(core)[-1]
    assert record["tool"] == "generate_candidates"
    assert record["request"] == request
    assert record["agent"] == "fake-acp-agent 0.0.1"
    assert record["baseRun"] == first["run"]
    assert record["settingsDiff"] == {"noise": {"before": 0.06, "after": 0.2}}
    assert record["runs"] == [result["run"]] and record["outputs"] == result["candidates"]
    assert record["args"]["settings"]["noise"] == 0.2
    # Stored in the project next to the run records, which stay readable.
    project = tmp_path / "project"
    assert (project / "runs" / "assistant" / f"{record['id']}.json").is_file()
    assert {r["id"] for r in core.http.get("/runs").json()["runs"]} == {first["run"], result["run"]}
    # The run the agent compared against is visible in get_gap with its full settings.
    gap = json.loads(core.turn(f'tool get_gap {{"after": "{a}", "before": "{b}"}}').removeprefix("result: "))
    assert [r["settings"]["noise"] for r in gap["recentRuns"]] == [0.06, 0.2]


def test_compare_runs_reports_what_differs(core: Core) -> None:
    core.start(auto_approve=True)
    a, b, _ = cut_ids(core)
    one = generate(core, a, b, seed=1)
    two = generate(core, a, b, seed=2, settings={"spread": 0.3})
    reply = core.turn(f"tool compare_runs {json.dumps({'run_a': one['run'], 'run_b': two['run']})}")
    diff = json.loads(reply.removeprefix("result: "))
    assert diff["seed"] == {"a": 1, "b": 2}
    assert diff["settings"] == {"spread": {"a": 0.6, "b": 0.3}}
    assert diff["same"] is False
    assert two["changedSettings"] == {"spread": {"from": 0.6, "to": 0.3}}


def test_subdivide_accept_and_time_keys(core: Core) -> None:
    core.start(auto_approve=True)
    a, b, _ = cut_ids(core)
    candidates = generate(core, a, b, seed=3)["candidates"]

    # accept_as_key needs a chosen candidate; subdivide_gap chooses it itself.
    reply = core.turn(f"tool accept_as_key {json.dumps({'after': a, 'before': b, 'path': candidates[0]})}")
    assert "not chosen" in reply
    args = {"after": a, "before": b, "path": candidates[0], "time_frames": 12}
    split = json.loads(core.turn(f"tool subdivide_gap {json.dumps(args)}").removeprefix("result: "))
    key = split["key"]
    assert split["timeFrames"] == 12
    assert split["childGaps"] == [{"after": a, "before": key}, {"after": key, "before": b}]
    assert gap_of(core, a, b)["chosen"] == [candidates[0]]
    project = core.http.get("/project").json()["project"]
    assert [(k["id"], k["timeFrames"], k["source"]) for k in project["keys"]] == [(key, 12, candidates[0])]

    # The child gap is filled the same way (its key end is the accepted candidate), then split again.
    child = generate(core, a, key, seed=4)["candidates"]
    assert gap_of(core, a, key)["runs"][0]["seed"] == 4
    core.turn(f"tool choose_candidates {json.dumps({'after': a, 'before': key, 'paths': [child[1]]})}")
    deeper = json.loads(
        core.turn(
            f"tool accept_as_key {json.dumps({'after': a, 'before': key, 'path': child[1]})}"
        ).removeprefix("result: ")
    )
    assert deeper["timeFrames"] == 6
    keys = core.http.get("/project").json()["project"]["keys"]
    assert [k["depth"] for k in keys] == [0, 1] and deeper["key"] == keys[1]["id"]

    before = core.http.get("/project").json()["project"]
    for tool in ("accept_as_key", "subdivide_gap"):
        args = {"after": a, "before": b, "path": candidates[1]}
        assert "already split" in core.turn(f"tool {tool} {json.dumps(args)}")
    assert core.http.get("/project").json()["project"] == before

    assert deeper["key"] in core.turn(f'tool set_key_time {{"key_id": "{key}", "time_frames": 6}}')
    moved = json.loads(
        core.turn(f'tool set_key_time {{"key_id": "{key}", "time_frames": 8}}').removeprefix("result: ")
    )
    assert moved == {"key": key, "timeFrames": 8}
    assert core.http.get("/project").json()["project"]["keys"][0]["timeFrames"] == 8
    missing = core.turn('tool set_key_time {"key_id": "k9999", "time_frames": 1}')
    assert "the key is not in the project" in missing

    summary = json.loads(core.turn("tool get_project {}").removeprefix("result: "))
    assert [k["id"] for k in summary["keys"]] == [key, deeper["key"]]
    assert [(c["after"], c["before"]) for c in summary["gaps"][0]["children"]] == [(a, key), (key, b)]

    tools = [r["tool"] for r in records(core)]
    assert tools.count("subdivide_gap") == 1 and tools.count("accept_as_key") == 1
    assert records(core)[-1]["keys"] == [key]


def test_set_intent_with_step_key_links(core: Core) -> None:
    core.start(auto_approve=True)
    a, b, _ = cut_ids(core)
    candidates = generate(core, a, b, seed=3)["candidates"]
    split = {"after": a, "before": b, "path": candidates[0], "time_frames": 12}
    key = json.loads(core.turn(f"tool subdivide_gap {json.dumps(split)}").removeprefix("result: "))["key"]

    request = {
        "after": a,
        "before": b,
        "description": " The cat jumps onto the table. ",
        "steps": [
            {"at": 0.8, "text": "lands"},
            {"at": 0.4, "text": "in the air", "key_id": key},
        ],
        "camera": "slow pan left",
        "keep": ["red collar", " "],
        "avoid": ["text"],
    }
    reply = json.loads(core.turn(f"tool set_intent {json.dumps(request)}").removeprefix("result: "))
    expected = {
        "description": "The cat jumps onto the table.",
        "steps": [{"at": 0.4, "text": "in the air"}, {"at": 0.8, "text": "lands"}],  # in time order
        "camera": "slow pan left",
        "keep": ["red collar"],
        "avoid": ["text"],
    }
    assert reply["intent"] == expected and reply["keyIds"] == [key, None]
    saved = gap_of(core, a, b)
    assert saved["intent"] == expected and saved["intentKeyIds"] == [key, None]
    summary = core.turn(f'tool get_gap {{"after": "{a}", "before": "{b}"}}')
    assert json.loads(summary.removeprefix("result: "))["intent"] == expected

    record = records(core)[-1]
    assert record["tool"] == "set_intent" and record["request"].startswith("tool set_intent")
    assert record["keys"] == [key]
    assert set(record["settingsDiff"]) == {"description", "steps", "camera", "keep", "avoid", "keyIds"}
    assert record["settingsDiff"]["keyIds"] == {"before": [], "after": [key, None]}

    # Changing one field leaves only that field in the diff; the agent re-sends the rest.
    again = {**request, "camera": "static"}
    reply = json.loads(core.turn(f"tool set_intent {json.dumps(again)}").removeprefix("result: "))
    assert reply["changed"] == ["camera"]
    assert records(core)[-1]["settingsDiff"] == {"camera": {"before": "slow pan left", "after": "static"}}

    # A step may only link to a key of this gap.
    other = {"after": b, "before": cut_ids(core)[2], "steps": [{"at": 0.5, "text": "x", "key_id": key}]}
    assert "must belong to this gap" in core.turn(f"tool set_intent {json.dumps(other)}")

    # The stored intent goes into the generate job's input (and so into its run record).
    run = generate(core, a, b, seed=9)["run"]
    assert core.http.get(f"/runs/{run}").json()["input"]["intent"]["camera"] == "static"


def test_set_intent_denied_changes_nothing(core: Core) -> None:
    core.start()
    a, b, _ = cut_ids(core)
    core.say(f'tool set_intent {{"after": "{a}", "before": "{b}", "description": "rain"}}')
    entry = core.pending_approval("app")
    assert entry["title"] == "set_intent" and "rain" in entry["detail"]
    core.decide(entry["id"], False)
    core.until("turn end", lambda s: s["state"] == "ready")
    assert "denied" in core.entries("agent")[-1]["text"]
    gaps = core.http.get("/project").json()["project"]["gaps"]
    assert all(g.get("intent") is None for g in gaps)
    assert records(core) == []


def test_denied_change_leaves_no_record(core: Core) -> None:
    core.start()
    a, b, _ = cut_ids(core)
    core.say(f'tool set_gap_prompt {{"after": "{a}", "before": "{b}", "text": "x"}}')
    core.decide(core.pending_approval("app")["id"], False)
    core.until("turn end", lambda s: s["state"] == "ready")
    assert records(core) == []
    # The UI's own token cannot write records either: a record needs the grant of a change.
    r = core.http.post("/assistant/records", json={"args": {}})
    assert r.status_code == 409


def test_images_attached_to_a_message_reach_the_agent(core: Core, tmp_path: Path) -> None:
    core.start()
    photo = tmp_path / "sketch.png"
    Image.new("RGB", (3000, 1000), "white").save(photo)
    clear = tmp_path / "overlay.png"
    Image.new("RGBA", (40, 40), (0, 0, 0, 0)).save(clear)
    r = core.prompt({"text": "images", "images": [str(photo), str(clear)]})
    assert r.status_code == 204, r.text
    core.until("turn end", lambda s: s["state"] == "ready")
    assert core.entries("agent")[-1]["text"] == "images: 2 image/jpeg image/png"
    assert core.entries("user")[-1]["attachments"] == ["sketch.png", "overlay.png"]
    assert core.entries("user")[-1]["attachmentPaths"] == [str(photo), str(clear)]

    for bad in ("relative.png", str(tmp_path / "missing.png"), str(Path(__file__))):
        r = core.http.post("/assistant/prompt", json={"text": "images", "images": [bad]})
        assert r.status_code == 409, (bad, r.text)
    r = core.http.post("/assistant/prompt", json={"text": "images", "images": [str(photo)] * 5})
    assert r.status_code == 422


def hold_message(core: Core, tmp_path: Path) -> tuple[dict[str, Any], Callable[[threading.Event], bool]]:
    """A message whose image step the core holds while the file `hold` exists, and its limit.

    The limit is over once the core is in that step, not after some time: a loaded machine changes nothing.
    """
    core.start()
    panel = tmp_path / "panel.png"
    Image.new("RGB", (8, 8), "white").save(panel)
    (core.record / "hold").touch()

    def limit_over(answered: threading.Event) -> bool:
        while not (core.record / "held").exists():
            if answered.wait(0.05):
                return False
        return True

    return {"text": "images", "images": [str(panel)]}, limit_over


def test_a_message_answered_after_its_limit_fails_as_late(core: Core, tmp_path: Path) -> None:
    body, limit_over = hold_message(core, tmp_path)
    with pytest.raises(AssertionError) as caught:
        core.prompt(body, limit_over=limit_over, after_stacks=(core.record / "hold").unlink)
    text = str(caught.value)
    assert text.startswith("ANSWERED LATE: POST /assistant/prompt with 204")
    assert "held_image_block" in text  # the stacks name the step
    assert "assistant agent started" in text  # the end of the core's log


def test_a_message_without_an_answer_fails_as_not_answered(core: Core, tmp_path: Path) -> None:
    body, limit_over = hold_message(core, tmp_path)
    try:
        with pytest.raises(httpx.ReadTimeout) as caught:
            # Held until the end, so the answer cannot come however long this waits.
            core.prompt(body, limit_over=limit_over, give_up=1)
    finally:
        (core.record / "hold").unlink()
    text = "\n".join(caught.value.__notes__)
    assert text.startswith("NOT ANSWERED: POST /assistant/prompt")
    assert "held_image_block" in text


def test_an_agent_ready_after_its_limit_fails_as_late(core: Core) -> None:
    hold = core.record / "hold-agent"
    hold.touch()
    with pytest.raises(AssertionError) as caught:
        # The limit is over once the agent is held, not after some time.
        core.start(limit_over=lambda _: (core.record / "held-agent").exists(), after_stacks=hold.unlink)
    text = str(caught.value)
    assert text.startswith("READY LATE: the agent after")
    assert "hold_agent" in text  # the agent's stacks name the step


def test_an_agent_that_is_never_ready_fails_as_not_ready(core: Core) -> None:
    hold = core.record / "hold-agent"
    hold.touch()
    try:
        with pytest.raises(AssertionError) as caught:
            # Held until the end, so it cannot be ready however long this waits.
            core.start(limit_over=lambda _: (core.record / "held-agent").exists(), give_up=1)
    finally:
        hold.unlink()
    text = str(caught.value)
    assert text.startswith("NOT READY: the agent after")
    assert "hold_agent" in text
    assert "assistant agent started" in text  # the end of the core's log


def test_a_record_that_cannot_be_read_says_so(tmp_path: Path) -> None:
    assert "could not be read: FileNotFoundError" in core_stacks(tmp_path / "missing")
    assert "no log file" in core_log_tail(tmp_path / "missing")


def test_image_block_is_scaled_down(tmp_path: Path) -> None:
    import base64
    import io

    from komadirector.assistant.service import IMAGE_MAX_SIDE, _image_block

    path = tmp_path / "big.jpg"
    Image.new("RGB", (4000, 2000), "red").save(path)
    block = _image_block(path)
    with Image.open(io.BytesIO(base64.b64decode(block.data))) as decoded:
        assert max(decoded.size) == IMAGE_MAX_SIDE and block.mime_type == "image/jpeg"


def test_records_come_from_the_core_not_from_the_agent(tmp_path: Path) -> None:
    """the record takes args from the grant and runs, outputs and keys from the core's routes."""
    app = create_app(ApiConfig(token="main", allowed_hosts=["127.0.0.1", "localhost", "testserver"]))
    service = app.state.core.assistant
    with TestClient(app) as client:
        main = {"Authorization": "Bearer main"}
        client.post("/project/create", headers=main, json={"folder": str(tmp_path / "p")}).raise_for_status()
        images = []
        for i in range(2):
            Image.new("RGB", (8, 8), "red").save(path := tmp_path / f"c{i}.png")
            images.append(str(path))
        client.post("/cuts/import", headers=main, json={"files": images}).raise_for_status()
        order = list(
            reversed([c["id"] for c in client.get("/project", headers=main).json()["project"]["cuts"]])
        )
        service._token = "agent-token"
        service._grants["g"] = Grant(
            time.monotonic() + 60,
            "reorder_cuts",
            "{}",
            "asked",
            {"order": order},
            opening=service._opening,
        )
        issued(service, service._grants["g"])
        agent = {"Authorization": "Bearer agent-token", "X-KomaDirector-Grant": "g"}
        forged = {"args": {"order": ["x"]}, "runs": ["r1"], "outputs": ["runs/r1/0.png"], "keys": ["k9"]}
        # Nothing to record before the change.
        assert client.post("/assistant/records", headers=agent, json=forged).status_code == 403
        assert client.put("/cuts/order", headers=agent, json={"order": order}).status_code == 200
        r = client.post("/assistant/records", headers=agent, json=forged)
        assert r.status_code == 200, r.text
        record = r.json()
        assert record["tool"] == "reorder_cuts" and record["request"] == "asked"
        assert record["args"] == {"order": order}
        assert record["runs"] == [] and record["outputs"] == [] and record["keys"] == []
        assert record["settingsDiff"] == {} and record["baseRun"] is None
        assert client.post("/assistant/records", headers=agent).status_code == 403  # once per grant
    service._token = None


def test_approval_arguments_are_bounded_and_shown_in_full() -> None:
    """oversized args are refused: what the grant is bound to is shown whole."""
    import asyncio

    from komadirector.assistant import AssistantError
    from komadirector.assistant.grants import MAX_ARGS_CHARS
    from komadirector.assistant.service import MAX_DETAIL_CHARS, _approval_detail

    app = create_app(ApiConfig(token="main", allowed_hosts=["127.0.0.1", "localhost", "testserver"]))
    with TestClient(app) as client:
        main = {"Authorization": "Bearer main"}
        big = {"after": "a", "before": "b", "text": "x" * MAX_ARGS_CHARS}
        r = client.post("/assistant/approve", headers=main, json={"tool": "set_gap_prompt", "args": big})
        assert r.status_code == 422, r.text
        fits = {**big, "text": "x" * 1000}
        r = client.post("/assistant/approve", headers=main, json={"tool": "set_gap_prompt", "args": fits})
        assert r.status_code == 200 and r.json() == {
            "granted": False,
            "grant": None,
            "reason": None,
        }  # no agent running
    with pytest.raises(AssistantError, match="longer than"):
        asyncio.run(AssistantService(lambda e: None).request_grant("set_gap_prompt", big))

    # An app tool's arguments are never cut short, even a long list that indentation would blow up.
    order = {"order": [f"c{i:04d}" for i in range(3500)]}
    assert len(json.dumps(order)) <= MAX_ARGS_CHARS
    assert json.loads(_approval_detail(order)) == order
    text = {"text": "y" * (MAX_ARGS_CHARS - 20)}
    assert json.loads(_approval_detail(text)) == text
    # The agent's own requests can be longer: then the entry says how much it leaves out.
    long = "z" * (MAX_DETAIL_CHARS + 123)
    assert _approval_detail(long).endswith("123 more characters not shown. Deny if you need to see them.")


def test_a_long_prompt_is_shown_in_full_before_approval(core: Core) -> None:
    core.start()
    a, b, _ = cut_ids(core)
    text = "rain " * 400 + "and then the end"
    core.say(f"tool set_gap_prompt {json.dumps({'after': a, 'before': b, 'text': text})}")
    entry = core.pending_approval("app")
    assert json.loads(entry["detail"]) == {"after": a, "before": b, "text": text}
    core.decide(entry["id"], True)
    core.until("turn end", lambda s: s["state"] == "ready")
    assert gap_of(core, a, b)["prompt"]["text"] == text
    assert records(core)[-1]["args"] == {"after": a, "before": b, "text": text}


def test_record_route_needs_a_grant_for_the_agent_token() -> None:
    app = create_app(ApiConfig(token="main", allowed_hosts=["127.0.0.1", "localhost", "testserver"]))
    service = app.state.core.assistant
    service._token = "agent-token"
    with TestClient(app) as client:
        agent = {"Authorization": "Bearer agent-token"}
        assert client.post("/assistant/records", headers=agent, json={}).status_code == 403
        assert client.get("/assistant/records", headers=agent).status_code == 409  # allowed, no project
        assert client.put("/keys/k0001/time", headers=agent, json={"timeFrames": 1}).status_code == 403
        assert client.get("/runs/x", headers=agent).status_code == 409  # allowed, no project
    service._token = None


def test_settings_diff_and_parameters() -> None:
    from komadirector.assistant.mcp_server import _parameters
    from komadirector.assistant.records import settings_diff

    diff = settings_diff({"a": 1, "b": 2, "gone": 0}, {"a": 1, "b": 3, "new": True})
    assert {k: (v.before, v.after) for k, v in diff.items()} == {
        "b": (2, 3),
        "gone": (0, None),
        "new": (None, True),
    }
    schema = {
        "$defs": {"Mode": {"enum": ["x", "y"], "type": "string"}},
        "properties": {
            "mode": {"$ref": "#/$defs/Mode", "default": "x", "description": "Mode"},
            "limit": {"anyOf": [{"type": "integer", "minimum": 1}, {"type": "null"}], "default": None},
            "name": {"type": "string", "title": "Name"},
        },
        "required": ["name"],
    }
    assert _parameters(schema) == {
        "mode": {"type": "string", "description": "Mode", "default": "x", "enum": ["x", "y"]},
        "limit": {"type": "integer", "default": None, "minimum": 1, "nullable": True},
        "name": {"type": "string", "required": True},
    }


WRONG: list[Any] = [5, True, "s", 1.5, [5], [None, "s"], [[]], {"a": 1}, None]
"""JSON values that are no list of schemas."""


@pytest.mark.parametrize("wrong", WRONG, ids=repr)
@pytest.mark.parametrize("where", ["anyOf", "$defs", "a definition", "$ref"])
def test_a_malformed_setting_leaves_the_agents_plugin_list_whole(where: str, wrong: Any) -> None:
    from komadirector.assistant.mcp_server import CoreApi, build_server

    setting: dict[str, Any] = {"type": "integer", "default": 3}
    schema: dict[str, Any] = {"properties": {"s": setting}}
    if where in ("anyOf", "$ref"):
        setting[where] = wrong
    else:
        setting["$ref"] = "#/$defs/D"
        schema["$defs"] = wrong if where == "$defs" else {"D": wrong}
    good = {"properties": {"n": {"anyOf": [{"type": "string"}, {"type": "null"}]}}}

    def plugin(plugin_id: str, settings: dict[str, Any]) -> dict[str, Any]:
        return {"id": plugin_id, "role": "generate", "version": "1", "settingsSchema": settings}

    def answer(request: httpx.Request) -> httpx.Response:
        both = [plugin("generate.odd", schema), plugin("generate.good", good)]
        return httpx.Response(200, json={"plugins": both})

    server = build_server(CoreApi("http://core", "token", httpx.MockTransport(answer)))
    result: Any = asyncio.run(server.call_tool("list_plugins", {}))
    odd, fine = json.loads(result.content[0].text)
    assert fine["parameters"] == {"n": {"type": "string", "nullable": True}}
    assert (odd["id"], odd["parameters"]["s"]["type"]) == ("generate.odd", "integer")
    assert odd["parameters"]["s"]["default"] == 3


ONCE = ("allow_once", "reject_once")
ALWAYS = ("allow_always", "reject_always")


@pytest.mark.parametrize(
    ("offered", "answer", "chosen"),
    [
        # The user's answer maps to the option of exactly the same kind.
        (ONCE + ALWAYS, True, "allow_once"),
        (ONCE + ALWAYS, False, "reject_once"),
        (ONCE + ALWAYS, None, None),
        (ONCE, True, "allow_once"),
        (ONCE, False, "reject_once"),
        (ONCE, None, None),
        # An "always" option never stands in for a one-time answer: the request is cancelled instead.
        (("allow_once", "reject_always"), False, None),
        (("allow_once", "allow_always", "reject_always"), True, "allow_once"),
        (("allow_once",), False, None),
        # No one-time approval offered: the user is not asked, the request is refused once (or cancelled).
        (("allow_always", "reject_once"), True, "reject_once"),
        (("allow_always", "reject_once"), False, "reject_once"),
        (ALWAYS, True, None),
        (ALWAYS, False, None),
        ((), True, None),
    ],
)
@pytest.mark.parametrize("app_tool", [False, True])
def test_agent_permission_maps_the_users_answer_exactly(
    offered: tuple[str, ...], answer: bool | None, chosen: str | None, app_tool: bool
) -> None:
    import asyncio

    from acp.schema import AllowedOutcome, PermissionOption

    service = AssistantService(lambda e: None)
    service._thread = AssistantThread(None, 1)  # a running thread asks; a retired one refuses
    asked: list[str] = []

    async def ask(
        thread: object, source: str, title: str, detail: str, external: bool = False, **_: object
    ) -> tuple[bool | None, bool]:
        asked.append(title)
        return answer, False

    service._ask = ask  # type: ignore[method-assign]
    options = [PermissionOption(option_id=kind, name=kind, kind=kind) for kind in offered]  # type: ignore[arg-type]
    title = f"set_gap_prompt ({MCP_SERVER_NAME} MCP Server)" if app_tool else "Run a shell command"
    tool_call = ToolCallUpdate(tool_call_id="t1", title=title, kind="other" if app_tool else "execute")
    response = asyncio.run(service._on_permission(service._thread, tool_call, options))
    outcome = response.outcome
    selected = outcome.option_id if isinstance(outcome, AllowedOutcome) else None
    if "allow_once" not in offered:
        # Refused without asking whatever the user would have said, and the thread says why.
        assert asked == []
        assert selected == ("reject_once" if "reject_once" in offered else None)
        assert service._entries[-1].kind == "notice"
    elif app_tool:
        assert asked == [] and selected == "allow_once"  # the app's own tools ask through grants
    else:
        assert asked == [title] and selected == chosen
    assert selected not in ALWAYS


# ------------------------------------------------------------------ project switch scoping (scenario B2)


def test_grant_is_bound_to_project_session() -> None:
    """A grant issued for project session A is refused once the open project switches to B or closes."""
    service = AssistantService(lambda e: None)
    service._token = "t"
    service._opening = "session-a"
    order = {"order": ["c002", "c001"]}
    service._grants["g"] = Grant(time.monotonic() + 60, "reorder_cuts", "{}", "", order, opening="session-a")
    service._opening = "session-b"
    assert service.authorize("t", "PUT", "/cuts/order", "g", {}, order) is Authorization.NOT_APPROVED
    service._opening = None  # closed: no authorized opening to change
    assert service.authorize("t", "PUT", "/cuts/order", "g", {}, order) is Authorization.NO_PROJECT
    service._opening = "session-a"
    assert service.authorize("t", "PUT", "/cuts/order", "g", {}, order) is Authorization.OK


def test_request_grant_refused_if_project_switches_while_waiting() -> None:
    """If the user switches projects while an approval is pending, no grant is issued for the new project."""
    import asyncio

    service = AssistantService(lambda e: None)
    service._state = "busy"
    service._token = "t"
    service._opening = "session-a"
    service._thread = AssistantThread("session-a", 1)  # live: only the opening differs at the answer

    async def ask(
        thread: object, source: str, title: str, detail: str, external: bool = False, **k: Any
    ) -> tuple[bool | None, bool]:
        # Simulate a project switch happening before the approval resolves.
        service._opening = "session-b"
        card: ToolCard = k["card"]
        card.outcome = card.issue(True)  # the user's answer: Always allow
        return True, True

    service._ask = ask  # type: ignore[method-assign]
    service.approval_world = lambda: world_of("c001", "c002")
    grant, reason = asyncio.run(
        service.request_grant("set_gap_prompt", {"after": "c001", "before": "c002", "text": "hi"})
    )
    assert grant is None and reason is None
    assert service._grants == {}
    assert "set_gap_prompt" not in service._always_tools


def _create_project_b(core: Core, tmp_path: Path, name: str = "projectB") -> list[str]:
    folder = tmp_path / name
    core.http.post("/project/create", json={"folder": str(folder)}).raise_for_status()
    imgs = []
    for i, colour in enumerate(["white", "black"]):
        path = tmp_path / f"{name}_{i}.png"
        Image.new("RGB", (64, 96), colour).save(path)
        imgs.append(str(path))
    core.http.post("/cuts/import", json={"files": imgs}).raise_for_status()
    return cut_ids(core)


def test_project_switch_stops_auto_agent_and_protects_new_project(core: Core, tmp_path: Path) -> None:
    """An agent started in project A with Auto mode is stopped on switch to B,
    its grants/mode are reset, A's thread stays in A, and B is never modified without approval."""
    project_a = core.http.get("/project").json()["folder"]
    a_ids = cut_ids(core)
    core.start(mode="auto")
    assert "saved" in core.turn(
        "tool set_gap_prompt " + json.dumps({"after": a_ids[0], "before": a_ids[1], "text": "prompt A"})
    )

    # Switch to project B while A's agent is alive in Auto mode.
    b_ids = _create_project_b(core, tmp_path, "projectB_auto")

    status = core.status()
    assert status["state"] == "stopped"
    assert status["mode"] == "manual"
    assert status["autoApprove"] is False
    assert status["threadId"] is None
    assert status["entries"] == []

    # Prompting the stopped agent of A is refused.
    r = core.http.post(
        "/assistant/prompt",
        json={
            "text": "tool set_gap_prompt "
            + json.dumps({"after": b_ids[0], "before": b_ids[1], "text": "written by A"})
        },
    )
    assert r.status_code == 409

    # Project B has no prompt and no assistant records, and no threads from A.
    b_view = core.http.get("/project").json()
    b_gap = next((g for g in b_view["project"]["gaps"] if g["after"] == b_ids[0]), None)
    assert b_gap is None or (b_gap.get("prompt") or {}).get("text", "") == ""
    assert core.http.get("/assistant/records").json()["records"] == []
    assert core.http.get("/assistant/threads").json()["threads"] == []

    # Reopening A still has A's saved thread.
    core.http.post("/project/open", json={"folder": project_a}).raise_for_status()
    assert len(core.http.get("/assistant/threads").json()["threads"]) == 1


def test_a_mode_cached_from_an_earlier_project_starts_manual(core: Core, tmp_path: Path) -> None:
    """the client sends the Auto or Accept edits it cached in project A when it starts an agent in
    project B. The core honours those modes only when chosen in the open project session."""
    for mode in ("auto", "accept_edits"):
        core.choose(mode)
        b_ids = _create_project_b(core, tmp_path, f"projectB_cached_{mode}")
        r = core.http.post("/assistant/start", json={"command": FAKE_AGENT, "mode": mode})
        assert r.status_code == 200, r.text
        assert core.until("ready", lambda s: s["state"] == "ready")["mode"] == "manual"
        core.say("tool set_gap_prompt " + json.dumps({"after": b_ids[0], "before": b_ids[1], "text": "b"}))
        core.decide(core.pending_approval("app")["id"], allow=False)
        core.until("turn end", lambda s: s["state"] == "ready")
        assert core.stop() == 202
    # Older clients' autoApprove is the same as mode auto.
    r = core.http.post("/assistant/start", json={"command": FAKE_AGENT, "autoApprove": True})
    assert r.status_code == 200, r.text
    # The answer names the mode applied and the one asked for (additive for older clients).
    assert (r.json()["mode"], r.json()["requestedMode"]) == ("manual", "auto")
    assert core.until("ready", lambda s: s["state"] == "ready")["mode"] == "manual"
    assert core.stop() == 202
    # Chosen again in this project session: the agent starts in it.
    assert core.start(mode="auto")["mode"] == "auto"


def test_a_start_without_the_project_session_never_runs_a_permissive_mode(core: Core) -> None:
    """Under strict W: an older client's start that names no opening is refused
    (428) and starts nothing, even when Auto or Accept edits is this session's choice, so a headerless
    start can never run a permissive mode."""
    unnamed = httpx.Client(base_url=str(core.http.base_url), headers={"Authorization": f"Bearer {TOKEN}"})
    try:
        for mode in ("auto", "accept_edits"):
            core.choose(mode)
            r = unnamed.post("/assistant/start", json={"command": FAKE_AGENT, "mode": mode})
            assert r.status_code == 428 and r.json()["error"]["type"] == "ProjectOpeningRequired", r.text
            assert core.status()["state"] == "stopped"
        r = unnamed.post("/assistant/start", json={"command": FAKE_AGENT, "autoApprove": True})
        assert r.status_code == 428, r.text
        assert core.status()["state"] == "stopped"
    finally:
        unnamed.close()
    # Naming the session, its choice applies.
    assert core.start(mode="accept_edits")["mode"] == "accept_edits"


def test_a_start_runs_in_the_most_restrictive_of_its_mode_and_the_choice(core: Core) -> None:
    """A start sent while Auto was the choice, delivered after a newer Plan, starts in Plan
    (not Manual, not Auto) and says what it asked for. A start that asks for less than the choice gets
    what it asked for."""
    core.choose("auto")
    held = core.scoped()  # the start went out while Auto was the choice
    core.http.put("/settings/values/assistant.mode", json="plan").raise_for_status()
    for mode in ("auto", "manual"):
        r = core.http.post("/assistant/start", json={"command": FAKE_AGENT, "mode": mode}, headers=held)
        assert r.status_code == 200, r.text
        assert (r.json()["mode"], r.json()["requestedMode"]) == ("plan", mode)
        assert core.until("ready", lambda s: s["state"] == "ready")["mode"] == "plan"
        assert core.stop() == 202
        core.until("stopped", lambda s: s["state"] == "stopped")
    core.choose("auto")
    for mode in ("accept_edits", "manual", "plan"):
        r = core.http.post(
            "/assistant/start", json={"command": FAKE_AGENT, "mode": mode}, headers=core.scoped()
        )
        assert (r.json()["mode"], r.json()["requestedMode"]) == (mode, None)
        core.until("ready", lambda s: s["state"] == "ready")
        assert core.stop() == 202
        core.until("stopped", lambda s: s["state"] == "stopped")


def test_a_saved_plan_outlives_a_project_switch_whatever_the_client_sends(core: Core, tmp_path: Path) -> None:
    """Plan chosen in project A is still the saved mode in B, where nothing was chosen yet. A client
    that has not read the settings sends Manual (or a cached Auto, or no mode): the agent starts in Plan
    and its change is refused, not asked about."""
    core.choose("plan")
    bodies: list[dict[str, Any]] = [{"mode": "manual"}, {"mode": "auto"}, {}, {"autoApprove": True}]
    for i, body in enumerate(bodies):
        b_ids = _create_project_b(core, tmp_path, f"projectB_plan_{i}")
        r = core.http.post("/assistant/start", json={"command": FAKE_AGENT, **body}, headers=core.scoped())
        assert r.status_code == 200, r.text
        asked = body.get("mode") or ("auto" if "autoApprove" in body else "manual")
        assert (r.json()["mode"], r.json()["requestedMode"]) == ("plan", asked)
        assert core.until("ready", lambda s: s["state"] == "ready")["mode"] == "plan"
        if i == 0:
            change = {"after": b_ids[0], "before": b_ids[1], "text": "b"}
            core.turn("tool set_gap_prompt " + json.dumps(change))
            assert [e["status"] for e in core.entries("approval")] == ["refused"]
        assert core.http.get("/settings").json()["values"]["assistant.mode"] == "plan"
        assert core.stop() == 202
        core.until("stopped", lambda s: s["state"] == "stopped")


def test_a_manual_the_user_chose_replaces_a_saved_plan(core: Core, tmp_path: Path) -> None:
    """the core tells a chosen Manual from one a client merely sent: a choice is a write of the
    mode. After it (or after the saved mode was cleared) a start in the new project runs in Manual."""
    for i, clear in enumerate((False, True)):
        core.choose("plan")
        _create_project_b(core, tmp_path, f"projectB_manual_{i}")
        if clear:
            core.http.delete("/settings/values/assistant.mode", headers=core.scoped()).raise_for_status()
        else:
            core.choose("manual")
        r = core.http.post(
            "/assistant/start", json={"command": FAKE_AGENT, "mode": "manual"}, headers=core.scoped()
        )
        assert (r.json()["mode"], r.json()["requestedMode"]) == ("manual", None), r.text
        assert core.stop() == 202
        core.until("stopped", lambda s: s["state"] == "stopped")
    # The other way round: the start overtakes the Manual the user just chose. It starts in Plan, and the
    # choice then applies to the agent that is running.
    core.choose("plan")
    _create_project_b(core, tmp_path, "projectB_late_manual")
    assert core.start(mode="manual")["mode"] == "plan"
    core.choose("manual")
    assert core.status()["mode"] == "manual"


def test_a_message_for_a_thread_goes_out_only_while_that_thread_is_current(core: Core) -> None:
    """A plan's Run as names the thread and project session that presented the plan; the
    core refuses it (409) when either changed, so it never runs in another thread or project."""
    thread = core.start(mode="manual")["threadId"]
    session = core.scoped()["X-Project-Session"]
    for thread_id, headers in (
        ("another", {"X-Project-Session": session}),
        (thread, {"X-Project-Session": "old"}),
    ):
        r = core.http.post(
            "/assistant/prompt", json={"text": "run it", "threadId": thread_id}, headers=headers
        )
        assert r.status_code == 409, r.text
    assert core.entries("user") == []
    r = core.http.post(
        "/assistant/prompt",
        json={"text": "run it", "threadId": thread},
        headers={"X-Project-Session": session},
    )
    assert r.status_code == 204, r.text
    core.until("turn end", lambda s: s["state"] == "ready")
    assert [e["text"] for e in core.entries("user")] == ["run it"]


def test_a_saved_downgrade_applies_to_an_agent_that_is_running_or_starting(core: Core) -> None:
    """(blocker 2): Manual saved as the dock's setting is the one choice for the session; it also
    applies to the agent that is running, or starting (the dock may not know yet that it started)."""
    core.start(mode="auto")
    core.http.put("/settings/values/assistant.mode", json="manual").raise_for_status()
    assert core.status()["mode"] == "manual"
    assert core.stop() == 202
    core.until("stopped", lambda s: s["state"] == "stopped")
    # Starting: the choice lands after the core accepted the start, before the agent is ready.
    core.choose("auto")
    r = core.http.post(
        "/assistant/start", json={"command": FAKE_AGENT, "mode": "auto"}, headers=core.scoped()
    )
    assert r.status_code == 200, r.text
    assert r.json()["mode"] == "auto"
    core.http.put("/settings/values/assistant.mode", json="plan").raise_for_status()
    assert core.until("ready", lambda s: s["state"] == "ready")["mode"] == "plan"
    a, b, _ = cut_ids(core)
    reply = core.turn(f'tool set_gap_prompt {{"after": "{a}", "before": "{b}", "text": "x"}}')
    assert "Plan mode" in reply


def test_project_switch_resets_always_allow_for_new_project(core: Core, tmp_path: Path) -> None:
    """'Always allow' granted in project A does not carry over to project B."""
    a_ids = cut_ids(core)
    core.start(mode="manual")
    core.say("tool set_gap_prompt " + json.dumps({"after": a_ids[0], "before": a_ids[1], "text": "a1"}))
    approval = core.pending_approval("app")
    core.decide(approval["id"], allow=True, always=True)
    core.until("turn end", lambda s: s["state"] == "ready")

    # Switch to B: A's agent stops and Always allow is cleared.
    b_ids = _create_project_b(core, tmp_path, "projectB_always")
    assert core.status()["state"] == "stopped"

    # Starting a new manual session in B must ask for approval again for set_gap_prompt.
    core.start(mode="manual")
    core.say("tool set_gap_prompt " + json.dumps({"after": b_ids[0], "before": b_ids[1], "text": "b1"}))
    b_approval = core.pending_approval("app")
    assert b_approval["title"] == "set_gap_prompt"
    core.decide(b_approval["id"], allow=False)
    core.until("turn end", lambda s: s["state"] == "ready")
    b_view = core.http.get("/project").json()
    b_gap = next((g for g in b_view["project"]["gaps"] if g["after"] == b_ids[0]), None)
    assert b_gap is None or (b_gap.get("prompt") or {}).get("text", "") == ""


def test_project_close_cancels_pending_approval_and_stops_agent(core: Core) -> None:
    """Closing a project while an approval is pending cancels the approval and stops the agent."""
    a_ids = cut_ids(core)
    core.start(mode="manual")
    core.say("tool set_gap_prompt " + json.dumps({"after": a_ids[0], "before": a_ids[1], "text": "pending"}))
    core.pending_approval("app")

    core.http.post("/project/close").raise_for_status()
    status = core.status()
    assert status["state"] == "stopped"
    assert status["mode"] == "manual"
    assert status["entries"] == []


def test_relocation_keeps_grants_and_in_flight_approval(tmp_path: Path) -> None:
    """Save as keeps the opening: active grants and an approval answered across it stay valid, and
    only the thread's folder and history move (nothing is rebound)."""
    import asyncio

    service = AssistantService(lambda e: None)
    service.history = history.ThreadStore(tmp_path / "config")
    old_folder = tmp_path / "untitled"
    new_folder = tmp_path / "saved"
    service._state = "busy"
    service._token = "t"
    service._project = old_folder
    service._opening = "session-a"
    service._thread = AssistantThread("session-a", 1)

    order = {"order": ["c002", "c001"]}
    service._grants["existing"] = Grant(
        time.monotonic() + 60, "reorder_cuts", "{}", "", order, opening="session-a"
    )

    async def ask(
        thread: object, source: str, title: str, detail: str, external: bool = False, **k: Any
    ) -> tuple[bool | None, bool]:
        service.relocate(new_folder)
        card: ToolCard = k["card"]
        card.outcome = card.issue(True)  # the user's answer: Always allow
        return True, True

    service._ask = ask  # type: ignore[method-assign]
    service.approval_world = lambda: world_of("c001", "c002")
    grant, reason = asyncio.run(
        service.request_grant("set_gap_prompt", {"after": "c001", "before": "c002", "text": "hi"})
    )
    assert grant is not None and reason is None
    assert "set_gap_prompt" in service._always_tools
    assert service._project == new_folder
    # Both the pre-existing grant and the in-flight grant are still for the same opening and authorize.
    assert service.authorize("t", "PUT", "/cuts/order", "existing", {}, order) is Authorization.OK
    assert (
        service.authorize(
            "t",
            "PUT",
            "/gaps/{after}/{before}/prompt",
            grant,
            {"after": "c001", "before": "c002"},
            {"text": "hi", "by": None},
        )
        is Authorization.OK
    )


def test_save_as_keeps_running_assistant_session_and_moves_threads(core: Core, tmp_path: Path) -> None:
    """Save as moves the same work to a new folder: keep the running session, transcript, mode,
    Always allow and saved threads, all in the same project opening."""
    from komadirector.project import untitled

    source = untitled.root() / "save-as-assistant"
    core.http.post("/project/create", json={"folder": str(source)}).raise_for_status()
    imgs = []
    for i, colour in enumerate(["white", "black"]):
        path = tmp_path / f"u_{i}.png"
        Image.new("RGB", (64, 96), colour).save(path)
        imgs.append(str(path))
    core.http.post("/cuts/import", json={"files": imgs}).raise_for_status()
    before_view = core.http.get("/project").json()
    assert before_view["untitled"] is True
    ids = cut_ids(core)

    # Start in manual mode and grant Always allow for set_gap_prompt.
    core.start(mode="manual")
    core.say("tool set_gap_prompt " + json.dumps({"after": ids[0], "before": ids[1], "text": "before save"}))
    approval = core.pending_approval("app")
    core.decide(approval["id"], allow=True, always=True)
    core.until("turn end", lambda s: s["state"] == "ready")
    status_before = core.status()
    assert status_before["threadId"] is not None
    entries_before = len(status_before["entries"])

    # Save as to a new folder: session stays ready, transcript stays, thread moves to the new folder.
    target = tmp_path / "saved-project"
    r = core.http.post("/project/save-as", json={"folder": str(source), "target": str(target)})
    assert r.status_code == 200, r.text
    after_view = r.json()
    assert after_view["untitled"] is False
    assert after_view["opening"] == before_view["opening"], "Save as keeps the opening"

    status_after = core.status()
    assert status_after["state"] == "ready"
    assert status_after["mode"] == "manual"
    assert status_after["threadId"] == status_before["threadId"]
    assert len(status_after["entries"]) == entries_before

    threads = core.http.get("/assistant/threads").json()["threads"]
    assert [t["id"] for t in threads] == [status_before["threadId"]]

    # Always allow and the running session keep working in the saved folder without re-asking.
    reply = core.turn(
        "tool set_gap_prompt " + json.dumps({"after": ids[0], "before": ids[1], "text": "after save"})
    )
    assert "saved" in reply
    updated = core.http.get("/project").json()
    gap = next(g for g in updated["project"]["gaps"] if g["after"] == ids[0])
    assert gap["prompt"]["text"] == "after save"
    assert core.entries("approval")[-1]["status"] == "auto"
