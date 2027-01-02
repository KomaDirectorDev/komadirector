"""Heuristic speech-bubble detection and Telea inpainting."""

from __future__ import annotations

import logging

import cv2
import numpy as np
from numpy.typing import NDArray

log = logging.getLogger(__name__)

DEFAULT_WHITE_THRESHOLD = 235
DEFAULT_DARK_THRESHOLD = 100
DEFAULT_INPAINT_RADIUS = 5
DEFAULT_DILATE_ITERATIONS = 2

_DENSITY_RANGE = (0.02, 0.6)  # dark-pixel share inside a bubble (the lettering)
_MIN_AREA_RATIO = 0.0008
_MAX_AREA_RATIO = 0.5
_MORPH_SIZE = 9
_MIN_MAX_OUTLINE_PX = 10
_MAX_MAX_OUTLINE_PX = 28
_OUTLINE_BLOB_RATIO = 0.08  # widest outline, as a share of the blob's shorter side
_OUTLINE_RING_SHARE = 0.7  # an outline runs nearly all the way round; hair beside a face does not
_BEYOND_OUTLINE_SHARE = 0.15  # an outline ends everywhere at once; uneven hair goes on in places


def _absorb_outline(
    blob_roi: NDArray[np.uint8],
    gray_roi: NDArray[np.uint8],
    white_threshold: int,
    dark_threshold: int,
    max_outline_px: int,
) -> tuple[NDArray[np.uint8], bool]:
    """Estimate a bubble's dark outline width and absorb the outline plus soft anti-aliased edge."""
    dist = np.asarray(cv2.distanceTransform(cv2.bitwise_not(blob_roi), cv2.DIST_L2, 5), dtype=np.float32)
    probe_max = max_outline_px + 15
    in_range = (dist > 0) & (dist < probe_max + 0.5)
    vals = gray_roi[in_range]
    dists = dist[in_range]
    bins = np.rint(dists).astype(np.int32)
    counts = np.bincount(bins, minlength=probe_max + 1)

    def ring_share(hits: NDArray[np.bool_]) -> NDArray[np.float64]:
        """Share of hit pixels per ring of 1 px around the blob; 0 for rings that are too small."""
        share = np.bincount(bins, weights=hits.astype(np.float64), minlength=probe_max + 1)
        return np.asarray(np.where(counts >= 8, share / np.maximum(counts, 1), 0.0), dtype=np.float64)

    dark_share = ring_share(vals <= dark_threshold)
    if float(np.max(dark_share[1:5])) < 0.25:
        return blob_roi, False

    peak_d = 1 + int(np.argmax(dark_share[1:5]))
    outline_end = 0
    for d in range(peak_d, max_outline_px + 1):
        if counts[d] >= 8 and dark_share[d] < _OUTLINE_RING_SHARE:
            outline_end = d - 1
            break
    if outline_end == 0 or float(dark_share[outline_end + 3]) > _BEYOND_OUTLINE_SHARE:
        # Dark for longer than an outline can be wide, or still dark in places just beyond its end:
        # hair or a dark background.
        return blob_roi, False

    white_share = ring_share(vals >= white_threshold)[outline_end + 1 : outline_end + 10]
    far = vals[(dists > outline_end + 10.5) & (dists <= outline_end + 14.5)]
    if (
        float(np.max(white_share)) > 0.5
        and far.size
        and float(np.median(far)) <= 0.5 * (dark_threshold + white_threshold)
    ):
        # A thin white halo on a dark scene: starting on the halo would leave a solid white patch.
        return blob_roi, False

    background = vals[(dists > outline_end + 1.5) & (dists <= outline_end + 6.5)]
    bg_luma = float(np.median(background)) if background.size else float(dark_threshold + 40)
    aa_threshold = int(min(220, max(dark_threshold + 20, 0.5 * (dark_threshold + bg_luma))))
    soft_share = ring_share(vals < bg_luma - 18.0)
    radius = outline_end + 1
    while radius < outline_end + 5 and soft_share[radius] >= _OUTLINE_RING_SHARE:
        radius += 1

    candidate = (blob_roi > 0) | ((dist <= radius) & ((dist <= peak_d) | (gray_roi <= aa_threshold)))
    _, labels = cv2.connectedComponents(candidate.astype(np.uint8), connectivity=8)
    # The blob is one filled contour, so a single label holds it and the ink that touches it.
    absorbed = (labels == labels.flat[int(np.argmax(blob_roi))]).astype(np.uint8) * np.uint8(255)
    k3 = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    return np.asarray(cv2.dilate(absorbed, k3, iterations=1), dtype=np.uint8), True


