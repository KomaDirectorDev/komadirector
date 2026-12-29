"""Connections API, runtime secret hand-over and precedence."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from komadirector import connections as conn
from komadirector.api import ApiConfig, create_app
from komadirector.assistant import ASSISTANT_ROUTES

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
SECRET = "sk-very-secret-value-0123456789"
COMFY_SECRET = "comfy-token-abcdef-9876"


@pytest.fixture(autouse=True)
def clean_env() -> Iterator[None]:
    """No managed variable leaks in from the machine or out to other tests."""
    saved = {n: os.environ.pop(n) for n in conn.MANAGED_ENV if n in os.environ}
    yield
    for n in conn.MANAGED_ENV:
        os.environ.pop(n, None)
    os.environ.update(saved)
    conn._applied.clear()


def make_client() -> TestClient:
    app = create_app(ApiConfig(token=TOKEN, allowed_hosts=["127.0.0.1", "localhost", "testserver"]))
    return TestClient(app)


@pytest.fixture
def client() -> Iterator[TestClient]:
    with make_client() as c:
        yield c


def every_file_text(folder: Path) -> str:
    return "\n".join(
        p.read_text(encoding="utf-8", errors="replace") for p in folder.rglob("*") if p.is_file()
    )


# ------------------------------------------------------------------ non-secret values


def test_values_round_trip_and_reach_the_environment(
    client: TestClient, isolated_config_dir: Path, tmp_path: Path
) -> None:
    r = client.get("/connections", headers=AUTH)
    assert r.status_code == 200, r.text
    view = r.json()
    assert view["comfyuiUrl"] == {
        "env": "KOMADIRECTOR_COMFYUI_URL",
        "value": None,
        "effective": None,
        "source": "none",
    }
    assert view["secrets"] == {
        "GEMINI_API_KEY": {"set": False, "source": "none"},
        "KOMADIRECTOR_COMFYUI_TOKEN": {"set": False, "source": "none"},
    }

    packs = tmp_path / "packs"
    packs.mkdir()
    body = {
        "comfyuiUrl": " http://127.0.0.1:8188 ",
        "comfyuiPacksDir": str(packs),
        "acpAgentCommand": '["my-agent", "--acp"]',
    }
    r = client.put("/connections", headers=AUTH, json=body)
    assert r.status_code == 200, r.text
    view = r.json()
    assert view["comfyuiUrl"]["value"] == "http://127.0.0.1:8188"
    assert view["comfyuiUrl"]["source"] == "stored"
    assert os.environ["KOMADIRECTOR_COMFYUI_URL"] == "http://127.0.0.1:8188"
    assert os.environ["KOMADIRECTOR_COMFYUI_PACKS_DIR"] == str(packs)
    assert os.environ["KOMADIRECTOR_ACP_AGENT_COMMAND"] == '["my-agent", "--acp"]'

    saved = json.loads((isolated_config_dir / "connections.json").read_text(encoding="utf-8"))
    assert saved == {
        "version": 1,
        "comfyuiUrl": "http://127.0.0.1:8188",
        "comfyuiPacksDir": str(packs),
        "acpAgentCommand": '["my-agent", "--acp"]',
    }

    # A field left out stays; an empty string or null clears one.
    r = client.put("/connections", headers=AUTH, json={"comfyuiUrl": "", "acpAgentCommand": None})
    view = r.json()
    assert view["comfyuiUrl"]["source"] == "none" and view["acpAgentCommand"]["value"] is None
    assert view["comfyuiPacksDir"]["value"] == str(packs)
    assert "KOMADIRECTOR_COMFYUI_URL" not in os.environ
    assert "KOMADIRECTOR_ACP_AGENT_COMMAND" not in os.environ

    # A new core (the next start) applies what was saved.
    os.environ.pop("KOMADIRECTOR_COMFYUI_PACKS_DIR")
    conn._applied.clear()
    with make_client() as again:
        assert again.get("/connections", headers=AUTH).json()["comfyuiPacksDir"]["source"] == "stored"
        assert os.environ["KOMADIRECTOR_COMFYUI_PACKS_DIR"] == str(packs)


@pytest.mark.parametrize(
    "body",
    [
        {"comfyuiUrl": "ftp://host"},
        {"comfyuiUrl": "http://"},
        {"comfyuiUrl": "not a url"},
        {"comfyuiUrl": "http://host:99999"},
        {"comfyuiPacksDir": "relative/folder"},
        {"acpAgentCommand": "[1, 2]"},
        {"acpAgentCommand": "[]"},
        {"acpAgentCommand": "[not json"},
        {"acpAgentCommand": "agent\nsecond-line"},
        {"unknown": "x"},
    ],
)
def test_invalid_values_are_refused(
    client: TestClient, isolated_config_dir: Path, body: dict[str, Any]
) -> None:
    r = client.put("/connections", headers=AUTH, json=body)
    assert r.status_code in (400, 422), r.text
    assert not (isolated_config_dir / "connections.json").exists()


def test_missing_packs_folder_is_refused(client: TestClient, tmp_path: Path) -> None:
    r = client.put("/connections", headers=AUTH, json={"comfyuiPacksDir": str(tmp_path / "nope")})
    assert r.status_code == 400 and "existing folder" in r.text


def test_one_line_command_is_accepted(client: TestClient) -> None:
    r = client.put("/connections", headers=AUTH, json={"acpAgentCommand": "npx -y some-agent --acp"})
    assert r.status_code == 200, r.text


def test_a_corrupt_file_is_moved_aside(isolated_config_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (isolated_config_dir / "connections.json").write_text("{broken", encoding="utf-8")
    store = conn.ConnectionsStore()
    assert store.get() == conn.Connections()
    assert list(isolated_config_dir.glob("connections.json.bad-*"))


# ------------------------------------------------------------------ secrets


def test_secrets_are_handed_over_in_memory_and_never_returned(
    client: TestClient, isolated_config_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    r = client.put(
        "/runtime/env",
        headers=AUTH,
        json={"GEMINI_API_KEY": SECRET, "KOMADIRECTOR_COMFYUI_TOKEN": COMFY_SECRET},
    )
    assert r.status_code == 200, r.text
    assert SECRET not in r.text and COMFY_SECRET not in r.text
    assert r.json()["secrets"]["GEMINI_API_KEY"] == {"set": True, "source": "stored"}
    assert os.environ["GEMINI_API_KEY"] == SECRET  # plugins read it as before
    assert os.environ["KOMADIRECTOR_COMFYUI_TOKEN"] == COMFY_SECRET

    client.put("/connections", headers=AUTH, json={"comfyuiUrl": "http://localhost:8188"})
    r = client.get("/connections", headers=AUTH)
    assert SECRET not in r.text and COMFY_SECRET not in r.text

    # Nothing in the config folder or the logs.
    text = every_file_text(isolated_config_dir)
    assert SECRET not in text and COMFY_SECRET not in text
    assert SECRET not in caplog.text and COMFY_SECRET not in caplog.text

    # null removes one.
    r = client.put("/runtime/env", headers=AUTH, json={"GEMINI_API_KEY": None})
    assert r.json()["secrets"]["GEMINI_API_KEY"] == {"set": False, "source": "none"}
    assert "GEMINI_API_KEY" not in os.environ
    assert os.environ["KOMADIRECTOR_COMFYUI_TOKEN"] == COMFY_SECRET


@pytest.mark.parametrize(
    "body",
    [
        {"PATH": SECRET},
        {"GEMINI_API_KEY": 12345},
        {"GEMINI_API_KEY": SECRET + "\nX"},
        {"GEMINI_API_KEY": SECRET, "OTHER": SECRET},
        [SECRET],
    ],
)
def test_bad_hand_over_changes_nothing_and_echoes_nothing(client: TestClient, body: object) -> None:
    r = client.put("/runtime/env", headers=AUTH, json=body)
    assert r.status_code == 400, r.text
    assert SECRET not in r.text and "12345" not in r.text
    assert "GEMINI_API_KEY" not in os.environ
    assert "PATH" in os.environ and os.environ["PATH"] != SECRET


def test_a_secret_is_never_written_in_a_project_or_run_record(client: TestClient, tmp_path: Path) -> None:
    client.put("/runtime/env", headers=AUTH, json={"GEMINI_API_KEY": SECRET})
    folder = tmp_path / "project"
    assert client.post("/project/create", headers=AUTH, json={"folder": str(folder)}).status_code == 200
    client.put("/settings/values/ui.theme", headers=AUTH, json="dark")
    assert SECRET not in every_file_text(folder)


# ------------------------------------------------------------------ precedence


def test_a_real_environment_variable_wins_and_locks(isolated_config_dir: Path) -> None:
    os.environ["GEMINI_API_KEY"] = "from-the-shell-environment"
    os.environ["KOMADIRECTOR_COMFYUI_URL"] = "http://env-host:1"
    with make_client() as client:
        r = client.put("/runtime/env", headers=AUTH, json={"GEMINI_API_KEY": SECRET})
        assert r.json()["secrets"]["GEMINI_API_KEY"] == {"set": True, "source": "env"}
        assert os.environ["GEMINI_API_KEY"] == "from-the-shell-environment"
        r = client.put("/runtime/env", headers=AUTH, json={"GEMINI_API_KEY": None})
        assert os.environ["GEMINI_API_KEY"] == "from-the-shell-environment"

        r = client.put("/connections", headers=AUTH, json={"comfyuiUrl": "http://saved:2"})
        url = r.json()["comfyuiUrl"]
        assert url == {
            "env": "KOMADIRECTOR_COMFYUI_URL",
            "value": "http://saved:2",
            "effective": "http://env-host:1",
            "source": "env",
        }
        assert os.environ["KOMADIRECTOR_COMFYUI_URL"] == "http://env-host:1"


def test_values_the_core_set_are_not_mistaken_for_real_ones(isolated_config_dir: Path) -> None:
    store = conn.ConnectionsStore()
    store.set_secrets({"GEMINI_API_KEY": SECRET})
    assert conn.ConnectionsStore().secret_source("GEMINI_API_KEY") is conn.Source.NONE


# ------------------------------------------------------------------ who may call, and where secrets go


def test_assistant_token_cannot_reach_connections() -> None:
    for method, path in [("GET", "/connections"), ("PUT", "/connections"), ("PUT", "/runtime/env")]:
        assert (method, path) not in ASSISTANT_ROUTES
    app = create_app(ApiConfig(token=TOKEN, allowed_hosts=["127.0.0.1", "localhost", "testserver"]))
    app.state.core.assistant._token = "agent-token"
    with TestClient(app) as client:
        agent = {"Authorization": "Bearer agent-token", "X-KomaDirector-Grant": "made-up"}
        assert client.get("/connections", headers=agent).status_code in (401, 403)
        r = client.put("/connections", headers=agent, json={"acpAgentCommand": "evil"})
        assert r.status_code in (401, 403)
        r = client.put("/runtime/env", headers=agent, json={"GEMINI_API_KEY": SECRET})
        assert r.status_code in (401, 403)
    assert "GEMINI_API_KEY" not in os.environ
    assert "KOMADIRECTOR_ACP_AGENT_COMMAND" not in os.environ


def test_agent_child_environments_drop_every_secret_name() -> None:
    from komadirector_acp import session

    env = {
        "PATH": "/bin",
        "HOME": "/home/u",
        "KOMADIRECTOR_TOKEN": "a",
        "KOMADIRECTOR_ASSISTANT_TOKEN": "b",
        "GEMINI_API_KEY": "c",
        "komadirector_comfyui_token": "d",
    }
    assert conn.without_secrets(env) == {"PATH": "/bin", "HOME": "/home/u"}
    assert session.SECRET_ENV == conn.SECRET_ENV
    os.environ["GEMINI_API_KEY"] = SECRET
    os.environ["KOMADIRECTOR_COMFYUI_TOKEN"] = COMFY_SECRET
    child = session.child_env()
    assert "GEMINI_API_KEY" not in child and "KOMADIRECTOR_COMFYUI_TOKEN" not in child
    assert "PATH" in child or "Path" in child


def test_a_change_restarts_process_plugins_when_idle(client: TestClient) -> None:
    calls: list[str] = []

    class Proc:
        id = "preprocess.fake"

        def begin_restart(self) -> Any:
            return lambda: calls.append("restart")

    class Entry:
        plugin = Proc()

    core = client.app.state.core  # type: ignore[attr-defined]

    class Registry:
        def entries(self) -> list[Entry]:
            return [Entry()]

    core._plugins = Registry()
    client.put("/runtime/env", headers=AUTH, json={"GEMINI_API_KEY": SECRET})
    assert calls == ["restart"]
    client.put("/runtime/env", headers=AUTH, json={"GEMINI_API_KEY": SECRET})  # no change: no restart
    assert calls == ["restart"]
    client.put("/connections", headers=AUTH, json={"comfyuiUrl": "http://h:1"})
    assert calls == ["restart", "restart"]
    core._plugins = None
