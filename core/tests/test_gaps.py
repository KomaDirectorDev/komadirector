"""Gap persistence unit and HTTP/WebSocket API tests."""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import BaseModel

from komadirector import plugins as pl
from komadirector import project as pj
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import CoreState
from komadirector.jobs import JobQueue, JobState
from komadirector.project import cleanup, cuts, gaps, store, timeline
from komadirector.project.errors import ProjectWriteError
from komadirector.project.model import Key, TimelineItem
from komadirector.runs import RunRecord

TOKEN = "gap-test-token"
ORIGIN = "app://komadirector"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
PNG = b"\x89PNG\r\n\x1a\n" + b"png-body"


# ------------------------------------------------------------------ unit test helpers


def bare(event: dict[str, Any]) -> dict[str, Any]:
    """An event without the opening tags (docs/design/project-opening.md), which tests here do not pin."""
    return {k: v for k, v in event.items() if k not in ("opening", "previousOpening")}


@pytest.fixture
def op(tmp_path: Path) -> pj.OpenProject:
    project = pj.create(tmp_path / "project")
    src = tmp_path / "src"
    src.mkdir()
    files = []
    for i in (1, 2, 3):
        p = src / f"p{i}.png"
        p.write_bytes(PNG)
        files.append(p)
    cuts.import_files(project, files)
    return project


