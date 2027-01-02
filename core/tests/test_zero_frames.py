"""No operation saves an image of 0 frames, or any project that the core refuses to open (#127)."""

from __future__ import annotations

import contextlib
import json
import random
from collections import Counter
from collections.abc import Callable, Iterator
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from komadirector import project as pj
from komadirector.api import ApiConfig, create_app
from komadirector.project import cuts, gaps, pages, repair, store, timing, undo
from komadirector.project.model import Gap, Key, ProjectSettings, Run
from komadirector.project.timeline import (
    DroppedEdit,
    build_timeline,
    edit_item,
    out_of_date,
    set_gap_duration,
)

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
IMAGES = [f"gaps/x/{i}.png" for i in range(8)]


def png(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (20, 20), (90, 90, 90)).save(path, "PNG")
    return path


def make_project(tmp_path: Path, *, fps: int = 30, count: int = 3) -> pj.OpenProject:
    op = pj.create(tmp_path / "proj", ProjectSettings(fps=fps))
    cuts.import_files(op, [png(tmp_path / f"src/{i}.png") for i in range(count)])
    for rel in IMAGES:
        png(op.resolve(rel))
    return op


def durations(op: pj.OpenProject) -> list[tuple[str, int]]:
    return [(item.ref, item.duration_frames) for item in op.project.timeline]


def key_times(op: pj.OpenProject) -> dict[str, int]:
    return {key.id: key.time_frames for key in op.project.keys}


def key_places(op: pj.OpenProject) -> dict[str, int]:
    """Frames from the start of its root gap to each key of an active gap, by the saved offsets."""
    keys = {key.id: key for key in op.project.keys}
    places: dict[str, int] = {}

    def walk(gap: Gap, start: int) -> None:
        split = gap.split_children()
        if split is None:
            return
        left, right = split
        key = keys[left.before]
        places[key.id] = start + key.time_frames
        walk(left, start)
        walk(right, start + key.time_frames)

    for gap in op.project.active_gaps():
        walk(gap, 0)
    return places


def check_keys_match_timeline(op: pj.OpenProject) -> None:
    """Every key with an offset starts where the saved timeline shows its image."""
    keys = {key.id: key for key in op.project.keys}
    places = key_places(op)
    for root in op.project.active_gaps():
        if root.transition is not None or not timing.gap_has_timed_keys(root, keys):
            continue
        bounds = timing.root_gap_slice(op.project, root.after, root.before)
        assert bounds is not None
        items = op.project.timeline[bounds[0] : bounds[1]]
        origin = items[0].time_frames
        inside = {g.before for g in pj.Project._walk_gaps([root])} & set(keys)
        for key_id in inside:
            starts = {item.time_frames - origin for item in items if item.ref == keys[key_id].source}
            assert places[key_id] in starts, (key_id, places[key_id], durations(op))


def reopened(op: pj.OpenProject) -> pj.OpenProject:
    again = pj.open_project(op.folder)
    assert again.project == op.project
    assert all(item.duration_frames >= 1 for item in again.project.timeline)
    return again


def kept_images(op: pj.OpenProject) -> set[str]:
    """Images a build must show: chosen ones and keys of the active gaps that play their stills."""
    sources = {key.id: key.source for key in op.project.keys}
    return {
        ref
        for root in op.project.active_gaps()
        if root.transition is None and root.clip is None
        for gap in pj.Project._walk_gaps([root])
        for ref in [*gap.chosen, *([sources[gap.after]] if gap.after in sources else [])]
    }


# ------------------------------------------------------------------ the build


def test_key_before_which_too_few_frames_are_left_moves_later(tmp_path: Path) -> None:
    op = make_project(tmp_path)
    a, b, c = IMAGES[:3]
    gaps.set_chosen(op, "c001", "c002", [a, b, c])
    build_timeline(op)
    gaps.accept_key(op, "c001", "c002", c, time_frames=1)
    build_timeline(op)
    # The gap keeps its 45 frames: the key only takes the smallest offset that leaves each image a frame.
    assert durations(op)[1:4] == [(a, 1), (b, 1), (c, 43)]
    assert key_times(op) == {"k0001": 2}
    check_keys_match_timeline(op)
    reopened(op)
    assert not build_timeline(op).changed


