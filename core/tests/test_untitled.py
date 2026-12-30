"""Untitled projects and Save as."""

from __future__ import annotations

import errno
import logging
import os
import shutil
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from komadirector.__main__ import _open_on_launch
from komadirector.api import ApiConfig, CoreState, create_app
from komadirector.project import (
    CURRENT_VERSION,
    CorruptProjectError,
    Cut,
    Page,
    Project,
    ProjectError,
    ProjectSettings,
    TimelineItem,
    cuts,
    store,
    untitled,
)

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def state() -> CoreState:
    return CoreState()


@pytest.fixture
def client(state: CoreState) -> Iterator[TestClient]:
    config = ApiConfig(token=TOKEN, allowed_hosts=["testserver"])
    with TestClient(create_app(config, state)) as c:
        yield c


def launch(state: CoreState) -> None:
    """What `serve --untitled` does before announcing readiness."""
    _open_on_launch(state)


def import_one(client: TestClient, tmp_path: Path) -> None:
    src = tmp_path / "in" / "a.png"
    src.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (40, 60), (200, 10, 10)).save(src)
    r = client.post("/cuts/import", json={"files": [str(src)]}, headers=AUTH)
    assert r.status_code == 200, r.text


def recent(client: TestClient) -> list[str]:
    return [r["folder"] for r in client.get("/settings", headers=AUTH).json()["recentProjects"]]


def test_launch_opens_an_untitled_project_in_app_data(client: TestClient, state: CoreState) -> None:
    launch(state)
    view = client.get("/project", headers=AUTH).json()
    folder = Path(view["folder"])
    assert view["untitled"] is True
    assert folder.parent == untitled.root()
    assert (folder / store.PROJECT_FILE).is_file()
    assert recent(client) == [], "untitled projects never join Recent"
    # Like any new project it starts with one blank cut, which is not content yet.
    assert [c["id"] for c in view["project"]["cuts"]] == ["c000"]
    assert view["hasContent"] is False


def test_an_unknown_saved_marker_is_an_extra_file_and_never_proves_completion(
    client: TestClient, state: CoreState, tmp_path: Path
) -> None:
    launch(state)
    import_one(client, tmp_path)
    source = Path(client.get("/project", headers=AUTH).json()["folder"]).resolve()
    empty = untitled.create().folder.resolve()
    for folder in (source, empty):
        (folder / ".example-app-saved.json").write_text("{}", encoding="utf-8")
        assert not untitled.is_saved(folder)
        assert untitled.is_protected(folder)
    assert untitled.open_on_launch().folder.resolve() == source
    assert [item.folder.resolve() for item in untitled.kept(own_lock=source)] == [source]
    for folder in (source, empty):
        assert (folder / ".example-app-saved.json").read_text(encoding="utf-8") == "{}"
        assert (folder / store.PROJECT_FILE).is_file()


@pytest.mark.parametrize("brand", ["example-app", "OTHER-TOOL"])
@pytest.mark.parametrize("operation", ["creating", "SAVING", "discarding"])
def test_hidden_staging_folders_with_any_brand_are_never_opened_listed_or_cleaned_up(
    brand: str, operation: str
) -> None:
    original = untitled.create().folder
    private = original.with_name(f".{original.name}.{brand}-{operation}-DeAdBeEf")
    original.rename(private)
    before = (private / store.PROJECT_FILE).read_bytes()
    assert untitled.leftover() is None
    assert not untitled.kept()
    with pytest.raises(ProjectError, match="still being created or saved"):
        store.open_project(private)
    assert untitled.open_on_launch().folder != private
    assert (private / store.PROJECT_FILE).read_bytes() == before


@pytest.mark.parametrize(
    "rel_target",
    [
        ".a.photo-saving-abcdef",
        ".A.PHOTO-SAVING-ABCDEF",
        ".a.photo-saving-abcdef/child-project",
    ],
)
def test_create_and_save_as_refuse_reserved_staging_targets_without_creating_or_deleting(
    client: TestClient, state: CoreState, tmp_path: Path, rel_target: str
) -> None:
    """Create and Save as refuse reserved hidden staging names (and ancestors) before making
    directories or journalling, and never delete an existing folder."""
    launch(state)
    source_folder = client.get("/project", headers=AUTH).json()["folder"]
    target = tmp_path / rel_target

    r_create = client.post("/project/create", json={"folder": str(target)}, headers=AUTH)
    assert r_create.status_code == 400
    assert "reserved internal staging pattern" in r_create.json()["error"]["message"]
    assert not target.exists()
    assert not (tmp_path / rel_target.split("/")[0]).exists()

    r_save = client.post(
        "/project/save-as",
        json={"folder": source_folder, "target": str(target)},
        headers=AUTH,
    )
    assert r_save.status_code == 400
    assert "reserved internal staging pattern" in r_save.json()["error"]["message"]
    assert not target.exists()
    assert not (tmp_path / rel_target.split("/")[0]).exists()
    assert not untitled.save_as_journal_path().exists()

    # An existing folder with a reserved name is refused without being deleted.
    target.mkdir(parents=True)
    marker = target / "keep.txt"
    marker.write_text("keep", encoding="utf-8")
    r_create_existing = client.post("/project/create", json={"folder": str(target)}, headers=AUTH)
    assert r_create_existing.status_code == 400
    assert marker.read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize(
    "near_miss",
    [
        "visible.photo-saving-abcdef",
        ".a.photo-saving-abcde",
        ".ordinary-hidden-project",
    ],
)
def test_near_miss_folder_names_can_be_created_saved_as_and_reopened(
    client: TestClient, state: CoreState, tmp_path: Path, near_miss: str
) -> None:
    """Near misses (visible name, 5-hex suffix, ordinary dot-folder) are not reserved and round-trip."""
    created = tmp_path / "created" / near_miss
    r = client.post("/project/create", json={"folder": str(created)}, headers=AUTH)
    assert r.status_code == 200
    r_open = client.post("/project/open", json={"folder": str(created)}, headers=AUTH)
    assert r_open.status_code == 200

    r_new = client.post("/project/untitled", json={}, headers=AUTH)
    assert r_new.status_code == 200
    src = r_new.json()["folder"]
    saved = tmp_path / "saved" / near_miss
    r_save = client.post("/project/save-as", json={"folder": src, "target": str(saved)}, headers=AUTH)
    assert r_save.status_code == 200
    r_reopen = client.post("/project/open", json={"folder": str(saved)}, headers=AUTH)
    assert r_reopen.status_code == 200


def test_a_created_project_is_not_untitled(client: TestClient, tmp_path: Path) -> None:
    r = client.post("/project/create", json={"folder": str(tmp_path / "p")}, headers=AUTH)
    assert r.json()["untitled"] is False


def test_save_as_copies_the_folder_marks_original_saved_and_adds_target_to_recent(
    client: TestClient, state: CoreState, tmp_path: Path
) -> None:
    """Save as copies without deleting the original untitled folder, marks it saved so
    startup neither reopens nor deletes it, and adds target to Recent."""
    launch(state)
    import_one(client, tmp_path)
    source = Path(client.get("/project", headers=AUTH).json()["folder"]).resolve()
    assert client.get("/project", headers=AUTH).json()["hasContent"] is True
    target = tmp_path / "saved" / "ep01"
    r = client.post("/project/save-as", json={"folder": str(source), "target": str(target)}, headers=AUTH)
    assert r.status_code == 200, r.text
    view = r.json()
    assert view["untitled"] is False
    assert view["warning"] is None
    assert Path(view["folder"]).resolve() == target.resolve()
    assert source.is_dir(), "copy-only Save as must keep the original untitled folder intact"
    assert (source / store.PROJECT_FILE).is_file()
    assert untitled.is_saved(source), "original untitled folder must be marked saved"
    assert not (target / untitled.SAVED_MARKER_FILE).exists(), "saved marker must not be copied to target"
    assert untitled.leftover() is None, "marked saved untitled folder must not be reopened as leftover"
    assert len(view["project"]["cuts"]) == 1
    # Relative paths keep working after the copy (principle 5): the cut's image is served.
    cut = view["project"]["cuts"][0]
    assert client.get(f"/img/cut/{cut['id']}?w=20", headers=AUTH).status_code == 200
    assert recent(client) == [str(target.resolve())]
    # A saved project is not "saved as" again: it already has its folder.
    again = client.post(
        "/project/save-as", json={"folder": str(target), "target": str(tmp_path / "x")}, headers=AUTH
    )
    assert again.status_code == 400

    # Relaunch with reopenLast=True opens target, never reopening or deleting the original untitled folder.
    _, second = relaunch()
    with second as c2:
        reopened = c2.get("/project", headers=AUTH).json()
        assert Path(reopened["folder"]).resolve() == target.resolve()
        assert reopened["untitled"] is False
    assert source.is_dir() and untitled.is_saved(source)

    # Relaunch with reopenLast=False starts a fresh untitled rather than reopening the saved original.
    third_state = CoreState()
    third_state.settings.set_value("project.reopenLast", False)
    launch(third_state)
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), third_state)) as c3:
        fresh = c3.get("/project", headers=AUTH).json()
        assert fresh["untitled"] is True
        assert Path(fresh["folder"]).resolve() != source
    assert source.is_dir() and untitled.is_saved(source)


def test_save_as_into_an_empty_existing_folder(client: TestClient, state: CoreState, tmp_path: Path) -> None:
    launch(state)
    source = Path(client.get("/project", headers=AUTH).json()["folder"]).resolve()
    target = tmp_path / "empty"
    target.mkdir()
    r = client.post("/project/save-as", json={"folder": str(source), "target": str(target)}, headers=AUTH)
    assert r.status_code == 200, r.text
    assert (target / store.PROJECT_FILE).is_file()
    assert source.is_dir() and untitled.is_saved(source)


def test_save_as_refuses_a_folder_in_use_and_keeps_the_untitled_project(
    client: TestClient, state: CoreState, tmp_path: Path
) -> None:
    launch(state)
    source = client.get("/project", headers=AUTH).json()["folder"]
    busy = tmp_path / "busy"
    busy.mkdir()
    (busy / "note.txt").write_text("x")
    r = client.post("/project/save-as", json={"folder": source, "target": str(busy)}, headers=AUTH)
    assert r.status_code == 400
    assert "not empty" in r.json()["error"]["message"]
    view = client.get("/project", headers=AUTH).json()
    assert view["untitled"] is True and view["folder"] == source
    assert (Path(source) / store.PROJECT_FILE).is_file()
    # The guard: only the open project is saved.
    r = client.post(
        "/project/save-as",
        json={"folder": str(tmp_path / "other"), "target": str(tmp_path / "t")},
        headers=AUTH,
    )
    assert r.status_code == 409


@pytest.mark.parametrize(
    "unc_target",
    [
        pytest.param(
            r"\\fileserver\share\ep01",
            marks=pytest.mark.skipif(
                sys.platform != "win32", reason="backslash UNC paths are only absolute on Windows"
            ),
        ),
        "//fileserver/share/ep01",
        pytest.param(
            r"\\?\UNC\fileserver\share\ep01",
            marks=pytest.mark.skipif(
                sys.platform != "win32", reason="backslash UNC paths are only absolute on Windows"
            ),
        ),
    ],
)
def test_save_as_rejects_unc_paths_and_keeps_untitled_intact(
    client: TestClient, state: CoreState, tmp_path: Path, unc_target: str
) -> None:
    """Save as allows local drives only; UNC paths are rejected as not yet supported."""
    launch(state)
    import_one(client, tmp_path)
    source = Path(client.get("/project", headers=AUTH).json()["folder"]).resolve()
    r = client.post("/project/save-as", json={"folder": str(source), "target": unc_target}, headers=AUTH)
    assert r.status_code == 400
    assert "not yet supported" in r.json()["error"]["message"].lower()
    assert source.is_dir() and not untitled.is_saved(source)
    view = client.get("/project", headers=AUTH).json()
    assert Path(view["folder"]).resolve() == source
    assert view["untitled"] is True


