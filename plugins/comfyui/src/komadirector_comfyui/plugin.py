"""Generic ComfyUI plugin built around declarative workflow packs.

One ``ComfyUIPlugin`` class drives any workflow pack (``t2i``, ``i2i``, ``flf2v``, or user packs)
over ComfyUI's HTTP API. Because ComfyUI is GPL-3.0, this plugin never imports or vendors ComfyUI
code and can run in-process, in a separate process (``ProcessPlugin``), or behind KomaDirector's
remote plugin server (``RemotePlugin``) on the machine hosting ComfyUI.
"""

from __future__ import annotations

import contextlib
import os
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from komadirector.plugins import (
    DATA_MODEL_LICENCE,
    Cancelled,
    GenerateInput,
    Health,
    HealthStatus,
    Job,
    ModelLicence,
    MotionInput,
    Progress,
    Result,
    Role,
    WorkflowBase,
    WorkflowNodeSearchResult,
    WorkflowPackRead,
    WorkflowSafetyReport,
    WorkflowValidationResult,
    WorkflowWriteResult,
)
from pydantic import BaseModel, ValidationError

from .client import (
    COMFYUI_TOKEN_ENV,
    COMFYUI_URL_ENV,
    DEFAULT_COMFYUI_URL,
    DEFAULT_MAX_JOB_OUTPUT_BYTES,
    DEFAULT_MAX_OUTPUT_FILE_BYTES,
    ComfyUIClient,
    ComfyUIError,
    ComfyUIUnreachableError,
    collect_provenance,
    extract_input_choices,
)
from .pack import (
    InputBinding,
    WorkflowPack,
    apply_mapping,
    build_settings_model,
)

COMFYUI_PACKS_DIR_ENV = "KOMADIRECTOR_COMFYUI_PACKS_DIR"
_MAX_COMFY_SEED = (1 << 53) - 1
_SAFE_EXT = re.compile(r"^\.[a-z0-9]{1,8}$")


@dataclass(frozen=True)
class PackHealthReport:
    """Missing ComfyUI nodes and model files for one workflow pack."""

    pack_id: str
    missing_nodes: tuple[str, ...]
    missing_models: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.missing_nodes and not self.missing_models

    def summary(self) -> str:
        if self.ok:
            return f"{self.pack_id}: all required nodes and models are available"
        parts: list[str] = []
        if self.missing_nodes:
            parts.append(f"missing nodes: {', '.join(self.missing_nodes)}")
        if self.missing_models:
            parts.append(f"missing models: {', '.join(self.missing_models)}")
        return f"{self.pack_id}: {'; '.join(parts)}"


def check_pack_health(pack: WorkflowPack, object_info: dict[str, Any]) -> PackHealthReport:
    """Compare ``pack``'s required nodes and default models against ComfyUI ``/object_info``."""
    missing_nodes = tuple(node_type for node_type in pack.required_node_types if node_type not in object_info)
    missing_models: list[str] = []
    for model in pack.mapping.models:
        node = pack.workflow[model.node]
        class_type = str(node["class_type"])
        if model.parameter is not None:
            expected: Any = pack.mapping.parameters[model.parameter].default
        else:
            expected = node["inputs"].get(model.input)
        expected_str = "" if expected is None else str(expected).strip()
        if model.optional and expected_str.lower() in ("", "none"):
            continue
        node_info = object_info.get(class_type)
        if not isinstance(node_info, dict):
            continue
        choices = extract_input_choices(node_info, model.input)
        if choices is not None and expected_str not in choices:
            missing_models.append(f"{model.name}={expected_str}")
    return PackHealthReport(
        pack_id=pack.mapping.id,
        missing_nodes=missing_nodes,
        missing_models=tuple(missing_models),
    )


UNREACHABLE_HINT = " (start ComfyUI, or set its address in Settings > Connections)"
"""Added to an unreachable-server message: where the user fixes it."""


def check_packs_health(
    packs: Sequence[WorkflowPack],
    client: ComfyUIClient,
) -> dict[str, PackHealthReport]:
    """Inspect missing nodes and models for several workflow packs in one ``/object_info`` call."""
    object_info = client.get_object_info(timeout=client.health_timeout_sec)
    return {pack.mapping.id: check_pack_health(pack, object_info) for pack in packs}


def _safe_suffix(filename: str, *, default: str) -> str:
    ext = Path(filename).suffix.lower()
    return ext if _SAFE_EXT.match(ext) else default


