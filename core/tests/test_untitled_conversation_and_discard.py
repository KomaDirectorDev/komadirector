"""Core tests (conversation-only untitled projects) and (Don't save with open files)."""

from __future__ import annotations

import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, ClassVar

import pytest
from agent_wait import Reads, step_in, wait_for_agent
from direct_python import PYTHON
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import BaseModel

from komadirector.__main__ import _open_on_launch
from komadirector.api import ApiConfig, CoreState, create_app
from komadirector.api.state import OPENING_HEADER, REVISION_HEADER
from komadirector.assistant.history import ThreadRecord, ThreadStore, now, project_key
from komadirector.plugins import Health, HealthStatus, Job, Progress, Result
from komadirector.plugins.registry import Source
from komadirector.project import store, untitled
from komadirector.settings import config_dir

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def state() -> CoreState:
    return CoreState()


@pytest.fixture
def client(state: CoreState) -> Iterator[TestClient]:
    config = ApiConfig(token=TOKEN, allowed_hosts=["testserver"])
    with TestClient(create_app(config, state)) as c:
        yield c


def _launch(state: CoreState) -> None:
    _open_on_launch(state)


def _import_one(client: TestClient, tmp_path: Path, name: str = "a.png") -> dict[str, Any]:
    opening = client.get("/project", headers=AUTH).json()["opening"]
    src = tmp_path / "in" / name
    src.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (40, 60), (200, 10, 10)).save(src)
    r = client.post("/cuts/import", json={"files": [str(src)]}, headers={**AUTH, OPENING_HEADER: opening})
    assert r.status_code == 200, r.text
    data: dict[str, Any] = client.get("/project", headers=AUTH).json()
    return data


def _save_thread(
    folder: Path,
    *,
    thread_id: str = "0123456789abcdef",
    messages: int = 1,
    entries: list[dict[str, object]] | None = None,
) -> None:
    threads = ThreadStore(config_dir())
    if entries is None:
        entries = [{"id": "e1", "kind": "user", "text": "Plan a 3-cut sequence"}] if messages > 0 else []
    record = ThreadRecord(
        id=thread_id,
        title="Plan a 3-cut sequence",
        created=now(),
        updated=now(),
        messages=messages,
        project=str(folder),
        entries=entries,
    )
    threads.save(folder, record)


# ==============================================================================


def test_conversation_only_untitled_counts_as_content_and_survives_switches_and_launch(
    client: TestClient, state: CoreState, tmp_path: Path
) -> None:
    """an untitled project with only an assistant conversation is user work."""
    _launch(state)
    view = client.get("/project", headers=AUTH).json()
    folder = Path(view["folder"])
    assert view["untitled"] is True
    assert view["hasContent"] is False

    _save_thread(folder, messages=1)

    # Content check reflects the conversation.
    after = client.get("/project", headers=AUTH).json()
    assert after["hasContent"] is True

    # Close without confirming the revision is refused (409 DiscardNotConfirmedError).
    unconfirmed = client.post(
        "/project/close",
        headers={**AUTH, OPENING_HEADER: after["opening"]},
    )
    assert unconfirmed.status_code == 409
    assert unconfirmed.json()["error"]["type"] == "DiscardNotConfirmedError"
    assert folder.is_dir()

    # New without discardPrevious keeps the conversation-only untitled project and lists it as kept.
    new_resp = client.post(
        "/project/untitled",
        json={},
        headers={**AUTH, OPENING_HEADER: after["opening"]},
    )
    assert new_resp.status_code == 200, new_resp.text
    assert folder.is_dir(), "New must not delete a conversation-only untitled project"
    kept_folders = [
        Path(p["folder"]).resolve()
        for p in client.get("/project/untitled/kept", headers=AUTH).json()["projects"]
    ]
    assert folder.resolve() in kept_folders

    # Open a saved project so Recent has an entry, then relaunch: launch must open the
    # conversation-only untitled project ahead of Recent and keep its thread reachable.
    saved = tmp_path / "saved"
    create_resp = client.post(
        "/project/create",
        json={"folder": str(saved)},
        headers={**AUTH, OPENING_HEADER: new_resp.json()["opening"]},
    )
    assert create_resp.status_code == 200, create_resp.text

    second_state = CoreState()
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), second_state)) as c2:
        _launch(second_state)
        reopened = c2.get("/project", headers=AUTH).json()
        assert Path(reopened["folder"]).resolve() == folder.resolve()
        assert reopened["hasContent"] is True
        threads_resp = c2.get("/assistant/threads", headers=AUTH)
        assert threads_resp.status_code == 200
        assert len(threads_resp.json()["threads"]) == 1


