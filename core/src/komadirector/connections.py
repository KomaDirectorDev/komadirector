"""Connections: what plugins need to reach a service, set in the app instead of the environment.

Plugins read their connection details and secrets from environment variables (plugins need no change
for this module). The app's settings dialog sets them instead, in two parts:

- Non-secret values (the ComfyUI URL and workflow-pack folder, the custom ACP agent command) are saved
  in `connections.json` in the app config folder (`config_dir()`), written atomically like
  `settings.json`. They are not app-settings values, which travel freely to the UI.
- Secrets (`SECRET_NAMES`) are never stored by the core. The shell keeps them in the OS credential
  store and hands them over in memory (`PUT /runtime/env`) at start and on change. Nothing returns a
  secret value; the API reports only whether one is set and where it comes from.

Both are applied to the core's own environment, so every plugin (in-process, or a process plugin that
copies the environment when it starts) reads them there. A real environment variable that was set
when the core started wins over both and is never changed: scripts and CI keep working, and the UI
shows such a field as locked (`source: "env"`).

The agent processes the core or a plugin starts (the assistant's agent, ACP prompt plugins) get the
user's environment minus `SECRET_ENV`: the core's own tokens and every secret name here. A process
plugin gets the same, plus the secrets its manifest lists in `secretEnv` (`plugin_environment`).
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from enum import StrEnum
from pathlib import Path
from typing import Literal, NamedTuple
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from . import logs
from .fileio import REPLACE_RETRY_SECONDS, replace_file, retry_refused
from .project.errors import ProjectError, ProjectWriteError
from .settings import config_dir

log = logging.getLogger(__name__)

CONNECTIONS_FILE = "connections.json"
CONNECTIONS_VERSION = 1

GEMINI_API_KEY = "GEMINI_API_KEY"
COMFYUI_TOKEN = "KOMADIRECTOR_COMFYUI_TOKEN"
SECRET_NAMES: tuple[str, ...] = (GEMINI_API_KEY, COMFYUI_TOKEN)
"""The secrets the shell may hand over (`PUT /runtime/env`). Never written, logged or returned."""

CORE_TOKENS: tuple[str, ...] = ("KOMADIRECTOR_TOKEN", "KOMADIRECTOR_ASSISTANT_TOKEN")
"""The core's own API tokens (the main one is removed from the environment at start anyway)."""

SECRET_ENV: tuple[str, ...] = (*CORE_TOKENS, *SECRET_NAMES)
"""Names an agent's child environment never gets (`without_secrets`); shared with the ACP plugins."""

ValueField = Literal["comfyui_url", "comfyui_packs_dir", "acp_agent_command"]
VALUE_ENV: dict[ValueField, str] = {
    "comfyui_url": "KOMADIRECTOR_COMFYUI_URL",
    "comfyui_packs_dir": "KOMADIRECTOR_COMFYUI_PACKS_DIR",
    "acp_agent_command": "KOMADIRECTOR_ACP_AGENT_COMMAND",
}
"""Each non-secret value and the environment variable plugins read it from."""

SECRET_ADDRESS: dict[str, ValueField] = {COMFYUI_TOKEN: "comfyui_url"}
"""Secrets that go to an address the user can set. While connections.json cannot be read that address is
unknown, and the plugin would send the secret to its default one (`_wanted`)."""

MANAGED_ENV: tuple[str, ...] = (*VALUE_ENV.values(), *SECRET_NAMES)
MAX_VALUE_CHARS = 4096


class ConnectionsError(ProjectError):
    """A connections request was invalid (bad URL, missing folder, unknown secret name, ...)."""


class Source(StrEnum):
    ENV = "env"
    """A real environment variable set when the core started; it wins and the field is locked."""
    STORED = "stored"
    """Saved in connections.json, or (a secret) handed over by the shell."""
    NONE = "none"


