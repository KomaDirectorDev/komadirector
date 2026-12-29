"""Jobs through the API."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageOps
from pydantic import BaseModel

from komadirector import plugins as pl
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import CoreState

TOKEN = "t"
ORIGIN = "app://komadirector"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def bare(event: dict[str, Any]) -> dict[str, Any]:
    """An event without the opening tags (docs/design/project-opening.md), which tests here do not pin."""
    return {k: v for k, v in event.items() if k not in ("opening", "previousOpening")}


class NoSettings(BaseModel):
    pass


class Invert:
    id = "preprocess.fake-invert"
    version = "1"
    role = pl.Role.PREPROCESS
    capabilities: frozenset[str] = frozenset()
    settings_schema = NoSettings

    def health(self) -> pl.Health:
        return pl.Health.ok()

    def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
        assert isinstance(job.input, pl.PreprocessInput)
        with Image.open(job.input.image) as im:
            out = job.output_dir / "inverted.png"
            ImageOps.invert(im.convert("RGB")).save(out)
        progress.report(1.0, "done")
        return pl.Result.success([out], seed=job.seed)


class Wait:
    id = "prompt.fake-wait"
    version = "1"
    role = pl.Role.PROMPT
    capabilities: frozenset[str] = frozenset()
    settings_schema = NoSettings
    release = threading.Event()

    def health(self) -> pl.Health:
        return pl.Health.ok()

    def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
        while not self.release.wait(0.005):
            progress.check_cancelled()
        return pl.Result.success(data={"prompt": "x"})


class Stubborn:
    """Ignores cancel until released, like a plugin stuck in a long native call."""

    id = "prompt.fake-stubborn"
    version = "1"
    role = pl.Role.PROMPT
    capabilities: frozenset[str] = frozenset()
    settings_schema = NoSettings
    started = threading.Event()
    release = threading.Event()

    def health(self) -> pl.Health:
        return pl.Health.ok()

    def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
        self.started.set()
        self.release.wait(10)
        return pl.Result.success(data={"prompt": "late"})


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    registry = pl.PluginRegistry()
    registry.load_builtin([Invert, Wait, Stubborn])
    config = ApiConfig(token=TOKEN, allowed_origins=[ORIGIN], allowed_hosts=["testserver"])
    with TestClient(create_app(config, CoreState(plugins=registry))) as c:
        yield c


@pytest.fixture
def opened(client: TestClient, tmp_path: Path) -> Path:
    folder = tmp_path / "project"
    assert client.post("/project/create", json={"folder": str(folder)}, headers=AUTH).status_code == 200
    files = []
    for i in (1, 2):
        path = tmp_path / "in" / f"p{i}.png"
        path.parent.mkdir(exist_ok=True)
        Image.new("RGB", (40, 30), (10, 20, 30)).save(path)
        files.append(str(path))
    assert client.post("/cuts/import", json={"files": files}, headers=AUTH).status_code == 200
    return folder


def wait_for(client: TestClient, job_id: str, state: str) -> dict[str, Any]:
    deadline = time.monotonic() + 5
    while True:
        # A job of an earlier project opening is no longer served over HTTP (404); read it from the queue.
        r = client.get(f"/jobs/{job_id}", headers=AUTH)
        if r.status_code == 404:
            info = client.app.state.core.jobs.get(job_id)  # type: ignore[attr-defined]
            job: dict[str, Any] = {"state": info.state, "id": job_id}
        else:
            job = r.json()
        if job["state"] == state:
            return job
        assert time.monotonic() < deadline, job
        time.sleep(0.01)


def test_submit_run_and_fetch_outputs(client: TestClient, opened: Path) -> None:
    r = client.post(
        "/jobs",
        json={
            "pluginId": "preprocess.fake-invert",
            "input": {"image": "cuts/c001.png"},
            "seed": 9,
            "tag": "cut c001",
        },
        headers=AUTH,
    )
    assert r.status_code == 200, r.text
    job_id = r.json()["id"]
    job = wait_for(client, job_id, "succeeded")
    assert job["outputDir"] == f"runs/{job_id}"
    assert job["outputs"] == [f"runs/{job_id}/inverted.png"]
    assert job["seed"] == 9 and job["tag"] == "cut c001" and job["role"] == "preprocess"
    with Image.open(opened / job["outputs"][0]) as im:
        assert im.getpixel((0, 0)) == (245, 235, 225)
    served = client.get(f"/img/file/{job['outputs'][0]}", headers=AUTH)
    assert served.status_code == 200 and served.headers["content-type"] == "image/png"
    assert [j["id"] for j in client.get("/jobs", headers=AUTH).json()["jobs"]] == [job_id]


def test_job_events_reach_the_websocket(client: TestClient, opened: Path) -> None:
    with client.websocket_connect(f"/events?token={TOKEN}", headers={"Origin": ORIGIN}) as ws:
        assert ws.receive_json()["type"] == "hello"
        body = {"pluginId": "preprocess.fake-invert", "input": {"image": "cuts/c002.png"}}
        job_id = client.post("/jobs", json=body, headers=AUTH).json()["id"]
        states: list[str] = []
        while not states or states[-1] != "succeeded":
            event = ws.receive_json()
            if event["type"] == "job.changed":
                assert event["job"]["id"] == job_id
                states.append(event["job"]["state"])
        assert states == ["queued", "running", "succeeded"]


def test_cancel_through_the_api(client: TestClient, opened: Path) -> None:
    body = {"pluginId": "prompt.fake-wait", "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png"}}
    job_id = client.post("/jobs", json=body, headers=AUTH).json()["id"]
    wait_for(client, job_id, "running")
    assert client.post(f"/jobs/{job_id}/cancel", headers=AUTH).json()["cancelRequested"]
    job = wait_for(client, job_id, "cancelled")
    assert not (opened / job["outputDir"]).exists()


def test_closing_the_project_cancels_its_jobs(client: TestClient, opened: Path) -> None:
    body = {"pluginId": "prompt.fake-wait", "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png"}}
    job_id = client.post("/jobs", json=body, headers=AUTH).json()["id"]
    wait_for(client, job_id, "running")
    client.post("/project/close", headers=AUTH)
    wait_for(client, job_id, "cancelled")


@pytest.mark.parametrize(
    ("body", "status", "message"),
    [
        ({"pluginId": "preprocess.nope", "input": {}}, 404, "no plugin"),
        ({"pluginId": "preprocess.fake-invert", "input": {"image": "cuts/none.png"}}, 400, "not found"),
        (
            {"pluginId": "preprocess.fake-invert", "input": {"image": "../outside.png"}},
            400,
            "leave the project",
        ),
        ({"pluginId": "preprocess.fake-invert", "input": {"image": "C:/x.png"}}, 400, "relative"),
        (
            {"pluginId": "preprocess.fake-invert", "input": {"page": "cuts/c001.png"}},
            400,
            "invalid preprocess input",
        ),
        (
            {"pluginId": "preprocess.fake-invert", "input": {"image": "cuts/c001.png"}, "settings": {"x": 1}},
            400,
            "invalid settings",
        ),
    ],
)
def test_bad_job_requests(
    client: TestClient, opened: Path, body: dict[str, Any], status: int, message: str
) -> None:
    r = client.post("/jobs", json=body, headers=AUTH)
    assert r.status_code == status, r.text
    assert message in r.json()["error"]["message"]


def test_jobs_need_a_project_and_a_token(client: TestClient) -> None:
    body = {"pluginId": "preprocess.fake-invert", "input": {"image": "cuts/c001.png"}}
    assert client.post("/jobs", json=body, headers=AUTH).status_code == 409
    assert client.post("/jobs", json=body).status_code == 401
    assert client.get("/jobs/nope", headers=AUTH).status_code == 404
    assert client.post("/jobs/nope/cancel", headers=AUTH).status_code == 404


def test_pause_and_resume_the_queue(client: TestClient, opened: Path) -> None:
    with client.websocket_connect(f"/events?token={TOKEN}", headers={"Origin": ORIGIN}) as ws:
        assert ws.receive_json()["type"] == "hello"
        assert client.post("/jobs/pause", headers=AUTH).json() == {"paused": True}
        assert bare(ws.receive_json()) == {"type": "queue.changed", "paused": True}
        body = {"pluginId": "preprocess.fake-invert", "input": {"image": "cuts/c001.png"}}
        job_id = client.post("/jobs", json=body, headers=AUTH).json()["id"]
        time.sleep(0.05)
        listed = client.get("/jobs", headers=AUTH).json()
        assert listed["paused"] and listed["jobs"][0]["state"] == "queued"
        assert client.post("/jobs/resume", headers=AUTH).json() == {"paused": False}
        wait_for(client, job_id, "succeeded")
        assert not client.get("/jobs", headers=AUTH).json()["paused"]


def test_clear_finished_jobs(client: TestClient, opened: Path) -> None:
    body = {"pluginId": "preprocess.fake-invert", "input": {"image": "cuts/c001.png"}}
    job_id = client.post("/jobs", json=body, headers=AUTH).json()["id"]
    job = wait_for(client, job_id, "succeeded")
    with client.websocket_connect(f"/events?token={TOKEN}", headers={"Origin": ORIGIN}) as ws:
        assert ws.receive_json()["type"] == "hello"
        assert client.post("/jobs/clear", headers=AUTH).json() == {
            "jobs": [],
            "paused": False,
            "keptUnsaved": 0,
        }
        assert bare(ws.receive_json()) == {"type": "jobs.cleared", "ids": [job_id]}
    assert client.get(f"/jobs/{job_id}", headers=AUTH).status_code == 404
    assert (opened / job["outputs"][0]).is_file()  # outputs stay
    assert [r["id"] for r in client.get("/runs", headers=AUTH).json()["runs"]] == [job_id]  # and the record


def test_retry_a_cancelled_job(client: TestClient, opened: Path) -> None:
    body = {
        "pluginId": "prompt.fake-wait",
        "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png"},
        "seed": 77,
        "tag": "gap c001",
    }
    job_id = client.post("/jobs", json=body, headers=AUTH).json()["id"]
    r = client.post(f"/jobs/{job_id}/retry", headers=AUTH)
    assert r.status_code == 400 and "only failed or cancelled" in r.json()["error"]["message"]
    client.post(f"/jobs/{job_id}/cancel", headers=AUTH)
    wait_for(client, job_id, "cancelled")
    Wait.release.set()
    try:
        r = client.post(f"/jobs/{job_id}/retry", headers=AUTH)
        assert r.status_code == 200, r.text
        retried = r.json()
        assert retried["id"] != job_id and retried["retryOf"] == job_id
        assert retried["seed"] == 77 and retried["tag"] == "gap c001"
        assert wait_for(client, retried["id"], "succeeded")["data"] == {"prompt": "x"}
    finally:
        Wait.release.clear()
    assert client.post("/jobs/nope/retry", headers=AUTH).status_code == 404


def test_retry_refuses_a_job_of_another_project(client: TestClient, opened: Path, tmp_path: Path) -> None:
    body = {"pluginId": "prompt.fake-wait", "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png"}}
    job_id = client.post("/jobs", json=body, headers=AUTH).json()["id"]
    client.post("/project/create", json={"folder": str(tmp_path / "other")}, headers=AUTH)
    wait_for(client, job_id, "cancelled")  # switching projects cancels its jobs
    r = client.post(f"/jobs/{job_id}/retry", headers=AUTH)
    assert r.status_code == 404, r.text  # another opening's job is not found


def test_retry_refuses_when_an_input_was_deleted(client: TestClient, opened: Path) -> None:
    """a clear 400 instead of failing later while hashing a missing file."""
    body = {"pluginId": "prompt.fake-wait", "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png"}}
    job_id = client.post("/jobs", json=body, headers=AUTH).json()["id"]
    client.post(f"/jobs/{job_id}/cancel", headers=AUTH)
    wait_for(client, job_id, "cancelled")
    (opened / "cuts" / "c002.png").unlink()
    r = client.post(f"/jobs/{job_id}/retry", headers=AUTH)
    assert r.status_code == 400 and "no longer exists" in r.json()["error"]["message"]


def test_inputs_are_hashed_outside_the_state_lock(
    client: TestClient, opened: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """other requests are not blocked while a submission hashes its inputs."""
    from komadirector.runs import RunStore

    real = RunStore.cache_key
    lock_free: list[bool] = []

    def probing(self: RunStore, *args: Any, **kwargs: Any) -> Any:
        state: CoreState = client.app.state.core  # type: ignore[attr-defined]

        def try_lock() -> None:  # from another thread: the RLock is free unless a handler holds it
            got = state.lock.acquire(timeout=1)
            lock_free.append(got)
            if got:
                state.lock.release()

        other = threading.Thread(target=try_lock)
        other.start()
        other.join()
        return real(self, *args, **kwargs)

    monkeypatch.setattr(RunStore, "cache_key", probing)
    body = {"pluginId": "preprocess.fake-invert", "input": {"image": "cuts/c001.png"}}
    r = client.post("/jobs", json=body, headers=AUTH)
    assert r.status_code == 200, r.text
    assert lock_free == [True]


def import_cuts(client: TestClient, tmp_path: Path) -> None:
    files = []
    for i in (1, 2):
        path = tmp_path / "in" / f"p{i}.png"
        path.parent.mkdir(exist_ok=True)
        Image.new("RGB", (40, 30), (10, 20, 30)).save(path)
        files.append(str(path))
    assert client.post("/cuts/import", json={"files": files}, headers=AUTH).status_code == 200


def test_a_switch_hides_the_previous_projects_jobs_and_they_do_not_block_save_as(
    client: TestClient, opened: Path, tmp_path: Path
) -> None:
    """a job of the previous project, failed or cancelled but still winding down, is not listed in
    the next project, does not make Save as wait, and cannot be retried there."""
    done = client.post(
        "/jobs",
        json={"pluginId": "preprocess.fake-invert", "input": {"image": "cuts/c001.png"}},
        headers=AUTH,
    )
    wait_for(client, done.json()["id"], "succeeded")
    Stubborn.started.clear()
    Stubborn.release.clear()
    stuck = client.post(
        "/jobs",
        json={
            "pluginId": "prompt.fake-stubborn",
            "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png"},
        },
        headers=AUTH,
    ).json()
    try:
        assert Stubborn.started.wait(5)
        before = client.get("/project", headers=AUTH).json()["jobScope"]
        assert {j["jobScope"] for j in client.get("/jobs", headers=AUTH).json()["jobs"]} == {before}

        new = client.post("/project/untitled", headers=AUTH)
        assert new.status_code == 200, new.text
        assert new.json()["jobScope"] != before
        assert client.get(f"/jobs/{stuck['id']}", headers=AUTH).status_code == 404, "another opening's job"
        old = client.app.state.core.jobs.get(stuck["id"])  # type: ignore[attr-defined]
        assert old.state == "running" and old.cancel_requested, "still winding down"
        assert client.get("/jobs", headers=AUTH).json()["jobs"] == []

        import_cuts(client, tmp_path)
        source = new.json()["folder"]
        saved = client.post(
            "/project/save-as", json={"folder": source, "target": str(tmp_path / "saved")}, headers=AUTH
        )
        assert saved.status_code == 200, saved.text
        assert client.get("/jobs", headers=AUTH).json()["jobs"] == []
    finally:
        Stubborn.release.set()
    wait_for(client, stuck["id"], "cancelled")
    r = client.post(f"/jobs/{stuck['id']}/retry", headers=AUTH)
    assert r.status_code == 404, r.text  # another opening's job is not found
    assert client.post("/jobs/cancel", json={}, headers=AUTH).json()["cancelled"] == []


def test_save_as_keeps_the_jobs_and_retry_runs_in_the_new_folder(client: TestClient, tmp_path: Path) -> None:
    """Save as is the same work, so its jobs stay listed, and Retry of one made before it runs in
    the new folder instead of being refused as another project's."""
    first = client.post("/project/untitled", headers=AUTH)
    assert first.status_code == 200, first.text
    import_cuts(client, tmp_path)
    body = {"pluginId": "prompt.fake-wait", "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png"}}
    job_id = client.post("/jobs", json=body, headers=AUTH).json()["id"]
    client.post(f"/jobs/{job_id}/cancel", headers=AUTH)
    wait_for(client, job_id, "cancelled")
    target = tmp_path / "saved"
    saved = client.post(
        "/project/save-as", json={"folder": first.json()["folder"], "target": str(target)}, headers=AUTH
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["jobScope"] == first.json()["jobScope"]
    assert [j["id"] for j in client.get("/jobs", headers=AUTH).json()["jobs"]] == [job_id]
    Wait.release.set()
    try:
        r = client.post(f"/jobs/{job_id}/retry", headers=AUTH)
        assert r.status_code == 200, r.text
        retried = wait_for(client, r.json()["id"], "succeeded")
    finally:
        Wait.release.clear()
    assert retried["retryOf"] == job_id
    assert (target / retried["outputDir"]).parent.is_dir()
    assert [j["id"] for j in client.get("/jobs", headers=AUTH).json()["jobs"]] == [job_id, retried["id"]]


def test_quit_shutdown_cancels_running_jobs_and_records_them_cancelled(
    client: TestClient, opened: Path
) -> None:
    """the shell's `shutdown` (app quit) cancels a running job at once through the normal cancel
    path, so its run record says cancelled instead of the job vanishing with the killed process, and
    no new job is accepted while the core stops."""
    Wait.release.clear()
    body = {"pluginId": "prompt.fake-wait", "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png"}}
    job_id = client.post("/jobs", json=body, headers=AUTH).json()["id"]
    wait_for(client, job_id, "running")
    state: CoreState = client.app.state.core  # type: ignore[attr-defined]

    state.begin_shutdown()
    job = wait_for(client, job_id, "cancelled")  # without waiting for the server's lifespan end
    assert not (opened / job["outputDir"]).exists()
    runs = client.get("/runs", headers=AUTH).json()["runs"]
    assert [(r["id"], r["state"]) for r in runs] == [(job_id, "cancelled")]
    refused = client.post("/jobs", json=body, headers=AUTH)
    assert refused.status_code >= 400, refused.text
    assert state.stopping

    state.shutdown(job_timeout=5, save_timeout=0)
    assert state.shutdown_complete


