"""Boundary classification, perceptual hashing, style detection, and still-scene template prompts."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

import cv2
import numpy as np
from numpy.typing import NDArray

from .bubbles import clean_image, find_bubbles

Category = Literal["continuous", "soft", "hard"]
Style = Literal["color", "monochrome"]
StyleSetting = Literal["auto", "monochrome", "color"]

_STYLE_TAGS: dict[Style, str] = {
    "monochrome": "monochrome, greyscale, manga, screentone, ink lineart",
    "color": "anime, full color, clean lineart, cel shading",
}

_CATEGORY_TAGS: dict[Category, str] = {
    "continuous": "consistent composition, subtle pose variation, same scene",
    "soft": "related scene, consistent character, mid-action still",
    "hard": "distinct scene, dramatic framing, standalone still",
}


@dataclass(frozen=True)
class BoundaryAnalysis:
    """Comparison metrics and style resolved for a pair of adjacent cuts."""

    category: Category
    similarity: int
    bubble_change: float
    style: Style


def phash(image: NDArray[np.uint8], bubble_mask: NDArray[np.uint8] | None = None) -> NDArray[np.bool_]:
    """64-bit DCT perceptual hash of a BGR or grayscale image.

    When ``bubble_mask`` is supplied, masked speech-bubble pixels are inpainted first
    so dialogue bubbles do not distort underlying composition similarity.
    """
    target = clean_image(image, bubble_mask) if bubble_mask is not None else image
    gray = target if target.ndim == 2 else cv2.cvtColor(target, cv2.COLOR_BGR2GRAY)
    small = cv2.resize(gray, (32, 32), interpolation=cv2.INTER_AREA).astype(np.float32)
    low = cv2.dct(small)[:8, :8]
    median = float(np.median(low[1:, 1:]))
    return np.asarray((low >= median).flatten(), dtype=np.bool_)


def bubble_mask_change(mask_a: NDArray[np.uint8], mask_b: NDArray[np.uint8]) -> float:
    """Mean normalised pixel difference between two bubble masks resized to 256x256."""
    small_a = cv2.resize(mask_a, (256, 256), interpolation=cv2.INTER_AREA)
    small_b = cv2.resize(mask_b, (256, 256), interpolation=cv2.INTER_AREA)
    diff = float(np.mean(cv2.absdiff(small_a, small_b))) / 255.0
    return round(float(np.clip(diff, 0.0, 1.0)), 4)


def classify_boundary(
    similarity: int,
    bubble_change: float,
    *,
    continuous_max: int = 12,
    soft_max: int = 20,
    bubble_soft: float = 0.30,
    bubble_hard: float = 0.45,
) -> Category:
    """Classify boundary difficulty from pHash Hamming distance and bubble-mask change."""
    if similarity <= continuous_max:
        category: Category = "continuous"
    elif similarity <= soft_max:
        category = "soft"
    else:
        category = "hard"
    if category == "continuous" and bubble_change >= bubble_soft:
        return "soft"
    if category == "soft" and bubble_change >= bubble_hard:
        return "hard"
    return category


def detect_style(
    images: Sequence[NDArray[np.uint8]],
    *,
    threshold: float = 20.0,
    sample_limit: int = 24,
) -> Style:
    """Return ``'color'`` when sampled images carry meaningful HSV saturation, else ``'monochrome'``."""
    if not images:
        return "monochrome"
    step = max(1, len(images) // sample_limit)
    sampled = images[::step][:sample_limit]
    total = 0.0
    for image in sampled:
        small = cv2.resize(image, (64, 64), interpolation=cv2.INTER_AREA)
        if small.ndim == 2:
            continue
        hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
        total += float(np.mean(hsv[:, :, 1]))
    return "color" if total / len(sampled) >= threshold else "monochrome"


def analyze_pair(
    image_a: NDArray[np.uint8],
    image_b: NDArray[np.uint8],
    *,
    style: StyleSetting = "auto",
    ignore_bubbles: bool = True,
    continuous_max: int = 12,
    soft_max: int = 20,
    bubble_soft: float = 0.30,
    bubble_hard: float = 0.45,
) -> BoundaryAnalysis:
    """Compute perceptual similarity, bubble change, boundary category, and style for two cuts."""
    mask_a = find_bubbles(image_a)
    mask_b = find_bubbles(image_b)
    if ignore_bubbles:
        hash_a = phash(image_a, mask_a)
        hash_b = phash(image_b, mask_b)
    else:
        hash_a = phash(image_a)
        hash_b = phash(image_b)
    similarity = int(np.count_nonzero(hash_a != hash_b))
    change = bubble_mask_change(mask_a, mask_b)
    category = classify_boundary(
        similarity,
        change,
        continuous_max=continuous_max,
        soft_max=soft_max,
        bubble_soft=bubble_soft,
        bubble_hard=bubble_hard,
    )
    resolved_style: Style = detect_style((image_a, image_b)) if style == "auto" else style
    return BoundaryAnalysis(
        category=category,
        similarity=similarity,
        bubble_change=change,
        style=resolved_style,
    )


def _mean_brightness(image: NDArray[np.uint8]) -> float:
    gray = image if image.ndim == 2 else cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    return float(np.mean(cv2.resize(gray, (64, 64), interpolation=cv2.INTER_AREA)))


def build_template_prompt(
    image_a: NDArray[np.uint8],
    image_b: NDArray[np.uint8],
    analysis: BoundaryAnalysis,
    extra_tags: str = "",
) -> str:
    """Build a concise tag-style still-scene prompt suitable for CLIP-based image generators."""
    ha, wa = image_a.shape[:2]
    hb, wb = image_b.shape[:2]
    avg_aspect = ((wa / max(1, ha)) + (wb / max(1, hb))) * 0.5
    framing = (
        "wide composition"
        if avg_aspect >= 1.35
        else "vertical composition"
        if avg_aspect <= 0.75
        else "medium framing"
    )
    avg_luma = (_mean_brightness(image_a) + _mean_brightness(image_b)) * 0.5
    if avg_luma < 85.0:
        lighting = "dark lighting"
    elif avg_luma > 190.0:
        lighting = "bright lighting"
    else:
        lighting = "balanced lighting"

    parts = [_STYLE_TAGS[analysis.style]]
    cleaned_extra = ", ".join(part.strip() for part in extra_tags.split(",") if part.strip())
    if cleaned_extra:
        parts.append(cleaned_extra)
    parts.extend((_CATEGORY_TAGS[analysis.category], framing, lighting, "clean background"))
    return ", ".join(parts)
