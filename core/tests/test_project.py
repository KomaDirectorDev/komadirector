from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from komadirector import project as pj
from komadirector.project import gaps, migrations, store

# The format v1 example docs/plan.md §6 once gave, verbatim: a real v1 document for the migrations.
PLAN_EXAMPLE: dict[str, Any] = {
    "version": 1,
    "settings": {"width": 1080, "height": 1920, "fps": 30},
    "cuts": [
        {"id": "c001", "src": "cuts/c001.png", "name": "page1.png", "derived": "derived/c001_clean.png"},
        {"id": "c002", "src": "cuts/c002.png"},
    ],
    "gaps": [
        {
            "after": "c001",
            "before": "c002",
            "prompt": {"text": "...", "by": "template@1"},
            "runs": [
                {
                    "plugin": "comfyui.sdxl@1",
                    "settings": {},
                    "seed": 0,
                    "outputs": ["gaps/c001/r0_0.png"],
                    "elapsedSec": 12.3,
                }
            ],
            "chosen": ["gaps/c001/r0_0.png"],
        }
    ],
    "timeline": [
        {"ref": "c001", "durationFrames": 60, "motion": "zoom_in", "transition": "fade"},
        {"ref": "gaps/c001/r0_0.png", "durationFrames": 20, "motion": "static", "transition": "cut"},
    ],
}


def write_project(folder: Path, doc: dict[str, Any]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / pj.PROJECT_FILE).write_text(json.dumps(doc), encoding="utf-8")


def sample_project() -> pj.Project:
    return pj.Project.model_validate({**PLAN_EXAMPLE, "version": pj.CURRENT_VERSION})


# ------------------------------------------------------------------ model


def test_plan_example_parses_and_serialises_back_unchanged() -> None:
    migrated = migrations.migrate(PLAN_EXAMPLE)
    assert pj.Project.model_validate(migrated).version == pj.CURRENT_VERSION == 11
    assert migrated["gaps"][0]["after"] == "c001"


def test_old_key_tree_opens_without_pair_notes(tmp_path: Path) -> None:
    doc = migrations.migrate(PLAN_EXAMPLE, current=2)
    write_project(tmp_path, doc)
    opened = pj.open_project(tmp_path)
    assert opened.project.version == pj.CURRENT_VERSION
    assert opened.project.gaps[0].pair_note is None
    assert opened.project.gaps[0].chosen == doc["gaps"][0]["chosen"]
    assert json.loads((tmp_path / pj.PROJECT_FILE).read_text(encoding="utf-8"))["version"] == 2


def test_v2_migration_preserves_key_kinds_and_nested_intent(tmp_path: Path) -> None:
    write_project(
        tmp_path,
        {
            "version": 2,
            "cuts": PLAN_EXAMPLE["cuts"],
            "keys": [
                {"id": "k0001", "source": "cuts/intermediate.png", "kind": "output"},
                {"id": "k0002", "source": "c002"},
                {"id": "k0003", "source": "runs/generated.png"},
            ],
            "gaps": [
                {
                    "id": "c001:c002",
                    "after": "c001",
                    "before": "c002",
                    "intent": "The scene starts here",
                    "children": [
                        {
                            "after": "c001",
                            "before": "k0001",
                            "parentId": "c001:c002",
                            "intent": {"steps": [{"at": 0.5, "text": "turns"}]},
                        },
                        {
                            "after": "k0001",
                            "before": "c002",
                            "parentId": "c001:c002",
                            "intent": "The scene ends here",
                        },
                    ],
                }
            ],
        },
    )
    opened = pj.open_project(tmp_path)
    assert opened.project.version == pj.CURRENT_VERSION
    assert [key.kind for key in opened.project.keys] == ["output", "cut", "output"]
    root, left, right = opened.project.all_gaps()
    assert root.intent is not None and root.intent.description == "The scene starts here"
    assert left.intent is not None and left.intent.steps[0].text == "turns"
    assert right.intent is not None and right.intent.description == "The scene ends here"


def test_python_names_are_snake_case() -> None:
    p = sample_project()
    assert p.timeline[0].duration_frames == 60
    assert p.gaps[0].runs[0].elapsed_sec == 12.3


