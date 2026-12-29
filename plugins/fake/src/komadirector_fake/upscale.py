from __future__ import annotations

from komadirector.plugins import (
    DATA_FPS,
    DATA_FRAMES,
    DATA_HEIGHT,
    DATA_WIDTH,
    Health,
    Job,
    ModelLicence,
    Progress,
    Result,
    Role,
    UpscaleInput,
)
from PIL import Image, ImageSequence
from pydantic import BaseModel, Field


class LanczosSettings(BaseModel):
    max_factor: float = Field(4.0, ge=1.0, le=8.0, description="Largest enlargement per side")


class FakeLanczos:
    """Enlarges a GIF or WebP clip frame by frame with Lanczos resampling. No AI.

    Stands in for a learned upscaler: same frames and fps, the asked size capped at `max_factor`,
    never smaller than the clip. Writes an animated GIF.
    """

    id = "upscale.fake-lanczos"
    version = "1.0.0"
    role = Role.UPSCALE
    model_licence = ModelLicence(status="none")
    capabilities = frozenset({"video_out"})
    settings_schema = LanczosSettings
    uses_seed = False

    def health(self) -> Health:
        return Health.ok()

    def run(self, job: Job, settings: LanczosSettings, progress: Progress) -> Result:
        assert isinstance(job.input, UpscaleInput)
        inp = job.input
        if inp.clip.suffix.lower() not in (".gif", ".webp"):
            return Result.failure(f"{self.id} reads GIF and WebP clips only, not {inp.clip.suffix}")
        with Image.open(inp.clip) as clip:
            durations = [int(frame.info.get("duration", 100)) for frame in ImageSequence.Iterator(clip)]
            frames = [frame.convert("RGB") for frame in ImageSequence.Iterator(clip)]
        source = frames[0].size
        factor = min(settings.max_factor, max(1.0, min(inp.width / source[0], inp.height / source[1])))
        size = (max(1, round(source[0] * factor)), max(1, round(source[1] * factor)))
        big: list[Image.Image] = []
        for n, frame in enumerate(frames):
            progress.check_cancelled()
            big.append(frame.resize(size, Image.Resampling.LANCZOS))
            progress.report((n + 1) / len(frames), f"frame {n + 1}/{len(frames)}")
        out = job.output_dir / "upscaled.gif"
        big[0].save(out, save_all=True, append_images=big[1:], duration=durations, loop=0, disposal=1)
        with Image.open(out) as written:
            count = sum(1 for _ in ImageSequence.Iterator(written))
        fps = max(1, round(1000 / (sum(durations) / len(durations))))
        return Result.success(
            [out],
            data={
                DATA_FRAMES: count,
                DATA_FPS: fps,
                DATA_WIDTH: size[0],
                DATA_HEIGHT: size[1],
                "factor": factor,
            },
            model=f"{self.id}@{self.version}",
        )
