"""One ACP conversation per job: start the agent, ask, read the text answer, stop the agent.

The client side offers the agent nothing: no MCP servers, no file system, no terminal, and every
permission request is refused. The agent still has its own built-in tools (file reads, shell, web)
outside the app's control; the request asks it not to use them, and it runs in an empty temporary folder.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import logging
import os
import subprocess
import sys
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar, cast

from acp import PROTOCOL_VERSION, Client, RequestError
from acp.schema import (
    AgentMessageChunk,
    AllowedOutcome,
    ClientCapabilities,
    ConfigOptionUpdate,
    ContentToolCallContent,
    DeniedOutcome,
    FileSystemCapabilities,
    ImageContentBlock,
    Implementation,
    PermissionOption,
    RequestPermissionResponse,
    SessionConfigOptionSelect,
    TextContentBlock,
    ToolCallProgress,
    ToolCallStart,
    ToolCallUpdate,
)
from acp.stdio import spawn_agent_process
from komadirector import connections, logs
from komadirector.plugins import Progress

T = TypeVar("T")

IMAGE_MAX_SIDE = 1024
"""Cut images are scaled down to this longest side before they go to the agent (an estimate of what a
prompt needs, not measured)."""

POLL_SEC = 0.1
"""How often a waiting job checks for cancellation and the time limit."""

CANCEL_GRACE_SEC = 5.0
"""After `session/cancel`, how long the agent may take to end the turn before it is stopped."""

NOTIFICATION_TASK = "acp.Connection.notification"
"""The task name the ACP SDK gives each incoming notification handler (`acp.connection.Connection`)."""

SETTLE_SEC = 5.0

SECRET_ENV = connections.SECRET_ENV
"""The core's own tokens and every secret the app manages: never handed to the agent."""


class AgentFailure(Exception):
    """The conversation failed; the message is shown to the user as the job's error."""


class AgentCancelled(Exception):
    """The user cancelled the job."""


@dataclass(frozen=True)
class CapturedImage:
    """An inline image block received from the agent during a turn."""

    data: str
    mime_type: str
    tool_call_id: str | None = None
    uri: str | None = None


@dataclass
class Transcript:
    """What the agent said and asked for during one job."""

    chunks: list[str] = field(default_factory=list)
    images: list[CapturedImage] = field(default_factory=list)
    tool_call_ids: list[str] = field(default_factory=list)
    revised_prompts: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)
    model: str | None = None

    def take_text(self) -> str:
        text, self.chunks = "".join(self.chunks), []
        return text

    def take_images(self) -> list[CapturedImage]:
        images, self.images = list(self.images), []
        return images

    def take_tool_call_ids(self) -> list[str]:
        ids, self.tool_call_ids = list(self.tool_call_ids), []
        return ids

    def take_revised_prompts(self) -> list[str]:
        prompts, self.revised_prompts = list(self.revised_prompts), []
        return prompts


@dataclass(frozen=True)
class AgentIdentity:
    name: str | None
    version: str | None
    model: str | None


def model_option(options: list[Any] | None) -> str | None:
    """The current value of the agent's model selector (a config option of category `model`), if any."""
    for option in options or []:
        if isinstance(option, SessionConfigOptionSelect) and option.category == "model":
            return option.current_value
    return None