def write_project_file(op: pj.OpenProject, rel: str, data: bytes = PNG) -> Path:
    target = op.resolve(rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


def read_project_json(op: pj.OpenProject) -> dict[str, Any]:
    return json.loads((op.folder / pj.PROJECT_FILE).read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def make_run_record(
    run_id: str,
    *,
    outputs: list[str],
    state: JobState = JobState.SUCCEEDED,
    seed: int = 42,
) -> RunRecord:
    now = "2026-12-07T00:00:00+00:00"
    return RunRecord.model_validate(
        {
            "id": run_id,
            "pluginId": "generate.fake-test",
            "pluginVersion": "1.2.0",
            "role": "generate",
            "tag": "gap c001→c002",
            "state": state.value,
            "error": None if state is JobState.SUCCEEDED else "boom",
            "settings": {"steps": 10},
            "seed": seed,
            "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png"},
            "inputHashes": {},
            "outputs": outputs,
            "data": {},
            "model": "fake@1",
            "cacheKey": "0" * 64,
            "cachedFrom": None,
            "createdAt": now,
            "startedAt": now,
            "finishedAt": now,
            "elapsedSec": 0.25 if state is JobState.SUCCEEDED else None,
            "coreVersion": "0.1.0",
            "contractVersion": "1",
        }
    )


# ------------------------------------------------------------------ unit tests


def test_set_prompt_creates_updates_and_validates(op: pj.OpenProject) -> None:
    assert gaps.find_gap(op.project, "c001", "c002") is None

    updated = gaps.set_prompt(op, "c001", "c002", "slow pan", by="prompt.fake@1")
    gap = gaps.find_gap(updated, "c001", "c002")
    assert gap is not None
    assert gap.prompt.text == "slow pan" and gap.prompt.by == "prompt.fake@1"
    assert pj.open_project(op.folder).project == updated

    cleared = gaps.set_prompt(op, "c001", "c002", "manual edit")
    gap2 = gaps.find_gap(cleared, "c001", "c002")
    assert gap2 is not None and gap2.prompt.text == "manual edit" and gap2.prompt.by is None
    assert "by" not in read_project_json(op)["gaps"][0]["prompt"]

    for bad_pair in [("c001", "c001"), ("c001", "c999"), ("c999", "c001")]:
        with pytest.raises(gaps.GapError):
            gaps.set_prompt(op, bad_pair[0], bad_pair[1], "nope")
    assert len(op.project.gaps) == 1


def test_save_failure_rolls_back_in_memory_project(
    op: pj.OpenProject, monkeypatch: pytest.MonkeyPatch
) -> None:
    gaps.set_prompt(op, "c001", "c002", "before", by="user")
    raw_before = (op.folder / pj.PROJECT_FILE).read_bytes()

    def boom(src: str, dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(pj.ProjectWriteError, match="disk full"):
        gaps.set_prompt(op, "c001", "c002", "after", by="other")

    gap = gaps.find_gap(op.project, "c001", "c002")
    assert gap is not None and gap.prompt.text == "before" and gap.prompt.by == "user"
    assert (op.folder / pj.PROJECT_FILE).read_bytes() == raw_before


def test_set_chosen_validation_and_ordering(op: pj.OpenProject) -> None:
    write_project_file(op, "runs/r1/b.png")
    write_project_file(op, "runs/r1/a.png")
    write_project_file(op, "gaps/g1/c.png")
    write_project_file(op, "derived/d.png")

    order = ["gaps/g1/c.png", "runs/r1/a.png", "runs/r1/b.png"]
    updated = gaps.set_chosen(op, "c001", "c002", order)
    gap = gaps.find_gap(updated, "c001", "c002")
    assert gap is not None and gap.chosen == order

    cleared = gaps.set_chosen(op, "c001", "c002", [])
    gap = gaps.find_gap(cleared, "c001", "c002")
    assert gap is not None and gap.chosen == []

    gaps.set_chosen(op, "c001", "c002", ["runs/r1/a.png"])
    bad_cases: list[list[str]] = [
        ["runs/r1/a.png", "runs/r1/a.png"],
        ["runs/r1/a.png", "./runs/r1/a.png"],
        ["runs/r1/missing.png"],
        ["cuts/c001.png"],
        ["derived/d.png"],
        ["runs"],
        ["../outside.png"],
        ["/abs/a.png"],
        ["runs\\r1\\a.png"],
    ]
    for bad in bad_cases:
        with pytest.raises(gaps.GapError):
            gaps.set_chosen(op, "c001", "c002", bad)
    current = gaps.find_gap(op.project, "c001", "c002")
    assert current is not None and current.chosen == ["runs/r1/a.png"]


def test_chosen_paths_are_stored_normalized(op: pj.OpenProject) -> None:
    """the stored list must use the same spelling as the duplicate check and discard."""
    write_project_file(op, "runs/r1/a.png")
    write_project_file(op, "runs/r1/b.png")
    gaps.set_chosen(op, "c001", "c002", ["runs//r1/a.png", "runs/r1/b.png"])
    gap = gaps.find_gap(op.project, "c001", "c002")
    assert gap is not None and gap.chosen == ["runs/r1/a.png", "runs/r1/b.png"]
    gaps.discard_candidate(op, "c001", "c002", "runs//r1/a.png")
    gap = gaps.find_gap(op.project, "c001", "c002")
    assert gap is not None and gap.chosen == ["runs/r1/b.png"]


def test_accepting_keys_splits_gaps_recursively_with_time_positions(op: pj.OpenProject) -> None:
    write_project_file(op, "runs/r1/a.png")
    write_project_file(op, "runs/r2/b.png")
    gaps.set_chosen(op, "c001", "c002", ["runs/r1/a.png"])
    first = gaps.accept_key(op, "c001", "c002", "runs/r1/a.png", time_frames=12)
    child = first.all_gaps()[1]
    gaps.set_chosen(op, child.after, child.before, ["runs/r2/b.png"])
    second = gaps.accept_key(op, child.after, child.before, "runs/r2/b.png", time_frames=7)
    assert len(second.all_gaps()) == 5
    assert [key.depth for key in second.keys] == [0, 1]
    assert [key.time_frames for key in second.keys] == [12, 7]
    assert second.keys[0].run_id == "r1"
    op.save()
    assert pj.open_project(op.folder).project == second


def test_resplitting_parent_preserves_nested_keys(tmp_path: Path) -> None:
    op = pj.create(tmp_path / "keys")
    source = tmp_path / "panel.png"
    Image.new("RGB", (80, 40), "red").save(source)
    a, b = cuts.import_files(op, [source, source]).cuts
    first, inner, second = ("gaps/first.png", "gaps/inner.png", "gaps/second.png")
    for path in (first, inner, second):
        write_project_file(op, path, source.read_bytes())
    gaps.set_chosen(op, a.id, b.id, [first])
    gaps.accept_key(op, a.id, b.id, first, time_frames=10)
    middle = op.project.keys[0].id
    gaps.set_chosen(op, a.id, middle, [inner])
    gaps.accept_key(op, a.id, middle, inner, time_frames=5)
    gaps.set_chosen(op, a.id, b.id, [first, second])
    timeline.build_timeline(op)
    # With timed keys (inner at 5, first at 10) and no chosen images before inner, cut a holds for 5 frames.
    expected = [a.id, a.id, inner, first, second, b.id]
    assert [item.ref for item in op.project.timeline] == expected
    cut_end = op.project.timeline[0].duration_frames
    assert op.project.timeline[1].duration_frames == 5
    assert op.project.timeline[2].time_frames == cut_end + 5
    assert op.project.timeline[3].time_frames == cut_end + 10
    previous = op.project
    saved = (op.folder / pj.PROJECT_FILE).read_bytes()

    with pytest.raises(gaps.GapError, match="already split"):
        gaps.accept_key(op, a.id, b.id, second, time_frames=15)
    with pytest.raises(gaps.GapError, match="already split"):
        gaps.accept_key(op, a.id, b.id, "gaps/stale.png", approved_chosen=[first, second, "gaps/stale.png"])
    assert op.project is previous
    assert (op.folder / pj.PROJECT_FILE).read_bytes() == saved

    reopened = pj.open_project(op.folder)
    timeline.build_timeline(reopened)
    assert reopened.project.keys == previous.keys
    assert [item.ref for item in reopened.project.timeline] == expected

    raw = previous.model_dump()
    # A valid nested split attached to a malformed ancestor cannot be reached from the root.
    raw["gaps"][0]["children"].pop()
    raw["keys"][0]["parent_gap_id"] = None
    with pytest.raises(pj.ProjectError, match="not reachable in its parent gap"):
        store.save(op.folder, pj.Project.model_validate(raw))


@pytest.mark.parametrize(
    ("parent", "problem"),
    [("removed-gap", "refers to unknown parent gap"), ("k0001:left", "is not reachable in its parent gap")],
)
def test_open_warns_about_invalid_key_parent_but_save_and_split_refuse_it(
    op: pj.OpenProject, capsys: pytest.CaptureFixture[str], parent: str, problem: str
) -> None:
    first, next_path = "gaps/first.png", "gaps/next.png"
    for path in (first, next_path):
        write_project_file(op, path)
    gaps.set_chosen(op, "c001", "c002", [first])
    gaps.accept_key(op, "c001", "c002", first)
    gaps.set_chosen(op, "c002", "c003", [next_path])
    raw = read_project_json(op)
    raw["keys"][0]["parentGapId"] = parent
    file = op.folder / pj.PROJECT_FILE
    saved = json.dumps(raw).encode()
    file.write_bytes(saved)

    reopened = pj.open_project(op.folder)
    warning = capsys.readouterr().err
    assert f"{file}: key 'k0001' {problem} {parent!r}" in warning
    previous = reopened.project
    assert previous.version == pj.CURRENT_VERSION
    assert previous.keys[0].parent_gap_id == parent
    assert file.read_bytes() == saved

    with pytest.raises(pj.ProjectError, match=problem):
        reopened.save()
    with pytest.raises(pj.ProjectError, match=problem):
        gaps.accept_key(reopened, "c002", "c003", next_path)
    assert reopened.project is previous
    assert reopened.revision == 0
    assert file.read_bytes() == saved


def test_subdivision_uses_the_approved_chosen_order_in_one_save(op: pj.OpenProject) -> None:
    path = "gaps/candidate.png"
    write_project_file(op, path)
    previous = op.project
    with pytest.raises(gaps.GapError, match="chosen candidates changed"):
        gaps.accept_key(op, "c001", "c002", path, approved_chosen=["gaps/stale.png", path])
    assert op.project is previous

    gaps.accept_key(op, "c001", "c002", path, approved_chosen=[path])
    reopened = pj.open_project(op.folder)
    assert reopened.project.gaps[0].chosen == [path]
    assert reopened.project.keys[0].source == path


def test_record_run_and_attach_run_record(op: pj.OpenProject) -> None:
    run = pj.Run(
        plugin="generate.fake@1", settings={"k": 1}, seed=7, outputs=["runs/r1/0.png"], elapsed_sec=1.2
    )
    gaps.record_run(op, "c001", "c002", run)
    gaps.record_run(op, "c001", "c002", run)  # idempotent
    gap = gaps.find_gap(op.project, "c001", "c002")
    assert gap is not None and len(gap.runs) == 1

    rec = make_run_record("r2", outputs=["runs/r2/0.png", "runs/r2/1.png"], seed=99)
    for output in rec.outputs:
        write_project_file(op, output)
    gaps.attach_run_record(op, "c001", "c002", rec)
    gaps.attach_run_record(op, "c001", "c002", rec)  # idempotent
    gap = gaps.find_gap(op.project, "c001", "c002")
    assert gap is not None and len(gap.runs) == 2
    assert gap.runs[1] == pj.Run(
        plugin="generate.fake-test@1.2.0",
        settings={"steps": 10},
        seed=99,
        outputs=["runs/r2/0.png", "runs/r2/1.png"],
        elapsed_sec=0.25,
    )

    with pytest.raises(gaps.GapError, match="failed"):
        gaps.attach_run_record(op, "c001", "c002", make_run_record("bad", outputs=[], state=JobState.FAILED))
    with pytest.raises(gaps.GapError, match="no outputs"):
        gaps.attach_run_record(op, "c001", "c002", make_run_record("empty", outputs=[]))


def test_discard_candidate_keeps_run_metadata_record_and_disk_file(op: pj.OpenProject) -> None:
    out_a = write_project_file(op, "runs/r1/a.png")
    out_b = write_project_file(op, "runs/r1/b.png")
    rec = make_run_record("r1", outputs=["runs/r1/a.png", "runs/r1/b.png"], seed=11)
    record_file = op.resolve("runs/r1.json")
    record_file.write_text(rec.model_dump_json(by_alias=True, indent=2), encoding="utf-8")
    raw_record = record_file.read_text(encoding="utf-8")

    # Discarding before gap exists validates inputs and creates no empty gap
    gaps.discard_candidate(op, "c001", "c002", "runs/r1/a.png")
    assert gaps.find_gap(op.project, "c001", "c002") is None

    gaps.attach_run_record(op, "c001", "c002", rec)
    gaps.set_chosen(op, "c001", "c002", ["runs/r1/a.png", "runs/r1/b.png"])

    updated = gaps.discard_candidate(op, "c001", "c002", "runs/r1/a.png")
    gap = gaps.find_gap(updated, "c001", "c002")
    assert gap is not None
    assert gap.chosen == ["runs/r1/b.png"]
    assert len(gap.runs) == 1
    assert gap.runs[0].seed == 11 and gap.runs[0].plugin == "generate.fake-test@1.2.0"
    assert gap.runs[0].outputs == ["runs/r1/b.png"]

    # Discard the remaining output: run metadata stays with outputs == []
    gaps.discard_candidate(op, "c001", "c002", "runs/r1/b.png")
    gap = gaps.find_gap(op.project, "c001", "c002")
    assert gap is not None and gap.chosen == [] and len(gap.runs) == 1 and gap.runs[0].outputs == []

    # Immutable run record and output files on disk remain untouched
    assert record_file.read_text(encoding="utf-8") == raw_record
    assert out_a.is_file() and out_b.is_file()

    with pytest.raises(gaps.GapError):
        gaps.discard_candidate(op, "c001", "c002", "../outside.png")


# ------------------------------------------------------------------ API test plugins & fixtures


class GenSettings(BaseModel):
    fail: bool = False
    wait: bool = False
    variant: int = 1


class FakeGenerate:
    id = "generate.fake-gap"
    version = "1.0.0"
    role = pl.Role.GENERATE
    capabilities: frozenset[str] = frozenset({"two_references"})
    settings_schema = GenSettings

    def __init__(self) -> None:
        self.calls = 0
        self.gate = threading.Event()
        self.started = threading.Event()

    def health(self) -> pl.Health:
        return pl.Health.ok()

    def run(self, job: pl.Job, settings: GenSettings, progress: pl.Progress) -> pl.Result:
        self.calls += 1
        assert isinstance(job.input, pl.GenerateInput)
        if settings.wait:
            self.started.set()
            while not self.gate.wait(0.005):
                progress.check_cancelled()
        if settings.fail:
            return pl.Result.failure("intentional failure")
        outputs: list[Path] = []
        for idx in range(job.input.count):
            out = job.output_dir / f"cand_{idx}.png"
            Image.new("RGB", (32, 32), (settings.variant * 20 + idx, 50, 90)).save(out, "PNG")
            outputs.append(out)
        return pl.Result.success(outputs, seed=job.seed, model="fake-gen@1")


class NoSettings(BaseModel):
    pass


class FakeMotion:
    id = "motion.fake-gap"
    version = "1.0.0"
    role = pl.Role.MOTION
    capabilities: frozenset[str] = frozenset()
    settings_schema = NoSettings

    def health(self) -> pl.Health:
        return pl.Health.ok()

    def run(self, job: pl.Job, settings: NoSettings, progress: pl.Progress) -> pl.Result:
        out = job.output_dir / "clip.gif"
        Image.new("RGB", (16, 16), (10, 20, 30)).save(out, "GIF")
        return pl.Result.success([out], seed=job.seed, model="fake-motion@1")


class FakePrompt:
    id = "prompt.fake-gap"
    version = "1.0.0"
    role = pl.Role.PROMPT
    capabilities: frozenset[str] = frozenset()
    settings_schema = NoSettings

    def health(self) -> pl.Health:
        return pl.Health.ok()

    def run(self, job: pl.Job, settings: NoSettings, progress: pl.Progress) -> pl.Result:
        return pl.Result.success(data={"prompt": "between panels"})


@pytest.fixture
def gen_plugin() -> FakeGenerate:
    return FakeGenerate()


@pytest.fixture
def client(gen_plugin: FakeGenerate) -> Iterator[TestClient]:
    registry = pl.PluginRegistry()
    registry.load_builtin([lambda: [gen_plugin, FakeMotion(), FakePrompt()]])
    config = ApiConfig(token=TOKEN, allowed_origins=[ORIGIN], allowed_hosts=["testserver"])
    with TestClient(create_app(config, CoreState(plugins=registry))) as c:
        yield c


@pytest.fixture
def opened(client: TestClient, tmp_path: Path) -> Path:
    folder = tmp_path / "project"
    assert client.post("/project/create", json={"folder": str(folder)}, headers=AUTH).status_code == 200
    files = []
    for i in (1, 2, 3):
        p = tmp_path / "in" / f"p{i}.png"
        p.parent.mkdir(exist_ok=True)
        Image.new("RGB", (64, 64), (i * 30, i * 30, i * 30)).save(p, "PNG")
        files.append(str(p))
    assert client.post("/cuts/import", json={"files": files}, headers=AUTH).status_code == 200
    return folder


def wait_for(client: TestClient, job_id: str, *states: str) -> dict[str, Any]:
    deadline = time.monotonic() + 5
    while True:
        job: dict[str, Any] = client.get(f"/jobs/{job_id}", headers=AUTH).json()
        if job["state"] in states:
            return job
        assert time.monotonic() < deadline, job
        time.sleep(0.01)


def collect_until_job_done(ws: Any, job_id: str, on_terminal: Any = None) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []
    while True:
        event: dict[str, Any] = ws.receive_json()
        seen.append(event)
        if (
            event["type"] == "job.changed"
            and event["job"]["id"] == job_id
            and event["job"]["state"] in ("succeeded", "failed", "cancelled")
        ):
            if on_terminal is not None:
                on_terminal(event)
            return seen


# ------------------------------------------------------------------ API tests


def test_gap_intent_saves_key_links_and_rejects_unrelated_keys(client: TestClient, opened: Path) -> None:
    candidate = "runs/example/key.png"
    (opened / candidate).parent.mkdir()
    (opened / candidate).write_bytes(PNG)
    root = "/gaps/c001/c002"
    assert client.put(f"{root}/chosen", json={"chosen": [candidate]}, headers=AUTH).status_code == 200
    key = client.post(f"{root}/keys", json={"path": candidate, "timeFrames": 18}, headers=AUTH)
    assert key.status_code == 200, key.text
    key_id = key.json()["project"]["keys"][0]["id"]
    body = {
        "intent": {"description": "Reaches for the door", "steps": [{"at": 0.6, "text": "Raises a hand"}]},
        "keyIds": [key_id],
    }
    endpoint = f"{root}/intent"
    assert client.put(endpoint, json={**body, "keyIds": [key_id, None]}, headers=AUTH).status_code == 400
    assert client.put(endpoint, json={**body, "keyIds": ["missing"]}, headers=AUTH).status_code == 400
    assert client.put("/gaps/c002/c003/intent", json=body, headers=AUTH).status_code == 400
    assert client.put(endpoint, json=body).status_code == 401

    with client.websocket_connect(f"/events?token={TOKEN}", headers={"Origin": ORIGIN}) as ws:
        assert ws.receive_json()["type"] == "hello"
        response = client.put(endpoint, json=body, headers=AUTH)
        assert response.status_code == 200, response.text
        assert ws.receive_json()["type"] == "project.changed"
    stored = pj.open_project(opened).project.gaps[0]
    assert stored.intent is not None and stored.intent.description == "Reaches for the door"
    assert stored.intent.steps == (pl.IntentStep(at=0.6, text="Raises a hand"),)
    assert stored.intent_key_ids == [key_id]


INTENT = "/gaps/c001/c002/intent"


def saved_intent(client: TestClient) -> dict[str, Any]:
    """The intent of the first gap as the core has it now, with its key links."""
    gap = client.get("/project", headers=AUTH).json()["project"]["gaps"][0]
    return {**(gap["intent"] or {}), "keyIds": gap["intentKeyIds"]}


def change_intent(client: TestClient, changes: dict[str, Any], was: dict[str, Any]) -> tuple[int, str | None]:
    """Saves only `changes`; answers the status and, for a refusal, its error type."""
    response = client.put(INTENT, json={"changes": changes, "was": was}, headers=AUTH)
    body = response.json()
    return response.status_code, None if response.is_success else body["error"]["type"]


def test_an_intent_change_keeps_the_fields_another_client_saved(client: TestClient, opened: Path) -> None:
    """the page read "she waits"; the assistant saved the whole intent before the page's save came."""
    # An intent, and a gap, that do not exist yet have empty fields.
    assert change_intent(client, {"description": "she waits"}, {"description": ""}) == (200, None)
    theirs = {"description": "they leave", "steps": [{"at": 0.3, "text": "turns"}], "keep": ["hat"]}
    assert client.put(INTENT, json={"intent": theirs}, headers=AUTH).status_code == 200
    assert change_intent(client, {"camera": "pan"}, {"camera": ""}) == (200, None)
    assert saved_intent(client) == {**theirs, "camera": "pan", "avoid": [], "keyIds": []}
    # An empty value is a change like any other, not a field left out.
    cleared, was = {"keep": [], "camera": ""}, {"keep": ["hat"], "camera": "pan"}
    assert change_intent(client, cleared, was) == (200, None)
    stored = pj.open_project(opened).project.gaps[0].intent
    assert stored is not None and (stored.keep, stored.camera, stored.description) == ((), "", "they leave")


def test_an_intent_change_made_from_an_older_value_writes_nothing(client: TestClient, opened: Path) -> None:
    client.put(INTENT, json={"intent": {"description": "they leave"}}, headers=AUTH)
    before = client.get("/project", headers=AUTH).json()
    changes = {"description": "she runs", "camera": "pan"}
    response = client.put(
        INTENT, json={"changes": changes, "was": {"description": "she waits", "camera": ""}}, headers=AUTH
    )
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["type"] == "IntentConflictError"
    assert "description" in error["message"] and "camera" not in error["message"]
    assert "they leave" not in error["message"] and "she runs" not in error["message"]
    after = client.get("/project", headers=AUTH).json()
    assert (after["project"], after["revision"]) == (before["project"], before["revision"])
    # What is stored counts exactly: the page sends it as it read it, spaces included.
    client.put(INTENT, json={"intent": {"description": "they leave "}}, headers=AUTH)
    assert change_intent(client, {"description": "x"}, {"description": "they leave"})[0] == 409
    assert change_intent(client, {"description": "x"}, {"description": "they leave "}) == (200, None)


def test_an_intent_change_sent_again_after_its_answer_was_lost_ends_well(
    client: TestClient, opened: Path
) -> None:
    first = {"description": "rain", "camera": "pan"}
    was = {"description": "", "camera": ""}
    assert change_intent(client, first, was) == (200, None)
    assert change_intent(client, first, was) == (200, None)
    # One field holds the new value already, the other one still the old: both are written.
    half, half_was = {"description": "rain", "keep": ["hat"]}, {"description": "", "keep": []}
    assert change_intent(client, half, half_was) == (200, None)
    # The same value does not let another field go over a newer one.
    assert change_intent(client, {**first, "keep": []}, {**was, "keep": ["coat"]})[0] == 409
    assert saved_intent(client) == {
        **first,
        "steps": [],
        "keep": ["hat"],
        "avoid": [],
        "keyIds": [],
    }


def test_an_intent_change_that_changes_nothing_writes_nothing(client: TestClient, opened: Path) -> None:
    """the project's revision moved, so an import's Undo was refused after such a save."""
    empty = client.get("/project", headers=AUTH).json()
    assert change_intent(client, {"camera": ""}, {"camera": ""}) == (200, None)
    assert client.get("/project", headers=AUTH).json() == empty, "no gap is made for it"
    assert change_intent(client, {"camera": "pan"}, {"camera": ""}) == (200, None)
    file = opened / "project.json"
    before, written = client.get("/project", headers=AUTH).json(), file.read_bytes()
    body = {"changes": {"camera": "pan"}, "was": {"camera": ""}}
    answer = client.put(INTENT, json=body, headers=AUTH)
    assert (answer.status_code, answer.json()) == (200, before)
    assert file.read_bytes() == written


def test_intent_steps_and_their_key_links_change_as_one_field(client: TestClient, opened: Path) -> None:
    candidate = "runs/example/key.png"
    (opened / candidate).parent.mkdir()
    (opened / candidate).write_bytes(PNG)
    root = "/gaps/c001/c002"
    client.put(f"{root}/chosen", json={"chosen": [candidate]}, headers=AUTH)
    key = client.post(f"{root}/keys", json={"path": candidate, "timeFrames": 18}, headers=AUTH)
    key_id = key.json()["project"]["keys"][0]["id"]
    steps = [{"at": 0.6, "text": "turns"}]
    none: dict[str, Any] = {"steps": [], "keyIds": []}
    unlinked: dict[str, Any] = {"steps": steps, "keyIds": [None]}
    linked = {"steps": steps, "keyIds": [key_id]}
    assert client.put(INTENT, json={"intent": {"steps": steps}}, headers=AUTH).status_code == 200
    assert change_intent(client, linked, none)[0] == 409
    assert change_intent(client, linked, unlinked) == (200, None), "no links are the same as empty ones"
    assert change_intent(client, none, unlinked)[0] == 409, "only the link differs"
    assert change_intent(client, {"camera": "pan"}, {"camera": ""}) == (200, None)
    assert saved_intent(client)["keyIds"] == [key_id]
    for links in (["missing"], [key_id, None], []):
        status = change_intent(client, {"steps": [{"at": 0.1, "text": "x"}] * 3, "keyIds": links}, linked)
        assert status == ((200, None) if not links else (400, "GapError"))
        if not links:
            assert saved_intent(client)["keyIds"] == []


def test_an_intent_change_for_a_gap_that_is_gone_is_refused(client: TestClient, opened: Path) -> None:
    changes, was = {"camera": "pan"}, {"camera": ""}
    assert change_intent(client, changes, was) == (200, None)
    assert client.post("/cuts/delete", json={"ids": ["c002"]}, headers=AUTH).status_code == 200
    assert change_intent(client, {"camera": "tilt"}, {"camera": "pan"}) == (400, "GapError")


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"intent": {}, "changes": {"camera": "pan"}, "was": {"camera": ""}},
        {"changes": {"camera": "pan"}},
        {"was": {"camera": ""}},
        {"changes": {}, "was": {}},
        {"changes": {"camera": "pan"}, "was": {"description": ""}},
        {"changes": {"camera": "pan"}, "was": {"camera": ""}, "keyIds": [None]},
        {"changes": {"steps": []}, "was": {"steps": []}},
    ],
)
def test_an_intent_request_has_one_whole_form(client: TestClient, opened: Path, body: dict[str, Any]) -> None:
    assert client.put(INTENT, json=body, headers=AUTH).status_code == 422
    assert client.get("/project", headers=AUTH).json()["project"]["gaps"] == []


