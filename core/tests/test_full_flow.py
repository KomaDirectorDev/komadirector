"""The whole flow through the core API with the fake plugins and no AI.

page → segment → import cuts → preprocess → prompt → generate → evaluate → choose → motion → render.
The fakes come from the installed `komadirector-fake` package through the `komadirector.plugins` entry
point, exactly as a real plugin package would.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageSequence

from komadirector import plugins as pl
from komadirector.api import ApiConfig, create_app

TOKEN = "t"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
pytest.importorskip("komadirector_fake")
from komadirector_fake.sample import CUT_BOXES, draw_page  # noqa: E402


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]))) as c:
        yield c


def call(client: TestClient, method: str, url: str, body: Any = None) -> Any:
    r = client.request(method, url, json=body, headers=AUTH)
    assert r.status_code == 200, f"{method} {url}: {r.status_code} {r.text}"
    return r.json()


def job(client: TestClient, plugin: str, input: dict[str, Any], **extra: Any) -> dict[str, Any]:
    submitted = call(client, "POST", "/jobs", {"pluginId": plugin, "input": input, **extra})
    deadline = time.monotonic() + 30
    while True:
        info: dict[str, Any] = call(client, "GET", f"/jobs/{submitted['id']}")
        if info["state"] in ("succeeded", "failed", "cancelled"):
            assert info["state"] == "succeeded", info["error"]
            return info
        assert time.monotonic() < deadline, info
        time.sleep(0.01)


def test_from_page_import_to_video_export_without_ai(client: TestClient, tmp_path: Path) -> None:
    # every role is available, registered from the installed package
    listed = call(client, "GET", "/plugins")
    fakes = {p["role"]: p["id"] for p in listed["plugins"] if p["id"].split(".", 1)[1].startswith("fake-")}
    assert set(fakes) == {r.value for r in pl.Role}
    for plugin_id in fakes.values():
        assert call(client, "GET", f"/plugins/{plugin_id}/health")["status"] == "ok"

    # a project (small frame size so the export stays quick) and a page to cut up
    folder = tmp_path / "project"
    call(client, "POST", "/project/create", {"folder": str(folder)})
    project_json = folder / "project.json"
    text = project_json.read_text(encoding="utf-8")
    assert '"width": 1080' in text
    project_json.write_text(
        text.replace('"width": 1080', '"width": 90').replace('"height": 1920', '"height": 160'),
        encoding="utf-8",
    )
    call(client, "POST", "/project/open", {"folder": str(folder)})
    page = tmp_path / "page.png"
    draw_page().save(page)
    call(client, "POST", "/cuts/import", {"files": [str(page)]})

    # segment the page into cuts and import them in reading order; drop the page itself
    seg = job(client, fakes["segment"], {"page": "cuts/c001.png"})
    assert len(seg["outputs"]) == len(CUT_BOXES)
    call(client, "POST", "/cuts/import", {"files": [str(folder / o) for o in seg["outputs"]]})
    project = call(client, "POST", "/cuts/delete", {"ids": ["c001"]})["project"]
    cuts = [c["src"] for c in project["cuts"]]
    assert cuts == ["cuts/c002.png", "cuts/c003.png", "cuts/c004.png", "cuts/c005.png"]

    # preprocess every cut
    clean = [job(client, fakes["preprocess"], {"image": c})["outputs"][0] for c in cuts]

    # fill the gap between the first two cuts
    a, b = clean[0], clean[1]
    prompt = job(client, fakes["prompt"], {"cut_a": a, "cut_b": b})["data"]
    gen_input = {
        "cut_a": a,
        "cut_b": b,
        "prompt": prompt["prompt"],
        "negative_prompt": prompt["negative_prompt"],
        "count": 3,
    }
    generated = job(client, fakes["generate"], gen_input, seed=42)
    assert len(generated["outputs"]) == 3 and generated["seed"] == 42
    scores = {
        candidate: job(client, fakes["evaluate"], {"cut_a": a, "cut_b": b, "candidate": candidate})["data"][
            "score"
        ]
        for candidate in generated["outputs"]
    }
    chosen = max(scores, key=lambda c: scores[c])

    # asking again with the same seed is served from the cache; a new seed generates anew
    again = job(client, fakes["generate"], gen_input, seed=42)
    assert again["cachedFrom"] == generated["id"] and again["outputs"] == generated["outputs"]
    assert job(client, fakes["generate"], gen_input, seed=43)["cachedFrom"] is None

    # a motion clip through the chosen in-between
    clip = job(
        client, fakes["motion"], {"cut_a": a, "cut_b": b, "middle": [chosen], "duration_frames": 8, "fps": 10}
    )
    with Image.open(folder / clip["outputs"][0]) as gif:
        assert len(list(ImageSequence.Iterator(gif))) > 1
    # the clip enlarged for the timeline
    upscaled = job(client, fakes["upscale"], {"clip": clip["outputs"][0], "width": 90, "height": 56})
    assert upscaled["data"]["frames"] == clip["data"]["frames"] and upscaled["data"]["width"] == 90

    # export: cuts with the chosen candidate between the first two
    settings = project["settings"]
    sequence = [clean[0], chosen, *clean[1:]]
    timeline = pl.RenderTimeline(
        items=[
            pl.TimelineEntry(image=folder / image, duration_frames=6, transition="cut" if i == 0 else "fade")
            for i, image in enumerate(sequence)
        ]
    )
    timeline.write(folder / "renders" / "timeline.json")
    video = job(
        client,
        fakes["render"],
        {
            "timeline": "renders/timeline.json",
            "width": settings["width"],
            "height": settings["height"],
            "fps": settings["fps"],
        },
    )
    with Image.open(folder / video["outputs"][0]) as gif:
        assert gif.size == (90, 160)
        total_ms = sum(frame.info["duration"] for frame in ImageSequence.Iterator(gif))
    assert total_ms == round(len(sequence) * 6 * 1000 / settings["fps"])

    # every job left a reproducible record
    runs = call(client, "GET", "/runs")["runs"]
    assert (
        len(runs) == 1 + len(cuts) + 1 + 1 + 3 + 2 + 1 + 1 + 1
    )  # seg, tone x4, prompt, gen, eval x3, gen x2, motion, upscale, render
    assert all(r["state"] == "succeeded" for r in runs)
    plugins_used = {r["pluginId"] for r in runs}
    assert plugins_used == set(fakes.values())
    render_record = next(r for r in runs if r["pluginId"] == fakes["render"])
    assert render_record["input"]["timeline"] == "renders/timeline.json"
    assert render_record["inputHashes"]["renders/timeline.json"]


def test_intent_and_key_timing_reach_every_role(client: TestClient, tmp_path: Path) -> None:
    """the author's intent, key timing, references, sketch and neighbours go end to end."""
    listed = call(client, "GET", "/plugins")["plugins"]
    plugins = {p["role"]: p["id"] for p in listed if p["id"].split(".", 1)[1].startswith("fake-")}
    call(client, "POST", "/project/create", {"folder": str(tmp_path / "project")})
    call(client, "POST", "/project/open", {"folder": str(tmp_path / "project")})
    files = []
    for name, colour in (
        ("a", (200, 40, 40)),
        ("b", (40, 40, 200)),
        ("ref", (40, 200, 40)),
        ("sk", (9, 9, 9)),
    ):
        path = tmp_path / f"{name}.png"
        Image.new("RGB", (64, 48), colour).save(path)
        files.append(str(path))
    call(client, "POST", "/cuts/import", {"files": files})
    cuts = [c["src"] for c in call(client, "GET", "/project")["project"]["cuts"]]
    a, b, ref, sketch = cuts
    intent = {
        "description": "She turns around",
        "steps": [{"at": 0.25, "text": "shoulder moves"}, {"at": 0.75, "text": "face shows"}],
        "camera": "slow zoom in",
        "keep": ["red scarf"],
        "avoid": ["bubble"],
    }
    timing = {"time_sec": 1.0, "prev_time_sec": 0.0, "next_time_sec": 4.0}

    prompt = job(client, plugins["prompt"], {"cut_a": a, "cut_b": b, "intent": intent, "timing": timing})[
        "data"
    ]
    assert "She turns around" in prompt["prompt"] and "shoulder moves" in prompt["prompt"]
    assert prompt["negative_prompt"].endswith("bubble") and prompt["time_sec"] == 1.0
    # proposed settings are a map keyed by the generate plugin's settings schema
    proposed = prompt["settings"]
    generate_schema = next(
        p for p in call(client, "GET", "/plugins")["plugins"] if p["id"] == plugins["generate"]
    )
    assert set(proposed) <= set(generate_schema["settingsSchema"]["properties"])

    gen_input = {
        "cut_a": a,
        "cut_b": b,
        "prompt": prompt["prompt"],
        "intent": intent,
        "timing": timing,
        "references": [ref],
        "sketch": sketch,
        "neighbor_before": ref,
        "count": 1,
    }
    generated = job(client, plugins["generate"], gen_input, seed=1, settings=proposed)
    assert generated["data"]["intent"].startswith("She turns around")
    assert generated["data"]["time_sec"] == 1.0
    assert generated["data"]["references"] == 1 and generated["data"]["sketch"] is True
    assert generated["data"]["neighbors"] == [True, False]
    # timing steers the fake: a key a quarter of the way in leans towards A, 3/4 towards B
    late = job(
        client,
        plugins["generate"],
        {**gen_input, "timing": {**timing, "time_sec": 3.0}},
        seed=1,
        settings=proposed,
    )
    assert late["cachedFrom"] is None and late["data"]["weights"][0] > generated["data"]["weights"][0]
    # another intent is another job: the cache must not serve the old result
    other = job(
        client, plugins["generate"], {**gen_input, "intent": {"description": "x"}}, seed=1, settings=proposed
    )
    assert other["cachedFrom"] is None
    assert (
        job(client, plugins["generate"], gen_input, seed=1, settings=proposed)["cachedFrom"]
        == generated["id"]
    )

    verdict = job(
        client,
        plugins["evaluate"],
        {"cut_a": a, "cut_b": b, "candidate": generated["outputs"][0], "intent": intent, "prompt": "p"},
    )["data"]
    checklist = {r["id"]: r for r in verdict["checklist"]}
    assert set(checklist) == {"step:0", "step:1", "camera", "keep:0", "avoid:0"}
    assert {r["status"] for r in checklist.values()} <= {s.value for s in pl.ChecklistStatus}
    assert checklist["keep:0"]["status"] == "unsure" and all(r["reason"] for r in checklist.values())

    clip = job(
        client,
        plugins["motion"],
        {
            "cut_a": a,
            "cut_b": b,
            "prompt": "she turns",
            "intent": intent,
            "timing": timing,
            "duration_frames": 4,
        },
    )
    assert clip["data"]["prompt"] == "she turns" and clip["data"]["time_sec"] == 1.0
