"""Where a plugin runs.

- in-process: a plugin object loaded by the registry (built-in, entry point, `*.py` in a plugin folder).
- process:    a plugin in its own Python process, usually its own virtual environment, so heavy
              dependencies (torch, CUDA builds) never meet the core's. Started on first use,
              unloaded after `idleSec` without use (frees GPU memory), restarted after a crash.
- remote:     a plugin behind the remote plugin protocol (`server.py`), on another machine or service.

Process and remote plugins are declared by a manifest `<name>.plugin.json` in a plugin folder:

    {"id": "generate.my-sdxl", "runner": "process",
     "python": "C:/venvs/sdxl/Scripts/python.exe", "target": "my_sdxl.plugin:Plugin",
     "pythonPath": ["src"], "env": {"HF_HOME": "D:/hf"}, "idleSec": 300, "resource": "gpu"}

    {"id": "generate.cloud", "runner": "remote", "url": "https://plugins.example/sdxl",
     "tokenEnv": "CLOUD_PLUGIN_TOKEN", "timeoutSec": 30}

Relative paths are relative to the manifest's folder; `python` defaults to the core's interpreter.
The plugin's environment needs `pydantic`; the core puts its own package on PYTHONPATH.

Both are proxies with the plugin interface. While the plugin cannot be reached it stays
registered: its health says why (`unavailable`), and jobs fail with that reason. It is described
again on the next use, so it recovers when the service comes back.
"""

from __future__ import annotations

import base64
import collections
import contextlib
import itertools
import json
import logging
import math
import os
import queue
import re
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError, create_model
from pydantic.alias_generators import to_camel

if TYPE_CHECKING:
    import httpx

from .. import logs
from ..fileio import replace_file
from . import process_tree, wire
from .contract import (
    ASK_THE_AUTHOR,
    DEFAULT_RESOURCE,
    ID_PATTERN,
    NO_SETTINGS_HINT,
    USES_SEED_DEFAULT,
    Cancelled,
    EnvVarName,
    Health,
    HealthStatus,
    Job,
    ModelLicence,
    MotionLimits,
    Progress,
    Result,
    Role,
    schema_problem,
)
from .describe import PluginFacts, described_facts, settings_schema, warn_unknown_schema_extensions
from .workflow import (
    WIRE_CAPABILITY_WORKFLOW_CONDITIONAL_WRITE,
    WIRE_CAPABILITY_WORKFLOW_EDIT,
    WORKFLOW_WRITE_BUDGET_SEC,
    WorkflowBase,
    WorkflowBaseChangedError,
    WorkflowEditError,
    WorkflowNodeSearchResult,
    WorkflowOperationOutcome,
    WorkflowOutcomeUnknownError,
    WorkflowPackRead,
    WorkflowSafetyReport,
    WorkflowValidationResult,
    WorkflowWriteResult,
)

log = logging.getLogger(__name__)

IN_PROCESS = "in_process"
PROCESS = "process"
REMOTE = "remote"
MANIFEST_SUFFIX = ".plugin.json"
CORE_SRC = Path(__file__).resolve().parents[2]
"""The folder holding the `komadirector` package, put on the plugin process's PYTHONPATH."""


class PluginUnavailableError(RuntimeError):
    """The plugin cannot be reached or started right now. The message says why."""


class PluginChangedError(PluginUnavailableError):
    """A job let through as a local one was not run: its plugin is not what it was then.

    Args:
        plugin_id: The plugin's registered id.
    """

    def __init__(self, plugin_id: str) -> None:
        super().__init__(
            f"the plugin {plugin_id} changed since this job was allowed as one that stays on this computer, "
            "so the job was not run; it can be started again"
        )


def runner_of(plugin: object) -> str:
    return str(getattr(plugin, "runner", IN_PROCESS))


def plugin_facts(plugin: Any) -> PluginFacts | None:
    """What decides whether a registered plugin's jobs stay on this computer.

    For a plugin running elsewhere, as it last described itself; for a plugin object in this process, as
    it is now (there a missing `network` means False).

    Args:
        plugin: Registered plugin or external plugin proxy.

    Returns:
        The facts, or None for an external plugin that has not been described.
    """
    if isinstance(plugin, ExternalPlugin):
        return plugin.facts()
    resource = getattr(plugin, "resource", DEFAULT_RESOURCE)
    description = {
        "network": getattr(plugin, "network", False),
        "resource": resource,
        "settingsSchema": settings_schema(plugin),
    }
    return PluginFacts(runner_of(plugin), str(resource), described_facts(description))


def require_local(plugin: Any, local_only: PluginFacts) -> None:
    """Refuse a job let through as a local one when its plugin is not what it was let through for.

    Args:
        plugin: The plugin that would do the job.
        local_only: The facts the job was let through with.

    Raises:
        PluginChangedError: If the facts differ or cannot be read.
    """
    try:
        if isinstance(plugin, ExternalPlugin):
            plugin.try_describe()
        facts = plugin_facts(plugin)
    except Exception as e:
        log.warning("plugin %s: its facts cannot be read (%s)", plugin.id, logs.describe_error(e))
        facts = None
    if facts != local_only:
        log.warning("plugin %s changed since the job was let through as a local one: refused", plugin.id)
        raise PluginChangedError(plugin.id)


def run_plugin(
    plugin: Any, job: Job, settings: BaseModel, progress: Progress, local_only: PluginFacts | None = None
) -> Any:
    """Run one job, held to `local_only` when it was let through as a local one.

    Args:
        plugin: The plugin that does the job.
        job: The job.
        settings: Its validated settings.
        progress: Where it reports and is cancelled.
        local_only: The facts the job was let through with; None when the user started it or agreed to an
            external job.

    Returns:
        What the plugin's `run` returned.

    Raises:
        PluginChangedError: If the plugin is not what the job was let through for.
    """
    if local_only is None:
        return plugin.run(job, settings, progress)
    require_local(plugin, local_only)
    if isinstance(plugin, ExternalPlugin):
        return plugin.run(job, settings, progress, local_only=local_only)
    return plugin.run(job, settings, progress)


def _held(request: dict[str, Any], local_only: PluginFacts | None) -> dict[str, Any]:
    """A `validate` or `run` request to a plugin host; with facts, the form that is held to them.

    That form has an operation name of its own (`host.LOCAL_OPS`): a manifest's working directory can hold
    an older host, which would ignore the facts but rejects a name it does not know.
    """
    if local_only is None:
        return request
    return {**request, "op": f"{request['op']}Local", "localOnly": dict(local_only.described)}


def _refuses(request: dict[str, Any], reply: dict[str, Any]) -> bool:
    """Whether a host did not do a held request: the plugin changed, or the host knows no such limit."""
    return "localOnly" in request and (reply.get("changed") is True or reply.get("localOnly") is not True)


# ------------------------------------------------------------------ manifest


