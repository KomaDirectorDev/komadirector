"""Waits for the scripted agent, and says in which step it was stuck when the wait is over.

"Still starting" alone does not say whether the core, the agent's process or its imports took the time. A test
that waits for the agent's state does it with `wait_for_agent` and gives it `step`:

- `step_in(service)` for a core in the test's own process: the core's step, its times so far and what the
  agent said about its own start (`fake_acp_agent.py`);
- `step_in_log(folder)` for a core in another process: what its log says about the agent. The log names the
  step from 20 s on (`SLOW_START_S`).

The limits belong to the tests, and so does what still counts at the limit (`Reads`). A wait that is over
fails; it is never tried again.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from core_record import read_soon

from komadirector.assistant import AssistantService

Status = dict[str, Any]

STEP_LINES = 6


class Reads(Enum):
    """Which reads of the status count around the limit. A read that is `done` counts whenever it ends."""

    ALWAYS = "always"
    """The limit is checked after each read that is not done, with the time the read ended."""
    BEFORE = "before"
    """No read begins at or after the limit."""
    BEFORE_AND_ONE = "before and one"
    """As `BEFORE`, and then one last read."""


@dataclass(frozen=True)
class Late:
    """What a wait does once its limit is over: it fails anyway, but looks on for a while first."""

    at_limit: Callable[[], str]
    """Reads what the processes do right then."""
    give_up: float
    """Seconds after which an agent that is still not there counts as not coming."""
    still: Callable[[Status], bool]
    """Whether the agent may still get there."""
    at_end: Callable[[], str]


def wait_for_agent(
    status: Callable[[], Status],
    what: str,
    done: Callable[[Status], bool],
    limit: float | Callable[[float], bool],
    step: Callable[[], str],
    *,
    pause: float = 0.05,
    late: Late | None = None,
    reads: Reads = Reads.ALWAYS,
) -> Status:
    """The first status that is `done`; fails with the agent's step when the limit is over before.

    `limit` is in seconds, or says from the seconds waited whether it is over (only with `Reads.ALWAYS`).
    """
    start = time.monotonic()
    over: str | None = None
    while True:
        if reads is not Reads.ALWAYS:
            assert not callable(limit) and late is None
            took = time.monotonic() - start
            if took >= limit:
                s = status()
                if reads is Reads.BEFORE_AND_ONE and done(s):
                    return s
                raise AssertionError(_over(what, took, f"at its limit: {step()}", s))
        s = status()
        took = time.monotonic() - start
        if over is None:
            if done(s):
                return s
            if reads is Reads.ALWAYS and (limit(took) if callable(limit) else took > limit):
                over = f"at its limit: {step()}"
                if late is None:
                    raise AssertionError(_over(what, took, over, s))
                over += "\n" + late.at_limit()
        elif late is not None and (done(s) or not late.still(s) or took > late.give_up):
            how = "READY LATE" if done(s) else "NOT READY"
            raise AssertionError(
                f"{how}: the agent after {took:.1f} s: {json.dumps(s)[:2000]}\n{over}\n{late.at_end()}"
            )
        time.sleep(pause)


def _over(what: str, took: float, over: str, s: Status) -> str:
    return f"no {what} after {took:.1f} s; {over}\n{json.dumps(s)[:2000]}"


def step_in(service: AssistantService) -> Callable[[], str]:
    """The step of the current thread's agent, for a core in this process."""

    def step() -> str:
        timer = service._thread.start_timer
        core = timer.so_far() if timer is not None else "no agent process was started"
        said = " | ".join(list(service._stderr)[-STEP_LINES:])
        return f"{core}; the agent said: {said or 'nothing'}"

    return step


def step_in_log(folder: Path) -> Callable[[], str]:
    """The last lines about the agent in the newest log of a core in another process."""

    def step() -> str:
        try:
            files = sorted(folder.glob("core-*.log"), key=lambda p: p.stat().st_mtime)
            text = (read_soon(files[-1], 5) if files else None) or ""
        except OSError as e:  # the failure it belongs to must still be told
            return f"the core's log could not be read ({type(e).__name__})"
        about = [line for line in text.splitlines() if "assistant" in line and "agent" in line]
        return "the core's log: " + (" | ".join(about[-STEP_LINES:]) or "nothing about the agent")

    return step
