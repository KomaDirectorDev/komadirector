"""Generic ComfyUI workflow-pack plugin package for KomaDirector."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

import httpx

from .catalog import NodeSearchPage, describe_node, fetch_object_info, search_nodes
from .client import (
    COMFYUI_TOKEN_ENV,
    COMFYUI_URL_ENV,
    DEFAULT_COMFYUI_URL,
    DEFAULT_MAX_JOB_OUTPUT_BYTES,
    DEFAULT_MAX_OUTPUT_FILE_BYTES,
    ComfyUIClient,
    ComfyUIError,
    ComfyUIUnreachableError,
)
from .diff import DiffChange, GraphDiff, diff_packs
from .pack import (
    BUNDLED_PACKS_DIR,
    BypassSpec,
    ConditionalBypass,
    InputBinding,
    MappingSpec,
    ModelLicenseInfo,
    ModelSpec,
    NodeTarget,
    OutputSpec,
    ParameterSpec,
    RewireAction,
    WorkflowPack,
    apply_mapping,
    build_settings_model,
    load_bundled_packs,
    load_pack,
    load_packs_from_dir,
)
from .plugin import (
    COMFYUI_PACKS_DIR_ENV,
    ComfyUIPlugin,
    PackHealthReport,
    check_pack_health,
    check_packs_health,
)
from .safety import NodeSafety, NodeTier, classify_node, classify_nodes
from .store import (
    WORKFLOWS_DIR_NAME,
    PackMeta,
    PackOrigin,
    ProjectWorkflowStore,
    RevisionRecord,
    WorkflowStoreError,
    load_project_packs,
    slug_for_pack_id,
)
from .validate import (
    IssueCode,
    ValidationIssue,
    ValidationReport,
    normalize_model_licence,
    validate_candidate,
    validate_candidate_live,
)

__all__ = [
    "BUNDLED_PACKS_DIR",
    "COMFYUI_PACKS_DIR_ENV",
    "COMFYUI_TOKEN_ENV",
    "COMFYUI_URL_ENV",
    "DEFAULT_COMFYUI_URL",
    "DEFAULT_MAX_JOB_OUTPUT_BYTES",
    "DEFAULT_MAX_OUTPUT_FILE_BYTES",
    "WORKFLOWS_DIR_NAME",
    "BypassSpec",
    "ComfyUIClient",
    "ComfyUIError",
    "ComfyUIPlugin",
    "ComfyUIUnreachableError",
    "ConditionalBypass",
    "DiffChange",
    "GraphDiff",
    "InputBinding",
    "IssueCode",
    "MappingSpec",
    "ModelLicenseInfo",
    "ModelSpec",
    "NodeSafety",
    "NodeSearchPage",
    "NodeTarget",
    "NodeTier",
    "OutputSpec",
    "PackHealthReport",
    "PackMeta",
    "PackOrigin",
    "ParameterSpec",
    "ProjectWorkflowStore",
    "RevisionRecord",
    "RewireAction",
    "ValidationIssue",
    "ValidationReport",
    "WorkflowPack",
    "WorkflowStoreError",
    "apply_mapping",
    "build_settings_model",
    "check_pack_health",
    "check_packs_health",
    "classify_node",
    "classify_nodes",
    "describe_node",
    "diff_packs",
    "fetch_object_info",
    "load_bundled_packs",
    "load_pack",
    "load_packs_from_dir",
    "load_project_packs",
    "normalize_model_licence",
    "plugins",
    "project_plugins",
    "search_nodes",
    "slug_for_pack_id",
    "validate_candidate",
    "validate_candidate_live",
]


def plugins(
    *,
    base_url: str | None = None,
    packs_dir: Path | None = None,
    transport: httpx.BaseTransport | None = None,
) -> list[ComfyUIPlugin]:
    """Entry-point factory returning one ``ComfyUIPlugin`` per bundled (and optional custom) pack."""
    packs = load_bundled_packs()
    extra_dir = packs_dir
    if extra_dir is None:
        env_dir = os.environ.get(COMFYUI_PACKS_DIR_ENV, "").strip()
        if env_dir:
            extra_dir = Path(env_dir)
    if extra_dir is not None and extra_dir.is_dir():
        by_id = {p.mapping.id: p for p in packs}
        for custom in load_packs_from_dir(extra_dir, origin="user"):
            by_id[custom.mapping.id] = custom
        packs = list(by_id.values())
    return [ComfyUIPlugin(pack, base_url=base_url, transport=transport) for pack in packs]


def project_plugins(
    project_folder: Path,
    *,
    base_url: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> list[ComfyUIPlugin]:
    """Return one ``ComfyUIPlugin`` per active project-local workflow pack in ``<project>/workflows/``."""
    packs = load_project_packs(project_folder)
    return [ComfyUIPlugin(pack, base_url=base_url, transport=transport) for pack in packs]


def _project_plugin_factories(
    project_folder: Path,
    *,
    base_url: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> list[Callable[[], ComfyUIPlugin]]:
    """Project-plugin entry point returning one lazy factory per active pack for fault isolation."""
    store = ProjectWorkflowStore(project_folder)

    def make_factory(slug: str) -> Callable[[], ComfyUIPlugin]:
        def load_one() -> ComfyUIPlugin:
            return ComfyUIPlugin(store.load_pack(slug), base_url=base_url, transport=transport)

        return load_one

    return [make_factory(slug) for slug in store.active_pack_slugs()]
