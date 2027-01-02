"""The steps of a project that came from someone else do not choose which secret a plugin reads.

A step's settings are in `project.json`. A name in them that is not the plugin's default is used only after
the user of this machine saved the step's settings in the app (`settingsSaved`).
"""

from __future__ import annotations

import functools
import json
import logging
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from direct_python import PYTHON
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
    model_validator,
)
from pydantic.alias_generators import to_camel
from test_project_opening import AUTH, TOKEN

from komadirector import plugins as pl
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import CoreState
from komadirector.jobs import JobState
from komadirector.plugins.runners import load_manifest
from komadirector.project import cuts, store

REFUSED = (400, "KeyNameNotSavedError")
KEYED, OTHER, PLAIN, ALIASED, DERIVED, FILLED, REWRITING, PREFIXED = (
    f"preprocess.{n}"
    for n in ("keyed", "other", "plain", "alias", "derived", "filled", "rewriting", "prefixed")
)
THEIRS = "SOMEONE_ELSES_CHOICE"


class Service(BaseModel):
    region: str = "x"
    token_env: pl.EnvVarName = "SERVICE_KEY"


class Quiet(BaseModel):
    """What a dump of it does not show, the plugin reads all the same."""

    key_env: pl.EnvVarName = Field("A_KEY", exclude=True)
    masked_env: pl.EnvVarName = "A_KEY"

    @field_serializer("masked_env")
    def _mask(self, value: str) -> str:
        return "***"


class Silent(BaseModel):
    quiet: Quiet = Quiet()


class Keyed(BaseModel):
    key_env: pl.EnvVarName = "A_KEY"
    spare: pl.EnvVarName | None = None
    keys: list[pl.EnvVarName] = ["A_KEY"]
    headers: dict[str, pl.EnvVarName] = Field(default_factory=lambda: {"auth": "A_KEY"})
    either: pl.EnvVarName | int = 1
    service: Service = Service()
    hidden: pl.EnvVarName = Field("A_KEY", exclude=True)
    parts: list[Service] = []
    several: set[pl.EnvVarName] = set()
    steps: int = 20
    text: str = "x"


class Plain(BaseModel):
    text: str = "x"


