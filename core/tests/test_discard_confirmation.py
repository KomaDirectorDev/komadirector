"""An untitled project with content is discarded only with the revision the user confirmed.

Close and New with `discardPrevious` discard an untitled project. Before the fix a Close made for an
empty untitled project, or a Don't save confirmed at revision N, also discarded work that arrived in
between (a delayed first import): the request named the right opening, so nothing refused it. Now the
request must name the revision the user saw (`X-Project-Revision`); otherwise the core answers 409
`DiscardNotConfirmedError` and keeps the project. These tests run under the shipped strict W rule and name
every opening themselves.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from komadirector.__main__ import _open_on_launch
from komadirector.api import ApiConfig, CoreState, create_app
from komadirector.project import untitled
from komadirector.settings import config_dir

pytestmark = pytest.mark.production_opening_rule

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def client() -> Iterator[TestClient]:
    state = CoreState()
    _open_on_launch(state)  # what `serve --untitled` does: an empty untitled project is open
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state)) as c:
        yield c


def shown(client: TestClient) -> dict[str, object]:
    r = client.get("/project", headers=AUTH)
    assert r.status_code == 200, r.text
    return dict(r.json())


def named(opening: object, revision: object | None = None) -> dict[str, str]:
    headers = {**AUTH, "X-Project-Opening": str(opening)}
    if revision is not None:
        headers["X-Project-Revision"] = str(revision)
    return headers


def import_one(client: TestClient, tmp_path: Path, opening: object, name: str = "a") -> None:
    src = tmp_path / "in" / f"{name}.png"
    src.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (40, 60), (200, 10, 10)).save(src)
    r = client.post("/cuts/import", json={"files": [str(src)]}, headers=named(opening))
    assert r.status_code == 200, r.text


def test_a_close_made_for_an_empty_untitled_project_keeps_a_first_import_that_landed_first(
    client: TestClient, tmp_path: Path
) -> None:
    """The delayed first import: the UI sent Close without asking (nothing to lose); the import ran first."""
    view = shown(client)
    opening, folder = view["opening"], Path(str(view["folder"]))
    assert view["hasContent"] is False
    import_one(client, tmp_path, opening)  # lands before the Close is admitted
    r = client.post("/project/close", headers=named(opening))
    assert r.status_code == 409, r.text
    assert r.json()["error"]["type"] == "DiscardNotConfirmedError"
    assert folder.is_dir(), "the imported work is kept"
    assert shown(client)["opening"] == opening, "the project stays open"


def test_dont_save_confirmed_at_an_older_revision_keeps_the_newer_work(
    client: TestClient, tmp_path: Path
) -> None:
    view = shown(client)
    opening, folder = view["opening"], Path(str(view["folder"]))
    import_one(client, tmp_path, opening)
    asked_at = shown(client)["revision"]  # the question shows this state
    import_one(client, tmp_path, opening, "b")  # more work arrives while it is up
    r = client.post("/project/close", headers=named(opening, asked_at))
    assert r.status_code == 409, r.text
    assert r.json()["error"]["type"] == "DiscardNotConfirmedError"
    assert folder.is_dir()
    now = shown(client)
    assert len(now["project"]["cuts"]) == 2  # type: ignore[index]
    # Asked again at the new revision, Don't save discards it.
    r = client.post("/project/close", headers=named(opening, now["revision"]))
    assert r.status_code == 204, r.text
    assert not folder.exists()


def test_new_discard_previous_needs_the_confirmed_revision(client: TestClient, tmp_path: Path) -> None:
    view = shown(client)
    opening, folder = view["opening"], Path(str(view["folder"]))
    import_one(client, tmp_path, opening)
    for headers in (
        named(opening),
        named(opening, "x"),
        named(opening, int(str(shown(client)["revision"])) - 1),
    ):
        r = client.post("/project/untitled", json={"discardPrevious": True}, headers=headers)
        assert r.status_code == 409, r.text
        assert r.json()["error"]["type"] == "DiscardNotConfirmedError"
        assert folder.is_dir() and shown(client)["opening"] == opening
    r = client.post(
        "/project/untitled", json={"discardPrevious": True}, headers=named(opening, shown(client)["revision"])
    )
    assert r.status_code == 200, r.text
    assert not folder.exists()
    assert r.json()["opening"] != opening


def test_an_empty_untitled_project_is_still_discarded_without_a_revision(client: TestClient) -> None:
    view = shown(client)
    folder = Path(str(view["folder"]))
    r = client.post("/project/close", headers=named(view["opening"]))
    assert r.status_code == 204, r.text
    assert not folder.exists(), "nothing of the user's: no question and no revision needed"


def test_new_without_discard_previous_shelves_and_needs_no_revision(
    client: TestClient, tmp_path: Path
) -> None:
    view = shown(client)
    opening, folder = view["opening"], Path(str(view["folder"]))
    import_one(client, tmp_path, opening)
    r = client.post("/project/untitled", headers=named(opening))
    assert r.status_code == 200, r.text
    assert folder.is_dir(), "kept for the next launch"


# ---- a Close nobody was asked about keeps an empty untitled project that holds user files


def add_user_file(folder: Path) -> Path:
    """Put a file of the user's beside the untouched project: the model stays empty (`hasContent` false)."""
    kept = folder / "runs" / "user-notes.txt"
    kept.parent.mkdir(parents=True, exist_ok=True)
    kept.write_text("do not delete me", encoding="utf-8")
    return kept


