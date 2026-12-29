"""Pure-HTTP client for ComfyUI's server API.

ComfyUI is GPL-3.0; this module communicates strictly over its HTTP endpoints
(``/object_info``, ``/system_stats``, ``/upload/image``, ``/prompt``, ``/history/{id}``,
``/view``, ``/queue``, ``/interrupt``) and never imports or vendors ComfyUI code.
"""

from __future__ import annotations

import contextlib
import io
import os
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
from komadirector.plugins import Cancelled, Progress
from PIL import Image, ImageOps

DEFAULT_COMFYUI_URL = "http://127.0.0.1:8188"
COMFYUI_URL_ENV = "KOMADIRECTOR_COMFYUI_URL"
COMFYUI_TOKEN_ENV = "KOMADIRECTOR_COMFYUI_TOKEN"
DEFAULT_MAX_OUTPUT_FILE_BYTES = 256 * 1024 * 1024  # 256 MiB per downloaded output file
DEFAULT_MAX_JOB_OUTPUT_BYTES = 1024 * 1024 * 1024  # 1 GiB total downloaded output bytes per job
_ERROR_BODY_MAX_BYTES = 4096


class ComfyUIError(RuntimeError):
    """Error returned by or encountered while talking to a ComfyUI HTTP server."""


class ComfyUIUnreachableError(ComfyUIError):
    """The ComfyUI HTTP server could not be reached or answered unexpectedly."""


def _sanitize(text: str, secret: str | None) -> str:
    return text.replace(secret, "[REDACTED]") if secret else text


def _encode_upload_png(path: Path, *, is_mask: bool = False) -> bytes:
    """Encode a local image as PNG bytes for ``POST /upload/image``.

    Applies EXIF orientation. Masks flatten transparency onto black in grayscale so transparent
    pixels behave like black ("keep") and white pixels mean "regenerate".
    """
    with Image.open(path) as source:
        transposed = ImageOps.exif_transpose(source)
        background = (0, 0, 0, 255) if is_mask else (255, 255, 255, 255)
        if transposed.mode in ("RGBA", "LA", "PA") or "transparency" in transposed.info:
            rgba = transposed.convert("RGBA")
            canvas = Image.new("RGBA", rgba.size, background)
            canvas.alpha_composite(rgba)
            flat = canvas.convert("L" if is_mask else "RGB")
        else:
            flat = transposed.convert("L" if is_mask else "RGB")
        buf = io.BytesIO()
        flat.save(buf, format="PNG")
    return buf.getvalue()


def extract_input_choices(node_info: dict[str, Any], input_name: str) -> list[str] | None:
    """Extract combo/dropdown string options for ``input_name`` from a ComfyUI ``/object_info`` entry.

    Supports both classic ComfyUI format ``[["a.safetensors", ...], {...}]`` and ComfyUI v3
    ``["COMBO", {"options": ["a.safetensors", ...]}]``. Returns ``None`` if the input is not a
    choice list.
    """
    inputs = node_info.get("input")
    if not isinstance(inputs, dict):
        return None
    spec: Any = None
    for bucket in ("required", "optional"):
        group = inputs.get(bucket)
        if isinstance(group, dict) and input_name in group:
            spec = group[input_name]
            break
    if not isinstance(spec, list) or not spec:
        return None
    first = spec[0]
    if isinstance(first, list):
        return [str(item) for item in first]
    if first == "COMBO" and len(spec) >= 2 and isinstance(spec[1], dict):
        options = spec[1].get("options")
        if isinstance(options, list):
            return [str(item) for item in options]
    return None


def _custom_package_name(python_module: str | None) -> str | None:
    if not python_module:
        return None
    if python_module.startswith("custom_nodes."):
        parts = python_module.split(".")
        return parts[1] if len(parts) > 1 and parts[1] else python_module
    if python_module == "nodes" or python_module.startswith(("comfy.", "comfy_extras.")):
        return None
    return python_module


