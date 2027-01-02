/**
 * Core data through TanStack Query. The core is the only source of truth (rule 6): queries read it,
 * mutations write it and put the answer straight into the cache, and core events invalidate what changed.
 */
import { type CoreClient, CoreError, type CoreEvent, PROJECT_WARNING_HEADER, type Schema, call, callWithResponse } from "@komadirector/core-client";
import { type QueryClient, useIsMutating, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useState } from "react";
import { type AssistantStatus, newerStatus, uiAction } from "../assistant/model.ts";
import { type Job, type JobList, scopeJobs } from "../jobs/model.ts";
import { useUi } from "../state/ui.ts";
import { useDiscardWarning } from "../frame/discardWarning.ts";
import { ASSISTANT_MUTATION, INTENT_MUTATION, LONG_EDIT_MUTATION, PROMPT_MUTATION } from "../frame/saveCheck.ts";
import { applySaveAsHello, applySaveAsProgress, shouldIgnoreSaveProgress } from "../frame/saveAsState.ts";
import { type EditCommand, useCutUndoState } from "../workspaces/arrange/cutUndo.ts";
import { useImportState } from "../workspaces/arrange/importState.ts";
import { SPLITS_CONFLICT, SPLITS_CUTS_CONFLICT } from "../workspaces/arrange/splits.ts";
import { stepsNotSaved, stepsSaved } from "../workspaces/arrange/stepErrors.ts";
import { type GapClass, type GapTransition, activeGapList } from "../workspaces/fill/model.ts";
import { moveRememberedDestination } from "../workspaces/timeline/export.ts";
import { uiLog } from "../shell/log.ts";
import { useCoreClient } from "./CoreContext.tsx";
import { type CoreKey, type SettingKey, coreKey, keys, settingKeyOf } from "./coreLaunch.ts";
import { keptUntitledQuery } from "./keptUntitledQuery.ts";
import { SWITCH_MUTATION, askAfterSwitch } from "./afterSwitch.ts";
import { type ProjectView, admitProject, beginProjectRequest, isRetiredOpening, noteTransition, readOpenProject } from "./projectRead.ts";
import { OPENING_NONE, OPENING_UNKNOWN, REVISION_HEADER, openingHeader, openingOf, projectScope } from "./projectScope.ts";
import { PatchedReads } from "./patchedReads.ts";
import { type ReadFor, ifReadFor, readForScope, rereadStored } from "./readFor.ts";
import { afterSettingWrite, beforeSettingWrite, modeRevision, onSettingWriteError, showSetting, writeSettingShownWhenTaken } from "./settingCache.ts";
import { settingWriteWaits, writeSettingInOrder } from "./settingWrites.ts";

const log = uiLog("core/queries");

export { keys };

const fetchSettings = (client: CoreClient) => call(client.api.GET("/settings"));

// Types as the client returns them (openapi-fetch widens some schema details, such as tuples).
export type { ProjectView };
export type Cut = ProjectView["project"]["cuts"][number];
export type PreprocessStep = Cut["preprocess"][number];
export type PreprocessStepInput = Schema<"PreprocessStepInput">;
export type Gap = ProjectView["project"]["gaps"][number];
export type GapRun = Gap["runs"][number];
export type Page = ProjectView["project"]["pages"][number];
export type PageSplit = Page["splits"][number];
export type SettingsView = Awaited<ReturnType<typeof fetchSettings>>;
export type SettingsCheck = Schema<"SettingsCheck">;
export type JobRequestBody = Schema<"JobRequest">;

/**
 * Installs an edit's or a lifecycle command's answer through `admitProject`; `startedAt` is the number the
 * request took (`started` in its `onMutate`). One that is not admitted reads the open project again
 * (`reread`) or leaves what is shown (`keep`).
 */
function installProject(queryClient: QueryClient, core: CoreKey, answer: ProjectView | null, startedAt: number, what: string): void {
  const verdict = admitProject(core, queryClient.getQueryData<ProjectView | null>(keys.project(core)), answer, startedAt, what);
  if (verdict === "install") queryClient.setQueryData(keys.project(core), answer);
  else if (verdict === "reread") void queryClient.invalidateQueries({ queryKey: keys.project(core) });
}

/**
 * The open project, or `null` when none is open. A read that fails keeps what was read before (`data`), and its error is
 * a `ProjectOverError` when that project is not open any more (`projectScreen`). Each answer goes through
 * `admitProject`; one for a retired opening, or from before a transition to another one, is read again within the same
 * fetch, so a read that an invalidation joined still ends with the open project.
 */
export function useProject() {
  const client = useCoreClient();
  const queryClient = useQueryClient();
  const core = coreKey(client);
  return useQuery({
    queryKey: keys.project(core),
    queryFn: () => readOpenProject(queryClient, client),
  });
}

/**
 * Reads, when called, the opening on screen now: a chain that captured its opening when the user acted
 * checks it after each wait (a picker, a prompt, an answer) and stops once another one is shown.
 */
export function useOpeningNow(): () => string | undefined {
  const client = useCoreClient();
  const queryClient = useQueryClient();
  return useCallback(
    () => openingOf(queryClient.getQueryData<ProjectView | null>(keys.project(coreKey(client)))),
    [client, queryClient],
  );
}

/** Reads, when called, the project on screen now, which can be newer than the one drawn. */
export function useProjectNow(): () => ProjectView | null {
  const client = useCoreClient();
  const queryClient = useQueryClient();
  return useCallback(
    () => queryClient.getQueryData<ProjectView | null>(keys.project(coreKey(client))) ?? null,
    [client, queryClient],
  );
}

/** Reads the project again when called, for a change the core refused as made from an older one; settles when that is over, also if it failed. */
export function useRereadProject(): () => Promise<void> {
  const client = useCoreClient();
  const queryClient = useQueryClient();
  return useCallback(
    // The refusal has started a read already (`projectScope`): that one is joined.
    () => queryClient.refetchQueries({ queryKey: keys.project(coreKey(client)) }, { cancelRefetch: false }),
    [client, queryClient],
  );
}

/**
 * The opening of the project on screen, to capture when the user acts and pass with the change:
 * `none` from the empty state, `unknown` before the first read answered (the core refuses a change made
 * for it, 409).
 */
export function useShownOpening(): string {
  return openingOf(useProject().data) ?? OPENING_UNKNOWN;
}

/** The project session on screen now, which a settings read belongs to (`ReadFor`). */
function settingsScope(queryClient: QueryClient, core: CoreKey): string | null {
  return queryClient.getQueryData<ProjectView | null>(keys.project(core))?.session ?? null;
}

/** The job list and the assistant of each core, which events patch. */
const patchedReads = new Map<CoreKey, PatchedReads>();

function patchedReadsOf(queryClient: QueryClient, core: CoreKey): PatchedReads {
  let reads = patchedReads.get(core);
  if (!reads) {
    reads = new PatchedReads(queryClient, { project: keys.project(core), jobs: keys.jobs(core), assistant: keys.assistant(core) });
    patchedReads.set(core, reads);
  }
  return reads;
}

/** Reads the settings or the assistant again when the answer just stored is not good enough (`rereadStored`). */
function rereadIfMisfiled(queryClient: QueryClient, core: CoreKey, queryHash: string): void {
  const patched = patchedReadsOf(queryClient, core);
  rereadStored(queryClient, queryHash, [
    { key: keys.settings(core), scope: settingsScope(queryClient, core) },
    { key: keys.assistant(core), scope: patched.assistantScope(), missed: patched.missed },
  ]);
}

/**
 * The core's app settings, with the project session they were read for (`ReadFor`). Read again when the
 * open project changed during the read. A value that belongs to a project session, such as the assistant
 * mode, is shown only while that session is on screen (`useSetting`).
 */
export function useSettings() {
  const client = useCoreClient();
  const queryClient = useQueryClient();
  return useQuery({
    queryKey: keys.settings(coreKey(client)),
    queryFn: () =>
      readForScope(
        () => settingsScope(queryClient, coreKey(client)),
        () => fetchSettings(client),
        () => console.info("settings: the open project changed during a read; reading again"),
      ),
  });
}

/**
 * Keeps the cache in step with the core: `project.changed` / `settings.changed` refetch, job events
 * patch the cached job list. `hello` starts every (re)connection: events may have been missed, so
 * jobs and plugins are read again. A change that comes while a read is on its way is not lost, whichever
 * arrives first: a refetch asked during a first read follows it (`queryClient.ts`), and patches
 * are applied to the answer (`patchedReads.ts`).
 */