def test_save_as_rejects_mapped_network_drive_and_keeps_untitled_intact(
    client: TestClient,
    state: CoreState,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Save as rejects mapped network drives (`DRIVE_REMOTE`) as not yet supported."""
    launch(state)
    import_one(client, tmp_path)
    source = Path(client.get("/project", headers=AUTH).json()["folder"]).resolve()
    target = tmp_path / "saved" / "mapped-drive-sim"

    monkeypatch.setattr(untitled, "_extract_windows_drive_root", lambda _p: "Z:\\")
    monkeypatch.setattr(untitled, "_windows_drive_type", lambda root: untitled._DRIVE_REMOTE)

    r = client.post("/project/save-as", json={"folder": str(source), "target": str(target)}, headers=AUTH)
    assert r.status_code == 400
    assert "not yet supported" in r.json()["error"]["message"].lower()
    assert not target.exists()
    assert source.is_dir() and not untitled.is_saved(source)
    assert Path(client.get("/project", headers=AUTH).json()["folder"]).resolve() == source


def test_closing_an_untitled_project_discards_it(
    client: TestClient, state: CoreState, tmp_path: Path
) -> None:
    launch(state)
    import_one(client, tmp_path)
    view = client.get("/project", headers=AUTH).json()
    folder = Path(view["folder"])
    # Don't save names the revision the user confirmed (test_discard_confirmation.py).
    confirmed = {**AUTH, "X-Project-Revision": str(view["revision"])}
    assert client.post("/project/close", headers=confirmed).status_code == 204
    assert not folder.exists()
    assert untitled.leftover() is None


def test_an_untitled_project_left_by_a_crash_opens_again(tmp_path: Path) -> None:
    first = CoreState()
    launch(first)
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), first)) as c:
        import_one(c, tmp_path)
        folder = c.get("/project", headers=AUTH).json()["folder"]
    # No close: the process went away. The next launch finds it.
    second = CoreState()
    launch(second)
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), second)) as c:
        view = c.get("/project", headers=AUTH).json()
        assert view["folder"] == folder
        assert view["untitled"] is True
        assert len(view["project"]["cuts"]) == 1


def saved_project(client: TestClient, folder: Path) -> str:
    """Create a saved project (it joins Recent) and close it, as a quit would leave it."""
    r = client.post("/project/create", json={"folder": str(folder)}, headers=AUTH)
    assert r.status_code == 200, r.text
    assert client.post("/project/close", headers=AUTH).status_code == 204
    return str(r.json()["folder"])


def relaunch() -> tuple[CoreState, TestClient]:
    state = CoreState()
    launch(state)
    return state, TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state))


def test_launch_reopens_the_last_saved_project_without_discarding_empty_untitled(
    client: TestClient, state: CoreState, tmp_path: Path
) -> None:
    """reopening the last saved project never auto-discards an empty untitled folder."""
    older = saved_project(client, tmp_path / "older")
    last = saved_project(client, tmp_path / "last")
    state.set_project(untitled.create())  # an empty untitled project: quit without touching it
    empty = Path(client.get("/project", headers=AUTH).json()["folder"])
    extra = empty / "runs" / "keep.txt"
    extra.parent.mkdir(parents=True, exist_ok=True)
    extra.write_text("user data inside empty untitled", encoding="utf-8")
    _, second = relaunch()
    with second as c:
        view = c.get("/project", headers=AUTH).json()
        assert view["folder"] == last
        assert view["untitled"] is False
        assert recent(c) == [last, older], "the reopened project stays first in Recent"
    assert empty.is_dir(), "startup must never auto-discard an untitled folder that may hold user data"
    assert extra.read_text(encoding="utf-8") == "user data inside empty untitled"


def test_launch_starts_untitled_when_reopening_is_off(client: TestClient, tmp_path: Path) -> None:
    saved_project(client, tmp_path / "last")
    r = client.put("/settings/values/project.reopenLast", json=False, headers=AUTH)
    assert r.status_code == 200, r.text
    _, second = relaunch()
    with second as c:
        assert c.get("/project", headers=AUTH).json()["untitled"] is True


def test_launch_starts_untitled_when_the_last_project_is_missing(client: TestClient, tmp_path: Path) -> None:
    last = saved_project(client, tmp_path / "last")
    (Path(last) / store.PROJECT_FILE).unlink()
    _, second = relaunch()
    with second as c:
        assert c.get("/project", headers=AUTH).json()["untitled"] is True
        entries = c.get("/settings", headers=AUTH).json()["recentProjects"]
        assert [(e["folder"], e["exists"]) for e in entries] == [(last, False)], "Recent marks it missing"


def test_launch_starts_untitled_when_the_last_project_does_not_open(
    client: TestClient, tmp_path: Path
) -> None:
    last = saved_project(client, tmp_path / "last")
    (Path(last) / store.PROJECT_FILE).write_text("not json", encoding="utf-8")
    _, second = relaunch()
    with second as c:
        assert c.get("/project", headers=AUTH).json()["untitled"] is True


def test_untitled_work_left_behind_wins_over_the_last_project(
    client: TestClient, state: CoreState, tmp_path: Path
) -> None:
    saved_project(client, tmp_path / "last")
    state.set_project(untitled.create())  # as a launch with reopening off would
    import_one(client, tmp_path)
    kept = client.get("/project", headers=AUTH).json()["folder"]
    # No close: the process went away with the untitled project's cuts unsaved.
    _, second = relaunch()
    with second as c:
        view = c.get("/project", headers=AUTH).json()
        assert view["folder"] == kept
        assert view["untitled"] is True


def test_opening_another_project_discards_an_empty_untitled_one(
    client: TestClient, state: CoreState, tmp_path: Path
) -> None:
    saved = tmp_path / "saved"
    store.create(saved)
    launch(state)
    empty = Path(client.get("/project", headers=AUTH).json()["folder"])
    assert client.post("/project/open", json={"folder": str(saved)}, headers=AUTH).status_code == 200
    assert not empty.exists(), "an empty untitled project does not pile up on explicit switch"


def test_opening_another_project_keeps_an_untitled_one_with_cuts(
    client: TestClient, state: CoreState, tmp_path: Path
) -> None:
    saved = tmp_path / "saved"
    store.create(saved)
    launch(state)
    import_one(client, tmp_path)
    kept = Path(client.get("/project", headers=AUTH).json()["folder"])
    assert client.post("/project/open", json={"folder": str(saved)}, headers=AUTH).status_code == 200
    assert (kept / store.PROJECT_FILE).is_file()
    assert untitled.leftover() == kept


def test_a_folder_without_project_file_is_kept_on_launch(state: CoreState) -> None:
    """startup discovery skips folders without `project.json` without deleting them."""
    stale = untitled.root() / "20260101-000000-000000"
    (stale / "cuts").mkdir(parents=True)
    (stale / "cuts" / "keep.png").write_bytes(b"png")
    assert untitled.leftover() is None
    assert (stale / "cuts" / "keep.png").is_file(), "startup must never delete folders under untitled/"
    launch(state)
    assert state.open_project_or_none() is not None
    assert (stale / "cuts" / "keep.png").is_file()


def import_page(client: TestClient, tmp_path: Path, color: tuple[int, int, int] = (200, 10, 10)) -> Path:
    """Import a page (not segmented yet) and return the project's copy of it."""
    src = tmp_path / "in" / "page.png"
    src.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (300, 300), color).save(src)
    r = client.post("/pages/import", json={"path": str(src)}, headers=AUTH)
    assert r.status_code == 200, r.text
    view = client.get("/project", headers=AUTH).json()
    return Path(view["folder"]) / str(view["project"]["pages"][0]["src"])


@pytest.mark.parametrize("switch", ["create", "open"])
def test_switching_keeps_an_untitled_project_with_an_imported_page(
    client: TestClient, state: CoreState, tmp_path: Path, switch: str
) -> None:
    """a page imported but not segmented yet is the user's work; the blank cut is still untouched."""
    saved = tmp_path / "saved"
    if switch == "open":
        store.create(saved)
    launch(state)
    page = import_page(client, tmp_path)
    view = client.get("/project", headers=AUTH).json()
    assert view["hasContent"] is True
    assert [c["id"] for c in view["project"]["cuts"]] == ["c000"], "the blank cut is still untouched"
    r = client.post(f"/project/{switch}", json={"folder": str(saved)}, headers=AUTH)
    assert r.status_code == 200, r.text
    assert page.is_file(), "the project's copy of the page survives the switch"
    assert untitled.leftover() == page.parent.parent
    # The next launch opens it again with the page.
    again = CoreState()
    launch(again)
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), again)) as c:
        reopened = c.get("/project", headers=AUTH).json()
        assert Path(reopened["folder"]) == page.parent.parent
        assert [p["src"] for p in reopened["project"]["pages"]] == ["pages/p001.png"]
        assert reopened["hasContent"] is True


def test_switching_keeps_a_page_whose_segmentation_was_refused(
    client: TestClient, state: CoreState, tmp_path: Path
) -> None:
    """a segmentation that finds no cuts leaves the page without cuts; it is still kept."""
    pytest.importorskip("komadirector_fake")
    saved = tmp_path / "saved"
    store.create(saved)
    launch(state)
    page = import_page(client, tmp_path, color=(255, 255, 255))  # a blank page: no cut polygons
    job = client.post(
        "/jobs", json={"pluginId": "segment.fake-gutters", "input": {"page": "pages/p001.png"}}, headers=AUTH
    ).json()
    deadline = time.monotonic() + 30
    while (info := client.get(f"/jobs/{job['id']}", headers=AUTH).json())["state"] not in (
        "succeeded",
        "failed",
        "cancelled",
    ):
        assert time.monotonic() < deadline
        time.sleep(0.01)
    assert info["state"] == "succeeded", info["error"]
    refused = client.post("/pages/p001/splits/from-run", json={"runId": job["id"]}, headers=AUTH)
    assert refused.status_code == 400
    assert client.get("/project", headers=AUTH).json()["hasContent"] is True
    assert client.post("/project/open", json={"folder": str(saved)}, headers=AUTH).status_code == 200
    assert page.is_file()


def test_has_content_counts_user_edits_beside_cuts() -> None:
    """what the blank-cut check alone misses."""
    blank = Cut(id=cuts.BLANK_CUT_ID, src=cuts.BLANK_CUT_SRC, name=cuts.BLANK_CUT_NAME)
    empty = Project(version=CURRENT_VERSION, cuts=[blank])
    assert untitled.has_content(empty) is False
    # A timeline build places the blank cut on its own: not work.
    placed = empty.model_copy(update={"timeline": [TimelineItem(ref=blank.id, duration_frames=30)]})
    assert untitled.has_content(placed) is False
    edited = TimelineItem(ref=blank.id, duration_frames=60, edited=["durationFrames"])
    assert untitled.has_content(empty.model_copy(update={"timeline": [edited]})) is True
    assert untitled.has_content(empty.model_copy(update={"settings": ProjectSettings(fps=24)})) is True
    page = Page(id="p001", src="pages/p001.png", width=10, height=10)
    assert untitled.has_content(empty.model_copy(update={"pages": [page]})) is True


def test_a_crash_restart_reopens_the_open_project_when_reopening_is_off(
    client: TestClient, tmp_path: Path
) -> None:
    """The shell passes the project that was open (`--reopen`), and the core opens
    it whatever `project.reopenLast` says, instead of a new untitled project."""
    other = saved_project(client, tmp_path / "other")
    working = saved_project(client, tmp_path / "working")
    assert client.post("/project/open", json={"folder": other}, headers=AUTH).status_code == 200
    assert client.post("/project/open", json={"folder": working}, headers=AUTH).status_code == 200
    r = client.put("/settings/values/project.reopenLast", json=False, headers=AUTH)
    assert r.status_code == 200, r.text
    state = CoreState()
    _open_on_launch(state, Path(working))
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state)) as c:
        view = c.get("/project", headers=AUTH).json()
        assert (view["folder"], view["untitled"]) == (working, False)


def test_a_crash_restart_falls_back_to_the_launch_choice_when_the_project_is_gone(
    client: TestClient, tmp_path: Path
) -> None:
    gone = saved_project(client, tmp_path / "gone")
    (Path(gone) / store.PROJECT_FILE).unlink()
    state = CoreState()
    _open_on_launch(state, Path(gone))
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state)) as c:
        assert c.get("/project", headers=AUTH).json()["untitled"] is True


def test_every_project_switch_is_reported_in_order(
    client: TestClient, state: CoreState, tmp_path: Path
) -> None:
    """`serve --announce-project` prints these for the shell."""
    seen: list[Path | None] = []
    state.on_project_switched = seen.append
    folder = Path(
        client.post("/project/create", json={"folder": str(tmp_path / "p")}, headers=AUTH).json()["folder"]
    )
    assert client.post("/project/close", headers=AUTH).status_code == 204
    assert seen == [folder, None]


