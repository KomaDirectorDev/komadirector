"""Two-stage generation and batch cancel through the API."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from komadirector_fake.generate import FakeBlend
from PIL import Image
from pydantic import BaseModel

from komadirector import plugins as pl
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import CoreState

TOKEN = "t"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class NoSettings(BaseModel):
    pass


class Slow:
    """A GPU-pool generator (one at a time) that runs until released."""

    id = "generate.fake-slow"
    version = "1"
    role = pl.Role.GENERATE
    resource = "gpu"
    capabilities: frozenset[str] = frozenset()
    settings_schema = NoSettings
    release = threading.Event()

    def health(self) -> pl.Health:
        return pl.Health.ok()

    def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
        while not self.release.wait(0.005):
            progress.check_cancelled()
        out = job.output_dir / "x.png"
        Image.new("RGB", (4, 4)).save(out)
        return pl.Result.success([out], seed=job.seed)


class SlowCpu(Slow):
    """Like `Slow`, in the CPU pool (two at a time), to hold a CPU job in the queue."""

    id = "generate.fake-slow-cpu"
    resource = "cpu"


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    registry = pl.PluginRegistry()
    registry.load_builtin([FakeBlend, Slow, SlowCpu])
    config = ApiConfig(token=TOKEN, allowed_origins=["app://komadirector"], allowed_hosts=["testserver"])
    with TestClient(create_app(config, CoreState(plugins=registry))) as c:
        yield c


@pytest.fixture
def opened(client: TestClient, tmp_path: Path) -> Path:
    folder = tmp_path / "project"
    assert client.post("/project/create", json={"folder": str(folder)}, headers=AUTH).status_code == 200
    files = []
    for i, colour in enumerate(((200, 30, 30), (30, 30, 200)), 1):
        path = tmp_path / "in" / f"p{i}.png"
        path.parent.mkdir(exist_ok=True)
        Image.new("RGB", (400, 300), colour).save(path)
        files.append(str(path))
    assert client.post("/cuts/import", json={"files": files}, headers=AUTH).status_code == 200
    return folder


def wait_for(client: TestClient, job_id: str, state: str) -> dict[str, Any]:
    deadline = time.monotonic() + 5
    while True:
        job: dict[str, Any] = client.get(f"/jobs/{job_id}", headers=AUTH).json()
        if job["state"] == state:
            return job
        assert time.monotonic() < deadline, job
        time.sleep(0.01)


def _generate(extra: dict[str, Any]) -> dict[str, Any]:
    return {
        "pluginId": "generate.fake-blend",
        "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png", "count": 2},
        "gap": ["c001", "c002"],
        **extra,
    }


def _size(opened: Path, rel: str) -> tuple[int, int]:
    with Image.open(opened / rel) as im:
        return im.size


def test_preview_then_final_share_the_seed_and_record_the_difference(
    client: TestClient, opened: Path
) -> None:
    r = client.post("/jobs", json=_generate({"stage": "preview", "seed": 5}), headers=AUTH)
    assert r.status_code == 200, r.text
    preview = wait_for(client, r.json()["id"], "succeeded")
    assert preview["stage"] == "preview" and preview["follows"] is None
    assert preview["settingsDiff"] == {"max_side": {"preview": 128, "final": 0}}
    assert _size(opened, preview["outputs"][0]) == (128, 96)
    # A preview is not a candidate: the gap has no run until the author keeps it.
    assert not any(g["runs"] for g in client.get("/project", headers=AUTH).json()["project"]["gaps"])

    r = client.post(f"/jobs/{preview['id']}/finalize", json={}, headers=AUTH)
    assert r.status_code == 200, r.text
    final = wait_for(client, r.json()["id"], "succeeded")
    assert final["stage"] == "final" and final["follows"] == preview["id"]
    assert final["seed"] == preview["seed"] == 5
    assert final["settingsDiff"] == {"max_side": {"preview": 128, "final": 0}}
    assert _size(opened, final["outputs"][0]) == (400, 300)
    assert final["data"]["weights"] == preview["data"]["weights"]  # same seed, same draw

    gaps = client.get("/project", headers=AUTH).json()["project"]["gaps"]
    assert [run["outputs"] for g in gaps for run in g["runs"]] == [final["outputs"]]

    records = {rec["id"]: rec for rec in client.get("/runs", headers=AUTH).json()["runs"]}
    assert records[final["id"]]["follows"] == preview["id"]
    assert records[preview["id"]]["stage"] == "preview"
    assert records[final["id"]]["settingsDiff"] == final["settingsDiff"]


def test_final_overrides_and_caller_preview_values(client: TestClient, opened: Path) -> None:
    body = _generate(
        {"stage": "preview", "seed": 1, "settings": {"noise": 0.1}, "previewSettings": {"noise": 0}}
    )
    preview = wait_for(client, client.post("/jobs", json=body, headers=AUTH).json()["id"], "succeeded")
    assert preview["settingsDiff"] == {
        "max_side": {"preview": 128, "final": 0},
        "noise": {"preview": 0.0, "final": 0.1},
    }
    r = client.post(f"/jobs/{preview['id']}/finalize", json={"settings": {"max_side": 200}}, headers=AUTH)
    final = wait_for(client, r.json()["id"], "succeeded")
    assert _size(opened, final["outputs"][0]) == (200, 150)
    assert final["settingsDiff"]["max_side"] == {"preview": 128, "final": 200}
    assert final["settingsDiff"]["noise"] == {"preview": 0.0, "final": 0.1}


def test_a_kept_preview_attaches_to_the_gap(client: TestClient, opened: Path) -> None:
    preview = wait_for(
        client,
        client.post("/jobs", json=_generate({"stage": "preview"}), headers=AUTH).json()["id"],
        "succeeded",
    )
    r = client.post("/gaps/c001/c002/runs", json={"runId": preview["id"]}, headers=AUTH)
    assert r.status_code == 200, r.text
    gap = r.json()["project"]["gaps"][0]
    assert [run["outputs"] for run in gap["runs"]] == [preview["outputs"]]


def test_only_a_succeeded_preview_can_be_finalized(client: TestClient, opened: Path) -> None:
    final = wait_for(client, client.post("/jobs", json=_generate({}), headers=AUTH).json()["id"], "succeeded")
    assert final["stage"] == "final" and final["settingsDiff"] == {}
    r = client.post(f"/jobs/{final['id']}/finalize", json={}, headers=AUTH)
    assert r.status_code == 400 and "not a preview" in r.json()["error"]["message"]
    assert client.post("/jobs/nope/finalize", json={}, headers=AUTH).status_code == 404


def test_retry_of_a_preview_stays_a_preview(client: TestClient, opened: Path) -> None:
    body = _generate({"stage": "preview", "seed": 3, "settings": {"fail": "boom"}})
    failed = wait_for(client, client.post("/jobs", json=body, headers=AUTH).json()["id"], "failed")
    retried = client.post(f"/jobs/{failed['id']}/retry", headers=AUTH).json()
    assert retried["stage"] == "preview" and retried["seed"] == 3 and retried["retryOf"] == failed["id"]


def test_a_retried_preview_keeps_its_final_settings(client: TestClient, opened: Path) -> None:
    body = _generate(
        {
            "stage": "preview",
            "seed": 4,
            "settings": {"noise": 0.1, "step_delay_sec": 5},
            "previewSettings": {"noise": 0, "step_delay_sec": 0},
        }
    )
    # Fill both CPU slots so the preview stays queued until it is cancelled: a preview with no
    # delay could otherwise finish before the cancel arrives, and only a cancelled job can be retried.
    Slow.release.clear()
    try:
        blockers = [
            client.post(
                "/jobs",
                json={
                    "pluginId": "generate.fake-slow-cpu",
                    "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png"},
                },
                headers=AUTH,
            ).json()["id"]
            for _ in range(2)
        ]
        for blocker in blockers:
            wait_for(client, blocker, "running")
        first = client.post("/jobs", json=body, headers=AUTH).json()
        assert client.get(f"/jobs/{first['id']}", headers=AUTH).json()["state"] == "queued"
        client.post(f"/jobs/{first['id']}/cancel", headers=AUTH)
        wait_for(client, first["id"], "cancelled")
    finally:
        Slow.release.set()
    for blocker in blockers:
        wait_for(client, blocker, "succeeded")

    retried = client.post(f"/jobs/{first['id']}/retry", headers=AUTH).json()
    preview = wait_for(client, retried["id"], "succeeded")
    assert preview["stage"] == "preview" and preview["seed"] == 4
    assert (
        preview["settingsDiff"]
        == first["settingsDiff"]
        == {
            "max_side": {"preview": 128, "final": 0},
            "noise": {"preview": 0.0, "final": 0.1},
            "step_delay_sec": {"preview": 0.0, "final": 5.0},
        }
    )

    r = client.post(f"/jobs/{preview['id']}/finalize", json={"settings": {"step_delay_sec": 0}}, headers=AUTH)
    final = wait_for(client, r.json()["id"], "succeeded")
    assert _size(opened, final["outputs"][0]) == (400, 300)
    record = next(rec for rec in client.get("/runs", headers=AUTH).json()["runs"] if rec["id"] == final["id"])
    assert record["settings"]["noise"] == 0.1 and record["settings"]["max_side"] == 0


def test_batch_cancel_and_stop_after_current(client: TestClient, opened: Path) -> None:
    Slow.release.clear()
    try:
        slow = {
            "pluginId": "generate.fake-slow",
            "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png"},
        }
        ids = [client.post("/jobs", json=slow, headers=AUTH).json()["id"] for _ in range(3)]
        wait_for(client, ids[0], "running")
        r = client.post("/jobs/cancel", json={"queuedOnly": True}, headers=AUTH)
        assert r.status_code == 200, r.text
        assert sorted(r.json()["cancelled"]) == sorted(ids[1:])  # stop after current: the running one stays
        for i in ids[1:]:
            wait_for(client, i, "cancelled")
        assert client.get(f"/jobs/{ids[0]}", headers=AUTH).json()["state"] == "running"
        Slow.release.set()
        wait_for(client, ids[0], "succeeded")
        Slow.release.clear()

        more = [client.post("/jobs", json=slow, headers=AUTH).json()["id"] for _ in range(3)]
        wait_for(client, more[0], "running")
        r = client.post("/jobs/cancel", json={"gap": ["c001", "c002"]}, headers=AUTH)
        assert r.json()["cancelled"] == []  # none of these belong to that gap
        r = client.post("/jobs/cancel", json={}, headers=AUTH)
        assert sorted(r.json()["cancelled"]) == sorted(more)
        for i in more:
            wait_for(client, i, "cancelled")
    finally:
        Slow.release.set()
