"""``generate.gemini`` plugin: multi-reference in-between generation via Gemini REST API."""

from __future__ import annotations

import base64
import binascii
import io
import math
import os
import threading
import time
from pathlib import Path
from typing import Any, Literal

import httpx
from komadirector.connections import SECRET_ENV
from komadirector.plugins import (
    EnvVarName,
    GenerateInput,
    Health,
    HealthStatus,
    Intent,
    Job,
    KeyTiming,
    ModelLicence,
    Progress,
    Result,
    Role,
)
from PIL import Image, ImageOps
from pydantic import BaseModel, Field, HttpUrl, field_validator

SUPPORTED_ASPECT_RATIOS: tuple[str, ...] = (
    "1:1",
    "2:3",
    "3:2",
    "3:4",
    "4:3",
    "4:5",
    "5:4",
    "9:16",
    "16:9",
    "21:9",
)
_MAX_GEMINI_SEED = 2_147_483_647
DEFAULT_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta"
"""The API base URL. Deliberately not a setting: settings travel with run records in project folders,
and a URL taken from someone else's project must never receive the user's API key."""
MISSING_KEY = "GEMINI_API_KEY is not set: add the Gemini API key in Settings > Connections"
"""Health and job message without a key: it names where the user adds one."""
_OTHER_CREDENTIALS = frozenset(name.upper() for name in SECRET_ENV) - {"GEMINI_API_KEY"}
GEMINI_TERMS = ModelLicence(
    name="Gemini API Additional Terms of Service",
    url=HttpUrl("https://ai.google.dev/gemini-api/terms"),
)
SEED_REPRODUCIBILITY = "not-measured"
"""What is known about getting identical output again from the same inputs and seed.

Gemini does not promise identical output for the same seed, and the 5-run measurement
(`python -m komadirector_gemini.reproducibility`) has not been run yet. Every run record states this value in
``data.seed_reproducibility`` so nobody reads a recorded seed as a guarantee. Update it once a
measurement exists ("byte-identical" or "not-byte-identical")."""
_RETRY_STATUS = frozenset({408, 429, 500, 502, 503, 504})
_MAX_RETRY_AFTER_SEC = 30.0


def pick_aspect_ratio(width: int, height: int) -> str:
    """Return the supported Gemini aspect ratio closest to ``width:height``."""
    target = max(1, width) / max(1, height)

    def distance(label: str) -> float:
        rw_str, rh_str = label.split(":", 1)
        return abs(math.log(target / (int(rw_str) / int(rh_str))))

    return min(SUPPORTED_ASPECT_RATIOS, key=distance)


class GeminiGenerateSettings(BaseModel):
    """Settings schema for ``generate.gemini``."""

    api_key_env: EnvVarName = "GEMINI_API_KEY"
    model: Literal[
        "gemini-2.5-flash-image",
        "gemini-3.1-flash-image-preview",
        "gemini-3-pro-image-preview",
    ] = Field("gemini-2.5-flash-image", description="Gemini image generation model")
    aspect_ratio: Literal[
        "auto",
        "1:1",
        "2:3",
        "3:2",
        "3:4",
        "4:3",
        "4:5",
        "5:4",
        "9:16",
        "16:9",
        "21:9",
    ] = Field("auto", description="Output aspect ratio ('auto' matches cut A)")
    image_size: Literal["1K", "2K", "4K"] = Field(
        "1K",
        description="Target resolution tier for Gemini 3+ image models",
        json_schema_extra={"x-komadirector-preview": "1K"},
    )
    temperature: float = Field(1.0, ge=0.0, le=2.0, description="Sampling temperature")
    max_input_side: int = Field(
        1536,
        ge=256,
        le=4096,
        description="Resize reference images so their longest side is at most this many pixels before upload",
        json_schema_extra={"x-komadirector-preview": 768},
    )
    timeout_sec: float = Field(
        120.0,
        ge=5.0,
        le=600.0,
        description="HTTP request timeout per candidate in seconds",
    )
    max_retries: int = Field(
        2,
        ge=0,
        le=5,
        description="Retries per candidate on rate limits, server errors and network errors",
    )

    @field_validator("api_key_env")
    @classmethod
    def _not_another_credential(cls, name: str) -> str:
        """Refuse a name the app uses for another service: its value must never go to Gemini.

        Compared without case, as Windows looks variables up. The message names no value.
        """
        if name.upper() in _OTHER_CREDENTIALS:
            raise ValueError(
                f"{name} holds another credential of the app and is never sent to Gemini; "
                "use GEMINI_API_KEY or a variable of your own"
            )
        return name


