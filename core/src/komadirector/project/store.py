"""Create, open and save project folders.

Layout (docs/plan.md §6):
    project.json  cuts/  derived/  gaps/  cache/thumbs/  renders/
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import secrets
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import ValidationError

from ..fileio import replace_file
from . import staging
from .errors import (
    CorruptProjectError,
    ProjectError,
    ProjectNotFoundError,
    ProjectWriteError,
    UnopenableProjectError,
)
from .history import CutHistory
from .migrations import CURRENT_VERSION, migrate
from .model import Project, ProjectSettings
from .repair import repair_zero_frames

log = logging.getLogger(__name__)

PROJECT_FILE = "project.json"
FOLDERS = ("cuts", "derived", "gaps", "pages", "runs", "cache/thumbs", "renders")


def new_opening() -> str:
    """A fresh, opaque opening id: random, never derived from the folder or the process."""
    return secrets.token_hex(16)


def new_incarnation() -> str:
    """A fresh storage incarnation (docs/design/project-opening-queue.md, storage ownership).

    Every creation, open or Save as copy of a project's storage gets a new one, also for the same
    path: a writer that captured another incarnation never writes into this storage.
    """
    return secrets.token_hex(8)


FolderIdentity = tuple[int, int]
"""A folder's filesystem identity (device, inode or file index), compared before a quarantine."""


def folder_identity(folder: Path) -> FolderIdentity | None:
    """The identity of `folder` now, or None when it cannot be read."""
    try:
        st = os.stat(folder)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


@dataclass(frozen=True)
class PromptWrite:
    """The last write of one field of a gap's prompt in this opening.

    `write_id` is the name its client gave it (None: it gave none), `by` who wrote the text (None: the
    user, or not known) and `revision` the one the write made.
    """

    write_id: str | None
    by: str | None
    revision: int


PromptField = Literal["text", "negative"]
"""A field of a gap's prompt, named as in `Prompt`."""

PromptWrites = Mapping[tuple[str, str, PromptField], PromptWrite]
"""The last prompt writes by gap (`after`, `before`) and field."""


@dataclass
class OpenProject:
    """A project together with the folder it lives in.

    `opening` names this opening of the project (docs/design/project-opening.md): the core mints a new
    one whenever it installs a project (New, Create, Open, also of the same folder, and every launch),
    and Save as keeps it, because Save as moves the same work to a new folder. A request names the
    opening it was made for, so one delayed past a switch or a reopen is refused.
    It lives only in memory, never in `project.json`. `session` and `job_scope` are older names of the
    same value, kept for clients that read them. `revision` counts the saves of this opening and
    keeps counting across Save as. `saved_hash` is the SHA-256 of `project.json` as this opening last
    read or wrote it (None: unknown), so a change made to the file by anything else can be noticed
    (`changed_on_disk`). `incarnation` names the storage this object writes to (`new_incarnation`)
    and `identity` is the folder's filesystem identity when it was opened or created, so a discard
    quarantines only that folder, never one that later took its name. `prompt_writes` names the last
    write of each prompt field in this opening; it is in memory only and kept across Save as, and a
    save that removes a gap removes the gap's writes. It is replaced, never changed in place: the
    committed snapshot shares it. `history` holds the steps of Undo and Redo of the cuts in the same way:
    in memory only, kept across Save as, and ended by Close, another Open and a restart.
    """

    folder: Path
    project: Project
    opening: str = field(default_factory=new_opening, compare=False)
    revision: int = field(default=0, compare=False)
    saved_hash: str | None = field(default=None, compare=False)
    incarnation: str = field(default_factory=new_incarnation, compare=False)
    identity: FolderIdentity | None = field(default=None, compare=False)
    prompt_writes: PromptWrites = field(default_factory=dict, compare=False)
    history: CutHistory = field(default_factory=CutHistory, compare=False)

    @property
    def session(self) -> str:
        """The opening under its older name (`X-Project-Session`, `ProjectView.session`)."""
        return self.opening

    @property
    def job_scope(self) -> str:
        """The opening under its older name for the job list (`jobScope`)."""
        return self.opening

    def resolve(self, rel: str) -> Path:
        """Absolute path of a project-relative path, verified to stay inside the project folder."""
        root = self.folder.resolve()
        resolved = self.folder.joinpath(*rel.split("/")).resolve()
        if not resolved.is_relative_to(root):
            raise ProjectError(f"path escapes project folder: {rel!r}")
        return resolved

    def save(self) -> None:
        """Save the open project; a failed save raises and counts nothing."""
        self.saved_hash = save(self.folder, self.project)
        self._saved()

    def replace(self, project: Project) -> None:
        """Save `project` and make it the open one; on a failed save nothing changes."""
        self.saved_hash = save(self.folder, project)
        self.project = project
        self._saved()

    def _saved(self) -> None:
        """Count a save, and forget the prompt writes of gaps it removed: nothing can name them again."""
        self.revision += 1
        if self.prompt_writes:
            gaps = {(gap.after, gap.before) for gap in self.project.all_gaps()}
            if any(key[:2] not in gaps for key in self.prompt_writes):
                self.prompt_writes = {k: write for k, write in self.prompt_writes.items() if k[:2] in gaps}

    def changed_on_disk(self) -> str | None:
        """The hash of `project.json` on disk when it is not the file this opening last read or wrote.

        Something other than the core changed it (an editor, a sync tool, or an agent's own file
        tools): the change is not in the open project, has no approval or change record, and the next
        save overwrites it. A missing or unreadable file answers "missing"; None: unchanged or unknown.
        """
        if self.saved_hash is None:
            return None
        try:
            current = _digest((self.folder / PROJECT_FILE).read_bytes())
        except OSError:
            return "missing"
        return None if current == self.saved_hash else current


