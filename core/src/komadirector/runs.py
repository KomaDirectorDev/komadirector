"""Run records and the result cache (FR-19, FR-20).

Every job of a project leaves a record `runs/<job id>.json` when it finishes, whatever the outcome:
plugin id and version, the full settings, seed, inputs (project-relative paths with SHA-256
hashes), outputs, data, model, state, error, timing and the cache key. Its outputs, if any, are in
`runs/<job id>/`.

Cache: the key hashes the plugin id and version, the input *contents* (not their paths), the full
settings and the seed (left out for plugins with `uses_seed = False`). A succeeded run whose
outputs still exist is reused for an identical key; the new job then succeeds without running the
plugin and its outputs point at the earlier run's files. A job without an explicit seed gets a
random one, so asking for new candidates never hits the cache.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import threading
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, JsonValue, ValidationError
from pydantic.alias_generators import to_camel

from . import __version__
from .fileio import replace_file
from .jobs import JobInfo, JobState
from .plugins import (
    CACHE_TAG_DEFAULT,
    CONTRACT_VERSION,
    DATA_MODEL_LICENCE,
    USES_SEED_DEFAULT,
    JobInput,
    ModelLicence,
    Plugin,
    RenderInput,
    Result,
    Role,
    load_render_timeline,
    model_licence,
)
from .project.model import RelPath

RUNS_FOLDER = "runs"
RECORD_VERSION = 1


class RecordGapClass(BaseModel):
    """A gap's class as a run record keeps it. Looser than the project model on purpose: a record
    written by a newer core (a new class, a new field) still reads."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        json_schema_serialization_defaults_required=True,
        extra="ignore",
    )

    value: str
    by: str | None = None
    run_id: str | None = None


class GapRoute(BaseModel):
    """Which engine ran for a gap of which class: the gap's class when the job was submitted,
    the plugin the Fill workspace suggested for that class, and whether the author followed it."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        json_schema_serialization_defaults_required=True,
        extra="ignore",
    )

    gap: tuple[str, str]
    gap_class: RecordGapClass | None
    """None when the gap had no class yet."""
    suggested: str | None
    """Id of the suggested plugin; None when nothing was suggested."""
    chosen: str
    """Id of the plugin that ran."""
    followed: bool | None
    """Whether the chosen plugin is the suggested one; None when nothing was suggested."""


class RunRecord(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        json_schema_serialization_defaults_required=True,
        extra="ignore",
    )

    version: int = RECORD_VERSION
    id: str
    plugin_id: str
    plugin_version: str
    role: Role
    tag: str
    state: JobState
    error: str | None
    settings: dict[str, JsonValue]
    seed: int
    input: dict[str, JsonValue]
    """The role input with project-relative paths."""
    input_hashes: dict[str, str]
    """Project-relative input path -> SHA-256 of its content."""
    outputs: list[RelPath]
    """Project-relative output files (succeeded runs only)."""
    data: dict[str, JsonValue]
    model: str | None
    model_licence: ModelLicence | None = None
    """Snapshot of the licence for these outputs. Older records have no snapshot."""
    cache_key: str
    cached_from: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    elapsed_sec: float | None
    core_version: str
    contract_version: str
    stage: Literal["preview", "final"] = "final"
    """`preview`: a quick run before the final one; not a gap candidate unless kept."""
    follows: str | None = None
    """Id of the preview run this final run finalizes: same plugin, input and seed."""
    settings_diff: dict[str, JsonValue] = {}
    """Settings that differ between a preview and its final: `{name: {"preview": v, "final": v}}`."""
    route: GapRoute | None = None
    """For a generate or motion run of a gap: the gap's class and the engine choice."""


class CacheKey(BaseModel):
    """What a job is, independent of where its files are: the cache key and the record's inputs."""

    key: str
    input: dict[str, JsonValue]
    input_hashes: dict[str, str]
    settings: dict[str, JsonValue]
    model_licence: ModelLicence | None = None


