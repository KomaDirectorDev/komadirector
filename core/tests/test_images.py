from __future__ import annotations

import io
import os
import threading
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from komadirector import images
from komadirector import project as pj
from komadirector.project import cuts


def save_image(path: Path, size: tuple[int, int], mode: str = "RGB", fmt: str = "PNG") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    color: int | tuple[int, ...] = 128 if mode == "L" else (200, 100, 50, 128)[: len(mode)]
    Image.new(mode, size, color).save(path, fmt)
    return path


@pytest.fixture
def op(tmp_path: Path) -> pj.OpenProject:
    o = pj.create(tmp_path / "p")
    src = save_image(tmp_path / "in" / "page.jpg", (2000, 3000), fmt="JPEG")
    alpha = save_image(tmp_path / "in" / "alpha.png", (1500, 1000), mode="RGBA")
    cuts.import_files(o, [src, alpha])
    return o


@pytest.fixture
def svc(op: pj.OpenProject) -> images.ImageService:
    return images.ImageService(op)


def thumbs(op: pj.OpenProject) -> list[str]:
    return sorted(p.name for p in op.resolve(images.CACHE_FOLDER).iterdir())


# ------------------------------------------------------------------ tiers


@pytest.mark.parametrize(
    ("requested", "original", "expected"),
    [
        (0, 2000, None),
        (1, 2000, 128),
        (128, 2000, 128),
        (129, 2000, 256),
        (1000, 2000, 1024),
        (1500, 2000, None),  # tier 2048 is not smaller than the original
        (1500, 4000, 2048),
        (5000, 9000, None),  # above the largest tier
        (300, 200, None),  # small originals are served as they are
    ],
)
def test_snap_width(requested: int, original: int, expected: int | None) -> None:
    assert images.snap_width(requested, original) == expected


def test_negative_width_is_an_error() -> None:
    with pytest.raises(images.ImageError):
        images.snap_width(-1, 100)


# ------------------------------------------------------------------ serving


def test_original_when_no_width(svc: images.ImageService, op: pj.OpenProject) -> None:
    served = svc.get_cut("c001")
    assert served.path == op.resolve("cuts/c001.jpg")
    assert served.media_type == "image/jpeg"
    assert served.tier is None


def test_thumbnail_has_the_tier_width_and_keeps_aspect(svc: images.ImageService) -> None:
    served = svc.get_cut("c001", 200)
    assert served.tier == 256
    assert served.media_type == "image/jpeg"
    with Image.open(served.path) as im:
        assert im.size == (256, 384)


def test_alpha_images_stay_png(svc: images.ImageService) -> None:
    served = svc.get_cut("c002", 100)
    assert served.media_type == "image/png"
    with Image.open(served.path) as im:
        assert im.mode == "RGBA"
        assert im.size == (128, 85)


def test_grayscale_stays_grayscale(op: pj.OpenProject, tmp_path: Path) -> None:
    (cut,) = cuts.import_files(op, [save_image(tmp_path / "g.png", (800, 1200), mode="L")]).cuts
    served = images.ImageService(op).get_cut(cut.id, 128)
    with Image.open(served.path) as im:
        assert im.mode == "L"


def test_cache_hit_reuses_the_file(svc: images.ImageService, op: pj.OpenProject) -> None:
    first = svc.get_cut("c001", 512)
    mtime = first.path.stat().st_mtime_ns
    again = images.ImageService(op).get_cut("c001", 500)  # new service: cache on disk is reused
    assert again.path == first.path
    assert again.etag == first.etag
    assert again.path.stat().st_mtime_ns == mtime
    assert len(thumbs(op)) == 1


def test_changed_source_gets_a_new_cache_entry(svc: images.ImageService, op: pj.OpenProject) -> None:
    before = svc.get_cut("c001", 128)
    src = op.resolve("cuts/c001.jpg")
    Image.new("RGB", (2000, 3000), (0, 0, 0)).save(src, "JPEG")
    st = src.stat()
    os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    after = svc.get_cut("c001", 128)
    assert after.path != before.path
    assert after.etag != before.etag
    with Image.open(after.path) as im:
        assert im.getpixel((10, 10)) == (0, 0, 0)


