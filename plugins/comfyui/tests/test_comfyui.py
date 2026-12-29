"""Tests for ``komadirector-comfyui`` (generic ComfyUI workflow-pack plugin)."""

from __future__ import annotations

import copy
import io
import json
import os
import shutil
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient
from komadirector import plugins as pl
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import CoreState
from komadirector.jobs import JobQueue, JobState
from komadirector.plugins.runners import ProcessPlugin, RemotePlugin, load_manifest
from komadirector.plugins.server import create_plugin_server
from komadirector.runs import RunStore
from PIL import Image
from pydantic import ValidationError

from komadirector_comfyui import (
    BUNDLED_PACKS_DIR,
    COMFYUI_PACKS_DIR_ENV,
    COMFYUI_TOKEN_ENV,
    COMFYUI_URL_ENV,
    ComfyUIClient,
    ComfyUIPlugin,
    check_pack_health,
    check_packs_health,
    load_bundled_packs,
    load_pack,
    plugins,
)

# ------------------------------------------------------------------ test fixtures & fake ComfyUI


def _png_bytes(color: tuple[int, int, int], size: tuple[int, int] = (32, 48)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _save_image(path: Path, color: tuple[int, int, int], size: tuple[int, int] = (64, 96)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, format="PNG")
    return path


def _default_object_info(*, v3_combo: bool = False) -> dict[str, Any]:
    """ComfyUI ``/object_info`` catalog containing all nodes and default models for t2i, i2i, flf2v."""

    def combo(options: list[str]) -> list[Any]:
        return ["COMBO", {"options": options}] if v3_combo else [options]

    return {
        "CheckpointLoaderSimple": {
            "python_module": "nodes",
            "input": {"required": {"ckpt_name": combo(["sd_xl_base_1.0.safetensors", "alt.safetensors"])}},
        },
        "LoraLoader": {
            "python_module": "nodes",
            "input": {"required": {"lora_name": combo(["manga_ink.safetensors"])}},
        },
        "ControlNetLoader": {
            "python_module": "nodes",
            "input": {"required": {"control_net_name": combo(["lineart_sdxl.safetensors"])}},
        },
        "ControlNetApplyAdvanced": {"python_module": "nodes", "input": {"required": {}}},
        "CLIPTextEncode": {"python_module": "nodes", "input": {"required": {}}},
        "EmptyLatentImage": {"python_module": "nodes", "input": {"required": {}}},
        "LoadImage": {"python_module": "nodes", "input": {"required": {}}},
        "LoadImageMask": {"python_module": "nodes", "input": {"required": {}}},
        "ImageBlend": {"python_module": "comfy_extras.nodes_post_processing", "input": {"required": {}}},
        "VAEEncode": {"python_module": "nodes", "input": {"required": {}}},
        "SetLatentNoiseMask": {"python_module": "nodes", "input": {"required": {}}},
        "KSampler": {"python_module": "nodes", "input": {"required": {}}},
        "VAEDecode": {"python_module": "nodes", "input": {"required": {}}},
        "SaveImage": {"python_module": "nodes", "input": {"required": {}}},
        "UNETLoader": {
            "python_module": "nodes",
            "input": {"required": {"unet_name": combo(["wan2.1_flf2v_720p_14B_fp8_e4m3fn.safetensors"])}},
        },
        "CLIPLoader": {
            "python_module": "nodes",
            "input": {"required": {"clip_name": combo(["umt5_xxl_fp8_e4m3fn_scaled.safetensors"])}},
        },
        "VAELoader": {
            "python_module": "nodes",
            "input": {"required": {"vae_name": combo(["wan_2.1_vae.safetensors"])}},
        },
        "CLIPVisionLoader": {
            "python_module": "nodes",
            "input": {"required": {"clip_name": combo(["clip_vision_h.safetensors"])}},
        },
        "CLIPVisionEncode": {"python_module": "nodes", "input": {"required": {}}},
        "WanFirstLastFrameToVideo": {
            "python_module": "custom_nodes.ComfyUI-WanFLF",
            "input": {"required": {}},
        },
        "ModelSamplingSD3": {
            "python_module": "comfy_extras.nodes_model_advanced",
            "input": {"required": {}},
        },
        "CreateVideo": {"python_module": "comfy_extras.nodes_video", "input": {"required": {}}},
        "SaveVideo": {"python_module": "comfy_extras.nodes_video", "input": {"required": {}}},
    }


class FakeComfyUI:
    """In-memory mock of ComfyUI's HTTP endpoints for ``httpx.MockTransport`` and local TCP tests."""

    def __init__(
        self,
        *,
        object_info: dict[str, Any] | None = None,
        custom_node_versions: dict[str, str] | None = None,
        comfyui_version: str = "0.3.26",
        model_versions: dict[str, str] | None = None,
        polls_before_done: int = 1,
        start_prompt_immediately: bool = True,
    ) -> None:
        self.object_info: dict[str, Any] = (
            copy.deepcopy(object_info) if object_info is not None else _default_object_info()
        )
        self.custom_node_versions: dict[str, str] = (
            dict(custom_node_versions) if custom_node_versions is not None else {"ComfyUI-WanFLF": "1.2.0"}
        )
        self.comfyui_version = comfyui_version
        self.model_versions = dict(model_versions or {})
        self.polls_before_done = polls_before_done
        self.start_prompt_immediately = start_prompt_immediately

        self.uploaded_files: dict[str, bytes] = {}
        self.submitted_prompts: list[tuple[str, dict[str, Any]]] = []
        self.history: dict[str, dict[str, Any]] = {}
        self.outputs_data: dict[str, bytes] = {}
        self.running_prompt_ids: list[str] = []
        self.pending_prompt_ids: list[str] = []
        self.interrupt_requests: list[str] = []
        self.deleted_from_queue: list[str] = []
        self._poll_counts: dict[str, int] = {}
        self._counter = 0
        self._lock = threading.Lock()

    def _next_prompt_id(self) -> str:
        self._counter += 1
        return f"prompt-{self._counter:04d}"

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        if method == "GET" and path == "/object_info":
            return httpx.Response(200, json=self.object_info)
        if method == "GET" and path == "/system_stats":
            payload: dict[str, Any] = {"system": {"comfyui_version": self.comfyui_version}}
            if self.model_versions:
                payload["models"] = self.model_versions
            return httpx.Response(200, json=payload)
        if method == "GET" and path == "/customnode/installed":
            return httpx.Response(
                200,
                json={k: {"ver": v} for k, v in self.custom_node_versions.items()},
            )
        if method == "POST" and path == "/upload/image":
            content = request.content
            # Extract multipart filename and PNG payload cleanly.
            marker = b'filename="'
            idx = content.find(marker)
            assert idx != -1
            end = content.find(b'"', idx + len(marker))
            filename = content[idx + len(marker) : end].decode("utf-8")
            png_start = content.find(b"\x89PNG\r\n\x1a\n")
            png_end = content.find(b"IEND\xaeB`\x82")
            assert png_start != -1 and png_end != -1
            raw_png = content[png_start : png_end + 8]
            with self._lock:
                self.uploaded_files[filename] = raw_png
            return httpx.Response(200, json={"name": filename, "subfolder": "komadirector", "type": "input"})
        if method == "POST" and path == "/prompt":
            body = json.loads(request.content.decode("utf-8"))
            workflow = body["prompt"]
            with self._lock:
                pid = self._next_prompt_id()
                self.submitted_prompts.append((pid, workflow))
                if self.start_prompt_immediately:
                    self.running_prompt_ids.append(pid)
                else:
                    self.pending_prompt_ids.append(pid)
                self._poll_counts[pid] = 0
                out_nodes: dict[str, Any] = {}
                for node_id, node in workflow.items():
                    ctype = node.get("class_type")
                    if ctype == "SaveImage":
                        fname = f"{pid}_img.png"
                        self.outputs_data[fname] = _png_bytes((10 + self._counter * 20, 80, 160))
                        out_nodes[node_id] = {
                            "images": [{"filename": fname, "subfolder": "", "type": "output"}]
                        }
                    elif ctype == "SaveVideo":
                        fname = f"{pid}_vid.mp4"
                        self.outputs_data[fname] = b"\x00\x00\x00\x18ftypmp42fake-video-bytes"
                        out_nodes[node_id] = {
                            "videos": [{"filename": fname, "subfolder": "", "type": "output"}]
                        }
                self.history[pid] = {
                    "status": {"status_str": "success", "completed": True, "messages": []},
                    "outputs": out_nodes,
                }
            return httpx.Response(200, json={"prompt_id": pid, "number": self._counter, "node_errors": {}})
        if method == "GET" and path.startswith("/history/"):
            pid = path.rsplit("/", 1)[-1]
            with self._lock:
                self._poll_counts[pid] = self._poll_counts.get(pid, 0) + 1
                if self._poll_counts[pid] < self.polls_before_done:
                    return httpx.Response(200, json={})
                if pid in self.running_prompt_ids:
                    self.running_prompt_ids.remove(pid)
                entry = self.history.get(pid)
            return httpx.Response(200, json={pid: entry} if entry is not None else {})
        if method == "GET" and path == "/view":
            fname = request.url.params.get("filename", "")
            with self._lock:
                data = self.outputs_data.get(fname)
            if data is None:
                return httpx.Response(404, text="not found")
            return httpx.Response(200, content=data)
        if method == "GET" and path == "/queue":
            with self._lock:
                return httpx.Response(
                    200,
                    json={
                        "queue_running": [[0, pid, {}, {}, []] for pid in self.running_prompt_ids],
                        "queue_pending": [[1, pid, {}, {}, []] for pid in self.pending_prompt_ids],
                    },
                )
        if method == "POST" and path == "/queue":
            body = json.loads(request.content.decode("utf-8"))
            with self._lock:
                for pid in body.get("delete") or []:
                    self.deleted_from_queue.append(pid)
                    if pid in self.pending_prompt_ids:
                        self.pending_prompt_ids.remove(pid)
            return httpx.Response(200, json={})
        if method == "POST" and path == "/interrupt":
            body = json.loads(request.content)
            with self._lock:
                self.interrupt_requests.append(body["prompt_id"])
            return httpx.Response(200, json={})
        return httpx.Response(404, text="unknown endpoint")

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _FakeComfyHTTPServer:
    """Runs ``FakeComfyUI`` on a real localhost TCP port for ProcessPlugin & RemotePlugin tests."""

    def __init__(self, fake: FakeComfyUI) -> None:
        self.fake = fake
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> _FakeComfyHTTPServer:
        fake = self.fake

        class Handler(BaseHTTPRequestHandler):
            def _dispatch(self, method: str) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length > 0 else b""
                req = httpx.Request(method, f"http://127.0.0.1{self.path}", content=body)
                resp = fake.handle(req)
                self.send_response(resp.status_code)
                for k, v in resp.headers.items():
                    if k.lower() != "content-length":
                        self.send_header(k, v)
                self.send_header("Content-Length", str(len(resp.content)))
                self.end_headers()
                self.wfile.write(resp.content)

            def do_GET(self) -> None:
                self._dispatch("GET")

            def do_POST(self) -> None:
                self._dispatch("POST")

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_: Any) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)


