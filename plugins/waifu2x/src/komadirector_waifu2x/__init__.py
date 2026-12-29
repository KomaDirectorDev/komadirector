"""`upscale.waifu2x-cunet`: waifu2x CUNet through the official waifu2x-ncnn-vulkan executable.

The plugin module imports the core's contract, so it is loaded only when the plugins are asked for:
`python -m komadirector_waifu2x download` runs in the plugin environment without the core.
"""

from __future__ import annotations


def plugins() -> list[object]:
    from .plugin import Waifu2xUpscale

    return [Waifu2xUpscale()]


__all__ = ["plugins"]
