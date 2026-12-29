"""Validation of a candidate workflow pack before it is saved or run.

A candidate ``workflow.json`` + ``mapping.json`` goes
through

1. **static checks** (no server): graph structure, links, cycles, output nodes, mapping
   references, the settings schema, role bindings, and a dry run of ``apply_mapping`` on the
   default settings, with each optional input missing and with each bypass triggered, so a bypass
   never leaves a dangling link;
2. **live checks** against the server's ``/object_info``: node existence and safety tier
   (``safety``), required and unknown inputs, link types, choice values (installed models) and
   numeric ranges. When the server cannot be reached, only the static checks run and the report
   says the live check was skipped.

The result is a list of structured issues (``code``, ``nodeId``, ``input``, ``suggestions``) the
assistant can act on and the core can show in plain words. Nothing here writes files, installs
nodes or downloads models.
"""

from __future__ import annotations

import copy
import difflib
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from .catalog import fetch_object_info
from .client import ComfyUIClient
from .graph import (
    ObjectInfo,
    binding_targets,
    canonical_hash,
    find_input,
    is_link,
    mapping_targets,
    model_default_files,
    node_inputs,
    node_label,
    node_outputs,
    node_sort_key,
    parse_link,
    types_compatible,
)
from .pack import (
    InputSource,
    MappingSpec,
    WorkflowGraph,
    WorkflowPack,
    apply_mapping,
    build_settings_model,
)
from .safety import NodeSafety, NodeTier, classify_nodes

Severity = Literal["error", "warning"]

KNOWN_OUTPUT_CLASSES = frozenset(
    {"SaveImage", "PreviewImage", "SaveVideo", "SaveWEBM", "SaveAnimatedWEBP", "SaveAnimatedPNG"}
    | {"VHS_VideoCombine"}
)
"""Output node classes recognised without ``/object_info`` (the server's ``output_node`` flag wins)."""

_MAX_SUGGESTIONS = 3


class IssueCode(StrEnum):
    INVALID_WORKFLOW = "INVALID_WORKFLOW"
    INVALID_MAPPING = "INVALID_MAPPING"
    DANGLING_MAPPING_REF = "DANGLING_MAPPING_REF"
    BAD_LINK = "BAD_LINK"
    DANGLING_LINK = "DANGLING_LINK"
    BAD_LINK_SLOT = "BAD_LINK_SLOT"
    CYCLE = "CYCLE"
    NO_OUTPUT = "NO_OUTPUT"
    NOT_OUTPUT_NODE = "NOT_OUTPUT_NODE"
    UNUSED_NODE = "UNUSED_NODE"
    SETTINGS_SCHEMA = "SETTINGS_SCHEMA"
    ROLE_BINDING = "ROLE_BINDING"
    DRY_RUN_FAILED = "DRY_RUN_FAILED"
    DEAD_BYPASS = "DEAD_BYPASS"
    MISSING_NODE = "MISSING_NODE"
    BLOCKED_NODE_POLICY = "BLOCKED_NODE_POLICY"
    CUSTOM_NODE = "CUSTOM_NODE"
    MISSING_REQUIRED_INPUT = "MISSING_REQUIRED_INPUT"
    UNKNOWN_INPUT = "UNKNOWN_INPUT"
    TYPE_MISMATCH = "TYPE_MISMATCH"
    MISSING_MODEL = "MISSING_MODEL"
    INVALID_CHOICE = "INVALID_CHOICE"
    INVALID_VALUE = "INVALID_VALUE"
    OUT_OF_RANGE = "OUT_OF_RANGE"
    PARAM_RANGE = "PARAM_RANGE"
    STALE_MODEL_LICENCE = "STALE_MODEL_LICENCE"
    UNVERIFIED_LICENCE = "UNVERIFIED_LICENCE"
    LIVE_CHECK_SKIPPED = "LIVE_CHECK_SKIPPED"


@dataclass(frozen=True)
class ValidationIssue:
    severity: Severity
    code: IssueCode
    message: str
    node_id: str | None = None
    class_type: str | None = None
    input: str | None = None
    value: Any = None
    available_count: int | None = None
    suggestions: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"severity": self.severity, "code": self.code.value, "message": self.message}
        if self.node_id is not None:
            out["nodeId"] = self.node_id
        if self.class_type is not None:
            out["classType"] = self.class_type
        if self.input is not None:
            out["input"] = self.input
        if self.value is not None:
            out["value"] = self.value
        if self.available_count is not None:
            out["availableCount"] = self.available_count
        if self.suggestions:
            out["suggestions"] = list(self.suggestions)
        return out


