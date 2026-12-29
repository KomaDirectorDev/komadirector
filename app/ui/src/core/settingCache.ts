/**
 * Settings cache coordination for writes racing with `GET /settings`.
 *
 * Uses TanStack Query's own cancellation and invalidation so a read that began before a write
 * never replaces the written key, other settings still load while a first write waits, a failed
 * read leaves the written value in place, and session-scoped values (such as `assistant.mode`)
 * never come from a seeded write answer until a real read succeeds.
 */
import type { QueryClient, QueryKey } from "@tanstack/react-query";
import type { AssistantStatus } from "../assistant/model.ts";
import { type CoreKey, type SettingKey, keys } from "./coreLaunch.ts";
import { type ReadFor, needsReadAfterWrite } from "./readFor.ts";

/**
 * Scope tag for a cache entry seeded from a setting write's answer before any `GET /settings` has
 * succeeded. Never equals any project session ID or `null`, so `ifReadFor` hides session-scoped
 * values (such as `assistant.mode`) until a real read succeeds.
 */
export const SEEDED_SETTINGS_SCOPE = "\0seeded";

/** Minimal shape of a cached settings snapshot needed by setting writes. */
export interface CachedSettings {
  values: Record<string, unknown>;
  assistantModeRevision: number;
}

/** Context passed from `beforeSettingWrite` to `afterSettingWrite` and `onSettingWriteError`. */
export interface SettingWriteContext {
  hadData: boolean;
  previous: unknown;
  skipped: boolean;
  cancelledRead: boolean;
}

/** Shared arguments for a setting write's lifecycle hooks. */
export interface SettingWriteParams {
  queryClient: QueryClient;
  queryKey: QueryKey;
  key: string;
  /** `key` of this core launch: what the core is known to have of it is kept under this. */
  settingKey: SettingKey;
  origin: string | null;
  sessionScoped: boolean;
  isLatest: () => boolean;
  shownSession: () => string | null;
  onCancelRead?: (when: "before" | "after") => void;
}

/**
 * Returns the cached settings' `assistantModeRevision`, or `0` when nothing is cached or the
 * entry is only a seed from a non-session-scoped write (`SEEDED_SETTINGS_SCOPE`). While the
 * mode itself is hidden by the seed, its revision must not be used either.
 */
export function settingsModeRevision(cached: ReadFor<CachedSettings> | undefined): number {
  return cached && cached.readFor !== SEEDED_SETTINGS_SCOPE ? cached.assistantModeRevision : 0;
}

/**
 * The newest assistant mode choice revision the core has reported to this UI: `GET /settings` and
 * every settings write answer with it, and so does the assistant status. One counter in the core, so the
 * higher of the two is the newer.
 */
export function modeRevision(queryClient: QueryClient, core: CoreKey): number {
  const settings = settingsModeRevision(queryClient.getQueryData<ReadFor<CachedSettings>>(keys.settings(core)));
  const status = queryClient.getQueryData<AssistantStatus>(keys.assistant(core))?.modeRevision ?? 0;
  return Math.max(settings, status);
}

/** What the core has of a setting; `view` is its answer when it took a write, to show if nothing was read yet. */
interface CoreValue {
  value: unknown;
  view?: CachedSettings;
}

/**
 * What the core has of each setting while writes of it follow one another and the page shows a later choice:
 * the value shown before the first of them, then that of each write the core took. A refused last write goes back to
 * it. The last write of the row removes it. Not used for the assistant mode, whose writes are not in order.
 */
const coreValues = new Map<SettingKey, CoreValue>();

/** Shows `value` ahead of the core's answer, when settings are cached, and keeps what was shown before it. */
export function showSetting<T extends CachedSettings>(
  { queryClient, queryKey, key, settingKey }: Pick<SettingWriteParams, "queryClient" | "queryKey" | "key" | "settingKey">,
  value: unknown,
): void {
  const cached = queryClient.getQueryData<ReadFor<T>>(queryKey);
  if (cached === undefined) return;
  if (!coreValues.has(settingKey)) coreValues.set(settingKey, { value: cached.values[key] });
  queryClient.setQueryData<ReadFor<T>>(queryKey, { ...cached, values: withValue(cached.values, key, value) });
}

