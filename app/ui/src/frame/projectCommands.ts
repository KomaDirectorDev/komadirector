import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useEffectEvent, useRef, useState } from "react";
import { type RenderedProject, getShell } from "../shell/index.ts";
import { uiLog } from "../shell/log.ts";
import { CoreError } from "@komadirector/core-client";
import { useCoreClient } from "../core/CoreContext.tsx";
import { coreKey } from "../core/coreLaunch.ts";
import { type ProjectView, keys, useJobs, useOpeningNow, useProject, useProjectActions } from "../core/queries.ts";
import { OPENING_UNKNOWN, openingOf } from "../core/projectScope.ts";
import { settingWritesAnswered, settingWritesPending } from "../core/settingWrites.ts";
import { isUnsaved } from "../jobs/model.ts";
import type { UntitledPromptReason } from "./CloseUntitledDialog.tsx";
import { type CloseAgreed, agreeToCancel, agreementFor, stillUnfinished, unfinishedIds } from "./jobsQuestion.ts";
import { saveAsWithJobs } from "./saveAsJobs.ts";
import { beginLocalSaveAs, endLocalSaveAs, useSaveAsState } from "./saveAsState.ts";
import { type DraftSave, draftSnapshot, draftsChangedSince, draftsToSave } from "../state/projectDrafts.ts";
import { type ViewMove, type WorkspaceSwitch, guardWorkspace, useUi } from "../state/ui.ts";
import { activeGapList, resolveActiveGap, resolveShownGap } from "../workspaces/fill/model.ts";
import { CLOSE_HELD_LOG, type Told, askAgainText, closeHeldBy, keepsProject, useLeaving, wouldLose } from "./leaving.ts";
import { type CommandWork, type NotRunReason, type OpeningCommand, type ProjectCommand, whyNotRun } from "./notRun.ts";
import { type LeaveLimits, SAVE_NO_ANSWER, type SaveNotice, type SaveOutcome, saveReport, settleProjectEdits, unappliedLabels } from "./saveCheck.ts";
import { SAVE_BLOCKED, saveCommands } from "./saveCommands.ts";

const log = uiLog("frame/projectCommands");

/** How long closing waits for settings on their way, and after Save as for the list of jobs. The 5 s for typed text come after it, and the shell gives up on the page after 10 s. */
const SETTINGS_AT_CLOSE_MS = 3_000;

/** What a project switch would do to unfinished jobs: the core cancels them all. */
export type SwitchKind = "new" | "open" | "close";
/** What else cancels every unfinished job, and so asks the same question: ending the app and Restart core. */
export type JobsQuestionKind = SwitchKind | "quit" | "restart";
/** What waits for the answer of the running-jobs confirmation dialog. */
export interface PendingSwitch {
  kind: JobsQuestionKind;
  /** Those of the jobs asked about that are still queued or running: 0 once all have ended while it is up. */
  jobs: number;
  /** Asked again: jobs started after the user agreed to cancel the others, and nothing was cancelled or saved. */
  changed?: boolean;
}

/** How Restart core ended: `stopped`, the notice says what is not saved or applied; `kept`, the user went back. */
export type RestartOutcome = "restarted" | "stopped" | "kept";

/** An untitled project the user made something in: closing, replacing, or quitting asks first. */
export function hasUnsavedWork(project: ProjectView | null | undefined): boolean {
  return !!project?.untitled && project.hasContent;
}

/** The project on screen as the shell compares it before it asks about closing. */
export function renderedProject(project: ProjectView | null | undefined): RenderedProject {
  if (!project) return null;
  return { opening: project.opening, folder: project.folder, revision: project.revision, unsaved: hasUnsavedWork(project) };
}

/**
 * The untitled project a Save as / Don't save / Cancel question is about, taken when it was asked:
 * the answer acts on this opening and folder only, and Don't save names `revision`, the state the
 * user saw, so the core refuses to discard work added since.
 */
export interface UntitledSnapshot {
  opening: string;
  folder: string;
  revision: number;
}

/** The question about an untitled project, and what is on screen that no answer to it saves. */
export interface UntitledQuestion {
  reason: UntitledPromptReason;
  unapplied: string[];
}

/** What New, Open and Close are called in a notice. */
const SWITCH_LABEL: Record<SwitchKind, string> = { new: "New", open: "Open", close: "Close" };

/** How long "Saved." stays on screen. */
const SAVED_NOTICE_MS = 4_000;

/** The snapshot of `project` if it is the untitled project with content of the opening `opening`. */
export function untitledSnapshot(project: ProjectView | null | undefined, opening: string): UntitledSnapshot | null {
  if (!hasUnsavedWork(project) || !project || project.opening !== opening) return null;
  return { opening: project.opening, folder: project.folder, revision: project.revision };
}

/** Said after Save as in a New, Close or close question, before what is not in the copy. */
const SAVED_TO_FOLDER = "The project was saved to its new folder.";

/** What the user is told when a question or a dialog went stale and nothing was done. */
export const STALE_QUESTION = "The open project changed while this was asked. Nothing was saved or discarded.";

/** Whether the question about `snapshot` still matches what is shown: the same opening and folder. */
export function snapshotIsShown(snapshot: UntitledSnapshot, project: ProjectView | null | undefined): boolean {
  return !!project && project.opening === snapshot.opening && project.folder === snapshot.folder;
}

