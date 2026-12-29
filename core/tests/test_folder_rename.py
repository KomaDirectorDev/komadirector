"""New, Create, Save as and a refused switch when Windows refuses a folder rename for a moment.

`os.rename` is replaced, so each test decides how often a rename is refused and never depends on a scanner.
Each refused try counts as `TRY_SECONDS` on a clock of the test, so the long waits pass quickly.
"""

from __future__ import annotations

import logging
import os
import re
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from komadirector import fileio
from komadirector.__main__ import _open_on_launch
from komadirector.api import ApiConfig, CoreState, create_app
from komadirector.project import staging, store, untitled
from komadirector.project.errors import ProjectError

TOKEN = "test-token"
ALWAYS = 10_000
TRY_SECONDS = 0.5


@pytest.fixture
def state(monkeypatch: pytest.MonkeyPatch) -> CoreState:
    """A core as the desktop app starts it: an empty untitled project is open."""
    monkeypatch.setattr(sys, "platform", "win32")
    core = CoreState()
    _open_on_launch(core)
    return core


@pytest.fixture
def client(state: CoreState) -> Iterator[TestClient]:
    app = create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state)
    with TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"}) as c:
        yield c


def refuse(
    monkeypatch: pytest.MonkeyPatch, times: int, when: Callable[[Path, Path], bool] = lambda src, dst: True
) -> list[tuple[Path, Path]]:
    """Refuse the first `times` renames that match `when` as Windows does; return the refused ones.

    A refused try takes `TRY_SECONDS` on the clock `fileio` sees, its pause included. The pause is also a real
    one, so a rename that Windows itself refuses for a moment is still tried again for a while.
    """
    refused: list[tuple[Path, Path]] = []
    real = os.rename
    now = 0.0

    def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds
        time.sleep(seconds)

    monkeypatch.setattr(fileio, "time", SimpleNamespace(monotonic=lambda: now, sleep=sleep))

    def rename(src: Any, dst: Any, **kwargs: Any) -> None:
        nonlocal now
        pair = (Path(src), Path(dst))
        if len(refused) < times and when(*pair):
            refused.append(pair)
            now += TRY_SECONDS - fileio._RETRY_INTERVAL
            raise PermissionError(13, "Access is denied", str(src), 5, str(dst))
        real(src, dst, **kwargs)

    monkeypatch.setattr(os, "rename", rename)
    return refused


def tree(folder: Path) -> dict[str, bytes]:
    """Every file under `folder` with its bytes."""
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def shown(client: TestClient) -> dict[str, Any]:
    response = client.get("/project")
    assert response.status_code == 200, response.text
    return dict(response.json())


def post(client: TestClient, path: str, body: dict[str, Any] | None = None) -> Any:
    """POST for the project open now, as the UI does (`X-Project-Opening`)."""
    return client.post(path, json=body, headers={"X-Project-Opening": shown(client)["opening"]})


def import_one(client: TestClient, tmp_path: Path) -> None:
    src = tmp_path / "in" / "a.png"
    src.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (40, 60), (200, 10, 10)).save(src)
    response = post(client, "/cuts/import", {"files": [str(src)]})
    assert response.status_code == 200, response.text


# ------------------------------------------------------------------ the helper


def test_a_rename_refused_twice_goes_through_and_is_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    (src / "a.txt").write_text("a")
    monkeypatch.setattr(sys, "platform", "win32")
    refused = refuse(monkeypatch, 2)
    with caplog.at_level(logging.INFO):
        fileio.rename_folder(src, dst)
    assert tree(dst) == {"a.txt": b"a"} and not src.exists()
    assert len(refused) == 2
    assert "2 refused" in caplog.text


def test_a_rename_refused_for_good_raises_and_leaves_both_sides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    (src / "a.txt").write_text("a")
    monkeypatch.setattr(sys, "platform", "win32")
    refused = refuse(monkeypatch, ALWAYS)
    with pytest.raises(PermissionError):
        fileio.rename_folder(src, dst)
    assert len(refused) > 1
    assert tree(src) == {"a.txt": b"a"} and not dst.exists()
    assert "still refused" in caplog.text