@dataclass(frozen=True)
class ValidationReport:
    """Everything the validator found about one candidate pack."""

    issues: tuple[ValidationIssue, ...]
    live_checked: bool
    live_skipped_reason: str | None = None
    node_safety: tuple[NodeSafety, ...] = ()
    pack: WorkflowPack | None = field(default=None, compare=False)
    """The candidate as a pack when it parsed (hashes are of canonical JSON), else ``None``."""

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def errors(self) -> tuple[ValidationIssue, ...]:
        return tuple(i for i in self.issues if i.severity == "error")

    @property
    def warnings(self) -> tuple[ValidationIssue, ...]:
        return tuple(i for i in self.issues if i.severity == "warning")

    @property
    def uses_only_builtin_nodes(self) -> bool:
        """True only when the live check ran and every node class is a built-in ComfyUI node."""
        return (
            self.live_checked
            and bool(self.node_safety)
            and all(s.tier is NodeTier.BUILTIN for s in self.node_safety)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "liveChecked": self.live_checked,
            "liveSkippedReason": self.live_skipped_reason,
            "usesOnlyBuiltinNodes": self.uses_only_builtin_nodes,
            "nodes": [s.to_dict() for s in self.node_safety],
            "issues": [i.to_dict() for i in self.issues],
        }


class _Issues:
    """Ordered, de-duplicated issue collector."""

    def __init__(self) -> None:
        self.items: list[ValidationIssue] = []
        self._seen: set[tuple[Any, ...]] = set()

    def add(
        self,
        severity: Severity,
        code: IssueCode,
        message: str,
        *,
        node_id: str | None = None,
        class_type: str | None = None,
        input: str | None = None,
        value: Any = None,
        available_count: int | None = None,
        suggestions: Iterable[str] = (),
    ) -> None:
        # One issue per code and node input: a problem the plain workflow already shows is not
        # repeated for each dry-run variant that inherits it.
        key: tuple[Any, ...] = (severity, code, node_id, input)
        if node_id is None:
            key += (message,)
        if key in self._seen:
            return
        self._seen.add(key)
        self.items.append(
            ValidationIssue(
                severity=severity,
                code=code,
                message=message,
                node_id=node_id,
                class_type=class_type,
                input=input,
                value=value,
                available_count=available_count,
                suggestions=tuple(suggestions),
            )
        )


# ------------------------------------------------------------------ parsing


def _parse_graph(workflow: Any, issues: _Issues) -> WorkflowGraph | None:
    if not isinstance(workflow, dict) or not workflow:
        issues.add(
            "error", IssueCode.INVALID_WORKFLOW, "workflow must be a non-empty object of API-format nodes"
        )
        return None
    ok = True
    for node_id, node in workflow.items():
        if not isinstance(node_id, str) or not isinstance(node, dict):
            issues.add(
                "error",
                IssueCode.INVALID_WORKFLOW,
                f"node {node_id!r} must be an object",
                node_id=str(node_id),
            )
            ok = False
            continue
        class_type = node.get("class_type")
        if not isinstance(class_type, str) or not class_type.strip():
            issues.add(
                "error", IssueCode.INVALID_WORKFLOW, f"node {node_id} has no class_type", node_id=node_id
            )
            ok = False
        if not isinstance(node.get("inputs"), dict):
            issues.add(
                "error", IssueCode.INVALID_WORKFLOW, f"node {node_id} has no inputs object", node_id=node_id
            )
            ok = False
    return workflow if ok else None


def _parse_mapping(mapping: Any, issues: _Issues) -> MappingSpec | None:
    if isinstance(mapping, MappingSpec):
        return mapping
    try:
        return MappingSpec.model_validate(mapping)
    except ValidationError as exc:
        for err in exc.errors():
            where = ".".join(str(part) for part in err["loc"]) or "mapping"
            issues.add("error", IssueCode.INVALID_MAPPING, f"mapping {where}: {err['msg']}")
        return None


