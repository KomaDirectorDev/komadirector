"""Tests for project-local ComfyUI workflow packs, immutable snapshots and live reload."""

from __future__ import annotations

import copy
import io
import json
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
from komadirector import plugins as pl
from komadirector.api.state import CoreState
from komadirector.jobs import JobQueue, JobState
from komadirector.project import store as project_store
from komadirector.runs import RunStore
from PIL import Image

from komadirector_comfyui import (
    BUNDLED_PACKS_DIR,
    COMFYUI_PACKS_DIR_ENV,
    ComfyUIPlugin,
    ProjectWorkflowStore,
    WorkflowPack,
    WorkflowStoreError,
    _project_plugin_factories,
    load_bundled_packs,
    load_pack,
    load_project_packs,
    project_plugins,
)


def _png_bytes(color: tuple[int, int, int], size: tuple[int, int] = (32, 32)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _save_image(path: Path, color: tuple[int, int, int]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (32, 32), color).save(path, format="PNG")
    return path


def _make_mock_comfyui_transport(
    *,
    on_prompt: Any = None,
) -> httpx.MockTransport:
    """Minimal ComfyUI HTTP mock returning a single PNG output per queued prompt."""
    img_bytes = _png_bytes((100, 150, 200))
    counter = {"n": 0}
    lock = threading.Lock()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/object_info":
            return httpx.Response(200, json={})
        if path == "/system_stats":
            return httpx.Response(200, json={"system": {"comfyui_version": "0.3.0"}})
        if path == "/customnode/installed":
            return httpx.Response(404, json={})
        if path == "/upload/image":
            return httpx.Response(200, json={"name": "uploaded.png", "subfolder": "", "type": "input"})
        if path == "/prompt":
            payload = json.loads(request.content.decode("utf-8"))
            if on_prompt is not None:
                on_prompt(payload["prompt"])
            with lock:
                counter["n"] += 1
                pid = f"p-{counter['n']}"
            return httpx.Response(200, json={"prompt_id": pid})
        if path.startswith("/history/"):
            pid = path.rsplit("/", 1)[-1]
            return httpx.Response(
                200,
                json={
                    pid: {
                        "status": {"completed": True, "status_str": "success"},
                        "outputs": {
                            "8": {"images": [{"filename": f"{pid}.png", "subfolder": "", "type": "output"}]}
                        },
                    }
                },
            )
        if path == "/view":
            return httpx.Response(200, content=img_bytes, headers={"content-type": "image/png"})
        return httpx.Response(404, json={"error": path})

    return httpx.MockTransport(handler)


def _bundled_t2i() -> WorkflowPack:
    packs = {p.mapping.id: p for p in load_bundled_packs()}
    return packs["generate.comfyui-t2i"]


# ------------------------------------------------------------------ ProjectWorkflowStore


def test_copy_on_edit_from_bundled_never_modifies_bundled_pack(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    bundled = _bundled_t2i()
    assert bundled.origin == "bundled"
    assert bundled.source_dir is not None
    before_wf = (bundled.source_dir / "workflow.json").read_bytes()
    before_map = (bundled.source_dir / "mapping.json").read_bytes()

    store = ProjectWorkflowStore(proj)
    copied = store.copy_from_pack(bundled, note="Initial project copy")
    assert copied.origin == "project"
    assert copied.revision == "r0001"
    assert copied.workflow_snapshot == "workflows/generate.comfyui-t2i/revisions/r0001/workflow.json"
    assert copied.mapping_snapshot == "workflows/generate.comfyui-t2i/revisions/r0001/mapping.json"

    # Bundled pack bytes are untouched.
    assert (bundled.source_dir / "workflow.json").read_bytes() == before_wf
    assert (bundled.source_dir / "mapping.json").read_bytes() == before_map

    # Snapshot files exist under <project>/workflows/ and match hashes.
    wf_snap = proj / copied.workflow_snapshot
    map_snap = proj / copied.mapping_snapshot
    assert wf_snap.is_file() and map_snap.is_file()
    loaded_rev = store.load_revision("generate.comfyui-t2i", "r0001")
    assert loaded_rev.workflow_hash == copied.workflow_hash
    assert loaded_rev.mapping_hash == copied.mapping_hash


def test_copy_on_edit_from_user_pack_leaves_user_dir_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_dir = tmp_path / "user-packs"
    user_pack_dir = user_dir / "custom-t2i"
    user_pack_dir.mkdir(parents=True)
    bundled = _bundled_t2i()
    assert bundled.source_dir is not None
    (user_pack_dir / "workflow.json").write_bytes((bundled.source_dir / "workflow.json").read_bytes())
    (user_pack_dir / "mapping.json").write_bytes((bundled.source_dir / "mapping.json").read_bytes())
    monkeypatch.setenv(COMFYUI_PACKS_DIR_ENV, str(user_dir))

    user_pack = load_pack(user_pack_dir, origin="user")
    proj = tmp_path / "proj"
    proj.mkdir()
    store = ProjectWorkflowStore(proj)
    copied = store.copy_from_pack(user_pack, new_id="generate.comfyui-t2i-custom")
    assert copied.mapping.id == "generate.comfyui-t2i-custom"
    meta = store.load_meta("generate.comfyui-t2i-custom")
    assert meta.origin == "user"
    assert meta.origin_pack_id == "generate.comfyui-t2i"

    # Attempting to point a ProjectWorkflowStore at BUNDLED_PACKS_DIR or user packs dir is refused.
    with pytest.raises(WorkflowStoreError, match="read-only"):
        ProjectWorkflowStore(BUNDLED_PACKS_DIR)
    with pytest.raises(WorkflowStoreError, match="read-only"):
        ProjectWorkflowStore(user_dir)


def test_revisions_are_immutable_and_revert_preserves_history(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    bundled = _bundled_t2i()
    store = ProjectWorkflowStore(proj)

    r1 = store.copy_from_pack(bundled, note="baseline")
    assert r1.revision == "r0001"

    # Edit workflow for r0002 with a diff.json.
    wf2 = copy.deepcopy(r1.workflow)
    wf2["6"]["inputs"]["steps"] = 30
    r2 = store.save_revision(
        "generate.comfyui-t2i",
        wf2,
        r1.mapping,
        diff={"changed": [{"node": "6", "input": "steps", "before": 25, "after": 30}]},
        note="increase steps",
    )
    assert r2.revision == "r0002"
    assert r2.workflow_hash != r1.workflow_hash
    diff_path = proj / "workflows/generate.comfyui-t2i/revisions/r0002/diff.json"
    assert diff_path.is_file()
    assert json.loads(diff_path.read_text(encoding="utf-8"))["changed"][0]["after"] == 30

    # Invalid edit writes nothing and leaves r0002 active.
    bad_wf = copy.deepcopy(wf2)
    bad_wf.pop("6")  # breaks mapping references
    with pytest.raises(WorkflowStoreError):
        store.save_revision("generate.comfyui-t2i", bad_wf, r1.mapping)
    assert store.load_pack("generate.comfyui-t2i").revision == "r0002"
    assert not (proj / "workflows/generate.comfyui-t2i/revisions/r0003").exists()

    # Revert to r0001 restores active files WITHOUT deleting r0002.
    reverted = store.revert_to_revision("generate.comfyui-t2i", "r0001")
    assert reverted.revision == "r0001"
    assert reverted.workflow_hash == r1.workflow_hash
    assert (proj / "workflows/generate.comfyui-t2i/revisions/r0002/workflow.json").is_file()
    # r0002 is still loadable for historical run reconstruction.
    assert store.load_revision("generate.comfyui-t2i", "r0002").workflow_hash == r2.workflow_hash

    # Next edit after revert allocates r0003 with parent r0001, never overwriting r0002.
    wf3 = copy.deepcopy(r1.workflow)
    wf3["6"]["inputs"]["steps"] = 24
    r3 = store.save_revision("generate.comfyui-t2i", wf3, r1.mapping, note="try 24 steps")
    assert r3.revision == "r0003"
    meta = store.load_meta("generate.comfyui-t2i")
    assert meta.current_revision == "r0003"
    rec3 = meta.revision_record("r0003")
    assert rec3 is not None and rec3.parent == "r0001"
    assert store.load_revision("generate.comfyui-t2i", "r0002").workflow["6"]["inputs"]["steps"] == 30


def test_deactivate_override_falls_back_while_keeping_snapshots(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    store = ProjectWorkflowStore(proj)
    r1 = store.copy_from_pack(_bundled_t2i())
    assert [p.mapping.id for p in load_project_packs(proj)] == ["generate.comfyui-t2i"]

    meta = store.deactivate_pack("generate.comfyui-t2i")
    assert not meta.active
    assert load_project_packs(proj) == []
    assert store.list_packs() == []
    assert len(store.list_packs(include_inactive=True)) == 1
    # Historical snapshot is still intact and verifiable.
    hist = store.load_revision("generate.comfyui-t2i", "r0001")
    assert hist.workflow_hash == r1.workflow_hash

    # Reactivating allocates r0002 without touching r0001.
    r2 = store.copy_from_pack(_bundled_t2i(), note="reactivated")
    assert r2.revision == "r0002"
    assert len(load_project_packs(proj)) == 1


def test_tampered_snapshot_detected_and_path_traversal_rejected(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    store = ProjectWorkflowStore(proj)
    r1 = store.copy_from_pack(_bundled_t2i())

    # Reject invalid slugs and revision IDs.
    for bad_slug in ("../escape", "a/b", "UPPER", "bad.", ""):
        with pytest.raises(WorkflowStoreError):
            store.load_pack(bad_slug)
    for bad_rev in ("r1", "../r0001", "v0001", ""):
        with pytest.raises(WorkflowStoreError):
            store.load_revision("generate.comfyui-t2i", bad_rev)

    # Tamper with snapshot file -> hash check fails on load_revision and revert.
    assert r1.workflow_snapshot is not None
    snap_path = proj / r1.workflow_snapshot
    wf = json.loads(snap_path.read_text(encoding="utf-8"))
    wf["6"]["inputs"]["steps"] = 99
    snap_path.write_text(json.dumps(wf), encoding="utf-8")

    with pytest.raises(WorkflowStoreError, match="hash mismatch"):
        store.load_revision("generate.comfyui-t2i", "r0001")
    with pytest.raises(WorkflowStoreError, match="hash mismatch"):
        store.revert_to_revision("generate.comfyui-t2i", "r0001")


# ------------------------------------------------------------------ Run data & live reload integration


def test_an_edited_pack_is_another_plugin_and_a_reloaded_one_is_not(tmp_path: Path) -> None:
    """What the core compares before a job of the assistant; the pack's version stays the same."""
    proj = tmp_path / "proj"
    proj.mkdir()
    store = ProjectWorkflowStore(proj)
    first = store.copy_from_pack(_bundled_t2i())
    registry = pl.PluginRegistry()
    registry.register_project_loader(_project_plugin_factories, origin="packs")
    registry.set_project(proj)

    def now() -> tuple[pl.Registered, pl.PluginIdentity]:
        entry = registry.get_entry(first.mapping.id)
        assert entry is not None
        return entry, pl.plugin_identity(entry)

    before, identity = now()
    assert identity.workflow_hash == first.workflow_hash
    registry.reload_project()
    again, same = now()
    assert again.plugin is not before.plugin and same == identity

    workflow = copy.deepcopy(first.workflow)
    workflow["6"]["inputs"]["steps"] = 7
    store.save_revision(first.mapping.id, workflow, first.mapping)
    assert now()[1] == identity  # what runs is the pack the plugin holds, until the reload
    registry.reload_project()
    edited, other = now()
    assert edited.plugin.version == before.plugin.version and other != identity


def test_run_records_revision_and_snapshot_paths_in_result_and_run_store(tmp_path: Path) -> None:
    proj_dir = tmp_path / "proj"
    op = project_store.create(proj_dir)
    store = ProjectWorkflowStore(op.folder)
    pack = store.copy_from_pack(_bundled_t2i(), note="for run")

    transport = _make_mock_comfyui_transport()
    plugin = ComfyUIPlugin(pack, base_url="http://comfy.test", transport=transport)
    registry = pl.PluginRegistry()
    registry.register_project_plugin(plugin, origin=str(pack.source_dir))

    cut_a = _save_image(op.folder / "cuts/a.png", (200, 100, 100))
    cut_b = _save_image(op.folder / "cuts/b.png", (100, 100, 200))
    run_store = RunStore(op.folder)
    queue = JobQueue(registry)
    try:
        job_input = pl.GenerateInput(cut_a=cut_a, cut_b=cut_b, prompt="manga panel")
        info = queue.submit(plugin.id, job_input, op.folder / "runs", seed=42)
        done = queue.wait(info.id, timeout=5.0)
        assert done.state is JobState.SUCCEEDED
        assert done.data["workflow_hash"] == pack.workflow_hash
        assert done.data["mapping_hash"] == pack.mapping_hash
        assert done.data["workflow_revision"] == "r0001"
        assert (
            done.data["workflow_snapshot"] == "workflows/generate.comfyui-t2i/revisions/r0001/workflow.json"
        )
        assert done.data["mapping_snapshot"] == "workflows/generate.comfyui-t2i/revisions/r0001/mapping.json"

        # Persist in RunStore and verify it round-trips cleanly.
        settings_model = plugin.settings_schema()
        key = run_store.cache_key(plugin, job_input, settings_model, done.seed)
        record = run_store.record(done, plugin, key)
        loaded = run_store.get(record.id)
        assert loaded is not None
        assert loaded.data["workflow_revision"] == "r0001"
        assert loaded.data["workflow_snapshot"] == pack.workflow_snapshot
        assert loaded.data["mapping_snapshot"] == pack.mapping_snapshot
    finally:
        queue.shutdown()


def test_comfyui_inflight_job_keeps_old_pack_across_live_reload_and_unload(tmp_path: Path) -> None:
    proj_dir = tmp_path / "proj"
    op = project_store.create(proj_dir)
    store = ProjectWorkflowStore(op.folder)
    r1 = store.copy_from_pack(_bundled_t2i(), note="r1")

    started = threading.Event()
    release = threading.Event()
    seen_steps: list[int] = []

    def on_prompt(prompt_graph: dict[str, Any]) -> None:
        steps = int(prompt_graph["6"]["inputs"]["steps"])
        seen_steps.append(steps)
        if len(seen_steps) == 1:
            started.set()
            release.wait(timeout=5.0)

    transport = _make_mock_comfyui_transport(on_prompt=on_prompt)

    registry = pl.PluginRegistry()
    # Register bundled base pack first.
    registry.add(
        ComfyUIPlugin(_bundled_t2i(), base_url="http://comfy.test", transport=transport),
        pl.Source.ENTRY_POINT,
        "bundled",
    )
    registry.register_project_loader(
        lambda folder: _project_plugin_factories(folder, base_url="http://comfy.test", transport=transport),
        origin="komadirector-comfyui:project",
    )

    state = CoreState(plugins=registry)
    state.set_project(op)
    assert registry.get_entry("generate.comfyui-t2i") is not None
    assert registry.get_entry("generate.comfyui-t2i").source is pl.Source.PROJECT  # type: ignore[union-attr]

    cut_a = _save_image(op.folder / "cuts/a.png", (200, 100, 100))
    cut_b = _save_image(op.folder / "cuts/b.png", (100, 100, 200))
    job_input = pl.GenerateInput(cut_a=cut_a, cut_b=cut_b, prompt="scene")

    try:
        # Start job 1 on r0001 (default steps=20).
        j1 = state.jobs.submit("generate.comfyui-t2i", job_input, op.folder / "runs", seed=1)
        assert started.wait(timeout=3.0)

        # Save r0002 with default steps=35 and live-reload while job 1 is in flight.
        wf2 = copy.deepcopy(r1.workflow)
        map2_dict = r1.mapping.model_dump(mode="python")
        map2_dict["parameters"]["steps"]["default"] = 35
        r2 = store.save_revision("generate.comfyui-t2i", wf2, map2_dict, note="steps=35")
        reload_res = state.reload_project_plugins()
        assert reload_res.changed_ids == ("generate.comfyui-t2i",)

        # Submit job 2 after reload (uses r0002 default steps=35).
        j2 = state.jobs.submit("generate.comfyui-t2i", job_input, op.folder / "runs", seed=2)
        release.set()

        done1 = state.jobs.wait(j1.id, timeout=5.0)
        done2 = state.jobs.wait(j2.id, timeout=5.0)
        assert done1.state is JobState.SUCCEEDED
        assert done2.state is JobState.SUCCEEDED
        assert done1.data["workflow_revision"] == "r0001"
        assert done1.data["mapping_hash"] == r1.mapping_hash
        assert done2.data["workflow_revision"] == "r0002"
        assert done2.data["mapping_hash"] == r2.mapping_hash
        assert seen_steps == [25, 35]

        # Closing project unloads project-local override and restores bundled entry.
        state.set_project(None)
        entry_after = registry.get_entry("generate.comfyui-t2i")
        assert entry_after is not None and entry_after.source is pl.Source.ENTRY_POINT
        assert len(project_plugins(op.folder)) == 1
    finally:
        release.set()
        state.shutdown()