def revision(client: TestClient) -> dict[str, str]:
    """The core's current mode revision header, as the dock sends it with an upgrade."""
    return {
        "X-Assistant-Mode-Revision": str(
            client.get("/settings", headers=AUTH).json()["assistantModeRevision"]
        )
    }


def test_save_as_keeps_a_stored_auto_mode(client: TestClient, state: CoreState, tmp_path: Path) -> None:
    """Save as is the same work in a new folder, so the dock's Auto mode stays."""
    launch(state)
    import_one(client, tmp_path)
    view = client.get("/project", headers=AUTH).json()
    source = Path(view["folder"])
    before = {**AUTH, "X-Project-Session": view["session"], **revision(client)}
    client.put("/settings/values/assistant.mode", json="auto", headers=before).raise_for_status()
    target = tmp_path / "saved" / "kept"
    r = client.post("/project/save-as", json={"folder": str(source), "target": str(target)}, headers=AUTH)
    assert r.status_code == 200, r.text
    assert client.get("/settings", headers=AUTH).json()["values"]["assistant.mode"] == "auto"
    assert state.assistant._session_choice == "auto"  # a settled choice survives Save as


def test_a_downgrade_in_flight_over_save_as_still_applies(
    client: TestClient, state: CoreState, tmp_path: Path
) -> None:
    """Manual chosen before Save as whose requests arrive after it is applied, never dropped
    with 409: Save as keeps the opening (docs/design/project-opening.md). Auto from before Save as is
    not: permissive modes need the current revision, which Save as moved on."""
    launch(state)
    import_one(client, tmp_path)
    view = client.get("/project", headers=AUTH).json()
    before = {**AUTH, "X-Project-Session": view["session"]}
    client.put("/settings/values/assistant.mode", json="auto", headers={**before, **revision(client)})
    client.put("/assistant/mode", json={"mode": "auto"}, headers={**before, **revision(client)})
    assert client.get("/assistant", headers=AUTH).json()["mode"] == "auto"
    before = {**before, **revision(client)}
    target = tmp_path / "saved" / "kept"
    r = client.post("/project/save-as", json={"folder": view["folder"], "target": str(target)}, headers=AUTH)
    assert r.status_code == 200, r.text
    assert r.json()["session"] == view["session"] and r.json()["opening"] == view["opening"]
    # The late downgrade, both writes, from before Save as.
    r = client.put("/settings/values/assistant.mode", json="manual", headers=before)
    assert r.status_code == 200, r.text
    assert client.put("/assistant/mode", json={"mode": "manual"}, headers=before).status_code == 204
    assert client.get("/settings", headers=AUTH).json()["values"]["assistant.mode"] == "manual"
    assert client.get("/assistant", headers=AUTH).json()["mode"] == "manual"
    assert state.assistant._session_choice == "manual"
    # A late Auto from before Save as is refused.
    assert client.put("/assistant/mode", json={"mode": "auto"}, headers=before).status_code == 409
    assert client.put("/settings/values/assistant.mode", json="auto", headers=before).status_code == 409
    assert client.get("/assistant", headers=AUTH).json()["mode"] == "manual"


def test_launch_does_not_start_in_a_stored_auto_mode(client: TestClient, state: CoreState) -> None:
    """A stored Auto mode from the last session goes back to manual when launch opens a project."""
    state.settings.set_value("assistant.mode", "auto")
    launch(state)
    assert client.get("/settings", headers=AUTH).json()["values"]["assistant.mode"] == "manual"


def test_post_project_untitled_creates_fresh_untitled_from_saved_and_resets_assistant_mode(
    client: TestClient, state: CoreState, tmp_path: Path
) -> None:
    """+ POST /project/untitled creates an untitled project with one blank cut, a fresh
    session, not in Recent, and resets session-scoped assistant modes (auto / accept_edits) to manual."""
    saved = tmp_path / "saved"
    r = client.post("/project/create", json={"folder": str(saved)}, headers=AUTH)
    assert r.status_code == 200, r.text
    saved_view = r.json()
    headers = {**AUTH, "X-Project-Session": saved_view["session"], **revision(client)}
    client.put("/settings/values/assistant.mode", json="auto", headers=headers).raise_for_status()
    assert state.assistant._session_choice == "auto"

    seen: list[Path | None] = []
    state.on_project_switched = seen.append

    r = client.post("/project/untitled", headers=AUTH)
    assert r.status_code == 200, r.text
    view = r.json()
    folder = Path(view["folder"])
    assert view["untitled"] is True
    assert view["hasContent"] is False
    assert folder.parent == untitled.root()
    assert (folder / store.PROJECT_FILE).is_file()
    assert [c["id"] for c in view["project"]["cuts"]] == ["c000"]
    assert view["session"] != saved_view["session"]
    assert seen == [folder]
    assert recent(client) == [str(saved.resolve())], "untitled projects never join Recent"
    assert client.get("/settings", headers=AUTH).json()["values"]["assistant.mode"] == "manual"
    assert state.assistant._session_choice is None


def test_post_project_untitled_discards_empty_previous_and_respects_discard_previous_for_content(
    client: TestClient, state: CoreState, tmp_path: Path
) -> None:
    """an empty previous untitled project is discarded; one with content is discarded only when
    `discardPrevious` is true (Don't save), and otherwise shelved."""
    launch(state)
    empty = Path(client.get("/project", headers=AUTH).json()["folder"])
    r = client.post("/project/untitled", headers=AUTH)
    assert r.status_code == 200, r.text
    assert not empty.exists(), "an empty untitled project does not pile up"

    # With content, default shelves the previous untitled project.
    import_one(client, tmp_path)
    with_content = Path(client.get("/project", headers=AUTH).json()["folder"])
    r = client.post("/project/untitled", headers=AUTH)
    assert r.status_code == 200, r.text
    assert (with_content / store.PROJECT_FILE).is_file()

    # With content and discardPrevious=True (Don't save), the previous untitled project is discarded.
    import_one(client, tmp_path)
    view = client.get("/project", headers=AUTH).json()
    discarded = Path(view["folder"])
    confirmed = {**AUTH, "X-Project-Revision": str(view["revision"])}
    r = client.post("/project/untitled", json={"discardPrevious": True}, headers=confirmed)
    assert r.status_code == 200, r.text
    assert not discarded.exists()
    assert Path(r.json()["folder"]) != discarded


def test_save_as_runs_outside_lock_skips_cache_and_emits_progress(
    client: TestClient,
    state: CoreState,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """copy-only Save as runs outside state.lock, skips cache/, refuses concurrent writes,
    allows concurrent reads (/project, /img), keeps source marked saved, and emits progress events."""
    launch(state)
    import_one(client, tmp_path)
    view = client.get("/project", headers=AUTH).json()
    source = Path(view["folder"]).resolve()
    cut_id = view["project"]["cuts"][0]["id"]
    # Populate cache/thumbs/ and runs/ so we can verify cache/ files are skipped while runs/ is copied.
    assert client.get(f"/img/cut/{cut_id}?w=20", headers=AUTH).status_code == 200
    (source / "cache" / "thumbs").mkdir(parents=True, exist_ok=True)
    (source / "cache" / "thumbs" / "cached.jpg").write_bytes(b"thumb-bytes")
    (source / "runs" / "r1").mkdir(parents=True)
    (source / "runs" / "r1" / "out.txt").write_text("render-data", encoding="utf-8")

    target = tmp_path / "saved" / "copied"

    events: list[dict[str, Any]] = []
    real_publish = state.events.publish

    def record_publish(event: dict[str, Any]) -> None:
        events.append(event)
        real_publish(event)

    monkeypatch.setattr(state.events, "publish", record_publish)

    entered = threading.Event()
    release = threading.Event()
    real_copy_file = untitled._copy_file_chunked

    def slow_copy_file(src: Path, dst: Path, **kwargs: Any) -> int:
        if not entered.is_set():
            entered.set()
            assert release.wait(timeout=10.0), "timed out waiting for test to release copy"
        return real_copy_file(src, dst, **kwargs)

    monkeypatch.setattr(untitled, "_copy_file_chunked", slow_copy_file)

    result_box: dict[str, Any] = {}

    def run_save_as() -> None:
        result_box["response"] = client.post(
            "/project/save-as",
            json={"folder": str(source), "target": str(target)},
            headers=AUTH,
        )

    worker = threading.Thread(target=run_save_as)
    worker.start()
    try:
        assert entered.wait(timeout=5.0), "Save as did not enter copy"
        # Reads must succeed immediately without blocking on state.lock.
        read_project = client.get("/project", headers=AUTH)
        assert read_project.status_code == 200, read_project.text
        assert Path(read_project.json()["folder"]).resolve() == source
        read_img = client.get(f"/img/cut/{cut_id}?w=20", headers=AUTH)
        assert read_img.status_code == 200

        # Mutations and project switches must be refused with 409 ProjectSavingError.
        mut = client.post("/cuts/delete", json={"ids": [cut_id]}, headers=AUTH)
        assert mut.status_code == 409
        assert mut.json()["error"]["type"] == "ProjectSavingError"

        close_resp = client.post("/project/close", headers=AUTH)
        assert close_resp.status_code == 409
        assert close_resp.json()["error"]["type"] == "ProjectSavingError"

        second_save = client.post(
            "/project/save-as",
            json={"folder": str(source), "target": str(tmp_path / "other")},
            headers=AUTH,
        )
        assert second_save.status_code == 409
        assert second_save.json()["error"]["type"] == "ProjectSavingError"
    finally:
        release.set()
        worker.join(timeout=10.0)
        assert not worker.is_alive(), "Save as thread did not finish"

    resp = result_box["response"]
    assert resp.status_code == 200, resp.text
    assert Path(resp.json()["folder"]).resolve() == target.resolve()
    assert source.is_dir(), "original untitled folder must stay intact on disk"
    assert untitled.is_saved(source), "original untitled folder must be marked saved"
    assert not (target / "cache" / "thumbs" / "cached.jpg").exists(), (
        "cache/ files must be skipped during Save as copy"
    )
    assert [p for p in (target / "cache").rglob("*") if p.is_file()] == []
    assert (target / "runs" / "r1" / "out.txt").read_text(encoding="utf-8") == "render-data"
    assert state.is_saving is False

    progress_events = [e for e in events if e.get("type") == "project.save_progress"]
    assert any(e["active"] is True and e["total"] > 0 and e["done"] == e["total"] for e in progress_events)
    assert progress_events[-1]["active"] is False


def test_save_as_keeps_original_project_when_open_fails_after_copy(
    client: TestClient,
    state: CoreState,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """if store.open_project fails after copy, source was never moved or deleted so the
    core stays seamlessly on source with images and mutations working, and target is not deleted."""
    launch(state)
    import_one(client, tmp_path)
    view = client.get("/project", headers=AUTH).json()
    source = Path(view["folder"]).resolve()
    cut_id = view["project"]["cuts"][0]["id"]
    target = tmp_path / "saved" / "broken-copy-open"

    real_open = store.open_project

    def failing_open(folder: Path) -> store.OpenProject:
        if Path(folder).resolve() == target.resolve():
            raise CorruptProjectError("simulated open failure after copy")
        return real_open(folder)

    monkeypatch.setattr(store, "open_project", failing_open)

    resp = client.post("/project/save-as", json={"folder": str(source), "target": str(target)}, headers=AUTH)
    assert resp.status_code == 422
    assert state.is_saving is False
    assert (source / store.PROJECT_FILE).is_file()
    assert not untitled.is_saved(source)
    assert (target / store.PROJECT_FILE).is_file(), "failed target copy is kept intact, never deleted"
    assert not untitled.save_as_journal_path().exists()

    # The core stays on the intact original untitled project.
    after = client.get("/project", headers=AUTH)
    assert after.status_code == 200
    assert Path(after.json()["folder"]).resolve() == source
    assert after.json()["untitled"] is True
    assert client.get(f"/img/cut/{cut_id}?w=20", headers=AUTH).status_code == 200
    assert client.post("/cuts/duplicate", json={"ids": [cut_id]}, headers=AUTH).status_code == 200


class _SimulatedCrash(BaseException):
    """Simulates a hard process kill (SIGKILL) that bypasses normal `except Exception` / `except OSError`."""


def _make_client(state: CoreState) -> TestClient:
    """Create a standalone TestClient whose portal may be aborted by `_SimulatedCrash`."""
    return TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state))


