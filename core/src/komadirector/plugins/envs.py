"""Plugin environments: plugin dependencies live outside the core and its bundle.

A plugin that needs more than the core's own dependencies (numpy, OpenCV, torch, ...) is installed
into its own virtual environment under `<config dir>/plugin-envs/<name>/`, made by the core's own
interpreter (in a bundle: the bundled runtime, so no other Python is needed), and runs there as a
process plugin. `install` creates the environment, runs pip in it, asks the environment which
plugins its packages provide (entry points `komadirector.plugins`, through `komadirector.plugins.host
--list`) and writes one manifest per plugin to `<config dir>/plugins/<id>.plugin.json`, which the
registry loads on the next discovery:

    {"id": "segment.opencv", "runner": "process",
     "python": "../plugin-envs/builtin/Scripts/python.exe", "target": "komadirector_builtin:plugins"}

The core never installs into its own environment, and a bundle stays unchanged. An environment
belongs to the interpreter that made it: after the core's Python version changes (an app update
with a new runtime), install the environment again. Command line: `python -m komadirector plugins
install|remove` (see `__main__.py`).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from .contract import ID_PATTERN
from .runners import CORE_SRC, MANIFEST_SUFFIX

ENVS_FOLDER = "plugin-envs"
NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

Runner = Callable[[list[str], dict[str, str] | None], str]
"""Runs a command (with an optional environment) and returns its stdout; raises on failure."""


class PluginEnvError(RuntimeError):
    pass


def _run(command: list[str], env: dict[str, str] | None) -> str:
    done = subprocess.run(
        command,
        env=env,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if done.returncode != 0:
        raise PluginEnvError(f"{' '.join(command[:4])} ... failed (exit {done.returncode})")
    return done.stdout


def env_python(env_dir: Path) -> Path:
    if sys.platform == "win32":
        return env_dir / "Scripts" / "python.exe"
    return env_dir / "bin" / "python"


def _folders(config: Path | None) -> tuple[Path, Path]:
    if config is None:
        from ..settings import config_dir

        config = config_dir()
    return config / ENVS_FOLDER, config / "plugins"


def _check_name(name: str) -> None:
    if not NAME_PATTERN.match(name):
        raise PluginEnvError(f"bad environment name {name!r}: use a-z, 0-9, '.', '_', '-'")


def _check_listing(plugin: dict[str, str]) -> None:
    """The host already drops plugins with a bad id, but a listing from the packages of an
    environment is still not trusted: a bad id would write a manifest outside the plugins folder."""
    id_, target = plugin.get("id"), plugin.get("target")
    if not isinstance(id_, str) or not ID_PATTERN.match(id_) or not isinstance(target, str):
        raise PluginEnvError(f"bad plugin listing: {plugin!r}")


def _manifests_of(plugins_dir: Path, env_dir: Path) -> list[Path]:
    """Manifests in `plugins_dir` whose `python` lives in `env_dir`."""
    found: list[Path] = []
    if not plugins_dir.is_dir():
        return found
    for path in sorted(plugins_dir.glob(f"*{MANIFEST_SUFFIX}")):
        try:
            python = json.loads(path.read_text(encoding="utf-8")).get("python")
        except (OSError, ValueError):
            continue
        if isinstance(python, str) and (plugins_dir / python).resolve().is_relative_to(env_dir.resolve()):
            found.append(path)
    return found


def list_plugins(python: Path, run: Runner = _run) -> list[dict[str, str]]:
    """The plugins an environment's packages provide: `id`, `role`, `version`, `target`."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(CORE_SRC)
    env["PYTHONIOENCODING"] = "utf-8"
    out = run([str(python), "-m", "komadirector.plugins.host", "--list"], env)
    listing = json.loads(out)
    for problem in listing.get("problems", []):
        print(f"KomaDirector: {problem}", file=sys.stderr)
    plugins: list[dict[str, str]] = listing["plugins"]
    return plugins


def install(
    name: str,
    pip_args: Sequence[str],
    *,
    config: Path | None = None,
    base_python: str = sys.executable,
    run: Runner = _run,
) -> list[Path]:
    """Create or update the environment `name` and write the manifests of the plugins it provides.

    `pip_args` are installed into it first. Returns the manifests written.
    """
    _check_name(name)
    if not pip_args:
        raise PluginEnvError("nothing to install")
    envs_dir, plugins_dir = _folders(config)
    env_dir = envs_dir / name
    python = env_python(env_dir)
    if not python.exists():
        run([base_python, "-m", "venv", str(env_dir)], None)
    run([str(python), "-m", "pip", "install", "--disable-pip-version-check", *pip_args], None)
    plugins = list_plugins(python, run)
    if not plugins:
        raise PluginEnvError(
            f"the packages in {env_dir} provide no plugin (entry point komadirector.plugins)"
        )
    for plugin in plugins:
        _check_listing(plugin)
    plugins_dir.mkdir(parents=True, exist_ok=True)
    ours = set(_manifests_of(plugins_dir, env_dir))
    written = []
    for plugin in plugins:
        path = plugins_dir / f"{plugin['id']}{MANIFEST_SUFFIX}"
        if path.exists() and path not in ours:
            raise PluginEnvError(f"{path} already exists and belongs to another installation")
        manifest = {
            "id": plugin["id"],
            "runner": "process",
            "python": Path(os.path.relpath(python, plugins_dir)).as_posix(),
            "target": plugin["target"],
        }
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
        written.append(path)
    for stale in ours - set(written):  # plugins the packages no longer provide
        stale.unlink()
    return written


def remove(name: str, *, config: Path | None = None) -> list[Path]:
    """Delete the environment `name` and the manifests that point into it."""
    _check_name(name)
    envs_dir, plugins_dir = _folders(config)
    env_dir = envs_dir / name
    manifests = _manifests_of(plugins_dir, env_dir)
    for path in manifests:
        path.unlink()
    if env_dir.exists():
        shutil.rmtree(env_dir)
    return manifests