def test_cleanup_protects_inactive_and_child_gaps_keys_timeline_and_inputs(op: pj.OpenProject) -> None:
    chosen, child, timeline, original, derived, used, remove = (
        f"gaps/{name}.png"
        for name in ("chosen", "child", "timeline", "original", "derived", "used", "remove")
    )
    for path in (chosen, child, timeline, original, derived, used, remove):
        write_project_file(op, path)
    gaps.set_chosen(op, "c001", "c002", [chosen])
    gaps.accept_key(op, "c001", "c002", chosen, key_id="k0001")
    gaps.set_chosen(op, "c001", "c002", [])  # accepted key remains live by itself
    gaps.set_chosen(op, "k0001", "c002", [child])
    outputs = [chosen, child, timeline, original, derived, used, remove]
    gaps.record_run(op, "k0001", "c002", pj.Run(plugin="generate.fake@1", outputs=outputs))
    gaps.record_run(op, "c002", "c003", pj.Run(plugin="generate.fake@1", outputs=[remove]))
    op.project.cuts.reverse()  # both root gaps are inactive
    op.project.cuts[0].src = original
    op.project.cuts[0].derived = derived
    op.project.timeline = [TimelineItem(ref=timeline, duration_frames=10)]
    op.save()
    record = make_run_record("later", outputs=[]).model_copy(update={"input_hashes": {used: "hash"}})

    plan = cleanup.plan(op, [record], [])
    assert list(plan) == [remove]
    assert cleanup.remove(op, plan) == ([remove], [])
    reopened = pj.open_project(op.folder)
    assert reopened.project.all_gaps()[2].runs[0].outputs == outputs[:-1]
    assert reopened.project.all_gaps()[3].runs[0].outputs == []
    assert all(op.resolve(path).is_file() for path in outputs[:-1])


