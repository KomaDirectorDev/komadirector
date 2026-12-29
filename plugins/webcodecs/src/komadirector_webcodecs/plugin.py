"""`render.webcodecs`: the default desktop render plugin (FR-17).

The plugin is a thin process wrapper. The renderer is TypeScript in `app/render-webcodecs/`: an
offscreen Electron process (never shown, never focusable) that draws every frame on a Canvas 2D
with the drawing code the Timeline preview uses (`@komadirector/timeline-frame`), encodes it with
WebCodecs and writes MP4 or WebM with Mediabunny (MPL-2.0, unmodified).

The plugin writes a request file, starts `electron <entry> --request <file> --profile <dir>
--parent-pid <pid>` with a minimal environment (the runtime exits once this process is gone),
turns the JSON lines the runtime prints into progress, and on cancel creates the request's cancel
file (Electron's main process cannot read a piped stdin on Windows), killing the runtime if it
does not stop in time or stops reporting progress. The request, the cancel file
and the Chromium profile live in one temporary directory that is removed after the process exits.
`health()` runs `electron <entry> --probe` once and reports the plugin unavailable when the
runtime cannot encode H.264. Protocol: `app/render-webcodecs/src/protocol.ts`.

It reads render timeline v1 and v2 (`timeline_v2`): v2 clips are decoded by the runtime, GIF and
WebP with ImageDecoder, MP4 and WebM with Mediabunny, and drawn by their fit, region, backdrop and
retime with the same drawing code as the Timeline preview.
"""

from __future__ import annotations

import collections
import contextlib
import json
import logging
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, Literal

from komadirector import logs
from komadirector.plugins import (
    CLIP_CAPABILITIES,
    TIMELINE_V2,
    Health,
    HealthStatus,
    Job,
    ModelLicence,
    Progress,
    RenderInput,
    Result,
    Role,
    load_render_timeline,
)
from pydantic import BaseModel, ConfigDict, Field, JsonValue

logger = logging.getLogger(__name__)

ELECTRON_ENV = "KOMADIRECTOR_WEBCODECS_ELECTRON"
"""Environment variable: the Electron executable that runs the renderer."""
ENTRY_ENV = "KOMADIRECTOR_WEBCODECS_ENTRY"
"""Environment variable: the renderer's main script (`app/render-webcodecs/dist/main.cjs`)."""

REQUEST_VERSION = 1
CANCEL_GRACE_SEC = 10.0
"""How long the runtime may take to stop after the cancel file appears before it is killed."""
START_TIMEOUT_SEC = 60.0
"""How long the runtime may take to print its first line (and a probe to finish)."""
STALL_TIMEOUT_SEC = 120.0
"""How long a started render may go without an event before it is killed."""
STDERR_LINES = 200

CONTAINERS = {"avc": "mp4", "vp9": "webm"}


class WebCodecsSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    codec: Literal["avc", "vp9"] = Field(
        "avc",
        description=(
            "avc: H.264 in MP4, plays almost everywhere (default). "
            "vp9: VP9 in WebM, a royalty-free codec; some editors and phones do not play it."
        ),
    )
    hardware_acceleration: Literal["prefer-software", "prefer-hardware"] = Field(
        "prefer-software",
        description=(
            "prefer-software: CPU only; with H.264 the same timeline gives the same file again "
            "on this machine (default). "
            "prefer-hardware: use the GPU's encoder when there is one; can be faster, but the bytes "
            "depend on the GPU and its driver."
        ),
    )
    bitrate_kbps: int = Field(
        8000,
        ge=200,
        le=100_000,
        description="Target bitrate in kbit/s (8000 suits 1080x1920 at 30 fps).",
    )
    keyframe_interval_sec: float = Field(
        2.0,
        gt=0,
        le=10,
        description="Seconds between key frames; shorter seeks faster in editors but makes a larger file.",
    )


@dataclass(frozen=True)
class Runtime:
    electron: Path
    entry: Path


def _checkout_app() -> Path:
    # plugins/webcodecs/src/komadirector_webcodecs/plugin.py -> the checkout's app/ folder
    return Path(__file__).resolve().parents[4] / "app"


