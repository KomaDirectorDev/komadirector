from __future__ import annotations

from collections.abc import Callable

from komadirector.plugins import (
    TIMELINE_V2,
    ClipEntry,
    Health,
    Job,
    ModelLicence,
    Progress,
    RenderInput,
    Result,
    Role,
    load_render_timeline,
)
from PIL import Image, ImageSequence
from pydantic import BaseModel, Field

from ._images import blend, fit, open_rgb


class GifSettings(BaseModel):
    fade_frames: int = Field(6, ge=1, le=120, description="Length of a `fade` transition, in frames")


def _clip_frames(item: ClipEntry) -> list[Image.Image]:
    """Every frame of a GIF or WebP clip as RGB."""
    with Image.open(item.clip) as clip:
        frames = [frame.convert("RGB") for frame in ImageSequence.Iterator(clip)]
    if len(frames) != item.frames:
        raise ValueError(f"{item.clip.name} has {len(frames)} frames, the timeline says {item.frames}")
    return frames


def _place(item: ClipEntry, frame: Image.Image, backdrop: Image.Image) -> Image.Image:
    """`frame` fitted into the entry's region of the output frame, over `backdrop`."""
    width, height = backdrop.size
    region = item.region
    left, top, w, h = (
        (
            round(region.x * width),
            round(region.y * height),
            round(region.width * width),
            round(region.height * height),
        )
        if region is not None
        else (0, 0, width, height)
    )
    w, h = max(1, w), max(1, h)
    out = backdrop.copy()
    if item.fit == "cover":
        scale = max(w / frame.width, h / frame.height)
        sw, sh = max(w, round(frame.width * scale)), max(h, round(frame.height * scale))
        fx, fy = item.focus or (0.5, 0.5)
        x = min(max(0, round(fx * sw - w / 2)), sw - w)
        y = min(max(0, round(fy * sh - h / 2)), sh - h)
        scaled = frame.resize((sw, sh), Image.Resampling.LANCZOS).crop((x, y, x + w, y + h))
        out.paste(scaled, (left, top))
    else:
        scale = min(w / frame.width, h / frame.height)
        sw, sh = max(1, round(frame.width * scale)), max(1, round(frame.height * scale))
        out.paste(
            frame.resize((sw, sh), Image.Resampling.LANCZOS), (left + (w - sw) // 2, top + (h - sh) // 2)
        )
    return out


def _clip_drawer(
    item: ClipEntry, source: list[Image.Image], backdrop: Image.Image, fps: int
) -> Callable[[int], Image.Image]:
    """The output picture at each frame of a clip entry; one object per source frame."""
    placed: dict[int, Image.Image] = {}

    def draw(frame: int) -> Image.Image:
        index = item.source_frame(frame, fps)
        if index not in placed:
            placed[index] = _place(item, source[index], backdrop)
        return placed[index]

    return draw


def _still(image: Image.Image) -> Callable[[int], Image.Image]:
    return lambda _frame: image


class FakeGifRender:
    """Renders the timeline to an animated GIF (images letterboxed, `fade` transitions). No AI.

    Motion presets are ignored; the real renderer handles them. Reads render timeline v2:
    GIF and WebP clips are placed by their fit, region and backdrop and retimed to their duration.
    """

    id = "render.fake-gif"
    version = "1.1.0"
    role = Role.RENDER
    model_licence = ModelLicence(status="none")
    capabilities = frozenset({"video_out", TIMELINE_V2, "clip_gif", "clip_webp"})
    settings_schema = GifSettings
    uses_seed = False

    def health(self) -> Health:
        return Health.ok()

    def run(self, job: Job, settings: GifSettings, progress: Progress) -> Result:
        assert isinstance(job.input, RenderInput)
        timeline = load_render_timeline(job.input.timeline)
        size = (job.input.width, job.input.height)
        fps = job.input.fps
        frame_ms = 1000 / fps
        frames: list[Image.Image] = []
        durations: list[int] = []
        previous: Image.Image | None = None
        elapsed = 0.0  # keeps rounding errors from adding up

        def add(frame: Image.Image, count: int) -> None:
            # GIF stores durations in 10 ms units: place frame boundaries on that grid so the
            # rounding never adds up and the total length stays exact (to 10 ms).
            nonlocal elapsed
            start = round(elapsed / 10) * 10
            elapsed += count * frame_ms
            frames.append(frame)
            durations.append(round(elapsed / 10) * 10 - start)

        total = sum(item.duration_frames for item in timeline.items)
        clips = 0
        for n, item in enumerate(timeline.items):
            progress.check_cancelled()
            draw: Callable[[int], Image.Image]
            if isinstance(item, ClipEntry):
                clips += 1
                try:
                    source = _clip_frames(item)
                except (OSError, ValueError) as e:
                    return Result.failure(f"clip {n + 1}: {e}")
                backdrop = (
                    fit(open_rgb(item.backdrop), size)
                    if item.backdrop is not None
                    else Image.new("RGB", size)
                )
                draw = _clip_drawer(item, source, backdrop, fps)
            else:
                draw = _still(fit(open_rgb(item.image), size))

            start = 0
            if item.transition == "fade" and previous is not None:
                fade = min(settings.fade_frames, item.duration_frames)
                for f in range(fade):
                    add(blend(previous, draw(f), (f + 1) / (fade + 1)), 1)
                start = fade
            # Runs of one picture become one GIF frame, so a still or a held clip frame stays small.
            f = start
            while f < item.duration_frames:
                picture = draw(f)
                run = 1
                while f + run < item.duration_frames and draw(f + run) is picture:
                    run += 1
                add(picture, run)
                f += run
            previous = draw(item.duration_frames - 1)
            progress.report((n + 1) / len(timeline.items), f"item {n + 1}/{len(timeline.items)}")
        out = job.output_dir / "video.gif"
        frames[0].save(out, save_all=True, append_images=frames[1:], duration=durations, loop=0, disposal=1)
        return Result.success(
            [out],
            data={"frames": total, "fps": fps, "width": size[0], "height": size[1], "clips": clips},
            model=f"{self.id}@{self.version}",
        )