def test_cleanup_save_error_keeps_files_and_project(
    op: pj.OpenProject, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = "gaps/candidate.png"
    file = write_project_file(op, path)
    gaps.record_run(op, "c001", "c002", pj.Run(plugin="generate.fake@1", outputs=[path]))
    before = op.project

    def fail_save(folder: Path, project: pj.Project) -> None:
        raise ProjectWriteError("disk full")

    monkeypatch.setattr(store, "save", fail_save)
    with pytest.raises(ProjectWriteError, match="disk full"):
        cleanup.remove(op, cleanup.plan(op, [], []))
    assert file.is_file()
    assert op.project is before
    assert pj.open_project(op.folder).project == before


def test_cleanup_reports_failed_deletions_and_can_retry(
    op: pj.OpenProject, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = ["runs/r1/first.png", "runs/r1/second.png"]
    first, second = [write_project_file(op, path) for path in paths]
    record = make_run_record("r1", outputs=paths)
    gaps.attach_run_record(op, "c001", "c002", record)
    unlink = Path.unlink

    def fail_for_second(path: Path, missing_ok: bool = False) -> None:
        if path == second:
            raise PermissionError("file in use")
        unlink(path, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail_for_second)
        assert cleanup.remove(op, cleanup.plan(op, [record], [])) == ([paths[0]], [paths[1]])
    assert not first.exists() and second.is_file()
    assert pj.open_project(op.folder).project.gaps[0].runs[0].outputs == []
    assert cleanup.remove(op, cleanup.plan(op, [record], [])) == ([paths[1]], [])


def test_cleanup_skips_linked_candidate_paths(op: pj.OpenProject, tmp_path: Path) -> None:
    outside = tmp_path / "outside.png"
    outside.write_bytes(PNG)
    real = write_project_file(op, "gaps/inside.png")
    try:
        (op.folder / "gaps" / "outside.png").symlink_to(outside)
        (op.folder / "gaps" / "alias.png").symlink_to(real)
    except OSError as e:
        pytest.skip(f"symlinks unavailable: {e}")
    paths = ["gaps/outside.png", "gaps/alias.png", "gaps/inside.png", "runs/provenance.json"]
    write_project_file(op, paths[-1])
    gaps.record_run(op, "c001", "c002", pj.Run(plugin="generate.fake@1", outputs=paths))
    gaps.set_chosen(op, "c002", "c003", ["gaps/alias.png"])
    assert cleanup.plan(op, [], []) == {}
    assert outside.is_file() and real.is_file()


def test_cleanup_requires_fresh_confirmation_and_preserves_run_history(
    client: TestClient, opened: Path
) -> None:
    job_body = {
        "pluginId": "generate.fake-gap",
        "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png", "count": 4},
        "gap": ["c001", "c002"],
        "seed": 456,
    }
    submitted = client.post("/jobs", json=job_body, headers=AUTH).json()
    job = wait_for(client, submitted["id"], "succeeded")
    chosen, kept, discarded, staged = job["outputs"]
    record = opened / "runs" / f"{job['id']}.json"
    before = record.read_bytes()
    chosen_url = "/gaps/c001/c002/chosen"
    assert client.put(chosen_url, json={"chosen": [chosen]}, headers=AUTH).status_code == 200
    assert (
        client.post("/gaps/c001/c002/candidates/discard", json={"path": discarded}, headers=AUTH).status_code
        == 200
    )

    def preview() -> dict[str, Any]:
        response = client.post(
            "/project/cleanup/preview", json={"projectFolder": str(opened), "keep": [kept]}, headers=AUTH
        )
        assert response.status_code == 200, response.text
        result: dict[str, Any] = response.json()
        return result

    assert client.post("/project/cleanup", json={"token": "unconfirmed"}, headers=AUTH).status_code == 409
    first = preview()
    assert first["count"] == 2
    assert first["totalBytes"] == sum((opened / path).stat().st_size for path in (discarded, staged))
    assert all((opened / path).is_file() for path in job["outputs"])
    assert client.put(chosen_url, json={"chosen": [chosen, staged]}, headers=AUTH).status_code == 200
    assert client.post("/project/cleanup", json={"token": first["token"]}, headers=AUTH).status_code == 409
    assert all((opened / path).is_file() for path in job["outputs"])

    second = preview()
    assert client.post("/project/open", json={"folder": str(opened)}, headers=AUTH).status_code == 200
    assert client.post("/project/cleanup", json={"token": second["token"]}, headers=AUTH).status_code == 409
    assert (opened / discarded).is_file()
    assert client.put(chosen_url, json={"chosen": [chosen]}, headers=AUTH).status_code == 200

    token = preview()["token"]
    with client.websocket_connect(f"/events?token={TOKEN}", headers={"Origin": ORIGIN}) as ws:
        assert ws.receive_json()["type"] == "hello"
        result = client.post("/project/cleanup", json={"token": token}, headers=AUTH)
        assert result.status_code == 200, result.text
        assert result.json() == {"removedCount": 2, "failedPaths": []}
        assert bare(ws.receive_json()) == {"type": "project.changed", "op": "project.cleanup"}
    assert client.post("/project/cleanup", json={"token": token}, headers=AUTH).status_code == 409
    assert all((opened / path).is_file() for path in (chosen, kept))
    assert all(not (opened / path).exists() for path in (discarded, staged))
    assert record.read_bytes() == before
    gap = pj.open_project(opened).project.gaps[0]
    assert gap.chosen == [chosen] and gap.runs[0].outputs == [chosen, kept]
    assert gap.runs[0].seed == 456
    assert preview()["count"] == 0

    # Old records remain inspectable, but neither reattachment nor cache reuse can resurrect files.
    response = client.post("/gaps/c001/c002/runs", json={"runId": job["id"]}, headers=AUTH)
    assert response.json()["project"]["gaps"][0]["runs"][0]["outputs"] == [chosen, kept]
    replacement = client.post("/jobs", json=job_body, headers=AUTH).json()
    new_job = wait_for(client, replacement["id"], "succeeded")
    assert new_job["cachedFrom"] is None and len(new_job["outputs"]) == 4


def test_cleanup_waits_for_queued_jobs(client: TestClient, opened: Path) -> None:
    body = {"projectFolder": str(opened)}
    response = client.post("/project/cleanup/preview", json=body, headers=AUTH)
    assert response.status_code == 200
    token = response.json()["token"]
    assert client.post("/jobs/pause", headers=AUTH).status_code == 200
    job = client.post(
        "/jobs",
        headers=AUTH,
        json={
            "pluginId": "generate.fake-gap",
            "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png"},
        },
    )
    assert job.json()["state"] == "queued"
    assert client.post("/project/cleanup/preview", json=body, headers=AUTH).status_code == 409
    assert client.post("/project/cleanup", json={"token": token}, headers=AUTH).status_code == 409


