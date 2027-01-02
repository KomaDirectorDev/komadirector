# One opening for the open project

This document describes the project-opening identity, HTTP/WebSocket contract, and shell/renderer invariants. In the tables below, `api/` means `core/src/komadirector/api/`, `py/` means `core/src/komadirector/`, `shell/` means `app/shell-electron/src/`, and `ui/` means `app/ui/src/`.

> Note: Save as copies to a local-drive target without renaming, rolling back, or deleting the original untitled folder; see [Development plan](../plan.md) and `core/AGENTS.md`.

The [serial operation queue design](project-opening-queue.md) defines project execution, lifecycle storage ownership, assistant and job settlement, and workflow writes.

## Identity and lifetime

`CoreState` is the authority. It mints an opaque, process-independent random ID (`opening`) during each lifecycle queue handoff and keeps it in memory. New Untitled, Create, and Open install a fresh opening, even when Open resolves to the same folder. Close retires the ID and publishes the empty state as the literal `none`. Startup and restart mint a fresh ID for an open project, including a crash reopen of the same folder. Save as relocates the same opening to the copied folder, preserving the opening ID and monotonic content revision. A folder path is a location precondition only; folder equality never authorizes a mutation.

| Layer | Opening-scoped state |
| --- | --- |
| Core project (`py/project/store.py`, `api/state.py`) | `OpenProject.opening` is the single opening identity (`session` and `jobScope` response fields alias `opening`). Content `revision` is a monotonic precondition carried across Save as, and so are the steps of Undo and Redo of the cuts (`OpenProject.history`). |
| Assistant (`py/assistant/service.py`, `api/state.py`) | Compares `opening` directly across approval waits. Mode revision and thread instance remain separate per-thread checks. Save as updates the assistant's folder without rebinding authority. |
| Job queue & stores (`py/jobs.py`, `api/state.py`) | Stamps queue entries and asynchronous work with `opening`. Active folder-backed services belong to the current opening and location; persisted runs remain project history. |
| Shell (`shell/core.ts`) | Caches the current child's announced `{opening, folder}` and opening-tagged save state. The last folder is a restart hint only; unknown before announcement is distinct from confirmed `none`. |
| UI (`ui/core/queries.ts`, `ui/frame/Workbench.tsx`, `ui/state/ui.ts`) | Reads `opening` from core and uses it for resets, query namespaces, workspaces, and mode receipts. Durable folder-keyed preferences (resume view, history) migrate explicitly on Save as. |

## Request contract

`X-Project-Opening` carries the expected opening minted by core. Clients capture it when an action starts (including before native dialogs) and preserve it through callbacks, retries, and awaits. `none` is sent for commands started against a known empty state. The dispatcher checks intent before admitting an operation, and the queue checks resource, authorization, and revision preconditions before executing it.

| Guard | Contract and refusal |
| --- | --- |
| **W** | Required opening for a mutation or project-scoped transient state change. Missing expectation → HTTP 428 `ProjectOpeningRequired`. Mismatch → 409 `ProjectChangedError`. Matching `none` on an operation requiring a project → 409 `NoProjectOpenError`. While Save as is active, foreground project writes → 409 `ProjectSavingError`. Malformed/conflicting expectations → 400. |
| **L** | W for lifecycle operations. Accepts `none` on commands that can run from empty. Preparation, installation, detachment, and retirement execute inside the lifecycle slot; staging folders stay private and ineligible for Open. |
| **R** | Optional opening for trusted desktop/API reads. Compares supplied expectation against the committed snapshot used to resolve the project, queue, registry, or media target. A missing header performs an unbound read of current state. Responses carry the actual opening (`X-Project-Opening: none` when empty); a scoped mismatch returns 409. Authenticated assistant reads are always bound to the authorized opening. |
| **A** | Agent scope from token/grant authorization. Authoritative even if an explicit header is present (conflicting caller values are rejected). No authorized opening on a project CHANGE → 403. Stale authorized opening at commit → 409. |
| **G** | App-global operation. No opening check for the global effect; any project-scoped branch routes through the captured opening's queue. |

## HTTP inventory

