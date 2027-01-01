"""Deterministic plain-language diff between two workflow packs.

The approval card for a graph edit shows this diff, computed from the files, never the agent's
own summary: nodes added, removed or retyped;
connections; changed node values; settings (``mapping.json`` parameters); job inputs; bypasses;
models and the licence; outputs; and the pack's identity. The same two packs always give the same
lines in the same order.

What the card showed is trusted afterwards, so the lines leave nothing out: two packs that differ in
any field of the workflow or the mapping have different lines, no value is cut, and a name that could
pass for another part of a line is quoted. Characters that show nothing are escaped, and right-to-left
values are isolated, so that they cannot reorder the line (``tests/test_diff_complete.py``).
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from typing import Any

from .graph import ObjectInfo, is_link, model_default_files, node_sort_key, parse_link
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
    "order",
    "model",
    "requirement",
    "licence",
    "output",
)
"""Order of the diff sections."""

_PLAIN_NAME = re.compile(r"\w(?:[\w +&#-]*[\w+&#-])?")
_PACK_FIELDS = ("id", "version", "role", "name", "description", "capabilities", "resource", "uses_seed")


_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')
_ISOLATES = "\u2068\u2069"
_BLANK = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0f\uffa0\U000e0100-\U000e01ef]"
)
"""Printable for Python, but blank or invisible: fillers, joiners and variation selectors."""


def _visible(text: str, keep: str = "") -> str:
    """``text`` with its control, direction, blank and zero-width characters written as escapes."""
    return "".join(
        c if (c.isprintable() and not _BLANK.match(c)) or c == "\u3000" or c in keep else json.dumps(c)[1:-1]
        for c in text
    )


def _isolated(text: str) -> str:
    """``text``, isolated when it holds right-to-left letters, which would reorder the line around it."""
    if any(unicodedata.bidirectional(c) in ("R", "AL", "AN") for c in text):
        return f"{_ISOLATES[0]}{text}{_ISOLATES[1]}"
    return text


def fmt(value: Any) -> str:
    """The whole value as JSON, as a line shows it: ``1``, ``1.0`` and ``true`` differ."""
    text = _visible(json.dumps(value, ensure_ascii=False, sort_keys=True))
    return _STRING.sub(lambda m: _isolated(m[0]), text)


def fmt_name(text: str) -> str:
    """A name as it is when it is plain words, else quoted: it cannot pass for the text around it."""
    plain = _PLAIN_NAME.fullmatch(text) and text not in ("none", "unknown") and _visible(text) == text
    return _isolated(text) if plain else fmt(text)


def _quoted(name: str) -> str:
    return _isolated(_visible(repr(name)))


def _target(node: str, name: str) -> str:
    return f"{fmt_name(node)}.{fmt_name(name)}"


def _title(node: dict[str, Any]) -> str | None:
    meta = node.get("_meta")
    title = meta.get("title") if isinstance(meta, dict) else None
    return title if isinstance(title, str) else None


def _label(graph: WorkflowGraph, node_id: str) -> str:
    """``"5 (Load Base or Cut A)"``: the node ID with its title, or its class when untitled."""
    node = graph.get(node_id)
    if node is None:
        return fmt_name(node_id)
    return f"{fmt_name(node_id)} ({fmt_name(_title(node) or str(node['class_type']))})"


def _other_fields(node: dict[str, Any]) -> dict[str, Any]:
    """What a node holds beside its class, its inputs and its title, which have lines of their own."""
    rest = {k: v for k, v in node.items() if k not in ("class_type", "inputs")}
    if _title(node) is not None:
        rest["_meta"] = {k: v for k, v in rest["_meta"].items() if k != "title"}
        if not rest["_meta"]:
            del rest["_meta"]
    return rest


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
        self.by_section[section].append(
            DiffChange(section, action, subject, _visible(text, _ISOLATES), before, after)
        )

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
        return fmt(value)
    return f"{_label(graph, link[0])} output {link[1]}"


def _diff_nodes(
    before: WorkflowGraph, after: WorkflowGraph, object_info: ObjectInfo | None, out: _Collector
) -> None:
    for nid in sorted(set(before) | set(after), key=node_sort_key):
        old, new = before.get(nid), after.get(nid)
        if old is None and new is not None:
            class_type = str(new["class_type"])
            title, other = _title(new), _other_fields(new)
            titled = "" if title is None else f" ({fmt_name(title)})"
            out.add(
                "node",
                "added",
                nid,
                f"Added node {fmt_name(nid)}{titled}: {fmt_name(class_type)}"
                f"{_origin(class_type, object_info)}" + (f"; other fields {fmt(other)}" if other else ""),
                after=class_type,
            )
            for name, value in sorted(new["inputs"].items()):
                if is_link(value):
                    out.add(
                        "connection",
                        "added",
                        f"{nid}.{name}",
                        f"Connected {_source(after, value)} → {_label(after, nid)}.{fmt_name(name)}",
                        after=value,
                    )
                else:
                    out.add(
                        "value",
                        "added",
                        f"{nid}.{name}",
                        f"{_label(after, nid)}.{fmt_name(name)} = {fmt(value)}",
                        after=value,
                    )
            continue
        if new is None and old is not None:
            out.add(
                "node",
                "removed",
                nid,
                f"Removed node {_label(before, nid)}",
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
                f"Node {fmt_name(nid)} changed from {fmt_name(old_type)} to {fmt_name(new_type)}"
                f"{_origin(new_type, object_info)}",
                before=old_type,
                after=new_type,
            )
        old_title, new_title = _title(old), _title(new)
        if old_title != new_title:
            was, now = ("no title" if t is None else _quoted(t) for t in (old_title, new_title))
            out.add(
                "node",
                "changed",
                nid,
                f"Node {fmt_name(nid)} renamed from {was} to {now}",
                before=old_title,
                after=new_title,
            )
        old_other, new_other = _other_fields(old), _other_fields(new)
        if fmt(old_other) != fmt(new_other):
            out.add(
                "node",
                "changed",
                nid,
                f"Node {fmt_name(nid)} other fields: {fmt(old_other)} → {fmt(new_other)}",
                before=old_other,
                after=new_other,
            )
        _diff_inputs(nid, before, after, out)


def _diff_inputs(nid: str, before: WorkflowGraph, after: WorkflowGraph, out: _Collector) -> None:
    old_inputs, new_inputs = before[nid]["inputs"], after[nid]["inputs"]
    label = _label(after, nid)
    for name in sorted(set(old_inputs) | set(new_inputs)):
        missing = object()
        old_val = old_inputs.get(name, missing)
        new_val = new_inputs.get(name, missing)
        if old_val is not missing and new_val is not missing and fmt(old_val) == fmt(new_val):
            continue
        subject = f"{nid}.{name}"
        old_link = old_val is not missing and is_link(old_val)
        new_link = new_val is not missing and is_link(new_val)
        if old_link or new_link:
            if old_val is missing:
                text = f"Connected {_source(after, new_val)} → {label}.{fmt_name(name)}"
                action = "added"
            elif new_val is missing:
                text = f"Disconnected {label}.{fmt_name(name)} (was {_source(before, old_val)})"
                action = "removed"
            else:
                text = f"{label}.{fmt_name(name)}: {_source(before, old_val)} → {_source(after, new_val)}"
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
            out.add(
                "value",
                "added",
                subject,
                f"{label}.{fmt_name(name)} = {fmt(new_val)}",
                after=new_val,
            )
        elif new_val is missing:
            out.add(
                "value",
                "removed",
                subject,
                f"{label}.{fmt_name(name)} removed (was {fmt(old_val)})",
                before=old_val,
            )
        else:
            out.add(
                "value",
                "changed",
                subject,
                f"{label}.{fmt_name(name)}: {fmt(old_val)} → {fmt(new_val)}",
                before=old_val,
                after=new_val,
            )


def _describe_parameter(param: ParameterSpec) -> str:
    kind: str = param.type
    if param.minimum is not None and param.maximum is not None:
        kind += f" {fmt(param.minimum)} to {fmt(param.maximum)}"
    elif param.minimum is not None:
        kind += f" from {fmt(param.minimum)}"
    elif param.maximum is not None:
        kind += f" up to {fmt(param.maximum)}"
    if param.choices is not None:
        kind += f" of {fmt(param.choices)}"
    if param.pattern is not None:
        kind += f" matching {fmt(param.pattern)}"
    if param.requires_capability is not None:
        kind += f", needs the capability {fmt(param.requires_capability)}"
    targets = ", ".join(_target(t.node, t.input) for t in param.targets)
    return f"{kind}, default {fmt(param.default)}, sets {targets}; {fmt(param.description)}"


def _describe_skip(bypass: dict[str, Any], graph: WorkflowGraph) -> str:
    """What a bypass does: the nodes it leaves out and every input it sets instead."""
    parts = ["skip node(s) " + (", ".join(fmt_name(n) for n in bypass["remove_nodes"]) or "none")]
    parts += [
        f"set {_label(graph, r['node'])}.{fmt_name(r['input'])} = {_source(graph, r['value'])}"
        for r in bypass["rewire"]
    ]
    return "; ".join(parts)


def _describe_bypass(bypass: dict[str, Any], graph: WorkflowGraph) -> str:
    conditions = " or ".join(
        f"{fmt_name(name)} is {' / '.join(fmt(v) for v in values) or 'none of its values'}"
        for name, values in sorted(bypass["when_param_in"].items())
    )
    return f"when {conditions}, {_describe_skip(bypass, graph)}"


def _describe_input(binding: dict[str, Any], graph: WorkflowGraph) -> str:
    text = ", ".join(_target(t["node"], t["input"]) for t in binding["targets"])
    if not binding["required"]:
        text += "; optional"
    if binding["fallback_source"] is not None:
        text += f"; else {binding['fallback_source']}"
    if binding["fallback_value"] is not None:
        text += f"; else the value {fmt(binding['fallback_value'])}"
    if binding["is_mask"]:
        text += "; is a mask"
    if binding["when_missing"] is not None:
        text += f"; when it is missing: {_describe_skip(binding['when_missing'], graph)}"
    return text


def _describe_requirement(model: dict[str, Any]) -> str:
    text = f"{_quoted(model['name'])} in {_target(model['node'], model['input'])}"
    if model["parameter"] is not None:
        text += f", setting {_quoted(model['parameter'])}"
    if model["optional"]:
        text += ", optional"
    if model["license"] is not None:
        text += f", licence {fmt(model['license'])}"
    return text


def _diff_list(
    section: str,
    noun: str,
    old: list[dict[str, Any]],
    new: list[dict[str, Any]],
    old_texts: list[str],
    new_texts: list[str],
    out: _Collector,
) -> None:
    """Entries added to and removed from a list, and its order unless the new ones just follow the rest."""
    old_keys, new_keys = [fmt(e) for e in old], [fmt(e) for e in new]
    gone, come = Counter(old_keys) - Counter(new_keys), Counter(new_keys) - Counter(old_keys)
    removed, added = Counter(gone), Counter(come)
    kept: list[str] = []
    # From the end: of equal entries the last ones are those that went or came.
    for key in reversed(old_keys):
        if removed[key]:
            removed[key] -= 1
        else:
            kept.insert(0, key)
    for entry, key, text in zip(old, old_keys, old_texts, strict=True):
        if gone[key]:
            gone[key] -= 1
            out.add(section, "removed", key, f"Removed {noun}: {text}", before=entry)
    appended: list[str] = []
    for entry, key, text in zip(new, new_keys, new_texts, strict=True):
        if added[key]:
            added[key] -= 1
            appended.append(key)
            out.add(section, "added", key, f"Added {noun}: {text}", after=entry)
    if new_keys != kept + appended:
        order = " | ".join(f"{i}) {text}" for i, text in enumerate(new_texts, 1))
        out.add("order", "changed", section, f"Order of each {noun}: {order}", before=old, after=new)


def _setters(mapping: MappingSpec | None) -> dict[tuple[str, str], list[str]]:
    """What sets each node input, in the order of ``apply_mapping``: of several, the last one counts."""
    found: dict[tuple[str, str], list[str]] = {}
    if mapping is None:
        return found
    for name, param in mapping.parameters.items():
        for target in param.targets:
            found.setdefault((target.node, target.input), []).append(f"setting {_quoted(name)}")
    for name, binding in mapping.inputs.items():
        for target in binding.targets:
            found.setdefault((target.node, target.input), []).append(f"job input {_quoted(name)}")
    for name, binding in mapping.inputs.items():
        for action in binding.when_missing.rewire if binding.when_missing is not None else ():
            found.setdefault((action.node, action.input), []).append(f"missing job input {_quoted(name)}")
    return found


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
            if fmt(old_fields[key]) != fmt(new_fields[key]):
                out.add(
                    "pack",
                    "changed",
                    key,
                    f"Pack {key}: {fmt(old_fields[key])} → {fmt(new_fields[key])}",
                    before=old_fields[key],
                    after=new_fields[key],
                )
    else:
        new_fields = after.model_dump(mode="json")
        rest = ", ".join(f"{key} {fmt(new_fields[key])}" for key in _PACK_FIELDS if key not in ("id", "name"))
        out.add("pack", "added", after.id, f"New pack {after.id} ({fmt_name(after.name)}), {rest}")

    old_params = before.parameters if before is not None else {}
    for name in sorted(set(old_params) | set(after.parameters)):
        old_p, new_p = old_params.get(name), after.parameters.get(name)
        if old_p is None and new_p is not None:
            out.add(
                "setting",
                "added",
                name,
                f"Added setting {_quoted(name)} ({fmt_name(new_p.title)}): {_describe_parameter(new_p)}",
                after=new_p.model_dump(mode="json"),
            )
        elif new_p is None and old_p is not None:
            out.add(
                "setting",
                "removed",
                name,
                f"Removed setting {_quoted(name)} ({fmt_name(old_p.title)})",
                before=old_p.model_dump(mode="json"),
            )
        elif old_p is not None and new_p is not None:
            old_d, new_d = old_p.model_dump(mode="json"), new_p.model_dump(mode="json")
            for key in sorted(set(old_d) | set(new_d)):
                if fmt(old_d.get(key)) != fmt(new_d.get(key)):
                    out.add(
                        "setting",
                        "changed",
                        f"{name}.{key}",
                        f"Setting {_quoted(name)} {key}: {fmt(old_d.get(key))} → {fmt(new_d.get(key))}",
                        before=old_d.get(key),
                        after=new_d.get(key),
                    )

    old_inputs = before.inputs if before is not None else {}
    for name in sorted(set(old_inputs) | set(after.inputs)):
        old_b, new_b = old_inputs.get(name), after.inputs.get(name)
        if old_b is None and new_b is not None:
            described = _describe_input(new_b.model_dump(mode="json"), after_graph)
            out.add(
                "input",
                "added",
                name,
                f"Job input {_quoted(name)} ({new_b.source}) now feeds {described}",
                after=new_b.model_dump(mode="json"),
            )
        elif new_b is None and old_b is not None:
            out.add(
                "input",
                "removed",
                name,
                f"Job input {_quoted(name)} ({old_b.source}) is no longer used",
                before=old_b.model_dump(mode="json"),
            )
        elif old_b is not None and new_b is not None:
            old_d, new_d = old_b.model_dump(mode="json"), new_b.model_dump(mode="json")
            for key in sorted(set(old_d) | set(new_d)):
                if fmt(old_d.get(key)) != fmt(new_d.get(key)):
                    out.add(
                        "input",
                        "changed",
                        f"{name}.{key}",
                        f"Job input {_quoted(name)} {key}: {fmt(old_d.get(key))} → {fmt(new_d.get(key))}",
                        before=old_d.get(key),
                        after=new_d.get(key),
                    )

    old_bypasses = [b.model_dump(mode="json") for b in before.bypasses] if before is not None else []
    new_bypasses = [b.model_dump(mode="json") for b in after.bypasses]
    _diff_list(
        "bypass",
        "bypass",
        old_bypasses,
        new_bypasses,
        [_describe_bypass(b, before_graph) for b in old_bypasses],
        [_describe_bypass(b, after_graph) for b in new_bypasses],
        out,
    )

    old_setters, new_setters = _setters(before), _setters(after)
    for (node, name), setters in sorted(new_setters.items()):
        was_set = old_setters.get((node, name), [])
        if len(setters) > 1 and setters != was_set:
            by = ", then ".join(setters)
            text = f"{_target(node, name)} is set by {by}; the last one counts"
            out.add("order", "changed", f"{node}.{name}", text, before=was_set, after=setters)

    old_files = model_default_files(before, before_graph) if before is not None else {}
    new_files = model_default_files(after, after_graph)
    for name in sorted(set(old_files) | set(new_files)):
        old_f, new_f = old_files.get(name), new_files.get(name)
        if old_f == new_f:
            continue
        if old_f is None:
            out.add(
                "model",
                "added",
                name,
                f"Model {_quoted(name)} added: {fmt(new_f)} (licence unknown)",
                after=new_f,
            )
        elif new_f is None:
            out.add(
                "model",
                "removed",
                name,
                f"Model {_quoted(name)} no longer used (was {fmt(old_f)})",
                before=old_f,
            )
        else:
            out.add(
                "model",
                "changed",
                name,
                f"Model {_quoted(name)}: {fmt(old_f)} → {fmt(new_f)} (licence unknown)",
                before=old_f,
                after=new_f,
            )

    old_models = [m.model_dump(mode="json") for m in before.models] if before is not None else []
    new_models = [m.model_dump(mode="json") for m in after.models]
    _diff_list(
        "requirement",
        "model requirement",
        old_models,
        new_models,
        [_describe_requirement(m) for m in old_models],
        [_describe_requirement(m) for m in new_models],
        out,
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
        nodes = ", ".join(_label(after_graph, n) for n in after.outputs.nodes) or "none"
        out.add(
            "output",
            "changed",
            "outputs",
            f"Outputs: {nodes} ({', '.join(fmt_name(k) for k in after.outputs.media_keys)})",
            before=old_out,
            after=new_out,
        )


def _licence_text(licence: dict[str, Any] | None) -> str:
    if licence is None:
        return "unknown"
    text = fmt(licence["name"])
    for key, value in licence.items():
        if key not in ("name", "non_commercial") and value not in (None, ""):
            text += f", {key} {fmt(value)}"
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