def test_gap_endpoints_and_cut_reorder_lifecycle(client: TestClient, opened: Path) -> None:
    with client.websocket_connect(f"/events?token={TOKEN}", headers={"Origin": ORIGIN}) as ws:
        assert ws.receive_json()["type"] == "hello"

        # 1. Prompt
        r = client.put(
            "/gaps/c001/c002/prompt",
            json={"text": "fade to motion", "by": "prompt.fake-gap@1.0.0"},
            headers=AUTH,
        )
        assert r.status_code == 200, r.text
        view = r.json()
        assert view["activeGaps"] == [["c001", "c002"]]
        assert view["project"]["gaps"][0]["prompt"] == {
            "text": "fade to motion",
            "by": "prompt.fake-gap@1.0.0",
            "negative": "",
        }
        assert bare(ws.receive_json()) == {"type": "project.changed", "op": "gaps.prompt"}

        # 2. Run a job without `gap` then attach manually via POST /gaps/{after}/{before}/runs
        submitted = client.post(
            "/jobs",
            json={
                "pluginId": "generate.fake-gap",
                "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png", "count": 2},
                "seed": 123,
            },
            headers=AUTH,
        ).json()
        job = wait_for(client, submitted["id"], "succeeded")
        while True:
            ev = ws.receive_json()
            if ev["type"] == "job.changed" and ev["job"]["state"] == "succeeded":
                break

        attached = client.post("/gaps/c001/c002/runs", json={"runId": job["id"]}, headers=AUTH)
        assert attached.status_code == 200, attached.text
        assert bare(ws.receive_json()) == {"type": "project.changed", "op": "gaps.run"}
        assert attached.json()["project"]["gaps"][0]["runs"][0]["outputs"] == job["outputs"]

        # 3. Chosen
        chosen_order = [job["outputs"][1], job["outputs"][0]]
        chosen_resp = client.put("/gaps/c001/c002/chosen", json={"chosen": chosen_order}, headers=AUTH)
        assert chosen_resp.status_code == 200, chosen_resp.text
        assert chosen_resp.json()["project"]["gaps"][0]["chosen"] == chosen_order
        assert bare(ws.receive_json()) == {"type": "project.changed", "op": "gaps.chosen"}

        # 4. Discard one candidate (updates chosen & runs, keeps run record and file on disk)
        discarded = client.post(
            "/gaps/c001/c002/candidates/discard",
            json={"path": job["outputs"][0]},
            headers=AUTH,
        )
        assert discarded.status_code == 200, discarded.text
        assert bare(ws.receive_json()) == {"type": "project.changed", "op": "gaps.discard"}
        gap = discarded.json()["project"]["gaps"][0]
        assert gap["chosen"] == [job["outputs"][1]]
        assert gap["runs"][0]["outputs"] == [job["outputs"][1]]
        assert (opened / job["outputs"][0]).is_file()
        assert client.get(f"/runs/{job['id']}", headers=AUTH).json()["outputs"] == job["outputs"]

    # 5. Reordering via /cuts/move preserves inactive gap data and restores activeGaps when adjacent again
    moved_away = client.post("/cuts/move", json={"ids": ["c001"], "index": 3}, headers=AUTH).json()
    assert [c["id"] for c in moved_away["project"]["cuts"]] == ["c002", "c003", "c001"]
    assert moved_away["activeGaps"] == []
    assert len(moved_away["project"]["gaps"]) == 1
    assert moved_away["project"]["gaps"][0]["chosen"] == [job["outputs"][1]]

    moved_back = client.post("/cuts/move", json={"ids": ["c001"], "index": 0}, headers=AUTH).json()
    assert [c["id"] for c in moved_back["project"]["cuts"]] == ["c001", "c002", "c003"]
    assert moved_back["activeGaps"] == [["c001", "c002"]]
    assert moved_back["project"]["gaps"][0]["prompt"]["text"] == "fade to motion"
    assert moved_back["project"]["gaps"][0]["chosen"] == [job["outputs"][1]]


def test_gap_endpoint_errors(client: TestClient, opened: Path) -> None:
    assert client.post("/gaps/c001/c002/runs", json={"runId": "missing"}, headers=AUTH).status_code == 404
    assert client.put("/gaps/c001/c999/prompt", json={"text": "x"}, headers=AUTH).status_code == 400
    assert (
        client.put("/gaps/c001/c002/chosen", json={"chosen": ["cuts/c001.png"]}, headers=AUTH).status_code
        == 400
    )
    assert (
        client.put("/gaps/c001/c002/chosen", json={"chosen": ["../escape.png"]}, headers=AUTH).status_code
        == 422
    )
    assert (
        client.post(
            "/gaps/c001/c002/candidates/discard", json={"path": "../escape.png"}, headers=AUTH
        ).status_code
        == 422
    )
    failed = client.post(
        "/jobs",
        json={
            "pluginId": "generate.fake-gap",
            "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png"},
            "settings": {"fail": True},
        },
        headers=AUTH,
    ).json()
    wait_for(client, failed["id"], "failed")
    attach_failed = client.post("/gaps/c001/c002/runs", json={"runId": failed["id"]}, headers=AUTH)
    assert attach_failed.status_code == 400 and attach_failed.json()["error"]["type"] == "GapError"


