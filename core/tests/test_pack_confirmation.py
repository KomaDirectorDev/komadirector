"""An edit never confirms a workflow pack that came with the project: only the user does.

The assistant's calls go through the API its tools use. The cases that need a real pack folder (left-over
folders, reverts, files changed on disk, Save as) are in the ComfyUI plugin's `test_edit_confirmation.py`.
"""

from __future__ import annotations

import concurrent.futures
import copy
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from mcp.server.mcpserver.exceptions import ToolError
from test_approval_rules import Desk
from test_plugin_binding import Pack
from test_project_opening import AUTH, TOKEN
from test_workflow_editing import FakeWorkflowPlugin

from komadirector import plugins as pl
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import CoreState, ProjectScope, request_scope
from komadirector.assistant.grants import create_workflow_body
from komadirector.jobs import JobState
from komadirector.project.errors import ProjectWriteError

RECEIVED, BASE, NEW = "generate.received", "generate.base", "generate.mine"
LATER = ": a later edit does not confirm it"
NOTE = "was not confirmed before this edit; confirm it before it runs, or revert it" + LATER
UNSEEN = "was edited without being shown on a card; confirm it before it runs, or revert it" + LATER
CREATED = "was created without being shown on a card; confirm it before it runs" + LATER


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
    assert "written but not trusted: it was not confirmed" in caplog.text

    room.confirm()  # the dialog asks as usual, for the pack as it is now
    assert room.job() == "ran"
    assert room.ran == [77]


@pytest.mark.parametrize("pack", [RECEIVED, BASE])
def test_an_edit_allowed_on_its_card_keeps_a_pack_confirmed(room: Room, pack: str) -> None:
    """A confirmed pack, and the first and second edit of a built-in one (then the project's own copy)."""
    if pack == RECEIVED:
        room.confirm()
    for steps in (77, 78):
        written = room.edit(pack, steps)
        assert written["confirmation"] is None
        assert not any("confirm it" in line for line in written["diff"])
        assert room.trusted(pack) and room.job(pack) == "ran"
    assert room.ran == [77, 78]


