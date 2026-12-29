"""Gap clips on the timeline: clip items, their fit and retime, an upscaled copy, and export as
render timeline v2. Uses the fake motion, upscale and render plugins."""

from __future__ import annotations

import json
import shutil
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageSequence

from komadirector.api import ApiConfig, create_app
from komadirector.project import CURRENT_VERSION, migrate, open_project, store
from komadirector.project.model import ProjectSettings

TOKEN = "t"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
pytest.importorskip("komadirector_fake")


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]))) as c:
        yield c


def call(client: TestClient, method: str, url: str, body: Any = None, status: int = 200) -> Any:
    r = client.request(method, url, json=body, headers=AUTH)
    assert r.status_code == status, f"{method} {url}: {r.status_code} {r.text}"
    return r.json() if r.content else None


def run_job(client: TestClient, body: dict[str, Any]) -> dict[str, Any]:
    job = call(client, "POST", "/jobs", body)
    deadline = time.monotonic() + 30
    while True:
        info: dict[str, Any] = call(client, "GET", f"/jobs/{job['id']}")
        if info["state"] in ("succeeded", "failed", "cancelled"):
            assert info["state"] == "succeeded", info["error"]
            return info
        assert time.monotonic() < deadline, info
        time.sleep(0.01)


@pytest.fixture
def folder(client: TestClient, tmp_path: Path) -> Path:
    """A 90x160 (9:16) project at 10 fps with two tall cuts, c001 and c002, and a ToonCrafter-shaped
    (16:10, 8 fps) clip in their gap."""
    folder = tmp_path / "project"
    store.create(folder, ProjectSettings(width=90, height=160, fps=10))
    call(client, "POST", "/project/open", {"folder": str(folder)})
    files = []
    for i, colour in enumerate([(220, 40, 40), (40, 40, 220)], start=1):
        path = tmp_path / "in" / f"c{i}.png"
        path.parent.mkdir(exist_ok=True)
        Image.new("RGB", (48, 96), colour).save(path)
        files.append(str(path))
    call(client, "POST", "/cuts/import", {"files": files})
    return folder


def make_clip(client: TestClient) -> str:
    info = run_job(
        client,
        {
            "pluginId": "motion.fake-fixed-size",
            "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png", "duration_frames": 8, "fps": 8},
            "settings": {},
            "gap": ["c001", "c002"],
        },
    )
    path: str = info["outputs"][0]
    call(client, "PUT", "/gaps/c001/c002/clip", {"path": path})
    return path


def timeline(client: TestClient) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = call(client, "GET", "/project")["project"]["timeline"]
    return items


def build(client: TestClient, folder: Path) -> dict[str, Any]:
    result: dict[str, Any] = call(client, "POST", "/timeline/build", {"folder": str(folder)})
    return result


def gap(client: TestClient) -> dict[str, Any]:
    project = call(client, "GET", "/project")["project"]
    found: dict[str, Any] = next(g for g in project["gaps"] if (g["after"], g["before"]) == ("c001", "c002"))
    return found


def test_a_gap_clip_is_a_clip_item_between_its_cuts(client: TestClient, folder: Path) -> None:
    fps = call(client, "GET", "/project")["project"]["settings"]["fps"]
    chosen = run_job(
        client,
        {
            "pluginId": "generate.fake-blend",
            "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png", "count": 1},
            "settings": {},
            "gap": ["c001", "c002"],
        },
    )["outputs"][0]
    call(client, "PUT", "/gaps/c001/c002/chosen", {"chosen": [chosen]})
    build(client, folder)
    assert [item["ref"] for item in timeline(client)] == ["c001", chosen, "c002"]

    clip = make_clip(client)
    build(client, folder)
    items = timeline(client)
    # The clip plays instead of the chosen still, which stays chosen in the gap.
    assert [item["ref"] for item in items] == ["c001", clip, "c002"]
    assert gap(client)["chosen"] == [chosen]
    item = items[1]
    assert item["kind"] == "clip" and item["fit"] == "contain" and item["retime"] == "stretch"
    assert item["durationFrames"] == round(8 / 8 * fps)  # the clip's own playback time
    assert item["motion"] == "static" and item.get("focus") is None
    assert items[0]["kind"] == "image" and items[0].get("fit") is None

    # Removing the clip plays the chosen still again.
    call(client, "PUT", "/gaps/c001/c002/clip", {"path": None})
    build(client, folder)
    assert [item["ref"] for item in timeline(client)] == ["c001", chosen, "c002"]


