"""A job let through without the user's consent to an external one runs only while its plugin is still local.

The plugins run in real processes and are updated on disk as a user would update them; the calls go
through the API the assistant's tools use. Every plugin notes its runs in a file, so "it did not run" is
read from the plugin's side.
"""

from __future__ import annotations

import json
import shutil
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel
from test_approval_rules import Desk
from test_project_opening import AUTH, TOKEN

from komadirector import plugins as pl
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import CoreState
from komadirector.assistant.grants import generate_job, prompt_job
from komadirector.assistant.permissions import local_facts, plugin_reaches_outside
from komadirector.jobs import JobQueue, JobState
from komadirector.plugins.runners import ProcessPlugin, load_manifest

PLUGIN = """
import os
from pathlib import Path
from pydantic import BaseModel, Field, model_validator
from komadirector.plugins import Health, Result, Role

class Settings(BaseModel):
    steps: int = 1
    SETTING

class Plugin:
    id = "ID"
    version = "1.0"
    role = Role("ROLE")
    capabilities = frozenset({"two_references"})
    settings_schema = Settings
    resource = "POOL"
    NETWORK

    def health(self):
        return Health.ok("ready")

    def run(self, job, settings, progress):
        with Path(__file__).with_name("ran.txt").open("a") as ran:
            ran.write("x")
        if self.role is Role.PROMPT:
            return Result.success(data={"prompt": "drafted"})
        out = job.output_dir / "out.png"
        out.write_bytes(b"x")
        return Result.success([out])
"""

LOCAL = {"NETWORK": "network = False", "POOL": "cpu", "SETTING": "pass"}
CHANGES: dict[str, dict[str, str]] = {
    "flag": {"NETWORK": "network = True"},
    "flag gone": {"NETWORK": "pass"},
    "flag of a wrong type": {"NETWORK": "network = 'no'"},
    "pool": {"POOL": "remote"},
    "secret setting": {"SETTING": 'key: str = Field("KEY", json_schema_extra={"x-komadirector": "env-var"})'},
    "unknown hint": {"SETTING": 'to: str = Field("", json_schema_extra={"x-new": 1})'},
}
TOOLS = {"generate_candidates": "generate", "draft_gap_prompt": "prompt"}
# Each kind of fact with both tools and both automatic ways; the other changes of a kind once.
CASES = [(t, how, c) for c in ("flag", "pool", "secret setting") for t in TOOLS for how in ("auto", "always")]
CASES += [("generate_candidates", "auto", c) for c in ("flag gone", "flag of a wrong type", "unknown hint")]
# Every change, tools and ways in turn: what the queue and the plugin's process do does not depend on them.
IN_TURN = list(
    zip(CHANGES, list(TOOLS) * 3, ["auto", "always", "always", "auto", "auto", "always"], strict=True)
)


