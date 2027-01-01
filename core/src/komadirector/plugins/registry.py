"""Plugin discovery and registration.

Three sources, loaded in this order (an id seen earlier wins):

1. built-in   factories handed in by the caller (the app's own plugins; the core names none)
2. installed  Python entry points in the group `komadirector.plugins`
3. folders    `*.py` files, packages and `*.plugin.json` manifests (process / remote plugins,
              see runners.py) in plugin folders (default: `<config dir>/plugins`)

What a source provides (an entry point's object, or a module's `PLUGINS` / `plugins()`):
a plugin instance, a plugin class (instantiated without arguments), a callable returning
either, or a list of those.

Loading never crashes the core: anything that fails is recorded in `registry.problems`
and shown to the user.
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
import logging
import os
import sys
import threading
import traceback
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any

from .contract import Plugin, PluginContractError, Role, check_plugin
from .describe import settings_schema, unknown_schema_extensions, warn_unknown_schema_extensions

if TYPE_CHECKING:
    from .runners import ExternalPlugin

log = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "komadirector.plugins"
PROJECT_ENTRY_POINT_GROUP = "komadirector.project_plugins"
"""Entry point group for loaders that supply project-scoped plugins for an open project folder."""
MANIFEST_SUFFIX = ".plugin.json"
"""A plugin folder file declaring a plugin that runs in its own process or remotely (runners.py)."""
LOCAL_MODULE_PREFIX = "komadirector_local_plugins"

ProjectPluginLoader = Callable[[Path], object]
"""Callable taking an open project folder and returning project-scoped plugin(s) or factories."""


class Source(StrEnum):
    BUILTIN = "builtin"
    ENTRY_POINT = "entry_point"
    FOLDER = "folder"
    PROJECT = "project"


@dataclass(frozen=True)
class Registered:
    plugin: Plugin
    source: Source
    origin: str
    """Where it came from: a factory name, `dist:entry-point`, or a file path."""


@dataclass(frozen=True)
class PluginIdentity:
    """Which plugin an id stands for, by value: a reload makes new objects of the same plugins.

    An approval of the assistant is good only for the plugin it was given for (`plugin_identity`).
    """

    source: Source
    origin: str
    version: str | None
    """None for a process or remote plugin: it is described again when its process was started again,
    which ends no approval. Whether such a job may still run is decided by `PluginFacts`."""
    workflow_hash: str | None = None
    """For a workflow pack in this process: the graph it runs; an edit does not change its version."""
    mapping_hash: str | None = None
    edits: int = 0
    """For a process or remote plugin: how often the core has written its workflow pack, or may have. The
    core cannot see the pack a job there will run, only its own writes, not those of somebody else."""


def plugin_identity(entry: Registered, edits: int = 0) -> PluginIdentity:
    """Return which plugin a registry entry is, for comparison with a later one of the same id.

    Args:
        entry: The registry entry.
        edits: How often the core has written the pack of this id (`CoreState.plugin_identity` knows it).

    Returns:
        Its source, origin and version, and the hashes of a workflow pack in this process (None when the
        pack cannot be read). For a process or remote plugin: source, origin and `edits`.
    """
    from .runners import ExternalPlugin  # imported here so plugin processes stay light
    from .workflow import is_workflow_editable

    plugin: Any = entry.plugin
    if isinstance(plugin, ExternalPlugin):
        return PluginIdentity(entry.source, entry.origin, None, edits=edits)
    if not is_workflow_editable(plugin):
        return PluginIdentity(entry.source, entry.origin, plugin.version)
    try:
        pack = plugin.read_workflow_pack(None)  # the pack the plugin holds, not the file it came from
        hashes = (pack.workflow_hash, pack.mapping_hash)
    except Exception as e:  # its jobs may still run; it only differs from the time it could be read
        log.warning("plugin %s: its workflow pack cannot be read (%s)", plugin.id, type(e).__name__)
        hashes = (None, None)
    return PluginIdentity(entry.source, entry.origin, plugin.version, *hashes)


@dataclass(frozen=True)
class LoadProblem:
    source: Source
    origin: str
    error: str
    kind: str = "invalid"
    """The failure's category for the log, taken where it happened: the exception's type name."""


@dataclass(frozen=True)
class ReloadResult:
    """Summary of a project-scoped plugin load, reload or unload."""

    changed_ids: tuple[str, ...] = ()
    problems_changed: bool = False

    @property
    def changed(self) -> bool:
        return bool(self.changed_ids) or self.problems_changed


@dataclass(frozen=True)
class StagedProject:
    """Project plugins loaded for a folder and not yet published (`PluginRegistry.load_project`).

    The caller publishes them (`publish_project`) only while they still belong to the open project,
    or drops them (`discard_staged`), so a load that finished late never replaces a newer one.
    """

    folder: Path
    plugins: dict[str, Registered]
    problems: list[LoadProblem]


@dataclass(frozen=True)
class Published:
    """What `PluginRegistry.publish_project` changed, and the entries it replaced.

    The replaced entries are left for the caller to close outside its own locks (`close_entries`).
    """

    result: ReloadResult
    replaced: list[Registered]


@dataclass
class PluginRegistry:
    """The plugins the core knows, by id, those of the open project before the others."""

    _plugins: dict[str, Registered] = field(default_factory=dict)
    _base_problems: list[LoadProblem] = field(default_factory=list, repr=False)
    _project_plugins: dict[str, Registered] = field(default_factory=dict, init=False, repr=False)
    _project_problems: list[LoadProblem] = field(default_factory=list, init=False, repr=False)
    _project_folder: Path | None = field(default=None, init=False, repr=False)
    _project_loaders: list[tuple[str, ProjectPluginLoader]] = field(
        default_factory=list, init=False, repr=False
    )
    _use_project_entry_points: bool = field(default=False, init=False, repr=False)
    _hints_seen: set[tuple[str, tuple[str, ...]]] = field(default_factory=set, init=False, repr=False)
    """The plugin ids and unknown schema hints that were looked at (`_warn_of_hints`)."""
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False, compare=False)

    # -------------------------------------------------------------- queries

    @property
    def problems(self) -> list[LoadProblem]:
        with self._lock:
            return [*self._base_problems, *self._project_problems]

    @property
    def project_folder(self) -> Path | None:
        with self._lock:
            return self._project_folder

    def get(self, plugin_id: str) -> Plugin | None:
        with self._lock:
            r = self._project_plugins.get(plugin_id) or self._plugins.get(plugin_id)
            return r.plugin if r else None

    def get_entry(self, plugin_id: str) -> Registered | None:
        with self._lock:
            return self._project_plugins.get(plugin_id) or self._plugins.get(plugin_id)

    def base_get(self, plugin_id: str) -> Plugin | None:
        """Return the base (non-project) plugin for `plugin_id`, ignoring any project override."""
        with self._lock:
            r = self._plugins.get(plugin_id)
            return r.plugin if r else None

    def entries(self) -> list[Registered]:
        with self._lock:
            merged = {**self._plugins, **self._project_plugins}
        return sorted(merged.values(), key=lambda r: r.plugin.id)

    def by_role(self, role: Role) -> list[Plugin]:
        return [r.plugin for r in self.entries() if Role(r.plugin.role) is role]

    def __contains__(self, plugin_id: object) -> bool:
        with self._lock:
            return plugin_id in self._project_plugins or plugin_id in self._plugins

    def __len__(self) -> int:
        with self._lock:
            return len(self._plugins.keys() | self._project_plugins.keys())

    # -------------------------------------------------------------- registration

    def add(self, obj: object, source: Source, origin: str) -> None:
        """Validate and register one object; record a problem instead of raising."""
        with self._lock:
            try:
                plugin = check_plugin(obj)
            except PluginContractError as e:
                self._base_problems.append(LoadProblem(source, origin, str(e), type(e).__name__))
                return
            existing = self._plugins.get(plugin.id)
            if existing:
                self._base_problems.append(
                    LoadProblem(
                        source,
                        origin,
                        f"duplicate plugin id {plugin.id!r}: already registered from "
                        f"{existing.source.value} {existing.origin}",
                        "duplicate id",
                    )
                )
                return
            self._plugins[plugin.id] = Registered(plugin, source, origin)
            self._warn_of_hints(plugin)

    def _warn_of_hints(self, plugin: Plugin) -> None:
        """Log the unknown schema hints of a plugin object in this process, once for each set of them.

        Project plugins are made anew at every reload. A process or remote plugin warns itself, each time
        it is described.
        """
        from .runners import ExternalPlugin  # imported here so plugin processes stay light

        if isinstance(plugin, ExternalPlugin):
            return
        try:
            schema = settings_schema(plugin)
            hints = (plugin.id, unknown_schema_extensions(schema))
        except Exception as e:  # its schema could be made a moment ago (`check_plugin`)
            log.warning("plugin %s: its settings schema cannot be read (%s)", plugin.id, type(e).__name__)
            return
        with self._lock:
            if hints in self._hints_seen:
                return
            self._hints_seen.add(hints)
        warn_unknown_schema_extensions(plugin.id, schema)

    def add_provided(self, provided: object, source: Source, origin: str) -> None:
        """Register whatever a source provides (see module docstring)."""
        try:
            objects = _expand(provided)
        except Exception:
            with self._lock:
                self._base_problems.append(LoadProblem(source, origin, _error_text(), _error_kind()))
            return
        for obj in objects:
            self.add(obj, source, origin)

    def load_builtin(self, factories: Iterable[Callable[[], object]]) -> None:
        for factory in factories:
            self.add_provided(factory, Source.BUILTIN, getattr(factory, "__qualname__", repr(factory)))

    def load_entry_points(self, group: str = ENTRY_POINT_GROUP) -> None:
        for ep in importlib.metadata.entry_points(group=group):
            dist = ep.dist.name if ep.dist else "?"
            origin = f"{dist}:{ep.name}"
            try:
                provided = ep.load()
            except Exception:
                with self._lock:
                    self._base_problems.append(
                        LoadProblem(Source.ENTRY_POINT, origin, _error_text(), _error_kind())
                    )
                continue
            self.add_provided(provided, Source.ENTRY_POINT, origin)

    def load_folder(self, folder: Path) -> None:
        """Load the `*.py` modules, packages (folders with `__init__.py`) and manifests in `folder`.

        A file or package that a manifest names as the target of a process plugin is loaded like any
        other, with one warning in the log.
        """
        folder = Path(folder)
        if not folder.is_dir():
            return
        loaded: list[Path] = []  # the files and packages, also those that failed to load
        declared: list[ExternalPlugin] = []
        for path in sorted(folder.iterdir()):
            if path.name.startswith((".", "_")):
                continue
            if path.is_file() and path.name.endswith(MANIFEST_SUFFIX):
                if (proxy := self._load_manifest(path)) is not None:
                    declared.append(proxy)
                continue
            if path.is_file() and path.suffix == ".py":
                target = path
            elif path.is_dir() and (path / "__init__.py").is_file():
                target = path / "__init__.py"
            else:
                continue
            origin = str(path)
            loaded.append(path)
            try:
                module = _import_file(path.stem if path.is_file() else path.name, target)
                provided = getattr(module, "PLUGINS", None) or getattr(module, "plugins", None)
                if provided is None:
                    raise PluginContractError("module defines neither PLUGINS nor plugins()")
            except Exception:
                with self._lock:
                    self._base_problems.append(
                        LoadProblem(Source.FOLDER, origin, _error_text(), _error_kind())
                    )
                continue
            self.add_provided(provided, Source.FOLDER, origin)
        _warn_of_targets_loaded_here(folder, loaded, declared)

    def _load_manifest(self, path: Path) -> ExternalPlugin | None:
        """Register the plugin a manifest declares and return it; None when the manifest is broken."""
        from .runners import load_manifest  # imported here so plugin processes stay light

        try:
            proxy = load_manifest(path)
        except Exception:
            with self._lock:
                self._base_problems.append(
                    LoadProblem(Source.FOLDER, str(path), _error_text(), _error_kind())
                )
            return None
        self.add(proxy, Source.FOLDER, str(path))
        return proxy

    # -------------------------------------------------------------- project-scoped live reload

    def register_project_loader(self, loader: ProjectPluginLoader, *, origin: str | None = None) -> None:
        """Register a loader called with the open project folder on project open and live reload."""
        label = origin if origin is not None else str(getattr(loader, "__qualname__", repr(loader)))
        with self._lock:
            self._project_loaders.append((label, loader))

    def set_project(self, folder: Path | None) -> ReloadResult:
        """Load project-scoped plugins for `folder`, or unload them when `folder` is None.

        Project-scoped plugins override base plugins with the same id while the project is open.
        Existing plugin objects held by in-flight jobs are never mutated; new jobs see the
        reloaded registry immediately. A caller that must not publish a load that finished late
        (the core, across project switches) uses `load_project` and `publish_project` instead.
        """
        if folder is None:
            return self.unload_project()
        published = self.publish_project(self.load_project(folder))
        close_entries(published.replaced)
        return published.result

    def load_project(self, folder: Path) -> StagedProject:
        """Load the project-scoped plugins of `folder` without publishing them (no lock held meanwhile)."""
        target = Path(folder)
        with self._lock:
            loaders = list(self._project_loaders)
            use_eps = self._use_project_entry_points

        new_plugins: dict[str, Registered] = {}
        new_problems: list[LoadProblem] = []

        def collect(provided: object, origin: str) -> None:
            items = provided if isinstance(provided, (list, tuple)) else [provided]
            for item in items:
                try:
                    objects = _expand(item)
                except Exception:
                    new_problems.append(LoadProblem(Source.PROJECT, origin, _error_text(), _error_kind()))
                    continue
                for obj in objects:
                    try:
                        plugin = check_plugin(obj)
                    except PluginContractError as e:
                        new_problems.append(LoadProblem(Source.PROJECT, origin, str(e), type(e).__name__))
                        continue
                    existing = new_plugins.get(plugin.id)
                    if existing is not None:
                        new_problems.append(
                            LoadProblem(
                                Source.PROJECT,
                                origin,
                                f"duplicate project plugin id {plugin.id!r}: already registered from "
                                f"{existing.source.value} {existing.origin}",
                                "duplicate id",
                            )
                        )
                        continue
                    new_plugins[plugin.id] = Registered(plugin, Source.PROJECT, origin)

        for origin, loader in loaders:
            try:
                provided = loader(target)
            except Exception:
                new_problems.append(LoadProblem(Source.PROJECT, origin, _error_text(), _error_kind()))
                continue
            collect(provided, origin)

        if use_eps:
            for ep in importlib.metadata.entry_points(group=PROJECT_ENTRY_POINT_GROUP):
                dist = ep.dist.name if ep.dist else "?"
                origin = f"{dist}:{ep.name}"
                try:
                    loader_fn = ep.load()
                    provided = loader_fn(target)
                except Exception:
                    new_problems.append(LoadProblem(Source.PROJECT, origin, _error_text(), _error_kind()))
                    continue
                collect(provided, origin)

        return StagedProject(target, new_plugins, new_problems)

    def publish_project(self, staged: StagedProject) -> Published:
        """Make `staged` the project plugins.

        The entries of another folder it replaces are returned for the caller to close
        (`close_entries`) once it holds no lock; a reload of the same folder leaves the old objects
        to the jobs that still hold them.

        Args:
            staged: The plugins `load_project` loaded.

        Returns:
            The reload result and the entries to close.
        """
        target, new_plugins, new_problems = staged.folder, staged.plugins, staged.problems
        with self._lock:
            old_folder = self._project_folder
            old_plugins = self._project_plugins
            old_problems = self._project_problems
            self._project_folder = target
            self._project_plugins = new_plugins
            self._project_problems = new_problems
        replaced = list(old_plugins.values()) if old_folder is not None and old_folder != target else []
        changed_ids = tuple(
            sorted(
                pid
                for pid in (old_plugins.keys() | new_plugins.keys())
                if pid not in old_plugins
                or pid not in new_plugins
                or old_plugins[pid].plugin is not new_plugins[pid].plugin
            )
        )
        for r in new_plugins.values():
            self._warn_of_hints(r.plugin)
        if changed_ids or new_problems:
            log.info("project plugins loaded: %s", ", ".join(sorted(new_plugins)) or "none")
        for problem in new_problems:
            _log_problem("project plugin not loaded", problem)
        return Published(
            ReloadResult(changed_ids=changed_ids, problems_changed=old_problems != new_problems), replaced
        )

    @staticmethod
    def discard_staged(staged: StagedProject) -> None:
        """Drop a load that will never be published: its plugins are closed."""
        log.info(
            "project plugins loaded for %s dropped: a newer load or switch came first", staged.folder.name
        )
        close_entries(staged.plugins.values())

    def detach_project(self) -> Published:
        """Remove the project-scoped plugins at once (a project switch), without closing them.

        The caller closes the returned entries once it holds no lock (`close_entries`), and loads the
        next project's plugins with `load_project` / `publish_project`.
        """
        with self._lock:
            old_plugins = self._project_plugins
            old_problems = self._project_problems
            self._project_plugins = {}
            self._project_problems = []
            self._project_folder = None
        return Published(
            ReloadResult(changed_ids=tuple(sorted(old_plugins)), problems_changed=bool(old_problems)),
            list(old_plugins.values()),
        )

    def reload_project(self) -> ReloadResult:
        """Re-run project plugin loaders for the currently open project folder."""
        with self._lock:
            folder = self._project_folder
        if folder is None:
            return ReloadResult()
        return self.set_project(folder)

    def register_project_plugin(self, obj: object, *, origin: str) -> Plugin:
        """Validate and atomically register/replace one project-scoped plugin."""
        plugin = check_plugin(obj)
        with self._lock:
            self._project_plugins[plugin.id] = Registered(plugin, Source.PROJECT, origin)
        self._warn_of_hints(plugin)
        return plugin

    def unregister_project_plugin(self, plugin_id: str) -> bool:
        """Remove one project-scoped plugin, restoring any base plugin with the same id."""
        with self._lock:
            removed = self._project_plugins.pop(plugin_id, None)
        return removed is not None

    def unload_project(self) -> ReloadResult:
        """Unload all project-scoped plugins and clear project load problems."""
        with self._lock:
            old_plugins = dict(self._project_plugins)
            old_problems = list(self._project_problems)
            self._project_plugins.clear()
            self._project_problems.clear()
            self._project_folder = None
        close_entries(old_plugins.values())
        return ReloadResult(
            changed_ids=tuple(sorted(old_plugins)),
            problems_changed=bool(old_problems),
        )

    def close(self) -> None:
        """Release what plugins hold (processes, connections)."""
        with self._lock:
            entries = [*self._project_plugins.values(), *self._plugins.values()]
        close_entries(entries)


def _log_problem(what: str, problem: LoadProblem) -> None:
    """The source, the file name and the problem's `kind` (set where it was caught, never read out of
    the message); the message itself (it may echo the rejected input) in diagnostic mode only."""
    log.warning("%s (%s %s): %s", what, problem.source, Path(problem.origin).name, problem.kind)
    log.warning("%s: %s", Path(problem.origin).name, problem.error, extra={"raw": True})


def _warn_of_targets_loaded_here(
    folder: Path, loaded: Sequence[Path], declared: Iterable[ExternalPlugin]
) -> None:
    """Log one warning for each file or package loaded here that is also a process plugin's target.

    It compares text only, so a target on a slow drive delays nothing, and a failure never ends discovery.

    Args:
        folder: The plugin folder.
        loaded: The files and package folders of `folder` that the core loaded, or tried to.
        declared: The plugins of the manifests in `folder`.
    """
    from .runners import ProcessPlugin  # imported here so plugin processes stay light

    try:
        ids: dict[Path, set[str]] = {}
        for plugin in declared:
            if isinstance(plugin, ProcessPlugin):
                # `plugin.folder` is `folder` with its links resolved: an absolute target may use either.
                entry = _entry_of_target(plugin.manifest.target or "", (folder, plugin.folder), loaded)
                if entry is not None:
                    ids.setdefault(entry, set()).add(plugin.id)
        for entry, names in ids.items():
            log.warning(
                "plugin %s: discovery also loads %s, the file or package of its target, in the core, where "
                "its code can read the credentials the app manages; start the file or folder name with `_` "
                "or keep it outside the plugins folder, and change `target` in the manifest to match",
                ", ".join(sorted(names)),
                entry.name,
            )
    except Exception as e:
        log.warning("cannot check which process plugins the core loads too (%s)", type(e).__name__)


def _entry_of_target(target: str, folders: Iterable[Path], loaded: Sequence[Path]) -> Path | None:
    """The entry of `loaded` that a manifest's target names or lies in, by its text alone.

    A target that reaches the entry through a link, or by another spelling than the system's case rules
    make equal (`os.path.normcase`), is not found and goes without a warning.
    """
    from .host import split_target  # imported here: the host imports this module

    spec, _, is_file = split_target(target)
    for folder in folders:
        path = _comparable(folder, spec)
        for entry in loaded:
            own = _comparable(folder, entry.name)
            if path == own or path.startswith(own + os.sep):
                return entry
    if is_file or not all(part.isidentifier() for part in spec.split(".")):
        return None
    # A module: its process looks in the manifest's folder first, there for a package before a file.
    top = spec.split(".", 1)[0]
    by_name = {entry.name: entry for entry in loaded}
    return by_name.get(top) or by_name.get(f"{top}.py")


def _comparable(folder: Path, name: str) -> str:
    """`name` in `folder` (or an absolute `name`) as text that is equal for equal paths."""
    return os.path.normcase(os.path.abspath(os.path.join(folder, name)))


def close_entries(entries: Iterable[Registered]) -> None:
    """Close the plugins of `entries` (their processes, connections); a failure is logged, not raised."""
    for r in entries:
        close = getattr(r.plugin, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                log.exception("closing plugin %s failed", r.plugin.id)


def default_plugin_folders() -> list[Path]:
    from ..settings import config_dir  # lazy: settings -> project -> plugins.contract would otherwise cycle

    return [config_dir() / "plugins"]


def discover(
    builtin: Iterable[Callable[[], object]] = (),
    *,
    entry_points: bool = True,
    folders: Sequence[Path] | None = None,
    project_loaders: Iterable[ProjectPluginLoader] = (),
) -> PluginRegistry:
    """Build a registry from all sources, in priority order."""
    registry = PluginRegistry()
    registry._use_project_entry_points = entry_points
    for loader in project_loaders:
        registry.register_project_loader(loader)
    registry.load_builtin(builtin)
    if entry_points:
        registry.load_entry_points()
    for folder in default_plugin_folders() if folders is None else folders:
        registry.load_folder(folder)
    log.info("plugins loaded: %s", ", ".join(r.plugin.id for r in registry.entries()) or "none")
    for problem in registry.problems:
        _log_problem("plugin not loaded", problem)
    return registry


# ------------------------------------------------------------------ helpers


def _expand(provided: object) -> list[object]:
    """Turn what a source provides into plugin objects."""
    if isinstance(provided, (list, tuple)):
        return [o for item in provided for o in _expand(item)]
    if isinstance(provided, type):
        return [provided()]
    if callable(provided) and not hasattr(provided, "run"):
        return _expand(provided())
    return [provided]


def _import_file(name: str, path: Path) -> ModuleType:
    module_name = f"{LOCAL_MODULE_PREFIX}.{name}"
    spec = importlib.util.spec_from_file_location(
        module_name,
        path,
        submodule_search_locations=[str(path.parent)] if path.name == "__init__.py" else None,
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot import {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return module


def _error_kind() -> str:
    """The type name of the exception being handled: a load problem's category for the log."""
    etype = sys.exc_info()[0]
    return etype.__name__ if etype else "Error"


def _error_text() -> str:
    etype, value, _ = sys.exc_info()
    last = traceback.extract_tb(sys.exc_info()[2])[-1:] if sys.exc_info()[2] else []
    where = f" ({last[0].filename}:{last[0].lineno})" if last else ""
    return f"{etype.__name__ if etype else 'Error'}: {value}{where}"