def _reference_issues(mapping: MappingSpec, graph: WorkflowGraph, issues: _Issues) -> bool:
    before = len(issues.items)

    def require(node_id: str, context: str) -> None:
        if node_id not in graph:
            issues.add(
                "error",
                IssueCode.DANGLING_MAPPING_REF,
                f"{context} refers to node {node_id}, which is not in the workflow",
                node_id=node_id,
            )

    for name, param in mapping.parameters.items():
        for target in param.targets:
            require(target.node, f"setting {name!r}")
    for name, binding in mapping.inputs.items():
        for target in binding.targets:
            require(target.node, f"job input {name!r}")
        if binding.when_missing is not None:
            for rw in binding.when_missing.rewire:
                require(rw.node, f"job input {name!r} (when missing)")
            for nid in binding.when_missing.remove_nodes:
                require(nid, f"job input {name!r} (when missing)")
    for idx, bypass in enumerate(mapping.bypasses):
        for rw in bypass.rewire:
            require(rw.node, f"bypass {idx + 1}")
        for nid in bypass.remove_nodes:
            require(nid, f"bypass {idx + 1}")
    for model in mapping.models:
        require(model.node, f"model {model.name!r}")
    for nid in mapping.outputs.nodes:
        require(nid, "output")
    return len(issues.items) == before


# ------------------------------------------------------------------ static graph checks


def _graph_issues(graph: WorkflowGraph, issues: _Issues, context: str = "") -> None:
    """Links point at existing nodes, are well formed, and the graph has no cycle."""
    edges: dict[str, set[str]] = {nid: set() for nid in graph}
    for node_id in sorted(graph, key=node_sort_key):
        for input_name, value in sorted(graph[node_id]["inputs"].items()):
            if not is_link(value):
                continue
            link = parse_link(value)
            if link is None:
                issues.add(
                    "error",
                    IssueCode.BAD_LINK,
                    f"{node_label(graph, node_id)}.{input_name} is a list but not a link "
                    f"[node id, output slot]{context}",
                    node_id=node_id,
                    class_type=str(graph[node_id]["class_type"]),
                    input=input_name,
                    value=value,
                )
                continue
            source, _ = link
            if source not in graph:
                issues.add(
                    "error",
                    IssueCode.DANGLING_LINK,
                    f"{node_label(graph, node_id)}.{input_name} is connected to node {source}, "
                    f"which is not in the workflow{context}",
                    node_id=node_id,
                    class_type=str(graph[node_id]["class_type"]),
                    input=input_name,
                    value=value,
                )
                continue
            edges[node_id].add(source)
    cycle = _find_cycle(edges)
    if cycle:
        issues.add(
            "error",
            IssueCode.CYCLE,
            f"the workflow has a loop through nodes {', '.join(cycle)}{context}",
            node_id=cycle[0],
        )


def _find_cycle(edges: dict[str, set[str]]) -> list[str]:
    """Return the node IDs of one cycle (sorted), or an empty list. Iterative DFS."""
    white, grey, black = 0, 1, 2
    color = dict.fromkeys(edges, white)
    for start in sorted(edges, key=node_sort_key):
        if color[start] != white:
            continue
        stack: list[tuple[str, list[str]]] = [(start, sorted(edges[start], key=node_sort_key))]
        path = [start]
        color[start] = grey
        while stack:
            node, pending = stack[-1]
            if pending:
                nxt = pending.pop(0)
                if color.get(nxt) == grey:
                    return sorted(path[path.index(nxt) :], key=node_sort_key)
                if color.get(nxt) == white:
                    color[nxt] = grey
                    path.append(nxt)
                    stack.append((nxt, sorted(edges[nxt], key=node_sort_key)))
            else:
                color[node] = black
                path.pop()
                stack.pop()
    return []


def _ancestors(graph: WorkflowGraph, roots: Iterable[str]) -> set[str]:
    seen: set[str] = set()
    todo = [r for r in roots if r in graph]
    while todo:
        nid = todo.pop()
        if nid in seen:
            continue
        seen.add(nid)
        for value in graph[nid]["inputs"].values():
            link = parse_link(value)
            if link is not None and link[0] in graph and link[0] not in seen:
                todo.append(link[0])
    return seen


