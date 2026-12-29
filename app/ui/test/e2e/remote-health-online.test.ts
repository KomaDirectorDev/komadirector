// Point 1: when a job fails while the network is away, an in-process ComfyUI plugin
// talking to a server on another PC is probed again and marked offline, disabling Generate.
// When the browser reports `online`, every unavailable trusted plugin (in-process or remote)
// is checked once via `/plugins/{id}/health`, re-enabling Generate without checking healthy
// plugins and without starting or retrying any job.
//
// The lost network is simulated by the window's `offline`/`online` events only, not by Playwright's `setOffline`:
// Chromium then also holds back the messages of the open WebSocket to the local core until it is online again, so
// the page could not hear of the failed job. A real lost network leaves that loopback connection alone. Not covered
// here: `navigator.onLine` (the UI does not read it) and that a browser sends these events by itself.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { createServer, type Server } from "node:http";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page, Request } from "playwright-core";
import { BROWSERS, type Env, browserNames, openUi, projectWithCuts, saveOnFailure, settleGapClassification, startEnv } from "./harness.ts";

interface FakeComfyServer {
  url: string;
  setOnline(next: boolean): void;
  counts(): { objectInfoCalls: number; promptCalls: number };
  close(): Promise<void>;
}

/** Minimal ComfyUI `/object_info` payload satisfying the built-in `generate.comfyui-t2i` pack. */
const FAKE_COMFYUI_OBJECT_INFO = {
  CLIPTextEncode: {},
  CheckpointLoaderSimple: { input: { required: { ckpt_name: [["sd_xl_base_1.0.safetensors"]] } } },
  EmptyLatentImage: {},
  KSampler: {},
  LoraLoader: {},
  SaveImage: {},
  VAEDecode: {},
};

/** Starts a controllable fake ComfyUI HTTP server for the built-in in-process `generate.comfyui-t2i` plugin. */
async function startFakeComfyServer(initialOnline: boolean): Promise<FakeComfyServer> {
  let online = initialOnline;
  let objectInfoCalls = 0;
  let promptCalls = 0;

  const server: Server = createServer((req, res) => {
    if (!online) {
      req.socket.destroy();
      return;
    }
    const url = req.url ?? "";
    if (req.method === "GET" && url === "/object_info") {
      objectInfoCalls += 1;
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify(FAKE_COMFYUI_OBJECT_INFO));
      return;
    }
    if (req.method === "POST" && url === "/prompt") {
      promptCalls += 1;
      res.writeHead(500, { "content-type": "application/json" });
      res.end(JSON.stringify({ error: "unexpected prompt submission" }));
      return;
    }
    res.writeHead(404);
    res.end();
  });

  await new Promise<void>((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => resolve());
  });
  const address = server.address();
  if (!address || typeof address === "string") throw new Error("fake ComfyUI server has no port");

  return {
    url: `http://127.0.0.1:${address.port}`,
    setOnline(next: boolean) {
      online = next;
    },
    counts() {
      return { objectInfoCalls, promptCalls };
    },
    async close() {
      server.closeAllConnections();
      await new Promise<void>((resolve) => server.close(() => resolve()));
    },
  };
}

interface FakeRemotePlugin {
  url: string;
  setOnline(next: boolean): void;
  counts(): { healthCalls: number; jobCalls: number };
  close(): Promise<void>;
}

/** Starts a minimal HTTP server speaking the KomaDirector remote plugin wire v1 protocol. */
async function startFakeRemotePlugin(id: string, initialOnline: boolean): Promise<FakeRemotePlugin> {
  let online = initialOnline;
  let healthCalls = 0;
  let jobCalls = 0;

  const server: Server = createServer((req, res) => {
    if (!online) {
      req.socket.destroy();
      return;
    }
    const url = req.url ?? "";
    if (req.method === "GET" && url === "/describe") {
      res.writeHead(200, { "content-type": "application/json" });
      res.end(
        JSON.stringify({
          wireVersion: "1",
          contractVersion: "2",
          id,
          version: "0.1.0",
          role: "generate",
          capabilities: [],
          resource: "remote",
          usesSeed: true,
          settingsSchema: { type: "object", properties: {} },
        }),
      );
      return;
    }
    if (req.method === "GET" && url === "/health") {
      healthCalls += 1;
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ status: "ok", message: "" }));
      return;
    }
    if (req.method === "POST" && url === "/jobs") {
      jobCalls += 1;
      res.writeHead(500, { "content-type": "application/json" });
      res.end(JSON.stringify({ detail: "unexpected job submission" }));
      return;
    }
    res.writeHead(404);
    res.end();
  });

  await new Promise<void>((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => resolve());
  });
  const address = server.address();
  if (!address || typeof address === "string") throw new Error("fake remote plugin server has no port");

  return {
    url: `http://127.0.0.1:${address.port}`,
    setOnline(next: boolean) {
      online = next;
    },
    counts() {
      return { healthCalls, jobCalls };
    },
    async close() {
      server.closeAllConnections();
      await new Promise<void>((resolve) => server.close(() => resolve()));
    },
  };
}

