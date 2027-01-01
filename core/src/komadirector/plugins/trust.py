"""Per-machine trust store for project-local workflow packs.

Opening a project loads its `workflows/` packs, which may override a base plugin with the same id.
To prevent a project received from someone else from silently running an unreviewed graph on the
user's machine, the first time a project-local pack (identified by its plugin id, workflow hash and
mapping hash) is used on this machine, the author must confirm it.

Trust records live in `<config_dir>/trusted-workflows.json` — strictly outside any project folder —
so a downloaded project can never pre-trust itself.

A record comes from the user's confirmation, or from an approved Apply or Create that wrote the pack into
the project folder. An Apply to a project pack that has no record adds none: the edit does not confirm the
rest of the pack. An Apply or Create that the user did not see on a card adds none, nor does a write to
a remote store.

A file that cannot be read right now is not an empty one: nothing counts as trusted meanwhile, and
a change is refused, so the records in it are never replaced by a file without them.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from ..fileio import REPLACE_RETRY_SECONDS, replace_file, retry_refused
from ..project.errors import ProjectWriteError

log = logging.getLogger(__name__)

TRUST_FILE = "trusted-workflows.json"
TRUST_VERSION = 1
CHECK_WAIT_SECONDS = 0.5
"""How long the first check that finds the file refused tries again. The next ones ask once, until it can be
read: the plugin list checks every project pack, one after the other."""


class ProjectPluginUntrustedError(RuntimeError):
    """A project-local workflow pack has not been confirmed by the author on this machine."""


class TrustedWorkflowEntry(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        extra="ignore",
    )

    plugin_id: str
    workflow_hash: str
    mapping_hash: str
    trusted_at: str


class _TrustDocument(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        extra="ignore",
    )

    version: int = TRUST_VERSION
    entries: list[TrustedWorkflowEntry] = Field(default_factory=list)


class ProjectPluginTrustStore:
    """Thread-safe atomic store of project-local packs trusted on this machine."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._refused = False
        """Whether the last check could not read the file (under `_lock`)."""

    @property
    def path(self) -> Path:
        if self._path is not None:
            return self._path
        from ..settings import config_dir

        return config_dir() / TRUST_FILE

    def _read_unlocked(self, wait: float) -> _TrustDocument:
        """The records; none when the file is missing or broken. An OSError: still refused after `wait`."""
        try:
            raw = retry_refused(time.monotonic() + wait, self.path.read_bytes)
        except (FileNotFoundError, NotADirectoryError):
            return _TrustDocument()
        try:
            return _TrustDocument.model_validate_json(raw)
        except ValueError:
            return _TrustDocument()

    def _load_to_change(self) -> _TrustDocument:
        """The records a change starts from; refuses the change while they cannot be read."""
        try:
            return self._read_unlocked(REPLACE_RETRY_SECONDS)
        except OSError as e:
            log.warning("a trust change was refused: the records cannot be read (%s)", type(e).__name__)
            raise ProjectWriteError(
                "the record of trusted workflow packs cannot be read right now, so nothing was changed; "
                "try again later"
            ) from None

    def _save_unlocked(self, doc: _TrustDocument) -> None:
        p = self.path
        p.parent.mkdir(parents=True, exist_ok=True)
        raw = (json.dumps(doc.model_dump(mode="json", by_alias=True), indent=2) + "\n").encode("utf-8")
        fd, tmp = tempfile.mkstemp(prefix=f".{p.name}.", suffix=".tmp", dir=p.parent)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            replace_file(tmp, p)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def is_trusted(self, plugin_id: str, workflow_hash: str, mapping_hash: str) -> bool:
        """Whether the user confirmed these hashes on this machine; False while the records cannot be read."""
        if not workflow_hash or not mapping_hash:
            return False
        with self._lock:
            try:
                doc = self._read_unlocked(0 if self._refused else CHECK_WAIT_SECONDS)
            except OSError as e:
                if not self._refused:
                    log.warning(
                        "trust records cannot be read for now (%s): no pack is trusted", type(e).__name__
                    )
                self._refused = True
                return False
            self._refused = False
            return any(
                e.plugin_id == plugin_id
                and e.workflow_hash == workflow_hash
                and e.mapping_hash == mapping_hash
                for e in doc.entries
            )

    def trust(self, plugin_id: str, workflow_hash: str, mapping_hash: str) -> TrustedWorkflowEntry:
        """Record that the user trusts these hashes.

        Raises:
            ProjectWriteError: The records cannot be read right now; nothing was written.
        """
        now = datetime.now(UTC).isoformat()
        entry = TrustedWorkflowEntry(
            plugin_id=plugin_id,
            workflow_hash=workflow_hash,
            mapping_hash=mapping_hash,
            trusted_at=now,
        )
        with self._lock:
            doc = self._load_to_change()
            entries = [
                e
                for e in doc.entries
                if not (
                    e.plugin_id == plugin_id
                    and e.workflow_hash == workflow_hash
                    and e.mapping_hash == mapping_hash
                )
            ]
            entries.append(entry)
            self._save_unlocked(_TrustDocument(entries=entries))
        return entry

    def revoke(
        self, plugin_id: str, workflow_hash: str | None = None, mapping_hash: str | None = None
    ) -> int:
        """Remove the records of a pack, all or those with the given hashes; returns how many.

        Raises:
            ProjectWriteError: The records cannot be read right now; nothing was removed.
        """
        with self._lock:
            doc = self._load_to_change()
            kept: list[TrustedWorkflowEntry] = []
            removed = 0
            for e in doc.entries:
                match = e.plugin_id == plugin_id
                if match and workflow_hash is not None:
                    match = e.workflow_hash == workflow_hash
                if match and mapping_hash is not None:
                    match = e.mapping_hash == mapping_hash
                if match:
                    removed += 1
                else:
                    kept.append(e)
            if removed:
                self._save_unlocked(_TrustDocument(entries=kept))
            return removed