@pytest.mark.parametrize("restart_mode", ["reopen_source", "reopen_target", "cold"])
def test_save_as_crash_after_publish_before_commit_recovers_target_and_marks_source_saved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    restart_mode: str,
) -> None:
    """a crash right after atomic publish rename and before commit recovers `target`,
    marks `source` as saved without deleting `source`, records `target` in Recent, and prevents
    `source` from reopening on subsequent cold launches."""
    state = CoreState()
    c1 = _make_client(state)
    older = saved_project(c1, tmp_path / "older")
    assert c1.post("/project/untitled", headers=AUTH).status_code == 200
    import_one(c1, tmp_path)
    source = Path(c1.get("/project", headers=AUTH).json()["folder"]).resolve()
    target = tmp_path / "saved" / "after-publish-crash"

    real_open = store.open_project

    def crash_on_target_open(folder: Path) -> store.OpenProject:
        if Path(folder).resolve() == target.resolve():
            raise _SimulatedCrash("killed after publish rename, before open/commit")
        return real_open(folder)

    monkeypatch.setattr(store, "open_project", crash_on_target_open)
    with pytest.raises(_SimulatedCrash):
        c1.post("/project/save-as", json={"folder": str(source), "target": str(target)}, headers=AUTH)
    monkeypatch.setattr(store, "open_project", real_open)

    assert (source / store.PROJECT_FILE).is_file(), "source must stay intact on disk"
    assert not untitled.is_saved(source), "crash occurred before mark_saved"
    assert (target / store.PROJECT_FILE).is_file()
    journal = untitled.read_save_as_journal()
    assert journal is not None and journal.state == "publishing"
    assert [r.folder for r in state.settings.get().recent_projects] == [older]

    reopen = (
        target if restart_mode == "reopen_target" else source if restart_mode == "reopen_source" else None
    )
    restarted = CoreState()
    _open_on_launch(restarted, reopen=reopen)
    assert source.is_dir(), "recovery must never delete the original untitled folder"
    assert untitled.is_saved(source), "recovery must mark the original untitled folder as saved"
    assert not untitled.save_as_journal_path().exists()
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), restarted)) as c:
        view = c.get("/project", headers=AUTH).json()
        assert Path(view["folder"]).resolve() == target.resolve()
        assert view["untitled"] is False
        assert len(view["project"]["cuts"]) == 1
        cut_id = view["project"]["cuts"][0]["id"]
        assert c.get(f"/img/cut/{cut_id}?w=20", headers=AUTH).status_code == 200
        assert recent(c)[0] == str(target.resolve())

    # A second cold launch opens target (not source) and still leaves source intact on disk.
    cold2 = CoreState()
    _open_on_launch(cold2)
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), cold2)) as c2:
        view2 = c2.get("/project", headers=AUTH).json()
        assert Path(view2["folder"]).resolve() == target.resolve()
    assert source.is_dir() and untitled.is_saved(source)


@pytest.mark.parametrize("restart_mode", ["reopen", "cold"])
def test_save_as_crash_mid_copy_leaves_target_clean_and_allows_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    restart_mode: str,
) -> None:
    """a crash mid-copy leaves `source` untouched and `target` absent; relaunch clears
    the journal without deleting staging, reopens `source`, and allows retrying Save as to `target`."""
    state = CoreState()
    launch(state)
    c1 = _make_client(state)
    import_one(c1, tmp_path)
    source = Path(c1.get("/project", headers=AUTH).json()["folder"]).resolve()
    target = tmp_path / "saved" / "mid-copy-crash"

    real_copy_file = untitled._copy_file_chunked
    copied = 0

    def crash_mid_copy(src: Path, dst: Path, **kwargs: Any) -> int:
        nonlocal copied
        result = real_copy_file(src, dst, **kwargs)
        copied += 1
        if copied == 1:
            raise _SimulatedCrash("killed mid Save as copy")
        return result

    monkeypatch.setattr(untitled, "_copy_file_chunked", crash_mid_copy)
    with pytest.raises(_SimulatedCrash):
        c1.post("/project/save-as", json={"folder": str(source), "target": str(target)}, headers=AUTH)
    monkeypatch.setattr(untitled, "_copy_file_chunked", real_copy_file)

    assert not target.exists(), "target must stay untouched while copying into sibling staging"
    assert (source / store.PROJECT_FILE).is_file(), "source must stay intact"
    journal = untitled.read_save_as_journal()
    assert journal is not None and journal.state == "staging"
    assert journal.staging is not None and journal.staging.is_dir()
    staging_dir = journal.staging

    restarted = CoreState()
    _open_on_launch(restarted, reopen=source if restart_mode == "reopen" else None)
    assert staging_dir.is_dir(), "startup recovery must not auto-delete staging folders"
    assert not untitled.save_as_journal_path().exists()
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), restarted)) as c:
        view = c.get("/project", headers=AUTH).json()
        assert Path(view["folder"]).resolve() == source
        assert view["untitled"] is True
        # Retrying Save as to the same target succeeds cleanly.
        retry = c.post("/project/save-as", json={"folder": str(source), "target": str(target)}, headers=AUTH)
        assert retry.status_code == 200, retry.text
        assert Path(retry.json()["folder"]).resolve() == target.resolve()
    assert source.is_dir() and untitled.is_saved(source)


@pytest.mark.parametrize("restart_mode", ["reopen", "cold"])
def test_save_as_crash_before_publish_rename_preserves_staging_and_reopens_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    restart_mode: str,
) -> None:
    """a crash after journaling `state == 'publishing'` and before `staging.rename(target)`
    sees staging still on disk, keeps staging and source intact, reopens source, and allows retry."""
    state = CoreState()
    launch(state)
    c1 = _make_client(state)
    import_one(c1, tmp_path)
    source = Path(c1.get("/project", headers=AUTH).json()["folder"]).resolve()
    target = tmp_path / "saved" / "before-publish-crash"

    real_rename = Path.rename

    def crash_on_publish_rename(self: Path, dst: Path | str) -> Path:
        if untitled.STAGING_PREFIX_TAG in self.name:
            raise _SimulatedCrash("killed right before publish rename")
        return real_rename(self, dst)

    monkeypatch.setattr(Path, "rename", crash_on_publish_rename)
    with pytest.raises(_SimulatedCrash):
        c1.post("/project/save-as", json={"folder": str(source), "target": str(target)}, headers=AUTH)
    monkeypatch.setattr(Path, "rename", real_rename)

    assert not target.exists()
    assert (source / store.PROJECT_FILE).is_file()
    journal = untitled.read_save_as_journal()
    assert journal is not None and journal.state == "publishing"
    assert journal.staging is not None and journal.staging.is_dir()
    staging_dir = journal.staging

    restarted = CoreState()
    _open_on_launch(restarted, reopen=source if restart_mode == "reopen" else None)
    assert staging_dir.is_dir(), "startup recovery must not auto-delete staging folders"
    assert not untitled.save_as_journal_path().exists()
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), restarted)) as c:
        view = c.get("/project", headers=AUTH).json()
        assert Path(view["folder"]).resolve() == source
        assert view["untitled"] is True
        retry = c.post("/project/save-as", json={"folder": str(source), "target": str(target)}, headers=AUTH)
        assert retry.status_code == 200, retry.text
        assert Path(retry.json()["folder"]).resolve() == target.resolve()


@pytest.mark.parametrize("restart_mode", ["reopen_target", "reopen_source", "cold"])
def test_save_as_crash_after_commit_before_mark_saved_recovers_target_and_marks_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    restart_mode: str,
) -> None:
    """a crash after relocating to `target` and before `mark_saved(source, target)`
    completes recovery by marking `source` saved (never deleting it) and opening `target`."""
    state = CoreState()
    launch(state)
    c1 = _make_client(state)
    import_one(c1, tmp_path)
    source = Path(c1.get("/project", headers=AUTH).json()["folder"]).resolve()
    target = tmp_path / "saved" / "after-commit-crash"

    real_mark_saved = untitled.mark_saved

    def crash_before_mark(folder: Path, dst: Path) -> None:
        raise _SimulatedCrash("killed before marking untitled source saved")

    monkeypatch.setattr(untitled, "mark_saved", crash_before_mark)
    with pytest.raises(_SimulatedCrash):
        c1.post("/project/save-as", json={"folder": str(source), "target": str(target)}, headers=AUTH)
    monkeypatch.setattr(untitled, "mark_saved", real_mark_saved)

    assert (source / store.PROJECT_FILE).is_file()
    assert not untitled.is_saved(source)
    assert (target / store.PROJECT_FILE).is_file()
    journal = untitled.read_save_as_journal()
    assert journal is not None and journal.state == "publishing"

    reopen = (
        target if restart_mode == "reopen_target" else source if restart_mode == "reopen_source" else None
    )
    restarted = CoreState()
    _open_on_launch(restarted, reopen=reopen)
    assert source.is_dir(), "recovery must never delete the original untitled folder"
    assert untitled.is_saved(source), "recovery must mark the original untitled folder as saved"
    assert not untitled.save_as_journal_path().exists()
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), restarted)) as c:
        view = c.get("/project", headers=AUTH).json()
        assert Path(view["folder"]).resolve() == target.resolve()
        assert view["untitled"] is False
        assert len(view["project"]["cuts"]) == 1
        assert recent(c)[0] == str(target.resolve())


def test_save_as_corrupt_journal_is_discarded_safely(tmp_path: Path) -> None:
    """a corrupt or unknown-version `save-as.json` is discarded without blocking startup."""
    path = untitled.save_as_journal_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    assert untitled.reconcile_save_as() is None
    assert not path.exists()

    path.write_text('{"version": 99, "source": "a", "target": "b", "state": "staging"}', encoding="utf-8")
    assert untitled.reconcile_save_as() is None
    assert not path.exists()


def test_save_as_and_startup_recovery_never_call_rmtree(
    client: TestClient,
    state: CoreState,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """neither Save as nor startup recovery calls `shutil.rmtree`."""

    def forbid_rmtree(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("Save as and startup recovery must never call shutil.rmtree")

    monkeypatch.setattr(shutil, "rmtree", forbid_rmtree)
    launch(state)
    import_one(client, tmp_path)
    source = Path(client.get("/project", headers=AUTH).json()["folder"]).resolve()
    target = tmp_path / "saved" / "no-rmtree"
    r = client.post("/project/save-as", json={"folder": str(source), "target": str(target)}, headers=AUTH)
    assert r.status_code == 200, r.text
    assert source.is_dir() and untitled.is_saved(source)

    restarted = CoreState()
    launch(restarted)
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), restarted)) as c2:
        assert Path(c2.get("/project", headers=AUTH).json()["folder"]).resolve() == target.resolve()


