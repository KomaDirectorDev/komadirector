"""Which credentials a process plugin receives: only those its manifest lists in `secretEnv`.

The plugins run in real processes and write down what they see. Every value is made up, and no
credential of the machine the tests run on is present (`only_made_up_credentials`).
"""

from __future__ import annotations

import json
import logging
import re
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from komadirector import connections as conn
from komadirector import logs
from komadirector import plugins as pl
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import CoreState
from komadirector.assistant.permissions import local_facts, plugin_reaches_outside
from komadirector.jobs import JobQueue, JobState
from komadirector.plugins.runners import (
    Manifest,
    PluginChangedError,
    ProcessPlugin,
    load_manifest,
    require_local,
)

GEMINI, COMFY = conn.GEMINI_API_KEY, conn.COMFYUI_TOKEN
FIRST, SECOND, COMFY_VALUE = "made-up-gemini-1", "made-up-gemini-2", "made-up-comfy-1"
CORE_VALUE = "made-up-core-token"
ID = "preprocess.secret-test"
AUTH = {"Authorization": "Bearer test-token"}

PLUGIN = """
import json, os, time
from pathlib import Path
from pydantic import BaseModel
from komadirector.plugins import Health, HealthStatus, Result, Role

NAMES = NAMES_HERE
HERE = Path(__file__).parent
if (HERE / "strict.txt").exists():
    os.environ["GEMINI_API_KEY"]

class Settings(BaseModel):
    need: str = ""
    wait: bool = False

class Plugin:
    id = "preprocess.secret-test"
    version = "1.0"
    role = Role.PREPROCESS
    capabilities = frozenset()
    settings_schema = Settings
    network = False

    def health(self):
        if os.environ.get("GEMINI_API_KEY"):
            return Health.ok("ready")
        return Health(status=HealthStatus.UNAVAILABLE, message="GEMINI_API_KEY is not set")

    def run(self, job, settings, progress):
        seen = {name: os.environ[name] for name in NAMES if name in os.environ}
        (HERE / "seen.json").write_text(json.dumps(seen), encoding="utf-8")
        if settings.need and not os.environ.get(settings.need):
            return Result.failure(f"{settings.need} is not set")
        if settings.wait:
            (HERE / "waiting.txt").touch()
            while not (HERE / "go.txt").exists():
                time.sleep(0.01)
        out = job.output_dir / "out.bin"
        out.write_bytes(b"x")
        return Result.success([out])
"""


@pytest.fixture(autouse=True)
def only_made_up_credentials(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Take every managed name of the machine away, and undo what a store applied."""
    for name in (*conn.SECRET_ENV, *conn.MANAGED_ENV):
        # Set first, so that monkeypatch also removes a value a store puts there later.
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    yield
    conn._applied.clear()


class Bench:
    """A process plugin in a folder of its own, and what its last run saw."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        names = repr([*conn.SECRET_ENV, "ORDINARY_SETTING", "OTHER_SERVICE_KEY"])
        (folder / "_plugin.py").write_text(PLUGIN.replace("NAMES_HERE", names), encoding="utf-8")
        self.plugins: list[ProcessPlugin] = []

    def load(self, **fields: Any) -> ProcessPlugin:
        path = self.folder / "secret.plugin.json"
        manifest = {"id": ID, "runner": "process", "target": "_plugin.py:Plugin", **fields}
        path.write_text(json.dumps(manifest), encoding="utf-8")
        plugin = load_manifest(path)
        assert isinstance(plugin, ProcessPlugin)
        self.plugins.append(plugin)
        return plugin

    def queue(self, plugin: ProcessPlugin) -> JobQueue:
        registry = pl.PluginRegistry()
        registry.load_builtin([lambda: [plugin]])
        assert registry.problems == []
        return JobQueue(registry, limits={"cpu": 2})

    def submit(self, queue: JobQueue, **settings: Any) -> str:
        image = self.folder / "in.bin"
        image.write_bytes(b"abc")
        job = pl.PreprocessInput(image=image)
        return queue.submit(ID, job, output_root=self.folder / "runs", settings=settings, seed=1).id

    def run(self, plugin: ProcessPlugin, **settings: Any) -> Any:
        queue = self.queue(plugin)
        return queue.wait(self.submit(queue, **settings), 60)

    @property
    def seen(self) -> dict[str, str]:
        found: dict[str, str] = json.loads((self.folder / "seen.json").read_text(encoding="utf-8"))
        return found


@pytest.fixture
def bench(tmp_path: Path) -> Iterator[Bench]:
    folder = tmp_path / "plugins"
    folder.mkdir()
    b = Bench(folder)
    yield b
    for plugin in b.plugins:
        plugin.close()


@pytest.fixture
def all_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every managed credential and core token is in the core's environment, with two other variables."""
    monkeypatch.setenv(GEMINI, FIRST)
    monkeypatch.setenv(COMFY, COMFY_VALUE)
    for name in conn.CORE_TOKENS:
        monkeypatch.setenv(name, CORE_VALUE)
    monkeypatch.setenv("ORDINARY_SETTING", "plain")
    monkeypatch.setenv("OTHER_SERVICE_KEY", "made-up-other")


OTHERS = {"ORDINARY_SETTING": "plain", "OTHER_SERVICE_KEY": "made-up-other"}

# ------------------------------------------------------------------ what the process gets


@pytest.mark.usefixtures("all_set")
def test_an_unrelated_plugin_sees_no_managed_credential(bench: Bench) -> None:
    """Neither a credential the app manages nor a core token; the user's other variables still arrive."""
    assert bench.run(bench.load()).state is JobState.SUCCEEDED
    assert bench.seen == OTHERS


@pytest.mark.usefixtures("all_set")
def test_a_plugin_sees_the_credential_it_lists_and_no_other(bench: Bench) -> None:
    assert bench.run(bench.load(secretEnv=[GEMINI])).state is JobState.SUCCEEDED
    assert bench.seen == {**OTHERS, GEMINI: FIRST}


@pytest.mark.usefixtures("all_set")
def test_a_core_token_is_never_passed_even_when_listed(bench: Bench) -> None:
    bench.run(bench.load(secretEnv=list(conn.SECRET_ENV)))
    assert bench.seen == {**OTHERS, GEMINI: FIRST, COMFY: COMFY_VALUE}


@pytest.mark.usefixtures("all_set")
def test_a_value_of_the_manifest_itself_is_passed_and_wins(bench: Bench) -> None:
    bench.run(bench.load(env={GEMINI: "made-up-own"}))
    assert bench.seen == {**OTHERS, GEMINI: "made-up-own"}


@pytest.mark.usefixtures("all_set")
def test_a_job_setting_that_names_a_credential_does_not_deliver_it(bench: Bench) -> None:
    """Settings can come from somebody else's project, so a name in them grants nothing."""
    job = bench.run(bench.load(secretEnv=[GEMINI]), need=COMFY)
    assert job.state is JobState.FAILED
    assert COMFY not in bench.seen


@pytest.mark.parametrize("windows", [True, False])
def test_names_match_without_case_on_windows_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, windows: bool
) -> None:
    monkeypatch.setenv(GEMINI, FIRST)
    manifest = Manifest(id=ID, runner="process", target="x.py:P", secret_env=[GEMINI.lower()])
    plugin = ProcessPlugin(manifest, tmp_path)
    assert plugin._environment(windows=windows).get(GEMINI) == (FIRST if windows else None)
    plugin.close()