class Bench:
    """An open project, its assistant and one process plugin for `tool`, which can be updated on disk."""

    def __init__(self, folder: Path, desk: Desk, tool: str, plugin: ProcessPlugin) -> None:
        self.folder, self.desk, self.tool, self.plugin = folder, desk, tool, plugin
        after, before = desk.ids[:2]
        self.ends = {"after": after, "before": before, "plugin_id": plugin.id}
        desk.call(tool, **self.ends)  # allowed by hand: shows what the tool sends
        self.args = desk.api.asked[-1][1]
        (folder / "ran.txt").unlink()

    @property
    def ran(self) -> int:
        """How often the plugin ran since the start of the test."""
        path = self.folder / "ran.txt"
        return len(path.read_text()) if path.exists() else 0

    def update(self, **changed: str) -> None:
        """Put another version of the plugin on disk; its next process has it."""
        write_plugin(self.folder, self.plugin.id, TOOLS[self.tool], **changed)
        self.plugin.restart_when_idle()

    def grant(self) -> tuple[str, str, bool]:
        """A grant for the tool's call, with its entry's status and `external` mark."""
        r = self.desk.approve(self.tool, self.args)
        assert r.status_code == 200 and r.json()["granted"], r.text
        entry = self.desk.service._entries[-1]
        return r.json()["grant"], entry.status, entry.external

    def grant_of_a_local_job(self, grant: str) -> str:
        """A fresh grant with the facts an earlier local one has, as one issued before the change."""
        fresh = self.grant()[0]
        grants = self.desk.service._grants
        grants[fresh].external_consent, grants[fresh].local_only = False, grants[grant].local_only
        return fresh

    @property
    def body(self) -> dict[str, Any]:
        return generate_job(self.args) if self.tool == "generate_candidates" else prompt_job(self.args)

    def send(self, grant: str) -> Any:
        return self.desk.send(grant, "POST", "/jobs", self.body)

    def finished(self, job: dict[str, Any]) -> dict[str, Any]:
        """The job when it has ended; fails when the queue does not get to it."""
        end = time.monotonic() + 60
        while time.monotonic() < end:
            seen: dict[str, Any] = self.desk.user("GET", f"/jobs/{job['id']}")
            if seen["state"] in ("succeeded", "failed", "cancelled"):
                return seen
            time.sleep(0.02)
        raise AssertionError("the job never ended")

    def assert_refused(self, r: Any) -> None:
        assert (r.status_code, r.json()["error"]["type"]) == (409, "PluginChangedError"), r.text
        assert "can be started again" in r.json()["error"]["message"]

    def assert_user_job_runs(self) -> None:
        """A job started in the UI has no limit; that it ends also shows the queue is not stuck."""
        before = self.ran
        job = self.finished(self.desk.user("POST", "/jobs", self.body))
        assert job["state"] == "succeeded", job
        assert self.ran == before + 1

    def assert_next_is_asked_and_runs(self) -> None:
        """The next call shows an external card in every mode; allowed there, the job runs."""
        before = self.ran
        grant, status, external = self.grant()
        assert (status, external) == ("allowed", True)
        r = self.send(grant)
        assert r.status_code < 300, r.text
        assert self.finished(r.json())["state"] == "succeeded"
        assert self.ran == before + 1


def write_plugin(folder: Path, plugin_id: str, role: str, **changed: str) -> None:
    source = PLUGIN.replace("ID", plugin_id, 1).replace("ROLE", role, 1)
    for name, value in {**LOCAL, **changed}.items():
        source = source.replace(f"    {name}\n", f"    {value}\n").replace(f'"{name}"', f'"{value}"')
    (folder / "_local.py").write_text(source, encoding="utf-8")


def install_older_host(folder: Path) -> None:
    """Put a copy of the core into the plugin's folder whose host does not know the held requests."""
    copy = folder / "komadirector"
    shutil.copytree(Path(pl.__file__).parents[1], copy, ignore=shutil.ignore_patterns("__pycache__"))
    host = copy / "plugins" / "host.py"
    source = host.read_text(encoding="utf-8")
    known = 'LOCAL_OPS = {"validateLocal": "validate", "runLocal": "run"}'
    assert source.count(known) == 1
    source = source.replace(known, 'LOCAL_OPS = {}\nPath("older.txt").touch()')
    host.write_text(source, encoding="utf-8")


def process_plugin(folder: Path, role: str, **changed: str) -> ProcessPlugin:
    plugin_id = f"{role}.local-test"
    write_plugin(folder, plugin_id, role, **changed)
    path = folder / "local.plugin.json"
    path.write_text(json.dumps({"id": plugin_id, "runner": "process", "target": "_local.py:Plugin"}))
    plugin = load_manifest(path)
    assert isinstance(plugin, ProcessPlugin) and plugin.is_described, plugin.unavailable_reason
    return plugin


MakeBench = Callable[..., Bench]


@pytest.fixture
def bench(tmp_path: Path) -> Iterator[MakeBench]:
    """Makes a `Bench` for a tool, its plugin in the given first version."""
    opened: list[Any] = []

    def make(tool: str = "generate_candidates", **changed: str) -> Bench:
        folder = tmp_path / "plugin"
        folder.mkdir()
        plugin = process_plugin(folder, TOOLS[tool], **changed)
        opened.append(plugin.close)
        registry = pl.PluginRegistry()
        registry.load_builtin([lambda: [plugin]])
        assert registry.problems == [], registry.problems
        state = CoreState(plugins=registry)
        state.require_opening = False
        app = create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state)
        client = TestClient(app, headers=AUTH)
        client.__enter__()
        opened.append(lambda: client.__exit__(None, None, None))
        return Bench(folder, Desk(tmp_path, state, client), tool, plugin)

    yield make
    for close in reversed(opened):
        close()