export function useCoreEvents(): void {
  const client = useCoreClient();
  const queryClient = useQueryClient();
  useEffect(() => {
    // Changes name the project opening on screen, so the core refuses one that outlived it. A
    // refusal because the project changed reads the open project again (one reconciliation path).
    const core = coreKey(client);
    const scope = projectScope(
      () => reconcileProject(queryClient, core),
      (kind, request, type) => {
        if (kind === "missing") log.warning("project.opening-unknown", { message: request });
        else log.info("project.changed-refused", { message: `${type ?? "refused"}: ${request}` });
      },
    );
    client.api.use(scope);
    return () => client.api.eject(scope);
  }, [client, queryClient]);
  useEffect(() => {
    // Another opening on screen (New, Open, Create, Close, a reopen of the same folder): everything read
    // for the last one may be stale, such as an assistant mode the core reset to manual on the switch while
    // a late answer was copied in, or the last project's assistant history. Save as keeps the
    // opening, so it keeps them.
    const core = coreKey(client);
    const openingNow = () => openingOf(queryClient.getQueryData<ProjectView | null>(keys.project(core)));
    let last = openingNow();
    return queryClient.getQueryCache().subscribe((event) => {
      if (event.type !== "updated") return;
      // An answer was stored (`manual`: patched by the UI or an event instead).
      if (event.action.type === "success" && !event.action.manual) rereadIfMisfiled(queryClient, core, event.query.queryHash);
      if (event.query.queryHash !== JSON.stringify(keys.project(core))) return;
      const now = openingNow();
      if (now === undefined || now === last) return;
      console.info(`project: opening ${last ?? "unknown"} -> ${now}; reading its state again`);
      last = now;
      for (const key of [
        keys.settings(core),
        keys.assistant(core),
        keys.assistantThreads(core),
        keys.jobs(core),
        keys.renderRuns(core),
        keys.evaluations(core),
        keys.workflows(core),
        keys.pluginTrustAll(core),
      ]) {
        void queryClient.invalidateQueries({ queryKey: key });
      }
    });
  }, [client, queryClient]);
  useEffect(() => {
    const core = coreKey(client);
    const patched = patchedReadsOf(queryClient, core);
    return client.events((event) => {
      if (fromRetiredOpening(core, event)) {
        console.info(`project: ignored ${event.type} of a closed opening`);
        return;
      }
      switch (event.type) {
        case "hello":
          applySaveAsHello(event.saveProgress ?? null);
          void queryClient.invalidateQueries({ queryKey: keys.project(core) });
          void queryClient.invalidateQueries({ queryKey: keys.settings(core) });
          void queryClient.invalidateQueries({ queryKey: keys.jobs(core) });
          void queryClient.invalidateQueries({ queryKey: keys.renderRuns(core) });
          void queryClient.invalidateQueries({ queryKey: keys.plugins(core) });
          void queryClient.invalidateQueries({ queryKey: keys.assistant(core) });
          void queryClient.invalidateQueries({ queryKey: keys.evaluations(core) });
          void queryClient.invalidateQueries({ queryKey: keys.connections(core) });
          void queryClient.invalidateQueries({ queryKey: keys.workflows(core) });
          void queryClient.invalidateQueries({ queryKey: keys.pluginTrustAll(core) });
          break;
        case "connections.changed":
          // A value or a secret changed (here, or by the shell's hand-over): what plugins can do may
          // have changed with it.
          void queryClient.invalidateQueries({ queryKey: keys.connections(core) });
          void queryClient.invalidateQueries({ queryKey: keys.plugins(core) });
          break;
        case "plugins.changed":
          // A project-local workflow pack was edited, reverted, trusted or unloaded.
          void queryClient.invalidateQueries({ queryKey: keys.plugins(core) });
          void queryClient.invalidateQueries({ queryKey: keys.workflows(core) });
          void queryClient.invalidateQueries({ queryKey: keys.pluginTrustAll(core) });
          break;
        case "project.changed":
          // A transition names the opening it replaced: events still on their way from it are dropped.
          if (event.previousOpening !== undefined && event.opening !== undefined) noteTransition(core, event.previousOpening, event.opening);
          void queryClient.invalidateQueries({ queryKey: keys.project(core) });
          // Candidates came or went (a run attached, a discard, another project): their verdicts follow.
          void queryClient.invalidateQueries({ queryKey: keys.evaluations(core) });
          void queryClient.invalidateQueries({ queryKey: keys.renderRuns(core) });
          void queryClient.invalidateQueries({ queryKey: keys.workflows(core) });
          void queryClient.invalidateQueries({ queryKey: keys.pluginTrustAll(core) });
          if (event.op === "project.create" || event.op === "project.open" || event.op === "project.close" || event.op === "project.untitled") {
            void queryClient.invalidateQueries({ queryKey: keys.assistant(core) });
            void queryClient.invalidateQueries({ queryKey: keys.assistantThreads(core) });
          } else if (event.op === "project.save-as") {
            void queryClient.invalidateQueries({ queryKey: keys.assistantThreads(core) });
          }
          break;
        case "project.save_progress":
          applySaveAsProgress(
            event.active,
            event.active
              ? {
                  done: event.done,
                  total: event.total,
                  copiedBytes: event.copiedBytes,
                  totalBytes: event.totalBytes,
                }
              : null,
          );
          break;
        case "import.progress":
          useImportState.setState((s) =>
            s.importing
              ? { progress: { done: event.done, total: event.total, imported: event.imported, skipped: event.skipped } }
              : s,
          );
          break;
        case "settings.changed":
          void queryClient.invalidateQueries({ queryKey: keys.settings(core) });
          break;
        case "job.changed":
        case "job.progress":
          patched.jobChanged(event.job);
          // A failure may mean a plugin went offline: read the plugins again.
          if (event.job.state === "failed") void queryClient.invalidateQueries({ queryKey: keys.plugins(core) });
          // A finished evaluation left a run record with a new score (FR-13).
          if (event.type === "job.changed" && event.job.role === "evaluate" && event.job.state === "succeeded") {
            void queryClient.invalidateQueries({ queryKey: keys.evaluations(core) });
          }
          // A finished render left a run record that Export can save after Clear finished or restart.
          if (event.type === "job.changed" && event.job.role === "render" && event.job.state === "succeeded") {
            void queryClient.invalidateQueries({ queryKey: keys.renderRuns(core) });
          }
          break;
        case "queue.changed":
          patched.patchJobs((list) => ({ ...list, paused: event.paused }));
          break;
        case "jobs.cleared":
          patched.jobsCleared(event.ids);
          break;
        case "assistant.changed":
          patched.assistantChanged(event);
          break;
        case "assistant.entry":
          patched.assistantEntry(event);
          break;
        case "ui.command":
          applyUiCommand(event);
          break;
      }
    });
  }, [client, queryClient]);
}

/** Assistant, UI command and progress events of an opening that was replaced: too late to show. */
function fromRetiredOpening(core: CoreKey, event: CoreEvent): boolean {
  if (!("opening" in event) || event.opening === undefined) return false;
  switch (event.type) {
    case "assistant.changed":
    case "assistant.entry":
    case "assistant.record":
    case "ui.command":
    case "import.progress":
      return isRetiredOpening(core, event.opening);
    case "project.save_progress":
      return shouldIgnoreSaveProgress(isRetiredOpening(core, event.opening), event.active);
    default:
      return false;
  }
}

/**
 * Reads the open project again after the core refused a change made for another opening (409), and
 * what belongs to the opening with it. The refused action is not retried: the user acts again on what
 * is shown.
 */
function reconcileProject(queryClient: QueryClient, core: CoreKey): void {
  void queryClient.invalidateQueries({ queryKey: keys.project(core) });
  void queryClient.invalidateQueries({ queryKey: keys.settings(core) });
  void queryClient.invalidateQueries({ queryKey: keys.assistant(core) });
}

/** An assistant agent's request to show something; malformed requests are ignored. */
function applyUiCommand(event: Extract<CoreEvent, { type: "ui.command" }>): void {
  const action = uiAction(event);
  if (!action) return;
  const ui = useUi.getState();
  if (action.kind === "workspace") ui.setWorkspace(action.workspace, "app");
  else if (action.kind === "gap") ui.showGapForAssistant(action.gap);
  else ui.setCompareMode(action.mode);
}

/**
 * The assistant session: state, agent, transcript; kept current by `assistant.*` events. A read that
 * answers after newer state arrived (an event, a start answer) does not replace it (`newerStatus`).
 * The cached status carries the opening it belongs to (`ReadFor`): the one on screen when it was read, or
 * the one the last status event or start answer named. A status of another opening than the one on screen is not
 * shown (`data` is undefined until the read for this one answers H5). A read the opening changed
 * under is made again: otherwise the dock would stay at "Loading…".
 */