def find_runtime(env: dict[str, str] | None = None) -> Runtime | str:
    """The Electron executable and renderer entry, or why they cannot be found.

    The environment variables win; otherwise the development checkout's `app/` folder is used
    (`npm ci` and `npm run build` in `app/`).
    """
    env = dict(os.environ) if env is None else env
    app = _checkout_app()
    entry = Path(env[ENTRY_ENV]) if env.get(ENTRY_ENV) else app / "render-webcodecs" / "dist" / "main.cjs"
    if env.get(ELECTRON_ENV):
        electron = Path(env[ELECTRON_ENV])
    else:
        package = app / "node_modules" / "electron"
        try:
            electron = package / "dist" / (package / "path.txt").read_text(encoding="utf-8").strip()
        except OSError:
            electron = package / "dist" / "electron"
    if not electron.is_file():
        return (
            f"Electron not found at {electron}. Run `npm ci` in app/ "
            f"(then `node node_modules/electron/install.js`), or set {ELECTRON_ENV}."
        )
    if not entry.is_file():
        return (
            f"Render runtime not built: {entry} is missing. Run `npm run build` in app/, or set {ENTRY_ENV}."
        )
    return Runtime(electron=electron, entry=entry)


def _command(runtime: Runtime, *args: str | Path) -> list[str]:
    # Linux CI containers have no setuid sandbox helper. Elsewhere Chromium keeps its sandbox.
    no_sandbox = sys.platform.startswith("linux") and bool(os.environ.get("CI"))
    sandbox = ["--no-sandbox"] if no_sandbox else []
    return [str(runtime.electron), *sandbox, str(runtime.entry), *map(str, args)]


ENVIRONMENT_KEEP = frozenset(
    {
        # Windows
        "SYSTEMROOT",
        "WINDIR",
        "SYSTEMDRIVE",
        "COMSPEC",
        "PATHEXT",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "LOCALAPPDATA",
        "APPDATA",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
        # everywhere
        "PATH",
        "HOME",
        "TEMP",
        "TMP",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        # Linux displays (a CI runner's xvfb)
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "XAUTHORITY",
        "XDG_RUNTIME_DIR",
        "DBUS_SESSION_BUS_ADDRESS",
    }
)
"""What the runtime gets from the core's environment: no API token, no NODE_OPTIONS, no secrets."""


def _environment() -> dict[str, str]:
    keep = {name.upper() for name in ENVIRONMENT_KEEP}
    return {name: value for name, value in os.environ.items() if name.upper() in keep}


@dataclass(frozen=True)
class Probe:
    """What `electron <entry> --probe` reported."""

    electron_version: str
    chrome_version: str
    mediabunny_version: str
    encoders: dict[str, bool]


NON_TEXT_MESSAGE = "(a non-text message, not shown)"
"""What a runtime error event shows instead of a `message` that is not text."""


def _runtime_message(value: object, missing: str) -> str:
    """The `message` of a runtime error event, safe to keep: text as `logs.retained_text`
    keeps it, `missing` when there is none, `NON_TEXT_MESSAGE` for anything else, never its
    `str()` (an object could carry a credential the redactor's line rules would not see whole)."""
    if value is None:
        return missing
    if not isinstance(value, str):
        return NON_TEXT_MESSAGE
    return logs.retained_text(value) or missing


def _read_text(stream: IO[str], into: list[str]) -> None:
    """Drain `stream` into `into` on a daemon thread so a full pipe never blocks the child."""
    try:
        into.append(stream.read())
    except OSError:
        return


PROBE_STOPPED = "the render runtime probe was stopped"
"""The answer of a probe that `close()` ended or kept from starting."""


