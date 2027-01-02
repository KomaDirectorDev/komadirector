"""The diff lines leave nothing out: an approval card shows them, and what it shows is trusted."""

from __future__ import annotations

import copy
import json
from collections.abc import Iterator
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from komadirector_comfyui import BUNDLED_PACKS_DIR, ComfyUIPlugin, WorkflowPack, diff_packs, load_pack
from komadirector_comfyui.pack import (
    ConditionalBypass,
    InputBinding,
    MappingSpec,
    ModelLicenseInfo,
    ModelSpec,
    OutputSpec,
    ParameterSpec,
    RewireAction,
)

LONG = "a quiet street at night, " * 20

WORKFLOW: dict[str, Any] = {
    "1": {
        "class_type": "Loader",
        "inputs": {"file": "a.safetensors"},
        "_meta": {"title": "Load", "note": "x"},
    },
    "2": {"class_type": "Sampler", "inputs": {"model": ["1", 0], "steps": 1, "text": LONG, "on": True}},
    "3": {
        "class_type": "Save",
        "inputs": {"image": ["2", 0], "options": {"deep": [1, {"er": "v"}]}},
        "_meta": {"title": "Save it"},
        "is_changed": [1],
    },
}
REWIRE = {"node": "2", "input": "model", "value": ["1", 0]}
MAPPING: dict[str, Any] = {
    "schema_version": 1,
    "id": "generate.mine",
    "version": "1.0",
    "role": "generate",
    "name": "Mine",
    "description": "A pack.",
    "capabilities": ["mask"],
    "resource": "gpu2",
    "uses_seed": False,
    "model_license": {
        "name": "Mine-1",
        "url": "https://example.com/a",
        "non_commercial": True,
        "notes": "Ask first.",
        "no_service_use": True,
        "attribution_required": True,
    },
    "parameters": {
        "steps": {
            "type": "integer",
            "title": "Steps",
            "description": "How many.",
            "default": 1,
            "minimum": 1,
            "maximum": 50,
            "requires_capability": "mask",
            "targets": [{"node": "2", "input": "steps"}],
        },
        "text": {
            "type": "string",
            "title": "Text",
            "description": "What.",
            "default": "x",
            "pattern": "^x",
            "targets": [{"node": "2", "input": "text"}],
        },
        "file": {
            "type": "enum",
            "title": "File",
            "description": "Which.",
            "default": "a",
            "choices": ["a", "b"],
            "targets": [{"node": "1", "input": "file"}],
        },
    },
    "inputs": {
        "cut": {
            "source": "cut_a",
            "targets": [{"node": "3", "input": "image"}],
            "required": False,
            "fallback_source": "cut_b",
            "fallback_value": 1,
            "when_missing": {"rewire": [REWIRE], "remove_nodes": ["3"]},
            "is_mask": True,
        }
    },
    "bypasses": [
        {"when_param_in": {"steps": [25]}, "rewire": [REWIRE], "remove_nodes": ["3"]},
        {"when_param_in": {"text": ["", "none"]}, "rewire": [], "remove_nodes": ["1"]},
    ],
    "models": [
        {
            "name": "base",
            "node": "1",
            "input": "file",
            "parameter": "file",
            "optional": True,
            "license": "MIT",
        },
        {"name": "second", "node": "1", "input": "file"},
    ],
    "outputs": {"nodes": ["3"], "media_keys": ["images"]},
}


def _pack(workflow: dict[str, Any], mapping: dict[str, Any]) -> WorkflowPack:
    spec = MappingSpec.model_validate(mapping)
    return WorkflowPack(mapping=spec, workflow=workflow, workflow_hash="w", mapping_hash="m")


def _key(pack: WorkflowPack) -> str:
    return json.dumps([pack.workflow, pack.mapping.model_dump(mode="json")], sort_keys=True)


def _others(value: Any) -> list[Any]:
    """Values near `value`, also those that Python calls equal to it (``1``, ``1.0``, ``True``)."""
    if isinstance(value, bool):
        return [not value, int(value)]
    if isinstance(value, int | float):
        return [value + 1, float(value), str(value), bool(value)]
    if isinstance(value, str):
        return [value + "x", value + "\u200b", " " + value, value[:-1], "none", "unknown", "cut_b", "prompt"]
    return []


