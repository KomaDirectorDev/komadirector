"""The timeline is out of date exactly when a build would change what it shows (#129)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from komadirector import project as pj
from komadirector.api import ApiConfig, create_app
from komadirector.assistant.mcp_server import _summary
from komadirector.project import cuts, gaps, undo
from komadirector.project.model import ProjectSettings
from komadirector.project.timeline import (
    DroppedEdit,
    TimelineError,
    build_timeline,
    edit_item,
    out_of_date,
    set_gap_duration,
)

AUTH = {"Authorization": "Bearer t"}
A, B, C, D = (f"gaps/x/{name}.png" for name in "abcd")


def png(path: Path, size: tuple[int, int] = (20, 20)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (90, 90, 90)).save(path, "PNG")
    return path


@pytest.fixture
def op(tmp_path: Path) -> pj.OpenProject:
    """Three cuts and four images that can be chosen, without a timeline."""
    op = pj.create(tmp_path / "project", ProjectSettings(fps=30))
    cuts.import_files(op, [png(tmp_path / f"src/{i}.png") for i in range(3)])
    for rel in (A, B, C, D):
        png(op.resolve(rel))
    return op


@pytest.fixture
def early_key(op: pj.OpenProject) -> pj.OpenProject:
    """The steps of the issue: three images, a built timeline, the third one made a key at frame 1."""
    gaps.set_chosen(op, "c001", "c002", [A, B, C])
    build_timeline(op)
    gaps.accept_key(op, "c001", "c002", C, time_frames=1)
    return op


def frames(op: pj.OpenProject) -> list[tuple[str, int]]:
    return [(item.ref, item.duration_frames) for item in op.project.timeline]


def key_times(op: pj.OpenProject) -> dict[str, int]:
    return {key.id: key.time_frames for key in op.project.keys}


# ------------------------------------------------------------------ keys


def test_make_key_marks_the_timeline_until_the_build_places_it(early_key: pj.OpenProject) -> None:
    op = early_key
    assert out_of_date(op)
    build_timeline(op)
    assert not out_of_date(op)


def test_make_key_where_the_image_already_plays_changes_nothing(op: pj.OpenProject) -> None:
    gaps.set_chosen(op, "c001", "c002", [A, B, C])
    build_timeline(op)
    gaps.accept_key(op, "c001", "c002", C, time_frames=30)
    assert not out_of_date(op)
    before = op.project
    build_timeline(op)
    assert op.project == before


def test_moving_a_key_keeps_the_timeline_in_step(early_key: pj.OpenProject) -> None:
    op = early_key
    gaps.set_key_time(op, "k0001", 10)
    assert not out_of_date(op)
    gaps.set_key_time(op, "k0001", 20)
    assert not out_of_date(op)


@pytest.mark.parametrize("reopen", [False, True])
def test_shortening_before_an_unplaced_key_says_what_to_do(early_key: pj.OpenProject, reopen: bool) -> None:
    op = pj.open_project(early_key.folder) if reopen else early_key
    before = op.project
    with pytest.raises(TimelineError, match="Rebuild the timeline, then make this change again") as refused:
        edit_item(op, 2, B, {"durationFrames": 10})
    assert "offset" not in str(refused.value) and "k0001" not in str(refused.value)
    assert op.project == before

    build_timeline(op)
    assert frames(op)[1:4] == [(A, 1), (B, 1), (C, 43)]
    assert edit_item(op, 2, B, {"durationFrames": 5})
    assert key_times(op) == {"k0001": 6}
    assert not out_of_date(op)


def test_gap_length_refused_for_an_unplaced_key_says_what_to_do(early_key: pj.OpenProject) -> None:
    op = early_key
    with pytest.raises(TimelineError, match="Rebuild the timeline, then make this change again"):
        set_gap_duration(op, "c001", "c002", 60)
    build_timeline(op)
    assert set_gap_duration(op, "c001", "c002", 60)
    assert not out_of_date(op)


def test_a_refusal_that_a_build_does_not_help_keeps_its_reason(op: pj.OpenProject) -> None:
    gaps.set_chosen(op, "c001", "c002", [A, B])
    build_timeline(op)
    gaps.accept_key(op, "c001", "c002", B, time_frames=10)
    build_timeline(op)
    with pytest.raises(TimelineError, match=r"key 'k0001' at offset 10 must be inside gap"):
        set_gap_duration(op, "c001", "c002", 10)


def test_key_made_before_the_first_build_does_not_stop_an_edit(op: pj.OpenProject) -> None:
    """It has no offset, so there is none that a shorter image before it could make negative."""
    gaps.set_chosen(op, "c001", "c002", [A, B])
    gaps.accept_key(op, "c001", "c002", B)
    build_timeline(op)
    assert not out_of_date(op)
    assert edit_item(op, 1, A, {"durationFrames": 5})
    assert frames(op)[1:3] == [(A, 5), (B, 25)]
    assert edit_item(op, 1, A, {"durationFrames": 20})
    assert key_times(op) == {"k0001": 0}
    assert not out_of_date(op)


def test_edits_inside_a_gap_with_keys_do_not_mark_it(early_key: pj.OpenProject) -> None:
    op = early_key
    gaps.set_key_time(op, "k0001", 20)
    edit_item(op, 1, A, {"durationFrames": 4})  # A and B share the frames before the key unevenly
    edit_item(op, 3, C, {"durationFrames": 50})
    set_gap_duration(op, "c001", "c002", 90)
    assert not out_of_date(op)


# ------------------------------------------------------------------ a refusal on a timeline to be rebuilt


def key_at(op: pj.OpenProject, frame: int) -> None:
    """A, B and C share 45 frames on the timeline, and C is a key at `frame` that no build placed yet."""
    gaps.set_chosen(op, "c001", "c002", [A, B, C])
    build_timeline(op)
    gaps.accept_key(op, "c001", "c002", C, time_frames=frame)


@pytest.mark.parametrize(
    ("frame", "length", "works"),
    [(10, 10, False), (10, 5, False), (1, 2, False), (1, 60, True), (10, 12, True), (10, 11, True)],
)
def test_gap_length_says_rebuild_only_when_it_then_works(
    op: pj.OpenProject, frame: int, length: int, works: bool
) -> None:
    key_at(op, frame)
    before = op.project
    with pytest.raises(TimelineError) as refused:
        set_gap_duration(op, "c001", "c002", length)
    assert op.project == before
    assert ("Rebuild the timeline" in str(refused.value)) == works
    build_timeline(op)
    if works:
        assert set_gap_duration(op, "c001", "c002", length)
    else:
        with pytest.raises(TimelineError) as again:
            set_gap_duration(op, "c001", "c002", length)
        assert str(again.value) == str(refused.value), "the reason is the one that stays"


@pytest.mark.parametrize(
    ("frame", "item", "length", "works"),
    [
        (1, (2, B), 10, True),  # C would go 5 frames before its place at 1; 1/1/43 has room
        (20, (2, B), 34, True),  # C has 15 frames to give now, and 25 after the build: 10/10/25
        (20, (2, B), 35, False),  # B needs 25 more, and C must keep one of its 25
        (20, (1, A), 30, False),  # B has 15 frames now and 10 then, and must keep one
    ],
)
def test_item_edit_says_rebuild_only_when_it_then_works(
    op: pj.OpenProject, frame: int, item: tuple[int, str], length: int, works: bool
) -> None:
    key_at(op, frame)
    try:
        edit_item(op, *item, {"durationFrames": length})
        refusal = ""
    except TimelineError as e:
        refusal = str(e)
    assert ("Rebuild the timeline" in refusal) == works, refusal
    if refusal:
        build_timeline(op)
        if works:
            assert edit_item(op, *item, {"durationFrames": length})
        else:
            with pytest.raises(TimelineError):
                edit_item(op, *item, {"durationFrames": length})


def test_refused_edit_of_an_item_that_the_build_removes_says_so(op: pj.OpenProject) -> None:
    gaps.set_chosen(op, "c001", "c002", [A, B])
    build_timeline(op)
    gaps.set_chosen(op, "c001", "c002", [B])
    with pytest.raises(TimelineError, match="takes it off the timeline"):
        edit_item(op, 1, A, {"durationFrames": 30})
    gaps.set_chosen(op, "c001", "c002", [])
    with pytest.raises(TimelineError, match="plays nothing in it"):
        set_gap_duration(op, "c001", "c002", 1)


# ------------------------------------------------------------------ what a rebuild keeps


def test_rebuild_keeps_trims_in_a_gap_with_keys_that_did_not_change(op: pj.OpenProject) -> None:
    key_at(op, 30)
    edit_item(op, 1, A, {"durationFrames": 3})
    assert frames(op)[1:4] == [(A, 3), (B, 27), (C, 15)]
    gaps.set_transition(op, "c002", "c003", "fade")
    cuts.move(op, ["c003"], 0)  # another part of the project changed
    assert out_of_date(op)
    assert build_timeline(op).dropped == []
    assert frames(op)[2:5] == [(A, 3), (B, 27), (C, 15)]
    assert op.project.timeline[2].edited == ["durationFrames"]
    assert not out_of_date(op) and not build_timeline(op).changed


def test_rebuild_names_a_trim_that_a_moved_key_takes_back(op: pj.OpenProject) -> None:
    gaps.set_chosen(op, "c001", "c002", [A, B, C])
    build_timeline(op)
    edit_item(op, 1, A, {"durationFrames": 3, "motion": "zoom_in"})
    gaps.accept_key(op, "c001", "c002", C, time_frames=20)
    assert build_timeline(op).dropped == [DroppedEdit(A, ["durationFrames"])]
    assert frames(op)[1:4] == [(A, 10), (B, 10), (C, 25)]
    assert op.project.timeline[1].edited == ["motion"], "the other edit stays"


def test_rebuild_keeps_or_names_a_gap_length(op: pj.OpenProject) -> None:
    """The first point of #152, in a gap without keys."""
    gaps.set_chosen(op, "c001", "c002", [A, B])
    build_timeline(op)
    set_gap_duration(op, "c001", "c002", 60)
    assert build_timeline(op).dropped == []
    assert frames(op)[1:3] == [(A, 30), (B, 30)]
    # A second length is shared evenly again, as the first one was.
    set_gap_duration(op, "c001", "c002", 40)
    assert frames(op)[1:3] == [(A, 20), (B, 20)]
    # One more image: the two keep what they have. One less: it is named.
    gaps.set_chosen(op, "c001", "c002", [A, B, C])
    assert build_timeline(op).dropped == []
    assert frames(op)[1:4] == [(A, 20), (B, 20), (C, 15)]
    gaps.set_chosen(op, "c001", "c002", [A, C])
    assert build_timeline(op).dropped == [DroppedEdit(B, ["durationFrames"])]
    assert frames(op)[1:3] == [(A, 20), (C, 15)]


