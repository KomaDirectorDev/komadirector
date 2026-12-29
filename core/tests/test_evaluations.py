"""Evaluation scores and comments on gap candidates (FR-13)."""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from komadirector.api import ApiConfig, create_app
from komadirector.evaluations import evaluations_for, gap_candidates
from komadirector.jobs import JobState
from komadirector.project.model import Gap, Run
from komadirector.runs import RunRecord

TOKEN = "t"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def record(
    run_id: str,
    candidate: object,
    data: dict[str, Any],
    *,
    plugin: str = "evaluate.test",
    version: str = "1.0.0",
    role: str = "evaluate",
    state: JobState = JobState.SUCCEEDED,
    finished: str = "2026-12-08T00:00:00+00:00",
) -> RunRecord:
    return RunRecord.model_validate(
        {
            "id": run_id,
            "pluginId": plugin,
            "pluginVersion": version,
            "role": role,
            "tag": "",
            "state": state.value,
            "error": None,
            "settings": {},
            "seed": 1,
            "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png", "candidate": candidate},
            "inputHashes": {},
            "outputs": [],
            "data": data,
            "model": None,
            "cacheKey": "0" * 64,
            "cachedFrom": None,
            "createdAt": "2026-12-08T00:00:00+00:00",
            "startedAt": None,
            "finishedAt": finished,
            "elapsedSec": 0.1,
            "coreVersion": "0.1.0",
            "contractVersion": "2",
        }
    )


def test_gap_candidates_are_run_outputs_and_chosen_images() -> None:
    assert gap_candidates(None) == set()
    gap = Gap(
        after="c001",
        before="c002",
        runs=[Run(plugin="generate.x@1", outputs=["runs/j1/a.png", "runs/j1/b.png"])],
        chosen=["runs/j0/kept.png"],
    )
    assert gap_candidates(gap) == {"runs/j1/a.png", "runs/j1/b.png", "runs/j0/kept.png"}


def test_newest_succeeded_evaluation_per_candidate_and_plugin() -> None:
    records = [
        record("e1", "runs/j1/a.png", {"score": 0.4, "comment": "old"}, finished="2026-12-08T00:00:01+00:00"),
        record("e2", "runs/j1/a.png", {"score": 0.9, "comment": "new"}, finished="2026-12-08T00:00:03+00:00"),
        # an older record listed later does not replace a newer one
        record("e0", "runs/j1/a.png", {"score": 0.1}, finished="2026-12-08T00:00:00+00:00"),
        # a second plugin keeps its own verdict
        record(
            "v1",
            "runs/j1/a.png",
            {"score": 0.7},
            plugin="evaluate.other",
            finished="2026-12-08T00:00:02+00:00",
        ),
        record("b1", "runs/j1/b.png", {"score": 0.5}, finished="2026-12-08T00:00:04+00:00"),
        # ignored: failed, not an evaluate run, another gap's candidate, no candidate
        record("f1", "runs/j1/b.png", {"score": 1.0}, state=JobState.FAILED),
        record("g1", "runs/j1/b.png", {"score": 1.0}, role="generate"),
        record("x1", "runs/other/c.png", {"score": 1.0}),
        record("n1", None, {"score": 1.0}),
    ]
    found = evaluations_for({"runs/j1/a.png", "runs/j1/b.png"}, records)
    assert [(e.run_id, e.candidate, e.plugin, e.score, e.comment) for e in found] == [
        ("v1", "runs/j1/a.png", "evaluate.other@1.0.0", 0.7, None),
        ("e2", "runs/j1/a.png", "evaluate.test@1.0.0", 0.9, "new"),
        ("b1", "runs/j1/b.png", "evaluate.test@1.0.0", 0.5, None),
    ]


@pytest.mark.parametrize("bad", ["0.5", True, None, float("nan"), float("inf"), [0.5]])
def test_unusable_scores_and_checklists_are_left_out(bad: object) -> None:
    data = {
        "score": bad,
        "comment": 3,
        "checklist": [
            {"id": "step:1", "status": "satisfied", "reason": "ok"},
            {"id": "camera", "status": "maybe"},
            "junk",
        ],
    }
    [found] = evaluations_for({"a.png"}, [record("e1", "a.png", data)])
    assert found.score is None
    assert found.comment is None
    assert [(c.id, c.status.value) for c in found.checklist] == [("step:1", "satisfied")]
    [plain] = evaluations_for({"a.png"}, [record("e2", "a.png", {"checklist": "no"})])
    assert plain.checklist == []


# ------------------------------------------------------------------ through the API

