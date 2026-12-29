"""`POST /timeline/export` (FR-17): the saved timeline goes to a render plugin as a job.

Uses `render.fake-gif` from the installed fake plugins; the real `render.webcodecs` runs in
`plugins/webcodecs/tests` and through the app's Electron tests.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageSequence

from komadirector.api import ApiConfig, create_app
from komadirector.plugins import RenderTimeline, TimelineEntry
from komadirector.project import TimelineItem, cuts, store
from komadirector.project.model import ProjectSettings
from komadirector.project.timeline import (
    TimelineError,
    rescale_frames,
    rescale_sequence,
    save_export,
    write_render_timeline,
)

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


def wait(client: TestClient, job_id: str) -> dict[str, Any]:
    deadline = time.monotonic() + 30
    while True:
        info: dict[str, Any] = call(client, "GET", f"/jobs/{job_id}")
        if info["state"] in ("succeeded", "failed", "cancelled"):
            return info
        assert time.monotonic() < deadline, info
        time.sleep(0.01)


def png(path: Path, size: tuple[int, int], color: tuple[int, int, int]) -> Path:
    Image.new("RGB", size, color).save(path)
    return path


def project(client: TestClient, tmp_path: Path) -> tuple[str, list[str]]:
    folder = tmp_path / "project"
    store.create(folder, ProjectSettings(width=90, height=160, fps=10))
    call(client, "POST", "/project/open", {"folder": str(folder)})
    files = [
        png(tmp_path / "wide.png", (60, 30), (200, 0, 0)),
        png(tmp_path / "square.png", (30, 30), (0, 200, 0)),
    ]
    cuts = call(client, "POST", "/cuts/import", {"files": [str(f) for f in files]})["cuts"]
    return str(folder), [c["id"] for c in cuts]


def test_export_renders_the_saved_timeline(client: TestClient, tmp_path: Path) -> None:
    folder, cut_ids = project(client, tmp_path)
    body = {"folder": folder, "pluginId": "render.fake-gif"}
    empty = call(client, "POST", "/timeline/export", body, status=400)
    assert "build it first" in empty["error"]["message"]

    timeline = call(client, "POST", "/timeline/build", {"folder": folder})["project"]["timeline"]
    assert [item["ref"] for item in timeline] == cut_ids
    job = call(client, "POST", "/timeline/export", body)
    assert job["tag"] == "export" and job["role"] == "render"
    done = wait(client, job["id"])
    assert done["state"] == "succeeded", done["error"]
    video = Path(folder) / done["outputs"][0]
    with Image.open(video) as gif:
        assert gif.size == (90, 160)  # the project's size by default

    # The core wrote the timeline it rendered, named by its content, with the cuts' images.
    record = call(client, "GET", f"/runs/{done['id']}")
    rel = record["input"]["timeline"]
    assert rel.startswith("renders/timeline-") and rel.endswith(".json")
    written = json.loads((Path(folder) / rel).read_text(encoding="utf-8"))
    assert [item["duration_frames"] for item in written["items"]] == [t["durationFrames"] for t in timeline]
    assert record["input"] == {"timeline": rel, "width": 90, "height": 160, "fps": 10}
    # The images are part of the record and of the cache key (FR-19, FR-20).
    images = [Path(item["image"]).relative_to(Path(folder).resolve()).as_posix() for item in written["items"]]
    assert set(images) <= set(record["inputHashes"])

    # The same timeline again is served from the cache; another size renders anew.
    again = wait(client, call(client, "POST", "/timeline/export", body)["id"])
    assert again["cachedFrom"] == done["id"]
    small = wait(client, call(client, "POST", "/timeline/export", {**body, "width": 46, "height": 80})["id"])
    assert small["cachedFrom"] is None and small["state"] == "succeeded"
    with Image.open(Path(folder) / small["outputs"][0]) as gif:
        assert gif.size == (46, 80)


def test_a_changed_image_is_not_served_from_the_cache(client: TestClient, tmp_path: Path) -> None:
    folder, _ = project(client, tmp_path)
    call(client, "POST", "/timeline/build", {"folder": folder})
    body = {"folder": folder, "pluginId": "render.fake-gif"}
    first = wait(client, call(client, "POST", "/timeline/export", body)["id"])
    assert first["state"] == "succeeded"
    cut = call(client, "GET", "/project")["project"]["cuts"][0]
    png(Path(folder) / cut["src"], (60, 30), (0, 0, 200))  # same path, new pixels
    second = wait(client, call(client, "POST", "/timeline/export", body)["id"])
    assert second["state"] == "succeeded" and second["cachedFrom"] is None


def test_export_checks_the_plugin_and_the_project(client: TestClient, tmp_path: Path) -> None:
    folder, _ = project(client, tmp_path)
    call(client, "POST", "/timeline/build", {"folder": folder})
    missing = call(
        client, "POST", "/timeline/export", {"folder": folder, "pluginId": "render.nope"}, status=404
    )
    assert missing["error"]["type"] == "PluginNotFoundError"
    wrong = call(
        client, "POST", "/timeline/export", {"folder": folder, "pluginId": "generate.fake-blend"}, status=400
    )
    assert "expected render" in wrong["error"]["message"]
    other = call(
        client,
        "POST",
        "/timeline/export",
        {"folder": str(tmp_path / "x"), "pluginId": "render.fake-gif"},
        status=400,
    )
    assert "changed" in other["error"]["message"]
    bad = call(
        client,
        "POST",
        "/timeline/export",
        {"folder": folder, "pluginId": "render.fake-gif", "settings": {"fade_frames": 0}},
        status=400,
    )
    assert "invalid settings" in bad["error"]["message"]
    bad_size = client.post(
        "/timeline/export", json={"folder": folder, "pluginId": "render.fake-gif", "width": 0}, headers=AUTH
    )
    assert bad_size.status_code == 422


def test_another_fps_keeps_the_playback_time(client: TestClient, tmp_path: Path) -> None:
    folder, _ = project(client, tmp_path)  # 10 fps
    timeline = call(client, "POST", "/timeline/build", {"folder": folder})["project"]["timeline"]
    seconds = sum(item["durationFrames"] for item in timeline) / 10
    for fps in (10, 30, 24, 5, 1):
        done = wait(
            client,
            call(
                client,
                "POST",
                "/timeline/export",
                {"folder": folder, "pluginId": "render.fake-gif", "fps": fps},
            )["id"],
        )
        assert done["state"] == "succeeded", done["error"]
        record = call(client, "GET", f"/runs/{done['id']}")
        assert record["input"]["fps"] == fps
        written = json.loads((Path(folder) / record["input"]["timeline"]).read_text(encoding="utf-8"))
        durations = [item["duration_frames"] for item in written["items"]]
        assert durations == rescale_sequence([t["durationFrames"] for t in timeline], fps, 10)
        assert all(frames >= 1 for frames in durations)
        # The total keeps the playback time to within half a frame, unless every item
        # needs its one frame and there are fewer output frames than items.
        if fps * seconds >= len(durations):
            assert abs(sum(durations) / fps - seconds) <= 0.5 / fps + 1e-9
        else:
            assert sum(durations) == len(durations)
        with Image.open(Path(folder) / done["outputs"][0]) as gif:
            total_ms = sum(frame.info["duration"] for frame in ImageSequence.Iterator(gif))
        assert abs(total_ms / 1000 - sum(durations) / fps) < 0.05


def test_rescale_frames_rounds_half_up_and_keeps_one_frame() -> None:
    assert rescale_frames(30, 60, 30) == 60
    assert rescale_frames(30, 24, 30) == 24
    assert rescale_frames(5, 24, 30) == 4  # 4.0
    assert rescale_frames(3, 25, 30) == 3  # 2.5 rounds up
    assert rescale_frames(1, 1, 30) == 1  # never zero


def _ends(durations: list[int]) -> list[int]:
    ends, total = [], 0
    for duration in durations:
        total += duration
        ends.append(total)
    return ends


def _assert_sequence(durations: list[int], fps: int, project_fps: int) -> list[int]:
    """`rescale_sequence` keeps the total and, when no item needs lengthening, every end."""
    out = rescale_sequence(durations, fps, project_fps)
    assert len(out) == len(durations)
    assert all(frames >= 1 for frames in out)
    exact = sum(durations) * fps / project_fps
    assert sum(out) == max(rescale_frames(sum(durations), fps, project_fps), len(durations))
    if exact >= len(durations):
        assert abs(sum(out) - exact) <= 0.5
    return out


def test_rescale_sequence_keeps_repeated_short_items_at_their_total() -> None:
    # The M2 case: 100 items of 3 frames at 30 fps last 10 s; at 24 fps that is 240 frames, not 200.
    out = _assert_sequence([3] * 100, 24, 30)
    assert sum(out) == 240
    assert set(out) == {2, 3}
    # Every end is within half an output frame of its exact time.
    for end, exact in zip(_ends(out), _ends([3] * 100), strict=True):
        assert abs(end - exact * 24 / 30) <= 0.5


@pytest.mark.parametrize(
    ("durations", "fps", "project_fps"),
    [
        ([3] * 100, 24, 30),  # down
        ([2] * 100, 30, 24),  # up: 2.5 frames each
        ([5, 1, 7, 2, 30, 1, 1, 13], 24, 30),  # mixed
        ([5, 1, 7, 2, 30, 1, 1, 13], 60, 25),
        ([1] * 7, 25, 30),
        ([12, 12, 12], 10, 12),
        ([90, 3, 3, 3, 3], 5, 30),
    ],
)
def test_rescale_sequence_ends_stay_within_half_a_frame(
    durations: list[int], fps: int, project_fps: int
) -> None:
    out = _assert_sequence(durations, fps, project_fps)
    if all(round(d * fps / project_fps, 6) >= 1 for d in durations):
        for end, exact in zip(_ends(out), _ends(durations), strict=True):
            assert abs(end - exact * fps / project_fps) <= 0.5


def test_rescale_sequence_round_trip_keeps_the_total() -> None:
    there = _assert_sequence([3] * 100, 24, 30)
    back = _assert_sequence(there, 30, 24)
    assert sum(back) == 300


def test_rescale_sequence_with_fewer_output_frames_than_items_gives_each_one_frame() -> None:
    # 10 items of 3 frames at 30 fps (1 s) to 5 fps: 5 frames are not enough for 10 items.
    assert rescale_sequence([3] * 10, 5, 30) == [1] * 10
    # A long item is shortened so the tiny ones after it still get a frame, and the total is kept.
    assert rescale_sequence([300, 1, 1], 1, 100) == [1, 1, 1]
    out = _assert_sequence([300, 1, 1, 1], 3, 100)
    assert out == [6, 1, 1, 1]
    # An item that rounds to nothing takes a frame; the next items give it back.
    out = _assert_sequence([1, 1, 1, 30], 10, 30)
    assert out == [1, 1, 1, 8]
    assert rescale_sequence([], 24, 30) == []


def test_fps_conversion_preserves_total_duration(tmp_path: Path) -> None:
    """Moved from stabilization regression test."""
    source = tmp_path / "panel.png"
    Image.new("RGB", (80, 40), "red").save(source)
    op = store.create(tmp_path / "fps", ProjectSettings(fps=30))
    panels = cuts.import_files(op, [source] * 100).cuts
    op.project.timeline = [
        TimelineItem(ref=panel.id, duration_frames=3, time_frames=i * 3) for i, panel in enumerate(panels)
    ]
    op.save()
    rendered = RenderTimeline.load(op.resolve(write_render_timeline(op, 24)))
    total = sum(item.duration_frames for item in rendered.items)
    assert total == 240, f"10 seconds at 24 fps should use 240 frames, got {total}"


def test_render_jobs_only_read_images_inside_the_project(client: TestClient, tmp_path: Path) -> None:
    folder, _ = project(client, tmp_path)
    outside = png(tmp_path / "private.png", (30, 30), (1, 2, 3))
    renders = Path(folder) / "renders"
    renders.mkdir(exist_ok=True)

    def submit(name: str, image: Path) -> Any:
        RenderTimeline(items=[TimelineEntry(image=image, duration_frames=2)]).write(renders / name)
        body = {
            "pluginId": "render.fake-gif",
            "input": {"timeline": f"renders/{name}", "width": 90, "height": 160, "fps": 10},
        }
        return call(client, "POST", "/jobs", body, status=400)

    escaped = submit("outside.json", outside)
    assert "outside the project folder" in escaped["error"]["message"]
    climbing = submit("climb.json", Path(folder) / ".." / "private.png")
    assert "outside the project folder" in climbing["error"]["message"]
    gone = submit("missing.json", Path(folder) / "cuts" / "gone.png")
    assert "timeline file not found" in gone["error"]["message"]
    (renders / "broken.json").write_text("{", encoding="utf-8")
    broken = call(
        client,
        "POST",
        "/jobs",
        {
            "pluginId": "render.fake-gif",
            "input": {"timeline": "renders/broken.json", "width": 90, "height": 160, "fps": 10},
        },
        status=400,
    )
    assert "invalid render timeline" in broken["error"]["message"]


def test_a_missing_timeline_image_is_a_job_error(client: TestClient, tmp_path: Path) -> None:
    folder, _ = project(client, tmp_path)
    call(client, "POST", "/timeline/build", {"folder": folder})
    cut = call(client, "GET", "/project")["project"]["cuts"][0]
    (Path(folder) / cut["src"]).unlink()
    gone = call(
        client, "POST", "/timeline/export", {"folder": folder, "pluginId": "render.fake-gif"}, status=400
    )
    assert "not found" in gone["error"]["message"]


def test_export_saves_the_video_where_the_user_chose(client: TestClient, tmp_path: Path) -> None:
    """the run folder keeps its copy; the video is also saved at the destination, before success."""
    folder, _ = project(client, tmp_path)
    call(client, "POST", "/timeline/build", {"folder": folder})
    target = tmp_path / "videos" / "ep01.gif"  # the folder does not exist yet
    body = {"folder": folder, "pluginId": "render.fake-gif", "destination": str(target)}
    done = wait(client, call(client, "POST", "/timeline/export", body)["id"])
    assert done["state"] == "succeeded", done["error"]
    assert done["data"]["destination"] == str(target)
    run_copy = Path(folder) / done["outputs"][0]
    assert done["outputs"][0].startswith("runs/")
    assert target.read_bytes() == run_copy.read_bytes()
    assert [p.name for p in target.parent.iterdir()] == ["ep01.gif"], "no temporary file is left"
    record = call(client, "GET", f"/runs/{done['id']}")
    assert record["data"]["destination"] == str(target), "the run record says where the video went"

    # A cached render is saved too, and the destination keeps the render's extension.
    other = tmp_path / "videos" / "ep01-again.mp4"
    submitted = call(client, "POST", "/timeline/export", {**body, "destination": str(other)})
    # A cache hit finishes at once: the response itself already says where the video was saved.
    assert submitted["state"] == "succeeded" and "destination" in submitted["data"]
    again = wait(client, submitted["id"])
    assert again["state"] == "succeeded" and again["cachedFrom"] == done["id"]
    saved = Path(again["data"]["destination"])
    assert saved == other.with_suffix(".gif") and saved.read_bytes() == target.read_bytes()
    assert not other.exists()

    # Without a destination the video stays in the run folder only.
    plain = wait(
        client,
        call(client, "POST", "/timeline/export", {"folder": folder, "pluginId": "render.fake-gif"})["id"],
    )
    assert plain["state"] == "succeeded" and "destination" not in plain["data"]


def test_extension_change_cannot_overwrite_unselected_file(tmp_path: Path) -> None:
    render = tmp_path / "render.gif"
    Image.new("RGB", (8, 8), "red").save(render)
    existing = tmp_path / "final.gif"
    Image.new("RGB", (8, 8), "blue").save(existing)
    before = existing.read_bytes()
    with pytest.raises(TimelineError, match="explicitly"):
        save_export(render, tmp_path / "final.mp4")
    assert existing.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["final.gif", "render.gif"]


@pytest.mark.parametrize("cached", [False, True])
def test_export_collision_preserves_the_existing_video(
    client: TestClient, tmp_path: Path, cached: bool
) -> None:
    folder, _ = project(client, tmp_path)
    call(client, "POST", "/timeline/build", {"folder": folder})
    body = {"folder": folder, "pluginId": "render.fake-gif"}
    first = wait(client, call(client, "POST", "/timeline/export", body)["id"]) if cached else None
    target = tmp_path / "final.gif"
    before = b"an existing video"
    target.write_bytes(before)
    request = {**body, "destination": str(target.with_suffix(".mp4"))}
    submitted = call(client, "POST", "/timeline/export", request)
    done = wait(client, submitted["id"])
    assert done["state"] == "failed"
    assert "explicitly" in done["error"]
    assert done["cachedFrom"] == (first["id"] if first else None)
    assert target.read_bytes() == before
    assert not target.with_suffix(".mp4").exists()


@pytest.mark.parametrize("cached", [False, True])
def test_a_finished_export_saves_only_to_the_confirmed_path(
    client: TestClient, tmp_path: Path, cached: bool
) -> None:
    folder, _ = project(client, tmp_path)
    call(client, "POST", "/timeline/build", {"folder": folder})
    render = {"folder": folder, "pluginId": "render.fake-gif"}
    first = wait(client, call(client, "POST", "/timeline/export", render)["id"])
    job = wait(client, call(client, "POST", "/timeline/export", render)["id"]) if cached else first
    assert job["state"] == "succeeded"
    assert job["cachedFrom"] == (first["id"] if cached else None)

    target = tmp_path / "final.gif"
    target.write_bytes(b"an existing video")
    url = f"/timeline/export/{job['id']}/save"
    refused = call(
        client, "POST", url, {"folder": folder, "destination": str(target.with_suffix(".mp4"))}, status=400
    )
    assert ".gif extension" in refused["error"]["message"]
    assert target.read_bytes() == b"an existing video"

    other = tmp_path / "other-project"
    call(client, "POST", "/project/create", {"folder": str(other)})
    # Another opening's job is not found there (docs/design/project-opening.md).
    unrelated = call(client, "POST", url, {"folder": str(other), "destination": str(target)}, status=404)
    assert unrelated["error"]["type"] == "JobNotFoundError"
    assert target.read_bytes() == b"an existing video"
    call(client, "POST", "/project/open", {"folder": folder})

    saved = call(client, "POST", url, {"folder": folder, "destination": str(target)})
    assert saved == {"destination": str(target)}
    assert target.read_bytes() == (Path(folder) / job["outputs"][0]).read_bytes()


def test_an_unwritable_destination_fails_the_export(client: TestClient, tmp_path: Path) -> None:
    folder, _ = project(client, tmp_path)
    call(client, "POST", "/timeline/build", {"folder": folder})
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("x")
    target = blocker / "ep01.gif"  # its "folder" is a file
    body = {"folder": folder, "pluginId": "render.fake-gif", "destination": str(target), "useCache": False}
    failed = wait(client, call(client, "POST", "/timeline/export", body)["id"])
    assert failed["state"] == "failed" and failed["outputs"] == []
    assert "could not save the video" in failed["error"]
    assert not (Path(folder) / failed["outputDir"]).exists(), "a failed job leaves nothing behind"
    assert call(client, "GET", f"/runs/{failed['id']}")["state"] == "failed"

    # A retry saves to the same destination: here it works once the folder can be made.
    blocker.unlink()
    retried = wait(client, call(client, "POST", f"/jobs/{failed['id']}/retry")["id"])
    assert retried["state"] == "succeeded", retried["error"]
    assert retried["data"]["destination"] == str(target) and target.is_file()


def test_export_checks_the_destination(client: TestClient, tmp_path: Path) -> None:
    folder, _ = project(client, tmp_path)
    call(client, "POST", "/timeline/build", {"folder": folder})
    body = {"folder": folder, "pluginId": "render.fake-gif"}
    relative = call(
        client, "POST", "/timeline/export", {**body, "destination": "videos/ep01.gif"}, status=400
    )
    assert "absolute path" in relative["error"]["message"]
    a_folder = call(client, "POST", "/timeline/export", {**body, "destination": str(tmp_path)}, status=400)
    assert "is a folder" in a_folder["error"]["message"]


def test_a_finished_export_saves_after_clear_restart_and_save_as(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """saving a finished render uses its run record and follows Save as, Clear finished
    and a core restart."""
    from komadirector.project import untitled

    monkeypatch.setenv("KOMADIRECTOR_CONFIG_DIR", str(tmp_path / "config"))
    untitled_folder = untitled.root() / "2026-12-16-000000"
    store.create(untitled_folder, ProjectSettings(width=90, height=160, fps=10))

    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]))) as c1:
        call(c1, "POST", "/project/open", {"folder": str(untitled_folder)})
        files = [
            png(tmp_path / "a.png", (60, 30), (200, 0, 0)),
            png(tmp_path / "b.png", (30, 30), (0, 200, 0)),
        ]
        call(c1, "POST", "/cuts/import", {"files": [str(f) for f in files]})
        call(c1, "POST", "/timeline/build", {"folder": str(untitled_folder)})
        # A non-render run verifies `GET /runs?role=render` filtering and that non-render runs are refused.
        gen = wait(
            c1,
            call(
                c1,
                "POST",
                "/jobs",
                {
                    "pluginId": "generate.fake-blend",
                    "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png", "prompt": "hi"},
                },
            )["id"],
        )
        assert gen["state"] == "succeeded"

        export_body = {"folder": str(untitled_folder), "pluginId": "render.fake-gif"}
        render = wait(c1, call(c1, "POST", "/timeline/export", export_body)["id"])
        assert render["state"] == "succeeded"
        gif_bytes = (untitled_folder / render["outputs"][0]).read_bytes()

        render_runs = call(c1, "GET", "/runs?role=render")["runs"]
        assert [r["id"] for r in render_runs] == [render["id"]]
        all_runs = call(c1, "GET", "/runs")["runs"]
        assert {r["id"] for r in all_runs} == {gen["id"], render["id"]}

        # A non-render run record is refused.
        non_render = call(
            c1,
            "POST",
            f"/timeline/export/{gen['id']}/save",
            {"folder": str(untitled_folder), "destination": str(tmp_path / "bad.gif")},
            status=400,
        )
        assert "no finished render" in non_render["error"]["message"]

        # 1. Clear finished removes the job from memory, but the run record still saves.
        call(c1, "POST", "/jobs/clear")
        assert call(c1, "GET", "/jobs")["jobs"] == []
        after_clear = tmp_path / "after-clear.gif"
        assert call(
            c1,
            "POST",
            f"/timeline/export/{render['id']}/save",
            {"folder": str(untitled_folder), "destination": str(after_clear)},
        ) == {"destination": str(after_clear)}
        assert after_clear.read_bytes() == gif_bytes

        # 2. Save as moves the project; the save endpoint follows the moved project.
        saved_folder = tmp_path / "saved-project"
        call(c1, "POST", "/project/save-as", {"folder": str(untitled_folder), "target": str(saved_folder)})
        after_save_as = tmp_path / "after-save-as.gif"
        assert call(
            c1,
            "POST",
            f"/timeline/export/{render['id']}/save",
            {"folder": str(saved_folder), "destination": str(after_save_as)},
        ) == {"destination": str(after_save_as)}
        assert after_save_as.read_bytes() == gif_bytes

    # 3. A fresh core instance (restart, empty job queue) still saves the render from its run record.
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]))) as c2:
        call(c2, "POST", "/project/open", {"folder": str(saved_folder)})
        assert call(c2, "GET", "/jobs")["jobs"] == []
        after_restart = tmp_path / "after-restart.gif"
        assert call(
            c2,
            "POST",
            f"/timeline/export/{render['id']}/save",
            {"folder": str(saved_folder), "destination": str(after_restart)},
        ) == {"destination": str(after_restart)}
        assert after_restart.read_bytes() == gif_bytes

        # If the output file was deleted on disk, saving fails cleanly with 400.
        (saved_folder / render["outputs"][0]).unlink()
        missing = call(
            c2,
            "POST",
            f"/timeline/export/{render['id']}/save",
            {"folder": str(saved_folder), "destination": str(tmp_path / "missing.gif")},
            status=400,
        )
        assert "no longer in the project" in missing["error"]["message"]


def test_a_render_whose_record_cannot_be_written_is_kept_and_saved_again(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """the render path uses the same finish hook. A full disk keeps the video, marks the job
    `saveError`, and `POST /jobs/{id}/save` writes the run record later."""
    from komadirector import runs as runs_module

    folder, _ = project(client, tmp_path)
    call(client, "POST", "/timeline/build", {"folder": folder})
    write_json = runs_module._write_json

    def full_disk(path: Path, data: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(runs_module, "_write_json", full_disk)
    body = {"folder": folder, "pluginId": "render.fake-gif"}
    done = wait(client, call(client, "POST", "/timeline/export", body)["id"])
    assert done["state"] == "succeeded" and done["saveError"] is not None
    assert (Path(folder) / done["outputs"][0]).is_file()
    call(client, "GET", f"/runs/{done['id']}", status=404)
    monkeypatch.setattr(runs_module, "_write_json", write_json)
    assert call(client, "POST", f"/jobs/{done['id']}/save")["saveError"] is None
    assert call(client, "GET", f"/runs/{done['id']}")["outputs"] == done["outputs"]
