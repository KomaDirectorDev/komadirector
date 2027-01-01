"""Prompt writes with an identifier: the open project names the last write of each gap and field.

A client that lost the answer to its save finds its identifier in the next version it reads, so it need not
guess by the words who wrote a text.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from komadirector.api import ApiConfig, create_app
from komadirector.project import store
from komadirector.project.errors import ProjectWriteError

AUTH = {"Authorization": "Bearer t"}
BY = "prompt.test@1"


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    """A core with an open project of three cuts."""
    config = ApiConfig(token="t", allowed_origins=[], allowed_hosts=["testserver"])
    files = []
    for name in ("a", "b", "c"):
        files.append(str(tmp_path / f"{name}.png"))
        Image.new("RGB", (8, 8)).save(files[-1])
    with TestClient(create_app(config), headers=AUTH) as c:
        send(c, "POST", "/project/create", folder=str(tmp_path / "p")).raise_for_status()
        send(c, "POST", "/cuts/import", files=files).raise_for_status()
        yield c


def send(client: TestClient, method: str, path: str, **body: Any) -> Any:
    """A change for the project that is open now."""
    opening = client.get("/project").headers["X-Project-Opening"]
    return client.request(method, path, json=body, headers={"X-Project-Opening": opening})


def put(client: TestClient, before: str = "c002", after: str = "c001", **body: Any) -> dict[str, Any]:
    """Writes a gap's prompt; the project of the answer."""
    r = send(client, "PUT", f"/gaps/{after}/{before}/prompt", **body)
    assert r.status_code == 200, r.text
    view: dict[str, Any] = r.json()
    return view


def project(client: TestClient) -> dict[str, Any]:
    view: dict[str, Any] = client.get("/project").json()
    return view


def writes(view: dict[str, Any]) -> dict[str, tuple[str | None, str | None, int]]:
    """The last write by field, of the gap c001 -> c002."""
    return {
        w["field"]: (w["writeId"], w["by"], w["revision"])
        for w in view["promptWrites"]
        if (w["after"], w["before"]) == ("c001", "c002")
    }


def test_the_answer_and_every_later_version_name_the_last_write_of_each_field(client: TestClient) -> None:
    assert project(client)["promptWrites"] == []
    first = put(client, text="rain", negative="fog", by=BY, writeId="w-1")
    assert writes(first) == {
        "text": ("w-1", BY, first["revision"]),
        "negative": ("w-1", BY, first["revision"]),
    }
    second = put(client, text="snow", by=None, writeId="w-2")
    assert writes(second) == {
        "text": ("w-2", None, second["revision"]),
        "negative": ("w-1", BY, first["revision"]),
    }
    put(client, after="c002", before="c003", text="other gap", writeId="w-3")
    assert writes(project(client)) == writes(second), "a write to another gap changes nothing here"


def test_the_same_words_saved_again_are_a_new_write(client: TestClient) -> None:
    first = put(client, text="rain", negative="fog", by=BY, writeId="w-1")
    again = put(client, text="rain", negative="fog", writeId="w-2")
    assert again["revision"] > first["revision"]
    assert writes(again) == {
        "text": ("w-2", None, again["revision"]),
        "negative": ("w-2", None, again["revision"]),
    }


def test_a_write_without_an_identifier_is_named_by_none(client: TestClient) -> None:
    put(client, text="rain", writeId="w-1")
    view = put(client, text="snow", by=BY)
    assert writes(view) == {"text": (None, BY, view["revision"])}


def test_by_with_the_negative_prompt_alone_names_its_writer_and_leaves_that_of_the_text(
    client: TestClient,
) -> None:
    put(client, text="rain", writeId="w-1")
    view = put(client, negative="fog", by=BY, writeId="w-2")
    assert writes(view)["negative"] == ("w-2", BY, view["revision"])
    assert view["project"]["gaps"][0]["prompt"] == {"text": "rain", "by": None, "negative": "fog"}


@pytest.mark.parametrize("bad", ["", "x" * 65, "a b", "a/b", "ä", "w-1\n", 5])
def test_an_identifier_that_is_none_writes_nothing(client: TestClient, bad: object) -> None:
    before = project(client)
    r = send(client, "PUT", "/gaps/c001/c002/prompt", text="rain", writeId=bad)
    assert r.status_code == 422
    assert project(client) == before


