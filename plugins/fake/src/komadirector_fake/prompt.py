from __future__ import annotations

from komadirector.plugins import (
    DATA_GAP_CLASS,
    DATA_SETTINGS,
    GapClass,
    Health,
    Job,
    ModelLicence,
    Progress,
    PromptInput,
    Result,
    Role,
)
from PIL import Image, ImageStat
from pydantic import BaseModel, Field, JsonValue

from ._images import open_rgb, similarity

SAME_SHOT_MIN = 0.9
LARGE_MOTION_MIN = 0.75
"""Thumbnail similarity thresholds of the fake gap classifier; made up, not measured."""


class TemplateSettings(BaseModel):
    template: str = Field(
        "an in-between panel moving from {a} to {b}, manga style, clean line art",
        description="Prompt template; {a} and {b} describe the two cuts",
    )
    negative: str = Field("text, speech bubble, watermark", description="Negative prompt")


def describe(image: Image.Image) -> str:
    """A few words from simple statistics: brightness, shape, colour."""
    gray = ImageStat.Stat(image.convert("L")).mean[0]
    light = "a dark" if gray < 85 else "a bright" if gray > 170 else "a mid-tone"
    ratio = image.width / image.height
    shape = "wide" if ratio > 1.2 else "tall" if ratio < 0.83 else "square"
    r, g, b = ImageStat.Stat(image).mean
    spread = max(r, g, b) - min(r, g, b)
    colour = (
        "monochrome" if spread < 12 else ("reddish" if r >= max(g, b) else "greenish" if g >= b else "bluish")
    )
    return f"{light} {colour} {shape} scene"


def classify(a: Image.Image, b: Image.Image) -> GapClass:
    """A stand-in gap classifier: near-identical cuts are one shot, very different ones a cut."""
    score = similarity(a, b)
    return "same-shot" if score >= SAME_SHOT_MIN else "large-motion" if score >= LARGE_MOTION_MIN else "cut"


class FakeTemplate:
    """Fills a prompt template from image statistics. No AI."""

    id = "prompt.fake-template"
    version = "1.2.0"
    role = Role.PROMPT
    model_licence = ModelLicence(status="none")
    capabilities: frozenset[str] = frozenset({"intent", "key_timing", "intent_steps", "gap_class"})
    settings_schema = TemplateSettings
    uses_seed = False

    def health(self) -> Health:
        return Health.ok()

    def run(self, job: Job, settings: TemplateSettings, progress: Progress) -> Result:
        assert isinstance(job.input, PromptInput)
        image_a, image_b = open_rgb(job.input.cut_a), open_rgb(job.input.cut_b)
        text = settings.template.format(a=describe(image_a), b=describe(image_b))
        negative = settings.negative
        data: dict[str, JsonValue] = {DATA_GAP_CLASS: classify(image_a, image_b)}
        intent = job.input.intent
        if intent is not None and not intent.is_empty():
            text = f"{text}. {intent.as_text()}".replace("\n", "; ")
            if intent.avoid:
                negative = ", ".join([negative, *intent.avoid])
            # Proposed settings, keyed by the target generate plugin's schema (generate.fake-blend):
            # candidates stay close to the keys when the author has spelled out the steps.
            phrases = [part.strip() for part in intent.description.split(".") if part.strip()]
            data["steps"] = [
                {"at": (index + 1) / (len(phrases) + 1), "text": phrase}
                for index, phrase in enumerate(phrases)
            ]
            data[DATA_SETTINGS] = {"spread": 0.3} if intent.steps else {}
        timing = job.input.timing
        if timing is not None:
            data["time_sec"] = timing.time_sec
        progress.report(1.0, "done")
        return Result.success(
            data={"prompt": text, "negative_prompt": negative, **data}, model=f"{self.id}@{self.version}"
        )
