/**
 * Sends a request held by a Playwright route on to the core, for tests that change or hold its answer.
 */
import type { APIResponse, Route } from "playwright-core";

/** What `route.fetch()` takes. */
type FetchOptions = NonNullable<Parameters<Route["fetch"]>[0]>;

/** Kinds of failure the log names; anything else is "other". */
const FAILURES: [kind: string, text: RegExp][] = [
  ["ECONNRESET", /\bECONNRESET\b/],
  ["ECONNREFUSED", /\bECONNREFUSED\b/],
  ["ECONNABORTED", /\bECONNABORTED\b/],
  ["EPIPE", /\bEPIPE\b/],
  ["socket hang up", /\bsocket hang up\b/],
  ["timeout", /\bETIMEDOUT\b|\btimed out\b|\bTimeout \d+ms exceeded\b/],
  ["page or browser closed", /\bhas been closed\b|\bcontext disposed\b/],
];

/**
 * `route.fetch()` on a connection of its own. Tests use this instead of `route.fetch()`; a lint rule says so.
 *
 * `route.fetch()` keeps its connections and uses them again. The core closes one that was idle for 5 s (uvicorn's
 * default), and a request sent at that moment fails with "socket hang up". The route handler then ends with that
 * error, the page's request stays held with nobody to let it go, and the test waits for its answer until its time
 * limit. A browser sends such a request again by itself, so the app does not have this problem. Asked with
 * `connection: close`, the core ends the connection with its answer, so none is left to be used again.
 *
 * A failure is logged when it happens, because the test runner reports the error of a route handler only at the end of
 * the file. The log has no query, header or body, and only the kind of the error: its text can hold a part of the answer.
 *
 * @param route - The held request.
 * @param options - As for `route.fetch()`.
 * @returns The core's answer.
 * @throws What `route.fetch()` throws; nothing is sent a second time.
 */
export async function fetchRoute(route: Route, options: FetchOptions = {}): Promise<APIResponse> {
  const request = route.request();
  const started = Date.now();
  try {
    return await route.fetch({ ...options, headers: { ...(options.headers ?? request.headers()), connection: "close" } });
  } catch (error) {
    const text = (error instanceof Error ? error.message : String(error)).split("\n", 1)[0]!; // the next lines list the headers
    const reason = FAILURES.find(([, known]) => known.test(text))?.[0] ?? "other";
    const now = new Date();
    console.warn(
      `fetchRoute: ${request.method()} ${new URL(request.url()).pathname} failed at ${now.toISOString()} after ${now.getTime() - started} ms: ${reason}`,
    );
    throw error;
  }
}
