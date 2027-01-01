"""Plugin discovery, health and settings validation routes."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Annotated, cast

from fastapi import APIRouter, Body
from pydantic import JsonValue, ValidationError

from .. import logs
from .. import plugins as pl
from ..plugins.contract import ASK_THE_AUTHOR
from ..plugins.runners import ProcessPlugin
from ..workflow_journal import WorkflowJournalError
from .models import (
    MotionLimitsView,
    MotionSizeView,
    PluginHealthView,
    PluginProblemView,
    PluginsView,
    PluginView,
    SettingsCheck,
    SettingsIssue,
)
from .route_support import (
    Auth,
    PluginNotFoundError,
)
from .state import (
    CoreState,
)

log = logging.getLogger(__name__)


def _plugin_view(r: pl.Registered, state: CoreState, overrides_base: bool, folder: Path | None) -> PluginView:
    """The view of one registry entry; `overrides_base` and `folder` were read with the entry.

    A plugin that cannot be shown is reported as unavailable, so it never takes the list of the others
    with it. The failure is logged with its traceback: it can also be an error of the core.
    """
    try:
        view = _full_view(r, state, overrides_base, folder)
        problem = pl.schema_problem(view.settings_schema)
        if problem is None:
            view.model_dump_json(by_alias=True)  # what cannot be sent fails here, not in the answer
            return view
        log.warning("plugin %s cannot be shown: its settings schema %s", r.plugin.id, problem)
        reason = f"the plugin's settings schema {problem}"
    except Exception as e:
        kind = logs.describe_error(e)
        log.warning("plugin %s cannot be shown (%s)", r.plugin.id, kind, exc_info=True)
        reason = f"the plugin's settings schema or description cannot be shown ({kind})"
    return PluginView(
        id=r.plugin.id,
        version="unknown",
        role=pl.Role(r.plugin.role),
        capabilities=[],
        source=r.source,
        origin=r.origin,
        settings_schema={"type": "object", "properties": {}},
        default_settings=None,
        runner=pl.runner_of(r.plugin),
        resource=pl.DEFAULT_RESOURCE,
        loaded=None,
        unavailable_reason=f"{reason}; {ASK_THE_AUTHOR}",
        motion_limits=None,
        model_licence=pl.ModelLicence(status="unknown"),
        overrides_base=overrides_base,
    )


def _full_view(r: pl.Registered, state: CoreState, overrides_base: bool, folder: Path | None) -> PluginView:
    """Everything a plugin says of itself, as the API shows it; raises when some of it cannot be read."""
    editable = pl.is_workflow_editable(r.plugin)
    is_project = r.source is pl.Source.PROJECT
    project_trusted: bool | None = None
    if is_project and editable and pl.runner_of(r.plugin) != pl.REMOTE:
        try:
            snap = cast(pl.WorkflowEditable, r.plugin).read_workflow_pack(None)
            project_trusted = state.trust.is_trusted(r.plugin.id, snap.workflow_hash, snap.mapping_hash)
        except Exception:
            project_trusted = False
    return PluginView(
        id=r.plugin.id,
        version=r.plugin.version,
        role=pl.Role(r.plugin.role),
        capabilities=sorted(r.plugin.capabilities),
        source=r.source,
        origin=r.origin,
        settings_schema=pl.settings_schema(r.plugin),
        default_settings=pl.default_settings(r.plugin),
        runner=pl.runner_of(r.plugin),
        resource=str(getattr(r.plugin, "resource", pl.DEFAULT_RESOURCE)),
        loaded=getattr(r.plugin, "loaded", None),
        credentials=r.plugin.credentials if isinstance(r.plugin, ProcessPlugin) else [],
        unavailable_reason=state.plugin_health.shown_reason(r.plugin),
        motion_limits=_motion_limits_view(pl.motion_limits(r.plugin)),
        model_licence=pl.model_licence(r.plugin) or pl.ModelLicence(status="unknown"),
        workflow_editable=editable,
        overrides_base=overrides_base,
        project_trusted=project_trusted,
        workflow_writable=editable and pl.supports_conditional_write(r.plugin),
        workflow_write_fenced=editable and _write_fenced(state, r.plugin, folder),
    )


def _write_fenced(state: CoreState, plugin: pl.Plugin, folder: Path | None) -> bool:
    """Whether edits of this plugin's pack wait for an unknown outcome or a reload."""
    target = pl.workflow_target(plugin)
    if target is not None:
        try:
            return state.workflow_journal.pending(target, plugin.id) is not None
        except WorkflowJournalError:
            return True  # the journal cannot be read: writes are refused, so say so
    if pl.runner_of(plugin) == pl.REMOTE:
        return False
    return state.is_refresh_fenced(plugin.id, folder)


