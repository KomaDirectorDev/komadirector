"""Server-side state: the dispatcher of project operations, committed snapshots and the event bus.

Every open project (and the empty state) owns one FIFO operation queue (`opqueue.OperationQueue`,
docs/design/project-opening-queue.md). `CoreState` is the dispatcher: under its short `lock` it admits
operations to the current owner's queue after checking the request's opening, hands the core from one
owner to the next at a lifecycle transition, and keeps the last committed snapshot that reads answer
from without joining a queue. Project mutators only run in their owner's slot.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import contextvars
import dataclasses
import functools
import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn, ParamSpec, TypeVar, cast

from .. import logs
from ..assistant import AssistantError, AssistantService, GrantUse
from ..assistant.approval_rules import World
from ..assistant.history import MoveResult
from ..assistant.permissions import MODES, SESSION_MODES, PermissionMode
from ..connections import ConnectionsStore
from ..images import ImageService
from ..jobs import FILLS_GAP, JobError, JobInfo, JobQueue, JobState, Publisher, ResultDiscarded
from ..plugins import (
    REMOTE,
    KeyNameStore,
    Plugin,
    PluginFacts,
    PluginIdentity,
    PluginRegistry,
    ProjectPluginTrustStore,
    Published,
    Registered,
    ReloadResult,
    Role,
    StagedProject,
    WorkflowEditable,
    WorkflowPackRead,
    close_entries,
    discover,
    is_workflow_editable,
    plugin_identity,
    runner_of,
)
from ..project.cleanup import CleanupConflict
from ..project.errors import DiscardNotConfirmedError, ProjectChangedError, ProjectError, ProjectWriteError
from ..project.store import OpenProject, new_incarnation, new_opening
from ..runs import RunStore
from ..settings import ASSISTANT_MODE_KEY, SettingsError, SettingsStore, config_dir
from ..workflow_journal import WorkflowJournal
from ..workflows import WorkflowProposalStore
from .opqueue import (
    Kind,
    Operation,
    OperationDiscarded,
    OperationQueue,
    Owner,
    Runner,
    ThreadRunner,
    current_slot,
)
from .plugin_health import PluginHealthCache

if TYPE_CHECKING:
    from ..project.untitled import SaveAsRecovery

log = logging.getLogger(__name__)

P = ParamSpec("P")
T = TypeVar("T")

HANDOFF_SEAL = "handoff"
"""The successor's seal while a handoff finishes its post-commit steps (settings, shell line)."""

IDLE_SHUTDOWN_WAIT = 2.0
"""Seconds `begin_idle_shutdown` waits for its barrier before it answers busy."""

SHUTDOWN_JOB_TIMEOUT = 4.0
"""How long `CoreState.shutdown` waits for cancelled jobs to stop and be recorded (seconds). The shell
waits a little longer for the whole process before it kills it (core.ts, `QUIT_GRACE_MS`)."""
SHUTDOWN_SAVE_TIMEOUT = 4.0
"""How long `CoreState.shutdown` lets a Save as (or another running operation) finish (seconds)."""


class NoProjectOpenError(ProjectError):
    """An operation needs an open project."""


__all__ = ["ProjectChangedError"]  # defined with the other project errors; re-exported for the routes


class ProjectSavingError(ProjectError):
    """A Save as move or copy is in progress, so mutations and switches are temporarily refused."""


@dataclass(frozen=True)
class RelocationProblems:
    """What did not go through after a Save as had already switched to the new folder."""

    history: bool = False
    """Some of the assistant's past conversations stayed with the original folder."""
    history_retry: bool = False
    """Opening the saved project again can move them (`MoveResult.retry`)."""
    other: bool = False
    """Another step, such as telling the shell; the log has it."""


class ProjectOpeningRequired(ProjectError):
    """A change named no project opening while `CoreState.require_opening` is on (HTTP 428)."""


class ConflictingOpeningError(ProjectError):
    """A request named two different openings (headers, media query or an assistant grant) (HTTP 400)."""


class GrantWithdrawnError(ProjectError):
    """The assistant grant step a request holds was withdrawn before its change committed (HTTP 403).

    Stop, a mode downgrade, expiry or a project switch since the request was authorized: the change is
    refused where it would commit, so a revoked approval never takes effect.
    """


class ApprovalOutdatedError(ProjectError):
    """What an assistant's change replaces, or the plugin of its job, is not what was approved (HTTP 409).

    Nothing was written or started and the approval ended: the user allowed something else.
    """


OPENING_HEADER = "X-Project-Opening"
SESSION_HEADER = "X-Project-Session"
"""The older name of `X-Project-Opening`, accepted as an alias while clients migrate."""
REVISION_HEADER = "X-Project-Revision"
WARNING_HEADER = "X-Project-Warning"
"""Response header carrying a non-fatal lifecycle warning (e.g. an untitled project kept on discard)."""
OPENING_NONE = "none"
"""The expected opening of a request made against a known empty state (no project open)."""

REQUIRE_OPENING = True
"""Whether a main-token change must name its opening (else 428 `ProjectOpeningRequired`).

On by default (strict W, docs/design/project-opening.md, "Compatibility and
rollout"): the desktop shell and UI capture the opening when the user acts and send it on every change,
or `none` from the empty state. A change that names none is refused before anything is selected. The
compatibility pin (a headerless change pinned once at ingress) stays in `CoreState` only for the core's
own API tests (`tests/conftest.py`). Assistant requests always carry the opening their token was
authorized for, so they are checked whatever this says."""


@dataclass
class ProjectScope:
    """What one request expects of the open project (docs/design/project-opening.md).

    `opening` is the opening the caller supplied: from `X-Project-Opening` (or its older name
    `X-Project-Session`), from an image URL's `opening` query, or, for the assistant's agent, from its
    token's authorization (`assistant`). `none` names the empty state. `revision` optionally refuses
    an edit made on an older state of the same opening; it is checked when the operation runs.
    `grant` is the assistant grant step this request holds: a refusal before any effect gives it back.
    `committed` is the request's side of the grant ledger (`CoreState.commit_effect`): set once any of
    its operations committed an effect (a project save, a job admitted, a workflow or record write, or
    one whose outcome is unknown). The step is then spent as that operation ends in its slot; a request
    that ends with it unset gives the step back.

    `pinned` is the server's pin for a request that supplied no opening (the compatibility window): the
    first admission or read pins it, and every later check of the same request compares with it, so one
    request never acts in two openings. It is never mistaken for a supplied opening: strict mode
    (`CoreState.require_opening`) looks at `opening` alone. `served` is the opening the
    request's first passed check saw; the HTTP layer returns it as `X-Project-Opening` on the answer
    unless the route set that header itself.
    """

    opening: str | None = None
    revision: str | None = None
    assistant: bool = False
    grant: GrantUse | None = None
    committed: bool = False
    pinned: str | None = None
    served: str | None = None

    @property
    def session(self) -> str | None:
        """The supplied opening under its older name."""
        return self.opening

    @property
    def supplied(self) -> str | None:
        """The opening the caller named, never the server's pin."""
        return self.opening

    @property
    def expected(self) -> str | None:
        """The opening the request is checked against: the one it supplied, else the server's pin."""
        return self.opening if self.opening is not None else self.pinned


request_scope: contextvars.ContextVar[ProjectScope | None] = contextvars.ContextVar(
    "komadirector_project_scope", default=None
)


@dataclass
class ApiConfig:
    token: str
    allowed_origins: list[str] = field(default_factory=list)
    allowed_hosts: list[str] = field(default_factory=lambda: ["127.0.0.1", "localhost"])


@dataclass(eq=False)
class EventSubscription:
    queue: asyncio.Queue[dict[str, Any]] = field(default_factory=lambda: asyncio.Queue(maxsize=1000))
    overflowed: asyncio.Event = field(default_factory=asyncio.Event)
    closed: asyncio.Event = field(default_factory=asyncio.Event)


class EventBus:
    """Broadcasts JSON events to WebSocket subscribers. `publish` may be called from any thread."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._subscriptions: set[EventSubscription] = set()
        self._lock = threading.Lock()
        self._closed = False

    def bind(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    @property
    def loop(self) -> asyncio.AbstractEventLoop | None:
        return self._loop

    def subscribe(self) -> EventSubscription:
        subscription = EventSubscription()
        with self._lock:
            if self._closed:
                subscription.closed.set()
            else:
                self._subscriptions.add(subscription)
        return subscription

    def unsubscribe(self, subscription: EventSubscription) -> None:
        with self._lock:
            self._subscriptions.discard(subscription)

    def close(self) -> None:
        """End all active WebSocket event streams so server shutdown does not wait on them."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            subscriptions = list(self._subscriptions)
            self._subscriptions.clear()
        loop = self._loop
        if loop is not None and not loop.is_closed():
            for subscription in subscriptions:
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(subscription.closed.set)

    def publish(self, event: dict[str, Any]) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        with self._lock:
            subscriptions = list(self._subscriptions)
        for subscription in subscriptions:
            loop.call_soon_threadsafe(self._offer, subscription, event)

    def _offer(self, subscription: EventSubscription, event: dict[str, Any]) -> None:
        if subscription.overflowed.is_set():
            return  # a publisher may already have scheduled another offer before we unsubscribed
        try:
            subscription.queue.put_nowait(event)
        except asyncio.QueueFull:
            # Stop this stream at the first gap. The WebSocket handler makes the client reconnect.
            subscription.overflowed.set()
            self.unsubscribe(subscription)


@dataclass(frozen=True)
class ModeReceipt:
    """What one assistant mode write did, read under the project lock where it was taken: the
    mode chosen (None: cleared, which is Manual) and the `mode_revision` this choice made (None: not
    taken, such as a downgrade from a project session that is no longer open). A later choice by anyone
    has a higher revision, so a client continues a queued upgrade only from its own write's receipt."""

    mode: PermissionMode | None
    revision: int | None


@dataclass(frozen=True)
class Snapshot:
    """The last committed view of one owner, which reads answer from without joining its queue.

    `project` is a copy of the open project taken at an operation boundary (None: the empty state),
    never changed afterwards. `images` and `runs` are the services of that owner's storage location.
    """

    owner: Owner
    opening: str
    project: OpenProject | None
    images: ImageService | None
    runs: RunStore | None
    folder_key: Path | None = None


