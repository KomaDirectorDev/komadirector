"""The assistant's job runs on the plugin its card was shown for, not on one put in its place since.

The user's own routes edit the workflow packs here, and the calls go through the API the assistant's
tools use.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel
from test_approval_rules import Desk
from test_project_opening import AUTH, TOKEN
from test_workflow_editing import FakeWorkflowPlugin
from test_workflow_queue import Faults, RemoteServer, remote_plugin, serve

from komadirector import plugins as pl
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import CoreState
from komadirector.assistant.grants import generate_job
from komadirector.jobs import JobState

PACK, OTHER, BASE = "generate.pack", "generate.other", "generate.base"
TOOL = "generate_candidates"


class Pack(FakeWorkflowPlugin):
    """A project pack kept in `saved`, as a pack is kept in its folder: every load makes a new object."""

    def __init__(self, plugin_id: str, saved: dict[str, Any], ran: list[Any]) -> None:
        super().__init__(plugin_id, origin="project", workflow=saved.get(plugin_id))
        self.saved, self.ran = saved, ran
        self.network = saved.get("network", True)
        self.version = saved.get("version", "1.0.0")

    def apply_workflow_edit(self, *args: Any, **kwargs: Any) -> pl.WorkflowWriteResult:
        written = super().apply_workflow_edit(*args, **kwargs)
        self.saved[self.id] = copy.deepcopy(self._workflow)
        return written

    def run(self, job: pl.Job, settings: BaseModel, progress: pl.Progress) -> pl.Result:
        self.ran.append(self._workflow["1"]["inputs"]["steps"])
        return super().run(job, settings, progress)


class Bench:
    """An open project with two packs, one base plugin, and an assistant that asks for jobs."""

    def __init__(self, desk: Desk, saved: dict[str, Any], ran: list[Any]) -> None:
        self.desk, self.saved, self.ran = desk, saved, ran
        for pack in (PACK, OTHER):
            self.trust(pack)
        after, before = desk.ids[:2]
        self.ends = {"after": after, "before": before}
        self.args: dict[str, Any] = {}

    def asks_for(self, plugin_id: str) -> None:
        """Take the arguments the tool sends for this plugin."""
        self.desk.call(TOOL, plugin_id=plugin_id, **self.ends)
        self.args = self.desk.api.asked[-1][1]
        self.ran.clear()

    def trust(self, plugin_id: str) -> None:
        """The user confirms a pack on this machine."""
        view = self.desk.user("GET", f"/plugins/{plugin_id}/trust")
        hashes = {k: view[k] for k in ("workflowHash", "mappingHash")}
        self.desk.user("POST", f"/plugins/{plugin_id}/trust", hashes)

    def edit(self, plugin_id: str = PACK, steps: int = 35) -> None:
        """The user edits a pack in the app."""
        ops = [{"op": "set_input", "node_id": "1", "input": "steps", "value": steps}]
        staged = self.desk.user("POST", f"/plugins/{plugin_id}/workflow/validate", {"ops": ops})
        body = {k: staged[k] for k in ("proposalId", "workflowHash", "mappingHash")}
        self.desk.user("POST", f"/plugins/{plugin_id}/workflow/apply", body)

    def reload(self, **saved: Any) -> None:
        """The project's plugins are loaded again, some of them changed."""
        self.saved.update(saved)
        self.desk.state.reload_project_plugins()

    def while_the_card_is_open(self, change: Callable[[], None]) -> None:
        """`change` happens once, after the card is shown and before the user allows it."""
        user = self.desk.user

        def allow(method: str, path: str, body: Any = None) -> Any:
            if path.startswith("/assistant/approvals/"):
                self.desk.user = user  # type: ignore[method-assign]
                change()
            return user(method, path, body)

        self.desk.user = allow  # type: ignore[method-assign]

    def approve(self) -> dict[str, Any]:
        r = self.desk.approve(TOOL, self.args)
        assert r.status_code == 200, r.text
        answer: dict[str, Any] = r.json()
        return answer

    def send(self, grant: str) -> Any:
        return self.desk.send(grant, "POST", "/jobs", generate_job(self.args))

    @property
    def card(self) -> Any:
        return self.desk.service._entries[-1]

    def finish(self, r: Any) -> None:
        assert r.status_code < 300, r.text
        assert self.desk.state.jobs.wait(r.json()["id"], 60).state is JobState.SUCCEEDED


