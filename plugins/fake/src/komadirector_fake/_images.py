"""Small Pillow helpers shared by the fake plugins."""

from __future__ import annotations

import random
from pathlib import Path

from PIL import Image, ImageChops, ImageStat


def open_rgb(path: Path) -> Image.Image:
    with Image.open(path) as im:
        return im.convert("RGB")


def fit(
    image: Image.Image, size: tuple[int, int], background: tuple[int, int, int] = (0, 0, 0)
) -> Image.Image:
    """Scale `image` to fit inside `size`, centred on a background (letterbox)."""
    out = Image.new("RGB", size, background)
    scale = min(size[0] / image.width, size[1] / image.height)
    w, h = max(1, round(image.width * scale)), max(1, round(image.height * scale))
    out.paste(image.resize((w, h), Image.Resampling.LANCZOS), ((size[0] - w) // 2, (size[1] - h) // 2))
    return out


def blend(a: Image.Image, b: Image.Image, weight: float) -> Image.Image:
    """`weight` 0 gives A, 1 gives B; B is resized to A."""
    return Image.blend(a, b.resize(a.size, Image.Resampling.BILINEAR), max(0.0, min(1.0, weight)))


def seeded_noise(size: tuple[int, int], rng: random.Random, cells: int = 48) -> Image.Image:
    """Smooth deterministic noise: random cells scaled up (same seed, same noise)."""
    small = Image.frombytes("RGB", (cells, cells), rng.randbytes(cells * cells * 3))
    return small.resize(size, Image.Resampling.BICUBIC)


def similarity(a: Image.Image, b: Image.Image, side: int = 128) -> float:
    """1 = identical, 0 = opposite; compared on small thumbnails."""
    x = a.resize((side, side), Image.Resampling.BILINEAR)
    y = b.resize((side, side), Image.Resampling.BILINEAR)
    diff = ImageStat.Stat(ImageChops.difference(x, y)).mean
    return 1.0 - sum(diff) / (len(diff) * 255.0)