def _output_issues(
    mapping: MappingSpec, graph: WorkflowGraph, object_info: ObjectInfo | None, issues: _Issues
) -> None:
    if not mapping.outputs.nodes:
        issues.add("error", IssueCode.NO_OUTPUT, "mapping.outputs.nodes names no output node")
        return
    for nid in mapping.outputs.nodes:
        node = graph.get(nid)
        if node is None:
            continue
        class_type = str(node["class_type"])
        info = object_info.get(class_type) if object_info is not None else None
        flag = info.get("output_node") if isinstance(info, dict) else None
        if flag is False:
            issues.add(
                "error",
                IssueCode.NOT_OUTPUT_NODE,
                f"output {node_label(graph, nid)} is not an output node on the server",
                node_id=nid,
                class_type=class_type,
            )
        elif flag is None and class_type not in KNOWN_OUTPUT_CLASSES:
            issues.add(
                "warning",
                IssueCode.NOT_OUTPUT_NODE,
                f"output {node_label(graph, nid)} is not a known output node class; check it saves a file",
                node_id=nid,
                class_type=class_type,
            )
    used = _ancestors(graph, mapping.outputs.nodes)
    for nid in sorted(graph, key=node_sort_key):
        if nid not in used:
            issues.add(
                "warning",
                IssueCode.UNUSED_NODE,
                f"{node_label(graph, nid)} does not feed any output node",
                node_id=nid,
                class_type=str(graph[nid]["class_type"]),
            )


def _role_issues(mapping: MappingSpec, issues: _Issues) -> None:
    sources = {binding.source for binding in mapping.inputs.values()}
    if mapping.role.value == "generate":
        if not sources & {"prompt", "cut_a", "base"}:
            issues.add(
                "error",
                IssueCode.ROLE_BINDING,
                "a generate pack must bind the prompt or the base image (cut_a or base)",
            )
    elif mapping.role.value == "motion":
        if "video_out" not in mapping.capabilities:
            issues.add("error", IssueCode.ROLE_BINDING, "a motion pack must declare the video_out capability")
        needed: tuple[InputSource, ...] = ("cut_a", "cut_b", "duration_frames", "fps")
        missing = [s for s in needed if s not in sources]
        if missing:
            issues.add(
                "error", IssueCode.ROLE_BINDING, f"a motion pack must bind {', '.join(missing)} from the job"
            )


# ------------------------------------------------------------------ dry runs

_PLACEHOLDERS: dict[str, Any] = {
    "seed": 1,
    "duration_frames": 16,
    "fps": 8,
    "timing_time_sec": 0.5,
    "timing_prev_time_sec": 0.0,
    "timing_next_time_sec": 1.0,
    "timing_fraction": 0.5,
}


def _placeholder(source: str) -> Any:
    return _PLACEHOLDERS.get(source, f"komadirector_{source}.png")


_DEFAULT_LABEL = " (with the default settings)"


@dataclass(frozen=True)
class _Variant:
    label: str
    settings: BaseModel
    inputs: dict[str, Any]


def _variants(pack: WorkflowPack, settings_model: type[BaseModel], issues: _Issues) -> list[_Variant]:
    mapping = pack.mapping
    defaults = settings_model()
    all_inputs = {name: _placeholder(b.source) for name, b in mapping.inputs.items()}
    variants = [_Variant(_DEFAULT_LABEL, defaults, all_inputs)]
    optional = [name for name, b in mapping.inputs.items() if not b.required or b.when_missing is not None]
    for name in optional:
        variants.append(
            _Variant(f" (when job input {name!r} is missing)", defaults, {**all_inputs, name: None})
        )
    if len(optional) > 1:
        variants.append(
            _Variant(
                " (when every optional job input is missing)",
                defaults,
                {**all_inputs, **dict.fromkeys(optional)},
            )
        )
    base_values = defaults.model_dump(mode="python")
    for idx, bypass in enumerate(mapping.bypasses):
        triggered: _Variant | None = None
        for param_name, sentinels in sorted(bypass.when_param_in.items()):
            for sentinel in sentinels:
                try:
                    settings = settings_model.model_validate({**base_values, param_name: sentinel})
                except ValidationError:
                    continue
                triggered = _Variant(
                    f" (when bypass {idx + 1} applies: {param_name} = {sentinel!r})", settings, all_inputs
                )
                break
            if triggered is not None:
                break
        if triggered is None:
            issues.add(
                "warning",
                IssueCode.DEAD_BYPASS,
                f"bypass {idx + 1} can never apply: none of its values is a valid setting",
            )
        else:
            variants.append(triggered)
    return variants


