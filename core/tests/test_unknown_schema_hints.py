"""Tests for unknown `x-...` schema hints, `$ref`, undescribed proxies, and unknown-hint warnings."""

from __future__ import annotations

import importlib
import logging
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, Field

from komadirector.assistant.permissions import (
    JOB_TOOLS,
    PermissionMode,
    decide,
    plugin_reaches_outside,
    reaches_outside,
)
from komadirector.plugins import (
    CAPABILITY_EXTENSION,
    KNOWN_SCHEMA_EXTENSIONS,
    PREVIEW_EXTENSION,
    SCHEMA_EXTENSION,
    Health,
    Job,
    PluginRegistry,
    PluginUnavailableError,
    Progress,
    Result,
    Role,
    Source,
    settings_schema,
    unknown_schema_extensions,
)
from komadirector.plugins.runners import Manifest, ProcessPlugin, RemotePlugin
from komadirector.plugins.wire import WIRE_VERSION


def _make_native_plugin(plugin_id: str, schema_cls: type[BaseModel]) -> Any:
    class _Plugin:
        id = plugin_id
        version = "1.0.0"
        role = Role.GENERATE
        capabilities: frozenset[str] = frozenset()
        settings_schema = schema_cls
        resource = "cpu"
        network = False

        def health(self) -> Health:
            return Health.ok()

        def run(self, job: Job, settings: Any, progress: Progress) -> Result:
            return Result.success([])

    return _Plugin()


def _make_external_plugin(
    kind: str, plugin_id: str, schema: Any, *, describe: bool = True
) -> ProcessPlugin | RemotePlugin:
    desc = {
        "wireVersion": WIRE_VERSION,
        "contractVersion": "2",
        "id": plugin_id,
        "version": "1.0.0",
        "role": "generate",
        "capabilities": [],
        "resource": "cpu",
        "usesSeed": True,
        "network": False,
        "settingsSchema": schema,
    }
    if kind == "process":
        manifest = Manifest(id=plugin_id, runner="process", target="dummy:Plugin", resource="cpu")
        proxy: ProcessPlugin | RemotePlugin = ProcessPlugin(manifest, Path("."))
    else:
        manifest = Manifest(id=plugin_id, runner="remote", url="http://127.0.0.1:9", resource="cpu")
        proxy = RemotePlugin(manifest)
    proxy._describe_call = lambda: desc  # type: ignore[method-assign]
    if describe:
        proxy.describe()
    return proxy


def _decisions_for(plugin: Any, tool: str = "generate_candidates") -> dict[tuple[PermissionMode, bool], str]:
    external = plugin_reaches_outside(plugin)
    out: dict[tuple[PermissionMode, bool], str] = {}
    for mode in ("plan", "manual", "auto"):
        for always in (False, True):
            out[(mode, always)] = decide(mode, tool, external, always=always)
    return out


class _NoHintSettings(BaseModel):
    steps: int = 20


class _KnownNonSecretHintSettings(BaseModel):
    steps: int = Field(20, json_schema_extra={PREVIEW_EXTENSION: 4, CAPABILITY_EXTENSION: "img2img"})


class _KnownSecretHintSettings(BaseModel):
    api_key_env: str = Field("MY_KEY", json_schema_extra={SCHEMA_EXTENSION: "env-var"})


class _UnknownHintSettings(BaseModel):
    api_key_env: str = Field("MY_KEY", json_schema_extra={"x-vendor-secret": "env-var"})


class _NestedInnerUnknown(BaseModel):
    token: str = Field("TOK", json_schema_extra={"x-legacy-hint": "env-var"})


class _NestedUnknownSettings(BaseModel):
    nested: _NestedInnerUnknown = Field(default_factory=_NestedInnerUnknown)


class _InnerPropertyNamedX(BaseModel):
    x_something: str = Field(
        "plain",
        alias="x-something",
        examples=[{"x-example-key": "value"}],
    )


class _PropertyNamedXSettings(BaseModel):
    nested: _InnerPropertyNamedX = Field(default_factory=_InnerPropertyNamedX)