def test_identical_files_share_cache_entries(svc: images.ImageService, op: pj.OpenProject) -> None:
    cuts.duplicate(op, ["c001"])
    a = svc.get_cut("c001", 128)
    b = svc.get_cut("c003", 128)
    assert a.path == b.path


def test_deleted_cache_is_regenerated(svc: images.ImageService, op: pj.OpenProject) -> None:
    served = svc.get_cut("c001", 128)
    served.path.unlink()
    assert svc.get_cut("c001", 128).path.is_file()


def test_derived_variant(op: pj.OpenProject, tmp_path: Path) -> None:
    save_image(op.resolve("derived/c001_clean.png"), (400, 600))
    op.project = op.project.model_copy(
        update={
            "cuts": [
                c.model_copy(update={"derived": "derived/c001_clean.png"}) if c.id == "c001" else c
                for c in op.project.cuts
            ]
        }
    )
    svc = images.ImageService(op)
    assert svc.get_cut("c001", derived=True).path == op.resolve("derived/c001_clean.png")
    assert svc.get_cut("c002", derived=True).path == op.resolve("cuts/c002.png")  # no derived → src


def test_gap_candidates_are_servable(svc: images.ImageService, op: pj.OpenProject) -> None:
    save_image(op.resolve("gaps/g1/r0_0.png"), (1024, 1536))
    served = svc.get("gaps/g1/r0_0.png", 256)
    assert served.tier == 256


@pytest.mark.parametrize(
    "rel",
    ["project.json", "cache/thumbs/x.jpg", "../outside.png", "/abs.png", "cuts\\c001.jpg"],
)
def test_only_image_folders_inside_the_project(svc: images.ImageService, rel: str) -> None:
    with pytest.raises(images.ImageError):
        svc.get(rel)


def test_not_found(svc: images.ImageService) -> None:
    with pytest.raises(images.ImageNotFoundError):
        svc.get_cut("c999")
    with pytest.raises(images.ImageNotFoundError):
        svc.get("cuts/missing.png")


def test_corrupt_image(svc: images.ImageService, op: pj.OpenProject) -> None:
    op.resolve("gaps/bad.png").parent.mkdir(parents=True, exist_ok=True)
    op.resolve("gaps/bad.png").write_bytes(b"\x89PNG\r\n\x1a\nbroken")
    with pytest.raises(images.ImageError, match="cannot read"):
        svc.get("gaps/bad.png", 128)


def test_exif_rotated_jpeg_thumbnails_are_upright(op: pj.OpenProject, tmp_path: Path) -> None:
    """browsers show originals rotated by EXIF, so thumbnails must match."""
    src = tmp_path / "rotated.jpg"
    stored = Image.new("RGB", (3000, 2000), (255, 255, 255))
    stored.paste((0, 0, 0), (0, 0, 100, 100))  # black square at the stored top-left
    exif = Image.Exif()
    exif[images.EXIF_ORIENTATION] = 6  # displayed rotated 90 degrees clockwise
    stored.save(src, "JPEG", exif=exif)
    (cut,) = cuts.import_files(op, [src]).cuts
    served = images.ImageService(op).get_cut(cut.id, 1000)
    assert served.tier == 1024  # compared with the displayed width, 2000
    with Image.open(served.path) as im:
        assert im.size == (1024, 1536)  # portrait, as displayed
        pixel = im.convert("L").getpixel((1015, 8))
        assert isinstance(pixel, int) and pixel < 64  # the square is now top-right


