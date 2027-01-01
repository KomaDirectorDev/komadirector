"""Contract, unit, process-runner and remote-server tests for evaluate-contrast."""

from __future__ import annotations

import json
import socket
import threading
import time
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest
import uvicorn
from komadirector import plugins as pl
from komadirector.plugins.runners import ProcessPlugin, RemotePlugin, load_manifest
from PIL import Image
from pydantic import ValidationError

from komadirector_example_contrast import ContrastSettings, ExampleContrast, plugins
from komadirector_example_contrast.server import build_app

EXAMPLE_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def images(tmp_path: Path) -> dict[str, Path]:
    paths: dict[str, Path] = {}
    for name, value in (("dark", 20), ("mid", 120), ("bright", 220)):
        path = tmp_path / f"{name}.png"
        Image.new("RGB", (40, 30), (value, value, value)).save(path)
        paths[name] = path
    return paths


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def remote_server() -> Iterator[tuple[str, str]]:
    token = "example-remote-token"
    port = _free_port()
    config = uvicorn.Config(
        build_app(token=token),
        host="127.0.0.1",
        port=port,
        log_level="error",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10.0
    while not server.started:
        assert time.monotonic() < deadline, "remote plugin server failed to start"
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}", token
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_contract_and_entry_point_metadata() -> None:
    plugin = pl.check_plugin(plugins()[0])
    assert plugin.id == "evaluate.example-contrast"
    assert plugin.role is pl.Role.EVALUATE
    assert getattr(plugin, "uses_seed", True) is False
    assert plugin.health().status is pl.HealthStatus.OK
    assert pl.default_settings(plugin) == {"target_weight": 0.5}

    with pytest.raises(ValidationError):
        pl.validate_settings(plugin, {"bogus": 1})

    pyproject = tomllib.loads((EXAMPLE_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    ep_group = pyproject["project"]["entry-points"]["komadirector.plugins"]
    assert ep_group == {"example_contrast": "komadirector_example_contrast:plugins"}


def test_scores_midpoint_and_returns_intent_checklist(images: dict[str, Path], tmp_path: Path) -> None:
    plugin = ExampleContrast()
    intent = pl.Intent(
        description="character steps forward",
        steps=(pl.IntentStep(at=0.5, text="foot lands"),),
        camera="static",
        keep=("jacket",),
        avoid=("blur",),
    )

    good_out = tmp_path / "good"
    good_out.mkdir()
    good = plugin.run(
        pl.Job(
            id="good",
            input=pl.EvaluateInput(
                cut_a=images["dark"],
                cut_b=images["bright"],
                candidate=images["mid"],
                intent=intent,
            ),
            output_dir=good_out,
        ),
        ContrastSettings(),
        pl.Progress(),
    )

    bad_out = tmp_path / "bad"
    bad_out.mkdir()
    bad = plugin.run(
        pl.Job(
            id="bad",
            input=pl.EvaluateInput(
                cut_a=images["dark"],
                cut_b=images["bright"],
                candidate=images["dark"],
            ),
            output_dir=bad_out,
        ),
        ContrastSettings(),
        pl.Progress(),
    )

    assert good.ok and bad.ok
    good_data = cast(dict[str, Any], good.data)
    bad_data = cast(dict[str, Any], bad.data)
    assert good_data[pl.DATA_SCORE] > 0.95 > bad_data[pl.DATA_SCORE]
    assert isinstance(good_data[pl.DATA_COMMENT], str) and good_data[pl.DATA_COMMENT]

    checklist = {item["id"]: item for item in good_data[pl.DATA_CHECKLIST]}
    assert set(checklist) == {"step:0", "camera", "keep:0", "avoid:0"}
    assert all(
        pl.ChecklistResult.model_validate(item).status is pl.ChecklistStatus.UNSURE
        for item in checklist.values()
    )


def test_cancellation_is_honoured(images: dict[str, Path], tmp_path: Path) -> None:
    cancel = threading.Event()
    cancel.set()
    out_dir = tmp_path / "cancel"
    out_dir.mkdir()
    job = pl.Job(
        id="c",
        input=pl.EvaluateInput(cut_a=images["dark"], cut_b=images["bright"], candidate=images["mid"]),
        output_dir=out_dir,
    )
    with pytest.raises(pl.Cancelled):
        ExampleContrast().run(job, ContrastSettings(), pl.Progress(cancel_event=cancel))


def test_process_runner_manifest(images: dict[str, Path], tmp_path: Path) -> None:
    manifest_path = EXAMPLE_ROOT / "manifests" / "process.plugin.json"
    proxy = load_manifest(manifest_path)
    assert isinstance(proxy, ProcessPlugin)
    try:
        assert proxy.health().status is pl.HealthStatus.OK
        assert proxy.network is False  # declared: without it the assistant would treat it as external
        out_dir = tmp_path / "proc_out"
        out_dir.mkdir()
        job = pl.Job(
            id="proc",
            input=pl.EvaluateInput(cut_a=images["dark"], cut_b=images["bright"], candidate=images["mid"]),
            output_dir=out_dir,
        )
        result = proxy.run(job, pl.validate_settings(pl.check_plugin(proxy), {}), pl.Progress())
        assert result.ok
        result_data = cast(dict[str, Any], result.data)
        assert result_data[pl.DATA_SCORE] > 0.95
    finally:
        proxy.close()


def test_remote_runner_with_create_plugin_server(
    remote_server: tuple[str, str],
    images: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url, token = remote_server
    monkeypatch.setenv("MY_EVAL_TOKEN", token)

    manifest_path = tmp_path / "remote.plugin.json"
    manifest_path.write_text(
        json.dumps(
            {
                "id": "evaluate.example-contrast",
                "runner": "remote",
                "url": url,
                "tokenEnv": "MY_EVAL_TOKEN",
                "timeoutSec": 15,
                "pollSec": 0.05,
                "resource": "remote",
            }
        ),
        encoding="utf-8",
    )

    proxy = load_manifest(manifest_path)
    assert isinstance(proxy, RemotePlugin)
    try:
        assert proxy.wire_version == "2"
        assert proxy.health().status is pl.HealthStatus.OK
        out_dir = tmp_path / "remote_out"
        out_dir.mkdir()
        job = pl.Job(
            id="rem",
            input=pl.EvaluateInput(cut_a=images["dark"], cut_b=images["bright"], candidate=images["mid"]),
            output_dir=out_dir,
        )
        result = proxy.run(job, pl.validate_settings(pl.check_plugin(proxy), {}), pl.Progress())
        assert result.ok
        result_data = cast(dict[str, Any], result.data)
        assert result_data[pl.DATA_SCORE] > 0.95
    finally:
        proxy.close()

    # Fail-closed auth: wrong token makes the remote plugin unavailable
    monkeypatch.setenv("MY_EVAL_TOKEN", "wrong-token")
    bad_proxy = load_manifest(manifest_path)
    try:
        assert bad_proxy.health().status is pl.HealthStatus.UNAVAILABLE
    finally:
        bad_proxy.close()
