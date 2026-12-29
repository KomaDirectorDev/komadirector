"""Serve one plugin over the remote plugin protocol (wire versions 1 and 2).

    # Set MY_PLUGIN_TOKEN in the server environment before starting.
    app = create_plugin_server(MyPlugin(), token_env="MY_PLUGIN_TOKEN")
    uvicorn.run(
        app, host="0.0.0.0", port=8700, ssl_certfile="cert.pem", ssl_keyfile="key.pem"
    )

Routes (`Authorization: Bearer <token>` on every route when a token is configured):

    GET  /describe                 the plugin description (wire.describe); keeps `wireVersion: "1"`
                                   for backward compatibility with older v1-only clients and advertises
                                   `wireVersions: ["1", "2"]` for negotiation
    GET  /health                   {"status", "message"}
    POST /validate                 {"settings"} -> {"ok", "settings", "issues"}
    POST /jobs                     v1 (application/json): {"job", "settings", "files": {key: base64}}
                                   v2 (multipart/form-data): field `payload` = JSON {"job", "settings"},
                                     file parts `files` (filename = key) -> {"jobId"}
    GET  /jobs/{id}                {"state", "progress", "message", "result", "error"}; state is
                                   running | succeeded | failed | cancelled.
                                   v1: `result.files` holds [{"name", "base64"}]
                                   v2: `result.files` holds [{"index", "name", "size", "url"}]
    GET  /jobs/{id}/outputs/{i}    v2: streamed binary output file i (confined to job output dir)
    POST /jobs/{id}/cancel
    DELETE /jobs/{id}              forget the job and its files (deferred until active downloads close)

Workflow editing (when the plugin is `WorkflowEditable`): `GET /workflow`, `POST /workflow/nodes`,
`/workflow/validate`, `/workflow/apply`, `/workflow/create`, `/workflow/revert`, `GET /workflow/safety`.
When the plugin's writes compare an expected base (`supports_conditional_workflow_write`), the server
also advertises `workflow_conditional_write` and the write routes take `expected` and `operationKey`:
under one server-wide mutation lock it compares the base, writes, and records the outcome under the
key, so a repeated key replays the recorded result and `POST /workflow/operations/{key}/resolve`
answers `committed` (with the result) or `not_applied` (and refuses that key from then on). A refusal
made before anything was written answers 400, or 409 with `{"detail": {"code": "base_changed" |
"operation_fenced" | "operation_key_reused", "message": ...}}`. Outcomes are kept for the last
`MAX_WORKFLOW_OUTCOMES` keys, in memory like the server-mode pack revisions they describe.

`job_timeout_sec` (default 1800 s; pass `None` to disable) and `upload_timeout_sec` (default 300 s
per-chunk idle timeout; pass `None` to disable) apply to wire v2 jobs so wire v1 behaviour stays
unchanged and slow steady uploads to a remote GPU keep working.

The client in `runners.RemotePlugin` speaks this protocol. Remote plugins run where their files are
not shared with the core, so inputs and outputs travel in the requests.
"""

from __future__ import annotations

import asyncio
import base64
import collections
import hashlib
import hmac
import json
import logging
import os
import shutil
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Annotated, Any

from fastapi import Body, Depends, FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import MultipartParser, parse_options_header

from . import wire
from .contract import Cancelled, Plugin, Progress, Result, check_plugin
from .workflow import (
    WorkflowBase,
    WorkflowBaseChangedError,
    WorkflowEditable,
    WorkflowEditError,
    WorkflowWriteResult,
    is_workflow_editable,
    supports_conditional_write,
)

log = logging.getLogger(__name__)

MAX_WORKFLOW_OUTCOMES = 4096
"""How many keyed workflow write outcomes the server remembers (oldest forgotten first)."""

DEFAULT_MAX_FILE_BYTES = wire.DEFAULT_MAX_FILE_BYTES
DEFAULT_MAX_JOB_BYTES = wire.DEFAULT_MAX_JOB_BYTES
DEFAULT_MAX_FILES = 32
DEFAULT_JOB_TTL_SEC = 3600.0
DEFAULT_JOB_TIMEOUT_SEC = wire.DEFAULT_JOB_TIMEOUT_SEC
DEFAULT_UPLOAD_TIMEOUT_SEC = wire.DEFAULT_UPLOAD_TIMEOUT_SEC
MAX_PAYLOAD_JSON_BYTES = 1024 * 1024
MAX_PART_HEADER_BYTES = 16 * 1024
MAX_PART_HEADERS = 16
STREAM_CHUNK_BYTES = wire.STREAM_CHUNK_BYTES


