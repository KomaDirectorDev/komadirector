"""Panel detection via OpenCV gutter masks, morphological closing, and external contours."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

import cv2
import numpy as np
from numpy.typing import NDArray

BBox = tuple[int, int, int, int]
"""``(x, y, width, height)`` in pixels of the input image."""

Polygon = tuple[tuple[float, float], ...]
"""Vertices normalised to the panel bounding box."""

GrayImage = NDArray[np.uint8]
ReadingOrder = Literal["rtl", "ltr"]


@dataclass(frozen=True)
class DetectedPanel:
    """Single detected comic/manga panel on a logical page."""

    bbox: BBox
    area_ratio: float
    """Bounding box area divided by the area of the logical page."""
    polygon: Polygon | None = None
    region: int = 0
    """Logical page inside the image. Lower is read first (spread: 0 then 1)."""


class PanelDetector(Protocol):
    """Protocol for panel detectors operating on BGR images."""

    def detect(self, image: NDArray[np.uint8]) -> list[DetectedPanel]:
        """Detect panels in a BGR or grayscale uint8 image."""
        ...


@dataclass(frozen=True)
class DetectorConfig:
    """Tuning parameters for ``OpenCVPanelDetector``."""

    spread_aspect: float = 1.2
    spread_band: tuple[float, float] = (0.48, 0.52)
    gutter_fill: float = 0.985
    gutter_min_width_ratio: float = 0.003
    dark_border_median: float = 40.0
    light_tolerance: int = 25
    dark_tolerance: int = 40
    min_panel_area_ratio: float = 0.015
    min_panel_width_ratio: float = 0.06
    min_panel_height_ratio: float = 0.04
    min_coverage: float = 0.25
    polygon_epsilon: float = 0.01
    polygon_max_vertices: int = 8
    rectangle_fill: float = 0.97
    split_spreads: bool = True
    reading_order: ReadingOrder = "rtl"


def border_median(gray: GrayImage) -> float:
    """Median intensity of a thin frame around the image."""
    height, width = gray.shape
    margin = max(1, min(height // 2, width // 2, max(2, round(min(height, width) * 0.01))))
    border = np.concatenate(
        (
            gray[:margin, :].ravel(),
            gray[-margin:, :].ravel(),
            gray[margin:-margin, :margin].ravel(),
            gray[margin:-margin, -margin:].ravel(),
        )
    )
    return float(np.median(border))


class OpenCVPanelDetector:
    """CPU-only panel detector using border-adaptive background masks and contours."""

    def __init__(self, config: DetectorConfig | None = None) -> None:
        self.config = config or DetectorConfig()

    def detect(self, image: NDArray[np.uint8]) -> list[DetectedPanel]:
        """Detect panels on a single page or two-page spread."""
        gray = self._to_gray(image)
        _, width = gray.shape
        split = self.find_spread_split(gray) if self.config.split_spreads else None
        if split is None:
            return self._detect_page(gray, offset_x=0, region=0)
        if self.config.reading_order == "rtl":
            right = self._detect_page(gray[:, split:width], offset_x=split, region=0)
            left = self._detect_page(gray[:, 0:split], offset_x=0, region=1)
            return right + left
        left = self._detect_page(gray[:, 0:split], offset_x=0, region=0)
        right = self._detect_page(gray[:, split:width], offset_x=split, region=1)
        return left + right

    def find_spread_split(self, gray: GrayImage) -> int | None:
        """Return the x position of the centre gutter of a two-page spread, if any."""
        height, width = gray.shape
        if width / height <= self.config.spread_aspect:
            return None
        low, high = self.config.spread_band
        start, stop = int(width * low), int(np.ceil(width * high))
        background = self._background_mask(gray, border_median(gray))[:, start:stop]
        is_gutter = background.mean(axis=0) >= self.config.gutter_fill

        best_start, best_length, run_start = 0, 0, 0
        for index, flag in enumerate([*is_gutter.tolist(), False]):
            if flag:
                continue
            if index - run_start > best_length:
                best_start, best_length = run_start, index - run_start
            run_start = index + 1

        if best_length < max(3, round(width * self.config.gutter_min_width_ratio)):
            return None
        return start + best_start + best_length // 2

    @staticmethod
    def _to_gray(image: NDArray[np.uint8]) -> GrayImage:
        if image.dtype != np.uint8 or image.ndim not in (2, 3) or image.size == 0:
            raise ValueError("expected a non-empty uint8 grayscale or BGR image")
        if image.ndim == 2:
            return image
        return np.asarray(cv2.cvtColor(image, cv2.COLOR_BGR2GRAY), dtype=np.uint8)

    def _background_mask(self, gray: GrayImage, median: float) -> NDArray[np.bool_]:
        if median < self.config.dark_border_median:
            return gray <= median + self.config.dark_tolerance
        # Panels bleeding off the page can drag the median down; clamp to paper tones.
        paper = max(median, 200.0)
        return gray >= paper - self.config.light_tolerance

    def _detect_page(self, gray: GrayImage, *, offset_x: int, region: int) -> list[DetectedPanel]:
        height, width = gray.shape
        page_area = float(width * height)
        # Foreground = anything that is not gutter. On light pages that is ink; on dark
        # flashback pages it is the bright art and outlines.
        foreground = np.where(self._background_mask(gray, border_median(gray)), 0, 255).astype(np.uint8)
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
        padded = cv2.copyMakeBorder(foreground, 4, 4, 4, 4, cv2.BORDER_CONSTANT, value=(0,))
        closed = cv2.morphologyEx(padded, cv2.MORPH_CLOSE, kernel)[4:-4, 4:-4]
        contours, _ = cv2.findContours(
            np.ascontiguousarray(closed), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE
        )

        panels: list[DetectedPanel] = []
        coverage = np.zeros((height, width), dtype=np.uint8)
        for contour in contours:
            contour_arr = np.asarray(contour, dtype=np.int32)
            x, y, w, h = cv2.boundingRect(contour_arr)
            area = float(cv2.contourArea(contour_arr))
            if (
                w < width * self.config.min_panel_width_ratio
                or h < height * self.config.min_panel_height_ratio
                or area < page_area * self.config.min_panel_area_ratio
            ):
                continue
            cv2.drawContours(coverage, [contour_arr], -1, (255,), thickness=cv2.FILLED)
            panels.append(
                DetectedPanel(
                    bbox=(x + offset_x, y, w, h),
                    area_ratio=min(1.0, (w * h) / page_area),
                    polygon=self._polygon(contour_arr, (x, y, w, h)),
                    region=region,
                )
            )

        if not panels or np.count_nonzero(coverage) / page_area < self.config.min_coverage:
            return [DetectedPanel(bbox=(offset_x, 0, width, height), area_ratio=1.0, region=region)]
        return panels

    def _polygon(self, contour: NDArray[np.int32], bbox: BBox) -> Polygon | None:
        """Normalised outline of a non-rectangular (slanted) panel, otherwise ``None``."""
        x, y, w, h = bbox
        contour_area = float(cv2.contourArea(contour))
        approx = cv2.approxPolyDP(contour, self.config.polygon_epsilon * cv2.arcLength(contour, True), True)
        if not 3 <= len(approx) <= self.config.polygon_max_vertices:
            return None
        approx_area = float(cv2.contourArea(approx))
        box_area = float(max(1, w - 1) * max(1, h - 1))
        if approx_area / box_area >= self.config.rectangle_fill:
            return None
        # Reject simplifications that no longer describe the outline.
        if abs(approx_area - contour_area) > 0.05 * contour_area:
            return None
        return tuple(
            (
                round(float(np.clip((int(px) - x) / max(1, w - 1), 0.0, 1.0)), 4),
                round(float(np.clip((int(py) - y) / max(1, h - 1), 0.0, 1.0)), 4),
            )
            for px, py in np.asarray(approx).reshape(-1, 2)
        )