@pytest.mark.parametrize("v2_state", ["preparing_moved", "staging", "publishing", "committed"])
def test_upgrade_from_v2_journal_and_preserved_folders_starts_cleanly_without_deleting(
    tmp_path: Path,
    v2_state: str,
) -> None:
    """Follow-up to a PC upgraded from `v2-journal` with a normally-written v2 `save-as.json`,
    `<config>/save-as-preserved/` moved folders, `save-as-recovery.json`, or a leftover quarantine
    folder starts cleanly, never deletes any of those folders, and allows subsequent Save as."""
    import json

    from komadirector.settings import config_dir

    # Seed folders that v2-journal could have moved aside or left behind.
    preserved_dir = config_dir() / "save-as-preserved" / "20260101-000001-000000"
    preserved_op = store.create(preserved_dir)
    cuts.add_blank_cut(preserved_op)
    preserved_note = preserved_dir / "runs" / "kept-from-380.txt"
    preserved_note.parent.mkdir(parents=True, exist_ok=True)
    preserved_note.write_text("moved aside by v2-journal", encoding="utf-8")

    recovery_ledger = config_dir() / "save-as-recovery.json"
    recovery_ledger.write_text(
        json.dumps({"version": 2, "entries": [{"preserved": [str(preserved_dir)]}]}),
        encoding="utf-8",
    )

    # Both a generic hidden brand tag and the current tag are preserved untouched.
    quarantine_notes = [
        untitled.root() / f".20260101-000002-000000.{tag}-discarding-deadbeef" / "keep.txt"
        for tag in ("example-app", "komadirector")
    ]
    for quarantine_note in quarantine_notes:
        quarantine_note.parent.mkdir(parents=True, exist_ok=True)
        quarantine_note.write_text("quarantined by v2-journal", encoding="utf-8")

    source_op = untitled.create()
    source = source_op.folder.resolve()
    target = (tmp_path / "saved" / f"from-v2-{v2_state}").resolve()
    staging_dir: Path | None = None

    if v2_state == "preparing_moved":
        # Same-drive move completed before crash: source was moved to target.
        target.parent.mkdir(parents=True, exist_ok=True)
        source.rename(target)
        journal_state = "preparing"
    elif v2_state in ("staging", "publishing"):
        staging_dir = target.parent / f".{target.name}{untitled.STAGING_PREFIX_TAG}aabbccdd"
        staging_dir.mkdir(parents=True, exist_ok=True)
        (staging_dir / "partial.txt").write_text("partial staged copy", encoding="utf-8")
        journal_state = v2_state
    else:
        # Cross-drive committed: both source and target exist on disk.
        shutil.copytree(source, target)
        journal_state = "committed"

    journal_path = untitled.save_as_journal_path()
    journal_path.parent.mkdir(parents=True, exist_ok=True)
    journal_path.write_text(
        json.dumps(
            {
                "version": 2,
                "source": str(source),
                "target": str(target),
                "staging": str(staging_dir) if staging_dir is not None else None,
                "movedPath": str(preserved_dir),
                "state": journal_state,
                "operationId": "op-from-v2-journal",
                "sourceIdentity": [1, 2],
                "targetIdentity": [1, 3],
                "sourceProjectHash": "a" * 64,
            }
        ),
        encoding="utf-8",
    )

    restarted = CoreState()
    _open_on_launch(restarted)

    assert not journal_path.exists(), "v2 journal must be cleared after upgrade reconciliation"
    assert preserved_note.read_text(encoding="utf-8") == "moved aside by v2-journal"
    assert recovery_ledger.is_file()
    for quarantine_note in quarantine_notes:
        assert quarantine_note.read_text(encoding="utf-8") == "quarantined by v2-journal"
    if staging_dir is not None:
        assert (staging_dir / "partial.txt").is_file(), "staging from v2 must not be deleted"

    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), restarted)) as c:
        view = c.get("/project", headers=AUTH).json()
        if v2_state in ("preparing_moved", "committed"):
            assert Path(view["folder"]).resolve() == target
            assert view["untitled"] is False
            if v2_state == "committed":
                assert source.is_dir() and untitled.is_saved(source)
        else:
            assert Path(view["folder"]).resolve() == source
            assert view["untitled"] is True
            # Subsequent Save as works cleanly and is not blocked by the upgraded v2 journal.
            retry = c.post(
                "/project/save-as",
                json={"folder": str(source), "target": str(target)},
                headers=AUTH,
            )
            assert retry.status_code == 200, retry.text
            assert Path(retry.json()["folder"]).resolve() == target


@pytest.mark.parametrize("trigger", ["new", "open"])
def test_v2_protected_and_extra_file_empty_untitled_not_discarded_on_switch(
    tmp_path: Path,
    trigger: str,
) -> None:
    """review an empty-model Untitled folder protected by's `save-as-recovery.json`
    (or holding extra user files on disk) must NEVER be silently discarded on New or Open."""
    import json

    from komadirector.settings import config_dir

    # Case A: v2 journal + save-as-recovery.json protecting an Untitled folder inside untitled/
    # whose project.json model is empty, holding a unique user file, with no Recent saved projects.
    protected_op = untitled.create()
    protected_folder = protected_op.folder.resolve()
    protected_file = protected_folder / "runs" / "from-v2-recovery.txt"
    protected_file.parent.mkdir(parents=True, exist_ok=True)
    protected_file.write_text("unique user file protected by", encoding="utf-8")
    assert untitled.has_content(protected_op.project) is False

    (config_dir() / "save-as-recovery.json").write_text(
        json.dumps(
            {
                "version": 2,
                "entries": [
                    {
                        "recordedAt": "2026-12-22T00:00:00Z",
                        "reason": "staging_ambiguous",
                        "state": "publishing",
                        "source": str(protected_folder),
                        "target": str(tmp_path / "unused-target"),
                        "preserved": [str(protected_folder)],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    untitled.save_as_journal_path().write_text(
        json.dumps(
            {
                "version": 2,
                "source": str(protected_folder),
                "target": str(tmp_path / "unused-target"),
                "staging": None,
                "state": "staging",
                "operationId": "op-v2-protect-untitled",
            }
        ),
        encoding="utf-8",
    )

    saved_target = tmp_path / "other-saved"
    if trigger == "open":
        store.create(saved_target)

    state = CoreState()
    _open_on_launch(state)
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state)) as c:
        if trigger == "new":
            r = c.post("/project/untitled", headers=AUTH)
        else:
            r = c.post("/project/open", json={"folder": str(saved_target)}, headers=AUTH)
        assert r.status_code == 200, r.text

    assert protected_folder.is_dir(), "v2-protected Untitled folder must not be silently discarded"
    assert protected_file.read_text(encoding="utf-8") == "unique user file protected by"

    # Case B: Even without save-as-recovery.json, an open empty-model Untitled holding extra user
    # files on disk must NOT be silently discarded on New or Open.
    extra_op = untitled.create()
    extra_folder = extra_op.folder.resolve()
    extra_file = extra_folder / "runs" / "user-notes.txt"
    extra_file.parent.mkdir(parents=True, exist_ok=True)
    extra_file.write_text("do not auto-delete me", encoding="utf-8")

    state2 = CoreState()
    state2.set_project(extra_op)
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state2)) as c2:
        if trigger == "new":
            r2 = c2.post("/project/untitled", headers=AUTH)
        else:
            r2 = c2.post("/project/open", json={"folder": str(saved_target)}, headers=AUTH)
        assert r2.status_code == 200, r2.text

    assert extra_folder.is_dir(), "Untitled folder with extra user files must not be silently discarded"
    assert extra_file.read_text(encoding="utf-8") == "do not auto-delete me"


def test_save_as_fails_when_subdirectory_cannot_be_read_and_keeps_source(
    client: TestClient,
    state: CoreState,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """review if a subdirectory cannot be listed during `os.walk`, Save as must fail
    instead of silently skipping it and reporting success with a partial copy."""
    import os as os_mod

    launch(state)
    import_one(client, tmp_path)
    source = Path(client.get("/project", headers=AUTH).json()["folder"]).resolve()
    unreadable_dir = source / "cuts" / "unreadable"
    unreadable_dir.mkdir(parents=True, exist_ok=True)
    (unreadable_dir / "missing.png").write_bytes(b"secret-cut")
    target = tmp_path / "saved" / "partial-blocked"

    real_walk = os_mod.walk

    def walk_with_unreadable(top: Any, *args: Any, **kwargs: Any) -> Any:
        onerror = kwargs.get("onerror")
        for root_dir, dirnames, filenames in real_walk(top, *args, **kwargs):
            if Path(root_dir).resolve() == unreadable_dir.resolve():
                if onerror is not None:
                    onerror(PermissionError(13, "Access is denied", str(unreadable_dir)))
                continue
            yield root_dir, dirnames, filenames

    monkeypatch.setattr(os_mod, "walk", walk_with_unreadable)
    resp = client.post("/project/save-as", json={"folder": str(source), "target": str(target)}, headers=AUTH)
    assert resp.status_code == 400, f"expected 400 on unreadable subdir, got {resp.status_code}: {resp.text}"
    assert not target.exists(), "partial copy must never be published to target"
    assert source.is_dir() and not untitled.is_saved(source)
    assert state.is_saving is False


@pytest.mark.parametrize(
    ("exc", "expected_text"),
    [
        (PermissionError(13, "Access is denied"), "Access is denied"),
        (OSError(28, "No space left on device"), "No space left on device"),
    ],
)
def test_save_as_staging_creation_failure_returns_400_with_cause_not_500(
    state: CoreState,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exc: OSError,
    expected_text: str,
) -> None:
    """review staging folder creation failure (permission denied, disk full) must
    return HTTP 400 `ProjectError` with the underlying cause, not a generic HTTP 500."""
    launch(state)
    with TestClient(
        create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state),
        raise_server_exceptions=False,
    ) as c:
        import_one(c, tmp_path)
        source = Path(c.get("/project", headers=AUTH).json()["folder"]).resolve()
        target = tmp_path / "saved" / "staging-fail"

        def fail_staging(_target: Path) -> Path:
            raise exc

        monkeypatch.setattr(untitled, "_staging_path", fail_staging)
        resp = c.post("/project/save-as", json={"folder": str(source), "target": str(target)}, headers=AUTH)
        assert resp.status_code == 400, f"expected 400 with cause, got {resp.status_code}: {resp.text}"
        body = resp.json()["error"]
        assert body["type"] == "ProjectError"
        assert expected_text in body["message"]
        assert not target.exists()
        assert source.is_dir() and not untitled.is_saved(source)
        assert state.is_saving is False


@pytest.mark.parametrize("has_recent", [False, True])
def test_empty_newer_untitled_after_crash_does_not_hide_older_untitled_with_content(
    tmp_path: Path,
    has_recent: bool,
) -> None:
    """review if a brand-new empty Untitled U2 is created after an older Untitled U1
    that holds user work and the app crashes, startup must reopen U1 (never letting U2 hide U1)."""
    first = CoreState()
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), first)) as c1:
        if has_recent:
            saved_project(c1, tmp_path / "last-saved")
        # Create U1 with real user work.
        r1 = c1.post("/project/untitled", headers=AUTH)
        assert r1.status_code == 200
        import_one(c1, tmp_path)
        u1 = Path(c1.get("/project", headers=AUTH).json()["folder"]).resolve()

        # Create newer empty U2 (shelves U1), then simulate immediate hard kill without close.
        time.sleep(0.01)
        r2 = c1.post("/project/untitled", headers=AUTH)
        assert r2.status_code == 200
        u2 = Path(c1.get("/project", headers=AUTH).json()["folder"]).resolve()
        assert u2.name > u1.name

    restarted = CoreState()
    _open_on_launch(restarted)
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), restarted)) as c2:
        view = c2.get("/project", headers=AUTH).json()
        assert Path(view["folder"]).resolve() == u1, "startup must reopen older U1 with content, not empty U2"
        assert view["untitled"] is True
        assert len(view["project"]["cuts"]) == 1
    assert not u2.exists(), "truly empty U2 is cleaned up on launch once U1 with content opens"


