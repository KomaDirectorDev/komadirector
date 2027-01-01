"""Continuing a saved conversation after Save as keeps the agent's working folder."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from agent_wait import Reads, step_in, wait_for_agent
from direct_python import PYTHON
from fastapi.testclient import TestClient

from komadirector.api import ApiConfig, create_app
from komadirector.api.state import CoreState
from komadirector.assistant import history
from komadirector.assistant.history import AGENT_FOLDERS_DIR, ThreadRecord, ThreadStore, project_key

TOKEN = "test-token"
FAKE_AGENT = [PYTHON, str((Path(__file__).parent / "fake_acp_agent.py").resolve())]
WAIT_TIMEOUT = 25.0


def _wait_state(client: TestClient, states: set[str], timeout: float = WAIT_TIMEOUT) -> dict[str, Any]:
    return wait_for_agent(
        lambda: client.get("/assistant").json(),
        f"agent that is {' or '.join(sorted(states))}",
        lambda s: s["state"] in states,
        timeout,
        _step(client),
        reads=Reads.BEFORE,
    )


def _step(client: TestClient) -> Callable[[], str]:
    app: Any = client.app
    return step_in(app.state.core.assistant)


def _turn(client: TestClient, headers: dict[str, str], text: str) -> str:
    before = len([e for e in client.get("/assistant").json()["entries"] if e["kind"] == "agent"])
    r = client.post("/assistant/prompt", json={"text": text}, headers=headers)
    assert r.status_code == 204, r.text

    def agents(status: dict[str, Any]) -> list[dict[str, Any]]:
        return [e for e in status["entries"] if e["kind"] == "agent"]

    status = wait_for_agent(
        lambda: client.get("/assistant").json(),
        f"reply to {text!r}",
        lambda s: s["state"] == "ready" and len(agents(s)) > before,
        WAIT_TIMEOUT,
        _step(client),
        reads=Reads.BEFORE,
    )
    return str(agents(status)[-1]["text"])


@contextmanager
def _core_session() -> Iterator[tuple[CoreState, TestClient]]:
    state = CoreState()
    api = create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state)
    with TestClient(api, headers={"Authorization": f"Bearer {TOKEN}"}) as client:
        state.assistant.base_url = "http://127.0.0.1:1"
        try:
            yield state, client
        finally:
            opening = state.current_opening()
            if client.get("/assistant").json()["state"] in ("starting", "ready", "busy"):
                client.post("/assistant/stop", headers={"X-Project-Opening": opening})
                _wait_state(client, {"stopped"})


def _stop_agent(client: TestClient, headers: dict[str, str]) -> None:
    r = client.post("/assistant/stop", headers=headers)
    assert r.status_code == 202, r.text
    _wait_state(client, {"stopped"})


def test_save_as_restart_and_continue_keeps_agent_folder_and_session_id(
    tmp_path: Path, isolated_config_dir: Path
) -> None:
    """Untitled -> conversation -> Save as -> core restart -> Continue: same cwd and session id."""
    target = tmp_path / "saved"

    with _core_session() as (state1, client1):
        r = client1.post("/project/untitled", headers={"X-Project-Opening": state1.current_opening()})
        assert r.status_code == 200, r.text
        untitled_folder = Path(r.json()["folder"])
        hdr1 = {"X-Project-Opening": state1.current_opening()}

        r = client1.post("/assistant/start", json={"command": FAKE_AGENT}, headers=hdr1)
        assert r.status_code == 200, r.text
        _wait_state(client1, {"ready"})

        cwd_before = json.loads(_turn(client1, hdr1, "cwd"))["cwd"]
        session_before = _turn(client1, hdr1, "session")
        thread_id = client1.get("/assistant").json()["threadId"]
        assert thread_id is not None

        r = client1.post(
            "/project/save-as",
            json={"folder": str(untitled_folder), "target": str(target)},
            headers=hdr1,
        )
        assert r.status_code == 200, r.text
        assert untitled_folder.is_dir(), "Save as only copies; original folder stays on disk"
        assert Path(cwd_before).is_dir(), "original agent folder stays on disk"

        # Another turn while the live session is still running after Save as keeps the original folder.
        assert json.loads(_turn(client1, hdr1, "cwd"))["cwd"] == cwd_before
        _stop_agent(client1, hdr1)

    store = ThreadStore(isolated_config_dir)
    saved_record = store.get(target, thread_id)
    assert saved_record is not None
    assert saved_record.agent_folder == project_key(untitled_folder)
    assert store.get(untitled_folder, thread_id) is None

    # Core restart -> open saved project -> Continue.
    with _core_session() as (state2, client2):
        r = client2.post(
            "/project/open",
            json={"folder": str(target)},
            headers={"X-Project-Opening": state2.current_opening()},
        )
        assert r.status_code == 200, r.text
        hdr2 = {"X-Project-Opening": state2.current_opening()}

        r = client2.post(
            "/assistant/start",
            json={"command": FAKE_AGENT, "resume": thread_id},
            headers=hdr2,
        )
        assert r.status_code == 200, r.text
        _wait_state(client2, {"ready"})

        cwd_after = json.loads(_turn(client2, hdr2, "cwd"))["cwd"]
        session_after = _turn(client2, hdr2, "session")
        assert cwd_after == cwd_before
        assert session_after == session_before
        _stop_agent(client2, hdr2)

        # A brand-new conversation in the saved project uses the saved project's own agent folder.
        r = client2.post("/assistant/start", json={"command": FAKE_AGENT}, headers=hdr2)
        assert r.status_code == 200, r.text
        _wait_state(client2, {"ready"})
        new_cwd = Path(json.loads(_turn(client2, hdr2, "cwd"))["cwd"])
        assert new_cwd.resolve() == store.agent_folder(target).resolve()
        _stop_agent(client2, hdr2)


def test_second_save_as_keeps_first_agent_folder(tmp_path: Path, isolated_config_dir: Path) -> None:
    """A second history move (Untitled -> saved1 -> saved2) keeps the first working folder."""
    saved1 = tmp_path / "saved1"
    saved2 = tmp_path / "saved2"
    store = ThreadStore(isolated_config_dir)

    with _core_session() as (state1, client1):
        r = client1.post("/project/untitled", headers={"X-Project-Opening": state1.current_opening()})
        assert r.status_code == 200, r.text
        untitled_folder = Path(r.json()["folder"])
        hdr = {"X-Project-Opening": state1.current_opening()}

        assert client1.post("/assistant/start", json={"command": FAKE_AGENT}, headers=hdr).status_code == 200
        _wait_state(client1, {"ready"})
        cwd_origin = json.loads(_turn(client1, hdr, "cwd"))["cwd"]
        thread_id = client1.get("/assistant").json()["threadId"]

        assert (
            client1.post(
                "/project/save-as",
                json={"folder": str(untitled_folder), "target": str(saved1)},
                headers=hdr,
            ).status_code
            == 200
        )
        _stop_agent(client1, hdr)

    # Second relocation of the saved project and its history keeps the first working folder.
    shutil.copytree(saved1, saved2)
    assert store.move_project(saved1, saved2).left == 0

    with _core_session() as (state2, client2):
        assert (
            client2.post(
                "/project/open",
                json={"folder": str(saved2)},
                headers={"X-Project-Opening": state2.current_opening()},
            ).status_code
            == 200
        )
        hdr2 = {"X-Project-Opening": state2.current_opening()}
        assert (
            client2.post(
                "/assistant/start",
                json={"command": FAKE_AGENT, "resume": thread_id},
                headers=hdr2,
            ).status_code
            == 200
        )
        _wait_state(client2, {"ready"})
        assert json.loads(_turn(client2, hdr2, "cwd"))["cwd"] == cwd_origin
        _stop_agent(client2, hdr2)

    record = store.get(saved2, thread_id)
    assert record is not None
    assert record.agent_folder == project_key(untitled_folder)


@pytest.mark.parametrize(
    "tampered",
    [
        "../outside",
        "..\\outside",
        "none",
        "C:\\Windows\\System32",
        "/etc",
        "not-a-32-hex-key",
        "A" * 32,  # uppercase rejected
        "0" * 31,  # too short
        "0" * 32,  # valid hex format, but directory does not exist (must not be created)
    ],
)
def test_tampered_or_missing_agent_folder_is_refused_and_falls_back(
    tmp_path: Path,
    isolated_config_dir: Path,
    caplog: pytest.LogCaptureFixture,
    tampered: str,
) -> None:
    """A tampered or missing agentFolder in a thread file is refused, logged without paths, and falls back."""
    project = tmp_path / "proj"
    store = ThreadStore(isolated_config_dir)
    thread_id = "a" * 16

    with _core_session() as (state, client):
        assert (
            client.post(
                "/project/create",
                json={"folder": str(project)},
                headers={"X-Project-Opening": state.current_opening()},
            ).status_code
            == 200
        )
        hdr = {"X-Project-Opening": state.current_opening()}
        store.save(
            project,
            ThreadRecord(
                id=thread_id,
                title="hello",
                created=1.0,
                updated=1.0,
                messages=1,
                project=str(project),
                command=FAKE_AGENT,
                session_id="sess-tampered",
                agent_folder=tampered,
                entries=[{"id": "e1", "kind": "user", "text": "hello"}],
            ),
        )

        with caplog.at_level(logging.WARNING, logger="komadirector.assistant.history"):
            r = client.post(
                "/assistant/start",
                json={"command": FAKE_AGENT, "resume": thread_id},
                headers=hdr,
            )
            assert r.status_code == 200, r.text
            _wait_state(client, {"ready"})
            actual_cwd = Path(json.loads(_turn(client, hdr, "cwd"))["cwd"])
            _stop_agent(client, hdr)

        expected_cwd = store.agent_folder(project)
        assert actual_cwd.resolve() == expected_cwd.resolve()
        # A non-existent 32-hex key must never be created from untrusted thread data.
        if tampered == "0" * 32:
            assert not (isolated_config_dir / AGENT_FOLDERS_DIR / tampered).exists()
        # Warning logged without leaking the tampered value or any path.
        messages = [rec.getMessage() for rec in caplog.records if rec.levelno >= logging.WARNING]
        assert messages, "expected a warning log on fallback"
        for msg in messages:
            assert tampered not in msg
            assert str(isolated_config_dir) not in msg
            assert str(project) not in msg
        # The record now names the folder the session actually ran in.
        updated = store.get(project, thread_id)
        assert updated is not None
        assert updated.agent_folder == project_key(project)


def test_symlink_or_junction_agent_folder_is_refused(
    tmp_path: Path, isolated_config_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A symlink or Windows junction placed inside agent-folders/ is refused and falls back."""
    project = tmp_path / "proj"
    outside = tmp_path / "outside"
    outside.mkdir()
    store = ThreadStore(isolated_config_dir)
    base = isolated_config_dir / AGENT_FOLDERS_DIR
    base.mkdir(parents=True, exist_ok=True)
    fake_key = "b" * 32
    link = base / fake_key
    created = False
    try:
        os.symlink(outside, link, target_is_directory=True)
        created = True
    except OSError:
        if sys.platform == "win32":
            res = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                capture_output=True,
                check=False,
                timeout=10,
            )
            created = res.returncode == 0
    if not created:
        pytest.skip("symlinks and junctions are not permitted in this environment")

    with caplog.at_level(logging.WARNING, logger="komadirector.assistant.history"):
        resolved = store.resolve_agent_folder(project, fake_key)

    assert resolved.resolve() == store.agent_folder(project).resolve()
    assert any("refusing linked agent folder" in rec.getMessage() for rec in caplog.records)
    assert store.agent_folder_key(link) is None


