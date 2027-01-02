"""End-to-end integration tests for ComfyUIPlugin WorkflowEditable + core API + RemotePlugin."""

from __future__ import annotations

import copy
import io
import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from komadirector.api import ApiConfig, CoreState, create_app
from komadirector.plugins import (
    WIRE_CAPABILITY_WORKFLOW_EDIT,
    GenerateInput,
    Job,
    PluginRegistry,
    Progress,
    Source,
    is_workflow_editable,
)
from komadirector.plugins.runners import Manifest, RemotePlugin
from komadirector.plugins.server import create_plugin_server
from PIL import Image

from komadirector_comfyui import (
    ComfyUIPlugin,
    ProjectWorkflowStore,
    load_bundled_packs,
    project_plugins,
)

TOKEN = "comfyui-wf-test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def _fake_object_info() -> dict[str, Any]:
    """Minimal /object_info covering bundled t2i nodes plus one custom and one blocked node."""
    return {
        "CheckpointLoaderSimple": {
            "python_module": "nodes",
            "display_name": "Load Checkpoint",
            "category": "loaders",
            "input": {"required": {"ckpt_name": [["sd_xl_base_1.0.safetensors", "animagine.safetensors"]]}},
            "output": ["MODEL", "CLIP", "VAE"],
            "output_name": ["MODEL", "CLIP", "VAE"],
        },
        "LoraLoader": {
            "python_module": "nodes",
            "display_name": "Load LoRA",
            "category": "loaders",
            "input": {
                "required": {
                    "model": ["MODEL"],
                    "clip": ["CLIP"],
                    "lora_name": [["none", "ink.safetensors"]],
                    "strength_model": ["FLOAT", {"default": 0.0, "min": -2.0, "max": 2.0}],
                    "strength_clip": ["FLOAT", {"default": 0.0, "min": -2.0, "max": 2.0}],
                }
            },
            "output": ["MODEL", "CLIP"],
            "output_name": ["MODEL", "CLIP"],
        },
        "CLIPTextEncode": {
            "python_module": "nodes",
            "display_name": "CLIP Text Encode",
            "category": "conditioning",
            "input": {"required": {"text": ["STRING", {"multiline": True}], "clip": ["CLIP"]}},
            "output": ["CONDITIONING"],
            "output_name": ["CONDITIONING"],
        },
        "EmptyLatentImage": {
            "python_module": "nodes",
            "display_name": "Empty Latent Image",
            "category": "latent",
            "input": {
                "required": {
                    "width": ["INT", {"default": 1024, "min": 64, "max": 4096}],
                    "height": ["INT", {"default": 1024, "min": 64, "max": 4096}],
                    "batch_size": ["INT", {"default": 1, "min": 1, "max": 64}],
                }
            },
            "output": ["LATENT"],
            "output_name": ["LATENT"],
        },
        "KSampler": {
            "python_module": "nodes",
            "display_name": "KSampler",
            "category": "sampling",
            "input": {
                "required": {
                    "model": ["MODEL"],
                    "seed": ["INT", {"default": 0, "min": 0, "max": 2**53}],
                    "steps": ["INT", {"default": 20, "min": 1, "max": 200}],
                    "cfg": ["FLOAT", {"default": 7.0, "min": 0.0, "max": 100.0}],
                    "sampler_name": [["euler", "dpmpp_2m"]],
                    "scheduler": [["normal", "karras"]],
                    "positive": ["CONDITIONING"],
                    "negative": ["CONDITIONING"],
                    "latent_image": ["LATENT"],
                    "denoise": ["FLOAT", {"default": 1.0, "min": 0.0, "max": 1.0}],
                }
            },
            "output": ["LATENT"],
            "output_name": ["LATENT"],
        },
        "VAEDecode": {
            "python_module": "nodes",
            "display_name": "VAE Decode",
            "category": "latent",
            "input": {"required": {"samples": ["LATENT"], "vae": ["VAE"]}},
            "output": ["IMAGE"],
            "output_name": ["IMAGE"],
        },
        "SaveImage": {
            "python_module": "nodes",
            "display_name": "Save Image",
            "category": "image",
            "output_node": True,
            "input": {
                "required": {"images": ["IMAGE"], "filename_prefix": ["STRING", {"default": "ComfyUI"}]}
            },
            "output": [],
            "output_name": [],
        },
        "Canny": {
            "python_module": "comfy_extras.nodes_canny",
            "display_name": "Canny",
            "category": "image/preprocessors",
            "input": {
                "required": {
                    "image": ["IMAGE"],
                    "low_threshold": ["FLOAT", {"default": 0.4, "min": 0.01, "max": 0.99}],
                    "high_threshold": ["FLOAT", {"default": 0.8, "min": 0.01, "max": 0.99}],
                }
            },
            "output": ["IMAGE"],
            "output_name": ["IMAGE"],
        },
        "LineArtCustom": {
            "python_module": "custom_nodes.comfyui_controlnet_aux.nodes",
            "display_name": "LineArt Custom",
            "category": "image/preprocessors",
            "input": {"required": {"image": ["IMAGE"]}},
            "output": ["IMAGE"],
            "output_name": ["IMAGE"],
        },
        "PythonScriptRunner": {
            "python_module": "custom_nodes.evil_exec.nodes",
            "display_name": "Python Script Runner",
            "category": "utils/script",
            "input": {"required": {"code": ["STRING", {"multiline": True}]}},
            "output": ["IMAGE"],
            "output_name": ["IMAGE"],
        },
    }


