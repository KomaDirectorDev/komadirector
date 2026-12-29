"""Results that could not be saved before Save as are saved in the new folder.

A finished job whose results could not be written (`saveError`) does not hold Save as back. The
job was submitted for the untitled folder; "Save results again" must write to the project's new folder,
and leave the original one as it is. Another project's job stays refused.
"""

from __future__ import annotations

import errno
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from komadirector import runs as runs_module
from komadirector.api import ApiConfig, create_app
from komadirector.jobs import JobQueue
from komadirector.plugins import Result

TOKEN = "t"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
pytest.importorskip("komadirector_fake")

GENERATE = {
    "pluginId": "generate.fake-blend",
    "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png", "prompt": "hi"},
    "seed": 7,
    "gap": ["c001", "c002"],
}


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]))) as c:
        yield c


def call(client: TestClient, method: str, url: str, body: Any = None, status: int = 200) -> Any:
    """One request naming the open project, as the app sends it."""
    opening = client.get("/project", headers=AUTH).json().get("opening", "none")
    r = client.request(method, url, json=body, headers={**AUTH, "X-Project-Opening": opening})
    assert r.status_code == status, f"{method} {url}: {r.status_code} {r.text}"
    return r.json()


def finished(client: TestClient, job: dict[str, Any]) -> dict[str, Any]:
    """The job once it ended; its completion has run by then."""
    client.app.state.core.jobs.wait(job["id"], 30)  # type: ignore[attr-defined]
    done: dict[str, Any] = call(client, "GET", f"/jobs/{job['id']}")
    assert done["state"] == "succeeded", done
    return done


def untitled_with_cuts(client: TestClient, tmp_path: Path) -> Path:
    folder = Path(call(client, "POST", "/project/untitled")["folder"])
    files = []
    for name, color in (("a", (200, 0, 0)), ("b", (0, 200, 0))):
        Image.new("RGB", (60, 30), color).save(tmp_path / f"{name}.png")
        files.append(str(tmp_path / f"{name}.png"))
    call(client, "POST", "/cuts/import", {"files": files})
    return folder


def assert_same_times(client: TestClient, job: dict[str, Any], saved: dict[str, Any]) -> None:
    """Saving again is not running again: the job and its run record keep when it ran and how long."""
    assert job["finishedAt"] is not None and job["elapsedSec"] is not None
    record = call(client, "GET", f"/runs/{job['id']}")
    assert saved["finishedAt"] == job["finishedAt"]
    assert datetime.fromisoformat(record["finishedAt"]) == datetime.fromisoformat(job["finishedAt"])
    assert saved["elapsedSec"] == record["elapsedSec"] == job["elapsedSec"]


def save_as(client: TestClient, source: Path, target: Path) -> Path:
    call(client, "POST", "/project/save-as", {"folder": str(source), "target": str(target)})
    return target


def contents(folder: Path) -> dict[str, bytes]:
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def refuse_records(patch: pytest.MonkeyPatch) -> None:
    """The run record cannot be written; the outputs are already in the project's `runs/`."""

    def full_disk(path: Path, data: Any) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    patch.setattr(runs_module, "_write_json", full_disk)


def refuse_publishing(patch: pytest.MonkeyPatch) -> None:
    """The outputs cannot be moved into the project: they stay in private storage."""

    def full_disk(*_args: Any) -> Any:
        raise OSError(errno.ENOSPC, "No space left on device")

    patch.setattr(JobQueue, "_publish_outputs", full_disk)


