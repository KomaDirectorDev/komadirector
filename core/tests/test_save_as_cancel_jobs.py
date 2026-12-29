"""Save as that cancels the jobs the user confirmed.

The request names the jobs. They are cancelled, waited for and recorded before the copy; anything that
would refuse the save, or a job the user has not seen, is found before a job is cancelled.
"""

from __future__ import annotations

import errno
import json
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from held_files import Refusal
from PIL import Image
from pydantic import BaseModel

from komadirector import plugins as pl
from komadirector import runs
from komadirector.api import ApiConfig, create_app
from komadirector.api import state as state_module
from komadirector.api.state import CoreState
from komadirector.project import cuts, untitled
from komadirector.project.errors import ProjectError


class NoSettings(BaseModel):
    pass


class Held:
    """A generate plugin that runs until it is cancelled or let go; `stubborn` ignores the cancel."""

    id = "generate.fake-held"
    version = "1"
    role = pl.Role.GENERATE
    capabilities: frozenset[str] = frozenset()
    settings_schema = NoSettings
    resource = "gpu"  # one at a time, so a second job is queued
    started = threading.Event()
    release = threading.Event()
    stubborn = False

    def health(self) -> pl.Health:
        return pl.Health.ok()

    def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
        self.started.set()
        while not self.release.wait(0.01):
            if not self.stubborn:
                progress.check_cancelled()
        out = job.output_dir / "key.png"
        Image.new("RGB", (8, 8), "blue").save(out)
        return pl.Result.success([out], seed=job.seed)


@dataclass
class App:
    state: CoreState
    client: TestClient
    folder: Path
    opening: str
    target: Path

    def post(self, path: str, body: dict[str, Any]) -> Any:
        return self.client.post(path, json=body, headers={"X-Project-Opening": self.opening})

    def submit(self) -> str:
        """Start a job on the first gap; returns its id."""
        a, b = self.client.get("/project").json()["project"]["cuts"][:2]
        answer = self.post(
            "/jobs",
            {
                "pluginId": Held.id,
                "input": {"cut_a": a["src"], "cut_b": b["src"], "count": 1},
                "useCache": False,
            },
        )
        assert answer.status_code < 300, answer.text
        job_id: str = answer.json()["id"]
        return job_id

    def running(self) -> str:
        Held.started.clear()
        job_id = self.submit()
        assert Held.started.wait(10)
        return job_id

    def finished(self) -> str:
        """A job that ran to its end, with a result in the project."""
        job_id = self.running()
        Held.release.set()
        assert self.state.jobs.wait(job_id, 10).state == "succeeded"
        Held.release.clear()
        return job_id

    def save_as(self, *jobs: str, target: Path | None = None) -> Any:
        body: dict[str, Any] = {"folder": str(self.folder), "target": str(target or self.target)}
        return self.post("/project/save-as", {**body, "cancelJobs": list(jobs)} if jobs else body)

    def state_of(self, job_id: str) -> str:
        return str(self.state.jobs.get(job_id).state)

    def still_untitled(self) -> bool:
        view = self.client.get("/project").json()
        return bool(view["folder"] == str(self.folder) and view["untitled"])


@pytest.fixture
def app(tmp_path: Path) -> Iterator[App]:
    Held.started.clear()
    Held.release.clear()
    Held.stubborn = False
    registry = pl.PluginRegistry()
    registry.load_builtin([Held])
    state = CoreState(plugins=registry)
    api = create_app(ApiConfig(token="t", allowed_hosts=["testserver"]), state)
    source = tmp_path / "panel.png"
    Image.new("RGB", (40, 20), "red").save(source)
    with TestClient(api, headers={"Authorization": "Bearer t"}) as client:
        op = untitled.create()
        cuts.import_files(op, [source, source])
        state.set_project(op)
        yield App(state, client, op.folder, state.current_opening(), tmp_path / "saved")
        Held.release.set()


def error(answer: Any) -> tuple[int, str, str]:
    body = answer.json()["error"]
    return answer.status_code, body["type"], body["message"]


def records(folder: Path) -> dict[str, str]:
    """State of each run recorded in `folder`, by job id."""
    return {p.stem: json.loads(p.read_text("utf-8"))["state"] for p in (folder / "runs").glob("*.json")}


def test_confirmed_jobs_are_cancelled_and_recorded_before_the_copy(app: App) -> None:
    done, running, queued = app.finished(), app.running(), app.submit()

    answer = app.save_as(done, running, queued)

    assert answer.status_code == 200, answer.text
    assert answer.json()["folder"] == str(app.target)
    assert not answer.json()["untitled"]
    assert [app.state_of(j) for j in (done, running, queued)] == ["succeeded", "cancelled", "cancelled"]
    copied = records(app.target)
    assert copied[done] == "succeeded"  # the finished result is in the copy, and the cancelled run's record
    assert copied[running] == "cancelled"
    assert list(app.target.rglob(f"{done}/key.png"))


def test_without_ids_a_running_job_still_refuses_the_save(app: App) -> None:
    running = app.running()

    status, kind, _ = error(app.save_as())

    assert (status, kind) == (409, "CleanupConflict")
    assert app.state_of(running) == "running"
    assert not app.target.exists()


def test_a_job_the_user_has_not_seen_cancels_nothing(app: App) -> None:
    seen, unseen = app.running(), app.submit()

    status, kind, message = error(app.save_as(seen))

    assert (status, kind) == (409, "JobsNotConfirmedError")
    assert "Nothing was cancelled" in message
    assert [app.state_of(j) for j in (seen, unseen)] == ["running", "queued"]
    assert app.still_untitled()
    assert not app.target.exists()