export function useAssistant() {
  const client = useCoreClient();
  const queryClient = useQueryClient();
  const core = coreKey(client);
  const key = keys.assistant(core);
  const opening = useShownOpening();
  const query = useQuery({
    queryKey: key,
    queryFn: () => patchedReadsOf(queryClient, core).readAssistant(() => call(client.api.GET("/assistant"))),
  });
  return { ...query, data: ifReadFor(query.data, opening) };
}

/** An untitled project with unsaved work that is not open. */
export type KeptUntitled = Schema<"KeptUntitledView">;

/**
 * The untitled projects with unsaved work that are not open, last changed first. Each opening reads
 * them again: opening, leaving or discarding a project is what changes them. Until that answer it is the
 * last list, which can still name the project now on screen (`keptUntitledQuery`).
 */
export function useKeptUntitled() {
  const client = useCoreClient();
  const opening = openingOf(useProject().data);
  const read = async () => (await call(client.api.GET("/project/untitled/kept"))).projects;
  return useQuery(keptUntitledQuery(keys.keptUntitled(coreKey(client)), opening, read));
}

/**
 * The open project's past assistant threads (app data), fetched each time the list is shown. Keyed by the
 * opening on screen, so the last project's list is never shown for the next one, not even until the
 * refetch answers.
 */
export function useAssistantThreads(enabled: boolean) {
  const client = useCoreClient();
  const opening = openingOf(useProject().data) ?? OPENING_NONE;
  return useQuery({
    queryKey: [...keys.assistantThreads(coreKey(client)), "of", opening],
    queryFn: () => call(client.api.GET("/assistant/threads")),
    enabled,
    staleTime: 0, // read again each time it is shown; `refetchOnMount` misses that, as it mounts disabled
  });
}

/** One past thread with its transcript, to read; keyed by the opening on screen like the list. */
export function useAssistantThread(id: string | null) {
  const client = useCoreClient();
  const opening = openingOf(useProject().data) ?? OPENING_NONE;
  return useQuery({
    queryKey: [...keys.assistantThread(coreKey(client), id ?? ""), "of", opening],
    queryFn: () => call(client.api.GET("/assistant/threads/{thread_id}", { params: { path: { thread_id: id ?? "" } } })),
    enabled: id !== null,
    staleTime: 0, // read again each time one is picked: it may have gone on since
  });
}

/**
 * Reads, when called, the project session and assistant thread on screen: an answer that must still
 * find them (a plan's Run as) checks them when it arrives.
 */
export function useShownAssistantScope(): () => { session: string | null; threadId: string | null; threadInstance: number | null } {
  const client = useCoreClient();
  const queryClient = useQueryClient();
  return () => {
    const core = coreKey(client);
    return {
      session: queryClient.getQueryData<ProjectView | null>(keys.project(core))?.session ?? null,
      threadId: queryClient.getQueryData<AssistantStatus>(keys.assistant(core))?.threadId ?? null,
      threadInstance: queryClient.getQueryData<AssistantStatus>(keys.assistant(core))?.threadInstance ?? null,
    };
  };
}

/**
 * The assistant controls (start, prompt, cancel, Stop, approval answers, options, thread delete) as mutations.
 * Each names the opening the user acted in (`opening`, captured from the rendered project), so the core
 * refuses one that outlived it (409) instead of applying it to the project open by then.
 */
export function useAssistantActions() {
  const client = useCoreClient();
  const queryClient = useQueryClient();
  const key = keys.assistant(coreKey(client));
  const shownOpening = () => openingOf(queryClient.getQueryData<ProjectView | null>(keys.project(coreKey(client))));
  return {
    start: useMutation({
      mutationKey: ASSISTANT_MUTATION,
      // The answer is for the opening the start was made in.
      mutationFn: async ({ opening, ...body }: InOpening<Schema<"AssistantStartRequest">>) => ({
        opening,
        status: await call(client.api.POST("/assistant/start", { body, ...inOpening(opening) })),
      }),
      onSuccess: ({ opening, status }) => {
        if (opening !== shownOpening()) {
          console.info("assistant: a start answered after a project switch; reading the status again");
          return queryClient.invalidateQueries({ queryKey: key });
        }
        queryClient.setQueryData<ReadFor<AssistantStatus>>(key, (cached) => newerStatus(cached, { ...status, readFor: opening }));
      },
    }),
    /** A message, sent with the opening it was written in. */
    prompt: useMutation({
      mutationKey: ASSISTANT_MUTATION,
      mutationFn: ({ opening, ...body }: InOpening<Schema<"AssistantPromptRequest">>) =>
        call(client.api.POST("/assistant/prompt", { body, ...inOpening(opening) })),
    }),
    cancel: useMutation({ mutationKey: ASSISTANT_MUTATION, mutationFn: ({ opening }: InOpening<object>) => call(client.api.POST("/assistant/cancel", inOpening(opening))) }),
    /**
     * Stop the thread `threadInstance` (null: the current one). The core answers 202 ("stopping") at once and
     * revokes the agent's authority; only the status event says when it stopped.
     */
    stop: useMutation({
      mutationKey: ASSISTANT_MUTATION,
      mutationFn: ({ threadInstance, opening }: InOpening<{ threadInstance: number | null }>) =>
        call(client.api.POST("/assistant/stop", { body: threadInstance === null ? {} : { threadInstance }, ...inOpening(opening) })),
    }),
    /** The answer names the card's thread instance: a card of another thread is refused (409 F1). */
    decide: useMutation({
      mutationKey: ASSISTANT_MUTATION,
      mutationFn: ({ id, threadInstance, allow, always = false, opening }: InOpening<{ id: string; threadInstance: number | undefined; allow: boolean; always?: boolean }>) =>
        call(client.api.POST("/assistant/approvals/{entry_id}", {
          params: { path: { entry_id: id } },
          body: { allow, always, ...(threadInstance === undefined ? {} : { threadInstance }) },
          ...inOpening(opening),
        })),
    }),
    deleteThread: useMutation({
      mutationKey: ASSISTANT_MUTATION,
      mutationFn: ({ id, opening }: InOpening<{ id: string }>) =>
        call(client.api.DELETE("/assistant/threads/{thread_id}", { params: { path: { thread_id: id } }, ...inOpening(opening) })),
      onSuccess: () => queryClient.invalidateQueries({ queryKey: keys.assistantThreads(coreKey(client)) }),
    }),
    option: useMutation({
      mutationKey: ASSISTANT_MUTATION,
      mutationFn: ({ id, value, opening }: InOpening<{ id: string; value: string }>) =>
        call(client.api.PUT("/assistant/options/{option_id}", { params: { path: { option_id: id } }, body: { value }, ...inOpening(opening) })),
    }),
  };
}

/**
 * The core's job queue for the open project: the jobs it lists with the project's `jobScope`,
 * and whether the queue is paused. Events of another project's jobs are in the cache but not here,
 * so the drawer, the Fill strip and the "unfinished" count of a switch see only this project's jobs.
 */
export function useJobs() {
  const client = useCoreClient();
  const queryClient = useQueryClient();
  const scope = useProject().data?.jobScope ?? null;
  const select = useCallback((list: JobList) => scopeJobs(list, scope), [scope]);
  return useQuery({
    queryKey: keys.jobs(coreKey(client)),
    queryFn: () => patchedReadsOf(queryClient, coreKey(client)).readJobs(() => call(client.api.GET("/jobs"))),
    select,
  });
}

/** Render run records of the open project, oldest first. */
export function useRenderRuns(folder: string | null) {
  const client = useCoreClient();
  return useQuery({
    queryKey: [...keys.renderRuns(coreKey(client)), folder],
    queryFn: () => call(client.api.GET("/runs", { params: { query: { role: "render" } } })),
    enabled: folder !== null,
  });
}

/** One job, and the opening the user acted on it in. */
export type JobRef = InOpening<{ id: string }>;

/**
 * Cancel, retry, pause, resume, clear. Each names the opening the user acted in; answers go straight into
 * the cached list, except that of clear, after which the list is read again.
 */
