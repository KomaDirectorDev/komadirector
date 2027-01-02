"""``preprocess.bubbles-heuristic`` plugin: heuristic speech-bubble detection and Telea removal."""

from __future__ import annotations

from komadirector.plugins import Health, Job, ModelLicence, PreprocessInput, Progress, Result, Role
from pydantic import BaseModel, Field

from ._health import opencv_health


class BubbleRemovalSettings(BaseModel):
    """Settings schema for ``preprocess.bubbles-heuristic``."""

    white_threshold: int = Field(
        235,
        ge=150,
        le=255,
        description="Minimum grayscale intensity (0-255) for bright bubble interior pixels",
    )
    dark_threshold: int = Field(
        100,
        ge=0,
        le=200,
        description=(
            "Maximum grayscale intensity (0-255) counted as dark text lettering inside bubbles. "
            "It also decides what counts as a bubble's dark outline."
        ),
    )
    inpaint_radius: int = Field(
        5,
        ge=1,
        le=30,
        description="Neighbourhood radius in pixels used by Telea inpainting",
    )
    dilate_iterations: int = Field(
        2,
        ge=0,
        le=10,
        description=(
            "Morphological dilation steps to expand the mask across bubble outlines. "
            "Only 0 turns off the separate step that finds and covers a whole dark outline."
        ),
    )


class BubblesHeuristic:
    """Detect and Telea-inpaint speech bubbles without a GPU model."""

    id = "preprocess.bubbles-heuristic"
    version = "1.1.0"
    role = Role.PREPROCESS
    model_licence = ModelLicence(status="none")
    capabilities: frozenset[str] = frozenset()
    settings_schema: type[BaseModel] = BubbleRemovalSettings
    uses_seed = False
    resource = "cpu"

    def health(self) -> Health:
        """Report plugin readiness without importing heavy CV dependencies."""
        return opencv_health()

    def run(self, job: Job, settings: BubbleRemovalSettings, progress: Progress) -> Result:
        """Detect speech bubbles in ``job.input.image`` and write a cleaned PNG."""
        import cv2

        from ._images import load_bgr, save_bgr
        from .bubbles import clean_image, find_bubbles

        assert isinstance(job.input, PreprocessInput)
        progress.check_cancelled()
        model_id = f"{self.id}@{self.version}"
        try:
            image = load_bgr(job.input.image)
        except (OSError, ValueError) as exc:
            return Result.failure(f"cannot load image: {exc}", model=model_id)

        progress.check_cancelled()
        progress.report(0.2, "detecting speech bubbles")
        mask = find_bubbles(
            image,
            white_threshold=settings.white_threshold,
            dark_threshold=settings.dark_threshold,
            dilate_iterations=settings.dilate_iterations,
        )

        progress.check_cancelled()
        progress.report(0.6, "inpainting bubbles")
        cleaned = clean_image(image, mask, inpaint_radius=settings.inpaint_radius)

        progress.check_cancelled()
        out = job.output_dir / f"{job.input.image.stem}_clean.png"
        save_bgr(out, cleaned)
        ratio = float(cv2.countNonZero(mask)) / float(mask.shape[0] * mask.shape[1])
        progress.report(1.0, "done")
        return Result.success([out], data={"bubble_pixel_ratio": round(ratio, 4)}, model=model_id)
