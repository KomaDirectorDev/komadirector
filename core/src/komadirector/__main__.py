"""Command line entry point: `python -m komadirector <command>`.

serve    Run the local API. The shell starts this as the core sidecar.
         - Token: environment variable KOMADIRECTOR_TOKEN (never a command-line argument, which other
           users can see in the process list). If unset, a token is generated and printed in the
           ready line (development only). The variable is removed from this process's environment
           once read, so the processes the core starts (plugins, the assistant's agent) never inherit it.
         - Binds 127.0.0.1 only. --port 0 (default) picks a free port that browsers do not
           refuse (ports.py); any other port is used as given.
         - --untitled opens a project before announcing readiness (the desktop app's launch): an
           untitled project with content left behind, else the last saved project unless the
           app setting `project.reopenLast` is false, else an untitled one. If that fails the
           core starts with no project open.
         - --reopen FOLDER (with --untitled) opens FOLDER instead: the shell restarting a crashed core
           passes the project that was open, whatever `project.reopenLast` says.
           If FOLDER no longer opens, the --untitled launch above applies.
         - --announce-project prints {"event": "project", "folder": "..." | null} on stdout after the
           ready line and after every project switch, so the shell knows what to reopen after a crash,
           and {"event": "saving", "active": true | false} when a Save as starts and ends, so the
           shell keeps the app open meanwhile.
         - --shell-stdin reads lifecycle commands on stdin, one per line: `shutdown` (the app is
           quitting: queued and running jobs are cancelled and recorded as cancelled, a Save as
           in progress may finish, then the core exits) and, with --update-shutdown (a shell that can
           install updates), `shutdown-if-idle` (an update restart: stops only when no job of the
           open project runs and no Save as copies, answering
           {"event": "shutdown-accepted" | "shutdown-busy"}).
         - When the server accepts connections it prints ONE JSON line on stdout:
             {"event": "ready", "port": 51234, "apiVersion": "..."}  (+ "token" if generated)
           The shell reads this line to learn the port. Logs go to core-<time>-<pid>.log in the log
           folder (KOMADIRECTOR_LOG_DIR, else <config dir>/logs) and, WARNING and above, to stderr,
           redacted; see logs.py and docs/logging.md. --log-level is uvicorn's own level; the app's
           level is KOMADIRECTOR_LOG_LEVEL or the `logging.level` app setting (default INFO);
           diagnostic mode is KOMADIRECTOR_LOG_DIAGNOSTIC or the `logging.diagnostic` app setting.
openapi  Write the OpenAPI spec (the UI client is generated from it).
project-schema  Write the JSON Schema of project.json (core/project.schema.json).
mcp      The app's MCP server over stdio, for an assistant agent. The agent starts it with
         KOMADIRECTOR_URL and KOMADIRECTOR_ASSISTANT_TOKEN in its environment; see assistant/mcp_server.py.
plugins  install NAME -- PIP_ARGS...: install plugins with their own dependencies into the plugin
         environment NAME (outside the core and its bundle) and register them as process plugins;
         remove NAME: delete it again. See plugins/envs.py.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import socket
import sys
import threading
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    import uvicorn

    from .api.state import CoreState

TOKEN_ENV = "KOMADIRECTOR_TOKEN"
HOST = "127.0.0.1"
LOG_SETTINGS_WAIT_SECONDS = 0.5
"""How long the read of the log settings tries a settings.json that cannot be opened."""

log = logging.getLogger("komadirector")


def _serve(args: argparse.Namespace) -> None:
    import uvicorn

    from . import __version__, logs, ports
    from .api import API_VERSION, ApiConfig, create_app, new_token

    token, generated = _take_token(new_token)
    level, diagnostic = _log_settings()
    log_file = logs.setup_logging(setting=level, diagnostic_setting=diagnostic)
    log.info(
        "core %s starting (pid %s, Python %s), %s",
        __version__,
        os.getpid(),
        sys.version.split()[0],
        f"log file {log_file.name}" if log_file else "no log file",
    )
    app = create_app(ApiConfig(token=token, allowed_origins=list(args.allow_origin)))
    # The real environment variables present now win over saved and handed-over values.
    app.state.core.connections  # noqa: B018

    try:
        sock = ports.bind_port(HOST, args.port)
    except ports.NoUsablePortError as e:
        log.error("the core cannot start: no usable port (%s)", type(e).__name__)
        raise SystemExit(f"the core cannot start: {e}") from None
    port = sock.getsockname()[1]
    app.state.core.assistant.base_url = f"http://{HOST}:{port}"
    if args.untitled:
        _open_on_launch(app.state.core, Path(args.reopen) if args.reopen else None)

    def on_ready() -> None:
        line: dict[str, object] = {"event": "ready", "port": port, "apiVersion": API_VERSION}
        if generated:
            line["token"] = token
        print(json.dumps(line), flush=True)
        if args.announce_project:
            _announce_project(app.state.core)

    config = uvicorn.Config(
        app,
        log_level=args.log_level,
        log_config=None,  # uvicorn's records go through the app's (redacting) handlers
        access_log=False,
        ws="websockets-sansio",
        timeout_graceful_shutdown=5,  # never hang on exit, whatever a connection is doing
    )

    class _CoreServer(uvicorn.Server):
        async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
            _close_open_websockets(self.server_state.connections)
            _close_listeners(self)
            await super().shutdown(sockets=sockets)

    server = _CoreServer(config)
    update_shutdown = threading.Event()

    def read_shell_commands(loop: asyncio.AbstractEventLoop, fd: int) -> None:
        # Unbuffered so a blocked daemon reader holds no interpreter I/O lock at exit.
        with open(fd, "rb", buffering=0, closefd=False) as commands:
            for command in commands:
                # `<verb> [opening]`: the opening (or `none`) the shell confirmed the command for.
                name, _, rest = command.strip().partition(b" ")
                expected = _expected_opening(rest)
                if name == b"shutdown":
                    # The app is quitting: cancel the work, then stop the server; its
                    # lifespan end waits for the cancelled jobs to be recorded and for a Save as.
                    log.info("shell asked the core to shut down (app quit)")
                    if not app.state.core.begin_shutdown(expected):
                        # Confirmed for another opening: nothing stops, the shell reconciles.
                        _reply_busy(app.state.core.shutdown_refusal, expected)
                        continue
                    loop.call_soon_threadsafe(setattr, server, "should_exit", True)
                    return
                if name != b"shutdown-if-idle" or not args.update_shutdown:
                    continue
                if app.state.core.begin_idle_shutdown(expected):
                    update_shutdown.set()
                    print('{"event":"shutdown-accepted"}', flush=True)
                    loop.call_soon_threadsafe(setattr, server, "should_exit", True)
                    return
                _reply_busy(app.state.core.shutdown_refusal, expected)

    async def serve() -> None:
        # The app's startup runs before uvicorn listens on the socket, so announce readiness only
        # once the server has started: a client that connects on the ready line must not be refused.
        task = asyncio.create_task(server.serve(sockets=[sock]))
        while not server.started:
            if task.done():
                # Uvicorn's own summary is a library record (diagnostic mode only): say it in a typed
                # record of the core's, so a default log shows why no ready line came.
                failure = None if task.cancelled() else task.exception()
                log.error(
                    "the server stopped before the core was ready (%s)",
                    type(failure).__name__ if failure is not None else "exited without an error",
                )
                break
            await asyncio.sleep(0.005)
        else:
            if args.shell_stdin:
                threading.Thread(
                    target=read_shell_commands,
                    args=(asyncio.get_running_loop(), _take_stdin()),
                    daemon=True,
                ).start()
            log.info("core ready on port %s", port)
            on_ready()
        await task

    completed = False
    try:
        asyncio.run(serve())
        completed = app.state.core.shutdown_complete
    finally:
        if not app.state.core.shutdown_complete:
            app.state.core.shutdown()
        log.info("core stopped")
    if update_shutdown.is_set() and not completed:
        raise SystemExit("the core did not complete shutdown for the update")


def _close_listeners(server: uvicorn.Server) -> None:
    """Close the listeners before `uvicorn.Server.shutdown()`, and take them off its list.

    Uvicorn closes them itself and then, after its open connections and requests have ended, waits for
    `asyncio.Server.wait_closed()`. On Windows that can last until `timeout_graceful_shutdown`: when a
    client resets its connection (a browser that ends), asyncio's proactor transport raises in
    `_call_connection_lost` before it tells the listener that the connection is gone (Python 3.12), so
    the listener counts it for ever. Uvicorn still waits for the connections and tasks it tracks itself.

    `servers` is an undocumented attribute of uvicorn. Without it this does nothing, and the wait is back.
    """
    listeners = getattr(server, "servers", None)
    if not listeners:
        return
    for listener in listeners:
        listener.close()
    server.servers = []


def _close_open_websockets(connections: Iterable[object]) -> None:
    """Close open sans-io WebSocket connections before `uvicorn.Server.shutdown()` runs.

    Uvicorn's `WebSocketsSansIOProtocol.shutdown()` sends a 1012 close frame without checking
    whether the peer already closed the connection, raising `InvalidState` and aborting
    `Server.shutdown()` before `lifespan.shutdown()` (which runs `CoreState.shutdown()`).
    """
    from websockets.exceptions import InvalidState

    for connection in list(connections):
        if getattr(connection, "close_sent", None) is not False or not hasattr(connection, "conn"):
            continue
        try:
            shutdown = getattr(connection, "shutdown", None)
            if callable(shutdown):
                shutdown()
        except InvalidState:
            log.info("websocket connection already closed during core shutdown")
            transport = getattr(connection, "transport", None)
            if transport is not None:
                transport.close()
        finally:
            with contextlib.suppress(AttributeError):
                connection.close_sent = True  # type: ignore[attr-defined]


def _expected_opening(raw: bytes) -> str | None:
    """The opening a stdin command names after its verb (None: an older shell named none)."""
    text = raw.strip().decode("ascii", "replace")
    return text or None


def _reply_busy(reason: str | None, expected: str | None) -> None:
    """Refuse a shutdown on stdout, in the existing `shutdown-busy` shape: `reason` is `stale`
    (confirmed for another opening), `saving` or `jobs`; `opening` echoes the one it named."""
    line: dict[str, object] = {"event": "shutdown-busy"}
    if reason is not None:
        line["reason"] = reason
    if expected is not None:
        line["opening"] = expected
    print(json.dumps(line), flush=True)


def _take_token(new_token: Callable[[], str]) -> tuple[str, bool]:
    """The API token from KOMADIRECTOR_TOKEN (taken out of the environment: child processes copy it, and
    it opens every route), or a new one; registered for redaction before anything can log it."""
    from . import logs

    token = os.environ.pop(TOKEN_ENV, None)
    generated = not token
    token = token or new_token()
    logs.register_secret(token)
    return token, generated


def _take_stdin() -> int:
    """Move the shell's control pipe off standard input and return its private descriptor.

    On Windows a blocking read pending on a synchronous pipe makes `DuplicateHandle` and
    `GetFileType` on that handle wait for the read, so every child process started with an
    inherited standard input (plugins, tools) would hang until the shell wrote a line. Standard
    input becomes the null device for the rest of the process and its children.
    """
    private = os.dup(sys.stdin.fileno())  # not inheritable
    null = os.open(os.devnull, os.O_RDONLY)
    try:
        os.dup2(null, sys.stdin.fileno())  # also updates the Windows standard input handle
    finally:
        os.close(null)
    log.info("shell control pipe moved off standard input")
    return private


def _log_settings() -> tuple[object, object]:
    """The `logging.level` and `logging.diagnostic` app settings (None when unreadable)."""
    from .logs import DIAGNOSTIC_SETTING, LEVEL_SETTING
    from .settings import SettingsStore

    try:
        # A short wait: the core's own store waits its full time right after, and the shell for both.
        values = SettingsStore(wait=LOG_SETTINGS_WAIT_SECONDS).get().values
    except Exception:  # unreadable settings are reported later by the settings store itself
        return None, None
    return values.get(LEVEL_SETTING), values.get(DIAGNOSTIC_SETTING)


def _announce_project(core: CoreState) -> None:
    """Tell the shell on stdout which project is open now and after every switch."""
    print_lock = threading.Lock()

    def announce(folder: Path | None) -> None:
        # Called under the core's lock: the opening read here is the one just installed.
        line = json.dumps(
            {
                "event": "project",
                "folder": str(folder) if folder is not None else None,
                "opening": core.current_opening(),
            }
        )
        with print_lock, contextlib.suppress(OSError, ValueError):  # the shell is gone: nothing to tell
            print(line, flush=True)

    def announce_saving(saving: bool) -> None:
        # While a Save as copies the project the shell keeps the app from closing.
        line = json.dumps({"event": "saving", "active": saving, "opening": core.saving_opening or "none"})
        with print_lock, contextlib.suppress(OSError, ValueError):
            print(line, flush=True)

    with core.lock:  # set_project calls the hook under this lock too, so lines follow the switches in order
        core.on_project_switched = announce
        core.on_saving_changed = announce_saving
        op = core.open_project_or_none()
        announce(op.folder if op is not None else None)


def _same_folder(a: Path, b: Path) -> bool:
    """True when `a` and `b` refer to the same folder path, normalized for case and resolution."""
    return os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(str(b)))


def _open_on_launch(core: CoreState, reopen: Path | None = None) -> None:
    """Reconcile any interrupted Save as and open the initial project on launch."""
    from . import logs
    from .project import ProjectError, store, untitled

    try:
        recovered = untitled.reconcile_save_as()
    except OSError as e:
        log.warning(
            "the journal of a Save as cannot be read (%s): kept for the next Save as or start",
            type(e).__name__,
        )
        recovered = None
    if recovered is not None:
        if recovered.completed:
            core.record_recovered_save_as(recovered)
            if reopen is None or _same_folder(reopen, recovered.source):
                log.info("opening recovered Save as target %s", recovered.target.name)
                reopen = recovered.target
        elif reopen is None and recovered.folder is not None:
            log.info("opening Save as source %s after incomplete copy", recovered.folder.name)
            reopen = recovered.folder

    if reopen is not None:
        try:
            # The project open before a crash restart: not the launch choice, which may differ.
            op = store.open_project(reopen)
            core.set_project(op)
            return
        except (ProjectError, OSError) as e:
            log.warning("could not reopen %s after a restart (%s)", reopen.name, logs.describe_error(e))
            logs.log_error_detail(log, e)
    try:
        op = untitled.open_on_launch(core.settings.project_to_reopen())
        core.set_project(op)
        if not untitled.is_untitled(op.folder):
            core.settings.touch_recent(op.folder)
    except (ProjectError, OSError) as e:
        log.warning("could not open a project at launch (%s)", logs.describe_error(e))
        logs.log_error_detail(log, e)


def _openapi(args: argparse.Namespace) -> None:
    from .api import ApiConfig, create_app, openapi_spec

    text = json.dumps(openapi_spec(create_app(ApiConfig(token="-"))), indent=2, ensure_ascii=False) + "\n"
    if args.out == "-":
        sys.stdout.write(text)
    else:
        Path(args.out).write_text(text, encoding="utf-8", newline="\n")


def _project_schema(args: argparse.Namespace) -> None:
    from .project.schema import project_json_schema

    text = json.dumps(project_json_schema(), indent=2, ensure_ascii=False) + "\n"
    if args.out == "-":
        sys.stdout.write(text)
    else:
        Path(args.out).write_text(text, encoding="utf-8", newline="\n")


def _mcp(args: argparse.Namespace) -> None:
    from .assistant.mcp_server import main as mcp_main

    mcp_main()


def _plugins(args: argparse.Namespace) -> None:
    from .plugins import envs

    try:
        if args.action == "install":
            pip_args = [a for a in args.pip_args if a != "--"]
            written = envs.install(args.name, pip_args)
            for path in written:
                print(f"registered {path.name.removesuffix('.plugin.json')} ({path})")
        else:
            removed = envs.remove(args.name)
            for path in removed:
                print(f"removed {path}")
    except envs.PluginEnvError as e:
        raise SystemExit(f"komadirector plugins {args.action}: {e}") from None


def main(argv: list[str] | None = None) -> None:
    """Parse the command line and run the chosen command (`serve`, `openapi`, `mcp`, ...).

    Args:
        argv: Command-line arguments without the program name; None reads `sys.argv`.
    """
    ap = argparse.ArgumentParser(prog="komadirector")
    sub = ap.add_subparsers(dest="command", required=True)
    s = sub.add_parser("serve", help="run the local API")
    s.add_argument("--port", type=int, default=0)
    s.add_argument("--allow-origin", action="append", default=[], help="browser origin allowed by CORS")
    s.add_argument("--log-level", default="warning")
    s.add_argument(
        "--shell-stdin", action="store_true", help="accept desktop shell lifecycle commands on stdin"
    )
    s.add_argument(
        "--update-shutdown",
        action="store_true",
        help="with --shell-stdin: also accept the update restart's shutdown-if-idle",
    )
    s.add_argument(
        "--untitled",
        action="store_true",
        help="open a project at launch (the desktop app): untitled work, else the last project",
    )
    s.add_argument(
        "--reopen",
        metavar="FOLDER",
        help="with --untitled: open FOLDER, the project open before a crash restart, if it still opens",
    )
    s.add_argument(
        "--announce-project",
        action="store_true",
        help="print a JSON line on stdout whenever the open project changes",
    )
    s.set_defaults(func=_serve)
    o = sub.add_parser("openapi", help="write the OpenAPI spec")
    o.add_argument("--out", default="openapi.json", help="file path, or - for stdout")
    o.set_defaults(func=_openapi)
    ps = sub.add_parser("project-schema", help="write the JSON Schema of project.json")
    ps.add_argument("--out", default="project.schema.json", help="file path, or - for stdout")
    ps.set_defaults(func=_project_schema)
    m = sub.add_parser("mcp", help="the app's MCP server over stdio (started by an assistant agent)")
    m.set_defaults(func=_mcp)
    pl = sub.add_parser("plugins", help="plugin environments outside the core")
    pl_sub = pl.add_subparsers(dest="action", required=True)
    pi = pl_sub.add_parser("install", help="install plugins into their own environment")
    pi.add_argument("name", help="environment name (a-z, 0-9, '.', '_', '-')")
    pi.add_argument("pip_args", nargs=argparse.REMAINDER, help="after --: what pip installs")
    pr = pl_sub.add_parser("remove", help="delete a plugin environment and its manifests")
    pr.add_argument("name")
    pl.set_defaults(func=_plugins)
    args = ap.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
