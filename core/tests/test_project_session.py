"""Edits bound to a project session and revision.

A request names the project session (and optionally the revision) it was made for in the
`X-Project-Session` / `X-Project-Revision` headers. An edit delayed past a project switch or a reopen
of the same folder is refused with 409 and leaves the project file untouched.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from komadirector.api import ApiConfig, CoreState, create_app
from komadirector.project import cuts, store, untitled

SESSION = "X-Project-Session"
REVISION = "X-Project-Revision"


@pytest.fixture
def source(tmp_path: Path) -> Path:
    path = tmp_path / "panel.png"
    Image.new("RGB", (80, 40), "red").save(path)
    return path


@pytest.fixture
def client() -> Iterator[TestClient]:
    state = CoreState()
    state.set_project(untitled.create())
    app = create_app(ApiConfig(token="test", allowed_hosts=["testserver"]), state)
    with TestClient(app, headers={"Authorization": "Bearer test"}) as session:
        yield session


def project_with_cut(folder: Path, source: Path) -> Path:
    op = store.create(folder)
    cuts.import_files(op, [source])
    return op.folder


def test_delayed_delete_cannot_remove_another_projects_cut(
    client: TestClient, tmp_path: Path, source: Path
) -> None:
    first = project_with_cut(tmp_path / "A", source)
    second = project_with_cut(tmp_path / "B", source)
    a = client.post("/project/open", json={"folder": str(first)})
    a.raise_for_status()
    # The delete the UI makes for A's `c001`, delivered after B (with its own `c001`) is open.
    pending = {"ids": [a.json()["project"]["cuts"][0]["id"]]}
    headers = {SESSION: a.json()["session"]}
    client.post("/project/open", json={"folder": str(second)}).raise_for_status()
    before = (second / "project.json").read_bytes()

    response = client.post("/cuts/delete", json=pending, headers=headers)

    assert response.status_code == 409
    assert response.json()["error"]["type"] == "ProjectChangedError"
    assert (second / "project.json").read_bytes() == before
    assert len(client.get("/project").json()["project"]["cuts"]) == 1


def test_reopening_the_same_folder_starts_a_new_session(
    client: TestClient, tmp_path: Path, source: Path
) -> None:
    folder = project_with_cut(tmp_path / "A", source)
    first = client.post("/project/open", json={"folder": str(folder)}).json()
    second = client.post("/project/open", json={"folder": str(folder)}).json()
    assert first["session"] != second["session"]
    before = (folder / "project.json").read_bytes()

    stale = client.post("/cuts/delete", json={"ids": ["c001"]}, headers={SESSION: first["session"]})

    assert stale.status_code == 409
    assert (folder / "project.json").read_bytes() == before


def test_current_session_edits_work_and_count_revisions(
    client: TestClient, tmp_path: Path, source: Path
) -> None:
    folder = project_with_cut(tmp_path / "A", source)
    opened = client.post("/project/open", json={"folder": str(folder)}).json()
    assert opened["revision"] == 0
    headers = {SESSION: opened["session"], REVISION: str(opened["revision"])}

    duplicated = client.post("/cuts/duplicate", json={"ids": ["c001"]}, headers=headers)

    assert duplicated.status_code == 200, duplicated.text
    view = duplicated.json()["project"]
    assert view["session"] == opened["session"]
    assert view["revision"] > opened["revision"]
    assert len(view["project"]["cuts"]) == 2

    # Another edit on the revision it was made for still refers to the old state: refused.
    before = (folder / "project.json").read_bytes()
    stale = client.post("/cuts/delete", json={"ids": ["c001"]}, headers=headers)
    assert stale.status_code == 409
    assert (folder / "project.json").read_bytes() == before

    # With the current revision, or with the session alone, edits go through.
    current = {SESSION: view["session"], REVISION: str(view["revision"])}
    deleted = client.post("/cuts/delete", json={"ids": ["c001"]}, headers=current)
    assert deleted.status_code == 200, deleted.text
    moved = client.post(
        "/cuts/move",
        json={"ids": [deleted.json()["project"]["cuts"][0]["id"]], "index": 0},
        headers={SESSION: view["session"]},
    )
    assert moved.status_code == 200, moved.text


def test_requests_without_scope_headers_keep_working(
    client: TestClient, tmp_path: Path, source: Path
) -> None:
    folder = project_with_cut(tmp_path / "A", source)
    client.post("/project/open", json={"folder": str(folder)}).raise_for_status()
    assert client.post("/cuts/duplicate", json={"ids": ["c001"]}).status_code == 200


def test_a_revision_must_be_a_number(client: TestClient, tmp_path: Path, source: Path) -> None:
    folder = project_with_cut(tmp_path / "A", source)
    client.post("/project/open", json={"folder": str(folder)}).raise_for_status()
    response = client.post("/cuts/delete", json={"ids": ["c001"]}, headers={REVISION: "latest"})
    assert response.status_code == 400
    assert len(client.get("/project").json()["project"]["cuts"]) == 1


def test_timeline_and_cleanup_saves_count_as_revisions(
    client: TestClient, tmp_path: Path, source: Path
) -> None:
    folder = project_with_cut(tmp_path / "A", source)
    opened = client.post("/project/open", json={"folder": str(folder)}).json()
    built = client.post("/timeline/build", json={"folder": str(folder)}, headers={SESSION: opened["session"]})
    assert built.status_code == 200, built.text
    assert built.json()["revision"] == opened["revision"] + 1
