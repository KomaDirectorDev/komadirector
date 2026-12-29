"""Generic workflow-editing interface, core routes, staged hash-bound grants, permission modes,
MCP tools (with scripted ACP agent), RemotePlugin wire capability, and project-local run-time
safety & machine trust.

Uses only generic fake plugins (no backend-specific names in core tests, `AGENTS.md` Principle 1).
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
import uvicorn
from child_state import stop_child
from direct_python import PYTHON
from fastapi.testclient import TestClient
from opening_client import following_client
from PIL import Image
from pydantic import BaseModel

from komadirector.api import ApiConfig, CoreState, create_app
from komadirector.assistant import AssistantService, permissions
from komadirector.assistant.approval_rules import World, steps_of
from komadirector.assistant.grants import (
    Done,
    apply_workflow_body,
    create_workflow_body,
    revert_workflow_body,
)
from komadirector.assistant.service import AssistantThread
from komadirector.plugins import (
    WIRE_CAPABILITY_WORKFLOW_EDIT,
    Health,
    Job,
    ModelLicence,
    PluginRegistry,
    Progress,
    Result,
    Role,
    Source,
    WorkflowBase,
    WorkflowBaseChangedError,
    WorkflowDiffChange,
    WorkflowDiffView,
    WorkflowEditError,
    WorkflowNodeSafety,
    WorkflowNodeSearchResult,
    WorkflowPackRead,
    WorkflowRevisionSummary,
    WorkflowSafetyReport,
    WorkflowValidationIssue,
    WorkflowValidationResult,
    WorkflowWriteResult,
    is_workflow_editable,
)
from komadirector.plugins.runners import Manifest, RemotePlugin
from komadirector.plugins.server import create_plugin_server
from komadirector.workflows import WorkflowProposalStore

TOKEN = "workflow-test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
FAKE_AGENT = [sys.executable, str(Path(__file__).with_name("fake_acp_agent.py"))]
"""Not `PYTHON`: the core that starts it is plain `komadirector serve`, without `direct_python`."""


def _sha(obj: Any) -> str:
    return hashlib.sha256((json.dumps(obj, sort_keys=True) + "\n").encode("utf-8")).hexdigest()


class _FakeSettings(BaseModel):
    steps: int = 20


class FakeWorkflowPlugin:
    """In-memory generic WorkflowEditable plugin for core tests."""

    def __init__(
        self,
        plugin_id: str = "generate.fake-graph",
        *,
        origin: str = "bundled",
        workflow: dict[str, Any] | None = None,
        mapping: dict[str, Any] | None = None,
        blocked: bool = False,
        custom: bool = False,
        adds_unknown_licence: bool = False,
        live_checked: bool = True,
    ) -> None:
        self.id = plugin_id
        self.version = "1.0.0"
        self.role = Role.GENERATE
        self.capabilities = frozenset({"two_references"})
        self.settings_schema = _FakeSettings
        self.resource = "cpu"
        self.network = False
        self.uses_seed = True
        self._origin = origin
        self._workflow: dict[str, Any] = copy.deepcopy(
            workflow or {"1": {"class_type": "BaseNode", "inputs": {"steps": 20}}}
        )
        self._mapping: dict[str, Any] = copy.deepcopy(
            mapping or {"id": plugin_id, "role": "generate", "parameters": {"steps": {"default": 20}}}
        )
        self._blocked = blocked
        self._custom = custom
        self._adds_unknown_licence = adds_unknown_licence
        self._live_checked = live_checked
        self._revision: str | None = "r0001" if origin == "project" else None
        self._revisions: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        self._base_wf = copy.deepcopy(self._workflow)
        self._base_map = copy.deepcopy(self._mapping)
        self.conditional = True
        """Whether its writes compare an expected base (the core edits only such plugins)."""
        self.created: list[str] = []

    def health(self) -> Health:
        return Health.ok()

    def run(self, job: Job, settings: BaseModel, progress: Progress) -> Result:
        out = job.output_dir / "out.png"
        Image.new("RGB", (8, 8), (120, 130, 140)).save(out)
        return Result.success([out], seed=job.seed, model=self.id)

    def read_workflow_pack(self, project_folder: Path | None = None) -> WorkflowPackRead:
        return WorkflowPackRead(
            plugin_id=self.id,
            role=self.role.value,
            origin=self._origin,  # type: ignore[arg-type]
            workflow=copy.deepcopy(self._workflow),
            mapping=copy.deepcopy(self._mapping),
            workflow_hash=_sha(self._workflow),
            mapping_hash=_sha(self._mapping),
            revision=self._revision,
            revisions=[
                WorkflowRevisionSummary(
                    id=rid,
                    created_at="2026-12-14T00:00:00+00:00",
                    workflow_hash=_sha(wf),
                    mapping_hash=_sha(mp),
                )
                for rid, wf, mp in self._revisions
            ],
        )

    def list_workflow_nodes(
        self,
        *,
        query: str = "",
        category: str = "",
        input_type: str = "",
        output_type: str = "",
        tiers: Sequence[str] | None = None,
        offset: int = 0,
        limit: int = 20,
        include_choices_for: Sequence[str] = (),
    ) -> WorkflowNodeSearchResult:
        catalog: list[dict[str, Any]] = [
            {"classType": "BaseNode", "category": "core", "tier": "builtin", "inputs": [], "outputs": []},
            {"classType": "SharpenNode", "category": "image", "tier": "builtin", "inputs": [], "outputs": []},
            {
                "classType": "CustomFilter",
                "category": "custom",
                "tier": "custom",
                "inputs": [],
                "outputs": [],
            },
        ]
        items = [
            item
            for item in catalog
            if (not query or query.lower() in str(item["classType"]).lower())
            and (not category or str(item["category"]).startswith(category))
            and (not tiers or str(item["tier"]) in tiers)
        ]
        page = items[offset : offset + limit]
        return WorkflowNodeSearchResult(
            total=len(items),
            offset=offset,
            limit=limit,
            next_offset=offset + len(page) if offset + len(page) < len(items) else None,
            items=page,
        )

    def validate_workflow_edit(
        self,
        *,
        workflow: dict[str, Any] | None = None,
        mapping: dict[str, Any] | None = None,
        ops: Sequence[dict[str, Any]] | None = None,
        new_pack: bool = False,
    ) -> WorkflowValidationResult:
        wf = copy.deepcopy(self._workflow if workflow is None else workflow)
        mp = copy.deepcopy(self._mapping if mapping is None else mapping)
        if ops:
            for item in ops:
                if item.get("op") == "set_input":
                    wf[item["node_id"]]["inputs"][item["input"]] = item["value"]
        issues: list[WorkflowValidationIssue] = []
        nodes: list[WorkflowNodeSafety] = []
        has_custom = self._custom
        has_blocked = self._blocked
        for node in wf.values():
            ct = str(node.get("class_type", ""))
            if ct == "BlockedNode":
                has_blocked = True
                nodes.append(WorkflowNodeSafety(class_type=ct, tier="blocked", reason="blocked by policy"))
                issues.append(
                    WorkflowValidationIssue(
                        severity="error", code="BLOCKED_NODE_POLICY", message="blocked", class_type=ct
                    )
                )
            elif ct == "CustomFilter":
                has_custom = True
                nodes.append(
                    WorkflowNodeSafety(
                        class_type=ct, tier="custom", package="custom_pkg", reason="custom node"
                    )
                )
                issues.append(
                    WorkflowValidationIssue(
                        severity="warning", code="CUSTOM_NODE", message="custom node", class_type=ct
                    )
                )
            else:
                nodes.append(WorkflowNodeSafety(class_type=ct, tier="builtin", reason="built-in"))
        if self._custom and not any(n.tier == "custom" for n in nodes):
            nodes.append(
                WorkflowNodeSafety(
                    class_type="CustomFilter", tier="custom", package="custom_pkg", reason="custom node"
                )
            )
        ok = not any(i.severity == "error" for i in issues)
        uses_builtin = self._live_checked and not has_custom and not has_blocked
        return WorkflowValidationResult(
            ok=ok,
            live_checked=self._live_checked,
            uses_only_builtin_nodes=uses_builtin,
            adds_unknown_licence_model=self._adds_unknown_licence,
            nodes=nodes,
            issues=issues,
            diff=WorkflowDiffView(
                summary="1 value changed",
                lines=["Node 1: updated"],
                changes=[
                    WorkflowDiffChange(section="value", action="changed", subject="1", text="Node 1: updated")
                ],
                changes_models=self._adds_unknown_licence,
            ),
            workflow=wf,
            mapping=mp,
            workflow_hash=_sha(wf),
            mapping_hash=_sha(mp),
            before_workflow_hash=None if new_pack else _sha(self._workflow),
            before_mapping_hash=None if new_pack else _sha(self._mapping),
        )

    def supports_conditional_workflow_write(self) -> bool:
        return self.conditional

    def workflow_target(self) -> str | None:
        return None

    def _check(self, expected: WorkflowBase | None) -> None:
        if expected is not None and not expected.matches(_sha(self._workflow), _sha(self._mapping)):
            raise WorkflowBaseChangedError("the pack changed since the edit was validated")

    def apply_workflow_edit(
        self,
        project_folder: Path | None,
        workflow: dict[str, Any],
        mapping: dict[str, Any],
        *,
        diff: dict[str, Any] | None = None,
        note: str = "",
        expected: WorkflowBase | None = None,
        operation_key: str | None = None,
    ) -> WorkflowWriteResult:
        self._check(expected)
        before_wf, before_map = _sha(self._workflow), _sha(self._mapping)
        rev = f"r{len(self._revisions) + 1:04d}"
        self._workflow = copy.deepcopy(workflow)
        self._mapping = copy.deepcopy(mapping)
        self._revision = rev
        self._origin = "project"
        self._revisions.append((rev, copy.deepcopy(workflow), copy.deepcopy(mapping)))
        return WorkflowWriteResult(
            plugin_id=self.id,
            revision=rev,
            deactivated=False,
            before_workflow_hash=before_wf,
            after_workflow_hash=_sha(self._workflow),
            before_mapping_hash=before_map,
            after_mapping_hash=_sha(self._mapping),
        )

    def create_workflow_pack(
        self,
        project_folder: Path | None,
        pack_id: str,
        role: str,
        workflow: dict[str, Any],
        mapping: dict[str, Any],
        *,
        base_plugin_id: str | None = None,
        diff: dict[str, Any] | None = None,
        note: str = "",
        expected: WorkflowBase | None = None,
        operation_key: str | None = None,
    ) -> WorkflowWriteResult:
        if expected is not None and pack_id in self.created:
            raise WorkflowBaseChangedError(f"a pack {pack_id!r} already exists")
        self.created.append(pack_id)
        return WorkflowWriteResult(
            plugin_id=pack_id,
            revision="r0001",
            deactivated=False,
            before_workflow_hash=None,
            after_workflow_hash=_sha(workflow),
            before_mapping_hash=None,
            after_mapping_hash=_sha(mapping),
        )

    def revert_workflow_pack(
        self,
        project_folder: Path | None,
        revision_id: str | None = None,
        *,
        expected: WorkflowBase | None = None,
        operation_key: str | None = None,
    ) -> WorkflowWriteResult:
        self._check(expected)
        before_wf, before_map = _sha(self._workflow), _sha(self._mapping)
        if revision_id is None:
            self._workflow = copy.deepcopy(self._base_wf)
            self._mapping = copy.deepcopy(self._base_map)
            self._revision = None
            return WorkflowWriteResult(
                plugin_id=self.id,
                revision=None,
                deactivated=True,
                before_workflow_hash=before_wf,
                after_workflow_hash=_sha(self._workflow),
                before_mapping_hash=before_map,
                after_mapping_hash=_sha(self._mapping),
            )
        for rid, wf, mp in self._revisions:
            if rid == revision_id:
                self._workflow = copy.deepcopy(wf)
                self._mapping = copy.deepcopy(mp)
                self._revision = rid
                return WorkflowWriteResult(
                    plugin_id=self.id,
                    revision=rid,
                    deactivated=False,
                    before_workflow_hash=before_wf,
                    after_workflow_hash=_sha(self._workflow),
                    before_mapping_hash=before_map,
                    after_mapping_hash=_sha(self._mapping),
                )
        raise WorkflowEditError(f"unknown revision {revision_id!r}")

    def check_workflow_safety(self) -> WorkflowSafetyReport:
        blocked = (
            [WorkflowNodeSafety(class_type="BlockedNode", tier="blocked", reason="arbitrary code")]
            if self._blocked
            else []
        )
        custom = (
            [
                WorkflowNodeSafety(
                    class_type="CustomFilter", tier="custom", package="custom_pkg", reason="custom"
                )
            ]
            if self._custom
            else []
        )
        return WorkflowSafetyReport(
            ok=not blocked,
            live_checked=self._live_checked,
            workflow_hash=_sha(self._workflow),
            mapping_hash=_sha(self._mapping),
            blocked_nodes=blocked,
            custom_nodes=custom,
            node_count=len(self._workflow),
            models=[],
            model_licence=ModelLicence(status="unknown"),
            summary=f"{len(self._workflow)} nodes",
        )


def _open_project(client: TestClient, tmp_path: Path) -> Path:
    folder = tmp_path / "proj"
    r = client.post("/project/create", json={"folder": str(folder)}, headers=AUTH)
    assert r.status_code == 200, r.text
    return folder


# ------------------------------------------------------------------ unit: permissions & proposal store


def test_workflow_permission_modes() -> None:
    for tool in ("apply_workflow_edit", "create_workflow_pack", "revert_workflow_pack"):
        assert permissions.decide("plan", tool, False, workflow_auto_safe=True) == "refuse"
        assert permissions.decide("manual", tool, False, workflow_auto_safe=True) == "ask"
        assert permissions.decide("accept_edits", tool, False, workflow_auto_safe=True) == "ask"
        assert permissions.decide("auto", tool, False, workflow_auto_safe=True) == "allow"
        assert permissions.decide("auto", tool, False, workflow_auto_safe=False) == "ask"
        assert permissions.decide("auto", tool, True, workflow_auto_safe=False) == "ask"
        assert permissions.decide("manual", tool, False, always=True, workflow_auto_safe=True) == "allow"


def test_workflow_grants_and_request_grant_in_process() -> None:
    """In-process coverage of workflow grant steps and AssistantService.request_grant."""
    import asyncio

    apply_args = {
        "plugin_id": "generate.wf",
        "proposal_id": "wp-1",
        "workflow_hash": "wf1",
        "mapping_hash": "mp1",
        "note": "edit",
    }
    apply_steps = steps_of("apply_workflow_edit")
    assert apply_steps is not None
    assert apply_steps[0].allows(
        "POST",
        "/plugins/{plugin_id}/workflow/apply",
        apply_args,
        {"plugin_id": "generate.wf"},
        apply_workflow_body(apply_args),
        Done(),
    )
    assert not apply_steps[0].allows(
        "POST",
        "/plugins/{plugin_id}/workflow/apply",
        apply_args,
        {"plugin_id": "generate.wf"},
        {**apply_workflow_body(apply_args), "workflowHash": "tampered"},
        Done(),
    )

    create_args = {
        "pack_id": "generate.new-wf",
        "role": "generate",
        "proposal_id": "wp-2",
        "workflow_hash": "wf2",
        "mapping_hash": "mp2",
        "base_plugin_id": "generate.wf",
        "provider_plugin_id": "generate.wf",
        "note": "create",
    }
    create_steps = steps_of("create_workflow_pack")
    assert create_steps is not None
    assert create_steps[0].allows(
        "POST", "/workflows", create_args, {}, create_workflow_body(create_args), Done()
    )

    revert_args = {"plugin_id": "generate.wf", "revision_id": "r0001"}
    revert_steps = steps_of("revert_workflow_pack")
    assert revert_steps is not None
    assert revert_steps[0].allows(
        "POST",
        "/plugins/{plugin_id}/workflow/revert",
        revert_args,
        {"plugin_id": "generate.wf"},
        revert_workflow_body(revert_args),
        Done(),
    )

    async def exercise_request_grant() -> None:
        service = AssistantService(lambda event: None)
        # A running agent's thread in an open project, as `commit_start` installs it.
        service._opening, service._token = "o", "agent-token"
        service._thread = AssistantThread("o", 1, token="agent-token")
        service._state = "ready"
        service.set_mode("auto")
        staged = SimpleNamespace(
            plugin_id="generate.wf",
            new_pack=False,
            workflow_hash="wf1",
            mapping_hash="mp1",
            before_workflow_hash="wf0",
            before_mapping_hash="mp0",
        )
        service.approval_world = lambda: World(proposal=lambda proposal_id: cast(Any, staged))
        service.workflow_auto_safe = lambda tool, args: args.get("proposal_id") == "wp-safe"
        grant, reason = await service.request_grant(
            "apply_workflow_edit", {**apply_args, "proposal_id": "wp-safe"}
        )
        assert grant is not None and reason is None
        assert service._entries[-1].status == "auto"

    asyncio.run(exercise_request_grant())


def test_proposal_store_hash_and_project_binding(tmp_path: Path) -> None:
    store = WorkflowProposalStore()
    plugin = FakeWorkflowPlugin()
    val = plugin.validate_workflow_edit(
        ops=[{"op": "set_input", "node_id": "1", "input": "steps", "value": 30}]
    )
    staged = store.stage(
        project_folder=tmp_path / "p1",
        plugin_id=plugin.id,
        target_pack_id=plugin.id,
        new_pack=False,
        validation=val,
    )
    assert staged.auto_safe is True

    with pytest.raises(WorkflowEditError, match="hashes do not match"):
        store.consume(
            staged.proposal_id,
            workflow_hash="wrong",
            mapping_hash=staged.mapping_hash,
            project_folder=tmp_path / "p1",
            expected_plugin_id=plugin.id,
        )
    with pytest.raises(WorkflowEditError, match="different project"):
        store.consume(
            staged.proposal_id,
            workflow_hash=staged.workflow_hash,
            mapping_hash=staged.mapping_hash,
            project_folder=tmp_path / "p2",
            expected_plugin_id=plugin.id,
        )
    consumed = store.consume(
        staged.proposal_id,
        workflow_hash=staged.workflow_hash,
        mapping_hash=staged.mapping_hash,
        project_folder=tmp_path / "p1",
        expected_plugin_id=plugin.id,
    )
    assert consumed.proposal_id == staged.proposal_id
    with pytest.raises(WorkflowEditError, match="not found"):
        store.consume(
            staged.proposal_id,
            workflow_hash=staged.workflow_hash,
            mapping_hash=staged.mapping_hash,
            project_folder=tmp_path / "p1",
        )


# ------------------------------------------------------------------ core API routes


def test_workflow_routes_stage_apply_create_revert(tmp_path: Path) -> None:
    reg = PluginRegistry()
    plugin = FakeWorkflowPlugin()
    reg.add(plugin, Source.BUILTIN, "test")
    state = CoreState(plugins=reg)
    app = create_app(ApiConfig(token=TOKEN), state=state)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        _open_project(client, tmp_path)

        # Read pack
        r = client.get(f"/plugins/{plugin.id}/workflow", headers=AUTH)
        assert r.status_code == 200, r.text
        pack = r.json()
        assert pack["pluginId"] == plugin.id
        before_wf_hash = pack["workflowHash"]

        # List nodes with filter
        r = client.get(f"/plugins/{plugin.id}/workflow/nodes", params={"query": "sharpen"}, headers=AUTH)
        assert r.status_code == 200, r.text
        assert [i["classType"] for i in r.json()["items"]] == ["SharpenNode"]

        # Validate & stage edit
        r = client.post(
            f"/plugins/{plugin.id}/workflow/validate",
            json={"ops": [{"op": "set_input", "node_id": "1", "input": "steps", "value": 30}]},
            headers=AUTH,
        )
        assert r.status_code == 200, r.text
        staged = r.json()
        assert staged["ok"] is True
        assert staged["proposalId"]
        assert staged["usesOnlyBuiltinNodes"] is True

        # Wrong hash is refused
        r = client.post(
            f"/plugins/{plugin.id}/workflow/apply",
            json={
                "proposalId": staged["proposalId"],
                "workflowHash": "deadbeef",
                "mappingHash": staged["mappingHash"],
            },
            headers=AUTH,
        )
        assert r.status_code == 400

        # Apply with matching hashes succeeds
        r = client.post(
            f"/plugins/{plugin.id}/workflow/apply",
            json={
                "proposalId": staged["proposalId"],
                "workflowHash": staged["workflowHash"],
                "mappingHash": staged["mappingHash"],
                "note": "raise steps",
            },
            headers=AUTH,
        )
        assert r.status_code == 200, r.text
        applied = r.json()
        assert applied["revision"] == "r0001"
        assert applied["beforeWorkflowHash"] == before_wf_hash
        assert applied["afterWorkflowHash"] == staged["workflowHash"]

        # Create new pack (validate newPack=True then POST /workflows)
        new_wf = {"1": {"class_type": "BaseNode", "inputs": {"steps": 10}}}
        new_map = {"id": "generate.fake-custom", "role": "generate", "parameters": {"steps": {"default": 10}}}
        r = client.post(
            f"/plugins/{plugin.id}/workflow/validate",
            json={"workflow": new_wf, "mapping": new_map, "newPack": True},
            headers=AUTH,
        )
        assert r.status_code == 200, r.text
        st_new = r.json()
        assert st_new["ok"] is True
        r = client.post(
            "/workflows",
            json={
                "packId": "generate.fake-custom",
                "role": "generate",
                "proposalId": st_new["proposalId"],
                "workflowHash": st_new["workflowHash"],
                "mappingHash": st_new["mappingHash"],
                "providerPluginId": plugin.id,
            },
            headers=AUTH,
        )
        assert r.status_code == 200, r.text
        assert r.json()["pluginId"] == "generate.fake-custom"

        # Revert
        r = client.post(f"/plugins/{plugin.id}/workflow/revert", json={"revisionId": None}, headers=AUTH)
        assert r.status_code == 200, r.text
        assert r.json()["deactivated"] is True


def test_revert_to_received_revision_is_not_trusted_silently(tmp_path: Path) -> None:
    """A revision that came with the project folder still needs confirmation after a revert."""
    reg = PluginRegistry()
    plugin = FakeWorkflowPlugin()
    reg.add(plugin, Source.BUILTIN, "test")
    state = CoreState(plugins=reg)
    app = create_app(ApiConfig(token=TOKEN), state=state)
    received_wf = {"1": {"class_type": "BaseNode", "inputs": {"steps": 77}}}
    received_map = {"id": plugin.id, "role": "generate", "parameters": {"steps": {"default": 77}}}
    plugin._revisions.append(("r0001", received_wf, received_map))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        _open_project(client, tmp_path)
        r = client.post(f"/plugins/{plugin.id}/workflow/revert", json={"revisionId": "r0001"}, headers=AUTH)
        assert r.status_code == 200, r.text
        written = r.json()
        assert written["revision"] == "r0001"
        assert not state.trust.is_trusted(
            plugin.id, written["afterWorkflowHash"], written["afterMappingHash"]
        )


# ------------------------------------------------------------------ run-time safety, trust & override marking


def test_project_local_override_safety_and_machine_trust(tmp_path: Path) -> None:
    base = FakeWorkflowPlugin("generate.shared-pack", origin="bundled")
    proj_safe = FakeWorkflowPlugin(
        "generate.shared-pack",
        origin="project",
        workflow={"1": {"class_type": "CustomFilter", "inputs": {}}},
        custom=True,
    )
    proj_blocked = FakeWorkflowPlugin(
        "generate.blocked-pack",
        origin="project",
        workflow={"1": {"class_type": "BlockedNode", "inputs": {}}},
        blocked=True,
    )

    reg = PluginRegistry()
    reg.add(base, Source.BUILTIN, "test-base")
    reg.register_project_loader(lambda folder: [proj_safe, proj_blocked], origin="test-project")
    state = CoreState(plugins=reg)
    app = create_app(ApiConfig(token=TOKEN), state=state)

    with TestClient(app, base_url="http://127.0.0.1") as client:
        folder = _open_project(client, tmp_path)
        # Add two cuts so we can submit a generate job
        cut_a = folder / "cuts" / "a.png"
        cut_b = folder / "cuts" / "b.png"
        Image.new("RGB", (8, 8), (10, 10, 10)).save(cut_a)
        Image.new("RGB", (8, 8), (20, 20, 20)).save(cut_b)

        # Plugin list marks project override and untrusted status
        r = client.get("/plugins", headers=AUTH)
        assert r.status_code == 200
        by_id = {p["id"]: p for p in r.json()["plugins"]}
        assert by_id["generate.shared-pack"]["source"] == "project"
        assert by_id["generate.shared-pack"]["overridesBase"] is True
        assert by_id["generate.shared-pack"]["projectTrusted"] is False
        assert by_id["generate.shared-pack"]["workflowEditable"] is True
        assert by_id["generate.blocked-pack"]["overridesBase"] is False

        # Blocked project-local pack is ALWAYS refused before running (400)
        r = client.post(
            "/jobs",
            json={
                "pluginId": "generate.blocked-pack",
                "input": {"cut_a": "cuts/a.png", "cut_b": "cuts/b.png"},
            },
            headers=AUTH,
        )
        assert r.status_code == 400
        assert "blocked nodes" in r.json()["error"]["message"].lower()

        # Untrusted project-local override is refused on first run (409) with override + contents info
        r = client.post(
            "/jobs",
            json={
                "pluginId": "generate.shared-pack",
                "input": {"cut_a": "cuts/a.png", "cut_b": "cuts/b.png"},
            },
            headers=AUTH,
        )
        assert r.status_code == 409
        assert r.json()["error"]["type"] == "ProjectPluginUntrustedError"
        assert "replaces the base plugin" in r.json()["error"]["message"]

        # Inspect trust view: shows custom node warning and overridesBase=True
        r = client.get("/plugins/generate.shared-pack/trust", headers=AUTH)
        assert r.status_code == 200
        trust_view = r.json()
        assert trust_view["overridesBase"] is True
        assert trust_view["trusted"] is False
        assert len(trust_view["safety"]["customNodes"]) == 1

        # Confirming trust on blocked pack is refused
        r = client.get("/plugins/generate.blocked-pack/trust", headers=AUTH)
        bt = r.json()
        r = client.post(
            "/plugins/generate.blocked-pack/trust",
            json={"workflowHash": bt["workflowHash"], "mappingHash": bt["mappingHash"]},
            headers=AUTH,
        )
        assert r.status_code == 400

        # Confirm trust on safe pack -> stored outside project folder, then job succeeds
        r = client.post(
            "/plugins/generate.shared-pack/trust",
            json={"workflowHash": trust_view["workflowHash"], "mappingHash": trust_view["mappingHash"]},
            headers=AUTH,
        )
        assert r.status_code == 200
        assert r.json()["trusted"] is True
        assert not (folder / "trusted-workflows.json").exists()
        assert state.trust.path.is_file()

        # Plugin list now reports projectTrusted=True
        r = client.get("/plugins/generate.shared-pack", headers=AUTH)
        assert r.json()["projectTrusted"] is True

        # Job submission now succeeds
        r = client.post(
            "/jobs",
            json={
                "pluginId": "generate.shared-pack",
                "input": {"cut_a": "cuts/a.png", "cut_b": "cuts/b.png"},
            },
            headers=AUTH,
        )
        assert r.status_code == 200, r.text


# ------------------------------------------------------------------ RemotePlugin wire capability


@pytest.fixture
def remote_workflow_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[str, str, FakeWorkflowPlugin]]:
    plugin = FakeWorkflowPlugin("generate.remote-graph", origin="remote")
    secret = "remote-secret-token-274"
    monkeypatch.setenv("TEST_REMOTE_WF_TOKEN", secret)
    app = create_plugin_server(plugin, token_env="TEST_REMOTE_WF_TOKEN")
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10.0
    while not server.started:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}", secret, plugin
    server.should_exit = True
    thread.join(timeout=5)


def test_remote_plugin_workflow_wire_capability_and_token(
    remote_workflow_server: tuple[str, str, FakeWorkflowPlugin],
) -> None:
    url, _secret, underlying = remote_workflow_server

    # Token is required on all workflow wire routes
    assert httpx.get(f"{url}/workflow").status_code == 401
    assert httpx.post(f"{url}/workflow/nodes", json={}).status_code == 401
    assert httpx.post(f"{url}/workflow/validate", json={}).status_code == 401
    assert httpx.get(f"{url}/workflow/safety").status_code == 401

    manifest = Manifest(
        id=underlying.id,
        runner="remote",
        url=url,
        token_env="TEST_REMOTE_WF_TOKEN",
    )
    remote = RemotePlugin(manifest)
    try:
        remote.describe()
        assert WIRE_CAPABILITY_WORKFLOW_EDIT in remote.wire_capabilities
        assert is_workflow_editable(remote) is True

        pack = remote.read_workflow_pack()
        assert pack.plugin_id == underlying.id

        nodes = remote.list_workflow_nodes(query="sharpen")
        assert [i["classType"] for i in nodes.items] == ["SharpenNode"]

        val = remote.validate_workflow_edit(
            ops=[{"op": "set_input", "node_id": "1", "input": "steps", "value": 42}]
        )
        assert val.ok is True

        written = remote.apply_workflow_edit(None, dict(val.workflow), dict(val.mapping), note="remote edit")
        assert written.revision == "r0001"
        assert written.after_workflow_hash == val.workflow_hash

        safety = remote.check_workflow_safety()
        assert safety.ok is True
        assert safety.workflow_hash == val.workflow_hash

        reverted = remote.revert_workflow_pack(None, None)
        assert reverted.deactivated is True
    finally:
        remote.close()


# ------------------------------------------------------------------ Scripted ACP agent + MCP tools


def test_acp_assistant_workflow_tools_and_permission_modes(tmp_path: Path) -> None:
    """End-to-end test: real core serve + fake_acp_agent + MCP server workflow tools."""
    # Spin up a tiny core server with our FakeWorkflowPlugin registered via a plugin folder module.
    config_dir = tmp_path / "config"
    plugin_dir = config_dir / "plugins"
    plugin_dir.mkdir(parents=True)
    # Write a minimal local plugin module that provides FakeWorkflowPlugin (no ComfyUI dependency)
    plugin_file = plugin_dir / "fake_wf_plugin.py"
    plugin_file.write_text(
        f"import sys\n"
        f"sys.path.insert(0, {str(Path(__file__).parent)!r})\n"
        f"from test_workflow_editing import FakeWorkflowPlugin\n"
        f"PLUGINS = [\n"
        "    FakeWorkflowPlugin('generate.wf-test-builtin', origin='bundled'),\n"
        "    FakeWorkflowPlugin('generate.wf-test-custom', origin='bundled', custom=True),\n"
        "    FakeWorkflowPlugin(\n"
        "        'generate.wf-test-unknown-lic', origin='bundled', adds_unknown_licence=True\n"
        "    ),\n"
        f"]\n",
        encoding="utf-8",
    )

    env = {
        **os.environ,
        "KOMADIRECTOR_TOKEN": TOKEN,
        "KOMADIRECTOR_CONFIG_DIR": str(config_dir),
    }
    proc = subprocess.Popen(
        [PYTHON, "-m", "komadirector", "serve", "--port", "0"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert proc.stdout is not None
        ready = json.loads(proc.stdout.readline())
        assert ready["event"] == "ready"
        port = ready["port"]
        http = following_client(f"http://127.0.0.1:{port}", TOKEN)  # strict W: changes name the opening

        folder = tmp_path / "acp_proj"
        r = http.post("/project/create", json={"folder": str(folder)})
        assert r.status_code == 200, r.text

        def status() -> dict[str, Any]:
            return dict(http.get("/assistant").json())

        def until(pred: Any, timeout: float = 45.0) -> dict[str, Any]:
            deadline = time.monotonic() + timeout
            while True:
                s = status()
                if pred(s):
                    return s
                assert time.monotonic() < deadline, json.dumps(s)[:1500]
                time.sleep(0.1)

        def turn(text: str) -> str:
            before = len([e for e in status()["entries"] if e["kind"] == "agent"])
            assert http.post("/assistant/prompt", json={"text": text}).status_code == 204
            s = until(lambda st: st["state"] in ("ready", "error"))
            agents = [e for e in s["entries"] if e["kind"] == "agent"]
            assert len(agents) > before, s
            return str(agents[-1]["text"])

        # Start in plan mode: READ tools work, CHANGE tools are refused
        assert http.post("/assistant/start", json={"command": FAKE_AGENT, "mode": "plan"}).status_code == 200
        until(lambda s: s["state"] == "ready")

        read_out = turn('tool read_workflow_pack {"plugin_id": "generate.wf-test-builtin"}')
        assert "generate.wf-test-builtin" in read_out

        nodes_out = turn(
            'tool list_workflow_nodes {"plugin_id": "generate.wf-test-builtin", "query": "sharpen"}'
        )
        assert "SharpenNode" in nodes_out

        val_out = turn(
            'tool validate_workflow_edit {"plugin_id": "generate.wf-test-builtin", '
            '"ops": [{"op": "set_input", "node_id": "1", "input": "steps", "value": 25}]}'
        )
        assert val_out.startswith("result: ")
        staged = json.loads(val_out.removeprefix("result: "))
        assert staged["ok"] is True
        pid = staged["proposalId"]
        wfh = staged["workflowHash"]
        mph = staged["mappingHash"]

        # In plan mode, apply is refused
        refused = turn(
            f'tool apply_workflow_edit {{"plugin_id": "generate.wf-test-builtin", '
            f'"proposal_id": "{pid}", "workflow_hash": "{wfh}", "mapping_hash": "{mph}"}}'
        )
        assert "Plan mode" in refused

        # Switch to auto mode: built-in-only edit with no unknown-licence model is allowed automatically!
        # Auto and Accept edits need the open project's session and the current mode revision.
        session = {
            "X-Project-Session": http.get("/project").json()["session"],
            "X-Assistant-Mode-Revision": str(http.get("/assistant").json()["modeRevision"]),
        }
        assert http.put("/assistant/mode", json={"mode": "auto"}, headers=session).status_code == 204
        applied_out = turn(
            f'tool apply_workflow_edit {{"plugin_id": "generate.wf-test-builtin", '
            f'"proposal_id": "{pid}", "workflow_hash": "{wfh}", "mapping_hash": "{mph}", "note": "auto ok"}}'
        )
        applied = json.loads(applied_out.removeprefix("result: "))
        assert applied["revision"] == "r0001"
        assert applied["afterWorkflowHash"] == wfh

        # Verify AssistantRecord recorded before/after hashes and revision
        recs = http.get("/assistant/records").json()["records"]
        assert len(recs) == 1
        assert recs[0]["tool"] == "apply_workflow_edit"
        assert recs[0]["afterWorkflowHash"] == wfh
        assert recs[0]["beforeWorkflowHash"] is not None
        assert recs[0]["workflowRevision"] == "r0001"

        # Still in auto mode: custom-node edit MUST ask the user!
        val_custom = json.loads(
            turn(
                'tool validate_workflow_edit {"plugin_id": "generate.wf-test-custom", '
                '"ops": [{"op": "set_input", "node_id": "1", "input": "steps", "value": 25}]}'
            ).removeprefix("result: ")
        )
        assert (
            http.post(
                "/assistant/prompt",
                json={
                    "text": (
                        f'tool apply_workflow_edit {{"plugin_id": "generate.wf-test-custom", '
                        f'"proposal_id": "{val_custom["proposalId"]}", '
                        f'"workflow_hash": "{val_custom["workflowHash"]}", '
                        f'"mapping_hash": "{val_custom["mappingHash"]}"}}'
                    )
                },
            ).status_code
            == 204
        )
        s = until(lambda st: any(e["kind"] == "approval" and e["status"] == "pending" for e in st["entries"]))
        pending = next(e for e in s["entries"] if e["kind"] == "approval" and e["status"] == "pending")
        assert pending["external"] is True
        wa = pending["workflowApproval"]
        assert wa is not None
        assert wa["action"] == "apply"
        assert len(wa["customNodes"]) == 1
        assert wa["customNodes"][0]["tier"] == "custom"
        assert wa["diff"]["summary"]
        assert (
            http.post(
                f"/assistant/approvals/{pending['id']}",
                json={"allow": False, "threadInstance": pending["threadInstance"]},
            ).status_code
            == 204
        )
        until(lambda st: st["state"] == "ready")

        # Still in auto mode: unknown-licence model edit MUST ask the user!
        val_lic = json.loads(
            turn(
                'tool validate_workflow_edit {"plugin_id": "generate.wf-test-unknown-lic", '
                '"ops": [{"op": "set_input", "node_id": "1", "input": "steps", "value": 25}]}'
            ).removeprefix("result: ")
        )
        assert (
            http.post(
                "/assistant/prompt",
                json={
                    "text": (
                        f'tool apply_workflow_edit {{"plugin_id": "generate.wf-test-unknown-lic", '
                        f'"proposal_id": "{val_lic["proposalId"]}", '
                        f'"workflow_hash": "{val_lic["workflowHash"]}", '
                        f'"mapping_hash": "{val_lic["mappingHash"]}"}}'
                    )
                },
            ).status_code
            == 204
        )
        s = until(lambda st: any(e["kind"] == "approval" and e["status"] == "pending" for e in st["entries"]))
        pending = next(e for e in s["entries"] if e["kind"] == "approval" and e["status"] == "pending")
        wa_lic = pending["workflowApproval"]
        assert wa_lic is not None
        assert wa_lic["addsUnknownLicenceModel"] is True
        assert wa_lic["modelLicence"]["status"] == "unknown"
        assert (
            http.post(
                f"/assistant/approvals/{pending['id']}",
                json={"allow": False, "threadInstance": pending["threadInstance"]},
            ).status_code
            == 204
        )
        until(lambda st: st["state"] == "ready")

        # Switch to accept_edits: even built-in-only edit MUST ask!
        # Auto and Accept edits need the open project's session and the current mode revision.
        session = {
            "X-Project-Session": http.get("/project").json()["session"],
            "X-Assistant-Mode-Revision": str(http.get("/assistant").json()["modeRevision"]),
        }
        assert http.put("/assistant/mode", json={"mode": "accept_edits"}, headers=session).status_code == 204
        val_ae = json.loads(
            turn(
                'tool validate_workflow_edit {"plugin_id": "generate.wf-test-builtin", '
                '"ops": [{"op": "set_input", "node_id": "1", "input": "steps", "value": 28}]}'
            ).removeprefix("result: ")
        )
        assert (
            http.post(
                "/assistant/prompt",
                json={
                    "text": (
                        f'tool apply_workflow_edit {{"plugin_id": "generate.wf-test-builtin", '
                        f'"proposal_id": "{val_ae["proposalId"]}", '
                        f'"workflow_hash": "{val_ae["workflowHash"]}", '
                        f'"mapping_hash": "{val_ae["mappingHash"]}"}}'
                    )
                },
            ).status_code
            == 204
        )
        s = until(lambda st: any(e["kind"] == "approval" and e["status"] == "pending" for e in st["entries"]))
        pending = next(e for e in s["entries"] if e["kind"] == "approval" and e["status"] == "pending")
        wa_ae = pending["workflowApproval"]
        assert wa_ae is not None
        assert wa_ae["action"] == "apply"
        assert wa_ae["usesOnlyBuiltinNodes"] is True
        assert wa_ae["customNodes"] == []
        assert (
            http.post(
                f"/assistant/approvals/{pending['id']}",
                json={"allow": True, "threadInstance": pending["threadInstance"]},
            ).status_code
            == 204
        )
        until(lambda st: st["state"] == "ready")

        # Revert asks and records revision/hashes
        assert (
            http.post(
                "/assistant/prompt",
                json={"text": 'tool revert_workflow_pack {"plugin_id": "generate.wf-test-builtin"}'},
            ).status_code
            == 204
        )
        s = until(lambda st: any(e["kind"] == "approval" and e["status"] == "pending" for e in st["entries"]))
        pending = next(e for e in s["entries"] if e["kind"] == "approval" and e["status"] == "pending")
        wa_rev = pending["workflowApproval"]
        assert wa_rev is not None
        assert wa_rev["action"] == "revert"
        assert wa_rev["pluginId"] == "generate.wf-test-builtin"
        assert (
            http.post(
                f"/assistant/approvals/{pending['id']}",
                json={"allow": True, "threadInstance": pending["threadInstance"]},
            ).status_code
            == 204
        )
        until(lambda st: st["state"] == "ready")

        recs = http.get("/assistant/records").json()["records"]
        assert [r["tool"] for r in recs] == [
            "apply_workflow_edit",
            "apply_workflow_edit",
            "revert_workflow_pack",
        ]
        http.close()
    finally:
        stop_child(proc)
