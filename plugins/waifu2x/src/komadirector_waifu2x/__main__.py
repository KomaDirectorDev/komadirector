"""Accept the waifu2x-ncnn-vulkan licence and download the pinned release.

    python -m komadirector_waifu2x status
    python -m komadirector_waifu2x download [--accept-license]

Run it with the plugin environment's Python (the command `upscale.waifu2x-cunet` reports in its health).
`download` shows the licence and asks before downloading; `--accept-license` accepts it without asking.
The acceptance is stored per user, next to the downloaded files, never in a project.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from . import runtime

DESCRIPTION = "Accept the waifu2x-ncnn-vulkan licence and download the pinned release."


def main(argv: Sequence[str] | None = None, ask: Callable[[str], str] = input) -> int:
    """Show whether the runtime is there, or download it once the licence is accepted (`ask`)."""
    parser = argparse.ArgumentParser(prog="python -m komadirector_waifu2x", description=DESCRIPTION)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="say whether the runtime is downloaded")
    dl = sub.add_parser("download", help="show the licence, then download and check the pinned release")
    dl.add_argument("--accept-license", action="store_true", help="accept the licence shown without asking")
    dl.add_argument("--dir", type=Path, help=argparse.SUPPRESS)  # tests: another root than the config dir
    args = parser.parse_args(argv)
    root: Path | None = getattr(args, "dir", None)

    archive = runtime.current_archive()
    found = runtime.find_installed(archive, root)
    if args.command == "status":
        if isinstance(found, str):
            print(found)
            return 1
        print(f"{runtime.NAME} {runtime.RELEASE} is ready in {found.folder}")
        return 0

    if archive is None:
        assert isinstance(found, str)
        print(found, file=sys.stderr)
        return 2
    if not isinstance(found, str):
        print(f"{runtime.NAME} {runtime.RELEASE} is already downloaded in {found.folder}")
        return 0
    print(
        f"{runtime.NAME} {runtime.RELEASE} (upscale.waifu2x-cunet) is licensed under {runtime.LICENCE_NAME}:"
    )
    print(f"{runtime.LICENCE_URL}\n")
    print(runtime.LICENCE_TEXT)
    print("The CUNet model weights have no licence of their own; the repository licence above covers them.")
    print(f"Download: {archive.url} ({archive.size / 1e6:.1f} MB, SHA-256 {archive.sha256}).")
    print(f"Only the executable, LICENSE and {runtime.MODEL} are kept, in {runtime.runtime_dir(root)}.\n")
    if not args.accept_license:
        try:
            answer = ask("Accept the licence and download? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("Not downloaded.")
            return 1

    def report(done: int, total: int) -> None:
        print(f"\r{done / 1e6:5.1f} / {total / 1e6:.1f} MB", end="", flush=True)

    try:
        installed = runtime.download(archive, root, report=report)
    except (OSError, runtime.DownloadError) as e:
        print(f"\nDownload failed: {e}", file=sys.stderr)
        return 1
    print(f"\nReady: {installed.folder}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
