"""Values from outside the core in workflow-pack logs and error bodies.

A remote store's validation, or a pack that came with a project, chooses ids, roles and node names. They
reach messages only escaped and cut (`logs.outside`), and default-level logs of a validation not at all.
"""

from __future__ import annotations

import logging
import unicodedata
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from test_workflow_editing import FakeWorkflowPlugin
from test_workflow_queue import Core, Faults, RemoteServer, error_type, make_core, remote_plugin, serve

from komadirector import plugins as pl

READABLE = "만화-컷"
LINE = f"{READABLE}\r\nERROR core forged: line\x1b[31m\x00\x85\u2028\u202e"
"""Line breaks, control characters and a direction override after text that must stay readable."""
LONG = LINE + "x" * 5000
ROUTES = "komadirector.api.workflow_routes"


def named(core: Core) -> Core:
    """`core`, whose client names the open project's opening with every change, as the UI does."""
    core.client.headers["X-Project-Opening"] = core.state.current_opening()
    return core


@pytest.fixture
def remote_core(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[tuple[Core, RemoteServer, Faults]]:
    plugin, faults = FakeWorkflowPlugin("generate.remote-graph", origin="remote"), Faults()
    with serve(plugin, monkeypatch) as (url, secret):
        server = RemoteServer(url, plugin, secret)
        proxy = remote_plugin(server, faults)
        try:
            with make_core(tmp_path, proxy) as core:
                yield named(core), server, faults
        finally:
            proxy.close()


def assert_safe(text: str, limit: int = 500) -> None:
    """`text` is one bounded line without control, separator or direction characters."""
    unsafe = [c for c in text if unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp")]
    assert unsafe == []
    assert len(text) < limit, len(text)


def route_lines(caplog: pytest.LogCaptureFixture, level: int = logging.DEBUG) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == ROUTES and r.levelno >= level]


def stage(core: Core, server: RemoteServer, faults: Faults, mapping: dict[str, Any]) -> dict[str, Any]:
    """Stage a new pack whose validated mapping, as the remote returns it, is `mapping`."""
    faults.answer["/workflow/validate"] = {
        "ok": True,
        "liveChecked": True,
        "usesOnlyBuiltinNodes": True,
        "workflow": {},
        "mapping": mapping,
        "workflowHash": "w",
        "mappingHash": "m",
    }
    response = core.validate(server.plugin.id, [], newPack=True)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    assert body["proposalId"], body
    return body


def create(core: Core, staged: dict[str, Any], pack_id: str, **extra: Any) -> Any:
    body = {
        "packId": pack_id,
        "role": "generate",
        "proposalId": staged["proposalId"],
        "workflowHash": "w",
        "mappingHash": "m",
    }
    return core.client.post("/workflows", json=body | extra)


def refusal(response: Any, limit: int = 500) -> str:
    """The message of a 400 `WorkflowEditError`, whose body keeps its shape and is safe to show."""
    assert response.status_code == 400, response.text
    assert set(response.json()) == {"error"}
    assert set(response.json()["error"]) == {"type", "message"}
    assert error_type(response) == "WorkflowEditError"
    message = str(response.json()["error"]["message"])
    assert_safe(message, limit)
    return message


@pytest.mark.parametrize("target", [LONG, "generate.remote-choice", [LONG]], ids=["hostile", "plain", "list"])
def test_a_remote_new_pack_id_is_logged_only_at_debug_level(
    remote_core: tuple[Core, RemoteServer, Faults], caplog: pytest.LogCaptureFixture, target: Any
) -> None:
    core, server, faults = remote_core
    caplog.set_level("DEBUG")
    stage(core, server, faults, {"id": target, "role": "generate"})
    shown = READABLE if target != "generate.remote-choice" else target
    default = route_lines(caplog, logging.INFO)
    assert not [line for line in default if shown in line or "forged" in line]
    assert any("validated and staged" in line and server.plugin.id in line for line in default)
    detail = [line for line in route_lines(caplog) if shown in line]
    assert len(detail) == 1
    assert_safe(detail[0])


@pytest.mark.parametrize("value", [LINE, LONG], ids=["control", "long"])
def test_a_refused_create_shows_a_remote_id_or_role_escaped_and_cut(
    remote_core: tuple[Core, RemoteServer, Faults], caplog: pytest.LogCaptureFixture, value: str
) -> None:
    core, server, faults = remote_core
    caplog.set_level("DEBUG")
    wanted = "generate.new-pack"

    # The id the remote validated is not the one asked for.
    message = refusal(create(core, stage(core, server, faults, {"id": value, "role": "generate"}), wanted))
    assert READABLE in message and repr(wanted) in message

    # An id that is not text: the staged target is its text, so only the mapping check refuses it.
    odd = [value]
    message = refusal(create(core, stage(core, server, faults, {"id": odd}), str(odd)))
    assert "the validated mapping names pack" in message and READABLE in message

    # The role the remote validated is not the one asked for.
    message = refusal(create(core, stage(core, server, faults, {"id": wanted, "role": value}), wanted))
    assert "has role" in message and READABLE in message and "'generate'" in message

    for line in route_lines(caplog):
        assert_safe(line)


@pytest.mark.parametrize("value", [LINE, LONG], ids=["control", "long"])
def test_a_refused_create_shows_requested_values_escaped_and_cut(
    remote_core: tuple[Core, RemoteServer, Faults], value: str
) -> None:
    core, server, faults = remote_core
    staged = stage(core, server, faults, {"id": "generate.new-pack", "role": "generate"})
    for response in (
        create(core, staged, value),
        create(core, staged, "generate.new-pack", providerPluginId=value),
        create(core, staged | {"proposalId": value}, "generate.new-pack"),
        core.apply(server.plugin.id, staged | {"proposalId": value}),
    ):
        assert READABLE in refusal(response)


def test_an_ordinary_non_ascii_id_is_shown_as_it_is(
    remote_core: tuple[Core, RemoteServer, Faults],
) -> None:
    core, server, faults = remote_core
    staged = stage(core, server, faults, {"id": "generate.만화-漫画-é"})
    assert "'generate.만화-漫画-é'" in refusal(create(core, staged, "generate.new-pack"))


@pytest.mark.parametrize("lost", [False, True], ids=["committed", "unknown"])
def test_a_create_under_a_remote_id_keeps_its_log_lines_and_errors_safe(
    remote_core: tuple[Core, RemoteServer, Faults], caplog: pytest.LogCaptureFixture, lost: bool
) -> None:
    """The request may repeat the id the remote chose; every later line and message names it escaped."""
    core, server, faults = remote_core
    caplog.set_level("DEBUG")
    staged = stage(core, server, faults, {"id": LONG, "role": "generate"})
    if lost:
        faults.answer["/workflow/create"] = {"pluginId": "generate.other-graph"}
        faults.refuse.add("/resolve")
    else:
        faults.answer["/workflow/create"] = {"pluginId": LONG}
    answer = create(core, staged, LONG)
    if lost:
        assert (answer.status_code, error_type(answer)) == (409, "WorkflowOutcomeUnknownError")
        assert_safe(answer.json()["error"]["message"])
        fenced = create(core, stage(core, server, faults, {"id": LONG, "role": "generate"}), LONG)
        assert (fenced.status_code, error_type(fenced)) == (409, "WorkflowTargetFencedError")
        assert_safe(fenced.json()["error"]["message"])
    else:
        assert answer.status_code == 200, answer.text
    assert [line for line in route_lines(caplog, logging.INFO) if READABLE in line]
    for line in route_lines(caplog):
        assert_safe(line)


def test_a_refused_trust_shows_the_packs_node_names_escaped_and_cut(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    plugin = FakeWorkflowPlugin("generate.local-graph")
    first = pl.WorkflowNodeSafety(class_type=LONG, tier="blocked", reason=f"may run code\n{LONG}")
    rest = [
        pl.WorkflowNodeSafety(class_type=f"Node{i}", tier="blocked", reason="may run code")
        for i in range(400)
    ]
    report = pl.WorkflowSafetyReport(
        ok=False, workflow_hash="w", mapping_hash="m", blocked_nodes=[first, *rest]
    )
    monkeypatch.setattr(plugin, "check_workflow_safety", lambda: report)
    body = {"workflowHash": "w", "mappingHash": "m"}
    with make_core(tmp_path, plugin) as core:
        message = refusal(named(core).client.post(f"/plugins/{plugin.id}/trust", json=body), limit=1000)
    assert READABLE in message and "may run code" in message
    assert "'Node0'" in message and "more" in message


FILLER = "a" * 200
"""Every id below is a valid plugin id (they have no length limit) that must not be shown whole."""


def assert_cut(response: Any, status: int, kind: str) -> str:
    """The message of an error of this status and type, which names an id but never all of it."""
    assert (response.status_code, error_type(response)) == (status, kind), response.text
    assert set(response.json()["error"]) == {"type", "message"}
    message = str(response.json()["error"]["message"])
    assert_safe(message)
    assert "generate.a" in message and FILLER not in message
    return message


def test_a_long_provider_id_is_cut_in_logs_and_errors(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    provider = FakeWorkflowPlugin(f"generate.{FILLER}")
    other = FakeWorkflowPlugin(f"generate.{FILLER}-other")
    caplog.set_level("DEBUG")
    with make_core(tmp_path, provider, other) as core:
        named(core)
        mapping = {"id": "generate.new-pack", "role": "generate"}
        new = core.validate(provider.id, [], mapping=mapping, newPack=True).json()
        hashes = {"workflowHash": new["workflowHash"], "mappingHash": new["mappingHash"]}
        validated = [line for line in route_lines(caplog) if line.startswith("new workflow pack")]
        assert len(validated) == 2  # the INFO line and its debug line
        assert not [line for line in validated if FILLER in line]

        body = hashes | {"proposalId": new["proposalId"], "packId": "generate.new-pack", "role": "generate"}
        refused = core.client.post("/workflows", json=body | {"providerPluginId": other.id})
        assert "was validated by" in assert_cut(refused, 400, "WorkflowEditError")

        # Another plugin's proposal, a renamed pack, and the lines of a write, a revert and a trust.
        staged = core.staged(provider.id)
        refused = core.apply(other.id, staged)
        assert "was staged for" in assert_cut(refused, 400, "WorkflowEditError")
        renamed = core.validate(provider.id, mapping=mapping).json()
        refused = core.apply(provider.id, renamed)
        assert "keeps its pack id" in assert_cut(refused, 400, "WorkflowEditError")
        assert core.apply(provider.id, staged).status_code == 200
        assert core.client.post(f"/plugins/{provider.id}/workflow/revert", json={}).status_code == 200
        trust = f"/plugins/{provider.id}/trust"
        assert_cut(
            core.client.post(trust, json={"workflowHash": "w", "mappingHash": "m"}), 400, "WorkflowEditError"
        )
        view = core.client.get(trust).json()
        seen = {"workflowHash": view["workflowHash"], "mappingHash": view["mappingHash"]}
        assert core.client.post(trust, json=seen).status_code == 200

        provider.conditional = False
        assert "not edited" in assert_cut(core.validate(provider.id), 400, "WorkflowEditError")

        with pytest.raises(pl.WorkflowEditError) as changed:
            core.state.proposals.peek(
                new["proposalId"],
                workflow_hash=new["workflowHash"],
                mapping_hash=new["mappingHash"],
                project_folder=core.folder,
                provider=other,
            )
        assert "changed since proposal" in str(changed.value) and FILLER not in str(changed.value)
    lines = route_lines(caplog)
    for part in ("applied to", "reverted", "trusted", "names another pack", "no conditional writes"):
        assert [line for line in lines if part in line and "generate.a" in line], part
    assert not [line for line in lines if FILLER in line]


def test_a_long_id_of_a_plugin_without_a_workflow_is_cut(tmp_path: Path) -> None:
    plugin = FakeWorkflowPlugin(f"generate.{FILLER}")
    plugin.supports_workflow_edit = lambda: False  # type: ignore[attr-defined]
    seen = {"workflowHash": "w", "mappingHash": "m"}
    with make_core(tmp_path, plugin) as core:
        client = named(core).client
        for response in (
            client.get(f"/plugins/{plugin.id}/workflow"),
            client.get(f"/plugins/{plugin.id}/trust"),
            client.post(f"/plugins/{plugin.id}/trust", json=seen),
        ):
            assert_cut(response, 400, "WorkflowEditError")


def test_an_unknown_plugin_id_in_the_url_is_cut_in_the_404(tmp_path: Path) -> None:
    url = f"/plugins/generate.{FILLER}"
    seen = {"workflowHash": "w", "mappingHash": "m"}
    with make_core(tmp_path, FakeWorkflowPlugin("generate.local-graph")) as core:
        client = named(core).client
        for response in (
            client.get(f"{url}/workflow"),
            client.get(f"{url}/trust"),
            client.post(f"{url}/trust", json=seen),
        ):
            assert "no plugin 'generate.a" in assert_cut(response, 404, "PluginNotFoundError")
