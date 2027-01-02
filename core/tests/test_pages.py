"""Tests for segmented page import and polygon split editing (FR-3)."""

from __future__ import annotations

import shutil
import time
from collections.abc import Iterator
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from pydantic import ValidationError

from komadirector import project as pj
from komadirector.api import ApiConfig, create_app
from komadirector.project import cuts as cut_ops
from komadirector.project import gaps as gap_ops
from komadirector.project import pages as page_ops
from komadirector.project.timeline import build_timeline

TOKEN = "t"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
pytest.importorskip("komadirector_fake")
from komadirector_fake.sample import CUT_BOXES, draw_page  # noqa: E402


def _make_page_image(path: Path, size: tuple[int, int] = (400, 600)) -> Path:
    img = Image.new("RGB", size, (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle((20, 20, 180, 280), fill=(200, 120, 100), outline=(0, 0, 0), width=3)
    draw.rectangle((220, 20, 380, 280), fill=(100, 150, 210), outline=(0, 0, 0), width=3)
    draw.rectangle((20, 320, 380, 580), fill=(90, 190, 120), outline=(0, 0, 0), width=3)
    img.save(path, format="PNG")
    return path


# ------------------------------------------------------------------ unit tests


def test_import_page_copies_and_records_dimensions(tmp_path: Path) -> None:
    op = pj.create(tmp_path / "proj")
    src = _make_page_image(tmp_path / "manga_p1.png", (400, 600))
    page = page_ops.import_page(op, src)
    assert page.id == "p001"
    assert page.src == "pages/p001.png"
    assert page.name == "manga_p1.png"
    assert (page.width, page.height) == (400, 600)
    assert op.resolve(page.src).is_file()
    assert pj.open_project(op.folder).project.pages == [page]


def test_import_page_rejects_bad_input(tmp_path: Path) -> None:
    op = pj.create(tmp_path / "proj")
    with pytest.raises(page_ops.PageError, match="not a file"):
        page_ops.import_page(op, tmp_path / "missing.png")
    bad = tmp_path / "not_an_image.png"
    bad.write_bytes(b"hello world")
    with pytest.raises(page_ops.PageError, match="not a png"):
        page_ops.import_page(op, bad)
    assert op.project.pages == []
    assert list((op.folder / "pages").iterdir()) == []


def test_polygons_from_segment_data_handles_boxes_and_normalized_polygons() -> None:
    data = {
        "cuts": [
            {"file": "cut_01.png", "box": [10, 20, 100, 50]},
            {
                "file": "cut_02.png",
                "box": [100, 100, 200, 100],
                "polygon": [[0.0, 0.0], [1.0, 0.25], [1.0, 1.0], [0.0, 0.75]],
            },
            {
                "file": "cut_03.png",
                "polygon": [[10, 10], [80, 10], [60, 90]],
            },
        ]
    }
    polys = page_ops.polygons_from_segment_data(data, 400, 600)
    assert len(polys) == 3
    assert polys[0] == [(10.0, 20.0), (110.0, 20.0), (110.0, 70.0), (10.0, 70.0)]
    assert polys[1][0] == (100.0, 100.0)
    assert polys[1][1] == (299.0, 124.75)
    assert polys[2] == [(10.0, 10.0), (80.0, 10.0), (60.0, 90.0)]


def test_apply_splits_crops_slanted_polygon_and_preserves_unchanged_cuts(tmp_path: Path) -> None:
    op = pj.create(tmp_path / "proj")
    src = _make_page_image(tmp_path / "p1.png", (400, 600))
    page = page_ops.import_page(op, src)

    poly_a = [(220.0, 20.0), (380.0, 20.0), (380.0, 280.0), (220.0, 280.0)]
    poly_b = [(20.0, 20.0), (180.0, 20.0), (180.0, 280.0), (20.0, 280.0)]
    poly_c = [(20.0, 320.0), (380.0, 320.0), (380.0, 580.0), (20.0, 580.0)]
    updated, cuts = page_ops.apply_splits(op, page.id, [poly_a, poly_b, poly_c])
    assert [c.id for c in cuts] == ["c001", "c002", "c003"]
    assert [s.cut_id for s in updated.splits] == ["c001", "c002", "c003"]

    # Attach a prompt on the gap c001->c002 so we can verify unchanged cuts keep their gaps.
    gap_ops.set_prompt(op, "c001", "c002", "keep this prompt")

    # Fix split 3 into a slanted triangle; the first two splits stay untouched.
    slanted = [(20.0, 320.0), (380.0, 320.0), (380.0, 580.0)]
    updated2, cuts2 = page_ops.apply_splits(op, page.id, [poly_a, poly_b, slanted])
    assert [c.id for c in cuts2] == ["c001", "c002", "c004"]
    assert [c.id for c in op.project.cuts] == ["c001", "c002", "c004"]
    assert [s.cut_id for s in updated2.splits] == ["c001", "c002", "c004"]
    assert op.project.gaps[0].prompt.text == "keep this prompt"

    # The slanted crop masks pixels outside the triangle to white.
    with Image.open(op.resolve(cuts2[2].src)) as im:
        assert im.size == (360, 260)
        # Bottom-left corner (5, 250) is outside the upper-right triangle -> white
        assert im.getpixel((5, 250)) == (255, 255, 255)
        # Upper-right interior (300, 40) is inside the green panel -> non-white
        assert im.getpixel((300, 40)) != (255, 255, 255)


def test_apply_splits_replaces_the_untouched_blank_cut(tmp_path: Path) -> None:
    op = pj.create(tmp_path / "proj")
    cut_ops.add_blank_cut(op)  # a new project's blank cut
    page = page_ops.import_page(op, _make_page_image(tmp_path / "p1.png", (400, 600)))
    assert [c.id for c in op.project.cuts] == ["c000"]  # importing the page alone keeps it
    poly = [(20.0, 20.0), (180.0, 20.0), (180.0, 280.0), (20.0, 280.0)]
    _, cuts = page_ops.apply_splits(op, page.id, [poly], insert_index=1)
    assert [c.id for c in op.project.cuts] == [c.id for c in cuts] == ["c001"]


def test_removing_a_page_split_retimes_surviving_timeline_items(tmp_path: Path) -> None:
    op = pj.create(tmp_path / "project")
    page = page_ops.import_page(op, _make_page_image(tmp_path / "page.png"))
    top = [(20.0, 20.0), (180.0, 20.0), (180.0, 280.0), (20.0, 280.0)]
    middle = [(220.0, 20.0), (380.0, 20.0), (380.0, 280.0), (220.0, 280.0)]
    bottom = [(20.0, 320.0), (380.0, 320.0), (380.0, 580.0), (20.0, 580.0)]
    _, (first, _, last) = page_ops.apply_splits(op, page.id, [top, middle, bottom])
    build_timeline(op)

    page_ops.apply_splits(op, page.id, [top, bottom])

    reopened = pj.open_project(op.folder)
    assert [item.ref for item in reopened.project.timeline] == [first.id, last.id]
    assert reopened.project.timeline[1].time_frames == reopened.project.timeline[0].duration_frames


def test_apply_splits_with_cut_ids_preserves_cut_and_attached_work(tmp_path: Path) -> None:
    op = pj.create(tmp_path / "proj")
    page = page_ops.import_page(op, _make_page_image(tmp_path / "p1.png", (400, 600)))
    poly_a = [(220.0, 20.0), (380.0, 20.0), (380.0, 280.0), (220.0, 280.0)]
    poly_b = [(20.0, 20.0), (180.0, 20.0), (180.0, 280.0), (20.0, 280.0)]
    _, cuts = page_ops.apply_splits(op, page.id, [poly_a, poly_b])
    old_src = cuts[0].src
    gap_ops.set_prompt(op, "c001", "c002", "must survive vertex edit")
    op.project.cuts[0].derived = "derived/c001_clean.png"
    op.project.timeline.append(pj.TimelineItem(ref="c001", duration_frames=30))
    op.save()

    # Move a vertex on cut c001 while passing cut_ids: c001 keeps its id, gap, derived, timeline.
    moved_a = [(225.0, 25.0), (380.0, 20.0), (380.0, 280.0), (220.0, 280.0)]
    updated, cuts2 = page_ops.apply_splits(op, page.id, [moved_a, poly_b], cut_ids=["c001", "c002"])
    assert [c.id for c in cuts2] == ["c001", "c002"]
    assert cuts2[0].src != old_src  # freshly cropped file, original untouched
    assert op.resolve(old_src).is_file()
    assert cuts2[0].derived == "derived/c001_clean.png"
    assert op.project.gaps[0].prompt.text == "must survive vertex edit"
    assert op.project.timeline[0].ref == "c001"
    assert [s.cut_id for s in updated.splits] == ["c001", "c002"]


def test_apply_splits_preserves_alpha_on_transparent_pages(tmp_path: Path) -> None:
    op = pj.create(tmp_path / "proj")
    rgba_path = tmp_path / "transparent.png"
    im = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
    draw = ImageDraw.Draw(im)
    draw.rectangle((10, 10, 190, 190), fill=(80, 120, 200, 180))
    im.save(rgba_path, format="PNG")

    page = page_ops.import_page(op, rgba_path)
    rect = [(0.0, 0.0), (200.0, 0.0), (200.0, 200.0), (0.0, 200.0)]
    slanted = [(10.0, 10.0), (190.0, 10.0), (190.0, 190.0)]
    _, cuts = page_ops.apply_splits(op, page.id, [rect, slanted])

    with Image.open(op.resolve(cuts[0].src)) as rect_out:
        assert rect_out.mode == "RGBA"
        assert rect_out.getpixel((0, 0)) == (0, 0, 0, 0)
        assert rect_out.getpixel((100, 100)) == (80, 120, 200, 180)
    with Image.open(op.resolve(cuts[1].src)) as slant_out:
        assert slant_out.mode == "RGBA"
        assert slant_out.getpixel((5, 175)) == (0, 0, 0, 0)
        assert slant_out.getpixel((150, 20)) == (80, 120, 200, 180)


def test_deleting_cut_clears_split_cut_id_and_project_survives_move(tmp_path: Path) -> None:
    op = pj.create(tmp_path / "before")
    page = page_ops.import_page(op, _make_page_image(tmp_path / "p1.png"))
    poly_a = [(20.0, 20.0), (180.0, 20.0), (180.0, 280.0), (20.0, 280.0)]
    poly_b = [(220.0, 20.0), (380.0, 20.0), (380.0, 280.0), (220.0, 280.0)]
    page_ops.apply_splits(op, page.id, [poly_a, poly_b])

    cut_ops.delete(op, ["c001"])
    assert [c.id for c in op.project.cuts] == ["c002"]
    # Split outline stays on the page with cut_id cleared to None.
    assert len(op.project.pages[0].splits) == 2
    assert [s.cut_id for s in op.project.pages[0].splits] == [None, "c002"]

    moved = tmp_path / "elsewhere" / "proj"
    moved.parent.mkdir(parents=True)
    shutil.move(str(op.folder), str(moved))
    reopened = pj.open_project(moved)
    assert reopened.project.pages[0].src == "pages/p001.png"
    assert reopened.resolve(reopened.project.pages[0].src).is_file()


def test_page_model_validates_split_references_and_bounds() -> None:
    with pytest.raises(ValidationError, match="unknown cut"):
        pj.Project(
            version=5,
            pages=[
                pj.Page(
                    id="p001",
                    src="pages/p001.png",
                    width=100,
                    height=100,
                    splits=[pj.PageSplit(polygon=[[0, 0], [10, 0], [10, 10]], cut_id="c999")],
                )
            ],
        )
    with pytest.raises(ValidationError, match="outside 100x100"):
        pj.Project(
            version=5,
            pages=[
                pj.Page(
                    id="p001",
                    src="pages/p001.png",
                    width=100,
                    height=100,
                    splits=[pj.PageSplit(polygon=[[0, 0], [120, 0], [10, 10]])],
                )
            ],
        )


# ------------------------------------------------------------------ API integration


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]))) as c:
        yield c


