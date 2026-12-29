/**
 * Cached reads that belong to one project (the assistant's status, the settings with its permission mode),
 * stored together with the project they were read for.
 *
 * The note is part of the cached value, never kept beside the cache. A read that was replaced while the open
 * project changed still runs to its end: it reads again for the new project, but TanStack Query drops what it
 * returns. When the note was kept apart, that dropped read marked the last project's value, still in the cache,
 * as the new project's, and the last project's conversation and Auto were on screen in the new one.
 */
import type { QueryClient } from "@tanstack/react-query";
import { type AssistantStatus, readInScope, readNewer } from "../assistant/model.ts";

/** A value with the project opening it was read for (`null`, `none`: no project open; see each reader's scope). */
export type ReadFor<T> = T & { readonly readFor: string | null };

/**
 * Reads a value for the project on screen (`scopeNow`) and returns it with that project noted; read again when
 * the project changed meanwhile (`readInScope`). It changes nothing else, so a dropped read leaves no trace.
 */
export async function readForScope<T extends object>(scopeNow: () => string | null, read: () => Promise<T>, onReread?: () => void): Promise<ReadFor<T>> {
  const { value, scope } = await readInScope(scopeNow, read, onReread);
  return { ...value, readFor: scope };
}

/**
 * Reads the assistant's status for the project on screen. What the cache holds is kept only when it is newer and
 * of the same project (`newerStatus`): the last project's status is never returned for this one.
 */
export function readAssistantFor(
  scopeNow: () => string | null,
  read: () => Promise<AssistantStatus>,
  cached: () => ReadFor<AssistantStatus> | undefined,
  onReread?: () => void,
): Promise<ReadFor<AssistantStatus>> {
  return readNewer(() => readForScope(scopeNow, read, onReread), cached);
}

/** The cached value when it was read for `scope`, else undefined: another project's value is not shown. */
export function ifReadFor<T extends object>(value: ReadFor<T> | undefined, scope: string | null): ReadFor<T> | undefined {
  return value?.readFor === scope ? value : undefined;
}

/**
 * The opening whose transcript entry was not taken because its status was not cached yet (`note`). The read on
 * its way may have been answered before that entry was made, so once it is stored the status is read once more
 * (`take`). Not at once: entries can stream in, and each would replace the read before it was answered. After
 * that read the status is cached, entries are taken again and nothing is noted, so this ends.
 */
export class MissedEntries {
  private opening: string | null = null;

  /** Notes an entry of `opening` that was not taken. */
  note(opening: string): void {
    this.opening = opening;
  }

  /** Whether an entry of `opening` was missed; asked once per stored read, which forgets it. */
  take(opening: string | null): boolean {
    const missed = this.opening !== null && this.opening === opening;
    if (missed) this.opening = null;
    return missed;
  }
}

/**
 * Whether an assistant entry of `eventOpening` can go into the cached status. If not, and it is of the opening on
 * screen, it is noted in `missed`; an entry of any other opening is dropped: its status is read when it is shown.
 */
export function takesEntry(cached: ReadFor<object> | undefined, eventOpening: string | undefined, shownOpening: string, missed: MissedEntries): boolean {
  if (cached !== undefined && (eventOpening === undefined || eventOpening === cached.readFor)) return true;
  if (eventOpening !== undefined && eventOpening === shownOpening) missed.note(eventOpening);
  return false;
}

/** A cached read that belongs to one project: its key and the project on screen now. */
export interface ScopedRead {
  key: readonly string[];
  scope: string | null;
  /** For the assistant: the entries missed while its read was on its way. */
  missed?: MissedEntries;
}

/**
 * Reads again after an answer of `queryHash` was stored, when it is not good enough:
 * - it was read for a project that is no longer on screen. The read checks that before it returns
 *   (`readForScope`), but the query stores the answer a few promise steps later. A project that arrives in between
 *   finds a read on its way without data, so the refetch it asks for joins that read, and the answer stays hidden.
 *   Ends: each further read needs another switch;
 * - an entry of its opening was missed meanwhile (`MissedEntries`).
 */
export function rereadStored(queryClient: QueryClient, queryHash: string, reads: readonly ScopedRead[]): void {
  for (const { key, scope, missed } of reads) {
    if (queryHash !== JSON.stringify(key)) continue;
    const stored = queryClient.getQueryData<ReadFor<object>>(key);
    if (stored === undefined) continue;
    const misfiled = stored.readFor !== scope;
    if (!misfiled && !missed?.take(scope)) continue;
    console.info(`${key[2]}: ${misfiled ? "stored an answer read for another project" : "an entry came before its status"}; reading again`);
    void queryClient.invalidateQueries({ queryKey: key, exact: true });
  }
}

/**
 * Whether the settings must be read after a write was answered: nothing is cached, or, for a value of one project
 * session, the last project's settings still are (the write cancelled the read that would have replaced them).
 */
export function needsReadAfterWrite(cached: ReadFor<object> | undefined, session: string | null, sessionScoped: boolean): boolean {
  return cached === undefined || (sessionScoped && cached.readFor !== session);
}