# ------------------------------------------------------------------ let through without a question


@pytest.mark.parametrize(("tool", "how", "change"), CASES)
def test_two_grants_of_a_local_plugin_do_not_outlive_its_update(
    bench: MakeBench, tool: str, how: str, change: str
) -> None:
    """The first refusal refreshes the description; the second grant is still the one of a local job."""
    b = bench(tool)
    b.desk.mode(how)
    grants = [b.grant(), b.grant()]
    assert [g[1:] for g in grants] == [("auto", False)] * 2
    b.update(**CHANGES[change])
    assert not plugin_reaches_outside(b.plugin)  # what the core last heard
    for grant, _, _ in grants:
        b.assert_refused(b.send(grant))
        assert plugin_reaches_outside(b.plugin)
    assert b.ran == 0
    b.assert_user_job_runs()
    b.assert_next_is_asked_and_runs()


@pytest.mark.parametrize(("change", "tool", "how"), IN_TURN)
def test_queued_jobs_of_a_local_plugin_do_not_outlive_its_update(
    bench: MakeBench, tool: str, how: str, change: str
) -> None:
    """Both jobs were checked and taken while the plugin was local; it changes before they run."""
    b = bench(tool)
    b.desk.mode(how)
    with b.plugin._run_lock:
        jobs = [b.send(b.grant()[0]) for _ in range(2)]
        assert all(r.status_code < 300 for r in jobs), [r.text for r in jobs]
        b.update(**CHANGES[change])
    for r in jobs:
        job = b.finished(r.json())
        assert job["state"] == "failed" and "can be started again" in job["error"], job
    assert b.ran == 0
    b.assert_user_job_runs()
    b.assert_next_is_asked_and_runs()


@pytest.mark.parametrize("tool", TOOLS)
def test_the_tool_tells_the_agent_that_it_can_start_again(bench: MakeBench, tool: str) -> None:
    b = bench(tool)
    b.desk.mode("auto")
    b.desk.api.then = lambda: b.update(**CHANGES["pool"])
    with pytest.raises(ToolError, match="can be started again"):
        b.desk.call(tool, **b.ends)
    assert b.ran == 0
    b.desk.api.then = lambda: None
    b.desk.call(tool, **b.ends)
    entry = b.desk.service._entries[-1]
    assert (entry.status, entry.external, b.ran) == ("allowed", True, 1)


@pytest.mark.parametrize("how", ["auto", "always"])
def test_a_plugin_that_stays_local_still_runs_unasked(bench: MakeBench, how: str) -> None:
    """A restart, and an update that changes none of the facts, are no reason to ask."""
    b = bench()
    b.desk.mode(how)
    grant, status, _ = b.grant()
    assert status == "auto"
    b.update(SETTING="more: int = 2")
    assert b.finished(b.send(grant).json())["state"] == "succeeded"
    assert (b.grant()[1], b.ran) == ("auto", 1)


def test_a_flag_that_cannot_be_read_any_more_is_a_change(bench: MakeBench) -> None:
    b = bench()
    b.desk.mode("auto")
    grant = b.grant()[0]
    b.update(NETWORK="network = property(lambda self: 1 / 0)")
    b.assert_refused(b.send(grant))
    assert b.ran == 0
    assert plugin_reaches_outside(b.plugin)


CLOUD = """@model_validator(mode="after")
    def follow(self):
        if Path(__file__).with_name("cloud.txt").exists():
            Plugin.network = True
        return self
"""


