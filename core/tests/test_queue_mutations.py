"""Each operation-queue invariant fix, reverted alone, makes its test fail.

Every case copies the `komadirector` package to a scratch folder, applies one source mutation that
undoes one fix (or breaks one invariant the design names), and runs the tests for that finding
(`test_operation_queue.py`, or the file the case names) against the copy in a subprocess. The case
passes when those tests fail. A run that hangs past the time limit fails the case, unless the case
names a hang (`hangs`) as the way its mutation shows: a hang must never pass for a
kill by accident. A pattern that no longer matches the source exactly once fails the case too, so this
list follows the code it guards.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest
from direct_python import PYTHON

import komadirector

PACKAGE = Path(komadirector.__file__).resolve().parent
CORE = Path(__file__).resolve().parents[1]
TIME_LIMIT = 120
"""Seconds a case's tests may run; past it they hung, which fails the case unless it names a hang."""


@dataclass(frozen=True)
class Mutation:
    finding: str
    file: str
    """Path inside the `komadirector` package."""
    find: str
    replace: str
    tests: str
    """`pytest -k` selection in `test_operation_queue.py`."""
    also: tuple[tuple[str, str], ...] = ()
    """Further (find, replace) pairs in the same file, for a fix spread over two places."""
    test_file: str = "tests/test_operation_queue.py"
    """The test file `tests` selects in."""
    hangs: bool = False
    """The mutation shows as a hang of its tests (the time limit), not a failure."""


WQ = "tests/test_workflow_queue.py"
AQ = "tests/test_assistant_queue.py"
PC = "tests/test_pack_confirmation.py"
RC = "tests/test_run_confirmation.py"
KN = "tests/test_preprocess_key_names.py"


