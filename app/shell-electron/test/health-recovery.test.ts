// Electron e2e tests: transient /health failure on reload recovers automatically
// via bounded retry, and exhausted retries expose Reconnect and Restart core even while the shell
// reports ready.
import assert from "node:assert/strict";
import { after, describe, test } from "node:test";
import type { Page } from "playwright-core";
import { unrouteAndWait } from "../../test/route-cleanup.ts";
import { corePid, cspViolations, type Launched, launch } from "./launch.ts";

interface CoreEndpoint {
  baseUrl: string;
  token: string;
}

const getEndpoint = (page: Page): Promise<CoreEndpoint | undefined> =>
  page.evaluate(async () => {
    const w = window as unknown as {
      komaDirectorShell: { invoke(c: string, a: null): Promise<{ ok: boolean; value: { endpoint?: CoreEndpoint } }> };
    };
    return (await w.komaDirectorShell.invoke("core.status", null)).value.endpoint;
  });

async function waitText(page: Page, id: string, expected: string | RegExp, timeout = 30_000): Promise<void> {
  await page.locator(`[data-testid=${id}]`).filter({ hasText: expected }).waitFor({ timeout });
}

async function connected(page: Page): Promise<void> {
  await waitText(page, "core-state", /^ready$/);
  await waitText(page, "core-health", /^api \d+$/);
  await waitText(page, "core-events", /^open$/);
}

describe("core health recovery on reload", () => {
  let shell: Launched;
  after(async () => {
    await shell?.close();
  });

  test("aborting one /health request on reload recovers automatically without restarting the core", async () => {
    shell = await launch();
    const { app, page } = shell;
    await connected(page);

    const pidBefore = await corePid(app);
    const tokenBefore = (await getEndpoint(page))?.token;
    assert.ok(pidBefore && tokenBefore);

    let healthCalls = 0;
    const handler = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      healthCalls += 1;
      if (healthCalls === 1) {
        await route.abort("failed");
        return;
      }
      await route.continue();
    };
    await page.route("**/health", handler);
    try {
      await page.reload();
      await connected(page);
    } finally {
      await unrouteAndWait(page);
    }

    assert.ok(healthCalls >= 2, `expected at least 2 /health requests (1 aborted + 1 retry), got ${healthCalls}`);
    assert.equal(await corePid(app), pidBefore, "healthy core must not be restarted for a transient /health failure");
    assert.equal((await getEndpoint(page))?.token, tokenBefore);
    assert.deepEqual(await cspViolations(app), []);
    assert.equal(await app.evaluate(({ BrowserWindow }) => BrowserWindow.getFocusedWindow() !== null), false);
  });

  test("exhausted /health retries show Reconnect and Restart core while shell is ready, and Reconnect recovers", async () => {
    const { app, page } = shell;
    const pidBefore = await corePid(app);
    const tokenBefore = (await getEndpoint(page))?.token;
    assert.ok(pidBefore && tokenBefore);

    let blockHealth = true;
    let healthCalls = 0;
    const handler = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      healthCalls += 1;
      if (blockHealth) {
        await route.abort("failed");
        return;
      }
      await route.continue();
    };
    await page.route("**/health", handler);
    try {
      await page.reload();
      await page.locator("[data-testid=core-gate]").waitFor({ timeout: 15_000 });
      await waitText(page, "core-state", /^ready$/);
      await waitText(page, "core-health", /Failed to fetch/i);

      // Retries must be bounded (1 initial + 3 retries = 4) and stop looping.
      const callsAtError = healthCalls;
      assert.equal(callsAtError, 4, `expected 4 bounded /health attempts, got ${callsAtError}`);
      await new Promise((r) => setTimeout(r, 400));
      assert.equal(healthCalls, callsAtError, "automatic retries must stop once bounded schedule is exhausted");

      // Both Reconnect and Restart core must be visible even while the shell reports ready.
      const reconnectBtn = page.locator("[data-testid=core-reconnect]");
      const restartBtn = page.locator("[data-testid=core-restart]");
      await reconnectBtn.waitFor({ state: "visible", timeout: 5_000 });
      await restartBtn.waitFor({ state: "visible", timeout: 5_000 });

      // Unblock /health and recover via the manual Reconnect button.
      blockHealth = false;
      await reconnectBtn.click();
      await connected(page);
    } finally {
      await unrouteAndWait(page);
    }

    assert.equal(await corePid(app), pidBefore, "Reconnect must keep the healthy core running");
    assert.equal((await getEndpoint(page))?.token, tokenBefore);
    assert.deepEqual(await cspViolations(app), []);
  });

  test("Restart core on the gate recovers when /health failed while shell is ready", async () => {
    const { app, page } = shell;
    const pidBefore = await corePid(app);
    const tokenBefore = (await getEndpoint(page))?.token;
    assert.ok(pidBefore && tokenBefore);

    let blockHealth = true;
    const handler = async (route: Parameters<Parameters<Page["route"]>[1]>[0]) => {
      if (blockHealth) {
        await route.abort("failed");
        return;
      }
      await route.continue();
    };
    await page.route("**/health", handler);
    try {
      await page.reload();
      await page.locator("[data-testid=core-gate]").waitFor({ timeout: 15_000 });
      await waitText(page, "core-state", /^ready$/);
      await waitText(page, "core-health", /Failed to fetch/i);

      const restartBtn = page.locator("[data-testid=core-restart]");
      await restartBtn.waitFor({ state: "visible", timeout: 5_000 });

      blockHealth = false;
      await restartBtn.click();
      await connected(page);
    } finally {
      await unrouteAndWait(page);
    }

    const pidAfter = await corePid(app);
    const tokenAfter = (await getEndpoint(page))?.token;
    assert.ok(pidAfter && pidAfter !== pidBefore, "Restart core must launch a new core process");
    assert.ok(tokenAfter && tokenAfter !== tokenBefore, "Restart core must issue a new token");
    assert.deepEqual(await cspViolations(app), []);
    assert.equal(await app.evaluate(({ BrowserWindow }) => BrowserWindow.getFocusedWindow() !== null), false);
  });
});
