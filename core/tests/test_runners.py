"""Plugin runners: a fake plugin in its own process and behind the remote protocol."""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi.testclient import TestClient
from pydantic import BaseModel, ValidationError

from komadirector import plugins as pl
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import CoreState
from komadirector.jobs import JobInfo, JobQueue, JobState
from komadirector.plugins import registry as registry_module
from komadirector.plugins.registry import _import_file
from komadirector.plugins.runners import (
    ExternalPlugin,
    Manifest,
    ProcessPlugin,
    RemotePlugin,
    load_manifest,
)
from komadirector.plugins.server import create_plugin_server

FAKE_PLUGIN = """
import os
import time
from pydantic import BaseModel, Field
from komadirector.plugins import Health, ModelLicence, Result, Role

class Settings(BaseModel):
    steps: int = Field(2, ge=1, le=10, description="How many steps")
    crash: bool = False
    block: bool = False
    fail: bool = False

class Plugin:
    id = "preprocess.fake-tool"
    version = "3.2"
    role = Role.PREPROCESS
    capabilities = frozenset({"batch"})
    settings_schema = Settings
    resource = "gpu"
    uses_seed = False
    model_licence = ModelLicence(name="Model author terms", non_commercial=True)

    def health(self):
        while os.path.exists("hold-health"):  # in the plugin's folder, where its process runs
            open("in-health", "w").close()
            time.sleep(0.01)
        return Health.ok("ready")

    def run(self, job, settings, progress):
        print("noise on stdout must not break the protocol")
        if settings.crash:
            os._exit(3)
        if settings.block:
            progress.report(0, "blocked")  # `wait_running` waits for this
        while settings.block:
            progress.check_cancelled()
            time.sleep(0.01)
        if settings.fail:
            return Result.failure("model refused")
        data = job.input.image.read_bytes()
        out = job.output_dir / "result.bin"
        out.write_bytes(data[::-1])
        for i in range(settings.steps):
            progress.report((i + 1) / settings.steps, f"step {i + 1}")
        data = {"pid": os.getpid(), "connection": os.environ.get("CONNECTION")}
        return Result.success([out], data=data, seed=job.seed, model="tool@3.2")

PLUGINS = [Plugin]
"""


@pytest.fixture
def plugin_folder(tmp_path: Path) -> Path:
    folder = tmp_path / "plugins"
    folder.mkdir()
    (folder / "fake_tool.py").write_text(FAKE_PLUGIN, encoding="utf-8")
    return folder


def write_manifest(folder: Path, name: str, **fields: Any) -> Path:
    path = folder / f"{name}.plugin.json"
    path.write_text(json.dumps(fields), encoding="utf-8")
    return path


def job_queue(*plugins: object) -> JobQueue:
    registry = pl.PluginRegistry()
    registry.load_builtin([lambda: list(plugins)])
    assert registry.problems == [], registry.problems
    return JobQueue(registry, limits={"gpu": 1, "remote": 2})


def submit(queue: JobQueue, plugin_id: str, tmp_path: Path, **settings: Any) -> str:
    image = tmp_path / "input.bin"
    if not image.exists():
        image.write_bytes(b"abc123")
    info = queue.submit(
        plugin_id, pl.PreprocessInput(image=image), output_root=tmp_path / "runs", settings=settings, seed=11
    )
    return info.id


def wait_running(queue: JobQueue, job_id: str) -> None:
    """Waits until a job with `block` is inside the plugin's `run()`.

    The state `RUNNING` is not enough: the queue sets it before it even sends the plugin the run.
    """
    deadline = time.monotonic() + 30
    while (info := queue.get(job_id)).message != "blocked":
        assert time.monotonic() < deadline and not info.finished_at, f"the run did not start: {info}"
        time.sleep(0.01)


# ------------------------------------------------------------------ separate process


@pytest.fixture
def proc_plugin(plugin_folder: Path) -> Iterator[ProcessPlugin]:
    path = write_manifest(
        plugin_folder, "tool", id="preprocess.fake-tool", runner="process", target="fake_tool.py:Plugin"
    )
    plugin = load_manifest(path)
    assert isinstance(plugin, ProcessPlugin)
    yield plugin
    plugin.close()


def test_process_plugin_describes_itself(proc_plugin: ProcessPlugin) -> None:
    p = pl.check_plugin(proc_plugin)
    assert p.version == "3.2" and p.capabilities == frozenset({"batch"})
    assert proc_plugin.resource == "gpu" and proc_plugin.uses_seed is False
    assert proc_plugin.model_licence == pl.ModelLicence(name="Model author terms", non_commercial=True)
    assert proc_plugin.runner == "process" and proc_plugin.loaded
    assert proc_plugin.unavailable_reason is None
    schema = pl.settings_schema(p)
    assert schema["properties"]["steps"]["maximum"] == 10
    assert pl.default_settings(p) == {"steps": 2, "crash": False, "block": False, "fail": False}


def test_process_plugin_health_and_settings(proc_plugin: ProcessPlugin) -> None:
    assert proc_plugin.health() == pl.Health.ok("ready")
    assert pl.validate_settings(pl.check_plugin(proc_plugin), {"steps": "4"}).model_dump()["steps"] == 4
    with pytest.raises(ValidationError) as e:
        pl.validate_settings(pl.check_plugin(proc_plugin), {"steps": 99})
    assert [(err["loc"], err["type"]) for err in e.value.errors()] == [(("steps",), "less_than_equal")]
    with pytest.raises(ValidationError) as e:
        pl.validate_settings(pl.check_plugin(proc_plugin), {"stpes": 1})
    assert e.value.errors()[0]["loc"] == ("stpes",)


def test_process_plugin_runs_a_job(proc_plugin: ProcessPlugin, tmp_path: Path) -> None:
    queue = job_queue(proc_plugin)
    reports: list[float] = []

    def on_event(kind: str, info: JobInfo) -> None:
        if kind == "job.progress":
            reports.append(info.progress)

    queue._on_event = on_event
    info = queue.wait(submit(queue, proc_plugin.id, tmp_path, steps=3), 30)
    assert info.state is JobState.SUCCEEDED, info.error
    assert [p.read_bytes() for p in info.outputs] == [b"321cba"]
    assert info.model == "tool@3.2" and info.seed == 11
    assert info.data["pid"] != __import__("os").getpid()  # it really ran elsewhere
    assert reports and reports[-1] == 1.0


NATIVE_PLUGIN = """
from pydantic import BaseModel
from komadirector.plugins import Health, Result, Role

class Settings(BaseModel):
    pass

class Plugin:
    id = "preprocess.native-import"
    version = "1"
    role = Role.PREPROCESS
    capabilities = frozenset()
    settings_schema = Settings

    def health(self):
        return Health.ok()

    def run(self, job, settings, progress):
        import numpy  # first loaded here, on the run thread, as the built-in OpenCV plugins do

        out = job.output_dir / "sum.txt"
        out.write_text(str(int(numpy.arange(4).sum())))
        return Result.success([out])
"""


def test_a_run_that_loads_a_native_library_does_not_wait_for_the_next_request(
    plugin_folder: Path, tmp_path: Path
) -> None:
    # On Windows the host's main thread blocks reading the stdin pipe between requests; a DLL that
    # queried the standard handles while loading (numpy) used to hang until another request came.
    pytest.importorskip("numpy")
    (plugin_folder / "native_tool.py").write_text(NATIVE_PLUGIN, encoding="utf-8")
    path = write_manifest(
        plugin_folder,
        "native",
        id="preprocess.native-import",
        runner="process",
        target="native_tool.py:Plugin",
    )
    plugin = load_manifest(path)
    try:
        queue = job_queue(plugin)
        info = queue.wait(submit(queue, plugin.id, tmp_path), 60)
        assert info.state is JobState.SUCCEEDED, info.error
        assert info.outputs[0].read_text() == "6"
    finally:
        plugin.close()


def test_process_plugin_cancel_keeps_the_process(proc_plugin: ProcessPlugin, tmp_path: Path) -> None:
    queue = job_queue(proc_plugin)
    job_id = submit(queue, proc_plugin.id, tmp_path, block=True)
    wait_running(queue, job_id)
    queue.cancel(job_id)
    assert queue.wait(job_id, 30).state is JobState.CANCELLED
    assert proc_plugin.loaded
    assert queue.wait(submit(queue, proc_plugin.id, tmp_path), 30).state is JobState.SUCCEEDED


def test_health_and_validate_answer_during_a_long_run(proc_plugin: ProcessPlugin, tmp_path: Path) -> None:
    """a long run must not hold up health checks, settings validation or unloading."""
    queue = job_queue(proc_plugin)
    job_id = submit(queue, proc_plugin.id, tmp_path, block=True)
    wait_running(queue, job_id)

    started = time.monotonic()
    assert proc_plugin.health() == pl.Health.ok("ready")
    assert pl.validate_settings(pl.check_plugin(proc_plugin), {"steps": 3}).model_dump()["steps"] == 3
    assert time.monotonic() - started < 5
    assert queue.get(job_id).state is JobState.RUNNING  # the replies went to the right requests

    started = time.monotonic()
    proc_plugin.close()  # unload does not wait for the run
    assert time.monotonic() - started < 10
    failed = queue.wait(job_id, 30)
    assert failed.state is JobState.FAILED
    assert failed.error is not None and "exited during the run" in failed.error
    assert queue.wait(submit(queue, proc_plugin.id, tmp_path), 30).state is JobState.SUCCEEDED