def without_secrets(env: Mapping[str, str]) -> dict[str, str]:
    """`env` minus `SECRET_ENV` (compared case-insensitively, as Windows does)."""
    secret = {n.upper() for n in SECRET_ENV}
    return {k: v for k, v in env.items() if k.upper() not in secret}


class PluginEnvironment(NamedTuple):
    """What a process plugin takes over from the core's environment (`plugin_environment`)."""

    env: dict[str, str]
    """The variables it gets."""
    passed: list[str]
    """Names of the managed secrets that are set and among them."""
    withheld: list[str]
    """Names of the managed secrets that are set and left out."""


def plugin_environment(
    env: Mapping[str, str], listed: Iterable[str], *, case_insensitive: bool
) -> PluginEnvironment:
    """The part of `env` a process plugin gets: everything but the secrets it does not list.

    A secret is known by its name, wherever its value comes from. The core's own tokens are never
    passed, also when they are listed.

    Args:
        env: The core's environment.
        listed: The names in the manifest's `secretEnv`.
        case_insensitive: Match listed names without case (Windows).

    Returns:
        The variables, and the names of the secrets passed and withheld.
    """

    def key(name: str) -> str:
        return name.upper() if case_insensitive else name

    allowed = {key(n) for n in listed}
    found = PluginEnvironment(without_secrets(env), [], [])
    for name, value in env.items():
        if name.upper() not in SECRET_NAMES or not value:
            continue
        if key(name) in allowed:
            found.env[name] = value
            found.passed.append(name)
        else:
            found.withheld.append(name)
    return found