class _Client:
    """What the agent may call on us. Everything except reporting is refused."""

    def __init__(self, transcript: Transcript) -> None:
        self._t = transcript

    def on_connect(self, conn: Any) -> None:
        pass

    async def session_update(self, session_id: str, update: Any, **kwargs: Any) -> None:
        if isinstance(update, AgentMessageChunk):
            content = update.content
            if isinstance(content, ImageContentBlock):
                self._t.images.append(
                    CapturedImage(data=content.data, mime_type=content.mime_type, uri=content.uri)
                )
            else:
                text = getattr(content, "text", None)
                if isinstance(text, str):
                    self._t.chunks.append(text)
        elif isinstance(update, (ToolCallStart, ToolCallProgress)):
            self._capture_tool_update(update)
        elif isinstance(update, ConfigOptionUpdate):
            self._t.model = model_option(list(update.config_options)) or self._t.model

    def _capture_tool_update(self, update: ToolCallStart | ToolCallProgress) -> None:
        tool_call_id = update.tool_call_id
        if tool_call_id and tool_call_id not in self._t.tool_call_ids:
            self._t.tool_call_ids.append(tool_call_id)
        for item in update.content or []:
            if isinstance(item, ContentToolCallContent) and isinstance(item.content, ImageContentBlock):
                block = item.content
                self._t.images.append(
                    CapturedImage(
                        data=block.data,
                        mime_type=block.mime_type,
                        tool_call_id=tool_call_id,
                        uri=block.uri,
                    )
                )
        raw_output = update.raw_output
        if isinstance(raw_output, dict):
            revised = raw_output.get("revisedPrompt") or raw_output.get("revised_prompt")
            if isinstance(revised, str) and revised.strip():
                cleaned = revised.strip()
                if cleaned not in self._t.revised_prompts:
                    self._t.revised_prompts.append(cleaned)

    async def request_permission(
        self, session_id: str, tool_call: ToolCallUpdate, options: list[PermissionOption], **kwargs: Any
    ) -> RequestPermissionResponse:
        self._t.refused.append(tool_call.title or tool_call.kind or "tool")
        reject = next((o for o in options if o.kind == "reject_once"), None) or next(
            (o for o in options if o.kind == "reject_always"), None
        )
        if reject is None:
            return RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled"))
        return RequestPermissionResponse(
            outcome=AllowedOutcome(outcome="selected", option_id=reject.option_id)
        )

    async def read_text_file(self, *args: Any, **kwargs: Any) -> Any:
        raise RequestError.method_not_found("fs/read_text_file")

    async def write_text_file(self, *args: Any, **kwargs: Any) -> Any:
        raise RequestError.method_not_found("fs/write_text_file")

    async def create_terminal(self, *args: Any, **kwargs: Any) -> Any:
        raise RequestError.method_not_found("terminal/create")

    async def terminal_output(self, *args: Any, **kwargs: Any) -> Any:
        raise RequestError.method_not_found("terminal/output")

    async def release_terminal(self, *args: Any, **kwargs: Any) -> Any:
        raise RequestError.method_not_found("terminal/release")

    async def wait_for_terminal_exit(self, *args: Any, **kwargs: Any) -> Any:
        raise RequestError.method_not_found("terminal/wait_for_exit")

    async def kill_terminal(self, *args: Any, **kwargs: Any) -> Any:
        raise RequestError.method_not_found("terminal/kill")

    async def ext_method(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        raise RequestError.method_not_found(method)

    async def ext_notification(self, method: str, params: dict[str, Any]) -> None:
        return None


def image_block(path: Path, *, max_side: int = IMAGE_MAX_SIDE, label: str = "Cut image") -> ImageContentBlock:
    """An input image as an ACP image block: decoded, scaled down, re-encoded (PNG with alpha, else JPEG)."""
    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        with Image.open(path) as opened:
            image = ImageOps.exif_transpose(opened)
            image.thumbnail((max_side, max_side))
            alpha = image.mode in ("RGBA", "LA", "P")
            image = image.convert("RGBA" if alpha else "RGB")
            buffer = io.BytesIO()
            image.save(buffer, format="PNG" if alpha else "JPEG", quality=90)
    except FileNotFoundError:
        raise AgentFailure(f"{label} not found: {path.name}") from None
    except (UnidentifiedImageError, OSError):
        raise AgentFailure(f"{label} is not readable: {path.name}") from None
    return ImageContentBlock(
        type="image",
        data=base64.b64encode(buffer.getvalue()).decode("ascii"),
        mime_type="image/png" if alpha else "image/jpeg",
    )


def child_env() -> dict[str, str]:
    """The user's environment (the agent reads its own login and keys there), minus `SECRET_ENV`."""
    return connections.without_secrets(os.environ)


def _kill_tree(proc: asyncio.subprocess.Process) -> None:
    """Stops the agent and what it started (`npx` runs the agent as a child process)."""
    if proc.returncode is not None:
        return
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
            capture_output=True,
            check=False,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    with contextlib.suppress(ProcessLookupError):
        proc.kill()


def log_stderr(logger: logging.Logger, lines: Iterable[str]) -> None:
    """Logs an agent's stderr lines as raw records, which the core writes only in diagnostic mode
    (docs/logging.md), through the core's child-line policy: an oversized line, a continuation
    line or one with nested escaped quotes is replaced by a note, never cut or redacted in part."""
    for line in lines:
        logs.log_child_line(logger, "acp-agent", line)


class Conversation:
    """One agent process for one job. Use `run` from a worker thread."""

    def __init__(
        self,
        exe: str,
        args: list[str],
        cwd: Path,
        progress: Progress,
        timeout_sec: float,
        client_version: str,
    ) -> None:
        self._exe, self._args, self._cwd = exe, args, cwd
        self._progress = progress
        self._timeout = timeout_sec
        self._client_version = client_version
        self.transcript = Transcript()
        self.identity = AgentIdentity(None, None, None)
        self.images = False
        self.stderr: deque[str] = deque(maxlen=20)
        self._deadline = 0.0
        self._conn: Any = None
        self._session_id: str | None = None
        self._exited: asyncio.Task[int] | None = None

    # ---------------------------------------------------------------- driving

    async def open(self, conn: Any, proc: asyncio.subprocess.Process) -> None:
        """Initialize the connection to the started agent and open a new session."""
        self._conn = conn
        self._exited = asyncio.create_task(proc.wait())
        init = await self._wait(
            conn.initialize(
                protocol_version=PROTOCOL_VERSION,
                client_capabilities=ClientCapabilities(
                    fs=FileSystemCapabilities(read_text_file=False, write_text_file=False), terminal=False
                ),
                client_info=Implementation(
                    name="komadirector-acp", title="KomaDirector", version=self._client_version
                ),
            )
        )
        caps = init.agent_capabilities
        self.images = bool(caps and caps.prompt_capabilities and caps.prompt_capabilities.image)
        info = init.agent_info
        session = await self._wait(conn.new_session(cwd=str(self._cwd), mcp_servers=[]))
        self._session_id = session.session_id
        self.transcript.model = model_option(session.config_options)
        self.identity = AgentIdentity(
            info.name if info else None, info.version if info else None, self.transcript.model
        )

    async def ask(self, blocks: list[TextContentBlock | ImageContentBlock]) -> str:
        """Sends one turn and returns the agent's message text for it."""
        try:
            result = await self._wait(
                self._conn.prompt(session_id=self._session_id, prompt=blocks), cancel_turn=True
            )
        except RequestError as e:
            raise AgentFailure(f"The agent reported an error: {_short(str(e) or type(e).__name__)}") from None
        await _settle_updates()
        if self.transcript.model:
            self.identity = AgentIdentity(self.identity.name, self.identity.version, self.transcript.model)
        text = self.transcript.take_text()
        if result.stop_reason == "cancelled":
            raise AgentCancelled()
        if result.stop_reason != "end_turn":
            raise AgentFailure(f"The agent stopped without an answer ({result.stop_reason})")
        return text

    # ---------------------------------------------------------------- waiting

    async def _wait(self, work: Awaitable[T], cancel_turn: bool = False) -> T:
        """Awaits `work` while watching for the agent's exit, cancellation and the time limit."""
        assert self._exited is not None
        task = asyncio.ensure_future(work)
        loop = asyncio.get_running_loop()
        try:
            while True:
                done, _ = await asyncio.wait(
                    {task, self._exited}, timeout=POLL_SEC, return_when=asyncio.FIRST_COMPLETED
                )
                if task in done:
                    error = task.exception()
                    if error is not None and not isinstance(error, RequestError):
                        # A dead agent first shows up as a closed connection: report the exit instead.
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(asyncio.shield(self._exited), timeout=2)
                        self._raise_if_exited()
                    return task.result()
                self._raise_if_exited()
                if self._progress.cancelled:
                    if cancel_turn:
                        await self._cancel_turn(task)
                    raise AgentCancelled()
                if loop.time() > self._deadline:
                    raise AgentFailure(f"The agent did not answer within {self._timeout:g} s")
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task

    def _raise_if_exited(self) -> None:
        assert self._exited is not None
        if self._exited.done():
            raise AgentFailure(f"The agent exited before answering (code {self._exited.result()})")

    async def _cancel_turn(self, task: asyncio.Future[Any]) -> None:
        """Asks the agent to end the turn (`session/cancel`), and gives it a moment to do so."""
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self._conn.cancel(session_id=self._session_id), timeout=CANCEL_GRACE_SEC)
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(asyncio.shield(task), timeout=CANCEL_GRACE_SEC)

    async def _drain(self, stream: asyncio.StreamReader | None) -> None:
        if stream is None:
            return
        while line := await stream.readline():
            text = line.decode("utf-8", "replace").rstrip()
            # Never keep agent auth or quota notifications (may include account email or plan).
            if "auth/status_update" in text or "quota/status_update" in text:
                continue
            # Kept as a log record may keep it (a folded header value is never kept).
            logs.keep_child_line(self.stderr, text)

    # ---------------------------------------------------------------- the whole job

    async def run(self, talk: Callable[[Conversation], Awaitable[T]]) -> T:
        """Starts the agent, opens a session, runs `talk`, and always stops the agent."""
        self._deadline = asyncio.get_running_loop().time() + self._timeout
        transcript = self.transcript
        async with spawn_agent_process(
            cast(Client, _Client(transcript)), self._exe, *self._args, env=child_env(), cwd=self._cwd
        ) as (conn, proc):
            drain = asyncio.create_task(self._drain(proc.stderr))
            try:
                await self.open(conn, proc)
                return await talk(self)
            finally:
                # On every path, success included: the agent's own child (`npx` runs a `node`) can
                # outlive it when it does not exit as stdin closes. Returns at once when it exited.
                _kill_tree(proc)
                drain.cancel()
                if self._exited is not None:
                    self._exited.cancel()


async def _settle_updates() -> None:
    """Lets the turn's last `session/update` notifications land before its text is read.

    The SDK handles each notification in its own task but resolves a request's response directly, so the
    prompt result can arrive while the final message chunks are still queued.
    """
    pending = [t for t in asyncio.all_tasks() if t.get_name() == NOTIFICATION_TASK and not t.done()]
    if pending:
        await asyncio.wait(pending, timeout=SETTLE_SEC)


def _short(text: str, limit: int = 300) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"
