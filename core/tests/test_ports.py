"""The port the core listens on: one that browsers do not refuse.

No test depends on the free ports of the computer: a stand-in says which ports the system gives.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from komadirector import ports

# A real core whose system gives the ports named in SYSTEM_PORTS first. The sockets are real and listen on
# a free port; only the number they report is the one named. An explicit port is reported as asked.
CORE_WITH_GIVEN_PORTS = """
import asyncio, os, socket, sys

given = [int(p) for p in os.environ["SYSTEM_PORTS"].split()]

class Socket(socket.socket):
    said = None

    def bind(self, address):
        if self.family == socket.AF_INET:
            if address[1] != 0:
                self.said = address[1]
            elif given:
                self.said = given.pop(0)
            address = (address[0], 0)
        super().bind(address)

    def getsockname(self):
        name = super().getsockname()
        return name if self.said is None else (name[0], self.said)

run = asyncio.run

def run_with_true_ports(main):
    given.clear()  # the event loop makes sockets of its own
    return run(main)

socket.socket = Socket
asyncio.run = run_with_true_ports
from komadirector.__main__ import main
main(["serve", "--shell-stdin", *sys.argv[1:]])
"""


def run_core(tmp_path: Path, system_ports: str, *args: str) -> subprocess.Popen[str]:
    env = {
        **os.environ,
        "SYSTEM_PORTS": system_ports,
        "KOMADIRECTOR_TOKEN": "test-token",
        "KOMADIRECTOR_LOG_DIR": str(tmp_path / "logs"),
    }
    return subprocess.Popen(
        [sys.executable, "-c", CORE_WITH_GIVEN_PORTS, *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )


def stop_core(core: subprocess.Popen[str]) -> str:
    """Ask the core to end and return what it wrote to stderr."""
    try:
        return core.communicate("shutdown\n", timeout=60)[1]
    finally:
        core.kill()


def test_a_core_given_a_blocked_port_is_ready_on_another_one(tmp_path: Path) -> None:
    core = run_core(tmp_path, "6667 6668")
    try:
        assert core.stdout is not None
        port = json.loads(core.stdout.readline())["port"]
        assert port not in (6667, 6668)
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/health", headers={"Authorization": "Bearer test-token"}
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=30) as answer:
            assert answer.status == 200
    finally:
        stop_core(core)


def test_a_core_keeps_a_blocked_port_it_was_told_to_use_and_warns(tmp_path: Path) -> None:
    core = run_core(tmp_path, "", "--port", "6667")
    try:
        assert core.stdout is not None
        assert json.loads(core.stdout.readline())["port"] == 6667
    finally:
        err = stop_core(core)
    assert "WARNING" in err
    assert "port 6667 was asked for, but browsers refuse it" in err


def test_a_core_given_only_blocked_ports_ends_with_a_clear_error(tmp_path: Path) -> None:
    core = run_core(tmp_path, " ".join(["6667"] * ports.MAX_TRIES))
    try:
        assert core.stdout is not None
        assert core.stdout.readline() == ""  # it ended without a ready line
    finally:
        err = stop_core(core)
    assert core.returncode == 1
    assert f"no port that browsers accept in {ports.MAX_TRIES} tries" in err
    assert "Traceback" not in err


class FakeSystem:
    """Gives the sockets it makes the listed ports, in order, and keeps the sockets."""

    def __init__(self, *given: int | OSError) -> None:
        self.given = list(given)
        self.sockets: list[FakeSocket] = []

    def __call__(self) -> Any:
        self.sockets.append(FakeSocket(self))
        return self.sockets[-1]


class FakeSocket:
    def __init__(self, system: FakeSystem) -> None:
        self.system = system
        self.address = ("", 0)
        self.closed = False

    def bind(self, address: tuple[str, int]) -> None:
        # A socket given up before the next one is bound could get the same port again.
        assert not any(s.closed for s in self.system.sockets)
        if address[1] == 0:
            port = self.system.given.pop(0)
            if isinstance(port, OSError):
                raise port
            address = (address[0], port)
        self.address = address

    def getsockname(self) -> tuple[str, int]:
        return self.address

    def close(self) -> None:
        self.closed = True


def test_blocked_ports_are_held_until_a_usable_one_is_bound(caplog: pytest.LogCaptureFixture) -> None:
    system = FakeSystem(6667, 6000, 50123, 50124)
    with caplog.at_level(logging.INFO, "komadirector"):
        sock = ports.bind_port("127.0.0.1", 0, new_socket=system)
    assert sock.getsockname() == ("127.0.0.1", 50123)
    assert [s.closed for s in system.sockets] == [True, True, False]
    assert [r.levelname for r in caplog.records] == ["INFO", "INFO"]


def test_a_usable_first_port_is_taken_as_it_is(caplog: pytest.LogCaptureFixture) -> None:
    system = FakeSystem(50123, 50124)
    with caplog.at_level(logging.INFO, "komadirector"):
        assert ports.bind_port("127.0.0.1", 0, new_socket=system).getsockname()[1] == 50123
    assert len(system.sockets) == 1
    assert not caplog.records


def test_the_tries_are_limited_and_leave_no_socket_open() -> None:
    system = FakeSystem(*[6667] * (ports.MAX_TRIES + 1))
    with pytest.raises(ports.NoUsablePortError, match=f"in {ports.MAX_TRIES} tries"):
        ports.bind_port("127.0.0.1", 0, new_socket=system)
    assert len(system.sockets) == ports.MAX_TRIES
    assert all(s.closed for s in system.sockets)


def test_a_bind_that_fails_leaves_no_socket_open() -> None:
    system = FakeSystem(6667, OSError("no free port"))
    with pytest.raises(OSError, match="no free port"):
        ports.bind_port("127.0.0.1", 0, new_socket=system)
    assert [s.closed for s in system.sockets] == [True, True]


@pytest.mark.parametrize(("port", "warnings"), [(6667, 1), (50123, 0)])
def test_an_explicit_port_is_never_changed(
    port: int, warnings: int, caplog: pytest.LogCaptureFixture
) -> None:
    system = FakeSystem()
    with caplog.at_level(logging.INFO, "komadirector"):
        assert ports.bind_port("127.0.0.1", port, new_socket=system).getsockname()[1] == port
    assert len(system.sockets) == 1
    assert [r.levelname for r in caplog.records] == ["WARNING"] * warnings


def test_the_tries_outlast_every_blocked_port_a_system_gives() -> None:
    """The held ports do not come again, so one try more than there are blocked ones always ends well."""
    assert sum(port >= 1024 for port in ports.BAD_PORTS) < ports.MAX_TRIES
