"""Timeline editing (FR-14): per-item duration, motion, focus and transition, saved in project.json."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import ValidationError

from komadirector import project as pj
from komadirector.api import ApiConfig, create_app
from komadirector.plugins import RenderTimeline
from komadirector.project import cuts, gaps
from komadirector.project.model import ProjectSettings, TimelineItem
from komadirector.project.timeline import (
    DroppedEdit,
    TimelineBuild,
    TimelineConflictError,
    TimelineError,
    build_timeline,
    edit_item,
    out_of_date,
    write_render_timeline,
)

CANDIDATE = "gaps/pick.png"
TOKEN = "test-token"
ORIGIN = "app://komadirector"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def bare(event: dict[str, Any]) -> dict[str, Any]:
    """An event without the opening tags (docs/design/project-opening.md), which tests here do not pin."""
    return {k: v for k, v in event.items() if k not in ("opening", "previousOpening")}


def make_client() -> TestClient:
    config = ApiConfig(token=TOKEN, allowed_origins=[ORIGIN], allowed_hosts=["testserver"])
    return TestClient(create_app(config))


def png(path: Path, size: tuple[int, int]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (90, 90, 90)).save(path, "PNG")
    return path


@pytest.fixture
def op(tmp_path: Path) -> pj.OpenProject:
    """Cuts wide (pan_rtl, 94 frames at 24 fps) and square (zoom_in, 86) with one chosen image (12)."""
    project = pj.create(tmp_path / "project", ProjectSettings(fps=24))
    wide, square = png(tmp_path / "src/wide.png", (40, 20)), png(tmp_path / "src/square.png", (20, 20))
    cuts.import_files(project, [wide, square])
    png(project.resolve(CANDIDATE), (20, 20))
    gaps.set_chosen(project, "c001", "c002", [CANDIDATE])
    assert build_timeline(project).changed
    return project


def summary(op: pj.OpenProject) -> list[tuple[Any, ...]]:
    return [
        (t.ref, t.time_frames, t.duration_frames, t.motion, t.transition, t.focus, t.edited)
        for t in op.project.timeline
    ]


AUTO: list[tuple[Any, ...]] = [
    ("c001", 0, 94, "pan_rtl", "cut", None, []),
    (CANDIDATE, 94, 12, "static", "cut", None, []),
    ("c002", 106, 86, "zoom_in", "cut", None, []),
]


def test_focus_changes_render_input(op: pj.OpenProject) -> None:
    original = op.resolve(write_render_timeline(op))
    assert "focus" not in json.loads(original.read_bytes())["items"][0]
    assert RenderTimeline.load(original).items[0].focus is None

    paths = []
    for point in ([0.1, 0.2], [0.9, 0.8]):
        edit_item(op, 0, "c001", {"motion": "zoom_in", "focus": point})
        op = pj.open_project(op.folder)
        assert op.project.timeline[0].focus == point
        path = op.resolve(write_render_timeline(op))
        assert RenderTimeline.load(path).items[0].focus == tuple(point)
        paths.append(path)
    assert paths[0] != paths[1], "Both camera targets produced identical render inputs"


def test_delete_leaves_no_silent_time_hole(tmp_path: Path) -> None:
    op = pj.create(tmp_path / "project")
    source = png(tmp_path / "panel.png", (80, 40))
    first, middle, last = cuts.import_files(op, [source] * 3).cuts
    build_timeline(op)
    edit_item(op, 2, last.id, {"durationFrames": 17})

    cuts.delete(op, [middle.id])

    saved = json.loads((op.folder / "project.json").read_bytes())
    starts = [(item["ref"], item["timeFrames"]) for item in saved["timeline"]]
    assert starts == [(first.id, 0), (last.id, 118)]
    reopened = pj.open_project(op.folder)
    assert reopened.project.timeline == op.project.timeline
    assert reopened.project.timeline[1].edited == ["durationFrames"]
    assert not out_of_date(reopened)
    render = RenderTimeline.load(reopened.resolve(write_render_timeline(reopened)))
    assert [item.duration_frames for item in render.items] == [118, 17]


def test_open_repairs_stale_timeline_starts_in_memory(op: pj.OpenProject) -> None:
    project_file = op.folder / "project.json"
    saved = json.loads(project_file.read_bytes())
    saved["timeline"][-1]["timeFrames"] += 100
    stale = json.dumps(saved)
    project_file.write_text(stale, encoding="utf-8")

    reopened = pj.open_project(op.folder)

    assert reopened.project.timeline == op.project.timeline
    assert not out_of_date(reopened)
    assert project_file.read_text(encoding="utf-8") == stale
    reopened.save()
    assert json.loads(project_file.read_bytes())["timeline"][-1]["timeFrames"] == 106


def test_edits_are_saved_and_shift_later_items(op: pj.OpenProject) -> None:
    assert summary(op) == AUTO
    assert edit_item(op, 0, "c001", {"durationFrames": 50, "focus": [0.25, 0.75]})
    assert edit_item(op, 2, "c002", {"motion": "tilt_down", "transition": "fade"})
    expected = [
        ("c001", 0, 50, "pan_rtl", "cut", [0.25, 0.75], ["durationFrames", "focus"]),
        (CANDIDATE, 50, 12, "static", "cut", None, []),
        ("c002", 62, 86, "tilt_down", "fade", None, ["motion", "transition"]),
    ]
    assert summary(op) == expected

    # Saved in project.json and reopened unchanged.
    doc = json.loads((op.folder / pj.PROJECT_FILE).read_text(encoding="utf-8"))
    assert doc["timeline"][0] == {
        "ref": "c001",
        "durationFrames": 50,
        "motion": "pan_rtl",
        "transition": "cut",
        "focus": [0.25, 0.75],
        "timeFrames": 0,
        "edited": ["durationFrames", "focus"],
        "kind": "image",
    }
    reopened = pj.open_project(op.folder)
    assert summary(reopened) == expected

    # Setting the same value again changes nothing on disk.
    assert not edit_item(op, 2, "c002", {"motion": "tilt_down"})


def test_rebuild_keeps_the_authors_edits(op: pj.OpenProject, tmp_path: Path) -> None:
    edit_item(op, 0, "c001", {"durationFrames": 50})
    edit_item(op, 1, CANDIDATE, {"transition": "fade"})
    # A new cut at the front: the edited items move along with their refs and are retimed.
    cuts.import_files(op, [png(tmp_path / "src/first.png", (20, 20))], index=0)
    assert build_timeline(op) == TimelineBuild(changed=True, dropped=[])
    assert summary(op) == [
        ("c003", 0, 86, "zoom_in", "cut", None, []),
        ("c001", 86, 50, "pan_rtl", "cut", None, ["durationFrames"]),
        (CANDIDATE, 136, 12, "static", "fade", None, ["transition"]),
        ("c002", 148, 86, "zoom_in", "cut", None, []),
    ]
    # An image that is no longer chosen leaves the timeline with its edits.
    gaps.set_chosen(op, "c001", "c002", [])
    assert build_timeline(op) == TimelineBuild(changed=True, dropped=[DroppedEdit(CANDIDATE, ["transition"])])
    assert [t.ref for t in op.project.timeline] == ["c003", "c001", "c002"]
    assert op.project.timeline[1].edited == ["durationFrames"]


def test_out_of_date_follows_cuts_order_and_chosen_images(op: pj.OpenProject, tmp_path: Path) -> None:
    """the timeline is out of date when a build would change its items or their order."""
    assert not out_of_date(op)
    # Author edits (timing, motion, transition) never make it out of date.
    edit_item(op, 0, "c001", {"durationFrames": 50, "motion": "static"})
    assert not out_of_date(op)
    # Chosen images.
    gaps.set_chosen(op, "c001", "c002", [])
    assert out_of_date(op)
    build_timeline(op)
    assert not out_of_date(op)
    # Cut order.
    cuts.move(op, ["c002"], 0)
    assert out_of_date(op)
    build_timeline(op)
    assert not out_of_date(op)
    # A new cut.
    cuts.import_files(op, [png(tmp_path / "src/more.png", (20, 20))])
    assert out_of_date(op)
    build_timeline(op)
    assert not out_of_date(op)


def test_out_of_date_without_a_timeline(tmp_path: Path) -> None:
    project = pj.create(tmp_path / "empty", ProjectSettings(fps=24))
    assert not out_of_date(project), "no cuts and no timeline: nothing to build"
    cuts.import_files(project, [png(tmp_path / "src/one.png", (20, 20))])
    assert out_of_date(project), "cuts but no timeline yet"


def test_project_view_reports_an_out_of_date_timeline(op: pj.OpenProject) -> None:
    folder = str(op.folder)
    with make_client() as client:
        opened = client.post("/project/open", json={"folder": folder}, headers=AUTH)
        assert opened.json()["timelineOutOfDate"] is False
        chosen = client.put("/gaps/c001/c002/chosen", json={"chosen": []}, headers=AUTH)
        assert chosen.status_code == 200, chosen.text
        assert client.get("/project", headers=AUTH).json()["timelineOutOfDate"] is True
        rebuilt = client.post("/timeline/build", json={"folder": folder}, headers=AUTH)
        assert rebuilt.json()["timelineOutOfDate"] is False
        assert client.get("/project", headers=AUTH).json()["timelineOutOfDate"] is False


def test_reset_restores_the_automatic_values(op: pj.OpenProject) -> None:
    edit_item(op, 0, "c001", {"durationFrames": 50, "motion": "static", "focus": [0.1, 0.2]})
    assert edit_item(op, 0, "c001", {"transition": "fade"}, reset=["durationFrames", "focus"])
    assert summary(op)[0] == ("c001", 0, 94, "static", "fade", None, ["motion", "transition"])
    assert op.project.timeline[1].time_frames == 94
    assert edit_item(op, 0, "c001", {}, reset=["motion", "transition"])
    assert summary(op) == AUTO


def test_reset_reads_only_the_items_own_image(op: pj.OpenProject) -> None:
    edit_item(op, 0, "c001", {"durationFrames": 50})
    op.resolve(CANDIDATE).unlink()  # another item's image is gone
    assert edit_item(op, 0, "c001", {}, reset=["durationFrames"])
    assert summary(op)[0] == AUTO[0]
    with pytest.raises(TimelineError, match="cannot read"):
        build_timeline(op)


def test_reset_needs_the_item_on_the_automatic_timeline(op: pj.OpenProject) -> None:
    edit_item(op, 1, CANDIDATE, {"durationFrames": 30})
    gaps.set_chosen(op, "c001", "c002", [])  # not rebuilt yet: the item is still on the timeline
    with pytest.raises(TimelineError, match="rebuild"):
        edit_item(op, 1, CANDIDATE, {}, reset=["durationFrames"])
    # A plain edit still works.
    assert edit_item(op, 1, CANDIDATE, {"durationFrames": 20})


@pytest.mark.parametrize(
    ("index", "ref", "changes", "reset", "error", "match"),
    [
        (5, "c001", {"motion": "static"}, [], TimelineConflictError, "reload"),
        (-1, "c002", {"motion": "static"}, [], TimelineConflictError, "reload"),
        (1, "c001", {"motion": "static"}, [], TimelineConflictError, "reload"),
        (0, "c001", {}, [], TimelineError, "nothing to change"),
        (0, "c001", {"motion": "static"}, ["motion"], TimelineError, "both set and reset motion"),
        (0, "c001", {"durationFrames": 0}, [], TimelineError, "greater than 0"),
        (0, "c001", {"focus": [1.5, 0.5]}, [], TimelineError, "less than or equal to 1"),
    ],
)
def test_invalid_edits_change_nothing(
    op: pj.OpenProject,
    index: int,
    ref: str,
    changes: dict[Any, Any],
    reset: list[Any],
    error: type[Exception],
    match: str,
) -> None:
    before = (op.folder / pj.PROJECT_FILE).read_bytes()
    with pytest.raises(error, match=match):
        edit_item(op, index, ref, changes, reset)
    assert (op.folder / pj.PROJECT_FILE).read_bytes() == before
    assert summary(op) == AUTO


def test_timeline_item_model_checks_focus_and_edited() -> None:
    TimelineItem(ref="c001", duration_frames=1, focus=[0, 1], edited=["focus"])
    for bad in (
        {"focus": [0.5, -0.1]},
        {"focus": [0.5, 0.5, 0.5]},
        {"edited": ["motion", "motion"]},
        {"edited": ["shake"]},
    ):
        with pytest.raises(ValidationError):
            TimelineItem.model_validate({"ref": "c001", "durationFrames": 1, **bad})


def test_v7_timeline_opens_as_automatic_and_saves_as_current(tmp_path: Path) -> None:
    doc = {
        "version": 7,
        "settings": {"width": 1080, "height": 1920, "fps": 30},
        "cuts": [{"id": "c001", "src": "cuts/c001.png", "preprocess": []}],
        "gaps": [],
        "keys": [],
        "timeline": [
            {"ref": "c001", "durationFrames": 60, "motion": "zoom_in", "transition": "fade", "timeFrames": 0}
        ],
        "pages": [],
    }
    (tmp_path / pj.PROJECT_FILE).write_text(json.dumps(doc), encoding="utf-8")
    opened = pj.open_project(tmp_path)
    assert opened.project.version == pj.CURRENT_VERSION == 11
    item = opened.project.timeline[0]
    assert (item.duration_frames, item.motion, item.transition, item.focus, item.edited) == (
        60,
        "zoom_in",
        "fade",
        None,
        [],
    )
    opened.save()
    saved = json.loads((tmp_path / pj.PROJECT_FILE).read_text(encoding="utf-8"))
    assert saved["version"] == pj.CURRENT_VERSION
    assert "focus" not in saved["timeline"][0] and saved["timeline"][0]["edited"] == []
    assert pj.open_project(tmp_path).project == opened.project


# ------------------------------------------------------------------ API


def test_edit_timeline_item_api(op: pj.OpenProject) -> None:
    folder = str(op.folder)
    with make_client() as client:
        assert client.post("/project/open", json={"folder": folder}, headers=AUTH).status_code == 200

        def put(index: int, **body: Any) -> Any:
            return client.put(f"/timeline/items/{index}", json={"folder": folder, **body}, headers=AUTH)

        assert client.put("/timeline/items/0", json={"folder": folder, "ref": "c001"}).status_code == 401
        with client.websocket_connect(f"/events?token={TOKEN}", headers={"Origin": ORIGIN}) as ws:
            assert ws.receive_json()["type"] == "hello"
            response = put(0, ref="c001", durationFrames=48, motion="pan_ltr", focus=[0.5, 0.25])
            assert response.status_code == 200, response.text
            assert bare(ws.receive_json()) == {"type": "project.changed", "op": "timeline.edit"}
        first, second, _ = response.json()["project"]["timeline"]
        assert first == {
            "ref": "c001",
            "durationFrames": 48,
            "motion": "pan_ltr",
            "transition": "cut",
            "focus": [0.5, 0.25],
            "timeFrames": 0,
            "edited": ["durationFrames", "motion", "focus"],
            "kind": "image",
            "fit": None,
            "retime": None,
        }
        assert second["timeFrames"] == 48

        assert put(2, ref="c002", transition="fade").json()["project"]["timeline"][2]["transition"] == "fade"
        reset = put(0, ref="c001", reset=["focus", "durationFrames"]).json()["project"]["timeline"][0]
        assert (reset["durationFrames"], reset["focus"], reset["edited"]) == (94, None, ["motion"])

        # A stale index or another project is a conflict; invalid values are refused.
        assert put(0, ref="c002", motion="static").status_code == 409
        assert put(9, ref="c002", motion="static").status_code == 409
        other = client.put(
            "/timeline/items/0",
            json={"folder": folder + "x", "ref": "c001", "motion": "static"},
            headers=AUTH,
        )
        assert other.status_code == 409
        assert put(0, ref="c001").status_code == 400
        assert put(0, ref="c001", motion="static", reset=["motion"]).status_code == 400
        assert put(0, ref="c001", durationFrames=0).status_code == 422
        assert put(0, ref="c001", focus=[0.5, 2]).status_code == 422
        assert put(0, ref="c001", focus=[0.5]).status_code == 422
        assert put(0, ref="c001", motion="").status_code == 422
        assert put(0, ref="c001", reset=["shake"]).status_code == 422

        # The edits are in project.json: close, reopen, rebuild.
        saved = client.get("/project", headers=AUTH).json()["project"]["timeline"]
        assert client.post("/project/close", headers=AUTH).status_code == 204
        assert (
            client.post("/project/open", json={"folder": folder}, headers=AUTH).json()["project"]["timeline"]
            == saved
        )
        rebuilt = client.post("/timeline/build", json={"folder": folder}, headers=AUTH).json()
        assert rebuilt["project"]["timeline"] == saved and rebuilt["droppedEdits"] == []

        # A rebuild reports the edited items it removed.
        assert put(1, ref=CANDIDATE, durationFrames=30).status_code == 200
        unchosen = client.put("/gaps/c001/c002/chosen", json={"chosen": []}, headers=AUTH)
        assert unchosen.status_code == 200, unchosen.text
        rebuilt = client.post("/timeline/build", json={"folder": folder}, headers=AUTH).json()
        assert [t["ref"] for t in rebuilt["project"]["timeline"]] == ["c001", "c002"]
        assert rebuilt["droppedEdits"] == [{"ref": CANDIDATE, "edited": ["durationFrames"]}]


# ------------------------------------------------------------------ one transition between two cuts


def gap(op: pj.OpenProject, after: str, before: str) -> Any:
    return next((g for g in op.project.gaps if (g.after, g.before) == (after, before)), None)


def test_a_gap_transition_set_in_fill_replaces_the_items_transition_edit(op: pj.OpenProject) -> None:
    edit_item(op, 2, "c002", {"transition": "fade", "motion": "static"})  # follows a chosen image: the item's
    assert gap(op, "c001", "c002").transition is None
    gaps.set_transition(op, "c001", "c002", "zoom")
    item = op.project.timeline[2]
    assert (item.transition, item.motion, item.edited) == ("zoom", "static", ["motion"])
    # The saved project agrees, and a rebuild plays the gap's transition into c002.
    assert pj.open_project(op.folder).project.timeline == op.project.timeline
    assert build_timeline(op).dropped == []
    assert [(t.ref, t.transition) for t in op.project.timeline] == [("c001", "cut"), ("c002", "zoom")]
    # Clearing it in Fill gives the cut back its automatic transition.
    gaps.set_transition(op, "c001", "c002", None)
    assert op.project.timeline[1].transition == "cut"


def test_the_inspector_edits_the_transition_of_a_cut_that_follows_its_gap(op: pj.OpenProject) -> None:
    gaps.set_transition(op, "c001", "c002", "fade")
    build_timeline(op)
    assert [t.ref for t in op.project.timeline] == ["c001", "c002"]
    # Duration stays on the item; the transition goes to the gap, in the same save.
    assert edit_item(op, 1, "c002", {"transition": "zoom", "durationFrames": 40})
    item = op.project.timeline[1]
    assert (item.transition, item.duration_frames, item.edited) == ("zoom", 40, ["durationFrames"])
    reopened = pj.open_project(op.folder).project
    assert gap(op, "c001", "c002").transition == "zoom" and reopened == op.project
    assert not edit_item(op, 1, "c002", {"transition": "zoom"})
    # A gap holds only plain transitions.
    with pytest.raises(TimelineError, match="set on their gap"):
        edit_item(op, 1, "c002", {"transition": "dissolve"})
    # Reset clears the gap's transition: the chosen image plays again after a rebuild.
    assert edit_item(op, 1, "c002", {}, reset=["transition"])
    assert gap(op, "c001", "c002").transition is None and op.project.timeline[1].transition == "cut"
    build_timeline(op)
    assert [t.ref for t in op.project.timeline] == ["c001", CANDIDATE, "c002"]


def test_cut_in_the_inspector_clears_the_gap_transition(op: pj.OpenProject) -> None:
    """A plain cut chosen for a cut that follows its gap clears the gap, so it can be set again."""
    gaps.set_transition(op, "c001", "c002", "fade")
    build_timeline(op)
    assert edit_item(op, 1, "c002", {"transition": "cut"})
    assert gap(op, "c001", "c002").transition is None
    assert (op.project.timeline[1].transition, op.project.timeline[1].edited) == ("cut", [])
    # The chosen image is no longer hidden.
    build_timeline(op)
    assert [t.ref for t in op.project.timeline] == ["c001", CANDIDATE, "c002"]
    # A `cut` set in Fill is cleared from the inspector the same way.
    gaps.set_transition(op, "c001", "c002", "cut")
    build_timeline(op)
    assert edit_item(op, 1, "c002", {}, reset=["transition"])
    assert gap(op, "c001", "c002").transition is None


def test_clearing_an_inactive_gap_leaves_the_timeline_alone(op: pj.OpenProject) -> None:
    gaps.set_transition(op, "c001", "c002", "fade")
    cuts.reorder(op, ["c002", "c001"])  # the gap is kept but inactive
    build_timeline(op)
    edit_item(op, 0, "c002", {"transition": "zoom"})  # the first item: its own transition
    gaps.set_transition(op, "c001", "c002", None)
    assert gap(op, "c001", "c002").transition is None
    assert (op.project.timeline[0].transition, op.project.timeline[0].edited) == ("zoom", ["transition"])


def test_an_empty_gap_takes_the_transition(tmp_path: Path) -> None:
    project = pj.create(tmp_path / "empty", ProjectSettings(fps=24))
    cuts.import_files(project, [png(tmp_path / "a.png", (20, 20)), png(tmp_path / "b.png", (20, 20))])
    build_timeline(project)
    assert project.project.gaps == []
    edit_item(project, 1, "c002", {"transition": "fade"})
    assert gap(project, "c001", "c002").transition == "fade"
    assert project.project.timeline[1].transition == "fade" and project.project.timeline[1].edited == []
    # The first item follows no gap: its transition is its own.
    edit_item(project, 0, "c001", {"transition": "fade"})
    assert project.project.timeline[0].edited == ["transition"]
