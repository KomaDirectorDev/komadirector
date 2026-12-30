"""`upscale.waifu2x-cunet`: enlarges a motion clip with waifu2x CUNet through waifu2x-ncnn-vulkan.

The official executable runs on supported Vulkan GPUs (NVIDIA, AMD, Intel) without PyTorch or CUDA. It is not
bundled: the user accepts its MIT licence and downloads the pinned release once (`runtime.py`,
`python -m komadirector_waifu2x download`). There is no CPU path: without a hardware
Vulkan GPU the plugin is unavailable and the renderer scales the clip itself.
"""

from __future__ import annotations

import re
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from komadirector import logs
from komadirector.plugins import (
    DATA_FPS,
    DATA_FRAMES,
    DATA_HEIGHT,
    DATA_WIDTH,
    Cancelled,
    Health,
    HealthStatus,
    Job,
    ModelLicence,
    Progress,
    Result,
    Role,
    UpscaleInput,
)
from PIL import Image, ImageSequence
from pydantic import BaseModel, ConfigDict, Field

from . import runtime

PLUGIN_ID = "upscale.waifu2x-cunet"
GPU_LINE = re.compile(r"^\[(\d+) (.+?)\]\s")
SOFTWARE_DEVICES = ("llvmpipe", "lavapipe", "swiftshader", "softpipe", "microsoft basic render")
"""Vulkan devices that are the CPU in disguise. They do not count as a GPU: there is no CPU path."""
PROBE_TIMEOUT_SEC = 120.0
NO_GPU = (
    "No Vulkan GPU found: waifu2x-ncnn-vulkan needs one and this plugin has no CPU path. "
    "Without an upscale plugin the renderer scales the clip itself."
)


class Waifu2xSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    noise: Literal[-1, 0, 1, 2, 3] = Field(
        0,
        description=(
            "Denoise level: -1 none, 0 the lightest (keeps screentone; the measured default), 3 the strongest"
        ),
    )
    max_scale: Literal[2, 4] = Field(
        2,
        description=(
            "Largest model factor per side (one x2 pass, or two for x4). The rest of the way to the asked "
            "size is Lanczos"
        ),
    )
    gpu: int | None = Field(
        None,
        ge=0,
        description=(
            "Vulkan device number as health lists it ([0 ...], [1 ...]); empty: the executable's default"
        ),
    )


@dataclass(frozen=True)
class Runtime:
    """How to start the executable: `command` (the executable, or an interpreter and a script in tests)
    and the CUNet model folder. `archive` names the pinned release it came from."""

    command: tuple[str, ...]
    models: Path
    archive: runtime.Archive


@dataclass
class Probe:
    """One check of the executable on a tiny image: its Vulkan devices, and whether it upscaled."""

    gpus: list[str] = field(default_factory=list)
    hardware: list[int] = field(default_factory=list)
    problem: str | None = None


def find_runtime(root: Path | None = None) -> Runtime | str:
    """The downloaded runtime, or why there is none (licence, source and the command to run)."""
    found = runtime.find_installed(root=root)
    if isinstance(found, str):
        return found
    return Runtime((str(found.executable),), found.models, found.archive)


def _no_window() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def parse_gpus(stderr: str) -> tuple[list[str], list[int]]:
    """The devices ncnn lists (`[0 NVIDIA GeForce ...]  queueC=...`), and which of them are real GPUs."""
    names: dict[int, str] = {}
    for line in stderr.splitlines():
        if m := GPU_LINE.match(line.strip()):
            names.setdefault(int(m.group(1)), m.group(2))
    gpus = [f"{n}: {name}" for n, name in sorted(names.items())]
    hardware = [
        n for n, name in sorted(names.items()) if not any(s in name.lower() for s in SOFTWARE_DEVICES)
    ]
    return gpus, hardware


def _tail(stderr: str, lines: int = 3) -> str:
    """The last `lines` stderr lines of the executable, joined, to explain a failed probe or job.

    Each raw line first passes the core's child-line policy (`logs.keep_child_line`, docs/logging.md):
    a continuation line, a line with nested escaped quotes or an overlong one becomes a note before
    anything is stripped or joined, so folded or ambiguous text never reaches the log as a plain
    value. The device lines the probe reads are left out.
    """
    rest: list[str] = []
    for line in stderr.splitlines():
        if GPU_LINE.match(line):
            continue
        logs.keep_child_line(rest, line)
    return "; ".join(rest[-lines:]) or "no message"