@pytest.mark.parametrize("runner_kind", ["native", "process", "remote"])
def test_unknown_hint_asks_in_auto_and_always_allow(runner_kind: str) -> None:
    """Unknown x-... schema hints are treated as external across native, process, and remote plugins."""
    schema = _UnknownHintSettings.model_json_schema(mode="validation")
    plugin = (
        _make_native_plugin("generate.unknown-native", _UnknownHintSettings)
        if runner_kind == "native"
        else _make_external_plugin(runner_kind, f"generate.unknown-{runner_kind}", schema)
    )
    decisions = _decisions_for(plugin)
    assert decisions[("plan", False)] == "refuse"
    assert decisions[("plan", True)] == "refuse"
    assert decisions[("manual", False)] == "ask"
    assert decisions[("manual", True)] == "ask"
    assert decisions[("auto", False)] == "ask"
    assert decisions[("auto", True)] == "ask"


@pytest.mark.parametrize("runner_kind", ["native", "process", "remote"])
def test_known_secret_hint_asks_in_auto_and_always_allow(runner_kind: str) -> None:
    """Known secret hint (`x-komadirector: env-var`) still requires asking in Auto and Always allow."""
    schema = _KnownSecretHintSettings.model_json_schema(mode="validation")
    plugin = (
        _make_native_plugin("generate.secret-native", _KnownSecretHintSettings)
        if runner_kind == "native"
        else _make_external_plugin(runner_kind, f"generate.secret-{runner_kind}", schema)
    )
    decisions = _decisions_for(plugin)
    assert decisions[("plan", False)] == "refuse"
    assert decisions[("manual", False)] == "ask"
    assert decisions[("auto", False)] == "ask"
    assert decisions[("auto", True)] == "ask"


@pytest.mark.parametrize("runner_kind", ["native", "process", "remote"])
@pytest.mark.parametrize(
    "schema_cls", [_NoHintSettings, _KnownNonSecretHintSettings, _PropertyNamedXSettings]
)
def test_no_hint_known_non_secret_and_property_named_x(runner_kind: str, schema_cls: type[BaseModel]) -> None:
    """Local native/process plugins with no hint, known non-secret hints, or x-* property allow Auto."""
    schema = schema_cls.model_json_schema(mode="validation")
    plugin = (
        _make_native_plugin("generate.local-native", schema_cls)
        if runner_kind == "native"
        else _make_external_plugin(runner_kind, f"generate.local-{runner_kind}", schema)
    )
    decisions = _decisions_for(plugin)
    assert decisions[("plan", False)] == "refuse"
    assert decisions[("manual", False)] == "ask"
    if runner_kind == "remote":
        assert decisions[("auto", False)] == "ask"
        assert decisions[("auto", True)] == "ask"
    else:
        assert decisions[("auto", False)] == "allow"
        assert decisions[("auto", True)] == "allow"
        assert decisions[("manual", True)] == "allow"


@pytest.mark.parametrize("runner_kind", ["native", "process", "remote"])
def test_nested_unknown_hint_asks_in_auto_and_always_allow(runner_kind: str) -> None:
    """Nested schemas (`$defs` / sub-objects / `anyOf` / `items`) with unknown x-... hints ask."""
    schema = _NestedUnknownSettings.model_json_schema(mode="validation")
    plugin = (
        _make_native_plugin("generate.nested-native", _NestedUnknownSettings)
        if runner_kind == "native"
        else _make_external_plugin(runner_kind, f"generate.nested-{runner_kind}", schema)
    )
    decisions = _decisions_for(plugin)
    assert decisions[("plan", False)] == "refuse"
    assert decisions[("auto", False)] == "ask"
    assert decisions[("auto", True)] == "ask"


