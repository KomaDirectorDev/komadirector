"""Private staging and quarantine folders (docs/design/project-opening-queue.md, storage ownership).

A project being created (Create, New) or copied by Save as is built in a private staging folder and
promoted to its public name only by the lifecycle operation that owns it. A discarded project is
first detached into a private quarantine folder by an identity-checked rename; only that quarantine
is ever deleted. Open, Recent and startup discovery never adopt either kind: their names carry a
staging tag (the internal staging namespace, which survives a crash), and while this process owns
them their canonical paths are registered before the first write.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import secrets
import shutil
import threading
from pathlib import Path

from .. import logs
from ..fileio import NEW_PROJECT_RENAME_SECONDS, REPLACE_RETRY_SECONDS, rename_folder
from .errors import ProjectError

log = logging.getLogger(__name__)

DISCARD_RENAME_SECONDS = REPLACE_RETRY_SECONDS
"""How long discarding an untitled folder retries a rename refused by Windows while a file closes."""

CREATING_TAG = ".komadirector-creating-"
"""In the name of a folder a new project (Create or New) is built in before it is promoted."""
SAVING_TAG = ".komadirector-saving-"
"""In the name of the folder a Save as copy is staged in (untitled.STAGING_PREFIX_TAG)."""
DISCARDING_TAG = ".komadirector-discarding-"
"""In the name of a quarantine folder that holds a discarded project until it is deleted."""
# Read-only exclusions. Discovery must never adopt or auto-discard an interrupted operation.
TAGS = (
    CREATING_TAG,
    SAVING_TAG,
    DISCARDING_TAG,
)
# Brand-neutral pattern for any hidden staging/quarantine folder: leading dot, a product-slug
# operation marker, and a random hex suffix (e.g. `.name.<slug>-creating-<hex>`), case-insensitive.
_HIDDEN_STAGING_RE = re.compile(
    r"^\..+\.[a-z0-9][a-z0-9_-]*-(?:creating|saving|discarding)-[0-9a-f]{6,}$",
    re.IGNORECASE | re.DOTALL,
)

_lock = threading.Lock()
_registered: set[Path] = set()


def _matching_staging_part(path: Path) -> str | None:
    for part in path.parts:
        if any(tag in part for tag in TAGS):
            return part
        if part.startswith(".") and _HIDDEN_STAGING_RE.match(part):
            return part
    return None


def _has_staging_part(path: Path) -> bool:
    return _matching_staging_part(path) is not None


def _canonical(path: Path) -> Path:
    try:
        return Path(path).resolve()
    except OSError:
        return Path(path).absolute()


def register(path: Path) -> None:
    """Exclude `path` (and everything under it) from Open and discovery; call before creating it."""
    with _lock:
        _registered.add(_canonical(path))


def unregister(path: Path) -> None:
    """End the exclusion of `path` (it was promoted or removed)."""
    with _lock:
        _registered.discard(_canonical(path))


def is_staging(folder: Path) -> bool:
    """Whether `folder` is, or lies inside, a staging or quarantine folder (never opened)."""
    folder = Path(folder)
    if _has_staging_part(folder):
        return True
    canonical = _canonical(folder)
    if _has_staging_part(canonical):
        return True
    with _lock:
        return any(canonical == r or canonical.is_relative_to(r) for r in _registered)


def check_not_reserved(folder: Path) -> None:
    """Refuse a Create or Save as target whose name or ancestor matches the reserved staging pattern.

    Never deletes or modifies any folder on disk.

    Raises:
        ProjectError: With a user-facing explanation when `folder` or an ancestor is reserved.
    """
    folder = Path(folder)
    if not is_staging(folder):
        return
    part = _matching_staging_part(folder) or _matching_staging_part(_canonical(folder)) or folder.name
    raise ProjectError(
        f"folder name {part!r} uses a reserved internal staging pattern (leading dot with operation "
        "and random suffix) and cannot be opened or used as a project folder; choose another name "
        "or rename the existing folder manually"
    )


def claim(parent: Path, name: str, tag: str = CREATING_TAG) -> Path:
    """Claim a new, empty private staging folder in `parent` for a project that will be called `name`.

    The path is registered before the folder is made, and made with an exclusive `mkdir`, so two
    operations never share one and nothing opens it meanwhile.
    """
    while True:
        path = Path(parent) / f".{name}{tag}{secrets.token_hex(4)}"
        register(path)
        try:
            path.mkdir()
        except FileExistsError:
            unregister(path)
            continue
        except BaseException:
            unregister(path)
            raise
        log.info("staging folder claimed for %s", name)
        return path


def release(path: Path) -> None:
    """Remove a staging folder this operation owns, after a refused or failed creation."""
    shutil.rmtree(path, ignore_errors=True)
    unregister(path)
    log.info("staging folder released")


def promote(path: Path, destination: Path) -> None:
    """Move the staged project at `path` to `destination` with a no-clobber claim, in the lifecycle slot.

    `destination` must be missing or an empty folder. An empty folder is claimed by removing it
    (`rmdir` refuses a folder that is not empty) and renaming the staged folder to its name; a rename
    never replaces a folder on Windows, and on POSIX a folder made there meanwhile makes it fail
    unless that folder is empty. When the claim fails, a removed empty folder is made again and the
    staged project stays private.
    """
    destination = Path(destination)
    removed = False
    if destination.exists():
        if not destination.is_dir():
            raise ProjectError(f"not a folder: {destination}")
        try:
            destination.rmdir()
        except OSError:
            raise ProjectError(f"folder is not empty: {destination}") from None
        removed = True
    try:
        rename_folder(path, destination, wait=NEW_PROJECT_RENAME_SECONDS)
    except OSError as e:
        if removed:
            with contextlib.suppress(OSError):
                destination.mkdir()
        raise ProjectError(f"could not create the project in {destination}: {e}") from e
    unregister(path)
    log.info("staged project promoted to %s", destination.name)


def quarantine(folder: Path, identity: tuple[int, int] | None, *, wait: float | None = None) -> Path | None:
    """Detach the discarded project `folder` into a private quarantine next to it.

    The folder must still be the one captured (`identity`, from when it was opened or created): a
    folder that took its name since is never touched. Retries a Windows `PermissionError` via
    `rename_folder` so a cancelled job or closing file handle can finish. Returns the
    quarantine path, which only `remove_quarantine` deletes; None when the folder is already gone.
    Raises `ProjectError` when it cannot be detached (a file still held open, another folder at
    that name): the folder stays for an explicit retry and nothing else is deleted.

    Args:
        folder: Project folder to detach.
        identity: Expected `(st_dev, st_ino)` captured when the project was opened, or `None`.
        wait: Optional retry budget in seconds (defaults to `DISCARD_RENAME_SECONDS`).

    Returns:
        Path of the quarantine folder to delete, or `None` when `folder` no longer exists.
    """
    folder = Path(folder)
    try:
        st = os.stat(folder)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise ProjectError(f"cannot discard {folder.name}: {e}") from e
    if identity is not None and (st.st_dev, st.st_ino) != identity:
        log.warning("discard refused: %s is no longer the project folder that was open", folder.name)
        raise ProjectError(f"{folder.name} is no longer the project that was open; it was not discarded")
    target = folder.parent / f".{folder.name}{DISCARDING_TAG}{secrets.token_hex(4)}"
    register(target)
    try:
        rename_folder(folder, target, wait=DISCARD_RENAME_SECONDS if wait is None else wait)
    except OSError as e:
        unregister(target)
        log.warning(
            "discard of %s failed: it could not be detached (%s)", folder.name, logs.describe_error(e)
        )
        raise ProjectError(f"cannot discard {folder.name}: {e}") from e
    try:
        moved = os.stat(target)
    except OSError as e:
        # Not known to be the captured folder: it goes back to its name, where the project still is open.
        log.warning(
            "discard of %s failed: the detached folder could not be read; putting it back", folder.name
        )
        try:
            rename_folder(target, folder)
        except OSError:
            log.error("%s could not be put back; it stays in %s", folder.name, target.name)
        else:
            unregister(target)
        raise ProjectError(f"cannot discard {folder.name}: {e}") from e
    if (moved.st_dev, moved.st_ino) != (st.st_dev, st.st_ino):  # pragma: no cover - a rename keeps it
        log.error("quarantine of %s holds another folder; left in place", folder.name)
        raise ProjectError(f"cannot discard {folder.name}: the folder changed while it was detached")
    log.info("project folder %s detached into quarantine", folder.name)
    return target


def remove_quarantine(path: Path) -> None:
    """Delete a quarantine folder made by `quarantine` (never anything else)."""
    if DISCARDING_TAG not in Path(path).name:
        raise ProjectError(f"not a quarantine folder: {path}")
    shutil.rmtree(path, ignore_errors=True)
    if not Path(path).exists():
        unregister(path)
        log.info("quarantined project folder removed")
    else:
        log.warning("quarantined project folder could not be removed completely; it stays ignored")
