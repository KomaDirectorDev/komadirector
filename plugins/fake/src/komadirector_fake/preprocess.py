from __future__ import annotations

from komadirector.plugins import Health, Job, ModelLicence, PreprocessInput, Progress, Result, Role
from PIL import ImageOps
from pydantic import BaseModel, Field

from ._images import open_rgb


class ToneSettings(BaseModel):
    cutoff: float = Field(
        1.0, ge=0, lt=50, description="Percent of darkest/brightest pixels clipped by autocontrast"
    )
    grayscale: bool = Field(True, description="Convert to gray (screentone look)")


class FakeTone:
    """Autocontrast (and optional grayscale): stands in for cleanup such as bubble removal. No AI."""

    id = "preprocess.fake-tone"
    version = "1.0.0"
    role = Role.PREPROCESS
    model_licence = ModelLicence(status="none")
    capabilities: frozenset[str] = frozenset()
    settings_schema = ToneSettings
    uses_seed = False

    def health(self) -> Health:
        return Health.ok()

    def run(self, job: Job, settings: ToneSettings, progress: Progress) -> Result:
        assert isinstance(job.input, PreprocessInput)
        image = open_rgb(job.input.image)
        progress.check_cancelled()
        if settings.grayscale:
            image = ImageOps.grayscale(image).convert("RGB")
        image = ImageOps.autocontrast(image, cutoff=settings.cutoff)
        out = job.output_dir / f"{job.input.image.stem}_tone.png"
        image.save(out)
        progress.report(1.0, "done")
        return Result.success([out], model=f"{self.id}@{self.version}")
