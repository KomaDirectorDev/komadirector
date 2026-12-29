from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from komadirector import project as pj
from komadirector.project import cuts

PNG = b"\x89PNG\r\n\x1a\n" + b"png-body"
JPEG = b"\xff\xd8\xff\xe0" + b"jpeg-body"
WEBP = b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"webp-body"


@pytest.fixture
def op(tmp_path: Path) -> pj.OpenProject:
    return pj.create(tmp_path / "project")


def make_files(folder: Path, files: dict[str, bytes]) -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    out = []
    for name, data in files.items():
        p = folder / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        out.append(p)
    return out


def ids(op: pj.OpenProject) -> list[str]:
    return [c.id for c in op.project.cuts]


def on_disk(op: pj.OpenProject) -> pj.Project:
    return pj.open_project(op.folder).project


def add_cuts(op: pj.OpenProject, tmp_path: Path, n: int) -> list[str]:
    files = make_files(tmp_path / "src", {f"p{i}.png": PNG for i in range(1, n + 1)})
    return [c.id for c in cuts.import_files(op, files).cuts]


# ------------------------------------------------------------------ blank cut


def test_blank_cut_is_a_white_png_the_size_of_the_canvas(op: pj.OpenProject) -> None:
    from PIL import Image

    blank = cuts.add_blank_cut(op)
    assert (blank.id, blank.src) == ("c000", "cuts/blank.png")
    assert ids(op) == ["c000"] and on_disk(op) == op.project
    with Image.open(op.resolve(blank.src)) as im:
        assert im.format == "PNG"
        assert im.size == (op.project.settings.width, op.project.settings.height) == (1080, 1920)
        assert im.convert("RGB").getextrema() == ((255, 255), (255, 255), (255, 255))
    assert cuts.untouched_blank_cut(op.project) == blank
    with pytest.raises(cuts.CutError):
        cuts.add_blank_cut(op)  # only for a project without cuts


def test_import_replaces_the_untouched_blank_cut(op: pj.OpenProject, tmp_path: Path) -> None:
    cuts.add_blank_cut(op)
    op.project = op.project.model_copy(update={"timeline": [pj.TimelineItem(ref="c000", duration_frames=30)]})
    op.save()
    new = add_cuts(op, tmp_path, 2)
    assert new == ["c001", "c002"]  # numbering is unchanged by the blank cut
    assert ids(op) == new
    assert op.project.timeline == []  # its timeline item went with it
    assert on_disk(op) == op.project
    assert cuts.untouched_blank_cut(op.project) is None


def test_import_at_index_zero_also_replaces_the_blank_cut(op: pj.OpenProject, tmp_path: Path) -> None:
    cuts.add_blank_cut(op)
    files = make_files(tmp_path / "src", {"a.png": PNG})
    assert [c.id for c in cuts.import_files(op, files, index=0).cuts] == ["c001"]
    assert ids(op) == ["c001"]


def test_an_import_says_when_it_replaced_the_blank_cut(op: pj.OpenProject, tmp_path: Path) -> None:
    cuts.add_blank_cut(op)
    first = cuts.import_files(op, make_files(tmp_path / "a", {"a.png": PNG}))
    assert first.replaced_blank is True
    second = cuts.import_files(op, make_files(tmp_path / "b", {"b.png": PNG}))
    assert second.replaced_blank is False


def test_undo_import_brings_the_blank_cut_back(op: pj.OpenProject, tmp_path: Path) -> None:
    cuts.add_blank_cut(op)
    (op.resolve(cuts.BLANK_CUT_SRC)).unlink()  # even when its file is gone, it is drawn again
    result = cuts.import_files(op, make_files(tmp_path / "src", {"a.png": PNG, "b.png": PNG}))
    cuts.undo_import(op, [c.id for c in result.cuts], restore_blank=True)
    assert ids(op) == ["c000"]
    assert cuts.untouched_blank_cut(op.project) is not None
    assert op.resolve(cuts.BLANK_CUT_SRC).is_file()
    assert on_disk(op) == op.project
    # The blank cut is untouched again, so the next import replaces it.
    assert cuts.import_files(op, make_files(tmp_path / "again", {"c.png": PNG})).replaced_blank is True


