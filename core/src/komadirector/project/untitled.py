"""Untitled projects: a project that works at once, its location chosen later with Save as.

An untitled project is an ordinary project (same file format, same API, relative paths) in a folder
of its own under `<config>/untitled/`. Only three things differ:

- it is never added to the recent list;
- closing it discards it (the UI asks first when it has content), unless its folder holds user files
  nobody was asked about: that folder is kept;
- Save as copies its folder to a chosen local-drive folder and marks the original untitled folder
  as saved so it is neither reopened nor deleted on future launches.

A folder left there by a crash still holds `project.json`; the next launch opens it again instead of
starting a new one (or reopening the last saved project) when it has content, so nothing the
user made is lost. Startup recovery never deletes or rolls back untitled or staging folders.
"""

from __future__ import annotations

import contextlib
import ctypes
import dataclasses
import errno
import json
import logging
import os
import secrets
import shutil
import stat
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from .. import logs
from ..assistant.history import ProjectReferences, has_conversation, project_references
from ..fileio import REPLACE_RETRY_SECONDS, rename_folder, replace_file, retry_refused
from ..settings import config_dir
from . import cuts, staging, store
from .errors import ProjectError
from .model import Project, ProjectSettings

log = logging.getLogger(__name__)

UNTITLED_DIR = "untitled"
UNTITLED_LOCKS_DIR = "untitled-locks"
"""App-data directory holding advisory OS lock files for currently open untitled folders."""
SKIP_COPY_DIRS = frozenset({"cache"})
"""Top-level project directories skipped when copying a project (rebuilt on demand)."""
PROGRESS_MIN_INTERVAL = 0.05
"""Minimum seconds between intermediate progress callbacks on large copies."""
SAVED_MARKER_FILE = ".komadirector-saved.json"
"""Hidden marker written inside an untitled folder after Save as finishes so startup skips it."""
SAVE_AS_RECOVERY_FILE = "save-as-recovery.json"
"""Legacy preservation ledger written by (`24257149`), read to keep protecting listed folders."""
SAVE_AS_JOURNAL_FILE = "save-as.json"
"""Journal file in app data recording an in-progress Save as across crashes."""
SAVE_AS_JOURNAL_VERSION = 3
"""Format version of `save-as.json` for copy-only Save as."""
_LEGACY_V2_JOURNAL_VERSION = 2
"""Previous journal format written by (`24257149`), accepted on upgrade without deleting files."""
STAGING_PREFIX_TAG = staging.SAVING_TAG
"""Marker inside a sibling staging folder's name for staged Save as copies."""
_DRIVE_REMOTE = 4
"""Win32 `GetDriveTypeW` constant indicating a mapped network drive."""

SaveAsState = Literal["preparing", "staging", "publishing", "committed"]
"""Lifecycle state stored in `save-as.json` (`staging`/`publishing` in v3; plus v2 upgrade states)."""
_V3_STATES: frozenset[str] = frozenset({"staging", "publishing"})
_V2_STATES: frozenset[str] = frozenset({"preparing", "staging", "publishing", "committed"})


@dataclass(frozen=True)
class SaveAsJournal:
    """Persistent Save as intent written to app data across crashes."""

    source: Path
    """Resolved path of the untitled project being saved."""
    target: Path
    """Resolved destination folder chosen by the user."""
    state: SaveAsState
    """Current phase: `staging` or `publishing`."""
    staging: Path | None = None
    """Sibling temporary folder used while staging the copy, if any."""


@dataclass(frozen=True)
class SaveAsRecovery:
    """Outcome of reconciling an interrupted Save as journal on startup."""

    source: Path
    """Original untitled folder from the journal."""
    target: Path
    """Destination folder from the journal."""
    folder: Path | None
    """Project folder to open after reconciliation (`target`, `source`, or `None`)."""
    completed: bool
    """True when `target` holds the published project and Save as was completed."""


@dataclass(frozen=True)
class SaveAsProgress:
    """File and byte progress of a Save as copy."""

    done: int
    total: int
    copied_bytes: int
    total_bytes: int


@dataclass(frozen=True)
class SaveAsResult:
    """Outcome of copying an untitled project folder to its new location."""

    target: Path
    moved: bool = False
    """Always `False` because Save as copies without moving or deleting `source`."""


@dataclass(frozen=True)
class KeptUntitled:
    """An untitled project with work in it that is not open and was not saved."""

    folder: Path
    modified: float
    """When its `project.json` last changed, in seconds since the epoch."""
    cuts: int


def root() -> Path:
    """Where untitled projects live: `<config>/untitled/`."""
    return config_dir() / UNTITLED_DIR


def is_untitled(folder: Path) -> bool:
    """True when `folder` is an untitled project's folder (a direct child of `root()`)."""
    try:
        return Path(folder).resolve().parent == root().resolve()
    except OSError:
        return False


def has_content(project: Project, folder: Path | None = None) -> bool:
    """Return whether the project holds work of the user's.

    Counts any cut other than an untouched blank one, an imported page (even one not segmented yet,
    or whose segmentation failed or was cancelled), a key, an edited timeline item, changed project
    settings, or (when `folder` is given) a non-empty assistant conversation. Closing an untitled
    project with content asks first and switching away keeps it; an empty one is discarded silently.

    Placing the blank cut on the timeline is not work: a timeline build does that on its own.

    Args:
        project: Loaded project model to inspect.
        folder: Optional project folder path used to check saved assistant conversations in app data.

    Returns:
        `True` when the project holds user work (or has a damaged/unreadable conversation file).
    """
    if project.pages or project.keys:
        return True
    if any(item.edited for item in project.timeline):
        return True
    if project.settings != ProjectSettings():
        return True
    if bool(project.cuts) and cuts.untouched_blank_cut(project) is None:
        return True
    return folder is not None and has_conversation(config_dir(), folder)


def is_saved(folder: Path) -> bool:
    """Return `True` when `folder` carries the Save as completion marker.

    Args:
        folder: Untitled project folder to inspect.

    Returns:
        `True` if `<folder>/.komadirector-saved.json` exists as a file, else `False`.
    """
    return (Path(folder) / SAVED_MARKER_FILE).is_file()


