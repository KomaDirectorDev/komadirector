"""Unicode-safe image I/O via Pillow, converting between RGB and OpenCV uint8 BGR arrays."""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
from numpy.typing import NDArray
from PIL import Image, ImageOps

BGRImage = NDArray[np.uint8]
GrayImage = NDArray[np.uint8]


def load_bgr(path: Path) -> BGRImage:
    """Decode any Pillow-supported image (including non-ASCII Windows paths) as uint8 BGR.

    Applies EXIF orientation and composites alpha channels onto white paper.
    """
    with Image.open(path) as source:
        transposed = ImageOps.exif_transpose(source)
        if transposed.mode in ("RGBA", "LA", "PA") or "transparency" in transposed.info:
            rgba = transposed.convert("RGBA")
            canvas = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            canvas.alpha_composite(rgba)
            rgb = canvas.convert("RGB")
        else:
            rgb = transposed.convert("RGB")
        arr = np.asarray(rgb, dtype=np.uint8)
    bgr = cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)
    return np.ascontiguousarray(bgr, dtype=np.uint8)


def save_bgr(path: Path, image: BGRImage) -> None:
    """Encode and save a uint8 BGR (or grayscale) array via Pillow (Unicode-path safe)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if image.ndim == 2:
        Image.fromarray(image).save(path)
        return
    if image.ndim != 3 or image.shape[2] != 3:
        raise ValueError(f"expected 2D grayscale or 3-channel BGR image, got shape {image.shape}")
    rgb = np.ascontiguousarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB), dtype=np.uint8)
    Image.fromarray(rgb).save(path)
