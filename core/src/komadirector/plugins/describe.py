"""What the UI needs to know about a plugin: its settings form and capabilities.

The settings form is generated from the plugin's pydantic model exported as JSON Schema.
Field names in the schema are the keys the settings object uses; KomaDirector hints live under
`SCHEMA_EXTENSION` (for example `EnvVarName` fields are marked `"env-var"`).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError

from .contract import KNOWN_SCHEMA_EXTENSIONS, SCHEMA_EXTENSION, Plugin, schema_problem

log = logging.getLogger(__name__)

_SCHEMA_MAP_KEYWORDS: frozenset[str] = frozenset(
    {
        "properties",
        "patternProperties",
        "$defs",
        "definitions",
        "dependentSchemas",
        "dependencies",
    }
)
_SCHEMA_SINGLE_KEYWORDS: frozenset[str] = frozenset(
    {
        "items",
        "additionalProperties",
        "additionalItems",
        "contains",
        "not",
        "if",
        "then",
        "else",
        "propertyNames",
        "unevaluatedItems",
        "unevaluatedProperties",
        "contentSchema",
    }
)
_DYNAMIC_REFS = ("$dynamicRef", "$recursiveRef")
_LIST_INDEX = re.compile(r"0|[1-9][0-9]{0,8}")
"""A place in a list as JSON Pointer writes it (RFC 6901), in a length that is always a number here."""
_SCHEMA_LIST_KEYWORDS: frozenset[str] = frozenset({"allOf", "anyOf", "oneOf", "prefixItems"})


def _resolve_local_ref(root: dict[str, Any], ref: Any) -> tuple[bool, dict[str, Any] | None]:
    """Resolve a same-document JSON Pointer (`#` or `#/...`) inside `root`.

    Returns `(True, target_dict)` when the pointer resolves to a JSON Schema object, or
    `(False, None)` when the reference is external, malformed, missing, or not an object. So are two
    forms that other readers may resolve to another place: a percent sign (an escaped or a literal key),
    and a way through an object with an `$id` of its own (pointers in it start there).
    """
    if not isinstance(ref, str) or "%" in ref:
        return False, None
    if ref == "#":
        return True, root
    if not ref.startswith("#/"):
        return False, None
    cur: Any = root
    for raw_token in ref[2:].split("/"):
        token = raw_token.replace("~1", "/").replace("~0", "~")
        if isinstance(cur, dict):
            if cur is not root and isinstance(cur.get("$id"), str):
                return False, None
            if token not in cur:
                return False, None
            cur = cur[token]
        elif isinstance(cur, list):
            if not _LIST_INDEX.fullmatch(token) or int(token) >= len(cur):
                return False, None
            cur = cur[int(token)]
        else:
            return False, None
    if not isinstance(cur, dict):
        return False, None
    return True, cur


def _marks_env_var(node: Mapping[str, Any]) -> bool:
    """Whether a schema object itself is marked as the name of an environment variable."""
    ext = node.get(SCHEMA_EXTENSION)
    return ext == "env-var" or (isinstance(ext, dict) and ext.get("kind") == "env-var")


def _inspect_schema(schema: Any) -> tuple[bool, tuple[str, ...], bool]:
    """Inspect a JSON Schema from schema positions, following local `$ref` pointers.

    Returns:
        Tuple of `(names_secret, unknown_x_keys, malformed_or_unresolved)`.
        Literal data (`default`, `enum`, `examples`, `const`) is not walked unless explicitly
        targeted by a `$ref`. A schema the core cannot use (`schema_problem`) counts as malformed and
        is not walked.
    """
    if schema_problem(schema) is not None:
        return False, (), True
    nodes, unresolved = _schema_nodes(schema)
    unknown = {
        key
        for node in nodes
        for key in node
        if isinstance(key, str) and key.startswith("x-") and key not in KNOWN_SCHEMA_EXTENSIONS
    }
    return any(_marks_env_var(node) for node in nodes), tuple(sorted(unknown)), unresolved


def _schema_nodes(
    schema: dict[str, Any], start: dict[str, Any] | None = None
) -> tuple[list[dict[str, Any]], bool]:
    """Every schema object reachable from `schema`, and whether some `$ref` could not be resolved.

    With `start`, a schema object inside `schema`, only what is reachable from there.

    A dynamic reference, and an `$id` below the root (it moves where references start), count as one that
    could not: nothing here follows them, so what they point to is unknown.
    """
    nodes: list[dict[str, Any]] = []
    unresolved = False
    visited: set[int] = set()
    stack: list[dict[str, Any]] = [schema if start is None else start]

    while stack:
        node = stack.pop()
        node_id = id(node)
        if node_id in visited:
            continue
        visited.add(node_id)
        nodes.append(node)

        if any(key in node for key in _DYNAMIC_REFS) or (node is not schema and "$id" in node):
            unresolved = True
        if "$ref" in node:
            ok, target = _resolve_local_ref(schema, node["$ref"])
            if not ok or target is None:
                unresolved = True
            else:
                stack.append(target)

        for kw in _SCHEMA_MAP_KEYWORDS:
            mapping = node.get(kw)
            if isinstance(mapping, dict):
                for sub in mapping.values():
                    if isinstance(sub, dict):
                        stack.append(sub)
        for kw in _SCHEMA_SINGLE_KEYWORDS:
            sub = node.get(kw)
            if isinstance(sub, dict):
                stack.append(sub)
            elif kw == "items" and isinstance(sub, list):
                for entry in sub:
                    if isinstance(entry, dict):
                        stack.append(entry)
        for kw in _SCHEMA_LIST_KEYWORDS:
            items = node.get(kw)
            if isinstance(items, list):
                for entry in items:
                    if isinstance(entry, dict):
                        stack.append(entry)

    return nodes, unresolved


_SAME_VALUE_KEYWORDS = ("allOf", "anyOf", "oneOf", "if", "then", "else", "dependentSchemas")
"""Keywords whose schemas describe the same value as the schema they are in."""


def _setting_schemas(schema: dict[str, Any], name: str) -> list[dict[str, Any]]:
    """Every schema that describes the setting `name`; none when the settings schema does not list it.

    The root may leave its `properties` to a reference (a recursive model) or to a combination. A pattern
    for names counts for every setting.
    """
    found: list[dict[str, Any]] = []
    listed = False
    visited: set[int] = set()
    stack: list[Any] = [schema]
    while stack:
        node = stack.pop()
        if not isinstance(node, dict) or id(node) in visited:
            continue
        visited.add(id(node))
        properties, patterns = node.get("properties"), node.get("patternProperties")
        if isinstance(properties, dict) and isinstance(properties.get(name), dict):
            listed = True
            found.append(properties[name])
        if isinstance(patterns, dict):
            found += [p for p in patterns.values() if isinstance(p, dict)]
        if "$ref" in node:
            stack.append(_resolve_local_ref(schema, node["$ref"])[1])
        for keyword in _SAME_VALUE_KEYWORDS:
            inner = node.get(keyword)
            if isinstance(inner, list):
                stack += inner
            elif isinstance(inner, dict):
                stack += inner.values() if keyword == "dependentSchemas" else [inner]
    return found if listed else []


def env_var_settings(schema: Any, names: Iterable[str]) -> tuple[str, ...]:
    """The settings that are or contain the name of an environment variable (`EnvVarName`).

    The one definition of that in the core. Such a name decides which secret a plugin reads, so a value
    from a project must not choose it. Whole settings count: a name may be anywhere in a list, a map, a
    union or a nested model. So do settings of which the schema does not tell: one with a reference that
    cannot be followed and, in a schema that has such names or lists no setting at all, one it does not
    list (a plugin may accept a setting by a second name).

    Args:
        schema: A plugin settings JSON Schema value.
        names: Top-level setting names, as in a settings object.

    Returns:
        Those of `names` that are, contain or may contain such a name, in their order.
    """
    if schema_problem(schema) is not None:
        return tuple(names)
    if schema.get("properties") and not schema_requires_external(schema):
        return ()  # no such name anywhere, so a setting it does not list (a second name) has none either

    def may_hold_one(name: str) -> bool:
        for part in (found := _setting_schemas(schema, name)):
            nodes, unresolved = _schema_nodes(schema, part)
            if unresolved or any(_marks_env_var(node) for node in nodes):
                return True
        return not found

    return tuple(name for name in names if may_hold_one(name))


def secret_env_defaults(schema: Any) -> tuple[str, ...]:
    """The environment variables a settings schema's secret settings name by default.

    Args:
        schema: A plugin settings JSON Schema value.

    Returns:
        The sorted default names of the `EnvVarName` fields, optional ones included.
    """
    if not isinstance(schema, dict):
        return ()
    names: set[str] = set()
    for node in _schema_nodes(schema)[0]:
        default = node.get("default")
        if not isinstance(default, str):
            continue
        options = node.get("anyOf")  # an optional field has its mark on one of the alternatives
        forms = [node, *(o for o in options if isinstance(o, dict))] if isinstance(options, list) else [node]
        if any(_marks_env_var(form) for form in forms):
            names.add(default)
    return tuple(sorted(names))


def unknown_schema_extensions(schema: Any) -> tuple[str, ...]:
    """Return sorted unique `x-...` keys in schema position that KomaDirector does not recognize.

    Follows local `$ref` pointers from schema positions with cycle protection. Property names
    under `properties` and unreferenced values inside `default`, `enum`, `examples`, or `const`
    are not in schema position and are ignored.

    Args:
        schema: A plugin settings JSON Schema mapping.

    Returns:
        Sorted tuple of unrecognized `x-...` extension key names.
    """
    _, unknown, _ = _inspect_schema(schema)
    return unknown


def schema_names_secret(schema: Any) -> bool:
    """Return whether a settings schema marks any field as an environment-variable secret.

    Args:
        schema: A plugin settings JSON Schema mapping.

    Returns:
        True when any reachable schema object declares `SCHEMA_EXTENSION` as `"env-var"` or
        `{"kind": "env-var"}`.
    """
    names_secret, _, _ = _inspect_schema(schema)
    return names_secret


def schema_requires_external(schema: Any) -> bool:
    """Return whether a settings schema must be treated as external at the permission boundary.

    Returns True when the schema root is not a JSON object, when any reachable schema object
    marks a secret or carries an unrecognized `x-...` extension key, or when a reference cannot be
    resolved locally (a `$ref` elsewhere or with a percent sign, an `$id` below the root, `$dynamicRef`).

    Args:
        schema: A plugin settings JSON Schema value.

    Returns:
        True when jobs on this plugin must ask the user in Auto and Always allow.
    """
    names_secret, unknown, malformed_or_unresolved = _inspect_schema(schema)
    return names_secret or bool(unknown) or malformed_or_unresolved


@dataclass(frozen=True)
class PluginFacts:
    """What decides whether a plugin's jobs stay on this computer.

    The assistant's permission check (`assistant/permissions.py`) is made from these facts and nothing
    else, so a job let through as a local one can carry them and be held to them when it runs.
    """

    runner: str
    """`in_process`, `process` or `remote`."""
    pool: str
    """The job pool in effect: a manifest's `resource`, else the plugin's own."""
    described: Mapping[str, Any]
    """What the plugin says of itself (`described_facts`); compared with the live plugin."""
    secret_env: tuple[str, ...] = ()
    """The credentials its manifest lists (`secretEnv`)."""


def described_facts(description: Mapping[str, Any]) -> dict[str, Any]:
    """The part of a plugin's description that decides whether its jobs stay on this computer.

    Args:
        description: A description as `wire.describe` makes it (only the keys read here are needed).

    Returns:
        JSON values: the `network` flag (None when it is missing or not a boolean), the declared
        `resource`, whether a setting names a secret, the unknown `x-...` hints, and whether the
        settings schema could not be read whole.
    """
    network = description.get("network")
    names_secret, unknown, unreadable = _inspect_schema(description.get("settingsSchema"))
    return {
        "network": network if isinstance(network, bool) else None,
        "resource": description.get("resource"),
        "secretSettings": names_secret,
        "unknownHints": list(unknown),
        "unreadableSettings": unreadable,
    }


def warn_unknown_schema_extensions(plugin_id: str, schema: Any) -> tuple[str, ...]:
    """Log one warning when a plugin's settings schema contains unrecognized `x-...` hints.

    The normal log line records only the plugin identifier and the count of unknown hints
    (never untrusted key text or values from the plugin).

    Args:
        plugin_id: The registered plugin identifier.
        schema: The plugin's settings JSON Schema mapping.

    Returns:
        Sorted tuple of unrecognized `x-...` extension key names found.
    """
    unknown = unknown_schema_extensions(schema)
    if unknown:
        log.warning(
            "plugin %s settings schema has %d unknown extension hint(s) (ignored)",
            plugin_id,
            len(unknown),
        )
    return unknown


def settings_schema(plugin: Plugin) -> dict[str, Any]:
    """The settings model as JSON Schema (validation mode: what the form may submit)."""
    return plugin.settings_schema.model_json_schema(mode="validation")


def default_settings(plugin: Plugin) -> dict[str, Any] | None:
    """Settings with every default filled in, or None when some field has no default."""
    try:
        return plugin.settings_schema().model_dump(mode="json")
    except ValidationError:
        return None


def validate_settings(
    plugin: Plugin, values: dict[str, Any], *, local_only: PluginFacts | None = None
) -> BaseModel:
    """Parse `values` with the plugin's model; raises pydantic.ValidationError.

    Unknown keys are rejected even if the model would ignore them: a mistyped setting must not
    silently fall back to its default. With `local_only` a plugin running elsewhere is held to those
    facts before it reads the values; one in this process is compared by the caller
    (`runners.require_local`), and its own `check_settings` never gets the limit.
    """
    custom = getattr(plugin, "check_settings", None)
    if callable(custom):  # plugins running elsewhere validate with their own model
        if local_only is None:
            result = custom(values)
        else:
            from .runners import ExternalPlugin  # it imports this module

            limited = isinstance(plugin, ExternalPlugin)
            result = custom(values, local_only=local_only) if limited else custom(values)
        assert isinstance(result, BaseModel)
        return result
    model = plugin.settings_schema
    known = set(model.model_fields) | {f.alias for f in model.model_fields.values() if f.alias}
    unknown = [k for k in values if k not in known]
    if unknown:
        raise ValidationError.from_exception_data(
            model.__name__,
            [{"type": "extra_forbidden", "loc": (k,), "input": values[k]} for k in unknown],
        )
    return model.model_validate(values)
