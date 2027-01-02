/**
 * The segmentations under way, by the page each was started on. A run and how it ended belong to that page, not
 * to the page view: another page, the grid or another workspace can be shown when it ends. Another opening of a project
 * ends them all (`reset`).
 */
import { CoreError } from "@komadirector/core-client";
import { create } from "zustand";
import type { Job } from "../../jobs/model.ts";
import type { SettingsIssue } from "../../plugins/settingsSchema.ts";
import { hasDraftAbout } from "../../state/projectDrafts.ts";
import { taggedGapEnds } from "../fill/model.ts";
import { type AttachedProject, type WorkKind, attachedTo } from "./attachedWork.ts";
import { isCutPreprocessRunning } from "./preprocess.ts";
import { SPLITS_JOB } from "./splits.ts";

/** How `notApplied` names a job under way. */
const UNFINISHED_JOB = "a job that has not finished";

/**
 * What the page says when new work on its cuts, `found`, or an unfinished job keeps the result out.
 * An unfinished job may have started before the segmentation, so it is never described as added while splitting;
 * one held by a paused queue never ends by itself, so dealing with the job comes first.
 */
export function notApplied(found: readonly string[]): string {
  const hasJob = found.includes(UNFINISHED_JOB);
  const others = found.filter((item) => item !== UNFINISHED_JOB);
  if (hasJob && others.length === 0) {
    return "Not applied: a job for cuts of this page has not finished. Wait for the job, resume the queue if it is paused, or cancel the job; then segment the page again.";
  }
  if (hasJob) {
    return `Not applied: a job for cuts of this page has not finished, and work was added while the segmentation ran (${others.join(", ")}). Wait for the job, resume the queue if it is paused, or cancel the job; then segment the page again to replace them.`;
  }
  return `Not applied: work was added to cuts of this page while the segmentation ran (${others.join(", ")}). Run it again to replace them.`;
}

/** What the page says when the result could not be compared with the newest project: nothing tells of new work then. */
export const KEPT_CHANGING =
  "Not applied: the project kept changing or could not be read again, so please split this page again.";

/** What the page says when the user stops waiting after the request that writes the splits was already sent. */
export const STOPPED_WHILE_APPLYING =
  "Stopped waiting: the splits may still be written. Check the page before splitting again.";

/** What the page says when cancelling the segmentation job in the core failed after the user clicked Cancel. */
export const CANCEL_JOB_FAILED = "Could not cancel the segmentation job; it goes on in Jobs.";

/** The last segmentation of one page: under way, or why it did not end well. */
export interface PageRun {
  /** The plugin, while the page waits for its result; null once it has ended. */
  running: string | null;
  /** True while the request that writes the splits is in flight and can no longer be cancelled cleanly. */
  applying: boolean;
  error: string | null;
  /** The settings the plugin refused; nothing ran then. */
  issues: readonly SettingsIssue[];
}

const NO_RUN: PageRun = { running: null, applying: false, error: null, issues: [] };

/** How often the result is written when the project keeps changing meanwhile, before the page gives up. */
const TRIES = 5;

/** The roles whose finished job the core puts into its gap, if that still exists. */
const FILLS_GAP: readonly Job["role"][] = ["generate", "motion", "upscale"];

/** The parts of a project a segmentation can replace. */
export interface SegmentedProject extends AttachedProject {
  pages: readonly { id: string; splits: readonly { cutId: string | null }[] }[];
}

/** What one segmentation needs from the core. */
export interface SegmentSteps {
  /** The project it was started in as it is now; null once another one is shown. */
  project(): (SegmentedProject & { revision: number }) | null;
  check(signal?: AbortSignal): Promise<{ ok: true; settings: Record<string, unknown> } | { ok: false; issues: readonly SettingsIssue[] }>;
  /** Submits the job and answers its ID. */
  submit(settings: Record<string, unknown>, signal?: AbortSignal): Promise<string>;
  wait(jobId: string, signal: AbortSignal): Promise<{ id: string; state: string; error?: string | null }>;
  /** Cancels the segmentation job in the core when the user clicks Cancel before splits are written. */
  cancelJob(jobId: string): Promise<unknown>;
  /** The project's jobs as the core has them now. */
  jobs(signal?: AbortSignal): Promise<readonly Pick<Job, "role" | "state" | "tag" | "cutId">[]>;
  /** Writes the result to the page, if the project is still at `revision`. */
  apply(runId: string, revision: number, signal?: AbortSignal): Promise<unknown>;
  /** Reads the project again after the core refused `apply` because there is a newer one, or after Stop waiting. */
  reread(signal?: AbortSignal): Promise<unknown>;
}

