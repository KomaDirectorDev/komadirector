"""`generate.acp-*` against the scripted ACP agent (`scripted_agent.py`): no LLM, no network.

Also includes an opt-in `@pytest.mark.live_ai` test (skipped unless `KOMADIRECTOR_LIVE_AI=1` and
`KOMADIRECTOR_ACP_LIVE=<codex|agy>[,...]`).
"""

from __future__ import annotations

import base64
import io
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from komadirector import plugins as pl
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import CoreState
from PIL import Image, ImageDraw

import komadirector_acp
from komadirector_acp import (
    CUSTOM_COMMAND_ENV,
    SEED_REPRODUCIBILITY,
    AcpGenerate,
    AcpGenerateSettings,
)
from komadirector_acp.generate import (
    _CandidateFailure,
    _decode_inline_image,
    _file_url_to_path,
    _read_confined_file,
    _sanitize_and_save_png,
)
from komadirector_acp.session import CapturedImage

AGENT = Path(__file__).with_name("scripted_agent.py")
AUTH = {"Authorization": "Bearer t"}
LIVE_GENERATE_AGENTS = ("codex", "agy")


def scripted_gen(
    mode: str,
    *extra: str,
    prompt_prefix: str = "",
    app_data_dir_flag: str | None = None,
) -> AcpGenerate:
    return komadirector_acp.generate_custom(
        [sys.executable, str(AGENT), mode, *extra],
        prompt_prefix=prompt_prefix,
        app_data_dir_flag=app_data_dir_flag,
    )


def gen_job(
    tmp_path: Path,
    *,
    count: int = 1,
    prompt: str = "Mid-stride reaching for the handle.",
    negative_prompt: str = "speech bubbles",
    with_extras: bool = False,
    seed: int = 42,
) -> pl.Job:
    tmp_path.mkdir(parents=True, exist_ok=True)
    a, b = tmp_path / "cut_a.png", tmp_path / "cut_b.png"
    Image.new("RGB", (640, 480), (230, 220, 210)).save(a)
    Image.new("RGBA", (64, 64), (10, 20, 30, 200)).save(b)
    out = tmp_path / "out"
    out.mkdir()
    refs: tuple[Path, ...] = ()
    sketch: Path | None = None
    neighbor_before: Path | None = None
    neighbor_after: Path | None = None
    if with_extras:
        ref = tmp_path / "ref.png"
        sketch = tmp_path / "sketch.png"
        neighbor_before = tmp_path / "before.png"
        neighbor_after = tmp_path / "after.png"
        for p in (ref, sketch, neighbor_before, neighbor_after):
            Image.new("RGB", (48, 48), (120, 130, 140)).save(p)
        refs = (ref,)
    return pl.Job(
        id="acp-gen-test",
        input=pl.GenerateInput(
            cut_a=a,
            cut_b=b,
            prompt=prompt,
            negative_prompt=negative_prompt,
            count=count,
            intent=pl.Intent(description="Character steps forward.", avoid=("text",)),
            timing=pl.KeyTiming(time_sec=1.5, prev_time_sec=1.0, next_time_sec=3.0),
            references=refs,
            sketch=sketch,
            neighbor_before=neighbor_before,
            neighbor_after=neighbor_after,
        ),
        output_dir=out,
        seed=seed,
    )


def run_gen(plugin: AcpGenerate, j: pl.Job, **settings: object) -> pl.Result:
    return plugin.run(j, AcpGenerateSettings.model_validate(settings), pl.Progress())


def _synthetic_cut(path: Path, figure_x: int) -> str:
    image = Image.new("RGB", (512, 384), (236, 230, 214))
    draw = ImageDraw.Draw(image)
    draw.rectangle((400, 70, 470, 350), outline=(90, 60, 30), width=6)
    draw.ellipse((figure_x - 22, 100, figure_x + 22, 144), outline=(0, 0, 0), width=4)
    draw.line((figure_x, 144, figure_x, 250), fill=(0, 0, 0), width=4)
    draw.line((figure_x, 250, figure_x - 28, 340), fill=(0, 0, 0), width=4)
    draw.line((figure_x, 250, figure_x + 28, 340), fill=(0, 0, 0), width=4)
    image.save(path)
    return str(path)


