"""Tests for komadirector-builtin plugins: contract, segmentation, bubble removal, and prompting."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, cast

import numpy as np
import pytest
from komadirector import plugins as pl
from PIL import Image, ImageDraw
from pydantic import ValidationError

from komadirector_builtin import (
    ALL,
    BubblesHeuristic,
    OpenCVSegment,
    TemplatePrompt,
    plugins,
)
from komadirector_builtin.detector import DetectorConfig, OpenCVPanelDetector
from komadirector_builtin.prompt import GAP_CLASS_OF_CATEGORY

GEN_MANGA_SCRIPT = Path(__file__).resolve().parent / "gen_manga_cuts.py"


def _data(result: pl.Result) -> dict[str, Any]:
    return cast(dict[str, Any], result.data)


def _run(plugin: Any, job_input: pl.JobInput, out: Path, **settings: Any) -> pl.Result:
    out.mkdir(parents=True, exist_ok=True)
    checked = pl.check_plugin(plugin)
    job = pl.Job(id="test-job", input=job_input, output_dir=out, seed=None)
    result = checked.run(job, pl.validate_settings(checked, settings), pl.Progress())
    assert result.ok, result.error
    return result


@pytest.fixture(scope="module")
def manga_dataset(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """Generate the synthetic manga pages and cuts once per test module."""
    out_dir = tmp_path_factory.mktemp("manga-synthetic")
    proc = subprocess.run(
        [sys.executable, str(GEN_MANGA_SCRIPT), "--out", str(out_dir)],
        capture_output=True,
        text=True,
        check=True,
    )
    manifest = json.loads((out_dir / "cuts.json").read_text(encoding="utf-8"))
    has_cjk_font = "no CJK font found" not in proc.stdout
    return {"dir": out_dir, "manifest": manifest, "has_cjk_font": has_cjk_font}


def test_gen_manga_cuts_default_output_is_in_repo_build_dir() -> None:
    """Default --out targets the gitignored <repo>/build/testdata/manga-synthetic folder."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("gen_manga_cuts", GEN_MANGA_SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    args = mod.parse_args([])
    expected = GEN_MANGA_SCRIPT.resolve().parents[3] / "build" / "testdata" / "manga-synthetic"
    assert args.out == expected
    assert args.seed == 7


@pytest.fixture
def simple_images(tmp_path: Path) -> dict[str, Path]:
    """Small monochrome, saturated color, and bubble-containing test images."""
    mono_a = tmp_path / "mono_a.png"
    mono_b = tmp_path / "mono_b.png"
    color_a = tmp_path / "color_a.png"
    color_b = tmp_path / "color_b.png"

    Image.new("RGB", (240, 180), (140, 140, 140)).save(mono_a)
    Image.new("RGB", (240, 180), (145, 145, 145)).save(mono_b)
    Image.new("RGB", (240, 180), (220, 40, 40)).save(color_a)
    Image.new("RGB", (240, 180), (40, 60, 220)).save(color_b)
    return {"mono_a": mono_a, "mono_b": mono_b, "color_a": color_a, "color_b": color_b}


def _draw_textured_scene_with_bubble(
    path: Path, *, with_bubble: bool = False, bubble_side: str = "right"
) -> None:
    """Create a deterministic scene with tone and silhouette, optionally overlaid with a speech bubble."""
    h, w = 500, 600
    yy, xx = np.mgrid[0:h, 0:w]
    sky = np.clip(160 + 20 * np.sin(xx / 45.0) + 15 * np.cos(yy / 40.0), 0, 255).astype(np.uint8)
    img = Image.fromarray(np.stack([sky, sky, sky], axis=-1))
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, 300, 600, 500], fill=(60, 60, 60))
    draw.ellipse([230, 160, 370, 390], fill=(100, 100, 100), outline=(0, 0, 0), width=5)
    if with_bubble:
        bx0, by0, bx1, by1 = (30, 30, 190, 190) if bubble_side == "left" else (410, 30, 570, 190)
        draw.ellipse([bx0, by0, bx1, by1], fill=(255, 255, 255), outline=(0, 0, 0), width=5)
        for col in range(bx0 + 40, bx1 - 30, 28):
            for row in range(by0 + 30, by1 - 30, 26):
                draw.rectangle([col, row, col + 13, row + 13], fill=(10, 10, 10))
    img.save(path)


def test_contract_health_and_entrypoint_discovery() -> None:
    found = plugins()
    assert len(found) == len(ALL) == 3
    assert {p.id for p in found} == {
        "segment.opencv",
        "preprocess.bubbles-heuristic",
        "prompt.template",
    }
    for plugin in found:
        checked = pl.check_plugin(plugin)
        assert checked.health().status is pl.HealthStatus.OK
        assert getattr(checked, "uses_seed", True) is False
        assert getattr(checked, "resource", None) == "cpu"
        assert pl.default_settings(checked) is not None
        schema = pl.settings_schema(checked)
        assert schema["type"] == "object"
        for prop in schema["properties"].values():
            assert prop.get("description")

    registry = pl.discover()
    for expected_id in ("segment.opencv", "preprocess.bubbles-heuristic", "prompt.template"):
        assert registry.get(expected_id) is not None


@pytest.mark.parametrize(
    ("plugin_cls", "bad_settings"),
    [
        (OpenCVSegment, {"unknown_key": 1}),
        (OpenCVSegment, {"reading_order": "ttb"}),
        (OpenCVSegment, {"min_panel_area_ratio": 0.0}),
        (OpenCVSegment, {"min_panel_area_ratio": 0.9}),
        (OpenCVSegment, {"gutter_fill": 0.5}),
        (OpenCVSegment, {"sort_tolerance": -1}),
        (BubblesHeuristic, {"extra_option": True}),
        (BubblesHeuristic, {"white_threshold": 100}),
        (BubblesHeuristic, {"dark_threshold": 250}),
        (BubblesHeuristic, {"inpaint_radius": 0}),
        (BubblesHeuristic, {"dilate_iterations": 15}),
        (TemplatePrompt, {"bad_field": "x"}),
        (TemplatePrompt, {"style": "sepia"}),
        (TemplatePrompt, {"continuous_max": -1}),
        (TemplatePrompt, {"soft_max": 65}),
        (TemplatePrompt, {"bubble_soft": 1.5}),
        (TemplatePrompt, {"bubble_hard": -0.2}),
    ],
)
def test_settings_validation_rejects_unknown_and_out_of_range(
    plugin_cls: type[pl.Plugin], bad_settings: dict[str, Any]
) -> None:
    checked = pl.check_plugin(plugin_cls())
    with pytest.raises(ValidationError):
        pl.validate_settings(checked, bad_settings)


