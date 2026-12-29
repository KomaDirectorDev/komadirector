"""`render.webcodecs`: timeline to H.264 MP4 or VP9 WebM in an offscreen Electron process."""

from __future__ import annotations

from .plugin import (
    ELECTRON_ENV,
    ENTRY_ENV,
    Probe,
    Runtime,
    WebCodecsRender,
    WebCodecsSettings,
    find_runtime,
    probe_runtime,
)


def plugins() -> list[object]:
    return [WebCodecsRender()]


__all__ = [
    "ELECTRON_ENV",
    "ENTRY_ENV",
    "Probe",
    "Runtime",
    "WebCodecsRender",
    "WebCodecsSettings",
    "find_runtime",
    "plugins",
    "probe_runtime",
]