| Route | Kind | Guard and commit rule |
| --- | --- | --- |
| POST `/cuts/import`, `/cuts/import/undo`, `/cuts/import-storyboard` | Change | W in one import/undo operation, including project file and imported assets. |
| PUT `/cuts/order`; POST `/cuts/move`, `/cuts/delete`, `/cuts/duplicate` | Change | W in the cut edit operation. |
| POST `/cuts/undo`, `/cuts/redo` | Change | W, and the step must be the next one and fit the project ([design](cut-undo.md)). |
| PUT `/cuts/{cut_id}/preprocess`; POST `/cuts/{cut_id}/preprocess/run` | Change | W before choosing derived output, selecting input, and committing edit or submission. |
| POST `/pages/import`, `/pages/{page_id}/splits/from-run`; PUT `/pages/{page_id}/splits` | Change | W at import/split commit after validating run or page against the pinned opening. |
| PUT `/gaps/{after}/{before}/{prompt,intent,chosen,clip,clip/upscaled,pair-note,class,transition,mask}` | Change | W in the edit operation, including mask and asset writes. |
| POST `/gaps/{after}/{before}/{keys,runs,candidates/discard}`; PUT `/keys/{key_id}/time` | Change | W at insertion, run attachment, discard, and key timing commit. |
| GET `/gaps/{after}/{before}/evaluations` | Read | R when resolving pair and run data. |
| POST `/timeline/build`; PUT `/timeline/items/{index}`, `/gaps/{after}/{before}/duration` | Change | W in the timeline or gap edit operation. |
| GET `/timeline/model-licences` | Read | R for timeline and licence inputs. |
| POST `/timeline/export`, `/timeline/export/{job_id}/save` | Change | W in admission for manifest and enqueue, with delivery in an owned completion operation. W for manual save from committed history or a same-opening live job. |
| POST `/jobs`, `/jobs/{job_id}/retry`, `/jobs/{job_id}/finalize`, `/jobs/{job_id}/save` | Change | W for owned job/plugin lookup, hashing, admission, or re-running an unsaved finish hook in one operation. |
| POST `/project/save-as` | Change | W (`state.run` default WRITE, keeping the opening and holding the busy receipt; with `cancelJobs`, two operations with an outside-the-slot wait for cancelled jobs). |
| GET `/project/untitled/kept` | Read | R (read-only list of kept untitled projects not open in this or another instance; not in `ASSISTANT_ROUTES`). |
| POST `/project/cleanup/preview`, `/project/cleanup` | Read / Change | W on both; preview token binds opening, location, and plan; cleanup confirms in the queue. |
| GET `/project` | Read | R; returns current `ProjectView.opening`, or no-project error with `X-Project-Opening: none`. |
| POST `/project/untitled`, `/project/create`, `/project/open`, `/project/close` | Change | L; handles shelving/discard of the checked predecessor inside the lifecycle operation. |
| POST `/jobs/cancel`, `/jobs/{job_id}/cancel` | Change | W and owned job lookup in the cancellation operation. |
| POST `/jobs/pause`, `/jobs/resume` | Change | W at the desktop command boundary (including `none`); preserves global pause/resume semantics. |
| POST `/jobs/clear` | Change | W; removes only this opening's terminal entries. |
| GET `/jobs`, `/jobs/{job_id}` | Read | R with current-opening filter; detail of another opening returns 404. |
| GET `/runs`, `/runs/{run_id}` | Read | R before reading/pinning the current run store. |
| GET `/img/cut/{cut_id}`, `/img/file/{rel:path}`, `/clip/file/{rel:path}` | Read | R before resolving paths, checking ETag, or serving a range. First-party media URLs include `opening` query; disagreeing header/query returns 400. Thumbnail writes publish through the owning queue. |
| GET `/settings`; PUT/DELETE `/settings/values/{key}`; POST `/settings/recent/forget` | Read / Change | G for ordinary settings and Recent; R for opening-dependent assistant receipt; W for `assistant.mode` and project-originated `ui.projectViews`. |
| GET/PUT `/connections`; PUT `/runtime/env` | Read / Change | G; secrets never enter events. |
| GET `/assistant` | Read | R for live status, including `none`. |
| POST `/assistant/start` | Change | W for thread start/installation with the owned thread and resume target (allows `none`). |
| GET/DELETE `/assistant/threads`, `/assistant/threads/{thread_id}` | Read / Change | R at history selection; W in delete and active thread check. |
| POST `/assistant/prompt` | Change | W for every prompt, dispatched from the queue to the captured ACP thread. |
| POST `/assistant/cancel`, `/assistant/stop`; PUT `/assistant/options/{option_id}` | Change | W for control operations on the captured agent/thread (Stop answers 202 immediately). |
| PUT `/assistant/auto-approve`, `/assistant/mode` | Change | W under `choose_assistant_mode` with independent upgrade revision check. |
| POST `/assistant/approvals/{entry_id}`, `/assistant/ui`, `/assistant/approve` | Change | W on user decision and entry ownership; A/W on agent grant request and UI command. |
| POST/GET `/assistant/records` | Change / Read | A/W for writes against committed grant effects; R/A for reads. |
| GET `/plugins`, `/plugins/{plugin_id}`, `/plugins/{plugin_id}/health`; POST `/plugins/{plugin_id}/settings/validate` | Read | R at project registry selection; borrows the snapshot's plugin instance. |
| GET `/plugins/{plugin_id}/workflow`, `/plugins/{plugin_id}/workflow/nodes`; POST `/plugins/{plugin_id}/workflow/validate` | Read / Stage | R on reads; W for validation staging a proposal bound to opening, exact provider, and base revision. |
| POST `/plugins/{plugin_id}/workflow/apply`, `/plugins/{plugin_id}/workflow/revert`, `/workflows` | Change | W/A in one operation spanning selection, conditional write, settlement, and refresh. |
| GET/POST `/plugins/{plugin_id}/trust`; POST `/plugins/{plugin_id}/unload` | Read / Change | R for inspect; W for trust and unload through commit. |
| GET `/health` | Read | G for process readiness; takes an R snapshot for project warning/metadata. |
| WebSocket `/events` | Stream | Process-wide authenticated stream delivering opening-tagged events (WS 1008 on invalid auth, WS 1013 on overflow). |