def _dry_run(
    pack: WorkflowPack, settings_model: type[BaseModel], issues: _Issues
) -> list[tuple[str, WorkflowGraph]]:
    """Run ``apply_mapping`` for each variant and check each resulting graph."""
    graphs: list[tuple[str, WorkflowGraph]] = []
    for variant in _variants(pack, settings_model, issues):
        try:
            graph, _ = apply_mapping(pack, variant.settings, variant.inputs)
        except (ValueError, KeyError, TypeError) as exc:
            issues.add(
                "error", IssueCode.DRY_RUN_FAILED, f"applying the settings failed{variant.label}: {exc}"
            )
            continue
        if not graph:
            issues.add("error", IssueCode.DRY_RUN_FAILED, f"no node is left{variant.label}")
            continue
        for nid in pack.mapping.outputs.nodes:
            if nid not in graph:
                issues.add(
                    "error",
                    IssueCode.NO_OUTPUT,
                    f"output node {nid} is removed{variant.label}",
                    node_id=nid,
                )
        _graph_issues(graph, issues, variant.label)
        graphs.append((variant.label, graph))
    return graphs


# ------------------------------------------------------------------ live checks


def _suggest(value: str, choices: Iterable[str]) -> list[str]:
    return difflib.get_close_matches(value, list(choices), n=_MAX_SUGGESTIONS, cutoff=0.4)


def _safety_issues(graph: WorkflowGraph, object_info: ObjectInfo, issues: _Issues) -> tuple[NodeSafety, ...]:
    safety = classify_nodes((str(n["class_type"]) for n in graph.values()), object_info)
    first_node: dict[str, str] = {}
    for nid in sorted(graph, key=node_sort_key):
        first_node.setdefault(str(graph[nid]["class_type"]), nid)
    for class_type, info in safety.items():
        nid = first_node[class_type]
        if info.tier is NodeTier.MISSING:
            issues.add(
                "error",
                IssueCode.MISSING_NODE,
                f"node class {class_type} is not installed on the ComfyUI server; "
                "KomaDirector never installs nodes",
                node_id=nid,
                class_type=class_type,
                suggestions=_suggest(class_type, object_info),
            )
        elif info.tier is NodeTier.BLOCKED:
            issues.add(
                "error",
                IssueCode.BLOCKED_NODE_POLICY,
                f"node class {class_type} is blocked: it {info.reason}",
                node_id=nid,
                class_type=class_type,
            )
        elif info.tier is NodeTier.CUSTOM:
            issues.add(
                "warning",
                IssueCode.CUSTOM_NODE,
                f"node class {class_type} is a {info.reason}",
                node_id=nid,
                class_type=class_type,
            )
    return tuple(safety.values())


def _input_issues(
    mapping: MappingSpec, graph: WorkflowGraph, object_info: ObjectInfo, issues: _Issues
) -> None:
    targets = mapping_targets(mapping)
    for nid in sorted(graph, key=node_sort_key):
        node = graph[nid]
        class_type = str(node["class_type"])
        info = object_info.get(class_type)
        if not isinstance(info, dict):
            continue
        specs = {spec.name: spec for spec in node_inputs(info)}
        supplied = set(node["inputs"]) | {inp for (tn, inp) in targets if tn == nid}
        for spec in specs.values():
            if spec.required and spec.name not in supplied:
                issues.add(
                    "error",
                    IssueCode.MISSING_REQUIRED_INPUT,
                    f"{node_label(graph, nid)} needs input {spec.name!r} ({spec.type})",
                    node_id=nid,
                    class_type=class_type,
                    input=spec.name,
                )
        for name in sorted(supplied):
            if name not in specs:
                setter = targets.get((nid, name))
                via = f" (set by {setter})" if setter else ""
                issues.add(
                    "warning",
                    IssueCode.UNKNOWN_INPUT,
                    f"{node_label(graph, nid)} has no input {name!r}{via}; ComfyUI ignores it",
                    node_id=nid,
                    class_type=class_type,
                    input=name,
                    suggestions=_suggest(name, specs),
                )


