"""Measure ImageService latency on real pages (service level, no HTTP).

Imports N images into a temporary project, then times:
  cold   first request per tier (decode + resize + write cache)
  warm   repeated request (fingerprint check + cache lookup)
  orig   original passthrough lookup

Usage (from core/):
  uv run python tools/bench_images.py <path-to-images> --count 40
"""

from __future__ import annotations

import argparse
import statistics
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from komadirector import images
from komadirector import project as pj
from komadirector.project import cuts


def timed(fn: Callable[[], object]) -> float:
    t = time.perf_counter()
    fn()
    return (time.perf_counter() - t) * 1000


def summary(label: str, ms: list[float]) -> str:
    ms = sorted(ms)
    p95 = ms[min(len(ms) - 1, round(0.95 * (len(ms) - 1)))]
    p50 = statistics.median(ms)
    return f"{label:<28} n={len(ms):<4} p50={p50:7.1f} ms  p95={p95:7.1f} ms  max={ms[-1]:7.1f} ms"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("folder", type=Path)
    ap.add_argument("--count", type=int, default=40)
    args = ap.parse_args()
    files = sorted(p for p in args.folder.iterdir() if p.suffix.lower() in cuts.SUPPORTED_SUFFIXES)[
        : args.count
    ]
    with tempfile.TemporaryDirectory() as tmp:
        op = pj.create(Path(tmp) / "bench")
        new = cuts.import_files(op, files)
        ids = [c.id for c in new]
        svc = images.ImageService(op)
        sizes = {svc.get_cut(i).path.stat().st_size for i in ids[:1]}
        print(f"{len(ids)} images from {args.folder} (first file {next(iter(sizes)) / 1e6:.1f} MB)")
        print(summary("orig (first: hashes file)", [timed(lambda i=i: svc.get_cut(i)) for i in ids[1:]]))
        print(summary("orig (warm)", [timed(lambda i=i: svc.get_cut(i)) for i in ids]))
        for tier in (256, 1024):
            print(summary(f"cold w={tier}", [timed(lambda i=i, t=tier: svc.get_cut(i, t)) for i in ids]))
            print(summary(f"warm w={tier}", [timed(lambda i=i, t=tier: svc.get_cut(i, t)) for i in ids]))
        # 4 parallel requests, cold, tier 512 (the list's typical size)
        t0 = time.perf_counter()
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda i: svc.get_cut(i, 512), ids))
        total = (time.perf_counter() - t0) * 1000
        per = total / len(ids)
        print(f"{'cold w=512, 4 threads':<28} {len(ids)} images in {total:.0f} ms ({per:.1f} ms/image)")


if __name__ == "__main__":
    main()