/** `values` with `key` set, or without it when `value` is undefined (not stored: the setting reads as its fallback). */
function withValue(values: Record<string, unknown>, key: string, value: unknown): Record<string, unknown> {
  const changed = { ...values };
  if (value === undefined) delete changed[key];
  else changed[key] = value;
  return changed;
}

/**
 * Cancels any in-flight read of `queryKey`, returning whether a read was in flight and therefore
 * needs a fresh post-write read.
 */
export async function cancelSettingsRead(queryClient: QueryClient, queryKey: QueryKey): Promise<boolean> {
  const wasFetching = queryClient.isFetching({ queryKey, exact: true }) > 0;
  await queryClient.cancelQueries({ queryKey, exact: true });
  return wasFetching;
}

/**
 * Installs a successful setting write into the cached settings snapshot.
 *
 * When nothing is cached yet and the write is not session-scoped, seeds the cache from the write's
 * own `SettingsView` answer with `readFor: SEEDED_SETTINGS_SCOPE` so non-session-scoped keys stay
 * available even if a follow-up read fails while session-scoped values stay hidden until a real
 * read succeeds. When `sessionScoped` is true and nothing is cached, returns `undefined` so modes
 * behave identically to `main` until a read succeeds.
 */
export function applySettingWrite<T extends CachedSettings>(
  cached: ReadFor<T> | undefined,
  view: T,
  key: string,
  value: unknown,
  sessionScoped: boolean,
): ReadFor<T> | undefined {
  if (!cached) {
    if (sessionScoped) return undefined;
    return { ...view, values: withValue(view.values, key, value), readFor: SEEDED_SETTINGS_SCOPE };
  }
  if (!sessionScoped) {
    return { ...cached, values: withValue(cached.values, key, value) };
  }
  // The mode is what the core says, not what was asked: the answer may already show another
  // client's newer choice, and a cache newer than the answer is kept.
  if (view.assistantModeRevision < cached.assistantModeRevision) return cached;
  return { ...cached, values: withValue(cached.values, key, view.values[key]), assistantModeRevision: view.assistantModeRevision };
}

/**
 * Restores a setting key in the cached settings snapshot after a refused write.
 */
export function revertSettingWrite<T extends CachedSettings>(
  cached: ReadFor<T> | undefined,
  key: string,
  previous: unknown,
): ReadFor<T> | undefined {
  return cached && { ...cached, values: withValue(cached.values, key, previous) };
}

/**
 * Runs before a setting write goes out (`onMutate`).
 *
 * Cancels an in-flight read only when settings are already cached so that while a first write waits
 * for its answer, an in-flight initial read can still populate all other settings.
 */
export async function beforeSettingWrite<T extends CachedSettings>(
  params: SettingWriteParams & { value: unknown },
): Promise<SettingWriteContext> {
  const { queryClient, queryKey, key, value, origin, sessionScoped, isLatest, shownSession, onCancelRead } = params;
  if (queryClient.getQueryData<ReadFor<T>>(queryKey) === undefined) {
    return { hadData: false, previous: undefined, skipped: false, cancelledRead: false };
  }
  const cancelledRead = await cancelSettingsRead(queryClient, queryKey);
  if (cancelledRead) onCancelRead?.("before");
  if (!isLatest() || (sessionScoped && origin !== shownSession())) {
    return { hadData: true, previous: undefined, skipped: true, cancelledRead };
  }
  const existing = queryClient.getQueryData<ReadFor<T>>(queryKey);
  if (existing === undefined) {
    return { hadData: false, previous: undefined, skipped: false, cancelledRead };
  }
  const previous = existing.values[key];
  if (sessionScoped) queryClient.setQueryData<ReadFor<T>>(queryKey, { ...existing, values: { ...existing.values, [key]: value } });
  else showSetting<T>(params, value);
  return { hadData: true, previous, skipped: false, cancelledRead };
}

