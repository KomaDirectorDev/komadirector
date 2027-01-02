"""The core's log line about a request that ended with an error no handler knows (docs/logging.md)."""

from __future__ import annotations

import contextlib
import json
import logging
import socket
import sys
import threading
import time
import types
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import Depends, FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response, StreamingResponse
from fastapi.testclient import TestClient
from pydantic_core import PydanticSerializationError
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect

from komadirector import logs
from komadirector.api import ApiConfig, create_app
from komadirector.api import app as app_module
from komadirector.api.state import CoreState
from komadirector.project.errors import CorruptProjectError, ProjectError

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
# Parts of it are in messages, paths asked for and queries; none may be in a default log.
PRIVATE = "private-marker"
MESSAGE = f"C:/Users/someone/{PRIVATE}/page.png"
LINE = "unexpected error in "
ORIGIN = "komadirector://ui"
OUTSIDE = "outside the core's own code"


@pytest.fixture(autouse=True)
def root_logging(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Put back all logging state that `setup_logging` and a server change, and diagnostic mode.

    The server's loggers start as in `serve`: a test that ran a server with uvicorn's own logging set-up
    leaves them cut off from the root logger.
    """
    monkeypatch.delenv(logs.DIAGNOSTIC_ENV, raising=False)
    monkeypatch.delenv(logs.LOG_LEVEL_ENV, raising=False)
    servers = ("uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi")
    loggers = [logging.getLogger(name) for name in ("", *servers)]
    before = [(list(each.handlers), each.level, each.propagate) for each in loggers]
    hooks = sys.excepthook, threading.excepthook
    capturing = getattr(logging, "_warnings_showwarning") is not None  # noqa: B009 (untyped)
    for each in loggers[1:]:
        each.handlers[:], each.propagate = [], True
    yield
    for handler in list(logs._installed):
        logging.getLogger().removeHandler(handler)
        handler.close()
    logs._installed.clear()
    for each, (handlers, level, propagate) in zip(loggers, before, strict=True):
        each.handlers[:], each.propagate = handlers, propagate
        each.setLevel(level)
    sys.excepthook, threading.excepthook = hooks
    logging.captureWarnings(capturing)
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
    return create_app(
        ApiConfig(token=TOKEN, allowed_hosts=["127.0.0.1", "testserver"], allowed_origins=[ORIGIN]), state
    )


@contextlib.contextmanager
def served(app: ASGIApp) -> Iterator[str]:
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


@pytest.mark.parametrize("token", [TOKEN, "wrong"])
def test_a_client_that_leaves_during_the_handshake_is_not_an_error(
    tmp_path: Path, diagnostic: bool, token: str
) -> None:
    """The server's own error reaches the core from its answer, whether it accepts or refuses."""
    path = start_log(tmp_path / "logs", diagnostic)
    app = core_app()
    begun, ended = threading.Event(), threading.Event()

    async def late(scope: Scope, receive: Receive, send: Send) -> None:
        """Runs `app` only once the client is gone."""
        if scope["type"] != "websocket":
            return await app(scope, receive, send)
        opening = await receive()
        begun.set()
        waiting = [await receive(), opening]

        async def replay() -> Message:
            return waiting.pop()

        try:
            await app(scope, replay, send)
        finally:
            ended.set()

    with served(late) as host:
        address, _, port = host.partition(":")
        with socket.create_connection((address, int(port)), timeout=10) as client:
            head = (
                f"GET /events?token={token} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\n"
                "Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
                "Sec-WebSocket-Key: AAAAAAAAAAAAAAAAAAAAAA==\r\n\r\n"
            )
            client.sendall(head.encode())
            assert begun.wait(10)
        assert ended.wait(10)
    text = path.read_text(encoding="utf-8")
    assert " ERROR " not in text and "Traceback" not in text, text
    assert text.count("the client went away: WebSocket /events") == 1


def test_a_connection_error_of_the_app_is_not_a_client_that_left(tmp_path: Path) -> None:
    path = start_log(tmp_path / "logs")
    app = core_app()

    @app.websocket("/boom")
    async def boom(ws: WebSocket) -> None:
        raise ConnectionResetError(MESSAGE)

    with served(app) as host, pytest.raises(InvalidStatus), connect(f"ws://{host}/boom"):
        pass
    check(path, False, f"WebSocket /boom: ConnectionResetError {OUTSIDE}")


def test_an_error_of_the_server_is_not_placed_in_the_middleware(tmp_path: Path) -> None:
    path = start_log(tmp_path / "logs")
    app = core_app()

    @app.websocket("/boom")
    async def boom(ws: WebSocket) -> None:
        await ws._send({"type": MESSAGE})

    class Wrong(Response):
        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            await send({"type": MESSAGE})

    @app.get("/boom")
    async def send_boom() -> Response:
        return Wrong()

    with served(app) as host:
        with pytest.raises(InvalidStatus), connect(f"ws://{host}/boom"):
            pass
        httpx.get(f"http://{host}/boom", headers=AUTH)
    found = [line.partition(LINE)[2] for line in lines(path)]
    assert found == [f"WebSocket /boom: RuntimeError {OUTSIDE}", f"GET /boom: RuntimeError {OUTSIDE}"]


def test_a_disconnect_that_the_transport_did_not_report_is_an_error(tmp_path: Path) -> None:
    path = start_log(tmp_path / "logs")
    app = core_app()

    @app.get("/boom")
    async def boom() -> None:
        raise ClientDisconnect

    with served(app) as host:
        answer = httpx.get(f"http://{host}/boom", headers={**AUTH, "Origin": ORIGIN})
    assert answer.status_code == 500 and answer.json()["error"]["type"] == "InternalServerError"
    assert answer.headers["access-control-allow-origin"] == ORIGIN
    check(path, False, f"GET /boom: ClientDisconnect {OUTSIDE}")


@pytest.mark.parametrize("sending", [False, True])
def test_a_client_that_left_hides_no_earlier_error(tmp_path: Path, sending: bool) -> None:
    """The client really is gone, but the route had failed before it noticed."""
    path = start_log(tmp_path / "logs")
    app = core_app()
    begun, ended = threading.Event(), threading.Event()

    def leave() -> None:
        raise WebSocketDisconnect

    @app.websocket("/talk")
    async def talk(ws: WebSocket) -> None:
        await ws.accept()
        begun.set()
        try:
            await ws.receive()
            raise ValueError(MESSAGE)
        except ValueError:
            if sending:
                await ws.send_text("sorry")
            leave()
        finally:
            ended.set()

    with served(app) as host:
        with connect(f"ws://{host}/talk"):
            assert begun.wait(10)
        assert ended.wait(10)
    (line,) = lines(path)
    assert "WebSocketDisconnect" in line and line.count("ValueError") == 1, line


def failing_answer(app: FastAPI, error: Exception) -> Any:
    """The answer to a request of the renderer whose route raises `error`."""

    @app.get("/boom")
    async def boom() -> None:
        raise error

    with TestClient(app, raise_server_exceptions=False) as client:
        return client.get("/boom", headers={**AUTH, "Origin": ORIGIN})


def is_usual_answer(answer: Any, kind: str) -> bool:
    message = f"unexpected {kind} in the core; see the core log"
    return bool(
        answer.status_code == 500
        and answer.json() == {"error": {"type": "InternalServerError", "message": message}}
        and answer.headers["access-control-allow-origin"] == ORIGIN
    )


def test_a_log_that_fails_changes_no_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    class Broken(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            raise LookupError

    monkeypatch.setattr(app_module.log, "handlers", [Broken()])
    assert is_usual_answer(failing_answer(core_app(), TypeError(MESSAGE)), "TypeError")


def test_an_error_that_cannot_be_described_has_a_fixed_line(tmp_path: Path) -> None:
    class Unreadable(Exception):
        @property
        def __cause__(self) -> BaseException | None:  # type: ignore[override]
            raise LookupError(MESSAGE)

    path = start_log(tmp_path / "logs")
    assert is_usual_answer(failing_answer(core_app(), Unreadable(MESSAGE)), "Unreadable")
    check(path, False, "a request (its details could not be read)")


def test_a_foreign_group_is_only_read(tmp_path: Path) -> None:
    class Foreign(ExceptionGroup[Exception]):
        def derive(self, excs: Any) -> Any:
            raise LookupError(MESSAGE)

    path = start_log(tmp_path / "logs")
    answer = failing_answer(core_app(), Foreign("several", [ValueError(MESSAGE), ClientDisconnect()]))
    assert is_usual_answer(answer, "Foreign")
    members = f"ValueError {OUTSIDE}, ClientDisconnect {OUTSIDE}"
    check(path, False, f"GET /boom: ExceptionGroup {OUTSIDE} [{members}]")


def test_only_known_types_are_named(tmp_path: Path) -> None:
    """A type made at run time, or by a plugin's file, is written as the nearest known one."""
    path = start_log(tmp_path / "logs")
    answer = failing_answer(core_app(), type(f"{PRIVATE}.png", (LookupError,), {})(MESSAGE))
    assert is_usual_answer(answer, f"{PRIVATE}.png")
    check(path, False, f"GET /boom: LookupError {OUTSIDE}")
    known = (json.JSONDecodeError("", "", 0), CorruptProjectError(""), PydanticSerializationError(""))
    for error in known:
        assert logs.describe_failure(error) == f"{type(error).__name__} {OUTSIDE}"


@pytest.mark.parametrize("name", ["komadirector.PrivateFile", "komadirector.logs"])
def test_only_files_of_the_core_are_places(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """A module that only calls itself one of the core's is not, nor are its exception types."""
    module = types.ModuleType(name)
    module.__file__ = str(tmp_path / "PrivateFile.py")
    monkeypatch.setitem(sys.modules, name, module)
    source = "class PrivateError(KeyError): ...\ndef fail(): raise PrivateError"
    exec(compile(source, "<made up>", "exec"), module.__dict__)  # coverage leaves such a file name out
    with pytest.raises(KeyError) as caught:
        module.fail()
    assert logs.describe_failure(caught.value) == f"KeyError {OUTSIDE}"


def test_an_unknown_method_is_not_named(tmp_path: Path) -> None:
    """A route that matched only by its path, whose refusal fails."""
    path = start_log(tmp_path / "logs")
    app = core_app()

    async def refuse(*_: Any) -> Response:
        raise RuntimeError(MESSAGE)

    app.add_exception_handler(HTTPException, refuse)
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.request(PRIVATE, "/health", headers=AUTH).status_code == 500
    (line,) = lines(path)
    assert f"{LINE}(other method) /health: RuntimeError {OUTSIDE} (from " in line
    assert PRIVATE.lower() not in line.lower()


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
    same = ValueError("same")
    repeated = logs.describe_failure(ExceptionGroup("repeated", [same] * 100 + [KeyError("last")]))
    assert repeated == f"ExceptionGroup {nowhere} [ValueError {nowhere}, ...]"
    hidden = RuntimeError("c")
    hidden.__context__, hidden.__suppress_context__ = first, True  # raise ... from None
    assert logs.describe_failure(hidden) == f"RuntimeError {nowhere}"
