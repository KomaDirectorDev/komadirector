"""App settings, connections and runtime secrets routes."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Annotated

import anyio
from fastapi import APIRouter, Body, Request
from pydantic import JsonValue

from .. import connections as conn
from .. import logs
from ..project import store
from ..settings import ASSISTANT_MODE_KEY, PROJECT_VIEWS_KEY
from .models import (
    RUNTIME_ENV_BODY,
    ConnectionsUpdate,
    ConnectionsView,
    ConnectionValueView,
    DiagnosticLoggingView,
    FolderRequest,
    ModeReceiptView,
    RecentProjectView,
    SecretStatusView,
    SettingsView,
)
from .route_support import (
    Auth,
    ModeRevision,
    settings_changed,
)
from .state import (
    CoreState,
    ModeReceipt,
)


def create_router(state: CoreState) -> APIRouter:
    """The app settings, Recent, connections and runtime environment routes."""
    router = APIRouter()

    def settings_view(receipt: ModeReceipt | None = None) -> SettingsView:
        revision = state.assistant.mode_revision  # read first: never newer than the values below
        # Taken before the diagnostic lock: `state.settings` takes the core lock, which a checked read
        # holds while it waits for the diagnostic lock (lock order: core, then diagnostic).
        settings = state.settings
        # The stored preference and the mode in effect, read together: under the lock a change of
        # `logging.diagnostic` stores and applies under, so the pair is never half old.
        with logs.diagnostic_lock():
            s = settings.get()
            on, source = logs.diagnostic_state()
        recent = [
            RecentProjectView(
                folder=r.folder,
                opened_at=r.opened_at.isoformat(),
                exists=(Path(r.folder) / store.PROJECT_FILE).is_file(),
            )
            for r in s.recent_projects
        ]
        return SettingsView(
            recent_projects=recent,
            values=s.values,
            diagnostic_logging=DiagnosticLoggingView(on=on, source=source),
            assistant_mode_revision=revision,
            assistant_mode_receipt=(
                ModeReceiptView(mode=receipt.mode, revision=receipt.revision) if receipt is not None else None
            ),
        )

    @router.get("/settings", dependencies=[Auth], tags=["settings"])
    def get_settings() -> SettingsView:
        """The app settings. A request that names an opening no longer open answers 409, so a mode
        read for another opening is never taken as this one's."""
        with state.guard(write=False):  # the mode receipt is read in the same snapshot as the check
            return settings_view()

    @router.put("/settings/values/{key}", dependencies=[Auth], tags=["settings"])
    def put_setting(
        key: str, value: Annotated[JsonValue, Body()], revision: ModeRevision = None
    ) -> SettingsView:
        """Stores one UI value. `assistant.mode` is the user's permission mode choice for the open
        project session: checked like `PUT /assistant/mode` (an upgrade sends
        X-Assistant-Mode-Revision) and in force at once for an agent that is running or starting.
        `logging.diagnostic` is stored and applied as one step."""
        receipt = None
        if key == ASSISTANT_MODE_KEY:
            # Every value, valid or not, is checked there.
            receipt = state.choose_assistant_mode(value, revision=revision)
        elif key == logs.DIAGNOSTIC_SETTING:
            # Stored and applied as one step, so concurrent changes cannot leave them apart (BL3). The
            # store is taken first: never the core lock inside the diagnostic lock.
            settings = state.settings
            logs.change_diagnostic_setting(lambda: settings.set_value(key, value), value)
        elif key == PROJECT_VIEWS_KEY:
            # Written from the project on screen: an operation of that opening, refused when it is no
            # longer open and, like every project change, while Save as copies.
            state.run("settings.project-views", lambda: state.settings.set_value(key, value))
        else:
            state.settings.set_value(key, value)
        settings_changed(state)
        return settings_view(receipt)

    @router.delete("/settings/values/{key}", dependencies=[Auth], tags=["settings"])
    def delete_setting(key: str) -> SettingsView:
        receipt = None
        if key == ASSISTANT_MODE_KEY:
            receipt = state.choose_assistant_mode(None)
        elif key == logs.DIAGNOSTIC_SETTING:
            settings = state.settings  # before the diagnostic lock, like the PUT
            logs.change_diagnostic_setting(lambda: settings.delete_value(key), None)
        elif key == PROJECT_VIEWS_KEY:
            # Like its PUT: an operation of the opening it was deleted from.
            state.run("settings.project-views", lambda: state.settings.delete_value(key))
        else:
            state.settings.delete_value(key)
        settings_changed(state)
        return settings_view(receipt)

    @router.post("/settings/recent/forget", dependencies=[Auth], tags=["settings"])
    def forget_recent(body: FolderRequest) -> SettingsView:
        state.settings.forget_recent(body.folder)
        settings_changed(state)
        return settings_view()

    # -------------------------------------------------------------- connections
    # Never in ASSISTANT_ROUTES: the assistant's agent cannot read or change these (a test pins it).

    def connections_view() -> ConnectionsView:
        store = state.connections
        saved = store.get()

        def value(field: conn.ValueField) -> ConnectionValueView:
            source = store.value_source(field)
            stored: str | None = getattr(saved, field)
            env = conn.VALUE_ENV[field]
            effective = os.environ.get(env) if source is conn.Source.ENV else stored
            return ConnectionValueView(env=env, value=stored, effective=effective, source=source)

        secrets_view: dict[str, SecretStatusView] = {}
        for name in conn.SECRET_NAMES:
            source = store.secret_source(name)
            secrets_view[name] = SecretStatusView(set=source is not conn.Source.NONE, source=source)
        return ConnectionsView(
            comfyui_url=value("comfyui_url"),
            comfyui_packs_dir=value("comfyui_packs_dir"),
            acp_agent_command=value("acp_agent_command"),
            secrets=secrets_view,
        )

    @router.get("/connections", dependencies=[Auth], tags=["settings"])
    def get_connections() -> ConnectionsView:
        state.connections.refresh()  # a file that could not be read so far
        return connections_view()

    @router.put("/connections", dependencies=[Auth], tags=["settings"])
    def put_connections(body: ConnectionsUpdate) -> ConnectionsView:
        changes: dict[conn.ValueField, str | None] = {
            f: getattr(body, f) for f in body.model_fields_set if f in conn.VALUE_ENV
        }
        state.connections_changed(state.connections.update(changes))
        return connections_view()

    @router.put(
        "/runtime/env",
        dependencies=[Auth],
        tags=["settings"],
        openapi_extra={"requestBody": RUNTIME_ENV_BODY},
    )
    async def put_runtime_env(request: Request) -> ConnectionsView:
        """The shell hands secrets over in memory (never written, logged or returned)."""
        # Parsed here instead of by a model: a validation error must never echo a value back.
        try:
            body = json.loads(await request.body())
        except ValueError:
            raise conn.ConnectionsError("the body must be a JSON object") from None
        if not isinstance(body, dict):
            raise conn.ConnectionsError("the body must be a JSON object")
        changed_names = await anyio.to_thread.run_sync(state.connections.set_secrets, body)
        await anyio.to_thread.run_sync(state.connections_changed, changed_names)
        await anyio.to_thread.run_sync(state.connections.refresh)
        return await anyio.to_thread.run_sync(connections_view)  # it may wait for a change of the values

    return router
