"""Optional Gemini text plugin for proposing timed Fill steps."""

from __future__ import annotations

import os
from typing import Literal

import httpx
from komadirector.plugins import Health, HealthStatus, IntentStep, Job, Progress, PromptInput, Result, Role
from pydantic import BaseModel, Field

from .generate import DEFAULT_ENDPOINT, GEMINI_TERMS


class GeminiStepsSettings(BaseModel):
    model: Literal["gemini-3.8-flash"] = Field("gemini-3.8-flash", description="Gemini text model")


class SuggestedSteps(BaseModel):
    steps: list[IntentStep]


class GeminiSteps:
    model_licence = GEMINI_TERMS
    id = "prompt.gemini-steps"
    version = "0.1.0"
    role = Role.PROMPT
    capabilities = frozenset({"intent", "intent_steps"})
    settings_schema = GeminiStepsSettings
    resource = "remote"
    uses_seed = False
    missing_key = (
        "GEMINI_API_KEY is not set: add the Gemini API key in Settings > Connections"
        " to use Gemini step suggestions"
    )

    def __init__(self, transport: httpx.BaseTransport | None = None) -> None:
        self._transport = transport

    @property
    def unavailable_reason(self) -> str | None:
        return None if os.environ.get("GEMINI_API_KEY") else self.missing_key

    def health(self) -> Health:
        reason = self.unavailable_reason
        return Health(status=HealthStatus.UNAVAILABLE, message=reason) if reason else Health.ok()

    def run(self, job: Job, settings: GeminiStepsSettings, progress: Progress) -> Result:
        assert isinstance(job.input, PromptInput)
        api_key = os.environ.get("GEMINI_API_KEY")
        if not api_key:
            return Result.failure(self.missing_key)
        intent = job.input.intent
        if intent is None or not intent.description.strip():
            return Result.failure("Write a description to suggest steps")
        progress.check_cancelled()
        try:
            with httpx.Client(transport=self._transport, timeout=25.0) as client:
                response = client.post(
                    f"{DEFAULT_ENDPOINT}/models/{settings.model}:generateContent",
                    headers={"x-goog-api-key": api_key},
                    json={
                        "systemInstruction": {
                            "parts": [
                                {
                                    "text": (
                                        "Propose a few short visual beats from the author's description. "
                                        "Use the author's language and chronological order. Each at value "
                                        "is a fraction inside the gap: 0 is cut A, 1 is cut B."
                                    )
                                }
                            ]
                        },
                        "contents": [{"parts": [{"text": intent.description}]}],
                        "generationConfig": {
                            "responseMimeType": "application/json",
                            "responseJsonSchema": SuggestedSteps.model_json_schema(),
                        },
                    },
                )
        except httpx.HTTPError:
            return Result.failure("Could not reach Gemini for step suggestions")
        progress.check_cancelled()
        if not response.is_success:
            return Result.failure(f"Gemini step suggestions failed (HTTP {response.status_code})")
        try:
            candidate = response.json()["candidates"][0]
            if candidate.get("finishReason") != "STOP":
                return Result.failure("Gemini did not finish proposing steps")
            text = "".join(
                part["text"]
                for part in candidate["content"]["parts"]
                if "text" in part and not part.get("thought")
            )
            suggested = SuggestedSteps.model_validate_json(text)
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            return Result.failure("Gemini returned invalid step suggestions")
        steps = sorted(suggested.steps, key=lambda step: step.at)
        progress.report(1.0, "done")
        return Result.success(
            data={"steps": [step.model_dump(mode="json") for step in steps], "prompt": intent.as_text()},
            model=f"gemini:{settings.model}",
        )