def _encode_image(path: Path, max_side: int, *, mask: bool = False) -> tuple[str, str, tuple[int, int]]:
    """Open an image (applying EXIF orientation), downscale if needed, and encode PNG base64.

    Transparency is flattened onto white for pictures. For a mask (`mask=True`) it is flattened
    onto black and the result is grayscale: transparent areas mean "keep", like black ones.
    """
    with Image.open(path) as source:
        transposed = ImageOps.exif_transpose(source)
        orig_size = transposed.size
        background = (0, 0, 0, 255) if mask else (255, 255, 255, 255)
        if transposed.mode in ("RGBA", "LA", "PA") or "transparency" in transposed.info:
            rgba = transposed.convert("RGBA")
            canvas = Image.new("RGBA", rgba.size, background)
            canvas.alpha_composite(rgba)
            flat = canvas.convert("L" if mask else "RGB")
        else:
            flat = transposed.convert("L" if mask else "RGB")
        longest = max(flat.size)
        if longest > max_side:
            scale = max_side / longest
            new_size = (max(1, round(flat.width * scale)), max(1, round(flat.height * scale)))
            flat = flat.resize(new_size, Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        flat.save(buf, format="PNG")
    return "image/png", base64.b64encode(buf.getvalue()).decode("ascii"), orig_size


def _sanitize_error(message: str, api_key: str) -> str:
    return message.replace(api_key, "[REDACTED]") if api_key else message


def _extract_error_message(response: httpx.Response, api_key: str) -> str:
    try:
        payload = response.json()
        if isinstance(payload, dict):
            err = payload.get("error")
            if isinstance(err, dict) and isinstance(err.get("message"), str):
                return _sanitize_error(err["message"], api_key)
    except ValueError:
        pass
    text = response.text.strip()[:300] or response.reason_phrase or "request failed"
    return _sanitize_error(text, api_key)


def _extract_image_bytes(payload: dict[str, Any]) -> bytes | None:
    """The first inline image in the response; raises ValueError on malformed base64."""
    for candidate in payload.get("candidates") or []:
        if not isinstance(candidate, dict):
            continue
        content = candidate.get("content")
        if not isinstance(content, dict):
            continue
        for part in content.get("parts") or []:
            if not isinstance(part, dict):
                continue
            inline = part.get("inlineData") or part.get("inline_data")
            if isinstance(inline, dict) and isinstance(inline.get("data"), str):
                try:
                    return base64.b64decode(inline["data"], validate=True)
                except binascii.Error as exc:
                    raise ValueError(f"malformed base64 image data: {exc}") from None
    return None


def _reported_model_version(payload: dict[str, Any]) -> str | None:
    """The model version the service says it used (``modelVersion``), if it reports one."""
    value = payload.get("modelVersion") or payload.get("model_version")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("retry-after", "").strip()
    try:
        return min(_MAX_RETRY_AFTER_SEC, max(0.0, float(value))) if value else None
    except ValueError:
        return None


class _CandidateError(Exception):
    """One candidate could not be generated; the message is safe to show (key redacted)."""


def _describe_missing_image(payload: dict[str, Any]) -> str:
    feedback = payload.get("promptFeedback")
    if isinstance(feedback, dict) and feedback.get("blockReason"):
        return f"Gemini blocked the request ({feedback['blockReason']})"
    reasons: list[str] = []
    texts: list[str] = []
    for candidate in payload.get("candidates") or []:
        if not isinstance(candidate, dict):
            continue
        if candidate.get("finishReason"):
            reasons.append(str(candidate["finishReason"]))
        content = candidate.get("content")
        if isinstance(content, dict):
            for part in content.get("parts") or []:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    texts.append(part["text"].strip())
    detail = "; ".join(t for t in texts if t) or ", ".join(reasons) or "no image returned"
    return f"Gemini returned no image: {detail[:240]}"


class GeminiGenerate:
    """Generate in-between cut candidates from Cut A and Cut B using Gemini REST API."""

    model_licence = GEMINI_TERMS
    id = "generate.gemini"
    version = "0.1.0"
    role = Role.GENERATE
    capabilities: frozenset[str] = frozenset(
        {"two_references", "mask", "img2img", "intent", "key_timing", "references", "route_cut"}
    )
    settings_schema: type[BaseModel] = GeminiGenerateSettings
    resource = "remote"
    uses_seed = True

    def __init__(
        self,
        transport: httpx.BaseTransport | None = None,
        *,
        endpoint: str = DEFAULT_ENDPOINT,
        retry_delay_sec: float = 2.0,
    ) -> None:
        self._transport = transport
        self._endpoint = endpoint.rstrip("/")
        self._retry_delay_sec = retry_delay_sec

    def health(self) -> Health:
        """Check the default ``GEMINI_API_KEY`` variable.

        Health checks receive no settings, so only the variable that Settings > Connections fills is
        checked. The core shows a failed check as the plugin's ``unavailableReason`` and the UI then
        keeps Generate off, like ``prompt.gemini-steps`` without the key.
        """
        if os.environ.get("GEMINI_API_KEY"):
            return Health.ok("GEMINI_API_KEY is set")
        return Health(status=HealthStatus.UNAVAILABLE, message=MISSING_KEY)

    def _build_payload(
        self,
        *,
        cut_a_b64: tuple[str, str],
        cut_b_b64: tuple[str, str],
        base_b64: tuple[str, str] | None,
        mask_b64: tuple[str, str] | None,
        prompt: str,
        negative_prompt: str,
        aspect_ratio: str,
        settings: GeminiGenerateSettings,
        seed: int | None,
        intent: Intent | None = None,
        timing: KeyTiming | None = None,
        extra_images: tuple[tuple[str, str, str], ...] = (),
    ) -> dict[str, Any]:
        instructions = [
            "Generate a single still comic/manga transition panel that bridges Image 1 (preceding cut A) "
            "and Image 2 (following cut B).",
            "Maintain consistent character appearance, clothing, line style, shading, and scene continuity "
            "with Image 1 and Image 2. Output only one clean still frame with no speech bubbles or text.",
        ]
        if base_b64 is not None and mask_b64 is not None:
            instructions.append(
                "Edit Image 3 (base candidate) according to Image 4 (inpainting mask): regenerate only the "
                "white masked regions while keeping black unmasked regions unchanged."
            )
        elif base_b64 is not None:
            instructions.append(
                "Use Image 3 (an earlier candidate) as the starting point: keep its composition and refine "
                "it toward the scene direction."
            )
        if prompt.strip():
            instructions.append(f"Scene direction: {prompt.strip()}")
        if negative_prompt.strip():
            instructions.append(f"Avoid: {negative_prompt.strip()}")
        if intent is not None and not intent.is_empty():
            instructions.append("The author's intent:\n" + intent.as_text())
        if timing is not None and (fraction := timing.fraction) is not None:
            instructions.append(
                f"The frame sits {fraction:.0%} of the way from Image 1 to Image 2 "
                f"(at {timing.time_sec:g} s)."
            )
        for label, _, _ in extra_images:
            instructions.append(label)

        parts: list[dict[str, Any]] = [
            {"text": "\n".join(instructions)},
            {"inlineData": {"mimeType": cut_a_b64[0], "data": cut_a_b64[1]}},
            {"inlineData": {"mimeType": cut_b_b64[0], "data": cut_b_b64[1]}},
        ]
        if base_b64 is not None:
            parts.append({"inlineData": {"mimeType": base_b64[0], "data": base_b64[1]}})
        if base_b64 is not None and mask_b64 is not None:
            parts.append({"inlineData": {"mimeType": mask_b64[0], "data": mask_b64[1]}})

        for _, mime, data in extra_images:
            parts.append({"inlineData": {"mimeType": mime, "data": data}})

        image_config: dict[str, Any] = {"aspectRatio": aspect_ratio}
        if settings.model != "gemini-2.5-flash-image":
            image_config["imageSize"] = settings.image_size

        gen_config: dict[str, Any] = {
            "responseModalities": ["IMAGE"],
            "temperature": settings.temperature,
            "imageConfig": image_config,
        }
        if seed is not None:
            gen_config["seed"] = seed % _MAX_GEMINI_SEED

        return {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": gen_config,
        }

    def _sleep(self, seconds: float, progress: Progress) -> None:
        """Wait between retries, waking up early to honour cancellation."""
        deadline = time.monotonic() + seconds
        while (left := deadline - time.monotonic()) > 0:
            progress.check_cancelled()
            time.sleep(min(0.1, left))
        progress.check_cancelled()

    def _post(
        self,
        client: httpx.Client,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        progress: Progress,
    ) -> httpx.Response:
        """POST in a worker thread so a cancel is honoured while the request is in flight.

        On cancel the request is abandoned (its thread ends when the client closes or times out).
        """
        box: dict[str, Any] = {}
        done = threading.Event()

        def work() -> None:
            try:
                box["response"] = client.post(url, headers=headers, json=payload)
            except BaseException as exc:
                box["error"] = exc
            finally:
                done.set()

        threading.Thread(target=work, daemon=True, name="gemini-post").start()
        while not done.wait(0.1):
            progress.check_cancelled()
        if "error" in box:
            raise box["error"]
        progress.check_cancelled()
        return box["response"]  # type: ignore[no-any-return]

    def _generate_one(
        self,
        client: httpx.Client,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        *,
        api_key: str,
        max_retries: int,
        progress: Progress,
    ) -> tuple[bytes, str | None]:
        """One candidate's image bytes and the model version the service reported, if any.

        Retries transient failures; raises _CandidateError otherwise.
        """
        attempt = 0
        while True:
            progress.check_cancelled()
            delay = self._retry_delay_sec * (2**attempt)
            try:
                response = self._post(client, url, headers, payload, progress)
            except httpx.HTTPError as exc:
                error = f"Gemini request failed: {_sanitize_error(str(exc), api_key)}"
                if attempt < max_retries:
                    attempt += 1
                    self._sleep(delay, progress)
                    continue
                raise _CandidateError(error) from None
            if response.status_code >= 400:
                detail = _extract_error_message(response, api_key)
                error = f"Gemini API error ({response.status_code}): {detail}"
                if response.status_code in _RETRY_STATUS and attempt < max_retries:
                    attempt += 1
                    retry_after = _retry_after(response)
                    self._sleep(delay if retry_after is None else retry_after, progress)
                    continue
                raise _CandidateError(error)
            try:
                body = response.json()
            except ValueError:
                raise _CandidateError("Gemini returned invalid JSON") from None
            if not isinstance(body, dict):
                raise _CandidateError("Gemini returned unexpected payload")
            try:
                image_bytes = _extract_image_bytes(body)
            except ValueError as exc:
                raise _CandidateError(f"Gemini returned invalid image data: {exc}") from None
            if image_bytes is None:
                raise _CandidateError(_describe_missing_image(body))
            return image_bytes, _reported_model_version(body)

    def run(self, job: Job, settings: GeminiGenerateSettings, progress: Progress) -> Result:
        """Generate ``job.input.count`` bridge candidates via Gemini ``generateContent``.

        If a later candidate fails after its retries, the candidates already generated (and paid
        for) are kept: the run succeeds with fewer outputs and ``data.partial_error`` says why.
        """
        assert isinstance(job.input, GenerateInput)
        progress.check_cancelled()
        model_ref = f"gemini:{settings.model}"

        api_key = os.environ.get(settings.api_key_env, "").strip()
        if not api_key:
            return Result.failure(
                MISSING_KEY
                if settings.api_key_env == "GEMINI_API_KEY"
                else f"environment variable {settings.api_key_env} (the api_key_env setting) is not set",
                seed=job.seed,
                model=model_ref,
            )
        if job.input.mask is not None and job.input.base is None:
            return Result.failure("a mask needs a base image to apply to", seed=job.seed, model=model_ref)

        try:
            mime_a, data_a, size_a = _encode_image(job.input.cut_a, settings.max_input_side)
            mime_b, data_b, _ = _encode_image(job.input.cut_b, settings.max_input_side)
            base_encoded: tuple[str, str] | None = None
            mask_encoded: tuple[str, str] | None = None
            if job.input.base is not None:
                m_base, d_base, _ = _encode_image(job.input.base, settings.max_input_side)
                base_encoded = (m_base, d_base)
            if job.input.mask is not None:
                m_mask, d_mask, _ = _encode_image(job.input.mask, settings.max_input_side, mask=True)
                mask_encoded = (m_mask, d_mask)
            extra: list[tuple[str, str, str]] = []
            for ref in job.input.references:
                m_ref, d_ref, _ = _encode_image(ref, settings.max_input_side)
                extra.append(
                    ("A further image is a character/identity reference: keep it consistent.", m_ref, d_ref)
                )
            for path, label in (
                (
                    job.input.sketch,
                    "A further image is the author's sketch of the layout: follow its composition.",
                ),
                (job.input.neighbor_before, "A further image is the key before Image 1, for context only."),
                (job.input.neighbor_after, "A further image is the key after Image 2, for context only."),
            ):
                if path is not None:
                    m_x, d_x, _ = _encode_image(path, settings.max_input_side)
                    extra.append((label, m_x, d_x))
        except (OSError, ValueError) as exc:
            return Result.failure(f"cannot read input image: {exc}", seed=job.seed, model=model_ref)

        aspect_ratio = (
            pick_aspect_ratio(size_a[0], size_a[1])
            if settings.aspect_ratio == "auto"
            else settings.aspect_ratio
        )
        url = f"{self._endpoint}/models/{settings.model}:generateContent"
        headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}

        outputs: list[Path] = []
        model_versions: list[str] = []
        partial_error: str | None = None
        total = job.input.count
        with httpx.Client(timeout=settings.timeout_sec, transport=self._transport) as client:
            for index in range(total):
                progress.check_cancelled()
                progress.report(index / total, f"generating candidate {index + 1}/{total}")
                cand_seed = (job.seed + index) % _MAX_GEMINI_SEED if job.seed is not None else None
                payload = self._build_payload(
                    cut_a_b64=(mime_a, data_a),
                    cut_b_b64=(mime_b, data_b),
                    base_b64=base_encoded,
                    mask_b64=mask_encoded,
                    prompt=job.input.prompt,
                    negative_prompt=job.input.negative_prompt,
                    aspect_ratio=aspect_ratio,
                    settings=settings,
                    seed=cand_seed,
                    intent=job.input.intent,
                    timing=job.input.timing,
                    extra_images=tuple(extra),
                )
                try:
                    image_bytes, model_version = self._generate_one(
                        client,
                        url,
                        headers,
                        payload,
                        api_key=api_key,
                        max_retries=settings.max_retries,
                        progress=progress,
                    )
                    out_path = job.output_dir / f"cand_{index + 1:02d}.png"
                    try:
                        with Image.open(io.BytesIO(image_bytes)) as generated:
                            generated.convert("RGB").save(out_path, format="PNG")
                    except (OSError, ValueError) as exc:
                        out_path.unlink(missing_ok=True)
                        raise _CandidateError(f"Gemini returned invalid image bytes: {exc}") from None
                except _CandidateError as exc:
                    if not outputs:
                        return Result.failure(str(exc), seed=job.seed, model=model_ref)
                    partial_error = f"candidate {index + 1}/{total}: {exc}"
                    break
                outputs.append(out_path)
                if model_version is not None and model_version not in model_versions:
                    model_versions.append(model_version)
                progress.report((index + 1) / total, f"candidate {index + 1}/{total}")

        data: dict[str, Any] = {
            "model": settings.model,
            "aspect_ratio": aspect_ratio,
            "candidate_count": len(outputs),
            "requested_count": total,
            "seed_reproducibility": SEED_REPRODUCIBILITY,
        }
        if model_versions:
            # What the service reported, which can be more specific than the requested model name.
            data["model_versions"] = list(model_versions)
        if partial_error is not None:
            data["partial_error"] = partial_error
        return Result.success(outputs, data=data, seed=job.seed, model=model_ref)
