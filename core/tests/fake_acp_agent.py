"""A scripted ACP agent for the assistant tests. Not an LLM: each prompt is a command.

    hello                    streams "Hel" + "lo" as one message
    tool <name> <json args>  calls the app's MCP tool, reports it as a tool call, replies "result: <text>"
    retune <after> <before> <plugin> <setting> <value>
                             the translation loop as an LLM would do it: reads the plugin's
                             parameters (list_plugins), checks the value against the range, reads the
                             gap's last run (get_gap), and generates again with the same seed and settings
                             but that one setting changed; replies "retuned: <generate result>"
    images                   replies "images: <count> <mime types>" for the image blocks it was sent
    context                  replies "context: <the text block sent after the message>" (the references the
                             core resolved), or "context: none"
    plan                     sends a plan of two items, then the same plan with the first done;
                             replies "planned"
    permit <title>           asks the client for permission, replies "permission: <optionId|cancelled>"
    readfile                 tries fs/read_text_file on the client, replies "fs: <ok|refused>"
    env <NAME>               replies "env: <set|unset>" for an environment variable of the agent process
    wait                     waits until cancelled, then ends the turn with stopReason "cancelled"
    fail                     answers the turn with a JSON-RPC error (like a model without quota)
    exit                     exits the process in the middle of the turn
    exitsoon                 ends the turn, then exits the process a moment later
    mode                     replies "mode: plan" when the core sent its Plan mode note, else "mode: none"
    options                  replies "options: model=<value> effort=<value>" (its session settings)
    setoption <id> <value>   changes one of its own session settings and tells the client
                             (config_option_update), replies "set"
    stderr <how>             writes to stderr as `_write_stderr` says, then replies "written"
    session                  replies "session: <session id>" (a new session gets a new id; a loaded one
                             keeps its own)

The agent can load sessions (`loadSession`): loading replays one old message, which the client must not
show again. With a folder in `KOMADIRECTOR_TEST_LOADS` it writes each session id it was asked to load to
`loads.txt` there, and the file `refuse-load` makes it refuse: its text says what comes after the
refusal: `new` (a new session works), `exit` (the process ends), `broken` (a new session is refused too),
`login` (both are refused because the user has to log in) or `login-late` (only the new session is); with
`crash` it ends and with `hang` it waits forever instead of answering. While the file `hold-load` exists
it waits first and touches `held-load`.

After each turn the agent reports its context use (usage_update: 1000 tokens per turn of 200000).

The session offers two settings (ACP session config options): a model select with two models in groups,
and a thought_level select with three efforts, plus a mode select the client should not show.

Run as `python fake_acp_agent.py`; it speaks ACP on stdin/stdout. On stderr it says how far its own start
came, with seconds, for a test that waits for it (`agent_wait.py`). Every test that starts it pays for its
imports, most of its start: import what only some commands need where it is used (`mcp` is a third of it).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, cast

from direct_python import PYTHON
from recorded_core import hold_agent, record_agent

if __name__ == "__main__":
    BEGAN = time.monotonic()
    record_agent()  # before the slow imports: a test may ask where a start is stuck
    print("fake agent: importing", file=sys.stderr, flush=True)

from acp import PROTOCOL_VERSION, Agent, RequestError, run_agent
from acp.schema import (
    AgentCapabilities,
    AgentMessageChunk,
    AgentPlanUpdate,
    ConfigOptionUpdate,
    ContentToolCallContent,
    Implementation,
    InitializeResponse,
    LoadSessionResponse,
    McpServerStdio,
    NewSessionResponse,
    PermissionOption,
    PlanEntry,
    PromptCapabilities,
    PromptResponse,
    SessionConfigOptionSelect,
    SessionConfigSelectGroup,
    SessionConfigSelectOption,
    SetSessionConfigOptionResponse,
    TextContentBlock,
    ToolCallProgress,
    ToolCallStart,
    ToolCallUpdate,
    UsageUpdate,
)

LOADS_ENV = "KOMADIRECTOR_TEST_LOADS"


def _say_step(step: str) -> None:
    print(f"fake agent: {step} after {time.monotonic() - BEGAN:.2f} s", file=sys.stderr, flush=True)


def _refusal() -> str | None:
    """What the test wants after a refused `session/load`; None: loading works."""
    folder = os.environ.get(LOADS_ENV)
    file = Path(folder, "refuse-load") if folder else None
    return file.read_text(encoding="utf-8") if file is not None and file.exists() else None


LONG = 100_000
"""Bytes of a stderr line that is over the core's stream limit (64 KiB)."""