def _type_issues(graph: WorkflowGraph, object_info: ObjectInfo, issues: _Issues, context: str) -> None:
    for nid in sorted(graph, key=node_sort_key):
        node = graph[nid]
        class_type = str(node["class_type"])
        dst_info = object_info.get(class_type)
        for input_name, value in sorted(node["inputs"].items()):
            link = parse_link(value)
            if link is None or link[0] not in graph:
                continue
            src_id, slot = link
            src_class = str(graph[src_id]["class_type"])
            src_info = object_info.get(src_class)
            if not isinstance(src_info, dict):
                continue
            outputs = node_outputs(src_info)
            if slot >= len(outputs):
                issues.add(
                    "error",
                    IssueCode.BAD_LINK_SLOT,
                    f"{node_label(graph, nid)}.{input_name} uses output {slot} of "
                    f"{node_label(graph, src_id)}, which has {len(outputs)} output(s){context}",
                    node_id=nid,
                    class_type=class_type,
                    input=input_name,
                    value=value,
                )
                continue
            spec = find_input(dst_info, input_name)
            if spec is None:
                continue
            src_type = outputs[slot][1]
            if not types_compatible(src_type, spec.type):
                issues.add(
                    "error",
                    IssueCode.TYPE_MISMATCH,
                    f"{node_label(graph, nid)}.{input_name} expects {spec.type} but "
                    f"{node_label(graph, src_id)} output {slot} gives {src_type}{context}",
                    node_id=nid,
                    class_type=class_type,
                    input=input_name,
                    value=value,
                )


def _value_issues(
    mapping: MappingSpec, graph: WorkflowGraph, object_info: ObjectInfo, issues: _Issues
) -> None:
    """Check literal values in the graph as it runs with the default settings."""
    runtime = binding_targets(mapping)
    model_inputs = {(m.node, m.input): m for m in mapping.models}
    for nid in sorted(graph, key=node_sort_key):
        node = graph[nid]
        class_type = str(node["class_type"])
        info = object_info.get(class_type)
        if not isinstance(info, dict):
            continue
        for input_name, value in sorted(node["inputs"].items()):
            if is_link(value) or (nid, input_name) in runtime:
                continue
            spec = find_input(info, input_name)
            if spec is None:
                continue
            label = f"{node_label(graph, nid)}.{input_name}"
            if spec.type == "COMBO" and spec.choices is not None:
                model = model_inputs.get((nid, input_name))
                text = "" if value is None else str(value)
                if model is not None and model.optional and text.strip().lower() in ("", "none"):
                    continue
                if text not in spec.choices:
                    kind = "model file" if model is not None else "value"
                    issues.add(
                        "error",
                        IssueCode.MISSING_MODEL if model is not None else IssueCode.INVALID_CHOICE,
                        f"{label}: {kind} {text!r} is not available on the server",
                        node_id=nid,
                        class_type=class_type,
                        input=input_name,
                        value=text,
                        available_count=len(spec.choices),
                        suggestions=_suggest(text, spec.choices),
                    )
            elif spec.type in ("INT", "FLOAT"):
                is_int = isinstance(value, int) and not isinstance(value, bool)
                is_num = is_int or (isinstance(value, float))
                if (spec.type == "INT" and not is_int) or not is_num:
                    issues.add(
                        "error",
                        IssueCode.INVALID_VALUE,
                        f"{label} must be {'an integer' if spec.type == 'INT' else 'a number'}, "
                        f"got {value!r}",
                        node_id=nid,
                        class_type=class_type,
                        input=input_name,
                        value=value,
                    )
                    continue
                low, high = spec.options.get("min"), spec.options.get("max")
                if (isinstance(low, (int, float)) and value < low) or (
                    isinstance(high, (int, float)) and value > high
                ):
                    issues.add(
                        "error",
                        IssueCode.OUT_OF_RANGE,
                        f"{label} = {value!r} is outside the server's range {low} to {high}",
                        node_id=nid,
                        class_type=class_type,
                        input=input_name,
                        value=value,
                    )
            elif spec.type == "BOOLEAN" and not isinstance(value, bool):
                issues.add(
                    "error",
                    IssueCode.INVALID_VALUE,
                    f"{label} must be true or false, got {value!r}",
                    node_id=nid,
                    class_type=class_type,
                    input=input_name,
                    value=value,
                )
            elif spec.type == "STRING" and not isinstance(value, str):
                issues.add(
                    "error",
                    IssueCode.INVALID_VALUE,
                    f"{label} must be text, got {value!r}",
                    node_id=nid,
                    class_type=class_type,
                    input=input_name,
                    value=value,
                )


