"""Workflow-pack inspection, validation/staging, editing and trust routes.

Every change runs as one operation in the open owner's queue (docs/design/project-opening-queue.md,
"Registry and workflow edits"): validation stages a proposal bound to the opening and the exact plugin
instance that validated it; Apply, Create and Revert write with an authoritative conditional write (the
store that holds the pack compares the staged base with the live one under its own lock) and reload
the affected plugins in the same slot, so no later operation sees the old provider.

A write has one of three outcomes. **Committed**: the approval is spent and the proposal dropped.
**Refused** before anything was written (`WorkflowEditError`, including a changed base): the approval
is given back and the proposal stays, unless its base changed. **Unknown** (a remote call that was
sent and got no usable answer): the approval is spent, the proposal dropped, and writes to that pack
are fenced in the core's recovery journal until the remote confirms what happened. The assistant
grant ledger builds on these outcomes.

An answer counts only for the pack the request named: the approval covers that pack and no
other. A write whose result names another pack is not taken as committed: nothing is trusted for either
pack, the approval is spent, the requested pack is fenced and only that pack is announced (so clients
read its fence), never the other one. An outcome lookup settles the fence only with a committed result
for the requested pack or a bare `not_applied`; any other answer keeps it fenced. The pack ids of such a
mismatch (a write's or lookup's answer, an Apply mapping that names another pack) stay out of
default-level logs, and so does the id a provider's validation gives a new pack. Any value from outside
(such an id or role, the id a Create asks for, a pack's node names) reaches a log line or an error message
only through `logs.outside`.

Trust: only an Apply or Create into the project folder records trust, for the hashes the request
approved. An Apply does so only when the pack it edits needs no confirmation: a pack of the project must be
trusted with exactly the hashes the edit was validated against and is written over (`_base_confirmed`).
And both an Apply and a Create do so only when the user made the change in the app or allowed it on its card
(`CoreState.seen_by_user`), not when the assistant made it without one (Auto, an earlier Always allow).
Otherwise the pack is written, stays unconfirmed and the change's note says why. A write to a
remote store records none, in its answer or in an outcome lookup: a remote's hashes are its own word, also
those of its validation, and a trust record counts for any project-folder pack with that id and those
hashes. A result with other hashes than the approved ones is an unknown outcome.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, cast

from fastapi import APIRouter, Query, Request

from .. import plugins as pl
from ..assistant.grants import Effects
from ..logs import outside
from ..project.errors import ProjectWriteError
from ..workflow_journal import PendingWorkflowWrite, WorkflowJournalError
from .models import (
    ProjectPluginTrustView,
    TrustPluginRequest,
    WorkflowApplyRequest,
    WorkflowCreateRequest,
    WorkflowRevertRequest,
    WorkflowStageView,
    WorkflowValidateRequest,
)
from .route_support import Auth, PluginNotFoundError, note_effects
from .state import OPENING_NONE, CoreState, NoProjectOpenError

log = logging.getLogger(__name__)


def _require_editable(state: CoreState, plugin_id: str) -> pl.WorkflowEditable:
    plugin = state.plugins.get(plugin_id)
    if plugin is None:
        raise PluginNotFoundError(f"no plugin {outside(plugin_id)}")
    if not pl.is_workflow_editable(plugin):
        raise pl.WorkflowEditError(f"plugin {outside(plugin_id)} does not support workflow editing")
    return cast(pl.WorkflowEditable, plugin)


@contextmanager
def _selected(
    state: CoreState, plugin_id: str | None, *, write: bool
) -> Iterator[tuple[pl.WorkflowEditable | None, Path | None, str]]:
    """The editable plugin, the folder its pack lives in and the opening, selected after the request's
    opening check (in an operation's slot: the owner's live state). In-process packs live in the open
    project folder (a write needs one); remote plugins keep theirs on the remote (folder None)."""
    with state.guard(write=write) as op:
        plugin = _require_editable(state, plugin_id) if plugin_id is not None else None
        remote = plugin is not None and pl.runner_of(plugin) == pl.REMOTE
        folder = None if remote or op is None else op.folder
        if write and plugin is not None and not remote and op is None:
            raise NoProjectOpenError("no project is open")
        yield plugin, folder, op.opening if op is not None else OPENING_NONE


def _pid(plugin: object) -> str:
    return str(getattr(plugin, "id", "?"))


def _require_writable(state: CoreState, plugin: pl.WorkflowEditable) -> None:
    """Editing is opt-in: the provider must compare and write atomically. Refused before dispatch."""
    if not pl.supports_conditional_write(plugin):
        log.info("workflow edit refused: plugin %s has no conditional writes", outside(_pid(plugin)))
        state.release_grant()
        raise pl.WorkflowEditError(
            f"plugin {outside(_pid(plugin))} can be read and run, but not edited: it cannot compare "
            "and write a workflow atomically"
        )


def _fenced(state: CoreState, plugin: object, pack_id: str) -> PendingWorkflowWrite | None:
    """The unconfirmed write that fences `pack_id`, raising when the fence cannot be read."""
    target = pl.workflow_target(plugin)
    if target is None:
        return None
    try:
        return state.workflow_journal.pending(target, pack_id)
    except WorkflowJournalError as e:
        state.release_grant()
        raise pl.WorkflowTargetFencedError(f"edits of {outside(pack_id)} wait: {e}") from None


def _reconcile(state: CoreState, plugin: object, pack_id: str, folder: Path | None = None) -> None:
    """In the slot, before anything is staged or sent: settle an earlier unknown outcome of `pack_id`.

    A local pack is fenced only for the project folder whose reload failed (`refresh_fenced`).
    For a remote pack, the pack's store is asked what became of the journaled write (within the write
    budget). A committed write is settled as committed, and nothing is trusted for it; one that
    was not applied is fenced there for good and cleared here. While nobody can say, edits stay
    refused (`WorkflowTargetFencedError`); reads and jobs keep working.
    """
    pack = outside(pack_id)
    target = pl.workflow_target(plugin)
    if target is None:
        if pl.runner_of(plugin) != pl.REMOTE and state.is_refresh_fenced(pack_id, folder):
            state.release_grant()
            raise pl.WorkflowTargetFencedError(
                f"edits of {pack} wait: the pack did not reload after its last write; "
                "repair the workflow file, then open the project again"
            )
        return
    entry = _fenced(state, plugin, pack_id)
    if entry is None:
        return
    resolve = getattr(plugin, "resolve_workflow_operation", None)
    try:
        if not callable(resolve):
            raise pl.WorkflowOutcomeUnknownError("this provider cannot resolve an earlier write")
        outcome = cast(pl.WorkflowOperationOutcome, resolve(entry.operation_key))
    except (pl.WorkflowOutcomeUnknownError, pl.PluginUnavailableError) as e:
        log.warning("workflow edit of %s refused: an earlier write's outcome is still unknown", pack)
        state.release_grant()
        raise pl.WorkflowTargetFencedError(
            f"edits of {pack} wait until {outside(entry.plugin_id)} confirms what became of an earlier "
            f"{entry.action}; try again later ({e})"
        ) from None
    written = outcome.result
    committed = outcome.status == "committed" and written is not None and written.plugin_id == pack_id
    not_applied = outcome.status == "not_applied" and written is None
    if not (committed or not_applied):
        # only a committed result for this pack, or a bare not_applied, settles the write. An
        # answer for another pack, a committed answer without a result or a not_applied one with a
        # result contradicts itself: trust nothing and keep the fence.
        log.error(
            "earlier workflow %s of %s: the outcome lookup gave no usable answer for this pack; "
            "edits stay fenced",
            entry.action,
            pack,
        )
        log.debug(
            "earlier workflow %s of %s: lookup answered status %s for pack %s",
            entry.action,
            pack,
            outside(outcome.status),
            outside(written.plugin_id) if written is not None else "none",
        )
        state.release_grant()
        about = f"for pack {outside(written.plugin_id)}" if written is not None else "without a result"
        raise pl.WorkflowTargetFencedError(
            f"edits of {pack} wait: {outside(entry.plugin_id)} answered {outcome.status} {about} when asked "
            f"about an earlier {entry.action} of {pack}; its outcome is still unknown"
        )
    if committed:
        log.info("earlier workflow %s of %s resolved as committed", entry.action, pack)
        state.count_pack_write(pack_id)  # maybe only after an approval given since its outcome was lost
    else:
        log.info("earlier workflow %s of %s resolved as not applied", entry.action, pack)
    try:
        state.workflow_journal.settle(entry.target, pack_id)
    except WorkflowJournalError as e:
        state.release_grant()
        raise pl.WorkflowTargetFencedError(f"edits of {pack} wait: {e}") from None
    state._publish_plugins_changed([pack_id])


def _bound(
    written: pl.WorkflowWriteResult, *, pack_id: str, action: str, approved: tuple[str, str] | None
) -> pl.WorkflowWriteResult:
    """`written` when it is the result of writing `pack_id`, the pack the request named and the user
    approved; otherwise raise `WorkflowOutcomeUnknownError`.

    A store that answers for another pack may or may not have written the requested one, so the answer
    is not taken as committed: `_write` settles it as an unknown outcome (approval spent, proposal
    dropped, the requested pack fenced and announced), and nothing is trusted or announced under the
    other pack's id.

    `approved` holds the workflow and mapping hash of the approved proposal (None for a revert, which
    has none). An answer that names another hash is an unknown outcome too. One that leaves a
    hash out stays committed, and nothing is trusted for it.
    """
    pack = outside(pack_id)
    if written.plugin_id == pack_id:
        answered = (written.after_workflow_hash, written.after_mapping_hash)
        if approved is None or all(a is None or a == b for a, b in zip(answered, approved, strict=True)):
            return written
        log.error(
            "workflow %s of %s answered with other hashes than approved; counted as an unknown outcome",
            action,
            pack,
        )
        raise pl.WorkflowOutcomeUnknownError(
            f"the {action} of {pack} answered with other hashes than the approved ones; its outcome "
            "is unknown and edits of this pack wait until it is confirmed"
        )
    log.error("workflow %s of %s answered for another pack; counted as an unknown outcome", action, pack)
    log.debug("workflow %s of %s answered for pack %s", action, pack, outside(written.plugin_id))
    raise pl.WorkflowOutcomeUnknownError(
        f"the {action} of {pack} answered for pack {outside(written.plugin_id)}; its outcome is "
        "unknown and edits of this pack wait until it is confirmed"
    )


def _write(
    state: CoreState,
    plugin: pl.WorkflowEditable,
    *,
    pack_id: str,
    action: str,
    proposal_id: str | None,
    approved: tuple[str, str] | None,
    send: Callable[[str], pl.WorkflowWriteResult],
    folder: Path | None = None,
) -> pl.WorkflowWriteResult:
    """Run one conditional write in the slot and settle it as committed, refused or unknown.

    A remote write is journaled before it is sent (keyed by target and pack) and `send` gets the
    operation key. See the module docstring for what each outcome settles. The returned result is
    always for `pack_id` and, when `approved` is given, never names other hashes: any other answer
    settles as unknown (`_bound`).
    """
    pack = outside(pack_id)
    state.check_grant()  # a grant withdrawn since authorization writes nothing (403)
    target = pl.workflow_target(plugin)
    key = uuid.uuid4().hex
    if target is not None:
        try:
            state.workflow_journal.begin(target, pack_id, _pid(plugin), key, action)
        except WorkflowJournalError as e:
            state.release_grant()
            raise pl.WorkflowEditError(f"the {action} was not sent: {e}") from None

    def settle_journal() -> None:
        if target is None:
            return
        try:
            state.workflow_journal.settle(target, pack_id)
        except WorkflowJournalError:
            log.error("workflow %s of %s settled but the journal kept it; it is resolved again", action, pack)

    try:
        written = _bound(send(key), pack_id=pack_id, action=action, approved=approved)
    except (pl.WorkflowEditError, pl.PluginUnavailableError) as e:
        # A confirmed refusal: nothing was written.
        settle_journal()
        if isinstance(e, pl.WorkflowBaseChangedError):
            state.withdraw_grant()  # what was approved is gone, also when it comes back later
            if proposal_id is not None:
                state.proposals.discard(proposal_id)  # its base is gone: it can never be written
        else:
            state.release_grant()
        log.info("workflow %s of %s refused before it wrote anything (%s)", action, pack, type(e).__name__)
        raise
    except BaseException as e:
        # Sent, or may have been: count it as done, never reuse the approval or the proposal, and
        # hold further writes to this pack until the outcome is known.
        if target is not None:
            state.workflow_journal.mark_unknown(target, pack_id)
        else:
            fence_folder = folder
            if fence_folder is None:
                current = state.snapshot.project
                fence_folder = current.folder if current is not None else None
            state.fence_refresh(pack_id, fence_folder)  # a reload reads the project folder: the authority
        state.spend_grant()
        if proposal_id is not None:
            state.proposals.discard(proposal_id)
        log.warning("workflow %s of %s has an unknown outcome (%s)", action, pack, type(e).__name__)
        state.pack_written(pack_id, known=False)
        state._publish_plugins_changed([pack_id])
        if isinstance(e, Exception) and not isinstance(e, pl.WorkflowOutcomeUnknownError):
            raise pl.WorkflowOutcomeUnknownError(
                f"the {action} of {pack} failed midway; its outcome is unknown and edits of this "
                "pack wait until it is confirmed"
            ) from None
        raise
    settle_journal()
    state.spend_grant()
    if proposal_id is not None:
        state.proposals.discard(proposal_id)
    return written


def _refresh(
    state: CoreState, plugin: object, folder: Path | None, written: pl.WorkflowWriteResult
) -> pl.WorkflowWriteResult:
    """After a committed write, in the same slot: make the registry serve the written pack.

    A project-folder pack is reloaded at once (a queued swap of this owner). If that fails, the write
    stays committed, the answer says so (`refreshError`) and further edits of the pack wait until the
    workflow file is repaired and the project is opened again. A remote pack is refreshed by its
    runner; clients are told to read again.
    """
    if pl.runner_of(plugin) == pl.REMOTE:
        state.pack_written(written.plugin_id)
        state._publish_plugins_changed([written.plugin_id])
        return written
    error: str | None = None
    try:
        state.reload_project_plugins()
        served = state.plugins.get(written.plugin_id)
        if served is None:
            error = "the written pack did not load"
        elif not written.deactivated and written.after_workflow_hash and pl.is_workflow_editable(served):
            # The registered instance must now serve exactly what was written.
            view = cast(pl.WorkflowEditable, served).read_workflow_pack(folder)
            if (view.workflow_hash, view.mapping_hash) != (
                written.after_workflow_hash,
                written.after_mapping_hash,
            ):
                error = "the written pack did not load"
    except Exception as e:
        error = f"the plugins could not be reloaded ({type(e).__name__})"
    state.pack_written(written.plugin_id, known=error is None)
    if error is None:
        return written
    state.fence_refresh(written.plugin_id, folder)
    log.error("workflow pack %s written but not reloaded: %s", outside(written.plugin_id), error)
    state._publish_plugins_changed([written.plugin_id])
    return written.model_copy(update={"refresh_error": error})


def _note(state: CoreState, request: Request, written: pl.WorkflowWriteResult, diff: list[str]) -> None:
    def note(effects: Effects) -> None:
        effects.before_workflow_hash = written.before_workflow_hash
        effects.after_workflow_hash = written.after_workflow_hash
        effects.before_mapping_hash = written.before_mapping_hash
        effects.after_mapping_hash = written.after_mapping_hash
        effects.workflow_revision = written.revision
        effects.workflow_diff = diff

    note_effects(state, request, note)


def _base_confirmed(state: CoreState, plugin: object, plugin_id: str, base: pl.WorkflowBase) -> bool:
    """Whether the pack an Apply edits may run without a question: call in the slot, before the write.

    A pack that is not the project's own (built-in, or the user's) needs no confirmation. One of the
    project needs a trust record for exactly `base`. The write is made only over `base`, compared under
    the store's lock, so the pack judged here is the one that is edited. Anything unclear counts as not
    confirmed: another plugin under the id, missing hashes, records that cannot be read.
    """
    entry = state.plugins.get_entry(plugin_id)
    if entry is None or entry.plugin is not plugin:
        return False
    if entry.source is not pl.Source.PROJECT:
        return True
    return state.trust.is_trusted(plugin_id, base.workflow_hash or "", base.mapping_hash or "")


_EDIT_UNCONFIRMED = "was not confirmed before this edit"
_EDIT_UNSEEN = "was edited without being shown on a card"
_CREATE_UNSEEN = "was created without being shown on a card"


def _trust_written(
    state: CoreState, plugin: object, written: pl.WorkflowWriteResult, *, unconfirmed: str | None
) -> list[str]:
    """Trust what an Apply or Create wrote into the project folder; a remote store's pack never.

    `unconfirmed` says why the write confirms nothing, so that nothing is recorded: the edit was made to a
    pack the user has not confirmed (`_base_confirmed`; an approved edit does not confirm the rest of the
    pack), or the user did not see the change (`CoreState.seen_by_user`). None: record it.

    The pack is written by now, so a trust that cannot be stored does not fail the request: the
    pack stays unconfirmed, and the user is asked before it runs.

    Returns:
        What to add to the change's note: why the pack has to be confirmed, else nothing (also when the
        user had confirmed exactly this content before).
    """
    if pl.runner_of(plugin) == pl.REMOTE or pl.workflow_target(plugin) is not None:
        return []
    if unconfirmed is not None:
        after = (written.after_workflow_hash or "", written.after_mapping_hash or "")
        if state.trust.is_trusted(written.plugin_id, *after):
            return []
        log.info("workflow pack %s written but not trusted: it %s", outside(written.plugin_id), unconfirmed)
        undo = "" if unconfirmed == _CREATE_UNSEEN else ", or revert it"
        return [f"The pack {unconfirmed}; confirm it before it runs{undo}: a later edit does not confirm it"]
    if written.after_workflow_hash and written.after_mapping_hash:
        try:
            state.trust.trust(written.plugin_id, written.after_workflow_hash, written.after_mapping_hash)
        except (ProjectWriteError, OSError) as e:
            log.warning(
                "workflow pack %s written but not trusted (%s)", outside(written.plugin_id), type(e).__name__
            )
            return ["The pack could not be recorded as trusted; confirm it before it runs"]
    return []


_BLOCKED_SHOWN = 10
"""How many blocked nodes a refusal names."""
_REASON_MAX = 160
"""How many characters of a node's safety reason a refusal keeps."""