def mark_saved(folder: Path, target: Path) -> None:
    """Mark an untitled project folder as already saved to `target` without deleting it.

    Writes `<folder>/.komadirector-saved.json` atomically so future launches neither automatically
    reopen nor delete the original untitled folder.

    Args:
        folder: Original untitled project folder to mark.
        target: Saved destination folder path recorded in the marker.

    Raises:
        OSError: If writing or replacing the marker file fails.
    """
    folder = Path(folder)
    marker = folder / SAVED_MARKER_FILE
    payload = {
        "version": 1,
        "target": str(Path(target).resolve()),
        "savedAt": datetime.now(UTC).isoformat(),
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=".saved.", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        replace_file(tmp, marker)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    log.info("untitled.mark_saved: marked %s as saved to %s", folder.name, Path(target).name)


def create(*, rename_wait: float = REPLACE_RETRY_SECONDS) -> store.OpenProject:
    """Create a new untitled project in a new folder named after the current time.

    It starts with the blank cut every new project starts with. The project is built in a
    private staging folder (`staging.claim`), which Open and launch discovery never adopt, and
    promoted to its public name only when it is complete. The name is claimed with a rename that
    never replaces a folder, so two New requests at the same moment never share one. Call in the
    lifecycle operation that installs it; a failure leaves nothing behind. Raises `ProjectError` when
    Windows keeps refusing the rename (`rename_folder`) for `rename_wait` seconds: New waits longer
    than the launch, which has to finish before the shell gives up on the core.
    """
    base = root()
    base.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%f")
    staged_folder = staging.claim(base, stamp)
    try:
        staged = store.create(staged_folder)
        cuts.add_blank_cut(staged)
        folder = base / stamp
        n = 1
        while True:
            if not folder.exists():
                try:
                    rename_folder(staged_folder, folder, wait=rename_wait)
                    break
                except OSError as e:
                    if not folder.exists():
                        raise ProjectError(f"could not create a new project in {folder}: {e}") from e
            n += 1
            folder = base / f"{stamp}-{n}"
    except BaseException:
        staging.release(staged_folder)
        raise
    staging.unregister(staged_folder)
    if n > 1:
        log.info("untitled folder name taken; using suffix %d", n)
    return dataclasses.replace(staged, folder=folder, identity=store.folder_identity(folder))


def _is_link_or_junction(path: Path) -> bool:
    """Return `True` when `path` is a symlink, Windows junction, or reparse point (fail closed)."""
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(os.path, "isjunction", None)
        if is_junction is not None and is_junction(path):
            return True
        st = os.lstat(path)
        reparse_attr = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        if reparse_attr and (getattr(st, "st_file_attributes", 0) & reparse_attr):
            return True
    except OSError:
        return True
    return False


def _remove_tree_no_follow(folder: Path) -> None:
    """Remove `folder` without following symlinks or Windows junctions and without `shutil.rmtree`."""
    if _is_link_or_junction(folder):
        raise OSError(f"refusing to traverse link or junction: {folder.name}")
    with os.scandir(folder) as it:
        entries = list(it)
    for entry in entries:
        entry_path = Path(entry.path)
        if _is_link_or_junction(entry_path):
            # Remove only the link/junction entry itself, never recursing into its target.
            try:
                os.unlink(entry_path)
            except (PermissionError, IsADirectoryError):
                os.rmdir(entry_path)
        elif entry.is_dir(follow_symlinks=False):
            _remove_tree_no_follow(entry_path)
        else:
            os.unlink(entry_path)
    os.rmdir(folder)


def _try_lock_file_nonblocking(fd: int) -> None:
    """Acquire a non-blocking exclusive advisory lock on byte 0 of `fd`, or raise `OSError`."""
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_file(fd: int) -> None:
    """Release an advisory lock acquired by `_try_lock_file_nonblocking` (best effort)."""
    if sys.platform == "win32":
        import msvcrt

        with contextlib.suppress(OSError):
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)


def _folder_lock_path(folder: Path) -> Path:
    """Path of the out-of-folder advisory lock file for an untitled `folder`."""
    return config_dir() / UNTITLED_LOCKS_DIR / f"{Path(folder).name}.lock"


class UntitledFolderLock:
    """Advisory OS lock handle held while a running core instance has an untitled folder open."""

    def __init__(self, folder: Path, lock_path: Path, fp: Any) -> None:
        """Store the open lock file handle for `folder`.

        Args:
            folder: Resolved untitled project folder being locked.
            lock_path: Out-of-folder lock file path under `<config>/untitled-locks/`.
            fp: Open binary file object holding the OS advisory lock.
        """
        self.folder = folder
        self._lock_path = lock_path
        self._fp: Any = fp

    def release(self) -> None:
        """Release the OS lock and close its handle (idempotent)."""
        fp = self._fp
        if fp is None:
            return
        self._fp = None
        try:
            _unlock_file(fp.fileno())
        finally:
            with contextlib.suppress(OSError):
                fp.close()
        with contextlib.suppress(OSError):
            self._lock_path.unlink(missing_ok=True)


def acquire_folder_lock(folder: Path) -> UntitledFolderLock | None:
    """Acquire an advisory in-use lock for an open untitled `folder` so another launch skips it.

    Stored under `<config>/untitled-locks/` (outside `folder` so directory renames on Windows are
    never blocked by an open handle inside `folder`). The OS releases the lock automatically if
    this process exits or crashes.

    Args:
        folder: Untitled project folder currently open in this core instance.

    Returns:
        `UntitledFolderLock` handle to release on switch/shutdown, or `None` if not lockable.
    """
    folder = _safe_resolve(folder)
    if not is_untitled(folder) or not folder.is_dir():
        return None
    lock_path = _folder_lock_path(folder)
    fp: Any = None
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fp = lock_path.open("a+b")
        fp.seek(0, os.SEEK_END)
        if fp.tell() == 0:
            fp.write(b"1")
            fp.flush()
        _try_lock_file_nonblocking(fp.fileno())
        return UntitledFolderLock(folder, lock_path, fp)
    except OSError as e:
        if fp is not None:
            with contextlib.suppress(OSError):
                fp.close()
        log.debug("untitled.lock: could not lock %s (%s)", folder.name, logs.describe_error(e))
        return None