def test_old_thread_file_without_agent_folder_continues_as_today(
    tmp_path: Path, isolated_config_dir: Path
) -> None:
    """A thread JSON saved before this change (no agentFolder field) still opens and continues."""
    project = tmp_path / "proj"
    store = ThreadStore(isolated_config_dir)
    thread_id = "c" * 16

    with _core_session() as (state, client):
        assert (
            client.post(
                "/project/create",
                json={"folder": str(project)},
                headers={"X-Project-Opening": state.current_opening()},
            ).status_code
            == 200
        )
        hdr = {"X-Project-Opening": state.current_opening()}
        folder = isolated_config_dir / history.THREADS_DIR / project_key(project)
        folder.mkdir(parents=True, exist_ok=True)
        legacy_payload = {
            "id": thread_id,
            "title": "legacy",
            "created": 1.0,
            "updated": 1.0,
            "agent": None,
            "messages": 1,
            "format": 1,
            "project": str(project),
            "command": FAKE_AGENT,
            "sessionId": "sess-legacy",
            "entries": [{"id": "e1", "kind": "user", "text": "hello"}],
        }
        (folder / f"{thread_id}.json").write_text(json.dumps(legacy_payload), encoding="utf-8")

        loaded = store.get(project, thread_id)
        assert loaded is not None
        assert loaded.agent_folder is None

        r = client.post(
            "/assistant/start",
            json={"command": FAKE_AGENT, "resume": thread_id},
            headers=hdr,
        )
        assert r.status_code == 200, r.text
        _wait_state(client, {"ready"})
        cwd = Path(json.loads(_turn(client, hdr, "cwd"))["cwd"])
        assert cwd.resolve() == store.agent_folder(project).resolve()
        assert _turn(client, hdr, "session") == "session: sess-legacy"
        _stop_agent(client, hdr)