class Manifest(BaseModel):
    """A `<name>.plugin.json` file: a plugin run in its own process (`process`) or elsewhere (`remote`)."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        json_schema_serialization_defaults_required=True,
        extra="forbid",
    )

    id: str = Field(pattern=ID_PATTERN.pattern)
    runner: Literal["process", "remote"]
    resource: str | None = None
    # process
    python: str | None = None
    target: str | None = None
    python_path: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    secret_env: list[EnvVarName] = Field(default_factory=list)
    """Names of environment variables whose values are credentials: their values, short ones
    included, are never logged while the plugin is loaded. A name may be set in `env` or inherited by
    the process from the core's environment (on Windows, whatever its case). Names that look like a
    secret (`*TOKEN*`, `*KEY*`, …) count without being listed; other `env` values are ordinary and
    are not redacted. A manifest without this field, or with only names the app manages in it, keeps the
    earlier rule: every `env` value of 8+ characters is redacted.

    The process gets a credential the app manages (`connections.SECRET_NAMES`) only when it is listed
    here. The core never fills the list in, nor takes it from a plugin's replies. That is no sandbox: a
    plugin has the user's rights and can edit its manifest file. A plugin with an entry here counts as
    external for the assistant (`PluginFacts.secret_env`)."""
    idle_sec: float = Field(300, ge=0)
    start_timeout_sec: float = Field(120, gt=0)
    # remote
    url: str | None = None
    token_env: EnvVarName | None = None
    timeout_sec: float = Field(30, gt=0)
    poll_sec: float = Field(0.25, gt=0)
    job_timeout_sec: float | None = Field(wire.DEFAULT_JOB_TIMEOUT_SEC, gt=0)
    max_file_bytes: int = Field(wire.DEFAULT_MAX_FILE_BYTES, gt=0)
    max_job_bytes: int = Field(wire.DEFAULT_MAX_JOB_BYTES, gt=0)


def _manifest_location(loc: tuple[int | str, ...]) -> str:
    """A problem's location in a manifest with nothing the author typed but known names: the first
    segment if it names a manifest field (`secretEnv`), list indices, and placeholders for the rest
    (`<field>` for an unknown top-level key, `<key>` for a key of `env` or any deeper name), because
    a value pasted as a key would otherwise be copied verbatim."""
    fields = {key for field, info in Manifest.model_fields.items() for key in (field, info.alias) if key}
    parts: list[str] = []
    for i, part in enumerate(loc):
        if isinstance(part, int):
            parts.append(str(part))
        elif i == 0:
            parts.append(part if part in fields else "<field>")
        else:
            parts.append("<key>")
    return ".".join(parts) or "(manifest)"


def manifest_problems(error: ValidationError) -> str:
    """A manifest's validation problems as field locations and messages, never the rejected input.

    Pydantic's own text quotes the input, which may be a value pasted where a name belongs;
    its locations can quote a key the author typed, so they keep known names only
    (`_manifest_location`).
    """
    parts = [
        f"{_manifest_location(item['loc'])}: {item['msg']}"
        for item in error.errors(include_input=False, include_url=False, include_context=False)
    ]
    return f"{len(parts)} problem(s): " + "; ".join(parts)


def load_manifest(path: Path, *, describe: bool = True) -> ExternalPlugin:
    """Build the proxy a manifest declares. `describe=False` skips contacting the plugin."""
    try:
        manifest = Manifest.model_validate(json.loads(Path(path).read_text(encoding="utf-8")))
    except ValidationError as e:
        # Never the rejected input: a value pasted where a name belongs (`secretEnv`) would
        # be echoed into the load problem, the plugin list and the log.
        raise ValueError(f"bad plugin manifest {path}: {manifest_problems(e)}") from None
    except (OSError, ValueError) as e:
        raise ValueError(f"bad plugin manifest {path}: {e}") from None
    folder = Path(path).resolve().parent
    proxy: ExternalPlugin
    if manifest.runner == PROCESS:
        if not manifest.target:
            raise ValueError(f"{path}: a process plugin needs `target`")
        proxy = ProcessPlugin(manifest, folder, Path(path).name)
    else:
        if not manifest.url:
            raise ValueError(f"{path}: a remote plugin needs `url`")
        proxy = RemotePlugin(manifest)
    if describe:
        proxy.try_describe()
    return proxy


# ------------------------------------------------------------------ settings model from a schema


class ExternalSettings(BaseModel):
    """Settings of a plugin running elsewhere. Validated for real by the plugin itself."""

    model_config = ConfigDict(extra="forbid")
    remote_schema: ClassVar[dict[str, Any]] = {"type": "object", "properties": {}}

    @classmethod
    def model_json_schema(cls, *args: Any, **kwargs: Any) -> dict[str, Any]:
        copied: dict[str, Any] = json.loads(json.dumps(cls.remote_schema))
        return copied


def settings_model(plugin_id: str, schema: dict[str, Any]) -> type[ExternalSettings]:
    """The settings model of a plugin elsewhere, from a schema `_settings_form` found usable."""
    properties = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    fields: dict[str, Any] = {}
    for name, prop in properties.items():
        if name in required or "default" not in prop:
            fields[name] = (JsonValue, ...)
        else:
            fields[name] = (JsonValue, prop["default"])
    model = create_model(
        "Settings_" + plugin_id.replace(".", "_").replace("-", "_"), __base__=ExternalSettings, **fields
    )
    model.remote_schema = schema
    return model


# ------------------------------------------------------------------ the shared proxy


def _settings_form(plugin_id: str, desc: dict[str, Any]) -> tuple[type[ExternalSettings] | None, str]:
    """The settings model for a plugin's description, or None and what is wrong, quoting nothing of it."""
    if "settingsSchema" not in desc:
        return None, f"description has no settingsSchema ({NO_SETTINGS_HINT})"
    schema = desc["settingsSchema"]
    if (problem := schema_problem(schema)) is not None:
        return None, f"settings schema {problem}"
    if any(not name.isidentifier() or name.startswith("_") for name in schema.get("properties", {})):
        return (
            None,
            "settings schema has a setting name that is not a letter followed by letters, digits and _",
        )
    try:
        return settings_model(plugin_id, schema), ""
    except Exception as e:  # a name pydantic keeps for itself, for example
        kind = logs.describe_error(e)
        log.warning("plugin %s: no form can be made of its settings schema (%s)", plugin_id, kind)
        return None, f"settings schema cannot be turned into a form ({kind})"


class ExternalPlugin:
    """A plugin that lives outside this process; subclasses implement the transport."""

    runner: ClassVar[str]
    default_resource: ClassVar[str] = DEFAULT_RESOURCE
    supported_wire_versions: ClassVar[tuple[str, ...]] = (wire.WIRE_VERSION,)

    def __init__(self, manifest: Manifest) -> None:
        self.manifest = manifest
        self.id = manifest.id
        self.role = Role(manifest.id.split(".", 1)[0])
        self._description: dict[str, Any] | None = None
        self._raw_settings_schema: Any = None
        self._wire_version: str = wire.WIRE_VERSION
        self._settings_model: type[ExternalSettings] = settings_model(self.id, ExternalSettings.remote_schema)
        self.unavailable_reason: str | None = "not contacted yet"
        self._describe_lock = threading.Lock()
        # The facts for which a host refused a job although the plugin had described itself with them.
        # Described like that again, the plugin contradicts itself and counts as external (`facts`).
        self._refused: tuple[dict[str, Any], ...] = ()
        self._outdated = False  # described before the user unloaded it to have it read again

    @property
    def wire_version(self) -> str:
        return self._wire_version

    @property
    def is_described(self) -> bool:
        """Whether this external plugin has been described successfully."""
        return self._description is not None

    @property
    def raw_settings_schema(self) -> Any:
        """Raw `settingsSchema` value from the last description, or None before described."""
        return self._raw_settings_schema

    def facts(self) -> PluginFacts | None:
        """What decides whether jobs stay on this computer, as last described.

        None when that is not known: before the first description, and while the plugin contradicts itself
        (it describes itself as something its process then was not when a job came).
        """
        description = self._description  # read once: another thread may be describing it again
        if description is None or self._outdated:
            return None
        described = described_facts(description)
        if described in self._refused:
            return None
        return PluginFacts(self.runner, self.resource, described, tuple(self.manifest.secret_env))

    # attributes of the plugin contract, from the plugin's own description
    @property
    def version(self) -> str:
        return str(self._description["version"]) if self._description else "unknown"

    @property
    def capabilities(self) -> frozenset[str]:
        return frozenset(self._description["capabilities"]) if self._description else frozenset()

    @property
    def wire_capabilities(self) -> frozenset[str]:
        raw = self._description.get("wireCapabilities") if self._description else None
        if isinstance(raw, list) and all(isinstance(v, str) for v in raw):
            return frozenset(raw)
        return frozenset()

    @property
    def settings_schema(self) -> type[BaseModel]:
        return self._settings_model

    @property
    def resource(self) -> str:
        if self.manifest.resource:
            return self.manifest.resource
        if self._description and self._description.get("resource"):
            return str(self._description["resource"])
        return self.default_resource

    @property
    def uses_seed(self) -> bool:
        return bool(self._description.get("usesSeed", USES_SEED_DEFAULT)) if self._description else True

    @property
    def network(self) -> bool | None:
        """Whether jobs may send data off the device, from the plugin's description.

        None when that is unknown: not described yet, no flag in the description (an older plugin),
        or a value that is not a boolean. Unknown counts as reaching outside.
        """
        description = self._description  # read once: another thread may be describing it again
        raw = description.get("network") if description else None
        return raw if isinstance(raw, bool) else None

    @property
    def motion_limits(self) -> MotionLimits | None:
        return self._read_motion_limits()[0]

    @property
    def model_licence(self) -> ModelLicence | None:
        raw = self._description.get("modelLicence") if self._description else None
        if raw is None:
            return None
        try:
            return ModelLicence.model_validate(raw)
        except ValidationError:
            return ModelLicence(status="unknown", notes="The plugin supplied invalid licence metadata.")

    def _read_motion_limits(self) -> tuple[MotionLimits | None, str | None]:
        """The declared limits, or a problem that `health()` reports (a malformed or inverted declaration)."""
        raw = self._description.get("motionLimits") if self._description else None
        if raw is None:
            return None, None
        if self.role is not Role.MOTION:
            return None, "only motion plugins declare motionLimits"
        try:
            return MotionLimits.model_validate(raw), None
        except ValidationError as e:
            details = "; ".join(
                f"{'.'.join(map(str, err['loc'])) or 'value'}: {err['msg']}" for err in e.errors()
            )
            return None, f"invalid motionLimits in the plugin's description: {details}"

    # transport
    def _describe_call(self) -> dict[str, Any]:
        raise NotImplementedError

    def _health_call(self) -> Health:
        raise NotImplementedError

    def _validate_call(self, values: dict[str, Any], local_only: PluginFacts | None = None) -> dict[str, Any]:
        raise NotImplementedError

    def _run_call(
        self,
        job: Job,
        settings: dict[str, Any],
        progress: Progress,
        local_only: PluginFacts | None = None,
    ) -> Result:
        raise NotImplementedError

    # describing
    def describe(self) -> None:
        """Contact the plugin and take its description; raises PluginUnavailableError."""
        with self._describe_lock:
            if self._description is not None and not self._outdated:
                return
            try:
                desc = self._describe_call()
            except PluginUnavailableError as e:
                self.unavailable_reason = str(e)
                raise
            if desc.get("id") != self.id:
                # Never the id the plugin sent: it is the plugin's text.
                reason = f"the plugin describes itself with an id other than its manifest's ({self.id})"
                self.unavailable_reason = reason
                raise PluginUnavailableError(reason)
            negotiated = wire.negotiate_wire_version(desc, self.supported_wire_versions)
            if negotiated is None:
                # Never the versions the plugin offered: they are the plugin's text.
                expected = ", ".join(self.supported_wire_versions)
                reason = f"the plugin offers no wire version this core speaks (core speaks {expected})"
                self.unavailable_reason = reason
                raise PluginUnavailableError(reason)
            raw_schema = desc.get("settingsSchema")
            model, problem = _settings_form(self.id, desc)
            if model is None:
                reason = f"the plugin's {problem}; {ASK_THE_AUTHOR}"
                self.unavailable_reason = reason
                log.warning("plugin %s cannot be used: its %s", self.id, problem)
                raise PluginUnavailableError(reason)
            self._wire_version = negotiated
            self._raw_settings_schema = raw_schema
            self._settings_model = model
            self._description = desc
            self._outdated = False
            self.unavailable_reason = None
            warn_unknown_schema_extensions(self.id, raw_schema)
            if self.network is None:
                if "network" not in desc:
                    log.warning("plugin %s describes no network flag (treated as external)", self.id)
                else:
                    log.warning(
                        "plugin %s describes a network flag of type %s, not a boolean (treated as external)",
                        self.id,
                        type(desc["network"]).__name__,
                    )

    def try_describe(self) -> bool:
        try:
            self.describe()
        except PluginUnavailableError:
            return False
        return True

    # the plugin interface
    def health(self) -> Health:
        try:
            self.describe()
            health = self._health_call()
        except PluginUnavailableError as e:
            return Health(status=HealthStatus.UNAVAILABLE, message=str(e))
        except Exception as e:
            return Health(status=HealthStatus.ERROR, message=f"{type(e).__name__}: {e}")
        problem = self._read_motion_limits()[1]
        if problem is not None:
            return Health(status=HealthStatus.ERROR, message=problem)
        return health

    def check_settings(self, values: dict[str, Any], *, local_only: PluginFacts | None = None) -> BaseModel:
        """Validated by the plugin itself; raises ValidationError or PluginUnavailableError.

        With `local_only` the plugin is held to those facts first (`PluginChangedError`).
        """
        self.describe()
        reply = self._validate_call(values, local_only)
        if not reply.get("ok"):
            raise wire.validation_error(self._settings_model.__name__, reply.get("issues") or [])
        return self._settings_model.model_construct(**(reply.get("settings") or {}))

    def run(
        self, job: Job, settings: BaseModel, progress: Progress, *, local_only: PluginFacts | None = None
    ) -> Result:
        """Run one job where the plugin lives; with `local_only`, only while the plugin is still that."""
        self.describe()
        return self._run_call(job, settings.model_dump(mode="json"), progress, local_only)

    def close(self) -> None:
        """Release resources (stop the process); the plugin starts again on next use."""

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.id}>"


