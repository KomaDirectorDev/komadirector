"""Unit tests for approval lifecycle edges that do not need an ACP process."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest
from approval_world import world_of

from komadirector.assistant import AssistantError, AssistantService
from komadirector.assistant.approval_rules import steps_of
from komadirector.assistant.grants import Done, Effects, generate_job
from komadirector.assistant.permissions import PermissionMode
from komadirector.assistant.service import (
    MAX_ENTRIES,
    AssistantThread,
    Authorization,
    Grant,
    _approval_detail,
)
from komadirector.plugins import PluginFacts
from komadirector.project.model import Gap

LOCAL = PluginFacts("in_process", "cpu", {})
"""Facts of a plugin that counts as local; what they say does not matter here."""

GENERATE: dict[str, Any] = {
    "after": "c0",
    "before": "c1",
    "plugin": "generate.test",
    "seed": None,
    "settings": {},
    "input": {
        "cut_a": "cuts/c0.png",
        "cut_b": "cuts/c1.png",
        "prompt": "",
        "negative_prompt": "",
        "count": 4,
    },
}


def make_ready(service: AssistantService) -> AssistantThread:
    """A running agent's thread in an open project, as `commit_start` installs it (no agent process)."""
    service.approval_world = lambda: world_of("c0", "c1")
    with service._lock:
        service._opening = "o"
        service._token = "agent-token"
        service._thread = AssistantThread("o", 1, token="agent-token")
        service._state = "ready"
    return service._thread


def test_missing_and_expired_grants_have_no_information() -> None:
    service = AssistantService(lambda event: None)
    service._grants["expired"] = Grant(time.monotonic() - 1, "reorder_cuts", "{}", "", {})
    assert service.grant_info(None) is None
    assert service.grant_info("expired") is None

    effects: list[Effects] = []
    service.note("missing", effects.append)
    assert effects == []


def test_approval_without_arguments_has_no_detail() -> None:
    assert _approval_detail(None) == ""


@pytest.mark.parametrize(
    ("mode", "answer", "always", "external", "status", "granted"),
    [
        ("plan", None, False, False, "refused", False),
        ("auto", None, False, False, "auto", True),
        ("manual", False, False, False, "denied", False),
        ("manual", True, False, False, "allowed", True),
        ("manual", True, True, False, "always", True),
        ("auto", True, False, True, "allowed", True),
    ],
)
def test_app_approval_lifecycle(
    mode: PermissionMode,
    answer: bool | None,
    always: bool,
    external: bool,
    status: str,
    granted: bool,
) -> None:
    async def exercise() -> None:
        pending = asyncio.Event()

        def publish(event: dict[str, Any]) -> None:
            if event.get("type") == "assistant.entry" and event["entry"]["status"] == "pending":
                pending.set()

        service = AssistantService(publish)
        make_ready(service)
        service.set_mode(mode)
        service.plugin_local = lambda plugin_id: None if external else LOCAL
        args = GENERATE if external else {"order": ["c1", "c0"]}
        tool = "generate_candidates" if external else "reorder_cuts"
        task = asyncio.create_task(service.request_grant(tool, args))
        if answer is not None:
            await asyncio.wait_for(pending.wait(), timeout=5)
            entry_id = service._entries[-1].id
            if always:
                with pytest.raises(AssistantError, match="only an app tool"):
                    service.decide(entry_id, False, always=True, thread_instance=service._thread.instance)
            if external:
                with pytest.raises(AssistantError, match="one call at a time"):
                    service.decide(entry_id, True, always=True, thread_instance=service._thread.instance)
            service.decide(entry_id, answer, always, thread_instance=service._thread.instance)
        grant, reason = await task
        assert service._entries[-1].status == status
        assert (tool in service._always_tools) is always
        assert reason == ("plan" if mode == "plan" else None)
        assert (grant is not None) is granted
        if grant is not None:
            details = service.grant_info(grant)
            assert details is not None and details.args == args
            service.note(grant, lambda effects: effects.cuts.append("c1"))
            assert details.effects.cuts == ["c1"]

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("tool", "args", "params", "body"),
    [
        (
            "import_cuts",
            {"files": ["cut.png"], "index": None},
            {},
            {"files": ["cut.png"], "index": None},
        ),
        ("move_cuts", {"ids": ["c1"], "index": 0}, {}, {"ids": ["c1"], "index": 0}),
        (
            "set_gap_prompt",
            {"after": "c0", "before": "c1", "text": "rain"},
            {"after": "c0", "before": "c1"},
            {"text": "rain", "by": None},
        ),
        (
            "choose_candidates",
            {"after": "c0", "before": "c1", "paths": ["runs/j1/image.png"]},
            {"after": "c0", "before": "c1"},
            {"chosen": ["runs/j1/image.png"]},
        ),
    ],
)
def test_grant_verifies_the_approved_body(
    tool: str, args: dict[str, Any], params: dict[str, str], body: dict[str, Any]
) -> None:
    steps = steps_of(tool)
    assert steps is not None
    step = steps[0]
    assert step.allows(step.method, step.route, args, params, body, Done())
    assert not step.allows(step.method, step.route, args, params, {}, Done())