# ------------------------------------------------------------------ changes while the core runs


def api(plugin: ProcessPlugin) -> TestClient:
    registry = pl.PluginRegistry()
    registry.load_builtin([lambda: [plugin]])
    config = ApiConfig(token="test-token", allowed_hosts=["testserver"])
    return TestClient(create_app(config, CoreState(plugins=registry)), headers=AUTH)


def test_a_credential_added_changed_and_removed_reaches_the_next_run(bench: Bench) -> None:
    plugin = bench.load(secretEnv=[GEMINI])
    with api(plugin) as client:
        for value in (FIRST, SECOND, None):
            r = client.put("/runtime/env", json={GEMINI: value, COMFY: COMFY_VALUE})
            assert r.status_code == 200, r.text
            bench.run(plugin)
            assert bench.seen.get(GEMINI) == value
            assert COMFY not in bench.seen


def test_a_change_during_a_run_reaches_the_next_one(bench: Bench) -> None:
    """The run in progress goes on with its process; the next has the new value and still only its own."""
    plugin = bench.load(secretEnv=[GEMINI])
    with api(plugin) as client:
        client.put("/runtime/env", json={GEMINI: FIRST, COMFY: COMFY_VALUE})
        queue = bench.queue(plugin)
        running = bench.submit(queue, wait=True)
        ready = threading.Event()
        for _ in range(3000):
            if (bench.folder / "waiting.txt").exists():
                break
            ready.wait(0.01)
        assert bench.seen.get(GEMINI) == FIRST
        client.put("/runtime/env", json={GEMINI: SECOND})
        (bench.folder / "go.txt").touch()
        assert queue.wait(running, 60).state is JobState.SUCCEEDED
        bench.run(plugin)
        assert bench.seen.get(GEMINI) == SECOND
        assert COMFY not in bench.seen