def test_rebuild_names_the_length_of_a_gap_that_its_images_make_longer(op: pj.OpenProject) -> None:
    gaps.set_chosen(op, "c001", "c002", [D])
    gaps.accept_key(op, "c001", "c002", D, time_frames=2)
    build_timeline(op)
    set_gap_duration(op, "c001", "c002", 3)
    gaps.set_chosen(op, "c001", "k0001", [A, B, C])
    assert build_timeline(op).dropped == [DroppedEdit(D, ["durationFrames"])]
    assert frames(op)[1:5] == [(A, 1), (B, 1), (C, 1), (D, 15)]


def test_an_image_in_two_gaps_keeps_each_edit_where_it_was_made(op: pj.OpenProject) -> None:
    gaps.set_chosen(op, "c001", "c002", [A])
    gaps.set_chosen(op, "c002", "c003", [A])
    build_timeline(op)
    edit_item(op, 1, A, {"durationFrames": 40})
    edit_item(op, 3, A, {"durationFrames": 50})
    gaps.set_chosen(op, "c001", "c002", [])
    assert build_timeline(op).dropped == [DroppedEdit(A, ["durationFrames"])]
    assert [count for ref, count in frames(op) if ref == A] == [50]


def unmarked(op: pj.OpenProject, change: Callable[[list[dict[str, Any]]], None]) -> pj.OpenProject:
    """The project as an earlier version saved it: `change` edits the items of the file."""
    path = op.folder / pj.PROJECT_FILE
    doc = json.loads(path.read_text(encoding="utf-8"))
    change(doc["timeline"])
    path.write_text(json.dumps(doc), encoding="utf-8")
    return pj.open_project(op.folder)