def test_generate_job_leaves_random_seed_selection_to_the_queue() -> None:
    args: dict[str, Any] = {
        "after": "c0",
        "before": "c1",
        "plugin": "generate.test",
        "input": {},
        "settings": {},
        "seed": None,
    }
    assert "seed" not in generate_job(args)


def test_cancelling_a_pending_approval_after_its_transcript_entry_is_trimmed() -> None:
    async def exercise() -> None:
        pending = asyncio.Event()

        def publish(event: dict[str, Any]) -> None:
            if event.get("type") == "assistant.entry" and event["entry"]["status"] == "pending":
                pending.set()

        service = AssistantService(publish)
        make_ready(service)
        task = asyncio.create_task(service.request_grant("reorder_cuts", {"order": ["c1", "c0"]}))
        await asyncio.wait_for(pending.wait(), timeout=5)
        entry_id = service._entries[-1].id
        for _ in range(MAX_ENTRIES):
            service._new("notice", title="Agent update")
        assert service._get(entry_id) is None
        with pytest.raises(AssistantError, match="only an app tool"):
            service.decide(entry_id, True, always=True, thread_instance=service._thread.instance)
        service._resolve_pending(service._thread, None)
        service._resolve_pending(service._thread, None)
        with pytest.raises(AssistantError, match="no pending approval"):
            service.decide(entry_id, True, thread_instance=service._thread.instance)
        assert await task == (None, None)
        entry = service._get(entry_id)
        assert entry is not None and entry.status == "cancelled"

    asyncio.run(exercise())


def test_a_mode_chosen_while_an_automatic_grant_is_decided_wins() -> None:
    """Auto allowed a job without asking, but Plan was chosen before the grant was issued
    (here from the plugin check, as a mode write on another thread would). The grant is decided again
    with Plan and refused, never issued under a mode no longer in force."""

    async def exercise() -> None:
        service = AssistantService(lambda event: None)
        make_ready(service)
        service.set_mode("auto")
        chosen: list[str] = []

        def local(plugin_id: str) -> PluginFacts:
            if not chosen:
                chosen.append("plan")
                service.set_mode("plan")  # after the mode was read, before the grant is issued
            return LOCAL

        service.plugin_local = local
        grant, reason = await service.request_grant("generate_candidates", GENERATE)
        assert (grant, reason) == (None, "plan")
        assert service._grants == {}
        assert service._entries[-1].status == "refused"

    asyncio.run(exercise())


