"""Opt-in live ComfyUI + ACP assistant verification for workflow graph editing.

Deselected by default (`live_ai`). Runs only when BOTH a real ComfyUI server and a real ACP agent
are configured:

    KOMADIRECTOR_LIVE_AI=1 KOMADIRECTOR_COMFYUI_URL=http://127.0.0.1:8188 \
      pytest -m live_ai ../plugins/comfyui/tests/test_workflow_edit_live.py

Optional environment variables:
- `KOMADIRECTOR_ACP_LIVE`: comma-separated agent presets (`agy`, `claude`, `codex`; default: `agy`).
- `KOMADIRECTOR_ACP_AGENT_COMMAND`: custom ACP agent command (JSON array or shell-style line); when
  set, runs that command instead of `KOMADIRECTOR_ACP_LIVE`.

Covers:
- Scenario A: inspect pack & `/object_info`, add a
  built-in node to a project-local copy of `generate.comfyui-i2i`, run a preview generation, and
  revert losslessly while keeping immutable revision snapshots.
- Scenario D: pre-run live validation catches a missing
  model (`MISSING_MODEL`) and a link type mismatch (`TYPE_MISMATCH`) without writing or running a
  broken graph.
"""

from __future__ import annotations

import contextlib
import copy
import json
import os
import shlex
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from komadirector_comfyui import COMFYUI_URL_ENV

pytestmark = pytest.mark.live_ai

TOKEN = "live-workflow-edit-test-token"
LIVE_AGENTS: dict[str, list[str]] = {
    "agy": ["agy", "acp"],
    "claude": ["npx", "-y", "@agentclientprotocol/claude-agent-acp"],
    "codex": ["npx", "-y", "@agentclientprotocol/codex-acp"],
}


def _configured_agent_command() -> list[str]:
    custom = os.environ.get("KOMADIRECTOR_ACP_AGENT_COMMAND", "").strip()
    if custom:
        if custom.startswith("["):
            parsed = json.loads(custom)
            if isinstance(parsed, list) and all(isinstance(x, str) and x for x in parsed):
                return parsed
        return shlex.split(custom)
    raw = os.environ.get("KOMADIRECTOR_ACP_LIVE", "").strip()
    if not raw:
        pytest.skip(
            "set KOMADIRECTOR_ACP_LIVE (e.g. agy, claude, or codex) or KOMADIRECTOR_ACP_AGENT_COMMAND "
            "to run live ACP + ComfyUI workflow-editing tests"
        )
    first = next((part.strip() for part in raw.split(",") if part.strip()), "")
    if first not in LIVE_AGENTS:
        pytest.skip(f"unknown KOMADIRECTOR_ACP_LIVE preset {first!r}; expected one of {sorted(LIVE_AGENTS)}")
    return list(LIVE_AGENTS[first])


def _require_live_env() -> tuple[str, list[str]]:
    url = os.environ.get(COMFYUI_URL_ENV, "").strip()
    if os.environ.get("KOMADIRECTOR_LIVE_AI") != "1" or not url:
        pytest.skip(f"set KOMADIRECTOR_LIVE_AI=1 and {COMFYUI_URL_ENV} to run live ComfyUI + ACP tests")
    command = _configured_agent_command()
    return url, command


