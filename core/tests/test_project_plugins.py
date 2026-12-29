"""Tests for project-scoped plugin discovery, live reload and plugins.changed events."""

from __future__ import annotations

import importlib.metadata
import inspect
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import BaseModel, Field

from komadirector import plugins as pl
from komadirector.api import API_VERSION, ApiConfig, CoreState, create_app
from komadirector.jobs import JobQueue, JobState
from komadirector.project import store as project_store
from komadirector.project.migrations import CURRENT_VERSION
from komadirector.settings import SettingsStore


class _GenSettings(BaseModel):
    tag: str = Field("base", description="Tag written into Result.data")


class _StubGenPlugin:
    def __init__(
        self,
        plugin_id: str,
        *,
        version: str = "1.0.0",
        tag_default: str = "base",
        started: threading.Event | None = None,
        release: threading.Event | None = None,
        on_close: list[str] | None = None,
    ) -> None:
        self.id = plugin_id
        self.version = version
        self.role = pl.Role.GENERATE
        self.capabilities = frozenset({"two_references"})
        default_val = tag_default

        class Settings(BaseModel):
            tag: str = Field(default_val, description="Tag written into Result.data")

        self.settings_schema: type[BaseModel] = Settings
        self._tag_default = tag_default
        self._started = started
        self._release = release
        self._on_close = on_close

    def health(self) -> pl.Health:
        return pl.Health.ok(self._tag_default)

    def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
        if self._started is not None:
            self._started.set()
        if self._release is not None:
            self._release.wait(timeout=5.0)
        progress.check_cancelled()
        out = job.output_dir / "out.png"
        Image.new("RGB", (8, 8), (120, 140, 160)).save(out)
        return pl.Result.success(
            [out],
            data={"tag": settings.tag, "instance_tag": self._tag_default},
            seed=job.seed,
            model=f"{self.id}@{self.version}",
        )

    def close(self) -> None:
        if self._on_close is not None:
            self._on_close.append(f"{self.id}:{self._tag_default}")


# ------------------------------------------------------------------ PluginRegistry project reload


def test_project_plugins_override_base_and_unload_on_close(tmp_path: Path) -> None:
    proj_a = tmp_path / "proj-a"
    proj_b = tmp_path / "proj-b"
    proj_a.mkdir()
    proj_b.mkdir()
    closed: list[str] = []

    base_plugin = _StubGenPlugin("generate.demo", version="1.0.0", tag_default="base")
    registry = pl.PluginRegistry()
    registry.add(base_plugin, pl.Source.BUILTIN, "base")

    def loader(folder: Path) -> list[pl.Plugin]:
        if folder == proj_a:
            return [
                _StubGenPlugin("generate.demo", version="1.0.1", tag_default="proj-a", on_close=closed),
                _StubGenPlugin("generate.proj-only", version="1.0.0", tag_default="only-a", on_close=closed),
            ]
        return []

    registry.register_project_loader(loader, origin="test:loader")

    # Initially only base plugin is present.
    assert registry.get("generate.demo") is base_plugin
    assert registry.get("generate.proj-only") is None

    # Opening proj_a overrides base and adds proj-only.
    res = registry.set_project(proj_a)
    assert res.changed
    assert res.changed_ids == ("generate.demo", "generate.proj-only")
    assert registry.project_folder == proj_a
    entry = registry.get_entry("generate.demo")
    assert entry is not None and entry.source is pl.Source.PROJECT
    assert registry.get("generate.demo") is not base_plugin
    assert registry.base_get("generate.demo") is base_plugin
    assert "generate.proj-only" in registry
    assert len(registry) == 2

    # Switching to proj_b unloads proj_a's plugins and restores base.
    res_b = registry.set_project(proj_b)
    assert res_b.changed
    assert res_b.changed_ids == ("generate.demo", "generate.proj-only")
    assert registry.get("generate.demo") is base_plugin
    assert registry.get("generate.proj-only") is None
    assert set(closed) == {"generate.demo:proj-a", "generate.proj-only:only-a"}

    # Closing proj_b when it has no project plugins reports no change.
    res_close = registry.set_project(None)
    assert not res_close.changed
    assert registry.project_folder is None


