// Offline browser state must not pause requests to the local core:
// edits, Save, and reads not yet loaded still reach 127.0.0.1, and coming back online sends nothing twice.
//
// The lost network is simulated by the window's `offline`/`online` events only, not by Playwright's `setOffline`:
// in WebKit `setOffline(true)` fails loopback `fetch()` before `page.route` sees it, and in Chromium it holds back
// messages on the open loopback WebSocket. A real lost network leaves `127.0.0.1` reachable and puts
// TanStack Query's `OnlineManager` offline via `window`'s `offline`/`online` events. Not covered here:
// `navigator.onLine` (neither TanStack Query nor the UI reads it) and that a browser emits these events by itself.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page } from "playwright-core";
import { BROWSERS, type Env, browserNames, openAssistantDock, openUi, projectWithCuts, saveOnFailure, settleGapClassification, startEnv } from "./harness.ts";

interface RequestCounts {
  promptPuts(): number;
  threadsGets(): number;
}

/** What the page shows, for a failed wait: notice kinds, history state, request counts and net events (no text, no paths). */
async function shownState(page: Page, counts: RequestCounts): Promise<string> {
  const noticeKinds = await page
    .getByTestId("save-notice")
    .evaluateAll((items) => items.map((item) => item.getAttribute("data-kind") ?? "unknown"));
  const promptRefused = (await page.getByTestId("prompt-refused").count()) > 0;
  const history = page.getByTestId("assistant-history-list");
  const historyAttached = (await history.count()) > 0;
  const historyLoading = historyAttached && (await history.filter({ hasText: /^Loading…$/ }).count()) > 0;
  const historyEmpty = historyAttached && (await history.filter({ hasText: "No past threads in this project yet." }).count()) > 0;
  const historyItems = await page.getByTestId("assistant-history-item").count();
  const netEvents = await page.evaluate(() => {
    const w = globalThis as unknown as { __netEvents?: string[] };
    return [...(w.__netEvents ?? [])];
  });
  return (
    `save-notice kinds: ${noticeKinds.join(", ") || "none"}; ` +
    `prompt-refused: ${promptRefused}; ` +
    `history attached: ${historyAttached} (loading: ${historyLoading}, empty: ${historyEmpty}, items: ${historyItems}); ` +
    `requests since offline: prompt PUTs=${counts.promptPuts()}, threads GETs=${counts.threadsGets()}; ` +
    `net events: ${netEvents.join(",") || "none"}`
  );
}

/** Waits for the "Saved." notice; a failed wait says what the page showed instead. */
async function waitForSavedNotice(page: Page, counts: RequestCounts): Promise<void> {
  try {
    await page.locator("[data-testid=save-notice][data-kind=saved]").filter({ hasText: /^Saved\./ }).waitFor({ timeout: 10_000 });
  } catch (error) {
    const shown = await shownState(page, counts).catch(() => "the page could not be read");
    throw new Error(`Saved notice was not shown within 10 s; ${shown}`, { cause: error });
  }
}

/** Waits for the Assistant thread history empty state; a failed wait says what the page showed instead. */
async function waitForEmptyHistory(page: Page, counts: RequestCounts): Promise<void> {
  try {
    await page
      .getByTestId("assistant-history-list")
      .filter({ hasText: "No past threads in this project yet." })
      .waitFor({ timeout: 10_000 });
  } catch (error) {
    const shown = await shownState(page, counts).catch(() => "the page could not be read");
    throw new Error(`empty assistant history was not shown within 10 s; ${shown}`, { cause: error });
  }
}

/** Waits for the Assistant thread history popover to close; a failed wait says what the page showed instead. */
async function waitForHistoryClosed(page: Page, counts: RequestCounts): Promise<void> {
  try {
    await page.getByTestId("assistant-history-list").waitFor({ state: "detached", timeout: 5_000 });
  } catch (error) {
    const shown = await shownState(page, counts).catch(() => "the page could not be read");
    throw new Error(`assistant history did not close within 5 s; ${shown}`, { cause: error });
  }
}

