from __future__ import annotations

from pathlib import Path

from komadirector.plugins import (
    DATA_FPS,
    DATA_FRAMES,
    DATA_HEIGHT,
    DATA_WIDTH,
    Health,
    Job,
    ModelLicence,
    MotionInput,
    MotionLimits,
    MotionSize,
    Progress,
    Result,
    Role,
)
from PIL import Image
from pydantic import BaseModel, Field, JsonValue

from ._images import blend, fit, open_rgb


def _crossfade(keys: list[Image.Image], n: int, progress: Progress) -> list[Image.Image]:
    """`n` frames that crossfade through `keys` evenly (first frame A, last frame B)."""
    frames: list[Image.Image] = []
    for f in range(n):
        progress.check_cancelled()
        position = f / (n - 1) * (len(keys) - 1) if n > 1 else 0.0
        i = min(int(position), len(keys) - 2)
        frames.append(blend(keys[i], keys[i + 1], position - i))
        progress.report((f + 1) / n, f"frame {f + 1}/{n}")
    return frames


def _save_gif(frames: list[Image.Image], out: Path, fps: int) -> None:
    frames[0].save(
        out,
        save_all=True,
        append_images=frames[1:],
        duration=round(1000 / fps),
        loop=0,
        disposal=1,
    )


def _data(inp: MotionInput, frames: list[Image.Image], fps: int) -> dict[str, JsonValue]:
    return {
        DATA_FRAMES: len(frames),
        DATA_FPS: fps,
        DATA_WIDTH: frames[0].width,
        DATA_HEIGHT: frames[0].height,
        "prompt": inp.prompt,
        "intent": inp.intent.as_text() if inp.intent else "",
        "time_sec": inp.timing.time_sec if inp.timing else None,
    }


class CrossfadeSettings(BaseModel):
    max_width: int = Field(512, ge=16, le=2048, description="Clip width; height follows cut A")


class FakeCrossfade:
    """A clip that crossfades A → middle images → B, as an animated GIF. No AI."""

    id = "motion.fake-crossfade"
    version = "1.1.0"
    role = Role.MOTION
    model_licence = ModelLicence(status="none")
    capabilities = frozenset({"video_out", "intent", "key_timing", "route_same_shot"})
    settings_schema = CrossfadeSettings
    uses_seed = False
    motion_limits = MotionLimits(max_frames=600)

    def health(self) -> Health:
        return Health.ok()

    def run(self, job: Job, settings: CrossfadeSettings, progress: Progress) -> Result:
        assert isinstance(job.input, MotionInput)
        first = open_rgb(job.input.cut_a)
        width = min(settings.max_width, first.width)
        size = (width, max(1, round(first.height * width / first.width)))
        keys = [fit(open_rgb(p), size) for p in (job.input.cut_a, *job.input.middle, job.input.cut_b)]
        frames = _crossfade(keys, job.input.duration_frames, progress)
        out = job.output_dir / "clip.gif"
        _save_gif(frames, out, job.input.fps)
        data = _data(job.input, frames, job.input.fps)
        return Result.success([out], data=data, model=f"{self.id}@{self.version}")


class FixedSizeSettings(BaseModel):
    background: int = Field(0, ge=0, le=255, description="Grey level of the letterbox bars")


class FakeFixedSize:
    """Stands in for an open interpolation model with a fixed output: 64x40 (16:10), 2 to 16 frames at 8 fps.

    The cuts are letterboxed into that size whatever their shape, as a real model of that kind would need,
    so tests and the UI see a clip whose size, aspect and frame rate differ from the project's. No AI.
    """

    id = "motion.fake-fixed-size"
    version = "1.0.0"
    role = Role.MOTION
    model_licence = ModelLicence(status="none")
    capabilities = frozenset({"video_out"})
    settings_schema = FixedSizeSettings
    uses_seed = False
    motion_limits = MotionLimits(sizes=(MotionSize(width=64, height=40),), min_frames=2, max_frames=16, fps=8)

    def health(self) -> Health:
        return Health.ok()

    def run(self, job: Job, settings: FixedSizeSettings, progress: Progress) -> Result:
        assert isinstance(job.input, MotionInput)
        native = self.motion_limits.sizes[0]
        size = (native.width, native.height)
        grey = (settings.background,) * 3
        keys = [
            fit(open_rgb(p), size, (grey[0], grey[1], grey[2]))
            for p in (job.input.cut_a, *job.input.middle, job.input.cut_b)
        ]
        fps = self.motion_limits.fps or job.input.fps
        frames = _crossfade(keys, job.input.duration_frames, progress)
        out = job.output_dir / "clip.gif"
        _save_gif(frames, out, fps)
        return Result.success([out], data=_data(job.input, frames, fps), model=f"{self.id}@{self.version}")
