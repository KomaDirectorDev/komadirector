"""Per-cut preprocessing pipeline tests (FR-11)."""

from __future__ import annotations

import io
import os
import shutil
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageOps
from pydantic import BaseModel, Field

from komadirector import plugins as pl
from komadirector import project as pj
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import CoreState
from komadirector.project import cuts as cut_ops
from komadirector.project import preprocess as preprocess_ops

TOKEN = "t"
ORIGIN = "app://komadirector"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class AddRedSettings(BaseModel):
    delta: int = Field(20, ge=-255, le=255)


class AddRed:
    """Deterministic non-commutative preprocess plugin: adds `delta` to R channel."""

    id = "preprocess.test-add-red"
    version = "1"
    role = pl.Role.PREPROCESS
    capabilities: frozenset[str] = frozenset()
    settings_schema = AddRedSettings
    uses_seed = False

    def health(self) -> pl.Health:
        return pl.Health.ok()

    def run(self, job: pl.Job, settings: AddRedSettings, progress: pl.Progress) -> pl.Result:
        assert isinstance(job.input, pl.PreprocessInput)
        with Image.open(job.input.image) as im:
            rgb = im.convert("RGB")
            r, g, b = rgb.split()
            r2 = r.point(lambda v: max(0, min(255, v + settings.delta)))
            out = job.output_dir / "add_red.png"
            Image.merge("RGB", (r2, g, b)).save(out)
        progress.report(1.0, "done")
        return pl.Result.success([out])


class NoSettings(BaseModel):
    pass


class Invert:
    """Deterministic non-commutative preprocess plugin: inverts RGB channels."""

    id = "preprocess.test-invert"
    version = "1"
    role = pl.Role.PREPROCESS
    capabilities: frozenset[str] = frozenset()
    settings_schema = NoSettings
    uses_seed = False

    def health(self) -> pl.Health:
        return pl.Health.ok()

    def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
        assert isinstance(job.input, pl.PreprocessInput)
        with Image.open(job.input.image) as im:
            out = job.output_dir / "inverted.png"
            ImageOps.invert(im.convert("RGB")).save(out)
        progress.report(1.0, "done")
        return pl.Result.success([out])


class SeededInvert:
    """Preprocess plugin with `uses_seed = True` (default) to verify fixed-seed cache reuse."""

    id = "preprocess.test-seeded-invert"
    version = "1"
    role = pl.Role.PREPROCESS
    capabilities: frozenset[str] = frozenset()
    settings_schema = NoSettings
    uses_seed = True

    def health(self) -> pl.Health:
        return pl.Health.ok()

    def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
        assert isinstance(job.input, pl.PreprocessInput)
        with Image.open(job.input.image) as im:
            out = job.output_dir / "seeded_inverted.png"
            ImageOps.invert(im.convert("RGB")).save(out)
        progress.report(1.0, "done")
        return pl.Result.success([out], seed=job.seed)


class FailPreprocess:
    """Preprocess plugin that always fails, to test multi-step failure handling."""

    id = "preprocess.test-fail"
    version = "1"
    role = pl.Role.PREPROCESS
    capabilities: frozenset[str] = frozenset()
    settings_schema = NoSettings
    uses_seed = False

    def health(self) -> pl.Health:
        return pl.Health.ok()

    def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
        return pl.Result.failure("boom on step 2")


class PromptStub:
    id = "prompt.test-stub"
    version = "1"
    role = pl.Role.PROMPT
    capabilities: frozenset[str] = frozenset()
    settings_schema = NoSettings

    def health(self) -> pl.Health:
        return pl.Health.ok()

    def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
        return pl.Result.success([], data={"prompt": "hi"})


def _make_png(path: Path, color: tuple[int, int, int] = (40, 80, 120)) -> Path:
    Image.new("RGB", (32, 32), color).save(path)
    return path


def _pixel_of_response(content: bytes) -> tuple[int, int, int]:
    with Image.open(io.BytesIO(content)) as im:
        px = im.convert("RGB").getpixel((0, 0))
        assert isinstance(px, tuple)
        return (int(px[0]), int(px[1]), int(px[2]))


