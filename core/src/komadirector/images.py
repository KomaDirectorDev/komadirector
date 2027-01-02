"""Size-aware image serving with an on-disk thumbnail cache.

The UI never loads originals into lists: it asks for an image at the width it will draw
(`GET /img/...?w=<px>`, wired up by the API server). This module answers such a request with a
file to send:

- The requested width snaps *up* to a tier (TIERS). A width of 0, a width above the largest tier,
  or a tier not smaller than the original returns the original file unchanged.
- Resized images live in `cache/thumbs/` under the source's content hash, so the cache is
  invalidated when a file changes, identical files share entries, and the folder can be deleted
  at any time (everything is regenerated).
- Decoding shrinks on load where the format allows it (JPEG DCT scaling via `draft`), then
  `reduce` + Lanczos. A semaphore caps concurrent decodes; concurrent requests for the same
  entry wait for one decode instead of starting their own.
- EXIF orientation: originals are sent unchanged (browsers apply the orientation), so thumbnails
  are rotated upright and tiers compare against the displayed width. The built-in plugins read
  images upright too, so coordinates agree everywhere.

Image serving lives in the core rather than the shell so the shell stays replaceable
(app/AGENTS.md, "Shell boundary").
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from PIL import Image, ImageOps

from .fileio import replace_file
from .project.errors import ProjectError
from .project.model import CLIP_MEDIA_TYPES, check_relative
from .project.store import OpenProject

log = logging.getLogger(__name__)

TIERS = (128, 256, 512, 1024, 2048)
SERVABLE_FOLDERS = ("cuts", "derived", "gaps", "pages", "runs")
CACHE_FOLDER = "cache/thumbs"
JPEG_QUALITY = 85
MEDIA_TYPES = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp", "GIF": "image/gif"}
CLIP_FOLDERS = ("runs", "gaps")
"""Clip files are served as they are by `ImageService.clip` (FR-15), by `CLIP_MEDIA_TYPES`."""
THUMB_VERSION = 2
"""Part of every thumbnail name and ETag; bump it when thumbnails would come out differently
(2: EXIF orientation applied), so stale cache files and browser caches are not reused."""
EXIF_ORIENTATION = 0x0112
_SWAPPED_ORIENTATIONS = (5, 6, 7, 8)  # the image is stored rotated by 90 or 270 degrees

Image.MAX_IMAGE_PIXELS = 200_000_000  # large manga pages are fine; refuse absurd decompression bombs


class ImageError(ProjectError):
    """The requested image cannot be served."""


class ImageNotFoundError(ImageError):
    """Unknown cut id or missing file."""


@dataclass(frozen=True)
class ServedImage:
    """What to send for one image request: a file (pinned or by path) or bytes made for it."""

    path: Path
    """The file to send: the original or a cached resize."""
    media_type: str
    etag: str
    """Changes whenever the bytes would change (content hash + tier)."""
    tier: int | None
    """The width tier, or None when the original is served."""
    handle: BinaryIO | None = None
    """The file, opened while the request's opening was checked (`ImageService.pin`): the answer
    sends these bytes, whatever happens to the path afterwards. The receiver closes it."""
    content: bytes | None = None
    """A resize made for this request and not kept in the cache (the project was closed or reopened
    while it was decoded): the answer sends these bytes."""

    def close(self) -> None:
        """Close the pinned file, if any."""
        if self.handle is not None:
            self.handle.close()


@dataclass
class PinnedImage:
    """A servable file opened under the request's opening check (`ImageService.pin`)."""

    rel: str
    path: Path
    handle: BinaryIO

    def close(self) -> None:
        """Close the file (when the answer does not take it over)."""
        self.handle.close()


@dataclass
class _Fingerprint:
    size: int
    mtime_ns: int
    digest: str
    width: int
    height: int
    format: str
    has_alpha: bool


def snap_width(requested: int, original_width: int) -> int | None:
    """The tier to serve for a requested width, or None for the original."""
    if requested < 0:
        raise ImageError(f"width must not be negative: {requested}")
    if requested == 0:
        return None
    tier = next((t for t in TIERS if t >= requested), None)
    if tier is None or tier >= original_width:
        return None
    return tier


def upright_size(image: Image.Image) -> tuple[int, int]:
    """Read the displayed dimensions without decoding any pixels."""
    width, height = image.size
    if image.getexif().get(EXIF_ORIENTATION, 1) in _SWAPPED_ORIENTATIONS:
        return height, width
    return width, height


