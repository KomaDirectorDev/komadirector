"""A synthetic manga-style page with known cut boxes, for tests and UI development (no real artwork)."""

from __future__ import annotations

from PIL import Image, ImageDraw

Box = tuple[int, int, int, int]  # left, top, right, bottom

PAGE_SIZE = (600, 900)
# Reading order for manga (right to left, top to bottom).
CUT_BOXES: tuple[Box, ...] = (
    (310, 30, 570, 280),
    (30, 30, 290, 280),
    (30, 300, 570, 560),
    (30, 580, 570, 870),
)
_FILLS = ((205, 190, 170), (120, 140, 175), (60, 60, 70), (180, 205, 185))


def draw_page() -> Image.Image:
    """White page, four bordered cuts with simple, distinct content."""
    page = Image.new("RGB", PAGE_SIZE, (255, 255, 255))
    draw = ImageDraw.Draw(page)
    for i, ((left, top, right, bottom), fill) in enumerate(zip(CUT_BOXES, _FILLS, strict=True)):
        draw.rectangle((left, top, right - 1, bottom - 1), fill=fill, outline=(0, 0, 0), width=3)
        w, h = right - left, bottom - top
        cx, cy = left + w // 2, top + h // 2
        r = min(w, h) // (3 + i)
        draw.ellipse(
            (cx - r, cy - r, cx + r, cy + r), fill=(20 + 50 * i, 30, 200 - 40 * i), outline=(0, 0, 0)
        )
        draw.line((left + 10, bottom - 20, right - 10, top + 20), fill=(0, 0, 0), width=2)
    return page
