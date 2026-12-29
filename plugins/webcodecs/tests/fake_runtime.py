"""Stands in for the Electron runtime in tests: speaks the same JSON-lines protocol.

The behaviour comes from the first timeline item's `motion` (`ok` for a clip, which has none): `ok`,
`slow` (stops when the cancel file appears), `fail` (reports an error), `crash` (exits without a
word), `silent-success` (says done, writes nothing), `stall` (starts, then goes quiet), `short`
(reports one frame too few).
`--probe` reports both encoders. The output file holds the names of the environment variables the
runtime got, and `--profile` gets a file, as Chromium would write there.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path


def emit(event: dict[str, object]) -> None:
    print(json.dumps(event), flush=True)


def main() -> None:
    if "--profile" in sys.argv:
        profile = Path(sys.argv[sys.argv.index("--profile") + 1])
        profile.mkdir(parents=True, exist_ok=True)
        (profile / "Local State").write_text("{}", encoding="utf-8")
    if "--probe" in sys.argv:
        emit(
            {
                "event": "probe",
                "electronVersion": "0.0.0",
                "chromeVersion": "0",
                "mediabunnyVersion": "1.66.5",
                "encoders": {"avc": True, "vp9": True},
            }
        )
        return
    request = json.loads(Path(sys.argv[sys.argv.index("--request") + 1]).read_text(encoding="utf-8"))
    items = json.loads(Path(request["timeline"]).read_text(encoding="utf-8"))["items"]
    mode = items[0].get("motion", "ok")
    frames = sum(item["duration_frames"] for item in items)
    emit({"event": "started", "electronVersion": "0.0.0", "chromeVersion": "0", "frames": frames})
    print("[1234:ERROR:gpu_init.cc] Chromium noise on stdout", flush=True)
    if mode == "crash":
        print("something broke", file=sys.stderr, flush=True)
        sys.exit(3)
    if mode == "fail":
        emit({"event": "error", "message": "cannot read timeline image 1: nope"})
        sys.exit(1)
    if mode == "stall":
        time.sleep(30)
        sys.exit(1)
    if mode == "slow":
        cancel_file = Path(request["cancelFile"])
        for frame in range(1, 10_000):
            time.sleep(0.01)
            if cancel_file.exists():
                emit({"event": "cancelled"})
                sys.exit(2)
            emit({"event": "progress", "frame": frame, "frames": frames})
        sys.exit(1)
    for frame in range(1, frames + 1):
        emit({"event": "progress", "frame": frame, "frames": frames})
    if mode != "silent-success":
        Path(request["output"]).write_text(json.dumps(sorted(os.environ)), encoding="utf-8")
    emit(
        {
            "event": "done",
            "output": request["output"],
            "bytes": 5,
            "encoder": "webcodecs",
            "codec": "avc1.640028" if request["codec"] == "avc" else "vp09.00.10.08",
            "container": "mp4" if request["codec"] == "avc" else "webm",
            "hardwareAcceleration": request["hardwareAcceleration"],
            "colorSpace": "bt709-limited",
            "electronVersion": "0.0.0",
            "chromeVersion": "0",
            "mediabunnyVersion": "1.66.5",
            "frames": frames - 1 if mode == "short" else frames,
            "width": request["width"],
            "height": request["height"],
            "fps": request["fps"],
            "request": request,
        }
    )
    time.sleep(0.05)


if __name__ == "__main__":
    main()