class Connections(BaseModel):
    """connections.json. Holds no secrets."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    version: int = CONNECTIONS_VERSION
    comfyui_url: str | None = None
    comfyui_packs_dir: str | None = None
    acp_agent_command: str | None = None


# ------------------------------------------------------------------ validation


def check_value(field: ValueField, value: str | None) -> str | None:
    """The value to store (stripped), or None for empty. Raises ConnectionsError when invalid."""
    if value is None or not value.strip():
        return None
    value = value.strip()
    if len(value) > MAX_VALUE_CHARS or "\x00" in value:
        raise ConnectionsError(f"{to_camel(field)} is too long or contains a NUL character")
    if field == "comfyui_url":
        _check_url(value)
    elif field == "comfyui_packs_dir":
        if not Path(value).is_absolute() or not Path(value).is_dir():
            raise ConnectionsError("comfyuiPacksDir must be an existing folder (an absolute path)")
    else:
        _check_command(value)
    return value


def _check_url(value: str) -> None:
    try:
        parts = urlsplit(value)
        parts.port  # noqa: B018 - raises ValueError on a bad port
    except ValueError:
        raise ConnectionsError("comfyuiUrl is not a valid URL") from None
    if parts.scheme not in ("http", "https") or not parts.hostname or any(c.isspace() for c in value):
        raise ConnectionsError("comfyuiUrl must be an http:// or https:// URL with a host")


def _check_command(value: str) -> None:
    """A JSON array of non-empty strings, or one shell-style line (what `prompt.acp-custom` accepts)."""
    if value.startswith("["):
        try:
            parsed = json.loads(value)
        except ValueError:
            raise ConnectionsError("acpAgentCommand is not a valid JSON array") from None
        if not parsed or not all(isinstance(p, str) and p for p in parsed):
            raise ConnectionsError("acpAgentCommand must be a JSON array of non-empty strings")
        return
    if "\n" in value or "\r" in value:
        raise ConnectionsError("acpAgentCommand must be one line")
    try:
        parts = shlex.split(value, posix=sys.platform != "win32")
    except ValueError as e:
        raise ConnectionsError(f"acpAgentCommand is not a valid command line: {e}") from None
    if not parts:
        raise ConnectionsError("acpAgentCommand is empty")


def check_secret(name: str, value: object) -> str | None:
    """The secret to apply, or None to remove it. The message never contains the value."""
    if name not in SECRET_NAMES:
        raise ConnectionsError(f"unknown secret name {name[:64]!r}; known: {', '.join(SECRET_NAMES)}")
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConnectionsError(f"the value of {name} must be a string or null")
    value = value.strip()
    if len(value) > MAX_VALUE_CHARS or any(c in value for c in "\x00\r\n"):
        raise ConnectionsError(f"the value of {name} is too long or contains a control character")
    return value or None


# ------------------------------------------------------------------ the store

_applied: dict[str, str] = {}
"""What this process put into os.environ, so a value the core set is never mistaken for a real one."""
_applied_lock = threading.Lock()


class ConnectionsStore:
    """Loads and atomically saves connections.json, holds handed-over secrets, applies both to os.environ.

    Create it when the core starts: the real environment variables present then are the ones that
    win (`locked`). Thread-safe.

    A connections.json that cannot be read is not a broken one: it is never moved or written over,
    nothing is stored in its place, and a change is refused. Its values count as soon as `refresh` or a
    change can read it; `on_late_values` is then called with the changed environment names, with no lock of
    the store held. A broken file that cannot be moved aside is treated the same way. Until then a secret
    in `SECRET_ADDRESS` is held back from the environment, unless a real variable gives its address.
    """

    def __init__(self, folder: Path | None = None, *, wait: float = REPLACE_RETRY_SECONDS) -> None:
        """Load the values and apply them to the environment.

        Args:
            folder: Where connections.json is; `config_dir()` when None.
            wait: How long in seconds a refused read is tried again, now and before a change.
        """
        self.folder = Path(folder) if folder else config_dir()
        self.path = self.folder / CONNECTIONS_FILE
        self._lock = threading.Lock()
        with _applied_lock:
            self.locked = frozenset(
                n for n in MANAGED_ENV if os.environ.get(n) and _applied.get(n) != os.environ.get(n)
            )
        self._wait = wait
        self._connections = Connections()
        self._in_step = False
        """Whether `_connections` is what the file says (set under `_lock`; never unset)."""
        self.on_late_values: Callable[[list[str]], None] = lambda names: None
        """Set by the core, to restart plugins and tell clients (class comment)."""
        try:
            self._take_file(wait)
        except OSError as e:
            log.warning(
                "connections cannot be read or moved aside for now (%s): none are used until that works",
                type(e).__name__,
            )
        self._secrets: dict[str, str] = {}
        with self._lock:
            self._apply(MANAGED_ENV)

    # -------------------------------------------------------------- load / save

    def _take_file(self, wait: float) -> None:
        """Take the file's values: none when it is missing, or broken and moved aside.

        Raises:
            OSError: It can neither be read nor, when broken, moved aside; nothing changed.
        """
        try:
            raw = retry_refused(time.monotonic() + wait, self.path.read_bytes)
        except (FileNotFoundError, NotADirectoryError):
            found = Connections()
        else:
            try:
                data = json.loads(raw.decode("utf-8"))
                if not isinstance(data, dict) or data.get("version") != CONNECTIONS_VERSION:
                    raise ValueError("unsupported connections version")
                found = Connections.model_validate(data)
            except ValueError:  # UnicodeDecodeError, JSONDecodeError and ValidationError are ValueErrors
                backup = self.path.with_name(f"{CONNECTIONS_FILE}.bad-{int(time.time())}")
                retry_refused(time.monotonic() + wait, lambda: os.replace(self.path, backup))
                log.warning("connections were unreadable (broken file): moved to %s", backup.name)
                found = Connections()
        self._connections = found
        self._in_step = True

    def _take_late(self, wait: float) -> list[str]:
        """`_take_file` after the start (under `_lock`); returns the environment names that changed."""
        self._take_file(wait)
        log.info("connections could be read after the start: their values are in use")
        return self._apply([*VALUE_ENV.values(), *SECRET_ADDRESS])  # each address before its secret

    def _save(self, connections: Connections) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        text = json.dumps(connections.model_dump(mode="json", by_alias=True), ensure_ascii=False, indent=2)
        fd, tmp = tempfile.mkstemp(prefix=".connections.", suffix=".tmp", dir=self.folder)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(text + "\n")
                f.flush()
                os.fsync(f.fileno())
            replace_file(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        self._connections = connections

    # -------------------------------------------------------------- environment

    def _wanted(self, name: str) -> str | None:
        for field, env in VALUE_ENV.items():
            if env == name:
                value: str | None = getattr(self._connections, field)
                return value
        address = SECRET_ADDRESS.get(name)
        if address is not None and not self._in_step and VALUE_ENV[address] not in self.locked:
            return None
        return self._secrets.get(name)

    def _apply(self, names: tuple[str, ...] | list[str] | set[str]) -> list[str]:
        """Puts the wanted values of `names` into os.environ (locked names are left alone).

        Returns the names whose value changed.
        """
        changed: list[str] = []
        with _applied_lock:
            for name in names:
                if name in self.locked:
                    continue
                wanted = self._wanted(name)
                if os.environ.get(name) == wanted:
                    if wanted is None:
                        _applied.pop(name, None)
                    continue
                if wanted is None:
                    os.environ.pop(name, None)
                    _applied.pop(name, None)
                else:
                    os.environ[name] = wanted
                    _applied[name] = wanted
                changed.append(name)
        return changed

    # -------------------------------------------------------------- reading

    def refresh(self) -> None:
        """Take the values of a file that could not be read so far, if it can be by now; never waits."""
        if self._in_step:
            return
        with self._lock:
            if self._in_step:
                return
            try:
                late = self._take_late(0)
            except OSError:
                return
        self.on_late_values(late)

    def get(self) -> Connections:
        with self._lock:
            return self._connections.model_copy()

    def value_source(self, field: ValueField) -> Source:
        if VALUE_ENV[field] in self.locked:
            return Source.ENV
        with self._lock:
            return Source.STORED if getattr(self._connections, field) else Source.NONE

    def secret_source(self, name: str) -> Source:
        if name in self.locked:
            return Source.ENV
        with self._lock:
            return Source.STORED if name in self._secrets else Source.NONE

    # -------------------------------------------------------------- changing

    def update(self, changes: Mapping[ValueField, str | None]) -> list[str]:
        """Validates and saves non-secret values (None or empty clears one). Returns changed env names.

        Raises:
            ConnectionsError: A value is invalid.
            ProjectWriteError: The stored values cannot be read right now; nothing was changed.
        """
        checked: dict[str, str | None] = {
            field: check_value(field, value) for field, value in changes.items()
        }
        late: list[str] | None = None
        try:
            with self._lock:
                if not self._in_step:
                    try:
                        late = self._take_late(self._wait)
                    except OSError as e:
                        log.warning(
                            "a connections change was refused: the file cannot be read or moved aside (%s)",
                            type(e).__name__,
                        )
                        raise ProjectWriteError(
                            "the saved connections cannot be read right now, so nothing was changed; "
                            "try again later"
                        ) from None
                updated = self._connections.model_copy(update=checked)
                if updated != self._connections:
                    self._save(updated)
                return self._apply([VALUE_ENV[f] for f in changes])
        finally:
            if late is not None:  # also when the save failed: the file's values are in use
                self.on_late_values(late)

    def set_secrets(self, values: Mapping[str, object]) -> list[str]:
        """Takes secrets handed over by the shell, in memory only. None removes one.

        All names are checked before anything changes. Returns the names whose effective value changed.
        """
        checked = {name: check_secret(name, value) for name, value in values.items()}
        for value in checked.values():
            logs.register_secret(value)  # before anything can log it
        with self._lock:
            for name, value in checked.items():
                if value is None:
                    self._secrets.pop(name, None)
                else:
                    self._secrets[name] = value
            return self._apply(list(checked))
