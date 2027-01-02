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
_TAIL_MAX_EXTRA_RATIO = 0.35
_TAIL_MAX_PAD_PX = 120


def _close_border_notches(
    blob: NDArray[np.uint8],
    dark_roi: NDArray[np.uint8],
    x: int,
    y: int,
    img_w: int,
    img_h: int,
) -> NDArray[np.uint8]:
    """Close dark lettering notches on image borders spanned by an edge-clipped bubble."""
    bh, bw = blob.shape
    closed = blob.copy()
    modified = False

    if x == 0:
        ys = np.flatnonzero(closed[:, 0])
        if ys.size >= 2:
            y0, y1 = int(ys[0]), int(ys[-1])
            gap = (closed[y0 : y1 + 1, 0] == 0) & (dark_roi[y0 : y1 + 1, 0] > 0)
            if np.any(gap):
                closed[y0 : y1 + 1, 0][gap] = 255
                modified = True
    if x + bw == img_w:
        ys = np.flatnonzero(closed[:, bw - 1])
        if ys.size >= 2:
            y0, y1 = int(ys[0]), int(ys[-1])
            gap = (closed[y0 : y1 + 1, bw - 1] == 0) & (dark_roi[y0 : y1 + 1, bw - 1] > 0)
            if np.any(gap):
                closed[y0 : y1 + 1, bw - 1][gap] = 255
                modified = True
    if y == 0:
        xs = np.flatnonzero(closed[0, :])
        if xs.size >= 2:
            x0, x1 = int(xs[0]), int(xs[-1])
            gap = (closed[0, x0 : x1 + 1] == 0) & (dark_roi[0, x0 : x1 + 1] > 0)
            if np.any(gap):
                closed[0, x0 : x1 + 1][gap] = 255
                modified = True
    if y + bh == img_h:
        xs = np.flatnonzero(closed[bh - 1, :])
        if xs.size >= 2:
            x0, x1 = int(xs[0]), int(xs[-1])
            gap = (closed[bh - 1, x0 : x1 + 1] == 0) & (dark_roi[bh - 1, x0 : x1 + 1] > 0)
            if np.any(gap):
                closed[bh - 1, x0 : x1 + 1][gap] = 255
                modified = True

    if not modified:
        return blob
    contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    filled = np.zeros_like(blob)
    cv2.drawContours(filled, contours, -1, (255,), thickness=cv2.FILLED)
    return filled


def _recover_tail(
    blob_roi: NDArray[np.uint8],
    white_roi: NDArray[np.uint8],
    blob_area: float,
    touches_img_edge: tuple[bool, bool, bool, bool],
) -> NDArray[np.uint8]:
    """Recover narrow white bubble tails removed by morphological opening inside a padded ROI."""
    combined = cv2.bitwise_or(white_roi, blob_roi)
    num_labels, labels = cv2.connectedComponents(combined, connectivity=4)
    if num_labels <= 1:
        return blob_roi
    blob_labels = np.unique(labels[blob_roi > 0])
    blob_labels = blob_labels[blob_labels > 0]
    if blob_labels.size == 0:
        return blob_roi
    comp = np.isin(labels, blob_labels)
    extra = comp & (blob_roi == 0)
    extra_count = int(np.count_nonzero(extra))
    if extra_count == 0 or extra_count > _TAIL_MAX_EXTRA_RATIO * blob_area:
        return blob_roi
    left_edge, right_edge, top_edge, bottom_edge = touches_img_edge
    if (not left_edge and np.any(extra[:, 0])) or (not right_edge and np.any(extra[:, -1])):
        return blob_roi
    if (not top_edge and np.any(extra[0, :])) or (not bottom_edge and np.any(extra[-1, :])):
        return blob_roi
    out = blob_roi.copy()
    out[extra] = 255
    return out


