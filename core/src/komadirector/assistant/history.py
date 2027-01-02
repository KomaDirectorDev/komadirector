"""Past assistant threads of a project, kept in app data, never in the project folder.

A project folder stays portable and free of chat logs: threads live under the user's config folder,
in one folder per project (`threads/<key>/`, the key a hash of the project folder's resolved path) and
one JSON file per thread. A project that is moved or copied therefore starts with an empty history;
a project file has no id of its own to follow it by (that would need a project format change). Save as
is the exception: it moves the threads along (`ThreadStore.move_project`).

A thread file holds what the dock showed: the transcript entries, the title, the agent and its session
id (to continue the session when the agent can load sessions). Like the transcript, it holds no
secrets the core manages: job settings name secrets only by environment variable.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import os
import re
import secrets
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic.alias_generators import to_camel

from .. import logs
from ..fileio import REPLACE_RETRY_SECONDS, replace_file

_READ_RETRY_INTERVAL = 0.05

log = logging.getLogger(__name__)

THREADS_DIR = "threads"
AGENT_FOLDERS_DIR = "agent-folders"
"""The agent's working folders: in app data, never the project folder; a conversation
continued after Save as keeps the folder it began in."""
AGENT_FOLDER_KEY = re.compile(r"^[0-9a-f]{32}$")
"""A core-managed per-project folder name under `agent-folders/` (`project_key`)."""
MAX_THREADS = 100
"""Threads kept per project; saving one more drops the least recently updated."""
THREAD_ID = re.compile(r"^[0-9a-f]{16}$")
THREAD_FILE = re.compile(r"^(?:\.thread-.*\.tmp|.*\.json)$")
"""A thread's file, or what an interrupted save left of one."""
PROJECT_FIELD = re.compile(r'"project"\s*:\s*("(?:[^"\\]|\\.)*")')
PROJECT_FIELD_WITHIN = 16_384
"""Bytes of a thread file read to find its project: it is written before the transcript."""
FORMAT = 1
MOVE_NOTE = "move-to.note"
"""In a thread folder: a Save as could not move all of it. Not `.json`, so it is no thread."""
MOVE_PAUSE = 0.005
"""Seconds between two moved threads, for another save that waits: a lock taken again at once starves it."""


class _View(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class ThreadSummary(_View):
    id: str
    title: str
    created: float = Field(description="Seconds since the epoch")
    updated: float = Field(description="Seconds since the epoch")
    agent: str | None = Field(None, description="The agent's name and version, when it gave them")
    messages: int = Field(0, description="Messages the user sent")


class ThreadRecord(ThreadSummary):
    """Saved assistant conversation stored in app data under `threads/<project_key>/<id>.json`."""

    format: int = FORMAT
    project: str = Field(description="The project folder when the thread was saved (for reading the file)")
    command: list[str] = Field(default_factory=list)
    session_id: str | None = Field(None, description="The agent's ACP session id")
    agent_folder: str | None = Field(
        None,
        description="Key of the core-managed agent working folder under `agent-folders/` the session ran in",
    )
    entries: list[dict[str, object]] = Field(default_factory=list)


class _MoveNote(BaseModel):
    """What a Save as left behind: where it belongs, for a later try (`ThreadStore.finish_move`)."""

    target: str = Field(description="`project_key` of the saved project")
    before: float = Field(description="When it was saved: only threads last updated by then belong to it")


@dataclass(frozen=True)
class MoveResult:
    """What a Save as did with the conversations (`ThreadStore.move_project`)."""

    left: int = 0
    """How many stayed with the original project."""
    retry: bool = False
    """Opening the saved project can move every one of them: the note for it was written, and none is
    held back by what the saved project already has."""


class _KeptBack(OSError):
    """The target's own threads keep this one out, so trying again alone does not move it."""


class ConversationLocks:
    """One lock for each conversation id, made when first asked for and dropped when nobody uses it.

    The same id in two projects (a Save as leaves such a copy) shares its lock. A lock can be taken again
    by the thread that has it. Who holds one conversation's lock may wait for no other's.
    """

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, tuple[threading.RLock, int]] = {}
        """Each lock with the number of callers that hold it or wait for it."""

    def acquire(self, thread_id: str, timeout: float = -1) -> bool:
        """Take the lock of `thread_id`.

        Args:
            thread_id: Conversation id.
            timeout: Most seconds to wait: 0 does not wait, -1 waits without a limit.

        Returns:
            Whether the lock was taken; then `release` must follow.
        """
        with self._guard:
            lock, users = self._locks.get(thread_id) or (threading.RLock(), 0)
            self._locks[thread_id] = (lock, users + 1)
        taken = False
        try:
            taken = lock.acquire(timeout=timeout)
        finally:
            if not taken:
                self._leave(thread_id)
        return taken

    def release(self, thread_id: str) -> None:
        """Give back the lock of `thread_id`, which this thread took with `acquire`."""
        self._locks[thread_id][0].release()
        self._leave(thread_id)

    @contextlib.contextmanager
    def hold(self, thread_id: str) -> Iterator[None]:
        """Hold the lock of `thread_id`, waiting for it without a limit."""
        self.acquire(thread_id)
        try:
            yield
        finally:
            self.release(thread_id)

    def _leave(self, thread_id: str) -> None:
        with self._guard:
            lock, users = self._locks[thread_id]
            if users > 1:
                self._locks[thread_id] = (lock, users - 1)
            else:
                del self._locks[thread_id]


