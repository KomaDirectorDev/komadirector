"""Per-cut preprocessing pipeline management (FR-11).

Each cut may hold an ordered list of preprocessing steps (`Cut.preprocess`). Originals under
`cuts/` are never modified; step outputs are copied atomically into `derived/` and the latest
completed output is recorded on `Cut.derived`.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..fileio import replace_file
from .cuts import CutError, _commit
from .gaps import clear_computed_classes
from .model import Cut, Gap, PreprocessStep
from .store import OpenProject

_STEP_ID_RE = re.compile(r"^s(\d+)$")
_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9_-]+")
_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


@dataclass(frozen=True)
class StepSpec:
    """Desired configuration for one preprocessing step on a cut."""

    plugin_id: str
    settings: dict[str, Any] = field(default_factory=dict)
    enabled: bool = True
    id: str | None = None


def _find_cut(op: OpenProject, cut_id: str) -> tuple[int, Cut]:
    for idx, cut in enumerate(op.project.cuts):
        if cut.id == cut_id:
            return idx, cut
    raise CutError(f"unknown cut {cut_id!r}")


def _next_step_id(used: set[str]) -> str:
    numbers = [int(m.group(1)) for name in used if (m := _STEP_ID_RE.match(name))]
    n = max(numbers, default=0) + 1
    while (candidate := f"s{n:03d}") in used:
        n += 1
    used.add(candidate)
    return candidate


def _safe_token(value: str) -> str:
    cleaned = _SAFE_TOKEN_RE.sub("_", value).strip("_")
    return cleaned or "step"


def check_steps(op: OpenProject, cut_id: str, specs: Sequence[StepSpec]) -> None:
    """Refuse steps that `set_steps` would refuse: of an unknown cut, or with an id twice."""
    _find_cut(op, cut_id)
    ids = [spec.id for spec in specs if spec.id]
    if len(ids) != len(set(ids)):
        raise CutError("preprocess step ids repeat")


def set_steps(op: OpenProject, cut_id: str, specs: Sequence[StepSpec]) -> Cut:
    """Replace a cut's preprocessing step list, preserving outputs for the unchanged prefix."""
    check_steps(op, cut_id, specs)
    cut_index, cut = _find_cut(op, cut_id)
    used_ids = {spec.id for spec in specs if spec.id} | {s.id for s in cut.preprocess}
    old_enabled = [s for s in cut.preprocess if s.enabled]
    prefix_idx = 0
    prefix_valid = True
    new_steps: list[PreprocessStep] = []

    for spec in specs:
        step_id = spec.id if spec.id else _next_step_id(used_ids)
        output: str | None = None
        run_id: str | None = None
        if spec.enabled and prefix_valid and prefix_idx < len(old_enabled):
            prev = old_enabled[prefix_idx]
            if (
                prev.id == step_id
                and prev.plugin_id == spec.plugin_id
                and prev.settings == spec.settings
                and prev.output is not None
                and op.resolve(prev.output).is_file()
            ):
                output = prev.output
                run_id = prev.run_id
                prefix_idx += 1
            else:
                prefix_valid = False
        elif spec.enabled:
            prefix_valid = False
        new_steps.append(
            PreprocessStep(
                id=step_id,
                plugin_id=spec.plugin_id,
                settings=dict(spec.settings),
                enabled=spec.enabled,
                output=output,
                run_id=run_id,
            )
        )

    enabled_steps = [s for s in new_steps if s.enabled]
    derived = (
        enabled_steps[-1].output
        if enabled_steps and all(s.output is not None for s in enabled_steps)
        else None
    )
    updated_cut = cut.model_copy(update={"preprocess": new_steps, "derived": derived})
    cuts = list(op.project.cuts)
    cuts[cut_index] = updated_cut
    _commit(op, cuts=cuts, gaps=_gaps_for(op, cut, updated_cut), timeline=list(op.project.timeline))
    return updated_cut


def _gaps_for(op: OpenProject, cut: Cut, updated: Cut) -> list[Gap]:
    """The project's gaps, without computed classes next to the cut when its image changed."""
    gaps = list(op.project.gaps)
    return gaps if updated.derived == cut.derived else clear_computed_classes(gaps, {cut.id})


def clear_derived(op: OpenProject, cut_id: str) -> Cut:
    """Clear `derived` and all step outputs for `cut_id` without modifying the original cut."""
    cut_index, cut = _find_cut(op, cut_id)
    cleared_steps = [s.model_copy(update={"output": None, "run_id": None}) for s in cut.preprocess]
    updated_cut = cut.model_copy(update={"preprocess": cleared_steps, "derived": None})
    cuts = list(op.project.cuts)
    cuts[cut_index] = updated_cut
    _commit(op, cuts=cuts, gaps=_gaps_for(op, cut, updated_cut), timeline=list(op.project.timeline))
    return updated_cut


def copy_to_derived(op: OpenProject, cut_id: str, step_id: str, run_id: str, source: Path) -> str:
    """Atomically copy a plugin output image into `derived/` and return its relative path."""
    if not source.is_file():
        raise CutError(f"preprocess output does not exist: {source}")
    suffix = source.suffix.lower()
    if suffix not in _IMAGE_SUFFIXES:
        suffix = ".png"
    rel = f"derived/{_safe_token(cut_id)}_{_safe_token(step_id)}_{_safe_token(run_id)}{suffix}"
    target = op.resolve(rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".tmp_", suffix=suffix)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as out, source.open("rb") as inp:
            shutil.copyfileobj(inp, out)
            out.flush()
            os.fsync(out.fileno())
        replace_file(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return rel


def record_step_output(
    op: OpenProject,
    cut_id: str,
    step_id: str,
    run_id: str,
    derived_rel: str,
    *,
    expected_plugin_id: str,
    expected_settings: dict[str, Any],
) -> bool:
    """Record a completed step output on `cut_id` if the step is still present and unchanged."""
    cut_index = next((i for i, c in enumerate(op.project.cuts) if c.id == cut_id), None)
    if cut_index is None:
        return False
    cut = op.project.cuts[cut_index]
    step_index = next((i for i, s in enumerate(cut.preprocess) if s.id == step_id), None)
    if step_index is None:
        return False
    step = cut.preprocess[step_index]
    if not step.enabled or step.plugin_id != expected_plugin_id or step.settings != expected_settings:
        return False

    steps = list(cut.preprocess)
    steps[step_index] = step.model_copy(update={"output": derived_rel, "run_id": run_id})
    enabled_steps = [s for s in steps if s.enabled]
    is_final = bool(enabled_steps) and enabled_steps[-1].id == step_id
    derived = derived_rel if is_final else cut.derived
    updated_cut = cut.model_copy(update={"preprocess": steps, "derived": derived})
    cuts = list(op.project.cuts)
    cuts[cut_index] = updated_cut
    _commit(op, cuts=cuts, gaps=_gaps_for(op, cut, updated_cut), timeline=list(op.project.timeline))
    return True


__all__ = [
    "StepSpec",
    "clear_derived",
    "copy_to_derived",
    "record_step_output",
    "set_steps",
]
