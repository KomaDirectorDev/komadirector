/**
 * Releases held Playwright route handlers and waits for `unrouteAll({ behavior: "wait" })`
 * with a time limit, never hiding a test's own error.
 */
import type { BrowserContext, Page, Route } from "playwright-core";

/** Default time limit for waiting on in-flight route handlers to finish during cleanup. */
export const UNROUTE_WAIT_TIMEOUT_MS = 10_000;

/**
 * Non-matching sentinel URL registered synchronously while `unrouteAll({ behavior: "wait" })`
 * waits for active handlers to finish. Keeping Playwright's route list non-empty prevents
 * `_onRoute` from firing an unawaited second pattern-clearing IPC when the last held handler ends.
 */
const UNROUTE_GUARD_URL = "http://0.0.0.0/__komadirector_unroute_guard__";

/** Minimal `route` method signature used to install the non-matching cleanup guard. */
type RouteRegistrar = (url: string, handler: (route: Route) => Promise<void> | void) => Promise<unknown>;

/** Minimal `unroute` method signature used to remove only the cleanup guard. */
type RouteUnregistrar = (url: string) => Promise<void>;

/** Minimal Playwright target that supports `unrouteAll({ behavior: "wait" })`, `route`, and `unroute`. */
export type UnrouteTarget =
  | (Pick<Page, "unrouteAll" | "isClosed"> & { route: RouteRegistrar; unroute: RouteUnregistrar })
  | (Pick<BrowserContext, "unrouteAll"> & { route: RouteRegistrar; unroute: RouteUnregistrar });

/**
 * Runs every release callback, then clears routes and waits for in-flight handlers up to `timeoutMs`.
 *
 * Intended for `finally` blocks: releases held requests before waiting so `unrouteAll` cannot hang,
 * and catches any cleanup error or timeout (logging a warning that includes the caller's stack) so
 * a failing test always reports its own error rather than a cleanup failure.
 *
 * Safe to call right before adding new routes: while `unrouteAll({ behavior: "wait" })`
 * waits for held handlers to drain, a non-matching guard route is registered synchronously so
 * Playwright's `_onRoute` sees a non-empty route list and does not fire an unawaited second
 * `setNetworkInterceptionPatterns([])` behind our back; `unroute(UNROUTE_GUARD_URL)` then removes
 * only the idle guard, so even a timed-out cleanup that finishes later never clears routes added since.
 */
export async function unrouteAndWait(
  target: UnrouteTarget | undefined,
  release?: (() => void) | readonly (() => void)[],
  timeoutMs = UNROUTE_WAIT_TIMEOUT_MS,
): Promise<void> {
  // Capture the caller's stack synchronously before any await so warnings name the calling test line.
  const callSite = new Error("unrouteAndWait called here");
  const releasers = typeof release === "function" ? [release] : (release ?? []);
  for (const fn of releasers) {
    try {
      fn();
    } catch (error) {
      console.warn(`unrouteAndWait: release callback failed: ${String(error)}\n${callSite.stack ?? ""}`);
    }
  }
  if (!target) return;
  if ("isClosed" in target && target.isClosed()) return;
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    const cleanup = async (): Promise<void> => {
      const stopOld = target.unrouteAll({ behavior: "wait" });
      const addGuard = target.route(UNROUTE_GUARD_URL, (route) => route.continue());
      await Promise.all([stopOld, addGuard]);
      await target.unroute(UNROUTE_GUARD_URL);
    };
    const waiting = cleanup();
    // Prevent an unhandled rejection if the timeout wins the race.
    waiting.catch(() => undefined);
    await Promise.race([
      waiting,
      new Promise<never>((_, reject) => {
        timer = setTimeout(() => reject(new Error(`unrouteAll timed out after ${timeoutMs} ms`)), timeoutMs);
      }),
    ]);
  } catch (error) {
    console.warn(`unrouteAndWait: cleanup failed: ${String(error)}\n${callSite.stack ?? ""}`);
  } finally {
    if (timer) clearTimeout(timer);
  }
}