def test_local_ref_resolution_siblings_cycles_and_unresolved() -> None:
    """local $ref follows pointers anywhere in the document, checks siblings, and fails closed."""
    ref_known_secret = {
        "type": "object",
        "properties": {"key": {"$ref": "#/components/schemas/Key"}},
        "components": {"schemas": {"Key": {"type": "string", SCHEMA_EXTENSION: "env-var"}}},
    }
    proc_known = _make_external_plugin("process", "generate.ref-known", ref_known_secret)
    assert _decisions_for(proc_known)[("auto", False)] == "ask"
    assert _decisions_for(proc_known)[("auto", True)] == "ask"
    assert _decisions_for(proc_known)[("manual", True)] == "ask"

    ref_unknown_hint = {
        "type": "object",
        "properties": {"key": {"$ref": "#/components/schemas/Key"}},
        "components": {"schemas": {"Key": {"type": "string", "x-other-secret": "env-var"}}},
    }
    proc_unknown = _make_external_plugin("process", "generate.ref-unknown", ref_unknown_hint)
    assert _decisions_for(proc_unknown)[("auto", False)] == "ask"
    assert _decisions_for(proc_unknown)[("auto", True)] == "ask"

    ref_with_sibling_hint = {
        "type": "object",
        "properties": {"key": {"$ref": "#/components/schemas/Safe", "x-sibling-hint": "secret"}},
        "components": {"schemas": {"Safe": {"type": "string"}}},
    }
    assert reaches_outside("process", "cpu", ref_with_sibling_hint, False) is True

    unresolved_local = {
        "type": "object",
        "properties": {"key": {"$ref": "#/components/schemas/DoesNotExist"}},
    }
    assert reaches_outside("process", "cpu", unresolved_local, False) is True

    unresolved_external = {
        "type": "object",
        "properties": {"key": {"$ref": "https://example.com/key.json"}},
    }
    assert reaches_outside("process", "cpu", unresolved_external, False) is True

    cyclic_safe = {
        "type": "object",
        "properties": {"self": {"$ref": "#"}, "a": {"$ref": "#/components/A"}},
        "components": {
            "A": {"type": "object", "properties": {"b": {"$ref": "#/components/B"}}},
            "B": {"type": "object", "properties": {"a": {"$ref": "#/components/A"}}},
        },
    }
    assert reaches_outside("process", "cpu", cyclic_safe, False) is False


def test_undescribed_process_plugin_is_external_until_described() -> None:
    """a process plugin whose initial describe fails is external for both job tools until retry."""
    manifest = Manifest(id="generate.flaky-proc", runner="process", target="dummy:Plugin", resource="cpu")
    proxy = ProcessPlugin(manifest, Path("."))

    def _fail_first() -> dict[str, Any]:
        raise PluginUnavailableError("startup timeout")

    proxy._describe_call = _fail_first  # type: ignore[method-assign]
    assert proxy.try_describe() is False
    assert proxy.is_described is False

    for tool in JOB_TOOLS:
        decisions = _decisions_for(proxy, tool=tool)
        assert decisions[("plan", False)] == "refuse"
        assert decisions[("manual", False)] == "ask"
        assert decisions[("auto", False)] == "ask"
        assert decisions[("auto", True)] == "ask"
        assert decisions[("manual", True)] == "ask"

    # Retry succeeds with a secret hint: still asks.
    secret_desc = {
        "wireVersion": WIRE_VERSION,
        "contractVersion": "2",
        "id": "generate.flaky-proc",
        "version": "1.0.0",
        "role": "generate",
        "capabilities": [],
        "resource": "cpu",
        "usesSeed": True,
        "settingsSchema": {
            "type": "object",
            "properties": {"api_key": {"type": "string", "x-vendor-secret": "env-var"}},
        },
    }
    proxy._describe_call = lambda: secret_desc  # type: ignore[method-assign]
    assert proxy.try_describe() is True
    assert proxy.is_described is True
    for tool in JOB_TOOLS:
        decisions = _decisions_for(proxy, tool=tool)
        assert decisions[("auto", False)] == "ask"
        assert decisions[("auto", True)] == "ask"


@pytest.mark.parametrize("bad_root", [None, [], False, [{"x-komadirector": "env-var"}]])
def test_non_object_schema_root_counts_as_external_for_process_and_native(bad_root: Any) -> None:
    """non-object schema roots count as external; a process plugin with one is not described at all."""
    proc = _make_external_plugin("process", "generate.bad-root-proc", bad_root, describe=False)
    with pytest.raises(PluginUnavailableError):
        proc.describe()
    assert _decisions_for(proc)[("auto", False)] == "ask"
    assert _decisions_for(proc)[("auto", True)] == "ask"

    class _BadRootNativeSettings(BaseModel):
        @classmethod
        def model_json_schema(cls, *args: Any, **kwargs: Any) -> Any:
            return bad_root

    native = _make_native_plugin("generate.bad-root-native", _BadRootNativeSettings)
    assert _decisions_for(native)[("auto", False)] == "ask"
    assert _decisions_for(native)[("auto", True)] == "ask"


