"""Cut management (FR-1, FR-2): import, reorder, move, delete, duplicate.

Every operation validates the whole new project before it replaces the old one and saves it,
so a failed operation leaves both the project and project.json unchanged. Imported images are
copied into `cuts/`; the user's originals are never touched, and the project's copies are never
modified (deleted cuts keep their files until a cleanup step, FR-21).
"""

from __future__ import annotations

import contextlib
import logging
import re
import uuid
import zipfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from functools import partial
from pathlib import Path, PurePosixPath
from typing import IO

from PIL import Image

from .errors import ProjectError
from .history import CutStep, RemovedParts, SplitLink
from .model import Cut, Gap, Key, Page, Project, ProjectSettings, TimelineItem
from .store import OpenProject

SUPPORTED_SUFFIXES = {".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg", ".webp": "webp"}
MAX_IMAGE_BYTES = 512 * 1024 * 1024
"""Largest single image accepted from a zip (guards against zip bombs)."""
MAX_ZIP_FILES = 2000
"""Maximum number of images accepted from one zip archive."""
MAX_ZIP_TOTAL_BYTES = 2 * 1024 * 1024 * 1024
"""Maximum total uncompressed image bytes accepted from one zip archive."""
IMPORT_BATCH_FILES = 16
"""Number of images copied before committing a batch so cuts appear progressively."""
IMPORT_BATCH_BYTES = 8 * 1024 * 1024
"""Bytes copied before committing a batch so large images also appear progressively."""

OTHER_IMAGE_SUFFIXES = frozenset(
    {".psd", ".gif", ".bmp", ".tif", ".tiff", ".heic", ".heif", ".avif", ".jxl", ".svg", ".ico", ".tga"}
)
"""Image formats the import does not read: a skipped file of these is reported as an unsupported image,
not as "not an image"."""

CUT_SOFT_LIMIT = 500
"""Cuts per project above which the app warns after an import. A soft limit: adding cuts is
never refused; the warning suggests splitting the work into several projects. The number is to be
reviewed with the Phase 5 measurements of local AI generation in parallel and the macOS measurements
(`docs/plan.md` §3)."""


def over_soft_limit(count: int) -> bool:
    """True when a project with `count` cuts is above `CUT_SOFT_LIMIT`: 500 cuts are not, 501 are."""
    return count > CUT_SOFT_LIMIT


Filling = Mapping[tuple[str, str], Sequence[str]]
"""The gaps, each by its two ends, that an unfinished job makes something for, with the jobs' names."""

_ID_RE = re.compile(r"^c(\d+)$")
logger = logging.getLogger(__name__)

BLANK_CUT_ID = "c000"
"""Id of the blank cut a new project starts with; real cuts are numbered from c001."""
BLANK_CUT_SRC = "cuts/blank.png"
BLANK_CUT_NAME = "blank.png"


class CutError(ProjectError):
    """A cut operation was given bad input (unknown id, unsupported file, ...)."""


class CutJobError(CutError):
    """Cuts cannot be removed while an unfinished job makes something for a gap that would go (HTTP 409)."""


class ImportConflictError(ProjectError):
    """Another cut import is already running."""


# ------------------------------------------------------------------ helpers


