"""Two-stage generation: a quick preview, then the final run with the same seed.

A preview runs the same plugin on the same input and seed with cheaper settings (lower
resolution, fewer steps). Which settings are cheaper is the plugin's knowledge, so a plugin marks
a settings field with `json_schema_extra={"x-komadirector-preview": <value>}`; the caller can add or
override values per request. The core only merges settings and records what differs.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import JsonValue

from .plugins import Plugin
from .plugins.contract import PREVIEW_EXTENSION

PREVIEW_KEY = PREVIEW_EXTENSION
"""Settings-schema field extension: the value to use for this field in a preview."""


def preview_overrides(plugin: Plugin) -> dict[str, JsonValue]:
    """Preview values the plugin declares in its settings schema (`PREVIEW_KEY`), by field name."""
    try:
        schema = plugin.settings_schema.model_json_schema()
    except Exception:  # a plugin whose schema cannot be exported is rejected at registration anyway
        return {}
    found: dict[str, JsonValue] = {}
    for name, prop in (schema.get("properties") or {}).items():
        if isinstance(prop, dict) and PREVIEW_KEY in prop:
            found[name] = prop[PREVIEW_KEY]
    return found


def settings_diff(preview: Mapping[str, Any], final: Mapping[str, Any]) -> dict[str, JsonValue]:
    """`{name: {"preview": v, "final": v}}` for every setting whose value differs."""
    diff: dict[str, JsonValue] = {}
    for name in sorted(preview.keys() | final.keys()):
        a, b = preview.get(name), final.get(name)
        if a != b:
            diff[name] = {"preview": a, "final": b}
    return diff
