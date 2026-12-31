"""Plugin environments outside the core: `komadirector plugins install|remove`."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, Field

from komadirector import connections as conn
from komadirector.plugins import EnvVarName, envs
from komadirector.plugins.describe import secret_env_defaults
from komadirector.plugins.registry import discover
from komadirector.plugins.runners import ProcessPlugin, load_manifest


def test_the_host_lists_the_plugins_of_its_environment() -> None:
    # The development venv has the fake plugins installed as a package with an entry point.
    plugins = envs.list_plugins(Path(sys.executable))
    fake = {p["id"]: p for p in plugins if p["target"] == "komadirector_fake:plugins"}
    assert "preprocess.fake-tone" in fake
    assert fake["preprocess.fake-tone"]["role"] == "preprocess"


class FakeCommands:
    """Stands in for venv, pip and the host: records the commands, makes the venv's python."""

    def __init__(self, listing: list[dict[str, Any]]) -> None:
        self.listing = listing
        self.commands: list[list[str]] = []

    def __call__(self, command: list[str], env: dict[str, str] | None) -> str:
        self.commands.append(command)
        if command[1:3] == ["-m", "venv"]:
            python = envs.env_python(Path(command[3]))
            python.parent.mkdir(parents=True)
            python.write_bytes(b"")
        if command[-1] == "--list":
            assert env is not None and env["PYTHONPATH"]  # the core's package, for komadirector.plugins
            return json.dumps({"plugins": self.listing, "problems": []})
        return ""


TONE = {
    "id": "preprocess.fake-tone",
    "role": "preprocess",
    "version": "1",
    "target": "komadirector_fake:plugins",
}
BLEND = {
    "id": "generate.fake-blend",
    "role": "generate",
    "version": "1",
    "target": "komadirector_fake:plugins",
}


def test_install_creates_the_environment_and_registers_process_plugins(tmp_path: Path) -> None:
    run = FakeCommands([TONE, BLEND])
    written = envs.install("fake", ["./plugins/fake"], config=tmp_path, base_python="base-python", run=run)
    env_dir = tmp_path / "plugin-envs" / "fake"
    python = envs.env_python(env_dir)
    assert run.commands[0] == ["base-python", "-m", "venv", str(env_dir)]
    assert run.commands[1][:4] == [str(python), "-m", "pip", "install"]
    assert run.commands[1][-1] == "./plugins/fake"
    assert sorted(p.name for p in written) == [
        "generate.fake-blend.plugin.json",
        "preprocess.fake-tone.plugin.json",
    ]
    manifest = json.loads(
        (tmp_path / "plugins" / "preprocess.fake-tone.plugin.json").read_text(encoding="utf-8")
    )
    assert manifest == {
        "id": "preprocess.fake-tone",
        "runner": "process",
        "python": Path("..", *python.relative_to(tmp_path).parts).as_posix(),
        "target": "komadirector_fake:plugins",
    }
    # The core loads it as a process plugin started with the environment's python.
    proxy = load_manifest(tmp_path / "plugins" / "preprocess.fake-tone.plugin.json", describe=False)
    assert isinstance(proxy, ProcessPlugin)
    assert Path(proxy._command()[0]).resolve() == python.resolve()

    # Installing again reuses the environment and drops manifests of plugins no longer provided.
    run = FakeCommands([TONE])
    envs.install("fake", ["./plugins/fake"], config=tmp_path, base_python="base-python", run=run)
    assert all(c[1:3] != ["-m", "venv"] for c in run.commands)
    assert sorted(p.name for p in (tmp_path / "plugins").iterdir()) == ["preprocess.fake-tone.plugin.json"]

    assert envs.remove("fake", config=tmp_path) == [tmp_path / "plugins" / "preprocess.fake-tone.plugin.json"]
    assert not env_dir.exists()
    assert list((tmp_path / "plugins").iterdir()) == []