def find_bubbles(
    image: NDArray[np.uint8],
    *,
    white_threshold: int = DEFAULT_WHITE_THRESHOLD,
    dark_threshold: int = DEFAULT_DARK_THRESHOLD,
    dilate_iterations: int = DEFAULT_DILATE_ITERATIONS,
) -> NDArray[np.uint8]:
    """Return a uint8 mask (0/255) of speech-bubble regions containing dark lettering.

    Detects near-white candidate blobs with dark interior lettering. When
    ``dilate_iterations`` is positive, each bubble mask also grows across its
    dark outline and anti-aliased edge, so Telea inpainting starts on clean
    background pixels. An outline is a band that is dark nearly all the way
    round, narrow for the size of the blob, and ends at about the same width everywhere.

    Args:
        image: Non-empty uint8 grayscale or BGR image array.
        white_threshold: Minimum grayscale intensity (0-255) for bright bubble interiors.
        dark_threshold: Maximum grayscale intensity (0-255) counted as dark lettering
            or dark bubble outlines.
        dilate_iterations: Morphological dilation steps applied to bubble masks.
            Pass ``0`` to return the raw interior contour mask without outline expansion.

    Returns:
        Single-channel uint8 mask with ``255`` inside detected bubble regions and
        ``0`` elsewhere.

    Raises:
        ValueError: If ``image`` is empty, not ``uint8``, or not 2D/3D.
    """
    if image.dtype != np.uint8 or image.ndim not in (2, 3) or image.size == 0:
        raise ValueError("expected a non-empty uint8 grayscale or BGR image")
    gray = image if image.ndim == 2 else np.asarray(cv2.cvtColor(image, cv2.COLOR_BGR2GRAY), dtype=np.uint8)
    height, width = gray.shape
    area = float(height * width)

    _, white_raw = cv2.threshold(gray, white_threshold, 255, cv2.THRESH_BINARY)
    white = np.asarray(white_raw, dtype=np.uint8)
    kernel = np.ones((_MORPH_SIZE, _MORPH_SIZE), np.uint8)
    white_clean = cv2.morphologyEx(white, cv2.MORPH_OPEN, kernel)
    white_clean = cv2.morphologyEx(white_clean, cv2.MORPH_CLOSE, kernel)
    _, dark_raw = cv2.threshold(gray, dark_threshold, 255, cv2.THRESH_BINARY_INV)
    dark = np.asarray(dark_raw, dtype=np.uint8)

    max_outline_px = max(_MIN_MAX_OUTLINE_PX, min(_MAX_MAX_OUTLINE_PX, round(min(height, width) * 0.025)))
    base_mask = np.zeros_like(gray)
    outline_mask = np.zeros_like(gray) if dilate_iterations > 0 else None
    blob_count = 0
    absorbed_count = 0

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
        dark_slice = dark[y : y + h, x : x + w]
        density = cv2.countNonZero(cv2.bitwise_and(dark_slice, blob)) / blob_area
        if not _DENSITY_RANGE[0] <= density <= _DENSITY_RANGE[1]:
            continue
        blob_count += 1
        base_mask[y : y + h, x : x + w] = cv2.bitwise_or(base_mask[y : y + h, x : x + w], blob)
        if outline_mask is None:
            continue

        # A dark band that is wide for the size of the blob is hair or shade, not an outline.
        outline_px = min(max_outline_px, max(4, round(_OUTLINE_BLOB_RATIO * min(w, h))))
        pad = outline_px + 20
        rx0 = max(0, x - pad)
        ry0 = max(0, y - pad)
        rx1 = min(width, x + w + pad)
        ry1 = min(height, y + h + pad)

        blob_roi = np.zeros((ry1 - ry0, rx1 - rx0), dtype=np.uint8)
        blob_roi[y - ry0 : y - ry0 + h, x - rx0 : x - rx0 + w] = blob

        # Only absorb an outline when the blob actually borders dark ink.
        near_ring = cv2.subtract(cv2.dilate(blob_roi, kernel), blob_roi)
        ring_px = cv2.countNonZero(near_ring)
        dark_ring_px = int(np.count_nonzero((near_ring > 0) & (dark[ry0:ry1, rx0:rx1] > 0)))
        if ring_px > 0 and (dark_ring_px / ring_px) >= 0.15:
            absorbed, did_absorb = _absorb_outline(
                blob_roi,
                gray[ry0:ry1, rx0:rx1],
                white_threshold,
                dark_threshold,
                outline_px,
            )
            if did_absorb:
                absorbed_count += 1
                outline_mask[ry0:ry1, rx0:rx1] = cv2.bitwise_or(outline_mask[ry0:ry1, rx0:rx1], absorbed)

    if outline_mask is not None:
        # Grow slightly so bubble outlines are inside the inpaint region.
        base_dilated = cv2.dilate(base_mask, np.ones((5, 5), np.uint8), iterations=dilate_iterations)
        mask = np.asarray(cv2.bitwise_or(base_dilated, outline_mask), dtype=np.uint8)
    else:
        mask = np.asarray(base_mask, dtype=np.uint8)

    if log.isEnabledFor(logging.DEBUG):
        log.debug(
            "find_bubbles %dx%d: blobs=%d outlines_absorbed=%d mask_px=%d",
            width,
            height,
            blob_count,
            absorbed_count,
            cv2.countNonZero(mask),
        )
    return mask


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
