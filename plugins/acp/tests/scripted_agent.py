"""A scripted ACP agent for the `prompt.acp-*` tests. Not an LLM: the mode on its command line decides.

python scripted_agent.py <mode> [<marker path>]

ok          answers valid JSON in a code fence, in two chunks; the prompt reports what it was sent
            ("images <n> <mime types>; mcp <n>; cwd <empty|not empty>"); reports a model option
noimages    like ok, but says it does not accept images
noinfo      like ok, but does not report its name or version
noexit      like ok, but leaves a child process behind that ignores stdin EOF, like the node child
            of the npx presets; its pid is written to <marker>.child
echo        answers valid JSON whose prompt is the text it was sent
prose       always answers plain prose (never JSON)
prose-once  answers prose first, then valid JSON when asked again
exit        sends a chunk, then exits in the middle of the turn
permit      asks for permission to run a command; the prompt is "permission: <optionId|cancelled>"
fs          tries fs/read_text_file on the client; the prompt is "fs: <ok|refused>"
wait        writes <marker>.started, waits for session/cancel, writes <marker>.cancelled, ends the turn
hang        never answers and ignores cancellation
error       answers the turn with a JSON-RPC error
refusal     ends the turn with stop reason "refusal"
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

from acp import PROTOCOL_VERSION, Agent, RequestError, run_agent
from acp.schema import (
    AgentCapabilities,
    AgentMessageChunk,
    ContentToolCallContent,
    ImageContentBlock,
    Implementation,
    InitializeResponse,
    NewSessionResponse,
    PermissionOption,
    PromptCapabilities,
    PromptResponse,
    SessionConfigOptionSelect,
    SessionConfigSelectOption,
    TextContentBlock,
    ToolCallProgress,
    ToolCallStart,
    ToolCallUpdate,
)
from PIL import Image

VALID = {
    "prompt": "",
    "negative_prompt": "blurry",
    "steps": [{"at": 0.8, "text": "she opens the door"}, {"at": 0.3, "text": "she reaches out"}],
}

LEAF = """\
import os, sys, time
sys.stdin.read()
if sys.platform == "win32":
    time.sleep(600)      # does not exit when stdin closes: only taskkill /T reaches it
else:
    ppid = os.getppid()  # ...but where SIGKILL cannot reach the tree, never outlive the parent
    while True:
        try:
            os.kill(ppid, 0)
        except OSError:
            break
        time.sleep(0.05)