class Aliased(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    key_env: pl.EnvVarName = "A_KEY"
    model_name: str = "x"
    size: str = Field("s", validation_alias=AliasChoices("imageSize", "size"))


class Derived(BaseModel):
    """A plugin that makes the name from another setting."""

    account: str = "a"
    key_env: pl.EnvVarName = "a_KEY"

    @model_validator(mode="before")
    @classmethod
    def _name(cls, values: Any) -> Any:
        return {**values, "key_env": f"{values.get('account', 'a')}_KEY"}


class Filled(BaseModel):
    """A plugin that makes the name from another setting when it was left out."""

    profile: str = ""
    key_env: pl.EnvVarName | None = None

    @model_validator(mode="after")
    def _fill(self) -> Filled:
        if self.key_env is None and self.profile:
            self.key_env = f"{self.profile}_KEY".upper()
        return self


class Rewriting(BaseModel):
    """A plugin that reads the name in its own spelling."""

    key_env: pl.EnvVarName = "a_key"
    keys: list[pl.EnvVarName] = []

    @field_validator("key_env", mode="before")
    @classmethod
    def _spell(cls, value: Any) -> Any:
        return value.strip().upper() if isinstance(value, str) else value


class Prefixed(BaseModel):
    """A plugin that completes a short name."""

    key_env: pl.EnvVarName = "KEY"

    @field_validator("key_env")
    @classmethod
    def _complete(cls, value: str) -> str:
        return value if value.startswith("APP_") else f"APP_{value}"


class NoDefault(BaseModel):
    """A plugin with a setting that the user has to fill in."""

    folder: str
    needed_env: pl.EnvVarName
    key_env: pl.EnvVarName = "A_KEY"
    keys: list[pl.EnvVarName] = Field(default_factory=lambda: ["A_KEY"])


SCHEMAS = {
    "preprocess.silent": Silent,
    FILLED: Filled,
    REWRITING: Rewriting,
    PREFIXED: Prefixed,
    "preprocess.needs": NoDefault,
    KEYED: Keyed,
    OTHER: Keyed,
    PLAIN: Plain,
    ALIASED: Aliased,
    DERIVED: Derived,
}


class Step:
    """A preprocessing plugin that notes the settings it ran with; the run of a step in `fails` fails."""

    version = "1"
    role = pl.Role.PREPROCESS
    capabilities: frozenset[str] = frozenset()

    def __init__(self, plugin_id: str, desk: Desk) -> None:
        self.id, self.desk, self.settings_schema = plugin_id, desk, SCHEMAS[plugin_id]

    def health(self) -> pl.Health:
        return pl.Health.ok()

    def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
        self.desk.ran.append((self.id, settings))
        self.desk.while_running()
        if self.id in self.desk.fails:
            return pl.Result.failure("no")
        out = job.output_dir / "out.png"
        Image.new("RGB", (8, 8)).save(out)
        return pl.Result.success([out])


class Desk:
    """An open project with one cut, on a machine whose app data is in `config`."""

    def __init__(self, tmp: Path, config: Path) -> None:
        self.config = config
        self.ran: list[tuple[str, Any]] = []
        self.fails: set[str] = set()
        self.while_running: Any = lambda: None
        plugins = [functools.partial(Step, plugin_id, self) for plugin_id in SCHEMAS]
        registry = pl.discover(builtin=plugins, entry_points=False, folders=[])
        self.state = CoreState(plugins=registry)
        self.state.require_opening = False
        self.client = TestClient(
            create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), self.state), headers=AUTH
        )
        self.folder = tmp / "P"
        if not self.folder.exists():
            op = store.create(self.folder)
            image = tmp / "red.png"
            Image.new("RGB", (40, 20), "red").save(image)
            cuts.import_files(op, [image])
        self.open()

    def open(self) -> None:
        r = self.client.post("/project/open", json={"folder": str(self.folder)})
        assert r.status_code == 200, r.text

    @property
    def cut(self) -> dict[str, Any]:
        cut: dict[str, Any] = self.client.get("/project").json()["project"]["cuts"][0]
        return cut

    def receive(self, *steps: tuple[str, dict[str, Any]], **fields: Any) -> None:
        """The project as somebody else sent it: these steps are in its file when it is opened."""
        assert self.client.post("/project/close").status_code == 204
        file = self.folder / "project.json"
        project = json.loads(file.read_text(encoding="utf-8"))
        project["cuts"][0]["preprocess"] = [
            {"id": f"s{i:03d}", "pluginId": p, "settings": s, "enabled": True, **fields}
            for i, (p, s) in enumerate(steps, 1)
        ]
        file.write_text(json.dumps(project), encoding="utf-8")
        self.open()

    def put(self, *saved: int, **changes: Any) -> dict[str, Any]:
        """Send all steps, as the app does for every change; `saved`: those saved with their form."""
        steps = [
            {k: s[k] for k in ("id", "pluginId", "settings", "enabled")} | changes
            for s in self.cut["preprocess"]
        ]
        for i in saved:
            steps[i]["settingsSaved"] = True
        r = self.client.put(f"/cuts/{self.cut['id']}/preprocess", json={"steps": steps})
        assert r.status_code == 200, r.text
        body: dict[str, Any] = r.json()
        return body

    def run(self) -> tuple[int, str]:
        """Status, and the type of the error or an empty text; `message` is the error's."""
        r = self.client.post(f"/cuts/{self.cut['id']}/preprocess/run", json={"useCache": False})
        self.settled()
        error = r.json().get("error", {})
        self.message = str(error.get("message", ""))
        return r.status_code, error.get("type", "")

    def settled(self) -> list[Any]:
        while True:
            jobs = self.state.jobs.list()
            for job in jobs:
                self.state.jobs.wait(job.id, 60)
            if len(self.state.jobs.list()) == len(jobs):
                return self.state.jobs.list()

    @property
    def file(self) -> Path:
        return self.config / "key-names.json"


@pytest.fixture
def desk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Desk]:
    config = tmp_path / "config"
    monkeypatch.setenv("KOMADIRECTOR_CONFIG_DIR", str(config))
    desk = Desk(tmp_path, config)
    with desk.client:
        yield desk


