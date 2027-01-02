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

/** How long a single core request during segmentation may go unanswered before the page frees itself. */
export const REQUEST_TIMEOUT_MS = 30_000;

/** What the page says when a core request during segmentation goes unanswered past `REQUEST_TIMEOUT_MS`. */
export const REQUEST_TIMED_OUT = "The core did not answer in time. Please try again.";

/** Optional settings for `useSegmentRuns.getState().start`. */
export interface SegmentRunOptions {
  /** Overrides `REQUEST_TIMEOUT_MS` for tests. */
  requestTimeoutMs?: number;
}

/** The last segmentation of one page: under way, or why it did not end well. */
export interface PageRun {
  /** The plugin, while the page waits for its result; null once it has ended. */
  running: string | null;
  error: string | null;
  /** The settings the plugin refused; nothing ran then. */
  issues: readonly SettingsIssue[];
}

const NO_RUN: PageRun = { running: null, error: null, issues: [] };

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
  /** The project's jobs as the core has them now. */
  jobs(signal?: AbortSignal): Promise<readonly (Pick<Job, "role" | "state" | "tag"> & { cutId?: string | null })[]>;
  /** Writes the result to the page, if the project is still at `revision`. */
  apply(runId: string, revision: number, signal?: AbortSignal): Promise<unknown>;
  /** Reads the project again after the core refused `apply` because there is a newer one. */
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
export function makesFor(places: ReadonlySet<string>, jobs: readonly (Pick<Job, "role" | "state" | "tag"> & { cutId?: string | null })[]): boolean {
  return [...places].some((id) => isCutPreprocessRunning(jobs, id)) || jobs.some((job) =>
    (job.state === "queued" || job.state === "running") && FILLS_GAP.includes(job.role) && taggedGapEnds(job.tag).some((end) => places.has(end)));
}

interface SegmentRuns {
  pages: Readonly<Record<string, PageRun>>;
  /** Segments `pageId`, as the user asked with `before` on screen, and writes the result to it. Never rejects: the page says why it failed. */
  start(pageId: string, pluginId: string, before: SegmentedProject, steps: SegmentSteps, options?: SegmentRunOptions): Promise<void>;
  /** Stops waiting for `pageId`'s running segmentation and frees the page; any late answer is ignored. */
  cancel(pageId: string): void;
  /** Takes away how the last run of `pageId` ended; one under way stays. */
  dismiss(pageId: string): void;
  /** Forgets everything, and no run still under way writes or says anything: another opening, or no core. */
  reset(): void;
}

let opened = new AbortController();
/** Per-page abort controllers for runs currently under way. */
const controllers = new Map<string, AbortController>();

class RequestTimeoutError extends Error {
  constructor() {
    super(REQUEST_TIMED_OUT);
    this.name = "RequestTimeoutError";
  }
}

/** Races a single core request against `signal` (cancel/reset) and `timeoutMs`; swallows late rejections. */
function timedRequest<T>(work: Promise<T>, signal: AbortSignal, timeoutMs: number): Promise<T> {
  if (signal.aborted) {
    work.catch(() => undefined);
    return Promise.reject(new DOMException("Aborted", "AbortError"));
  }
  return new Promise<T>((resolve, reject) => {
    let settled = false;
    const finish = (cb: () => void) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      signal.removeEventListener("abort", onAbort);
      cb();
    };
    const onAbort = () => finish(() => reject(new DOMException("Aborted", "AbortError")));
    const timer = setTimeout(() => finish(() => reject(new RequestTimeoutError())), timeoutMs);
    signal.addEventListener("abort", onAbort, { once: true });
    work.then(
      (value) => finish(() => resolve(value)),
      (err: unknown) => finish(() => reject(err)),
    );
  });
}