pytest.importorskip("komadirector_fake")


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]))) as c:
        yield c


def call(client: TestClient, method: str, url: str, body: Any = None, status: int = 200) -> Any:
    r = client.request(method, url, json=body, headers=AUTH)
    assert r.status_code == status, f"{method} {url}: {r.status_code} {r.text}"
    return r.json()


def job(client: TestClient, body: dict[str, Any]) -> dict[str, Any]:
    submitted = call(client, "POST", "/jobs", body)
    deadline = time.monotonic() + 30
    while True:
        info: dict[str, Any] = call(client, "GET", f"/jobs/{submitted['id']}")
        if info["state"] in ("succeeded", "failed", "cancelled"):
            assert info["state"] == "succeeded", info["error"]
            return info
        assert time.monotonic() < deadline, info
        time.sleep(0.01)


def test_fake_evaluator_scores_appear_on_the_gap_candidates(client: TestClient, tmp_path: Path) -> None:
    folder = tmp_path / "project"
    call(client, "POST", "/project/create", {"folder": str(folder)})
    files = []
    for i, colour in enumerate([(20, 20, 20), (230, 230, 230), (90, 140, 200)]):
        p = tmp_path / "in" / f"p{i}.png"
        p.parent.mkdir(exist_ok=True)
        Image.new("RGB", (48, 48), colour).save(p, "PNG")
        files.append(str(p))
    cuts = call(client, "POST", "/cuts/import", {"files": files})["project"]["project"]["cuts"]
    a, b = cuts[0], cuts[1]

    # no gap yet: nothing to show; unknown cuts are refused
    assert call(client, "GET", f"/gaps/{a['id']}/{b['id']}/evaluations") == {"evaluations": []}
    call(client, "GET", f"/gaps/{a['id']}/nope/evaluations", status=400)

    generated = job(
        client,
        {
            "pluginId": "generate.fake-blend",
            "gap": [a["id"], b["id"]],
            "input": {"cut_a": a["src"], "cut_b": b["src"], "count": 2},
            "seed": 7,
        },
    )
    candidates = generated["outputs"]
    assert len(candidates) == 2

    evaluate_input: dict[str, Any] = {"cut_a": a["src"], "cut_b": b["src"], "candidate": candidates[0]}
    evaluate: dict[str, Any] = {
        "pluginId": "evaluate.fake-similarity",
        "gap": [a["id"], b["id"]],
        "input": evaluate_input,
    }
    first = job(client, evaluate)
    assert first["tag"] == f"gap {a['id']}→{b['id']}"
    # an evaluation is not a candidate: the gap keeps only the generated run
    gap = next(g for g in call(client, "GET", "/project")["project"]["gaps"] if g["after"] == a["id"])
    assert [r["plugin"].split("@")[0] for r in gap["runs"]] == ["generate.fake-blend"]

    # a cut that is not a candidate of this gap is judged but not listed
    job(client, {**evaluate, "input": {**evaluate_input, "candidate": cuts[2]["src"]}})

    listed = call(client, "GET", f"/gaps/{a['id']}/{b['id']}/evaluations")["evaluations"]
    assert [e["candidate"] for e in listed] == [candidates[0]]
    [only] = listed
    assert only["runId"] == first["id"]
    assert only["plugin"].startswith("evaluate.fake-similarity@")
    assert only["score"] == first["data"]["score"]
    assert 0 <= only["score"] <= 1
    assert only["comment"] in ("fits between the two cuts", "drifts away from both cuts")
    assert only["checklist"] == []

    # with an intent the fake judges each checklist item; the newer run replaces the older one
    intent = {"description": "turn", "steps": [{"at": 0.5, "text": "turns"}], "keep": ["hat"]}
    second = job(
        client,
        {**evaluate, "settings": {"good": 0.0}, "input": {**evaluate_input, "intent": intent}},
    )
    [only] = call(client, "GET", f"/gaps/{a['id']}/{b['id']}/evaluations")["evaluations"]
    assert only["runId"] == second["id"]
    assert only["comment"] == "fits between the two cuts"
    verdicts = {(c["id"], c["status"]) for c in only["checklist"]}
    assert verdicts == {("step:0", "satisfied"), ("keep:0", "unsure")}

    # discarding a candidate drops its evaluation from the list (the record stays on disk)
    call(client, "POST", f"/gaps/{a['id']}/{b['id']}/candidates/discard", {"path": candidates[0]})
    assert call(client, "GET", f"/gaps/{a['id']}/{b['id']}/evaluations") == {"evaluations": []}
    assert (folder / "runs" / f"{second['id']}.json").is_file()