def _remove_probe_folder(folder: Path) -> None:
    """Remove a probe's temporary folder; what cannot be removed is logged and left.

    Never raises: the probe's answer does not depend on it. On Windows a Chromium process that is
    still ending can hold files of the profile. `TemporaryDirectory(ignore_cleanup_errors=True)` is no
    help: in Python 3.12 its handler still calls `os.chmod`, which raises PermissionError then.
    """
    errors: list[BaseException] = []
    shutil.rmtree(folder, onexc=lambda _function, _path, e: errors.append(e))
    # A file that went away by itself meanwhile is an error too, but leaves nothing behind.
    if not errors or not os.path.lexists(folder):
        return
    # The first error is the cause; later ones are its folders, which are not empty.
    logs.log_event(
        logging.WARNING,
        "render.probe.cleanup-failed",
        source="render",
        error=type(errors[0]).__name__,
        count=len(errors),
    )
    # The path names the user's folders: diagnostic mode only.
    logger.warning("render probe folder %s was not removed: %s", folder, errors[0], extra={"raw": True})


def _probe_runtime(
    runtime: Runtime,
    *,
    stop: threading.Event | None = None,
    on_process: Callable[[subprocess.Popen[str] | None], None] | None = None,
) -> Probe | str:
    """Run `electron <entry> --probe` with `--parent-pid` and optional cancellation."""
    if stop is not None and stop.is_set():
        return PROBE_STOPPED
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []
    stopped = False
    timed_out = False
    tmp = Path(tempfile.mkdtemp(prefix="komadirector-webcodecs-"))
    try:
        try:
            proc = subprocess.Popen(
                _command(
                    runtime,
                    "--probe",
                    "--profile",
                    tmp / "profile",
                    # Stop the probe if the core exits or is killed so no Chromium process outlives it.
                    "--parent-pid",
                    str(os.getpid()),
                ),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=_environment(),
                creationflags=flags,
            )
        except OSError as e:
            logs.log_event(
                logging.WARNING, "render.probe.spawn-failed", source="render", error=type(e).__name__
            )
            logger.warning("render probe %s: %s", runtime.electron, e, extra={"raw": True})
            return f"cannot start Electron ({runtime.electron}): {e}"
        if on_process is not None:
            on_process(proc)
        logs.log_event(
            logging.INFO,
            "render.probe.started",
            source="render",
            pid=proc.pid,
            parent_pid=os.getpid(),
        )
        assert proc.stdout and proc.stderr
        readers = [
            threading.Thread(target=_read_text, args=(proc.stdout, stdout_chunks), daemon=True),
            threading.Thread(target=_read_text, args=(proc.stderr, stderr_chunks), daemon=True),
        ]
        for reader in readers:
            reader.start()
        deadline = time.monotonic() + START_TIMEOUT_SEC
        try:
            while True:
                if stop is not None and stop.is_set():
                    stopped = True
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                wait = min(0.05, remaining) if stop is not None else remaining
                try:
                    proc.wait(timeout=wait)
                    break
                except subprocess.TimeoutExpired:
                    continue
            if stop is not None and stop.is_set():
                stopped = True
        finally:
            if proc.poll() is None:
                with contextlib.suppress(OSError):
                    proc.kill()
                with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                    proc.wait(timeout=0.5)
            if on_process is not None:
                on_process(None)
            join_timeout = 0.2 if stopped or timed_out else 2.0
            for reader in readers:
                reader.join(timeout=join_timeout)
        logs.log_event(
            logging.INFO,
            "render.probe.exited",
            source="render",
            pid=proc.pid,
            code=proc.returncode,
            stopped=stopped,
            timed_out=timed_out,
        )
    finally:
        _remove_probe_folder(tmp)
    if stopped:
        return PROBE_STOPPED
    if timed_out:
        return f"the render runtime did not answer within {START_TIMEOUT_SEC:.0f} s"
    stdout_text = "".join(stdout_chunks)
    stderr_text = "".join(stderr_chunks)
    for line in stdout_text.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get("event") == "probe":
            encoders = event.get("encoders")
            return Probe(
                electron_version=str(event.get("electronVersion")),
                chrome_version=str(event.get("chromeVersion")),
                mediabunny_version=str(event.get("mediabunnyVersion")),
                encoders={k: v is True for k, v in encoders.items()} if isinstance(encoders, dict) else {},
            )
        if isinstance(event, dict) and event.get("event") == "error":
            # The runtime's own text, kept like its stderr: notes or redacted, never raw.
            return f"the render runtime failed: {_runtime_message(event.get('message'), '(no message)')}"
    kept: list[str] = []
    for line in stderr_text.splitlines():
        logs.keep_child_line(kept, line)  # redacted as kept: it becomes the health message
    detail = kept[-1:] or [f"exit code {proc.returncode}"]
    return f"the render runtime did not report its encoders ({detail[0]})"