const COMFYUI = "generate.comfyui-t2i";
const OFFLINE_REMOTE = "generate.fake-remote-offline";
const HEALTHY_REMOTE = "generate.fake-remote-healthy";

/** What the page shows, for a failed wait: plugin ids with their states, failed jobs and Generate (no messages, no paths). */
async function shownState(page: Page): Promise<string> {
  const plugins = await page
    .getByTestId("plugin")
    .evaluateAll((items) => items.map((item) => `${item.getAttribute("data-plugin-id")}=${item.getAttribute("data-state")}`));
  const failedJobs = await page.getByTestId("jobs-failed").count();
  const generate = page.getByTestId("generate-btn");
  const enabled = (await generate.count()) > 0 ? await generate.isEnabled({ timeout: 1_000 }) : "not shown";
  return `plugins: ${plugins.join(", ") || "none"}; failed jobs shown: ${failedJobs > 0}; Generate enabled: ${enabled}`;
}

/** Waits until the Plugins panel shows `id` in `state`; a failed wait says what the page showed instead. */
async function waitForPlugin(page: Page, id: string, state: "ready" | "offline"): Promise<void> {
  try {
    await page.locator(`[data-testid=plugin][data-plugin-id="${id}"][data-state="${state}"]`).waitFor({ timeout: 10_000 });
  } catch (error) {
    const shown = await shownState(page).catch(() => "the page could not be read");
    throw new Error(`${id} was not shown ${state} within 10 s; ${shown}`, { cause: error });
  }
}

/** Waits until Generate is enabled or disabled; a failed wait says what the page showed instead. */
async function waitForGenerate(page: Page, enabled: boolean): Promise<void> {
  try {
    await page.getByTestId("plugin-unavailable").waitFor({ state: enabled ? "detached" : "visible", timeout: 5_000 });
    await page.locator(`[data-testid=generate-btn]:${enabled ? "enabled" : "disabled"}`).waitFor({ timeout: 5_000 });
  } catch (error) {
    const shown = await shownState(page).catch(() => "the page could not be read");
    throw new Error(`Generate was not ${enabled ? "enabled" : "disabled"} in time; ${shown}`, { cause: error });
  }
}

