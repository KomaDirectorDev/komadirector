"""Evaluation results of a gap's candidates (FR-13).

An `evaluate` job leaves an ordinary run record (`runs/<job id>.json`) whose input names the
candidate it judged. This module reads those records back per candidate, so the project file needs
no new field and no format bump: the run records are the source of truth, as for every other run.

Per candidate and evaluate plugin only the newest succeeded run counts. What an evaluate plugin
returns is free JSON, so only the documented keys are read (`DATA_SCORE`, `DATA_COMMENT`,
`DATA_CHECKLIST`) and malformed values are left out instead of failing the whole list.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import datetime
from pathlib import PurePosixPath

from pydantic import BaseModel, ConfigDict, ValidationError
from pydantic.alias_generators import to_camel

from .jobs import JobState
from .plugins import DATA_CHECKLIST, DATA_COMMENT, DATA_SCORE, ChecklistResult, Role
from .project.model import Gap
from .runs import RunRecord

CANDIDATE_INPUT = "candidate"
"""`EvaluateInput` field that names the judged image (a project-relative path in run records)."""


class CandidateEvaluation(BaseModel):
    """One evaluate plugin's latest verdict on one candidate."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    candidate: str
    """Project-relative path of the candidate, as in the gap's run outputs."""
    run_id: str
    plugin: str
    """`<plugin id>@<version>`, as in `Run.plugin`."""
    score: float | None
    """Usually 0..1, higher is better; None when the plugin returned no usable score."""
    comment: str | None
    checklist: list[ChecklistResult]
    finished_at: datetime | None


def gap_candidates(gap: Gap | None) -> set[str]:
    """Every candidate path of `gap`: its run outputs and its chosen images."""
    if gap is None:
        return set()
    paths = {PurePosixPath(p).as_posix() for run in gap.runs for p in run.outputs}
    return paths | {PurePosixPath(p).as_posix() for p in gap.chosen}


def _score(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _checklist(value: object) -> list[ChecklistResult]:
    if not isinstance(value, list):
        return []
    items: list[ChecklistResult] = []
    for raw in value:
        try:
            items.append(ChecklistResult.model_validate(raw))
        except ValidationError:
            continue
    return items


def _evaluation(record: RunRecord, candidate: str) -> CandidateEvaluation:
    comment = record.data.get(DATA_COMMENT)
    return CandidateEvaluation(
        candidate=candidate,
        run_id=record.id,
        plugin=f"{record.plugin_id}@{record.plugin_version}",
        score=_score(record.data.get(DATA_SCORE)),
        comment=comment if isinstance(comment, str) and comment else None,
        checklist=_checklist(record.data.get(DATA_CHECKLIST)),
        finished_at=record.finished_at,
    )


def evaluations_for(candidates: Iterable[str], records: Iterable[RunRecord]) -> list[CandidateEvaluation]:
    """The newest succeeded evaluation per (candidate, plugin id), oldest first.

    `records` is any list of run records; only succeeded `evaluate` runs of one of `candidates`
    are used. A later run of the same plugin replaces the earlier one (new settings, new version).
    """
    wanted = {PurePosixPath(c).as_posix() for c in candidates}
    latest: dict[tuple[str, str], tuple[RunRecord, str]] = {}
    for record in records:
        if record.role is not Role.EVALUATE or record.state is not JobState.SUCCEEDED:
            continue
        raw = record.input.get(CANDIDATE_INPUT)
        if not isinstance(raw, str):
            continue
        candidate = PurePosixPath(raw).as_posix()
        if candidate not in wanted:
            continue
        key = (candidate, record.plugin_id)
        current = latest.get(key)
        if current is None or _order(record) >= _order(current[0]):
            latest[key] = (record, candidate)
    found = sorted(latest.values(), key=lambda pair: _order(pair[0]))
    return [_evaluation(record, candidate) for record, candidate in found]


def _order(record: RunRecord) -> tuple[datetime, str]:
    return (record.finished_at or record.created_at, record.id)