def test_save_as_mid_copy_enospc_cleans_only_own_staging_and_retry_succeeds(
    client: TestClient,
    state: CoreState,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """confirm review 3 consecutive ENOSPC failures during Save as must leave 0
    partial staging folders behind, never touch sibling/unrelated folders or symlink/junction
    targets, preserve the original untitled folder, and let a subsequent retry succeed."""
    import errno

    launch(state)
    import_one(client, tmp_path)
    source = Path(client.get("/project", headers=AUTH).json()["folder"]).resolve()
    saved_parent = tmp_path / "saved"
    saved_parent.mkdir(parents=True, exist_ok=True)
    target = saved_parent / "ep01"

    # Unrelated sibling folders that must never be touched: another save's staging and similar name.
    other_staging = saved_parent / f".ep01{untitled.STAGING_PREFIX_TAG}other999"
    other_staging.mkdir()
    (other_staging / "keep.txt").write_text("from another save", encoding="utf-8")
    similar_sibling = saved_parent / ".ep01-similar"
    similar_sibling.mkdir()
    (similar_sibling / "keep.txt").write_text("similar name", encoding="utf-8")

    # External folder that a link/junction inside staging points to (must never be deleted).
    outside = tmp_path / "outside-secret"
    outside.mkdir()
    (outside / "precious.txt").write_text("must not be followed", encoding="utf-8")

    real_copy_file = untitled._copy_file_chunked
    fail_copy = True
    verified_links = 0

    def enospc_after_one_file(src: Path, dst: Path, **kwargs: Any) -> int:
        nonlocal fail_copy, verified_links
        if fail_copy:
            dst_path = Path(dst)
            # Write one partial file and plant a symlink/junction inside staging before ENOSPC.
            real_copy_file(src, dst_path, **kwargs)
            staging_root = dst_path
            while staging_root.parent != saved_parent and staging_root.parent != staging_root:
                staging_root = staging_root.parent
            link_path = staging_root / "outside-link"
            if sys.platform == "win32":
                if not link_path.exists():
                    import _winapi

                    _winapi.CreateJunction(str(outside), str(link_path))
                assert link_path.is_junction(), f"expected Windows junction at {link_path}"
                assert link_path.resolve() == outside.resolve()
            else:
                if not link_path.exists():
                    link_path.symlink_to(outside, target_is_directory=True)
                assert link_path.is_symlink(), f"expected symlink at {link_path}"
                assert link_path.resolve() == outside.resolve()
            verified_links += 1
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_copy_file(src, dst, **kwargs)

    monkeypatch.setattr(untitled, "_copy_file_chunked", enospc_after_one_file)

    for attempt in range(1, 4):
        resp = client.post(
            "/project/save-as", json={"folder": str(source), "target": str(target)}, headers=AUTH
        )
        assert resp.status_code == 400
        assert "No space left on device" in resp.json()["error"]["message"]
        assert verified_links == attempt, f"expected verified link on attempt {attempt}, got {verified_links}"

    remaining_stagings = [
        p for p in saved_parent.iterdir() if untitled.STAGING_PREFIX_TAG in p.name and p != other_staging
    ]
    assert remaining_stagings == [], f"failed copies left staging folders behind: {remaining_stagings}"
    assert not target.exists()
    assert (other_staging / "keep.txt").read_text(encoding="utf-8") == "from another save"
    assert (similar_sibling / "keep.txt").read_text(encoding="utf-8") == "similar name"
    assert (outside / "precious.txt").read_text(encoding="utf-8") == "must not be followed"
    assert source.is_dir() and (source / store.PROJECT_FILE).is_file() and not untitled.is_saved(source)

    # Retry without ENOSPC succeeds cleanly.
    fail_copy = False
    ok = client.post("/project/save-as", json={"folder": str(source), "target": str(target)}, headers=AUTH)
    assert ok.status_code == 200, ok.text
    assert Path(ok.json()["folder"]).resolve() == target.resolve()
    assert source.is_dir() and untitled.is_saved(source)


def test_save_as_staging_cleanup_failure_reports_original_error_and_leftover_path(
    client: TestClient,
    state: CoreState,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """confirm review if removing the failed Save as staging folder also fails,
    Save as reports the original save error and includes the leftover staging path in error & log."""
    import errno
    import logging

    launch(state)
    import_one(client, tmp_path)
    source = Path(client.get("/project", headers=AUTH).json()["folder"]).resolve()
    target = tmp_path / "saved" / "cleanup-fail"

    def fail_copy(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(untitled, "_copy_file_chunked", fail_copy)
    monkeypatch.setattr(
        untitled, "_remove_owned_staging", lambda _p, _id: (False, PermissionError(13, "locked"))
    )

    with caplog.at_level(logging.WARNING, logger="komadirector.project.untitled"):
        resp = client.post(
            "/project/save-as", json={"folder": str(source), "target": str(target)}, headers=AUTH
        )

    assert resp.status_code == 400
    msg = resp.json()["error"]["message"]
    assert "No space left on device" in msg
    leftovers = [p for p in target.parent.iterdir() if untitled.STAGING_PREFIX_TAG in p.name]
    assert len(leftovers) == 1
    assert str(leftovers[0]) in msg, f"leftover staging path must appear in error message: {msg}"
    assert any(leftovers[0].name in rec.getMessage() for rec in caplog.records)
    assert source.is_dir() and not untitled.is_saved(source)


def test_launch_new_quit_cycle_does_not_accumulate_empty_untitled_folders(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """confirm review repeating (launch -> New -> quit) 4 times with a saved project
    in Recent must leave at most 1 empty untitled folder (not 4), while never deleting protected,
    user-file, content-bearing, or in-use untitled folders, and surviving cleanup failures."""
    # Seed a saved project in Recent.
    seed_state = CoreState()
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), seed_state)) as c0:
        last = saved_project(c0, tmp_path / "saved-recent")

    # Seed an untitled folder with user files, one protected by's legacy recovery ledger,
    # and one with cuts (all three must survive every launch cleanup).
    import json

    from komadirector.settings import config_dir

    extra_op = untitled.create()
    extra_folder = extra_op.folder.resolve()
    extra_note = extra_folder / "runs" / "user-note.txt"
    extra_note.parent.mkdir(parents=True, exist_ok=True)
    extra_note.write_text("keep user file", encoding="utf-8")

    protected_op = untitled.create()
    protected_folder = protected_op.folder.resolve()
    (config_dir() / untitled.SAVE_AS_RECOVERY_FILE).write_text(
        json.dumps({"version": 2, "entries": [{"preserved": [str(protected_folder)]}]}),
        encoding="utf-8",
    )

    with_cuts_state = CoreState()
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), with_cuts_state)) as cc:
        assert cc.post("/project/untitled", headers=AUTH).status_code == 200
        import_one(cc, tmp_path)
        cuts_folder = Path(cc.get("/project", headers=AUTH).json()["folder"]).resolve()
    # Mark cuts_folder as saved? No: test unsaved cuts_folder separately after the 4-cycle check so
    # it doesn't win over `last` during the 4 cycles! Move cuts_folder check right after the 4 cycles.
    untitled.mark_saved(cuts_folder, tmp_path / "saved-recent")

    # Repeat (Launch -> New -> Quit) 4 times.
    for _ in range(4):
        time.sleep(0.01)
        st = CoreState()
        _open_on_launch(st)
        with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), st)) as c:
            assert Path(c.get("/project", headers=AUTH).json()["folder"]).resolve() == Path(last).resolve()
            r = c.post("/project/untitled", headers=AUTH)
            assert r.status_code == 200
            # Quit while the brand-new empty Untitled is still open (TestClient exit runs shutdown).

    kept_special = {extra_folder, protected_folder, cuts_folder}
    remaining = [p for p in untitled.root().iterdir() if p.is_dir() and p.resolve() not in kept_special]
    assert len(remaining) == 1, f"expected 1 empty untitled folder after 4 cycles, found {len(remaining)}"
    assert extra_note.read_text(encoding="utf-8") == "keep user file"
    assert protected_folder.is_dir(), "legacy save-as-recovery.json protected untitled must stay"
    assert cuts_folder.is_dir(), "saved original untitled with cuts must stay"

    # Unsaved untitled with cuts also stays on launch (and wins over last).
    (cuts_folder / untitled.SAVED_MARKER_FILE).unlink()
    reopen_cuts = CoreState()
    _open_on_launch(reopen_cuts)
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), reopen_cuts)) as c_cuts:
        assert Path(c_cuts.get("/project", headers=AUTH).json()["folder"]).resolve() == cuts_folder
    assert cuts_folder.is_dir()
    untitled.mark_saved(cuts_folder, tmp_path / "saved-recent")

    # A second live instance holding an empty untitled folder must NOT have its folder deleted
    # when another instance launches.
    live_state = CoreState()
    live_op = untitled.create()
    live_folder = live_op.folder.resolve()
    live_state.set_project(live_op)
    try:
        other_state = CoreState()
        _open_on_launch(other_state)
        assert live_folder.is_dir(), "empty untitled folder used by another running instance must stay"
    finally:
        live_state.shutdown()

    # After the live instance exits, cleanup failure on an empty untitled folder must not block launch.
    def fail_detach(*_args: Any, **_kwargs: Any) -> Any:
        raise ProjectError("simulated cleanup failure")

    monkeypatch.setattr(untitled, "detach", fail_detach)
    resilient = CoreState()
    _open_on_launch(resilient)
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), resilient)) as c_ok:
        assert Path(c_ok.get("/project", headers=AUTH).json()["folder"]).resolve() == Path(last).resolve()


def kept_folders(client: TestClient) -> list[Path]:
    r = client.get("/project/untitled/kept", headers=AUTH)
    assert r.status_code == 200, r.text
    return [Path(p["folder"]) for p in r.json()["projects"]]


def new_untitled(client: TestClient) -> Path:
    r = client.post("/project/untitled", headers=AUTH)
    assert r.status_code == 200, r.text
    return Path(r.json()["folder"])


def test_every_kept_untitled_project_is_listed_and_can_be_opened(client: TestClient, tmp_path: Path) -> None:
    """launch opens one of them; the others had no way back in the app."""
    u1 = new_untitled(client)
    import_one(client, tmp_path)
    assert kept_folders(client) == []  # the open project is not one that was left
    u2 = new_untitled(client)
    import_one(client, tmp_path)
    saved_project(client, tmp_path / "saved")
    os.utime(u1 / "project.json", (2_000_000_000, 2_000_000_000))
    assert kept_folders(client) == [u1, u2]  # last changed first, whatever their names say

    body = client.get("/project/untitled/kept", headers=AUTH).json()["projects"][0]
    assert body == {"folder": str(u1), "modified": 2_000_000_000, "cuts": 1}

    # Also with no project open, and after a restart, where launch opens the newest.
    client.post("/project/close", headers=AUTH).raise_for_status()
    assert kept_folders(client) == [u1, u2]
    again = CoreState()
    _open_on_launch(again)
    with TestClient(create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), again)) as c2:
        assert Path(c2.get("/project", headers=AUTH).json()["folder"]) == u2
        assert kept_folders(c2) == [u1]
        c2.post("/project/open", json={"folder": str(u1)}, headers=AUTH).raise_for_status()
        assert kept_folders(c2) == [u2]