@dataclass
class _RemoteJob:
    folder: Path
    wire_version: str = wire.WIRE_VERSION_V1
    cancel: threading.Event = field(default_factory=threading.Event)
    timed_out: bool = False
    state: str = "running"
    progress: float = 0.0
    message: str = ""
    result: dict[str, Any] | None = None
    error: str | None = None
    output_files: list[Path] = field(default_factory=list)
    finished_at: float | None = None
    timer: threading.Timer | None = None
    active_downloads: int = 0
    cleanup_pending: bool = False


class _UploadReject(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _safe_suffix(key: str) -> str:
    suffix = Path(key).suffix
    if any(sep in suffix for sep in ("/", "\\", "\x00")):
        return ""
    return suffix


class _ClosingFileIterator:
    """File chunk iterator whose `close()` and `__del__` always close the file and release the slot."""

    def __init__(
        self,
        fp: IO[bytes],
        on_close: Callable[[], None],
        chunk_size: int = STREAM_CHUNK_BYTES,
    ) -> None:
        self._fp = fp
        self._on_close = on_close
        self._chunk_size = chunk_size
        self._closed = False

    def __iter__(self) -> Iterator[bytes]:
        return self

    def __next__(self) -> bytes:
        if self._closed:
            raise StopIteration
        try:
            chunk = self._fp.read(self._chunk_size)
        except BaseException:
            self.close()
            raise
        if not chunk:
            self.close()
            raise StopIteration
        return chunk

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._fp.close()
        finally:
            self._on_close()

    def __del__(self) -> None:
        self.close()


def _check_content_length(request: Request, limit: int) -> None:
    raw = request.headers.get("content-length")
    if raw is None:
        return
    try:
        declared = int(raw)
    except ValueError:
        raise HTTPException(400, "bad job: invalid Content-Length header") from None
    if declared < 0:
        raise HTTPException(400, "bad job: invalid Content-Length header")
    if declared > limit:
        raise HTTPException(413, f"upload exceeds maximum body size ({declared} > {limit} bytes)")


async def _next_chunk(
    stream_iter: Any,
    idle_timeout_sec: float | None,
) -> bytes | None:
    try:
        if idle_timeout_sec is None:
            chunk: bytes = await stream_iter.__anext__()
            return chunk
        chunk = await asyncio.wait_for(stream_iter.__anext__(), timeout=idle_timeout_sec)
        return chunk
    except StopAsyncIteration:
        return None
    except TimeoutError:
        raise HTTPException(408, f"upload timed out after {idle_timeout_sec:g} s idle") from None


class _StreamingMultipartIngest:
    """Streams multipart `payload` + `files` parts directly to disk with live size/count caps."""

    def __init__(
        self,
        inputs: Path,
        *,
        max_file_bytes: int,
        max_job_bytes: int,
        max_files: int,
    ) -> None:
        self.inputs = inputs
        self.max_file_bytes = max_file_bytes
        self.max_job_bytes = max_job_bytes
        self.max_files = max_files

        self.local: dict[str, Path] = {}
        self._payload_chunks: list[bytes] = []
        self._payload_bytes = 0
        self._has_payload = False
        self._file_count = 0
        self._total_file_bytes = 0

        self._header_name = bytearray()
        self._header_value = bytearray()
        self._headers: dict[bytes, bytes] = {}
        self._part_header_bytes = 0
        self._part_header_count = 0
        self._part_open = False
        self._ended = False
        self._mode: str | None = None
        self._current_key = ""
        self._current_fp: IO[bytes] | None = None
        self._current_file_bytes = 0

    @property
    def completed(self) -> bool:
        return self._ended and not self._part_open

    def on_part_begin(self) -> None:
        self._header_name.clear()
        self._header_value.clear()
        self._headers.clear()
        self._part_header_bytes = 0
        self._part_header_count = 0
        self._part_open = True
        self._mode = None
        self._current_key = ""
        self._current_file_bytes = 0

    def on_header_field(self, data: bytes, start: int, end: int) -> None:
        self._part_header_bytes += end - start
        if self._part_header_bytes > MAX_PART_HEADER_BYTES:
            raise _UploadReject(400, f"bad job: multipart part headers exceed {MAX_PART_HEADER_BYTES} bytes")
        self._header_name.extend(data[start:end])

    def on_header_value(self, data: bytes, start: int, end: int) -> None:
        self._part_header_bytes += end - start
        if self._part_header_bytes > MAX_PART_HEADER_BYTES:
            raise _UploadReject(400, f"bad job: multipart part headers exceed {MAX_PART_HEADER_BYTES} bytes")
        self._header_value.extend(data[start:end])

    def on_header_end(self) -> None:
        self._part_header_count += 1
        if self._part_header_count > MAX_PART_HEADERS:
            raise _UploadReject(400, f"bad job: too many multipart part headers (>{MAX_PART_HEADERS})")
        self._headers[bytes(self._header_name).lower()] = bytes(self._header_value)
        self._header_name.clear()
        self._header_value.clear()

    def on_headers_finished(self) -> None:
        disposition = self._headers.get(b"content-disposition", b"")
        _, params = parse_options_header(disposition)
        name_raw = params.get(b"name")
        if not isinstance(name_raw, bytes):
            raise _UploadReject(400, "bad job: multipart part missing field name")
        field_name = name_raw.decode("utf-8", "replace")
        filename_raw = params.get(b"filename")

        if field_name == "payload" and filename_raw is None:
            if self._has_payload:
                raise _UploadReject(400, "bad job: duplicate 'payload' field")
            self._has_payload = True
            self._mode = "payload"
            return

        if field_name == "files":
            if not isinstance(filename_raw, bytes) or not filename_raw:
                raise _UploadReject(400, "bad job: uploaded file is missing a filename key")
            key = filename_raw.decode("utf-8", "replace")
            if key in self.local:
                raise _UploadReject(400, f"bad job: duplicate uploaded file key {key!r}")
            self._file_count += 1
            if self._file_count > self.max_files:
                raise _UploadReject(400, f"too many uploaded files ({self._file_count} > {self.max_files})")
            path = self.inputs / f"{self._file_count - 1}{_safe_suffix(key)}"
            self._current_fp = path.open("wb")
            self._current_key = key
            self.local[key] = path
            self._mode = "file"
            return

        raise _UploadReject(400, f"bad job: unexpected multipart field {field_name!r}")

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        chunk = data[start:end]
        if not chunk:
            return
        if self._mode == "payload":
            self._payload_bytes += len(chunk)
            if self._payload_bytes > MAX_PAYLOAD_JSON_BYTES:
                raise _UploadReject(413, f"payload field exceeds {MAX_PAYLOAD_JSON_BYTES} bytes")
            self._payload_chunks.append(chunk)
            return
        if self._mode == "file":
            assert self._current_fp is not None
            self._current_file_bytes += len(chunk)
            if self._current_file_bytes > self.max_file_bytes:
                raise _UploadReject(
                    413,
                    f"uploaded file {self._current_key!r} exceeds {self.max_file_bytes} bytes",
                )
            self._total_file_bytes += len(chunk)
            if self._total_file_bytes > self.max_job_bytes:
                raise _UploadReject(413, f"uploaded job files exceed {self.max_job_bytes} bytes")
            self._current_fp.write(chunk)

    def on_part_end(self) -> None:
        if self._current_fp is not None:
            self._current_fp.close()
            self._current_fp = None
        self._part_open = False
        self._mode = None

    def on_end(self) -> None:
        self._ended = True

    def close(self) -> None:
        if self._current_fp is not None:
            self._current_fp.close()
            self._current_fp = None

    def parse_payload(self) -> dict[str, Any]:
        if not self._has_payload:
            raise _UploadReject(400, "bad job: multipart upload requires a JSON string 'payload' field")
        try:
            body = json.loads(b"".join(self._payload_chunks).decode("utf-8"))
        except Exception as e:
            raise _UploadReject(400, f"bad job: invalid payload JSON: {e}") from None
        if not isinstance(body, dict):
            raise _UploadReject(400, "bad job: payload must be a JSON object")
        return body


def create_plugin_server(
    plugin: object,
    token: str | None = None,
    token_env: str | None = None,
    *,
    allow_unauthenticated: bool = False,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_job_bytes: int = DEFAULT_MAX_JOB_BYTES,
    max_files: int = DEFAULT_MAX_FILES,
    job_ttl_sec: float = DEFAULT_JOB_TTL_SEC,
    job_timeout_sec: float | None = DEFAULT_JOB_TIMEOUT_SEC,
    upload_timeout_sec: float | None = DEFAULT_UPLOAD_TIMEOUT_SEC,
    wire_versions: tuple[str, ...] = wire.REMOTE_WIRE_VERSIONS,
) -> FastAPI:
    """Build a FastAPI app with a bearer token from `token` or `token_env`.

    Use `allow_unauthenticated=True` only for in-process tests or loopback listeners.
    The ASGI host controls the bind address independently of this factory.
    """
    served: Plugin = check_plugin(plugin)
    if token is not None:
        if not token:
            raise ValueError("token must not be empty")
        secret: str | None = token
    elif token_env is not None:
        secret = os.environ.get(token_env)
        if not secret:
            raise ValueError(f"environment variable {token_env!r} is not set or empty")
    elif allow_unauthenticated:
        secret = None
    else:
        raise ValueError("a bearer token is required: pass token or token_env")

    enabled_versions = tuple(dict.fromkeys(wire_versions))
    if not enabled_versions or any(v not in wire.REMOTE_WIRE_VERSIONS for v in enabled_versions):
        raise ValueError(
            f"wire_versions must be a non-empty subset of {wire.REMOTE_WIRE_VERSIONS!r}, "
            f"got {wire_versions!r}"
        )
    if max_file_bytes <= 0 or max_job_bytes <= 0 or max_files <= 0:
        raise ValueError("max_file_bytes, max_job_bytes and max_files must be positive")
    if job_ttl_sec < 0:
        raise ValueError("job_ttl_sec must be non-negative")
    if job_timeout_sec is not None and job_timeout_sec <= 0:
        raise ValueError("job_timeout_sec must be positive when set")
    if upload_timeout_sec is not None and upload_timeout_sec <= 0:
        raise ValueError("upload_timeout_sec must be positive when set")

    jobs: dict[str, _RemoteJob] = {}
    lock = threading.Lock()
    max_encoded = 4 * -(-max_file_bytes // 3)  # base64 length of max_file_bytes, checked before decoding
    max_v1_body = 4 * -(-max_job_bytes // 3) + MAX_PAYLOAD_JSON_BYTES + 64 * 1024
    max_v2_body = max_job_bytes + MAX_PAYLOAD_JSON_BYTES + max_files * 1024 + 64 * 1024

    def _cleanup_or_defer(job: _RemoteJob) -> None:
        if job.timer is not None:
            job.timer.cancel()
        job.cancel.set()
        with lock:
            if job.active_downloads > 0:
                job.cleanup_pending = True
                return
            folder = job.folder
        shutil.rmtree(folder, ignore_errors=True)

    def _prune_expired() -> None:
        cutoff = time.monotonic() - job_ttl_sec
        expired: list[_RemoteJob] = []
        with lock:
            for jid in list(jobs):
                j = jobs[jid]
                if j.finished_at is not None and j.finished_at <= cutoff:
                    expired.append(jobs.pop(jid))
        for j in expired:
            _cleanup_or_defer(j)

    def auth(request: Request) -> None:
        if secret is None:
            return
        given = request.headers.get("authorization", "")
        if not hmac.compare_digest(given.encode(), f"Bearer {secret}".encode()):
            raise HTTPException(401, "invalid token")

    app = FastAPI(title=f"KomaDirector plugin {served.id}", dependencies=[Depends(auth)])

    def get_job(job_id: str) -> _RemoteJob:
        with lock:
            job = jobs.get(job_id)
        if job is None:
            raise HTTPException(404, f"no job {job_id!r}")
        return job

    @app.get("/describe")
    def describe() -> dict[str, Any]:
        # Keep wireVersion="1" whenever v1 is enabled so older v1-only cores stay compatible;
        # wire v2 is advertised in wireVersions for negotiation.
        primary = wire.WIRE_VERSION_V1 if wire.WIRE_VERSION_V1 in enabled_versions else wire.WIRE_VERSION_V2
        if enabled_versions == (wire.WIRE_VERSION_V1,):
            return wire.describe(served, wire_version=wire.WIRE_VERSION_V1)
        return wire.describe(served, wire_version=primary, wire_versions=enabled_versions)

    @app.get("/health")
    def health() -> dict[str, Any]:
        try:
            return wire.health_to_wire(served.health())
        except Exception as e:
            return {"status": "error", "message": f"{type(e).__name__}: {e}"}

    @app.post("/validate")
    def validate(body: Annotated[dict[str, Any], Body()]) -> dict[str, Any]:
        return wire.validation_to_wire(served, body.get("settings") or {})

    async def _ingest_v1(request: Request, inputs: Path) -> tuple[dict[str, Any], dict[str, Path]]:
        _check_content_length(request, max_v1_body)
        raw_body = bytearray()
        stream_iter = request.stream().__aiter__()
        while (chunk := await _next_chunk(stream_iter, None)) is not None:
            raw_body.extend(chunk)
            if len(raw_body) > max_v1_body:
                raise HTTPException(413, f"upload exceeds maximum body size ({max_v1_body} bytes)")
        try:
            body = json.loads(raw_body.decode("utf-8"))
        except Exception as e:
            raise HTTPException(400, f"bad job: invalid JSON: {e}") from None
        if not isinstance(body, dict):
            raise HTTPException(400, "bad job: body must be a JSON object")
        files = body.get("files") or {}
        if not isinstance(files, dict):
            raise HTTPException(400, "bad job: files must be an object")
        if len(files) > max_files:
            raise HTTPException(400, f"too many uploaded files ({len(files)} > {max_files})")
        local: dict[str, Path] = {}
        total_bytes = 0
        for i, (key, data) in enumerate(files.items()):
            if not isinstance(key, str) or not isinstance(data, str):
                raise ValueError("uploaded file entries must map string keys to base64 strings")
            if len(data) > max_encoded:
                raise ValueError(f"uploaded file {key!r} exceeds {max_file_bytes} bytes")
            raw = base64.b64decode(data)
            if len(raw) > max_file_bytes:
                raise ValueError(f"uploaded file {key!r} exceeds {max_file_bytes} bytes")
            total_bytes += len(raw)
            if total_bytes > max_job_bytes:
                raise ValueError(f"uploaded job files exceed {max_job_bytes} bytes")
            path = inputs / f"{i}{_safe_suffix(key)}"
            path.write_bytes(raw)
            local[key] = path
        return body, local

    async def _ingest_v2(request: Request, inputs: Path) -> tuple[dict[str, Any], dict[str, Path]]:
        _check_content_length(request, max_v2_body)
        content_type = request.headers.get("content-type", "")
        _, params = parse_options_header(content_type.encode("latin-1"))
        boundary = params.get(b"boundary")
        if not isinstance(boundary, bytes) or not boundary:
            raise HTTPException(400, "bad job: multipart upload missing boundary")

        ingest = _StreamingMultipartIngest(
            inputs,
            max_file_bytes=max_file_bytes,
            max_job_bytes=max_job_bytes,
            max_files=max_files,
        )
        parser = MultipartParser(
            boundary,
            callbacks={
                "on_part_begin": ingest.on_part_begin,
                "on_header_field": ingest.on_header_field,
                "on_header_value": ingest.on_header_value,
                "on_header_end": ingest.on_header_end,
                "on_headers_finished": ingest.on_headers_finished,
                "on_part_data": ingest.on_part_data,
                "on_part_end": ingest.on_part_end,
                "on_end": ingest.on_end,
            },
            max_size=max_v2_body,
            max_header_count=MAX_PART_HEADERS,
            max_header_size=MAX_PART_HEADER_BYTES,
        )
        total_raw = 0
        stream_iter = request.stream().__aiter__()
        try:
            while (chunk := await _next_chunk(stream_iter, upload_timeout_sec)) is not None:
                total_raw += len(chunk)
                if total_raw > max_v2_body:
                    raise HTTPException(413, f"upload exceeds maximum body size ({max_v2_body} bytes)")
                parser.write(chunk)
            parser.finalize()
            if not ingest.completed:
                raise _UploadReject(400, "bad job: truncated multipart upload (missing closing boundary)")
            body = ingest.parse_payload()
            return body, ingest.local
        except _UploadReject as e:
            raise HTTPException(e.status_code, e.detail) from None
        except MultipartParseError as e:
            raise HTTPException(400, f"bad job: invalid multipart upload: {e}") from None
        finally:
            ingest.close()

    @app.post("/jobs")
    async def submit(request: Request) -> dict[str, Any]:
        _prune_expired()
        content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
        is_multipart = content_type == "multipart/form-data"
        job_wire_version = wire.WIRE_VERSION_V2 if is_multipart else wire.WIRE_VERSION_V1
        if job_wire_version not in enabled_versions:
            raise HTTPException(415, f"wire version {job_wire_version} is not enabled on this server")

        folder = Path(tempfile.mkdtemp(prefix="komadirector-remote-"))
        try:
            inputs = folder / "in"
            inputs.mkdir()
            if is_multipart:
                body, local = await _ingest_v2(request, inputs)
            else:
                body, local = await _ingest_v1(request, inputs)
            job_data = dict(body["job"])
            job_data["outputDir"] = str(folder / "out")
            job = wire.job_from_wire(job_data)

            def to_local(p: Path) -> Path:
                key = p.as_posix()
                if key not in local:
                    raise ValueError(f"input {key!r} was not uploaded")
                return local[key]

            job = job.model_copy(update={"input": wire.map_input_paths(job.input, to_local)})
            settings = wire.settings_from_wire(served, body.get("settings") or {})
        except HTTPException:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        except Exception as e:
            shutil.rmtree(folder, ignore_errors=True)
            raise HTTPException(400, f"bad job: {type(e).__name__}: {e}") from None
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise

        job.output_dir.mkdir()
        job_id = uuid.uuid4().hex
        remote = _RemoteJob(folder, wire_version=job_wire_version)

        def on_timeout() -> None:
            with lock:
                if remote.state != "running":
                    return
                remote.timed_out = True
                remote.state = "failed"
                remote.error = f"job timed out after {job_timeout_sec:g} s"
                remote.finished_at = time.monotonic()
            remote.cancel.set()

        if job_wire_version == wire.WIRE_VERSION_V2 and job_timeout_sec is not None:
            timer = threading.Timer(job_timeout_sec, on_timeout)
            timer.daemon = True
            remote.timer = timer

        with lock:
            jobs[job_id] = remote
        if remote.timer is not None:
            remote.timer.start()

        def report(fraction: float, message: str) -> None:
            with lock:
                if not remote.timed_out:
                    remote.progress, remote.message = fraction, message

        def run() -> None:
            try:
                result = served.run(job, settings, Progress(report, remote.cancel))
                if not isinstance(result, Result):
                    raise TypeError(f"run() returned {type(result).__name__}, not Result")
                with lock:
                    if remote.timed_out:
                        return
                if remote.cancel.is_set():
                    with lock:
                        if not remote.timed_out:
                            remote.state = "cancelled"
                    return
                if not result.ok:
                    packed_fail = wire.result_to_wire(result)
                    packed_fail["outputs"] = []
                    with lock:
                        if not remote.timed_out:
                            remote.result = packed_fail
                            remote.error = result.error or "the plugin reported a failure without a message"
                            remote.state = "failed"
                    return
                out_root = job.output_dir.resolve()
                if len(result.outputs) > max_files:
                    raise ValueError(f"too many outputs ({len(result.outputs)} > {max_files})")
                resolved_outputs: list[tuple[Path, int]] = []
                total_out_bytes = 0
                for o in result.outputs:
                    candidate = Path(o)
                    resolved = (
                        (job.output_dir / candidate).resolve()
                        if not candidate.is_absolute()
                        else candidate.resolve()
                    )
                    if not resolved.is_relative_to(out_root) or not resolved.is_file():
                        raise ValueError(f"output outside job folder or missing: {o}")
                    size = resolved.stat().st_size
                    if size > max_file_bytes:
                        raise ValueError(f"output {resolved.name!r} exceeds {max_file_bytes} bytes")
                    total_out_bytes += size
                    if total_out_bytes > max_job_bytes:
                        raise ValueError(f"job outputs exceed {max_job_bytes} bytes")
                    resolved_outputs.append((resolved, size))

                packed = wire.result_to_wire(result)
                packed["outputs"] = []
                if remote.wire_version == wire.WIRE_VERSION_V2:
                    packed["files"] = [
                        {
                            "index": i,
                            "name": resolved.name,
                            "size": size,
                            "url": f"/jobs/{job_id}/outputs/{i}",
                        }
                        for i, (resolved, size) in enumerate(resolved_outputs)
                    ]
                    with lock:
                        if not remote.timed_out:
                            remote.output_files = [resolved for resolved, _ in resolved_outputs]
                            remote.result = packed
                            remote.state = "succeeded"
                else:
                    packed["files"] = [
                        {"name": resolved.name, "base64": base64.b64encode(resolved.read_bytes()).decode()}
                        for resolved, _ in resolved_outputs
                    ]
                    with lock:
                        if not remote.timed_out:
                            remote.result = packed
                            remote.state = "succeeded"
            except Cancelled:
                with lock:
                    if not remote.timed_out:
                        remote.state = "cancelled"
            except Exception as e:
                with lock:
                    if not remote.timed_out:
                        remote.error = f"{type(e).__name__}: {e}"
                        remote.state = "failed"
            finally:
                if remote.timer is not None:
                    remote.timer.cancel()
                with lock:
                    if remote.finished_at is None:
                        remote.finished_at = time.monotonic()

        threading.Thread(target=run, daemon=True, name=f"remote-job-{job_id}").start()
        return {"jobId": job_id}

    @app.get("/jobs/{job_id}")
    def status(job_id: str) -> dict[str, Any]:
        _prune_expired()
        job = get_job(job_id)
        with lock:
            return {
                "state": job.state,
                "progress": job.progress,
                "message": job.message,
                "result": job.result,
                "error": job.error,
            }

    @app.get("/jobs/{job_id}/outputs/{index}")
    def download_output(job_id: str, index: int) -> StreamingResponse:
        _prune_expired()
        job = get_job(job_id)
        with lock:
            if job.state != "succeeded" or index < 0 or index >= len(job.output_files):
                raise HTTPException(404, f"no output {index} for job {job_id!r}")
            target = job.output_files[index]
            out_root = (job.folder / "out").resolve()
            job.active_downloads += 1

        def release_download() -> None:
            folder_to_delete: Path | None = None
            with lock:
                job.active_downloads -= 1
                if job.active_downloads == 0 and job.cleanup_pending:
                    folder_to_delete = job.folder
            if folder_to_delete is not None:
                shutil.rmtree(folder_to_delete, ignore_errors=True)

        try:
            resolved = target.resolve()
            if not resolved.is_relative_to(out_root) or not resolved.is_file():
                raise HTTPException(404, "output file is no longer available")
            size = resolved.stat().st_size
            if size > max_file_bytes:
                raise HTTPException(413, f"output {resolved.name!r} exceeds {max_file_bytes} bytes")
            try:
                fp = resolved.open("rb")
            except OSError:
                raise HTTPException(404, "output file is no longer available") from None
        except BaseException:
            release_download()
            raise

        return StreamingResponse(
            _ClosingFileIterator(fp, release_download),
            media_type="application/octet-stream",
            headers={"Content-Length": str(size)},
        )

    @app.post("/jobs/{job_id}/cancel")
    def cancel(job_id: str) -> dict[str, Any]:
        get_job(job_id).cancel.set()
        return {"ok": True}

    @app.delete("/jobs/{job_id}")
    def forget(job_id: str) -> dict[str, Any]:
        with lock:
            job = jobs.pop(job_id, None)
        if job is not None:
            _cleanup_or_defer(job)
        return {"ok": True}

    if is_workflow_editable(served):
        editable: WorkflowEditable = served  # type: ignore[assignment]

        @app.get("/workflow")
        def workflow_read() -> dict[str, Any]:
            try:
                return editable.read_workflow_pack(None).model_dump(mode="json", by_alias=True)
            except WorkflowEditError as e:
                raise HTTPException(400, str(e)) from None

        @app.post("/workflow/nodes")
        def workflow_nodes(body: Annotated[dict[str, Any], Body()]) -> dict[str, Any]:
            try:
                return editable.list_workflow_nodes(
                    query=str(body.get("query") or ""),
                    category=str(body.get("category") or ""),
                    input_type=str(body.get("inputType") or ""),
                    output_type=str(body.get("outputType") or ""),
                    tiers=body.get("tiers"),
                    offset=int(body.get("offset") or 0),
                    limit=int(body.get("limit") or 20),
                    include_choices_for=body.get("includeChoicesFor") or (),
                ).model_dump(mode="json", by_alias=True)
            except WorkflowEditError as e:
                raise HTTPException(400, str(e)) from None

        @app.post("/workflow/validate")
        def workflow_validate(body: Annotated[dict[str, Any], Body()]) -> dict[str, Any]:
            try:
                return editable.validate_workflow_edit(
                    workflow=body.get("workflow"),
                    mapping=body.get("mapping"),
                    ops=body.get("ops"),
                    new_pack=bool(body.get("newPack", False)),
                ).model_dump(mode="json", by_alias=True)
            except WorkflowEditError as e:
                raise HTTPException(400, str(e)) from None

        conditional = supports_conditional_write(served)
        write_lock = threading.Lock()
        outcomes: collections.OrderedDict[str, tuple[str, str, dict[str, Any] | None]] = (
            collections.OrderedDict()
        )
        """operation key -> (status, request digest, recorded result); guarded by `write_lock`."""

        def refused(code: str, message: str) -> HTTPException:
            return HTTPException(409, {"code": code, "message": message})

        def remember(key: str, status: str, digest: str, result: dict[str, Any] | None) -> None:
            outcomes[key] = (status, digest, result)
            outcomes.move_to_end(key)
            while len(outcomes) > MAX_WORKFLOW_OUTCOMES:
                outcomes.popitem(last=False)

        def keyed_write(
            action: str,
            body: dict[str, Any],
            write: Callable[[dict[str, Any]], WorkflowWriteResult],
        ) -> dict[str, Any]:
            """Compare, write and record one workflow write atomically (under `write_lock`)."""
            key = body.get("operationKey")
            expected = body.get("expected")
            if (key is not None or expected is not None) and not conditional:
                raise HTTPException(400, "this plugin does not support conditional workflow writes")
            if key is not None and (not isinstance(key, str) or not 8 <= len(key) <= 128):
                raise HTTPException(400, "operationKey must be a string of 8 to 128 characters")
            unkeyed = {k: v for k, v in body.items() if k != "operationKey"}
            digest = hashlib.sha256(
                json.dumps({"action": action, "body": unkeyed}, sort_keys=True, default=str).encode()
            ).hexdigest()
            extra: dict[str, Any] = {}
            if conditional and expected is not None:
                try:
                    extra["expected"] = WorkflowBase.model_validate(expected)
                except ValueError:
                    raise HTTPException(400, "expected is not a workflow base") from None
            if conditional and key is not None:
                extra["operation_key"] = key
            with write_lock:
                if key is not None and key in outcomes:
                    status, prior_digest, result = outcomes[key]
                    if status != "committed":
                        log.info("workflow %s refused: its operation key was resolved as not applied", action)
                        raise refused("operation_fenced", "this write was already resolved as not applied")
                    if prior_digest != digest:
                        log.warning(
                            "workflow %s refused: its operation key was used for another request", action
                        )
                        raise refused("operation_key_reused", "this operation key belongs to another write")
                    log.info("workflow %s replayed from its operation key", action)
                    assert result is not None
                    return result
                try:
                    written = write(extra)
                except WorkflowBaseChangedError as e:
                    if key is not None:
                        remember(key, "not_applied", digest, None)
                    log.info("workflow %s refused: the pack is not the expected base", action)
                    raise refused("base_changed", str(e)) from None
                except (KeyError, WorkflowEditError) as e:
                    if key is not None:
                        remember(key, "not_applied", digest, None)
                    raise HTTPException(400, str(e)) from None
                dumped = written.model_dump(mode="json", by_alias=True)
                if key is not None:
                    remember(key, "committed", digest, dumped)
                log.info("workflow %s committed", action)
                return dumped

        @app.post("/workflow/apply")
        def workflow_apply(body: Annotated[dict[str, Any], Body()]) -> dict[str, Any]:
            return keyed_write(
                "apply",
                body,
                lambda extra: editable.apply_workflow_edit(
                    None,
                    body["workflow"],
                    body["mapping"],
                    diff=body.get("diff"),
                    note=str(body.get("note") or ""),
                    **extra,
                ),
            )

        @app.post("/workflow/create")
        def workflow_create(body: Annotated[dict[str, Any], Body()]) -> dict[str, Any]:
            return keyed_write(
                "create",
                body,
                lambda extra: editable.create_workflow_pack(
                    None,
                    str(body["packId"]),
                    str(body["role"]),
                    body["workflow"],
                    body["mapping"],
                    base_plugin_id=body.get("basePluginId"),
                    diff=body.get("diff"),
                    note=str(body.get("note") or ""),
                    **extra,
                ),
            )

        @app.post("/workflow/revert")
        def workflow_revert(body: Annotated[dict[str, Any], Body()]) -> dict[str, Any]:
            return keyed_write(
                "revert",
                body,
                lambda extra: editable.revert_workflow_pack(None, body.get("revisionId"), **extra),
            )

        @app.post("/workflow/operations/{key}/resolve")
        def workflow_resolve(key: str) -> dict[str, Any]:
            """What became of a keyed write; an unknown key is fenced as not applied from now on."""
            if not conditional:
                raise HTTPException(404, "this plugin does not support conditional workflow writes")
            with write_lock:
                prior = outcomes.get(key)
                if prior is not None and prior[0] == "committed":
                    return {"status": "committed", "result": prior[2]}
                if prior is None:
                    remember(key, "not_applied", "", None)
                    log.info("workflow operation resolved as not applied; its key is fenced")
                return {"status": "not_applied", "result": None}

        @app.get("/workflow/safety")
        def workflow_safety() -> dict[str, Any]:
            try:
                return editable.check_workflow_safety().model_dump(mode="json", by_alias=True)
            except WorkflowEditError as e:
                raise HTTPException(400, str(e)) from None

    return app
