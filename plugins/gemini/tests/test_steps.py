from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from komadirector import plugins as pl

from komadirector_gemini.steps import GeminiSteps, GeminiStepsSettings


@pytest.mark.parametrize("at", [0.6, 1.5])
def test_gemini_step_suggestions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, at: float) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    description = "She reaches for the door."
    steps = {"steps": [{"at": at, "text": "She raises her hand"}]}

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path.endswith("/models/gemini-3.8-flash:generateContent")
        assert request.headers["x-goog-api-key"] == "test-key"
        body = json.loads(request.content)
        assert body["contents"] == [{"parts": [{"text": description}]}]
        assert body["generationConfig"]["responseMimeType"] == "application/json"
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {"parts": [{"text": json.dumps(steps)}]},
                    }
                ]
            },
        )

    plugin = GeminiSteps(httpx.MockTransport(respond))
    assert "intent_steps" in pl.check_plugin(plugin).capabilities
    job = pl.Job(
        id="step-test",
        input=pl.PromptInput(
            cut_a=tmp_path / "a.png", cut_b=tmp_path / "b.png", intent=pl.Intent(description=description)
        ),
        output_dir=tmp_path,
        seed=1,
    )
    result = plugin.run(job, GeminiStepsSettings(), pl.Progress())
    if at <= 1:
        assert result.ok
        assert result.data["steps"] == steps["steps"]
    else:
        assert not result.ok and result.error == "Gemini returned invalid step suggestions"