def test_only_unsaved_work_that_opens_is_listed_and_nothing_is_changed(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved = new_untitled(client)
    import_one(client, tmp_path)
    client.post(
        "/project/save-as", json={"folder": str(saved), "target": str(tmp_path / "ep")}, headers=AUTH
    ).raise_for_status()
    damaged = new_untitled(client)
    import_one(client, tmp_path)
    used = new_untitled(client)
    import_one(client, tmp_path)
    empty = new_untitled(client)
    (empty / "note.txt").write_text("a file of the user's, but no work in the project", encoding="utf-8")
    saved_project(client, tmp_path / "other")
    (damaged / "project.json").write_text("{", encoding="utf-8")
    monkeypatch.setattr(untitled, "is_folder_in_use", lambda folder: Path(folder) == used)

    def files() -> dict[Path, int]:
        return {p: p.stat().st_mtime_ns for p in untitled.root().rglob("*")}

    before = files()
    assert empty.is_dir()
    assert kept_folders(client) == []
    assert files() == before
    monkeypatch.undo()


def test_the_project_just_left_is_listed_while_its_lock_is_still_held(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """review: a switch tells the UI before it lets go of the last folder's in-use lock. A list read
    in between took this core's own lock for another app's and left out the project just left."""
    u1 = new_untitled(client)
    import_one(client, tmp_path)
    u2 = new_untitled(client)
    import_one(client, tmp_path)
    release = untitled.UntitledFolderLock.release
    seen: list[list[Path]] = []

    def list_first(lock: untitled.UntitledFolderLock) -> None:
        seen.append(kept_folders(client))
        release(lock)

    with monkeypatch.context() as patch:
        patch.setattr(untitled.UntitledFolderLock, "release", list_first)
        client.post("/project/open", json={"folder": str(u1)}, headers=AUTH).raise_for_status()
    assert seen == [[u2]]  # the one just left, and not the one now open
    assert kept_folders(client) == [u2]

    # A lock that is not this core's still means another app has it open.
    other = untitled.acquire_folder_lock(u2)
    assert other is not None
    try:
        assert kept_folders(client) == []
    finally:
        other.release()


def test_a_badly_damaged_project_does_not_hide_the_others(client: TestClient, tmp_path: Path) -> None:
    """a file that fails outside the project's own errors failed the whole list."""
    good = new_untitled(client)
    import_one(client, tmp_path)
    saved_project(client, tmp_path / "saved")
    damaged = untitled.root() / "20260101-000000-000000"
    damaged.mkdir()
    (damaged / "project.json").write_text('{"version": 1, "gaps": [1, 2]}', encoding="utf-8")
    with pytest.raises((TypeError, AttributeError)):  # not a ProjectError
        store.open_project(damaged)
    assert kept_folders(client) == [good]


def test_the_kept_list_is_not_for_the_assistant() -> None:
    from komadirector.assistant import ASSISTANT_ROUTES

    assert ("GET", "/project/untitled/kept") not in ASSISTANT_ROUTES


def test_save_as_large_file_streams_progress_and_honors_cancel_and_no_overwrite(tmp_path: Path) -> None:
    """(b): a large file streams mid-file progress, checks cancel mid-file, and refuses overwrite."""
    src = tmp_path / "src"
    src.mkdir()
    payload = bytes(range(256)) * 1024  # 256 KiB (4 x 64 KiB chunks)
    (src / "large.bin").write_bytes(payload)

    dst = tmp_path / "dst"
    seen: list[untitled.SaveAsProgress] = []
    untitled._copy_project_tree(
        src,
        dst,
        on_progress=seen.append,
        chunk_size=64 * 1024,
        progress_interval=0.0,
        chunked_min_bytes=0,
    )
    mid_file = [p for p in seen if p.done == 0 and 0 < p.copied_bytes < p.total_bytes]
    assert len(mid_file) >= 3
    assert [p.copied_bytes for p in mid_file] == sorted(p.copied_bytes for p in mid_file)
    assert (dst / "large.bin").read_bytes() == payload

    # Cancel mid-file: stops after the first chunk and removes the partial destination file.
    dst_cancel = tmp_path / "dst_cancel"
    stop = False

    def stop_on_first_chunk(progress: untitled.SaveAsProgress) -> None:
        nonlocal stop
        if progress.copied_bytes > 0:
            stop = True

    with pytest.raises(InterruptedError):
        untitled._copy_project_tree(
            src,
            dst_cancel,
            on_progress=stop_on_first_chunk,
            should_stop=lambda: stop,
            chunk_size=64 * 1024,
            progress_interval=0.0,
            chunked_min_bytes=0,
        )
    assert not (dst_cancel / "large.bin").exists()

    # Refuses to overwrite an existing destination file and leaves its original content untouched.
    dst_existing = tmp_path / "dst_existing"
    dst_existing.mkdir()
    (dst_existing / "large.bin").write_bytes(b"keep-me")
    with pytest.raises(FileExistsError):
        untitled._copy_project_tree(
            src, dst_existing, chunk_size=64 * 1024, progress_interval=0.0, chunked_min_bytes=0
        )
    assert (dst_existing / "large.bin").read_bytes() == b"keep-me"


@pytest.mark.parametrize("mutation", ["grow", "shrink"])
def test_save_as_chunked_copy_fails_on_size_mismatch_and_cleans_target(tmp_path: Path, mutation: str) -> None:
    """B2: completeness check fails when the source grows or shrinks mid-copy, leaving no target."""
    src = tmp_path / f"src_{mutation}.bin"
    dst = tmp_path / f"dst_{mutation}.bin"
    src.write_bytes(b"a" * (128 * 1024))
    mutated = False

    def mutate_on_first_chunk(_written: int) -> None:
        nonlocal mutated
        if mutated:
            return
        mutated = True
        if mutation == "grow":
            with src.open("ab") as f:
                f.write(b"b" * 4096)
        else:
            with src.open("r+b") as f:
                f.truncate(64 * 1024)

    with pytest.raises(OSError, match="incomplete copy"):
        untitled._copy_file_chunked(
            src,
            dst,
            buf=bytearray(32 * 1024),
            on_chunk=mutate_on_first_chunk,
            chunked_min_bytes=0,
        )
    assert not dst.exists(), "partial destination file must be removed on incomplete copy"


def test_save_as_chunked_copy_preserves_modified_time(tmp_path: Path) -> None:
    """B2: chunked copy preserves the file's modified time via shutil.copystat."""
    src = tmp_path / "timed.bin"
    dst = tmp_path / "timed_copy.bin"
    src.write_bytes(b"t" * (128 * 1024))
    old_mtime = 1_600_000_000.0
    os.utime(src, (old_mtime, old_mtime))

    untitled._copy_file_chunked(src, dst, buf=bytearray(32 * 1024), chunked_min_bytes=0)
    assert abs(dst.stat().st_mtime - old_mtime) < 2.0


def test_save_as_threshold_uses_copy2_up_to_limit_and_chunks_above(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A1/A2/B2: files up to the limit use shutil.copy2; larger files stream in chunks."""
    src = tmp_path / "src"
    src.mkdir()
    small_payload = b"s" * (64 * 1024)
    large_payload = b"l" * (256 * 1024)
    (src / "small.bin").write_bytes(small_payload)
    (src / "large.bin").write_bytes(large_payload)

    copy2_calls: list[str] = []
    real_copy2 = shutil.copy2

    def spy_copy2(s: str | Path, d: str | Path, *, follow_symlinks: bool = True) -> Any:
        copy2_calls.append(Path(s).name)
        return real_copy2(s, d, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(shutil, "copy2", spy_copy2)

    dst = tmp_path / "dst"
    seen: list[untitled.SaveAsProgress] = []
    untitled._copy_project_tree(
        src,
        dst,
        on_progress=seen.append,
        chunk_size=64 * 1024,
        progress_interval=0.0,
        chunked_min_bytes=128 * 1024,
    )
    assert copy2_calls == ["small.bin"]
    assert (dst / "small.bin").read_bytes() == small_payload
    assert (dst / "large.bin").read_bytes() == large_payload
    # Large file emitted mid-file progress while small.bin used shutil.copy2.
    large_mid = [p for p in seen if p.done == 0 and 0 < p.copied_bytes < len(large_payload)]
    assert len(large_mid) >= 3


def test_save_as_copy2_path_checks_size_and_removes_partial_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """a truncated shutil.copy2 below the chunk threshold raises OSError, removes dst, and keeps src."""
    src = tmp_path / "src.bin"
    dst = tmp_path / "dst.bin"
    payload = b"p" * (64 * 1024)
    src.write_bytes(payload)

    def short_copy2(s: str | Path, d: str | Path, *, follow_symlinks: bool = True) -> Path:
        del s, follow_symlinks
        target = Path(d)
        target.write_bytes(payload[:1024])
        return target

    monkeypatch.setattr(shutil, "copy2", short_copy2)

    with pytest.raises(OSError, match="incomplete copy"):
        untitled._copy_file_chunked(src, dst, buf=bytearray(32 * 1024))
    assert not dst.exists(), "partial destination file must be removed after a short copy2"
    assert src.read_bytes() == payload


def test_save_as_ws_hello_reports_active_progress_and_clears_after_completion(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(a): connecting or reconnecting WebSocket during Save as receives saveProgress in hello."""
    folder = new_untitled(client)
    import_one(client, tmp_path)
    (folder / "large.bin").write_bytes(b"z" * (256 * 1024))
    opening = client.get("/project", headers=AUTH).json()["opening"]

    mid_reached = threading.Event()
    release = threading.Event()
    real_copy_tree = untitled._copy_project_tree

    def held_copy_tree(
        source: Path,
        target: Path,
        *,
        on_progress: Any = None,
        should_stop: Any = None,
        **_kw: Any,
    ) -> None:
        def wrapped_progress(progress: untitled.SaveAsProgress) -> None:
            if on_progress is not None:
                on_progress(progress)
            if 0 < progress.copied_bytes < progress.total_bytes and not mid_reached.is_set():
                mid_reached.set()
                assert release.wait(10.0), "test timed out releasing Save as"

        real_copy_tree(
            source,
            target,
            on_progress=wrapped_progress,
            should_stop=should_stop,
            chunk_size=64 * 1024,
            progress_interval=0.0,
            chunked_min_bytes=0,
        )

    monkeypatch.setattr(untitled, "_copy_project_tree", held_copy_tree)
    target = tmp_path / "saved-ws"
    result: dict[str, Any] = {}

    def run_save_as() -> None:
        result["response"] = client.post(
            "/project/save-as",
            json={"folder": str(folder), "target": str(target)},
            headers={**AUTH, "X-Project-Opening": opening},
        )

    worker = threading.Thread(target=run_save_as)
    worker.start()
    try:
        assert mid_reached.wait(5.0), "Save as did not reach mid-file progress"
        with client.websocket_connect(f"/events?token={TOKEN}") as ws:
            hello = ws.receive_json()
            assert hello["type"] == "hello"
            assert hello["opening"] == opening
            sp = hello.get("saveProgress")
            assert isinstance(sp, dict)
            assert sp["total"] >= 1
            assert 0 < sp["copiedBytes"] < sp["totalBytes"]

            release.set()
            inactive_seen = False
            for _ in range(50):
                ev = ws.receive_json()
                if ev.get("type") == "project.save_progress" and ev.get("active") is False:
                    inactive_seen = True
                    break
            assert inactive_seen, "expected final inactive project.save_progress event"
    finally:
        release.set()
        worker.join(10.0)

    assert result["response"].status_code == 200
    # After completion, a fresh connection receives hello without saveProgress.
    with client.websocket_connect(f"/events?token={TOKEN}") as ws:
        hello_after = ws.receive_json()
        assert hello_after["type"] == "hello"
        assert "saveProgress" not in hello_after


def test_save_as_allows_history_and_image_reads_and_refuses_writes(
    client: TestClient, state: CoreState, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(d): assistant history and image reads succeed during Save as while writes get 409."""
    from komadirector.assistant.history import ThreadRecord

    folder = new_untitled(client)
    import_one(client, tmp_path)
    proj = client.get("/project", headers=AUTH).json()
    opening = proj["opening"]
    cut_id = proj["project"]["cuts"][0]["id"]
    tid = "a" * 16
    history = state.assistant.history
    assert history is not None
    history.save(
        folder,
        ThreadRecord(
            id=tid,
            title="during save",
            agent="fake",
            command=["fake"],
            project=str(folder),
            created=1.0,
            updated=1.0,
            entries=[{"id": "e1", "kind": "user", "text": "hello"}],
        ),
    )

    entered = threading.Event()
    release = threading.Event()
    real_moc = untitled.move_or_copy

    def held_moc(*args: Any, **kwargs: Any) -> untitled.SaveAsResult:
        entered.set()
        assert release.wait(10.0), "test timed out releasing Save as"
        return real_moc(*args, **kwargs)

    monkeypatch.setattr(untitled, "move_or_copy", held_moc)
    target = tmp_path / "saved-reads"
    result: dict[str, Any] = {}
    hdrs = {**AUTH, "X-Project-Opening": opening}

    def run_save_as() -> None:
        result["response"] = client.post(
            "/project/save-as", json={"folder": str(folder), "target": str(target)}, headers=hdrs
        )

    worker = threading.Thread(target=run_save_as)
    worker.start()
    try:
        assert entered.wait(5.0)
        assert client.get("/assistant/threads", headers=hdrs).status_code == 200
        assert client.get(f"/assistant/threads/{tid}", headers=hdrs).status_code == 200
        assert client.get("/assistant/records", headers=hdrs).status_code == 200
        assert client.get(f"/img/cut/{cut_id}?token={TOKEN}&opening={opening}").status_code == 200
        del_r = client.delete(f"/assistant/threads/{tid}", headers=hdrs)
        assert del_r.status_code == 409
        assert del_r.json()["error"]["type"] == "ProjectSavingError"
        close_r = client.post("/project/close", headers=hdrs)
        assert close_r.status_code == 409
        assert close_r.json()["error"]["type"] == "ProjectSavingError"
    finally:
        release.set()
        worker.join(10.0)

    assert result["response"].status_code == 200
    assert (folder / untitled.SAVED_MARKER_FILE).is_file()


def _staged_copy_default_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Non-raw `"untitled.save_as: staged copy failed"` warning messages captured by `caplog`."""
    return [
        rec.getMessage()
        for rec in caplog.records
        if rec.levelno == logging.WARNING
        and not getattr(rec, "raw", False)
        and "untitled.save_as: staged copy failed" in rec.getMessage()
    ]


def _assert_no_paths_or_names(
    line: str,
    *,
    source: Path,
    target: Path,
    file_name: str,
    extra_secrets: tuple[str, ...] = (),
) -> None:
    """Verify a default Save as warning carries no paths, folder/file names, or message text."""
    for forbidden in (
        str(source),
        source.name,
        str(target),
        target.name,
        untitled.STAGING_PREFIX_TAG,
        file_name,
        *extra_secrets,
    ):
        assert forbidden not in line, f"unexpected {forbidden!r} in default log line: {line!r}"


def test_save_as_staged_copy_failure_logs_size_changed_from_copy2_without_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """copy2 size mismatch logs `kind=size_changed` and omits paths, names, and message text."""
    op = untitled.create()
    secret_file = "secret-copy2-panel.png"
    (op.folder / "cuts" / secret_file).write_bytes(b"a" * 4096)
    target = tmp_path / "secret-target-copy2"
    real_copy2 = shutil.copy2

    def short_copy2(src: str | Path, dst: str | Path, *, follow_symlinks: bool = True) -> Any:
        if Path(src).name == secret_file:
            Path(dst).write_bytes(b"a" * 16)
            return dst
        return real_copy2(src, dst, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(shutil, "copy2", short_copy2)
    with (
        caplog.at_level(logging.WARNING, logger="komadirector.project.untitled"),
        pytest.raises(ProjectError),
    ):
        untitled.move_or_copy(op.folder, target)

    warnings = _staged_copy_default_warnings(caplog)
    assert len(warnings) == 1
    assert "(OSError, kind=size_changed, step=copy)" in warnings[0]
    _assert_no_paths_or_names(
        warnings[0],
        source=op.folder,
        target=target,
        file_name=secret_file,
        extra_secrets=("incomplete copy",),
    )


def test_save_as_staged_copy_failure_logs_size_changed_from_chunked_without_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """chunked size mismatch logs `kind=size_changed` and omits paths, names, and message text."""
    op = untitled.create()
    secret_file = "secret-chunked-panel.bin"
    src_file = op.folder / "cuts" / secret_file
    src_file.write_bytes(b"b" * 128)
    target = tmp_path / "secret-target-chunked"
    real_copy_chunked = untitled._copy_file_chunked
    mutated = False

    def shrink_mid_copy(
        src: Path, dst: Path, *, buf: bytearray, on_chunk: Any = None, should_stop: Any = None, **_kw: Any
    ) -> int:
        def wrapped_chunk(written: int) -> None:
            nonlocal mutated
            if not mutated and src.name == secret_file:
                mutated = True
                with src.open("r+b") as f:
                    f.truncate(64)
            if on_chunk is not None:
                on_chunk(written)

        return real_copy_chunked(
            src,
            dst,
            buf=bytearray(32),
            on_chunk=wrapped_chunk,
            should_stop=should_stop,
            chunked_min_bytes=0,
        )

    monkeypatch.setattr(untitled, "_copy_file_chunked", shrink_mid_copy)
    with (
        caplog.at_level(logging.WARNING, logger="komadirector.project.untitled"),
        pytest.raises(ProjectError),
    ):
        untitled.move_or_copy(op.folder, target)

    warnings = _staged_copy_default_warnings(caplog)
    assert len(warnings) == 1
    assert "(OSError, kind=size_changed, step=copy)" in warnings[0]
    _assert_no_paths_or_names(
        warnings[0],
        source=op.folder,
        target=target,
        file_name=secret_file,
        extra_secrets=("incomplete copy",),
    )


def test_save_as_staged_copy_failure_logs_short_write_without_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """zero-byte chunk write logs `kind=short_write` and omits paths, names, and message text."""
    op = untitled.create()
    secret_file = "secret-short-write.bin"
    (op.folder / "cuts" / secret_file).write_bytes(b"c" * 128)
    target = tmp_path / "secret-target-short-write"
    real_open = Path.open

    class _ZeroWriter:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def __enter__(self) -> _ZeroWriter:
            self._inner.__enter__()
            return self

        def __exit__(self, *args: Any) -> Any:
            return self._inner.__exit__(*args)

        def write(self, _data: Any) -> int:
            return 0

    def fake_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        handle = real_open(self, mode, *args, **kwargs)
        if mode == "xb" and self.name == secret_file:
            return _ZeroWriter(handle)
        return handle

    real_copy_chunked = untitled._copy_file_chunked

    def force_chunked(
        src: Path, dst: Path, *, buf: bytearray, on_chunk: Any = None, should_stop: Any = None, **_kw: Any
    ) -> int:
        return real_copy_chunked(
            src, dst, buf=buf, on_chunk=on_chunk, should_stop=should_stop, chunked_min_bytes=0
        )

    monkeypatch.setattr(untitled, "_copy_file_chunked", force_chunked)
    monkeypatch.setattr(Path, "open", fake_open)
    with (
        caplog.at_level(logging.WARNING, logger="komadirector.project.untitled"),
        pytest.raises(ProjectError),
    ):
        untitled.move_or_copy(op.folder, target)

    warnings = _staged_copy_default_warnings(caplog)
    assert len(warnings) == 1
    assert "(OSError, kind=short_write, step=copy)" in warnings[0]
    _assert_no_paths_or_names(
        warnings[0], source=op.folder, target=target, file_name=secret_file, extra_secrets=("short write",)
    )


@pytest.mark.parametrize(
    ("make_error", "expected_kind", "expected_codes"),
    [
        (
            lambda p: OSError(errno.ENOSPC, "secret-enospc-message", str(p)),
            "disk_full",
            (f"errno={errno.ENOSPC}",),
        ),
        (
            lambda p: _os_error_with_winerror(errno.ENOSPC, "secret-win112-message", str(p), 112),
            "disk_full",
            (f"errno={errno.ENOSPC}", "winerror=112"),
        ),
        (
            lambda p: _os_error_with_winerror(errno.EACCES, "secret-win39-message", str(p), 39),
            "disk_full",
            (f"errno={errno.EACCES}", "winerror=39"),
        ),
        (
            lambda p: _os_error_with_winerror(
                errno.EACCES, "secret-perm-message", str(p), 5, cls=PermissionError
            ),
            "other",
            (f"errno={errno.EACCES}", "winerror=5"),
        ),
        (
            lambda p: OSError(errno.EIO, "secret-io-message", str(p)),
            "other",
            (f"errno={errno.EIO}",),
        ),
    ],
)
def test_save_as_staged_copy_failure_logs_disk_full_and_other_with_numeric_codes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    make_error: Any,
    expected_kind: str,
    expected_codes: tuple[str, ...],
) -> None:
    """`disk_full` and `other` OSErrors log kind and numeric errno/winerror without paths or text."""
    op = untitled.create()
    secret_file = "secret-os-error-panel.png"
    (op.folder / "cuts" / secret_file).write_bytes(b"d" * 128)
    target = tmp_path / "secret-target-os-error"
    err = make_error(op.folder / "cuts" / secret_file)

    def fail_copy(*_args: Any, **_kwargs: Any) -> None:
        raise err

    monkeypatch.setattr(untitled, "_copy_project_tree", fail_copy)
    with (
        caplog.at_level(logging.WARNING, logger="komadirector.project.untitled"),
        pytest.raises(ProjectError),
    ):
        untitled.move_or_copy(op.folder, target)

    warnings = _staged_copy_default_warnings(caplog)
    assert len(warnings) == 1
    line = warnings[0]
    assert f"kind={expected_kind}" in line
    assert "step=copy" in line
    assert type(err).__name__ in line
    for code in expected_codes:
        assert code in line
    _assert_no_paths_or_names(
        line,
        source=op.folder,
        target=target,
        file_name=secret_file,
        extra_secrets=(str(err.strerror or ""),),
    )


def test_save_as_staged_copy_failure_leftover_staging_logs_kind_and_codes_without_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """the leftover-staging warning branch also logs kind/codes without paths, names, or text."""
    op = untitled.create()
    secret_file = "secret-leftover-panel.png"
    (op.folder / "cuts" / secret_file).write_bytes(b"e" * 128)
    target = tmp_path / "secret-target-leftover"
    err = _os_error_with_winerror(errno.ENOSPC, "secret-leftover-enospc", str(op.folder / secret_file), 112)

    def fail_copy(*_args: Any, **_kwargs: Any) -> None:
        raise err

    monkeypatch.setattr(untitled, "_copy_project_tree", fail_copy)
    monkeypatch.setattr(
        untitled,
        "_remove_owned_staging",
        lambda *_a, **_k: (False, PermissionError(errno.EACCES, "secret-cleanup-msg")),
    )
    with (
        caplog.at_level(logging.WARNING, logger="komadirector.project.untitled"),
        pytest.raises(ProjectError),
    ):
        untitled.move_or_copy(op.folder, target)

    warnings = _staged_copy_default_warnings(caplog)
    assert len(warnings) == 1
    line = warnings[0]
    assert f"(OSError, kind=disk_full, errno={errno.ENOSPC}, winerror=112, step=copy)" in line
    assert "leftover staging folder could not be removed (PermissionError)" in line
    _assert_no_paths_or_names(
        line,
        source=op.folder,
        target=target,
        file_name=secret_file,
        extra_secrets=("secret-leftover-enospc", "secret-cleanup-msg"),
    )


def test_save_as_staged_copy_failure_logs_journal_step_without_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """B1: a failing journal write logs `step=journal` and omits paths, names, and message text."""
    op = untitled.create()
    target = tmp_path / "secret-target-journal"
    err = _os_error_with_winerror(errno.ENOSPC, "secret-journal-enospc", str(target / "save-as.json"), 112)

    def fail_journal(_journal: untitled.SaveAsJournal) -> None:
        raise err

    monkeypatch.setattr(untitled, "write_save_as_journal", fail_journal)
    with (
        caplog.at_level(logging.WARNING, logger="komadirector.project.untitled"),
        pytest.raises(ProjectError),
    ):
        untitled.move_or_copy(op.folder, target)

    warnings = _staged_copy_default_warnings(caplog)
    assert len(warnings) == 1
    assert f"(OSError, kind=disk_full, errno={errno.ENOSPC}, winerror=112, step=journal)" in warnings[0]
    _assert_no_paths_or_names(
        warnings[0],
        source=op.folder,
        target=target,
        file_name="save-as.json",
        extra_secrets=("secret-journal-enospc",),
    )


def test_save_as_staged_copy_failure_logs_publish_step_without_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """B1: a failing publish rename logs `step=publish` and omits paths, names, and message text."""
    op = untitled.create()
    target = tmp_path / "secret-target-publish"
    err = _os_error_with_winerror(errno.EINVAL, "secret-rename-io-err", str(target), 1117)

    def fail_rename(*_args: Any, **_kwargs: Any) -> None:
        raise err

    monkeypatch.setattr(untitled, "rename_folder", fail_rename)
    with (
        caplog.at_level(logging.WARNING, logger="komadirector.project.untitled"),
        pytest.raises(ProjectError),
    ):
        untitled.move_or_copy(op.folder, target)

    warnings = _staged_copy_default_warnings(caplog)
    assert len(warnings) == 1
    assert f"(OSError, kind=other, errno={errno.EINVAL}, winerror=1117, step=publish)" in warnings[0]
    _assert_no_paths_or_names(
        warnings[0],
        source=op.folder,
        target=target,
        file_name=target.name,
        extra_secrets=("secret-rename-io-err",),
    )


def test_save_as_staged_copy_failure_cleaned_branch_still_logs_raw_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """C2: the cleaned failure branch still emits the raw detail record for diagnostic mode."""
    op = untitled.create()
    target = tmp_path / "secret-target-raw"
    err = OSError(errno.EIO, "secret-raw-detail-marker", str(op.folder / "cuts" / "panel.png"))

    def fail_copy(*_args: Any, **_kwargs: Any) -> None:
        raise err

    monkeypatch.setattr(untitled, "_copy_project_tree", fail_copy)
    with (
        caplog.at_level(logging.WARNING, logger="komadirector.project.untitled"),
        pytest.raises(ProjectError),
    ):
        untitled.move_or_copy(op.folder, target)

    raw_warnings = [
        rec.getMessage()
        for rec in caplog.records
        if rec.levelno == logging.WARNING and getattr(rec, "raw", False)
    ]
    assert any("secret-raw-detail-marker" in msg for msg in raw_warnings)


def _os_error_with_winerror(
    err_no: int, message: str, filename: str, winerror: int, *, cls: type[OSError] = OSError
) -> OSError:
    """Build an `OSError` carrying both numeric `errno` and numeric `winerror` on every platform."""
    err = cls(err_no, message, filename)
    as_any: Any = err
    as_any.winerror = winerror
    return err