for (const name of browserNames) {
  describe(`Plugin health recovery on reconnect (${name})`, () => {
    let comfyServer: FakeComfyServer;
    let offlineRemote: FakeRemotePlugin;
    let healthyRemote: FakeRemotePlugin;
    let env: Env;
    let browser: Browser;
    let page: Page;
    afterEach(saveOnFailure(() => page, `remote-health-online (${name})`));

    before(async () => {
      comfyServer = await startFakeComfyServer(true);
      offlineRemote = await startFakeRemotePlugin("generate.fake-remote-offline", false);
      healthyRemote = await startFakeRemotePlugin("generate.fake-remote-healthy", true);
      env = await startEnv({
        untitled: false,
        coreEnv: { KOMADIRECTOR_COMFYUI_URL: comfyServer.url },
        manifests: {
          "fake-remote-offline": { id: "generate.fake-remote-offline", runner: "remote", url: offlineRemote.url, timeoutSec: 2 },
          "fake-remote-healthy": { id: "generate.fake-remote-healthy", runner: "remote", url: healthyRemote.url, timeoutSec: 2 },
        },
      });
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
      await comfyServer?.close();
      await offlineRemote?.close();
      await healthyRemote?.close();
    });

    test("rechecks in-process ComfyUI after an offline job failure and offline remote plugins once on online, re-enabling Generate", async () => {
      // 1. In-process `generate.comfyui-t2i` starts ready against the fake ComfyUI server.
      await page.getByTestId("generate-plugin-select").selectOption(COMFYUI);
      await waitForGenerate(page, true);

      await page.getByTestId("plugins-indicator").click();
      await page.getByTestId("plugin-panel").waitFor({ state: "visible" });
      await waitForPlugin(page, COMFYUI, "ready");
      await waitForPlugin(page, OFFLINE_REMOTE, "offline");
      await waitForPlugin(page, HEALTHY_REMOTE, "ready");

      // Record what the page asks the core, and which `GET /plugins` reads are open.
      const base = env.client.endpoint.baseUrl;
      const requests: Array<{ method: string; path: string }> = [];
      const openPluginReads = new Set<Request>();
      let lastPluginReadAt = Date.now();
      page.on("request", (req) => {
        if (!req.url().startsWith(base)) return;
        const path = new URL(req.url()).pathname;
        requests.push({ method: req.method(), path });
        if (req.method() === "GET" && path === "/plugins") openPluginReads.add(req);
      });
      const onRequestEnd = (req: Request) => {
        if (openPluginReads.delete(req)) lastPluginReadAt = Date.now();
      };
      page.on("requestfinished", onRequestEnd);
      page.on("requestfailed", onRequestEnd);

      // 2. Network and ComfyUI server go away; a ComfyUI job fails, and the page hears of it over its WebSocket,
      // reads the plugins again and shows `generate.comfyui-t2i` offline.
      comfyServer.setOnline(false);
      await page.evaluate(() => window.dispatchEvent(new Event("offline")));

      const cuts = (await call(env.client.api.GET("/project"))).project.cuts;
      await call(
        env.client.api.POST("/jobs", {
          body: {
            pluginId: COMFYUI,
            input: { cut_a: cuts[0]!.src, cut_b: cuts[1]!.src, prompt: "test offline failure", count: 1 },
            useCache: false,
          },
        }),
      );
      await waitForPlugin(page, COMFYUI, "offline");
      await waitForGenerate(page, false);

      // 3. Wait until no `GET /plugins` was open for a moment (the core's `plugins.changed` can cause one more), so
      // a late read cannot reach the fake remote before `online`. Then recover both servers: Generate stays
      // disabled until `online`.
      const settleDeadline = Date.now() + 10_000;
      const settled = () => openPluginReads.size === 0 && Date.now() - lastPluginReadAt >= 500;
      while (!settled() && Date.now() < settleDeadline) await page.waitForTimeout(25);
      assert.ok(settled(), `GET /plugins did not settle before the servers came back; still open: ${openPluginReads.size}`);
      comfyServer.setOnline(true);
      offlineRemote.setOnline(true);
      await waitForGenerate(page, false);

      const beforeOnline = requests.length;
      const healthyHealthBefore = healthyRemote.counts().healthCalls;
      const comfyPromptsBefore = comfyServer.counts().promptCalls;

      // 4. Network returns with burst `online` events that coalesce into one check.
      await page.evaluate(() => {
        window.dispatchEvent(new Event("online"));
        window.dispatchEvent(new Event("online"));
        setTimeout(() => window.dispatchEvent(new Event("online")), 30);
      });

      // 5. Both `generate.comfyui-t2i` (in-process) and `generate.fake-remote-offline` (remote) recover without any click.
      await waitForPlugin(page, COMFYUI, "ready");
      await waitForPlugin(page, OFFLINE_REMOTE, "ready");
      await waitForGenerate(page, true);

      // Allow any stray duplicate check to show up if coalescing were broken.
      await page.waitForTimeout(400);

      const afterOnline = requests.slice(beforeOnline);
      const healthPaths = afterOnline
        .filter((r) => r.method === "GET" && /^\/plugins\/[^/]+\/health$/.test(r.path))
        .map((r) => r.path);

      assert.equal(
        healthPaths.filter((p) => p === "/plugins/generate.comfyui-t2i/health").length,
        1,
        `expected 1 health check for generate.comfyui-t2i, got ${JSON.stringify(healthPaths)}`,
      );
      assert.equal(
        healthPaths.filter((p) => p === "/plugins/generate.fake-remote-offline/health").length,
        1,
        `expected 1 health check for generate.fake-remote-offline, got ${JSON.stringify(healthPaths)}`,
      );
      assert.equal(
        healthPaths.filter((p) => p === "/plugins/generate.fake-remote-healthy/health").length,
        0,
        `healthy remote plugin must not be checked, got ${JSON.stringify(healthPaths)}`,
      );
      assert.equal(
        healthPaths.filter((p) => p === "/plugins/generate.fake-blend/health").length,
        0,
        `healthy local plugin must not be checked, got ${JSON.stringify(healthPaths)}`,
      );
      assert.equal(
        afterOnline.filter((r) => r.method === "POST" && r.path === "/jobs").length,
        0,
        "coming back online must not start or retry any job",
      );
      assert.equal(offlineRemote.counts().healthCalls, 1, "offline remote server must have received exactly one /health check");
      assert.equal(offlineRemote.counts().jobCalls, 0, "remote server must not have received any job");
      assert.equal(healthyRemote.counts().healthCalls, healthyHealthBefore, "healthy remote server must not be rechecked");
      assert.equal(comfyServer.counts().promptCalls, comfyPromptsBefore, "ComfyUI server must not receive any retried job");
    });
  });
}
