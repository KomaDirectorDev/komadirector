"""JSON forms of the contract, shared by the process host, the remote protocol and their clients.

Wire protocol versions:
- v1: JSON lines (process host) and JSON + base64 files (remote protocol).
- v2: remote protocol with multipart upload for inputs and streamed binary download for outputs,
  negotiated at `GET /describe`.

Keys are camelCase; settings keys stay as the plugin names them.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError
from pydantic_core import InitErrorDetails, PydanticCustomError

from .contract import (
    CONTRACT_VERSION,
    DEFAULT_RESOURCE,
    ROLE_INPUTS,
    USES_SEED_DEFAULT,
    Health,
    Job,
    JobInput,
    Plugin,
    Result,
    Role,
    declared_network,
    model_licence,
    motion_limits,
)
from .describe import described_facts, settings_schema, validate_settings
from .workflow import (
    WIRE_CAPABILITY_WORKFLOW_CONDITIONAL_WRITE,
    WIRE_CAPABILITY_WORKFLOW_EDIT,
    is_workflow_editable,
    supports_conditional_write,
)

WIRE_VERSION = "1"
WIRE_VERSION_V1 = "1"
WIRE_VERSION_V2 = "2"
REMOTE_WIRE_VERSIONS: tuple[str, ...] = (WIRE_VERSION_V1, WIRE_VERSION_V2)

DEFAULT_MAX_FILE_BYTES = 256 * 1024 * 1024
DEFAULT_MAX_JOB_BYTES = 1024 * 1024 * 1024
DEFAULT_JOB_TIMEOUT_SEC = 1800.0
DEFAULT_UPLOAD_TIMEOUT_SEC = 300.0
MAX_CONTROL_RESPONSE_BYTES = 2 * 1024 * 1024
STREAM_CHUNK_BYTES = 64 * 1024


def describe(
    plugin: Plugin,
    *,
    wire_version: str = WIRE_VERSION,
    wire_versions: Sequence[str] | None = None,
) -> dict[str, Any]:
    """The wire description of a served plugin, with its optional workflow capabilities.

    `network` is sent only when the plugin declares a boolean. It is never filled in: the reader
    takes a missing flag as unknown and asks the user, which a made-up `false` would prevent.
    """
    description: dict[str, Any] = {
        "wireVersion": wire_version,
        "contractVersion": CONTRACT_VERSION,
        "id": plugin.id,
        "version": plugin.version,
        "role": str(Role(plugin.role)),
        "capabilities": sorted(plugin.capabilities),
        "resource": getattr(plugin, "resource", DEFAULT_RESOURCE),
        "usesSeed": getattr(plugin, "uses_seed", USES_SEED_DEFAULT),
        "settingsSchema": settings_schema(plugin),
        **({"network": network} if (network := declared_network(plugin)) is not None else {}),
        # Optional and left out when unset, so a wire-1 client that does not know it is unaffected.
        **({"motionLimits": limits.to_json()} if (limits := motion_limits(plugin)) else {}),
        **({"modelLicence": licence.to_json()} if (licence := model_licence(plugin)) else {}),
        **({"wireCapabilities": _wire_capabilities(plugin)} if is_workflow_editable(plugin) else {}),
    }
    if wire_versions is not None:
        description["wireVersions"] = list(wire_versions)
    return description


def live_facts(plugin: Plugin) -> dict[str, Any]:
    """`described_facts` of a plugin object as it is now, in the form its description takes on the wire."""
    return described_facts(json.loads(json.dumps(describe(plugin))))


def _wire_capabilities(plugin: object) -> list[str]:
    """The workflow capabilities a served plugin offers: editing, and conditional writes when its
    writes compare an expected base (the server then adds operation keys and outcome lookup)."""
    caps = [WIRE_CAPABILITY_WORKFLOW_EDIT]
    if supports_conditional_write(plugin):
        caps.append(WIRE_CAPABILITY_WORKFLOW_CONDITIONAL_WRITE)
    return caps


def negotiate_wire_version(
    desc: dict[str, Any],
    supported: Sequence[str] = REMOTE_WIRE_VERSIONS,
) -> str | None:
    """Pick the highest wire version in `supported` that `desc` offers, or None."""
    offered: set[str] = set()
    raw_versions = desc.get("wireVersions")
    if isinstance(raw_versions, list) and all(isinstance(v, str) for v in raw_versions):
        offered.update(raw_versions)
    primary = desc.get("wireVersion")
    if isinstance(primary, str):
        offered.add(primary)
    for candidate in reversed(supported):
        if candidate in offered:
            return candidate
    return None


def health_to_wire(health: Health) -> dict[str, Any]:
    return {"status": str(health.status), "message": health.message}


def health_from_wire(data: dict[str, Any]) -> Health:
    return Health.model_validate(data)


def validation_to_wire(plugin: Plugin, values: dict[str, Any]) -> dict[str, Any]:
    try:
        settings = validate_settings(plugin, values)
    except ValidationError as e:
        issues = [{"loc": list(err["loc"]), "message": err["msg"], "type": err["type"]} for err in e.errors()]
        return {"ok": False, "settings": None, "issues": issues}
    return {"ok": True, "settings": settings.model_dump(mode="json"), "issues": []}


def validation_error(title: str, issues: list[dict[str, Any]]) -> ValidationError:
    """Rebuild a ValidationError from wire issues."""
    details: list[InitErrorDetails] = [
        {
            "type": PydanticCustomError(str(i.get("type", "value_error")), str(i.get("message", "invalid"))),
            "loc": tuple(i.get("loc", ())),
            "input": None,
        }
        for i in issues
    ]
    return ValidationError.from_exception_data(title, details)


def job_to_wire(job: Job) -> dict[str, Any]:
    return {
        "id": job.id,
        "role": str(job.role),
        "input": job.input.model_dump(mode="json", exclude_defaults=True),  # v1 plugins never see new fields
        "outputDir": str(job.output_dir),
        "seed": job.seed,
    }


def job_from_wire(data: dict[str, Any], output_dir: Path | None = None) -> Job:
    role = Role(data["role"])
    return Job(
        id=data["id"],
        input=ROLE_INPUTS[role].model_validate(data["input"]),  # type: ignore[arg-type]
        output_dir=output_dir or Path(data["outputDir"]),
        seed=data.get("seed"),
    )


def result_to_wire(result: Result) -> dict[str, Any]:
    return result.model_dump(mode="json")


def result_from_wire(data: dict[str, Any]) -> Result:
    return Result.model_validate(data)


def settings_from_wire(plugin: Plugin, values: dict[str, Any]) -> BaseModel:
    return validate_settings(plugin, values)


def map_input_paths(job_input: JobInput, fn: Callable[[Path], Path]) -> JobInput:
    """A copy of `job_input` with `fn` applied to every path in it."""
    updates: dict[str, Any] = {}
    for name in type(job_input).model_fields:
        value = getattr(job_input, name)
        if isinstance(value, Path):
            updates[name] = fn(value)
        elif isinstance(value, tuple) and value and all(isinstance(v, Path) for v in value):
            updates[name] = tuple(fn(v) for v in value)
    return job_input.model_copy(update=updates)
