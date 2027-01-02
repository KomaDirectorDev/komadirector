// Generated from core/openapi.json by app/core-client/scripts/generate.mts. Do not edit.
// Regenerate: `npm run generate` in app/.
/** The API version these types describe (the core's `API_VERSION`). */
export const API_VERSION = "3";
export type paths = {
    "/assistant": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * Assistant Status
         * @description The agent's status, read after the request's opening check (another opening: 409).
         */
        get: operations["assistant_status_assistant_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/assistant/approvals/{entry_id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Assistant Decide
         * @description The user's answer to an approval. Checked against the expected opening, and refused (409)
         *     while Save as copies, so the approval stays pending and can be answered after it. The answer
         *     is a message in the opening's slot. It names the card's thread instance: an answer for another
         *     thread instance is refused (409) and answers nothing.
         */
        post: operations["assistant_decide_assistant_approvals__entry_id__post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/assistant/approve": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Assistant Approve
         * @description For the agent's tools: waits for the user's decision.
         *
         *     A grant lets that tool call, with these arguments, make each of its requests once. It is issued
         *     in the opening's slot, only for the token and opening this request was authorized with, and
         *     only while the thread that asked is still the current, live one. "no_project": no project is
         *     open, so there is nothing to change.
         */
        post: operations["assistant_approve_assistant_approve_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/assistant/auto-approve": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        /**
         * Assistant Auto Approve
         * @description Older clients: on is mode auto, off is mode manual, chosen like `PUT /assistant/mode`. On needs
         *     the open project's opening (X-Project-Opening, or its older name X-Project-Session) and
         *     X-Assistant-Mode-Revision. Off applies without the header or with the open opening (Save as keeps
         *     it); with an opening that is gone it is refused (409) and changes nothing.
         */
        put: operations["assistant_auto_approve_assistant_auto_approve_put"];
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/assistant/cancel": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Assistant Cancel
         * @description Cancel the agent's turn: the session is taken in the opening's slot, cancelled after.
         */
        post: operations["assistant_cancel_assistant_cancel_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/assistant/mode": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        /**
         * Assistant Mode
         * @description The permission mode the user chose (the core enforces it). It is the same choice as the
         *     `assistant.mode` setting: stored there, kept for the next thread, and applied at once to an agent
         *     that is running or starting.
         *
         *     Downgrades: manual and plan only take permission away, so the revision header is not read for
         *     them. They are in force at once without X-Project-Opening (X-Project-Session) or with the open
         *     opening, which Save as keeps; with an opening that is gone (another project, or after New, Open
         *     or Close) they are refused (409), nothing changes, and the UI reads the mode again
         *     (docs/design/project-opening.md). auto and accept_edits need the open opening and the current
         *     `modeRevision` (X-Assistant-Mode-Revision), or they are refused (409): a mode chosen since, or a
         *     project switch, means the choice must be made again.
         */
        put: operations["assistant_mode_assistant_mode_put"];
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/assistant/options/{option_id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        /**
         * Assistant Option
         * @description Sets one of the agent's session settings it offers (`agentOptions`: model, effort).
         *
         *     The thread and its session are taken in the opening's slot; the agent's answer is applied only
         *     while that thread is still the current, live one.
         */
        put: operations["assistant_option_assistant_options__option_id__put"];
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/assistant/prompt": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Assistant Prompt
         * @description Sends the user's message to the thread that is current when it arrives.
         *
         *     The thread is taken at ingress, under the request's opening check: with `threadId` (a plan's
         *     Run as) only while that thread (and `threadInstance`, when given) is still current. Its
         *     attachments are read privately; then, in the opening's slot, the message is added and queued
         *     only while that same thread is still the current, live one, so a message never reaches a
         *     thread started since or another opening's thread.
         */
        post: operations["assistant_prompt_assistant_prompt_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/assistant/records": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * Assistant Record List
         * @description The changes assistant agents made to the open project, oldest first.
         */
        get: operations["assistant_record_list_assistant_records_get"];
        put?: never;
        /**
         * Assistant Record
         * @description For the agent's tools: records the change it made with a grant, after that change.
         *
         *     Takes no body: the tool, the user's request and the arguments come from the grant, and the
         *     runs, outputs, keys and settings differences from what the core's routes did with it.
         */
        post: operations["assistant_record_assistant_records_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/assistant/start": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Assistant Start
         * @description Start the agent in the open project (or with none). The opening the request was checked
         *     against is pinned and checked again when the agent's token is installed.
         */
        post: operations["assistant_start_assistant_start_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/assistant/stop": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Assistant Stop
         * @description Stop the agent: always answers 202 ("stopping") immediately.
         *
         *     At ingress the request is admitted (another opening 409, an unnamed one 428 in strict mode,
         *     else pinned to the opening then). Then, on the event loop and under the assistant lock, never
         *     queued and never on a worker thread, the thread's token, grants and Always allow are revoked
         *     and its one cleanup owner is created (`AssistantService.stop_thread`): a long operation, a
         *     full or sealed queue or a busy worker pool can neither delay nor refuse it. The answer never
         *     waits for the agent's changes in flight. Completion is reported only by the `assistant.changed`
         *     event that says the thread stopped: the owner waits until the last change of the thread that
         *     passed its grant check ended, then retires the thread (its pending approvals are cancelled,
         *     its view and history kept), ends its ACP session and publishes that status, each once. A
         *     retry, or a Stop after the agent exited, joins that owner; `threadInstance` names the thread
         *     meant, so a successor is never stopped. Stopping preserves the permission mode and the
         *     session choice. Switching projects resets them.
         */
        post: operations["assistant_stop_assistant_stop_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/assistant/threads": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * Assistant Threads
         * @description Past threads of the open project, kept in app data (never in the project folder).
         */
        get: operations["assistant_threads_assistant_threads_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/assistant/threads/{thread_id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Assistant Thread */
        get: operations["assistant_thread_assistant_threads__thread_id__get"];
        put?: never;
        post?: never;
        /**
         * Assistant Delete Thread
         * @description Delete a past thread of the open project (not the open thread), in the opening's slot.
         */
        delete: operations["assistant_delete_thread_assistant_threads__thread_id__delete"];
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/assistant/ui": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Assistant Ui
         * @description For the agent's tools: the UI follows with a `ui.command` event, sent only while the opening
         *     the agent was authorized for is open. The event names the opening the request was checked
         *     against.
         */
        post: operations["assistant_ui_assistant_ui_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/clip/file/{rel}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * Clip File
         * @description A motion clip under runs/ or gaps/ (GIF, WebP, MP4, WebM), sent as it is.
         */
        get: operations["clip_file_clip_file__rel__get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/connections": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Connections */
        get: operations["get_connections_connections_get"];
        /** Put Connections */
        put: operations["put_connections_connections_put"];
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/cuts/{cut_id}/preprocess": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        /** Set Cut Preprocess */
        put: operations["set_cut_preprocess_cuts__cut_id__preprocess_put"];
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/cuts/{cut_id}/preprocess/run": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Run Cut Preprocess */
        post: operations["run_cut_preprocess_cuts__cut_id__preprocess_run_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/cuts/delete": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Delete Cuts
         * @description Remove cuts, which `POST /cuts/undo` takes back.
         *
         *     While an unfinished job makes something for a gap that would go, the answer is 409 `CutJobError`,
         *     which names the job, and nothing is removed.
         */
        post: operations["delete_cuts_cuts_delete_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/cuts/duplicate": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Duplicate Cuts */
        post: operations["duplicate_cuts_cuts_duplicate_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/cuts/import": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Import Cuts
         * @description Import cut images in batches; each batch commits on its own.
         *
         *     An assistant's import step is spent by its first committed batch, and the cuts every committed
         *     batch added are noted on its grant also when a later batch fails, so the change record names
         *     exactly the cuts that were imported. Progress events carry the opening.
         */
        post: operations["import_cuts_cuts_import_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/cuts/import-storyboard": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Import Storyboard */
        post: operations["import_storyboard_cuts_import_storyboard_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/cuts/import/undo": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Undo Import
         * @description Take back an import; send its answer's revision as X-Project-Revision.
         */
        post: operations["undo_import_cuts_import_undo_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/cuts/move": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Move Cuts */
        post: operations["move_cuts_cuts_move_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/cuts/order": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        /** Reorder Cuts */
        put: operations["reorder_cuts_cuts_order_put"];
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/cuts/redo": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Redo Cuts
         * @description Make the last undone change of the cuts again.
         *
         *     Answers 409 `UndoConflictError` when `step` is not the last undone one or newer work would be
         *     lost, and 409 `CutJobError` as a removal does. Nothing is changed then.
         */
        post: operations["redo_cuts_cuts_redo_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/cuts/undo": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Undo Cuts
         * @description Take back the last removal or change of the order of the cuts; other later edits stay.
         *
         *     Answers 409 `UndoConflictError` with the reason, and changes nothing, when `step` is not the
         *     last one or a later change is in the way.
         */
        post: operations["undo_cuts_cuts_undo_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/gaps/{after}/{before}/candidates/discard": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Discard Gap Candidate */
        post: operations["discard_gap_candidate_gaps__after___before__candidates_discard_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/gaps/{after}/{before}/chosen": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        /** Set Gap Chosen */
        put: operations["set_gap_chosen_gaps__after___before__chosen_put"];
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/gaps/{after}/{before}/class": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        /**
         * Set Gap Class
         * @description Set the gap's class as the author; null clears it.
         */
        put: operations["set_gap_class_gaps__after___before__class_put"];
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/gaps/{after}/{before}/clip": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        /**
         * Set Gap Clip
         * @description Fill the gap with a clip made by a motion plugin (FR-15), or remove its clip.
         */
        put: operations["set_gap_clip_gaps__after___before__clip_put"];
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/gaps/{after}/{before}/clip/upscaled": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        /**
         * Set Gap Clip Upscaled
         * @description Use an upscale run's output as the enlarged copy of the gap's clip that export plays,
         *     or drop the copy.
         */
        put: operations["set_gap_clip_upscaled_gaps__after___before__clip_upscaled_put"];
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/gaps/{after}/{before}/duration": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        /**
         * Set Gap Duration
         * @description Set the total length of a root gap on the timeline (docs/plan.md §7, rule 1 & 3).
         *
         *     Later items ripple by the difference while accepted keys keep their offsets inside the gap.
         *     Refuses shortening that pushes any key outside its gap or out of order.
         */
        put: operations["set_gap_duration_gaps__after___before__duration_put"];
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/gaps/{after}/{before}/evaluations": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * Gap Evaluations
         * @description Scores and comments of `evaluate` runs on this gap's candidates, read from the run records.
         */
        get: operations["gap_evaluations_gaps__after___before__evaluations_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/gaps/{after}/{before}/intent": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        /**
         * Set Gap Intent
         * @description Write the gap's whole intent, or only its changed fields.
         *
         *     A field that something else changed since it was read answers 409 `IntentConflictError`, and
         *     nothing is written.
         */
        put: operations["set_gap_intent_gaps__after___before__intent_put"];
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/gaps/{after}/{before}/keys": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Accept Gap Key */
        post: operations["accept_gap_key_gaps__after___before__keys_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/gaps/{after}/{before}/mask": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        /**
         * Put Gap Mask
         * @description Store a mask drawn in the UI (FR-10) as a single-channel PNG inside the project.
         *
         *     The mask is the one image the UI makes itself, so there is no file path to pass: its bytes
         *     come once, as the request body (never JSON). Use the returned path as a generate job's `mask`.
         */
        put: operations["put_gap_mask_gaps__after___before__mask_put"];
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/gaps/{after}/{before}/pair-note": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        /** Set Gap Pair Note */
        put: operations["set_gap_pair_note_gaps__after___before__pair_note_put"];
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/gaps/{after}/{before}/prompt": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        /** Set Gap Prompt */
        put: operations["set_gap_prompt_gaps__after___before__prompt_put"];
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/gaps/{after}/{before}/runs": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Attach Gap Run */
        post: operations["attach_gap_run_gaps__after___before__runs_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/gaps/{after}/{before}/transition": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        /**
         * Set Gap Transition
         * @description Fill the gap with a plain timeline transition instead of generated frames.
         */
        put: operations["set_gap_transition_gaps__after___before__transition_put"];
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/health": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * Health
         * @description The core's version and the open opening. A request naming another opening answers 409.
         */
        get: operations["health_health_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/img/cut/{cut_id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Cut Image */
        get: operations["cut_image_img_cut__cut_id__get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/img/file/{rel}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** File Image */
        get: operations["file_image_img_file__rel__get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/jobs": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * List Jobs
         * @description Jobs of the open project opening (`jobScope`): a previous project's jobs are not listed.
         */
        get: operations["list_jobs_jobs_get"];
        put?: never;
        /** Submit Job */
        post: operations["submit_job_jobs_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/jobs/{job_id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * Get Job
         * @description One job of the open opening; another opening's job answers 404.
         */
        get: operations["get_job_jobs__job_id__get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/jobs/{job_id}/cancel": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Cancel Job
         * @description Cancel one job of the open opening; a late id from another opening answers 404.
         */
        post: operations["cancel_job_jobs__job_id__cancel_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/jobs/{job_id}/finalize": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Finalize Job
         * @description Run the final of a succeeded preview: same plugin, input and seed, full settings.
         *     Another opening's job answers 404 before anything about it is read; the preview is selected
         *     and the final admitted in one operation.
         */
        post: operations["finalize_job_jobs__job_id__finalize_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/jobs/{job_id}/retry": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Retry Job
         * @description Submit a failed or cancelled job again: same plugin, input, settings and seed. Only a job of
         *     the open project opening (`jobScope`) can be retried; one from before Save as runs in the new
         *     folder. Another opening's job answers 404 before anything about it is read. The job is
         *     selected and the retry admitted in one operation, so a clear or switch cannot come between
         *     .
         */
        post: operations["retry_job_jobs__job_id__retry_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/jobs/{job_id}/save": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Save Job Results
         * @description Save a finished job's results again: write its run record and attach its outputs to
         *     its gap, after an earlier attempt failed (`saveError`, e.g. a full disk). The plugin does not
         *     run again. Only a job of the open project opening (`jobScope`); one from before Save as is saved
         *     in the new folder, or refused when its files are not there. The answer's `saveError` is
         *     null when saving succeeded this time.
         */
        post: operations["save_job_results_jobs__job_id__save_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/jobs/cancel": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Cancel Jobs
         * @description Cancel many jobs at once; `queuedOnly` is "stop after current". Only jobs of the open
         *     project opening are cancelled.
         */
        post: operations["cancel_jobs_jobs_cancel_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/jobs/clear": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Clear Finished Jobs
         * @description Remove the open opening's finished jobs from the list; their outputs and run records stay.
         *     Jobs whose results are not saved stay listed and are counted in `keptUnsaved`: save their
         *     results again (`POST /jobs/{id}/save`), then clear them. Another opening's finished
         *     jobs stay, and with no project open nothing is removed.
         */
        post: operations["clear_finished_jobs_jobs_clear_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/jobs/pause": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Pause Queue
         * @description Queued jobs stay queued until the queue is resumed; running jobs go on. The pause is global:
         *     the request is validated at admission (an expected opening, or `none`, that is no longer open
         *     answers 409), then paused at once.
         */
        post: operations["pause_queue_jobs_pause_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/jobs/resume": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Resume Queue
         * @description Queued jobs start again. Global, checked against the expected opening like pause.
         */
        post: operations["resume_queue_jobs_resume_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/keys/{key_id}/time": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        /** Set Key Time */
        put: operations["set_key_time_keys__key_id__time_put"];
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/pages/{page_id}/splits": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        /**
         * Set Page Splits
         * @description Apply edited split polygons to a page, optionally checking `was` against its saved splits.
         *
         *     When `was` is provided and the page's saved splits differ from `was`, returns the existing
         *     cuts without writing if the page already holds the requested applied splits, or answers
         *     409 `SplitsConflictError` without writing anything. `cutsWas` does the same for the
         *     preprocessing steps and the order of the cuts, and `workWas` for the other work on removed
         *     cuts (409 `SplitsCutsConflictError`). While an
         *     unfinished job makes something for a cut or gap that would go away with a removed cut, the
         *     answer is 409 `SplitsJobError`.
         */
        put: operations["set_page_splits_pages__page_id__splits_put"];
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/pages/{page_id}/splits/from-run": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Page Splits From Run
         * @description Write the splits a segmentation run found to its page.
         *
         *     Answers 409 `SplitsJobError` without writing anything while an unfinished job makes something
         *     for a cut or gap that would go away with a replaced cut.
         */
        post: operations["page_splits_from_run_pages__page_id__splits_from_run_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/pages/import": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Import Page */
        post: operations["import_page_pages_import_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/plugins": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * List Plugins
         * @description Every registered plugin, with the open opening's project-local ones.
         */
        get: operations["list_plugins_plugins_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/plugins/{plugin_id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Plugin */
        get: operations["get_plugin_plugins__plugin_id__get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/plugins/{plugin_id}/health": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Plugin Health */
        get: operations["plugin_health_plugins__plugin_id__health_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/plugins/{plugin_id}/settings/validate": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Validate Plugin Settings */
        post: operations["validate_plugin_settings_plugins__plugin_id__settings_validate_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/plugins/{plugin_id}/trust": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * Get Plugin Trust
         * @description The safety report and trust status of a plugin's workflow pack in the open opening.
         *
         *     The entry and whether it overrides a base plugin are read together after the opening check;
         *     the safety check then runs on that borrowed instance outside every lock.
         */
        get: operations["get_plugin_trust_plugins__plugin_id__trust_get"];
        put?: never;
        /**
         * Trust Plugin
         * @description Trust the inspected hashes of a plugin's workflow pack, in the opening the user inspected.
         */
        post: operations["trust_plugin_plugins__plugin_id__trust_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/plugins/{plugin_id}/unload": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Unload Plugin
         * @description Stop a process plugin's process (frees its memory); it starts again on next use.
         */
        post: operations["unload_plugin_plugins__plugin_id__unload_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/plugins/{plugin_id}/workflow": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * Read Workflow
         * @description The plugin's workflow pack as the open opening sees it (the selected instance, borrowed).
         */
        get: operations["read_workflow_plugins__plugin_id__workflow_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/plugins/{plugin_id}/workflow/apply": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Apply Workflow
         * @description Write a staged edit over the base it was validated against, and reload in the same slot.
         */
        post: operations["apply_workflow_plugins__plugin_id__workflow_apply_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/plugins/{plugin_id}/workflow/nodes": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * List Workflow Nodes
         * @description Search the nodes the plugin's backend offers.
         */
        get: operations["list_workflow_nodes_plugins__plugin_id__workflow_nodes_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/plugins/{plugin_id}/workflow/revert": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Revert Workflow
         * @description Revert the pack to a revision or its base, from the pack the caller read (compared at write).
         */
        post: operations["revert_workflow_plugins__plugin_id__workflow_revert_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/plugins/{plugin_id}/workflow/validate": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Validate Workflow
         * @description Validate an edit; a valid one is staged as a proposal bound to this opening, the plugin
         *     instance that validated it and the base it was validated against (one operation).
         */
        post: operations["validate_workflow_plugins__plugin_id__workflow_validate_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/project": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * Get Project
         * @description The open project from the committed snapshot, and its opening in `X-Project-Opening`; with
         *     no project, 409 `NoProjectOpenError` with `X-Project-Opening: none` (the discovery read).
         */
        get: operations["get_project_project_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/project/cleanup": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Clean Candidates
         * @description Remove only the files in the confirmed, still-current preview.
         */
        post: operations["clean_candidates_project_cleanup_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/project/cleanup/preview": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Preview Cleanup
         * @description Count unchosen files for confirmation. The preview does not modify the project.
         */
        post: operations["preview_cleanup_project_cleanup_preview_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/project/close": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Close Project
         * @description Close the open project. An empty untitled project is discarded. With
         *     `X-Project-Opening` only the opening named is closed (and discarded); another answers 409.
         *
         *     An untitled project with content is discarded only when `X-Project-Revision` names the revision
         *     the user confirmed in the prompt; a missing or older one answers 409 `DiscardNotConfirmedError`
         *     and the project stays open. One without content whose folder holds user files,
         *     or that an earlier version's recovery ledger protects, closes without that revision too, but its
         *     folder is kept. When a confirmed discard cannot move the folder away after retries,
         *     the response carries `X-Project-Warning` and the project stays in the list of kept
         *     projects.
         */
        post: operations["close_project_project_close_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/project/create": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Create Project
         * @description Create a project in an empty or new folder and open it as a new opening.
         *
         *     The project is made in a private staging folder next to the destination, which nothing can
         *     open, and promoted to the destination with a no-clobber claim in this operation's slot: a
         *     refused or failed Create leaves the destination, and every folder above it, as it was.
         */
        post: operations["create_project_project_create_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/project/open": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Open Project
         * @description Open the project in a folder as a new opening, also when it is the open folder.
         *
         *     Runs after every write admitted before it, so a reopen of the open folder reads what they
         *     saved. Preparation only reads: a refused or failed Open changes nothing on disk, and a
         *     staging folder is never adopted.
         */
        post: operations["open_project_project_open_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/project/save-as": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Save Project As
         * @description Copy the open untitled project to a local-drive `target`.
         *
         *     Keeps the opening, its thread, its queue, and the original untitled folder on disk. Reads
         *     answer from the committed snapshot during the copy; new changes and switches are refused
         *     with 409 `ProjectSavingError`, and work queued before it runs after it settles, against the
         *     new location. Emits `project.save_progress` events during the copy and keeps the open
         *     untitled project intact if opening `target` fails. The busy receipt is this operation's own
         *     and ends, with the inactive event, before the slot is released, after marking the original
         *     untitled folder as saved and clearing the journal. Everything after
         *     the relocation is post-commit: each step runs whatever happened to the others, and the save
         *     succeeds with a `warning` that names what did not go through.
         *
         *     Unfinished jobs refuse it (409), unless `cancelJobs` names every one of them: then they
         *     are cancelled, waited for and recorded first. A job it does not name answers 409
         *     `JobsNotConfirmedError` with nothing cancelled. When the save fails after the cancel, or a job
         *     does not stop in time, the project stays open and the message says that jobs were cancelled.
         *     Results of a named job that could not be saved are counted in `unsavedResults` and the `warning`.
         */
        post: operations["save_project_as_project_save_as_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/project/untitled": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Create Untitled Project
         * @description Create and open a new untitled project in the app data folder.
         *
         *     Starts with one blank cut and a fresh project opening, cancels unfinished jobs, and resets
         *     session-scoped assistant modes to manual. When `discardPrevious` is true and the previous
         *     project was untitled, discards it even if it had content, but only when `X-Project-Revision`
         *     names the revision the user confirmed (else 409 `DiscardNotConfirmedError`, nothing changes);
         *     otherwise keeps an untitled project with content for the next launch. One without content whose
         *     folder holds user files is kept too unless that revision is named. With `X-Project-Opening`
         *     the project it replaces (or `none`) must still be open, or it answers 409 and changes nothing.
         *     If the previous untitled folder could not be moved away after retries, the answer carries
         *     `warning` (and `X-Project-Warning`) so the user knows it stays in the list of kept projects.
         */
        post: operations["create_untitled_project_project_untitled_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/project/untitled/kept": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * Kept Untitled Projects
         * @description The untitled projects with unsaved work that are not open: they are kept in app data
         *     until the user opens and saves or discards them. Launch opens only the newest one. Changes
         *     nothing, and needs no open project.
         */
        get: operations["kept_untitled_projects_project_untitled_kept_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/runs": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** List Runs */
        get: operations["list_runs_runs_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/runs/{run_id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Run */
        get: operations["get_run_runs__run_id__get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/runtime/env": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        /**
         * Put Runtime Env
         * @description The shell hands secrets over in memory (never written, logged or returned).
         */
        put: operations["put_runtime_env_runtime_env_put"];
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/settings": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * Get Settings
         * @description The app settings. A request that names an opening no longer open answers 409, so a mode
         *     read for another opening is never taken as this one's.
         */
        get: operations["get_settings_settings_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/settings/recent/forget": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Forget Recent */
        post: operations["forget_recent_settings_recent_forget_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/settings/values/{key}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        /**
         * Put Setting
         * @description Stores one UI value. `assistant.mode` is the user's permission mode choice for the open
         *     project session: checked like `PUT /assistant/mode` (an upgrade sends
         *     X-Assistant-Mode-Revision) and in force at once for an agent that is running or starting.
         *     `logging.diagnostic` is stored and applied as one step.
         */
        put: operations["put_setting_settings_values__key__put"];
        post?: never;
        /** Delete Setting */
        delete: operations["delete_setting_settings_values__key__delete"];
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/timeline/build": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Build Timeline
         * @description Replace the saved timeline with the current cut order and chosen still images.
         *
         *     Author edits are kept; `droppedEdits` lists edited items that are no longer on the timeline.
         */
        post: operations["build_timeline_timeline_build_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/timeline/export": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Export Timeline
         * @description Render the saved timeline with a `render` plugin (FR-17): a job whose output is the video.
         *
         *     The core writes the timeline as a `RenderTimeline` under `renders/` and submits it with the
         *     project's size and fps unless the request gives others. Another fps keeps each item's
         *     playback time: durations are rescaled to whole frames at that fps. Progress, cancel and the result
         *     come through the job API like any other job. With `destination` the finished video is also
         *     saved there before the job reads as succeeded; when that fails, the job fails with the reason.
         *
         *     One operation: the manifest is prepared, published as this admission's own immutable file and
         *     enqueued together; a refused admission removes only that file.
         */
        post: operations["export_timeline_timeline_export_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/timeline/export/{job_id}/save": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Save Timeline Export
         * @description Save a finished render at the exact destination confirmed by the user.
         */
        post: operations["save_timeline_export_timeline_export__job_id__save_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/timeline/items/{index}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        /**
         * Edit Timeline Item
         * @description Set or reset the duration, motion, focus and transition of one timeline item (FR-14), or the
         *     fit and retime of a clip item.
         *
         *     Edited properties are saved in project.json and kept when the timeline is rebuilt.
         */
        put: operations["edit_timeline_item_timeline_items__index__put"];
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/timeline/model-licences": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * Timeline Model Licences
         * @description Read the recorded model or service licences for the media on the saved timeline.
         */
        get: operations["timeline_model_licences_timeline_model_licences_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/workflows": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Create Workflow
         * @description Create a pack from a staged proposal, written by the plugin instance that validated it.
         */
        post: operations["create_workflow_workflows_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
};
export type webhooks = Record<string, never>;
export type components = {
    schemas: {
        /** AgentChoice */
        AgentChoice: {
            /** Name */
            name: string;
            /** Value */
            value: string;
        };
        /** AgentInfo */
        AgentInfo: {
            /** Name */
            name: string;
            /** Title */
            title: string | null;
            /** Version */
            version: string;
        };
        /**
         * AgentOption
         * @description A setting the agent offers for its session (ACP session config option), shown only when offered.
         */
        AgentOption: {
            /**
             * Category
             * @description model or thought_level (the agent's reasoning effort)
             */
            category: string;
            /** Choices */
            choices: components["schemas"]["AgentChoice"][];
            /** Currentvalue */
            currentValue: string;
            /** Id */
            id: string;
            /** Name */
            name: string;
        };
        /** AssistantApproveRequest */
        AssistantApproveRequest: {
            /**
             * Args
             * @description The tool call's arguments: what the user is shown in full, and what the grant is limited to (at most 32000 characters of JSON)
             */
            args?: {
                [key: string]: components["schemas"]["JsonValue"];
            };
            /**
             * Tool
             * @description One of the app's change tools
             */
            tool: string;
        };
        /** AssistantAutoApproveRequest */
        AssistantAutoApproveRequest: {
            /** On */
            on: boolean;
        };
        /**
         * AssistantDecisionRequest
         * @description The user's answer to one approval card, named with the thread instance the card was shown in.
         */
        AssistantDecisionRequest: {
            /** Allow */
            allow: boolean;
            /**
             * Always
             * @description With allow: also allow the same app tool for the rest of the session (each later call is still bound to its own arguments). Refused for the agent's own requests.
             * @default false
             */
            always?: boolean;
            /**
             * Threadinstance
             * @description The card's `threadInstance`: an answer for another thread instance (stopped, resumed or replaced since the card was shown) answers 409 and changes nothing. Optional for older clients: without it the answer is bound to the instance the card itself was asked in
             */
            threadInstance?: number | null;
        };
        /**
         * AssistantEntry
         * @description One transcript item. The UI replaces the item with the same id when it changes.
         */
        AssistantEntry: {
            /**
             * Attachmentpaths
             * @description user: absolute paths of the images attached to the message, in the order of `attachments` (the dock's "Add these as cuts" imports them)
             */
            attachmentPaths: string[];
            /**
             * Attachments
             * @description user: names of the images attached to the message
             */
            attachments: string[];
            /**
             * Clientid
             * @description user: optional client-made label echoed from POST /assistant/prompt on the live transcript entry; not written to conversation files
             */
            clientId?: string | null;
            /**
             * Detail
             * @description tool: arguments or result (shortened); approval: everything the approval covers, in full (an agent request past 40 000 characters says how many it leaves out)
             * @default
             */
            detail: string;
            /**
             * External
             * @description approval: a job on a plugin that may reach outside the computer or use a key; asked in every mode, and never allowed for the rest of the session
             * @default false
             */
            external: boolean;
            /** Id */
            id: string;
            /**
             * Kind
             * @enum {string}
             */
            kind: "user" | "agent" | "thought" | "tool" | "approval" | "plan" | "notice";
            /**
             * Mentions
             * @description user: short labels of what the message refers to (cuts, gaps, timeline items, files)
             */
            mentions: string[];
            /**
             * Source
             * @description approval: who asks (the agent, or an app tool)
             * @default
             * @enum {string}
             */
            source: "agent" | "app" | "";
            /**
             * Status
             * @description tool: pending/in_progress/completed/failed; approval: pending/allowed/always/denied/cancelled/auto/refused/outdated (always: allowed, and later calls of the same app tool need no approval this session; auto: allowed by the permission mode or an earlier Always allow; refused: Plan mode; outdated: the user allowed it, but what the card showed had changed, so it was not run)
             * @default
             */
            status: string;
            /**
             * Text
             * @default
             */
            text: string;
            /**
             * Threadinstance
             * @description approval: the thread instance (`AssistantStatus.threadInstance`) the card was asked in. `POST /assistant/approvals/{id}` names it, so an answer never reaches another thread's approval
             * @default 0
             */
            threadInstance?: number;
            /**
             * Title
             * @default
             */
            title: string;
            /** @description approval: core-computed workflow diff, custom-node warnings and model licence status */
            workflowApproval: components["schemas"]["WorkflowApprovalView"] | null;
            /**
             * Writes
             * @description approval: what an app tool changes, in the core's words and with the names it knows, never the agent's; empty for the agent's own requests
             * @default
             */
            writes: string;
        };
        /**
         * AssistantGrant
         * @description The answer to an agent tool's approval request (`POST /assistant/approve`).
         */
        AssistantGrant: {
            /** Grant */
            grant: string | null;
            /** Granted */
            granted: boolean;
            /**
             * Reason
             * @description Why there is no grant: "plan" (Plan mode refuses changes), "no_project" (no project is open, so there is nothing to change) or "outdated" (the user allowed it, but what its card showed had changed)
             */
            reason: string | null;
        };
        /** AssistantMention */
        AssistantMention: {
            /**
             * After
             * @description gap: the id of the cut before the gap
             */
            after?: string | null;
            /**
             * Before
             * @description gap: the id of the cut after the gap
             */
            before?: string | null;
            /**
             * Id
             * @description cut: the cut id
             */
            id?: string | null;
            /**
             * Index
             * @description timeline: the item's index on the main track
             */
            index?: number | null;
            /**
             * Kind
             * @enum {string}
             */
            kind: "cut" | "gap" | "timeline" | "file";
            /**
             * Path
             * @description file: an absolute path (an image, a folder or a zip)
             */
            path?: string | null;
        };
        /** AssistantModeRequest */
        AssistantModeRequest: {
            /**
             * Mode
             * @enum {string}
             */
            mode: "manual" | "accept_edits" | "plan" | "auto";
        };
        /** AssistantOptionRequest */
        AssistantOptionRequest: {
            /**
             * Value
             * @description One of the values the agent offers
             */
            value: string;
        };
        /**
         * AssistantPromptRequest
         * @description Request body for `POST /assistant/prompt`.
         */
        AssistantPromptRequest: {
            /**
             * Clientid
             * @description Optional client-made label echoed on this request's user entry in the live transcript . Decides nothing in the core, is never sent to the agent, and is not written to conversation files.
             */
            clientId?: string | null;
            /**
             * Images
             * @description Absolute paths of images to attach (sent to the agent as image blocks, scaled down)
             */
            images?: string[];
            /**
             * Mentions
             * @description What the message refers to (cuts, gaps, timeline items, files). The core checks each one and tells the agent the ids; the transcript shows short labels.
             */
            mentions?: components["schemas"]["AssistantMention"][];
            /** Text */
            text: string;
            /**
             * Threadid
             * @description The thread this message was written for, such as a plan's Run as: when given, the message is sent only while that thread is the current one and the request's X-Project-Session is still the open project session (empty with none open); otherwise 409
             */
            threadId?: string | null;
            /**
             * Threadinstance
             * @description With `threadId`: the status's `threadInstance` when the message was written, so a stop and resume of the same thread in between also answers 409
             */
            threadInstance?: number | null;
        };
        /** AssistantRecord */
        AssistantRecord: {
            /**
             * Aftermappinghash
             * @description SHA-256 of mapping.json after a workflow-pack change
             */
            afterMappingHash: string | null;
            /**
             * Afterworkflowhash
             * @description SHA-256 of workflow.json after a workflow-pack change
             */
            afterWorkflowHash: string | null;
            /**
             * Agent
             * @description The agent's name and version, as it reported them
             */
            agent: string | null;
            /**
             * Args
             * @description The tool's arguments
             */
            args: {
                [key: string]: components["schemas"]["JsonValue"];
            };
            /**
             * Baserun
             * @description The run the settings were compared with (null: the plugin's defaults)
             */
            baseRun: string | null;
            /**
             * Beforemappinghash
             * @description SHA-256 of mapping.json before a workflow-pack change
             */
            beforeMappingHash: string | null;
            /**
             * Beforeworkflowhash
             * @description SHA-256 of workflow.json before a workflow-pack change
             */
            beforeWorkflowHash: string | null;
            /**
             * Coreversion
             * @default 0.1.0
             */
            coreVersion: string;
            /**
             * Createdat
             * Format: date-time
             */
            createdAt: string;
            /**
             * Cuts
             * @description Ids of the cuts it added (import_cuts)
             */
            cuts: string[];
            /** Id */
            id: string;
            /**
             * Keys
             * @description Ids of the keys it created or changed
             */
            keys: string[];
            /**
             * Outputs
             * @description Project-relative files it produced
             */
            outputs: string[];
            /**
             * Request
             * @description The user's message the agent was answering when it made the change
             */
            request: string;
            /**
             * Runs
             * @description Ids of the jobs (run records) it started
             */
            runs: string[];
            /**
             * Settingsdiff
             * @description Parameters that differ from the base run
             */
            settingsDiff: {
                [key: string]: components["schemas"]["SettingChange"];
            };
            /** Tool */
            tool: string;
            /**
             * Version
             * @default 1
             */
            version: number;
            /**
             * Workflowdiff
             * @description Core-computed plain-language diff lines of a workflow edit
             */
            workflowDiff: string[];
            /**
             * Workflowrevision
             * @description Project-local workflow pack revision written or restored (e.g. r0001)
             */
            workflowRevision: string | null;
        };
        /** AssistantRecordsView */
        AssistantRecordsView: {
            /** Records */
            records: components["schemas"]["AssistantRecord"][];
        };
        /**
         * AssistantStartRequest
         * @description What `POST /assistant/start` runs: the agent, the mode asked for and a thread to continue.
         */
        AssistantStartRequest: {
            /**
             * Autoapprove
             * @description Older clients: the same as mode auto, with the same project-session condition
             * @default false
             */
            autoApprove?: boolean;
            /**
             * Command
             * @description The ACP agent's program and arguments
             */
            command: string[];
            /**
             * Cwd
             * @description Agent working folder (absolute, outside the open project's folder); default: a folder of its own in app data, one per project. A conversation continued after Save as keeps the folder it began in.
             */
            cwd?: string | null;
            /**
             * Mode
             * @description Permission mode (manual, accept_edits, plan, auto); default manual, or auto when auto_approve is set. The agent starts in the most restrictive of this mode and the mode the user chose in the open project session (`PUT /assistant/mode` or the `assistant.mode` setting). When none was chosen there, a saved plan still applies, else manual: a start sent before a newer Plan, or before the client read the settings, starts in plan. auto and accept_edits also need the open project's X-Project-Session, else manual. When the mode applied differs, the answer's `requestedMode` names the mode asked for. No mode lets a job on a plugin that may reach outside the computer or use a key run unasked.
             */
            mode?: ("manual" | "accept_edits" | "plan" | "auto") | null;
            /**
             * Resume
             * @description Continue a past thread of the open project (`GET /assistant/threads`): its transcript comes back, and the agent's session is loaded when it is the same agent and it can load sessions
             */
            resume?: string | null;
        };
        /**
         * AssistantStatus
         * @description The assistant as clients see it: state, agent, permission mode, thread and transcript.
         */
        AssistantStatus: {
            agent: components["schemas"]["AgentInfo"] | null;
            /**
             * Agentoptions
             * @description The agent's model and effort settings, when it offers them
             */
            agentOptions: components["schemas"]["AgentOption"][];
            /**
             * Autoapprove
             * @description mode is auto (kept for older clients)
             * @default false
             */
            autoApprove: boolean;
            /** Command */
            command: string[];
            /**
             * Coreinstance
             * @description Names this core process: `revision` and `modeRevision` count within one instance
             * @default
             */
            coreInstance: string;
            /** Entries */
            entries: components["schemas"]["AssistantEntry"][];
            /**
             * Imageprompts
             * @description The agent accepts images in prompts
             * @default false
             */
            imagePrompts: boolean;
            /**
             * Message
             * @default
             */
            message: string;
            /**
             * Mode
             * @description What the core does with the agent's project changes: manual asks for each one, accept_edits allows edits but asks for jobs, plan refuses changes, auto allows app tools. A job on a plugin that may reach outside the computer or use a key always asks.
             * @default manual
             * @enum {string}
             */
            mode: "manual" | "accept_edits" | "plan" | "auto";
            /**
             * Moderevision
             * @description Counts the permission mode choices the core took (and project switches), in this core process. Choosing auto or accept_edits must send it as X-Assistant-Mode-Revision: a choice made since answers 409. Also `assistantModeRevision` of `GET /settings`
             * @default 0
             */
            modeRevision: number;
            /**
             * Requestedmode
             * @description The mode the last start asked for, when the agent started in another one (`mode`, the mode applied): auto and accept_edits apply only when chosen in the open project session (`PUT /assistant/mode` or the `assistant.mode` setting with its X-Project-Session), otherwise the agent starts in manual, or in plan while that is the saved mode
             */
            requestedMode: ("manual" | "accept_edits" | "plan" | "auto") | null;
            /**
             * Revision
             * @description Grows with every change of this status in this core process: a snapshot with a lower revision than one already seen is older
             * @default 0
             */
            revision: number;
            /**
             * State
             * @enum {string}
             */
            state: "stopped" | "starting" | "ready" | "busy" | "error";
            /**
             * Threadid
             * @description The thread being shown (`GET /assistant/threads`)
             */
            threadId: string | null;
            /**
             * Threadinstance
             * @description Changes with every start and stop: the same `threadId` resumed later is another instance. A thread-bound message (`POST /assistant/prompt` `threadInstance`) names it
             * @default 0
             */
            threadInstance: number;
            /** @description Context use, when the agent reports it */
            usage: components["schemas"]["ContextUsage"] | null;
        };
        /**
         * AssistantStopRequest
         * @description Which thread a Stop is for; the body is optional for older clients.
         */
        AssistantStopRequest: {
            /**
             * Threadinstance
             * @description The `threadInstance` the user stopped. A Stop for a thread that was replaced since never stops its successor; it joins that thread's cleanup, if any. Without it: the current thread
             */
            threadInstance?: number | null;
        };
        /** AssistantThreadsView */
        AssistantThreadsView: {
            /**
             * Threads
             * @description The open project's past threads, most recent first
             */
            threads: components["schemas"]["ThreadSummary"][];
        };
        /** AssistantThreadView */
        AssistantThreadView: {
            /**
             * Agent
             * @description The agent's name and version, when it gave them
             */
            agent?: string | null;
            /**
             * Created
             * @description Seconds since the epoch
             */
            created: number;
            /** Entries */
            entries: components["schemas"]["AssistantEntry"][];
            /** Id */
            id: string;
            /**
             * Messages
             * @description Messages the user sent
             * @default 0
             */
            messages?: number;
            /** Title */
            title: string;
            /**
             * Updated
             * @description Seconds since the epoch
             */
            updated: number;
        };
        /** AssistantUiRequest */
        AssistantUiRequest: {
            /** Args */
            args?: {
                [key: string]: components["schemas"]["JsonValue"];
            };
            /**
             * Command
             * @enum {string}
             */
            command: "show_workspace" | "select_gap" | "set_compare_mode";
        };
        /** CancelJobsRequest */
        CancelJobsRequest: {
            /**
             * Gap
             * @description Only the jobs of this (after, before) gap
             */
            gap?: [
                string,
                string
            ] | null;
            /**
             * Queuedonly
             * @description Stop after current: running jobs finish, queued jobs are cancelled
             * @default false
             */
            queuedOnly?: boolean;
        };
        /** CancelJobsView */
        CancelJobsView: {
            /**
             * Cancelled
             * @description Ids of the jobs a cancel was requested for
             */
            cancelled: string[];
            /** Jobs */
            jobs: components["schemas"]["JobView"][];
        };
        /**
         * CandidateEvaluation
         * @description One evaluate plugin's latest verdict on one candidate.
         */
        CandidateEvaluation: {
            /** Candidate */
            candidate: string;
            /** Checklist */
            checklist: components["schemas"]["ChecklistResult"][];
            /** Comment */
            comment: string | null;
            /** Finishedat */
            finishedAt: string | null;
            /** Plugin */
            plugin: string;
            /** Runid */
            runId: string;
            /** Score */
            score: number | null;
        };
        /**
         * ChecklistResult
         * @description An evaluate plugin's verdict on one `Intent.checklist()` item (`Result.data["checklist"]`).
         */
        ChecklistResult: {
            /** Id */
            id: string;
            /**
             * Reason
             * @default
             */
            reason?: string;
            status: components["schemas"]["ChecklistStatus"];
        };
        /**
         * ChecklistStatus
         * @enum {string}
         */
        ChecklistStatus: "satisfied" | "missed" | "unsure";
        /** CleanupPreview */
        CleanupPreview: {
            /** Count */
            count: number;
            /** Token */
            token: string;
            /** Totalbytes */
            totalBytes: number;
        };
        /** CleanupPreviewRequest */
        CleanupPreviewRequest: {
            /** Keep */
            keep?: string[];
            /** Projectfolder */
            projectFolder: string;
        };
        /** CleanupRequest */
        CleanupRequest: {
            /** Token */
            token: string;
        };
        /** CleanupResult */
        CleanupResult: {
            /** Failedpaths */
            failedPaths: string[];
            /** Removedcount */
            removedCount: number;
        };
        /**
         * ClipUpscale
         * @description An enlarged copy of a gap's clip: one output of an `upscale` run of that gap, made from the clip.
         *
         *     Export uses it in place of the clip; the clip itself stays, so removing the copy plays the original.
         */
        ClipUpscale: {
            /** Fps */
            fps: number | null;
            /** Frames */
            frames: number | null;
            /** Height */
            height: number | null;
            /** Path */
            path: string;
            /** Plugin */
            plugin: string;
            /** Runid */
            runId: string | null;
            /** Width */
            width: number | null;
        };
        /**
         * ConnectionsUpdate
         * @description Non-secret connection values. A field left out stays; null or an empty string clears it.
         */
        ConnectionsUpdate: {
            /**
             * Acpagentcommand
             * @description A JSON array of strings or one command line; it runs a program on this computer
             */
            acpAgentCommand?: string | null;
            /**
             * Comfyuipacksdir
             * @description An existing folder (absolute path)
             */
            comfyuiPacksDir?: string | null;
            /**
             * Comfyuiurl
             * @description http:// or https:// URL of the ComfyUI server
             */
            comfyuiUrl?: string | null;
        };
        /**
         * ConnectionsView
         * @description Connection settings. Secrets appear only as their status, never as a value.
         */
        ConnectionsView: {
            /** @description The custom ACP agent command (`prompt.acp-custom`): it runs a program on this computer */
            acpAgentCommand: components["schemas"]["ConnectionValueView"];
            comfyuiPacksDir: components["schemas"]["ConnectionValueView"];
            comfyuiUrl: components["schemas"]["ConnectionValueView"];
            /**
             * Secrets
             * @description Status per secret name (GEMINI_API_KEY, KOMADIRECTOR_COMFYUI_TOKEN)
             */
            secrets: {
                [key: string]: components["schemas"]["SecretStatusView"];
            };
        };
        /** ConnectionValueView */
        ConnectionValueView: {
            /**
             * Effective
             * @description What plugins use: the environment variable's value when `source` is `env`, else `value`
             */
            effective: string | null;
            /**
             * Env
             * @description The environment variable plugins read this value from
             */
            env: string;
            /** @description `env`: a real environment variable set when the core started wins (the field is locked) */
            source: components["schemas"]["komadirector__connections__Source"];
            /**
             * Value
             * @description The value saved in connections.json, if any
             */
            value: string | null;
        };
        /** ContextUsage */
        ContextUsage: {
            /**
             * Size
             * @description The agent's context window in tokens
             */
            size: number;
            /**
             * Used
             * @description Tokens in the agent's context
             */
            used: number;
        };
        /** Cut */
        Cut: {
            /** Derived */
            derived: string | null;
            /** Id */
            id: string;
            /** Name */
            name: string | null;
            /** Preprocess */
            preprocess: components["schemas"]["PreprocessStep"][];
            /** Src */
            src: string;
        };
        /**
         * CutRef
         * @description One cut as the client showed it, sent in `PageSplitsRequest.cutsWas`.
         */
        CutRef: {
            /** Id */
            id: string;
            /** Preprocess */
            preprocess?: components["schemas"]["PreprocessStepInput"][];
        };
        /** CutsResult */
        CutsResult: {
            /** Cuts */
            cuts: components["schemas"]["Cut"][];
            project: components["schemas"]["ProjectView"];
        };
        /**
         * CutStepRequest
         * @description Undo or redo one step of the cuts.
         */
        CutStepRequest: {
            /**
             * Step
             * @description The `step` of the project view's `undo` or `redo`; refused (409) once another is next
             */
            step: string;
        };
        /**
         * CutStepView
         * @description The change of the cuts that Undo takes back next, or that Redo makes again next.
         */
        CutStepView: {
            /**
             * Blocked
             * @description Why it cannot run now, for the user: a later change is in the way, or newer work would be lost. null: it can run
             */
            blocked: string | null;
            /**
             * Cuts
             * @description The removed cuts; empty for a change of the order
             */
            cuts: string[];
            /**
             * Kind
             * @description `remove`: cuts were removed; `order`: their order was changed
             * @enum {string}
             */
            kind: "remove" | "order";
            /**
             * Step
             * @description Names the step in `POST /cuts/undo` or `/cuts/redo`
             */
            step: string;
        };
        /**
         * DiagnosticLoggingView
         * @description The diagnostic logging mode the core and the shell actually use (docs/logging.md).
         */
        DiagnosticLoggingView: {
            /**
             * On
             * @description Whether raw outside text (plugin, agent and render output) is logged now
             */
            on: boolean;
            /**
             * Source
             * @description `environment`: KOMADIRECTOR_LOG_DIAGNOSTIC decides and the `logging.diagnostic` setting has no effect; `setting`: the `logging.diagnostic` setting; `default`: neither is set (off)
             * @enum {string}
             */
            source: "environment" | "setting" | "default";
        };
        /** DroppedTimelineEdit */
        DroppedTimelineEdit: {
            /** Edited */
            edited: ("durationFrames" | "motion" | "focus" | "transition" | "fit" | "retime")[];
            /** Ref */
            ref: string;
        };
        /** ErrorBody */
        ErrorBody: {
            /** Message */
            message: string;
            /** Type */
            type: string;
        };
        /** ErrorResponse */
        ErrorResponse: {
            error: components["schemas"]["ErrorBody"];
        };
        /** FinalizeRequest */
        FinalizeRequest: {
            /**
             * Settings
             * @description Changes to the final's settings, over those the preview was asked with
             */
            settings?: {
                [key: string]: components["schemas"]["JsonValue"];
            };
            /**
             * Usecache
             * @default true
             */
            useCache?: boolean;
        };
        /** FolderRequest */
        FolderRequest: {
            /** Folder */
            folder: string;
        };
        /**
         * Gap
         * @description The gap between cut `after` and cut `before`.
         *
         *     A gap belongs to that pair of cuts. It is active while the two are adjacent in the cut order;
         *     after a reorder it is kept but inactive (its candidates no longer fit), and becomes active
         *     again if the pair is adjacent again.
         */
        Gap: {
            /** After */
            after: string;
            /** Before */
            before: string;
            /** Children */
            children: components["schemas"]["Gap"][];
            /** Chosen */
            chosen: string[];
            clip: components["schemas"]["GapClip"] | null;
            gapClass: components["schemas"]["GapClassInfo"] | null;
            /** Id */
            id: string | null;
            intent: components["schemas"]["Intent"] | null;
            /** Intentkeyids */
            intentKeyIds: (string | null)[];
            /** Leftkey */
            leftKey: string | null;
            /** Pairnote */
            pairNote: ("boils" | "drifts" | "ok") | null;
            /** Parentid */
            parentId: string | null;
            prompt: components["schemas"]["Prompt"];
            /** Rightkey */
            rightKey: string | null;
            /** Runs */
            runs: components["schemas"]["Run"][];
            /** Transition */
            transition: ("cut" | "fade" | "zoom") | null;
        };
        /** GapAcceptKeyRequest */
        GapAcceptKeyRequest: {
            /** Keyid */
            keyId?: string | null;
            /** Path */
            path: string;
            /**
             * Timeframes
             * @description Offset of the key inside its parent gap, in frames; omitted places it in the middle
             */
            timeFrames?: number | null;
        };
        /** GapCandidateRequest */
        GapCandidateRequest: {
            /** Path */
            path: string;
        };
        /** GapChosenRequest */
        GapChosenRequest: {
            /** Chosen */
            chosen: string[];
        };
        /**
         * GapClassInfo
         * @description A gap's class and where it came from.
         */
        GapClassInfo: {
            /** By */
            by: string | null;
            /** Runid */
            runId: string | null;
            /**
             * Value
             * @enum {string}
             */
            value: "same-shot" | "cut" | "large-motion";
        };
        /** GapClassRequest */
        GapClassRequest: {
            /**
             * Gapclass
             * @description The author's class for this gap; null clears it so a prompt plugin computes it again
             */
            gapClass: ("same-shot" | "cut" | "large-motion") | null;
        };
        /**
         * GapClip
         * @description The video clip that fills a gap (FR-15): one output of a motion run of that gap.
         *
         *     Frame count, frame rate and size come from the motion plugin's result (`DATA_FRAMES`, ...) and are
         *     None when the plugin did not report them. When the plugin is registered, they were checked against its
         *     `MotionLimits` when the clip was set. On the timeline it is a `clip` item.
         */
        GapClip: {
            /** Fps */
            fps: number | null;
            /** Frames */
            frames: number | null;
            /** Height */
            height: number | null;
            /** Path */
            path: string;
            /** Plugin */
            plugin: string | null;
            /** Runid */
            runId: string | null;
            upscaled: components["schemas"]["ClipUpscale"] | null;
            /** Width */
            width: number | null;
        };
        /** GapClipRequest */
        GapClipRequest: {
            /**
             * Path
             * @description A clip output of a motion run of this gap, or null to remove the gap's clip
             */
            path: string | null;
        };
        /** GapDurationRequest */
        GapDurationRequest: {
            /**
             * Durationframes
             * @description Total length of the root gap on the timeline, in frames (docs/plan.md §7)
             */
            durationFrames: number;
            /** Folder */
            folder: string;
        };
        /** GapEvaluationsView */
        GapEvaluationsView: {
            /** Evaluations */
            evaluations: components["schemas"]["CandidateEvaluation"][];
        };
        /**
         * GapIntentFields
         * @description Some fields of a gap's intent; one left out is not part of the request.
         */
        GapIntentFields: {
            /** Avoid */
            avoid?: string[] | null;
            /** Camera */
            camera?: string | null;
            /** Description */
            description?: string | null;
            /** Keep */
            keep?: string[] | null;
            /**
             * Keyids
             * @description The key of each of `steps`, or null
             */
            keyIds?: (string | null)[] | null;
            /**
             * Steps
             * @description Given together with `keyIds`: one field
             */
            steps?: components["schemas"]["IntentStep"][] | null;
        };
        /**
         * GapIntentRequest
         * @description The whole intent (`intent`, `keyIds`), or only the `changes` with what each field `was`.
         */
        GapIntentRequest: {
            /** @description The fields to write; the core keeps the other ones as it has them */
            changes?: components["schemas"]["GapIntentFields"] | null;
            /** @description Replaces the whole intent, whatever is saved */
            intent?: components["schemas"]["Intent"] | null;
            /**
             * Keyids
             * @description Used only with `intent`
             */
            keyIds?: (string | null)[];
            /** @description The saved value each field of `changes` was changed from. When the core has neither that nor the new value, nothing is written: 409 `IntentConflictError` */
            was?: components["schemas"]["GapIntentFields"] | null;
        };
        /** GapMaskView */
        GapMaskView: {
            /**
             * Path
             * @description Project-relative path of the stored single-channel mask; pass it as `input.mask`
             */
            path: string;
        };
        /** GapPairNoteRequest */
        GapPairNoteRequest: {
            /** Note */
            note: ("boils" | "drifts" | "ok") | null;
            /** Projectfolder */
            projectFolder: string;
        };
        /**
         * GapPromptRequest
         * @description The prompt fields to write; one left out keeps its saved value.
         */
        GapPromptRequest: {
            /**
             * By
             * @description Who wrote the given texts; null is the user. The project keeps it only for `text`, `promptWrites` for both
             */
            by?: string | null;
            /**
             * Negative
             * @description The negative prompt
             */
            negative?: string | null;
            /** Text */
            text?: string | null;
            /**
             * Writeid
             * @description A name the client makes up for this write; `promptWrites` returns it
             */
            writeId?: string | null;
        };
        /**
         * GapRoute
         * @description Which engine ran for a gap of which class: the gap's class when the job was submitted,
         *     the plugin the Fill workspace suggested for that class, and whether the author followed it.
         */
        GapRoute: {
            /** Chosen */
            chosen: string;
            /** Followed */
            followed: boolean | null;
            /** Gap */
            gap: [
                string,
                string
            ];
            gapClass: components["schemas"]["RecordGapClass"] | null;
            /** Suggested */
            suggested: string | null;
        };
        /** GapRunRequest */
        GapRunRequest: {
            /** Runid */
            runId: string;
        };
        /** GapTransitionRequest */
        GapTransitionRequest: {
            /**
             * Transition
             * @description A plain transition that fills this gap on the timeline instead of generated frames; null plays the chosen frames again
             */
            transition: ("cut" | "fade" | "zoom") | null;
        };
        /** GapUpscaledRequest */
        GapUpscaledRequest: {
            /**
             * Path
             * @description A clip output of an upscale run of this gap made from its clip, or null to drop the copy
             */
            path: string | null;
        };
        /**
         * Health
         * @description The core's health: version, readiness and the open project opening (`none` without one).
         */
        Health: {
            /** Apiversion */
            apiVersion: string;
            /**
             * Opening
             * @description The open project's opening, or `none` (docs/design/project-opening.md): a snapshot for the project warning; `GET /project` is the authoritative read
             */
            opening: string;
            /** Projectopen */
            projectOpen: boolean;
            /**
             * Status
             * @default ok
             */
            status: string;
            /** Version */
            version: string;
        };
        /**
         * HealthStatus
         * @enum {string}
         */
        HealthStatus: "ok" | "unavailable" | "error";
        /** IdsRequest */
        IdsRequest: {
            /** Ids */
            ids: string[];
        };
        /**
         * ImportRequest
         * @description Exactly one of `files`, `folder`, `zip`.
         */
        ImportRequest: {
            /** Files */
            files?: string[] | null;
            /** Folder */
            folder?: string | null;
            /** Index */
            index?: number | null;
            /** Zip */
            zip?: string | null;
        };
        /**
         * ImportResult
         * @description An import's answer: the readable images are imported, the rest are listed in `skipped`.
         */
        ImportResult: {
            /** Cuts */
            cuts: components["schemas"]["Cut"][];
            project: components["schemas"]["ProjectView"];
            /**
             * Replacedblank
             * @description The import replaced the new project's untouched blank cut
             * @default false
             */
            replacedBlank: boolean;
            /**
             * Skipped
             * @description Files left out, in the order they were found; the import still worked
             */
            skipped: components["schemas"]["SkippedFile"][];
        };
        /**
         * Intent
         * @description What the author wants from a key or a gap, in their own words.
         *
         *     Self-contained and free of file paths, so it can be stored in a project file, sent over the wire
         *     and hashed into the cache key as plain JSON. A sketch is a file and therefore travels beside it, as
         *     the `sketch` field of the role input.
         */
        Intent: {
            /**
             * Avoid
             * @description Things that must not appear
             * @default []
             */
            avoid?: string[];
            /**
             * Camera
             * @description Camera work, e.g. 'slow zoom in'
             * @default
             */
            camera?: string;
            /**
             * Description
             * @description Free-text description of the scene
             * @default
             */
            description?: string;
            /**
             * Keep
             * @description Things that must stay as they are
             * @default []
             */
            keep?: string[];
            /**
             * Steps
             * @description Timed beats, in the order they happen
             * @default []
             */
            steps?: components["schemas"]["IntentStep"][];
        };
        /**
         * IntentStep
         * @description One beat of what happens between two keys.
         */
        IntentStep: {
            /**
             * At
             * @description Position inside the gap: 0 = key A, 1 = key B
             */
            at: number;
            /**
             * Text
             * @description What happens at that position
             */
            text: string;
        };
        /** JobRequest */
        JobRequest: {
            /**
             * Gap
             * @description Optional (after, before) cut pair; when set, succeeded generate/motion runs attach to that gap, their run records carry the gap's class and engine choice (`route`), and a prompt run's `gap_class` becomes the gap's class unless the author set one
             */
            gap?: [
                string,
                string
            ] | null;
            /**
             * Input
             * @description Role input fields, named as in the contract (cut_a, ...); paths relative to the project
             */
            input: {
                [key: string]: components["schemas"]["JsonValue"];
            };
            /** Pluginid */
            pluginId: string;
            /**
             * Previewsettings
             * @description Stage `preview` only: settings for the preview, over the plugin's own preview values
             */
            previewSettings?: {
                [key: string]: components["schemas"]["JsonValue"];
            };
            /**
             * Seed
             * @description Omit for a random seed (a new result); the seed used is always recorded
             */
            seed?: number | null;
            /** Settings */
            settings?: {
                [key: string]: components["schemas"]["JsonValue"];
            };
            /**
             * Stage
             * @description `preview`: run with the plugin's preview settings (and `preview_settings`) instead of `settings`; it is not attached to the gap until kept, and `POST /jobs/{id}/finalize` runs the final with the same seed
             * @default final
             * @enum {string}
             */
            stage?: "preview" | "final";
            /**
             * Suggestedplugin
             * @description With `gap`: the plugin the UI suggested for the gap's class, recorded in the run record
             */
            suggestedPlugin?: string | null;
            /**
             * Tag
             * @description Free text for the UI, e.g. the gap the job belongs to
             * @default
             */
            tag?: string;
            /**
             * Usecache
             * @description Reuse an earlier identical run's result instead of running again
             * @default true
             */
            useCache?: boolean;
        };
        /**
         * JobsClearedView
         * @description The job list after "Clear finished", and what stayed in it.
         */
        JobsClearedView: {
            /** Jobs */
            jobs: components["schemas"]["JobView"][];
            /**
             * Keptunsaved
             * @description Finished jobs that stay listed because their results are not saved
             */
            keptUnsaved: number;
            /**
             * Paused
             * @description Queued jobs do not start while the queue is paused
             */
            paused: boolean;
        };
        /**
         * JobState
         * @enum {string}
         */
        JobState: "queued" | "running" | "succeeded" | "failed" | "cancelled";
        /** JobsView */
        JobsView: {
            /** Jobs */
            jobs: components["schemas"]["JobView"][];
            /**
             * Paused
             * @description Queued jobs do not start while the queue is paused
             */
            paused: boolean;
        };
        /**
         * JobView
         * @description One job as the API shows it.
         *
         *     Its state, progress, outputs, whether its results were saved, and the opening it was submitted in.
         */
        JobView: {
            /**
             * Cachedfrom
             * @description Id of the earlier run whose result was reused
             */
            cachedFrom: string | null;
            /** Cancelrequested */
            cancelRequested: boolean;
            /** Createdat */
            createdAt: string;
            /**
             * Cutid
             * @description The cut a preprocessing job runs on; null for other jobs
             */
            cutId: string | null;
            /** Data */
            data: {
                [key: string]: components["schemas"]["JsonValue"];
            };
            /** Elapsedsec */
            elapsedSec: number | null;
            /** Error */
            error: string | null;
            /** Finishedat */
            finishedAt: string | null;
            /**
             * Follows
             * @description Id of the preview job this final run finalizes
             */
            follows: string | null;
            /** Id */
            id: string;
            /**
             * Jobscope
             * @description The `jobScope` of the project opening this job was submitted in; null: submitted outside any, listed in every project
             */
            jobScope: string | null;
            /** Message */
            message: string;
            /** Model */
            model: string | null;
            /**
             * Opening
             * @description The project opening this job was submitted in (the same value as `jobScope`); only a job of the open opening may update its live project
             */
            opening: string | null;
            /**
             * Outputdir
             * @description Project-relative folder of this job's outputs
             */
            outputDir: string;
            /**
             * Outputs
             * @description Project-relative output files (only when succeeded)
             */
            outputs: string[];
            /** Pluginid */
            pluginId: string;
            /** Pluginversion */
            pluginVersion: string;
            /** Progress */
            progress: number;
            /** Resource */
            resource: string;
            /**
             * Retryof
             * @description Id of the failed or cancelled job this one retries
             */
            retryOf: string | null;
            role: components["schemas"]["Role"];
            /**
             * Saveerror
             * @description Set when the job finished but its run record or gap attachment could not be saved (a full disk): its outputs are kept, and `POST /jobs/{id}/save` saves them again. Null when saving succeeded
             */
            saveError: string | null;
            /** Seed */
            seed: number;
            /**
             * Settingsdiff
             * @description Settings that differ between a preview and its final: {name: {"preview": v, "final": v}}
             */
            settingsDiff: {
                [key: string]: components["schemas"]["JsonValue"];
            };
            /**
             * Stage
             * @description `preview` runs are not gap candidates unless kept
             * @enum {string}
             */
            stage: "preview" | "final";
            /** Startedat */
            startedAt: string | null;
            state: components["schemas"]["JobState"];
            /** Tag */
            tag: string;
        };
        JsonValue: unknown;
        /**
         * KeptUntitledList
         * @description The untitled projects the user can still go back to.
         */
        KeptUntitledList: {
            /**
             * Projects
             * @description Last changed first
             */
            projects: components["schemas"]["KeptUntitledView"][];
        };
        /**
         * KeptUntitledView
         * @description An untitled project with unsaved work that is not open.
         */
        KeptUntitledView: {
            /** Cuts */
            cuts: number;
            /**
             * Folder
             * @description What `POST /project/open` takes; not meant to be shown
             */
            folder: string;
            /**
             * Modified
             * @description When it last changed, in seconds since the epoch
             */
            modified: number;
        };
        /**
         * Key
         * @description A cut or accepted run output located in its parent gap.
         */
        Key: {
            /**
             * Depth
             * @default 0
             */
            depth: number;
            /** Id */
            id: string;
            /**
             * Kind
             * @default output
             * @enum {string}
             */
            kind: "cut" | "output";
            /** Parentgapid */
            parentGapId: string | null;
            /** Runid */
            runId: string | null;
            /** Source */
            source: string;
            /**
             * Timeframes
             * @default 0
             */
            timeFrames: number;
        };
        /** KeyTimeRequest */
        KeyTimeRequest: {
            /**
             * Timeframes
             * @description Offset of the key inside its parent gap, in frames
             */
            timeFrames: number;
        };
        /**
         * Source
         * @enum {string}
         */
        komadirector__connections__Source: "env" | "stored" | "none";
        /**
         * Source
         * @enum {string}
         */
        komadirector__plugins__registry__Source: "builtin" | "entry_point" | "folder" | "project";
        /**
         * ModelLicence
         * @description A plugin author's declaration for a model or service used by the plugin.
         */
        ModelLicence: {
            /** Attributionrequired */
            attributionRequired?: boolean | null;
            /** Name */
            name?: string | null;
            /** Noncommercial */
            nonCommercial?: boolean | null;
            /** Noserviceuse */
            noServiceUse?: boolean | null;
            /** Notes */
            notes?: string | null;
            /**
             * Status
             * @default declared
             * @enum {string}
             */
            status?: "declared" | "none" | "unknown";
            /** Url */
            url?: string | null;
        };
        /** ModeReceiptView */
        ModeReceiptView: {
            /**
             * Mode
             * @description The mode chosen (null: cleared, which is manual)
             */
            mode: ("manual" | "accept_edits" | "plan" | "auto") | null;
            /**
             * Revision
             * @description The `modeRevision` this choice made, read where it was taken (null: accepted without change, such as a downgrade from a project session that is no longer open)
             */
            revision: number | null;
        };
        /**
         * MotionLimitsView
         * @description What a motion plugin can make (`MotionLimits`).
         */
        MotionLimitsView: {
            /**
             * Fps
             * @description Frame rate the model is made for, or null for any
             */
            fps: number | null;
            /** Maxframes */
            maxFrames: number | null;
            /** Minframes */
            minFrames: number;
            /**
             * Sizes
             * @description Native output sizes; empty: the size follows the input
             */
            sizes: components["schemas"]["MotionSizeView"][];
        };
        /** MotionSizeView */
        MotionSizeView: {
            /** Height */
            height: number;
            /** Width */
            width: number;
        };
        /** MoveRequest */
        MoveRequest: {
            /** Ids */
            ids: string[];
            /** Index */
            index: number;
        };
        /** OrderRequest */
        OrderRequest: {
            /** Order */
            order: string[];
        };
        /**
         * Page
         * @description A source page imported for segmentation and split editing (FR-3).
         */
        Page: {
            /** Height */
            height: number;
            /** Id */
            id: string;
            /** Name */
            name: string | null;
            /** Plugin */
            plugin: string | null;
            /** Runid */
            runId: string | null;
            /** Splits */
            splits: components["schemas"]["PageSplit"][];
            /** Src */
            src: string;
            /** Width */
            width: number;
        };
        /** PageImportRequest */
        PageImportRequest: {
            /** Path */
            path: string;
        };
        /** PageResult */
        PageResult: {
            page: components["schemas"]["Page"];
            project: components["schemas"]["ProjectView"];
        };
        /**
         * PageSplit
         * @description One cut polygon on a segmented source page, in upright page pixel coordinates (FR-3).
         */
        PageSplit: {
            /** Cutid */
            cutId: string | null;
            /** Polygon */
            polygon: number[][];
        };
        /**
         * PageSplitRef
         * @description One saved split of a page as sent in `PageSplitsRequest.was`.
         */
        PageSplitRef: {
            /** Cutid */
            cutId?: string | null;
            /** Polygon */
            polygon: number[][];
        };
        /** PageSplitsFromRunRequest */
        PageSplitsFromRunRequest: {
            /**
             * Apply
             * @default true
             */
            apply?: boolean;
            /** Runid */
            runId: string;
        };
        /**
         * PageSplitsRequest
         * @description Edited split polygons to apply to a page, optionally naming what they were made from.
         */
        PageSplitsRequest: {
            /** Cutids */
            cutIds?: (string | null)[] | null;
            /**
             * Cutswas
             * @description The project's cuts, in their order, that this Apply was made from. When it would remove a cut whose preprocessing steps are others now, or remove cuts or change their order while that order is another one now, the core answers 409 `SplitsCutsConflictError` without writing
             */
            cutsWas?: components["schemas"]["CutRef"][] | null;
            /** Insertindex */
            insertIndex?: number | null;
            /** Plugin */
            plugin?: string | null;
            /** Polygons */
            polygons: number[][][];
            /** Runid */
            runId?: string | null;
            /**
             * Was
             * @description The page's saved splits this Apply was made from. When the page's saved splits differ from `was`, the core checks whether the page already holds the requested applied splits (a repeated Apply) and otherwise answers 409 `SplitsConflictError` without writing
             */
            was?: components["schemas"]["PageSplitRef"][] | null;
            /**
             * Workwas
             * @description The `cutWork` of the project this Apply was made from. When the work that would go away with a removed cut is another one now, the core answers 409 `SplitsCutsConflictError` without writing; work on cuts that stay does not matter
             */
            workWas?: {
                [key: string]: string;
            } | null;
        };
        /** PageSplitsResult */
        PageSplitsResult: {
            /** Cuts */
            cuts: components["schemas"]["Cut"][];
            page: components["schemas"]["Page"];
            project: components["schemas"]["ProjectView"];
        };
        /** PluginHealthView */
        PluginHealthView: {
            /** Message */
            message: string;
            status: components["schemas"]["HealthStatus"];
        };
        /** PluginProblemView */
        PluginProblemView: {
            /** Error */
            error: string;
            /** Origin */
            origin: string;
            source: components["schemas"]["komadirector__plugins__registry__Source"];
        };
        /** PluginsView */
        PluginsView: {
            /** Contractversion */
            contractVersion: string;
            /** Knowncapabilities */
            knownCapabilities: string[];
            /** Plugins */
            plugins: components["schemas"]["PluginView"][];
            /**
             * Problems
             * @description Plugins that failed to load, for the user to see
             */
            problems: components["schemas"]["PluginProblemView"][];
        };
        /**
         * PluginView
         * @description A loaded plugin as the UI sees it: identity, role, capabilities and workflow-write state.
         */
        PluginView: {
            /**
             * Capabilities
             * @description Sorted; the UI acts on knownCapabilities and ignores the rest
             */
            capabilities: string[];
            /**
             * Credentials
             * @description For process plugins: names (never values) of the credentials its manifest lists in `secretEnv` and its process therefore receives; a name that is no known variable is left out
             */
            credentials: string[];
            /**
             * Defaultsettings
             * @description Settings with all defaults, or null when some setting has no default
             */
            defaultSettings: {
                [key: string]: components["schemas"]["JsonValue"];
            } | null;
            /** Id */
            id: string;
            /**
             * Loaded
             * @description For process plugins: whether its process is running
             */
            loaded: boolean | null;
            /** @description The plugin's default model or service licence */
            modelLicence: components["schemas"]["ModelLicence"];
            /** @description Motion plugins: native sizes, frame range and frame rate, if declared */
            motionLimits: components["schemas"]["MotionLimitsView"] | null;
            /** Origin */
            origin: string;
            /**
             * Overridesbase
             * @description True when a project-local workflow pack overrides a base plugin with the same id
             * @default false
             */
            overridesBase: boolean;
            /**
             * Projecttrusted
             * @description For project-local workflow packs: whether this pack's hashes are confirmed on this machine; null for non-project plugins
             */
            projectTrusted: boolean | null;
            /** Resource */
            resource: string;
            role: components["schemas"]["Role"];
            /**
             * Runner
             * @description in_process | process | remote
             */
            runner: string;
            /**
             * Settingsschema
             * @description JSON Schema of the settings; komadirector hints are under the `x-komadirector` key
             */
            settingsSchema: {
                [key: string]: components["schemas"]["JsonValue"];
            };
            source: components["schemas"]["komadirector__plugins__registry__Source"];
            /**
             * Unavailablereason
             * @description Why the plugin cannot run right now, else null: a process or remote plugin that cannot be reached, or an in-process plugin whose cached health check failed (a missing key, a stopped server)
             */
            unavailableReason: string | null;
            /** Version */
            version: string;
            /**
             * Workfloweditable
             * @description True when this plugin supports inspecting and editing its workflow graph
             * @default false
             */
            workflowEditable: boolean;
            /**
             * Workflowwritable
             * @description True when the core may edit this plugin's workflow: its writes compare the expected base atomically (conditional writes). A workflow-editable plugin without it can be read and run
             * @default false
             */
            workflowWritable: boolean;
            /**
             * Workflowwritefenced
             * @description True while edits of this pack wait: an earlier write's outcome is unknown, or the pack did not reload after a committed write. Reads and jobs still work; editing resumes once the core confirms the outcome with the pack's store, or (for a project-folder pack) once the workflow file is repaired and the project is opened again
             * @default false
             */
            workflowWriteFenced: boolean;
        };
        /** PreprocessRunRequest */
        PreprocessRunRequest: {
            /**
             * Usecache
             * @default true
             */
            useCache?: boolean;
        };
        /** PreprocessRunResult */
        PreprocessRunResult: {
            /** Jobs */
            jobs: components["schemas"]["JobView"][];
            project: components["schemas"]["ProjectView"];
        };
        /**
         * PreprocessStep
         * @description One preprocessing step in a cut's pipeline (FR-11).
         */
        PreprocessStep: {
            /**
             * Enabled
             * @default true
             */
            enabled: boolean;
            /** Id */
            id: string;
            /** Output */
            output: string | null;
            /** Pluginid */
            pluginId: string;
            /** Runid */
            runId: string | null;
            /** Settings */
            settings: {
                [key: string]: unknown;
            };
        };
        /**
         * PreprocessStepInput
         * @description One preprocessing step in a cut's pipeline (FR-11).
         */
        PreprocessStepInput: {
            /**
             * Enabled
             * @default true
             */
            enabled?: boolean;
            /** Id */
            id?: string | null;
            /** Pluginid */
            pluginId: string;
            /** Settings */
            settings?: {
                [key: string]: unknown;
            };
            /**
             * Settingssaved
             * @description The user saved this step's settings in the app. The names of environment variables in them may then be used on this machine; without it a run uses only the plugin's defaults and names saved before. Never set it for a change the user made elsewhere, such as a move of the step.
             * @default false
             */
            settingsSaved?: boolean;
        };
        /** PreprocessStepsRequest */
        PreprocessStepsRequest: {
            /** Steps */
            steps?: components["schemas"]["PreprocessStepInput"][];
        };
        /** Project */
        Project: {
            /** Cuts */
            cuts: components["schemas"]["Cut"][];
            /** Gaps */
            gaps: components["schemas"]["Gap"][];
            /** Keys */
            keys: components["schemas"]["Key"][];
            /** Pages */
            pages: components["schemas"]["Page"][];
            settings: components["schemas"]["ProjectSettings"];
            /** Timeline */
            timeline: components["schemas"]["TimelineItem"][];
            /** Version */
            version: number;
        };
        /** ProjectPluginTrustView */
        ProjectPluginTrustView: {
            /** Isproject */
            isProject: boolean;
            /** Mappinghash */
            mappingHash: string;
            /** Overridesbase */
            overridesBase: boolean;
            /** Pluginid */
            pluginId: string;
            safety: components["schemas"]["WorkflowSafetyReport"];
            /** Trusted */
            trusted: boolean;
            /** Workflowhash */
            workflowHash: string;
        };
        /** ProjectSettings */
        ProjectSettings: {
            /**
             * Fps
             * @default 30
             */
            fps: number;
            /**
             * Height
             * @default 1920
             */
            height: number;
            /**
             * Width
             * @default 1080
             */
            width: number;
        };
        /**
         * ProjectView
         * @description The open project as the API returns it, with its opening and revision.
         */
        ProjectView: {
            /**
             * Activegaps
             * @description (after, before) pairs of active gaps, in cut order
             */
            activeGaps: [
                string,
                string
            ][];
            /**
             * Cutsoftlimit
             * @description Cuts per project above which the UI warns after an import: a soft limit, adding cuts is never refused
             */
            cutSoftLimit: number;
            /**
             * Cutwork
             * @description By cut id, a marker of the saved work that would go away with the cut: the gaps beside it with all that is in them, their keys, and edited timeline items. It changes with that work; a cut without any is left out. Send it as `workWas` when splits are applied
             */
            cutWork: {
                [key: string]: string;
            };
            /** Folder */
            folder: string;
            /**
             * Hascontent
             * @description The project holds work of the user's: any cut but an untouched blank one, an imported page even before it is split, a key, an edited timeline item, changed settings, or a non-empty assistant conversation. Closing an untitled project with content asks first; switching away keeps it
             */
            hasContent: boolean;
            /**
             * Jobscope
             * @description The same value as `opening`, under its name for the job list. `GET /jobs` lists only jobs whose `jobScope` matches; a client drops job events of another opening
             */
            jobScope: string;
            /**
             * Opening
             * @description Names this opening of the project (docs/design/project-opening.md): the core mints a new one on every New, Create, Open (also of the same folder) and launch; Save as keeps it. Send it as the X-Project-Opening header with a change so that one delayed past a project switch or reopen is refused (409 ProjectChangedError) instead of changing the project open by then
             */
            opening: string;
            project: components["schemas"]["Project"];
            /**
             * Promptwrites
             * @description The last write of each prompt field written in this opening, for the gaps the project has: a client that lost the answer to its write finds its `writeId` here. In memory only; Save as keeps it
             */
            promptWrites: components["schemas"]["PromptWriteView"][];
            /** @description The last undone step, until a new one is made; null: none */
            redo: components["schemas"]["CutStepView"] | null;
            /**
             * Revision
             * @description Saves of the project in this opening, counting on across Save as. Send it as the X-Project-Revision header to refuse an edit when the project was saved since (409 ProjectChangedError)
             */
            revision: number;
            /**
             * Session
             * @description The same value as `opening`, under its older name; `X-Project-Session` is accepted as an alias of `X-Project-Opening`
             */
            session: string;
            /**
             * Timelineoutofdate
             * @description A build would change the timeline's items or their order, a transition, or the place of a key. Nothing else is compared: a cut image of another shape is not noticed. Also true when a project with cuts has no timeline yet. It follows from the project as it is, so taking a change back ends it. Author edits never make it out of date
             */
            timelineOutOfDate: boolean;
            /** @description The last removal or change of the order of the cuts that is not undone; null: none. In memory only: Save as keeps the steps; Close, another Open and a restart end them */
            undo: components["schemas"]["CutStepView"] | null;
            /**
             * Untitled
             * @description An untitled project in the app data folder: not in Recent, closing discards it, Save as gives it a place
             */
            untitled: boolean;
        };
        /**
         * Prompt
         * @description The texts a gap is generated from, written by the user or drafted by a prompt plugin.
         */
        Prompt: {
            /** By */
            by: string | null;
            /**
             * Negative
             * @default
             */
            negative: string;
            /**
             * Text
             * @default
             */
            text: string;
        };
        /**
         * PromptWriteView
         * @description The last write of one prompt field of a gap in this opening.
         */
        PromptWriteView: {
            /** After */
            after: string;
            /** Before */
            before: string;
            /**
             * By
             * @description Who wrote it, as the request said: a plugin, or null for the user or when not known
             */
            by: string | null;
            /**
             * Field
             * @enum {string}
             */
            field: "text" | "negative";
            /**
             * Revision
             * @description The project revision this write made
             */
            revision: number;
            /**
             * Writeid
             * @description The `writeId` of the request that wrote it; null: it gave none
             */
            writeId: string | null;
        };
        /** QueueView */
        QueueView: {
            /**
             * Paused
             * @description Queued jobs do not start while the queue is paused
             */
            paused: boolean;
        };
        /** RecentProjectView */
        RecentProjectView: {
            /**
             * Exists
             * @description Whether the folder still holds a project.json
             */
            exists: boolean;
            /** Folder */
            folder: string;
            /** Openedat */
            openedAt: string;
        };
        /**
         * RecordGapClass
         * @description A gap's class as a run record keeps it. Looser than the project model on purpose: a record
         *     written by a newer core (a new class, a new field) still reads.
         */
        RecordGapClass: {
            /** By */
            by: string | null;
            /** Runid */
            runId: string | null;
            /** Value */
            value: string;
        };
        /**
         * Role
         * @enum {string}
         */
        Role: "segment" | "preprocess" | "prompt" | "generate" | "motion" | "evaluate" | "render" | "upscale";
        /**
         * Run
         * @description One generation run (FR-19). The plugin is referenced as "<id>@<version>".
         */
        Run: {
            /** Elapsedsec */
            elapsedSec: number | null;
            /** Outputs */
            outputs: string[];
            /** Plugin */
            plugin: string;
            /** Seed */
            seed: number | null;
            /** Settings */
            settings: {
                [key: string]: unknown;
            };
        };
        /** RunRecord */
        RunRecord: {
            /** Cachedfrom */
            cachedFrom: string | null;
            /** Cachekey */
            cacheKey: string;
            /** Contractversion */
            contractVersion: string;
            /** Coreversion */
            coreVersion: string;
            /**
             * Createdat
             * Format: date-time
             */
            createdAt: string;
            /** Data */
            data: {
                [key: string]: components["schemas"]["JsonValue"];
            };
            /** Elapsedsec */
            elapsedSec: number | null;
            /** Error */
            error: string | null;
            /** Finishedat */
            finishedAt: string | null;
            /** Follows */
            follows: string | null;
            /** Id */
            id: string;
            /** Input */
            input: {
                [key: string]: components["schemas"]["JsonValue"];
            };
            /** Inputhashes */
            inputHashes: {
                [key: string]: string;
            };
            /** Model */
            model: string | null;
            modelLicence: components["schemas"]["ModelLicence"] | null;
            /** Outputs */
            outputs: string[];
            /** Pluginid */
            pluginId: string;
            /** Pluginversion */
            pluginVersion: string;
            role: components["schemas"]["Role"];
            route: components["schemas"]["GapRoute"] | null;
            /** Seed */
            seed: number;
            /** Settings */
            settings: {
                [key: string]: components["schemas"]["JsonValue"];
            };
            /**
             * Settingsdiff
             * @default {}
             */
            settingsDiff: {
                [key: string]: components["schemas"]["JsonValue"];
            };
            /**
             * Stage
             * @default final
             * @enum {string}
             */
            stage: "preview" | "final";
            /** Startedat */
            startedAt: string | null;
            state: components["schemas"]["JobState"];
            /** Tag */
            tag: string;
            /**
             * Version
             * @default 1
             */
            version: number;
        };
        /** RunsView */
        RunsView: {
            /** Runs */
            runs: components["schemas"]["RunRecord"][];
        };
        /**
         * SaveAsRequest
         * @description Where the open untitled project is saved, and the jobs that may be cancelled for it.
         */
        SaveAsRequest: {
            /**
             * Canceljobs
             * @description Ids of the jobs the user confirmed cancelling. They are cancelled and waited for before the save; one that ended meanwhile is ignored. An unfinished job that is not named answers 409 `JobsNotConfirmedError` and nothing is cancelled. Without ids any unfinished job refuses the save (409)
             */
            cancelJobs?: string[];
            /**
             * Folder
             * @description The open untitled project's folder (a guard against saving another project)
             */
            folder: string;
            /**
             * Target
             * @description Absolute path of the new project folder: empty or not existing
             */
            target: string;
        };
        /**
         * SaveAsView
         * @description The project Save as opened, with any problem met after it was saved.
         */
        SaveAsView: {
            /**
             * Activegaps
             * @description (after, before) pairs of active gaps, in cut order
             */
            activeGaps: [
                string,
                string
            ][];
            /**
             * Cutsoftlimit
             * @description Cuts per project above which the UI warns after an import: a soft limit, adding cuts is never refused
             */
            cutSoftLimit: number;
            /**
             * Cutwork
             * @description By cut id, a marker of the saved work that would go away with the cut: the gaps beside it with all that is in them, their keys, and edited timeline items. It changes with that work; a cut without any is left out. Send it as `workWas` when splits are applied
             */
            cutWork: {
                [key: string]: string;
            };
            /** Folder */
            folder: string;
            /**
             * Hascontent
             * @description The project holds work of the user's: any cut but an untouched blank one, an imported page even before it is split, a key, an edited timeline item, changed settings, or a non-empty assistant conversation. Closing an untitled project with content asks first; switching away keeps it
             */
            hasContent: boolean;
            /**
             * Jobscope
             * @description The same value as `opening`, under its name for the job list. `GET /jobs` lists only jobs whose `jobScope` matches; a client drops job events of another opening
             */
            jobScope: string;
            /**
             * Opening
             * @description Names this opening of the project (docs/design/project-opening.md): the core mints a new one on every New, Create, Open (also of the same folder) and launch; Save as keeps it. Send it as the X-Project-Opening header with a change so that one delayed past a project switch or reopen is refused (409 ProjectChangedError) instead of changing the project open by then
             */
            opening: string;
            project: components["schemas"]["Project"];
            /**
             * Promptwrites
             * @description The last write of each prompt field written in this opening, for the gaps the project has: a client that lost the answer to its write finds its `writeId` here. In memory only; Save as keeps it
             */
            promptWrites: components["schemas"]["PromptWriteView"][];
            /** @description The last undone step, until a new one is made; null: none */
            redo: components["schemas"]["CutStepView"] | null;
            /**
             * Revision
             * @description Saves of the project in this opening, counting on across Save as. Send it as the X-Project-Revision header to refuse an edit when the project was saved since (409 ProjectChangedError)
             */
            revision: number;
            /**
             * Session
             * @description The same value as `opening`, under its older name; `X-Project-Session` is accepted as an alias of `X-Project-Opening`
             */
            session: string;
            /**
             * Timelineoutofdate
             * @description A build would change the timeline's items or their order, a transition, or the place of a key. Nothing else is compared: a cut image of another shape is not noticed. Also true when a project with cuts has no timeline yet. It follows from the project as it is, so taking a change back ends it. Author edits never make it out of date
             */
            timelineOutOfDate: boolean;
            /** @description The last removal or change of the order of the cuts that is not undone; null: none. In memory only: Save as keeps the steps; Close, another Open and a restart end them */
            undo: components["schemas"]["CutStepView"] | null;
            /**
             * Unsavedresults
             * @description How many of the jobs named in `cancelJobs` ended with results that could not be saved (`saveError`). They are only in the running app, so do not close it: `POST /jobs/{id}/save` tries again
             * @default 0
             */
            unsavedResults: number;
            /**
             * Untitled
             * @description An untitled project in the app data folder: not in Recent, closing discards it, Save as gives it a place
             */
            untitled: boolean;
            /**
             * Warning
             * @description Set when the project was saved but a post-commit step failed (for example, marking the original untitled folder as saved); names each one. The save itself succeeded.
             */
            warning: string | null;
        };
        /** SavedTimelineExport */
        SavedTimelineExport: {
            /** Destination */
            destination: string;
        };
        /** SaveTimelineExportRequest */
        SaveTimelineExportRequest: {
            /**
             * Destination
             * @description The confirmed absolute file path, including the rendered video's extension
             */
            destination: string;
            /**
             * Folder
             * @description The open project's folder
             */
            folder: string;
        };
        /** SecretStatusView */
        SecretStatusView: {
            /**
             * Set
             * @description Whether plugins get a value; the value itself is never returned
             */
            set: boolean;
            /** @description `env`: a real environment variable (locked); `stored`: handed over by the shell */
            source: components["schemas"]["komadirector__connections__Source"];
        };
        /**
         * SettingChange
         * @description One parameter that differs between two runs: its value before and after (null when absent).
         */
        SettingChange: {
            after: components["schemas"]["JsonValue"];
            before: components["schemas"]["JsonValue"];
        };
        /** SettingsCheck */
        SettingsCheck: {
            /** Issues */
            issues: components["schemas"]["SettingsIssue"][];
            /** Ok */
            ok: boolean;
            /**
             * Settings
             * @description Normalised settings when ok
             */
            settings: {
                [key: string]: components["schemas"]["JsonValue"];
            } | null;
        };
        /** SettingsIssue */
        SettingsIssue: {
            /** Loc */
            loc: (string | number)[];
            /** Message */
            message: string;
            /** Type */
            type: string;
        };
        /** SettingsView */
        SettingsView: {
            /** @description Only in the answer to a write of `assistant.mode`: what this write did. `assistantModeRevision` and `values` are read later and may already show a newer choice made by someone else; continue a queued choice only from this receipt */
            assistantModeReceipt: components["schemas"]["ModeReceiptView"] | null;
            /**
             * Assistantmoderevision
             * @description The assistant's `modeRevision` when these settings were read: choosing auto or accept_edits as `assistant.mode` sends it as X-Assistant-Mode-Revision
             * @default 0
             */
            assistantModeRevision: number;
            /** @description The effective diagnostic logging mode, which an environment variable can override */
            diagnosticLogging: components["schemas"]["DiagnosticLoggingView"];
            /** Recentprojects */
            recentProjects: components["schemas"]["RecentProjectView"][];
            /** Values */
            values: {
                [key: string]: components["schemas"]["JsonValue"];
            };
        };
        /**
         * SkippedFile
         * @description A file an import left out.
         */
        SkippedFile: {
            /**
             * Name
             * @description The file's name, or its path inside a zip
             */
            name: string;
            /**
             * Reason
             * @description Why it was left out, for the user: 'not an image', 'unsupported image format', ...
             */
            reason: string;
        };
        /**
         * StoryboardImportRequest
         * @description Import a pipeline `storyboard.json` (file or folder) and its in-between plan (FR-5).
         */
        StoryboardImportRequest: {
            /** Imagesroot */
            imagesRoot?: string | null;
            /** Plan */
            plan?: string | null;
            /** Storyboard */
            storyboard: string;
            /**
             * Withplan
             * @default true
             */
            withPlan?: boolean;
        };
        /** StoryboardImportResult */
        StoryboardImportResult: {
            /** Cuts */
            cuts: components["schemas"]["Cut"][];
            /** Imagesroot */
            imagesRoot: string | null;
            /** Jobid */
            jobId: string;
            /** Notes */
            notes: string[];
            /** Panelcuts */
            panelCuts: {
                [key: string]: string;
            };
            /** Plan */
            plan: string | null;
            project: components["schemas"]["ProjectView"];
            /** Prompts */
            prompts: number;
            /** Settingsapplied */
            settingsApplied: boolean;
            /** Storyboard */
            storyboard: string;
        };
        /** ThreadSummary */
        ThreadSummary: {
            /**
             * Agent
             * @description The agent's name and version, when it gave them
             */
            agent?: string | null;
            /**
             * Created
             * @description Seconds since the epoch
             */
            created: number;
            /** Id */
            id: string;
            /**
             * Messages
             * @description Messages the user sent
             * @default 0
             */
            messages?: number;
            /** Title */
            title: string;
            /**
             * Updated
             * @description Seconds since the epoch
             */
            updated: number;
        };
        /**
         * TimelineBuildView
         * @description The project after a build of its timeline, with the author edits that the build could not keep.
         */
        TimelineBuildView: {
            /**
             * Activegaps
             * @description (after, before) pairs of active gaps, in cut order
             */
            activeGaps: [
                string,
                string
            ][];
            /**
             * Cutsoftlimit
             * @description Cuts per project above which the UI warns after an import: a soft limit, adding cuts is never refused
             */
            cutSoftLimit: number;
            /**
             * Cutwork
             * @description By cut id, a marker of the saved work that would go away with the cut: the gaps beside it with all that is in them, their keys, and edited timeline items. It changes with that work; a cut without any is left out. Send it as `workWas` when splits are applied
             */
            cutWork: {
                [key: string]: string;
            };
            /**
             * Droppededits
             * @description Author edits (FR-14) that the rebuild could not keep, by item: the item is no longer shown, or the keys of its gap give it another duration
             */
            droppedEdits: components["schemas"]["DroppedTimelineEdit"][];
            /** Folder */
            folder: string;
            /**
             * Hascontent
             * @description The project holds work of the user's: any cut but an untouched blank one, an imported page even before it is split, a key, an edited timeline item, changed settings, or a non-empty assistant conversation. Closing an untitled project with content asks first; switching away keeps it
             */
            hasContent: boolean;
            /**
             * Jobscope
             * @description The same value as `opening`, under its name for the job list. `GET /jobs` lists only jobs whose `jobScope` matches; a client drops job events of another opening
             */
            jobScope: string;
            /**
             * Opening
             * @description Names this opening of the project (docs/design/project-opening.md): the core mints a new one on every New, Create, Open (also of the same folder) and launch; Save as keeps it. Send it as the X-Project-Opening header with a change so that one delayed past a project switch or reopen is refused (409 ProjectChangedError) instead of changing the project open by then
             */
            opening: string;
            project: components["schemas"]["Project"];
            /**
             * Promptwrites
             * @description The last write of each prompt field written in this opening, for the gaps the project has: a client that lost the answer to its write finds its `writeId` here. In memory only; Save as keeps it
             */
            promptWrites: components["schemas"]["PromptWriteView"][];
            /** @description The last undone step, until a new one is made; null: none */
            redo: components["schemas"]["CutStepView"] | null;
            /**
             * Revision
             * @description Saves of the project in this opening, counting on across Save as. Send it as the X-Project-Revision header to refuse an edit when the project was saved since (409 ProjectChangedError)
             */
            revision: number;
            /**
             * Session
             * @description The same value as `opening`, under its older name; `X-Project-Session` is accepted as an alias of `X-Project-Opening`
             */
            session: string;
            /**
             * Timelineoutofdate
             * @description A build would change the timeline's items or their order, a transition, or the place of a key. Nothing else is compared: a cut image of another shape is not noticed. Also true when a project with cuts has no timeline yet. It follows from the project as it is, so taking a change back ends it. Author edits never make it out of date
             */
            timelineOutOfDate: boolean;
            /** @description The last removal or change of the order of the cuts that is not undone; null: none. In memory only: Save as keeps the steps; Close, another Open and a restart end them */
            undo: components["schemas"]["CutStepView"] | null;
            /**
             * Untitled
             * @description An untitled project in the app data folder: not in Recent, closing discards it, Save as gives it a place
             */
            untitled: boolean;
        };
        /** TimelineExportRequest */
        TimelineExportRequest: {
            /**
             * Destination
             * @description Absolute path to save the video to. The render still writes into its run folder; the finished file is then copied here, with the render's extension. If applying the extension changes the destination, an existing file at that path is preserved. The job's `data.destination` says where it was saved. Default: only the run folder
             */
            destination?: string | null;
            /**
             * Folder
             * @description The open project's folder (a guard against exporting another project)
             */
            folder: string;
            /**
             * Fps
             * @description Frames per second; default: the project's
             */
            fps?: number | null;
            /**
             * Height
             * @description Output height; default: the project's
             */
            height?: number | null;
            /**
             * Pluginid
             * @description A `render` plugin
             */
            pluginId: string;
            /** Settings */
            settings?: {
                [key: string]: components["schemas"]["JsonValue"];
            };
            /**
             * Tag
             * @description Free text for the job list
             * @default export
             */
            tag?: string;
            /**
             * Usecache
             * @description Reuse an identical earlier render instead of rendering again
             * @default true
             */
            useCache?: boolean;
            /**
             * Width
             * @description Output width; default: the project's
             */
            width?: number | null;
        };
        /** TimelineItem */
        TimelineItem: {
            /** Durationframes */
            durationFrames: number;
            /** Edited */
            edited: ("durationFrames" | "motion" | "focus" | "transition" | "fit" | "retime")[];
            /** Fit */
            fit: ("contain" | "cover") | null;
            /** Focus */
            focus: number[] | null;
            /**
             * Kind
             * @default image
             * @enum {string}
             */
            kind: "image" | "clip";
            /**
             * Motion
             * @default static
             */
            motion: string;
            /** Ref */
            ref: string;
            /** Retime */
            retime: ("stretch" | "hold") | null;
            /**
             * Timeframes
             * @default 0
             */
            timeFrames: number;
            /**
             * Transition
             * @default cut
             */
            transition: string;
        };
        /**
         * TimelineItemEditRequest
         * @description Change properties of one timeline item (FR-14). Unset fields stay as they are.
         */
        TimelineItemEditRequest: {
            /** Durationframes */
            durationFrames?: number | null;
            /**
             * Fit
             * @description Clip items: contain (letterbox) or cover (crop)
             */
            fit?: ("contain" | "cover") | null;
            /**
             * Focus
             * @description [x, y] fractions of the shown image the motion centres on; reset it to centre
             */
            focus?: number[] | null;
            /** Folder */
            folder: string;
            /**
             * Motion
             * @description Camera motion preset, e.g. static, zoom_in
             */
            motion?: string | null;
            /**
             * Ref
             * @description The item's ref; refused (409) if the item at that index is another one
             */
            ref: string;
            /**
             * Reset
             * @description Properties to restore to their automatic values
             */
            reset?: ("durationFrames" | "motion" | "focus" | "transition" | "fit" | "retime")[];
            /**
             * Retime
             * @description Clip items: stretch over the duration, or hold the last frame
             */
            retime?: ("stretch" | "hold") | null;
            /**
             * Transition
             * @description How the item starts: cut, fade, ...
             */
            transition?: string | null;
        };
        /** TimelineModelLicence */
        TimelineModelLicence: {
            licence: components["schemas"]["ModelLicence"];
            /** Model */
            model: string | null;
            /** Pluginid */
            pluginId: string;
        };
        /** TrustPluginRequest */
        TrustPluginRequest: {
            /** Mappinghash */
            mappingHash: string;
            /** Workflowhash */
            workflowHash: string;
        };
        /**
         * UndoImportRequest
         * @description Take back an import. Send the import's answer `revision` as the X-Project-Revision header, so
         *     that the core refuses (409) once the project has changed since.
         */
        UndoImportRequest: {
            /**
             * Ids
             * @description The cuts the import added
             */
            ids: string[];
            /**
             * Restoreblank
             * @description Bring the blank cut back: the import replaced it
             * @default false
             */
            restoreBlank?: boolean;
        };
        /**
         * UntitledCreateRequest
         * @description Request body for creating a new untitled project.
         */
        UntitledCreateRequest: {
            /**
             * Discardprevious
             * @description When true and the previously open project is an untitled project, discard it even if it has content (used when the user chooses Don't save before New).
             * @default false
             */
            discardPrevious?: boolean;
        };
        /**
         * UntitledCreateView
         * @description The untitled project New opened, with a warning if the previous one could not be discarded.
         */
        UntitledCreateView: {
            /**
             * Activegaps
             * @description (after, before) pairs of active gaps, in cut order
             */
            activeGaps: [
                string,
                string
            ][];
            /**
             * Cutsoftlimit
             * @description Cuts per project above which the UI warns after an import: a soft limit, adding cuts is never refused
             */
            cutSoftLimit: number;
            /**
             * Cutwork
             * @description By cut id, a marker of the saved work that would go away with the cut: the gaps beside it with all that is in them, their keys, and edited timeline items. It changes with that work; a cut without any is left out. Send it as `workWas` when splits are applied
             */
            cutWork: {
                [key: string]: string;
            };
            /** Folder */
            folder: string;
            /**
             * Hascontent
             * @description The project holds work of the user's: any cut but an untouched blank one, an imported page even before it is split, a key, an edited timeline item, changed settings, or a non-empty assistant conversation. Closing an untitled project with content asks first; switching away keeps it
             */
            hasContent: boolean;
            /**
             * Jobscope
             * @description The same value as `opening`, under its name for the job list. `GET /jobs` lists only jobs whose `jobScope` matches; a client drops job events of another opening
             */
            jobScope: string;
            /**
             * Opening
             * @description Names this opening of the project (docs/design/project-opening.md): the core mints a new one on every New, Create, Open (also of the same folder) and launch; Save as keeps it. Send it as the X-Project-Opening header with a change so that one delayed past a project switch or reopen is refused (409 ProjectChangedError) instead of changing the project open by then
             */
            opening: string;
            project: components["schemas"]["Project"];
            /**
             * Promptwrites
             * @description The last write of each prompt field written in this opening, for the gaps the project has: a client that lost the answer to its write finds its `writeId` here. In memory only; Save as keeps it
             */
            promptWrites: components["schemas"]["PromptWriteView"][];
            /** @description The last undone step, until a new one is made; null: none */
            redo: components["schemas"]["CutStepView"] | null;
            /**
             * Revision
             * @description Saves of the project in this opening, counting on across Save as. Send it as the X-Project-Revision header to refuse an edit when the project was saved since (409 ProjectChangedError)
             */
            revision: number;
            /**
             * Session
             * @description The same value as `opening`, under its older name; `X-Project-Session` is accepted as an alias of `X-Project-Opening`
             */
            session: string;
            /**
             * Timelineoutofdate
             * @description A build would change the timeline's items or their order, a transition, or the place of a key. Nothing else is compared: a cut image of another shape is not noticed. Also true when a project with cuts has no timeline yet. It follows from the project as it is, so taking a change back ends it. Author edits never make it out of date
             */
            timelineOutOfDate: boolean;
            /** @description The last removal or change of the order of the cuts that is not undone; null: none. In memory only: Save as keeps the steps; Close, another Open and a restart end them */
            undo: components["schemas"]["CutStepView"] | null;
            /**
             * Untitled
             * @description An untitled project in the app data folder: not in Recent, closing discards it, Save as gives it a place
             */
            untitled: boolean;
            /**
             * Warning
             * @description Set when the user chose Don't save for the previous untitled project, but its folder could not be moved away (for example, a file in it was held open): the previous project stays in the list of kept projects.
             */
            warning: string | null;
        };
        /** WorkflowApplyRequest */
        WorkflowApplyRequest: {
            /** Mappinghash */
            mappingHash: string;
            /**
             * Note
             * @default
             */
            note?: string;
            /** Proposalid */
            proposalId: string;
            /** Workflowhash */
            workflowHash: string;
        };
        /**
         * WorkflowApprovalView
         * @description Workflow change, safety tiers and model licence for the approval card.
         */
        WorkflowApprovalView: {
            /**
             * Action
             * @enum {string}
             */
            action: "apply" | "create" | "revert";
            /**
             * Addsunknownlicencemodel
             * @default false
             */
            addsUnknownLicenceModel: boolean;
            /**
             * Basepluginid
             * @description The pack a new one starts from, as the agent says: not checked by the core
             */
            basePluginId: string | null;
            /** Beforemappinghash */
            beforeMappingHash: string | null;
            /** Beforeworkflowhash */
            beforeWorkflowHash: string | null;
            /** Blockednodes */
            blockedNodes: components["schemas"]["WorkflowNodeSafety"][];
            /** Customnodes */
            customNodes: components["schemas"]["WorkflowNodeSafety"][];
            diff: components["schemas"]["WorkflowDiffView"];
            /**
             * Livechecked
             * @default false
             */
            liveChecked: boolean;
            /** Liveskippedreason */
            liveSkippedReason: string | null;
            /** Mappinghash */
            mappingHash: string | null;
            modelLicence: components["schemas"]["ModelLicence"];
            /**
             * Note
             * @description The agent's own text about the change: show it as the agent's
             * @default
             */
            note: string;
            /** Pluginid */
            pluginId: string;
            /**
             * Providerpluginid
             * @description The plugin that makes a new pack, as the agent named it (none: the validating one)
             */
            providerPluginId: string | null;
            /** Revisionid */
            revisionId: string | null;
            /** Targetpackid */
            targetPackId: string;
            /**
             * Usesonlybuiltinnodes
             * @default false
             */
            usesOnlyBuiltinNodes: boolean;
            /** Workflowhash */
            workflowHash: string | null;
        };
        /** WorkflowCreateRequest */
        WorkflowCreateRequest: {
            /** Basepluginid */
            basePluginId?: string | null;
            /** Mappinghash */
            mappingHash: string;
            /**
             * Note
             * @default
             */
            note?: string;
            /** Packid */
            packId: string;
            /** Proposalid */
            proposalId: string;
            /** Providerpluginid */
            providerPluginId?: string | null;
            role: components["schemas"]["Role"];
            /** Workflowhash */
            workflowHash: string;
        };
        /** WorkflowDiffChange */
        WorkflowDiffChange: {
            /** Action */
            action: string;
            after: components["schemas"]["JsonValue"];
            before: components["schemas"]["JsonValue"];
            /** Section */
            section: string;
            /** Subject */
            subject: string;
            /** Text */
            text: string;
        };
        /** WorkflowDiffView */
        WorkflowDiffView: {
            /** Changes */
            changes: components["schemas"]["WorkflowDiffChange"][];
            /**
             * Changesmodels
             * @default false
             */
            changesModels: boolean;
            /** Lines */
            lines: string[];
            /**
             * Summary
             * @default No changes
             */
            summary: string;
        };
        /** WorkflowNodeSafety */
        WorkflowNodeSafety: {
            /** Classtype */
            classType: string;
            /** Package */
            package: string | null;
            /** Pythonmodule */
            pythonModule: string | null;
            /**
             * Reason
             * @default
             */
            reason: string;
            /**
             * Tier
             * @enum {string}
             */
            tier: "builtin" | "custom" | "blocked" | "missing";
        };
        /** WorkflowNodeSearchResult */
        WorkflowNodeSearchResult: {
            /** Items */
            items: {
                [key: string]: components["schemas"]["JsonValue"];
            }[];
            /** Limit */
            limit: number;
            /** Nextoffset */
            nextOffset: number | null;
            /** Offset */
            offset: number;
            /** Total */
            total: number;
        };
        /** WorkflowPackRead */
        WorkflowPackRead: {
            /** Mapping */
            mapping: {
                [key: string]: components["schemas"]["JsonValue"];
            };
            /** Mappinghash */
            mappingHash: string;
            /**
             * Origin
             * @enum {string}
             */
            origin: "bundled" | "user" | "project" | "remote";
            /** Pluginid */
            pluginId: string;
            /** Revision */
            revision: string | null;
            /** Revisions */
            revisions: components["schemas"]["WorkflowRevisionSummary"][];
            /** Role */
            role: string;
            /** Workflow */
            workflow: {
                [key: string]: components["schemas"]["JsonValue"];
            };
            /** Workflowhash */
            workflowHash: string;
        };
        /**
         * WorkflowRevertRequest
         * @description Revert a pack to a revision, optionally naming the base the caller saw (compared before writing).
         */
        WorkflowRevertRequest: {
            /**
             * Beforemappinghash
             * @description The mapping hash read with `beforeWorkflowHash`
             */
            beforeMappingHash?: string | null;
            /**
             * Beforeworkflowhash
             * @description The workflow hash of the pack the caller is reverting (from its last read). With `beforeMappingHash`, the revert is refused (409) when the pack changed since; without them the core reads the current pack in the same operation and reverts from that
             */
            beforeWorkflowHash?: string | null;
            /** Revisionid */
            revisionId?: string | null;
        };
        /** WorkflowRevisionSummary */
        WorkflowRevisionSummary: {
            /** Createdat */
            createdAt: string;
            /** Id */
            id: string;
            /** Mappinghash */
            mappingHash: string;
            /**
             * Note
             * @default
             */
            note: string;
            /** Parent */
            parent: string | null;
            /** Workflowhash */
            workflowHash: string;
        };
        /**
         * WorkflowSafetyReport
         * @description Pre-run safety check of a workflow pack (blocked nodes refused, custom nodes warned).
         */
        WorkflowSafetyReport: {
            /** Blockednodes */
            blockedNodes: components["schemas"]["WorkflowNodeSafety"][];
            /**
             * Contents
             * @description Everything in the pack as plain-language lines, for the user who confirms it
             */
            contents: string[];
            /** Customnodes */
            customNodes: components["schemas"]["WorkflowNodeSafety"][];
            /**
             * Livechecked
             * @default false
             */
            liveChecked: boolean;
            /** Liveskippedreason */
            liveSkippedReason: string | null;
            /** Mappinghash */
            mappingHash: string;
            modelLicence: components["schemas"]["ModelLicence"];
            /** Models */
            models: {
                [key: string]: components["schemas"]["JsonValue"];
            }[];
            /**
             * Nodecount
             * @default 0
             */
            nodeCount: number;
            /**
             * Ok
             * @description False when any node is blocked by safety policy
             */
            ok: boolean;
            /**
             * Summary
             * @default
             */
            summary: string;
            /** Workflowhash */
            workflowHash: string;
        };
        /** WorkflowStageView */
        WorkflowStageView: {
            /**
             * Addsunknownlicencemodel
             * @default false
             */
            addsUnknownLicenceModel: boolean;
            /** Beforemappinghash */
            beforeMappingHash: string | null;
            /** Beforeworkflowhash */
            beforeWorkflowHash: string | null;
            diff: components["schemas"]["WorkflowDiffView"];
            /** Issues */
            issues: components["schemas"]["WorkflowValidationIssue"][];
            /** Livechecked */
            liveChecked: boolean;
            /** Liveskippedreason */
            liveSkippedReason: string | null;
            /** Mappinghash */
            mappingHash: string;
            /** Nodes */
            nodes: components["schemas"]["WorkflowNodeSafety"][];
            /** Ok */
            ok: boolean;
            /** Proposalid */
            proposalId: string | null;
            /** Usesonlybuiltinnodes */
            usesOnlyBuiltinNodes: boolean;
            /** Workflowhash */
            workflowHash: string;
        };
        /**
         * WorkflowValidateRequest
         * @description Validate and stage a candidate workflow edit (or a new workflow pack when `newPack` is true).
         */
        WorkflowValidateRequest: {
            /** Mapping */
            mapping?: {
                [key: string]: unknown;
            } | null;
            /**
             * Newpack
             * @default false
             */
            newPack?: boolean;
            /** Ops */
            ops?: {
                [key: string]: unknown;
            }[] | null;
            /** Workflow */
            workflow?: {
                [key: string]: unknown;
            } | null;
        };
        /** WorkflowValidationIssue */
        WorkflowValidationIssue: {
            /** Availablecount */
            availableCount: number | null;
            /** Classtype */
            classType: string | null;
            /** Code */
            code: string;
            /** Input */
            input: string | null;
            /** Message */
            message: string;
            /** Nodeid */
            nodeId: string | null;
            /**
             * Severity
             * @enum {string}
             */
            severity: "error" | "warning";
            /** Suggestions */
            suggestions: string[];
            value: components["schemas"]["JsonValue"];
        };
        /**
         * WorkflowWriteResult
         * @description What a committed workflow write did.
         *
         *     Normalize during validation: the answer to an Apply or Create must name exactly the hashes the
         *     validation returned, or leave them out (then nothing is trusted); any other hash is an unknown outcome
         *     and the pack is fenced.
         */
        WorkflowWriteResult: {
            /** Aftermappinghash */
            afterMappingHash: string | null;
            /** Afterworkflowhash */
            afterWorkflowHash: string | null;
            /** Beforemappinghash */
            beforeMappingHash: string | null;
            /** Beforeworkflowhash */
            beforeWorkflowHash: string | null;
            /**
             * Deactivated
             * @default false
             */
            deactivated: boolean;
            /** Mappingsnapshot */
            mappingSnapshot: string | null;
            /** Pluginid */
            pluginId: string;
            /**
             * Refresherror
             * @description Set by the core when the write committed but reloading the pack afterwards failed: the pack keeps running its last loaded version, and further edits wait until the workflow file is repaired and the project is opened again
             */
            refreshError: string | null;
            /** Revision */
            revision: string | null;
            /** Workflowsnapshot */
            workflowSnapshot: string | null;
        };
    };
    responses: never;
    parameters: never;
    requestBodies: never;
    headers: never;
    pathItems: never;
};
export type $defs = Record<string, never>;
export interface operations {
    assistant_status_assistant_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["AssistantStatus"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    assistant_decide_assistant_approvals__entry_id__post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                entry_id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["AssistantDecisionRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            204: {
                headers: {
                    [name: string]: unknown;
                };
                content?: never;
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    assistant_approve_assistant_approve_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["AssistantApproveRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["AssistantGrant"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    assistant_auto_approve_assistant_auto_approve_put: {
        parameters: {
            query?: never;
            header?: {
                /** @description The assistant's `modeRevision` (`GET /assistant`; `assistantModeRevision` of `GET /settings`) the client read when the user chose. Choosing auto or accept_edits needs it, and answers 409 when it is missing, not a number, or a mode choice was taken since; manual, plan and clearing ignore it, whatever it holds. */
                "X-Assistant-Mode-Revision"?: string | null;
            };
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["AssistantAutoApproveRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            204: {
                headers: {
                    [name: string]: unknown;
                };
                content?: never;
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    assistant_cancel_assistant_cancel_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            204: {
                headers: {
                    [name: string]: unknown;
                };
                content?: never;
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    assistant_mode_assistant_mode_put: {
        parameters: {
            query?: never;
            header?: {
                /** @description The assistant's `modeRevision` (`GET /assistant`; `assistantModeRevision` of `GET /settings`) the client read when the user chose. Choosing auto or accept_edits needs it, and answers 409 when it is missing, not a number, or a mode choice was taken since; manual, plan and clearing ignore it, whatever it holds. */
                "X-Assistant-Mode-Revision"?: string | null;
            };
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["AssistantModeRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            204: {
                headers: {
                    [name: string]: unknown;
                };
                content?: never;
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    assistant_option_assistant_options__option_id__put: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                option_id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["AssistantOptionRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            204: {
                headers: {
                    [name: string]: unknown;
                };
                content?: never;
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    assistant_prompt_assistant_prompt_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["AssistantPromptRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            204: {
                headers: {
                    [name: string]: unknown;
                };
                content?: never;
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    assistant_record_list_assistant_records_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["AssistantRecordsView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    assistant_record_assistant_records_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["AssistantRecord"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    assistant_start_assistant_start_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["AssistantStartRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["AssistantStatus"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    assistant_stop_assistant_stop_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: {
            content: {
                "application/json": components["schemas"]["AssistantStopRequest"] | null;
            };
        };
        responses: {
            /** @description Stopping: the stopped status event says when it ended */
            202: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": unknown;
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    assistant_threads_assistant_threads_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["AssistantThreadsView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    assistant_thread_assistant_threads__thread_id__get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                thread_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["AssistantThreadView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    assistant_delete_thread_assistant_threads__thread_id__delete: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                thread_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            204: {
                headers: {
                    [name: string]: unknown;
                };
                content?: never;
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    assistant_ui_assistant_ui_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["AssistantUiRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            204: {
                headers: {
                    [name: string]: unknown;
                };
                content?: never;
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    clip_file_clip_file__rel__get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                rel: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content?: never;
            };
            /** @description Not modified */
            304: {
                headers: {
                    [name: string]: unknown;
                };
                content?: never;
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    get_connections_connections_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ConnectionsView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    put_connections_connections_put: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["ConnectionsUpdate"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ConnectionsView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    set_cut_preprocess_cuts__cut_id__preprocess_put: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                cut_id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["PreprocessStepsRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProjectView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    run_cut_preprocess_cuts__cut_id__preprocess_run_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                cut_id: string;
            };
            cookie?: never;
        };
        requestBody?: {
            content: {
                "application/json": components["schemas"]["PreprocessRunRequest"] | null;
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["PreprocessRunResult"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    delete_cuts_cuts_delete_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["IdsRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProjectView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    duplicate_cuts_cuts_duplicate_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["IdsRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["CutsResult"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    import_cuts_cuts_import_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["ImportRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ImportResult"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    import_storyboard_cuts_import_storyboard_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["StoryboardImportRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["StoryboardImportResult"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    undo_import_cuts_import_undo_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["UndoImportRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProjectView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    move_cuts_cuts_move_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["MoveRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProjectView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    reorder_cuts_cuts_order_put: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["OrderRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProjectView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    redo_cuts_cuts_redo_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["CutStepRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProjectView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    undo_cuts_cuts_undo_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["CutStepRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProjectView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    discard_gap_candidate_gaps__after___before__candidates_discard_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                after: string;
                before: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["GapCandidateRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProjectView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    set_gap_chosen_gaps__after___before__chosen_put: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                after: string;
                before: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["GapChosenRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProjectView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    set_gap_class_gaps__after___before__class_put: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                after: string;
                before: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["GapClassRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProjectView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    set_gap_clip_gaps__after___before__clip_put: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                after: string;
                before: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["GapClipRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProjectView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    set_gap_clip_upscaled_gaps__after___before__clip_upscaled_put: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                after: string;
                before: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["GapUpscaledRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProjectView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    set_gap_duration_gaps__after___before__duration_put: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                after: string;
                before: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["GapDurationRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProjectView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    gap_evaluations_gaps__after___before__evaluations_get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                after: string;
                before: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["GapEvaluationsView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    set_gap_intent_gaps__after___before__intent_put: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                after: string;
                before: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["GapIntentRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProjectView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    accept_gap_key_gaps__after___before__keys_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                after: string;
                before: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["GapAcceptKeyRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProjectView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    put_gap_mask_gaps__after___before__mask_put: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                after: string;
                before: string;
            };
            cookie?: never;
        };
        /** @description The mask as an image file (PNG); white is the area to regenerate */
        requestBody: {
            content: {
                "image/png": string;
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["GapMaskView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    set_gap_pair_note_gaps__after___before__pair_note_put: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                after: string;
                before: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["GapPairNoteRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProjectView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    set_gap_prompt_gaps__after___before__prompt_put: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                after: string;
                before: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["GapPromptRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProjectView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    attach_gap_run_gaps__after___before__runs_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                after: string;
                before: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["GapRunRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProjectView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    set_gap_transition_gaps__after___before__transition_put: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                after: string;
                before: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["GapTransitionRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProjectView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    health_health_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["Health"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    cut_image_img_cut__cut_id__get: {
        parameters: {
            query?: {
                derived?: boolean;
                /** @description Width the image will be drawn at, in device pixels; 0 = original */
                w?: number;
            };
            header?: never;
            path: {
                cut_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content?: never;
            };
            /** @description Not modified */
            304: {
                headers: {
                    [name: string]: unknown;
                };
                content?: never;
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    file_image_img_file__rel__get: {
        parameters: {
            query?: {
                /** @description Width the image will be drawn at, in device pixels; 0 = original */
                w?: number;
            };
            header?: never;
            path: {
                rel: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content?: never;
            };
            /** @description Not modified */
            304: {
                headers: {
                    [name: string]: unknown;
                };
                content?: never;
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    list_jobs_jobs_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["JobsView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    submit_job_jobs_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["JobRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["JobView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    get_job_jobs__job_id__get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                job_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["JobView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    cancel_job_jobs__job_id__cancel_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                job_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["JobView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    finalize_job_jobs__job_id__finalize_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                job_id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["FinalizeRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["JobView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    retry_job_jobs__job_id__retry_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                job_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["JobView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    save_job_results_jobs__job_id__save_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                job_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["JobView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    cancel_jobs_jobs_cancel_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["CancelJobsRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["CancelJobsView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    clear_finished_jobs_jobs_clear_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["JobsClearedView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    pause_queue_jobs_pause_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["QueueView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    resume_queue_jobs_resume_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["QueueView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    set_key_time_keys__key_id__time_put: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                key_id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["KeyTimeRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProjectView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    set_page_splits_pages__page_id__splits_put: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                page_id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["PageSplitsRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["PageSplitsResult"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    page_splits_from_run_pages__page_id__splits_from_run_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                page_id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["PageSplitsFromRunRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["PageSplitsResult"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    import_page_pages_import_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["PageImportRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["PageResult"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    list_plugins_plugins_get: {
        parameters: {
            query?: {
                role?: components["schemas"]["Role"] | null;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["PluginsView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    get_plugin_plugins__plugin_id__get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                plugin_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["PluginView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    plugin_health_plugins__plugin_id__health_get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                plugin_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["PluginHealthView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    validate_plugin_settings_plugins__plugin_id__settings_validate_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                plugin_id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": {
                    [key: string]: components["schemas"]["JsonValue"];
                };
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SettingsCheck"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    get_plugin_trust_plugins__plugin_id__trust_get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                plugin_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProjectPluginTrustView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    trust_plugin_plugins__plugin_id__trust_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                plugin_id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["TrustPluginRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProjectPluginTrustView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    unload_plugin_plugins__plugin_id__unload_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                plugin_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["PluginView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    read_workflow_plugins__plugin_id__workflow_get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                plugin_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["WorkflowPackRead"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    apply_workflow_plugins__plugin_id__workflow_apply_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                plugin_id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["WorkflowApplyRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["WorkflowWriteResult"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    list_workflow_nodes_plugins__plugin_id__workflow_nodes_get: {
        parameters: {
            query?: {
                category?: string;
                include_choices_for?: string[] | null;
                input_type?: string;
                limit?: number;
                offset?: number;
                output_type?: string;
                query?: string;
                tier?: string[] | null;
            };
            header?: never;
            path: {
                plugin_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["WorkflowNodeSearchResult"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    revert_workflow_plugins__plugin_id__workflow_revert_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                plugin_id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["WorkflowRevertRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["WorkflowWriteResult"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    validate_workflow_plugins__plugin_id__workflow_validate_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                plugin_id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["WorkflowValidateRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["WorkflowStageView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    get_project_project_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProjectView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    clean_candidates_project_cleanup_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["CleanupRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["CleanupResult"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    preview_cleanup_project_cleanup_preview_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["CleanupPreviewRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["CleanupPreview"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    close_project_project_close_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Project closed. */
            204: {
                headers: {
                    /** @description Present when a confirmed Don't save could not move the previous untitled folder away : the project stays in the list of kept projects. */
                    "X-Project-Warning"?: string;
                    [name: string]: unknown;
                };
                content?: never;
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    create_project_project_create_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["FolderRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProjectView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    open_project_project_open_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["FolderRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProjectView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    save_project_as_project_save_as_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["SaveAsRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SaveAsView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    create_untitled_project_project_untitled_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: {
            content: {
                "application/json": components["schemas"]["UntitledCreateRequest"] | null;
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    /** @description Present when a confirmed Don't save could not move the previous untitled folder away : the project stays in the list of kept projects. */
                    "X-Project-Warning"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["UntitledCreateView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    kept_untitled_projects_project_untitled_kept_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["KeptUntitledList"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    list_runs_runs_get: {
        parameters: {
            query?: {
                role?: components["schemas"]["Role"] | null;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["RunsView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    get_run_runs__run_id__get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                run_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["RunRecord"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    put_runtime_env_runtime_env_put: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": {
                    GEMINI_API_KEY?: string | null;
                    KOMADIRECTOR_COMFYUI_TOKEN?: string | null;
                };
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ConnectionsView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    get_settings_settings_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SettingsView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    forget_recent_settings_recent_forget_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["FolderRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SettingsView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    put_setting_settings_values__key__put: {
        parameters: {
            query?: never;
            header?: {
                /** @description The assistant's `modeRevision` (`GET /assistant`; `assistantModeRevision` of `GET /settings`) the client read when the user chose. Choosing auto or accept_edits needs it, and answers 409 when it is missing, not a number, or a mode choice was taken since; manual, plan and clearing ignore it, whatever it holds. */
                "X-Assistant-Mode-Revision"?: string | null;
            };
            path: {
                key: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["JsonValue"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SettingsView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    delete_setting_settings_values__key__delete: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                key: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SettingsView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    build_timeline_timeline_build_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["FolderRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["TimelineBuildView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    export_timeline_timeline_export_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["TimelineExportRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["JobView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    save_timeline_export_timeline_export__job_id__save_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                job_id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["SaveTimelineExportRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SavedTimelineExport"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Render job not found */
            404: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    edit_timeline_item_timeline_items__index__put: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                index: number;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["TimelineItemEditRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProjectView"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    timeline_model_licences_timeline_model_licences_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["TimelineModelLicence"][];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    create_workflow_workflows_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["WorkflowCreateRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["WorkflowWriteResult"];
                };
            };
            /** @description Bad Request */
            400: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unauthorized */
            401: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unprocessable Entity */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Internal Server Error */
            500: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
}
