/**
 * Events that patch a cached read (jobs, the assistant), kept while a read of it is on its way.
 *
 * The core may make an answer before a change and deliver it after the change's event. The patch then had nothing to
 * go into (the first read), or the older answer replaced the patched value, and the change was lost. Reading again
 * is no way out: progress and transcript events can stream in, so every read would be followed by another. Instead
 * the events that came during a read are applied to its answer. One the answer already has is applied twice, which
 * changes nothing for good: the events after it are applied as well, or still on their way.
 */
import { type AssistantEntry, type AssistantStatus, applyChanged, isOlder, upsertEntry } from "../assistant/model.ts";
import type { CoreEvent } from "@komadirector/core-client";

/** The events of one cached read: noted as they come, applied to the answer of each read they came during. */
export class ReadReplay<E> {
  private readonly reads = new Set<E[]>();

  /** Notes an event for every read on its way. */
  note(event: E): void {
    for (const events of this.reads) events.push(event);
  }

  /**
   * Runs `read` and returns its answer with the events that came meanwhile applied (`apply`). Only promise steps
   * lie between that and the answer being stored, and an event is a task of its own, so none comes in between.
   */
  async during<T>(read: () => Promise<T>, apply: (answer: T, events: readonly E[]) => T): Promise<T> {
    const events: E[] = [];
    this.reads.add(events);
    try {
      return apply(await read(), events);
    } finally {
      this.reads.delete(events);
    }
  }
}

/** The events that patch the assistant's status and transcript. */
export type AssistantEvent = Extract<CoreEvent, { type: "assistant.changed" | "assistant.entry" }>;

/**
 * The assistant's answer with the events of its opening `scope` that came during the read. The answer already holds
 * everything up to the last status event that is not newer than it, so only what came after that one is applied: an
 * entry of a thread that was replaced before the answer does not come back. Nor is an approval the answer has as
 * decided asked again: its "pending" event is older than the answer, and the card would offer Allow and Deny.
 */
export function replayAssistant(answer: AssistantStatus, events: readonly AssistantEvent[], scope: string): AssistantStatus {
  const own = events.filter((e) => e.opening === undefined || e.opening === scope);
  const known = own.findLastIndex((e) => e.type === "assistant.changed" && !isOlder(answer, e.assistant));
  return own.slice(known + 1).reduce<AssistantStatus>(
    (status, e) => (e.type === "assistant.changed" ? applyChanged(status, e.assistant) : undecides(status, e.entry) ? status : upsertEntry(status, e.entry)),
    answer,
  );
}

/** Whether `entry` would turn an approval that `status` has as decided back into a pending one; the core never does. */
function undecides(status: AssistantStatus, entry: AssistantEntry): boolean {
  if (entry.kind !== "approval" || entry.status !== "pending") return false;
  const known = status.entries.find((e) => e.id === entry.id);
  return known?.kind === "approval" && known.status !== "pending";
}
