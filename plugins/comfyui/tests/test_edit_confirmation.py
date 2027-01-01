"""An edit of a pack folder that came with a project leaves the pack for the user to confirm.

The packs are real folders in the project, written and loaded by this plugin; no server is asked.
"""

from __future__ import annotations

import copy
import json
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from komadirector.api import ApiConfig, CoreState, create_app
from komadirector.plugins import PluginRegistry, Source
from PIL import Image

from komadirector_comfyui import (
    ComfyUIPlugin,
    ProjectWorkflowStore,
    WorkflowPack,
    load_bundled_packs,
    project_plugins,
)

TOKEN = "edit-confirmation-token"
T2I, NEW = "generate.comfyui-t2i", "generate.comfyui-mine"


class Project:
    """An open project folder, its pack store, and the user's routes."""

    def __init__(self, client: TestClient, state: CoreState, bundled: WorkflowPack) -> None:
        self.client, self.state, self.bundled = client, state, bundled
        self.opened(client.post("/project/untitled", json={}))

    def opened(self, answer: Any) -> None:
        assert answer.status_code == 200, answer.text
        self.client.headers["X-Project-Opening"] = self.state.current_opening()
        self.folder = Path(self.client.get("/project").json()["folder"])
        self.store = ProjectWorkflowStore(self.folder)

    def graph(self, steps: int) -> dict[str, Any]:
        graph: dict[str, Any] = copy.deepcopy(self.bundled.workflow)
        graph["6"]["inputs"]["steps"] = steps
        return graph

    def receive(self, *steps: int) -> None:
        """A pack with one revision for each of `steps` is in the folder the project came in."""
        first, *more = steps
        self.store.copy_from_pack(self.bundled, workflow=self.graph(first))
        for value in more:
            self.store.save_revision(T2I, self.graph(value), self.bundled.mapping)
        self.state.reload_project_plugins()

    def validate(self, steps: int, **more: Any) -> dict[str, Any]:
        ops = [{"op": "set_input", "node_id": "6", "input": "steps", "value": steps}]
        r = self.client.post(f"/plugins/{T2I}/workflow/validate", json={"ops": ops, **more})
        assert r.status_code == 200 and r.json()["ok"], r.text
        return {k: r.json()[k] for k in ("proposalId", "workflowHash", "mappingHash")}

    def apply(self, staged: dict[str, Any]) -> Any:
        return self.client.post(f"/plugins/{T2I}/workflow/apply", json=staged)

    def edit(self, steps: int) -> None:
        r = self.apply(self.validate(steps))
        assert r.status_code == 200 and r.json()["refreshError"] is None, r.text

    def create(self, pack_id: str, steps: int = 40) -> Any:
        mapping = self.bundled.mapping.model_dump(mode="json", exclude_none=True) | {"id": pack_id}
        del mapping["model_license"]  # a new pack may not state one that was not checked
        staged = self.validate(steps, workflow=self.graph(1), mapping=mapping, newPack=True)
        return self.client.post("/workflows", json={**staged, "packId": pack_id, "role": "generate"})

    def revert(self, revision: str | None) -> None:
        r = self.client.post(f"/plugins/{T2I}/workflow/revert", json={"revisionId": revision})
        assert r.status_code == 200, r.text

    def confirm(self) -> None:
        view = self.client.get(f"/plugins/{T2I}/trust").json()
        body = {k: view[k] for k in ("workflowHash", "mappingHash")}
        assert self.client.post(f"/plugins/{T2I}/trust", json=body).status_code == 200

    def trusted(self, pack_id: str = T2I) -> bool:
        view = self.client.get(f"/plugins/{pack_id}/trust").json()
        assert view["isProject"] is True
        return bool(view["trusted"])

    def refused(self) -> bool:
        """Whether a job on the pack is refused because nobody confirmed it."""
        for name in ("a", "b"):
            Image.new("RGB", (8, 8)).save(self.folder / "cuts" / f"{name}.png")
        cuts = {"cut_a": "cuts/a.png", "cut_b": "cuts/b.png"}
        r = self.client.post("/jobs", json={"pluginId": T2I, "input": cuts})
        return r.status_code == 409 and r.json()["error"]["type"] == "ProjectPluginUntrustedError"

    def records(self) -> list[str]:
        path = self.state.trust.path
        return [e["pluginId"] for e in json.loads(path.read_bytes())["entries"]] if path.exists() else []


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Project]:
    monkeypatch.setenv("KOMADIRECTOR_CONFIG_DIR", str(tmp_path / "config"))
    offline = httpx.MockTransport(lambda request: httpx.Response(404))
    bundled = next(p for p in load_bundled_packs() if p.mapping.id == T2I)
    registry = PluginRegistry()
    registry.add(
        ComfyUIPlugin(bundled, base_url="http://comfy.test", transport=offline), Source.BUILTIN, "base"
    )
    registry.register_project_loader(
        lambda folder: project_plugins(folder, base_url="http://comfy.test", transport=offline),
        origin="packs",
    )
    state = CoreState(plugins=registry)
    app = create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state)
    headers = {"Authorization": f"Bearer {TOKEN}", "X-Project-Opening": "none"}
    with TestClient(app, headers=headers) as client:
        yield Project(client, state, bundled)