def test_empty_conversation_without_user_message_does_not_count(client: TestClient, state: CoreState) -> None:
    """a conversation holding nothing the user wrote does not count as content."""
    _launch(state)
    view = client.get("/project", headers=AUTH).json()
    folder = Path(view["folder"])

    _save_thread(folder, thread_id="0000000000000001", messages=0, entries=[])
    _save_thread(
        folder,
        thread_id="0000000000000002",
        messages=0,
        entries=[{"id": "e1", "kind": "notice", "text": "Agent started"}],
    )

    after = client.get("/project", headers=AUTH).json()
    assert after["hasContent"] is False

    # New silently discards the truly empty untitled folder.
    r = client.post("/project/untitled", json={}, headers={**AUTH, OPENING_HEADER: after["opening"]})
    assert r.status_code == 200
    assert not folder.exists()


def test_damaged_conversation_file_keeps_untitled_project(client: TestClient, state: CoreState) -> None:
    """a damaged conversation file must never lead to deletion (fail closed: keep)."""
    _launch(state)
    view = client.get("/project", headers=AUTH).json()
    folder = Path(view["folder"])

    thread_dir = config_dir() / "threads" / project_key(folder)
    thread_dir.mkdir(parents=True, exist_ok=True)
    (thread_dir / "deadbeefdeadbeef.json").write_text("{corrupt json", encoding="utf-8")

    after = client.get("/project", headers=AUTH).json()
    assert after["hasContent"] is True

    # New without discard confirmation keeps the folder intact.
    r = client.post("/project/untitled", json={}, headers={**AUTH, OPENING_HEADER: after["opening"]})
    assert r.status_code == 200
    assert folder.is_dir()

    # Launch cleanup also keeps it intact.
    reopened = untitled.open_on_launch()
    assert reopened.folder.resolve() == folder.resolve()
    assert folder.is_dir()


def test_unrecognized_json_thread_file_keeps_untitled_project(client: TestClient, state: CoreState) -> None:
    """A thread JSON file missing expected fields is treated as damaged and kept."""
    _launch(state)
    view = client.get("/project", headers=AUTH).json()
    folder = Path(view["folder"])

    thread_dir = config_dir() / "threads" / project_key(folder)
    thread_dir.mkdir(parents=True, exist_ok=True)
    (thread_dir / "1111222233334444.json").write_text("{}", encoding="utf-8")

    assert client.get("/project", headers=AUTH).json()["hasContent"] is True


def test_temporary_thread_file_keeps_untitled_project(client: TestClient, state: CoreState) -> None:
    """A leftover.thread-*.tmp file from an interrupted save counts as unsure and is kept."""
    _launch(state)
    view = client.get("/project", headers=AUTH).json()
    folder = Path(view["folder"])

    thread_dir = config_dir() / "threads" / project_key(folder)
    thread_dir.mkdir(parents=True, exist_ok=True)
    (thread_dir / ".thread-partial.tmp").write_text("{", encoding="utf-8")

    after = client.get("/project", headers=AUTH).json()
    assert after["hasContent"] is True

    r = client.post("/project/untitled", json={}, headers={**AUTH, OPENING_HEADER: after["opening"]})
    assert r.status_code == 200
    assert folder.is_dir()

    reopened = untitled.open_on_launch()
    assert reopened.folder.resolve() == folder.resolve()
    assert folder.is_dir()


