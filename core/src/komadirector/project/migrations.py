"""project.json format migrations.

`MIGRATIONS[n]` turns a version-n document (a plain dict) into a version n+1 document.
To change the format: bump `CURRENT_VERSION`, add the step here, add a test that migrates
a real old document, regenerate `core/project.schema.json` (`python -m komadirector project-schema`), and
record the change in `docs/project-format.md` and `docs/plan.md`.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .errors import CorruptProjectError, UnsupportedVersionError

CURRENT_VERSION = 11

Document = dict[str, Any]
Migration = Callable[[Document], Document]


def _v1_to_v2(doc: Document) -> Document:
    """Preserve v1 gaps as root tree nodes; accepted keys start empty."""
    doc["version"] = 2
    doc.setdefault("keys", [])
    for gap in doc.get("gaps", []):
        gap.setdefault("id", f"{gap.get('after')}:{gap.get('before')}")
        gap.setdefault("parentId", None)
        gap.setdefault("leftKey", gap.get("after"))
        gap.setdefault("rightKey", gap.get("before"))
        gap.setdefault("children", [])
        gap.setdefault("intent", None)
    for item in doc.get("timeline", []):
        item.setdefault("timeFrames", 0)
    return doc


def _migrate_gap_intent(gap: Any) -> Any:
    if not isinstance(gap, dict):
        return gap
    result = dict(gap)
    if isinstance(result.get("intent"), str):
        result["intent"] = {"description": result["intent"]}
    if isinstance(result.get("children"), list):
        result["children"] = [_migrate_gap_intent(child) for child in result["children"]]
    return result


def _v2_to_v3(doc: Document) -> Document:
    """Keep v2 key references and text intents usable with the current key tree."""
    result = {**doc, "version": 3}
    if isinstance(doc.get("gaps"), list):
        result["gaps"] = [_migrate_gap_intent(gap) for gap in doc["gaps"]]
    cuts = doc.get("cuts")
    cut_ids = {
        cut["id"]
        for cut in (cuts if isinstance(cuts, list) else [])
        if isinstance(cut, dict) and isinstance(cut.get("id"), str)
    }
    if isinstance(doc.get("keys"), list):
        result["keys"] = [
            {
                "kind": "cut"
                if isinstance(key.get("source"), str) and key["source"] in cut_ids
                else "output",
                **key,
            }
            if isinstance(key, dict)
            else key
            for key in doc["keys"]
        ]
    return result


def _v3_to_v4(doc: Document) -> Document:
    """Version 4 adds optional step-to-key links (`intentKeyIds`) to gaps; v3 gaps have none."""
    return {**doc, "version": 4}


def _v4_to_v5(doc: Document) -> Document:
    """Add segmented source pages for FR-3 split editing."""
    doc["version"] = 5
    doc.setdefault("pages", [])
    return doc


def _v5_to_v6(doc: Document) -> Document:
    """Add empty per-cut preprocessing pipelines (FR-11)."""
    result = {**doc, "version": 6}
    cuts = doc.get("cuts")
    if isinstance(cuts, list):
        result["cuts"] = [
            {**cut, "preprocess": cut.get("preprocess", [])} if isinstance(cut, dict) else cut for cut in cuts
        ]
    return result


def _v6_to_v7(doc: Document) -> Document:
    """Version 7 adds an optional class (`gapClass`) and transition (`transition`) to gaps; v6 gaps
    have neither, so they start unclassified and without a transition."""
    return {**doc, "version": 7}


def _v7_to_v8(doc: Document) -> Document:
    """Version 8 adds the optional camera `focus` and the author's `edited` properties to timeline
    items (FR-14); v7 items have neither, so they are centred and fully automatic."""
    return {**doc, "version": 8}


def _v8_to_v9(doc: Document) -> Document:
    """Version 9 adds an optional video clip per gap (`Gap.clip`, FR-15); v8 gaps have none."""
    return {**doc, "version": 9}


def _v9_to_v10(doc: Document) -> Document:
    """Version 10 adds clip timeline items (`kind`, `fit`, `retime`) and an optional upscaled copy
    of a gap's clip (`Gap.clip.upscaled`); every v9 item is an image item and no clip has a copy."""
    return {**doc, "version": 10}


def _v10_to_v11(doc: Document) -> Document:
    """Version 11 adds the negative prompt (`Gap.prompt.negative`); v10 gaps have an empty one."""
    return {**doc, "version": 11}


MIGRATIONS: dict[int, Migration] = {
    1: _v1_to_v2,
    2: _v2_to_v3,
    3: _v3_to_v4,
    4: _v4_to_v5,
    5: _v5_to_v6,
    6: _v6_to_v7,
    7: _v7_to_v8,
    8: _v8_to_v9,
    9: _v9_to_v10,
    10: _v10_to_v11,
}


def migrate(doc: Document, *, current: int | None = None) -> Document:
    """Bring a raw project.json document up to `current` (defaults to CURRENT_VERSION)."""
    target = CURRENT_VERSION if current is None else current
    version = doc.get("version")
    if not isinstance(version, int) or isinstance(version, bool):
        raise CorruptProjectError("project.json has no integer 'version'")
    if version > target:
        raise UnsupportedVersionError(version, target)
    while version < target:
        step = MIGRATIONS.get(version)
        if step is None:
            raise UnsupportedVersionError(version, target)
        doc = step(dict(doc))
        new_version = doc.get("version")
        if new_version != version + 1:
            raise RuntimeError(f"migration from v{version} produced version {new_version!r}")
        version = new_version
    return doc
