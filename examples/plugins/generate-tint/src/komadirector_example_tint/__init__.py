"""Minimal third-party generate plugin example for KomaDirector."""

from __future__ import annotations

import os
import random

from komadirector.plugins import (
    EnvVarName,
    GenerateInput,
    Health,
    HealthStatus,
    Job,
    Progress,
    Result,
    Role,
)
from PIL import Image, ImageChops
from pydantic import BaseModel, Field


class TintSettings(BaseModel):
    tint_strength: float = Field(
        0.25,
        ge=0.0,
        le=1.0,
        description="Strength of the seeded colour tint applied to each candidate",
    )
    max_side: int = Field(
        0,
        ge=0,
        le=4096,
        description="Longest side of each output image in pixels (0 keeps input size)",
        json_schema_extra={"x-komadirector-preview": 128},
    )
    api_key_env: EnvVarName | None = Field(
        None,
        description="Optional environment variable name holding a secret token",
    )


class ExampleTint:
    """Deterministic non-AI generate plugin demonstrating contract v2 features."""

    id = "generate.example-tint"
    version = "0.1.0"
    role = Role.GENERATE
    capabilities = frozenset(
        {
            "two_references",
            "mask",
            "batch",
            "intent",
            "key_timing",
            "route_cut",
        }
    )
    settings_schema = TintSettings
    resource = "cpu"
    network = False  # nothing leaves this computer; without it a process plugin counts as external

    def __init__(self, *, required_env: str | None = None) -> None:
        self._required_env = required_env

    def health(self) -> Health:
        if self._required_env and not os.environ.get(self._required_env):
            return Health(
                status=HealthStatus.UNAVAILABLE,
                message=f"environment variable {self._required_env!r} is not set",
            )
        return Health.ok("ready")

    def run(self, job: Job, settings: TintSettings, progress: Progress) -> Result:
        assert isinstance(job.input, GenerateInput)
        if settings.api_key_env and not os.environ.get(settings.api_key_env):
            return Result.failure(f"environment variable {settings.api_key_env!r} is not set")

        seed = job.seed if job.seed is not None else 0
        with Image.open(job.input.cut_a) as img_a:
            cut_a = img_a.convert("RGB")
        with Image.open(job.input.cut_b) as img_b:
            cut_b = img_b.convert("RGB").resize(cut_a.size)

        base: Image.Image | None = None
        if job.input.base is not None:
            with Image.open(job.input.base) as img_base:
                base = img_base.convert("RGB").resize(cut_a.size)

        mask: Image.Image | None = None
        if job.input.mask is not None:
            with Image.open(job.input.mask) as img_mask:
                mask = img_mask.convert("L").resize(cut_a.size)

        timing = job.input.timing
        centre = timing.fraction if timing is not None and timing.fraction is not None else 0.5
        outputs = []
        weights: list[float] = []

        for i in range(job.input.count):
            progress.check_cancelled()
            rng = random.Random(seed * 1000 + i)
            weight = min(1.0, max(0.0, centre + (rng.random() - 0.5) * 0.2))
            blended = Image.blend(cut_a, cut_b, weight)
            if settings.tint_strength > 0:
                colour = (rng.randrange(256), rng.randrange(256), rng.randrange(256))
                overlay = Image.new("RGB", blended.size, colour)
                blended = ImageChops.blend(blended, overlay, settings.tint_strength * 0.25)
            if mask is not None:
                blended = Image.composite(blended, base or Image.blend(cut_a, cut_b, 0.5), mask)
            if settings.max_side > 0:
                blended.thumbnail((settings.max_side, settings.max_side))

            out_path = job.output_dir / f"candidate_{i:02d}.png"
            blended.save(out_path)
            outputs.append(out_path)
            weights.append(round(weight, 4))
            progress.report((i + 1) / job.input.count, f"candidate {i + 1}/{job.input.count}")

        return Result.success(
            outputs,
            data={
                "weights": list(weights),
                "prompt": job.input.prompt,
                "intent": job.input.intent.as_text() if job.input.intent else "",
                "time_sec": timing.time_sec if timing else None,
            },
            seed=seed,
            model=f"{self.id}@{self.version}",
        )


def plugins() -> list[object]:
    return [ExampleTint()]


PLUGINS = [ExampleTint]

__all__ = ["PLUGINS", "ExampleTint", "TintSettings", "plugins"]