def test_gap_gets_longer_when_the_moved_key_leaves_too_little_after_it(tmp_path: Path) -> None:
    op = make_project(tmp_path, fps=2)  # one frame for each image
    gaps.set_chosen(op, "c001", "c002", IMAGES[:5])
    build_timeline(op)
    gaps.accept_key(op, "c001", "c002", IMAGES[2], time_frames=4)
    gaps.set_chosen(op, "c001", "k0001", IMAGES[5:8])
    build_timeline(op)
    assert key_times(op) == {"k0001": 5}
    shown = dict(durations(op)[1:-2])
    assert set(shown) == set(IMAGES)
    assert all(frames == 1 for frames in shown.values())
    check_keys_match_timeline(op)
    reopened(op)


def test_two_nested_keys_both_move_in_one_build(tmp_path: Path) -> None:
    op = make_project(tmp_path)
    a, b, c, d, e, outer, inner = IMAGES[:7]
    gaps.set_chosen(op, "c001", "c002", [a, outer])
    build_timeline(op)
    gaps.accept_key(op, "c001", "c002", outer, time_frames=3)
    gaps.set_chosen(op, "c001", "k0001", [b, inner])
    gaps.accept_key(op, "c001", "k0001", inner, time_frames=1)
    gaps.set_chosen(op, "k0002", "k0001", [c, d, e])
    build_timeline(op)
    # Two images before the inner key, then the key and three images before the outer one.
    assert key_times(op) == {"k0001": 6, "k0002": 2}
    assert [ref for ref, _ in durations(op)[1:8]] == [a, b, inner, c, d, e, outer]
    check_keys_match_timeline(op)
    reopened(op)


def test_two_keys_side_by_side_both_move(tmp_path: Path) -> None:
    op = make_project(tmp_path)
    a, b, c, d, e, first, second = IMAGES[:7]
    gaps.set_chosen(op, "c001", "c002", [a, b, first])
    build_timeline(op)
    gaps.accept_key(op, "c001", "c002", first, time_frames=1)
    gaps.set_chosen(op, "k0001", "c002", [c, d, e, second])
    gaps.accept_key(op, "k0001", "c002", second, time_frames=2)
    build_timeline(op)
    assert key_times(op) == {"k0001": 2, "k0002": 4}
    check_keys_match_timeline(op)
    reopened(op)


def test_key_without_an_offset_keeps_the_images_around_it(tmp_path: Path) -> None:
    op = make_project(tmp_path)
    a, b, first, second = IMAGES[:4]
    gaps.set_chosen(op, "c001", "c002", [first])
    gaps.accept_key(op, "c001", "c002", first)  # no timeline yet, so it has no offset
    assert key_times(op) == {"k0001": 0}
    gaps.set_chosen(op, "c001", "k0001", [a])
    gaps.set_chosen(op, "k0001", "c002", [b, second])
    gaps.accept_key(op, "k0001", "c002", second, time_frames=5)
    build_timeline(op)
    assert [ref for ref, _ in durations(op)[1:-2]] == [a, first, b, second]
    assert key_times(op) == {"k0001": 15, "k0002": 5}
    check_keys_match_timeline(op)
    reopened(op)


# ------------------------------------------------------------------ every operation


Step = Callable[[pj.OpenProject, random.Random], Any]


def _pairs(op: pj.OpenProject) -> list[tuple[str, str]]:
    ids = [cut.id for cut in op.project.cuts]
    roots = list(pairwise(ids))
    return [*roots, *((g.after, g.before) for g in op.project.all_gaps())]


def _choose(op: pj.OpenProject, rng: random.Random) -> None:
    gaps.set_chosen(op, *rng.choice(_pairs(op)), rng.sample(IMAGES, rng.randint(0, 5)))


def _accept(op: pj.OpenProject, rng: random.Random) -> None:
    open_gaps = [g for g in op.project.all_gaps() if g.chosen and not g.children]
    if open_gaps:
        gap = rng.choice(open_gaps)
        time = rng.choice([None, 1, 2, 3, rng.randint(1, 40)])
        gaps.accept_key(op, gap.after, gap.before, rng.choice(gap.chosen), time_frames=time)


def _move_key(op: pj.OpenProject, rng: random.Random) -> None:
    if op.project.keys:
        gaps.set_key_time(op, rng.choice(op.project.keys).id, rng.choice([1, 2, rng.randint(1, 60)]))


