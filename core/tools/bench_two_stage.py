"""Measure the preview -> final cycle and the direct-path call latency.

Runs the real core API in this process (Starlette TestClient, so no network) with the fake
generator, which has a real preview setting (`max_side`). It times, per run:
  - submit -> succeeded for a preview and for its final (same seed),
  - the `POST /jobs/{id}/finalize` call itself (what the UI pays instead of an agent round trip),
  - a plain `GET /project` call (the floor for any UI -> core call).
It measures the core path only: no AI engine, no agent. Live engines are measured with
`--plugin` against an installed plugin (needs its credentials or server).

Usage (from core/, with the plugins installed):
  uv run python tools/bench_two_stage.py --side 2048 --count 4 --runs 7
"""

from __future__ import annotations

import argparse
import platform
import statistics
import tempfile
import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from komadirector import plugins as pl
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import CoreState

AUTH = {"Authorization": "Bearer bench"}


def wait(client: TestClient, job_id: str) -> dict[str, Any]:
    while True:
        job: dict[str, Any] = client.get(f"/jobs/{job_id}", headers=AUTH).json()
        if job["state"] in ("succeeded", "failed", "cancelled"):
            return job
        time.sleep(0.002)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--side", type=int, default=2048, help="long side of the synthetic cuts")
    ap.add_argument("--count", type=int, default=4, help="candidates per run")
    ap.add_argument("--runs", type=int, default=7)
    args = ap.parse_args()

    from komadirector_fake.generate import FakeBlend

    registry = pl.PluginRegistry()
    registry.load_builtin([FakeBlend])
    config = ApiConfig(token="bench", allowed_origins=["app://komadirector"], allowed_hosts=["testserver"])
    with (
        TestClient(create_app(config, CoreState(plugins=registry))) as client,
        tempfile.TemporaryDirectory() as tmp,
    ):
        tmp_path = Path(tmp)
        # Strict W: every change names the project opening it was made for.
        client.headers["X-Project-Opening"] = "none"
        created = client.post("/project/create", json={"folder": str(tmp_path / "p")}, headers=AUTH)
        client.headers["X-Project-Opening"] = created.json()["opening"]
        files = []
        for i in (1, 2):
            im = Image.new("RGB", (args.side * 3 // 4, args.side), (40 * i, 80, 200 - 60 * i))
            ImageDraw.Draw(im).ellipse((50, 50, args.side // 3, args.side // 3), fill=(250, 250, 250))
            path = tmp_path / f"in{i}.png"
            im.save(path)
            files.append(str(path))
        client.post("/cuts/import", json={"files": files}, headers=AUTH)

        preview_s, final_s, finalize_call_ms, get_ms = [], [], [], []
        body = {
            "pluginId": "generate.fake-blend",
            "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png", "count": args.count},
            "gap": ["c001", "c002"],
            "stage": "preview",
        }
        for seed in range(args.runs):
            t0 = time.perf_counter()
            job = client.post("/jobs", json={**body, "seed": seed, "useCache": False}, headers=AUTH).json()
            preview = wait(client, job["id"])
            preview_s.append(time.perf_counter() - t0)
            t1 = time.perf_counter()
            fin = client.post(
                f"/jobs/{preview['id']}/finalize", json={"useCache": False}, headers=AUTH
            ).json()
            finalize_call_ms.append((time.perf_counter() - t1) * 1000)
            wait(client, fin["id"])
            final_s.append(time.perf_counter() - t1)
            t2 = time.perf_counter()
            client.get("/project", headers=AUTH)
            get_ms.append((time.perf_counter() - t2) * 1000)

    def med(xs: list[float]) -> float:
        return statistics.median(xs)

    print(f"host: {platform.platform()} · {platform.processor()} · Python {platform.python_version()}")
    print(f"cuts {args.side * 3 // 4}x{args.side}, {args.count} candidates per run, {args.runs} runs, no AI")
    for name, xs in (("preview", preview_s), ("final  ", final_s)):
        print(f"{name}  submit->done  median {med(xs):.3f} s  (min {min(xs):.3f}, max {max(xs):.3f})")
    print(f"finalize call itself   median {med(finalize_call_ms):.1f} ms")
    print(f"GET /project           median {med(get_ms):.1f} ms")


if __name__ == "__main__":
    main()
