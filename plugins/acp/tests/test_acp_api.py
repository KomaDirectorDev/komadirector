"""`prompt.acp-*` through the core API: a prompt job for a gap, its run record, and the live check.

The live test (`live_ai`) runs only the agents the owner allows: agy, Claude Code and Codex. Run it with
`KOMADIRECTOR_LIVE_AI=1` and `KOMADIRECTOR_ACP_LIVE=<agy|claude-code|codex>[,...]`; each agent uses its own
login on this machine.
"""

from __future__ import annotations

import os
import sys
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
from komadirector_acp import AcpPrompt

AGENT = Path(__file__).with_name("scripted_agent.py")
AUTH = {"Authorization": "Bearer t"}
LIVE_AGENTS = ("agy", "claude-code", "codex")


def _cut(path: Path, figure_x: int) -> str:
    """A simple self-made cut: a stick figure on a plain room background."""
    image = Image.new("RGB", (480, 320), (236, 230, 214))
    draw = ImageDraw.Draw(image)
    draw.rectangle((380, 60, 440, 300), outline=(90, 60, 30), width=6)  # a door
    draw.ellipse((figure_x - 20, 90, figure_x + 20, 130), outline=(0, 0, 0), width=4)
    draw.line((figure_x, 130, figure_x, 220), fill=(0, 0, 0), width=4)
    draw.line((figure_x, 220, figure_x - 25, 300), fill=(0, 0, 0), width=4)
    draw.line((figure_x, 220, figure_x + 25, 300), fill=(0, 0, 0), width=4)
    draw.line((figure_x, 150, figure_x + 45, 170), fill=(0, 0, 0), width=4)
    image.save(path)
    return str(path)


def prompt_job_through_api(
    plugin: AcpPrompt, tmp_path: Path, timeout: float
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Creates a project with two cuts, runs the plugin for their gap, returns the job and its run record."""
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
        files = [_cut(tmp_path / "a.png", 120), _cut(tmp_path / "b.png", 340)]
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
                    "intent": {"description": "The man walks to the door and reaches for the handle."},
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


def test_core_api_runs_a_prompt_job_and_records_the_agent(tmp_path: Path) -> None:
    plugin = komadirector_acp.custom([sys.executable, str(AGENT), "ok"])
    info, record = prompt_job_through_api(plugin, tmp_path, timeout=60)
    assert info["state"] == "succeeded", info["error"]
    assert info["data"]["prompt"] == "images 2 image/jpeg image/jpeg; mcp 0; cwd empty"
    assert [s["at"] for s in info["data"]["steps"]] == [0.3, 0.8]
    assert info["model"] == "acp:scripted-agent@1.2.3 model=fake-model-1"
    assert record["model"] == info["model"]
    assert record["data"]["agent"]["name"] == "scripted-agent"
    # The command is not a setting, so nothing in the run record says which program ran.
    assert set(record["settings"]) == {"send_images", "timeout_sec", "retries"}


@pytest.mark.live_ai
@pytest.mark.parametrize("name", LIVE_AGENTS)
def test_live_agent_drafts_prompt_and_steps(name: str, tmp_path: Path) -> None:
    wanted = {n.strip() for n in os.environ.get("KOMADIRECTOR_ACP_LIVE", "").split(",") if n.strip()}
    if os.environ.get("KOMADIRECTOR_LIVE_AI") != "1" or name not in wanted:
        pytest.skip(f"set KOMADIRECTOR_LIVE_AI=1 and KOMADIRECTOR_ACP_LIVE={name} to ask the live agent")
    plugin = next(p for p in komadirector_acp.presets() if p.name == name)
    started = time.monotonic()
    info, record = prompt_job_through_api(plugin, tmp_path, timeout=300)
    elapsed = time.monotonic() - started
    print(f"\n{plugin.id}: {info['state']} in {elapsed:.1f} s, model {info['model']!r}")
    print(f"data: {info['data']}")
    assert info["state"] == "succeeded", info["error"]
    assert info["data"]["prompt"]
    assert info["data"]["steps"], "the agent proposed no steps"
    assert str(record["model"]).startswith("acp:")