def _call(client: TestClient, method: str, url: str, body: Any = None) -> Any:
    r = client.request(method, url, json=body, headers=AUTH)
    assert r.status_code == 200, f"{method} {url}: {r.status_code} {r.text}"
    return r.json()


def _wait_job(
    client: TestClient, plugin_id: str, job_input: dict[str, Any], settings: dict[str, Any] | None = None
) -> dict[str, Any]:
    body: dict[str, Any] = {"pluginId": plugin_id, "input": job_input}
    if settings is not None:
        body["settings"] = settings
    submitted = _call(client, "POST", "/jobs", body)
    deadline = time.monotonic() + 30
    while True:
        info: dict[str, Any] = _call(client, "GET", f"/jobs/{submitted['id']}")
        if info["state"] in ("succeeded", "failed", "cancelled"):
            assert info["state"] == "succeeded", info["error"]
            return info
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_api_segment_page_and_fix_wrong_split(client: TestClient, tmp_path: Path) -> None:
    folder = tmp_path / "proj"
    _call(client, "POST", "/project/create", {"folder": str(folder)})
    page_file = tmp_path / "synthetic_page.png"
    draw_page().save(page_file)

    imported = _call(client, "POST", "/pages/import", {"path": str(page_file)})
    page = imported["page"]
    assert page["id"] == "p001"
    assert page["src"] == "pages/p001.png"
    assert (page["width"], page["height"]) == (600, 900)

    # Source page is servable through the size-aware image endpoint.
    img_resp = client.get(f"/img/file/{page['src']}?w=256&token={TOKEN}")
    assert img_resp.status_code == 200

    # Run segment.fake-gutters on the imported page and load its splits.
    seg = _wait_job(client, "segment.fake-gutters", {"page": page["src"]})
    applied = _call(client, "POST", f"/pages/{page['id']}/splits/from-run", {"runId": seg["id"]})
    assert len(applied["cuts"]) == len(CUT_BOXES)
    assert len(applied["page"]["splits"]) == len(CUT_BOXES)
    assert applied["page"]["plugin"] == "segment.fake-gutters@1.0.0"

    # apply=False is refused while the page already has applied cuts (prevents orphaned cuts).
    refused_unapply = client.post(
        f"/pages/{page['id']}/splits/from-run",
        json={"runId": seg["id"], "apply": False},
        headers=AUTH,
    )
    assert refused_unapply.status_code == 400
    assert "already has applied cuts" in refused_unapply.json()["error"]["message"]

    # Importing a second page and applying page 1's segment run to page 2 is rejected.
    page2_file = _make_page_image(tmp_path / "page2.png", (400, 600))
    page2 = _call(client, "POST", "/pages/import", {"path": str(page2_file)})["page"]
    wrong_page = client.post(
        f"/pages/{page2['id']}/splits/from-run",
        json={"runId": seg["id"]},
        headers=AUTH,
    )
    assert wrong_page.status_code == 400
    assert "was made for" in wrong_page.json()["error"]["message"]

    # An empty segment run (e.g. blank white page) is refused rather than wiping existing cuts.
    blank_file = tmp_path / "blank.png"
    Image.new("RGB", (300, 300), (255, 255, 255)).save(blank_file, format="PNG")
    blank_page = _call(client, "POST", "/pages/import", {"path": str(blank_file)})["page"]
    empty_seg = _wait_job(client, "segment.fake-gutters", {"page": blank_page["src"]})
    refused_empty = client.post(
        f"/pages/{blank_page['id']}/splits/from-run",
        json={"runId": empty_seg["id"]},
        headers=AUTH,
    )
    assert refused_empty.status_code == 400
    assert "no cut polygons" in refused_empty.json()["error"]["message"]

    # Simulate user fixing a wrong split: merge the last two cuts into one big panel.
    polys = [s["polygon"] for s in applied["page"]["splits"]]
    fixed_polys = [
        polys[0],
        polys[1],
        [[30.0, 300.0], [570.0, 300.0], [570.0, 870.0], [30.0, 870.0]],
    ]
    edited = _call(
        client,
        "PUT",
        f"/pages/{page['id']}/splits",
        {
            "polygons": fixed_polys,
            "cutIds": [applied["cuts"][0]["id"], applied["cuts"][1]["id"], applied["cuts"][2]["id"]],
        },
    )
    assert len(edited["cuts"]) == 3
    # First two unchanged cuts and the edited third cut all kept their IDs.
    assert edited["cuts"][0]["id"] == applied["cuts"][0]["id"]
    assert edited["cuts"][1]["id"] == applied["cuts"][1]["id"]
    assert edited["cuts"][2]["id"] == applied["cuts"][2]["id"]
    assert edited["cuts"][2]["src"] != applied["cuts"][2]["src"]
    with Image.open(folder / edited["cuts"][2]["src"]) as merged_im:
        assert merged_im.size == (540, 570)