# ------------------------------------------------------------------ separate process

_EOF = object()


class _Call:
    """One request in flight: its id, the process it went to, and where its replies arrive."""

    def __init__(self, proc: subprocess.Popen[bytes], rid: int, pending: dict[int, queue.Queue[Any]]) -> None:
        self.proc = proc
        self.rid = rid
        self.pending = pending
        self.replies: queue.Queue[Any] = queue.Queue()


class ProcessPlugin(ExternalPlugin):
    """A plugin hosted in its own process (`komadirector.plugins.host`).

    Every request carries an id that the host echoes, so `health`, `validate` and `close` are
    answered while a long `run` is in progress. The host runs one job at a time; `_run_lock`
    keeps runs in order on this side.

    Args:
        manifest: What the plugin's manifest says.
        folder: The manifest's folder: the process's working directory.
        manifest_name: The manifest's file name, for messages; None when it is in no file.
    """

    runner = PROCESS

    def __init__(self, manifest: Manifest, folder: Path, manifest_name: str | None = None) -> None:
        super().__init__(manifest)
        self.folder = folder
        self._manifest_name = manifest_name or "the plugin's manifest"
        self._passed: list[str] = []  # managed credentials the last process started with,
        self._withheld: list[str] = []  # and those that were set but not listed for it
        self._proc: subprocess.Popen[bytes] | None = None
        self._pending: dict[int, queue.Queue[Any]] = {}  # the open requests of `_proc`
        # Processes that take no new request but have not exited yet, and whether each was told
        # to: False while it still answers its open requests. `close` ends these too.
        self._old: dict[subprocess.Popen[bytes], bool] = {}
        # Each process has its own tail of output, so a reader of an older one never writes into a
        # newer one's death message.
        self._tails: dict[subprocess.Popen[bytes], collections.deque[str]] = {}  # the last few processes
        # Every reader thread of every process started, until it ends: the credential scope is
        # released only once none is left.
        self._producers: list[threading.Thread] = []
        # The manifest's credentials are registered under this scope while the plugin is loaded and
        # released by `close`: never for the rest of the core's life.
        self._secret_scope = f"manifest:{manifest.id}:{uuid.uuid4().hex}"
        self._lock = threading.RLock()  # process start/stop, stdin writes, pending tables, `_old`
        self._run_lock = threading.Lock()  # one run at a time per process
        self._ids = itertools.count(1)
        self._timer: threading.Timer | None = None
        self._last_used = time.monotonic()
        self._stale = False  # stop the process once its requests are done (`restart_when_idle`)

    # -------------------------------------------------------------- process lifecycle

    @property
    def loaded(self) -> bool:
        proc = self._proc
        return proc is not None and proc.poll() is None

    def local_target(self) -> Path | None:
        """Return the file or package folder the manifest's `target` names, as the plugin's process finds it.

        Returns:
            Its path; None when there is none, for example for a module installed in the plugin's own
            environment. A module counts when it lies in the manifest's folder, because the process
            looks for modules there first.
        """
        from .host import _is_windows_drive, _split_drive  # the process's own reading of a target

        target = self.manifest.target or ""
        spec = (_split_drive(target) if _is_windows_drive(target) else target.partition(":"))[0]
        path = self.folder / spec
        if path.exists():
            return path
        name = spec.split(".", 1)[0]
        if not _MODULE_NAME.fullmatch(name):
            return None
        if (self.folder / name / "__init__.py").is_file():
            return self.folder / name
        module = self.folder / f"{name}.py"
        return module if module.is_file() else None

    def _command(self) -> list[str]:
        python = self.manifest.python or sys.executable
        if self.manifest.python and not Path(python).is_absolute() and ("/" in python or "\\" in python):
            python = str(self.folder / python)
        target = self.manifest.target or ""
        target_path = self.folder / target.split(":", 1)[0]
        if not _looks_like_module(target) and target_path.exists():
            target = str(target_path) + (":" + target.split(":", 1)[1] if ":" in target else "")
        return [python, "-m", "komadirector.plugins.host", target, "--id", self.id]

    def _environment(self, *, windows: bool | None = None) -> dict[str, str]:
        """The process's launch environment, its manifest credentials registered first.

        A credential the app manages is left out unless the manifest lists it in `secretEnv`, wherever
        its value comes from; one the manifest sets in `env` is the manifest's own.

        On Windows environment names ignore case, so every name is folded to upper case (the
        core's, the manifest's and the app's logging keys) and credentials are matched without
        case; elsewhere names keep their case. `windows` overrides the platform (tests).
        """
        # Imported here: the plugin's process loads this module without the core's packages.
        from .. import connections

        windows = os.name == "nt" if windows is None else windows

        def merge(into: dict[str, str], extra: Mapping[str, str]) -> None:
            for name, value in extra.items():
                into[name.upper() if windows else name] = value

        env: dict[str, str] = {}
        inherited = connections.plugin_environment(
            os.environ, self.manifest.secret_env, case_insensitive=windows
        )
        merge(env, inherited.env)
        extra = [str((self.folder / p).resolve()) for p in self.manifest.python_path]
        paths = [str(CORE_SRC), *extra]
        if env.get("PYTHONPATH"):
            paths.append(env["PYTHONPATH"])
        env["PYTHONPATH"] = os.pathsep.join(paths)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        merge(env, self.manifest.env)
        # After the manifest: the logging keys are the app's, so the host logs at the core's level
        # and mode whatever the manifest says.
        merge(env, logs.child_environment())
        # A credential the manifest hands the plugin is never logged, whatever the plugin prints,
        # until the plugin is closed: matched against the final launch environment (which values
        # count: `logs.register_manifest_env`).
        explicit = "secret_env" in self.manifest.model_fields_set
        count = logs.register_manifest_env(
            self.manifest.env,
            self.manifest.secret_env if explicit else None,
            available=env,
            scope=self._secret_scope,
            case_insensitive=windows,
        )
        log.debug("plugin %s: %d manifest credentials registered", self.id, count)
        self._passed = inherited.passed
        self._withheld = [name for name in inherited.withheld if not env.get(name)]
        return env

    @property
    def credentials(self) -> list[str]:
        """The names in `secretEnv` whose values the process gets, in the manifest's order.

        One the app manages is named also while it is not set. Any other name without a value is left
        out: it may be a credential pasted where its name belongs. The core's tokens are never passed.
        """
        from .. import connections

        windows = os.name == "nt"

        def key(name: str) -> str:
            return name.upper() if windows else name

        known = {key(name) for name in (*os.environ, *self.manifest.env, *connections.SECRET_NAMES)}
        own = {key(name) for name in self.manifest.env}
        return [
            name
            for name in dict.fromkeys(self.manifest.secret_env)
            if key(name) in known and (name.upper() not in connections.CORE_TOKENS or key(name) in own)
        ]

    def _explain(self, text: str) -> str:
        """`text` of a failure, with what to do when it names a credential the process was not given."""
        for name in self._withheld:
            if re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", text):
                text += (
                    f". KomaDirector has a value for {name}, but does not pass it to this plugin. "
                    f'To allow it, add "{name}" to "secretEnv" in {self._manifest_name} '
                    "(in KomaDirector's plugins folder) and restart KomaDirector."
                )
        return text

    def _start(self) -> subprocess.Popen[bytes]:
        """The running process, started if needed. Call with `_lock` held."""
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        command = self._command()
        try:
            proc = process_tree.start(command, cwd=self.folder, env=self._environment(), name=self.id)
        except OSError as e:
            raise PluginUnavailableError(f"cannot start the plugin process ({command[0]}): {e}") from None
        pending: dict[int, queue.Queue[Any]] = {}
        self._pending = pending
        tail: collections.deque[str] = collections.deque(maxlen=40)
        self._tails = {**dict(list(self._tails.items())[-3:]), proc: tail}
        self._producers = [t for t in self._producers if t.is_alive()]
        for target, args in ((self._read_stdout, (proc, pending, tail)), (self._read_stderr, (proc, tail))):
            reader = threading.Thread(target=target, args=args, daemon=True)
            reader.start()
            self._producers.append(reader)
        self._proc = proc
        self._stale = False
        log.info(
            "plugin process started: %s (pid %s), credentials passed: %s; withheld: %s",
            self.id,
            proc.pid,
            ", ".join(self._passed) or "none",
            ", ".join(self._withheld) or "none",
        )
        return proc

    def _read_stdout(
        self,
        proc: subprocess.Popen[bytes],
        pending: dict[int, queue.Queue[Any]],
        tail: collections.deque[str],
    ) -> None:
        assert proc.stdout is not None
        for raw in proc.stdout:
            try:
                message = json.loads(raw.decode("utf-8"))
            except (ValueError, RecursionError):  # RecursionError: JSON nested too deep to read
                # Never the line itself: a fragment of it could hold part of a credential that
                # redaction no longer recognises. Its length is enough to say what happened.
                tail.append(f"(a line of {len(raw)} bytes that is not protocol JSON)")
                log.warning("plugin %s wrote a line that is not protocol JSON (%d bytes)", self.id, len(raw))
                continue
            if isinstance(message, dict):
                self._route(pending, sanitize_reply(message), tail)
        self._route(pending, _EOF, tail)

    def _route(
        self, pending: dict[int, queue.Queue[Any]], message: Any, tail: collections.deque[str]
    ) -> None:
        """Hand a reply to the request with its id; a load failure or EOF goes to every request."""
        with self._lock:
            if message is _EOF or message.get("fatal"):
                targets = list(pending.values())
            else:
                target = pending.get(message.get("id"))
                targets = [target] if target is not None else []
                if not targets:
                    tail.append("(a reply for no open request)")  # never its content
                    log.warning("plugin %s replied to no open request", self.id)
        for replies in targets:
            replies.put(message)

    def _read_stderr(self, proc: subprocess.Popen[bytes], tail: collections.deque[str]) -> None:
        assert proc.stderr is not None
        source = f"plugin:{self.id}"
        for raw in proc.stderr:
            line = raw.decode("utf-8", "replace")
            # The tail explains a death (`_died`): it keeps what a log record may keep, so a line the
            # redactor cannot parse (a folded header value) never reaches the job error either.
            logs.keep_child_line(tail, line)
            logs.log_child_line(log, source, line)

    def _died(self, proc: subprocess.Popen[bytes], during: str) -> PluginUnavailableError:
        code = None
        try:
            code = proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        with self._lock:
            if self._proc is proc:
                self._proc = None
        time.sleep(0.05)  # let the stderr reader catch up
        kept = self._tails.get(proc, collections.deque())
        tail = " | ".join(list(kept)[-5:])
        log.warning("plugin process %s exited %s (exit code %s)", self.id, during, code)
        return PluginUnavailableError(
            self._explain(
                f"the plugin process exited {during} (exit code {code})" + (f": {tail}" if tail else "")
            )
        )

    def _open(self, message: dict[str, Any]) -> _Call:
        """Send a request with a fresh id; its replies arrive in the returned call's queue."""
        with self._lock:
            if message["op"] in ("run", "runLocal") and self._stale and (old := self._detach()) is not None:
                # A run never starts with an environment that has changed. The old process only
                # answers what it was asked before, then `_finish` ends it.
                log.info(
                    "plugin %s: the run gets a new process for the changed environment; process %s stops "
                    "after %d open request(s)",
                    self.id,
                    old.pid,
                    len(self._pending),
                )
            proc = self._start()
            call = _Call(proc, next(self._ids), self._pending)
            call.pending[call.rid] = call.replies
            if self._timer is not None:
                self._timer.cancel()
            try:
                self._write(proc, {**message, "id": call.rid})
            except OSError:
                self._finish(call, touch=False)
                raise self._died(proc, "before the request was sent") from None
        return call

    def _write(self, proc: subprocess.Popen[bytes], message: dict[str, Any]) -> None:
        assert proc.stdin is not None
        with self._lock:
            proc.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
            proc.stdin.flush()

    def _finish(self, call: _Call, *, touch: bool = True) -> None:
        with self._lock:
            call.pending.pop(call.rid, None)
            ended = None
            if not call.pending:  # the last open request of its process
                if call.proc is self._proc:
                    # Taken in the same step as the decision: a request from now on starts a new one.
                    ended = self._detach() if self._stale else None
                    if ended is None and touch:
                        self._touch()
                elif self._old.get(call.proc) is False:
                    ended = call.proc
        if ended is not None:
            log.info("plugin %s: stopping process %s for the changed environment", self.id, ended.pid)
            self._end(ended)

    def restart_when_idle(self) -> None:
        """Stop the process once idle, so the next request starts it with the current environment.

        A run in progress is not interrupted, nor is one that arrives while the process is being
        stopped. One that starts later gets a new process even while the old one still answers a health
        or settings check.
        """
        if (wait := self.begin_restart()) is not None:
            wait()

    def begin_restart(self) -> Callable[[], None] | None:
        """`restart_when_idle` without its wait, which may take 5 s: from here on no run gets the old process.

        Returns what stops an idle process and waits for it, to be called later; None when nothing has
        to be stopped now. With several plugins, all can begin before the first wait.
        """
        with self._lock:
            if self._proc is None:
                return None
            if self._pending:
                self._stale = True
                log.info(
                    "plugin %s: process %s will restart for the changed environment after %d open request(s)",
                    self.id,
                    self._proc.pid,
                    len(self._pending),
                )
                return None
            if self._timer is not None:
                self._timer.cancel()
            idle = self._proc
            self._detach()
        log.info("plugin %s: stopping idle process %s for the changed environment", self.id, idle.pid)
        return lambda: self._end(idle)

    def _check(self, call: _Call, reply: Any, during: str) -> dict[str, Any]:
        if reply is _EOF:
            raise self._died(call.proc, during)
        assert isinstance(reply, dict)
        if reply.get("fatal"):
            self._stop(only=call.proc)
            raise PluginUnavailableError(self._explain(f"the plugin failed to load: {reply.get('error')}"))
        return reply

    def _request(self, message: dict[str, Any], timeout: float) -> Any:
        call = self._open(message)
        try:
            while True:
                try:
                    reply = call.replies.get(timeout=timeout)
                except queue.Empty:
                    if not self._run_lock.locked():  # nothing else is using it: the process is stuck
                        self._stop(only=call.proc)
                    raise PluginUnavailableError(
                        f"the plugin process did not reply within {timeout:g} s"
                    ) from None
                reply = self._check(call, reply, f"while answering {message['op']!r}")
                if "event" not in reply:
                    break
        finally:
            self._finish(call)
        if _refuses(message, reply):
            raise self._changed(message, reply)
        if not reply.get("ok"):
            raise RuntimeError(self._explain(f"plugin error: {reply.get('error')}"))
        return reply["value"]

    def _touch(self) -> None:
        self._last_used = time.monotonic()
        if self.manifest.idle_sec > 0:
            self._arm(self.manifest.idle_sec)

    def _arm(self, delay: float) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
            self._timer = threading.Timer(delay, self._unload_if_idle)
            self._timer.daemon = True
            self._timer.start()

    def _unload_if_idle(self) -> None:
        with self._lock:
            if self._pending:
                return  # busy; the last request re-arms the timer
            # The timer can fire a little early as the monotonic clock sees it (about 15 ms
            # resolution on Windows): wait out the rest instead of giving up, or the process
            # would never be unloaded.
            remaining = self.manifest.idle_sec - (time.monotonic() - self._last_used)
            if remaining > 0.001:
                self._arm(remaining + 0.02)
            else:
                self._stop()

    def _stop(self, only: subprocess.Popen[bytes] | None = None) -> None:
        """Stop the process (only if it is still `only`, when given)."""
        with self._lock:
            proc = self._detach(only)
        if proc is not None:
            self._end(proc)

    def _detach(self, only: subprocess.Popen[bytes] | None = None) -> subprocess.Popen[bytes] | None:
        """Take the process away, so that the next request starts a new one; the caller ends it (`_end`).
        None when there is none, or it is no longer `only`. Call with `_lock` held."""
        proc = self._proc
        if proc is None or (only is not None and proc is not only):
            return None
        self._proc = None
        self._stale = False
        self._old[proc] = False
        return proc

    def _end(self, *procs: subprocess.Popen[bytes]) -> None:
        """Tell detached processes to exit and wait for them; one that does not within 5 s is killed.

        What a process started and left behind ends with it, whichever way it ended (`process_tree.py`).

        Two threads can end the same process (`close` while a restart waits for it): the first tells
        it, both wait. It stays in `_old` until it has exited, so `close` can always find it.
        """
        with self._lock:
            tell = [proc for proc in procs if not self._old.get(proc)]
            self._old.update(dict.fromkeys(tell, True))
        for proc in tell:
            try:
                if proc.poll() is None and proc.stdin is not None:
                    proc.stdin.write(b'{"op": "exit"}\n')
                    proc.stdin.flush()
                    proc.stdin.close()
            except (OSError, ValueError):
                proc.kill()
        deadline = time.monotonic() + 5
        for proc in procs:
            try:
                proc.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                log.warning("plugin %s: process %s did not exit within 5 s and is killed", self.id, proc.pid)
                proc.kill()
                proc.wait(timeout=5)
            with self._lock:
                self._old.pop(proc, None)

    def close(self) -> None:
        """Stop every process now; a run in progress fails as "exited during the run".

        That is the current one and any older one a connection change left to finish.

        The plugin starts again on next use (`/plugins/{id}/unload`), registering its credentials
        again. Then stop redacting the manifest's credentials, but only once nothing could still
        print them: decided under the start lock, so no process starts meanwhile, and only when no
        process runs and every output reader of every process started so far has ended.

        A plugin that contradicted its description (`facts`) gets a new start: it is described again on next
        use and counts as external until then.
        """
        if self._refused:
            self._refused, self._outdated = (), True
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
            producers = list(self._producers)
            self._detach()
            procs = list(self._old)
        self._end(*procs)
        deadline = time.monotonic() + 2
        for reader in producers:
            if reader is not threading.current_thread():
                reader.join(timeout=max(0.0, deadline - time.monotonic()))
        with self._lock:
            alive = sum(reader.is_alive() for reader in self._producers)
            if self._proc is not None:
                # Another caller started a process during close: its credentials stay registered.
                log.debug("plugin %s: started again during close; manifest credentials kept", self.id)
                return
            if alive:
                # Something still holds a pipe of an earlier process open (a program that left the
                # plugin's tree): keep redacting rather than log a credential it prints. The values
                # stay registered until the plugin is closed again with no reader left, or the core
                # exits.
                log.warning(
                    "plugin %s: %d output reader(s) still running after close; manifest credentials kept",
                    self.id,
                    alive,
                )
                return
            logs.release_secrets(self._secret_scope)
        log.debug("plugin %s: manifest credentials released", self.id)

    # -------------------------------------------------------------- transport

    def _describe_call(self) -> dict[str, Any]:
        return describe_object(self._request({"op": "describe"}, self.manifest.start_timeout_sec))

    def _health_call(self) -> Health:
        reply = self._request({"op": "health"}, self.manifest.start_timeout_sec)
        try:
            health = wire.health_from_wire(reply)
        except (ValidationError, TypeError, ValueError):
            # Never the validation error's text: it quotes the reply.
            raise RuntimeError("the plugin sent a health reply that is not valid") from None
        if health.status is HealthStatus.OK:
            return health
        return health.model_copy(update={"message": self._explain(health.message)})

    def _validate_call(self, values: dict[str, Any], local_only: PluginFacts | None = None) -> dict[str, Any]:
        request = _held({"op": "validate", "settings": values}, local_only)
        return validate_object(self._request(request, self.manifest.start_timeout_sec))

    def _describe_again(self, refused: dict[str, Any]) -> None:
        """Replace a description that is out of date; without a new one the plugin stays undescribed.

        `refused` are the facts the host did not work with. A plugin that describes itself with them again
        contradicts itself: it counts as external until it is unloaded and described afresh.
        """
        with self._describe_lock:
            self._description = None
            if refused not in self._refused:
                self._refused = (*self._refused, refused)
        try:
            self.describe()
        except Exception as e:  # also a plugin whose own attributes raise: nothing is known of it then
            log.warning("plugin %s cannot be described again (%s)", self.id, logs.describe_error(e))
        if self._description is not None and self.facts() is None:
            log.warning("plugin %s contradicts its own description (treated as external)", self.id)

    def _changed(self, request: dict[str, Any], reply: dict[str, Any]) -> PluginChangedError:
        """The host did not do a local-only request: read the plugin's new description and say why."""
        if reply.get("localOnly") is True:
            log.warning("plugin %s changed since the job was let through as a local one: not run", self.id)
        else:
            log.warning("plugin %s: its host is too old to keep a job local: not run", self.id)
        self._describe_again(request["localOnly"])
        return PluginChangedError(self.id)

    def _run_call(
        self,
        job: Job,
        settings: dict[str, Any],
        progress: Progress,
        local_only: PluginFacts | None = None,
    ) -> Result:
        with self._run_lock:
            request = _held({"op": "run", "job": wire.job_to_wire(job), "settings": settings}, local_only)
            call = self._open(request)
            try:
                cancel_sent = False
                while True:
                    if progress.cancelled and not cancel_sent:
                        with contextlib.suppress(OSError, ValueError):  # a dead process shows up as EOF
                            self._write(call.proc, {"op": "cancel"})
                        cancel_sent = True
                    try:
                        reply = call.replies.get(timeout=0.05)
                    except queue.Empty:
                        continue
                    reply = self._check(call, reply, "during the run")
                    if reply.get("event") == "progress":
                        # Both checked as the reply arrived (`sanitize_reply`).
                        progress.report(float(reply.get("fraction", 0)), str(reply.get("message", "")))
                        continue
                    break
            finally:
                self._finish(call)
        if reply.get("cancelled"):
            raise Cancelled()
        if _refuses(request, reply):
            raise self._changed(request, reply)
        if not reply.get("ok"):
            raise RuntimeError(self._explain(f"plugin error: {reply.get('error')}"))
        try:
            result = wire.result_from_wire(reply["value"])
        except (ValidationError, TypeError, ValueError, KeyError):
            # Never the validation error's text: it quotes the reply.
            raise RuntimeError("plugin error: the plugin sent a result that is not valid") from None
        if result.error is None:
            return result
        return result.model_copy(update={"error": self._explain(result.error)})