def new_id() -> str:
    return secrets.token_hex(8)


def project_key(folder: Path) -> str:
    """Same folder, same key (case-insensitive where the file system is)."""
    path = os.path.normcase(str(folder.resolve()))
    return hashlib.sha256(path.encode("utf-8")).hexdigest()[:32]


def has_conversation(root: Path, project: Path) -> bool:
    """Return whether `project` has a non-empty assistant conversation on disk.

    Cheap at launch: returns `False` immediately when the project has no thread directory.
    Only threads containing at least one message written by the user count (`kind == "user"` or
    `messages > 0`). Fails closed (`True`) if the thread directory or any `.json` thread file
    cannot be read or parsed, so a damaged conversation file never leads to deletion.

    Args:
        root: App-data root containing the `threads/` directory.
        project: Project folder to inspect.

    Returns:
        `True` when a user conversation exists or a thread file is unreadable/damaged; `False`
        when no conversation exists or every thread holds nothing the user wrote.
    """
    try:
        folder = root / THREADS_DIR / project_key(project)
    except OSError as e:
        log.warning(
            "assistant history: could not resolve project for thread check (%s); keeping",
            logs.describe_error(e),
        )
        return True
    try:
        if not folder.exists():
            return False
        with os.scandir(folder) as it:
            entries = list(it)
    except FileNotFoundError:
        return False
    except OSError as e:
        log.warning(
            "assistant history: could not scan threads for project (%s); keeping",
            logs.describe_error(e),
        )
        return True
    for entry in entries:
        if entry.name.startswith(".thread-") and entry.name.endswith(".tmp"):
            # An interrupted save left a temporary thread file: treat as unsure and keep.
            log.warning("assistant history: incomplete temporary thread file found; keeping")
            return True
        if not entry.name.endswith(".json"):
            continue
        try:
            if not entry.is_file():
                continue
            data = json.loads(Path(entry.path).read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, UnicodeDecodeError, ValueError) as e:
            log.warning(
                "assistant history: damaged or unreadable thread file (%s); keeping",
                logs.describe_error(e),
            )
            return True
        if not isinstance(data, dict):
            log.warning("assistant history: damaged thread file (not an object); keeping")
            return True
        has_entries = "entries" in data
        has_messages = "messages" in data
        if not has_entries and not has_messages:
            log.warning("assistant history: damaged thread file (missing fields); keeping")
            return True
        if has_entries:
            raw_entries = data["entries"]
            if not isinstance(raw_entries, list) or any(not isinstance(item, dict) for item in raw_entries):
                log.warning("assistant history: damaged thread file (invalid entries); keeping")
                return True
            if any(item.get("kind") == "user" for item in raw_entries):
                return True
        if has_messages:
            messages = data["messages"]
            if isinstance(messages, bool) or not isinstance(messages, int):
                log.warning("assistant history: damaged thread file (invalid message count); keeping")
                return True
            if messages > 0:
                return True
    return False


