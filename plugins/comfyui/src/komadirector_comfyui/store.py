"""Project-local ComfyUI workflow pack storage and immutable revision snapshots.

Layout under a KomaDirector project folder (folder convention only; nothing in ``project.json``):

    <project>/
      workflows/
        <pack-slug>/
          workflow.json          # Active ComfyUI API-format graph
          mapping.json           # Active KomaDirector mapping (schema_version: 1)
          meta.json              # Origin (bundled/user/scratch), active flag, current rev, history
          revisions/
            r0001/
              workflow.json      # Immutable snapshot of each revision
              mapping.json
              diff.json          # Optional structural diff from parent revision
            r0002/
              ...

Bundled packs (``BUNDLED_PACKS_DIR``) and user-level packs (``KOMADIRECTOR_COMFYUI_PACKS_DIR``) are
never modified. Every file write is atomic (temporary file + fsync + replace), and existing
``revisions/rNNNN/`` snapshots are never overwritten or deleted on edit, revert, or deactivation so
historical run records remain reconstructible (FR-19).
"""

from __future__ import annotations

import copy
import json
import os
import re
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .pack import (
    BUNDLED_PACKS_DIR,
    MappingSpec,
    WorkflowGraph,
    WorkflowPack,
    _parse_workflow_graph,
    _sha256_bytes,
    build_settings_model,
    load_pack,
)
from .plugin import COMFYUI_PACKS_DIR_ENV

WORKFLOWS_DIR_NAME = "workflows"
REVISIONS_DIR_NAME = "revisions"
META_FILE_NAME = "meta.json"
WORKFLOW_FILE_NAME = "workflow.json"
MAPPING_FILE_NAME = "mapping.json"
DIFF_FILE_NAME = "diff.json"

SLUG_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
REVISION_PATTERN = re.compile(r"^r([0-9]{4,})$")

PackOrigin = Literal["bundled", "user", "scratch"]

_REPLACE_RETRY_SECONDS = 2.0
_REPLACE_RETRY_INTERVAL = 0.05


class WorkflowStoreError(ValueError):
    """Invalid project-local workflow pack operation or corrupted snapshot."""


class RevisionRecord(BaseModel):
    """One immutable revision entry in ``meta.json``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=REVISION_PATTERN.pattern)
    parent: str | None = Field(default=None, pattern=REVISION_PATTERN.pattern)
    created_at: str = Field(min_length=1)
    workflow_hash: str = Field(min_length=1)
    mapping_hash: str = Field(min_length=1)
    note: str = ""


class PackMeta(BaseModel):
    """Metadata stored in ``<project>/workflows/<slug>/meta.json``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    pack_id: str = Field(min_length=1)
    slug: str = Field(pattern=SLUG_PATTERN.pattern)
    origin: PackOrigin
    origin_pack_id: str | None = None
    active: bool = True
    current_revision: str = Field(pattern=REVISION_PATTERN.pattern)
    revisions: list[RevisionRecord] = Field(default_factory=list)
    created_at: str = Field(min_length=1)
    updated_at: str = Field(min_length=1)

    def revision_record(self, revision_id: str) -> RevisionRecord | None:
        for rec in self.revisions:
            if rec.id == revision_id:
                return rec
        return None


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _validate_slug(slug: str) -> str:
    if not isinstance(slug, str) or not SLUG_PATTERN.match(slug) or ".." in slug or slug.endswith((".", " ")):
        raise WorkflowStoreError(f"invalid workflow pack slug {slug!r}")
    return slug


def _validate_revision_id(revision_id: str) -> str:
    if not isinstance(revision_id, str) or not REVISION_PATTERN.match(revision_id):
        raise WorkflowStoreError(f"invalid revision id {revision_id!r}")
    return revision_id


def slug_for_pack_id(pack_id: str) -> str:
    """Derive a safe folder slug under ``<project>/workflows/`` from a plugin id."""
    return _validate_slug(pack_id)


