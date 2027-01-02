"""Tests for ``komadirector-gemini`` (``generate.gemini``)."""

from __future__ import annotations

import base64
import io
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from komadirector import plugins as pl
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import CoreState
from komadirector.connections import SECRET_ENV
from PIL import Image
from pydantic import ValidationError

from komadirector_gemini import (
    GeminiGenerate,
    GeminiGenerateSettings,
    pick_aspect_ratio,
    plugins,
    reproducibility,
)
from komadirector_gemini.generate import SEED_REPRODUCIBILITY


def _png_bytes(color: tuple[int, int, int], size: tuple[int, int] = (32, 48)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _save_cut(path: Path, color: tuple[int, int, int], size: tuple[int, int] = (64, 96)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, format="PNG")
    return path


def _gemini_response(color: tuple[int, int, int]) -> dict[str, Any]:
    encoded = base64.b64encode(_png_bytes(color)).decode("ascii")
    return {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {"inlineData": {"mimeType": "image/png", "data": encoded}},
                    ]
                },
                "finishReason": "STOP",
            }
        ]
    }


def test_plugin_contract_and_schema() -> None:
    plugin, _ = plugins()
    checked = pl.check_plugin(plugin)
    assert checked.id == "generate.gemini"
    assert checked.role is pl.Role.GENERATE
    assert {"two_references", "mask", "img2img"} <= checked.capabilities
    assert "route_cut" in checked.capabilities  # a bridging still for cut gaps

    schema = pl.settings_schema(checked)
    assert schema["properties"]["api_key_env"][pl.SCHEMA_EXTENSION] == "env-var"
    defaults = pl.default_settings(checked)
    assert defaults is not None
    assert defaults["api_key_env"] == "GEMINI_API_KEY"
    assert defaults["model"] == "gemini-2.5-flash-image"


def test_health_reflects_api_key_env(monkeypatch: pytest.MonkeyPatch) -> None:
    plugin = GeminiGenerate()
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    unavail = plugin.health()
    assert unavail.status is pl.HealthStatus.UNAVAILABLE
    assert "GEMINI_API_KEY" in unavail.message

    monkeypatch.setenv("GEMINI_API_KEY", "test-secret")
    assert plugin.health() == pl.Health.ok("GEMINI_API_KEY is set")


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        ((1000, 1000), "1:1"),
        ((1080, 1920), "9:16"),
        ((1920, 1080), "16:9"),
        ((2000, 3000), "2:3"),
        ((1200, 900), "4:3"),
        ((2100, 900), "21:9"),
    ],
)
def test_pick_aspect_ratio(size: tuple[int, int], expected: str) -> None:
    assert pick_aspect_ratio(size[0], size[1]) == expected


def test_missing_api_key_fails_before_http(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={})

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    plugin = GeminiGenerate(transport=httpx.MockTransport(handler))
    out = tmp_path / "out"
    out.mkdir()
    job = pl.Job(
        id="j1",
        input=pl.GenerateInput(
            cut_a=_save_cut(tmp_path / "a.png", (200, 10, 10)),
            cut_b=_save_cut(tmp_path / "b.png", (10, 10, 200)),
        ),
        output_dir=out,
        seed=7,
    )
    res = plugin.run(job, GeminiGenerateSettings(), pl.Progress())
    assert not res.ok and res.error is not None and "GEMINI_API_KEY" in res.error
    assert not called