def _blocked(nodes: Sequence[pl.WorkflowNodeSafety]) -> str:
    """The blocked nodes of a pack for an error message: the pack chose their names, so both the names
    and the list are bounded (the trust view has the full report)."""
    shown = [f"{outside(n.class_type)} ({outside(n.reason, _REASON_MAX)})" for n in nodes[:_BLOCKED_SHOWN]]
    if len(nodes) > _BLOCKED_SHOWN:
        shown.append(f"and {len(nodes) - _BLOCKED_SHOWN} more")
    return ", ".join(shown)


def create_router(state: CoreState) -> APIRouter:
    """The workflow-pack editing routes, each checked against the expected opening."""
    router = APIRouter()

    @router.get("/plugins/{plugin_id}/workflow", dependencies=[Auth], tags=["workflows"])
    def read_workflow(plugin_id: str) -> pl.WorkflowPackRead:
        """The plugin's workflow pack as the open opening sees it (the selected instance, borrowed)."""
        with _selected(state, plugin_id, write=False) as (plugin, folder, _):
            assert plugin is not None
        return plugin.read_workflow_pack(folder)

    @router.get("/plugins/{plugin_id}/workflow/nodes", dependencies=[Auth], tags=["workflows"])
    def list_workflow_nodes(
        plugin_id: str,
        query: str = "",
        category: str = "",
        input_type: str = "",
        output_type: str = "",
        tier: Annotated[list[str] | None, Query()] = None,
        offset: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        include_choices_for: Annotated[list[str] | None, Query()] = None,
    ) -> pl.WorkflowNodeSearchResult:
        """Search the nodes the plugin's backend offers."""
        with _selected(state, plugin_id, write=False) as (plugin, _, _):
            assert plugin is not None
        return plugin.list_workflow_nodes(
            query=query,
            category=category,
            input_type=input_type,
            output_type=output_type,
            tiers=tier,
            offset=offset,
            limit=limit,
            include_choices_for=include_choices_for or (),
        )

    @router.post("/plugins/{plugin_id}/workflow/validate", dependencies=[Auth], tags=["workflows"])
    @state.operation("workflows.validate")
    def validate_workflow(plugin_id: str, body: WorkflowValidateRequest) -> WorkflowStageView:
        """Validate an edit; a valid one is staged as a proposal bound to this opening, the plugin
        instance that validated it and the base it was validated against (one operation)."""
        with _selected(state, plugin_id, write=True) as (plugin, folder, opening):
            assert plugin is not None
        _require_writable(state, plugin)
        if not body.new_pack:
            _reconcile(state, plugin, plugin_id, folder)
        result = plugin.validate_workflow_edit(
            workflow=body.workflow,
            mapping=body.mapping,
            ops=body.ops,
            new_pack=body.new_pack,
        )
        proposal_id: str | None = None
        if result.ok:
            target_id = str(result.mapping.get("id") or plugin_id) if body.new_pack else plugin_id
            staged = state.proposals.stage(
                project_folder=folder,
                plugin_id=plugin_id,
                target_pack_id=target_id,
                new_pack=body.new_pack,
                validation=result,
                opening=opening,
                provider=plugin,
            )
            proposal_id = staged.proposal_id
            if body.new_pack:
                # the id is the provider's word, not a registered plugin's: never in a default log line
                log.info("new workflow pack validated and staged by %s", outside(plugin_id))
                log.debug(
                    "new workflow pack from %s: its mapping names %s", outside(plugin_id), outside(target_id)
                )
            else:
                log.info("workflow edit of %s validated and staged", outside(plugin_id))
        return WorkflowStageView(
            ok=result.ok,
            proposal_id=proposal_id,
            live_checked=result.live_checked,
            live_skipped_reason=result.live_skipped_reason,
            uses_only_builtin_nodes=result.uses_only_builtin_nodes,
            adds_unknown_licence_model=result.adds_unknown_licence_model,
            nodes=result.nodes,
            issues=result.issues,
            diff=result.diff,
            workflow_hash=result.workflow_hash,
            mapping_hash=result.mapping_hash,
            before_workflow_hash=result.before_workflow_hash,
            before_mapping_hash=result.before_mapping_hash,
        )

    @router.post("/plugins/{plugin_id}/workflow/apply", dependencies=[Auth], tags=["workflows"])
    @state.operation("workflows.apply")
    def apply_workflow(
        plugin_id: str, body: WorkflowApplyRequest, request: Request
    ) -> pl.WorkflowWriteResult:
        """Write a staged edit over the base it was validated against, and reload in the same slot."""
        with _selected(state, plugin_id, write=True) as (plugin, folder, opening):
            assert plugin is not None
        _require_writable(state, plugin)
        _reconcile(state, plugin, plugin_id, folder)
        try:
            proposal = state.proposals.peek(
                body.proposal_id,
                workflow_hash=body.workflow_hash,
                mapping_hash=body.mapping_hash,
                project_folder=folder,
                expected_plugin_id=plugin_id,
                new_pack=False,
                opening=opening,
                provider=plugin,
            )
            mapped_id = proposal.mapping.get("id")
            if mapped_id is not None and mapped_id != plugin_id:
                # the approval covers this pack; an edit that renames it would write another one.
                log.info("workflow edit of %s refused: its mapping names another pack", outside(plugin_id))
                log.debug(
                    "workflow edit of %s: its mapping names pack %s", outside(plugin_id), outside(mapped_id)
                )
                raise pl.WorkflowEditError(
                    f"the validated mapping names pack {outside(mapped_id)}, not {outside(plugin_id)}; "
                    "an edit keeps its pack id (create a new pack instead)"
                )
        except pl.WorkflowEditError:
            state.release_grant()
            raise
        confirmed = _base_confirmed(state, plugin, plugin_id, proposal.base)
        written = _write(
            state,
            plugin,
            pack_id=plugin_id,
            action="apply",
            proposal_id=proposal.proposal_id,
            approved=(proposal.workflow_hash, proposal.mapping_hash),
            folder=folder,
            send=lambda key: plugin.apply_workflow_edit(  # type: ignore[call-arg]
                folder,
                proposal.workflow,
                proposal.mapping,
                diff=proposal.diff.model_dump(mode="json", by_alias=True),
                note=body.note,
                expected=proposal.base,
                operation_key=key,
            ),
        )
        unseen = None if state.seen_by_user() else _EDIT_UNSEEN
        untrusted = _trust_written(
            state, plugin, written, unconfirmed=unseen if confirmed else _EDIT_UNCONFIRMED
        )
        log.info("workflow edit applied to %s", outside(written.plugin_id))
        written = _refresh(state, plugin, folder, written)
        _note(state, request, written, [*proposal.diff.lines, *untrusted])
        return written

    @router.post("/workflows", dependencies=[Auth], tags=["workflows"])
    @state.operation("workflows.create")
    def create_workflow(body: WorkflowCreateRequest, request: Request) -> pl.WorkflowWriteResult:
        """Create a pack from a staged proposal, written by the plugin instance that validated it."""
        staged = state.proposals.get(body.proposal_id)
        if staged is None:
            state.release_grant()
            raise pl.WorkflowEditError(
                f"staged workflow proposal {outside(body.proposal_id)} not found or expired"
            )
        provider_id = staged.plugin_id
        if body.provider_plugin_id is not None and body.provider_plugin_id != provider_id:
            # review, 1: the validated provider is the executing provider.
            log.info("workflow create refused: the requested provider is not the one that validated it")
            state.release_grant()
            raise pl.WorkflowEditError(
                f"proposal {body.proposal_id!r} was validated by {outside(provider_id)}, not "
                f"{outside(body.provider_plugin_id)}; validate it with that plugin"
            )
        with _selected(state, provider_id, write=True) as (provider, folder, opening):
            assert provider is not None
        _require_writable(state, provider)
        _reconcile(state, provider, body.pack_id, folder)
        try:
            proposal = state.proposals.peek(
                body.proposal_id,
                workflow_hash=body.workflow_hash,
                mapping_hash=body.mapping_hash,
                project_folder=folder,
                expected_pack_id=body.pack_id,
                new_pack=True,
                opening=opening,
                provider=provider,
            )
            mapped_id = proposal.mapping.get("id")
            mapped_role = proposal.mapping.get("role")
            if mapped_id is not None and mapped_id != body.pack_id:
                raise pl.WorkflowEditError(
                    f"the validated mapping names pack {outside(mapped_id)}, "
                    f"not {outside(body.pack_id)}; validate it again"
                )
            if mapped_role is not None and mapped_role != body.role.value:
                raise pl.WorkflowEditError(
                    f"the validated mapping has role {outside(mapped_role)}, not {body.role.value!r}; "
                    "validate it again"
                )
        except pl.WorkflowEditError:
            state.release_grant()
            raise
        written = _write(
            state,
            provider,
            pack_id=body.pack_id,
            action="create",
            proposal_id=proposal.proposal_id,
            approved=(proposal.workflow_hash, proposal.mapping_hash),
            folder=folder,
            send=lambda key: provider.create_workflow_pack(  # type: ignore[call-arg]
                folder,
                body.pack_id,
                body.role.value,
                proposal.workflow,
                proposal.mapping,
                base_plugin_id=body.base_plugin_id,
                diff=proposal.diff.model_dump(mode="json", by_alias=True),
                note=body.note,
                expected=proposal.base,
                operation_key=key,
            ),
        )
        # the whole pack is the proposal, and it replaces none (`WorkflowBase.absent`)
        untrusted = _trust_written(
            state, provider, written, unconfirmed=None if state.seen_by_user() else _CREATE_UNSEEN
        )
        log.info("workflow pack %s created", outside(written.plugin_id))
        written = _refresh(state, provider, folder, written)
        _note(state, request, written, [*proposal.diff.lines, *untrusted])
        return written

    @router.post("/plugins/{plugin_id}/workflow/revert", dependencies=[Auth], tags=["workflows"])
    @state.operation("workflows.revert")
    def revert_workflow(
        plugin_id: str, body: WorkflowRevertRequest, request: Request
    ) -> pl.WorkflowWriteResult:
        """Revert the pack to a revision or its base, from the pack the caller read (compared at write)."""
        with _selected(state, plugin_id, write=True) as (plugin, folder, _):
            assert plugin is not None
        _require_writable(state, plugin)
        _reconcile(state, plugin, plugin_id, folder)
        approval = state.assistant.grant_info(getattr(request.state, "assistant_grant", None))
        if approval is not None:
            # The pack as it was when the user approved the revert; none: refused in `_write`.
            was = approval.baseline if isinstance(approval.baseline, tuple) else (None, None)
            expected = pl.WorkflowBase(workflow_hash=was[0], mapping_hash=was[1])
        elif body.before_workflow_hash is not None and body.before_mapping_hash is not None:
            expected = pl.WorkflowBase(
                workflow_hash=body.before_workflow_hash, mapping_hash=body.before_mapping_hash
            )
        else:
            current = plugin.read_workflow_pack(folder)
            expected = pl.WorkflowBase(workflow_hash=current.workflow_hash, mapping_hash=current.mapping_hash)
        written = _write(
            state,
            plugin,
            pack_id=plugin_id,
            action="revert",
            proposal_id=None,
            approved=None,
            folder=folder,
            send=lambda key: plugin.revert_workflow_pack(  # type: ignore[call-arg]
                folder, body.revision_id, expected=expected, operation_key=key
            ),
        )
        log.info("workflow pack %s reverted", outside(written.plugin_id))
        written = _refresh(state, plugin, folder, written)
        if written.deactivated:
            diff = [f"Reverted {plugin_id} to base pack (project override deactivated)"]
        else:
            diff = [f"Reverted {plugin_id} to revision {written.revision}"]
        _note(state, request, written, diff)
        return written

    @router.get("/plugins/{plugin_id}/trust", dependencies=[Auth], tags=["plugins"])
    def get_plugin_trust(plugin_id: str) -> ProjectPluginTrustView:
        """The safety report and trust status of a plugin's workflow pack in the open opening.

        The entry and whether it overrides a base plugin are read together after the opening check;
        the safety check then runs on that borrowed instance outside every lock.
        """
        with state.guard(write=False):
            registry = state.plugins
            entry = registry.get_entry(plugin_id)
            overrides_base = (
                entry is not None
                and entry.source is pl.Source.PROJECT
                and registry.base_get(plugin_id) is not None
            )
        if entry is None:
            raise PluginNotFoundError(f"no plugin {outside(plugin_id)}")
        if not pl.is_workflow_editable(entry.plugin):
            raise pl.WorkflowEditError(f"plugin {outside(plugin_id)} has no workflow pack to inspect")
        editable = cast(pl.WorkflowEditable, entry.plugin)
        safety = editable.check_workflow_safety()
        is_project = entry.source is pl.Source.PROJECT
        trusted = (
            True
            if not is_project
            else state.trust.is_trusted(plugin_id, safety.workflow_hash, safety.mapping_hash)
        )
        return ProjectPluginTrustView(
            plugin_id=plugin_id,
            is_project=is_project,
            overrides_base=overrides_base,
            trusted=trusted,
            workflow_hash=safety.workflow_hash,
            mapping_hash=safety.mapping_hash,
            safety=safety,
        )

    @router.post("/plugins/{plugin_id}/trust", dependencies=[Auth], tags=["plugins"])
    @state.operation("plugins.trust")
    def trust_plugin(plugin_id: str, body: TrustPluginRequest) -> ProjectPluginTrustView:
        """Trust the inspected hashes of a plugin's workflow pack, in the opening the user inspected."""
        with state.guard():
            registry = state.plugins
            entry = registry.get_entry(plugin_id)
            if entry is None:
                raise PluginNotFoundError(f"no plugin {outside(plugin_id)}")
            overrides_base = entry.source is pl.Source.PROJECT and registry.base_get(plugin_id) is not None
        if not pl.is_workflow_editable(entry.plugin):
            raise pl.WorkflowEditError(f"plugin {outside(plugin_id)} has no workflow pack to trust")
        editable = cast(pl.WorkflowEditable, entry.plugin)
        safety = editable.check_workflow_safety()
        if not safety.ok:
            raise pl.WorkflowEditError(
                f"cannot trust {outside(plugin_id)}: blocked nodes present: {_blocked(safety.blocked_nodes)}"
            )
        if body.workflow_hash != safety.workflow_hash or body.mapping_hash != safety.mapping_hash:
            raise pl.WorkflowEditError(
                f"hashes for {outside(plugin_id)} changed since inspection; inspect again before confirming"
            )
        state.trust.trust(plugin_id, safety.workflow_hash, safety.mapping_hash)
        log.info("workflow pack of %s trusted", outside(plugin_id))
        state._publish_plugins_changed([plugin_id])
        return ProjectPluginTrustView(
            plugin_id=plugin_id,
            is_project=entry.source is pl.Source.PROJECT,
            overrides_base=overrides_base,
            trusted=True,
            workflow_hash=safety.workflow_hash,
            mapping_hash=safety.mapping_hash,
            safety=safety,
        )

    return router