def test_fake_gutters_applies_exif_orientation(client: TestClient, tmp_path: Path) -> None:
    folder = tmp_path / "proj"
    _call(client, "POST", "/project/create", {"folder": str(folder)})
    # Draw upright 600x900 page, rotate 90 deg CCW (raw 900x600), and tag EXIF Orientation=6 (rotate 90 CW).
    upright = draw_page()
    raw = upright.rotate(90, expand=True)
    exif = Image.Exif()
    exif[0x0112] = 6
    rotated_jpg = tmp_path / "rotated.jpg"
    raw.save(rotated_jpg, format="JPEG", quality=95, exif=exif.tobytes())

    page = _call(client, "POST", "/pages/import", {"path": str(rotated_jpg)})["page"]
    assert (page["width"], page["height"]) == (600, 900)
    seg = _wait_job(client, "segment.fake-gutters", {"page": page["src"]})
    applied = _call(client, "POST", f"/pages/{page['id']}/splits/from-run", {"runId": seg["id"]})
    assert len(applied["cuts"]) == len(CUT_BOXES)
    # Every box must fit within upright 600x900 and bottom cut reaches y > 600.
    max_y = max(pt[1] for s in applied["page"]["splits"] for pt in s["polygon"])
    assert max_y > 600


def test_api_out_of_order_apply_refused_without_writing(client: TestClient, tmp_path: Path) -> None:
    """point 7: an older Apply that arrives after a newer one is refused with 409 and writes nothing."""
    folder = tmp_path / "proj"
    _call(client, "POST", "/project/create", {"folder": str(folder)})
    page_file = _make_page_image(tmp_path / "page.png", (600, 900))
    page = _call(client, "POST", "/pages/import", {"path": str(page_file)})["page"]
    initial_poly = [[20.0, 20.0], [580.0, 20.0], [580.0, 400.0], [20.0, 400.0]]
    first_saved = _call(
        client, "PUT", f"/pages/{page['id']}/splits", {"polygons": [initial_poly], "cutIds": [None]}
    )
    was = first_saved["page"]["splits"]
    cut_id = was[0]["cutId"]

    # Two Applies made from the same saved splits (`was`):
    older_body = {
        "polygons": [[[20.0, 20.0], [580.0, 20.0], [580.0, 350.0], [20.0, 350.0]]],
        "cutIds": [cut_id],
        "was": was,
    }
    newer_body = {
        "polygons": [
            initial_poly,
            [[20.0, 450.0], [580.0, 450.0], [580.0, 880.0], [20.0, 880.0]],
        ],
        "cutIds": [cut_id, None],
        "was": was,
    }

    # Newer Apply reaches the core first.
    newer = _call(client, "PUT", f"/pages/{page['id']}/splits", newer_body)
    assert len(newer["page"]["splits"]) == 2
    rev_after_newer = newer["project"]["revision"]
    cuts_files_before = sorted(p.name for p in (folder / "cuts").iterdir())
    disk_before = (folder / "project.json").read_bytes()

    # Older Apply reaches the core second: must be refused with 409 SplitsConflictError and write nothing.
    refused = client.put(f"/pages/{page['id']}/splits", json=older_body, headers=AUTH)
    assert refused.status_code == 409, f"expected 409, got {refused.status_code}: {refused.text}"
    assert refused.json()["error"]["type"] == "SplitsConflictError"

    # Nothing changed: cuts, page splits, revision, disk files, project.json are all untouched.
    now = _call(client, "GET", "/project")
    assert now["revision"] == rev_after_newer
    assert now["project"]["pages"][0]["splits"] == newer["page"]["splits"]
    assert sorted(p.name for p in (folder / "cuts").iterdir()) == cuts_files_before
    assert (folder / "project.json").read_bytes() == disk_before


def test_api_repeated_apply_after_lost_answer_does_not_duplicate_cuts(
    client: TestClient, tmp_path: Path
) -> None:
    """point 10: repeating an Apply whose answer was lost makes no second cut and writes nothing."""
    folder = tmp_path / "proj"
    _call(client, "POST", "/project/create", {"folder": str(folder)})
    page_file = _make_page_image(tmp_path / "page.png", (600, 900))
    page = _call(client, "POST", "/pages/import", {"path": str(page_file)})["page"]

    body = {
        "polygons": [
            [[20.0, 20.0], [580.0, 20.0], [580.0, 400.0], [20.0, 400.0]],
            [[20.0, 450.0], [580.0, 450.0], [580.0, 880.0], [20.0, 880.0]],
        ],
        "cutIds": [None, None],
        "was": [],
    }
    first = _call(client, "PUT", f"/pages/{page['id']}/splits", body)
    rev_after_first = first["project"]["revision"]
    cuts_after_first = [c["id"] for c in first["cuts"]]
    cuts_files_before = sorted(p.name for p in (folder / "cuts").iterdir())
    disk_before = (folder / "project.json").read_bytes()

    # The answer was lost; the client sends the exact same Apply again before the new state shows.
    second = _call(client, "PUT", f"/pages/{page['id']}/splits", body)
    assert [c["id"] for c in second["cuts"]] == cuts_after_first
    assert second["page"]["splits"] == first["page"]["splits"]
    assert second["project"]["revision"] == rev_after_first
    assert sorted(p.name for p in (folder / "cuts").iterdir()) == cuts_files_before
    assert (folder / "project.json").read_bytes() == disk_before