def test_multi_reference_generation_and_mask_support(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CUSTOM_GEMINI_KEY", "super-secret-value")
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-goog-api-key"] == "super-secret-value"
        assert "super-secret-value" not in str(request.url)
        body = json.loads(request.content.decode("utf-8"))
        captured.append({"url": str(request.url), "body": body})
        idx = len(captured)
        return httpx.Response(200, json=_gemini_response((30 * idx, 60, 200)))

    plugin = GeminiGenerate(transport=httpx.MockTransport(handler))
    cut_a = _save_cut(tmp_path / "a.png", (255, 0, 0), size=(200, 300))
    cut_b = _save_cut(tmp_path / "b.png", (0, 0, 255), size=(200, 300))
    out_dir = tmp_path / "out1"
    out_dir.mkdir()
    reports: list[tuple[float, str]] = []
    job = pl.Job(
        id="j-gen",
        input=pl.GenerateInput(
            cut_a=cut_a,
            cut_b=cut_b,
            prompt="character turns toward the window",
            negative_prompt="speech bubble, watermark",
            count=3,
        ),
        output_dir=out_dir,
        seed=100,
    )
    res = plugin.run(
        job,
        GeminiGenerateSettings(api_key_env="CUSTOM_GEMINI_KEY"),
        pl.Progress(lambda f, m: reports.append((f, m))),
    )
    assert res.ok, res.error
    assert res.seed == 100
    assert res.model == "gemini:gemini-2.5-flash-image"
    assert [p.name for p in res.outputs] == ["cand_01.png", "cand_02.png", "cand_03.png"]
    assert all(p.is_file() for p in res.outputs)
    assert reports[-1] == (1.0, "candidate 3/3")
    assert len(captured) == 3

    first_body = captured[0]["body"]
    assert first_body["generationConfig"]["imageConfig"] == {"aspectRatio": "2:3"}  # omits imageSize on 2.5
    assert [c["body"]["generationConfig"]["seed"] for c in captured] == [100, 101, 102]
    parts = first_body["contents"][0]["parts"]
    assert len([p for p in parts if "inlineData" in p]) == 2
    assert "character turns toward the window" in parts[0]["text"]
    assert "speech bubble, watermark" in parts[0]["text"]

    # Gemini 3 + mask + base sends imageSize and 4 image parts.
    base = _save_cut(tmp_path / "base.png", (50, 50, 50), size=(200, 300))
    mask = _save_cut(tmp_path / "mask.png", (255, 255, 255), size=(200, 300))
    out_dir2 = tmp_path / "out2"
    out_dir2.mkdir()
    masked_job = pl.Job(
        id="j-mask",
        input=pl.GenerateInput(cut_a=cut_a, cut_b=cut_b, base=base, mask=mask, count=1),
        output_dir=out_dir2,
        seed=5,
    )
    res2 = plugin.run(
        masked_job,
        GeminiGenerateSettings(
            api_key_env="CUSTOM_GEMINI_KEY",
            model="gemini-3.1-flash-image-preview",
            image_size="2K",
        ),
        pl.Progress(),
    )
    assert res2.ok
    masked_body = captured[-1]["body"]
    assert masked_body["generationConfig"]["imageConfig"] == {"aspectRatio": "2:3", "imageSize": "2K"}
    assert len([p for p in masked_body["contents"][0]["parts"] if "inlineData" in p]) == 4


OTHER_CREDENTIALS = sorted(set(SECRET_ENV) - {"GEMINI_API_KEY"})


@pytest.mark.parametrize("name", [*OTHER_CREDENTIALS, OTHER_CREDENTIALS[0].lower()])
def test_another_credential_of_the_app_is_never_the_gemini_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    """Whoever wrote the name (a saved run, the assistant, the user): the job is refused before it is
    queued, nothing is sent, and no value is in the answer or the log."""
    caplog.set_level("DEBUG")
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json=_gemini_response((1, 2, 3)))

    registry = pl.PluginRegistry()
    registry.load_builtin([lambda: GeminiGenerate(transport=httpx.MockTransport(handler))])
    state = CoreState(plugins=registry)
    state.require_opening = False
    auth = {"Authorization": "Bearer t"}
    app = create_app(ApiConfig(token="t", allowed_hosts=["testserver"]), state)
    with TestClient(app, headers=auth) as c:
        monkeypatch.setenv(name, "value-of-another-credential")
        created = c.post("/project/create", json={"folder": str(tmp_path / "proj")})
        assert created.status_code == 200
        files = [str(_save_cut(tmp_path / f"{i}.png", (40 * i, 80, 120))) for i in (1, 2)]
        assert c.post("/cuts/import", json={"files": files}).status_code == 200
        job = {
            "pluginId": "generate.gemini",
            "input": {"cut_a": "cuts/c001.png", "cut_b": "cuts/c002.png"},
            "settings": {"api_key_env": name},
        }
        refused = c.post("/jobs", json=job)
        assert refused.status_code == 400, refused.text
        assert "another credential" in refused.text and name in refused.text
        assert c.get("/jobs").json()["jobs"] == [] and sent == []
        assert "value-of-another-credential" not in refused.text + caplog.text


@pytest.mark.parametrize("name", ["GEMINI_API_KEY", "gemini_api_key", "MY_GEMINI_KEY", "KOMADIRECTOR_TOKENS"])
def test_a_name_of_the_users_own_is_kept(name: str) -> None:
    assert GeminiGenerateSettings(api_key_env=name).api_key_env == name