def _wait_all_jobs_done(client: TestClient, expected_min: int, timeout: float = 5.0) -> list[dict[str, Any]]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        jobs: list[dict[str, Any]] = client.get("/jobs", headers=AUTH).json()["jobs"]
        if len(jobs) >= expected_min and all(
            j["state"] in ("succeeded", "failed", "cancelled") for j in jobs
        ):
            return jobs
        time.sleep(0.02)
    raise AssertionError("jobs did not finish in time")


@pytest.fixture
def client(tmp_path: Path) -> Iterator[tuple[TestClient, Path]]:
    registry = pl.discover(
        builtin=[AddRed, Invert, SeededInvert, FailPreprocess, PromptStub],
        entry_points=False,
        folders=[],
    )
    state = CoreState(plugins=registry)
    app = create_app(ApiConfig(token=TOKEN, allowed_origins=[ORIGIN]), state=state)
    proj = tmp_path / "proj"
    with TestClient(app, base_url="http://127.0.0.1") as tc:
        assert tc.post("/project/create", headers=AUTH, json={"folder": str(proj)}).status_code == 200
        src = _make_png(tmp_path / "page1.png", color=(40, 80, 120))
        assert tc.post("/cuts/import", headers=AUTH, json={"files": [str(src)]}).status_code == 200
        yield tc, proj


# ------------------------------------------------------------------ unit: project.preprocess


def test_set_steps_add_remove_reorder_and_invalidation(tmp_path: Path) -> None:
    op = pj.create(tmp_path / "p")
    src = _make_png(tmp_path / "a.png")
    cut = cut_ops.import_files(op, [src]).cuts[0]

    # Add two steps
    updated = preprocess_ops.set_steps(
        op,
        cut.id,
        [
            preprocess_ops.StepSpec(plugin_id="preprocess.a", settings={"x": 1}),
            preprocess_ops.StepSpec(plugin_id="preprocess.b", settings={"y": 2}),
        ],
    )
    assert [s.id for s in updated.preprocess] == ["s001", "s002"]
    assert updated.derived is None

    # Simulate step outputs in derived/
    d1 = preprocess_ops.copy_to_derived(op, cut.id, "s001", "r1", src)
    assert d1.startswith("derived/")
    assert preprocess_ops.record_step_output(
        op, cut.id, "s001", "r1", d1, expected_plugin_id="preprocess.a", expected_settings={"x": 1}
    )
    # Intermediate step does not set Cut.derived until the final enabled step finishes
    assert op.project.cuts[0].preprocess[0].output == d1
    assert op.project.cuts[0].derived is None
    d2 = preprocess_ops.copy_to_derived(op, cut.id, "s002", "r2", src)
    assert preprocess_ops.record_step_output(
        op, cut.id, "s002", "r2", d2, expected_plugin_id="preprocess.b", expected_settings={"y": 2}
    )
    assert op.project.cuts[0].derived == d2

    # Adding an unrun 3rd step preserves outputs of steps 1 and 2, and clears derived until complete
    s1, s2 = op.project.cuts[0].preprocess
    updated = preprocess_ops.set_steps(
        op,
        cut.id,
        [
            preprocess_ops.StepSpec(id=s1.id, plugin_id=s1.plugin_id, settings=s1.settings),
            preprocess_ops.StepSpec(id=s2.id, plugin_id=s2.plugin_id, settings=s2.settings),
            preprocess_ops.StepSpec(plugin_id="preprocess.c"),
        ],
    )
    assert updated.preprocess[0].output == d1
    assert updated.preprocess[1].output == d2
    assert updated.preprocess[2].output is None
    assert updated.derived is None

    # Removing step 2 keeps step 1 output and reverts derived to d1
    updated = preprocess_ops.set_steps(
        op,
        cut.id,
        [preprocess_ops.StepSpec(id=s1.id, plugin_id=s1.plugin_id, settings=s1.settings)],
    )
    assert updated.preprocess[0].output == d1
    assert updated.derived == d1

    # Reordering or changing settings invalidates affected steps and clears derived
    updated = preprocess_ops.set_steps(
        op,
        cut.id,
        [
            preprocess_ops.StepSpec(id=s2.id, plugin_id=s2.plugin_id, settings=s2.settings),
            preprocess_ops.StepSpec(id=s1.id, plugin_id=s1.plugin_id, settings=s1.settings),
        ],
    )
    assert [s.output for s in updated.preprocess] == [None, None]
    assert updated.derived is None

    # Duplicate cut deep-copies preprocess steps independently
    dup = cut_ops.duplicate(op, [cut.id])[0]
    assert [s.plugin_id for s in dup.preprocess] == ["preprocess.b", "preprocess.a"]
    preprocess_ops.set_steps(op, dup.id, [])
    assert len(op.project.cuts[0].preprocess) == 2
    assert op.project.cuts[1].preprocess == []


