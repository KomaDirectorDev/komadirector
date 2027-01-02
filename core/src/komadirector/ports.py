"""The port the core listens on.

Browsers, and Node's `fetch`, refuse to connect to some ports. A core on one of them runs, but the app
cannot reach it, so a port chosen by the system is checked here before the core reports ready.
"""

from __future__ import annotations

import logging
import socket
from collections.abc import Callable

log = logging.getLogger(__name__)

# The "bad ports" of the Fetch standard, https://fetch.spec.whatwg.org/#port-blocking (read 2026-12-31).
# This is the only copy: whatever starts a core gets a usable port from the core itself.
# The app's tests read it from this file (app/test/browser-port.ts): keep it plain numbers.
# fmt: off
BAD_PORTS = frozenset({
    0, 1, 7, 9, 11, 13, 15, 17, 19, 20, 21, 22, 23, 25, 37, 42, 43, 53, 69, 77, 79, 87, 95, 101, 102, 103,
    104, 109, 110, 111, 113, 115, 117, 119, 123, 135, 137, 139, 143, 161, 179, 389, 427, 465, 512, 513, 514,
    515, 526, 530, 531, 532, 540, 548, 554, 556, 563, 587, 601, 636, 989, 990, 993, 995, 1719, 1720, 1723,
    2049, 3659, 4045, 4190, 5060, 5061, 6000, 6566, 6665, 6666, 6667, 6668, 6669, 6679, 6697, 10080,
})
# fmt: on
"""Ports that browsers refuse to connect to."""

MAX_TRIES = 20
"""How many ports the system is asked for: more than there are bad ones from 1024 up."""


class NoUsablePortError(Exception):
    """The system gave only ports that browsers refuse."""


def _tcp_socket() -> socket.socket:
    return socket.socket(socket.AF_INET, socket.SOCK_STREAM)


def bind_port(
    host: str, port: int, *, new_socket: Callable[[], socket.socket] = _tcp_socket
) -> socket.socket:
    """Bind the socket the core listens on, to a port that browsers accept when the system chooses it.

    The bound socket itself is returned, so nothing else can take the port before the server listens.

    Args:
        host: The address to bind.
        port: A port the caller chose, which is used even if browsers refuse it (with a warning), or 0 to
            let the system choose one.
        new_socket: Makes the sockets to bind.

    Raises:
        NoUsablePortError: The system gave a port that browsers refuse `MAX_TRIES` times.
        OSError: The address cannot be bound.
    """
    refused: list[socket.socket] = []  # kept bound meanwhile, so the system cannot give the same port again
    try:
        for _ in range(MAX_TRIES):
            sock = new_socket()
            try:
                sock.bind((host, port))
                bound = sock.getsockname()[1]
            except BaseException:
                sock.close()
                raise
            if bound not in BAD_PORTS:
                return sock
            if port != 0:
                log.warning("port %s was asked for, but browsers refuse it: the app cannot reach it", port)
                return sock
            log.info("the system gave port %s, which browsers refuse: asking for another", bound)
            refused.append(sock)
    finally:
        for held in refused:
            held.close()
    raise NoUsablePortError(f"the system gave no port that browsers accept in {MAX_TRIES} tries")