def is_folder_in_use(folder: Path) -> bool:
    """Return `True` when another running instance holds the advisory lock for `folder`.

    Fails closed (`True`) on lock contention or unexpected `OSError` when a lock file exists,
    and returns `False` without creating any file when no lock file is present.

    Args:
        folder: Untitled project folder to probe.

    Returns:
        `True` if another running instance appears to have `folder` open, else `False`.
    """
    lock_path = _folder_lock_path(folder)
    if not lock_path.exists():
        return False
    fp: Any = None
    try:
        fp = lock_path.open("r+b")
        fp.seek(0, os.SEEK_END)
        if fp.tell() == 0:
            fp.write(b"1")
            fp.flush()
        _try_lock_file_nonblocking(fp.fileno())
        _unlock_file(fp.fileno())
        return False
    except FileNotFoundError:
        return False
    except OSError:
        return True
    finally:
        if fp is not None:
            with contextlib.suppress(OSError):
                fp.close()


def _safe_resolve(path: Path) -> Path:
    """Resolve `path` when possible, falling back to an absolute path on `OSError`."""
    try:
        return Path(path).resolve()
    except OSError:
        return Path(path).absolute()


def _v2_preserved_paths() -> tuple[frozenset[Path], bool]:
    """Read folder paths recorded in the legacy `save-as-recovery.json` ledger, if present.

    Returns `(paths, readable_ok)`. Fails closed (`readable_ok=False`) on unreadable or corrupt
    files so protected folders are never auto-discarded.
    """
    path = config_dir() / SAVE_AS_RECOVERY_FILE
    if not path.is_file():
        return frozenset(), True
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        entries = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            raise ValueError("invalid save-as-recovery entries")
        paths: set[Path] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            raw_list = entry.get("preserved")
            if isinstance(raw_list, list):
                for item in raw_list:
                    if isinstance(item, str) and item:
                        paths.add(_safe_resolve(Path(item)))
        return frozenset(paths), True
    except (OSError, UnicodeDecodeError, ValueError) as e:
        log.warning("untitled.recovery_ledger: unreadable legacy ledger (%s)", logs.describe_error(e))
        logs.log_error_detail(log, e)
        return frozenset(), False


def has_user_files(folder: Path) -> bool:
    """Return `True` when `folder` contains any file beyond an untouched empty untitled project.

    The baseline files of a brand-new empty untitled project are `project.json`, the untouched
    blank cut (`cuts/c000.png`), `.komadirector-saved.json`, and rebuilt `cache/` files. Any other
    file (or any `OSError` while scanning `folder`) returns `True` so folders that may hold user
    files are never automatically discarded.

    Args:
        folder: Untitled project folder to inspect.

    Returns:
        `True` if any extra file exists or scanning fails; `False` when only baseline files exist.
    """
    folder = Path(folder)
    baseline = {store.PROJECT_FILE, cuts.BLANK_CUT_SRC, SAVED_MARKER_FILE}
    walk_failed = False

    def _on_error(err: OSError) -> None:
        nonlocal walk_failed
        walk_failed = True
        log.warning(
            "untitled.has_user_files: could not scan %s (%s); treating as protected",
            folder.name,
            logs.describe_error(err),
        )
        logs.log_error_detail(log, err)

    try:
        for root_dir, dirnames, filenames in os.walk(folder, onerror=_on_error):
            rel_root = Path(root_dir).relative_to(folder)
            if rel_root == Path("."):
                dirnames[:] = [d for d in dirnames if d not in SKIP_COPY_DIRS]
            for name in filenames:
                rel = (rel_root / name).as_posix()
                if rel not in baseline:
                    return True
            if walk_failed:
                return True
    except OSError as e:
        log.warning(
            "untitled.has_user_files: could not inspect %s (%s); treating as protected",
            folder.name,
            logs.describe_error(e),
        )
        logs.log_error_detail(log, e)
        return True
    return walk_failed


def is_protected(folder: Path, references: ProjectReferences | None = None) -> bool:
    """Return `True` when `folder` must not be silently auto-discarded on switch or Close.

    Protects any untitled folder that holds extra user files on disk (`has_user_files`), was
    recorded in the legacy `save-as-recovery.json` ledger (failing closed if the ledger is
    unreadable), or has the name of a project a conversation saved under another path belongs to:
    the app-data folder was moved or renamed since.

    Args:
        folder: Untitled project folder being left during New, Open or Close, or found at launch.
        references: The conversations' projects when the caller has read them already.

    Returns:
        `True` if the folder should be kept instead of auto-discarded.
    """
    preserved, ledger_ok = _v2_preserved_paths()
    if not ledger_ok or _safe_resolve(folder) in preserved:
        return True
    if has_user_files(folder):
        return True
    if references is None:
        references = project_references(config_dir())
    if references.may_refer_to(folder):
        log.info("untitled: a conversation may belong to %s; keeping it", folder.name)
        return True
    return False


def leftover() -> Path | None:
    """Return the best unsaved untitled project left by an earlier run, if any.

    Prefers the newest unsaved untitled project that holds user content (`has_content`) so a newer
    empty untitled folder created right before a crash never hides earlier work. Falls back to the
    newest non-protected empty untitled folder when none have content. Skips staging/quarantine
    folders, folders marked as saved via `mark_saved`, empty folders listed in the legacy
    `save-as-recovery.json`, and folders without `project.json`. Never deletes any folder on disk
    during startup.

    Returns:
        Path to the selected unsaved untitled project holding `project.json`, or `None`.
    """
    base = root()
    if not base.is_dir():
        return None
    preserved, _ = _v2_preserved_paths()
    candidates: list[Path] = []
    for child in base.iterdir():
        if not child.is_dir():
            continue
        if staging.is_staging(child):
            log.info("untitled.leftover: skipping staging folder %s left by an earlier run", child.name)
            continue
        if is_saved(child):
            log.debug("untitled.leftover: skipping saved untitled folder %s", child.name)
            continue
        if (child / store.PROJECT_FILE).is_file():
            candidates.append(child)
        else:
            log.warning(
                "untitled.leftover: skipping folder %s without %s (left intact on disk)",
                child.name,
                store.PROJECT_FILE,
            )
    newest_empty: Path | None = None
    for child in sorted(candidates, key=lambda p: p.name, reverse=True):
        op = _open_if_valid(child)
        if op is None:
            continue
        if has_content(op.project, op.folder):
            return child
        if _safe_resolve(child) in preserved:
            log.info("untitled.leftover: keeping preserved legacy recovery folder %s", child.name)
            continue
        if newest_empty is None:
            newest_empty = child
    return newest_empty


