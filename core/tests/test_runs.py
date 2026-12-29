"""Run records and the result cache."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import BaseModel, ValidationError

from komadirector import plugins as pl
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import CoreState
from komadirector.jobs import JobQueue, JobState
from komadirector.runs import FileHasher, RunRecord, RunStore

TOKEN = "t"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class Strength(BaseModel):
    strength: float = 0.5
    fail: bool = False


class Copy:
    """Deterministic preprocess: the seed does not matter, so the cache ignores it."""

    id = "preprocess.fake-copy"
    version = "1.0"
    role = pl.Role.PREPROCESS
    capabilities: frozenset[str] = frozenset()
    settings_schema = Strength
    uses_seed = False
    model_licence = pl.ModelLicence(status="none")

    def __init__(self) -> None:
        self.calls = 0

    def health(self) -> pl.Health:
        return pl.Health.ok()

    def run(self, job: pl.Job, settings: Strength, progress: pl.Progress) -> pl.Result:
        self.calls += 1
        if settings.fail:
            return pl.Result.failure("bad input")
        assert isinstance(job.input, pl.PreprocessInput)
        out = job.output_dir / "copy.png"
        out.write_bytes(job.input.image.read_bytes())
        return pl.Result.success([out], data={"strength": settings.strength}, model="copy@1")


class Sample(Copy):
    """Seeded generator-like plugin."""

    id = "preprocess.fake-sample"
    uses_seed = True


@pytest.fixture
def plugins() -> tuple[Copy, Sample]:
    return Copy(), Sample()


@pytest.fixture
def client(plugins: tuple[Copy, Sample]) -> Iterator[TestClient]:
    registry = pl.PluginRegistry()
    registry.load_builtin([lambda: list(plugins)])
    config = ApiConfig(token=TOKEN, allowed_hosts=["testserver"])
    with TestClient(create_app(config, CoreState(plugins=registry))) as c:
        yield c


@pytest.fixture
def project(client: TestClient, tmp_path: Path) -> Path:
    folder = tmp_path / "project"
    assert client.post("/project/create", json={"folder": str(folder)}, headers=AUTH).status_code == 200
    files = []
    for i, color in enumerate([(1, 2, 3), (1, 2, 3), (9, 9, 9)]):  # c001 and c002 have the same pixels
        path = tmp_path / "in" / f"p{i}.png"
        path.parent.mkdir(exist_ok=True)
        Image.new("RGB", (16, 16), color).save(path)
        files.append(str(path))
    assert client.post("/cuts/import", json={"files": files}, headers=AUTH).status_code == 200
    return folder


def run(
    client: TestClient, plugin: str = "preprocess.fake-copy", image: str = "cuts/c001.png", **extra: Any
) -> dict[str, Any]:
    r = client.post("/jobs", json={"pluginId": plugin, "input": {"image": image}, **extra}, headers=AUTH)
    assert r.status_code == 200, r.text
    job_id = r.json()["id"]
    deadline = time.monotonic() + 5
    while True:
        job: dict[str, Any] = client.get(f"/jobs/{job_id}", headers=AUTH).json()
        if job["state"] in ("succeeded", "failed", "cancelled"):
            return job
        assert time.monotonic() < deadline
        time.sleep(0.01)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ------------------------------------------------------------------ records


def test_every_run_leaves_a_record(client: TestClient, project: Path) -> None:
    job = run(client, settings={"strength": 0.7}, tag="cut c001")
    path = project / "runs" / f"{job['id']}.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["pluginId"] == "preprocess.fake-copy" and record["pluginVersion"] == "1.0"
    assert record["settings"] == {"strength": 0.7, "fail": False}  # defaults filled in
    assert record["input"] == {"image": "cuts/c001.png"}
    assert record["inputHashes"] == {"cuts/c001.png": sha256(project / "cuts/c001.png")}
    assert record["outputs"] == [f"runs/{job['id']}/copy.png"]
    assert record["state"] == "succeeded" and record["error"] is None and record["model"] == "copy@1"
    assert record["seed"] == job["seed"] and record["tag"] == "cut c001"
    assert record["elapsedSec"] >= 0 and record["cachedFrom"] is None and len(record["cacheKey"]) == 64
    assert client.get(f"/runs/{job['id']}", headers=AUTH).json() == record

    failed = run(client, settings={"fail": True})
    failed_record = client.get(f"/runs/{failed['id']}", headers=AUTH).json()
    assert failed_record["state"] == "failed" and failed_record["error"] == "bad input"
    assert failed_record["outputs"] == []
    assert [r["id"] for r in client.get("/runs", headers=AUTH).json()["runs"]] == [job["id"], failed["id"]]


def test_a_cancelled_queued_job_is_recorded(tmp_path: Path) -> None:
    image = tmp_path / "a.png"
    image.write_bytes(b"A")
    registry = pl.PluginRegistry()
    registry.load_builtin([Copy])
    queue = JobQueue(registry, limits={"cpu": 0})  # nothing may start: the job stays queued
    store = RunStore(tmp_path)
    plugin = registry.get("preprocess.fake-copy")
    assert plugin is not None
    job_input = pl.PreprocessInput(image=image)
    key = store.cache_key(plugin, job_input, Strength(), seed=5)
    info = queue.submit(
        plugin.id,
        job_input,
        output_root=tmp_path / "runs",
        seed=5,
        on_finished=lambda i: (store.record(i, plugin, key), None)[1],
    )
    queue.cancel(info.id)
    assert queue.wait(info.id, 5).state is JobState.CANCELLED
    record = store.get(info.id)  # written before wait() returned
    assert record is not None and record.state is JobState.CANCELLED and record.started_at is None
    assert record.input == {"image": "a.png"} and record.outputs == []


# ------------------------------------------------------------------ cache


def test_identical_job_reuses_the_result(
    client: TestClient, project: Path, plugins: tuple[Copy, Sample]
) -> None:
    copy, _ = plugins
    first = run(client)
    second = run(client, seed=123)  # the seed is irrelevant for this plugin
    assert copy.calls == 1
    assert second["state"] == "succeeded" and second["cachedFrom"] == first["id"]
    assert second["outputs"] == first["outputs"] and second["data"] == first["data"]
    record = client.get(f"/runs/{second['id']}", headers=AUTH).json()
    assert record["cachedFrom"] == first["id"] and record["outputs"] == first["outputs"]


def test_timeline_licences_follow_original_outputs_and_derived_copies(
    client: TestClient, project: Path, plugins: tuple[Copy, Sample]
) -> None:
    url = "/timeline/model-licences"
    copy, sample = plugins
    copy.model_licence = pl.ModelLicence(name="Model author terms", non_commercial=True)
    sample.model_licence = pl.ModelLicence(name="Unused run", non_commercial=True)
    run(client, plugin=sample.id)
    original = run(client)
    assert client.get(url, headers=AUTH).json() == []
    # A later description differs, but using the original output preserves the original licence.
    copy.model_licence = pl.ModelLicence(status="none")
    cached = run(client, image="cuts/c002.png")
    assert cached["cachedFrom"] == original["id"]
    expected = {
        "pluginId": copy.id,
        "model": "copy@1",
        "licence": {
            "status": "declared",
            "name": "Model author terms",
            "url": None,
            "nonCommercial": True,
            "noServiceUse": None,
            "attributionRequired": None,
            "notes": None,
        },
    }
    assert client.get(f"/runs/{cached['id']}", headers=AUTH).json()["modelLicence"] == expected["licence"]
    assert client.get(f"/plugins/{copy.id}", headers=AUTH).json()["modelLicence"]["status"] == "none"
    steps = {"steps": [{"pluginId": copy.id, "enabled": True}]}
    assert client.put("/cuts/c002/preprocess", json=steps, headers=AUTH).status_code == 200
    result = client.post("/cuts/c002/preprocess/run", json={}, headers=AUTH)
    assert result.status_code == 200 and result.json()["project"]["project"]["cuts"][1]["derived"]
    assert client.post("/timeline/build", json={"folder": str(project)}, headers=AUTH).status_code == 200
    assert client.get(url, headers=AUTH).json() == [expected]


def test_same_content_at_another_path_hits(
    client: TestClient, project: Path, plugins: tuple[Copy, Sample]
) -> None:
    first = run(client, image="cuts/c001.png")
    second = run(client, image="cuts/c002.png")  # same pixels, same bytes
    assert sha256(project / "cuts/c001.png") == sha256(project / "cuts/c002.png")
    assert second["cachedFrom"] == first["id"] and plugins[0].calls == 1


@pytest.mark.parametrize(
    "change",
    [
        {"image": "cuts/c003.png"},  # other content
        {"settings": {"strength": 0.9}},
        {"useCache": False},
    ],
)
def test_changes_miss_the_cache(
    client: TestClient, project: Path, plugins: tuple[Copy, Sample], change: dict[str, Any]
) -> None:
    run(client)
    second = run(client, **change)
    assert second["cachedFrom"] is None and plugins[0].calls == 2


def test_seeded_plugins_hit_only_with_the_same_seed(
    client: TestClient, project: Path, plugins: tuple[Copy, Sample]
) -> None:
    sample = plugins[1]
    run(client, plugin="preprocess.fake-sample")
    run(client, plugin="preprocess.fake-sample")  # no seed: a new random one, a new result
    assert sample.calls == 2
    a = run(client, plugin="preprocess.fake-sample", seed=7)
    b = run(client, plugin="preprocess.fake-sample", seed=7)
    c = run(client, plugin="preprocess.fake-sample", seed=8)
    assert sample.calls == 4 and b["cachedFrom"] == a["id"] and c["cachedFrom"] is None


def test_failures_and_lost_outputs_are_not_reused(
    client: TestClient, project: Path, plugins: tuple[Copy, Sample]
) -> None:
    run(client, settings={"fail": True})
    run(client, settings={"fail": True})
    assert plugins[0].calls == 2
    first = run(client)
    (project / first["outputs"][0]).unlink()  # e.g. the user cleaned up candidates
    second = run(client)
    assert second["cachedFrom"] is None and plugins[0].calls == 4


def test_the_cache_survives_reopening_the_project(
    client: TestClient, project: Path, plugins: tuple[Copy, Sample]
) -> None:
    first = run(client)
    client.post("/project/close", headers=AUTH)
    assert client.post("/project/open", json={"folder": str(project)}, headers=AUTH).status_code == 200
    second = run(client)
    assert second["cachedFrom"] == first["id"] and plugins[0].calls == 1


def test_runs_need_a_project(client: TestClient) -> None:
    assert client.get("/runs", headers=AUTH).status_code == 409


def test_unknown_run(client: TestClient, project: Path) -> None:
    assert client.get("/runs/nope", headers=AUTH).status_code == 404


# ------------------------------------------------------------------ store details


def test_unreadable_records_are_skipped(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    runs.mkdir()
    (runs / "broken.json").write_text("{not json", encoding="utf-8")
    (runs / "other.json").write_text('{"version": 1}', encoding="utf-8")
    assert RunStore(tmp_path).list() == []


def test_file_hasher_notices_changes(tmp_path: Path) -> None:
    f = tmp_path / "a.bin"
    f.write_bytes(b"one")
    hasher = FileHasher()
    first = hasher(f)
    assert hasher(f) == first == sha256(f)
    f.write_bytes(b"two!")
    assert hasher(f) == sha256(f) != first


def test_cache_key_parts(tmp_path: Path) -> None:
    a = tmp_path / "a.png"
    a.write_bytes(b"A")
    store = RunStore(tmp_path)
    copy, sample = pl.check_plugin(Copy()), pl.check_plugin(Sample())
    image = pl.PreprocessInput(image=a)
    base = store.cache_key(sample, image, Strength(), seed=1)
    assert base.input == {"image": "a.png"}
    assert store.cache_key(sample, image, Strength(), seed=1).key == base.key
    assert store.cache_key(sample, image, Strength(), seed=2).key != base.key
    assert (
        store.cache_key(copy, image, Strength(), seed=1).key
        == store.cache_key(copy, image, Strength(), seed=2).key
    )

    class Newer(Sample):
        version = "1.1"

    assert store.cache_key(pl.check_plugin(Newer()), image, Strength(), seed=1).key != base.key

    # `cache_tag()` (e.g. the runtime a plugin starts) is part of the key; an empty tag changes nothing.
    class Tagged(Sample):
        tag = "runtime 1"

        def cache_tag(self) -> str:
            return self.tag

    tagged = Tagged()
    checked = pl.check_plugin(tagged)
    first = store.cache_key(checked, image, Strength(), seed=1).key
    assert first != base.key
    tagged.tag = "runtime 2"
    assert store.cache_key(checked, image, Strength(), seed=1).key != first
    tagged.tag = ""
    assert store.cache_key(checked, image, Strength(), seed=1).key == base.key


def test_run_record_rejects_escaping_outputs_and_lookup_verifies_confinement(tmp_path: Path) -> None:
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"secret")
    proj = tmp_path / "proj"
    runs = proj / "runs"
    runs.mkdir(parents=True)
    base_record = {
        "version": 1,
        "id": "r1",
        "pluginId": "preprocess.fake-copy",
        "pluginVersion": "1.0",
        "role": "preprocess",
        "tag": "",
        "state": "succeeded",
        "error": None,
        "settings": {},
        "seed": 1,
        "input": {},
        "inputHashes": {},
        "outputs": ["../outside.png"],
        "data": {},
        "model": None,
        "cacheKey": "k",
        "cachedFrom": None,
        "createdAt": "2026-12-07T00:00:00Z",
        "startedAt": None,
        "finishedAt": None,
        "elapsedSec": 0.1,
        "coreVersion": "0.1.0",
        "contractVersion": "1",
    }
    with pytest.raises(ValidationError):
        RunRecord.model_validate(base_record)
    (runs / "r1.json").write_text(json.dumps(base_record), encoding="utf-8")
    store = RunStore(proj)
    assert store.lookup("k") is None