def probe_runtime(runtime: Runtime, *, stop: threading.Event | None = None) -> Probe | str:
    """Ask the runtime for its versions and encoders, or say why it could not answer.

    Args:
        runtime: The Electron executable and renderer entry script to run.
        stop: Optional event that stops an in-flight probe early (core shutdown or unload).

    Returns:
        The decoded `Probe` result, or an error message explaining why probing failed or stopped.
    """
    return _probe_runtime(runtime, stop=stop)


def _read_lines(stream: IO[str], into: queue.Queue[str | None]) -> None:
    for line in stream:
        into.put(line)
    into.put(None)


def _tail(stream: IO[str], into: collections.deque[str]) -> None:
    """Keeps the runtime's stderr for the failure message and logs it as raw child lines (diagnostic
    mode only). Both go through the core's child-line policy (docs/logging.md): an oversized
    line, a continuation line or one with nested escaped quotes is replaced by a note."""
    for line in stream:
        logs.keep_child_line(into, line)
        logs.log_child_line(logger, "render", line)


class WebCodecsRender:
    """Renders a render timeline (v1, or v2 with clips) to H.264 MP4 (or VP9 WebM) in an offscreen
    Electron process."""

    id = "render.webcodecs"
    version = "0.2.0"
    role = Role.RENDER
    model_licence = ModelLicence(status="none")
    capabilities = frozenset({"video_out", TIMELINE_V2, *CLIP_CAPABILITIES.values()})
    settings_schema: type[BaseModel] = WebCodecsSettings
    uses_seed = False
    resource = "render"
    """Renders use every CPU core: one at a time (the queue's pool for unknown names holds one)."""

    def __init__(self, runtime: Runtime | None = None) -> None:
        self._runtime = runtime
        self._probes: dict[Runtime, Probe | str] = {}
        self._probe_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._probe_stops: set[threading.Event] = set()
        self._probe_procs: set[subprocess.Popen[str]] = set()
        self._closes = 0
        """Counts `close()` calls: a probe asked for before one does not start after it."""

    def _find(self) -> Runtime | str:
        return self._runtime if self._runtime is not None else find_runtime()

    def _probe(self, runtime: Runtime) -> Probe | str:
        """`probe_runtime`, once per runtime: it starts Electron.

        Callers wait here while another one probes. When `close()` comes meanwhile, they give up like
        the running probe instead of starting Electron after it; later callers probe again.
        """
        with self._state_lock:
            closes = self._closes
        with self._probe_lock:
            if runtime in self._probes:
                return self._probes[runtime]
            stop = threading.Event()
            tracked: list[subprocess.Popen[str] | None] = [None]

            def on_process(proc: subprocess.Popen[str] | None) -> None:
                with self._state_lock:
                    prev = tracked[0]
                    if prev is not None:
                        self._probe_procs.discard(prev)
                    tracked[0] = proc
                    if proc is not None:
                        self._probe_procs.add(proc)

            with self._state_lock:
                # Checked together with registering `stop`: a close() from here on sets it.
                closed = self._closes != closes
                if not closed:
                    self._probe_stops.add(stop)
            if closed:
                logs.log_event(logging.INFO, "render.probe.skipped", source="render", reason="closed")
                return PROBE_STOPPED
            try:
                result = _probe_runtime(runtime, stop=stop, on_process=on_process)
            finally:
                with self._state_lock:
                    self._probe_stops.discard(stop)
                    if tracked[0] is not None:
                        self._probe_procs.discard(tracked[0])
            if not stop.is_set():
                self._probes[runtime] = result
            return result

    def close(self) -> None:
        """Stop any in-flight runtime probe so shutdown or unload leaves no Electron process behind.

        Callers already waiting for that probe do not start one of their own afterwards. Safe to call
        while another thread is inside `health()`; a stopped probe is not cached, so a later call
        after unload probes again cleanly.
        """
        with self._state_lock:
            self._closes += 1
            stops = list(self._probe_stops)
            procs = list(self._probe_procs)
            for stop in stops:
                stop.set()
        for proc in procs:
            if proc.poll() is None:
                with contextlib.suppress(OSError):
                    proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                proc.wait(timeout=0.5)
        if stops or procs:
            logs.log_event(logging.INFO, "render.probe.stopped", source="render", count=len(procs))

    def health(self) -> Health:
        found = self._find()
        if isinstance(found, str):
            return Health(status=HealthStatus.UNAVAILABLE, message=found)
        probe = self._probe(found)
        if isinstance(probe, str):
            return Health(status=HealthStatus.UNAVAILABLE, message=probe)
        if not probe.encoders.get("avc"):
            return Health(
                status=HealthStatus.UNAVAILABLE,
                message=f"this Electron ({probe.electron_version}) cannot encode H.264 in software",
            )
        vp9 = "" if probe.encoders.get("vp9") else "; VP9 unavailable"
        return Health.ok(
            f"Electron {probe.electron_version}, Mediabunny {probe.mediabunny_version}"
            f" at {found.electron}{vp9}"
        )

    def cache_tag(self) -> str:
        """The runtime's Electron and Mediabunny versions: a new runtime renders again."""
        found = self._find()
        if isinstance(found, str):
            return ""
        probe = self._probe(found)
        if isinstance(probe, str):
            return ""
        return f"electron {probe.electron_version}, mediabunny {probe.mediabunny_version}"

    def run(self, job: Job, settings: WebCodecsSettings, progress: Progress) -> Result:
        """Render the timeline through the WebCodecs runtime."""
        assert isinstance(job.input, RenderInput)
        inp = job.input
        if inp.width % 2 or inp.height % 2:
            return Result.failure(
                f"width and height must be even for 4:2:0 video, got {inp.width}x{inp.height}"
            )
        found = self._find()
        if isinstance(found, str):
            return Result.failure(found)
        try:
            timeline = load_render_timeline(inp.timeline)
        except (OSError, ValueError) as e:
            return Result.failure(f"cannot read the render timeline: {e}")
        frames = sum(item.duration_frames for item in timeline.items)
        output = job.output_dir / f"video.{CONTAINERS[settings.codec]}"
        request = {
            "version": REQUEST_VERSION,
            "timeline": str(inp.timeline),
            "output": str(output),
            "width": inp.width,
            "height": inp.height,
            "fps": inp.fps,
            "codec": settings.codec,
            "hardwareAcceleration": settings.hardware_acceleration,
            "bitrate": settings.bitrate_kbps * 1000,
            "keyFrameIntervalSec": settings.keyframe_interval_sec,
        }
        started = time.monotonic()
        # The request lives outside output_dir: that folder holds only the outputs.
        with tempfile.TemporaryDirectory(prefix="komadirector-webcodecs-") as tmp:
            request_file = Path(tmp) / "request.json"
            request["cancelFile"] = str(Path(tmp) / "cancel")
            request_file.write_text(json.dumps(request), encoding="utf-8")
            outcome = self._render(found, request_file, frames, progress)
            # Leaving the block removes the request, the cancel file and Electron's profile.
        progress.check_cancelled()
        if isinstance(outcome, str):
            return Result.failure(outcome)
        if not output.is_file():
            return Result.failure(f"the renderer reported success but wrote no {output.name}")
        if outcome.get("frames") != frames:
            output.unlink(missing_ok=True)
            return Result.failure(f"the renderer wrote {outcome.get('frames')} frames, expected {frames}")
        data: dict[str, JsonValue] = {
            key: outcome[key]
            for key in (
                "encoder",
                "codec",
                "container",
                "hardwareAcceleration",
                "colorSpace",
                "electronVersion",
                "chromeVersion",
                "mediabunnyVersion",
                "frames",
                "width",
                "height",
                "fps",
                "bytes",
            )
            if key in outcome
        }
        data["elapsedSec"] = round(time.monotonic() - started, 3)
        model = (
            f"electron {outcome.get('electronVersion')} webcodecs {outcome.get('codec')} "
            f"({settings.hardware_acceleration}), mediabunny {outcome.get('mediabunnyVersion')}"
        )
        return Result.success([output], data=data, model=model)

    def _render(
        self, runtime: Runtime, request: Path, frames: int, progress: Progress
    ) -> dict[str, Any] | str:
        """Run the runtime. Returns the `done` event, or an error message."""
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.Popen(
                _command(
                    runtime,
                    "--request",
                    request,
                    "--profile",
                    request.with_name("profile"),
                    # The runtime stops when this process is gone: a core killed at quit or in a
                    # crash leaves no render running.
                    "--parent-pid",
                    str(os.getpid()),
                ),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=_environment(),
                creationflags=flags,
            )
        except OSError as e:
            # A typed event by default; the path and the OS message name the user's folders, so they
            # are diagnostic mode only.
            logs.log_event(
                logging.WARNING, "render.runtime.spawn-failed", source="render", error=type(e).__name__
            )
            logger.warning("render runtime %s: %s", runtime.electron, e, extra={"raw": True})
            return f"cannot start Electron ({runtime.electron}): {e}"
        logs.log_event(
            logging.INFO,
            "render.runtime.started",
            source="render",
            pid=proc.pid,
            parent_pid=os.getpid(),
            frames=frames,
        )
        assert proc.stdout and proc.stderr
        cancel_file = request.with_name("cancel")
        lines: queue.Queue[str | None] = queue.Queue()
        stderr: collections.deque[str] = collections.deque(maxlen=STDERR_LINES)
        readers = [
            threading.Thread(target=_read_lines, args=(proc.stdout, lines), daemon=True),
            threading.Thread(target=_tail, args=(proc.stderr, stderr), daemon=True),
        ]
        for reader in readers:
            reader.start()

        done: dict[str, Any] | None = None
        error: str | None = None
        heard = False
        cancel_deadline: float | None = None
        start_deadline = time.monotonic() + START_TIMEOUT_SEC
        last_event = time.monotonic()
        try:
            while True:
                if progress.cancelled and cancel_deadline is None:
                    cancel_deadline = time.monotonic() + CANCEL_GRACE_SEC
                    cancel_file.touch()
                now = time.monotonic()
                stalled = heard and now - last_event > STALL_TIMEOUT_SEC
                if (
                    (cancel_deadline is not None and now > cancel_deadline)
                    or (not heard and now > start_deadline)
                    or stalled
                ):
                    if cancel_deadline is None and error is None:
                        error = (
                            f"the renderer reported no progress for {STALL_TIMEOUT_SEC:.0f} s"
                            if stalled
                            else f"Electron did not start within {START_TIMEOUT_SEC:.0f} s"
                        )
                    proc.kill()
                try:
                    line = lines.get(timeout=0.1)
                except queue.Empty:
                    continue
                if line is None:
                    break
                heard = True
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    logs.keep_child_line(stderr, line)  # Chromium logging on stdout
                    continue
                if not isinstance(event, dict):
                    continue
                last_event = time.monotonic()
                kind = event.get("event")
                if kind == "progress" and isinstance(event.get("frame"), int):
                    progress.report(event["frame"] / max(1, frames), f"frame {event['frame']}/{frames}")
                elif kind == "done":
                    done = event
                elif kind == "error":
                    # Kept like stderr: it becomes the job error.
                    error = _runtime_message(event.get("message"), "render failed")
        finally:
            if proc.poll() is None:
                try:
                    proc.wait(timeout=CANCEL_GRACE_SEC)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            for reader in readers:
                reader.join(timeout=2)
        logs.log_event(
            logging.INFO, "render.runtime.exited", source="render", pid=proc.pid, code=proc.returncode
        )
        if progress.cancelled:
            return "cancelled"
        if done is not None and proc.returncode == 0:
            return done
        detail = "\n".join(stderr).strip()
        message = error or f"the renderer exited with code {proc.returncode}"
        return f"{message}\n{detail}" if detail and error is None else message
