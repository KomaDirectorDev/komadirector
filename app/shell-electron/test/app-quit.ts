// Waiting for an app under test to quit, in two parts. The app's own quit has to be over soon: its shell log
// says so. Its process may stay for longer: on a busy machine Windows was seen to take over a minute to clear away an
// app that had stopped its core and used no CPU any more. Only the first part tells whether the app did what it was
// asked, so a request the app ignores is never mistaken for a process that is slow to go.
import { setTimeout as sleep } from "node:timers/promises";

/** An app that was asked to quit. */
export interface QuittingApp {
  /** All that its shell has logged so far. */
  shellLog(): Promise<string>;
  /** What its processes and threads are doing and the end of its logs, for a failure. */
  state(): Promise<string>;
  /** Resolves when its process has gone. */
  exited: Promise<unknown>;
}

/** How long the app may take, in milliseconds. */
export interface QuitLimits {
  /** Until its quit is over: the window closed and the core stopped. */
  quit: number;
  /** After that, until its process has gone; past `slow` a line in the test output says how long it took. */
  gone: number;
  slow: number;
}

export const QUIT_LIMITS: QuitLimits = { quit: 20_000, gone: 90_000, slow: 20_000 };

/**
 * How far the quit that was asked for when the shell's log was `asked` characters long has come. `ignored`: no quit has
 * begun since; `begun`: the core has not stopped; `refused`: the core refused, so the app stays open; `over`: the core
 * has stopped, or was killed because it did not. `early`: a quit began before the app was asked this time.
 */
export function quitProgress(shellLog: string, asked: number): "ignored" | "early" | "begun" | "refused" | "over" {
  const begins = " main: quitting: stopping the core";
  const since = shellLog.slice(asked);
  const at = since.lastIndexOf(begins);
  if (at < 0) {
    // One that the core refused left the app open, and is no sign that the app is quitting.
    const before = shellLog.slice(0, asked);
    const last = before.lastIndexOf(begins);
    return last >= 0 && !shellLog.slice(last).includes(" main: quitting: the core refused") ? "early" : "ignored";
  }
  const rest = since.slice(at);
  if (/ main: quitting: (core stopped|the core was killed)/.test(rest)) return "over";
  return rest.includes(" main: quitting: the core refused") ? "refused" : "begun";
}

/**
 * Waits for the quit that was asked for when the shell's log was `asked` characters long, then for the process to go.
 * Fails when either takes too long, or when the process goes without that quit. The app is recorded before this
 * rejects, so a caller's clean-up, which asks the app to quit once more, can not change what is found here.
 */
export async function waitForQuit(app: QuittingApp, asked: number, limits: Partial<QuitLimits> = {}): Promise<void> {
  const { quit, gone, slow } = { ...QUIT_LIMITS, ...limits };
  let exited = false;
  const exit = app.exited.then(() => void (exited = true));
  const fail = async (why: string): Promise<never> => {
    const since = (await app.shellLog()).slice(asked).trimEnd();
    console.warn(`quit: ${why}; shell log since the app was asked:\n${since || "(nothing)"}\n${await app.state()}`);
    throw new Error(`the app did not quit: ${why}`);
  };

  const began = Date.now();
  for (;;) {
    const last = exited || Date.now() - began >= quit; // before the log is read, so that its last lines count
    const progress = quitProgress(await app.shellLog(), asked);
    if (progress === "over") break;
    if (last) await fail(`its quit was not over ${exited ? "when its process ended" : `within ${quit / 1000} s`} (${progress})`);
    await Promise.race([exit, sleep(100)]);
  }
  const over = Date.now();
  const timer = new AbortController();
  try {
    await Promise.race([exit, sleep(gone, undefined, { signal: timer.signal })]);
  } finally {
    timer.abort();
  }
  const took = Date.now() - over;
  if (!exited) await fail(`its quit was over, but its process was still there ${gone / 1000} s later`);
  if (took > slow) console.warn(`quit: the app's quit was over, but its process took ${(took / 1000).toFixed(1)} s more to go away`);
}
