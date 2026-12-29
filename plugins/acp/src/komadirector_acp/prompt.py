"""Prompt plugins that ask the user's ACP agent for a gap prompt and timed steps.

Which agent runs is part of the plugin id, never a setting: settings are stored in run records inside
project folders and can be reused from someone else's project, so a command there could run anything
. The presets have fixed commands; `prompt.acp-custom` reads its command from the environment
variable `KOMADIRECTOR_ACP_AGENT_COMMAND`, or from the constructor when a plugin folder registers it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shlex
import shutil
import sys
import tempfile
from pathlib import Path

from acp import RequestError
from acp.schema import ImageContentBlock, TextContentBlock
from komadirector.plugins import (
    DATA_NEGATIVE_PROMPT,
    DATA_PROMPT,
    Cancelled,
    Health,
    HealthStatus,
    Job,
    ModelLicence,
    Progress,
    PromptInput,
    Result,
    Role,
)
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, JsonValue

from .answer import RETRY, Answer, parse_answer, request_text
from .session import AgentCancelled, AgentFailure, AgentIdentity, Conversation, image_block, log_stderr

VERSION = "0.1.0"

PRESETS: dict[str, tuple[str, list[str]]] = {
    "agy": ("Antigravity", ["agy", "acp"]),
    "claude-code": ("Claude Code", ["npx", "-y", "@agentclientprotocol/claude-agent-acp"]),
    "codex": ("Codex", ["npx", "-y", "@agentclientprotocol/codex-acp"]),
}
"""The agents the app offers by name (the same commands as the assistant's presets)."""

AGENT_TERMS = {
    "agy": ModelLicence(
        name="Google Antigravity Additional Terms of Service",
        url=HttpUrl("https://antigravity.google/terms/"),
    ),
    "claude-code": ModelLicence(
        name="Anthropic terms for Claude Code",
        url=HttpUrl("https://www.anthropic.com/legal"),
    ),
    "codex": ModelLicence(
        name="OpenAI terms for Codex",
        url=HttpUrl("https://help.openai.com/en/articles/11369540-using-codex-with-your-chatgpt-plan"),
    ),
}

CUSTOM = "custom"
CUSTOM_COMMAND_ENV = "KOMADIRECTOR_ACP_AGENT_COMMAND"
"""For `prompt.acp-custom`: the agent command, as a JSON array of strings or a shell-style line."""

NOTHING_TO_SEND = "Write a description, or use an agent that accepts images"

DATA_STEPS = "steps"
DATA_AGENT = "agent"


class AcpPromptSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    send_images: bool = Field(
        True, description="Send cut A and cut B as images when the agent accepts images"
    )
    timeout_sec: int = Field(
        240, ge=5, le=1800, description="Time limit for the whole job: starting the agent and its answers"
    )
    retries: int = Field(
        1, ge=0, le=2, description="Ask again this many times when the answer is not the expected JSON"
    )


def parse_command(text: str) -> list[str]:
    """A command from the environment: a JSON array of strings, or a shell-style line."""
    text = text.strip()
    if text.startswith("["):
        value = json.loads(text)
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ValueError("the command must be a JSON array of strings")
        return [str(v) for v in value]
    if sys.platform == "win32":
        # posix=False keeps backslashes in Windows paths; quotes are then left on the tokens.
        tokens = shlex.split(text, posix=False)
        return [t[1:-1] if len(t) > 1 and t[0] == t[-1] and t[0] in "\"'" else t for t in tokens]
    return shlex.split(text)


class AcpPrompt:
    """`prompt.acp-<name>`: one agent, one process per job, one prompt (plus at most `retries` re-asks)."""

    version = VERSION
    role = Role.PROMPT
    capabilities = frozenset({"intent", "intent_steps", "key_timing"})
    settings_schema = AcpPromptSettings
    resource = "agent"
    """Its own pool: the job queue runs one job at a time in an unknown pool, so agents never pile up."""
    uses_seed = False
    """ACP has no seed or temperature; the seed cannot change the answer."""

    def __init__(self, name: str, label: str, command: list[str] | None = None) -> None:
        self.id = f"prompt.acp-{name}"
        self.name = name
        self.label = label
        self.model_licence = AGENT_TERMS.get(name, ModelLicence(status="unknown"))
        self._command = list(command) if command else None

    # ---------------------------------------------------------------- the command

    def command(self) -> list[str]:
        """The agent command, or `ValueError` with the reason it is not available."""
        if self._command:
            return self._command
        raw = os.environ.get(CUSTOM_COMMAND_ENV, "")
        if not raw.strip():
            raise ValueError(f"Set {CUSTOM_COMMAND_ENV} to the ACP agent command to use {self.label}")
        try:
            command = parse_command(raw)
        except ValueError as e:
            raise ValueError(f"{CUSTOM_COMMAND_ENV} is not a valid command: {e}") from None
        if not command or not command[0].strip():
            raise ValueError(f"{CUSTOM_COMMAND_ENV} is empty")
        return command

    def _resolve(self) -> tuple[str, list[str]]:
        command = self.command()
        exe = shutil.which(command[0])
        if exe is None:
            raise ValueError(f"Agent command not found: {command[0]}")
        return exe, command[1:]

    @property
    def unavailable_reason(self) -> str | None:
        try:
            self._resolve()
        except ValueError as e:
            return str(e)
        return None

    def health(self) -> Health:
        reason = self.unavailable_reason
        if reason:
            return Health(status=HealthStatus.UNAVAILABLE, message=reason)
        return Health.ok("Starts the agent for each job; the agent's own login is used")

    # ---------------------------------------------------------------- running

    def run(self, job: Job, settings: AcpPromptSettings, progress: Progress) -> Result:
        """Draft a prompt with the configured ACP agent."""
        assert isinstance(job.input, PromptInput)
        job_input: PromptInput = job.input
        try:
            exe, args = self._resolve()
        except ValueError as e:
            return Result.failure(str(e))
        if not settings.send_images and (job_input.intent is None or job_input.intent.is_empty()):
            return Result.failure(NOTHING_TO_SEND)
        progress.check_cancelled()
        progress.report(0.05, "starting the agent")
        # A process the agent started may still hold the folder for a moment on Windows: never fail on that.
        with tempfile.TemporaryDirectory(prefix="komadirector-acp-", ignore_cleanup_errors=True) as cwd:
            conversation = Conversation(exe, args, Path(cwd), progress, settings.timeout_sec, VERSION)
            try:
                answer, attempts = asyncio.run(
                    conversation.run(lambda c: self._talk(c, job_input, settings, progress))
                )
            except AgentCancelled:
                raise Cancelled() from None
            except AgentFailure as e:
                self._log(conversation)
                return Result.failure(str(e), model=self._model(conversation.identity))
            except RequestError as e:
                self._log(conversation)
                return Result.failure(
                    f"The agent reported an error: {str(e)[:300] or type(e).__name__}",
                    model=self._model(conversation.identity),
                )
            except OSError as e:
                self._log(conversation)
                return Result.failure(f"Could not start or reach the agent: {e}")
            except Exception as e:
                self._log(conversation)
                return Result.failure(
                    f"The conversation with the agent failed: {type(e).__name__}: {e}"[:400]
                )
        progress.report(1.0, "done")
        identity = conversation.identity
        agent: dict[str, JsonValue] = {
            "plugin": self.name,
            "name": identity.name,
            "version": identity.version,
            "model": identity.model,
            "attempts": attempts,
            "refused_permissions": list(conversation.transcript.refused),
        }
        return Result.success(
            data={
                DATA_PROMPT: answer.prompt,
                DATA_NEGATIVE_PROMPT: answer.negative_prompt,
                DATA_STEPS: [s.model_dump(mode="json") for s in answer.steps],
                DATA_AGENT: agent,
            },
            model=self._model(identity),
        )

    async def _talk(
        self,
        conversation: Conversation,
        job_input: PromptInput,
        settings: AcpPromptSettings,
        progress: Progress,
    ) -> tuple[Answer, int]:
        images: list[ImageContentBlock] = []
        if settings.send_images and conversation.images:
            images = [
                await asyncio.to_thread(image_block, job_input.cut_a),
                await asyncio.to_thread(image_block, job_input.cut_b),
            ]
        intent = job_input.intent
        if not images and (intent is None or intent.is_empty()):
            raise AgentFailure(NOTHING_TO_SEND)
        progress.report(0.2, "asking the agent")
        blocks: list[TextContentBlock | ImageContentBlock] = [
            TextContentBlock(type="text", text=request_text(job_input, len(images))),
            *images,
        ]
        attempts = 0
        while True:
            attempts += 1
            text = await conversation.ask(blocks)
            try:
                return parse_answer(text), attempts
            except ValueError as e:
                if attempts > settings.retries:
                    raise AgentFailure(f"The agent's answer was not the expected JSON ({e})") from None
                progress.report(0.2 + 0.6 * attempts / (settings.retries + 1), "asking the agent again")
                blocks = [TextContentBlock(type="text", text=RETRY.format(reason=e))]

    # ---------------------------------------------------------------- records

    def _model(self, identity: AgentIdentity) -> str:
        """For `Result.model`: the agent as it reports itself, and its model when it names one."""
        if identity.name is None:
            return f"acp:{self.name} (the agent did not report its name)"
        text = f"acp:{identity.name}"
        if identity.version:
            text += f"@{identity.version}"
        if identity.model:
            text += f" model={identity.model}"
        return text

    @staticmethod
    def _log(conversation: Conversation) -> None:
        """The agent's last stderr lines go to the core's log, not into the project (may hold secrets)."""
        log_stderr(logging.getLogger(__name__), conversation.stderr)


def presets() -> list[AcpPrompt]:
    return [AcpPrompt(name, label, command) for name, (label, command) in PRESETS.items()]


def custom(command: list[str] | None = None) -> AcpPrompt:
    """`prompt.acp-custom`: the command from `KOMADIRECTOR_ACP_AGENT_COMMAND`, or `command` if given."""
    return AcpPrompt(CUSTOM, "a custom ACP agent", command)
