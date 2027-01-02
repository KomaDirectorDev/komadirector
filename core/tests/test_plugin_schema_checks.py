"""A plugin whose settings schema the core cannot use is reported by itself; the other plugins stay listed."""

from __future__ import annotations

import collections
import json
import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

from komadirector import plugins as pl
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import CoreState
from komadirector.assistant.permissions import plugin_reaches_outside
from komadirector.plugins.contract import MAX_SCHEMA_CONTAINERS, MAX_SCHEMA_DEPTH, schema_problem
from komadirector.plugins.runners import Manifest, ProcessPlugin, RemotePlugin, load_manifest
from komadirector.plugins.server import create_plugin_server

TOKEN = "t"
MARK = "WORDS_OF_THE_PLUGIN"
"""In every schema here; it must reach neither a message nor the log."""


def nested(depth: int) -> dict[str, Any]:
    """A schema whose objects and lists are `depth` levels deep (an odd number)."""
    schema: dict[str, Any] = {"type": "string", "description": MARK}
    for _ in range((depth - 1) // 2):
        schema = {"type": "object", "properties": {"a": schema}}
    return schema


def wide(containers: int) -> dict[str, Any]:
    """A schema of so many objects."""
    settings = {f"s{i}": {"type": "string", "default": MARK} for i in range(containers - 2)}
    return {"type": "object", "properties": settings}


def in_process(schema: Any, plugin_id: str = "generate.odd") -> Any:
    """A plugin object whose settings model exports `schema` (made by a function, or as it is)."""

    class Settings(BaseModel):
        @classmethod
        def model_json_schema(cls, *args: Any, **kwargs: Any) -> Any:
            return schema() if callable(schema) else schema

    class Odd:
        id = plugin_id
        version = "1.0"
        role = pl.Role.GENERATE
        capabilities: frozenset[str] = frozenset()
        settings_schema = Settings
        network = False

        def health(self) -> pl.Health:
            return pl.Health.ok()

        def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
            return pl.Result.success([])

    return Odd()


def description(schema: Any, **changed: Any) -> dict[str, Any]:
    return {
        "wireVersion": "1",
        "contractVersion": "2",
        "id": "generate.odd",
        "version": "1.0",
        "role": "generate",
        "capabilities": [],
        "resource": "cpu",
        "network": False,
        "settingsSchema": schema,
        **changed,
    }


def external(runner: str, described: dict[str, Any]) -> ProcessPlugin | RemotePlugin:
    """The proxy of a plugin elsewhere that describes itself with `described` (read at each contact)."""
    proxy: ProcessPlugin | RemotePlugin
    if runner == "process":
        proxy = ProcessPlugin(Manifest(id="generate.odd", runner="process", target="x:P"), Path("."))
    else:
        proxy = RemotePlugin(Manifest(id="generate.odd", runner="remote", url="http://127.0.0.1:9"))
    proxy._describe_call = lambda: described  # type: ignore[method-assign]
    return proxy


@contextmanager
def listed(*plugins: Any) -> Iterator[tuple[TestClient, pl.PluginRegistry]]:
    """A core with a good plugin and these."""
    registry = pl.PluginRegistry()
    for plugin in (in_process({"type": "object", "properties": {}}, "generate.good"), *plugins):
        registry.add(plugin, pl.Source.BUILTIN, "test")
    app = create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), CoreState(plugins=registry))
    headers = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(app, headers=headers, raise_server_exceptions=False) as client:
        yield client, registry


def views(client: TestClient) -> dict[str, Any]:
    r = client.get("/plugins")
    assert r.status_code == 200, r.text[:300]
    return {p["id"]: p for p in r.json()["plugins"]}