def test_moved_app_data_with_missing_agent_folder_falls_back_with_log(
    tmp_path: Path, isolated_config_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """When app data moved or the recorded agent folder was removed, fall back with a warning log."""
    target = tmp_path / "saved"
    store = ThreadStore(isolated_config_dir)

    with _core_session() as (state1, client1):
        r = client1.post("/project/untitled", headers={"X-Project-Opening": state1.current_opening()})
        assert r.status_code == 200, r.text
        untitled_folder = Path(r.json()["folder"])
        hdr1 = {"X-Project-Opening": state1.current_opening()}

        assert client1.post("/assistant/start", json={"command": FAKE_AGENT}, headers=hdr1).status_code == 200
        _wait_state(client1, {"ready"})
        cwd_before = Path(json.loads(_turn(client1, hdr1, "cwd"))["cwd"])
        thread_id = client1.get("/assistant").json()["threadId"]

        assert (
            client1.post(
                "/project/save-as",
                json={"folder": str(untitled_folder), "target": str(target)},
                headers=hdr1,
            ).status_code
            == 200
        )
        _stop_agent(client1, hdr1)

    # Simulate moved app data / missing agent folder.
    shutil.rmtree(cwd_before)

    with _core_session() as (state2, client2):
        assert (
            client2.post(
                "/project/open",
                json={"folder": str(target)},
                headers={"X-Project-Opening": state2.current_opening()},
            ).status_code
            == 200
        )
        hdr2 = {"X-Project-Opening": state2.current_opening()}
        with caplog.at_level(logging.WARNING, logger="komadirector.assistant.history"):
            assert (
                client2.post(
                    "/assistant/start",
                    json={"command": FAKE_AGENT, "resume": thread_id},
                    headers=hdr2,
                ).status_code
                == 200
            )
            _wait_state(client2, {"ready"})
            cwd_after = Path(json.loads(_turn(client2, hdr2, "cwd"))["cwd"])
            _stop_agent(client2, hdr2)

        assert cwd_after.resolve() == store.agent_folder(target).resolve()
        assert any("missing" in rec.getMessage() for rec in caplog.records)
        updated = store.get(target, thread_id)
        assert updated is not None
        assert updated.agent_folder == project_key(target)


def test_single_live_session_and_stop_or_switch_ends_before_resume(
    tmp_path: Path, isolated_config_dir: Path
) -> None:
    """One core has only one live session; Stop and project switch end it before another resumes it."""
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"

    with _core_session() as (state, client):
        assert (
            client.post(
                "/project/create",
                json={"folder": str(proj_a)},
                headers={"X-Project-Opening": state.current_opening()},
            ).status_code
            == 200
        )
        hdr_a = {"X-Project-Opening": state.current_opening()}
        assert client.post("/assistant/start", json={"command": FAKE_AGENT}, headers=hdr_a).status_code == 200
        _wait_state(client, {"ready"})
        session_id = _turn(client, hdr_a, "session")
        thread_id = client.get("/assistant").json()["threadId"]

        # Starting a second session while one is live is refused.
        r_dup = client.post("/assistant/start", json={"command": FAKE_AGENT}, headers=hdr_a)
        assert r_dup.status_code == 409

        # Stop ends the live session before another can resume the same session id.
        _stop_agent(client, hdr_a)
        assert (
            client.post(
                "/assistant/start",
                json={"command": FAKE_AGENT, "resume": thread_id},
                headers=hdr_a,
            ).status_code
            == 200
        )
        _wait_state(client, {"ready"})
        assert _turn(client, hdr_a, "session") == session_id

        # Project switch ends the live session before opening the next project.
        assert (
            client.post(
                "/project/create",
                json={"folder": str(proj_b)},
                headers={"X-Project-Opening": state.current_opening()},
            ).status_code
            == 200
        )
        assert client.get("/assistant").json()["state"] == "stopped"

        # Switching back to proj_a lets the user resume cleanly with no live session left over.
        assert (
            client.post(
                "/project/open",
                json={"folder": str(proj_a)},
                headers={"X-Project-Opening": state.current_opening()},
            ).status_code
            == 200
        )
        hdr_a2 = {"X-Project-Opening": state.current_opening()}
        assert (
            client.post(
                "/assistant/start",
                json={"command": FAKE_AGENT, "resume": thread_id},
                headers=hdr_a2,
            ).status_code
            == 200
        )
        _wait_state(client, {"ready"})
        assert _turn(client, hdr_a2, "session") == session_id
        _stop_agent(client, hdr_a2)


def test_continue_with_config_dir_behind_junction_keeps_same_cwd_spelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When config dir is reached through a junction, first start -> Stop -> Continue keeps the same cwd."""
    real_config = tmp_path / "real-config"
    real_config.mkdir()
    linked_config = tmp_path / "linked-config"
    created = False
    try:
        os.symlink(real_config, linked_config, target_is_directory=True)
        created = True
    except OSError:
        if sys.platform == "win32":
            res = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(linked_config), str(real_config)],
                capture_output=True,
                check=False,
                timeout=10,
            )
            created = res.returncode == 0
    if not created:
        pytest.skip("symlinks and junctions are not permitted in this environment")

    monkeypatch.setenv("KOMADIRECTOR_CONFIG_DIR", str(linked_config))
    project = tmp_path / "proj"

    with _core_session() as (state, client):
        assert (
            client.post(
                "/project/create",
                json={"folder": str(project)},
                headers={"X-Project-Opening": state.current_opening()},
            ).status_code
            == 200
        )
        hdr = {"X-Project-Opening": state.current_opening()}
        assert client.post("/assistant/start", json={"command": FAKE_AGENT}, headers=hdr).status_code == 200
        _wait_state(client, {"ready"})
        cwd_first = json.loads(_turn(client, hdr, "cwd"))["cwd"]
        thread_id = client.get("/assistant").json()["threadId"]
        assert thread_id is not None
        _stop_agent(client, hdr)

        assert (
            client.post(
                "/assistant/start",
                json={"command": FAKE_AGENT, "resume": thread_id},
                headers=hdr,
            ).status_code
            == 200
        )
        _wait_state(client, {"ready"})
        cwd_second = json.loads(_turn(client, hdr, "cwd"))["cwd"]
        _stop_agent(client, hdr)

    assert cwd_second == cwd_first
