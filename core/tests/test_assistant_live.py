"""Live assistant runs against real ACP agents: Antigravity, Claude Code and Codex, and nothing else.

Deselected by default (`live_ai`). Run with the agents installed and logged in:

    KOMADIRECTOR_LIVE_AI=1 uv run pytest -m live_ai tests/test_assistant_live.py

Each run asks the agent to read the project with the app's tools and select a gap, with auto-approve
on, and checks the core saw both tool calls. The agent runs with the user's own login and quota.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from test_assistant import Core, cut_ids, start_core

LIVE_AGENTS = {
    "agy": ["agy", "acp"],
    "claude": ["npx", "-y", "@agentclientprotocol/claude-agent-acp"],
    "codex": ["npx", "-y", "@agentclientprotocol/codex-acp"],
}
"""The test matrix (fixed by the user, 2026-12-07). The app's UI offers the same three as presets."""

pytestmark = pytest.mark.live_ai


@pytest.fixture
def live_core(tmp_path: Path) -> Iterator[Core]:
    if os.environ.get("KOMADIRECTOR_LIVE_AI") != "1":
        pytest.skip("set KOMADIRECTOR_LIVE_AI=1 to run live agents")
    yield from start_core(tmp_path)


@pytest.mark.parametrize("agent", sorted(LIVE_AGENTS))
def test_live_agent_uses_the_app_tools(live_core: Core, agent: str) -> None:
    core = live_core
    # Auto must be chosen in this project session before an agent starts in it.
    core.choose("auto")
    r = core.http.post(
        "/assistant/start", json={"command": LIVE_AGENTS[agent], "autoApprove": True}, headers=core.scoped()
    )
    assert r.status_code == 200, r.text
    s = core.until("ready", lambda s: s["state"] != "starting", timeout=300)
    assert s["state"] == "ready", s
    first, second, _ = cut_ids(core)
    core.say(
        "Call the komadirector tool get_project, then call the komadirector tool select_gap for the gap "
        f"between cut {first} and cut {second}. Do nothing else. Then answer with the number of cuts."
    )
    s = core.until("turn end", lambda s: s["state"] != "busy", timeout=600)
    entries = s["entries"]
    report = "\n".join(f"{e['kind']} {e['status']} {e['title']} {e['text'][:300]}" for e in entries)
    assert s["state"] == "ready", report
    assert not [e for e in entries if e["kind"] == "notice"], report
    commands = [e for e in core.events if e["type"] == "ui.command"]
    assert {
        "type": "ui.command",
        "command": "select_gap",
        "args": {"after": first, "before": second},
    } in commands, report
    assert any(e["kind"] == "agent" and "3" in e["text"] for e in entries), report


@pytest.mark.parametrize("agent", sorted(LIVE_AGENTS))
def test_live_agent_changes_one_setting_and_it_is_recorded(live_core: Core, agent: str) -> None:
    """the agent reads the plugin's parameters and the gap's last run, then changes one setting."""
    core = live_core
    first, second, _ = cut_ids(core)
    body = {"pluginId": "generate.fake-blend", "gap": [first, second], "seed": 5}
    view = core.http.get("/project").json()["project"]
    images = {c["id"]: c["src"] for c in view["cuts"]}
    body["input"] = {"cut_a": images[first], "cut_b": images[second], "count": 2}
    job = core.http.post("/jobs", json=body).json()
    core.until("job", lambda s: core.http.get(f"/jobs/{job['id']}").json()["state"] == "succeeded")
    # Auto must be chosen in this project session before an agent starts in it.
    core.choose("auto")
    r = core.http.post(
        "/assistant/start", json={"command": LIVE_AGENTS[agent], "autoApprove": True}, headers=core.scoped()
    )
    assert r.status_code == 200, r.text
    s = core.until("ready", lambda s: s["state"] != "starting", timeout=300)
    assert s["state"] == "ready", s
    request = (
        f"For the gap between cut {first} and cut {second}: generate candidates again with the same plugin, "
        "seed and count as its last run, but with half as much noise. Use only the komadirector tools."
    )
    core.say(request)
    s = core.until("turn end", lambda s: s["state"] != "busy", timeout=900)
    report = "\n".join(f"{e['kind']} {e['status']} {e['title']} {e['text'][:300]}" for e in s["entries"])
    assert s["state"] == "ready", report
    records = core.http.get("/assistant/records").json()["records"]
    generated = [r for r in records if r["tool"] == "generate_candidates"]
    assert generated, report
    record = generated[-1]
    assert record["request"] == request
    assert record["baseRun"] == job["id"], report
    assert record["settingsDiff"] == {"noise": {"before": 0.06, "after": 0.03}}, report