for (const name of browserNames) {
  describe(`Offline local core (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    afterEach(saveOnFailure(() => page, `offline-local-core (${name})`));

    before(async () => {
      env = await startEnv({ untitled: false });
      await projectWithCuts(env, 2);
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env);
      await page.getByTestId("workspace-fill").click();
      await page.getByTestId("fill-workspace").waitFor();
      await settleGapClassification(env);
    });

    after(async () => {
      await browser?.close();
      await env?.close();
    });

    test("editing, saving, and reading unloaded data still reach the local core while offline, without duplicates on reconnect", async () => {
      const prompt = page.getByTestId("gap-prompt");
      if (!(await prompt.isVisible())) await page.getByTestId("fill-advanced-toggle").click();
      await prompt.waitFor();

      const base = env.client.endpoint.baseUrl;
      const requests: Array<{ method: string; path: string }> = [];
      page.on("request", (req) => {
        if (req.url().startsWith(base)) {
          requests.push({ method: req.method(), path: new URL(req.url()).pathname });
        }
      });

      let sentOffline = false;
      let sentOnline = false;
      try {
        await page.evaluate(() => {
          const w = globalThis as unknown as { __netEvents?: string[] };
          w.__netEvents = [];
          window.addEventListener("offline", () => w.__netEvents!.push("offline"));
          window.addEventListener("online", () => w.__netEvents!.push("online"));
        });

        sentOffline = true;
        await page.evaluate(() => window.dispatchEvent(new Event("offline")));
        const eventsOnOffline = await page.evaluate(() => [...((globalThis as unknown as { __netEvents?: string[] }).__netEvents ?? [])]);
        assert.deepEqual(eventsOnOffline, ["offline"], "page must have observed the offline event before offline operations");

        const beforeRequests = requests.length;
        const offlineCounts: RequestCounts = {
          promptPuts: () => requests.slice(beforeRequests).filter((r) => r.method === "PUT" && r.path.endsWith("/prompt")).length,
          threadsGets: () => requests.slice(beforeRequests).filter((r) => r.method === "GET" && r.path === "/assistant/threads").length,
        };
        assert.equal(
          requests.filter((r) => r.method === "GET" && r.path === "/assistant/threads").length,
          0,
          "/assistant/threads must not have been loaded before going offline",
        );

        // 1. Edit and save a gap prompt while offline.
        await prompt.fill("offline prompt edit");
        await prompt.press("Control+s");
        await waitForSavedNotice(page, offlineCounts);

        const savedGap = (await call(env.client.api.GET("/project"))).project.gaps[0];
        assert.ok(savedGap, "project must have a gap");
        const savedPromptText: string | undefined = savedGap.prompt?.text;
        assert.equal(savedPromptText, "offline prompt edit", "core must have persisted the prompt while offline");

        // 2. Read something not yet loaded (Assistant thread history -> GET /assistant/threads).
        // The empty-state text only renders once the core answers; keep the popover open across
        // reconnect so the query still has a mounted observer.
        await openAssistantDock(page);
        await page.getByTestId("assistant-history").click();
        await waitForEmptyHistory(page, offlineCounts);

        // Verify the page stayed in the offline state throughout both operations.
        const eventsWhileOffline = await page.evaluate(() => [...((globalThis as unknown as { __netEvents?: string[] }).__netEvents ?? [])]);
        assert.deepEqual(eventsWhileOffline, ["offline"], "page must still be in the offline state during the edit, save, and read");

        const promptPutsOffline = offlineCounts.promptPuts();
        const threadsGetsOffline = offlineCounts.threadsGets();
        assert.equal(promptPutsOffline, 1, `expected 1 prompt PUT while offline, got ${promptPutsOffline}`);
        assert.equal(threadsGetsOffline, 1, `expected 1 /assistant/threads GET while offline, got ${threadsGetsOffline}`);

        // 3. Come back online with Thread history still open: neither the edit nor the read may be sent a second time.
        const beforeReconnect = requests.length;
        sentOnline = true;
        await page.evaluate(() => window.dispatchEvent(new Event("online")));
        const eventsOnOnline = await page.evaluate(() => [...((globalThis as unknown as { __netEvents?: string[] }).__netEvents ?? [])]);
        assert.deepEqual(eventsOnOnline, ["offline", "online"], "page must have observed the online event on reconnect");
        await page.waitForTimeout(500);

        const afterReconnect = requests.slice(beforeReconnect);
        const promptPutsAfter = afterReconnect.filter((r) => r.method === "PUT" && r.path.endsWith("/prompt"));
        const threadsGetsAfter = afterReconnect.filter((r) => r.method === "GET" && r.path === "/assistant/threads");
        assert.equal(promptPutsAfter.length, 0, `prompt PUT must not be sent again on reconnect, got ${promptPutsAfter.length}`);
        assert.equal(threadsGetsAfter.length, 0, `/assistant/threads GET must not be refetched on reconnect, got ${threadsGetsAfter.length}`);

        await page.keyboard.press("Escape");
        await waitForHistoryClosed(page, offlineCounts);
      } finally {
        if (sentOffline && !sentOnline) {
          await page.evaluate(() => window.dispatchEvent(new Event("online"))).catch(() => undefined);
        }
      }
    });
  });
}