def test_a_real_variable_is_treated_like_a_stored_one(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    """Set by the user before the core started (`source: env`): the name decides, not where it came from."""
    monkeypatch.setenv(GEMINI, FIRST)
    with api(bench.load()) as client:
        assert client.get("/connections").json()["secrets"][GEMINI]["source"] == "env"
        bench.run(bench.plugins[0])
        assert GEMINI not in bench.seen
    listed = bench.load(secretEnv=[GEMINI])
    bench.run(listed)
    assert bench.seen.get(GEMINI) == FIRST


# ------------------------------------------------------------------ what the user is told

HINT = f'does not pass it to this plugin. To allow it, add "{GEMINI}" to "secretEnv"'


def test_health_says_why_a_set_credential_is_missing(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(GEMINI, FIRST)
    message = bench.load().health().message
    assert message.startswith(f"{GEMINI} is not set") and HINT in message
    assert "secret-test.plugin.json" not in message  # the file's real name, not one made of the id
    assert "secret.plugin.json" in message and str(bench.folder) not in message


def test_a_failed_run_says_why_a_set_credential_is_missing(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(GEMINI, FIRST)
    job = bench.run(bench.load(), need=GEMINI)
    assert job.state is JobState.FAILED and HINT in job.error


def test_a_plugin_that_cannot_load_without_its_credential_says_why(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(GEMINI, FIRST)
    (bench.folder / "strict.txt").touch()
    assert HINT in (bench.load().unavailable_reason or "")


def test_there_is_no_hint_when_the_credential_is_not_set_or_not_named(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert bench.load().health().message == f"{GEMINI} is not set"
    monkeypatch.setenv(COMFY, COMFY_VALUE)  # withheld, but not what the message is about
    assert bench.load().health().message == f"{GEMINI} is not set"
    monkeypatch.setenv(GEMINI, FIRST)
    assert bench.load(secretEnv=[GEMINI]).health().message == "ready"


def test_a_listed_credential_that_is_not_set_keeps_its_name_readable(bench: Bench) -> None:
    """A listed name without a value is taken for a pasted credential, but not one the app knows."""
    plugin = bench.load(secretEnv=[GEMINI])
    assert plugin.health().message == f"{GEMINI} is not set"
    assert bench.run(plugin, need=GEMINI).error == f"{GEMINI} is not set"


@pytest.mark.usefixtures("all_set")
def test_the_log_names_what_is_passed_and_withheld_without_values(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG, logger="komadirector"):
        bench.load(secretEnv=[GEMINI])
    started = [r.getMessage() for r in caplog.records if "process started" in r.getMessage()]
    assert len(started) == 1
    assert re.search(rf"credentials passed: {GEMINI}; withheld: {COMFY}$", started[0]), started
    for value in (FIRST, COMFY_VALUE, CORE_VALUE):
        assert value not in caplog.text


# ------------------------------------------------------------------ the plugin list


@pytest.mark.usefixtures("all_set")
def test_the_plugin_list_names_the_credentials_a_plugin_receives(bench: Bench) -> None:
    """Names only. One that is no known variable may be a pasted value, so it is left out."""
    listed = [GEMINI, "OTHER_SERVICE_KEY", "OWN_KEY", "pastedIdentCred0082", *conn.CORE_TOKENS]
    with api(bench.load(secretEnv=listed, env={"OWN_KEY": "made-up-own"})) as client:
        view = client.get("/plugins").json()["plugins"][0]
        assert view["credentials"] == [GEMINI, "OTHER_SERVICE_KEY", "OWN_KEY"]
    with api(bench.load()) as client:
        assert client.get("/plugins").json()["plugins"][0]["credentials"] == []


def test_a_listed_credential_is_shown_before_it_is_set(bench: Bench) -> None:
    assert bench.load(secretEnv=[GEMINI]).credentials == [GEMINI]


# ------------------------------------------------------------------ the assistant's permission check


@pytest.mark.parametrize("name", [GEMINI, "OTHER_SERVICE_KEY"])
def test_a_plugin_that_lists_a_credential_counts_as_external(bench: Bench, name: str) -> None:
    assert not plugin_reaches_outside(bench.load())
    assert plugin_reaches_outside(bench.load(secretEnv=[name]))


def test_a_local_grant_does_not_outlive_a_manifest_that_adds_a_credential(bench: Bench) -> None:
    facts = local_facts(bench.load())
    assert facts is not None
    require_local(bench.load(), facts)
    with pytest.raises(PluginChangedError):
        require_local(bench.load(secretEnv=[GEMINI]), facts)


# ------------------------------------------------------------------ the log's redaction


def test_adding_a_managed_name_keeps_the_other_env_values_out_of_the_log(tmp_path: Path) -> None:
    """A user who follows the hint adds one name; that says nothing about the manifest's other values."""
    env = {"SERVICE_DSN": "made-up-dsn-0082", "MODE": "fast"}

    def redacted(**fields: Any) -> str:
        manifest = Manifest(id=ID, runner="process", target="x.py:P", env=env, **fields)
        plugin = ProcessPlugin(manifest, tmp_path)
        plugin._environment()
        text = logs.redact("made-up-dsn-0082 fast")
        plugin.close()
        return text

    hidden, shown = f"{logs.REDACTED} fast", "made-up-dsn-0082 fast"
    assert redacted() == hidden
    assert redacted(secret_env=[GEMINI]) == hidden
    assert redacted(secret_env=[GEMINI, COMFY]) == hidden
    # An author who lists names of their own, or none at all, has said which values are credentials.
    assert redacted(secret_env=[GEMINI, "OTHER_SERVICE_KEY"]) == shown
    assert redacted(secret_env=[]) == shown