def test_undo_import_without_the_blank_cut_removes_only_the_imported_cuts(
    op: pj.OpenProject, tmp_path: Path
) -> None:
    add_cuts(op, tmp_path, 2)
    result = cuts.import_files(op, make_files(tmp_path / "more", {"x.png": PNG}), index=1)
    assert ids(op) == ["c001", "c003", "c002"]
    cuts.undo_import(op, [c.id for c in result.cuts], restore_blank=False)
    assert ids(op) == ["c001", "c002"]


def test_undo_import_refuses_to_bring_the_blank_cut_back_next_to_other_cuts(
    op: pj.OpenProject, tmp_path: Path
) -> None:
    add_cuts(op, tmp_path, 2)
    before = op.project
    with pytest.raises(cuts.CutError, match="only cuts"):
        cuts.undo_import(op, ["c002"], restore_blank=True)
    with pytest.raises(cuts.CutError, match="unknown cut ids"):
        cuts.undo_import(op, ["c009"], restore_blank=False)
    assert op.project is before


def test_a_touched_blank_cut_stays(op: pj.OpenProject, tmp_path: Path) -> None:
    cuts.add_blank_cut(op)
    cuts.duplicate(op, ["c000"])  # two cuts now: the blank one is in use
    assert cuts.untouched_blank_cut(op.project) is None
    add_cuts(op, tmp_path, 1)
    assert ids(op) == ["c000", "c001", "c002"]


def test_a_preprocessed_blank_cut_is_touched(op: pj.OpenProject) -> None:
    cuts.add_blank_cut(op)
    step = pj.PreprocessStep(id="s1", plugin_id="preprocess.fake")
    touched = op.project.cuts[0].model_copy(update={"preprocess": [step]})
    assert cuts.untouched_blank_cut(op.project.model_copy(update={"cuts": [touched]})) is None


def test_deleting_the_blank_cut_leaves_an_empty_project(op: pj.OpenProject) -> None:
    cuts.add_blank_cut(op)
    cuts.delete(op, ["c000"])
    assert ids(op) == []


# ------------------------------------------------------------------ import


def test_import_files_copies_in_order_with_new_ids(op: pj.OpenProject, tmp_path: Path) -> None:
    src = make_files(tmp_path / "src", {"b.png": PNG, "a.jpeg": JPEG, "c.webp": WEBP})
    new = cuts.import_files(op, src).cuts
    assert [c.id for c in new] == ["c001", "c002", "c003"]
    assert [c.src for c in new] == ["cuts/c001.png", "cuts/c002.jpg", "cuts/c003.webp"]
    assert [c.name for c in new] == ["b.png", "a.jpeg", "c.webp"]
    assert op.resolve("cuts/c002.jpg").read_bytes() == JPEG
    assert src[0].read_bytes() == PNG  # the user's original is untouched
    assert on_disk(op) == op.project  # saved


def test_import_inserts_at_index(op: pj.OpenProject, tmp_path: Path) -> None:
    add_cuts(op, tmp_path, 3)
    extra = make_files(tmp_path / "more", {"x.png": PNG})
    cuts.import_files(op, extra, index=1)
    assert ids(op) == ["c001", "c004", "c002", "c003"]


def test_format_is_detected_from_content_not_name(op: pj.OpenProject, tmp_path: Path) -> None:
    src = make_files(tmp_path / "src", {"really-a-jpeg.png": JPEG})
    (cut,) = cuts.import_files(op, src).cuts
    assert cut.src == "cuts/c001.jpg"


