"""Workflow pack loader, schema generator, and parameter-to-node mapper for ComfyUI.

A workflow pack is a folder containing two JSON files:

- ``workflow.json``: a ComfyUI API-format graph (``{node_id: {"class_type": ..., "inputs": {...}}}``).
- ``mapping.json``: a declarative description of plugin identity, described parameters (used to
  generate the Pydantic settings schema for both the UI form and LLM translation), job input
  bindings, optional node bypass rules, model requirements, and output nodes.
"""

from __future__ import annotations

import copy
import hashlib
import json
import operator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from komadirector.plugins.contract import (
    CAPABILITY_PATTERN,
    ID_PATTERN,
    RESOURCE_PATTERN,
    SCHEMA_EXTENSION,
    Role,
)
from pydantic import BaseModel, ConfigDict, Field, JsonValue, create_model, model_validator

PACK_SCHEMA_VERSION: Literal[1] = 1
BUNDLED_PACKS_DIR = Path(__file__).resolve().parent / "packs"
WorkflowGraph = dict[str, dict[str, Any]]

InputSource = Literal[
    "cut_a",
    "cut_b",
    "base",
    "mask",
    "prompt",
    "negative_prompt",
    "intent",
    "timing_time_sec",
    "timing_prev_time_sec",
    "timing_next_time_sec",
    "timing_fraction",
    "references",
    "reference_first",
    "sketch",
    "neighbor_before",
    "neighbor_after",
    "seed",
    "duration_frames",
    "fps",
    "middle_first",
]
"""Supported job input fields bound into a workflow graph (contract v2)."""

ParameterType = Literal["string", "integer", "number", "boolean", "enum"]
ScalarValue = str | int | float | bool


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _scalar_matches(value: object, sentinel: ScalarValue) -> bool:
    """Compare parameter values against bypass sentinels without equating bool with int."""
    if isinstance(value, bool) or isinstance(sentinel, bool):
        return type(value) is type(sentinel) and value == sentinel
    if _is_number(value) and _is_number(sentinel):
        return float(value) == float(sentinel)  # type: ignore[arg-type]
    return value == sentinel


def _sha256_bytes(raw: bytes) -> str:
    return f"sha256:{hashlib.sha256(raw).hexdigest()}"


class NodeTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    node: str = Field(min_length=1)
    input: str = Field(min_length=1)