def create(folder: Path, settings: ProjectSettings | None = None) -> OpenProject:
    """Create a new, empty project in `folder` (which must be empty or not exist)."""
    folder = Path(folder)
    if (folder / PROJECT_FILE).exists():
        raise ProjectError(f"a project already exists in {folder}")
    if folder.exists() and any(folder.iterdir()):
        raise ProjectError(f"folder is not empty: {folder}")
    for sub in FOLDERS:
        (folder / sub).mkdir(parents=True, exist_ok=True)
    project = Project(version=CURRENT_VERSION, settings=settings or ProjectSettings())
    return OpenProject(folder, project, saved_hash=save(folder, project), identity=folder_identity(folder))


def open_project(folder: Path) -> OpenProject:
    """Open the project in `folder`, migrating older formats in memory.

    Opening only reads: the file on disk is rewritten by the next `save`, and missing working folders
    are made by `ensure_folders` once the open is committed, so a refused or failed
    Open leaves the folder as it was. A folder that is a private staging folder (a project being
    created or saved, `staging.is_staging`) is refused, so an Open never adopts a half-made project.
    Orphaned output keys are reported as warnings so that projects affected by an
    earlier split can still be opened. Images that an earlier version saved with 0 frames are repaired in
    memory (`repair_zero_frames`); any other damage is refused.
    """
    folder = Path(folder)
    if staging.is_staging(folder):
        raise ProjectError(f"{folder.name} is a project still being created or saved; it cannot be opened")
    path = folder / PROJECT_FILE
    if not path.is_file():
        raise ProjectNotFoundError(f"no {PROJECT_FILE} in {folder}")
    raw = path.read_bytes()
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise CorruptProjectError(f"{path}: {e}") from e
    if not isinstance(doc, dict):
        raise CorruptProjectError(f"{path}: top level must be an object")
    doc = migrate(doc)
    try:
        project = Project.model_validate(doc)
    except ValidationError as e:
        repaired = repair_zero_frames(doc)
        if repaired is None:
            raise CorruptProjectError(f"{path}: {e}") from e
        project = repaired
    for problem in project.key_tree_problems():
        print(f"KomaDirector: warning: {path}: {problem}", file=sys.stderr)
    return OpenProject(folder, project, saved_hash=_digest(raw), identity=folder_identity(folder))


def ensure_folders(op: OpenProject) -> None:
    """Make the working folders an opened project is missing (they may be absent after a copy).

    Called in the lifecycle operation once nothing can refuse the open any more. A read-only project
    still opens for viewing; writing then reports `ProjectWriteError`.
    """
    for sub in FOLDERS:
        with contextlib.suppress(OSError):
            (op.folder / sub).mkdir(parents=True, exist_ok=True)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _check_opens(doc: dict[str, Any]) -> None:
    """Refuse to write a document that `open_project` refuses, so a save never costs the user the project."""
    try:
        Project.model_validate(migrate(doc))
    except ValidationError as e:
        problems = e.errors(include_url=False, include_context=False, include_input=False)
        first = problems[0]
        # Only the kind of the first problem: a place or message can quote the user's own names.
        log.error(
            "project not saved: it could not be opened again (%d problems, first: %s)",
            len(problems),
            first["type"],
        )
        where = ".".join(str(part) for part in first["loc"])
        more = f" (and {len(problems) - 1} more)" if len(problems) > 1 else ""
        raise UnopenableProjectError(
            "the change was not saved, because the project could not be opened again with it: "
            f"{f'{where}: ' if where else ''}{first['msg']}{more}. The last saved project is unchanged."
        ) from e


def save(folder: Path, project: Project) -> str:
    """Write project.json atomically: a temporary file in the same folder, then replace.

    An invalid key tree, a project that could not be opened again (UnopenableProjectError) or a write
    failure leaves the previous project.json untouched. File system errors are raised as
    ProjectWriteError so the API can report them. Returns the SHA-256 of the written file.
    """
    folder = Path(folder)
    problems = project.key_tree_problems()
    if problems:
        raise ProjectError(f"cannot save {folder / PROJECT_FILE}: {'; '.join(problems)}")
    doc = project.to_json_dict()
    _check_opens(doc)
    text = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    try:
        fd, tmp = tempfile.mkstemp(prefix=".project.", suffix=".tmp", dir=folder)
    except OSError as e:
        raise ProjectWriteError(f"cannot save {folder / PROJECT_FILE}: {e}") from e
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        replace_file(tmp, folder / PROJECT_FILE)
    except BaseException as e:
        Path(tmp).unlink(missing_ok=True)
        if isinstance(e, OSError):
            raise ProjectWriteError(f"cannot save {folder / PROJECT_FILE}: {e}") from e
        raise
    return _digest(text.encode("utf-8"))