def _edit(op: pj.OpenProject, rng: random.Random) -> None:
    if op.project.timeline:
        index = rng.randrange(len(op.project.timeline))
        ref = op.project.timeline[index].ref
        if rng.random() < 0.3:
            edit_item(op, index, ref, {}, ["durationFrames"])
        else:
            frames = rng.choice([1, 2, rng.randint(1, 50)])
            edit_item(op, index, ref, {"durationFrames": frames})
            item = op.project.timeline[index]
            assert item.duration_frames == frames and "durationFrames" in item.edited


def _gap_length(op: pj.OpenProject, rng: random.Random) -> None:
    pair, frames = rng.choice(_pairs(op)), rng.choice([1, 2, 3, rng.randint(1, 80)])
    if set_gap_duration(op, *pair, frames):
        bounds = timing.root_gap_slice(op.project, *pair)
        assert bounds is not None
        items = op.project.timeline[slice(*bounds)]
        assert sum(item.duration_frames for item in items) == frames
        assert "durationFrames" in items[-1].edited


def _transition(op: pj.OpenProject, rng: random.Random) -> None:
    gaps.set_transition(op, *rng.choice(_pairs(op)), rng.choice([None, "fade", "cut"]))


def _clip(op: pj.OpenProject, rng: random.Random) -> None:
    pair = rng.choice(_pairs(op))
    path = "runs/m/clip.webp"
    png(op.resolve(path))
    gap = gaps.find_gap(op.project, *pair)
    if gap is None or not gap.runs:
        gaps.record_run(op, *pair, Run(plugin="motion.fake@1", outputs=[path]))
    else:
        gaps.set_clip(op, *pair, path if gap.clip is None else None)


def _discard(op: pj.OpenProject, rng: random.Random) -> None:
    gaps.discard_candidate(op, *rng.choice(_pairs(op)), rng.choice(IMAGES))


def _split_page(op: pj.OpenProject, rng: random.Random) -> None:
    count = rng.randint(1, 3)
    edges = [20 * i / count for i in range(count + 1)]
    strips = [[[0, top], [20, top], [20, end], [0, end]] for top, end in pairwise(edges)]
    pages.apply_splits(op, op.project.pages[0].id, strips)


def _fps(op: pj.OpenProject, rng: random.Random) -> None:
    """No route changes the fps of a project with a timeline; a file made elsewhere may have any."""
    settings = op.project.settings.model_copy(update={"fps": rng.choice([1, 2, 24, 60])})
    op.replace(op.project.model_copy(update={"settings": settings}))


def _undo(op: pj.OpenProject, rng: random.Random) -> None:
    if op.history.undo:
        undo.undo(op, op.history.undo[-1].id)


def _redo(op: pj.OpenProject, rng: random.Random) -> None:
    if op.history.redo:
        undo.redo(op, op.history.redo[-1].id)


def _remove_and_undo(op: pj.OpenProject, rng: random.Random) -> None:
    """With nothing in between, an undo gives the same project and a redo the same removal."""
    if not _many(op):
        return
    ids = [cut.id for cut in op.project.cuts]
    before = op.project
    cuts.delete(op, rng.sample(ids, rng.randint(1, len(ids) - 3)))
    after = op.project
    _undo(op, rng)
    assert op.project == before
    _redo(op, rng)
    assert op.project == after
    _undo(op, rng)


def _nest_and_move_untimed(op: pj.OpenProject, rng: random.Random) -> None:
    """Two nested keys without offsets, then move one of them, before or after the first build (#152)."""
    active_pairs = list(pairwise(c.id for c in op.project.cuts))
    candidates = [
        pair
        for pair in active_pairs
        if timing.root_gap_span(op.project, *pair) is None
        and (
            (g := gaps.find_gap(op.project, *pair)) is None
            or (not g.children and g.transition is None and g.clip is None)
        )
    ]
    if not candidates:
        return
    used = {k.source for k in op.project.keys}
    free = [img for img in IMAGES if img not in used]
    if len(free) < 2:
        return
    pair = rng.choice(candidates)
    outer_img, inner_img = rng.sample(free, 2)
    gaps.set_chosen(op, *pair, [outer_img])
    gaps.accept_key(op, *pair, outer_img)
    outer_id = op.project.keys[-1].id
    child_pair = (pair[0], outer_id) if rng.random() < 0.5 else (outer_id, pair[1])
    gaps.set_chosen(op, *child_pair, [inner_img])
    gaps.accept_key(op, *child_pair, inner_img)
    if rng.random() < 0.5:
        gaps.set_key_time(op, outer_id, rng.choice([2, 5, 10]))
        return
    build_timeline(op)  # the offsets stay unset, but now the gap has a known length
    moved = rng.choice([outer_id, op.project.keys[-1].id])
    with contextlib.suppress(pj.ProjectError):  # the move may not fit in that length
        gaps.set_key_time(op, moved, rng.choice([1, 5, 10, 20]))