def test_shutdown_lets_a_save_as_in_progress_finish(client: TestClient, opened: Path) -> None:
    """the core's shutdown waits (bounded) for a Save as copy to end before it stops plugins."""
    state: CoreState = client.app.state.core  # type: ignore[attr-defined]
    seen: list[bool] = []
    state.on_saving_changed = seen.append
    state.set_saving(True)
    state.set_saving(True)  # no change: not announced again
    timer = threading.Timer(0.3, state.set_saving, args=(False,))
    timer.start()
    began = time.monotonic()
    state.shutdown(job_timeout=0, save_timeout=5)
    assert time.monotonic() - began >= 0.25
    assert not state.is_saving
    assert seen == [True, False]

    state.set_saving(True)
    began = time.monotonic()
    state.shutdown(job_timeout=0, save_timeout=0.2)  # bounded: a copy that never ends does not hold it
    assert time.monotonic() - began < 2
    state.set_saving(False)


def test_idle_shutdown_ignores_winding_down_jobs_of_a_previous_opening(
    client: TestClient, opened: Path
) -> None:
    """the update restart's idle check counts jobs as `unfinished(scope)` does. A job of the
    open project blocks it; a cancelled job of a previous opening that is still winding down does not."""
    state: CoreState = client.app.state.core  # type: ignore[attr-defined]
    Stubborn.started.clear()
    Stubborn.release.clear()
    body = {"pluginId": "prompt.fake-stubborn", "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png"}}
    stuck = client.post("/jobs", json=body, headers=AUTH).json()
    try:
        assert Stubborn.started.wait(5)
        assert not state.begin_idle_shutdown(), "a running job of the open project blocks it"
        assert not state.stopping
        assert client.post("/project/untitled", headers=AUTH).status_code == 200
        assert client.get(f"/jobs/{stuck['id']}", headers=AUTH).status_code == 404, "another opening's job"
        old = client.app.state.core.jobs.get(stuck["id"])  # type: ignore[attr-defined]
        assert old.state == "running" and old.cancel_requested, "still winding down"
        assert state.begin_idle_shutdown()
        assert state.stopping
    finally:
        Stubborn.release.set()
    wait_for(client, stuck["id"], "cancelled")