def _folder_key(folder: Path) -> Path:
    """Canonical path key for a project folder's pack storage (called outside `self.lock`)."""
    return folder.resolve()


def _frozen_copy(op: OpenProject) -> OpenProject:
    """A copy of `op` that no later operation changes (the committed snapshot's project)."""
    return dataclasses.replace(op, project=op.project.model_copy(deep=True))


class CoreState:
    """The dispatcher of the core's single open project (or the empty state).

    `lock` is the short dispatcher lock: admission, mailbox state, snapshot handoff. No caller holds it
    while waiting for an operation, or for disk, plugin or agent I/O.
    """

    def __init__(
        self,
        settings: SettingsStore | None = None,
        plugins: PluginRegistry | None = None,
        *,
        runner: Runner | None = None,
    ) -> None:
        self.lock = threading.RLock()
        self.events = EventBus()
        self._settings = settings
        if settings is not None:
            settings.on_late_values = self._late_settings
        self._connections: ConnectionsStore | None = None
        self._plugins = plugins
        self._jobs: JobQueue | None = None
        self._stopping = False
        self._saving = False
        self._save_progress: dict[str, int] | None = None
        self._saving_changed = threading.Condition(self.lock)
        self.shutdown_complete = False
        self._shutdown_barrier: concurrent.futures.Future[Any] | None = None
        self.stop_requested = threading.Event()
        """Set when a quit was accepted: a long operation stops at its next safe boundary."""
        self.runner: Runner = runner or ThreadRunner()
        """Which thread runs the queues' operations (`ManualRunner` in the deterministic tests)."""
        self.pin_gate = threading.Lock()
        """Taken while a media handle is acquired and around every filesystem transition that moves or
        removes project files, so a reader never follows a path that is being reused."""
        self.require_opening = REQUIRE_OPENING
        """Whether a change must name its opening (`REQUIRE_OPENING`); tests turn it on."""
        self.proposals = WorkflowProposalStore()
        """Ephemeral in-memory staged workflow edits; cleared on project switch/close."""
        self.workflow_journal = WorkflowJournal()
        """Remote workflow writes whose outcome is not confirmed: their packs' writes stay fenced."""
        self.refresh_fenced: set[tuple[Path, str]] = set()
        """`(project_folder, plugin_id)` pairs whose local pack committed a write (or failed midway)
        and did not reload: their writes wait for a reload of that folder that loads them."""
        self._pack_writes: dict[str, int] = {}
        """How often this core wrote the workflow pack of a plugin id, or may have (`count_pack_write`)."""
        self._trust: ProjectPluginTrustStore | None = None
        self.key_names = KeyNameStore()
        """The names of key variables the user saved on this machine, outside any project folder."""
        self.assistant = AssistantService(self.events.publish)
        """The assistant agent session; idle until the user starts an agent."""
        self.assistant.approval_world = self.approval_world
        self.assistant.plan_saved = lambda: self.settings.get().values.get(ASSISTANT_MODE_KEY) == "plan"
        self._assistant_stop: concurrent.futures.Future[None] | None = None
        self.plugin_health = PluginHealthCache(on_change=self._plugin_health_changed)
        """Health of in-process plugins, shown as `unavailableReason`."""
        self._untitled_lock: Any = None
        self._queue = self._new_queue(None)
        self._snapshot = Snapshot(self._queue.owner, OPENING_NONE, None, None, None)

    # ================================================================== queues and admission

    def _new_queue(self, op: OpenProject | None) -> OperationQueue:
        owner = Owner(op.opening if op is not None else OPENING_NONE, op, op.incarnation if op else None)
        return OperationQueue(owner, lock=self.lock, runner=self.runner, on_settled=self._settled)

    @property
    def queue(self) -> OperationQueue:
        """The current owner's operation queue (the empty-state queue when no project is open)."""
        with self.lock:
            return self._queue

    @property
    def _op(self) -> OpenProject | None:
        """The live open project, for code that runs in its slot or under the dispatcher lock."""
        return cast("OpenProject | None", self._queue.owner.project)

    def _stale(self) -> ProjectError:
        return ProjectChangedError(
            "the open project changed: this request was made for a project that is no longer open"
        )

    def _never_ran(self, op: Operation, error: BaseException) -> BaseException:
        """`error` for an admitted operation that was refused before it ran (its owner was retired or
        the core is shutting down): the assistant grant step its request holds is given back."""
        self._release_grant(op.context.get(request_scope, None))
        log.info("%s refused before it ran (%s)", op.name, type(error).__name__)
        return error

    @staticmethod
    def _switching() -> ProjectError:
        return ProjectChangedError("the open project is being switched; this request was not run")

    def _admission_check(self, queue: OperationQueue, kind: Kind, *, allow_saving: bool = False) -> None:
        """Under the lock: refuse a request for another opening, or a change while Save as copies.

        Runs before anything is selected or queued. Strict mode looks only at the supplied opening: a
        server pin never stands in for it. A request that supplied none is pinned to
        the owner at its first admission (the compatibility window). Every refusal gives back the
        assistant grant step the request holds.
        """
        scope = request_scope.get()
        current = queue.owner.opening
        if scope is not None:
            if scope.supplied is None:
                if kind in (Kind.WRITE, Kind.LIFECYCLE) and self.require_opening:
                    log.warning("change refused: it names no project opening")
                    self._refuse(
                        ProjectOpeningRequired(
                            f"this change must name the project opening it was made for ({OPENING_HEADER})"
                        )
                    )
                if scope.pinned is None:
                    scope.pinned = current
            if scope.expected != current:
                log.warning(
                    "%s refused: made for opening %s, open is %s",
                    "read" if kind is Kind.READ else "change",
                    scope.expected,
                    current,
                )
                self._refuse(self._stale())
        if (kind is Kind.LIFECYCLE or (kind is Kind.WRITE and not allow_saving)) and self._saving:
            self._refuse(
                ProjectSavingError("the project is being saved to a new folder; wait for Save as to finish")
            )
        if scope is not None and scope.served is None:
            scope.served = current

    def _admit(
        self, name: str, fn: Callable[[], T], kind: Kind, *, allow_saving: bool = False
    ) -> concurrent.futures.Future[T]:
        """Check the request at admission and queue `fn` on the current owner's queue."""
        return self._admit_op(name, fn, kind, allow_saving=allow_saving)[1].future

    def _admit_op(
        self, name: str, fn: Callable[[], T], kind: Kind, *, allow_saving: bool = False
    ) -> tuple[OperationQueue, Operation]:
        """`_admit`, returning the queue and the admitted operation."""
        op = Operation(name=name, kind=kind, fn=self._settling(fn), context=contextvars.copy_context())
        with self.lock:
            queue = self._queue
            self._admission_check(queue, kind, allow_saving=allow_saving)
            try:
                queue.submit(op, stale=self._stale, busy=self._switching)
            except ProjectError as e:
                self._refuse(e)
            if kind is Kind.LIFECYCLE:
                # The switch barrier: later project requests are refused until it settles. The seal
                # names this operation, so only its own failure opens admission again.
                queue.seal(self._seal_reason(op))
        return queue, op

    def _settling(self, fn: Callable[[], T]) -> Callable[[], T]:
        """`fn`, followed in its slot by the grant ledger's settlement.

        After `fn` (also when it raised) a request whose operation committed an effect spends the
        grant step it holds, before the slot is released and before the answer can reach the agent;
        the effects the route noted are attached by then. A step nothing committed stays reserved
        until the request ends (the HTTP layer gives it back), so a later operation of the same request
        can still commit with it.
        """

        def settled() -> T:
            scope = request_scope.get()
            try:
                return fn()
            finally:
                if scope is not None and scope.grant is not None and scope.committed:
                    scope.grant.spend()
                if scope is not None and scope.grant is not None:
                    scope.grant.leave()  # its change blocks ended: a Stop waiting for them answers

        return settled

    def _shutting_down(self, op: Operation) -> BaseException:
        return self._never_ran(op, JobError("the core is shutting down"))

    @staticmethod
    def _seal_reason(op: Operation) -> str:
        return f"lifecycle {op.name} {op.id}"

    def run(
        self, name: str, fn: Callable[[], T], *, kind: Kind = Kind.WRITE, allow_saving: bool = False
    ) -> T:
        """Run `fn` as one operation in the open owner's slot and return its result.

        Called from a request thread: the request is checked at admission, queued, and this waits for
        the result (a disconnect does not change the outcome of an operation that started). Called from
        inside a slot, `fn` composes inline: an operation never queues behind itself. A lifecycle
        operation that fails before its handoff opens admission again.
        """
        slot = current_slot()
        if slot is not None:
            if slot.owner.retired:
                log.info("operation %s refused: its owner was retired", name)
                self._refuse(self._stale())
            return fn()
        # A refused admission raises here, before anything is sealed: it never opens a seal that
        # another lifecycle operation holds.
        queue, op = self._admit_op(name, fn, kind, allow_saving=allow_saving)
        try:
            return cast("T", op.future.result())
        finally:
            if kind is Kind.LIFECYCLE:
                with self.lock:
                    queue.unseal(self._seal_reason(op))

    def operation(
        self, name: str, kind: Kind = Kind.WRITE, *, allow_saving: bool = False
    ) -> Callable[[Callable[P, T]], Callable[P, T]]:
        """Decorate a sync route so its whole body runs as one operation (`run`).

        The wrapper keeps the route's signature (FastAPI reads it through `__wrapped__`).
        """

        def decorate(route: Callable[P, T]) -> Callable[P, T]:
            @functools.wraps(route)
            def queued(*args: P.args, **kwargs: P.kwargs) -> T:
                return self.run(name, lambda: route(*args, **kwargs), kind=kind, allow_saving=allow_saving)

            return queued

        return decorate

    def admission_check(self, *, write: bool = True, allow_saving: bool = False) -> str:
        """Check the request as admission would, without queuing anything; return the open opening.

        For a command whose effect is global, such as pausing the job queue: W validation at command
        admission, then the global effect.
        """
        with self.lock:
            queue = self._queue
            self._admission_check(queue, Kind.WRITE if write else Kind.READ, allow_saving=allow_saving)
            return queue.owner.opening

    def post(self, queue: OperationQueue, name: str, fn: Callable[[], T]) -> concurrent.futures.Future[T]:
        """Post a message to the owner a background worker captured (a completion, a cache entry).

        Messages use reserved capacity and run in that owner's slot. When the owner was retired first,
        the future fails with `OperationDiscarded` and `fn` never runs. Posting to the queue whose slot
        the caller holds runs `fn` inline.
        """
        if current_slot() is queue:
            done: concurrent.futures.Future[T] = concurrent.futures.Future()
            try:
                done.set_result(fn())
            except BaseException as e:
                done.set_exception(e)
            return done
        op = Operation(name=name, kind=Kind.MESSAGE, fn=fn, context=contextvars.copy_context())
        with self.lock:
            try:
                queue.submit(op, stale=self._stale, busy=self._switching)
            except OperationDiscarded:
                log.info("message %s discarded: its owner was retired", name)
                op.future.set_exception(OperationDiscarded(name))
        return op.future

    def completion_publisher(self) -> Publisher:
        """A job publisher bound to the owner whose slot calls this (job admission).

        The job's completion becomes a message to that owner. It publishes only while the owner is
        live and still has the storage incarnation the job was admitted for; otherwise (or when the
        owner was retired before the message ran) the job's result is discarded (`ResultDiscarded`)
        and its private output removed.
        """
        queue = current_slot()
        if queue is None:
            raise RuntimeError("jobs are admitted in their owner's slot")
        owner = queue.owner
        incarnation = owner.incarnation

        def publish(complete: Callable[[], JobInfo]) -> JobInfo:
            def in_slot() -> JobInfo:
                if owner.retired or owner.incarnation != incarnation:
                    log.info("job completion discarded: its storage was replaced")
                    raise ResultDiscarded("the project closed before the result was saved")
                return complete()

            future = self.post(queue, "job.complete", in_slot)
            try:
                return future.result()
            except OperationDiscarded:
                raise ResultDiscarded("the project closed before the result was saved") from None

        return publish

    @staticmethod
    def job_private_root() -> Path:
        """Private output storage for running jobs, outside every project folder (`<config>/jobs`)."""
        return config_dir() / "jobs"

    def in_slot(self) -> bool:
        """Whether the caller runs in the current owner's slot."""
        slot = current_slot()
        return slot is not None and slot is self._queue

    def _settled(self, queue: OperationQueue, op: Operation) -> None:
        """After every operation, before its slot is released: publish the committed snapshot."""
        if op.kind is Kind.READ:
            return
        with self.lock:
            if queue is self._queue and not queue.owner.retired:
                self._publish_snapshot()

    def commit(self) -> None:
        """Publish the current owner's state as the committed snapshot now (in its slot).

        Called at commit points inside a long operation (Save as relocating) and before an event that
        tells clients to read again, so the read they make sees the change.
        """
        with self.lock:
            slot = current_slot()
            if slot is self._queue and not self._queue.owner.retired:
                self._publish_snapshot()

    def _publish_snapshot(self) -> None:
        """Under the lock: copy the live project into a new committed snapshot."""
        self._snapshot = self._build_snapshot(self._queue)

    def _build_snapshot(self, queue: OperationQueue) -> Snapshot:
        """A committed snapshot of `queue`'s owner as it is now (it may raise; nothing is published)."""
        owner = queue.owner
        op = owner.project
        previous = self._snapshot
        if op is None:
            return Snapshot(owner, owner.opening, None, None, None)
        frozen = _frozen_copy(op)
        same = (
            previous.owner is owner and previous.project is not None and previous.project.folder == op.folder
        )
        images = (
            previous.images if same and previous.images is not None else self._image_service(queue, frozen)
        )
        runs = previous.runs if same and previous.runs is not None else RunStore(op.folder)
        images.op = frozen
        return Snapshot(owner, owner.opening, frozen, images, runs, previous.folder_key if same else None)

    def _image_service(self, queue: OperationQueue, frozen: OpenProject) -> ImageService:
        owner = queue.owner
        folder, incarnation = frozen.folder, owner.incarnation

        def publish(write: Callable[[], None]) -> None:
            """Thumbnail cache publication enters the owning queue."""

            def in_slot() -> None:
                live = owner.project
                if owner.retired or live is None or live.folder != folder or owner.incarnation != incarnation:
                    log.info("thumbnail not cached: the project moved or closed while it was decoded")
                    return
                with self.pin_gate:
                    write()

            self.post(queue, "images.cache", in_slot)

        return ImageService(frozen, publish=publish)

    @property
    def snapshot(self) -> Snapshot:
        """The last committed snapshot of the current owner."""
        with self.lock:
            return self._snapshot

    def cancel_all_jobs(self) -> list[str]:
        """Cancel every queued and running job in the core's job queue.

        Returns:
            Ids of the jobs whose cancellation was requested.
        """
        if self._jobs is None:
            return []
        return self._jobs.cancel_all()

    # ================================================================== lifecycle handoff

    def handoff(
        self,
        op: OpenProject | None,
        announce: Callable[[], None] | None = None,
        *,
        discarded: Path | None = None,
    ) -> None:
        """Hand the core from the owner whose slot runs this to a new owner of `op` (None: the empty state).

        Call in the current owner's slot (a lifecycle operation). Two phases:

        - **Prepare** (may raise; nothing is handed off yet, so the caller may roll its own storage
          changes back): mint a fresh opening id (also for the same folder), cancel the predecessor's
          jobs, load the successor's project plugins (staged, not published), build its queue and
          first snapshot. A failure drops the staged plugins.
        - **Commit** (never raises): in one dispatcher step publish the successor's queue and snapshot,
          with the successor's project plugins, retire the predecessor (its waiting requests answer
          stale, its waiting messages are dropped),
          revoke the assistant's authority, reset a stored Auto or Accept edits in memory (before
          any client is told to read) and run `announce`, so the project event is ordered before
          anything the successor can publish. The successor stays sealed while the settings write, the
          assistant stop and the shell's `on_project_switched` line run outside the lock; a failure
          there is logged and never undoes the handoff.

        Once this returns, or raises from anything but the prepare phase, the successor is live:
        callers must never roll back storage after it.
        """
        slot = current_slot()
        if slot is None or slot is not self._queue:
            raise RuntimeError("a lifecycle handoff runs in the current owner's slot")
        old = slot.owner.project
        old_opening = slot.owner.opening
        # ---- prepare: may raise, nothing is published yet
        if op is not None:
            op.opening = new_opening()
        if self._jobs is not None:
            self._jobs.cancel_all()
        self.proposals.clear()
        registry = self._plugins
        # The successor's project plugins, loaded in the predecessor's slot and not yet published:
        # they are installed with the successor's first snapshot, in the same dispatcher step.
        staged: StagedProject | None = None
        if registry is not None and op is not None:
            staged = registry.load_project(op.folder)
        try:
            folder_key = _folder_key(op.folder) if op is not None else None
            successor = self._new_queue(op)
            successor.seal(HANDOFF_SEAL)  # opened again once the post-commit steps below are done
            first = dataclasses.replace(self._build_snapshot(successor), folder_key=folder_key)
        except BaseException:
            if staged is not None:
                registry.discard_staged(staged)  # type: ignore[union-attr]
            raise
        if op is not None:
            # Before the project event, which makes clients read the history. It only follows where the
            # folder was saved to, so it needs no undoing should the handoff fail after all.
            self._after_swap(
                "finish moving the assistant history",
                lambda: self.assistant.finish_history_move(op.folder),
            )
            self._after_swap(
                "save unsaved assistant history",
                lambda: self.assistant.retry_unsaved(op.folder),
            )
        # Loaded here: the first use reads settings.json, which must not happen under the lock.
        self._after_swap("load the settings", lambda: self.settings)
        mode_reset = False

        def reset_mode() -> None:
            nonlocal mode_reset
            mode_reset = self.settings.reset_session_assistant_mode()

        # ---- commit: cannot fail; each step after the swap only logs its own failure
        published: Published | None = None
        with self.lock:
            previous = self._snapshot
            self._queue = successor
            self._snapshot = first
            if registry is not None:
                published = (
                    registry.publish_project(staged) if staged is not None else registry.detach_project()
                )
            if folder_key is not None and staged is not None:
                self._release_refresh_fenced(folder_key, staged)
            self._after_swap(
                "retire the previous owner", lambda: slot.retire(lambda o: self._never_ran(o, self._stale()))
            )
            self._after_swap("retire the previous image service", lambda: self._retire_images(previous))
            self._after_swap("set the log project", lambda: logs.set_project(op.folder.name if op else None))
            # The folder name only: a full path shows the user's folders.
            log.info(
                "project %s: %s",
                "opened" if op else "closed",
                (op.folder if op else old.folder if old is not None else Path()).name,
            )
            log.info(
                "project opening %s -> %s; assistant mode back to manual, session choice cleared",
                old_opening,
                successor.owner.opening,
            )
            self._after_swap(
                "revoke the assistant",
                lambda: self.assistant.revoke_for_project_switch(op.opening if op else None),
            )
            # Auto and Accept edits are for one project session: the dock's stored mode goes back to
            # manual too, in memory and before `announce`. The events make clients read the
            # settings, and none follows to correct an Auto read too early.
            self._after_swap("reset the assistant mode to manual", reset_mode)
            if announce is not None:
                self._after_swap("announce the project change", announce)
        # ---- post-commit, outside the dispatcher lock (no disk or pipe I/O under it F8)
        # If the file cannot be written the stored value still reads manual (fail closed), and `start`
        # would not honour the old mode anyway.
        if mode_reset:
            log.info("stored assistant mode reset to manual; saving it")
            self._after_swap(
                "save the assistant mode reset to manual", lambda: self.settings.save_reset_assistant_mode()
            )
        self._after_swap(
            "update untitled folder lock", lambda: self.acquire_untitled_lock(op.folder if op else None)
        )
        if discarded is not None:
            self._after_swap(
                "drop discarded project's unsaved assistant history",
                lambda: self.assistant.discard_project(discarded),
            )
        self._after_swap("schedule the assistant stop", self._schedule_assistant_stop)
        if self.on_project_switched is not None:
            hook = self.on_project_switched
            self._after_swap("tell the shell", lambda: hook(op.folder if op else None))
        if published is not None:
            replaced = published.replaced
            # A reopen of the same folder leaves the old instances to the jobs that hold them.
            self._after_swap("close the previous project's plugins", lambda: close_entries(replaced))
            if published.result.changed:
                changed = published.result.changed_ids
                tag = successor.owner.opening
                self._after_swap(
                    "publish plugins.changed", lambda: self._publish_plugins_changed(changed, opening=tag)
                )
        with self.lock:
            successor.unseal(HANDOFF_SEAL)

    @staticmethod
    def _retire_images(snapshot: Snapshot) -> None:
        if snapshot.images is not None:
            snapshot.images.retire()  # a decode still running never fills the cache of what follows

    @staticmethod
    def _after_swap(what: str, step: Callable[[], object]) -> bool:
        """Run one step after a handoff's point of no return: a failure is logged, never raised.

        Returns whether the step went through.
        """
        try:
            step()
        except Exception as e:
            log.error("project handoff: could not %s (%s)", what, logs.describe_error(e))
            logs.log_error_detail(log, e)
            return False
        return True

    def _schedule_assistant_stop(self) -> None:
        """End the retired thread's ACP session on the event loop; it then publishes the new opening's
        empty, stopped assistant view (`stop_for_project_switch`)."""
        loop = self.events.loop
        if loop is None or loop.is_closed():
            self.assistant.publish_status()
            return
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is loop:
            loop.create_task(self.assistant.stop_for_project_switch())
        else:
            self._assistant_stop = asyncio.run_coroutine_threadsafe(
                self.assistant.stop_for_project_switch(), loop
            )

    def set_project(self, op: OpenProject | None) -> None:
        """Install a project (or none) as a new opening: a lifecycle operation with no request checks.

        Startup and tests use it; the routes run their own lifecycle operations. Inside a slot it runs
        inline.
        """

        def install() -> None:
            self.handoff(op)

        token = request_scope.set(None)
        try:
            self.run("project.install", install, kind=Kind.LIFECYCLE)
        finally:
            request_scope.reset(token)
        self.wait_assistant_stopped()

    def relocate_project(self, op: OpenProject, *, folder_key: Path | None = None) -> RelocationProblems:
        """Save as moved the open project to `op.folder`: the same opening in new storage.

        Call in the owner's slot. `op` takes over the opening id and continues its revision (the folder
        change counts as one) and gets a new storage incarnation. Nothing is cancelled or revoked;
        folder-backed services follow the new folder, the assistant's history moves, and the snapshot
        is published at once (a commit point inside the Save as operation).

        Pass `folder_key` resolved before the copy started so nothing after publish can fail computing
        the target's canonical key. It raises only before that point. Each step after it runs whatever
        happened to the others, and the answer says which did not go through.
        """
        slot = current_slot()
        if slot is None or slot is not self._queue:
            raise RuntimeError("Save as relocates in the current owner's slot")
        old = slot.owner.project
        if old is None:
            raise NoProjectOpenError("no project is open")
        op.opening = old.opening
        op.revision = old.revision + 1
        op.incarnation = new_incarnation()
        op.prompt_writes = old.prompt_writes
        op.history = old.history
        self.proposals.clear()
        with self.lock:
            old_key = self._snapshot.folder_key
        if old_key is None:
            old_key = _folder_key(old.folder)
        new_key = folder_key if folder_key is not None else _folder_key(op.folder)
        registry = self._plugins
        staged = registry.load_project(op.folder) if registry is not None else None
        published: Published | None = None
        with self.lock:
            if self._snapshot.images is not None:
                self._snapshot.images.retire()
            slot.owner.project = op
            slot.owner.incarnation = op.incarnation
            if registry is not None and staged is not None:
                published = registry.publish_project(staged)
            self._relocate_refresh_fenced(old_key, new_key, staged)
            self._snapshot = dataclasses.replace(self._build_snapshot(self._queue), folder_key=new_key)
            # First: from here on the live thread is saved to the new folder.
            self.assistant.relocate(op.folder)
            done = [self._after_swap("set the log project", lambda: logs.set_project(op.folder.name))]
            log.info(
                "project relocated: %s -> %s (opening %s kept)", old.folder.name, op.folder.name, op.opening
            )
            hook = self.on_project_switched
        if hook is not None:  # outside the lock; the slot keeps the shell's lines in order
            done.append(self._after_swap("tell the shell", lambda: hook(op.folder)))
        done.append(self._after_swap("release untitled folder lock", self.release_untitled_lock))
        if published is not None:
            replaced = published.replaced
            done.append(
                self._after_swap("close the previous folder's plugins", lambda: close_entries(replaced))
            )
            if published.result.changed:
                changed = published.result.changed_ids
                done.append(
                    self._after_swap(
                        "publish plugins.changed", lambda: self._publish_plugins_changed(changed)
                    )
                )
        moves: list[MoveResult] = []
        self._after_swap(
            "move the assistant history",
            lambda: moves.append(self.assistant.move_history(old.folder, op.folder)),
        )
        self._after_swap(
            "relocate unsaved assistant history",
            lambda: self.assistant.relocate_unsaved(old.folder, op.folder),
        )
        return RelocationProblems(
            history=not moves or moves[0].left > 0,
            history_retry=bool(moves) and moves[0].retry,
            other=not all(done),
        )

    def wait_assistant_stopped(self, timeout: float = 10.0) -> None:
        """Wait (outside `self.lock` and every slot) for an assistant stop scheduled by a handoff."""
        with self.lock:
            fut, self._assistant_stop = self._assistant_stop, None
        if fut is not None:
            with contextlib.suppress(Exception):
                fut.result(timeout=timeout)

    # ================================================================== plugins and stores

    def _plugin_health_changed(self, plugin_id: str) -> None:
        # A health check answered after the list was read: the UI reads it again (not forgetting the answer).
        self.events.publish({"type": "plugins.changed", "pluginIds": [plugin_id]})

    def _publish_plugins_changed(
        self, plugin_ids: tuple[str, ...] | list[str], *, opening: str | None = None
    ) -> None:
        """Tell clients to read the plugin list again, tagged with the opening it belongs to (.9):
        `opening`, else the owner whose slot calls this, else the open one."""
        for plugin_id in plugin_ids:
            self.plugin_health.forget(plugin_id)
        if opening is None:
            slot = current_slot()
            with self.lock:
                opening = slot.owner.opening if slot is not None else self._queue.owner.opening
        self.events.publish({"type": "plugins.changed", "pluginIds": list(plugin_ids), "opening": opening})

    def fence_refresh(self, plugin_id: str, folder: Path | None) -> None:
        """Fence local workflow edits of `plugin_id` in `folder` until a reload of `folder` loads it.

        Args:
            plugin_id: Workflow pack plugin id whose local reload failed or outcome is unknown.
            folder: Project folder that holds the pack (ignored if None).
        """
        if folder is None:
            return
        with self.lock:
            snap = self._snapshot
            if snap.project is not None and snap.project.folder == folder and snap.folder_key is not None:
                self.refresh_fenced.add((snap.folder_key, plugin_id))
                return
        resolved = _folder_key(folder)
        with self.lock:
            self.refresh_fenced.add((resolved, plugin_id))

    def is_refresh_fenced(self, plugin_id: str, folder: Path | None) -> bool:
        """Return whether local workflow edits of `plugin_id` in `folder` wait for a reload.

        Args:
            plugin_id: Workflow pack plugin id to check.
            folder: Project folder that holds the pack (None is never locally fenced).
        """
        if folder is None:
            return False
        with self.lock:
            if not self.refresh_fenced:
                return False
            snap = self._snapshot
            if snap.project is not None and snap.project.folder == folder and snap.folder_key is not None:
                return (snap.folder_key, plugin_id) in self.refresh_fenced
        resolved = _folder_key(folder)
        with self.lock:
            return (resolved, plugin_id) in self.refresh_fenced

    def _release_refresh_fenced(self, key_folder: Path, staged: StagedProject) -> None:
        """Under `self.lock`: lift local refresh fences in `key_folder` that `staged` loaded cleanly."""
        if not self.refresh_fenced:
            return
        for fenced_folder, plugin_id in list(self.refresh_fenced):
            if fenced_folder == key_folder and (plugin_id in staged.plugins or not staged.problems):
                self.refresh_fenced.discard((fenced_folder, plugin_id))
                log.info("plugin %s reloaded: its workflow writes may go on", plugin_id)

    def _relocate_refresh_fenced(self, old_key: Path, new_key: Path, staged: StagedProject | None) -> None:
        """Under `self.lock`: carry unresolved local fences from `old_key` to `new_key` on Save as."""
        if not self.refresh_fenced:
            return
        if staged is not None:
            self._release_refresh_fenced(new_key, staged)
        for fenced_folder, plugin_id in list(self.refresh_fenced):
            if fenced_folder != old_key:
                continue
            if staged is None or (plugin_id not in staged.plugins and staged.problems):
                self.refresh_fenced.add((new_key, plugin_id))
                log.warning(
                    "workflow pack %s stays fenced after Save as: its reload did not succeed", plugin_id
                )

    def reload_project_plugins(self) -> ReloadResult:
        """Reload the open project's plugins as one queued swap and broadcast `plugins.changed` if changed.

        An operation of the open owner (inline when called in its slot, such as after a workflow
        write): the plugins are loaded and published for that owner's own folder, so a reload never
        reaches another opening. Local refresh fences for this folder
        whose packs load cleanly are released.
        """

        def reload() -> ReloadResult:
            op = self._op
            registry = self.plugins
            if op is None:
                return ReloadResult()
            with self.lock:
                folder_key = self._snapshot.folder_key
            if folder_key is None:
                folder_key = _folder_key(op.folder)
            staged = registry.load_project(op.folder)
            with self.lock:
                published = registry.publish_project(staged)
                self._release_refresh_fenced(folder_key, staged)
            close_entries(published.replaced)
            if published.result.changed:
                self._publish_plugins_changed(published.result.changed_ids)
            return published.result

        return self.run("plugins.reload", reload)

    def release_grant(self) -> None:
        """Give back the assistant grant step the current request holds.

        The call was refused before any effect (a confirmed refusal), so the same approved call can be
        tried again. A request that already committed an effect keeps its step spent.
        """
        self._release_grant(request_scope.get())

    def seen_by_user(self) -> bool:
        """Whether the user made the current request in the app, or allowed this very call on its card.

        A grant the core issued without a card (a permission mode, an earlier Always allow) is not
        seen, so a workflow pack written with it is not trusted. Taken only from the request's
        authorization and the core's own grant, never from a field of the request. Without either
        (no scope, an assistant request without a grant): False.
        """
        scope = request_scope.get()
        if scope is None:
            return False
        if scope.grant is None:
            return not scope.assistant
        return scope.grant.grant.on_card

    def job_limit(self) -> PluginFacts | None:
        """The facts a job of the current request is held to; None when it has no such limit.

        A request with an assistant grant is limited unless the user agreed to an external job on the card
        (`Grant.external_consent`). A request of the user, who starts the job by hand, never is.

        Raises:
            AssistantError: If the grant has neither that consent nor any facts.
        """
        scope = request_scope.get()
        if scope is None or scope.grant is None or scope.grant.grant.external_consent:
            return None
        facts = scope.grant.grant.local_only
        if facts is None:
            log.warning("job refused: its assistant grant allows no job")
            raise AssistantError("this approval does not cover a job")
        return facts

    def plugin_identity(self, entry: Registered) -> PluginIdentity:
        """Return which plugin an entry is now, with the core's own writes of its workflow pack.

        Args:
            entry: The registry entry.

        Returns:
            What an approval of the assistant holds, and is compared with (`plugins.plugin_identity`).
        """
        with self.lock:
            edits = self._pack_writes.get(entry.plugin.id, 0)
        return plugin_identity(entry, edits)

    def count_pack_write(self, plugin_id: str) -> None:
        """Count a write of a plugin's workflow pack, also one that only may have been made.

        The count is never set back, so an approval cannot fit again after a project switch or Save as.

        Args:
            plugin_id: The plugin whose pack was written.
        """
        with self.lock:
            self._pack_writes[plugin_id] = self._pack_writes.get(plugin_id, 0) + 1

    def check_job_plugin(self, entry: Registered) -> None:
        """Refuse a job of the assistant on another plugin than its approval was given for.

        In the slot that admits the job, which then runs exactly this entry's plugin. A request of the
        user has no approval and is never refused.

        Args:
            entry: The registry entry that would run the job.

        Raises:
            ApprovalOutdatedError: If the plugin was replaced, or its workflow pack edited; the approval
                has ended.
        """
        scope = request_scope.get()
        if scope is None or scope.grant is None or scope.grant.grant.plugin == self.plugin_identity(entry):
            return
        log.warning("job refused: plugin %s was replaced or edited after its approval", entry.plugin.id)
        self.withdraw_grant()
        raise ApprovalOutdatedError(
            f"the plugin {entry.plugin.id} was replaced or edited after this job was allowed, so the job was "
            "not started and the approval has ended; ask for the job again to run it as it is now"
        )

    def withdraw_grant(self) -> None:
        """End the assistant grant the current request holds: its change was refused for good.

        For a refusal the same call must not get past later, such as a draft over texts that changed.
        Without a grant it does nothing.
        """
        scope = request_scope.get()
        if scope is not None and scope.grant is not None and not scope.committed:
            scope.grant.withdraw()

    def commit_effect(self) -> None:
        """Record in the grant ledger that the current request committed an effect (or may have).

        Called where the effect commits: a job admitted, a workflow or record write (an unknown remote
        outcome counts as committed), and by `project()` and `guard()` when their block saved the
        project. The grant step the request holds is then spent as its operation ends in the slot
        (`_settling`), never given back; outside a slot it is spent at once.
        """
        scope = request_scope.get()
        if scope is None:
            return
        if not scope.committed:
            log.info("request committed an effect%s", " with an assistant grant" if scope.grant else "")
        scope.committed = True
        if scope.grant is not None and current_slot() is None:
            scope.grant.spend()

    def spend_grant(self) -> None:
        """Spend the assistant grant step the current request holds (`commit_effect`).

        Its effect committed or may have (an unknown outcome counts as committed), so it is never used
        twice.
        """
        self.commit_effect()

    def check_grant(self) -> None:
        """In a slot, before a change: refuse it when the request's grant step was withdrawn since.

        A reserved step whose grant was revoked (Stop, a downgrade, a project switch) or expired after
        the request was authorized commits nothing: `GrantWithdrawnError` (403). A step that passes
        is registered as changing in the same lock
        (`GrantUse.enter`) until its operation ends (`_settling`), so Stop answers 202 immediately. Its
        cleanup waits for settlement before reporting completion.

        Then what the change replaces is compared with what it was at the approval: changed since, the
        change is refused for good and the approval ends, `ApprovalOutdatedError` (409).
        """
        scope = request_scope.get()
        use = scope.grant if scope is not None else None
        if scope is None or use is None or use.state != "reserved":
            return
        if not use.enter():
            log.warning("change refused: its assistant grant was withdrawn after authorization")
            self._refuse(GrantWithdrawnError("the approval for this change was withdrawn; ask again"))
        if not scope.committed and use.outdated(self.approval_world()):
            log.warning("change refused: what it replaces was changed after its approval")
            self.withdraw_grant()
            raise ApprovalOutdatedError(
                "what this change replaces was changed after the approval, so nothing was written and the "
                "approval has ended; read the project again and ask the user"
            )

    def approval_world(self) -> World:
        """What the core knows now of what approvals name: the live project in a slot, else the snapshot's."""
        slot = current_slot()
        op = slot.owner.project if slot is not None else self.snapshot.project

        def pack(plugin_id: str) -> WorkflowPackRead | None:
            plugin = self.plugins.get(plugin_id)
            if plugin is None or op is None or not is_workflow_editable(plugin):
                return None
            folder = None if runner_of(plugin) == REMOTE else op.folder
            return cast(WorkflowEditable, plugin).read_workflow_pack(folder)

        def uses_intent(plugin_id: str) -> bool:
            plugin = self.plugins.get(plugin_id)
            return plugin is not None and "intent" in plugin.capabilities

        return World(op.project if op is not None else None, pack, self.proposals.get, uses_intent)

    def pack_written(self, plugin_id: str, *, known: bool = True) -> None:
        """In the slot, after a workflow pack was written: outstanding approvals that replace it look again.

        Those for a job on it end if it is on a remote server (`count_pack_write`).
        `known` False: the outcome is unknown, so nobody can say what they would replace now.
        """
        self.count_pack_write(plugin_id)
        scope = request_scope.get()
        use = scope.grant if scope is not None and known else None
        self.assistant.pack_written(self.approval_world(), plugin_id, use)

    def register_project_plugin(self, plugin: object, *, origin: str) -> Plugin:
        """Register or replace one project-scoped plugin and broadcast `plugins.changed`.

        A write operation of the open owner: it runs after the job admissions queued before it, so a
        job always runs the implementation its settings and cache key were made for.
        """

        def register() -> Plugin:
            if self._op is None:
                raise NoProjectOpenError("no project is open")
            registered = self.plugins.register_project_plugin(plugin, origin=origin)
            log.info("project plugin registered: %s", registered.id)
            self._publish_plugins_changed([registered.id])
            return registered

        return self.run("plugins.register", register)

    def unregister_project_plugin(self, plugin_id: str) -> bool:
        """Remove one project-scoped plugin and broadcast `plugins.changed` if it was present.

        A write operation of the open owner, ordered with job admissions like `register_project_plugin`.
        """

        def unregister() -> bool:
            removed = self.plugins.unregister_project_plugin(plugin_id)
            if removed:
                log.info("project plugin unregistered: %s", plugin_id)
                self._publish_plugins_changed([plugin_id])
            return removed

        return self.run("plugins.unregister", unregister)

    @property
    def settings(self) -> SettingsStore:
        """Loaded on first use, so building the app touches no user files."""
        with self.lock:
            if self._settings is None:
                self._settings = SettingsStore()
                self._settings.on_late_values = self._late_settings
            return self._settings

    def _late_settings(self) -> None:
        """settings.json was read after the start: clients that have the defaults read again."""
        self.events.publish({"type": "settings.changed"})

    @property
    def trust(self) -> ProjectPluginTrustStore:
        """Per-machine trust store for project-local workflow packs, outside any project folder."""
        with self.lock:
            if self._trust is None:
                self._trust = ProjectPluginTrustStore()
            return self._trust

    @property
    def connections(self) -> ConnectionsStore:
        """Connection values and handed-over secrets, applied to the environment on load.

        `serve` loads it at start, so the real environment variables of that moment are the ones that
        win; plugin discovery and the job queue load it too, so plugins always see the saved values.
        """
        with self.lock:
            if self._connections is None:
                self._connections = ConnectionsStore()
                self._connections.on_late_values = self.connections_changed
            return self._connections

    def connections_changed(self, names: list[str]) -> None:
        """After connection values changed (`names`: their environment variables): restart and announce."""
        if names:
            # Running jobs go on; the next job of a process plugin starts it with the new environment.
            self.restart_process_plugins()
        # A key or a server address may have changed: plugins are checked again on the next list.
        self.plugin_health.forget()
        self.events.publish({"type": "connections.changed"})

    def record_recovered_save_as(self, recovered: SaveAsRecovery) -> None:
        """Finish an interrupted Save as that had published: its target joins Recent and gets the history.

        A step that fails is logged; it never keeps the project from opening.
        """
        try:
            self.settings.touch_recent(recovered.target)
        except OSError as e:
            log.warning(
                "could not add recovered Save as target %s to Recent (%s)",
                recovered.target.name,
                logs.describe_error(e),
            )
            logs.log_error_detail(log, e)
        try:
            self.assistant.move_history(recovered.source, recovered.target)
        except Exception as e:
            log.error("could not move the history of a recovered Save as (%s)", logs.describe_error(e))
            logs.log_error_detail(log, e)

    def restart_process_plugins(self) -> None:
        """After a connection change: each process plugin restarts with the new environment when idle.

        All of them begin before the first wait for an old process: while one hangs for its 5 s, a job
        of another would still start with the old environment.
        """
        with self.lock:
            plugins = self._plugins
        waits: list[tuple[str, Callable[[], None]]] = []
        for r in plugins.entries() if plugins is not None else []:
            begin = getattr(r.plugin, "begin_restart", None)
            if callable(begin) and (wait := begin()) is not None:
                waits.append((r.plugin.id, wait))
        for plugin_id, wait in waits:
            try:
                wait()
            except Exception as e:  # the others still have to be stopped
                log.warning(
                    "plugin %s: its old process was not stopped (%s)", plugin_id, logs.describe_error(e)
                )

    @property
    def plugins(self) -> PluginRegistry:
        """Discovered on first use (entry points and the user plugin folder; the core has no built-ins)."""
        with self.lock:
            if self._plugins is None:
                self.connections  # noqa: B018 - discovery reads connection values (a pack folder)
                self._plugins = discover()
                if self._op is not None:
                    self._plugins.set_project(self._op.folder)
            return self._plugins

    @property
    def jobs(self) -> JobQueue:
        """Created on first use; job events go to the event bus."""
        with self.lock:
            if self._jobs is None:
                if self._stopping:
                    raise JobError("the core is shutting down")
                self._jobs = JobQueue(self.plugins, on_event=self._job_event)
            return self._jobs

    def _job_event(self, kind: str, info: JobInfo) -> None:
        if info.state is JobState.FAILED:
            # A failed job may mean its plugin went offline: the next plugin list checks it again.
            self.plugin_health.forget(info.plugin_id)
        if self.on_job_event is not None:
            # Tagged with the job's own opening, never the one open when the event is sent.
            self.events.publish(
                {"type": kind, "job": self.on_job_event(info), "opening": info.scope or OPENING_NONE}
            )

    def job_scope(self) -> str | None:
        """The opening of the open project (jobs are stamped with it); None when none is open."""
        with self.lock:
            return self._op.opening if self._op is not None else None

    def current_opening(self) -> str:
        """The open project's opening, or `none`."""
        with self.lock:
            return self._queue.owner.opening

    def require_idle_jobs(
        self, message: str = "Finish or cancel queued and running jobs before cleaning up candidates."
    ) -> None:
        """Refuse when this opening has unfinished jobs or waiting completions.

        Call in the owner's slot, where job admission also runs. Jobs of a previous project that were
        already cancelled and are only winding down do not count; a completion still waiting
        to be published in this owner's queue does.
        """
        with self.lock:
            waiting = [
                op for op in self._queue.pending() if op.kind is Kind.MESSAGE and op.name == "job.complete"
            ]
        busy = self._jobs.unfinished(self.job_scope()) if self._jobs is not None else []
        if busy or waiting:
            log.info(
                "idle check refused: %d unfinished job(s), %d completion(s) waiting", len(busy), len(waiting)
            )
            raise CleanupConflict(message)

    def gaps_being_filled(self) -> dict[tuple[str, str], list[str]]:
        """The gaps of this opening that an unfinished job makes images or clips for, with the jobs' names.

        A name is for a message to the user: the job's title, role and state, as the job list shows them.

        Call in the owner's slot, where job admission also runs. A job whose completion still waits
        in this owner's queue reads as unfinished, so it counts too.
        """
        if self._jobs is None:
            return {}
        busy = self._jobs.unfinished(self.job_scope())
        filled: dict[tuple[str, str], list[str]] = {}
        for job in busy:
            if job.gap is not None and job.role in FILLS_GAP:
                name = f"“{job.tag or job.plugin_id}” ({job.role}, {job.state})"
                filled.setdefault(job.gap, []).append(name)
        return filled

    def splits_being_blocked(self) -> list[tuple[str, ...]]:
        """The gaps and cuts of this opening that an unfinished job blocks splits from removing.

        Includes every gap in `gaps_being_filled()` (`(after, before)`) and every cut with an
        unfinished preprocessing job carrying `cut_id` (`(cut_id,)`). Call in the owner's slot.
        """
        if self._jobs is None:
            return []
        targets: list[tuple[str, ...]] = list(self.gaps_being_filled())
        for job in self._jobs.unfinished(self.job_scope()):
            if job.cut_id is not None and job.role is Role.PREPROCESS:
                targets.append((job.cut_id,))
        return targets

    on_job_event: Callable[[JobInfo], dict[str, Any]] | None = None
    """Turns a job snapshot into its JSON event form; set by the API (it knows the view model)."""

    on_saving_changed: Callable[[bool], None] | None = None
    """Called under the lock whenever a Save as starts or ends: `serve --announce-project` tells the
    shell, which keeps the app from closing while the project is being copied."""

    on_project_switched: Callable[[Path | None], None] | None = None
    """Called under the lock with the new project's folder after every switch: `serve
    --announce-project` tells the shell, which reopens it after a crash restart."""

    # ================================================================== shutdown barriers

    shutdown_refusal: str | None = None
    """Why the last `begin_idle_shutdown` or `begin_shutdown` refused: `stale` (another opening),
    `saving`, `busy` (a lifecycle transition is active or queued, or the idle check could not get
    the slot in time), `jobs`; None when accepted."""

    def _named(self, queue: OperationQueue, expected: str | None) -> bool:
        return expected is None or expected == queue.owner.opening

    def begin_idle_shutdown(self, expected: str | None = None, *, wait: float = IDLE_SHUTDOWN_WAIT) -> bool:
        """The update restart's barrier: accept only when the named opening's slot finds no work.

        Enters the named opening's queue and tests outstanding work in the slot: unfinished jobs of
        this opening (previous openings' cancelled jobs winding down do not count) and waiting
        completions. On refusal admission stays open; on acceptance job admission closes and the queue
        is sealed. Returns True when accepted (`shutdown_refusal` says why not).

        Waits at most `wait` seconds for the barrier's turn: the shell reads its commands on one
        thread, so a long operation ahead of it must not keep a later Quit unread. When the barrier
        has not started by then it is withdrawn and the answer is `busy`.
        """

        def barrier() -> bool:
            with self.lock:
                waiting = any(op.kind is Kind.MESSAGE for op in self._queue.pending())
            if waiting or (self._jobs is not None and not self._jobs.close_if_idle(self.job_scope())):
                log.info("idle shutdown refused: jobs are queued, running or completing")
                self.shutdown_refusal = "jobs"
                return False
            with self.lock:
                self._stopping = True
                self._queue.seal("shutdown")
            self.plugin_health.close()
            self.events.close()
            log.info("idle shutdown accepted")
            return True

        op = Operation(
            name="core.idle-shutdown", kind=Kind.BARRIER, fn=barrier, context=contextvars.copy_context()
        )
        with self.lock:
            self.shutdown_refusal = None
            queue = self._queue
            if not self._named(queue, expected):
                log.info("idle shutdown refused: the shell confirmed it for another project opening")
                self.shutdown_refusal = "stale"
                return False
            if self._saving:
                self.shutdown_refusal = "saving"
                log.info("idle shutdown refused: Save as is in progress")
                return False
            queue.submit(op, stale=self._stale, busy=self._switching)
        try:
            try:
                return bool(op.future.result(timeout=wait))
            except concurrent.futures.TimeoutError:
                if op.future.cancel():
                    log.info("idle shutdown refused: an operation still runs after %.1f s", wait)
                    self.shutdown_refusal = "busy"
                    return False
                return bool(op.future.result())  # it started meanwhile; it does not wait for anything
        except ProjectError:
            log.info("idle shutdown refused: the project changed before the barrier ran")
            self.shutdown_refusal = "stale"
            return False

    def begin_shutdown(self, expected: str | None = None) -> bool:
        """Accept the app quit as a barrier on the named opening's queue.

        Accepts and seals atomically only when the opening matches and no Save as or other lifecycle
        operation is active or queued. Acceptance cancels unstarted ordinary requests and asks the
        running operation to stop at a safe boundary; the barrier then runs after it settles, revokes
        the assistant's authority and cancels every job (`shutdown` waits for them). Returns False when
        refused, and nothing stops.
        """

        def barrier() -> None:
            log.info("shutdown barrier: revoking the assistant and cancelling jobs")
            self.assistant.revoke_for_project_switch(None)
            with self.lock:
                jobs = self._jobs
            if jobs is not None:
                jobs.shutdown(timeout=0)  # closes the queue and cancels; does not wait

        with self.lock:
            self.shutdown_refusal = None
            queue = self._queue
            if not self._named(queue, expected):
                log.info("shutdown refused: the shell confirmed the quit for another project opening")
                self.shutdown_refusal = "stale"
                return False
            if self._saving:
                log.info("shutdown refused: Save as is in progress")
                self.shutdown_refusal = "saving"
                return False
            running = queue.running
            if (queue.sealed is not None and queue.sealed != "shutdown") or (
                running is not None and running.kind is Kind.LIFECYCLE
            ):
                log.info("shutdown refused: a project transition is in progress")
                self.shutdown_refusal = "busy"
                return False
            self._stopping = True
            self.stop_requested.set()
            queue.seal("shutdown")
            cancelled = queue.cancel_ordinary(self._shutting_down)
            op = Operation(
                name="core.shutdown", kind=Kind.BARRIER, fn=barrier, context=contextvars.copy_context()
            )
            queue.submit(op, stale=self._stale, busy=self._switching)
            self._shutdown_barrier = op.future
            jobs = self._jobs
        self.plugin_health.close()
        self.events.close()
        busy = len(jobs.unfinished(None)) if jobs is not None else 0
        log.info("shutdown accepted: %d request(s) cancelled, %d unfinished job(s)", cancelled, busy)
        return True

    @property
    def stopping(self) -> bool:
        """True once a shutdown was accepted (`begin_shutdown`, `begin_idle_shutdown`)."""
        with self.lock:
            return self._stopping

    def shutdown(
        self, *, job_timeout: float = SHUTDOWN_JOB_TIMEOUT, save_timeout: float = SHUTDOWN_SAVE_TIMEOUT
    ) -> None:
        """Stop the core's work before the process exits (the server's lifespan end).

        Lets the running operation (a Save as among them, which keeps its journal, if cut short)
        settle for up to `save_timeout` seconds, runs the shutdown barrier if none ran, cancels every
        queued and running job and waits up to `job_timeout` seconds for them, so each is recorded as
        cancelled; stops plugin processes.

        Args:
            job_timeout: Seconds to wait for cancelled jobs to stop and record their runs.
            save_timeout: Seconds to wait for a running operation to settle.
        """
        log.info("core shutdown: started")
        self.plugin_health.close()
        self.events.close()
        with self.lock:
            self._stopping = True
            self.stop_requested.set()
            queue = self._queue
            queue.seal("shutdown")
            queue.cancel_ordinary(self._shutting_down)
            barrier = self._shutdown_barrier
            jobs, plugins = self._jobs, self._plugins
        if barrier is not None:
            with contextlib.suppress(Exception):
                barrier.result(timeout=save_timeout)
        if not self._wait_not_saving(save_timeout):
            log.warning("core shutdown: Save as still in progress after %.0f s", save_timeout)
        if jobs is not None:
            jobs.shutdown(timeout=job_timeout)
            left = jobs.unfinished(None)
            if left:
                log.warning("core shutdown: %d job(s) still running after %.0f s", len(left), job_timeout)
        if not queue.wait_idle(save_timeout):
            log.warning("core shutdown: an operation still runs after %.0f s", save_timeout)
        if plugins is not None:
            plugins.close()  # stops plugin processes
        self.release_untitled_lock()
        self.shutdown_complete = True
        log.info("core shutdown: finished")

    def acquire_untitled_lock(self, folder: Path | None) -> None:
        """Hold an advisory in-use lock while `folder` is an open untitled project, releasing any old lock.

        Args:
            folder: Currently open project folder, or `None` when no project is open.
        """
        from ..project import untitled

        with self.lock:
            current = self._untitled_lock
            if (
                current is not None
                and folder is not None
                and untitled.is_untitled(folder)
                and current.folder == folder.resolve()
            ):
                return
        self.release_untitled_lock()
        if folder is not None and untitled.is_untitled(folder):
            acquired = untitled.acquire_folder_lock(folder)
            with self.lock:
                self._untitled_lock = acquired

    def release_untitled_lock(self) -> None:
        """Release any advisory in-use lock currently held on an open untitled folder.

        It is forgotten only once released, so `untitled_lock_folder` names it for as long as it is held.
        """
        with self.lock:
            current = self._untitled_lock
        if current is None:
            return
        try:
            current.release()
        finally:
            with self.lock:
                if self._untitled_lock is current:
                    self._untitled_lock = None

    def untitled_lock_folder(self) -> Path | None:
        """The untitled folder this core holds the in-use lock of.

        It is the open project's, or for a moment during a switch still the last one's.
        """
        with self.lock:
            return self._untitled_lock.folder if self._untitled_lock is not None else None

    def _wait_not_saving(self, timeout: float) -> bool:
        """Wait up to `timeout` seconds for a Save as in progress to end; True once none is."""
        deadline = time.monotonic() + timeout
        with self._saving_changed:
            if self._saving:
                log.info("core shutdown: waiting for Save as to finish")
            while self._saving:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self._saving_changed.wait(left)
        return True

    # ================================================================== assistant mode

    def choose_assistant_mode(self, value: Any, *, revision: str | int | None = None) -> ModeReceipt:
        """The user chose the assistant's permission mode.

        This is the one authoritative choice for the open project session: it is stored as the dock's
        `assistant.mode` setting, kept as the session's choice for the next start, and in force at once
        for an agent that is running or starting. `PUT|DELETE /settings/values/assistant.mode`,
        `PUT /assistant/mode` and `PUT /assistant/auto-approve` all come here, under the dispatcher lock
        where a handoff resets the mode. Returns the mode now chosen (None: the stored choice was
        cleared, which is Manual).

        - Downgrades do not need the revision. Manual, Plan and a clear (`value` None) only take
          permission away, so `revision` is not read for them. Without an expected opening (an older
          client, during the migration window) or with the open one (Save as keeps it), they apply.
          With any other opening (made in a project that is no longer open, or `none` while one is)
          they are refused with `ProjectChangedError` (409) and change nothing, so the client reads
          the mode again before a new choice. They take effect in memory first (the session's choice,
          the running or starting agent, `mode_revision`), and
          revoke grants a more permissive mode issued on its own; then settings.json is written. When it
          cannot be, `ProjectWriteError` reports it, and the downgrade stays in force (a start reads the
          choice from memory, so launch stays fail closed).
        - Upgrades need the current revision. Auto and Accept edits let changes through without asking:
          the request must name the open project opening (`X-Project-Opening`) and send the current
          `mode_revision` (`X-Assistant-Mode-Revision`, read from `GET /assistant` or `GET /settings`).
          A choice taken since, a project switch, no project, no header, a revision that is not a
          number: `ProjectChangedError` (409).
          The setting is written first and the mode applied after, so a failed write changes nothing.
        An unknown value is refused with `SettingsError`. Logs name fixed reasons and known modes, never
        the value sent.
        """
        with self.lock:
            op = self._op
            scope = request_scope.get()
            session = scope.opening if scope is not None else None
            mode: PermissionMode | None = next((m for m in MODES if m == value), None)
            shown = mode or ("cleared" if value is None else "invalid")
            if mode is None and value is not None:
                log.warning("assistant mode %s refused: not_a_mode", shown)
                raise SettingsError(f"{ASSISTANT_MODE_KEY} must be one of {', '.join(MODES)}")
            upgrade = mode is not None and mode in SESSION_MODES
            # The central W check of a change: another opening is 409, a
            # change that names none is 428 in strict mode, and an upgrade waits for Save as (409); a
            # downgrade only takes permission away, so Save as lets it through.
            try:
                self._admission_check(self._queue, Kind.WRITE, allow_saving=not upgrade)
            except ProjectError as e:
                log.warning("assistant mode %s refused: %s", shown, type(e).__name__)
                raise
            if upgrade and mode is not None:
                current = self.assistant.mode_revision
                seen = _parse_revision(revision)
                reason = (
                    "no_session_header"
                    if session is None
                    else "no_project"
                    if op is None
                    else "other_session"
                    if session != op.opening
                    else "no_revision"
                    if revision is None or revision == ""
                    else "bad_revision"
                    if seen is None
                    else "newer_choice"
                    if seen != current
                    else None
                )
                if reason is not None:
                    log.warning("assistant mode %s refused: %s", shown, reason)
                    self._release_grant(scope)
                    raise ProjectChangedError(
                        f"{mode} was not chosen ({reason}): it needs the open project session and the "
                        "current mode revision; choose it again"
                    )
                try:
                    self.settings.set_value(ASSISTANT_MODE_KEY, mode)
                except OSError as e:
                    log.error(
                        "assistant mode %s could not be saved, so it was not chosen (%s)",
                        shown,
                        logs.describe_error(e),
                    )
                    logs.log_error_detail(log, e)
                    raise ProjectWriteError(
                        f"{mode} was not chosen: settings.json could not be written: {e}"
                    ) from None
                self.assistant.set_mode(mode)  # the running or starting agent too
                taken = self.assistant.mode_revision  # under the lock: exactly this choice's revision
                log.info("assistant mode chosen: %s (revision %d)", shown, taken)
                return ModeReceipt(mode, taken)
            # A downgrade: in force first, stored after.
            self.assistant.set_mode(mode or "manual")
            taken = self.assistant.mode_revision  # under the lock: exactly this choice's revision
            log.info("assistant mode chosen: %s (revision %d)", shown, taken)
            try:
                self.settings.keep_assistant_mode(mode)
            except OSError as e:
                log.error(
                    "assistant mode %s is in force but could not be saved (%s)", shown, logs.describe_error(e)
                )
                logs.log_error_detail(log, e)
                self.events.publish({"type": "settings.changed"})  # memory changed all the same
                raise ProjectWriteError(
                    f"the assistant mode {mode or 'manual'} is in force, but settings.json could not "
                    f"be written: {e}"
                ) from None
            return ModeReceipt(mode, taken)

    # ================================================================== Save as busy receipt

    def open_project_or_none(self) -> OpenProject | None:
        """The live open project (in its slot), else the committed snapshot's copy."""
        if self.in_slot():
            return self._op
        with self.lock:
            return self._snapshot.project

    def is_open(self) -> bool:
        with self.lock:
            return self._queue.owner.project is not None

    saving_opening: str | None = None
    """The opening whose Save as is (or last was) in progress: `project.save_progress` events and the
    shell's `saving` lines carry it."""

    @property
    def is_saving(self) -> bool:
        """True while a Save as operation holds its busy receipt."""
        with self.lock:
            return self._saving

    def begin_saving(self) -> None:
        """Take the Save as busy receipt; call in the owner's slot at the start of Save as.

        While it is held, new foreground writes and switches are refused at admission with
        `ProjectSavingError`; work already queued runs after Save as settles. Only the Save as operation
        ends it (`end_saving`), before it releases the slot.
        """
        if not self.in_slot():
            raise RuntimeError("Save as takes its busy receipt in the owner's slot")
        with self._saving_changed:
            if self._saving:
                self._refuse(ProjectSavingError("another Save as is in progress; wait for it to finish"))
            self._set_saving_flag(True, self._queue.owner.opening)

    def end_saving(self, publish: Callable[[], None] | None = None) -> None:
        """End the Save as busy receipt in the slot that took it.

        `publish` (the inactive event) runs under the lock as it ends, so the event is ordered with it.
        """
        with self._saving_changed:
            if not self._saving:
                return
            self._set_saving_flag(False, self.saving_opening)
            if publish is not None:
                publish()

    def set_saving(self, saving: bool) -> None:
        """Mark whether a Save as move or copy is in progress, without an operation (tests).

        A change is passed to `on_saving_changed` (the shell keeps the app open meanwhile)
        and wakes `shutdown`. Save as itself uses `begin_saving` and `end_saving`.

        Args:
            saving: True when a Save as copy starts, False when it ends.
        """
        with self._saving_changed:
            opening = self._queue.owner.opening
            self._set_saving_flag(saving, opening if saving else self.saving_opening)

    def publish_save_progress(self, event: dict[str, Any]) -> None:
        """Record the latest active Save as progress and broadcast it under `self.lock`.

        Updating the stored snapshot and publishing under the same lock keeps `subscribe_events`
        ordered with `project.save_progress` events so a reconnecting or reloading client sees the
        current progress without missing the final inactive event.

        Args:
            event: Active `project.save_progress` event payload containing `done`, `total`,
                `copiedBytes`, and `totalBytes`.
        """
        with self.lock:
            if not self._saving:
                return
            self._save_progress = {
                "done": int(event["done"]),
                "total": int(event["total"]),
                "copiedBytes": int(event["copiedBytes"]),
                "totalBytes": int(event["totalBytes"]),
            }
            self.events.publish(event)

    def subscribe_events(self, api_version: str) -> tuple[EventSubscription, dict[str, Any]]:
        """Subscribe to the event bus and capture the matching `hello` payload atomically.

        Holding `self.lock` while subscribing and reading the committed opening and active Save as
        progress guarantees that a client connecting during Save as receives the current progress
        in `hello` and cannot miss the final inactive `project.save_progress` event.

        Args:
            api_version: Core API version string included in the `hello` message.

        Returns:
            A `(subscription, hello)` pair where `hello` includes `saveProgress` only when a Save as
            is currently active for the committed opening.
        """
        with self.lock:
            subscription = self.events.subscribe()
            opening = self._snapshot.opening
            hello: dict[str, Any] = {
                "type": "hello",
                "apiVersion": api_version,
                "opening": opening,
            }
            if self._saving and self._save_progress is not None and self.saving_opening == opening:
                hello["saveProgress"] = dict(self._save_progress)
            return subscription, hello

    def _set_saving_flag(self, saving: bool, opening: str | None) -> None:
        """Under `self._saving_changed`: set the flag, announce a change for `opening`, wake waiters."""
        changed = self._saving != saving
        self._saving = saving
        self.saving_opening = opening
        if saving:
            if self._save_progress is None:
                self._save_progress = {"done": 0, "total": 0, "copiedBytes": 0, "totalBytes": 0}
        else:
            self._save_progress = None
        if changed:
            log.info("save as %s", "in progress" if saving else "no longer in progress")
            if self.on_saving_changed is not None:
                self.on_saving_changed(saving)
        self._saving_changed.notify_all()

    def require_not_saving(self) -> None:
        """Raise `ProjectSavingError` when a Save as move or copy is currently in progress."""
        with self.lock:
            if self._saving:
                self._refuse(
                    ProjectSavingError(
                        "the project is being saved to a new folder; wait for Save as to finish"
                    )
                )

    # ================================================================== refusals

    def _refuse(self, error: ProjectError) -> NoReturn:
        """Raise `error` for a request refused before any effect: an assistant grant step the request
        holds is given back, so the tool can use it again."""
        self._release_grant(request_scope.get())
        raise error

    def refuse_changed(self, message: str) -> NoReturn:
        """Refuse a request whose opening changed while it was being prepared.

        Raises `ProjectChangedError` and gives back the assistant grant step the request holds: nothing
        was committed.
        """
        self._refuse(ProjectChangedError(message))

    @staticmethod
    def _release_grant(scope: ProjectScope | None) -> None:
        """Give back the request's grant step, unless one of its operations committed an effect."""
        if scope is not None and scope.grant is not None and not scope.committed:
            scope.grant.release()

    # ================================================================== project access

    def _check_revision(self, op: OpenProject) -> None:
        """The request's revision precondition, checked once against `op` (its own saves move it on)."""
        scope = request_scope.get()
        if scope is None or scope.revision is None:
            return
        try:
            revision = int(scope.revision)
        except ValueError:
            self._refuse(ProjectError(f"{REVISION_HEADER} must be a whole number, got {scope.revision!r}"))
        if revision != op.revision:
            self._refuse(
                ProjectChangedError(
                    f"the project changed since this request was made (revision {revision}, "
                    f"now {op.revision})"
                )
            )
        scope.revision = None

    def discard_confirmed(self, op: OpenProject) -> bool:
        """Whether the request names the revision `op` is at (`X-Project-Revision`) as confirmed.

        That is the user's answer Don't save for what they saw. A missing, malformed or older revision
        is no confirmation. Reads only: the revision is not consumed (`confirm_discard` does that).
        """
        scope = request_scope.get()
        if scope is None or scope.revision is None:
            return False
        try:
            return int(scope.revision) == op.revision
        except ValueError:
            return False

    def confirm_discard(self, op: OpenProject) -> None:
        """In the lifecycle slot: refuse to discard `op` unless the request names the revision it is at.

        The revision is the one the user confirmed in the discard prompt (`X-Project-Revision`). With
        none, or one `op` has moved past since the prompt (a delayed import), it raises
        `DiscardNotConfirmedError` and nothing changes.
        """
        scope = request_scope.get()
        if not self.discard_confirmed(op):
            log.warning(
                "discard refused: the untitled project is at revision %s, the request confirmed %s",
                op.revision,
                "none" if scope is None or scope.revision is None else repr(scope.revision[:20]),
            )
            self._refuse(
                DiscardNotConfirmedError(
                    f"the untitled project changed since the discard was confirmed (now revision "
                    f"{op.revision}); ask again"
                )
            )
        if scope is not None:
            scope.revision = None  # consumed: the successor is not checked against it

    def _read_check(self, snapshot: Snapshot) -> None:
        """Under the lock: an R request is checked against the snapshot that answers it."""
        scope = request_scope.get()
        if scope is None:
            return
        if scope.supplied is None and scope.pinned is None:
            scope.pinned = snapshot.opening
        if scope.expected != snapshot.opening:
            log.warning("read refused: made for opening %s, open is %s", scope.expected, snapshot.opening)
            self._refuse(self._stale())
        if scope.served is None:
            scope.served = snapshot.opening

    def _in_slot_op(self, *, needs_project: bool) -> OpenProject | None:
        """In the owner's slot: the live project after the execution-time checks."""
        slot = current_slot()
        assert slot is not None
        if slot.owner.retired:
            self._refuse(self._stale())
        op = cast("OpenProject | None", slot.owner.project)
        if op is None:
            if needs_project:
                self._refuse(NoProjectOpenError("no project is open"))
            return None
        self._check_revision(op)
        return op

    @contextmanager
    def project(self, *, read_only: bool = False) -> Iterator[OpenProject]:
        """The open project for the block.

        In the owner's slot (every change): the live project after the execution-time checks. A change
        outside a slot is a programming error: project mutators run only in their owner's slot. Outside
        a slot, `read_only=True` yields the committed snapshot's copy after the read check, which is
        never changed and needs no lock.
        """
        if current_slot() is not None:
            op = self._in_slot_op(needs_project=True)
            assert op is not None
            if read_only:
                yield op
                return
            with self._ledger(op):
                yield op
            return
        if not read_only:
            raise RuntimeError("a project change runs in its owner's operation slot (CoreState.run)")
        with self.lock:
            snapshot = self._snapshot
            self._read_check(snapshot)
            if snapshot.project is None:
                self._refuse(NoProjectOpenError("no project is open"))
            self._check_revision(snapshot.project)
        yield snapshot.project

    @contextmanager
    def guard(self, *, write: bool = True, allow_saving: bool = False) -> Iterator[OpenProject | None]:
        """The opening check for code that may also run with no project open.

        In a slot: the live project (or None) after the execution-time checks. Outside one (assistant
        and registry controls, which later implementation PRs move onto the queue): the admission check
        against the current owner under the dispatcher lock, held only for the block, which must be
        short; a read yields the committed snapshot.
        """
        if current_slot() is not None:
            op = self._in_slot_op(needs_project=False)
            if not write:
                yield op
                return
            with self._ledger(op):
                yield op
            return
        with self.lock:
            queue = self._queue
            self._admission_check(queue, Kind.WRITE if write else Kind.READ, allow_saving=allow_saving)
            op = queue.owner.project if write else self._snapshot.project
            if op is not None:
                self._check_revision(op)
            yield op

    @contextmanager
    def _ledger(self, op: OpenProject | None) -> Iterator[None]:
        """A change block in a slot: the grant check first, and a save in it is a committed effect.

        The save is noted also when the block raised after it (an import's later batch refused), so a
        step whose change committed is never given back. The assistant's outstanding
        approvals look at every save: what they replace may have changed.
        """
        self.check_grant()
        before = op.revision if op is not None else None
        try:
            yield
        finally:
            if op is not None and op.revision != before:
                self.commit_effect()
                scope = request_scope.get()
                self.assistant.project_saved(
                    self.approval_world(), scope.grant if scope is not None else None
                )

    def runs(self) -> RunStore:
        """The open project's run records: the live owner's in its slot, else the snapshot's (a read)."""
        if current_slot() is not None:
            op = self._in_slot_op(needs_project=True)
            assert op is not None
            with self.lock:
                snapshot = self._snapshot
            if snapshot.runs is not None and snapshot.runs.root == op.folder:
                return snapshot.runs
            return RunStore(op.folder)
        with self.lock:
            snapshot = self._snapshot
            self._read_check(snapshot)
            if snapshot.runs is None:
                self._refuse(NoProjectOpenError("no project is open"))
            return snapshot.runs

    def images(self) -> ImageService:
        """The committed snapshot's image service, after the read check."""
        with self.lock:
            snapshot = self._snapshot
            self._read_check(snapshot)
            if snapshot.images is None:
                self._refuse(NoProjectOpenError("no project is open"))
            return snapshot.images

    @contextmanager
    def image_service(self) -> Iterator[ImageService]:
        """The committed snapshot's images with the pin gate held, after the read check.

        The media routes open the file they will send inside the block (`ImageService.pin`): the pin
        gate keeps a filesystem transition (Save as moving the folder, a discard, a cleanup) from
        reusing the path while the handle is acquired. The bytes are then streamed outside the queue.
        """
        with self.pin_gate:
            svc = self.images()
            yield svc


MAX_REVISION_DIGITS = 18
"""Longer `X-Assistant-Mode-Revision` values are not a revision this core gave out."""


def _parse_revision(revision: str | int | None) -> int | None:
    """`X-Assistant-Mode-Revision` as a number, or None when missing or not a plain number."""
    if isinstance(revision, int):
        return revision
    text = revision.strip() if revision is not None else ""
    # Bounded: a revision counts choices in one core process, and int() refuses very long digit strings.
    if not text or len(text) > MAX_REVISION_DIGITS or not text.isascii() or not text.isdigit():
        return None
    return int(text)