def test_a_folder_that_took_the_name_is_never_replaced_and_ends_the_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    monkeypatch.setattr(sys, "platform", "win32")

    def taken(_src: Path, _dst: Path) -> bool:
        dst.mkdir()  # another program makes the folder while the rename is refused
        (dst / "theirs.txt").write_text("theirs")
        return True

    refused = refuse(monkeypatch, 1, taken)
    with pytest.raises(PermissionError):
        fileio.rename_folder(src, dst)
    assert len(refused) == 1
    assert tree(dst) == {"theirs.txt": b"theirs"} and src.is_dir()


def test_a_rename_is_not_retried_off_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "src").mkdir()
    monkeypatch.setattr(sys, "platform", "linux")
    refused = refuse(monkeypatch, ALWAYS)
    with pytest.raises(PermissionError):
        fileio.rename_folder(tmp_path / "src", tmp_path / "dst")
    assert len(refused) == 1


# ------------------------------------------------------------------ refused for a moment


def test_new_goes_through_when_the_rename_is_refused_twice(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = shown(client)
    refused = refuse(monkeypatch, 2, lambda src, dst: staging.CREATING_TAG in src.name)
    response = post(client, "/project/untitled")
    assert response.status_code == 200, response.text
    assert len(refused) == 2
    assert shown(client)["opening"] == response.json()["opening"] != before["opening"]


def test_create_goes_through_when_the_rename_is_refused_twice(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refused = refuse(monkeypatch, 2, lambda src, dst: staging.CREATING_TAG in src.name)
    response = post(client, "/project/create", {"folder": str(tmp_path / "p")})
    assert response.status_code == 200, response.text
    assert len(refused) == 2 and (tmp_path / "p" / store.PROJECT_FILE).is_file()


def test_save_as_goes_through_when_the_rename_is_refused_twice(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import_one(client, tmp_path)
    source, target = shown(client)["folder"], tmp_path / "saved"
    refused = refuse(monkeypatch, 2, lambda src, dst: staging.SAVING_TAG in src.name)
    response = post(client, "/project/save-as", {"folder": source, "target": str(target)})
    assert response.status_code == 200, response.text
    assert len(refused) == 2 and (target / store.PROJECT_FILE).is_file()
    assert (Path(source) / store.PROJECT_FILE).is_file()


@pytest.mark.parametrize("path", ["/project/untitled", "/project/create"])
def test_new_and_create_wait_out_a_refusal_of_three_seconds(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    path: str,
) -> None:
    """2 s were not enough on a busy PC."""
    refused = refuse(monkeypatch, round(3 / TRY_SECONDS), lambda src, dst: staging.CREATING_TAG in src.name)
    with caplog.at_level(logging.INFO):
        response = post(client, path, {"folder": str(tmp_path / "p")} if path.endswith("create") else None)
    assert response.status_code == 200, response.text
    assert len(refused) * TRY_SECONDS == 3
    lines = [r.getMessage() for r in caplog.records if "folder renamed after" in r.getMessage()]
    assert len(lines) == 1
    form = r"folder renamed after (\d+\.\d\d) s, limit 4 s \((\d+) refused by Windows\)"
    line = re.fullmatch(form, lines[0])
    assert line, lines[0]
    # At least the refusals of the test: Windows itself may refuse the real rename once more.
    assert float(line[1]) >= 3 and len(refused) <= int(line[2])


# ------------------------------------------------------------------ refused for good


@pytest.mark.parametrize("path", ["/project/untitled", "/project/create"])
def test_new_and_create_give_up_after_four_seconds(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Edits and a quit are refused meanwhile, so the user must not wait much longer."""
    refused = refuse(monkeypatch, ALWAYS, lambda src, dst: staging.CREATING_TAG in src.name)
    response = post(client, path, {"folder": str(tmp_path / "p")} if path.endswith("create") else None)
    assert response.status_code == 400, response.text
    assert 4 <= len(refused) * TRY_SECONDS < 5


def test_the_new_project_at_launch_and_save_as_do_not_wait_longer(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The launch has the shell's 30 s to start in, and Save as holds up the images meanwhile."""
    import_one(client, tmp_path)
    source = shown(client)["folder"]
    at_launch = refuse(monkeypatch, ALWAYS, lambda src, dst: staging.CREATING_TAG in src.name)
    with pytest.raises(ProjectError):
        untitled.create()
    assert 2 <= len(at_launch) * TRY_SECONDS < 3
    saving = refuse(monkeypatch, ALWAYS, lambda src, dst: staging.SAVING_TAG in src.name)
    response = post(client, "/project/save-as", {"folder": source, "target": str(tmp_path / "saved")})
    assert response.status_code == 400, response.text
    assert 2 <= len(saving) * TRY_SECONDS < 3


def test_new_that_cannot_rename_says_why_and_keeps_the_open_project(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The failure of run 51407183169: `POST /project/untitled` answered 500 without a reason."""
    import_one(client, tmp_path)
    before = shown(client)
    files, folders = tree(Path(before["folder"])), set(untitled.root().iterdir())
    refuse(monkeypatch, ALWAYS, lambda src, dst: staging.CREATING_TAG in src.name)
    response = post(client, "/project/untitled")
    assert response.status_code == 400, response.text
    assert "could not create a new project" in response.json()["error"]["message"]
    assert shown(client) == before
    assert tree(Path(before["folder"])) == files
    assert set(untitled.root().iterdir()) == folders, "nothing is left behind"


def test_create_that_cannot_rename_keeps_the_empty_folder_and_the_open_project(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before, target = shown(client), tmp_path / "p"
    target.mkdir()
    refuse(monkeypatch, ALWAYS, lambda src, dst: staging.CREATING_TAG in src.name)
    response = post(client, "/project/create", {"folder": str(target)})
    assert response.status_code == 400, response.text
    assert shown(client) == before
    assert target.is_dir() and not any(target.iterdir())
    assert [p.name for p in tmp_path.iterdir() if staging.is_staging(p)] == []


def test_save_as_that_cannot_rename_keeps_the_original_and_the_target(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import_one(client, tmp_path)
    before, target = shown(client), tmp_path / "saved"
    target.mkdir()
    files = tree(Path(before["folder"]))
    refuse(monkeypatch, ALWAYS, lambda src, dst: staging.SAVING_TAG in src.name)
    response = post(client, "/project/save-as", {"folder": before["folder"], "target": str(target)})
    assert response.status_code == 400, response.text
    assert shown(client)["opening"] == before["opening"] and shown(client)["folder"] == before["folder"]
    assert tree(Path(before["folder"])) == files
    assert target.is_dir() and not any(target.iterdir())


# ------------------------------------------------------------------ around the switch


@pytest.mark.parametrize("seconds", [1, 5])
def test_a_refused_switch_puts_the_open_project_back_when_that_rename_is_refused_too(
    client: TestClient, state: CoreState, monkeypatch: pytest.MonkeyPatch, seconds: int
) -> None:
    """The empty untitled project was moved aside before the switch was refused; it is still the open one.

    Its folder would stay moved away if this gave up, so it waits longer than New does.
    """
    before = shown(client)

    def no_plugins(folder: Path | None) -> Any:
        raise ProjectError("registry refused for the test")

    monkeypatch.setattr(state.plugins, "load_project", no_plugins)
    times = round(seconds / TRY_SECONDS)
    refused = refuse(monkeypatch, times, lambda src, dst: staging.DISCARDING_TAG in src.name)
    assert post(client, "/project/untitled").status_code == 400
    assert len(refused) == times
    assert shown(client) == before
    assert (Path(before["folder"]) / store.PROJECT_FILE).is_file()


def test_a_project_moved_aside_but_not_checked_is_put_back(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """New moves the empty project aside, then cannot read the moved folder: it is kept, and New goes on."""
    previous = Path(shown(client)["folder"])
    real = os.stat

    def stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if isinstance(path, (str, Path)) and staging.DISCARDING_TAG in Path(path).name:
            raise PermissionError(13, "Access is denied", str(path), 5)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat)
    response = post(client, "/project/untitled")
    monkeypatch.setattr(os, "stat", real)
    assert response.status_code == 200, response.text
    assert (previous / store.PROJECT_FILE).is_file()


def test_a_failure_after_the_new_project_opened_does_not_fail_the_request(
    client: TestClient, state: CoreState, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def denied(*args: Any, **kwargs: Any) -> None:
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(untitled, "remove_detached", denied)
    monkeypatch.setattr(state.settings, "touch_recent", denied)
    monkeypatch.setattr(state.settings, "reset_session_assistant_mode", denied)
    for path, body in (("/project/untitled", None), ("/project/create", {"folder": str(tmp_path / "p")})):
        response = post(client, path, body)
        assert response.status_code == 200, response.text
        assert shown(client)["opening"] == response.json()["opening"]