export function useJobActions() {
  const client = useCoreClient();
  const queryClient = useQueryClient();
  const key = keys.jobs(coreKey(client));
  const patch = (fn: (list: JobList) => JobList) => queryClient.setQueryData<JobList>(key, (list) => (list ? fn(list) : list));
  const answered = (jobs: readonly Job[]) => patchedReadsOf(queryClient, coreKey(client)).jobsAnswered(jobs);
  const put = (job: Job) => answered([job]);
  const path = ({ id, opening }: JobRef) => ({ params: { path: { job_id: id } }, ...inOpening(opening) });
  return {
    /** Puts the job that another request answered with, such as an export, into the list (`PatchedReads.jobsAnswered`). */
    jobAnswered: put,
    cancel: useMutation({ mutationFn: (job: JobRef) => call(client.api.POST("/jobs/{job_id}/cancel", path(job))), onSuccess: put }),
    retry: useMutation({ mutationFn: (job: JobRef) => call(client.api.POST("/jobs/{job_id}/retry", path(job))), onSuccess: put }),
    pause: useMutation({
      mutationFn: ({ opening }: InOpening<object>) => call(client.api.POST("/jobs/pause", inOpening(opening))),
      onSuccess: ({ paused }) => patch((l) => ({ ...l, paused })),
    }),
    resume: useMutation({
      mutationFn: ({ opening }: InOpening<object>) => call(client.api.POST("/jobs/resume", inOpening(opening))),
      onSuccess: ({ paused }) => patch((l) => ({ ...l, paused })),
    }),
    clear: useMutation({
      mutationFn: ({ opening }: InOpening<object>) => call(client.api.POST("/jobs/clear", inOpening(opening))),
      // How many jobs stayed (`keptUnsaved`) belongs to this answer, not to the list: the drawer reads it.
      // The `jobs.cleared` event removes the jobs. The list in this answer can be older than events the page already
      // has, so it is not stored: the jobs are read again, with the events that come meanwhile.
      onSuccess: () => void queryClient.invalidateQueries({ queryKey: key }),
    }),
    /** Runs the final of a succeeded preview: same seed, no agent round trip. */
    finalize: useMutation({ mutationFn: (job: JobRef) => call(client.api.POST("/jobs/{job_id}/finalize", { ...path(job), body: {} })), onSuccess: put }),
    /**
     * Save a finished job's results again after its run record or gap attachment failed: the
     * plugin does not run again. The gap's change arrives as a `project.changed` event; render runs are
     * read again so the Export panel finds the record.
     */
    saveAgain: useMutation({
      mutationFn: (job: JobRef) => call(client.api.POST("/jobs/{job_id}/save", path(job))),
      onSuccess: (job) => {
        put(job);
        void queryClient.invalidateQueries({ queryKey: keys.renderRuns(coreKey(client)) });
      },
    }),
    /** Batch cancel; `queuedOnly` is "stop after current". Answers with the cancelled jobs. */
    cancelMany: useMutation({
      mutationFn: ({ queuedOnly, opening }: InOpening<{ queuedOnly: boolean }>) =>
        call(client.api.POST("/jobs/cancel", { body: { queuedOnly }, ...inOpening(opening) })),
      onSuccess: ({ jobs }) => answered(jobs),
    }),
  };
}

/** Registered plugins and the ones that failed to load. */
export function usePlugins() {
  const client = useCoreClient();
  return useQuery({
    queryKey: keys.plugins(coreKey(client)),
    queryFn: () => call(client.api.GET("/plugins")),
  });
}

export type PluginHealth = Awaited<ReturnType<typeof fetchHealth>>;
const fetchHealth = (client: CoreClient, id: string) => call(client.api.GET("/plugins/{plugin_id}/health", { params: { path: { plugin_id: id } } }));

/**
 * Ask plugins whether they are healthy (all at once). Contacting a process or remote plugin also
 * updates whether the core can reach it, so the plugin list is read again afterwards.
 */
export function usePluginHealth() {
  const client = useCoreClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (ids: string[]): Promise<Record<string, PluginHealth>> =>
      Object.fromEntries(await Promise.all(ids.map(async (id) => [id, await fetchHealth(client, id)] as const))),
    onSettled: () => void queryClient.invalidateQueries({ queryKey: keys.plugins(coreKey(client)) }),
  });
}

export type WorkflowPackRead = Schema<"WorkflowPackRead">;
export type ProjectPluginTrustView = Schema<"ProjectPluginTrustView">;

/**
 * Active workflow pack and revision history for a workflow-editable plugin. Keyed by the opening on
 * screen, so a revision list read for one project is never offered as revert targets in the next (
 * review H4).
 */
export function useWorkflowPack(pluginId: string | null) {
  const client = useCoreClient();
  const opening = useShownOpening();
  return useQuery({
    queryKey: [...keys.workflow(coreKey(client), pluginId ?? ""), "of", opening],
    queryFn: () => call(client.api.GET("/plugins/{plugin_id}/workflow", { params: { path: { plugin_id: pluginId! } } })),
    enabled: pluginId !== null,
  });
}

/** Revert a workflow-editable plugin to a prior revision or to its base pack, in the opening it was chosen in. */
export function useRevertWorkflow() {
  const client = useCoreClient();
  const queryClient = useQueryClient();
  const core = coreKey(client);
  return useMutation({
    mutationFn: ({ pluginId, revisionId, opening }: InOpening<{ pluginId: string; revisionId: string | null }>) =>
      call(
        client.api.POST("/plugins/{plugin_id}/workflow/revert", {
          params: { path: { plugin_id: pluginId } },
          body: { revisionId },
          ...inOpening(opening),
        }),
      ),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: keys.plugins(core) });
      void queryClient.invalidateQueries({ queryKey: keys.workflows(core) });
      void queryClient.invalidateQueries({ queryKey: keys.pluginTrustAll(core) });
    },
  });
}

/** Inspect a project-local workflow pack's safety report and trust status. */
/** What the user confirms of a workflow pack; asked again at each opening of the dialog (`isFetchedAfterMount`). */
export function usePluginTrust(pluginId: string | null) {
  const client = useCoreClient();
  return useQuery({
    queryKey: keys.pluginTrust(coreKey(client), pluginId ?? ""),
    queryFn: () => call(client.api.GET("/plugins/{plugin_id}/trust", { params: { path: { plugin_id: pluginId! } } })),
    enabled: pluginId !== null,
    refetchOnMount: "always",
  });
}

/** Confirm trust for a project-local workflow pack using its shown hashes, in the opening it was shown in. */
export function useConfirmPluginTrust() {
  const client = useCoreClient();
  const queryClient = useQueryClient();
  const core = coreKey(client);
  return useMutation({
    mutationFn: ({ pluginId, workflowHash, mappingHash, opening }: InOpening<{ pluginId: string; workflowHash: string; mappingHash: string }>) =>
      call(
        client.api.POST("/plugins/{plugin_id}/trust", {
          params: { path: { plugin_id: pluginId } },
          body: { workflowHash, mappingHash },
          ...inOpening(opening),
        }),
      ),
    onSuccess: (view) => {
      queryClient.setQueryData(keys.pluginTrust(core, view.pluginId), view);
      void queryClient.invalidateQueries({ queryKey: keys.plugins(core) });
    },
  });
}

/** What the `onMutate` of a request answering with a project returns: the number it took when it went out. */
interface Started {
  seq: number;
}

/**
 * The `onMutate` and `onSuccess` handlers of every mutation that answers with a project:
 * `started` takes the request's number before it goes out, and each answer goes through `installProject`.
 * Without a number (no `onMutate`) an answer is installed only for the opening of the last transition.
 */
function projectAnswers(queryClient: QueryClient, core: CoreKey) {
  const install = (project: ProjectView | null, context: Started | undefined, what: string) =>
    installProject(queryClient, core, project, context?.seq ?? 0, what);
  return {
    started: (): Started => ({ seq: beginProjectRequest(core) }),
    /** An edit that answers with the project view. */
    doneProject: (project: ProjectView, _vars: unknown, context: Started | undefined) => install(project, context, "an edit's answer"),
    /** An edit that answers with the project view inside its result. */
    done: (result: { project: ProjectView }, _vars: unknown, context: Started | undefined) => install(result.project, context, "an edit's answer"),
    /** New, Open, Create and Close: the answer names the opening they installed (`null` after Close). */
    lifecycle: (project: ProjectView | null, context: Started | undefined) => install(project, context, "a lifecycle answer"),
  };
}