def kept(
    open_folder: Path | None = None,
    own_lock: Path | None = None,
    holds_unsaved: Callable[[Path], bool] = lambda folder: False,
) -> list[KeptUntitled]:
    """The untitled projects that hold work, are not open and were not saved, last changed first.

    Launch opens only one of them (`leftover`, by the same rules); the UI lists the others. Reads only:
    nothing is changed, repaired or removed, and one that does not open is left out.

    Args:
        open_folder: The open project's folder, which is not listed.
        own_lock: The folder this core holds the in-use lock of. A switch lets go of the last project's
            lock only after it told the UI, so that lock alone does not say another app has it open.
        holds_unsaved: Whether a folder has work that is not on disk yet (`AssistantService.holds_unsaved`).
    """
    try:
        children = list(root().iterdir())
    except FileNotFoundError:
        return []
    skip = _safe_resolve(open_folder) if open_folder is not None else None
    own = _safe_resolve(own_lock) if own_lock is not None else None
    found: list[KeptUntitled] = []
    for child in children:
        if staging.is_staging(child) or is_saved(child) or _safe_resolve(child) == skip:
            continue
        op = _open_if_valid(child)
        # One that another running app has open is not this one's to offer.
        if op is None or not (has_content(op.project, op.folder) or holds_unsaved(child)):
            continue
        if _safe_resolve(child) != own and is_folder_in_use(child):
            continue
        try:
            modified = (child / store.PROJECT_FILE).stat().st_mtime
        except OSError:  # gone since: nothing to offer
            continue
        found.append(KeptUntitled(folder=child, modified=modified, cuts=len(op.project.cuts)))
    found.sort(key=lambda k: (k.modified, k.folder.name), reverse=True)
    log.debug("untitled.kept: %d projects with unsaved work", len(found))
    return found


def _cleanup_empty_untitled(keep: Path) -> None:
    """Remove truly empty, unprotected, unused untitled folders on launch (never `keep`).

    Reuses `has_content`, `is_protected` (including `has_user_files` and legacy
    `save-as-recovery.json`), and `is_folder_in_use`. Leaves any unreadable, ambiguous, saved,
    protected, content-bearing, or in-use folder untouched, and logs every removal or failure
    without ever blocking startup. The conversations' projects are read once, and only when there is
    a folder to remove.
    """
    references: ProjectReferences | None = None
    base = root()
    if not base.is_dir():
        return
    keep_resolved = _safe_resolve(keep)
    try:
        children = list(base.iterdir())
    except OSError as e:
        log.warning("untitled.open_on_launch: could not scan untitled root (%s)", logs.describe_error(e))
        logs.log_error_detail(log, e)
        return
    for child in children:
        if not child.is_dir() or _is_link_or_junction(child):
            continue
        if _safe_resolve(child) == keep_resolved:
            continue
        if staging.is_staging(child) or is_saved(child):
            continue
        if not (child / store.PROJECT_FILE).is_file():
            continue
        op = _open_if_valid(child)
        if op is None or has_content(op.project, op.folder):
            continue
        if references is None:
            references = project_references(config_dir())
        if is_protected(child, references) or is_folder_in_use(child):
            continue
        try:
            quarantine = detach(child, op.identity, wait=0)
            if quarantine is not None:
                _remove_tree_no_follow(quarantine)
                staging.unregister(quarantine)
                log.info("untitled.open_on_launch: removed empty untitled folder %s", child.name)
        except (ProjectError, OSError) as e:
            log.warning(
                "untitled.open_on_launch: could not remove empty untitled folder %s (%s); kept on disk",
                child.name,
                logs.describe_error(e),
            )
            logs.log_error_detail(log, e)


def open_on_launch(last: Path | None = None) -> store.OpenProject:
    """Choose and open the initial project on application launch.

    1. An unsaved untitled project with content left by an earlier run (a crash, or one the user
       switched away from), so nothing the user made is lost.
    2. Else `last`, the last saved project, when its folder still holds a project that opens.
    3. Else the empty untitled project left behind, or a new one.

    After choosing the project to open, cleans up any other truly empty, unprotected, unused
    untitled folders so empty folders do not pile up across launches (never touching the folder
    being opened, saved originals, folders with content/user files, legacy-protected folders, or
    folders held by another running instance).

    Args:
        last: Optional path to the most recently saved project to reopen.

    Returns:
        Opened `store.OpenProject` for startup.
    """
    previous = leftover()
    kept: store.OpenProject | None = None
    if previous is not None:
        with contextlib.suppress(ProjectError):
            kept = store.open_project(previous)
    if kept is not None and has_content(kept.project, kept.folder):
        opened = kept
    elif last is not None and (Path(last) / store.PROJECT_FILE).is_file():
        opened_last: store.OpenProject | None = None
        with contextlib.suppress(ProjectError):
            opened_last = store.open_project(Path(last))
        opened = opened_last if opened_last is not None else (kept if kept is not None else create())
    else:
        opened = kept if kept is not None else create()
    _cleanup_empty_untitled(keep=opened.folder)
    return opened


def detach(
    folder: Path, identity: store.FolderIdentity | None = None, *, wait: float | None = None
) -> Path | None:
    """Detach a discarded untitled project's folder into a private quarantine (`staging.quarantine`).

    Only the folder that was open (`identity`) is detached; the quarantine is never opened or
    offered at launch. Returns the quarantine to delete (`remove_detached`), or None when the folder
    is already gone. Raises `ProjectError` when it cannot be detached: the folder stays as it was.

    Args:
        folder: Untitled project folder to detach.
        identity: Expected `(st_dev, st_ino)` captured when the project was opened, or `None`.
        wait: Optional rename retry budget in seconds (`0` for launch clean-up, `None` for the default).

    Returns:
        Path of the quarantine folder to delete, or `None` when `folder` is already gone.
    """
    if not is_untitled(folder):
        raise ProjectError(f"not an untitled project: {folder}")
    return staging.quarantine(folder, identity, wait=wait)


def remove_detached(quarantine: Path | None) -> None:
    """Delete a quarantine made by `detach` (called after the switch or close has committed)."""
    if quarantine is not None:
        staging.remove_quarantine(quarantine)