def test_job_with_gap_attaches_before_terminal_ws_event_and_on_cache_hit(
    client: TestClient, opened: Path, gen_plugin: FakeGenerate
) -> None:
    body = {
        "pluginId": "generate.fake-gap",
        "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png", "count": 2},
        "seed": 55,
        "gap": ["c001", "c002"],
    }
    attached_on_terminal: list[int] = []

    with client.websocket_connect(f"/events?token={TOKEN}", headers={"Origin": ORIGIN}) as ws:
        assert ws.receive_json()["type"] == "hello"

        resp = client.post("/jobs", json=body, headers=AUTH)
        assert resp.status_code == 200, resp.text
        submitted = resp.json()
        assert submitted["tag"] == "gap c001→c002"
        job_id = submitted["id"]

        def verify_already_attached(_event: dict[str, Any]) -> None:
            proj = client.get("/project", headers=AUTH).json()
            assert len(proj["project"]["gaps"]) == 1
            assert len(proj["project"]["gaps"][0]["runs"]) == 1
            attached_on_terminal.append(len(proj["project"]["gaps"][0]["runs"]))
            disk = json.loads((opened / pj.PROJECT_FILE).read_text(encoding="utf-8"))
            assert len(disk["gaps"][0]["runs"]) == 1

        events = collect_until_job_done(ws, job_id, on_terminal=verify_already_attached)
        assert attached_on_terminal == [1]
        ops = [e.get("op") for e in events if e["type"] == "project.changed"]
        assert "gaps.run" in ops
        assert events[-1]["type"] == "job.changed" and events[-1]["job"]["state"] == "succeeded"
        assert [bare(e) for e in events].index({"type": "project.changed", "op": "gaps.run"}) < len(
            events
        ) - 1

        # Cache hit for a DIFFERENT gap pair (same input bytes/settings/seed, or after running without gap):
        # First run on ("c002", "c003") with identical settings & seed? Make c003 identical or reuse c001/c002
        # after verifying a fresh run without `gap` hits cache when later submitted with `gap`:
        plain_body = {
            "pluginId": "generate.fake-gap",
            "input": {"cut_a": "cuts/c002.png", "cut_b": "cuts/c003.png", "count": 1},
            "seed": 88,
        }
        plain = client.post("/jobs", json=plain_body, headers=AUTH).json()
        collect_until_job_done(ws, plain["id"])
        assert gen_plugin.calls == 2
        assert len(client.get("/project", headers=AUTH).json()["project"]["gaps"]) == 1

        cached_with_gap = {**plain_body, "gap": ["c002", "c003"]}
        hit_attached: list[int] = []

        def verify_hit_attached(_event: dict[str, Any]) -> None:
            proj = client.get("/project", headers=AUTH).json()
            g = next(x for x in proj["project"]["gaps"] if x["after"] == "c002" and x["before"] == "c003")
            hit_attached.append(len(g["runs"]))

        hit_resp = client.post("/jobs", json=cached_with_gap, headers=AUTH)
        assert hit_resp.status_code == 200, hit_resp.text
        hit_job = hit_resp.json()
        assert hit_job["cachedFrom"] == plain["id"] and hit_job["state"] == "succeeded"
        assert gen_plugin.calls == 2  # served from cache

        hit_events = collect_until_job_done(ws, hit_job["id"], on_terminal=verify_hit_attached)
        assert hit_attached == [1]
        assert bare(hit_events[0]) == {"type": "project.changed", "op": "gaps.run"}
        assert hit_events[-1]["type"] == "job.changed" and hit_events[-1]["job"]["state"] == "succeeded"

        # Submitting the exact same cached job again is idempotent (still 1 run on gap)
        again = client.post("/jobs", json=cached_with_gap, headers=AUTH).json()
        collect_until_job_done(ws, again["id"])
        proj = client.get("/project", headers=AUTH).json()
        g = next(x for x in proj["project"]["gaps"] if x["after"] == "c002" and x["before"] == "c003")
        assert len(g["runs"]) == 1


def test_prompt_and_negative_prompt_are_written_one_by_one(op: pj.OpenProject) -> None:
    """a write of one keeps the other, and who wrote the text stays with the text."""
    gaps.set_prompt(op, "c001", "c002", "drafted", by="prompt.fake@1", negative="blurry")
    gaps.set_prompt(op, "c001", "c002", negative="blurry, text")
    assert read_project_json(op)["gaps"][0]["prompt"] == {
        "text": "drafted",
        "by": "prompt.fake@1",
        "negative": "blurry, text",
    }
    gaps.set_prompt(op, "c001", "c002", "typed")
    prompt = pj.open_project(op.folder).project.gaps[0].prompt
    assert (prompt.text, prompt.by, prompt.negative) == ("typed", None, "blurry, text")
    gaps.set_prompt(op, "c001", "c002", negative="")
    assert op.project.gaps[0].prompt.negative == ""


def test_negative_prompt_route(client: TestClient, opened: Path) -> None:
    route = "/gaps/c001/c002/prompt"
    client.put(route, json={"text": "walks"}, headers=AUTH).raise_for_status()
    saved = client.put(route, json={"negative": "blurry"}, headers=AUTH)
    assert saved.status_code == 200, saved.text
    assert saved.json()["project"]["gaps"][0]["prompt"] == {"text": "walks", "by": None, "negative": "blurry"}
    assert client.put(route, json={}, headers=AUTH).status_code == 422
    client.post("/project/close", headers=AUTH).raise_for_status()
    reopened = client.post("/project/open", json={"folder": str(opened)}, headers=AUTH).json()
    assert reopened["project"]["gaps"][0]["prompt"]["negative"] == "blurry"


def test_motion_attaches_while_prompt_does_not_and_retry_preserves_gap(
    client: TestClient, opened: Path, gen_plugin: FakeGenerate
) -> None:
    # Motion role attaches when succeeded with outputs
    motion = client.post(
        "/jobs",
        json={
            "pluginId": "motion.fake-gap",
            "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png", "duration_frames": 8, "fps": 10},
            "gap": ["c001", "c002"],
        },
        headers=AUTH,
    ).json()
    wait_for(client, motion["id"], "succeeded")
    proj = client.get("/project", headers=AUTH).json()
    assert len(proj["project"]["gaps"][0]["runs"]) == 1

    # Prompt role with gap sets default tag, does NOT attach to gap.runs
    prompt_job = client.post(
        "/jobs",
        json={
            "pluginId": "prompt.fake-gap",
            "input": {"cut_a": "cuts/c002.png", "cut_b": "cuts/c003.png"},
            "gap": ["c002", "c003"],
        },
        headers=AUTH,
    ).json()
    assert prompt_job["tag"] == "gap c002→c003"
    wait_for(client, prompt_job["id"], "succeeded")
    proj = client.get("/project", headers=AUTH).json()
    assert [g["after"] for g in proj["project"]["gaps"]] == ["c001"]

    # Cancelled job can be retried and preserves its gap link
    slow = client.post(
        "/jobs",
        json={
            "pluginId": "generate.fake-gap",
            "input": {"cut_a": "cuts/c002.png", "cut_b": "cuts/c003.png", "count": 1},
            "settings": {"wait": True},
            "seed": 314,
            "gap": ["c002", "c003"],
        },
        headers=AUTH,
    ).json()
    assert gen_plugin.started.wait(5)
    client.post(f"/jobs/{slow['id']}/cancel", headers=AUTH)
    wait_for(client, slow["id"], "cancelled")
    assert all(g["after"] != "c002" for g in client.get("/project", headers=AUTH).json()["project"]["gaps"])

    gen_plugin.gate.set()
    retried = client.post(f"/jobs/{slow['id']}/retry", headers=AUTH)
    assert retried.status_code == 200, retried.text
    retried_job = retried.json()
    assert retried_job["retryOf"] == slow["id"]
    assert retried_job["tag"] == "gap c002→c003"
    wait_for(client, retried_job["id"], "succeeded")

    proj = client.get("/project", headers=AUTH).json()
    g2 = next(g for g in proj["project"]["gaps"] if g["after"] == "c002" and g["before"] == "c003")
    assert len(g2["runs"]) == 1 and g2["runs"][0]["seed"] == 314

    # Invalid gap pair on submit is rejected cleanly before queueing
    bad = client.post(
        "/jobs",
        json={
            "pluginId": "generate.fake-gap",
            "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png"},
            "gap": ["c001", "c001"],
        },
        headers=AUTH,
    )
    assert bad.status_code == 400 and bad.json()["error"]["type"] == "GapError"


