"""The `network` flag of a plugin on its way to the assistant's permission check.

Most tests ask a real process or a real plugin server for the description, so they cover the whole way:
the plugin's class, `wire.describe`, the host or server, the proxy, the core's `plugin_external` and the
decision of each mode.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel
from test_assistant_approvals import GENERATE, make_ready

from komadirector import plugins as pl
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import CoreState
from komadirector.assistant.permissions import PermissionMode, plugin_reaches_outside, reaches_outside
from komadirector.jobs import JobQueue, JobState
from komadirector.plugins import wire
from komadirector.plugins.runners import ExternalPlugin, Manifest, ProcessPlugin, RemotePlugin, load_manifest
from komadirector.plugins.server import create_plugin_server

PLUGIN_ID = "generate.net-test"
SCHEMA: dict[str, Any] = {"type": "object", "properties": {"steps": {"type": "integer", "default": 1}}}

PLUGIN = """
from pydantic import BaseModel
from komadirector.plugins import Health, Result, Role

class Settings(BaseModel):
    steps: int = 1

class Plugin:
    id = "generate.net-test"
    version = "1.0"
    role = Role.GENERATE
    capabilities = frozenset({"two_references"})
    settings_schema = Settings
    resource = "RESOURCE"
    NETWORK

    def health(self):
        return Health.ok("ready")

    def run(self, job, settings, progress):
        out = job.output_dir / "out.png"
        out.write_bytes(b"x")
        return Result.success([out])