def test_apply_splits_was_edge_cases(tmp_path: Path) -> None:
    """checks for `was` comparison, conflict, repeated edit/delete, unapplied splits, and omission."""
    from komadirector.project.model import PageSplit

    op = pj.create(tmp_path / "proj")
    page = page_ops.import_page(op, _make_page_image(tmp_path / "page.png", (600, 900)))
    poly_a = [[20.0, 20.0], [580.0, 20.0], [580.0, 400.0], [20.0, 400.0]]
    poly_a2 = [[30.0, 20.0], [570.0, 20.0], [570.0, 400.0], [30.0, 400.0]]
    poly_b = [[20.0, 450.0], [580.0, 450.0], [580.0, 880.0], [20.0, 880.0]]

    # 1. Matching `was=[]` applies normally.
    updated, cuts = page_ops.apply_splits(op, page.id, [poly_a], cut_ids=[None], was=[])
    assert len(cuts) == 1
    cid = cuts[0].id
    was_a = list(updated.splits)

    # 2. Edit existing split in place, then repeat the exact Apply (lost answer): no second crop file.
    edited, edited_cuts = page_ops.apply_splits(op, page.id, [poly_a2], cut_ids=[cid], was=was_a)
    src_after_edit = edited_cuts[0].src
    rev_after_edit = op.revision
    files_after_edit = sorted(p.name for p in (op.folder / "cuts").iterdir())
    repeated, repeated_cuts = page_ops.apply_splits(op, page.id, [poly_a2], cut_ids=[cid], was=was_a)
    assert repeated == edited
    assert repeated_cuts[0].src == src_after_edit
    assert op.revision == rev_after_edit
    assert sorted(p.name for p in (op.folder / "cuts").iterdir()) == files_after_edit

    # 3. Conflict when a cut named in `cut_ids` was already removed by another Apply (409, not 400).
    was_a2 = list(edited.splits)
    page_ops.apply_splits(op, page.id, [poly_b], cut_ids=[None], was=was_a2)
    rev_after_b = op.revision
    files_after_b = sorted(p.name for p in (op.folder / "cuts").iterdir())
    with pytest.raises(page_ops.SplitsConflictError):
        page_ops.apply_splits(op, page.id, [poly_a2, poly_b], cut_ids=[cid, None], was=was_a2)
    assert op.revision == rev_after_b
    assert sorted(p.name for p in (op.folder / "cuts").iterdir()) == files_after_b

    # 4. Delete all splits, then repeat the delete (lost answer): no-op.
    was_b = list(op.project.pages[0].splits)
    emptied, empty_cuts = page_ops.apply_splits(op, page.id, [], cut_ids=[], was=was_b)
    assert emptied.splits == [] and empty_cuts == []
    rev_empty = op.revision
    emptied2, empty_cuts2 = page_ops.apply_splits(op, page.id, [], cut_ids=[], was=was_b)
    assert emptied2.splits == [] and empty_cuts2 == [] and op.revision == rev_empty

    # 5. Unapplied splits (cut_id=None) are NOT treated as already saved; Apply still crops them.
    unapplied = op.project.pages[0].model_copy(update={"splits": [PageSplit(polygon=poly_a, cut_id=None)]})
    op.replace(op.project.model_copy(update={"pages": [unapplied]}))
    applied_unapplied, new_cuts = page_ops.apply_splits(
        op, page.id, [poly_a], cut_ids=[None], was=[PageSplit(polygon=poly_a, cut_id=None)]
    )
    assert len(new_cuts) == 1 and applied_unapplied.splits[0].cut_id == new_cuts[0].id

    # 6. Omitting `was` behaves as before (overwrites without checking).
    _, overwritten = page_ops.apply_splits(op, page.id, [poly_b], cut_ids=[None])
    assert len(overwritten) == 1

    # 7. Malformed vertex in `was` raises PageError.
    with pytest.raises(page_ops.PageError):
        page_ops.apply_splits(
            op,
            page.id,
            [poly_b],
            was=[PageSplit(polygon=[[1.0], [2.0, 3.0], [4.0, 5.0]], cut_id=None)],
        )