def test_an_edit_of_a_received_folder_does_not_confirm_it(project: Project) -> None:
    project.receive(18)
    project.edit(25)
    assert not project.trusted() and project.refused()
    project.edit(26)
    assert not project.trusted() and project.refused()
    assert project.records() == []
    project.confirm()
    project.edit(27)
    assert project.trusted()


def test_the_first_edit_of_a_bundled_pack_is_confirmed(project: Project) -> None:
    project.edit(25)
    assert project.trusted() and not project.refused()
    project.edit(26)
    assert project.trusted()


def test_an_edit_after_a_revert_follows_the_revision_it_starts_from(project: Project) -> None:
    """The user confirmed the newest revision, not the older one that came with it."""
    project.receive(17, 18)
    project.confirm()
    project.revert("r0001")
    assert not project.trusted()
    project.edit(25)
    assert not project.trusted()
    project.revert("r0002")  # the confirmed one
    assert project.trusted()
    project.edit(26)
    assert project.trusted()


def test_a_bundled_pack_edited_over_a_left_over_folder_is_confirmed_alone(project: Project) -> None:
    """Without the override the bundled pack is edited; the received revisions stay unconfirmed."""
    project.receive(18)
    project.revert(None)
    project.edit(25)
    assert project.trusted()
    project.revert("r0001")
    assert not project.trusted() and project.refused()


def test_a_folder_changed_after_it_was_confirmed(project: Project) -> None:
    """Not loaded yet: nothing is written. Loaded: it is a received pack again."""
    project.receive(18)
    project.confirm()
    staged = project.validate(25)
    other = project.graph(99)
    path = project.folder / "workflows" / T2I / "workflow.json"
    path.write_text(json.dumps(other), encoding="utf-8")
    assert project.apply(staged).status_code == 409
    assert json.loads(path.read_bytes()) == other
    assert project.records() == [T2I]

    project.state.reload_project_plugins()
    project.edit(25)
    assert not project.trusted() and project.refused()


def test_a_file_put_in_place_after_the_trust_was_read_is_not_edited(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between the check and the write: the write compares the pack with the one that was judged."""
    project.receive(18)
    project.confirm()
    staged = project.validate(25)
    path = project.folder / "workflows" / T2I / "workflow.json"
    real = project.state.trust.is_trusted
    looked: list[bool] = []

    def swap(*args: str) -> bool:
        looked.append(real(*args))
        path.write_text(json.dumps(project.graph(99)), encoding="utf-8")
        return looked[-1]

    with monkeypatch.context() as m:
        m.setattr(project.state.trust, "is_trusted", swap)
        assert project.apply(staged).status_code == 409
    assert looked == [True]
    assert project.records() == [T2I]
    project.state.reload_project_plugins()
    assert not project.trusted()


@pytest.mark.parametrize("active", [True, False])
def test_create_over_a_received_folder(project: Project, active: bool) -> None:
    """An active pack is never replaced. An inactive one gets the approved content, and only that is
    confirmed: its old revisions are not."""
    project.receive(18)
    if not active:
        project.store.deactivate_pack(T2I)
        project.state.reload_project_plugins()
    answer = project.create(T2I)
    assert answer.status_code == (409 if active else 200), answer.text
    assert project.records() == ([] if active else [T2I])
    assert project.trusted() is not active
    if not active:
        project.revert("r0001")
        assert not project.trusted()


def test_create_never_takes_over_files_that_were_left_in_its_folder(project: Project) -> None:
    left = project.folder / "workflows" / NEW
    left.mkdir(parents=True)
    (left / "workflow.json").write_text(json.dumps(project.graph(99)), encoding="utf-8")
    assert project.create(NEW).status_code == 400
    assert project.records() == []


def test_a_received_folder_with_another_name_or_no_metadata_is_not_edited(project: Project) -> None:
    """Its id decides what runs, but an edit is written to the folder named like the id."""
    project.receive(18)
    folder = project.folder / "workflows"
    shutil.move(folder / T2I, folder / "another-name")
    (folder / "another-name" / "meta.json").unlink()
    project.state.reload_project_plugins()
    assert not project.trusted()
    assert project.apply(project.validate(25)).status_code == 409
    assert project.records() == [] and not project.trusted()

    project.create(T2I)  # a second folder with the same id: the received one is served first
    served = project.client.get(f"/plugins/{T2I}/workflow").json()["workflow"]["6"]["inputs"]["steps"]
    assert served == 18
    assert not project.trusted() and project.refused()


def test_save_as_keeps_an_edited_pack_unconfirmed(project: Project, tmp_path: Path) -> None:
    project.receive(18)
    project.edit(25)
    body = {"folder": str(project.folder), "target": str(tmp_path / "saved")}
    project.opened(project.client.post("/project/save-as", json=body))
    assert project.folder == tmp_path / "saved"
    assert not project.trusted() and project.refused()
    project.edit(26)
    assert not project.trusted()
    project.confirm()
    project.edit(27)
    assert project.trusted()
