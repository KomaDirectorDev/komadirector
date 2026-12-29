"""Core-owned recovery state for remote workflow writes (docs/design/project-opening-queue.md).

Before a mutating remote workflow call is sent, the core records it here, keyed by the remote target
(the store the pack lives in) and the pack id, independent of the project opening and folder. A
confirmed outcome clears the entry. An unknown one (timeout, lost or malformed reply) keeps it, so
writes to that pack stay fenced across reloads, reopen and restarts until the remote says what became
of the write (`resolve_workflow_operation`). Reads and jobs of that pack are not affected.

An entry still `pending` at the next start means the core stopped while the call was out: that is an
unknown outcome too. The file holds no secrets and no pack content: target URL, ids, key and time.

The journal fails closed. A file that cannot be read or parsed fences every remote workflow write,
and keeps doing so on every later call (it is never treated as empty, and never overwritten), until
a restart reads it again or `repair` is called. A malformed file is moved aside as
`workflow-writes.json.corrupt-<timestamp>` so its entries are kept for inspection; while such a copy
sits next to the journal, a restart stays fenced too. Removing the copy, or `repair`, lifts it.
"""

from __future__ import annotations

import contextlib
import logging
import os
import tempfile
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ValidationError

from .fileio import replace_file
from .settings import config_dir

log = logging.getLogger(__name__)

JOURNAL_FILE_NAME = "workflow-writes.json"
CORRUPT_SUFFIX = ".corrupt-"
"""A malformed journal is kept as `<journal>.corrupt-<timestamp>`; such a copy fences until repaired."""
REVIEWED_SUFFIX = ".reviewed"

WriteState = Literal["pending", "unknown"]


class PendingWorkflowWrite(BaseModel):
    """One remote workflow write whose outcome is not confirmed yet."""

    target: str
    pack_id: str
    plugin_id: str
    operation_key: str
    action: str
    state: WriteState = "pending"
    started_at: str


class _Journal(BaseModel):
    version: int = 1
    writes: list[PendingWorkflowWrite] = []


class WorkflowJournalError(OSError):
    """The journal could not be written, so the write it was to record is not sent."""