def natural_key(name: str) -> list[int | str]:
    """Sort key so that "page2" comes before "page10"."""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def sniff_format(head: bytes) -> str | None:
    """Image format from its first bytes, or None if it is not a supported image."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    return None


def _is_hidden(name: str) -> bool:
    return any(
        (part.startswith(".") and part not in (".", "..")) or part == "__MACOSX"
        for part in PurePosixPath(name).parts
    )


def _next_ids(op: OpenProject, count: int) -> list[str]:
    """New cut ids after every id in use, including ids whose files remain after a delete."""
    names = [c.id for c in op.project.cuts]
    cuts_dir = op.resolve("cuts")
    if cuts_dir.is_dir():
        names += [p.stem for p in cuts_dir.iterdir()]
    numbers = [int(m.group(1)) for n in names if (m := _ID_RE.match(n))]
    start = max(numbers, default=0) + 1
    return [f"c{n:03d}" for n in range(start, start + count)]


def _commit(
    op: OpenProject,
    *,
    cuts: list[Cut],
    gaps: list[Gap],
    timeline: list[TimelineItem],
    keys: list[Key] | None = None,
    settings: ProjectSettings | None = None,
    pages: list[Page] | None = None,
) -> None:
    """Validate the new state as a whole, then replace and save; roll back if saving fails."""
    previous = op.project
    new = Project.model_validate(
        {
            **previous.model_dump(),
            "cuts": cuts,
            "gaps": gaps,
            "timeline": timeline,
            "keys": previous.keys if keys is None else keys,
            "settings": previous.settings if settings is None else settings,
            "pages": previous.pages if pages is None else pages,
        }
    )
    op.project = new
    try:
        op.save()
    except BaseException:
        op.project = previous
        raise


def _check_index(index: int | None, length: int) -> int:
    if index is None:
        return length
    if not 0 <= index <= length:
        raise CutError(f"index {index} out of range 0..{length}")
    return index


def _require_known(project: Project, ids: Iterable[str]) -> list[str]:
    ids = list(ids)
    known = {c.id for c in project.cuts}
    unknown = [i for i in ids if i not in known]
    if unknown:
        raise CutError(f"unknown cut ids: {unknown}")
    if len(set(ids)) != len(ids):
        raise CutError("cut ids repeat")
    return ids


# ------------------------------------------------------------------ blank cut


def add_blank_cut(op: OpenProject) -> Cut:
    """Give a new, empty project one blank cut: a white PNG the size of the project canvas.

    It is written into `cuts/` like an imported image, so it can be selected, replaced or deleted.
    While it is untouched (see `untouched_blank_cut`), the next import replaces it.
    """
    if op.project.cuts:
        raise CutError("the blank cut is only for a project without cuts")
    target = op.resolve(BLANK_CUT_SRC)
    target.parent.mkdir(parents=True, exist_ok=True)
    size = (op.project.settings.width, op.project.settings.height)
    Image.new("RGB", size, (255, 255, 255)).save(target, format="PNG", optimize=True)
    cut = Cut(id=BLANK_CUT_ID, src=BLANK_CUT_SRC, name=BLANK_CUT_NAME)
    try:
        _commit(op, cuts=[cut], gaps=list(op.project.gaps), timeline=list(op.project.timeline))
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    return cut


def untouched_blank_cut(project: Project) -> Cut | None:
    """The blank cut when it is still the project's only cut and nothing was done to it, else None.

    Placing it on the timeline does not count as touching it; preprocessing it, duplicating it or
    adding any other cut does.
    """
    if len(project.cuts) != 1:
        return None
    cut = project.cuts[0]
    if cut.id != BLANK_CUT_ID or cut.src != BLANK_CUT_SRC or cut.derived is not None or cut.preprocess:
        return None
    if project.gaps or any(s.cut_id == cut.id for page in project.pages for s in page.splits):
        return None
    return cut


# ------------------------------------------------------------------ import


@dataclass(frozen=True)
class _Source:
    """One image to import: a display name and a way to open its bytes."""

    name: str
    open: Callable[[], IO[bytes]]


@dataclass(frozen=True)
class Skipped:
    """A file an import left out, and why."""

    name: str
    reason: str


@dataclass(frozen=True)
class Imported:
    """What an import did: the new cuts, the files it left out, and the blank cut it replaced."""

    cuts: list[Cut]
    skipped: list[Skipped]
    replaced_blank: bool


@dataclass(frozen=True)
class ImportProgress:
    """Progress of a batched cut import."""

    done: int
    total: int
    imported: int
    skipped: int


@dataclass(frozen=True)
class _StagedCut:
    temp_path: Path
    suffix: str
    name: str


class _Skip(Exception):
    """One source cannot be imported; the others still can."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _unsupported_reason(name: str) -> str:
    suffix = PurePosixPath(name).suffix.lower()
    return "unsupported image format" if suffix in OTHER_IMAGE_SUFFIXES else "not an image"


