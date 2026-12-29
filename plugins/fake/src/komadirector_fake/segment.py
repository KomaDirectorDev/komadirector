from __future__ import annotations

from typing import Any, cast

from komadirector.plugins import Health, Job, ModelLicence, Progress, Result, Role, SegmentInput
from PIL import Image, ImageOps
from pydantic import BaseModel, Field


class GutterSettings(BaseModel):
    white_level: int = Field(235, ge=1, le=255, description="Pixels at least this bright count as gutter")
    white_fraction: float = Field(0.99, gt=0, le=1, description="Share of white pixels a gutter line needs")
    min_gutter: int = Field(6, ge=1, description="Narrowest gutter, in pixels")
    min_cut: int = Field(32, ge=1, description="Smallest cut kept, in pixels (width and height)")
    right_to_left: bool = Field(True, description="Reading order within a row (manga: right to left)")


Box = tuple[int, int, int, int]  # left, top, right, bottom


class FakeGutters:
    """Splits a page into cuts along white gutters (recursive XY cut). No AI."""

    id = "segment.fake-gutters"
    version = "1.0.0"
    role = Role.SEGMENT
    model_licence = ModelLicence(status="none")
    capabilities: frozenset[str] = frozenset()
    settings_schema = GutterSettings
    uses_seed = False

    def health(self) -> Health:
        return Health.ok()

    def run(self, job: Job, settings: GutterSettings, progress: Progress) -> Result:
        assert isinstance(job.input, SegmentInput)
        with Image.open(job.input.page) as page_file:
            page = ImageOps.exif_transpose(page_file).convert("RGB")
        white = page.convert("L").point(lambda v: 255 if v >= settings.white_level else 0)
        boxes = self._split(white, (0, 0, page.width, page.height), settings, horizontal=True, depth=0)
        outputs = []
        cuts: list[dict[str, Any]] = []
        for i, box in enumerate(boxes):
            progress.check_cancelled()
            path = job.output_dir / f"cut_{i + 1:02d}.png"
            page.crop(box).save(path)
            outputs.append(path)
            left, top, right, bottom = box
            cuts.append({"file": path.name, "box": [left, top, right - left, bottom - top]})
            progress.report((i + 1) / len(boxes), f"cut {i + 1}/{len(boxes)}")
        return Result.success(outputs, data={"cuts": cuts}, model=f"{self.id}@{self.version}")

    def _profile(self, white: Image.Image, box: Box, horizontal: bool) -> list[float]:
        """Share of white pixels per row (horizontal) or column, in 0..1."""
        region = white.crop(box)
        size = (1, region.height) if horizontal else (region.width, 1)
        line = region.resize(size, Image.Resampling.BOX)
        values = cast("list[int]", list(line.get_flattened_data()))  # one band: plain ints
        return [v / 255.0 for v in values]

    def _split(
        self, white: Image.Image, box: Box, s: GutterSettings, horizontal: bool, depth: int
    ) -> list[Box]:
        """Split along gutters across `horizontal` rows first, else across columns; recurse."""
        box = self._trim(white, box, s)
        left, top, right, bottom = box
        if right - left < s.min_cut or bottom - top < s.min_cut:
            return []
        parts = self._parts(self._profile(white, box, horizontal), s)
        if len(parts) <= 1:
            horizontal = not horizontal
            parts = self._parts(self._profile(white, box, horizontal), s)
            if len(parts) <= 1 or depth > 8:
                return [box]  # no gutter either way: a cut
        children: list[Box] = [
            (left, top + a, right, top + b) if horizontal else (left + a, top, left + b, bottom)
            for a, b in parts
        ]
        if not horizontal and s.right_to_left:
            children.reverse()
        return [cut for child in children for cut in self._split(white, child, s, not horizontal, depth + 1)]

    def _parts(self, profile: list[float], s: GutterSettings) -> list[tuple[int, int]]:
        """Content runs separated by white runs of at least `min_gutter`."""
        parts: list[tuple[int, int]] = []
        start: int | None = None
        white_run = 0
        for i, share in enumerate(profile):
            if share >= s.white_fraction:
                white_run += 1
                if start is not None and white_run >= s.min_gutter:
                    parts.append((start, i - white_run + 1))
                    start = None
            else:
                if start is None:
                    start = i
                white_run = 0
        if start is not None:
            parts.append((start, len(profile)))
        return [(a, b) for a, b in parts if b - a >= 1]

    def _trim(self, white: Image.Image, box: Box, s: GutterSettings) -> Box:
        left, top = box[0], box[1]
        rows = self._profile(white, box, horizontal=True)
        cols = self._profile(white, box, horizontal=False)
        content_rows = [i for i, v in enumerate(rows) if v < s.white_fraction]
        content_cols = [i for i, v in enumerate(cols) if v < s.white_fraction]
        if not content_rows or not content_cols:
            return (left, top, left, top)
        return (
            left + content_cols[0],
            top + content_rows[0],
            left + content_cols[-1] + 1,
            top + content_rows[-1] + 1,
        )