class FileHasher:
    """SHA-256 of files, remembered per (path, size, mtime) so unchanged files are read once."""

    def __init__(self) -> None:
        self._memo: dict[tuple[str, int, int], str] = {}
        self._lock = threading.Lock()

    def __call__(self, path: Path) -> str:
        st = path.stat()
        memo_key = (str(path.resolve()), st.st_size, st.st_mtime_ns)
        with self._lock:
            if memo_key in self._memo:
                return self._memo[memo_key]
        h = hashlib.sha256()
        with path.open("rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
        digest = h.hexdigest()
        with self._lock:
            self._memo[memo_key] = digest
        return digest


def _rel(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


class RunStore:
    """The run records of one project folder, with an in-memory cache index."""

    def __init__(self, project_folder: Path, hasher: FileHasher | None = None) -> None:
        self.root = Path(project_folder)
        self.folder = self.root / RUNS_FOLDER
        self._hash = hasher or FileHasher()
        self._lock = threading.Lock()
        self._records: dict[str, RunRecord] | None = None  # loaded on first use

    # -------------------------------------------------------------- keys

    def cache_key(self, plugin: Plugin, job_input: JobInput, settings: BaseModel, seed: int) -> CacheKey:
        """Describe a job for its record and compute its cache key (hashes the input files)."""
        record_input: dict[str, JsonValue] = {}
        keyed_input: dict[str, JsonValue] = {}
        hashes: dict[str, str] = {}

        def path_value(p: Path) -> tuple[str, str]:
            rel = _rel(p, self.root)
            digest = self._hash(p)
            hashes[rel] = digest
            return rel, f"sha256:{digest}"

        dumped = job_input.model_dump(mode="json")
        for name in type(job_input).model_fields:
            value = getattr(job_input, name)
            if isinstance(value, Path):
                record_input[name], keyed_input[name] = path_value(value)
            elif isinstance(value, tuple) and value and all(isinstance(v, Path) for v in value):
                pairs = [path_value(v) for v in value]
                record_input[name] = [r for r, _ in pairs]
                keyed_input[name] = [k for _, k in pairs]
            else:
                record_input[name] = keyed_input[name] = dumped[name]
        if isinstance(job_input, RenderInput):
            # The timeline file names its images by path: key and record their content too, so a
            # changed image is a new render. Recorded in input_hashes, not in the input.
            # The API confines every image to the project folder; `path_value` raises otherwise.
            # v2 adds clips and backdrops, keyed the same way.
            images: list[JsonValue] = [
                path_value(file)[1] for file in load_render_timeline(job_input.timeline).files()
            ]
            keyed_input["timeline_images"] = images
        settings_json: dict[str, JsonValue] = settings.model_dump(mode="json")
        uses_seed = getattr(plugin, "uses_seed", USES_SEED_DEFAULT)
        material = {
            "plugin": plugin.id,
            "version": plugin.version,
            "role": str(job_input.role),
            "input": keyed_input,
            "settings": settings_json,
            "seed": seed if uses_seed else None,
        }
        cache_tag = getattr(plugin, "cache_tag", None)
        tag = cache_tag() if callable(cache_tag) else CACHE_TAG_DEFAULT
        if tag:  # absent for most plugins, so their existing keys stay valid
            material["tag"] = str(tag)
        canonical = json.dumps(material, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return CacheKey(
            key=hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
            input=record_input,
            input_hashes=hashes,
            settings=settings_json,
            model_licence=model_licence(plugin),
        )

    # -------------------------------------------------------------- records

    def _loaded(self) -> dict[str, RunRecord]:
        if self._records is None:
            records: dict[str, RunRecord] = {}
            for path in sorted(self.folder.glob("*.json")) if self.folder.is_dir() else []:
                try:
                    record = RunRecord.model_validate_json(path.read_bytes())
                except (OSError, ValidationError) as e:
                    print(f"KomaDirector: skipping unreadable run record {path}: {e}", file=sys.stderr)
                    continue
                records[record.id] = record
            self._records = records
        return self._records

    def list(self) -> list[RunRecord]:
        with self._lock:
            return sorted(self._loaded().values(), key=lambda r: r.created_at)

    def get(self, run_id: str) -> RunRecord | None:
        with self._lock:
            return self._loaded().get(run_id)

    def media_provenance(self, paths: Sequence[str], copied_from: dict[str, str]) -> Sequence[RunRecord]:
        """Find the runs that made the given media, including their recorded file inputs.

        `copied_from` maps derived copies to their run IDs. Cache hits still point to the
        original output files, and their input paths can differ from the original run's.
        """
        records = {record.id: record for record in self.list() if record.state is JobState.SUCCEEDED}
        producers = {
            output: record
            for record in records.values()
            if record.cached_from is None
            for output in record.outputs
        }
        visited: dict[str, RunRecord] = {}
        pending = list(reversed(paths))
        while pending:
            path = pending.pop()
            record = producers.get(path) or records.get(copied_from.get(path, ""))
            while record is not None and record.cached_from is not None:
                # A derived image copied a cached result. Follow its actual producer.
                if record.id in visited:
                    break
                visited[record.id] = record
                record = records.get(record.cached_from)
            if record is not None and record.id not in visited:
                visited[record.id] = record
                pending.extend(reversed(record.input_hashes))
        return [record for record in visited.values() if record.cached_from is None]

    def lookup(self, key: str) -> RunRecord | None:
        """The newest succeeded run with this key whose outputs all still exist inside the project."""
        with self._lock:
            hits = [
                r for r in self._loaded().values() if r.cache_key == key and r.state is JobState.SUCCEEDED
            ]
        for record in sorted(hits, key=lambda r: r.created_at, reverse=True):
            if self.outputs_available(record):
                return record
        return None

    def outputs_available(self, record: RunRecord) -> bool:
        root = self.root.resolve()
        resolved = [(self.root / output).resolve() for output in record.outputs]
        return all(path.is_relative_to(root) and path.is_file() for path in resolved)

    def cached_result(self, record: RunRecord) -> Result:
        root = self.root.resolve()
        paths = [(self.root / o).resolve() for o in record.outputs]
        if any(not p.is_relative_to(root) for p in paths):
            raise ValueError("cached output escapes project folder")
        return Result.success(
            paths,
            data=record.data,
            seed=record.seed,
            model=record.model,
        )

    def record(
        self, info: JobInfo, plugin: Plugin, key: CacheKey, route: GapRoute | None = None
    ) -> RunRecord:
        """Write the record of a finished job (atomically) and index it."""
        licence: ModelLicence | None = key.model_licence or ModelLicence(status="unknown")
        if info.cached_from is not None:
            original = self.get(info.cached_from)
            licence = original.model_licence if original is not None else None
        elif DATA_MODEL_LICENCE in info.data:
            try:
                licence = ModelLicence.model_validate(info.data[DATA_MODEL_LICENCE])
            except ValidationError:
                licence = ModelLicence(status="unknown", notes="The run supplied invalid licence metadata.")
        record = RunRecord(
            id=info.id,
            plugin_id=info.plugin_id,
            plugin_version=info.plugin_version,
            role=info.role,
            tag=info.tag,
            state=info.state,
            error=info.error,
            settings=key.settings,
            seed=info.seed,
            input=key.input,
            input_hashes=key.input_hashes,
            outputs=[_rel(p, self.root) for p in info.outputs],
            data=info.data,
            model=info.model,
            model_licence=licence,
            cache_key=key.key,
            cached_from=info.cached_from,
            created_at=info.created_at,
            started_at=info.started_at,
            finished_at=info.finished_at,
            elapsed_sec=info.elapsed_sec,
            core_version=__version__,
            contract_version=CONTRACT_VERSION,
            stage=info.stage,
            follows=info.follows,
            settings_diff=info.settings_diff,
            route=route,
        )
        _write_json(self.folder / f"{record.id}.json", record.model_dump(mode="json", by_alias=True))
        with self._lock:
            self._loaded()[record.id] = record
        return record


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.stem}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        replace_file(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