def test_the_card_answered_with_always_allow_counts_for_its_own_edit_only(
    room: Room, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = room.desk.user

    def always(method: str, path: str, body: Any = None) -> Any:
        if path.startswith("/assistant/approvals/"):
            body = {**body, "always": True}
        return user(method, path, body)

    room.confirm()
    with room.desk.service._lock:
        room.desk.service._mode = "manual"
    monkeypatch.setattr(Pack, "network", False, raising=False)
    monkeypatch.setattr(room.desk, "user", always)
    room.edit()
    assert room.desk.service._entries[-1].status == "always" and room.trusted()
    room.edit(steps=78)
    assert room.desk.service._entries[-1].status == "auto" and not room.trusted()


@pytest.mark.parametrize("pack", [RECEIVED, BASE])
@pytest.mark.parametrize("mode", ["auto", "always"])
def test_an_edit_the_user_saw_on_no_card_is_not_confirmed(
    room: Room, mode: str, pack: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A confirmed and a built-in pack alike: the edit is written, and the user is asked before it runs."""
    caplog.set_level("INFO", logger="komadirector")
    if pack == RECEIVED:
        room.confirm()
    before = room.records()
    room.desk.mode(mode)
    written = room.edit(pack)
    assert room.desk.service._entries[-1].status == "auto"
    assert room.saved[pack]["1"]["inputs"]["steps"] == 77

    assert not room.trusted(pack) and room.records() == before
    assert room.job(pack) == "ProjectPluginUntrustedError" and room.ran == []
    assert any(UNSEEN in line for line in written["diff"])
    record = room.desk.user("GET", "/assistant/records")["records"][-1]
    assert any(UNSEEN in line for line in record["workflowDiff"])
    assert "written but not trusted: it was edited without" in caplog.text

    room.desk.mode("manual")
    with room.desk.service._lock:
        room.desk.service._always_tools = set()
    again = room.edit(pack, 78)  # allowed on a card, which shows this change and not the one before it
    assert any(NOTE in line for line in again["diff"]) and not room.trusted(pack)
    room.confirm(pack)
    assert room.job(pack) == "ran" and room.ran == [78]


def test_a_whole_graph_put_into_a_built_in_pack_is_not_confirmed(room: Room) -> None:
    """An edit may replace everything, also by the graph of a pack nobody confirmed."""
    room.desk.mode("auto")
    graph = json.loads(room.desk.call("read_workflow_pack", plugin_id=RECEIVED))["workflow"]
    staged = json.loads(room.desk.call("validate_workflow_edit", plugin_id=BASE, workflow=graph))
    hashes = {"workflow_hash": staged["workflowHash"], "mapping_hash": staged["mappingHash"]}
    room.desk.call("apply_workflow_edit", plugin_id=BASE, proposal_id=staged["proposalId"], **hashes)
    assert room.saved[BASE]["1"]["inputs"]["steps"] == 66
    assert not room.trusted(BASE) and room.job(BASE) == "ProjectPluginUntrustedError"
    assert room.ran == []


@pytest.mark.parametrize("mode", MODES)
def test_the_tools_tell_the_agent_that_the_user_has_to_confirm(
    room: Room, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """In the tool's answer, and in the refusal of a job: it tells the user instead of trying again."""
    room.desk.mode(mode)
    for written in (room.edit(), *([_create(room, monkeypatch)] if mode != "manual" else [])):
        assert "user has to confirm" in written["confirmation"]
        assert "do not start" in written["confirmation"]
    room.desk.mode("manual")
    ends = {"after": room.desk.ids[0], "before": room.desk.ids[1]}
    with pytest.raises(ToolError, match=r"confirmed in the app.*again does not help"):
        room.desk.call("generate_candidates", plugin_id=RECEIVED, **ends)
    assert room.ran == []


def test_an_edit_back_to_what_the_user_confirmed_needs_no_question(room: Room) -> None:
    """The record is there already, so the note does not ask for it again."""
    room.confirm()  # 66
    room.desk.mode("auto")
    assert any(UNSEEN in line for line in room.edit()["diff"])
    back = room.edit(steps=66)
    assert back["confirmation"] is None and not any("confirm it" in line for line in back["diff"])
    assert room.trusted()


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


def _create(room: Room, monkeypatch: pytest.MonkeyPatch, source: str = RECEIVED) -> dict[str, Any]:
    """The assistant validates a new pack made from `source` and creates it; the tool's answer."""
    real = FakeWorkflowPlugin.create_workflow_pack

    def create(self: Any, folder: Any, pack_id: str, role: str, workflow: Any, *a: Any, **k: Any) -> Any:
        written = real(self, folder, pack_id, role, workflow, *a, **k)
        room.saved[pack_id] = workflow  # as a real store keeps it in the project folder
        return written

    monkeypatch.setattr(Pack, "create_workflow_pack", create)
    mapping = copy.deepcopy(Pack(NEW, {}, [])._mapping)  # what the pack has once it is loaded
    new = room.staged(source, mapping=mapping, new_pack=True)
    answer = room.desk.call("create_workflow_pack", pack_id=NEW, role="generate", **new)
    written: dict[str, Any] = json.loads(answer)
    return written


@pytest.mark.parametrize("source", [RECEIVED, BASE])
@pytest.mark.parametrize("mode", ["auto", "always"])
def test_a_new_pack_the_user_saw_on_no_card_is_not_confirmed(
    room: Room, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, mode: str, source: str
) -> None:
    """Whatever it was made from: a copy of a received pack does not get past the question either."""
    caplog.set_level("INFO", logger="komadirector")
    room.desk.mode(mode)
    written = _create(room, monkeypatch, source)
    assert room.desk.service._entries[-1].status == "auto"
    assert room.saved[NEW]["1"]["inputs"]["steps"] == 77  # written, and only not confirmed

    assert room.records() == []
    assert any(CREATED in line for line in written["diff"])
    record = room.desk.user("GET", "/assistant/records")["records"][-1]
    assert any(CREATED in line for line in record["workflowDiff"])
    assert "written but not trusted: it was created without" in caplog.text
    room.desk.mode("manual")
    with room.desk.service._lock:
        room.desk.service._always_tools = set()
    room.reload()
    assert not room.trusted(NEW) and room.job(NEW) == "ProjectPluginUntrustedError"
    assert room.ran == []


@pytest.mark.parametrize("always", [False, True])
def test_a_new_pack_the_user_allowed_on_its_card_is_confirmed(
    room: Room, monkeypatch: pytest.MonkeyPatch, always: bool
) -> None:
    """The card showed the whole pack. Its answer Always allow counts for this pack, not for later ones."""
    user = room.desk.user

    def allow(method: str, path: str, body: Any = None) -> Any:
        if path.startswith("/assistant/approvals/"):
            body = {**body, "always": always}
        return user(method, path, body)

    monkeypatch.setattr(room.desk, "user", allow)
    written = _create(room, monkeypatch)
    assert room.desk.service._entries[-1].status == ("always" if always else "allowed")
    assert not any("confirm it" in line for line in written["diff"])
    assert [r["pluginId"] for r in room.records()] == [NEW]
    assert not room.trusted()  # the received pack that validated it
    room.reload()
    assert room.trusted(NEW) and room.job(NEW) == "ran"
    assert ("create_workflow_pack" in room.desk.service._always_tools) is always


def test_the_agent_cannot_say_that_the_user_saw_a_card(room: Room) -> None:
    """No field of the approval or of the request reaches the decision: the call is refused, or nothing
    is recorded."""
    room.desk.mode("auto")
    mapping = {"id": NEW, "role": "generate", "parameters": {}}
    new = room.staged(mapping=mapping, new_pack=True)
    args = {"pack_id": NEW, "role": "generate", "base_plugin_id": None, "provider_plugin_id": RECEIVED}
    args |= {**new, "note": ""}
    for name in ("on_card", "onCard", "confirmed"):
        assert "grant" not in room.desk.approve("create_workflow_pack", {**args, name: True}).json()
    grant = room.desk.approve("create_workflow_pack", args).json()["grant"]
    body = create_workflow_body(args)
    assert room.desk.send(grant, "POST", "/workflows", {**body, "onCard": True}).status_code == 403
    assert room.desk.send(grant, "POST", "/workflows", body).status_code == 200
    assert room.records() == []


def test_a_new_pack_of_the_user_is_confirmed(room: Room) -> None:
    """Made through the app's own route, while the assistant is in Auto."""
    room.desk.mode("auto")
    ops = [{"op": "set_input", "node_id": "1", "input": "steps", "value": 40}]
    mapping = {"id": NEW, "role": "generate", "parameters": {}}
    staged = room.desk.user(
        "POST", f"/plugins/{BASE}/workflow/validate", {"ops": ops, "mapping": mapping, "newPack": True}
    )
    body = {k: staged[k] for k in ("proposalId", "workflowHash", "mappingHash")}
    room.desk.user("POST", "/workflows", {**body, "packId": NEW, "role": "generate"})
    assert [r["pluginId"] for r in room.records()] == [NEW]


def test_an_edit_keeps_a_new_pack_unconfirmed(room: Room, monkeypatch: pytest.MonkeyPatch) -> None:
    """Create without a card, then an edit, with or without one: still nobody confirmed the pack."""
    room.desk.mode("auto")
    _create(room, monkeypatch, BASE)
    room.reload()
    for mode in ("auto", "manual"):
        room.desk.mode(mode)
        assert any(NOTE in line for line in room.edit(NEW, 80)["diff"])
        assert not room.trusted(NEW)
    room.confirm(NEW)
    assert room.job(NEW) == "ran"


def test_a_request_of_the_agent_without_its_grant_is_not_the_users(room: Room) -> None:
    """Fails closed: no scope, or an assistant's request that holds no grant, is no user request."""
    state = room.desk.state
    assert not state.seen_by_user()
    for scope, seen in ((ProjectScope(), True), (ProjectScope(assistant=True), False)):
        token = request_scope.set(scope)
        try:
            assert state.seen_by_user() is seen
        finally:
            request_scope.reset(token)


def test_a_confirmation_of_a_pack_that_changed_meanwhile_is_refused(room: Room) -> None:
    """The dialog posts the hashes it showed: a pack edited since is not the one the user saw."""
    view = room.desk.user("GET", f"/plugins/{RECEIVED}/trust")
    shown = {k: view[k] for k in ("workflowHash", "mappingHash")}
    room.desk.mode("auto")
    room.edit()
    r = room.desk.client.post(f"/plugins/{RECEIVED}/trust", json=shown)
    assert r.status_code == 400 and "changed since inspection" in r.json()["error"]["message"]
    assert not room.trusted() and room.records() == []
    assert room.job() == "ProjectPluginUntrustedError" and room.ran == []