def probe(rt: Runtime) -> Probe:
    """Upscale a 16x16 image once: lists the Vulkan devices and proves the executable and model work."""
    with tempfile.TemporaryDirectory(prefix="waifu2x-probe-") as tmp:
        src, dst = Path(tmp) / "in.png", Path(tmp) / "out.png"
        Image.new("RGB", (16, 16), (255, 255, 255)).save(src)
        try:
            done = subprocess.run(
                [*rt.command, "-i", str(src), "-o", str(dst), "-s", "2", "-n", "0", "-m", str(rt.models)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=PROBE_TIMEOUT_SEC,
                creationflags=_no_window(),
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            return Probe(problem=f"{runtime.NAME} could not be started: {e}")
        gpus, hardware = parse_gpus(done.stderr)
        if not hardware:
            return Probe(gpus, hardware, NO_GPU + (f" Devices found: {', '.join(gpus)}." if gpus else ""))
        if done.returncode != 0 or not dst.is_file():
            return Probe(gpus, hardware, f"{runtime.NAME} failed its check: {_tail(done.stderr)}")
        with Image.open(dst) as out:
            if out.size != (32, 32):
                return Probe(gpus, hardware, f"{runtime.NAME} check wrote {out.size}, not 32x32")
        return Probe(gpus, hardware)


def model_scale(factor: float, max_scale: int) -> int:
    """The model factor: the smallest power of two that reaches `factor`, at most `max_scale`."""
    scale = 2
    while scale < factor and scale < max_scale:
        scale *= 2
    return scale


class Waifu2xUpscale:
    """Upscales a GIF or WebP clip frame by frame with waifu2x CUNet, then Lanczos to the asked size.

    Writes a lossless animated WebP with the same frames and timing. Process plugin, installed on demand
    (not in the core bundle) and off by default: the user picks it in the clip panel or as the default.
    """

    id = PLUGIN_ID
    version = "0.1.0"
    role = Role.UPSCALE
    resource = "gpu"
    network = False  # a job only runs the local executable; the download is a command the user runs
    uses_seed = False
    capabilities = frozenset({"video_out"})
    settings_schema = Waifu2xSettings
    model_licence = ModelLicence(
        name=runtime.LICENCE_NAME,
        url=runtime.LICENCE_URL,  # type: ignore[arg-type]  # pydantic validates the string as HttpUrl
        non_commercial=False,
        notes=(
            f"waifu2x CUNet weights from {runtime.NAME} {runtime.RELEASE} ({runtime.LICENCE_HOLDER}); "
            "covered by the repository licence (no licence of their own). "
            "Downloaded by the user, never bundled."
        ),
    )

    def __init__(self, rt: Runtime | None = None, root: Path | None = None) -> None:
        """`rt` replaces the downloaded runtime (tests); `root` the folder
        `<config dir>/plugin-data/waifu2x`."""
        self._runtime = rt
        self._root = root
        self._probes: dict[tuple[tuple[str, ...], float], Probe] = {}
        self._lock = threading.Lock()

    def _find(self) -> Runtime | str:
        return self._runtime or find_runtime(self._root)

    def _probe(self, rt: Runtime) -> Probe:
        try:
            stamp = Path(rt.command[-1]).stat().st_mtime
        except OSError:
            stamp = 0.0
        key = (rt.command, stamp)
        with self._lock:
            if key not in self._probes:
                self._probes[key] = probe(rt)
            return self._probes[key]

    def health(self) -> Health:
        rt = self._find()
        if isinstance(rt, str):
            return Health(status=HealthStatus.UNAVAILABLE, message=rt)
        checked = self._probe(rt)
        if checked.problem:
            return Health(status=HealthStatus.UNAVAILABLE, message=checked.problem)
        return Health.ok(f"{runtime.NAME} {runtime.RELEASE}, Vulkan devices: {', '.join(checked.gpus)}")

    def cache_tag(self) -> str:
        """The pinned release and this platform's archive: another binary runs the job again."""
        archive = runtime.current_archive()
        return f"{runtime.NAME}-{runtime.RELEASE}:{archive.sha256[:16] if archive else 'none'}"

    def run(self, job: Job, settings: Waifu2xSettings, progress: Progress) -> Result:
        assert isinstance(job.input, UpscaleInput)
        inp = job.input
        rt = self._find()
        if isinstance(rt, str):
            return Result.failure(rt)
        if inp.clip.suffix.lower() not in (".gif", ".webp"):
            return Result.failure(f"{self.id} reads GIF and WebP clips only, not {inp.clip.suffix}")
        checked = self._probe(rt)
        if checked.problem:
            return Result.failure(checked.problem)
        if settings.gpu is not None and settings.gpu not in checked.hardware:
            return Result.failure(
                f"Vulkan device {settings.gpu} is not a GPU here; devices: {', '.join(checked.gpus)}"
            )
        durations: list[int] = []
        frames: list[Image.Image] = []
        with Image.open(inp.clip) as clip:
            for frame in ImageSequence.Iterator(clip):
                frame.load()  # WebP sets a frame's duration only once it is loaded
                durations.append(int(frame.info.get("duration", 100)))
                frames.append(frame.convert("RGB"))
        source = frames[0].size
        factor = min(inp.width / source[0], inp.height / source[1])
        if factor <= 1:
            return Result.failure(
                f"The clip is already {source[0]}x{source[1]}, at least the asked {inp.width}x{inp.height}"
            )
        scale = model_scale(factor, settings.max_scale)
        size = (max(1, round(source[0] * factor)), max(1, round(source[1] * factor)))
        model_size = (source[0] * scale, source[1] * scale)

        progress.report(0.0, f"waifu2x x{scale} on {len(frames)} frames")
        started = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="waifu2x-") as tmp:
            src, dst = Path(tmp) / "in", Path(tmp) / "out"
            src.mkdir()
            dst.mkdir()
            names = [f"{n:06d}.png" for n in range(len(frames))]
            for name, frame in zip(names, frames, strict=True):
                frame.save(src / name)
            command = [*rt.command, "-i", str(src), "-o", str(dst), "-s", str(scale)]
            command += ["-n", str(settings.noise), "-m", str(rt.models), "-f", "png"]
            if settings.gpu is not None:
                command += ["-g", str(settings.gpu)]
            code, stderr = self._run_executable(command, dst, len(frames), Path(tmp) / "stderr.txt", progress)
            if code != 0:
                return Result.failure(f"{runtime.NAME} exited with {code}: {_tail(stderr)}")
            big: list[Image.Image] = []
            for name in names:
                try:
                    with Image.open(dst / name) as out:
                        out.load()
                        frame = out.convert("RGB")
                except OSError:
                    return Result.failure(f"{runtime.NAME} wrote no {name}: {_tail(stderr)}")
                if frame.size != model_size:
                    return Result.failure(f"{runtime.NAME} wrote {frame.size} for {name}, not {model_size}")
                big.append(frame if frame.size == size else frame.resize(size, Image.Resampling.LANCZOS))
        elapsed = time.monotonic() - started

        progress.check_cancelled()
        progress.report(0.95, "writing the clip")
        out_path = job.output_dir / "upscaled.webp"
        big[0].save(
            out_path,
            save_all=True,
            append_images=big[1:],
            duration=durations,
            loop=0,
            lossless=True,
            method=4,
        )
        with Image.open(out_path) as written:
            count = sum(1 for _ in ImageSequence.Iterator(written))
        fps = max(1, round(1000 / (sum(durations) / len(durations))))
        archive = rt.archive
        return Result.success(
            [out_path],
            data={
                DATA_FRAMES: count,
                DATA_FPS: fps,
                DATA_WIDTH: size[0],
                DATA_HEIGHT: size[1],
                "factor": factor,
                "model_scale": scale,
                "lanczos": size != model_size,
                "noise": settings.noise,
                "model": runtime.MODEL,
                "runtime": {
                    "name": runtime.NAME,
                    "release": runtime.RELEASE,
                    "archive": archive.name,
                    "sha256": archive.sha256,
                },
                "gpu": "default" if settings.gpu is None else settings.gpu,
                "gpus": list(checked.gpus),
                "seconds": round(elapsed, 3),
            },
            model=f"{runtime.NAME}@{runtime.RELEASE} {runtime.MODEL} noise={settings.noise} scale={scale}",
        )

    @staticmethod
    def _run_executable(
        command: list[str], out_dir: Path, count: int, stderr_path: Path, progress: Progress
    ) -> tuple[int, str]:
        """Run the executable on the frame folder; progress from the files it writes; kill it on cancel."""
        with stderr_path.open("w+b") as err:
            proc = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=err,
                creationflags=_no_window(),
            )
            try:
                while proc.poll() is None:
                    if progress.cancelled:
                        raise Cancelled()
                    written = sum(1 for _ in out_dir.glob("*.png"))
                    progress.report(0.9 * written / count, f"frame {written}/{count}")
                    time.sleep(0.1)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
            err.seek(0)
            text = err.read().decode("utf-8", errors="replace")
        return proc.returncode, text
