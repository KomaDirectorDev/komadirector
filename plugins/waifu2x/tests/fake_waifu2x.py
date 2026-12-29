"""Stands in for waifu2x-ncnn-vulkan in tests: same command line, no GPU, no download.

Lists Vulkan devices on stderr as ncnn does and enlarges each PNG `-s` times (nearest neighbour). The
behaviour comes from FAKE_WAIFU2X_MODE: `ok` (default; an Intel iGPU and an NVIDIA GPU), `none` (no
Vulkan device: fails like the real one), `cpu` (only a software device, llvmpipe), `nooutput` (says it
could not decode and exits 0, as the real one does), `wrongsize` (writes the input size), `crash`
(exits 3), `slow` (0.3 s per frame). Each call's arguments are appended to FAKE_WAIFU2X_LOG as JSON.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from PIL import Image

GPUS = ("[0 Intel(R) Example Graphics (8GB)]", "[1 NVIDIA GeForce Example 1000]")


def arg(args: list[str], flag: str, default: str) -> str:
    return args[args.index(flag) + 1] if flag in args else default


def main() -> int:
    args = sys.argv[1:]
    mode = os.environ.get("FAKE_WAIFU2X_MODE", "ok")
    if log := os.environ.get("FAKE_WAIFU2X_LOG"):
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps(args) + "\n")
    if mode == "none":
        print("vkEnumeratePhysicalDevices failed -3", file=sys.stderr)
        print("invalid gpu device", file=sys.stderr)
        return 255
    gpus = ("[0 llvmpipe (LLVM 15.0.7, 256 bits)]",) if mode == "cpu" else GPUS
    for gpu in gpus:
        print(f"{gpu}  queueC=1[4]  queueT=2[2]", file=sys.stderr)
    gpu = arg(args, "-g", "0")
    if gpu == "-1" or int(gpu) >= len(gpus):
        print("invalid gpu device", file=sys.stderr)
        return 255
    if mode == "crash":
        print("vkQueueSubmit failed -4", file=sys.stderr)
        return 3
    src, dst = Path(arg(args, "-i", "")), Path(arg(args, "-o", ""))
    scale = int(arg(args, "-s", "2"))
    if not Path(arg(args, "-m", "models-cunet")).is_dir():
        print("fopen models-cunet/scale2.0x_model.param failed", file=sys.stderr)
        return 255
    pairs = [(f, dst / f.name) for f in sorted(src.glob("*.png"))] if src.is_dir() else [(src, dst)]
    for i, o in pairs:
        if mode == "nooutput":
            print(f"decode image {i} failed", file=sys.stderr)
            continue
        if mode == "slow":
            time.sleep(0.3)
        with Image.open(i) as image:
            factor = 1 if mode == "wrongsize" else scale
            image.resize((image.width * factor, image.height * factor), Image.Resampling.NEAREST).save(o)
    return 0


if __name__ == "__main__":
    sys.exit(main())
