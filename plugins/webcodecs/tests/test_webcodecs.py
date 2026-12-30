"""`render.webcodecs`.

Most tests run the plugin against `fake_runtime.py`, a stand-in that speaks the runtime's JSON-lines
protocol, so they need no Electron. `test_real_render_through_the_core_api` runs the real runtime
(app/render-webcodecs, built) through the core API when it is available and is skipped otherwise;
the app's Electron tests run the same path in CI.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import struct
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import CoreState
from komadirector.plugins import (
    CLIP_CAPABILITIES,
    TIMELINE_V2,
    Cancelled,
    ClipEntry,
    HealthStatus,
    Job,
    PluginRegistry,
    Progress,
    RenderInput,
    RenderTimeline,
    RenderTimelineV2,
    TimelineEntry,
    check_plugin,
    render_problems,
    validate_settings,
)
from komadirector.project import store
from komadirector.project.model import ProjectSettings
from PIL import Image
from pydantic import ValidationError

import komadirector_webcodecs.plugin as plugin_module
from komadirector_webcodecs import ELECTRON_ENV, ENTRY_ENV, Runtime, WebCodecsRender, find_runtime, plugins
from komadirector_webcodecs.plugin import NON_TEXT_MESSAGE


@pytest.fixture(autouse=True)
def _no_ci_no_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fake runtime tests invoke Python as Electron; unset CI so Linux does not pass --no-sandbox."""
    monkeypatch.delenv("CI", raising=False)


FAKE = Runtime(electron=Path(sys.executable), entry=Path(__file__).with_name("fake_runtime.py"))


def make_job(
    tmp_path: Path, motion: str = "ok", *, width: int = 90, height: int = 160, frames: int = 4
) -> Job:
    image = tmp_path / "cut.png"
    Image.new("RGB", (30, 30), (10, 20, 30)).save(image)
    timeline = tmp_path / "timeline.json"
    RenderTimeline(items=[TimelineEntry(image=image, duration_frames=frames, motion=motion)]).write(timeline)
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    return Job(
        id="j1",
        input=RenderInput(timeline=timeline, width=width, height=height, fps=10),
        output_dir=out,
        seed=0,
    )


def settings(**values: Any) -> Any:
    return validate_settings(WebCodecsRender(FAKE), values)


def test_contract_and_registration() -> None:
    plugin = check_plugin(WebCodecsRender(FAKE))
    assert plugin.id == "render.webcodecs" and plugin.role == "render"
    assert WebCodecsRender.uses_seed is False
    assert WebCodecsRender.resource == "render"
    assert [type(p) for p in plugins()] == [WebCodecsRender]
    defaults = settings()
    assert (defaults.codec, defaults.hardware_acceleration, defaults.bitrate_kbps) == (
        "avc",
        "prefer-software",
        8000,
    )
    with pytest.raises(ValidationError):
        settings(codec="h265")
    with pytest.raises(ValidationError):
        settings(hardware_acceleration="no-preference")


def test_reads_render_timeline_v2_with_every_clip_type(tmp_path: Path) -> None:
    """the core sends it v2 timelines with GIF, WebP, MP4 and WebM clips."""
    assert TIMELINE_V2 in WebCodecsRender.capabilities
    assert set(CLIP_CAPABILITIES.values()) <= WebCodecsRender.capabilities
    image = tmp_path / "cut.png"
    Image.new("RGB", (30, 30)).save(image)
    clips = [
        ClipEntry(clip=tmp_path / f"clip{suffix}", duration_frames=3, frames=4, fps=8, width=16, height=8)
        for suffix in CLIP_CAPABILITIES
    ]
    cover = clips[0].model_copy(update={"fit": "cover", "retime": "hold"})
    timeline = RenderTimelineV2(items=[*clips, cover])
    assert render_problems(WebCodecsRender.capabilities, timeline) == []

    job = make_job(tmp_path)
    path = tmp_path / "timeline-v2.json"
    timeline.write(path)
    inp = job.input.model_copy(update={"timeline": path})
    job = Job(id="j2", input=inp, output_dir=job.output_dir, seed=0)
    result = WebCodecsRender(FAKE).run(job, settings(), Progress())
    assert result.ok, result.error
    assert result.data["frames"] == 15