# ------------------------------------------------------------------ registration & contract


def test_generate_plugins_registered_and_follow_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CUSTOM_COMMAND_ENV, raising=False)
    found = [p for p in komadirector_acp.plugins() if isinstance(p, AcpGenerate)]
    assert [p.id for p in found] == [
        "generate.acp-codex",
        "generate.acp-agy",
        "generate.acp-custom",
    ]
    for plugin in found:
        checked = pl.check_plugin(plugin)
        assert checked.role is pl.Role.GENERATE
        assert checked.capabilities == frozenset({"two_references", "intent", "key_timing", "references"})
        assert "mask" not in checked.capabilities
        assert "img2img" not in checked.capabilities
        assert not any(c.startswith("route_") for c in checked.capabilities)
        assert plugin.uses_seed is True
        assert plugin.resource == "agent"
        assert plugin.network is True

    # The command is never a setting.
    assert set(AcpGenerateSettings.model_json_schema()["properties"]) == {"max_input_side", "timeout_sec"}

    codex, agy, custom = found
    assert codex.model_licence.status == "declared" and codex.model_licence.url is not None
    assert agy.model_licence.status == "declared" and agy.model_licence.url is not None
    assert custom.model_licence.status == "unknown"
    assert (
        custom.unavailable_reason
        == f"Set {CUSTOM_COMMAND_ENV} to the ACP agent command to use a custom ACP agent"
    )
    assert custom.health().status is pl.HealthStatus.UNAVAILABLE


def test_custom_generate_command_from_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(CUSTOM_COMMAND_ENV, json.dumps([sys.executable, str(AGENT), "gen-inline"]))
    plugin = komadirector_acp.generate_custom()
    assert plugin.unavailable_reason is None
    assert plugin.health().status is pl.HealthStatus.OK
    result = run_gen(plugin, gen_job(tmp_path))
    assert result.ok, result.error
    assert len(result.outputs) == 1


# ------------------------------------------------------------------ inline image generation


def test_inline_tool_image_single_and_multi_candidate(tmp_path: Path) -> None:
    result = run_gen(scripted_gen("gen-inline"), gen_job(tmp_path, count=2, seed=123))
    assert result.ok, result.error
    assert len(result.outputs) == 2
    assert [p.name for p in result.outputs] == ["candidate_001.png", "candidate_002.png"]
    # Outputs are valid PNGs and distinct per turn.
    pixels = []
    for p in result.outputs:
        with Image.open(p) as img:
            assert img.format == "PNG"
            assert img.size == (32, 24)
            pixels.append(img.getpixel((0, 0)))
    assert pixels[0] != pixels[1]

    assert result.seed == 123
    assert result.model == "acp:scripted-agent@1.2.3 model=fake-model-1"
    assert result.data["seed_reproducibility"] == SEED_REPRODUCIBILITY == "not-supported"
    assert result.data["candidate_count"] == 2
    assert result.data["requested_count"] == 2
    assert "partial_error" not in result.data
    agent = result.data["agent"]
    assert isinstance(agent, dict)
    assert agent["attempts"] == 2
    assert agent["tool_call_ids"] == ["img-call-1", "img-call-2"]
    assert agent["revised_prompts"] == ["revised turn 1", "revised turn 2"]
    assert agent["refused_permissions"] == []


def test_inline_agent_message_chunk_image(tmp_path: Path) -> None:
    result = run_gen(scripted_gen("gen-chunk-image"), gen_job(tmp_path))
    assert result.ok, result.error
    assert len(result.outputs) == 1
    with Image.open(result.outputs[0]) as img:
        assert img.format == "PNG"


