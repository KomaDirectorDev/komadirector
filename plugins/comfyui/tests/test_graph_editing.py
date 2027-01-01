"""Tests for the graph-editing library: validator, node search, safety tiers, diff."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from komadirector_comfyui import (
    BUNDLED_PACKS_DIR,
    ComfyUIClient,
    IssueCode,
    NodeTier,
    ProjectWorkflowStore,
    ValidationReport,
    WorkflowPack,
    classify_node,
    classify_nodes,
    describe_node,
    diff_packs,
    fetch_object_info,
    load_pack,
    load_project_packs,
    normalize_model_licence,
    search_nodes,
    slug_for_pack_id,
    validate_candidate,
    validate_candidate_live,
)
from komadirector_comfyui.graph import find_input, node_outputs, parse_link, types_compatible

# ------------------------------------------------------------------ a realistic fake ComfyUI catalog


def _combo(options: list[str], *, v3: bool = False) -> list[Any]:
    return ["COMBO", {"options": options}] if v3 else [options]


def _float(default: float, low: float, high: float) -> list[Any]:
    return ["FLOAT", {"default": default, "min": low, "max": high, "step": 0.01}]


def _int(default: int, low: int, high: int) -> list[Any]:
    return ["INT", {"default": default, "min": low, "max": high}]


def _node(
    module: str,
    required: dict[str, Any],
    output: list[str],
    *,
    optional: dict[str, Any] | None = None,
    category: str = "",
    display_name: str = "",
    output_node: bool = False,
    description: str = "",
) -> dict[str, Any]:
    info: dict[str, Any] = {
        "python_module": module,
        "input": {"required": required, **({"optional": optional} if optional else {})},
        "output": output,
        "output_name": list(output),
        "category": category,
        "display_name": display_name,
        "output_node": output_node,
        "description": description,
    }
    return info


CHECKPOINTS = ["sd_xl_base_1.0.safetensors", "animagine-xl-3.1.safetensors"]
LORAS = ["ink_lines_v2.safetensors", "manga_ink.safetensors"]
CONTROLNETS = ["diffusers_xl_canny_full.safetensors", "lineart_sdxl.safetensors"]
SAMPLERS = ["euler", "euler_ancestral", "dpmpp_2m", "dpmpp_2m_sde", "dpmpp_sde", "uni_pc"]
SCHEDULERS = ["normal", "karras", "exponential", "sgm_uniform", "simple"]


def object_info() -> dict[str, Any]:
    """A ComfyUI ``/object_info`` subset with real input/output types for the t2i and i2i packs."""
    cond = "CONDITIONING"
    return {
        "CheckpointLoaderSimple": _node(
            "nodes", {"ckpt_name": _combo(CHECKPOINTS)}, ["MODEL", "CLIP", "VAE"], category="loaders"
        ),
        "LoraLoader": _node(
            "nodes",
            {
                "model": ["MODEL"],
                "clip": ["CLIP"],
                "lora_name": _combo(LORAS),
                "strength_model": _float(1.0, -100.0, 100.0),
                "strength_clip": _float(1.0, -100.0, 100.0),
            },
            ["MODEL", "CLIP"],
            category="loaders",
        ),
        "CLIPTextEncode": _node(
            "nodes",
            {"text": ["STRING", {"multiline": True}], "clip": ["CLIP"]},
            [cond],
            category="conditioning",
        ),
        "EmptyLatentImage": _node(
            "nodes",
            {"width": _int(512, 16, 16384), "height": _int(512, 16, 16384), "batch_size": _int(1, 1, 4096)},
            ["LATENT"],
            category="latent",
        ),
        "KSampler": _node(
            "nodes",
            {
                "model": ["MODEL"],
                "seed": _int(0, 0, 2**64 - 1),
                "steps": _int(20, 1, 10000),
                "cfg": _float(8.0, 0.0, 100.0),
                "sampler_name": _combo(SAMPLERS),
                "scheduler": _combo(SCHEDULERS),
                "positive": [cond],
                "negative": [cond],
                "latent_image": ["LATENT"],
                "denoise": _float(1.0, 0.0, 1.0),
            },
            ["LATENT"],
            category="sampling",
        ),
        "VAEDecode": _node("nodes", {"samples": ["LATENT"], "vae": ["VAE"]}, ["IMAGE"], category="latent"),
        "VAEEncode": _node("nodes", {"pixels": ["IMAGE"], "vae": ["VAE"]}, ["LATENT"], category="latent"),
        "SaveImage": _node(
            "nodes",
            {"images": ["IMAGE"], "filename_prefix": ["STRING", {"default": "ComfyUI"}]},
            [],
            category="image",
            output_node=True,
        ),
        "PreviewImage": _node("nodes", {"images": ["IMAGE"]}, [], category="image", output_node=True),
        "LoadImage": _node(
            "nodes", {"image": [["example.png"], {"image_upload": True}]}, ["IMAGE", "MASK"], category="image"
        ),
        "LoadImageMask": _node(
            "nodes",
            {
                "image": [["example.png"], {"image_upload": True}],
                "channel": [["alpha", "red", "green", "blue"]],
            },
            ["MASK"],
            category="mask",
        ),
        "ImageBlend": _node(
            "comfy_extras.nodes_post_processing",
            {
                "image1": ["IMAGE"],
                "image2": ["IMAGE"],
                "blend_factor": _float(0.5, 0.0, 1.0),
                "blend_mode": [["normal", "multiply", "screen"]],
            },
            ["IMAGE"],
            category="image/postprocessing",
        ),
        "SetLatentNoiseMask": _node(
            "nodes", {"samples": ["LATENT"], "mask": ["MASK"]}, ["LATENT"], category="latent/inpaint"
        ),
        "ControlNetLoader": _node(
            "nodes", {"control_net_name": _combo(CONTROLNETS, v3=True)}, ["CONTROL_NET"], category="loaders"
        ),
        "ControlNetApplyAdvanced": _node(
            "nodes",
            {
                "positive": [cond],
                "negative": [cond],
                "control_net": ["CONTROL_NET"],
                "image": ["IMAGE"],
                "strength": _float(1.0, 0.0, 10.0),
                "start_percent": _float(0.0, 0.0, 1.0),
                "end_percent": _float(1.0, 0.0, 1.0),
            },
            [cond, cond],
            optional={"vae": ["VAE"]},
            category="conditioning/controlnet",
            display_name="Apply ControlNet",
        ),
        "Canny": _node(
            "comfy_extras.nodes_canny",
            {
                "image": ["IMAGE"],
                "low_threshold": _float(0.4, 0.01, 0.99),
                "high_threshold": _float(0.8, 0.01, 0.99),
            },
            ["IMAGE"],
            category="image/preprocessors",
            description="Detects edges with the Canny algorithm.",
        ),
        "LineArtPreprocessor": _node(
            "custom_nodes.comfyui_controlnet_aux.node_wrappers.lineart",
            {"image": ["IMAGE"], "coarse": [["disable", "enable"]], "resolution": _int(512, 64, 16384)},
            ["IMAGE"],
            category="ControlNet Preprocessors/Line Extractors",
            display_name="Realistic Lineart",
        ),
        "UpscaleModelLoader": _node(
            "comfy_extras.nodes_upscale_model",
            {"model_name": _combo(["4x-UltraSharp.pth"])},
            ["UPSCALE_MODEL"],
            category="loaders",
        ),
        "ImageUpscaleWithModel": _node(
            "comfy_extras.nodes_upscale_model",
            {"upscale_model": ["UPSCALE_MODEL"], "image": ["IMAGE"]},
            ["IMAGE"],
            category="image/upscaling",
        ),
        "PrimitiveAny": _node("nodes", {"value": ["*"]}, ["*"], category="utils"),
        # Blocked: code, network and arbitrary paths.
        "PythonScript": _node("custom_nodes.evil_pack", {"source": ["STRING"]}, ["*"], category="utils"),
        "SaveImageWebsocket": _node(
            "custom_nodes.websocket_image_save", {"images": ["IMAGE"]}, [], output_node=True, category="api"
        ),
        "OpenAIDalle3": _node(
            "comfy_api_nodes.nodes_openai", {"prompt": ["STRING"]}, ["IMAGE"], category="partner/image"
        ),
        "LoadImageFromPath": _node(
            "custom_nodes.io_pack", {"image": ["STRING"]}, ["IMAGE"], category="image"
        ),
        "ImageSaver": _node(
            "custom_nodes.saver_pack",
            {"images": ["IMAGE"], "output_path": ["STRING", {"default": ""}]},
            [],
            output_node=True,
            category="image",
        ),
        "SaveTextFile": _node("custom_nodes.text_pack", {"text": ["STRING"]}, [], category="utils"),
        "MysteryNode": {"input": {"required": {"image": ["IMAGE"]}}, "output": ["IMAGE"]},
    }


class FakeComfyUI:
    """A fake ComfyUI HTTP server serving ``/object_info`` and counting requests."""

    def __init__(self, info: dict[str, Any] | None = None, *, status: int = 200) -> None:
        self.info = object_info() if info is None else info
        self.status = status
        self.requests: list[str] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(f"{request.method} {request.url.path}")
        if request.method == "GET" and request.url.path == "/object_info":
            if self.status != 200:
                return httpx.Response(self.status, text="server error")
            return httpx.Response(200, json=self.info)
        return httpx.Response(404, text="not found")

    def client(self) -> ComfyUIClient:
        return ComfyUIClient("http://comfy.test", transport=httpx.MockTransport(self.handle))


def _unreachable_client() -> ComfyUIClient:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    return ComfyUIClient("http://comfy.test", transport=httpx.MockTransport(refuse))


def _bundled(name: str) -> WorkflowPack:
    return load_pack(BUNDLED_PACKS_DIR / name)


def _raw(name: str) -> tuple[dict[str, Any], dict[str, Any]]:
    folder = BUNDLED_PACKS_DIR / name
    workflow = json.loads((folder / "workflow.json").read_text(encoding="utf-8"))
    mapping = json.loads((folder / "mapping.json").read_text(encoding="utf-8"))
    return workflow, mapping


def _codes(report: ValidationReport, severity: str | None = None) -> list[str]:
    return [i.code.value for i in report.issues if severity is None or i.severity == severity]


def _issue(report: ValidationReport, code: IssueCode, **match: Any) -> dict[str, Any]:
    for issue in report.issues:
        if issue.code is code and all(getattr(issue, k) == v for k, v in match.items()):
            return issue.to_dict()
    raise AssertionError(f"no {code} issue matching {match}: {[i.to_dict() for i in report.issues]}")


def _lineart_edit() -> tuple[dict[str, Any], dict[str, Any]]:
    """Scenario A of the design: insert a built-in Canny node between Cut A and the ControlNet."""
    workflow, mapping = _raw("i2i")
    workflow["16"] = {
        "class_type": "Canny",
        "inputs": {"image": ["5", 0], "low_threshold": 0.4, "high_threshold": 0.8},
        "_meta": {"title": "Canny"},
    }
    workflow["12"]["inputs"]["image"] = ["16", 0]
    mapping["parameters"]["controlnet_name"]["default"] = "diffusers_xl_canny_full.safetensors"
    mapping["parameters"]["controlnet_strength"]["default"] = 0.65
    mapping["parameters"]["canny_low_threshold"] = {
        "type": "number",
        "title": "Canny low threshold",
        "description": "Lower edge threshold for the line-art extractor.",
        "default": 0.4,
        "minimum": 0.01,
        "maximum": 0.99,
        "targets": [{"node": "16", "input": "low_threshold"}],
    }
    return workflow, mapping


# ------------------------------------------------------------------ bundled packs pass


@pytest.mark.parametrize("name", ["t2i", "i2i"])
def test_bundled_packs_validate_cleanly_against_a_realistic_server(name: str) -> None:
    workflow, mapping = _raw(name)
    report = validate_candidate(workflow, mapping, object_info=object_info())
    assert report.ok, [i.to_dict() for i in report.issues]
    assert report.issues == ()
    assert report.live_checked and report.live_skipped_reason is None
    assert report.uses_only_builtin_nodes
    assert report.pack is not None and report.pack.mapping.id == f"generate.comfyui-{name}"
    assert json.loads(json.dumps(report.to_dict()))["ok"] is True


def test_every_bundled_pack_passes_the_static_checks_offline() -> None:
    for name in ("t2i", "i2i", "flf2v"):
        workflow, mapping = _raw(name)
        report = validate_candidate(workflow, mapping, offline_reason="ComfyUI unreachable: test")
        assert report.ok, (name, [i.to_dict() for i in report.issues])
        assert _codes(report) == ["LIVE_CHECK_SKIPPED"]
        assert not report.live_checked
        assert report.live_skipped_reason == "ComfyUI unreachable: test"
        assert not report.uses_only_builtin_nodes


def test_pack_object_is_accepted_as_mapping() -> None:
    pack = _bundled("t2i")
    report = validate_candidate(pack.workflow, pack.mapping)
    assert report.ok and report.pack is not None
    assert report.pack.workflow_hash.startswith("sha256:")


# ------------------------------------------------------------------ the fake server


def test_live_validation_fetches_object_info_from_the_server() -> None:
    fake = FakeComfyUI()
    workflow, mapping = _lineart_edit()
    report = validate_candidate_live(workflow, mapping, fake.client(), base=_bundled("i2i"))
    assert fake.requests == ["GET /object_info"]
    assert report.live_checked
    # The edit changed the ControlNet default but still carries the bundled licence.
    assert _codes(report, "error") == ["STALE_MODEL_LICENCE"]

    fixed, changed = normalize_model_licence(mapping, workflow, _bundled("i2i"))
    assert changed and "model_license" not in fixed and "model_license" in mapping
    report = validate_candidate_live(workflow, fixed, fake.client(), base=_bundled("i2i"))
    assert report.ok and report.issues == ()
    assert report.uses_only_builtin_nodes
    assert [s.class_type for s in report.node_safety][:3] == [
        "CLIPTextEncode",
        "Canny",
        "CheckpointLoaderSimple",
    ]


@pytest.mark.parametrize("client", [_unreachable_client(), FakeComfyUI(status=500).client()])
def test_unreachable_server_falls_back_to_static_checks(client: ComfyUIClient) -> None:
    workflow, mapping = _raw("t2i")
    report = validate_candidate_live(workflow, mapping, client)
    assert report.ok and not report.live_checked
    assert report.live_skipped_reason is not None
    assert report.live_skipped_reason.startswith("ComfyUI unreachable:")
    assert _issue(report, IssueCode.LIVE_CHECK_SKIPPED)["severity"] == "warning"
    info, reason = fetch_object_info(client)
    assert info is None and reason


def test_static_errors_are_still_reported_offline() -> None:
    workflow, mapping = _raw("t2i")
    workflow["7"]["inputs"]["samples"] = ["99", 0]
    report = validate_candidate_live(workflow, mapping, _unreachable_client())
    assert "DANGLING_LINK" in _codes(report, "error")


# ------------------------------------------------------------------ static checks


def test_malformed_workflow_and_mapping_become_issues_not_exceptions() -> None:
    _, mapping = _raw("t2i")
    bad: Any
    for bad in (None, [], {}, "x"):
        report = validate_candidate(bad, mapping)
        assert _codes(report) == ["INVALID_WORKFLOW"] and report.pack is None
    report = validate_candidate({"1": "x", "2": {"inputs": {}}, "3": {"class_type": "A"}}, mapping)
    assert _codes(report) == ["INVALID_WORKFLOW"] * 3
    workflow, _ = _raw("t2i")
    report = validate_candidate(workflow, {"id": "generate.x"})
    assert set(_codes(report)) == {"INVALID_MAPPING"} and len(report.issues) > 1
    assert not report.ok


def test_links_cycles_and_outputs() -> None:
    workflow, mapping = _raw("t2i")
    workflow["7"]["inputs"]["samples"] = ["404", 0]
    workflow["3"]["inputs"]["clip"] = ["2", "one"]
    workflow["5"]["inputs"]["width"] = ["6", 0]  # 5 → 6 → 5
    workflow["9"] = {"class_type": "PreviewImage", "inputs": {"images": ["7", 0]}}
    report = validate_candidate(workflow, mapping)
    assert _issue(report, IssueCode.DANGLING_LINK, node_id="7")["input"] == "samples"
    assert _issue(report, IssueCode.BAD_LINK, node_id="3")["value"] == ["2", "one"]
    assert "5, 6" in _issue(report, IssueCode.CYCLE)["message"]
    assert _issue(report, IssueCode.UNUSED_NODE, node_id="9")["severity"] == "warning"


def test_mapping_references_outputs_and_roles() -> None:
    workflow, mapping = _raw("t2i")
    mapping["parameters"]["steps"]["targets"] = [{"node": "77", "input": "steps"}]
    report = validate_candidate(workflow, mapping)
    assert _issue(report, IssueCode.DANGLING_MAPPING_REF, node_id="77")["severity"] == "error"
    assert "DRY_RUN_FAILED" not in _codes(report)  # the dry run is skipped when references dangle

    workflow, mapping = _raw("t2i")
    mapping["outputs"]["nodes"] = []
    mapping["inputs"] = {}
    report = validate_candidate(workflow, mapping)
    assert {"NO_OUTPUT", "ROLE_BINDING"} <= set(_codes(report, "error"))

    workflow, mapping = _raw("t2i")
    mapping["outputs"]["nodes"] = ["7"]
    report = validate_candidate(workflow, mapping)
    assert _issue(report, IssueCode.NOT_OUTPUT_NODE, node_id="7")["severity"] == "warning"
    report = validate_candidate(workflow, mapping, object_info=object_info())
    assert _issue(report, IssueCode.NOT_OUTPUT_NODE, node_id="7")["severity"] == "error"

    workflow, mapping = _raw("flf2v")
    mapping["capabilities"].remove("video_out")
    del mapping["inputs"]["fps"]
    report = validate_candidate(workflow, mapping)
    messages = [i.message for i in report.issues if i.code is IssueCode.ROLE_BINDING]
    assert any("video_out" in m for m in messages) and any("fps" in m for m in messages)


def test_settings_schema_failure_is_reported() -> None:
    workflow, mapping = _raw("t2i")
    mapping["parameters"]["checkpoint"]["pattern"] = "("
    report = validate_candidate(workflow, mapping)
    assert "SETTINGS_SCHEMA" in _codes(report, "error")


def test_bypass_that_leaves_a_dangling_link_is_caught_by_the_dry_run() -> None:
    workflow, mapping = _raw("i2i")
    # The ControlNet bypass removes 11 and 12 but forgets to rewire the sampler's negative input.
    mapping["bypasses"][1]["rewire"] = [{"node": "13", "input": "positive", "value": ["3", 0]}]
    report = validate_candidate(workflow, mapping)
    issue = _issue(report, IssueCode.DANGLING_LINK, node_id="13")
    # The ControlNet defaults to "none", so the bypass applies with the default settings.
    assert issue["input"] == "negative" and "default settings" in issue["message"]

    workflow, mapping = _raw("i2i")
    # The missing-mask path removes the mask nodes but leaves the sampler wired to them.
    mapping["inputs"]["mask"]["when_missing"]["rewire"] = []
    report = validate_candidate(workflow, mapping)
    issue = _issue(report, IssueCode.DANGLING_LINK, node_id="13")
    assert "'mask' is missing" in issue["message"]


def test_bypass_that_removes_the_output_and_dead_bypass() -> None:
    workflow, mapping = _raw("t2i")
    mapping["bypasses"][0]["remove_nodes"] = ["2", "8"]
    report = validate_candidate(workflow, mapping)
    assert "output node 8 is removed" in _issue(report, IssueCode.NO_OUTPUT, node_id="8")["message"]

    workflow, mapping = _raw("t2i")
    mapping["bypasses"][0]["when_param_in"] = {"steps": [0]}  # steps has minimum 1: can never apply
    report = validate_candidate(workflow, mapping)
    assert "DEAD_BYPASS" in _codes(report, "warning")


def test_a_required_input_left_unbound_fails_the_dry_run() -> None:
    workflow, mapping = _raw("i2i")
    mapping["inputs"]["mask"]["when_missing"] = None
    mapping["inputs"]["mask"]["required"] = True
    report = validate_candidate(workflow, mapping)
    assert report.ok  # no optional input: nothing is dry-run without it

    workflow, mapping = _raw("t2i")
    mapping["parameters"]["steps"]["targets"] = [{"node": "6", "input": "steps"}]
    workflow["6"]["inputs"].pop("steps")
    report = validate_candidate(workflow, mapping, object_info=object_info())
    assert "MISSING_REQUIRED_INPUT" not in _codes(report)  # the setting supplies it


# ------------------------------------------------------------------ live checks


def test_missing_blocked_and_custom_nodes() -> None:
    workflow, mapping = _raw("t2i")
    workflow["20"] = {"class_type": "LineArtPreprocesor", "inputs": {"image": ["7", 0]}}
    workflow["21"] = {"class_type": "PythonScript", "inputs": {"source": "import os"}}
    workflow["22"] = {"class_type": "LineArtPreprocessor", "inputs": {"image": ["7", 0], "coarse": "disable"}}
    workflow["23"] = {"class_type": "SaveImageWebsocket", "inputs": {"images": ["22", 0]}}
    report = validate_candidate(workflow, mapping, object_info=object_info())
    missing = _issue(report, IssueCode.MISSING_NODE, node_id="20")
    assert missing["suggestions"][0] == "LineArtPreprocessor"
    assert "never installs" in missing["message"]
    assert "run code" in _issue(report, IssueCode.BLOCKED_NODE_POLICY, node_id="21")["message"]
    assert "network" in _issue(report, IssueCode.BLOCKED_NODE_POLICY, node_id="23")["message"]
    custom = _issue(report, IssueCode.CUSTOM_NODE, node_id="22")
    assert custom["severity"] == "warning" and "comfyui_controlnet_aux" in custom["message"]
    assert not report.uses_only_builtin_nodes
    tiers = {s.class_type: s.tier for s in report.node_safety}
    assert tiers["LineArtPreprocesor"] is NodeTier.MISSING
    assert tiers["LineArtPreprocessor"] is NodeTier.CUSTOM


def test_installed_custom_node_alone_is_a_warning_not_an_error() -> None:
    workflow, mapping = _raw("i2i")
    workflow["16"] = {
        "class_type": "LineArtPreprocessor",
        "inputs": {"image": ["5", 0], "coarse": "disable", "resolution": 512},
    }
    workflow["12"]["inputs"]["image"] = ["16", 0]
    report = validate_candidate(workflow, mapping, object_info=object_info())
    assert report.ok and _codes(report) == ["CUSTOM_NODE"]
    assert not report.uses_only_builtin_nodes


def test_inputs_types_and_slots() -> None:
    workflow, mapping = _raw("t2i")
    workflow["7"]["inputs"]["samples"] = ["5", 0]  # LATENT → LATENT is fine
    workflow["7"]["inputs"]["vae"] = ["1", 1]  # CLIP into a VAE input
    workflow["3"]["inputs"]["clip"] = ["1", 5]  # the checkpoint loader has 3 outputs
    workflow["4"]["inputs"].pop("clip")  # required, not supplied
    workflow["5"]["inputs"]["colour"] = "red"  # not an input of EmptyLatentImage
    workflow["8"]["inputs"]["images"] = ["10", 0]
    workflow["10"] = {"class_type": "PrimitiveAny", "inputs": {"value": ["7", 0]}}  # "*" passes
    report = validate_candidate(workflow, mapping, object_info=object_info())
    mismatch = _issue(report, IssueCode.TYPE_MISMATCH, node_id="7")
    assert (
        mismatch["input"] == "vae"
        and "expects VAE" in mismatch["message"]
        and "gives CLIP" in mismatch["message"]
    )
    assert "has 3 output(s)" in _issue(report, IssueCode.BAD_LINK_SLOT, node_id="3")["message"]
    assert _issue(report, IssueCode.MISSING_REQUIRED_INPUT, node_id="4")["input"] == "clip"
    assert _issue(report, IssueCode.UNKNOWN_INPUT, node_id="5")["severity"] == "warning"
    assert [i.node_id for i in report.issues if i.code is IssueCode.TYPE_MISMATCH] == ["7"]


def test_type_mismatch_after_a_bypass_rewire() -> None:
    workflow, mapping = _raw("t2i")
    # When the LoRA is bypassed the sampler's model is rewired to the checkpoint's CLIP output.
    mapping["bypasses"][0]["rewire"][2]["value"] = ["1", 1]
    report = validate_candidate(workflow, mapping, object_info=object_info())
    issue = _issue(report, IssueCode.TYPE_MISMATCH, node_id="6")
    assert "default settings" in issue["message"]  # the LoRA defaults to "none"


def test_models_choices_ranges_and_values() -> None:
    workflow, mapping = _raw("t2i")
    mapping["parameters"]["checkpoint"]["default"] = "sd_xl_base_1.1.safetensors"
    workflow["6"]["inputs"]["denoise"] = 1.5  # above the server's max (not a setting)
    workflow["5"]["inputs"]["batch_size"] = 1.5  # INT input given a float
    workflow["8"]["inputs"]["filename_prefix"] = 7
    mapping["parameters"]["sampler_name"]["default"] = "lcm"
    mapping["parameters"]["sampler_name"]["choices"] = [*SAMPLERS, "lcm"]
    mapping["parameters"]["steps"]["maximum"] = 20000
    report = validate_candidate(workflow, mapping, object_info=object_info())
    model = _issue(report, IssueCode.MISSING_MODEL, node_id="1")
    assert model["value"] == "sd_xl_base_1.1.safetensors"
    assert model["availableCount"] == 2 and model["suggestions"][0] == "sd_xl_base_1.0.safetensors"
    choice = _issue(report, IssueCode.INVALID_CHOICE, node_id="6", severity="error")
    assert choice["value"] == "lcm"
    assert "'lcm'" in _issue(report, IssueCode.INVALID_CHOICE, node_id="6", severity="warning")["message"]
    assert _issue(report, IssueCode.OUT_OF_RANGE, node_id="6")["input"] == "denoise"
    assert _issue(report, IssueCode.INVALID_VALUE, node_id="5")["input"] == "batch_size"
    assert _issue(report, IssueCode.INVALID_VALUE, node_id="8")["input"] == "filename_prefix"
    assert "20000" in _issue(report, IssueCode.PARAM_RANGE, node_id="6")["message"]


def test_runtime_bound_inputs_and_bypassed_optional_models_are_not_value_checked() -> None:
    workflow, mapping = _raw("i2i")
    # LoadImage's choices do not list the job's uploads; the LoRA and ControlNet default to "none"
    # and are bypassed. None of these is an issue.
    report = validate_candidate(workflow, mapping, object_info=object_info())
    assert report.issues == ()
    workflow["9"]["inputs"]["channel"] = "purple"
    report = validate_candidate(workflow, mapping, object_info=object_info())
    assert _issue(report, IssueCode.INVALID_CHOICE, node_id="9")["input"] == "channel"


# ------------------------------------------------------------------ licence


def test_licence_reset_when_default_models_change() -> None:
    base = _bundled("t2i")
    workflow, mapping = _raw("t2i")
    assert normalize_model_licence(mapping, workflow, base) == (mapping, False)
    assert "STALE_MODEL_LICENCE" not in _codes(validate_candidate(workflow, mapping, base=base))

    mapping["parameters"]["checkpoint"]["default"] = "animagine-xl-3.1.safetensors"
    mapping["models"][0]["license"] = "Fair AI Public License"
    report = validate_candidate(workflow, mapping, base=base)
    assert "STALE_MODEL_LICENCE" in _codes(report, "error")
    assert "checkpoint" in _issue(report, IssueCode.UNVERIFIED_LICENCE)["message"]
    fixed, changed = normalize_model_licence(mapping, workflow, base)
    assert changed
    assert "model_license" not in fixed and "license" not in fixed["models"][0]
    assert mapping["models"][0]["license"] == "Fair AI Public License"  # input untouched
    report = validate_candidate(workflow, fixed, base=base)
    assert report.ok and "STALE_MODEL_LICENCE" not in _codes(report)
    assert normalize_model_licence({"bad": True}, workflow, base) == ({"bad": True}, False)
    assert normalize_model_licence(mapping, "nope", base) == (mapping, False)


def test_a_new_pack_without_a_base_cannot_claim_a_licence() -> None:
    workflow, mapping = _raw("flf2v")
    assert "STALE_MODEL_LICENCE" not in _codes(validate_candidate(workflow, mapping))
    report = validate_candidate(workflow, mapping, new_pack=True)
    assert "STALE_MODEL_LICENCE" in _codes(report, "error")
    fixed, changed = normalize_model_licence(mapping, workflow, None)
    assert changed and all("license" not in m for m in fixed["models"])


# ------------------------------------------------------------------ safety tiers


def test_safety_tiers() -> None:
    info = object_info()
    assert classify_node("KSampler", info).tier is NodeTier.BUILTIN
    assert classify_node("Canny", info).tier is NodeTier.BUILTIN
    assert classify_node("ImageBlend", info).allowed
    custom = classify_node("LineArtPreprocessor", info)
    assert custom.tier is NodeTier.CUSTOM and custom.package == "comfyui_controlnet_aux" and custom.allowed
    unknown_origin = classify_node("MysteryNode", info)
    assert unknown_origin.tier is NodeTier.CUSTOM and unknown_origin.package is None
    missing = classify_node("NotInstalled", info)
    assert missing.tier is NodeTier.MISSING and not missing.allowed
    for class_type, words in {
        "PythonScript": "run code",
        "SaveImageWebsocket": "network",
        "OpenAIDalle3": "external service",
        "LoadImageFromPath": "files",
        "ImageSaver": "'output_path'",
        "SaveTextFile": "arbitrary files",
    }.items():
        result = classify_node(class_type, info)
        assert result.tier is NodeTier.BLOCKED and not result.allowed, class_type
        assert words in result.reason, (class_type, result.reason)
    # The words are matched whole: "Encode"/"Decode" do not look like "code", "Apply" is not "api".
    assert classify_node("VAEEncode", info).tier is NodeTier.BUILTIN
    assert classify_node("ControlNetApplyAdvanced", info).tier is NodeTier.BUILTIN
    ordered = classify_nodes(["VAEDecode", "Canny", "Canny"], info)
    assert list(ordered) == ["Canny", "VAEDecode"]
    assert ordered["Canny"].to_dict()["tier"] == "builtin"


# ------------------------------------------------------------------ node search


def test_search_filters_rank_and_paginate() -> None:
    info = object_info()
    page = search_nodes(info, query="canny")
    assert page.total == 1 and page.items[0]["classType"] == "Canny"
    assert page.items[0]["tier"] == "builtin" and page.items[0]["description"].startswith("Detects edges")

    page = search_nodes(info, query="lineart")
    assert [i["classType"] for i in page.items] == ["LineArtPreprocessor"]
    assert page.items[0]["package"] == "comfyui_controlnet_aux"

    loaders = search_nodes(info, category="loaders")
    names = [i["classType"] for i in loaders.items]
    assert names == sorted(names, key=str.lower) and "ControlNetLoader" in names

    exact = search_nodes(info, query="ksampler")
    assert exact.items[0]["classType"] == "KSampler"
    prefix = search_nodes(info, query="Save")
    assert prefix.items[0]["classType"].lower().startswith("save")

    by_out = search_nodes(info, output_type="image", tiers=[NodeTier.BUILTIN])
    out_names = {i["classType"] for i in by_out.items}
    assert {"Canny", "VAEDecode", "LoadImage"} <= out_names and "LineArtPreprocessor" not in out_names
    by_in = search_nodes(info, input_type="CONTROL_NET")
    assert [i["classType"] for i in by_in.items] == ["ControlNetApplyAdvanced"]

    first = search_nodes(info, limit=5)
    assert len(first.items) == 5 and first.next_offset == 5 and first.total == len(info)
    rest = search_nodes(info, offset=first.total - 2, limit=5)
    assert len(rest.items) == 2 and rest.next_offset is None
    assert search_nodes(info, limit=10_000).limit == 100
    assert search_nodes(info, limit=0, offset=-3).to_dict()["offset"] == 0
    assert search_nodes(info, query="no such node").to_dict() == {
        "total": 0,
        "offset": 0,
        "limit": 20,
        "nextOffset": None,
        "items": [],
    }
    blocked = search_nodes(info, tiers=[NodeTier("blocked")])
    assert {i["classType"] for i in blocked.items} == {
        "PythonScript",
        "SaveImageWebsocket",
        "OpenAIDalle3",
        "LoadImageFromPath",
        "ImageSaver",
        "SaveTextFile",
    }


def test_choices_are_counted_and_listed_only_on_request() -> None:
    info = object_info()
    info["CheckpointLoaderSimple"]["input"]["required"]["ckpt_name"] = [
        [f"m{i:03}.safetensors" for i in range(250)]
    ]
    page = search_nodes(info, query="checkpoint")
    ckpt = page.items[0]["inputs"][0]
    assert ckpt == {"name": "ckpt_name", "type": "COMBO", "required": True, "choiceCount": 250}
    page = search_nodes(info, query="checkpoint", include_choices_for=["CheckpointLoaderSimple"])
    ckpt = page.items[0]["inputs"][0]
    assert len(ckpt["choices"]) == 200 and ckpt["choicesTruncated"] is True
    v3 = describe_node("ControlNetLoader", info, include_choices=True)
    assert v3["inputs"][0]["choices"] == CONTROLNETS and v3["inputs"][0]["choicesTruncated"] is False
    canny = describe_node("Canny", info)
    assert canny["inputs"][1] == {
        "name": "low_threshold",
        "type": "FLOAT",
        "required": True,
        "default": 0.4,
        "min": 0.01,
        "max": 0.99,
        "step": 0.01,
    }
    assert canny["outputs"] == [{"name": "IMAGE", "type": "IMAGE"}]
    assert describe_node("Apply", info)["tier"] == "missing"
    info["Canny"]["description"] = "x" * 1000
    assert len(describe_node("Canny", info)["description"]) == 300


def test_search_against_the_fake_server() -> None:
    fake = FakeComfyUI()
    info, reason = fetch_object_info(fake.client())
    assert reason is None and info is not None
    page = search_nodes(info, query="upscale", output_type="IMAGE")
    assert [i["classType"] for i in page.items] == ["ImageUpscaleWithModel"]


def test_graph_helpers() -> None:
    assert parse_link(["1", 0]) == ("1", 0)
    for bad in (["1"], [1, 0], ["1", -1], ["1", True], ["1", 0, 2], "1"):
        assert parse_link(bad) is None
    assert types_compatible("IMAGE", "IMAGE,MASK") and types_compatible("*", "MODEL")
    assert not types_compatible("CLIP", "VAE")
    assert find_input({"input": {"required": {"x": "INT"}}}, "x") is not None
    assert find_input({"input": {"optional": {"x": []}}}, "x") is not None
    assert find_input("nope", "x") is None
    assert node_outputs({"output": [["a", "b"], "IMAGE"], "output_name": [None]}) == [
        ("COMBO", "COMBO"),
        ("IMAGE", "IMAGE"),
    ]
    assert node_outputs({"output": "IMAGE"}) == []


# ------------------------------------------------------------------ plain-language diff


def _pack(workflow: dict[str, Any], mapping: dict[str, Any]) -> WorkflowPack:
    report = validate_candidate(workflow, mapping)
    assert report.pack is not None, [i.to_dict() for i in report.issues]
    return report.pack


def test_diff_of_the_lineart_edit_reads_in_plain_language() -> None:
    base = _bundled("i2i")
    workflow, mapping = _lineart_edit()
    mapping, _ = normalize_model_licence(mapping, workflow, base)
    diff = diff_packs(base, _pack(workflow, mapping), object_info=object_info())
    lines = diff.lines()
    assert base.mapping.model_license is not None
    assert lines == [
        "Added node 16 (Canny): Canny — built-in ComfyUI node",
        "12 (Apply Optional ControlNet).image: 5 (Load Base or Cut A) output 0 → 16 (Canny) output 0",
        "Connected 5 (Load Base or Cut A) output 0 → 16 (Canny).image",
        "16 (Canny).high_threshold = 0.8",
        "16 (Canny).low_threshold = 0.4",
        "Added setting 'canny_low_threshold' (Canny low threshold): number 0.01 to 0.99, default 0.4, "
        'sets 16.low_threshold; "Lower edge threshold for the line-art extractor."',
        'Setting \'controlnet_name\' default: "none" → "diffusers_xl_canny_full.safetensors"',
        "Setting 'controlnet_strength' default: 0.0 → 0.65",
        "Model 'controlnet' added: \"diffusers_xl_canny_full.safetensors\" (licence unknown)",
        'Model licence: "CreativeML OpenRAIL++-M (default SDXL Base 1.0; depends on selected checkpoint)", '
        f'url "{base.mapping.model_license.url}", notes "{base.mapping.model_license.notes}" → unknown',
    ]
    assert diff.summary() == (
        "1 node added, 1 connection added, 1 connection changed, 2 values added, 1 setting added, "
        "2 settings changed, 1 model added, 1 licence changed"
    )
    assert diff.changes_models and not diff.is_empty
    # Deterministic: the same packs with their keys in another order give the same lines.
    shuffled_wf = dict(reversed(list(workflow.items())))
    shuffled_map = dict(reversed(list(mapping.items())))
    again = diff_packs(base, _pack(shuffled_wf, shuffled_map), object_info=object_info())
    assert again.lines() == lines
    payload = json.loads(json.dumps(diff.to_dict()))
    assert payload["lines"] == lines and payload["changes"][0]["section"] == "node"


def test_diff_sections_and_removals() -> None:
    base = _bundled("t2i")
    workflow, mapping = _raw("t2i")
    del workflow["2"]  # LoRA node gone
    workflow["3"]["inputs"]["clip"] = ["1", 1]
    workflow["4"]["inputs"]["clip"] = ["1", 1]
    workflow["6"]["inputs"]["model"] = ["1", 0]
    workflow["6"]["inputs"]["steps"] = 30
    workflow["6"]["inputs"]["denoise"] = ["1", 0]  # literal → link (nonsense, but a diff)
    workflow["5"]["inputs"].pop("batch_size")
    workflow["5"]["inputs"]["extra"] = 1
    workflow["7"]["_meta"] = {"title": "Decode"}
    workflow["8"]["class_type"] = "PreviewImage"
    for name in ("lora_name", "lora_strength"):
        del mapping["parameters"][name]
    mapping["bypasses"] = []
    mapping["models"] = mapping["models"][:1]
    mapping["version"] = "0.2.0"
    mapping["inputs"]["seed"]["required"] = True
    del mapping["inputs"]["negative_prompt"]
    mapping["inputs"]["cut_a"] = {"source": "cut_a", "targets": [{"node": "3", "input": "text"}]}
    mapping["outputs"]["media_keys"] = ["images", "videos"]
    diff = diff_packs(base, _pack(workflow, mapping))
    text = "\n".join(diff.lines())
    for expected in (
        'Pack version: "0.1.0" → "0.2.0"',
        "Removed setting 'lora_name'",
        "Job input 'cut_a' (cut_a) now feeds 3.text",
        "Job input 'negative_prompt' (negative_prompt) is no longer used",
        "Job input 'seed' required: false → true",
        'Removed bypass: when lora_name is "" / "none" or lora_strength is 0 / 0.0, skip node(s) 2',
        "Removed node 2 (Load Optional LoRA)",
        "Node 7 renamed from",
        "Node 8 changed from SaveImage to PreviewImage",
        "3 (Positive Prompt).clip: 2 (Load Optional LoRA) output 1 → 1 (Load Checkpoint) output 1",
        "6 (KSampler).steps: 25 → 30",
        "6 (KSampler).denoise: 1.0 → 1 (Load Checkpoint) output 0",
        "5 (Empty Latent Image).batch_size removed (was 1)",
        ".extra = 1",
        "Outputs: 8 (",
    ):
        assert expected in text, (expected, text)
    assert not diff.changes_models
    assert "licence" not in {c.section for c in diff.changes}

    # Added bypass and a removed connection.
    workflow2, mapping2 = _raw("t2i")
    workflow2["5"]["inputs"]["width"] = ["9", 0]
    workflow2["9"] = {"class_type": "PrimitiveAny", "inputs": {"value": 512}}
    mapping2["bypasses"].append({"when_param_in": {"steps": [1]}, "remove_nodes": ["9"], "rewire": []})
    later = _pack(workflow2, mapping2)
    forward = diff_packs(base, later)
    assert any(line.startswith("Added bypass: when steps is 1") for line in forward.lines())
    back = diff_packs(later, base)
    assert "Disconnected" not in "\n".join(back.lines())
    assert any("5 (" in line and ".width: 9 (PrimitiveAny) output 0 → 1024" in line for line in back.lines())
    workflow3 = copy.deepcopy(workflow2)
    del workflow3["5"]["inputs"]["width"]
    gone = diff_packs(later, _pack(workflow3, mapping2))
    assert any(line.startswith("Disconnected 5 (") for line in gone.lines())


def test_diff_of_identical_packs_and_of_a_new_pack() -> None:
    base = _bundled("t2i")
    same = diff_packs(base, base)
    assert same.is_empty and same.summary() == "No changes" and same.lines() == []
    new = diff_packs(None, _bundled("flf2v"), object_info=object_info())
    lines = new.lines()
    assert lines[0].startswith("New pack motion.comfyui-flf2v")
    assert any(line.startswith('Model licence: none → "Apache-2.0') for line in lines)
    assert any("WanFirstLastFrameToVideo — NOT INSTALLED" in line for line in lines)
    assert new.changes_models
    blocked_wf, blocked_map = _raw("t2i")
    blocked_wf["9"] = {"class_type": "PythonScript", "inputs": {"source": "x"}}
    blocked_wf["10"] = {"class_type": "LineArtPreprocessor", "inputs": {"image": ["7", 0]}}
    diff = diff_packs(base, _pack(blocked_wf, blocked_map), object_info=object_info())
    assert any("BLOCKED" in line for line in diff.lines())
    assert any("custom node from comfyui_controlnet_aux" in line for line in diff.lines())
    nc = copy.deepcopy(blocked_map)
    nc["model_license"]["non_commercial"] = True
    licence = diff_packs(base, _pack(blocked_wf, nc))
    assert any(line.endswith("(non-commercial)") for line in licence.lines())


# ------------------------------------------------------------------ project-local packs


def test_project_local_packs_validate_and_diff(tmp_path: Path) -> None:
    store = ProjectWorkflowStore(tmp_path)
    for name in ("t2i", "i2i", "flf2v"):
        store.copy_from_pack(_bundled(name), origin="bundled")
    i2i_slug = slug_for_pack_id("generate.comfyui-i2i")
    base = store.load_pack(i2i_slug)
    workflow, mapping = _lineart_edit()
    mapping, _ = normalize_model_licence(mapping, workflow, base)
    assert validate_candidate(workflow, mapping, object_info=object_info(), base=base).ok
    edited = store.save_revision(i2i_slug, workflow, mapping, note="line art")

    packs = {p.mapping.id: p for p in load_project_packs(tmp_path)}
    assert packs["generate.comfyui-i2i"].workflow_hash == edited.workflow_hash
    for pack_id, pack in packs.items():
        live = pack.mapping.role.value == "generate"
        report = validate_candidate(pack.workflow, pack.mapping, object_info=object_info() if live else None)
        assert report.ok, (pack_id, [i.to_dict() for i in report.issues])
        if live:
            assert report.issues == () and report.uses_only_builtin_nodes
    diff = diff_packs(base, packs["generate.comfyui-i2i"], object_info=object_info())
    assert diff.lines()[0] == "Added node 16 (Canny): Canny — built-in ComfyUI node"
    assert diff_packs(_bundled("t2i"), packs["generate.comfyui-t2i"]).is_empty