def test_project_of_an_earlier_version_with_a_doubled_transition_keeps_its_trim(op: pj.OpenProject) -> None:
    """The hold of a cut got the transition into the cut as well: a build takes it away, and only that."""
    gaps.set_chosen(op, "c002", "c003", [D])
    gaps.accept_key(op, "c002", "c003", D, time_frames=12)
    gaps.set_chosen(op, "k0001", "c003", [A, B])
    build_timeline(op)
    gaps.set_transition(op, "c001", "c002", "zoom")
    index = next(i for i, item in enumerate(op.project.timeline) if item.ref == A)
    edit_item(op, index, A, {"durationFrames": 3})

    def double(items: list[dict[str, Any]]) -> None:
        assert items[1]["ref"] == items[2]["ref"] == "c002"
        items[2]["transition"] = "zoom"

    op = unmarked(op, double)
    before = [(item.ref, item.duration_frames, item.edited) for item in op.project.timeline]
    assert out_of_date(op), "it does play the transition twice"
    assert build_timeline(op).dropped == []
    assert [(item.ref, item.duration_frames, item.edited) for item in op.project.timeline] == before
    assert [item.transition for item in op.project.timeline[:3]] == ["cut", "zoom", "cut"]
    assert not out_of_date(op)


def without_marks(items: list[dict[str, Any]]) -> None:
    """Earlier versions did not mark the items of a gap whose length was set."""
    for item in items:
        item["edited"] = []