def test_custom_tag_is_kept_and_deleted_cut_while_running_is_safe(
    client: TestClient, opened: Path, gen_plugin: FakeGenerate
) -> None:
    gen_plugin.gate.clear()
    gen_plugin.started.clear()
    slow = client.post(
        "/jobs",
        json={
            "pluginId": "generate.fake-gap",
            "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png", "count": 1},
            "settings": {"wait": True},
            "tag": "custom gap tag",
            "gap": ["c001", "c002"],
        },
        headers=AUTH,
    ).json()
    assert slow["tag"] == "custom gap tag"
    assert gen_plugin.started.wait(5)
    refused = client.post("/cuts/delete", json={"ids": ["c002"]}, headers=AUTH)
    assert refused.status_code == 409 and "custom gap tag" in refused.json()["error"]["message"]
    # the gap can still go by another way, and then the result has no place in the project
    core = client.app.state.core  # type: ignore[attr-defined]

    def remove() -> None:
        with core.project() as op:
            cuts.delete(op, ["c002"])

    core.run("test.remove-cut", remove)
    gen_plugin.gate.set()
    done = wait_for(client, slow["id"], "succeeded")
    assert done["state"] == "succeeded"
    assert client.get("/project", headers=AUTH).json()["project"]["gaps"] == []


def test_key_ids_never_repeat_after_a_delete(op: pj.OpenProject) -> None:
    from komadirector.project import cuts

    write_project_file(op, "runs/r1/a.png")
    write_project_file(op, "runs/r2/b.png")
    gaps.set_chosen(op, "c001", "c002", ["runs/r1/a.png"])
    first = gaps.accept_key(op, "c001", "c002", "runs/r1/a.png")
    assert [k.id for k in first.keys] == ["k0001"]
    child = first.all_gaps()[1]
    gaps.set_chosen(op, child.after, child.before, ["runs/r2/b.png"])
    second = gaps.accept_key(op, child.after, child.before, "runs/r2/b.png")
    assert [k.id for k in second.keys] == ["k0001", "k0002"]
    # deleting the cut that owns k0001's root gap removes k0001 and k0002 together; make a lone survivor
    cuts.delete(op, ["c001"])
    assert op.project.keys == []
    write_project_file(op, "runs/r3/c.png")
    gaps.set_chosen(op, "c002", "c003", ["runs/r3/c.png"])
    third = gaps.accept_key(op, "c002", "c003", "runs/r3/c.png")
    # the removal can be undone, so its keys still hold their ids
    assert [k.id for k in third.keys] == ["k0003"]


def test_next_key_id_skips_existing_numbers() -> None:
    keys = [Key(id="k0002", source="runs/r/a.png"), Key(id="x", source="runs/r/b.png")]
    assert gaps._next_key_id(keys) == "k0003"


def test_key_kind_distinguishes_cut_from_output() -> None:
    assert Key(id="k1", source="out.png").kind == "output"  # an output stored at the project root
    assert Key(id="k2", kind="cut", source="c001").kind == "cut"
    with pytest.raises(ValueError):
        Key(id="k3", source="../escape.png")
    cut = pj.Cut(id="c001", src="cuts/c001.png")
    base = {"version": 2, "cuts": [cut.model_dump()]}
    pj.Project.model_validate({**base, "keys": [{"id": "k1", "source": "out.png"}]})
    pj.Project.model_validate({**base, "keys": [{"id": "k2", "kind": "cut", "source": "c001"}]})
    with pytest.raises(ValueError, match="unknown cut"):
        pj.Project.model_validate({**base, "keys": [{"id": "k3", "kind": "cut", "source": "c999"}]})


def test_gap_intent_stores_the_structured_intent(op: pj.OpenProject) -> None:
    from komadirector.plugins.contract import Intent

    intent = Intent(description="she turns", steps=(), camera="zoom")
    gap = pj.Gap.model_validate({"after": "c001", "before": "c002", "intent": intent.model_dump(mode="json")})
    assert gap.intent == intent


def test_a_full_disk_keeps_the_candidates_and_saves_them_again(
    client: TestClient, opened: Path, gen_plugin: FakeGenerate, monkeypatch: pytest.MonkeyPatch
) -> None:
    """when the run record cannot be written (OSError 28), the job does not read as plain success,
    its outputs stay, and `POST /jobs/{id}/save` records and attaches them without running the plugin."""
    import errno

    from komadirector import runs as runs_module

    write_json = runs_module._write_json

    def full_disk(path: Path, data: Any) -> None:
        raise OSError(errno.ENOSPC, "No space left on device", str(path))

    monkeypatch.setattr(runs_module, "_write_json", full_disk)
    body = {
        "pluginId": "generate.fake-gap",
        "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png", "count": 2},
        "gap": ["c001", "c002"],
    }
    with client.websocket_connect(f"/events?token={TOKEN}", headers={"Origin": ORIGIN}) as ws:
        assert ws.receive_json()["type"] == "hello"
        job_id = client.post("/jobs", json=body, headers=AUTH).json()["id"]
        events = collect_until_job_done(ws, job_id)
    terminal = events[-1]["job"]
    assert terminal["saveError"] is not None and "No space left on device" in terminal["saveError"]
    assert str(opened) not in terminal["saveError"]  # the OS's reason, not the path
    job = client.get(f"/jobs/{job_id}", headers=AUTH).json()
    assert job["saveError"] == terminal["saveError"]
    assert len(job["outputs"]) == 2 and all((opened / out).is_file() for out in job["outputs"])
    assert client.get(f"/runs/{job_id}", headers=AUTH).status_code == 404
    assert client.get("/project", headers=AUTH).json()["project"]["gaps"] == []
    # A job whose results are not saved is not offered for a new generation.
    assert client.post(f"/jobs/{job_id}/retry", headers=AUTH).status_code == 400

    # "Clear finished" keeps the job, the only way to its results, and says so.
    cleared = client.post("/jobs/clear", headers=AUTH).json()
    assert [j["id"] for j in cleared["jobs"]] == [job_id] and cleared["keptUnsaved"] == 1

    # Still full: saving again fails again and says so.
    still = client.post(f"/jobs/{job_id}/save", headers=AUTH)
    assert still.status_code == 200 and still.json()["saveError"] is not None

    monkeypatch.setattr(runs_module, "_write_json", write_json)
    with client.websocket_connect(f"/events?token={TOKEN}", headers={"Origin": ORIGIN}) as ws:
        assert ws.receive_json()["type"] == "hello"
        saved = client.post(f"/jobs/{job_id}/save", headers=AUTH)
        assert saved.status_code == 200, saved.text
        assert bare(ws.receive_json()) == {"type": "project.changed", "op": "gaps.run"}
        changed = ws.receive_json()
        assert changed["type"] == "job.changed" and changed["job"]["saveError"] is None
    assert saved.json()["saveError"] is None and saved.json()["state"] == "succeeded"
    assert gen_plugin.calls == 1  # the plugin did not run again
    assert client.get(f"/runs/{job_id}", headers=AUTH).json()["outputs"] == job["outputs"]
    gap = client.get("/project", headers=AUTH).json()["project"]["gaps"][0]
    assert gap["runs"][0]["outputs"] == job["outputs"]
    # Nothing left to save.
    again = client.post(f"/jobs/{job_id}/save", headers=AUTH)
    assert again.status_code == 400 and "no unsaved results" in again.json()["error"]["message"]
    cleared = client.post("/jobs/clear", headers=AUTH).json()  # saved: it can be cleared now
    assert cleared["jobs"] == [] and cleared["keptUnsaved"] == 0