def test_inputs_carry_cut_ab_labelled_references_intent_timing_and_prefix(tmp_path: Path) -> None:
    plugin = scripted_gen("gen-echo-inputs", prompt_prefix="$imagegen ")
    result = run_gen(plugin, gen_job(tmp_path, with_extras=True))
    assert result.ok, result.error
    agent = result.data["agent"]
    assert isinstance(agent, dict)
    revised = agent["revised_prompts"]
    assert isinstance(revised, list) and len(revised) == 1
    summary = str(revised[0])
    # 2 cuts + 1 ref + 1 sketch + 1 before + 1 after = 6 images, 0 MCP servers, empty temp cwd.
    assert summary.startswith("images=6;mcp=0;cwd=empty;text=$imagegen ")
    assert "Image 3 is a character/identity reference" in summary
    assert "Image 4 is the author's rough layout sketch" in summary
    assert "Image 5 is the preceding context cut before Cut A" in summary
    assert "Image 6 is the following context cut after Cut B" in summary
    assert "Scene direction: Mid-stride reaching for the handle." in summary
    assert "Avoid: speech bubbles" in summary
    assert "The author's intent:\nCharacter steps forward." in summary
    assert "25% of the way from Cut A to Cut B" in summary


def test_agent_without_image_capability_fails(tmp_path: Path) -> None:
    result = run_gen(scripted_gen("noimages"), gen_job(tmp_path))
    assert not result.ok
    assert result.error == "The agent does not accept images"


# ------------------------------------------------------------------ agy confined file-link outputs


def test_agy_confined_file_link_reads_new_regular_files_only(tmp_path: Path) -> None:
    plugin = scripted_gen("gen-agy-link", app_data_dir_flag="--app-data-dir")
    result = run_gen(plugin, gen_job(tmp_path, count=2))
    assert result.ok, result.error
    assert len(result.outputs) == 2
    # Source JPEGs were decoded and re-encoded cleanly as PNGs.
    pixels = []
    for p in result.outputs:
        with Image.open(p) as img:
            assert img.format == "PNG"
            assert img.size == (32, 24)
            pixels.append(img.getpixel((0, 0)))
    assert pixels[0] != pixels[1]


def test_agy_rejects_file_link_outside_confined_dir(tmp_path: Path) -> None:
    outside = tmp_path / "outside_secret.png"
    plugin = scripted_gen("gen-agy-outside", str(outside), app_data_dir_flag="--app-data-dir")
    result = run_gen(plugin, gen_job(tmp_path / "job"))
    assert not result.ok
    assert "outside the confined per-job folder" in (result.error or "")
    assert result.outputs == []


def test_agy_rejects_symlink_inside_confined_dir(tmp_path: Path) -> None:
    probe_target = tmp_path / "probe_target.txt"
    probe_target.write_text("x", encoding="utf-8")
    probe_link = tmp_path / "probe_link.txt"
    try:
        os.symlink(probe_target, probe_link)
    except OSError:
        pytest.skip("OS does not permit unprivileged symlink creation in this environment")
    probe_link.unlink()

    outside = tmp_path / "outside_symlink_target.png"
    plugin = scripted_gen("gen-agy-symlink", str(outside), app_data_dir_flag="--app-data-dir")
    result = run_gen(plugin, gen_job(tmp_path / "job"))
    assert not result.ok
    assert "outside the confined per-job folder" in (result.error or "")


def test_agy_rejects_user_uploaded_decoy(tmp_path: Path) -> None:
    plugin = scripted_gen("gen-agy-existing", app_data_dir_flag="--app-data-dir")
    result = run_gen(plugin, gen_job(tmp_path))
    assert not result.ok
    assert "outside the confined per-job folder" in (result.error or "")


def test_inline_only_plugin_ignores_file_links(tmp_path: Path) -> None:
    outside = tmp_path / "outside.png"
    plugin = scripted_gen("gen-agy-outside", str(outside), app_data_dir_flag=None)
    result = run_gen(plugin, gen_job(tmp_path / "job"))
    assert not result.ok
    assert result.error == "The agent returned no generated image"


