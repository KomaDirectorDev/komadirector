"""Timeline time model (docs/plan.md §7): gap lengths, key offsets and ripple rules."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from komadirector import project as pj
from komadirector.api import ApiConfig, create_app
from komadirector.project import cuts, gaps, undo
from komadirector.project.model import ProjectSettings
from komadirector.project.timeline import (
    TimelineError,
    build_timeline,
    edit_item,
    out_of_date,
    set_gap_duration,
)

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


@pytest.mark.parametrize("side", ["left", "right"])
@pytest.mark.parametrize("built_first", [False, True])
def test_move_outer_key_with_nested_untimed_key(tmp_path: Path, side: str, built_first: bool) -> None:
    """Issue #152: two nested keys made before the first build allow moving the outer key."""
    op = make_project(tmp_path)
    outer, inner = "gaps/outer.png", "gaps/inner.png"
    png(op.resolve(outer))
    png(op.resolve(inner))
    gaps.set_chosen(op, "c001", "c002", [outer])
    gaps.accept_key(op, "c001", "c002", outer)
    k1 = op.project.keys[0].id
    child_pair = ("c001", k1) if side == "left" else (k1, "c002")
    gaps.set_chosen(op, *child_pair, [inner])
    gaps.accept_key(op, *child_pair, inner)
    k2 = op.project.keys[1].id
    assert {k.id: k.time_frames for k in op.project.keys} == {k1: 0, k2: 0}

    if built_first:
        build_timeline(op)
        assert {k.id: k.time_frames for k in op.project.keys} == {k1: 0, k2: 0}
        assert not out_of_date(op)

    # Moving the outer key works without refusing the untimed inner key.
    gaps.set_key_time(op, k1, 10)
    assert {k.id: k.time_frames for k in op.project.keys} == {k1: 10, k2: 0}
    assert out_of_date(op)

    # Reopening before build keeps the move intact.
    again = pj.open_project(op.folder)
    assert again.project == op.project

    # Building places the inner key, keeps every image >= 1 frame, and clears out_of_date.
    build_timeline(again)
    times = {k.id: k.time_frames for k in again.project.keys}
    assert times[k1] == 10
    assert times[k2] > 0
    assert all(item.duration_frames >= 1 for item in again.project.timeline)
    assert not out_of_date(again)
    assert not build_timeline(again).changed
    assert pj.open_project(again.folder).project == again.project


@pytest.mark.parametrize("built_first", [False, True])
def test_move_keys_at_three_nested_levels(tmp_path: Path, built_first: bool) -> None:
    """Three levels of nested untimed keys can be moved in any order, before or after a build."""
    op = make_project(tmp_path)
    p1, p2, p3 = "gaps/k1.png", "gaps/k2.png", "gaps/k3.png"
    for p in (p1, p2, p3):
        png(op.resolve(p))
    gaps.set_chosen(op, "c001", "c002", [p1])
    gaps.accept_key(op, "c001", "c002", p1)
    gaps.set_chosen(op, "c001", "k0001", [p2])
    gaps.accept_key(op, "c001", "k0001", p2)
    gaps.set_chosen(op, "c001", "k0002", [p3])
    gaps.accept_key(op, "c001", "k0002", p3)
    if built_first:
        build_timeline(op)

    # Needs at least 3 frames before k0001 (1 before k0003, 1 for k0003, 1 for k0002).
    before = op.project
    with pytest.raises(gaps.GapError) as refused:
        gaps.set_key_time(op, "k0001", 2)
    assert "offset (0)" not in str(refused.value)
    assert op.project == before

    gaps.set_key_time(op, "k0001", 12)
    assert {k.id: k.time_frames for k in op.project.keys} == {"k0001": 12, "k0002": 0, "k0003": 0}
    gaps.set_key_time(op, "k0002", 6)
    assert {k.id: k.time_frames for k in op.project.keys} == {"k0001": 12, "k0002": 6, "k0003": 0}
    gaps.set_key_time(op, "k0003", 3)
    assert {k.id: k.time_frames for k in op.project.keys} == {"k0001": 12, "k0002": 6, "k0003": 3}
    if built_first:
        assert not out_of_date(op)
    build_timeline(op)
    assert not out_of_date(op)
    assert pj.open_project(op.folder).project == op.project


def test_move_nested_untimed_key_refusals_change_nothing(tmp_path: Path) -> None:
    """Refusals enforce order and minimum frames without exposing an unset 0 offset."""
    op = make_project(tmp_path)
    p1, p2, p3 = "gaps/k1.png", "gaps/k2.png", "gaps/k3.png"
    for p in (p1, p2, p3):
        png(op.resolve(p))
    gaps.set_chosen(op, "c001", "c002", [p1])
    gaps.accept_key(op, "c001", "c002", p1)
    gaps.set_chosen(op, "c001", "k0001", [p2])
    gaps.accept_key(op, "c001", "k0001", p2)
    gaps.set_chosen(op, "k0002", "k0001", [p3])
    gaps.accept_key(op, "k0002", "k0001", p3, time_frames=5)

    # k0002 needs >= 1 frame before it and k0003 is 5 frames after k0002 (+1 for k0003) -> needs >= 7.
    before = op.project
    with pytest.raises(gaps.GapError) as refused:
        gaps.set_key_time(op, "k0001", 6)
    assert "offset (0)" not in str(refused.value)
    assert "k0002" in str(refused.value)
    assert op.project == before

    gaps.set_key_time(op, "k0001", 7)
    assert {k.id: k.time_frames for k in op.project.keys} == {"k0001": 7, "k0002": 0, "k0003": 5}
    build_timeline(op)
    assert {k.id: k.time_frames for k in op.project.keys} == {"k0001": 7, "k0002": 1, "k0003": 5}
    assert all(item.duration_frames >= 1 for item in op.project.timeline)


