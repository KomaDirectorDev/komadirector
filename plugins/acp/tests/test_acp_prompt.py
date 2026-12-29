"""`prompt.acp-*` against a scripted ACP agent (`scripted_agent.py`): no LLM, no network."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest
from komadirector import plugins as pl
from PIL import Image

import komadirector_acp
from komadirector_acp import CUSTOM_COMMAND_ENV, AcpPrompt, AcpPromptSettings, parse_answer, parse_command

AGENT = Path(__file__).with_name("scripted_agent.py")


def scripted(mode: str, *extra: str) -> AcpPrompt:
    return komadirector_acp.custom([sys.executable, str(AGENT), mode, *extra])


def job(tmp_path: Path, description: str = "She reaches for the door.", timing: bool = False) -> pl.Job:
    tmp_path.mkdir(parents=True, exist_ok=True)
    a, b = tmp_path / "a.png", tmp_path / "b.png"
    Image.new("RGB", (1600, 900), "white").save(a)
    Image.new("RGBA", (64, 64), (0, 0, 0, 0)).save(b)
    out = tmp_path / "out"
    out.mkdir()
    return pl.Job(
        id="acp-test",
        input=pl.PromptInput(
            cut_a=a,
            cut_b=b,
            intent=pl.Intent(description=description, avoid=("text",) if description else ()),
            timing=pl.KeyTiming(time_sec=1.5, prev_time_sec=1, next_time_sec=3) if timing else None,
        ),
        output_dir=out,
        seed=7,
    )


def run(plugin: AcpPrompt, j: pl.Job, **settings: object) -> pl.Result:
    return plugin.run(j, AcpPromptSettings.model_validate(settings), pl.Progress())


def process_gone(pid: int) -> bool:
    """True when the process no longer exists. `os.kill(pid, 0)` is a probe only on POSIX: on
    Windows any signal means TerminateProcess, so it would kill the process being checked."""
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return True
        kernel32.CloseHandle(handle)
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


# ------------------------------------------------------------------ registration


def test_registered_plugins_follow_the_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CUSTOM_COMMAND_ENV, raising=False)
    found = komadirector_acp.plugins()
    prompt_plugins = [p for p in found if p.role is pl.Role.PROMPT]
    assert [p.id for p in prompt_plugins] == [
        "prompt.acp-agy",
        "prompt.acp-claude-code",
        "prompt.acp-codex",
        "prompt.acp-custom",
    ]
    for plugin in prompt_plugins:
        checked = pl.check_plugin(plugin)
        assert checked.role is pl.Role.PROMPT
        assert "intent_steps" in checked.capabilities
        assert plugin.uses_seed is False
    # The command is never a setting: the schema has no field that could carry one.
    assert set(AcpPromptSettings.model_json_schema()["properties"]) == {
        "send_images",
        "timeout_sec",
        "retries",
    }
    custom = prompt_plugins[-1]
    assert (
        custom.unavailable_reason
        == f"Set {CUSTOM_COMMAND_ENV} to the ACP agent command to use a custom ACP agent"
    )
    assert custom.health().status is pl.HealthStatus.UNAVAILABLE


def test_custom_command_from_the_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(CUSTOM_COMMAND_ENV, json.dumps([sys.executable, str(AGENT), "ok"]))
    plugin = komadirector_acp.custom()
    assert plugin.unavailable_reason is None
    assert plugin.health().status is pl.HealthStatus.OK
    assert run(plugin, job(tmp_path)).ok
    monkeypatch.setenv(CUSTOM_COMMAND_ENV, "no-such-agent-command-xyz acp")
    assert plugin.unavailable_reason == "Agent command not found: no-such-agent-command-xyz"
    result = run(plugin, job(tmp_path / "again"))
    assert not result.ok and result.error == "Agent command not found: no-such-agent-command-xyz"


def test_parse_command() -> None:
    assert parse_command('["agent", "--acp"]') == ["agent", "--acp"]
    assert parse_command("npx -y @scope/agent-acp") == ["npx", "-y", "@scope/agent-acp"]
    assert parse_command('"my agent" acp') == ["my agent", "acp"]
    with pytest.raises(ValueError):
        parse_command('["agent", 1]')


# ------------------------------------------------------------------ answers


def test_parse_answer_accepts_fenced_or_embedded_json() -> None:
    body = {"prompt": "a girl at a door", "steps": [{"at": 0.9, "text": "b"}, {"at": 0.1, "text": "a"}]}
    for text in (
        json.dumps(body),
        f"```json\n{json.dumps(body)}\n```",
        f"Here you go:\n{json.dumps(body)}\nBye",
    ):
        answer = parse_answer(text)
        assert answer.prompt == "a girl at a door"
        assert [s.at for s in answer.steps] == [0.1, 0.9]
        assert answer.negative_prompt == ""


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("", "the reply was empty"),
        ("no json here", "no JSON object found"),
        ("[1, 2]", "the JSON is not an object"),
        ('{"prompt": ""}', "prompt: String should have at least 1 character"),
        (
            '{"prompt": "x", "steps": [{"at": 1.5, "text": "late"}]}',
            "steps.0.at: Input should be less than or equal to 1",
        ),
    ],
)
def test_parse_answer_rejects(text: str, reason: str) -> None:
    with pytest.raises(ValueError, match="^" + reason.replace(".", r"\.")):
        parse_answer(text)


# ------------------------------------------------------------------ runs against the scripted agent


def test_success_sends_images_and_no_tools(tmp_path: Path) -> None:
    result = run(scripted("ok"), job(tmp_path))
    assert result.ok, result.error
    # Two image blocks (JPEG for the opaque cut, PNG for the one with alpha), no MCP server, an empty folder.
    assert result.data["prompt"] == "images 2 image/jpeg image/png; mcp 0; cwd empty"
    assert result.data["negative_prompt"] == "blurry"
    assert result.data["steps"] == [
        {"at": 0.3, "text": "she reaches out"},
        {"at": 0.8, "text": "she opens the door"},
    ]
    assert result.model == "acp:scripted-agent@1.2.3 model=fake-model-1"
    assert result.seed is None
    agent = result.data["agent"]
    assert isinstance(agent, dict)
    assert agent["attempts"] == 1 and agent["refused_permissions"] == []
    assert agent["model"] == "fake-model-1" and agent["plugin"] == "custom"


def test_images_are_not_sent_when_the_agent_does_not_accept_them_or_settings_say_so(tmp_path: Path) -> None:
    assert run(scripted("noimages"), job(tmp_path / "1")).data["prompt"] == "images 0 ; mcp 0; cwd empty"
    result = run(scripted("ok"), job(tmp_path / "2"), send_images=False)
    assert result.data["prompt"] == "images 0 ; mcp 0; cwd empty"
    # Without images there must be words to work from.
    empty = run(scripted("noimages"), job(tmp_path / "3", description=""))
    assert not empty.ok and empty.error == "Write a description, or use an agent that accepts images"


def test_request_carries_intent_and_key_position(tmp_path: Path) -> None:
    result = run(scripted("echo"), job(tmp_path, timing=True))
    assert result.ok
    sent = str(result.data["prompt"])
    assert "Reply with exactly one JSON object" in sent
    assert "The author's intent:\nShe reaches for the door.\nAvoid: text" in sent
    assert "The key to draw sits at 0.25 of the gap." in sent


def test_agent_without_identity_is_still_recorded(tmp_path: Path) -> None:
    result = run(scripted("noinfo"), job(tmp_path))
    assert result.ok and result.model == "acp:custom (the agent did not report its name)"


def test_unparsable_answer_fails_after_one_retry(tmp_path: Path) -> None:
    result = run(scripted("prose"), job(tmp_path))
    assert not result.ok
    assert result.error == "The agent's answer was not the expected JSON (no JSON object found)"
    assert result.model == "acp:scripted-agent@1.2.3 model=fake-model-1"
    no_retry = run(scripted("prose-once"), job(tmp_path / "2"), retries=0)
    assert not no_retry.ok


def test_retry_recovers_a_prose_answer(tmp_path: Path) -> None:
    result = run(scripted("prose-once"), job(tmp_path))
    assert result.ok, result.error
    assert str(result.data["prompt"]).startswith("second try: That answer could not be used (no JSON")
    agent = result.data["agent"]
    assert isinstance(agent, dict) and agent["attempts"] == 2


def test_agent_exiting_mid_turn_fails_the_job(tmp_path: Path) -> None:
    result = run(scripted("exit"), job(tmp_path))
    assert not result.ok
    assert result.error == "The agent exited before answering (code 3)"


def test_permission_requests_are_refused(tmp_path: Path) -> None:
    result = run(scripted("permit"), job(tmp_path))
    assert result.ok, result.error
    assert result.data["prompt"] == "permission: no"
    agent = result.data["agent"]
    assert isinstance(agent, dict) and agent["refused_permissions"] == ["Run a shell command"]


def test_file_system_requests_are_refused(tmp_path: Path) -> None:
    result = run(scripted("fs"), job(tmp_path))
    assert result.ok and result.data["prompt"] == "fs: refused"


def test_agent_errors_and_refusals_fail_the_job(tmp_path: Path) -> None:
    error = run(scripted("error"), job(tmp_path / "1"))
    assert not error.ok and str(error.error).startswith("The agent reported an error: Internal error")
    refusal = run(scripted("refusal"), job(tmp_path / "2"))
    assert not refusal.ok and refusal.error == "The agent stopped without an answer (refusal)"


def test_cancel_sends_session_cancel_and_raises_cancelled(tmp_path: Path) -> None:
    marker = tmp_path / "turn"
    cancel = threading.Event()
    outcome: list[object] = []
    j = job(tmp_path)
    plugin = scripted("wait", str(marker))

    def work() -> None:
        try:
            outcome.append(plugin.run(j, AcpPromptSettings(), pl.Progress(cancel_event=cancel)))
        except pl.Cancelled as e:
            outcome.append(e)

    worker = threading.Thread(target=work)
    worker.start()
    deadline = time.monotonic() + 60
    while not marker.with_suffix(".started").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert marker.with_suffix(".started").exists(), "the agent never started its turn"
    cancel.set()
    worker.join(timeout=30)
    assert not worker.is_alive()
    assert len(outcome) == 1 and isinstance(outcome[0], pl.Cancelled)
    assert marker.with_suffix(".cancelled").exists(), "the agent was not sent session/cancel"


def test_a_cancelled_job_does_not_start_the_agent(tmp_path: Path) -> None:
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(pl.Cancelled):
        scripted("ok").run(job(tmp_path), AcpPromptSettings(), pl.Progress(cancel_event=cancel))


def test_time_limit_stops_a_hanging_agent(tmp_path: Path) -> None:
    started = time.monotonic()
    result = run(scripted("hang"), job(tmp_path), timeout_sec=5)
    assert not result.ok and result.error == "The agent did not answer within 5 s"
    assert time.monotonic() - started < 30


def test_a_successful_job_leaves_no_process_behind(tmp_path: Path) -> None:
    # The npx presets run the agent as a child node that can ignore stdin EOF and outlive it:
    # the process tree is stopped on every path, a success included.
    marker = tmp_path / "agent"
    result = run(scripted("noexit", str(marker)), job(tmp_path / "job"))
    assert result.ok, result.error
    child = int(marker.with_suffix(".child").read_text("utf-8"))
    deadline = time.monotonic() + 15
    while not process_gone(child) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert process_gone(child), f"the agent's child process {child} is still running"