def test_cancellation_is_honoured_for_all_plugins(simple_images: dict[str, Path], tmp_path: Path) -> None:
    cancel = threading.Event()
    cancel.set()
    progress = pl.Progress(cancel_event=cancel)

    cases: list[tuple[pl.Plugin, pl.JobInput]] = [
        (OpenCVSegment(), pl.SegmentInput(page=simple_images["mono_a"])),
        (BubblesHeuristic(), pl.PreprocessInput(image=simple_images["mono_a"])),
        (
            TemplatePrompt(),
            pl.PromptInput(cut_a=simple_images["mono_a"], cut_b=simple_images["mono_b"]),
        ),
    ]
    for index, (plugin, job_input) in enumerate(cases):
        out = tmp_path / f"cancel_{index}"
        out.mkdir()
        job = pl.Job(id=f"c-{index}", input=job_input, output_dir=out)
        with pytest.raises(pl.Cancelled):
            plugin.run(job, plugin.settings_schema(), progress)


def test_missing_input_returns_failure_result(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.png"
    cases: list[tuple[pl.Plugin, pl.JobInput]] = [
        (OpenCVSegment(), pl.SegmentInput(page=missing)),
        (BubblesHeuristic(), pl.PreprocessInput(image=missing)),
        (TemplatePrompt(), pl.PromptInput(cut_a=missing, cut_b=missing)),
    ]
    for index, (plugin, job_input) in enumerate(cases):
        out = tmp_path / f"fail_{index}"
        out.mkdir()
        job = pl.Job(id=f"f-{index}", input=job_input, output_dir=out)
        res = plugin.run(job, plugin.settings_schema(), pl.Progress())
        assert not res.ok and res.error


def test_unicode_paths_work_on_all_plugins(tmp_path: Path) -> None:
    uni_dir = tmp_path / "café_€"
    uni_dir.mkdir()
    page_path = uni_dir / "カット_ページ.png"
    page = Image.new("RGB", (600, 800), (255, 255, 255))
    draw = ImageDraw.Draw(page)
    draw.rectangle([40, 40, 560, 360], fill=(220, 220, 220), outline=(0, 0, 0), width=6)
    draw.rectangle([40, 420, 560, 760], fill=(200, 200, 200), outline=(0, 0, 0), width=6)
    page.save(page_path)

    seg_res = _run(OpenCVSegment(), pl.SegmentInput(page=page_path), uni_dir / "seg_out")
    assert len(seg_res.outputs) == 2

    prep_res = _run(BubblesHeuristic(), pl.PreprocessInput(image=seg_res.outputs[0]), uni_dir / "prep_out")
    assert prep_res.outputs[0].is_file()

    prompt_res = _run(
        TemplatePrompt(),
        pl.PromptInput(cut_a=seg_res.outputs[0], cut_b=seg_res.outputs[1]),
        uni_dir / "prompt_out",
    )
    assert _data(prompt_res)["prompt"]


@pytest.mark.parametrize("page_index", [0, 1])
def test_segment_synthetic_manga_pages_rtl(
    manga_dataset: dict[str, Any], tmp_path: Path, page_index: int
) -> None:
    manga_dir: Path = manga_dataset["dir"]
    page_manifest = manga_dataset["manifest"]["pages"][page_index]
    page_path = manga_dir / page_manifest["file"]

    result = _run(OpenCVSegment(), pl.SegmentInput(page=page_path), tmp_path / f"p{page_index + 1}")
    cuts = _data(result)["cuts"]
    expected_panels = page_manifest["panels"]

    assert _data(result)["reading_order"] == "rtl"
    assert len(cuts) == len(expected_panels) == 4
    assert [p.name for p in result.outputs] == [f"cut_{i + 1:02d}.png" for i in range(4)]

    for cut, output_path, expected in zip(cuts, result.outputs, expected_panels, strict=True):
        assert cut["file"] == output_path.name
        assert cut["region"] == 0
        x0, y0, x1, y1 = expected["box"]
        exp_box = (x0, y0, x1 - x0, y1 - y0)
        got_x, got_y, got_w, got_h = cut["box"]
        assert abs(got_x - exp_box[0]) <= 8
        assert abs(got_y - exp_box[1]) <= 8
        assert abs(got_w - exp_box[2]) <= 12
        assert abs(got_h - exp_box[3]) <= 12
        with Image.open(output_path) as crop_img:
            assert crop_img.size == (got_w, got_h)


def test_segment_two_page_spread_rtl_and_ltr(tmp_path: Path) -> None:
    spread_path = tmp_path / "spread.png"
    img = Image.new("RGB", (1400, 900), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    # Left page panels (x = 60..620) and right page panels (x = 780..1340), gutter at 620..780
    panel_rects = [
        (60, 60, 620, 420),
        (60, 480, 620, 840),
        (780, 60, 1340, 420),
        (780, 480, 1340, 840),
    ]
    for rect in panel_rects:
        draw.rectangle(rect, fill=(210, 210, 210), outline=(0, 0, 0), width=6)
    img.save(spread_path)

    rtl = _run(
        OpenCVSegment(),
        pl.SegmentInput(page=spread_path),
        tmp_path / "rtl",
        reading_order="rtl",
        split_spreads=True,
    )
    rtl_cuts = _data(rtl)["cuts"]
    assert len(rtl_cuts) == 4
    assert [c["region"] for c in rtl_cuts] == [0, 0, 1, 1]
    assert rtl_cuts[0]["box"][0] > 700 and rtl_cuts[1]["box"][0] > 700
    assert rtl_cuts[2]["box"][0] < 650 and rtl_cuts[3]["box"][0] < 650
    assert rtl_cuts[0]["box"][1] < rtl_cuts[1]["box"][1]

    ltr = _run(
        OpenCVSegment(),
        pl.SegmentInput(page=spread_path),
        tmp_path / "ltr",
        reading_order="ltr",
        split_spreads=True,
    )
    ltr_cuts = _data(ltr)["cuts"]
    assert len(ltr_cuts) == 4
    assert [c["region"] for c in ltr_cuts] == [0, 0, 1, 1]
    assert ltr_cuts[0]["box"][0] < 650 and ltr_cuts[1]["box"][0] < 650
    assert ltr_cuts[2]["box"][0] > 700 and ltr_cuts[3]["box"][0] > 700

    unsplit = _run(
        OpenCVSegment(),
        pl.SegmentInput(page=spread_path),
        tmp_path / "unsplit",
        reading_order="rtl",
        split_spreads=False,
    )
    unsplit_cuts = _data(unsplit)["cuts"]
    assert [c["region"] for c in unsplit_cuts] == [0, 0, 0, 0]
    assert unsplit_cuts[0]["box"][0] > 700 and unsplit_cuts[1]["box"][0] < 650
    assert unsplit_cuts[2]["box"][0] > 700 and unsplit_cuts[3]["box"][0] < 650


def test_segment_slanted_polygon_dark_page_and_blank_fallback(tmp_path: Path) -> None:
    # Slanted quadrilateral panel -> polygon included
    slanted_path = tmp_path / "slanted.png"
    slanted = Image.new("RGB", (600, 800), (255, 255, 255))
    sdraw = ImageDraw.Draw(slanted)
    sdraw.polygon([(60, 80), (540, 140), (520, 420), (60, 340)], fill=(200, 200, 200), outline=(0, 0, 0))
    sdraw.line([(60, 80), (540, 140), (520, 420), (60, 340), (60, 80)], fill=(0, 0, 0), width=6)
    sdraw.rectangle([60, 460, 540, 740], fill=(200, 200, 200), outline=(0, 0, 0), width=6)
    slanted.save(slanted_path)

    slanted_res = _run(OpenCVSegment(), pl.SegmentInput(page=slanted_path), tmp_path / "slanted_out")
    cuts = _data(slanted_res)["cuts"]
    assert len(cuts) == 2
    assert "polygon" in cuts[0] and len(cuts[0]["polygon"]) >= 3
    assert "polygon" not in cuts[1]

    # Dark flashback page (border_median < 40) -> detects light panels on black gutter
    dark_path = tmp_path / "dark.png"
    dark = Image.new("RGB", (600, 800), (10, 10, 10))
    ddraw = ImageDraw.Draw(dark)
    ddraw.rectangle([50, 50, 550, 370], fill=(220, 220, 220), outline=(255, 255, 255), width=5)
    ddraw.rectangle([50, 430, 550, 750], fill=(210, 210, 210), outline=(255, 255, 255), width=5)
    dark.save(dark_path)
    dark_res = _run(OpenCVSegment(), pl.SegmentInput(page=dark_path), tmp_path / "dark_out")
    assert len(_data(dark_res)["cuts"]) == 2

    # Blank white page -> coverage fallback produces 1 full-page panel
    blank = np.full((400, 300, 3), 255, dtype=np.uint8)
    fallback = OpenCVPanelDetector(DetectorConfig()).detect(blank)
    assert len(fallback) == 1 and fallback[0].bbox == (0, 0, 300, 400)


def test_preprocess_bubbles_on_synthetic_cuts_and_clean_image(
    manga_dataset: dict[str, Any], tmp_path: Path
) -> None:
    manga_dir: Path = manga_dataset["dir"]

    # Always verify deterministic drawn bubble removal regardless of system CJK fonts
    drawn_bubble = tmp_path / "drawn_bubble.png"
    _draw_textured_scene_with_bubble(drawn_bubble, with_bubble=True)
    drawn_res = _run(BubblesHeuristic(), pl.PreprocessInput(image=drawn_bubble), tmp_path / "drawn_out")
    assert drawn_res.outputs[0].name == "drawn_bubble_clean.png"
    assert _data(drawn_res)["bubble_pixel_ratio"] > 0.0
    with Image.open(drawn_bubble) as src, Image.open(drawn_res.outputs[0]) as dst:
        assert dst.size == src.size

    # Verify c003.png and c005.png from synthetic manga generator
    for name in ("c003", "c005"):
        cut_path = manga_dir / "cuts" / f"{name}.png"
        res = _run(BubblesHeuristic(), pl.PreprocessInput(image=cut_path), tmp_path / f"prep_{name}")
        assert res.outputs[0].name == f"{name}_clean.png"
        with Image.open(cut_path) as src, Image.open(res.outputs[0]) as dst:
            assert dst.size == src.size
        if manga_dataset["has_cjk_font"]:
            assert _data(res)["bubble_pixel_ratio"] > 0.0

    # Clean bubble-free scene stays valid with zero bubble ratio
    clean_scene = tmp_path / "clean_scene.png"
    _draw_textured_scene_with_bubble(clean_scene, with_bubble=False)
    clean_res = _run(BubblesHeuristic(), pl.PreprocessInput(image=clean_scene), tmp_path / "clean_out")
    assert _data(clean_res)["bubble_pixel_ratio"] == 0.0
    with Image.open(clean_scene) as src, Image.open(clean_res.outputs[0]) as dst:
        assert dst.size == src.size


def test_prompt_template_on_manga_cuts_color_extra_tags_and_ignore_bubbles(
    manga_dataset: dict[str, Any], simple_images: dict[str, Path], tmp_path: Path
) -> None:
    manga_dir: Path = manga_dataset["dir"]
    cuts = [manga_dir / "cuts" / f"c{i:03d}.png" for i in range(1, 9)]
    for i in range(len(cuts) - 1):
        res = _run(
            TemplatePrompt(),
            pl.PromptInput(cut_a=cuts[i], cut_b=cuts[i + 1]),
            tmp_path / f"pair_{i}",
        )
        d = _data(res)
        assert d["category"] in {"continuous", "soft", "hard"}
        assert d["gap_class"] == GAP_CLASS_OF_CATEGORY[d["category"]]  #
        assert 0 <= d["similarity"] <= 64
        assert 0.0 <= d["bubble_change"] <= 1.0
        assert d["style"] == "monochrome"
        assert "monochrome" in d["prompt"]
        assert "transition" not in d["prompt"]
        assert d["negative_prompt"]

    # Color detection & extra_tags
    color_res = _run(
        TemplatePrompt(),
        pl.PromptInput(cut_a=simple_images["color_a"], cut_b=simple_images["color_b"]),
        tmp_path / "color",
        extra_tags="1girl, school rooftop, golden hour",
    )
    cd = _data(color_res)
    assert cd["style"] == "color"
    assert "full color" in cd["prompt"]
    assert "1girl, school rooftop, golden hour" in cd["prompt"]

    # ignore_bubbles=True masks out speech bubbles before pHash comparison
    scene_left_bubble = tmp_path / "scene_a.png"
    scene_right_bubble = tmp_path / "scene_b.png"
    _draw_textured_scene_with_bubble(scene_left_bubble, with_bubble=True, bubble_side="left")
    _draw_textured_scene_with_bubble(scene_right_bubble, with_bubble=True, bubble_side="right")

    ignored = _run(
        TemplatePrompt(),
        pl.PromptInput(cut_a=scene_left_bubble, cut_b=scene_right_bubble),
        tmp_path / "ign_true",
        ignore_bubbles=True,
    )
    raw = _run(
        TemplatePrompt(),
        pl.PromptInput(cut_a=scene_left_bubble, cut_b=scene_right_bubble),
        tmp_path / "ign_false",
        ignore_bubbles=False,
    )
    assert _data(ignored)["bubble_change"] > 0.0
    assert _data(ignored)["similarity"] < _data(raw)["similarity"]


def test_analyze_pair_does_not_double_dilate_bubble_masks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import cv2

    from komadirector_builtin import boundary
    from komadirector_builtin._images import load_bgr
    from komadirector_builtin.bubbles import find_bubbles

    scene_a_path = tmp_path / "scene_a.png"
    scene_b_path = tmp_path / "scene_b.png"
    _draw_textured_scene_with_bubble(scene_a_path, with_bubble=True, bubble_side="left")
    _draw_textured_scene_with_bubble(scene_b_path, with_bubble=True, bubble_side="right")
    image_a = load_bgr(scene_a_path)
    image_b = load_bgr(scene_b_path)

    expected_a = find_bubbles(image_a)
    expected_b = find_bubbles(image_b)
    assert cv2.countNonZero(expected_a) > 0
    assert cv2.countNonZero(expected_b) > 0
    double_dilated_a = cv2.dilate(expected_a, np.ones((5, 5), np.uint8), iterations=2)
    assert cv2.countNonZero(double_dilated_a) > cv2.countNonZero(expected_a)

    seen_masks: list[np.ndarray[Any, np.dtype[np.uint8]] | None] = []
    real_phash = boundary.phash

    def spy_phash(
        image: np.ndarray[Any, np.dtype[np.uint8]],
        bubble_mask: np.ndarray[Any, np.dtype[np.uint8]] | None = None,
    ) -> np.ndarray[Any, np.dtype[np.bool_]]:
        seen_masks.append(None if bubble_mask is None else bubble_mask.copy())
        return real_phash(image, bubble_mask)

    monkeypatch.setattr(boundary, "phash", spy_phash)

    analysis = boundary.analyze_pair(image_a, image_b, ignore_bubbles=True)
    assert len(seen_masks) == 2
    assert seen_masks[0] is not None and np.array_equal(seen_masks[0], expected_a)
    assert seen_masks[1] is not None and np.array_equal(seen_masks[1], expected_b)
    expected_sim = int(np.count_nonzero(real_phash(image_a, expected_a) != real_phash(image_b, expected_b)))
    assert analysis.similarity == expected_sim

    seen_masks.clear()
    boundary.analyze_pair(image_a, image_b, ignore_bubbles=False)
    assert seen_masks == [None, None]


def test_find_bubbles_roi_matches_full_frame_reference_on_complex_contours() -> None:
    import cv2

    from komadirector_builtin import bubbles

    img = np.full((600, 800), 140, dtype=np.uint8)
    # Border-touching bubbles at opposite image corners
    cv2.rectangle(img, (0, 0), (130, 110), 255, -1)
    cv2.rectangle(img, (20, 20), (95, 55), 20, -1)
    cv2.rectangle(img, (670, 490), (799, 599), 255, -1)
    cv2.rectangle(img, (700, 520), (775, 560), 20, -1)
    # Concave L-shape bubble whose bounding box also encloses a plain white non-bubble
    l_pts = np.array([[180, 90], [390, 90], [390, 160], [260, 160], [260, 310], [180, 310]], dtype=np.int32)
    cv2.fillPoly(img, [l_pts], 255)
    cv2.rectangle(img, (200, 105), (355, 140), 10, -1)
    cv2.rectangle(img, (285, 185), (380, 300), 255, -1)  # zero dark pixels -> must stay unmasked
    # Two overlapping rotated ellipses with lettering
    cv2.ellipse(img, (520, 360), (110, 40), 35, 0, 360, 255, -1)
    cv2.circle(img, (520, 360), 18, 15, -1)
    cv2.ellipse(img, (600, 320), (95, 35), -40, 0, 360, 255, -1)
    cv2.circle(img, (600, 320), 16, 15, -1)

    def reference_full_frame(gray: np.ndarray[Any, np.dtype[np.uint8]], dilate_iterations: int) -> Any:
        area = float(gray.shape[0] * gray.shape[1])
        _, white = cv2.threshold(gray, bubbles.DEFAULT_WHITE_THRESHOLD, 255, cv2.THRESH_BINARY)
        kernel = np.ones((bubbles._MORPH_SIZE, bubbles._MORPH_SIZE), np.uint8)
        white_clean = cv2.morphologyEx(white, cv2.MORPH_OPEN, kernel)
        white_clean = cv2.morphologyEx(white_clean, cv2.MORPH_CLOSE, kernel)
        _, dark = cv2.threshold(gray, bubbles.DEFAULT_DARK_THRESHOLD, 255, cv2.THRESH_BINARY_INV)
        expected = np.zeros_like(gray)
        contours, _ = cv2.findContours(white_clean, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for contour in contours:
            contour_arr = np.asarray(contour, dtype=np.int32)
            blob_area = float(cv2.contourArea(contour_arr))
            if not bubbles._MIN_AREA_RATIO <= blob_area / area <= bubbles._MAX_AREA_RATIO:
                continue
            blob = np.zeros_like(gray)
            cv2.drawContours(blob, [contour_arr], -1, (255,), thickness=cv2.FILLED)
            density = cv2.countNonZero(cv2.bitwise_and(dark, blob)) / blob_area
            if bubbles._DENSITY_RANGE[0] <= density <= bubbles._DENSITY_RANGE[1]:
                expected = cv2.bitwise_or(expected, blob)
        if dilate_iterations > 0:
            expected = cv2.dilate(expected, np.ones((5, 5), np.uint8), iterations=dilate_iterations)
        return np.asarray(expected, dtype=np.uint8)

    for dilate_iterations in (0, 2):
        got = bubbles.find_bubbles(img, dilate_iterations=dilate_iterations)
        expected = reference_full_frame(img, dilate_iterations)
        assert cv2.countNonZero(got) > 0
        assert np.array_equal(got, expected)

    # Empty (bubble-free) frame returns all-zero uint8 mask
    empty = np.full((200, 300), 120, dtype=np.uint8)
    empty_mask = bubbles.find_bubbles(empty)
    assert empty_mask.shape == empty.shape and empty_mask.dtype == np.uint8
    assert cv2.countNonZero(empty_mask) == 0


def test_find_bubbles_uses_contour_roi_instead_of_full_frame_buffers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import cv2

    from komadirector_builtin import bubbles

    img = np.full((600, 800), 120, dtype=np.uint8)
    for row in range(3):
        for col in range(4):
            cx, cy = 100 + col * 190, 100 + row * 190
            cv2.ellipse(img, (cx, cy), (45, 35), 0, 0, 360, 255, -1)
            if (row + col) % 2 == 0:
                cv2.rectangle(img, (cx - 18, cy - 12), (cx + 18, cy + 12), 10, -1)

    draw_shapes: list[tuple[int, ...]] = []
    and_shapes: list[tuple[int, ...]] = []
    real_draw = cv2.drawContours
    real_and = cv2.bitwise_and

    def spy_draw(image: Any, *args: Any, **kwargs: Any) -> Any:
        draw_shapes.append(tuple(image.shape))
        return real_draw(image, *args, **kwargs)

    def spy_and(src1: Any, src2: Any, *args: Any, **kwargs: Any) -> Any:
        and_shapes.append(tuple(src1.shape))
        return real_and(src1, src2, *args, **kwargs)

    monkeypatch.setattr(cv2, "drawContours", spy_draw)
    monkeypatch.setattr(cv2, "bitwise_and", spy_and)

    mask = bubbles.find_bubbles(img)
    assert cv2.countNonZero(mask) > 0
    assert len(draw_shapes) == 12
    assert len(and_shapes) == 12
    assert all(h < 120 and w < 120 for h, w in draw_shapes)
    assert all(h < 120 and w < 120 for h, w in and_shapes)


def test_discovery_and_health_do_not_import_cv2_or_numpy(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, komadirector_builtin; "
                "assert all(p.health().status.value == 'ok' for p in komadirector_builtin.plugins()); "
                "assert 'cv2' not in sys.modules and 'numpy' not in sys.modules"
            ),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.returncode == 0

    monkeypatch.setattr(
        "importlib.util.find_spec",
        lambda name: None if name in {"cv2", "numpy"} else object(),
    )
    for plugin in plugins():
        assert plugin.health().status is pl.HealthStatus.UNAVAILABLE


def test_find_bubbles_keeps_edge_bubbles_and_analyze_pair_does_not_redilate() -> None:
    """per-contour work uses the bounding box (edge bubbles included); masks are dilated once."""
    import cv2

    from komadirector_builtin.bubbles import find_bubbles

    image = np.full((240, 320, 3), 90, np.uint8)
    for center, text, org in (((80, 70), "HI", (55, 80)), ((290, 215), "OK", (255, 225))):
        cv2.ellipse(image, center, (50, 35), 0, 0, 360, (255, 255, 255), -1)
        cv2.putText(image, text, org, cv2.FONT_HERSHEY_SIMPLEX, 1.4, (0, 0, 0), 3)

    raw = find_bubbles(image, dilate_iterations=0)
    assert raw.shape == image.shape[:2]
    assert raw[70, 40] == 255  # inside the first bubble, away from the lettering
    assert raw[215, 270] == 255  # the bubble cut by the frame edge is found too
    assert raw[10, 200] == 0
    grown = find_bubbles(image)
    assert cv2.countNonZero(grown) > cv2.countNonZero(raw)
    assert np.all(grown[raw == 255] == 255)


def test_template_prompt_uses_the_authors_intent(simple_images: dict[str, Path], tmp_path: Path) -> None:
    assert "intent" in TemplatePrompt.capabilities
    intent = pl.Intent(description="she turns around", avoid=("bubble",))
    plain = _run(
        TemplatePrompt(),
        pl.PromptInput(cut_a=simple_images["mono_a"], cut_b=simple_images["mono_b"]),
        tmp_path / "p",
    )
    withintent = _run(
        TemplatePrompt(),
        pl.PromptInput(cut_a=simple_images["mono_a"], cut_b=simple_images["mono_b"], intent=intent),
        tmp_path / "i",
    )
    assert withintent.data["prompt"] == f"{plain.data['prompt']}, she turns around, Avoid: bubble"
    assert str(withintent.data["negative_prompt"]).endswith(", bubble")


def _make_background(kind: str, width: int, height: int) -> np.ndarray[Any, np.dtype[np.uint8]]:
    """Build a deterministic plain, graded, or lightly textured BGR background."""
    if kind == "plain":
        bg = np.empty((height, width, 3), dtype=np.uint8)
        bg[:, :] = (210, 175, 130)
        return bg
    yy = np.linspace(0.0, 1.0, height, dtype=np.float32)[:, None]
    base = np.stack(
        [
            np.clip(220.0 - 25.0 * yy, 0, 255),
            np.clip(165.0 + 40.0 * yy, 0, 255),
            np.clip(110.0 + 75.0 * yy, 0, 255),
        ],
        axis=-1,
    )
    graded = np.broadcast_to(base, (height, width, 3)).astype(np.uint8).copy()
    if kind == "graded":
        return graded
    rng = np.random.default_rng(42)
    gy, gx = np.mgrid[0:height, 0:width].astype(np.float32)
    wave = 8.0 * np.sin(gx / 35.0) + 6.0 * np.cos(gy / 28.0)
    noise = rng.normal(0.0, 3.0, size=(height, width)).astype(np.float32)
    textured = np.clip(graded.astype(np.float32) + (wave + noise)[..., None], 0, 255)
    return np.asarray(textured, dtype=np.uint8)


def _draw_outlined_bubble(
    bg_bgr: np.ndarray[Any, np.dtype[np.uint8]],
    *,
    cx: int,
    cy: int,
    rx: int,
    ry: int,
    outline_width: int = 3,
    soft_edge: bool = False,
    line_behind: bool = False,
) -> tuple[
    np.ndarray[Any, np.dtype[np.uint8]],
    np.ndarray[Any, np.dtype[np.uint8]],
    np.ndarray[Any, np.dtype[np.uint8]],
]:
    """Overlay a drawn speech bubble on a copy of ``bg_bgr`` and return (image, reference, gt_mask)."""
    import cv2
    from PIL import ImageFilter

    h, w = bg_bgr.shape[:2]
    ref = bg_bgr.copy()
    if line_behind:
        cv2.line(ref, (0, cy - ry // 2), (w - 1, cy + ry // 2), (30, 30, 30), max(2, outline_width))

    scale = 4 if soft_edge else 1
    pil_bg = Image.fromarray(cv2.cvtColor(ref, cv2.COLOR_BGR2RGB))
    overlay = Image.new("RGBA", (w * scale, h * scale), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    ow = max(1, outline_width * scale)
    scx, scy, srx, sry = cx * scale, cy * scale, rx * scale, ry * scale

    odraw.ellipse(
        [scx - srx, scy - sry, scx + srx, scy + sry],
        fill=(255, 255, 255, 255),
        outline=(0, 0, 0, 255),
        width=ow,
    )
    step_x = max(10, int(srx * 0.28))
    step_y = max(10, int(sry * 0.28))
    bw = max(4, int(step_x * 0.45))
    bh = max(4, int(step_y * 0.45))
    for y in range(scy - int(sry * 0.45), scy + int(sry * 0.45) - bh + 1, step_y):
        for x in range(scx - int(srx * 0.55), scx + int(srx * 0.55) - bw + 1, step_x):
            odraw.rectangle([x, y, x + bw, y + bh], fill=(15, 15, 15, 255))

    if soft_edge:
        overlay = overlay.filter(ImageFilter.GaussianBlur(radius=1.5))
        overlay = overlay.resize((w, h), Image.Resampling.LANCZOS)

    alpha = np.asarray(overlay.split()[3], dtype=np.uint8)
    gt_mask = (alpha > 10).astype(np.uint8) * 255
    pil_bg.paste(overlay, (0, 0), overlay)
    rgb_arr = np.asarray(pil_bg, dtype=np.uint8)
    with_bubble = np.asarray(cv2.cvtColor(rgb_arr, cv2.COLOR_RGB2BGR), dtype=np.uint8)
    return with_bubble, ref, gt_mask


def _smear_metrics(
    cleaned: np.ndarray[Any, np.dtype[np.uint8]],
    ref: np.ndarray[Any, np.dtype[np.uint8]],
    gt_mask: np.ndarray[Any, np.dtype[np.uint8]],
) -> tuple[float, float, float]:
    """Return (inside_mae, dark_p95, far_max) against the bubble-free reference."""
    import cv2

    diff = np.abs(cleaned.astype(np.float32) - ref.astype(np.float32))
    inside = gt_mask > 0
    roi = cv2.dilate(gt_mask, np.ones((15, 15), np.uint8), iterations=1) > 0
    far = ~roi
    signed = ref.astype(np.float32) - cleaned.astype(np.float32)
    in_mae = float(diff[inside].mean())
    dark_p95 = float(np.percentile(signed[roi].max(axis=-1), 95))
    far_max = float(diff[far].max()) if far.any() else 0.0
    return in_mae, dark_p95, far_max


@pytest.mark.parametrize("bg_kind", ["plain", "graded", "textured"])
@pytest.mark.parametrize(
    ("variant", "size"),
    [
        ("thin", (480, 360)),
        ("thick", (480, 360)),
        ("soft", (480, 360)),
        ("edge", (480, 360)),
        ("overline", (480, 360)),
        ("thick", (1200, 900)),
        ("soft", (1200, 900)),
        ("edge", (1200, 900)),
    ],
)
def test_bubble_removal_does_not_leave_dark_smear(bg_kind: str, variant: str, size: tuple[int, int]) -> None:
    """Removing outlined bubbles (thin, thick, soft, edge, overline) leaves no dark smear."""
    from komadirector_builtin.bubbles import clean_image, find_bubbles

    w, h = size
    large = w >= 1000
    bg = _make_background(bg_kind, w, h)
    cx, cy, rx, ry = w // 2, int(h * 0.42), w // 6, h // 6
    ow_thin = 4 if large else 2
    ow_thick = 12 if large else 7

    kwargs: dict[str, Any] = {"cx": cx, "cy": cy, "rx": rx, "ry": ry, "outline_width": ow_thin}
    if variant == "thick":
        kwargs["outline_width"] = ow_thick
    elif variant == "soft":
        kwargs["outline_width"] = ow_thin + 2
        kwargs["soft_edge"] = True
    elif variant == "edge":
        kwargs["cx"] = int(rx * 0.75)  # cut by the picture edge, lettering is not
        kwargs["outline_width"] = ow_thin + 1
    elif variant == "overline":
        kwargs["outline_width"] = ow_thin + 1
        kwargs["line_behind"] = True

    img, ref, gt_mask = _draw_outlined_bubble(bg, **kwargs)
    src_copy = img.copy()

    mask = find_bubbles(img)
    cleaned = clean_image(img, mask)

    assert np.array_equal(img, src_copy)
    in_mae, dark_p95, far_max = _smear_metrics(cleaned, ref, gt_mask)

    mae_limit = 22.0 if variant == "overline" else (18.0 if large else 15.0)
    dark_limit = 35.0 if bg_kind == "textured" else 25.0
    assert in_mae < mae_limit, f"{bg_kind}/{variant}/{size}: in_mae={in_mae:.2f} >= {mae_limit}"
    assert dark_p95 < dark_limit, f"{bg_kind}/{variant}/{size}: dark_p95={dark_p95:.1f} >= {dark_limit}"
    assert far_max == 0.0, f"{bg_kind}/{variant}/{size}: modified pixels away from bubble (far_max={far_max})"


def test_bubble_removal_preserves_nearby_face_line_non_bubbles_and_half_page() -> None:
    """Nearby face/line, non-bubble white areas, bubble-free scenes, and half-page bubbles behave safely."""
    import cv2

    from komadirector_builtin.bubbles import clean_image, find_bubbles

    # 1. Bubble 3px away from a drawn character face -> bubble cleaned, face untouched
    bg = _make_background("graded", 600, 450)
    face_mask = np.zeros((450, 600), dtype=np.uint8)
    cv2.ellipse(bg, (170, 210), (105, 115), 0, 0, 360, (15, 15, 15), -1)
    cv2.ellipse(face_mask, (170, 210), (105, 115), 0, 0, 360, 255, -1)
    cv2.ellipse(bg, (170, 235), (80, 90), 0, 0, 360, (195, 210, 225), -1)
    cv2.ellipse(bg, (170, 235), (80, 90), 0, 0, 360, (10, 10, 10), 3)
    cv2.circle(bg, (142, 220), 10, (15, 15, 15), -1)
    cv2.circle(bg, (198, 220), 10, (15, 15, 15), -1)
    face_ref = bg.copy()
    face_img, _, face_gt = _draw_outlined_bubble(bg, cx=376, cy=180, rx=95, ry=70, outline_width=6)
    face_clean = clean_image(face_img, find_bubbles(face_img))
    face_diff = np.abs(
        face_clean[face_mask > 0].astype(np.float32) - face_ref[face_mask > 0].astype(np.float32)
    )
    face_mae = float(face_diff.mean())
    bub_mae, bub_dark95, _ = _smear_metrics(face_clean, face_ref, face_gt)
    assert face_mae == 0.0
    assert bub_mae < 15.0 and bub_dark95 < 25.0

    # 2. Bubble 5px away from a parallel black line -> line untouched
    line_bg = _make_background("plain", 500, 380)
    line_mask = np.zeros((380, 500), dtype=np.uint8)
    cv2.line(line_bg, (40, 255), (460, 255), (15, 15, 15), 4)
    cv2.line(line_mask, (40, 255), (460, 255), 255, 6)
    line_ref = line_bg.copy()
    line_img, _, line_gt = _draw_outlined_bubble(line_bg, cx=250, cy=180, rx=90, ry=65, outline_width=6)
    line_clean = clean_image(line_img, find_bubbles(line_img))
    line_diff = np.abs(
        line_clean[line_mask > 0].astype(np.float32) - line_ref[line_mask > 0].astype(np.float32)
    )
    line_mae = float(line_diff.mean())
    lb_mae, lb_dark95, _ = _smear_metrics(line_clean, line_ref, line_gt)
    assert line_mae == 0.0
    assert lb_mae < 15.0 and lb_dark95 < 25.0

    # 3. White areas that are not bubbles (cloud, empty box, sparse dot) -> unmasked
    non_bub = _make_background("graded", 600, 450)
    cv2.ellipse(non_bub, (160, 120), (80, 45), 0, 0, 360, (255, 255, 255), -1)
    cv2.ellipse(non_bub, (160, 120), (80, 45), 0, 0, 360, (0, 0, 0), 4)
    cv2.rectangle(non_bub, (350, 80), (520, 200), (255, 255, 255), -1)
    cv2.rectangle(non_bub, (350, 80), (520, 200), (0, 0, 0), 4)
    cv2.circle(non_bub, (300, 330), 65, (255, 255, 255), -1)
    cv2.circle(non_bub, (300, 330), 65, (0, 0, 0), 4)
    cv2.circle(non_bub, (300, 330), 4, (10, 10, 10), -1)
    assert cv2.countNonZero(find_bubbles(non_bub)) == 0

    # 4. Pictures without a bubble -> unmasked and byte-for-byte identical
    for kind in ("plain", "graded", "textured"):
        empty = _make_background(kind, 400, 300)
        empty_mask = find_bubbles(empty)
        assert cv2.countNonZero(empty_mask) == 0
        assert np.array_equal(clean_image(empty, empty_mask), empty)

    # 5. Half-picture bubble (~45% area) is cleaned without dark smear; >50% stays unmasked
    half_bg = _make_background("graded", 800, 600)
    scale_45 = (0.45 / np.pi) ** 0.5
    h_img, h_ref, h_gt = _draw_outlined_bubble(
        half_bg, cx=400, cy=300, rx=int(800 * scale_45), ry=int(600 * scale_45), outline_width=8
    )
    h_clean = clean_image(h_img, find_bubbles(h_img))
    h_mae, h_dark95, _ = _smear_metrics(h_clean, h_ref, h_gt)
    assert h_mae < 20.0 and h_dark95 < 25.0

    scale_55 = (0.55 / np.pi) ** 0.5
    over_img, _, _ = _draw_outlined_bubble(
        half_bg, cx=400, cy=300, rx=int(800 * scale_55), ry=int(600 * scale_55), outline_width=8
    )
    assert cv2.countNonZero(find_bubbles(over_img)) == 0


_Picture = np.ndarray[Any, np.dtype[np.uint8]]


def _mask_without_outline_step(image: _Picture) -> _Picture:
    """Return the detected interiors with only the default 2 steps of fixed dilation."""
    import cv2

    from komadirector_builtin.bubbles import find_bubbles

    interior = find_bubbles(image, dilate_iterations=0)
    return np.asarray(cv2.dilate(interior, np.ones((5, 5), np.uint8), iterations=2), dtype=np.uint8)


def _wiped_share(image: _Picture, keep: _Picture, mask: _Picture) -> float:
    """Return the share of ``keep`` that is visibly changed when ``mask`` is removed."""
    from komadirector_builtin.bubbles import clean_image

    diff = np.abs(clean_image(image, mask).astype(np.int16) - image.astype(np.int16)).max(axis=-1)
    return float(np.mean(diff[keep > 0] > 30))


def test_bubble_removal_keeps_black_hair_around_a_white_face() -> None:
    """Hair round a white face that is taken for a bubble is not an outline."""
    import cv2

    from komadirector_builtin.bubbles import find_bubbles

    cx, cy, rx, ry = 620, 877, 110, 132
    img = np.full((1754, 1240, 3), 200, dtype=np.uint8)
    hair = np.zeros((1754, 1240), dtype=np.uint8)
    # Short hair, 24 px on top and 14 px at the cheeks; the jaw has a thin outline only.
    for target, colour in ((img, (0, 0, 0)), (hair, (255,))):
        cv2.ellipse(target, (cx, cy), (rx + 14, ry + 24), 0, 180, 360, colour, -1)
        cv2.rectangle(target, (cx - rx - 14, cy), (cx + rx + 14, cy + ry // 3), colour, -1)
    cv2.ellipse(img, (cx, cy), (rx, ry), 0, 0, 360, (255, 255, 255), -1)
    cv2.ellipse(img, (cx, cy), (rx, ry), 0, 0, 360, (0, 0, 0), 3)
    cv2.ellipse(hair, (cx, cy), (rx + 5, ry + 5), 0, 0, 360, (0,), -1)
    for side in (-1, 1):
        cv2.ellipse(img, (cx + side * rx // 2, cy), (rx // 6, ry // 5), 0, 0, 360, (0, 0, 0), -1)

    mask = find_bubbles(img)
    assert mask[cy, cx] == 255  # the face is taken for a bubble, as before
    assert _wiped_share(img, hair, _mask_without_outline_step(img)) == 0.0
    wiped = _wiped_share(img, hair, mask)
    assert wiped < 0.15, f"hair wiped: {wiped:.2%}"


@pytest.mark.parametrize("scale", [1, 2])
@pytest.mark.parametrize("jaw", [0, 3])
def test_bubble_removal_keeps_long_uneven_hair(jaw: int, scale: int) -> None:
    """Hair that reaches down both cheeks stays, with and without a line along the jaw."""
    import cv2

    from komadirector_builtin.bubbles import find_bubbles

    centre, face = (400 * scale, 300 * scale), (100 * scale, 120 * scale)
    img = np.full((600 * scale, 800 * scale, 3), 190, dtype=np.uint8)
    # Hair over 270 degrees, 10 px wide at the sides and 24 px on top.
    cv2.ellipse(img, centre, (110 * scale, 144 * scale), 0, 135, 405, (0, 0, 0), -1)
    cv2.ellipse(img, centre, face, 0, 0, 360, (255, 255, 255), -1)
    hair = np.asarray(img.max(axis=-1) == 0, dtype=np.uint8)
    if jaw:
        cv2.ellipse(img, centre, face, 0, 0, 360, (0, 0, 0), jaw * scale)
    for x in (360, 440):
        cv2.ellipse(img, (x * scale, 300 * scale), (12 * scale, 20 * scale), 0, 0, 360, (0, 0, 0), -1)

    plain = _mask_without_outline_step(img)
    hair[plain > 0] = 0  # what the plain mask leaves alone
    mask = find_bubbles(img)
    assert mask[300 * scale, 400 * scale] == 255
    wiped = _wiped_share(img, hair, mask)
    assert wiped < 0.05, f"hair wiped: {wiped:.2%}"


@pytest.mark.parametrize("gap", [2, 4, 6])
def test_bubble_removal_keeps_a_white_hand_beside_a_broken_outline(gap: int) -> None:
    """A white object joined to a bubble by a small break in the outline stays."""
    import cv2

    from komadirector_builtin.bubbles import find_bubbles

    bg = np.full((600, 800, 3), 190, dtype=np.uint8)
    hand = np.zeros((600, 800), dtype=np.uint8)
    cv2.ellipse(bg, (590, 330), (50, 36), 0, 0, 360, (255, 255, 255), -1)
    cv2.ellipse(bg, (590, 330), (50, 36), 0, 0, 360, (0, 0, 0), 4)
    cv2.ellipse(hand, (594, 330), (42, 32), 0, 0, 360, (255,), -1)
    img, _, _ = _draw_outlined_bubble(bg, cx=400, cy=300, rx=130, ry=90, outline_width=4)
    cv2.line(img, (518, 322), (552, 322), (255, 255, 255), gap)

    mask = find_bubbles(img)
    assert mask[300, 400] == 255
    assert _wiped_share(img, hand, _mask_without_outline_step(img)) == 0.0
    wiped = _wiped_share(img, hand, mask)
    assert wiped < 0.05, f"hand wiped: {wiped:.2%}"


@pytest.mark.parametrize("scale", [0.3, 0.4, 0.5])
def test_bubble_mask_does_not_spread_over_a_reduced_close_up(
    manga_dataset: dict[str, Any], scale: float
) -> None:
    """The outline step adds only a thin line to the mask of a reduced close-up of a face."""
    import cv2

    from komadirector_builtin._images import load_bgr
    from komadirector_builtin.bubbles import find_bubbles

    cut = load_bgr(manga_dataset["dir"] / "cuts" / "c005.png")
    size = (round(cut.shape[1] * scale), round(cut.shape[0] * scale))
    small = np.asarray(cv2.resize(cut, size, interpolation=cv2.INTER_AREA), dtype=np.uint8)
    before = float(np.mean(_mask_without_outline_step(small) > 0))
    after = float(np.mean(find_bubbles(small) > 0))
    assert before > 0.0
    assert after - before < 0.05, f"mask grew from {before:.2%} to {after:.2%}"


def test_white_halo_on_a_dark_scene_keeps_the_plain_mask() -> None:
    """Starting on a thin white halo would leave a solid white patch, so the outline step stays off."""
    import cv2

    from komadirector_builtin.bubbles import find_bubbles

    bg = np.full((600, 800, 3), 40, dtype=np.uint8)
    cv2.ellipse(bg, (400, 300), (134, 94), 0, 0, 360, (255, 255, 255), -1)
    img, _, _ = _draw_outlined_bubble(bg, cx=400, cy=300, rx=130, ry=90, outline_width=4)
    mask = find_bubbles(img)
    assert mask[300, 400] == 255
    assert np.array_equal(mask, _mask_without_outline_step(img))
