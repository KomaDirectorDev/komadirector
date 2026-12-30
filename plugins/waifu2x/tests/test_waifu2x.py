"""`upscale.waifu2x-cunet` against a fake executable: no GPU, no download, self-made images only."""

from __future__ import annotations

import hashlib
import io
import itertools
import json
import sys
import threading
import time
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from komadirector import plugins as pl
from komadirector.jobs import JobQueue, JobState
from komadirector.plugins.runners import ProcessPlugin, load_manifest
from PIL import Image, ImageSequence
from pydantic import ValidationError

import komadirector_waifu2x
from komadirector_waifu2x import __main__ as cli
from komadirector_waifu2x import runtime
from komadirector_waifu2x.plugin import (
    Runtime,
    Waifu2xSettings,
    Waifu2xUpscale,
    _tail,
    model_scale,
    parse_gpus,
)

OUTPUTS = itertools.count()
FAKE = Path(__file__).with_name("fake_waifu2x.py")
SRC = Path(__file__).parents[1] / "src"
WINDOWS = runtime.ARCHIVES["windows"]


@pytest.fixture
def log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_WAIFU2X_LOG", str(path))
    monkeypatch.delenv("FAKE_WAIFU2X_MODE", raising=False)
    if sys.platform == "win32" and sys.prefix != sys.base_prefix:
        monkeypatch.setenv("__PYVENV_LAUNCHER__", sys.executable)
    return path


def calls(log: Path) -> list[list[str]]:
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []


def _direct_python() -> str:
    """Bypass the Windows venv launcher shim so `proc.kill()` stops the real Python child directly."""
    if sys.platform != "win32" or sys.prefix == sys.base_prefix:
        return sys.executable
    return str(getattr(sys, "_base_executable", sys.executable))


def fake_plugin(tmp_path: Path) -> Waifu2xUpscale:
    models = tmp_path / "models-cunet"
    models.mkdir(exist_ok=True)
    return Waifu2xUpscale(Runtime((_direct_python(), str(FAKE)), models, WINDOWS), root=tmp_path / "data")


def clip(path: Path, frames: int = 4, size: tuple[int, int] = (32, 20)) -> Path:
    """A self-made clip: a dark bar moving across a light ground."""
    images = []
    for n in range(frames):
        image = Image.new("RGB", size, (230, 230, 220))
        for x in range(4):
            for y in range(size[1]):
                image.putpixel(((n * 5 + x) % size[0], y), (20, 20, 20))
        images.append(image)
    images[0].save(path, save_all=True, append_images=images[1:], duration=125, loop=0)
    return path


def durations(image: Image.Image) -> list[int]:
    found = []
    for frame in ImageSequence.Iterator(image):
        frame.load()
        found.append(frame.info["duration"])
    return found


def job(tmp_path: Path, source: Path, width: int, height: int) -> pl.Job:
    out = tmp_path / f"out-{next(OUTPUTS)}"
    out.mkdir()
    return pl.Job(id="j", input=pl.UpscaleInput(clip=source, width=width, height=height), output_dir=out)


def run(plugin: Waifu2xUpscale, j: pl.Job, progress: pl.Progress | None = None, **settings: Any) -> pl.Result:
    return plugin.run(j, Waifu2xSettings(**settings), progress or pl.Progress())


# ------------------------------------------------------------------ contract


def test_contract_and_registration(tmp_path: Path) -> None:
    [plugin] = komadirector_waifu2x.plugins()
    p = pl.check_plugin(plugin)
    assert (p.id, p.role) == ("upscale.waifu2x-cunet", pl.Role.UPSCALE)
    assert p.capabilities == frozenset({"video_out"})
    assert isinstance(plugin, Waifu2xUpscale)
    assert plugin.resource == "gpu" and plugin.uses_seed is False
    licence = pl.model_licence(p)
    assert licence is not None and licence.name == "MIT" and licence.non_commercial is False
    assert str(licence.url) == "https://github.com/nihui/waifu2x-ncnn-vulkan/blob/20250915/LICENSE"
    assert pl.default_settings(p) == {"noise": 0, "max_scale": 2, "gpu": None}
    schema = pl.settings_schema(p)
    assert all("description" in field for field in schema["properties"].values())
    for bad in ({"gpu": -1}, {"noise": 4}, {"max_scale": 8}, {"tile": 0}):
        with pytest.raises(ValidationError):
            pl.validate_settings(p, bad)  # -1 would be the executable's CPU mode: refused