def test_gif_outputs_are_servable(svc: images.ImageService, op: pj.OpenProject) -> None:
    """motion and render fakes write GIFs into runs/."""
    gif = save_image(op.resolve("runs/j1/clip.gif"), (64, 48), mode="P", fmt="GIF")
    served = svc.get("runs/j1/clip.gif")
    assert served.path == gif
    assert served.media_type == "image/gif"


def test_a_failed_decode_does_not_leak_its_lock(
    svc: images.ImageService, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(src: Path, out: Path, width: int) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(images, "_resize_to_file", broken)
    with pytest.raises(OSError, match="disk full"):
        svc.get_cut("c001", 128)
    assert svc._inflight == {}


def test_concurrent_requests_decode_once(
    svc: images.ImageService, op: pj.OpenProject, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    real = images._resize_to_file

    def counting(src: Path, out: Path, width: int) -> None:
        calls.append(width)
        real(src, out, width)

    monkeypatch.setattr(images, "_resize_to_file", counting)
    results: list[images.ServedImage] = []
    threads = [threading.Thread(target=lambda: results.append(svc.get_cut("c001", 1024))) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert calls == [1024]
    assert len({r.path for r in results}) == 1
    assert [p for p in thumbs(op) if p.startswith(".thumb.")] == []  # no temp files left


def test_resolve_blocks_path_and_symlink_escapes(op: pj.OpenProject, tmp_path: Path) -> None:
    outside = save_image(tmp_path / "outside.png", (64, 64))
    with pytest.raises(pj.ProjectError, match="escapes project folder"):
        op.resolve("cuts/../../outside.png")

    link = op.folder / "cuts" / "link.png"
    try:
        link.symlink_to(outside)
    except OSError as e:  # Windows without Developer Mode or admin rights
        pytest.skip(f"cannot create symlinks here: {e}")
    with pytest.raises(pj.ProjectError, match="escapes project folder"):
        op.resolve("cuts/link.png")
    with pytest.raises(pj.ProjectError, match="escapes project folder"):  # /img/* answers 400
        images.ImageService(op).get("cuts/link.png")

    inside = op.folder / "cuts" / "inside.png"
    inside.symlink_to(op.resolve(op.project.cuts[0].src))
    assert op.resolve("cuts/inside.png").is_file()  # links that stay inside still work


# ------------------------------------------------------------------ a refused cache file


@pytest.fixture
def refused(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Refuses every open of a cached thumbnail, as Windows does while it is renamed into place."""
    opened: list[str] = []
    real = Path.open

    def refusing(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self.parent.name == "thumbs":
            opened.append(self.name)
            raise PermissionError(13, "Permission denied")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", refusing)
    return opened


def test_a_refused_cache_file_is_answered_with_a_new_resize(
    svc: images.ImageService, op: pj.OpenProject, refused: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger=images.__name__)
    first = svc.serve(svc.pin_cut("c001"), 256)
    second = svc.serve(svc.pin_cut("c001"), 256)
    assert refused
    for served in (first, second):
        assert served.content is not None
        with Image.open(io.BytesIO(served.content)) as im:
            assert (im.width, im.format, served.media_type) == (256, "JPEG", "image/jpeg")
    assert first.etag == second.etag
    assert len(thumbs(op)) == 1
    assert svc._inflight == {}
    messages = [r.getMessage() for r in caplog.records]
    assert "thumbnail cache file refused (PermissionError): resizing again" in messages
    assert not any(str(op.folder) in message for message in messages)


def test_a_cached_thumbnail_is_not_written_again(
    svc: images.ImageService, op: pj.OpenProject, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second write would wait for readers of the first file on Windows, in the project's queue."""
    svc.serve(svc.pin_cut("c001"), 256)
    [name] = thumbs(op)
    replaced: list[str] = []
    monkeypatch.setattr(images, "replace_file", lambda src, dst: replaced.append(Path(dst).name))
    images._publish_bytes(b"the same picture", op.resolve(images.CACHE_FOLDER) / name)
    assert replaced == []
    assert thumbs(op) == [name]  # and no temporary file is left
