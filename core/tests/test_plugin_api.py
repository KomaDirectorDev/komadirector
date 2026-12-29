"""Settings schema export and capabilities through the API."""

from __future__ import annotations

import textwrap
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field

from komadirector import plugins as pl
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import CoreState

TOKEN = "t"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class ApiSettings(BaseModel):
    endpoint: str = "http://127.0.0.1:8188"
    api_key_env: pl.EnvVarName = "IMAGE_API_KEY"
    steps: int = Field(30, ge=1, le=150, description="Sampling steps")
    sampler: Literal["euler", "dpm"] = "euler"


class Generator:
    id = "generate.fake-remote"
    version = "2.1"
    role = pl.Role.GENERATE
    capabilities = frozenset({"two_references", "mask", "x_vendor_extra"})
    settings_schema = ApiSettings

    def health(self) -> pl.Health:
        return pl.Health(status=pl.HealthStatus.UNAVAILABLE, message="service offline")

    def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
        return pl.Result.failure("offline")


class NeedsModel(BaseModel):
    model_path: str  # no default


class Scorer:
    id = "evaluate.fake-score"
    version = "1"
    role = pl.Role.EVALUATE
    capabilities: frozenset[str] = frozenset()
    settings_schema = NeedsModel

    def health(self) -> pl.Health:
        raise RuntimeError("driver missing")

    def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
        return pl.Result.success(data={"score": 1.0})


def make_client(registry: pl.PluginRegistry) -> TestClient:
    config = ApiConfig(token=TOKEN, allowed_hosts=["testserver"])
    return TestClient(create_app(config, CoreState(plugins=registry)))


@pytest.fixture
def client() -> Iterator[TestClient]:
    registry = pl.PluginRegistry()
    registry.load_builtin([Generator, Scorer, lambda: object()])
    with make_client(registry) as c:
        yield c


def test_list_returns_schema_and_capabilities(client: TestClient) -> None:
    body = client.get("/plugins", headers=AUTH).json()
    assert body["contractVersion"] == pl.CONTRACT_VERSION
    assert "mask" in body["knownCapabilities"]
    score, gen = body["plugins"]  # sorted by id
    assert gen["id"] == "generate.fake-remote" and gen["role"] == "generate" and gen["source"] == "builtin"
    assert gen["capabilities"] == ["mask", "two_references", "x_vendor_extra"]
    schema = gen["settingsSchema"]
    assert schema["type"] == "object"
    assert schema["properties"]["steps"]["maximum"] == 150
    assert schema["properties"]["steps"]["description"] == "Sampling steps"
    assert schema["properties"]["sampler"]["enum"] == ["euler", "dpm"]
    assert schema["properties"]["api_key_env"][pl.SCHEMA_EXTENSION] == "env-var"
    assert gen["defaultSettings"] == {
        "endpoint": "http://127.0.0.1:8188",
        "api_key_env": "IMAGE_API_KEY",
        "steps": 30,
        "sampler": "euler",
    }
    assert score["defaultSettings"] is None
    assert score["settingsSchema"]["required"] == ["model_path"]
    assert len(body["problems"]) == 1 and "lacks" in body["problems"][0]["error"]


def test_filter_by_role_and_get_one(client: TestClient) -> None:
    body = client.get("/plugins", params={"role": "evaluate"}, headers=AUTH).json()
    assert [p["id"] for p in body["plugins"]] == ["evaluate.fake-score"]
    assert client.get("/plugins", params={"role": "paint"}, headers=AUTH).status_code == 422
    assert client.get("/plugins/generate.fake-remote", headers=AUTH).json()["version"] == "2.1"
    missing = client.get("/plugins/generate.nope", headers=AUTH)
    assert missing.status_code == 404
    assert missing.json()["error"]["type"] == "PluginNotFoundError"


def test_plugin_routes_need_the_token(client: TestClient) -> None:
    assert client.get("/plugins").status_code == 401
    assert client.get("/plugins/generate.fake-remote/health").status_code == 401


def test_health_reports_and_survives_a_crashing_check(client: TestClient) -> None:
    assert client.get("/plugins/generate.fake-remote/health", headers=AUTH).json() == {
        "status": "unavailable",
        "message": "service offline",
    }
    crashed = client.get("/plugins/evaluate.fake-score/health", headers=AUTH).json()
    assert crashed == {"status": "error", "message": "RuntimeError: driver missing"}


def test_validate_settings(client: TestClient) -> None:
    url = "/plugins/generate.fake-remote/settings/validate"
    ok = client.post(url, json={"steps": "40"}, headers=AUTH).json()
    assert ok["ok"] and ok["settings"]["steps"] == 40 and ok["issues"] == []
    bad = client.post(
        url, json={"steps": 0, "sampler": "ddim", "api_key_env": "sk-live 123"}, headers=AUTH
    ).json()
    assert not bad["ok"] and bad["settings"] is None
    assert sorted(i["loc"][0] for i in bad["issues"]) == ["api_key_env", "sampler", "steps"]
    assert client.post(url, json=[1], headers=AUTH).status_code == 422
    typo = client.post(url, json={"stpes": 10}, headers=AUTH).json()
    assert (
        not typo["ok"]
        and typo["issues"][0]["loc"] == ["stpes"]
        and typo["issues"][0]["type"] == "extra_forbidden"
    )


def test_unexportable_settings_schema_is_rejected() -> None:
    class Opaque:
        pass

    class Bad(BaseModel):
        model_config = {"arbitrary_types_allowed": True}
        thing: Opaque | None = None

    class P(Generator):
        id = "generate.fake-opaque"
        settings_schema = Bad  # type: ignore[assignment]

    with pytest.raises(pl.PluginContractError, match="JSON Schema"):
        pl.check_plugin(P())


def test_the_core_discovers_folder_plugins_on_first_use(isolated_config_dir: Path) -> None:
    folder = isolated_config_dir / "plugins"
    folder.mkdir()
    (folder / "mine.py").write_text(
        textwrap.dedent(
            """
            from pydantic import BaseModel
            from komadirector.plugins import Health, Result, Role

            class S(BaseModel):
                strength: float = 0.4

            class Clean:
                id = "preprocess.fake-clean"
                version = "1"
                role = Role.PREPROCESS
                capabilities = frozenset()
                settings_schema = S
                def health(self):
                    return Health.ok()
                def run(self, job, settings, progress):
                    return Result.success()

            PLUGINS = [Clean]
            """
        ),
        encoding="utf-8",
    )
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]))) as c:
        body = c.get("/plugins", headers=AUTH).json()
    folder_plugins = [p for p in body["plugins"] if p["source"] == "folder"]
    assert [(p["id"], p["defaultSettings"]) for p in folder_plugins] == [
        ("preprocess.fake-clean", {"strength": 0.4})
    ]