NAMES: list[dict[str, Any]] = [
    {"key_env": THEIRS},
    {"spare": THEIRS},
    {"spare": "A_KEY"},  # the default of another setting
    {"keys": [THEIRS]},
    {"keys": ["A_KEY", THEIRS]},
    {"headers": {"auth": THEIRS}},
    {"headers": {"other": "A_KEY"}},
    {"either": THEIRS},
    {"service": {"token_env": THEIRS}},
    {"service": {"region": "elsewhere"}},  # the whole setting that has a name counts
    {"hidden": THEIRS},
    {"parts": [{"token_env": THEIRS}]},  # the rest of the part is the plugin's default
    {"parts": [{"region": "elsewhere"}]},
    {"several": [THEIRS, "MINE"]},
    {"quiet": {"key_env": THEIRS}},
    {"quiet": {"masked_env": THEIRS}},
]


@pytest.mark.parametrize("settings", NAMES, ids=json.dumps)
def test_a_name_from_the_project_is_refused_until_the_user_saved_the_step(
    desk: Desk, settings: dict[str, Any]
) -> None:
    desk.receive(("preprocess.silent" if "quiet" in settings else KEYED, settings))
    assert desk.run() == REFUSED
    assert desk.ran == [] and desk.settled() == []
    desk.put(0)
    assert desk.run() == (200, "")
    (setting,) = settings
    assert len(desk.ran) == 1 and setting in desk.ran[0][1].model_fields_set


@pytest.mark.parametrize(
    "settings",
    [
        {},
        {"steps": 3, "text": "anything"},
        {"key_env": "A_KEY", "keys": ["A_KEY"], "headers": {"auth": "A_KEY"}},
        {"service": {"region": "x"}},
        {"spare": None, "keys": [], "headers": {}, "either": 5},  # no name at all
    ],
    ids=json.dumps,
)
def test_defaults_and_other_settings_run_without_a_question(desk: Desk, settings: dict[str, Any]) -> None:
    desk.receive((KEYED, settings), (PLAIN, {"text": THEIRS}))
    assert desk.run() == (200, "")
    assert [p for p, _ in desk.ran] == [KEYED, PLAIN] and not desk.file.exists()


def test_the_message_says_which_step_and_setting_and_what_to_do(desk: Desk) -> None:
    desk.receive((PLAIN, {}), (KEYED, {"key_env": THEIRS, "keys": [THEIRS]}))
    assert desk.run() == REFUSED
    assert desk.ran == []  # the step before it did not run either
    assert f"step 2 ({KEYED})" in desk.message and "'key_env', 'keys'" in desk.message
    assert "Save settings" in desk.message and THEIRS not in desk.message


def test_a_step_that_is_off_is_not_checked(desk: Desk) -> None:
    desk.receive((KEYED, {"key_env": THEIRS}), enabled=False)
    assert desk.run() == (200, "") and desk.ran == []


def test_other_changes_of_the_steps_allow_nothing(desk: Desk) -> None:
    """The app sends every step for a move, a switch or a removal, and for a change in another step."""
    desk.receive((KEYED, {"key_env": THEIRS}), (PLAIN, {}))
    desk.put()
    desk.put(enabled=False)
    desk.put(1, enabled=True)
    assert desk.run() == REFUSED and not desk.file.exists()


def test_what_was_saved_holds_for_this_plugin_setting_and_value_only(desk: Desk) -> None:
    desk.receive((KEYED, {"key_env": "MINE", "keys": ["MINE", "TOO"]}))
    desk.put(0)
    assert desk.run() == (200, "")
    for plugin, settings in (
        (OTHER, {"key_env": "MINE"}),
        (KEYED, {"spare": "MINE"}),
        (KEYED, {"key_env": THEIRS}),
        (KEYED, {"keys": ["MINE"]}),
        (KEYED, {"keys": ["TOO", "MINE"]}),
    ):
        desk.receive((plugin, settings))
        assert desk.run() == REFUSED, settings


