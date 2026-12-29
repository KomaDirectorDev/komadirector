"""Gemini image generation plugin package for KomaDirector."""

from __future__ import annotations

from .generate import GeminiGenerate, GeminiGenerateSettings, pick_aspect_ratio
from .steps import GeminiSteps

__all__ = [
    "GeminiGenerate",
    "GeminiGenerateSettings",
    "pick_aspect_ratio",
    "plugins",
]


def plugins() -> list[GeminiGenerate | GeminiSteps]:
    """Register the Gemini image generator and the optional step suggestion plugin."""
    return [GeminiGenerate(), GeminiSteps()]
