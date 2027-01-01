"""An edit never confirms a workflow pack that came with the project: only the user does.

The assistant's calls go through the API its tools use. The cases that need a real pack folder (left-over
folders, reverts, files changed on disk, Save as) are in the ComfyUI plugin's `test_edit_confirmation.py`.
"""

from __future__ import annotations

import concurrent.futures
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from test_approval_rules import Desk
from test_plugin_binding import Pack
from test_project_opening import AUTH, TOKEN
from test_workflow_editing import FakeWorkflowPlugin

from komadirector import plugins as pl
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import CoreState
from komadirector.jobs import JobState
from komadirector.project.errors import ProjectWriteError

RECEIVED, BASE, NEW = "generate.received", "generate.base", "generate.mine"
NOTE = "was not confirmed before this edit; confirm it before it runs"


class Base(Pack):
    """A built-in pack: its first edit is kept as a pack of the project."""

    def __init__(self, saved: dict[str, Any], ran: list[Any]) -> None:
        super().__init__(BASE, {}, ran)
        self.saved = saved


class Room:
    """An open project that came with one pack nobody confirmed, and an assistant that edits packs."""

    def __init__(self, desk: Desk, saved: dict[str, Any], ran: list[Any]) -> None:
        self.desk, self.saved, self.ran = desk, saved, ran

    def reload(self) -> None:
        self.desk.state.reload_project_plugins()

    def trusted(self, pack: str = RECEIVED) -> bool:
        """Whether the pack counts as confirmed: the trust view and the plugin list agree."""
        view = self.desk.user("GET", f"/plugins/{pack}/trust")
        assert view["isProject"] is True
        assert self.desk.user("GET", f"/plugins/{pack}")["projectTrusted"] is view["trusted"]
        return bool(view["trusted"])

    def confirm(self, pack: str = RECEIVED) -> None:
        """The user confirms the pack in the dialog."""
        view = self.desk.user("GET", f"/plugins/{pack}/trust")
        hashes = {k: view[k] for k in ("workflowHash", "mappingHash")}
        self.desk.user("POST", f"/plugins/{pack}/trust", hashes)

    def job(self, pack: str = RECEIVED) -> str:
        """Start a job by hand: `ran`, or the type of the error that refused it."""
        cut_a, cut_b = (c["src"] for c in self.desk.project()["cuts"][:2])
        body = {"pluginId": pack, "input": {"cut_a": cut_a, "cut_b": cut_b}, "useCache": False}
        r = self.desk.client.post("/jobs", json=body)
        if r.status_code >= 400:
            return str(r.json()["error"]["type"])
        assert self.desk.state.jobs.wait(r.json()["id"], 60).state is JobState.SUCCEEDED
        return "ran"

    def staged(self, pack: str = RECEIVED, steps: int = 77, **more: Any) -> dict[str, Any]:
        """The assistant validates an edit; what its next tool names."""
        ops = [{"op": "set_input", "node_id": "1", "input": "steps", "value": steps}]
        answer = json.loads(self.desk.call("validate_workflow_edit", plugin_id=pack, ops=ops, **more))
        hashes = {"workflow_hash": answer["workflowHash"], "mapping_hash": answer["mappingHash"]}
        return {"proposal_id": answer["proposalId"], **hashes}

    def edit(self, pack: str = RECEIVED, steps: int = 77) -> dict[str, Any]:
        """The assistant validates and applies an edit; the tool's answer."""
        answer = self.desk.call("apply_workflow_edit", plugin_id=pack, **self.staged(pack, steps))
        written: dict[str, Any] = json.loads(answer)
        return written

    def records(self) -> list[dict[str, Any]]:
        path = self.desk.state.trust.path
        return list(json.loads(path.read_bytes())["entries"]) if path.exists() else []


