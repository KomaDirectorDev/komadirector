"""In-process plugins report a failed health check as `unavailableReason`.

Before this, only process and remote plugins had an `unavailable_reason`: an in-process plugin with no API
key or a stopped server was listed as ready, and the UI kept Generate and Render on until a job failed.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

from komadirector import connections as conn
from komadirector import plugins as pl
from komadirector.api import ApiConfig, create_app
from komadirector.api.plugin_health import PluginHealthCache
from komadirector.api.state import CoreState

TOKEN = "t"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
KEY = conn.SECRET_NAMES[0]
"""A secret Settings > Connections hands over; the fake plugin needs it like a cloud plugin needs its key."""


class NoSettings(BaseModel):
    pass


class KeyedGenerate:
    """An in-process plugin that, like a cloud generator, needs a key and answers only `health()`."""

    id = "generate.fake-keyed"
    version = "1"
    role = pl.Role.GENERATE
    capabilities: frozenset[str] = frozenset()
    settings_schema: type[BaseModel] = NoSettings
    checks = 0

    def health(self) -> pl.Health:
        type(self).checks += 1
        if os.environ.get(KEY):
            return pl.Health.ok("key set")
        return pl.Health(status=pl.HealthStatus.UNAVAILABLE, message=f"{KEY} is not set")

    def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
        return pl.Result.failure(f"{KEY} is not set")


class Ready:
    id = "render.fake-ready"
    version = "1"
    role = pl.Role.RENDER
    capabilities: frozenset[str] = frozenset()
    settings_schema: type[BaseModel] = NoSettings

    def health(self) -> pl.Health:
        return pl.Health.ok()

    def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
        return pl.Result.failure("not used")


class Raises:
    id = "evaluate.fake-raises"
    version = "1"
    role = pl.Role.EVALUATE
    capabilities: frozenset[str] = frozenset()
    settings_schema: type[BaseModel] = NoSettings

    def health(self) -> pl.Health:
        raise RuntimeError("driver missing")

    def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
        return pl.Result.failure("not used")


class OwnReason:
    """A plugin that reports its own availability: its attribute is used and `health()` is not called."""

    id = "prompt.fake-own"
    version = "1"
    role = pl.Role.PROMPT
    capabilities: frozenset[str] = frozenset()
    settings_schema: type[BaseModel] = NoSettings
    unavailable_reason = "agent command not found"

    def health(self) -> pl.Health:
        raise AssertionError("not called: the plugin reports its own reason")

    def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
        return pl.Result.failure("not used")


@pytest.fixture(autouse=True)
def clean_env() -> Iterator[None]:
    saved = {n: os.environ.pop(n) for n in conn.MANAGED_ENV if n in os.environ}
    KeyedGenerate.checks = 0
    yield
    for n in conn.MANAGED_ENV:
        os.environ.pop(n, None)
    os.environ.update(saved)
    conn._applied.clear()


@pytest.fixture
def client() -> Iterator[TestClient]:
    registry = pl.PluginRegistry()
    registry.load_builtin([KeyedGenerate, Ready, Raises, OwnReason])
    config = ApiConfig(token=TOKEN, allowed_hosts=["testserver"])
    with TestClient(create_app(config, CoreState(plugins=registry))) as c:
        yield c


def reasons(client: TestClient) -> dict[str, str | None]:
    body = client.get("/plugins", headers=AUTH).json()
    return {p["id"]: p["unavailableReason"] for p in body["plugins"]}


def test_failed_health_is_the_unavailable_reason(client: TestClient) -> None:
    got = reasons(client)
    assert got["generate.fake-keyed"] == f"{KEY} is not set"
    assert got["render.fake-ready"] is None
    assert got["evaluate.fake-raises"] == "RuntimeError: driver missing"
    assert got["prompt.fake-own"] == "agent command not found"
    one = client.get("/plugins/generate.fake-keyed", headers=AUTH).json()
    assert one["unavailableReason"] == f"{KEY} is not set"


def test_the_answer_is_cached_between_lists(client: TestClient) -> None:
    reasons(client)
    reasons(client)
    client.get("/plugins/generate.fake-keyed", headers=AUTH)
    assert KeyedGenerate.checks == 1


def test_a_handed_over_key_makes_the_plugin_ready(client: TestClient) -> None:
    assert reasons(client)["generate.fake-keyed"] is not None
    # The shell hands the key over (Settings > Connections): the core announces it and checks again.
    with client.websocket_connect(f"/events?token={TOKEN}") as ws:
        assert ws.receive_json()["type"] == "hello"
        r = client.put("/runtime/env", headers=AUTH, json={KEY: "sk-test"})
        assert r.status_code == 200, r.text
        assert ws.receive_json()["type"] == "connections.changed"
    assert reasons(client)["generate.fake-keyed"] is None
    # Removing it again is a change too.
    client.put("/runtime/env", headers=AUTH, json={KEY: None})
    assert reasons(client)["generate.fake-keyed"] == f"{KEY} is not set"


def test_check_health_refreshes_the_list(client: TestClient) -> None:
    assert reasons(client)["generate.fake-keyed"] is not None
    os.environ[KEY] = "set outside the app"
    assert reasons(client)["generate.fake-keyed"] is not None  # still the cached answer
    health = client.get("/plugins/generate.fake-keyed/health", headers=AUTH).json()
    assert health == {"status": "ok", "message": "key set"}
    assert reasons(client)["generate.fake-keyed"] is None


def test_cache_expires_and_ignores_a_check_older_than_forget() -> None:
    now = [0.0]
    cache = PluginHealthCache(ttl_sec=10, clock=lambda: now[0])
    plugin = KeyedGenerate()
    assert cache.unavailable_reason(plugin) == f"{KEY} is not set"
    os.environ[KEY] = "x"
    now[0] = 9.9
    assert cache.unavailable_reason(plugin) == f"{KEY} is not set"
    now[0] = 10.0
    assert cache.unavailable_reason(plugin) is None

    # A check that was running while the connections changed does not keep its stale answer.
    started, release = threading.Event(), threading.Event()

    class Slow(KeyedGenerate):
        calls = 0

        def health(self) -> pl.Health:
            type(self).calls += 1
            if type(self).calls > 1:
                return pl.Health.ok()
            started.set()
            release.wait(5)
            return pl.Health(status=pl.HealthStatus.UNAVAILABLE, message="stale")

    slow = Slow()
    worker = threading.Thread(target=cache.check, args=(slow,))
    worker.start()
    assert started.wait(5)
    cache.forget()
    release.set()
    worker.join(5)
    assert cache.unavailable_reason(slow) is None  # checked again: the stale answer was not kept
    assert Slow.calls == 2


def test_a_replaced_plugin_object_is_checked_again() -> None:
    cache = PluginHealthCache()
    first = KeyedGenerate()
    assert cache.unavailable_reason(first) is not None
    os.environ[KEY] = "x"
    assert cache.unavailable_reason(first) is not None
    assert cache.unavailable_reason(KeyedGenerate()) is None


def test_warm_checks_side_by_side() -> None:
    """Several unreachable servers cost one timeout, not one each."""
    barrier = threading.Barrier(3, timeout=5)

    def blocking(n: int) -> Any:
        class Blocking(KeyedGenerate):
            id = f"generate.fake-blocking-{n}"

            def health(self) -> pl.Health:
                barrier.wait()  # breaks (raises) unless all three checks run at once
                return pl.Health.ok()

        return Blocking()

    cache = PluginHealthCache()
    plugins = [blocking(n) for n in range(3)]
    cache.warm(plugins)
    assert [cache.unavailable_reason(p) for p in plugins] == [None, None, None]


def test_a_slow_check_answers_later_through_on_change() -> None:
    """A check slower than the list's wait (a render runtime starting) does not hold the list up."""
    release = threading.Event()
    changed: list[str] = []
    announced = threading.Event()

    class SlowStart(KeyedGenerate):
        def health(self) -> pl.Health:
            release.wait(5)
            return pl.Health(status=pl.HealthStatus.UNAVAILABLE, message="runtime missing")

    def on_change(plugin_id: str) -> None:
        changed.append(plugin_id)
        announced.set()

    cache = PluginHealthCache(wait_sec=0.05, on_change=on_change)
    plugin = SlowStart()
    cache.warm([plugin])
    assert cache.shown_reason(plugin) is None  # unknown yet: shown as before this fix
    cache.warm([plugin])  # the running check is reused, not started twice
    release.set()
    assert announced.wait(5)
    assert changed == [plugin.id]
    assert cache.shown_reason(plugin) == "runtime missing"