def test_live_first_turn_conversation_protects_untitled(client: TestClient, state: CoreState) -> None:
    """A first turn still in progress counts as content; its message is saved."""
    _launch(state)
    view = client.get("/project", headers=AUTH).json()
    folder = Path(view["folder"])
    opening = view["opening"]
    assert view["hasContent"] is False

    agent_script = Path(__file__).parent / "fake_acp_agent.py"
    state.assistant.base_url = "http://127.0.0.1:1"
    start = client.post(
        "/assistant/start",
        json={"command": [PYTHON, str(agent_script)]},
        headers={**AUTH, OPENING_HEADER: opening},
    )
    assert start.status_code == 200, start.text
    try:
        # Wait until the agent reaches ready before sending a blocking "wait" turn.
        wait_for_agent(
            lambda: client.get("/assistant", headers=AUTH).json(),
            "agent that is ready",
            lambda s: s["state"] == "ready",
            15.0,
            step_in(state.assistant),
            reads=Reads.BEFORE_AND_ONE,
        )

        prompt = client.post(
            "/assistant/prompt",
            json={"text": "wait"},
            headers={**AUTH, OPENING_HEADER: opening},
        )
        assert prompt.status_code == 204, prompt.text

        # The message is on disk although the agent still works on it.
        assert [t.messages for t in ThreadStore(config_dir()).list(folder)] == [1]
        during_turn = client.get("/project", headers=AUTH).json()
        assert during_turn["hasContent"] is True

        # Unconfirmed Close is refused while the first turn is still running.
        unconfirmed = client.post(
            "/project/close",
            headers={**AUTH, OPENING_HEADER: opening},
        )
        assert unconfirmed.status_code == 409
        assert unconfirmed.json()["error"]["type"] == "DiscardNotConfirmedError"
        assert folder.is_dir()

        # New without discardPrevious shelves and keeps the folder.
        new_resp = client.post(
            "/project/untitled",
            json={},
            headers={**AUTH, OPENING_HEADER: opening},
        )
        assert new_resp.status_code == 200, new_resp.text
        assert folder.is_dir()
    finally:
        client.post("/assistant/stop", headers=AUTH)


def test_launch_cleanup_does_not_wait_on_held_empty_untitled_folder() -> None:
    """Launch clean-up passes wait=0 so held empty untitled folders never delay startup."""
    first = untitled.create()
    second = untitled.create()
    held_file = first.folder / store.PROJECT_FILE

    with held_file.open("rb"):
        started = time.monotonic()
        opened = untitled.open_on_launch()
        elapsed = time.monotonic() - started

    assert opened.folder.resolve() == second.folder.resolve()
    assert elapsed < 1.0, f"launch clean-up waited too long ({elapsed:.2f} s) on a held empty folder"
    if sys.platform == "win32":
        assert first.folder.is_dir(), "held empty folder stays on disk without delaying launch"


# ==============================================================================


class _EmptySettings(BaseModel):
    pass


class _HoldFilePlugin:
    """Fake plugin that holds a file in the project folder open until cancelled."""

    id = "prompt.hold-file"
    version = "0.1.0"
    role = "prompt"
    capabilities: ClassVar[set[str]] = set()
    settings_schema = _EmptySettings

    def __init__(self, target_file: Path, opened: threading.Event, released: threading.Event) -> None:
        self._target = target_file
        self._opened = opened
        self._released = released

    def health(self) -> Health:
        return Health(status=HealthStatus.OK)

    def run(self, job: Job, settings: BaseModel, progress: Progress) -> Result:
        with self._target.open("rb"):
            self._opened.set()
            while not progress.cancelled:
                threading.Event().wait(0.02)
        self._released.set()
        return Result(ok=True)


