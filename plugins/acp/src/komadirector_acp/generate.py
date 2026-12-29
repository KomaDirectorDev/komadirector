"""Generate plugins that ask the user's ACP agent to draw in-between cut candidates.

One plugin per agent; the executable command is never a job setting:
- `generate.acp-codex`: `npx -y @agentclientprotocol/codex-acp` (inline ACP `ImageContentBlock`s)
- `generate.acp-agy`: `agy acp --sandbox` + per-job `--app-data-dir <temp>` (inline `ImageContentBlock`
  or confined `file://` link strictly inside that per-job temp directory)
- `generate.acp-custom`: command from `KOMADIRECTOR_ACP_AGENT_COMMAND` (or constructor), inline
  `ImageContentBlock`s only.

All three are opt-in and stay outside the default core sidecar bundle.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import io
import logging
import os
import re
import shutil
import stat
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import url2pathname

from acp import RequestError
from acp.schema import ImageContentBlock, TextContentBlock
from komadirector.plugins import (
    Cancelled,
    GenerateInput,
    Health,
    HealthStatus,
    Job,
    ModelLicence,
    Progress,
    Result,
    Role,
)
from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from .prompt import AGENT_TERMS, CUSTOM, CUSTOM_COMMAND_ENV, DATA_AGENT, VERSION, parse_command
from .session import (
    AgentCancelled,
    AgentFailure,
    AgentIdentity,
    CapturedImage,
    Conversation,
    image_block,
    log_stderr,
)

SEED_REPRODUCIBILITY = "not-supported"
"""ACP provides no seed or temperature parameter; the job seed only keys the local result cache."""

MAX_OUTPUT_IMAGE_BYTES = 32 * 1024 * 1024
"""Maximum accepted size (32 MiB) for a single generated image before Pillow decoding."""

MAX_OUTPUT_IMAGE_PIXELS = 64_000_000
"""Maximum accepted pixel count (64 Mpx) for a single generated image."""

MAX_EXTRA_IMAGES = 6
"""Maximum number of extra reference/sketch/neighbour images attached beyond Cut A and Cut B."""

_FILE_LINK_MD_RE = re.compile(r"!?\[[^\]]*\]\((file://[^)\s]+)\)")
_FILE_LINK_BARE_RE = re.compile(r"(file://[^\s<>)\"']+)")


@dataclass(frozen=True)
class GeneratePreset:
    name: str
    label: str
    command: tuple[str, ...]
    prompt_prefix: str = ""
    app_data_dir_flag: str | None = None


GENERATE_PRESETS: tuple[GeneratePreset, ...] = (
    GeneratePreset(
        name="codex",
        label="Codex",
        command=("npx", "-y", "@agentclientprotocol/codex-acp"),
        prompt_prefix="$imagegen ",
    ),
    GeneratePreset(
        name="agy",
        label="Antigravity",
        command=("agy", "acp", "--sandbox"),
        app_data_dir_flag="--app-data-dir",
    ),
)
"""The image-capable ACP agents offered as fixed-command presets."""


class AcpGenerateSettings(BaseModel):
    """Settings schema for `generate.acp-*`. Never includes an executable command."""

    model_config = ConfigDict(extra="forbid")

    max_input_side: int = Field(
        1024,
        ge=256,
        le=2048,
        description=(
            "Resize reference images so their longest side is at most this many pixels before sending"
        ),
    )
    timeout_sec: int = Field(
        300,
        ge=5,
        le=1800,
        description="Time limit for the whole job: starting the agent and generating all candidates",
    )


class _CandidateFailure(Exception):
    """One candidate turn failed to produce a valid image."""


def _generation_prompt(
    job_input: GenerateInput,
    extra_labels: list[str],
    *,
    prompt_prefix: str,
) -> str:
    lines: list[str] = [
        f"{prompt_prefix}Use your built-in image generation tool to draw 1 single still in-between "
        "comic/manga panel bridging Image 1 (Cut A: preceding cut) and Image 2 (Cut B: following cut).",
        "Keep exact character appearance, clothing, props, colors, line style, shading, aspect ratio, "
        "and background continuity with Image 1 and Image 2. Output one clean frame with no speech "
        "bubbles or text.",
    ]
    for idx, label in enumerate(extra_labels, start=3):
        lines.append(f"Image {idx} is {label}.")
    if job_input.prompt.strip():
        lines.append(f"Scene direction: {job_input.prompt.strip()}")
    if job_input.negative_prompt.strip():
        lines.append(f"Avoid: {job_input.negative_prompt.strip()}")
    if job_input.intent is not None and not job_input.intent.is_empty():
        lines.append("The author's intent:\n" + job_input.intent.as_text())
    if job_input.timing is not None:
        fraction = job_input.timing.fraction
        if fraction is not None:
            lines.append(
                f"The frame sits {fraction:.0%} of the way from Cut A to Cut B "
                f"(at {job_input.timing.time_sec:g} s)."
            )
        else:
            lines.append(f"Key time: {job_input.timing.time_sec:g} s.")
    lines.append("Do not use shell, terminal, or file tools. Return the generated image.")
    return "\n".join(lines)


def _variation_prompt(index: int, total: int, *, prompt_prefix: str) -> str:
    return (
        f"{prompt_prefix}Use your built-in image generation tool to draw 1 more distinct in-between "
        f"variation (candidate {index + 1} of {total}) bridging Cut A (Image 1) and Cut B (Image 2), "
        "keeping the same character, style, continuity, and scene direction. "
        "Do not use shell, terminal, or file tools. Return the generated image."
    )


def _extract_file_urls(text: str) -> list[str]:
    """Return unique `file://` URLs referenced in Markdown links or bare text, in order."""
    seen: set[str] = set()
    urls: list[str] = []
    for pattern in (_FILE_LINK_MD_RE, _FILE_LINK_BARE_RE):
        for match in pattern.finditer(text):
            url = match.group(1).rstrip(".,;:")
            if url not in seen:
                seen.add(url)
                urls.append(url)
    return urls


def _file_url_to_path(url: str) -> Path | None:
    """Convert a local `file://` URL to a Path; reject remote/UNC hosts and non-file schemes."""
    parsed = urlparse(url)
    if parsed.scheme.lower() != "file":
        return None
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        return None
    if not parsed.path:
        return None
    try:
        local = url2pathname(parsed.path)
    except (ValueError, OSError):
        return None
    if not local:
        return None
    path = Path(local)
    return path if path.is_absolute() else None


def _relative_under_root(candidate: Path, root: Path) -> Path | None:
    """Return `candidate` relative to canonical `root` without resolving symlinks, or None."""
    if ".." in candidate.parts:
        return None
    try:
        return candidate.relative_to(root)
    except ValueError:
        pass
    if sys.platform == "win32":
        norm_root = os.path.normcase(str(root))
        norm_cand = os.path.normcase(str(candidate))
        prefix = norm_root.rstrip("\\/") + os.sep
        if norm_cand.startswith(prefix):
            rel = str(candidate)[len(prefix) :]
            if rel and ".." not in Path(rel).parts:
                return Path(rel)
    return None


def _snapshot_regular_files(root: Path) -> set[Path]:
    """Collect canonical paths of existing regular files inside `root` without following symlinks."""
    found: set[Path] = set()
    if not root.exists():
        return found
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = [d for d in dirnames if not (current / d).is_symlink()]
        for name in filenames:
            entry = current / name
            try:
                st = os.lstat(entry)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                found.add(entry.resolve())
    return found


def _read_confined_file(
    url: str,
    root: Path,
    existing_files: set[Path],
    *,
    max_bytes: int = MAX_OUTPUT_IMAGE_BYTES,
) -> bytes | None:
    """Read a newly created regular file strictly inside `root`, rejecting symlinks and escapes."""
    candidate = _file_url_to_path(url)
    if candidate is None:
        return None
    rel = _relative_under_root(candidate, root)
    if rel is None or not rel.parts:
        return None
    if ".user_uploaded" in rel.parts:
        return None
    cur = root
    for part in rel.parts:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except OSError:
            return None
        if stat.S_ISLNK(st.st_mode):
            return None
    try:
        final_stat = os.lstat(cur)
    except OSError:
        return None
    if not stat.S_ISREG(final_stat.st_mode):
        return None
    try:
        resolved = cur.resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_relative_to(root) or resolved == root:
        return None
    if resolved in existing_files:
        return None
    if final_stat.st_size <= 0 or final_stat.st_size > max_bytes:
        raise _CandidateFailure(
            f"Generated image exceeds the {max_bytes // (1024 * 1024)} MiB size limit or is empty"
        )
    try:
        with cur.open("rb") as fh:
            data = fh.read(max_bytes + 1)
    except OSError:
        return None
    if not data or len(data) > max_bytes:
        raise _CandidateFailure(
            f"Generated image exceeds the {max_bytes // (1024 * 1024)} MiB size limit or is empty"
        )
    return data


def _decode_inline_image(captured: CapturedImage, *, max_bytes: int = MAX_OUTPUT_IMAGE_BYTES) -> bytes:
    """Decode base64 bytes from an inline ACP `ImageContentBlock` under `max_bytes`."""
    b64 = captured.data.strip()
    if not b64:
        raise _CandidateFailure("The agent returned an empty image block")
    max_b64_len = (max_bytes * 4) // 3 + 64
    if len(b64) > max_b64_len:
        raise _CandidateFailure(f"Generated image exceeds the {max_bytes // (1024 * 1024)} MiB size limit")
    try:
        raw = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError):
        raise _CandidateFailure("The agent returned malformed base64 image data") from None
    if not raw or len(raw) > max_bytes:
        raise _CandidateFailure(
            f"Generated image exceeds the {max_bytes // (1024 * 1024)} MiB size limit or is empty"
        )
    return raw


def _sanitize_and_save_png(
    raw: bytes,
    out_path: Path,
    *,
    max_pixels: int = MAX_OUTPUT_IMAGE_PIXELS,
) -> None:
    """Decode with Pillow under pixel caps, re-encode cleanly to PNG, and replace `out_path` atomically."""
    if not raw:
        raise _CandidateFailure("Generated image is empty")
    try:
        with Image.open(io.BytesIO(raw)) as opened:
            width, height = opened.size
            if width <= 0 or height <= 0 or width * height > max_pixels:
                raise _CandidateFailure(f"Generated image exceeds the {max_pixels // 1_000_000} Mpx limit")
            image = ImageOps.exif_transpose(opened)
            if image.width * image.height > max_pixels:
                raise _CandidateFailure(f"Generated image exceeds the {max_pixels // 1_000_000} Mpx limit")
            has_alpha = image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info
            clean = image.convert("RGBA" if has_alpha else "RGB")
    except _CandidateFailure:
        raise
    except (Image.DecompressionBombError, UnidentifiedImageError, OSError, ValueError) as exc:
        raise _CandidateFailure(f"Generated image could not be decoded: {exc}") from None

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=out_path.parent,
            prefix=f".{out_path.stem}.",
            suffix=".part",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            clean.save(tmp, format="PNG")
        os.replace(tmp_path, out_path)
        tmp_path = None
    except OSError as exc:
        raise _CandidateFailure(f"Could not write output image: {exc}") from None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


class AcpGenerate:
    """`generate.acp-<name>`: one ACP agent process per job, 1 candidate image per turn."""

    version = VERSION
    role = Role.GENERATE
    capabilities = frozenset({"two_references", "intent", "key_timing", "references"})
    settings_schema = AcpGenerateSettings
    resource = "agent"
    network = True
    uses_seed = True
    """Keep `uses_seed = True` so unseeded Generate clicks bypass the core result cache;
    `data.seed_reproducibility` records that ACP does not actually support seeds."""

    def __init__(
        self,
        name: str,
        label: str,
        command: list[str] | None = None,
        *,
        prompt_prefix: str = "",
        app_data_dir_flag: str | None = None,
    ) -> None:
        self.id = f"generate.acp-{name}"
        self.name = name
        self.label = label
        self.model_licence = AGENT_TERMS.get(name, ModelLicence(status="unknown"))
        self._command = list(command) if command else None
        self._prompt_prefix = prompt_prefix
        self._app_data_dir_flag = app_data_dir_flag

    # ---------------------------------------------------------------- the command

    def command(self) -> list[str]:
        """The agent command, or `ValueError` with the reason it is not available."""
        if self._command:
            return list(self._command)
        raw = os.environ.get(CUSTOM_COMMAND_ENV, "")
        if not raw.strip():
            raise ValueError(f"Set {CUSTOM_COMMAND_ENV} to the ACP agent command to use {self.label}")
        try:
            command = parse_command(raw)
        except ValueError as e:
            raise ValueError(f"{CUSTOM_COMMAND_ENV} is not a valid command: {e}") from None
        if not command or not command[0].strip():
            raise ValueError(f"{CUSTOM_COMMAND_ENV} is empty")
        return command

    def _resolve(self) -> tuple[str, list[str]]:
        command = self.command()
        exe = shutil.which(command[0])
        if exe is None:
            raise ValueError(f"Agent command not found: {command[0]}")
        return exe, command[1:]

    @property
    def unavailable_reason(self) -> str | None:
        try:
            self._resolve()
        except ValueError as e:
            return str(e)
        return None

    def health(self) -> Health:
        reason = self.unavailable_reason
        if reason:
            return Health(status=HealthStatus.UNAVAILABLE, message=reason)
        return Health.ok("Starts the agent for each job; the agent's own login is used")

    # ---------------------------------------------------------------- running

    def run(self, job: Job, settings: AcpGenerateSettings, progress: Progress) -> Result:
        """Generate image candidates with the configured ACP agent."""
        assert isinstance(job.input, GenerateInput)
        job_input: GenerateInput = job.input
        try:
            exe, base_args = self._resolve()
        except ValueError as e:
            return Result.failure(str(e), seed=job.seed)

        progress.check_cancelled()
        progress.report(0.05, "starting the agent")

        outputs: list[Path] = []
        partial_error: str | None = None
        tool_call_ids: list[str] = []
        revised_prompts: list[str] = []
        attempts = 0

        with contextlib.ExitStack() as stack:
            cwd = Path(
                stack.enter_context(
                    tempfile.TemporaryDirectory(prefix="komadirector-acp-gen-", ignore_cleanup_errors=True)
                )
            )
            args = list(base_args)
            confined_dir: Path | None = None
            if self._app_data_dir_flag:
                raw_data_dir = Path(
                    stack.enter_context(
                        tempfile.TemporaryDirectory(
                            prefix="komadirector-acp-data-", ignore_cleanup_errors=True
                        )
                    )
                )
                confined_dir = raw_data_dir.resolve(strict=True)
                args.extend([self._app_data_dir_flag, str(confined_dir)])

            conversation = Conversation(exe, args, cwd, progress, settings.timeout_sec, VERSION)

            async def _drive(conv: Conversation) -> None:
                nonlocal attempts, partial_error
                if not conv.images:
                    raise AgentFailure("The agent does not accept images")
                input_blocks, extra_labels = await asyncio.to_thread(
                    self._encode_inputs, job_input, settings.max_input_side
                )
                total = job_input.count
                for index in range(total):
                    progress.check_cancelled()
                    progress.report(
                        0.1 + 0.85 * (index / total),
                        f"generating candidate {index + 1}/{total}",
                    )
                    if index == 0:
                        text_prompt = _generation_prompt(
                            job_input, extra_labels, prompt_prefix=self._prompt_prefix
                        )
                        turn_blocks: list[TextContentBlock | ImageContentBlock] = [
                            TextContentBlock(type="text", text=text_prompt),
                            *input_blocks,
                        ]
                    else:
                        turn_blocks = [
                            TextContentBlock(
                                type="text",
                                text=_variation_prompt(index, total, prompt_prefix=self._prompt_prefix),
                            )
                        ]

                    pre_files = _snapshot_regular_files(confined_dir) if confined_dir is not None else set()
                    attempts += 1
                    try:
                        reply_text = await conv.ask(turn_blocks)
                        turn_images = conv.transcript.take_images()
                        for tid in conv.transcript.take_tool_call_ids():
                            if tid not in tool_call_ids:
                                tool_call_ids.append(tid)
                        for rp in conv.transcript.take_revised_prompts():
                            if rp not in revised_prompts:
                                revised_prompts.append(rp)

                        raw_bytes = self._extract_candidate_bytes(
                            turn_images, reply_text, confined_dir, pre_files
                        )
                        out_path = job.output_dir / f"candidate_{index + 1:03d}.png"
                        await asyncio.to_thread(_sanitize_and_save_png, raw_bytes, out_path)
                    except AgentCancelled:
                        raise
                    except (_CandidateFailure, AgentFailure, RequestError) as exc:
                        reason = str(exc) or type(exc).__name__
                        if not outputs:
                            raise AgentFailure(reason) from None
                        partial_error = f"candidate {index + 1}/{total}: {reason}"
                        break
                    outputs.append(out_path)
                    progress.report(
                        0.1 + 0.85 * ((index + 1) / total),
                        f"candidate {index + 1}/{total}",
                    )

            try:
                asyncio.run(conversation.run(_drive))
            except AgentCancelled:
                raise Cancelled() from None
            except Cancelled:
                raise
            except AgentFailure as e:
                self._log(conversation)
                return Result.failure(str(e), seed=job.seed, model=self._model(conversation.identity))
            except RequestError as e:
                self._log(conversation)
                return Result.failure(
                    f"The agent reported an error: {str(e)[:300] or type(e).__name__}",
                    seed=job.seed,
                    model=self._model(conversation.identity),
                )
            except OSError as e:
                self._log(conversation)
                return Result.failure(f"Could not start or reach the agent: {e}", seed=job.seed)
            except Exception as e:
                self._log(conversation)
                return Result.failure(
                    f"The conversation with the agent failed: {type(e).__name__}: {e}"[:400],
                    seed=job.seed,
                )

        progress.report(1.0, "done")
        identity = conversation.identity
        agent_data: dict[str, JsonValue] = {
            "plugin": self.name,
            "name": identity.name,
            "version": identity.version,
            "model": identity.model,
            "attempts": attempts,
            "tool_call_ids": list(tool_call_ids),
            "refused_permissions": list(conversation.transcript.refused),
        }
        if revised_prompts:
            agent_data["revised_prompts"] = list(revised_prompts)
        data: dict[str, JsonValue] = {
            "seed_reproducibility": SEED_REPRODUCIBILITY,
            "candidate_count": len(outputs),
            "requested_count": job_input.count,
            DATA_AGENT: agent_data,
        }
        if partial_error is not None:
            data["partial_error"] = partial_error
        return Result.success(
            outputs,
            data=data,
            seed=job.seed,
            model=self._model(identity),
        )

    # ---------------------------------------------------------------- helpers

    @staticmethod
    def _encode_inputs(job_input: GenerateInput, max_side: int) -> tuple[list[ImageContentBlock], list[str]]:
        blocks = [
            image_block(job_input.cut_a, max_side=max_side, label="Cut A image"),
            image_block(job_input.cut_b, max_side=max_side, label="Cut B image"),
        ]
        extras: list[tuple[Path, str]] = [
            (ref, "a character/identity reference: keep it consistent") for ref in job_input.references
        ]
        if job_input.sketch is not None:
            extras.append((job_input.sketch, "the author's rough layout sketch: follow its composition"))
        if job_input.neighbor_before is not None:
            extras.append((job_input.neighbor_before, "the preceding context cut before Cut A"))
        if job_input.neighbor_after is not None:
            extras.append((job_input.neighbor_after, "the following context cut after Cut B"))

        labels: list[str] = []
        for path, label in extras[:MAX_EXTRA_IMAGES]:
            blocks.append(image_block(path, max_side=max_side, label="Reference image"))
            labels.append(label)
        return blocks, labels

    @staticmethod
    def _extract_candidate_bytes(
        turn_images: list[CapturedImage],
        reply_text: str,
        confined_dir: Path | None,
        pre_files: set[Path],
    ) -> bytes:
        if turn_images:
            return _decode_inline_image(turn_images[0])
        if confined_dir is not None:
            urls = _extract_file_urls(reply_text)
            for url in urls:
                raw = _read_confined_file(url, confined_dir, pre_files)
                if raw is not None:
                    return raw
            if urls:
                raise _CandidateFailure(
                    "The agent referenced a file outside the confined per-job folder "
                    "(or an invalid/existing file)"
                )
        raise _CandidateFailure("The agent returned no generated image")

    def _model(self, identity: AgentIdentity) -> str:
        """For `Result.model`: the agent as it reports itself, and its model when it names one."""
        if identity.name is None:
            return f"acp:{self.name} (the agent did not report its name)"
        text = f"acp:{identity.name}"
        if identity.version:
            text += f"@{identity.version}"
        if identity.model:
            text += f" model={identity.model}"
        return text

    @staticmethod
    def _log(conversation: Conversation) -> None:
        """The agent's last stderr lines go to the core's log, not into the project (may hold secrets)."""
        log_stderr(logging.getLogger(__name__), conversation.stderr)


def generate_presets() -> list[AcpGenerate]:
    return [
        AcpGenerate(
            p.name,
            p.label,
            list(p.command),
            prompt_prefix=p.prompt_prefix,
            app_data_dir_flag=p.app_data_dir_flag,
        )
        for p in GENERATE_PRESETS
    ]


def generate_custom(
    command: list[str] | None = None,
    *,
    prompt_prefix: str = "",
    app_data_dir_flag: str | None = None,
) -> AcpGenerate:
    """`generate.acp-custom`: the command from `KOMADIRECTOR_ACP_AGENT_COMMAND`, or `command` if given."""
    return AcpGenerate(
        CUSTOM,
        "a custom ACP agent",
        command,
        prompt_prefix=prompt_prefix,
        app_data_dir_flag=app_data_dir_flag,
    )
