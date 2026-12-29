"""Filling a gap with a video clip from a motion plugin (FR-15), with the fake motion plugins."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageSequence

from komadirector import plugins as pl
from komadirector.api import ApiConfig, create_app
from komadirector.plugins import wire
from komadirector.plugins.runners import RemotePlugin, load_manifest
from komadirector.plugins.server import create_plugin_server
from komadirector.project import CURRENT_VERSION, Cut, GapError, Run, create, migrate, open_project
from komadirector.project import gaps as gap_ops

TOKEN = "t"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
fake = pytest.importorskip("komadirector_fake")


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]))) as c:
        yield c


@pytest.fixture
def folder(client: TestClient, tmp_path: Path) -> Path:
    """A project with two tall cuts (a webtoon panel shape), c001 and c002."""
    folder = tmp_path / "project"
    assert client.post("/project/create", json={"folder": str(folder)}, headers=AUTH).status_code == 200
    files = []
    for i, colour in enumerate([(220, 40, 40), (40, 40, 220)], start=1):
        path = tmp_path / "in" / f"c{i}.png"
        path.parent.mkdir(exist_ok=True)
        Image.new("RGB", (48, 96), colour).save(path)
        files.append(str(path))
    assert client.post("/cuts/import", json={"files": files}, headers=AUTH).status_code == 200
    return folder


def run_job(client: TestClient, body: dict[str, Any]) -> dict[str, Any]:
    r = client.post("/jobs", json=body, headers=AUTH)
    assert r.status_code == 200, r.text
    deadline = time.monotonic() + 30
    while True:
        info: dict[str, Any] = client.get(f"/jobs/{r.json()['id']}", headers=AUTH).json()
        if info["state"] in ("succeeded", "failed", "cancelled"):
            assert info["state"] == "succeeded", info["error"]
            return info
        assert time.monotonic() < deadline, info
        time.sleep(0.01)


def motion_job(plugin_id: str, frames: int = 8, **extra: Any) -> dict[str, Any]:
    return {
        "pluginId": plugin_id,
        "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png", "duration_frames": frames, "fps": 12},
        "settings": {},
        "gap": ["c001", "c002"],
        **extra,
    }


def gap(client: TestClient) -> dict[str, Any]:
    project = client.get("/project", headers=AUTH).json()["project"]
    found: dict[str, Any] = next(g for g in project["gaps"] if (g["after"], g["before"]) == ("c001", "c002"))
    return found


def test_a_gap_is_filled_with_a_clip_and_it_survives_reopening(client: TestClient, folder: Path) -> None:
    info = run_job(client, motion_job("motion.fake-fixed-size", frames=8))
    clip_path = f"runs/{info['id']}/clip.gif"
    assert info["outputs"] == [clip_path]
    assert gap(client)["runs"][0]["outputs"] == [clip_path]  # attached to the gap as a run
    assert gap(client).get("clip") is None

    r = client.put("/gaps/c001/c002/clip", json={"path": clip_path}, headers=AUTH)
    assert r.status_code == 200, r.text
    clip = gap(client)["clip"]
    assert clip == {
        "path": clip_path,
        "plugin": "motion.fake-fixed-size@1.0.0",
        "runId": info["id"],
        "frames": 8,
        "fps": 8,  # the model's own frame rate, not the 12 asked for
        "width": 64,
        "height": 40,
        "upscaled": None,
    }
    with Image.open(folder / clip_path) as im:
        assert (im.size, len(list(ImageSequence.Iterator(im)))) == ((64, 40), 8)

    # Stored in project.json (format v9) and still there after the project is opened again.
    saved = json.loads((folder / "project.json").read_text(encoding="utf-8"))
    assert saved["version"] == CURRENT_VERSION == 11
    assert open_project(folder).project.gaps[0].clip is not None
    client.post("/project/close", headers=AUTH)
    assert client.post("/project/open", json={"folder": str(folder)}, headers=AUTH).status_code == 200
    assert gap(client)["clip"]["path"] == clip_path

    # The clip file is served as it is, animated, for the Fill workspace to play.
    served = client.get(f"/clip/file/{clip_path}", headers=AUTH)
    assert served.status_code == 200 and served.headers["content-type"] == "image/gif"
    assert served.content == (folder / clip_path).read_bytes()

    assert client.put("/gaps/c001/c002/clip", json={"path": None}, headers=AUTH).status_code == 200
    assert gap(client).get("clip") is None


def test_only_a_motion_output_of_the_same_gap_can_be_its_clip(client: TestClient, folder: Path) -> None:
    still = run_job(
        client,
        {
            "pluginId": "generate.fake-blend",
            "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png", "count": 1},
            "settings": {},
            "gap": ["c001", "c002"],
        },
    )
    r = client.put("/gaps/c001/c002/clip", json={"path": still["outputs"][0]}, headers=AUTH)
    assert r.status_code == 400 and "not a clip file" in r.text
    r = client.put("/gaps/c001/c002/clip", json={"path": "runs/nope/clip.gif"}, headers=AUTH)
    assert r.status_code == 400
    r = client.put("/gaps/c001/c002/clip", json={"path": "../outside.gif"}, headers=AUTH)
    assert r.status_code == 422


def test_motion_limits_refuse_a_clip_the_model_cannot_make(client: TestClient, folder: Path) -> None:
    r = client.post("/jobs", json=motion_job("motion.fake-fixed-size", frames=17), headers=AUTH)
    assert r.status_code == 400 and "at most 16 frames" in r.text
    r = client.post("/jobs", json=motion_job("motion.fake-fixed-size", frames=1), headers=AUTH)
    assert r.status_code == 400 and "at least 2 frames" in r.text

    plugins = {p["id"]: p for p in client.get("/plugins", headers=AUTH).json()["plugins"]}
    assert plugins["motion.fake-fixed-size"]["motionLimits"] == {
        "sizes": [{"width": 64, "height": 40}],
        "minFrames": 2,
        "maxFrames": 16,
        "fps": 8,
    }
    assert plugins["motion.fake-crossfade"]["motionLimits"]["sizes"] == []
    assert plugins["generate.fake-blend"]["motionLimits"] is None


def test_the_crossfade_clip_follows_the_cut_shape(client: TestClient, folder: Path) -> None:
    info = run_job(client, motion_job("motion.fake-crossfade", frames=5))
    r = client.put("/gaps/c001/c002/clip", json={"path": info["outputs"][0]}, headers=AUTH)
    assert r.status_code == 200, r.text
    clip = gap(client)["clip"]
    assert (clip["frames"], clip["fps"], clip["width"], clip["height"]) == (5, 12, 48, 96)


def test_discarding_the_clip_clears_it_and_cleanup_keeps_it(client: TestClient, folder: Path) -> None:
    info = run_job(client, motion_job("motion.fake-fixed-size", frames=4))
    other = run_job(client, motion_job("motion.fake-fixed-size", frames=6))
    chosen, unused = info["outputs"][0], other["outputs"][0]
    assert client.put("/gaps/c001/c002/clip", json={"path": chosen}, headers=AUTH).status_code == 200

    # Cleanup removes the unused clip and keeps the one filling the gap.
    preview = client.post("/project/cleanup/preview", json={"projectFolder": str(folder)}, headers=AUTH)
    assert preview.status_code == 200, preview.text
    assert preview.json()["count"] == 1
    done = client.post("/project/cleanup", json={"token": preview.json()["token"]}, headers=AUTH)
    assert done.status_code == 200 and done.json()["removedCount"] == 1, done.text
    assert (folder / chosen).is_file() and not (folder / unused).exists()

    r = client.post("/gaps/c001/c002/candidates/discard", json={"path": chosen}, headers=AUTH)
    assert r.status_code == 200, r.text
    assert gap(client).get("clip") is None
    assert (folder / chosen).is_file()  # discarding never deletes the file


def test_clip_files_are_served_only_from_run_and_gap_folders(client: TestClient, folder: Path) -> None:
    assert client.get("/clip/file/cuts/c001.png", headers=AUTH).status_code == 400
    assert client.get("/clip/file/runs/x/clip.exe", headers=AUTH).status_code == 400
    assert client.get("/clip/file/runs/x/clip.mp4", headers=AUTH).status_code == 404
    (folder / "runs" / "x").mkdir(parents=True)
    (folder / "runs" / "x" / "clip.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
    r = client.get(f"/clip/file/runs/x/clip.mp4?token={TOKEN}")
    assert r.status_code == 200 and r.headers["content-type"] == "video/mp4"
    again = client.get("/clip/file/runs/x/clip.mp4", headers={**AUTH, "If-None-Match": r.headers["etag"]})
    assert again.status_code == 304


def test_a_v8_project_opens_without_clips() -> None:
    v8 = {"version": 8, "cuts": [], "gaps": [{"after": "a", "before": "b", "runs": []}]}
    doc = migrate(dict(v8))
    assert doc["version"] == CURRENT_VERSION and "clip" not in doc["gaps"][0]


def test_motion_limits_are_checked_at_registration() -> None:
    class Bad:
        id = "generate.bad"
        version = "1"
        role = pl.Role.GENERATE
        capabilities = frozenset[str]()
        settings_schema = fake.FakeFixedSize.settings_schema
        motion_limits = pl.MotionLimits(max_frames=4)

        def health(self) -> pl.Health:
            return pl.Health.ok()

        def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
            raise NotImplementedError

    with pytest.raises(pl.PluginContractError, match="only motion plugins"):
        pl.check_plugin(Bad())
    with pytest.raises(ValueError, match=r"max_frames .* is below min_frames"):
        pl.MotionLimits(min_frames=5, max_frames=4)
    assert pl.MotionLimits(min_frames=2, max_frames=16).problems(8) == []


def test_motion_limits_travel_over_the_wire(tmp_path: Path) -> None:
    plugin = fake.FakeFixedSize()
    with TestClient(create_plugin_server(plugin, token="s")) as c:
        described = c.get("/describe", headers={"Authorization": "Bearer s"}).json()
    # camelCase like every other wire key (and like `motionLimits` in GET /plugins)
    assert described["motionLimits"] == {
        "sizes": [{"width": 64, "height": 40}],
        "minFrames": 2,
        "maxFrames": 16,
        "fps": 8,
    }
    assert "motionLimits" not in wire.describe(fake.FakeBlend())  # left out when unset

    manifest = tmp_path / "remote.plugin.json"
    manifest.write_text(
        json.dumps({"id": plugin.id, "runner": "remote", "url": "http://127.0.0.1:9"}), encoding="utf-8"
    )
    remote = load_manifest(manifest, describe=False)
    assert isinstance(remote, RemotePlugin)
    assert remote.motion_limits is None  # not described yet
    remote._description = described
    assert remote.motion_limits == plugin.motion_limits
    assert pl.motion_limits(remote) == plugin.motion_limits
    remote.close()


def remote_motion(tmp_path: Path, limits: object) -> RemotePlugin:
    """A remote motion plugin whose description is `limits`, without contacting anything."""
    manifest = tmp_path / "remote.plugin.json"
    manifest.write_text(
        json.dumps({"id": "motion.remote-x", "runner": "remote", "url": "http://127.0.0.1:9"}),
        encoding="utf-8",
    )
    remote = load_manifest(manifest, describe=False)
    assert isinstance(remote, RemotePlugin)
    remote._description = {**wire.describe(fake.FakeFixedSize()), "id": remote.id, "motionLimits": limits}
    remote._health_call = lambda: pl.Health.ok("ready")  # type: ignore[method-assign]
    return remote


def test_camel_case_limits_from_a_remote_plugin(tmp_path: Path) -> None:
    remote = remote_motion(
        tmp_path, {"sizes": [{"width": 512, "height": 320}], "minFrames": 2, "maxFrames": 16}
    )
    assert remote.motion_limits == pl.MotionLimits(
        sizes=(pl.MotionSize(width=512, height=320),), min_frames=2, max_frames=16
    )
    assert remote.health() == pl.Health.ok("ready")
    remote.close()


@pytest.mark.parametrize(
    ("limits", "message"),
    [
        ({"minFrames": 8, "maxFrames": 4}, "below minFrames|below min_frames"),
        ({"maxFrames": "many"}, "maxFrames"),
        ({"min_frames": 2, "surprise": 1}, "surprise"),
    ],
)
def test_a_malformed_limits_declaration_is_a_health_problem(
    tmp_path: Path, limits: object, message: str
) -> None:
    remote = remote_motion(tmp_path, limits)
    assert remote.motion_limits is None
    health = remote.health()
    assert health.status is pl.HealthStatus.ERROR and "motionLimits" in health.message
    assert re.search(message, health.message), health.message
    remote.close()


def test_a_cache_hit_clip_takes_its_run_and_data_from_the_originating_run(
    client: TestClient, folder: Path
) -> None:
    first = run_job(client, motion_job("motion.fake-fixed-size", frames=5, useCache=True))
    second = run_job(client, motion_job("motion.fake-fixed-size", frames=5, useCache=True))
    assert second["id"] != first["id"] and second["outputs"] == first["outputs"]  # served from the cache
    r = client.put("/gaps/c001/c002/clip", json={"path": "./" + second["outputs"][0]}, headers=AUTH)
    assert r.status_code == 200, r.text
    clip = gap(client)["clip"]
    assert clip["path"] == first["outputs"][0] and clip["runId"] == first["id"]
    assert (clip["frames"], clip["fps"], clip["width"], clip["height"]) == (5, 8, 64, 40)


def test_deleting_a_cut_drops_the_clip_of_its_gap(client: TestClient, folder: Path) -> None:
    info = run_job(client, motion_job("motion.fake-fixed-size", frames=4))
    assert (
        client.put("/gaps/c001/c002/clip", json={"path": info["outputs"][0]}, headers=AUTH).status_code == 200
    )
    assert client.post("/cuts/delete", json={"ids": ["c002"]}, headers=AUTH).status_code == 200
    project = client.get("/project", headers=AUTH).json()["project"]
    assert all(g.get("clip") is None for g in project["gaps"])
    assert all(g.clip is None for g in open_project(folder).project.all_gaps())


def test_accepting_a_key_drops_the_clip_and_the_split_gap_takes_none(
    client: TestClient, folder: Path
) -> None:
    clip = run_job(client, motion_job("motion.fake-fixed-size", frames=4))["outputs"][0]
    assert client.put("/gaps/c001/c002/clip", json={"path": clip}, headers=AUTH).status_code == 200
    still = run_job(
        client,
        {
            "pluginId": "generate.fake-blend",
            "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png", "count": 1},
            "settings": {},
            "gap": ["c001", "c002"],
        },
    )["outputs"][0]
    assert client.put("/gaps/c001/c002/chosen", json={"chosen": [still]}, headers=AUTH).status_code == 200
    r = client.post("/gaps/c001/c002/keys", json={"path": still, "timeFrames": 6}, headers=AUTH)
    assert r.status_code == 200, r.text
    assert gap(client).get("clip") is None  # a clip of the whole gap no longer fits once a key splits it
    r = client.put("/gaps/c001/c002/clip", json={"path": clip}, headers=AUTH)
    assert r.status_code == 400 and "active gap" in r.text


def test_a_gap_whose_cuts_are_no_longer_adjacent_takes_no_clip(client: TestClient, folder: Path) -> None:
    clip = run_job(client, motion_job("motion.fake-fixed-size", frames=4))["outputs"][0]
    assert client.put("/cuts/order", json={"order": ["c002", "c001"]}, headers=AUTH).status_code == 200
    r = client.put("/gaps/c001/c002/clip", json={"path": clip}, headers=AUTH)
    assert r.status_code == 400 and "active gap" in r.text


def test_a_motion_output_that_is_not_a_clip_file_is_refused(tmp_path: Path) -> None:
    op = create(tmp_path / "p")
    for cut in ("a", "b"):
        (op.folder / "cuts" / f"{cut}.png").write_bytes(b"x")
    op.project = op.project.model_copy(
        update={"cuts": [pl_cut("a"), pl_cut("b")]},
    )
    (op.folder / "runs" / "r1").mkdir(parents=True)
    for name in ("still.png", "clip.mov", "clip.gif"):
        (op.folder / "runs" / "r1" / name).write_bytes(b"x")
    outputs = ["runs/r1/still.png", "runs/r1/clip.mov", "runs/r1/clip.gif"]
    gap_ops.record_run(op, "a", "b", Run(plugin="motion.odd@1", outputs=outputs))
    for bad in outputs[:2]:
        with pytest.raises(GapError, match="not a clip file"):
            gap_ops.set_clip(op, "a", "b", bad)
    gap_ops.set_clip(op, "a", "b", "runs/r1/clip.gif")
    assert op.project.gaps[0].clip is not None


def pl_cut(cut_id: str) -> Cut:
    return Cut(id=cut_id, src=f"cuts/{cut_id}.png")


def test_a_clip_that_disagrees_with_its_plugin_limits_is_refused(client: TestClient, folder: Path) -> None:
    info = run_job(client, motion_job("motion.fake-fixed-size", frames=4))
    clip = info["outputs"][0]
    client.post("/project/close", headers=AUTH)
    op = open_project(folder)
    limits = fake.FakeFixedSize.motion_limits

    def record(**data: object) -> Any:
        return SimpleNamespace(
            id=info["id"], outputs=[clip], data={"frames": 4, "fps": 8, "width": 64, "height": 40, **data}
        )

    for data, message in (
        ({"frames": 40}, "at most 16 frames"),
        ({"fps": 24}, "24 fps, the plugin declares 8"),
        ({"width": 512, "height": 320}, "size 512x320, the plugin declares 64x40"),
    ):
        with pytest.raises(GapError, match=message):
            gap_ops.set_clip(op, "c001", "c002", clip, record(**data), limits)
    gap_ops.set_clip(op, "c001", "c002", clip, record(), limits)
    assert op.project.gaps[0].clip is not None and op.project.gaps[0].clip.frames == 4
