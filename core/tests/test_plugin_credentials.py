"""Process-plugin credentials redaction and isolation tests.

Every credential here is fake and unique to its test,
because registered values are process-wide.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from komadirector import logs
from komadirector import plugins as pl
from komadirector.jobs import JobQueue, JobState
from komadirector.plugins.runners import Manifest, ProcessPlugin, load_manifest, sanitize_reply

REDACTED = logs.REDACTED

# A process plugin that puts its credential (`PROTO_AUTH`, listed in `secretEnv`, under an ordinary
# name so no shape rule could catch it) into every protocol message it sends: health, progress, a
# result failure, a raised error and, with `PROTO_FATAL`, the load failure itself.
PROTO_PLUGIN = """
import os
from pydantic import BaseModel
from komadirector.plugins import Health, Result, Role

CRED = os.environ["PROTO_AUTH"]
if os.environ.get("PROTO_FATAL"):
    raise RuntimeError(f"cannot load with {CRED}")

class Settings(BaseModel):
    mode: str = "raise"

class Plugin:
    id = "preprocess.fake-proto"
    version = "1.0"
    role = Role.PREPROCESS
    capabilities = frozenset()
    settings_schema = Settings
    uses_seed = False

    def health(self):
        return Health.ok(f"ready with {CRED}")

    def run(self, job, settings, progress):
        progress.report(0.5, f"step with {CRED}")
        if settings.mode == "fail":
            return Result.failure(f"refused with {CRED}")
        raise RuntimeError(f"failed with {CRED}")

PLUGINS = [Plugin]
"""


def proto_plugin(tmp_path: Path, cred: str, *, fatal: bool = False) -> ProcessPlugin:
    folder = tmp_path / "plugins"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "proto.py").write_text(PROTO_PLUGIN, encoding="utf-8")
    env = {"PROTO_AUTH": cred, **({"PROTO_FATAL": "1"} if fatal else {})}
    path = folder / "proto.plugin.json"
    manifest = {
        "id": "preprocess.fake-proto",
        "runner": "process",
        "target": "proto.py:Plugin",
        "env": env,
        "secretEnv": ["PROTO_AUTH"],
    }
    path.write_text(json.dumps(manifest), encoding="utf-8")
    plugin = load_manifest(path, describe=False)
    assert isinstance(plugin, ProcessPlugin)
    return plugin


def run_job(plugin: ProcessPlugin, tmp_path: Path, mode: str) -> tuple[Any, list[str]]:
    registry = pl.PluginRegistry()
    registry.load_builtin([lambda: [plugin]])
    queue = JobQueue(registry, limits={"cpu": 1, "gpu": 1})
    messages: list[str] = []
    queue._on_event = lambda kind, info: messages.append(info.message or "")
    tmp_path.mkdir(parents=True, exist_ok=True)
    image = tmp_path / "input.bin"
    image.write_bytes(b"abc")
    info = queue.submit(
        plugin.id,
        pl.PreprocessInput(image=image),
        output_root=tmp_path / "runs",
        settings={"mode": mode},
        seed=1,
    )
    return queue.wait(info.id, 60), messages


# ------------------------------------------------------------------ protocol messages


def test_health_and_load_failure_text_is_redacted_on_receipt(tmp_path: Path) -> None:
    """A health message and a load failure (`fatal`) never carry a declared credential."""
    plugin = proto_plugin(tmp_path, "pr0toH1")
    try:
        health = plugin.health()
        assert health.status is pl.HealthStatus.OK
        assert health.message == f"ready with {REDACTED}"
    finally:
        plugin.close()
    fatal = proto_plugin(tmp_path / "fatal", "pr0toF2", fatal=True)
    try:
        health = fatal.health()
        assert health.status is pl.HealthStatus.UNAVAILABLE
        assert "pr0toF2" not in (health.message or ""), health.message
        assert f"cannot load with {REDACTED}" in (health.message or ""), health.message
    finally:
        fatal.close()


def test_progress_and_run_failure_text_is_redacted_on_receipt(tmp_path: Path) -> None:
    """Progress messages, a result failure and a raised error never carry it either."""
    plugin = proto_plugin(tmp_path, "pr0toR3")
    try:
        raised, raised_progress = run_job(plugin, tmp_path / "a", "raise")
        failed, failed_progress = run_job(plugin, tmp_path / "b", "fail")
    finally:
        plugin.close()
    assert raised.state is JobState.FAILED and failed.state is JobState.FAILED
    assert raised.error and f"failed with {REDACTED}" in raised.error, raised.error
    assert failed.error and f"refused with {REDACTED}" in failed.error, failed.error
    seen = [raised.error, failed.error, *raised_progress, *failed_progress]
    assert f"step with {REDACTED}" in raised_progress
    assert all("pr0toR3" not in text for text in seen), seen


def test_sanitize_reply_redacts_only_diagnostic_fields() -> None:
    """The fields a reply's free text lives in, and nothing else."""
    logs.register_secret("sanitize-cred-0030")
    message = {
        "id": 3,
        "ok": True,
        "value": {
            "message": "health sanitize-cred-0030",
            "issues": [{"loc": ["a"], "message": "bad sanitize-cred-0030"}],
            "data": {"note": "sanitize-cred-0030"},
        },
    }
    out = sanitize_reply(message)
    assert out["value"]["message"] == f"health {REDACTED}"
    assert out["value"]["issues"][0]["message"] == f"bad {REDACTED}"
    assert out["value"]["data"] == {"note": "sanitize-cred-0030"}  # data is the plugin's output, not text
    assert sanitize_reply({"ok": False, "error": "x\n  folded sanitize-cred-0030"})["error"] == (
        f"x\n{logs.CONTINUATION_NOTE}"
    )
    assert (
        sanitize_reply({"event": "progress", "message": "p sanitize-cred-0030"})["message"] == f"p {REDACTED}"
    )


