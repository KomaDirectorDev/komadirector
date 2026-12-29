"""The shell's control pipe on the core's standard input."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from child_state import child_state, stop_child

CHILD = """
print("python up", flush=True)
import subprocess, sys, threading, time
from komadirector.__main__ import _take_stdin

fd = _take_stdin()

def read() -> None:
    with open(fd, "rb", buffering=0, closefd=False) as commands:
        for _ in commands:
            pass

threading.Thread(target=read, daemon=True).start()
time.sleep(0.3)  # the read is pending now
print("starting a child", flush=True)
subprocess.run([sys.executable, "-c", "pass"], stdout=subprocess.DEVNULL, check=True)
print("spawned", flush=True)
"""

# A real core whose uvicorn has one more listener, which says when it is closed and when it is waited for.
CORE_WITH_WATCHED_LISTENER = """
import uvicorn
from komadirector.__main__ import main

class Watched:
    def close(self) -> None:
        print("listener closed", flush=True)

    async def wait_closed(self) -> None:
        print("listener waited for", flush=True)

startup = uvicorn.Server.startup

async def startup_with_watched(self, sockets=None) -> None:
    await startup(self, sockets=sockets)
    self.servers.append(Watched())

uvicorn.Server.startup = startup_with_watched
main(["serve", "--shell-stdin"])
"""


def test_children_start_while_the_control_pipe_is_read() -> None:
    """A read pending on the pipe must not block starting a child that inherits standard input. On
    Windows it did while the pipe stayed standard input: every plugin process or tool started by the
    core hung until the shell wrote a line, which froze the desktop app's core."""
    check_child_start(CHILD, 20)


def test_a_missing_line_says_how_far_the_python_came() -> None:
    """A Python that is not up yet is told from a child start that hangs, which the test above guards."""
    assert missing([]) == "Python was not up"
    assert missing(STEPS[:1]) == "Python was up, but had not come to the child's start"
    assert missing(STEPS[:2]) == "starting a child hung while the control pipe was read"
    assert missing([STEPS[0], "", ""]) == "Python ended before its child had run, or printed something else"


def test_a_python_that_does_not_come_up_fails_with_its_state() -> None:
    with pytest.raises(AssertionError) as failed:
        check_child_start("import time; time.sleep(60)\n" + CHILD, 1)
    assert str(failed.value).startswith(
        "Python was not up (limit 1 s)\n--- state of the child process\nprocess "
    )


def test_a_python_that_ends_early_is_not_called_a_hang() -> None:
    with pytest.raises(AssertionError, match="Python ended before its child had run"):
        check_child_start(CHILD.replace("subprocess.run(", "raise SystemExit(3)\nsubprocess.run(", 1), 60)


STEPS = ["python up\n", "starting a child\n", "spawned\n"]


def missing(came: list[str]) -> str:
    """What the lines that came say about the first one that did not."""
    if came != STEPS[: len(came)]:
        return "Python ended before its child had run, or printed something else"
    return (
        "Python was not up",
        "Python was up, but had not come to the child's start",
        "starting a child hung while the control pipe was read",
    )[len(came)]


