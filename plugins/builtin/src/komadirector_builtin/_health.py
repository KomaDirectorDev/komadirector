"""Lightweight dependency checks for built-in plugins."""

from __future__ import annotations

import importlib.util

from komadirector.plugins import Health, HealthStatus


def opencv_health() -> Health:
    """Verify OpenCV and NumPy can be resolved without importing them during discovery."""
    if importlib.util.find_spec("cv2") is not None and importlib.util.find_spec("numpy") is not None:
        return Health.ok()
    return Health(status=HealthStatus.UNAVAILABLE, message="cv2 and numpy are required")
