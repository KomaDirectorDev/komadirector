"""Records of the changes an assistant agent made (principle 6).

Every change an app tool makes after the user's approval leaves one record in the project's
`runs/assistant/<id>.json`, next to the run records of the jobs it started: the tool, the user's
request that led to it (taken by the core from the transcript, never from the agent), the tool's
arguments, the settings that differ from the run it was based on, and the ids of what it produced
(job/run ids, output paths, key ids). Run records (`runs/<job id>.json`) keep their own format; the
subfolder keeps these out of the run-record index.
"""

from __future__ import annotations

import secrets
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError
from pydantic.alias_generators import to_camel

from .. import __version__

RECORDS_FOLDER = "runs/assistant"
RECORD_VERSION = 1


class _Model(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        json_schema_serialization_defaults_required=True,
        extra="ignore",
    )


class SettingChange(_Model):
    """One parameter that differs between two runs: its value before and after (null when absent)."""

    before: JsonValue = None
    after: JsonValue = None


class AssistantRecord(_Model):
    version: int = RECORD_VERSION
    id: str
    created_at: datetime
    tool: str
    request: str = Field(description="The user's message the agent was answering when it made the change")
    agent: str | None = Field(None, description="The agent's name and version, as it reported them")
    args: dict[str, JsonValue] = Field(default_factory=dict, description="The tool's arguments")
    base_run: str | None = Field(
        None, description="The run the settings were compared with (null: the plugin's defaults)"
    )
    settings_diff: dict[str, SettingChange] = Field(
        default_factory=dict, description="Parameters that differ from the base run"
    )
    runs: list[str] = Field(default_factory=list, description="Ids of the jobs (run records) it started")
    outputs: list[str] = Field(default_factory=list, description="Project-relative files it produced")
    keys: list[str] = Field(default_factory=list, description="Ids of the keys it created or changed")
    cuts: list[str] = Field(default_factory=list, description="Ids of the cuts it added (import_cuts)")
    before_workflow_hash: str | None = Field(
        None, description="SHA-256 of workflow.json before a workflow-pack change"
    )
    after_workflow_hash: str | None = Field(
        None, description="SHA-256 of workflow.json after a workflow-pack change"
    )
    before_mapping_hash: str | None = Field(
        None, description="SHA-256 of mapping.json before a workflow-pack change"
    )
    after_mapping_hash: str | None = Field(
        None, description="SHA-256 of mapping.json after a workflow-pack change"
    )
    workflow_revision: str | None = Field(
        None, description="Project-local workflow pack revision written or restored (e.g. r0001)"
    )
    workflow_diff: list[str] = Field(
        default_factory=list, description="Core-computed plain-language diff lines of a workflow edit"
    )
    core_version: str = __version__


def settings_diff(before: dict[str, Any] | None, after: dict[str, Any] | None) -> dict[str, SettingChange]:
    """The parameters whose values differ, in sorted order (a missing parameter counts as null)."""
    a, b = before or {}, after or {}
    return {
        name: SettingChange(before=a.get(name), after=b.get(name))
        for name in sorted(set(a) | set(b))
        if a.get(name) != b.get(name)
    }


def new_id() -> str:
    return f"a{datetime.now(UTC).strftime('%Y%m%dT%H%M%S')}-{secrets.token_hex(3)}"


def path_of(project_folder: Path, record_id: str) -> Path:
    """Where the record `record_id` of a project is kept."""
    return project_folder / RECORDS_FOLDER / f"{record_id}.json"


def write(project_folder: Path, record: AssistantRecord) -> Path:
    """Write `record` atomically (a temporary file, then replace); returns its path."""
    from ..runs import _write_json

    path = path_of(project_folder, record.id)
    _write_json(path, record.model_dump(mode="json", by_alias=True))
    return path


def read_all(project_folder: Path) -> list[AssistantRecord]:
    """All records of a project, oldest first; unreadable files are skipped with a warning."""
    folder = project_folder / RECORDS_FOLDER
    out: list[AssistantRecord] = []
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        try:
            out.append(AssistantRecord.model_validate_json(path.read_bytes()))
        except (OSError, ValidationError) as e:
            print(f"KomaDirector: skipping unreadable assistant record {path}: {e}", file=sys.stderr)
    return sorted(out, key=lambda r: r.created_at)
