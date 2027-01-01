# Serial operations for a project opening

> Note: Save as copies to a local-drive target without renaming, rolling back, or deleting the original untitled folder; see [Development plan](../plan.md) and `core/AGENTS.md`.

This document defines execution for [project opening](project-opening.md). Each open project has one FIFO operation queue that owns its project model, workspace location, project registry, job project effects, and assistant authority. It runs one operation at a time and holds that slot through disk writes, effectful plugin calls, settlement, and publication.

## Admission, execution, and results

An operation represents one bounded project intent carrying an immutable owner, operation ID, arguments, and revision/resource/authorization preconditions. HTTP routes and shell commands enqueue operations; job workers, ACP callbacks, cache workers, and global configuration changes post typed messages to the owner captured at origin. Only the queue consumer invokes project mutators. The design target is a short dispatcher lock covering admission, mailbox state, and snapshot handoff with no caller holding it during waits or disk/plugin/ACP I/O (remaining lock-scope follow-ups tracked in `#9`).

- **W and L** check the supplied opening at admission before selecting resources; strict mode requires an explicit expectation (428 when missing). **A** checks opening, token, thread, and grant identity, refusing projectless agent mutations. At execution, the queue re-checks eligibility and mutable preconditions against current owned state so stale requests have no effect.
- Synchronous HTTP/IPC operations await their result future; background job admission returns its job response. Explicit cancellation and deadlines are cooperative until the first irreversible effect, after which the operation settles and cleans up even if the caller disconnected. Shutdown, stop, and completion messages have reserved queue capacity.
- All project mutations enter the queue (asset/import edits, cleanup preview/execution, timeline edits, project view settings, lifecycle, job admission/retry/finalize/save-again/cancel/clear, export delivery, trust/unload and registry load/swap, workflow validate/apply/create/revert, and assistant controls/approvals/mutations). Global preferences, diagnostics, secrets, and process readiness stay global.

### Read snapshots

**R** checks against an immutable committed snapshot published at operation boundaries (currently opening, location, revision, and project view in `api/state.py`; project-scoped plugin registries are published during handoff and reads use the current registry separately, while settings, job index, thread history, and full registry metadata are read from their own stores without joining the write queue). Discovery, settings, health, job/run, and assistant GETs read current committed state without joining the queue. Read-only provider RPCs borrow the selected instance from the current registry. Media reads resolve and pin a committed file handle while its storage is eligible; thumbnail encoding runs off-queue with private output and publishes through the owning queue.

## Lifecycle and storage ownership

A dispatcher routes commands for the current opening and keeps an empty-state queue for commands addressed to `none`. New, Open, Create, Close, Save as, and startup reopen are lifecycle operations on the current owner's queue. Transitions publish the replacement queue and its first committed snapshot in one dispatcher handoff, retire the predecessor, and order the project event before the successor publishes effects.

- **Switch/Close barrier:** Seals predecessor admission, lets earlier admitted operations settle (subject to cancellation), then retires remaining old requests as stale, discards old completion messages, cancels background work, and revokes assistant authority.
- **Private staging & quarantine:** Create, New, and Save as build in unique private staging folders excluded from Open, Recent, and startup discovery by identity and brand-neutral hidden staging markers (`staging.py`). Promotion uses an atomic no-clobber claim inside the lifecycle slot. Discarded untitled storage is detached into a private quarantine via an identity-checked rename before deferred deletion.
- **Save as:** Keeps the opening, thread, and queue, holding the busy receipt through copy completion, marker write, and inactive event while serving committed read snapshots. Foreground writes return 409 `ProjectSavingError` while Save as is active.
- **Quit and idle update shutdown:** Name the expected opening and enter its queue as barriers. Idle shutdown leaves admission open on refusal; ordinary quit seals admission only when the opening matches and no lifecycle barrier is active.

## Jobs and export

Job admission runs inside one operation after owned lookup, trust checks, input selection, and hashing, passing the selected input paths and provenance to the execution queue. Workers run concurrently and write outputs into private job storage (`job_routes.py`), never directly into the public project folder (inputs may still reference live project files). Completion messages carry the original opening, job, storage incarnation, and targets: if retirement wins, outputs and run records are not published and private output is discarded; if publication is permitted but post-run export delivery alone fails, the render and its run record are kept and reported as `undelivered`. If the finish hook fails (for example on a full disk), the job preserves its outputs with `saveError` for retry via `POST /jobs/{job_id}/save`. Render manifests are published immutably at admission, and export delivery writes via temporary file and atomic rename inside its operation.

## Assistant authority and remote outcomes

An opening owns its active thread, ACP connection, token, permissions, approvals, history target, and grant ledger. Every prompt, option change, approval, and callback names its original owner and thread instance.

- **Stop:** Pinned at ingress, marks the thread stopping, revokes its token/grants/Always-allow, cancels pending decisions, and installs one cleanup owner per opening and thread instance. Admitted Stop always answers **202** immediately on the event loop without using a queue slot, preserving permission mode until a project switch resets it to Manual.
- **Settlement:** A final `error` or `stopped` event from the cleanup owner reports completion; cancellation during quit never reports completion. A prompt releases the slot before awaiting turn completion; approvals initiate in a short operation, wait for user input outside the slot, and issue grants in an operation for the original thread and approval.
- **Remote workflow outcomes:** After a mutating remote RPC is dispatched, timeout, lost reply, generic HTTP error, malformed response, or cancellation is treated as an **unknown outcome** unless the provider confirms pre-write refusal. The step is spent, the proposal is invalidated, and the pack is fenced until an authoritative outcome lookup confirms `committed` (with result) or `not_applied` (without result) for the requested pack.
- **Trust:** Only Apply or Create into the local project folder records trust for the approved hashes. Apply does so only when the edited pack needed no confirmation: a project pack must already be trusted with exactly the base hashes of the write. Otherwise the edit is written and the pack stays unconfirmed. Create does so only for a call the user made or allowed on its own card; a grant issued without a card (a mode, a standing Always allow) writes the pack unconfirmed. Every admission of a job, each preprocessing step included, checks the trust of the exact pack instance it queues. Remote writes record no local trust. Mismatching hashes in a write answer settle as an unknown outcome.

## Registry and workflow edits

Registry builds and swaps run as single queue operations bound to their opening and location. Apply/Create/Revert run their required reload inside the write slot before subsequent operations observe the provider. If a committed write's refresh fails or a remote write outcome is unknown, further workflow writes to that pack are fenced (and a malformed or unreadable remote write journal fails closed across restarts until repaired), while reads and ordinary jobs stay available.

Validation stages a proposal bound to opening, location, exact provider instance, pack identity/role, base revision/hashes, and proposed hashes. Local stores compare and write atomically; remote providers enforce compare-and-write via negotiated conditional-write capability. An outcome lookup must name the approved pack, and no remote result confers local trust.

## Latency trade-off

Mutations, bounded remote I/O (5-second wall-clock budget for mutating workflow RPCs), and settlement execute in the slot while cached reads, pinned media, private job execution, and global settings run concurrently. Timeouts fence writers and cancel the transport; pending remote operations are journaled in core-owned recovery state independent of the opening and cleared on confirmed settlement. Long local imports and Save as report progress and stop only at safe boundaries.