def test_copy_to_derived_retries_transient_windows_replace_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    op = pj.create(tmp_path / "p")
    src = _make_png(tmp_path / "a.png")
    cut = cut_ops.import_files(op, [src]).cuts[0]

    calls = 0
    real_replace = os.replace

    def flaky_replace(s: str | os.PathLike[str], d: str | os.PathLike[str]) -> None:
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise PermissionError(5, "Access is denied")
        real_replace(s, d)

    monkeypatch.setattr(os, "replace", flaky_replace)
    monkeypatch.setattr(sys, "platform", "win32")

    rel = preprocess_ops.copy_to_derived(op, cut.id, "s001", "r1", src)
    assert calls == 3
    target = op.resolve(rel)
    assert target.read_bytes() == src.read_bytes()
    assert list(target.parent.glob(".tmp_*")) == []


# ------------------------------------------------------------------ API: pipeline execution


def test_preprocess_pipeline_chains_steps_preserves_original_and_reorders(
    client: tuple[TestClient, Path],
) -> None:
    tc, proj = client
    orig_bytes = (proj / "cuts" / "c001.png").read_bytes()

    # Configure two non-commutative steps: AddRed(+20) then Invert
    # Original R=40 -> AddRed(+20) => R=60 -> Invert => R=195
    r = tc.put(
        "/cuts/c001/preprocess",
        headers=AUTH,
        json={
            "steps": [
                {"pluginId": "preprocess.test-add-red", "settings": {"delta": 20}, "enabled": True},
                {"pluginId": "preprocess.test-invert", "settings": {}, "enabled": True},
            ]
        },
    )
    assert r.status_code == 200
    steps = r.json()["project"]["cuts"][0]["preprocess"]
    assert [s["id"] for s in steps] == ["s001", "s002"]

    # Run pipeline
    run_res = tc.post("/cuts/c001/preprocess/run", headers=AUTH, json={"useCache": True})
    assert run_res.status_code == 200
    jobs = _wait_all_jobs_done(tc, expected_min=2)
    assert all(j["state"] == "succeeded" for j in jobs)

    # Check derived output & original untouched
    cut = tc.get("/project", headers=AUTH).json()["project"]["cuts"][0]
    assert cut["derived"] is not None
    assert cut["derived"].startswith("derived/")
    assert (proj / "cuts" / "c001.png").read_bytes() == orig_bytes
    assert all(s["output"] is not None and s["runId"] is not None for s in cut["preprocess"])

    # Source vs Result image endpoints return distinct images
    src_img = tc.get("/img/cut/c001?w=0&derived=false", headers=AUTH)
    res_img = tc.get("/img/cut/c001?w=0&derived=true", headers=AUTH)
    assert src_img.status_code == 200 and res_img.status_code == 200
    assert _pixel_of_response(src_img.content) == (40, 80, 120)
    assert _pixel_of_response(res_img.content) == (195, 175, 135)

    # Reorder: Invert first, then AddRed(+20)
    # Original R=40 -> Invert => R=215 -> AddRed(+20) => R=235
    r = tc.put(
        "/cuts/c001/preprocess",
        headers=AUTH,
        json={
            "steps": [
                {"id": "s002", "pluginId": "preprocess.test-invert", "settings": {}, "enabled": True},
                {
                    "id": "s001",
                    "pluginId": "preprocess.test-add-red",
                    "settings": {"delta": 20},
                    "enabled": True,
                },
            ]
        },
    )
    assert r.status_code == 200
    assert r.json()["project"]["cuts"][0]["derived"] is None

    run_res2 = tc.post("/cuts/c001/preprocess/run", headers=AUTH, json={"useCache": True})
    assert run_res2.status_code == 200
    _wait_all_jobs_done(tc, expected_min=4)

    res_img2 = tc.get("/img/cut/c001?w=0&derived=true", headers=AUTH)
    assert _pixel_of_response(res_img2.content) == (235, 175, 135)
    # Original still untouched
    assert (proj / "cuts" / "c001.png").read_bytes() == orig_bytes

    # Cache hit on repeat run succeeds synchronously for both steps
    run_res3 = tc.post("/cuts/c001/preprocess/run", headers=AUTH, json={"useCache": True})
    assert run_res3.status_code == 200
    cached_jobs = run_res3.json()["jobs"]
    assert len(cached_jobs) == 2
    assert all(j["cachedFrom"] is not None for j in cached_jobs)


