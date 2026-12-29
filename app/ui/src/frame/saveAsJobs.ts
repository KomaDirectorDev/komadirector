/**
 * Save as with jobs the user agreed to cancel. The core cancels only the jobs the request names; while
 * another one is unfinished it refuses with `JobsNotConfirmedError` and cancels nothing.
 */
import { CoreError } from "@komadirector/core-client";

/** What `saveAsWithJobs` needs from the frame. */
export interface SaveAsWithJobs<T> {
  /** Sends the Save as that may cancel these jobs. */
  send: (jobs: readonly string[]) => Promise<T>;
  /** Reads the ids of the unfinished jobs from the core. */
  unfinished: () => Promise<string[]>;
  /** Shows the jobs of now, some of them new, and answers whether the user agrees to cancel them. */
  ask: (jobs: readonly string[]) => Promise<boolean>;
}

/**
 * Saves with `confirmed` as the jobs to cancel, and asks again whenever a job the user has not seen is unfinished.
 * Null when the user does not agree: nothing was cancelled or saved. Every other error reaches the caller.
 */
export async function saveAsWithJobs<T>({ send, unfinished, ask }: SaveAsWithJobs<T>, confirmed: readonly string[]): Promise<T | null> {
  let jobs = confirmed;
  let sentAgain = false;
  for (;;) {
    try {
      return await send(jobs);
    } catch (reason) {
      if (!(reason instanceof CoreError && reason.type === "JobsNotConfirmedError")) throw reason;
      const now = await unfinished();
      if (now.every((id) => jobs.includes(id))) {
        // The new job ended before the list was read: nothing to ask. Only once in a row, so a list that
        // never shows the job the core means ends with the core's reason instead of asking it forever.
        if (sentAgain) throw reason;
        sentAgain = true;
        console.info("project: Save as was refused for a new job that has ended; sent again");
        continue;
      }
      sentAgain = false;
      console.info(`project: Save as refused, jobs started since the question; asking again for ${now.length} job(s)`);
      if (!(await ask(now))) return null;
      jobs = now;
    }
  }
}
