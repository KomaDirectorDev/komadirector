/**
 * The job list as the drawer shows it. Pure functions over the core's `JobView`s, so they are
 * unit-tested without a browser. The core is the source of truth; events only patch the cached list.
 */
import type { Schema } from "@komadirector/core-client";

export type Job = Schema<"JobView">;
export interface JobList {
  jobs: Job[];
  paused: boolean;
}

const FINISHED = new Set<Job["state"]>(["succeeded", "failed", "cancelled"]);

export const isFinished = (job: Pick<Job, "state">): boolean => FINISHED.has(job.state);
export const canCancel = (job: Pick<Job, "state" | "cancelRequested">): boolean => !isFinished(job) && !job.cancelRequested;
/** A succeeded preview can be finalized: same plugin, input and seed with the full settings. */
export const canFinalize = (job: Job): boolean => job.stage === "preview" && job.state === "succeeded";
export const canRetry = (job: Job): boolean => job.state === "failed" || job.state === "cancelled";
/**
 * A finished job whose run record or gap attachment could not be saved (a full disk): its outputs
 * are on disk, and "Save results again" saves them without running the plugin again.
 */
export const isUnsaved = (job: Pick<Job, "saveError">): boolean => job.saveError != null;

/**
 * What the drawer says after "Clear finished" left jobs in the list because their results are not saved
 *, or null when there is nothing (left) to say.
 *
 * `kept` is the number the core answered with; `jobs` is the list now, so the text counts down as results
 * are saved again. Failed and cancelled jobs have no results to save and are not counted.
 */
export function keptUnsavedText(kept: number, jobs: readonly Pick<Job, "state" | "saveError">[]): string | null {
  const count = Math.min(kept, jobs.filter((j) => j.state === "succeeded" && isUnsaved(j)).length);
  if (count === 0) return null;
  return count === 1
    ? "Kept 1 finished job: its results are not saved. Save them again, then clear it."
    : `Kept ${count} finished jobs: their results are not saved. Save them again, then clear them.`;
}

/**
 * Put a job snapshot from an event into the list (new jobs go last, as the core lists them).
 * A finished job is never replaced by an older, unfinished snapshot that arrived late.
 */
export function upsert(list: JobList, job: Job): JobList {
  const index = list.jobs.findIndex((j) => j.id === job.id);
  if (index < 0) return { ...list, jobs: [...list.jobs, job] };
  const current = list.jobs[index]!;
  if (isFinished(current) && !isFinished(job)) return list;
  const jobs = list.jobs.slice();
  jobs[index] = job;
  return { ...list, jobs };
}

/**
 * The jobs of the open project opening: those submitted with its `jobScope`, or with none.
 * Job events of a previous project (one still winding down after a switch) never reach its list.
 */
export function scopeJobs(list: JobList, scope: string | null): JobList {
  const jobs = list.jobs.filter((j) => j.jobScope === null || j.jobScope === scope);
  return jobs.length === list.jobs.length ? list : { ...list, jobs };
}

export function removeJobs(list: JobList, ids: readonly string[]): JobList {
  const gone = new Set(ids);
  return { ...list, jobs: list.jobs.filter((j) => !gone.has(j.id)) };
}

const RANK: Record<Job["state"], number> = { running: 0, queued: 1, failed: 2, cancelled: 2, succeeded: 2 };

/** Drawer order: running, then queued (both in submission order), then finished, newest first. */
export function drawerOrder(jobs: readonly Job[]): Job[] {
  const position = new Map(jobs.map((j, i) => [j.id, i]));
  return jobs.slice().sort((a, b) => {
    const rank = RANK[a.state] - RANK[b.state];
    if (rank !== 0) return rank;
    const order = position.get(a.id)! - position.get(b.id)!;
    return RANK[a.state] === 2 ? -order : order;
  });
}

/** How many jobs the top bar's Jobs indicator counts in each state; `unsaved` as `isUnsaved`. */
export interface JobCounts {
  running: number;
  queued: number;
  failed: number;
  unsaved: number;
}

/** Count jobs for the Jobs indicator: running, queued, failed, and finished ones whose results are not saved. */
export function countJobs(jobs: readonly Job[]): JobCounts {
  const counts = { running: 0, queued: 0, failed: 0, unsaved: 0 };
  for (const j of jobs) {
    if (j.state === "running") counts.running++;
    else if (j.state === "queued") counts.queued++;
    else if (j.state === "failed") counts.failed++;
    if (isUnsaved(j)) counts.unsaved++;
  }
  return counts;
}

/** "generate · gap c002→c003": the role and the tag the job was submitted with (else its plugin). */
export function jobTitle(job: Job): string {
  return `${job.role} · ${job.tag || job.pluginId}`;
}

export function formatSeconds(seconds: number | null): string {
  if (seconds === null) return "";
  if (seconds < 10) return `${seconds.toFixed(1)} s`;
  if (seconds < 120) return `${Math.round(seconds)} s`;
  return `${Math.floor(seconds / 60)} min ${Math.round(seconds % 60)} s`;
}

/** The line under the title: plugin, then what the job is doing or how it ended. */
export function jobDetail(
  job: Pick<Job, "pluginId" | "pluginVersion" | "state" | "cancelRequested" | "message" | "cachedFrom" | "elapsedSec">,
): string {
  const plugin = `${job.pluginId}@${job.pluginVersion}`;
  switch (job.state) {
    case "queued":
      return `${plugin} · queued`;
    case "running":
      return [plugin, job.cancelRequested ? "cancelling…" : job.message].filter(Boolean).join(" · ");
    case "succeeded":
      return [plugin, job.cachedFrom ? "reused an earlier result" : formatSeconds(job.elapsedSec)].filter(Boolean).join(" · ");
    case "cancelled":
      return `${plugin} · cancelled`;
    case "failed":
      return plugin;
  }
}