def test_errors_are_sanitized_and_cancellation_stops_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "leak-check-secret")
    cut_a = _save_cut(tmp_path / "a.png", (200, 0, 0))
    cut_b = _save_cut(tmp_path / "b.png", (0, 200, 0))

    # 1. HTTP error sanitizes secret.
    def err_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "bad key leak-check-secret"}})

    out1 = tmp_path / "e1"
    out1.mkdir()
    res1 = GeminiGenerate(transport=httpx.MockTransport(err_handler)).run(
        pl.Job(id="e1", input=pl.GenerateInput(cut_a=cut_a, cut_b=cut_b), output_dir=out1, seed=1),
        GeminiGenerateSettings(),
        pl.Progress(),
    )
    assert not res1.ok and res1.error is not None
    assert "401" in res1.error and "leak-check-secret" not in res1.error and "[REDACTED]" in res1.error

    # 2. Safety block without image fails cleanly.
    def blocked_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"promptFeedback": {"blockReason": "SAFETY"}})

    out2 = tmp_path / "e2"
    out2.mkdir()
    res2 = GeminiGenerate(transport=httpx.MockTransport(blocked_handler)).run(
        pl.Job(id="e2", input=pl.GenerateInput(cut_a=cut_a, cut_b=cut_b), output_dir=out2, seed=1),
        GeminiGenerateSettings(),
        pl.Progress(),
    )
    assert not res2.ok and res2.error is not None and "SAFETY" in res2.error

    # 3. Cancellation stops batch before remaining candidates.
    cancel = threading.Event()
    calls = 0

    def cancel_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        cancel.set()
        return httpx.Response(200, json=_gemini_response((10, 20, 30)))

    out3 = tmp_path / "e3"
    out3.mkdir()
    with pytest.raises(pl.Cancelled):
        GeminiGenerate(transport=httpx.MockTransport(cancel_handler)).run(
            pl.Job(
                id="e3",
                input=pl.GenerateInput(cut_a=cut_a, cut_b=cut_b, count=4),
                output_dir=out3,
                seed=1,
            ),
            GeminiGenerateSettings(),
            pl.Progress(cancel_event=cancel),
        )
    assert calls == 1


def _job(tmp_path: Path, name: str, **inputs: Any) -> pl.Job:
    out = tmp_path / name
    out.mkdir()
    cut_a = _save_cut(tmp_path / "a.png", (200, 0, 0))
    cut_b = _save_cut(tmp_path / "b.png", (0, 200, 0))
    return pl.Job(id=name, input=pl.GenerateInput(cut_a=cut_a, cut_b=cut_b, **inputs), output_dir=out, seed=3)


def test_endpoint_is_not_a_setting() -> None:
    """A run record from someone else's project must not be able to redirect the API key."""
    checked = pl.check_plugin(GeminiGenerate())
    assert "endpoint" not in pl.settings_schema(checked)["properties"]
    with pytest.raises(ValidationError):
        pl.validate_settings(checked, {"endpoint": "https://attacker.example/v1beta"})


def test_transient_errors_are_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    responses = [
        httpx.Response(429, headers={"retry-after": "0"}, json={"error": {"message": "slow down"}}),
        httpx.Response(503, json={"error": {"message": "busy"}}),
        httpx.Response(200, json=_gemini_response((1, 2, 3))),
    ]
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return responses.pop(0)

    plugin = GeminiGenerate(transport=httpx.MockTransport(handler), retry_delay_sec=0)
    res = plugin.run(_job(tmp_path, "retry"), GeminiGenerateSettings(), pl.Progress())
    assert res.ok, res.error
    assert calls == 3

    # Retries run out: the last error is reported.
    def always_busy(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"message": "busy"}})

    plugin = GeminiGenerate(transport=httpx.MockTransport(always_busy), retry_delay_sec=0)
    res = plugin.run(_job(tmp_path, "busy"), GeminiGenerateSettings(max_retries=1), pl.Progress())
    assert not res.ok and res.error is not None and "503" in res.error


def test_partial_batch_keeps_generated_candidates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls <= 2:
            return httpx.Response(200, json=_gemini_response((calls, 0, 0)))
        return httpx.Response(200, json={"promptFeedback": {"blockReason": "SAFETY"}})

    plugin = GeminiGenerate(transport=httpx.MockTransport(handler), retry_delay_sec=0)
    res = plugin.run(_job(tmp_path, "partial", count=4), GeminiGenerateSettings(), pl.Progress())
    assert res.ok, res.error
    assert [p.name for p in res.outputs] == ["cand_01.png", "cand_02.png"]
    assert res.data["candidate_count"] == 2 and res.data["requested_count"] == 4
    assert "SAFETY" in str(res.data["partial_error"])
    assert calls == 3  # stops at the first failing candidate


