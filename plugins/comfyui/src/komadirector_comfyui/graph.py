"""Shared helpers for reading ComfyUI API graphs and ``/object_info`` entries.

Used by the validator (``validate``), the node search (``catalog``), the node safety classifier
(``safety``) and the plain-language diff (``diff``). Pure functions over plain JSON; nothing here
talks to ComfyUI.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from .pack import MappingSpec, WorkflowGraph

ObjectInfo = dict[str, Any]
"""A ComfyUI ``GET /object_info`` payload: ``{class_type: node_info}``."""

Link = tuple[str, int]


def is_link(value: Any) -> bool:
    """ComfyUI treats every list input value as a link ``[source_node_id, output_slot]``."""
    return isinstance(value, list)


def parse_link(value: Any) -> Link | None:
    """Return ``(node_id, slot)`` for a well-formed link, ``None`` for a malformed list."""
    if (
        isinstance(value, list)
        and len(value) == 2
        and isinstance(value[0], str)
        and isinstance(value[1], int)
        and not isinstance(value[1], bool)
        and value[1] >= 0
    ):
        return value[0], value[1]
    return None


def node_sort_key(node_id: str) -> tuple[int, int, str]:
    """Numeric node IDs in number order, then the rest by name (deterministic output)."""
    return (0, int(node_id), "") if node_id.isdigit() else (1, 0, node_id)


def node_title(node: dict[str, Any]) -> str:
    meta = node.get("_meta")
    if isinstance(meta, dict):
        title = meta.get("title")
        if isinstance(title, str) and title.strip():
            return title.strip()
    return str(node.get("class_type", "?"))


def node_label(graph: WorkflowGraph, node_id: str) -> str:
    """``"5 (Load Base or Cut A)"``: the node ID with its title, or its class when untitled."""
    node = graph.get(node_id)
    return f"{node_id} ({node_title(node)})" if isinstance(node, dict) else node_id


def canonical_hash(value: Any) -> str:
    """SHA-256 of compact, key-sorted JSON: a stable hash for an in-memory candidate."""
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return f"sha256:{hashlib.sha256(raw).hexdigest()}"


# ------------------------------------------------------------------ /object_info entries


@dataclass(frozen=True)
class InputSpec:
    """One input of a node class, read from its ``/object_info`` entry."""

    name: str
    type: str
    """``INT``, ``FLOAT``, ``STRING``, ``BOOLEAN``, ``COMBO``, a link type (``MODEL``), ``*`` or a union."""
    bucket: str
    """``required``, ``optional`` or ``hidden``."""
    options: dict[str, Any]
    choices: tuple[str, ...] | None = None

    @property
    def required(self) -> bool:
        return self.bucket == "required"

    @property
    def is_widget(self) -> bool:
        return self.type in ("INT", "FLOAT", "STRING", "BOOLEAN", "COMBO")


def _parse_input_spec(name: str, raw: Any, bucket: str) -> InputSpec:
    if isinstance(raw, str):
        return InputSpec(name=name, type=raw, bucket=bucket, options={})
    if not isinstance(raw, list) or not raw:
        return InputSpec(name=name, type="*", bucket=bucket, options={})
    first = raw[0]
    options = raw[1] if len(raw) >= 2 and isinstance(raw[1], dict) else {}
    if isinstance(first, list):
        return InputSpec(
            name=name, type="COMBO", bucket=bucket, options=options, choices=tuple(str(c) for c in first)
        )
    if first == "COMBO":
        raw_choices = options.get("options")
        choices = tuple(str(c) for c in raw_choices) if isinstance(raw_choices, list) else None
        return InputSpec(name=name, type="COMBO", bucket=bucket, options=options, choices=choices)
    return InputSpec(name=name, type=str(first), bucket=bucket, options=options)


def node_inputs(info: Any) -> list[InputSpec]:
    """Every declared input of a node class: required, then optional, then hidden."""
    if not isinstance(info, dict):
        return []
    groups = info.get("input")
    if not isinstance(groups, dict):
        return []
    specs: list[InputSpec] = []
    for bucket in ("required", "optional", "hidden"):
        group = groups.get(bucket)
        if isinstance(group, dict):
            specs.extend(_parse_input_spec(str(name), raw, bucket) for name, raw in group.items())
    return specs


def find_input(info: Any, name: str) -> InputSpec | None:
    for spec in node_inputs(info):
        if spec.name == name:
            return spec
    return None


def node_outputs(info: Any) -> list[tuple[str, str]]:
    """``[(name, type), ...]`` for a node class's output slots, in slot order."""
    if not isinstance(info, dict):
        return []
    raw_types = info.get("output")
    if not isinstance(raw_types, list):
        return []
    raw_names = info.get("output_name")
    names = raw_names if isinstance(raw_names, list) else []
    outputs: list[tuple[str, str]] = []
    for idx, raw_type in enumerate(raw_types):
        out_type = "COMBO" if isinstance(raw_type, list) else str(raw_type)
        name = str(names[idx]) if idx < len(names) and names[idx] is not None else out_type
        outputs.append((name, out_type))
    return outputs


def types_compatible(source: str, target: str) -> bool:
    """ComfyUI link type check: ``*`` matches anything and ``A,B`` unions match any member."""
    if source == "*" or target == "*":
        return True
    source_set = {part.strip() for part in source.split(",") if part.strip()}
    target_set = {part.strip() for part in target.split(",") if part.strip()}
    return bool(source_set & target_set)


# ------------------------------------------------------------------ mapping helpers


def model_default_files(mapping: MappingSpec, workflow: WorkflowGraph) -> dict[str, str]:
    """``{model name: default file}`` for each model the pack uses by default.

    Optional models left at an empty or ``none`` default are not in use and are left out.
    """
    files: dict[str, str] = {}
    for model in mapping.models:
        if model.parameter is not None and model.parameter in mapping.parameters:
            value: Any = mapping.parameters[model.parameter].default
        else:
            node = workflow.get(model.node)
            value = node.get("inputs", {}).get(model.input) if isinstance(node, dict) else None
        text = "" if value is None or is_link(value) else str(value).strip()
        if model.optional and text.lower() in ("", "none"):
            continue
        files[model.name] = text
    return files


def mapping_targets(mapping: MappingSpec) -> dict[tuple[str, str], str]:
    """``{(node, input): what sets it}`` for every parameter and job-input target in a mapping."""
    targets: dict[tuple[str, str], str] = {}
    for name, param in mapping.parameters.items():
        for target in param.targets:
            targets.setdefault((target.node, target.input), f"setting {name!r}")
    for name, binding in mapping.inputs.items():
        for target in binding.targets:
            targets.setdefault((target.node, target.input), f"job input {name!r}")
    return targets


def binding_targets(mapping: MappingSpec) -> set[tuple[str, str]]:
    """Node inputs filled at run time from the job (uploaded images, prompt, seed, ...)."""
    return {(t.node, t.input) for binding in mapping.inputs.values() for t in binding.targets}