def test_forget_keeps_showing_the_old_answer_until_the_new_one() -> None:
    changed: list[str] = []
    cache = PluginHealthCache(on_change=changed.append)
    plugin = KeyedGenerate()
    assert cache.unavailable_reason(plugin) == f"{KEY} is not set"
    assert changed == [plugin.id]
    cache.forget()
    assert cache.shown_reason(plugin) == f"{KEY} is not set"  # not flashed as ready
    assert cache.unavailable_reason(plugin) == f"{KEY} is not set"
    assert changed == [plugin.id]  # same answer: nothing announced
    assert KeyedGenerate.checks == 2


def test_forgetting_one_plugin_keeps_the_running_check_of_another() -> None:
    """Unloading one plugin must not lose the answer another plugin's check is about to give."""
    started, release = threading.Event(), threading.Event()

    class Slow(KeyedGenerate):
        id = "generate.fake-slow"

        def health(self) -> pl.Health:
            started.set()
            release.wait(5)
            return pl.Health(status=pl.HealthStatus.UNAVAILABLE, message="runtime missing")

    cache = PluginHealthCache(wait_sec=5)
    slow = Slow()
    worker = threading.Thread(target=cache.warm, args=([slow],))
    worker.start()
    assert started.wait(5)
    cache.forget("render.another")
    release.set()
    worker.join(5)
    assert cache.shown_reason(slow) == "runtime missing"


def test_close_wakes_warm_and_starts_no_new_checks() -> None:
    """Core shutdown closes the cache so an in-flight `GET /plugins` returns immediately."""
    started = threading.Event()
    release = threading.Event()
    changed: list[str] = []

    class Blocking(KeyedGenerate):
        calls = 0

        def health(self) -> pl.Health:
            type(self).calls += 1
            started.set()
            release.wait(5)
            return pl.Health(status=pl.HealthStatus.UNAVAILABLE, message="late")

    cache = PluginHealthCache(wait_sec=5.0, on_change=changed.append)
    plugin = Blocking()
    done = threading.Event()
    elapsed: list[float] = []

    def run_warm() -> None:
        t0 = time.monotonic()
        cache.warm([plugin])
        elapsed.append(time.monotonic() - t0)
        done.set()

    worker = threading.Thread(target=run_warm)
    worker.start()
    assert started.wait(5)
    cache.close()
    assert done.wait(2), "close() must wake warm() immediately instead of waiting wait_sec"
    assert elapsed[0] < 1.0
    release.set()
    worker.join(2)

    # A second plugin warmed after close() starts no new health check thread and announces nothing.
    other = KeyedGenerate()
    cache.warm([other])
    assert KeyedGenerate.checks == 0
    assert changed == []
