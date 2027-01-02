"""Hosts one plugin in its own process: `python -m komadirector.plugins.host <target> [--id ID]`.

`--list` instead prints, as one JSON object, the plugins this environment's entry points provide
and the target of each (used by `envs.install`).

`<target>` is `package.module:attr`, `path/to/file.py[:attr]` or a package folder; it provides
plugins the same way a plugin folder does (an instance, class, factory or list; for a file or
folder without `:attr`, its `PLUGINS` or `plugins()`).

Protocol (JSON lines; requests on stdin, replies on stdout; logs on stderr):

    -> {"op": "describe"}                      <- {"ok": true, "value": {...describe...}}
    -> {"op": "health"}                        <- {"ok": true, "value": {"status", "message"}}
    -> {"op": "validate", "settings": {...}}   <- {"ok": true, "value": {"ok", "settings", "issues"}}
    -> {"op": "run", "job": {...}, "settings": {...}}
                                               <- {"event": "progress", "fraction", "message"} ...
                                               <- {"ok": true, "value": {...result...}}
                                                  or {"ok": false, "cancelled": true}
    -> {"op": "cancel"}                        (while a run is in progress; no reply)
    -> {"op": "exit"}                          (or end of stdin; a run in progress is stopped and
                                                gets no reply, so the core sees it fail, not cancel)

`validateLocal` and `runLocal` are `validate` and `run` for a job that nobody agreed to as an external one.
They carry `"localOnly": {...}`: the facts (`describe.described_facts`) for which the core took the job as one
that stays on this computer. The facts are compared with the plugin as it is now before it does anything, and
for a run again after its settings are rebuilt (the plugin's own code does that), right before `run`. When
they differ the reply is {"ok": false, "changed": true, "error": "..."} and the core's description of the
plugin is out of date. Every reply to these two has `"localOnly": true`: this host keeps to the limit. They
have names of their own so that an older host, which knows no limit, rejects them instead of doing the work.

A request that fails replies {"ok": false, "error": "..."}. Anything the plugin prints goes to
stderr, so it cannot break the protocol.

A request may carry an `"id"`; every reply and progress event for it carries the same `"id"`.
That lets the core ask for `health` or `validate` while a `run` is still going.
"""

from __future__ import annotations

import argparse
import importlib
import importlib.metadata
import json
import logging
import os
import sys
import threading
import traceback
from pathlib import Path
from typing import IO, Any

from . import wire
from .contract import Cancelled, Plugin, Progress, check_plugin
from .describe import secret_env_defaults, settings_schema
from .registry import ENTRY_POINT_GROUP, _expand, _import_file


def split_target(target: str) -> tuple[str, str, bool]:
    """Split a manifest's `target` without looking at the disk.

    Args:
        target: `package.module:attr`, `path/to/file.py[:attr]` or a package folder.

    Returns:
        The path or module, the attribute (empty when none is given), and whether the first is a file's
        path. When it is not, it is a folder if there is one of that name, else a module.
    """
    spec, _, attr = target.partition(":") if not _is_windows_drive(target) else _split_drive(target)
    return spec, attr, Path(spec).suffix == ".py"


def load_target(target: str, plugin_id: str | None = None) -> Plugin:
    """Import what a manifest's `target` names and return its plugin.

    Args:
        target: The target (`split_target`); a relative path or a module is looked for in the working folder.
        plugin_id: The id to pick when the target provides several plugins.

    Returns:
        The one plugin that matches.

    Raises:
        LookupError: If the target provides no plugin, or not exactly one that matches.
    """
    spec, attr, is_file = split_target(target)
    path = Path(spec)
    if is_file or path.is_dir():
        module = _import_file(
            path.stem if path.is_file() else path.name, path if path.is_file() else path / "__init__.py"
        )
    else:
        module = importlib.import_module(spec)
    if attr:
        provided = getattr(module, attr)
    else:
        provided = getattr(module, "PLUGINS", None) or getattr(module, "plugins", None)
        if provided is None:
            raise LookupError(f"{target} defines neither PLUGINS nor plugins()")
    plugins = [check_plugin(o) for o in _expand(provided)]
    if plugin_id:
        plugins = [p for p in plugins if p.id == plugin_id]
    if len(plugins) != 1:
        found = ", ".join(p.id for p in plugins) or "none"
        wanted = f" with id {plugin_id}" if plugin_id else ""
        raise LookupError(f"{target} must provide exactly one plugin{wanted}; found {found}")
    return plugins[0]


