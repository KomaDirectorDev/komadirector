"""The core's log line about a request that ended with an error no handler knows (docs/logging.md)."""

from __future__ import annotations

import contextlib
import json
import logging
import socket
import sys
import threading
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import Depends, FastAPI, Request, WebSocket
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect

from komadirector import logs
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import CoreState
from komadirector.project.errors import ProjectError

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
# Parts of it are in messages, paths asked for and queries; none may be in a default log.
PRIVATE = "private-marker"
MESSAGE = f"C:/Users/someone/{PRIVATE}/page.png"
LINE = "unexpected error in "


@pytest.fixture(autouse=True)
def root_logging(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Restore the root logger, the hooks `setup_logging` replaces, and diagnostic mode.

    The server's loggers start as in `serve`: a test that ran a server with uvicorn's own logging set-up
    leaves them cut off from the root logger.
    """
    for name in ("uvicorn", "uvicorn.error"):
        monkeypatch.setattr(logging.getLogger(name), "propagate", True)
        monkeypatch.setattr(logging.getLogger(name), "handlers", [])
    monkeypatch.delenv(logs.DIAGNOSTIC_ENV, raising=False)
    monkeypatch.delenv(logs.LOG_LEVEL_ENV, raising=False)
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    hooks = sys.excepthook, threading.excepthook
    yield
    for handler in list(logs._installed):
        root.removeHandler(handler)
        handler.close()
    logs._installed.clear()
    root.handlers[:] = handlers
    root.setLevel(level)
    sys.excepthook, threading.excepthook = hooks
    logs._diagnostic = False
    logs._diagnostic_source = "default"


@pytest.fixture(params=[False, True], ids=["default", "diagnostic"])
def diagnostic(request: pytest.FixtureRequest) -> bool:
    """Whether the test's core logs in diagnostic mode."""
    return bool(request.param)


def start_log(folder: Path, diagnostic: bool = False) -> Path:
    path = logs.setup_logging(folder=folder, stderr=False, level=logging.DEBUG, diagnostic_setting=diagnostic)
    assert path is not None
    return path


def lines(path: Path) -> list[str]:
    """The log's lines about unexpected errors."""
    return [line for line in path.read_text(encoding="utf-8").splitlines() if LINE in line]


def core_app(state: CoreState | None = None) -> FastAPI:
    return create_app(ApiConfig(token=TOKEN, allowed_hosts=["127.0.0.1", "testserver"]), state)


@contextlib.contextmanager
def served(app: FastAPI) -> Iterator[str]:
    """`app` on a real server set up as `serve` does; its log is complete once the block has ended."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    config = uvicorn.Config(
        app, log_level="warning", log_config=None, access_log=False, ws="websockets-sansio"
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        yield f"127.0.0.1:{sock.getsockname()[1]}"
    finally:
        server.should_exit = True
        thread.join(timeout=20)
    assert not thread.is_alive()


def check(path: Path, diagnostic: bool, expected: str) -> None:
    """One line of the core in both modes, and the error's text once, in diagnostic mode only."""
    found = lines(path)
    assert len(found) == 1, found
    assert " ERROR " in found[0] and " core komadirector.api.app" in found[0]
    assert found[0].endswith(f": {LINE}{expected}"), found[0]
    text = path.read_text(encoding="utf-8")
    assert text.count("Traceback (most recent call last)") >= 1 if diagnostic else "Traceback" not in text
    told = [line for line in text.splitlines() if MESSAGE in line]
    assert len(told) == (1 if diagnostic else 0), told
    assert PRIVATE not in found[0] and "someone" not in found[0]
    if not diagnostic:
        assert PRIVATE not in text


def test_a_route_that_raises_is_logged_once_without_anything_private(
    tmp_path: Path, diagnostic: bool
) -> None:
    path = start_log(tmp_path / "logs", diagnostic)
    app = core_app()

    @app.get("/boom/{name}")
    def boom(name: str) -> None:
        raise RuntimeError(MESSAGE)

    with served(app) as host:
        answer = httpx.get(f"http://{host}/boom/{PRIVATE}-a?q={PRIVATE}-b", headers=AUTH)
    assert answer.status_code == 500
    message = "unexpected RuntimeError in the core; see the core log"
    assert answer.json() == {"error": {"type": "InternalServerError", "message": message}}
    check(path, diagnostic, "GET /boom/{name}: RuntimeError outside the core's own code")


def test_the_line_says_where_in_the_core_it_happened(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A route of the core itself, which runs in a thread; the last of the core's frames counts."""
    path = start_log(tmp_path / "logs")
    state = CoreState()

    def refused() -> None:
        raise PermissionError(13, "Permission denied", MESSAGE)

    monkeypatch.setattr(state.connections, "refresh", refused)
    with TestClient(core_app(state), raise_server_exceptions=False) as client:
        assert client.get("/connections", headers=AUTH).status_code == 500
    (line,) = lines(path)
    place = line.partition("GET /connections: PermissionError at ")[2]
    module, _, number = place.partition(":")
    assert module == "komadirector.api.settings_routes" and number.isdigit(), line
    assert PRIVATE not in path.read_text(encoding="utf-8")


def test_a_cause_is_named_with_its_place(tmp_path: Path, diagnostic: bool) -> None:
    path = start_log(tmp_path / "logs", diagnostic)
    app = core_app()

    @app.get("/boom")
    def boom() -> None:
        try:
            logs.cap(None)  # type: ignore[arg-type]
        except TypeError as e:
            raise RuntimeError(MESSAGE) from e

    with served(app) as host:
        assert httpx.get(f"http://{host}/boom", headers=AUTH).status_code == 500
    number = logs.cap.__code__.co_firstlineno + 2
    cause = f"(from TypeError at komadirector.logs:{number})"
    check(path, diagnostic, f"GET /boom: RuntimeError outside the core's own code {cause}")


def test_the_errors_of_a_group_are_named(tmp_path: Path, diagnostic: bool) -> None:
    path = start_log(tmp_path / "logs", diagnostic)
    app = core_app()

    @app.get("/boom")
    async def boom() -> None:
        raise ExceptionGroup("several", [ValueError(MESSAGE), ExceptionGroup("inner", [KeyError("x")])])

    with served(app) as host:
        assert httpx.get(f"http://{host}/boom", headers=AUTH).status_code == 500
    outside = "outside the core's own code"
    check(
        path,
        diagnostic,
        f"GET /boom: ExceptionGroup {outside} [ValueError {outside}, "
        f"ExceptionGroup {outside} [KeyError {outside}]]",
    )


def test_an_error_in_a_dependency_is_logged(tmp_path: Path, diagnostic: bool) -> None:
    path = start_log(tmp_path / "logs", diagnostic)
    app = core_app()

    def needed() -> None:
        raise LookupError(MESSAGE)

    @app.get("/boom", dependencies=[Depends(needed)])
    async def boom() -> None: ...

    with served(app) as host:
        assert httpx.get(f"http://{host}/boom", headers=AUTH).status_code == 500
    check(path, diagnostic, "GET /boom: LookupError outside the core's own code")


@pytest.mark.parametrize("known", [False, True], ids=["unknown", "known"])
def test_an_error_after_the_answer_has_begun_is_logged(tmp_path: Path, diagnostic: bool, known: bool) -> None:
    """Also one that a handler knows: it cannot answer any more."""
    path = start_log(tmp_path / "logs", diagnostic)
    app = core_app()

    async def parts() -> AsyncIterator[bytes]:
        yield b"first"
        raise (ProjectError if known else RuntimeError)(MESSAGE)

    @app.get("/boom")
    async def boom() -> StreamingResponse:
        return StreamingResponse(parts())

    with (
        served(app) as host,
        pytest.raises(httpx.RemoteProtocolError),
        httpx.stream("GET", f"http://{host}/boom", headers=AUTH) as answer,
    ):
        assert answer.status_code == 200
        answer.read()
    outside = "RuntimeError outside the core's own code"
    cause = " (from ProjectError outside the core's own code)" if known else ""
    check(path, diagnostic, f"GET /boom: {outside}{cause}")


@pytest.mark.parametrize("accepted", [False, True])
def test_an_error_in_a_websocket_route_is_logged(tmp_path: Path, diagnostic: bool, accepted: bool) -> None:
    path = start_log(tmp_path / "logs", diagnostic)
    app = core_app()

    @app.websocket("/boom/{name}")
    async def boom(ws: WebSocket, name: str) -> None:
        if accepted:
            await ws.accept()
        raise RuntimeError(MESSAGE)

    with (
        served(app) as host,
        pytest.raises(ConnectionClosed if accepted else InvalidStatus),
        connect(f"ws://{host}/boom/{PRIVATE}") as ws,
    ):
        ws.recv(timeout=10)
    check(path, diagnostic, "WebSocket /boom/{name}: RuntimeError outside the core's own code")


def test_a_client_that_went_away_is_not_an_error(tmp_path: Path, diagnostic: bool) -> None:
    path = start_log(tmp_path / "logs", diagnostic)
    app = core_app()
    begun, ended, left = threading.Event(), threading.Event(), threading.Event()

    @app.put("/upload/{name}")
    async def upload(name: str, request: Request) -> None:
        begun.set()
        try:
            await request.body()
        finally:
            ended.set()

    @app.websocket("/talk")
    async def talk(ws: WebSocket) -> None:
        await ws.accept()
        try:
            while True:
                await ws.receive_json()
        finally:
            left.set()

    with served(app) as host:
        address, _, port = host.partition(":")
        with socket.create_connection((address, int(port)), timeout=10) as client:
            head = f"PUT /upload/{PRIVATE} HTTP/1.1\r\nHost: {host}\r\nContent-Length: 100\r\n\r\n"
            client.sendall(head.encode() + b"only a part")
            assert begun.wait(10)
        assert ended.wait(10)
        with connect(f"ws://{host}/talk") as ws:
            ws.send("{}")
        assert left.wait(10)
    text = path.read_text(encoding="utf-8")
    assert " ERROR " not in text and "Traceback" not in text, text
    left_lines = [line for line in text.splitlines() if "the client went away" in line]
    assert [line.rpartition(": ")[2] for line in left_lines] == ["PUT /upload/{name}", "WebSocket /talk"]
    assert all(" DEBUG " in line for line in left_lines)
    assert PRIVATE not in text


def test_known_errors_have_no_line(tmp_path: Path) -> None:
    path = start_log(tmp_path / "logs")
    with TestClient(core_app()) as client:
        assert client.get("/project", headers=AUTH).status_code == 409
        assert client.get("/no-such-route", headers=AUTH).status_code == 404
        assert client.get("/img/cut/c001?w=-5", headers=AUTH).status_code == 422
    assert lines(path) == []


def test_an_error_without_a_route_names_no_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = start_log(tmp_path / "logs")
    app = core_app()

    async def broken(*_: Any) -> None:
        raise RuntimeError(MESSAGE)

    monkeypatch.setattr(app.router, "default", broken)
    with TestClient(app, raise_server_exceptions=False) as client:
        answer = client.request(PRIVATE, f"/{PRIVATE}", headers=AUTH)
    assert answer.status_code == 500 and PRIVATE not in json.dumps(answer.json())
    check(path, False, "(no route): RuntimeError outside the core's own code")


def test_places_end_for_loops_and_long_chains() -> None:
    first, second = ValueError("a"), KeyError("b")
    first.__cause__, second.__cause__ = second, first
    nowhere = "outside the core's own code"
    assert logs.describe_failure(first) == f"ValueError {nowhere} (from KeyError {nowhere} (from ...))"
    many = ExceptionGroup("many", [ValueError(str(i)) for i in range(5000)])
    text = logs.describe_failure(many)
    assert text.count("ValueError") == logs.MAX_FAILURE_ERRORS - 1 and text.endswith(", ...]")
    hidden = RuntimeError("c")
    hidden.__context__, hidden.__suppress_context__ = first, True  # raise ... from None
    assert logs.describe_failure(hidden) == f"RuntimeError {nowhere}"
