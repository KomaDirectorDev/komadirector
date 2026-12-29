"""Serial operations for a project opening (docs/design/project-opening-queue.md).

Each open project (and the empty state) has one FIFO `OperationQueue`. It starts one operation at a
time and keeps that slot through the operation's disk writes, plugin calls, settlement and
publication. Routes admit operations through `CoreState` (the dispatcher), which checks the request's
opening under a short lock before anything is selected; job workers and caches post typed messages to
the queue of the owner they captured. A queue that was retired by a lifecycle transition resolves the
requests still waiting in it as stale and discards its messages, so nothing made for an earlier
opening can change the next one.

The queue does not know about projects: `CoreState` supplies the errors for stale and busy requests
and the hook that publishes a committed snapshot after each operation. The runner decides which thread
executes operations: `ThreadRunner` (one worker thread per queue, the server) or `ManualRunner` (the
caller steps the queue, for the deterministic scheduler in the tests).
"""

from __future__ import annotations

import concurrent.futures
import contextvars
import itertools
import logging
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, TypeVar

log = logging.getLogger(__name__)

T = TypeVar("T")

DEFAULT_CAPACITY = 256
"""Ordinary operations one queue holds before it refuses more (reserved ones are always taken)."""


class Kind(StrEnum):
    """What an operation is, which decides how admission treats it.

    `WRITE` changes project state (W). `LIFECYCLE` replaces or moves the opening (L): its admission
    seals the queue against later project requests. `READ` is a short composite read that needs live
    state (R). `MESSAGE` is a completion or cache publication posted by a background worker to the
    owner it captured: it uses reserved capacity and is discarded, not answered, after retirement.
    `BARRIER` is a quit or idle-update shutdown, also with reserved capacity.
    """

    WRITE = "W"
    LIFECYCLE = "L"
    READ = "R"
    MESSAGE = "M"
    BARRIER = "B"


RESERVED = frozenset({Kind.MESSAGE, Kind.BARRIER})
"""Kinds that are admitted even when the queue is sealed or full."""


class OperationDiscarded(Exception):
    """A message reached a queue whose owner was retired: it is dropped, never run."""


class Owner:
    """The identity an operation queue serves: one opening (or the empty state) of the core.

    `opening` is the opening id (`none` for the empty state). `project` is the live open project; only
    the queue's consumer may change it. `incarnation` names the project's storage: a new one whenever
    the storage is created, replaced or reopened, so a writer that captured another incarnation never
    writes into it. `retired` turns true once a lifecycle transition handed the core to a successor.
    """

    _ids = itertools.count(1)

    def __init__(self, opening: str, project: Any = None, incarnation: str | None = None) -> None:
        self.opening = opening
        self.project = project
        self.incarnation = incarnation
        self.retired = False
        self.serial = next(self._ids)

    def __repr__(self) -> str:
        return f"Owner(#{self.serial}, retired={self.retired})"


@dataclass(eq=False)
class Operation:
    """One bounded project intent waiting in, or running in, a queue.

    `fn` runs in the slot with the context the request was admitted with (its `ProjectScope`).
    `future` resolves with what `fn` returned or raised; a queued operation can be cancelled through
    it before it starts, never after.
    """

    name: str
    kind: Kind
    fn: Callable[[], Any]
    context: contextvars.Context
    future: concurrent.futures.Future[Any] = field(default_factory=concurrent.futures.Future)
    id: int = field(default_factory=itertools.count(1).__next__)

    @property
    def reserved(self) -> bool:
        """Whether this operation uses the queue's reserved capacity (messages and barriers)."""
        return self.kind in RESERVED


class Runner(Protocol):
    """Decides which thread runs a queue's operations."""

    def start(self, queue: OperationQueue) -> None:
        """A queue was created."""

    def wake(self, queue: OperationQueue) -> None:
        """An operation was added to `queue`; called under the dispatcher lock."""


_slot: contextvars.ContextVar[OperationQueue | None] = contextvars.ContextVar(
    "komadirector_slot", default=None
)


def current_slot() -> OperationQueue | None:
    """The queue whose slot the calling code runs in, or None outside every slot."""
    return _slot.get()