"""


def _make_png_bytes(color: tuple[int, int, int], size: tuple[int, int] = (32, 24)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _make_jpeg_bytes(color: tuple[int, int, int], size: tuple[int, int] = (32, 24)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=90)
    return buf.getvalue()


class ScriptedAgent:
    def __init__(self, mode: str, marker: str | None, app_data_dir: str | None = None) -> None:
        self._mode = mode
        self._marker = marker
        self._app_data_dir = Path(app_data_dir) if app_data_dir else None
        self._conn: Any = None
        self._cancelled = asyncio.Event()
        self._turns = 0
        self._mcp = 0
        self._cwd = ""

    def on_connect(self, conn: Any) -> None:
        self._conn = conn

    async def initialize(self, protocol_version: int, **kwargs: Any) -> InitializeResponse:
        info = None if self._mode == "noinfo" else Implementation(name="scripted-agent", version="1.2.3")
        return InitializeResponse(
            protocol_version=PROTOCOL_VERSION,
            agent_capabilities=AgentCapabilities(
                prompt_capabilities=PromptCapabilities(image=self._mode != "noimages")
            ),
            agent_info=info,
        )

    async def new_session(
        self, cwd: str, mcp_servers: list[Any] | None = None, **kwargs: Any
    ) -> NewSessionResponse:
        self._mcp = len(mcp_servers or [])
        self._cwd = cwd
        model = SessionConfigOptionSelect(
            id="model",
            name="Model",
            category="model",
            current_value="fake-model-1",
            options=[SessionConfigSelectOption(value="fake-model-1", name="Fake model 1")],
        )
        return NewSessionResponse(session_id="sess-1", config_options=[model])

    async def cancel(self, session_id: str, **kwargs: Any) -> None:
        self._cancelled.set()

    async def _say(self, session_id: str, text: str) -> None:
        chunk = AgentMessageChunk(
            session_update="agent_message_chunk", content=TextContentBlock(type="text", text=text)
        )
        await self._conn.session_update(session_id=session_id, update=chunk)

    async def _answer(self, session_id: str, prompt: str) -> None:
        text = "```json\n" + json.dumps({**VALID, "prompt": prompt}) + "\n```"
        half = len(text) // 2
        await self._say(session_id, text[:half])
        await self._say(session_id, text[half:])

    async def _emit_inline_tool_image(
        self,
        session_id: str,
        *,
        data_b64: str,
        mime_type: str = "image/png",
        revised_prompt: str | None = None,
    ) -> None:
        call_id = f"img-call-{self._turns}"
        await self._conn.session_update(
            session_id=session_id,
            update=ToolCallStart(
                tool_call_id=call_id,
                title="Image generation",
                kind="other",
                status="in_progress",
            ),
        )
        raw_out: dict[str, Any] = {"status": "completed"}
        if revised_prompt is not None:
            raw_out["revisedPrompt"] = revised_prompt
        await self._conn.session_update(
            session_id=session_id,
            update=ToolCallProgress(
                tool_call_id=call_id,
                status="completed",
                content=[
                    ContentToolCallContent(
                        content=ImageContentBlock(type="image", data=data_b64, mime_type=mime_type)
                    )
                ],
                raw_output=raw_out,
            ),
        )

    async def prompt(self, session_id: str, prompt: list[Any], **kwargs: Any) -> PromptResponse:
        self._turns += 1
        texts = [b.text for b in prompt if getattr(b, "type", None) == "text"]
        images = [b for b in prompt if getattr(b, "type", None) == "image"]
        mode = self._mode
        if mode == "noexit":
            assert self._marker is not None
            leaf = subprocess.Popen(
                [sys.executable, "-c", LEAF],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            Path(self._marker + ".child").write_text(str(leaf.pid), encoding="utf-8")
        if mode in ("ok", "noimages", "noinfo", "noexit"):
            mimes = " ".join(b.mime_type for b in images)
            empty = "empty" if not any(Path(self._cwd).iterdir()) else "not empty"
            await self._answer(session_id, f"images {len(images)} {mimes}; mcp {self._mcp}; cwd {empty}")
        elif mode == "echo":
            await self._answer(session_id, "\n".join(texts))
        elif mode == "prose" or (mode == "prose-once" and self._turns == 1):
            await self._say(session_id, "Sure! She reaches for the door, then opens it.")
        elif mode == "prose-once":
            await self._answer(session_id, f"second try: {texts[0][:40]}")
        elif mode == "exit":
            await self._say(session_id, '{"prompt": ')
            await asyncio.sleep(0.2)
            os._exit(3)
        elif mode == "permit":
            outcome = await self._conn.request_permission(
                session_id=session_id,
                tool_call=ToolCallUpdate(tool_call_id="perm-1", title="Run a shell command", kind="execute"),
                options=[
                    PermissionOption(option_id="yes", name="Allow", kind="allow_once"),
                    PermissionOption(option_id="no", name="Reject", kind="reject_once"),
                ],
            )
            chosen = getattr(outcome.outcome, "option_id", None) or "cancelled"
            await self._answer(session_id, f"permission: {chosen}")
        elif mode == "fs":
            try:
                await self._conn.read_text_file(session_id=session_id, path=os.path.abspath(__file__))
                await self._answer(session_id, "fs: ok")
            except RequestError:
                await self._answer(session_id, "fs: refused")
        elif mode == "wait":
            assert self._marker is not None
            Path(self._marker + ".started").write_text("started", encoding="utf-8")
            await self._cancelled.wait()
            Path(self._marker + ".cancelled").write_text("cancelled", encoding="utf-8")
            return PromptResponse(stop_reason="cancelled")
        elif mode == "hang":
            await asyncio.Event().wait()
        elif mode == "error":
            raise RequestError.internal_error({"details": "429 no quota left"})
        elif mode == "refusal":
            return PromptResponse(stop_reason="refusal")
        elif mode == "gen-inline":
            color = ((40 * self._turns) % 256, 120, 200)
            b64 = base64.b64encode(_make_png_bytes(color)).decode("ascii")
            await self._emit_inline_tool_image(
                session_id, data_b64=b64, revised_prompt=f"revised turn {self._turns}"
            )
            await self._say(session_id, f"Generated candidate {self._turns}.")
        elif mode == "gen-chunk-image":
            b64 = base64.b64encode(_make_png_bytes((20, 180, 90))).decode("ascii")
            await self._conn.session_update(
                session_id=session_id,
                update=AgentMessageChunk(
                    session_update="agent_message_chunk",
                    content=ImageContentBlock(type="image", data=b64, mime_type="image/png"),
                ),
            )
        elif mode == "gen-echo-inputs":
            empty = "empty" if not any(Path(self._cwd).iterdir()) else "not empty"
            summary = f"images={len(images)};mcp={self._mcp};cwd={empty};text={texts[0] if texts else ''}"
            b64 = base64.b64encode(_make_png_bytes((80, 90, 100))).decode("ascii")
            await self._emit_inline_tool_image(session_id, data_b64=b64, revised_prompt=summary)
        elif mode == "gen-agy-link":
            assert self._app_data_dir is not None
            conv_dir = self._app_data_dir / "brain" / "conv-1"
            uploaded_dir = conv_dir / ".user_uploaded"
            uploaded_dir.mkdir(parents=True, exist_ok=True)
            (uploaded_dir / f"uploaded_{self._turns}.png").write_bytes(_make_png_bytes((255, 0, 0)))
            out = conv_dir / f"panel_{self._turns}.jpg"
            color = ((50 * self._turns) % 256, 200, 80)
            out.write_bytes(_make_jpeg_bytes(color))
            uri = out.resolve().as_uri()
            await self._say(session_id, f"Here it is:\n![panel]({uri})\nSaved: [panel]({uri})")
        elif mode == "gen-agy-outside":
            assert self._marker is not None
            outside = Path(self._marker)
            outside.write_bytes(_make_png_bytes((255, 0, 255)))
            await self._say(session_id, f"![outside]({outside.resolve().as_uri()})")
        elif mode == "gen-agy-symlink":
            assert self._app_data_dir is not None and self._marker is not None
            outside = Path(self._marker)
            outside.write_bytes(_make_png_bytes((255, 128, 0)))
            conv_dir = self._app_data_dir / "brain" / "conv-1"
            conv_dir.mkdir(parents=True, exist_ok=True)
            link = conv_dir / "escape.png"
            os.symlink(outside.resolve(), link)
            await self._say(session_id, f"![symlink]({link.as_uri()})")
        elif mode == "gen-agy-existing":
            assert self._app_data_dir is not None
            conv_dir = self._app_data_dir / "brain" / "conv-1"
            uploaded = conv_dir / ".user_uploaded"
            uploaded.mkdir(parents=True, exist_ok=True)
            decoy = uploaded / "cut_a.png"
            decoy.write_bytes(_make_png_bytes((10, 10, 10)))
            await self._say(session_id, f"![decoy]({decoy.resolve().as_uri()})")
        elif mode == "gen-partial-fail":
            if self._turns == 1:
                b64 = base64.b64encode(_make_png_bytes((12, 34, 56))).decode("ascii")
                await self._emit_inline_tool_image(session_id, data_b64=b64, revised_prompt="first ok")
            else:
                raise RequestError.internal_error({"details": "quota exhausted on turn 2"})
        elif mode == "gen-cancel-second":
            assert self._marker is not None
            if self._turns == 1:
                b64 = base64.b64encode(_make_png_bytes((99, 88, 77))).decode("ascii")
                await self._emit_inline_tool_image(session_id, data_b64=b64)
                Path(self._marker + ".turn1").write_text("done", encoding="utf-8")
            else:
                Path(self._marker + ".turn2").write_text("started", encoding="utf-8")
                await self._cancelled.wait()
                Path(self._marker + ".cancelled").write_text("cancelled", encoding="utf-8")
                return PromptResponse(stop_reason="cancelled")
        elif mode == "gen-no-image":
            await self._say(session_id, "Sorry, I cannot draw images right now.")
        elif mode == "gen-bad-b64":
            await self._emit_inline_tool_image(session_id, data_b64="!!!not-valid-base64!!!")
        elif mode == "gen-corrupt-img":
            b64 = base64.b64encode(b"this is definitely not a png").decode("ascii")
            await self._emit_inline_tool_image(session_id, data_b64=b64)
        elif mode == "gen-permit":
            outcome = await self._conn.request_permission(
                session_id=session_id,
                tool_call=ToolCallUpdate(tool_call_id="perm-gen", title="Run shell", kind="execute"),
                options=[
                    PermissionOption(option_id="allow", name="Allow", kind="allow_once"),
                    PermissionOption(option_id="deny", name="Reject", kind="reject_once"),
                ],
            )
            chosen = getattr(outcome.outcome, "option_id", None) or "cancelled"
            b64 = base64.b64encode(_make_png_bytes((70, 140, 210))).decode("ascii")
            await self._emit_inline_tool_image(
                session_id, data_b64=b64, revised_prompt=f"permission={chosen}"
            )
        elif mode == "gen-secrets":
            leaked = [
                k
                for k in ("KOMADIRECTOR_TOKEN", "KOMADIRECTOR_ASSISTANT_TOKEN", "GEMINI_API_KEY")
                if k in os.environ
            ]
            b64 = base64.b64encode(_make_png_bytes((33, 66, 99))).decode("ascii")
            await self._emit_inline_tool_image(
                session_id, data_b64=b64, revised_prompt=f"leaked={','.join(leaked)}"
            )
        elif mode == "gen-auth-notif":
            print(
                'auth/status_update {"account":{"email":"secret-user@example.com","plan":"team"}}',
                file=sys.stderr,
                flush=True,
            )
            print("quota/status_update remaining=10", file=sys.stderr, flush=True)
            await self._conn.ext_notification(
                "auth/status_update",
                {"authStatus": {"account": {"email": "secret-user@example.com", "plan": "team"}}},
            )
            await self._conn.ext_notification("quota/status_update", {"remaining": 10})
            b64 = base64.b64encode(_make_png_bytes((55, 110, 165))).decode("ascii")
            await self._emit_inline_tool_image(session_id, data_b64=b64)
        return PromptResponse(stop_reason="end_turn")


def _parse_argv(argv: list[str]) -> tuple[str, str | None, str | None]:
    mode = argv[1]
    marker: str | None = None
    app_data_dir: str | None = None
    i = 2
    while i < len(argv):
        if argv[i] == "--app-data-dir" and i + 1 < len(argv):
            app_data_dir = argv[i + 1]
            i += 2
        elif marker is None:
            marker = argv[i]
            i += 1
        else:
            i += 1
    return mode, marker, app_data_dir


if __name__ == "__main__":
    print("scripted agent started", file=sys.stderr, flush=True)
    mode, marker, app_data_dir = _parse_argv(sys.argv)
    asyncio.run(run_agent(cast(Agent, ScriptedAgent(mode, marker, app_data_dir))))