def test_unreadable_files_are_skipped_and_listed(op: pj.OpenProject, tmp_path: Path) -> None:
    src = make_files(
        tmp_path / "src",
        {"a.png": PNG, "fake.png": b"not an image", "notes.txt": b"x", "c013.psd": b"8BPS", "b.png": PNG},
    )
    result = cuts.import_files(op, [*src, tmp_path / "gone.png"])
    # The readable images keep their order and take consecutive ids.
    assert [(c.id, c.name) for c in result.cuts] == [("c001", "a.png"), ("c002", "b.png")]
    assert result.skipped == [
        cuts.Skipped("fake.png", "not a png, jpeg or webp image"),
        cuts.Skipped("notes.txt", "not an image"),
        cuts.Skipped("c013.psd", "unsupported image format"),
        cuts.Skipped("gone.png", "not found"),
    ]
    assert result.replaced_blank is False
    assert sorted(p.name for p in op.resolve("cuts").iterdir()) == ["c001.png", "c002.png"]
    assert on_disk(op) == op.project


def test_an_import_with_nothing_readable_fails_and_says_why(op: pj.OpenProject, tmp_path: Path) -> None:
    src = make_files(tmp_path / "src", {"fake.png": b"not an image", "notes.txt": b"x"})
    before = (op.folder / pj.PROJECT_FILE).read_bytes()
    with pytest.raises(
        cuts.CutError, match=r"nothing to import.*fake\.png \(not a png.*notes\.txt \(not an image\)"
    ):
        cuts.import_files(op, src)
    assert op.project.cuts == []
    assert (op.folder / pj.PROJECT_FILE).read_bytes() == before
    folder = make_files(tmp_path / "only-text", {"readme.md": b"x"})[0].parent
    with pytest.raises(cuts.CutError, match=r"readme\.md \(not an image\)"):
        cuts.import_folder(op, folder)