def test_confined_file_reader_unit_edge_cases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = (tmp_path / "root").resolve()
    root.mkdir()
    existing = root / "old.png"
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(buf, format="PNG")
    png = buf.getvalue()
    existing.write_bytes(png)

    # Pre-existing file is rejected.
    assert _read_confined_file(existing.as_uri(), root, {existing.resolve()}) is None
    # UNC / remote host file URL is rejected.
    assert _file_url_to_path("file://attacker.example/share/img.png") is None
    # Parent traversal is rejected.
    assert _read_confined_file(f"{root.as_uri()}/../outside.png", root, set()) is None
    # Directory is rejected (not a regular file).
    subdir = root / "sub"
    subdir.mkdir()
    assert _read_confined_file(subdir.as_uri(), root, set()) is None
    # Oversized file is rejected cleanly.
    big = root / "big.png"
    big.write_bytes(png)
    with pytest.raises(_CandidateFailure, match="size limit"):
        _read_confined_file(big.as_uri(), root, set(), max_bytes=4)
    # Symlink component anywhere in the path is rejected even when OS symlink creation is restricted.
    nested = subdir / "img.png"
    nested.write_bytes(png)
    real_lstat = os.lstat

    def fake_lstat(p: Any) -> os.stat_result:
        st = real_lstat(p)
        if Path(p) == subdir:
            return os.stat_result((0o120777, *st[1:]))
        return st

    monkeypatch.setattr(os, "lstat", fake_lstat)
    assert _read_confined_file(nested.as_uri(), root, set()) is None


# ------------------------------------------------------------------ sanitization & caps


def test_invalid_outputs_fail_cleanly_without_leaving_files(tmp_path: Path) -> None:
    for mode, expected in (
        ("gen-no-image", "The agent returned no generated image"),
        ("gen-bad-b64", "malformed base64"),
        ("gen-corrupt-img", "could not be decoded"),
    ):
        j = gen_job(tmp_path / mode)
        res = run_gen(scripted_gen(mode), j)
        assert not res.ok
        assert expected in (res.error or "")
        assert list(j.output_dir.iterdir()) == []


def test_byte_and_pixel_caps_enforced(tmp_path: Path) -> None:
    buf = io.BytesIO()
    Image.new("RGB", (20, 20), "blue").save(buf, format="PNG")
    raw = buf.getvalue()
    b64 = base64.b64encode(raw).decode("ascii")

    with pytest.raises(_CandidateFailure, match="size limit"):
        _decode_inline_image(CapturedImage(data=b64, mime_type="image/png"), max_bytes=16)

    out = tmp_path / "capped.png"
    with pytest.raises(_CandidateFailure, match="Mpx limit"):
        _sanitize_and_save_png(raw, out, max_pixels=100)
    assert not out.exists()
    assert list(tmp_path.iterdir()) == []


# ------------------------------------------------------------------ security & isolation


def test_permissions_refused_secrets_stripped_and_auth_notifications_not_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # 1. Permission requests are refused and recorded.
    perm_res = run_gen(scripted_gen("gen-permit"), gen_job(tmp_path / "perm"))
    assert perm_res.ok, perm_res.error
    perm_agent = perm_res.data["agent"]
    assert isinstance(perm_agent, dict)
    assert perm_agent["refused_permissions"] == ["Run shell"]
    assert perm_agent["revised_prompts"] == ["permission=deny"]

    # 2. Core tokens and secrets are stripped from child environment.
    monkeypatch.setenv("KOMADIRECTOR_TOKEN", "top-secret-token")
    monkeypatch.setenv("KOMADIRECTOR_ASSISTANT_TOKEN", "top-secret-assistant")
    monkeypatch.setenv("GEMINI_API_KEY", "top-secret-gemini")
    sec_res = run_gen(scripted_gen("gen-secrets"), gen_job(tmp_path / "sec"))
    assert sec_res.ok, sec_res.error
    sec_agent = sec_res.data["agent"]
    assert isinstance(sec_agent, dict)
    assert sec_agent["revised_prompts"] == ["leaked="]

    # 3. auth/status_update and quota/status_update never appear in Result.data or stderr.
    notif_res = run_gen(scripted_gen("gen-auth-notif"), gen_job(tmp_path / "notif"))
    assert notif_res.ok, notif_res.error
    serialized = json.dumps(notif_res.data)
    assert "secret-user@example.com" not in serialized
    assert "auth/status_update" not in serialized
    assert "quota/status_update" not in serialized
    captured = capsys.readouterr()
    assert "secret-user@example.com" not in captured.err
    assert "auth/status_update" not in captured.err
    assert "quota/status_update" not in captured.err


