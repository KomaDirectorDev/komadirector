from __future__ import annotations

import random
import time

from komadirector.plugins import GenerateInput, Health, Job, ModelLicence, Progress, Result, Role
from PIL import Image
from pydantic import BaseModel, Field

from ._images import blend, open_rgb, seeded_noise


class BlendSettings(BaseModel):
    """Settings for the deterministic `generate.fake-blend` plugin."""

    spread: float = Field(0.6, ge=0, le=1, description="How far candidates may lean towards A or B")
    noise: float = Field(0.06, ge=0, le=0.5, description="Seeded texture mixed in, so seeds differ")
    max_side: int = Field(
        0,
        ge=0,
        le=8192,
        description="Longest side of each candidate in pixels (0 keeps the size)",
        json_schema_extra={"x-komadirector-preview": 128},
    )
    step_delay_sec: float = Field(
        0, ge=0, le=10, description="Wait before each candidate, to watch progress and cancel (testing)"
    )
    fail: str = Field(
        "", max_length=200, description="If set, fail with this message after one candidate (testing)"
    )
    cancel_delay_sec: float = Field(
        0,
        ge=0,
        le=60,
        description="After a cancel, keep running this long before stopping, like a plugin that winds "
        "down slowly (testing)",
    )


class FakeBlend:
    """Candidates are seeded blends of A and B; with a mask only the white area changes. No AI."""

    id = "generate.fake-blend"
    version = "1.0.0"
    role = Role.GENERATE
    model_licence = ModelLicence(status="none")
    capabilities = frozenset(
        {
            "two_references",
            "mask",
            "batch",
            "intent",
            "key_timing",
            "references",
            "route_cut",
            "route_large_motion",
        }
    )
    settings_schema = BlendSettings

    def health(self) -> Health:
        return Health.ok()

    def run(self, job: Job, settings: BlendSettings, progress: Progress) -> Result:
        assert isinstance(job.input, GenerateInput)
        seed = job.seed if job.seed is not None else 0
        a, b = open_rgb(job.input.cut_a), open_rgb(job.input.cut_b)
        base = open_rgb(job.input.base).resize(a.size) if job.input.base else None
        mask = None
        if job.input.mask:
            with Image.open(job.input.mask) as m:
                mask = m.convert("L").resize(a.size)
        # The key's place between A and B steers the blend (capability key_timing).
        timing = job.input.timing
        centre = timing.fraction if timing is not None and timing.fraction is not None else 0.5
        outputs, weights = [], []
        for i in range(job.input.count):
            _wait(settings.step_delay_sec, progress)
            if progress.cancelled and settings.cancel_delay_sec:
                time.sleep(settings.cancel_delay_sec)
            progress.check_cancelled()
            rng = random.Random(seed * 1000 + i)
            weight = min(1.0, max(0.0, centre + (rng.random() - 0.5) * settings.spread))
            image = blend(a, b, weight)
            if settings.noise:
                image = Image.blend(image, seeded_noise(image.size, rng), settings.noise)
            if mask is not None:
                image = Image.composite(image, base or blend(a, b, 0.5), mask)
            if settings.max_side:
                image.thumbnail((settings.max_side, settings.max_side))
            path = job.output_dir / f"candidate_{i:02d}.png"
            image.save(path)
            outputs.append(path)
            weights.append(round(weight, 4))
            progress.report((i + 1) / job.input.count, f"candidate {i + 1}/{job.input.count}")
            if settings.fail:
                return Result.failure(settings.fail)
        return Result.success(
            outputs,
            data={
                "weights": list(weights),
                "prompt": job.input.prompt,
                "intent": job.input.intent.as_text() if job.input.intent else "",
                "time_sec": timing.time_sec if timing else None,
                "references": len(job.input.references),
                "sketch": job.input.sketch is not None,
                "neighbors": [n is not None for n in (job.input.neighbor_before, job.input.neighbor_after)],
            },
            seed=seed,
            model=f"{self.id}@{self.version}",
        )


def _wait(seconds: float, progress: Progress) -> None:
    """Sleep, waking early when the job is cancelled."""
    deadline = time.monotonic() + seconds
    while not progress.cancelled and time.monotonic() < deadline:
        time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))
