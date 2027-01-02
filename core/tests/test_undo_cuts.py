"""Undo and Redo of removing cuts and of changing their order (#121).

The project after an undo is compared as a whole with the one before the change, in memory and on disk.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from komadirector import project as pj
from komadirector.api import ApiConfig, create_app
from komadirector.plugins.contract import Intent
from komadirector.project import cuts, gaps, history, store, undo
from komadirector.project import preprocess as preprocess_ops
from komadirector.project import timeline as timeline_ops
from komadirector.project.errors import ProjectWriteError
from komadirector.project.model import ClipUpscale, GapClassInfo, Key

AUTH = {"Authorization": "Bearer t"}


def png(path: Path, color: tuple[int, int, int] = (9, 9, 9)) -> Path:
    """A small image file of one colour."""
    Image.new("RGB", (8, 8), color).save(path)
    return path


@pytest.fixture
def op(tmp_path: Path) -> pj.OpenProject:
    """A project of five cuts in which each part that a removal takes along is used."""
    op = pj.create(tmp_path / "project")
    sources = [png(tmp_path / f"p{i}.png", color=(i * 40, 90, 200 - i * 30)) for i in range(1, 6)]
    cuts.import_files(op, sources)
    for rel in ("runs/r1/a.png", "runs/r1/b.png", "runs/r2/m.mp4", "runs/r3/up.mp4", "derived/c003.png"):
        target = op.resolve(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x")
    step = pj.PreprocessStep(id="s1", plugin_id="preprocess.x", output="derived/c003.png", run_id="p1")
    third = op.project.cuts[2].model_copy(update={"preprocess": [step], "derived": "derived/c003.png"})
    left = pj.Gap(id="k0001:left", after="c002", before="k0001", parent_id="c002:c003")
    right = pj.Gap(
        id="k0001:right",
        after="k0001",
        before="c003",
        parent_id="c002:c003",
        prompt=pj.Prompt(text="inner"),
    )
    split = pj.Gap(
        after="c002",
        before="c003",
        id="c002:c003",
        left_key="c002",
        right_key="c003",
        children=[left, right],
        prompt=pj.Prompt(text="she turns", by="prompt.x@1", negative="text"),
        runs=[pj.Run(plugin="generate.x@1", seed=7, outputs=["runs/r1/a.png", "runs/r1/b.png"])],
        chosen=["runs/r1/a.png"],
        intent=Intent(description="a slow turn"),
        pair_note="drifts",
        gap_class=GapClassInfo(value="same-shot"),
    )
    clip = pj.Gap(
        after="c003",
        before="c004",
        runs=[pj.Run(plugin="motion.x@1", outputs=["runs/r2/m.mp4"])],
        clip=pj.GapClip(
            path="runs/r2/m.mp4", frames=12, upscaled=ClipUpscale(path="runs/r3/up.mp4", plugin="up.x@1")
        ),
    )
    box = [[0.0, 0.0], [5.0, 0.0], [5.0, 5.0]]
    page = pj.Page(
        id="pg1",
        src="pages/pg1.png",
        width=10,
        height=10,
        splits=[pj.PageSplit(polygon=box, cut_id=c) for c in ("c001", "c003")],
    )
    op.replace(
        pj.Project.model_validate(
            {
                **op.project.model_dump(),
                "cuts": [*op.project.cuts[:2], third, *op.project.cuts[3:]],
                "gaps": [
                    pj.Gap(after="c001", before="c002", prompt=pj.Prompt(text="first")),
                    split,
                    pj.Gap(after="c003", before="c001", prompt=pj.Prompt(text="inactive pair")),
                    clip,
                    pj.Gap(after="c004", before="c005", transition="fade"),
                ],
                "keys": [
                    Key(
                        id="k0001",
                        source="runs/r1/a.png",
                        run_id="r1",
                        parent_gap_id="c002:c003",
                        time_frames=4,
                    )
                ],
                "timeline": [
                    pj.TimelineItem(ref="c001", duration_frames=30),
                    pj.TimelineItem(ref="c002", duration_frames=20),
                    pj.TimelineItem(ref="runs/r1/a.png", duration_frames=6),
                    pj.TimelineItem(
                        ref="c003",
                        duration_frames=45,
                        motion="pan_rtl",
                        focus=[0.2, 0.4],
                        edited=["durationFrames", "motion", "focus"],
                    ),
                    pj.TimelineItem(ref="c004", duration_frames=10),
                    pj.TimelineItem(ref="c005", duration_frames=12),
                ],
                "pages": [page],
            }
        )
    )
    gaps.set_prompt(op, "c003", "c004", "rain", write_id="w-1")
    return op


def ids(op: pj.OpenProject) -> list[str]:
    return [c.id for c in op.project.cuts]


def same(op: pj.OpenProject, expected: pj.Project) -> None:
    """The whole project is `expected`, in memory and in project.json."""
    assert op.project.model_dump() == expected.model_dump()
    assert pj.open_project(op.folder).project.model_dump() == expected.model_dump()


def undo_last(op: pj.OpenProject) -> None:
    undo.undo(op, op.history.undo[-1].id)


def redo_last(op: pj.OpenProject) -> None:
    undo.redo(op, op.history.redo[-1].id)


def refused(op: pj.OpenProject, act: Callable[[pj.OpenProject], None], reason: str) -> None:
    """`act` is refused with `reason`; the project, its file and its steps stay as they are."""
    project, steps, revision = op.project, op.history, op.revision
    disk = (op.folder / "project.json").read_bytes()
    with pytest.raises(undo.UndoConflictError, match=reason):
        act(op)
    assert (op.project, op.history, op.revision) == (project, steps, revision)
    assert (op.folder / "project.json").read_bytes() == disk


# ------------------------------------------------------------------ the exact state


@pytest.mark.parametrize(
    "removed", [["c001"], ["c003"], ["c005"], ["c002", "c003"], ["c001", "c003", "c005"], ["c005", "c001"]]
)
def test_a_removal_is_undone_and_redone_exactly(op: pj.OpenProject, removed: list[str]) -> None:
    before, writes = op.project, op.prompt_writes
    cuts.delete(op, removed)
    after, writes_after = op.project, op.prompt_writes
    assert before != after
    for _ in range(2):
        undo_last(op)
        same(op, before)
        assert op.prompt_writes == writes
        redo_last(op)
        same(op, after)
        assert op.prompt_writes == writes_after


def test_removing_every_cut_can_be_undone(op: pj.OpenProject) -> None:
    before = op.project
    cuts.delete(op, ids(op))
    assert not op.project.cuts and not op.project.gaps and not op.project.keys
    undo_last(op)
    same(op, before)


def test_changes_of_the_order_are_undone_and_redone_exactly(op: pj.OpenProject) -> None:
    states = [op.project]
    cuts.move(op, ["c001"], 5)
    states.append(op.project)
    cuts.reorder(op, ["c005", "c004", "c003", "c002", "c001"])
    states.append(op.project)
    cuts.delete(op, ["c003"])
    states.append(op.project)
    cuts.move(op, ["c004"], 0)
    states.append(op.project)
    for state in reversed(states[:-1]):
        undo_last(op)
        same(op, state)
    assert op.history.undo == ()
    for state in states[1:]:
        redo_last(op)
        same(op, state)
    assert op.history.redo == ()


def test_an_order_that_changes_nothing_is_no_step(op: pj.OpenProject) -> None:
    cuts.move(op, ["c001"], 5)
    undo_last(op)
    cuts.reorder(op, ids(op))
    assert op.history.undo == () and len(op.history.redo) == 1


def test_a_new_step_ends_redo_and_only_the_last_steps_are_kept(op: pj.OpenProject) -> None:
    cuts.delete(op, ["c003"])
    undo_last(op)
    cuts.move(op, ["c001"], 5)
    assert op.history.redo == () and len(op.history.undo) == 1
    for _ in range(history.MAX_STEPS):
        cuts.move(op, [ids(op)[0]], 5)
    assert len(op.history.undo) == history.MAX_STEPS


def test_a_step_named_late_or_twice_undoes_nothing_else(op: pj.OpenProject) -> None:
    cuts.move(op, ["c001"], 5)
    first = op.history.undo[-1].id
    cuts.delete(op, ["c003"])
    second = op.history.undo[-1].id
    refused(op, lambda o: undo.undo(o, first), "not the last change")
    undo.undo(op, second)
    refused(op, lambda o: undo.undo(o, second), "not the last change")
    redo_last(op)
    refused(op, lambda o: undo.undo(o, second), "not the last change")  # done again, it is a new step
    refused(op, lambda o: undo.redo(o, second), "not the last change")


def test_an_undo_that_cannot_be_saved_changes_nothing(
    op: pj.OpenProject, monkeypatch: pytest.MonkeyPatch
) -> None:
    cuts.delete(op, ["c003"])
    project, steps = op.project, op.history

    def full(*_: object) -> str:
        raise ProjectWriteError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr(store, "save", full)
        with pytest.raises(ProjectWriteError):
            undo_last(op)
        with pytest.raises(ProjectWriteError):
            cuts.delete(op, ["c001"])
    assert (op.project, op.history) == (project, steps)
    undo_last(op)


def test_taking_back_an_import_is_no_step(op: pj.OpenProject, tmp_path: Path) -> None:
    cuts.delete(op, ["c003"])
    steps = op.history
    new = cuts.import_files(op, [png(tmp_path / "new.png")]).cuts[0].id
    cuts.undo_import(op, [new], restore_blank=False)
    assert op.history == steps


# ------------------------------------------------------------------ changes in between


def test_what_changed_elsewhere_stays(op: pj.OpenProject) -> None:
    before = op.project
    cuts.delete(op, ["c003"])
    gaps.set_prompt(op, "c001", "c002", "typed meanwhile")
    gaps.set_prompt(op, "c002", "c004", "for the new pair")
    timeline_ops.edit_item(op, 0, "c001", {"durationFrames": 99})
    undo_last(op)
    now = op.project
    texts = {(g.after, g.before): g.prompt.text for g in now.gaps}
    assert texts[("c001", "c002")] == "typed meanwhile"
    assert texts[("c002", "c004")] == "for the new pair"
    assert ("c002", "c004") not in [(g.after, g.before) for g in now.active_gaps()]
    assert now.timeline[0].duration_frames == 99
    assert [t.ref for t in now.timeline] == [t.ref for t in before.timeline]
    assert now.cuts == before.cuts and now.keys == before.keys and now.pages == before.pages
    for gap in before.gaps[1:]:
        assert gap in now.gaps
    redo_last(op)  # those changes do not touch the cut that goes again
    assert ids(op) == ["c001", "c002", "c004", "c005"]
    assert gaps.find_gap(op.project, "c002", "c004") is not None


def test_undo_is_refused_while_cuts_were_added_and_works_once_they_are_gone(
    op: pj.OpenProject, tmp_path: Path
) -> None:
    before = op.project
    cuts.delete(op, ["c003"])
    new = cuts.import_files(op, [png(tmp_path / "new.png")]).cuts[0].id
    assert undo.undo_blocked(op) is not None
    refused(op, undo_last, "added or removed")
    cuts.undo_import(op, [new], restore_blank=False)
    assert undo.undo_blocked(op) is None
    undo_last(op)
    same(op, before)


def test_undo_is_refused_after_the_timeline_was_rebuilt(op: pj.OpenProject) -> None:
    cuts.delete(op, ["c003"])
    op.replace(op.project.model_copy(update={"timeline": op.project.timeline[1:]}))
    refused(op, undo_last, "timeline")


def test_undo_of_a_cut_that_was_not_on_the_timeline_does_not_mind_a_new_timeline(
    op: pj.OpenProject,
) -> None:
    op.replace(op.project.model_copy(update={"timeline": []}))
    cuts.delete(op, ["c003"])
    timeline_ops.build_timeline(op)
    built = op.project.timeline
    undo_last(op)
    assert ids(op) == ["c001", "c002", "c003", "c004", "c005"]
    assert op.project.timeline == built and timeline_ops.out_of_date(op)


def test_undo_is_refused_when_the_page_split_of_the_cut_changed(op: pj.OpenProject) -> None:
    cuts.delete(op, ["c003"])
    page = op.project.pages[0]
    moved = page.splits[1].model_copy(update={"polygon": [[1.0, 1.0], [5.0, 0.0], [5.0, 5.0]]})
    changed = page.model_copy(update={"splits": [page.splits[0], moved]})
    op.replace(op.project.model_copy(update={"pages": [changed]}))
    refused(op, undo_last, "splits of a page")


@pytest.mark.parametrize("change", ["prompt", "steps", "timeline"])
def test_redo_is_refused_once_the_returned_cut_has_newer_work(op: pj.OpenProject, change: str) -> None:
    cuts.delete(op, ["c003"])
    undo_last(op)
    gaps.set_gap_class(op, "c003", "c004", "cut", by="prompt.x@1")  # the app's own work does not count
    assert undo.redo_blocked(op) is None
    if change == "prompt":
        gaps.set_prompt(op, "c002", "c003", "newer")
    elif change == "steps":
        preprocess_ops.set_steps(op, "c003", [])
    else:
        timeline_ops.edit_item(op, 3, "c003", {"durationFrames": 50})
    refused(op, redo_last, "changed since")


def test_a_new_key_does_not_take_the_id_of_a_removed_one(op: pj.OpenProject) -> None:
    before = op.project
    cuts.delete(op, ["c003"])
    target = op.resolve("gaps/x/new.png")
    target.parent.mkdir(parents=True)
    target.write_bytes(b"x")
    run = pj.Run(plugin="generate.x@1", outputs=["gaps/x/new.png"])
    gaps.record_run(op, "c001", "c002", run)
    gaps.set_chosen(op, "c001", "c002", ["gaps/x/new.png"])
    gaps.accept_key(op, "c001", "c002", "gaps/x/new.png")
    assert [k.id for k in op.project.keys] == ["k0002"]
    undo_last(op)
    assert {k.id for k in op.project.keys} == {"k0001", "k0002"}
    assert before.gaps[1] in op.project.gaps


# ------------------------------------------------------------------ builds and the save check (#127)


@pytest.fixture
def keyed(tmp_path: Path) -> pj.OpenProject:
    """Five cuts; c002 -> c003 has a key inside a key, both too early for the images before them."""
    op = pj.create(tmp_path / "keyed")
    cuts.import_files(op, [png(tmp_path / f"k{i}.png", (i, 9, 9)) for i in range(5)])
    images = [f"gaps/x/{i}.png" for i in range(7)]
    op.resolve("gaps/x").mkdir(parents=True)
    for rel in images:
        png(op.resolve(rel))
    a, b, c, d, e, outer, inner = images
    gaps.set_chosen(op, "c002", "c003", [a, outer])
    timeline_ops.build_timeline(op)
    gaps.accept_key(op, "c002", "c003", outer, time_frames=3)
    gaps.set_chosen(op, "c002", "k0001", [b, inner])
    gaps.accept_key(op, "c002", "k0001", inner, time_frames=1)
    gaps.set_chosen(op, "k0002", "k0001", [c, d, e])
    return op


def key_times(op: pj.OpenProject) -> dict[str, int]:
    return {key.id: key.time_frames for key in op.project.keys}


EARLY, PLACED = {"k0001": 3, "k0002": 1}, {"k0001": 6, "k0002": 2}


def test_an_undo_leaves_the_keys_that_a_build_moved_in_another_gap(keyed: pj.OpenProject) -> None:
    op = keyed
    op.replace(op.project.model_copy(update={"timeline": []}))
    cuts.delete(op, ["c005"])
    assert key_times(op) == EARLY
    timeline_ops.build_timeline(op)
    assert key_times(op) == PLACED
    timeline = op.project.timeline
    undo_last(op)
    assert ids(op)[-1] == "c005" and key_times(op) == PLACED and op.project.timeline == timeline
    same(op, op.project)
    redo_last(op)
    assert key_times(op) == PLACED


def test_an_undo_is_refused_when_the_build_that_moved_keys_showed_other_images(keyed: pj.OpenProject) -> None:
    op = keyed
    cuts.delete(op, ["c005"])
    timeline_ops.build_timeline(op)
    assert key_times(op) == PLACED
    refused(op, undo_last, "the timeline was rebuilt or has other items since")


def test_removed_keys_come_back_as_they_were(keyed: pj.OpenProject) -> None:
    op = keyed
    before = op.project
    cuts.delete(op, ["c003"])
    timeline_ops.build_timeline(op)
    undo_last(op)
    same(op, before)


def test_redo_sees_a_key_time_saved_without_a_timeline(keyed: pj.OpenProject) -> None:
    op = keyed
    op.replace(op.project.model_copy(update={"timeline": []}))
    cuts.delete(op, ["c003"])
    undo_last(op)
    gaps.set_key_time(op, "k0001", 5)  # a build would move 3 and 5 to the same place
    refused(op, redo_last, "changed since")


def test_a_build_that_moves_returned_keys_does_not_stand_in_the_way_of_redo(keyed: pj.OpenProject) -> None:
    op = keyed
    cuts.delete(op, ["c003"])
    undo_last(op)
    timeline_ops.build_timeline(op)
    assert key_times(op) == PLACED
    redo_last(op)
    assert ids(op) == ["c001", "c002", "c004", "c005"] and op.project.keys == []
    undo_last(op)
    assert key_times(op) == PLACED  # the newest offsets come back
    gaps.set_key_time(op, "k0001", 9)
    refused(op, redo_last, "changed since")


def test_a_build_does_not_hide_a_change_the_user_made_before_it(keyed: pj.OpenProject) -> None:
    op = keyed
    op.replace(op.project.model_copy(update={"timeline": []}))
    cuts.delete(op, ["c003"])
    undo_last(op)
    gaps.set_key_time(op, "k0001", 5)
    timeline_ops.build_timeline(op)
    assert key_times(op) == PLACED
    refused(op, redo_last, "changed since")


def test_a_build_that_also_drops_an_edit_stands_in_the_way_of_redo(keyed: pj.OpenProject) -> None:
    op = keyed
    at = next(i for i, item in enumerate(op.project.timeline) if item.ref == "gaps/x/5.png")
    timeline_ops.edit_item(op, at, "gaps/x/5.png", {"durationFrames": 40})
    cuts.delete(op, ["c003"])
    undo_last(op)
    timeline_ops.build_timeline(op)
    assert key_times(op) == PLACED
    assert not any(item.edited for item in op.project.timeline)
    refused(op, redo_last, "a rebuild of the timeline")


def test_a_build_that_cannot_be_saved_leaves_the_steps(
    keyed: pj.OpenProject, monkeypatch: pytest.MonkeyPatch
) -> None:
    op = keyed
    cuts.delete(op, ["c003"])
    undo_last(op)
    steps = op.history

    def full(*_: object) -> str:
        raise ProjectWriteError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr(store, "save", full)
        with pytest.raises(ProjectWriteError):
            timeline_ops.build_timeline(op)
    assert op.history == steps
    redo_last(op)


def test_a_named_key_cannot_take_the_id_of_a_removed_one(keyed: pj.OpenProject) -> None:
    op = keyed
    before = op.project
    cuts.delete(op, ["c003"])
    gaps.set_chosen(op, "c001", "c002", ["gaps/x/0.png"])
    with pytest.raises(gaps.GapError, match="duplicate key id"):
        gaps.accept_key(op, "c001", "c002", "gaps/x/0.png", key_id="k0001")
    gaps.set_chosen(op, "c001", "c002", [])
    undo_last(op)
    assert op.project.keys == before.keys


@pytest.mark.parametrize("act", ["undo", "redo"])
def test_a_step_that_the_save_check_refuses_changes_nothing_and_stays_usable(
    keyed: pj.OpenProject, monkeypatch: pytest.MonkeyPatch, act: str
) -> None:
    op = keyed
    states = [op.project]
    cuts.delete(op, ["c003"])
    states.append(op.project)
    if act == "redo":
        undo_last(op)
        states.reverse()
    now, wanted = states[1], states[0]
    step, steps, revision, writes = (
        (undo_last if act == "undo" else redo_last),
        op.history,
        op.revision,
        op.prompt_writes,
    )

    def refuse(*_: object) -> None:
        raise pj.UnopenableProjectError("no")

    with monkeypatch.context() as patched:
        patched.setattr(store, "_check_opens", refuse)
        with pytest.raises(pj.UnopenableProjectError):
            step(op)
    same(op, now)
    assert (op.history, op.revision, op.prompt_writes) == (steps, revision, writes)
    assert op.changed_on_disk() is None
    step(op)
    same(op, wanted)


# ------------------------------------------------------------------ over HTTP


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    config = ApiConfig(token="t", allowed_origins=[], allowed_hosts=["testserver"])
    with TestClient(create_app(config), headers=AUTH) as client:
        call(client, "POST", "/project/create", folder=str(tmp_path / "proj"))
        files = [str(png(tmp_path / f"i{i}.png", color=(i * 50, 0, 90))) for i in range(4)]
        call(client, "POST", "/cuts/import", files=files)
        yield client


def send(client: TestClient, method: str, path: str, **body: Any) -> Any:
    """A request for the project that is open now."""
    opening = client.get("/project").headers["X-Project-Opening"]
    return client.request(method, path, json=body or None, headers={"X-Project-Opening": opening})


def call(client: TestClient, method: str, path: str, **body: Any) -> Any:
    """The JSON answer of a request that is accepted."""
    r = send(client, method, path, **body)
    assert r.status_code == 200, f"{method} {path}: {r.status_code} {r.text}"
    return r.json()


def rejected(client: TestClient, path: str, error: str, **body: Any) -> str:
    """The message of a 409 `error` that changed nothing."""
    before = call(client, "GET", "/project")
    r = send(client, "POST", path, **body)
    assert r.status_code == 409, r.text
    assert r.json()["error"]["type"] == error
    assert call(client, "GET", "/project") == before
    return str(r.json()["error"]["message"])


def generate(client: TestClient, after: str, before: str) -> Any:
    source = {c["id"]: c["src"] for c in call(client, "GET", "/project")["project"]["cuts"]}
    return call(
        client,
        "POST",
        "/jobs",
        pluginId="generate.fake-blend",
        input={"cut_a": source[after], "cut_b": source[before]},
        gap=[after, before],
    )


def finished(client: TestClient, job_id: str) -> Any:
    deadline = time.monotonic() + 30
    while (job := call(client, "GET", f"/jobs/{job_id}"))["state"] not in ("succeeded", "failed"):
        assert time.monotonic() < deadline, job
        time.sleep(0.01)
    assert job["state"] == "succeeded", job
    return job


def test_api_undo_and_redo_answer_the_project_and_name_the_next_steps(client: TestClient) -> None:
    start = call(client, "GET", "/project")
    assert start["undo"] is None and start["redo"] is None
    removed = call(client, "POST", "/cuts/delete", ids=["c002", "c003"])
    step = removed["undo"]
    assert {k: step[k] for k in ("kind", "cuts", "blocked")} == {
        "kind": "remove",
        "cuts": ["c002", "c003"],
        "blocked": None,
    }
    back = call(client, "POST", "/cuts/undo", step=step["step"])
    assert back["project"] == start["project"] and back["undo"] is None
    assert back["redo"]["kind"] == "remove" and back["redo"]["cuts"] == ["c002", "c003"]
    again = call(client, "POST", "/cuts/redo", step=back["redo"]["step"])
    assert again["project"] == removed["project"] and again["redo"] is None
    moved = call(client, "POST", "/cuts/move", ids=["c004"], index=0)
    assert moved["undo"]["kind"] == "order" and moved["undo"]["cuts"] == []
    assert call(client, "GET", "/project")["revision"] == start["revision"] + 4
    rejected(client, "/cuts/undo", "UndoConflictError", step=step["step"])


def test_api_a_blocked_step_says_why(client: TestClient, tmp_path: Path) -> None:
    step = call(client, "POST", "/cuts/delete", ids=["c002"])["undo"]["step"]
    call(client, "POST", "/cuts/duplicate", ids=["c001"])
    view = call(client, "GET", "/project")
    message = rejected(client, "/cuts/undo", "UndoConflictError", step=step)
    assert view["undo"]["step"] == step and view["undo"]["blocked"] == message


def test_api_the_opening_must_match_and_steps_end_with_it(client: TestClient) -> None:
    view = call(client, "POST", "/cuts/delete", ids=["c002"])
    r = client.post("/cuts/undo", json={"step": view["undo"]["step"]}, headers={"X-Project-Opening": "other"})
    assert r.status_code == 409 and r.json()["error"]["type"] == "ProjectChangedError"
    reopened = call(client, "POST", "/project/open", folder=view["folder"])
    assert reopened["undo"] is None and reopened["redo"] is None
    rejected(client, "/cuts/undo", "UndoConflictError", step=view["undo"]["step"])
    assert "undo" not in (Path(view["folder"]) / "project.json").read_text(encoding="utf-8")


def test_api_save_as_keeps_the_steps(client: TestClient, tmp_path: Path) -> None:
    call(client, "POST", "/project/untitled")
    files = [str(png(tmp_path / f"u{i}.png", color=(0, i * 50, 90))) for i in range(3)]
    before = call(client, "POST", "/cuts/import", files=files)["project"]
    call(client, "POST", "/cuts/move", ids=["c003"], index=0)
    call(client, "POST", "/cuts/delete", ids=["c001"])
    saved = call(client, "POST", "/project/save-as", folder=before["folder"], target=str(tmp_path / "saved"))
    assert saved["undo"]["cuts"] == ["c001"]
    one = call(client, "POST", "/cuts/undo", step=saved["undo"]["step"])
    two = call(client, "POST", "/cuts/undo", step=one["undo"]["step"])
    assert two["project"] == before["project"] and two["folder"] == str(tmp_path / "saved")


def test_api_an_untitled_project_whose_cuts_are_all_removed_still_has_content(
    client: TestClient, tmp_path: Path
) -> None:
    call(client, "POST", "/project/untitled")
    call(client, "POST", "/cuts/import", files=[str(png(tmp_path / "u.png"))])
    removed = call(client, "POST", "/cuts/delete", ids=["c001"])
    assert removed["hasContent"] is True
    r = send(client, "POST", "/project/close")  # not confirmed: the removal can still be undone
    assert r.status_code == 409 and r.json()["error"]["type"] == "DiscardNotConfirmedError"
    assert call(client, "POST", "/cuts/undo", step=removed["undo"]["step"])["project"]["cuts"]


def test_api_a_removal_names_the_job_in_the_way(client: TestClient) -> None:
    call(client, "POST", "/jobs/pause")
    first = generate(client, "c001", "c002")
    message = rejected(client, "/cuts/delete", "CutJobError", ids=["c002"])
    assert "“gap c001→c002”" in message and "generate" in message and "cancel" in message
    second = generate(client, "c002", "c003")
    assert "1 more" in rejected(client, "/cuts/delete", "CutJobError", ids=["c002"])
    call(client, "POST", "/cuts/delete", ids=["c004"])  # no gap of these jobs goes
    for job in (first, second):
        call(client, "POST", f"/jobs/{job['id']}/cancel")
    view = call(client, "POST", "/cuts/delete", ids=["c002"])

    # Redo is a removal too.
    back = call(client, "POST", "/cuts/undo", step=view["undo"]["step"])
    job = generate(client, "c001", "c002")
    rejected(client, "/cuts/redo", "CutJobError", step=back["redo"]["step"])
    call(client, "POST", f"/jobs/{job['id']}/cancel")
    call(client, "POST", "/cuts/redo", step=back["redo"]["step"])


def test_api_the_result_of_a_job_reaches_its_gap_after_an_undo(client: TestClient) -> None:
    removed = call(client, "POST", "/cuts/delete", ids=["c002"])
    call(client, "POST", "/jobs/pause")
    job = generate(client, "c001", "c003")
    call(client, "POST", "/cuts/undo", step=removed["undo"]["step"])
    call(client, "POST", "/jobs/resume")
    outputs = finished(client, job["id"])["outputs"]
    found = [g for g in call(client, "GET", "/project")["project"]["gaps"] if g["before"] == "c003"]
    assert [r["outputs"] for g in found for r in g["runs"]] == [outputs]


def test_api_cleanup_keeps_the_images_an_undo_brings_back(client: TestClient) -> None:
    outputs = finished(client, generate(client, "c001", "c002")["id"])["outputs"]
    call(client, "PUT", "/gaps/c001/c002/chosen", chosen=outputs[:1])
    before = call(client, "GET", "/project")
    removed = call(client, "POST", "/cuts/delete", ids=["c002"])
    preview = call(client, "POST", "/project/cleanup/preview", projectFolder=before["folder"])
    assert preview["count"] == 0, preview
    back = call(client, "POST", "/cuts/undo", step=removed["undo"]["step"])
    assert back["project"] == before["project"]
    assert all((Path(before["folder"]) / rel).is_file() for rel in outputs)
