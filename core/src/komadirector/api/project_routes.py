"""Project open, save and cleanup routes.

New, Create, Open, Close and Save as are operations on the open owner's queue
(docs/design/project-opening-queue.md). A transition prepares its candidate in the slot (read-only
for Open, in private staging for Create and New), detaches discarded storage into a quarantine, and
hands the core to the successor in one dispatcher step that also announces it; only then is the
quarantine deleted. Save as keeps the opening and holds the slot, and its busy receipt, until its
final journal update, source detachment and inactive event.
"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import secrets
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Response

from .. import logs
from ..fileio import NEW_PROJECT_RENAME_SECONDS, PUT_BACK_RENAME_SECONDS, rename_folder
from ..jobs import JobNotFoundError, JobState
from ..project import cleanup as cleanup_ops
from ..project import cuts as cut_ops
from ..project import staging, store, untitled
from ..project.errors import (
    JobsNotConfirmedError,
    ProjectError,
    ProjectWriteError,
)
from . import state as state_module
from .models import (
    CleanupPreview,
    CleanupPreviewRequest,
    CleanupRequest,
    CleanupResult,
    FolderRequest,
    KeptUntitledList,
    KeptUntitledView,
    ProjectView,
    SaveAsRequest,
    SaveAsView,
    UntitledCreateRequest,
    UntitledCreateView,
)
from .opqueue import Kind
from .route_support import (
    Auth,
    has_live_conversation,
    project_changed,
    project_view,
    settings_changed,
)
from .state import (
    OPENING_HEADER,
    OPENING_NONE,
    WARNING_HEADER,
    CoreState,
)

log = logging.getLogger(__name__)

CREATE_STAGING_TAG = staging.CREATING_TAG
"""Marker in the name of the sibling folder a new project is made in before it is promoted."""
UNFINISHED = "Finishing up afterwards did not go through completely; see the log."
"""Save as warning for a step whose failure has no more useful words for the user."""
DISCARD_FAILED_WARNING = (
    "The previous untitled project could not be discarded because a file in it is still in use. "
    "It stays in the list of kept projects."
)
"""Warning returned when Don't save could not move the previous untitled folder away."""