_ISSUE_TYPE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}")
_ISSUE_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
ISSUE_KEY_PLACEHOLDER = "<key>"
"""What a validation issue's location shows instead of a segment that is not a plain name (a key
the plugin made up, or one that holds a registered value): see `_issue`."""


def describe_object(value: object) -> dict[str, Any]:
    """A plugin's describe reply value, which must be a JSON object.

    Anything else raises PluginUnavailableError with a fixed message that never quotes it
    (`dict()` would also take a list of pairs, which skipped the diagnostic sanitizing done on
    receipt).
    """
    if not isinstance(value, dict):
        log.warning("plugin describe reply is a %s, not a JSON object", type(value).__name__)
        raise PluginUnavailableError("the plugin sent a description that is not a JSON object")
    return value


def validate_object(value: object) -> dict[str, Any]:
    """A plugin's validate reply value, which must be a JSON object.

    Anything else raises RuntimeError with a fixed message that never quotes it. The object itself,
    settings included, is passed on unchanged.
    """
    if not isinstance(value, dict):
        log.warning("plugin validate reply is a %s, not a JSON object", type(value).__name__)
        raise RuntimeError("plugin error: the plugin sent a validate reply that is not a JSON object")
    return value


def _diagnostic_text(value: object, what: str) -> str | None:
    """One free diagnostic field of a process plugin's reply, made safe: text as
    `logs.retained_text` keeps it, None as it is, anything else (an object, a number) a fixed note
    instead of its content, so no later `str()` or validation error can quote it."""
    if value is None:
        return None
    if isinstance(value, str):
        return logs.retained_text(value)
    return f"(a non-text {what}, not shown)"