def test_clip_items_edit_fit_and_retime_but_not_motion(client: TestClient, folder: Path) -> None:
    clip = make_clip(client)
    build(client, folder)
    body = {"folder": str(folder), "ref": clip}
    call(client, "PUT", "/timeline/items/1", {**body, "fit": "cover", "retime": "hold", "durationFrames": 25})
    item = timeline(client)[1]
    assert (item["fit"], item["retime"], item["durationFrames"]) == ("cover", "hold", 25)
    assert set(item["edited"]) == {"fit", "retime", "durationFrames"}
    assert timeline(client)[2]["timeFrames"] == timeline(client)[0]["durationFrames"] + 25

    refused = call(client, "PUT", "/timeline/items/1", {**body, "motion": "zoom_in"}, status=400)
    assert "a clip item has no motion" in refused["error"]["message"]
    refused = call(client, "PUT", "/timeline/items/1", {**body, "focus": [0.2, 0.2]}, status=400)
    assert "a clip item has no focus" in refused["error"]["message"]
    image = {"folder": str(folder), "ref": "c001"}
    refused = call(client, "PUT", "/timeline/items/0", {**image, "fit": "cover"}, status=400)
    assert "an image item has no fit" in refused["error"]["message"]

    # A rebuild keeps the author's fit and retime; Auto restores them.
    build(client, folder)
    assert (timeline(client)[1]["fit"], timeline(client)[1]["retime"]) == ("cover", "hold")
    call(client, "PUT", "/timeline/items/1", {**body, "reset": ["fit", "retime"]})
    assert (timeline(client)[1]["fit"], timeline(client)[1]["retime"]) == ("contain", "stretch")


def export(client: TestClient, folder: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    job = call(client, "POST", "/timeline/export", {"folder": str(folder), "pluginId": "render.fake-gif"})
    deadline = time.monotonic() + 30
    while (info := call(client, "GET", f"/jobs/{job['id']}"))["state"] not in ("succeeded", "failed"):
        assert time.monotonic() < deadline
        time.sleep(0.01)
    assert info["state"] == "succeeded", info["error"]
    record = call(client, "GET", f"/runs/{info['id']}")
    written = json.loads((folder / record["input"]["timeline"]).read_text(encoding="utf-8"))
    return info, written


def test_export_writes_v2_only_when_the_timeline_has_a_clip(client: TestClient, folder: Path) -> None:
    build(client, folder)
    _, still = export(client, folder)
    assert "version" not in still  # v1: every renderer plays it

    clip = make_clip(client)
    build(client, folder)
    focus = [0.1, 0.2]
    call(client, "PUT", "/timeline/items/0", {"folder": str(folder), "ref": "c001", "focus": focus})
    call(client, "PUT", "/timeline/items/1", {"folder": str(folder), "ref": clip, "fit": "cover"})
    info, written = export(client, folder)
    assert written["version"] == 2
    assert [item["type"] for item in written["items"]] == ["image", "clip", "image"]
    assert written["items"][0]["focus"] == focus
    assert "focus" not in written["items"][2]
    entry = written["items"][1]
    assert Path(entry["clip"]) == (folder / clip).resolve()
    assert (entry["frames"], entry["fps"], entry["width"], entry["height"]) == (8, 8, 64, 40)
    assert (entry["fit"], entry["retime"], entry["source"]) == ("cover", "stretch", ["c001", "c002"])
    assert "motion" not in entry
    with Image.open(folder / info["outputs"][0]) as video:
        assert video.size == (90, 160)
        assert sum(frame.info["duration"] for frame in ImageSequence.Iterator(video)) == (
            sum(item["duration_frames"] for item in written["items"]) * 100
        )


def test_an_upscaled_copy_is_what_export_plays(client: TestClient, folder: Path) -> None:
    clip = make_clip(client)
    build(client, folder)
    # The UI asks for the size the clip is drawn at: 64x40 contained in 90x160 is 90x56.
    upscale = {
        "pluginId": "upscale.fake-lanczos",
        "input": {"clip": clip, "width": 90, "height": 56},
        "settings": {},
        "gap": ["c001", "c002"],
    }
    info = run_job(client, upscale)
    copy = info["outputs"][0]
    assert any(copy in run["outputs"] for run in gap(client)["runs"])  # attached to the gap as a run

    # A clip output cannot be chosen as a still.
    refused = call(client, "PUT", "/gaps/c001/c002/chosen", {"chosen": [copy]}, status=400)
    assert "is a clip" in refused["error"]["message"]

    call(client, "PUT", "/gaps/c001/c002/clip/upscaled", {"path": copy})
    upscaled = gap(client)["clip"]["upscaled"]
    assert upscaled["path"] == copy and upscaled["plugin"] == "upscale.fake-lanczos@1.0.0"
    assert (upscaled["frames"], upscaled["width"], upscaled["height"]) == (8, 90, 56)
    _, written = export(client, folder)
    entry = written["items"][1]
    assert Path(entry["clip"]) == (folder / copy).resolve()
    assert (entry["frames"], entry["width"], entry["height"]) == (8, 90, 56)

    # Setting the same clip again keeps its copy; another clip drops it.
    call(client, "PUT", "/gaps/c001/c002/clip", {"path": clip})
    assert gap(client)["clip"]["upscaled"]["path"] == copy
    call(client, "PUT", "/gaps/c001/c002/clip/upscaled", {"path": None})
    assert gap(client)["clip"].get("upscaled") is None
    _, written = export(client, folder)
    assert Path(written["items"][1]["clip"]) == (folder / clip).resolve()


def test_only_an_upscale_of_the_gaps_clip_is_its_copy(client: TestClient, folder: Path) -> None:
    clip = make_clip(client)
    other = run_job(
        client,
        {
            "pluginId": "motion.fake-crossfade",
            "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png", "duration_frames": 4, "fps": 8},
            "settings": {},
            "gap": ["c001", "c002"],
        },
    )["outputs"][0]
    stale = run_job(
        client,
        {
            "pluginId": "upscale.fake-lanczos",
            "input": {"clip": other, "width": 90, "height": 160},
            "settings": {},
            "gap": ["c001", "c002"],
        },
    )["outputs"][0]
    refused = call(client, "PUT", "/gaps/c001/c002/clip/upscaled", {"path": stale}, status=400)
    assert f"was not made from the gap's clip {clip!r}" in refused["error"]["message"]
    refused = call(client, "PUT", "/gaps/c001/c002/clip/upscaled", {"path": clip}, status=400)
    assert "not an output of an upscale run" in refused["error"]["message"]