@dataclass(frozen=True)
class ProjectReferences:
    """Which project folders the saved conversations name, wherever app data was then."""

    names: Mapping[str, frozenset[str]]
    """By project folder name (case folded): the thread folders whose conversations name one like it."""
    complete: bool
    """False when the project of some conversation could not be read: it may be any."""

    def may_refer_to(self, project: Path) -> bool:
        """Return whether a conversation kept under another path may belong to `project`.

        Threads are found by the project's absolute path, so they are lost from sight when the app-data
        folder is moved or renamed. Those found at the present path are `has_conversation`'s to judge.

        Args:
            project: Project folder whose name is looked for.

        Returns:
            `True` when a conversation names a folder like it, or when that cannot be told.
        """
        if not self.complete:
            return True
        found = self.names.get(project.name.casefold(), frozenset())
        try:
            return bool(found - {project_key(project)})
        except OSError as e:
            log.warning("assistant history: could not resolve project (%s); keeping", logs.describe_error(e))
            return True


def project_references(root: Path) -> ProjectReferences:
    """Read which projects the saved conversations belong to.

    Cheap at launch: the threads in one folder share one project path (`project_key`), so the start of
    one readable file per folder is enough.

    Args:
        root: App-data root containing the `threads/` directory.

    Returns:
        The project names found; not `complete` when a folder's conversations name none.
    """
    names: dict[str, set[str]] = {}
    unknown = 0
    try:
        with os.scandir(root / THREADS_DIR) as it:
            folders = [entry for entry in it if entry.is_dir()]
    except FileNotFoundError:
        return ProjectReferences({}, complete=True)
    except OSError as e:
        log.warning("assistant history: could not scan the threads (%s)", logs.describe_error(e))
        return ProjectReferences({}, complete=False)
    for folder in folders:
        try:
            with os.scandir(folder.path) as it:
                files = [Path(entry.path) for entry in it if THREAD_FILE.match(entry.name)]
        except FileNotFoundError:
            continue
        except OSError as e:
            log.warning("assistant history: could not scan a thread folder (%s)", logs.describe_error(e))
            unknown += 1
            continue
        name = next((found for file in files if (found := _project_name(file))), None)
        if name is not None:
            names.setdefault(name.casefold(), set()).add(folder.name)
        elif files:
            unknown += 1
    if unknown:
        log.warning("assistant history: the project of %d thread folder(s) is unknown", unknown)
    return ProjectReferences({name: frozenset(keys) for name, keys in names.items()}, not unknown)


def _project_name(file: Path) -> str | None:
    """The folder name of the project a thread file belongs to, also from a damaged file; None: unknown."""
    try:
        with file.open("rb") as f:
            start = f.read(PROJECT_FIELD_WITHIN).decode("utf-8", "replace")
            # A quote inside a JSON text is escaped, so this never matches words of the conversation.
            match = PROJECT_FIELD.search(start)
            if match is not None:
                project = json.loads(match.group(1))
            else:
                f.seek(0)
                data = json.loads(f.read())
                project = data.get("project") if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None
    if not isinstance(project, str):
        return None
    return re.split(r"[\\/]", project.rstrip("\\/"))[-1] or None


class ThreadStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        self._writing = ConversationLocks()
        """A move compares a thread with the one already at the target and then writes it, while the
        live thread may be saved there by the agent's turn: one at a time for each conversation."""
        self._pruning = threading.Lock()
        """Held while the oldest threads over the limit are dropped (`_prune`). May be taken by who holds a
        lock of `_writing`; who has this one waits for none of those."""

    def _folder(self, project: Path) -> Path:
        return self.root / THREADS_DIR / project_key(project)

    def agent_folder(self, project: Path | None) -> Path:
        """The agent's working folder for `project` (None: no project open), created when missing.

        The agent never starts in the project folder: agents bring their own shell and edit tools,
        which the core cannot see, so there they could change `project.json` with no approval and no
        change record. The folder stays the same for a project, because some agents keep their
        sessions by working folder and a past thread must still load; a conversation continued after
        Save as keeps the folder it began in. It holds only what the agent itself writes there;
        the app's MCP tools are its way to the project.
        """
        folder = self.root / AGENT_FOLDERS_DIR / (project_key(project) if project is not None else "none")
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def agent_folder_key(self, cwd: Path) -> str | None:
        """Return the 32-hex key when `cwd` is a core-managed per-project folder under `agent-folders/`.

        Args:
            cwd: Working folder the agent session actually ran in.

        Returns:
            The 32-hex folder name if `cwd` is a direct real child of `<root>/agent-folders/`,
            else `None` (for example for `"none"` or a caller-supplied custom `cwd`).
        """
        try:
            if cwd.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(cwd)):
                return None
            base = (self.root / AGENT_FOLDERS_DIR).resolve(strict=True)
            resolved = cwd.resolve(strict=True)
        except OSError:
            return None
        if resolved.parent != base:
            return None
        name = resolved.name
        return name if AGENT_FOLDER_KEY.match(name) else None

    def resolve_agent_folder(self, project: Path | None, recorded_key: str | None) -> Path:
        """Choose the working folder for resuming a saved conversation.

        Uses `<root>/agent-folders/<recorded_key>` only when `recorded_key` is a valid 32-hex key
        naming an existing, real (non-symlink, non-junction) directory directly inside
        `<root>/agent-folders/`. Never creates a folder from untrusted thread data. Falls back to
        `agent_folder(project)` (today's folder) with a warning log whenever the check fails or the
        folder is missing (including after app data was moved without it).

        Args:
            project: Currently open project folder, or `None` when no project is open.
            recorded_key: `ThreadRecord.agent_folder` read from the saved conversation, or `None`
                for conversations saved before this field existed.

        Returns:
            An existing working folder under `<root>/agent-folders/`.
        """
        if recorded_key is None:
            return self.agent_folder(project)
        if not AGENT_FOLDER_KEY.match(recorded_key):
            log.warning(
                "assistant history: ignoring invalid agent folder key in thread record; using project folder"
            )
            return self.agent_folder(project)
        base = self.root / AGENT_FOLDERS_DIR
        try:
            resolved_base = base.resolve(strict=True)
        except OSError:
            log.warning("assistant history: agent folders directory missing; using project folder")
            return self.agent_folder(project)
        candidate = base / recorded_key
        try:
            if candidate.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(candidate)):
                log.warning(
                    "assistant history: refusing linked agent folder in thread record; using project folder"
                )
                return self.agent_folder(project)
            if not candidate.is_dir():
                log.warning("assistant history: recorded agent folder is missing; using project folder")
                return self.agent_folder(project)
            resolved = candidate.resolve(strict=True)
            if resolved.parent != resolved_base:
                log.warning(
                    "assistant history: refusing agent folder outside agent-folders; using project folder"
                )
                return self.agent_folder(project)
        except OSError as e:
            log.warning(
                "assistant history: could not verify recorded agent folder (%s); using project folder",
                logs.describe_error(e),
            )
            return self.agent_folder(project)
        return candidate

    def _file(self, project: Path, thread_id: str) -> Path:
        if not THREAD_ID.match(thread_id):
            raise KeyError(thread_id)
        return self._folder(project) / f"{thread_id}.json"

    def has_file(self, project: Path, thread_id: str) -> bool:
        """Return whether a thread file for `thread_id` exists in `project` (readable or not).

        Args:
            project: Project folder to check.
            thread_id: Conversation id.

        Returns:
            `True` when the file exists on disk, `False` otherwise.
        """
        try:
            return self._file(project, thread_id).exists()
        except (KeyError, OSError):
            return False

    def read_for_save(self, project: Path, thread_id: str) -> tuple[ThreadRecord | None, bool]:
        """Read an existing thread file before a late save, retrying a transient lock.

        A file briefly held open without read sharing raises `PermissionError`: retry for up to
        `REPLACE_RETRY_SECONDS` (matching `replace_file`) before treating it as unreadable so an
        ordinary stop or switch does not create a duplicate conversation.

        Args:
            project: Project folder to inspect.
            thread_id: Conversation id.

        Returns:
            `(record, exists)` where `exists` is `True` when a file is present on disk (even if
            still locked or damaged) and `record` is the parsed `ThreadRecord` or `None`.
        """
        try:
            path = self._file(project, thread_id)
        except KeyError:
            return None, False
        deadline = time.monotonic() + REPLACE_RETRY_SECONDS
        while True:
            try:
                text = path.read_text(encoding="utf-8")
                break
            except FileNotFoundError:
                return None, False
            except UnicodeDecodeError:
                return None, True
            except PermissionError:
                if time.monotonic() >= deadline:
                    return None, True
                time.sleep(_READ_RETRY_INTERVAL)
            except OSError:
                return None, path.exists()
        try:
            return ThreadRecord.model_validate_json(text), True
        except (ValidationError, ValueError):
            return None, True

    def save(self, project: Path, record: ThreadRecord) -> None:
        """Keep `record` with `project`, replacing its earlier version. Raises OSError when it cannot."""
        with self._writing.hold(record.id):
            self._save(project, record)

    def _save(self, project: Path, record: ThreadRecord) -> None:
        folder = self._folder(project)
        folder.mkdir(parents=True, exist_ok=True)
        data = record.model_dump(mode="json", by_alias=True)
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=".thread-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            # Windows refuses it while another program reads the file; one try would lose the turn.
            replace_file(tmp, self._file(project, record.id))
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
        self._prune(project)

    def get(self, project: Path, thread_id: str) -> ThreadRecord | None:
        try:
            path = self._file(project, thread_id)
            return ThreadRecord.model_validate_json(path.read_text(encoding="utf-8"))
        except (KeyError, OSError, ValidationError, ValueError):
            return None

    def list(self, project: Path) -> list[ThreadSummary]:
        out: list[ThreadSummary] = []
        folder = self._folder(project)
        if not folder.is_dir():
            return out
        for path in folder.glob("*.json"):
            record = self.get(project, path.stem)
            if record is not None:
                out.append(
                    ThreadSummary.model_validate(record.model_dump(include=set(ThreadSummary.model_fields)))
                )
        out.sort(key=lambda t: t.updated, reverse=True)
        return out

    def delete(self, project: Path, thread_id: str) -> bool:
        try:
            self._file(project, thread_id).unlink()
        except (KeyError, FileNotFoundError):
            return False
        return True

    def move_project(self, source: Path, target: Path) -> MoveResult:
        """Move saved threads when an untitled project is saved to a new folder (Save as).

        A thread that cannot be moved stays where it is and does not hold back the others. A note
        beside it lets `finish_move` try again when the saved project is opened. A thread the
        target already has is neither replaced there nor deleted here.
        """
        src_folder = self._folder(source)
        if not src_folder.is_dir() or src_folder == self._folder(target):
            return MoveResult()
        note = _MoveNote(target=project_key(target), before=now())
        left, kept_back = self._move(src_folder, target)
        noted = left > 0 and self._write_note(src_folder, note)
        return MoveResult(left, retry=noted and not kept_back)

    def finish_move(self, project: Path) -> int:
        """Try again to move the threads an earlier Save as to `project` left behind.

        Threads the original project got or continued after that Save as are its own and stay there.

        Returns:
            How many threads still stay behind.
        """
        key, left = project_key(project), 0
        for path in list((self.root / THREADS_DIR).glob(f"*/{MOVE_NOTE}")):
            note = self._read_note(path)
            if note is not None and note.target == key:
                # The note stays as it is while something is left: writing it again could only lose it.
                left += self._move(path.parent, project, before=note.before)[0]
        return left

    def _read_note(self, path: Path) -> _MoveNote | None:
        try:
            return _MoveNote.model_validate_json(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            log.warning("assistant history: a move note could not be read (%s)", logs.describe_error(e))
            return None

    def _write_note(self, src_folder: Path, note: _MoveNote) -> bool:
        """Leave `note` in `src_folder`, whole or not at all; False when it could not be written."""
        try:
            fd, tmp = tempfile.mkstemp(dir=src_folder, prefix=".note-", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(note.model_dump_json())
                replace_file(tmp, src_folder / MOVE_NOTE)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                raise
        except OSError as e:  # the threads are safe where they are; nothing will try again
            log.warning("assistant history: the move note was not written (%s)", logs.describe_error(e))
            logs.log_error_detail(log, e)
            return False
        return True

    def _move(self, src_folder: Path, target: Path, before: float = math.inf) -> tuple[int, int]:
        """Move the threads of `src_folder` last updated by `before` to `target`.

        A move note there is removed once nothing is left for it. Returns how many threads stayed, and
        how many of those the target's own threads keep out (`_KeptBack`).
        """
        moved = left = kept_back = 0
        found: list[tuple[float, str, Path]] = []
        for path in list(src_folder.glob("*.json")):
            try:
                record = ThreadRecord.model_validate_json(path.read_text(encoding="utf-8"))
                found.append((record.updated, record.id, path))
            except FileNotFoundError:  # a slow earlier try moved it in the meantime (`finish_history_move`)
                continue
            except OSError as e:
                left += 1
                log.warning("assistant history: a thread could not be read (%s)", logs.describe_error(e))
            except ValueError:  # damaged: the dock never listed it, so nobody misses it
                log.warning("assistant history: a damaged thread file stays where it is")
        # Newest first: each save drops the target's oldest threads over the limit (`_prune`), which must
        # not be one that was moved just before and is gone from here.
        found.sort(key=lambda f: (-f[0], f[2].name))
        for _, thread_id, path in found:
            time.sleep(MOVE_PAUSE)
            try:
                with self._writing.hold(thread_id):
                    moved += self._move_thread(path, target, before)
            except OSError as e:
                left += 1
                kept_back += isinstance(e, _KeptBack)
                log.warning("assistant history: a thread could not be moved (%s)", logs.describe_error(e))
                logs.log_error_detail(log, e)
        if not left:
            note_file = src_folder / MOVE_NOTE
            note = self._read_note(note_file)
            try:
                # A later Save as of the original can have left a note for its own target meanwhile.
                if note is not None and note.target == project_key(target):
                    note_file.unlink(missing_ok=True)
            except OSError as e:  # the next open looks again and finds nothing to move
                log.warning("assistant history: the move note was not removed (%s)", logs.describe_error(e))
        with contextlib.suppress(OSError):
            src_folder.rmdir()  # only when nothing is left in it
        log.info("assistant history: %d threads moved, %d left behind", moved, left)
        return left, kept_back

    def _move_thread(self, path: Path, target: Path, before: float) -> bool:
        """Move one thread file; False when it is not this move's. Raises OSError when it must stay."""
        if not path.exists():  # a slow earlier try moved it in the meantime (`finish_history_move`)
            return False
        try:
            record = ThreadRecord.model_validate_json(path.read_text(encoding="utf-8"))
            there = self._file(target, record.id)
        except (KeyError, ValueError):  # damaged: the dock never listed it, so nobody misses it
            log.warning("assistant history: a damaged thread file stays where it is")
            return False
        if record.updated > before:
            return False
        if there.exists():
            # Nothing is replaced or deleted here: both files stay.
            other = self.get(target, record.id)
            if other is None or other.updated < record.updated:
                raise _KeptBack("an older or unreadable file of the same thread is in the way")
            # The live thread was saved to the new folder since: that copy went on from this one, so
            # there is nothing left to move and no reason to try again.
            log.info("assistant history: the target has this thread already; the earlier copy stays")
            return False
        self.save(target, record.model_copy(update={"project": str(target)}))
        if not there.is_file():
            # The limit of threads per project (`MAX_THREADS`) dropped it again as the oldest one: the
            # original's file is then the only one.
            raise _KeptBack("the project already keeps as many newer threads as it can")
        with contextlib.suppress(OSError):
            path.unlink()
        return True

    def _prune(self, project: Path) -> None:
        """Drop the least recently updated threads over `MAX_THREADS`, except one being written now.

        Only the count is read while there are not too many, so a save waits here for another one's only
        when both added a thread over the limit. Never raises: the thread that was saved is saved.
        """
        if sum(1 for _ in self._folder(project).glob("*.json")) <= MAX_THREADS:
            return
        with self._pruning:
            for old in self.list(project)[MAX_THREADS:]:
                self._drop_old(project, old)

    def _drop_old(self, project: Path, old: ThreadSummary) -> None:
        """Delete `old`, unless it was saved since it was listed or is being written: it is not old then."""
        if not self._writing.acquire(old.id, timeout=0):
            return
        try:
            now_there = self.get(project, old.id)
            if now_there is not None and now_there.updated == old.updated:
                self.delete(project, old.id)
        except OSError as e:  # the next save that is over the limit tries again
            log.warning("assistant history: an old thread was not dropped (%s)", logs.describe_error(e))
        finally:
            self._writing.release(old.id)


def now() -> float:
    return time.time()