def test_install_never_overwrites_another_installation(tmp_path: Path) -> None:
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    mine = plugins / "preprocess.fake-tone.plugin.json"
    mine.write_text(
        json.dumps({"id": "preprocess.fake-tone", "runner": "process", "target": "x.py"}), "utf-8"
    )
    with pytest.raises(envs.PluginEnvError, match="another installation"):
        envs.install("fake", ["pkg"], config=tmp_path, base_python="py", run=FakeCommands([TONE]))
    assert json.loads(mine.read_text(encoding="utf-8"))["target"] == "x.py"


def test_install_refuses_bad_names_and_empty_packages(tmp_path: Path) -> None:
    with pytest.raises(envs.PluginEnvError, match="bad environment name"):
        envs.install("../x", ["pkg"], config=tmp_path, run=FakeCommands([TONE]))
    with pytest.raises(envs.PluginEnvError, match="nothing to install"):
        envs.install("x", [], config=tmp_path, run=FakeCommands([TONE]))
    with pytest.raises(envs.PluginEnvError, match="provide no plugin"):
        envs.install("x", ["pkg"], config=tmp_path, base_python="py", run=FakeCommands([]))


def test_install_refuses_a_bad_listing(tmp_path: Path) -> None:
    # A broken host listing is not trusted: a bad id would write a manifest outside plugins/.
    bad_id = {**TONE, "id": "../x"}
    bad_target = {**TONE, "target": 1}
    with pytest.raises(envs.PluginEnvError, match="bad plugin listing"):
        envs.install("fake", ["pkg"], config=tmp_path, base_python="py", run=FakeCommands([bad_id]))
    with pytest.raises(envs.PluginEnvError, match="bad plugin listing"):
        envs.install("fake", ["pkg"], config=tmp_path, base_python="py", run=FakeCommands([bad_target]))
    assert not (tmp_path / "plugins").exists()


def test_a_failing_command_is_reported(tmp_path: Path) -> None:
    with pytest.raises(envs.PluginEnvError, match="failed"):
        envs.install(
            "x",
            ["pkg"],
            config=tmp_path,
            base_python=sys.executable,
            run=lambda command, env: envs._run([sys.executable, "-c", "raise SystemExit(4)"], env),
        )


def test_installed_manifests_are_discovered_as_process_plugins(tmp_path: Path) -> None:
    # A manifest written by install, pointing at a real interpreter, is registered without a problem.
    run = FakeCommands([TONE])
    envs.install("fake", ["pkg"], config=tmp_path, base_python="py", run=run)
    manifest = tmp_path / "plugins" / "preprocess.fake-tone.plugin.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["python"] = sys.executable  # the dev venv has komadirector_fake installed
    manifest.write_text(json.dumps(data), encoding="utf-8")
    registry = discover(entry_points=False, folders=[tmp_path / "plugins"])
    try:
        assert registry.problems == []
        plugin = registry.get("preprocess.fake-tone")
        assert plugin is not None and getattr(plugin, "runner", None) == "process"
    finally:
        registry.close()


# ------------------------------------------------------------------ credentials

GEMINI = conn.GEMINI_API_KEY
WANTS = {**TONE, "secretEnv": [GEMINI]}


def install_fake(config: Path, listing: list[dict[str, Any]]) -> tuple[dict[str, Any], str]:
    """Install the fake environment; returns its first manifest and what was said."""
    said: list[str] = []
    run = FakeCommands(listing)
    written = envs.install("fake", ["pkg"], config=config, base_python="py", run=run, say=said.append)
    return json.loads(written[0].read_text(encoding="utf-8")), "\n".join(said)


def edit(config: Path, **fields: Any) -> None:
    path = config / "plugins" / "preprocess.fake-tone.plugin.json"
    data = {**json.loads(path.read_text(encoding="utf-8")), **fields}
    path.write_text(json.dumps({k: v for k, v in data.items() if v is not None}), encoding="utf-8")