# ------------------------------------------------------------------ generations


# Starts a grandchild that holds the plugin's stderr open (and prints the credential later), then
# the plugin process itself crashes on its first run.
HOLDER_PLUGIN = """
import os
import subprocess
import sys
from pydantic import BaseModel
from komadirector.plugins import Health, Result, Role

class Settings(BaseModel):
    pass

class Plugin:
    id = "preprocess.fake-holder"
    version = "1.0"
    role = Role.PREPROCESS
    capabilities = frozenset()
    settings_schema = Settings
    uses_seed = False

    def health(self):
        return Health.ok("ready")

    def run(self, job, settings, progress):
        code = (
            "import os, socket, sys; "
            "socket.create_connection(('127.0.0.1', int(os.environ['HOLDER_PORT']))).recv(1); "
            "print('late', os.environ['HOLDER_AUTH'], file=sys.stderr)"
        )
        dn = subprocess.DEVNULL
        # It leaves the plugin's tree, else it would end with the plugin (Windows: and its console).
        leave = {"creationflags": 0x09000000} if sys.platform == "win32" else {"start_new_session": True}
        subprocess.Popen([sys.executable, "-c", code], stdin=dn, stdout=dn, stderr=sys.stderr, **leave)
        os._exit(3)

PLUGINS = [Plugin]
"""


def test_close_keeps_credentials_while_an_older_process_reader_runs(tmp_path: Path) -> None:
    """After a restart, closing waits for every process's readers, not only the newest
    one's; a reader still held open by a grandchild keeps the credentials registered.

    The grandchild holds the pipe until this test hangs up on it, however slowly the processes start. It
    ends with this test in any case: a listener that is gone ends its connection too."""
    (tmp_path / "holder.py").write_text(HOLDER_PLUGIN, encoding="utf-8")
    holder = socket.create_server(("127.0.0.1", 0))
    plugin = ProcessPlugin(
        Manifest(
            id="preprocess.fake-holder",
            runner="process",
            target="holder.py:Plugin",
            env={"HOLDER_AUTH": "h0lderC4", "HOLDER_PORT": str(holder.getsockname()[1])},
            secret_env=["HOLDER_AUTH"],
        ),
        tmp_path,
    )
    try:
        with holder:
            registry = pl.PluginRegistry()
            registry.load_builtin([lambda: [plugin]])
            queue = JobQueue(registry, limits={"cpu": 1, "gpu": 1})
            image = tmp_path / "input.bin"
            image.write_bytes(b"abc")
            job = pl.PreprocessInput(image=image)
            first = queue.submit(plugin.id, job, output_root=tmp_path / "runs", seed=1)
            assert queue.wait(first.id, 60).state is JobState.FAILED  # it died; its stderr lives on
            assert plugin.health().status is pl.HealthStatus.OK  # a second process
            plugin.close()
            assert logs.redact("late h0lderC4") == f"late {REDACTED}"  # still registered: the old reader runs
            holder.settimeout(60)
            holder.accept()[0].close()  # hang up: the grandchild prints its line and ends
    finally:
        plugin.close()  # the second process, when an assertion failed before its close
        deadline = time.monotonic() + 20
        while any(t.is_alive() for t in plugin._producers) and time.monotonic() < deadline:
            time.sleep(0.1)
        plugin.close()
    assert logs.redact("h0lderC4") == "h0lderC4"  # released: no reader is left