# ------------------------------------------------------------------ partial success & cancellation


def test_partial_success_keeps_completed_candidates_and_records_partial_error(tmp_path: Path) -> None:
    result = run_gen(scripted_gen("gen-partial-fail"), gen_job(tmp_path, count=2))
    assert result.ok, result.error
    assert len(result.outputs) == 1
    assert result.outputs[0].name == "candidate_001.png"
    assert result.data["candidate_count"] == 1
    assert result.data["requested_count"] == 2
    assert "candidate 2/2" in str(result.data.get("partial_error", ""))


def test_cancel_during_second_candidate_sends_session_cancel(tmp_path: Path) -> None:
    marker = tmp_path / "cancel_gen"
    cancel = threading.Event()
    outcome: list[object] = []
    j = gen_job(tmp_path / "job", count=2)
    plugin = scripted_gen("gen-cancel-second", str(marker))

    def work() -> None:
        try:
            outcome.append(plugin.run(j, AcpGenerateSettings(), pl.Progress(cancel_event=cancel)))
        except pl.Cancelled as e:
            outcome.append(e)

    worker = threading.Thread(target=work)
    worker.start()
    deadline = time.monotonic() + 60
    while not marker.with_suffix(".turn2").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert marker.with_suffix(".turn2").exists(), "agent never reached turn 2"
    cancel.set()
    worker.join(timeout=30)
    assert not worker.is_alive()
    assert len(outcome) == 1 and isinstance(outcome[0], pl.Cancelled)
    assert marker.with_suffix(".cancelled").exists(), "agent did not receive session/cancel"


def test_pre_cancelled_job_does_not_start_agent(tmp_path: Path) -> None:
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(pl.Cancelled):
        scripted_gen("gen-inline").run(
            gen_job(tmp_path), AcpGenerateSettings(), pl.Progress(cancel_event=cancel)
        )


# ------------------------------------------------------------------ core API end-to-end


def _generate_job_through_api(
    plugin: AcpGenerate, tmp_path: Path, *, timeout: float = 60.0, count: int = 1
) -> tuple[dict[str, Any], dict[str, Any]]:
    registry = pl.PluginRegistry()
    registry.load_builtin([lambda: plugin])
    assert registry.problems == []
    app = create_app(ApiConfig(token="t", allowed_hosts=["testserver"]), CoreState(plugins=registry))
    with TestClient(app) as c:
        # The app refuses a change that names no project opening (428): name none, then the opened one.
        c.headers["X-Project-Opening"] = "none"
        created = c.post("/project/create", json={"folder": str(tmp_path / "proj")}, headers=AUTH)
        assert created.status_code == 200
        c.headers["X-Project-Opening"] = created.json()["opening"]
        files = [_synthetic_cut(tmp_path / "a.png", 120), _synthetic_cut(tmp_path / "b.png", 340)]
        assert c.post("/cuts/import", json={"files": files}, headers=AUTH).status_code == 200
        listed = c.get("/plugins", headers=AUTH).json()["plugins"]
        entry = next(p for p in listed if p["id"] == plugin.id)
        assert entry["unavailableReason"] is None, entry["unavailableReason"]
        sub = c.post(
            "/jobs",
            json={
                "pluginId": plugin.id,
                "gap": ["c001", "c002"],
                "input": {
                    "cut_a": "cuts/c001.png",
                    "cut_b": "cuts/c002.png",
                    "prompt": "The character walks midway toward the door.",
                    "count": count,
                    "intent": {"description": "Character moves to center."},
                },
                "settings": entry["defaultSettings"],
            },
            headers=AUTH,
        )
        assert sub.status_code == 200, sub.text
        job_id = sub.json()["id"]
        deadline = time.monotonic() + timeout
        while True:
            info: dict[str, Any] = c.get(f"/jobs/{job_id}", headers=AUTH).json()
            if info["state"] in ("succeeded", "failed", "cancelled"):
                break
            assert time.monotonic() < deadline, "the job did not finish in time"
            time.sleep(0.05)
        run = c.get(f"/runs/{job_id}", headers=AUTH)
        assert run.status_code == 200, run.text
        return info, run.json()