def test_project_plugin_fault_isolation_and_duplicate_reporting(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()

    def broken_factory() -> pl.Plugin:
        raise RuntimeError("corrupt pack")

    def loader(_folder: Path) -> list[Any]:
        return [
            broken_factory,
            _StubGenPlugin("generate.good", tag_default="first"),
            _StubGenPlugin("generate.good", tag_default="dup"),
            object(),  # invalid contract
        ]

    registry = pl.PluginRegistry()
    registry.register_project_loader(loader, origin="test:faulty")
    res = registry.set_project(proj)
    assert res.changed
    assert "generate.good" in registry
    assert len(registry.problems) == 3
    assert all(p.source is pl.Source.PROJECT for p in registry.problems)

    # Unloading clears project problems too.
    unload = registry.unload_project()
    assert unload.changed
    assert unload.problems_changed
    assert registry.problems == []


def test_project_entry_points_discovered_when_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()

    class _FakeEP:
        name = "fake-proj"
        dist = None

        def load(self) -> Any:
            return lambda _folder: [_StubGenPlugin("generate.ep-proj", tag_default="ep")]

    real_eps = importlib.metadata.entry_points

    def fake_eps(*, group: str = "") -> Any:
        if group == pl.PROJECT_ENTRY_POINT_GROUP:
            return [_FakeEP()]
        if group == pl.ENTRY_POINT_GROUP:
            return []
        return real_eps(group=group)

    monkeypatch.setattr(importlib.metadata, "entry_points", fake_eps)

    registry = pl.discover(entry_points=True, folders=[])
    assert "generate.ep-proj" not in registry
    res = registry.set_project(proj)
    assert res.changed_ids == ("generate.ep-proj",)
    assert "generate.ep-proj" in registry
    registry.unload_project()
    assert "generate.ep-proj" not in registry


def test_inflight_job_keeps_original_plugin_during_live_reload(tmp_path: Path) -> None:
    cut_a = tmp_path / "a.png"
    cut_b = tmp_path / "b.png"
    Image.new("RGB", (8, 8), (255, 0, 0)).save(cut_a)
    Image.new("RGB", (8, 8), (0, 0, 255)).save(cut_b)
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()

    started = threading.Event()
    release = threading.Event()
    v1 = _StubGenPlugin("generate.live", version="1.0.0", tag_default="v1", started=started, release=release)
    v2 = _StubGenPlugin("generate.live", version="1.0.0", tag_default="v2")

    registry = pl.PluginRegistry()
    registry.register_project_plugin(v1, origin="test:v1")
    queue = JobQueue(registry)
    try:
        job_input = pl.GenerateInput(cut_a=cut_a, cut_b=cut_b)
        info1 = queue.submit("generate.live", job_input, runs_dir, settings={"tag": "v1"}, seed=1)
        assert started.wait(timeout=3.0)

        # Hot-reload the plugin in the registry while job 1 is still running.
        registry.register_project_plugin(v2, origin="test:v2")
        assert registry.get("generate.live") is v2

        # Submit job 2 after reload; it uses v2.
        info2 = queue.submit("generate.live", job_input, runs_dir, settings={"tag": "v2"}, seed=2)

        # Release job 1 and wait for both to finish.
        release.set()
        done1 = queue.wait(info1.id, timeout=5.0)
        done2 = queue.wait(info2.id, timeout=5.0)
        assert done1.state is JobState.SUCCEEDED
        assert done2.state is JobState.SUCCEEDED
        assert done1.data["instance_tag"] == "v1"
        assert done2.data["instance_tag"] == "v2"
    finally:
        release.set()
        queue.shutdown()


# ------------------------------------------------------------------ CoreState + API + WebSocket events


def test_plugins_changed_websocket_event_on_open_reload_and_close(tmp_path: Path) -> None:
    proj_dir = tmp_path / "proj"
    project_store.create(proj_dir)
    # Create a marker file to switch what the project loader returns.
    marker = proj_dir / "version.txt"
    marker.write_text("r0001", encoding="utf-8")

    base_plugin = _StubGenPlugin("generate.demo", tag_default="base")
    registry = pl.PluginRegistry()
    registry.add(base_plugin, pl.Source.BUILTIN, "base")

    def loader(folder: Path) -> list[pl.Plugin]:
        ver_file = folder / "version.txt"
        if not ver_file.is_file():
            return []
        tag = ver_file.read_text(encoding="utf-8").strip()
        return [_StubGenPlugin("generate.demo", tag_default=tag)]

    registry.register_project_loader(loader, origin="test:marker")

    settings = SettingsStore(tmp_path / "config")
    state = CoreState(settings=settings, plugins=registry)
    token = "test-token"
    origin = "app://komadirector"
    app = create_app(ApiConfig(token=token, allowed_origins=[origin]), state=state)
    headers = {"Authorization": f"Bearer {token}"}

    def next_plugins_changed(ws: Any) -> dict[str, Any]:
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            msg = ws.receive_json()
            if msg.get("type") == "plugins.changed":
                return dict(msg)
        raise AssertionError("did not receive plugins.changed event")

    with (
        TestClient(app, base_url="http://127.0.0.1") as client,
        client.websocket_connect(
            f"/events?token={token}", headers={"Host": "127.0.0.1", "Origin": origin}
        ) as ws,
    ):
        hello = ws.receive_json()
        assert hello["type"] == "hello"

        # 1. Opening project loads project-local override and emits plugins.changed.
        resp = client.post("/project/open", json={"folder": str(proj_dir)}, headers=headers)
        assert resp.status_code == 200
        opened = resp.json()["opening"]
        ev_open = next_plugins_changed(ws)
        # Tagged with the opening the plugins belong to: the one just opened.
        assert ev_open == {"type": "plugins.changed", "pluginIds": ["generate.demo"], "opening": opened}

        p = client.get("/plugins/generate.demo", headers=headers).json()
        assert p["source"] == "project"
        assert p["defaultSettings"] == {"tag": "r0001"}

        # 2. Updating on disk and calling reload_project_plugins emits plugins.changed.
        marker.write_text("r0002", encoding="utf-8")
        res = state.reload_project_plugins()
        assert res.changed_ids == ("generate.demo",)
        ev_reload = next_plugins_changed(ws)
        assert ev_reload == {"type": "plugins.changed", "pluginIds": ["generate.demo"], "opening": opened}

        p2 = client.get("/plugins/generate.demo", headers=headers).json()
        assert p2["defaultSettings"] == {"tag": "r0002"}

        # 3. Closing project unloads project-local override, restores base, emits plugins.changed.
        resp_close = client.post("/project/close", headers=headers)
        assert resp_close.status_code == 204
        ev_close = next_plugins_changed(ws)
        assert ev_close == {"type": "plugins.changed", "pluginIds": ["generate.demo"], "opening": "none"}

        p3 = client.get("/plugins/generate.demo", headers=headers).json()
        assert p3["source"] == "builtin"
        assert p3["defaultSettings"] == {"tag": "base"}


def test_core_versions_unchanged_and_no_comfyui_in_registry_or_state() -> None:
    assert CURRENT_VERSION == 11
    assert API_VERSION == "3"
    assert pl.CONTRACT_VERSION == "2"

    from komadirector.api import state as state_mod
    from komadirector.plugins import registry as reg_mod

    for mod in (reg_mod, state_mod):
        source = inspect.getsource(mod).lower()
        assert "comfyui" not in source, f"{mod.__name__} must remain AI-agnostic (Principle 1)"