STEPS: list[tuple[int, Step]] = [
    (6, _choose),
    (6, _accept),
    (4, _move_key),
    (6, lambda op, rng: build_timeline(op)),
    (4, _edit),
    (2, _gap_length),
    (1, _transition),
    (1, _clip),
    (2, _discard),
    (1, _fps),
    (1, _split_page),
    (1, lambda op, rng: cuts.move(op, [rng.choice(op.project.cuts).id], rng.randint(0, 2))),
    (1, lambda op, rng: cuts.duplicate(op, [rng.choice(op.project.cuts).id])),
    (1, lambda op, rng: cuts.delete(op, [rng.choice(op.project.cuts).id]) if _many(op) else None),
    (3, _undo),
    (2, _redo),
    (1, _remove_and_undo),
    (2, _nest_and_move_untimed),
]


def _many(op: pj.OpenProject) -> bool:
    return len(op.project.cuts) > 3


def _shown(op: pj.OpenProject) -> list[Any]:
    """What `out_of_date` speaks of: items, transitions, places of keys and lengths of gaps with keys."""
    keys = {key.id: key for key in op.project.keys}
    shown: list[Any] = [(item.ref, item.transition) for item in op.project.timeline]
    for root in op.project.active_gaps():
        bounds = timing.root_gap_slice(op.project, root.after, root.before)
        if bounds is None or bounds[0] == bounds[1] or not timing.gap_has_timed_keys(root, keys):
            continue
        items = op.project.timeline[bounds[0] : bounds[1]]
        # By place in the key tree: the image of a key can also be a chosen one of the same gap.
        layout = timing.layout_timed_gap(root, root.after, sum(item.duration_frames for item in items), keys)
        specs = list(layout)
        if [spec.ref for spec in specs] == [item.ref for item in items]:
            pairs = zip(specs, items, strict=True)
            shown.append([item.time_frames - items[0].time_frames for spec, item in pairs if spec.key_id])
            shown.append(sum(item.duration_frames for item in items))
    return [*shown, key_times(op)]


def _check_nothing_lost(
    before: pj.Project, after: pj.Project, dropped: list[DroppedEdit], *, same_fps: bool
) -> None:
    """Every length the author set before a build is still there after it, or named, and nothing else is.

    After a change of the fps, automatic lengths look like those an earlier version let the author set.
    """
    named = Counter(edit.ref for edit in dropped if "durationFrames" in edit.edited)
    set_before = Counter(
        (item.ref, item.duration_frames) for item in before.timeline if "durationFrames" in item.edited
    )
    still = Counter(
        (item.ref, item.duration_frames) for item in after.timeline if "durationFrames" in item.edited
    )
    lost = Counter(ref for ref, _ in (set_before - still).elements())
    assert lost == named if same_fps else lost <= named, (before.timeline, after.timeline, dropped)
    keys = {key.id: key for key in after.keys}
    for root in after.active_gaps():
        old = timing.root_gap_slice(after, root.after, root.before, before.timeline)
        new = timing.root_gap_slice(after, root.after, root.before)
        if old is None or new is None or old[0] == old[1] or not timing.gap_has_timed_keys(root, keys):
            continue
        last, now = before.timeline[old[1] - 1], after.timeline[slice(*new)]
        frames = sum(item.duration_frames for item in before.timeline[slice(*old)])
        if now and "durationFrames" in last.edited and frames != sum(item.duration_frames for item in now):
            assert named[last.ref], "the length of a gap with keys was set by its last item"


def _min_before_key(project: pj.Project, key_id: str) -> int | None:
    """Fewest frames needed before ``key_id`` in its parent gap so every image and key fits."""
    located = timing.find_key_parent(project, key_id)
    if located is None:
        return None
    root, parent = located
    keys = {k.id: k for k in project.keys}

    def walk(gap: Gap, extra_before: list[str]) -> int | None:
        split = gap.split_children()
        if split is None:
            return None
        left, right = split
        key = keys.get(left.before)
        if key is None:
            return None
        before_k, _after_k = timing._split_chosen(gap, key)
        before = [*extra_before, *before_k]
        if gap is parent:
            return timing._min_gap_frames(left, keys, check_leaf_items=True, extra_before=before)
        found = walk(left, before)
        return found if found is not None else walk(right, [])

    return walk(root, [])


