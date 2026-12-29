"""Benchmark remote plugin wire v1 (JSON + base64) vs wire v2 (multipart + streamed download).

compares v1 and v2 over real loopback HTTP (`uvicorn` on 127.0.0.1 + `RemotePlugin`)
on two synthetic workloads:
  1. A 16-frame 512x320 clip (`motion.fake-crossfade` end-to-end, plus a zero-compute passthrough
     returning the same 16-frame 512x320 clip to isolate wire transfer overhead).
  2. A 1080x1920 PNG still (zero-compute passthrough to isolate wire transfer overhead).

No AI models or GPU are used. Both server and client run in this Python process over loopback TCP,
so `tracemalloc` peak memory reflects both sides combined.

Usage (from core/):
  .venv/Scripts/python.exe tools/bench_remote_wire.py --runs 7
"""

from __future__ import annotations

import argparse
import datetime
import platform
import random
import shutil
import socket
import statistics
import tempfile
import threading
import time
import tracemalloc
from pathlib import Path
from typing import Any

import uvicorn
from PIL import Image, ImageDraw
from pydantic import BaseModel

from komadirector import plugins as pl
from komadirector.plugins.runners import Manifest, RemotePlugin
from komadirector.plugins.server import create_plugin_server


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _LiveServer:
    def __init__(self, app: Any, port: int) -> None:
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> _LiveServer:
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started:
            if time.monotonic() >= deadline:
                raise RuntimeError("server did not start")
            time.sleep(0.01)
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.should_exit = True
        self.thread.join(10)


class _EmptySettings(BaseModel):
    pass


class _PassthroughStillPlugin:
    id = "preprocess.bench-still"
    version = "1.0.0"
    role = pl.Role.PREPROCESS
    capabilities: frozenset[str] = frozenset()
    settings_schema = _EmptySettings
    uses_seed = False

    def health(self) -> pl.Health:
        return pl.Health.ok()

    def run(self, job: pl.Job, settings: _EmptySettings, progress: pl.Progress) -> pl.Result:
        assert isinstance(job.input, pl.PreprocessInput)
        out = job.output_dir / "still.png"
        shutil.copyfile(job.input.image, out)
        return pl.Result.success([out])


class _PassthroughClipPlugin:
    id = "motion.bench-clip"
    version = "1.0.0"
    role = pl.Role.MOTION
    capabilities: frozenset[str] = frozenset({"video_out"})
    settings_schema = _EmptySettings
    uses_seed = False

    def __init__(self, clip_path: Path) -> None:
        self._clip_path = clip_path

    def health(self) -> pl.Health:
        return pl.Health.ok()

    def run(self, job: pl.Job, settings: _EmptySettings, progress: pl.Progress) -> pl.Result:
        out = job.output_dir / self._clip_path.name
        shutil.copyfile(self._clip_path, out)
        return pl.Result.success([out])


