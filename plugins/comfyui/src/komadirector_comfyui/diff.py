"""Deterministic plain-language diff between two workflow packs.

The approval card for a graph edit shows this diff, computed from the files, never the agent's
own summary: nodes added, removed or retyped;
connections; changed node values; settings (``mapping.json`` parameters); job inputs; bypasses;
models and the licence; outputs; and the pack's identity. The same two packs always give the same
lines in the same order.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from .graph import (
    ObjectInfo,
    is_link,
    model_default_files,
    node_label,
    node_sort_key,
    node_title,
    parse_link,
)
from .pack import MappingSpec, ParameterSpec, WorkflowGraph, WorkflowPack
from .safety import NodeTier, classify_node

SECTIONS = (
    "pack",
    "node",
    "connection",
    "value",
    "setting",
    "input",
    "bypass",
    "model",
    "licence",
    "output",
)
"""Order of the diff sections."""

_MAX_VALUE_CHARS = 80
_PACK_FIELDS = ("id", "version", "role", "name", "description", "capabilities", "resource", "uses_seed")


def _fmt(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return text if len(text) <= _MAX_VALUE_CHARS else text[: _MAX_VALUE_CHARS - 1] + "…"


@dataclass(frozen=True)
class DiffChange:
    section: str
    action: str
    """``added``, ``removed`` or ``changed``."""
    subject: str
    text: str
    before: Any = None
    after: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "section": self.section,
            "action": self.action,
            "subject": self.subject,
            "text": self.text,
            "before": self.before,
            "after": self.after,
        }


@dataclass(frozen=True)
class GraphDiff:
    changes: tuple[DiffChange, ...]

    @property
    def is_empty(self) -> bool:
        return not self.changes

    @property
    def changes_models(self) -> bool:
        """True when a default model file is added or replaced (the licence becomes unknown)."""
        return any(c.section == "model" and c.action in ("added", "changed") for c in self.changes)

    def lines(self) -> list[str]:
        return [c.text for c in self.changes]

    def summary(self) -> str:
        """One line: ``"2 nodes added, 1 connection changed, ..."`` or ``"No changes"``."""
        if not self.changes:
            return "No changes"
        counts: dict[tuple[str, str], int] = {}
        for c in self.changes:
            counts[c.section, c.action] = counts.get((c.section, c.action), 0) + 1
        parts = []
        for section in SECTIONS:
            for action in ("added", "removed", "changed"):
                n = counts.get((section, action))
                if n:
                    noun = section if n == 1 else f"{section}s"
                    parts.append(f"{n} {noun} {action}")
        return ", ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "summary": self.summary(),
            "lines": self.lines(),
            "changes": [c.to_dict() for c in self.changes],
        }


class _Collector:
    def __init__(self) -> None:
        self.by_section: dict[str, list[DiffChange]] = {s: [] for s in SECTIONS}

    def add(
        self, section: str, action: str, subject: str, text: str, before: Any = None, after: Any = None
    ) -> None:
        self.by_section[section].append(DiffChange(section, action, subject, text, before, after))

    def result(self) -> GraphDiff:
        return GraphDiff(tuple(c for s in SECTIONS for c in self.by_section[s]))


def _origin(class_type: str, object_info: ObjectInfo | None) -> str:
    if object_info is None:
        return ""
    safety = classify_node(class_type, object_info)
    if safety.tier is NodeTier.BUILTIN:
        return " — built-in ComfyUI node"
    if safety.tier is NodeTier.CUSTOM:
        return f" — {safety.reason}"
    if safety.tier is NodeTier.BLOCKED:
        return f" — BLOCKED: {safety.reason}"
    return " — NOT INSTALLED on the server"


def _source(graph: WorkflowGraph, value: Any) -> str:
    link = parse_link(value)
    if link is None:
        return _fmt(value)
    return f"{node_label(graph, link[0])} output {link[1]}"


def _diff_nodes(
    before: WorkflowGraph, after: WorkflowGraph, object_info: ObjectInfo | None, out: _Collector
) -> None:
    for nid in sorted(set(before) | set(after), key=node_sort_key):
        old, new = before.get(nid), after.get(nid)
        if old is None and new is not None:
            class_type = str(new["class_type"])
            out.add(
                "node",
                "added",
                nid,
                f"Added node {node_label(after, nid)}: {class_type}{_origin(class_type, object_info)}",
                after=class_type,
            )
            for name, value in sorted(new["inputs"].items()):
                if is_link(value):
                    out.add(
                        "connection",
                        "added",
                        f"{nid}.{name}",
                        f"Connected {_source(after, value)} → {node_label(after, nid)}.{name}",
                        after=value,
                    )
                else:
                    out.add(
                        "value",
                        "added",
                        f"{nid}.{name}",
                        f"{node_label(after, nid)}.{name} = {_fmt(value)}",
                        after=value,
                    )
            continue
        if new is None and old is not None:
            out.add(
                "node",
                "removed",
                nid,
                f"Removed node {node_label(before, nid)}",
                before=str(old["class_type"]),
            )
            continue
        assert old is not None and new is not None
        old_type, new_type = str(old["class_type"]), str(new["class_type"])
        if old_type != new_type:
            out.add(
                "node",
                "changed",
                nid,
                f"Node {nid} changed from {old_type} to {new_type}{_origin(new_type, object_info)}",
                before=old_type,
                after=new_type,
            )
        elif node_title(old) != node_title(new):
            out.add(
                "node",
                "changed",
                nid,
                f"Node {nid} renamed from {node_title(old)!r} to {node_title(new)!r}",
                before=node_title(old),
                after=node_title(new),
            )
        _diff_inputs(nid, before, after, out)


def _diff_inputs(nid: str, before: WorkflowGraph, after: WorkflowGraph, out: _Collector) -> None:
    old_inputs, new_inputs = before[nid]["inputs"], after[nid]["inputs"]
    label = node_label(after, nid)
    for name in sorted(set(old_inputs) | set(new_inputs)):
        missing = object()
        old_val = old_inputs.get(name, missing)
        new_val = new_inputs.get(name, missing)
        if old_val == new_val:
            continue
        subject = f"{nid}.{name}"
        old_link = old_val is not missing and is_link(old_val)
        new_link = new_val is not missing and is_link(new_val)
        if old_link or new_link:
            if old_val is missing:
                text = f"Connected {_source(after, new_val)} → {label}.{name}"
                action = "added"
            elif new_val is missing:
                text = f"Disconnected {label}.{name} (was {_source(before, old_val)})"
                action = "removed"
            else:
                text = f"{label}.{name}: {_source(before, old_val)} → {_source(after, new_val)}"
                action = "changed"
            out.add(
                "connection",
                action,
                subject,
                text,
                before=None if old_val is missing else old_val,
                after=None if new_val is missing else new_val,
            )
            continue
        if old_val is missing:
            out.add("value", "added", subject, f"{label}.{name} = {_fmt(new_val)}", after=new_val)
        elif new_val is missing:
            out.add(
                "value", "removed", subject, f"{label}.{name} removed (was {_fmt(old_val)})", before=old_val
            )
        else:
            out.add(
                "value",
                "changed",
                subject,
                f"{label}.{name}: {_fmt(old_val)} → {_fmt(new_val)}",
                before=old_val,
                after=new_val,
            )


def _describe_parameter(param: ParameterSpec) -> str:
    kind: str = param.type
    if param.type in ("integer", "number") and (param.minimum is not None or param.maximum is not None):
        low = "" if param.minimum is None else param.minimum
        high = "" if param.maximum is None else param.maximum
        kind += f" {low} to {high}"
    if param.type == "enum" and param.choices:
        kind += f" of {len(param.choices)} choices"
    targets = ", ".join(f"{t.node}.{t.input}" for t in param.targets)
    return f"{kind}, default {_fmt(param.default)}, sets {targets}"


def _diff_mapping(
    before: MappingSpec | None,
    after: MappingSpec,
    before_graph: WorkflowGraph,
    after_graph: WorkflowGraph,
    out: _Collector,
) -> None:
    if before is not None:
        old_fields = before.model_dump(mode="json")
        new_fields = after.model_dump(mode="json")
        for key in _PACK_FIELDS:
            if old_fields[key] != new_fields[key]:
                out.add(
                    "pack",
                    "changed",
                    key,
                    f"Pack {key}: {_fmt(old_fields[key])} → {_fmt(new_fields[key])}",
                    before=old_fields[key],
                    after=new_fields[key],
                )
    else:
        out.add("pack", "added", after.id, f"New pack {after.id} ({after.name}), version {after.version}")

    old_params = before.parameters if before is not None else {}
    for name in sorted(set(old_params) | set(after.parameters)):
        old_p, new_p = old_params.get(name), after.parameters.get(name)
        if old_p is None and new_p is not None:
            out.add(
                "setting",
                "added",
                name,
                f"Added setting {name!r} ({new_p.title}): {_describe_parameter(new_p)}",
                after=new_p.model_dump(mode="json"),
            )
        elif new_p is None and old_p is not None:
            out.add(
                "setting",
                "removed",
                name,
                f"Removed setting {name!r} ({old_p.title})",
                before=old_p.model_dump(mode="json"),
            )
        elif old_p is not None and new_p is not None and old_p != new_p:
            old_d, new_d = old_p.model_dump(mode="json"), new_p.model_dump(mode="json")
            for key in sorted(set(old_d) | set(new_d)):
                if old_d.get(key) != new_d.get(key):
                    out.add(
                        "setting",
                        "changed",
                        f"{name}.{key}",
                        f"Setting {name!r} {key}: {_fmt(old_d.get(key))} → {_fmt(new_d.get(key))}",
                        before=old_d.get(key),
                        after=new_d.get(key),
                    )

    old_inputs = before.inputs if before is not None else {}
    for name in sorted(set(old_inputs) | set(after.inputs)):
        old_b, new_b = old_inputs.get(name), after.inputs.get(name)
        if old_b == new_b:
            continue
        if old_b is None and new_b is not None:
            targets = ", ".join(f"{t.node}.{t.input}" for t in new_b.targets)
            out.add(
                "input",
                "added",
                name,
                f"Job input {name!r} ({new_b.source}) now feeds {targets}",
                after=new_b.model_dump(mode="json"),
            )
        elif new_b is None and old_b is not None:
            out.add(
                "input",
                "removed",
                name,
                f"Job input {name!r} ({old_b.source}) is no longer used",
                before=old_b.model_dump(mode="json"),
            )
        elif old_b is not None and new_b is not None:
            old_d, new_d = old_b.model_dump(mode="json"), new_b.model_dump(mode="json")
            for key in sorted(set(old_d) | set(new_d)):
                if old_d.get(key) != new_d.get(key):
                    out.add(
                        "input",
                        "changed",
                        f"{name}.{key}",
                        f"Job input {name!r} {key}: {_fmt(old_d.get(key))} → {_fmt(new_d.get(key))}",
                        before=old_d.get(key),
                        after=new_d.get(key),
                    )

    old_bypasses = [b.model_dump(mode="json") for b in before.bypasses] if before is not None else []
    new_bypasses = [b.model_dump(mode="json") for b in after.bypasses]
    old_keys = [_fmt_key(b) for b in old_bypasses]
    new_keys = [_fmt_key(b) for b in new_bypasses]
    for bypass, key in zip(old_bypasses, old_keys, strict=True):
        if key not in new_keys:
            out.add("bypass", "removed", key, f"Removed bypass: {_describe_bypass(bypass)}", before=bypass)
    for bypass, key in zip(new_bypasses, new_keys, strict=True):
        if key not in old_keys:
            out.add("bypass", "added", key, f"Added bypass: {_describe_bypass(bypass)}", after=bypass)

    old_files = model_default_files(before, before_graph) if before is not None else {}
    new_files = model_default_files(after, after_graph)
    for name in sorted(set(old_files) | set(new_files)):
        old_f, new_f = old_files.get(name), new_files.get(name)
        if old_f == new_f:
            continue
        if old_f is None:
            out.add("model", "added", name, f"Model {name!r} added: {new_f} (licence unknown)", after=new_f)
        elif new_f is None:
            out.add("model", "removed", name, f"Model {name!r} no longer used (was {old_f})", before=old_f)
        else:
            out.add(
                "model",
                "changed",
                name,
                f"Model {name!r}: {old_f} → {new_f} (licence unknown)",
                before=old_f,
                after=new_f,
            )

    old_lic = (
        before.model_license.model_dump(mode="json") if before is not None and before.model_license else None
    )
    new_lic = after.model_license.model_dump(mode="json") if after.model_license else None
    old_text = _licence_text(old_lic) if before is not None else "none"
    if old_lic != new_lic or before is None:
        out.add(
            "licence",
            "changed",
            "model_license",
            f"Model licence: {old_text} → {_licence_text(new_lic)}",
            before=old_lic,
            after=new_lic,
        )

    old_out = before.outputs.model_dump(mode="json") if before is not None else None
    new_out = after.outputs.model_dump(mode="json")
    if old_out != new_out:
        nodes = ", ".join(node_label(after_graph, n) for n in after.outputs.nodes) or "none"
        out.add(
            "output",
            "changed",
            "outputs",
            f"Outputs: {nodes} ({', '.join(after.outputs.media_keys)})",
            before=old_out,
            after=new_out,
        )


def _fmt_key(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _describe_bypass(bypass: dict[str, Any]) -> str:
    conditions = " or ".join(
        f"{name} is {' / '.join(_fmt(v) for v in values)}"
        for name, values in sorted(bypass["when_param_in"].items())
    )
    removed = ", ".join(bypass.get("remove_nodes", [])) or "none"
    return f"when {conditions}, skip node(s) {removed}"


def _licence_text(licence: dict[str, Any] | None) -> str:
    if licence is None:
        return "unknown"
    text = str(licence.get("name", "unknown"))
    if licence.get("non_commercial"):
        text += " (non-commercial)"
    return text


def diff_packs(
    before: WorkflowPack | None,
    after: WorkflowPack,
    *,
    object_info: ObjectInfo | None = None,
) -> GraphDiff:
    """Compare two packs (``before=None`` for a new pack). ``object_info`` adds node origins."""
    out = _Collector()
    before_graph: WorkflowGraph = before.workflow if before is not None else {}
    _diff_mapping(
        before.mapping if before is not None else None, after.mapping, before_graph, after.workflow, out
    )
    _diff_nodes(before_graph, after.workflow, object_info, out)
    return out.result()