@pytest.fixture
def bench(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Bench]:
    monkeypatch.setenv("KOMADIRECTOR_CONFIG_DIR", str(tmp_path / "config"))
    saved: dict[str, Any] = {}
    ran: list[Any] = []
    registry = pl.PluginRegistry()
    registry.add(FakeWorkflowPlugin(BASE), pl.Source.BUILTIN, "base")

    def load(folder: Path) -> list[object]:
        return [Pack(i, saved, ran) for i in (PACK, OTHER, *saved.get("more", ()))]

    registry.register_project_loader(load, origin="packs")
    state = CoreState(plugins=registry)
    state.require_opening = False
    app = create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state)
    with TestClient(app, headers=AUTH) as client:
        yield Bench(Desk(tmp_path, state, client), saved, ran)


def test_a_card_for_a_pack_that_was_edited_meanwhile_starts_nothing(bench: Bench) -> None:
    """The user's way: the card is open, the pack is edited in the app, the card is allowed."""
    bench.asks_for(PACK)
    bench.while_the_card_is_open(bench.edit)
    answer = bench.desk.call(TOOL, plugin_id=PACK, **bench.ends)
    assert bench.ran == []
    assert bench.card.status == "outdated"
    assert "was not run" in answer and "or the plugin of its job, changed before the user answered" in answer
    bench.desk.call(TOOL, plugin_id=PACK, **bench.ends)  # asked for again, for the edited pack
    assert (bench.card.status, bench.card.external, bench.ran) == ("allowed", True, [35])


CHANGES: dict[str, tuple[str, Callable[[Bench], None]]] = {
    "edited": (PACK, lambda b: b.edit()),
    "another version": (PACK, lambda b: b.reload(version="2.0.0")),
    "put over a base plugin": (BASE, lambda b: b.reload(more=(BASE,))),
}


@pytest.mark.parametrize("network", [True, False])
@pytest.mark.parametrize("change", CHANGES)
def test_a_replaced_plugin_ends_the_card_and_the_approval(bench: Bench, change: str, network: bool) -> None:
    """Whether the card said external or not: the other plugin can be local for the same reasons."""
    plugin_id, happens = CHANGES[change]
    bench.reload(network=network)
    bench.asks_for(plugin_id)
    grant = bench.approve()["grant"]
    bench.while_the_card_is_open(lambda: happens(bench))
    assert bench.approve() == {"granted": False, "grant": None, "reason": "outdated"}
    assert bench.card.status == "outdated"

    r = bench.send(grant)  # allowed before the change
    assert (r.status_code, r.json()["error"]["type"]) == (409, "ApprovalOutdatedError")
    assert "ask for the job again" in r.json()["error"]["message"]
    assert bench.send(grant).status_code == 403  # the approval is over
    assert bench.ran == []

    if plugin_id == BASE:
        bench.trust(BASE)
    bench.finish(bench.send(bench.approve()["grant"]))
    assert len(bench.ran) == 1


def test_a_pack_edited_after_its_approval_starts_nothing(bench: Bench) -> None:
    """The agent's tool gets the reason, and its next call is asked for again."""
    bench.asks_for(PACK)
    bench.desk.api.then = bench.edit
    with pytest.raises(ToolError, match="ask for the job again"):
        bench.desk.call(TOOL, plugin_id=PACK, **bench.ends)
    assert bench.ran == []
    bench.desk.api.then = lambda: None
    bench.desk.call(TOOL, plugin_id=PACK, **bench.ends)
    assert bench.ran == [35]


@pytest.mark.parametrize("plugin_id", [PACK, BASE])
def test_a_reload_and_an_edit_of_another_pack_change_nothing(bench: Bench, plugin_id: str) -> None:
    """Every edit makes new objects of all packs; they are the same plugins."""
    bench.asks_for(plugin_id)
    before = bench.desk.state.plugins.get(PACK)
    grant = bench.approve()["grant"]
    bench.while_the_card_is_open(lambda: bench.edit(OTHER))
    second = bench.approve()
    assert bench.desk.state.plugins.get(PACK) is not before
    assert second["granted"]
    for given in (grant, second["grant"]):
        bench.finish(bench.send(given))


def test_a_job_the_user_starts_runs_on_the_edited_pack(bench: Bench) -> None:
    bench.asks_for(PACK)
    bench.edit()
    job = bench.desk.user("POST", "/jobs", generate_job(bench.args))
    assert bench.desk.state.jobs.wait(job["id"], 60).state is JobState.SUCCEEDED
    assert bench.ran == [35]


