"""Minimal third-party evaluate plugin example for KomaDirector."""

from __future__ import annotations

from pathlib import Path

from komadirector.plugins import (
    DATA_CHECKLIST,
    DATA_COMMENT,
    DATA_SCORE,
    ChecklistResult,
    ChecklistStatus,
    EvaluateInput,
    Health,
    Job,
    Progress,
    Result,
    Role,
)
from PIL import Image, ImageStat
from pydantic import BaseModel, Field, JsonValue


def _mean_luma(path: Path) -> float:
    with Image.open(path) as img:
        return float(ImageStat.Stat(img.convert("L")).mean[0]) / 255.0


class ContrastSettings(BaseModel):
    target_weight: float = Field(
        0.5,
        ge=0.0,
        le=1.0,
        description="Expected weight of cut B between cut A (0) and cut B (1)",
    )


class ExampleContrast:
    """Deterministic brightness-midpoint evaluator with intent checklist support."""

    id = "evaluate.example-contrast"
    version = "0.1.0"
    role = Role.EVALUATE
    capabilities = frozenset({"intent"})
    settings_schema = ContrastSettings
    resource = "cpu"
    network = False  # nothing leaves this computer; without it a process plugin counts as external
    uses_seed = False

    def health(self) -> Health:
        return Health.ok("ready")

    def run(self, job: Job, settings: ContrastSettings, progress: Progress) -> Result:
        assert isinstance(job.input, EvaluateInput)
        progress.check_cancelled()

        luma_a = _mean_luma(job.input.cut_a)
        luma_b = _mean_luma(job.input.cut_b)
        luma_cand = _mean_luma(job.input.candidate)
        progress.report(0.5, "measured brightness")
        progress.check_cancelled()

        expected = luma_a * (1.0 - settings.target_weight) + luma_b * settings.target_weight
        diff = abs(luma_cand - expected)
        score = round(max(0.0, min(1.0, 1.0 - diff * 2.0)), 4)

        if score >= 0.85:
            comment = "brightness closely matches the expected midpoint"
        elif score >= 0.5:
            comment = "brightness is moderately close to the expected midpoint"
        else:
            comment = "brightness drifts noticeably from the expected midpoint"

        data: dict[str, JsonValue] = {
            DATA_SCORE: score,
            DATA_COMMENT: comment,
        }

        if job.input.intent is not None and not job.input.intent.is_empty():
            checklist: list[JsonValue] = [
                ChecklistResult(
                    id=item.id,
                    status=ChecklistStatus.UNSURE,
                    reason="brightness heuristic cannot verify semantic intent",
                ).model_dump(mode="json")
                for item in job.input.intent.checklist()
            ]
            data[DATA_CHECKLIST] = checklist

        progress.report(1.0, "done")
        return Result.success(
            [],
            data=data,
            model=f"{self.id}@{self.version}",
        )


def plugins() -> list[object]:
    return [ExampleContrast()]


PLUGINS = [ExampleContrast]

__all__ = ["PLUGINS", "ContrastSettings", "ExampleContrast", "plugins"]