def test_a_process_started_during_close_keeps_its_credentials(tmp_path: Path) -> None:
    """`close` decides under the start lock. A caller that starts a process while close
    is stopping the old one (the plugin starts again on next use) keeps the credentials registered;
    a later close with nothing running releases them."""
    plugin = proto_plugin(tmp_path, "pr0toC5")
    assert plugin.health().status is pl.HealthStatus.OK
    end = plugin._end

    def end_then_another_caller(*procs: Any) -> None:
        end(*procs)
        assert plugin.health().status is pl.HealthStatus.OK  # a request from elsewhere, during close

    plugin._end = end_then_another_caller  # type: ignore[method-assign]
    plugin.close()
    assert plugin.loaded
    assert logs.redact("pr0toC5") == REDACTED
    plugin._end = end  # type: ignore[method-assign]
    plugin.close()
    assert logs.redact("pr0toC5") == "pr0toC5"


# ------------------------------------------------------------------ Windows names


def test_windows_matches_secret_env_names_without_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Windows a `secretEnv` name matches an inherited or manifest variable whatever
    its case, and the launch environment holds one key per name (the manifest's value wins)."""
    monkeypatch.setenv("INHERITED_CASE_HOLDER", "c4seInh")
    monkeypatch.setenv("OVERRIDDEN_HOLDER", "c4seOld")
    plugin = ProcessPlugin(
        Manifest(
            id="preprocess.fake-case",
            runner="process",
            target="x.py:P",
            env={"overridden_holder": "c4seNew"},
            secret_env=["inherited_case_holder", "Overridden_Holder"],
        ),
        tmp_path,
    )
    env = plugin._environment(windows=True)
    assert env["OVERRIDDEN_HOLDER"] == "c4seNew" and "overridden_holder" not in env
    assert all(name == name.upper() for name in env)
    assert logs.redact("c4seInh c4seNew") == f"{REDACTED} {REDACTED}"
    plugin.close()


def test_posix_keeps_environment_names_case_sensitive(tmp_path: Path) -> None:
    """Elsewhere names keep their case: a lower-case declaration is another variable."""
    plugin = ProcessPlugin(
        Manifest(
            id="preprocess.fake-posix",
            runner="process",
            target="x.py:P",
            env={"Posix_Holder": "p0sixVal", "POSIX_HOLDER": "p0sixOther"},
            secret_env=["Posix_Holder"],
        ),
        tmp_path,
    )
    env = plugin._environment(windows=False)
    assert env["Posix_Holder"] == "p0sixVal" and env["POSIX_HOLDER"] == "p0sixOther"
    assert logs.redact("p0sixVal p0sixOther") == f"{REDACTED} p0sixOther"
    plugin.close()


# ------------------------------------------------------------------ validation errors


def test_a_rejected_secret_env_entry_is_never_echoed(tmp_path: Path) -> None:
    """A value pasted into `secretEnv` (not a valid name) is rejected with its location,
    never quoted: not in the load error, the registry's problem or the plugin list."""
    folder = tmp_path / "plugins"
    folder.mkdir()
    pasted = "pasted cred-value-0031"
    (folder / "pasted.plugin.json").write_text(
        json.dumps(
            {"id": "preprocess.fake-pasted", "runner": "process", "target": "x.py:P", "secretEnv": [pasted]}
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError) as caught:
        load_manifest(folder / "pasted.plugin.json", describe=False)
    message = str(caught.value)
    assert "secretEnv.0" in message and "pasted" not in message.split("plugin.json", 1)[1], message
    assert "cred-value-0031" not in message
    registry = pl.PluginRegistry()
    registry.load_folder(folder)
    assert registry.problems and all("cred-value-0031" not in p.error for p in registry.problems)


def test_a_secret_env_name_that_resolves_to_nothing_is_registered_itself(tmp_path: Path) -> None:
    """An identifier-shaped value pasted where a name belongs passes the name check; it
    resolves to no variable, so it is registered itself."""
    plugin = ProcessPlugin(
        Manifest(
            id="preprocess.fake-unset", runner="process", target="x.py:P", secret_env=["pastedIdentCred0032"]
        ),
        tmp_path,
    )
    plugin._environment()
    assert logs.redact("got pastedIdentCred0032") == f"got {REDACTED}"
    plugin.close()


# ------------------------------------------------------------------ legacy manifests


def test_a_manifest_without_secret_env_keeps_the_8_character_rule(tmp_path: Path) -> None:
    """A manifest without `secretEnv` keeps the compatibility rule: every `env`
    value of 8+ characters is registered; shorter ordinary values are not."""
    plugin = ProcessPlugin(
        Manifest(
            id="preprocess.fake-legacy",
            runner="process",
            target="x.py:P",
            env={"LEGACY_CONFIG": "legacy-long-0033", "MODE": "fast"},
        ),
        tmp_path,
    )
    plugin._environment()
    assert logs.redact("legacy-long-0033 fast") == f"{REDACTED} fast"
    plugin.close()


# ------------------------------------------------------------------ other tails


def test_the_assistant_agent_stderr_is_redacted_as_kept() -> None:
    """The assistant's agent stderr tail (the "Agent stopped" notice) is redacted as kept."""
    import asyncio

    from komadirector.assistant.service import AssistantService

    logs.register_secret("assistant-cred-0034")
    service = AssistantService.__new__(AssistantService)
    from collections import deque

    service._stderr = deque(maxlen=20)

    async def drain() -> None:
        reader = asyncio.StreamReader()
        reader.feed_data(b"login failed for assistant-cred-0034\n  continued\nok\n")
        reader.feed_eof()
        await service._drain(reader, "acp:test")

    asyncio.run(drain())
    assert list(service._stderr) == [f"login failed for {REDACTED}", logs.CONTINUATION_NOTE, "ok"]


# ------------------------------------------------------------------ forms


def test_registered_forms_cover_encodings_and_multiline_components() -> None:
    """The forms the redactor covers for a registered value (docs/logging.md)."""
    import base64
    from urllib.parse import quote, quote_plus

    value = "f0rm s/v+al:0035"
    logs.register_secret(value)
    raw = value.encode()
    for form in (
        value,
        quote(value, safe=""),
        quote_plus(value, safe=""),
        quote(value, safe="").lower(),
        json.dumps(value)[1:-1],
        repr(raw)[2:-1],
        base64.b64encode(raw).decode(),
        base64.b64encode(raw).decode().rstrip("="),
        base64.urlsafe_b64encode(raw).decode().rstrip("="),
    ):
        assert logs.redact(f"<{form}>") == f"<{REDACTED}>", form
    # A multi-line credential printed one line at a time: each line of 4+ characters is replaced.
    logs.register_secret("mlA1x\nmlB2y\nab")
    assert logs.redact("first mlA1x") == f"first {REDACTED}"
    assert logs.redact("then mlB2y") == f"then {REDACTED}"
    assert logs.redact("ab") == "ab"  # under 4 characters: not a component of its own


def test_environment_is_not_touched(tmp_path: Path) -> None:
    """The launch environment is built from a copy: the core's own environment is unchanged."""
    before = dict(os.environ)
    ProcessPlugin(
        Manifest(id="preprocess.fake-copy", runner="process", target="x.py:P", env={"COPY_ONLY_X": "1"}),
        tmp_path,
    )._environment(windows=sys.platform == "win32")
    assert dict(os.environ) == before


# ================================================================== diagnostic sanitization & separators

# A process plugin whose replies are malformed, each carrying its credential (`BAD_AUTH`) where text
# or a valid value belongs: a health `message` that is an object (`BAD_HEALTH=message`), a health
# `status` that is not a status (`BAD_HEALTH=status`), a progress message that is an object, and a
# result whose `outputs` are not paths.
MALFORMED_PLUGIN = """
import os
from types import SimpleNamespace
from pydantic import BaseModel
from komadirector.plugins import Role

CRED = os.environ["BAD_AUTH"]

class Settings(BaseModel):
    mode: str = "unused"

class BadResult:
    def model_dump(self, mode="json"):
        return {"ok": True, "outputs": [{"path": CRED}], "data": {}}

class Plugin:
    id = "preprocess.fake-malformed"
    version = "1.0"
    role = Role.PREPROCESS
    capabilities = frozenset()
    settings_schema = Settings
    uses_seed = False

    def health(self):
        if os.environ.get("BAD_HEALTH") == "status":
            return SimpleNamespace(status={"detail": CRED}, message="ok")
        return SimpleNamespace(status="ok", message={"detail": CRED})

    def run(self, job, settings, progress):
        progress.report(0.5, {"detail": CRED})
        return BadResult()

PLUGINS = [Plugin]
"""


def malformed_plugin(tmp_path: Path, cred: str, health: str) -> ProcessPlugin:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "malformed.py").write_text(MALFORMED_PLUGIN, encoding="utf-8")
    return ProcessPlugin(
        Manifest(
            id="preprocess.fake-malformed",
            runner="process",
            target="malformed.py:Plugin",
            env={"BAD_AUTH": cred, "BAD_HEALTH": health},
            secret_env=["BAD_AUTH"],
        ),
        tmp_path,
    )


def test_a_health_message_that_is_not_text_is_replaced_on_receipt(tmp_path: Path) -> None:
    """A health `message` that is an object is replaced by a fixed note as it arrives, so the
    health stays readable and no validation error can quote it."""
    plugin = malformed_plugin(tmp_path, "m4lfH1", "message")
    try:
        health = plugin.health()
    finally:
        plugin.close()
    assert health.status is pl.HealthStatus.OK, health
    assert health.message == "(a non-text message, not shown)"


def test_a_health_reply_that_fails_validation_gets_a_fixed_message(tmp_path: Path) -> None:
    """A health reply that fails validation (its status) is reported with a fixed message,
    never Pydantic's text, which quotes the reply."""
    plugin = malformed_plugin(tmp_path, "m4lfS2", "status")
    try:
        health = plugin.health()
    finally:
        plugin.close()
    assert health.status is pl.HealthStatus.ERROR
    assert health.message == "RuntimeError: the plugin sent a health reply that is not valid"


def test_a_malformed_progress_message_and_result_never_reach_the_job(tmp_path: Path) -> None:
    """A progress message that is an object becomes a fixed note; a result that fails
    validation fails the job with a fixed message. Neither carries the credential."""
    plugin = malformed_plugin(tmp_path, "m4lfR3", "message")
    try:
        info, progress = run_job(plugin, tmp_path / "job", "unused")
    finally:
        plugin.close()
    assert info.state is JobState.FAILED
    assert info.error == "RuntimeError: plugin error: the plugin sent a result that is not valid"
    assert "(a non-text message, not shown)" in progress
    assert all("m4lfR3" not in text for text in [info.error, *progress])


def test_sanitize_reply_checks_the_types_of_diagnostic_fields() -> None:
    """Every diagnostic field of the wrong type becomes a fixed note or a safe value."""
    cred = {"detail": "typed-cred-0041"}
    out = sanitize_reply({"ok": False, "error": cred})
    assert out["error"] == "(a non-text error, not shown)"
    progress = sanitize_reply({"event": "progress", "fraction": "typed-cred-0041", "message": cred})
    assert progress["fraction"] == 0 and progress["message"] == "(a non-text message, not shown)"
    value = sanitize_reply(
        {
            "ok": True,
            "value": {
                "message": 7,
                "error": cred,
                "issues": [cred["detail"], {"loc": [cred], "message": cred, "type": cred}],
            },
        }
    )["value"]
    assert value["message"] == "(a non-text message, not shown)"
    assert value["error"] == "(a non-text error, not shown)"
    assert "typed-cred-0041" not in json.dumps(value["issues"]), value["issues"]
    assert value["issues"][1]["type"] == "value_error"


# Every boundary `str.splitlines` splits on besides CR and LF.
SEPARATORS = [chr(c) for c in (0x2028, 0x2029, 0x85, 0x0B, 0x0C, 0x1C, 0x1D, 0x1E)]


@pytest.mark.parametrize("sep", SEPARATORS, ids=[f"U+{ord(s):04X}" for s in SEPARATORS])
def test_a_registered_value_with_a_line_separator_is_matched_whole(sep: str) -> None:
    """Retention splits where registration does (CR, LF), so a registered value holding
    another separator is replaced whole in a reply and an assistant notice, never left in pieces."""
    from komadirector.assistant.service import stopped_texts

    left, right = f"sepL{ord(sep):04x}aa", f"sepR{ord(sep):04x}bb"
    logs.register_secret(f"{left}{sep}{right}")
    reply = sanitize_reply({"ok": True, "value": {"message": f"health {left}{sep}{right} end"}})
    notice, state = stopped_texts(RuntimeError(f"agent said {left}{sep}{right}"), [])
    for text in (reply["value"]["message"], notice, state):
        assert left not in text and right not in text, repr(text)
        assert REDACTED in text, repr(text)


def test_manifest_locations_never_quote_a_key_the_author_typed(tmp_path: Path) -> None:
    """A value pasted as an `env` key or as an unknown top-level field is never copied into the
    load error, the registry's problem or the plugin list: known field names and indices only."""
    folder = tmp_path / "plugins"
    folder.mkdir()
    manifest = {
        "id": "preprocess.fake-keys",
        "runner": "process",
        "target": "x.py:P",
        "env": {"pasted-key-cred-0042": 5},
        "pastedTopCred0043": "x",
        "secretEnv": ["OK_NAME", "bad name"],
    }
    (folder / "keys.plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError) as caught:
        load_manifest(folder / "keys.plugin.json", describe=False)
    message = str(caught.value)
    assert "env.<key>" in message and "<field>" in message and "secretEnv.1" in message, message
    for typed in ("pasted-key-cred-0042", "pastedTopCred0043", "bad name"):
        assert typed not in message, message
    registry = pl.PluginRegistry()
    registry.load_folder(folder)
    assert registry.problems
    assert all("pasted" not in p.error for p in registry.problems), registry.problems


# review: the fixes below each have a test that fails when the fix is reverted.


def test_a_mixed_separator_value_registers_every_component() -> None:
    """A value split by both a CR/LF and another separator registers the whole value and each
    component at both kinds of boundary, with each component's padded and unpadded base64."""
    import base64

    ls = chr(0x2028)  # LINE SEPARATOR
    value = f"review_left71{ls}review_right71\r\nreview_tail71"
    logs.register_secret(value)
    pieces = [value, "review_left71", "review_right71", "review_tail71", f"review_left71{ls}review_right71"]
    for piece in pieces:
        assert logs.redact(f"x {piece} y") == f"x {REDACTED} y", repr(piece)
    padded = base64.b64encode(b"review_right71").decode("ascii")
    assert padded == "cmV2aWV3X3JpZ2h0NzE="
    for encoded in (padded, padded.rstrip("=")):
        assert encoded not in logs.redact(f"b64 {encoded} end"), encoded


def test_retention_matches_registered_values_before_splitting() -> None:
    """A registered value is replaced in the whole text before it is split, so a CRLF inside
    it cannot leave two pieces too short to match on their own."""
    logs.register_secret("ab\r\ncd")
    kept = logs.retained_text("before ab\r\ncd after")
    assert "ab" not in kept.replace(REDACTED, "") and "cd" not in kept.replace(REDACTED, ""), repr(kept)
    assert REDACTED in kept


@pytest.mark.parametrize("sep", SEPARATORS, ids=[f"U+{ord(s):04X}" for s in SEPARATORS])
def test_text_after_any_separator_is_a_line_of_its_own(sep: str) -> None:
    """After registered values are replaced, every `str.splitlines` boundary ends a line, so a
    folded continuation after any separator is omitted and a header's value ends at it."""
    folded = logs.retained_text(f"token=stub{sep} foldedfixture")
    assert folded == f"token={REDACTED}\n{logs.CONTINUATION_NOTE}", repr(folded)
    header = logs.retained_text(f"Authorization: dummy{sep}encoder crashed")
    assert header.split("\n")[-1] == "encoder crashed", repr(header)
    assert "dummy" not in header, repr(header)


def test_issue_locations_and_types_keep_only_safe_names() -> None:
    """An issue keeps only `loc`, `message` and `type`. Location indices and plain
    field names stay; a key that holds a registered value, a made-up key and a bool become a
    placeholder. A custom type such as `custom-v2` stays; a type that holds a registered value or
    a control character becomes `value_error`."""
    from komadirector.plugins.runners import ISSUE_KEY_PLACEHOLDER

    logs.register_secret("issueCred0357")
    issues = [
        {
            "loc": ["mode", 2, "issueCred0357", "made up key!", True, {"k": 1}],
            "message": "bad",
            "type": "custom-v2",
            "input": "issueCred0357",
            "ctx": {"secret": "issueCred0357"},
        },
        {"loc": ["mode"], "message": "bad", "type": "issueCred0357"},
        {"loc": ["mode"], "message": "bad", "type": "custom\x1bv2"},
    ]
    out = sanitize_reply({"ok": True, "value": {"issues": issues}})["value"]["issues"]
    assert set(out[0]) == {"loc", "message", "type"}
    assert out[0]["loc"] == ["mode", 2, *[ISSUE_KEY_PLACEHOLDER] * 4], out[0]["loc"]
    assert out[0]["type"] == "custom-v2"
    assert out[1]["type"] == "value_error" and out[2]["type"] == "value_error"
    assert "issueCred0357" not in json.dumps(out), out


@pytest.mark.parametrize(
    ("fraction", "expected"),
    [
        (10**400, 1.0),
        (-(10**400), 0.0),
        (float("nan"), 0.0),
        (float("inf"), 0.0),
        (2.5, 1.0),
        (-0.5, 0.0),
        (0.25, 0.25),
        (1, 1.0),
        (True, 0.0),
        ("0.5", 0.0),
    ],
)
def test_a_progress_fraction_is_finite_and_bounded(fraction: object, expected: float) -> None:
    """Pre-existing: a progress fraction is checked before conversion (`float(10**400)` raises
    OverflowError) and is a finite number in 0..1, else 0."""
    out = sanitize_reply({"event": "progress", "fraction": fraction, "message": ""})
    assert out["fraction"] == expected and isinstance(out["fraction"], float), out
    float(out["fraction"])  # what the runner does next: never raises


@pytest.mark.parametrize(
    "description",
    [
        {"id": {"debug": "describeCred0357"}},
        {"id": "describeCred0357"},
        {"id": "preprocess.fake-describe", "wireVersions": ["describeCred0357"]},
        {"id": "preprocess.fake-describe", "wireVersion": {"debug": "describeCred0357"}},
    ],
)
def test_a_rejected_description_never_quotes_the_plugin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, description: dict[str, Any]
) -> None:
    """Pre-existing: a description with the wrong id or no wire version the core speaks is refused
    with a fixed reason; neither the reason nor health carries what the plugin sent."""
    plugin = ProcessPlugin(
        Manifest(id="preprocess.fake-describe", runner="process", target="x.py:P"), tmp_path
    )
    monkeypatch.setattr(plugin, "_describe_call", lambda: description)
    try:
        with pytest.raises(pl.PluginUnavailableError) as caught:
            plugin.describe()
        health = plugin.health()
    finally:
        plugin.close()
    for text in (str(caught.value), plugin.unavailable_reason or "", health.message or ""):
        assert "describeCred0357" not in text, text
    assert plugin.unavailable_reason == str(caught.value)


# Omission rules and strict JSON-object reply checks: each has a dedicated regression test.


@pytest.mark.parametrize(
    ("text", "registered", "note"),
    [
        # A continuation line: judged as received, not once a registered value in it is masked.
        (
            "Authorization: dummy\n foldedMarkerRR1 unregistered tail",
            " foldedMarkerRR1",
            logs.CONTINUATION_NOTE,
        ),
        # A line too long: its length is the original's, not the masked line's.
        ("x" * 17_000 + " unregistered tail", "x" * 17_000, "(a line of 17018 characters, not logged)"),
        # Nested escaped quotes covered by a registered value still make the line a note.
        (
            '{"a": "{\\\\"nestedRR3\\\\": 1}" unregistered tail',
            '\\\\"nestedRR3\\\\"',
            logs.NESTED_ESCAPE_NOTE,
        ),
    ],
    ids=["continuation", "too-long", "nested-escape"],
)
def test_a_registered_match_never_admits_a_line_the_rules_omit(text: str, registered: str, note: str) -> None:
    """Each omission rule judges the original line, so masking a registered value in
    it cannot admit the rest of a line that would have been left out."""
    logs.register_secret(registered)
    kept = logs.retained_text(text)
    assert "unregistered tail" not in kept, repr(kept)
    assert kept.split("\n")[-1] == note, repr(kept)


def test_a_registered_match_across_lines_is_masked_per_original_line() -> None:
    """A registered value across a separator is masked in each original line it
    covers; the next line is still judged as received (a continuation stays a note) and a header's
    value still ends at its own line's end."""
    ls = chr(0x2028)  # LINE SEPARATOR
    logs.register_secret(f"acrossLeftRR4{ls}acrossRightRR4")
    kept = logs.retained_text(f"Authorization: acrossLeftRR4{ls}acrossRightRR4 visible{ls} indented tail")
    assert kept.split("\n") == [
        f"Authorization: {REDACTED}",
        f"{REDACTED} visible",
        logs.CONTINUATION_NOTE,
    ], repr(kept)


def _described_plugin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, validate_value: object
) -> ProcessPlugin:
    from komadirector.plugins import wire

    plugin = ProcessPlugin(Manifest(id="preprocess.fake-pairs", runner="process", target="x.py:P"), tmp_path)
    description = {
        "id": plugin.id,
        "wireVersions": list(plugin.supported_wire_versions),
        "settingsSchema": {"type": "object", "properties": {"mode": {"type": "string"}}},
    }
    assert wire.negotiate_wire_version(description, plugin.supported_wire_versions) is not None

    def request(message: dict[str, Any], timeout: float) -> object:
        return description if message["op"] == "describe" else validate_value

    monkeypatch.setattr(plugin, "_request", request)
    return plugin