@pytest.mark.parametrize("seed", range(12))
def test_any_order_of_operations_saves_a_project_that_opens(tmp_path: Path, seed: int) -> None:
    rng = random.Random(seed)
    op = make_project(tmp_path, fps=rng.choice([1, 2, 10, 30]))
    pages.import_page(op, png(tmp_path / "src/page.png"))
    weights, steps = zip(*STEPS, strict=True)
    same_fps = True
    moved_keys: dict[str, int] = {}
    for _ in range(60):
        step = rng.choices(steps, weights)[0]
        before = (op.folder / pj.PROJECT_FILE).read_bytes()
        history = op.history
        marked, shown, project = out_of_date(op), _shown(op), op.project
        result = None
        same_fps = same_fps and step is not _fps
        try:
            result = step(op, rng)
        except pj.UnopenableProjectError:
            raise  # the guard is the last resort: no operation may reach it
        except pj.ProjectError:
            assert (op.folder / pj.PROJECT_FILE).read_bytes() == before
            assert op.history == history
        if step in (_move_key, _nest_and_move_untimed):
            prev_times = {k.id: k.time_frames for k in project.keys}
            for k in op.project.keys:
                if k.time_frames > 0 and prev_times.get(k.id) != k.time_frames:
                    moved_keys[k.id] = k.time_frames
        again = reopened(op)
        again.history = op.history  # a real Open ends the steps; here they go on, to meet every later change
        op = again
        if step is STEPS[3][1]:
            before_keys = {k.id: k for k in project.keys}
            after_keys = {k.id: k for k in op.project.keys}
            for kid, offset in moved_keys.items():
                if kid in before_keys and kid in after_keys and before_keys[kid].time_frames == offset:
                    needed = _min_before_key(project, kid)
                    if needed is not None and needed <= offset:
                        assert after_keys[kid].time_frames == offset, (
                            kid,
                            offset,
                            after_keys[kid].time_frames,
                            needed,
                        )
            moved_keys.clear()
            # A known gap length stays when one frame for each image fits in it (rule 5).
            for root in project.active_gaps():
                if root.transition is not None or root.clip is not None:
                    continue
                old_span = timing.root_gap_span(project, root.after, root.before)
                if old_span is None or not timing.gap_has_timed_keys(root, before_keys):
                    continue
                if timing._min_gap_frames(root, before_keys, check_leaf_items=True) <= old_span:
                    assert timing.root_gap_span(op.project, root.after, root.before) == old_span
            assert kept_images(op) <= {item.ref for item in op.project.timeline}
            check_keys_match_timeline(op)
            assert not out_of_date(op)
            assert not build_timeline(op).changed
            # The mark before the build said whether the build would change what the timeline shows.
            assert marked == (_shown(op) != shown), (project.timeline, op.project.timeline)
            if result is not None:
                _check_nothing_lost(project, op.project, result.dropped, same_fps=same_fps)
                if not marked:
                    for root in op.project.active_gaps():  # the cuts themselves follow the fps
                        bounds = timing.root_gap_slice(op.project, root.after, root.before)
                        assert bounds is not None
                        now, then = (p.timeline[slice(*bounds)] for p in (op.project, project))
                        assert [i.duration_frames for i in now] == [i.duration_frames for i in then]


# ------------------------------------------------------------------ the guard of the save