V9_PROJECT = Path(__file__).parent / "fixtures" / "project-v9"
"""A project written by the format-v9 core: its gap has a clip that the timeline did not play yet."""
V9_CLIP = "runs/000000000002/clip.gif"
V9_STILL = "runs/000000000001/candidate_00.png"


def v9_copy(tmp_path: Path) -> Path:
    folder = tmp_path / "old"
    shutil.copytree(V9_PROJECT, folder)
    return folder


def test_a_v9_project_opens_with_image_items(tmp_path: Path) -> None:
    folder = v9_copy(tmp_path)
    doc = json.loads((folder / "project.json").read_text(encoding="utf-8"))
    assert doc["version"] == 9 and doc["gaps"][0]["clip"]["path"] == V9_CLIP
    assert migrate(doc)["version"] == CURRENT_VERSION == 11

    op = open_project(folder)
    assert op.project.version == CURRENT_VERSION
    items = op.project.timeline
    assert [(i.ref, i.kind, i.fit, i.retime) for i in items] == [
        ("c001", "image", None, None),
        (V9_STILL, "image", None, None),
        ("c002", "image", None, None),
    ]
    assert (
        items[0].motion == "zoom_out"
        and items[0].focus == [0.4, 0.3]
        and items[0].edited == ["motion", "focus"]
    )
    clip = op.project.gaps[0].clip
    assert clip is not None and (clip.frames, clip.fps, clip.width, clip.height) == (8, 8, 64, 40)
    assert clip.upscaled is None


def test_a_v9_project_puts_its_clip_on_the_timeline_and_saves_as_v10(
    client: TestClient, tmp_path: Path
) -> None:
    folder = v9_copy(tmp_path)
    view = call(client, "POST", "/project/open", {"folder": str(folder)})
    # The clip is not on the saved timeline yet: the app builds it on open.
    assert view["timelineOutOfDate"] is True
    build(client, folder)
    items = timeline(client)
    assert [(i["ref"], i["kind"]) for i in items] == [("c001", "image"), (V9_CLIP, "clip"), ("c002", "image")]
    assert items[1]["durationFrames"] == 10  # 8 frames at 8 fps = 1 s at 10 fps
    assert items[0]["motion"] == "zoom_out"  # the author's edit survives
    saved = json.loads((folder / "project.json").read_text(encoding="utf-8"))
    assert saved["version"] == CURRENT_VERSION and saved["timeline"][1]["kind"] == "clip"
    assert gap(client)["chosen"] == [V9_STILL]
    _, written = export(client, folder)
    assert written["version"] == 2