class OperationQueue:
    """The FIFO operation queue of one owner (an opening, or the empty state).

    Every method that changes the queue runs under the dispatcher lock it was given, which is held
    only for admission, mailbox changes and snapshot handoff, never while an operation runs.
    """

    def __init__(
        self,
        owner: Owner,
        *,
        lock: threading.RLock,
        runner: Runner,
        capacity: int = DEFAULT_CAPACITY,
        on_settled: Callable[[OperationQueue, Operation], None] | None = None,
    ) -> None:
        self.owner = owner
        self._lock = lock
        self.changed = threading.Condition(lock)
        """Notified under the dispatcher lock whenever an operation is added, starts or settles."""
        self._pending: deque[Operation] = deque()
        self.running: Operation | None = None
        self.sealed: str | None = None
        """Why ordinary admission is closed (a lifecycle switch or a shutdown), or None while open."""
        self.capacity = capacity
        self.on_settled = on_settled
        self.runner = runner
        self.thread: threading.Thread | None = None
        runner.start(self)

    # -------------------------------------------------------------- admission (under the lock)

    def submit(
        self, op: Operation, *, stale: Callable[[], BaseException], busy: Callable[[], BaseException]
    ) -> None:
        """Add `op` at the end of the queue; call under the dispatcher lock.

        A retired queue raises `stale()` for a request and `OperationDiscarded` for a message. A
        sealed or full queue raises `busy()` for an ordinary operation; reserved ones are taken.
        """
        if self.owner.retired:
            if op.kind is Kind.MESSAGE:
                raise OperationDiscarded(op.name)
            raise stale()
        if not op.reserved:
            if self.sealed is not None:
                log.info("operation %s refused: the queue is sealed (%s)", op.name, self.sealed)
                raise busy()
            if self.ordinary_pending() >= self.capacity:
                log.warning("operation %s refused: %d operations already wait", op.name, self.capacity)
                raise busy()
        self._pending.append(op)
        log.debug("operation %s admitted (%s, %d waiting)", op.name, op.kind, len(self._pending))
        self.changed.notify_all()
        self.runner.wake(self)

    def ordinary_pending(self) -> int:
        """How many ordinary (not reserved) operations wait; call under the dispatcher lock."""
        return sum(1 for op in self._pending if not op.reserved)

    def pending(self) -> list[Operation]:
        """The waiting operations in order; call under the dispatcher lock."""
        return list(self._pending)

    def seal(self, reason: str) -> None:
        """Close ordinary admission (a lifecycle switch or shutdown was accepted); under the lock."""
        if self.sealed is None:
            log.info("operation queue sealed: %s", reason)
        self.sealed = reason

    def unseal(self, reason: str) -> None:
        """Open admission again after the barrier that sealed it failed; under the lock."""
        if self.sealed == reason:
            log.info("operation queue unsealed: %s did not complete", reason)
            self.sealed = None

    def cancel_ordinary(self, error: Callable[[Operation], BaseException]) -> int:
        """Resolve every waiting ordinary operation with `error(op)`; under the lock. Returns how many.

        `error` is called once per refused operation, so the caller can give back what the request
        holds (an assistant grant step) for an operation that never ran.
        """
        kept: deque[Operation] = deque()
        n = 0
        for op in self._pending:
            if op.reserved:
                kept.append(op)
            elif op.future.set_running_or_notify_cancel():
                op.future.set_exception(error(op))
                n += 1
        self._pending = kept
        self.changed.notify_all()
        return n

    def retire(self, stale: Callable[[Operation], BaseException]) -> None:
        """The owner was replaced: answer waiting requests stale and drop waiting messages; under the lock.

        The operation running now (normally the lifecycle operation that retires the queue) finishes.
        `stale(op)` is called once per waiting request, which never ran.
        """
        self.owner.retired = True
        self.sealed = self.sealed or "retired"
        dropped = 0
        while self._pending:
            op = self._pending.popleft()
            if not op.future.set_running_or_notify_cancel():
                continue
            if op.kind is Kind.MESSAGE:
                op.future.set_exception(OperationDiscarded(op.name))
                dropped += 1
            else:
                op.future.set_exception(stale(op))
        log.info("operation queue retired (%d message(s) discarded)", dropped)
        self.changed.notify_all()
        self.runner.wake(self)

    # -------------------------------------------------------------- execution

    def idle(self) -> bool:
        """No operation runs or waits; call under the dispatcher lock."""
        return self.running is None and not self._pending

    def run_next(self) -> bool:
        """Run the next waiting operation in the calling thread. Returns False when none waits.

        The operation runs in the context it was admitted with and with this queue as the slot, so
        project mutators can check that they run in their owner's slot. `on_settled` runs (snapshot
        publication) before the slot is released.
        """
        with self._lock:
            if self.running is not None or not self._pending:
                return False
            op = self._pending.popleft()
            if not op.future.set_running_or_notify_cancel():
                log.debug("operation %s was cancelled before it started", op.name)
                self.changed.notify_all()
                return True
            self.running = op
            self.changed.notify_all()
        ok, value = op.context.run(self._execute, op)
        if self.on_settled is not None:
            try:
                self.on_settled(self, op)
            except Exception as e:  # a failed publication must not wedge the queue
                log.error("operation %s: publishing its snapshot failed (%s)", op.name, type(e).__name__)
                log.debug("snapshot publication failure", exc_info=True)
        with self._lock:
            self.running = None
            self.changed.notify_all()
        if ok:
            op.future.set_result(value)
        else:
            op.future.set_exception(value)
        return True

    def _execute(self, op: Operation) -> tuple[bool, Any]:
        token = _slot.set(self)
        try:
            return True, op.fn()
        except BaseException as e:  # handed to the waiter; the worker thread goes on
            return False, e
        finally:
            _slot.reset(token)

    def wait_idle(self, timeout: float | None = None) -> bool:
        """Wait until nothing runs or waits in this queue; True when it is idle."""
        with self._lock:
            return self.changed.wait_for(self.idle, timeout)


class ThreadRunner:
    """One daemon worker thread per queue, which ends once its queue is retired and drained."""

    def start(self, queue: OperationQueue) -> None:
        """Start the queue's worker thread."""
        thread = threading.Thread(
            target=self._work, args=(queue,), name=f"opening-queue-{queue.owner.serial}", daemon=True
        )
        queue.thread = thread
        thread.start()

    def wake(self, queue: OperationQueue) -> None:
        """The worker waits on the queue's condition, which `submit` already notified."""

    @staticmethod
    def _work(queue: OperationQueue) -> None:
        while True:
            with queue.changed:
                queue.changed.wait_for(lambda: bool(queue.pending()) or queue.owner.retired)
                if not queue.pending() and queue.owner.retired:
                    log.debug("operation queue worker for owner #%d ended", queue.owner.serial)
                    return
            queue.run_next()


class ManualRunner:
    """Nothing runs until the caller steps a queue (`OperationQueue.run_next`): the test scheduler."""

    def __init__(self) -> None:
        self.queues: list[OperationQueue] = []

    def start(self, queue: OperationQueue) -> None:
        """Remember the queue so the scheduler can step it."""
        self.queues.append(queue)

    def wake(self, queue: OperationQueue) -> None:
        """The scheduler decides when the queue runs."""