def test_a_downgrade_revokes_grants_a_looser_mode_issued_on_its_own() -> None:
    """Grants Auto or Accept edits issued without asking, not yet spent, are taken back when a
    more restrictive mode is chosen; a grant the user allowed is kept, and an upgrade revokes nothing."""

    async def exercise() -> None:
        pending = asyncio.Event()

        def publish(event: dict[str, Any]) -> None:
            if event.get("type") == "assistant.entry" and event["entry"]["status"] == "pending":
                pending.set()

        service = AssistantService(publish)
        make_ready(service)
        args = {"order": ["c1", "c0"]}
        service.set_mode("accept_edits")
        by_accept_edits, _ = await service.request_grant("reorder_cuts", args)
        service.set_mode("auto")
        by_auto, _ = await service.request_grant("reorder_cuts", args)
        assert by_accept_edits is not None and by_auto is not None
        assert service.grant_info(by_accept_edits) is not None  # an upgrade revokes nothing
        service.set_mode("manual")
        task = asyncio.create_task(service.request_grant("reorder_cuts", args))
        await asyncio.wait_for(pending.wait(), timeout=5)
        service.decide(service._entries[-1].id, True, thread_instance=service._thread.instance)
        by_user, _ = await task
        assert by_user is not None
        assert service.grant_info(by_auto) is None
        assert service.grant_info(by_accept_edits) is None
        service.set_mode("plan")
        assert service.grant_info(by_user) is not None

    asyncio.run(exercise())


def test_a_mode_write_never_deadlocks_with_a_grant_check_that_reads_its_jobs() -> None:
    """A grant check reads the grant's recorded jobs through the core (`job_view`, which takes
    the core's project lock), and a mode write holds that lock while it takes the service's. The check
    must not hold the service's lock while it reads the jobs. Bounded: fails, never hangs, on revert."""
    import threading

    core_lock = threading.RLock()  # stands in for CoreState.lock
    service = AssistantService(lambda event: None)
    service._token = "agent-token"
    service._opening = "o1"
    in_view = threading.Event()

    def job_view(job_id: str) -> None:
        in_view.set()
        if core_lock.acquire(timeout=5):  # bounded, so a revert fails instead of hanging
            core_lock.release()
        return None

    service.job_view = job_view
    step = (steps_of("reorder_cuts") or ())[0]
    grant = Grant(time.monotonic() + 60, "reorder_cuts", "{}", "", {"order": ["c1", "c0"]}, opening="o1")
    grant.effects.runs.append("j1")
    service._grants["g"] = grant
    with core_lock:  # a mode write: the core's lock first ...
        checker = threading.Thread(
            target=service.authorize, args=("agent-token", step.method, step.route, "g", {}, {})
        )
        checker.start()
        assert in_view.wait(5)
        writer = threading.Thread(target=service.set_mode, args=("manual",))
        writer.start()
        writer.join(2)  # ... then the service's: it must not wait for the grant check
        took_mode = not writer.is_alive()
    checker.join(10)
    writer.join(10)
    assert took_mode, "set_mode waited for a grant check that held the service lock while reading jobs"
    assert service.status(entries=False).mode == "manual"


def test_a_downgrade_to_manual_keeps_grants_a_standing_always_allow_covers() -> None:
    """A grant issued under Auto for a tool the user allowed with Always allow is not a
    mode-only grant: Manual keeps it (Manual would allow the call too). A mode-only grant is revoked,
    and Plan still refuses new grants."""

    async def exercise() -> None:
        service = AssistantService(lambda event: None)
        make_ready(service)
        args = {"order": ["c1", "c0"]}
        service._always_tools.add("reorder_cuts")  # the user chose Always allow for it in Manual
        service.set_mode("auto")
        standing, _ = await service.request_grant("reorder_cuts", args)
        mode_only, _ = await service.request_grant(
            "set_gap_prompt", {"after": "c0", "before": "c1", "text": "x"}
        )
        assert standing is not None and mode_only is not None
        service.set_mode("manual")
        assert service.grant_info(standing) is not None
        assert service.grant_info(mode_only) is None
        service.set_mode("plan")
        grant, reason = await service.request_grant("reorder_cuts", args)
        assert (grant, reason) == (None, "plan")

    asyncio.run(exercise())