def test_a_refused_or_failed_write_is_not_named(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    before = put(client, text="rain", writeId="w-1")
    assert send(client, "PUT", "/gaps/c001/c999/prompt", text="x", writeId="w-2").status_code == 400

    def full(*_: object) -> str:
        raise ProjectWriteError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr(store, "save", full)
        r = send(client, "PUT", "/gaps/c001/c002/prompt", text="snow", writeId="w-3")
    assert r.status_code >= 400
    assert project(client) == before


def test_a_version_read_before_a_write_does_not_change_with_it(client: TestClient) -> None:
    put(client, text="rain", writeId="w-1")
    snapshot = client.app.state.core.snapshot.project  # type: ignore[attr-defined]
    held = dict(snapshot.prompt_writes)
    put(client, text="snow", negative="fog", writeId="w-2")
    assert snapshot.prompt_writes == held


def test_save_as_keeps_the_writes_and_a_reopen_forgets_them(client: TestClient, tmp_path: Path) -> None:
    send(client, "POST", "/project/untitled").raise_for_status()
    files = [str(tmp_path / "a.png"), str(tmp_path / "b.png")]
    send(client, "POST", "/cuts/import", files=files).raise_for_status()
    after, before = (cut["id"] for cut in project(client)["project"]["cuts"])
    untitled = put(client, after=after, before=before, text="rain", negative="fog", by=BY, writeId="w-1")
    assert [w["writeId"] for w in untitled["promptWrites"]] == ["w-1", "w-1"]

    target = str(tmp_path / "saved")
    saved = send(client, "POST", "/project/save-as", folder=untitled["folder"], target=target)
    assert saved.status_code == 200, saved.text
    assert saved.json()["opening"] == untitled["opening"]
    assert saved.json()["promptWrites"] == project(client)["promptWrites"] == untitled["promptWrites"]
    later = put(client, after=after, before=before, text="snow", writeId="w-2")
    assert later["revision"] > saved.json()["revision"] > untitled["revision"]
    assert {w["field"]: w["writeId"] for w in later["promptWrites"]} == {"text": "w-2", "negative": "w-1"}

    reopened = send(client, "POST", "/project/open", folder=target)
    assert reopened.status_code == 200, reopened.text
    assert reopened.json()["opening"] != untitled["opening"]
    assert reopened.json()["promptWrites"] == []
    assert "w-2" not in (tmp_path / "saved" / "project.json").read_text(encoding="utf-8")


def test_a_gap_that_is_gone_is_not_named(client: TestClient) -> None:
    put(client, text="rain", writeId="w-1")
    put(client, after="c002", before="c003", text="snow", writeId="w-2")
    view = send(client, "POST", "/cuts/delete", ids=["c003"]).json()
    named = {(w["after"], w["before"]) for w in view["promptWrites"]}
    assert named == {(g["after"], g["before"]) for g in view["project"]["gaps"]} & {
        ("c001", "c002"),
        ("c002", "c003"),
    }
    assert ("c001", "c002") in named


def held(client: TestClient) -> set[tuple[str, str, str]]:
    """The gaps and fields whose last write the open project remembers."""
    return set(client.app.state.core.snapshot.project.prompt_writes)  # type: ignore[attr-defined]


def test_the_writes_of_a_gap_go_with_it(client: TestClient, tmp_path: Path) -> None:
    put(client, text="rain", writeId="w-1")
    kept = {("c001", "c002", "text")}
    for undo in (False, True, False, True):
        send(client, "POST", "/cuts/import", files=[str(tmp_path / "a.png")]).raise_for_status()
        new = project(client)["project"]["cuts"][-1]["id"]
        put(client, after="c002", before=new, text="snow", negative="fog", writeId="w-2")
        assert held(client) == kept | {("c002", new, "text"), ("c002", new, "negative")}
        if undo:
            r = send(client, "POST", "/cuts/import/undo", ids=[new], restoreBlank=False)
        else:
            r = send(client, "POST", "/cuts/delete", ids=[new])
        assert r.status_code == 200, r.text
        assert held(client) == kept
        assert [w["writeId"] for w in r.json()["promptWrites"]] == ["w-1"]


def test_a_delete_that_is_not_saved_keeps_the_writes(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = put(client, text="rain", writeId="w-1")

    def full(*_: object) -> str:
        raise ProjectWriteError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr(store, "save", full)
        assert send(client, "POST", "/cuts/delete", ids=["c002"]).status_code >= 400
    assert held(client) == {("c001", "c002", "text")}
    assert project(client) == before