def test_confirmed_jobs_that_ended_meanwhile_do_not_refuse(app: App) -> None:
    done = app.finished()

    answer = app.save_as(done, "cleared-since")

    assert answer.status_code == 200, answer.text
    assert records(app.target)[done] == "succeeded"


def test_an_earlier_journal_that_cannot_be_read_cancels_nothing(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """the save is refused before the confirmed jobs are cancelled for it."""
    running = app.running()
    monkeypatch.setattr(untitled, "REPLACE_RETRY_SECONDS", 0)
    Refusal(monkeypatch, untitled.SAVE_AS_JOURNAL_FILE)

    status, _, message = error(app.save_as(running))

    assert status == 500
    assert "not saved" in message and "cancelled" not in message
    assert app.state_of(running) == "running"
    assert app.still_untitled() and not app.target.exists()


def test_a_folder_that_cannot_be_used_cancels_nothing(app: App, tmp_path: Path) -> None:
    running = app.running()
    (tmp_path / "full").mkdir()
    (tmp_path / "full" / "notes.txt").write_text("mine", "utf-8")

    status, _, message = error(app.save_as(running, target=tmp_path / "full"))

    assert status == 400
    assert "not empty" in message
    assert "cancelled" not in message
    assert app.state_of(running) == "running"


@pytest.mark.parametrize(
    ("failure", "status", "kind"),
    [
        (ProjectError("The disk is full."), 400, "ProjectError"),
        (RuntimeError(r"C:\Users\me\secret"), 500, "ProjectWriteError"),
    ],
)
def test_a_save_that_fails_after_the_cancel_says_so_and_keeps_the_project(
    app: App, monkeypatch: pytest.MonkeyPatch, failure: Exception, status: int, kind: str
) -> None:
    running = app.running()

    def fail(*args: Any, **kwargs: Any) -> None:
        raise failure

    with monkeypatch.context() as patched:
        patched.setattr(untitled, "move_or_copy", fail)
        answered = error(app.save_as(running))

    assert answered[:2] == (status, kind)
    assert answered[2].endswith(". 1 job was already cancelled.")
    assert "secret" not in answered[2]  # the text of an unexpected error stays in the core
    assert app.state_of(running) == "cancelled"
    assert app.still_untitled()
    assert app.save_as().status_code == 200  # it can be saved again


def test_a_failure_with_no_job_left_to_cancel_speaks_of_none(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    done = app.finished()

    def fail(*args: Any, **kwargs: Any) -> None:
        raise ProjectError("The disk is full.")

    monkeypatch.setattr(untitled, "move_or_copy", fail)

    assert error(app.save_as(done))[2] == "The disk is full."


def test_a_job_that_does_not_stop_in_time_is_not_saved_over(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(state_module, "SHUTDOWN_JOB_TIMEOUT", 0.2)
    Held.stubborn = True
    running = app.running()

    status, kind, message = error(app.save_as(running))

    assert (status, kind) == (409, "CleanupConflict")
    assert "1 job did not stop in time after the cancel. Save again" in message
    assert app.still_untitled()
    assert not app.target.exists()
    Held.release.set()
    app.state.jobs.wait(running, 10)
    assert app.save_as().status_code == 200


def test_a_timeout_also_tells_how_many_jobs_were_cancelled(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(state_module, "SHUTDOWN_JOB_TIMEOUT", 0.2)
    Held.stubborn = True
    running = app.running()
    queued = [app.submit() for _ in range(3)]

    message = error(app.save_as(running, *queued))[2]

    assert "1 job did not stop in time after the cancel. 3 jobs were already cancelled." in message
    assert [app.state_of(j) for j in queued] == ["cancelled"] * 3


def test_results_of_a_confirmed_job_that_could_not_be_saved_are_reported(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A job that ended after the user agreed, on a full disk: the save must not hide it."""

    def full_disk(path: Path, data: Any) -> None:
        raise OSError(errno.ENOSPC, "No space left on device", str(path))

    job_id = app.running()
    with monkeypatch.context() as patched:
        patched.setattr(runs, "_write_json", full_disk)
        Held.release.set()
        assert app.state.jobs.wait(job_id, 10).save_error is not None

    answer = app.save_as(job_id)

    assert answer.status_code == 200, answer.text
    assert answer.json()["folder"] == str(app.target)
    assert answer.json()["unsavedResults"] == 1
    assert "1 job result is not saved" in answer.json()["warning"]
    assert app.state.jobs.get(job_id).save_error is not None  # still there to be saved again

    # "Save results again" then writes to the new folder and leaves the original as it is.
    again = app.post(f"/jobs/{job_id}/save", {})
    assert again.status_code == 200, again.text
    assert again.json()["saveError"] is None
    assert records(app.target) == {job_id: "succeeded"}
    assert records(app.folder) == {}


def test_a_save_with_every_result_saved_has_no_warning(app: App) -> None:
    done, running = app.finished(), app.running()

    view = app.save_as(done, running).json()

    assert (view["unsavedResults"], view["warning"]) == (0, None)


def test_another_projects_folder_cancels_nothing(app: App, tmp_path: Path) -> None:
    running = app.running()

    answer = app.post(
        "/project/save-as",
        {"folder": str(tmp_path / "other"), "target": str(app.target), "cancelJobs": [running]},
    )

    assert error(answer)[:2] == (409, "CleanupConflict")
    assert app.state_of(running) == "running"