@pytest.mark.parametrize(
    ("images", "length", "shares"), [([A, B], 60, [30, 30]), ([A, B, C], 46, [16, 15, 15]), ([A], 20, [20])]
)
def test_gap_length_set_in_an_earlier_version_is_kept_or_named(
    op: pj.OpenProject, images: list[str], length: int, shares: list[int]
) -> None:
    gaps.set_chosen(op, "c001", "c002", images)
    build_timeline(op)
    set_gap_duration(op, "c001", "c002", length)
    op = unmarked(op, without_marks)
    assert not out_of_date(op)
    build_timeline(op)
    assert frames(op)[1 : 1 + len(images)] == list(zip(images, shares, strict=True))

    op = unmarked(op, without_marks)
    gaps.set_chosen(op, "c001", "c002", [*images[:-1], D])
    assert build_timeline(op).dropped == [DroppedEdit(images[-1], ["durationFrames"])]
    shown = [*zip(images[:-1], shares[:-1], strict=True), (D, 15)]
    assert frames(op)[1 : 1 + len(images)] == shown


def test_durations_reset_to_automatic_are_not_marked_again(op: pj.OpenProject) -> None:
    gaps.set_chosen(op, "c001", "c002", [A, B])
    build_timeline(op)
    set_gap_duration(op, "c001", "c002", 40)
    edit_item(op, 2, B, {}, ["durationFrames"])
    edit_item(op, 1, A, {}, ["durationFrames"])
    assert frames(op)[1:3] == [(A, 15), (B, 20)], "the next image takes what the reset gives back"
    op = pj.open_project(op.folder)
    assert build_timeline(op).dropped == []
    assert [item.edited for item in op.project.timeline] == [[], [], [], [], []]


def test_gap_length_after_a_trim_marks_only_the_last_image(op: pj.OpenProject) -> None:
    gaps.set_chosen(op, "c001", "c002", [A, B, C])
    build_timeline(op)
    edit_item(op, 1, A, {"durationFrames": 5})
    set_gap_duration(op, "c001", "c002", 60)
    assert frames(op)[1:4] == [(A, 5), (B, 25), (C, 30)]
    assert [item.edited for item in op.project.timeline[1:4]] == [["durationFrames"], [], ["durationFrames"]]
    gaps.set_chosen(op, "c001", "c002", [A, C])
    assert build_timeline(op).dropped == [], "B got its frames from the trim of A, not from the author"
    assert frames(op)[1:3] == [(A, 5), (C, 30)]