def test_install_lists_the_managed_credentials_a_plugin_asks_for_and_says_so(tmp_path: Path) -> None:
    """Only names the app manages: any other variable reaches the plugin without being listed."""
    wants = {**TONE, "secretEnv": [GEMINI, "OTHER_SERVICE_KEY", *conn.CORE_TOKENS]}
    manifest, said = install_fake(tmp_path, [wants, BLEND])
    assert manifest["secretEnv"] == [GEMINI]
    assert f"preprocess.fake-tone will receive {GEMINI}" in said
    assert "OTHER_SERVICE_KEY" not in said and "generate.fake-blend" not in said
    assert "secretEnv" not in json.loads(
        (tmp_path / "plugins" / "generate.fake-blend.plugin.json").read_text(encoding="utf-8")
    )


def test_installing_again_keeps_the_users_entries(tmp_path: Path) -> None:
    install_fake(tmp_path, [TONE])
    edit(tmp_path, secretEnv=["MY_OWN_KEY", conn.COMFYUI_TOKEN])
    manifest, said = install_fake(tmp_path, [TONE])
    assert manifest["secretEnv"] == ["MY_OWN_KEY", conn.COMFYUI_TOKEN]
    assert f"will receive {conn.COMFYUI_TOKEN}" in said
    assert "MY_OWN_KEY" not in said  # it could be a value pasted where a name belongs


@pytest.mark.parametrize("left", [[], ["MY_OWN_KEY"]])
def test_installing_again_does_not_bring_back_a_removed_credential(tmp_path: Path, left: list[str]) -> None:
    install_fake(tmp_path, [WANTS])
    edit(tmp_path, secretEnv=left)
    manifest, said = install_fake(tmp_path, [WANTS])
    assert manifest["secretEnv"] == left
    assert f"preprocess.fake-tone asks for {GEMINI}, but will not receive it" in said


def test_installing_again_over_a_manifest_without_the_field_says_what_it_adds(tmp_path: Path) -> None:
    """An older manifest, or one whose field the user deleted: they cannot be told apart."""
    install_fake(tmp_path, [WANTS])
    edit(tmp_path, secretEnv=None)
    manifest, said = install_fake(tmp_path, [WANTS])
    assert manifest["secretEnv"] == [GEMINI]
    assert f"preprocess.fake-tone will receive {GEMINI}" in said and "added" in said


def test_install_refuses_a_bad_credential_list(tmp_path: Path) -> None:
    with pytest.raises(envs.PluginEnvError, match="bad plugin listing"):
        install_fake(tmp_path, [{**TONE, "secretEnv": "GEMINI_API_KEY"}])


def test_the_commands_of_an_install_get_no_managed_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pip can run a package's build code, and the listing imports its plugins."""
    for name in conn.SECRET_ENV:
        monkeypatch.setenv(name, "made-up-value")
    monkeypatch.setenv("ORDINARY_SETTING", "plain")
    seen: list[dict[str, str]] = []
    fake = FakeCommands([TONE])

    def run(command: list[str], env: dict[str, str] | None) -> str:
        assert env is not None
        seen.append(env)
        return fake(command, env)

    envs.install("fake", ["pkg"], config=tmp_path, base_python="py", run=run)
    assert len(seen) == 3  # venv, pip, the listing
    for env in seen:
        assert not set(conn.SECRET_ENV) & set(env) and env["ORDINARY_SETTING"] == "plain"


class PlainSettings(BaseModel):
    api_key_env: EnvVarName = GEMINI
    label: str = "NOT_A_VARIABLE"


class NestedSettings(BaseModel):
    inner: PlainSettings = Field(default_factory=PlainSettings)
    second: EnvVarName | None = "OTHER_SERVICE_KEY"
    third: EnvVarName | None = None


def test_the_listing_reads_the_default_names_of_secret_settings() -> None:
    assert secret_env_defaults(PlainSettings.model_json_schema()) == (GEMINI,)
    assert secret_env_defaults(NestedSettings.model_json_schema()) == (GEMINI, "OTHER_SERVICE_KEY")
    listing = {p["id"]: p for p in envs.list_plugins(Path(sys.executable))}
    assert listing["generate.gemini"]["secretEnv"] == [GEMINI]
    assert listing["preprocess.fake-tone"]["secretEnv"] == []