def test_core_api_runs_generate_job_and_rejects_mask(tmp_path: Path) -> None:
    plugin = scripted_gen("gen-inline")
    info, record = _generate_job_through_api(plugin, tmp_path / "ok", count=2)
    assert info["state"] == "succeeded", info["error"]
    assert len(info["outputs"]) == 2
    assert record["model"] == "acp:scripted-agent@1.2.3 model=fake-model-1"
    assert record["seed"] is not None
    assert record["data"]["seed_reproducibility"] == "not-supported"
    assert record["data"]["agent"]["name"] == "scripted-agent"
    assert set(record["settings"]) == {"max_input_side", "timeout_sec"}

    # Mask jobs must be rejected by the core (HTTP 400) because generate.acp-* does not declare `mask`.
    registry = pl.PluginRegistry()
    registry.load_builtin([lambda: plugin])
    app = create_app(ApiConfig(token="t", allowed_hosts=["testserver"]), CoreState(plugins=registry))
    with TestClient(app) as c:
        proj = tmp_path / "mask_proj"
        # The app refuses a change that names no project opening (428): name none, then the opened one.
        c.headers["X-Project-Opening"] = "none"
        created = c.post("/project/create", json={"folder": str(proj)}, headers=AUTH)
        assert created.status_code == 200
        c.headers["X-Project-Opening"] = created.json()["opening"]
        files = [_synthetic_cut(tmp_path / "ma.png", 120), _synthetic_cut(tmp_path / "mb.png", 340)]
        assert c.post("/cuts/import", json={"files": files}, headers=AUTH).status_code == 200
        mask_path = proj / "cuts" / "mask.png"
        Image.new("L", (64, 64), 255).save(mask_path)
        bad = c.post(
            "/jobs",
            json={
                "pluginId": plugin.id,
                "gap": ["c001", "c002"],
                "input": {
                    "cut_a": "cuts/c001.png",
                    "cut_b": "cuts/c002.png",
                    "base": "cuts/c001.png",
                    "mask": "cuts/mask.png",
                },
                "settings": {},
            },
            headers=AUTH,
        )
        assert bad.status_code == 400


@pytest.mark.live_ai
@pytest.mark.parametrize("name", LIVE_GENERATE_AGENTS)
def test_live_agent_generates_candidate(name: str, tmp_path: Path) -> None:
    wanted = {n.strip() for n in os.environ.get("KOMADIRECTOR_ACP_LIVE", "").split(",") if n.strip()}
    if os.environ.get("KOMADIRECTOR_LIVE_AI") != "1" or name not in wanted:
        pytest.skip(f"set KOMADIRECTOR_LIVE_AI=1 and KOMADIRECTOR_ACP_LIVE={name} to run live generation")
    plugin = next(p for p in komadirector_acp.generate_presets() if p.name == name)
    started = time.monotonic()
    info, record = _generate_job_through_api(plugin, tmp_path, timeout=300.0, count=1)
    elapsed = time.monotonic() - started
    print(f"\n{plugin.id}: {info['state']} in {elapsed:.1f} s, model {info['model']!r}")
    assert info["state"] == "succeeded", info["error"]
    assert len(info["outputs"]) == 1
    assert record["data"]["seed_reproducibility"] == "not-supported"
    assert str(record["model"]).startswith("acp:")