def discard(folder: Path, identity: store.FolderIdentity | None = None) -> None:
    """Remove an untitled project's folder (only inside `root()`, and matching `identity` if given)."""
    remove_detached(detach(folder, identity))


def _is_unc_path(target: Path) -> bool:
    """Return `True` when `target` is a plain UNC path (`\\\\server\\share` or `\\\\?\\UNC\\...`)."""
    norm = str(target).replace("/", "\\")
    upper = norm.upper()
    if upper.startswith(("\\\\?\\UNC\\", "\\\\.\\UNC\\")):
        return True
    if norm.startswith("\\\\"):
        is_extended_drive = (
            len(norm) >= 6 and norm[:4] in ("\\\\?\\", "\\\\.\\") and norm[4].isalpha() and norm[5] == ":"
        )
        return not is_extended_drive
    return False


def _extract_windows_drive_root(target: Path) -> str | None:
    """Return the Windows drive root (e.g. `C:\\`) for `target`, or `None` if not a drive path."""
    norm = str(target).replace("/", "\\")
    if norm.startswith(("\\\\?\\", "\\\\.\\")) and len(norm) >= 6 and norm[4].isalpha() and norm[5] == ":":
        return f"{norm[4]}:\\"
    if len(norm) >= 2 and norm[0].isalpha() and norm[1] == ":":
        return f"{norm[0]}:\\"
    return None


def _windows_drive_type(drive_root: str) -> int | None:
    """Return Win32 `GetDriveTypeW(drive_root)` on Windows, or `None` on other platforms."""
    if sys.platform != "win32":
        return None
    try:
        return int(ctypes.windll.kernel32.GetDriveTypeW(drive_root))
    except OSError:
        return None


def _require_local_drive(target: Path) -> None:
    """Reject plain UNC paths and mapped network drives; only local drives are supported."""
    if _is_unc_path(target):
        log.warning("untitled.save_as: rejected UNC target %s (not yet supported)", target.name)
        raise ProjectError(
            "Save as to network drives or UNC paths is not yet supported; choose a folder on a local drive."
        )
    drive_root = _extract_windows_drive_root(target)
    if drive_root is not None and _windows_drive_type(drive_root) == _DRIVE_REMOTE:
        log.warning(
            "untitled.save_as: rejected mapped network drive target %s (not yet supported)",
            target.name,
        )
        raise ProjectError(
            "Save as to network drives or UNC paths is not yet supported; choose a folder on a local drive."
        )


def _collect_copy_entries(source: Path) -> tuple[list[Path], list[tuple[Path, int]]]:
    """List relative directories and `(relative_file, byte_size)` pairs under `source`, skipping cache.

    Fails closed (`OSError`) if any subdirectory cannot be listed or any file cannot be statted so
    Save as never reports success after silently skipping unreadable files.
    """
    dirs: list[Path] = []
    files: list[tuple[Path, int]] = []

    def _raise_walk_error(err: OSError) -> None:
        raise err

    for root_dir, dirnames, filenames in os.walk(source, onerror=_raise_walk_error):
        rel_root = Path(root_dir).relative_to(source)
        if rel_root == Path("."):
            dirnames[:] = [d for d in dirnames if d not in SKIP_COPY_DIRS]
        dirnames.sort()
        filenames.sort()
        for d in dirnames:
            dirs.append(rel_root / d)
        for name in filenames:
            if rel_root == Path(".") and name == SAVED_MARKER_FILE:
                continue
            rel_file = rel_root / name
            size = (source / rel_file).stat().st_size
            files.append((rel_file, size))
    return dirs, files


COPY_CHUNK_BYTES = 1024 * 1024
"""Chunk size (1 MiB) for streaming Save as file copies so large files report byte progress."""

CHUNKED_COPY_MIN_BYTES = 16 * 1024 * 1024
"""Files up to 16 MiB copy via `shutil.copy2` (fast OS copy, keeping full Windows attributes and
finishing well under 0.1 s); files strictly larger stream in chunks so mid-file progress moves."""

CopyFailureKind = Literal["size_changed", "short_write", "disk_full", "other"]
"""Structured failure category logged when a staged Save as copy raises `OSError`."""

_WINERROR_DISK_FULL = frozenset({39, 112})
"""Win32 `ERROR_HANDLE_DISK_FULL` (39) and `ERROR_DISK_FULL` (112)."""


class _CopyError(OSError):
    """Internal `OSError` carrying the structured failure kind of `_copy_file_chunked`."""

    def __init__(self, kind: Literal["size_changed", "short_write"], message: str) -> None:
        super().__init__(message)
        self.copy_kind: Literal["size_changed", "short_write"] = kind


def _copy_failure_kind(error: OSError) -> CopyFailureKind:
    """Classify a staged Save as copy `OSError` into a fixed kind without reading its message."""
    if isinstance(error, _CopyError):
        return error.copy_kind
    winerror = getattr(error, "winerror", None)
    if error.errno == errno.ENOSPC or (
        isinstance(winerror, int) and not isinstance(winerror, bool) and winerror in _WINERROR_DISK_FULL
    ):
        return "disk_full"
    return "other"


