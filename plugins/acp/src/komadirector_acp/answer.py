"""What the plugin asks the agent, and how it reads the answer.

ACP has no structured-output mode: the agent answers in free text. The request asks for one JSON object;
`parse_answer` finds it (bare, or inside a Markdown code fence) and validates it. Anything else is a
`ValueError` with a short reason that the plugin can show and send back to the agent once.
"""

from __future__ import annotations

import json
import re

from komadirector.plugins import IntentStep, PromptInput
from pydantic import BaseModel, ConfigDict, Field, ValidationError

MAX_STEPS = 12

INSTRUCTIONS = (
    "You are a text helper inside KomaDirector, an app that draws in-between key images for the gap between "
    "two comic cuts, cut A and cut B. Do not use any tools, files, commands or web access: answer from this "
    "message alone. Reply with exactly one JSON object and nothing else, in this form:\n"
    '{"prompt": "...", "negative_prompt": "...", "steps": [{"at": 0.5, "text": "..."}]}\n'
    "- prompt: an image prompt for the in-between key: who and what is shown, pose, setting, framing.\n"
    "- negative_prompt: what must not appear, or an empty string.\n"
    f"- steps: up to {MAX_STEPS} short visual beats, in the order they happen. `at` is a fraction inside "
    "the gap: 0 is cut A, 1 is cut B.\n"
    "Write prompt and steps in the language of the author's description (English if there is none). "
    "Respect the author's keep and avoid lists."
)

RETRY = (
    "That answer could not be used ({reason}). Reply again with only the JSON object described above, "
    "with no other text."
)


class Answer(BaseModel):
    """The agent's answer. Unknown keys are ignored; the known ones are checked."""

    model_config = ConfigDict(extra="ignore")

    prompt: str = Field(min_length=1, max_length=4000)
    negative_prompt: str = Field("", max_length=2000)
    steps: list[IntentStep] = Field(default_factory=list, max_length=MAX_STEPS)


def request_text(job_input: PromptInput, images: int) -> str:
    """The job as one message: instructions, what the images are, and the author's intent."""
    parts = [INSTRUCTIONS]
    if images:
        parts.append("The first attached image is cut A, the second is cut B.")
    else:
        parts.append("No images are attached: work from the author's words alone.")
    intent = job_input.intent.as_text() if job_input.intent else ""
    parts.append("The author's intent:\n" + (intent or "(none given: describe a natural in-between)"))
    fraction = job_input.timing.fraction if job_input.timing else None
    if fraction is not None:
        parts.append(f"The key to draw sits at {fraction:.2f} of the gap.")
    return "\n\n".join(parts)


_FENCE = re.compile(r"```(?:json|JSON)?\s*\n(.*?)```", re.DOTALL)


def _candidates(text: str) -> list[str]:
    stripped = text.strip()
    found = [m.group(1).strip() for m in _FENCE.finditer(stripped)]
    found.append(stripped)
    start, end = stripped.find("{"), stripped.rfind("}")
    if 0 <= start < end:
        found.append(stripped[start : end + 1])
    return found


def parse_answer(text: str) -> Answer:
    """The validated answer, with steps sorted by `at`. Raises `ValueError` with a short reason."""
    if not text.strip():
        raise ValueError("the reply was empty")
    reason = "no JSON object found"
    for candidate in _candidates(text):
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if not isinstance(value, dict):
            reason = "the JSON is not an object"
            continue
        try:
            answer = Answer.model_validate(value)
        except ValidationError as e:
            first = e.errors()[0]
            where = ".".join(str(p) for p in first["loc"]) or "answer"
            reason = f"{where}: {first['msg']}"
            continue
        answer.steps.sort(key=lambda s: s.at)
        return answer
    raise ValueError(reason)