def test_save_refuses_what_the_loader_refuses_and_keeps_the_last_file(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    op = make_project(tmp_path)
    build_timeline(op)
    good = (op.folder / pj.PROJECT_FILE).read_bytes()
    previous, revision = op.project, op.revision
    bad = previous.timeline[0].model_copy(update={"duration_frames": 0})
    broken = previous.model_copy(update={"timeline": [bad, *previous.timeline[1:]]})
    with caplog.at_level("ERROR"), pytest.raises(pj.UnopenableProjectError) as refused:
        op.replace(broken)
    assert "timeline.0.durationFrames" in str(refused.value)
    assert str(tmp_path) not in str(refused.value)
    assert (op.folder / pj.PROJECT_FILE).read_bytes() == good
    assert (op.project, op.revision) == (previous, revision)
    assert not list(op.folder.glob(".project.*"))
    assert [r.getMessage() for r in caplog.records if not getattr(r, "raw", False)] == [
        "project not saved: it could not be opened again (1 problems, first: greater_than)"
    ]


# ------------------------------------------------------------------ a project saved before the guard


def damaged(op: pj.OpenProject, change: Callable[[dict[str, Any]], None]) -> bytes:
    path = op.folder / pj.PROJECT_FILE
    doc = json.loads(path.read_text(encoding="utf-8"))
    change(doc)
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path.read_bytes()


def _as_the_old_build_saved(key_offsets: dict[str, int], frames: dict[str, int]) -> Callable[[Any], None]:
    def change(doc: dict[str, Any]) -> None:
        for key in doc["keys"]:
            key["timeFrames"] = key_offsets.get(key["id"], key["timeFrames"])
        for item in doc["timeline"]:
            item["durationFrames"] = frames.get(item["ref"], item["durationFrames"])

    return change


@pytest.fixture
def old_project(tmp_path: Path) -> Iterator[pj.OpenProject]:
    """Three images in a gap, the third a key at frame 2, and an edited cut."""
    op = make_project(tmp_path)
    gaps.set_chosen(op, "c001", "c002", IMAGES[:3])
    build_timeline(op)
    gaps.accept_key(op, "c001", "c002", IMAGES[2], time_frames=2)
    gaps.set_prompt(op, "c001", "c002", "a prompt")
    build_timeline(op)
    edit_item(op, 0, "c001", {"durationFrames": 77, "motion": "pan_rtl"})
    yield op


def test_project_saved_with_zero_frames_opens_repaired(
    old_project: pj.OpenProject, caplog: pytest.LogCaptureFixture
) -> None:
    op = old_project
    raw = damaged(op, _as_the_old_build_saved({"k0001": 1}, {IMAGES[1]: 0}))
    with caplog.at_level("WARNING"):
        again = pj.open_project(op.folder)
    assert again.project == op.project  # the image gets its frame and the key the offset that fits
    assert (op.folder / pj.PROJECT_FILE).read_bytes() == raw  # opening changes no file
    assert [p.name for p in op.folder.iterdir() if p.is_file()] == [pj.PROJECT_FILE]
    assert "1 images had 0 frames, 1 keys moved (rule: timeline)" in caplog.text
    again.save()
    assert pj.open_project(op.folder).project == again.project
    assert not build_timeline(again).changed


def test_repair_moves_nested_keys_and_survives_save_and_reopen(tmp_path: Path) -> None:
    op = make_project(tmp_path)
    a, b, c, d, e, outer, inner = IMAGES[:7]
    gaps.set_chosen(op, "c001", "c002", [a, outer])
    build_timeline(op)
    gaps.accept_key(op, "c001", "c002", outer, time_frames=3)
    gaps.set_chosen(op, "c001", "k0001", [b, inner])
    gaps.accept_key(op, "c001", "k0001", inner, time_frames=1)
    gaps.set_chosen(op, "k0002", "k0001", [c, d, e])
    build_timeline(op)
    damaged(op, _as_the_old_build_saved({"k0001": 3, "k0002": 1}, {b: 0, d: 0, e: 0}))
    again = pj.open_project(op.folder)
    assert key_times(again) == {"k0001": 6, "k0002": 2}
    assert durations(again) == durations(op)
    check_keys_match_timeline(again)
    again.save()
    once = pj.open_project(op.folder)
    once.save()
    assert pj.open_project(op.folder).project == once.project == again.project


def test_repair_after_the_cuts_moved_and_the_image_was_removed(old_project: pj.OpenProject) -> None:
    """The same session went on after the build: the gap is inactive, the timeline still shows the image."""
    op = old_project
    gaps.discard_candidate(op, "c001", "c002", IMAGES[1])
    cuts.move(op, ["c003"], 1)
    damaged(op, _as_the_old_build_saved({"k0001": 1}, {IMAGES[1]: 0}))
    again = pj.open_project(op.folder)
    assert dict(durations(again))[IMAGES[1]] == 1
    build_timeline(again)
    reopened(again)


def save_like_the_old_build(patch: pytest.MonkeyPatch) -> None:
    """Build and save as before #127: keys are not moved and a save checks nothing."""
    patch.setattr(timing, "fit_key_times", lambda gap, keys, default_frames, **_kw: dict(keys))
    patch.setattr(store, "_check_opens", lambda doc: None)


def test_repair_keeps_a_key_after_a_nested_one_where_the_timeline_plays_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    op = make_project(tmp_path)
    a, b, c, d, e = IMAGES[:5]
    with monkeypatch.context() as patch:
        save_like_the_old_build(patch)
        gaps.set_chosen(op, "c001", "c002", [a, b, c])
        build_timeline(op)
        gaps.accept_key(op, "c001", "c002", c, time_frames=12)
        gaps.set_chosen(op, "c001", "k0001", [d, e])
        gaps.accept_key(op, "c001", "k0001", e, time_frames=1)
        build_timeline(op)
    assert [frames for _, frames in durations(op)[1:6]] == [1, 0, 0, 11, 15]
    again = pj.open_project(op.folder)
    assert [frames for _, frames in durations(again)[1:6]] == [1, 1, 1, 11, 15]
    # The outer key had room, but two frames came before it: it moves with its image.
    assert key_times(again) == {"k0001": 14, "k0002": 3}
    check_keys_match_timeline(again)
    again.save()
    reopened(again)
    assert not build_timeline(again).changed


def test_repair_keeps_the_offset_of_a_key_that_was_not_built_yet(
    old_project: pj.OpenProject,
) -> None:
    op = old_project
    gaps.set_chosen(op, "k0001", "c002", [IMAGES[3]])
    gaps.accept_key(op, "k0001", "c002", IMAGES[3], time_frames=9)
    damaged(op, _as_the_old_build_saved({"k0001": 1}, {IMAGES[1]: 0}))
    assert key_times(pj.open_project(op.folder)) == {"k0001": 2, "k0002": 9}


def test_repair_leaves_an_untimed_key_whose_image_occurs_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The image of 0 frames is also the source of a key without an offset: the key is not that item."""
    op = make_project(tmp_path)
    a, b, c = IMAGES[:3]
    with monkeypatch.context() as patch:
        save_like_the_old_build(patch)
        gaps.set_chosen(op, "c001", "c002", [a, b, c])
        gaps.accept_key(op, "c001", "c002", c, time_frames=1)
        gaps.set_chosen(op, "k0001", "c002", [b])
        gaps.accept_key(op, "k0001", "c002", b)
        build_timeline(op)
    assert [frames for _, frames in durations(op)[1:4]] == [1, 0, 15]
    again = pj.open_project(op.folder)
    assert key_times(again) == {"k0001": 2, "k0002": 0}
    check_layout(again)
    again.save()
    build_timeline(reopened(again))


def test_repair_uses_the_smallest_offsets_when_the_loader_refuses_the_exact_one(
    old_project: pj.OpenProject, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    op = old_project
    damaged(op, _as_the_old_build_saved({"k0001": 1}, {IMAGES[1]: 0}))
    broken = op.project.keys[0].model_copy(update={"time_frames": -1})
    monkeypatch.setattr(repair, "_follow_timeline", lambda *args: {"k0001": broken})
    with caplog.at_level("WARNING"):
        assert pj.open_project(op.folder).project == op.project
    assert "(rule: smallest offset)" in caplog.text


def check_layout(op: pj.OpenProject) -> None:
    """The first gap plays exactly what its keys' offsets say: the same images, each from the same frame."""
    root = op.project.gaps[0]
    bounds = timing.root_gap_slice(op.project, root.after, root.before)
    assert bounds is not None
    shown = [(item.ref, item.duration_frames) for item in op.project.timeline[bounds[0] : bounds[1]]]
    keys = {key.id: key for key in op.project.keys}
    span = sum(frames for _, frames in shown)
    layout = timing.layout_timed_gap(root, root.after, span, keys)
    assert [(spec.ref, spec.duration_frames) for spec in layout] == shown


@pytest.mark.parametrize("seed", range(12))
def test_any_project_of_the_old_build_is_repaired_so_that_keys_and_timeline_agree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seed: int
) -> None:
    """Few images, so that the same one is often in several gaps; keys with and without an offset."""
    rng = random.Random(seed)
    repaired = 0
    for round_ in range(16):
        op = make_project(tmp_path / str(round_), fps=rng.choice([2, 10, 30]))
        with monkeypatch.context() as patch:
            save_like_the_old_build(patch)
            for _ in range(rng.randint(1, 5)):
                leaves = [(g.after, g.before) for g in op.project.all_gaps() if not g.children]
                pair = rng.choice(leaves) if leaves else ("c001", "c002")
                gaps.set_chosen(op, *pair, rng.sample(IMAGES[:5], rng.randint(1, 4)))
                gap = gaps.find_gap(op.project, *pair)
                assert gap is not None
                with contextlib.suppress(gaps.GapError):  # the image is a key already, or there is no room
                    time = rng.choice([None, 1, 2, rng.randint(1, 20)])
                    gaps.accept_key(op, *pair, rng.choice(gap.chosen), time_frames=time)
                if rng.random() < 0.5:
                    build_timeline(op)
                if not all(frames for _, frames in durations(op)):
                    break  # the old core refused most further changes of such a project
            build_timeline(op)
        if all(frames for _, frames in durations(op)):
            continue
        repaired += 1
        again = pj.open_project(op.folder)
        assert durations(again) == [(ref, frames or 1) for ref, frames in durations(op)]
        check_layout(again)
        again.save()
        again = reopened(again)
        untimed = 0 in key_times(again).values()  # a build still has to place such keys
        assert build_timeline(again).changed == untimed
    assert repaired