/** The segmentations of the project opening on screen. */
export const useSegmentRuns = create<SegmentRuns>((set, get) => ({
  pages: {},
  start: async (pageId, pluginId, before, steps, options) => {
    if (get().pages[pageId]?.running) return;
    const timeoutMs = options?.requestTimeoutMs ?? REQUEST_TIMEOUT_MS;
    const openingSignal = opened.signal;
    const controller = new AbortController();
    const { signal } = controller;
    const onOpeningAbort = () => controller.abort();
    if (openingSignal.aborted) return;
    openingSignal.addEventListener("abort", onOpeningAbort, { once: true });
    controllers.set(pageId, controller);

    const end = (how: Partial<PageRun>, log: string) => {
      if (controllers.get(pageId) !== controller) return;
      controllers.delete(pageId);
      console.info(`splits: the segmentation of page ${pageId} ${log}`);
      set(({ pages }) => ({ pages: { ...pages, [pageId]: { ...NO_RUN, ...how } } }));
    };
    set(({ pages }) => ({ pages: { ...pages, [pageId]: { ...NO_RUN, running: pluginId } } }));
    /** Whether this run was cancelled, timed out, or the project is no longer shown; the page is free then too. */
    const left = () => {
      if (signal.aborted || controllers.get(pageId) !== controller) return true;
      if (steps.project()) return false;
      end({}, "ended in a project no longer shown; its result is ignored");
      return true;
    };
    const req = <T,>(work: Promise<T>) => timedRequest(work, signal, timeoutMs);
    try {
      const check = await req(steps.check(signal));
      if (left()) return;
      if (!check.ok) return end({ issues: check.issues }, "did not start: its settings were refused");
      const jobId = await req(steps.submit(check.settings, signal));
      if (left()) return;
      const finished = await steps.wait(jobId, signal);
      if (left()) return;
      if (finished.state !== "succeeded") return end({ error: finished.error ?? `Segmentation ${finished.state}` }, `ended as ${finished.state}`);
      for (let tries = 1; tries <= TRIES; tries += 1) {
        const now = steps.project()!;
        // The jobs are asked for after the project was taken: one that has ended since made a newer project.
        const jobs = await req(steps.jobs(signal));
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
        try {
          await req(steps.apply(finished.id, now.revision, signal));
          return end({}, "is applied");
        } catch (error) {
          if (error instanceof RequestTimeoutError) throw error;
          // A job started since the jobs were asked for: the core saw it before it wrote anything.
          if (error instanceof CoreError && error.type === SPLITS_JOB) {
            return end({ error: notApplied([UNFINISHED_JOB]) }, `is refused by the core: ${UNFINISHED_JOB} fills a gap it removes`);
          }
          if (!(error instanceof CoreError && error.type === "ProjectChangedError")) throw error;
        }
        await req(steps.reread(signal));
        if (left()) return;
      }
      end({ error: KEPT_CHANGING }, "is not applied: the project kept changing or could not be read again");
    } catch (error) {
      if (error instanceof RequestTimeoutError) {
        controller.abort();
        end({ error: REQUEST_TIMED_OUT }, "timed out waiting for a core request");
        return;
      }
      if (signal.aborted || controllers.get(pageId) !== controller) return;
      end({ error: error instanceof Error ? error.message : String(error) }, "failed");
    } finally {
      openingSignal.removeEventListener("abort", onOpeningAbort);
      if (controllers.get(pageId) === controller) controllers.delete(pageId);
    }
  },
  cancel: (pageId) => {
    const controller = controllers.get(pageId);
    if (!controller) return;
    controllers.delete(pageId);
    controller.abort();
    console.info(`splits: the segmentation of page ${pageId} was cancelled by the user`);
    set(({ pages }) => ({ pages: { ...pages, [pageId]: NO_RUN } }));
  },
  dismiss: (pageId) => set(({ pages }) => {
    const run = pages[pageId];
    if (!run || (run.error === null && run.issues.length === 0)) return {};
    return { pages: { ...pages, [pageId]: NO_RUN } };
  }),
  reset: () => {
    opened.abort();
    opened = new AbortController();
    for (const controller of controllers.values()) controller.abort();
    controllers.clear();
    set({ pages: {} });
  },
}));
