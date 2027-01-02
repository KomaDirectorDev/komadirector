/** Holds back one answer of the core, with limits on every wait and the reason when the hold itself fails. */
import type { APIResponse, Page } from "playwright-core";
import { fetchRoute, unrouteAndWait } from "./harness.ts";

/** How long a test waits for the held request, or for its answer to reach the page. */
const LIMIT_MS = 15_000;

/** An answer that the core has given, or will give, and that the page does not get before `release`. */
export interface HeldAnswer {
  /** The core's answer, once the page has asked; fails when the page does not ask in time or the request fails. */
  answered(): Promise<APIResponse>;
  /** Lets the answer go and removes the page's routes; for a `finally`, so it does not hide the test's own error. */
  release(): Promise<void>;
  /** After `release`: waits until the page has the answer, or has cancelled the request; fails when it was not sent. */
  delivered(): Promise<void>;
}

/** A promise that is settled from outside. */
function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void; reject: (reason: unknown) => void } {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((yes, no) => {
    resolve = yes;
    reject = no;
  });
  return { promise, resolve, reject };
}

/** `promise`, or an error that names `what` after `LIMIT_MS`. */
async function within<T>(promise: Promise<T>, what: string): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([
      promise,
      new Promise<never>((_, reject) => {
        timer = setTimeout(() => reject(new Error(`timed out after ${LIMIT_MS} ms waiting for ${what}`)), LIMIT_MS);
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

/** Holds the answer to the page's first `method` request whose URL `matches`; the core gets the request at once. */
export async function holdAnswer(page: Page, method: string, matches: (url: URL) => boolean): Promise<HeldAnswer> {
  const released = deferred<void>();
  const answer = deferred<APIResponse>();
  const delivery = deferred<void>();
  // A failure is reported by the wait that needs it; without one it must not end the test process.
  answer.promise.catch(() => undefined);
  delivery.promise.catch(() => undefined);
  let holding = false;
  await page.route(matches, async (route) => {
    const request = route.request();
    if (holding || request.method() !== method) return route.continue();
    holding = true;
    try {
      const response = await fetchRoute(route);
      answer.resolve(response);
      await released.promise;
      if (request.failure() === null) {
        await route.fulfill({ response });
        await (await request.response())?.finished();
      } else {
        // The page cancelled the request while it was held. The route still has to be settled: the cleanup waits for it.
        await route.abort().catch(() => undefined);
      }
      delivery.resolve();
    } catch (error) {
      answer.reject(error);
      await route.abort().catch(() => undefined);
      // Cancelled at the moment of the answer: there is nobody to answer then, and that is no failure.
      if (request.failure() === null) delivery.reject(error);
      else delivery.resolve();
    }
  });
  return {
    answered: () => within(answer.promise, `the held ${method} request`),
    async release() {
      const started = Date.now();
      await unrouteAndWait(page, released.resolve);
      console.log(`holdAnswer: routes removed after ${Date.now() - started} ms`);
    },
    delivered: () => within(delivery.promise, `the page to get the held ${method} answer`),
  };
}