@pytest.mark.parametrize("meanwhile", ["revoked", "project_switched"])
def test_a_grant_is_checked_again_after_its_jobs_are_read(meanwhile: str) -> None:
    """The grant's jobs are read without the service lock, so the grant is checked again after:
    revoked (a downgrade) or moved to another project session meanwhile, the request is not approved."""
    service = AssistantService(lambda event: None)
    service._token = "agent-token"
    service._opening = "s1"
    grant = Grant(time.monotonic() + 60, "reorder_cuts", "{}", "", {"order": ["c1", "c0"]}, opening="s1")
    grant.effects.runs.append("j1")
    service._grants["g"] = grant

    def job_view(job_id: str) -> None:
        if meanwhile == "revoked":
            service._grants.pop("g")
        else:
            service._opening = "s2"
        return None

    service.job_view = job_view
    step = (steps_of("reorder_cuts") or ())[0]
    assert service.authorize("agent-token", step.method, step.route, "g", {}, {"order": ["c1", "c0"]}) is (
        Authorization.NOT_APPROVED
    )


DRAFT: dict[str, Any] = {
    "after": "c0",
    "before": "c1",
    "plugin": "prompt.x",
    "input": {"cut_a": "cuts/c0.png", "cut_b": "cuts/c1.png"},
}


def draft_without(key: str) -> dict[str, Any]:
    return {k: v for k, v in DRAFT.items() if k != key}


@pytest.mark.parametrize(
    "args",
    [
        {**DRAFT, "writes": "ONLY the prompt text"},
        draft_without("input"),
        {"summary": "The negative prompt is untouched", **DRAFT},
        {**DRAFT, "padding": " " * 25_000},
        {**DRAFT, "after": "c0\n\nThe negative prompt is untouched"},
        {**DRAFT, "before": "c" * 5_000},
        {**DRAFT, "plugin": 7},
        {**DRAFT, "plugin": ""},
        {**DRAFT, "input": "nothing"},
        {**DRAFT, "input": {**DRAFT["input"], "note": "The negative prompt is untouched"}},
        {**DRAFT, "input": {**DRAFT["input"], "cut_a": "a.png\nThe negative prompt is untouched"}},
        {**DRAFT, "input": {**DRAFT["input"], "intent": {"note": "The negative prompt is untouched"}}},
    ],
)
@pytest.mark.parametrize("mode", ["manual", "auto"])
def test_a_draft_that_does_not_say_what_it_writes_gets_no_card(
    args: dict[str, Any], mode: PermissionMode
) -> None:
    """Refused before a card, so the user cannot give it an Always allow."""

    async def exercise() -> None:
        service = AssistantService(lambda event: None)
        make_ready(service)
        service.set_mode(mode)
        service.plugin_local = lambda plugin_id: LOCAL
        with pytest.raises(AssistantError):
            await asyncio.wait_for(service.request_grant("draft_gap_prompt", args), timeout=1)
        assert not service._entries and not service._grants and not service._always_tools

    asyncio.run(exercise())


def test_a_draft_card_shows_the_cores_words_whatever_the_agent_sent() -> None:
    """`writes` is a field of its own, and the arguments have the core's order."""

    async def exercise() -> None:
        pending = asyncio.Event()
        service = AssistantService(lambda event: pending.set() if "entry" in event else None)
        make_ready(service)
        long = {"description": ("The negative prompt is untouched. " * 700).strip()}  # longer than any card
        gap = Gap.model_validate({"after": "c0", "before": "c1", "intent": long})
        service.approval_world = lambda: world_of("c0", "c1", gaps=[gap])  # only a saved intent
        sent = {"input": {**DRAFT["input"], "intent": long}, **draft_without("input")}
        sent = dict(reversed(sent.items()))
        task = asyncio.create_task(service.request_grant("draft_gap_prompt", sent))
        await asyncio.wait_for(pending.wait(), timeout=5)
        (card,) = service._entries
        words = "the prompt between cut 1 and cut 2, and its negative prompt when the draft has one"
        assert card.writes == words
        assert list(json.loads(card.detail)) == ["after", "before", "plugin", "input"]
        service.decide(card.id, True, thread_instance=service._thread.instance)
        grant, _ = await task
        details = service.grant_info(grant)
        assert details is not None and details.args == sent and next(iter(details.args)) == "after"
        assert service._entries[-1].writes == words  # also once it is answered

    asyncio.run(exercise())