CachePublisher = Callable[[Callable[[], None]], None]
"""Hands a thumbnail cache write to the project's owner, which runs it in its operation slot."""


class ImageService:
    """Serves the images of one open project.

    `op` is the committed snapshot the reads answer from; the dispatcher swaps it as operations
    commit. With `publish`, a resize made off-queue is written to the cache only through the owner
    (docs/design/project-opening-queue.md): the write is handed over and runs in the owner's slot,
    which drops it when the project moved or closed meanwhile.
    """

    def __init__(
        self, op: OpenProject, *, max_concurrent_decodes: int = 4, publish: CachePublisher | None = None
    ) -> None:
        self.op = op
        self._publish = publish
        self._decode_slots = threading.BoundedSemaphore(max_concurrent_decodes)
        self._lock = threading.Lock()
        self._fingerprints: dict[str, _Fingerprint] = {}
        self._inflight: dict[Path, threading.Lock] = {}
        self._retired = False

    def retire(self) -> None:
        """Stop writing resizes into the cache: the project was closed, reopened or moved.

        A decode still running keeps its answer but no longer writes into the cache (`serve`).
        """
        with self._lock:
            self._retired = True

    # -------------------------------------------------------------- lookup

    def cut_path(self, cut_id: str, *, derived: bool = False) -> str:
        """Project-relative path of a cut's original (or its derived image, if any)."""
        cut = next((c for c in self.op.project.cuts if c.id == cut_id), None)
        if cut is None:
            raise ImageNotFoundError(f"unknown cut {cut_id!r}")
        if derived and cut.derived:
            return cut.derived
        return cut.src

    def _source(self, rel: str) -> Path:
        try:
            check_relative(rel)
        except ValueError as e:
            raise ImageError(str(e)) from e
        top = PurePosixPath(rel).parts[0]
        if top not in SERVABLE_FOLDERS:
            raise ImageError(f"not a servable image folder: {rel!r}")
        path = self.op.resolve(rel)
        if not path.is_file():
            raise ImageNotFoundError(f"no such image: {rel!r}")
        return path

    def _fingerprint(self, rel: str, path: Path) -> _Fingerprint:
        st = path.stat()
        with self._lock:
            fp = self._fingerprints.get(rel)
        if fp and fp.size == st.st_size and fp.mtime_ns == st.st_mtime_ns:
            return fp
        h = hashlib.sha256()
        with path.open("rb") as f:
            while chunk := f.read(1024 * 1024):
                h.update(chunk)
        try:
            with Image.open(path) as im:  # reads the header only
                width, height = upright_size(im)
                fmt = im.format or ""
                has_alpha = im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info
        except (OSError, Image.DecompressionBombError) as e:
            raise ImageError(f"cannot read image {rel!r}: {e}") from e
        if fmt not in MEDIA_TYPES:
            raise ImageError(f"unsupported image format {fmt!r}: {rel!r}")
        fp = _Fingerprint(st.st_size, st.st_mtime_ns, h.hexdigest(), width, height, fmt, has_alpha)
        with self._lock:
            self._fingerprints[rel] = fp
        return fp

    # -------------------------------------------------------------- serving

    def get(self, rel: str, width: int = 0) -> ServedImage:
        """The file to serve for project-relative `rel` drawn `width` pixels wide (0 = original)."""
        path = self._source(rel)
        fp = self._fingerprint(rel, path)
        tier = snap_width(width, fp.width)
        if tier is None:
            return ServedImage(path, MEDIA_TYPES[fp.format], f'"{fp.digest[:32]}"', None)
        ext, media = (".png", "image/png") if fp.has_alpha else (".jpg", "image/jpeg")
        out = self.op.resolve(CACHE_FOLDER) / f"{fp.digest[:32]}_{tier}_v{THUMB_VERSION}{ext}"
        if not out.is_file():
            self._render(path, out, tier)
        return ServedImage(out, media, f'"{fp.digest[:32]}-{tier}-v{THUMB_VERSION}"', tier)

    def clip(self, rel: str) -> ServedImage:
        """A motion clip (GIF, WebP, MP4 or WebM) under `runs/` or `gaps/`, sent as it is.

        Clips are never decoded or resized here; the browser plays them. The ETag follows the file's
        size and modification time, so a replaced file is fetched again.
        """
        try:
            check_relative(rel)
        except ValueError as e:
            raise ImageError(str(e)) from e
        if PurePosixPath(rel).parts[0] not in CLIP_FOLDERS:
            raise ImageError(f"not a clip folder: {rel!r}")
        media = CLIP_MEDIA_TYPES.get(PurePosixPath(rel).suffix.lower())
        if media is None:
            raise ImageError(f"not a clip file type: {rel!r}")
        path = self.op.resolve(rel)
        if not path.is_file():
            raise ImageNotFoundError(f"no such clip: {rel!r}")
        st = path.stat()
        return ServedImage(path, media, f'"clip-{st.st_size:x}-{st.st_mtime_ns:x}"', None)

    # -------------------------------------------------------------- pinned serving (the routes)

    def pin(self, rel: str) -> PinnedImage:
        """Open the image at project-relative `rel`; call under the request's opening check.

        The open file is what `serve` reads and sends, so a reopen, a Save as or a replaced file after
        the check cannot change the bytes this request gets.
        """
        path = self._source(rel)
        return PinnedImage(rel, path, path.open("rb"))

    def pin_cut(self, cut_id: str, *, derived: bool = False) -> PinnedImage:
        """`pin` for a cut's original (or its derived image); call under the opening check."""
        return self.pin(self.cut_path(cut_id, derived=derived))

    def pin_clip(self, rel: str) -> ServedImage:
        """A motion clip like `clip`, opened now; call under the request's opening check."""
        served = self.clip(rel)
        handle = served.path.open("rb")
        st = os.fstat(handle.fileno())
        return ServedImage(
            served.path, served.media_type, f'"clip-{st.st_size:x}-{st.st_mtime_ns:x}"', None, handle=handle
        )

    def serve(self, pinned: PinnedImage, width: int = 0) -> ServedImage:
        """What to send for a pinned image drawn `width` pixels wide (0 = original), outside the lock.

        Reads only the pinned file. A resize is written to the cache only while this service still
        serves the open project; after it was retired the resize is sent from memory. A cache file
        that cannot be opened right now is resized again (`_open_cached`). The answer takes over the
        pinned file or closes it.
        """
        try:
            fp = self._fingerprint_open(pinned.rel, pinned.handle)
            tier = snap_width(width, fp.width)
            if tier is None:
                pinned.handle.seek(0)
                return ServedImage(
                    pinned.path, MEDIA_TYPES[fp.format], f'"{fp.digest[:32]}"', None, handle=pinned.handle
                )
            ext, media = (".png", "image/png") if fp.has_alpha else (".jpg", "image/jpeg")
            out = self.op.resolve(CACHE_FOLDER) / f"{fp.digest[:32]}_{tier}_v{THUMB_VERSION}{ext}"
            etag = f'"{fp.digest[:32]}-{tier}-v{THUMB_VERSION}"'
            cached = self._open_cached(out)
            if cached is not None:
                pinned.close()
                return ServedImage(out, media, etag, tier, handle=cached)
            content = self._render_pinned(pinned.handle, out, tier)
            pinned.close()
            return ServedImage(out, media, etag, tier, content=content)
        except BaseException:
            pinned.close()
            raise

    @staticmethod
    def _open_cached(out: Path) -> BinaryIO | None:
        """The cached resize, or None when there is none or the system refuses to open it.

        Windows can refuse it while another request's resize is renamed into place. The caller can make
        the same bytes itself, so that is a cache miss and no error: a browser does not ask again
        for a picture that was answered with one.
        """
        try:
            return out.open("rb")
        except FileNotFoundError:
            return None
        except PermissionError as e:
            log.info("thumbnail cache file refused (%s): resizing again", type(e).__name__)
            return None

    def _fingerprint_open(self, rel: str, handle: BinaryIO) -> _Fingerprint:
        """`_fingerprint` of an open file: its size, time and bytes, never the path's."""
        st = os.fstat(handle.fileno())
        with self._lock:
            fp = self._fingerprints.get(rel)
        if fp and fp.size == st.st_size and fp.mtime_ns == st.st_mtime_ns:
            return fp
        handle.seek(0)
        h = hashlib.sha256()
        while chunk := handle.read(1024 * 1024):
            h.update(chunk)
        handle.seek(0)
        try:
            with Image.open(handle) as im:  # reads the header only; Pillow leaves our file open
                width, height = upright_size(im)
                fmt = im.format or ""
                has_alpha = im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info
        except (OSError, Image.DecompressionBombError) as e:
            raise ImageError(f"cannot read image {rel!r}: {e}") from e
        if fmt not in MEDIA_TYPES:
            raise ImageError(f"unsupported image format {fmt!r}: {rel!r}")
        fp = _Fingerprint(st.st_size, st.st_mtime_ns, h.hexdigest(), width, height, fmt, has_alpha)
        with self._lock:
            self._fingerprints[rel] = fp
        return fp

    def _render_pinned(self, handle: BinaryIO, out: Path, tier: int) -> bytes:
        """Resize the pinned file and return the bytes. They are also written to the cache at `out`,
        unless the service was retired meanwhile."""
        with self._lock:
            entry_lock = self._inflight.setdefault(out, threading.Lock())
        try:
            with entry_lock:  # one decode per entry; a later caller reads what the first cached
                cached = self._open_cached(out)
                if cached is not None:
                    with cached:
                        return cached.read()  # named by content: the same bytes this resize makes
                with self._decode_slots:
                    handle.seek(0)
                    data = _resize_to_bytes(handle, tier, out.suffix)
                with self._lock:  # `retire` waits for this, so no write lands after it
                    retired = self._retired
                if retired:
                    log.info("thumbnail not cached: the project changed while it was decoded")
                elif self._publish is not None:
                    self._publish(lambda: _publish_bytes(data, out))
                else:
                    with self._lock:
                        if not self._retired:
                            _publish_bytes(data, out)
                return data
        finally:  # also after a failed decode, so the entry never leaks
            with self._lock:
                if self._inflight.get(out) is entry_lock:
                    del self._inflight[out]

    def get_cut(self, cut_id: str, width: int = 0, *, derived: bool = False) -> ServedImage:
        return self.get(self.cut_path(cut_id, derived=derived), width)

    def _render(self, src: Path, out: Path, tier: int) -> None:
        with self._lock:
            entry_lock = self._inflight.setdefault(out, threading.Lock())
        try:
            with entry_lock:  # one decode per entry; later callers find the file
                if out.is_file():
                    return
                with self._decode_slots:
                    _resize_to_file(src, out, tier)
        finally:  # also after a failed decode, so the entry never leaks
            with self._lock:
                if self._inflight.get(out) is entry_lock:
                    del self._inflight[out]