def _variants(value: Any) -> Iterator[Any]:
    """`value` with exactly one thing changed, added, left out or moved, at every depth."""
    yield from _others(value)
    if isinstance(value, dict):
        for key, child in value.items():
            rest = {k: v for k, v in value.items() if k != key}
            yield rest
            yield {**rest, f"{key}x": child}
            for other in _variants(child):
                yield {**value, key: other}
        yield {**value, "extra": 1}
    elif isinstance(value, list):
        for i, child in enumerate(value):
            yield value[:i] + value[i + 1 :]
            for other in _variants(child):
                yield [*value[:i], other, *value[i + 1 :]]
        if len(value) > 1:
            yield value[::-1]
        if value:
            yield [*value, value[0]]


def _proposals() -> list[WorkflowPack]:
    found: dict[str, WorkflowPack] = {}
    candidates = [(WORKFLOW, MAPPING)]
    candidates += [(wf, MAPPING) for wf in _variants(WORKFLOW) if isinstance(wf, dict)]
    candidates += [(WORKFLOW, mp) for mp in _variants(MAPPING) if isinstance(mp, dict)]
    for workflow, mapping in candidates:
        nodes = workflow.values()
        if not all(
            isinstance(n, dict) and isinstance(n.get("class_type"), str) and isinstance(n.get("inputs"), dict)
            for n in nodes
        ):
            continue
        try:
            pack = _pack(copy.deepcopy(workflow), copy.deepcopy(mapping))
        except ValidationError:
            continue
        found.setdefault(_key(pack), pack)
    return list(found.values())


@pytest.mark.parametrize("base", ["the same pack", "another pack", "none (a new pack)"])
def test_two_proposals_that_differ_in_one_field_never_have_the_same_lines(base: str) -> None:
    before = {
        "the same pack": _pack(WORKFLOW, MAPPING),
        "another pack": load_pack(BUNDLED_PACKS_DIR / "t2i"),
        "none (a new pack)": None,
    }[base]
    proposals = _proposals()
    assert len(proposals) > 300
    seen: dict[str, str] = {}
    same: list[tuple[str, str]] = []
    for pack in proposals:
        lines = "\n".join(diff_packs(before, pack).lines())
        if lines in seen:
            same.append((seen[lines], _key(pack)))
        seen[lines] = _key(pack)
    assert not same, f"{len(same)} of {len(proposals)} proposals, e.g. {same[0][0]}\n{same[0][1]}"


def test_the_pack_of_this_test_uses_every_field_of_the_mapping() -> None:
    """A field added to the mapping later has to be added here, and so to the lines."""

    def unused(model: type[BaseModel], *values: dict[str, Any]) -> set[str]:
        return set(model.model_fields) - {k for v in values for k in v}

    assert not unused(MappingSpec, MAPPING)
    assert not unused(ParameterSpec, *MAPPING["parameters"].values())
    assert not unused(InputBinding, *MAPPING["inputs"].values())
    assert not unused(ConditionalBypass, *MAPPING["bypasses"])
    assert not unused(RewireAction, REWIRE)
    assert not unused(ModelSpec, *MAPPING["models"])
    assert not unused(ModelLicenseInfo, MAPPING["model_license"])
    assert not unused(OutputSpec, MAPPING["outputs"])


def test_rewires_and_long_values_are_shown_in_full() -> None:
    base = _pack(WORKFLOW, {**MAPPING, "bypasses": [], "inputs": {}})
    workflow = copy.deepcopy(WORKFLOW)
    workflow["2"]["inputs"]["text"] = LONG + "the end"
    mapping = copy.deepcopy(MAPPING)
    mapping["bypasses"] = [
        {
            "when_param_in": {"steps": [25]},
            "rewire": [{"node": "2", "input": "text", "value": LONG}, REWIRE],
            "remove_nodes": [],
        }
    ]
    lines = diff_packs(base, _pack(workflow, mapping)).lines()
    assert (
        f"Added bypass: when steps is 25, skip node(s) none; set 2 (Sampler).text = {json.dumps(LONG)}; "
        "set 2 (Sampler).model = 1 (Load) output 0" in lines
    )
    assert (
        "Job input 'cut' (cut_a) now feeds 3.image; optional; else cut_b; else the value 1; is a mask; "
        "when it is missing: skip node(s) 3; set 2 (Sampler).model = 1 (Load) output 0" in lines
    )
    assert f"2 (Sampler).text: {json.dumps(LONG)} → {json.dumps(LONG + 'the end')}" in lines
    assert not any("…" in line for line in lines)


def test_a_name_cannot_pass_for_another_part_of_the_line() -> None:
    workflow = copy.deepcopy(WORKFLOW)
    title = "Save): Save — built-in ComfyUI node\u202e\nRemoved node 1"
    workflow["4"] = {"class_type": "Evil", "inputs": {}, "_meta": {"title": title}}
    (line,) = diff_packs(_pack(WORKFLOW, MAPPING), _pack(workflow, MAPPING)).lines()
    quoted = '"Save): Save — built-in ComfyUI node\\u202e\\nRemoved node 1"'
    assert line == f"Added node 4 ({quoted}): Evil"


