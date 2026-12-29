"""Filtered, paginated search over ComfyUI ``/object_info``.

A server with custom nodes returns megabytes of ``/object_info``. The assistant never receives it
whole: it searches it here and gets a page of short node descriptions, with the full choice lists
(installed model files) only for the node classes it asks about.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

from .client import ComfyUIClient, ComfyUIUnreachableError
from .graph import ObjectInfo, node_inputs, node_outputs
from .safety import NodeTier, classify_node

DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100
MAX_CHOICES = 200
MAX_DESCRIPTION_CHARS = 300


@dataclass(frozen=True)
class NodeSearchPage:
    """One page of node search results."""

    total: int
    offset: int
    limit: int
    items: tuple[dict[str, Any], ...]

    @property
    def next_offset(self) -> int | None:
        end = self.offset + len(self.items)
        return end if end < self.total else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "offset": self.offset,
            "limit": self.limit,
            "nextOffset": self.next_offset,
            "items": list(self.items),
        }


def _text(info: dict[str, Any], key: str) -> str:
    value = info.get(key)
    return value if isinstance(value, str) else ""


def describe_node(
    class_type: str,
    object_info: ObjectInfo,
    *,
    include_choices: bool = False,
    max_choices: int = MAX_CHOICES,
) -> dict[str, Any]:
    """A short description of one node class: inputs, outputs, safety tier, choice counts.

    Choice lists (model files, samplers) are counted, and listed only with ``include_choices``,
    capped at ``max_choices`` with ``choicesTruncated`` set.
    """
    raw = object_info.get(class_type)
    info: dict[str, Any] = raw if isinstance(raw, dict) else {}
    safety = classify_node(class_type, object_info)
    inputs: list[dict[str, Any]] = []
    for spec in node_inputs(info):
        if spec.bucket == "hidden":
            continue
        entry: dict[str, Any] = {"name": spec.name, "type": spec.type, "required": spec.required}
        for key in ("default", "min", "max", "step", "multiline"):
            if key in spec.options and isinstance(spec.options[key], (str, int, float, bool)):
                entry[key] = spec.options[key]
        if spec.choices is not None:
            entry["choiceCount"] = len(spec.choices)
            if include_choices:
                entry["choices"] = list(spec.choices[:max_choices])
                entry["choicesTruncated"] = len(spec.choices) > max_choices
        inputs.append(entry)
    description = _text(info, "description")
    if len(description) > MAX_DESCRIPTION_CHARS:
        description = description[: MAX_DESCRIPTION_CHARS - 1] + "…"
    return {
        "classType": class_type,
        "displayName": _text(info, "display_name") or class_type,
        "category": _text(info, "category"),
        "description": description,
        "tier": safety.tier.value,
        "package": safety.package,
        "safety": safety.reason,
        "outputNode": info.get("output_node") is True,
        "inputs": inputs,
        "outputs": [{"name": name, "type": out_type} for name, out_type in node_outputs(info)],
    }


def _rank(class_type: str, words: list[str], query: str) -> int:
    lowered = class_type.lower()
    if query and lowered == query:
        return 0
    if query and lowered.startswith(query):
        return 1
    if words and all(word in lowered for word in words):
        return 2
    return 3


def search_nodes(
    object_info: ObjectInfo,
    *,
    query: str = "",
    category: str = "",
    input_type: str = "",
    output_type: str = "",
    tiers: Collection[NodeTier] | None = None,
    offset: int = 0,
    limit: int = DEFAULT_PAGE_SIZE,
    include_choices_for: Collection[str] = (),
    max_choices: int = MAX_CHOICES,
) -> NodeSearchPage:
    """Search ``/object_info`` and return one page of node descriptions.

    - ``query``: every whitespace-separated word must appear (case-insensitive) in the class name,
      display name, category or description.
    - ``category``: the category starts with this (``image/preprocessors``).
    - ``input_type`` / ``output_type``: the node takes or returns this type (``IMAGE``).
    - ``tiers``: keep only these safety tiers (``missing`` never appears: every listed node is
      installed).
    - ``include_choices_for``: class names whose choice lists (installed models) are listed.

    Results are ordered: exact class name, class name prefix, class name containing every word,
    the rest; then by class name.
    """
    normalized = query.strip().lower()
    words = normalized.split()
    category_prefix = category.strip().lower()
    wanted_in = input_type.strip().upper()
    wanted_out = output_type.strip().upper()
    wanted_tiers = None if tiers is None else {NodeTier(t) for t in tiers}
    limit = max(1, min(int(limit), MAX_PAGE_SIZE))
    offset = max(0, int(offset))
    choice_classes = set(include_choices_for)

    matches: list[tuple[int, str, str]] = []
    for class_type, raw in object_info.items():
        if not isinstance(class_type, str) or not isinstance(raw, dict):
            continue
        haystack = " ".join(
            (class_type, _text(raw, "display_name"), _text(raw, "category"), _text(raw, "description"))
        ).lower()
        if any(word not in haystack for word in words):
            continue
        if category_prefix and not _text(raw, "category").lower().startswith(category_prefix):
            continue
        if wanted_in and not any(
            wanted_in in {p.strip() for p in spec.type.upper().split(",")}
            for spec in node_inputs(raw)
            if spec.bucket != "hidden"
        ):
            continue
        if wanted_out and not any(
            wanted_out in {p.strip() for p in out_type.upper().split(",")}
            for _, out_type in node_outputs(raw)
        ):
            continue
        if wanted_tiers is not None and classify_node(class_type, object_info).tier not in wanted_tiers:
            continue
        matches.append((_rank(class_type, words, normalized), class_type.lower(), class_type))
    matches.sort()
    page = matches[offset : offset + limit]
    items = tuple(
        describe_node(
            class_type,
            object_info,
            include_choices=class_type in choice_classes,
            max_choices=max_choices,
        )
        for _, _, class_type in page
    )
    return NodeSearchPage(total=len(matches), offset=offset, limit=limit, items=items)


def fetch_object_info(client: ComfyUIClient) -> tuple[ObjectInfo | None, str | None]:
    """``(object_info, None)`` from the server, or ``(None, reason)`` when it cannot be reached."""
    try:
        return client.get_object_info(), None
    except ComfyUIUnreachableError as exc:
        return None, str(exc)