def test_an_invalid_timeline_fails_the_job(tmp_path: Path) -> None:
    job = make_job(tmp_path)
    assert isinstance(job.input, RenderInput)
    job.input.timeline.write_text('{"version": 3, "items": []}', encoding="utf-8")
    result = WebCodecsRender(FAKE).run(job, settings(), Progress())
    assert not result.ok and "unknown render timeline version 3" in (result.error or "")


def test_health_says_what_is_missing(tmp_path: Path) -> None:
    missing = find_runtime(
        {ELECTRON_ENV: str(tmp_path / "electron.exe"), ENTRY_ENV: str(tmp_path / "main.cjs")}
    )
    assert isinstance(missing, str) and "Electron not found" in missing and ELECTRON_ENV in missing
    built = find_runtime({ELECTRON_ENV: sys.executable, ENTRY_ENV: str(tmp_path / "main.cjs")})
    assert isinstance(built, str) and "npm run build" in built
    assert find_runtime({ELECTRON_ENV: sys.executable, ENTRY_ENV: str(FAKE.entry)}) == FAKE
    health = WebCodecsRender(FAKE).health()
    assert health.status is HealthStatus.OK and "Electron 0.0.0, Mediabunny 1.66.5" in (health.message or "")
    unavailable = WebCodecsRender(Runtime(tmp_path / "x", tmp_path / "y"))
    missing_health = unavailable.health()
    assert missing_health.status is HealthStatus.UNAVAILABLE
    assert "cannot start Electron" in (missing_health.message or "")
    result = unavailable.run(make_job(tmp_path), settings(), Progress())
    assert not result.ok and "cannot start Electron" in (result.error or "")


def test_health_is_unavailable_without_h264_and_probes_once(tmp_path: Path) -> None:
    calls = tmp_path / "calls.txt"
    script = tmp_path / "no_avc.py"
    script.write_text(
        "import json, pathlib\n"
        f"with open({str(calls)!r}, 'a') as f: f.write('probe\\n')\n"
        "print(json.dumps({'event': 'probe', 'electronVersion': '9.9.9', 'chromeVersion': '1',"
        " 'mediabunnyVersion': '1.0.0', 'encoders': {'avc': False, 'vp9': True}}))\n",
        encoding="utf-8",
    )
    plugin = WebCodecsRender(Runtime(electron=Path(sys.executable), entry=script))
    for _ in range(3):
        health = plugin.health()
        assert health.status is HealthStatus.UNAVAILABLE
        assert "cannot encode H.264" in (health.message or "")
    assert calls.read_text(encoding="utf-8").count("probe") == 1  # cached
    assert plugin.cache_tag() == "electron 9.9.9, mediabunny 1.0.0"


