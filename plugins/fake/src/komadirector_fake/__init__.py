"""Fake plugins for every role.

Each one does real but simple image processing, so the whole flow (import, segment, preprocess,
prompt, generate, evaluate, motion, upscale, render) runs and can be tested without any AI. They are
registered through the `komadirector.plugins` entry point when this package is installed.
"""

from __future__ import annotations

from .evaluate import FakeSimilarity
from .generate import FakeBlend
from .motion import FakeCrossfade, FakeFixedSize
from .preprocess import FakeTone
from .prompt import FakeTemplate
from .render import FakeGifRender
from .segment import FakeGutters
from .upscale import FakeLanczos

ALL = (
    FakeGutters,
    FakeTone,
    FakeTemplate,
    FakeBlend,
    FakeCrossfade,
    FakeFixedSize,
    FakeSimilarity,
    FakeGifRender,
    FakeLanczos,
)


def plugins() -> list[object]:
    return [cls() for cls in ALL]


__all__ = [
    "ALL",
    "FakeBlend",
    "FakeCrossfade",
    "FakeFixedSize",
    "FakeGifRender",
    "FakeGutters",
    "FakeLanczos",
    "FakeSimilarity",
    "FakeTemplate",
    "FakeTone",
    "plugins",
]
