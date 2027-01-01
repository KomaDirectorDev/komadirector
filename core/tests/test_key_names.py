"""A project does not choose which environment variable a plugin reads as its key.

`env_var_settings` is the one place that says which settings are or contain such a name. The assistant's
tools leave them out of the saved runs they show.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from komadirector import plugins as pl
from komadirector.assistant.mcp_server import CoreApi, build_server

MARK = {"type": "string", "x-komadirector": "env-var"}


class Service(BaseModel):
    region: str = "x"
    token_env: pl.EnvVarName = "SERVICE_KEY"


class Tree(BaseModel):
    key_env: pl.EnvVarName = "TREE_KEY"
    branches: list[Tree] = []


class Forms(BaseModel):
    """Every form a name can have in a settings model, and settings that hold none."""

    name: pl.EnvVarName = "A_KEY"
    optional: pl.EnvVarName | None = None
    described: pl.EnvVarName = Field("A_KEY", description="with its own text")
    in_list: list[pl.EnvVarName] = []
    in_tuple: tuple[int, pl.EnvVarName] = (1, "A_KEY")
    in_set: set[pl.EnvVarName] = set()
    in_map: dict[str, pl.EnvVarName] = {}
    as_map_key: dict[pl.EnvVarName, int] = {}
    in_lists_of_maps: list[dict[str, pl.EnvVarName]] = []
    or_number: pl.EnvVarName | int = 1
    or_list: int | list[pl.EnvVarName] = 1
    nested: Service = Service()
    nested_list: list[Service] = []
    recursive: Tree | None = None
    steps: int = 20
    text: str = "A_KEY"
    words: list[str] = []
    table: dict[str, int] = {}


PLAIN = {"steps", "text", "words", "table"}


@pytest.mark.parametrize("name", Forms.model_fields)
def test_every_form_of_a_name_is_found(name: str) -> None:
    expected = () if name in PLAIN else (name,)
    assert pl.env_var_settings(Forms.model_json_schema(), [name]) == expected


class Aliased(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    api_key_env: pl.EnvVarName = "A_KEY"
    steps: int = 20


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        pytest.param(Aliased.model_json_schema(), ("apiKeyEnv", "api_key_env"), id="alias"),
        pytest.param(Tree.model_json_schema(), ("apiKeyEnv", "api_key_env", "steps"), id="recursive root"),
        pytest.param({"properties": {"steps": {"$ref": "#/none"}}}, None, id="a reference to nothing"),
        pytest.param({"properties": {"steps": {"$ref": "https://example.com/s"}}}, None, id="elsewhere"),
        pytest.param({"properties": {"steps": {"$dynamicRef": "#s"}}}, None, id="dynamic reference"),
        pytest.param(
            {"properties": {"steps": {"type": "integer"}}, "allOf": [{"properties": {"steps": MARK}}]},
            None,
            id="two places for one setting",
        ),
        pytest.param(
            {"properties": {"steps": {"type": "integer"}}, "patternProperties": {"^s": MARK}},
            None,
            id="a name pattern",
        ),
        pytest.param(
            {"properties": {"steps": {}}, "additionalProperties": MARK}, ("apiKeyEnv", "api_key_env")
        ),
        pytest.param({"properties": []}, None, id="no usable schema"),
        pytest.param(None, None, id="no schema"),
    ],
)
def test_what_cannot_be_told_counts_as_a_name(schema: Any, expected: tuple[str, ...] | None) -> None:
    names = ["apiKeyEnv", "api_key_env", "steps"]
    assert pl.env_var_settings(schema, names) == (tuple(names) if expected is None else expected)


def test_the_root_of_a_recursive_model_is_followed() -> None:
    assert pl.env_var_settings(Tree.model_json_schema(), ["key_env", "branches"]) == ("key_env", "branches")


# ------------------------------------------------------------------ the assistant's view of saved runs


class FakeCore:
    """Answers the tools with a project whose runs are saved with these settings."""

    def __init__(self, schema: dict[str, Any] | None, *runs: dict[str, Any], records: bool = True) -> None:
        self.schema, self.runs, self.records = schema, runs, records

    def answer(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/project":
            gap = {
                "after": "c001",
                "before": "c002",
                "runs": [
                    {"plugin": "generate.x@1", "seed": 1, "settings": s, "outputs": [f"runs/r{i}/a.png"]}
                    for i, s in enumerate(self.runs)
                ],
            }
            cuts = [{"id": i, "src": f"cuts/{i}.png"} for i in ("c001", "c002")]
            return httpx.Response(200, json={"project": {"cuts": cuts, "gaps": [gap]}})
        if path.startswith("/runs/") and self.records:
            settings = self.runs[int(path.removeprefix("/runs/r"))]
            return httpx.Response(200, json={"pluginId": "generate.x", "seed": 1, "settings": settings})
        if path == "/plugins/generate.x" and self.schema is not None:
            return httpx.Response(200, json={"id": "generate.x", "settingsSchema": self.schema})
        return httpx.Response(404, json={"error": {"type": "NotFoundError", "message": "not found"}})

    def tool(self, name: str, **args: Any) -> tuple[dict[str, Any], str]:
        server = build_server(CoreApi("http://core", "token", httpx.MockTransport(self.answer)))
        text = str(asyncio.run(server.call_tool(name, args)).content[0].text)  # type: ignore[union-attr]
        return json.loads(text), text

    def gap(self) -> tuple[dict[str, Any], str]:
        return self.tool("get_gap", after="c001", before="c002")


SAVED = {
    "name": "PROJECTS_CHOICE",
    "in_list": ["PROJECTS_CHOICE"],
    "in_map": {"a": "PROJECTS_CHOICE"},
    "nested": {"region": "y", "token_env": "PROJECTS_CHOICE"},
    "steps": 33,
}
LEFT_OUT = ["in_list", "in_map", "name", "nested"]


@pytest.mark.parametrize("records", [True, False], ids=["run record", "the gap's own copy"])
def test_get_gap_shows_no_name_of_a_saved_run(records: bool) -> None:
    out, text = FakeCore(Forms.model_json_schema(), SAVED, records=records).gap()
    (run,) = out["recentRuns"]
    assert "PROJECTS_CHOICE" not in text
    assert run["settings"] == {"steps": 33} and run["settingsLeftOut"] == LEFT_OUT


def test_get_gap_shows_no_settings_of_a_plugin_that_is_not_installed() -> None:
    """Nothing says which of its settings are names."""
    out, text = FakeCore(None, SAVED).gap()
    assert out["recentRuns"][0]["settings"] == {} and "PROJECTS_CHOICE" not in text


def test_get_gap_shows_no_settings_of_a_plugin_that_did_not_describe_itself() -> None:
    out, text = FakeCore({"type": "object", "properties": {}}, SAVED).gap()
    assert out["recentRuns"][0]["settings"] == {} and "PROJECTS_CHOICE" not in text


def test_get_gap_shows_all_settings_of_a_plugin_without_names() -> None:
    schema = {"type": "object", "properties": {"steps": {"type": "integer"}, "text": {"type": "string"}}}
    settings = {"steps": 3, "text": "A_KEY"}
    (run,) = FakeCore(schema, settings).gap()[0]["recentRuns"]
    assert run["settings"] == settings and "settingsLeftOut" not in run


def test_compare_runs_says_that_a_name_differs_but_not_which_it_is() -> None:
    core = FakeCore(Forms.model_json_schema(), {"name": "A_KEY", "steps": 1}, {**SAVED, "steps": 2})
    out, text = core.tool("compare_runs", run_a="r0", run_b="r1")
    assert "PROJECTS_CHOICE" not in text and "A_KEY" not in text
    assert out["settings"] == {"steps": {"a": 1, "b": 2}}
    assert out["settingsLeftOut"] == LEFT_OUT and out["same"] is False