def test_an_oversized_file_is_skipped(
    op: pj.OpenProject, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = make_files(tmp_path / "src", {"big.png": PNG + b"x" * 100, "ok.png": PNG})
    monkeypatch.setattr(cuts, "MAX_IMAGE_BYTES", len(PNG) + 10)
    result = cuts.import_files(op, src)
    assert [(c.id, c.name) for c in result.cuts] == [("c001", "ok.png")]
    assert [s.name for s in result.skipped] == ["big.png"] and "larger than" in result.skipped[0].reason
    assert sorted(p.name for p in op.resolve("cuts").iterdir()) == ["c001.png"]  # no partial copy left


def test_import_errors(op: pj.OpenProject, tmp_path: Path) -> None:
    with pytest.raises(cuts.CutError, match="nothing to import"):
        cuts.import_files(op, [])
    with pytest.raises(cuts.CutError, match=r"missing\.png \(not found\)"):
        cuts.import_files(op, [tmp_path / "missing.png"])
    src = make_files(tmp_path / "src", {"a.png": PNG})
    with pytest.raises(cuts.CutError, match="out of range"):
        cuts.import_files(op, src, index=5)


def test_import_folder_uses_natural_order_and_skips_others(op: pj.OpenProject, tmp_path: Path) -> None:
    folder = tmp_path / "pages"
    make_files(
        folder,
        {
            "page10.png": PNG,
            "page2.png": PNG,
            "Page1.JPG": JPEG,
            ".hidden.png": PNG,
            "notes.txt": b"x",
            "sub/page0.png": PNG,
        },
    )
    result = cuts.import_folder(op, folder)
    assert [c.name for c in result.cuts] == ["Page1.JPG", "page2.png", "page10.png"]
    # Hidden files and subfolders are left out silently; other visible files are listed.
    assert result.skipped == [cuts.Skipped("notes.txt", "not an image")]


def test_import_folder_errors(op: pj.OpenProject, tmp_path: Path) -> None:
    with pytest.raises(cuts.CutError, match="not a folder"):
        cuts.import_folder(op, tmp_path / "nope")
    (tmp_path / "empty").mkdir()
    with pytest.raises(cuts.CutError, match="nothing to import"):
        cuts.import_folder(op, tmp_path / "empty")


def write_zip(path: Path, entries: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return path


def test_import_zip_in_natural_order(op: pj.OpenProject, tmp_path: Path) -> None:
    archive = write_zip(
        tmp_path / "pages.zip",
        {
            "ch1/p10.png": PNG,
            "ch1/p9.webp": WEBP,
            "__MACOSX/ch1/._p9.png": PNG,
            "readme.txt": b"x",
            "ch1/p1.jpg": JPEG,
        },
    )
    result = cuts.import_zip(op, archive)
    new = result.cuts
    assert result.skipped == [cuts.Skipped("readme.txt", "not an image")]
    assert [c.name for c in new] == ["p1.jpg", "p9.webp", "p10.png"]
    assert [c.src for c in new] == ["cuts/c001.jpg", "cuts/c002.webp", "cuts/c003.png"]


def test_zip_entry_paths_cannot_escape_the_project(op: pj.OpenProject, tmp_path: Path) -> None:
    archive = write_zip(tmp_path / "evil.zip", {"../../evil.png": PNG})
    (cut,) = cuts.import_zip(op, archive).cuts
    assert cut.src == "cuts/c001.png"
    assert not (tmp_path / "evil.png").exists()


def test_zip_errors(op: pj.OpenProject, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bad = tmp_path / "bad.zip"
    bad.write_bytes(b"not a zip")
    with pytest.raises(cuts.CutError, match="cannot read zip"):
        cuts.import_zip(op, bad)
    big = write_zip(tmp_path / "big.zip", {"a.png": PNG + b"x" * 100})
    monkeypatch.setattr(cuts, "MAX_IMAGE_BYTES", 50)
    with pytest.raises(cuts.CutError, match=r"nothing to import.*a\.png \(larger than"):
        cuts.import_zip(op, big)
    monkeypatch.setattr(cuts, "MAX_IMAGE_BYTES", 512 * 1024 * 1024)

    multi = write_zip(
        tmp_path / "multi.zip",
        {"a.png": PNG + b"x" * 40, "b.png": PNG + b"x" * 40},
    )
    monkeypatch.setattr(cuts, "MAX_ZIP_TOTAL_BYTES", 60)
    with pytest.raises(cuts.CutError, match="total limit"):
        cuts.import_zip(op, multi)
    monkeypatch.setattr(cuts, "MAX_ZIP_TOTAL_BYTES", 2 * 1024 * 1024 * 1024)

    many = write_zip(tmp_path / "many.zip", {"a.png": PNG, "b.png": PNG, "c.png": PNG})
    monkeypatch.setattr(cuts, "MAX_ZIP_FILES", 2)
    with pytest.raises(cuts.CutError, match="limit 2"):
        cuts.import_zip(op, many)
    assert op.project.cuts == []


def test_failed_save_rolls_back_the_in_memory_project(
    op: pj.OpenProject, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_cuts(op, tmp_path, 2)
    before = op.project

    def boom() -> None:
        raise pj.ProjectWriteError("disk full")

    monkeypatch.setattr(op, "save", boom)
    with pytest.raises(pj.ProjectWriteError):
        cuts.reorder(op, ["c002", "c001"])
    assert op.project is before  # memory matches project.json on disk
    with pytest.raises(pj.ProjectWriteError):
        cuts.import_files(op, make_files(tmp_path / "more", {"c.png": PNG}))
    assert op.project is before
    assert not (op.folder / "cuts" / "c003.png").exists()


def test_ids_skip_files_left_by_deleted_cuts(op: pj.OpenProject, tmp_path: Path) -> None:
    add_cuts(op, tmp_path, 3)
    cuts.delete(op, ["c003"])
    assert op.resolve("cuts/c003.png").exists()
    (new,) = cuts.import_files(op, make_files(tmp_path / "again", {"z.png": PNG})).cuts
    assert new.id == "c004"


# ------------------------------------------------------------------ order


def test_reorder(op: pj.OpenProject, tmp_path: Path) -> None:
    add_cuts(op, tmp_path, 3)
    cuts.reorder(op, ["c003", "c001", "c002"])
    assert ids(op) == ["c003", "c001", "c002"]
    assert [c.id for c in on_disk(op).cuts] == ["c003", "c001", "c002"]


@pytest.mark.parametrize(
    "order",
    [["c001", "c002"], ["c001", "c002", "c002"], ["c001", "c002", "c999"]],
)
def test_reorder_must_be_a_permutation(op: pj.OpenProject, tmp_path: Path, order: list[str]) -> None:
    add_cuts(op, tmp_path, 3)
    with pytest.raises(cuts.CutError):
        cuts.reorder(op, order)
    assert ids(op) == ["c001", "c002", "c003"]


@pytest.mark.parametrize(
    ("moving", "index", "expected"),
    [
        (["c004"], 0, ["c004", "c001", "c002", "c003", "c005"]),
        (["c001"], 5, ["c002", "c003", "c004", "c005", "c001"]),
        (["c001"], 3, ["c002", "c003", "c001", "c004", "c005"]),
        (["c005", "c002"], 1, ["c001", "c002", "c005", "c003", "c004"]),  # keeps relative order
        (["c002", "c003"], 2, ["c001", "c002", "c003", "c004", "c005"]),  # drop inside the selection
    ],
)
def test_move_like_drag_and_drop(
    op: pj.OpenProject, tmp_path: Path, moving: list[str], index: int, expected: list[str]
) -> None:
    add_cuts(op, tmp_path, 5)
    cuts.move(op, moving, index)
    assert ids(op) == expected


def test_gaps_go_inactive_after_a_reorder_and_come_back(op: pj.OpenProject, tmp_path: Path) -> None:
    add_cuts(op, tmp_path, 3)
    op.project = op.project.model_copy(
        update={"gaps": [pj.Gap(after="c001", before="c002", chosen=["gaps/x/a.png"])]}
    )
    op.save()
    assert [g.after for g in op.project.active_gaps()] == ["c001"]
    cuts.reorder(op, ["c002", "c001", "c003"])
    assert op.project.active_gaps() == []
    assert len(op.project.gaps) == 1  # kept, not lost
    cuts.reorder(op, ["c003", "c001", "c002"])
    assert [g.chosen for g in op.project.active_gaps()] == [["gaps/x/a.png"]]


# ------------------------------------------------------------------ delete, duplicate


def test_delete_removes_cut_gaps_and_timeline_but_keeps_files(op: pj.OpenProject, tmp_path: Path) -> None:
    add_cuts(op, tmp_path, 3)
    op.project = pj.Project.model_validate(
        {
            **op.project.model_dump(),
            "gaps": [
                {"after": "c001", "before": "c002", "chosen": ["gaps/1/a.png"]},
                {"after": "c002", "before": "c003", "chosen": ["gaps/2/a.png"]},
            ],
            "timeline": [
                {"ref": "c001", "duration_frames": 30},
                {"ref": "gaps/1/a.png", "duration_frames": 10},
                {"ref": "c002", "duration_frames": 30},
                {"ref": "gaps/2/a.png", "duration_frames": 10},
                {"ref": "c003", "duration_frames": 30},
            ],
        }
    )
    op.save()
    cuts.delete(op, ["c002"])
    assert ids(op) == ["c001", "c003"]
    assert op.project.gaps == []
    assert [t.ref for t in op.project.timeline] == ["c001", "c003"]
    assert op.resolve("cuts/c002.png").exists()
    saved = json.loads((op.folder / pj.PROJECT_FILE).read_text(encoding="utf-8"))
    assert [c["id"] for c in saved["cuts"]] == ["c001", "c003"]


def test_reorder_keeps_nested_gap_tree_and_delete_removes_its_subtree(
    op: pj.OpenProject, tmp_path: Path
) -> None:
    add_cuts(op, tmp_path, 2)
    op.project = pj.Project.model_validate(
        {
            **op.project.model_dump(),
            "keys": [
                {
                    "id": "k1",
                    "source": "runs/r1/a.png",
                    "parentGapId": "root",
                    "depth": 0,
                    "timeFrames": 12,
                }
            ],
            "gaps": [
                {
                    "id": "root",
                    "after": "c001",
                    "before": "c002",
                    "children": [
                        {"id": "left", "parentId": "root", "after": "c001", "before": "k1"},
                        {"id": "right", "parentId": "root", "after": "k1", "before": "c002"},
                    ],
                }
            ],
            "timeline": [{"ref": "runs/r1/a.png", "durationFrames": 12, "timeFrames": 12}],
        }
    )
    cuts.reorder(op, ["c002", "c001"])
    assert len(op.project.all_gaps()) == 3
    cuts.delete(op, ["c001"])
    assert op.project.gaps == []
    assert op.project.keys == []
    assert op.project.timeline == []


def test_delete_unknown_id_changes_nothing(op: pj.OpenProject, tmp_path: Path) -> None:
    add_cuts(op, tmp_path, 2)
    with pytest.raises(cuts.CutError, match="unknown"):
        cuts.delete(op, ["c001", "c404"])
    assert ids(op) == ["c001", "c002"]


def test_duplicate_inserts_after_each_original(op: pj.OpenProject, tmp_path: Path) -> None:
    add_cuts(op, tmp_path, 3)
    copies = cuts.duplicate(op, ["c003", "c001"])
    assert ids(op) == ["c001", "c004", "c002", "c003", "c005"]
    by_id = {c.id: c for c in op.project.cuts}
    assert by_id["c004"].src == by_id["c001"].src
    assert {c.id for c in copies} == {"c004", "c005"}
    assert on_disk(op) == op.project


def test_natural_key_and_sniff() -> None:
    assert sorted(["a10", "a2", "A1"], key=cuts.natural_key) == ["A1", "a2", "a10"]
    assert cuts.sniff_format(PNG) == "png"
    assert cuts.sniff_format(JPEG) == "jpeg"
    assert cuts.sniff_format(WEBP) == "webp"
    assert cuts.sniff_format(b"GIF89a") is None


def test_import_batched_commits_progressively_and_preserves_index(op: pj.OpenProject, tmp_path: Path) -> None:
    from collections.abc import Iterator
    from contextlib import contextmanager

    cuts.add_blank_cut(op)
    files = make_files(tmp_path / "src", {f"p{i}.png": PNG for i in range(1, 6)})
    events: list[tuple[cuts.ImportProgress, int, int]] = []

    @contextmanager
    def locked() -> Iterator[pj.OpenProject]:
        yield op

    def on_batch(progress: cuts.ImportProgress, committed: int) -> None:
        events.append((progress, committed, len(op.project.cuts)))

    result = cuts.import_batched(locked, files=files, batch_files=2, on_batch=on_batch)
    assert result.replaced_blank is True
    assert [c.name for c in result.cuts] == ["p1.png", "p2.png", "p3.png", "p4.png", "p5.png"]
    assert [e[1] for e in events] == [2, 2, 1]
    assert [e[2] for e in events] == [2, 4, 5]
    assert [e[0].done for e in events] == [2, 4, 5]
    assert all(e[0].total == 5 for e in events)
    assert not list(op.resolve("cuts").glob(".importing-*"))

    # Inserting at index=1 across multiple batches keeps all inserted cuts together in order.
    more = make_files(tmp_path / "more", {f"m{i}.png": PNG for i in range(1, 4)})
    ins = cuts.import_batched(locked, files=more, index=1, batch_files=2)
    assert ins.replaced_blank is False
    assert [c.name for c in op.project.cuts] == [
        "p1.png",
        "m1.png",
        "m2.png",
        "m3.png",
        "p2.png",
        "p3.png",
        "p4.png",
        "p5.png",
    ]


def test_import_batched_cleans_temp_files_on_commit_failure(
    op: pj.OpenProject, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections.abc import Iterator
    from contextlib import contextmanager

    files = make_files(tmp_path / "src", {f"p{i}.png": PNG for i in range(1, 4)})

    @contextmanager
    def locked() -> Iterator[pj.OpenProject]:
        yield op

    def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr(cuts, "_commit", boom)
    with pytest.raises(RuntimeError, match="disk full"):
        cuts.import_batched(locked, files=files, batch_files=2)
    assert not list(op.resolve("cuts").glob(".importing-*"))
    assert op.project.cuts == []