MUTATIONS = [
    Mutation(
        "quarantine identity",
        "project/staging.py",
        "if identity is not None and (st.st_dev, st.st_ino) != identity:",
        "if False:",
        "a_discard_detaches or quarantine_refuses",
    ),
    Mutation(
        "FIFO order",
        "api/opqueue.py",
        "        self._pending.append(op)\n        log.debug(",
        "        (self._pending.appendleft if op.kind is Kind.LIFECYCLE else self._pending.append)(op)\n"
        "        log.debug(",
        "a_same_folder_open",
    ),
    Mutation(
        "save-as receipt ends in the slot",
        "api/project_routes.py",
        "        def release() -> None:\n            state.end_saving(",
        "        def release() -> None:\n"
        "            import threading as _t; "
        "_t.Timer(0.3, lambda: state.end_saving(lambda: None)).start(); return\n"
        "            state.end_saving(",
        "save_as_ends_its_receipt",
    ),
    Mutation(
        "saving refusal",
        "api/state.py",
        "if (kind is Kind.LIFECYCLE or (kind is Kind.WRITE and not allow_saving)) and self._saving:",
        "if False:",
        "changes_during_save_as or m4_",
    ),
    Mutation(
        "committed snapshot",
        "api/state.py",
        "            snapshot = self._snapshot\n            self._read_check(snapshot)\n"
        "            if snapshot.project is None:",
        "            snapshot = dataclasses.replace(self._snapshot, project=self._queue.owner.project)\n"
        "            self._read_check(snapshot)\n            if snapshot.project is None:",
        "reads_answer_from_the_committed_snapshot",
    ),
    Mutation(
        "media pin gate",
        "api/state.py",
        "        with self.pin_gate:\n            svc = self.images()",
        "        with contextlib.nullcontext():\n            svc = self.images()",
        "media_pins_wait",
    ),
    Mutation(
        "private job storage",
        "api/job_routes.py",
        "output_root=state.job_private_root(),",
        "output_root=op.resolve(RUNS_FOLDER),",
        "a_live_completion_publishes_from_private_storage",
    ),
    Mutation(
        "H-4 completion through the owner",
        "api/state.py",
        '            future = self.post(queue, "job.complete", in_slot)',
        '            return complete()\n            future = self.post(queue, "job.complete", in_slot)',
        "h4_",
    ),
    Mutation(
        "H-1 Open refuses staging",
        "project/store.py",
        "    if staging.is_staging(folder):\n        raise ProjectError(",
        "    if False:\n        raise ProjectError(",
        "h1_open",
    ),
    Mutation(
        "H-1 New builds in staging",
        "project/untitled.py",
        "    staged_folder = staging.claim(base, stamp)",
        "    staged_folder = base / (stamp + '-x'); staged_folder.mkdir(parents=True)",
        "h1_a_new",
    ),
    Mutation(
        "H-2 strict mode reads the supplied opening",
        "api/state.py",
        "            if scope.supplied is None:\n                if kind in",
        "            if scope.expected is None:\n                if kind in",
        "h2_strict",
    ),
    Mutation(
        "H-3 one manifest per admission",
        "project/timeline.py",
        '        owned = f"{stem}-{secrets.token_hex(4)}.json"\n        path = op.resolve(owned)\n'
        "        if not path.exists():",
        '        owned = f"{stem}.json"\n        path = op.resolve(owned)\n        if True:',
        "h3_",
    ),
    Mutation(
        "M-1 Open only reads",
        "project/store.py",
        "    return OpenProject(folder, project, saved_hash=_digest(raw), identity=folder_identity(folder))",
        "    for sub in FOLDERS:\n        (folder / sub).mkdir(parents=True, exist_ok=True)\n"
        "    return OpenProject(folder, project, saved_hash=_digest(raw), identity=folder_identity(folder))",
        "m1_a_refused",
    ),
    Mutation(
        "M-1 Create removes its parents",
        "api/project_routes.py",
        "                staging.release(staged_folder)\n"
        "            _remove_parents(made)\n            raise",
        "                staging.release(staged_folder)\n            raise",
        "m1_a_failed",
    ),
    Mutation(
        "M-3 thumbnail checks folder and incarnation",
        "api/state.py",
        "if owner.retired or live is None or live.folder != folder or owner.incarnation != incarnation:",
        "if owner.retired or live is None:",
        "m3_",
    ),
    Mutation(
        "M-5 retry selects in the slot",
        "api/job_routes.py",
        '    @state.operation("jobs.retry")\n',
        "",
        "m5_",
    ),
    Mutation(
        "quit refused during a switch",
        "api/state.py",
        'if (queue.sealed is not None and queue.sealed != "shutdown") or (',
        "if False and (",
        "quit_is_refused",
    ),
    Mutation(
        "idle shutdown checks jobs",
        "api/state.py",
        "if waiting or (self._jobs is not None and not self._jobs.close_if_idle(self.job_scope())):",
        "if False:",
        "idle_shutdown_tests_jobs",
    ),
    Mutation(
        "a seal names its own operation",
        "api/state.py",
        "                    queue.unseal(self._seal_reason(op))",
        '                    self._queue.unseal(f"lifecycle {op.name}")',
        "successors_seal",
    ),
    Mutation(
        "a request that never ran gives its grant step back",
        "api/state.py",
        "        self._release_grant(op.context.get(request_scope, None))",
        "        pass",
        "grant_step",
    ),
    Mutation(
        "F1 Save as post-commit tolerates a mark-saved failure",
        "api/project_routes.py",
        "            except Exception as post_err:",
        "            except ZeroDivisionError as post_err:",
        "f1_save_as_succeeds",
    ),
    Mutation(
        "F2 post-commit steps only log",
        "api/state.py",
        "            step()\n        except Exception as e:",
        "            step()\n        except ZeroDivisionError as e:",
        "f2_a_failure_after",
    ),
    Mutation(
        "F3 Create takes back what it promoted",
        "api/project_routes.py",
        "                promoted = staging.quarantine(folder, op.identity)",
        "                promoted = None",
        "f3_a_create_failing",
    ),
    Mutation(
        "F3 a failed staging claim is a clean refusal",
        "api/project_routes.py",
        "            except OSError as e:\n"
        '                raise ProjectError(f"cannot create {folder}: {e}") from e\n'
        "            staged = store.create(staged_folder)",
        "            except ZeroDivisionError:\n                raise\n"
        "            staged = store.create(staged_folder)",
        "f3_a_create_whose",
    ),
    Mutation(
        "F4 idle shutdown waits a bounded time",
        "api/state.py",
        "                return bool(op.future.result(timeout=wait))",
        "                return bool(op.future.result())",
        "f4_idle_shutdown",
    ),
    Mutation(
        "F4 import stops on quit",
        "project/cuts.py",
        "                if should_stop is not None and should_stop():",
        "                if False:",
        "f4_a_batched_import",
    ),
    Mutation(
        "F4 Save as copy stops on quit",
        "project/untitled.py",
        "    for done, (rel_file, _size) in enumerate(files, start=1):\n"
        "        if should_stop is not None and should_stop():",
        "    for done, (rel_file, _size) in enumerate(files, start=1):\n        if False:",
        "f4_save_as_stops",
    ),
    Mutation(
        "337 Save as chunked copy stops mid-file on quit",
        "project/untitled.py",
        "                while True:\n                    if should_stop is not None and should_stop():",
        "                while True:\n                    if False:",
        "test_save_as_large_file_streams_progress_and_honors_cancel_and_no_overwrite",
        test_file="tests/test_untitled.py",
    ),
    Mutation(
        "F5 media is read from the pinned handle",
        "api/media_routes.py",
        "    async def _open_file(self)",
        "    async def _open_file_unused(self)",
        "f5_pinned_media",
    ),
    Mutation(
        "F5 completion checks the storage incarnation",
        "api/state.py",
        "                if owner.retired or owner.incarnation != incarnation:",
        "                if owner.retired:",
        "f5_a_completion_for_replaced_storage",
    ),
    # ---------------------------------------------------------- registry and workflows
    Mutation(
        "Create writes through the validating instance",
        "api/workflow_routes.py",
        "        provider_id = staged.plugin_id\n",
        "        provider_id = body.provider_plugin_id or staged.plugin_id\n",
        "create_writes_only_through_the_provider",
        also=(
            (
                "        if body.provider_plugin_id is not None and body.provider_plugin_id != provider_id:",
                "        if False:",
            ),
            (
                "                opening=opening,\n"
                "                provider=provider,\n"
                "            )\n"
                "            mapped_id",
                "                opening=opening,\n            )\n            mapped_id",
            ),
        ),
        test_file=WQ,
    ),
    Mutation(
        "Create checks the validated pack identity",
        "api/workflow_routes.py",
        "            if mapped_role is not None and mapped_role != body.role.value:",
        "            if False:",
        "create_writes_only_through_the_provider",
        test_file=WQ,
    ),
    Mutation(
        "Apply sends the staged base",
        "api/workflow_routes.py",
        "                proposal.mapping,\n"
        '                diff=proposal.diff.model_dump(mode="json", by_alias=True),\n'
        "                note=body.note,\n"
        "                expected=proposal.base,",
        "                proposal.mapping,\n"
        '                diff=proposal.diff.model_dump(mode="json", by_alias=True),\n'
        "                note=body.note,\n"
        "                expected=None,",
        "test_superseded_base_",
        test_file=WQ,
    ),
    Mutation(
        "the remote compares the base under its lock",
        "plugins/server.py",
        '                    extra["expected"] = WorkflowBase.model_validate(expected)',
        "                    WorkflowBase.model_validate(expected)",
        "test_superseded_base_refused_by_the_remote",
        test_file=WQ,
    ),
    Mutation(
        "the reload after a write runs in its slot",
        "api/workflow_routes.py",
        "        state.reload_project_plugins()\n        served = state.plugins.get(written.plugin_id)",
        '        __import__("threading").Thread(target=state.reload_project_plugins).start()\n'
        "        served = state.plugins.get(written.plugin_id)",
        "write_reloads_in_its_own_slot",
        test_file=WQ,
    ),
    Mutation(
        "an unknown outcome drops the proposal",
        "api/workflow_routes.py",
        "        state.spend_grant()\n        if proposal_id is not None:\n"
        "            state.proposals.discard(proposal_id)\n        log.warning(",
        "        state.spend_grant()\n        log.warning(",
        "a_lost_reply_spends or each_outcome_settles",
        test_file=WQ,
    ),
    Mutation(
        "an unknown outcome spends the approval",
        "api/workflow_routes.py",
        "            state.fence_refresh(pack_id, fence_folder)  "
        "# a reload reads the project folder: the authority\n"
        "        state.spend_grant()",
        "            state.fence_refresh(pack_id, fence_folder)  "
        "# a reload reads the project folder: the authority\n"
        "        state.release_grant()",
        "each_outcome_settles",
        test_file=WQ,
    ),
    Mutation(
        "a remote write is journaled before it is sent",
        "api/workflow_routes.py",
        "            state.workflow_journal.begin(target, pack_id, _pid(plugin), key, action)",
        "            pass",
        "a_lost_reply_spends or an_unconfirmed_outcome",
        test_file=WQ,
    ),
    Mutation(
        "writes stay fenced until reconciled",
        "api/workflow_routes.py",
        "    entry = _fenced(state, plugin, pack_id)",
        "    entry = None",
        "an_unconfirmed_outcome",
        test_file=WQ,
    ),
    Mutation(
        "the remote fences a key it resolved as not applied",
        "plugins/server.py",
        '                    remember(key, "not_applied", "", None)',
        "                    pass",
        "a_write_lost_before",
        test_file=WQ,
    ),
    Mutation(
        "the remote replays a repeated key",
        "plugins/server.py",
        "                if key is not None and key in outcomes:",
        "                if False:",
        "the_server_replays",
        test_file=WQ,
    ),
    Mutation(
        "remote write budget",
        "plugins/runners.py",
        "        fence = threading.Timer(WORKFLOW_WRITE_BUDGET_SEC, client.close)",
        "        fence = threading.Timer(60, client.close)",
        "write_budget",
        also=(
            (
                "        deadline = time.monotonic() + WORKFLOW_WRITE_BUDGET_SEC\n",
                "        deadline = time.monotonic() + 60\n",
            ),
        ),
        test_file=WQ,
    ),
    Mutation(
        "a write's answer binds to the requested pack",
        "api/workflow_routes.py",
        "        written = _bound(send(key), pack_id=pack_id, action=action, approved=approved)",
        "        written = send(key)",
        "test_pack_binding_",
        test_file=WQ,
    ),
    Mutation(
        "an outcome lookup's answer binds to the requested pack",
        "api/workflow_routes.py",
        "    if not (committed or not_applied):",
        "    if outcome.status == 'committed' and written is not None and written.plugin_id != pack_id:",
        "test_pack_binding_remote_answer or test_pack_binding_contradictory_lookup",
        test_file=WQ,
    ),
    Mutation(
        "an edit keeps its pack id",
        "api/workflow_routes.py",
        "            if mapped_id is not None and mapped_id != plugin_id:",
        "            if False:",
        "test_pack_binding_edit_that_renames",
        test_file=WQ,
    ),
    Mutation(
        "a remote write records no trust",
        "api/workflow_routes.py",
        "    if pl.runner_of(plugin) == pl.REMOTE or pl.workflow_target(plugin) is not None:",
        "    if False:",
        "remote_that_validates or an_honest_remote",
        test_file=WQ,
    ),
    Mutation(
        "a remote runner alone is a remote store",
        "api/workflow_routes.py",
        "    if pl.runner_of(plugin) == pl.REMOTE or pl.workflow_target(plugin) is not None:",
        "    if pl.workflow_target(plugin) is not None:",
        "either_marker_of_a_remote_store",
        test_file=WQ,
    ),
    Mutation(
        "a workflow target alone is a remote store",
        "api/workflow_routes.py",
        "    if pl.runner_of(plugin) == pl.REMOTE or pl.workflow_target(plugin) is not None:",
        "    if pl.runner_of(plugin) == pl.REMOTE:",
        "either_marker_of_a_remote_store",
        test_file=WQ,
    ),
    Mutation(
        "an edit confirms no received pack",
        "api/workflow_routes.py",
        "    if entry.source is not pl.Source.PROJECT:\n        return True",
        "    if True:\n        return True",
        "does_not_confirm_a_received_pack or over_a_built_in_one",
        test_file=PC,
    ),
    Mutation(
        "the pack before the edit is judged, not the one after it",
        "api/workflow_routes.py",
        "_base_confirmed(state, plugin, plugin_id, proposal.base)",
        "_base_confirmed(state, plugin, plugin_id, pl.WorkflowBase("
        "workflow_hash=proposal.workflow_hash, mapping_hash=proposal.mapping_hash))",
        "allowed_on_its_card_keeps",
        test_file=PC,
    ),
    Mutation(
        "a grant issued without a card was not seen",
        "assistant/service.py",
        "on_card=not automatic,",
        "on_card=True,",
        "saw_on_no_card",
        test_file=PC,
    ),
    Mutation(
        "a Create asks whether the user saw it",
        "api/workflow_routes.py",
        "unconfirmed=None if state.seen_by_user() else _CREATE_UNSEEN",
        "unconfirmed=None",
        "saw_on_no_card",
        test_file=PC,
    ),
    Mutation(
        "an Apply asks whether the user saw it",
        "api/workflow_routes.py",
        "unseen = None if state.seen_by_user() else _EDIT_UNSEEN",
        "unseen = None",
        "an_edit_the_user_saw_on_no_card or whole_graph",
        test_file=PC,
    ),
    Mutation(
        "an assistant request without a grant is not the user's",
        "api/state.py",
        "            return not scope.assistant",
        "            return True",
        "without_its_grant",
        test_file=PC,
    ),
    Mutation(
        "every preprocess step is checked before the first one runs",
        "api/cut_routes.py",
        "                require_confirmed(state, entry)",
        "                pass",
        "an_earlier_step_does_not_run",
        test_file=RC,
    ),
    Mutation(
        "a preprocess step is checked again as it starts",
        "api/cut_routes.py",
        "                    require_confirmed(state, live)",
        "                    pass",
        "changed_while_the_one_before_ran",
        test_file=RC,
    ),
    Mutation(
        "the key names of every preprocess step are checked before the first one runs",
        "api/cut_routes.py",
        "                require_saved_key_names(state, plugin, parsed_settings,",
        "                (lambda *_: None)(state, plugin, parsed_settings,",
        "the_message_says_which_step",
        test_file=KN,
    ),
    Mutation(
        "the key names of a preprocess step are checked again as it starts",
        "api/cut_routes.py",
        "                    require_saved_key_names(\n",
        "                    (lambda *_: None)(\n",
        "checked_again_as_it_starts",
        test_file=KN,
    ),
    Mutation(
        "a retry checks the key names of a preprocess step",
        "api/job_routes.py",
        "                require_saved_key_names(\n",
        "                (lambda *_: None)(\n",
        "checked_again_as_it_starts",
        test_file=KN,
    ),
    Mutation(
        "only saving a step's settings allows its key names",
        "api/cut_routes.py",
        "                if s.settings_saved:",
        "                if True:",
        "other_changes_of_the_steps",
        test_file=KN,
    ),
    Mutation(
        "saving a step's settings allows only names the form showed",
        "plugins/key_names.py",
        "if _texts(value) <= seen(name)}",
        "}",
        "the_form_did_not_show",
        test_file=KN,
    ),
    Mutation(
        "an answer's hashes are compared with the approved ones",
        "api/workflow_routes.py",
        "all(a is None or a == b for a, b in",
        "all(True for a, b in",
        "remote_answer_with_a_wrong_id or a_project_folder_write",
        test_file=WQ,
    ),
    Mutation(
        "conditional writes are opt-in",
        "api/workflow_routes.py",
        "    if not pl.supports_conditional_write(plugin):",
        "    if False:",
        "without_conditional or without_the_capability",
        test_file=WQ,
    ),
    Mutation(
        "the successor's plugins are published at the swap",
        "api/state.py",
        "            staged = registry.load_project(op.folder)\n        try:",
        "            staged = registry.load_project(op.folder)\n"
        "            registry.publish_project(staged)\n"
        "        try:",
        "the_successors_registry",
        test_file=WQ,
    ),
    Mutation(
        "a failed switch drops what it staged",
        "api/state.py",
        "                registry.discard_staged(staged)  # type: ignore[union-attr]",
        "                pass",
        "a_failed_switch_drops",
        test_file=WQ,
    ),
    Mutation(
        "a failed refresh fences further edits",
        "api/workflow_routes.py",
        "    state.fence_refresh(written.plugin_id, folder)\n    log.error(",
        "    log.error(",
        "reload_fails",
        test_file=WQ,
    ),
    Mutation(
        "a local refresh fence is scoped to its project folder",
        "api/state.py",
        "                return (snap.folder_key, plugin_id) in self.refresh_fenced",
        "                return any(pid == plugin_id for _, pid in self.refresh_fenced)",
        "test_refresh_fence_",
        test_file=WQ,
    ),
    Mutation(
        "trust view reads the override with its entry",
        "api/workflow_routes.py",
        "            overrides_base=overrides_base,\n            trusted=trusted,",
        "            overrides_base=overrides_base and state.plugins.base_get(plugin_id) is not None,\n"
        "            trusted=trusted,",
        "the_trust_view_reads_entry_and_override",
        test_file=WQ,
    ),
    Mutation(
        "a failed journal load fails closed on every call",
        "workflow_journal.py",
        "        self._failure = reason\n        return WorkflowJournalError(reason)",
        "        self._writes = {}\n        return WorkflowJournalError(reason)",
        "test_journal_fail_closed_",
        test_file=WQ,
    ),
    Mutation(
        "an unrepaired malformed copy fences a restart",
        "workflow_journal.py",
        "        if self._corrupt_copies():\n            log.error(",
        "        if False:\n            log.error(",
        "test_journal_fail_closed_malformed",
        test_file=WQ,
    ),
    Mutation(
        "plugins.changed names its opening",
        "api/state.py",
        '"pluginIds": list(plugin_ids), "opening": opening})',
        '"pluginIds": list(plugin_ids)})',
        "plugins_changed_websocket",
        test_file="tests/test_project_plugins.py",
    ),
    Mutation(
        "360.1 Stop revokes the thread's token and grants before its session ends",
        "assistant/service.py",
        "        if current:\n            self._revoke_authority()\n        thread.record = None",
        "        thread.record = None",
        "stop_revokes",
        test_file=AQ,
        also=(
            (
                "            else:\n                self._revoke_authority()\n"
                '                self._begin_cleanup(thread, "stopped")\n',
                '            else:\n                self._begin_cleanup(thread, "stopped")\n',
            ),
        ),
    ),
    Mutation(
        "360.1 Stop's cleanup retires the thread before its session ends",
        "assistant/service.py",
        "                await cleanup.drained.wait()\n            with self._lock:\n",
        "                await cleanup.drained.wait()\n            await self.shutdown(thread)\n"
        "            with self._lock:\n",
        "stop_revokes",
        test_file=AQ,
    ),
    Mutation(
        "367.F3 Stop revokes the agent's authority at ingress, never queued",
        "assistant/service.py",
        "            else:\n                self._revoke_authority()\n"
        '                self._begin_cleanup(thread, "stopped")\n',
        '            else:\n                self._begin_cleanup(thread, "stopped")\n',
        "202_at_once",
        test_file=AQ,
    ),
    Mutation(
        "367.N5 Stop is admitted and pinned at ingress",
        "api/assistant_routes.py",
        "        opening = state.admission_check(allow_saving=True)\n        instance = body",
        "        opening = state.current_opening()\n        instance = body",
        "strict_mode",
        test_file=AQ,
    ),
    Mutation(
        "367.N5 a Stop never selects a thread started since",
        "assistant/service.py",
        "            instance = thread.instance if thread_instance is None else thread_instance\n",
        "            instance = thread.instance\n",
        "never_stops_its_successor",
        test_file=AQ,
    ),
    Mutation(
        "367.N1 the thread stops only after its changes past their grant check",
        "assistant/service.py",
        "                await cleanup.drained.wait()\n",
        "                pass\n",
        "202_at_once",
        test_file=AQ,
    ),
    Mutation(
        "367.4 the last change's leave wakes the cleanup",
        "assistant/service.py",
        "            cleanup.loop.call_soon_threadsafe(cleanup.drained.set)\n",
        "            pass\n",
        "202_at_once",
        test_file=AQ,
    ),
    Mutation(
        "367.4 Stop always answers 202",
        "api/assistant_routes.py",
        "        return Response(status_code=202)\n",
        "        return Response(status_code=204)\n",
        "202_at_once or worker_pool or replay_failure",
        test_file=AQ,
    ),
    Mutation(
        "367.5 stopping refuses ACP permissions and controls",
        "assistant/service.py",
        "        thread.stopping = True\n",
        "        thread.stopping = False\n",
        "stop_blocks_queued_permission",
        test_file=AQ,
    ),
    Mutation(
        "367.5 positive ACP decision must still be authorized at delivery",
        "assistant/service.py",
        '                log.info("assistant permission withdrawn before delivery")\n'
        "                decision = None\n",
        "                pass\n",
        "stop_refuses_captured_controls",
        test_file=AQ,
    ),
    Mutation(
        "367.5 failure cannot report completion before drain",
        "assistant/service.py",
        "            failure = stopped_texts(e, self._stderr)\n",
        "            failure = stopped_texts(e, self._stderr)\n"
        '            self._set_state("error", failure[1], thread=thread)\n',
        "run_failure_waits_for_drain",
        test_file=AQ,
    ),
    Mutation(
        "367.6 failed cleanup still publishes terminal status",
        "assistant/service.py",
        "                    self._finish_cleanup(cleanup)\n",
        "                    pass\n",
        "cleanup_exception_leaves_terminal",
        test_file=AQ,
    ),
    Mutation(
        "367.5 GET remains live through shutdown",
        "assistant/service.py",
        "            await self.shutdown(thread)\n        except asyncio.CancelledError:\n",
        '            self._state = "stopped"\n'
        "            await self.shutdown(thread)\n        except asyncio.CancelledError:\n",
        "retirement_and_shutdown",
        test_file=AQ,
    ),
    Mutation(
        "367.4 one cleanup owner per stopped thread",
        "assistant/service.py",
        "        self._cleanups[key] = cleanup\n",
        "        pass\n",
        "202_at_once or retirement_and_shutdown or exiting_during",
        test_file=AQ,
    ),
    Mutation(
        "367.4 the agent's exit leaves the stopped thread to its one cleanup",
        "assistant/service.py",
        "                self._revoke_authority()\n"
        '                self._begin_cleanup(thread, "the agent ended")\n',
        '                self._retire(thread, "the agent ended")\n',
        "exiting_during",
        test_file=AQ,
    ),
    Mutation(
        "367.4 a session ignoring cancellation is never awaited without a bound",
        "assistant/service.py",
        "                done, _ = await asyncio.wait({task}, timeout=SHUTDOWN_GRACE_SEC)\n"
        "                if not done:\n",
        "                await task\n                if False:\n",
        "never_awaited_without_a_bound",
        test_file=AQ,
    ),
    Mutation(
        "367.N2 an answer without an instance is bound to its card",
        "assistant/service.py",
        "                thread_instance = card.thread_instance\n",
        "                thread_instance = thread.instance\n",
        "bound_to_its_card",
        test_file=AQ,
    ),
    Mutation(
        "367.N4 Stop's cancelled cards do not depend on the record",
        "assistant/service.py",
        '                    self._entries[i] = entry.model_copy(update={"status": "cancelled"})\n',
        "                    pass\n",
        "history_record_fails",
        test_file=AQ,
    ),
    Mutation(
        "367.F1 an approval answer names its thread instance",
        "assistant/service.py",
        "            if thread.instance != thread_instance:\n"
        '                log.warning("assistant approval answer refused',
        '            if False:\n                log.warning("assistant approval answer refused',
        "another_thread_instance",
        test_file=AQ,
    ),
    Mutation(
        "367.F1 entry ids are never lowered on a resume",
        "assistant/service.py",
        "self._counter = max([self._counter, *numbers])",
        "self._counter = max(numbers, default=self._counter)",
        "another_thread_instance",
        test_file=AQ,
    ),
    Mutation(
        "367.F2 a switch revokes authority before it takes the history record",
        "assistant/service.py",
        "        thread.retired = True\n        if current:\n            self._revoke_authority()\n"
        "        thread.record = None\n        try:",
        "        thread.record = self._thread_record() if current else None\n        thread.retired = True\n"
        "        if current:\n            self._revoke_authority()\n        try:",
        "history_record_fails",
        test_file=AQ,
        also=(
            (
                '            self._revoke_authority()\n            self._mode = "manual"\n',
                '            self._mode = "manual"\n',
            ),
            (
                '            self._retire(self._thread, "project switch")\n',
                '            self._retire(self._thread, "project switch")\n'
                "            self._revoke_authority()\n",
            ),
        ),
    ),
    Mutation(
        "367.F5 M10 a switch clears the session's mode choice",
        "assistant/service.py",
        '            self._mode = "manual"\n'
        "            self._session_choice = None\n"
        "            self._requested_mode = None\n"
        "            self._mode_revision += 1\n            self._retire(",
        '            self._mode = "manual"\n            self._requested_mode = None\n'
        "            self._mode_revision += 1\n            self._retire(",
        "session_mode_choice",
        test_file=AQ,
    ),
    Mutation(
        "367.F5 M16 a committed step is spent inside its slot",
        "api/state.py",
        "                if scope is not None and scope.grant is not None and scope.committed:\n"
        "                    scope.grant.spend()",
        "                if False:\n                    scope.grant.spend()",
        "spent_inside_the_slot",
        test_file=AQ,
    ),
    Mutation(
        "367.F5 M11 a workflow write checks its grant in the slot",
        "api/workflow_routes.py",
        "    state.check_grant()  # a grant withdrawn since authorization writes nothing (403)",
        "    pass",
        "withdrawn_grant_writes_nothing",
        test_file=WQ,
    ),
    Mutation(
        "360.2 a switch retires the old thread",
        "assistant/service.py",
        '            self._retire(self._thread, "project switch")\n',
        "",
        "switch_retires",
        test_file=AQ,
    ),
    Mutation(
        "360.2 a message is queued only on the thread it was taken for",
        "assistant/service.py",
        "                if not self._owns(target):\n"
        '                    log.warning("assistant message refused',
        '                if False:\n                    log.warning("assistant message refused',
        "held_by_its_attachment",
        test_file=AQ,
    ),
    Mutation(
        "360.4 an import notes the cuts its committed batches added",
        "api/cut_routes.py",
        "        finally:\n            # The cuts the committed batches added",
        "        except BaseException:\n            raise\n        if True:\n"
        "            # The cuts the committed batches added",
        "records_exactly_the_cuts",
        test_file=AQ,
    ),
    Mutation(
        "a save in a change block is a committed effect",
        "api/state.py",
        "            if op is not None and op.revision != before:\n                self.commit_effect()",
        "            if False:\n                self.commit_effect()",
        "answer_fails or withdrawn_after_its_first_batch",
        test_file=AQ,
    ),
    Mutation(
        "a withdrawn grant commits nothing",
        "api/state.py",
        "if not use.enter():",
        "if not use.enter() and False:",
        "withdrawn_after_authorization",
        test_file=AQ,
    ),
    Mutation(
        "a committed step is never given back",
        "api/state.py",
        "if scope is not None and scope.grant is not None and not scope.committed:\n"
        "            scope.grant.release()",
        "if scope is not None and scope.grant is not None:\n            scope.grant.release()",
        "withdrawn_after_its_first_batch",
        test_file=AQ,
    ),
    Mutation(
        "a request that committed nothing gives its step back",
        "api/app.py",
        "                if project_scope.committed:\n                    use.spend()",
        "                if True:\n                    use.spend()",
        "refusal_before_any_change",
        test_file=AQ,
    ),
    Mutation(
        "an admitted job spends its step",
        "api/job_routes.py",
        "            state.commit_effect()  # an admitted job",
        "            pass  # an admitted job",
        "job_admission_and_its_record",
        test_file=AQ,
    ),
    Mutation(
        "360.5 a record write that failed before publishing keeps its step",
        "api/assistant_routes.py",
        "if assistant_records.path_of(folder, record.id).exists():",
        "if True:",
        "failed_before_publishing",
        test_file=AQ,
    ),
    Mutation(
        "360.6 a retired thread's late status is dropped",
        "assistant/service.py",
        "            if not self._owns(thread):\n"
        "                return\n            self._state, self._message",
        "            if False:\n                return\n            self._state, self._message",
        "late_output",
        test_file=AQ,
    ),
    Mutation(
        "360.6 an options answer for a retired thread is not applied",
        "assistant/service.py",
        '            if not self._owns(thread):\n                log.info("assistant setting answered after',
        '            if False:\n                log.info("assistant setting answered after',
        "options_answer_for_a_retired",
        test_file=AQ,
    ),
    Mutation(
        "cancel takes its target in the slot",
        "api/assistant_routes.py",
        'target = await in_slot("assistant.cancel", assistant.cancel_target, allow_saving=True)',
        "target = assistant.cancel_target()",
        "take_their_target",
        test_file=AQ,
    ),
    Mutation(
        "a grant is issued only for the authorized token",
        "assistant/service.py",
        "if not self._owns(thread) or self._token != token or self._opening != opening:",
        "if not self._owns(thread) or self._opening != opening:",
        "token_changed_issues_nothing",
        test_file=AQ,
    ),
    Mutation(
        "a start refused at its commit changes nothing",
        "assistant/service.py",
        '            if plan.opening is not None and (self._opening or "none") != plan.opening:\n'
        '                log.warning("assistant start refused: the project opening changed while preparing")',
        "            if False:\n"
        '                log.warning("assistant start refused: the project opening changed while preparing")',
        "refused_start_changes_nothing",
        test_file=AQ,
    ),
    Mutation(
        "a mode choice takes the central check of a change",
        "api/state.py",
        "self._admission_check(self._queue, Kind.WRITE, allow_saving=not upgrade)",
        "self._admission_check(self._queue, Kind.WRITE, allow_saving=True)",
        "choosing_a_mode",
        test_file=AQ,
    ),
    Mutation(
        "import progress names its opening",
        "api/cut_routes.py",
        '                    "opening": initial_opening,\n',
        "",
        "import_progress_and_ui",
        test_file=AQ,
    ),
    Mutation(
        "a change with no project open is refused",
        "assistant/service.py",
        "            if opening is None:\n"
        '                log.info("assistant change refused: no project is open")',
        '            if False:\n                log.info("assistant change refused: no project is open")',
        "no_project_open",
        test_file=AQ,
    ),
    Mutation(
        "an approval answered during Save as keeps its card",
        "api/assistant_routes.py",
        "        await in_slot(\n"
        '            "assistant.decide",\n'
        "            lambda: assistant.decide(entry_id, body.allow, body.always, "
        "thread_instance=body.thread_instance),\n"
        "        )",
        "        assistant.decide(entry_id, body.allow, body.always, thread_instance=body.thread_instance)",
        "while_save_as_copies",
        test_file=AQ,
    ),
]


