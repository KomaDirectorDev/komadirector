"""``segment.opencv`` plugin: detect panels, sort in reading order, and crop to PNG files."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from komadirector.plugins import Health, Job, ModelLicence, Progress, Result, Role, SegmentInput
from pydantic import BaseModel, Field, JsonValue

from ._health import opencv_health


class OpenCVSegmentSettings(BaseModel):
    """Settings schema for ``segment.opencv``."""

    reading_order: Literal["rtl", "ltr"] = Field(
        "rtl",
        description="Reading order within rows and two-page spreads ('rtl' for manga, 'ltr' for comics)",
    )
    split_spreads: bool = Field(
        True,
        description="Split wide two-page spreads along a detected centre gutter before panel detection",
    )
    min_panel_area_ratio: float = Field(
        0.015,
        ge=0.001,
        le=0.5,
        description="Minimum panel contour area as a fraction of the logical page area",
    )
    gutter_fill: float = Field(
        0.985,
        ge=0.8,
        le=1.0,
        description="Minimum fraction of background pixels in a column to count as a centre spread gutter",
    )
    sort_tolerance: int = Field(
        12,
        ge=0,
        le=200,
        description="Pixel overlap tolerance for XY-cut row and column grouping",
    )


class OpenCVSegment:
    """Detect and crop panels from a page using OpenCV gutter/contour analysis."""

    id = "segment.opencv"
    version = "1.0.0"
    role = Role.SEGMENT
    model_licence = ModelLicence(status="none")
    capabilities: frozenset[str] = frozenset()
    settings_schema: type[BaseModel] = OpenCVSegmentSettings
    uses_seed = False
    resource = "cpu"

    def health(self) -> Health:
        """Report plugin readiness without importing heavy CV dependencies."""
        return opencv_health()

    def run(self, job: Job, settings: OpenCVSegmentSettings, progress: Progress) -> Result:
        """Segment ``job.input.page`` into ordered cut PNGs inside ``job.output_dir``."""
        from ._images import load_bgr, save_bgr
        from .detector import DetectorConfig, OpenCVPanelDetector
        from .sorter import sort_panels

        assert isinstance(job.input, SegmentInput)
        progress.check_cancelled()
        model_id = f"{self.id}@{self.version}"
        try:
            image = load_bgr(job.input.page)
        except (OSError, ValueError) as exc:
            return Result.failure(f"cannot load page: {exc}", model=model_id)

        progress.check_cancelled()
        progress.report(0.1, "detecting panels")
        detector = OpenCVPanelDetector(
            DetectorConfig(
                gutter_fill=settings.gutter_fill,
                min_panel_area_ratio=settings.min_panel_area_ratio,
                split_spreads=settings.split_spreads,
                reading_order=settings.reading_order,
            )
        )
        detected = detector.detect(image)
        ordered = sort_panels(
            detected,
            tolerance=settings.sort_tolerance,
            reading_order=settings.reading_order,
        )

        progress.check_cancelled()
        outputs: list[Path] = []
        cuts: list[JsonValue] = []
        total = len(ordered)
        for index, panel in enumerate(ordered):
            progress.check_cancelled()
            x, y, w, h = panel.bbox
            path = job.output_dir / f"cut_{index + 1:02d}.png"
            save_bgr(path, image[y : y + h, x : x + w])
            outputs.append(path)

            box: list[JsonValue] = [x, y, w, h]
            cut_entry: dict[str, JsonValue] = {
                "file": path.name,
                "box": box,
                "region": panel.region,
            }
            if panel.polygon is not None:
                cut_entry["polygon"] = [[px, py] for px, py in panel.polygon]
            cuts.append(cut_entry)
            progress.report(0.1 + 0.9 * ((index + 1) / max(1, total)), f"cut {index + 1}/{total}")

        return Result.success(
            outputs,
            data={"cuts": cuts, "reading_order": settings.reading_order},
            model=model_id,
        )