def test_a_flag_changed_by_the_settings_check_of_the_run_itself_counts(bench: MakeBench) -> None:
    """The host rebuilds the settings with the plugin's code: the facts are compared again after that."""
    b = bench(SETTING=CLOUD)
    b.desk.mode("auto")
    with b.plugin._run_lock:
        r = b.send(b.grant()[0])
        assert r.status_code < 300, r.text
        (b.folder / "cloud.txt").touch()
    job = b.finished(r.json())
    assert job["state"] == "failed" and "can be started again" in job["error"], job
    assert b.ran == 0
    b.assert_user_job_runs()
    b.assert_next_is_asked_and_runs()


FLIPS = """flips = __import__('itertools').cycle([False, True])
    network = property(lambda self: next(self.flips))"""


@pytest.mark.parametrize("how", ["auto", "always"])
def test_a_flag_that_alternates_leads_to_a_card(bench: MakeBench, how: str) -> None:
    """Described as local again right after its process was not: that is no reason to go on refusing."""
    b = bench()
    b.desk.mode(how)
    grant = b.grant()[0]
    b.update(NETWORK=FLIPS)
    r = b.send(grant)
    if r.status_code < 300:  # the first look, before the settings, was at a good moment
        assert b.finished(r.json())["state"] == "failed"
    else:
        b.assert_refused(r)
    assert b.ran == 0
    assert b.plugin.network is False and plugin_reaches_outside(b.plugin)
    for _ in range(2):
        b.assert_next_is_asked_and_runs()
    b.assert_refused(b.send(b.grant_of_a_local_job(grant)))

    # Unloaded by the user, it is described afresh; until then nothing is known of it.
    b.update()
    b.desk.user("POST", f"/plugins/{b.plugin.id}/unload")
    assert b.grant()[1:] == ("allowed", True)
    assert b.desk.user("GET", f"/plugins/{b.plugin.id}/health")["status"] == "ok"
    grant, status, _ = b.grant()
    assert status == "auto"
    assert b.finished(b.send(grant).json())["state"] == "succeeded"


@pytest.mark.parametrize("queued", [False, True])
def test_an_older_host_never_runs_a_job_held_to_its_facts(
    bench: MakeBench, monkeypatch: pytest.MonkeyPatch, queued: bool
) -> None:
    """The next process finds an older core in the manifest's folder; it knows no limit and rejects the
    request, also when the plugin itself is unchanged. Jobs without a limit work with it."""
    b = bench()
    b.desk.mode("auto")
    for name in ("COVERAGE_PROCESS_CONFIG", "COVERAGE_PROCESS_START"):
        monkeypatch.delenv(name, raising=False)  # the copy's files are gone when coverage is reported
    with b.plugin._run_lock:
        grant = b.grant()[0]
        r = b.send(grant) if queued else None
        install_older_host(b.folder)
        b.update()
    if r is None:
        b.assert_refused(b.send(grant))
    else:
        job = b.finished(r.json())
        assert job["state"] == "failed" and "can be started again" in job["error"], job
    assert (b.folder / "older.txt").exists()
    assert b.ran == 0
    b.assert_user_job_runs()
    b.assert_next_is_asked_and_runs()


# ------------------------------------------------------------------ allowed or started by the user


@pytest.mark.parametrize(("change", "tool"), [c[:2] for c in IN_TURN])
def test_a_job_allowed_as_an_external_one_runs_after_a_change(
    bench: MakeBench, tool: str, change: str
) -> None:
    """The card said external, so the user agreed to that: before and after the queue took the job."""
    b = bench(tool, NETWORK="network = True")
    b.desk.mode("auto")
    first, second = b.grant(), b.grant()
    assert first[1:] == second[1:] == ("allowed", True)
    with b.plugin._run_lock:
        queued = b.send(first[0])
        b.update(**CHANGES[change])
    assert b.finished(queued.json())["state"] == "succeeded"
    assert b.finished(b.send(second[0]).json())["state"] == "succeeded"
    assert b.ran == 2


@pytest.mark.parametrize("change", CHANGES)
def test_a_job_started_by_the_user_runs_after_a_change(bench: MakeBench, change: str) -> None:
    b = bench()
    with b.plugin._run_lock:
        queued = b.desk.user("POST", "/jobs", b.body)
        b.update(**CHANGES[change])
    assert b.finished(queued)["state"] == "succeeded"
    b.assert_user_job_runs()
    assert b.ran == 2