## Events, native commands, and renderer invariants

All producers capture `opening` at the source and emit transition announcements in commit order. `project.changed` signals clients to reconcile the authoritative snapshot.

- **WebSocket events:** `hello` carries the committed current opening; `project.changed` tags edits and transitions (including `previousOpening`); `project.save_progress`, `job.changed`, `job.progress`, `jobs.cleared`, `assistant.changed`, `assistant.entry`, `assistant.record`, `ui.command`, and opening-local `plugins.changed` all carry their origin opening so mismatches are dropped.
- **Shell & IPC:** Core stdout `project` and `saving` announcements carry `opening`. Stdin `shutdown` and `shutdown-if-idle` carry expected opening (including `none`) and refuse stale/busy requests without killing the core. Native close prompts, `dialog.open`/`dialog.save`, `menu.command`, `core.restart`, and `update.apply` capture and verify the rendered opening.
- **No transport fill:** The UI request middleware (`ui/core/projectScope.ts`) never injects `X-Project-Opening`. Every project mutation takes `opening` as a required variable (`InOpening<T>` in `ui/core/queries.ts`) captured from the rendered project.
- **Chains stop on a switch:** Validation, pickers, batch/evaluation loops, imports, mask encoding, and video export checks verify the captured opening is still shown before each follow-up write.
- **Single admission rule:** `admitProject` (`ui/core/queries.ts`) and `projectVerdict` (`ui/core/projectScope.ts`) arbitrate every `/project` read, edit response, and lifecycle response (`reread`, `keep`, or `install`), never installing a retired opening.
- **Confirmed discard & job cancellation:** Discarding a populated Untitled requires `X-Project-Revision` (409 `DiscardNotConfirmedError` on mismatch). Save as with running jobs requires explicit `cancelJobs` IDs (409 `JobsNotConfirmedError` on mismatch).
- **Serialized shutdown coordination:** `CoreProcess.coordinate` serializes restarts, updates (`stopForUpdate`), and quits one at a time, using a single reply slot.
- **Wire compatibility:** `X-Project-Session` is accepted as a legacy alias of `X-Project-Opening` when equal. Strict mode answers 428 for headerless main-token project mutations.