def _zero_cut(doc: dict[str, Any]) -> None:
    doc["timeline"][0]["durationFrames"] = 0


def _negative(doc: dict[str, Any]) -> None:
    doc["timeline"][2]["durationFrames"] = -1


def _false(doc: dict[str, Any]) -> None:
    doc["timeline"][2]["durationFrames"] = False


def _no_timed_key(doc: dict[str, Any]) -> None:
    doc["timeline"][2]["durationFrames"] = 0
    doc["keys"][0]["timeFrames"] = 0


def _not_in_the_gap(doc: dict[str, Any]) -> None:
    doc["timeline"].append({"ref": "gaps/other.png", "durationFrames": 0})


def _and_other_damage(doc: dict[str, Any]) -> None:
    doc["timeline"][2]["durationFrames"] = 0
    doc["unknown"] = 1


def _and_a_broken_item(doc: dict[str, Any]) -> None:
    doc["timeline"][2]["durationFrames"] = 0
    doc["timeline"][2]["fit"] = "contain"


@pytest.mark.parametrize(
    "change",
    [_zero_cut, _negative, _false, _no_timed_key, _not_in_the_gap, _and_other_damage, _and_a_broken_item],
)
def test_other_damage_is_still_refused(
    old_project: pj.OpenProject, change: Callable[[dict[str, Any]], None]
) -> None:
    raw = damaged(old_project, change)
    with pytest.raises(pj.CorruptProjectError):
        pj.open_project(old_project.folder)
    assert (old_project.folder / pj.PROJECT_FILE).read_bytes() == raw