@pytest.fixture
def quiet(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    """Nothing of a schema is in the log at the end of the test."""
    with caplog.at_level(logging.DEBUG, logger="komadirector"):
        yield
    assert MARK not in caplog.text


# ------------------------------------------------------------------ too deep, too large

TOO_MUCH = {
    "deep": (nested(MAX_SCHEMA_DEPTH + 1), "nested more than 64 levels deep"),
    "large": (wide(MAX_SCHEMA_CONTAINERS + 1), "more than 10,000 objects and lists"),
}
AT_THE_LIMIT = {"deep": nested(MAX_SCHEMA_DEPTH - 1), "large": wide(MAX_SCHEMA_CONTAINERS)}


@pytest.mark.parametrize("runner", ["in_process", "process"])
@pytest.mark.parametrize("what", AT_THE_LIMIT)
def test_a_schema_at_a_limit_is_listed_and_local(what: str, runner: str) -> None:
    schema = AT_THE_LIMIT[what]
    plugin = in_process(schema) if runner == "in_process" else external(runner, description(schema))
    if runner == "process":
        plugin.describe()
    with listed(plugin) as (client, registry):
        assert registry.problems == []
        shown = views(client)["generate.odd"]
        assert shown["settingsSchema"] == schema
        assert shown["unavailableReason"] is None
    assert not plugin_reaches_outside(plugin)


@pytest.mark.parametrize("what", TOO_MUCH)
def test_a_plugin_object_over_a_limit_is_a_load_problem(what: str, quiet: None) -> None:
    schema, says = TOO_MUCH[what]
    with listed(in_process(schema)) as (client, registry):
        assert set(views(client)) == {"generate.good"}
        (problem,) = client.get("/plugins").json()["problems"]
        assert says in problem["error"] and "generate.odd" in problem["error"]
        assert "author" in problem["error"]
        assert MARK not in problem["error"]
        assert registry.get("generate.odd") is None


@pytest.mark.parametrize("runner", ["process", "remote"])
@pytest.mark.parametrize("what", TOO_MUCH)
def test_a_plugin_elsewhere_over_a_limit_is_unavailable(runner: str, what: str, quiet: None) -> None:
    schema, says = TOO_MUCH[what]
    described = description(schema)
    plugin = external(runner, described)
    with listed(plugin) as (client, _):
        assert client.get("/plugins/generate.odd/health").json()["status"] == "unavailable"
        shown = views(client)
        reason = shown["generate.odd"]["unavailableReason"]
        assert says in reason and "author" in reason and MARK not in reason
        assert shown["generate.good"]["unavailableReason"] is None
        assert plugin_reaches_outside(plugin)
        described["settingsSchema"] = {"type": "object", "properties": {}}  # its author corrected it
        assert plugin.try_describe()
        assert views(client)["generate.odd"]["unavailableReason"] is None


def test_the_count_ends_early_for_a_schema_that_repeats_its_parts() -> None:
    """The same few objects used again and again would be an endless amount of JSON."""
    part: list[Any] = []
    for _ in range(50):
        part = [part, part]
    assert "more than" in (schema_problem({"properties": {}, "examples": part}) or "")
    loop: dict[str, Any] = {"properties": {}}
    loop["not"] = loop
    assert "levels deep" in (schema_problem(loop) or "")


PROCESS = """
from pydantic import BaseModel
from komadirector.plugins import Health, Result, Role

class Settings(BaseModel):
    @classmethod
    def model_json_schema(cls, *args, **kwargs):
        return SCHEMA

class Plugin:
    id = "generate.odd"
    version = "1.0"
    role = Role.GENERATE
    capabilities = frozenset()
    settings_schema = Settings
    network = False
    def health(self): return Health.ok()
    def run(self, job, settings, progress): return Result.success([])
"""


def test_a_real_process_and_a_real_server_say_what_is_wrong(tmp_path: Path) -> None:
    schema, says = TOO_MUCH["deep"]
    (tmp_path / "_odd.py").write_text(PROCESS.replace("SCHEMA", repr(schema)), encoding="utf-8")
    manifest = tmp_path / "odd.plugin.json"
    manifest.write_text(json.dumps({"id": "generate.odd", "runner": "process", "target": "_odd.py:Plugin"}))
    plugin = load_manifest(manifest)
    try:
        assert says in (plugin.unavailable_reason or "")
    finally:
        plugin.close()
    with pytest.raises(pl.PluginContractError, match=says):
        create_plugin_server(in_process(schema), token="x")


def test_an_answer_too_deep_to_read_does_not_stop_the_reader(caplog: pytest.LogCaptureFixture) -> None:
    """An answer no JSON reader takes: the plugin fails at once, not at the end of the start time."""

    class Process:
        stdout = iter([b'{"a":' * 100_000 + b"1" + b"}" * 100_000 + b"\n"])

    plugin = external("process", description({}))
    assert isinstance(plugin, ProcessPlugin)
    ended: list[Any] = []
    plugin._route = lambda pending, message, tail: ended.append(message)  # type: ignore[method-assign]
    plugin._read_stdout(Process(), {}, collections.deque())  # type: ignore[arg-type]
    assert len(ended) == 1
    assert "not protocol JSON" in caplog.text


def test_a_server_answer_too_deep_to_read_is_a_plain_error() -> None:
    body = b'{"a":' * 100_000 + b"1" + b"}" * 100_000
    manifest = Manifest(id="generate.odd", runner="remote", url="http://127.0.0.1:9")
    plugin = RemotePlugin(
        manifest, transport_factory=lambda: httpx.MockTransport(lambda _: httpx.Response(200, content=body))
    )
    try:
        assert "nested too deep to read" in plugin.health().message
    finally:
        plugin.close()


# ------------------------------------------------------------------ any other reason


def second_time(first: Any, then: Callable[[], Any]) -> Callable[[], Any]:
    """A schema that is good while the plugin is registered and `then()` afterwards."""
    calls = threading.Event()

    def schema() -> Any:
        return then() if calls.is_set() else first

    schema.go = calls.set  # type: ignore[attr-defined]
    return schema


def broken() -> Any:
    raise RuntimeError(MARK)


LATER: dict[str, Callable[[], Any]] = {
    "raises": broken,
    "too deep": lambda: nested(201),
    "not JSON": lambda: {"properties": {}, "default": object()},
    "text that is no Unicode": lambda: {"properties": {}, "title": "\ud800"},
}


@pytest.mark.parametrize("how", LATER)
def test_a_schema_that_fails_later_takes_only_its_own_plugin_away(
    how: str, quiet: None, caplog: pytest.LogCaptureFixture
) -> None:
    schema: Any = second_time({"type": "object", "properties": {}}, LATER[how])
    with listed(in_process(schema)) as (client, _):
        assert views(client)["generate.odd"]["unavailableReason"] is None
        schema.go()
        shown = views(client)
        assert shown["generate.good"]["unavailableReason"] is None
        odd = shown["generate.odd"]
        assert "author" in odd["unavailableReason"] and MARK not in odd["unavailableReason"]
        assert odd["settingsSchema"] == {"type": "object", "properties": {}}
        assert odd["defaultSettings"] is None
        assert client.get("/plugins/generate.odd").json() == odd
    warned = [r for r in caplog.records if "cannot be shown" in r.getMessage()]
    assert warned and all(r.levelno == logging.WARNING and "generate.odd" in r.getMessage() for r in warned)


def test_a_description_without_its_parts_takes_only_its_own_plugin_away() -> None:
    described = description({"type": "object", "properties": {}})
    del described["version"], described["capabilities"]
    plugin = external("remote", described)
    with listed() as (client, registry):
        registry._plugins["generate.odd"] = pl.Registered(cast(pl.Plugin, plugin), pl.Source.FOLDER, "odd")
        plugin.try_describe()
        shown = views(client)
        assert set(shown) == {"generate.good", "generate.odd"}
        assert "author" in shown["generate.odd"]["unavailableReason"]
        assert shown["generate.odd"]["version"] == "unknown"


# ------------------------------------------------------------------ an exporter that raises


class Unreadable(Exception):
    def __str__(self) -> str:
        raise RuntimeError(MARK)


class LocalError(Exception):
    """An exception class of the plugin's own."""


EXPORTER_ERRORS: dict[str, Exception] = {
    "text": LocalError(MARK),
    "text that is no Unicode": LocalError(f"{MARK} \ud800"),
    "unreadable text": Unreadable(),
}


@contextmanager
def core_records() -> Iterator[list[logging.LogRecord]]:
    """The core's log records, kept out of pytest's own log.

    pytest puts that log into the result of a test, also of a passed one, and pytest-xdist cannot send a
    result with text that is no Unicode: the whole run stops. `caplog.clear()` does not empty it."""
    records: list[logging.LogRecord] = []

    class Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    core, keep = logging.getLogger("komadirector"), Keep()
    propagated = core.propagate
    core.addHandler(keep)
    core.propagate = False
    try:
        yield records
    finally:
        core.propagate = propagated
        core.removeHandler(keep)


@pytest.mark.parametrize("what", EXPORTER_ERRORS)
def test_an_exporter_that_raises_is_a_load_problem_that_names_the_class_only(
    what: str, caplog: pytest.LogCaptureFixture
) -> None:
    error = EXPORTER_ERRORS[what]

    def schema() -> Any:
        raise error

    with core_records() as of_the_core, listed(in_process(schema)) as (client, _):
        assert set(views(client)) == {"generate.good"}
        (problem,) = client.get("/plugins").json()["problems"]
        assert f"cannot be exported as JSON Schema ({type(error).__name__})" in problem["error"]
        assert "generate.odd" in problem["error"] and MARK not in problem["error"]
    records = [*of_the_core, *caplog.records]
    named = [r for r in records if type(error).__name__ in r.getMessage()]
    assert any(not getattr(r, "raw", False) for r in named)
    quoted = [r for r in records if MARK in r.getMessage()]
    assert all(getattr(r, "raw", False) for r in quoted)  # in diagnostic mode only
    assert bool(quoted) == (what != "unreadable text")


# ------------------------------------------------------------------ not a schema the core can use

NOT_AN_OBJECT = "not a JSON object"
UNUSABLE: dict[str, tuple[Any, str]] = {
    "null": (None, NOT_AN_OBJECT),
    "list": ([{"title": MARK}], NOT_AN_OBJECT),
    "text": (MARK, NOT_AN_OBJECT),
    "properties are a list": ({"properties": [MARK]}, '"properties"'),
    "a setting is no object": ({"properties": {MARK: True}}, '"properties"'),
    "required is no list": ({"properties": {}, "required": MARK}, '"required"'),
    "required holds an object": ({"properties": {}, "required": [{MARK: 1}]}, '"required"'),
}
NO_FORM: dict[str, tuple[Any, str]] = {
    "name": ({"properties": {f"{MARK}-a": {"type": "string"}}}, "letters, digits and _"),
    "name of pydantic": ({"properties": {"model_config": {"title": MARK}}}, "turned into a form"),
}


@pytest.mark.parametrize("what", UNUSABLE)
def test_a_plugin_object_without_a_usable_schema_is_a_load_problem(what: str, quiet: None) -> None:
    schema, says = UNUSABLE[what]
    with listed(in_process(schema)) as (client, _):
        assert set(views(client)) == {"generate.good"}
        (problem,) = client.get("/plugins").json()["problems"]
        assert says in problem["error"] and MARK not in problem["error"]


@pytest.mark.parametrize("runner", ["process", "remote"])
@pytest.mark.parametrize("what", [*UNUSABLE, *NO_FORM, "missing"])
def test_a_plugin_elsewhere_without_a_usable_schema_is_unavailable(
    runner: str, what: str, quiet: None
) -> None:
    """Not healthy with an empty form. It is read again on the next use, so an update repairs it."""
    schema, says = {**UNUSABLE, **NO_FORM, "missing": (None, "no settingsSchema")}[what]
    described = description(schema)
    if what == "missing":
        del described["settingsSchema"]
    plugin = external(runner, described)
    with listed(plugin) as (client, _):
        health = client.get("/plugins/generate.odd/health").json()
        assert health["status"] == "unavailable"
        shown = views(client)
        reason = shown["generate.odd"]["unavailableReason"]
        assert reason == health["message"]
        assert says in reason and "author" in reason and MARK not in reason
        if says == NOT_AN_OBJECT or what == "missing":
            assert '{"type": "object", "properties": {}}' in reason  # what to send instead
        assert plugin_reaches_outside(plugin)
        with pytest.raises(pl.PluginUnavailableError):
            plugin.check_settings({})
        described["settingsSchema"] = {"type": "object", "properties": {"steps": {"default": 1}}}
        assert plugin.try_describe()
        after = views(client)["generate.odd"]
        assert (after["unavailableReason"], after["defaultSettings"]) == (None, {"steps": 1})


def test_a_real_process_without_a_usable_schema_says_so(tmp_path: Path) -> None:
    (tmp_path / "_odd.py").write_text(PROCESS.replace("SCHEMA", "None"), encoding="utf-8")
    manifest = tmp_path / "odd.plugin.json"
    manifest.write_text(json.dumps({"id": "generate.odd", "runner": "process", "target": "_odd.py:Plugin"}))
    plugin = load_manifest(manifest)
    try:
        assert not plugin.is_described
        assert NOT_AN_OBJECT in (plugin.unavailable_reason or "")
    finally:
        plugin.close()


# ------------------------------------------------------------------ the warning about unknown hints


def hinted(*keys: str) -> dict[str, Any]:
    return {"type": "object", "properties": {"s": {"type": "string", **dict.fromkeys(keys, MARK)}}}


def hint_warnings(caplog: pytest.LogCaptureFixture) -> int:
    """How many warnings about unknown hints there were since the last look."""
    found = sum("unknown extension hint" in r.getMessage() for r in caplog.records)
    caplog.clear()
    return found


def test_every_way_to_register_a_plugin_object_warns_once(caplog: pytest.LogCaptureFixture) -> None:
    registry = pl.PluginRegistry()
    stated = in_process(hinted("x-a"), "generate.stated")
    stated.runner = "in_process"
    registry.add(stated, pl.Source.BUILTIN, "test")
    assert hint_warnings(caplog) == 1
    for _ in range(2):
        registry.register_project_plugin(in_process(hinted("x-a"), "generate.single"), origin="test")
    assert hint_warnings(caplog) == 1


def test_reloads_warn_again_only_for_other_hints(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    registry, keys = pl.PluginRegistry(), ["x-a"]
    registry.register_project_loader(lambda folder: in_process(hinted(*keys)))
    registry.discard_staged(registry.load_project(tmp_path))
    assert hint_warnings(caplog) == 0  # never published
    registry.set_project(tmp_path)
    registry.reload_project()
    registry.reload_project()
    assert hint_warnings(caplog) == 1
    keys.append("x-b")
    registry.reload_project()
    registry.reload_project()
    assert hint_warnings(caplog) == 1


def test_a_plugin_elsewhere_warns_once_when_it_is_registered(caplog: pytest.LogCaptureFixture) -> None:
    plugin = external("process", description(hinted("x-a")))
    plugin.describe()
    pl.PluginRegistry().add(plugin, pl.Source.FOLDER, "test")
    assert hint_warnings(caplog) == 1


def test_a_schema_that_fails_right_after_the_check_does_not_stop_the_registration(
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[int] = []

    def schema() -> Any:
        calls.append(1)
        return hinted() if len(calls) == 1 else broken()

    registry = pl.PluginRegistry()
    registry.add(in_process(schema), pl.Source.BUILTIN, "test")
    assert registry.get("generate.odd") is not None
    assert "cannot be read (RuntimeError)" in caplog.text and MARK not in caplog.text


# ------------------------------------------------------------------ references by the number of an entry


@pytest.mark.parametrize("token", ["\u00b2", "\u0661", "9" * 5000, "01", "-1", "+1", "1_0", "", "2"])
def test_a_reference_to_no_plain_index_is_unresolved(token: str) -> None:
    """The plugin stays, and the assistant asks before its jobs."""
    setting = {"$ref": f"#/anyOf/{token}"}
    schema = {"type": "object", "properties": {"s": setting}, "anyOf": [{"title": "a"}, {"title": "b"}]}
    plugin = external("remote", description(schema))
    plugin.describe()
    for one in (plugin, in_process(schema)):
        assert plugin_reaches_outside(one)
        with listed(one) as (client, _):
            assert views(client)["generate.odd"]["unavailableReason"] is None
    setting["$ref"] = "#/anyOf/1"
    assert not plugin_reaches_outside(in_process(schema))