def test_auto_decides_again_for_a_plugin_replaced_while_it_decided(bench: Bench) -> None:
    bench.reload(network=False)
    bench.asks_for(PACK)
    bench.desk.mode("auto")
    service, now = bench.desk.service, bench.desk.service.plugin_identity
    looks: list[pl.PluginIdentity | None] = []

    def identity(plugin_id: str) -> pl.PluginIdentity | None:
        found = now(plugin_id)
        assert found is not None
        looks.append(replace(found, version="0") if not looks else found)
        return looks[-1]

    service.plugin_identity = identity
    grant = bench.approve()["grant"]
    assert (bench.card.status, len(looks)) == ("auto", 4)  # decided twice, compared twice
    bench.finish(bench.send(grant))


def test_an_unreadable_pack_is_another_one_and_quotes_nothing(caplog: pytest.LogCaptureFixture) -> None:
    plugin = FakeWorkflowPlugin(PACK)
    entry = pl.Registered(cast(pl.Plugin, plugin), pl.Source.PROJECT, "packs")
    readable = pl.plugin_identity(entry)

    def fail(folder: Path | None = None) -> Any:
        raise pl.WorkflowEditError("WORDS_OF_THE_PACK")

    plugin.read_workflow_pack = fail  # type: ignore[method-assign, assignment]
    assert pl.plugin_identity(entry) != readable
    assert pl.plugin_identity(entry) == pl.plugin_identity(entry)
    assert "WorkflowEditError" in caplog.text and "WORDS_OF_THE_PACK" not in caplog.text


# ------------------------------------------------------------------ packs on a remote server


@pytest.fixture
def far(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Bench, Faults]]:
    """The same two packs, each kept on a server of its own; the core has no pack of the project."""
    monkeypatch.setenv("KOMADIRECTOR_CONFIG_DIR", str(tmp_path / "config"))
    ran: list[Any] = []
    faults = Faults()
    served = [Pack(i, {}, ran) for i in (PACK, OTHER)]
    with serve(served[0], monkeypatch) as (url, secret), serve(served[1], monkeypatch) as (url2, _):
        registry = pl.PluginRegistry()
        for pack, at in zip(served, (url, url2), strict=True):
            proxy = remote_plugin(RemoteServer(at, pack, secret), faults if pack is served[0] else Faults())
            proxy.describe()
            registry.add(proxy, pl.Source.FOLDER, f"{pack.id}.plugin.json")
        state = CoreState(plugins=registry)
        state.require_opening = False
        app = create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state)
        with TestClient(app, headers=AUTH) as client:
            yield Bench(Desk(tmp_path, state, client), {}, ran), faults
        registry.close()


def revert(bench: Bench) -> None:
    """The user takes the pack back to its base in the app."""
    bench.desk.user("POST", f"/plugins/{PACK}/workflow/revert", {})


def lose_the_answer(bench: Bench, faults: Faults) -> None:
    """The user edits the pack, the server writes it, and its answer never arrives."""
    ops = [{"op": "set_input", "node_id": "1", "input": "steps", "value": 35}]
    staged = bench.desk.user("POST", f"/plugins/{PACK}/workflow/validate", {"ops": ops})
    faults.lose_reply.add("/workflow/apply")
    body = {k: staged[k] for k in ("proposalId", "workflowHash", "mappingHash")}
    r = bench.desk.client.post(f"/plugins/{PACK}/workflow/apply", json=body)
    assert r.json()["error"]["type"] == "WorkflowOutcomeUnknownError"


REMOTE_CHANGES: dict[str, tuple[int, Callable[[Bench, Faults], None]]] = {
    "edited": (35, lambda b, f: b.edit()),
    "reverted": (20, lambda b, f: revert(b)),
    "outcome unknown": (35, lose_the_answer),
}


