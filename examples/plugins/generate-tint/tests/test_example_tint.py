"""Contract, unit and Core API tests for the generate-tint example plugin."""

from __future__ import annotations

import threading
import time
import tomllib
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient
from komadirector import plugins as pl
from komadirector.api import ApiConfig, create_app
from komadirector.api.state import CoreState
from komadirector_fake.sample import draw_page
from PIL import Image
from pydantic import ValidationError

from komadirector_example_tint import ExampleTint, TintSettings, plugins

TOKEN = "example-test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def _run(
    plugin: ExampleTint,
    job_input: pl.GenerateInput,
    out_dir: Path,
    *,
    seed: int = 1,
    **settings: Any,
) -> pl.Result:
    out_dir.mkdir(parents=True, exist_ok=True)
    checked = pl.check_plugin(plugin)
    job = pl.Job(id="test-job", input=job_input, output_dir=out_dir, seed=seed)
    validated = pl.validate_settings(checked, settings)
    return checked.run(job, validated, pl.Progress())


@pytest.fixture
def cut_pair(tmp_path: Path) -> tuple[Path, Path]:
    cut_a = tmp_path / "a.png"
    cut_b = tmp_path / "b.png"
    Image.new("RGB", (80, 60), (210, 40, 40)).save(cut_a)
    Image.new("RGB", (80, 60), (40, 40, 210)).save(cut_b)
    return cut_a, cut_b


def test_contract_schema_and_entry_point_metadata() -> None:
    plugin = pl.check_plugin(plugins()[0])
    assert plugin.id == "generate.example-tint"
    assert plugin.role is pl.Role.GENERATE
    assert plugin.health().status is pl.HealthStatus.OK
    assert pl.default_settings(plugin) == {
        "tint_strength": 0.25,
        "max_side": 0,
        "api_key_env": None,
    }

    schema = pl.settings_schema(plugin)
    props = schema["properties"]
    assert props["max_side"]["x-komadirector-preview"] == 128
    # EnvVarName adds x-komadirector: env-var inside the string branch of optional union
    api_key_schema = props["api_key_env"]
    assert any(branch.get("x-komadirector") == "env-var" for branch in api_key_schema["anyOf"])

    with pytest.raises(ValidationError):
        pl.validate_settings(plugin, {"unknown_field": 123})

    pyproject_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
    pyproject = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    ep_group = pyproject["project"]["entry-points"]["komadirector.plugins"]
    assert ep_group == {"example_tint": "komadirector_example_tint:plugins"}


def test_deterministic_seeded_generation_and_timing(cut_pair: tuple[Path, Path], tmp_path: Path) -> None:
    cut_a, cut_b = cut_pair
    intent = pl.Intent(description="camera pans right", avoid=("watermark",))
    early_timing = pl.KeyTiming(time_sec=1.0, prev_time_sec=0.0, next_time_sec=4.0)
    late_timing = pl.KeyTiming(time_sec=3.0, prev_time_sec=0.0, next_time_sec=4.0)

    gen = pl.GenerateInput(cut_a=cut_a, cut_b=cut_b, count=2, intent=intent, timing=early_timing)
    first = _run(ExampleTint(), gen, tmp_path / "run1", seed=7)
    again = _run(ExampleTint(), gen, tmp_path / "run2", seed=7)
    other = _run(ExampleTint(), gen, tmp_path / "run3", seed=8)
    late = _run(
        ExampleTint(),
        gen.model_copy(update={"timing": late_timing}),
        tmp_path / "run4",
        seed=7,
    )

    assert first.ok and again.ok and other.ok and late.ok
    assert first.seed == 7 and first.model == "generate.example-tint@0.1.0"
    assert [p.read_bytes() for p in first.outputs] == [p.read_bytes() for p in again.outputs]
    assert first.outputs[0].read_bytes() != other.outputs[0].read_bytes()
    first_data = cast(dict[str, Any], first.data)
    late_data = cast(dict[str, Any], late.data)
    assert late_data["weights"][0] > first_data["weights"][0]
    assert "camera pans right" in first_data["intent"]


def test_mask_preserves_unmasked_pixels_and_preview_resizes(
    cut_pair: tuple[Path, Path], tmp_path: Path
) -> None:
    cut_a, cut_b = cut_pair
    mask_path = tmp_path / "mask.png"
    mask = Image.new("L", (80, 60), 0)
    mask.paste(255, (0, 0, 40, 60))
    mask.save(mask_path)

    gen = pl.GenerateInput(cut_a=cut_a, cut_b=cut_b, mask=mask_path, base=cut_a, count=1)
    result = _run(ExampleTint(), gen, tmp_path / "masked", seed=3, tint_strength=0.8)
    assert result.ok
    with Image.open(result.outputs[0]) as out_img:
        assert out_img.getpixel((70, 30)) == (210, 40, 40)
        assert out_img.getpixel((10, 30)) != (210, 40, 40)

    preview = _run(ExampleTint(), gen, tmp_path / "preview", seed=3, max_side=32)
    assert preview.ok
    with Image.open(preview.outputs[0]) as out_img:
        assert max(out_img.size) == 32