def test_the_record_is_on_this_machine_and_not_in_the_project(
    desk: Desk, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk.receive((KEYED, {"key_env": "MINE"}))
    desk.put(0)
    assert desk.run() == (200, "")
    assert "MINE" not in desk.file.read_text(encoding="utf-8")  # somebody may have pasted a key there
    project = (desk.folder / "project.json").read_text(encoding="utf-8")
    assert "settingsSaved" not in project
    assert not list(desk.folder.rglob("key-names*"))
    again = Desk(tmp_path, desk.config)  # the next start
    with again.client:
        assert again.run() == (200, "")
    elsewhere = tmp_path / "another-machine"
    monkeypatch.setenv("KOMADIRECTOR_CONFIG_DIR", str(elsewhere))
    there = Desk(tmp_path, elsewhere)
    (desk.folder / "key-names.json").write_bytes(desk.file.read_bytes())  # sent along with the project
    with there.client:
        assert there.run() == REFUSED


def test_a_project_cannot_say_that_a_step_was_saved(desk: Desk) -> None:
    desk.receive((KEYED, {"key_env": THEIRS}))
    file = desk.folder / "project.json"
    project = json.loads(file.read_text(encoding="utf-8"))
    project["cuts"][0]["preprocess"][0]["settingsSaved"] = True
    file.write_text(json.dumps(project), encoding="utf-8")
    r = desk.client.post("/project/open", json={"folder": str(desk.folder)})
    assert r.status_code == 422  # a field the format does not have
    assert not desk.file.exists()


@pytest.mark.parametrize("name", ["key_env", "keyEnv"])
def test_both_names_of_a_setting_with_an_alias_are_checked(desk: Desk, name: str) -> None:
    desk.receive((ALIASED, {name: THEIRS}))
    assert desk.run() == REFUSED and "'keyEnv'" in desk.message
    desk.put(0)
    # The form lists and sends the name in the schema only; a value under the other one was not seen.
    assert desk.run() == ((200, "") if name == "keyEnv" else REFUSED)
    desk.receive((ALIASED, {"modelName": "anything", "size": "m"}))
    assert desk.run() == (200, "")


def test_a_name_the_plugin_makes_from_another_setting_is_checked(desk: Desk) -> None:
    desk.receive((DERIVED, {"account": "b"}))
    assert desk.run() == REFUSED
    desk.receive((DERIVED, {"account": "a"}))
    assert desk.run() == (200, "")


@pytest.mark.parametrize(
    ("plugin", "settings"),
    [
        pytest.param(DERIVED, {"account": "other", "key_env": "a_KEY"}, id="instead of the one sent"),
        pytest.param(DERIVED, {"account": "other"}, id="instead of the default"),
        pytest.param(FILLED, {"profile": "other"}, id="for one left out"),
        pytest.param(PREFIXED, {"key_env": "OTHER"}, id="a longer name"),
    ],
)
def test_saving_does_not_allow_a_name_the_form_did_not_show(
    desk: Desk, plugin: str, settings: dict[str, Any]
) -> None:
    desk.receive((plugin, settings))
    for _ in range(2):
        assert desk.run() == REFUSED and desk.ran == []
        assert "Save settings cannot allow 'key_env'" in desk.message
        assert (
            "choose Save settings to allow" not in desk.message
            and "_KEY" not in desk.message
            and "APP_" not in desk.message
        )
        desk.put(0)
    assert not desk.file.exists()


@pytest.mark.parametrize(
    ("plugin", "settings"),
    [(FILLED, {"profile": "other", "key_env": "OTHER_KEY"}), (PREFIXED, {"key_env": "APP_OTHER"})],
)
def test_a_made_name_can_be_entered_in_its_own_setting(
    desk: Desk, plugin: str, settings: dict[str, Any]
) -> None:
    """What the message of the refusal says to do."""
    desk.receive((plugin, settings))
    assert desk.run() == REFUSED and "choose Save settings to allow" in desk.message
    desk.put(0)
    assert desk.run() == (200, "")


def test_the_message_tells_names_that_can_be_allowed_from_others(desk: Desk) -> None:
    desk.receive((PREFIXED, {"key_env": "KEY"}), (REWRITING, {"key_env": " mine ", "keys": ["MINE"]}))
    assert desk.run() == REFUSED and "'key_env', 'keys' name" in desk.message
    assert "cannot allow" not in desk.message


@pytest.mark.parametrize(
    ("plugin", "settings"),
    [(REWRITING, {"key_env": "a_key"}), (REWRITING, {"key_env": "A_KEY"}), (PREFIXED, {"key_env": "KEY"})],
)
def test_the_default_in_the_plugins_own_spelling_is_the_default(
    desk: Desk, plugin: str, settings: dict[str, Any]
) -> None:
    desk.receive((plugin, settings))
    assert desk.run() == (200, "") and not desk.file.exists()


def test_a_name_in_another_spelling_can_be_allowed(desk: Desk) -> None:
    desk.receive((REWRITING, {"key_env": " mine "}))
    assert desk.run() == REFUSED
    desk.put(0)
    assert desk.run() == (200, "") and desk.ran[0][1].key_env == "MINE"


def test_a_set_of_names_is_the_same_after_a_restart() -> None:
    """The order of a set's texts differs from process to process."""
    names = ["A", "B", "C", "D", "E"]
    code = (
        "import sys; sys.path[:0] = sys.argv[1:]\n"
        "from test_preprocess_key_names import KEYED, Desk, Step\n"
        "from komadirector import plugins as pl\n"
        f"step = Step(KEYED, None); parsed = pl.validate_settings(step, {{'several': {names}}})\n"
        "print(pl.chosen_key_names(step, parsed))"
    )
    seen = {
        subprocess.run(
            [PYTHON, "-c", code, *sys.path],
            env={**os.environ, "PYTHONHASHSEED": str(seed)},
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        for seed in (1, 2, 3)
    }
    assert seen == {str({"several": names})}


def test_a_refused_change_of_the_steps_saves_no_name(desk: Desk) -> None:
    step = {"id": "s001", "pluginId": KEYED, "settings": {"key_env": "MINE"}, "settingsSaved": True}
    for cut, steps in (("nocut", [step]), (desk.cut["id"], [step, step])):
        r = desk.client.put(f"/cuts/{cut}/preprocess", json={"steps": steps})
        assert r.status_code == 400 and not desk.file.exists()


def test_the_message_counts_steps_that_are_off_as_the_panel_does(desk: Desk) -> None:
    desk.receive((PLAIN, {}), (PLAIN, {}), (KEYED, {"key_env": "MINE"}))
    steps = [{k: s[k] for k in ("id", "pluginId", "settings", "enabled")} for s in desk.cut["preprocess"]]
    steps[0]["enabled"] = False
    url = f"/cuts/{desk.cut['id']}/preprocess"
    assert desk.client.put(url, json={"steps": steps}).status_code == 200
    assert desk.run() == REFUSED and f"step 3 ({KEYED})" in desk.message
    desk.client.put(url, json={"steps": [*steps[:2], {**steps[2], "settingsSaved": True}]})
    desk.while_running = lambda: desk.file.unlink(missing_ok=True)
    assert desk.run() == (200, "")
    assert f"step 3 ({KEYED})" in str(desk.settled()[-1].error)


def test_a_plugin_with_settings_without_a_default_is_checked(desk: Desk) -> None:
    """Its other defaults still count; a name without a default is always the user's to choose."""
    needed = {"folder": "x", "needed_env": "NEEDED"}
    desk.receive(("preprocess.needs", {**needed, "key_env": "A_KEY", "keys": ["A_KEY"]}))
    assert desk.run() == REFUSED and "'needed_env' name" in desk.message
    desk.put(0)
    assert desk.run() == (200, "")
    desk.receive(("preprocess.needs", {**needed, "key_env": THEIRS}))
    assert desk.run() == REFUSED and "'key_env' name" in desk.message


def test_settings_that_are_not_valid_are_saved_and_allow_nothing(desk: Desk) -> None:
    desk.receive((KEYED, {"key_env": "not a name"}), (KEYED, {"key_env": "MINE", "steps": "many"}))
    desk.put(0, 1)
    assert desk.run() == (400, "JobError") and not desk.file.exists()


@pytest.mark.parametrize("raw", [b"", b"{", b"[]", b'{"entries": 5}', b'{"entries": [{}]}'])
def test_a_broken_record_allows_nothing_and_can_be_written_again(desk: Desk, raw: bytes) -> None:
    desk.receive((KEYED, {"key_env": "MINE"}))
    desk.put(0)
    desk.file.write_bytes(raw)
    assert desk.run() == REFUSED
    desk.put(0)
    assert desk.run() == (200, "")


def test_a_record_that_cannot_be_read_allows_nothing_and_is_not_written_over(desk: Desk) -> None:
    desk.receive((KEYED, {"key_env": "MINE"}))
    desk.put(0)
    kept = desk.file.read_bytes()
    desk.file.unlink()
    desk.file.mkdir()  # reading it is refused, on every system
    assert desk.run() == REFUSED
    steps = [{"pluginId": KEYED, "settings": {"key_env": "TOO"}, "settingsSaved": True}]
    r = desk.client.put(f"/cuts/{desk.cut['id']}/preprocess", json={"steps": steps})
    assert (r.status_code, r.json()["error"]["type"]) == (500, "ProjectWriteError")
    assert desk.cut["preprocess"][0]["settings"] == {"key_env": "MINE"}  # the step was not changed either
    desk.file.rmdir()
    desk.file.write_bytes(kept)
    assert desk.run() == (200, "")


def test_a_later_step_is_checked_again_as_it_starts_and_by_retry(desk: Desk) -> None:
    desk.receive((PLAIN, {}), (KEYED, {"key_env": "MINE"}))
    desk.put(1)
    kept = desk.file.read_bytes()
    desk.while_running = lambda: desk.file.unlink(missing_ok=True)
    assert desk.run() == (200, "")
    desk.while_running = lambda: None
    failed = desk.settled()[-1]
    assert failed.state is JobState.FAILED and "Save settings" in str(failed.error)
    assert [p for p, _ in desk.ran] == [PLAIN]
    r = desk.client.post(f"/jobs/{failed.id}/retry")
    assert (r.status_code, r.json()["error"]["type"]) == REFUSED
    desk.file.write_bytes(kept)
    assert desk.client.post(f"/jobs/{failed.id}/retry").status_code == 200
    desk.settled()
    assert [p for p, _ in desk.ran] == [PLAIN, KEYED]


@pytest.mark.parametrize("settings", [{"service": {"token_env": "MINE"}}, {"keys": ["MINE"]}], ids=json.dumps)
def test_a_failed_step_the_user_saved_can_be_tried_again(desk: Desk, settings: dict[str, Any]) -> None:
    """Its job has the settings with every default filled in."""
    desk.receive((KEYED, settings))
    desk.put(0)
    desk.fails.add(KEYED)
    assert desk.run() == (200, "")
    assert desk.client.post(f"/jobs/{desk.settled()[-1].id}/retry").status_code == 200


def test_the_log_has_the_plugin_and_no_name(desk: Desk, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="komadirector")
    desk.receive((KEYED, {"key_env": THEIRS}))
    desk.run()
    desk.put(0)
    assert f"step refused: {KEYED}" in caplog.text and f"key names saved for {KEYED}" in caplog.text
    assert THEIRS not in caplog.text


PROCESS = """
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel
from komadirector.plugins import EnvVarName, Health, Result, Role


class Part(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    region: str = "x"
    token_env: EnvVarName = "PART_KEY"


class Settings(BaseModel):
    key_env: EnvVarName = "A_KEY"
    keys: list[EnvVarName] = ["A_KEY"]
    parts: list[Part] = []
    several: set[EnvVarName] = set()
    steps: int = 20


class Plugin:
    id = "preprocess.outside"
    version = "1"
    role = Role.PREPROCESS
    capabilities: frozenset[str] = frozenset()
    settings_schema = Settings

    def health(self) -> Health:
        return Health.ok()

    def run(self, job, settings, progress):
        out = job.output_dir / "out.png"
        Image.new("RGB", (8, 8)).save(out)
        read = settings.model_dump(mode="json") | {"several": sorted(settings.several)}
        return Result.success([out], data=read)


PLUGINS = [Plugin]
"""


def test_a_plugin_in_its_own_process_is_checked_too(desk: Desk, tmp_path: Path) -> None:
    (tmp_path / "outside.py").write_text(PROCESS, encoding="utf-8")
    manifest = tmp_path / "outside.plugin.json"
    target = str(tmp_path / "outside.py")
    manifest.write_text(json.dumps({"id": "preprocess.outside", "runner": "process", "target": target}))
    plugin = load_manifest(manifest)
    desk.state.plugins.add(plugin, pl.Source.FOLDER, "test")
    try:
        desk.receive(("preprocess.outside", {"steps": 3, "key_env": "A_KEY"}))
        assert desk.run() == (200, "")
        part = {"region": "x", "token_env": THEIRS}
        for settings, read in (
            ({"key_env": THEIRS}, THEIRS),
            ({"keys": [THEIRS]}, [THEIRS]),
            ({"parts": [{"tokenEnv": THEIRS}]}, [part]),
            ({"several": ["D", "B", "C", "A"]}, ["A", "B", "C", "D"]),
        ):
            desk.receive(("preprocess.outside", settings))
            assert desk.run() == REFUSED
            desk.put(0)
            plugin.close()  # it starts again, with another order of a set's texts
            assert desk.run() == (200, "")
            (setting,) = settings
            assert desk.settled()[-1].data[setting] == read
    finally:
        plugin.close()