def _make_textured_image(width: int, height: int, seed: int) -> Image.Image:
    """Create a deterministic textured RGB image so PNG/GIF compression stays realistic."""
    rng = random.Random(seed)
    # Generate a coarse noise tile and draw crisp shapes over it so generation is fast on CPU.
    tile_w, tile_h = 128, 128
    noise = bytes(rng.getrandbits(8) for _ in range(tile_w * tile_h * 3))
    tile = Image.frombytes("RGB", (tile_w, tile_h), noise)
    img = Image.new("RGB", (width, height))
    for y in range(0, height, tile_h):
        for x in range(0, width, tile_w):
            img.paste(tile, (x, y))
    draw = ImageDraw.Draw(img)
    draw.rectangle(
        (width // 8, height // 8, width * 7 // 8, height * 7 // 8), outline=(255, 255, 255), width=6
    )
    draw.ellipse(
        (width // 4, height // 4, width * 3 // 4, height * 3 // 4),
        fill=(40 + (seed * 53) % 160, 90, 200 - (seed * 41) % 140),
    )
    return img


def _run_case(
    plugin: pl.Plugin,
    job_input: pl.JobInput,
    wire_version: str,
    runs: int,
    tmp_path: Path,
) -> tuple[list[float], float, int]:
    port = _free_port()
    app = create_plugin_server(plugin, token="bench-token", wire_versions=(wire_version,))
    import os

    os.environ["KOMADIRECTOR_BENCH_TOKEN"] = "bench-token"
    manifest = Manifest(
        id=plugin.id,
        runner="remote",
        url=f"http://127.0.0.1:{port}",
        tokenEnv="KOMADIRECTOR_BENCH_TOKEN",
        pollSec=0.005,
        timeoutSec=60,
    )
    remote = RemotePlugin(manifest)
    times_ms: list[float] = []
    peak_mib = 0.0
    out_bytes = 0
    with _LiveServer(app, port):
        remote.describe()
        assert remote.wire_version == wire_version
        settings = remote.check_settings({})
        # Warmup
        warm_dir = tmp_path / f"warm_{wire_version}"
        warm_dir.mkdir(parents=True, exist_ok=True)
        warm_res = remote.run(
            pl.Job(id="warm", input=job_input, output_dir=warm_dir), settings, pl.Progress()
        )
        assert warm_res.ok and warm_res.outputs
        out_bytes = sum(p.stat().st_size for p in warm_res.outputs)
        shutil.rmtree(warm_dir, ignore_errors=True)

        tracemalloc.start()
        try:
            for i in range(runs):
                out_dir = tmp_path / f"run_{wire_version}_{i}"
                out_dir.mkdir(parents=True, exist_ok=True)
                tracemalloc.reset_peak()
                t0 = time.perf_counter()
                res = remote.run(
                    pl.Job(id=f"r{i}", input=job_input, output_dir=out_dir),
                    settings,
                    pl.Progress(),
                )
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                _, peak = tracemalloc.get_traced_memory()
                assert res.ok and res.outputs
                times_ms.append(elapsed_ms)
                peak_mib = max(peak_mib, peak / (1024 * 1024))
                shutil.rmtree(out_dir, ignore_errors=True)
        finally:
            tracemalloc.stop()
            remote.close()
    return times_ms, peak_mib, out_bytes


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=7)
    args = ap.parse_args()

    from komadirector_fake.motion import FakeCrossfade

    with tempfile.TemporaryDirectory(prefix="komadirector-wire-bench-") as tmp:
        tmp_path = Path(tmp)

        # 1. Build 512x320 cuts and a 16-frame 512x320 clip via FakeCrossfade
        cut_a = tmp_path / "cut_a_512x320.png"
        cut_b = tmp_path / "cut_b_512x320.png"
        _make_textured_image(512, 320, seed=1).save(cut_a)
        _make_textured_image(512, 320, seed=2).save(cut_b)
        motion_input = pl.MotionInput(cut_a=cut_a, cut_b=cut_b, duration_frames=16, fps=16)

        pre_out = tmp_path / "prerender"
        pre_out.mkdir()
        crossfade = FakeCrossfade()
        pre_res = crossfade.run(
            pl.Job(id="pre", input=motion_input, output_dir=pre_out),
            crossfade.settings_schema(),
            pl.Progress(),
        )
        assert pre_res.ok and pre_res.outputs
        clip_path = pre_res.outputs[0]

        # 2. Build 1080x1920 still PNG
        still_path = tmp_path / "still_1080x1920.png"
        _make_textured_image(1080, 1920, seed=3).save(still_path)
        still_input = pl.PreprocessInput(image=still_path)

        cases: list[tuple[str, pl.Plugin, pl.JobInput, int]] = [
            (
                "16-frame 512x320 clip (passthrough)",
                _PassthroughClipPlugin(clip_path),
                motion_input,
                cut_a.stat().st_size + cut_b.stat().st_size,
            ),
            (
                "16-frame 512x320 clip (motion.fake-crossfade)",
                crossfade,
                motion_input,
                cut_a.stat().st_size + cut_b.stat().st_size,
            ),
            (
                "1080x1920 still PNG (passthrough)",
                _PassthroughStillPlugin(),
                still_input,
                still_path.stat().st_size,
            ),
        ]

        today = datetime.date.today().isoformat()
        print(f"date: {today}")
        print(f"host: {platform.platform()} | {platform.processor()} | Python {platform.python_version()}")
        print(f"runs: {args.runs} per version (after 1 warmup), pollSec=0.005, loopback 127.0.0.1")
        print()
        print("| Workload | Input | Output | Wire | Median (ms) | Min-Max (ms) | Peak tracemalloc (MiB) |")
        print("|---|---:|---:|---|---:|---:|---:|")
        for label, plugin, job_input, in_bytes in cases:
            for ver in ("1", "2"):
                times_ms, peak_mib, out_bytes = _run_case(plugin, job_input, ver, args.runs, tmp_path)
                med = statistics.median(times_ms)
                print(
                    f"| {label} | {in_bytes / 1024:.0f} KiB | {out_bytes / 1024:.0f} KiB "
                    f"| v{ver} | {med:.1f} | {min(times_ms):.1f}-{max(times_ms):.1f} | {peak_mib:.2f} |"
                )


if __name__ == "__main__":
    main()