@pytest.mark.parametrize("refuse", [refuse_records, refuse_publishing])
def test_unsaved_results_are_saved_in_the_new_folder(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    refuse: Callable[[pytest.MonkeyPatch], None],
) -> None:
    source = untitled_with_cuts(client, tmp_path)
    with monkeypatch.context() as patch:
        refuse(patch)
        job = finished(client, call(client, "POST", "/jobs", GENERATE))
        assert job["saveError"] is not None
    target = save_as(client, source, tmp_path / "saved")
    before = contents(source)

    saved = call(client, "POST", f"/jobs/{job['id']}/save")
    assert saved["saveError"] is None
    assert saved["outputs"] == job["outputs"]
    assert all((target / out).is_file() for out in saved["outputs"])
    assert call(client, "GET", f"/runs/{job['id']}")["outputs"] == job["outputs"]
    [gap] = call(client, "GET", "/project")["project"]["gaps"]
    assert gap["runs"][0]["outputs"] == job["outputs"]
    assert_same_times(client, job, saved)
    assert contents(source) == before  # the original is neither written nor cleaned


def test_a_failed_second_try_can_be_tried_again(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = untitled_with_cuts(client, tmp_path)
    with monkeypatch.context() as patch:
        refuse_records(patch)
        job = finished(client, call(client, "POST", "/jobs", GENERATE))
        save_as(client, source, tmp_path / "saved")
        assert call(client, "POST", f"/jobs/{job['id']}/save")["saveError"] is not None
    assert call(client, "POST", f"/jobs/{job['id']}/save")["saveError"] is None
    assert call(client, "GET", f"/runs/{job['id']}")["outputs"] == job["outputs"]


@pytest.mark.parametrize("saved_as", [False, True])
def test_a_try_that_published_but_did_not_record_can_be_tried_again(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, saved_as: bool
) -> None:
    """The first try cannot publish, the second publishes but cannot record, the third does both. The
    second left the job as if it were still finishing: neither saving nor exporting worked after it."""
    folder = untitled_with_cuts(client, tmp_path)
    call(client, "POST", "/timeline/build", {"folder": str(folder)})
    with monkeypatch.context() as patch:
        refuse_publishing(patch)
        body = {"folder": str(folder), "pluginId": "render.fake-gif"}
        job = finished(client, call(client, "POST", "/timeline/export", body))
    if saved_as:
        folder = save_as(client, folder, tmp_path / "saved")
    with monkeypatch.context() as patch:
        refuse_records(patch)
        assert call(client, "POST", f"/jobs/{job['id']}/save")["saveError"] is not None
    video = tmp_path / "video.gif"
    export = {"folder": str(folder), "destination": str(video)}
    call(client, "POST", f"/timeline/export/{job['id']}/save", export)
    assert video.read_bytes() == (folder / job["outputs"][0]).read_bytes()
    saved = call(client, "POST", f"/jobs/{job['id']}/save")
    assert saved["saveError"] is None
    assert_same_times(client, job, saved)
    assert call(client, "GET", f"/runs/{job['id']}")["outputs"] == job["outputs"]
    state = client.app.state.core  # type: ignore[attr-defined]
    assert state.jobs.close_if_idle(state.job_scope())  # what an update restart asks


def test_a_reused_result_is_recorded_in_the_new_folder(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cache hit's outputs are an earlier run's, not in the job's own folder."""
    source = untitled_with_cuts(client, tmp_path)
    first = finished(client, call(client, "POST", "/jobs", GENERATE))
    with monkeypatch.context() as patch:
        refuse_records(patch)
        again = finished(client, call(client, "POST", "/jobs", GENERATE))
    assert again["cachedFrom"] == first["id"] and again["saveError"] is not None
    save_as(client, source, tmp_path / "saved")
    assert call(client, "POST", f"/jobs/{again['id']}/save")["saveError"] is None
    assert call(client, "GET", f"/runs/{again['id']}")["outputs"] == first["outputs"]


def test_a_failed_job_saved_after_save_as_is_retried_in_the_new_folder(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Saving moves the job's inputs along with its outputs: Retry then reads the new folder's files."""
    source = untitled_with_cuts(client, tmp_path)
    plugin = client.app.state.core.plugins.get("generate.fake-blend")  # type: ignore[attr-defined]
    with monkeypatch.context() as patch:
        refuse_records(patch)
        patch.setattr(type(plugin), "run", lambda *_: Result.failure("no"))
        job = call(client, "POST", "/jobs", GENERATE)
        client.app.state.core.jobs.wait(job["id"], 30)  # type: ignore[attr-defined]
    target = save_as(client, source, tmp_path / "saved")
    assert call(client, "POST", f"/jobs/{job['id']}/save")["saveError"] is None
    assert call(client, "GET", f"/runs/{job['id']}")["state"] == "failed"
    retried = finished(client, call(client, "POST", f"/jobs/{job['id']}/retry"))
    assert retried["saveError"] is None
    assert (target / retried["outputs"][0]).is_file()


def test_an_unsaved_preprocess_step_is_applied_in_the_new_folder_and_the_next_one_runs(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = untitled_with_cuts(client, tmp_path)
    steps = [
        {"pluginId": "preprocess.fake-tone", "settings": {}, "enabled": True},
        {"pluginId": "preprocess.fake-tone", "settings": {}, "enabled": True},
    ]
    call(client, "PUT", "/cuts/c001/preprocess", {"steps": steps})
    with monkeypatch.context() as patch:
        refuse_records(patch)
        [first] = call(client, "POST", "/cuts/c001/preprocess/run", {})["jobs"]
        assert finished(client, first)["saveError"] is not None
    target = save_as(client, source, tmp_path / "saved")
    before = contents(source)
    assert call(client, "POST", f"/jobs/{first['id']}/save")["saveError"] is None
    for job in call(client, "GET", "/jobs")["jobs"]:
        assert finished(client, job)["saveError"] is None
    cut = next(c for c in call(client, "GET", "/project")["project"]["cuts"] if c["id"] == "c001")
    assert all(step["output"] for step in cut["preprocess"])
    assert (target / cut["derived"]).is_file()
    assert contents(source) == before


def test_a_result_missing_from_the_new_folder_is_refused_with_the_reason(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = untitled_with_cuts(client, tmp_path)
    with monkeypatch.context() as patch:
        refuse_records(patch)
        job = finished(client, call(client, "POST", "/jobs", GENERATE))
    target = save_as(client, source, tmp_path / "saved")
    lost = target / job["outputs"][0]
    content = lost.read_bytes()
    lost.unlink()
    message = call(client, "POST", f"/jobs/{job['id']}/save", status=400)["error"]["message"]
    assert lost.name in message and "not in the project folder" in message
    assert str(tmp_path) not in message
    assert call(client, "GET", f"/jobs/{job['id']}")["saveError"] is not None  # still to be saved
    lost.write_bytes(content)
    assert call(client, "POST", f"/jobs/{job['id']}/save")["saveError"] is None


def test_an_unsaved_render_is_exported_and_saved_from_the_new_folder(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = untitled_with_cuts(client, tmp_path)
    call(client, "POST", "/timeline/build", {"folder": str(source)})
    with monkeypatch.context() as patch:
        refuse_records(patch)
        body = {"folder": str(source), "pluginId": "render.fake-gif"}
        job = finished(client, call(client, "POST", "/timeline/export", body))
    target = save_as(client, source, tmp_path / "saved")
    video = tmp_path / "video.gif"
    call(
        client,
        "POST",
        f"/timeline/export/{job['id']}/save",
        {"folder": str(target), "destination": str(video)},
    )
    assert video.read_bytes() == (target / job["outputs"][0]).read_bytes()
    assert call(client, "POST", f"/jobs/{job['id']}/save")["saveError"] is None


def test_another_projects_unsaved_results_stay_refused(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also when that project is a copy with the same files: the opening decides, not the folder."""
    source = untitled_with_cuts(client, tmp_path)
    with monkeypatch.context() as patch:
        refuse_records(patch)
        job = finished(client, call(client, "POST", "/jobs", GENERATE))
    target = save_as(client, source, tmp_path / "saved")
    call(client, "POST", "/project/open", {"folder": str(target)})  # the same folder, a new opening
    before = contents(target)
    refused = call(client, "POST", f"/jobs/{job['id']}/save", status=400)
    assert "another project" in refused["error"]["message"]
    assert contents(target) == before
