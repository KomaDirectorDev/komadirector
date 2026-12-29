// Re-adding routes immediately after `unrouteAndWait` must not lose interception or fail `route.continue()`.
// Uses a plain local HTTP server (no app, no Python core) across many rounds in each Playwright engine.
import assert from "node:assert/strict";
import http from "node:http";
import { after, before, describe, test } from "node:test";
import type { Browser } from "playwright-core";
import { BROWSERS, browserNames, unrouteAndWait } from "./harness.ts";

const ROUNDS = 25;
const STEP_TIMEOUT_MS = 5_000;

async function withTimeout<T>(promise: Promise<T>, label: string): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([
      promise,
      new Promise<never>((_, reject) => {
        timer = setTimeout(() => reject(new Error(`timed out after ${STEP_TIMEOUT_MS} ms: ${label}`)), STEP_TIMEOUT_MS);
      }),
    ]);
  } finally {
    if (timer) clearTimeout(timer);
  }
}

for (const name of browserNames) {
  describe(`unrouteAndWait immediate re-route (${name})`, () => {
    let server: http.Server;
    let base: string;
    let browser: Browser;

    before(async () => {
      server = http.createServer((req, res) => {
        res.writeHead(200, { "content-type": "text/plain" });
        res.end(req.url ?? "/");
      });
      await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
      const address = server.address();
      assert.ok(address && typeof address !== "string", "local server must bind a port");
      base = `http://127.0.0.1:${address.port}`;
      browser = await BROWSERS[name]!.launch();
    });

    after(async () => {
      await browser?.close();
      if (server) {
        server.closeAllConnections();
        await new Promise<void>((resolve) => server.close(() => resolve()));
      }
    });

    test("adding routes immediately after unrouteAndWait on a Page never hits route.continue Assertion error", async () => {
      const context = await browser.newContext();
      const page = await context.newPage();
      try {
        await page.goto(`${base}/`, { timeout: STEP_TIMEOUT_MS });
        const fetches: Array<{ round: number; promise: Promise<string> }> = [];
        for (let i = 0; i < ROUNDS; i++) {
          let release!: () => void;
          const gate = new Promise<void>((resolve) => (release = resolve));
          let hit!: () => void;
          const seen = new Promise<void>((resolve) => (hit = resolve));
          let routeError: unknown;

          await page.route("**/api/a*", async (route) => {
            hit();
            await gate;
            try {
              await route.continue();
            } catch (error) {
              routeError = error;
            }
          });
          await page.route("**/api/b*", async (route) => {
            await route.continue();
          });

          const fetched = page.evaluate(async (url) => {
            const response = await fetch(url);
            return response.text();
          }, `${base}/api/a?round=${i}`);
          fetches.push({ round: i, promise: fetched });

          await withTimeout(seen, `${name} round ${i} route interception`);
          // Immediately loop to add routes again after unrouteAndWait, with no awaits in between.
          await unrouteAndWait(page, release, STEP_TIMEOUT_MS);
          assert.equal(routeError, undefined, `${name} round ${i}: route.continue failed: ${String(routeError)}`);
        }
        for (const { round, promise } of fetches) {
          const body = await withTimeout(promise, `${name} round ${round} fetch completion`);
          assert.equal(body, `/api/a?round=${round}`, `${name} round ${round}: unexpected response body`);
        }
      } finally {
        await context.close();
      }
    });
  });
}