def _motion_limits_view(limits: pl.MotionLimits | None) -> MotionLimitsView | None:
    if limits is None:
        return None
    return MotionLimitsView(
        sizes=[MotionSizeView(width=s.width, height=s.height) for s in limits.sizes],
        min_frames=limits.min_frames,
        max_frames=limits.max_frames,
        fps=limits.fps,
    )


def create_router(state: CoreState) -> APIRouter:
    """The plugin routes: registry reads under the opening check, settings validation and unload."""
    router = APIRouter()

    def overrides(registry: pl.PluginRegistry, r: pl.Registered) -> bool:
        """Under the check: whether a project-local entry replaces a base plugin of the same id."""
        return r.source is pl.Source.PROJECT and registry.base_get(r.plugin.id) is not None

    def registered(plugin_id: str, *, write: bool = False) -> tuple[pl.Registered, bool, Path | None]:
        """The plugin entry, whether it overrides a base plugin, and the open project folder, all read
        after the request's opening check from one registry state."""
        with state.guard(write=write, allow_saving=True) as op:
            registry = state.plugins
            folder = op.folder if op is not None else None
            for r in registry.entries():
                if r.plugin.id == plugin_id:
                    return r, overrides(registry, r), folder
        log.info("plugin %s not found", plugin_id)
        raise PluginNotFoundError(f"no plugin {plugin_id!r}")

    @router.get("/plugins", dependencies=[Auth], tags=["plugins"])
    def list_plugins(role: pl.Role | None = None) -> PluginsView:
        """Every registered plugin, with the open opening's project-local ones."""
        state.connections.refresh()  # before the health checks, which read the values
        with state.guard(write=False) as op:
            registry = state.plugins
            folder = op.folder if op is not None else None
            entries = [
                (r, overrides(registry, r))
                for r in registry.entries()
                if role is None or pl.Role(r.plugin.role) is role
            ]
            problems = [
                PluginProblemView(source=p.source, origin=p.origin, error=p.error) for p in registry.problems
            ]
        # In-process plugins report availability only through health(): check the stale ones side by side.
        state.plugin_health.warm(r.plugin for r, _ in entries)
        return PluginsView(
            contract_version=pl.CONTRACT_VERSION,
            known_capabilities=sorted(pl.KNOWN_CAPABILITIES),
            plugins=[_plugin_view(r, state, base, folder) for r, base in entries],
            problems=problems,
        )

    @router.get("/plugins/{plugin_id}", dependencies=[Auth], tags=["plugins"])
    def get_plugin(plugin_id: str) -> PluginView:
        r, base, folder = registered(plugin_id)
        state.plugin_health.warm([r.plugin])
        return _plugin_view(r, state, base, folder)

    @router.get("/plugins/{plugin_id}/health", dependencies=[Auth], tags=["plugins"])
    def plugin_health(plugin_id: str) -> PluginHealthView:
        plugin = registered(plugin_id)[0].plugin
        # A raising check becomes an error, never an API failure; the answer also refreshes the list's.
        h = state.plugin_health.check(plugin)
        return PluginHealthView(status=h.status, message=h.message)

    @router.post("/plugins/{plugin_id}/unload", dependencies=[Auth], tags=["plugins"])
    @state.operation("plugins.unload")
    def unload_plugin(plugin_id: str) -> PluginView:
        """Stop a process plugin's process (frees its memory); it starts again on next use."""
        r, base, folder = registered(plugin_id, write=True)
        log.info("plugin %s unloaded", plugin_id)
        close = getattr(r.plugin, "close", None)
        if callable(close):
            # Closing may stop a health check in progress, whose answer then says only that it was stopped
            # Forgotten before, that answer is not kept; forgotten again after, neither is one of a
            # check that started in between. The next plugin list checks again.
            state.plugin_health.forget(plugin_id)
            try:
                close()
            finally:
                state.plugin_health.forget(plugin_id)
        return _plugin_view(r, state, base, folder)

    @router.post("/plugins/{plugin_id}/settings/validate", dependencies=[Auth], tags=["plugins"])
    def validate_plugin_settings(
        plugin_id: str, values: Annotated[dict[str, JsonValue], Body()]
    ) -> SettingsCheck:
        plugin = registered(plugin_id)[0].plugin
        try:
            settings = pl.validate_settings(plugin, values)
        except ValidationError as e:
            issues = [
                SettingsIssue(loc=list(err["loc"]), message=err["msg"], type=err["type"])
                for err in e.errors()
            ]
            return SettingsCheck(ok=False, settings=None, issues=issues)
        return SettingsCheck(ok=True, settings=settings.model_dump(mode="json"), issues=[])

    return router