def _extract_history_outputs(
    history_entry: dict[str, Any],
    *,
    output_nodes: Sequence[str],
    media_keys: Sequence[str],
) -> list[dict[str, Any]]:
    raw_outputs = history_entry.get("outputs")
    if not isinstance(raw_outputs, dict):
        return []
    node_ids = list(output_nodes) if output_nodes else sorted(raw_outputs)
    collected: list[dict[str, Any]] = []
    for node_id in node_ids:
        node_out = raw_outputs.get(node_id)
        if not isinstance(node_out, dict):
            continue
        for key in media_keys:
            items = node_out.get(key)
            if not isinstance(items, list):
                continue
            for item in items:
                if isinstance(item, dict) and isinstance(item.get("filename"), str):
                    collected.append(item)
    return collected


def _attach_model_versions(
    active_models: list[dict[str, Any]],
    system_stats: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    raw_versions = system_stats.get("models") if isinstance(system_stats, dict) else None
    versions_map = raw_versions if isinstance(raw_versions, dict) else {}
    enriched: list[dict[str, Any]] = []
    for entry in active_models:
        item = dict(entry)
        ver = versions_map.get(item["file"])
        if ver is not None:
            item["version"] = str(ver)
        enriched.append(item)
    return enriched


def _declared_licence(pack: WorkflowPack) -> ModelLicence:
    declared = pack.mapping.model_license
    if declared is None:
        return ModelLicence(status="unknown")
    values = declared.model_dump(exclude_unset=True)
    if any(model.parameter for model in pack.mapping.models):
        values["notes"] = (
            "Applies to the pack's default models. Check the terms for any replacement or add-on. "
            + declared.notes
        ).strip()
    try:
        return ModelLicence.model_validate(values)
    except ValidationError:
        return ModelLicence(status="unknown", notes="The workflow pack supplied invalid licence metadata.")


def _resolved_model_licence(pack: WorkflowPack, active_models: Sequence[dict[str, Any]]) -> ModelLicence:
    mapping = pack.mapping
    default_files = {}
    for model in mapping.models:
        parameter = mapping.parameters.get(model.parameter) if model.parameter is not None else None
        default_files[model.node, model.input] = (
            parameter.default
            if parameter is not None
            else pack.workflow[model.node]["inputs"].get(model.input)
        )
    if any(model["file"] != str(default_files[model["node"], model["input"]]) for model in active_models):
        return ModelLicence(status="unknown", notes="This run used a replacement or add-on model.")
    return _declared_licence(pack)


def _default_model_ref(pack: WorkflowPack, active_models: Sequence[dict[str, Any]] = ()) -> str:
    if active_models:
        return f"comfyui:{pack.mapping.id}:{active_models[0]['file']}"
    return f"comfyui:{pack.mapping.id}"


class ComfyUIPlugin:
    """Generic KomaDirector plugin backed by one ComfyUI workflow pack over HTTP."""

    def __init__(
        self,
        pack: WorkflowPack,
        *,
        base_url: str | None = None,
        transport: httpx.BaseTransport | None = None,
        request_timeout_sec: float = 30.0,
        health_timeout_sec: float = 2.0,
        job_timeout_sec: float = 600.0,
        poll_interval_sec: float = 0.25,
        max_output_file_bytes: int = DEFAULT_MAX_OUTPUT_FILE_BYTES,
        max_job_output_bytes: int = DEFAULT_MAX_JOB_OUTPUT_BYTES,
    ) -> None:
        self.pack = pack
        self.id = pack.mapping.id
        self.version = pack.mapping.version
        self.role = pack.mapping.role
        self.capabilities: frozenset[str] = frozenset(pack.mapping.capabilities)
        self.settings_schema: type[BaseModel] = build_settings_model(pack)
        self.resource = pack.mapping.resource
        # Talks HTTP to a ComfyUI server that may be on another machine, with an optional token: the
        # assistant's permission modes never run its jobs unasked (core `assistant/permissions.py`).
        self.network = True
        self.uses_seed = pack.mapping.uses_seed
        # Base URL is never a user setting (prevents untrusted project run records from
        # redirecting requests or tokens to another host, matching).
        self._explicit_base_url = base_url
        self._transport = transport
        self._request_timeout_sec = request_timeout_sec
        self._health_timeout_sec = health_timeout_sec
        self._job_timeout_sec = job_timeout_sec
        self._poll_interval_sec = poll_interval_sec
        self._max_output_file_bytes = max_output_file_bytes
        self._max_job_output_bytes = max_job_output_bytes
        # Remote-server in-memory revision tracking (used only when project_folder is None).
        self._remote_base_pack: WorkflowPack | None = None
        self._remote_revisions: list[tuple[str, str | None, str, WorkflowPack, str]] = []

    def _set_pack(self, pack: WorkflowPack) -> None:
        """Swap the active pack in place (used only when hosted remotely without a local project store)."""
        self.pack = pack
        self.id = pack.mapping.id
        self.version = pack.mapping.version
        self.role = pack.mapping.role
        self.capabilities = frozenset(pack.mapping.capabilities)
        self.settings_schema = build_settings_model(pack)
        self.resource = pack.mapping.resource
        self.uses_seed = pack.mapping.uses_seed

    def cache_tag(self) -> str:
        """The pack's workflow and mapping hashes: an edited pack runs again at the same version."""
        return f"{self.pack.workflow_hash}:{self.pack.mapping_hash}"

    # -------------------------------------------------------------- WorkflowEditable protocol

    def read_workflow_pack(self, project_folder: Path | None = None) -> WorkflowPackRead:
        from .workflow_edit import read_pack_view

        return read_pack_view(self, project_folder)

    def list_workflow_nodes(
        self,
        *,
        query: str = "",
        category: str = "",
        input_type: str = "",
        output_type: str = "",
        tiers: Sequence[str] | None = None,
        offset: int = 0,
        limit: int = 20,
        include_choices_for: Sequence[str] = (),
    ) -> WorkflowNodeSearchResult:
        from .workflow_edit import search_plugin_nodes

        return search_plugin_nodes(
            self,
            query=query,
            category=category,
            input_type=input_type,
            output_type=output_type,
            tiers=tiers,
            offset=offset,
            limit=limit,
            include_choices_for=include_choices_for,
        )

    def validate_workflow_edit(
        self,
        *,
        workflow: dict[str, Any] | None = None,
        mapping: dict[str, Any] | None = None,
        ops: Sequence[dict[str, Any]] | None = None,
        new_pack: bool = False,
    ) -> WorkflowValidationResult:
        from .workflow_edit import validate_plugin_edit

        return validate_plugin_edit(self, workflow=workflow, mapping=mapping, ops=ops, new_pack=new_pack)

    def apply_workflow_edit(
        self,
        project_folder: Path | None,
        workflow: dict[str, Any],
        mapping: dict[str, Any],
        *,
        diff: dict[str, Any] | None = None,
        note: str = "",
        expected: WorkflowBase | None = None,
        operation_key: str | None = None,
    ) -> WorkflowWriteResult:
        """Write an edit (compared with `expected` and written in one step)."""
        from .workflow_edit import apply_plugin_edit

        return apply_plugin_edit(
            self,
            project_folder,
            workflow,
            mapping,
            diff=diff,
            note=note,
            expected=expected,
            operation_key=operation_key,
        )

    def create_workflow_pack(
        self,
        project_folder: Path | None,
        pack_id: str,
        role: str,
        workflow: dict[str, Any],
        mapping: dict[str, Any],
        *,
        base_plugin_id: str | None = None,
        diff: dict[str, Any] | None = None,
        note: str = "",
        expected: WorkflowBase | None = None,
        operation_key: str | None = None,
    ) -> WorkflowWriteResult:
        """Create a project-local pack (refused when `expected` says absent and one exists)."""
        from .workflow_edit import create_plugin_pack

        return create_plugin_pack(
            self,
            project_folder,
            pack_id,
            role,
            workflow,
            mapping,
            base_plugin_id=base_plugin_id,
            diff=diff,
            note=note,
            expected=expected,
            operation_key=operation_key,
        )

    def revert_workflow_pack(
        self,
        project_folder: Path | None,
        revision_id: str | None = None,
        *,
        expected: WorkflowBase | None = None,
        operation_key: str | None = None,
    ) -> WorkflowWriteResult:
        """Revert to a revision or the base pack (compared with `expected` and written in one step)."""
        from .workflow_edit import revert_plugin_pack

        return revert_plugin_pack(
            self, project_folder, revision_id, expected=expected, operation_key=operation_key
        )

    def supports_conditional_workflow_write(self) -> bool:
        """Its writes compare an expected base atomically (opt-in for core workflow editing)."""
        return True

    def workflow_target(self) -> str | None:
        """Packs live in the project folder or in this process: writes have a confirmed outcome."""
        return None

    def check_workflow_safety(self) -> WorkflowSafetyReport:
        from .workflow_edit import check_plugin_safety

        return check_plugin_safety(self)

    @property
    def model_licence(self) -> ModelLicence:
        """The licence the active pack declares for its default models."""
        return _declared_licence(self.pack)

    def _client(self) -> ComfyUIClient:
        # The token first: the core sets the address before the token, so a token read here never goes with
        # the default address that was in force before it.
        token = os.environ.get(COMFYUI_TOKEN_ENV, "").strip() or None
        url = (
            self._explicit_base_url
            if self._explicit_base_url is not None
            else os.environ.get(COMFYUI_URL_ENV, DEFAULT_COMFYUI_URL)
        )
        return ComfyUIClient(
            base_url=url,
            transport=self._transport,
            request_timeout_sec=self._request_timeout_sec,
            health_timeout_sec=self._health_timeout_sec,
            job_timeout_sec=self._job_timeout_sec,
            poll_interval_sec=self._poll_interval_sec,
            auth_token=token,
            max_output_file_bytes=self._max_output_file_bytes,
            max_job_output_bytes=self._max_job_output_bytes,
        )

    def health(self) -> Health:
        """Verify ComfyUI reachability and list any missing nodes or models for this pack."""
        client = self._client()
        try:
            object_info = client.get_object_info(timeout=client.health_timeout_sec)
        except ComfyUIUnreachableError as exc:
            return Health(status=HealthStatus.UNAVAILABLE, message=f"{exc}{UNREACHABLE_HINT}")
        report = check_pack_health(self.pack, object_info)
        if not report.ok:
            return Health(status=HealthStatus.UNAVAILABLE, message=report.summary())
        return Health.ok(f"ComfyUI ready at {client.base_url} ({self.pack.mapping.name})")

    def _raw_source_value(self, job: Job, source: str, *, seed_value: int | None) -> Any:
        """Read one ``InputSource`` value from the current contract v2 Job / Role input."""
        inp = job.input
        if source == "seed":
            return seed_value
        if isinstance(inp, (GenerateInput, MotionInput)):
            if source == "cut_a":
                return inp.cut_a
            if source == "cut_b":
                return inp.cut_b
            if source == "prompt":
                return inp.prompt if inp.prompt.strip() else None
            if source == "negative_prompt":
                return inp.negative_prompt if inp.negative_prompt.strip() else None
            if source == "intent":
                return inp.intent.as_text() if inp.intent is not None and not inp.intent.is_empty() else None
            if source == "timing_time_sec":
                return inp.timing.time_sec if inp.timing is not None else None
            if source == "timing_prev_time_sec":
                return inp.timing.prev_time_sec if inp.timing is not None else None
            if source == "timing_next_time_sec":
                return inp.timing.next_time_sec if inp.timing is not None else None
            if source == "timing_fraction":
                return inp.timing.fraction if inp.timing is not None else None
            if source == "references":
                return inp.references if inp.references else None
            if source == "reference_first":
                return inp.references[0] if inp.references else None
            if source == "neighbor_before":
                return inp.neighbor_before
            if source == "neighbor_after":
                return inp.neighbor_after
        if isinstance(inp, GenerateInput):
            if source == "base":
                return inp.base
            if source == "mask":
                return inp.mask
            if source == "sketch":
                return inp.sketch
        elif isinstance(inp, MotionInput):
            if source == "duration_frames":
                return inp.duration_frames
            if source == "fps":
                return inp.fps
            if source == "middle_first":
                return inp.middle[0] if inp.middle else None
        return None

    def _upload_cached(
        self,
        path: Path,
        *,
        upload_name: str,
        is_mask: bool,
        uploaded: dict[tuple[Path, bool], str],
        client: ComfyUIClient,
        http: httpx.Client,
        progress: Progress,
    ) -> str:
        cache_key = (path, is_mask)
        if cache_key not in uploaded:
            uploaded[cache_key] = client.upload_image(
                http,
                path,
                upload_name=upload_name,
                is_mask=is_mask,
                progress=progress,
            )
        return uploaded[cache_key]

    def _resolve_inputs(
        self,
        pack: WorkflowPack,
        job: Job,
        *,
        seed_value: int | None,
        uploaded: dict[tuple[Path, bool], str],
        client: ComfyUIClient,
        http: httpx.Client,
        progress: Progress,
    ) -> dict[str, Any]:
        resolved: dict[str, Any] = {}
        for name, binding in pack.mapping.inputs.items():
            raw = self._resolve_single_binding(job, binding, seed_value=seed_value)
            if isinstance(raw, Path):
                resolved[name] = self._upload_cached(
                    raw,
                    upload_name=f"komadirector_{job.id}_{name}.png",
                    is_mask=binding.is_mask,
                    uploaded=uploaded,
                    client=client,
                    http=http,
                    progress=progress,
                )
            elif isinstance(raw, tuple) and raw and all(isinstance(p, Path) for p in raw):
                resolved[name] = [
                    self._upload_cached(
                        p,
                        upload_name=f"komadirector_{job.id}_{name}_{idx}.png",
                        is_mask=binding.is_mask,
                        uploaded=uploaded,
                        client=client,
                        http=http,
                        progress=progress,
                    )
                    for idx, p in enumerate(raw)
                ]
            else:
                resolved[name] = raw
        return resolved

    def _resolve_single_binding(
        self,
        job: Job,
        binding: InputBinding,
        *,
        seed_value: int | None,
    ) -> Any:
        val = self._raw_source_value(job, binding.source, seed_value=seed_value)
        if val is None and binding.fallback_source is not None:
            val = self._raw_source_value(job, binding.fallback_source, seed_value=seed_value)
        if val is None and binding.fallback_value is not None:
            val = binding.fallback_value
        return val

    def run(self, job: Job, settings: BaseModel, progress: Progress) -> Result:
        """Execute this workflow pack on the configured ComfyUI server over HTTP.

        The whole job, its record included, uses the pack that is active as it starts: on a plugin
        server an edit may swap the active pack while the job runs, and counts from the next job on.
        """
        pack = self.pack
        role = pack.mapping.role
        progress.check_cancelled()
        if role is Role.GENERATE:
            if not isinstance(job.input, GenerateInput):
                return Result.failure(
                    f"{pack.mapping.id} expects GenerateInput, got {type(job.input).__name__}",
                    seed=job.seed,
                    model=_default_model_ref(pack),
                )
            if job.input.mask is not None and job.input.base is None:
                return Result.failure(
                    "a mask needs a base image to apply to",
                    seed=job.seed,
                    model=_default_model_ref(pack),
                )
            total = job.input.count
            file_prefix = "cand"
            default_ext = ".png"
        elif role is Role.MOTION:
            if not isinstance(job.input, MotionInput):
                return Result.failure(
                    f"{pack.mapping.id} expects MotionInput, got {type(job.input).__name__}",
                    seed=job.seed,
                    model=_default_model_ref(pack),
                )
            total = 1
            file_prefix = "clip"
            default_ext = ".mp4"
        else:
            return Result.failure(
                f"{pack.mapping.id}: unsupported role {role.value!r}",
                seed=job.seed,
                model=_default_model_ref(pack),
            )

        client = self._client()
        client_id = f"komadirector-{uuid.uuid4().hex[:12]}"
        uploaded: dict[tuple[Path, bool], str] = {}
        outputs: list[Path] = []
        prompt_ids: list[str] = []
        active_models: list[dict[str, Any]] = []
        last_workflow: dict[str, dict[str, Any]] | None = None
        partial_error: str | None = None
        object_info: dict[str, Any] = {}
        system_stats: dict[str, Any] | None = None
        installed_custom_nodes: dict[str, str] = {}

        with client.open_client() as http:
            # Capture server node/version provenance once per job (best-effort on 404,
            # fail fast if the server is completely unreachable).
            try:
                object_info = client.get_object_info(http, progress=progress)
            except ComfyUIUnreachableError as exc:
                if "cannot reach ComfyUI" in str(exc):
                    return Result.failure(
                        f"{exc}{UNREACHABLE_HINT}", seed=job.seed, model=_default_model_ref(pack)
                    )
                object_info = {}
            system_stats = client.get_system_stats(http, progress=progress)
            installed_custom_nodes = client.get_custom_node_versions(http, progress=progress)

            job_bytes = 0
            for index in range(total):
                progress.check_cancelled()
                step_label = (
                    f"generating candidate {index + 1}/{total}"
                    if role is Role.GENERATE
                    else "generating motion clip"
                )
                progress.report(index / total, step_label)
                cand_seed = (job.seed + index) % _MAX_COMFY_SEED if job.seed is not None else index
                prompt_id: str | None = None
                waiting_started = False
                cand_outputs: list[Path] = []
                cand_bytes = 0
                try:
                    resolved = self._resolve_inputs(
                        pack,
                        job,
                        seed_value=cand_seed,
                        uploaded=uploaded,
                        client=client,
                        http=http,
                        progress=progress,
                    )
                    workflow, run_models = apply_mapping(pack, settings, resolved)
                    active_models = _attach_model_versions(run_models, system_stats)
                    last_workflow = workflow
                    prompt_id = client.queue_prompt(http, workflow, client_id=client_id, progress=progress)
                    prompt_ids.append(prompt_id)
                    progress.check_cancelled()
                    waiting_started = True
                    history_entry = client.wait_for_history(http, prompt_id, progress=progress)
                    media_items = _extract_history_outputs(
                        history_entry,
                        output_nodes=pack.mapping.outputs.nodes,
                        media_keys=pack.mapping.outputs.media_keys,
                    )
                    if not media_items:
                        raise ComfyUIError(f"ComfyUI prompt {prompt_id} produced no output files")
                    for sub_idx, item in enumerate(media_items):
                        ext = _safe_suffix(str(item["filename"]), default=default_ext)
                        suffix = f"_{sub_idx + 1}" if len(media_items) > 1 else ""
                        out_path = job.output_dir / f"{file_prefix}_{index + 1:02d}{suffix}{ext}"
                        written = client.download_output(
                            http,
                            item,
                            dest=out_path,
                            max_file_bytes=client.max_output_file_bytes,
                            max_remaining_job_bytes=client.max_job_output_bytes - job_bytes - cand_bytes,
                            progress=progress,
                        )
                        cand_bytes += written
                        cand_outputs.append(out_path)
                    outputs.extend(cand_outputs)
                    job_bytes += cand_bytes
                except Cancelled:
                    if prompt_id is not None and not waiting_started:
                        client.cancel_prompt(http, prompt_id)
                    for path in cand_outputs:
                        with contextlib.suppress(OSError):
                            path.unlink(missing_ok=True)
                    raise
                except (ComfyUIError, ValueError) as exc:
                    for path in cand_outputs:
                        with contextlib.suppress(OSError):
                            path.unlink(missing_ok=True)
                    if not outputs:
                        return Result.failure(
                            str(exc),
                            seed=job.seed,
                            model=_default_model_ref(pack, active_models),
                        )
                    partial_error = f"candidate {index + 1}/{total}: {exc}"
                    break
                done_label = f"candidate {index + 1}/{total}" if role is Role.GENERATE else "clip ready"
                progress.report((index + 1) / total, done_label)

        provenance = collect_provenance(
            last_workflow if last_workflow is not None else pack.workflow,
            object_info=object_info,
            system_stats=system_stats,
            installed_custom_nodes=installed_custom_nodes,
        )
        data: dict[str, Any] = {
            "pack_id": pack.mapping.id,
            "workflow_hash": pack.workflow_hash,
            "mapping_hash": pack.mapping_hash,
            "comfyui_version": provenance["comfyui_version"],
            "prompt_ids": prompt_ids,
            "models": active_models,
            "nodes": provenance["nodes"],
            "custom_nodes": provenance["custom_nodes"],
            "output_count": len(outputs),
            "requested_count": total,
        }
        if pack.revision is not None:
            data["workflow_revision"] = pack.revision
        if pack.workflow_snapshot is not None:
            data["workflow_snapshot"] = pack.workflow_snapshot
        if pack.mapping_snapshot is not None:
            data["mapping_snapshot"] = pack.mapping_snapshot
        licence = _resolved_model_licence(pack, active_models)
        data[DATA_MODEL_LICENCE] = licence.to_json()
        if pack.mapping.model_license is not None:
            data["model_license"] = pack.mapping.model_license.model_dump(
                mode="json", exclude={"no_service_use", "attribution_required"}
            )
        if partial_error is not None:
            data["partial_error"] = partial_error

        return Result.success(
            outputs,
            data=data,
            seed=job.seed,
            model=_default_model_ref(pack, active_models),
        )
