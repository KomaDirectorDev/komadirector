"""Heuristic speech-bubble detection and Telea inpainting."""

from __future__ import annotations

import cv2
import numpy as np
from numpy.typing import NDArray

DEFAULT_WHITE_THRESHOLD = 235
DEFAULT_DARK_THRESHOLD = 100
DEFAULT_INPAINT_RADIUS = 5
DEFAULT_DILATE_ITERATIONS = 2

_DENSITY_RANGE = (0.02, 0.6)  # dark-pixel share inside a bubble (the lettering)
_MIN_AREA_RATIO = 0.0008
_MAX_AREA_RATIO = 0.5
_MORPH_SIZE = 9


def find_bubbles(
    image: NDArray[np.uint8],
    *,
    white_threshold: int = DEFAULT_WHITE_THRESHOLD,
    dark_threshold: int = DEFAULT_DARK_THRESHOLD,
    dilate_iterations: int = DEFAULT_DILATE_ITERATIONS,
) -> NDArray[np.uint8]:
    """Return a uint8 mask (0/255) of large near-white blobs containing dark lettering."""
    if image.dtype != np.uint8 or image.ndim not in (2, 3) or image.size == 0:
        raise ValueError("expected a non-empty uint8 grayscale or BGR image")
    gray = image if image.ndim == 2 else np.asarray(cv2.cvtColor(image, cv2.COLOR_BGR2GRAY), dtype=np.uint8)
    height, width = gray.shape
    area = float(height * width)

    _, white = cv2.threshold(gray, white_threshold, 255, cv2.THRESH_BINARY)
    kernel = np.ones((_MORPH_SIZE, _MORPH_SIZE), np.uint8)
    white_clean = cv2.morphologyEx(white, cv2.MORPH_OPEN, kernel)
    white_clean = cv2.morphologyEx(white_clean, cv2.MORPH_CLOSE, kernel)
    _, dark = cv2.threshold(gray, dark_threshold, 255, cv2.THRESH_BINARY_INV)

    mask = np.zeros_like(gray)
    contours, _ = cv2.findContours(white_clean, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    for contour in contours:
        contour_arr = np.asarray(contour, dtype=np.int32)
        blob_area = float(cv2.contourArea(contour_arr))
        if not _MIN_AREA_RATIO <= blob_area / area <= _MAX_AREA_RATIO:
            continue
        # Work on the contour's bounding box only: a full-frame buffer per contour is wasteful.
        x, y, w, h = cv2.boundingRect(contour_arr)
        blob = np.zeros((h, w), dtype=np.uint8)
        cv2.drawContours(blob, [contour_arr], -1, (255,), thickness=cv2.FILLED, offset=(-x, -y))
        density = cv2.countNonZero(cv2.bitwise_and(dark[y : y + h, x : x + w], blob)) / blob_area
        if not _DENSITY_RANGE[0] <= density <= _DENSITY_RANGE[1]:
            continue
        mask[y : y + h, x : x + w] = cv2.bitwise_or(mask[y : y + h, x : x + w], blob)

    if dilate_iterations > 0:
        # Grow slightly so bubble outlines are inside the inpaint region.
        mask = cv2.dilate(mask, np.ones((5, 5), np.uint8), iterations=dilate_iterations)
    return np.asarray(mask, dtype=np.uint8)


def clean_image(
    image: NDArray[np.uint8],
    mask: NDArray[np.uint8],
    *,
    inpaint_radius: int = DEFAULT_INPAINT_RADIUS,
) -> NDArray[np.uint8]:
    """Telea-inpaint masked bubble regions, returning a clean uint8 image."""
    if cv2.countNonZero(mask) == 0:
        return image.copy()
    cleaned = cv2.inpaint(image, mask, inpaintRadius=inpaint_radius, flags=cv2.INPAINT_TELEA)
    return np.asarray(cleaned, dtype=np.uint8)