def test_base_without_mask_and_mask_alpha(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=_gemini_response((9, 9, 9)))

    plugin = GeminiGenerate(transport=httpx.MockTransport(handler), retry_delay_sec=0)
    base = _save_cut(tmp_path / "base.png", (50, 50, 50))

    # img2img: a base alone is sent as a third image with its own instruction.
    res = plugin.run(_job(tmp_path, "img2img", base=base), GeminiGenerateSettings(), pl.Progress())
    assert res.ok, res.error
    parts = bodies[-1]["contents"][0]["parts"]
    assert len([p for p in parts if "inlineData" in p]) == 3
    assert "starting point" in parts[0]["text"]

    # A mask without a base is refused before any request.
    sent = len(bodies)
    res = plugin.run(_job(tmp_path, "nobase", mask=base), GeminiGenerateSettings(), pl.Progress())
    assert not res.ok and res.error is not None and "base" in res.error
    assert len(bodies) == sent

    # A fully transparent mask means "keep everything": it must arrive black, not white.
    mask = tmp_path / "mask.png"
    Image.new("RGBA", (64, 96), (255, 255, 255, 0)).save(mask)
    res = plugin.run(_job(tmp_path, "masked", base=base, mask=mask), GeminiGenerateSettings(), pl.Progress())
    assert res.ok, res.error
    sent_mask = bodies[-1]["contents"][0]["parts"][4]["inlineData"]["data"]
    with Image.open(io.BytesIO(base64.b64decode(sent_mask))) as m:
        assert m.mode == "L" and m.getextrema() == (0, 0)


def test_malformed_image_data_fails_cleanly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k")

    def handler(request: httpx.Request) -> httpx.Response:
        bad = {"candidates": [{"content": {"parts": [{"inlineData": {"data": "@@not-base64@@"}}]}}]}
        return httpx.Response(200, json=bad)

    plugin = GeminiGenerate(transport=httpx.MockTransport(handler), retry_delay_sec=0)
    res = plugin.run(_job(tmp_path, "bad64"), GeminiGenerateSettings(), pl.Progress())
    assert not res.ok and res.error is not None and "invalid image data" in res.error


def test_core_api_generates_and_chooses_for_three_cut_pairs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-api-key")
    http_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(200, json=_gemini_response((120, 140, 160)))

    registry = pl.PluginRegistry()
    registry.load_builtin([lambda: GeminiGenerate(transport=httpx.MockTransport(handler))])
    assert registry.problems == []

    auth = {"Authorization": "Bearer t"}
    app = create_app(ApiConfig(token="t", allowed_hosts=["testserver"]), CoreState(plugins=registry))
    with TestClient(app) as c:
        proj = tmp_path / "proj"
        # The app refuses a change that names no project opening (428): name none, then the opened one.
        c.headers["X-Project-Opening"] = "none"
        created = c.post("/project/create", json={"folder": str(proj)}, headers=auth)
        assert created.status_code == 200
        c.headers["X-Project-Opening"] = created.json()["opening"]
        cut_files = [str(_save_cut(tmp_path / f"cut_{i}.png", (40 * i, 80, 120))) for i in range(1, 5)]
        assert c.post("/cuts/import", json={"files": cut_files}, headers=auth).status_code == 200

        pairs = [("c001", "c002"), ("c002", "c003"), ("c003", "c004")]
        for after_id, before_id in pairs:
            sub = c.post(
                "/jobs",
                json={
                    "pluginId": "generate.gemini",
                    "gap": [after_id, before_id],
                    "input": {
                        "cut_a": f"cuts/{after_id}.png",
                        "cut_b": f"cuts/{before_id}.png",
                        "prompt": "clean manga bridge frame",
                        "count": 2,
                    },
                    "seed": 42,
                },
                headers=auth,
            )
            assert sub.status_code == 200, sub.text
            job_id = sub.json()["id"]
            deadline = time.monotonic() + 10
            while True:
                info = c.get(f"/jobs/{job_id}", headers=auth).json()
                if info["state"] in ("succeeded", "failed", "cancelled"):
                    assert info["state"] == "succeeded", info["error"]
                    break
                assert time.monotonic() < deadline
                time.sleep(0.01)
            chosen_path = info["outputs"][0]
            ch = c.put(
                f"/gaps/{after_id}/{before_id}/chosen",
                json={"chosen": [chosen_path]},
                headers=auth,
            )
            assert ch.status_code == 200, ch.text

        project = c.get("/project", headers=auth).json()["project"]
        assert len(project["gaps"]) == 3
        assert all(len(g["chosen"]) == 1 and len(g["runs"]) == 1 for g in project["gaps"])
        assert http_calls == 6  # 3 gaps * 2 candidates

        # Cache hit on identical first-pair seed avoids HTTP call.
        cached = c.post(
            "/jobs",
            json={
                "pluginId": "generate.gemini",
                "gap": ["c001", "c002"],
                "input": {
                    "cut_a": "cuts/c001.png",
                    "cut_b": "cuts/c002.png",
                    "prompt": "clean manga bridge frame",
                    "count": 2,
                },
                "seed": 42,
            },
            headers=auth,
        ).json()
        assert cached["cachedFrom"] is not None
        assert http_calls == 6