def _write_stderr(how: str) -> None:
    """Write much more to stderr than its pipe holds, as an agent whose logging gets out of hand does.

    `lines`: one line of `LONG` bytes, then a million bytes in short lines, then "the end". `unbroken`: five
    million bytes without a line break. `exit`: `LONG` bytes without a line break, then the process ends
    with code 5. `endless`: a thread that writes without a line break for good. Each write waits for the
    reader, as Python's `sys.stderr` does.
    """
    out = sys.stderr.buffer
    if how == "lines":
        out.write(b"x" * LONG + b"\n" + b"an ordinary line\n" * 60_000 + b"the end\n")
    elif how == "unbroken":
        out.write(b"x" * 5_000_000)
    elif how == "exit":
        out.write(b"x" * LONG)
        out.flush()
        os._exit(5)
    elif how == "endless":

        def write() -> None:
            while True:
                out.write(b"x" * 10_000)
                out.flush()

        threading.Thread(target=write, daemon=True).start()
    out.flush()


class FakeAgent:
    def __init__(self, grant_probe: str | None = None) -> None:
        self._conn: Any = None
        self._mcp: McpServerStdio | None = None
        self._cancelled = asyncio.Event()
        self._calls = 0
        self._grant_probe = grant_probe
        self._turns = 0
        self._cwd = ""
        self._refused = False
        self._settings = {"model": "fast-model", "effort": "medium", "agent-mode": "default"}

    def on_connect(self, conn: Any) -> None:
        self._conn = conn

    async def initialize(self, protocol_version: int, **kwargs: Any) -> InitializeResponse:
        _say_step("asked for its first answer")
        hold_agent()
        return InitializeResponse(
            protocol_version=PROTOCOL_VERSION,
            agent_capabilities=AgentCapabilities(
                load_session=True, prompt_capabilities=PromptCapabilities(image=True)
            ),
            agent_info=Implementation(name="fake-acp-agent", title="Fake agent", version="0.0.1"),
        )

    async def new_session(
        self, cwd: str, mcp_servers: list[Any] | None = None, **kwargs: Any
    ) -> NewSessionResponse:
        if _refusal() in ("login", "login-late"):
            raise RequestError.auth_required()
        if self._refused and _refusal() == "broken":
            raise RequestError.internal_error({"details": "broken by the refused session"})
        self._cwd = cwd
        self._mcp = next((s for s in mcp_servers or [] if isinstance(s, McpServerStdio)), None)
        return NewSessionResponse(
            session_id=f"sess-{uuid.uuid4().hex[:12]}", config_options=self._config_options()
        )

    async def load_session(
        self, cwd: str, session_id: str, mcp_servers: list[Any] | None = None, **kwargs: Any
    ) -> LoadSessionResponse:
        if folder := os.environ.get(LOADS_ENV):
            with Path(folder, "loads.txt").open("a", encoding="utf-8") as f:
                f.write(session_id + "\n")
            while Path(folder, "hold-load").exists():
                Path(folder, "held-load").touch()
                await asyncio.sleep(0.05)
        if refusal := _refusal():
            self._refused = True
            if refusal == "crash":
                os._exit(7)
            if refusal == "hang":
                await asyncio.Event().wait()
            if refusal == "exit":
                asyncio.get_running_loop().call_later(0.3, os._exit, 4)  # after the answer was sent
            if refusal == "login":
                raise RequestError.auth_required()
            raise RequestError.resource_not_found(session_id)
        self._cwd = cwd
        self._mcp = next((s for s in mcp_servers or [] if isinstance(s, McpServerStdio)), None)
        await self._say(session_id, "an old reply, replayed")
        return LoadSessionResponse(config_options=self._config_options())

    def _config_options(self) -> list[Any]:
        def choice(value: str, name: str) -> SessionConfigSelectOption:
            return SessionConfigSelectOption(value=value, name=name)

        return [
            SessionConfigOptionSelect(
                type="select",
                id="agent-mode",
                name="Mode",
                category="mode",
                current_value=self._settings["agent-mode"],
                options=[choice("default", "Default"), choice("yolo", "Skip all approvals")],
            ),
            SessionConfigOptionSelect(
                type="select",
                id="model",
                name="Model",
                category="model",
                current_value=self._settings["model"],
                options=[
                    SessionConfigSelectGroup(
                        group="small", name="Small", options=[choice("fast-model", "Fast model")]
                    ),
                    SessionConfigSelectGroup(
                        group="large", name="Large", options=[choice("deep-model", "Deep model")]
                    ),
                ],
            ),
            SessionConfigOptionSelect(
                type="select",
                id="effort",
                name="Effort",
                category="thought_level",
                current_value=self._settings["effort"],
                options=[choice("low", "Low"), choice("medium", "Medium"), choice("high", "High")],
            ),
        ]

    async def set_config_option(
        self, config_id: str, session_id: str, value: Any, **kwargs: Any
    ) -> SetSessionConfigOptionResponse:
        if config_id not in self._settings:
            raise RequestError.invalid_params({"configId": config_id})
        self._settings[config_id] = str(value)
        return SetSessionConfigOptionResponse(config_options=self._config_options())

    async def cancel(self, session_id: str, **kwargs: Any) -> None:
        self._cancelled.set()

    async def _say(self, session_id: str, text: str) -> None:
        chunk = AgentMessageChunk(
            session_update="agent_message_chunk", content=TextContentBlock(type="text", text=text)
        )
        await self._conn.session_update(session_id=session_id, update=chunk)

    async def prompt(self, session_id: str, prompt: list[Any], **kwargs: Any) -> PromptResponse:
        texts = [b.text for b in prompt if getattr(b, "type", None) == "text"]
        images = [b for b in prompt if getattr(b, "type", None) == "image"]
        context = next((t for t in texts if t.startswith("The user's message refers to:")), None)
        text = next(t for t in reversed(texts) if t is not context).strip()
        command, _, rest = text.partition(" ")
        self._cancelled.clear()
        if command == "hello":
            await self._say(session_id, "Hel")
            await self._say(session_id, "lo")
        elif command == "tool":
            name, _, raw = rest.partition(" ")
            await self._say(
                session_id, "result: " + await self._tool(session_id, name, json.loads(raw or "{}"))
            )
        elif command == "retune":
            await self._say(session_id, "retuned: " + await self._retune(session_id, *rest.split(" ", 4)))
        elif command == "plan":
            for first in ("in_progress", "completed"):
                entries = [
                    PlanEntry(content="Import the cuts", priority="high", status=first),
                    PlanEntry(content="Fill the gaps", priority="medium", status="pending"),
                ]
                plan = AgentPlanUpdate(session_update="plan", entries=entries)
                await self._conn.session_update(session_id=session_id, update=plan)
            await self._say(session_id, "planned")
        elif command == "context":
            await self._say(session_id, f"context: {context or 'none'}")
        elif command == "images":
            mimes = " ".join(b.mime_type for b in images)
            await self._say(session_id, f"images: {len(images)} {mimes}".strip())
        elif command == "permit":
            outcome = await self._conn.request_permission(
                session_id=session_id,
                tool_call=ToolCallUpdate(
                    tool_call_id="perm-1", title=rest or "Run a shell command", kind="execute"
                ),
                options=[
                    PermissionOption(option_id="yes", name="Allow", kind="allow_once"),
                    PermissionOption(option_id="no", name="Reject", kind="reject_once"),
                ],
            )
            chosen = getattr(outcome.outcome, "option_id", None) or "cancelled"
            await self._say(session_id, f"permission: {chosen}")
        elif command == "readfile":
            try:
                await self._conn.read_text_file(session_id=session_id, path=os.path.abspath(__file__))
                await self._say(session_id, "fs: ok")
            except RequestError:
                await self._say(session_id, "fs: refused")
        elif command == "cwd":
            listing = sorted(os.listdir(self._cwd)) if os.path.isdir(self._cwd) else None
            await self._say(session_id, json.dumps({"cwd": self._cwd, "entries": listing}))
        elif command == "write":
            # The agent's own edit tool, which the app neither sees nor approves.
            path, _, content = rest.rpartition(" ")
            with open(path, "a", encoding="utf-8") as f:
                f.write(content)
            await self._say(session_id, "written")
        elif command == "env":
            await self._say(session_id, "env: " + ("set" if os.environ.get(rest) else "unset"))
        elif command == "wait":
            await self._cancelled.wait()
            return PromptResponse(stop_reason="cancelled")
        elif command == "fail":
            raise RequestError.internal_error({"details": "429 no quota left"})
        elif command == "exit":
            os._exit(3)
        elif command == "exitsoon":
            asyncio.get_running_loop().call_later(0.5, os._exit, 3)
        elif command == "stderr":
            _write_stderr(rest)
            await self._say(session_id, "written")
        elif command == "session":
            await self._say(session_id, f"session: {session_id}")
        elif command == "mode":
            planning = any(t.startswith("The user chose Plan mode") for t in texts)
            await self._say(session_id, "mode: " + ("plan" if planning else "none"))
        elif command == "options":
            await self._say(
                session_id, f"options: model={self._settings['model']} effort={self._settings['effort']}"
            )
        elif command == "setoption":
            key, _, value = rest.partition(" ")
            self._settings[key] = value
            update = ConfigOptionUpdate(
                session_update="config_option_update", config_options=self._config_options()
            )
            await self._conn.session_update(session_id=session_id, update=update)
            await self._say(session_id, "set")
        self._turns += 1
        usage = UsageUpdate(session_update="usage_update", used=1000 * self._turns, size=200_000)
        await self._conn.session_update(session_id=session_id, update=usage)
        return PromptResponse(stop_reason="end_turn")

    async def _retune(
        self, session_id: str, after: str, before: str, plugin: str, setting: str, raw: str
    ) -> str:
        info = json.loads(await self._tool(session_id, "list_plugins", {"plugin_id": plugin}))[0]
        param = info["parameters"].get(setting)
        if param is None:
            return f"{plugin} has no setting {setting!r}"
        value = json.loads(raw)
        if not param.get("minimum", value) <= value <= param.get("maximum", value):
            return f"{value} is outside {param.get('minimum')}..{param.get('maximum')}"
        gap = json.loads(await self._tool(session_id, "get_gap", {"after": after, "before": before}))
        last = next(r for r in reversed(gap["recentRuns"]) if r["plugin"].split("@")[0] == plugin)
        args = {
            "after": after,
            "before": before,
            "plugin_id": plugin,
            "count": len(last["outputs"]),
            "seed": last["seed"],
            "settings": {**last["settings"], setting: value},
        }
        return await self._tool(session_id, "generate_candidates", args)

    async def _tool(self, session_id: str, name: str, args: dict[str, Any]) -> str:
        # Slow to import, and most tests call no tool.
        from mcp.client import Client
        from mcp.client.stdio import StdioServerParameters

        assert self._mcp is not None, "no MCP server was given"
        self._calls += 1
        call_id = f"call-{self._calls}"
        title = f"{name} ({self._mcp.name} MCP Server)"
        start = ToolCallStart(
            session_update="tool_call",
            tool_call_id=call_id,
            title=title,
            kind="other",
            status="in_progress",
            raw_input=args,
        )
        await self._conn.session_update(session_id=session_id, update=start)
        env = {**os.environ, **{e.name: e.value for e in self._mcp.env}}
        command, server_args = self._mcp.command, list(self._mcp.args)
        if self._grant_probe is not None:
            probe = Path(__file__).with_name("grant_probe.py")
            command, server_args = PYTHON, [str(probe), self._grant_probe]
        elif self._calls > 1 and command == sys.executable:
            command = PYTHON  # only the first call starts the server exactly as the core says
        params = StdioServerParameters(command=command, args=server_args, env=env)
        async with Client(params) as client:
            result = await client.call_tool(name, args)
        text = "\n".join(getattr(c, "text", f"<{getattr(c, 'type', '?')}>") for c in result.content)
        status: Any = "failed" if result.is_error else "completed"
        content: list[Any] = [
            ContentToolCallContent(type="content", content=TextContentBlock(type="text", text=text))
        ]
        done = ToolCallProgress(
            session_update="tool_call_update", tool_call_id=call_id, status=status, content=content
        )
        await self._conn.session_update(session_id=session_id, update=done)
        return text


if __name__ == "__main__":
    _say_step("imports done")
    probe = sys.argv[1] if len(sys.argv) > 1 else None
    asyncio.run(run_agent(cast(Agent, FakeAgent(probe))))