def test_preprocess_disable_or_remove_clears_derived_and_reopen_after_move(
    client: tuple[TestClient, Path], tmp_path: Path
) -> None:
    tc, proj = client
    tc.put(
        "/cuts/c001/preprocess",
        headers=AUTH,
        json={"steps": [{"pluginId": "preprocess.test-invert", "settings": {}, "enabled": True}]},
    )
    tc.post("/cuts/c001/preprocess/run", headers=AUTH, json={"useCache": True})
    _wait_all_jobs_done(tc, expected_min=1)
    assert tc.get("/project", headers=AUTH).json()["project"]["cuts"][0]["derived"] is not None

    # Close, move folder, reopen -> derived and steps stay valid
    assert tc.post("/project/close", headers=AUTH).status_code == 204
    moved = tmp_path / "moved_proj"
    shutil.move(str(proj), str(moved))
    reopen = tc.post("/project/open", headers=AUTH, json={"folder": str(moved)})
    assert reopen.status_code == 200
    reopened_cut = reopen.json()["project"]["cuts"][0]
    assert len(reopened_cut["preprocess"]) == 1
    assert reopened_cut["derived"] is not None
    assert _pixel_of_response(tc.get("/img/cut/c001?w=0&derived=true", headers=AUTH).content) == (
        215,
        175,
        135,
    )

    # Disabling the step clears derived
    step = reopened_cut["preprocess"][0]
    r = tc.put(
        "/cuts/c001/preprocess",
        headers=AUTH,
        json={"steps": [{"id": step["id"], "pluginId": step["pluginId"], "settings": {}, "enabled": False}]},
    )
    assert r.status_code == 200
    assert r.json()["project"]["cuts"][0]["derived"] is None

    # Running with 0 enabled steps returns no jobs and keeps derived=None
    run_empty = tc.post("/cuts/c001/preprocess/run", headers=AUTH, json={"useCache": True})
    assert run_empty.status_code == 200
    assert run_empty.json()["jobs"] == []
    assert run_empty.json()["project"]["project"]["cuts"][0]["derived"] is None


def test_preprocess_validation_errors(client: tuple[TestClient, Path]) -> None:
    tc, _ = client
    # Unknown cut
    assert tc.put("/cuts/c999/preprocess", headers=AUTH, json={"steps": []}).status_code == 400

    # Duplicate step IDs
    dup = tc.put(
        "/cuts/c001/preprocess",
        headers=AUTH,
        json={
            "steps": [
                {"id": "s1", "pluginId": "preprocess.test-invert"},
                {"id": "s1", "pluginId": "preprocess.test-invert"},
            ]
        },
    )
    assert dup.status_code == 400

    # Unknown plugin on run
    tc.put(
        "/cuts/c001/preprocess",
        headers=AUTH,
        json={"steps": [{"pluginId": "preprocess.does-not-exist"}]},
    )
    assert tc.post("/cuts/c001/preprocess/run", headers=AUTH, json={}).status_code == 404

    # Non-preprocess plugin on run
    tc.put(
        "/cuts/c001/preprocess",
        headers=AUTH,
        json={"steps": [{"pluginId": "prompt.test-stub"}]},
    )
    assert tc.post("/cuts/c001/preprocess/run", headers=AUTH, json={}).status_code == 400

    # Invalid settings on run
    tc.put(
        "/cuts/c001/preprocess",
        headers=AUTH,
        json={"steps": [{"pluginId": "preprocess.test-add-red", "settings": {"delta": 9999}}]},
    )
    assert tc.post("/cuts/c001/preprocess/run", headers=AUTH, json={}).status_code == 400