/**
 * Runs after a setting write succeeds (`onSuccess`).
 *
 * Cancels any pre-write read still in flight, installs the write into the cache, and triggers a
 * fresh post-write read when needed so other keys and session-scoped values stay current. When a later
 * write of the setting waits, only what the core took is kept, for that one to go back to.
 */
export async function afterSettingWrite<T extends CachedSettings>(
  params: SettingWriteParams & {
    view: T;
    value: unknown;
    context?: SettingWriteContext | undefined;
    clearPending?: () => void;
    clearError?: () => void;
  },
): Promise<void> {
  const { queryClient, queryKey, key, settingKey, view, value, origin, sessionScoped, isLatest, shownSession, onCancelRead, context, clearPending, clearError } = params;
  if (!sessionScoped) coreValues.set(settingKey, { value, view });
  if (!isLatest()) return;
  const hadReadInFlight = await cancelSettingsRead(queryClient, queryKey);
  if (hadReadInFlight) onCancelRead?.("after");
  if (!isLatest()) return;
  clearError?.();
  if (sessionScoped && origin !== shownSession()) {
    clearPending?.();
    await queryClient.invalidateQueries({ queryKey });
    return;
  }
  queryClient.setQueryData<ReadFor<T>>(queryKey, (s) => applySettingWrite(s, view, key, value, sessionScoped));
  if (!sessionScoped) coreValues.delete(settingKey);
  const updated = queryClient.getQueryData<ReadFor<T>>(queryKey);
  if (needsReadAfterWrite(updated, shownSession(), sessionScoped)) {
    await queryClient.invalidateQueries({ queryKey });
  } else if (context?.cancelledRead || hadReadInFlight || updated?.readFor === SEEDED_SETTINGS_SCOPE) {
    void queryClient.invalidateQueries({ queryKey, exact: true });
  }
  if (isLatest()) clearPending?.();
}

/**
 * Runs after a setting write fails (`onError`).
 *
 * Goes back to what the core has (`coreValues`), also when nothing was read yet but an earlier write was
 * taken; the assistant mode restores its own optimistic update. Cancels any pre-write read still in
 * flight before invalidating, so a write whose answer was lost never joins an older pre-write read.
 */
export async function onSettingWriteError<T extends CachedSettings>(
  params: SettingWriteParams & {
    error: unknown;
    context?: SettingWriteContext | undefined;
    clearPending?: () => void;
    setError?: (error: Error) => void;
  },
): Promise<void> {
  const { queryClient, queryKey, key, settingKey, error, origin, sessionScoped, isLatest, shownSession, context, clearPending, setError } = params;
  if (!isLatest()) return;
  clearPending?.();
  if (sessionScoped && origin !== shownSession()) {
    await cancelSettingsRead(queryClient, queryKey);
    await queryClient.invalidateQueries({ queryKey });
    return;
  }
  setError?.(error instanceof Error ? error : new Error(String(error)));
  if (!sessionScoped) {
    const known = coreValues.get(settingKey);
    coreValues.delete(settingKey);
    if (known) {
      queryClient.setQueryData<ReadFor<T>>(queryKey, (s) =>
        s || !known.view ? revertSettingWrite(s, key, known.value) : applySettingWrite<T>(undefined, known.view as T, key, known.value, false),
      );
    }
  } else if (context && !context.skipped && context.hadData) {
    queryClient.setQueryData<ReadFor<T>>(queryKey, (s) => revertSettingWrite(s, key, context.previous));
  }
  await cancelSettingsRead(queryClient, queryKey);
  await queryClient.invalidateQueries({ queryKey });
}

/**
 * Sends a write of a setting that is shown only once the core has taken it (a default plugin decides which plugin
 * runs, so it is not shown ahead), with the same rules after the answer as every other setting. Rejects with
 * the reason when the core refused it.
 */
export async function writeSettingShownWhenTaken<T extends CachedSettings>(params: SettingWriteParams & { value: unknown }, send: () => Promise<T>): Promise<void> {
  let view: T;
  try {
    view = await send();
  } catch (error) {
    await onSettingWriteError<T>({ ...params, error });
    throw error;
  }
  await afterSettingWrite<T>({ ...params, view });
}