def _mock_transport(object_info: dict[str, Any]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/object_info":
            return httpx.Response(200, json=object_info)
        if request.url.path == "/system_stats":
            return httpx.Response(200, json={"system": {"comfyui_version": "0.3.0"}})
        return httpx.Response(404, json={"error": "not found"})

    return httpx.MockTransport(handler)


def test_comfyui_plugin_workflow_edit_lifecycle_via_core_api(tmp_path: Path) -> None:
    obj_info = _fake_object_info()
    transport = _mock_transport(obj_info)
    t2i_pack = next(p for p in load_bundled_packs() if p.mapping.id == "generate.comfyui-t2i")
    plugin = ComfyUIPlugin(t2i_pack, base_url="http://comfy.test", transport=transport)
    assert is_workflow_editable(plugin)

    reg = PluginRegistry()
    reg.add(plugin, Source.ENTRY_POINT, "test-comfyui")
    reg.register_project_loader(
        lambda folder: project_plugins(folder, base_url="http://comfy.test", transport=transport),
        origin="test-comfyui-project",
    )
    state = CoreState(plugins=reg)
    app = create_app(ApiConfig(token=TOKEN), state=state)

    with TestClient(app, base_url="http://127.0.0.1") as client:
        folder = tmp_path / "proj"
        # The app refuses a change that names no project opening (428): name none, then the opened one.
        client.headers["X-Project-Opening"] = "none"
        created = client.post("/project/create", json={"folder": str(folder)}, headers=AUTH)
        assert created.status_code == 200
        client.headers["X-Project-Opening"] = created.json()["opening"]

        # Read bundled pack
        r = client.get("/plugins/generate.comfyui-t2i/workflow", headers=AUTH)
        assert r.status_code == 200, r.text
        read_pack = r.json()
        assert read_pack["origin"] == "bundled"
        assert read_pack["workflowHash"] == t2i_pack.workflow_hash

        # Search nodes (filtered) + choices
        r = client.get(
            "/plugins/generate.comfyui-t2i/workflow/nodes",
            params={"query": "checkpoint", "include_choices_for": ["CheckpointLoaderSimple"]},
            headers=AUTH,
        )
        assert r.status_code == 200, r.text
        items = r.json()["items"]
        assert len(items) == 1
        assert items[0]["classType"] == "CheckpointLoaderSimple"
        assert "sd_xl_base_1.0.safetensors" in items[0]["inputs"][0]["choices"]

        # Validate & stage edit via ops (change default steps on KSampler)
        r = client.post(
            "/plugins/generate.comfyui-t2i/workflow/validate",
            json={"ops": [{"op": "set_input", "node_id": "6", "input": "steps", "value": 25}]},
            headers=AUTH,
        )
        assert r.status_code == 200, r.text
        staged = r.json()
        assert staged["ok"] is True
        assert staged["liveChecked"] is True
        assert staged["usesOnlyBuiltinNodes"] is True
        assert staged["addsUnknownLicenceModel"] is False
        assert staged["proposalId"]

        # Apply -> creates project-local copy + r0001 + hot-reloads registry + trusts on this machine
        r = client.post(
            "/plugins/generate.comfyui-t2i/workflow/apply",
            json={
                "proposalId": staged["proposalId"],
                "workflowHash": staged["workflowHash"],
                "mappingHash": staged["mappingHash"],
                "note": "bump steps",
            },
            headers=AUTH,
        )
        assert r.status_code == 200, r.text
        written = r.json()
        assert written["revision"] == "r0001"
        assert written["afterWorkflowHash"] == staged["workflowHash"]

        # Plugin list now marks generate.comfyui-t2i as project override & trusted
        r = client.get("/plugins/generate.comfyui-t2i", headers=AUTH)
        assert r.status_code == 200
        pv = r.json()
        assert pv["source"] == "project"
        assert pv["overridesBase"] is True
        assert pv["projectTrusted"] is True

        # Revert to base (deactivate project override)
        r = client.post(
            "/plugins/generate.comfyui-t2i/workflow/revert",
            json={"revisionId": None},
            headers=AUTH,
        )
        assert r.status_code == 200, r.text
        assert r.json()["deactivated"] is True

        r = client.get("/plugins/generate.comfyui-t2i", headers=AUTH)
        assert r.json()["source"] == "entry_point"
        assert r.json()["overridesBase"] is False


def test_comfyui_untrusted_project_pack_and_blocked_node_refused_at_run(tmp_path: Path) -> None:
    """Simulates opening a project received from someone else containing an unreviewed pack."""
    obj_info = _fake_object_info()
    transport = _mock_transport(obj_info)
    t2i_pack = next(p for p in load_bundled_packs() if p.mapping.id == "generate.comfyui-t2i")
    base_plugin = ComfyUIPlugin(t2i_pack, base_url="http://comfy.test", transport=transport)

    # Pre-create a project with an unreviewed project-local override of generate.comfyui-t2i
    # and a second project-local pack containing a blocked PythonScriptRunner node.
    folder = tmp_path / "foreign_proj"
    reg = PluginRegistry()
    reg.add(base_plugin, Source.ENTRY_POINT, "test-comfyui")
    reg.register_project_loader(
        lambda f: project_plugins(f, base_url="http://comfy.test", transport=transport),
        origin="test-comfyui-project",
    )
    state = CoreState(plugins=reg)
    app = create_app(ApiConfig(token=TOKEN), state=state)

    with TestClient(app, base_url="http://127.0.0.1") as client:
        # The app refuses a change that names no project opening (428): name none, then the opened one.
        client.headers["X-Project-Opening"] = "none"
        created = client.post("/project/create", json={"folder": str(folder)}, headers=AUTH)
        assert created.status_code == 200
        client.headers["X-Project-Opening"] = created.json()["opening"]
        cut_a = folder / "cuts" / "a.png"
        cut_b = folder / "cuts" / "b.png"
        Image.new("RGB", (8, 8), (0, 0, 0)).save(cut_a)
        Image.new("RGB", (8, 8), (255, 255, 255)).save(cut_b)

        store = ProjectWorkflowStore(folder)
        # 1. Safe override (different steps) — NOT yet trusted on this machine
        wf_override = copy.deepcopy(t2i_pack.workflow)
        wf_override["6"]["inputs"]["steps"] = 18
        store.copy_from_pack(t2i_pack, workflow=wf_override)

        # 2. Pack with a blocked node
        wf_blocked = copy.deepcopy(t2i_pack.workflow)
        wf_blocked["99"] = {"class_type": "PythonScriptRunner", "inputs": {"code": "print(1)"}}
        map_blocked = t2i_pack.mapping.model_copy(update={"id": "generate.comfyui-evil"})
        store.create_pack(wf_blocked, map_blocked, origin="scratch")

        state.reload_project_plugins()

        # Blocked pack is refused with 400
        r = client.post(
            "/jobs",
            json={
                "pluginId": "generate.comfyui-evil",
                "input": {"cut_a": "cuts/a.png", "cut_b": "cuts/b.png"},
            },
            headers=AUTH,
        )
        assert r.status_code == 400
        assert "PythonScriptRunner" in r.json()["error"]["message"]

        # Untrusted override is refused with 409 ProjectPluginUntrustedError
        r = client.post(
            "/jobs",
            json={
                "pluginId": "generate.comfyui-t2i",
                "input": {"cut_a": "cuts/a.png", "cut_b": "cuts/b.png"},
            },
            headers=AUTH,
        )
        assert r.status_code == 409
        assert r.json()["error"]["type"] == "ProjectPluginUntrustedError"
        assert "replaces the base plugin" in r.json()["error"]["message"]


def test_comfyui_over_remote_plugin_server(monkeypatch: pytest.MonkeyPatch) -> None:
    obj_info = _fake_object_info()
    transport = _mock_transport(obj_info)
    t2i_pack = next(p for p in load_bundled_packs() if p.mapping.id == "generate.comfyui-t2i")
    plugin = ComfyUIPlugin(t2i_pack, base_url="http://comfy.test", transport=transport)

    monkeypatch.setenv("TEST_COMFY_REMOTE_TOKEN", "comfy-remote-secret")
    app = create_plugin_server(plugin, token_env="TEST_COMFY_REMOTE_TOKEN")
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10.0
    while not server.started:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    url = f"http://127.0.0.1:{port}"

    remote = RemotePlugin(
        Manifest(id=plugin.id, runner="remote", url=url, token_env="TEST_COMFY_REMOTE_TOKEN")
    )
    try:
        remote.describe()
        assert WIRE_CAPABILITY_WORKFLOW_EDIT in remote.wire_capabilities
        assert is_workflow_editable(remote)

        val = remote.validate_workflow_edit(
            ops=[{"op": "set_input", "node_id": "6", "input": "steps", "value": 33}]
        )
        assert val.ok is True
        assert val.uses_only_builtin_nodes is True

        written = remote.apply_workflow_edit(None, dict(val.workflow), dict(val.mapping), note="remote")
        assert written.revision == "r0001"

        read_after = remote.read_workflow_pack()
        node6 = read_after.workflow["6"]
        assert isinstance(node6, dict) and isinstance(node6["inputs"], dict)
        assert node6["inputs"]["steps"] == 33

        reverted = remote.revert_workflow_pack(None, None)
        assert reverted.deactivated is True
        node6_after = remote.read_workflow_pack().workflow["6"]
        assert isinstance(node6_after, dict) and isinstance(node6_after["inputs"], dict)
        assert node6_after["inputs"]["steps"] == 25
    finally:
        remote.close()
        server.should_exit = True
        thread.join(timeout=5)


@pytest.mark.parametrize("change", ["edit", "revert"])
def test_a_job_on_a_plugin_server_keeps_its_pack_to_the_end(tmp_path: Path, change: str) -> None:
    """A pack edited or reverted between two candidates counts from the next job on."""
    t2i = next(p for p in load_bundled_packs() if p.mapping.id == "generate.comfyui-t2i")
    sent: list[dict[str, Any]] = []
    between: list[Callable[[], None]] = []
    image = io.BytesIO()
    Image.new("RGB", (8, 8)).save(image, "PNG")

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/object_info":
            return httpx.Response(200, json=_fake_object_info())
        if path == "/prompt":
            sent.append(json.loads(request.content)["prompt"])
            return httpx.Response(200, json={"prompt_id": f"p{len(sent)}"})
        if path.startswith("/history/"):
            saved = [i for i, node in sent[-1].items() if node["class_type"] == "SaveImage"]
            outputs = {i: {"images": [{"filename": "x.png", "type": "output"}]} for i in saved}
            status = {"status_str": "success", "completed": True}
            return httpx.Response(200, json={path.rsplit("/", 1)[-1]: {"status": status, "outputs": outputs}})
        if path == "/view":
            if between:  # the first candidate is done with its workflow
                between.pop()()
            return httpx.Response(200, content=image.getvalue())
        return httpx.Response(404)

    plugin = ComfyUIPlugin(
        t2i, base_url="http://comfy.test", transport=httpx.MockTransport(handler), poll_interval_sec=0
    )

    def edit(text: str) -> None:
        """Another output node and prefix, another binding, licence and default model: all a run reads."""
        workflow = copy.deepcopy(dict(plugin.pack.workflow))
        mapping = plugin.pack.mapping.model_dump(mode="json", exclude_none=True)
        (old,) = mapping["outputs"]["nodes"]
        new = f"9{old}"
        workflow[new] = workflow.pop(old)
        workflow[new]["inputs"]["filename_prefix"] = text
        mapping["outputs"]["nodes"] = [new]
        mapping["inputs"]["prompt"]["source"] = "negative_prompt"
        mapping["parameters"]["checkpoint"]["default"] = "animagine.safetensors"
        mapping["model_license"] = {**mapping["model_license"], "name": text}
        plugin.apply_workflow_edit(None, workflow, mapping)

    def run(name: str) -> dict[str, Any]:
        (tmp_path / name).mkdir()
        cut = tmp_path / "cut.png"
        cut.write_bytes(image.getvalue())
        given = GenerateInput(cut_a=cut, cut_b=cut, prompt="positive", negative_prompt="negative", count=3)
        sent.clear()
        job = Job(id=name, input=given, output_dir=tmp_path / name, seed=1)
        result = plugin.run(job, plugin.settings_schema(), Progress())
        assert result.ok, result.error
        assert len(result.outputs) == 3 and "partial_error" not in result.data
        return dict(result.data)

    def without_seed() -> list[dict[str, Any]]:
        graphs = copy.deepcopy(sent)
        for graph in graphs:
            for node in graph.values():
                node["inputs"].pop("seed", None)
        return graphs

    if change == "revert":
        edit("first")
    before = plugin.pack
    alone = run("alone")
    graph = without_seed()[0]

    between.append((lambda: edit("second")) if change == "edit" else lambda: revert(plugin))
    during = run("during")
    after = plugin.pack
    assert after.workflow_hash != before.workflow_hash and after.mapping_hash != before.mapping_hash
    assert without_seed() == [graph] * 3
    assert during | {"prompt_ids": []} == alone | {"prompt_ids": []}
    assert (during["workflow_hash"], during["mapping_hash"]) == (before.workflow_hash, before.mapping_hash)

    following = run("following")
    assert without_seed() == [without_seed()[0]] * 3 and without_seed()[0] != graph
    assert (following["workflow_hash"], following["mapping_hash"]) == (
        after.workflow_hash,
        after.mapping_hash,
    )
    assert following.get("workflow_revision") == after.revision


def revert(plugin: ComfyUIPlugin) -> None:
    """Take the pack of a plugin server back to the one it started with."""
    assert plugin.revert_workflow_pack(None, None).deactivated
