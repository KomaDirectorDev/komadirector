/**
 * The rules of the question "Cancel jobs and continue": which jobs it counts, and for how long an
 * answer given for the end of the app holds. `useProjectCommands` asks it; `SwitchWithJobsDialog` shows it.
 */
import { isFinished } from "../jobs/model.ts";
import type { Told } from "./leaving.ts";
import type { SaveNotice } from "./saveCheck.ts";

/** What the rules need to know of a job. */
type JobState = { id: string } & Parameters<typeof isFinished>[0];

/** How long "Cancel jobs and continue" counts for the close it asks for: the shell asks the page again at once. */
export const CLOSE_AGREED_MS = 15_000;

/** What the user agreed to lose when "Cancel jobs and continue" let the app end. */
export interface CloseAgreed {
  opening: string;
  /** Ids of the jobs the question was about. */
  jobs: readonly string[];
  told: Told;
  at: number;
  /** The notice that stopped that close, for a result not named before: while it is up the jobs are not asked about again. */
  stop: SaveNotice | null;
}

/** The ids of the queued and running jobs; none while the list was never read. */
export function unfinishedIds(jobs: readonly JobState[] | undefined): string[] {
  return (jobs ?? []).filter((job) => !isFinished(job)).map((job) => job.id);
}

/** How many of the jobs asked about, `ids`, are still under way: the question does not count one that ended while it is up. */
export function stillUnfinished(ids: readonly string[], jobs: readonly JobState[] | undefined): number {
  if (!jobs) return ids.length;
  const unfinished = new Set(unfinishedIds(jobs));
  return ids.filter((id) => unfinished.has(id)).length;
}

/**
 * Asks about the jobs under way until every one of them was agreed to: a job that starts while the question is up is
 * asked about too, with `changed`, even when the ones asked about have ended. `unfinished` is read again after each
 * answer. Answers the ids agreed to last (none when no job was under way), or null when the user went back.
 */
export async function agreeToCancel(
  unfinished: () => readonly string[],
  ask: (ids: readonly string[], changed: boolean) => Promise<boolean>,
): Promise<readonly string[] | null> {
  let agreed: readonly string[] = [];
  for (let ids = unfinished(); !ids.every((id) => agreed.includes(id)); ids = unfinished()) {
    if (!(await ask(ids, agreed.length > 0))) return null;
    agreed = ids;
  }
  return agreed;
}

/**
 * The agreement that still holds for a close of the project of `opening`, or null. It is about one close: the one it
 * asks the shell for, or, if that was stopped by a notice, the next one while that notice is `shown`.
 */
export function agreementFor(last: CloseAgreed | null, now: { opening: string; at: number; shown: SaveNotice | null }): CloseAgreed | null {
  if (!last || last.opening !== now.opening) return null;
  return (last.stop === null ? now.at - last.at < CLOSE_AGREED_MS : now.shown === last.stop) ? last : null;
}