@pytest.mark.parametrize(
    "bad",
    ["/abs/c.png", "C:/abs/c.png", "C:c.png", "cuts\\c.png", "../outside.png", "cuts/../../x.png", ""],
)
def test_paths_must_stay_relative_inside_the_project(bad: str) -> None:
    with pytest.raises(ValidationError):
        pj.Cut(id="c1", src=bad)


def test_duplicate_cut_ids_are_rejected() -> None:
    with pytest.raises(ValidationError, match="duplicate cut ids"):
        pj.Project(version=1, cuts=[pj.Cut(id="a", src="cuts/a.png"), pj.Cut(id="a", src="cuts/b.png")])


def test_gap_must_refer_to_a_known_cut() -> None:
    with pytest.raises(ValidationError, match="unknown cut"):
        pj.Project(version=1, cuts=[pj.Cut(id="a", src="cuts/a.png")], gaps=[pj.Gap(after="a", before="zzz")])


def test_unknown_keys_are_rejected() -> None:
    with pytest.raises(ValidationError):
        pj.Project.model_validate({**PLAN_EXAMPLE, "surprise": 1})


# ------------------------------------------------------------------ folder


def test_create_makes_the_layout_and_current_file(tmp_path: Path) -> None:
    op = pj.create(tmp_path / "p")
    for sub in pj.FOLDERS:
        assert (op.folder / sub).is_dir()
    doc = json.loads((op.folder / pj.PROJECT_FILE).read_text(encoding="utf-8"))
    assert doc["version"] == pj.CURRENT_VERSION == 11


def test_create_refuses_a_non_empty_folder(tmp_path: Path) -> None:
    (tmp_path / "stuff.txt").write_text("x")
    with pytest.raises(pj.ProjectError):
        pj.create(tmp_path)


def test_save_and_open_round_trip(tmp_path: Path) -> None:
    op = pj.create(tmp_path / "p")
    op.project = sample_project()
    op.save()
    again = pj.open_project(op.folder)
    assert again.project == op.project


def test_project_still_opens_after_the_folder_is_moved(tmp_path: Path) -> None:
    op = pj.create(tmp_path / "before")
    op.project = sample_project()
    for rel in ("cuts/c001.png", "derived/c001_clean.png", "gaps/c001/r0_0.png"):
        target = op.resolve(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"png")
    op.save()

    moved = tmp_path / "somewhere" / "else"
    moved.parent.mkdir(parents=True)
    shutil.move(str(op.folder), str(moved))

    reopened = pj.open_project(moved)
    cut = reopened.project.cuts[0]
    assert reopened.resolve(cut.src).read_bytes() == b"png"
    assert cut.derived is not None and reopened.resolve(cut.derived).is_file()
    assert reopened.resolve(reopened.project.gaps[0].chosen[0]).is_file()


def test_open_recreates_missing_folders_only_when_it_installs(tmp_path: Path) -> None:
    """Reading a project changes nothing on disk; the folders come back when the open installs it."""
    write_project(tmp_path / "p", PLAN_EXAMPLE)
    op = pj.open_project(tmp_path / "p")
    assert not (tmp_path / "p" / "cache").exists()
    store.ensure_folders(op)
    assert (tmp_path / "p" / "cache" / "thumbs").is_dir()


def test_open_errors(tmp_path: Path) -> None:
    with pytest.raises(pj.ProjectNotFoundError):
        pj.open_project(tmp_path)
    (tmp_path / pj.PROJECT_FILE).write_text("{not json", encoding="utf-8")
    with pytest.raises(pj.CorruptProjectError):
        pj.open_project(tmp_path)
    write_project(tmp_path, {"version": 1, "cuts": [{"id": "a", "src": "/abs.png"}]})
    with pytest.raises(pj.CorruptProjectError):
        pj.open_project(tmp_path)
    write_project(tmp_path, {"cuts": []})
    with pytest.raises(pj.CorruptProjectError, match="version"):
        pj.open_project(tmp_path)


def test_a_newer_format_is_refused(tmp_path: Path) -> None:
    write_project(tmp_path, {**PLAN_EXAMPLE, "version": 99})
    with pytest.raises(pj.UnsupportedVersionError) as info:
        pj.open_project(tmp_path)
    assert info.value.version == 99


# ------------------------------------------------------------------ atomic save