def test_undo_redo_rebuild_reopen_after_moving_nested_untimed_key(tmp_path: Path) -> None:
    """Undo, Redo, rebuild and reopen all stay coherent after moving an outer untimed key."""
    op = make_project(tmp_path)
    c4 = png(tmp_path / "src/c4.png", (20, 20))
    cuts.import_files(op, [c4])
    outer, inner = "gaps/outer.png", "gaps/inner.png"
    png(op.resolve(outer))
    png(op.resolve(inner))

    cuts.delete(op, ["c004"])
    step_id = op.history.undo[-1].id

    gaps.set_chosen(op, "c001", "c002", [outer])
    gaps.accept_key(op, "c001", "c002", outer)
    gaps.set_chosen(op, "c001", "k0001", [inner])
    gaps.accept_key(op, "c001", "k0001", inner)
    gaps.set_key_time(op, "k0001", 10)

    undo.undo(op, step_id)
    assert [c.id for c in op.project.cuts] == ["c001", "c002", "c003", "c004"]
    assert {k.id: k.time_frames for k in op.project.keys} == {"k0001": 10, "k0002": 0}

    undo.redo(op, op.history.redo[-1].id)
    assert [c.id for c in op.project.cuts] == ["c001", "c002", "c003"]
    assert {k.id: k.time_frames for k in op.project.keys} == {"k0001": 10, "k0002": 0}

    build_timeline(op)
    assert not out_of_date(op)
    assert all(item.duration_frames >= 1 for item in op.project.timeline)
    assert pj.open_project(op.folder).project == op.project


@pytest.mark.parametrize("built_first", [False, True])
def test_rebuild_keeps_moved_outer_key_with_three_left_nested_keys(tmp_path: Path, built_first: bool) -> None:
    """A1 case 1: three keys in left child gaps, outer moved to 10; rebuild keeps k1 at 10."""
    op = make_project(tmp_path)
    p1, p2, p3 = "gaps/k1.png", "gaps/k2.png", "gaps/k3.png"
    for p in (p1, p2, p3):
        png(op.resolve(p))
    gaps.set_chosen(op, "c001", "c002", [p1])
    gaps.accept_key(op, "c001", "c002", p1)
    gaps.set_chosen(op, "c001", "k0001", [p2])
    gaps.accept_key(op, "c001", "k0001", p2)
    gaps.set_chosen(op, "c001", "k0002", [p3])
    gaps.accept_key(op, "c001", "k0002", p3)
    if built_first:
        build_timeline(op)

    gaps.set_key_time(op, "k0001", 10)
    build_timeline(op)
    times = {k.id: k.time_frames for k in op.project.keys}
    assert times["k0001"] == 10
    assert 0 < times["k0003"] < times["k0002"] < 10
    assert all(item.duration_frames >= 1 for item in op.project.timeline)
    assert not out_of_date(op)
    assert not build_timeline(op).changed


@pytest.mark.parametrize("built_first", [False, True])
def test_rebuild_keeps_moved_outer_key_with_chosen_image_before_inner(
    tmp_path: Path, built_first: bool
) -> None:
    """A1 case 2: two keys with an image before the inner key, outer moved to 10; rebuild keeps k1."""
    op = make_project(tmp_path)
    p1, p2, extra = "gaps/k1.png", "gaps/k2.png", "gaps/extra.png"
    for p in (p1, p2, extra):
        png(op.resolve(p))
    gaps.set_chosen(op, "c001", "c002", [p1])
    gaps.accept_key(op, "c001", "c002", p1)
    gaps.set_chosen(op, "c001", "k0001", [p2])
    gaps.accept_key(op, "c001", "k0001", p2)
    gaps.set_chosen(op, "c001", "k0002", [extra])
    if built_first:
        build_timeline(op)

    gaps.set_key_time(op, "k0001", 10)
    build_timeline(op)
    times = {k.id: k.time_frames for k in op.project.keys}
    assert times["k0001"] == 10
    assert 0 < times["k0002"] < 10
    assert all(item.duration_frames >= 1 for item in op.project.timeline)
    assert not out_of_date(op)
    assert not build_timeline(op).changed


