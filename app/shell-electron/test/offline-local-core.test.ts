// Offline browser state in Electron must not pause requests to the local core:
// edits, Save, and reads not yet loaded still reach 127.0.0.1, and coming back online sends nothing twice.
// Uses Playwright's context.setOffline(true) without changing the host PC's network; the window stays off
// screen and never takes focus (KOMADIRECTOR_TEST=1, test/launch.ts).
import { call } from "@komadirector/core-client";
import type { CoreEndpoint } from "@komadirector/shell-contract";
import assert from "node:assert/strict";
import { mkdtemp, realpath, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, describe, test } from "node:test";
import { openAssistantDock } from "../../test/assistant-dock.ts";
import { followingClient } from "../../test/current-opening.ts";
import { fetchRoute } from "../../test/fetch-route.ts";
import { unrouteAndWait } from "../../test/route-cleanup.ts";
import { writeImages } from "./app-driver.ts";
import { type Launched, launch } from "./launch.ts";

describe("Offline local core in Electron", () => {
  let shell: Launched;
  let work: string;

  before(async () => {
    work = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-offline-electron-")));
    shell = await launch();
    await shell.page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 30_000 });
    await shell.page.getByTestId("core-events").filter({ hasText: /^open$/ }).waitFor({ timeout: 30_000 });
  });

  after(async () => {
    try {
      await shell?.close();
    } finally {
      if (work) await rm(work, { recursive: true, force: true, maxRetries: 5 });
    }
  });

  const core = async () => {
    const endpoint = await shell.page.evaluate(async () => {
      const w = window as unknown as {
        komaDirectorShell: { invoke(c: string, a: null): Promise<{ value: { endpoint: CoreEndpoint | null } }> };
      };
      return (await w.komaDirectorShell.invoke("core.status", null)).value.endpoint;
    });
    assert.ok(endpoint);
    return followingClient(endpoint);
  };

  test("editing, saving, and reading unloaded data still reach the local core while offline, without duplicates on reconnect", async () => {
    const { page } = shell;
    const client = await core();
    const images = path.join(work, "images");
    const projectDir = path.join(work, "offline-ep01");
    await writeImages(images, 2, "cut");
    await call(client.api.POST("/project/create", { body: { folder: projectDir } }));
    await call(client.api.POST("/cuts/import", { body: { folder: images } }));
    await page.getByTestId("project-name").filter({ hasText: /^offline-ep01$/ }).waitFor({ timeout: 15_000 });

    await page.getByTestId("workspace-fill").click();
    await page.getByTestId("fill-workspace").waitFor({ timeout: 15_000 });
    await page.getByTestId("gap-class-by").waitFor({ timeout: 30_000 });

    const prompt = page.getByTestId("gap-prompt");
    if (!(await prompt.isVisible())) await page.getByTestId("fill-advanced-toggle").click();
    await prompt.waitFor();

    const base = client.endpoint.baseUrl;
    const requests: Array<{ method: string; path: string }> = [];
    page.on("request", (req) => {
      if (req.url().startsWith(base)) {
        requests.push({ method: req.method(), path: new URL(req.url()).pathname });
      }
    });

    // Keep 127.0.0.1 reachable while Electron's Chromium context emulates offline.
    await page.route(`${base}/**`, async (route) => {
      try {
        const response = await fetchRoute(route);
        await route.fulfill({ response });
      } catch {
        await route.abort().catch(() => undefined); // request may already be aborted or page closed
      }
    });

    try {
      await page.evaluate(() => {
        const w = globalThis as unknown as { __netEvents?: string[] };
        w.__netEvents = [];
        window.addEventListener("offline", () => w.__netEvents!.push("offline"));
        window.addEventListener("online", () => w.__netEvents!.push("online"));
      });

      await page.context().setOffline(true);
      await page.evaluate(() => {
        const w = globalThis as unknown as { __netEvents?: string[] };
        if (!w.__netEvents?.includes("offline")) window.dispatchEvent(new Event("offline"));
      });

      const beforeRequests = requests.length;
      assert.equal(
        requests.filter((r) => r.method === "GET" && r.path === "/assistant/threads").length,
        0,
        "/assistant/threads must not have been loaded before going offline",
      );

      // 1. Edit and save a gap prompt while offline.
      await prompt.fill("electron offline prompt");
      await prompt.press("Control+s");
      await page.locator("[data-testid=save-notice][data-kind=saved]").filter({ hasText: /^Saved\./ }).waitFor({ timeout: 10_000 });

      const savedGap = (await call(client.api.GET("/project"))).project.gaps[0];
      assert.ok(savedGap, "project must have a gap");
      const savedPromptText: string | undefined = savedGap.prompt?.text;
      assert.equal(savedPromptText, "electron offline prompt", "core must have persisted the prompt while offline");

      // 2. Read something not yet loaded (Assistant thread history -> GET /assistant/threads).
      // The empty-state text only renders once the core answers; keep the popover open across
      // reconnect so the query still has a mounted observer.
      await openAssistantDock(page);
      await page.getByTestId("assistant-history").click();
      await page
        .getByTestId("assistant-history-list")
        .filter({ hasText: "No past threads in this project yet." })
        .waitFor({ timeout: 10_000 });

      const offlineSlice = requests.slice(beforeRequests);
      const promptPutsOffline = offlineSlice.filter((r) => r.method === "PUT" && r.path.endsWith("/prompt"));
      const threadsGetsOffline = offlineSlice.filter((r) => r.method === "GET" && r.path === "/assistant/threads");
      assert.equal(promptPutsOffline.length, 1, `expected 1 prompt PUT while offline, got ${promptPutsOffline.length}`);
      assert.equal(threadsGetsOffline.length, 1, `expected 1 /assistant/threads GET while offline, got ${threadsGetsOffline.length}`);

      // 3. Come back online with Thread history still open: neither the edit nor the read may be sent a second time.
      const beforeReconnect = requests.length;
      await page.context().setOffline(false);
      await page.evaluate(() => {
        const w = globalThis as unknown as { __netEvents?: string[] };
        if (!w.__netEvents?.includes("online")) window.dispatchEvent(new Event("online"));
      });
      await page.waitForTimeout(500);

      const afterReconnect = requests.slice(beforeReconnect);
      const promptPutsAfter = afterReconnect.filter((r) => r.method === "PUT" && r.path.endsWith("/prompt"));
      const threadsGetsAfter = afterReconnect.filter((r) => r.method === "GET" && r.path === "/assistant/threads");
      assert.equal(promptPutsAfter.length, 0, `prompt PUT must not be sent again on reconnect, got ${promptPutsAfter.length}`);
      assert.equal(threadsGetsAfter.length, 0, `/assistant/threads GET must not be refetched on reconnect, got ${threadsGetsAfter.length}`);

      await page.keyboard.press("Escape");
      await page.getByTestId("assistant-history-list").waitFor({ state: "detached", timeout: 5_000 });
    } finally {
      await page.context().setOffline(false).catch(() => undefined);
      await unrouteAndWait(page);
    }
  });
});
