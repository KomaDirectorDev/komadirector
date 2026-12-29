"""The rule of a generation's input, with the table the page's unit test reads too."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from komadirector.assistant.approval_rules import RULES, World, checked_args
from komadirector.project.generation import generation_input
from komadirector.project.model import Project

TABLE = json.loads((Path(__file__).parent / "fixtures" / "generation-input.json").read_text(encoding="utf-8"))
PROJECT = Project.model_validate(TABLE["project"])
CASES = [pytest.param(case, id=case["name"]) for case in TABLE["cases"]]


def test_the_tables_project_is_whole() -> None:
    """The page's test reads it as the core's answer, so no field may be missing."""
    assert PROJECT.model_dump(mode="json", by_alias=True) == TABLE["project"]


@pytest.mark.parametrize("case", CASES)
def test_a_generation_sends_what_the_table_says(case: dict[str, Any]) -> None:
    built = generation_input(
        PROJECT, case["after"], case["before"], uses_intent=case["usesIntent"], count=case["input"]["count"]
    )
    assert built == case["input"]


@pytest.mark.parametrize("case", CASES)
def test_only_that_input_gets_an_approval(case: dict[str, Any]) -> None:
    """The check follows the same rule, whoever asks; the plugin's capability decides about the prompt."""
    world = World(PROJECT, uses_intent=lambda plugin_id: plugin_id == "generate.reader")
    plugin = "generate.reader" if case["usesIntent"] else "generate.plain"
    ends = {"after": case["after"], "before": case["before"]}
    args = {**ends, "plugin": plugin, "seed": None, "settings": {}, "input": case["input"]}
    words = RULES["generate_candidates"].words
    assert words(checked_args("generate_candidates", args), world).startswith("the candidates between")
    intent = {"description": "another"}
    timing = {"time_sec": 99.0, "prev_time_sec": None, "next_time_sec": None}
    for field, other in (("prompt", "another"), ("intent", intent), ("timing", timing)):
        wrong = {**args, "input": {**case["input"], field: other}}
        with pytest.raises(ValueError, match=f"the input {field} must be"):
            words(checked_args("generate_candidates", wrong), world)


def test_a_gap_below_a_key_without_a_time_has_no_timing() -> None:
    """Such a project is from before keys had times: nobody knows where its child gaps are."""
    keys = [key.model_copy(update={"time_frames": 0}) for key in PROJECT.keys]
    project = PROJECT.model_copy(update={"keys": keys})
    assert "timing" not in generation_input(project, "k2", "c4", uses_intent=True, count=1)