def protect_in_ledger(folder: Path) -> None:
    """Record `folder` as preserved in the `save-as-recovery.json` ledger wrote."""
    entry = {"source": str(folder), "preserved": [str(folder)]}
    (config_dir() / untitled.SAVE_AS_RECOVERY_FILE).write_text(
        json.dumps({"version": 2, "entries": [entry]}), encoding="utf-8"
    )


@pytest.mark.parametrize("revision", [None, "x", 999])
def test_close_keeps_an_empty_untitled_project_with_user_files(
    client: TestClient, revision: object | None
) -> None:
    """the UI sends this Close without a question. No revision, or one the project is not at, is
    not the user's choice to discard: the project closes and its folder stays."""
    view = shown(client)
    folder = Path(str(view["folder"]))
    kept = add_user_file(folder)
    assert shown(client)["hasContent"] is False
    r = client.post("/project/close", headers=named(view["opening"], revision))
    assert r.status_code == 204, r.text
    assert client.get("/project", headers=AUTH).status_code == 409, "the project is closed"
    assert kept.read_text(encoding="utf-8") == "do not delete me"
    assert (folder / "project.json").is_file()


def test_close_keeps_an_empty_untitled_project_the_380_ledger_protects(client: TestClient) -> None:
    """the folder holds only baseline files; the ledger alone protects it."""
    view = shown(client)
    folder = Path(str(view["folder"]))
    protect_in_ledger(folder)
    r = client.post("/project/close", headers=named(view["opening"]))
    assert r.status_code == 204, r.text
    assert (folder / "project.json").is_file()


def test_close_keeps_an_empty_untitled_project_when_the_ledger_cannot_be_read(client: TestClient) -> None:
    view = shown(client)
    folder = Path(str(view["folder"]))
    (config_dir() / untitled.SAVE_AS_RECOVERY_FILE).write_text("{broken", encoding="utf-8")
    r = client.post("/project/close", headers=named(view["opening"]))
    assert r.status_code == 204, r.text
    assert folder.is_dir()


def test_close_keeps_an_empty_untitled_project_when_the_check_itself_fails(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A check that raises answers nothing: the folder is kept and the Close still goes through."""
    view = shown(client)
    folder = Path(str(view["folder"]))

    def denied(_folder: Path) -> bool:
        raise PermissionError("simulated")

    monkeypatch.setattr(untitled, "is_protected", denied)
    r = client.post("/project/close", headers=named(view["opening"]))
    assert r.status_code == 204, r.text
    assert folder.is_dir()


@pytest.mark.parametrize("route", ["close", "untitled"])
def test_dont_save_still_discards_an_untitled_project_with_content_and_user_files(
    client: TestClient, tmp_path: Path, route: str
) -> None:
    """The user was asked and chose Don't save at this revision: the whole folder goes, as before."""
    view = shown(client)
    folder = Path(str(view["folder"]))
    import_one(client, tmp_path, view["opening"])
    add_user_file(folder)
    protect_in_ledger(folder)
    body = {"discardPrevious": True} if route == "untitled" else None
    headers = named(view["opening"], shown(client)["revision"])
    r = client.post(f"/project/{route}", json=body, headers=headers)
    assert r.status_code in (200, 204), r.text
    assert not folder.exists()


def test_new_discard_previous_without_a_confirmed_revision_keeps_user_files(client: TestClient) -> None:
    """`discardPrevious` that names no revision was not confirmed by anyone: New goes on, the files stay."""
    view = shown(client)
    kept = add_user_file(Path(str(view["folder"])))
    r = client.post("/project/untitled", json={"discardPrevious": True}, headers=named(view["opening"]))
    assert r.status_code == 200, r.text
    assert kept.is_file()