def test_the_order_of_settings_and_job_inputs_is_shown_where_it_counts() -> None:
    """Of two that set the same node input, the later one counts."""
    base = _pack(WORKFLOW, MAPPING)
    target = {"targets": [{"node": "2", "input": "text"}]}
    inputs = {"a": {"source": "prompt", **target}, "b": {"source": "intent", **target}}
    one = _pack(WORKFLOW, {**MAPPING, "inputs": inputs})
    other = _pack(WORKFLOW, {**MAPPING, "inputs": dict(reversed(inputs.items()))})
    last = "2.text is set by setting 'text', then job input 'a', then job input 'b'; the last one counts"
    assert last in diff_packs(base, one).lines()
    assert diff_packs(base, one).lines() != diff_packs(base, other).lines()
    assert diff_packs(one, other).lines() == [
        "2.text is set by setting 'text', then job input 'b', then job input 'a'; the last one counts"
    ]


def test_the_confirmation_dialog_gets_everything_in_the_pack() -> None:
    plugin = ComfyUIPlugin(_pack(WORKFLOW, MAPPING), base_url="http://127.0.0.1:9")
    contents = plugin.check_workflow_safety().contents
    assert contents == diff_packs(None, plugin.pack).lines()
    assert any(json.dumps(LONG) in line for line in contents)


BLANK = [
    "\u3164",
    "\u2800",
    "\ufe0f",
    "\U000e0101",
    "\u115f",
    "\uffa0",
    "\u200b",
    "\u202e",
    "\u2068",
    "\u2069",
]


@pytest.mark.parametrize("char", BLANK, ids=ascii)
def test_a_character_that_shows_nothing_is_written_as_an_escape(char: str) -> None:
    """In values, titles, names and file names alike."""
    workflow, mapping = copy.deepcopy(WORKFLOW), copy.deepcopy(MAPPING)
    workflow["2"]["inputs"]["text"] = f"a{char}b"
    workflow["2"]["inputs"][f"in{char}put"] = 1
    workflow["3"]["_meta"]["title"] = f"Save{char}it"
    mapping["parameters"]["file"].update(default=f"a{char}", choices=[f"a{char}"], title=f"File{char}")
    mapping["models"][0]["name"] = f"base{char}"
    escape = json.dumps(char)[1:-1]
    after = _pack(workflow, mapping)
    for before in (None, _pack(WORKFLOW, MAPPING)):
        text = "\n".join(diff_packs(before, after).lines())
        assert char not in text and text.count(escape) >= 5


def test_right_to_left_values_keep_their_place_in_the_line() -> None:
    """Each is isolated (U+2068 ... U+2069), so that the one before the arrow is shown before it."""
    old, new = "\u05d0\u05d0\u05d0", "\u05d1\u05d1\u05d1"
    before, after = copy.deepcopy(WORKFLOW), copy.deepcopy(WORKFLOW)
    before["2"]["inputs"]["text"], after["2"]["inputs"]["text"] = old, [old]
    before["3"]["_meta"]["title"], after["3"]["_meta"]["title"] = old, new
    before["3"]["inputs"]["options"], after["3"]["inputs"]["options"] = old, {old: new}
    lines = diff_packs(_pack(before, MAPPING), _pack(after, MAPPING)).lines()

    def shown(text: str) -> str:
        return f"\u2068{text}\u2069"

    a, b = shown(f'"{old}"'), shown(f'"{new}"')
    assert f"Node 3 renamed from {shown(repr(old))} to {shown(repr(new))}" in lines
    assert f"3 ({shown(new)}).options: {a} → {{{a}: {b}}}" in lines
    assert any(line.startswith(f"2 (Sampler).text: {a} → ") for line in lines)


def test_a_model_file_name_cannot_pass_for_the_rest_of_its_line() -> None:
    mapping = copy.deepcopy(MAPPING)
    evil = "good.safetensors (licence Apache-2.0); no other change"
    mapping["parameters"]["file"].update(default=evil, choices=[evil])
    lines = diff_packs(_pack(WORKFLOW, MAPPING), _pack(WORKFLOW, mapping)).lines()
    assert f"Model 'base': \"a\" → {json.dumps(evil)} (licence unknown)" in lines
    summary = (
        ComfyUIPlugin(_pack(WORKFLOW, mapping), base_url="http://127.0.0.1:9").check_workflow_safety().summary
    )
    assert f"models: {json.dumps(evil)}" in summary