def test_error_in_permission_check_fails_closed() -> None:
    """An exception while reading or checking a plugin schema must never result in allow."""

    class _ExplodingSchema(BaseModel):
        @classmethod
        def model_json_schema(cls, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("boom")

    plugin = _make_native_plugin("generate.exploding", _ExplodingSchema)
    assert plugin_reaches_outside(plugin) is True
    assert _decisions_for(plugin)[("auto", False)] == "ask"
    assert _decisions_for(plugin)[("auto", True)] == "ask"


@pytest.mark.parametrize("shadow_described", [True, False])
@pytest.mark.parametrize(
    ("schema_cls", "expected_decision"),
    [
        (_KnownSecretHintSettings, "ask"),
        (_UnknownHintSettings, "ask"),
        (_NoHintSettings, "allow"),
    ],
)
def test_native_plugin_own_proxy_attributes_do_not_override_schema(
    schema_cls: type[BaseModel], expected_decision: str, shadow_described: bool
) -> None:
    """A native plugin setting raw_settings_schema or is_described never shadows its real schema."""
    plugin = _make_native_plugin("generate.native-shadow", schema_cls)
    plugin.raw_settings_schema = {}
    plugin.is_described = shadow_described

    decisions = _decisions_for(plugin)
    assert decisions[("plan", False)] == "refuse"
    assert decisions[("auto", False)] == expected_decision
    assert decisions[("auto", True)] == expected_decision
    assert decisions[("manual", True)] == expected_decision


def test_schema_position_ignores_data_keywords_and_property_names() -> None:
    """Property names and unreferenced default/enum/examples/const values are not schema hints."""
    schema = {
        "type": "object",
        "properties": {
            "x-something": {
                "type": "object",
                "default": {"x-in-default": 1},
                "const": {"x-in-const": 2},
                "enum": [{"x-in-enum": 3}],
                "examples": [{"x-in-examples": 4}],
            }
        },
    }
    assert unknown_schema_extensions(schema) == ()
    assert reaches_outside("in_process", "cpu", schema, False) is False
    assert reaches_outside("process", "cpu", schema, False) is False

    nested_anyof = {
        "type": "object",
        "properties": {
            "mode": {
                "anyOf": [
                    {"type": "string", "x-other-hint": "secret"},
                    {"type": "null"},
                ]
            }
        },
    }
    assert unknown_schema_extensions(nested_anyof) == ("x-other-hint",)
    assert reaches_outside("in_process", "cpu", nested_anyof, False) is True


def test_unknown_hint_logs_one_warning_per_plugin_with_id_and_count_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """normal warning logs only plugin id and count of unknown hints (no key text or values)."""
    secret_val = "DO_NOT_LOG_THIS_VALUE_12345"
    untrusted_key_a = "x-first-hint\nINJECTED_LOG_LINE"
    untrusted_key_b = "x-second-hint-untrusted"
    schema = {
        "type": "object",
        "properties": {
            "field": {
                "type": "string",
                untrusted_key_a: secret_val,
                untrusted_key_b: secret_val,
            }
        },
    }

    with caplog.at_level(logging.WARNING, logger="komadirector.plugins.describe"):
        proc = _make_external_plugin("process", "generate.warn-process", schema)
        proc.describe()

        rem = _make_external_plugin("remote", "generate.warn-remote", schema)
        rem.describe()

        class _NativeWarnSettings(BaseModel):
            field: str = Field("v", json_schema_extra={"x-native-untrusted-key": secret_val})

        reg = PluginRegistry()
        reg.add(_make_native_plugin("generate.warn-native", _NativeWarnSettings), Source.BUILTIN, "test")
        reg.add(_make_native_plugin("generate.no-warn", _PropertyNamedXSettings), Source.BUILTIN, "test")

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 3
    assert any("generate.warn-process" in w and "2 unknown extension hint(s)" in w for w in warnings)
    assert any("generate.warn-remote" in w and "2 unknown extension hint(s)" in w for w in warnings)
    assert any("generate.warn-native" in w and "1 unknown extension hint(s)" in w for w in warnings)
    for w in warnings:
        assert secret_val not in w
        assert "INJECTED_LOG_LINE" not in w
        assert "x-first-hint" not in w
        assert "x-second-hint-untrusted" not in w
        assert "x-native-untrusted-key" not in w
    assert all("generate.no-warn" not in w for w in warnings)


def test_bundled_plugins_have_no_unknown_schema_extensions() -> None:
    """Bundled plugins have no unknown x-... keys and keep their expected external decisions."""
    modules = [
        "komadirector_builtin",
        "komadirector_gemini",
        "komadirector_comfyui",
        "komadirector_webcodecs",
        "komadirector_acp",
        "komadirector_waifu2x",
        "komadirector_fake",
    ]
    reg = PluginRegistry()
    for mod_name in modules:
        try:
            mod = importlib.import_module(mod_name)
        except ImportError:
            continue
        prov = getattr(mod, "plugins", None) or getattr(mod, "PLUGINS", None)
        if prov is not None:
            reg.add_provided(prov, Source.BUILTIN, mod_name)

    assert len(reg) > 0
    for entry in reg.entries():
        schema = settings_schema(entry.plugin)
        assert unknown_schema_extensions(schema) == (), (
            f"bundled plugin {entry.plugin.id} has unknown schema keys outside {KNOWN_SCHEMA_EXTENSIONS}"
        )
        # Ensure described bundled plugins match direct reaches_outside without unexpected flips.
        assert plugin_reaches_outside(entry.plugin) == reaches_outside(
            "in_process",
            str(getattr(entry.plugin, "resource", "cpu")),
            schema,
            bool(getattr(entry.plugin, "network", False)),
        )


_SECRET = {"type": "string", SCHEMA_EXTENSION: "env-var"}
_PLAIN = {"type": "string"}


@pytest.mark.parametrize(
    "schema",
    [
        pytest.param(
            {"properties": {"k": {"$ref": "#/c/a%20b"}}, "c": {"a%20b": _PLAIN, "a b": _SECRET}},
            id="escaped or literal key",
        ),
        pytest.param({"properties": {"k": {"$ref": "#/c/a%20b"}}, "c": {"a%20b": _PLAIN}}, id="literal key"),
        pytest.param(
            {
                "properties": {
                    "k": {"$id": "urn:k", "properties": {"z": {"$ref": "#/c/K"}}, "c": {"K": _SECRET}}
                },
                "c": {"K": _PLAIN},
            },
            id="pointer below an $id",
        ),
        pytest.param(
            {"properties": {"k": {"$ref": "#/c/K/d"}}, "c": {"K": {"$id": "urn:k", "d": _PLAIN}}},
            id="pointer through an $id",
        ),
        pytest.param({"properties": {"k": {"$dynamicRef": "#/c/K"}}, "c": {"K": _SECRET}}, id="$dynamicRef"),
        pytest.param({"properties": {"k": {"$recursiveRef": "#"}}}, id="$recursiveRef"),
    ],
)
def test_references_the_core_does_not_follow_ask(schema: dict[str, Any]) -> None:
    """Another reader may find a secret setting there, so the plugin does not count as local."""
    plugin = _make_external_plugin("process", "generate.odd-ref", {"type": "object", **schema})
    decisions = _decisions_for(plugin)
    assert decisions[("auto", False)] == decisions[("manual", True)] == "ask"


@pytest.mark.parametrize(
    "schema",
    [
        pytest.param(
            {"$id": "urn:root", "properties": {"k": {"$ref": "#/c/K"}}, "c": {"K": _PLAIN}}, id="root"
        ),
        pytest.param({"properties": {"$id": _PLAIN, "$dynamicRef": _PLAIN}}, id="settings of that name"),
        pytest.param(
            {
                "properties": {"$id": _PLAIN, "k": {"$ref": "#/properties/$id"}},
                "examples": [{"$dynamicRef": "#x", "$id": "x"}],
            },
            id="pointer to such a setting, and data",
        ),
    ],
)
def test_the_same_names_elsewhere_in_a_schema_stay_local(schema: dict[str, Any]) -> None:
    assert reaches_outside("in_process", "cpu", {"type": "object", **schema}, False) is False