/** Build the timeline and edit its items (FR-14), in the opening the user acted in. Each answer carries the new project. */
export function useTimelineActions(folder: string) {
  const client = useCoreClient();
  const queryClient = useQueryClient();
  const core = coreKey(client);
  const { started, doneProject } = projectAnswers(queryClient, core);
  /**
   * A build the page asks for by itself, asked for again after a project switch the core refused it for. The core
   * replaces a timeline that is there. So a further try names the revision of a project shown without one: the core
   * refuses it when anything was saved since, and the next try looks again. It rejects with an `AbortError` when there
   * is nothing to build any more.
   */
  const buildAfterSwitch = (opening: string, stillUnbuilt: () => AbortSignal) => {
    let tried = false;
    return askAfterSwitch(queryClient, () => {
      if (!tried) {
        tried = true;
        return call(client.api.POST("/timeline/build", { body: { folder }, ...inOpening(opening) }));
      }
      const now = queryClient.getQueryData<ProjectView | null>(keys.project(core));
      if (now?.opening !== opening || now.project.timeline.length > 0 || now.project.cuts.length === 0) {
        throw new DOMException("there is no timeline to build any more", "AbortError");
      }
      return call(client.api.POST("/timeline/build", {
        body: { folder: now.folder },
        headers: { ...openingHeader(opening), [REVISION_HEADER]: String(now.revision) },
      }));
    }, stillUnbuilt);
  };
  return {
    build: useMutation({
      /** `stillUnbuilt`: only for a build the user did not ask for; its signal is aborted when that build is not wanted any more. */
      mutationFn: ({ opening, stillUnbuilt }: InOpening<{ stillUnbuilt?: () => AbortSignal }>) =>
        stillUnbuilt
          ? buildAfterSwitch(opening, stillUnbuilt)
          : call(client.api.POST("/timeline/build", { body: { folder }, ...inOpening(opening) })),
      onMutate: started,
      // The answer also lists the edits the rebuild dropped (`droppedEdits`); the cache keeps the project.
      onSuccess: ({ folder, project, untitled, hasContent, activeGaps, timelineOutOfDate, cutSoftLimit, session, opening, revision, jobScope, promptWrites, cutWork, undo, redo }, vars, context) =>
        doneProject({ folder, project, untitled, hasContent, activeGaps, timelineOutOfDate, cutSoftLimit, session, opening, revision, jobScope, promptWrites, cutWork, undo, redo }, vars, context),
    }),
    editItem: useMutation({
      mutationFn: ({ index, opening, ...body }: InOpening<{ index: number } & Omit<Schema<"TimelineItemEditRequest">, "folder">>) =>
        call(client.api.PUT("/timeline/items/{index}", { params: { path: { index } }, body: { folder, ...body }, ...inOpening(opening) })),
      onMutate: started,
      onSuccess: doneProject,
      // A refused edit (another window changed the timeline) shows the saved timeline again.
      onError: () => queryClient.invalidateQueries({ queryKey: keys.project(core) }),
    }),
    setGapDuration: useMutation({
      mutationFn: ({ after, before, durationFrames, opening }: InOpening<{ after: string; before: string; durationFrames: number }>) =>
        call(client.api.PUT("/gaps/{after}/{before}/duration", {
          params: { path: { after, before } },
          body: { folder, durationFrames },
          ...inOpening(opening),
        })),
      onMutate: started,
      onSuccess: doneProject,
      onError: () => queryClient.invalidateQueries({ queryKey: keys.project(core) }),
    }),
  };
}

/**
 * A change's variables with the opening it was made in (`X-Project-Opening`), captured from the rendered
 * project when the user acted and carried through every dialog, prompt and follow-up step.
 * Required: nothing fills it in when the request goes out, so a change that forgot it does not compile.
 */
export type InOpening<T> = T & { opening: string };

/** The header options for a captured opening. */
export function inOpening(opening: string): { headers: Record<string, string> } {
  return { headers: openingHeader(opening) };
}

/** Marks the removals, moves, Undos and Redos of the cuts, so that `useCutChanges` sees them on their way. */
const CUT_CHANGE = ["cut-change"];
/** Moves and removals reach the core in the order they were made. One that waits for its turn is on its way too. */
const CUT_ORDER = { id: "cut-order" };

/**
 * Whether a removal, move, Undo or Redo of the cuts is on its way: `underWay` as last drawn, and `isUnderWay` right now
 * for a page that shows `project`. There a change is over only when its answer is drawn: before, the page still shows
 * the step from before it.
 */
export function useCutChanges(): { underWay: boolean; isUnderWay: (project: ProjectView) => boolean } {
  const queryClient = useQueryClient();
  const core = coreKey(useCoreClient());
  const underWay = useIsMutating({ mutationKey: CUT_CHANGE }) > 0;
  const isUnderWay = (project: ProjectView) => {
    const now = queryClient.getQueryData<ProjectView | null>(keys.project(core));
    return queryClient.isMutating({ mutationKey: CUT_CHANGE }) > 0 || now?.undo?.step !== project.undo?.step || now?.redo?.step !== project.redo?.step;
  };
  return { underWay, isUnderWay };
}

/** Undo or Redo `step`, the next one of the cuts that the user saw. The core refuses it when it is not the next any more. */
export function useCutSteps() {
  const client = useCoreClient();
  const queryClient = useQueryClient();
  const core = coreKey(client);
  const { started, doneProject } = projectAnswers(queryClient, core);
  return useMutation({
    mutationKey: CUT_CHANGE,
    mutationFn: ({ command, step, opening }: InOpening<{ command: EditCommand; step: string }>) => {
      const request = { body: { step }, ...inOpening(opening) };
      return call(command === "undo" ? client.api.POST("/cuts/undo", request) : client.api.POST("/cuts/redo", request));
    },
    onMutate: started,
    onSuccess: doneProject,
    // Refused or not answered: the steps shown may be old.
    onError: () => queryClient.invalidateQueries({ queryKey: keys.project(core) }),
  });
}

