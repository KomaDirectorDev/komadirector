"""FR-5: import a storyboard JSON file and its inbetween_plan.json.

The sample in `fixtures/storyboard/` is real output of a storyboard tool (see its README).
"""

from __future__ import annotations

import hashlib
import itertools
import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from komadirector import project as pj
from komadirector.api import ApiConfig, create_app
from komadirector.project import cuts
from komadirector.project.storyboard_import import StoryboardImportError, import_storyboard
from komadirector.project.timeline import build_timeline

SAMPLE = Path(__file__).parent / "fixtures" / "storyboard"
JOB = SAMPLE / "work" / "sample"
STORYBOARD = JOB / "storyboard.json"
PLAN = JOB / "inbetween_plan.json"
PUBLIC = SAMPLE / "renderer" / "public"


def load(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def op(tmp_path: Path) -> pj.OpenProject:
    return pj.create(tmp_path / "project")


@pytest.fixture
def sample(tmp_path: Path) -> Path:
    """A writable copy of the sample, in the storyboard tool's folder layout."""
    target = tmp_path / "pipeline"
    shutil.copytree(SAMPLE, target)
    return target


def write(path: Path, doc: dict[str, Any]) -> Path:
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


# ------------------------------------------------------------------ the real sample


def test_sample_imports_cuts_timeline_settings_and_prompts(op: pj.OpenProject) -> None:
    board, plan = load(STORYBOARD), load(PLAN)
    result = import_storyboard(op, STORYBOARD)

    assert result.job_id == "sample"
    assert result.plan == PLAN
    assert result.images_root == PUBLIC  # found by walking up to renderer/public
    assert result.settings_applied
    panels = board["panels"]
    assert len(panels) == 12
    assert list(result.panel_cuts) == [p["id"] for p in panels]
    assert [c.id for c in op.project.cuts] == [f"c{i:03d}" for i in range(1, 13)]
    assert [c.name for c in op.project.cuts] == [f"{p['id']}.png" for p in panels]

    # The crops are copied unchanged.
    for panel, cut in zip(panels, op.project.cuts, strict=True):
        assert sha(op.resolve(cut.src)) == sha(PUBLIC / panel["src"])

    settings = op.project.settings
    assert (settings.width, settings.height, settings.fps) == (board["width"], board["height"], board["fps"])

    # One timeline item per panel, back to back, with the panel's duration, motion and transition.
    timeline = op.project.timeline
    assert [t.ref for t in timeline] == [c.id for c in op.project.cuts]
    assert [t.duration_frames for t in timeline] == [p["durationFrames"] for p in panels]
    assert [t.motion for t in timeline] == [p["motion"] for p in panels]
    assert [t.transition for t in timeline] == [p["transition"] for p in panels]
    assert [t.focus for t in timeline] == [p["focus"] for p in panels]
    # Imported properties are the author's: a rebuild keeps them (FR-14). The transition between two
    # imported cuts is their gap's: a fade is stored on the gap, where Fill shows it too.
    assert timeline[0].edited == ["durationFrames", "motion", "focus", "transition"]
    assert [t.edited for t in timeline[1:]] == [["durationFrames", "motion", "focus"]] * (len(panels) - 1)
    fades = {
        (result.panel_cuts[a["id"]], result.panel_cuts[b["id"]])
        for a, b in itertools.pairwise(panels)
        if b["transition"] == "fade"
    }
    assert len(fades) == 2  # the sample's third fade is on its first panel, which stays an item edit
    assert {(g.after, g.before) for g in op.project.gaps if g.transition is not None} == fades
    assert all(g.transition == "fade" for g in op.project.gaps if g.transition is not None)
    starts = [sum(p["durationFrames"] for p in panels[:i]) for i in range(len(panels))]
    assert [t.time_frames for t in timeline] == starts
    assert timeline[-1].time_frames + timeline[-1].duration_frames == 960  # the tool printed 960 frames

    # Every boundary of the plan becomes the prompt of the gap between its two (adjacent) cuts.
    boundaries = plan["boundaries"]
    assert result.prompts == len(boundaries) == 11
    active = op.project.active_gaps()
    assert len(active) == 11
    for boundary, gap in zip(boundaries, active, strict=True):
        assert (gap.after, gap.before) == (
            result.panel_cuts[boundary["aId"]],
            result.panel_cuts[boundary["bId"]],
        )
        assert gap.prompt.text == boundary["prompt"]
        assert gap.prompt.by == "inbetween_plan:template"  # plan promptSource, no per-boundary source

    # What has no place in project.json is reported, not dropped silently.
    assert not any("focus" in n for n in result.notes)
    assert any("shake" in n or "polygon" in n for n in result.notes)
    assert any("nKeys" in n for n in result.notes)

    # It is saved, and reopens the same.
    reopened = pj.open_project(op.folder).project
    assert reopened == op.project


def test_sample_imports_into_a_moved_project(op: pj.OpenProject, tmp_path: Path) -> None:
    import_storyboard(op, STORYBOARD)
    moved = tmp_path / "moved"
    shutil.move(op.folder, moved)
    reopened = pj.open_project(moved)
    assert all(reopened.resolve(c.src).is_file() for c in reopened.project.cuts)


def test_imported_timeline_survives_a_rebuild_and_out_of_image_focus_is_noted(
    op: pj.OpenProject, sample: Path
) -> None:
    board_path = sample / "work" / "sample" / "storyboard.json"
    board = load(board_path)
    first = board["panels"][0]
    first["focus"] = [1.2, 0.5]
    write(board_path, board)
    result = import_storyboard(op, board_path)
    assert f"panel focus outside the image, centred instead: {first['id']}" in result.notes
    item = op.project.timeline[0]
    assert (item.focus, item.edited) == (None, ["durationFrames", "motion", "transition"])

    imported = op.project.timeline
    assert build_timeline(op).dropped == []
    assert [
        (t.ref, t.duration_frames, t.motion, t.transition, t.focus, t.edited) for t in op.project.timeline
    ] == [(t.ref, t.duration_frames, t.motion, t.transition, t.focus, t.edited) for t in imported]


def test_imported_transitions_between_cuts_go_to_their_gaps(op: pj.OpenProject, sample: Path) -> None:
    board_path = sample / "work" / "sample" / "storyboard.json"
    board = load(board_path)
    for panel, transition in zip(board["panels"], ["fade", "fade", "wipe", "cut"], strict=False):
        panel["transition"] = transition
    write(board_path, board)
    import_storyboard(op, board_path, with_plan=False)  # no plan: the gaps are made for the transitions
    items = op.project.timeline
    gaps = {(g.after, g.before): g.transition for g in op.project.gaps}
    # The first panel follows no imported cut: its fade stays on the item.
    assert (items[0].transition, "transition" in items[0].edited) == ("fade", True)
    # A gap transition goes to the gap; anything else stays an item edit; `cut` needs nothing.
    assert gaps[("c001", "c002")] == "fade" and "transition" not in items[1].edited
    assert ("c002", "c003") not in gaps and (items[2].transition, "transition" in items[2].edited) == (
        "wipe",
        True,
    )
    assert ("c003", "c004") not in gaps and "transition" not in items[3].edited
    # A rebuild plays the same transitions.
    build_timeline(op)
    assert [t.transition for t in op.project.timeline[:4]] == ["fade", "fade", "wipe", "cut"]


def test_storyboard_folder_and_without_plan(op: pj.OpenProject) -> None:
    result = import_storyboard(op, JOB, with_plan=False)
    assert result.plan is None
    assert result.prompts == 0
    # Without a plan the only gaps are the storyboard's fades between cuts, with no prompt.
    assert [(g.prompt.text, g.transition) for g in op.project.gaps] == [("", "fade"), ("", "fade")]
    assert len(op.project.cuts) == 12


def test_explicit_plan_and_images_root(op: pj.OpenProject, sample: Path, tmp_path: Path) -> None:
    board = sample / "work" / "sample" / "storyboard.json"
    elsewhere = tmp_path / "plans" / "plan.json"
    elsewhere.parent.mkdir()
    shutil.move(sample / "work" / "sample" / "inbetween_plan.json", elsewhere)
    public = tmp_path / "public-moved"
    shutil.move(sample / "renderer" / "public", public)

    with pytest.raises(StoryboardImportError, match="not found"):
        import_storyboard(op, board)
    assert op.project.cuts == []

    result = import_storyboard(op, board, plan=elsewhere, images_root=public)
    assert result.images_root == public
    assert result.prompts == 11


def test_uploaded_layout_with_crops_next_to_the_storyboard(op: pj.OpenProject, tmp_path: Path) -> None:
    """A storyboard can have its crops in `crops/` beside it."""
    job = tmp_path / "bucket" / "sample"
    (job / "crops").mkdir(parents=True)
    shutil.copy(STORYBOARD, job / "storyboard.json")
    for png in (PUBLIC / "work" / "sample" / "crops").iterdir():
        shutil.copy(png, job / "crops" / png.name)
    result = import_storyboard(op, job / "storyboard.json")
    assert result.images_root is None
    assert len(op.project.cuts) == 12


def test_replaces_the_untouched_blank_cut_and_applies_settings(op: pj.OpenProject) -> None:
    cuts.add_blank_cut(op)  # a new project's blank cut
    result = import_storyboard(op, STORYBOARD)
    assert result.settings_applied
    assert [c.id for c in op.project.cuts] == [f"c{i:03d}" for i in range(1, 13)]
    assert all(t.ref != "c000" for t in op.project.timeline)
    assert op.project.timeline[0].time_frames == 0


def test_appends_to_a_project_with_cuts(op: pj.OpenProject, tmp_path: Path) -> None:
    first = tmp_path / "first.png"
    Image.new("RGB", (8, 8)).save(first)
    cuts.import_files(op, [first])
    op.project = op.project.model_copy(
        update={"settings": pj.ProjectSettings(width=720, height=1280, fps=24)}
    )
    op.save()

    result = import_storyboard(op, STORYBOARD)
    assert not result.settings_applied
    assert op.project.settings.fps == 24
    assert any("project settings kept" in n for n in result.notes)
    assert [c.id for c in op.project.cuts][:2] == ["c001", "c002"]
    assert result.panel_cuts["p001_c01"] == "c002"
    # No gap is made between the old last cut and the first imported one.
    assert ("c001", "c002") not in {(g.after, g.before) for g in op.project.gaps}

    again = import_storyboard(op, STORYBOARD)  # importing twice adds a second copy
    assert again.panel_cuts["p001_c01"] == "c014"
    second = next(t for t in op.project.timeline if t.ref == "c014")
    assert second.time_frames == 960  # after the first copy's 960 frames
    assert op.project.timeline[-1].time_frames + op.project.timeline[-1].duration_frames == 1920


def test_manual_and_vlm_prompt_sources(op: pj.OpenProject, sample: Path) -> None:
    plan_path = sample / "work" / "sample" / "inbetween_plan.json"
    plan = load(plan_path)
    plan["promptSource"] = "vlm"
    plan["boundaries"][0]["promptSource"] = "manual"
    plan["boundaries"][1]["prompt"] = "   "
    plan["boundaries"][2]["selected"] = False
    write(plan_path, plan)
    result = import_storyboard(op, sample / "work" / "sample" / "storyboard.json")
    assert result.prompts == 10
    gaps = op.project.gaps
    assert gaps[0].prompt.by is None  # written by hand: the user's
    assert gaps[1].prompt.by == "inbetween_plan:vlm"
    assert any("not selected" in n for n in result.notes)


# ------------------------------------------------------------------ refused input, nothing changes


def _refused(op: pj.OpenProject, storyboard: Path, match: str, **kw: Any) -> None:
    with pytest.raises(StoryboardImportError, match=match):
        import_storyboard(op, storyboard, **kw)
    assert op.project.cuts == []
    assert pj.open_project(op.folder).project.cuts == []
    assert not op.resolve("cuts").exists() or not any(op.resolve("cuts").iterdir())


@pytest.mark.parametrize(
    ("change", "match"),
    [
        (lambda d: d["panels"].clear(), "not a storyboard"),
        (lambda d: d["panels"][1].update(id=d["panels"][0]["id"]), "duplicate panel ids"),
        (lambda d: d["panels"][0].update(src="../outside.png"), "must not leave"),
        (lambda d: d["panels"][0].update(src="C:/abs.png"), "relative"),
        (lambda d: d["panels"][0].update(durationFrames=0), "not a storyboard"),
        (lambda d: d["panels"][3].update(src="work/sample/crops/missing.png"), "missing.png"),
    ],
)
def test_bad_storyboards_are_refused(op: pj.OpenProject, sample: Path, change: Any, match: str) -> None:
    path = sample / "work" / "sample" / "storyboard.json"
    doc = load(path)
    change(doc)
    _refused(op, write(path, doc), match)


@pytest.mark.parametrize(
    ("change", "match"),
    [
        (lambda d: d.update(jobId="other"), "plan is for job 'other'"),
        (lambda d: d["boundaries"][0].update(bId="p999_c01"), "unknown panel"),
        (lambda d: d["boundaries"][0].update(bId=d["boundaries"][0]["aId"]), "to itself"),
        (lambda d: d["boundaries"].append(dict(d["boundaries"][0])), "more than one boundary"),
    ],
)
def test_bad_plans_are_refused(op: pj.OpenProject, sample: Path, change: Any, match: str) -> None:
    plan_path = sample / "work" / "sample" / "inbetween_plan.json"
    doc = load(plan_path)
    change(doc)
    write(plan_path, doc)
    _refused(op, sample / "work" / "sample" / "storyboard.json", match)


def test_not_json_and_missing_files(op: pj.OpenProject, tmp_path: Path) -> None:
    bad = tmp_path / "storyboard.json"
    bad.write_text("{", encoding="utf-8")
    _refused(op, bad, "not valid JSON")
    _refused(op, tmp_path / "nope.json", "storyboard not found")
    _refused(op, STORYBOARD, "plan not found", plan=tmp_path / "nope.json")


def test_a_failed_save_removes_the_copied_crops(op: pj.OpenProject, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(self: pj.OpenProject) -> None:
        raise pj.ProjectWriteError("disk full")

    monkeypatch.setattr(pj.OpenProject, "save", fail)
    with pytest.raises(pj.ProjectWriteError):
        import_storyboard(op, STORYBOARD)
    assert op.project.cuts == []
    assert op.project.settings == pj.ProjectSettings()
    assert not any(op.resolve("cuts").iterdir())


# ------------------------------------------------------------------ API


def test_api_imports_the_sample(tmp_path: Path) -> None:
    token = "t"
    auth = {"Authorization": f"Bearer {token}"}
    config = ApiConfig(token=token, allowed_origins=[], allowed_hosts=["testserver"])
    with TestClient(create_app(config)) as client:
        r = client.post("/cuts/import-storyboard", json={"storyboard": str(STORYBOARD)}, headers=auth)
        assert r.status_code in (400, 409), r.text  # no project open

        assert (
            client.post("/project/create", json={"folder": str(tmp_path / "p")}, headers=auth).status_code
            == 200
        )
        r = client.post("/cuts/import-storyboard", json={"storyboard": str(STORYBOARD)}, headers=auth)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["jobId"] == "sample"
        assert body["prompts"] == 11
        assert body["settingsApplied"] is True
        assert body["plan"] == str(PLAN)
        assert body["panelCuts"]["p003_c05"] == "c012"
        assert len(body["cuts"]) == 12
        assert len(body["project"]["activeGaps"]) == 11
        assert body["project"]["project"]["timeline"][1]["timeFrames"] == 86

        r = client.post(
            "/cuts/import-storyboard",
            json={"storyboard": str(STORYBOARD), "withPlan": False, "imagesRoot": str(tmp_path)},
            headers=auth,
        )
        assert r.status_code == 400, r.text
        assert r.json()["error"]["type"] == "StoryboardImportError"
