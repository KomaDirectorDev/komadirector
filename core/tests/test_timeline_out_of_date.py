"""The timeline is out of date exactly when a build would change what it shows (#129)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from komadirector import project as pj
from komadirector.api import ApiConfig, create_app
from komadirector.assistant.mcp_server import _summary
from komadirector.project import cuts, gaps, undo
from komadirector.project.model import ProjectSettings
from komadirector.project.timeline import (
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
