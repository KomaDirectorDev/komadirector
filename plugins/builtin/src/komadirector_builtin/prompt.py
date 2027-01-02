"""``prompt.template`` plugin: deterministic boundary analysis and tag-style still-scene prompts."""

from __future__ import annotations

from typing import Literal

from komadirector.plugins import (
    DATA_GAP_CLASS,
    GapClass,
    Health,
    Job,
    ModelLicence,
    Progress,
    PromptInput,
    Result,
    Role,
)
from pydantic import BaseModel, Field

from ._health import opencv_health

GAP_CLASS_OF_CATEGORY: dict[str, GapClass] = {
    "continuous": "same-shot",
    "soft": "large-motion",
    "hard": "cut",
}
"""Boundary category -> gap class. A heuristic: a small pHash distance is taken as one shot, a large
one as a camera or scene change; the in-between band as the same scene with a large change. Not measured
against hand labels yet."""


class TemplatePromptSettings(BaseModel):
    """Settings schema for ``prompt.template``."""

    style: Literal["auto", "monochrome", "color"] = Field(
        "auto",
        description="Art style tag set ('auto' detects saturation from the two cuts)",
    )
    ignore_bubbles: bool = Field(
        True,
        description="Mask out speech bubbles before computing perceptual hash similarity",
    )
    continuous_max: int = Field(
        12,
        ge=0,
        le=64,
        description="Maximum pHash Hamming distance classified as continuous",
    )
    soft_max: int = Field(
        20,
        ge=0,
        le=64,
        description="Maximum pHash Hamming distance classified as soft (above is hard)",
    )
    bubble_soft: float = Field(
        0.30,
        ge=0.0,
        le=1.0,
        description="Bubble-mask difference threshold that promotes continuous to soft",
    )
    bubble_hard: float = Field(
        0.45,
        ge=0.0,
        le=1.0,
        description="Bubble-mask difference threshold that promotes soft to hard",
    )
    extra_tags: str = Field(
        "",
        max_length=200,
        description="Optional comma-separated character or scene tags to include in the prompt",
    )
    negative_prompt: str = Field(
        "speech bubble, text, watermark, blurry, low quality",
        max_length=300,
        description="Negative prompt describing elements to exclude",
    )


class TemplatePrompt:
    """Classify a cut pair and generate a concise tag-style still-scene prompt."""

    id = "prompt.template"
    version = "1.2.0"
    role = Role.PROMPT
    model_licence = ModelLicence(status="none")
    capabilities: frozenset[str] = frozenset({"intent", "gap_class"})
    settings_schema: type[BaseModel] = TemplatePromptSettings
    uses_seed = False
    resource = "cpu"

    def health(self) -> Health:
        """Report plugin readiness without importing heavy CV dependencies."""
        return opencv_health()

    def run(self, job: Job, settings: TemplatePromptSettings, progress: Progress) -> Result:
        """Analyze ``job.input.cut_a`` and ``job.input.cut_b`` and return a template prompt."""
        from ._images import load_bgr
        from .boundary import analyze_pair, build_template_prompt

        assert isinstance(job.input, PromptInput)
        progress.check_cancelled()
        model_id = f"{self.id}@{self.version}"
        try:
            image_a = load_bgr(job.input.cut_a)
            image_b = load_bgr(job.input.cut_b)
        except (OSError, ValueError) as exc:
            return Result.failure(f"cannot load cut image: {exc}", model=model_id)

        progress.check_cancelled()
        progress.report(0.4, "analyzing cut boundary")
        analysis = analyze_pair(
            image_a,
            image_b,
            style=settings.style,
            ignore_bubbles=settings.ignore_bubbles,
            continuous_max=settings.continuous_max,
            soft_max=settings.soft_max,
            bubble_soft=settings.bubble_soft,
            bubble_hard=settings.bubble_hard,
        )

        progress.check_cancelled()
        prompt_text = build_template_prompt(image_a, image_b, analysis, extra_tags=settings.extra_tags)
        negative_prompt = settings.negative_prompt
        intent = job.input.intent
        if intent is not None and not intent.is_empty():
            prompt_text = f"{prompt_text}, {intent.as_text().replace(chr(10), ', ')}"
            if intent.avoid:
                negative_prompt = ", ".join(filter(None, [negative_prompt, *intent.avoid]))
        progress.report(1.0, "done")
        return Result.success(
            data={
                "prompt": prompt_text,
                "negative_prompt": negative_prompt,
                "category": analysis.category,
                DATA_GAP_CLASS: GAP_CLASS_OF_CATEGORY[analysis.category],
                "similarity": analysis.similarity,
                "bubble_change": analysis.bubble_change,
                "style": analysis.style,
            },
            model=model_id,
        )