def _parameter_issues(
    mapping: MappingSpec, graph: WorkflowGraph, object_info: ObjectInfo, issues: _Issues
) -> None:
    """Settings whose allowed range or choices go beyond what the server accepts."""
    sentinels: dict[str, set[str]] = {}
    for bypass in mapping.bypasses:
        for name, values in bypass.when_param_in.items():
            sentinels.setdefault(name, set()).update(str(v) for v in values)
    for name, param in sorted(mapping.parameters.items()):
        for target in param.targets:
            node = graph.get(target.node)
            if node is None:
                continue
            class_type = str(node["class_type"])
            spec = find_input(object_info.get(class_type), target.input)
            if spec is None:
                continue
            where = f"{node_label(graph, target.node)}.{target.input}"
            if param.type in ("integer", "number") and spec.type in ("INT", "FLOAT"):
                low, high = spec.options.get("min"), spec.options.get("max")
                if (isinstance(low, (int, float)) and param.minimum is not None and param.minimum < low) or (
                    isinstance(high, (int, float)) and param.maximum is not None and param.maximum > high
                ):
                    issues.add(
                        "warning",
                        IssueCode.PARAM_RANGE,
                        f"setting {name!r} allows {param.minimum} to {param.maximum} but {where} "
                        f"accepts {low} to {high}",
                        node_id=target.node,
                        class_type=class_type,
                        input=target.input,
                    )
            if param.type == "enum" and param.choices and spec.choices is not None:
                ignored = sentinels.get(name, set())
                missing = [c for c in param.choices if c not in spec.choices and c not in ignored]
                if missing:
                    issues.add(
                        "warning",
                        IssueCode.INVALID_CHOICE,
                        f"setting {name!r} offers {', '.join(repr(c) for c in missing)}, "
                        f"which {where} does not have on the server",
                        node_id=target.node,
                        class_type=class_type,
                        input=target.input,
                        available_count=len(spec.choices),
                    )


# ------------------------------------------------------------------ licence


def _changed_models(candidate: MappingSpec, workflow: WorkflowGraph, base: WorkflowPack | None) -> list[str]:
    """Names of models whose default file is new compared with ``base`` (every model when no base)."""
    base_files = set(model_default_files(base.mapping, base.workflow).values()) if base is not None else set()
    return sorted(
        name for name, file in model_default_files(candidate, workflow).items() if file not in base_files
    )


def _licence_issues(
    candidate: MappingSpec, workflow: WorkflowGraph, base: WorkflowPack | None, issues: _Issues
) -> None:
    changed = _changed_models(candidate, workflow, base)
    if not changed:
        return
    if candidate.model_license is not None:
        issues.add(
            "error",
            IssueCode.STALE_MODEL_LICENCE,
            f"default model(s) {', '.join(changed)} changed but model_license still describes the "
            "old models; remove it (licence unknown) with normalize_model_licence",
        )
    claimed = sorted(m.name for m in candidate.models if m.name in changed and m.license is not None)
    if claimed:
        issues.add(
            "warning",
            IssueCode.UNVERIFIED_LICENCE,
            f"the edit states a licence for new model(s) {', '.join(claimed)}; it is not verified",
        )