def _copy_one(
    op: OpenProject, cut_id: str, source: _Source, written: list[Path], budget: int | None
) -> tuple[Cut, int]:
    """Copy one source to `cuts/<cut_id>.<ext>`: the new cut and the bytes copied.

    Raises `_Skip` for a source that is not a supported image or is too large (leaving no file behind),
    and `CutError` when the copy would exceed `budget` (the bytes left of an archive's total limit).
    """
    with source.open() as f:
        head = f.read(16)
        fmt = sniff_format(head)
        if fmt is None:
            if PurePosixPath(source.name).suffix.lower() in SUPPORTED_SUFFIXES:
                raise _Skip("not a png, jpeg or webp image")
            raise _Skip(_unsupported_reason(source.name))
        suffix = ".jpg" if fmt == "jpeg" else f".{fmt}"
        rel = f"cuts/{cut_id}{suffix}"
        target = op.resolve(rel)
        if target.exists():
            raise CutError(f"{rel} already exists in the project folder")
        target.parent.mkdir(parents=True, exist_ok=True)
        written.append(target)
        copied = 0
        with target.open("wb") as out:
            chunk = head
            while chunk:
                copied += len(chunk)
                if budget is not None and copied > budget:
                    raise CutError(f"archive exceeds total limit of {MAX_ZIP_TOTAL_BYTES} bytes")
                if copied > MAX_IMAGE_BYTES:
                    break
                out.write(chunk)
                chunk = f.read(1024 * 1024)
        if copied > MAX_IMAGE_BYTES:
            target.unlink(missing_ok=True)
            written.remove(target)
            raise _Skip(f"larger than {MAX_IMAGE_BYTES} bytes")
    return Cut(id=cut_id, src=rel, name=PurePosixPath(source.name).name), copied


def _copy_sources(
    op: OpenProject,
    ids: Sequence[str],
    sources: Sequence[_Source],
    *,
    max_total_bytes: int | None = None,
    written: list[Path],
    skipped: list[Skipped] | None = None,
) -> list[Cut]:
    """Copy `sources` to `cuts/<id>.<ext>` and return the new cuts (not yet in the project).

    Every file written is appended to `written`, so the caller can remove them if a later step
    (validation, saving) fails. With `skipped`, a source that is not a supported image or is too large
    is left out and listed there, and the next source takes its id; without it, such a source
    fails the whole copy. Going over `max_total_bytes` always fails.
    """
    new_cuts: list[Cut] = []
    total_copied = 0
    for source in sources:
        budget = None if max_total_bytes is None else max_total_bytes - total_copied
        try:
            cut, copied = _copy_one(op, ids[len(new_cuts)], source, written, budget)
        except _Skip as e:
            if skipped is None:
                raise CutError(f"{source.name}: {e.reason}") from None
            skipped.append(Skipped(source.name, e.reason))
            continue
        total_copied += copied
        new_cuts.append(cut)
    return new_cuts


def _nothing_readable(skipped: Sequence[Skipped]) -> CutError:
    listed = "; ".join(f"{s.name} ({s.reason})" for s in skipped[:5])
    more = f" and {len(skipped) - 5} more" if len(skipped) > 5 else ""
    return CutError(f"nothing to import: no readable png, jpeg or webp image ({listed}{more})")


def _import(
    op: OpenProject,
    sources: Sequence[_Source],
    index: int | None,
    *,
    skipped: list[Skipped],
    max_total_bytes: int | None = None,
) -> Imported:
    """Import the readable `sources`; those that are not are added to `skipped`.

    Fails, changing nothing, when no source is readable.
    """
    if not sources:
        if skipped:
            raise _nothing_readable(skipped)
        raise CutError("nothing to import: no supported images (png, jpeg, webp)")
    at = _check_index(index, len(op.project.cuts))
    blank = untouched_blank_cut(op.project)
    ids = _next_ids(op, len(sources))
    written: list[Path] = []
    try:
        new_cuts = _copy_sources(
            op, ids, sources, max_total_bytes=max_total_bytes, written=written, skipped=skipped
        )
        if not new_cuts:
            raise _nothing_readable(skipped)
        if blank is not None:  # the imported images replace the untouched blank cut
            cuts = new_cuts
            timeline = [t for t in op.project.timeline if t.ref != blank.id]
        else:
            cuts = list(op.project.cuts)
            cuts[at:at] = new_cuts
            timeline = list(op.project.timeline)
        _commit(op, cuts=cuts, gaps=list(op.project.gaps), timeline=timeline)
    except BaseException:
        for path in written:
            path.unlink(missing_ok=True)
        raise
    return Imported(cuts=new_cuts, skipped=list(skipped), replaced_blank=blank is not None)