def test_preprocess_fixed_seed_reuses_cache_for_seeded_plugin(client: tuple[TestClient, Path]) -> None:
    tc, _ = client
    r = tc.put(
        "/cuts/c001/preprocess",
        headers=AUTH,
        json={"steps": [{"pluginId": "preprocess.test-seeded-invert", "settings": {}, "enabled": True}]},
    )
    assert r.status_code == 200

    first = tc.post("/cuts/c001/preprocess/run", headers=AUTH, json={"useCache": True})
    assert first.status_code == 200
    jobs = _wait_all_jobs_done(tc, expected_min=1)
    assert jobs[0]["state"] == "succeeded"
    assert jobs[0]["seed"] == 0

    second = tc.post("/cuts/c001/preprocess/run", headers=AUTH, json={"useCache": True})
    assert second.status_code == 200
    second_jobs = second.json()["jobs"]
    assert len(second_jobs) == 1
    assert second_jobs[0]["cachedFrom"] == jobs[0]["id"]


def test_preprocess_later_step_failure_leaves_derived_unset(client: tuple[TestClient, Path]) -> None:
    tc, _ = client
    r = tc.put(
        "/cuts/c001/preprocess",
        headers=AUTH,
        json={
            "steps": [
                {"pluginId": "preprocess.test-add-red", "settings": {"delta": 20}, "enabled": True},
                {"pluginId": "preprocess.test-fail", "settings": {}, "enabled": True},
                {"pluginId": "preprocess.test-invert", "settings": {}, "enabled": True},
            ]
        },
    )
    assert r.status_code == 200

    run_res = tc.post("/cuts/c001/preprocess/run", headers=AUTH, json={"useCache": False})
    assert run_res.status_code == 200
    jobs = _wait_all_jobs_done(tc, expected_min=2)
    assert len(jobs) == 2
    assert jobs[0]["state"] == "succeeded"
    assert jobs[1]["state"] == "failed"
    assert "boom on step 2" in (jobs[1]["error"] or "")

    cut = tc.get("/project", headers=AUTH).json()["project"]["cuts"][0]
    assert cut["preprocess"][0]["output"] is not None
    assert cut["preprocess"][1]["output"] is None
    assert cut["preprocess"][2]["output"] is None
    assert cut["derived"] is None
    # Downstream consumers asking for derived=true still get the original, not a half-processed image
    res_img = tc.get("/img/cut/c001?w=0&derived=true", headers=AUTH)
    assert _pixel_of_response(res_img.content) == (40, 80, 120)


def test_preprocess_later_step_start_error_records_failed_job(tmp_path: Path) -> None:
    registry = pl.discover(builtin=[AddRed, Invert], entry_points=False, folders=[])
    state = CoreState(plugins=registry)
    app = create_app(ApiConfig(token=TOKEN, allowed_origins=[ORIGIN]), state=state)
    proj = tmp_path / "proj"

    # Drop step 2's plugin after upfront validation so start_step(1, ...) fails inside the callback.
    real_get = registry.get_entry
    invert_calls = 0

    def disappearing_get(plugin_id: str) -> pl.Registered | None:
        nonlocal invert_calls
        if plugin_id == Invert.id:
            invert_calls += 1
            if invert_calls >= 2:
                return None
        return real_get(plugin_id)

    registry.get_entry = disappearing_get  # type: ignore[method-assign]

    with TestClient(app, base_url="http://127.0.0.1") as tc:
        assert tc.post("/project/create", headers=AUTH, json={"folder": str(proj)}).status_code == 200
        src = _make_png(tmp_path / "page1.png", color=(40, 80, 120))
        assert tc.post("/cuts/import", headers=AUTH, json={"files": [str(src)]}).status_code == 200
        assert (
            tc.put(
                "/cuts/c001/preprocess",
                headers=AUTH,
                json={
                    "steps": [
                        {"pluginId": AddRed.id, "settings": {"delta": 20}, "enabled": True},
                        {"pluginId": Invert.id, "settings": {}, "enabled": True},
                    ]
                },
            ).status_code
            == 200
        )
        run_res = tc.post("/cuts/c001/preprocess/run", headers=AUTH, json={"useCache": False})
        assert run_res.status_code == 200
        jobs = _wait_all_jobs_done(tc, expected_min=2)
        assert len(jobs) == 2
        assert jobs[0]["state"] == "succeeded"
        assert jobs[1]["state"] == "failed"
        assert jobs[1]["pluginId"] == Invert.id
        assert jobs[1]["tag"] == "preprocess c001 (2/2)"
        assert Invert.id in (jobs[1]["error"] or "")
        cut = tc.get("/project", headers=AUTH).json()["project"]["cuts"][0]
        assert cut["derived"] is None