def normalize_model_licence(mapping: Any, workflow: Any, base: WorkflowPack | None) -> tuple[Any, bool]:
    """Reset licence metadata the edit cannot vouch for.

    When a default model file is new compared with ``base`` (the pack the edit started from; every
    model when ``None``, a pack written from scratch), ``model_license`` is removed, so the pack
    reports ``unknown``, and the ``license`` the edit wrote on those models is removed too.
    Returns ``(mapping, changed)``; the input is never modified. A mapping that does not validate
    is returned unchanged.
    """
    try:
        spec = MappingSpec.model_validate(mapping)
    except ValidationError:
        return mapping, False
    if not isinstance(workflow, dict):
        return mapping, False
    changed_models = set(_changed_models(spec, workflow, base))
    if not changed_models:
        return mapping, False
    out = copy.deepcopy(
        mapping.model_dump(mode="json", exclude_unset=True) if isinstance(mapping, MappingSpec) else mapping
    )
    touched = out.pop("model_license", None) is not None
    for model in out.get("models", []):
        if (
            isinstance(model, dict)
            and model.get("name") in changed_models
            and model.pop("license", None) is not None
        ):
            touched = True
    return out, touched


# ------------------------------------------------------------------ entry points


def validate_candidate(
    workflow: Any,
    mapping: Any,
    *,
    object_info: ObjectInfo | None = None,
    offline_reason: str | None = None,
    base: WorkflowPack | None = None,
    new_pack: bool = False,
) -> ValidationReport:
    """Validate a candidate pack: static checks always, live checks when ``object_info`` is given.

    The licence rule runs against ``base``, the pack the edit started from, or with
    ``new_pack=True`` for a pack written from scratch (every model is new); with neither, it is
    skipped. ``offline_reason`` says why ``object_info`` is missing (shown to the author).
    """
    issues = _Issues()
    graph = _parse_graph(workflow, issues)
    spec = _parse_mapping(mapping, issues)
    if graph is None or spec is None:
        return ValidationReport(tuple(issues.items), live_checked=False, live_skipped_reason=offline_reason)
    pack = WorkflowPack(
        mapping=spec,
        workflow=graph,
        workflow_hash=canonical_hash(graph),
        mapping_hash=canonical_hash(spec.model_dump(mode="json")),
    )
    refs_ok = _reference_issues(spec, graph, issues)
    _graph_issues(graph, issues)
    _output_issues(spec, graph, object_info, issues)
    _role_issues(spec, issues)
    if base is not None or new_pack:
        _licence_issues(spec, graph, base, issues)

    settings_model: type[BaseModel] | None = None
    try:
        settings_model = build_settings_model(pack)
        settings_model.model_json_schema()
    except Exception as exc:  # a bad pattern or schema in a candidate must become an issue
        issues.add("error", IssueCode.SETTINGS_SCHEMA, f"the settings form cannot be built: {exc}")
        settings_model = None

    variants: list[tuple[str, WorkflowGraph]] = []
    if refs_ok and settings_model is not None:
        variants = _dry_run(pack, settings_model, issues)

    safety: tuple[NodeSafety, ...] = ()
    if object_info is not None:
        safety = _safety_issues(graph, object_info, issues)
        _input_issues(spec, graph, object_info, issues)
        _type_issues(graph, object_info, issues, "")
        for label, variant in variants:
            _type_issues(variant, object_info, issues, label)
        default_graph = variants[0][1] if variants and variants[0][0] == _DEFAULT_LABEL else None
        if default_graph is not None:
            _value_issues(spec, default_graph, object_info, issues)
        _parameter_issues(spec, graph, object_info, issues)
    else:
        reason = offline_reason or "no /object_info was given"
        issues.add(
            "warning",
            IssueCode.LIVE_CHECK_SKIPPED,
            f"node and model availability on the ComfyUI server was not checked ({reason})",
        )
    return ValidationReport(
        tuple(issues.items),
        live_checked=object_info is not None,
        live_skipped_reason=None
        if object_info is not None
        else offline_reason or "no /object_info was given",
        node_safety=safety,
        pack=pack,
    )


def validate_candidate_live(
    workflow: Any,
    mapping: Any,
    client: ComfyUIClient,
    *,
    base: WorkflowPack | None = None,
    new_pack: bool = False,
) -> ValidationReport:
    """Fetch ``/object_info`` from ``client`` and validate; fall back to static checks when offline."""
    object_info, reason = fetch_object_info(client)
    return validate_candidate(
        workflow,
        mapping,
        object_info=object_info,
        offline_reason=None if reason is None else f"ComfyUI unreachable: {reason}",
        base=base,
        new_pack=new_pack,
    )