def _absorb_outline(
    blob_roi: NDArray[np.uint8],
    gray_roi: NDArray[np.uint8],
    dark_threshold: int,
    max_outline_px: int,
) -> tuple[NDArray[np.uint8], bool]:
    """Estimate a bubble's dark outline width and absorb the outline plus soft anti-aliased edge."""
    dist = np.asarray(cv2.distanceTransform(cv2.bitwise_not(blob_roi), cv2.DIST_L2, 5), dtype=np.float32)
    probe_max = max_outline_px + 4

    d_bin = np.rint(dist).astype(np.int32)
    in_range = (d_bin >= 1) & (d_bin <= probe_max)
    if not np.any(in_range):
        return blob_roi, False

    bins = d_bin[in_range]
    vals = gray_roi[in_range]
    counts = np.bincount(bins, minlength=probe_max + 1)
    dark_counts = np.bincount(
        bins,
        weights=(vals <= dark_threshold).astype(np.float64),
        minlength=probe_max + 1,
    )
    ring_valid = counts >= 8
    ring_dark_frac = np.zeros(probe_max + 1, dtype=np.float64)
    ring_dark_frac[ring_valid] = dark_counts[ring_valid] / counts[ring_valid]

    inner_end = min(5, probe_max + 1)
    inner_slice = ring_dark_frac[1:inner_end]
    if inner_slice.size == 0 or float(np.max(inner_slice)) < 0.25:
        return blob_roi, False

    peak_d = 1 + int(np.argmax(inner_slice))
    outline_end = 0
    for d in range(peak_d, max_outline_px + 1):
        if ring_valid[d] and ring_dark_frac[d] < 0.20:
            outline_end = d - 1
            break
    if outline_end == 0:
        # Dark ring stays dark all the way out: dark background rather than a bubble outline.
        return blob_roi, False

    bg_mask = (dist > (outline_end + 1.5)) & (dist <= (min(probe_max, outline_end + 6) + 0.5))
    bg_luma = float(np.median(gray_roi[bg_mask])) if np.any(bg_mask) else float(dark_threshold + 40)
    aa_threshold = int(min(220, max(dark_threshold + 20, 0.5 * (dark_threshold + bg_luma))))

    aa_extra = 0
    for d in range(outline_end + 1, min(probe_max, outline_end + 4) + 1):
        if not ring_valid[d]:
            break
        ring_vals = vals[bins == d]
        if float(np.count_nonzero(ring_vals < bg_luma - 18.0)) / float(ring_vals.size) >= 0.20:
            aa_extra = d - outline_end
        else:
            break

    radius = outline_end + aa_extra + 1
    candidate = (blob_roi > 0) | ((dist <= radius) & ((dist <= peak_d) | (gray_roi <= aa_threshold)))
    _, labels = cv2.connectedComponents(candidate.astype(np.uint8), connectivity=8)
    blob_labels = np.unique(labels[blob_roi > 0])
    blob_labels = blob_labels[blob_labels > 0]
    absorbed = np.asarray(np.isin(labels, blob_labels), dtype=np.uint8) * np.uint8(255)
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
    ``dilate_iterations`` is positive, each bubble mask also closes dark
    border-touching lettering notches, recovers narrow bubble tails removed by
    morphological opening, and expands isotropically across its dark outline
    and anti-aliased edge so Telea inpainting starts on clean background pixels.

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

        if outline_mask is None:
            base_mask[y : y + h, x : x + w] = cv2.bitwise_or(base_mask[y : y + h, x : x + w], blob)
            continue

        blob = _close_border_notches(blob, dark_slice, x, y, width, height)
        tail_pad = min(max(w, h) // 2, _TAIL_MAX_PAD_PX)
        pad = max(tail_pad, max_outline_px + 8)
        rx0 = max(0, x - pad)
        ry0 = max(0, y - pad)
        rx1 = min(width, x + w + pad)
        ry1 = min(height, y + h + pad)

        blob_roi = np.zeros((ry1 - ry0, rx1 - rx0), dtype=np.uint8)
        blob_roi[y - ry0 : y - ry0 + h, x - rx0 : x - rx0 + w] = blob

        # Only recover narrow tails and absorb outlines when the blob actually borders dark ink.
        near_ring = cv2.subtract(cv2.dilate(blob_roi, kernel), blob_roi)
        ring_px = cv2.countNonZero(near_ring)
        dark_ring_px = int(np.count_nonzero((near_ring > 0) & (dark[ry0:ry1, rx0:rx1] > 0)))
        if ring_px > 0 and (dark_ring_px / ring_px) >= 0.15:
            touches = (x == 0, x + w == width, y == 0, y + h == height)
            blob_roi = _recover_tail(blob_roi, white[ry0:ry1, rx0:rx1], blob_area, touches)
            absorbed, did_absorb = _absorb_outline(
                blob_roi,
                gray[ry0:ry1, rx0:rx1],
                dark_threshold,
                max_outline_px,
            )
            if did_absorb:
                absorbed_count += 1
                outline_mask[ry0:ry1, rx0:rx1] = cv2.bitwise_or(outline_mask[ry0:ry1, rx0:rx1], absorbed)

        base_mask[ry0:ry1, rx0:rx1] = cv2.bitwise_or(base_mask[ry0:ry1, rx0:rx1], blob_roi)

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