/** What is attached to the cuts of `pageId`, which a new segmentation of that page takes away with them. */
function attachedToPage(pageId: string, project: SegmentedProject) {
  const splits = project.pages.find((page) => page.id === pageId)?.splits ?? [];
  return attachedTo(splits.flatMap((split) => split.cutId ?? []), project);
}

/** The kinds of work the cuts of `pageId` have in `now` and did not have in `before`, when the user agreed to replace them. */
export function gainedWork(pageId: string, before: SegmentedProject, now: SegmentedProject): WorkKind[] {
  const known = attachedToPage(pageId, before).work;
  return [...new Set([...attachedToPage(pageId, now).work].filter(([work]) => !known.has(work)).map(([, kind]) => kind))];
}

/** Whether a job still to end makes something for a gap at one of `places`, or for a cut there: without them, the core would put it nowhere. */
export function makesFor(places: ReadonlySet<string>, jobs: readonly Pick<Job, "role" | "state" | "tag" | "cutId">[]): boolean {
  return [...places].some((id) => isCutPreprocessRunning(jobs, id)) || jobs.some((job) =>
    (job.state === "queued" || job.state === "running") && FILLS_GAP.includes(job.role) && taggedGapEnds(job.tag).some((end) => places.has(end)));
}

interface ActiveRun {
  controller: AbortController;
  cancel(): void;
}

interface SegmentRuns {
  pages: Readonly<Record<string, PageRun>>;
  /** Segments `pageId`, as the user asked with `before` on screen, and writes the result to it. Never rejects: the page says why it failed. */
  start(pageId: string, pluginId: string, before: SegmentedProject, steps: SegmentSteps): Promise<void>;
  /** Cancels `pageId`'s segmentation (and its job) before splits are written, or stops waiting and rereads once `apply` was sent. */
  cancel(pageId: string): void;
  /** Takes away how the last run of `pageId` ended; one under way stays. */
  dismiss(pageId: string): void;
  /** Forgets everything, and no run still under way writes or says anything: another opening, or no core. */
  reset(): void;
}

let openingVersion = 0;
const active = new Map<string, ActiveRun>();