# ------------------------------------------------------------------ transitions


def test_undo_of_a_removal_brings_a_transition_the_rebuilt_timeline_lacks(op: pj.OpenProject) -> None:
    gaps.set_transition(op, "c002", "c003", "fade")
    build_timeline(op)
    cuts.delete(op, ["c002"])
    assert out_of_date(op), "the last cut still fades in, but its gap with the fade is gone"
    build_timeline(op)
    assert not out_of_date(op)
    # The cut comes back on the timeline with its own item; only the fade into the next one is missing.
    undo.undo(op, op.history.undo[-1].id)
    assert [item.transition for item in op.project.timeline] == ["cut", "cut", "cut"]
    assert out_of_date(op)
    build_timeline(op)
    assert [item.transition for item in op.project.timeline] == ["cut", "cut", "fade"]
    assert not out_of_date(op)


def test_undo_and_redo_back_to_the_last_build_leave_no_mark(op: pj.OpenProject) -> None:
    gaps.set_transition(op, "c002", "c003", "fade")
    gaps.set_chosen(op, "c001", "c002", [A, B])
    build_timeline(op)
    built = op.project
    cuts.delete(op, ["c002"])
    undo.undo(op, op.history.undo[-1].id)
    assert op.project == built and not out_of_date(op)

    cuts.move(op, ["c003"], 0)
    assert out_of_date(op)
    undo.undo(op, op.history.undo[-1].id)
    assert not out_of_date(op)
    undo.redo(op, op.history.redo[-1].id)
    assert out_of_date(op)
    build_timeline(op)
    assert not out_of_date(op)


def test_setting_a_transition_keeps_the_timeline_in_step(op: pj.OpenProject) -> None:
    build_timeline(op)
    gaps.set_transition(op, "c001", "c002", "fade")
    assert not out_of_date(op)
    edit_item(op, 1, "c002", {"transition": "zoom"})
    assert not out_of_date(op)
    gaps.set_transition(op, "c001", "c002", None)
    assert not out_of_date(op)
    edit_item(op, 0, "c001", {"transition": "fade"})  # an edit of the item, not of a gap
    assert not out_of_date(op)


def test_a_transition_into_a_cut_does_not_play_again_at_its_hold(op: pj.OpenProject) -> None:
    gaps.set_chosen(op, "c002", "c003", [A])
    gaps.accept_key(op, "c002", "c003", A, time_frames=12)
    build_timeline(op)
    assert [item.ref for item in op.project.timeline] == ["c001", "c002", "c002", A, "c003"]
    gaps.set_transition(op, "c001", "c002", "fade")
    assert [item.transition for item in op.project.timeline] == ["cut", "fade", "cut", "cut", "cut"]
    assert not out_of_date(op)


# ------------------------------------------------------------------ the API and the assistant


def test_user_and_assistant_get_the_same_answer(early_key: pj.OpenProject) -> None:
    config = ApiConfig(token="t", allowed_hosts=["testserver"])
    folder = str(early_key.folder)
    with TestClient(create_app(config)) as client:
        none = {**AUTH, "X-Project-Opening": "none"}
        opened = client.post("/project/open", json={"folder": folder}, headers=none)
        assert opened.status_code == 200, opened.text
        headers = {**AUTH, "X-Project-Opening": opened.json()["opening"]}
        view = client.get("/project", headers=AUTH).json()
        assert view["timelineOutOfDate"] is True
        assert _summary(view)["timelineOutOfDate"] is True
        edit = {"folder": folder, "ref": B, "durationFrames": 10}
        refused = client.put("/timeline/items/2", json=edit, headers=headers)
        assert refused.status_code == 400
        assert "Rebuild the timeline" in json.dumps(refused.json())
        built = client.post("/timeline/build", json={"folder": folder}, headers=headers)
        assert built.status_code == 200, built.text
        view = client.get("/project", headers=AUTH).json()
        assert view["timelineOutOfDate"] is False
        assert _summary(view)["timelineOutOfDate"] is False