def test_discard_cancels_jobs_before_moving_folder_and_retries_rename(
    client: TestClient, state: CoreState, tmp_path: Path
) -> None:
    """Don't save cancels running jobs first and retries the folder move with rename_folder."""
    _launch(state)
    view = _import_one(client, tmp_path)
    folder = Path(view["folder"])
    cut_src = view["project"]["cuts"][0]["src"]
    cut_file = folder / cut_src

    opened = threading.Event()
    released = threading.Event()
    plugin = _HoldFilePlugin(cut_file, opened, released)
    state.plugins.add(plugin, Source.BUILTIN, "test")

    job_resp = client.post(
        "/jobs",
        json={"pluginId": plugin.id, "input": {"cut_a": cut_src, "cut_b": cut_src}, "settings": {}},
        headers={**AUTH, OPENING_HEADER: view["opening"]},
    )
    assert job_resp.status_code == 200, job_resp.text
    assert opened.wait(timeout=5.0), "job did not open the project file in time"

    # Don't save via New: must cancel the job first so the handle closes while rename_folder retries.
    r = client.post(
        "/project/untitled",
        json={"discardPrevious": True},
        headers={
            **AUTH,
            OPENING_HEADER: view["opening"],
            REVISION_HEADER: str(view["revision"]),
        },
    )
    assert r.status_code == 200, r.text
    assert released.wait(timeout=5.0), "job was not cancelled before/during discard"
    body = r.json()
    assert body.get("warning") is None
    assert not folder.exists(), "previous untitled folder should be discarded once job released the file"


@pytest.mark.skipif(sys.platform != "win32", reason="open file handles only block folder rename on Windows")
def test_discard_still_failing_returns_warning_and_keeps_project_on_new_and_close(
    client: TestClient, state: CoreState, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """when moving the folder still fails, return a warning, keep the project in kept list,
    and delete nothing else in its place."""
    # Keep the retry short in this unit test so it finishes quickly.
    monkeypatch.setattr("komadirector.project.staging.DISCARD_RENAME_SECONDS", 0.1, raising=False)

    _launch(state)
    first = _import_one(client, tmp_path, "first.png")
    first_folder = Path(first["folder"])
    first_cut = first_folder / first["project"]["cuts"][0]["src"]

    # Create a second kept untitled project to verify nothing else is ever deleted.
    second_resp = client.post(
        "/project/untitled",
        json={},
        headers={**AUTH, OPENING_HEADER: first["opening"]},
    )
    assert second_resp.status_code == 200
    second = _import_one(client, tmp_path, "second.png")
    second_folder = Path(second["folder"])
    second_cut = second_folder / second["project"]["cuts"][0]["src"]

    # Case 1: New -> Don't save while a file in `second_folder` is held open.
    with second_cut.open("rb"):
        r_new = client.post(
            "/project/untitled",
            json={"discardPrevious": True},
            headers={
                **AUTH,
                OPENING_HEADER: second["opening"],
                REVISION_HEADER: str(second["revision"]),
            },
        )
    assert r_new.status_code == 200, r_new.text
    new_body = r_new.json()
    assert new_body.get("warning"), "expected a warning when discard could not move the folder"
    assert "kept" in new_body["warning"].lower()
    assert r_new.headers.get("X-Project-Warning") == new_body["warning"]
    assert second_folder.is_dir(), "undiscardable project must stay on disk"
    assert first_folder.is_dir(), "no other project may be deleted in its place"
    kept_folders = [
        Path(p["folder"]).resolve()
        for p in client.get("/project/untitled/kept", headers=AUTH).json()["projects"]
    ]
    assert second_folder.resolve() in kept_folders
    assert first_folder.resolve() in kept_folders

    # Case 2: Reopen `first_folder`, then Close -> Don't save while a file in `first_folder` is held open.
    reopened = client.post(
        "/project/open",
        json={"folder": str(first_folder)},
        headers={**AUTH, OPENING_HEADER: new_body["opening"]},
    ).json()
    with first_cut.open("rb"):
        r_close = client.post(
            "/project/close",
            headers={
                **AUTH,
                OPENING_HEADER: reopened["opening"],
                REVISION_HEADER: str(reopened["revision"]),
            },
        )
    assert r_close.status_code == 204
    warning = r_close.headers.get("X-Project-Warning")
    assert warning, "expected X-Project-Warning on 204 Close when discard could not move the folder"
    assert "kept" in warning.lower()
    assert first_folder.is_dir(), "undiscardable project must stay on disk"
    assert second_folder.is_dir(), "no other project may be deleted in its place"
    kept_after_close = [
        Path(p["folder"]).resolve()
        for p in client.get("/project/untitled/kept", headers=AUTH).json()["projects"]
    ]
    assert first_folder.resolve() in kept_after_close
    assert second_folder.resolve() in kept_after_close