def _file_opener(path: Path) -> Callable[[], IO[bytes]]:
    def opener() -> IO[bytes]:
        if not path.is_file():
            raise _Skip("not a file" if path.exists() else "not found")
        return path.open("rb")

    return opener


def import_files(op: OpenProject, paths: Sequence[Path], index: int | None = None) -> Imported:
    """Import image files in the given order, inserting them at `index` (default: the end).

    A path that is not a file, or not a supported image, is skipped and reported.
    """
    sources = [_Source(p.name or str(p), _file_opener(p)) for p in map(Path, paths)]
    return _import(op, sources, index, skipped=[])


def folder_images(folder: Path) -> list[Path]:
    """The supported images directly in `folder`, in natural name order (what `import_folder` imports)."""
    folder = Path(folder)
    if not folder.is_dir():
        raise CutError(f"not a folder: {folder}")
    return sorted(
        (
            p
            for p in folder.iterdir()
            if p.is_file() and p.suffix.lower() in SUPPORTED_SUFFIXES and not _is_hidden(p.name)
        ),
        key=lambda p: natural_key(p.name),
    )


def folder_others(folder: Path) -> list[Skipped]:
    """The visible files directly in `folder` that `import_folder` leaves out, natural order."""
    return [
        Skipped(p.name, _unsupported_reason(p.name))
        for p in sorted(Path(folder).iterdir(), key=lambda p: natural_key(p.name))
        if p.is_file() and p.suffix.lower() not in SUPPORTED_SUFFIXES and not _is_hidden(p.name)
    ]


def import_folder(op: OpenProject, folder: Path, index: int | None = None) -> Imported:
    """Import the supported images directly in `folder`, in natural name order.

    Other visible files are reported as skipped; hidden files and subfolders are not.
    """
    images = folder_images(folder)
    skipped = folder_others(folder)
    return _import(op, [_Source(p.name, _file_opener(p)) for p in images], index, skipped=skipped)


def _open_zip(archive: Path) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(archive)
    except (zipfile.BadZipFile, OSError) as e:
        raise CutError(f"cannot read zip {archive}: {e}") from e