class _LiveUvicornServer:
    """Runs a FastAPI ``create_plugin_server`` app on a free localhost port."""

    def __init__(self, app: FastAPI) -> None:
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self._server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error")
        )
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    def __enter__(self) -> _LiveUvicornServer:
        self._thread.start()
        deadline = time.monotonic() + 10
        while not self._server.started:
            assert time.monotonic() < deadline, "remote plugin server did not start"
            time.sleep(0.02)
        return self

    def __exit__(self, *_: Any) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=5)


def _pack_by_id(pack_id: str) -> Any:
    for pack in load_bundled_packs():
        if pack.mapping.id == pack_id:
            return pack
    raise AssertionError(f"pack {pack_id!r} not found")


# ------------------------------------------------------------------ contract, schema & packs


def test_bundled_packs_satisfy_contract_and_generate_described_schemas() -> None:
    loaded = plugins()
    by_id = {p.id: p for p in loaded}
    assert set(by_id) == {"generate.comfyui-t2i", "generate.comfyui-i2i", "motion.comfyui-flf2v"}

    for plugin in loaded:
        checked = pl.check_plugin(plugin)
        schema = pl.settings_schema(checked)
        defaults = pl.default_settings(checked)
        assert defaults is not None
        props = schema["properties"]
        assert "base_url" not in props and "endpoint" not in props
        for key, prop in props.items():
            assert prop.get("title"), f"{plugin.id}.{key} missing title"
            assert prop.get("description"), f"{plugin.id}.{key} missing description"
            assert key in defaults

    # Verify i2i exposes the knobs described (denoise, reference weight, LoRA, ControlNet).
    i2i_props = pl.settings_schema(pl.check_plugin(by_id["generate.comfyui-i2i"]))["properties"]
    assert i2i_props["denoise"]["minimum"] == 0.0 and i2i_props["denoise"]["maximum"] == 1.0
    assert i2i_props["reference_b_weight"]["minimum"] == 0.0
    assert "lora_name" in i2i_props and "lora_strength" in i2i_props
    assert "controlnet_name" in i2i_props and "controlnet_strength" in i2i_props
    assert "enum" in i2i_props["sampler_name"]

    # Reject unknown keys and out-of-range parameters.
    i2i = pl.check_plugin(by_id["generate.comfyui-i2i"])
    with pytest.raises(ValidationError):
        pl.validate_settings(i2i, {"base_url": "http://evil.example:8188"})
    with pytest.raises(ValidationError):
        pl.validate_settings(i2i, {"denoise": 1.5})
    with pytest.raises(ValidationError):
        pl.validate_settings(i2i, {"sampler_name": "not_a_sampler"})


def test_entry_point_discovery_loads_comfyui_plugins() -> None:
    registry = pl.discover(folders=[])
    assert registry.problems == []
    assert "generate.comfyui-t2i" in registry
    assert "generate.comfyui-i2i" in registry
    assert "motion.comfyui-flf2v" in registry


