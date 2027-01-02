"""Plan and remove unchosen candidate files while retaining run provenance."""

from __future__ import annotations

import stat
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ..jobs import JobState
from ..plugins import Role
from ..runs import RunRecord
from .errors import ProjectError
from .model import Gap, check_relative
from .store import OpenProject


class CleanupConflict(ProjectError):
    """The proposed cleanup can no longer be applied."""


@dataclass(frozen=True)
class CandidateFile:
    path: Path
    size: int
    signature: tuple[int, int, int, int]


def _candidate_file(root: Path, rel: str) -> CandidateFile | None:
    parts = PurePosixPath(rel).parts
    if not parts or not (
        (parts[0] == "gaps" and len(parts) >= 2)
        or (parts[0] == "runs" and len(parts) >= 3 and parts[1].lower() != "assistant")
    ):
        return None
    path = root
    try:
        for part in parts:
            # Windows alternate streams and names that Win32 silently normalizes are unsafe targets.
            if ":" in part or part.endswith((" ", ".")):
                return None
            path /= part
            entry = path.lstat()
            if stat.S_ISLNK(entry.st_mode) or (
                getattr(entry, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                return None
        resolved = path.resolve(strict=True)
    except OSError:
        return None
    if not stat.S_ISREG(entry.st_mode) or not resolved.is_relative_to(root):
        return None
    return CandidateFile(
        resolved, entry.st_size, (entry.st_dev, entry.st_ino, entry.st_mtime_ns, entry.st_ctime_ns)
    )


def _reference(root: Path, rel: str) -> Path | None:
    try:
        check_relative(rel)
        target = (root / rel).resolve()
    except (ValueError, OSError, RuntimeError):
        return None
    return target if target.is_relative_to(root) else None


def plan(op: OpenProject, records: Iterable[RunRecord], keep: Iterable[str]) -> dict[str, CandidateFile]:
    """Include staged outputs and orphaned final generation/motion outputs with a run record."""
    root = op.folder.resolve()
    project = op.project
    gaps = project.all_gaps()
    protected = {*keep, *(path for gap in gaps for path in gap.chosen)}
    protected.update(gap.clip.path for gap in gaps if gap.clip is not None)
    protected.update(
        gap.clip.upscaled.path for gap in gaps if gap.clip is not None and gap.clip.upscaled is not None
    )
    protected.update(key.source for key in project.keys if key.kind == "output")
    protected.update(item.ref for item in project.timeline)
    protected.update(op.history.files())  # an Undo of removed cuts brings them back
    for cut in project.cuts:
        protected.add(cut.src)
        if cut.derived is not None:
            protected.add(cut.derived)

    outputs = {path for gap in gaps for run in gap.runs for path in run.outputs}
    for run in records:
        protected.update(run.input_hashes)
        if (
            run.state is JobState.SUCCEEDED
            and run.stage == "final"
            and run.role in (Role.GENERATE, Role.MOTION)
        ):
            # A cached run does not own its outputs. The originating run supplies their provenance.
            outputs.update(path for path in run.outputs if PurePosixPath(path).parts[:2] == ("runs", run.id))
        else:
            protected.update(run.outputs)

    protected_paths = {_reference(root, rel) for rel in protected}
    candidates: dict[str, CandidateFile] = {}
    seen: set[Path] = set()
    for rel in sorted(outputs):
        file = _candidate_file(root, rel)
        if file is not None and file.path not in protected_paths and file.path not in seen:
            candidates[file.path.relative_to(root).as_posix()] = file
            seen.add(file.path)
    return candidates


def remove(op: OpenProject, candidates: dict[str, CandidateFile]) -> tuple[list[str], list[str]]:
    """Save without the candidate references before deleting. A failed save leaves every file intact."""
    root = op.folder.resolve()
    targets = {file.path for file in candidates.values()}

    def prune(gap: Gap) -> Gap:
        runs = []
        for run in gap.runs:
            outputs = [path for path in run.outputs if _reference(root, path) not in targets]
            runs.append(run.model_copy(update={"outputs": outputs}))
        return gap.model_copy(update={"runs": runs, "children": [prune(child) for child in gap.children]})

    updated = op.project.model_copy(update={"gaps": [prune(gap) for gap in op.project.gaps]})
    if updated != op.project:
        op.replace(updated)

    removed: list[str] = []
    failed: list[str] = []
    for rel, file in candidates.items():
        try:
            if _candidate_file(root, rel) != file:
                failed.append(rel)
                continue
            file.path.unlink()
        except OSError:
            failed.append(rel)
        else:
            removed.append(rel)
    return removed, failed