def test_cache_tag_names_the_pinned_release() -> None:
    archive = runtime.current_archive()
    assert archive is not None  # Windows, Linux x86-64 and macOS runners
    assert Waifu2xUpscale().cache_tag() == f"waifu2x-ncnn-vulkan-20250915:{archive.sha256[:16]}"


def test_archives_are_pinned_per_platform() -> None:
    assert runtime.current_archive("win32", "AMD64") == WINDOWS
    assert runtime.current_archive("linux", "x86_64") == runtime.ARCHIVES["linux"]
    assert runtime.current_archive("darwin", "arm64") == runtime.ARCHIVES["macos"]
    assert runtime.current_archive("linux", "aarch64") is None
    assert runtime.current_archive("win32", "ARM64") is None
    assert WINDOWS.url == (
        "https://github.com/nihui/waifu2x-ncnn-vulkan/releases/download/20250915/"
        "waifu2x-ncnn-vulkan-20250915-windows.zip"
    )
    assert WINDOWS.sha256 == "7425be94b94e4c8f37a1e433ac0e0100c43790e2c37418f4b65d8235adfbdc87"
    assert WINDOWS.extra == ("vcomp140.dll",)


# ------------------------------------------------------------------ before the download


def test_unavailable_before_the_download_with_licence_and_command(tmp_path: Path) -> None:
    plugin = Waifu2xUpscale(root=tmp_path / "data")
    health = plugin.health()
    assert health.status is pl.HealthStatus.UNAVAILABLE
    for part in (
        "not downloaded",
        "MIT",
        "Copyright (c) 2019 nihui",
        runtime.LICENCE_URL,
        "-m komadirector_waifu2x download",
        str(tmp_path / "data" / "20250915"),
    ):
        assert part in health.message
    archive = runtime.current_archive()
    assert archive is not None and archive.url in health.message
    failed = run(plugin, job(tmp_path, clip(tmp_path / "c.gif"), 64, 40))
    assert not failed.ok and failed.error == health.message


def test_unavailable_on_a_platform_without_an_official_build(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "current_archive", lambda *a: None)
    health = Waifu2xUpscale().health()
    assert health.status is pl.HealthStatus.UNAVAILABLE and "no official build" in health.message


def test_a_record_for_another_release_is_not_an_acceptance(tmp_path: Path) -> None:
    folder = runtime.runtime_dir(tmp_path)
    folder.mkdir(parents=True)
    (folder / "accepted.json").write_text(json.dumps({"release": "20220728"}), encoding="utf-8")
    assert isinstance(runtime.find_installed(WINDOWS, tmp_path), str)
    (folder / "accepted.json").write_text("not json", encoding="utf-8")
    assert isinstance(runtime.find_installed(WINDOWS, tmp_path), str)