/** Project and cut operations. Each answer carries the new project, which replaces the cached one. */
export function useProjectActions() {
  const client = useCoreClient();
  const queryClient = useQueryClient();
  const core = coreKey(client);
  // New, Open, Create, Close and every edit go through the same admission (`admitProject`).
  const { started, done, doneProject, lifecycle } = projectAnswers(queryClient, core);
  return {
    create: useMutation({
      mutationKey: SWITCH_MUTATION,
      mutationFn: ({ folder, opening }: InOpening<{ folder: string }>) =>
        call(client.api.POST("/project/create", { body: { folder }, ...inOpening(opening) })),
      onMutate: started,
      onSuccess: (project, _vars, context) => {
        useDiscardWarning.setState({ warning: null });
        lifecycle(project, context);
      },
    }),
    createUntitled: useMutation({
      mutationKey: SWITCH_MUTATION,
      /** `revision`: with `discardPrevious`, the revision of the untitled project the user confirmed discarding. */
      mutationFn: ({ opening, revision, ...body }: InOpening<Schema<"UntitledCreateRequest"> & { revision?: number }>) =>
        call(client.api.POST("/project/untitled", {
          ...(Object.keys(body).length > 0 && { body }),
          headers: { ...openingHeader(opening), ...(revision === undefined ? {} : { [REVISION_HEADER]: String(revision) }) },
        })),
      onMutate: started,
      onSuccess: (project, _vars, context) => {
        useDiscardWarning.setState({ warning: project.warning ?? null });
        lifecycle(project, context);
      },
    }),
    open: useMutation({
      mutationKey: SWITCH_MUTATION,
      mutationFn: ({ folder, opening }: InOpening<{ folder: string }>) =>
        call(client.api.POST("/project/open", { body: { folder }, ...inOpening(opening) })),
      onMutate: started,
      onSuccess: (project, _vars, context) => {
        useDiscardWarning.setState({ warning: null });
        lifecycle(project, context);
      },
    }),
    /**
     * Save as keeps the opening: the project moves, and what the UI holds for it (stars, typed
     * text, the export, the selection) stays whether the `project.changed` event or the answer comes
     * first. The answer replaces the project on screen like an edit's.
     */
    saveAs: useMutation({
      mutationFn: ({ opening, ...body }: InOpening<Schema<"SaveAsRequest">>) =>
        call(client.api.POST("/project/save-as", { body, ...inOpening(opening) })),
      onMutate: started,
      onSuccess: (project, vars, context) => {
        useDiscardWarning.setState({ warning: null });
        moveRememberedDestination(vars.folder, project.folder);
        doneProject(project, vars, context);
      },
    }),
    /** `revision`: the revision of an untitled project with content the user confirmed discarding. */
    close: useMutation({
      mutationKey: SWITCH_MUTATION,
      mutationFn: async ({ opening, revision }: InOpening<{ revision?: number }>) => {
        const { response } = await callWithResponse(
          client.api.POST("/project/close", {
            headers: { ...openingHeader(opening), ...(revision === undefined ? {} : { [REVISION_HEADER]: String(revision) }) },
          }),
        );
        return response.headers.get(PROJECT_WARNING_HEADER);
      },
      onMutate: started,
      onSuccess: (warning, _vars, context) => {
        useDiscardWarning.setState({ warning: warning ?? null });
        lifecycle(null, context);
      },
    }),
    importCuts: useMutation({
      mutationKey: LONG_EDIT_MUTATION,
      mutationFn: ({ opening, ...body }: InOpening<Schema<"ImportRequest">>) =>
        call(client.api.POST("/cuts/import", { body, ...inOpening(opening) })),
      onMutate: started,
      onSuccess: done,
    }),
    // Takes back an import, only while the project is still at the revision the import left it.
    undoImport: useMutation({
      mutationKey: LONG_EDIT_MUTATION,
      mutationFn: ({ revision, opening, ...body }: InOpening<Schema<"UndoImportRequest"> & { revision: number }>) =>
        call(client.api.POST("/cuts/import/undo", { body, headers: { ...openingHeader(opening), [REVISION_HEADER]: String(revision) } })),
      onMutate: started,
      onSuccess: doneProject,
    }),
    importStoryboard: useMutation({
      mutationKey: LONG_EDIT_MUTATION,
      mutationFn: ({ opening, ...body }: InOpening<Schema<"StoryboardImportRequest">>) =>
        call(client.api.POST("/cuts/import-storyboard", { body, ...inOpening(opening) })),
      onMutate: started,
      onSuccess: done,
    }),
    importPage: useMutation({
      mutationKey: LONG_EDIT_MUTATION,
      mutationFn: ({ opening, ...body }: InOpening<Schema<"PageImportRequest">>) =>
        call(client.api.POST("/pages/import", { body, ...inOpening(opening) })),
      onMutate: started,
      onSuccess: done,
    }),
    applyPageSegmentRun: useMutation({
      mutationKey: LONG_EDIT_MUTATION,
      /** `revision`: the revision whose cuts were found free of new work; the core refuses the write once there is a newer one. */
      mutationFn: ({ pageId, runId, revision, opening }: InOpening<{ pageId: string; runId: string; revision: number }>) =>
        call(client.api.POST("/pages/{page_id}/splits/from-run", {
          params: { path: { page_id: pageId } },
          body: { runId, apply: true },
          headers: { ...openingHeader(opening), [REVISION_HEADER]: String(revision) },
        })),
      onMutate: started,
      onSuccess: done,
    }),
    setPageSplits: useMutation({
      mutationKey: LONG_EDIT_MUTATION,
      mutationFn: ({ pageId, body, opening }: InOpening<{ pageId: string; body: Schema<"PageSplitsRequest"> }>) =>
        call(client.api.PUT("/pages/{page_id}/splits", { params: { path: { page_id: pageId } }, body, ...inOpening(opening) })),
      onMutate: started,
      onSuccess: done,
      // Read again before the caller hears of it, so the page shows the newer splits, steps and order and asks.
      onError: (error) => error instanceof CoreError && (error.type === SPLITS_CONFLICT || error.type === SPLITS_CUTS_CONFLICT)
        ? queryClient.invalidateQueries({ queryKey: keys.project(core) }) : undefined,
    }),
    move: useMutation({
      mutationKey: CUT_CHANGE,
      scope: CUT_ORDER,
      mutationFn: ({ opening, ...body }: InOpening<{ ids: string[]; index: number }>) => call(client.api.POST("/cuts/move", { body, ...inOpening(opening) })),
      // Show the new order at once; the core's answer replaces it (or the refetch restores it on failure).
      onMutate: async ({ ids, index, opening }) => {
        await queryClient.cancelQueries({ queryKey: keys.project(core) });
        const current = queryClient.getQueryData<ProjectView | null>(keys.project(core));
        const request = started();
        if (!current || current.opening !== opening) return request;
        const cuts = current.project.cuts;
        const moving = new Set(ids);
        const next = [
          ...cuts.slice(0, index).filter((c) => !moving.has(c.id)),
          ...cuts.filter((c) => moving.has(c.id)),
          ...cuts.slice(index).filter((c) => !moving.has(c.id)),
        ];
        const project = { ...current.project, cuts: next };
        const activeGaps = activeGapList({ project }).flatMap(({ gap, depth }) => (depth === 0 && gap ? [[gap.after, gap.before]] : []));
        queryClient.setQueryData(keys.project(core), { ...current, activeGaps, project });
        return request;
      },
      onSuccess: doneProject,
      onError: () => void queryClient.invalidateQueries({ queryKey: keys.project(core) }),
    }),
    remove: useMutation({
      mutationKey: CUT_CHANGE,
      scope: CUT_ORDER,
      mutationFn: ({ ids, opening }: InOpening<{ ids: string[] }>) => call(client.api.POST("/cuts/delete", { body: { ids }, ...inOpening(opening) })),
      onMutate: started,
      onSuccess: (view, vars, context) => {
        doneProject(view, vars, context);
        if (view.undo) useCutUndoState.setState({ removed: { step: view.undo.step, revision: view.revision } });
      },
    }),
    duplicate: useMutation({
      mutationFn: ({ ids, opening }: InOpening<{ ids: string[] }>) => call(client.api.POST("/cuts/duplicate", { body: { ids }, ...inOpening(opening) })),
      onMutate: started,
      onSuccess: done,
    }),
    setCutPreprocess: useMutation({
      mutationFn: ({ cutId, steps, opening }: InOpening<{ cutId: string; steps: PreprocessStepInput[] }>) =>
        call(client.api.PUT("/cuts/{cut_id}/preprocess", { params: { path: { cut_id: cutId } }, body: { steps }, ...inOpening(opening) })),
      onMutate: started,
      onSuccess: (view, vars, context) => {
        stepsSaved(vars.opening, vars.cutId);
        doneProject(view, vars, context);
      },
      onError: (error, { opening, cutId }) => stepsNotSaved(opening, cutId, error),
    }),
    runCutPreprocess: useMutation({
      mutationFn: ({ cutId, useCache = true, opening }: InOpening<{ cutId: string; useCache?: boolean }>) =>
        call(client.api.POST("/cuts/{cut_id}/preprocess/run", { params: { path: { cut_id: cutId } }, body: { useCache }, ...inOpening(opening) })),
      onMutate: started,
      onSuccess: ({ project, jobs }, vars, context) => {
        doneProject(project, vars, context);
        patchedReadsOf(queryClient, core).jobsAnswered(jobs);
      },
    }),
  };
}

/** The core's refusal of an intent save: a field of it was changed since the page read it, and nothing was written. */
export const INTENT_CONFLICT = "IntentConflictError";

/**
 * Gap prompt, chosen sequence, candidate discard, and gap job submission. Each names the
 * opening the user acted in.
 */
