"""Render timeline format v2: images and video clips, and how the core submits it.

The fake renderer drawing it is tested in `plugins/fake/tests`; here: the contract models and the
core's checks before a render job is queued.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import ValidationError

from komadirector import plugins as pl
from komadirector.api import ApiConfig, create_app
from komadirector.project import store
from komadirector.project.model import ProjectSettings

TOKEN = "t"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def clip_entry(path: Path, **extra: Any) -> pl.ClipEntry:
    return pl.ClipEntry(clip=path, duration_frames=8, frames=4, fps=8, width=64, height=40, **extra)


def test_a_v1_file_stays_v1_and_a_v1_reader_refuses_v2(tmp_path: Path) -> None:
    v1 = tmp_path / "v1.json"
    pl.RenderTimeline(items=[pl.TimelineEntry(image=tmp_path / "a.png", duration_frames=3)]).write(v1)
    assert "version" not in json.loads(v1.read_text(encoding="utf-8"))
    assert isinstance(pl.load_render_timeline(v1), pl.RenderTimeline)

    v2 = tmp_path / "v2.json"
    pl.RenderTimelineV2(
        items=[pl.ImageEntry(image=tmp_path / "a.png", duration_frames=3), clip_entry(tmp_path / "c.gif")]
    ).write(v2)
    written = json.loads(v2.read_text(encoding="utf-8"))
    assert written["version"] == 2 and [item["type"] for item in written["items"]] == ["image", "clip"]
    loaded = pl.load_render_timeline(v2)
    assert isinstance(loaded, pl.RenderTimelineV2) and isinstance(loaded.items[1], pl.ClipEntry)
    # A renderer built for v1 fails loudly instead of skipping the clips.
    with pytest.raises(ValidationError):
        pl.RenderTimeline.load(v2)


def test_unknown_entry_types_and_versions_are_reported(tmp_path: Path) -> None:
    path = tmp_path / "t.json"
    image = {"type": "image", "image": str(tmp_path / "a.png"), "duration_frames": 2}
    path.write_text(json.dumps({"version": 2, "items": [image, {"type": "audio", "duration_frames": 2}]}))
    with pytest.raises(ValueError, match="audio"):
        pl.load_render_timeline(path)
    path.write_text(
        json.dumps({"version": 2, "items": [{"image": str(tmp_path / "a.png"), "duration_frames": 2}]})
    )
    with pytest.raises(ValueError):  # v2 entries name their type
        pl.load_render_timeline(path)
    path.write_text(json.dumps({"version": 3, "items": [image]}))
    with pytest.raises(ValueError, match="unknown render timeline version 3"):
        pl.load_render_timeline(path)
    # Motion presets do not apply to clips.
    with pytest.raises(ValidationError):
        pl.ClipEntry.model_validate({**clip_entry(tmp_path / "c.gif").model_dump(), "motion": "zoom_in"})


def test_clip_placement_is_checked() -> None:
    with pytest.raises(ValidationError, match="inside the frame"):
        pl.ClipRegion(x=0.5, y=0, width=0.6, height=1)
    with pytest.raises(ValidationError, match="fractions"):
        clip_entry(Path("c.gif"), focus=(0.5, 1.5))


def test_source_frames_stretch_and_hold() -> None:
    stretch = clip_entry(Path("c.gif"))  # 4 frames over 8
    assert [stretch.source_frame(f, 30) for f in range(8)] == [0, 0, 1, 1, 2, 2, 3, 3]
    hold = clip_entry(Path("c.gif"), retime="hold")  # 4 frames at 8 fps, rendered at 16 fps
    assert [hold.source_frame(f, 16) for f in range(8)] == [0, 0, 1, 1, 2, 2, 3, 3]
    assert [hold.source_frame(f, 8) for f in range(8)] == [0, 1, 2, 3, 3, 3, 3, 3]
    assert [hold.source_frame(f, 4) for f in range(3)] == [0, 2, 3]


def test_render_problems(tmp_path: Path) -> None:
    v1 = pl.RenderTimeline(items=[pl.TimelineEntry(image=tmp_path / "a.png", duration_frames=1)])
    assert pl.render_problems(frozenset(), v1) == []
    v2 = pl.RenderTimelineV2(items=[clip_entry(tmp_path / "c.MP4"), clip_entry(tmp_path / "d.mov")])
    assert "no `timeline_v2`" in pl.render_problems(frozenset({"video_out"}), v2)[0]
    problems = pl.render_problems(frozenset({pl.TIMELINE_V2, "clip_gif"}), v2)
    assert problems == [".mov is not a clip type", "this renderer cannot decode .mp4 clips (no `clip_mp4`)"]
    assert pl.render_problems(frozenset({pl.TIMELINE_V2, "clip_mp4"}), v2) == [".mov is not a clip type"]


# ------------------------------------------------------------------ through the API


@pytest.fixture
def client() -> Iterator[TestClient]:
    pytest.importorskip("komadirector_fake")
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]))) as c:
        yield c


def call(client: TestClient, method: str, url: str, body: Any = None, status: int = 200) -> Any:
    r = client.request(method, url, json=body, headers=AUTH)
    assert r.status_code == status, f"{method} {url}: {r.status_code} {r.text}"
    return r.json() if r.content else None


def wait(client: TestClient, job_id: str) -> dict[str, Any]:
    deadline = time.monotonic() + 30
    while True:
        info: dict[str, Any] = call(client, "GET", f"/jobs/{job_id}")
        if info["state"] in ("succeeded", "failed", "cancelled"):
            return info
        assert time.monotonic() < deadline, info
        time.sleep(0.01)


def gif(path: Path, colours: list[tuple[int, int, int]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    first, *rest = [Image.new("RGB", (64, 40), c) for c in colours]
    first.save(path, save_all=True, append_images=rest, duration=125, loop=0)
    return path


def test_a_v2_timeline_renders_through_the_core(client: TestClient, tmp_path: Path) -> None:
    folder = tmp_path / "project"
    store.create(folder, ProjectSettings(width=90, height=160, fps=10))
    call(client, "POST", "/project/open", {"folder": str(folder)})
    root = folder.resolve()
    image = root / "cuts" / "a.png"
    image.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (30, 60), (200, 0, 0)).save(image)
    clip = gif(root / "gaps" / "clip.gif", [(0, 255, 0), (0, 0, 255), (255, 255, 0), (255, 0, 255)])
    renders = root / "renders"
    renders.mkdir(exist_ok=True)

    def submit(
        name: str, *entries: pl.TimelineEntryV2, plugin: str = "render.fake-gif", status: int = 200
    ) -> Any:
        pl.RenderTimelineV2(items=list(entries)).write(renders / name)
        body = {
            "pluginId": plugin,
            "input": {"timeline": f"renders/{name}", "width": 90, "height": 160, "fps": 10},
        }
        return call(client, "POST", "/jobs", body, status=status)

    still = pl.ImageEntry(image=image, duration_frames=5)
    done = wait(client, submit("ok.json", still, clip_entry(clip, fit="cover"), still)["id"])
    assert done["state"] == "succeeded", done["error"]
    record = call(client, "GET", f"/runs/{done['id']}")
    assert {"cuts/a.png", "gaps/clip.gif"} <= set(record["inputHashes"])  # the clip is keyed and recorded

    # Same timeline: cached. Same timeline file content but a changed clip: rendered again.
    assert (
        wait(client, submit("ok.json", still, clip_entry(clip, fit="cover"), still)["id"])["cachedFrom"]
        == done["id"]
    )
    gif(clip, [(9, 9, 9), (19, 9, 9), (29, 9, 9), (39, 9, 9)])  # Pillow merges equal frames
    again = wait(client, submit("ok.json", still, clip_entry(clip, fit="cover"), still)["id"])
    assert again["cachedFrom"] is None and again["state"] == "succeeded"

    # Refused before queueing: a clip type the renderer cannot decode, a clip or backdrop outside the project.
    mp4 = root / "gaps" / "clip.mp4"
    mp4.write_bytes(b"not decoded here")
    refused = submit("mp4.json", clip_entry(mp4), status=400)
    assert "cannot decode .mp4 clips (no `clip_mp4`)" in refused["error"]["message"]
    outside = gif(tmp_path / "private.gif", [(1, 2, 3)] * 4)
    assert (
        "outside the project folder"
        in submit("out.json", clip_entry(outside), status=400)["error"]["message"]
    )
    behind = submit("bd.json", clip_entry(clip, backdrop=tmp_path / "x.png"), status=400)
    assert "outside the project folder" in behind["error"]["message"]