def _copy_file_chunked(
    src: Path,
    dst: Path,
    *,
    buf: bytearray,
    on_chunk: Callable[[int], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    chunked_min_bytes: int = CHUNKED_COPY_MIN_BYTES,
) -> int:
    """Copy `src` to new `dst` with no-overwrite, completeness and cancel checks.

    Files up to `chunked_min_bytes` use `shutil.copy2` (fast OS copy) followed by a destination
    size check. Larger files open `dst` exclusively (`xb`, unbuffered), poll `should_stop` before
    each chunk, verify that every byte of `src` reached `dst`, and restore timestamps and read-only
    via `shutil.copystat`. Both paths remove a partial destination file on error and never overwrite
    an existing target.

    Args:
        src: Source file to copy.
        dst: Destination path that must not already exist.
        buf: Reusable byte buffer whose length sets the chunk size for large files.
        on_chunk: Optional callback receiving cumulative bytes written for `src` after each chunk.
        should_stop: Optional predicate checked before each chunk; raises `InterruptedError` when True.
        chunked_min_bytes: Maximum file size copied with `shutil.copy2`; larger files use chunks.

    Returns:
        Exact number of bytes copied from `src`.

    Raises:
        FileExistsError: If `dst` already exists or is a symlink.
        InterruptedError: If `should_stop()` becomes True before or during the copy.
        OSError: On any read, short-write, or size mismatch error.
    """
    if dst.exists() or dst.is_symlink():
        raise FileExistsError(f"refusing to overwrite existing file: {dst.name}")
    src_size = src.stat().st_size
    if src_size <= chunked_min_bytes:
        try:
            shutil.copy2(src, dst)
            actual_dst_size = dst.stat().st_size
            if actual_dst_size != src_size:
                raise _CopyError(
                    "size_changed",
                    f"incomplete copy for {src.name}: destination has {actual_dst_size}, expected {src_size}",
                )
        except BaseException:
            with contextlib.suppress(OSError):
                dst.unlink(missing_ok=True)
            raise
        return actual_dst_size

    view = memoryview(buf)
    written_total = 0
    with src.open("rb", buffering=0) as sf:
        expected_size = os.fstat(sf.fileno()).st_size
        df = dst.open("xb", buffering=0)
        try:
            with df:
                while True:
                    if should_stop is not None and should_stop():
                        raise InterruptedError("Save as stopped because the app is quitting")
                    n = sf.readinto(buf)
                    if not n:
                        break
                    offset = 0
                    while offset < n:
                        w = df.write(view[offset:n])
                        if not w:
                            raise _CopyError("short_write", f"short write while copying {src.name}")
                        offset += w
                    written_total += n
                    if on_chunk is not None:
                        on_chunk(written_total)
                actual_dst_size = os.fstat(df.fileno()).st_size
                if written_total != expected_size or actual_dst_size != expected_size:
                    raise _CopyError(
                        "size_changed",
                        f"incomplete copy for {src.name}: wrote {written_total} bytes, "
                        f"destination has {actual_dst_size}, expected {expected_size}",
                    )
        except BaseException:
            with contextlib.suppress(OSError):
                dst.unlink(missing_ok=True)
            raise
    shutil.copystat(src, dst)
    return written_total


def _copy_project_tree(
    source: Path,
    target: Path,
    *,
    on_progress: Callable[[SaveAsProgress], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    chunk_size: int = COPY_CHUNK_BYTES,
    progress_interval: float = PROGRESS_MIN_INTERVAL,
    monotonic: Callable[[], float] = time.monotonic,
    chunked_min_bytes: int = CHUNKED_COPY_MIN_BYTES,
) -> None:
    """Copy a project tree from `source` to `target`, skipping `cache/` and reporting progress.

    Copies files above `chunked_min_bytes` in chunks so byte progress advances and `should_stop` is
    polled within large files as well as between files. Once `should_stop` answers True the copy ends
    with `InterruptedError` (keeping `source` untouched). Refuses to overwrite existing destination files.
    """
    dirs, files = _collect_copy_entries(source)
    total = len(files)
    total_bytes = sum(size for _, size in files)
    if on_progress is not None:
        on_progress(SaveAsProgress(done=0, total=total, copied_bytes=0, total_bytes=total_bytes))
    target.mkdir(parents=True, exist_ok=True)
    for rel_dir in dirs:
        (target / rel_dir).mkdir(parents=True, exist_ok=True)
    buf = bytearray(max(1, chunk_size))
    copied_bytes = 0
    last_emit = monotonic()
    for done, (rel_file, _size) in enumerate(files, start=1):
        if should_stop is not None and should_stop():
            log.info(
                "untitled.save_as: copy stopped after %d/%d file(s): the core is shutting down",
                done - 1,
                total,
            )
            raise InterruptedError("Save as stopped because the app is quitting")
        dst = target / rel_file
        dst.parent.mkdir(parents=True, exist_ok=True)
        done_before = done - 1
        base_copied = copied_bytes

        def on_chunk(file_bytes: int, *, _done: int = done_before, _base: int = base_copied) -> None:
            nonlocal last_emit
            if on_progress is None:
                return
            now = monotonic()
            if (now - last_emit) >= progress_interval:
                on_progress(
                    SaveAsProgress(
                        done=_done,
                        total=total,
                        copied_bytes=_base + file_bytes,
                        total_bytes=total_bytes,
                    )
                )
                last_emit = now

        try:
            written = _copy_file_chunked(
                source / rel_file,
                dst,
                buf=buf,
                on_chunk=on_chunk if on_progress is not None else None,
                should_stop=should_stop,
                chunked_min_bytes=chunked_min_bytes,
            )
        except InterruptedError:
            log.info(
                "untitled.save_as: copy stopped mid-file after %d/%d file(s): the core is shutting down",
                done_before,
                total,
            )
            raise
        copied_bytes += written
        if on_progress is not None:
            now = monotonic()
            if done == total or total <= 50 or (now - last_emit) >= progress_interval:
                on_progress(
                    SaveAsProgress(done=done, total=total, copied_bytes=copied_bytes, total_bytes=total_bytes)
                )
                last_emit = now


def save_as_journal_path() -> Path:
    """Path of the Save as recovery journal in app data (`<config>/save-as.json`)."""
    return config_dir() / SAVE_AS_JOURNAL_FILE


def write_save_as_journal(journal: SaveAsJournal) -> None:
    """Atomically persist `journal` to app data before staging or publishing a Save as copy."""
    path = save_as_journal_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": SAVE_AS_JOURNAL_VERSION,
        "source": str(journal.source),
        "target": str(journal.target),
        "staging": str(journal.staging) if journal.staging is not None else None,
        "state": journal.state,
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=".save-as.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        replace_file(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    log.debug(
        "untitled.save_as_journal: wrote state=%s (%s -> %s)",
        journal.state,
        journal.source.name,
        journal.target.name,
    )


def clear_save_as_journal() -> None:
    """Remove the Save as recovery journal once Save as finishes or cancels."""
    path = save_as_journal_path()
    try:
        path.unlink(missing_ok=True)
    except OSError as e:
        log.warning("untitled.save_as_journal: could not remove journal (%s)", logs.describe_error(e))
        logs.log_error_detail(log, e)


def read_save_as_journal() -> SaveAsJournal | None:
    """Read and validate the Save as recovery journal, or return `None` if absent or corrupt.

    Accepts both current v3 journals and normally-written v2 journals left on upgrade
    (`24257149`) so startup reconciles cleanly without deleting any folders.

    Raises:
        OSError: The journal is there but still cannot be read after a short wait; it is kept.
    """
    path = save_as_journal_path()
    try:
        raw = retry_refused(time.monotonic() + REPLACE_RETRY_SECONDS, path.read_bytes)
    except (FileNotFoundError, NotADirectoryError):
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("invalid save-as journal root")
        version = data.get("version")
        if version == SAVE_AS_JOURNAL_VERSION:
            valid_states = _V3_STATES
        elif version == _LEGACY_V2_JOURNAL_VERSION:
            valid_states = _V2_STATES
        else:
            raise ValueError("unsupported save-as journal version")
        source = data.get("source")
        target = data.get("target")
        staging_path = data.get("staging")
        state = data.get("state")
        if (
            not isinstance(source, str)
            or not source
            or not isinstance(target, str)
            or not target
            or (staging_path is not None and (not isinstance(staging_path, str) or not staging_path))
            or not isinstance(state, str)
            or state not in valid_states
        ):
            raise ValueError("invalid save-as journal fields")
        typed_state: SaveAsState = state  # type: ignore[assignment]
        return SaveAsJournal(
            source=Path(source),
            target=Path(target),
            staging=Path(staging_path) if staging_path is not None else None,
            state=typed_state,
        )
    except ValueError as e:  # UnicodeDecodeError and JSONDecodeError are ValueErrors
        log.warning("untitled.save_as_journal: discarding unreadable journal (%s)", type(e).__name__)
        logs.log_error_detail(log, e)
        clear_save_as_journal()
        return None


def _staging_path(target: Path) -> Path:
    """Claim a sibling staging path next to `target` so publication is an atomic rename.

    The folder is registered with `staging` before it is created, so Open and discovery refuse it
    even before anything is written into it.
    """
    for _ in range(16):
        candidate = target.parent / f".{target.name}{STAGING_PREFIX_TAG}{secrets.token_hex(6)}"
        staging.register(candidate)
        try:
            candidate.mkdir()
            return candidate
        except FileExistsError:
            staging.unregister(candidate)
        except BaseException:
            staging.unregister(candidate)
            raise
    raise OSError(f"could not create a unique staging folder next to {target}")


def _open_if_valid(folder: Path) -> store.OpenProject | None:
    """Open `folder` when `project.json` exists and validates cleanly, else return `None`.

    Any failure counts as not valid: a badly damaged file can fail outside the project's own errors
    (e.g. while an old format is migrated), and one such folder must not hide the others.
    """
    if not (folder / store.PROJECT_FILE).is_file():
        return None
    try:
        return store.open_project(folder)
    except Exception as e:
        log.debug("untitled: %s does not open (%s)", folder.name, logs.describe_error(e))
        return None


def _worked_on_since(source: Path, open_folder: Path | None) -> bool:
    """Whether the user may have gone on in `source` after the journal was written; True when that is unknown.

    Looks at the file only: a project that cannot be opened right now counts as well.
    """
    try:
        changed = (source / store.PROJECT_FILE).stat().st_mtime_ns
    except (FileNotFoundError, NotADirectoryError):
        return False  # the original is gone: nothing to reopen
    except OSError:
        return True
    if open_folder is not None and _safe_resolve(open_folder) == _safe_resolve(source):
        return True
    try:
        return changed > save_as_journal_path().stat().st_mtime_ns
    except OSError:
        return True


def reconcile_save_as(open_folder: Path | None = None) -> SaveAsRecovery | None:
    """Reconcile any in-progress Save as journal left behind by a crash.

    Never deletes `source`, `target`, or any leftover staging folder, and never rolls back a folder.
    If publication completed before the crash (`state == "publishing"`, staging renamed away, and
    `target` opens cleanly), marks `source` as saved and returns `completed=True` so startup opens
    `target` and adds it to Recent. Otherwise clears the journal and returns `completed=False` so
    startup reopens the untouched original `source`.

    A journal that could not be read at an earlier launch is reconciled late. The user may have
    gone on in `source` since; marked as saved, it would not be reopened and that work would seem gone. So a
    `source` that is open, or was changed after the journal was written, is not marked: `completed=False`.

    Args:
        open_folder: The project open now, if any (a Save as reconciles before it writes its own journal).

    Returns:
        `SaveAsRecovery` when a valid journal was reconciled, or `None` when no journal existed.

    Raises:
        OSError: The journal cannot be read right now; nothing was changed.
    """
    journal = read_save_as_journal()
    if journal is None:
        return None

    worked_on = _worked_on_since(journal.source, open_folder)  # first: opening an old format may save it
    source_valid = _open_if_valid(journal.source) is not None
    staging_exists = journal.staging is not None and journal.staging.exists()
    published = (
        journal.state == "committed"
        or (journal.state == "preparing" and not source_valid)
        or (journal.state == "publishing" and not staging_exists)
    )

    if published and not worked_on and _open_if_valid(journal.target) is not None:
        if journal.source.is_dir():
            try:
                mark_saved(journal.source, journal.target)
            except OSError as e:
                log.warning(
                    "untitled.reconcile_save_as: could not mark %s as saved (%s)",
                    journal.source.name,
                    logs.describe_error(e),
                )
                logs.log_error_detail(log, e)
        clear_save_as_journal()
        log.info(
            "untitled.reconcile_save_as: completed Save as %s -> %s (original kept and marked saved)",
            journal.source.name,
            journal.target.name,
        )
        return SaveAsRecovery(
            source=journal.source,
            target=journal.target,
            folder=journal.target,
            completed=True,
        )

    clear_save_as_journal()
    log.info(
        "untitled.reconcile_save_as: Save as %s -> %s not completed (state=%s, staging_exists=%s, "
        "source_changed=%s); keeping folders intact and reopening source",
        journal.source.name,
        journal.target.name,
        journal.state,
        staging_exists,
        worked_on,
    )
    return SaveAsRecovery(
        source=journal.source,
        target=journal.target,
        folder=journal.source if source_valid else None,
        completed=False,
    )


def _remove_owned_staging(
    staged_copy: Path, expected_identity: store.FolderIdentity | None
) -> tuple[bool, OSError | None]:
    """Remove only the exact staging folder created by this failed Save as call.

    Verifies the staging tag, refuses symlinks/junctions, confirms the folder's `(st_dev, st_ino)`
    still matches `expected_identity`, and deletes without following links or junctions outside.
    Returns `(True, None)` when removed or already absent, else `(False, error)`.
    """
    if not staged_copy.exists() and not staged_copy.is_symlink():
        return True, None
    if STAGING_PREFIX_TAG not in staged_copy.name:
        return False, OSError(f"refusing to remove non-staging folder: {staged_copy.name}")
    if _is_link_or_junction(staged_copy):
        return False, OSError(f"refusing to remove link or junction: {staged_copy.name}")
    if expected_identity is None or store.folder_identity(staged_copy) != expected_identity:
        return False, OSError(f"staging folder identity changed: {staged_copy.name}")
    try:
        _remove_tree_no_follow(staged_copy)
        return True, None
    except OSError as err:
        return False, err


def check_target(folder: Path, target: Path) -> Path:
    """Refuse a Save as `target` the project in `folder` cannot be copied to; changes nothing on disk.

    Save as also asks this before it cancels jobs, so a folder that cannot be used costs none.

    Returns:
        `target` resolved.

    Raises:
        ProjectError: If `target` is relative, on a network drive, inside `folder`, or not an empty folder.
    """
    if not target.is_absolute():
        raise ProjectError(f"the target folder must be an absolute path: {target}")
    _require_local_drive(target)
    if (target / store.PROJECT_FILE).exists():
        raise ProjectError(f"a project already exists in {target}")
    if target.exists():
        if not target.is_dir():
            raise ProjectError(f"not a folder: {target}")
        if any(target.iterdir()):
            raise ProjectError(f"folder is not empty: {target}")
    resolved = target.resolve()
    staging.check_not_reserved(target)
    staging.check_not_reserved(resolved)
    source = Path(folder).resolve()
    if resolved == source or resolved.is_relative_to(source):
        raise ProjectError("a project cannot be saved inside itself")
    return resolved


def move_or_copy(
    folder: Path,
    target: Path,
    *,
    on_progress: Callable[[SaveAsProgress], None] | None = None,
    transition: contextlib.AbstractContextManager[Any] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> SaveAsResult:
    """Copy the untitled project in `folder` to local-drive `target` without modifying `folder`.

    Stages the copy into a private sibling folder next to `target` (skipping `cache/`) and publishes
    it with an atomic rename so a crash mid-copy never leaves a partial project at `target`. Rejects
    UNC paths and mapped network drives. Never deletes or moves `folder`.

    Args:
        folder: Path to the untitled project folder being saved.
        target: Absolute destination folder on a local drive (missing or empty).
        on_progress: Optional callback receiving file and byte copy progress updates.
        transition: Optional context manager (the core's pin gate) held around the publish rename.
        should_stop: Optional predicate polled between copied files to abort cleanly on shutdown.

    Returns:
        `SaveAsResult` with `target` and `moved=False`.

    Raises:
        ProjectError: If `target` is invalid, on a network drive/UNC path, or copying/publishing fails.
    """
    gate: contextlib.AbstractContextManager[Any] = (
        transition if transition is not None else contextlib.nullcontext()
    )
    target = Path(target)
    resolved = check_target(folder, target)
    source = Path(folder).resolve()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        staged_copy = _staging_path(resolved)
    except OSError as e:
        log.warning(
            "untitled.save_as: could not prepare staging folder for %s -> %s (%s)",
            source.name,
            target.name,
            logs.describe_error(e),
        )
        logs.log_error_detail(log, e)
        raise ProjectError(f"could not save the project to {target}: {e}") from e

    staged_identity = store.folder_identity(staged_copy)
    removed_empty_target = False
    published = False
    step: Literal["journal", "copy", "publish"] = "journal"
    try:
        step = "journal"
        write_save_as_journal(
            SaveAsJournal(source=source, target=resolved, state="staging", staging=staged_copy)
        )
        step = "copy"
        _copy_project_tree(source, staged_copy, on_progress=on_progress, should_stop=should_stop)
        step = "journal"
        write_save_as_journal(
            SaveAsJournal(source=source, target=resolved, state="publishing", staging=staged_copy)
        )
        step = "publish"
        with gate:
            if target.exists():
                target.rmdir()  # fails cleanly if destination became non-empty
                removed_empty_target = True
            rename_folder(staged_copy, target)
            published = True
        staging.unregister(staged_copy)
    except OSError as e:
        if not published:
            if removed_empty_target:
                with contextlib.suppress(OSError):
                    target.mkdir()
            cleaned, cleanup_err = _remove_owned_staging(staged_copy, staged_identity)
            staging.unregister(staged_copy)
            clear_save_as_journal()
            detail = logs.describe_os_error(e, kind=_copy_failure_kind(e))
            if cleaned:
                log.warning(
                    "untitled.save_as: staged copy failed (%s, step=%s); removed partial staging "
                    "and kept original untitled intact",
                    detail,
                    step,
                )
                logs.log_error_detail(log, e)
                raise ProjectError(f"could not save the project to {target}: {e}") from e
            log.warning(
                "untitled.save_as: staged copy failed (%s, step=%s); leftover staging folder "
                "could not be removed (%s)",
                detail,
                step,
                logs.describe_error(cleanup_err) if cleanup_err is not None else "ownership check failed",
            )
            log.warning("untitled.save_as: leftover staging path: %s", staged_copy, extra={"raw": True})
            logs.log_error_detail(log, e)
            if cleanup_err is not None:
                logs.log_error_detail(log, cleanup_err)
            raise ProjectError(
                f"could not save the project to {target}: {e} "
                f"(leftover staging folder could not be removed: {staged_copy})"
            ) from e
        staging.unregister(staged_copy)
        log.warning(
            "untitled.save_as: post-publish error for %s -> %s (%s); saved copy kept intact",
            source.name,
            target.name,
            logs.describe_error(e),
        )
        logs.log_error_detail(log, e)
        raise ProjectError(f"could not save the project to {target}: {e}") from e
    log.info("untitled.save_as: published staged copy %s -> %s", source.name, target.name)
    return SaveAsResult(target=target, moved=False)


def save_as(
    folder: Path,
    target: Path,
    *,
    on_progress: Callable[[SaveAsProgress], None] | None = None,
) -> Path:
    """Copy the untitled project in `folder` to `target` and mark `folder` as saved."""
    result = move_or_copy(folder, target, on_progress=on_progress)
    mark_saved(Path(folder).resolve(), result.target)
    clear_save_as_journal()
    return result.target