@pytest.mark.parametrize("change", REMOTE_CHANGES)
def test_a_remote_pack_changed_in_the_app_ends_the_card_and_the_approval(
    far: tuple[Bench, Faults], change: str
) -> None:
    bench, faults = far
    steps, happens = REMOTE_CHANGES[change]
    if change == "reverted":
        bench.edit(steps=50)
    bench.asks_for(PACK)
    grant = bench.approve()["grant"]
    bench.while_the_card_is_open(lambda: happens(bench, faults))
    assert bench.approve() == {"granted": False, "grant": None, "reason": "outdated"}
    assert bench.card.status == "outdated"
    r = bench.send(grant)  # allowed before the change
    assert (r.status_code, r.json()["error"]["type"]) == (409, "ApprovalOutdatedError")
    assert bench.ran == []
    bench.finish(bench.send(bench.approve()["grant"]))  # asked for again
    assert bench.ran == [steps]


def test_a_write_that_is_confirmed_later_counts_again(far: tuple[Bench, Faults]) -> None:
    """It may have reached the server after the approval that was given meanwhile."""
    bench, faults = far
    bench.asks_for(PACK)
    lose_the_answer(bench, faults)
    grant = bench.approve()["grant"]
    ops = [{"op": "set_input", "node_id": "1", "input": "steps", "value": 40}]
    bench.desk.user("POST", f"/plugins/{PACK}/workflow/validate", {"ops": ops})  # asks what became of it
    assert bench.send(grant).status_code == 409
    assert bench.ran == []


def test_another_remote_pack_a_refused_edit_and_a_new_description_change_nothing(
    far: tuple[Bench, Faults],
) -> None:
    bench, _ = far
    bench.asks_for(PACK)
    grant = bench.approve()["grant"]

    def meanwhile() -> None:
        bench.edit(OTHER)
        body = {"proposalId": "none", "workflowHash": "0", "mappingHash": "0"}
        assert bench.desk.client.post(f"/plugins/{PACK}/workflow/apply", json=body).status_code == 400
        proxy: Any = bench.desk.state.plugins.get(PACK)
        proxy.describe()  # as after a restart
        bench.desk.state.reload_project_plugins()

    bench.while_the_card_is_open(meanwhile)
    second = bench.approve()
    assert second["granted"]
    for given in (grant, second["grant"]):
        bench.finish(bench.send(given))
    assert bench.ran == [20, 20]


# ------------------------------------------------------------------ edits of the assistant itself


def staged(bench: Bench, steps: int = 77, **more: Any) -> dict[str, Any]:
    """The assistant validates an edit of the pack; what its next tool names."""
    ops = [{"op": "set_input", "node_id": "1", "input": "steps", "value": steps}]
    answer = json.loads(bench.desk.call("validate_workflow_edit", plugin_id=PACK, ops=ops, **more))
    hashes = {"workflow_hash": answer["workflowHash"], "mapping_hash": answer["mappingHash"]}
    return {"proposal_id": answer["proposalId"], **hashes}


def waiting_job(bench: Bench) -> Any:
    """A job on the pack that was approved with 20 steps and waits in the queue."""
    bench.asks_for(PACK)
    grant = bench.approve()["grant"]
    bench.desk.state.jobs.pause()
    return bench.send(grant)


def answer_cards(bench: Bench, allow: bool) -> None:
    user = bench.desk.user

    def answered(method: str, path: str, body: Any = None) -> Any:
        if path.startswith("/assistant/approvals/"):
            body = {**body, "allow": allow}
        return user(method, path, body)

    bench.desk.user = answered  # type: ignore[method-assign]


@pytest.mark.parametrize("mode", ["auto", "always"])
@pytest.mark.parametrize("allow", [False, True])
def test_the_assistant_asks_before_it_edits_a_remote_pack(
    far: tuple[Bench, Faults], mode: str, allow: bool
) -> None:
    """A job in the queue runs the pack the server has when it starts, so the user decides."""
    bench, _ = far
    job = waiting_job(bench)
    bench.desk.mode(mode)
    edit = staged(bench)
    answer_cards(bench, allow)
    bench.desk.call("apply_workflow_edit", plugin_id=PACK, **edit)
    shown = bench.card
    bench.desk.state.jobs.resume()
    bench.finish(job)
    assert (shown.title, shown.external) == ("apply_workflow_edit", True)
    assert shown.status == ("allowed" if allow else "denied")
    assert bench.ran == [77 if allow else 20]


def gone(bench: Bench) -> None:
    """The project pack goes away, so the id is the remote plugin's again."""
    bench.desk.state.plugins.unregister_project_plugin(PACK)


def held_steps(bench: Bench) -> Any:
    """The steps in the pack that the plugin with the id has now."""
    plugin: Any = bench.desk.state.plugins.get(PACK)
    return plugin.read_workflow_pack().workflow["1"]["inputs"]["steps"]