def _serialize_json(data: Any) -> bytes:
    return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _replace_file(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
    """Windows-safe atomic replace tolerating brief reader/indexer locks."""
    deadline = time.monotonic() + _REPLACE_RETRY_SECONDS
    while True:
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if sys.platform != "win32" or time.monotonic() >= deadline or not Path(src).exists():
                raise
            time.sleep(_REPLACE_RETRY_INTERVAL)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` atomically via a temp file + fsync + replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        _replace_file(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _check_not_readonly_tier(target: Path) -> None:
    resolved = target.resolve()
    bundled = BUNDLED_PACKS_DIR.resolve()
    if resolved == bundled or resolved.is_relative_to(bundled):
        raise WorkflowStoreError("bundled workflow packs are read-only and cannot be modified")
    user_dir_env = os.environ.get(COMFYUI_PACKS_DIR_ENV, "").strip()
    if user_dir_env:
        user_dir = Path(user_dir_env).resolve()
        if resolved == user_dir or resolved.is_relative_to(user_dir):
            raise WorkflowStoreError("user-level workflow packs are read-only for project edits")


def _coerce_mapping(mapping: MappingSpec | dict[str, Any]) -> MappingSpec:
    if isinstance(mapping, MappingSpec):
        return mapping
    try:
        return MappingSpec.model_validate(mapping)
    except ValidationError as exc:
        raise WorkflowStoreError(f"invalid mapping.json: {exc}") from None


def _validate_candidate(
    workflow_bytes: bytes,
    mapping_bytes: bytes,
    *,
    origin_label: str,
) -> tuple[WorkflowGraph, MappingSpec, str, str]:
    workflow = _parse_workflow_graph(workflow_bytes, origin_label)
    try:
        mapping = MappingSpec.model_validate_json(mapping_bytes)
    except ValueError as exc:
        raise WorkflowStoreError(f"{origin_label}: invalid mapping.json: {exc}") from None
    wf_hash = _sha256_bytes(workflow_bytes)
    map_hash = _sha256_bytes(mapping_bytes)
    pack = WorkflowPack(
        mapping=mapping,
        workflow=workflow,
        workflow_hash=wf_hash,
        mapping_hash=map_hash,
    )
    try:
        pack.validate_references()
        build_settings_model(pack).model_json_schema()
    except Exception as exc:
        raise WorkflowStoreError(f"{origin_label}: {exc}") from None
    return workflow, mapping, wf_hash, map_hash


class ProjectWorkflowStore:
    """Manages project-local workflow packs and immutable revision snapshots under ``workflows/``."""

    def __init__(self, project_folder: Path) -> None:
        self.project_folder = Path(project_folder).resolve()
        self.workflows_dir = self.project_folder / WORKFLOWS_DIR_NAME
        _check_not_readonly_tier(self.workflows_dir)

    def _pack_dir(self, slug: str) -> Path:
        valid = _validate_slug(slug)
        root = self.workflows_dir.resolve()
        target = (self.workflows_dir / valid).resolve()
        if not target.is_relative_to(root) or target == root:
            raise WorkflowStoreError(f"workflow pack slug escapes workflows directory: {slug!r}")
        _check_not_readonly_tier(target)
        return target

    def _revision_dir(self, slug: str, revision_id: str) -> Path:
        pack_dir = self._pack_dir(slug)
        valid_rev = _validate_revision_id(revision_id)
        rev_root = (pack_dir / REVISIONS_DIR_NAME).resolve()
        target = (pack_dir / REVISIONS_DIR_NAME / valid_rev).resolve()
        if not target.is_relative_to(rev_root) or target == rev_root:
            raise WorkflowStoreError(f"revision id escapes revisions directory: {revision_id!r}")
        return target

    def _snapshot_rel_paths(self, slug: str, revision_id: str) -> tuple[str, str]:
        prefix = f"{WORKFLOWS_DIR_NAME}/{slug}/{REVISIONS_DIR_NAME}/{revision_id}"
        return f"{prefix}/{WORKFLOW_FILE_NAME}", f"{prefix}/{MAPPING_FILE_NAME}"

    def _next_revision_id(self, pack_dir: Path, meta: PackMeta | None) -> str:
        highest = 0
        if meta is not None:
            for rec in meta.revisions:
                match = REVISION_PATTERN.match(rec.id)
                if match:
                    highest = max(highest, int(match.group(1)))
        rev_root = pack_dir / REVISIONS_DIR_NAME
        if rev_root.is_dir():
            for child in rev_root.iterdir():
                match = REVISION_PATTERN.match(child.name)
                if match:
                    highest = max(highest, int(match.group(1)))
        return f"r{highest + 1:04d}"

    def _write_revision_and_activate(
        self,
        *,
        slug: str,
        pack_dir: Path,
        revision_id: str,
        workflow_bytes: bytes,
        mapping_bytes: bytes,
        meta: PackMeta,
        diff: dict[str, Any] | None,
    ) -> WorkflowPack:
        rev_dir = self._revision_dir(slug, revision_id)
        if rev_dir.exists():
            raise WorkflowStoreError(f"revision {revision_id!r} for {slug!r} already exists and is immutable")
        # 1. Write immutable snapshot files first.
        _atomic_write_bytes(rev_dir / WORKFLOW_FILE_NAME, workflow_bytes)
        _atomic_write_bytes(rev_dir / MAPPING_FILE_NAME, mapping_bytes)
        if diff is not None:
            _atomic_write_bytes(rev_dir / DIFF_FILE_NAME, _serialize_json(diff))

        # 2. Atomically update active pack files and metadata.
        _atomic_write_bytes(pack_dir / WORKFLOW_FILE_NAME, workflow_bytes)
        _atomic_write_bytes(pack_dir / MAPPING_FILE_NAME, mapping_bytes)
        _atomic_write_bytes(
            pack_dir / META_FILE_NAME,
            _serialize_json(meta.model_dump(mode="json")),
        )
        return self.load_pack(slug)

    def create_pack(
        self,
        workflow: WorkflowGraph,
        mapping: MappingSpec | dict[str, Any],
        *,
        origin: PackOrigin = "scratch",
        origin_pack_id: str | None = None,
        slug: str | None = None,
        diff: dict[str, Any] | None = None,
        note: str = "",
    ) -> WorkflowPack:
        """Create a project-local workflow pack (or reactivate an inactive one) with an immutable snapshot."""
        spec = _coerce_mapping(mapping)
        pack_slug = _validate_slug(slug) if slug is not None else slug_for_pack_id(spec.id)
        pack_dir = self._pack_dir(pack_slug)

        existing_meta: PackMeta | None = None
        meta_path = pack_dir / META_FILE_NAME
        if meta_path.is_file():
            existing_meta = self.load_meta(pack_slug)
            if existing_meta.active:
                raise WorkflowStoreError(
                    f"project workflow pack {pack_slug!r} already exists; use save_revision() to update it"
                )
            if existing_meta.pack_id != spec.id:
                raise WorkflowStoreError(
                    f"slug {pack_slug!r} belongs to {existing_meta.pack_id!r}, cannot reuse for {spec.id!r}"
                )
        elif (pack_dir / WORKFLOW_FILE_NAME).exists() or (pack_dir / MAPPING_FILE_NAME).exists():
            raise WorkflowStoreError(f"project workflow pack {pack_slug!r} already exists on disk")

        workflow_bytes = _serialize_json(workflow)
        mapping_bytes = _serialize_json(spec.model_dump(mode="json", exclude_none=True))
        _, validated_spec, wf_hash, map_hash = _validate_candidate(
            workflow_bytes,
            mapping_bytes,
            origin_label=f"{pack_slug}",
        )

        now = _now_iso()
        rev_id = self._next_revision_id(pack_dir, existing_meta)
        record = RevisionRecord(
            id=rev_id,
            parent=existing_meta.current_revision if existing_meta is not None else None,
            created_at=now,
            workflow_hash=wf_hash,
            mapping_hash=map_hash,
            note=note,
        )
        if existing_meta is not None:
            meta = existing_meta.model_copy(
                update={
                    "active": True,
                    "current_revision": rev_id,
                    "revisions": [*existing_meta.revisions, record],
                    "updated_at": now,
                }
            )
        else:
            meta = PackMeta(
                pack_id=validated_spec.id,
                slug=pack_slug,
                origin=origin,
                origin_pack_id=origin_pack_id,
                active=True,
                current_revision=rev_id,
                revisions=[record],
                created_at=now,
                updated_at=now,
            )

        return self._write_revision_and_activate(
            slug=pack_slug,
            pack_dir=pack_dir,
            revision_id=rev_id,
            workflow_bytes=workflow_bytes,
            mapping_bytes=mapping_bytes,
            meta=meta,
            diff=diff,
        )

    def copy_from_pack(
        self,
        base_pack: WorkflowPack,
        *,
        origin: Literal["bundled", "user"] | None = None,
        new_id: str | None = None,
        slug: str | None = None,
        workflow: WorkflowGraph | None = None,
        mapping: MappingSpec | dict[str, Any] | None = None,
        diff: dict[str, Any] | None = None,
        note: str = "",
    ) -> WorkflowPack:
        """Copy-on-edit a bundled or user workflow pack into ``workflows/`` without modifying the source."""
        if origin is not None:
            pack_origin: PackOrigin = origin
        elif base_pack.origin in ("bundled", "user"):
            pack_origin = base_pack.origin
        else:
            pack_origin = "bundled"

        wf = copy.deepcopy(base_pack.workflow) if workflow is None else workflow
        if mapping is None:
            spec = (
                base_pack.mapping.model_copy(update={"id": new_id})
                if new_id is not None
                else base_pack.mapping
            )
        else:
            spec = _coerce_mapping(mapping)
            if new_id is not None and spec.id != new_id:
                spec = spec.model_copy(update={"id": new_id})

        return self.create_pack(
            wf,
            spec,
            origin=pack_origin,
            origin_pack_id=base_pack.mapping.id,
            slug=slug,
            diff=diff,
            note=note,
        )

    def save_revision(
        self,
        slug: str,
        workflow: WorkflowGraph,
        mapping: MappingSpec | dict[str, Any],
        *,
        diff: dict[str, Any] | None = None,
        note: str = "",
    ) -> WorkflowPack:
        """Validate and save a new immutable revision snapshot for an existing project-local pack."""
        pack_slug = _validate_slug(slug)
        pack_dir = self._pack_dir(pack_slug)
        meta = self.load_meta(pack_slug)
        if not meta.active:
            raise WorkflowStoreError(f"project workflow pack {pack_slug!r} is inactive")

        spec = _coerce_mapping(mapping)
        if spec.id != meta.pack_id:
            raise WorkflowStoreError(
                f"revision for {pack_slug!r} must keep pack id {meta.pack_id!r}, got {spec.id!r}"
            )

        workflow_bytes = _serialize_json(workflow)
        mapping_bytes = _serialize_json(spec.model_dump(mode="json", exclude_none=True))
        _, _, wf_hash, map_hash = _validate_candidate(
            workflow_bytes,
            mapping_bytes,
            origin_label=f"{pack_slug}",
        )

        now = _now_iso()
        rev_id = self._next_revision_id(pack_dir, meta)
        record = RevisionRecord(
            id=rev_id,
            parent=meta.current_revision,
            created_at=now,
            workflow_hash=wf_hash,
            mapping_hash=map_hash,
            note=note,
        )
        updated_meta = meta.model_copy(
            update={
                "current_revision": rev_id,
                "revisions": [*meta.revisions, record],
                "updated_at": now,
            }
        )
        return self._write_revision_and_activate(
            slug=pack_slug,
            pack_dir=pack_dir,
            revision_id=rev_id,
            workflow_bytes=workflow_bytes,
            mapping_bytes=mapping_bytes,
            meta=updated_meta,
            diff=diff,
        )

    def revert_to_revision(self, slug: str, revision_id: str) -> WorkflowPack:
        """Restore active pack files from an earlier immutable snapshot without deleting any revisions."""
        pack_slug = _validate_slug(slug)
        valid_rev = _validate_revision_id(revision_id)
        pack_dir = self._pack_dir(pack_slug)
        meta = self.load_meta(pack_slug)
        record = meta.revision_record(valid_rev)
        if record is None:
            raise WorkflowStoreError(f"unknown revision {valid_rev!r} for workflow pack {pack_slug!r}")

        rev_dir = self._revision_dir(pack_slug, valid_rev)
        wf_path = rev_dir / WORKFLOW_FILE_NAME
        map_path = rev_dir / MAPPING_FILE_NAME
        if not wf_path.is_file() or not map_path.is_file():
            raise WorkflowStoreError(f"snapshot files missing for {pack_slug!r} revision {valid_rev!r}")
        workflow_bytes = wf_path.read_bytes()
        mapping_bytes = map_path.read_bytes()
        _, _, wf_hash, map_hash = _validate_candidate(
            workflow_bytes,
            mapping_bytes,
            origin_label=f"{pack_slug}@{valid_rev}",
        )
        if wf_hash != record.workflow_hash or map_hash != record.mapping_hash:
            raise WorkflowStoreError(f"snapshot hash mismatch for {pack_slug!r} revision {valid_rev!r}")

        updated_meta = meta.model_copy(
            update={
                "active": True,
                "current_revision": valid_rev,
                "updated_at": _now_iso(),
            }
        )
        _atomic_write_bytes(pack_dir / WORKFLOW_FILE_NAME, workflow_bytes)
        _atomic_write_bytes(pack_dir / MAPPING_FILE_NAME, mapping_bytes)
        _atomic_write_bytes(
            pack_dir / META_FILE_NAME,
            _serialize_json(updated_meta.model_dump(mode="json")),
        )
        return self.load_pack(pack_slug)

    def deactivate_pack(self, slug: str) -> PackMeta:
        """Disable a project-local override so bundled/user packs resume, keeping snapshots intact."""
        pack_slug = _validate_slug(slug)
        pack_dir = self._pack_dir(pack_slug)
        meta = self.load_meta(pack_slug)
        updated = meta.model_copy(update={"active": False, "updated_at": _now_iso()})
        _atomic_write_bytes(
            pack_dir / META_FILE_NAME,
            _serialize_json(updated.model_dump(mode="json")),
        )
        (pack_dir / WORKFLOW_FILE_NAME).unlink(missing_ok=True)
        (pack_dir / MAPPING_FILE_NAME).unlink(missing_ok=True)
        return updated

    def load_meta(self, slug: str) -> PackMeta:
        pack_slug = _validate_slug(slug)
        meta_path = self._pack_dir(pack_slug) / META_FILE_NAME
        if not meta_path.is_file():
            raise WorkflowStoreError(f"workflow pack {pack_slug!r} has no {META_FILE_NAME}")
        try:
            return PackMeta.model_validate_json(meta_path.read_bytes())
        except ValueError as exc:
            raise WorkflowStoreError(f"{meta_path}: invalid metadata: {exc}") from None

    def load_revision(
        self,
        slug: str,
        revision_id: str,
        *,
        verify_hashes: bool = True,
    ) -> WorkflowPack:
        """Load one historical immutable revision snapshot for inspection or exact re-run."""
        pack_slug = _validate_slug(slug)
        valid_rev = _validate_revision_id(revision_id)
        rev_dir = self._revision_dir(pack_slug, valid_rev)
        wf_rel, map_rel = self._snapshot_rel_paths(pack_slug, valid_rev)
        pack = load_pack(
            rev_dir,
            origin="project",
            revision=valid_rev,
            workflow_snapshot=wf_rel,
            mapping_snapshot=map_rel,
        )
        if verify_hashes and (self._pack_dir(pack_slug) / META_FILE_NAME).is_file():
            meta = self.load_meta(pack_slug)
            record = meta.revision_record(valid_rev)
            if record is not None and (
                pack.workflow_hash != record.workflow_hash or pack.mapping_hash != record.mapping_hash
            ):
                raise WorkflowStoreError(f"snapshot hash mismatch for {pack_slug!r} revision {valid_rev!r}")
        return pack

    def load_pack(self, slug: str) -> WorkflowPack:
        """Load the active project-local pack for ``slug`` with revision and snapshot metadata."""
        pack_slug = _validate_slug(slug)
        pack_dir = self._pack_dir(pack_slug)
        meta_path = pack_dir / META_FILE_NAME
        revision: str | None = None
        wf_rel: str | None = None
        map_rel: str | None = None
        if meta_path.is_file():
            meta = self.load_meta(pack_slug)
            if not meta.active:
                raise WorkflowStoreError(f"project workflow pack {pack_slug!r} is inactive")
            revision = meta.current_revision
            rev_dir = self._revision_dir(pack_slug, revision)
            if (rev_dir / WORKFLOW_FILE_NAME).is_file() and (rev_dir / MAPPING_FILE_NAME).is_file():
                wf_rel, map_rel = self._snapshot_rel_paths(pack_slug, revision)
        return load_pack(
            pack_dir,
            origin="project",
            revision=revision,
            workflow_snapshot=wf_rel,
            mapping_snapshot=map_rel,
        )

    def list_packs(self, *, include_inactive: bool = False) -> list[PackMeta]:
        """List metadata for all managed project-local packs under ``<project>/workflows/``."""
        if not self.workflows_dir.is_dir():
            return []
        metas: list[PackMeta] = []
        for child in sorted(self.workflows_dir.iterdir()):
            if child.name.startswith((".", "_")) or not child.is_dir():
                continue
            if not (child / META_FILE_NAME).is_file():
                continue
            meta = self.load_meta(child.name)
            if include_inactive or meta.active:
                metas.append(meta)
        return metas

    def active_pack_slugs(self) -> list[str]:
        """Return folder slugs of active workflow packs under ``<project>/workflows/``."""
        if not self.workflows_dir.is_dir():
            return []
        slugs: list[str] = []
        for child in sorted(self.workflows_dir.iterdir()):
            if child.name.startswith((".", "_")) or not child.is_dir():
                continue
            meta_path = child / META_FILE_NAME
            if meta_path.is_file():
                try:
                    meta = PackMeta.model_validate_json(meta_path.read_bytes())
                except ValueError:
                    # Include corrupt packs so load_pack / PluginRegistry surfaces the LoadProblem.
                    slugs.append(child.name)
                    continue
                if not meta.active:
                    continue
                slugs.append(child.name)
            elif (child / WORKFLOW_FILE_NAME).is_file() and (child / MAPPING_FILE_NAME).is_file():
                slugs.append(child.name)
        return slugs

    def load_active_packs(self) -> list[WorkflowPack]:
        """Load every active project-local workflow pack in deterministic slug order."""
        return [self.load_pack(slug) for slug in self.active_pack_slugs()]


def load_project_packs(project_folder: Path) -> list[WorkflowPack]:
    """Load every active project-local workflow pack from ``<project_folder>/workflows/``."""
    return ProjectWorkflowStore(project_folder).load_active_packs()