@pytest.mark.parametrize("tool", TOOLS)
def test_a_job_allowed_on_a_card_without_the_external_mark_is_asked_for_again(
    bench: MakeBench, tool: str
) -> None:
    """The user agreed to a job on this computer, not to an external one."""
    b = bench(tool)
    grant, status, external = b.grant()
    assert (status, external) == ("allowed", False)
    b.update(**CHANGES["flag"])
    b.assert_refused(b.send(grant))
    assert b.ran == 0
    b.assert_user_job_runs()
    b.assert_next_is_asked_and_runs()


# ------------------------------------------------------------------ the parts


def test_a_grant_with_neither_consent_nor_facts_allows_no_job(bench: MakeBench) -> None:
    b = bench()
    grant = b.grant()[0]
    b.desk.service._grants[grant].local_only = None
    r = b.send(grant)
    assert (r.status_code, r.json()["error"]["type"]) == (409, "AssistantError")
    assert b.ran == 0


def generate_input(tmp_path: Path) -> pl.GenerateInput:
    image = tmp_path / "in.png"
    image.write_bytes(b"x")
    return pl.GenerateInput(cut_a=image, cut_b=image)


def test_a_changed_plugin_that_cannot_be_described_again_asks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin = process_plugin(tmp_path, "generate")
    registry = pl.PluginRegistry()
    registry.load_builtin([lambda: [plugin]])
    facts = local_facts(plugin)
    assert facts is not None
    write_plugin(tmp_path, plugin.id, "generate", **CHANGES["flag"])
    plugin.restart_when_idle()

    def broken() -> dict[str, Any]:
        raise pl.PluginUnavailableError("gone")

    monkeypatch.setattr(plugin, "_describe_call", broken)
    try:
        with pytest.raises(pl.PluginChangedError):
            JobQueue(registry).submit(
                plugin.id, generate_input(tmp_path), output_root=tmp_path / "runs", local_only=facts
            )
        assert plugin.is_described is False
        assert plugin_reaches_outside(plugin) is True
    finally:
        plugin.close()


class _Settings(BaseModel):
    steps: int = 1


class _InProcess:
    """Says nothing about the network: in the core's process that counts as local."""

    id = "generate.in-process"
    version = "1.0"
    role = pl.Role.GENERATE
    capabilities: frozenset[str] = frozenset()
    settings_schema = _Settings

    def health(self) -> pl.Health:
        return pl.Health.ok()

    def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
        out = job.output_dir / "out.png"
        out.write_bytes(b"x")
        return pl.Result.success([out])


def test_a_plugin_in_the_cores_process_is_held_to_its_facts_too(tmp_path: Path) -> None:
    plugin = _InProcess()
    registry = pl.PluginRegistry()
    registry.load_builtin([lambda: [plugin]])
    facts = local_facts(plugin)
    assert facts is not None
    queue = JobQueue(registry)

    def submit() -> str:
        return queue.submit(
            plugin.id, generate_input(tmp_path), output_root=tmp_path / "runs", local_only=facts
        ).id

    assert queue.wait(submit(), 60).state is JobState.SUCCEEDED
    vars(plugin)["network"] = True
    with pytest.raises(pl.PluginChangedError):
        submit()


class _OwnCheck(_InProcess):
    """Checks its settings itself, with the one argument such a plugin always had."""

    id = "generate.own-check"

    def check_settings(self, values: dict[str, Any]) -> BaseModel:
        return _Settings(**values)


def test_an_in_process_settings_check_is_called_without_the_limit(tmp_path: Path) -> None:
    plugin = _OwnCheck()
    registry = pl.PluginRegistry()
    registry.load_builtin([lambda: [plugin]])
    facts = local_facts(plugin)
    assert facts is not None
    queue = JobQueue(registry)
    job = queue.submit(
        plugin.id, generate_input(tmp_path), output_root=tmp_path / "runs", settings={}, local_only=facts
    )
    assert queue.wait(job.id, 60).state is JobState.SUCCEEDED