def test_a_copy_to_another_drive_that_failed_half_way_is_done_again(
    client: TestClient, opened: Path, gen_plugin: FakeGenerate, monkeypatch: pytest.MonkeyPatch
) -> None:
    """with the project on another drive than the private storage, the outputs are copied. The part
    copied before the disk was full stayed as `runs/<id>` and made every later try fail."""
    import errno
    import shutil

    rename, copy2 = os.rename, shutil.copy2
    runs = opened / "runs"
    private = CoreState.job_private_root()
    copied: list[str] = []
    room = False

    def other_drive(src: Any, dst: Any) -> None:
        if Path(src).is_relative_to(private) != Path(dst).is_relative_to(private):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        rename(src, dst)

    def second_file_does_not_fit(src: Any, dst: Any, **kwargs: Any) -> Any:
        if copied and not room:
            Path(dst).write_bytes(b"half")
            raise OSError(errno.ENOSPC, "No space left on device", str(dst))
        copied.append(Path(dst).name)
        return copy2(src, dst, **kwargs)

    monkeypatch.setattr(shutil, "copy2", second_file_does_not_fit)
    monkeypatch.setattr(os, "rename", other_drive)
    before = {p.name for p in runs.iterdir()}
    body = {
        "pluginId": "generate.fake-gap",
        "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png", "count": 2},
        "gap": ["c001", "c002"],
    }
    job_id = client.post("/jobs", json=body, headers=AUTH).json()["id"]
    job = wait_for(client, job_id, "succeeded", "failed")
    assert copied, "the first file was copied before the disk was full"
    assert "No space left on device" in job["saveError"] and str(opened) not in job["saveError"]
    assert {p.name for p in runs.iterdir()} == before  # nothing half-made is left in the project

    # Still full, then room again.
    assert client.post(f"/jobs/{job_id}/save", headers=AUTH).json()["saveError"] == job["saveError"]
    room = True
    saved = client.post(f"/jobs/{job_id}/save", headers=AUTH).json()
    assert saved["saveError"] is None
    assert len(saved["outputs"]) == 2 and all((opened / out).stat().st_size > 4 for out in saved["outputs"])
    assert {p.name for p in runs.iterdir()} == before | {job_id, f"{job_id}.json"}
    assert not (private / job_id).exists()  # the private copy goes once the project has the files
    assert gen_plugin.calls == 1


@pytest.mark.parametrize("cleanup_works", [True, False])
def test_a_copied_file_that_is_briefly_open_does_not_fail_the_save(
    client: TestClient,
    opened: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    cleanup_works: bool,
) -> None:
    """review: Windows refuses to rename the finished copy while another program (a virus scanner)
    has a file in it open. That is tried again; when it lasts, the log says what became of the copy."""
    import errno
    import shutil
    import sys

    from komadirector import fileio

    rename, rmtree = os.rename, shutil.rmtree
    runs, private = opened / "runs", CoreState.job_private_root()
    refusals = 2

    def rename_refused(src: Any, dst: Any, **kwargs: Any) -> None:
        nonlocal refusals
        if Path(src).is_relative_to(private):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        if ".copying-" in Path(src).name and refusals > 0:
            refusals -= 1
            raise PermissionError(13, "Access is denied", str(src), 5, str(dst))
        rename(src, dst, **kwargs)

    def rmtree_refused(path: Any, *args: Any, **kwargs: Any) -> None:
        if cleanup_works or ".copying-" not in Path(path).name:
            rmtree(path, *args, **kwargs)

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(fileio, "REPLACE_RETRY_SECONDS", 0.3)
    monkeypatch.setattr(os, "rename", rename_refused)
    monkeypatch.setattr(shutil, "rmtree", rmtree_refused)
    body = {"pluginId": "generate.fake-gap", "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png"}}
    first = client.post("/jobs", json=body, headers=AUTH).json()["id"]
    job = wait_for(client, first, "succeeded", "failed")
    assert refusals == 0 and job["saveError"] is None
    assert (opened / job["outputs"][0]).is_file()

    refusals = 10_000  # open for longer than the retries
    second = client.post("/jobs", json={**body, "useCache": False}, headers=AUTH).json()["id"]
    assert wait_for(client, second, "succeeded", "failed")["saveError"] is not None
    left = [p for p in runs.iterdir() if ".copying-" in p.name]
    assert len(left) == (0 if cleanup_works else 1)
    assert ("the copy was removed" in caplog.text) == cleanup_works
    assert ("part of the copy is still in runs/" in caplog.text) != cleanup_works

    refusals = 0
    assert client.post(f"/jobs/{second}/save", headers=AUTH).json()["saveError"] is None


def test_files_already_in_the_jobs_place_are_not_touched(
    client: TestClient, opened: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """only what this job wrote itself may be removed; a folder that is in its way stays."""
    publish = JobQueue._publish_outputs

    def in_the_way(queue: JobQueue, entry: Any, info: Any) -> Any:
        place = opened / "runs" / info.id
        place.mkdir(exist_ok=True)
        (place / "theirs.txt").write_text("not the job's", encoding="utf-8")
        return publish(queue, entry, info)

    monkeypatch.setattr(JobQueue, "_publish_outputs", in_the_way)
    body = {"pluginId": "generate.fake-gap", "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png"}}
    job_id = client.post("/jobs", json=body, headers=AUTH).json()["id"]
    assert wait_for(client, job_id, "succeeded", "failed")["saveError"] is not None
    assert [p.name for p in (opened / "runs").iterdir()] == [job_id]
    assert [p.name for p in (opened / "runs" / job_id).iterdir()] == ["theirs.txt"]
    assert any((CoreState.job_private_root() / job_id).iterdir())  # the job's own files are kept


def test_a_failed_gap_attachment_is_reported_and_saved_again(
    client: TestClient, opened: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """the run record is written but `project.json` cannot be (the gap attachment fails)."""
    attach = gaps.attach_run_record

    def unwritable(*args: Any, **kwargs: Any) -> None:
        raise ProjectWriteError("could not write project.json")

    monkeypatch.setattr(gaps, "attach_run_record", unwritable)
    body = {
        "pluginId": "generate.fake-gap",
        "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png"},
        "gap": ["c001", "c002"],
    }
    job_id = client.post("/jobs", json=body, headers=AUTH).json()["id"]
    job = wait_for(client, job_id, "succeeded", "failed")
    assert job["saveError"] is not None and "ProjectWriteError" in job["saveError"]
    assert client.get(f"/runs/{job_id}", headers=AUTH).status_code == 200
    assert client.get("/project", headers=AUTH).json()["project"]["gaps"] == []
    monkeypatch.setattr(gaps, "attach_run_record", attach)
    assert client.post(f"/jobs/{job_id}/save", headers=AUTH).json()["saveError"] is None
    gap = client.get("/project", headers=AUTH).json()["project"]["gaps"][0]
    assert gap["runs"][0]["outputs"] == job["outputs"]


def test_saving_again_is_refused_for_another_project(
    client: TestClient, opened: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """results are saved again only into the project opening the job was submitted in."""
    from komadirector import runs as runs_module

    def full_disk(path: Path, data: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(runs_module, "_write_json", full_disk)
    body = {"pluginId": "generate.fake-gap", "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png"}}
    job_id = client.post("/jobs", json=body, headers=AUTH).json()["id"]
    assert wait_for(client, job_id, "succeeded")["saveError"] is not None
    other = tmp_path / "other"
    assert client.post("/project/create", json={"folder": str(other)}, headers=AUTH).status_code == 200
    refused = client.post(f"/jobs/{job_id}/save", headers=AUTH)
    assert refused.status_code == 400 and "another project" in refused.json()["error"]["message"]


def test_saving_again_attaches_only_while_its_opening_is_open(
    client: TestClient, opened: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """with docs/design/project-opening.md: the results saved again attach to the gap only while
    the opening the job was submitted in is still open, like a normal completion. A reopen of
    the same folder made while the save runs queues behind it, so it reads the attached result."""
    from komadirector import runs as runs_module

    write_json = runs_module._write_json

    def full_disk(path: Path, data: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(runs_module, "_write_json", full_disk)
    body = {
        "pluginId": "generate.fake-gap",
        "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png"},
        "gap": ["c001", "c002"],
    }
    job_id = client.post("/jobs", json=body, headers=AUTH).json()["id"]
    assert wait_for(client, job_id, "succeeded")["saveError"] is not None
    monkeypatch.setattr(runs_module, "_write_json", write_json)

    state: CoreState = client.app.state.core  # type: ignore[attr-defined]
    before = client.get("/project", headers=AUTH).json()["opening"]
    save_again = state.jobs.save_again

    reopening: list[threading.Thread] = []

    def reopen_meanwhile(job: str) -> Any:
        # The same folder, a new opening: admitted now, the Open reads the folder after this save.
        thread = threading.Thread(
            target=lambda: client.post("/project/open", json={"folder": str(opened)}, headers=AUTH)
        )
        thread.start()
        reopening.append(thread)
        time.sleep(0.1)
        assert thread.is_alive(), "a reopen ran inside saving results again"
        return save_again(job)

    monkeypatch.setattr(state.jobs, "save_again", reopen_meanwhile)
    saved = client.post(f"/jobs/{job_id}/save", headers=AUTH)
    assert saved.status_code == 200, saved.text
    assert saved.json()["saveError"] is None
    reopening[0].join(10)
    now = client.get("/project", headers=AUTH).json()
    assert now["opening"] != before
    attached = [g for g in now["project"]["gaps"] if g["runs"]]
    assert attached, "the reopen read the result saved before it"
    assert any(g.runs for g in store.open_project(opened).project.gaps)
