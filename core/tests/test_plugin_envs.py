"""Plugin environments outside the core: `komadirector plugins install|remove`."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from komadirector.plugins import envs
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