def _same_folder(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return a.absolute() == b.absolute()


def _make_parents(folder: Path) -> list[Path]:
    """Make the missing ancestors of `folder`, top down; return those made (this operation's own)."""
    missing: list[Path] = []
    parent = folder.parent
    while not parent.exists() and parent != parent.parent:
        missing.append(parent)
        parent = parent.parent
    made: list[Path] = []
    try:
        for path in reversed(missing):
            path.mkdir()
            made.append(path)
    except OSError as e:
        _remove_parents(made)
        raise ProjectError(f"cannot create {folder}: {e}") from e
    return made


def _remove_parents(made: list[Path]) -> None:
    """Remove ancestors `_make_parents` made, deepest first, while they are still empty."""
    for path in reversed(made):
        with contextlib.suppress(OSError):
            path.rmdir()


def create_routers(state: CoreState) -> tuple[APIRouter, APIRouter]:
    """The project lifecycle routes (New, Create, Open, Close, Save as) and the cleanup routes."""
    router = APIRouter()
    cleanup_router = APIRouter()

    pending_cleanup: tuple[store.OpenProject, str, list[str], dict[str, cleanup_ops.CandidateFile]] | None = (
        None
    )

    def touch_recent(folder: Path) -> None:
        """Put the project first in Recent. The switch has already happened, so a settings file that
        cannot be written does not fail the request: the project is open either way, and the UI must
        hear of it (`project.changed`), or it would stay on the previous project."""
        try:
            state.settings.touch_recent(folder)
        except OSError as e:
            log.error("could not add the project to Recent (%s)", logs.describe_error(e))
            logs.log_error_detail(log, e)

    def opening_of(op: store.OpenProject | None) -> str:
        return op.opening if op is not None else OPENING_NONE

    def holds_user_work(previous: store.OpenProject, *, has_content: bool) -> bool:
        """Whether the untitled project holds, or may hold, something of the user's: content in the
        model or an assistant conversation (`has_content`), or what `untitled.is_protected` finds.
        A check that fails counts as yes: what cannot be judged is never deleted."""
        try:
            return has_content or untitled.is_protected(previous.folder)
        except OSError as e:
            log.warning(
                "could not check untitled project %s for user files (%s); treating as protected",
                previous.folder.name,
                logs.describe_error(e),
            )
            logs.log_error_detail(log, e)
            return True

    def detach_previous(
        previous: store.OpenProject | None,
        name: str,
        *,
        confirmed: bool,
        has_content: bool,
    ) -> tuple[Path | None, str | None]:
        """Before the handoff: detach the untitled project being left when it is discarded.

        The one place that decides this, for New, Create, Open and Close alike. A truly empty
        one is discarded so they do not pile up. One that holds the user's work (`holds_user_work`) is
        discarded only when `confirmed`: the user was asked and chose Don't save for this very
        revision. Otherwise its folder stays in app data. Detaching moves the captured folder
        (and only it) into a quarantine using the retrying `rename_folder`; when that still
        fails the folder is kept, nothing else is deleted, and a confirmed Don't save returns a
        warning so the user learns it stays in the list of kept projects.
        """
        if previous is None or not untitled.is_untitled(previous.folder):
            return None, None
        if not confirmed and holds_user_work(previous, has_content=has_content):
            log.info(
                "%s: shelving untitled project with content or user files %s", name, previous.folder.name
            )
            return None, None
        log.info(
            "%s: discarding untitled project %s (%s)",
            name,
            previous.folder.name,
            "confirmed by the user" if confirmed else "empty",
        )
        try:
            with state.pin_gate:
                # Only a user-confirmed Don't save retries the rename; a silent empty-folder
                # discard uses wait=0 so an ordinary switch never holds the lifecycle slot for 2 s.
                wait = None if confirmed else 0
                return untitled.detach(previous.folder, previous.identity, wait=wait), None
        except ProjectError as e:
            log.warning(
                "%s: the untitled project could not be discarded; kept (%s)", name, logs.describe_error(e)
            )
            return None, (DISCARD_FAILED_WARNING if confirmed else None)

    def transition(
        name: str,
        op: store.OpenProject | None,
        response: Response | None,
        *,
        force_discard: bool = False,
    ) -> str | None:
        """In the current owner's slot: cancel jobs, detach what is discarded, hand off to `op`, announce.

        The project event and `X-Project-Opening` name the new opening; the event goes out in the
        handoff, before anything the successor can publish. It raises only before the handoff
        commits (the predecessor is then whole again and the caller may remove what it prepared);
        every step after the commit logs its failure and goes on. Returns any
        non-fatal discard warning (also set as `X-Project-Warning` on `response`).
        """
        previous = state.open_project_or_none()
        previous_opening = state.current_opening()
        same = previous is not None and op is not None and _same_folder(previous.folder, op.folder)
        # Close and `discardPrevious` alone are not the user's choice: the UI sends Close without a
        # question when the model is empty, although the folder may hold files. Read before
        # `confirm_discard`, which consumes the revision.
        confirmed = force_discard and previous is not None and state.discard_confirmed(previous)
        previous_has_content = False
        if not same and previous is not None and untitled.is_untitled(previous.folder):
            previous_has_content = (
                untitled.has_content(previous.project, previous.folder)
                or bool(previous.history.undo)
                or has_live_conversation(state, previous)
            )
        if force_discard and previous_has_content and previous is not None:
            state.confirm_discard(previous)  # raises before anything is detached
        # Cancel running jobs before detaching the folder so any job holding a file in it can close
        # its handles while `rename_folder` retries.
        if not same:
            state.cancel_all_jobs()
        quarantine, warning = (
            (None, None)
            if same
            else detach_previous(previous, name, confirmed=confirmed, has_content=previous_has_content)
        )

        def announce() -> None:
            project_changed(state, name, opening=opening_of(op), previous=previous_opening)
            settings_changed(state)  # the assistant mode may have gone back to manual

        discarded = previous.folder if quarantine is not None and previous is not None else None
        log.info("%s: installing a new project opening", name)
        try:
            state.handoff(op, announce=announce, discarded=discarded)  # raises only from its prepare phase
        except BaseException as e:
            log.warning("%s: the handoff was refused before it committed (%s)", name, type(e).__name__)
            if quarantine is not None and previous is not None:
                try:
                    # The predecessor stays whole.
                    rename_folder(quarantine, previous.folder, wait=PUT_BACK_RENAME_SECONDS)
                except OSError as back:
                    log.error(
                        "%s: the open project could not be put back (%s)", name, logs.describe_error(back)
                    )
                    logs.log_error_detail(log, back)
            raise
        # Committed: the successor is live. Nothing below may fail the request or roll back storage.
        if response is not None:
            response.headers[OPENING_HEADER] = opening_of(op)
            if warning is not None:
                response.headers[WARNING_HEADER] = warning
        if op is not None and not untitled.is_untitled(op.folder):
            touch_recent(op.folder)
        try:
            # The old assistant thread was retired in the handoff; its ACP session ends on its own
            # (`stop_for_project_switch`), so the answer does not wait for the agent to exit.
            untitled.remove_detached(quarantine)  # the deferred delete targets only the quarantine
        except Exception as e:
            log.warning("%s: cleanup after the switch failed (%s)", name, logs.describe_error(e))
            logs.log_error_detail(log, e)
        return warning

    @router.get("/project/untitled/kept", dependencies=[Auth], tags=["project"])
    def kept_untitled_projects() -> KeptUntitledList:
        """The untitled projects with unsaved work that are not open: they are kept in app data
        until the user opens and saves or discards them. Launch opens only the newest one. Changes
        nothing, and needs no open project."""
        # The lock first: a switch in between then leaves the project it opens out all the same.
        own_lock = state.untitled_lock_folder()
        current = state.open_project_or_none()
        kept = untitled.kept(
            current.folder if current is not None else None, own_lock, state.assistant.holds_unsaved
        )
        return KeptUntitledList(
            projects=[KeptUntitledView(folder=str(k.folder), modified=k.modified, cuts=k.cuts) for k in kept]
        )

    warning_header_spec: dict[str, Any] = {
        WARNING_HEADER: {
            "description": (
                "Present when a confirmed Don't save could not move the previous untitled folder away "
                ": the project stays in the list of kept projects."
            ),
            "schema": {"type": "string"},
        }
    }

    @router.post(
        "/project/untitled",
        dependencies=[Auth],
        tags=["project"],
        responses={200: {"headers": warning_header_spec}},
    )
    @state.operation("project.untitled", Kind.LIFECYCLE)
    def create_untitled_project(
        response: Response, body: UntitledCreateRequest | None = None
    ) -> UntitledCreateView:
        """Create and open a new untitled project in the app data folder.

        Starts with one blank cut and a fresh project opening, cancels unfinished jobs, and resets
        session-scoped assistant modes to manual. When `discardPrevious` is true and the previous
        project was untitled, discards it even if it had content, but only when `X-Project-Revision`
        names the revision the user confirmed (else 409 `DiscardNotConfirmedError`, nothing changes);
        otherwise keeps an untitled project with content for the next launch. One without content whose
        folder holds user files is kept too unless that revision is named. With `X-Project-Opening`
        the project it replaces (or `none`) must still be open, or it answers 409 and changes nothing.
        If the previous untitled folder could not be moved away after retries, the answer carries
        `warning` (and `X-Project-Warning`) so the user knows it stays in the list of kept projects.
        """
        discard_previous = body.discard_previous if body is not None else False
        log.info("project.untitled: creating untitled project (discard_previous=%s)", discard_previous)
        # Built in private staging, promoted in this slot.
        op = untitled.create(rename_wait=NEW_PROJECT_RENAME_SECONDS)
        try:
            warning = transition("project.untitled", op, response, force_discard=discard_previous)
        except BaseException:
            # `transition` raises only before the handoff commits: the new folder was never live.
            log.info("project.untitled: removing the new untitled project it did not open")
            with contextlib.suppress(ProjectError):
                untitled.discard(op.folder, op.identity)
            raise
        log.info("project.untitled: opened %s (opening=%s)", op.folder.name, op.opening)
        return UntitledCreateView(**dict(project_view(op)), warning=warning)

    @router.post("/project/create", dependencies=[Auth], tags=["project"])
    @state.operation("project.create", Kind.LIFECYCLE)
    def create_project(body: FolderRequest, response: Response) -> ProjectView:
        """Create a project in an empty or new folder and open it as a new opening.

        The project is made in a private staging folder next to the destination, which nothing can
        open, and promoted to the destination with a no-clobber claim in this operation's slot: a
        refused or failed Create leaves the destination, and every folder above it, as it was.
        """
        folder = Path(body.folder)
        staging.check_not_reserved(folder)
        if (folder / store.PROJECT_FILE).exists():
            raise ProjectError(f"a project already exists in {folder}")
        if folder.exists() and any(folder.iterdir()):
            raise ProjectError(f"folder is not empty: {folder}")
        made = _make_parents(folder)
        staged_folder: Path | None = None
        log.info("project.create: staging a new project for %s", folder.name)
        try:
            try:
                staged_folder = staging.claim(folder.parent, folder.name)
            except OSError as e:
                raise ProjectError(f"cannot create {folder}: {e}") from e
            staged = store.create(staged_folder)
            cut_ops.add_blank_cut(staged)  # a new project starts with one blank cut
            staging.promote(staged_folder, folder)
        except BaseException:
            log.info("project.create: removing the staged project it did not open")
            if staged_folder is not None:
                staging.release(staged_folder)
            _remove_parents(made)
            raise
        op = dataclasses.replace(staged, folder=folder, identity=store.folder_identity(folder))
        try:
            transition("project.create", op, response)
        except BaseException:
            # Before the handoff committed: take back the project it promoted (only that folder, by
            # identity), and the folders above it that it made.
            log.info("project.create: removing the project it promoted but did not open")
            try:
                promoted = staging.quarantine(folder, op.identity)
                if promoted is not None:
                    staging.remove_quarantine(promoted)
            except (ProjectError, OSError) as e:
                log.warning("project.create: the promoted project was kept (%s)", logs.describe_error(e))
            else:
                _remove_parents(made)
            raise
        return project_view(op)

    @router.post("/project/open", dependencies=[Auth], tags=["project"])
    @state.operation("project.open", Kind.LIFECYCLE)
    def open_project(body: FolderRequest, response: Response) -> ProjectView:
        """Open the project in a folder as a new opening, also when it is the open folder.

        Runs after every write admitted before it, so a reopen of the open folder reads what they
        saved. Preparation only reads: a refused or failed Open changes nothing on disk, and a
        staging folder is never adopted.
        """
        folder = Path(body.folder)
        op = store.open_project(folder)
        store.ensure_folders(op)  # the last step before the handoff: nothing can refuse it any more
        transition("project.open", op, response)
        return project_view(op, has_conversation=has_live_conversation(state, op))

    @router.post(
        "/project/close",
        dependencies=[Auth],
        tags=["project"],
        status_code=204,
        responses={204: {"description": "Project closed.", "headers": warning_header_spec}},
    )
    @state.operation("project.close", Kind.LIFECYCLE)
    def close_project(response: Response) -> None:
        """Close the open project. An empty untitled project is discarded. With
        `X-Project-Opening` only the opening named is closed (and discarded); another answers 409.

        An untitled project with content is discarded only when `X-Project-Revision` names the revision
        the user confirmed in the prompt; a missing or older one answers 409 `DiscardNotConfirmedError`
        and the project stays open. One without content whose folder holds user files,
        or that an earlier version's recovery ledger protects, closes without that revision too, but its
        folder is kept. When a confirmed discard cannot move the folder away after retries,
        the response carries `X-Project-Warning` and the project stays in the list of kept
        projects."""
        transition("project.close", None, response, force_discard=True)

    def saved_as_source(body: SaveAsRequest) -> store.OpenProject:
        """The open untitled project `body` names; refuses another one, or one that has a folder."""
        with state.project() as op:
            if body.folder != str(op.folder):
                raise cleanup_ops.CleanupConflict("The open project changed.")
            if not untitled.is_untitled(op.folder):
                raise ProjectError("only an untitled project is saved as; this one already has a folder")
            return op

    def settle_earlier_save_as(source: Path) -> None:
        """Finish an interrupted Save as whose journal could not be read at launch.

        The new Save as writes its own journal over it, so it is refused while the old one cannot be read.
        """
        try:
            recovered = untitled.reconcile_save_as(source)
        except OSError as e:
            log.warning("project.save-as: refused, the earlier journal is unreadable (%s)", type(e).__name__)
            raise ProjectWriteError(
                "The project was not saved: the record of an earlier, interrupted Save as cannot be read "
                "right now. Try again later."
            ) from None
        if recovered is not None and recovered.completed:
            state.record_recovered_save_as(recovered)

    def cancel_confirmed(body: SaveAsRequest) -> list[str]:
        """Cancel the jobs the user confirmed and return the ids of those still unfinished.

        One operation: jobs are admitted in the same slot, so none starts between the check and the
        cancels. Everything that can refuse the save without cancelling is checked first.

        Raises:
            JobsNotConfirmedError: If a job the user has not seen is unfinished; nothing is cancelled.
        """
        op = saved_as_source(body)
        untitled.check_target(op.folder, Path(body.target))
        settle_earlier_save_as(op.folder)
        unfinished = [job.id for job in state.jobs.unfinished(op.opening)]
        unseen = set(unfinished) - set(body.cancel_jobs)
        if unseen:
            log.info("project.save-as: refused, %d unfinished job(s) are not confirmed", len(unseen))
            raise JobsNotConfirmedError("Jobs started since you were asked. Nothing was cancelled or saved.")
        # A confirmed job that ended meanwhile is no reason to refuse: its result is in the project.
        for job_id in unfinished:
            state.jobs.cancel(job_id)
        log.info(
            "project.save-as: cancelling %d of %d confirmed job(s)", len(unfinished), len(body.cancel_jobs)
        )
        return unfinished

    def already_cancelled(count: int) -> str:
        """The sentence that tells how many jobs a Save as that failed has cancelled; empty for none."""
        if count == 0:
            return ""
        return f"{'1 job was' if count == 1 else f'{count} jobs were'} already cancelled. "

    def with_unsaved_results(view: SaveAsView, job_ids: list[str]) -> SaveAsView:
        """`view`, warning about the named jobs whose results could not be saved.

        A job the user agreed to cancel may have been ending just then: when its results could not be
        recorded (a full disk), only this core knows of them, and a quit after the save would lose them.
        """
        unsaved = 0
        for job_id in job_ids:
            with contextlib.suppress(JobNotFoundError):  # cleared from the list meanwhile
                unsaved += state.jobs.get(job_id).save_error is not None
        if not unsaved:
            return view
        log.warning("project.save-as: saved, but the results of %d job(s) are not", unsaved)
        results = "1 job result is" if unsaved == 1 else f"{unsaved} job results are"
        problem = f"{results} not saved. Open Jobs and choose Save results again."
        warning = f"{view.warning} {problem}" if view.warning else problem
        return view.model_copy(update={"warning": warning, "unsaved_results": unsaved})

    def wait_cancelled(job_ids: list[str]) -> int:
        """Wait until the jobs ended and are recorded; return how many ended cancelled.

        Never in the slot: a job's end is recorded by an operation of its own, which would wait behind
        this one. The limit is the one a quit gives cancelled jobs, for all of them together.
        """
        deadline = time.monotonic() + state_module.SHUTDOWN_JOB_TIMEOUT
        cancelled = running = 0  # `running`: asked to stop, and still going at the deadline
        for job_id in job_ids:
            try:
                info = state.jobs.wait(job_id, max(0.0, deadline - time.monotonic()))
            except TimeoutError:
                running += 1
            except JobNotFoundError:
                cancelled += 1  # it ended and was cleared from the list meanwhile
            else:
                cancelled += info.state is JobState.CANCELLED
        if running:
            log.warning(
                "project.save-as: %d job(s) cancelled, %d did not stop in time; not saved", cancelled, running
            )
            jobs = "1 job" if running == 1 else f"{running} jobs"
            raise cleanup_ops.CleanupConflict(
                f"The project was not saved: {jobs} did not stop in time after the cancel. "
                f"{already_cancelled(cancelled)}Save again when no job is running."
            )
        log.info("project.save-as: %d job(s) cancelled, all recorded", cancelled)
        return cancelled

    @router.post("/project/save-as", dependencies=[Auth], tags=["project"])
    def save_project_as(body: SaveAsRequest, response: Response) -> SaveAsView:
        """Copy the open untitled project to a local-drive `target`.

        Keeps the opening, its thread, its queue, and the original untitled folder on disk. Reads
        answer from the committed snapshot during the copy; new changes and switches are refused
        with 409 `ProjectSavingError`, and work queued before it runs after it settles, against the
        new location. Emits `project.save_progress` events during the copy and keeps the open
        untitled project intact if opening `target` fails. The busy receipt is this operation's own
        and ends, with the inactive event, before the slot is released, after marking the original
        untitled folder as saved and clearing the journal. Everything after
        the relocation is post-commit: each step runs whatever happened to the others, and the save
        succeeds with a `warning` that names what did not go through.

        Unfinished jobs refuse it (409), unless `cancelJobs` names every one of them: then they
        are cancelled, waited for and recorded first. A job it does not name answers 409
        `JobsNotConfirmedError` with nothing cancelled. When the save fails after the cancel, or a job
        does not stop in time, the project stays open and the message says that jobs were cancelled.
        Results of a named job that could not be saved are counted in `unsavedResults` and the `warning`.
        """

        def save() -> SaveAsView:
            return state.run("project.save-as", lambda: copy_untitled(body, response))

        if not body.cancel_jobs:
            return save()
        cancelled = wait_cancelled(state.run("project.save-as-cancel-jobs", lambda: cancel_confirmed(body)))
        try:
            return with_unsaved_results(save(), body.cancel_jobs)
        except Exception as err:
            if not cancelled:
                raise
            log.warning(
                "project.save-as: failed after %d job(s) were cancelled (%s)", cancelled, type(err).__name__
            )
            note = already_cancelled(cancelled).rstrip()
            if not isinstance(err, ProjectError):
                # Its own answer (`_InternalErrors`) would not say that jobs are gone. Like that one, this
                # names only the type: the text may carry paths.
                raise ProjectWriteError(
                    f"The project was not saved: unexpected {type(err).__name__} in the core; "
                    f"see the core log. {note}"
                ) from err
            err.args = (
                f"{str(err).rstrip('.')}. {note}",
            )  # the same kind of error, so the UI treats it as before
            raise

    def copy_untitled(body: SaveAsRequest, response: Response) -> SaveAsView:
        """The copy of `save_project_as` and what follows it, as one operation in the slot."""
        saved = saved_as_source(body)
        state.require_idle_jobs("Finish or cancel queued and running jobs before Save as.")
        source = saved.folder
        # Resolve and validate target before copying or writing save-as.json so nothing after
        # publish can fail computing the target's canonical folder key.
        target_key = untitled.check_target(source, Path(body.target))
        settle_earlier_save_as(source)
        state.begin_saving()  # no other change or switch while saving

        log.info("project.save-as: started %s -> %s", source.name, Path(body.target).name)
        last_progress = untitled.SaveAsProgress(done=0, total=0, copied_bytes=0, total_bytes=0)

        def progress_event(progress: untitled.SaveAsProgress, *, active: bool) -> dict[str, Any]:
            return {
                "type": "project.save_progress",
                "opening": saved.opening,
                "active": active,
                "done": progress.done,
                "total": progress.total,
                "copiedBytes": progress.copied_bytes,
                "totalBytes": progress.total_bytes,
            }

        def publish_progress(progress: untitled.SaveAsProgress) -> None:
            nonlocal last_progress
            last_progress = progress
            state.publish_save_progress(progress_event(progress, active=True))

        def release() -> None:
            state.end_saving(lambda: state.events.publish(progress_event(last_progress, active=False)))

        publish_progress(last_progress)
        try:
            result = untitled.move_or_copy(
                source,
                Path(body.target),
                on_progress=publish_progress,
                transition=state.pin_gate,
                should_stop=state.stop_requested.is_set,
            )
            try:
                op = store.open_project(result.target)
            except Exception as open_err:
                log.error(
                    "project.save-as: opening %s failed after copy (%s)",
                    result.target.name,
                    logs.describe_error(open_err),
                )
                logs.log_error_detail(log, open_err)
                untitled.clear_save_as_journal()
                raise
            problems = state.relocate_project(
                op, folder_key=target_key
            )  # the same opening in its new folder: the commit point
        except BaseException as err:
            log.warning(
                "project.save-as: failed %s -> %s (%s)",
                source.name,
                Path(body.target).name,
                logs.describe_error(err),
            )
            logs.log_error_detail(log, err)
            release()
            raise
        # Post-commit: the project is saved and open in its new folder. Nothing below fails the
        # request, and no step keeps the next from running; the answer says what did not go through.
        warnings: list[str] = []

        def finish(what: str, step: Callable[[], object], problem: str = UNFINISHED) -> None:
            try:
                step()
            except Exception as post_err:
                log.error("project.save-as: could not %s (%s)", what, logs.describe_error(post_err))
                logs.log_error_detail(log, post_err)
                if problem not in warnings:
                    warnings.append(problem)

        if problems.history:
            warnings.append("Some of the assistant's past conversations are still with the original project.")
            if problems.history_retry:  # said only when it is so
                warnings.append("Opening the saved project again tries to move them.")
        if problems.other:
            warnings.append(UNFINISHED)
        finish(
            "add the project to Recent",
            lambda: state.settings.touch_recent(op.folder),
            "It could not be added to Recent.",
        )
        finish(
            "mark the untitled original as saved",
            lambda: untitled.mark_saved(source, op.folder),
            "The original untitled folder could not be marked as saved; it may open again on the next "
            "launch.",
        )
        finish("clear the recovery journal", untitled.clear_save_as_journal)
        finish("end the saving state", release)
        response.headers[OPENING_HEADER] = op.opening
        finish(
            "announce the saved project",
            lambda: project_changed(state, "project.save-as", opening=op.opening, previous=saved.opening),
        )
        finish("announce the settings", lambda: settings_changed(state))
        log.info("project.save-as: finished %s (%d warnings)", op.folder.name, len(warnings))
        return SaveAsView(**dict(project_view(op)), warning=" ".join(warnings) or None)

    @router.get("/project", dependencies=[Auth], tags=["project"])
    def get_project(response: Response) -> ProjectView:
        """The open project from the committed snapshot, and its opening in `X-Project-Opening`; with
        no project, 409 `NoProjectOpenError` with `X-Project-Opening: none` (the discovery read)."""
        with state.project(read_only=True) as op:
            response.headers[OPENING_HEADER] = op.opening
            return project_view(op, has_conversation=has_live_conversation(state, op))

    @cleanup_router.post("/project/cleanup/preview", dependencies=[Auth], tags=["project"])
    @state.operation("project.cleanup-preview")
    def preview_cleanup(body: CleanupPreviewRequest) -> CleanupPreview:
        """Count unchosen files for confirmation. The preview does not modify the project."""
        nonlocal pending_cleanup
        with state.project() as op:
            if str(op.folder) != body.project_folder:
                raise cleanup_ops.CleanupConflict("The open project changed. Review cleanup again.")
            state.require_idle_jobs()
            candidates = cleanup_ops.plan(op, state.runs().list(), body.keep)
            token = secrets.token_urlsafe(32)
            pending_cleanup = (op, token, body.keep, candidates)
            log.info("project.cleanup: preview of %d file(s)", len(candidates))
            return CleanupPreview(
                token=token, count=len(candidates), total_bytes=sum(f.size for f in candidates.values())
            )

    @cleanup_router.post("/project/cleanup", dependencies=[Auth], tags=["project"])
    @state.operation("project.cleanup")
    def clean_candidates(body: CleanupRequest) -> CleanupResult:
        """Remove only the files in the confirmed, still-current preview."""
        nonlocal pending_cleanup
        with state.project() as op:
            if pending_cleanup is None or pending_cleanup[0] is not op or pending_cleanup[1] != body.token:
                raise cleanup_ops.CleanupConflict("The cleanup preview expired. Review cleanup again.")
            _, _, keep, candidates = pending_cleanup
            pending_cleanup = None
            state.require_idle_jobs()
            if cleanup_ops.plan(op, state.runs().list(), keep) != candidates:
                raise cleanup_ops.CleanupConflict("The cleanup files changed. Review cleanup again.")
            with state.pin_gate:
                removed, failed = cleanup_ops.remove(op, candidates)
            project_changed(state, "project.cleanup", opening=op.opening)
            return CleanupResult(removed_count=len(removed), failed_paths=failed)

    return router, cleanup_router