@pytest.mark.live_ai
def test_live_gemini_three_cut_pairs(tmp_path: Path) -> None:
    if os.environ.get("KOMADIRECTOR_LIVE_AI") != "1" or not os.environ.get("GEMINI_API_KEY"):
        pytest.skip("set KOMADIRECTOR_LIVE_AI=1 and GEMINI_API_KEY to run live Gemini generation test")
    plugin = GeminiGenerate()
    cuts = [_save_cut(tmp_path / f"cut_{i}.png", (40 * i, 60 * i, 120), size=(256, 384)) for i in range(1, 5)]
    for idx in range(3):
        out = tmp_path / f"live_{idx}"
        out.mkdir()
        res = plugin.run(
            pl.Job(
                id=f"live-{idx}",
                input=pl.GenerateInput(
                    cut_a=cuts[idx],
                    cut_b=cuts[idx + 1],
                    prompt="monochrome manga panel bridging the scene smoothly",
                    count=1,
                ),
                output_dir=out,
                seed=77 + idx,
            ),
            GeminiGenerateSettings(),
            pl.Progress(),
        )
        assert res.ok, res.error
        assert len(res.outputs) == 1 and res.outputs[0].is_file()


def test_cancel_interrupts_a_request_in_flight(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """a cancel is honoured while the HTTP request is still pending, not after timeout_sec."""
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    release = threading.Event()
    started = threading.Event()

    def slow_handler(request: httpx.Request) -> httpx.Response:
        started.set()
        release.wait(10)
        return httpx.Response(200, json=_gemini_response((1, 2, 3)))

    cancel = threading.Event()

    def cancel_when_started() -> None:
        started.wait(5)
        cancel.set()

    threading.Thread(target=cancel_when_started, daemon=True).start()
    cut_a = _save_cut(tmp_path / "a.png", (200, 0, 0))
    cut_b = _save_cut(tmp_path / "b.png", (0, 200, 0))
    out = tmp_path / "inflight"
    out.mkdir()
    began = time.monotonic()
    try:
        with pytest.raises(pl.Cancelled):
            GeminiGenerate(transport=httpx.MockTransport(slow_handler)).run(
                pl.Job(id="x", input=pl.GenerateInput(cut_a=cut_a, cut_b=cut_b), output_dir=out, seed=1),
                GeminiGenerateSettings(),
                pl.Progress(cancel_event=cancel),
            )
        assert time.monotonic() - began < 5
    finally:
        release.set()


def test_intent_timing_and_extra_images_are_sent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json=_gemini_response((1, 2, 3)))

    plugin = GeminiGenerate(transport=httpx.MockTransport(handler))
    assert {"intent", "key_timing", "references"} <= plugin.capabilities
    cut = _save_cut(tmp_path / "a.png", (255, 0, 0))
    out = tmp_path / "out"
    out.mkdir()
    job = pl.Job(
        id="j",
        input=pl.GenerateInput(
            cut_a=cut,
            cut_b=cut,
            intent=pl.Intent(description="she turns", camera="zoom in", avoid=("bubble",)),
            timing=pl.KeyTiming(time_sec=1, prev_time_sec=0, next_time_sec=4),
            references=(cut,),
            sketch=cut,
            neighbor_after=cut,
        ),
        output_dir=out,
        seed=1,
    )
    assert plugin.run(job, GeminiGenerateSettings(), pl.Progress()).ok
    parts = captured[0]["contents"][0]["parts"]
    text = parts[0]["text"]
    assert "she turns" in text and "Camera: zoom in" in text and "25%" in text and "sketch" in text
    assert len([p for p in parts if "inlineData" in p]) == 5  # A, B, reference, sketch, key after B