class RewireAction(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    node: str = Field(min_length=1)
    input: str = Field(min_length=1)
    value: JsonValue


class BypassSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    rewire: list[RewireAction] = Field(default_factory=list)
    remove_nodes: list[str] = Field(default_factory=list)


class ConditionalBypass(BypassSpec):
    """Bypass nodes when any referenced parameter holds one of its sentinel values."""

    when_param_in: dict[str, list[ScalarValue]] = Field(min_length=1)


class ParameterSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    type: ParameterType
    title: str = Field(min_length=1)
    description: str = Field(min_length=1)
    default: ScalarValue
    minimum: int | float | None = None
    maximum: int | float | None = None
    choices: list[str] | None = None
    pattern: str | None = None
    requires_capability: str | None = None
    targets: list[NodeTarget] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_consistency(self) -> ParameterSpec:
        if self.type == "string":
            if not isinstance(self.default, str):
                raise ValueError("string parameter default must be a string")
        elif self.type == "integer":
            if not _is_int(self.default):
                raise ValueError("integer parameter default must be an integer")
        elif self.type == "number":
            if not _is_number(self.default):
                raise ValueError("number parameter default must be a number")
        elif self.type == "boolean":
            if not isinstance(self.default, bool):
                raise ValueError("boolean parameter default must be a boolean")
        elif self.type == "enum":
            if not self.choices:
                raise ValueError("enum parameter must declare non-empty choices")
            if not isinstance(self.default, str) or self.default not in self.choices:
                raise ValueError(f"enum default {self.default!r} must be one of {self.choices!r}")

        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ValueError(f"minimum ({self.minimum}) must be <= maximum ({self.maximum})")
        if self.type in ("integer", "number"):
            val = float(self.default)
            if self.minimum is not None and val < self.minimum:
                raise ValueError(f"default ({self.default}) is below minimum ({self.minimum})")
            if self.maximum is not None and val > self.maximum:
                raise ValueError(f"default ({self.default}) is above maximum ({self.maximum})")
        if self.requires_capability is not None and not CAPABILITY_PATTERN.match(self.requires_capability):
            raise ValueError(f"bad requires_capability {self.requires_capability!r}")
        return self


class InputBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source: InputSource
    targets: list[NodeTarget] = Field(min_length=1)
    required: bool = True
    fallback_source: InputSource | None = None
    fallback_value: ScalarValue | None = None
    when_missing: BypassSpec | None = None
    is_mask: bool = False


class ModelSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    node: str = Field(min_length=1)
    input: str = Field(min_length=1)
    parameter: str | None = None
    optional: bool = False
    license: str | None = None


class ModelLicenseInfo(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    url: str | None = None
    non_commercial: bool = False
    notes: str = ""
    no_service_use: bool | None = None
    attribution_required: bool | None = None


class OutputSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    nodes: list[str] = Field(default_factory=list)
    media_keys: list[str] = Field(default_factory=lambda: ["images", "gifs", "videos"])


class MappingSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = PACK_SCHEMA_VERSION
    id: str = Field(pattern=ID_PATTERN.pattern)
    version: str = Field(min_length=1)
    role: Role
    name: str = Field(min_length=1)
    description: str = Field(min_length=1)
    capabilities: list[str] = Field(default_factory=list)
    resource: str = "gpu"
    uses_seed: bool = True
    model_license: ModelLicenseInfo | None = None
    parameters: dict[str, ParameterSpec] = Field(default_factory=dict)
    inputs: dict[str, InputBinding] = Field(default_factory=dict)
    bypasses: list[ConditionalBypass] = Field(default_factory=list)
    models: list[ModelSpec] = Field(default_factory=list)
    outputs: OutputSpec = Field(default_factory=OutputSpec)

    @model_validator(mode="after")
    def _validate_mapping(self) -> MappingSpec:
        if self.id.split(".", 1)[0] != self.role.value:
            raise ValueError(f"plugin id {self.id!r} must start with its role '{self.role.value}.'")
        if not RESOURCE_PATTERN.match(self.resource):
            raise ValueError(f"invalid resource name {self.resource!r}")
        for cap in self.capabilities:
            if not CAPABILITY_PATTERN.match(cap):
                raise ValueError(f"invalid capability name {cap!r}")
        for param_name in self.parameters:
            if not param_name.isidentifier() or param_name.startswith("_"):
                raise ValueError(f"parameter name {param_name!r} must be a public Python identifier")
        for bypass in self.bypasses:
            for param_name in bypass.when_param_in:
                if param_name not in self.parameters:
                    raise ValueError(f"bypass references unknown parameter {param_name!r}")
        for model in self.models:
            if model.parameter is not None and model.parameter not in self.parameters:
                raise ValueError(f"model {model.name!r} references unknown parameter {model.parameter!r}")
        return self


@dataclass(frozen=True)
class WorkflowPack:
    """Validated pair of ComfyUI API workflow JSON and KomaDirector parameter mapping."""

    mapping: MappingSpec
    workflow: WorkflowGraph
    workflow_hash: str
    mapping_hash: str
    source_dir: Path | None = None
    origin: Literal["bundled", "user", "project"] | None = None
    revision: str | None = None
    workflow_snapshot: str | None = None
    mapping_snapshot: str | None = None

    @property
    def required_node_types(self) -> tuple[str, ...]:
        return tuple(sorted({str(node["class_type"]) for node in self.workflow.values()}))

    def validate_references(self) -> None:
        """Ensure every node referenced in mapping.json exists in workflow.json."""
        node_ids = set(self.workflow)

        def require_node(node_id: str, context: str) -> None:
            if node_id not in node_ids:
                raise ValueError(f"{self.mapping.id}: {context} references unknown node {node_id!r}")

        for param_name, param in self.mapping.parameters.items():
            for target in param.targets:
                require_node(target.node, f"parameter {param_name!r}")
        for input_name, binding in self.mapping.inputs.items():
            for target in binding.targets:
                require_node(target.node, f"input {input_name!r}")
            if binding.when_missing is not None:
                for rw in binding.when_missing.rewire:
                    require_node(rw.node, f"input {input_name!r} when_missing.rewire")
                for nid in binding.when_missing.remove_nodes:
                    require_node(nid, f"input {input_name!r} when_missing.remove_nodes")
        for idx, bypass in enumerate(self.mapping.bypasses):
            for rw in bypass.rewire:
                require_node(rw.node, f"bypasses[{idx}].rewire")
            for nid in bypass.remove_nodes:
                require_node(nid, f"bypasses[{idx}].remove_nodes")
        for model in self.mapping.models:
            require_node(model.node, f"model {model.name!r}")
        for nid in self.mapping.outputs.nodes:
            require_node(nid, "outputs.nodes")


def _parse_workflow_graph(raw: bytes, origin: str) -> WorkflowGraph:
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"{origin}: invalid workflow JSON: {exc}") from None
    if not isinstance(parsed, dict) or not parsed:
        raise ValueError(f"{origin}: workflow JSON must be a non-empty object of API-format nodes")
    graph: WorkflowGraph = {}
    for node_id, node in parsed.items():
        if not isinstance(node_id, str) or not isinstance(node, dict):
            raise ValueError(f"{origin}: node {node_id!r} must be an object")
        class_type = node.get("class_type")
        inputs = node.get("inputs")
        if not isinstance(class_type, str) or not class_type.strip():
            raise ValueError(f"{origin}: node {node_id!r} lacks a valid string 'class_type'")
        if not isinstance(inputs, dict):
            raise ValueError(f"{origin}: node {node_id!r} lacks an 'inputs' object")
        graph[node_id] = node
    return graph


def load_pack(
    folder: Path,
    *,
    origin: Literal["bundled", "user", "project"] | None = None,
    revision: str | None = None,
    workflow_snapshot: str | None = None,
    mapping_snapshot: str | None = None,
) -> WorkflowPack:
    """Load and validate a workflow pack from ``folder`` (``workflow.json`` + ``mapping.json``)."""
    pack_dir = Path(folder)
    workflow_path = pack_dir / "workflow.json"
    mapping_path = pack_dir / "mapping.json"
    if not workflow_path.is_file():
        raise ValueError(f"workflow pack {pack_dir} is missing workflow.json")
    if not mapping_path.is_file():
        raise ValueError(f"workflow pack {pack_dir} is missing mapping.json")
    workflow_bytes = workflow_path.read_bytes()
    mapping_bytes = mapping_path.read_bytes()
    workflow = _parse_workflow_graph(workflow_bytes, str(workflow_path))
    try:
        mapping = MappingSpec.model_validate_json(mapping_bytes)
    except ValueError as exc:
        raise ValueError(f"{mapping_path}: invalid mapping.json: {exc}") from None
    pack = WorkflowPack(
        mapping=mapping,
        workflow=workflow,
        workflow_hash=_sha256_bytes(workflow_bytes),
        mapping_hash=_sha256_bytes(mapping_bytes),
        source_dir=pack_dir,
        origin=origin,
        revision=revision,
        workflow_snapshot=workflow_snapshot,
        mapping_snapshot=mapping_snapshot,
    )
    pack.validate_references()
    return pack


def load_packs_from_dir(
    folder: Path,
    *,
    origin: Literal["bundled", "user", "project"] | None = None,
) -> list[WorkflowPack]:
    """Load every workflow pack subfolder inside ``folder`` in deterministic name order."""
    root = Path(folder)
    if not root.is_dir():
        return []
    packs: list[WorkflowPack] = []
    for child in sorted(root.iterdir()):
        if child.name.startswith((".", "_")) or not child.is_dir():
            continue
        if (child / "workflow.json").is_file() and (child / "mapping.json").is_file():
            packs.append(load_pack(child, origin=origin))
    return packs


def load_bundled_packs() -> list[WorkflowPack]:
    """Load the bundled starter workflow packs (t2i, i2i, flf2v)."""
    return load_packs_from_dir(BUNDLED_PACKS_DIR, origin="bundled")


class _StrictSettingsBase(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _field_type_and_info(param: ParameterSpec) -> tuple[Any, Any]:
    extra: dict[str, Any] | None = None
    if param.requires_capability is not None:
        extra = {SCHEMA_EXTENSION: {"capability": param.requires_capability}}

    kwargs: dict[str, Any] = {
        "default": param.default,
        "title": param.title,
        "description": param.description,
    }
    if extra is not None:
        kwargs["json_schema_extra"] = extra

    if param.type == "string":
        if param.pattern is not None:
            kwargs["pattern"] = param.pattern
        return str, Field(**kwargs)
    if param.type == "integer":
        if param.minimum is not None:
            kwargs["ge"] = int(param.minimum)
        if param.maximum is not None:
            kwargs["le"] = int(param.maximum)
        return int, Field(**kwargs)
    if param.type == "number":
        if param.minimum is not None:
            kwargs["ge"] = float(param.minimum)
        if param.maximum is not None:
            kwargs["le"] = float(param.maximum)
        return float, Field(**kwargs)
    if param.type == "boolean":
        return bool, Field(**kwargs)
    assert param.type == "enum" and param.choices is not None
    literal_type = operator.getitem(Literal, tuple(param.choices))
    return literal_type, Field(**kwargs)


def build_settings_model(pack: WorkflowPack) -> type[BaseModel]:
    """Generate a Pydantic settings model from ``pack.mapping.parameters``.

    Every field carries a title, description, type, range/enum constraint, and default so both the
    auto-generated UI settings form (RJSF) and an LLM translator can read the JSON Schema directly.
    """
    fields: dict[str, Any] = {
        name: _field_type_and_info(param) for name, param in pack.mapping.parameters.items()
    }
    safe_name = "ComfyUISettings_" + pack.mapping.id.replace(".", "_").replace("-", "_")
    model: type[BaseModel] = create_model(
        safe_name,
        __base__=_StrictSettingsBase,
        __doc__=pack.mapping.description,
        **fields,
    )
    return model


def apply_mapping(
    pack: WorkflowPack,
    settings: BaseModel,
    resolved_inputs: dict[str, Any],
) -> tuple[WorkflowGraph, list[dict[str, Any]]]:
    """Return ``(patched_workflow, active_models)`` for one ComfyUI execution.

    ``resolved_inputs`` maps each input binding name in ``pack.mapping.inputs`` to its resolved
    scalar/uploaded-filename value (or ``None`` when an optional input was omitted).
    """
    graph: WorkflowGraph = copy.deepcopy(pack.workflow)
    settings_dict = settings.model_dump(mode="python")

    # 1. Apply described parameter values.
    for param_name, param in pack.mapping.parameters.items():
        value = settings_dict[param_name]
        for target in param.targets:
            graph[target.node]["inputs"][target.input] = value

    # 2. Apply job input bindings and collect any missing-input bypasses.
    rewires: list[RewireAction] = []
    removed: set[str] = set()
    for binding_name, binding in pack.mapping.inputs.items():
        value = resolved_inputs.get(binding_name)
        if value is None:
            if binding.when_missing is not None:
                rewires.extend(binding.when_missing.rewire)
                removed.update(binding.when_missing.remove_nodes)
            elif binding.required:
                raise ValueError(f"{pack.mapping.id}: missing required input {binding_name!r}")
        else:
            for target in binding.targets:
                graph[target.node]["inputs"][target.input] = value

    # 3. Evaluate conditional parameter bypasses (e.g. disabled LoRA or ControlNet).
    for bypass in pack.mapping.bypasses:
        triggered = any(
            any(_scalar_matches(settings_dict.get(param_name), sentinel) for sentinel in sentinels)
            for param_name, sentinels in bypass.when_param_in.items()
        )
        if triggered:
            rewires.extend(bypass.rewire)
            removed.update(bypass.remove_nodes)

    # 4. Rewire surviving nodes and drop bypassed nodes.
    for action in rewires:
        if action.node not in removed and action.node in graph:
            graph[action.node]["inputs"][action.input] = copy.deepcopy(action.value)
    for node_id in removed:
        graph.pop(node_id, None)

    # 5. Record active model references from surviving nodes.
    active_models: list[dict[str, Any]] = []
    for model in pack.mapping.models:
        node = graph.get(model.node)
        if node is None:
            continue
        raw_val = node["inputs"].get(model.input)
        if model.optional and (raw_val is None or str(raw_val).strip().lower() in ("", "none")):
            continue
        if raw_val is not None:
            entry: dict[str, Any] = {
                "name": model.name,
                "file": str(raw_val),
                "node": model.node,
                "node_type": str(node["class_type"]),
                "input": model.input,
            }
            if model.license is not None:
                entry["license"] = model.license
            active_models.append(entry)

    return graph, active_models
