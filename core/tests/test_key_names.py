"""A project does not choose which environment variable a plugin reads as its key.

`env_var_settings` is the one place that says which settings are or contain such a name. The assistant's
tools leave them out of the saved runs and the records of changes they show.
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
from komadirector.project.migrations import CURRENT_VERSION
from komadirector.project.model import Cut, Project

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

    def tool(self, name: str, **args: Any) -> tuple[Any, str]:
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


class TwoPlugins(FakeCore):
    """Two runs, each of a plugin of its own."""

    def __init__(self, *runs: tuple[type[BaseModel], dict[str, Any]]) -> None:
        super().__init__(None, *(settings for _, settings in runs))
        self.models = [model for model, _ in runs]

    def answer(self, request: httpx.Request) -> httpx.Response:
        kind, _, name = request.url.path.removeprefix("/").partition("/")
        index = int(name[-1])
        if kind == "runs":
            run = {"pluginId": f"generate.p{index}", "seed": 1, "settings": self.runs[index]}
            return httpx.Response(200, json=run)
        return httpx.Response(200, json={"settingsSchema": self.models[index].model_json_schema()})

    def compare(self) -> tuple[dict[str, Any], str]:
        return self.tool("compare_runs", run_a="r0", run_b="r1")


class Sampler(BaseModel):
    steps: int = 20
    sampler: str = "euler"


class Blend(BaseModel):
    noise: float = 0.1
    steps: int = 10


def test_compare_runs_shows_the_settings_only_one_of_two_plugins_has() -> None:
    out, _ = TwoPlugins(
        (Sampler, {"steps": 20, "sampler": "euler"}), (Blend, {"steps": 10, "noise": 0.1})
    ).compare()
    assert out["settings"] == {
        "noise": {"a": None, "b": 0.1},
        "sampler": {"a": "euler", "b": None},
        "steps": {"a": 20, "b": 10},
    }
    assert "settingsLeftOut" not in out


@pytest.mark.parametrize("swap", [False, True])
def test_compare_runs_shows_no_name_that_one_of_two_plugins_has(swap: bool) -> None:
    runs = [(Forms, SAVED), (Blend, {"steps": 10, "noise": 0.1})]
    out, text = TwoPlugins(*(reversed(runs) if swap else runs)).compare()
    assert "PROJECTS_CHOICE" not in text
    assert sorted(out["settings"]) == ["noise", "steps"] and out["settingsLeftOut"] == LEFT_OUT


def test_settings_recorded_by_another_name_are_shown_when_the_plugin_has_no_key_names() -> None:
    """Runs hold the names of the fields, the schema lists their aliases."""

    class Camel(BaseModel):
        model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)
        guidance_scale: float = 7.0

    (run,) = FakeCore(Camel.model_json_schema(), {"guidance_scale": 3.0}).gap()[0]["recentRuns"]
    assert run["settings"] == {"guidance_scale": 3.0} and "settingsLeftOut" not in run


class ChangingCore(FakeCore):
    """Also makes a generation, and has records of the changes an agent made."""

    def __init__(self, schema: dict[str, Any] | None, *records: dict[str, Any]) -> None:
        super().__init__(schema)
        self.changes = records

    def answer(self, request: httpx.Request) -> httpx.Response:
        call = (request.method, request.url.path)
        if call == ("GET", "/project"):
            cuts = [Cut(id=i, src=f"cuts/{i}.png") for i in ("c001", "c002")]
            project = Project(version=CURRENT_VERSION, cuts=cuts).model_dump(mode="json", by_alias=True)
            return httpx.Response(200, json={"project": project})
        if call == ("POST", "/assistant/approve"):
            return httpx.Response(200, json={"granted": True, "grant": "g"})
        if call == ("POST", "/jobs"):
            return httpx.Response(200, json={"id": "r1"})
        if call == ("GET", "/jobs/r1"):
            job = {"id": "r1", "state": "succeeded", "seed": 1, "outputs": ["runs/r1/a.png"]}
            return httpx.Response(200, json=job)
        if call == ("POST", "/assistant/records"):
            return httpx.Response(200, json=self.changes[-1])
        if call == ("GET", "/assistant/records"):
            return httpx.Response(200, json={"records": list(self.changes)})
        if call == ("GET", "/plugins/generate.x") and self.schema is not None:
            plugin = {"id": "generate.x", "capabilities": [], "settingsSchema": self.schema}
            return httpx.Response(200, json=plugin)
        return super().answer(request)

    def generate(self) -> tuple[dict[str, Any], str]:
        return self.tool("generate_candidates", after="c001", before="c002", plugin_id="generate.x")


def change(tool: str = "generate_candidates", **args: Any) -> dict[str, Any]:
    """The record of a change whose settings differ from a saved run in every one of `SAVED`."""
    return {
        "tool": tool,
        "args": args,
        "baseRun": "r0",
        "settingsDiff": {k: {"before": v, "after": None} for k, v in SAVED.items()},
    }


def test_generate_candidates_says_that_a_name_changed_but_not_from_which() -> None:
    out, text = ChangingCore(Forms.model_json_schema(), change(plugin="generate.x")).generate()
    assert "PROJECTS_CHOICE" not in text
    assert out["changedSettings"] == {"steps": {"from": 33, "to": None}}
    assert out["settingsLeftOut"] == LEFT_OUT and out["comparedWith"] == "r0"


def test_generate_candidates_shows_all_changes_of_a_plugin_without_names() -> None:
    schema = {"type": "object", "properties": {k: {"type": "string"} for k in SAVED}}
    out, _ = ChangingCore(schema, change(plugin="generate.x")).generate()
    assert out["changedSettings"] == {k: {"from": v, "to": None} for k, v in SAVED.items()}
    assert "settingsLeftOut" not in out


def test_list_changes_shows_no_name_in_the_arguments_or_the_differences() -> None:
    record = change(plugin="generate.x", seed=3, settings=SAVED)
    ((shown,), text) = ChangingCore(Forms.model_json_schema(), record).tool("list_changes")
    assert "PROJECTS_CHOICE" not in text
    assert shown == {
        **record,
        "args": {"plugin": "generate.x", "seed": 3, "settings": {"steps": 33}},
        "settingsDiff": {"steps": {"before": 33, "after": None}},
        "settingsLeftOut": LEFT_OUT,
    }


@pytest.mark.parametrize(
    "record",
    [
        pytest.param(change(plugin="generate.gone", settings=SAVED), id="a plugin that is not installed"),
        pytest.param(change(settings=SAVED), id="no plugin"),
        pytest.param(change(plugin=["generate.x"], settings=SAVED), id="a plugin that is no id"),
        pytest.param(change("a tool of someone else", settings=SAVED), id="an unknown tool"),
    ],
)
def test_list_changes_shows_no_settings_it_cannot_tell_about(record: dict[str, Any]) -> None:
    """Records are files of the project, so they need not be what this app wrote."""
    ((shown,), text) = ChangingCore(Forms.model_json_schema(), record).tool("list_changes")
    assert "PROJECTS_CHOICE" not in text
    assert shown["settingsDiff"] == {} and shown["settingsLeftOut"] == sorted(SAVED)


def test_list_changes_shows_only_an_intents_fields_in_the_record_of_an_intent() -> None:
    ((shown,), text) = ChangingCore(Forms.model_json_schema(), change("set_intent")).tool("list_changes")
    assert "PROJECTS_CHOICE" not in text
    assert list(shown["settingsDiff"]) == ["steps"] and shown["settingsLeftOut"] == LEFT_OUT


def test_list_changes_leaves_out_settings_that_are_no_object() -> None:
    record = {**change(plugin="generate.x", settings=["PROJECTS_CHOICE"]), "settingsDiff": {}}
    ((shown,), text) = ChangingCore(Forms.model_json_schema(), record).tool("list_changes")
    assert "PROJECTS_CHOICE" not in text and shown["settingsLeftOut"] == ["settings"]


def test_list_changes_shows_an_intent_and_other_changes_as_they_are() -> None:
    fields = ("description", "steps", "camera", "keep", "avoid", "keyIds")
    intent = {
        "tool": "set_intent",
        "args": {"after": "c001", "before": "c002", "intent": {"camera": "pan"}},
        "settingsDiff": {k: {"before": "", "after": "pan"} for k in fields},
    }
    prompt = {"tool": "set_gap_prompt", "args": {"text": "rain"}, "settingsDiff": {}}
    assert ChangingCore(None, intent, prompt).tool("list_changes")[0] == [intent, prompt]
