"""Every way to start a plugin run asks whether a workflow pack of the project was confirmed.

`POST /jobs` is covered by `test_pack_confirmation.py` and `test_workflow_editing.py`; here are the routes
that start a run in another way: preprocessing (each step), retry, finalize and export.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from test_plugin_binding import Pack
from test_project_opening import AUTH, TOKEN

from komadirector import plugins as pl
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import CoreState
from komadirector.jobs import JobState
from komadirector.project import cuts, store

UNTRUSTED = (409, "ProjectPluginUntrustedError")
ONE, TWO = "preprocess.one", "preprocess.two"
API = Path(pl.__file__).parents[1] / "api"


def _graph(steps: int, node: str = "BaseNode") -> dict[str, Any]:
    return {"1": {"class_type": node, "inputs": {"steps": steps}}}


class Shop:
    """An open project whose packs, one for each role used here, came with it. `ran` is what ran."""

    def __init__(self, tmp: Path, state: CoreState, client: TestClient, saved: dict[str, Any]) -> None:
        self.state, self.client, self.saved = state, client, saved
        self.ran: list[int] = []
        op = store.create(tmp / "P")
        for color in ("red", "blue"):
            image = tmp / f"{color}.png"
            Image.new("RGB", (40, 20), color).save(image)
            cuts.import_files(op, [image])
        self.folder = str(op.folder)

    def open(self) -> None:
        assert self.client.post("/project/open", json={"folder": self.folder}).status_code == 200

    def put(self, pack: str, steps: int, node: str = "BaseNode") -> None:
        """The pack is there, with this content, as if its files had been copied into the project."""
        self.saved[pack] = _graph(steps, node)
        self.state.reload_project_plugins()

    def confirm(self, pack: str) -> None:
        view = self.client.get(f"/plugins/{pack}/trust").json()
        body = {k: view[k] for k in ("workflowHash", "mappingHash")}
        assert self.client.post(f"/plugins/{pack}/trust", json=body).status_code == 200

    def post(self, path: str, body: Any = None) -> tuple[int, Any]:
        """Status and answer; for a refusal the type of its error."""
        r = self.client.post(path, json=body if body is not None else {})
        answer = r.json()
        return r.status_code, answer["error"]["type"] if r.status_code >= 400 else answer

    @property
    def cut(self) -> dict[str, Any]:
        cut: dict[str, Any] = self.client.get("/project").json()["project"]["cuts"][0]
        return cut

    def steps(self, *packs: str, disabled: str | None = None) -> None:
        steps = [{"pluginId": p, "settings": {}, "enabled": p != disabled} for p in packs]
        r = self.client.put(f"/cuts/{self.cut['id']}/preprocess", json={"steps": steps})
        assert r.status_code == 200, r.text

    def preprocess(self, **body: Any) -> tuple[int, Any]:
        return self.post(f"/cuts/{self.cut['id']}/preprocess/run", body)

    def settled(self) -> list[Any]:
        """Every job, once none runs and no completion starts another."""
        while True:
            jobs = self.state.jobs.list()
            for job in jobs:
                self.state.jobs.wait(job.id, 60)
            if len(self.state.jobs.list()) == len(jobs):
                return self.state.jobs.list()


@pytest.fixture
def shop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Shop]:
    monkeypatch.setenv("KOMADIRECTOR_CONFIG_DIR", str(tmp_path / "config"))
    saved: dict[str, Any] = {}

    def load(folder: Path) -> list[Any]:
        packs = []
        for i in [k for k in saved if "." in k]:
            pack = Pack(i, saved, made.ran)
            pack.role = pl.Role(i.split(".")[0])
            pack.capabilities = frozenset()
            pack._blocked = saved[i]["1"]["class_type"] == "BlockedNode"
            packs.append(pack)
        return packs

    registry = pl.PluginRegistry()
    registry.register_project_loader(load, origin="packs")
    state = CoreState(plugins=registry)
    state.require_opening = False
    app = create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state)
    with TestClient(app, headers=AUTH) as client:
        made = Shop(tmp_path, state, client, saved)
        made.open()
        yield made


def test_a_preprocess_step_on_an_unconfirmed_pack_does_not_run(shop: Shop) -> None:
    shop.put(ONE, 1)
    shop.steps(ONE)
    assert shop.preprocess() == UNTRUSTED
    assert shop.settled() == [] and shop.ran == []
    shop.confirm(ONE)
    assert shop.preprocess()[0] == 200
    assert [j.state for j in shop.settled()] == [JobState.SUCCEEDED] and shop.ran == [1]


def test_an_earlier_step_does_not_run_when_a_later_one_is_not_confirmed(shop: Shop) -> None:
    shop.put(ONE, 1)
    shop.put(TWO, 2)
    shop.confirm(ONE)
    shop.steps(ONE, TWO)
    assert shop.preprocess() == UNTRUSTED
    assert shop.settled() == [] and shop.ran == []
    shop.steps(ONE, TWO, disabled=TWO)  # a step that does not run needs no confirmation
    assert shop.preprocess()[0] == 200
    shop.settled()
    assert shop.ran == [1]


def test_a_preprocess_step_with_blocked_nodes_does_not_run(shop: Shop) -> None:
    """Also when the pack was confirmed before its nodes were refused."""
    shop.put(ONE, 1)
    shop.confirm(ONE)
    plugin: Any = shop.state.plugins.get(ONE)
    plugin._blocked = True
    shop.steps(ONE)
    assert shop.preprocess() == (400, "JobError")
    assert shop.settled() == [] and shop.ran == []


def test_a_step_whose_pack_changed_while_the_one_before_ran_does_not_run(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The later step is checked again as it starts: it ends as a failed job that says why."""
    shop.put(ONE, 1)
    shop.put(TWO, 2)
    shop.confirm(ONE)
    shop.confirm(TWO)
    shop.steps(ONE, TWO)
    real = Pack.run

    def run(self: Any, job: Any, settings: Any, progress: Any) -> Any:
        if self.id == ONE:
            shop.put(TWO, 99)
        return real(self, job, settings, progress)

    monkeypatch.setattr(Pack, "run", run)
    assert shop.preprocess()[0] == 200
    jobs = {j.plugin_id: j for j in shop.settled()}
    assert shop.ran == [1]
    assert jobs[TWO].state is JobState.FAILED and "has not been confirmed" in str(jobs[TWO].error)