def test_a_validate_reply_that_is_not_an_object_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A validate reply that is a list of pairs (which `dict()` would accept, after
    sanitizing skipped it) is refused with a fixed protocol error that never quotes it."""
    cred = "registeredFixture357"
    logs.register_secret(cred)
    pairs = [["ok", False], ["issues", [{"loc": [cred], "type": cred, "message": cred}]]]
    plugin = _described_plugin(tmp_path, monkeypatch, pairs)
    with pytest.raises(RuntimeError) as caught:
        plugin.check_settings({})
    assert str(caught.value) == "plugin error: the plugin sent a validate reply that is not a JSON object"
    assert cred not in str(caught.value)


def test_an_object_validate_reply_keeps_its_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A valid object reply is passed on with its settings intact."""
    plugin = _described_plugin(tmp_path, monkeypatch, {"ok": True, "settings": {"mode": "kept-as-is"}})
    assert plugin.check_settings({}).model_dump().get("mode") == "kept-as-is"


def test_a_describe_reply_that_is_not_an_object_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A describe reply that is a list of pairs is refused with a fixed reason."""
    plugin = ProcessPlugin(Manifest(id="preprocess.fake-pairs", runner="process", target="x.py:P"), tmp_path)
    monkeypatch.setattr(plugin, "_request", lambda message, timeout: [["id", "registeredFixture358"]])
    with pytest.raises(pl.PluginUnavailableError) as caught:
        plugin.describe()
    assert str(caught.value) == "the plugin sent a description that is not a JSON object"
    assert plugin.unavailable_reason == str(caught.value)
