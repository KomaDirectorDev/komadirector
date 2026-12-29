/**
 * Asks again for something the core did not run because the open project was being switched.
 *
 * The core announces a new opening before it takes changes for it, so what the page asks for by itself as the project
 * shows can be refused (409 `ProjectChangedError`, nothing was run). Only for such requests: what the user clicked is
 * refused as before, and the user acts again. The opening a request names never changes here.
 */
import { CoreError } from "@komadirector/core-client";
import type { QueryClient } from "@tanstack/react-query";

/** The mutation key of New, Create, Open and Close: while one is pending, the core may refuse every other change. */
export const SWITCH_MUTATION = ["project-switch"] as const;

/** How long to wait for the end of a switch, and how often to ask again. */
export interface SwitchWaits {
  /** For a switch this page asked for: its answer comes after the core takes changes again. */
  limitMs: number;
  /**
   * Before each further try when this page has no switch under way: another client or the shell made it, or its answer
   * came just before the refusal. The core tells nobody when it takes changes again, so only a short wait is left.
   * There are as many further tries in all as entries here.
   */
  delaysMs: readonly number[];
}

const WAITS: SwitchWaits = { limitMs: 30_000, delaysMs: [250, 500, 1_000, 2_000] };

/** Resolves with true when `over` calls back, with false after `ms`; rejects when `signal` is aborted. */
function waitFor(ms: number, signal: AbortSignal, over: (done: () => void) => () => void = () => () => undefined): Promise<boolean> {
  return new Promise((resolve, reject) => {
    const end = (settle: () => void) => {
      clearTimeout(timer);
      stop();
      signal.removeEventListener("abort", aborted);
      settle();
    };
    const aborted = () => end(() => reject(signal.reason as Error));
    const timer = setTimeout(() => end(() => resolve(false)), ms);
    const stop = over(() => end(() => resolve(true)));
    signal.addEventListener("abort", aborted, { once: true });
  });
}

/**
 * Runs `ask`, and again after the switch when the core refused it for one. Any other failure, a switch that does not
 * end in time and the refusal of the last try reject with the core's reason.
 *
 * `stillWanted` is called at each such refusal. When its signal is aborted, by then or during the wait, `ask` is not
 * called again and this rejects with the signal's reason (an `AbortError`).
 */
export async function askAfterSwitch<T>(
  queryClient: QueryClient,
  ask: () => Promise<T>,
  stillWanted: () => AbortSignal,
  { limitMs, delaysMs }: SwitchWaits = WAITS,
): Promise<T> {
  const switching = () => queryClient.isMutating({ mutationKey: SWITCH_MUTATION }) > 0;
  for (let tries = 0; ; tries += 1) {
    try {
      return await ask();
    } catch (error) {
      if (!(error instanceof CoreError && error.type === "ProjectChangedError")) throw error;
      const signal = stillWanted();
      signal.throwIfAborted();
      const delay = delaysMs[tries];
      if (delay === undefined) throw error;
      console.info(`project: a request made by the page was not run during a switch; try ${tries + 2} follows`);
      if (!switching()) await waitFor(delay, signal);
      else if (!(await waitFor(limitMs, signal, (done) => queryClient.getMutationCache().subscribe(() => { if (!switching()) done(); })))) {
        console.warn("project: the switch did not end in time; the request is not made again");
        throw error;
      }
    }
  }
}
