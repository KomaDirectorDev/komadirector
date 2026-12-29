/**
 * Waits for a New, Open or Close chosen in the page to be over, for the UI and the Electron end-to-end tests.
 */
import type { ConsoleMessage, Page, Request, Response } from "playwright-core";

/** The core's route of each switch: New is `untitled`; Recent and Reopen Untitled are `open`. */
export type ProjectSwitch = "untitled" | "open" | "close";

/** `run` in ui/src/frame/projectCommands.ts logs this after the core's answer. "save finished (…)" is another line. */
const FINISHED = /^project: \S+ finished$/;

/**
 * Starts to listen for the page's next `/project/<command>` request and returns a function that waits until the page
 * has finished that command.
 *
 * What the page shows is not enough: the core's event can show the next project before the core has answered the
 * switch. Until the answer it refuses changes (409), and the page does not run another project command. The
 * page finishes the command after the answer, so both take the next step then. A refused switch fails at once.
 *
 * Call this before the action that sends the request. Without a request, an answer or an end, the wait fails after
 * `timeoutMs` and says which of them was missing.
 */
export function watchProjectSwitch(page: Page, command: ProjectSwitch, timeoutMs = 30_000): () => Promise<void> {
  const route = `/project/${command}`;
  let request: Request | undefined;
  let answer = "no answer came";
  let settle!: (error?: Error) => void;
  const over = new Promise<Error | undefined>((resolve) => (settle = resolve));

  const onRequest = (sent: Request) => {
    if (request || sent.method() !== "POST" || new URL(sent.url()).pathname !== route) return;
    request = sent;
  };
  const onResponse = (response: Response) => {
    if (!request || response.request() !== request) return;
    answer = `the answer was ${response.status()}`;
    if (response.status() >= 400) settle(new Error(`the core refused POST ${route}: ${response.status()}`));
  };
  const onFailed = (failed: Request) => {
    // Not an end by itself: Chromium also reports an answered Close (204) this way.
    if (request && failed === request) answer += `; the request ended with ${failed.failure()?.errorText ?? "an error"}`;
  };
  const onConsole = (message: ConsoleMessage) => {
    // Before the request it is the end of an earlier command. The page runs one at a time.
    if (request && FINISHED.test(message.text())) settle();
  };
  page.on("request", onRequest);
  page.on("response", onResponse);
  page.on("requestfailed", onFailed);
  page.on("console", onConsole);
  void over.then(() => {
    page.off("request", onRequest);
    page.off("response", onResponse);
    page.off("requestfailed", onFailed);
    page.off("console", onConsole);
  });

  return async () => {
    const timer = setTimeout(() => {
      const missing = request ? `${answer}, and the page did not say that the command finished` : "the page did not send it";
      settle(new Error(`waited ${timeoutMs} ms for POST ${route}: ${missing}`));
    }, timeoutMs);
    const error = await over;
    clearTimeout(timer);
    if (error) throw error;
  };
}

/**
 * Does `act`, which makes the page send one New, Open or Close, and waits until that is over (`watchProjectSwitch`).
 * Not for a command that stops first (a question, something not saved): only for the action that lets it go on.
 */
export async function projectSwitch(page: Page, command: ProjectSwitch, act: () => Promise<unknown>, timeoutMs?: number): Promise<void> {
  const finished = watchProjectSwitch(page, command, timeoutMs);
  await act();
  await finished();
}