PLUGINS = [Plugin]
"""

TRUE, FALSE, UNDECLARED, WRONG = "network = True", "network = False", "pass", "network = 'no'"

LoadPlugin = Callable[..., ProcessPlugin]


def write_plugin(folder: Path, network: str, resource: str = "cpu") -> None:
    source = PLUGIN.replace("NETWORK", network).replace("RESOURCE", resource)
    (folder / "_net.py").write_text(source, encoding="utf-8")


@pytest.fixture
def load(tmp_path: Path) -> Iterator[LoadPlugin]:
    """Loads the test plugin in its own process and stops the process at the end."""
    loaded: list[ExternalPlugin] = []

    def _load(network: str, pool: str = "cpu", **manifest: Any) -> ProcessPlugin:
        write_plugin(tmp_path, network, pool)
        path = tmp_path / "net.plugin.json"
        fields = {"id": PLUGIN_ID, "runner": "process", "target": "_net.py:Plugin", **manifest}
        path.write_text(json.dumps(fields), encoding="utf-8")
        plugin = load_manifest(path)
        loaded.append(plugin)
        assert isinstance(plugin, ProcessPlugin) and plugin.is_described, plugin.unavailable_reason
        return plugin

    yield _load
    for plugin in loaded:
        plugin.close()


def registry_of(plugin: object) -> pl.PluginRegistry:
    registry = pl.PluginRegistry()
    registry.load_builtin([lambda: [plugin]])
    assert registry.problems == [], registry.problems
    return registry


def grant_status(plugin: object, mode: PermissionMode, always: bool) -> tuple[str, bool]:
    """What the running app does with a generate call on `plugin`: the approval entry's status
    (`pending` when the user is asked) and its `external` mark."""

    async def exercise() -> tuple[str, bool]:
        asked = asyncio.Event()

        def publish(event: dict[str, Any]) -> None:
            if event.get("type") == "assistant.entry" and event["entry"]["status"] == "pending":
                asked.set()

        state = CoreState(plugins=registry_of(plugin))
        create_app(ApiConfig(token="t", allowed_hosts=["testserver"]), state)
        service = state.assistant
        service._publish = publish  # type: ignore[method-assign,assignment]
        make_ready(service)
        service.set_mode(mode)
        if always:
            service._always_tools.add("generate_candidates")
        task = asyncio.create_task(
            service.request_grant("generate_candidates", {**GENERATE, "plugin": PLUGIN_ID})
        )
        waiting = asyncio.create_task(asked.wait())
        done, _ = await asyncio.wait({task, waiting}, timeout=30, return_when=asyncio.FIRST_COMPLETED)
        assert done, "neither asked nor decided"
        entry = service._entries[-1]
        status, external = entry.status, entry.external
        for pending in (task, waiting):
            pending.cancel()
        await asyncio.gather(task, waiting, return_exceptions=True)
        return status, external

    return asyncio.run(exercise())


@pytest.mark.parametrize("resource", ["cpu", "gpu", "remote"])
@pytest.mark.parametrize("network", [TRUE, FALSE, UNDECLARED, WRONG])
def test_a_process_plugin_asks_unless_it_says_it_stays_local(
    load: LoadPlugin, network: str, resource: str
) -> None:
    """Only an explicit `network = False` on a local pool lets Auto or Always allow start the job."""
    plugin = load(network, resource)
    assert plugin.network is {TRUE: True, FALSE: False}.get(network)
    local = network == FALSE and resource != "remote"
    assert plugin_reaches_outside(plugin) is not local
    for always in (False, True):
        assert grant_status(plugin, "plan", always) == ("refused", False)
        assert grant_status(plugin, "auto", always) == (("auto", False) if local else ("pending", True))
    assert grant_status(plugin, "manual", False) == ("pending", not local)
    assert grant_status(plugin, "manual", True) == (("auto", False) if local else ("pending", True))


def test_a_manifest_with_a_local_pool_does_not_hide_the_flag(load: LoadPlugin) -> None:
    plugin = load(TRUE, "remote", resource="cpu")
    assert plugin.resource == "cpu"
    assert plugin_reaches_outside(plugin) is True


def described(kind: str, **fields: Any) -> ExternalPlugin:
    """A proxy with a hand-made description, as a plugin host of another version could send."""
    desc = {
        "wireVersion": wire.WIRE_VERSION,
        "contractVersion": pl.CONTRACT_VERSION,
        "id": PLUGIN_ID,
        "version": "1.0",
        "role": "generate",
        "capabilities": [],
        "resource": "cpu",
        "settingsSchema": SCHEMA,
        **fields,
    }
    proxy: ExternalPlugin
    if kind == "process":
        proxy = ProcessPlugin(Manifest(id=PLUGIN_ID, runner="process", target="x:Plugin"), Path("."))
    else:
        proxy = RemotePlugin(
            Manifest(id=PLUGIN_ID, runner="remote", url="http://127.0.0.1:9", resource="cpu")
        )
    proxy._describe_call = lambda: desc  # type: ignore[method-assign]
    proxy.describe()
    return proxy


@pytest.mark.parametrize("value", [None, 0, 1, "", "false", "no", [], {}, 0.0])
def test_a_flag_of_a_wrong_type_is_unknown_and_asks(value: Any) -> None:
    proxy = described("process", network=value)
    assert proxy.network is None
    assert plugin_reaches_outside(proxy) is True


def test_a_missing_or_wrong_flag_is_logged_without_its_value(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="komadirector.plugins.runners"):
        described("process")
        described("process", network="PRIVATE_VALUE")
        described("process", network=False)
        described("process", network=True)
        described("remote")  # always external: nothing to say
    assert [r.getMessage() for r in caplog.records] == [
        f"plugin {PLUGIN_ID} describes no network flag (treated as external)",
        f"plugin {PLUGIN_ID} describes a network flag of type str, not a boolean (treated as external)",
    ]


def test_a_remote_plugin_is_external_whatever_it_says() -> None:
    """Its files leave the computer even when the plugin itself, on its server, uses no network."""
    for fields in ({}, {"network": False}, {"network": True}):
        proxy = described("remote", **fields)
        assert proxy.network is True
        assert plugin_reaches_outside(proxy) is True


def test_an_undescribed_plugin_has_no_known_flag() -> None:
    proxy = ProcessPlugin(Manifest(id=PLUGIN_ID, runner="process", target="x:Plugin"), Path("."))
    assert proxy.network is None
    assert plugin_reaches_outside(proxy) is True


class _Settings(BaseModel):
    steps: int = 1


class _Native:
    id = PLUGIN_ID
    version = "1.0"
    role = pl.Role.GENERATE
    capabilities: frozenset[str] = frozenset()
    settings_schema = _Settings

    def health(self) -> pl.Health:
        return pl.Health.ok()

    def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
        return pl.Result.success([])


@pytest.mark.parametrize(
    ("flag", "sent", "asks"),
    [({}, None, False), ({"network": False}, False, False), ({"network": True}, True, True)]
    + [({"network": wrong}, None, True) for wrong in (None, 0, "", "no", object())],
)
def test_an_in_process_plugin_and_what_a_server_sends(flag: dict[str, Any], sent: Any, asks: bool) -> None:
    """In process, no flag means False as documented, but a value of a wrong type asks. Served, only a
    declared boolean is sent: the flag is left out otherwise, never filled in as False."""
    plugin = _Native()
    vars(plugin).update(flag)
    assert plugin_reaches_outside(plugin) is asks
    with TestClient(create_plugin_server(pl.check_plugin(plugin), token="t")) as client:
        body = client.get("/describe", headers={"Authorization": "Bearer t"}).json()
    assert body.get("network") is sent
    assert ("network" in body) is (sent is not None)


def test_a_proxy_served_again_keeps_an_unknown_flag_unknown() -> None:
    assert "network" not in wire.describe(pl.check_plugin(described("process")))
    assert wire.describe(pl.check_plugin(described("process", network=False)))["network"] is False
    assert wire.describe(pl.check_plugin(described("remote", network=False)))["network"] is True


def test_reaches_outside_takes_only_false_as_local() -> None:
    assert reaches_outside("process", "gpu", SCHEMA, False) is False
    assert reaches_outside("process", "gpu", SCHEMA, True) is True
    assert reaches_outside("process", "gpu", SCHEMA, None) is True


# ------------------------------------------------------------------ a kept description of a changed plugin


def submit(queue: JobQueue, tmp_path: Path) -> str:
    image = tmp_path / "in.png"
    image.write_bytes(b"x")
    return queue.submit(
        PLUGIN_ID, pl.GenerateInput(cut_a=image, cut_b=image), output_root=tmp_path / "runs", settings={}
    ).id


@pytest.mark.parametrize("network", [TRUE, UNDECLARED, WRONG])
def test_a_kept_description_does_not_hide_a_changed_flag(
    load: LoadPlugin, tmp_path: Path, network: str, caplog: pytest.LogCaptureFixture
) -> None:
    """The description outlives the process. A plugin updated in between may use the network now: a job
    let through on the old `network = False` never runs, nor does one that was queued with it."""
    plugin = load(FALSE)
    queue = JobQueue(registry_of(plugin), limits={"cpu": 1})
    assert queue.wait(submit(queue, tmp_path), 60).state is JobState.SUCCEEDED

    plugin.restart_when_idle()
    write_plugin(tmp_path, network)
    assert plugin_reaches_outside(plugin) is False  # what the core last heard
    held = plugin._run_lock
    with held:  # both are submitted while the old description is in force
        first, second = submit(queue, tmp_path), submit(queue, tmp_path)
    for job in (first, second):
        info = queue.wait(job, 60)
        assert info.state is JobState.FAILED
        assert info.error is not None and "may now use the network" in info.error
    assert plugin.network is (True if network == TRUE else None)
    assert plugin_reaches_outside(plugin) is True
    assert grant_status(plugin, "auto", True) == ("pending", True)
    assert any("no longer says it stays off the network" in r.getMessage() for r in caplog.records)

    # Submitted with the new description (the user was asked): it runs.
    assert queue.wait(submit(queue, tmp_path), 60).state is JobState.SUCCEEDED


def test_a_changed_plugin_that_cannot_be_described_again_asks(
    load: LoadPlugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin = load(FALSE)
    queue = JobQueue(registry_of(plugin), limits={"cpu": 1})
    plugin.restart_when_idle()
    write_plugin(tmp_path, TRUE)

    def broken() -> dict[str, Any]:
        raise pl.PluginUnavailableError("gone")

    monkeypatch.setattr(plugin, "_describe_call", broken)
    assert queue.wait(submit(queue, tmp_path), 60).state is JobState.FAILED
    assert plugin.is_described is False
    assert plugin_reaches_outside(plugin) is True


def test_a_plugin_that_stays_local_runs_after_a_restart(load: LoadPlugin, tmp_path: Path) -> None:
    plugin = load(FALSE)
    queue = JobQueue(registry_of(plugin), limits={"cpu": 1})
    plugin.restart_when_idle()
    info = queue.wait(submit(queue, tmp_path), 60)
    assert info.state is JobState.SUCCEEDED, info.error
