"""JSON Schema of project.json, generated from the pydantic models.

The committed copy is `core/project.schema.json`; `python -m komadirector project-schema` rewrites it, and a
test fails when it is stale. The models in `model.py` stay the source of truth: the schema describes the
shape of a current-version file (types, required keys, ranges, no unknown keys). Rules that span fields
(references between cuts, keys and gaps, relative paths, clip items) are checked only by the models; the
specification is `docs/project-format.md`.
"""

from __future__ import annotations

from typing import Any

from .migrations import CURRENT_VERSION
from .model import Project

SCHEMA_DIALECT = "https://json-schema.org/draft/2020-12/schema"


def project_json_schema() -> dict[str, Any]:
    """The JSON Schema a `project.json` of format `CURRENT_VERSION` satisfies (camelCase keys)."""
    body = Project.model_json_schema(by_alias=True, mode="validation")
    body["properties"]["version"] = {
        "const": CURRENT_VERSION,
        "description": "Format version. Older files are migrated when opened (docs/project-format.md).",
        "title": "Version",
        "type": "integer",
    }
    body["title"] = "KomaDirector project.json"
    body["description"] = (
        f"A KomaDirector project file, format v{CURRENT_VERSION}. Generated from "
        "core/src/komadirector/project/model.py; the specification is docs/project-format.md."
    )
    return {"$schema": SCHEMA_DIALECT, **body}