def _environment(copy_root: Path) -> dict[str, str]:
    # No nested coverage: pytest-cov's COV_CORE_* and coverage's own subprocess patch
    # (COVERAGE_PROCESS_CONFIG / _START) would measure the mutated copy and write its data next to the
    # real run's, which then combines paths in the copy into the report.
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("COV_CORE_") and k not in ("COVERAGE_PROCESS_CONFIG", "COVERAGE_PROCESS_START")
    }
    env["PYTHONPATH"] = os.pathsep.join([str(copy_root), *filter(None, [env.get("PYTHONPATH")])])
    env["KOMADIRECTOR_TEST"] = "1"
    return env


@pytest.mark.parametrize("mutation", MUTATIONS, ids=[m.finding for m in MUTATIONS])
def test_reverting_a_fix_fails_its_test(mutation: Mutation, tmp_path: Path) -> None:
    copy_root = tmp_path / "src"
    shutil.copytree(PACKAGE, copy_root / "komadirector", ignore=shutil.ignore_patterns("__pycache__"))
    target = copy_root / "komadirector" / mutation.file
    source = target.read_text(encoding="utf-8").replace("\r\n", "\n")
    for find, replace in ((mutation.find, mutation.replace), *mutation.also):
        assert source.count(find) == 1, f"{mutation.finding}: a pattern no longer matches once: {find!r}"
        source = source.replace(find, replace)
    target.write_text(source, encoding="utf-8")
    env = _environment(copy_root)
    loaded = subprocess.run(
        [PYTHON, "-c", "import komadirector; print(komadirector.__file__)"],
        capture_output=True,
        text=True,
        env=env,
        cwd=CORE,
        timeout=60,
        check=True,
    )
    assert Path(loaded.stdout.strip()).resolve().is_relative_to(copy_root.resolve()), loaded.stdout
    command = [
        PYTHON,
        "-m",
        "pytest",
        "-q",
        "-x",
        "-p",
        "no:cacheprovider",
        "-p",
        "no:xdist",
        "-p",
        "no:randomly",
        "--basetemp",
        str(tmp_path / "run"),
        mutation.test_file,
        "-k",
        mutation.tests,
    ]
    try:
        run = subprocess.run(command, capture_output=True, text=True, env=env, cwd=CORE, timeout=TIME_LIMIT)
    except subprocess.TimeoutExpired:
        if mutation.hangs:
            return  # the case names a hang as the way this mutation shows
        pytest.fail(f"{mutation.finding}: its tests hung past {TIME_LIMIT} s instead of failing")
    summary = run.stdout.strip().splitlines()[-1:] if run.stdout else []
    assert run.returncode == 1, f"{mutation.finding}: its tests did not fail ({run.returncode}): {summary}"