def test_secret_env_var_health_and_failure(
    cut_pair: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cut_a, cut_b = cut_pair
    monkeypatch.delenv("EXAMPLE_TINT_TOKEN", raising=False)

    gated = ExampleTint(required_env="EXAMPLE_TINT_TOKEN")
    assert gated.health().status is pl.HealthStatus.UNAVAILABLE

    failed = _run(
        ExampleTint(),
        pl.GenerateInput(cut_a=cut_a, cut_b=cut_b),
        tmp_path / "no_secret",
        api_key_env="EXAMPLE_TINT_TOKEN",
    )
    assert not failed.ok
    assert failed.error is not None and "EXAMPLE_TINT_TOKEN" in failed.error

    monkeypatch.setenv("EXAMPLE_TINT_TOKEN", "super-secret-value")
    assert gated.health().status is pl.HealthStatus.OK
    ok_res = _run(
        ExampleTint(),
        pl.GenerateInput(cut_a=cut_a, cut_b=cut_b),
        tmp_path / "with_secret",
        api_key_env="EXAMPLE_TINT_TOKEN",
    )
    assert ok_res.ok


def test_cancellation_raises_cancelled(cut_pair: tuple[Path, Path], tmp_path: Path) -> None:
    cut_a, cut_b = cut_pair
    cancel = threading.Event()
    cancel.set()
    out_dir = tmp_path / "cancel"
    out_dir.mkdir()
    job = pl.Job(id="c", input=pl.GenerateInput(cut_a=cut_a, cut_b=cut_b, count=2), output_dir=out_dir)
    with pytest.raises(pl.Cancelled):
        ExampleTint().run(job, TintSettings(), pl.Progress(cancel_event=cancel))


def test_end_to_end_through_core_api_with_fakes(tmp_path: Path) -> None:
    """Pair the example plugin with komadirector_fake through the real Core HTTP API."""
    registry = pl.discover(builtin=[plugins], entry_points=True, folders=[])
    assert registry.problems == []
    assert "generate.example-tint" in registry
    assert "segment.fake-gutters" in registry

    app = create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state=CoreState(plugins=registry))
    with TestClient(app) as client:
        project_dir = tmp_path / "project"
        # The app refuses a change that names no project opening (428): name none, then the opened one.
        client.headers["X-Project-Opening"] = "none"
        created = client.post("/project/create", json={"folder": str(project_dir)}, headers=AUTH)
        assert created.status_code == 200
        client.headers["X-Project-Opening"] = created.json()["opening"]
        opened = client.post("/project/open", json={"folder": str(project_dir)}, headers=AUTH)
        assert opened.status_code == 200
        client.headers["X-Project-Opening"] = opened.json()["opening"]

        page = tmp_path / "page.png"
        draw_page().save(page)
        assert client.post("/cuts/import", json={"files": [str(page)]}, headers=AUTH).status_code == 200

        def run_job(plugin_id: str, job_input: dict[str, Any], **extra: Any) -> dict[str, Any]:
            submitted = client.post(
                "/jobs",
                json={"pluginId": plugin_id, "input": job_input, **extra},
                headers=AUTH,
            ).json()
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                info: dict[str, Any] = client.get(f"/jobs/{submitted['id']}", headers=AUTH).json()
                if info["state"] in ("succeeded", "failed", "cancelled"):
                    assert info["state"] == "succeeded", info["error"]
                    return info
                time.sleep(0.01)
            raise AssertionError("job timed out")

        seg = run_job("segment.fake-gutters", {"page": "cuts/c001.png"})
        client.post(
            "/cuts/import",
            json={"files": [str(project_dir / o) for o in seg["outputs"][:2]]},
            headers=AUTH,
        )
        cuts = [c["src"] for c in client.get("/project", headers=AUTH).json()["project"]["cuts"]]
        cut_a, cut_b = cuts[1], cuts[2]

        gen_input = {"cut_a": cut_a, "cut_b": cut_b, "prompt": "example", "count": 2}
        first = run_job("generate.example-tint", gen_input, seed=42)
        cached = run_job("generate.example-tint", gen_input, seed=42)
        assert len(first["outputs"]) == 2
        assert cached["cachedFrom"] == first["id"]
