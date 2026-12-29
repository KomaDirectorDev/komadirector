"""Measure seed reproducibility of ``generate.gemini``.

Runs the plugin ``runs`` times (5 by default) with the same inputs, settings and seed, one candidate
per run, and counts how many output files are byte-identical. It also compares decoded pixels, so a
difference only in PNG encoding is told apart from a different picture.

Usage (needs a real API key; every run is a paid request)::

    GEMINI_API_KEY=... uv run python -m komadirector_gemini.reproducibility --out result.json

Without ``--cut-a``/``--cut-b`` it draws two simple self-made cuts, so no third-party material is
sent. Update ``SEED_REPRODUCIBILITY`` in ``generate.py`` to match once a measurement exists.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from komadirector.plugins import GenerateInput, Job, Progress
from PIL import Image, ImageDraw
from pydantic import BaseModel

from .generate import GeminiGenerate, GeminiGenerateSettings

DEFAULT_RUNS = 5
DEFAULT_SEED = 12345
METHOD = (
    "Same cut A, cut B, prompt, settings and seed for every run; one candidate per run "
    "(GenerateInput.count = 1) through GeminiGenerate.run; SHA-256 of each saved output file "
    "(file) and of its decoded RGB pixels (pixels); identical = size of the largest group of equal hashes."
)


class RunOutcome(BaseModel):
    index: int
    ok: bool
    error: str | None = None
    file_sha256: str | None = None
    pixel_sha256: str | None = None
    size: tuple[int, int] | None = None
    model_versions: list[str] = []
    elapsed_sec: float


class Measurement(BaseModel):
    measured_at: datetime
    method: str
    plugin_version: str
    model: str
    settings: dict[str, Any]
    seed: int
    prompt: str
    runs: int
    succeeded: int
    identical_files: int
    """Largest number of succeeded runs whose output files are byte-identical."""
    identical_pixels: int
    """Largest number of succeeded runs whose decoded pixels are identical."""
    distinct_files: int
    outcomes: list[RunOutcome]
    python: str

    @property
    def verdict(self) -> str:
        if self.succeeded < self.runs:
            return "incomplete"
        return "byte-identical" if self.identical_files == self.runs else "not-byte-identical"


def draw_sample_cuts(folder: Path) -> tuple[Path, Path]:
    """Two simple self-made cuts (a figure moving left to right) for the measurement."""
    folder.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for name, x in (("cut_a.png", 60), ("cut_b.png", 260)):
        img = Image.new("RGB", (384, 256), (245, 242, 235))
        draw = ImageDraw.Draw(img)
        draw.rectangle((0, 200, 384, 256), fill=(120, 160, 110))
        draw.ellipse((x, 70, x + 50, 120), fill=(240, 200, 170), outline=(30, 30, 30), width=3)
        draw.rectangle((x + 10, 120, x + 40, 190), fill=(60, 90, 170), outline=(30, 30, 30), width=3)
        path = folder / name
        img.save(path, format="PNG")
        paths.append(path)
    return paths[0], paths[1]


def _largest_group(values: Sequence[str]) -> int:
    return max(Counter(values).values(), default=0)


def measure(
    cut_a: Path,
    cut_b: Path,
    *,
    work_dir: Path,
    runs: int = DEFAULT_RUNS,
    seed: int = DEFAULT_SEED,
    prompt: str = "the figure walks from left to right",
    settings: GeminiGenerateSettings | None = None,
    plugin: GeminiGenerate | None = None,
) -> Measurement:
    """Run ``generate.gemini`` ``runs`` times with identical inputs and seed and compare outputs."""
    plugin = plugin or GeminiGenerate()
    settings = settings or GeminiGenerateSettings()
    outcomes: list[RunOutcome] = []
    for index in range(runs):
        out_dir = work_dir / f"run_{index + 1:02d}"
        out_dir.mkdir(parents=True, exist_ok=False)
        job = Job(
            id=f"seed-repro-{index + 1}",
            input=GenerateInput(cut_a=cut_a, cut_b=cut_b, prompt=prompt, count=1),
            output_dir=out_dir,
            seed=seed,
        )
        started = time.perf_counter()
        result = plugin.run(job, settings, Progress())
        elapsed = time.perf_counter() - started
        versions = result.data.get("model_versions")
        model_versions = [str(v) for v in versions] if isinstance(versions, list) else []
        if not result.ok or not result.outputs:
            outcomes.append(RunOutcome(index=index + 1, ok=False, error=result.error, elapsed_sec=elapsed))
            continue
        out = result.outputs[0]
        with Image.open(out) as img:
            rgb = img.convert("RGB")
            pixel_hash = hashlib.sha256(rgb.tobytes()).hexdigest()
            size = rgb.size
        outcomes.append(
            RunOutcome(
                index=index + 1,
                ok=True,
                file_sha256=hashlib.sha256(out.read_bytes()).hexdigest(),
                pixel_sha256=pixel_hash,
                size=size,
                model_versions=model_versions,
                elapsed_sec=elapsed,
            )
        )
    ok = [o for o in outcomes if o.ok]
    file_hashes = [o.file_sha256 for o in ok if o.file_sha256]
    pixel_hashes = [o.pixel_sha256 for o in ok if o.pixel_sha256]
    return Measurement(
        measured_at=datetime.now(UTC),
        method=METHOD,
        plugin_version=plugin.version,
        model=settings.model,
        settings=settings.model_dump(mode="json"),
        seed=seed,
        prompt=prompt,
        runs=runs,
        succeeded=len(ok),
        identical_files=_largest_group(file_hashes),
        identical_pixels=_largest_group(pixel_hashes),
        distinct_files=len(set(file_hashes)),
        outcomes=outcomes,
        python=platform.python_version(),
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Run the measurement from the command line and write its result."""
    parser = argparse.ArgumentParser(
        prog="python -m komadirector_gemini.reproducibility",
        description="Measure byte-identical output of generate.gemini for the same inputs and seed.",
    )
    parser.add_argument("--cut-a", type=Path, help="first cut (default: a drawn self-made sample)")
    parser.add_argument("--cut-b", type=Path, help="second cut (default: a drawn self-made sample)")
    parser.add_argument("--runs", type=int, default=DEFAULT_RUNS)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--model", default=GeminiGenerateSettings().model)
    parser.add_argument("--api-key-env", default="GEMINI_API_KEY")
    parser.add_argument("--work-dir", type=Path, help="where outputs are kept (default: a temporary folder)")
    parser.add_argument("--out", type=Path, help="write the measurement as JSON to this file")
    args = parser.parse_args(argv)

    if (args.cut_a is None) != (args.cut_b is None):
        parser.error("give both --cut-a and --cut-b, or neither")
    if args.runs < 2:
        parser.error("--runs must be at least 2")
    settings = GeminiGenerateSettings(model=args.model, api_key_env=args.api_key_env)
    if not os.environ.get(settings.api_key_env, "").strip():
        print(f"environment variable {settings.api_key_env} is not set; nothing measured", file=sys.stderr)
        return 2

    with tempfile.TemporaryDirectory(prefix="gemini-seed-") as tmp:
        work = args.work_dir or Path(tmp)
        if args.cut_a is None:
            cut_a, cut_b = draw_sample_cuts(work / "inputs")
        else:
            cut_a, cut_b = args.cut_a, args.cut_b
        result = measure(
            cut_a, cut_b, work_dir=work / "outputs", runs=args.runs, seed=args.seed, settings=settings
        )

    payload = result.model_dump(mode="json") | {"verdict": result.verdict}
    text = json.dumps(payload, indent=2, ensure_ascii=False)
    if args.out is not None:
        args.out.write_text(text + "\n", encoding="utf-8")
    print(text)
    print(
        f"\n{result.succeeded}/{result.runs} runs succeeded; {result.identical_files} byte-identical files, "
        f"{result.identical_pixels} identical pictures, {result.distinct_files} distinct files "
        f"-> {result.verdict}"
    )
    return 0 if result.succeeded == result.runs else 1


if __name__ == "__main__":
    raise SystemExit(main())