# ------------------------------------------------------------------ the routes


def test_steps_of_the_issue_over_http(tmp_path: Path) -> None:
    op = make_project(tmp_path)
    folder = {"folder": str(op.folder)}
    client = TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"])))

    def call(method: str, path: str, body: dict[str, Any]) -> Any:
        opening = client.get("/project", headers=AUTH).headers.get("X-Project-Opening", "none")
        res = client.request(method, path, json=body, headers={**AUTH, "X-Project-Opening": opening})
        assert res.status_code in (200, 204), res.text
        return res.json() if res.content else None

    call("POST", "/project/open", folder)
    call("PUT", "/gaps/c001/c002/chosen", {"chosen": IMAGES[:3]})
    call("POST", "/timeline/build", folder)
    call("POST", "/gaps/c001/c002/keys", {"path": IMAGES[2], "timeFrames": 1})
    built = call("POST", "/timeline/build", folder)
    assert [item["durationFrames"] for item in built["project"]["timeline"][1:4]] == [1, 1, 43]
    assert built["project"]["keys"][0]["timeFrames"] == 2
    call("POST", "/project/close", {})
    assert call("POST", "/project/open", folder)["project"] == built["project"]


def test_fitting_keeps_keys_that_have_room() -> None:
    """`fit_key_times` returns the same mapping when nothing has to move."""
    key = Key(id="k0001", source="gaps/a.png", time_frames=3)
    left = Gap(after="c001", before="k0001", chosen=["gaps/b.png"])
    gap = Gap(after="c001", before="c002", children=[left, Gap(after="k0001", before="c002")])
    keys = {"k0001": key}
    assert timing.fit_key_times(gap, keys, 15) == keys
