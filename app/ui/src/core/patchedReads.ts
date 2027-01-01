/**
 * The cached reads that events patch: the job list and the assistant's status and transcript. Kept apart from
 * the hooks in `queries.ts`, so that the tests run what the app runs: an event and a read of the same value have to
 * know of each other, or a change that comes during the read is lost.
 */
import type { CoreEvent } from "@komadirector/core-client";
import type { QueryClient } from "@tanstack/react-query";
import { type AssistantStatus, applyChanged, needsAssistantRefresh, upsertEntry } from "../assistant/model.ts";
import { type Job, type JobList, isFinished, removeJobs, upsert } from "../jobs/model.ts";
import { OPENING_NONE, OPENING_UNKNOWN, openingOf } from "./projectScope.ts";
import { MissedEntries, type ReadFor, readAssistantFor, takesEntry } from "./readFor.ts";
import { type AssistantEvent, ReadReplay, replayAssistant } from "./readReplay.ts";

/** What an event needs of the project on screen. */
interface ShownProject {
  opening: string;
  session: string;
  revision: number;
  untitled: boolean;
  hasContent: boolean;
}

/** Where the values are cached. */
export interface PatchedKeys {
  project: readonly string[];
  jobs: readonly string[];
  assistant: readonly string[];
}

/** The job list and the assistant of one core: how they are read, and how events change them. */
export class PatchedReads {
  /** The entries of the opening on screen that came before its status (`rereadStored`). */
  readonly missed = new MissedEntries();
  private readonly jobs = new ReadReplay<(list: JobList) => JobList>();
  /** The ids of the jobs seen as finished, and of those cleared: an answer can come after both (`jobsAnswered`). */
  private readonly ended = new Set<string>();
  private readonly cleared = new Set<string>();
  private readonly assistant = new ReadReplay<AssistantEvent>();
  private readonly queryClient: QueryClient;
  private readonly keys: PatchedKeys;

  constructor(queryClient: QueryClient, keys: PatchedKeys) {
    this.queryClient = queryClient;
    this.keys = keys;
  }

  /** The opening on screen now, which an assistant read belongs to (`ReadFor` H5). */
  assistantScope(): string {
    return openingOf(this.project()) ?? OPENING_UNKNOWN;
  }

  /** Reads the job list, with the job events that came meanwhile. */
  readJobs(read: () => Promise<JobList>): Promise<JobList> {
    return this.jobs.during(read, (list, patches) => {
      for (const job of list.jobs) this.noteEnded(job);
      return patches.reduce((patched, patch) => patch(patched), list);
    });
  }

  /** A job's new state or progress, from its event. The core can send the last one after the job was cleared. */
  jobChanged(job: Job): void {
    if (this.cleared.has(job.id)) {
      console.info("jobs: an event about a cleared job was ignored");
      return;
    }
    this.noteEnded(job);
    this.patchJobs((list) => upsert(list, job));
  }

  /** The jobs `ids` were removed from the list. */
  jobsCleared(ids: readonly string[]): void {
    for (const id of ids) this.cleared.add(id);
    this.patchJobs((list) => removeJobs(list, ids));
  }

  /**
   * Puts the jobs of an answer to a request (submit, retry, cancel, ...) into the cached list. The answer can come
   * after the events of what happened since: a job that was cleared stays away, one that has ended never becomes
   * unfinished again, also when the list no longer has it, and one that runs is not queued again.
   */
  jobsAnswered(jobs: readonly Job[]): void {
    const listed = this.queryClient.getQueryData<JobList>(this.keys.jobs)?.jobs ?? [];
    const runs = (id: string) => listed.some((job) => job.id === id && job.state === "running");
    const current = jobs.filter(
      (job) => !this.cleared.has(job.id) && (isFinished(job) || !this.ended.has(job.id)) && !(job.state === "queued" && runs(job.id)),
    );
    if (current.length < jobs.length) console.info(`jobs: a late answer about ${jobs.length - current.length} job(s) was ignored`);
    for (const job of current) this.noteEnded(job);
    this.queryClient.setQueryData<JobList>(this.keys.jobs, (list) => (list ? current.reduce(upsert, list) : list));
  }

  private noteEnded(job: Job): void {
    if (isFinished(job)) this.ended.add(job.id);
  }

  /** Changes the job list for an event: the cached one, and the answer of a read on its way. */
  patchJobs(patch: (list: JobList) => JobList): void {
    this.jobs.note(patch);
    this.queryClient.setQueryData<JobList>(this.keys.jobs, (list) => (list ? patch(list) : list));
  }

  /** Reads the assistant's status for the project on screen, with the assistant events that came meanwhile. */
  readAssistant(read: () => Promise<AssistantStatus>): Promise<ReadFor<AssistantStatus>> {
    return readAssistantFor(
      () => this.assistantScope(),
      () => {
        const scope = this.assistantScope();
        return this.assistant.during(read, (status, events) => replayAssistant(status, events, scope));
      },
      () => this.status(),
      () => console.info("assistant: the open project changed during a read; reading again"),
    );
  }

  /** A new assistant status. */
  assistantChanged(event: Extract<CoreEvent, { type: "assistant.changed" }>): void {
    this.assistant.note(event);
    const shown = this.status();
    const opening = this.project()?.session ?? null;
    // Without a cached status there is nothing to patch, and an event has no transcript to show instead: read it, also
    // after a first read that failed.
    if (shown === undefined || needsAssistantRefresh(shown, opening, event)) {
      console.info("assistant: refreshing after a status for another opening or instance, or before the first one was read");
      void this.queryClient.invalidateQueries({ queryKey: this.keys.assistant, exact: true });
      return;
    }
    // The event is for the opening on screen, and so is the status it patches (`needsAssistantRefresh`).
    this.patchAssistant((s) => ({ ...applyChanged(s, event.assistant), readFor: event.opening ?? s.readFor ?? opening ?? OPENING_NONE }));
  }

  /** A new or changed transcript entry. */
  assistantEntry(event: Extract<CoreEvent, { type: "assistant.entry" }>): void {
    this.assistant.note(event);
    // Only into the transcript of the opening it belongs to. One that comes before the status of the
    // opening on screen is not lost: the status is read once more after the read on its way.
    if (takesEntry(this.status(), event.opening, this.assistantScope(), this.missed)) {
      this.patchAssistant((s) => ({ ...upsertEntry(s, event.entry), readFor: s.readFor }));
    }
    // A user message in an empty untitled project counts as user work: re-read hasContent, also when
    // the project or the status is still being read.
    const project = this.project();
    const mayAddContent = project === undefined ||
      (project?.untitled && !project.hasContent && (event.opening === undefined || event.opening === project.opening));
    if (event.entry.kind === "user" && mayAddContent) void this.queryClient.invalidateQueries({ queryKey: this.keys.project });
  }

  private project(): ShownProject | null | undefined {
    return this.queryClient.getQueryData<ShownProject | null>(this.keys.project);
  }

  private status(): ReadFor<AssistantStatus> | undefined {
    return this.queryClient.getQueryData<ReadFor<AssistantStatus>>(this.keys.assistant);
  }

  private patchAssistant(patch: (status: ReadFor<AssistantStatus>) => ReadFor<AssistantStatus>): void {
    this.queryClient.setQueryData<ReadFor<AssistantStatus>>(this.keys.assistant, (s) => (s ? patch(s) : s));
  }
}