def collect_provenance(
    workflow: dict[str, dict[str, Any]],
    *,
    object_info: dict[str, Any],
    system_stats: dict[str, Any] | None,
    installed_custom_nodes: dict[str, str],
) -> dict[str, Any]:
    """Build reproducibility provenance for the nodes actually used in ``workflow``."""
    comfyui_version: str | None = None
    stats_custom_nodes: dict[str, str] = {}
    if isinstance(system_stats, dict):
        system = system_stats.get("system")
        if isinstance(system, dict) and system.get("comfyui_version"):
            comfyui_version = str(system["comfyui_version"])
        raw_custom = system_stats.get("custom_nodes")
        if isinstance(raw_custom, dict):
            for k, v in raw_custom.items():
                if isinstance(k, str) and v is not None:
                    stats_custom_nodes[k] = str(v)

    merged_custom: dict[str, str] = {**stats_custom_nodes, **installed_custom_nodes}
    nodes_meta: dict[str, dict[str, str | None]] = {}
    used_custom_nodes: dict[str, str] = {}

    for class_type in sorted({str(node["class_type"]) for node in workflow.values()}):
        info = object_info.get(class_type)
        python_module: str | None = None
        version: str | None = None
        if isinstance(info, dict):
            raw_mod = info.get("python_module")
            if isinstance(raw_mod, str) and raw_mod:
                python_module = raw_mod
            raw_ver = info.get("version")
            if raw_ver is not None and str(raw_ver).strip():
                version = str(raw_ver).strip()

        pkg = _custom_package_name(python_module)
        if version is None:
            if class_type in merged_custom:
                version = merged_custom[class_type]
            elif pkg is not None and pkg in merged_custom:
                version = merged_custom[pkg]
            elif python_module is not None and python_module in merged_custom:
                version = merged_custom[python_module]

        nodes_meta[class_type] = {
            "python_module": python_module,
            "version": version,
        }
        if pkg is not None:
            used_custom_nodes[pkg] = version or "unknown"
        elif version is not None and python_module not in ("nodes",):
            used_custom_nodes[class_type] = version

    return {
        "comfyui_version": comfyui_version,
        "nodes": nodes_meta,
        "custom_nodes": used_custom_nodes,
    }


def _extract_prompt_error(response: httpx.Response, secret: str | None) -> str:
    try:
        body = response.json()
    except ValueError:
        text = response.text.strip()[:300] or response.reason_phrase or "request failed"
        return _sanitize(f"ComfyUI HTTP {response.status_code}: {text}", secret)
    if not isinstance(body, dict):
        return f"ComfyUI HTTP {response.status_code}"
    parts: list[str] = []
    err = body.get("error")
    if isinstance(err, dict):
        msg = err.get("message") or err.get("type")
        details = err.get("details")
        if msg:
            parts.append(str(msg))
        if details:
            parts.append(str(details))
    elif isinstance(err, str) and err:
        parts.append(err)
    node_errors = body.get("node_errors")
    if isinstance(node_errors, dict) and node_errors:
        for node_id, nerr in sorted(node_errors.items()):
            if isinstance(nerr, dict):
                ctype = nerr.get("class_type", "?")
                errs = nerr.get("errors") or []
                msgs = [
                    str(e.get("message") or e.get("details") or e) if isinstance(e, dict) else str(e)
                    for e in errs
                ]
                parts.append(f"node {node_id} ({ctype}): {'; '.join(msgs) or 'validation error'}")
            else:
                parts.append(f"node {node_id}: {nerr}")
    detail = "; ".join(p for p in parts if p) or response.reason_phrase or "prompt rejected"
    return _sanitize(f"ComfyUI rejected prompt ({response.status_code}): {detail[:400]}", secret)


def _extract_execution_error(status: dict[str, Any]) -> str:
    messages = status.get("messages")
    if isinstance(messages, list):
        for entry in messages:
            if (
                isinstance(entry, list)
                and len(entry) >= 2
                and entry[0] == "execution_error"
                and isinstance(entry[1], dict)
            ):
                info = entry[1]
                node_type = info.get("node_type") or info.get("node_id") or "unknown node"
                exc_msg = info.get("exception_message") or info.get("exception_type") or "execution error"
                return f"ComfyUI execution failed in {node_type}: {str(exc_msg).strip()[:300]}"
    return "ComfyUI workflow execution failed"