def test_config_dir_follows_the_core(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from komadirector import settings

    monkeypatch.setenv(runtime.CONFIG_ENV, str(tmp_path))
    assert runtime.config_dir() == settings.config_dir() == tmp_path
    monkeypatch.delenv(runtime.CONFIG_ENV)
    assert runtime.config_dir() == settings.config_dir()
    assert runtime.runtime_dir() == settings.config_dir() / "plugin-data" / "waifu2x" / "20250915"


# ------------------------------------------------------------------ health with the executable


def test_health_lists_the_gpus_and_probes_once(tmp_path: Path, log: Path) -> None:
    plugin = fake_plugin(tmp_path)
    health = plugin.health()
    assert health.status is pl.HealthStatus.OK, health.message
    assert "0: Intel(R) Example Graphics (8GB)" in health.message
    assert "1: NVIDIA GeForce Example 1000" in health.message
    assert plugin.health() == health
    assert len(calls(log)) == 1
    [probe] = calls(log)
    assert "-g" not in probe and probe[probe.index("-s") + 1] == "2"


@pytest.mark.parametrize("mode", ["none", "cpu"])
def test_no_vulkan_gpu_means_unavailable_never_the_cpu(
    tmp_path: Path, log: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setenv("FAKE_WAIFU2X_MODE", mode)
    plugin = fake_plugin(tmp_path)
    health = plugin.health()
    assert health.status is pl.HealthStatus.UNAVAILABLE
    assert health.message.startswith("No Vulkan GPU found") and "no CPU path" in health.message
    if mode == "cpu":
        assert "llvmpipe" in health.message
    result = run(plugin, job(tmp_path, clip(tmp_path / "c.gif"), 64, 40))
    assert not result.ok and result.error == health.message
    assert len(calls(log)) == 1  # the job never started the executable
    assert all("-1" not in c for c in calls(log))


def test_an_executable_that_cannot_start_or_fails_its_check(tmp_path: Path, log: Path) -> None:
    gone = Waifu2xUpscale(Runtime((str(tmp_path / "missing.exe"),), tmp_path, WINDOWS))
    health = gone.health()
    assert health.status is pl.HealthStatus.UNAVAILABLE and "could not be started" in health.message
    no_models = Waifu2xUpscale(Runtime((sys.executable, str(FAKE)), tmp_path / "nope", WINDOWS))
    health = no_models.health()
    assert health.status is pl.HealthStatus.UNAVAILABLE and "failed its check" in health.message
    assert "models-cunet" in health.message


def test_failure_tail_applies_the_child_line_policy_before_joining() -> None:
    """The probe and job failure text keeps a folded or ambiguous stderr line only as a note."""
    stderr = (
        "[0 NVIDIA GeForce Example 2000]  queueC=2[8]\n"
        "Authorization: Bearer\n"
        "  folded-secret-value\n"
        "\tmore-folded-secret\n"
        'payload {\\"a\\":\\\\"s3cret\\\\"}\n'
        "\n"
        "vkQueueSubmit failed -4\n"
    )
    tail = _tail(stderr, lines=10)
    assert "folded-secret-value" not in tail and "more-folded-secret" not in tail and "s3cret" not in tail
    assert "NVIDIA" not in tail  # device lines are the probe's, not an explanation
    assert tail == (
        "Authorization: [REDACTED]; (a continuation line, not logged); "
        "(a line with nested escaped quotes, not logged); vkQueueSubmit failed -4"
    )
    assert _tail("  only indented\n") == "(a continuation line, not logged)"
    assert _tail("") == "no message"


def test_parse_gpus() -> None:
    stderr = (
        "[0 Intel(R) Example Graphics (8GB)]  queueC=1[4]  queueT=2[2]\n"
        "[0 Intel(R) Example Graphics (8GB)]  fp16-p/s/u/a=1/1/1/1\n"
        "[1 llvmpipe (LLVM 15.0.7, 256 bits)]  queueC=0[1]\n"
        "decode image x failed\n"
    )
    assert parse_gpus(stderr) == (
        ["0: Intel(R) Example Graphics (8GB)", "1: llvmpipe (LLVM 15.0.7, 256 bits)"],
        [0],
    )
    assert parse_gpus("vkCreateInstance failed -9\n") == ([], [])


# ------------------------------------------------------------------ runs


def test_model_scale() -> None:
    assert [model_scale(f, 2) for f in (1.1, 2.0, 2.1, 7.0)] == [2, 2, 2, 2]
    assert [model_scale(f, 4) for f in (1.1, 2.0, 2.1, 7.0)] == [2, 2, 4, 4]


def test_run_upscales_then_fits_with_lanczos_and_records_the_runtime(tmp_path: Path, log: Path) -> None:
    plugin = fake_plugin(tmp_path)
    reports: list[float] = []
    progress = pl.Progress(lambda fraction, _message: reports.append(fraction))
    # 32x20 drawn at 70x44 (factor 2.1875): one x2 model pass to 64x40, then Lanczos to 70x44.
    result = run(plugin, job(tmp_path, clip(tmp_path / "c.gif"), 70, 44), progress)
    assert result.ok, result.error
    [out] = result.outputs
    assert out.suffix == ".webp"
    with Image.open(out) as written:
        assert written.size == (70, 44)
        assert durations(written) == [120] * 4  # the GIF stores 125 ms as 12 cs
    data = result.data
    assert (data[pl.DATA_FRAMES], data[pl.DATA_FPS], data[pl.DATA_WIDTH], data[pl.DATA_HEIGHT]) == (
        4,
        8,
        70,
        44,
    )
    assert data["model_scale"] == 2 and data["lanczos"] is True and data["noise"] == 0
    assert data["model"] == "models-cunet" and data["gpu"] == "default"
    assert data["runtime"] == {
        "name": "waifu2x-ncnn-vulkan",
        "release": "20250915",
        "archive": WINDOWS.name,
        "sha256": WINDOWS.sha256,
    }
    assert data["gpus"] == [
        "0: Intel(R) Example Graphics (8GB)",
        "1: NVIDIA GeForce Example 1000",
    ]
    assert result.model == "waifu2x-ncnn-vulkan@20250915 models-cunet noise=0 scale=2"
    assert reports and reports[-1] >= 0.95
    _probe, upscale = calls(log)
    flags = dict(zip(upscale[2::2], upscale[3::2], strict=False))
    assert (flags["-s"], flags["-n"], flags["-f"]) == ("2", "0", "png")
    assert Path(flags["-m"]).name == "models-cunet" and "-g" not in flags


def test_settings_reach_the_executable(tmp_path: Path, log: Path) -> None:
    plugin = fake_plugin(tmp_path)
    # 32x20 drawn at 96x60 (x3): two passes (x4) to 128x80, then Lanczos down to 96x60.
    result = run(plugin, job(tmp_path, clip(tmp_path / "c.gif"), 96, 60), noise=2, max_scale=4, gpu=1)
    assert result.ok, result.error
    assert (result.data["model_scale"], result.data[pl.DATA_WIDTH], result.data["gpu"]) == (4, 96, 1)
    upscale = calls(log)[-1]
    flags = dict(zip(upscale[2::2], upscale[3::2], strict=False))
    assert (flags["-s"], flags["-n"], flags["-g"]) == ("4", "2", "1")
    # An exact x2 needs no Lanczos.
    exact = run(plugin, job(tmp_path, clip(tmp_path / "c.gif"), 64, 40))
    assert exact.ok and exact.data["lanczos"] is False


def test_a_gpu_that_is_not_there_is_refused(tmp_path: Path, log: Path) -> None:
    result = run(fake_plugin(tmp_path), job(tmp_path, clip(tmp_path / "c.gif"), 64, 40), gpu=5)
    assert not result.ok and "Vulkan device 5 is not a GPU here" in (result.error or "")
    assert len(calls(log)) == 1  # only the probe


def test_webp_clips_are_read(tmp_path: Path, log: Path) -> None:
    gif = clip(tmp_path / "c.gif", frames=3)
    webp = tmp_path / "c.webp"
    with Image.open(gif) as source:
        frames = [f.convert("RGB") for f in ImageSequence.Iterator(source)]
    frames[0].save(
        webp, save_all=True, append_images=frames[1:], duration=[200, 200, 100], loop=0, lossless=True
    )
    result = run(fake_plugin(tmp_path), job(tmp_path, webp, 64, 40))
    assert result.ok and result.data[pl.DATA_FRAMES] == 3 and result.data[pl.DATA_FPS] == 6
    with Image.open(result.outputs[0]) as written:
        assert durations(written) == [200, 200, 100]


@pytest.mark.parametrize(
    ("mode", "message"),
    [
        ("nooutput", "wrote no 000000.png: decode image"),
        ("wrongsize", "wrote (32, 20) for 000000.png, not (64, 40)"),
        ("crash", "exited with 3: vkQueueSubmit failed -4"),
    ],
)
def test_executable_failures_fail_the_job(
    tmp_path: Path, log: Path, monkeypatch: pytest.MonkeyPatch, mode: str, message: str
) -> None:
    plugin = fake_plugin(tmp_path)
    assert plugin.health().status is pl.HealthStatus.OK  # probe with a working executable
    monkeypatch.setenv("FAKE_WAIFU2X_MODE", mode)
    result = run(plugin, job(tmp_path, clip(tmp_path / "c.gif"), 64, 40))
    assert not result.ok and message in (result.error or ""), result.error


def test_inputs_it_cannot_take(tmp_path: Path, log: Path) -> None:
    plugin = fake_plugin(tmp_path)
    mp4 = tmp_path / "c.mp4"
    mp4.write_bytes(b"\0")
    result = run(plugin, job(tmp_path, mp4, 64, 40))
    assert not result.ok and "GIF and WebP clips only" in (result.error or "")
    result = run(plugin, job(tmp_path, clip(tmp_path / "c.gif"), 32, 20))
    assert not result.ok and "already 32x20" in (result.error or "")


def test_cancel_stops_the_executable(tmp_path: Path, log: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin = fake_plugin(tmp_path)
    assert plugin.health().status is pl.HealthStatus.OK
    monkeypatch.setenv("FAKE_WAIFU2X_MODE", "slow")
    cancel = threading.Event()
    threading.Timer(0.5, cancel.set).start()
    started = time.monotonic()
    with pytest.raises(pl.Cancelled):
        run(
            plugin,
            job(tmp_path, clip(tmp_path / "c.gif", frames=20), 64, 40),
            pl.Progress(cancel_event=cancel),
        )
    assert time.monotonic() - started < 5  # 20 frames would take 6 s


# ------------------------------------------------------------------ download


def fake_archive(tmp_path: Path, *, drop: str | None = None) -> tuple[runtime.Archive, bytes]:
    """A self-made archive laid out like the official one, with files that must not be kept."""
    top = "waifu2x-ncnn-vulkan-20250915-windows"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, content in {
            f"{top}/LICENSE": runtime.LICENCE_TEXT,
            f"{top}/README.md": "readme",
            f"{top}/vcomp140.dll": "dll",
            f"{top}/waifu2x-ncnn-vulkan.exe": "exe",
            f"{top}/models-cunet/scale2.0x_model.param": "param",
            f"{top}/models-cunet/scale2.0x_model.bin": "bin",
            f"{top}/models-upconv_7_photo/scale2.0x_model.param": "other model",
        }.items():
            if name != f"{top}/{drop}":
                zf.writestr(name, content)
    data = buffer.getvalue()
    archive = runtime.Archive(
        "windows",
        f"{top}.zip",
        len(data),
        hashlib.sha256(data).hexdigest(),
        "waifu2x-ncnn-vulkan.exe",
        ("vcomp140.dll",),
    )
    return archive, data


class Served:
    def __init__(self, data: bytes) -> None:
        self.urls: list[str] = []
        self.data = data

    def __call__(self, url: str) -> io.BytesIO:
        self.urls.append(url)
        return io.BytesIO(self.data)


def test_download_checks_the_archive_and_keeps_only_what_runs(tmp_path: Path) -> None:
    archive, data = fake_archive(tmp_path)
    served = Served(data)
    installed = runtime.download(archive, tmp_path, fetch=served)
    assert served.urls == [archive.url]
    folder = tmp_path / "20250915"
    assert installed.folder == folder and installed.executable == folder / "waifu2x-ncnn-vulkan.exe"
    kept = sorted(str(p.relative_to(folder)).replace("\\", "/") for p in folder.rglob("*") if p.is_file())
    assert kept == [
        "LICENSE",
        "accepted.json",
        "models-cunet/scale2.0x_model.bin",
        "models-cunet/scale2.0x_model.param",
        "vcomp140.dll",
        "waifu2x-ncnn-vulkan.exe",
    ]
    accepted = json.loads((folder / "accepted.json").read_text(encoding="utf-8"))
    assert (accepted["release"], accepted["sha256"], accepted["licence"]) == (
        "20250915",
        archive.sha256,
        "MIT",
    )
    assert accepted["licenceUrl"] == runtime.LICENCE_URL and accepted["acceptedAt"]
    assert runtime.find_installed(archive, tmp_path) == installed
    assert [p.name for p in tmp_path.iterdir()] == ["20250915"]  # the archive itself is gone


@pytest.mark.parametrize("problem", ["hash", "larger", "shorter", "missing"])
def test_a_bad_download_keeps_nothing(tmp_path: Path, problem: str) -> None:
    archive, data = fake_archive(tmp_path, drop="vcomp140.dll" if problem == "missing" else None)
    served = {
        "hash": data[:-1] + bytes([data[-1] ^ 1]),
        "larger": data + b"\0",
        "shorter": data[:-1],
        "missing": data,
    }[problem]
    with pytest.raises(runtime.DownloadError):
        runtime.download(archive, tmp_path, fetch=Served(served))
    assert list(tmp_path.iterdir()) == []


def test_only_https_is_fetched() -> None:
    with pytest.raises(runtime.DownloadError):
        runtime._open("http://github.com/x.zip")


# ------------------------------------------------------------------ command line


@pytest.fixture
def cli_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[runtime.Archive, Served]:
    archive, data = fake_archive(tmp_path)
    served = Served(data)
    monkeypatch.setattr(runtime, "current_archive", lambda *a: archive)
    real = runtime.download
    monkeypatch.setattr(
        runtime, "download", lambda a, root, **kw: real(a, root, fetch=served, report=kw["report"])
    )
    return archive, served


def test_cli_shows_the_licence_and_asks(
    tmp_path: Path, cli_archive: tuple[runtime.Archive, Served], capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "data"
    asked: list[str] = []

    def no(question: str) -> str:
        asked.append(question)
        return "n"

    assert cli.main(["download", "--dir", str(root)], ask=no) == 1
    out = capsys.readouterr().out
    assert "Permission is hereby granted" in out and runtime.LICENCE_URL in out and "Not downloaded." in out
    assert asked == ["Accept the licence and download? [y/N] "]
    assert cli_archive[1].urls == [] and not root.exists()

    def eof(_question: str) -> str:
        raise EOFError

    assert cli.main(["download", "--dir", str(root)], ask=eof) == 1  # no terminal: no download
    assert cli.main(["download", "--dir", str(root)], ask=lambda q: "y") == 0
    assert "Ready:" in capsys.readouterr().out
    assert isinstance(runtime.find_installed(cli_archive[0], root), runtime.Installed)
    assert cli.main(["download", "--dir", str(root)]) == 0  # already there: no question, no download
    assert len(cli_archive[1].urls) == 1


def test_cli_accept_flag_does_not_ask(tmp_path: Path, cli_archive: tuple[runtime.Archive, Served]) -> None:
    def never(_question: str) -> str:
        raise AssertionError("asked")

    assert cli.main(["download", "--accept-license", "--dir", str(tmp_path / "d")], ask=never) == 0
    assert cli_archive[1].urls == [cli_archive[0].url]


def test_cli_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(runtime.CONFIG_ENV, str(tmp_path))
    assert cli.main(["status"]) == 1
    assert "not downloaded" in capsys.readouterr().out


# ------------------------------------------------------------------ as a process plugin


TARGET = """
import os
import sys
from pathlib import Path

from komadirector_waifu2x import runtime
from komadirector_waifu2x.plugin import Runtime, Waifu2xUpscale

PLUGINS = [
    Waifu2xUpscale(
        Runtime(
            (sys.executable, os.environ["FAKE_EXE"]),
            Path(os.environ["FAKE_MODELS"]),
            runtime.ARCHIVES["windows"],
        )
    )
]
"""


@pytest.fixture
def process_plugin(tmp_path: Path, log: Path) -> Iterator[ProcessPlugin]:
    folder = tmp_path / "plugins"
    folder.mkdir()
    (folder / "w2x_target.py").write_text(TARGET, encoding="utf-8")
    (tmp_path / "models-cunet").mkdir()
    manifest = folder / "upscale.waifu2x-cunet.plugin.json"
    manifest.write_text(
        json.dumps(
            {
                "id": "upscale.waifu2x-cunet",
                "runner": "process",
                "target": "w2x_target.py:PLUGINS",
                "pythonPath": [str(SRC)],
                "env": {"FAKE_EXE": str(FAKE), "FAKE_MODELS": str(tmp_path / "models-cunet")},
            }
        ),
        encoding="utf-8",
    )
    plugin = load_manifest(manifest)
    assert isinstance(plugin, ProcessPlugin)
    yield plugin
    plugin.close()


def test_runs_as_a_process_plugin_through_the_job_queue(
    process_plugin: ProcessPlugin, tmp_path: Path
) -> None:
    assert process_plugin.unavailable_reason is None
    assert process_plugin.resource == "gpu" and process_plugin.uses_seed is False
    assert process_plugin.network is False  # declared, so the assistant treats it as local
    licence = pl.model_licence(process_plugin)
    assert licence is not None and licence.name == "MIT"
    assert process_plugin.health().status is pl.HealthStatus.OK
    registry = pl.PluginRegistry()
    registry.load_builtin([lambda: [process_plugin]])
    queue = JobQueue(registry, limits={"gpu": 1})
    info = queue.submit(
        "upscale.waifu2x-cunet",
        pl.UpscaleInput(clip=clip(tmp_path / "c.gif"), width=64, height=40),
        output_root=tmp_path / "runs",
        settings={},
        seed=1,
    )
    done = queue.wait(info.id, 60)
    assert done.state is JobState.SUCCEEDED, done.error
    recorded = done.data["runtime"]
    assert isinstance(recorded, dict) and recorded["release"] == "20250915"
    assert done.data[pl.DATA_WIDTH] == 64
    assert done.model == "waifu2x-ncnn-vulkan@20250915 models-cunet noise=0 scale=2"