def test_a_crashing_process_fails_the_job_clearly_and_restarts(
    proc_plugin: ProcessPlugin, tmp_path: Path
) -> None:
    queue = job_queue(proc_plugin)
    failed = queue.wait(submit(queue, proc_plugin.id, tmp_path, crash=True), 30)
    assert failed.state is JobState.FAILED
    assert failed.error is not None and "exited during the run (exit code 3)" in failed.error
    assert not proc_plugin.loaded
    again = queue.wait(submit(queue, proc_plugin.id, tmp_path), 30)
    assert again.state is JobState.SUCCEEDED and proc_plugin.loaded


def test_plugin_failures_come_back_as_failures(proc_plugin: ProcessPlugin, tmp_path: Path) -> None:
    queue = job_queue(proc_plugin)
    info = queue.wait(submit(queue, proc_plugin.id, tmp_path, fail=True), 30)
    assert info.state is JobState.FAILED and info.error == "model refused"


def test_an_early_idle_timer_still_unloads(plugin_folder: Path) -> None:
    # The idle timer may fire before idleSec has passed by time.monotonic (about 15 ms resolution
    # on Windows). Simulate that: the early check must re-arm, not give up for good.
    path = write_manifest(
        plugin_folder,
        "early",
        id="preprocess.fake-tool",
        runner="process",
        target="fake_tool.py",
        idleSec=0.5,
    )
    plugin = load_manifest(path)
    assert isinstance(plugin, ProcessPlugin)
    try:
        assert plugin.loaded
        assert plugin._timer is not None
        plugin._timer.cancel()
        plugin._unload_if_idle()  # fires "early": well before 0.5 s
        assert plugin.loaded
        deadline = time.monotonic() + 10
        while plugin.loaded:
            assert time.monotonic() < deadline, "not unloaded after an early timer"
            time.sleep(0.05)
    finally:
        plugin.close()


def test_an_idle_process_is_unloaded(plugin_folder: Path) -> None:
    path = write_manifest(
        plugin_folder, "idle", id="preprocess.fake-tool", runner="process", target="fake_tool.py", idleSec=0.3
    )
    plugin = load_manifest(path)
    assert isinstance(plugin, ProcessPlugin)
    try:
        assert plugin.loaded
        deadline = time.monotonic() + 10
        while plugin.loaded:
            assert time.monotonic() < deadline, "not unloaded"
            time.sleep(0.05)
        assert plugin.health().status is pl.HealthStatus.OK  # starts again on use
        assert plugin.loaded
    finally:
        plugin.close()


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"python": "Z:/no/such/python.exe", "target": "fake_tool.py"}, "cannot start the plugin process"),
        ({"target": "missing_module_xyz:Plugin"}, "the plugin failed to load: ModuleNotFoundError"),
        ({"target": "fake_tool.py", "id": "preprocess.other-name"}, "the plugin failed to load: LookupError"),
    ],
)
def test_a_process_plugin_that_cannot_start_reports_why(
    plugin_folder: Path, tmp_path: Path, fields: dict[str, Any], reason: str
) -> None:
    manifest = {"id": "preprocess.fake-tool", "runner": "process", **fields}
    plugin = load_manifest(write_manifest(plugin_folder, "broken", **manifest))
    try:
        assert plugin.unavailable_reason is not None and reason in plugin.unavailable_reason
        health = plugin.health()
        assert health.status is pl.HealthStatus.UNAVAILABLE and reason in health.message
        queue = job_queue(plugin)
        with pytest.raises(pl.PluginUnavailableError, match=reason):  # refused at submit (503 in the API)
            submit(queue, plugin.id, tmp_path)
    finally:
        plugin.close()


# ------------------------------------------------------------------ remote


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


class LiveServer:
    def __init__(self, app: Any, port: int) -> None:
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> LiveServer:
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started:
            assert time.monotonic() < deadline, "server did not start"
            time.sleep(0.01)
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.should_exit = True
        self.thread.join(10)


@pytest.fixture
def fake_plugin(plugin_folder: Path) -> object:
    module = _import_file("fake_tool_for_remote", plugin_folder / "fake_tool.py")
    return module.Plugin()


