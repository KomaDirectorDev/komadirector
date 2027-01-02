"""Names of environment variables that the user of this machine chose in the settings of a step.

A preprocessing step is saved in the project, which may come from someone else, and runs with the settings
it has there. A setting that is or contains an `EnvVarName` decides which secret the plugin reads and sends,
so a value other than the plugin's default is used only after the user saved the step's settings in the app.

The records are in `<config_dir>/key-names.json`, outside any project folder, so a project cannot bring its
own. A record is for one plugin, one setting and one whole value, in every project on this machine. The
value itself is kept as a digest only: it is what the user typed, which may be a key pasted by mistake.

A file that cannot be read right now is not an empty one, as in `trust.py`: nothing counts as saved
meanwhile, and a change is refused.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import threading
import time
from collections import deque
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import fields, is_dataclass
from pathlib import Path
from typing import Any

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, SecretBytes, SecretStr, ValidationError
from pydantic.alias_generators import to_camel, to_snake
from pydantic_core import to_jsonable_python

from ..fileio import REPLACE_RETRY_SECONDS, replace_file, retry_refused
from ..project.errors import ProjectWriteError
from .contract import Plugin
from .describe import (
    _schema_nodes,
    _setting_schemas,
    env_var_settings,
    schema_requires_external,
    settings_schema,
    validate_settings,
)

log = logging.getLogger(__name__)

KEY_NAMES_FILE = "key-names.json"
CHECK_WAIT_SECONDS = 0.5
"""How long a check tries again while the file is refused."""


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True)


def _schema_name(model: type[BaseModel], name: str) -> str:
    """The name a field has in the settings schema."""
    field = model.model_fields[name]
    alias = field.validation_alias if field.validation_alias is not None else field.alias
    if isinstance(alias, AliasChoices):  # the schema lists the first
        alias = alias.choices[0]
    return alias if isinstance(alias, str) else name


def _plain(value: Any) -> Any:
    """A setting's value as JSON, as the plugin reads it.

    Models are read field by field, because a dump may leave a field out or mask it. A set is sorted: the
    order of its texts is another one in each process.
    """
    if isinstance(value, BaseModel):
        model = type(value)
        named = {_schema_name(model, k): getattr(value, k, None) for k in model.model_fields}
        return {k: _plain(v) for k, v in {**(value.model_extra or {}), **named}.items()}
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _plain(getattr(value, f.name, None)) for f in fields(value)}
    if isinstance(value, Mapping):
        return {k if type(k) is str else str(_plain(k)): _plain(v) for k, v in value.items()}
    if isinstance(value, (set, frozenset)):
        return sorted((_plain(v) for v in value), key=_canonical)
    if isinstance(value, (list, tuple, deque)):
        return [_plain(v) for v in value]
    if isinstance(value, (SecretStr, SecretBytes)):  # JSON would have the same stars for every value
        return _plain(value.get_secret_value())
    return to_jsonable_python(value, fallback=lambda other: type(other).__name__)


def _defaults(model: type[BaseModel]) -> dict[str, Any]:
    """The default of each setting that has one, by its name in the settings schema."""
    try:
        return dict(_plain(model()))
    except ValidationError:  # some setting has no default
        found = {}
        for name, field in model.model_fields.items():
            if not field.is_required():
                with suppress(Exception):  # a factory that needs the other settings
                    default = field.get_default(call_default_factory=True, validated_data={})
                    found[_schema_name(model, name)] = _plain(default)
        return found


def _has_text(value: Any) -> bool:
    """Whether a JSON value has any text in it. One without text names nothing."""
    if isinstance(value, dict):
        return bool(value)
    if isinstance(value, list):
        return any(_has_text(item) for item in value)
    return isinstance(value, str) and value != ""


def _one_order(schema: dict[str, Any], name: str, value: Any) -> Any:
    """`value`, sorted when the setting is a set: a plugin elsewhere sends one as a list in any order."""
    if isinstance(value, list) and any(s.get("uniqueItems") is True for s in _setting_schemas(schema, name)):
        return sorted(value, key=_canonical)
    return value


def chosen_key_names(plugin: Plugin, settings: BaseModel) -> dict[str, Any]:
    """The settings that name an environment variable, other than with the plugin's default.

    The default counts as it is written and as the plugin's own validation leaves it.

    Args:
        plugin: The plugin that would run.
        settings: Its validated settings (`validate_settings`): what the plugin would read, whatever
            spelling or other setting the value came from.

    Returns:
        The whole value of each such setting, by its name in the settings schema.
    """
    schema = settings_schema(plugin)
    if not schema_requires_external(schema):  # read whole, and no name anywhere in it
        return {}

    def other_than(defaults: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
        return {
            k: v
            for k, v in values.items()
            if k not in defaults or _canonical(_one_order(schema, k, defaults[k])) != _canonical(v)
        }

    values = {k: _one_order(schema, k, v) for k, v in _plain(settings).items() if _has_text(v)}
    defaults = _defaults(plugin.settings_schema)
    changed = other_than(defaults, {name: values[name] for name in env_var_settings(schema, values)})
    known = {name: defaults[name] for name in changed if name in defaults}
    if known:
        # Only defaults, never a value of the step: the plugin may make a name from any other setting.
        with suppress(ValidationError):
            changed = other_than(_plain(validate_settings(plugin, known)), changed)
    return changed


def _texts(value: Any) -> set[str]:
    """Every text in a JSON value, without the differences `shown_key_names` leaves aside."""
    if isinstance(value, dict):
        return _texts([*value, *value.values()])
    if isinstance(value, list):
        return {text for item in value for text in _texts(item)}
    if not isinstance(value, str):
        return set()
    return {value.strip().lower() if value.isascii() else value}


def shown_key_names(plugin: Plugin, names: Mapping[str, Any], sent: Mapping[str, Any]) -> dict[str, Any]:
    """Those of these settings whose every text the user could see in the form.

    A plugin may make a name from another setting. Saving the form must not allow such a name, since the
    form showed only what the setting itself holds. A text counts as seen when the sent value of this
    setting or the plugin's default has it, the defaults of its parts included. Upper and lower case and
    spaces around it make no difference, so a plugin may bring a name into its own spelling.

    Args:
        plugin: The plugin that would read them.
        names: Settings and their whole values, from `chosen_key_names`.
        sent: The step's settings as the form sent them, before validation.

    Returns:
        The part of `names` that saving the form may allow.
    """
    if not names:
        return {}
    schema = settings_schema(plugin)
    defaults = _defaults(plugin.settings_schema)

    def seen(name: str) -> set[str]:
        texts = _texts([sent.get(name), defaults.get(name)])
        for part in _setting_schemas(schema, name):
            for node in _schema_nodes(schema, part)[0]:
                parts = node.get("properties")
                keys = list(parts) if isinstance(parts, dict) else []
                texts |= _texts([node.get("default"), *keys, *map(to_snake, keys)])
        return texts

    return {name: value for name, value in names.items() if _texts(value) <= seen(name)}


def _digest(plugin_id: str, setting: str, value: Any) -> str:
    return hashlib.sha256(_canonical([plugin_id, setting, value]).encode("utf-8")).hexdigest()


class _KeyName(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="ignore")

    plugin_id: str
    setting: str
    digest: str
    """Of the plugin id, the setting and its value."""


class _KeyNames(BaseModel):
    version: int = 1
    entries: list[_KeyName] = Field(default_factory=list)


class KeyNameStore:
    """Thread-safe atomic store of the key names saved on this machine.

    Args:
        path: The file; None for the one in the app's config folder.
    """

    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        """The file with the records."""
        if self._path is not None:
            return self._path
        from ..settings import config_dir

        return config_dir() / KEY_NAMES_FILE

    def _read(self, wait: float) -> _KeyNames:
        """The records; none when the file is missing or broken. An OSError: still refused after `wait`."""
        try:
            raw = retry_refused(time.monotonic() + wait, self.path.read_bytes)
        except (FileNotFoundError, NotADirectoryError):
            return _KeyNames()
        try:
            return _KeyNames.model_validate_json(raw)
        except ValueError:
            log.warning("the record of saved key names is broken: none counts as saved")
            return _KeyNames()

    def not_saved(self, plugin_id: str, names: Mapping[str, Any]) -> list[str]:
        """Those of these settings that the user did not save with this value; all while it cannot be told.

        Args:
            plugin_id: The plugin that would read them.
            names: Settings and their whole values, from `chosen_key_names`.
        """
        if not names:
            return []
        with self._lock:
            try:
                saved = {e.digest for e in self._read(CHECK_WAIT_SECONDS).entries}
            except OSError as e:
                log.warning("saved key names cannot be read for now (%s): none counts", type(e).__name__)
                return list(names)
        return [name for name, value in names.items() if _digest(plugin_id, name, value) not in saved]

    def save(self, plugin_id: str, names: Mapping[str, Any]) -> None:
        """Record that the user chose these values for a plugin's settings.

        Args:
            plugin_id: The plugin whose settings were saved.
            names: Settings and their whole values, from `chosen_key_names`.

        Raises:
            ProjectWriteError: The records cannot be read or written right now; nothing was changed.
        """
        new = {_digest(plugin_id, name, value): name for name, value in names.items()}
        try:
            with self._lock:
                records = self._read(REPLACE_RETRY_SECONDS)
                for known in records.entries:
                    new.pop(known.digest, None)
                if not new:
                    return
                records.entries += [
                    _KeyName(plugin_id=plugin_id, setting=name, digest=digest) for digest, name in new.items()
                ]
                self._write(records)
        except OSError as e:
            log.warning("key names of %s were not saved (%s)", plugin_id, type(e).__name__)
            raise ProjectWriteError(
                "the record of saved key names cannot be read or written right now, so nothing was changed; "
                "try again later"
            ) from None
        log.info("key names saved for %s: %d setting(s)", plugin_id, len(new))

    def _write(self, records: _KeyNames) -> None:
        path = self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = json.dumps(records.model_dump(mode="json", by_alias=True), indent=2) + "\n"
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(raw.encode("utf-8"))
                f.flush()
                os.fsync(f.fileno())
            replace_file(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
