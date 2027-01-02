"""A message whose hand-off to the agent fails leaves an assistant the user can send to again.

The message is in the conversation by then, so nothing of its text is taken away: the request fails,
which brings the text back into the message box, and a notice says that the agent did not get it.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest
from test_assistant_save_nonblocking import DEFAULT_WAIT, App, app, disk

__all__ = ["app", "disk"]  # fixtures

SECRET = "private words"


def fail_once(app: App, monkeypatch: pytest.MonkeyPatch, where: str) -> None:
    """The next hand-off fails: as its "busy" is announced, or as the message goes to the agent's queue."""
    failed: list[str] = []

    def first() -> bool:
        if failed:
            return False
        failed.append(where)
        return True

    if where == "announcing":
        publish = app.assistant._publish_event

        def broken_publish(event: dict[str, Any]) -> None:
            if event.get("assistant", {}).get("state") == "busy" and first():
                raise RuntimeError(SECRET)
            publish(event)

        monkeypatch.setattr(app.assistant, "_publish_event", broken_publish)
    else:
        thread = app.assistant._thread
        loop = thread.loop
        assert loop is not None
        schedule = loop.call_soon_threadsafe

        class ClosingLoop:
            """The agent's loop, which takes nothing at the first call, like one that closed."""

            def call_soon_threadsafe(self, *args: Any) -> Any:
                if first():
                    raise RuntimeError(SECRET)
                return schedule(*args)

        monkeypatch.setattr(thread, "loop", ClosingLoop())


@pytest.mark.parametrize("where", ["announcing", "queueing"])
def test_the_user_can_send_again_after_a_failed_handoff(
    app: App, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, where: str
) -> None:
    _, agent, _, tid = app.start_session()
    fail_once(app, monkeypatch, where)
    with caplog.at_level(logging.DEBUG, "komadirector.assistant"):
        r = app.post("/assistant/prompt", {"text": SECRET, "clientId": "first"})
    assert r.status_code == 409, r.text
    assert "did not reach the agent" in r.json()["error"]["message"]
    status = app.get("/assistant").json()
    assert status["state"] == "ready", "nothing runs, so nothing may look busy"
    assert not agent.asked.is_set()
    assert [(e["kind"], e["title"]) for e in status["entries"]] == [("user", ""), ("notice", "Not sent")]
    assert app.assistant.holds_unsaved(app.folder), "the text is in no file yet"
    found = [r.getMessage() for r in caplog.records if "could not be handed" in r.getMessage()]
    assert len(found) == 1 and "RuntimeError" in found[0]
    assert not any(SECRET in r.getMessage() for r in caplog.records if not getattr(r, "raw", False))

    app.say(agent, "again")
    app.finish_turn(agent)
    saved = app.saved(tid)
    assert saved is not None
    assert [e["text"] for e in saved.entries if e["kind"] == "user"] == [SECRET, "again"]
    assert not app.assistant.holds_unsaved(app.folder)


def test_a_message_that_was_not_handed_over_is_saved_when_the_app_quits(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worst moment: the user quits right after the failure, before anything else saved it."""
    _, _, _, tid = app.start_session()
    fail_once(app, monkeypatch, "queueing")
    assert app.post("/assistant/prompt", {"text": "kept"}).status_code == 409
    assert app.saved(tid) is None
    app.portal_call(app.assistant.stop, what="quit", seconds=3 * DEFAULT_WAIT)
    saved = app.saved(tid)
    assert saved is not None and saved.entries[0]["text"] == "kept"
    assert not app.assistant.holds_unsaved(app.folder)
