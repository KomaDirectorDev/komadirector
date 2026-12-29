"""Timeline time model (docs/plan.md §7): gap lengths, key offsets and ripple rules."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from komadirector import project as pj
from komadirector.api import ApiConfig, create_app
from komadirector.project import cuts, gaps
from komadirector.project.model import ProjectSettings
from komadirector.project.timeline import TimelineError, build_timeline, edit_item, set_gap_duration

TOKEN = "test-token"
ORIGIN = "app://komadirector"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def png(path: Path, size: tuple[int, int] = (20, 20)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (90, 90, 90)).save(path, "PNG")
    return path


def make_project(tmp_path: Path, *, fps: int = 30) -> pj.OpenProject:
    op = pj.create(tmp_path / "proj", ProjectSettings(fps=fps))
    c1 = png(tmp_path / "src/c1.png", (20, 20))
    c2 = png(tmp_path / "src/c2.png", (20, 20))
    c3 = png(tmp_path / "src/c3.png", (20, 20))
    cuts.import_files(op, [c1, c2, c3])
    return op


def test_key_offset_holds_left_cut_and_places_key_at_offset(tmp_path: Path) -> None:
    op = make_project(tmp_path)
    k1_path = "gaps/k1.png"
    png(op.resolve(k1_path))
    gaps.set_chosen(op, "c001", "c002", [k1_path])
    gaps.accept_key(op, "c001", "c002", k1_path, time_frames=12)

    build_timeline(op)
    tl = op.project.timeline
    # c001 (cut) -> c001 (hold 12f) -> k1 (15f) -> c002 -> c003
    assert [it.ref for it in tl] == ["c001", "c001", k1_path, "c002", "c003"]
    cut1_end = tl[0].duration_frames
    assert tl[1].time_frames == cut1_end
    assert tl[1].duration_frames == 12
    assert tl[2].time_frames == cut1_end + 12
    assert tl[2].duration_frames == 15
    assert tl[3].time_frames == cut1_end + 27


def test_rule1_cut_and_gap_duration_ripple_while_keys_keep_offsets(tmp_path: Path) -> None:
    op = make_project(tmp_path)
    k1_path = "gaps/k1.png"
    png(op.resolve(k1_path))
    gaps.set_chosen(op, "c001", "c002", [k1_path])
    gaps.accept_key(op, "c001", "c002", k1_path, time_frames=10)
    build_timeline(op)

    # Editing cut c001 ripples everything; key keeps offset 10 from c001 end.
    edit_item(op, 0, "c001", {"durationFrames": 50})
    tl = op.project.timeline
    assert tl[0].duration_frames == 50
    assert tl[1].time_frames == 50 and tl[1].duration_frames == 10
    assert tl[2].time_frames == 60 and tl[2].duration_frames == 15
    assert tl[3].time_frames == 75
    assert op.project.keys[0].time_frames == 10

    # Lengthening gap c001 -> c002 from 25 to 40 ripples c002 and c003; key keeps offset 10.
    assert set_gap_duration(op, "c001", "c002", 40)
    tl = op.project.timeline
    assert tl[1].duration_frames == 10
    assert tl[2].time_frames == 60 and tl[2].duration_frames == 30
    assert tl[3].time_frames == 90
    assert op.project.keys[0].time_frames == 10


def test_rule2_in_gap_edit_moves_only_next_boundary_and_last_item_ripples(tmp_path: Path) -> None:
    op = make_project(tmp_path)
    k1_path, k2_path = "gaps/k1.png", "gaps/k2.png"
    png(op.resolve(k1_path))
    png(op.resolve(k2_path))
    gaps.set_chosen(op, "c001", "c002", [k1_path])
    gaps.accept_key(op, "c001", "c002", k1_path, time_frames=10)
    k1_id = op.project.keys[0].id
    gaps.set_chosen(op, k1_id, "c002", [k2_path])
    gaps.accept_key(op, k1_id, "c002", k2_path, time_frames=10)
    k2_id = op.project.keys[1].id
    build_timeline(op)
    # Gap span = 10 (hold) + 10 (k1) + 15 (k2) = 35.
    cut2_start = op.project.timeline[4].time_frames

    # Lengthening hold (index 1) from 10 to 14 moves k1 by +4, keeps k2 at root offset 20, keeps c002 fixed.
    edit_item(op, 1, "c001", {"durationFrames": 14})
    tl = op.project.timeline
    assert tl[1].duration_frames == 14
    assert tl[2].duration_frames == 6  # k1 shrank from 10 to 6
    assert tl[3].duration_frames == 15  # k2 untouched
    assert tl[4].time_frames == cut2_start  # c002 untouched
    keys = {k.id: k.time_frames for k in op.project.keys}
    assert keys[k1_id] == 14
    assert keys[k2_id] == 6  # still at root offset 14 + 6 = 20

    # Lengthening the last item (k2, index 3) lengthens the gap and ripples c002.
    edit_item(op, 3, k2_path, {"durationFrames": 25})
    assert op.project.timeline[4].time_frames == cut2_start + 10


def test_rule3_refuses_invalid_key_move_and_gap_shortening_naming_key(tmp_path: Path) -> None:
    op = make_project(tmp_path)
    k1_path, k2_path = "gaps/k1.png", "gaps/k2.png"
    png(op.resolve(k1_path))
    png(op.resolve(k2_path))
    gaps.set_chosen(op, "c001", "c002", [k1_path])
    gaps.accept_key(op, "c001", "c002", k1_path, time_frames=12)
    k1_id = op.project.keys[0].id
    gaps.set_chosen(op, k1_id, "c002", [k2_path])
    gaps.accept_key(op, k1_id, "c002", k2_path, time_frames=8)
    k2_id = op.project.keys[1].id
    build_timeline(op)
    # Gap span = 12 + 8 + 15 = 35.

    # Moving k1 to 0 or past gap end is refused and names k1.
    with pytest.raises(gaps.GapError, match=k1_id):
        gaps.set_key_time(op, k1_id, 0)
    with pytest.raises(gaps.GapError, match=k1_id):
        gaps.set_key_time(op, k1_id, 35)

    # Moving k1 so k2 (offset 8 inside right child) falls outside the gap is refused and names k2.
    with pytest.raises(gaps.GapError, match=k2_id):
        gaps.set_key_time(op, k1_id, 27)

    # Shortening gap c001 -> c002 to 20 puts k2 (root offset 20) at the boundary -> refused, names k2.
    with pytest.raises(TimelineError, match=k2_id):
        set_gap_duration(op, "c001", "c002", 20)

    # Shortening gap c001 -> c002 to 12 puts k1 at the boundary -> refused, names k1.
    with pytest.raises(TimelineError, match=k1_id):
        set_gap_duration(op, "c001", "c002", 12)

    # Valid move via set_key_time syncs the timeline without moving c002.
    cut2_start = op.project.timeline[4].time_frames
    gaps.set_key_time(op, k1_id, 15)
    assert op.project.keys[0].time_frames == 15
    assert op.project.timeline[1].duration_frames == 15
    assert op.project.timeline[4].time_frames == cut2_start


def test_rule4_non_key_chosen_images_share_leaf_span_evenly_and_borrow_from_next(tmp_path: Path) -> None:
    op = make_project(tmp_path)
    k1_path, a_path, b_path = "gaps/k1.png", "gaps/a.png", "gaps/b.png"
    for p in (k1_path, a_path, b_path):
        png(op.resolve(p))
    gaps.set_chosen(op, "c001", "c002", [k1_path])
    gaps.accept_key(op, "c001", "c002", k1_path, time_frames=15)
    k1_id = op.project.keys[0].id
    gaps.set_chosen(op, "c001", k1_id, [a_path, b_path])
    build_timeline(op)

    # Left leaf (c001, k1) has span 15 and two chosen images -> split evenly as 8 and 7 (no hold).
    tl = op.project.timeline
    assert [it.ref for it in tl] == ["c001", a_path, b_path, k1_path, "c002", "c003"]
    assert tl[1].duration_frames == 8
    assert tl[2].duration_frames == 7
    assert tl[3].time_frames == tl[0].duration_frames + 15
    cut2_start = tl[4].time_frames

    # Editing a_path from 8 to 11 takes 3 frames from b_path (7 -> 4); k1 and c002 do not move.
    edit_item(op, 1, a_path, {"durationFrames": 11})
    tl = op.project.timeline
    assert tl[1].duration_frames == 11
    assert tl[2].duration_frames == 4
    assert tl[3].time_frames == tl[0].duration_frames + 15
    assert tl[4].time_frames == cut2_start

    # Lengthening a_path to 15 leaves 0 frames for b_path -> refused.
    with pytest.raises(TimelineError, match="at least 1 frame"):
        edit_item(op, 1, a_path, {"durationFrames": 15})


def test_gap_duration_route_over_http(tmp_path: Path) -> None:
    op = make_project(tmp_path)
    k1_path = "gaps/k1.png"
    png(op.resolve(k1_path))
    gaps.set_chosen(op, "c001", "c002", [k1_path])
    gaps.accept_key(op, "c001", "c002", k1_path, time_frames=10)
    k1_id = op.project.keys[0].id
    build_timeline(op)

    client = TestClient(
        create_app(ApiConfig(token=TOKEN, allowed_origins=[ORIGIN], allowed_hosts=["testserver"]))
    )
    assert client.post("/project/open", json={"folder": str(op.folder)}, headers=AUTH).status_code == 200

    res = client.put(
        "/gaps/c001/c002/duration",
        json={"folder": str(op.folder), "durationFrames": 40},
        headers=AUTH,
    )
    assert res.status_code == 200, res.text
    tl = res.json()["project"]["timeline"]
    assert tl[2]["durationFrames"] == 30

    bad = client.put(
        "/gaps/c001/c002/duration",
        json={"folder": str(op.folder), "durationFrames": 10},
        headers=AUTH,
    )
    assert bad.status_code == 400
    assert k1_id in bad.json()["error"]["message"]


def test_accept_key_omitted_time_lands_in_middle_and_explicit_zero_refused(tmp_path: Path) -> None:
    op = make_project(tmp_path)
    k1_path, k2_path = "gaps/k1.png", "gaps/k2.png"
    png(op.resolve(k1_path))
    png(op.resolve(k2_path))
    gaps.set_chosen(op, "c001", "c002", [k1_path])
    build_timeline(op)
    # Gap c001 -> c002 has 15 frames on the timeline. Explicit 0 is refused; omitted lands at 15 // 2 = 7.
    with pytest.raises(gaps.GapError, match="k0001"):
        gaps.accept_key(op, "c001", "c002", k1_path, time_frames=0)
    gaps.accept_key(op, "c001", "c002", k1_path)
    k1 = op.project.keys[0]
    assert k1.time_frames == 7

    # Child gap (c001, k1) has span 7: explicit 7 is refused, omitted lands at 7 // 2 = 3.
    gaps.set_chosen(op, "c001", k1.id, [k2_path])
    with pytest.raises(gaps.GapError, match="k0002"):
        gaps.accept_key(op, "c001", k1.id, k2_path, time_frames=7)
    gaps.accept_key(op, "c001", k1.id, k2_path)
    assert op.project.keys[1].time_frames == 3