def _zip_images(zf: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    return sorted(
        (
            i
            for i in zf.infolist()
            if not i.is_dir()
            and PurePosixPath(i.filename).suffix.lower() in SUPPORTED_SUFFIXES
            and not _is_hidden(i.filename)
        ),
        key=lambda i: natural_key(i.filename),
    )


def zip_images(archive: Path) -> list[str]:
    """The paths inside a zip of the images `import_zip` imports, in its order."""
    with _open_zip(archive) as zf:
        return [i.filename for i in _zip_images(zf)]


def _zip_others(zf: zipfile.ZipFile) -> list[Skipped]:
    return [
        Skipped(i.filename, _unsupported_reason(i.filename))
        for i in sorted(zf.infolist(), key=lambda i: natural_key(i.filename))
        if not i.is_dir()
        and PurePosixPath(i.filename).suffix.lower() not in SUPPORTED_SUFFIXES
        and not _is_hidden(i.filename)
    ]


def import_zip(op: OpenProject, archive: Path, index: int | None = None) -> Imported:
    """Import the supported images in a zip, in natural order of their paths inside the zip.

    Other visible entries, and images larger than `MAX_IMAGE_BYTES`, are reported as skipped.
    Entry paths are never used as file paths, so a malicious zip cannot write outside `cuts/`.
    """
    with _open_zip(archive) as zf:
        infos = _zip_images(zf)
        if len(infos) > MAX_ZIP_FILES:
            raise CutError(f"zip contains {len(infos)} images (limit {MAX_ZIP_FILES})")
        skipped = _zip_others(zf)
        total_bytes = 0
        readable: list[zipfile.ZipInfo] = []
        for i in infos:
            if i.file_size > MAX_IMAGE_BYTES:
                skipped.append(Skipped(i.filename, f"larger than {MAX_IMAGE_BYTES} bytes"))
                continue
            total_bytes += i.file_size
            if total_bytes > MAX_ZIP_TOTAL_BYTES:
                raise CutError(f"archive exceeds total limit of {MAX_ZIP_TOTAL_BYTES} bytes")
            readable.append(i)
        sources = [_Source(i.filename, partial(zf.open, i)) for i in readable]
        return _import(op, sources, index, skipped=skipped, max_total_bytes=MAX_ZIP_TOTAL_BYTES)


def _stage_one(
    cuts_dir: Path,
    temp_name: str,
    source: _Source,
    staged_paths: list[Path],
    budget: int | None,
) -> tuple[_StagedCut, int]:
    """Copy one source to a temporary file inside `cuts_dir` without holding the project lock."""
    with source.open() as f:
        head = f.read(16)
        fmt = sniff_format(head)
        if fmt is None:
            if PurePosixPath(source.name).suffix.lower() in SUPPORTED_SUFFIXES:
                raise _Skip("not a png, jpeg or webp image")
            raise _Skip(_unsupported_reason(source.name))
        suffix = ".jpg" if fmt == "jpeg" else f".{fmt}"
        cuts_dir.mkdir(parents=True, exist_ok=True)
        temp_path = cuts_dir / temp_name
        staged_paths.append(temp_path)
        copied = 0
        with temp_path.open("wb") as out:
            chunk = head
            while chunk:
                copied += len(chunk)
                if budget is not None and copied > budget:
                    raise CutError(f"archive exceeds total limit of {MAX_ZIP_TOTAL_BYTES} bytes")
                if copied > MAX_IMAGE_BYTES:
                    break
                out.write(chunk)
                chunk = f.read(1024 * 1024)
        if copied > MAX_IMAGE_BYTES:
            temp_path.unlink(missing_ok=True)
            staged_paths.remove(temp_path)
            raise _Skip(f"larger than {MAX_IMAGE_BYTES} bytes")
    return _StagedCut(temp_path=temp_path, suffix=suffix, name=PurePosixPath(source.name).name), copied


def _commit_staged_batch(
    op: OpenProject,
    staged: Sequence[_StagedCut],
    insert_at: int | None,
    *,
    allow_replace_blank: bool,
) -> tuple[list[Cut], bool, int | None]:
    """Move a staged batch into `cuts/` and commit it under the project lock."""
    if not staged:
        return [], False, insert_at
    blank = untouched_blank_cut(op.project) if allow_replace_blank else None
    ids = _next_ids(op, len(staged))
    renamed: list[Path] = []
    batch_cuts: list[Cut] = []
    try:
        for cut_id, item in zip(ids, staged, strict=True):
            rel = f"cuts/{cut_id}{item.suffix}"
            target = op.resolve(rel)
            if target.exists():
                raise CutError(f"{rel} already exists in the project folder")
            item.temp_path.replace(target)
            renamed.append(target)
            batch_cuts.append(Cut(id=cut_id, src=rel, name=item.name))
        if blank is not None:
            cuts = list(batch_cuts)
            timeline = [t for t in op.project.timeline if t.ref != blank.id]
            next_index = len(batch_cuts) if insert_at is not None else None
        else:
            cuts = list(op.project.cuts)
            at = len(cuts) if insert_at is None else min(insert_at, len(cuts))
            cuts[at:at] = batch_cuts
            timeline = list(op.project.timeline)
            next_index = None if insert_at is None else at + len(batch_cuts)
        _commit(op, cuts=cuts, gaps=list(op.project.gaps), timeline=timeline)
    except BaseException:
        for target in renamed:
            target.unlink(missing_ok=True)
        raise
    return batch_cuts, blank is not None, next_index


def import_batched(
    open_project: Callable[[], AbstractContextManager[OpenProject]],
    *,
    files: Sequence[Path] | None = None,
    folder: Path | None = None,
    zip_path: Path | None = None,
    index: int | None = None,
    batch_files: int = IMPORT_BATCH_FILES,
    batch_bytes: int = IMPORT_BATCH_BYTES,
    on_batch: Callable[[ImportProgress, int], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> Imported:
    """Import images outside the project lock in batches, committing as cuts arrive.

    `open_project` yields the locked `OpenProject` for the brief initial check and each batch commit.
    `on_batch(progress, committed_count)` is called outside the lock at start (`committed_count=0`)
    and after each batch commits (or periodically while skipping). `should_stop` is polled before
    each file: once it answers True (the app is quitting) the files staged so far are committed as
    the last batch and the rest are not read.
    """
    with open_project() as op:
        cuts_dir = op.resolve("cuts")
        initial_cut_count = len(op.project.cuts)

    with contextlib.ExitStack() as stack:
        if files is not None:
            source_kind = "files"
            sources = [_Source(p.name or str(p), _file_opener(p)) for p in map(Path, files)]
            skipped: list[Skipped] = []
            max_total_bytes: int | None = None
        elif folder is not None:
            source_kind = "folder"
            images = folder_images(folder)
            skipped = folder_others(folder)
            sources = [_Source(p.name, _file_opener(p)) for p in images]
            max_total_bytes = None
        else:
            source_kind = "zip"
            if zip_path is None:
                raise CutError("give exactly one of files, folder, zip")
            zf = stack.enter_context(_open_zip(zip_path))
            infos = _zip_images(zf)
            if len(infos) > MAX_ZIP_FILES:
                raise CutError(f"zip contains {len(infos)} images (limit {MAX_ZIP_FILES})")
            skipped = _zip_others(zf)
            total_bytes = 0
            readable: list[zipfile.ZipInfo] = []
            for i in infos:
                if i.file_size > MAX_IMAGE_BYTES:
                    skipped.append(Skipped(i.filename, f"larger than {MAX_IMAGE_BYTES} bytes"))
                    continue
                total_bytes += i.file_size
                if total_bytes > MAX_ZIP_TOTAL_BYTES:
                    raise CutError(f"archive exceeds total limit of {MAX_ZIP_TOTAL_BYTES} bytes")
                readable.append(i)
            sources = [_Source(i.filename, partial(zf.open, i)) for i in readable]
            max_total_bytes = MAX_ZIP_TOTAL_BYTES

        if not sources:
            if skipped:
                raise _nothing_readable(skipped)
            raise CutError("nothing to import: no supported images (png, jpeg, webp)")
        _check_index(index, initial_cut_count)

        total = len(sources)
        logger.info("cut import started: source=%s total=%d index=%s", source_kind, total, index)

        token = uuid.uuid4().hex[:12]
        all_cuts: list[Cut] = []
        replaced_blank = False
        insert_at = index
        total_copied = 0
        processed = 0
        staged: list[_StagedCut] = []
        staged_paths: list[Path] = []
        batch_copied = 0
        seq = 0

        def flush_batch() -> None:
            nonlocal replaced_blank, insert_at, batch_copied
            if not staged:
                return
            try:
                with open_project() as op:
                    batch_cuts, did_replace, insert_at = _commit_staged_batch(
                        op,
                        staged,
                        insert_at,
                        allow_replace_blank=not all_cuts,
                    )
                all_cuts.extend(batch_cuts)
                replaced_blank = replaced_blank or did_replace
                staged.clear()
                staged_paths.clear()
                batch_copied = 0
            except BaseException:
                for path in staged_paths:
                    path.unlink(missing_ok=True)
                staged.clear()
                staged_paths.clear()
                raise
            logger.debug(
                "cut import batch committed: done=%d/%d imported=%d skipped=%d",
                processed,
                total,
                len(all_cuts),
                len(skipped),
            )
            if on_batch is not None:
                on_batch(
                    ImportProgress(done=processed, total=total, imported=len(all_cuts), skipped=len(skipped)),
                    len(batch_cuts),
                )

        stopped = False
        try:
            for source in sources:
                if should_stop is not None and should_stop():
                    stopped = True
                    logger.info("cut import stopped after %d/%d: the core is shutting down", processed, total)
                    break
                budget = None if max_total_bytes is None else max_total_bytes - total_copied
                try:
                    item, copied = _stage_one(
                        cuts_dir, f".importing-{token}-{seq}.tmp", source, staged_paths, budget
                    )
                    seq += 1
                except _Skip as e:
                    skipped.append(Skipped(source.name, e.reason))
                    processed += 1
                    if on_batch is not None and processed % batch_files == 0:
                        on_batch(
                            ImportProgress(
                                done=processed, total=total, imported=len(all_cuts), skipped=len(skipped)
                            ),
                            0,
                        )
                    continue
                total_copied += copied
                batch_copied += copied
                staged.append(item)
                processed += 1
                if len(staged) >= batch_files or batch_copied >= batch_bytes:
                    flush_batch()
            flush_batch()
        except BaseException as exc:
            logger.warning("cut import failed after %d/%d: %s", processed, total, type(exc).__name__)
            for path in staged_paths:
                path.unlink(missing_ok=True)
            raise

        if not all_cuts:
            if stopped:
                raise CutError("the import stopped because the app is quitting; nothing was imported")
            logger.warning("cut import produced no readable cuts: skipped=%d", len(skipped))
            raise _nothing_readable(skipped)
        logger.info(
            "cut import finished: imported=%d skipped=%d replaced_blank=%s",
            len(all_cuts),
            len(skipped),
            replaced_blank,
        )
        return Imported(cuts=all_cuts, skipped=list(skipped), replaced_blank=replaced_blank)


def undo_import(op: OpenProject, ids: Sequence[str], *, restore_blank: bool) -> None:
    """Take back an import: remove its cuts and, when it replaced the blank cut, bring that back.

    Meant only for the project as the import left it (the API checks the revision): the cuts' gaps,
    timeline items and splits are removed as `delete` removes them, and their files stay on disk.
    With `restore_blank`, the import must have been the project's only cuts.
    """
    ids = _require_known(op.project, ids)
    if not restore_blank:
        remove_cuts(op, ids)
        return
    if len(ids) != len(op.project.cuts):
        raise CutError("the blank cut can only come back when the import's cuts are the project's only cuts")
    target = op.resolve(BLANK_CUT_SRC)
    if not target.is_file():
        target.parent.mkdir(parents=True, exist_ok=True)
        size = (op.project.settings.width, op.project.settings.height)
        Image.new("RGB", size, (255, 255, 255)).save(target, format="PNG", optimize=True)
    gone = set(ids)
    _commit(
        op,
        cuts=[Cut(id=BLANK_CUT_ID, src=BLANK_CUT_SRC, name=BLANK_CUT_NAME)],
        gaps=[g for g in op.project.gaps if g.after not in gone and g.before not in gone],
        timeline=[t for t in op.project.timeline if t.ref not in gone],
    )


# ------------------------------------------------------------------ order


def reorder(op: OpenProject, order: Sequence[str]) -> None:
    """Set the full cut order, a step that Undo takes back. `order` must contain every cut id exactly once."""
    order = _require_known(op.project, order)
    if len(order) != len(op.project.cuts):
        raise CutError("the new order must list every cut exactly once")
    by_id = {c.id: c for c in op.project.cuts}
    _commit(
        op,
        cuts=[by_id[i] for i in order],
        gaps=list(op.project.gaps),
        timeline=list(op.project.timeline),
    )
    if tuple(by_id) != tuple(order):
        op.history = op.history.done(CutStep("order", tuple(by_id), tuple(order)))


def move(op: OpenProject, ids: Sequence[str], index: int) -> None:
    """Move cuts (keeping their relative order) so they start at `index`.

    `index` is a position in the list *before* the move, as a drag-and-drop drop line gives it:
    0 puts them first, len(cuts) puts them last.
    """
    ids = _require_known(op.project, ids)
    cuts = op.project.cuts
    index = _check_index(index, len(cuts))
    moving = set(ids)
    picked = [c for c in cuts if c.id in moving]
    before = [c for c in cuts[:index] if c.id not in moving]
    after = [c for c in cuts[index:] if c.id not in moving]
    reorder(op, [c.id for c in before + picked + after])


# ------------------------------------------------------------------ delete, duplicate


def delete(op: OpenProject, ids: Sequence[str], filling: Filling | None = None) -> None:
    """Remove cuts from the project, with their gaps and timeline items; a step that Undo takes back.

    Image files stay on disk (they may be shared by duplicates or referenced by run records, and an
    undo needs them); candidate cleanup (`project/cleanup.py`) removes only unchosen outputs under
    `gaps/` and `runs/` that no step of Undo needs, so deleted cut files remain in `cuts/`.

    Args:
        op: Open project.
        ids: The cuts to remove.
        filling: The gaps, each by its two ends, that an unfinished job makes something for, with the
            jobs' names for the user.

    Raises:
        CutJobError: A gap in `filling` would go. Nothing was removed.
    """
    step = remove_cuts(op, ids, filling)
    if step.before != step.after:
        op.history = op.history.done(step)


def remove_cuts(op: OpenProject, ids: Sequence[str], filling: Filling | None = None) -> CutStep:
    """Remove cuts as `delete` does, without a step in the history: returns the step for the caller."""
    ids = _require_known(op.project, ids)
    project = op.project
    gone = set(ids)
    gaps = [(i, g) for i, g in enumerate(project.gaps) if g.after in gone or g.before in gone]
    removed_tree = [inner for _, root in gaps for inner in Project.gaps_within(root)]
    removed_gap_ids = {g.id for g in removed_tree}
    keys = [(i, key) for i, key in enumerate(project.keys) if key.parent_gap_id in removed_gap_ids]
    removed_keys = {key.id for _, key in keys}
    jobs = [
        name
        for ends, names in (filling or {}).items()
        if any(end in gone or end in removed_keys for end in ends)
        for name in names
    ]
    if jobs:
        logger.info("cut removal refused: %d unfinished job(s) for a gap it removes", len(jobs))
        more = f" and {len(jobs) - 1} more" if len(jobs) > 1 else ""
        raise CutJobError(
            f"The job {jobs[0]}{more} has not finished, and its result would be lost with the cuts. "
            "Wait for it, or cancel it in Jobs. Nothing was removed."
        )
    dropped_outputs = {
        path for g in removed_tree for path in [*g.chosen, *(o for r in g.runs for o in r.outputs)]
    } | {key.source for _, key in keys}
    dropped_refs = gone | removed_keys | dropped_outputs
    timeline = [(i, item) for i, item in enumerate(project.timeline) if item.ref in dropped_refs]
    timeline_left = [item for item in project.timeline if item.ref not in dropped_refs]
    gap_places = {i for i, _ in gaps}
    pages = [
        page.model_copy(
            update={
                "splits": [
                    s.model_copy(update={"cut_id": None}) if s.cut_id in gone else s for s in page.splits
                ]
            }
        )
        for page in project.pages
    ]
    pairs = {(g.after, g.before) for g in removed_tree}
    parts = RemovedParts(
        cuts=tuple(c for c in project.cuts if c.id in gone),
        gaps=tuple(gaps),
        keys=tuple(keys),
        timeline=tuple(timeline),
        timeline_left=tuple(item.ref for item in timeline_left),
        splits=tuple(
            SplitLink(page.id, i, s)
            for page in project.pages
            for i, s in enumerate(page.splits)
            if s.cut_id in gone
        ),
        prompt_writes={k: write for k, write in op.prompt_writes.items() if k[:2] in pairs},
    )
    _commit(
        op,
        cuts=[c for c in project.cuts if c.id not in gone],
        gaps=[g for i, g in enumerate(project.gaps) if i not in gap_places],
        timeline=timeline_left,
        keys=[key for key in project.keys if key.id not in removed_keys],
        pages=pages,
    )
    return CutStep("remove", tuple(c.id for c in project.cuts), tuple(c.id for c in op.project.cuts), parts)


def duplicate(op: OpenProject, ids: Sequence[str]) -> list[Cut]:
    """Duplicate cuts; each copy is inserted right after its original and shares its files."""
    ids = _require_known(op.project, ids)
    new_ids = iter(_next_ids(op, len(ids)))
    wanted = set(ids)
    cuts: list[Cut] = []
    copies: list[Cut] = []
    for c in op.project.cuts:
        cuts.append(c)
        if c.id in wanted:
            copy = c.model_copy(deep=True, update={"id": next(new_ids)})
            cuts.append(copy)
            copies.append(copy)
    _commit(op, cuts=cuts, gaps=list(op.project.gaps), timeline=list(op.project.timeline))
    return copies


__all__ = [
    "BLANK_CUT_ID",
    "BLANK_CUT_SRC",
    "IMPORT_BATCH_BYTES",
    "IMPORT_BATCH_FILES",
    "MAX_IMAGE_BYTES",
    "MAX_ZIP_FILES",
    "MAX_ZIP_TOTAL_BYTES",
    "SUPPORTED_SUFFIXES",
    "CutError",
    "CutJobError",
    "ImportConflictError",
    "ImportProgress",
    "Imported",
    "Skipped",
    "add_blank_cut",
    "delete",
    "duplicate",
    "folder_images",
    "folder_others",
    "import_batched",
    "import_files",
    "import_folder",
    "import_zip",
    "move",
    "natural_key",
    "remove_cuts",
    "reorder",
    "sniff_format",
    "undo_import",
    "untouched_blank_cut",
    "zip_images",
]