class _LiveCore:
    def __init__(self, port: int, project: Path) -> None:
        self.port = port
        self.project = project
        self.http = httpx.Client(
            base_url=f"http://127.0.0.1:{port}",
            headers={"Authorization": f"Bearer {TOKEN}"},
            timeout=60.0,
        )

    def status(self) -> dict[str, Any]:
        r = self.http.get("/assistant/status")
        r.raise_for_status()
        data: dict[str, Any] = r.json()
        return data

    def until_ready(self, timeout: float = 300.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        last: dict[str, Any] = {}
        while time.monotonic() < deadline:
            last = self.status()
            if last.get("state") != "starting":
                return last
            time.sleep(0.5)
        raise AssertionError(f"assistant did not finish starting: {last}")

    def say_and_approve(
        self, text: str, *, timeout: float = 600.0
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Send a user turn and approve any pending app approvals until the turn settles."""
        r = self.http.post("/assistant/prompt", json={"text": text})
        r.raise_for_status()
        deadline = time.monotonic() + timeout
        approved_entries: list[dict[str, Any]] = []
        approved_ids: set[str] = set()
        last: dict[str, Any] = {}
        while time.monotonic() < deadline:
            last = self.status()
            for entry in last.get("entries", []):
                eid = entry.get("id")
                is_pending = entry.get("kind") == "approval" and entry.get("status") == "pending"
                if is_pending and eid not in approved_ids:
                    approved_ids.add(eid)
                    approved_entries.append(entry)
                    resp = self.http.post(
                        f"/assistant/approvals/{eid}",
                        json={"allow": True, "threadInstance": entry["threadInstance"]},
                    )
                    resp.raise_for_status()
            if last.get("state") != "busy":
                return last, approved_entries
            time.sleep(0.5)
        raise AssertionError(f"assistant turn timed out: {last}")

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.http.post("/assistant/stop")
        self.http.close()


@pytest.fixture
def live_session(tmp_path: Path) -> Iterator[tuple[_LiveCore, list[str]]]:
    url, command = _require_live_env()
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "KOMADIRECTOR_TOKEN": TOKEN,
        "KOMADIRECTOR_CONFIG_DIR": str(config_dir),
        COMFYUI_URL_ENV: url,
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "komadirector", "serve"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
        text=True,
    )
    core: _LiveCore | None = None
    try:
        assert proc.stdout is not None
        ready = json.loads(proc.stdout.readline())
        project = tmp_path / "project"
        core = _LiveCore(int(ready["port"]), project)
        core.http.post("/project/create", json={"folder": str(project)}).raise_for_status()

        # Import two synthetic self-made cuts (no third-party artwork).
        cut_paths: list[str] = []
        for idx, color in enumerate([(220, 90, 90), (90, 90, 220)]):
            img_path = tmp_path / f"cut_{idx}.png"
            Image.new("RGB", (512, 512), color).save(img_path)
            cut_paths.append(str(img_path))
        core.http.post("/cuts/import", json={"paths": cut_paths}).raise_for_status()

        # Ensure ComfyUI is actually reachable before starting the ACP agent.
        health = core.http.get("/plugins/generate.comfyui-i2i/health")
        assert health.status_code == 200, health.text
        if health.json().get("status") == "unavailable":
            pytest.skip(f"ComfyUI server at {url} is unavailable: {health.json()}")

        yield core, command
    finally:
        if core is not None:
            core.close()
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_live_scenario_a_add_node_preview_and_revert(live_session: tuple[_LiveCore, list[str]]) -> None:
    """Scenario A: inspect pack & /object_info, add a built-in node, run a preview, and revert."""
    core, command = live_session
    cuts = core.http.get("/project").json()["project"]["cuts"]
    first, second = cuts[0]["id"], cuts[1]["id"]

    start = core.http.post("/assistant/start", json={"command": command, "mode": "manual"})
    assert start.status_code == 200, start.text
    status = core.until_ready()
    assert status["state"] == "ready", status

    prompt = (
        f"For the gap between cut {first} and cut {second}, use only the komadirector MCP tools to perform "
        "Scenario A on plugin generate.comfyui-i2i:\n"
        "1. Call read_workflow_pack and list_workflow_nodes to confirm installed built-in nodes and models.\n"
        "2. Propose a small, valid project-local edit to generate.comfyui-i2i that adds a built-in ComfyUI "
        "node (such as Canny or ImageScale) into the graph, validate it with validate_workflow_edit, and "
        "apply it with apply_workflow_edit.\n"
        "3. Run a 1-candidate preview generation on that gap with generate_candidates (stage='preview', "
        "count=1) using generate.comfyui-i2i.\n"
        "4. Revert generate.comfyui-i2i back to its bundled base pack with revert_workflow_pack "
        "(revision_id=None).\n"
        "Report the revision id created, the preview job result, and confirm the revert."
    )
    final_status, approvals = core.say_and_approve(prompt, timeout=900.0)
    assert final_status["state"] == "ready", final_status

    records = core.http.get("/assistant/records").json()["records"]
    tools_run = [r["tool"] for r in records]
    assert "apply_workflow_edit" in tools_run, records
    assert "revert_workflow_pack" in tools_run, records

    apply_rec = next(r for r in records if r["tool"] == "apply_workflow_edit")
    assert apply_rec.get("afterWorkflowHash"), apply_rec
    assert apply_rec.get("workflowRevision"), apply_rec

    # Core attached a core-computed workflowApproval card on the approval entry.
    assert any(a.get("workflowApproval") is not None for a in approvals), approvals

    # Preview run was submitted and recorded.
    runs = core.http.get("/runs").json()["runs"]
    comfy_runs = [r for r in runs if r.get("pluginId") == "generate.comfyui-i2i"]
    assert comfy_runs, runs

    # After revert, the active pack is back to the bundled baseline while snapshots remain on disk.
    pack_after = core.http.get("/plugins/generate.comfyui-i2i/workflow").json()
    assert pack_after["origin"] == "bundled", pack_after
    revisions_root = core.project / "workflows"
    assert revisions_root.is_dir() and any(revisions_root.rglob("revisions/r*/workflow.json"))


def test_live_scenario_d_missing_model_and_type_mismatch(live_session: tuple[_LiveCore, list[str]]) -> None:
    """Scenario D: live validation catches a missing model and a link type mismatch without applying."""
    core, command = live_session
    before_pack = core.http.get("/plugins/generate.comfyui-i2i/workflow").json()
    before_hash = before_pack["workflowHash"]

    # First verify directly against the live ComfyUI /object_info that both Scenario D errors are caught.
    bad_model_wf = copy.deepcopy(before_pack["workflow"])
    for node in bad_model_wf.values():
        if isinstance(node, dict) and node.get("class_type") == "CheckpointLoaderSimple":
            node["inputs"]["ckpt_name"] = "__komadirector_missing_checkpoint_9999.safetensors"
            break
    missing_resp = core.http.post(
        "/plugins/generate.comfyui-i2i/workflow/validate",
        json={"workflow": bad_model_wf, "mapping": before_pack["mapping"]},
    )
    assert missing_resp.status_code == 200, missing_resp.text
    missing_data = missing_resp.json()
    assert missing_data["ok"] is False and missing_data["liveChecked"] is True, missing_data
    assert any(i["code"] == "MISSING_MODEL" for i in missing_data["issues"]), missing_data

    bad_type_wf = copy.deepcopy(before_pack["workflow"])
    ckpt_id = next(
        nid
        for nid, node in bad_type_wf.items()
        if isinstance(node, dict) and node.get("class_type") == "CheckpointLoaderSimple"
    )
    for node in bad_type_wf.values():
        if isinstance(node, dict) and node.get("class_type") == "CLIPTextEncode":
            # Slot 0 of CheckpointLoaderSimple is MODEL, not CLIP.
            node["inputs"]["clip"] = [ckpt_id, 0]
            break
    type_resp = core.http.post(
        "/plugins/generate.comfyui-i2i/workflow/validate",
        json={"workflow": bad_type_wf, "mapping": before_pack["mapping"]},
    )
    assert type_resp.status_code == 200, type_resp.text
    type_data = type_resp.json()
    assert type_data["ok"] is False and type_data["liveChecked"] is True, type_data
    assert any(i["code"] == "TYPE_MISMATCH" for i in type_data["issues"]), type_data

    # Now verify the ACP agent surfaces the live validation failure and does not apply a broken graph.
    start = core.http.post("/assistant/start", json={"command": command, "mode": "plan"})
    assert start.status_code == 200, start.text
    status = core.until_ready()
    assert status["state"] == "ready", status

    prompt = (
        "Using only the komadirector MCP tools, inspect generate.comfyui-i2i with read_workflow_pack, "
        "then call validate_workflow_edit with two broken edits (do NOT apply either):\n"
        "1. Change CheckpointLoaderSimple.ckpt_name to "
        "'__komadirector_missing_checkpoint_9999.safetensors'.\n"
        "2. Wire CheckpointLoaderSimple output slot 0 (MODEL) into a CLIPTextEncode node's 'clip' input.\n"
        "Summarize the validation error codes returned for each case in plain language."
    )
    final_status, _ = core.say_and_approve(prompt, timeout=600.0)
    assert final_status["state"] == "ready", final_status

    after_pack = core.http.get("/plugins/generate.comfyui-i2i/workflow").json()
    assert after_pack["workflowHash"] == before_hash
    records = core.http.get("/assistant/records").json()["records"]
    assert not [r for r in records if r["tool"] == "apply_workflow_edit"], records
