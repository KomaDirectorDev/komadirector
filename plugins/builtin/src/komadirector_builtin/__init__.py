"""Built-in KomaDirector plugins (OpenCV segmentation, heuristic bubble removal, template prompting)."""

from __future__ import annotations

from komadirector.plugins import Plugin

from .preprocess import BubblesHeuristic
from .prompt import TemplatePrompt
from .segment import OpenCVSegment

ALL = (OpenCVSegment, BubblesHeuristic, TemplatePrompt)


def plugins() -> list[Plugin]:
    """Return instances of all built-in plugins for entry-point discovery."""
    return [OpenCVSegment(), BubblesHeuristic(), TemplatePrompt()]


__all__ = [
    "ALL",
    "BubblesHeuristic",
    "OpenCVSegment",
    "TemplatePrompt",
    "plugins",
]