def _safe_name(value: object, pattern: re.Pattern[str]) -> str | None:
    """`value` if it is text that matches `pattern` whole and that redaction leaves as it is (no
    registered value, nothing that looks like a credential), else None."""
    if isinstance(value, str) and pattern.fullmatch(value) and logs.redact(value) == value:
        return value
    return None


def _loc_part(part: object) -> int | str:
    """One segment of a validation issue's location: a list index (an int, not a bool) as it is, a
    plain field name (`_ISSUE_KEY`) that redaction leaves as it is, else `ISSUE_KEY_PLACEHOLDER`."""
    if isinstance(part, int) and not isinstance(part, bool):
        return part
    return _safe_name(part, _ISSUE_KEY) or ISSUE_KEY_PLACEHOLDER


def _issue(issue: object) -> dict[str, Any]:
    """A validation issue from a process plugin with only its three safe parts, anything else it
    carried dropped: its message (text, made safe), its location (indices and
    plain field names; any other segment, such as a key the plugin made up, `ISSUE_KEY_PLACEHOLDER`)
    and its type (a bounded identifier such as `custom-v2` that redaction leaves as it is, else
    `value_error`)."""
    if not isinstance(issue, dict):
        return {"loc": [], "message": "(an issue that is not valid, not shown)", "type": "value_error"}
    loc = issue.get("loc")
    return {
        "loc": [_loc_part(p) for p in loc] if isinstance(loc, list) else [],
        "message": _diagnostic_text(issue.get("message"), "message") or "invalid",
        "type": _safe_name(issue.get("type"), _ISSUE_TYPE) or "value_error",
    }


def _fraction(value: object) -> float:
    """A progress fraction from a process plugin: a finite number (not a bool) clamped to 0..1,
    else 0. Checked before any conversion can fail (`float(10**400)` raises OverflowError)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    if isinstance(value, int):
        return 0.0 if value <= 0 else 1.0
    if not math.isfinite(value):
        return 0.0
    return min(max(value, 0.0), 1.0)


def sanitize_reply(message: dict[str, Any]) -> dict[str, Any]:
    """A process plugin's protocol message with its free diagnostic fields made safe.

    Done in the stdout reader as the message arrives, while the plugin's credentials are still
    registered: the `error` of a failed request or a load failure, a progress `message` and
    `fraction` (`_fraction`), and in a reply's value a health `message`, a result's `error` and
    validation issues (`_issue`). Text goes through `logs.retained_text` (lines the redactor
    cannot parse become notes, the rest is redacted); a field of the wrong type is replaced by a
    fixed note, so no later conversion or validation error can quote it.
    Everything else (ids, outputs, data, schemas) is passed on unchanged, to be validated by its
    normal consumer.
    """
    out = dict(message)
    if "error" in out:
        out["error"] = _diagnostic_text(out["error"], "error")
    if out.get("event") == "progress":
        out["message"] = _diagnostic_text(out.get("message"), "message") or ""
        out["fraction"] = _fraction(out.get("fraction"))
    value = out.get("value")
    if isinstance(value, dict):
        value = dict(value)
        for key in ("message", "error"):
            if key in value:
                value[key] = _diagnostic_text(value[key], key)
        if "issues" in value:
            issues = value["issues"]
            value["issues"] = [_issue(i) for i in issues] if isinstance(issues, list) else []
        out["value"] = value
    return out


_MODULE_NAME = re.compile(r"[^\W\d]\w*")


def _looks_like_module(target: str) -> bool:
    spec = target.split(":", 1)[0]
    return not spec.endswith(".py") and "/" not in spec and "\\" not in spec and "." in spec


# ------------------------------------------------------------------ remote HTTP


def _safe_output_path(output_dir: Path, out_root: Path, raw_name: Any, index: int) -> Path:
    cleaned = str(raw_name or f"output{index}").replace("\\", "/")
    name = cleaned.rsplit("/", 1)[-1]
    if not name or name in (".", ".."):
        name = f"output{index}"
    path = (output_dir / name).resolve()
    if path.parent != out_root or not path.is_relative_to(out_root):
        path = (output_dir / f"output{index}").resolve()
    if path.exists():
        path = (output_dir / f"{index}_{path.name}").resolve()
    return path


def _validate_download_path(job_id: str, item: dict[str, Any]) -> str:
    raw_url = item.get("url")
    prefix = f"/jobs/{job_id}/outputs/"
    if raw_url is None:
        index = item.get("index")
        if isinstance(index, int) and not isinstance(index, bool) and index >= 0:
            return f"{prefix}{index}"
        raise RuntimeError("remote plugin output entry is missing download url and index")
    if not isinstance(raw_url, str):
        raise RuntimeError("remote plugin output download url must be a string")
    parsed = urlsplit(raw_url)
    if (
        parsed.scheme
        or parsed.netloc
        or parsed.query
        or parsed.fragment
        or not parsed.path.startswith(prefix)
        or ".." in parsed.path.split("/")
    ):
        raise RuntimeError(f"remote plugin returned an unsafe output download url: {raw_url!r}")
    return parsed.path


def _detail(payload: object) -> object:
    return payload.get("detail") if isinstance(payload, dict) else None


def _detail_code(payload: object) -> str | None:
    """The `code` a remote put in an error's `detail` (`{"detail": {"code": ..., "message": ...}}`)."""
    detail = _detail(payload)
    code = detail.get("code") if isinstance(detail, dict) else None
    return code if isinstance(code, str) else None