def test_api_refused_splits_apply_preserves_import_undo(client: TestClient, tmp_path: Path) -> None:
    """a refused Apply (409) does not bump the project revision, so cut-import Undo still works."""
    folder = tmp_path / "proj"
    _call(client, "POST", "/project/create", {"folder": str(folder)})
    page_file = _make_page_image(tmp_path / "page.png", (600, 900))
    page = _call(client, "POST", "/pages/import", {"path": str(page_file)})["page"]
    poly = [[20.0, 20.0], [580.0, 20.0], [580.0, 400.0], [20.0, 400.0]]
    _call(client, "PUT", f"/pages/{page['id']}/splits", {"polygons": [poly], "cutIds": [None], "was": []})

    cut_file = _make_page_image(tmp_path / "extra.png", (200, 200))
    imported = _call(client, "POST", "/cuts/import", {"files": [str(cut_file)]})
    import_rev = imported["project"]["revision"]
    added_ids = [c["id"] for c in imported["cuts"]]

    # Stale Apply with old `was=[]` is refused with 409 and does not bump revision.
    refused = client.put(
        f"/pages/{page['id']}/splits",
        json={"polygons": [poly], "cutIds": [None], "was": []},
        headers=AUTH,
    )
    # Note: poly is already saved as page's split, so use a different polygon to trigger 409.
    assert refused.status_code == 200
    assert refused.json()["project"]["revision"] == import_rev

    other_poly = [[20.0, 450.0], [580.0, 450.0], [580.0, 880.0], [20.0, 880.0]]
    conflict = client.put(
        f"/pages/{page['id']}/splits",
        json={"polygons": [other_poly], "cutIds": [None], "was": []},
        headers=AUTH,
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["type"] == "SplitsConflictError"

    # Undo of the cut import still succeeds at `import_rev`.
    undone = client.post(
        "/cuts/import/undo",
        json={"ids": added_ids, "restoreBlank": False},
        headers={**AUTH, "X-Project-Revision": str(import_rev)},
    )
    assert undone.status_code == 200, undone.text


def test_apply_splits_unchanged_with_was_restores_page_cut_order(tmp_path: Path) -> None:
    """A1: an unchanged Apply whose `was` matches still runs and puts moved cuts back in page order."""
    op = pj.create(tmp_path / "proj")
    page = page_ops.import_page(op, _make_page_image(tmp_path / "page.png", (600, 900)))
    poly_a = [[20.0, 20.0], [580.0, 20.0], [580.0, 400.0], [20.0, 400.0]]
    poly_b = [[20.0, 450.0], [580.0, 450.0], [580.0, 880.0], [20.0, 880.0]]
    updated, cuts = page_ops.apply_splits(op, page.id, [poly_a, poly_b], cut_ids=[None, None], was=[])
    first_id, second_id = cuts[0].id, cuts[1].id

    # Move the first cut behind the second in the cut grid.
    cut_ops.move(op, [first_id], 2)
    assert [c.id for c in op.project.cuts] == [second_id, first_id]

    # Applying the unchanged splits with matching `was` restores page order.
    page_ops.apply_splits(
        op, page.id, [poly_a, poly_b], cut_ids=[first_id, second_id], was=list(updated.splits)
    )
    assert [c.id for c in op.project.cuts] == [first_id, second_id]


def test_apply_splits_redrawn_same_box_with_was_replaces_cut_and_gap(tmp_path: Path) -> None:
    """A1: deleting a split and drawing a new box in the same place replaces its cut and gap."""
    op = pj.create(tmp_path / "proj")
    page = page_ops.import_page(op, _make_page_image(tmp_path / "page.png", (600, 900)))
    poly_a = [[20.0, 20.0], [580.0, 20.0], [580.0, 400.0], [20.0, 400.0]]
    poly_b = [[20.0, 450.0], [580.0, 450.0], [580.0, 880.0], [20.0, 880.0]]
    updated, cuts = page_ops.apply_splits(op, page.id, [poly_a, poly_b], cut_ids=[None, None], was=[])
    first_id, second_id = cuts[0].id, cuts[1].id
    gap_ops.set_prompt(op, first_id, second_id, "keep going")
    assert len(op.project.gaps) == 1

    # User deleted split 1 and added a new box in the same place (`cut_ids=[None, second_id]`).
    _, next_cuts = page_ops.apply_splits(
        op, page.id, [poly_a, poly_b], cut_ids=[None, second_id], was=list(updated.splits)
    )
    assert next_cuts[0].id != first_id
    assert next_cuts[1].id == second_id
    assert op.project.gaps == []


BOXES = [
    [[20.0, 20.0], [580.0, 20.0], [580.0, 280.0], [20.0, 280.0]],
    [[20.0, 300.0], [580.0, 300.0], [580.0, 580.0], [20.0, 580.0]],
    [[20.0, 600.0], [580.0, 600.0], [580.0, 880.0], [20.0, 880.0]],
]


def _split_page(client: TestClient, tmp_path: Path) -> tuple[Any, list[str]]:
    """A project with one page split into three cuts: the page and the ids of the cuts."""
    _call(client, "POST", "/project/create", {"folder": str(tmp_path / "proj")})
    page_file = tmp_path / "page.png"
    draw_page().save(page_file)
    page = _call(client, "POST", "/pages/import", {"path": str(page_file)})["page"]
    saved = _call(client, "PUT", f"/pages/{page['id']}/splits", {"polygons": BOXES, "was": []})
    return saved["page"], [c["id"] for c in saved["cuts"]]


def _generate(client: TestClient, after: str, before: str) -> dict[str, Any]:
    """Submit a generation for the gap `after` to `before`."""
    cuts = {c["id"]: c["src"] for c in _call(client, "GET", "/project")["project"]["cuts"]}
    paths = list(cuts.values())
    body = {
        "pluginId": "generate.fake-blend",
        "input": {"cut_a": cuts.get(after, paths[0]), "cut_b": cuts.get(before, paths[-1])},
        "gap": [after, before],
    }
    job: dict[str, Any] = _call(client, "POST", "/jobs", body)
    return job


def _refused(client: TestClient, method: str, url: str, body: Any, error_type: str) -> str:
    """The message of a 409 `error_type` that left the project, its file and its cut files as they were."""
    before = _call(client, "GET", "/project")
    folder = Path(before["folder"])
    files = sorted(p.name for p in (folder / "cuts").iterdir())
    disk = (folder / "project.json").read_bytes()
    r = client.request(method, url, json=body, headers=AUTH)
    assert r.status_code == 409, f"{r.status_code} {r.text}"
    assert r.json()["error"]["type"] == error_type
    assert _call(client, "GET", "/project") == before
    assert sorted(p.name for p in (folder / "cuts").iterdir()) == files
    assert (folder / "project.json").read_bytes() == disk
    return str(r.json()["error"]["message"])


def test_api_splits_are_refused_while_a_job_makes_something_for_a_gap_they_remove(
    client: TestClient, tmp_path: Path
) -> None:
    page, (first, second, third) = _split_page(client, tmp_path)
    url = f"/pages/{page['id']}/splits"
    _call(client, "POST", "/jobs/pause")  # the job stays unfinished as long as the test needs
    job = _generate(client, first, second)
    without_second = {
        "polygons": [BOXES[0], BOXES[2]],
        "cutIds": [first, third],
        "was": page["splits"],
    }
    message = _refused(client, "PUT", url, without_second, "SplitsJobError")
    assert "has not finished" in message

    # Splits that keep both ends of the gap do not touch the job.
    kept = _call(client, "PUT", url, {**without_second, "polygons": BOXES[:2], "cutIds": [first, second]})
    assert [c["id"] for c in kept["cuts"]] == [first, second]

    without_second = {"polygons": [BOXES[0]], "cutIds": [first], "was": kept["page"]["splits"]}
    _refused(client, "PUT", url, without_second, "SplitsJobError")
    _call(client, "POST", f"/jobs/{job['id']}/cancel")
    assert len(_call(client, "PUT", url, without_second)["cuts"]) == 1


def test_api_a_segmentation_is_not_applied_while_a_job_fills_a_gap_it_removes(
    client: TestClient, tmp_path: Path
) -> None:
    page, (first, second, _) = _split_page(client, tmp_path)
    run = _wait_job(client, "segment.fake-gutters", {"page": page["src"]})
    _call(client, "POST", "/jobs/pause")
    job = _generate(client, first, second)
    url, body = f"/pages/{page['id']}/splits/from-run", {"runId": run["id"], "apply": True}
    _refused(client, "POST", url, body, "SplitsJobError")
    _call(client, "POST", f"/jobs/{job['id']}/cancel")
    assert _call(client, "POST", url, body)["cuts"]


def test_api_splits_are_refused_while_a_job_fills_a_gap_beside_a_key_they_remove(
    client: TestClient, tmp_path: Path
) -> None:
    page, (first, second, third) = _split_page(client, tmp_path)
    job = _generate(client, second, third)
    deadline = time.monotonic() + 30
    while (done := _call(client, "GET", f"/jobs/{job['id']}"))["state"] != "succeeded":
        assert done["state"] in ("queued", "running") and time.monotonic() < deadline, done
        time.sleep(0.01)
    _call(client, "PUT", f"/gaps/{second}/{third}/chosen", {"chosen": done["outputs"][:1]})
    accepted = _call(client, "POST", f"/gaps/{second}/{third}/keys", {"path": done["outputs"][0]})
    key = accepted["project"]["keys"][-1]["id"]
    _call(client, "POST", "/jobs/pause")
    _generate(client, second, key)
    # The third cut goes, and the key between it and the second goes with it.
    body = {"polygons": BOXES[:2], "cutIds": [first, second], "was": page["splits"]}
    _refused(client, "PUT", f"/pages/{page['id']}/splits", body, "SplitsJobError")


def _cuts_was(view: dict[str, Any]) -> list[dict[str, Any]]:
    """What a page sends as `cutsWas` for the project `view` it shows."""
    fields = ("id", "pluginId", "settings", "enabled")
    return [
        {"id": c["id"], "preprocess": [{k: s[k] for k in fields} for s in c["preprocess"]]}
        for c in view["project"]["cuts"]
    ]


def _add_step(client: TestClient, cut_id: str, settings: dict[str, Any] | None = None) -> Any:
    step = {"pluginId": "preprocess.fake-bubbles", "settings": settings or {}}
    return _call(client, "PUT", f"/cuts/{cut_id}/preprocess", {"steps": [step]})


def test_api_splits_are_refused_when_a_removed_cut_got_steps_since(
    client: TestClient, tmp_path: Path
) -> None:
    page, (first, second, third) = _split_page(client, tmp_path)
    url = f"/pages/{page['id']}/splits"
    seen = _cuts_was(_call(client, "GET", "/project"))
    body = {
        "polygons": [BOXES[0], BOXES[2]],
        "cutIds": [first, third],
        "was": page["splits"],
        "cutsWas": seen,
    }
    added = _add_step(client, second)
    message = _refused(client, "PUT", url, body, "SplitsCutsConflictError")
    assert "preprocessing steps" in message

    # Other settings of a step the page knows are a change too.
    seen = _cuts_was(added)
    changed = _add_step(client, second, {"threshold": 7})
    _refused(client, "PUT", url, {**body, "cutsWas": seen}, "SplitsCutsConflictError")

    # The page knows them now: the user agreed, so they go.
    applied = _call(client, "PUT", url, {**body, "cutsWas": _cuts_was(changed)})
    assert [c["id"] for c in applied["cuts"]] == [first, third]


def test_api_splits_go_on_when_steps_changed_only_at_a_cut_that_stays(
    client: TestClient, tmp_path: Path
) -> None:
    page, (first, second, third) = _split_page(client, tmp_path)
    seen = _cuts_was(_call(client, "GET", "/project"))
    _add_step(client, first)
    body = {
        "polygons": [BOXES[0], BOXES[2]],
        "cutIds": [first, third],
        "was": page["splits"],
        "cutsWas": seen,
    }
    applied = _call(client, "PUT", f"/pages/{page['id']}/splits", body)
    assert len(applied["cuts"][0]["preprocess"]) == 1 and second not in [c["id"] for c in applied["cuts"]]


@pytest.mark.parametrize("removes", [True, False])
def test_api_splits_are_refused_when_the_order_they_change_is_new(
    client: TestClient, tmp_path: Path, removes: bool
) -> None:
    page, (first, second, third) = _split_page(client, tmp_path)
    url = f"/pages/{page['id']}/splits"
    body = {
        "polygons": [BOXES[0], BOXES[2]] if removes else BOXES,
        "cutIds": [first, third] if removes else [first, second, third],
        "was": page["splits"],
        "cutsWas": _cuts_was(_call(client, "GET", "/project")),
    }
    moved = _call(client, "POST", "/cuts/move", {"ids": [first], "index": 3})
    assert "order" in _refused(client, "PUT", url, body, "SplitsCutsConflictError")
    applied = _call(client, "PUT", url, {**body, "cutsWas": _cuts_was(moved)})
    order = [c["id"] for c in applied["project"]["project"]["cuts"]]
    assert order == ([first, third] if removes else [first, second, third])
    # The same Apply again, its answer lost: it changes nothing any more, so there is nothing to refuse.
    again = {**body, "was": applied["page"]["splits"], "cutsWas": _cuts_was(moved)}
    assert _call(client, "PUT", url, again)["page"] == applied["page"]


def test_api_splits_that_lose_no_order_ignore_a_new_one(client: TestClient, tmp_path: Path) -> None:
    """Cuts added or moved elsewhere are no reason to refuse splits that keep every cut in its place."""
    page, _ = _split_page(client, tmp_path)
    extra = [str(_make_page_image(tmp_path / f"extra{i}.png")) for i in range(2)]
    _call(client, "POST", "/cuts/import", {"files": extra})
    view = _call(client, "GET", "/project")
    ids = [c["id"] for c in view["project"]["cuts"]]
    _call(client, "POST", "/cuts/move", {"ids": [ids[4]], "index": 3})
    body = {
        "polygons": [*BOXES[:2], [[20.0, 610.0], [580.0, 610.0], [580.0, 880.0], [20.0, 880.0]]],
        "cutIds": ids[:3],
        "was": page["splits"],
        "cutsWas": _cuts_was(view),
    }
    applied = _call(client, "PUT", f"/pages/{page['id']}/splits", body)
    assert [c["id"] for c in applied["project"]["project"]["cuts"]] == [*ids[:3], ids[4], ids[3]]


def test_api_splits_of_a_client_without_cuts_was_apply_as_before(client: TestClient, tmp_path: Path) -> None:
    page, (first, second, third) = _split_page(client, tmp_path)
    _add_step(client, second)
    _call(client, "POST", "/cuts/move", {"ids": [first], "index": 3})
    body = {"polygons": [BOXES[0], BOXES[2]], "cutIds": [first, third], "was": page["splits"]}
    applied = _call(client, "PUT", f"/pages/{page['id']}/splits", body)
    assert [c["id"] for c in applied["cuts"]] == [first, third]


FOUR = [[[20.0, t], [580.0, t], [580.0, t + 200.0], [20.0, t + 200.0]] for t in (10.0, 220.0, 430.0, 640.0)]


@pytest.fixture
def four(client: TestClient, tmp_path: Path) -> tuple[str, list[str], dict[str, Any]]:
    """A page of four cuts with a built timeline, each gap with a chosen candidate accepted as a key.

    Returns the splits URL, the ids of the cuts and the body of an Apply that removes the second cut.
    """
    _call(client, "POST", "/project/create", {"folder": str(tmp_path / "proj")})
    draw_page().save(tmp_path / "page.png")
    page = _call(client, "POST", "/pages/import", {"path": str(tmp_path / "page.png")})["page"]
    url = f"/pages/{page['id']}/splits"
    saved = _call(client, "PUT", url, {"polygons": FOUR, "was": []})
    ids = [c["id"] for c in saved["cuts"]]
    for after, before in pairwise(ids):
        outputs = _generated(client, after, before)
        _call(client, "PUT", f"/gaps/{after}/{before}/chosen", {"chosen": outputs[:1]})
        _call(client, "POST", f"/gaps/{after}/{before}/keys", {"path": outputs[0]})
    view = _call(client, "POST", "/timeline/build", {"folder": str(tmp_path / "proj")})
    body = {
        "polygons": [FOUR[0], *FOUR[2:]],
        "cutIds": [ids[0], *ids[2:]],
        "was": saved["page"]["splits"],
        "cutsWas": _cuts_was(view),
        "workWas": view["cutWork"],
    }
    return url, ids, body


def _generated(client: TestClient, after: str, before: str) -> list[str]:
    """The outputs of a generation for the gap `after` to `before`, once it succeeded."""
    job = _generate(client, after, before)
    deadline = time.monotonic() + 30
    while (done := _call(client, "GET", f"/jobs/{job['id']}"))["state"] != "succeeded":
        assert done["state"] in ("queued", "running") and time.monotonic() < deadline, done
        time.sleep(0.01)
    outputs: list[str] = done["outputs"]
    return outputs


def _change(client: TestClient, what: str, after: str, before: str) -> None:
    """Change one kind of work on the gap `after` to `before`."""
    project = _call(client, "GET", "/project")["project"]
    gap = next(g for g in project["gaps"] if (g["after"], g["before"]) == (after, before))
    key = next(k for k in project["keys"] if k["parentGapId"] == gap["id"])
    at = f"/gaps/{after}/{before}"
    if what == "prompt":
        _call(client, "PUT", f"{at}/prompt", {"text": "she turns"})
    elif what == "intent":
        _call(
            client, "PUT", f"{at}/intent", {"changes": {"description": "a turn"}, "was": {"description": ""}}
        )
    elif what == "run":
        _generated(client, after, before)
    elif what == "choice":
        _call(client, "PUT", f"{at}/chosen", {"chosen": []})
    elif what == "class":
        _call(client, "PUT", f"{at}/class", {"gapClass": "same-shot"})
    elif what == "key":
        child = next(c for c in gap["children"] if c["before"] == key["id"])
        outputs = _generated(client, child["after"], child["before"])
        _call(client, "PUT", f"/gaps/{child['after']}/{child['before']}/chosen", {"chosen": outputs[:1]})
        _call(client, "POST", f"/gaps/{child['after']}/{child['before']}/keys", {"path": outputs[0]})
    elif what == "key time":
        _call(client, "PUT", f"/keys/{key['id']}/time", {"timeFrames": key["timeFrames"] + 1})
    else:
        index = next(i for i, t in enumerate(project["timeline"]) if t["ref"] in (key["source"], key["id"]))
        folder = _call(client, "GET", "/project")["folder"]
        item = {"folder": folder, "ref": project["timeline"][index]["ref"], "durationFrames": 31}
        _call(client, "PUT", f"/timeline/items/{index}", item)


WORK = ["prompt", "intent", "run", "choice", "class", "key", "key time", "timeline"]


@pytest.mark.parametrize("what", WORK)
def test_api_splits_are_refused_when_work_they_take_away_is_new(
    client: TestClient, four: tuple[str, list[str], dict[str, Any]], what: str
) -> None:
    url, ids, body = four
    _change(client, what, ids[0], ids[1])
    message = _refused(client, "PUT", url, body, "SplitsCutsConflictError")
    assert "work on a cut these splits remove" in message
    # The page read the project again and asked: now it goes.
    now = _call(client, "GET", "/project")
    applied = _call(client, "PUT", url, {**body, "workWas": now["cutWork"]})
    assert [c["id"] for c in applied["cuts"]] == body["cutIds"]


@pytest.mark.parametrize("what", WORK)
def test_api_splits_go_on_when_work_they_leave_is_new(
    client: TestClient, four: tuple[str, list[str], dict[str, Any]], what: str
) -> None:
    url, ids, body = four
    _change(client, what, ids[2], ids[3])
    applied = _call(client, "PUT", url, body)
    kept = [(g["after"], g["before"]) for g in applied["project"]["project"]["gaps"]]
    assert kept == [(ids[2], ids[3])]


def test_api_splits_go_on_when_only_the_app_changed_what_goes(
    client: TestClient, four: tuple[str, list[str], dict[str, Any]]
) -> None:
    """A computed class and a rebuilt timeline are made anew by themselves: nobody would miss them."""
    url, ids, body = four
    folder = _call(client, "GET", "/project")["folder"]
    job = _call(
        client,
        "POST",
        "/jobs",
        {
            "pluginId": "prompt.fake-template",
            "input": {"cut_a": f"cuts/{ids[0]}.png", "cut_b": f"cuts/{ids[1]}.png"},
            "gap": ids[:2],
        },
    )
    while _call(client, "GET", f"/jobs/{job['id']}")["state"] in ("queued", "running"):
        time.sleep(0.01)
    _call(client, "POST", "/timeline/build", {"folder": folder})
    assert _call(client, "PUT", url, body)["cuts"]


def test_api_splits_without_work_was_apply_as_before(
    client: TestClient, four: tuple[str, list[str], dict[str, Any]]
) -> None:
    url, ids, body = four
    _change(client, "prompt", ids[0], ids[1])
    assert _call(client, "PUT", url, {k: v for k, v in body.items() if k != "workWas"})["cuts"]


def test_splits_see_a_key_time_saved_without_a_timeline(tmp_path: Path) -> None:
    """Also when a build would move the old and the new offset to the same place (#121)."""
    op = pj.create(tmp_path / "proj")
    page = page_ops.import_page(op, _make_page_image(tmp_path / "page.png", (600, 900)))
    _, cuts = page_ops.apply_splits(op, page.id, BOXES)
    first, second, third = (c.id for c in cuts)
    images = [f"gaps/x/{i}.png" for i in range(4)]
    for rel in images:
        op.resolve(rel).parent.mkdir(parents=True, exist_ok=True)
        _make_page_image(op.resolve(rel), (20, 20))
    gap_ops.set_chosen(op, first, second, images)
    gap_ops.accept_key(op, first, second, images[3], time_frames=1)
    seen = page_ops.cut_work(op.project)
    gap_ops.set_key_time(op, "k0001", 2)
    saved = op.project
    with pytest.raises(page_ops.SplitsCutsConflictError, match="work on a cut"):
        page_ops.apply_splits(op, page.id, [BOXES[0], BOXES[2]], cut_ids=[first, third], work_was=seen)
    assert op.project == saved


def test_cut_work_leaves_out_cuts_without_any_and_classes_the_app_computed(tmp_path: Path) -> None:
    op = pj.create(tmp_path / "proj")
    page = page_ops.import_page(op, _make_page_image(tmp_path / "page.png", (600, 900)))
    _, cuts = page_ops.apply_splits(op, page.id, BOXES)
    first, second, third = (c.id for c in cuts)
    assert page_ops.cut_work(op.project) == {}
    gap_ops.set_gap_class(op, first, second, "same-shot", by="prompt.any@1", run_id="r1")
    assert page_ops.cut_work(op.project) == {}
    gap_ops.set_prompt(op, second, third, "she turns")
    assert page_ops.cut_work(op.project).keys() == {second, third}


def test_api_preprocess_job_carries_cut_id_and_blocks_splits(client: TestClient, tmp_path: Path) -> None:
    """An unfinished preprocess job for a cut carries `cutId` and blocks splits that remove that cut."""
    page, (first, second, third) = _split_page(client, tmp_path)
    _call(
        client,
        "PUT",
        f"/cuts/{second}/preprocess",
        {"steps": [{"pluginId": "preprocess.fake-tone", "settings": {}}]},
    )
    run = _wait_job(client, "segment.fake-gutters", {"page": page["src"]})
    _call(client, "POST", "/jobs/pause")
    res = _call(client, "POST", f"/cuts/{second}/preprocess/run", {"useCache": False})
    [job] = res["jobs"]
    assert job["cutId"] == second

    url = f"/pages/{page['id']}/splits"
    without_second = {"polygons": [BOXES[0], BOXES[2]], "cutIds": [first, third], "was": page["splits"]}
    message = _refused(client, "PUT", url, without_second, "SplitsJobError")
    assert "has not finished" in message

    from_run_url = f"/pages/{page['id']}/splits/from-run"
    _refused(client, "POST", from_run_url, {"runId": run["id"], "apply": True}, "SplitsJobError")

    # Splits that keep the cut being preprocessed go through.
    kept = _call(client, "PUT", url, {**without_second, "polygons": BOXES[:2], "cutIds": [first, second]})
    assert [c["id"] for c in kept["cuts"]] == [first, second]

    # Retrying a cancelled preprocess job keeps its cutId and blocks splits again.
    _call(client, "POST", f"/jobs/{job['id']}/cancel")
    retried = _call(client, "POST", f"/jobs/{job['id']}/retry")
    assert retried["cutId"] == second
    without_second = {"polygons": [BOXES[0]], "cutIds": [first], "was": kept["page"]["splits"]}
    _refused(client, "PUT", url, without_second, "SplitsJobError")

    _call(client, "POST", f"/jobs/{retried['id']}/cancel")
    assert [c["id"] for c in _call(client, "PUT", url, without_second)["cuts"]] == [first]


@pytest.mark.parametrize("removes", [True, False])
def test_api_splits_are_refused_when_an_unseen_cut_is_inserted_between_page_cuts(
    client: TestClient, tmp_path: Path, removes: bool
) -> None:
    """A cut inserted between this page's cuts before Apply commits must not silently move."""
    page, (first, second, third) = _split_page(client, tmp_path)
    url = f"/pages/{page['id']}/splits"
    seen = _cuts_was(_call(client, "GET", "/project"))
    extra = _make_page_image(tmp_path / "extra.png", (64, 64))
    imported = _call(client, "POST", "/cuts/import", {"files": [str(extra)], "index": 1})
    inserted = imported["cuts"][0]["id"]
    assert [c["id"] for c in imported["project"]["project"]["cuts"]] == [first, inserted, second, third]

    body = {
        "polygons": [BOXES[0], BOXES[2]] if removes else BOXES,
        "cutIds": [first, third] if removes else [first, second, third],
        "was": page["splits"],
        "cutsWas": seen,
    }
    assert "order" in _refused(client, "PUT", url, body, "SplitsCutsConflictError")

    # Once the caller knows about the inserted cut, Apply goes through.
    seen_now = _cuts_was(_call(client, "GET", "/project"))
    applied = _call(client, "PUT", url, {**body, "cutsWas": seen_now})
    expected = [first, third, inserted] if removes else [first, second, third, inserted]
    assert [c["id"] for c in applied["project"]["project"]["cuts"]] == expected


def test_api_splits_allow_unseen_cuts_inserted_before_or_after_page_cuts(
    client: TestClient, tmp_path: Path
) -> None:
    """A cut inserted outside this page's span keeps its place and does not block Apply."""
    page, (first, _second, third) = _split_page(client, tmp_path)
    seen = _cuts_was(_call(client, "GET", "/project"))
    before_img = _make_page_image(tmp_path / "before.png", (64, 64))
    after_img = _make_page_image(tmp_path / "after.png", (64, 64))
    before_res = _call(client, "POST", "/cuts/import", {"files": [str(before_img)], "index": 0})
    before_id = before_res["cuts"][0]["id"]
    after_id = _call(client, "POST", "/cuts/import", {"files": [str(after_img)]})["cuts"][0]["id"]

    body = {
        "polygons": [BOXES[0], BOXES[2]],
        "cutIds": [first, third],
        "was": page["splits"],
        "cutsWas": seen,
    }
    applied = _call(client, "PUT", f"/pages/{page['id']}/splits", body)
    assert [c["id"] for c in applied["project"]["project"]["cuts"]] == [before_id, first, third, after_id]


def test_cut_work_and_apply_splits_track_run_outputs_including_nested_children(tmp_path: Path) -> None:
    """`run.outputs` on root and nested child gaps count in `cut_work` and are pruned on split removal."""
    from komadirector.project.model import Gap, Key, Run, TimelineItem

    op = pj.create(tmp_path / "proj")
    page = page_ops.import_page(op, _make_page_image(tmp_path / "page.png", (600, 900)))
    _, cuts = page_ops.apply_splits(op, page.id, BOXES)
    first, second, third = (c.id for c in cuts)

    root_out = "runs/r1/cand.png"
    child_out = "runs/r2/child.png"
    key_src = "runs/r1/k1.png"
    child_gap = Gap(
        after=first,
        before="k0001",
        id="g-child",
        parent_id="g-root",
        runs=[Run(plugin="generate.any@1", seed=1, settings={}, outputs=[child_out])],
    )
    child_gap_right = Gap(after="k0001", before=second, id="g-child-2", parent_id="g-root")
    root_gap = Gap(
        after=first,
        before=second,
        id="g-root",
        runs=[Run(plugin="generate.any@1", seed=1, settings={}, outputs=[root_out])],
        children=[child_gap, child_gap_right],
    )
    key = Key(id="k0001", kind="output", source=key_src, run_id="r1", parent_gap_id="g-root", time_frames=4)
    op.project = op.project.model_copy(
        update={
            "gaps": [root_gap],
            "keys": [key],
            "timeline": [
                TimelineItem(ref=first, duration_frames=12),
                TimelineItem(ref=root_out, duration_frames=12),
                TimelineItem(ref=child_out, duration_frames=12),
                TimelineItem(ref=third, duration_frames=12),
            ],
        }
    )
    op.save()

    seen_before = page_ops.cut_work(op.project)
    assert set(seen_before) == {first, second}

    # Editing a timeline item referencing a root run.outputs changes cut_work for both gap ends.
    edited_root = [
        item.model_copy(update={"duration_frames": 24, "edited": ["durationFrames"]})
        if item.ref == root_out
        else item
        for item in op.project.timeline
    ]
    op.project = op.project.model_copy(update={"timeline": edited_root})
    op.save()
    seen_root = page_ops.cut_work(op.project)
    assert seen_root[first] != seen_before[first] and seen_root[second] != seen_before[second]
    with pytest.raises(page_ops.SplitsCutsConflictError, match="work on a cut"):
        page_ops.apply_splits(op, page.id, [BOXES[0], BOXES[2]], cut_ids=[first, third], work_was=seen_before)

    # Editing a timeline item referencing a nested child gap's run.outputs also changes cut_work.
    edited_child = [
        item.model_copy(update={"duration_frames": 30, "edited": ["durationFrames"]})
        if item.ref == child_out
        else item
        for item in op.project.timeline
    ]
    op.project = op.project.model_copy(update={"timeline": edited_child})
    op.save()
    seen_child = page_ops.cut_work(op.project)
    assert seen_child[first] != seen_root[first] and seen_child[second] != seen_root[second]
    with pytest.raises(page_ops.SplitsCutsConflictError, match="work on a cut"):
        page_ops.apply_splits(op, page.id, [BOXES[0], BOXES[2]], cut_ids=[first, third], work_was=seen_root)

    # With up-to-date work_was, removing `second` prunes both root and child run.outputs from the timeline.
    page_ops.apply_splits(op, page.id, [BOXES[0], BOXES[2]], cut_ids=[first, third], work_was=seen_child)
    assert [t.ref for t in op.project.timeline] == [first, third]


def test_api_delete_and_redo_cut_are_not_blocked_by_preprocess_job(
    client: TestClient, tmp_path: Path
) -> None:
    """Only splits look at `cutId`; deleting a cut and redoing that removal stay allowed."""
    _page, (first, second, third) = _split_page(client, tmp_path)
    _call(
        client,
        "PUT",
        f"/cuts/{second}/preprocess",
        {"steps": [{"pluginId": "preprocess.fake-tone", "settings": {}}]},
    )
    _call(client, "POST", "/jobs/pause")
    _call(client, "POST", f"/cuts/{second}/preprocess/run", {"useCache": False})

    deleted = _call(client, "POST", "/cuts/delete", {"ids": [second]})
    assert [c["id"] for c in deleted["project"]["cuts"]] == [first, third]

    undone = _call(client, "POST", "/cuts/undo", {"step": deleted["undo"]["step"]})
    assert [c["id"] for c in undone["project"]["cuts"]] == [first, second, third]

    redone = _call(client, "POST", "/cuts/redo", {"step": undone["redo"]["step"]})
    assert [c["id"] for c in redone["project"]["cuts"]] == [first, third]


def test_api_splits_allow_inserted_cut_whose_place_does_not_change(
    client: TestClient, tmp_path: Path
) -> None:
    """A cut inserted before a removed trailing cut keeps its place and is not refused."""
    page, (first, second, third) = _split_page(client, tmp_path)
    seen = _cuts_was(_call(client, "GET", "/project"))
    extra = _make_page_image(tmp_path / "extra.png", (64, 64))
    inserted = _call(client, "POST", "/cuts/import", {"files": [str(extra)], "index": 2})["cuts"][0]["id"]
    assert [c["id"] for c in _call(client, "GET", "/project")["project"]["cuts"]] == [
        first,
        second,
        inserted,
        third,
    ]
    body = {
        "polygons": [BOXES[0], BOXES[1]],
        "cutIds": [first, second],
        "was": page["splits"],
        "cutsWas": seen,
    }
    applied = _call(client, "PUT", f"/pages/{page['id']}/splits", body)
    assert [c["id"] for c in applied["project"]["project"]["cuts"]] == [first, second, inserted]