def test_preview_values_are_declared_in_the_schema() -> None:
    """a preview shrinks the upload and keeps the model, so the look stays comparable."""
    from komadirector.stages import preview_overrides

    assert preview_overrides(GeminiGenerate()) == {"image_size": "1K", "max_input_side": 768}


# ------------------------------------------------------------------ reproducibility


def test_run_records_reported_model_version_and_seed_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    versions = iter(["gemini-2.5-flash-image-001", None, "gemini-2.5-flash-image-001"])

    def handler(request: httpx.Request) -> httpx.Response:
        body = _gemini_response((1, 2, 3))
        version = next(versions)
        if version is not None:
            body["modelVersion"] = version
        return httpx.Response(200, json=body)

    plugin = GeminiGenerate(transport=httpx.MockTransport(handler))
    res = plugin.run(_job(tmp_path, "versions", count=3), GeminiGenerateSettings(), pl.Progress())
    assert res.ok, res.error
    assert res.data["model_versions"] == ["gemini-2.5-flash-image-001"]
    assert res.data["seed_reproducibility"] == SEED_REPRODUCIBILITY
    assert res.model == "gemini:gemini-2.5-flash-image"

    # A service that reports no version leaves the field out rather than guessing one.
    plain = GeminiGenerate(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=_gemini_response((4, 5, 6))))
    )
    res2 = plain.run(_job(tmp_path, "noversion"), GeminiGenerateSettings(), pl.Progress())
    assert res2.ok and "model_versions" not in res2.data
    assert res2.data["seed_reproducibility"] == SEED_REPRODUCIBILITY


@pytest.mark.parametrize(("same_bytes", "verdict"), [(True, "byte-identical"), (False, "not-byte-identical")])
def test_seed_reproducibility_measurement_counts_identical_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, same_bytes: bool, verdict: str
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    seeds: list[int] = []
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        seeds.append(json.loads(request.content)["generationConfig"]["seed"])
        # Runs 1, 2 and 4 return the same picture; 3 and 5 differ unless same_bytes.
        color = (9, 9, 9) if same_bytes or calls in (1, 2, 4) else (calls, 0, 0)
        return httpx.Response(200, json=_gemini_response(color) | {"modelVersion": "m-001"})

    cut_a, cut_b = reproducibility.draw_sample_cuts(tmp_path / "inputs")
    result = reproducibility.measure(
        cut_a,
        cut_b,
        work_dir=tmp_path / "outputs",
        seed=77,
        plugin=GeminiGenerate(transport=httpx.MockTransport(handler)),
    )
    assert seeds == [77] * 5
    assert result.runs == result.succeeded == 5
    assert result.identical_files == (5 if same_bytes else 3)
    assert result.identical_pixels == result.identical_files
    assert result.distinct_files == (1 if same_bytes else 3)
    assert result.verdict == verdict
    assert all(o.model_versions == ["m-001"] for o in result.outcomes)


def test_seed_reproducibility_measurement_cli_needs_api_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    assert reproducibility.main(["--out", str(tmp_path / "r.json")]) == 2
    assert "GEMINI_API_KEY" in capsys.readouterr().err
    assert not (tmp_path / "r.json").exists()


def test_seed_reproducibility_measurement_reports_failed_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    plugin = GeminiGenerate(
        transport=httpx.MockTransport(lambda r: httpx.Response(400, json={"error": {"message": "bad"}})),
        retry_delay_sec=0,
    )
    cut_a, cut_b = reproducibility.draw_sample_cuts(tmp_path / "inputs")
    result = reproducibility.measure(cut_a, cut_b, work_dir=tmp_path / "outputs", runs=2, plugin=plugin)
    assert result.succeeded == 0 and result.verdict == "incomplete"
    assert all(not o.ok and o.error and "bad" in o.error for o in result.outcomes)


def test_seed_reproducibility_measurement_cli_writes_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json=_gemini_response((7, 7, 7))))
    monkeypatch.setattr(reproducibility, "GeminiGenerate", lambda: GeminiGenerate(transport=transport))
    out = tmp_path / "r.json"
    assert reproducibility.main(["--runs", "3", "--seed", "5", "--out", str(out)]) == 0
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved["runs"] == 3 and saved["seed"] == 5 and saved["verdict"] == "byte-identical"
    assert saved["method"] == reproducibility.METHOD and saved["measured_at"]
    assert "3/3 runs succeeded" in capsys.readouterr().out
