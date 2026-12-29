"""The committed JSON Schema of project.json and the specification's example."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

import jsonschema  # type: ignore[import-untyped]  # installed with mcp; no type stubs
import pytest

from komadirector import project as pj
from komadirector.__main__ import main
from komadirector.project import migrations
from komadirector.project.schema import project_json_schema

CORE = Path(__file__).resolve().parents[1]
SPEC = CORE.parent / "docs" / "project-format.md"
FIXTURES = Path(__file__).parent / "fixtures"


def committed_schema() -> dict[str, Any]:
    schema: dict[str, Any] = json.loads((CORE / "project.schema.json").read_text(encoding="utf-8"))
    return schema


def validator() -> jsonschema.Draft202012Validator:
    schema = committed_schema()
    jsonschema.Draft202012Validator.check_schema(schema)
    return jsonschema.Draft202012Validator(schema)


def spec_example() -> dict[str, Any]:
    """The full example in docs/project-format.md: the first ```json block after "## Example"."""
    text = SPEC.read_text(encoding="utf-8")
    match = re.search(r"^## Example$.*?^```json\n(.*?)^```$", text, re.MULTILINE | re.DOTALL)
    assert match, "docs/project-format.md has no ```json block under '## Example'"
    doc: dict[str, Any] = json.loads(match.group(1))
    return doc


def test_committed_project_schema_is_up_to_date() -> None:
    assert committed_schema() == json.loads(json.dumps(project_json_schema())), (
        "core/project.schema.json is stale: run `python -m komadirector project-schema` in core/"
    )


def test_project_schema_command_writes_the_schema(tmp_path: Path) -> None:
    out = tmp_path / "schema.json"
    main(["project-schema", "--out", str(out)])
    assert json.loads(out.read_text(encoding="utf-8")) == committed_schema()


def test_the_schema_names_the_current_version() -> None:
    schema = committed_schema()
    assert schema["properties"]["version"]["const"] == pj.CURRENT_VERSION
    assert f"format v{pj.CURRENT_VERSION}" in schema["description"]
    assert f"format v{pj.CURRENT_VERSION}" in SPEC.read_text(encoding="utf-8")


def test_the_spec_example_is_a_current_project() -> None:
    doc = spec_example()
    assert doc["version"] == pj.CURRENT_VERSION
    validator().validate(doc)
    project = pj.Project.model_validate(doc)
    assert project.key_tree_problems() == []
    # The example is written as the core writes it, and shows every top-level field.
    assert project.to_json_dict() == doc
    assert set(doc) == set(committed_schema()["properties"])


def test_files_the_core_writes_satisfy_the_schema(tmp_path: Path) -> None:
    check = validator()
    created = pj.create(tmp_path / "new")
    check.validate(json.loads((created.folder / pj.PROJECT_FILE).read_text(encoding="utf-8")))

    old = tmp_path / "old"
    shutil.copytree(FIXTURES / "project-v9", old)
    opened = pj.open_project(old)
    check.validate(opened.project.to_json_dict())
    opened.save()
    check.validate(json.loads((old / pj.PROJECT_FILE).read_text(encoding="utf-8")))


@pytest.mark.parametrize(
    "change",
    [
        {"surprise": 1},
        {"version": pj.CURRENT_VERSION - 1},
        {"settings": {"width": 0, "height": 1920, "fps": 30}},
        {"timeline": [{"ref": "c001", "durationFrames": 0}]},
    ],
)
def test_the_schema_refuses_what_the_model_refuses(change: dict[str, Any]) -> None:
    doc = {**spec_example(), **change}
    assert not validator().is_valid(doc)


def test_an_older_file_is_valid_after_migration() -> None:
    doc = json.loads((FIXTURES / "project-v9" / "project.json").read_text(encoding="utf-8"))
    assert not validator().is_valid(doc)
    validator().validate(migrations.migrate(doc))