def test_failed_save_keeps_the_previous_file_and_leaves_no_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    op = pj.create(tmp_path / "p")
    before = (op.folder / pj.PROJECT_FILE).read_bytes()
    op.project = sample_project()

    def boom(src: str, dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(pj.ProjectWriteError, match="disk full"):  # reported by the API, not a bare 500
        op.save()
    assert (op.folder / pj.PROJECT_FILE).read_bytes() == before
    assert [p.name for p in op.folder.iterdir() if p.name.endswith(".tmp")] == []


def test_a_read_only_project_still_opens(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_project(tmp_path / "p", PLAN_EXAMPLE)

    def refuse(self: Path, *args: object, **kwargs: object) -> None:
        raise PermissionError(13, "read-only file system", str(self))

    monkeypatch.setattr(Path, "mkdir", refuse)
    op = pj.open_project(tmp_path / "p")  # opening must not need write access
    assert op.project.cuts
    assert not (tmp_path / "p" / "cache").exists()


def test_save_writes_utf8_with_camel_case_keys(tmp_path: Path) -> None:
    op = pj.create(tmp_path / "p")
    op.project = sample_project()
    op.project.gaps[0].prompt.text = "風が気持ちいい"
    op.save()
    text = (op.folder / pj.PROJECT_FILE).read_text(encoding="utf-8")
    assert "風が気持ちいい" in text
    assert '"durationFrames"' in text and "duration_frames" not in text


# ------------------------------------------------------------------ migrations


def test_migrate_runs_each_step_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    def v0_to_v1(doc: dict[str, Any]) -> dict[str, Any]:
        # A fake v0 stored cut paths under "images" as a flat list.
        cuts = [{"id": f"c{i:03d}", "src": src} for i, src in enumerate(doc.pop("images"), start=1)]
        return {**doc, "version": 1, "cuts": cuts}

    monkeypatch.setitem(migrations.MIGRATIONS, 0, v0_to_v1)
    out = migrations.migrate({"version": 0, "images": ["cuts/a.png", "cuts/b.png"]})
    project = pj.Project.model_validate(out)
    assert [c.src for c in project.cuts] == ["cuts/a.png", "cuts/b.png"]


def test_opening_an_old_project_migrates_in_memory_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(migrations.MIGRATIONS, 0, lambda d: {**d, "version": 1})
    write_project(tmp_path, {"version": 0})
    raw_before = (tmp_path / pj.PROJECT_FILE).read_text(encoding="utf-8")
    op = pj.open_project(tmp_path)
    assert op.project.version == pj.CURRENT_VERSION
    assert (tmp_path / pj.PROJECT_FILE).read_text(encoding="utf-8") == raw_before
    op.save()
    assert (
        json.loads((tmp_path / pj.PROJECT_FILE).read_text(encoding="utf-8"))["version"] == pj.CURRENT_VERSION
    )


def test_missing_migration_step_is_unsupported() -> None:
    with pytest.raises(pj.UnsupportedVersionError):
        migrations.migrate({"version": 0})


def test_v1_project_migrates_to_the_current_tree_and_round_trips(tmp_path: Path) -> None:
    write_project(tmp_path, PLAN_EXAMPLE)
    opened = pj.open_project(tmp_path)
    assert opened.project.version == pj.CURRENT_VERSION
    assert opened.project.gaps[0].left_key == "c001"
    assert opened.project.gaps[0].right_key == "c002"
    assert opened.project.pages == []
    assert opened.project.cuts[0].preprocess == []
    assert '"version": 1' in (tmp_path / pj.PROJECT_FILE).read_text()
    opened.save()
    assert pj.open_project(tmp_path).project == opened.project


def test_v4_project_migrates_to_v5_with_empty_pages(tmp_path: Path) -> None:
    v4_doc = migrations.migrate(PLAN_EXAMPLE, current=4)
    assert v4_doc["version"] == 4 and "pages" not in v4_doc
    write_project(tmp_path, v4_doc)
    opened = pj.open_project(tmp_path)
    assert opened.project.version == pj.CURRENT_VERSION
    assert opened.project.pages == []
    opened.save()
    assert pj.open_project(tmp_path).project == opened.project


def test_v5_project_migrates_to_v6_preprocess_and_round_trips(tmp_path: Path) -> None:
    v5_doc = {
        "version": 5,
        "settings": {"width": 1080, "height": 1920, "fps": 30},
        "cuts": [
            {"id": "c001", "src": "cuts/c001.png", "name": "page1.png", "derived": "derived/c001_clean.png"},
            {"id": "c002", "src": "cuts/c002.png"},
        ],
        "gaps": [],
        "keys": [],
        "timeline": [],
        "pages": [],
    }
    write_project(tmp_path, v5_doc)
    opened = pj.open_project(tmp_path)
    assert opened.project.version == pj.CURRENT_VERSION
    assert [c.preprocess for c in opened.project.cuts] == [[], []]
    assert opened.project.cuts[0].derived == "derived/c001_clean.png"
    assert '"version": 5' in (tmp_path / pj.PROJECT_FILE).read_text()
    opened.save()
    saved = json.loads((tmp_path / pj.PROJECT_FILE).read_text(encoding="utf-8"))
    assert saved["version"] == pj.CURRENT_VERSION
    assert pj.open_project(tmp_path).project == opened.project


def test_a_broken_migration_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(migrations.MIGRATIONS, 0, lambda d: d)  # forgets to bump the version
    with pytest.raises(RuntimeError, match="produced version"):
        migrations.migrate({"version": 0})


def test_v3_migration_keeps_intents_and_adds_no_key_links(tmp_path: Path) -> None:
    existing = {"description": "Existing", "steps": [{"at": 0.25, "text": "A beat"}]}
    migrated = migrations.migrate(
        {"version": 3, "gaps": [{"intent": existing, "children": [{"intent": existing}]}]}
    )
    assert migrated["version"] == pj.CURRENT_VERSION
    assert migrated["gaps"][0] == {"intent": existing, "children": [{"intent": existing}]}
    write_project(
        tmp_path,
        {
            "version": 3,
            "cuts": [
                {"id": "c001", "src": "cuts/a.png"},
                {"id": "c002", "src": "cuts/b.png"},
            ],
            "gaps": [{"after": "c001", "before": "c002", "intent": existing}],
        },
    )
    gap = pj.open_project(tmp_path).project.gaps[0]
    assert gap.intent is not None and gap.intent.steps[0].text == "A beat"
    assert gap.intent_key_ids == []


def test_v6_project_migrates_to_v7_without_gap_classes(tmp_path: Path) -> None:
    """v6 gaps open unclassified and without a transition; a save writes the current version."""
    v6_doc = migrations.migrate(PLAN_EXAMPLE, current=6)
    assert v6_doc["version"] == 6
    write_project(tmp_path, v6_doc)
    opened = pj.open_project(tmp_path)
    assert opened.project.version == pj.CURRENT_VERSION
    assert opened.project.gaps[0].gap_class is None and opened.project.gaps[0].transition is None
    assert '"version": 6' in (tmp_path / pj.PROJECT_FILE).read_text(encoding="utf-8")
    opened.save()
    saved = json.loads((tmp_path / pj.PROJECT_FILE).read_text(encoding="utf-8"))
    assert saved["version"] == pj.CURRENT_VERSION and "gapClass" not in saved["gaps"][0]
    assert pj.open_project(tmp_path).project == opened.project


def test_v10_project_opens_unchanged_and_gets_the_negative_prompt_on_save(tmp_path: Path) -> None:
    """a real v10 project opens with an empty negative prompt; only a save rewrites the file."""
    folder = tmp_path / "v10"
    shutil.copytree(Path(__file__).parent / "fixtures" / "project-v10", folder)
    file = folder / pj.PROJECT_FILE
    raw = file.read_bytes()
    assert json.loads(raw)["version"] == 10
    opened = pj.open_project(folder)
    prompt = opened.project.gaps[0].prompt
    assert (prompt.text, prompt.by, prompt.negative) == ("she turns to the door", "prompt.template@1.0.0", "")
    assert file.read_bytes() == raw, "opening does not write"

    gaps.set_prompt(opened, "c001", "c002", negative="blurry")
    saved = json.loads(file.read_text(encoding="utf-8"))
    assert saved["version"] == 11
    assert saved["gaps"][0]["prompt"] == {
        "text": "she turns to the door",
        "by": "prompt.template@1.0.0",
        "negative": "blurry",
    }
    assert pj.open_project(folder).project == opened.project


def test_an_app_of_format_v10_refuses_a_v11_project() -> None:
    """The refusal an older app shows for a project saved with a negative prompt (or by any newer app)."""
    with pytest.raises(pj.UnsupportedVersionError):
        migrations.migrate({"version": 11}, current=10)