def list_entry_points() -> dict[str, list[Any]]:
    """The plugins the entry points (`komadirector.plugins`) of this environment provide.

    Each comes with the target that hosts it (`envs.py`) and the variables its secret settings name by
    default. Broken entry points are listed as problems.
    """
    plugins: list[dict[str, Any]] = []
    problems: list[str] = []
    for ep in importlib.metadata.entry_points(group=ENTRY_POINT_GROUP):
        try:
            found = [check_plugin(o) for o in _expand(ep.load())]
        except Exception as e:
            problems.append(f"{ep.value}: {type(e).__name__}: {e}")
            continue
        plugins.extend(
            {
                "id": p.id,
                "role": str(p.role),
                "version": p.version,
                "target": ep.value,
                "secretEnv": list(secret_env_defaults(settings_schema(p))),
            }
            for p in found
        )
    return {"plugins": plugins, "problems": problems}


def _is_windows_drive(target: str) -> bool:
    return len(target) > 2 and target[1] == ":" and target[2] in "/\\"


def _split_drive(target: str) -> tuple[str, str, str]:
    drive, rest = target[:2], target[2:]
    spec, sep, attr = rest.partition(":")
    return drive + spec, sep, attr


LOCAL_OPS = {"validateLocal": "validate", "runLocal": "run"}
"""The requests that are held to the facts they carry, and what each does when the plugin has them."""


class Host:
    def __init__(self, plugin: Plugin, out: IO[str]) -> None:
        self.plugin = plugin
        self._out = out
        self._write_lock = threading.Lock()
        self._cancel: threading.Event | None = None
        self._run_thread: threading.Thread | None = None
        self._exiting = False

    def send(self, message: dict[str, Any]) -> None:
        with self._write_lock:
            self._out.write(json.dumps(message, ensure_ascii=False) + "\n")
            self._out.flush()

    def handle(self, request: dict[str, Any]) -> bool:
        """Handle one request; False to exit."""
        op = request.get("op")
        tag = {"id": request["id"]} if "id" in request else {}
        if op == "exit":
            return False
        if op == "cancel":
            if self._cancel is not None:
                self._cancel.set()
            return True
        limited = isinstance(op, str) and op in LOCAL_OPS
        if isinstance(op, str) and limited:
            op = LOCAL_OPS[op]
            tag["localOnly"] = True
            if not self._as_approved(request, tag):
                return True
        if op == "run":
            if self._run_thread is not None and self._run_thread.is_alive():
                self.send({**tag, "ok": False, "error": "a run is already in progress"})
                return True
            self._cancel = threading.Event()
            self._run_thread = threading.Thread(
                target=self._run, args=(request, self._cancel, tag, limited), daemon=True
            )
            self._run_thread.start()
            return True
        try:
            if op == "describe":
                value: Any = wire.describe(self.plugin)
            elif op == "health":
                value = wire.health_to_wire(self.plugin.health())
            elif op == "validate":
                value = wire.validation_to_wire(self.plugin, request.get("settings") or {})
            else:
                raise ValueError(f"unknown op {op!r}")
            self.send({**tag, "ok": True, "value": value})
        except Exception as e:
            self.send({**tag, "ok": False, "error": f"{type(e).__name__}: {e}"})
        return True

    def _as_approved(self, request: dict[str, Any], tag: dict[str, Any]) -> bool:
        """Whether the plugin is still what a local-only request was let through for; if not, says so.

        An error while reading the plugin counts as no.
        """
        try:
            if wire.live_facts(self.plugin) == request.get("localOnly"):
                return True
        except Exception:
            traceback.print_exc(file=sys.stderr)
        error = "the plugin is not what the job was let through for"
        self.send({**tag, "ok": False, "changed": True, "error": error})
        return False

    def _run(
        self, request: dict[str, Any], cancel: threading.Event, tag: dict[str, Any], limited: bool
    ) -> None:
        try:
            job = wire.job_from_wire(request["job"])
            settings = wire.settings_from_wire(self.plugin, request.get("settings") or {})
            progress = Progress(
                lambda f, m: self.send({**tag, "event": "progress", "fraction": f, "message": m}), cancel
            )
            if limited and not self._as_approved(request, tag):  # rebuilding the settings ran its code
                return
            result = self.plugin.run(job, settings, progress)
            self.send({**tag, "ok": True, "value": wire.result_to_wire(result)})
        except Cancelled:
            # Stopped because the host is exiting, not because the core asked: send nothing, so the
            # core reports the run as "exited during the run" rather than as a user cancellation.
            if not self._exiting:
                self.send({**tag, "ok": False, "cancelled": True})
        except Exception as e:
            traceback.print_exc(file=sys.stderr)
            self.send({**tag, "ok": False, "error": f"{type(e).__name__}: {e}"})

    def serve(self, lines: IO[str]) -> None:
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                request = json.loads(line)
            except json.JSONDecodeError as e:
                self.send({"ok": False, "error": f"bad request: {e}"})
                continue
            if not self.handle(request):
                break
        self._exiting = True
        if self._cancel is not None:
            self._cancel.set()