def test_an_earlier_result_is_not_used_for_an_unconfirmed_pack(shop: Shop) -> None:
    """Results of an earlier run may have come with the project as well."""
    shop.put(ONE, 1)
    shop.confirm(ONE)
    shop.steps(ONE)
    assert shop.preprocess()[0] == 200
    shop.settled()
    shop.state.trust.revoke(ONE)
    assert shop.preprocess(useCache=True) == UNTRUSTED


def test_a_job_runs_again_only_on_a_confirmed_pack(shop: Shop) -> None:
    """Retry of a job, and the final of a preview, after the pack was replaced."""
    pack = "generate.one"
    shop.put(pack, 1)
    shop.confirm(pack)
    a, b = (c["src"] for c in shop.client.get("/project").json()["project"]["cuts"][:2])
    body = {"pluginId": pack, "input": {"cut_a": a, "cut_b": b}, "useCache": False}
    shop.state.jobs.pause()
    _, waiting = shop.post("/jobs", body)
    assert shop.client.post(f"/jobs/{waiting['id']}/cancel").status_code == 200
    shop.state.jobs.resume()
    _, preview = shop.post("/jobs", {**body, "stage": "preview"})
    shop.settled()
    assert shop.ran == [1]
    shop.put(pack, 2)
    again = (f"/jobs/{waiting['id']}/retry", f"/jobs/{preview['id']}/finalize")
    for path in again:
        assert shop.post(path) == UNTRUSTED
    shop.settled()
    assert shop.ran == [1]
    shop.confirm(pack)
    for path in again:
        assert shop.post(path)[0] == 200


def test_an_export_runs_only_on_a_confirmed_pack(shop: Shop) -> None:
    pack = "render.one"
    shop.put(pack, 1)
    body = {"folder": shop.folder, "pluginId": pack}
    assert shop.post("/timeline/build", {"folder": shop.folder})[0] == 200
    assert shop.post("/timeline/export", body) == UNTRUSTED
    shop.confirm(pack)
    assert shop.post("/timeline/export", body)[0] == 200


def test_a_waiting_job_runs_the_pack_that_was_checked(shop: Shop) -> None:
    """The pack is replaced while the job waits: the job keeps the confirmed one it was admitted with."""
    shop.put(ONE, 1)
    shop.confirm(ONE)
    shop.steps(ONE)
    shop.state.jobs.pause()
    assert shop.preprocess()[0] == 200
    shop.put(ONE, 99)
    shop.state.jobs.resume()
    shop.settled()
    assert shop.ran == [1]


def test_every_route_that_queues_a_job_checks_the_pack() -> None:
    """A new call of the queue has to make the check itself: nothing below it does."""
    found = []
    for path in sorted(API.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        functions = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)]
        for node in functions:
            calls = {ast.unparse(c.func): c.lineno for c in ast.walk(node) if isinstance(c, ast.Call)}
            inner = [f for f in functions if f is not node and f in set(ast.walk(node))]
            if "state.jobs.submit" not in calls or any("state.jobs.submit" in ast.unparse(f) for f in inner):
                continue
            found.append(f"{path.name}:{node.name}")
            assert calls.get("require_confirmed", 10**9) < calls["state.jobs.submit"], found[-1]
    assert found == ["cut_routes.py:start_step", "job_routes.py:submit"]
