"""A wait for the scripted agent that is over names the step the agent was stuck in, and still fails."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from agent_wait import Late, step_in, step_in_log, wait_for_agent
from direct_python import PYTHON
from fastapi.testclient import TestClient

from komadirector.api import ApiConfig, create_app
from komadirector.api.state import OPENING_HEADER, CoreState

TOKEN = "test-token"
AGENT = Path(__file__).with_name("fake_acp_agent.py")


def ready(status: dict[str, Any]) -> bool:
    return bool(status["state"] == "ready")


def test_an_agent_held_in_its_start_is_named_with_its_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KOMADIRECTOR_TEST_RECORD", str(tmp_path))
    (tmp_path / "hold-agent").touch()
    state = CoreState()
    app = create_app(ApiConfig(token=TOKEN, allowed_hosts=["testserver"]), state)
    with TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"}) as client:
        state.assistant.base_url = "http://127.0.0.1:1"
        opening = {OPENING_HEADER: state.current_opening()}
        try:
            r = client.post("/assistant/start", json={"command": [PYTHON, str(AGENT)]}, headers=opening)
            assert r.status_code == 200, r.text
            with pytest.raises(AssertionError) as caught:
                wait_for_agent(
                    lambda: client.get("/assistant").json(),
                    "agent that is ready",
                    ready,
                    lambda _: (tmp_path / "held-agent").exists(),  # not after some time: once it is held
                    step_in(state.assistant),
                )
        finally:
            (tmp_path / "hold-agent").unlink()
    text = str(caught.value)
    assert text.startswith("no agent that is ready after")
    assert "starting the process" in text and "now waiting for its first answer" in text
    assert "fake agent: imports done after" in text and "asked for its first answer after" in text


def test_a_wait_returns_the_status_that_is_done_and_fails_at_its_limit() -> None:
    assert wait_for_agent(lambda: {"state": "ready"}, "agent", ready, 0, lambda: "") == {"state": "ready"}
    with pytest.raises(AssertionError, match=r"no agent after .*at its limit: the step"):
        wait_for_agent(lambda: {"state": "starting"}, "agent", ready, 0, lambda: "the step")


@pytest.mark.parametrize("comes", [True, False])
def test_a_late_agent_fails_too(comes: bool) -> None:
    seen = 0

    def status() -> dict[str, Any]:
        nonlocal seen
        seen += 1
        return {"state": "ready" if comes and seen > 2 else "starting"}

    late = Late(lambda: "stacks", 0.05, lambda s: s["state"] == "starting", lambda: "log")
    with pytest.raises(AssertionError) as caught:
        wait_for_agent(status, "agent", ready, 0, lambda: "the step", pause=0.01, late=late)
    text = str(caught.value)
    assert text.startswith("READY LATE" if comes else "NOT READY")
    assert "the step\nstacks\nlog" in text


def test_the_step_of_a_core_in_another_process_is_read_from_its_log(tmp_path: Path) -> None:
    assert step_in_log(tmp_path)().endswith("nothing about the agent")
    (tmp_path / "core-1.log").write_text(
        "INFO other line\nWARNING assistant thread 2: agent still not ready after 20 s: now x\n", "utf-8"
    )
    assert step_in_log(tmp_path)().endswith("agent still not ready after 20 s: now x")


def test_the_scripted_agent_starts_without_the_slow_imports_of_a_tool_call() -> None:
    code = "import sys, fake_acp_agent; print([m for m in ('httpx', 'mcp') if m in sys.modules])"
    done = subprocess.run(
        [sys.executable, "-c", code], cwd=AGENT.parent, capture_output=True, text=True, timeout=60
    )
    assert done.stdout.strip() == "[]", done.stderr