def _detail_message(payload: object) -> str | None:
    """An error's message from a remote reply, redacted and shortened (it may echo request text)."""
    detail = _detail(payload)
    if isinstance(detail, dict):
        detail = detail.get("message")
    return logs.cap(logs.redact(detail), 300) if isinstance(detail, str) else None


class RemotePlugin(ExternalPlugin):
    runner = REMOTE
    default_resource = "remote"
    supported_wire_versions: ClassVar[tuple[str, ...]] = wire.REMOTE_WIRE_VERSIONS

    def __init__(
        self,
        manifest: Manifest,
        client: httpx.Client | None = None,
        *,
        transport_factory: Callable[[], httpx.BaseTransport] | None = None,
    ) -> None:
        """A plugin served over HTTP at `manifest.url`.

        `transport_factory` (tests) makes the transport of every client this plugin opens, including
        the short-lived one each workflow write uses.
        """
        super().__init__(manifest)
        self._client = client
        self._transport_factory = transport_factory
        self.url = (manifest.url or "").rstrip("/")
        # Several jobs share one client: it is created under a lock, and `close` only retires
        # it; the last request still using a retired client closes it.
        self._client_lock = threading.Lock()
        self._in_flight = 0
        self._retired: list[httpx.Client] = []

    @property
    def network(self) -> bool:
        """Always True: a job's files go to the server, whatever the plugin says of itself there."""
        return True

    def _acquire(self) -> httpx.Client:
        import httpx  # lazy: a plugin process imports this module and needs only pydantic

        with self._client_lock:
            if self._client is None:
                self._client = httpx.Client(
                    base_url=self.url,
                    timeout=self.manifest.timeout_sec,
                    transport=self._transport_factory() if self._transport_factory else None,
                )
            self._in_flight += 1
            return self._client

    def _release(self) -> None:
        with self._client_lock:
            self._in_flight -= 1
            retired: list[httpx.Client] = []
            if self._in_flight == 0:
                retired, self._retired = self._retired, []
        for client in retired:
            client.close()

    def _headers(self) -> dict[str, str]:
        name = self.manifest.token_env
        if not name:
            return {}
        token = os.environ.get(name)
        if not token:
            raise PluginUnavailableError(f"the environment variable {name} (the plugin's token) is not set")
        logs.register_secret(token)  # before any request: a service may echo it back in an error
        return {"Authorization": f"Bearer {token}"}

    def _read_capped_error(self, response: httpx.Response, limit: int = 4096, shown: int = 300) -> str:
        """The error body, redacted whole before it is shortened to `shown` characters. A body longer
        than `limit` bytes is left out (only its size is said): the cut could split a credential,
        and a fragment is something redaction cannot recognise."""
        buf = bytearray()
        for chunk in response.iter_bytes(1024):
            buf.extend(chunk[: limit + 1 - len(buf)])
            if len(buf) > limit:
                return f"(a body of more than {limit} bytes, not shown)"
        return logs.cap(logs.redact(buf.decode("utf-8", "replace")), shown)

    def _check_status(self, response: httpx.Response) -> None:
        if response.status_code == 401:
            hint = (
                f" (check the environment variable {self.manifest.token_env})"
                if self.manifest.token_env
                else ""
            )
            raise PluginUnavailableError(f"{self.url} rejected the token{hint}")
        if response.status_code >= 400:
            log.warning("remote plugin %s answered HTTP %s", self.id, response.status_code)
            body = self._read_capped_error(response)
            raise RuntimeError(f"remote plugin error {response.status_code}: {body}")

    def _effective_timeout(self, deadline: float | None) -> float:
        if deadline is None:
            return self.manifest.timeout_sec
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(f"remote job timed out after {self.manifest.job_timeout_sec:g} s")
        return min(self.manifest.timeout_sec, remaining)

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        data: Any = None,
        files: Any = None,
        deadline: float | None = None,
        max_response_bytes: int = wire.MAX_CONTROL_RESPONSE_BYTES,
    ) -> Any:
        import httpx  # lazy: a plugin process imports this module and needs only pydantic

        timeout = self._effective_timeout(deadline)
        headers = self._headers()
        client = self._acquire()
        try:
            with client.stream(
                method,
                path,
                json=json_body,
                data=data,
                files=files,
                headers=headers,
                timeout=timeout,
            ) as response:
                self._check_status(response)
                content_length = response.headers.get("content-length")
                if content_length is not None:
                    try:
                        declared = int(content_length)
                    except ValueError:
                        declared = -1
                    if declared > max_response_bytes:
                        raise RuntimeError(f"remote plugin response exceeds {max_response_bytes} bytes")
                buf = bytearray()
                for chunk in response.iter_bytes(wire.STREAM_CHUNK_BYTES):
                    if deadline is not None and time.monotonic() >= deadline:
                        raise RuntimeError(f"remote job timed out after {self.manifest.job_timeout_sec:g} s")
                    buf.extend(chunk)
                    if len(buf) > max_response_bytes:
                        raise RuntimeError(f"remote plugin response exceeds {max_response_bytes} bytes")
        except httpx.ConnectTimeout:
            if deadline is not None and time.monotonic() >= deadline:
                raise RuntimeError(
                    f"remote job timed out after {self.manifest.job_timeout_sec:g} s"
                ) from None
            raise PluginUnavailableError(
                f"cannot reach {self.url}: no connection within {self.manifest.timeout_sec:g} s"
            ) from None
        except httpx.TimeoutException:
            if deadline is not None and time.monotonic() >= deadline:
                raise RuntimeError(
                    f"remote job timed out after {self.manifest.job_timeout_sec:g} s"
                ) from None
            raise PluginUnavailableError(
                f"{self.url} did not answer within {self.manifest.timeout_sec:g} s"
            ) from None
        except httpx.TransportError as e:
            raise PluginUnavailableError(f"cannot reach {self.url}: {e or type(e).__name__}") from None
        finally:
            self._release()
        try:
            return json.loads(buf.decode("utf-8"))
        except RecursionError:
            raise RuntimeError("remote plugin response is nested too deep to read") from None

    def _call(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        deadline: float | None = None,
        max_response_bytes: int = wire.MAX_CONTROL_RESPONSE_BYTES,
    ) -> Any:
        return self._request(
            method,
            path,
            json_body=body,
            deadline=deadline,
            max_response_bytes=max_response_bytes,
        )

    def _describe_call(self) -> dict[str, Any]:
        return describe_object(self._call("GET", "/describe"))

    def _health_call(self) -> Health:
        return wire.health_from_wire(self._call("GET", "/health"))

    def _validate_call(self, values: dict[str, Any], local_only: PluginFacts | None = None) -> dict[str, Any]:
        return validate_object(self._call("POST", "/validate", {"settings": values}))

    def _submit_v1(self, job: Job, settings: dict[str, Any], *, deadline: float | None = None) -> str:
        files: dict[str, str] = {}

        def upload(path: Path) -> Path:
            key = f"f{len(files)}{path.suffix}"
            files[key] = base64.b64encode(path.read_bytes()).decode("ascii")
            return Path(key)

        remote_input = wire.map_input_paths(job.input, upload)
        payload = wire.job_to_wire(job.model_copy(update={"input": remote_input}))
        payload.pop("outputDir")
        reply = self._call(
            "POST",
            "/jobs",
            {"job": payload, "settings": settings, "files": files},
            deadline=deadline,
        )
        return str(reply["jobId"])

    def _submit_v2(self, job: Job, settings: dict[str, Any], *, deadline: float | None = None) -> str:
        uploads: list[tuple[str, Path]] = []

        def collect(path: Path) -> Path:
            key = f"f{len(uploads)}{path.suffix}"
            uploads.append((key, path))
            return Path(key)

        remote_input = wire.map_input_paths(job.input, collect)
        payload = wire.job_to_wire(job.model_copy(update={"input": remote_input}))
        payload.pop("outputDir")
        control = json.dumps({"job": payload, "settings": settings})
        with contextlib.ExitStack() as stack:
            parts: list[tuple[str, tuple[str | None, Any, str]]] = [
                ("payload", (None, control, "application/json")),
                *(
                    ("files", (key, stack.enter_context(path.open("rb")), "application/octet-stream"))
                    for key, path in uploads
                ),
            ]
            reply = self._request("POST", "/jobs", files=parts, deadline=deadline)
        return str(reply["jobId"])

    def _run_call(
        self,
        job: Job,
        settings: dict[str, Any],
        progress: Progress,
        local_only: PluginFacts | None = None,  # never given: a remote plugin is never a local one
    ) -> Result:
        # Scope the default job timeout to wire v2 so wire v1 behaviour stays unchanged.
        deadline = (
            time.monotonic() + self.manifest.job_timeout_sec
            if self._wire_version == wire.WIRE_VERSION_V2 and self.manifest.job_timeout_sec is not None
            else None
        )
        if self._wire_version == wire.WIRE_VERSION_V2:
            job_id = self._submit_v2(job, settings, deadline=deadline)
            status_cap = wire.MAX_CONTROL_RESPONSE_BYTES
        else:
            job_id = self._submit_v1(job, settings, deadline=deadline)
            status_cap = 4 * -(-self.manifest.max_job_bytes // 3) + wire.MAX_CONTROL_RESPONSE_BYTES
        cancel_sent = False
        try:
            while True:
                if deadline is not None and time.monotonic() >= deadline:
                    if not cancel_sent:
                        with contextlib.suppress(PluginUnavailableError, RuntimeError):
                            self._call("POST", f"/jobs/{job_id}/cancel")
                    raise RuntimeError(f"remote job timed out after {self.manifest.job_timeout_sec:g} s")
                status = self._call(
                    "GET",
                    f"/jobs/{job_id}",
                    deadline=deadline,
                    max_response_bytes=status_cap,
                )
                state = status.get("state")
                if state == "running":
                    progress.report(float(status.get("progress") or 0), str(status.get("message") or ""))
                    if progress.cancelled and not cancel_sent:
                        self._call("POST", f"/jobs/{job_id}/cancel", deadline=deadline)
                        cancel_sent = True
                    sleep_for = self.manifest.poll_sec
                    if deadline is not None:
                        sleep_for = min(sleep_for, max(0.0, deadline - time.monotonic()))
                    if sleep_for > 0:
                        time.sleep(sleep_for)
                    continue
                if state == "cancelled":
                    raise Cancelled()
                if state == "failed":
                    packed_err = status.get("result")
                    if isinstance(packed_err, dict) and packed_err.get("ok") is False:
                        return Result.failure(
                            str(status.get("error") or packed_err.get("error") or "plugin failure"),
                            seed=packed_err.get("seed"),
                            model=packed_err.get("model"),
                        )
                    raise RuntimeError(f"remote plugin failed: {status.get('error')}")
                if state != "succeeded":
                    raise RuntimeError(f"remote plugin reported an unknown state {state!r}")
                if self._wire_version == wire.WIRE_VERSION_V2:
                    return self._download_outputs(
                        job_id, status.get("result") or {}, job.output_dir, deadline=deadline
                    )
                return self._unpack(status.get("result") or {}, job.output_dir)
        finally:
            with contextlib.suppress(PluginUnavailableError, RuntimeError):
                self._call("DELETE", f"/jobs/{job_id}")

    def _download_one(
        self,
        download_url: str,
        final_path: Path,
        output_dir: Path,
        *,
        remaining_job_bytes: int,
        deadline: float | None,
    ) -> int:
        import httpx  # lazy: a plugin process imports this module and needs only pydantic

        max_file = self.manifest.max_file_bytes
        timeout = self._effective_timeout(deadline)
        headers = self._headers()
        client = self._acquire()
        part_path = output_dir / f".{uuid.uuid4().hex}.part"
        written = 0
        try:
            with client.stream("GET", download_url, headers=headers, timeout=timeout) as response:
                self._check_status(response)
                content_length = response.headers.get("content-length")
                if content_length is not None:
                    try:
                        declared = int(content_length)
                    except ValueError:
                        declared = -1
                    if declared > max_file:
                        raise RuntimeError(f"remote output {final_path.name!r} exceeds {max_file} bytes")
                    if declared > remaining_job_bytes:
                        raise RuntimeError(f"remote job outputs exceed {self.manifest.max_job_bytes} bytes")
                with part_path.open("wb") as out_fp:
                    for chunk in response.iter_bytes(wire.STREAM_CHUNK_BYTES):
                        if deadline is not None and time.monotonic() >= deadline:
                            raise RuntimeError(
                                f"remote job timed out after {self.manifest.job_timeout_sec:g} s"
                            )
                        written += len(chunk)
                        if written > max_file:
                            raise RuntimeError(f"remote output {final_path.name!r} exceeds {max_file} bytes")
                        if written > remaining_job_bytes:
                            raise RuntimeError(
                                f"remote job outputs exceed {self.manifest.max_job_bytes} bytes"
                            )
                        out_fp.write(chunk)
            replace_file(part_path, final_path)
            return written
        except httpx.ConnectTimeout:
            part_path.unlink(missing_ok=True)
            if deadline is not None and time.monotonic() >= deadline:
                raise RuntimeError(
                    f"remote job timed out after {self.manifest.job_timeout_sec:g} s"
                ) from None
            raise PluginUnavailableError(
                f"cannot reach {self.url}: no connection within {self.manifest.timeout_sec:g} s"
            ) from None
        except httpx.TimeoutException:
            part_path.unlink(missing_ok=True)
            if deadline is not None and time.monotonic() >= deadline:
                raise RuntimeError(
                    f"remote job timed out after {self.manifest.job_timeout_sec:g} s"
                ) from None
            raise PluginUnavailableError(
                f"{self.url} did not answer within {self.manifest.timeout_sec:g} s"
            ) from None
        except httpx.TransportError as e:
            part_path.unlink(missing_ok=True)
            raise PluginUnavailableError(f"cannot reach {self.url}: {e or type(e).__name__}") from None
        except BaseException:
            part_path.unlink(missing_ok=True)
            raise
        finally:
            self._release()

    def _download_outputs(
        self,
        job_id: str,
        packed: dict[str, Any],
        output_dir: Path,
        *,
        deadline: float | None = None,
    ) -> Result:
        out_root = output_dir.resolve()
        outputs: list[Path] = []
        total_bytes = 0
        try:
            for i, item in enumerate(packed.pop("files", None) or []):
                if not isinstance(item, dict):
                    raise RuntimeError("remote plugin returned a malformed output entry")
                download_url = _validate_download_path(job_id, item)
                path = _safe_output_path(output_dir, out_root, item.get("name"), i)
                written = self._download_one(
                    download_url,
                    path,
                    output_dir,
                    remaining_job_bytes=self.manifest.max_job_bytes - total_bytes,
                    deadline=deadline,
                )
                total_bytes += written
                outputs.append(path)
        except BaseException:
            for path in outputs:
                path.unlink(missing_ok=True)
            raise
        packed["outputs"] = outputs
        try:
            return Result.model_validate(packed)
        except ValidationError as e:
            for path in outputs:
                path.unlink(missing_ok=True)
            raise RuntimeError(f"remote plugin returned a bad result: {e}") from None

    def _unpack(self, packed: dict[str, Any], output_dir: Path) -> Result:
        out_root = output_dir.resolve()
        outputs: list[Path] = []
        total_bytes = 0
        try:
            for i, item in enumerate(packed.pop("files", None) or []):
                path = _safe_output_path(output_dir, out_root, item.get("name"), i)
                raw = base64.b64decode(item["base64"])
                if len(raw) > self.manifest.max_file_bytes:
                    raise RuntimeError(
                        f"remote output {path.name!r} exceeds {self.manifest.max_file_bytes} bytes"
                    )
                total_bytes += len(raw)
                if total_bytes > self.manifest.max_job_bytes:
                    raise RuntimeError(f"remote job outputs exceed {self.manifest.max_job_bytes} bytes")
                path.write_bytes(raw)
                outputs.append(path)
        except BaseException:
            for path in outputs:
                path.unlink(missing_ok=True)
            raise
        packed["outputs"] = outputs
        try:
            return Result.model_validate(packed)
        except ValidationError as e:
            for path in outputs:
                path.unlink(missing_ok=True)
            raise RuntimeError(f"remote plugin returned a bad result: {e}") from None

    def close(self) -> None:
        """Drop the client; requests in flight finish on it and the last one closes it."""
        with self._client_lock:
            client, self._client = self._client, None
            if client is None:
                return
            if self._in_flight:
                self._retired.append(client)
                return
        client.close()

    # -------------------------------------------------------------- workflow editing over wire

    def supports_workflow_edit(self) -> bool:
        if self._description is None:
            self.try_describe()
        return WIRE_CAPABILITY_WORKFLOW_EDIT in self.wire_capabilities

    def _require_workflow_edit(self) -> None:
        self.describe()
        if WIRE_CAPABILITY_WORKFLOW_EDIT not in self.wire_capabilities:
            raise WorkflowEditError(
                f"remote plugin {self.id!r} does not advertise {WIRE_CAPABILITY_WORKFLOW_EDIT!r}"
            )

    def _workflow_call(self, method: str, path: str, body: Any = None) -> Any:
        self._require_workflow_edit()
        try:
            return self._call(method, path, body)
        except RuntimeError as e:
            raise WorkflowEditError(str(e)) from None

    def _refresh_description(self) -> None:
        with self._describe_lock:
            self._description = None
        self.describe()

    def read_workflow_pack(self, project_folder: Path | None = None) -> WorkflowPackRead:
        return WorkflowPackRead.model_validate(self._workflow_call("GET", "/workflow"))

    def list_workflow_nodes(
        self,
        *,
        query: str = "",
        category: str = "",
        input_type: str = "",
        output_type: str = "",
        tiers: Sequence[str] | None = None,
        offset: int = 0,
        limit: int = 20,
        include_choices_for: Sequence[str] = (),
    ) -> WorkflowNodeSearchResult:
        payload: dict[str, Any] = {
            "query": query,
            "category": category,
            "inputType": input_type,
            "outputType": output_type,
            "offset": offset,
            "limit": limit,
            "includeChoicesFor": list(include_choices_for),
        }
        if tiers is not None:
            payload["tiers"] = list(tiers)
        return WorkflowNodeSearchResult.model_validate(
            self._workflow_call("POST", "/workflow/nodes", payload)
        )

    def validate_workflow_edit(
        self,
        *,
        workflow: dict[str, Any] | None = None,
        mapping: dict[str, Any] | None = None,
        ops: Sequence[dict[str, Any]] | None = None,
        new_pack: bool = False,
    ) -> WorkflowValidationResult:
        payload: dict[str, Any] = {"newPack": new_pack}
        if workflow is not None:
            payload["workflow"] = workflow
        if mapping is not None:
            payload["mapping"] = mapping
        if ops is not None:
            payload["ops"] = list(ops)
        return WorkflowValidationResult.model_validate(
            self._workflow_call("POST", "/workflow/validate", payload)
        )

    # -------------------------------------------------------------- conditional writes

    def supports_conditional_workflow_write(self) -> bool:
        """Whether the remote compares, keys and resolves writes (its conditional-write capability).

        Negotiated from `GET /describe`; a remote without it keeps its pack readable and its jobs running,
        and the core refuses to edit it before anything is sent.
        """
        if self._description is None:
            self.try_describe()
        caps = self.wire_capabilities
        return WIRE_CAPABILITY_WORKFLOW_EDIT in caps and WIRE_CAPABILITY_WORKFLOW_CONDITIONAL_WRITE in caps

    def workflow_target(self) -> str | None:
        """The remote store the pack lives in: this plugin's base URL without credentials or query.

        It keys the core's recovery journal, which holds no secrets.
        """
        parts = urlsplit(self.url)
        host = parts.hostname or ""
        netloc = f"{host}:{parts.port}" if parts.port else host
        return f"{parts.scheme}://{netloc}{parts.path}"

    def _budgeted_call(self, path: str, body: dict[str, Any], *, what: str) -> Any:
        """POST one mutating workflow call within `WORKFLOW_WRITE_BUDGET_SEC` on its own client.

        Connection, transfer and parsing share the budget. The client is closed when the call ends, so
        a timed-out request cannot keep writing through this process. Outcomes:

        - a connection that was never made, or 401 from the remote's token check: nothing was sent to
          the pack, so `PluginUnavailableError` (a confirmed refusal);
        - 400, or 409 with a JSON `code` the remote sets before it writes: `WorkflowEditError` or
          `WorkflowBaseChangedError` (confirmed refusals);
        - anything else once the request may have been sent (timeout, lost or malformed reply, another
          status, the budget running out): `WorkflowOutcomeUnknownError`.
        """
        import httpx  # lazy: a plugin process imports this module and needs only pydantic

        headers = self._headers()
        deadline = time.monotonic() + WORKFLOW_WRITE_BUDGET_SEC

        def remaining() -> float:
            left = deadline - time.monotonic()
            if left <= 0:
                raise WorkflowOutcomeUnknownError(
                    f"{what} on {self.id!r} took longer than {WORKFLOW_WRITE_BUDGET_SEC:g} s; "
                    "its outcome is unknown"
                )
            return left

        client = httpx.Client(
            base_url=self.url,
            timeout=httpx.Timeout(WORKFLOW_WRITE_BUDGET_SEC),
            transport=self._transport_factory() if self._transport_factory else None,
        )
        # The wall-clock fence: at the deadline the transport is closed under the request, whatever
        # phase it is in, so nothing of this call is still writing once the budget is spent.
        fence = threading.Timer(WORKFLOW_WRITE_BUDGET_SEC, client.close)
        fence.daemon = True
        fence.start()
        try:
            try:
                with client.stream(
                    "POST", path, json=body, headers=headers, timeout=httpx.Timeout(remaining())
                ) as response:
                    status_code = response.status_code
                    buf = bytearray()
                    for chunk in response.iter_bytes(wire.STREAM_CHUNK_BYTES):
                        remaining()
                        buf.extend(chunk)
                        if len(buf) > wire.MAX_CONTROL_RESPONSE_BYTES:
                            raise WorkflowOutcomeUnknownError(
                                f"{what} on {self.id!r}: the reply is too large"
                            )
            except (httpx.ConnectError, httpx.ConnectTimeout):
                log.warning("remote plugin %s: %s not sent (no connection)", self.id, what)
                raise PluginUnavailableError(f"cannot reach {self.url}; nothing was changed") from None
            except WorkflowOutcomeUnknownError:
                raise
            except (httpx.HTTPError, OSError, RuntimeError) as e:
                # Includes the fence closing the transport under a request that was already sent.
                log.warning("remote plugin %s: %s outcome unknown (%s)", self.id, what, type(e).__name__)
                raise WorkflowOutcomeUnknownError(
                    f"{what} on {self.id!r} was sent but no complete reply came back; its outcome is unknown"
                ) from None
            remaining()
            if status_code == 401:
                raise PluginUnavailableError(f"{self.url} rejected the token; nothing was changed")
            try:
                payload = json.loads(buf.decode("utf-8")) if buf else None
            except ValueError:
                payload = None
            if status_code == 400:
                raise WorkflowEditError(_detail_message(payload) or f"{what} refused by {self.id!r}")
            if status_code == 409:
                code = _detail_code(payload)
                message = _detail_message(payload) or f"{what} refused by {self.id!r}"
                if code == "base_changed":
                    raise WorkflowBaseChangedError(message)
                if code in ("operation_fenced", "operation_key_reused"):
                    raise WorkflowEditError(message)
            if status_code != 200 or payload is None:
                log.warning("remote plugin %s: %s answered %s; outcome unknown", self.id, what, status_code)
                raise WorkflowOutcomeUnknownError(
                    f"{what} on {self.id!r} got an unexpected reply (HTTP {status_code}); "
                    "its outcome is unknown"
                )
            return payload
        finally:
            fence.cancel()
            client.close()

    def _write(self, path: str, body: dict[str, Any], *, what: str) -> WorkflowWriteResult:
        self._require_workflow_edit()
        payload = self._budgeted_call(path, body, what=what)
        try:
            result = WorkflowWriteResult.model_validate(payload)
        except ValidationError:
            log.warning("remote plugin %s: %s answered a malformed result; outcome unknown", self.id, what)
            raise WorkflowOutcomeUnknownError(
                f"{what} on {self.id!r} answered a malformed result; its outcome is unknown"
            ) from None
        with contextlib.suppress(Exception):  # the write is done; a failed describe is retried later
            self._refresh_description()
        return result

    @staticmethod
    def _conditions(expected: WorkflowBase | None, operation_key: str | None) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        if expected is not None:
            fields["expected"] = expected.model_dump(mode="json", by_alias=True)
        if operation_key is not None:
            fields["operationKey"] = operation_key
        return fields

    def apply_workflow_edit(
        self,
        project_folder: Path | None,
        workflow: dict[str, Any],
        mapping: dict[str, Any],
        *,
        diff: dict[str, Any] | None = None,
        note: str = "",
        expected: WorkflowBase | None = None,
        operation_key: str | None = None,
    ) -> WorkflowWriteResult:
        """Write an edit to the remote pack (compared with `expected` there, under its lock)."""
        body = {"workflow": workflow, "mapping": mapping, "diff": diff, "note": note}
        return self._write("/workflow/apply", body | self._conditions(expected, operation_key), what="apply")

    def create_workflow_pack(
        self,
        project_folder: Path | None,
        pack_id: str,
        role: str,
        workflow: dict[str, Any],
        mapping: dict[str, Any],
        *,
        base_plugin_id: str | None = None,
        diff: dict[str, Any] | None = None,
        note: str = "",
        expected: WorkflowBase | None = None,
        operation_key: str | None = None,
    ) -> WorkflowWriteResult:
        """Create a new pack on the remote (refused there when the id is already taken)."""
        body = {
            "packId": pack_id,
            "role": role,
            "workflow": workflow,
            "mapping": mapping,
            "basePluginId": base_plugin_id,
            "diff": diff,
            "note": note,
        }
        return self._write(
            "/workflow/create", body | self._conditions(expected, operation_key), what="create"
        )

    def revert_workflow_pack(
        self,
        project_folder: Path | None,
        revision_id: str | None = None,
        *,
        expected: WorkflowBase | None = None,
        operation_key: str | None = None,
    ) -> WorkflowWriteResult:
        """Revert the remote pack to a revision, or to its base (compared with `expected` there)."""
        body = {"revisionId": revision_id} | self._conditions(expected, operation_key)
        return self._write("/workflow/revert", body, what="revert")

    def resolve_workflow_operation(self, operation_key: str) -> WorkflowOperationOutcome:
        """Ask the remote what became of a keyed write, within the write budget.

        The answer is authoritative: `committed` with the write's result, or `not_applied`, after which
        the remote refuses that key for good. Raises `WorkflowOutcomeUnknownError` when it cannot be
        asked (the outcome is still unknown).
        """
        self._require_workflow_edit()
        try:
            payload = self._budgeted_call(
                f"/workflow/operations/{operation_key}/resolve", {}, what="outcome lookup"
            )
            return WorkflowOperationOutcome.model_validate(payload)
        except (PluginUnavailableError, WorkflowEditError, ValidationError) as e:
            log.warning("remote plugin %s: outcome lookup failed (%s)", self.id, type(e).__name__)
            raise WorkflowOutcomeUnknownError(
                f"{self.id!r} could not say what became of an earlier write; try again later"
            ) from None

    def check_workflow_safety(self) -> WorkflowSafetyReport:
        return WorkflowSafetyReport.model_validate(self._workflow_call("GET", "/workflow/safety"))