export function useGapActions() {
  const client = useCoreClient();
  const queryClient = useQueryClient();
  const core = coreKey(client);
  const { started, doneProject } = projectAnswers(queryClient, core);
  const gapPath = (after: string, before: string, opening: string) => ({ params: { path: { after, before } }, ...inOpening(opening) });
  return {
    setIntent: useMutation({
      mutationKey: INTENT_MUTATION,
      mutationFn: ({ after, before, opening, ...body }: InOpening<{ after: string; before: string } & Schema<"GapIntentRequest">>) =>
        call(client.api.PUT("/gaps/{after}/{before}/intent", { ...gapPath(after, before, opening), body })),
      onMutate: started,
      onSuccess: doneProject,
      // Read again before the caller hears of it, so that it can go by what is saved now.
      onError: (error) => error instanceof CoreError && error.type === INTENT_CONFLICT
        ? queryClient.invalidateQueries({ queryKey: keys.project(core) }) : undefined,
    }),
    acceptKey: useMutation({
      mutationFn: ({ after, before, path, timeFrames, opening }: InOpening<{ after: string; before: string; path: string; timeFrames: number }>) =>
        call(client.api.POST("/gaps/{after}/{before}/keys", { ...gapPath(after, before, opening), body: { path, timeFrames } })),
      onMutate: started,
      onSuccess: doneProject,
    }),
    /** Move an accepted key inside its parent gap (docs/plan.md §7 rule 3); the core refuses a move that breaks the order. */
    setKeyTime: useMutation({
      mutationFn: ({ keyId, timeFrames, opening }: InOpening<{ keyId: string; timeFrames: number }>) =>
        call(client.api.PUT("/keys/{key_id}/time", { params: { path: { key_id: keyId } }, body: { timeFrames }, ...inOpening(opening) })),
      onMutate: started,
      onSuccess: doneProject,
    }),
    setPrompt: useMutation({
      mutationKey: PROMPT_MUTATION,
      // Only the given texts are written; the core keeps the other one.
      mutationFn: ({ after, before, opening, ...body }: InOpening<{ after: string; before: string } & Schema<"GapPromptRequest">>) =>
        call(client.api.PUT("/gaps/{after}/{before}/prompt", { ...gapPath(after, before, opening), body })),
      onMutate: started,
      onSuccess: doneProject,
    }),
    /** The author's gap class; null clears it so a prompt plugin computes it again. */
    setGapClass: useMutation({
      mutationFn: ({ after, before, gapClass, opening }: InOpening<{ after: string; before: string; gapClass: GapClass | null }>) =>
        call(client.api.PUT("/gaps/{after}/{before}/class", { ...gapPath(after, before, opening), body: { gapClass } })),
      onMutate: started,
      onSuccess: doneProject,
    }),
    /** Fill the gap with a plain timeline transition instead of generated frames; null plays them again. */
    setTransition: useMutation({
      mutationFn: ({ after, before, transition, opening }: InOpening<{ after: string; before: string; transition: GapTransition | null }>) =>
        call(client.api.PUT("/gaps/{after}/{before}/transition", { ...gapPath(after, before, opening), body: { transition } })),
      onMutate: started,
      onSuccess: doneProject,
    }),
    setChosen: useMutation({
      mutationFn: ({ after, before, chosen, opening }: InOpening<{ after: string; before: string; chosen: string[] }>) =>
        call(client.api.PUT("/gaps/{after}/{before}/chosen", { ...gapPath(after, before, opening), body: { chosen } })),
      onMutate: started,
      onSuccess: doneProject,
    }),
    /** Fill the gap with a motion clip, or remove its clip with `path: null` (FR-15). */
    setClip: useMutation({
      mutationFn: ({ after, before, path, opening }: InOpening<{ after: string; before: string; path: string | null }>) =>
        call(client.api.PUT("/gaps/{after}/{before}/clip", { ...gapPath(after, before, opening), body: { path } })),
      onMutate: started,
      onSuccess: doneProject,
    }),
    /** Use an upscale output as the copy of the gap's clip that export plays, or drop it. */
    setClipUpscaled: useMutation({
      mutationFn: ({ after, before, path, opening }: InOpening<{ after: string; before: string; path: string | null }>) =>
        call(client.api.PUT("/gaps/{after}/{before}/clip/upscaled", { ...gapPath(after, before, opening), body: { path } })),
      onMutate: started,
      onSuccess: doneProject,
    }),
    discardCandidate: useMutation({
      mutationFn: ({ after, before, path, opening }: InOpening<{ after: string; before: string; path: string }>) =>
        call(client.api.POST("/gaps/{after}/{before}/candidates/discard", { ...gapPath(after, before, opening), body: { path } })),
      onMutate: started,
      onSuccess: doneProject,
    }),
    /** Store a mask drawn in the editor; the core returns its project path for `input.mask`. */
    uploadMask: useMutation({
      mutationFn: ({ after, before, png, opening }: InOpening<{ after: string; before: string; png: Blob }>) =>
        call(
          client.api.PUT("/gaps/{after}/{before}/mask", {
            ...gapPath(after, before, opening),
            // The one image the UI makes: sent once as the raw PNG body, never as JSON.
            body: png as unknown as string,
            bodySerializer: (body: unknown) => body as BodyInit,
            headers: { ...openingHeader(opening), "Content-Type": "image/png" },
          }),
        ),
    }),
    /** Submit a job in the opening the user acted in; a batch passes the opening captured before its loop. */
    submitJob: useMutation({
      mutationFn: ({ opening, ...body }: InOpening<JobRequestBody>) => call(client.api.POST("/jobs", { body, ...inOpening(opening) })),
      onSuccess: (job) => patchedReadsOf(queryClient, core).jobsAnswered([job]),
    }),
  };
}

/** Scores and comments of evaluate runs on a gap's candidates (FR-13); empty without a project. */
export function useGapEvaluations(after: string, before: string) {
  const client = useCoreClient();
  return useQuery({
    queryKey: keys.gapEvaluations(coreKey(client), after, before),
    queryFn: async () => {
      try {
        return (await call(client.api.GET("/gaps/{after}/{before}/evaluations", { params: { path: { after, before } } }))).evaluations;
      } catch (e) {
        if (e instanceof CoreError && e.type === "NoProjectOpenError") return [];
        throw e;
      }
    },
  });
}

/**
 * Remove unchosen candidate files after a confirmation, in the opening the user started it in: the preview
 * and the removal both name it, so a switch during the prompt refuses the removal.
 */
export function useCandidateCleanup(projectFolder: string) {
  const client = useCoreClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ opening }: InOpening<object>) => {
      const kept = useUi.getState().keptCandidates;
      const preview = await call(client.api.POST("/project/cleanup/preview", {
        body: { projectFolder, keep: [...kept] },
        ...inOpening(opening),
      }));
      if (useUi.getState().keptCandidates !== kept) {
        throw new Error("The project or kept candidates changed. Review cleanup again.");
      }
      if (preview.count === 0) return { message: "No unchosen candidate files to remove." };
      const files = preview.count === 1 ? "1 file" : `${preview.count} files`;
      const bytes = preview.totalBytes.toLocaleString();
      if (!window.confirm(
        `Permanently delete ${files} (${bytes} bytes) from unchosen candidates across this project? Chosen and starred candidates are kept. Stars last only for this session: candidates starred before a restart or a project switch are not protected.`,
      )) return null;

      const result = await call(client.api.POST("/project/cleanup", { body: { token: preview.token }, ...inOpening(opening) }));
      await queryClient.invalidateQueries({ queryKey: keys.project(coreKey(client)) });
      return {
        message: `Removed ${result.removedCount} candidate ${result.removedCount === 1 ? "file" : "files"}.`,
        failedPaths: result.failedPaths,
      };
    },
  });
}

/** Validates plugin settings against the plugin's Pydantic model in the core. */
export function useValidatePluginSettings() {
  const client = useCoreClient();
  return useMutation({
    mutationFn: ({ pluginId, values }: { pluginId: string; values: Record<string, Schema<"JsonValue">> }) =>
      call(client.api.POST("/plugins/{plugin_id}/settings/validate", { params: { path: { plugin_id: pluginId } }, body: values })),
  });
}

let settingMutationSeq = 0;
/** The core's mode choice revision an upgrade of the assistant mode must name. */
const MODE_REVISION_HEADER = "X-Assistant-Mode-Revision";
const latestSettingMutation = new Map<SettingKey, number>();
/**
 * Each setting's writes still on their way, as one promise of the mode revision they left the core at (null:
 * unknown, e.g. one failed). A write that must follow them waits for it.
 */
const settingWritesInFlight = new Map<SettingKey, Promise<number | null>>();

export interface SettingState {
  /** True while a write from this hook is in flight or waiting for initial settings to load. */
  pending: boolean;
  /** Error from the latest write, cleared when a newer write starts or succeeds. */
  error: Error | null;
}

/**
 * A UI preference stored in the core's app settings (rule 7: never web storage).
 *
 * `sessionScoped` (the assistant mode): the value is a choice for one project session. It is shown only
 * when it was read (or chosen) in the session on screen, and is the fallback (the safe value) until that
 * session's settings arrive. Each write names the core's mode choice revision when it goes out
 * (`X-Assistant-Mode-Revision`). `waitsForEarlier(value)`: that value waits until this setting's earlier
 * writes are answered, so it names the revision they made (the assistant's Auto and Accept edits, which the
 * core refuses when a choice was made since); other values go out at once (a Manual is never held up).
 *
 * Every other setting is written in the order it was chosen (`writeSettingInOrder`), so the last choice is
 * the one kept. The value shows at once all the same.
 */