def test_timeline_edit_in_mixed_unset_key_gap_asks_for_rebuild(tmp_path: Path) -> None:
    """B1: editing an item duration in an out-of-date gap with an unset key asks for a rebuild first."""
    op = make_project(tmp_path)
    a, b, c = "gaps/a.png", "gaps/b.png", "gaps/c.png"
    for p in (a, b, c):
        png(op.resolve(p))
    gaps.set_chosen(op, "c001", "c002", [a])
    gaps.accept_key(op, "c001", "c002", a)
    gaps.set_chosen(op, "c001", "k0001", [b, c])
    gaps.accept_key(op, "c001", "k0001", c)
    build_timeline(op)
    # Gap has [b(15), c(15), a(15)], span = 45. Move outer key to 25; inner key stays unset (0).
    gaps.set_key_time(op, "k0001", 25)
    assert {k.id: k.time_frames for k in op.project.keys} == {"k0001": 25, "k0002": 0}
    assert out_of_date(op)

    before = op.project
    with pytest.raises(TimelineError, match="Rebuild the timeline, then make this change again"):
        edit_item(op, 1, b, {"durationFrames": 20})
    assert op.project == before

    # After a rebuild, the edit works and keeps b at 20.
    build_timeline(op)
    assert edit_item(op, 1, b, {"durationFrames": 20})
    assert op.project.timeline[1].duration_frames == 20
    assert {k.id: k.time_frames for k in op.project.keys} == {"k0001": 25, "k0002": 20}


def test_rebuild_keeps_30_frame_gap_when_outer_key_moves_before_unset_right_key(tmp_path: Path) -> None:
    """A3 case 1: 30-frame gap with unset key in right child, outer moved to 20; rebuild keeps 30 frames."""
    op = make_project(tmp_path)
    p1, p2 = "gaps/k1.png", "gaps/k2.png"
    png(op.resolve(p1))
    png(op.resolve(p2))
    gaps.set_chosen(op, "c001", "c002", [p1])
    gaps.accept_key(op, "c001", "c002", p1)
    gaps.set_chosen(op, "k0001", "c002", [p2])
    gaps.accept_key(op, "k0001", "c002", p2)
    build_timeline(op)
    assert sum(it.duration_frames for it in op.project.timeline[1:3]) == 30

    gaps.set_key_time(op, "k0001", 20)
    built = build_timeline(op)
    assert not built.dropped
    assert sum(it.duration_frames for it in op.project.timeline[1:4]) == 30
    times = {k.id: k.time_frames for k in op.project.keys}
    assert times["k0001"] == 20
    assert 0 < times["k0002"] < 10
    assert not out_of_date(op)


def test_rebuild_keeps_user_set_60_frame_gap_when_outer_key_moves_before_unset_right_key(
    tmp_path: Path,
) -> None:
    """A3 case 2: 60-frame user-set gap, outer moved to 50; rebuild keeps 60 frames.

    The set length is stored as the 45 frames of the last image. Only 10 frames are left after the moved
    key, so the build names that image's own length as lost, although the length of the gap stays.
    """
    op = make_project(tmp_path)
    p1, p2 = "gaps/k1.png", "gaps/k2.png"
    png(op.resolve(p1))
    png(op.resolve(p2))
    gaps.set_chosen(op, "c001", "c002", [p1])
    gaps.accept_key(op, "c001", "c002", p1)
    gaps.set_chosen(op, "k0001", "c002", [p2])
    gaps.accept_key(op, "k0001", "c002", p2)
    build_timeline(op)
    assert set_gap_duration(op, "c001", "c002", 60)

    gaps.set_key_time(op, "k0001", 50)
    built = build_timeline(op)
    assert [(edit.ref, edit.edited) for edit in built.dropped] == [(p2, ["durationFrames"])]
    assert sum(it.duration_frames for it in op.project.timeline[1:4]) == 60
    times = {k.id: k.time_frames for k in op.project.keys}
    assert times["k0001"] == 50
    assert 0 < times["k0002"] < 10
    assert not out_of_date(op)


def test_rebuild_keeps_30_frame_gap_when_inner_key_moves_with_outer_unset(tmp_path: Path) -> None:
    """A3 case 3: 30-frame gap, inner key moved to 20 with outer unset; rebuild keeps 30 frames."""
    op = make_project(tmp_path)
    p1, p2 = "gaps/k1.png", "gaps/k2.png"
    png(op.resolve(p1))
    png(op.resolve(p2))
    gaps.set_chosen(op, "c001", "c002", [p1])
    gaps.accept_key(op, "c001", "c002", p1)
    gaps.set_chosen(op, "c001", "k0001", [p2])
    gaps.accept_key(op, "c001", "k0001", p2)
    build_timeline(op)
    assert sum(it.duration_frames for it in op.project.timeline[1:3]) == 30

    gaps.set_key_time(op, "k0002", 20)
    built = build_timeline(op)
    assert not built.dropped
    assert sum(it.duration_frames for it in op.project.timeline[1:4]) == 30
    times = {k.id: k.time_frames for k in op.project.keys}
    assert times["k0002"] == 20
    assert 20 < times["k0001"] < 30
    assert not out_of_date(op)