@pytest.fixture
def room(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Room]:
    monkeypatch.setenv("KOMADIRECTOR_CONFIG_DIR", str(tmp_path / "config"))
    saved: dict[str, Any] = {RECEIVED: {"1": {"class_type": "BaseNode", "inputs": {"steps": 66}}}}
    ran: list[Any] = []
    registry = pl.PluginRegistry()
    registry.add(Base(saved, ran), pl.Source.BUILTIN, "base")
    registry.register_project_loader(
        lambda folder: [Pack(i, saved, ran) for i in (RECEIVED, BASE, NEW) if i in saved], origin="packs"
    )
    state = CoreState(plugins=registry)
    state.require_opening = False
    app = create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state)
    with TestClient(app, headers=AUTH) as client:
        yield Room(Desk(tmp_path, state, client), saved, ran)


MODES = {"auto": "auto", "always": "auto", "manual": "allowed"}
"""Each way an edit is approved, and the status of its entry (`auto`: no card was shown)."""


@pytest.mark.parametrize("mode", MODES)
def test_an_approved_edit_does_not_confirm_a_received_pack(
    room: Room, mode: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Auto, Always allow and Allow once: the edit is written, and the user is still asked."""
    caplog.set_level("INFO", logger="komadirector")
    assert room.job() == "ProjectPluginUntrustedError"
    room.desk.mode(mode)
    written = room.edit()
    assert room.desk.service._entries[-1].status == MODES[mode]
    assert room.saved[RECEIVED]["1"]["inputs"]["steps"] == 77  # the edit itself is kept

    assert not room.trusted()
    assert room.job() == "ProjectPluginUntrustedError"
    assert room.ran == [] and room.records() == []
    assert any(NOTE in line for line in written["diff"])  # the agent reads it
    record = room.desk.user("GET", "/assistant/records")["records"][-1]
    assert any(NOTE in line for line in record["workflowDiff"])
    assert "edited but not trusted" in caplog.text

    room.confirm()  # the dialog asks as usual, for the pack as it is now
    assert room.job() == "ran"
    assert room.ran == [77]


@pytest.mark.parametrize("mode", MODES)
def test_an_edit_of_a_confirmed_pack_stays_confirmed(room: Room, mode: str) -> None:
    room.confirm()
    room.desk.mode(mode)
    written = room.edit()
    assert not any(NOTE in line for line in written["diff"])
    assert room.trusted() and room.job() == "ran"


@pytest.mark.parametrize("mode", MODES)
def test_the_first_edit_of_a_built_in_pack_is_confirmed(room: Room, mode: str) -> None:
    room.desk.mode(mode)
    written = room.edit(BASE)
    assert not any(NOTE in line for line in written["diff"])
    assert room.trusted(BASE) and room.job(BASE) == "ran"
    room.edit(BASE, 78)  # the project's own copy by now
    assert room.trusted(BASE) and room.job(BASE) == "ran"
    assert room.ran == [77, 78]


def test_a_received_pack_over_a_built_in_one_is_not_the_built_in_one(room: Room) -> None:
    room.saved[BASE] = {"1": {"class_type": "BaseNode", "inputs": {"steps": 55}}}
    room.reload()
    room.edit(BASE)
    assert not room.trusted(BASE)
    assert room.job(BASE) == "ProjectPluginUntrustedError"


def test_further_edits_do_not_confirm_it_either(room: Room) -> None:
    for steps in (77, 78, 77):
        assert any(NOTE in line for line in room.edit(steps=steps)["diff"])
        assert not room.trusted()
    room.confirm()
    room.edit(steps=79)
    assert room.trusted()


def test_the_users_own_edit_follows_the_same_rule(room: Room) -> None:
    """The routes without an assistant: the trust belongs to the pack, not to who edits it."""
    user = room.desk.user
    for confirmed in (False, True):
        if confirmed:
            room.confirm()
        ops = [{"op": "set_input", "node_id": "1", "input": "steps", "value": 40 + confirmed}]
        staged = user("POST", f"/plugins/{RECEIVED}/workflow/validate", {"ops": ops})
        body = {k: staged[k] for k in ("proposalId", "workflowHash", "mappingHash")}
        user("POST", f"/plugins/{RECEIVED}/workflow/apply", body)
        assert room.trusted() is confirmed


def test_trust_is_judged_when_the_edit_is_written(room: Room) -> None:
    """Confirmed after the validation: the edit was validated against exactly the confirmed pack."""
    edit = room.staged()
    room.confirm()
    room.desk.call("apply_workflow_edit", plugin_id=RECEIVED, **edit)
    assert room.trusted()


def test_a_pack_replaced_after_it_was_confirmed_is_a_received_one(room: Room) -> None:
    room.confirm()
    room.saved[RECEIVED] = {"1": {"class_type": "BaseNode", "inputs": {"steps": 99}}}
    room.reload()
    room.edit()
    assert not room.trusted()


def test_records_for_another_id_or_half_of_the_pack_do_not_count(room: Room) -> None:
    """Each part of the record is compared: the id, the workflow and the mapping."""
    view = room.desk.user("GET", f"/plugins/{RECEIVED}/trust")
    graph, mapping = view["workflowHash"], view["mappingHash"]
    for record in ((BASE, graph, mapping), (RECEIVED, "0", mapping), (RECEIVED, graph, "0")):
        room.desk.state.trust.trust(*record)
    room.edit()
    assert not room.trusted()


@pytest.mark.parametrize("confirmed", [False, True])
def test_of_two_edits_at_the_same_time_one_is_written(room: Room, confirmed: bool) -> None:
    """Both were validated against the same pack. The second finds another one and writes nothing."""
    if confirmed:
        room.confirm()
    edits = [room.staged(steps=steps) for steps in (77, 78)]

    def apply(edit: dict[str, Any]) -> int:
        body = {
            "proposalId": edit["proposal_id"],
            "workflowHash": edit["workflow_hash"],
            "mappingHash": edit["mapping_hash"],
        }
        return room.desk.client.post(f"/plugins/{RECEIVED}/workflow/apply", json=body).status_code

    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        answers = sorted(pool.map(apply, edits))
    assert answers[0] == 200 and answers[1] in (400, 409)
    assert room.trusted() is confirmed
    assert len(room.records()) == (2 if confirmed else 0)


def test_records_that_cannot_be_read_confirm_nothing(room: Room, monkeypatch: pytest.MonkeyPatch) -> None:
    room.confirm()
    with monkeypatch.context() as m:
        m.setattr(room.desk.state.trust, "is_trusted", lambda *a: False)  # as while the file is refused
        written = room.edit()
    assert any(NOTE in line for line in written["diff"])
    assert not room.trusted()


@pytest.mark.parametrize("pack", [RECEIVED, BASE])
def test_an_edit_whose_record_cannot_be_stored_says_so(
    room: Room, monkeypatch: pytest.MonkeyPatch, pack: str
) -> None:
    """The pack needed no confirmation, but its new hashes are not recorded: it needs one now."""
    if pack == RECEIVED:
        room.confirm()

    def refuse(*args: str) -> Any:
        raise ProjectWriteError("refused for the test")

    with monkeypatch.context() as m:
        m.setattr(room.desk.state.trust, "trust", refuse)
        written = room.edit(pack)
    assert any("could not be recorded as trusted; confirm it" in line for line in written["diff"])
    assert not room.trusted(pack)


def test_a_pack_that_does_not_say_what_it_was_is_not_confirmed(
    room: Room, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A validation without the hashes before the edit: nobody can say that the pack was confirmed."""
    room.confirm()
    real = FakeWorkflowPlugin.validate_workflow_edit

    def silent(self: Any, **kwargs: Any) -> pl.WorkflowValidationResult:
        return real(self, **kwargs).model_copy(update={"before_mapping_hash": None})

    monkeypatch.setattr(Pack, "validate_workflow_edit", silent)
    monkeypatch.setattr(Pack, "_check", lambda *a: None)
    room.edit()
    assert not room.trusted()


def test_a_new_pack_is_confirmed_as_before(room: Room) -> None:
    """Create is unchanged: the whole pack is the approved proposal."""
    mapping = {"id": NEW, "role": "generate", "parameters": {}}
    new = room.staged(mapping=mapping, new_pack=True)
    room.desk.call("create_workflow_pack", pack_id=NEW, role="generate", **new)
    assert [r["pluginId"] for r in room.records()] == [NEW]
    assert not room.trusted()  # the received pack that validated it