/**
 * Project lifecycle commands (New, Open, Save as, Close) with guards for running jobs,
 * unsaved untitled projects, and a notice when Open/Recent shelves an untitled project.
 *
 * Each command captures the project opening on screen when the user acts, before any dialog or prompt,
 * and sends it with the request. If another opening was installed meanwhile (another window, a
 * core restart), the core refuses the command (409) and the UI reads the open project again: a late
 * Close or New never acts on a project the user did not choose it for.
 */
export function useProjectCommands() {
  const actions = useProjectActions();
  const projectQuery = useProject();
  const project = projectQuery.data ?? null;
  const projectRef = useRef(project);
  projectRef.current = project;
  const shell = getShell();
  const client = useCoreClient();
  const queryClient = useQueryClient();
  const openingNow = useOpeningNow();
  const [error, setError] = useState<string | null>(null);
  /** The answer to Save, or why Save or Save as could not run. Shown until the next command or project. */
  const [given, setGiven] = useState<{ notice: SaveNotice; opening: string | undefined; untitled: boolean | undefined } | null>(null);
  /**
   * A notice is about one project in one state: another one, or an untitled one that was saved, has other
   * answers. Save as names the saved project before it is drawn, so its notice shows once it is.
   */
  const notice = given && given.opening === project?.opening && given.untitled === project?.untitled ? given.notice : null;
  /** The notice set last, before it is drawn: asking again counts only while its reason is up (leaving.ts). */
  const shownNotice = useRef<SaveNotice | null>(null);
  function setNotice(next: SaveNotice | null, about: { opening: string; untitled: boolean } | null = projectRef.current): void {
    shownNotice.current = next;
    setGiven(next && { notice: next, opening: about?.opening, untitled: about?.untitled });
  }
  /**
   * What the user is told about a command that was not run. Apart from `notice`: the command under way
   * may show another project a moment later, and this has to outlast that. Shown until dismissed or the next command.
   */
  const [notRun, setNotRun] = useState<string | null>(null);
  /** Close or New was asked for an untitled project with content: the Save as / Don't save / Cancel prompt is open. */
  const [confirmingUntitled, setConfirmingUntitled] = useState<UntitledQuestion | null>(null);
  /** Folder of an untitled project with content that Open/Recent shelved in app data. */
  const [shelvedUntitled, setShelvedUntitled] = useState<string | null>(null);
  /** Kept untitled projects whose notice the user dismissed; in memory, so a new start shows it again. */
  const [dismissedKept, setDismissedKept] = useState<string[]>([]);
  const jobsQuery = useJobs();
  const jobsRef = useRef(jobsQuery.data?.jobs);
  jobsRef.current = jobsQuery.data?.jobs;
  /** A switch held back because it would cancel jobs: the "Cancel jobs and continue?" prompt is open. */
  const [question, setQuestion] = useState<(Omit<PendingSwitch, "jobs"> & { ids: readonly string[] }) | null>(null);
  /** The question as it is drawn. A job that ends while it is up no longer counts. */
  const pendingSwitch: PendingSwitch | null = question && {
    kind: question.kind,
    jobs: stillUnfinished(question.ids, jobsQuery.data?.jobs),
    ...(question.changed && { changed: true }),
  };
  /** Carries out the answer to that prompt. */
  const continuation = useRef<((proceed: boolean) => void) | null>(null);
  /** The untitled project the prompt was opened for: its answer acts on that one only. */
  const untitledOrigin = useRef<UntitledSnapshot | null>(null);
  /** The jobs the user agreed to cancel before that prompt: its Save as cancels these and no others. */
  const untitledJobs = useRef<readonly string[]>([]);
  /** The opening on screen now: what a command started now is for (`unknown` before the first read). */
  const shownOpening = () => openingOf(projectRef.current) ?? OPENING_UNKNOWN;
  /** The ids of the queued and running jobs as the events left them; it can be ahead of what is drawn. */
  const shownUnfinished = () => unfinishedIds(jobsRef.current);
  /**
   * Asks about the jobs under way before `kind` cancels them, again for those that start while the question is up
   * (`agreeToCancel`). Answers the ids agreed to, or null when the user went back. Once another project is shown it
   * asks no more: its jobs are not the ones `kind` was chosen for, and what follows finds the command stale.
   */
  function confirmJobs(kind: SwitchKind | "restart", opening: string): Promise<readonly string[] | null> {
    return agreeToCancel(
      () => (shownOpening() === opening ? shownUnfinished() : []),
      (ids, changed) => {
        console.info(`project: ${kind} paused for ${ids.length} unfinished job(s)${changed ? ", some started since" : ""}`);
        return askJobs(kind, ids, changed);
      },
    );
  }
  /** New, Open and Close cancel every unfinished job in the core, so they ask first. `next` gets the ids agreed to. */
  function afterJobs(kind: SwitchKind, opening: string, next: (jobs: readonly string[]) => Promise<void>): Promise<void> {
    // The latest list: the command may have waited for typed text since it was asked.
    if (shownUnfinished().length === 0) return next([]);
    // Not waited for: the command is over until the question is answered.
    void confirmJobs(kind, opening).then((jobs) => (jobs ? next(jobs) : undefined));
    return Promise.resolve();
  }
  /**
   * The question about the jobs `ids`, answered to the caller. `changed`: jobs started since the user was asked before,
   * as in a Save as the core refused for them. One question at a time: another one still up is answered with
   * Go back.
   */
  function askJobs(kind: JobsQuestionKind, ids: readonly string[], changed: boolean): Promise<boolean> {
    continuation.current?.(false);
    return new Promise((resolve) => {
      continuation.current = resolve;
      setQuestion({ kind, ids, changed });
    });
  }
  /** The command under way. */
  const running = useRef<CommandWork | null>(null);
  /** The last command that replaced the open project. */
  const lastSwitch = useRef<CommandWork | null>(null);
  /** The log's record of a command that is not run. Never with a project name or path. */
  function logNotRun(command: OpeningCommand, reason: NotRunReason): void {
    log.info("project.command-not-run", { command, reason });
  }
  /** `command` was for a project that is no longer shown: nothing was done; the user is told and the log says so. */
  function dropStale(command: ProjectCommand): void {
    logNotRun(command, "project-changed");
    setError(STALE_QUESTION);
  }
  /** `asked` is not run, now or later: the log says why, and the user too unless it is being done already. */
  function refuse(asked: CommandWork): void {
    const { reason, text } = whyNotRun(asked, {
      running: running.current,
      last: lastSwitch.current,
      saving: useSaveAsState.getState().saving,
    });
    logNotRun(asked.command, reason);
    if (text !== null) setNotRun(text);
  }
  /** `running` for what is drawn: Save and Save as are off while a command is under way. */
  const [busy, setBusy] = useState(false);
  async function run(label: string, work: CommandWork, action: () => Promise<void>): Promise<void> {
    if (running.current) return refuse(work);
    running.current = work;
    setBusy(true);
    setNotRun(null);
    setError(null);
    setNotice(null);
    console.info(`project: ${label} started`);
    try {
      await action();
      console.info(`project: ${label} finished`);
    } catch (reason) {
      const message = reason instanceof Error ? reason.message : String(reason);
      // The message can quote paths or a server's reply: by default the log keeps the kind of error
      // only; the message is written in diagnostic mode.
      log.warning("project.command-failed", { error: reason, message: `${label}: ${message}` });
      setError(message);
    } finally {
      if (openingOf(latestProject()) !== work.opening) lastSwitch.current = running.current;
      running.current = null;
      setBusy(false);
    }
  }
  const saving = useSaveAsState((s) => s.saving);
  /** Save is waiting for the edits on their way: New, Open and Close still work meanwhile. */
  const checking = useRef(false);
  const [checkingShown, setCheckingShown] = useState(false);
  /** A question about a switch is on screen: the project may be replaced by its answer. */
  const asking = question !== null || confirmingUntitled !== null;
  /** What Save and Save as may do, for the top bar and the shell's menu. */
  const saveState = saveCommands({ project: projectQuery.data, saving: saving || checkingShown, switching: busy || asking });
  /**
   * Whether `command` can run now. A shortcut, or a click made before the button or menu item was drawn
   * disabled, can still ask for one that cannot: the user is told why instead of nothing happening.
   */
  function mayRun(command: "save" | "saveAs"): boolean {
    const reason = saveCommands({
      project: projectQuery.data === undefined ? undefined : projectRef.current,
      saving: useSaveAsState.getState().saving || checking.current,
      switching: running.current !== null || asking,
    })[command];
    if (reason === null) return true;
    const asked: CommandWork = { command: `project.${command}`, opening: shownOpening() };
    if (reason === SAVE_BLOCKED.switching && running.current) {
      refuse(asked);
      return false;
    }
    if (reason === SAVE_BLOCKED.saving || reason === SAVE_BLOCKED.switching) {
      // Said below by `reason` instead of `refuse`, but logged like it. With nothing under way a question is shown.
      const underWay = running.current ?? (checking.current ? { command: "project.save", opening: asked.opening } : null);
      logNotRun(asked.command, underWay ? whyNotRun(asked, { running: underWay, last: null, saving: true }).reason : "busy");
    }
    console.info(`project: ${command} is not available: ${reason}`);
    setNotice({ kind: "info", text: reason });
    return false;
  }
  /** Jobs whose results could not be saved: the latest as the events left them; a list never read is read now, not guessed. */
  async function unsavedJobs(): Promise<number> {
    const jobs = jobsRef.current ?? (await jobsQuery.refetch({ throwOnError: true })).data?.jobs ?? [];
    return jobs.filter(isUnsaved).length;
  }
  /** The jobs whose results could not be saved, as the events left them: a switch or a quit would lose them. */
  const unsavedResults = () => (jobsRef.current ?? []).filter(isUnsaved).map((job) => job.id);
  /**
   * Reads the list of jobs again after Save as, before what is not saved is named or the page answers a close: the
   * event of a job that ended while the core saved may not be here yet. Without an answer in time the list stays as
   * it is; closing never waits longer. Answers whether the core listed them.
   */
  async function jobsReadAgain(): Promise<boolean> {
    let timer: ReturnType<typeof setTimeout> | undefined;
    const late = new Promise<null>((resolve) => (timer = setTimeout(() => resolve(null), SETTINGS_AT_CLOSE_MS)));
    const read = await Promise.race([jobsQuery.refetch(), late]).finally(() => clearTimeout(timer));
    if (read?.isSuccess) {
      jobsRef.current = read.data.jobs; // not drawn yet
      return true;
    }
    console.info("project: going by the jobs known so far, the core did not list them in time");
    return false;
  }
  /** The ids of the queued and running jobs, read from the core now. */
  async function unfinishedJobs(): Promise<string[]> {
    const { data } = await jobsQuery.refetch({ throwOnError: true });
    return unfinishedIds(data?.jobs);
  }
  /** Calls `changed` whenever the project on screen may be another one, before that is drawn. */
  function onProjectQuery(changed: () => void): () => void {
    const hash = JSON.stringify(keys.project(coreKey(client)));
    return queryClient.getQueryCache().subscribe((event) => {
      if (event.query.queryHash === hash) changed();
    });
  }
  /** Saves what is typed and waits for the edits of `opening` on their way (`settleProjectEdits`). */
  function settleEdits(opening: string, limits?: LeaveLimits): Promise<SaveOutcome> {
    return settleProjectEdits({
      mutations: queryClient.getMutationCache(),
      opening,
      openingNow,
      onOpeningChange: onProjectQuery,
    }, limits);
  }
  /**
   * Everything that takes what is on screen away goes through `leave`: it saves what is typed first and
   * stops once, naming what would be lost.
   */
  const { leave, waiting, stoppedBy, resultsChanged, clearWhenSettled } = useLeaving({
    settle: (opening, timeoutMs) => settleEdits(opening, { timeoutMs }),
    shownOpening,
    setNotice: (next, about) => setNotice(next, about),
    shownNotice: () => shownNotice.current,
    onStale: (kind) => {
      if (kind === "quit" || kind === "restart") setError(STALE_QUESTION); // not a project command
      else if (!keepsProject(kind)) dropStale(`project.${kind}`);
    },
  });
  const onJobs = useEffectEvent(resultsChanged);
  useEffect(() => onJobs(), [jobsQuery.data]);
  /** The project as the last answer left it, which may not be drawn yet. */
  const latestProject = () => queryClient.getQueryData<ProjectView | null>(keys.project(coreKey(client))) ?? null;
  /** What the user gave up when `leave` let the last New, Open or Close go on. */
  const givenUp = useRef<Told | null>(null);
  /** Ends the watch of the last `replaceProject`, if the project it replaces is still shown. */
  const endWatch = useRef<() => void>(() => {});
  /** Where a New, Open or Close leads, to tell the same command from another (`LeaveRequest.to`). */
  const destination = (kind: SwitchKind, folder?: string) => (folder === undefined ? kind : `${kind}:${folder}`);
  /**
   * Sends `change`, the request that replaces the project of `opening`. A question or the folder dialog may have
   * been up since `leave` let the command go on, so what was typed meanwhile is saved now, or stops the command.
   * What is typed after that, while the core works, cannot be saved any more: the core takes no edit of a project
   * it closed, and the text must not reach the next one. The user is told what it was once the other project shows.
   */
  function replaceProject(kind: SwitchKind, opening: string, change: () => Promise<void>, folder?: string): Promise<void> {
    return leave({
      kind,
      to: destination(kind, folder),
      byUser: true,
      givenUp: givenUp.current,
      results: unsavedResults, // a job can have ended without saving its results while a question was up
      go: async () => {
        const sent = draftSnapshot();
        endWatch.current();
        // The project on screen changes before its fields are taken away, so the drafts are still known here. That
        // can be after the core's answer: an answer overtaken by the core's event is read again.
        const stopWatching = onProjectQuery(() => {
          if (openingNow() === opening) return;
          stopWatching();
          const typed = unappliedLabels(draftsChangedSince(sent).filter((draft) => !draft.quitOnly));
          if (typed.length === 0) return;
          console.info(`project: something was typed while ${kind} was under way; it is not saved`);
          setNotice({ kind: "failed", text: `Changed while ${SWITCH_LABEL[kind]} was in progress, so not saved: ${typed.join(", ")}.` }, latestProject());
        });
        endWatch.current = stopWatching;
        try {
          await change();
        } catch (reason) {
          stopWatching(); // the project stays, and what is typed with it
          throw reason;
        }
      },
    });
  }
  /**
   * New, Open or Close for the project on screen: what is not saved first, then the question about jobs, then `next`.
   * `folder` is the one to open, when the command names it. Refused at once while another command is under way,
   * before it saves or asks anything.
   */
  function switchProject(kind: SwitchKind, next: (opening: string, jobs: readonly string[]) => Promise<void>, folder?: string): Promise<void> {
    const opening = shownOpening();
    const work: CommandWork = { command: `project.${kind}`, opening, folder };
    if (running.current) {
      refuse(work);
      return Promise.resolve();
    }
    setNotRun(null);
    return leave({
      kind,
      to: destination(kind, folder),
      byUser: true,
      // Read again: saving what is typed is an edit, which can give an empty untitled project its first content.
      asksNext: () => kind !== "open" && untitledSnapshot(latestProject(), opening) !== null,
      // Another opening cannot save them again. This stop comes before the question about jobs, never with it.
      results: unsavedResults,
      go: () => {
        givenUp.current = { drafts: draftSnapshot(), results: unsavedResults() };
        // A Save as can have started while the text was being saved.
        if (running.current) return refuse(work);
        // Saving the text made a new revision; the question about an untitled project names that one.
        projectRef.current = latestProject();
        return afterJobs(kind, opening, (jobs) => next(opening, jobs));
      },
    });
  }
  /** Whether `gap` is the one Fill shows; for one that is gone, Fill would show the first. */
  function isShownGap(gap: [string, string]): boolean {
    const gaps = projectRef.current ? activeGapList(projectRef.current) : [];
    const { activeGap, shownGap } = useUi.getState();
    return resolveActiveGap(gaps, gap)?.key === resolveShownGap(gaps, activeGap, shownGap, projectRef.current?.opening ?? "")?.key;
  }
  /** Whether `move`, within the workspace on screen, takes `draft` away. */
  function moveLoses(move: ViewMove, draft: DraftSave): boolean {
    if (draft.projectOnly) return false;
    // The page view holds the splits of one page; the grid holds nothing.
    if (move.kind === "page") return move.page !== useUi.getState().arrangePageId;
    // Fill keeps the texts of every gap, but a mask and a key offset only while their gap is shown.
    return draft.gapOnly === true && (move.kind === "flipbook" || !isShownGap(move.gap));
  }
  const onWorkspace = useEffectEvent(({ workspace, view, byUser }: WorkspaceSwitch, go: () => void) => {
    const here = workspace === useUi.getState().workspace;
    if (view && here) {
      const to = view.kind === "gap" ? `gap:${view.gap.join(":")}` : view.kind === "page" ? `page:${view.page ?? "grid"}` : view.kind;
      void leave({ kind: "view", to, byUser, loses: (draft) => moveLoses(view, draft), go });
      return;
    }
    // A page imported while another workspace is shown waits there for Arrange: nothing on screen changes.
    if (view?.kind === "page") return go();
    // The workspace already shown takes no field away; asked for during a wait it replaces the switch waiting.
    if (here && !waiting()) return;
    void leave({ kind: "workspace", to: `workspace:${workspace}`, byUser, loses: (draft) => !here && !draft.projectOnly, go });
  });
  useEffect(() => guardWorkspace((next, go) => onWorkspace(next, go)), []);
  // The window is closing or the app quits: `beforeunload` below held it back, and the shell waits for the answer.
  // For an untitled project the shell asks its question next, naming `unapplied`; after Save as there it sends
  // this again (`saved`), so the page stops for what is not in the copy like Close and New do.
  // Jobs come last, as for a switch: the question can stay up for longer than the shell waits, so the page
  // answers that the window stays, and has the shell close it once the user agreed. That close asks this again.
  const closeAgreed = useRef<CloseAgreed | null>(null);
  const onClosing = useEffectEvent((request: number, saved: boolean, asksJobs: boolean) => {
    const opening = shownOpening();
    const agreed = agreementFor(closeAgreed.current, { opening, at: Date.now(), shown: shownNotice.current });
    closeAgreed.current = null;
    const answer = (proceed: boolean) => {
      const project = renderedProject(latestProject());
      const unapplied = unappliedLabels(draftsToSave());
      void shell
        .invoke("window.closeAnswer", { request, proceed, project, unapplied })
        .catch((reason: Error) => setError(reason.message));
    };
    /** The shell's question about an untitled project names the jobs itself. */
    const asksNext = () => !saved && hasUnsavedWork(latestProject());
    void leave({
      kind: "quit",
      to: "quit",
      byUser: true,
      givenUp: agreed?.told ?? null,
      asksNext,
      // Only this core can save them again. A job of a project closed before is not in the list.
      results: unsavedResults,
      // The copy may not be drawn yet: the notice is about the saved project.
      ...(saved && { after: { text: SAVED_TO_FOLDER, about: { opening: shownOpening(), untitled: false } } }),
      go: () => {
        const jobs = asksJobs && !asksNext() ? shownUnfinished() : [];
        if (jobs.every((id) => agreed?.jobs.includes(id))) return answer(true);
        const told: Told = { drafts: draftSnapshot(), results: unsavedResults() };
        answer(false);
        console.info(`project: quit paused for ${jobs.length} unfinished job(s)`);
        void askJobs("quit", jobs, agreed !== null).then((proceed) => {
          if (!proceed) return;
          closeAgreed.current = { opening, jobs, told, at: Date.now(), stop: null };
          void shell.invoke("window.close").catch((reason: Error) => setError(reason.message));
        });
      },
      stay: () => {
        if (agreed) closeAgreed.current = { ...agreed, stop: shownNotice.current };
        answer(false);
      },
    });
  });
  const onSavedClosing = useEffectEvent(jobsReadAgain);
  useEffect(() => getShell().listen("window.closing", ({ request, saved, shutdown }) => {
    // A setting chosen just now is still on its way to the core, and a page that is gone sends nothing more.
    // It is waited for before `leave`, not after: what is typed during this wait is then saved, or stops the close.
    // Both waits share one limit, so the page still answers before the shell gives up on it.
    const waits: Promise<unknown>[] = [];
    if (settingWritesPending()) {
      waits.push(settingWritesAnswered(SETTINGS_AT_CLOSE_MS).then((answered) => {
        console.info(`leave: quit waited for settings on their way (${answered ? "answered" : "no answer in time"})`);
      }));
    }
    // The computer shuts down: nobody may be there to answer, and the jobs end anyway.
    let asksJobs = !shutdown;
    // Save as cancelled the jobs. Without a new list they would still count as running and be asked about again.
    if (saved) waits.push(onSavedClosing().then((listed) => (asksJobs &&= listed)));
    if (waits.length === 0) return onClosing(request, false, asksJobs);
    void Promise.all(waits).then(() => onClosing(request, saved === true, asksJobs));
  }), []);
  /**
   * Save as for `target`, the untitled project captured when the user asked: the folder
   * dialog does not change which opening or folder it is for, and a question that went stale before or
   * while the dialog was up saves nothing. `left-over`: it was copied, but something on screen is not in the
   * copy; the notice names it, and a Close or New that waits for this must not go on and lose it: asked for again,
   * it does.
   * `asked` is the command it is part of, for the log when it is dropped. `jobs` are the unfinished jobs the user
   * agreed to cancel before that command: they go on while the folder is chosen, and the core cancels them,
   * waits for them and then copies. Without them the core refuses while a job is unfinished.
   */
  async function saveAs(target: { opening: string; folder: string }, asked: ProjectCommand, jobs: readonly string[] = []): Promise<"not-saved" | "saved" | "left-over"> {
    if (!snapshotIsShown({ ...target, revision: 0 }, projectRef.current) || !projectRef.current?.untitled) {
      console.info("project: Save as is for a project no longer shown; not asked");
      return "not-saved";
    }
    const { path } = await shell.invoke("dialog.save", { title: "Save project as" });
    if (!path) {
      console.info("project: save-as dialog cancelled");
      return "not-saved";
    }
    if (!snapshotIsShown({ ...target, revision: 0 }, projectRef.current)) {
      console.info("project: the project changed while the Save as dialog was open; not saved");
      dropStale(asked);
      return "not-saved";
    }
    beginLocalSaveAs();
    let warning: string | null = null;
    let keepRemote = false;
    try {
      // The core refuses edits while it copies, so what is typed goes into the project first: into the copy and
      // the original alike. When that fails nothing is copied, and the text is still in its field.
      const typed = await settleEdits(target.opening);
      if (typed.kind === "failed") throw new Error(`Not saved: ${typed.error.message}`, { cause: typed.error });
      if (typed.kind === "timed-out") throw new Error(SAVE_NO_ANSWER);
      if (typed.kind === "switched" || !snapshotIsShown({ ...target, revision: 0 }, projectRef.current)) {
        console.info("project: the project changed while Save as saved what was typed; not copied");
        dropStale(asked);
        return "not-saved";
      }
      console.info("project: what was typed is saved; copying");
      const saved = await saveAsWithJobs({
        send: (cancelJobs) => actions.saveAs.mutateAsync({
          folder: target.folder, target: path, opening: target.opening, ...(cancelJobs.length > 0 && { cancelJobs: [...cancelJobs] }),
        }),
        unfinished: unfinishedJobs,
        ask: (now) => askJobs(asked === "project.new" ? "new" : "close", now, true),
      }, jobs);
      if (!saved) {
        console.info("project: Save as given up for the jobs that started since; nothing was cancelled");
        return "not-saved";
      }
      warning = saved.warning ?? null;
      if (warning) console.info("project: Save as finished with a warning");
      // Read after the copy: the text typed during it is not in the copy either.
      // The core's own count too: the event of a job that ended during the save may not be here yet. Doing it
      // again gives up the results by their ids, so then the list is read again.
      const counted = saved.unsavedResults ?? 0;
      if ((await unsavedJobs()) < counted) await jobsReadAgain();
      const results = Math.max(await unsavedJobs(), counted);
      const command = asked === "project.close" ? "close" : asked === "project.new" ? "new" : null;
      // Chat messages are not project content: direct Save as does not mention them, while Save as from Close/New still stops before leaving.
      const unapplied = unappliedLabels(draftsToSave().filter((draft) => !draft.quitOnly && (command !== null || !draft.leaveOnly)));
      const report = saveReport(unapplied, results);
      if (report.saved) return "saved";
      console.info("project: Save as copied the project; something on screen is not in it");
      const left: SaveNotice = { kind: "info", text: `${SAVED_TO_FOLDER} ${report.text}${command ? ` ${askAgainText(command, unapplied.length + results, results)}` : ""}` };
      setNotice(left, { opening: target.opening, untitled: false });
      if (command) stoppedBy(destination(command), target.opening, left, unsavedResults);
      return "left-over";
    } catch (err) {
      if (err instanceof CoreError && err.type === "ProjectSavingError") keepRemote = true;
      throw err;
    } finally {
      endLocalSaveAs(warning, keepRemote);
    }
  }

  async function openTarget(folder: string, opening: string): Promise<void> {
    const current = projectRef.current;
    const shelved = hasUnsavedWork(current) && current && current.folder !== folder ? current.folder : null;
    await actions.open.mutateAsync({ folder, opening });
    // Left again later, it is news again.
    setDismissedKept((folders) => folders.filter((f) => f !== folder && f !== shelved));
    if (shelved) {
      console.info("project: shelved an untitled project with content");
      setShelvedUntitled(shelved);
    } else if (shelvedUntitled === folder) {
      console.info("project: reopened the shelved untitled project");
      setShelvedUntitled(null);
    }
  }

  /**
   * Ask Save as / Don't save / Cancel about the untitled project of `opening`, or report that the command is
   * stale: the project on screen is no longer the one the command was made for. `jobs` are the
   * ones the user agreed to cancel.
   */
  function askUntitled(reason: UntitledPromptReason, opening: string, jobs: readonly string[]): boolean {
    const snapshot = untitledSnapshot(projectRef.current, opening);
    if (!snapshot) return false;
    console.info(`project: ${reason} paused for unsaved untitled project`);
    untitledOrigin.current = snapshot;
    untitledJobs.current = jobs;
    setConfirmingUntitled({ reason, unapplied: unappliedLabels(draftsToSave().filter((draft) => !draft.quitOnly)) });
    return true;
  }

  /**
   * Don't save went to the core with a revision the project has moved past (a delayed import
   * H1): the project is read again and, if it is still the same untitled one, the question is asked again.
   */
  async function askAgainAfterRefusal(reason: UntitledPromptReason, snapshot: UntitledSnapshot, jobs: readonly string[]): Promise<void> {
    console.info(`project: ${reason} discard refused: the untitled project changed; asking again`);
    const fresh = (await projectQuery.refetch()).data ?? null;
    projectRef.current = fresh;
    if (!askUntitled(reason, snapshot.opening, jobs)) console.info("project: the project changed; not asked again");
  }

  // Quitting with unsaved work, unfinished jobs, job results that are not saved, while typing or with something not applied: the page blocks the unload, and the
  // shell has the page deal with it (`window.closing`) and then asks about an untitled project.
  const heldBy = useEffectEvent(() => closeHeldBy({
    unsavedProject: hasUnsavedWork(projectRef.current),
    unsavedInput: wouldLose("quit"),
    settingsOnTheirWay: settingWritesPending(),
    unfinishedJobs: shownUnfinished().length > 0,
    unsavedResults: unsavedResults().length > 0,
  }));
  useEffect(() => {
    const block = (event: BeforeUnloadEvent) => {
      const reasons = heldBy();
      if (reasons.length === 0) return;
      event.preventDefault();
      console.info(`${CLOSE_HELD_LOG}${reasons.join(", ")}`);
    };
    window.addEventListener("beforeunload", block);
    return () => window.removeEventListener("beforeunload", block);
  }, []);

  // Clear the shelved notice if that untitled project is reopened by any path.
  useEffect(() => {
    if (shelvedUntitled && project?.folder === shelvedUntitled) {
      setShelvedUntitled(null);
    }
  }, [project?.folder, shelvedUntitled]);

  useEffect(() => {
    if (notice?.kind !== "saved") return;
    const timer = setTimeout(() => {
      shownNotice.current = null;
      setGiven(null);
    }, SAVED_NOTICE_MS);
    return () => clearTimeout(timer);
  }, [notice]);

  /**
   * Save for a project with a folder: its edits are written as they are made, so this sends what is
   * still typed, waits for the edits on their way and says how it ended (`settleProjectEdits`). Nothing is
   * said about a project that is no longer shown.
   */
  async function saveOpenProject(): Promise<void> {
    const opening = shownOpening();
    const gone = (): boolean => openingNow() !== opening;
    checking.current = true;
    setCheckingShown(true);
    setError(null);
    setNotRun(null);
    setNotice({ kind: "info", text: "Saving…" });
    console.info("project: save started");
    let answer: SaveNotice | null = null;
    let timedOut = false;
    try {
      const outcome = await settleEdits(opening);
      if (outcome.kind === "failed") throw outcome.error;
      if (outcome.kind === "timed-out") {
        timedOut = true;
        answer = { kind: "failed", text: SAVE_NO_ANSWER };
      } else if (outcome.kind === "done") {
        const report = saveReport(outcome.unapplied, await unsavedJobs());
        answer = { kind: report.saved ? "saved" : "info", text: report.text };
      }
    } catch (reason) {
      const message = reason instanceof Error ? reason.message : String(reason);
      log.warning("project.command-failed", { error: reason, message: `save: ${message}` });
      // Refused because another project is open: read which one before saying anything about this one.
      if (reason instanceof CoreError && reason.status === 409) await projectQuery.refetch();
      answer = { kind: "failed", text: `Not saved: ${message}` };
    } finally {
      checking.current = false;
      setCheckingShown(false);
    }
    if (gone()) {
      console.info("project: save ended after another project was shown; not reported");
      return;
    }
    console.info(`project: save finished (${answer?.kind ?? "switched"})`);
    setNotice(answer);
    if (timedOut && answer) clearWhenSettled(answer);
  }

  /** Save as for the untitled project on screen, captured when the user acts. */
  function saveUntitledAs(): Promise<void> {
    const current = projectRef.current;
    if (!current?.untitled) return Promise.resolve();
    const target = { opening: current.opening, folder: current.folder };
    return run("save-as", { command: "project.saveAs", opening: target.opening }, async () => {
      await saveAs(target, "project.saveAs");
    });
  }

  function closeNow(opening: string, jobs: readonly string[]): Promise<void> {
    if (askUntitled("close", opening, jobs)) return Promise.resolve();
    return run("close", { command: "project.close", opening }, async () => {
      try {
        await replaceProject("close", opening, async () => void (await actions.close.mutateAsync({ opening })));
      } catch (e) {
        // An empty untitled project got content before the Close ran (a delayed first import): the core
        // keeps it and the user is asked about it now.
        if (e instanceof CoreError && e.type === "DiscardNotConfirmedError") {
          const shown = projectRef.current;
          await askAgainAfterRefusal("close", { opening, folder: shown?.folder ?? "", revision: shown?.revision ?? 0 }, jobs);
          return;
        }
        throw e;
      }
    });
  }

  function newNow(opening: string, jobs: readonly string[]): Promise<void> {
    if (askUntitled("new", opening, jobs)) return Promise.resolve();
    return run("new-untitled", { command: "project.new", opening }, async () => {
      await replaceProject("new", opening, async () => void (await actions.createUntitled.mutateAsync({ opening })));
    });
  }

  /**
   * Restart core from Settings: the core stops, which cancels every unfinished job, and this page starts anew.
   * So it leaves what is on screen like a switch: typed text is saved, what is not applied or saved stops it once,
   * and the jobs are asked about, also those that start while the question is up. An unsent assistant message does not
   * stop it: it is in the box again when the project is. `started` runs right before the
   * core is asked. It names the opening on screen, and the core refuses for another one. Fails with the reason when
   * the core did not restart.
   */
  async function restartCore(started: () => void): Promise<RestartOutcome> {
    if (running.current) throw new Error("another project command is still in progress.");
    const opening = shownOpening();
    let outcome: RestartOutcome = "stopped";
    const checked = (givenUp: Told | null, go: () => Promise<void>) =>
      leave({ kind: "restart", to: "restart", byUser: true, givenUp, loses: (draft) => !draft.leaveOnly, results: unsavedResults, go });
    await checked(null, async () => {
      const told: Told = { drafts: draftSnapshot(), results: unsavedResults() };
      const agreed = await confirmJobs("restart", opening);
      if (!agreed) {
        outcome = "kept";
        return;
      }
      // Again: something can have been typed, or a job can have ended without saving its results, during the question.
      await checked(told, async () => {
        started();
        console.info(`project: restarting the core, ${agreed.length} job(s) given up`);
        await shell.invoke("core.restart", { opening });
        outcome = "restarted";
      });
    });
    return outcome;
  }

  return {
    restartCore,
    error,
    notice,
    notRun,
    saveState,
    confirmingUntitled,
    shelvedUntitled,
    dismissedKept,
    pendingSwitch,
    /** The answer to the jobs prompt: go on with what asked it (cancelling the jobs), or stay. */
    finishSwitch(proceed: boolean) {
      const next = continuation.current;
      continuation.current = null;
      const kind = question?.kind ?? "unknown";
      setQuestion(null);
      console.info(`project: jobs prompt (${kind}) -> ${proceed ? "continue" : "cancel"}`);
      next?.(proceed);
    },
    /** Open a specific project folder (e.g. from Recent or the kept untitled projects). */
    openFolder(folder: string) {
      return switchProject("open", (opening) => run("open-folder", { command: "project.open", opening, folder }, () => replaceProject("open", opening, () => openTarget(folder, opening), folder)), folder);
    },
    /** Create a new untitled project immediately without asking for a folder. */
    newProject() {
      return switchProject("new", newNow);
    },
    /** Ask the user for a project folder and open it. */
    openProject() {
      return switchProject("open", (opening) => run("open", { command: "project.open", opening }, async () => {
        const { paths } = await shell.invoke("dialog.open", { kind: "directory", title: "Open project" });
        if (paths[0]) {
          // Chosen: from now on another Open is another wish, not a second click for the same dialog.
          running.current = { command: "project.open", opening, folder: paths[0] };
          await replaceProject("open", opening, () => openTarget(paths[0]!, opening));
        } else console.info("project: open dialog cancelled");
      }));
    },
    /** Copy the open untitled project to a user-chosen folder; when that is not possible, say why. */
    saveAs() {
      return mayRun("saveAs") ? saveUntitledAs() : Promise.resolve();
    },
    /** Save: an untitled project has no folder of its own yet, so it asks for one like Save as; another is checked. */
    save() {
      if (!mayRun("save")) return Promise.resolve();
      return projectRef.current?.untitled ? saveUntitledAs() : saveOpenProject();
    },
    dismissNotice() {
      setNotice(null);
    },
    dismissNotRun() {
      setNotRun(null);
    },
    /** A menu command clicked for `opening`, which is not the project shown: not run, and the user is told. */
    refuseForOtherProject(command: OpeningCommand, opening: string) {
      refuse({ command, opening });
    },
    /**
     * Closing an untitled project discards it in the core, so one with content asks first. One without
     * content is closed unasked and names no revision, so the core keeps its folder if it holds user files.
     */
    closeProject() {
      return switchProject("close", closeNow);
    },
    /**
     * Carry out the user's choice for an untitled project with content before Close or New. The choice acts
     * on the snapshot taken when the question was asked: a question that went stale (another opening or
     * folder shown) is dismissed before any dialog, and Don't save names the revision the
     * user saw.
     */
    finishUntitled(choice: "save" | "discard" | "cancel") {
      const reason = confirmingUntitled?.reason;
      const snapshot = untitledOrigin.current;
      const jobs = untitledJobs.current;
      untitledOrigin.current = null;
      untitledJobs.current = [];
      setConfirmingUntitled(null);
      console.info(`project: untitled prompt (${reason ?? "none"}) -> ${choice}`);
      if (choice === "cancel" || !reason || !snapshot) return Promise.resolve();
      if (!snapshotIsShown(snapshot, projectRef.current)) {
        console.info("project: the untitled prompt is for a project no longer shown; dismissed");
        dropStale(`project.${reason}`);
        return Promise.resolve();
      }
      const { opening } = snapshot;
      return run(`${reason}-${choice}`, { command: `project.${reason}`, opening }, async () => {
        if (choice === "save") {
          const result = await saveAs(snapshot, `project.${reason}`, jobs);
          if (result !== "saved") {
            // Cancelled, stale, or something is not in the copy: the user sees why, and may ask again.
            console.info(`project: ${reason} stopped after Save as (${result})`);
            return;
          }
        }
        // Save as keeps the opening, so the Close or New that follows still names the one prompted for; the
        // project is no longer untitled then, so nothing is discarded and no revision is named.
        const revision = choice === "discard" ? { revision: snapshot.revision } : {};
        const change = async (): Promise<void> => {
          if (reason === "close") {
            await actions.close.mutateAsync({ opening, ...revision });
          } else {
            await actions.createUntitled.mutateAsync({ opening, ...revision, ...(choice === "discard" && { discardPrevious: true }) });
          }
        };
        try {
          // Don't save gives up the whole project, and with it anything typed until it is gone.
          await (choice === "discard" ? change() : replaceProject(reason, opening, change));
        } catch (e) {
          if (e instanceof CoreError && e.type === "DiscardNotConfirmedError") {
            await askAgainAfterRefusal(reason, snapshot, jobs);
            return;
          }
          throw e;
        }
      });
    },
    /** Dismiss the notice about the kept untitled projects in `folders`; another one kept later shows it again. */
    dismissKept(folders: string[]) {
      console.info(`project: notice about ${folders.length} kept untitled projects dismissed`);
      setDismissedKept(folders);
    },
  };
}