@pytest.fixture(params=["1", "2"], ids=["wire-v1", "wire-v2"])
def remote(
    request: pytest.FixtureRequest,
    fake_plugin: object,
    plugin_folder: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[RemotePlugin]:
    wire_ver: str = request.param
    monkeypatch.setenv("FAKE_TOOL_TOKEN", "s3cret")
    port = free_port()
    with LiveServer(create_plugin_server(fake_plugin, token="s3cret", wire_versions=(wire_ver,)), port):
        path = write_manifest(
            plugin_folder,
            f"remote_v{wire_ver}",
            id="preprocess.fake-tool",
            runner="remote",
            url=f"http://127.0.0.1:{port}",
            tokenEnv="FAKE_TOOL_TOKEN",
            pollSec=0.02,
        )
        plugin = load_manifest(path)
        assert isinstance(plugin, RemotePlugin)
        assert plugin.wire_version == wire_ver
        yield plugin
        plugin.close()


def test_remote_plugin_describes_and_validates(remote: RemotePlugin) -> None:
    p = pl.check_plugin(remote)
    assert p.version == "3.2" and remote.runner == "remote" and remote.unavailable_reason is None
    assert remote.resource == "gpu"  # the plugin's own resource; a manifest `resource` overrides it
    assert remote.model_licence == pl.ModelLicence(name="Model author terms", non_commercial=True)
    assert remote.health() == pl.Health.ok("ready")
    assert pl.validate_settings(pl.check_plugin(remote), {"steps": 5}).model_dump()["steps"] == 5
    with pytest.raises(ValidationError):
        pl.validate_settings(pl.check_plugin(remote), {"steps": 0})


def test_remote_plugin_runs_with_file_transfer(remote: RemotePlugin, tmp_path: Path) -> None:
    queue = job_queue(remote)
    info = queue.wait(submit(queue, remote.id, tmp_path, steps=2), 30)
    assert info.state is JobState.SUCCEEDED, info.error
    assert [p.name for p in info.outputs] == ["result.bin"]
    assert info.outputs[0].parent == info.output_dir and info.outputs[0].read_bytes() == b"321cba"
    failed = queue.wait(submit(queue, remote.id, tmp_path, fail=True), 30)
    assert failed.state is JobState.FAILED and failed.error == "model refused"


def test_remote_plugin_cancel(remote: RemotePlugin, tmp_path: Path) -> None:
    queue = job_queue(remote)
    job_id = submit(queue, remote.id, tmp_path, block=True)
    wait_running(queue, job_id)
    queue.cancel(job_id)
    assert queue.wait(job_id, 30).state is JobState.CANCELLED


def test_closing_a_remote_plugin_lets_running_jobs_finish(remote: RemotePlugin, tmp_path: Path) -> None:
    """`close` must not pull the shared HTTP client from under jobs that are polling."""
    queue = job_queue(remote)
    job_id = submit(queue, remote.id, tmp_path, block=True)
    wait_running(queue, job_id)
    remote.close()  # retires the client in use; the next request makes a new one
    assert remote.health() == pl.Health.ok("ready")
    queue.cancel(job_id)
    assert queue.wait(job_id, 30).state is JobState.CANCELLED  # polling kept working
    assert queue.wait(submit(queue, remote.id, tmp_path), 30).state is JobState.SUCCEEDED


def test_remote_token_problems_are_clear(remote: RemotePlugin, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_TOOL_TOKEN", "wrong")
    health = remote.health()
    assert health.status is pl.HealthStatus.UNAVAILABLE
    assert "rejected the token (check the environment variable FAKE_TOOL_TOKEN)" in health.message
    monkeypatch.delenv("FAKE_TOOL_TOKEN")
    assert "FAKE_TOOL_TOKEN (the plugin's token) is not set" in remote.health().message


def test_an_offline_remote_plugin_reports_a_clear_error_and_recovers(
    fake_plugin: object, plugin_folder: Path, tmp_path: Path
) -> None:
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    path = write_manifest(
        plugin_folder, "offline", id="preprocess.fake-tool", runner="remote", url=url, timeoutSec=2
    )
    plugin = load_manifest(path)
    assert plugin.version == "unknown"
    assert plugin.unavailable_reason is not None and f"cannot reach {url}" in plugin.unavailable_reason
    health = plugin.health()
    assert health.status is pl.HealthStatus.UNAVAILABLE and f"cannot reach {url}" in health.message
    queue = job_queue(plugin)
    with pytest.raises(pl.PluginUnavailableError, match="cannot reach"):
        submit(queue, plugin.id, tmp_path)
    # The service comes back.
    with LiveServer(create_plugin_server(fake_plugin, allow_unauthenticated=True), port):
        assert plugin.health().status is pl.HealthStatus.OK
        assert plugin.version == "3.2"
        assert queue.wait(submit(queue, plugin.id, tmp_path), 30).state is JobState.SUCCEEDED
    plugin.close()


def test_a_remote_service_that_goes_away_mid_job_fails_it_clearly(
    fake_plugin: object, plugin_folder: Path, tmp_path: Path
) -> None:
    port = free_port()
    path = write_manifest(
        plugin_folder,
        "flaky",
        id="preprocess.fake-tool",
        runner="remote",
        url=f"http://127.0.0.1:{port}",
        pollSec=0.02,
    )
    server = LiveServer(create_plugin_server(fake_plugin, allow_unauthenticated=True), port).__enter__()
    plugin = load_manifest(path)
    queue = job_queue(plugin)
    job_id = submit(queue, plugin.id, tmp_path, block=True)
    wait_running(queue, job_id)
    server.__exit__()
    info = queue.wait(job_id, 30)
    assert info.state is JobState.FAILED and info.error is not None
    assert info.error.startswith("PluginUnavailableError: cannot reach")
    plugin.close()


def test_the_reference_server_checks_its_token(fake_plugin: object) -> None:
    with TestClient(create_plugin_server(fake_plugin, token="t")) as c:
        assert c.get("/describe").status_code == 401
        assert (
            c.get("/describe", headers={"Authorization": "Bearer t"}).json()["id"] == "preprocess.fake-tool"
        )
        bad = c.post(
            "/jobs",
            json={"job": {"id": "x", "role": "preprocess", "input": {"image": "nope.png"}}},
            headers={"Authorization": "Bearer t"},
        )
        assert bad.status_code == 400 and "was not uploaded" in bad.text


# ------------------------------------------------------------------ through the registry and the API


def test_manifests_are_discovered_and_shown_in_the_api(plugin_folder: Path) -> None:
    write_manifest(plugin_folder, "tool", id="preprocess.fake-tool", runner="process", target="fake_tool.py")
    write_manifest(
        plugin_folder,
        "cloud",
        id="generate.fake-cloud",
        runner="remote",
        url=f"http://127.0.0.1:{free_port()}",
        timeoutSec=2,
    )
    (plugin_folder / "bad.plugin.json").write_text('{"id": "x", "runner": "ftp"}', encoding="utf-8")
    (plugin_folder / "fake_tool.py").rename(plugin_folder / "_fake_tool.py")  # not an in-process plugin here
    write_manifest(plugin_folder, "tool", id="preprocess.fake-tool", runner="process", target="_fake_tool.py")

    registry = pl.discover(entry_points=False, folders=[plugin_folder])
    try:
        assert {r.plugin.id: pl.runner_of(r.plugin) for r in registry.entries()} == {
            "generate.fake-cloud": "remote",
            "preprocess.fake-tool": "process",
        }
        assert [Path(p.origin).name for p in registry.problems] == ["bad.plugin.json"]
        config = ApiConfig(token="t", allowed_hosts=["testserver"])
        auth = {"Authorization": "Bearer t"}
        with TestClient(create_app(config, CoreState(plugins=registry))) as c:
            views = {v["id"]: v for v in c.get("/plugins", headers=auth).json()["plugins"]}
            tool, cloud = views["preprocess.fake-tool"], views["generate.fake-cloud"]
            assert tool["runner"] == "process" and tool["loaded"] is True and tool["version"] == "3.2"
            assert tool["resource"] == "gpu" and tool["unavailableReason"] is None
            assert cloud["runner"] == "remote" and cloud["version"] == "unknown"
            assert "cannot reach" in cloud["unavailableReason"]
            assert (
                c.get("/plugins/generate.fake-cloud/health", headers=auth).json()["status"] == "unavailable"
            )
            offline = c.post("/plugins/generate.fake-cloud/settings/validate", json={}, headers=auth)
            assert offline.status_code == 503 and offline.json()["error"]["type"] == "PluginUnavailableError"
            assert c.post("/plugins/preprocess.fake-tool/unload", headers=auth).json()["loaded"] is False
    finally:
        registry.close()


# ------------------------------------------------------------------ a target that the core loads as well


TWO_PLUGINS = (
    FAKE_PLUGIN
    + """
class Other(Plugin):
    id = "preprocess.fake-other"

PLUGINS = [Plugin, Other]
"""
)


def discover_warnings(caplog: pytest.LogCaptureFixture, folder: Path) -> tuple[list[str], list[str]]:
    """Discovers `folder`; returns the warnings about targets that the core loads too, and the ids."""
    caplog.clear()
    with caplog.at_level("WARNING", logger="komadirector"):
        registry = pl.discover(entry_points=False, folders=[folder])
    try:
        warnings = [r.getMessage() for r in caplog.records if "the app manages" in r.getMessage()]
        return warnings, [entry.plugin.id for entry in registry.entries()]
    finally:
        registry.close()


def write_process_manifest(folder: Path, target: str, name: str = "tool", plugin: str = "fake-tool") -> Path:
    """Writes a manifest whose process cannot start: discovery needs no process to know the target."""
    return write_manifest(
        folder, name, id=f"preprocess.{plugin}", runner="process", target=target, python="absent/python"
    )


def make_package(folder: Path) -> None:
    (folder / "toolkit").mkdir()
    (folder / "fake_tool.py").rename(folder / "toolkit" / "impl.py")
    (folder / "toolkit" / "__init__.py").write_text("from .impl import PLUGINS\n", encoding="utf-8")


@pytest.mark.parametrize(
    "target",
    ["fake_tool.py", "fake_tool.py:Plugin", "./fake_tool.py", "{folder}/fake_tool.py:Plugin", "fake_tool"],
)
def test_a_process_target_that_the_core_loads_too_is_warned_about(
    plugin_folder: Path, caplog: pytest.LogCaptureFixture, target: str
) -> None:
    write_process_manifest(plugin_folder, target.format(folder=plugin_folder.as_posix()))
    warnings, ids = discover_warnings(caplog, plugin_folder)
    assert len(warnings) == 1
    assert "preprocess.fake-tool" in warnings[0] and "fake_tool.py" in warnings[0]
    assert (
        "credential" in warnings[0] and "`_`" in warnings[0] and "outside the plugins folder" in warnings[0]
    )
    assert str(plugin_folder) not in warnings[0] and plugin_folder.as_posix() not in warnings[0]
    assert ids == ["preprocess.fake-tool"]


@pytest.mark.parametrize(
    "target",
    [
        "toolkit",
        "toolkit:PLUGINS",
        "toolkit/__init__.py",
        "toolkit/impl.py:Plugin",
        "toolkit.impl:Plugin",
        "{folder}/toolkit",
    ],
)
def test_a_process_target_in_a_package_that_the_core_loads_too_is_warned_about(
    plugin_folder: Path, caplog: pytest.LogCaptureFixture, target: str
) -> None:
    make_package(plugin_folder)
    write_process_manifest(plugin_folder, target.format(folder=plugin_folder.as_posix()))
    warnings, _ = discover_warnings(caplog, plugin_folder)
    assert len(warnings) == 1
    assert "preprocess.fake-tool" in warnings[0] and "toolkit" in warnings[0]


def test_a_file_with_two_plugins_and_one_manifest_keeps_both_and_warns_once(
    plugin_folder: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (plugin_folder / "fake_tool.py").write_text(TWO_PLUGINS, encoding="utf-8")
    write_manifest(plugin_folder, "a", id="preprocess.fake-tool", runner="process", target="fake_tool.py")
    warnings, ids = discover_warnings(caplog, plugin_folder)
    assert ids == ["preprocess.fake-other", "preprocess.fake-tool"]
    assert len(warnings) == 1
    assert "preprocess.fake-tool" in warnings[0] and "preprocess.fake-other" not in warnings[0]


def test_two_manifests_for_one_file_give_one_warning(
    plugin_folder: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (plugin_folder / "fake_tool.py").write_text(TWO_PLUGINS, encoding="utf-8")
    write_process_manifest(plugin_folder, "fake_tool.py", "z")  # read after the file
    write_process_manifest(plugin_folder, "fake_tool.py", "a", "fake-other")  # and before it
    warnings, _ = discover_warnings(caplog, plugin_folder)
    assert len(warnings) == 1
    assert "preprocess.fake-other, preprocess.fake-tool" in warnings[0]


def test_a_target_whose_import_fails_in_the_core_is_warned_about(
    plugin_folder: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The core does load it, for example up to the import of a package only its own environment has."""
    (plugin_folder / "fake_tool.py").write_text("raise ImportError('needs torch')\n", encoding="utf-8")
    write_process_manifest(plugin_folder, "fake_tool.py")
    warnings, _ = discover_warnings(caplog, plugin_folder)
    assert len(warnings) == 1 and "needs torch" not in warnings[0]


def test_the_warning_does_not_claim_that_the_code_ran(
    plugin_folder: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (plugin_folder / "fake_tool.py").write_text("def broken(:\n", encoding="utf-8")
    write_process_manifest(plugin_folder, "fake_tool.py")
    warnings, _ = discover_warnings(caplog, plugin_folder)
    assert len(warnings) == 1
    assert "discovery also loads fake_tool.py" in warnings[0] and "runs" not in warnings[0]


@pytest.mark.parametrize(
    ("target", "present"),
    [("tool.py", "tool/__init__.py"), ("tool.extra.py:Plugin", "tool.py"), ("sub/tool", "tool.py")],
)
def test_a_missing_target_file_is_not_taken_for_a_module_of_a_similar_name(
    plugin_folder: Path, caplog: pytest.LogCaptureFixture, target: str, present: str
) -> None:
    (plugin_folder / present).parent.mkdir(exist_ok=True)
    (plugin_folder / "fake_tool.py").rename(plugin_folder / present)
    write_process_manifest(plugin_folder, target)
    assert discover_warnings(caplog, plugin_folder) == ([], ["preprocess.fake-tool"])


def test_a_module_target_means_the_package_when_a_file_has_the_same_name(
    plugin_folder: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """As Python's import does."""
    make_package(plugin_folder)
    (plugin_folder / "toolkit.py").write_text("PLUGINS = []\n", encoding="utf-8")
    write_process_manifest(plugin_folder, "toolkit:PLUGINS")
    warnings, _ = discover_warnings(caplog, plugin_folder)
    assert len(warnings) == 1 and "toolkit.py" not in warnings[0]


def during_the_check(
    monkeypatch: pytest.MonkeyPatch, around: Callable[[Callable[[], None], list[ExternalPlugin]], None]
) -> None:
    """Has `around` run the check for targets the core loads too; it gets the check and the plugins."""
    check: Callable[..., None] = registry_module._warn_of_targets_loaded_here

    def wrapped(*args: Any) -> None:
        around(lambda: check(*args), args[-1])

    monkeypatch.setattr(registry_module, "_warn_of_targets_loaded_here", wrapped)


def test_the_check_for_loaded_targets_does_not_touch_the_file_system(
    plugin_folder: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A target on a slow drive must not delay discovery."""
    touched: list[str] = []

    def around(check: Callable[[], None], declared: list[ExternalPlugin]) -> None:
        def recorded(name: str, real: Callable[..., Any]) -> Callable[..., Any]:
            def call(*args: Any, **kwargs: Any) -> Any:
                touched.append(name)
                return real(*args, **kwargs)

            return call

        with monkeypatch.context() as m:
            for owner, name in ((os, "stat"), (os, "lstat"), (os, "scandir"), (os.path, "realpath")):
                m.setattr(owner, name, recorded(name, getattr(owner, name)))
            check()

    during_the_check(monkeypatch, around)
    write_process_manifest(plugin_folder, "fake_tool.py", "a")
    write_process_manifest(plugin_folder, f"{(tmp_path / 'far' / 'x.py').as_posix()}:Plugin", "b", "fake-b")
    write_process_manifest(plugin_folder, "installed.plugin:Plugin", "c", "fake-c")
    warnings, _ = discover_warnings(caplog, plugin_folder)
    assert touched == []
    assert len(warnings) == 1


def test_a_failure_of_the_check_for_loaded_targets_does_not_end_discovery(
    plugin_folder: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    def around(check: Callable[[], None], declared: list[ExternalPlugin]) -> None:
        manifests = [plugin.manifest for plugin in declared]
        for plugin in declared:
            del plugin.manifest
        try:
            check()
        finally:
            for plugin, manifest in zip(declared, manifests, strict=True):
                plugin.manifest = manifest

    during_the_check(monkeypatch, around)
    write_process_manifest(plugin_folder, "fake_tool.py")
    warnings, ids = discover_warnings(caplog, plugin_folder)
    assert warnings == [] and ids == ["preprocess.fake-tool"]
    assert any("(AttributeError)" in r.getMessage() for r in caplog.records)


def test_no_warning_when_the_core_does_not_load_the_target(
    plugin_folder: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "fake_tool.py").write_text(FAKE_PLUGIN, encoding="utf-8")
    (plugin_folder / "_hidden.py").write_text(FAKE_PLUGIN, encoding="utf-8")
    targets = ["../elsewhere/fake_tool.py", "_hidden.py", "absent.py", "installed_package.plugin:Plugin"]
    for i, target in enumerate(targets):
        write_process_manifest(plugin_folder, target, f"m{i}", f"fake-{i}")
    warnings, ids = discover_warnings(caplog, plugin_folder)
    assert warnings == []
    assert ids == [*(f"preprocess.fake-{i}" for i in range(len(targets))), "preprocess.fake-tool"]


@pytest.mark.parametrize("text", ["{", '{"id": "x"}', '{"id": "preprocess.fake-tool", "runner": "process"}'])
def test_a_broken_manifest_gives_no_warning_and_the_file_still_loads(
    plugin_folder: Path, caplog: pytest.LogCaptureFixture, text: str
) -> None:
    (plugin_folder / "tool.plugin.json").write_text(text, encoding="utf-8")
    assert discover_warnings(caplog, plugin_folder) == ([], ["preprocess.fake-tool"])


def test_external_plugins_need_a_transport() -> None:
    assert issubclass(ProcessPlugin, ExternalPlugin) and issubclass(RemotePlugin, ExternalPlugin)
    assert sys.executable  # process plugins default to the core's interpreter


def test_remote_server_fail_closed_auth(fake_plugin: object, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="a bearer token is required"):
        create_plugin_server(fake_plugin)
    monkeypatch.delenv("KOMADIRECTOR_MISSING_TEST_TOKEN", raising=False)
    with pytest.raises(ValueError, match="not set"):
        create_plugin_server(
            fake_plugin, token_env="KOMADIRECTOR_MISSING_TEST_TOKEN", allow_unauthenticated=True
        )
    monkeypatch.setenv("KOMADIRECTOR_MISSING_TEST_TOKEN", "")
    with pytest.raises(ValueError, match="not set"):
        create_plugin_server(fake_plugin, token_env="KOMADIRECTOR_MISSING_TEST_TOKEN")
    with pytest.raises(ValueError, match="must not be empty"):
        create_plugin_server(fake_plugin, token="")


def test_remote_server_caps_outputs() -> None:
    class Settings(BaseModel):
        outputs: int = 1
        size: int = 2

    class Producer:
        id = "preprocess.producer"
        version = "1.0"
        role = pl.Role.PREPROCESS
        capabilities: frozenset[str] = frozenset()
        settings_schema = Settings

        def health(self) -> pl.Health:
            return pl.Health.ok()

        def run(self, job: pl.Job, settings: Settings, progress: pl.Progress) -> pl.Result:
            paths = []
            for i in range(settings.outputs):
                p = job.output_dir / f"o{i}.bin"
                p.write_bytes(b"x" * settings.size)
                paths.append(p)
            return pl.Result.success(paths)

    app = create_plugin_server(Producer(), allow_unauthenticated=True, max_file_bytes=4, max_files=2)

    def final_state(c: TestClient, settings: dict[str, int]) -> dict[str, Any]:
        r = c.post(
            "/jobs",
            json={
                "job": {"id": "1", "role": "preprocess", "input": {"image": "a.bin"}},
                "settings": settings,
                "files": {"a.bin": "YWI="},
            },
        )
        assert r.status_code == 200, r.text
        job_id = r.json()["jobId"]
        deadline = time.monotonic() + 5
        while True:
            status: dict[str, Any] = c.get(f"/jobs/{job_id}").json()
            if status["state"] != "running":
                return status
            assert time.monotonic() < deadline
            time.sleep(0.01)

    with TestClient(app) as c:
        assert final_state(c, {"outputs": 2, "size": 4})["state"] == "succeeded"
        too_big = final_state(c, {"outputs": 1, "size": 5})
        assert too_big["state"] == "failed" and "exceeds 4 bytes" in too_big["error"]
        too_many = final_state(c, {"outputs": 3, "size": 1})
        assert too_many["state"] == "failed" and "too many outputs" in too_many["error"]


def test_remote_server_enforces_result_ok_and_output_confinement(tmp_path: Path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("do-not-leak", encoding="utf-8")

    class EscapeSettings(BaseModel):
        mode: str = "ok"

    class RoguePlugin:
        id = "preprocess.rogue"
        version = "1.0"
        role = pl.Role.PREPROCESS
        capabilities: frozenset[str] = frozenset()
        settings_schema = EscapeSettings

        def health(self) -> pl.Health:
            return pl.Health.ok()

        def run(self, job: pl.Job, settings: EscapeSettings, progress: pl.Progress) -> pl.Result:
            if settings.mode == "false_ok":
                return pl.Result.failure("refused by model")
            if settings.mode == "escape":
                return pl.Result.success([secret])
            out = job.output_dir / "good.bin"
            out.write_bytes(b"ok")
            return pl.Result.success([out])

    port = free_port()
    with LiveServer(create_plugin_server(RoguePlugin(), allow_unauthenticated=True), port):
        folder = tmp_path / "plugins"
        folder.mkdir()
        manifest = write_manifest(
            folder, "rogue", id="preprocess.rogue", runner="remote", url=f"http://127.0.0.1:{port}"
        )
        remote = load_manifest(manifest)
        queue = job_queue(remote)
        try:
            false_ok = queue.wait(submit(queue, remote.id, tmp_path, mode="false_ok"), 30)
            assert false_ok.state is JobState.FAILED
            assert false_ok.error == "refused by model"

            escaped = queue.wait(submit(queue, remote.id, tmp_path, mode="escape"), 30)
            assert escaped.state is JobState.FAILED
            assert escaped.error is not None and "outside job folder" in escaped.error
        finally:
            remote.close()


def test_remote_server_upload_caps_and_ttl_pruning(fake_plugin: object) -> None:
    app = create_plugin_server(
        fake_plugin, allow_unauthenticated=True, max_file_bytes=4, max_files=1, job_ttl_sec=0.05
    )
    with TestClient(app) as c:
        too_many = c.post(
            "/jobs",
            json={
                "job": {"id": "1", "role": "preprocess", "input": {"image": "a.bin"}},
                "files": {"a.bin": "YWI=", "b.bin": "YWI="},
            },
        )
        assert too_many.status_code == 400 and "too many uploaded files" in too_many.text

        too_big = c.post(
            "/jobs",
            json={
                "job": {"id": "2", "role": "preprocess", "input": {"image": "a.bin"}},
                "files": {"a.bin": "MDEyMzQ1"},  # 6 bytes > 4
            },
        )
        assert too_big.status_code == 400 and "exceeds 4 bytes" in too_big.text

        ok = c.post(
            "/jobs",
            json={
                "job": {"id": "3", "role": "preprocess", "input": {"image": "a.bin"}},
                "files": {"a.bin": "YWI="},
            },
        )
        assert ok.status_code == 200
        job_id = ok.json()["jobId"]
        deadline = time.monotonic() + 5
        # A slow runner may finish and prune the job between polls: a 404 also ends the wait.
        while (r := c.get(f"/jobs/{job_id}")).status_code == 200 and r.json()["state"] == "running":
            assert time.monotonic() < deadline
            time.sleep(0.01)
        time.sleep(0.1)
        # Next poll triggers TTL pruning of finished expired job.
        assert c.get(f"/jobs/{job_id}").status_code == 404


def test_remote_unpack_sanitizes_filenames(tmp_path: Path) -> None:
    plugin = RemotePlugin(Manifest(id="preprocess.fake-tool", runner="remote", url="http://127.0.0.1:9"))
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    res = plugin._unpack(
        {
            "ok": True,
            "files": [{"name": "../../evil.png", "base64": "YWJj"}, {"name": "..", "base64": "ZGVm"}],
        },
        out_dir,
    )
    assert [p.parent.resolve() for p in res.outputs] == [out_dir.resolve(), out_dir.resolve()]
    assert [p.name for p in res.outputs] == ["evil.png", "output1"]
    assert res.outputs[0].read_bytes() == b"abc"
    assert res.outputs[1].read_bytes() == b"def"


# ------------------------------------------------------------------ remote wire v2


def test_remote_wire_v2_negotiation_and_v1_fallback(
    fake_plugin: object, plugin_folder: Path, tmp_path: Path
) -> None:
    # Default server advertises wire v2 (and supports v1 + v2); client negotiates v2.
    port_v2 = free_port()
    with LiveServer(create_plugin_server(fake_plugin, allow_unauthenticated=True), port_v2):
        manifest_v2 = write_manifest(
            plugin_folder,
            "remote_v2",
            id="preprocess.fake-tool",
            runner="remote",
            url=f"http://127.0.0.1:{port_v2}",
            pollSec=0.02,
        )
        remote_v2 = load_manifest(manifest_v2)
        assert isinstance(remote_v2, RemotePlugin)
        try:
            assert remote_v2.wire_version == "2"
            queue = job_queue(remote_v2)
            info = queue.wait(submit(queue, remote_v2.id, tmp_path, steps=1), 30)
            assert info.state is JobState.SUCCEEDED, info.error
            assert [p.read_bytes() for p in info.outputs] == [b"321cba"]
        finally:
            remote_v2.close()

    # v1-only server advertises wireVersion "1" only; client negotiates v1 and works unchanged.
    port_v1 = free_port()
    with LiveServer(
        create_plugin_server(fake_plugin, allow_unauthenticated=True, wire_versions=("1",)), port_v1
    ):
        manifest_v1 = write_manifest(
            plugin_folder,
            "remote_v1",
            id="preprocess.fake-tool",
            runner="remote",
            url=f"http://127.0.0.1:{port_v1}",
            pollSec=0.02,
        )
        remote_v1 = load_manifest(manifest_v1)
        assert isinstance(remote_v1, RemotePlugin)
        try:
            assert remote_v1.wire_version == "1"
            queue = job_queue(remote_v1)
            info = queue.wait(submit(queue, remote_v1.id, tmp_path, steps=1), 30)
            assert info.state is JobState.SUCCEEDED, info.error
            assert [p.read_bytes() for p in info.outputs] == [b"321cba"]
        finally:
            remote_v1.close()


def test_remote_wire_v2_16_frame_clip_round_trip(
    plugin_folder: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from komadirector_fake.motion import FakeCrossfade
    from PIL import Image

    monkeypatch.setenv("CLIP_PLUGIN_TOKEN", "clip-secret")
    cut_a = tmp_path / "cut_a.png"
    cut_b = tmp_path / "cut_b.png"
    Image.new("RGB", (512, 320), (30, 80, 180)).save(cut_a)
    Image.new("RGB", (512, 320), (200, 90, 40)).save(cut_b)

    port = free_port()
    with LiveServer(create_plugin_server(FakeCrossfade(), token="clip-secret"), port):
        manifest = write_manifest(
            plugin_folder,
            "motion_v2",
            id="motion.fake-crossfade",
            runner="remote",
            url=f"http://127.0.0.1:{port}",
            tokenEnv="CLIP_PLUGIN_TOKEN",
            pollSec=0.02,
        )
        remote = load_manifest(manifest)
        assert isinstance(remote, RemotePlugin)
        try:
            assert remote.wire_version == "2"
            queue = job_queue(remote)
            info = queue.submit(
                remote.id,
                pl.MotionInput(cut_a=cut_a, cut_b=cut_b, duration_frames=16, fps=16),
                output_root=tmp_path / "runs",
                settings={"max_width": 512},
            )
            done = queue.wait(info.id, 30)
            assert done.state is JobState.SUCCEEDED, done.error
            assert len(done.outputs) == 1
            clip = done.outputs[0]
            assert clip.parent == done.output_dir and clip.name == "clip.gif"
            with Image.open(clip) as im:
                assert im.size == (512, 320)
                assert getattr(im, "n_frames", 1) == 16
        finally:
            remote.close()


def test_remote_wire_v2_token_auth_on_output_stream(fake_plugin: object) -> None:
    app = create_plugin_server(fake_plugin, token="t")
    auth = {"Authorization": "Bearer t"}
    with TestClient(app) as c:
        # Unauthenticated multipart submit is rejected.
        unauth_submit = c.post(
            "/jobs",
            files=[
                (
                    "payload",
                    (
                        None,
                        json.dumps({"job": {"id": "1", "role": "preprocess", "input": {"image": "f0.bin"}}}),
                        "application/json",
                    ),
                ),
                ("files", ("f0.bin", b"hello", "application/octet-stream")),
            ],
        )
        assert unauth_submit.status_code == 401

        submit_res = c.post(
            "/jobs",
            headers=auth,
            files=[
                (
                    "payload",
                    (
                        None,
                        json.dumps({"job": {"id": "1", "role": "preprocess", "input": {"image": "f0.bin"}}}),
                        "application/json",
                    ),
                ),
                ("files", ("f0.bin", b"hello", "application/octet-stream")),
            ],
        )
        assert submit_res.status_code == 200, submit_res.text
        job_id = submit_res.json()["jobId"]
        deadline = time.monotonic() + 5
        while True:
            st = c.get(f"/jobs/{job_id}", headers=auth).json()
            if st["state"] != "running":
                break
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert st["state"] == "succeeded"
        files = st["result"]["files"]
        assert len(files) == 1 and "base64" not in files[0]
        download_url = files[0]["url"]
        assert download_url == f"/jobs/{job_id}/outputs/0"

        # Output stream requires the Bearer token.
        assert c.get(download_url).status_code == 401
        assert c.get(download_url, headers={"Authorization": "Bearer wrong"}).status_code == 401
        ok_dl = c.get(download_url, headers=auth)
        assert ok_dl.status_code == 200 and ok_dl.content == b"olleh"


def test_remote_wire_v2_upload_and_output_size_caps(fake_plugin: object) -> None:
    app = create_plugin_server(
        fake_plugin, allow_unauthenticated=True, max_file_bytes=4, max_job_bytes=6, max_files=2
    )
    with TestClient(app) as c:
        payload = json.dumps({"job": {"id": "1", "role": "preprocess", "input": {"image": "a.bin"}}})
        too_big = c.post(
            "/jobs",
            files=[
                ("payload", (None, payload, "application/json")),
                ("files", ("a.bin", b"01234", "application/octet-stream")),
            ],
        )
        assert too_big.status_code == 413 and "exceeds 4 bytes" in too_big.text

        too_much_total = c.post(
            "/jobs",
            files=[
                ("payload", (None, payload, "application/json")),
                ("files", ("a.bin", b"0123", "application/octet-stream")),
                ("files", ("b.bin", b"456", "application/octet-stream")),
            ],
        )
        assert too_much_total.status_code == 413 and "exceed 6 bytes" in too_much_total.text

        too_many = c.post(
            "/jobs",
            files=[
                ("payload", (None, payload, "application/json")),
                ("files", ("a.bin", b"a", "application/octet-stream")),
                ("files", ("b.bin", b"b", "application/octet-stream")),
                ("files", ("c.bin", b"c", "application/octet-stream")),
            ],
        )
        assert too_many.status_code == 400 and "too many uploaded files" in too_many.text


def test_old_style_v1_client_works_against_default_server(fake_plugin: object) -> None:
    """An older v1-only core checks wireVersion == '1' and posts JSON; default server stays compatible."""
    import base64

    with TestClient(create_plugin_server(fake_plugin, token="t")) as c:
        auth = {"Authorization": "Bearer t"}
        desc = c.get("/describe", headers=auth).json()
        assert desc["wireVersion"] == "1"
        assert desc["wireVersions"] == ["1", "2"]

        res = c.post(
            "/jobs",
            headers=auth,
            json={
                "job": {"id": "v1-old", "role": "preprocess", "input": {"image": "a.bin"}},
                "settings": {"steps": 1},
                "files": {"a.bin": base64.b64encode(b"abc123").decode("ascii")},
            },
        )
        assert res.status_code == 200, res.text
        job_id = res.json()["jobId"]
        deadline = time.monotonic() + 5
        while True:
            st = c.get(f"/jobs/{job_id}", headers=auth).json()
            if st["state"] != "running":
                break
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert st["state"] == "succeeded"
        files = st["result"]["files"]
        assert len(files) == 1 and base64.b64decode(files[0]["base64"]) == b"321cba"


def test_old_style_v1_remote_client_accepts_default_server(fake_plugin: object, tmp_path: Path) -> None:
    """A v1-only client that only understands wireVersion '1' negotiates v1 against the default server."""

    class OldV1RemotePlugin(RemotePlugin):
        supported_wire_versions = ("1",)

    port = free_port()
    with LiveServer(create_plugin_server(fake_plugin, allow_unauthenticated=True), port):
        manifest = Manifest(
            id="preprocess.fake-tool",
            runner="remote",
            url=f"http://127.0.0.1:{port}",
            poll_sec=0.02,
        )
        old_client = OldV1RemotePlugin(manifest)
        try:
            old_client.describe()
            assert old_client.wire_version == "1"
            queue = job_queue(old_client)
            done = queue.wait(submit(queue, old_client.id, tmp_path, steps=1), 30)
            assert done.state is JobState.SUCCEEDED, done.error
            assert [p.read_bytes() for p in done.outputs] == [b"321cba"]
        finally:
            old_client.close()


def test_remote_wire_v2_rejects_truncated_multipart_body(fake_plugin: object) -> None:
    payload = json.dumps({"job": {"id": "trunc", "role": "preprocess", "input": {"image": "a.bin"}}})
    # Valid payload and file part, but missing the closing `--BOUND--` boundary.
    truncated = (
        b'--BOUND\r\nContent-Disposition: form-data; name="payload"\r\n\r\n'
        + payload.encode("utf-8")
        + b'\r\n--BOUND\r\nContent-Disposition: form-data; name="files"; filename="a.bin"\r\n'
        b"Content-Type: application/octet-stream\r\n\r\nabc"
    )
    with TestClient(create_plugin_server(fake_plugin, allow_unauthenticated=True)) as c:
        res = c.post(
            "/jobs",
            headers={"Content-Type": "multipart/form-data; boundary=BOUND"},
            content=truncated,
        )
        assert res.status_code == 400 and "truncated" in res.text


def test_remote_wire_v2_caps_part_headers(fake_plugin: object) -> None:
    payload = json.dumps({"job": {"id": "hdr", "role": "preprocess", "input": {"image": "a.bin"}}})
    with TestClient(create_plugin_server(fake_plugin, allow_unauthenticated=True)) as c:
        huge_hdr = (
            b'--BOUND\r\nContent-Disposition: form-data; name="payload"\r\n'
            b"X-Pad: " + (b"a" * (20 * 1024)) + b"\r\n\r\n" + payload.encode("utf-8") + b"\r\n--BOUND--\r\n"
        )
        res_big = c.post(
            "/jobs",
            headers={"Content-Type": "multipart/form-data; boundary=BOUND"},
            content=huge_hdr,
        )
        assert res_big.status_code == 400

        extra_headers = b"".join(f"X-H{i}: v\r\n".encode("ascii") for i in range(25))
        many_hdr = (
            b'--BOUND\r\nContent-Disposition: form-data; name="payload"\r\n'
            + extra_headers
            + b"\r\n"
            + payload.encode("utf-8")
            + b"\r\n--BOUND--\r\n"
        )
        res_many = c.post(
            "/jobs",
            headers={"Content-Type": "multipart/form-data; boundary=BOUND"},
            content=many_hdr,
        )
        assert res_many.status_code == 400


def test_closing_file_iterator_releases_even_if_never_iterated(tmp_path: Path) -> None:
    import gc

    from komadirector.plugins.server import _ClosingFileIterator

    sample = tmp_path / "sample.bin"
    sample.write_bytes(b"hello")
    released = 0

    def on_close() -> None:
        nonlocal released
        released += 1

    fp = sample.open("rb")
    it = _ClosingFileIterator(fp, on_close)
    # Drop without ever calling next(): __del__ closes fp and releases the slot once.
    del it
    gc.collect()
    assert fp.closed
    assert released == 1


def test_remote_wire_v2_rejects_oversized_upload_without_full_buffering(fake_plugin: object) -> None:
    import asyncio

    import httpx

    app = create_plugin_server(
        fake_plugin, allow_unauthenticated=True, max_file_bytes=1024, max_job_bytes=2048, max_files=2
    )

    # 1. Early Content-Length rejection before reading body.
    with TestClient(app) as c:
        early = c.post(
            "/jobs",
            headers={
                "Content-Type": "multipart/form-data; boundary=BOUND",
                "Content-Length": str(50 * 1024 * 1024),
            },
            content=b"",
        )
        assert early.status_code == 413 and "exceeds maximum body size" in early.text

    # 2. Streaming chunked multipart upload (no Content-Length) aborts mid-stream without full buffering.
    chunks_yielded = 0
    total_chunks = 40

    async def slow_oversized_body() -> Any:
        nonlocal chunks_yielded
        payload = json.dumps({"job": {"id": "s1", "role": "preprocess", "input": {"image": "a.bin"}}})
        yield (
            b'--BOUND\r\nContent-Disposition: form-data; name="payload"\r\n\r\n'
            + payload.encode("utf-8")
            + b'\r\n--BOUND\r\nContent-Disposition: form-data; name="files"; filename="a.bin"\r\n'
            b"Content-Type: application/octet-stream\r\n\r\n"
        )
        for _ in range(total_chunks):
            chunks_yielded += 1
            yield b"x" * 512
        yield b"\r\n--BOUND--\r\n"

    async def run_stream_test() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            return await ac.post(
                "/jobs",
                headers={"Content-Type": "multipart/form-data; boundary=BOUND"},
                content=slow_oversized_body(),
            )

    resp = asyncio.run(run_stream_test())
    assert resp.status_code == 413 and "exceeds 1024 bytes" in resp.text
    assert chunks_yielded < total_chunks


def test_remote_wire_v2_server_upload_timeout(fake_plugin: object) -> None:
    import asyncio

    import httpx

    app = create_plugin_server(fake_plugin, allow_unauthenticated=True, upload_timeout_sec=0.1)

    async def stalled_body() -> Any:
        yield b'--BOUND\r\nContent-Disposition: form-data; name="payload"\r\n\r\n{'
        await asyncio.sleep(0.3)
        yield b"}\r\n--BOUND--\r\n"

    async def run_timeout_test() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            return await ac.post(
                "/jobs",
                headers={"Content-Type": "multipart/form-data; boundary=BOUND"},
                content=stalled_body(),
            )

    resp = asyncio.run(run_timeout_test())
    assert resp.status_code == 408 and "upload timed out" in resp.text


def test_remote_wire_v2_delete_during_stream_defers_cleanup(
    fake_plugin: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tempfile

    created_dirs: list[Path] = []
    real_mkdtemp = tempfile.mkdtemp

    def track_mkdtemp(*args: Any, **kwargs: Any) -> str:
        d = str(real_mkdtemp(*args, **kwargs))
        created_dirs.append(Path(d))
        return d

    monkeypatch.setattr(tempfile, "mkdtemp", track_mkdtemp)
    app = create_plugin_server(fake_plugin, allow_unauthenticated=True)
    with TestClient(app) as c:
        payload = json.dumps({"job": {"id": "d1", "role": "preprocess", "input": {"image": "a.bin"}}})
        res = c.post(
            "/jobs",
            files=[
                ("payload", (None, payload, "application/json")),
                ("files", ("a.bin", b"x" * 200_000, "application/octet-stream")),
            ],
        )
        assert res.status_code == 200
        job_id = res.json()["jobId"]
        deadline = time.monotonic() + 5
        while True:
            st = c.get(f"/jobs/{job_id}").json()
            if st["state"] != "running":
                break
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert st["state"] == "succeeded"
        assert len(created_dirs) == 1
        job_folder = created_dirs[0]
        assert job_folder.exists()

        download_url = st["result"]["files"][0]["url"]
        with c.stream("GET", download_url) as stream_resp:
            assert stream_resp.status_code == 200
            it = stream_resp.iter_bytes(4096)
            first = next(it)
            assert len(first) > 0
            # Delete while stream is still open: cleanup is deferred until stream closes.
            assert c.delete(f"/jobs/{job_id}").status_code == 200
            rest = b"".join(it)
            assert len(first) + len(rest) == 200_000
        assert not job_folder.exists()


def test_remote_wire_v2_removes_partial_outputs_when_later_output_exceeds_cap(
    plugin_folder: Path, tmp_path: Path
) -> None:
    class MultiSettings(BaseModel):
        pass

    class MultiProducer:
        id = "preprocess.multi"
        version = "1.0"
        role = pl.Role.PREPROCESS
        capabilities: frozenset[str] = frozenset()
        settings_schema = MultiSettings

        def health(self) -> pl.Health:
            return pl.Health.ok()

        def run(self, job: pl.Job, settings: MultiSettings, progress: pl.Progress) -> pl.Result:
            p0 = job.output_dir / "o0.bin"
            p1 = job.output_dir / "o1.bin"
            p0.write_bytes(b"1234")
            p1.write_bytes(b"5678")
            return pl.Result.success([p0, p1])

    port = free_port()
    with LiveServer(create_plugin_server(MultiProducer(), allow_unauthenticated=True), port):
        manifest = write_manifest(
            plugin_folder,
            "multi_capped",
            id="preprocess.multi",
            runner="remote",
            url=f"http://127.0.0.1:{port}",
            pollSec=0.02,
            maxFileBytes=4,
            maxJobBytes=6,
        )
        remote = load_manifest(manifest)
        try:
            queue = job_queue(remote)
            failed = queue.wait(submit(queue, remote.id, tmp_path), 30)
            assert failed.state is JobState.FAILED
            assert failed.error is not None and "exceed 6 bytes" in failed.error
            # Neither o0.bin nor any .part file may remain in output_dir.
            assert not failed.output_dir.exists() or list(failed.output_dir.iterdir()) == []
        finally:
            remote.close()


def test_remote_wire_v2_client_caps_and_unsafe_download_url(
    fake_plugin: object, plugin_folder: Path, tmp_path: Path
) -> None:
    # Client refuses unsafe download URLs so the Bearer token can never leak to another host/path.
    plugin = RemotePlugin(Manifest(id="preprocess.fake-tool", runner="remote", url="http://127.0.0.1:9"))
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    for bad_url in (
        "https://evil.example/steal",
        "//evil.example/steal",
        "/jobs/other-job/outputs/0",
        "/jobs/j1/outputs/../../secret",
    ):
        with pytest.raises(RuntimeError, match="unsafe output download url"):
            plugin._download_outputs(
                "j1",
                {"ok": True, "files": [{"name": "a.bin", "url": bad_url}]},
                out_dir,
            )

    # Client enforces max_file_bytes during streamed download and leaves no .part file behind.
    port = free_port()
    with LiveServer(create_plugin_server(fake_plugin, allow_unauthenticated=True), port):
        manifest = write_manifest(
            plugin_folder,
            "capped_client",
            id="preprocess.fake-tool",
            runner="remote",
            url=f"http://127.0.0.1:{port}",
            pollSec=0.02,
            maxFileBytes=3,
        )
        remote = load_manifest(manifest)
        try:
            queue = job_queue(remote)
            failed = queue.wait(submit(queue, remote.id, tmp_path), 30)
            assert failed.state is JobState.FAILED
            assert failed.error is not None and "exceeds 3 bytes" in failed.error
            assert not list(failed.output_dir.glob("*.part"))
        finally:
            remote.close()


def test_remote_wire_v2_job_time_caps(fake_plugin: object, plugin_folder: Path, tmp_path: Path) -> None:
    # Server-side job_timeout_sec
    port_srv = free_port()
    with LiveServer(
        create_plugin_server(fake_plugin, allow_unauthenticated=True, job_timeout_sec=0.15), port_srv
    ):
        manifest_srv = write_manifest(
            plugin_folder,
            "timeout_srv",
            id="preprocess.fake-tool",
            runner="remote",
            url=f"http://127.0.0.1:{port_srv}",
            pollSec=0.02,
        )
        remote_srv = load_manifest(manifest_srv)
        try:
            queue = job_queue(remote_srv)
            failed = queue.wait(submit(queue, remote_srv.id, tmp_path, block=True), 30)
            assert failed.state is JobState.FAILED
            assert failed.error is not None and "timed out" in failed.error
        finally:
            remote_srv.close()

    # Client-side manifest jobTimeoutSec
    port_cli = free_port()
    with LiveServer(create_plugin_server(fake_plugin, allow_unauthenticated=True), port_cli):
        manifest_cli = write_manifest(
            plugin_folder,
            "timeout_cli",
            id="preprocess.fake-tool",
            runner="remote",
            url=f"http://127.0.0.1:{port_cli}",
            pollSec=0.02,
            jobTimeoutSec=0.15,
        )
        remote_cli = load_manifest(manifest_cli)
        try:
            queue = job_queue(remote_cli)
            failed = queue.wait(submit(queue, remote_cli.id, tmp_path, block=True), 30)
            assert failed.state is JobState.FAILED
            assert failed.error is not None and "timed out" in failed.error
        finally:
            remote_cli.close()


def test_remote_wire_v2_zero_file_multipart_upload(tmp_path: Path) -> None:
    class NoFileSettings(BaseModel):
        msg: str = "hi"

    class NoFilePlugin:
        id = "prompt.no-file"
        version = "1.0"
        role = pl.Role.PROMPT
        capabilities: frozenset[str] = frozenset()
        settings_schema = NoFileSettings

        def health(self) -> pl.Health:
            return pl.Health.ok()

        def run(self, job: pl.Job, settings: NoFileSettings, progress: pl.Progress) -> pl.Result:
            return pl.Result.success([], data={"prompt": settings.msg})

    # Verify multipart with zero file parts is accepted by server.
    app = create_plugin_server(NoFilePlugin(), allow_unauthenticated=True)
    with TestClient(app) as c:
        res = c.post(
            "/jobs",
            files=[
                (
                    "payload",
                    (
                        None,
                        json.dumps(
                            {
                                "job": {
                                    "id": "1",
                                    "role": "prompt",
                                    "input": {"cut_a": "a.png", "cut_b": "b.png"},
                                },
                                "settings": {"msg": "ok"},
                            }
                        ),
                        "application/json",
                    ),
                )
            ],
        )
        # Missing files fails cleanly with 400 ("was not uploaded"), proving multipart parsing ran.
        assert res.status_code == 400 and "was not uploaded" in res.text


def test_restart_when_idle_waits_for_the_run(proc_plugin: ProcessPlugin, tmp_path: Path) -> None:
    """a connection change restarts a process plugin for the next job, never during a run."""
    queue = job_queue(proc_plugin)
    first = queue.wait(submit(queue, proc_plugin.id, tmp_path), 30)
    assert first.state is JobState.SUCCEEDED and proc_plugin.loaded
    old_pid = first.data["pid"]

    proc_plugin.restart_when_idle()  # idle: stops at once
    assert not proc_plugin.loaded

    job_id = submit(queue, proc_plugin.id, tmp_path, block=True)
    wait_running(queue, job_id)
    running = proc_plugin._proc
    proc_plugin.restart_when_idle()  # busy: only marked
    # The process still answers, and the end of another request does not stop it under the run.
    assert proc_plugin.health() == pl.Health.ok("ready")
    assert proc_plugin.loaded and proc_plugin._proc is running
    assert queue.get(job_id).state is JobState.RUNNING
    queue.cancel(job_id)
    assert queue.wait(job_id, 30).state is JobState.CANCELLED
    deadline = time.monotonic() + 10
    while proc_plugin.loaded:  # stopped once the run was over
        assert time.monotonic() < deadline
        time.sleep(0.02)

    again = queue.wait(submit(queue, proc_plugin.id, tmp_path), 30)
    assert again.state is JobState.SUCCEEDED and again.data["pid"] != old_pid
    proc_plugin.restart_when_idle()
    assert not proc_plugin.loaded


class HeldRun:
    """A job that is `RUNNING` while its run request is held back until `send` is set."""

    def __init__(
        self, plugin: ProcessPlugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **settings: Any
    ) -> None:
        self.send, entered, send_run = threading.Event(), threading.Event(), plugin._run_call

        def late(*args: Any) -> Any:
            entered.set()
            assert self.send.wait(30)
            return send_run(*args)

        monkeypatch.setattr(plugin, "_run_call", late)
        self.queue = job_queue(plugin)
        self.id = submit(self.queue, plugin.id, tmp_path, **settings)
        assert entered.wait(30)
        assert self.queue.get(self.id).state is JobState.RUNNING
        assert plugin._proc is not None  # started to validate the settings
        self.old = plugin._proc

    def wait(self) -> JobInfo:
        return self.queue.wait(self.id, 30)


def test_a_restart_before_the_run_is_sent_gives_the_job_a_new_process(
    proc_plugin: ProcessPlugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """a job is `RUNNING` before its plugin gets the run. A connection change in between stops the
    idle process, and the job runs in a new one with the new environment."""
    job = HeldRun(proc_plugin, tmp_path, monkeypatch)
    try:
        proc_plugin.restart_when_idle()
        assert not proc_plugin.loaded
    finally:
        job.send.set()
    assert job.wait().state is JobState.SUCCEEDED
    assert proc_plugin.loaded and proc_plugin._proc is not job.old


class GapLock:
    """The plugin's lock, but once `armed`, `in_gap` runs right after this thread has released it."""

    def __init__(self, lock: Any, in_gap: Callable[[], None]) -> None:
        self._lock, self._in_gap = lock, in_gap
        self._owner = threading.get_ident()
        self._depth = 0
        self.armed = False

    def __enter__(self) -> None:
        self._lock.acquire()
        if threading.get_ident() == self._owner:
            self._depth += 1

    def __exit__(self, *exc: object) -> None:
        mine = threading.get_ident() == self._owner
        self._depth -= mine
        self._lock.release()
        if mine and self.armed and self._depth == 0:
            self.armed = False
            self._in_gap()


@pytest.mark.parametrize("stopped_by", ["the change", "the end of a health check"])
def test_a_run_sent_while_an_idle_process_is_stopped_is_not_interrupted(
    proc_plugin: ProcessPlugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stopped_by: str
) -> None:
    """A: the run arrives right after the decision to stop the idle process."""
    job = HeldRun(proc_plugin, tmp_path, monkeypatch)
    sent = threading.Event()
    open_, finish, check = proc_plugin._open, proc_plugin._finish, proc_plugin._check

    def opened(message: dict[str, Any]) -> Any:
        call = open_(message)
        if message["op"] == "run":
            sent.set()
        return call

    def in_gap() -> None:
        job.send.set()
        assert sent.wait(30)

    gap = GapLock(proc_plugin._lock, in_gap)
    monkeypatch.setattr(proc_plugin, "_open", opened)
    monkeypatch.setattr(proc_plugin, "_lock", gap)
    if stopped_by == "the change":
        gap.armed = True
        proc_plugin.restart_when_idle()
    else:
        main = threading.get_ident()

        def changed(call: Any, reply: Any, during: str) -> dict[str, Any]:
            if "health" in during:
                proc_plugin.restart_when_idle()  # the check is still open: only marked
            return check(call, reply, during)

        def finished(call: Any, **kwargs: Any) -> None:
            gap.armed = threading.get_ident() == main
            finish(call, **kwargs)

        monkeypatch.setattr(proc_plugin, "_check", changed)
        monkeypatch.setattr(proc_plugin, "_finish", finished)
        assert proc_plugin.health() == pl.Health.ok("ready")
    assert sent.is_set()
    info = job.wait()
    assert info.state is JobState.SUCCEEDED, info.error
    assert proc_plugin._proc is not job.old and job.old.wait(10) == 0


@pytest.fixture
def release() -> threading.Event:
    return threading.Event()


@pytest.fixture
def run_beside_old(
    proc_plugin: ProcessPlugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, release: threading.Event
) -> Iterator[Callable[..., tuple[HeldRun, threading.Thread]]]:
    """Sends a run after a connection change, while a health check of the old process is open: the job and
    the thread of that check. It is open until `release` is set, on the core's side only, so the old
    process could take the run; with `hung`, that process itself hangs until `hold-health` is removed."""
    hold, entered = proc_plugin.folder / "hold-health", threading.Event()
    in_health, check_reply = proc_plugin.folder / "in-health", proc_plugin._check

    def checked(call: Any, reply: Any, during: str) -> dict[str, Any]:
        if "health" in during:
            entered.set()
            assert release.wait(60)
        return check_reply(call, reply, during)

    def start(*, hung: bool = False, **settings: Any) -> tuple[HeldRun, threading.Thread]:
        monkeypatch.setenv("CONNECTION", "old")
        proc_plugin.restart_when_idle()  # the process that described the plugin has no value yet
        job = HeldRun(proc_plugin, tmp_path, monkeypatch, **settings)
        if hung:
            hold.touch()
        else:
            monkeypatch.setattr(proc_plugin, "_check", checked)
        check = threading.Thread(target=proc_plugin.health, daemon=True)
        check.start()
        deadline = time.monotonic() + 30
        while not (in_health.exists() if hung else entered.is_set()):
            assert time.monotonic() < deadline, "the health check did not reach the plugin"
            time.sleep(0.01)
        monkeypatch.setenv("CONNECTION", "new")
        proc_plugin.restart_when_idle()
        assert proc_plugin._proc is job.old  # still answering
        job.send.set()
        return job, check

    yield start
    release.set()
    hold.unlink(missing_ok=True)


def test_a_run_after_a_change_never_uses_the_old_environment(
    proc_plugin: ProcessPlugin,
    tmp_path: Path,
    run_beside_old: Callable[..., tuple[HeldRun, threading.Thread]],
    release: threading.Event,
) -> None:
    """B: an open health check keeps the old process, but the run does not join it."""
    job, check = run_beside_old()
    info = job.wait()
    assert info.state is JobState.SUCCEEDED, info.error
    assert info.data["connection"] == "new"
    new = proc_plugin._proc
    assert new is not job.old and job.old.poll() is None and check.is_alive()

    # Cancel reaches the run in the new process, and the old one goes on.
    blocked = submit(job.queue, proc_plugin.id, tmp_path, block=True)
    wait_running(job.queue, blocked)
    job.queue.cancel(blocked)
    assert job.queue.wait(blocked, 30).state is JobState.CANCELLED
    assert job.old.poll() is None

    release.set()
    check.join(30)
    assert job.old.wait(10) == 0  # stopped once its last request was answered
    assert proc_plugin._proc is new and proc_plugin.loaded


def test_unload_ends_the_old_process_and_the_new_one(
    proc_plugin: ProcessPlugin, run_beside_old: Callable[..., tuple[HeldRun, threading.Thread]]
) -> None:
    """also the way the core stops its plugins. The old process hangs, so it has to be killed."""
    job, check = run_beside_old(hung=True, block=True)
    wait_running(job.queue, job.id)
    new = proc_plugin._proc
    assert new is not None and new is not job.old and job.old.poll() is None
    proc_plugin.close()
    assert new.poll() is not None and job.old.poll() is not None
    info = job.wait()
    assert info.state is JobState.FAILED
    assert info.error is not None and "exited during the run" in info.error
    check.join(30)
    assert not check.is_alive() and not proc_plugin.loaded and not proc_plugin._old


def test_a_change_reaches_every_plugin_before_the_wait_for_one(
    proc_plugin: ProcessPlugin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """a job of the second plugin starts while the first one's old process is waited for."""
    folder = proc_plugin.folder
    (folder / "other_tool.py").write_text(FAKE_PLUGIN.replace("fake-tool", "fake-tool2"), encoding="utf-8")
    monkeypatch.setenv("CONNECTION", "old")
    path = write_manifest(
        folder, "other", id="preprocess.fake-tool2", runner="process", target="other_tool.py:Plugin"
    )
    other = load_manifest(path)
    assert isinstance(other, ProcessPlugin)
    try:
        assert proc_plugin.loaded and other.loaded  # both idle
        registry = pl.PluginRegistry()
        registry.load_builtin([lambda: [proc_plugin, other]])
        assert [r.plugin.id for r in registry.entries()] == [proc_plugin.id, other.id]
        queue, end = JobQueue(registry), proc_plugin._end
        infos: list[JobInfo] = []

        def slow_end(*procs: Any) -> None:
            infos.append(queue.wait(submit(queue, other.id, tmp_path), 30))
            end(*procs)

        monkeypatch.setattr(proc_plugin, "_end", slow_end)
        monkeypatch.setenv("CONNECTION", "new")
        CoreState(plugins=registry).restart_process_plugins()
        (info,) = infos
        assert info.state is JobState.SUCCEEDED, info.error
        assert info.data["connection"] == "new"
        assert not proc_plugin.loaded and not other._old  # both old processes are gone
    finally:
        other.close()