class WorkflowJournal:
    """The pending remote workflow writes, persisted in the config folder (thread-safe)."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._writes: dict[tuple[str, str], PendingWorkflowWrite] | None = None
        self._failure: str | None = None
        """Set when a load failed: every later call raises it again (fail closed) until `repair`."""

    @property
    def path(self) -> Path:
        """Where the journal lives (`<config>/workflow-writes.json` unless given)."""
        return self._path if self._path is not None else config_dir() / JOURNAL_FILE_NAME

    @property
    def failed(self) -> bool:
        """Whether a load failed, so every remote workflow write is fenced until a restart or `repair`."""
        with self._lock:
            return self._failure is not None

    def _fail(self, reason: str) -> WorkflowJournalError:
        self._failure = reason
        return WorkflowJournalError(reason)

    def _corrupt_copies(self) -> list[Path]:
        path = self.path
        try:
            return sorted(
                p
                for p in path.parent.glob(f"{path.name}{CORRUPT_SUFFIX}*")
                if not p.name.endswith(REVIEWED_SUFFIX)
            )
        except OSError:
            return []

    def _move_aside(self) -> None:
        """Keep a malformed journal as `<journal>.corrupt-<timestamp>`, so no save can overwrite it."""
        path = self.path
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        try:
            path.replace(path.with_name(f"{path.name}{CORRUPT_SUFFIX}{stamp}"))
        except OSError as e:
            # It stays in place; the sticky failure still keeps every save away from it.
            log.error("malformed workflow journal not moved aside (%s)", type(e).__name__)
            return
        log.error("malformed workflow journal moved aside as %s%s", CORRUPT_SUFFIX, stamp)

    def _loaded(self) -> dict[tuple[str, str], PendingWorkflowWrite]:
        if self._failure is not None:
            raise WorkflowJournalError(self._failure)
        if self._writes is not None:
            return self._writes
        if self._corrupt_copies():
            log.error("a malformed workflow journal copy is not repaired: remote workflow writes stay fenced")
            raise self._fail("an earlier workflow write journal was malformed and is not repaired")
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            raw = b""
        except OSError as e:
            log.error(
                "workflow journal unreadable (%s): remote workflow writes stay fenced", type(e).__name__
            )
            raise self._fail("the workflow write journal cannot be read") from None
        writes: dict[tuple[str, str], PendingWorkflowWrite] = {}
        if raw:
            try:
                journal = _Journal.model_validate_json(raw)
            except ValidationError:
                log.error("workflow journal is malformed: remote workflow writes stay fenced")
                self._move_aside()
                raise self._fail("the workflow write journal is malformed") from None
            for entry in journal.writes:
                if entry.state == "pending":  # the core stopped while the call was out
                    entry = entry.model_copy(update={"state": "unknown"})
                writes[(entry.target, entry.pack_id)] = entry
            if writes:
                log.warning("%d remote workflow write(s) have an unknown outcome", len(writes))
        self._writes = writes  # only a load that succeeded is remembered
        return writes

    def repair(self) -> None:
        """Lift a load failure after the journal was inspected: the next call reads it again.

        Malformed copies set aside are renamed `<copy>.reviewed` (kept, no longer fencing). A file that
        still cannot be read or parsed fails again on the next call.
        """
        with self._lock:
            for copy in self._corrupt_copies():
                try:
                    copy.replace(copy.with_name(copy.name + REVIEWED_SUFFIX))
                except OSError as e:
                    log.error("malformed workflow journal copy not marked reviewed (%s)", type(e).__name__)
            self._failure = None
            self._writes = None
        log.warning("workflow journal repair requested: it is read again on the next call")

    def _save(self, writes: dict[tuple[str, str], PendingWorkflowWrite]) -> None:
        if self._failure is not None:  # never overwrite a journal that failed to load
            raise WorkflowJournalError(self._failure)
        path = self.path
        data = _Journal(writes=list(writes.values())).model_dump_json(indent=2).encode("utf-8")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".workflow-writes-", suffix=".tmp", dir=path.parent)
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
                replace_file(tmp, path)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
        except OSError as e:
            log.error("workflow journal not written (%s)", type(e).__name__)
            raise WorkflowJournalError("the workflow write journal cannot be written") from None

    def pending(self, target: str, pack_id: str) -> PendingWorkflowWrite | None:
        """The unconfirmed write to `pack_id` at `target`, if any (writes there are fenced)."""
        with self._lock:
            return self._loaded().get((target, pack_id))

    def begin(self, target: str, pack_id: str, plugin_id: str, operation_key: str, action: str) -> None:
        """Record a write before it is sent. Raises `WorkflowJournalError` (nothing is sent then)."""
        with self._lock:
            writes = dict(self._loaded())
            writes[(target, pack_id)] = PendingWorkflowWrite(
                target=target,
                pack_id=pack_id,
                plugin_id=plugin_id,
                operation_key=operation_key,
                action=action,
                started_at=datetime.now(UTC).isoformat(),
            )
            self._save(writes)
            self._writes = writes
        log.info("remote workflow %s of %s recorded before it is sent", action, pack_id)

    def mark_unknown(self, target: str, pack_id: str) -> None:
        """The write's outcome is unknown: keep it fenced (best effort; `pending` reads as unknown)."""
        with self._lock:
            try:
                writes = dict(self._loaded())
            except WorkflowJournalError:
                # The journal failed closed: every remote write is fenced already.
                log.warning("unknown workflow outcome of %s not journaled: the journal is fenced", pack_id)
                return
            entry = writes.get((target, pack_id))
            if entry is None:
                return
            writes[(target, pack_id)] = entry.model_copy(update={"state": "unknown"})
            self._writes = writes
            # On failure the entry on disk stays `pending`, which the next start reads as unknown too.
            with contextlib.suppress(WorkflowJournalError):
                self._save(writes)
        log.warning(
            "remote workflow %s of %s has an unknown outcome; its writes are fenced", entry.action, pack_id
        )

    def settle(self, target: str, pack_id: str) -> None:
        """The write's outcome is confirmed: forget it, and writes to that pack may go on."""
        with self._lock:
            writes = dict(self._loaded())
            if writes.pop((target, pack_id), None) is None:
                return
            self._save(writes)
            self._writes = writes
        log.info("remote workflow write of %s settled", pack_id)

    def entries(self) -> list[PendingWorkflowWrite]:
        """Every unconfirmed write (for status views and tests)."""
        with self._lock:
            return list(self._loaded().values())
