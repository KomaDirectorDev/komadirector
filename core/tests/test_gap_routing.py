"""Gap classes, engine routing records and the transition fallback, through the API with fakes."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, ClassVar

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import BaseModel

from komadirector import plugins as pl
from komadirector import project as pj
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import CoreState
from komadirector.project import gaps as gap_ops

TOKEN = "t"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
pytest.importorskip("komadirector_fake")

PROMPT = "prompt.fake-template"
GENERATE = "generate.fake-blend"
MOTION = "motion.fake-crossfade"


class _NoSettings(BaseModel):
    pass


class _TestClassifier:
    """A prompt plugin that answers `answer` as its data (or fails); stands in for a broken classifier."""

    id = "prompt.test-classifier"
    version = "1.0.0"
    role = pl.Role.PROMPT
    capabilities: frozenset[str] = frozenset({"gap_class"})
    settings_schema = _NoSettings
    uses_seed = False
    answer: ClassVar[dict[str, Any] | None] = {}

    def health(self) -> pl.Health:
        return pl.Health.ok()

    def run(self, job: pl.Job, settings: BaseModel, progress: pl.Progress) -> pl.Result:
        if self.answer is None:
            return pl.Result.failure("no classifier model")
        return pl.Result.success(data=self.answer, model=f"{self.id}@{self.version}")


class MalformedClassifier(_TestClassifier):
    id = "prompt.test-malformed"
    answer: ClassVar[dict[str, Any] | None] = {"gap_class": "sideways"}


class FailingClassifier(_TestClassifier):
    id = "prompt.test-failing"
    answer = None


class UndeclaredClassifier(_TestClassifier):
    """Returns a class without declaring `gap_class`: the core must not take it."""

    id = "prompt.test-undeclared"
    capabilities = frozenset()
    answer: ClassVar[dict[str, Any] | None] = {"gap_class": "cut"}


@pytest.fixture
def client() -> Iterator[TestClient]:
    registry = pl.discover(builtin=[MalformedClassifier, FailingClassifier, UndeclaredClassifier], folders=[])
    state = CoreState(plugins=registry)
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state=state)) as c:
        yield c


def call(client: TestClient, method: str, url: str, body: Any = None, status: int = 200) -> Any:
    r = client.request(method, url, json=body, headers=AUTH)
    assert r.status_code == status, f"{method} {url}: {r.status_code} {r.text}"
    return r.json()


def wait(client: TestClient, job_id: str, expect: str = "succeeded") -> dict[str, Any]:
    deadline = time.monotonic() + 30
    while True:
        info: dict[str, Any] = call(client, "GET", f"/jobs/{job_id}")
        if info["state"] in ("succeeded", "failed", "cancelled"):
            assert info["state"] == expect, info["error"]
            return info
        assert time.monotonic() < deadline, info
        time.sleep(0.01)


def job(
    client: TestClient, plugin: str, input: dict[str, Any], expect: str = "succeeded", **extra: Any
) -> dict[str, Any]:
    submitted = call(client, "POST", "/jobs", {"pluginId": plugin, "input": input, **extra})
    deadline = time.monotonic() + 30
    while True:
        info: dict[str, Any] = call(client, "GET", f"/jobs/{submitted['id']}")
        if info["state"] in ("succeeded", "failed", "cancelled"):
            assert info["state"] == expect, info["error"]
            return info
        assert time.monotonic() < deadline, info
        time.sleep(0.01)


def gap_of(client: TestClient, after: str, before: str) -> dict[str, Any]:
    gaps = call(client, "GET", "/project")["project"]["gaps"]
    return next(g for g in gaps if g["after"] == after and g["before"] == before)


@pytest.fixture
def cuts(client: TestClient, tmp_path: Path) -> list[dict[str, Any]]:
    """Three cuts: c001 and c002 are one shot (almost the same red), c003 is a different picture."""
    folder = tmp_path / "project"
    call(client, "POST", "/project/create", {"folder": str(folder)})
    files = []
    for name, colour in (("a", (200, 40, 40)), ("b", (205, 40, 40)), ("c", (40, 40, 200))):
        path = tmp_path / f"{name}.png"
        Image.new("RGB", (64, 48), colour).save(path)
        files.append(str(path))
    result: list[dict[str, Any]] = call(client, "POST", "/cuts/import", {"files": files})["cuts"]
    return result


def classify(client: TestClient, cuts: list[dict[str, Any]], i: int) -> dict[str, Any]:
    a, b = cuts[i], cuts[i + 1]
    return job(client, PROMPT, {"cut_a": a["src"], "cut_b": b["src"]}, gap=[a["id"], b["id"]])


def test_a_prompt_run_for_a_gap_classifies_it(client: TestClient, cuts: list[dict[str, Any]]) -> None:
    first = classify(client, cuts, 0)
    second = classify(client, cuts, 1)
    assert first["data"]["gap_class"] == "same-shot" and second["data"]["gap_class"] == "cut"
    assert gap_of(client, "c001", "c002")["gapClass"] == {
        "value": "same-shot",
        "by": f"{PROMPT}@{first['pluginVersion']}",
        "runId": first["id"],
    }
    assert gap_of(client, "c002", "c003")["gapClass"]["value"] == "cut"
    # a prompt run is not a candidate: nothing attached to the gap
    assert gap_of(client, "c001", "c002")["runs"] == []
    # without `gap` the class is only in the run's data
    job(client, PROMPT, {"cut_a": cuts[0]["src"], "cut_b": cuts[2]["src"]})
    assert all(
        g["after"] != "c001" or g["before"] != "c003"
        for g in call(client, "GET", "/project")["project"]["gaps"]
    )


def test_the_authors_class_wins_until_cleared(client: TestClient, cuts: list[dict[str, Any]]) -> None:
    view = call(client, "PUT", "/gaps/c001/c002/class", {"gapClass": "large-motion"})
    gap = next(g for g in view["project"]["gaps"] if g["after"] == "c001")
    assert gap["gapClass"] == {"value": "large-motion", "by": None, "runId": None}
    classify(client, cuts, 0)  # computed again: must not replace the author's class
    assert gap_of(client, "c001", "c002")["gapClass"]["value"] == "large-motion"

    call(client, "PUT", "/gaps/c001/c002/class", {"gapClass": None})
    assert gap_of(client, "c001", "c002")["gapClass"] is None
    classify(client, cuts, 0)  # a cache hit still records and classifies
    assert gap_of(client, "c001", "c002")["gapClass"]["value"] == "same-shot"

    call(client, "PUT", "/gaps/c001/c002/class", {"gapClass": "shot"}, status=422)
    call(client, "PUT", "/gaps/c001/c009/class", {"gapClass": "cut"}, status=400)


def test_run_records_carry_the_gap_class_and_engine_choice(
    client: TestClient, cuts: list[dict[str, Any]], tmp_path: Path
) -> None:
    classify(client, cuts, 1)
    a, b = cuts[1], cuts[2]
    pair = [a["id"], b["id"]]
    inputs = {"cut_a": a["src"], "cut_b": b["src"]}
    followed = job(client, GENERATE, {**inputs, "count": 1}, gap=pair, suggestedPlugin=GENERATE)
    overridden = job(client, MOTION, {**inputs, "duration_frames": 3}, gap=pair, suggestedPlugin=GENERATE)
    unsuggested = job(client, GENERATE, {**inputs, "count": 1}, gap=pair)
    loose = job(client, GENERATE, {**inputs, "count": 1}, suggestedPlugin=GENERATE)

    def route(run: dict[str, Any]) -> Any:
        record = call(client, "GET", f"/runs/{run['id']}")
        on_disk = json.loads(
            (tmp_path / "project" / "runs" / f"{run['id']}.json").read_text(encoding="utf-8")
        )
        assert on_disk["route"] == record["route"]
        return record["route"]

    gap_class = gap_of(client, "c002", "c003")["gapClass"]
    assert route(followed) == {
        "gap": pair,
        "gapClass": gap_class,
        "suggested": GENERATE,
        "chosen": GENERATE,
        "followed": True,
    }
    assert route(overridden) | {"gapClass": None} == {
        "gap": pair,
        "gapClass": None,
        "suggested": GENERATE,
        "chosen": MOTION,
        "followed": False,
    }
    assert route(unsuggested)["suggested"] is None and route(unsuggested)["followed"] is None
    assert route(loose) is None  # no gap: no route
    # the runs of both engines are candidates of the gap; the run without `gap` is not
    assert len(gap_of(client, "c002", "c003")["runs"]) == 3


def test_a_retried_run_keeps_its_suggestion(client: TestClient, cuts: list[dict[str, Any]]) -> None:
    a, b = cuts[0], cuts[1]
    submitted = call(
        client,
        "POST",
        "/jobs",
        {
            "pluginId": GENERATE,
            "input": {"cut_a": a["src"], "cut_b": b["src"], "count": 1},
            "settings": {"fail": "boom"},
            "gap": [a["id"], b["id"]],
            "suggestedPlugin": MOTION,
        },
    )
    deadline = time.monotonic() + 30
    while call(client, "GET", f"/jobs/{submitted['id']}")["state"] != "failed":
        assert time.monotonic() < deadline
        time.sleep(0.01)
    assert call(client, "GET", f"/runs/{submitted['id']}")["route"]["followed"] is False
    retried = call(client, "POST", f"/jobs/{submitted['id']}/retry")
    while call(client, "GET", f"/jobs/{retried['id']}")["state"] not in ("failed", "succeeded"):
        assert time.monotonic() < deadline
        time.sleep(0.01)
    assert call(client, "GET", f"/runs/{retried['id']}")["route"]["suggested"] == MOTION


def test_a_transition_fills_the_gap_on_the_timeline(
    client: TestClient, cuts: list[dict[str, Any]], tmp_path: Path
) -> None:
    build = {"folder": str(tmp_path / "project")}
    a, b = cuts[1], cuts[2]
    run = job(client, GENERATE, {"cut_a": a["src"], "cut_b": b["src"], "count": 1}, gap=[a["id"], b["id"]])
    call(client, "PUT", "/gaps/c002/c003/chosen", {"chosen": run["outputs"]})

    timeline = call(client, "POST", "/timeline/build", build)["project"]["timeline"]
    assert [item["ref"] for item in timeline] == ["c001", "c002", run["outputs"][0], "c003"]
    assert {item["transition"] for item in timeline} == {"cut"}

    view = call(client, "PUT", "/gaps/c002/c003/transition", {"transition": "fade"})
    gap = next(g for g in view["project"]["gaps"] if g["after"] == "c002")
    assert gap["transition"] == "fade" and gap["chosen"] == run["outputs"]  # the choice is kept
    timeline = call(client, "POST", "/timeline/build", build)["project"]["timeline"]
    assert [(item["ref"], item["transition"]) for item in timeline] == [
        ("c001", "cut"),
        ("c002", "cut"),
        ("c003", "fade"),
    ]

    call(client, "PUT", "/gaps/c002/c003/transition", {"transition": None})
    timeline = call(client, "POST", "/timeline/build", build)["project"]["timeline"]
    assert [item["ref"] for item in timeline] == ["c001", "c002", run["outputs"][0], "c003"]
    call(client, "PUT", "/gaps/c002/c003/transition", {"transition": "wipe"}, status=422)


def test_set_gap_class_and_transition_without_the_api(tmp_path: Path) -> None:
    op = pj.create(tmp_path / "p")
    for name in ("a", "b"):
        Image.new("RGB", (8, 8), (1, 2, 3)).save(tmp_path / f"{name}.png")
    from komadirector.project import cuts as cut_ops

    cut_ops.import_files(op, [tmp_path / "a.png", tmp_path / "b.png"])
    saved = op.project
    assert gap_ops.set_gap_class(op, "c001", "c002", None) is not saved  # creates the gap, unclassified
    saved = op.project
    assert gap_ops.set_gap_class(op, "c001", "c002", None) is saved  # nothing to change, no save
    gap_ops.set_gap_class(op, "c001", "c002", "cut", by="prompt.x@1", run_id="r1")
    gap_ops.set_gap_class(op, "c001", "c002", "same-shot", by="prompt.x@1", run_id="r2")  # recomputed
    found = gap_ops.find_gap(op.project, "c001", "c002")
    assert found is not None and found.gap_class is not None and found.gap_class.run_id == "r2"
    assert gap_ops.set_transition(op, "c001", "c002", None) is op.project
    gap_ops.set_transition(op, "c001", "c002", "zoom")
    reopened = pj.open_project(tmp_path / "p").project
    assert reopened.gaps[0].transition == "zoom" and reopened.gaps[0].gap_class == found.gap_class
    with pytest.raises(gap_ops.GapError):
        gap_ops.set_transition(op, "c001", "c404", "fade")


def test_only_a_declared_classifier_with_a_valid_answer_sets_the_class(
    client: TestClient, cuts: list[dict[str, Any]]
) -> None:
    pair = {"cut_a": cuts[0]["src"], "cut_b": cuts[1]["src"]}
    gap = [cuts[0]["id"], cuts[1]["id"]]
    job(client, MalformedClassifier.id, pair, gap=gap)
    job(client, FailingClassifier.id, pair, expect="failed", gap=gap)
    job(client, UndeclaredClassifier.id, pair, gap=gap)
    gaps = call(client, "GET", "/project")["project"]["gaps"]
    assert all(g["gapClass"] is None for g in gaps)
    classify(client, cuts, 0)  # a working classifier afterwards still classifies
    assert gap_of(client, "c001", "c002")["gapClass"]["value"] == "same-shot"


def test_an_unknown_suggested_plugin_is_refused(client: TestClient, cuts: list[dict[str, Any]]) -> None:
    body = {
        "pluginId": GENERATE,
        "input": {"cut_a": cuts[0]["src"], "cut_b": cuts[1]["src"], "count": 1},
        "gap": ["c001", "c002"],
        "suggestedPlugin": "generate.not-installed",
    }
    assert "not installed" in call(client, "POST", "/jobs", body, status=400)["error"]["message"]


def test_finalize_keeps_the_route(client: TestClient, cuts: list[dict[str, Any]]) -> None:
    classify(client, cuts, 1)
    a, b = cuts[1], cuts[2]
    preview = job(
        client,
        GENERATE,
        {"cut_a": a["src"], "cut_b": b["src"], "count": 1},
        gap=[a["id"], b["id"]],
        suggestedPlugin=GENERATE,
        stage="preview",
        seed=7,
    )
    final = call(client, "POST", f"/jobs/{preview['id']}/finalize", {})
    wait(client, final["id"])
    route = call(client, "GET", f"/runs/{final['id']}")["route"]
    assert route["suggested"] == GENERATE and route["followed"] is True
    assert route["gapClass"]["value"] == "cut"


def test_clips_cannot_be_chosen_or_made_keys(client: TestClient, cuts: list[dict[str, Any]]) -> None:
    """Motion outputs are clips; the still-image timeline cannot place them yet."""
    a, b = cuts[0], cuts[1]
    clip = job(
        client, MOTION, {"cut_a": a["src"], "cut_b": b["src"], "duration_frames": 3}, gap=[a["id"], b["id"]]
    )
    error = call(client, "PUT", "/gaps/c001/c002/chosen", {"chosen": clip["outputs"]}, status=400)
    assert "clip" in error["error"]["message"]
    key = call(
        client, "POST", "/gaps/c001/c002/keys", {"path": clip["outputs"][0], "timeFrames": 3}, status=400
    )
    assert "not chosen" in key["error"]["message"] or "clip" in key["error"]["message"]


def test_class_and_transition_through_keys_reorder_and_delete(
    client: TestClient, cuts: list[dict[str, Any]], tmp_path: Path
) -> None:
    build = {"folder": str(tmp_path / "project")}
    classify(client, cuts, 1)
    a, b = cuts[1], cuts[2]
    run = job(client, GENERATE, {"cut_a": a["src"], "cut_b": b["src"], "count": 1}, gap=[a["id"], b["id"]])
    call(client, "PUT", "/gaps/c002/c003/chosen", {"chosen": run["outputs"]})
    call(client, "PUT", "/gaps/c002/c003/transition", {"transition": "fade"})

    # accepting a key splits the gap: the root keeps its class and transition, the children have neither
    project = call(client, "POST", "/gaps/c002/c003/keys", {"path": run["outputs"][0], "timeFrames": 5})[
        "project"
    ]
    root = next(g for g in project["gaps"] if g["after"] == "c002")
    assert root["gapClass"]["value"] == "cut" and root["transition"] == "fade"
    assert [(c["gapClass"], c["transition"]) for c in root["children"]] == [(None, None), (None, None)]
    # the transition hides the accepted key too
    timeline = call(client, "POST", "/timeline/build", build)["project"]["timeline"]
    assert [(t["ref"], t["transition"]) for t in timeline] == [
        ("c001", "cut"),
        ("c002", "cut"),
        ("c003", "fade"),
    ]

    # a child gap (between keys) takes a class but no transition
    left = root["children"][0]
    call(client, "PUT", f"/gaps/{left['after']}/{left['before']}/class", {"gapClass": "same-shot"})
    refused = call(
        client,
        "PUT",
        f"/gaps/{left['after']}/{left['before']}/transition",
        {"transition": "fade"},
        status=400,
    )
    assert "between two cuts" in refused["error"]["message"]
    call(client, "PUT", f"/gaps/{left['after']}/{left['before']}/transition", {"transition": None})  # no-op

    # reorder: the gap is kept (inactive) with its class and transition; no new transition while inactive
    call(client, "PUT", "/cuts/order", {"order": ["c003", "c002", "c001"]})
    kept = gap_of(client, "c002", "c003")
    assert kept["gapClass"]["value"] == "cut" and kept["transition"] == "fade"
    call(client, "PUT", "/gaps/c002/c003/transition", {"transition": "zoom"}, status=400)
    timeline = call(client, "POST", "/timeline/build", build)["project"]["timeline"]
    assert {t["transition"] for t in timeline} == {"cut"}  # inactive gaps do not play
    call(client, "PUT", "/gaps/c002/c003/transition", {"transition": None})  # clearing is always allowed
    assert gap_of(client, "c002", "c003")["transition"] is None

    # deleting an endpoint removes the gap with its class
    call(client, "PUT", "/cuts/order", {"order": ["c001", "c002", "c003"]})
    call(client, "POST", "/cuts/delete", {"ids": ["c003"]})
    assert all(g["before"] != "c003" for g in call(client, "GET", "/project")["project"]["gaps"])


def test_a_new_cut_image_clears_computed_classes_only(client: TestClient, cuts: list[dict[str, Any]]) -> None:
    """A preprocess output changes the cut's image: the computed class next to it is stale."""
    classify(client, cuts, 0)
    classify(client, cuts, 1)
    call(client, "PUT", "/gaps/c002/c003/class", {"gapClass": "large-motion"})  # the author's: kept
    call(
        client,
        "PUT",
        "/cuts/c001/preprocess",
        {"steps": [{"pluginId": "preprocess.fake-tone", "settings": {}, "enabled": True}]},
    )
    call(client, "POST", "/cuts/c001/preprocess/run", {"useCache": True})
    deadline = time.monotonic() + 30
    while call(client, "GET", "/project")["project"]["cuts"][0]["derived"] is None:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    assert gap_of(client, "c001", "c002")["gapClass"] is None
    assert gap_of(client, "c002", "c003")["gapClass"]["value"] == "large-motion"

    # a stale class is computed again from the new image the next time Fill classifies
    tone = call(client, "GET", "/project")["project"]["cuts"][0]["derived"]
    job(client, PROMPT, {"cut_a": tone, "cut_b": cuts[1]["src"]}, gap=["c001", "c002"])
    assert gap_of(client, "c001", "c002")["gapClass"] is not None


def test_clear_computed_classes_walks_child_gaps() -> None:
    computed = pj.model.GapClassInfo(value="cut", by="prompt.x@1", run_id="r")
    authored = pj.model.GapClassInfo(value="same-shot")
    child = pj.model.Gap(after="c001", before="k0001", parent_id="c001:c002", gap_class=computed)
    other = pj.model.Gap(after="k0001", before="c002", parent_id="c001:c002", gap_class=computed)
    root = pj.model.Gap(
        id="c001:c002", after="c001", before="c002", gap_class=authored, children=[child, other]
    )
    untouched = pj.model.Gap(after="c003", before="c004", gap_class=computed)
    cleared = gap_ops.clear_computed_classes([root, untouched], {"c001"})
    assert cleared[0].gap_class == authored
    assert [c.gap_class for c in cleared[0].children] == [None, computed]
    assert cleared[1] is untouched