def test_runtime_failure_text_is_redacted_as_kept(tmp_path: Path) -> None:
    """The probe's stderr and the render's stderr and non-JSON stdout (Chromium logging)
    are redacted as they are kept, so neither the health message nor the job error holds a credential."""
    from komadirector import logs

    logs.register_secret("webcodecs-registered-cred-0016")
    script = tmp_path / "leaky_runtime.py"
    script.write_text(
        "import sys\n"
        "print('chromium webcodecs-registered-cred-0016', flush=True)\n"
        "print('stderr Authorization: Bearer shape-only-cred-0017', file=sys.stderr, flush=True)\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    plugin = WebCodecsRender(Runtime(electron=Path(sys.executable), entry=script))
    health = plugin.health()
    assert health.status is HealthStatus.UNAVAILABLE
    assert "shape-only-cred-0017" not in (health.message or ""), health.message
    assert "Authorization: [REDACTED]" in (health.message or ""), health.message
    result = plugin.run(make_job(tmp_path), settings(), Progress())
    error = result.error or ""
    assert not result.ok and "exited with code 2" in error, error
    for secret in ("webcodecs-registered-cred-0016", "shape-only-cred-0017"):
        assert secret not in error, error
    assert "chromium [REDACTED]" in error and "Authorization: [REDACTED]" in error, error


def test_runtime_structured_errors_are_redacted_as_kept(tmp_path: Path) -> None:
    """the runtime's own `error` events, in the probe and in a
    render, are kept like its stderr: redacted, never raw."""
    from komadirector import logs

    logs.register_secret("webcodecs-structured-cred-0036")
    script = tmp_path / "erroring_runtime.py"
    script.write_text(
        "import json\n"
        "message = 'encoder rejected webcodecs-structured-cred-0036'\n"
        "print(json.dumps({'event': 'error', 'message': message}))\n",
        encoding="utf-8",
    )
    plugin = WebCodecsRender(Runtime(electron=Path(sys.executable), entry=script))
    health = plugin.health()
    assert health.status is HealthStatus.UNAVAILABLE
    assert health.message == "the render runtime failed: encoder rejected [REDACTED]", health.message
    result = plugin.run(make_job(tmp_path), settings(), Progress())
    assert not result.ok and result.error == "encoder rejected [REDACTED]", result.error


@pytest.mark.parametrize("sep", ["\u2028", "\u2029", "\x85", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e"])
def test_structured_errors_keep_a_registered_value_with_a_line_separator_whole(
    tmp_path: Path, sep: str
) -> None:
    """A registered value holding a separator other than CR or LF is replaced
    whole in the runtime's structured errors (probe and render), never left in pieces."""
    from komadirector import logs

    left, right = f"wcL{ord(sep):04x}aa", f"wcR{ord(sep):04x}bb"
    logs.register_secret(f"{left}{sep}{right}")
    script = tmp_path / "separator_runtime.py"
    message = json.dumps({"event": "error", "message": f"rejected {left}{sep}{right}"})
    script.write_text(f"print({message!r})\n", encoding="utf-8")
    plugin = WebCodecsRender(Runtime(electron=Path(sys.executable), entry=script))
    health = plugin.health().message or ""
    result = plugin.run(make_job(tmp_path), settings(), Progress())
    for text in (health, result.error or ""):
        assert left not in text and right not in text and "[REDACTED]" in text, repr(text)


def test_a_structured_error_message_that_is_not_text_is_a_fixed_note(tmp_path: Path) -> None:
    """review: an error event whose `message` is not text (here an object holding a
    registered value split over two list items) gives a fixed note, never the object's `str()`."""
    from komadirector import logs

    logs.register_secret("wcObjLeft0357\nwcObjRight0357")
    script = tmp_path / "object_runtime.py"
    message = json.dumps({"event": "error", "message": {"detail": ["wcObjLeft0357", "wcObjRight0357", 123]}})
    script.write_text(f"print({message!r})\n", encoding="utf-8")
    plugin = WebCodecsRender(Runtime(electron=Path(sys.executable), entry=script))
    health = plugin.health().message
    assert health == f"the render runtime failed: {NON_TEXT_MESSAGE}", health
    result = plugin.run(make_job(tmp_path), settings(), Progress())
    assert not result.ok and result.error == NON_TEXT_MESSAGE, result.error


def test_cache_tag_names_the_runtime_versions() -> None:
    assert WebCodecsRender(FAKE).cache_tag() == "electron 0.0.0, mediabunny 1.66.5"
    assert WebCodecsRender(Runtime(Path("missing-electron"), Path("missing.cjs"))).cache_tag() == ""


def test_the_runtime_gets_a_minimal_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("KOMADIRECTOR_TOKEN", "NODE_OPTIONS", "ELECTRON_RUN_AS_NODE", "GEMINI_API_KEY"):
        monkeypatch.setenv(name, "secret")
    job = make_job(tmp_path)
    result = WebCodecsRender(FAKE).run(job, settings(), Progress())
    assert result.ok, result.error
    names = {name.upper() for name in json.loads(result.outputs[0].read_text(encoding="utf-8"))}
    assert not names & {"KOMADIRECTOR_TOKEN", "NODE_OPTIONS", "ELECTRON_RUN_AS_NODE", "GEMINI_API_KEY"}
    assert "PATH" in names


@pytest.mark.parametrize(
    ("platform", "ci", "expected"), [("linux", "1", True), ("linux", "", False), ("win32", "1", False)]
)
def test_no_sandbox_only_on_linux_ci(
    monkeypatch: pytest.MonkeyPatch, platform: str, ci: str, expected: bool
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setenv("CI", ci)
    assert ("--no-sandbox" in plugin_module._command(FAKE, "--probe")) is expected


def test_the_runtime_is_told_its_parent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The runtime watches the plugin's process and exits when it is gone."""
    commands: list[list[str]] = []
    original = plugin_module._command

    def spy(runtime: Runtime, *args: str | Path) -> list[str]:
        command = original(runtime, *args)
        commands.append(command)
        return command

    monkeypatch.setattr(plugin_module, "_command", spy)
    result = WebCodecsRender(FAKE).run(make_job(tmp_path), settings(), Progress())
    assert result.ok, result.error
    command = commands[-1]
    assert command[command.index("--parent-pid") + 1] == str(os.getpid())


def test_a_silent_renderer_is_killed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(plugin_module, "STALL_TIMEOUT_SEC", 0.5)
    started = time.monotonic()
    result = WebCodecsRender(FAKE).run(make_job(tmp_path, "stall"), settings(), Progress())
    assert not result.ok and "no progress for" in (result.error or "")
    assert time.monotonic() - started < 15


def test_run_reports_progress_and_records_the_encoder(tmp_path: Path) -> None:
    reports: list[float] = []
    job = make_job(tmp_path, frames=5)
    result = WebCodecsRender(FAKE).run(
        job, settings(codec="vp9", bitrate_kbps=1500), Progress(on_report=lambda f, _m: reports.append(f))
    )
    assert result.ok, result.error
    assert result.outputs == [job.output_dir / "video.webm"]
    assert list(job.output_dir.iterdir()) == [job.output_dir / "video.webm"]  # nothing else in output_dir
    assert reports[-1] == 1.0 and reports == sorted(reports)
    data = result.data
    assert data["encoder"] == "webcodecs" and data["codec"] == "vp09.00.10.08" and data["container"] == "webm"
    assert data["hardwareAcceleration"] == "prefer-software" and data["colorSpace"] == "bt709-limited"
    assert data["mediabunnyVersion"] == "1.66.5" and data["electronVersion"] == "0.0.0"
    assert (data["width"], data["height"], data["fps"], data["frames"]) == (90, 160, 10, 5)
    assert "request" not in data  # only the known fields
    assert isinstance(data["elapsedSec"], float)
    assert (
        result.model is not None and "electron 0.0.0" in result.model and "mediabunny 1.66.5" in result.model
    )


def test_request_carries_the_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    plugin = WebCodecsRender(FAKE)
    original = plugin._render

    def spy(runtime: Runtime, request: Path, frames: int, progress: Progress) -> Any:
        seen.update(json.loads(request.read_text(encoding="utf-8")))
        return original(runtime, request, frames, progress)

    monkeypatch.setattr(plugin, "_render", spy)
    monkeypatch.setenv("ELECTRON_RUN_AS_NODE", "1")  # must not reach the runtime
    job = make_job(tmp_path)
    result = plugin.run(
        job, settings(hardware_acceleration="prefer-hardware", keyframe_interval_sec=1), Progress()
    )
    assert result.ok, result.error
    assert seen == {
        "version": 1,
        "timeline": str(job.input.timeline),  # type: ignore[union-attr]
        "output": str(job.output_dir / "video.mp4"),
        "width": 90,
        "height": 160,
        "fps": 10,
        "codec": "avc",
        "hardwareAcceleration": "prefer-hardware",
        "bitrate": 8_000_000,
        "keyFrameIntervalSec": 1.0,
        "cancelFile": str(Path(seen["cancelFile"])),
    }
    assert Path(seen["cancelFile"]).name == "cancel" and not Path(seen["cancelFile"]).exists()
    # The profile was in the same temporary directory and went with it.
    assert not Path(seen["cancelFile"]).with_name("profile").exists()
    assert not Path(seen["cancelFile"]).parent.exists()
    assert not Path(seen["timeline"]).parent.joinpath("request.json").exists()


@pytest.mark.parametrize(
    ("motion", "message"),
    [
        ("fail", "cannot read timeline image 1: nope"),
        ("crash", "exited with code 3"),
        ("silent-success", "wrote no video.mp4"),
        ("short", "wrote 3 frames, expected 4"),
    ],
)
def test_failures_are_reported(tmp_path: Path, motion: str, message: str) -> None:
    result = WebCodecsRender(FAKE).run(make_job(tmp_path, motion), settings(), Progress())
    assert not result.ok
    assert message in (result.error or "")
    if motion == "crash":
        assert "something broke" in (result.error or "")


def test_the_runtime_start_and_exit_are_typed_events(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Default logs keep the runtime's lifecycle as typed core events (`komadirector.events`),
    while its stderr stays raw (diagnostic mode only)."""
    caplog.set_level(logging.INFO)
    WebCodecsRender(FAKE).run(make_job(tmp_path, "crash"), settings(), Progress())
    events = [r.getMessage() for r in caplog.records if r.name == "komadirector.events"]
    started = [e for e in events if e.startswith("render.runtime.started pid=")]
    exited = [e for e in events if e.startswith("render.runtime.exited pid=")]
    assert [e.endswith(" frames=4") for e in started] == [True], events
    assert [e.endswith(" code=3") for e in exited] == [True], events
    assert all(getattr(r, "raw", False) for r in caplog.records if "something broke" in r.getMessage())


def test_odd_sizes_are_refused_before_starting(tmp_path: Path) -> None:
    result = WebCodecsRender(FAKE).run(make_job(tmp_path, width=91), settings(), Progress())
    assert not result.ok and "must be even" in (result.error or "")


def test_cancel_stops_the_runtime(tmp_path: Path) -> None:
    cancel = threading.Event()
    progress = Progress(on_report=lambda _f, _m: cancel.set(), cancel_event=cancel)
    started = time.monotonic()
    with pytest.raises(Cancelled):
        WebCodecsRender(FAKE).run(make_job(tmp_path, "slow"), settings(), progress)
    assert time.monotonic() - started < 10


def test_probe_passes_parent_pid_and_close_stops_in_flight_probe(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Probes pass `--parent-pid`, stop promptly on `close()`, and stay usable after unload."""
    args_file = tmp_path / "args.json"
    gate = tmp_path / "fast"
    started_file = tmp_path / "started"
    script = tmp_path / "probe_runtime.py"
    script.write_text(
        "import json, pathlib, sys, time\n"
        f"pathlib.Path({str(args_file)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
        f"if not pathlib.Path({str(gate)!r}).exists():\n"
        f"    pathlib.Path({str(started_file)!r}).write_text('1', encoding='utf-8')\n"
        "    time.sleep(30)\n"
        "print(json.dumps({'event': 'probe', 'electronVersion': '1.0.0', 'chromeVersion': '1',"
        " 'mediabunnyVersion': '1.0.0', 'encoders': {'avc': True, 'vp9': True}}), flush=True)\n",
        encoding="utf-8",
    )
    plugin = WebCodecsRender(Runtime(electron=Path(sys.executable), entry=script))
    caplog.set_level(logging.INFO)
    result: list[Any] = []
    t0 = time.monotonic()
    thread = threading.Thread(target=lambda: result.append(plugin.health()))
    thread.start()
    deadline = time.monotonic() + 10
    while not started_file.exists():
        assert time.monotonic() < deadline, "probe child did not start"
        time.sleep(0.02)
    plugin.close()
    thread.join(5)
    assert not thread.is_alive(), "close() must stop an in-flight probe promptly"
    assert time.monotonic() - t0 < 5
    assert result and result[0].status is HealthStatus.UNAVAILABLE

    argv = json.loads(args_file.read_text(encoding="utf-8"))
    assert "--parent-pid" in argv
    assert argv[argv.index("--parent-pid") + 1] == str(os.getpid())

    events = [r.getMessage() for r in caplog.records if r.name == "komadirector.events"]
    assert any(e.startswith("render.probe.started pid=") for e in events), events
    assert any(e.startswith("render.probe.stopped count=") for e in events), events
    assert any("render.probe.exited " in e and "stopped=True" in e for e in events), events

    # A probe interrupted by close() (or unload) is not cached: a later check probes again cleanly.
    gate.write_text("1", encoding="utf-8")
    health = plugin.health()
    assert health.status is HealthStatus.OK, health.message


GATED_PROBE = """
import json, pathlib, sys, time
here = pathlib.Path(__file__).parent
answers = (here / "open").exists()  # before the start is counted: a test may create it right after that
with (here / "calls").open("a", encoding="utf-8") as f:
    f.write("probe\\n")
if not answers:
    time.sleep(30)
print(json.dumps({"event": "probe", "electronVersion": "1.0.0", "chromeVersion": "1",
                  "mediabunnyVersion": "1.0.0", "encoders": {"avc": True, "vp9": True}}), flush=True)
"""
"""A probe that counts its starts in `calls` and answers only if `open` was there first (killed otherwise)."""


def _probe_starts(folder: Path) -> int:
    """How many gated probes have counted their start. The file alone says nothing: it is there, still
    empty, before the first one has written to it."""
    calls = folder / "calls"
    return calls.read_text(encoding="utf-8").count("probe\n") if calls.exists() else 0


def _wait_for(condition: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline, what
        time.sleep(0.01)


def test_a_probe_waiting_for_another_does_not_start_after_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """callers behind the running probe give up with it instead of starting Electron again."""
    script = tmp_path / "gated.py"
    script.write_text(GATED_PROBE, encoding="utf-8")
    plugin = WebCodecsRender(Runtime(electron=Path(sys.executable), entry=script))
    waiting = threading.Semaphore(0)

    class SpyLock:
        """The probe lock, telling when a caller is about to wait for it."""

        def __init__(self) -> None:
            self._lock = threading.Lock()

        def __enter__(self) -> None:
            waiting.release()
            self._lock.acquire()

        def __exit__(self, *exc: object) -> None:
            self._lock.release()

    monkeypatch.setattr(plugin, "_probe_lock", SpyLock())
    caplog.set_level(logging.INFO)
    results: list[Any] = []
    threads = [threading.Thread(target=lambda: results.append(plugin.health())) for _ in range(3)]
    for thread in threads:
        thread.start()
    for _ in threads:
        assert waiting.acquire(timeout=10)
    _wait_for(lambda: _probe_starts(tmp_path) == 1, "the first probe did not start")
    try:
        plugin.close()
        for thread in threads:
            thread.join(5)
        assert not any(thread.is_alive() for thread in threads), "a waiting probe started after close()"
    finally:
        # Without the fix the waiting callers have started probes of their own: end those too.
        while any(thread.is_alive() for thread in threads):
            plugin.close()
            time.sleep(0.05)
    assert _probe_starts(tmp_path) == 1
    assert [r.status for r in results] == [HealthStatus.UNAVAILABLE] * 3
    events = [r.getMessage() for r in caplog.records if r.name == "komadirector.events"]
    assert events.count("render.probe.skipped reason=closed") == 2, events

    # Only the callers from before close() give up: the plugin still works after an unload.
    (tmp_path / "open").touch()
    assert plugin.health().status is HealthStatus.OK


def test_unload_does_not_leave_the_stopped_probe_as_the_plugin_state(tmp_path: Path) -> None:
    """the answer of a probe that unload stopped is not shown for the cache's 30 s."""
    script = tmp_path / "gated.py"
    script.write_text(GATED_PROBE, encoding="utf-8")
    registry = PluginRegistry()
    registry.load_builtin([lambda: WebCodecsRender(Runtime(electron=Path(sys.executable), entry=script))])
    config = ApiConfig(token="t", allowed_hosts=["testserver"])
    with TestClient(create_app(config, CoreState(plugins=registry))) as client:
        client.headers["Authorization"] = "Bearer t"
        url = "/plugins/render.webcodecs"
        listed: list[Any] = []
        reader = threading.Thread(target=lambda: listed.append(client.get(url).json()))
        reader.start()
        _wait_for(lambda: _probe_starts(tmp_path) == 1, "the probe did not start")
        (tmp_path / "open").touch()  # the next probe answers; the running one has already looked
        unloaded = client.post(f"{url}/unload", headers={"X-Project-Opening": "none"})
        assert unloaded.status_code == 200, unloaded.text
        reader.join(10)
        assert listed[0]["unavailableReason"] is None  # unknown, not "was stopped"
        assert client.get(url).json()["unavailableReason"] is None
        # Asked again. The read above waits only 3 s for a probe, so a slow one may not have started yet.
        _wait_for(lambda: _probe_starts(tmp_path) == 2, "no probe after the unload")


def test_a_probe_folder_that_cannot_be_removed_is_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """a leftover profile folder is a warning, and the probe's answer still counts."""
    folder = tmp_path / "probe-folder"
    folder.mkdir()
    monkeypatch.setattr("tempfile.mkdtemp", lambda prefix: str(folder))
    unlink = os.unlink

    def locked(path: Any, *args: Any, **kwargs: Any) -> None:
        if Path(path).name == "Local State":  # what fake_runtime.py writes into the profile
            raise PermissionError(13, "in use", str(path))
        unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", locked)
    caplog.set_level(logging.INFO)
    assert WebCodecsRender(FAKE).health().status is HealthStatus.OK
    events = [r for r in caplog.records if "render.probe.cleanup-failed" in r.getMessage()]
    assert len(events) == 1, caplog.text
    assert events[0].levelno == logging.WARNING
    assert "error=PermissionError" in events[0].getMessage()
    # The path names the user's folders: diagnostic mode only.
    assert str(folder) not in events[0].getMessage()
    raw = [r for r in caplog.records if str(folder) in r.getMessage()]
    assert raw and all(getattr(r, "raw", False) for r in raw)


# ------------------------------------------------------------------ the real runtime


def _boxes(data: bytes, start: int = 0, end: int | None = None) -> Iterator[tuple[bytes, int, int]]:
    """(type, payload start, box end) of the MP4 boxes in data[start:end]."""
    end = len(data) if end is None else end
    while start + 8 <= end:
        size, kind = struct.unpack(">I4s", data[start : start + 8])
        header = 8
        if size == 1:
            size = struct.unpack(">Q", data[start + 8 : start + 16])[0]
            header = 16
        elif size == 0:
            size = end - start
        yield kind, start + header, start + size
        start += size


def _find(data: bytes, path: list[bytes], start: int = 0, end: int | None = None) -> tuple[int, int]:
    for kind, payload, box_end in _boxes(data, start, end):
        if kind == path[0]:
            return (payload, box_end) if len(path) == 1 else _find(data, path[1:], payload, box_end)
    raise AssertionError(f"no {path[0]!r} box")


def mp4_video(path: Path) -> tuple[int, int, int, str]:
    """(width, height, sample count, sample entry) of the first track."""
    data = path.read_bytes()
    assert data[4:8] == b"ftyp"
    tkhd, _ = _find(data, [b"moov", b"trak", b"tkhd"])
    width, height = struct.unpack(">II", data[tkhd + 76 : tkhd + 84])  # version 0, 16.16 fixed point
    stbl = [b"moov", b"trak", b"mdia", b"minf", b"stbl"]
    stsz, _ = _find(data, [*stbl, b"stsz"])
    count = struct.unpack(">I", data[stsz + 8 : stsz + 12])[0]
    stsd, _ = _find(data, [*stbl, b"stsd"])
    entry = data[stsd + 12 : stsd + 16].decode("ascii")
    return width >> 16, height >> 16, count, entry


def export_twice(client: TestClient, tmp_path: Path) -> tuple[int, list[dict[str, Any]]]:
    """Exports a new project of two cuts twice at half its frame rate, never from the cache.

    Returns the frames its videos must have, and the two finished jobs.
    """
    client.headers["Authorization"] = "Bearer t"
    folder = tmp_path / "project"
    store.create(folder, ProjectSettings(width=90, height=160, fps=10))
    files = []
    for name, size, color in (("wide", (120, 60), (200, 40, 40)), ("tall", (50, 130), (40, 40, 200))):
        files.append(tmp_path / f"{name}.png")
        Image.new("RGB", size, color).save(files[-1])

    def post(url: str, body: Any) -> Any:
        r = client.post(url, json=body)
        assert r.status_code == 200, r.text
        return r.json()

    # The app refuses a change that names no project opening (428): name none, then the opened one.
    client.headers["X-Project-Opening"] = "none"
    client.headers["X-Project-Opening"] = post("/project/open", {"folder": str(folder)})["opening"]
    post("/cuts/import", {"files": [str(f) for f in files]})
    timeline = post("/timeline/build", {"folder": str(folder)})["project"]["timeline"]
    lengths = [item["durationFrames"] for item in timeline]
    # the whole video keeps its time, rounded once. Two odd lengths tell that from rounding each
    # item by itself, which is one frame longer here.
    assert len(lengths) == 2 and all(length % 2 for length in lengths), lengths
    frames = sum(lengths) // 2  # 10 fps to 5 fps; the sum of two odd lengths is even
    jobs = []
    for _ in range(2):
        body = {"folder": str(folder), "pluginId": "render.webcodecs", "fps": 5, "useCache": False}
        job = post("/timeline/export", body)
        deadline = time.monotonic() + 120
        while job["state"] not in ("succeeded", "failed", "cancelled"):
            assert time.monotonic() < deadline, "the export did not finish in time"
            time.sleep(0.05)
            job = client.get(f"/jobs/{job['id']}").json()
        assert job["state"] == "succeeded", job["error"]
        jobs.append(job)
    return frames, jobs


def test_an_export_at_another_frame_rate_keeps_the_whole_time(tmp_path: Path) -> None:
    """what the real render below expects, checked without Electron, so also in CI's core job."""
    registry = PluginRegistry()
    registry.load_builtin([lambda: WebCodecsRender(FAKE)])
    config = ApiConfig(token="t", allowed_hosts=["testserver"])
    with TestClient(create_app(config, CoreState(plugins=registry))) as client:
        frames, jobs = export_twice(client, tmp_path)
        records = [client.get(f"/runs/{job['id']}").json() for job in jobs]
    assert [record["data"]["frames"] for record in records] == [frames, frames]


def test_real_render_through_the_core_api(tmp_path: Path) -> None:
    runtime = find_runtime()
    if isinstance(runtime, str):
        pytest.skip(runtime)
    with TestClient(create_app(ApiConfig(token="t", allowed_hosts=["testserver"]))) as client:
        frames, jobs = export_twice(client, tmp_path)
        record = client.get(f"/runs/{jobs[-1]['id']}").json()
    outputs = [tmp_path / "project" / job["outputs"][0] for job in jobs]
    assert record["data"]["encoder"] == "webcodecs"
    assert record["data"]["codec"].startswith("avc1.")
    width, height, count, entry = mp4_video(outputs[0])
    assert (width, height, count, entry) == (90, 160, frames, "avc1")  # fps 5: the time is kept
    # Software H.264 on one machine: the same input gives the same bytes.
    digests = {hashlib.sha256(p.read_bytes()).hexdigest() for p in outputs}
    assert len(digests) == 1
