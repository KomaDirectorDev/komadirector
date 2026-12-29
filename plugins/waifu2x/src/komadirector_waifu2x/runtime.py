"""The waifu2x-ncnn-vulkan runtime: the pinned official release, its licence, download and checks.

Standard library only, so `python -m komadirector_waifu2x download` runs in the plugin's environment
without the core. Nothing here is bundled with the app: the user accepts the licence and downloads the
official release archive once; only the executable, `LICENSE` and the `models-cunet` folder are kept
(plus `vcomp140.dll` on Windows, the OpenMP runtime the executable loads), in the user config folder.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import sys
import tempfile
import urllib.request
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Protocol, cast

NAME = "waifu2x-ncnn-vulkan"
RELEASE = "20250915"
MODEL = "models-cunet"
REPOSITORY = "https://github.com/nihui/waifu2x-ncnn-vulkan"
LICENCE_NAME = "MIT"
LICENCE_HOLDER = "Copyright (c) 2019 nihui"
LICENCE_URL = f"{REPOSITORY}/blob/{RELEASE}/LICENSE"
ACCEPTED_FILE = "accepted.json"
CONFIG_ENV = "KOMADIRECTOR_CONFIG_DIR"
"""The core's per-user config folder override (`komadirector.settings.CONFIG_ENV`); plugins cannot import
the core's settings module, so the lookup below repeats `komadirector.settings.config_dir()`."""

LICENCE_TEXT = """The MIT License (MIT)

Copyright (c) 2019 nihui

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""
"""The LICENSE file of the pinned release (the same text in all three archives). The CUNet weights in
`models-cunet` have no licence of their own; the repository licence covers them."""


@dataclass(frozen=True)
class Archive:
    """One official release archive, pinned by name, size and SHA-256."""

    platform: str
    name: str
    size: int
    sha256: str
    executable: str
    extra: tuple[str, ...] = ()
    """Files next to the executable that it needs to start."""

    @property
    def url(self) -> str:
        return f"{REPOSITORY}/releases/download/{RELEASE}/{self.name}"

    @property
    def folder(self) -> str:
        """The archive's top folder."""
        return self.name.removesuffix(".zip")


# SHA-256 digests from the upstream GitHub release assets.
ARCHIVES: dict[str, Archive] = {
    "windows": Archive(
        "windows",
        f"{NAME}-{RELEASE}-windows.zip",
        35_497_352,
        "7425be94b94e4c8f37a1e433ac0e0100c43790e2c37418f4b65d8235adfbdc87",
        f"{NAME}.exe",
        ("vcomp140.dll",),
    ),
    "linux": Archive(
        "linux",
        f"{NAME}-{RELEASE}-linux.zip",
        36_658_685,
        "848e0fba55657d34da90b775b8139e9806dc754798b029f95e106ba8850a731f",
        NAME,
    ),
    "macos": Archive(
        "macos",
        f"{NAME}-{RELEASE}-macos.zip",
        41_706_129,
        "a5b58b239eb3aa030db5464f6759637fe412d8c07891a4346ea57f708b514d42",
        NAME,
    ),
}


def current_archive(system: str | None = None, machine: str | None = None) -> Archive | None:
    """The archive for this machine: Windows and Linux x86-64, macOS (universal); None elsewhere."""
    system = system or sys.platform
    machine = (machine or platform.machine()).lower()
    x64 = machine in ("amd64", "x86_64", "x64")
    if system == "win32":
        return ARCHIVES["windows"] if x64 else None
    if system == "darwin":
        return ARCHIVES["macos"]
    if system.startswith("linux"):
        return ARCHIVES["linux"] if x64 else None
    return None


def config_dir() -> Path:
    """The per-user config folder: KOMADIRECTOR_CONFIG_DIR, else the OS convention (as the core)."""
    override = os.environ.get(CONFIG_ENV)
    if override:
        return Path(override)
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "komadirector"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "komadirector"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "komadirector"


def runtime_dir(root: Path | None = None) -> Path:
    """Where the accepted release lives: `<config dir>/plugin-data/waifu2x/<release>/`."""
    return (root or config_dir() / "plugin-data" / "waifu2x") / RELEASE


def download_command() -> str:
    """The exact command that accepts the licence and downloads, for this plugin environment."""
    python = sys.executable
    if " " in python:
        python = f'"{python}"'
    return f"{python} -m komadirector_waifu2x download"


def not_downloaded_message(archive: Archive, root: Path | None = None) -> str:
    return (
        f"{NAME} {RELEASE} is not downloaded yet. Licence: {LICENCE_NAME}, {LICENCE_HOLDER} "
        f"({LICENCE_URL}); the CUNet model is covered by the same licence. "
        f"Download: {archive.url} ({archive.size / 1e6:.1f} MB, SHA-256 checked); only the executable, "
        f"LICENSE and {MODEL} are kept in {runtime_dir(root)}. "
        f"To read and accept the licence and download, run: {download_command()}"
    )


