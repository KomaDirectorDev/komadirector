"""Each fake plugin on its own: contract, output and determinism."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, cast

import pytest
from komadirector import plugins as pl
from PIL import Image, ImageSequence

from komadirector_fake import (
    ALL,
    FakeBlend,
    FakeCrossfade,
    FakeFixedSize,
    FakeGifRender,
    FakeGutters,
    FakeLanczos,
    FakeSimilarity,
    FakeTemplate,
    FakeTone,
    plugins,
)
from komadirector_fake.generate import BlendSettings
from komadirector_fake.sample import CUT_BOXES, draw_page


def data(result: pl.Result) -> dict[str, Any]:
    return cast(dict[str, Any], result.data)


def run(plugin: Any, job_input: pl.JobInput, out: Path, seed: int | None = 1, **settings: Any) -> pl.Result:
    out.mkdir(parents=True)
    checked = pl.check_plugin(plugin)
    job = pl.Job(id="t", input=job_input, output_dir=out, seed=seed)
    result = checked.run(job, pl.validate_settings(checked, settings), pl.Progress())
    assert result.ok, result.error
    return result


@pytest.fixture
def images(tmp_path: Path) -> dict[str, Path]:
    paths = {}
    for name, colour in (("a", (200, 40, 40)), ("b", (40, 40, 200))):
        paths[name] = tmp_path / f"{name}.png"
        Image.new("RGB", (80, 60), colour).save(paths[name])
    paths["page"] = tmp_path / "page.png"
    draw_page().save(paths["page"])
    return paths


def test_every_role_has_a_fake_and_all_are_healthy() -> None:
    found = plugins()
    assert {pl.Role(pl.check_plugin(p).role) for p in found} == set(pl.Role)
    for p in found:
        checked = pl.check_plugin(p)
        assert checked.health().status is pl.HealthStatus.OK
        assert checked.id.split(".", 1)[1].startswith("fake-")
        assert pl.default_settings(checked) is not None  # every setting has a default
    assert len(ALL) == 9  # one per role, plus a second motion fake with a fixed native size


def test_segment_finds_the_cuts_in_reading_order(images: dict[str, Path], tmp_path: Path) -> None:
    result = run(FakeGutters(), pl.SegmentInput(page=images["page"]), tmp_path / "out")
    boxes = [tuple(c["box"]) for c in data(result)["cuts"]]
    expected = [(left, top, right - left, bottom - top) for left, top, right, bottom in CUT_BOXES]
    assert boxes == expected
    assert [p.name for p in result.outputs] == ["cut_01.png", "cut_02.png", "cut_03.png", "cut_04.png"]
    with Image.open(result.outputs[0]) as im:
        assert im.size == (260, 250)


def test_segment_left_to_right_and_blank_pages(images: dict[str, Path], tmp_path: Path) -> None:
    result = run(FakeGutters(), pl.SegmentInput(page=images["page"]), tmp_path / "ltr", right_to_left=False)
    assert [c["box"][0] for c in data(result)["cuts"]][:2] == [30, 310]
    blank = tmp_path / "blank.png"
    Image.new("RGB", (300, 300), "white").save(blank)
    assert run(FakeGutters(), pl.SegmentInput(page=blank), tmp_path / "blank").outputs == []


def test_preprocess_tones(images: dict[str, Path], tmp_path: Path) -> None:
    result = run(FakeTone(), pl.PreprocessInput(image=images["a"]), tmp_path / "out")
    with Image.open(result.outputs[0]) as im:
        pixel = im.convert("RGB").getpixel((5, 5))
        assert isinstance(pixel, tuple) and pixel[0] == pixel[1] == pixel[2] and im.size == (80, 60)


def test_prompt_template(images: dict[str, Path], tmp_path: Path) -> None:
    result = run(
        FakeTemplate(),
        pl.PromptInput(cut_a=images["a"], cut_b=images["b"]),
        tmp_path / "o",
        template="{a} | {b}",
    )
    assert data(result)["prompt"] == "a mid-tone reddish wide scene | a dark bluish wide scene"
    assert data(result)["negative_prompt"] == "text, speech bubble, watermark"
    assert data(result)[pl.DATA_GAP_CLASS] == "cut"  # red and blue: nothing in common


def test_prompt_template_classifies_gaps(images: dict[str, Path], tmp_path: Path) -> None:
    """near-identical cuts are one shot, a moderate change is large motion."""
    same = tmp_path / "same.png"
    Image.new("RGB", (80, 60), (205, 40, 40)).save(same)
    shifted = tmp_path / "shifted.png"
    Image.new("RGB", (80, 60), (200, 120, 40)).save(shifted)
    template = FakeTemplate()
    assert "gap_class" in template.capabilities
    for other, expected in ((same, "same-shot"), (shifted, "large-motion"), (images["b"], "cut")):
        result = run(template, pl.PromptInput(cut_a=images["a"], cut_b=other), tmp_path / other.stem)
        assert data(result)[pl.DATA_GAP_CLASS] == expected


def test_generate_is_deterministic_per_seed(images: dict[str, Path], tmp_path: Path) -> None:
    gen = pl.GenerateInput(cut_a=images["a"], cut_b=images["b"], prompt="x", count=3)
    first = run(FakeBlend(), gen, tmp_path / "s1", seed=5)
    again = run(FakeBlend(), gen, tmp_path / "s1b", seed=5)
    other = run(FakeBlend(), gen, tmp_path / "s2", seed=6)
    assert len(first.outputs) == 3 and first.seed == 5
    assert [p.read_bytes() for p in first.outputs] == [p.read_bytes() for p in again.outputs]
    assert first.outputs[0].read_bytes() != other.outputs[0].read_bytes()
    assert len(set(data(first)["weights"])) == 3


def test_generate_with_a_mask_changes_only_the_white_area(images: dict[str, Path], tmp_path: Path) -> None:
    mask = tmp_path / "mask.png"
    m = Image.new("L", (80, 60), 0)
    m.paste(255, (0, 0, 40, 60))
    m.save(mask)
    gen = pl.GenerateInput(cut_a=images["a"], cut_b=images["b"], mask=mask, base=images["a"])
    result = run(FakeBlend(), gen, tmp_path / "out")
    with Image.open(result.outputs[0]) as im:
        assert im.getpixel((70, 30)) == (200, 40, 40)  # outside the mask: the base
        assert im.getpixel((10, 30)) != (200, 40, 40)  # inside: regenerated


def test_evaluate_prefers_the_midpoint(images: dict[str, Path], tmp_path: Path) -> None:
    mid = tmp_path / "mid.png"
    Image.new("RGB", (80, 60), (120, 40, 120)).save(mid)
    good = run(
        FakeSimilarity(),
        pl.EvaluateInput(cut_a=images["a"], cut_b=images["b"], candidate=mid),
        tmp_path / "g",
    )
    bad = run(
        FakeSimilarity(),
        pl.EvaluateInput(cut_a=images["a"], cut_b=images["b"], candidate=images["a"]),
        tmp_path / "b",
    )
    assert data(good)["score"] > 0.95 > data(bad)["score"]
    assert data(good)["comment"] == "fits between the two cuts"


def test_motion_clip(images: dict[str, Path], tmp_path: Path) -> None:
    motion = pl.MotionInput(
        cut_a=images["a"], cut_b=images["b"], middle=(images["a"],), duration_frames=12, fps=24
    )
    result = run(FakeCrossfade(), motion, tmp_path / "out", max_width=40)
    with Image.open(result.outputs[0]) as clip:
        assert clip.size == (40, 30) and len(list(ImageSequence.Iterator(clip))) > 1
    assert data(result) == {
        "frames": 12,
        "fps": 24,
        "width": 40,
        "height": 30,
        "prompt": "",
        "intent": "",
        "time_sec": None,
    }


def test_fixed_size_motion_letterboxes_into_its_native_size(images: dict[str, Path], tmp_path: Path) -> None:
    plugin = FakeFixedSize()
    limits = pl.motion_limits(pl.check_plugin(plugin))
    assert limits is not None and limits.sizes == (pl.MotionSize(width=64, height=40),)
    motion = pl.MotionInput(cut_a=images["page"], cut_b=images["b"], duration_frames=16, fps=30)
    result = run(plugin, motion, tmp_path / "out", background=128)
    with Image.open(result.outputs[0]) as clip:
        assert clip.size == (64, 40) and len(list(ImageSequence.Iterator(clip))) == 16
        assert clip.convert("RGB").getpixel((0, 0)) == (128, 128, 128)  # a tall page leaves side bars
    assert data(result)["fps"] == 8  # the model's frame rate, not the asked 30
    again = run(plugin, motion, tmp_path / "again", background=128)
    assert again.outputs[0].read_bytes() == result.outputs[0].read_bytes()  # deterministic


def test_render_timeline(images: dict[str, Path], tmp_path: Path) -> None:
    timeline = tmp_path / "timeline.json"
    pl.RenderTimeline(
        items=[
            pl.TimelineEntry(image=images["a"], duration_frames=10),
            pl.TimelineEntry(image=images["b"], duration_frames=8, transition="fade"),
            pl.TimelineEntry(image=images["page"], duration_frames=12, motion="zoom_in"),
        ]
    ).write(timeline)
    result = run(
        FakeGifRender(),
        pl.RenderInput(timeline=timeline, width=90, height=160, fps=10),
        tmp_path / "o",
        fade_frames=4,
    )
    with Image.open(result.outputs[0]) as video:
        assert video.size == (90, 160)
        total = sum(frame.info["duration"] for frame in ImageSequence.Iterator(video))
    assert total == 3000  # 30 frames at 10 fps
    assert data(result)["frames"] == 30
    at_30fps = run(
        FakeGifRender(), pl.RenderInput(timeline=timeline, width=90, height=160, fps=30), tmp_path / "o30"
    )
    with Image.open(at_30fps.outputs[0]) as video:
        assert (
            sum(frame.info["duration"] for frame in ImageSequence.Iterator(video)) == 1000
        )  # 30 frames, 33.3 ms


def test_cancellation_is_honoured(images: dict[str, Path], tmp_path: Path) -> None:
    cancel = threading.Event()
    cancel.set()
    (tmp_path / "out").mkdir()
    job = pl.Job(
        id="c",
        input=pl.GenerateInput(cut_a=images["a"], cut_b=images["b"], count=4),
        output_dir=tmp_path / "out",
    )
    with pytest.raises(pl.Cancelled):
        FakeBlend().run(job, FakeBlend.settings_schema(), pl.Progress(cancel_event=cancel))


def test_generate_test_knobs_fail_and_wait(images: dict[str, Path], tmp_path: Path) -> None:
    gen = pl.GenerateInput(cut_a=images["a"], cut_b=images["b"], count=3)
    (tmp_path / "f").mkdir()
    reports: list[float] = []
    failed = FakeBlend().run(
        pl.Job(id="f", input=gen, output_dir=tmp_path / "f", seed=1),
        FakeBlend.settings_schema(fail="plugin offline"),
        pl.Progress(lambda f, m: reports.append(f)),
    )
    assert not failed.ok and failed.error == "plugin offline" and reports == [pytest.approx(1 / 3)]
    # a long wait still ends at once when the job is cancelled
    cancel = threading.Event()
    (tmp_path / "w").mkdir()
    timer = threading.Timer(0.1, cancel.set)
    timer.start()
    with pytest.raises(pl.Cancelled):
        FakeBlend().run(
            pl.Job(id="w", input=gen, output_dir=tmp_path / "w"),
            FakeBlend.settings_schema(step_delay_sec=10),
            pl.Progress(cancel_event=cancel),
        )
    # with cancel_delay_sec it winds down slowly after the cancel
    cancel.clear()
    (tmp_path / "s").mkdir()
    timer = threading.Timer(0.05, cancel.set)
    timer.start()
    started = time.monotonic()
    with pytest.raises(pl.Cancelled):
        FakeBlend().run(
            pl.Job(id="s", input=gen, output_dir=tmp_path / "s"),
            FakeBlend.settings_schema(step_delay_sec=10, cancel_delay_sec=0.3),
            pl.Progress(cancel_event=cancel),
        )
    assert time.monotonic() - started >= 0.3


def test_intent_reaches_prompt_generate_evaluate_and_motion(images: dict[str, Path], tmp_path: Path) -> None:
    intent = pl.Intent(
        description="she turns",
        steps=(pl.IntentStep(at=0.5, text="face shows"),),
        keep=("scarf",),
        avoid=("bubble",),
    )
    timing = pl.KeyTiming(time_sec=3, prev_time_sec=0, next_time_sec=4)
    prompt = run(
        FakeTemplate(),
        pl.PromptInput(cut_a=images["a"], cut_b=images["b"], intent=intent, timing=timing),
        tmp_path / "p",
    )
    assert "she turns" in data(prompt)["prompt"] and data(prompt)["negative_prompt"].endswith("bubble")
    assert data(prompt)["settings"] == {"spread": 0.3}  # keyed by FakeBlend's settings schema
    assert set(data(prompt)["settings"]) <= set(BlendSettings.model_fields)

    generate = pl.GenerateInput(
        cut_a=images["a"], cut_b=images["b"], intent=intent, timing=timing, references=(images["a"],)
    )
    late = run(FakeBlend(), generate, tmp_path / "g1", spread=0.0, noise=0.0)
    early = run(
        FakeBlend(),
        generate.model_copy(update={"timing": timing.model_copy(update={"time_sec": 1})}),
        tmp_path / "g2",
        spread=0.0,
        noise=0.0,
    )
    assert data(late)["weights"] == [0.75] and data(early)["weights"] == [0.25]
    assert data(late)["intent"].startswith("she turns") and data(late)["references"] == 1

    verdict = run(
        FakeSimilarity(),
        pl.EvaluateInput(cut_a=images["a"], cut_b=images["b"], candidate=images["a"], intent=intent),
        tmp_path / "e",
    )
    by_id = {r["id"]: r for r in data(verdict)[pl.DATA_CHECKLIST]}
    assert [by_id[i]["status"] for i in ("step:0", "keep:0", "avoid:0")] == ["missed", "unsure", "unsure"]
    assert all(pl.ChecklistResult.model_validate(r).reason for r in by_id.values())


def _solid_clip(path: Path, size: tuple[int, int], colours: list[tuple[int, int, int]]) -> Path:
    first, *rest = [Image.new("RGB", size, c) for c in colours]
    first.save(path, save_all=True, append_images=rest, duration=125, loop=0)
    return path


def test_render_timeline_v2_plays_an_image_a_clip_and_an_image(
    images: dict[str, Path], tmp_path: Path
) -> None:
    # A ToonCrafter-shaped clip (16:10 landscape) between two stills, in a 9:16 frame.
    colours = [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0)]
    clip = _solid_clip(tmp_path / "clip.gif", (64, 40), colours)
    timeline = tmp_path / "timeline.json"
    pl.RenderTimelineV2(
        items=[
            pl.ImageEntry(image=images["a"], duration_frames=5),
            pl.ClipEntry(
                clip=clip, duration_frames=8, frames=4, fps=8, width=64, height=40, source=("c001", "c002")
            ),
            pl.ImageEntry(image=images["b"], duration_frames=5),
        ]
    ).write(timeline)
    plugin = FakeGifRender()
    assert pl.render_problems(plugin.capabilities, pl.load_render_timeline(timeline)) == []
    result = run(plugin, pl.RenderInput(timeline=timeline, width=90, height=160, fps=10), tmp_path / "o")
    assert data(result)["frames"] == 18 and data(result)["clips"] == 1
    with Image.open(result.outputs[0]) as video:
        shown = [(frame.convert("RGB"), frame.info["duration"]) for frame in ImageSequence.Iterator(video)]
    assert sum(duration for _, duration in shown) == 1800
    # contain: the landscape clip sits in the middle of the tall frame, black above and below.
    clip_frames = shown[1:5]
    assert [frame.getpixel((45, 80)) for frame, _ in clip_frames] == colours  # stretched: 2 frames each
    assert [duration for _, duration in clip_frames] == [200] * 4
    assert all(frame.getpixel((45, 5)) == (0, 0, 0) for frame, _ in clip_frames)


def test_render_timeline_v2_clip_fit_region_backdrop_and_hold(
    images: dict[str, Path], tmp_path: Path
) -> None:
    clip = _solid_clip(tmp_path / "clip.gif", (64, 40), [(255, 0, 0), (0, 0, 255)])
    backdrop = tmp_path / "backdrop.png"
    Image.new("RGB", (90, 160), (0, 200, 0)).save(backdrop)
    timeline = tmp_path / "timeline.json"
    pl.RenderTimelineV2(
        items=[
            pl.ClipEntry(
                clip=clip,
                duration_frames=10,
                frames=2,
                fps=5,
                width=64,
                height=40,
                fit="cover",
                region=pl.ClipRegion(x=0, y=0.5, width=1, height=0.5),
                backdrop=backdrop,
                retime="hold",
            )
        ]
    ).write(timeline)
    result = run(
        FakeGifRender(), pl.RenderInput(timeline=timeline, width=90, height=160, fps=10), tmp_path / "o"
    )
    with Image.open(result.outputs[0]) as video:
        shown = [(frame.convert("RGB"), frame.info["duration"]) for frame in ImageSequence.Iterator(video)]
    # hold: 2 frames at 5 fps play for 0.4 s, then the last frame holds for the rest.
    assert [duration for _, duration in shown] == [200, 800]
    top, bottom = shown[0][0].getpixel((45, 20)), shown[0][0].getpixel((5, 150))
    assert top == (0, 200, 0)  # the backdrop above the region
    assert bottom == (255, 0, 0)  # cover fills the region edge to edge
    assert shown[1][0].getpixel((5, 150)) == (0, 0, 255)


def test_render_timeline_v2_refuses_a_clip_with_another_frame_count(
    images: dict[str, Path], tmp_path: Path
) -> None:
    clip = _solid_clip(tmp_path / "clip.gif", (64, 40), [(255, 0, 0), (0, 0, 255)])
    timeline = tmp_path / "timeline.json"
    pl.RenderTimelineV2(
        items=[pl.ClipEntry(clip=clip, duration_frames=4, frames=3, fps=8, width=64, height=40)]
    ).write(timeline)
    (tmp_path / "o").mkdir()
    job = pl.Job(
        id="t",
        input=pl.RenderInput(timeline=timeline, width=90, height=160, fps=10),
        output_dir=tmp_path / "o",
    )
    result = FakeGifRender().run(job, FakeGifRender.settings_schema(), pl.Progress())
    assert not result.ok and "has 2 frames, the timeline says 3" in (result.error or "")


def test_upscale_enlarges_every_frame_and_keeps_the_timing(tmp_path: Path) -> None:
    clip = _solid_clip(tmp_path / "clip.gif", (64, 40), [(255, 0, 0), (0, 255, 0), (0, 0, 255)])
    plugin = FakeLanczos()
    # Contain-fit of 64x40 into 1080x1920 is 1080x675; the factor is capped at 4 (256x160).
    result = run(plugin, pl.UpscaleInput(clip=clip, width=1080, height=675), tmp_path / "o")
    assert data(result)["frames"] == 3 and data(result)["fps"] == 8
    assert (data(result)["width"], data(result)["height"]) == (256, 160)
    with Image.open(result.outputs[0]) as big:
        frames = [frame.convert("RGB") for frame in ImageSequence.Iterator(big)]
    assert [f.size for f in frames] == [(256, 160)] * 3
    assert frames[1].getpixel((128, 80)) == (0, 255, 0)
    small = run(plugin, pl.UpscaleInput(clip=clip, width=96, height=60), tmp_path / "s", max_factor=2)
    assert (data(small)["width"], data(small)["height"]) == (96, 60)
    never_smaller = run(plugin, pl.UpscaleInput(clip=clip, width=32, height=20), tmp_path / "n")
    assert data(never_smaller)["width"] == 64