/** The segmentations of the project opening on screen. */
export const useSegmentRuns = create<SegmentRuns>((set, get) => ({
  pages: {},
  start: async (pageId, pluginId, before, steps) => {
    if (get().pages[pageId]?.running) return;
    const myOpening = openingVersion;
    const controller = new AbortController();
    const { signal } = controller;
    let jobId: string | null = null;
    let jobFinished = false;
    let applying = false;
    let cancelled = false;

    const isOwner = () => active.get(pageId)?.controller === controller;
    const end = (how: Partial<PageRun>, log: string) => {
      if (!isOwner()) return;
      active.delete(pageId);
      console.info(`splits: the segmentation of page ${pageId} ${log}`);
      set(({ pages }) => ({ pages: { ...pages, [pageId]: { ...NO_RUN, ...how } } }));
    };
    const cancelSubmitted = (id: string) => {
      void Promise.resolve()
        .then(() => steps.cancelJob(id))
        .catch(() => {
          if (openingVersion !== myOpening) return;
          console.info(`splits: could not cancel segmentation job ${id} for page ${pageId}; it goes on in Jobs`);
          set(({ pages }) => (pages[pageId]?.running ? {} : { pages: { ...pages, [pageId]: { ...NO_RUN, error: CANCEL_JOB_FAILED } } }));
        });
    };
    const onCancel = () => {
      if (!isOwner()) return;
      active.delete(pageId);
      controller.abort();
      if (applying) {
        console.info(`splits: stopped waiting for page ${pageId} splits to be written; reading the project again`);
        set(({ pages }) => ({ pages: { ...pages, [pageId]: { ...NO_RUN, error: STOPPED_WHILE_APPLYING } } }));
        void Promise.resolve().then(() => steps.reread()).catch(() => undefined);
        return;
      }
      cancelled = true;
      console.info(`splits: the segmentation of page ${pageId} was cancelled by the user`);
      set(({ pages }) => ({ pages: { ...pages, [pageId]: NO_RUN } }));
      if (jobId !== null && !jobFinished) cancelSubmitted(jobId);
    };

    active.set(pageId, { controller, cancel: onCancel });
    set(({ pages }) => ({ pages: { ...pages, [pageId]: { ...NO_RUN, running: pluginId } } }));
    /** Whether this run was cancelled, stopped, or the project is no longer shown; the page is free then too. */
    const left = () => {
      if (signal.aborted || !isOwner()) return true;
      if (steps.project()) return false;
      end({}, "ended in a project no longer shown; its result is ignored");
      return true;
    };
    try {
      const check = await steps.check(signal);
      if (left()) return;
      if (!check.ok) return end({ issues: check.issues }, "did not start: its settings were refused");
      const submittedId = await steps.submit(check.settings, signal);
      if (cancelled) {
        cancelSubmitted(submittedId);
        return;
      }
      if (left()) return;
      jobId = submittedId;
      const finished = await steps.wait(submittedId, signal);
      jobFinished = true;
      if (left()) return;
      if (finished.state !== "succeeded") return end({ error: finished.error ?? `Segmentation ${finished.state}` }, `ended as ${finished.state}`);
      for (let tries = 1; tries <= TRIES; tries += 1) {
        const now = steps.project()!;
        // The jobs are asked for after the project was taken: one that has ended since made a newer project.
        const jobs = await steps.jobs(signal);
        if (left()) return;
        const { places } = attachedToPage(pageId, now);
        const found = [
          ...gainedWork(pageId, before, now),
          ...(makesFor(places, jobs) ? [UNFINISHED_JOB] : []),
          ...(hasDraftAbout(places) ? ["input that is not saved"] : []),
        ];
        if (found.length > 0) {
          return end({ error: notApplied(found) }, `is not applied: its cuts got new work meanwhile (${found.join(", ")})`);
        }
        applying = true;
        set(({ pages }) => (isOwner() ? { pages: { ...pages, [pageId]: { ...NO_RUN, running: pluginId, applying: true } } } : {}));
        try {
          await steps.apply(finished.id, now.revision, signal);
          return end({}, "is applied");
        } catch (error) {
          applying = false;
          if (left()) return;
          set(({ pages }) => (isOwner() ? { pages: { ...pages, [pageId]: { ...NO_RUN, running: pluginId, applying: false } } } : {}));
          // A job started since the jobs were asked for: the core saw it before it wrote anything.
          if (error instanceof CoreError && error.type === SPLITS_JOB) {
            return end({ error: notApplied([UNFINISHED_JOB]) }, `is refused by the core: ${UNFINISHED_JOB} is unfinished for a cut or gap it removes`);
          }
          if (!(error instanceof CoreError && error.type === "ProjectChangedError")) throw error;
        }
        await steps.reread(signal);
        if (left()) return;
      }
      end({ error: KEPT_CHANGING }, "is not applied: the project kept changing or could not be read again");
    } catch (error) {
      if (signal.aborted || !isOwner()) return;
      end({ error: error instanceof Error ? error.message : String(error) }, "failed");
    } finally {
      if (isOwner()) active.delete(pageId);
    }
  },
  cancel: (pageId) => {
    active.get(pageId)?.cancel();
  },
  dismiss: (pageId) => set(({ pages }) => {
    const run = pages[pageId];
    if (!run || (run.error === null && run.issues.length === 0)) return {};
    return { pages: { ...pages, [pageId]: NO_RUN } };
  }),
  reset: () => {
    openingVersion += 1;
    for (const entry of active.values()) entry.controller.abort();
    active.clear();
    set({ pages: {} });
  },
}));