def test_custom_pack_dir_and_invalid_pack_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A user-supplied ToonCrafter workflow pack works with zero Python changes.
    pack_dir = tmp_path / "packs" / "tooncrafter"
    pack_dir.mkdir(parents=True)
    (pack_dir / "workflow.json").write_text(
        json.dumps(
            {
                "1": {"class_type": "LoadImage", "inputs": {"image": "a.png"}},
                "2": {"class_type": "LoadImage", "inputs": {"image": "b.png"}},
                "3": {
                    "class_type": "ToonCrafterInterpolation",
                    "inputs": {"start": ["1", 0], "end": ["2", 0], "steps": 25},
                },
                "4": {"class_type": "SaveVideo", "inputs": {"video": ["3", 0]}},
            }
        ),
        encoding="utf-8",
    )
    (pack_dir / "mapping.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "motion.comfyui-tooncrafter",
                "version": "0.1.0",
                "role": "motion",
                "name": "ToonCrafter Custom Pack",
                "description": "Custom workflow pack using a custom ComfyUI node.",
                "capabilities": ["two_references", "video_out"],
                "parameters": {
                    "steps": {
                        "type": "integer",
                        "title": "Steps",
                        "description": "Denoising steps",
                        "default": 25,
                        "minimum": 1,
                        "maximum": 50,
                        "targets": [{"node": "3", "input": "steps"}],
                    }
                },
                "inputs": {
                    "cut_a": {"source": "cut_a", "targets": [{"node": "1", "input": "image"}]},
                    "cut_b": {"source": "cut_b", "targets": [{"node": "2", "input": "image"}]},
                },
                "outputs": {"nodes": ["4"], "media_keys": ["videos"]},
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv(COMFYUI_PACKS_DIR_ENV, str(tmp_path / "packs"))
    loaded = {p.id: p for p in plugins()}
    assert "motion.comfyui-tooncrafter" in loaded

    # Health check reports the missing custom node when absent from /object_info.
    fake = FakeComfyUI()
    tc = ComfyUIPlugin(load_pack(pack_dir), transport=fake.transport())
    health = tc.health()
    assert health.status is pl.HealthStatus.UNAVAILABLE
    assert "ToonCrafterInterpolation" in health.message

    # Invalid pack: unknown node reference is rejected at load time.
    bad_dir = tmp_path / "bad_pack"
    bad_dir.mkdir()
    (bad_dir / "workflow.json").write_text(
        json.dumps({"1": {"class_type": "SaveImage", "inputs": {}}}), encoding="utf-8"
    )
    (bad_dir / "mapping.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "generate.comfyui-bad",
                "version": "0.1.0",
                "role": "generate",
                "name": "Bad Pack",
                "description": "Broken reference",
                "parameters": {
                    "steps": {
                        "type": "integer",
                        "title": "Steps",
                        "description": "Steps",
                        "default": 10,
                        "targets": [{"node": "999", "input": "steps"}],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="unknown node '999'"):
        load_pack(bad_dir)


# ------------------------------------------------------------------ health checks


@pytest.mark.parametrize("v3_combo", [False, True])
def test_health_reports_ok_missing_custom_node_missing_model_and_unreachable(v3_combo: bool) -> None:
    fake = FakeComfyUI(object_info=_default_object_info(v3_combo=v3_combo))
    i2i_pack = _pack_by_id("generate.comfyui-i2i")
    flf_pack = _pack_by_id("motion.comfyui-flf2v")

    # 1. All nodes & default models present -> ok (optional LoRA/ControlNet "none" not flagged).
    assert ComfyUIPlugin(i2i_pack, transport=fake.transport()).health().status is pl.HealthStatus.OK
    assert ComfyUIPlugin(flf_pack, transport=fake.transport()).health().status is pl.HealthStatus.OK

    # 2. Missing custom node -> UNAVAILABLE naming the exact node.
    del fake.object_info["WanFirstLastFrameToVideo"]
    h_missing_node = ComfyUIPlugin(flf_pack, transport=fake.transport()).health()
    assert h_missing_node.status is pl.HealthStatus.UNAVAILABLE
    assert "WanFirstLastFrameToVideo" in h_missing_node.message

    # 3. Missing model file -> UNAVAILABLE naming the exact missing model.
    fake.object_info["CheckpointLoaderSimple"]["input"]["required"]["ckpt_name"] = (
        ["COMBO", {"options": ["other_model.safetensors"]}] if v3_combo else [["other_model.safetensors"]]
    )
    h_missing_model = ComfyUIPlugin(i2i_pack, transport=fake.transport()).health()
    assert h_missing_model.status is pl.HealthStatus.UNAVAILABLE
    assert "sd_xl_base_1.0.safetensors" in h_missing_model.message

    # 4. Multi-pack health summary reports per-pack missing nodes and models in one call.
    reports = check_packs_health(
        load_bundled_packs(),
        ComfyUIClient(transport=fake.transport()),
    )
    assert reports["motion.comfyui-flf2v"].missing_nodes == ("WanFirstLastFrameToVideo",)
    assert reports["generate.comfyui-i2i"].missing_models == ("checkpoint=sd_xl_base_1.0.safetensors",)
    assert check_pack_health(i2i_pack, _default_object_info(v3_combo=v3_combo)).ok

    # 5. Unreachable server -> UNAVAILABLE with reason.
    def offline(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    h_offline = ComfyUIPlugin(i2i_pack, transport=httpx.MockTransport(offline)).health()
    assert h_offline.status is pl.HealthStatus.UNAVAILABLE
    assert "cannot reach ComfyUI" in h_offline.message


# ------------------------------------------------------------------ t2i, i2i, flf2v HTTP flow


def test_t2i_workflow_runs_with_and_without_lora(tmp_path: Path) -> None:
    fake = FakeComfyUI()
    plugin = ComfyUIPlugin(
        _pack_by_id("generate.comfyui-t2i"), transport=fake.transport(), poll_interval_sec=0
    )
    cut_a = _save_image(tmp_path / "a.png", (200, 10, 10))
    cut_b = _save_image(tmp_path / "b.png", (10, 10, 200))

    out1 = tmp_path / "t2i_no_lora"
    out1.mkdir()
    settings1 = plugin.settings_schema.model_validate({"width": 768, "height": 512, "steps": 12, "cfg": 5.5})
    res1 = plugin.run(
        pl.Job(
            id="t2i-1",
            input=pl.GenerateInput(
                cut_a=cut_a, cut_b=cut_b, prompt="rooftop skyline", negative_prompt="blur", count=2
            ),
            output_dir=out1,
            seed=40,
        ),
        settings1,
        pl.Progress(),
    )
    assert res1.ok, res1.error
    assert [p.name for p in res1.outputs] == ["cand_01.png", "cand_02.png"]
    assert all(p.is_file() for p in res1.outputs)
    assert len(fake.submitted_prompts) == 2
    wf0 = fake.submitted_prompts[0][1]
    wf1 = fake.submitted_prompts[1][1]
    assert "2" not in wf0  # LoraLoader bypassed when lora_name == "none" / strength == 0
    assert wf0["6"]["inputs"]["model"] == ["1", 0]
    assert wf0["5"]["inputs"]["width"] == 768 and wf0["5"]["inputs"]["height"] == 512
    assert wf0["6"]["inputs"]["steps"] == 12 and wf0["6"]["inputs"]["cfg"] == 5.5
    assert wf0["6"]["inputs"]["seed"] == 40 and wf1["6"]["inputs"]["seed"] == 41
    assert wf0["3"]["inputs"]["text"] == "rooftop skyline"
    assert wf0["4"]["inputs"]["text"] == "blur"
    assert res1.data[pl.DATA_MODEL_LICENCE] == plugin.model_licence.to_json()

    # Enable LoRA: node "2" stays in the graph and is recorded in active models.
    out2 = tmp_path / "t2i_lora"
    out2.mkdir()
    settings2 = plugin.settings_schema.model_validate(
        {"lora_name": "manga_ink.safetensors", "lora_strength": 0.8}
    )
    res2 = plugin.run(
        pl.Job(
            id="t2i-2",
            input=pl.GenerateInput(cut_a=cut_a, cut_b=cut_b, prompt="inked panel", count=1),
            output_dir=out2,
            seed=7,
        ),
        settings2,
        pl.Progress(),
    )
    assert res2.ok, res2.error
    assert (
        res2.data[pl.DATA_MODEL_LICENCE]
        == pl.ModelLicence(status="unknown", notes="This run used a replacement or add-on model.").to_json()
    )
    wf_lora = fake.submitted_prompts[-1][1]
    assert "2" in wf_lora
    assert wf_lora["2"]["inputs"]["lora_name"] == "manga_ink.safetensors"
    assert wf_lora["2"]["inputs"]["strength_model"] == 0.8
    assert wf_lora["6"]["inputs"]["model"] == ["2", 0]
    models = res2.data["models"]
    assert isinstance(models, list)
    assert {m["name"] for m in models if isinstance(m, dict)} == {"checkpoint", "lora"}


def test_i2i_workflow_runs_with_mapping_mask_lora_and_controlnet(tmp_path: Path) -> None:
    fake = FakeComfyUI(polls_before_done=2)
    plugin = ComfyUIPlugin(
        _pack_by_id("generate.comfyui-i2i"), transport=fake.transport(), poll_interval_sec=0
    )
    cut_a = _save_image(tmp_path / "a.png", (255, 0, 0))
    cut_b = _save_image(tmp_path / "b.png", (0, 0, 255))

    # 1. Plain i2i between Cut A and Cut B (no base/mask/LoRA/ControlNet).
    out1 = tmp_path / "i2i_plain"
    out1.mkdir()
    reports: list[tuple[float, str]] = []
    settings1 = plugin.settings_schema.model_validate(
        {"denoise": 0.45, "reference_b_weight": 0.35, "steps": 18, "sampler_name": "euler"}
    )
    res1 = plugin.run(
        pl.Job(
            id="i2i-1",
            input=pl.GenerateInput(cut_a=cut_a, cut_b=cut_b, prompt="character steps forward", count=2),
            output_dir=out1,
            seed=100,
        ),
        settings1,
        pl.Progress(lambda f, m: reports.append((f, m))),
    )
    assert res1.ok, res1.error
    assert [p.name for p in res1.outputs] == ["cand_01.png", "cand_02.png"]
    assert reports[-1] == (1.0, "candidate 2/2")
    # Cut A and Cut B uploaded once across both candidates.
    assert len(fake.uploaded_files) == 2
    wf_plain = fake.submitted_prompts[0][1]
    assert wf_plain["5"]["inputs"]["image"].startswith("komadirector/")
    assert wf_plain["6"]["inputs"]["image"].startswith("komadirector/")
    assert wf_plain["7"]["inputs"]["blend_factor"] == 0.35
    assert wf_plain["13"]["inputs"]["denoise"] == 0.45
    assert wf_plain["13"]["inputs"]["steps"] == 18
    assert wf_plain["13"]["inputs"]["sampler_name"] == "euler"
    assert wf_plain["13"]["inputs"]["latent_image"] == ["8", 0]
    assert wf_plain["13"]["inputs"]["positive"] == ["3", 0]
    assert "9" not in wf_plain and "10" not in wf_plain  # mask nodes bypassed
    assert "2" not in wf_plain  # LoRA bypassed
    assert "11" not in wf_plain and "12" not in wf_plain  # ControlNet bypassed

    # 2. Mask without base is refused before any HTTP call.
    submitted_before = len(fake.submitted_prompts)
    out_nobase = tmp_path / "i2i_nobase"
    out_nobase.mkdir()
    res_bad = plugin.run(
        pl.Job(
            id="i2i-nobase",
            input=pl.GenerateInput(cut_a=cut_a, cut_b=cut_b, mask=cut_a),
            output_dir=out_nobase,
        ),
        settings1,
        pl.Progress(),
    )
    assert not res_bad.ok and res_bad.error is not None and "base" in res_bad.error
    assert len(fake.submitted_prompts) == submitted_before

    # 3. Masked inpaint with base + LoRA + ControlNet active.
    base = _save_image(tmp_path / "base.png", (80, 80, 80))
    mask = tmp_path / "mask.png"
    Image.new("RGBA", (64, 96), (255, 255, 255, 0)).save(mask)  # fully transparent -> black grayscale
    out2 = tmp_path / "i2i_full"
    out2.mkdir()
    settings2 = plugin.settings_schema.model_validate(
        {
            "denoise": 0.75,
            "lora_name": "manga_ink.safetensors",
            "lora_strength": 0.7,
            "controlnet_name": "lineart_sdxl.safetensors",
            "controlnet_strength": 0.6,
        }
    )
    res2 = plugin.run(
        pl.Job(
            id="i2i-2",
            input=pl.GenerateInput(cut_a=cut_a, cut_b=cut_b, base=base, mask=mask, prompt="fix hand"),
            output_dir=out2,
            seed=9,
        ),
        settings2,
        pl.Progress(),
    )
    assert res2.ok, res2.error
    wf_full = fake.submitted_prompts[-1][1]
    assert {"2", "9", "10", "11", "12"} <= set(wf_full)
    assert wf_full["13"]["inputs"]["latent_image"] == ["10", 0]
    assert wf_full["13"]["inputs"]["positive"] == ["12", 0]
    assert wf_full["12"]["inputs"]["strength"] == 0.6
    # Verify transparent RGBA mask was flattened onto black grayscale on upload.
    uploaded_mask = fake.uploaded_files["komadirector_i2i-2_mask.png"]
    with Image.open(io.BytesIO(uploaded_mask)) as m:
        assert m.mode == "L" and m.getextrema() == (0, 0)


def test_flf2v_start_end_frame_i2v_workflow_runs_with_mapping(tmp_path: Path) -> None:
    fake = FakeComfyUI(
        custom_node_versions={"ComfyUI-WanFLF": "2.1.0"},
        model_versions={"wan2.1_flf2v_720p_14B_fp8_e4m3fn.safetensors": "sha256:abc123"},
    )
    plugin = ComfyUIPlugin(
        _pack_by_id("motion.comfyui-flf2v"), transport=fake.transport(), poll_interval_sec=0
    )
    cut_a = _save_image(tmp_path / "start.png", (200, 40, 40))
    cut_b = _save_image(tmp_path / "end.png", (40, 40, 200))
    out = tmp_path / "flf2v_out"
    out.mkdir()

    settings = plugin.settings_schema.model_validate(
        {
            "prompt": "camera pushes in as character turns head",
            "width": 640,
            "height": 384,
            "steps": 16,
            "cfg": 5.0,
            "shift": 7.5,
        }
    )
    res = plugin.run(
        pl.Job(
            id="flf-1",
            input=pl.MotionInput(cut_a=cut_a, cut_b=cut_b, duration_frames=25, fps=16),
            output_dir=out,
            seed=77,
        ),
        settings,
        pl.Progress(),
    )
    assert res.ok, res.error
    assert [p.name for p in res.outputs] == ["clip_01.mp4"]
    assert res.outputs[0].read_bytes().startswith(b"\x00\x00\x00\x18ftypmp42")
    assert res.seed == 77
    assert res.model == "comfyui:motion.comfyui-flf2v:wan2.1_flf2v_720p_14B_fp8_e4m3fn.safetensors"

    wf = fake.submitted_prompts[-1][1]
    assert wf["5"]["inputs"]["image"].startswith("komadirector/")
    assert wf["6"]["inputs"]["image"].startswith("komadirector/")
    assert wf["9"]["inputs"]["text"] == "camera pushes in as character turns head"
    assert wf["11"]["inputs"]["width"] == 640 and wf["11"]["inputs"]["height"] == 384
    assert wf["11"]["inputs"]["length"] == 25
    assert wf["12"]["inputs"]["shift"] == 7.5
    assert wf["13"]["inputs"]["steps"] == 16 and wf["13"]["inputs"]["seed"] == 77
    assert wf["15"]["inputs"]["fps"] == 16

    # Reproducibility metadata recorded in Result.data.
    assert str(res.data["workflow_hash"]).startswith("sha256:")
    assert str(res.data["mapping_hash"]).startswith("sha256:")
    assert res.data["comfyui_version"] == "0.3.26"
    assert res.data["custom_nodes"] == {"ComfyUI-WanFLF": "2.1.0"}
    models = res.data["models"]
    assert isinstance(models, list)
    unet = next(m for m in models if isinstance(m, dict) and m["name"] == "unet")
    assert unet["version"] == "sha256:abc123"


# ------------------------------------------------------------------ reproducibility & Core API


def test_reproducibility_record_tracks_custom_node_version_changes_and_core_cache(tmp_path: Path) -> None:
    unet_file = "wan2.1_flf2v_720p_14B_fp8_e4m3fn.safetensors"
    fake = FakeComfyUI(
        custom_node_versions={"ComfyUI-WanFLF": "1.0.0"},
        model_versions={unet_file: "sha256:aaa111"},
    )
    pack = _pack_by_id("motion.comfyui-flf2v")
    plugin = ComfyUIPlugin(pack, transport=fake.transport(), poll_interval_sec=0)

    registry = pl.PluginRegistry()
    registry.load_builtin([lambda: [plugin]])
    assert registry.problems == []

    auth = {"Authorization": "Bearer tok"}
    app = create_app(ApiConfig(token="tok", allowed_hosts=["testserver"]), CoreState(plugins=registry))
    with TestClient(app) as c:
        proj = tmp_path / "proj"
        # The app refuses a change that names no project opening (428): name none, then the opened one.
        c.headers["X-Project-Opening"] = "none"
        created = c.post("/project/create", json={"folder": str(proj)}, headers=auth)
        assert created.status_code == 200
        c.headers["X-Project-Opening"] = created.json()["opening"]
        cuts = [str(_save_image(tmp_path / f"c{i}.png", (40 * i, 90, 120))) for i in (1, 2)]
        assert c.post("/cuts/import", json={"files": cuts}, headers=auth).status_code == 200

        def run_motion(seed: int, *, use_cache: bool = True) -> dict[str, Any]:
            sub = c.post(
                "/jobs",
                json={
                    "pluginId": "motion.comfyui-flf2v",
                    "gap": ["c001", "c002"],
                    "input": {
                        "cut_a": "cuts/c001.png",
                        "cut_b": "cuts/c002.png",
                        "duration_frames": 17,
                        "fps": 16,
                    },
                    "seed": seed,
                    "useCache": use_cache,
                },
                headers=auth,
            )
            assert sub.status_code == 200, sub.text
            jid = sub.json()["id"]
            deadline = time.monotonic() + 10
            while True:
                info: dict[str, Any] = c.get(f"/jobs/{jid}", headers=auth).json()
                if info["state"] in ("succeeded", "failed", "cancelled"):
                    assert info["state"] == "succeeded", info["error"]
                    return info
                assert time.monotonic() < deadline
                time.sleep(0.01)

        first = run_motion(seed=11)
        record1 = json.loads((proj / "runs" / f"{first['id']}.json").read_text(encoding="utf-8"))
        assert record1["data"]["workflow_hash"] == pack.workflow_hash
        assert record1["data"]["mapping_hash"] == pack.mapping_hash
        assert record1["data"]["custom_nodes"] == {"ComfyUI-WanFLF": "1.0.0"}
        assert record1["data"]["comfyui_version"] == "0.3.26"
        assert record1["data"]["nodes"]["WanFirstLastFrameToVideo"] == {
            "python_module": "custom_nodes.ComfyUI-WanFLF",
            "version": "1.0.0",
        }
        assert record1["data"]["nodes"]["UNETLoader"]["python_module"] == "nodes"
        models1 = {m["name"]: m for m in record1["data"]["models"]}
        assert models1["unet"]["file"] == unet_file and models1["unet"]["version"] == "sha256:aaa111"
        assert {"clip", "vae"} <= set(models1)
        assert record1["model"] == f"comfyui:motion.comfyui-flf2v:{unet_file}"

        # Identical inputs + settings + seed hits the Core cache without calling ComfyUI again.
        cached = run_motion(seed=11)
        assert cached["cachedFrom"] == first["id"]
        assert len(fake.submitted_prompts) == 1

        # Changing a custom node version on the server updates the run record.
        fake.custom_node_versions["ComfyUI-WanFLF"] = "1.1.0"
        second = run_motion(seed=11, use_cache=False)
        record2 = json.loads((proj / "runs" / f"{second['id']}.json").read_text(encoding="utf-8"))
        assert record2["data"]["custom_nodes"] == {"ComfyUI-WanFLF": "1.1.0"}
        assert record2["data"]["custom_nodes"] != record1["data"]["custom_nodes"]
        assert record2["data"]["nodes"]["WanFirstLastFrameToVideo"]["version"] == "1.1.0"
        assert record2["data"]["workflow_hash"] == record1["data"]["workflow_hash"]

        # So do a different model file version and ComfyUI version reported by the server.
        fake.model_versions[unet_file] = "sha256:bbb222"
        fake.comfyui_version = "0.3.27"
        third = run_motion(seed=11, use_cache=False)
        record3 = json.loads((proj / "runs" / f"{third['id']}.json").read_text(encoding="utf-8"))
        models3 = {m["name"]: m for m in record3["data"]["models"]}
        assert models3["unet"]["version"] == "sha256:bbb222"
        assert record3["data"]["comfyui_version"] == "0.3.27"
        assert record3["data"]["custom_nodes"] == {"ComfyUI-WanFLF": "1.1.0"}


def test_cache_key_changes_when_pack_workflow_or_mapping_changes(tmp_path: Path) -> None:
    """An edited pack at the same plugin id and version misses the result cache."""
    folder = tmp_path / "pack"
    shutil.copytree(BUNDLED_PACKS_DIR / "t2i", folder)
    cuts = [_save_image(tmp_path / f"c{i}.png", (40 * i, 90, 120)) for i in (1, 2)]
    store = RunStore(tmp_path)

    def key() -> str:
        plugin = pl.check_plugin(ComfyUIPlugin(load_pack(folder)))
        job_input = pl.GenerateInput(cut_a=cuts[0], cut_b=cuts[1], prompt="a cat")
        return store.cache_key(plugin, job_input, plugin.settings_schema(), seed=7).key

    base = key()
    pack = load_pack(folder)
    assert ComfyUIPlugin(pack).cache_tag() == f"{pack.workflow_hash}:{pack.mapping_hash}"
    assert key() == base  # unchanged pack: cache hit

    workflow = json.loads((folder / "workflow.json").read_text(encoding="utf-8"))
    workflow["1"]["inputs"]["ckpt_name"] = "alt.safetensors"
    (folder / "workflow.json").write_text(json.dumps(workflow), encoding="utf-8")
    edited_workflow = key()
    assert edited_workflow != base

    mapping = json.loads((folder / "mapping.json").read_text(encoding="utf-8"))
    mapping["description"] += " Edited."
    (folder / "mapping.json").write_text(json.dumps(mapping), encoding="utf-8")
    assert key() not in (base, edited_workflow)


# ------------------------------------------------------------------ cancellation & errors


@pytest.mark.parametrize("running", [True, False], ids=["running", "pending"])
def test_cancel_while_polling_targets_only_its_own_prompt(tmp_path: Path, running: bool) -> None:
    fake = FakeComfyUI(polls_before_done=10_000, start_prompt_immediately=running)
    if not running:
        fake.running_prompt_ids.append("unrelated-running")
    fake.pending_prompt_ids.append("unrelated-pending")
    cancel = threading.Event()

    def cancel_on_history(request: httpx.Request) -> httpx.Response:
        response = fake.handle(request)
        if request.url.path.startswith("/history/"):
            cancel.set()
        return response

    plugin = ComfyUIPlugin(
        _pack_by_id("generate.comfyui-t2i"), transport=httpx.MockTransport(cancel_on_history)
    )
    cut_a = _save_image(tmp_path / "a.png", (10, 20, 30))
    cut_b = _save_image(tmp_path / "b.png", (30, 20, 10))
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(pl.Cancelled):
        plugin.run(
            pl.Job(id="c1", input=pl.GenerateInput(cut_a=cut_a, cut_b=cut_b), output_dir=out, seed=1),
            plugin.settings_schema(),
            pl.Progress(cancel_event=cancel),
        )
    prompt_id = fake.submitted_prompts[0][0]
    assert fake.deleted_from_queue == [prompt_id]
    assert fake.pending_prompt_ids == ["unrelated-pending"]
    assert fake.interrupt_requests == ([prompt_id] if running else [])


@pytest.mark.parametrize(
    ("status", "body"),
    [(503, '{"queue_running": [[0, "p1"]]}'), (200, "not JSON"), (200, '{"queue_running": [[], null]}')],
    ids=["unavailable", "invalid-json", "invalid-entries"],
)
def test_cancel_omits_interrupt_when_running_prompt_cannot_be_confirmed(status: int, body: str) -> None:
    fake = FakeComfyUI()

    def unreadable_queue(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/queue":
            return httpx.Response(status, text=body)
        return fake.handle(request)

    comfy = ComfyUIClient(transport=httpx.MockTransport(unreadable_queue))
    with comfy.open_client() as http:
        comfy.cancel_prompt(http, "p1")

    assert fake.deleted_from_queue == ["p1"]
    assert fake.interrupt_requests == []


def test_cancel_interrupts_in_flight_http_request(tmp_path: Path) -> None:
    fake = FakeComfyUI(start_prompt_immediately=False)
    fake.running_prompt_ids.append("unrelated-running")
    started = threading.Event()
    release = threading.Event()
    cleanup_done = threading.Event()

    def slow_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/prompt":
            started.set()
            release.wait(10)
        response = fake.handle(request)
        if request.method == "GET" and request.url.path == "/queue":
            cleanup_done.set()
        return response

    plugin = ComfyUIPlugin(_pack_by_id("generate.comfyui-t2i"), transport=httpx.MockTransport(slow_handler))
    cut_a = _save_image(tmp_path / "a.png", (10, 20, 30))
    cut_b = _save_image(tmp_path / "b.png", (30, 20, 10))
    out = tmp_path / "inflight"
    out.mkdir()
    cancel = threading.Event()

    def do_cancel() -> None:
        started.wait(5)
        cancel.set()

    threading.Thread(target=do_cancel, daemon=True).start()
    began = time.monotonic()
    try:
        with pytest.raises(pl.Cancelled):
            plugin.run(
                pl.Job(id="c2", input=pl.GenerateInput(cut_a=cut_a, cut_b=cut_b), output_dir=out, seed=1),
                plugin.settings_schema(),
                pl.Progress(cancel_event=cancel),
            )
        assert time.monotonic() - began < 5
    finally:
        release.set()

    assert cleanup_done.wait(5), "in-flight /prompt response should trigger prompt cancellation"
    assert fake.deleted_from_queue == [fake.submitted_prompts[0][0]]
    assert fake.pending_prompt_ids == []
    assert fake.interrupt_requests == []


def test_cancel_right_after_prompt_returns_and_before_wait_targets_running_prompt(tmp_path: Path) -> None:
    cut_a = _save_image(tmp_path / "a.png", (10, 20, 30))
    cut_b = _save_image(tmp_path / "b.png", (30, 20, 10))

    # 1. Cancel set inside POST /prompt just before returning -> _request raises Cancelled
    #    after work() completes and must still cancel the prompt synchronously.
    cancel1 = threading.Event()
    fake1 = FakeComfyUI()

    def cancel_on_prompt(request: httpx.Request) -> httpx.Response:
        resp = fake1.handle(request)
        if request.method == "POST" and request.url.path == "/prompt":
            cancel1.set()
        return resp

    out1 = tmp_path / "cancel_after_prompt"
    out1.mkdir()
    plugin1 = ComfyUIPlugin(
        _pack_by_id("generate.comfyui-t2i"),
        transport=httpx.MockTransport(cancel_on_prompt),
        poll_interval_sec=0,
    )
    with pytest.raises(pl.Cancelled):
        plugin1.run(
            pl.Job(id="c-after", input=pl.GenerateInput(cut_a=cut_a, cut_b=cut_b), output_dir=out1, seed=1),
            plugin1.settings_schema(),
            pl.Progress(cancel_event=cancel1),
        )
    assert len(fake1.submitted_prompts) == 1
    assert fake1.deleted_from_queue == [fake1.submitted_prompts[0][0]]
    assert fake1.interrupt_requests == [fake1.submitted_prompts[0][0]]

    # 2. Cancel raised strictly between queue_prompt returning and wait_for_history starting.
    fake2 = FakeComfyUI()

    class _CancelAfterPromptProgress(pl.Progress):
        def check_cancelled(self) -> None:
            if fake2.submitted_prompts and not self.cancelled:
                # Simulate cancellation arriving right after queue_prompt returned.
                self._cancel.set()
            super().check_cancelled()

    out2 = tmp_path / "cancel_between"
    out2.mkdir()
    plugin2 = ComfyUIPlugin(
        _pack_by_id("generate.comfyui-t2i"),
        transport=fake2.transport(),
        poll_interval_sec=0,
    )
    with pytest.raises(pl.Cancelled):
        plugin2.run(
            pl.Job(id="c-between", input=pl.GenerateInput(cut_a=cut_a, cut_b=cut_b), output_dir=out2, seed=1),
            plugin2.settings_schema(),
            _CancelAfterPromptProgress(),
        )
    assert len(fake2.submitted_prompts) == 1
    assert fake2.deleted_from_queue == [fake2.submitted_prompts[0][0]]
    assert fake2.interrupt_requests == [fake2.submitted_prompts[0][0]]


def test_download_output_enforces_per_file_and_per_job_caps_without_partial_files(tmp_path: Path) -> None:
    cut_a = _save_image(tmp_path / "a.png", (10, 20, 30))
    cut_b = _save_image(tmp_path / "b.png", (30, 20, 10))

    # 1. Per-file cap exceeded via Content-Length header: fails cleanly, no file written.
    fake1 = FakeComfyUI()
    out1 = tmp_path / "cap_file_cl"
    out1.mkdir()
    plugin1 = ComfyUIPlugin(
        _pack_by_id("generate.comfyui-t2i"),
        transport=fake1.transport(),
        poll_interval_sec=0,
        max_output_file_bytes=32,
    )
    res1 = plugin1.run(
        pl.Job(
            id="cap-1", input=pl.GenerateInput(cut_a=cut_a, cut_b=cut_b, count=1), output_dir=out1, seed=1
        ),
        plugin1.settings_schema(),
        pl.Progress(),
    )
    assert not res1.ok and res1.error is not None
    assert "per-file limit" in res1.error
    assert list(out1.iterdir()) == []

    # 2. Per-file cap exceeded on a chunked stream without Content-Length: stops streaming early
    #    and leaves no partial or temporary file on disk.
    chunks_yielded = 0

    class _ChunkedStream(httpx.SyncByteStream):
        def __iter__(self) -> Any:
            nonlocal chunks_yielded
            for _ in range(10):
                chunks_yielded += 1
                yield b"x" * 20

    fake2 = FakeComfyUI()

    def chunked_view_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/view":
            return httpx.Response(200, stream=_ChunkedStream())
        return fake2.handle(request)

    out2 = tmp_path / "cap_file_stream"
    out2.mkdir()
    plugin2 = ComfyUIPlugin(
        _pack_by_id("generate.comfyui-t2i"),
        transport=httpx.MockTransport(chunked_view_handler),
        poll_interval_sec=0,
        max_output_file_bytes=50,
    )
    res2 = plugin2.run(
        pl.Job(
            id="cap-2", input=pl.GenerateInput(cut_a=cut_a, cut_b=cut_b, count=1), output_dir=out2, seed=1
        ),
        plugin2.settings_schema(),
        pl.Progress(),
    )
    assert not res2.ok and res2.error is not None
    assert "per-file limit" in res2.error
    assert chunks_yielded == 3  # 60 bytes > 50 byte cap; did not read all 10 chunks
    assert list(out2.iterdir()) == []

    # 3. Per-job cap exceeded on 2nd candidate: 1st candidate is kept, 2nd fails cleanly with
    #    partial_error and writes no partial file.
    fake3 = FakeComfyUI()
    sample_png = _png_bytes((20, 40, 60))
    one_file_size = len(sample_png)
    out3 = tmp_path / "cap_job"
    out3.mkdir()
    plugin3 = ComfyUIPlugin(
        _pack_by_id("generate.comfyui-t2i"),
        transport=fake3.transport(),
        poll_interval_sec=0,
        max_output_file_bytes=one_file_size * 2,
        max_job_output_bytes=one_file_size + one_file_size // 2,
    )
    res3 = plugin3.run(
        pl.Job(
            id="cap-3", input=pl.GenerateInput(cut_a=cut_a, cut_b=cut_b, count=2), output_dir=out3, seed=1
        ),
        plugin3.settings_schema(),
        pl.Progress(),
    )
    assert res3.ok, res3.error
    assert [p.name for p in res3.outputs] == ["cand_01.png"]
    assert "per-job limit" in str(res3.data.get("partial_error"))
    assert [p.name for p in out3.iterdir()] == ["cand_01.png"]


# ------------------------------------------------------------------ contract v2 inputs


def test_bundled_packs_bind_motion_prompt_and_intent_with_capabilities(tmp_path: Path) -> None:
    cut_a = _save_image(tmp_path / "start.png", (200, 40, 40))
    cut_b = _save_image(tmp_path / "end.png", (40, 40, 200))

    flf_plugin = ComfyUIPlugin(
        _pack_by_id("motion.comfyui-flf2v"), transport=FakeComfyUI().transport(), poll_interval_sec=0
    )
    assert "intent" in flf_plugin.capabilities
    assert "route_large_motion" in flf_plugin.capabilities  # suggested for large-motion gaps
    assert "intent" in ComfyUIPlugin(_pack_by_id("generate.comfyui-i2i")).capabilities
    assert "intent" in ComfyUIPlugin(_pack_by_id("generate.comfyui-t2i")).capabilities

    # 1. Explicit MotionInput.prompt / negative_prompt override the settings defaults.
    fake = FakeComfyUI()
    flf = ComfyUIPlugin(_pack_by_id("motion.comfyui-flf2v"), transport=fake.transport(), poll_interval_sec=0)
    out1 = tmp_path / "flf_prompt"
    out1.mkdir()
    res1 = flf.run(
        pl.Job(
            id="flf-v2-1",
            input=pl.MotionInput(
                cut_a=cut_a,
                cut_b=cut_b,
                duration_frames=17,
                fps=16,
                prompt="fast dolly zoom into character eyes",
                negative_prompt="motion blur, jitter",
            ),
            output_dir=out1,
            seed=1,
        ),
        flf.settings_schema(),
        pl.Progress(),
    )
    assert res1.ok, res1.error
    wf1 = fake.submitted_prompts[-1][1]
    assert wf1["9"]["inputs"]["text"] == "fast dolly zoom into character eyes"
    assert wf1["10"]["inputs"]["text"] == "motion blur, jitter"

    # 2. Empty MotionInput.prompt falls back to Intent.as_text(); empty negative_prompt keeps setting.
    intent = pl.Intent(
        description="Hero leaps across the alley",
        camera="low-angle tracking shot",
        avoid=("flicker",),
    )
    out2 = tmp_path / "flf_intent"
    out2.mkdir()
    res2 = flf.run(
        pl.Job(
            id="flf-v2-2",
            input=pl.MotionInput(
                cut_a=cut_a,
                cut_b=cut_b,
                duration_frames=17,
                fps=16,
                intent=intent,
            ),
            output_dir=out2,
            seed=2,
        ),
        flf.settings_schema(),
        pl.Progress(),
    )
    assert res2.ok, res2.error
    wf2 = fake.submitted_prompts[-1][1]
    assert wf2["9"]["inputs"]["text"] == intent.as_text()
    assert wf2["10"]["inputs"]["text"] == flf.settings_schema().model_dump()["negative_prompt"]

    # 3. Generate pack (t2i) falls back to intent.as_text() when prompt is empty.
    t2i = ComfyUIPlugin(_pack_by_id("generate.comfyui-t2i"), transport=fake.transport(), poll_interval_sec=0)
    out3 = tmp_path / "t2i_intent"
    out3.mkdir()
    res3 = t2i.run(
        pl.Job(
            id="t2i-v2-1",
            input=pl.GenerateInput(cut_a=cut_a, cut_b=cut_b, intent=intent, count=1),
            output_dir=out3,
            seed=3,
        ),
        t2i.settings_schema(),
        pl.Progress(),
    )
    assert res3.ok, res3.error
    assert fake.submitted_prompts[-1][1]["3"]["inputs"]["text"] == intent.as_text()


def test_contract_v2_input_sources_bind_into_generate_and_motion_packs(tmp_path: Path) -> None:
    cut_a = _save_image(tmp_path / "cut_a.png", (200, 10, 10))
    cut_b = _save_image(tmp_path / "cut_b.png", (10, 10, 200))
    ref1 = _save_image(tmp_path / "ref1.png", (10, 200, 10))
    ref2 = _save_image(tmp_path / "ref2.png", (200, 200, 10))
    sketch = _save_image(tmp_path / "sketch.png", (120, 120, 120))
    nb_before = _save_image(tmp_path / "nb_before.png", (50, 50, 50))
    nb_after = _save_image(tmp_path / "nb_after.png", (180, 180, 180))

    intent = pl.Intent(
        description="Midpoint impact pose",
        steps=(pl.IntentStep(at=0.5, text="sword clash"),),
        camera="dutch angle",
        keep=("red scarf",),
        avoid=("extra limbs",),
    )
    timing = pl.KeyTiming(time_sec=1.5, prev_time_sec=1.0, next_time_sec=3.0)

    # Custom generate pack binding every contract v2 source.
    gen_pack_dir = tmp_path / "packs" / "v2_gen"
    gen_pack_dir.mkdir(parents=True)
    (gen_pack_dir / "workflow.json").write_text(
        json.dumps(
            {
                "1": {
                    "class_type": "V2Node",
                    "inputs": {
                        "intent_text": "",
                        "time_sec": 0.0,
                        "prev_time_sec": 0.0,
                        "next_time_sec": 0.0,
                        "fraction": 0.5,
                        "references": [],
                        "reference_first": "",
                        "sketch": "",
                        "neighbor_before": "",
                        "neighbor_after": "",
                    },
                },
                "2": {"class_type": "SaveImage", "inputs": {"images": ["1", 0]}},
            }
        ),
        encoding="utf-8",
    )
    (gen_pack_dir / "mapping.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "generate.comfyui-v2-test",
                "version": "0.1.0",
                "role": "generate",
                "name": "V2 Generate Pack",
                "description": "Tests all contract v2 input bindings.",
                "capabilities": ["intent", "key_timing", "references"],
                "inputs": {
                    "intent": {
                        "source": "intent",
                        "required": False,
                        "targets": [{"node": "1", "input": "intent_text"}],
                    },
                    "time_sec": {
                        "source": "timing_time_sec",
                        "required": False,
                        "targets": [{"node": "1", "input": "time_sec"}],
                    },
                    "prev_time_sec": {
                        "source": "timing_prev_time_sec",
                        "required": False,
                        "targets": [{"node": "1", "input": "prev_time_sec"}],
                    },
                    "next_time_sec": {
                        "source": "timing_next_time_sec",
                        "required": False,
                        "targets": [{"node": "1", "input": "next_time_sec"}],
                    },
                    "fraction": {
                        "source": "timing_fraction",
                        "required": False,
                        "targets": [{"node": "1", "input": "fraction"}],
                    },
                    "references": {
                        "source": "references",
                        "required": False,
                        "targets": [{"node": "1", "input": "references"}],
                    },
                    "reference_first": {
                        "source": "reference_first",
                        "required": False,
                        "targets": [{"node": "1", "input": "reference_first"}],
                    },
                    "sketch": {
                        "source": "sketch",
                        "required": False,
                        "targets": [{"node": "1", "input": "sketch"}],
                    },
                    "neighbor_before": {
                        "source": "neighbor_before",
                        "required": False,
                        "targets": [{"node": "1", "input": "neighbor_before"}],
                    },
                    "neighbor_after": {
                        "source": "neighbor_after",
                        "required": False,
                        "targets": [{"node": "1", "input": "neighbor_after"}],
                    },
                },
                "outputs": {"nodes": ["2"], "media_keys": ["images"]},
            }
        ),
        encoding="utf-8",
    )

    fake = FakeComfyUI()
    gen_plugin = ComfyUIPlugin(load_pack(gen_pack_dir), transport=fake.transport(), poll_interval_sec=0)
    assert {"intent", "key_timing", "references"} <= gen_plugin.capabilities
    out_gen = tmp_path / "out_v2_gen"
    out_gen.mkdir()
    res_gen = gen_plugin.run(
        pl.Job(
            id="v2-gen",
            input=pl.GenerateInput(
                cut_a=cut_a,
                cut_b=cut_b,
                intent=intent,
                timing=timing,
                references=(ref1, ref2),
                sketch=sketch,
                neighbor_before=nb_before,
                neighbor_after=nb_after,
            ),
            output_dir=out_gen,
            seed=1,
        ),
        gen_plugin.settings_schema(),
        pl.Progress(),
    )
    assert res_gen.ok, res_gen.error
    node1 = fake.submitted_prompts[-1][1]["1"]["inputs"]
    assert node1["intent_text"] == intent.as_text()
    assert node1["time_sec"] == 1.5
    assert node1["prev_time_sec"] == 1.0
    assert node1["next_time_sec"] == 3.0
    assert node1["fraction"] == pytest.approx(0.25)
    assert isinstance(node1["references"], list) and len(node1["references"]) == 2
    assert node1["references"][0] != node1["references"][1]
    assert node1["reference_first"] == node1["references"][0]
    assert node1["sketch"].startswith("komadirector/")
    assert node1["neighbor_before"].startswith("komadirector/")
    assert node1["neighbor_after"].startswith("komadirector/")

    # Custom motion pack binding contract v2 sources on MotionInput.
    mot_pack_dir = tmp_path / "packs" / "v2_motion"
    mot_pack_dir.mkdir(parents=True)
    (mot_pack_dir / "workflow.json").write_text(
        json.dumps(
            {
                "1": {
                    "class_type": "V2MotionNode",
                    "inputs": {
                        "prompt": "",
                        "negative_prompt": "",
                        "intent_text": "",
                        "fraction": 0.0,
                        "references": [],
                        "neighbor_before": "",
                        "neighbor_after": "",
                    },
                },
                "2": {"class_type": "SaveVideo", "inputs": {"video": ["1", 0]}},
            }
        ),
        encoding="utf-8",
    )
    (mot_pack_dir / "mapping.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "motion.comfyui-v2-test",
                "version": "0.1.0",
                "role": "motion",
                "name": "V2 Motion Pack",
                "description": "Tests contract v2 motion input bindings.",
                "capabilities": ["intent", "key_timing", "references", "video_out"],
                "inputs": {
                    "prompt": {
                        "source": "prompt",
                        "required": False,
                        "targets": [{"node": "1", "input": "prompt"}],
                    },
                    "negative_prompt": {
                        "source": "negative_prompt",
                        "required": False,
                        "targets": [{"node": "1", "input": "negative_prompt"}],
                    },
                    "intent": {
                        "source": "intent",
                        "required": False,
                        "targets": [{"node": "1", "input": "intent_text"}],
                    },
                    "fraction": {
                        "source": "timing_fraction",
                        "required": False,
                        "targets": [{"node": "1", "input": "fraction"}],
                    },
                    "references": {
                        "source": "references",
                        "required": False,
                        "targets": [{"node": "1", "input": "references"}],
                    },
                    "neighbor_before": {
                        "source": "neighbor_before",
                        "required": False,
                        "targets": [{"node": "1", "input": "neighbor_before"}],
                    },
                    "neighbor_after": {
                        "source": "neighbor_after",
                        "required": False,
                        "targets": [{"node": "1", "input": "neighbor_after"}],
                    },
                },
                "outputs": {"nodes": ["2"], "media_keys": ["videos"]},
            }
        ),
        encoding="utf-8",
    )

    mot_plugin = ComfyUIPlugin(load_pack(mot_pack_dir), transport=fake.transport(), poll_interval_sec=0)
    out_mot = tmp_path / "out_v2_mot"
    out_mot.mkdir()
    res_mot = mot_plugin.run(
        pl.Job(
            id="v2-mot",
            input=pl.MotionInput(
                cut_a=cut_a,
                cut_b=cut_b,
                prompt="smooth arc",
                negative_prompt="stutter",
                intent=intent,
                timing=timing,
                references=(ref1,),
                neighbor_before=nb_before,
                neighbor_after=nb_after,
            ),
            output_dir=out_mot,
            seed=2,
        ),
        mot_plugin.settings_schema(),
        pl.Progress(),
    )
    assert res_mot.ok, res_mot.error
    mnode = fake.submitted_prompts[-1][1]["1"]["inputs"]
    assert mnode["prompt"] == "smooth arc"
    assert mnode["negative_prompt"] == "stutter"
    assert mnode["intent_text"] == intent.as_text()
    assert mnode["fraction"] == pytest.approx(0.25)
    assert len(mnode["references"]) == 1
    assert mnode["neighbor_before"].startswith("komadirector/")
    assert mnode["neighbor_after"].startswith("komadirector/")


def test_errors_partial_batch_and_token_redaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(COMFYUI_TOKEN_ENV, "secret-comfy-token")
    cut_a = _save_image(tmp_path / "a.png", (10, 20, 30))
    cut_b = _save_image(tmp_path / "b.png", (30, 20, 10))

    # 1. Node validation error on /prompt + token redaction.
    def reject_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == "Bearer secret-comfy-token"
        if request.url.path == "/object_info":
            return httpx.Response(200, json=_default_object_info())
        if request.url.path == "/prompt":
            return httpx.Response(
                400,
                json={
                    "error": {"message": "Prompt outputs failed validation for secret-comfy-token"},
                    "node_errors": {
                        "1": {
                            "class_type": "CheckpointLoaderSimple",
                            "errors": [{"message": "Value not in list: missing.safetensors"}],
                        }
                    },
                },
            )
        return httpx.Response(404)

    out1 = tmp_path / "err1"
    out1.mkdir()
    plugin1 = ComfyUIPlugin(
        _pack_by_id("generate.comfyui-t2i"), transport=httpx.MockTransport(reject_handler)
    )
    res1 = plugin1.run(
        pl.Job(id="e1", input=pl.GenerateInput(cut_a=cut_a, cut_b=cut_b), output_dir=out1, seed=1),
        plugin1.settings_schema(),
        pl.Progress(),
    )
    assert not res1.ok and res1.error is not None
    assert "missing.safetensors" in res1.error
    assert "secret-comfy-token" not in res1.error and "[REDACTED]" in res1.error

    # 2. Execution error on 2nd candidate preserves 1st candidate with partial_error.
    calls = 0

    def partial_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        if request.url.path == "/object_info":
            return httpx.Response(200, json=_default_object_info())
        if request.url.path == "/prompt":
            calls += 1
            return httpx.Response(200, json={"prompt_id": f"p{calls}", "node_errors": {}})
        if request.url.path == "/history/p1":
            return httpx.Response(
                200,
                json={
                    "p1": {
                        "status": {"status_str": "success", "completed": True, "messages": []},
                        "outputs": {
                            "8": {"images": [{"filename": "ok.png", "subfolder": "", "type": "output"}]}
                        },
                    }
                },
            )
        if request.url.path == "/history/p2":
            return httpx.Response(
                200,
                json={
                    "p2": {
                        "status": {
                            "status_str": "error",
                            "completed": False,
                            "messages": [
                                [
                                    "execution_error",
                                    {"node_type": "KSampler", "exception_message": "CUDA out of memory"},
                                ]
                            ],
                        },
                        "outputs": {},
                    }
                },
            )
        if request.url.path == "/view":
            return httpx.Response(200, content=_png_bytes((5, 5, 5)))
        return httpx.Response(404)

    out2 = tmp_path / "err2"
    out2.mkdir()
    plugin2 = ComfyUIPlugin(
        _pack_by_id("generate.comfyui-t2i"),
        transport=httpx.MockTransport(partial_handler),
        poll_interval_sec=0,
    )
    res2 = plugin2.run(
        pl.Job(id="e2", input=pl.GenerateInput(cut_a=cut_a, cut_b=cut_b, count=2), output_dir=out2, seed=1),
        plugin2.settings_schema(),
        pl.Progress(),
    )
    assert res2.ok, res2.error
    assert [p.name for p in res2.outputs] == ["cand_01.png"]
    assert "CUDA out of memory" in str(res2.data.get("partial_error"))


# ------------------------------------------------------------------ remote & process runners


def test_remote_runner_runs_i2i_and_flf2v_against_remote_comfyui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Done-when the same ComfyUI plugin runs against a remote ComfyUI via the remote runner."""
    fake = FakeComfyUI(polls_before_done=1)
    monkeypatch.setenv("COMFY_REMOTE_TOKEN", "remote-secret")
    cut_a = _save_image(tmp_path / "a.png", (220, 20, 20))
    cut_b = _save_image(tmp_path / "b.png", (20, 20, 220))

    with _FakeComfyHTTPServer(fake) as comfy:
        i2i_remote_plugin = ComfyUIPlugin(
            _pack_by_id("generate.comfyui-i2i"), base_url=comfy.url, poll_interval_sec=0.01
        )
        flf_remote_plugin = ComfyUIPlugin(
            _pack_by_id("motion.comfyui-flf2v"), base_url=comfy.url, poll_interval_sec=0.01
        )
        with (
            _LiveUvicornServer(
                create_plugin_server(i2i_remote_plugin, token_env="COMFY_REMOTE_TOKEN")
            ) as srv_i2i,
            _LiveUvicornServer(
                create_plugin_server(flf_remote_plugin, token_env="COMFY_REMOTE_TOKEN")
            ) as srv_flf,
        ):
            manifests = tmp_path / "manifests"
            manifests.mkdir()
            m_i2i = manifests / "comfy_i2i.plugin.json"
            m_i2i.write_text(
                json.dumps(
                    {
                        "id": "generate.comfyui-i2i",
                        "runner": "remote",
                        "url": srv_i2i.url,
                        "tokenEnv": "COMFY_REMOTE_TOKEN",
                        "pollSec": 0.02,
                    }
                ),
                encoding="utf-8",
            )
            m_flf = manifests / "comfy_flf2v.plugin.json"
            m_flf.write_text(
                json.dumps(
                    {
                        "id": "motion.comfyui-flf2v",
                        "runner": "remote",
                        "url": srv_flf.url,
                        "tokenEnv": "COMFY_REMOTE_TOKEN",
                        "pollSec": 0.02,
                    }
                ),
                encoding="utf-8",
            )

            proxy_i2i = load_manifest(m_i2i)
            proxy_flf = load_manifest(m_flf)
            assert isinstance(proxy_i2i, RemotePlugin) and isinstance(proxy_flf, RemotePlugin)
            try:
                assert proxy_i2i.health().status is pl.HealthStatus.OK
                assert proxy_flf.health().status is pl.HealthStatus.OK

                registry = pl.PluginRegistry()
                registry.load_builtin([lambda: [proxy_i2i, proxy_flf]])
                queue = JobQueue(registry, limits={"gpu": 1, "remote": 2})

                # Run i2i over remote runner with settings from the generated schema.
                info_i2i = queue.wait(
                    queue.submit(
                        "generate.comfyui-i2i",
                        pl.GenerateInput(cut_a=cut_a, cut_b=cut_b, prompt="remote key frame", count=1),
                        output_root=tmp_path / "runs",
                        settings={"denoise": 0.55, "reference_b_weight": 0.4},
                        seed=12,
                    ).id,
                    30,
                )
                assert info_i2i.state is JobState.SUCCEEDED, info_i2i.error
                assert [p.name for p in info_i2i.outputs] == ["cand_01.png"]
                assert info_i2i.outputs[0].is_file()
                assert str(info_i2i.data["workflow_hash"]).startswith("sha256:")

                # Run start/end frame i2v over remote runner.
                info_flf = queue.wait(
                    queue.submit(
                        "motion.comfyui-flf2v",
                        pl.MotionInput(cut_a=cut_a, cut_b=cut_b, duration_frames=17, fps=16),
                        output_root=tmp_path / "runs",
                        settings={"prompt": "remote pan", "steps": 10},
                        seed=34,
                    ).id,
                    30,
                )
                assert info_flf.state is JobState.SUCCEEDED, info_flf.error
                assert [p.name for p in info_flf.outputs] == ["clip_01.mp4"]
                assert info_flf.outputs[0].read_bytes().startswith(b"\x00\x00\x00\x18ftypmp42")

                # Missing custom node is also surfaced through the remote runner health check.
                del fake.object_info["WanFirstLastFrameToVideo"]
                unhealthy = proxy_flf.health()
                assert unhealthy.status is pl.HealthStatus.UNAVAILABLE
                assert "WanFirstLastFrameToVideo" in unhealthy.message
            finally:
                proxy_i2i.close()
                proxy_flf.close()


def test_process_runner_hosts_comfyui_plugin(tmp_path: Path) -> None:
    """ComfyUI plugin can also run inside KomaDirector's separate ProcessPlugin runner."""
    fake = FakeComfyUI(polls_before_done=1)
    cut_a = _save_image(tmp_path / "a.png", (180, 30, 30))
    cut_b = _save_image(tmp_path / "b.png", (30, 30, 180))

    with _FakeComfyHTTPServer(fake) as comfy:
        folder = tmp_path / "proc_manifests"
        folder.mkdir()
        manifest = folder / "comfy_i2i.plugin.json"
        manifest.write_text(
            json.dumps(
                {
                    "id": "generate.comfyui-i2i",
                    "runner": "process",
                    "target": "komadirector_comfyui:plugins",
                    "env": {COMFYUI_URL_ENV: comfy.url},
                }
            ),
            encoding="utf-8",
        )
        proxy = load_manifest(manifest)
        assert isinstance(proxy, ProcessPlugin)
        try:
            assert proxy.health().status is pl.HealthStatus.OK
            registry = pl.PluginRegistry()
            registry.load_builtin([lambda: [proxy]])
            queue = JobQueue(registry, limits={"gpu": 1})
            info = queue.wait(
                queue.submit(
                    "generate.comfyui-i2i",
                    pl.GenerateInput(cut_a=cut_a, cut_b=cut_b, prompt="process runner key"),
                    output_root=tmp_path / "runs",
                    settings={"denoise": 0.5},
                    seed=5,
                ).id,
                30,
            )
            assert info.state is JobState.SUCCEEDED, info.error
            assert [p.name for p in info.outputs] == ["cand_01.png"]
        finally:
            proxy.close()


# ------------------------------------------------------------------ live ComfyUI tests (skipped offline)


@pytest.mark.live_ai
def test_live_comfyui_health_i2i_and_flf2v(tmp_path: Path) -> None:
    url = os.environ.get(COMFYUI_URL_ENV, "").strip()
    if os.environ.get("KOMADIRECTOR_LIVE_AI") != "1" or not url:
        pytest.skip(f"set KOMADIRECTOR_LIVE_AI=1 and {COMFYUI_URL_ENV} to run live ComfyUI tests")

    cut_a = _save_image(tmp_path / "cut_a.png", (200, 60, 60), size=(512, 512))
    cut_b = _save_image(tmp_path / "cut_b.png", (60, 60, 200), size=(512, 512))

    i2i = ComfyUIPlugin(load_pack(BUNDLED_PACKS_DIR / "i2i"), base_url=url)
    i2i_health = i2i.health()
    if i2i_health.status is pl.HealthStatus.OK:
        out_i2i = tmp_path / "live_i2i"
        out_i2i.mkdir()
        res_i2i = i2i.run(
            pl.Job(
                id="live-i2i",
                input=pl.GenerateInput(cut_a=cut_a, cut_b=cut_b, prompt="clean transition frame", count=1),
                output_dir=out_i2i,
                seed=42,
            ),
            i2i.settings_schema(),
            pl.Progress(),
        )
        assert res_i2i.ok, res_i2i.error
        assert len(res_i2i.outputs) >= 1 and res_i2i.outputs[0].is_file()

    flf = ComfyUIPlugin(load_pack(BUNDLED_PACKS_DIR / "flf2v"), base_url=url)
    flf_health = flf.health()
    if flf_health.status is pl.HealthStatus.OK:
        out_flf = tmp_path / "live_flf"
        out_flf.mkdir()
        res_flf = flf.run(
            pl.Job(
                id="live-flf",
                input=pl.MotionInput(cut_a=cut_a, cut_b=cut_b, duration_frames=17, fps=16),
                output_dir=out_flf,
                seed=42,
            ),
            flf.settings_schema(),
            pl.Progress(),
        )
        assert res_flf.ok, res_flf.error
        assert len(res_flf.outputs) >= 1 and res_flf.outputs[0].is_file()
