/**
 * Re-checks unavailable plugins once when the browser reports that the network is back.
 *
 * Pure selection and coalescing logic (no React or DOM globals) so unit tests can verify which
 * plugins are asked, how bursts are coalesced, how an `online` event during an in-flight check
 * or plugin-list refetch is handled without double-checking or looping, and how checks behave
 * across project switches and shutdown.
 */
import type { PluginsView } from "./model.ts";

/** Delay to coalesce rapid `online` bursts (e.g., multiple OS network interfaces coming up) into one check. */
export const ONLINE_HEALTH_DEBOUNCE_MS = 200;

/**
 * IDs of every plugin currently shown as unavailable (`unavailableReason !== null`) that is already
 * trusted (`projectTrusted !== false`), regardless of runner (`in_process`, `process`, or `remote`).
 *
 * Healthy plugins (`unavailableReason === null`) and unconfirmed project-local packs
 * (`projectTrusted === false`) are excluded.
 */
export function unavailablePluginIds(view: PluginsView | undefined): string[] {
  if (!view) return [];
  return view.plugins
    .filter((p) => p.unavailableReason !== null && p.projectTrusted !== false)
    .map((p) => p.id);
}

/** Dependencies and timing knobs for `createOnlineHealthController`. */
export interface OnlineHealthControllerOptions {
  /** Reads the last known plugin list from the query cache without starting a fetch. */
  getPlugins: () => PluginsView | undefined;
  /** True while the plugin list query is currently fetching (default `() => false`). */
  isPluginsFetching?: () => boolean;
  /** Runs the same `/plugins/{id}/health` request that Check health uses. */
  checkHealth: (id: string, signal: AbortSignal) => Promise<unknown>;
  /** Called once after a batch of checks settles (unless disposed) to refresh the plugin list. */
  onSettled: () => void;
  /** Coalesce window for bursts of `online` events (default `ONLINE_HEALTH_DEBOUNCE_MS`). */
  debounceMs?: number;
  /** Timer scheduler (default `globalThis.setTimeout`). */
  setTimer?: (fn: () => void, ms: number) => ReturnType<typeof setTimeout>;
  /** Timer canceller (default `globalThis.clearTimeout`). */
  clearTimer?: (id: ReturnType<typeof setTimeout>) => void;
  /** Optional lifecycle hook called when a check batch begins. */
  onStart?: (ids: readonly string[]) => void;
  /** Optional error hook called when a plugin's health request fails (never for disposal aborts). */
  onError?: (id: string, error: unknown) => void;
}

/** Controller driving one-shot health checks of unavailable plugins on `online` events. */
export interface OnlineHealthController {
  /** Call when the browser emits `online`. */
  onOnline: () => void;
  /** Call when the browser emits `offline`. */
  onOffline: () => void;
  /** Call when the plugin list query succeeds, to run a check deferred while the list was unloaded or fetching. */
  onPluginsLoaded: () => void;
  /** Cancels any pending timer, aborts in-flight requests, and suppresses further callbacks. */
  dispose: () => void;
  /** True while at least one automatic health check is in flight. */
  isRunning: () => boolean;
}

function isHealthOk(result: unknown): boolean {
  return typeof result === "object" && result !== null && "status" in result && (result as { status?: unknown }).status === "ok";
}

/**
 * Creates a controller that checks unavailable plugins once after the browser comes back online:
 * - coalesces bursts of `online` events within `debounceMs`;
 * - if the plugin list has not been loaded yet or is currently fetching when `online` fires, checks any
 *   already-known unavailable plugins immediately and remembers the event to check newly unavailable
 *   plugins once when that read succeeds (without re-checking plugins already handled by the same event,
 *   and keeping the mark across a failed read until the next successful read);
 * - never doubles a check that is already running, and if `online` arrives during an in-flight check,
 *   runs at most one follow-up after it ends if the plugin is still unavailable;
 * - isolates per-plugin errors (e.g. a 404 after a project switch) and aborts cleanly on `dispose`.
 */
export function createOnlineHealthController(options: OnlineHealthControllerOptions): OnlineHealthController {
  const debounceMs = options.debounceMs ?? ONLINE_HEALTH_DEBOUNCE_MS;
  const isPluginsFetching = options.isPluginsFetching ?? (() => false);
  const setTimer = options.setTimer ?? ((fn, ms) => globalThis.setTimeout(fn, ms));
  const clearTimer = options.clearTimer ?? ((id) => globalThis.clearTimeout(id));

  let disposed = false;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let pendingRead: { handledByEvent: Set<string> } | null = null;
  const inFlight = new Set<string>();
  const recheckAfter = new Set<string>();
  const controllers = new Set<AbortController>();

  const cancelTimer = () => {
    if (timer !== null) {
      clearTimer(timer);
      timer = null;
    }
  };

  const startBatch = (ids: string[]) => {
    if (disposed || ids.length === 0) return;
    for (const id of ids) inFlight.add(id);
    const abort = new AbortController();
    controllers.add(abort);
    options.onStart?.(ids);

    const okIds = new Set<string>();
    void Promise.allSettled(
      ids.map(async (id) => {
        try {
          const result = await options.checkHealth(id, abort.signal);
          if (isHealthOk(result)) okIds.add(id);
        } catch (error) {
          if (!disposed && !abort.signal.aborted) {
            options.onError?.(id, error);
          }
        }
      }),
    ).finally(() => {
      controllers.delete(abort);
      const followUp: string[] = [];
      for (const id of ids) {
        inFlight.delete(id);
        if (recheckAfter.delete(id) && !okIds.has(id)) {
          followUp.push(id);
        }
      }
      if (disposed) return;
      options.onSettled();
      if (followUp.length > 0) {
        const stillUnavailable = new Set(unavailablePluginIds(options.getPlugins()));
        const nextIds = followUp.filter((id) => stillUnavailable.has(id) && !inFlight.has(id));
        startBatch(nextIds);
      }
    });
  };

  const run = (fromOnline: boolean, skipIds?: ReadonlySet<string>) => {
    if (disposed) return;
    const view = options.getPlugins();
    if (!view) {
      if (fromOnline) pendingRead = { handledByEvent: new Set() };
      return;
    }

    const candidates = unavailablePluginIds(view);
    const toCheck: string[] = [];
    for (const id of candidates) {
      if (skipIds?.has(id)) continue;
      if (inFlight.has(id)) recheckAfter.add(id);
      else toCheck.push(id);
    }

    // Only an `online` event may arm `pendingRead`; a refetch after `onSettled` never re-arms it.
    if (fromOnline) {
      pendingRead = isPluginsFetching() ? { handledByEvent: new Set(candidates) } : null;
    }
    startBatch(toCheck);
  };

  return {
    onOnline() {
      if (disposed) return;
      cancelTimer();
      timer = setTimer(() => {
        timer = null;
        run(true);
      }, debounceMs);
    },
    onOffline() {
      if (disposed) return;
      cancelTimer();
      pendingRead = null;
      recheckAfter.clear();
    },
    onPluginsLoaded() {
      if (disposed || !pendingRead) return;
      const { handledByEvent } = pendingRead;
      pendingRead = null;
      run(false, handledByEvent);
    },
    dispose() {
      disposed = true;
      cancelTimer();
      pendingRead = null;
      recheckAfter.clear();
      for (const c of controllers) c.abort();
      controllers.clear();
      inFlight.clear();
    },
    isRunning() {
      return inFlight.size > 0;
    },
  };
}