def _resize_to_bytes(src: BinaryIO, width: int, suffix: str) -> bytes:
    """`_resize_to_file` into memory, from an open file."""
    img = _resized(src, width)
    buf = io.BytesIO()
    if suffix == ".png":
        img.save(buf, "PNG", optimize=False)
    else:
        img.save(buf, "JPEG", quality=JPEG_QUALITY)
    return buf.getvalue()


def _publish_bytes(data: bytes, out: Path) -> None:
    """Write a resize into the cache atomically (a temporary file, then replace).

    A file that is there already has the same bytes, as its name says. It is left alone: on Windows the
    replace would wait for everyone who reads it, and the project's queue with it.
    """
    if out.is_file():
        return
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".thumb.", suffix=out.suffix, dir=out.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        replace_file(tmp, out)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _resized(src: Path | BinaryIO, width: int) -> Image.Image:
    """Decode `src` and resize it upright to `width` pixels wide."""
    with Image.open(src) as im:
        swapped = im.getexif().get(EXIF_ORIENTATION, 1) in _SWAPPED_ORIENTATIONS
        w, h = (im.height, im.width) if swapped else im.size  # as displayed
        height = max(1, round(h * width / w))
        stored = (height, width) if swapped else (width, height)
        im.draft(im.mode if im.mode in ("L", "RGB") else "RGB", stored)  # JPEG only
        im.load()
        # Match what browsers show for the original and what the built-in plugins see.
        upright = ImageOps.exif_transpose(im)
        has_alpha = upright.mode in ("RGBA", "LA", "PA") or "transparency" in upright.info
        img: Image.Image = upright.convert(
            "RGBA" if has_alpha else ("L" if upright.mode in ("L", "1") else "RGB")
        )
        factor = min(img.width // width, img.height // height)
        if factor >= 2:
            img = img.reduce(factor)  # fast box pre-shrink; Lanczos does the final step
        return img.resize((width, height), Image.Resampling.LANCZOS)


def _resize_to_file(src: Path, out: Path, width: int) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    img = _resized(src, width)
    fd, tmp = tempfile.mkstemp(prefix=".thumb.", suffix=out.suffix, dir=out.parent)
    os.close(fd)
    try:
        if out.suffix == ".png":
            img.save(tmp, "PNG", optimize=False)
        else:
            img.save(tmp, "JPEG", quality=JPEG_QUALITY)
        replace_file(tmp, out)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
