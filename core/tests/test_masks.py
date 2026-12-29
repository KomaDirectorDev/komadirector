"""Mask upload and masked regeneration through the API with the mask-capable fake plugin (FR-10)."""

from __future__ import annotations

import io
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageChops
from pydantic import BaseModel

from komadirector import plugins as pl
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import CoreState
from komadirector.project import gaps as gap_ops

TOKEN = "t"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
PNG = {**AUTH, "Content-Type": "image/png"}
pytest.importorskip("komadirector_fake")

SIZE = (64, 48)
BOX = (8, 8, 32, 24)  # the masked (white) area


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]))) as c:
        yield c


@pytest.fixture
def folder(client: TestClient, tmp_path: Path) -> Path:
    folder = tmp_path / "project"
    assert client.post("/project/create", json={"folder": str(folder)}, headers=AUTH).status_code == 200
    files = []
    for i, colour in enumerate([(200, 30, 30), (30, 30, 200)], start=1):
        path = tmp_path / "in" / f"c{i}.png"
        path.parent.mkdir(exist_ok=True)
        Image.new("RGB", SIZE, colour).save(path)
        files.append(str(path))
    assert client.post("/cuts/import", json={"files": files}, headers=AUTH).status_code == 200
    return folder


def png(image: Image.Image) -> bytes:
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


def box_mask(mode: str = "L") -> Image.Image:
    mask = Image.new(mode, SIZE, 0)
    mask.paste(255 if mode == "L" else (255, 255, 255, 255), BOX)
    return mask


def job(client: TestClient, body: dict[str, Any]) -> dict[str, Any]:
    r = client.post("/jobs", json=body, headers=AUTH)
    assert r.status_code == 200, r.text
    deadline = time.monotonic() + 30
    while True:
        info: dict[str, Any] = client.get(f"/jobs/{r.json()['id']}", headers=AUTH).json()
        if info["state"] in ("succeeded", "failed", "cancelled"):
            assert info["state"] == "succeeded", info["error"]
            return info
        assert time.monotonic() < deadline, info
        time.sleep(0.01)


def gap_runs(client: TestClient) -> list[dict[str, Any]]:
    project = client.get("/project", headers=AUTH).json()["project"]
    gap = next(g for g in project["gaps"] if (g["after"], g["before"]) == ("c001", "c002"))
    runs: list[dict[str, Any]] = gap["runs"]
    return runs


def test_masked_regeneration_changes_only_the_white_area(client: TestClient, folder: Path) -> None:
    pair = ["c001", "c002"]
    cuts = {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png"}
    first = job(
        client, {"pluginId": "generate.fake-blend", "input": {**cuts, "count": 1}, "gap": pair, "seed": 1}
    )
    base = first["outputs"][0]

    r = client.put("/gaps/c001/c002/mask", content=png(box_mask()), headers=PNG)
    assert r.status_code == 200, r.text
    mask_path = r.json()["path"]
    assert mask_path.startswith("gaps/c001~c002/masks/") and mask_path.endswith(".png")
    with Image.open(folder / mask_path) as stored:
        assert stored.mode == "L" and stored.size == SIZE

    masked = job(
        client,
        {
            "pluginId": "generate.fake-blend",
            "input": {**cuts, "count": 2, "mask": mask_path, "base": base, "prompt": "surprised face"},
            "gap": pair,
            "seed": 7,
        },
    )
    assert len(masked["outputs"]) == 2

    # the results arrive as a new run of the same gap, so the Fill staging tray shows them
    runs = gap_runs(client)
    assert [r["outputs"] for r in runs] == [first["outputs"], masked["outputs"]]

    with Image.open(folder / base) as b:
        base_rgb = b.convert("RGB")
    left, top, right, bottom = BOX
    for out in masked["outputs"]:
        with Image.open(folder / out) as o:
            diff = ImageChops.difference(o.convert("RGB"), base_rgb)
        bbox = diff.getbbox()
        assert bbox is not None, "the masked area was not regenerated"
        assert left <= bbox[0] and top <= bbox[1] and bbox[2] <= right and bbox[3] <= bottom, bbox

    # the run record keeps the mask and the base as inputs, so the run can be reproduced
    record = client.get(f"/runs/{masked['id']}", headers=AUTH).json()
    assert record["input"]["mask"] == mask_path and record["input"]["base"] == base
    assert mask_path in record["inputHashes"] and base in record["inputHashes"]


def test_the_same_mask_is_stored_once(client: TestClient, folder: Path) -> None:
    a = client.put("/gaps/c001/c002/mask", content=png(box_mask()), headers=PNG).json()["path"]
    # RGBA with the same white box converts to the same single-channel mask
    b = client.put("/gaps/c001/c002/mask", content=png(box_mask("RGBA")), headers=PNG).json()["path"]
    assert a == b
    assert len(list((folder / a).parent.iterdir())) == 1


def test_bad_masks_are_refused(client: TestClient, folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    r = client.put("/gaps/c001/c002/mask", content=b"not an image", headers=PNG)
    assert r.status_code == 400 and r.json()["error"]["type"] == "GapError"
    r = client.put("/gaps/c001/nope/mask", content=png(box_mask()), headers=PNG)
    assert r.status_code == 400 and "unknown cut" in r.json()["error"]["message"]
    assert client.put("/gaps/c001/c002/mask", content=png(box_mask())).status_code == 401
    monkeypatch.setattr(gap_ops, "MASK_MAX_BYTES", 10)
    r = client.put("/gaps/c001/c002/mask", content=png(box_mask()), headers=PNG)
    assert r.status_code == 400 and "larger than" in r.json()["error"]["message"]
    assert not list((folder / "gaps").glob("*/masks/*"))


class NoSettings(BaseModel):
    pass


class WholeImage:
    """A generate plugin without the `mask` capability: it would redo the whole image."""

    id = "generate.test-whole"
    version = "1"
    role = pl.Role.GENERATE
    capabilities: frozenset[str] = frozenset({"two_references"})
    settings_schema = NoSettings

    def health(self) -> pl.Health:
        return pl.Health.ok()

    def run(self, job: pl.Job, settings: Any, progress: pl.Progress) -> pl.Result:
        raise AssertionError("never queued")


def test_a_mask_needs_the_mask_capability(tmp_path: Path) -> None:
    registry = pl.PluginRegistry()
    registry.load_builtin([WholeImage])
    config = ApiConfig(token=TOKEN, allowed_hosts=["testserver"])
    with TestClient(create_app(config, CoreState(plugins=registry))) as client:
        folder = tmp_path / "project"
        client.post("/project/create", json={"folder": str(folder)}, headers=AUTH)
        files = []
        for i in (1, 2):
            path = tmp_path / f"c{i}.png"
            Image.new("RGB", SIZE).save(path)
            files.append(str(path))
        client.post("/cuts/import", json={"files": files}, headers=AUTH)
        mask_path = client.put("/gaps/c001/c002/mask", content=png(box_mask()), headers=PNG).json()["path"]
        cuts = {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png"}
        r = client.post(
            "/jobs", json={"pluginId": WholeImage.id, "input": {**cuts, "mask": mask_path}}, headers=AUTH
        )
        assert r.status_code == 400 and "`mask` capability" in r.json()["error"]["message"]
        assert client.get("/jobs", headers=AUTH).json()["jobs"] == []
