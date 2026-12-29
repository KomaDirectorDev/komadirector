from __future__ import annotations

from komadirector.plugins import (
    DATA_CHECKLIST,
    DATA_COMMENT,
    DATA_SCORE,
    ChecklistItem,
    ChecklistResult,
    ChecklistStatus,
    EvaluateInput,
    Health,
    Job,
    ModelLicence,
    Progress,
    Result,
    Role,
)
from pydantic import BaseModel, Field, JsonValue

from ._images import blend, open_rgb, similarity


class SimilaritySettings(BaseModel):
    good: float = Field(0.85, ge=0, le=1, description="Score from which a candidate is called a good fit")


class FakeSimilarity:
    """Scores a candidate by its similarity to the midpoint of A and B. No AI."""

    id = "evaluate.fake-similarity"
    version = "1.0.0"
    role = Role.EVALUATE
    model_licence = ModelLicence(status="none")
    capabilities: frozenset[str] = frozenset({"intent"})
    settings_schema = SimilaritySettings
    uses_seed = False

    def health(self) -> Health:
        return Health.ok()

    def run(self, job: Job, settings: SimilaritySettings, progress: Progress) -> Result:
        assert isinstance(job.input, EvaluateInput)
        a, b = open_rgb(job.input.cut_a), open_rgb(job.input.cut_b)
        candidate = open_rgb(job.input.candidate)
        score = round(similarity(candidate, blend(a, b, 0.5)), 4)
        comment = "fits between the two cuts" if score >= settings.good else "drifts away from both cuts"
        data: dict[str, JsonValue] = {DATA_SCORE: score, DATA_COMMENT: comment}
        if job.input.intent is not None:
            data[DATA_CHECKLIST] = [
                r.model_dump(mode="json")
                for r in _judge(job.input.intent.checklist(), score >= settings.good)
            ]
        progress.report(1.0, "done")
        return Result.success(data=data, model=f"{self.id}@{self.version}")


def _judge(items: list[ChecklistItem], good: bool) -> list[ChecklistResult]:
    """A fake verdict: steps and camera follow the similarity score, keep/avoid cannot be judged."""
    results = []
    for item in items:
        if item.id.startswith(("keep:", "avoid:")):
            results.append(
                ChecklistResult(id=item.id, status=ChecklistStatus.UNSURE, reason="not measurable")
            )
        elif good:
            results.append(
                ChecklistResult(id=item.id, status=ChecklistStatus.SATISFIED, reason="fits the keys")
            )
        else:
            results.append(ChecklistResult(id=item.id, status=ChecklistStatus.MISSED, reason="drifts away"))
    return results
