"""Prompt and generate plugins that reach an LLM/image agent through the user's ACP agent.

One plugin per agent: `prompt.acp-agy`, `prompt.acp-claude-code`, `prompt.acp-codex`, `prompt.acp-custom`,
and `generate.acp-codex`, `generate.acp-agy`, `generate.acp-custom` (fixed commands for presets;
`KOMADIRECTOR_ACP_AGENT_COMMAND` for custom). They are opt-in and stay outside the default bundle.
"""

from __future__ import annotations

from .answer import Answer, parse_answer, request_text
from .generate import (
    GENERATE_PRESETS,
    MAX_OUTPUT_IMAGE_BYTES,
    MAX_OUTPUT_IMAGE_PIXELS,
    SEED_REPRODUCIBILITY,
    AcpGenerate,
    AcpGenerateSettings,
    generate_custom,
    generate_presets,
)
from .prompt import (
    CUSTOM_COMMAND_ENV,
    PRESETS,
    AcpPrompt,
    AcpPromptSettings,
    custom,
    parse_command,
    presets,
)

__all__ = [
    "CUSTOM_COMMAND_ENV",
    "GENERATE_PRESETS",
    "MAX_OUTPUT_IMAGE_BYTES",
    "MAX_OUTPUT_IMAGE_PIXELS",
    "PRESETS",
    "SEED_REPRODUCIBILITY",
    "AcpGenerate",
    "AcpGenerateSettings",
    "AcpPrompt",
    "AcpPromptSettings",
    "Answer",
    "custom",
    "generate_custom",
    "generate_presets",
    "parse_answer",
    "parse_command",
    "plugins",
    "presets",
    "request_text",
]


def plugins() -> list[AcpPrompt | AcpGenerate]:
    """The preset and custom prompt and generate plugins (custom is unavailable until its command is set)."""
    return [*presets(), custom(), *generate_presets(), generate_custom()]