def _parse_custom_nodes_payload(payload: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    if not isinstance(payload, dict):
        return out
    for name, value in payload.items():
        if not isinstance(name, str):
            continue
        if isinstance(value, str) and value.strip():
            out[name] = value.strip()
        elif isinstance(value, dict):
            ver = value.get("ver") or value.get("version") or value.get("hash") or value.get("commit")
            if ver is not None and str(ver).strip():
                out[name] = str(ver).strip()
    return out


def _extract_prompt_id(response: httpx.Response) -> str | None:
    if response.status_code >= 400:
        return None
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    prompt_id = body.get("prompt_id")
    return prompt_id if isinstance(prompt_id, str) and prompt_id else None


def _parse_content_length(response: httpx.Response) -> int | None:
    raw = response.headers.get("content-length")
    if raw is None:
        return None
    try:
        value = int(raw.strip())
    except ValueError:
        return None
    return value if value >= 0 else None


def _read_bounded_error_text(response: httpx.Response) -> str:
    buf = bytearray()
    for chunk in response.iter_bytes():
        remaining = _ERROR_BODY_MAX_BYTES - len(buf)
        if remaining <= 0:
            break
        buf.extend(chunk[:remaining])
        if len(buf) >= _ERROR_BODY_MAX_BYTES:
            break
    return buf.decode("utf-8", errors="replace").strip()[:200]


class ComfyUIClient:
    """Thin, cancellation-aware HTTP client for a ComfyUI server."""

    def __init__(
        self,
        base_url: str = DEFAULT_COMFYUI_URL,
        *,
        transport: httpx.BaseTransport | None = None,
        request_timeout_sec: float = 30.0,
        health_timeout_sec: float = 2.0,
        job_timeout_sec: float = 600.0,
        poll_interval_sec: float = 0.25,
        auth_token: str | None = None,
        max_output_file_bytes: int = DEFAULT_MAX_OUTPUT_FILE_BYTES,
        max_job_output_bytes: int = DEFAULT_MAX_JOB_OUTPUT_BYTES,
    ) -> None:
        if max_output_file_bytes <= 0:
            raise ValueError("max_output_file_bytes must be positive")
        if max_job_output_bytes <= 0:
            raise ValueError("max_job_output_bytes must be positive")
        self.base_url = base_url.rstrip("/")
        self._transport = transport
        self.request_timeout_sec = request_timeout_sec
        self.health_timeout_sec = health_timeout_sec
        self.job_timeout_sec = job_timeout_sec
        self.poll_interval_sec = poll_interval_sec
        self._auth_token = auth_token or None
        self.max_output_file_bytes = max_output_file_bytes
        self.max_job_output_bytes = max_job_output_bytes

    def _headers(self) -> dict[str, str]:
        if self._auth_token:
            return {"Authorization": f"Bearer {self._auth_token}"}
        return {}

    def open_client(self, *, timeout: float | None = None) -> httpx.Client:
        return httpx.Client(
            base_url=self.base_url,
            headers=self._headers(),
            timeout=self.request_timeout_sec if timeout is None else timeout,
            transport=self._transport,
        )

    def _request(
        self,
        client: httpx.Client,
        method: str,
        path: str,
        *,
        progress: Progress | None = None,
        on_cancelled_response: Callable[[httpx.Response], None] | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        """Issue an HTTP request; when ``progress`` is given, honour cancellation while in flight.

        If ``on_cancelled_response`` is provided and cancellation occurs while the request is in
        flight or just after it finishes, the callback is invoked once with the response once it
        arrives (synchronously if already received, or from the worker thread when it completes).
        """
        if progress is None:
            return client.request(method, path, **kwargs)
        progress.check_cancelled()
        box: dict[str, Any] = {}
        done = threading.Event()
        cancelled_flag = threading.Event()
        state_lock = threading.Lock()
        handled = False

        def work() -> None:
            nonlocal handled
            resp: httpx.Response | None = None
            should_cleanup = False
            try:
                resp = client.request(method, path, **kwargs)
                with state_lock:
                    box["response"] = resp
                    if cancelled_flag.is_set() and not handled:
                        handled = True
                        should_cleanup = True
            except BaseException as exc:
                with state_lock:
                    box["error"] = exc
            finally:
                done.set()
            if should_cleanup and resp is not None and on_cancelled_response is not None:
                on_cancelled_response(resp)

        threading.Thread(target=work, daemon=True, name="comfyui-http").start()
        try:
            while not done.wait(0.05):
                progress.check_cancelled()
            if "error" in box:
                raise box["error"]
            progress.check_cancelled()
            return box["response"]  # type: ignore[no-any-return]
        except Cancelled:
            resp_to_clean: httpx.Response | None = None
            with state_lock:
                cancelled_flag.set()
                if "response" in box and not handled:
                    handled = True
                    resp_to_clean = box["response"]
            if resp_to_clean is not None and on_cancelled_response is not None:
                on_cancelled_response(resp_to_clean)
            raise

    def get_object_info(
        self,
        client: httpx.Client | None = None,
        *,
        timeout: float | None = None,
        progress: Progress | None = None,
    ) -> dict[str, Any]:
        """Fetch ``GET /object_info`` describing installed ComfyUI nodes and widget choices."""
        owned = client is None
        http = self.open_client(timeout=timeout) if client is None else client
        try:
            try:
                resp = self._request(http, "GET", "/object_info", progress=progress)
            except httpx.HTTPError as exc:
                msg = _sanitize(str(exc), self._auth_token) or type(exc).__name__
                raise ComfyUIUnreachableError(f"cannot reach ComfyUI at {self.base_url}: {msg}") from None
            if resp.status_code >= 400:
                detail = _sanitize(resp.text.strip()[:200], self._auth_token)
                raise ComfyUIUnreachableError(
                    f"ComfyUI /object_info returned HTTP {resp.status_code}: {detail}"
                )
            try:
                data = resp.json()
            except ValueError:
                raise ComfyUIUnreachableError("ComfyUI /object_info returned invalid JSON") from None
            if not isinstance(data, dict):
                raise ComfyUIUnreachableError("ComfyUI /object_info returned unexpected payload")
            return data
        finally:
            if owned:
                http.close()

    def get_system_stats(
        self,
        client: httpx.Client,
        *,
        progress: Progress | None = None,
    ) -> dict[str, Any] | None:
        """Best-effort ``GET /system_stats`` for ComfyUI version provenance."""
        try:
            resp = self._request(client, "GET", "/system_stats", progress=progress)
        except httpx.HTTPError:
            return None
        if resp.status_code != 200:
            return None
        try:
            body = resp.json()
        except ValueError:
            return None
        return body if isinstance(body, dict) else None

    def get_custom_node_versions(
        self,
        client: httpx.Client,
        *,
        progress: Progress | None = None,
    ) -> dict[str, str]:
        """Best-effort query for installed custom node versions (e.g. ComfyUI-Manager endpoint)."""
        for path in ("/customnode/installed", "/api/customnode/installed"):
            try:
                resp = self._request(client, "GET", path, progress=progress)
            except httpx.HTTPError:
                return {}
            if resp.status_code == 200:
                try:
                    return _parse_custom_nodes_payload(resp.json())
                except ValueError:
                    return {}
        return {}

    def upload_image(
        self,
        client: httpx.Client,
        path: Path,
        *,
        upload_name: str,
        is_mask: bool = False,
        progress: Progress | None = None,
    ) -> str:
        """Upload a local image via ``POST /upload/image`` and return the ComfyUI filename reference."""
        try:
            raw = _encode_upload_png(path, is_mask=is_mask)
        except (OSError, ValueError) as exc:
            raise ComfyUIError(f"cannot read input image {path.name}: {exc}") from None
        try:
            resp = self._request(
                client,
                "POST",
                "/upload/image",
                progress=progress,
                files={"image": (upload_name, raw, "image/png")},
                data={"type": "input", "overwrite": "true"},
            )
        except httpx.HTTPError as exc:
            msg = _sanitize(str(exc), self._auth_token) or type(exc).__name__
            raise ComfyUIError(f"uploading {path.name} to ComfyUI failed: {msg}") from None
        if resp.status_code >= 400:
            detail = _sanitize(resp.text.strip()[:200], self._auth_token)
            raise ComfyUIError(f"ComfyUI /upload/image failed ({resp.status_code}): {detail}")
        try:
            body = resp.json()
        except ValueError:
            raise ComfyUIError("ComfyUI /upload/image returned invalid JSON") from None
        if not isinstance(body, dict) or not isinstance(body.get("name"), str) or not body["name"]:
            raise ComfyUIError("ComfyUI /upload/image did not return an uploaded filename")
        name = body["name"]
        subfolder = str(body.get("subfolder") or "").strip("/")
        return f"{subfolder}/{name}" if subfolder else name

    def queue_prompt(
        self,
        client: httpx.Client,
        workflow: dict[str, dict[str, Any]],
        *,
        client_id: str,
        progress: Progress | None = None,
    ) -> str:
        """Submit ``workflow`` via ``POST /prompt`` and return its ``prompt_id``.

        If cancelled while ``POST /prompt`` is in flight or right after it returns, the server is
        still asked to cancel that prompt once ``prompt_id`` arrives.
        """

        def _cleanup_cancelled_prompt(resp: httpx.Response) -> None:
            pid = _extract_prompt_id(resp)
            if pid is None:
                return
            with self.open_client(timeout=2.0) as cleanup_http:
                self.cancel_prompt(cleanup_http, pid)

        try:
            resp = self._request(
                client,
                "POST",
                "/prompt",
                progress=progress,
                on_cancelled_response=_cleanup_cancelled_prompt,
                json={"prompt": workflow, "client_id": client_id},
            )
        except httpx.HTTPError as exc:
            msg = _sanitize(str(exc), self._auth_token) or type(exc).__name__
            raise ComfyUIError(f"submitting prompt to ComfyUI failed: {msg}") from None
        if resp.status_code >= 400:
            raise ComfyUIError(_extract_prompt_error(resp, self._auth_token))
        try:
            body = resp.json()
        except ValueError:
            raise ComfyUIError("ComfyUI /prompt returned invalid JSON") from None
        if not isinstance(body, dict):
            raise ComfyUIError("ComfyUI /prompt returned unexpected payload")
        node_errors = body.get("node_errors")
        if isinstance(node_errors, dict) and node_errors:
            raise ComfyUIError(_extract_prompt_error(resp, self._auth_token))
        prompt_id = body.get("prompt_id")
        if not isinstance(prompt_id, str) or not prompt_id:
            raise ComfyUIError("ComfyUI /prompt response did not include prompt_id")
        return prompt_id

    def cancel_prompt(self, client: httpx.Client, prompt_id: str) -> None:
        """Best-effort cancellation of a single submitted prompt."""
        # Delete first so a pending prompt cannot start between inspecting and deleting it.
        with contextlib.suppress(httpx.HTTPError, RuntimeError):
            client.post("/queue", json={"delete": [prompt_id]}, timeout=2.0)
        try:
            queue = client.get("/queue", timeout=2.0).raise_for_status().json()
        except (httpx.HTTPError, RuntimeError, ValueError):
            return
        running = queue.get("queue_running") if isinstance(queue, dict) else None
        if not isinstance(running, list) or not any(
            isinstance(entry, list) and len(entry) >= 2 and entry[1] == prompt_id for entry in running
        ):
            return
        # Servers that accept prompt_id can recheck the target when handling the interrupt.
        with contextlib.suppress(httpx.HTTPError, RuntimeError):
            client.post("/interrupt", json={"prompt_id": prompt_id}, timeout=2.0)

    def wait_for_history(
        self,
        client: httpx.Client,
        prompt_id: str,
        *,
        progress: Progress,
    ) -> dict[str, Any]:
        """Poll ``GET /history/{prompt_id}`` until completion, error, timeout, or cancellation."""
        deadline = time.monotonic() + self.job_timeout_sec
        try:
            while True:
                progress.check_cancelled()
                try:
                    resp = self._request(client, "GET", f"/history/{prompt_id}", progress=progress)
                except httpx.HTTPError as exc:
                    msg = _sanitize(str(exc), self._auth_token) or type(exc).__name__
                    raise ComfyUIError(f"polling ComfyUI history failed: {msg}") from None

                if resp.status_code >= 400:
                    detail = _sanitize(resp.text.strip()[:200], self._auth_token)
                    raise ComfyUIError(f"ComfyUI /history returned HTTP {resp.status_code}: {detail}")
                try:
                    body = resp.json()
                except ValueError:
                    raise ComfyUIError("ComfyUI /history returned invalid JSON") from None

                if isinstance(body, dict) and prompt_id in body and isinstance(body[prompt_id], dict):
                    entry: dict[str, Any] = body[prompt_id]
                    status = entry.get("status")
                    if isinstance(status, dict):
                        status_str = str(status.get("status_str") or "")
                        if status_str == "error":
                            raise ComfyUIError(_extract_execution_error(status))
                        if status.get("completed") is True or status_str == "success":
                            return entry
                    outputs = entry.get("outputs")
                    if isinstance(outputs, dict) and outputs:
                        return entry

                if time.monotonic() >= deadline:
                    self.cancel_prompt(client, prompt_id)
                    raise ComfyUIError(
                        f"ComfyUI prompt {prompt_id} did not finish within {self.job_timeout_sec:g} s"
                    )

                sleep_until = time.monotonic() + self.poll_interval_sec
                while (left := sleep_until - time.monotonic()) > 0:
                    progress.check_cancelled()
                    time.sleep(min(0.05, left))
        except Cancelled:
            self.cancel_prompt(client, prompt_id)
            raise

    def _check_size_caps(
        self,
        size: int,
        *,
        filename: str,
        file_cap: int,
        remaining_job_cap: int | None,
    ) -> None:
        if size > file_cap:
            raise ComfyUIError(f"ComfyUI output {filename} exceeds per-file limit ({file_cap} bytes)")
        if remaining_job_cap is not None and size > remaining_job_cap:
            raise ComfyUIError(
                f"ComfyUI output {filename} exceeds per-job limit ({self.max_job_output_bytes} bytes)"
            )

    def _stream_download_to_path(
        self,
        client: httpx.Client,
        *,
        filename: str,
        params: dict[str, str],
        dest: Path,
        file_cap: int,
        remaining_job_cap: int | None,
        stop: threading.Event,
    ) -> int:
        if remaining_job_cap is not None and remaining_job_cap <= 0:
            raise ComfyUIError(
                f"ComfyUI output {filename} exceeds per-job limit ({self.max_job_output_bytes} bytes)"
            )
        tmp_path = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}.part")
        moved = False
        try:
            try:
                with client.stream("GET", "/view", params=params) as resp:
                    if stop.is_set():
                        raise Cancelled()
                    if resp.status_code >= 400:
                        detail = _sanitize(_read_bounded_error_text(resp), self._auth_token)
                        raise ComfyUIError(f"ComfyUI /view failed ({resp.status_code}): {detail}")
                    content_length = _parse_content_length(resp)
                    if content_length is not None:
                        self._check_size_caps(
                            content_length,
                            filename=filename,
                            file_cap=file_cap,
                            remaining_job_cap=remaining_job_cap,
                        )
                    total = 0
                    with tmp_path.open("wb") as handle:
                        for chunk in resp.iter_bytes():
                            if stop.is_set():
                                raise Cancelled()
                            if not chunk:
                                continue
                            total += len(chunk)
                            self._check_size_caps(
                                total,
                                filename=filename,
                                file_cap=file_cap,
                                remaining_job_cap=remaining_job_cap,
                            )
                            handle.write(chunk)
            except httpx.HTTPError as exc:
                msg = _sanitize(str(exc), self._auth_token) or type(exc).__name__
                raise ComfyUIError(f"downloading output {filename} from ComfyUI failed: {msg}") from None

            if stop.is_set():
                raise Cancelled()
            os.replace(tmp_path, dest)
            moved = True
            return total
        finally:
            if not moved:
                with contextlib.suppress(OSError):
                    tmp_path.unlink(missing_ok=True)

    def download_output(
        self,
        client: httpx.Client,
        item: dict[str, Any],
        *,
        dest: Path,
        max_file_bytes: int | None = None,
        max_remaining_job_bytes: int | None = None,
        progress: Progress | None = None,
    ) -> int:
        """Stream one generated media file via ``GET /view`` into ``dest`` with size caps.

        Writes to a temporary file next to ``dest`` and replaces ``dest`` atomically only after
        the full download finishes within both ``max_file_bytes`` (default
        ``self.max_output_file_bytes``) and ``max_remaining_job_bytes`` (when provided). On any
        size-cap violation, HTTP error, or cancellation, the temporary file is removed and ``dest``
        is never created or partially written. Returns the number of bytes written.
        """
        filename = item.get("filename")
        if not isinstance(filename, str) or not filename:
            raise ComfyUIError("ComfyUI output entry is missing 'filename'")
        file_cap = self.max_output_file_bytes if max_file_bytes is None else max_file_bytes
        if file_cap <= 0:
            raise ValueError("max_file_bytes must be positive")
        params = {
            "filename": filename,
            "subfolder": str(item.get("subfolder") or ""),
            "type": str(item.get("type") or "output"),
        }
        stop = threading.Event()
        if progress is None:
            return self._stream_download_to_path(
                client,
                filename=filename,
                params=params,
                dest=dest,
                file_cap=file_cap,
                remaining_job_cap=max_remaining_job_bytes,
                stop=stop,
            )

        progress.check_cancelled()
        box: dict[str, Any] = {}
        done = threading.Event()

        def work() -> None:
            try:
                box["written"] = self._stream_download_to_path(
                    client,
                    filename=filename,
                    params=params,
                    dest=dest,
                    file_cap=file_cap,
                    remaining_job_cap=max_remaining_job_bytes,
                    stop=stop,
                )
            except BaseException as exc:
                box["error"] = exc
            finally:
                done.set()

        threading.Thread(target=work, daemon=True, name="comfyui-download").start()
        try:
            while not done.wait(0.05):
                progress.check_cancelled()
            if "error" in box:
                raise box["error"]
            progress.check_cancelled()
            return int(box["written"])
        except Cancelled:
            stop.set()
            raise