@pytest.mark.parametrize("mode", ["auto", "always"])
@pytest.mark.parametrize("allow", [False, True])
def test_a_project_pack_that_comes_and_goes_hides_no_edit_of_a_remote_pack(
    far: tuple[Bench, Faults], mode: str, allow: bool
) -> None:
    """The remote plugin validated the edit and writes it, whichever plugin has the id in between."""
    bench, _ = far
    plugins = bench.desk.state.plugins
    bench.desk.mode(mode)
    edit = staged(bench)
    plugins.register_project_plugin(Pack(PACK, {}, []), origin="packs")
    bench.desk.api.then = lambda: gone(bench)
    answer_cards(bench, allow)
    bench.desk.call("apply_workflow_edit", plugin_id=PACK, **edit)
    gone(bench)
    assert (bench.card.title, bench.card.external) == ("apply_workflow_edit", True)
    assert bench.card.status == ("allowed" if allow else "denied")
    assert held_steps(bench) == (77 if allow else 20)


def test_an_edit_validated_by_a_project_pack_never_reaches_the_remote_one(
    far: tuple[Bench, Faults],
) -> None:
    """Allowed without a card for the project pack, and the remote pack has the same content."""
    bench, _ = far
    plugins = bench.desk.state.plugins
    plugins.register_project_plugin(Pack(PACK, {}, []), origin="packs")
    bench.desk.mode("auto")
    edit = staged(bench)
    bench.desk.api.then = lambda: gone(bench)
    with pytest.raises(ToolError, match="staged workflow proposal belongs to a different project"):
        bench.desk.call("apply_workflow_edit", plugin_id=PACK, **edit)
    assert bench.card.status == "auto"
    assert held_steps(bench) == 20


def test_a_reload_after_the_validation_asks_and_a_new_validation_does_not(bench: Bench) -> None:
    """A reload makes new objects of the same packs; the old edit was never written after one."""
    bench.desk.mode("auto")
    edit = staged(bench)
    bench.reload()
    with pytest.raises(ToolError, match="validate the edit again"):
        bench.desk.call("apply_workflow_edit", plugin_id=PACK, **edit)
    assert bench.card.status == "allowed"
    assert held_steps(bench) == 20
    edit = staged(bench)
    answer_cards(bench, False)
    bench.desk.call("apply_workflow_edit", plugin_id=PACK, **edit)
    assert bench.card.status == "auto"
    assert held_steps(bench) == 77


@pytest.mark.parametrize("mode", ["auto", "always"])
def test_an_edit_of_a_pack_in_this_process_needs_no_card(bench: Bench, mode: str) -> None:
    bench.desk.mode(mode)
    edit = staged(bench)
    answer_cards(bench, False)
    bench.desk.call("apply_workflow_edit", plugin_id=PACK, **edit)
    assert (bench.card.title, bench.card.status) == ("apply_workflow_edit", "auto")
    assert bench.saved[PACK]["1"]["inputs"]["steps"] == 77


def test_a_new_pack_on_a_server_needs_no_card_and_changes_no_waiting_job(far: tuple[Bench, Faults]) -> None:
    """The core sends it as one that must not exist yet, so it replaces no pack a job could wait for."""
    bench, _ = far
    job = waiting_job(bench)
    bench.desk.mode("auto")
    mapping = {"id": "generate.mine", "role": "generate", "parameters": {}}
    new = staged(bench, mapping=mapping, new_pack=True)
    answer_cards(bench, False)
    bench.desk.call("create_workflow_pack", pack_id="generate.mine", role="generate", **new)
    assert (bench.card.title, bench.card.status) == ("create_workflow_pack", "auto")
    bench.desk.state.jobs.resume()
    bench.finish(job)
    assert bench.ran == [20]


def test_an_edit_whose_target_is_gone_is_not_safe_without_a_card(bench: Bench) -> None:
    safe = bench.desk.service.workflow_auto_safe
    edit = staged(bench)
    assert safe("apply_workflow_edit", {"plugin_id": PACK, **edit})
    for target in ({}, {"plugin_id": None}, {"plugin_id": "generate.unknown"}):
        assert not safe("apply_workflow_edit", {**target, **edit})
    bench.desk.state.plugins.unregister_project_plugin(PACK)
    assert not safe("apply_workflow_edit", {"plugin_id": PACK, **edit})