def _private_stdin() -> IO[str]:
    """The protocol's input on a private descriptor; the process's standard input becomes NUL.

    On Windows a thread blocked reading a pipe makes other calls on that pipe wait, and a native
    library's C runtime queries the standard handles while its DLL loads (`GetFileType`). With the
    main thread waiting for the next request on stdin, a plugin importing numpy in `run` hung until
    another request arrived. The duplicate is the same pipe, but no library looks at it.
    """
    private = os.dup(0)
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)  # also points the Windows standard input handle at NUL
    os.close(null)
    sys.stdin = open(0, encoding="utf-8", closefd=False)  # noqa: SIM115 - lives as long as the process
    return open(private, encoding="utf-8")  # the protocol stream, read until exit


def main(argv: list[str] | None = None) -> int:
    """Host the plugin named on the command line, or list this environment's plugins (`--list`)."""
    parser = argparse.ArgumentParser(prog="python -m komadirector.plugins.host")
    parser.add_argument("target", nargs="?")
    parser.add_argument("--id", dest="plugin_id")
    parser.add_argument(
        "--list", action="store_true", help="print the plugins this environment's entry points provide"
    )
    args = parser.parse_args(argv)
    if args.list:
        sys.stdout.write(json.dumps(list_entry_points()) + "\n")
        return 0
    if not args.target:
        parser.error("a target is required")
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    protocol_out = sys.stdout
    sys.stdout = sys.stderr  # plugin prints must not reach the protocol stream
    # The plugin's own logging goes to stderr, which the core logs with the plugin's id, only in
    # diagnostic mode, as raw output. The level name comes first so the core keeps it; the core adds the
    # time and redacts the line. The level is the core's resolved one (`logs.child_environment`).
    from ..logs import LOG_LEVEL_ENV, parse_level

    logging.basicConfig(
        stream=sys.stderr,
        level=parse_level(os.environ.get(LOG_LEVEL_ENV)) or logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )
    protocol_in = _private_stdin() if sys.platform == "win32" else sys.stdin
    try:
        plugin = load_target(args.target, args.plugin_id)
    except Exception as e:
        traceback.print_exc(file=sys.stderr)
        protocol_out.write(
            json.dumps({"ok": False, "fatal": True, "error": f"{type(e).__name__}: {e}"}) + "\n"
        )
        protocol_out.flush()
        return 2
    Host(plugin, protocol_out).serve(protocol_in)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