export function useSetting<T>(
  key: string,
  fallback: T,
  valid: (v: unknown) => v is T,
  { sessionScoped = false, waitsForEarlier }: { sessionScoped?: boolean; waitsForEarlier?: (value: T) => boolean } = {},
): [T, (value: T, origin?: string | null) => Promise<boolean>, SettingState] {
  const client = useCoreClient();
  const queryClient = useQueryClient();
  const settings = useSettings();
  const session = useProject().data?.session ?? null;
  const queryKey = keys.settings(coreKey(client));
  const settingKey = settingKeyOf(coreKey(client), key);
  const [pending, setPending] = useState<{ key: string; token: number; value: T; session: string | null } | null>(null);
  const [errorState, setErrorState] = useState<{ key: string; error: Error } | null>(null);

  // A session-scoped write shows ahead of the core's answer only in the project session it was made in.
  const activePending = pending?.key === settingKey && (!sessionScoped || pending.session === session) ? pending : null;
  const stored = (sessionScoped ? ifReadFor(settings.data, session) : settings.data)?.values[key];
  const value = activePending ? activePending.value : (valid(stored) ? stored : fallback);
  const error = errorState?.key === settingKey ? errorState.error : null;

  // The session of the project on screen when a write starts: an answer that arrives after a project switch
  // is not written over what the core has said since (e.g. the assistant mode it reset to manual).
  const shownSession = () => queryClient.getQueryData<ProjectView | null>(keys.project(coreKey(client)))?.session ?? null;
  const write = useMutation({
    // Sent with the session it was made in, not the one on screen when it goes out.
    // `revision`: the mode revision this choice was made at (bound to the user's click).
    mutationFn: async ({ value: v, session: origin, revision: at }: { value: T; token: number; session: string | null; revision: number | null }) => {
      const revision = sessionScoped && at !== null ? { [MODE_REVISION_HEADER]: String(at) } : {};
      const view = await call(client.api.PUT("/settings/values/{key}", {
        params: { path: { key } },
        body: v as never,
        headers: { ...openingHeader(origin), ...revision },
      }));
      // The revision this write made: a later upgrade names it (only ever moves forward).
      queryClient.setQueryData<ReadFor<SettingsView>>(queryKey, (s) =>
        s && view.assistantModeRevision > s.assistantModeRevision ? { ...s, assistantModeRevision: view.assistantModeRevision } : s,
      );
      return view;
    },
    onMutate: ({ value: v, token, session: origin }) =>
      beforeSettingWrite<SettingsView>({
        queryClient,
        queryKey,
        key,
        settingKey,
        value: v,
        origin,
        sessionScoped,
        isLatest: () => latestSettingMutation.get(settingKey) === token,
        shownSession,
        onCancelRead: (when) => console.info(`settings: cancelled an in-flight read ${when} writing ${key}`),
      }),
    onSuccess: (view, { value: v, token, session: origin }, context) =>
      afterSettingWrite<SettingsView>({
        queryClient,
        queryKey,
        key,
        settingKey,
        view,
        value: v,
        origin,
        sessionScoped,
        isLatest: () => latestSettingMutation.get(settingKey) === token,
        shownSession,
        onCancelRead: (when) => console.info(`settings: cancelled an in-flight read ${when} writing ${key}`),
        context,
        clearPending: () => setPending((p) => (p?.token === token ? null : p)),
        clearError: () => setErrorState(null),
      }),
    onError: (err, { token, session: origin }, context) =>
      onSettingWriteError<SettingsView>({
        queryClient,
        queryKey,
        key,
        settingKey,
        error: err,
        origin,
        sessionScoped,
        isLatest: () => latestSettingMutation.get(settingKey) === token,
        shownSession,
        context,
        clearPending: () => setPending((p) => (p?.token === token ? null : p)),
        setError: (e) => setErrorState({ key: settingKey, error: e }),
      }),
  });

  /**
   * `origin`: the project session the value was chosen in, when the caller captured it (default: now).
   * Resolves once the core has answered: true when it took the value (never rejects).
   *
   * A session-scoped choice names the mode revision of the user's click. One that waits for earlier
   * writes (`waitsForEarlier`) then names the revision of those writes' own receipts, and only if nothing
   * else happened meanwhile: a later click on this setting, or a choice the core reported since (another
   * client's Manual, via events), aborts it without sending (resolves false).
   */
  const setValue = (v: T, origin: string | null = shownSession()): Promise<boolean> => {
    const token = ++settingMutationSeq;
    latestSettingMutation.set(settingKey, token);
    setPending({ key: settingKey, token, value: v, session: origin });
    setErrorState(null);
    if (!sessionScoped) {
      if (settingWriteWaits(settingKey)) {
        console.info(`settings: a ${key} write waits for the one before it`);
        showSetting<SettingsView>({ queryClient, queryKey, key, settingKey }, v); // `onMutate` would do it only when the write goes out
      }
      return writeSettingInOrder(settingKey, () => write.mutateAsync({ value: v, token, session: origin, revision: null })).then(
        () => true,
        () => false, // `onError` shows why
      );
    }
    const core = coreKey(client);
    const clicked = modeRevision(queryClient, core);
    const earlier = settingWritesInFlight.get(settingKey) ?? Promise.resolve(clicked);
    // Resolves to this write's own receipt revision (`assistantModeReceipt`, read where the core took the
    // choice: never another client's later one; null when it changed nothing); rejects when not taken.
    const send = (revision: number | null): Promise<number | null> =>
      write.mutateAsync({ value: v, token, session: origin, revision }).then((view) => {
        const receipt = view.assistantModeReceipt?.revision ?? null;
        if (receipt === null) throw new Error("the core accepted the choice without taking it");
        return receipt;
      });
    const abort = (why: string) => {
      console.info(`settings: a queued ${key} write was not sent (${why})`);
      setPending((p) => (p?.token === token ? null : p));
    };
    let taken: Promise<boolean>;
    let after: Promise<number | null>;
    if (waitsForEarlier?.(v)) {
      const outcome = earlier.then(async (answered): Promise<{ taken: boolean; revision: number | null }> => {
        if (latestSettingMutation.get(settingKey) !== token) {
          abort("a later choice superseded it");
          return { taken: false, revision: answered };
        }
        const expected = answered ?? clicked;
        if (modeRevision(queryClient, core) > expected) {
          abort("a choice was made since");
          return { taken: false, revision: answered };
        }
        return send(expected).then(
          (revision) => ({ taken: true, revision }),
          () => ({ taken: false, revision: null }),
        );
      });
      taken = outcome.then((o) => o.taken);
      after = outcome.then((o) => o.revision);
    } else {
      const own = send(clicked).then(
        (revision) => ({ taken: true, revision }),
        () => ({ taken: false, revision: null }),
      );
      taken = own.then((o) => o.taken);
      after = Promise.all([earlier, own]).then(([e, o]) => (o.revision === null ? null : Math.max(e ?? o.revision, o.revision)));
      // (A queued upgrade after this one then still checks the cache: an answer or event showing a later
      // revision than these receipts means someone else chose since, and it is dropped.)
    }
    settingWritesInFlight.set(settingKey, after);
    void after.then(() => {
      if (settingWritesInFlight.get(settingKey) === after) settingWritesInFlight.delete(settingKey);
    });
    return taken;
  };

  return [value, setValue, { pending: activePending !== null, error }];
}

/** Connection settings: non-secret values, and only the status of each secret. */
export function useConnections() {
  const client = useCoreClient();
  return useQuery({
    queryKey: keys.connections(coreKey(client)),
    queryFn: () => call(client.api.GET("/connections")),
  });
}

/** Saves non-secret connection values; the answer goes into the cache. Secrets go through the shell. */
export function useConnectionsUpdate() {
  const client = useCoreClient();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: Schema<"ConnectionsUpdate">) => call(client.api.PUT("/connections", { body })),
    onSuccess: (view) => {
      queryClient.setQueryData(keys.connections(coreKey(client)), view);
      // A changed value can make a plugin available or not.
      void queryClient.invalidateQueries({ queryKey: keys.plugins(coreKey(client)) });
    },
  });
}

/**
 * Writes several app settings, one after another until one is refused (`null` deletes a key, so it reads as its
 * fallback again): the default plugins. Each follows the rules of `useSetting` (order, late reads, refusal), but
 * is shown only once the core has it, so a workspace never starts with a plugin that was not saved.
 */
export function useSettingsWrite() {
  const client = useCoreClient();
  const queryClient = useQueryClient();
  const core = coreKey(client);
  const queryKey = keys.settings(core);
  return useMutation({
    mutationFn: async (changes: ReadonlyArray<[string, Schema<"JsonValue"> | null]>) => {
      for (const [key, value] of changes) {
        const path = { params: { path: { key } } };
        const settingKey = settingKeyOf(core, key);
        const token = ++settingMutationSeq;
        latestSettingMutation.set(settingKey, token);
        const params = {
          queryClient,
          queryKey,
          key,
          settingKey,
          value: value ?? undefined,
          origin: null,
          sessionScoped: false,
          isLatest: () => latestSettingMutation.get(settingKey) === token,
          shownSession: () => null,
          onCancelRead: (when: "before" | "after") => console.info(`settings: cancelled an in-flight read ${when} writing ${key}`),
        };
        await writeSettingInOrder(settingKey, () =>
          writeSettingShownWhenTaken<SettingsView>(params, () =>
            value === null
              ? call(client.api.DELETE("/settings/values/{key}", path))
              : call(client.api.PUT("/settings/values/{key}", { ...path, body: value as never })),
          ),
        );
      }
    },
    // Another client's choice may have been read before the last answer came, which then replaced it.
    onSuccess: () => void queryClient.invalidateQueries({ queryKey }),
  });
}