def check_child_start(code: str, limit: float) -> None:
    """Run `code` with a control pipe; all `STEPS` have to come within `limit` seconds."""
    core = subprocess.Popen(
        [sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    lines: list[str] = []

    def read() -> None:
        assert core.stdout is not None
        for _ in STEPS:
            lines.append(core.stdout.readline())

    reader = threading.Thread(target=read, daemon=True)
    try:
        reader.start()
        reader.join(limit)
        came = list(lines)
        if came != STEPS:
            raise AssertionError(f"{missing(came)} (limit {limit:g} s)\n{child_state(core)}")
    finally:
        stop_child(core, "the Python", end=core.kill)
        if core.stdin:
            core.stdin.close()
        reader.join(5)
        if core.stdout and not reader.is_alive():  # closing it would wait for a read that goes on
            core.stdout.close()


def test_close_open_websockets_tolerates_invalid_state() -> None:
    """Uvicorn's sans-io WebSocket shutdown raises `InvalidState` if the peer closed first; we catch
    it and mark `close_sent` so `Server.shutdown()` always reaches `lifespan.shutdown()`."""
    from websockets.exceptions import InvalidState

    from komadirector.__main__ import _close_open_websockets

    class FakeTransport:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    class BrokenWs:
        def __init__(self) -> None:
            self.conn = object()
            self.close_sent = False
            self.transport = FakeTransport()

        def shutdown(self) -> None:
            raise InvalidState("already closed")

    class OpenWs:
        def __init__(self) -> None:
            self.conn = object()
            self.close_sent = False
            self.calls = 0

        def shutdown(self) -> None:
            self.calls += 1

    class AlreadyClosedWs:
        def __init__(self) -> None:
            self.conn = object()
            self.close_sent = True
            self.calls = 0

        def shutdown(self) -> None:
            self.calls += 1

    class HttpConn:
        def __init__(self) -> None:
            self.conn = object()
            self.calls = 0

        def shutdown(self) -> None:
            self.calls += 1

    broken, open_ws, closed_ws, http_conn = BrokenWs(), OpenWs(), AlreadyClosedWs(), HttpConn()
    _close_open_websockets([broken, open_ws, closed_ws, http_conn])
    assert broken.transport.closed is True
    assert broken.close_sent is True
    assert open_ws.calls == 1 and open_ws.close_sent is True
    assert closed_ws.calls == 0
    assert http_conn.calls == 0


def test_event_bus_close_signals_subscribers() -> None:
    """Closing `EventBus` on shutdown wakes active `/events` handlers and closes new ones."""
    import asyncio

    from komadirector.api.state import EventBus

    async def exercise() -> None:
        bus = EventBus()
        bus.bind(asyncio.get_running_loop())
        sub = bus.subscribe()
        assert not sub.closed.is_set()
        bus.close()
        await asyncio.wait_for(sub.closed.wait(), timeout=1.0)
        late = bus.subscribe()
        assert late.closed.is_set()

    asyncio.run(exercise())


def test_shutdown_waits_for_requests_but_not_for_closed_listeners() -> None:
    """The shutdown waits for a request under way, not for a listener that is already closed."""
    import asyncio
    from typing import Any

    import uvicorn

    from komadirector.__main__ import _close_listeners

    class StuckListener:
        """asyncio's listener after a client reset its connection: closed, with one still counted."""

        closed = False
        waited_for = False

        def close(self) -> None:
            self.closed = True

        async def wait_closed(self) -> None:
            self.waited_for = True

    async def exercise() -> None:
        started = asyncio.Event()

        async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
            started.set()
            await asyncio.sleep(0.6)
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"4")]})
            await send({"type": "http.response.body", "body": b"done"})

        config = uvicorn.Config(app, port=0, lifespan="off", log_config=None, timeout_graceful_shutdown=5)
        server = uvicorn.Server(config)
        config.load()
        server.lifespan = config.lifespan_class(config)
        await server.startup()
        port = server.servers[0].sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET / HTTP/1.1\r\nHost: core\r\n\r\n")
        await started.wait()

        stuck = StuckListener()
        server.servers.append(stuck)  # type: ignore[arg-type]
        _close_listeners(server)
        await server.shutdown()

        assert stuck.closed and not stuck.waited_for
        assert (await reader.read()).endswith(b"done"), "the request under way was answered"
        writer.close()

    asyncio.run(exercise())


def test_a_core_told_to_shut_down_does_not_wait_for_closed_listeners(tmp_path: Path) -> None:
    """The same on the path of a quit: a real core, told to stop on its control pipe. It looks at what
    the core waited for, not at how long it took."""
    core = subprocess.Popen(
        [sys.executable, "-c", CORE_WITH_WATCHED_LISTENER],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "KOMADIRECTOR_CONFIG_DIR": str(tmp_path / "config")},
    )
    try:
        assert core.stdout is not None
        # The ready line (or the end of the output, if the core does not start).
        assert '"ready"' in core.stdout.readline()
        try:
            out, _ = core.communicate("shutdown\n", timeout=60)
        except subprocess.TimeoutExpired:
            state = child_state(core)
            raise AssertionError(f"the core did not end within 60 s after it was told to\n{state}") from None
    finally:
        stop_child(core, end=core.kill)
    assert core.returncode == 0
    assert out.splitlines() == ["listener closed"]
