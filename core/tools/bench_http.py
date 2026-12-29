"""Measure image latency through the real HTTP server (python -m komadirector serve).

Starts the server, imports N images, warms the cache, then times GET requests from a keep-alive
HTTP client in this process. This adds HTTP overhead to tools/bench_images.py; it is not the same
as the Phase 0 numbers, which were measured inside the browser.

Usage (from core/):
  uv run python tools/bench_http.py <path-to-images> --count 40
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

TOKEN = "bench-token"


def p(ms: list[float], q: float) -> float:
    ms = sorted(ms)
    return ms[min(len(ms) - 1, round(q * (len(ms) - 1)))]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("folder", type=Path)
    ap.add_argument("--count", type=int, default=40)
    args = ap.parse_args()
    files = sorted(str(f.resolve()) for f in args.folder.iterdir() if f.suffix.lower() in (".jpg", ".png"))
    files = files[: args.count]
    env = {**os.environ, "KOMADIRECTOR_TOKEN": TOKEN}
    proc = subprocess.Popen(
        [sys.executable, "-m", "komadirector", "serve"], stdout=subprocess.PIPE, text=True, env=env
    )
    try:
        assert proc.stdout is not None
        port = json.loads(proc.stdout.readline())["port"]
        auth = {"Authorization": f"Bearer {TOKEN}"}
        with (
            httpx.Client(base_url=f"http://127.0.0.1:{port}", headers=auth, timeout=60) as c,
            tempfile.TemporaryDirectory() as tmp,
        ):
            # Strict W: every change names the project opening it was made for.
            c.headers["X-Project-Opening"] = "none"
            created = c.post("/project/create", json={"folder": str(Path(tmp) / "p")}).raise_for_status()
            c.headers["X-Project-Opening"] = created.json()["opening"]
            ids = [
                x["id"]
                for x in c.post("/cuts/import", json={"files": files}).raise_for_status().json()["cuts"]
            ]
            for w in (256, 0):
                for i in ids:  # warm: cache and fingerprints
                    c.get(f"/img/cut/{i}", params={"w": w}).raise_for_status()
            for w, label in ((256, "warm thumbnail w=256"), (0, "original (2-3.5 MB)")):
                ms, size = [], 0
                for _ in range(3):
                    for i in ids:
                        t = time.perf_counter()
                        r = c.get(f"/img/cut/{i}", params={"w": w})
                        ms.append((time.perf_counter() - t) * 1000)
                        size = len(r.content)
                print(
                    f"{label:<24} n={len(ms)} p50={statistics.median(ms):6.1f} ms  p95={p(ms, 0.95):6.1f} ms"
                    f"  (last body {size / 1e3:.0f} kB)"
                )
            ms = []
            for i in ids:
                etag = c.get(f"/img/cut/{i}", params={"w": 256}).headers["etag"]
                t = time.perf_counter()
                c.get(f"/img/cut/{i}", params={"w": 256}, headers={"If-None-Match": etag})
                ms.append((time.perf_counter() - t) * 1000)
            p50 = statistics.median(ms)
            print(f"{'304 revalidation':<24} n={len(ms)} p50={p50:6.1f} ms  p95={p(ms, 0.95):6.1f} ms")
    finally:
        proc.terminate()
        proc.wait(timeout=10)


if __name__ == "__main__":
    main()