@dataclass(frozen=True)
class Installed:
    """An accepted and downloaded release."""

    folder: Path
    archive: Archive

    @property
    def executable(self) -> Path:
        return self.folder / self.archive.executable

    @property
    def models(self) -> Path:
        return self.folder / MODEL


def find_installed(archive: Archive | None = None, root: Path | None = None) -> Installed | str:
    """The installed runtime, or why there is none (with the licence and the command to run)."""
    archive = archive or current_archive()
    if archive is None:
        return (
            f"{NAME} {RELEASE} has no official build for this platform "
            f"({sys.platform} {platform.machine()}); the renderer scales the clip instead."
        )
    folder = runtime_dir(root)
    try:
        accepted = json.loads((folder / ACCEPTED_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return not_downloaded_message(archive, root)
    if (
        not isinstance(accepted, dict)
        or accepted.get("release") != RELEASE
        or accepted.get("archive") != archive.name
        or accepted.get("sha256") != archive.sha256
    ):
        return not_downloaded_message(archive, root)
    installed = Installed(folder, archive)
    needed = [installed.executable, folder / "LICENSE", *(folder / name for name in archive.extra)]
    if not all(p.is_file() for p in needed) or not installed.models.is_dir():
        return not_downloaded_message(archive, root)
    return installed


class DownloadError(RuntimeError):
    pass


class Response(Protocol):
    """What `download` reads from: an HTTP response (or a test's stand-in)."""

    def read(self, size: int = -1, /) -> bytes: ...
    def __enter__(self) -> Response: ...
    def __exit__(
        self, kind: type[BaseException] | None, error: BaseException | None, tb: TracebackType | None, /
    ) -> object: ...


Fetch = Callable[[str], Response]


def _open(url: str) -> Response:
    if not url.startswith("https://"):
        raise DownloadError(f"refusing a non-HTTPS URL: {url}")
    request = urllib.request.Request(url, headers={"User-Agent": "komadirector-waifu2x"})
    return cast(Response, urllib.request.urlopen(request, timeout=60))


def download(
    archive: Archive,
    root: Path | None = None,
    *,
    fetch: Fetch = _open,
    report: Callable[[int, int], None] | None = None,
) -> Installed:
    """Download the pinned archive, check its size and SHA-256, keep only what the plugin runs, and record
    the acceptance. Call only after the user accepted the licence. Nothing is kept when a check fails."""
    target = runtime_dir(root)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".download-", dir=target.parent) as tmp:
        zip_path = Path(tmp) / archive.name
        digest = hashlib.sha256()
        received = 0
        with fetch(archive.url) as response, zip_path.open("wb") as out:
            while chunk := response.read(1 << 20):
                received += len(chunk)
                if received > archive.size:
                    raise DownloadError(f"{archive.name} is larger than the pinned {archive.size} bytes")
                digest.update(chunk)
                out.write(chunk)
                if report:
                    report(received, archive.size)
        if received != archive.size:
            raise DownloadError(f"{archive.name}: got {received} bytes, expected {archive.size}")
        if digest.hexdigest() != archive.sha256:
            raise DownloadError(
                f"{archive.name}: SHA-256 {digest.hexdigest()} does not match the pinned {archive.sha256}"
            )
        staging = Path(tmp) / RELEASE
        _extract(zip_path, archive, staging)
        accepted = {
            "name": NAME,
            "release": RELEASE,
            "archive": archive.name,
            "url": archive.url,
            "sha256": archive.sha256,
            "licence": LICENCE_NAME,
            "licenceUrl": LICENCE_URL,
            "acceptedAt": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        (staging / ACCEPTED_FILE).write_text(json.dumps(accepted, indent=2) + "\n", encoding="utf-8")
        if target.exists():
            shutil.rmtree(target)
        staging.replace(target)
    installed = find_installed(archive, root)
    if isinstance(installed, str):
        raise DownloadError(installed)
    return installed


def _extract(zip_path: Path, archive: Archive, staging: Path) -> None:
    """Extract the executable, LICENSE, the extra files and the model folder; nothing else."""
    keep_files = {f"{archive.folder}/{name}" for name in (archive.executable, "LICENSE", *archive.extra)}
    model_prefix = f"{archive.folder}/{MODEL}/"
    staging.mkdir()
    found: set[str] = set()
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            name = info.filename
            if info.is_dir():
                continue
            if name in keep_files:
                relative = name.removeprefix(f"{archive.folder}/")
            elif name.startswith(model_prefix) and "/" not in name.removeprefix(model_prefix):
                relative = f"{MODEL}/{name.removeprefix(model_prefix)}"
            else:
                continue
            if ".." in relative.split("/") or relative.startswith("/"):
                raise DownloadError(f"unexpected path in the archive: {name}")
            dest = staging / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, dest.open("wb") as out:
                shutil.copyfileobj(src, out)
            found.add(name)
    missing = keep_files - found
    if missing or not (staging / MODEL).is_dir():
        raise DownloadError(f"{archive.name} lacks {sorted(missing) or [MODEL]}")
    exe = staging / archive.executable
    exe.chmod(exe.stat().st_mode | 0o111)
