// A change right after the page has started, while its first read is still on its way: the core answered the read
// before the change, and the page hears of the change before it gets that answer. The change must still end up on
// screen. Before, the refetch the event asked for joined the first read, so nothing read again and the page kept the
// state from before the change. The order is forced by holding the answer. A later read of the job list is held as well:
// its older answer must not undo what events have changed meanwhile.
import { call } from "@komadirector/core-client";
import { developmentCore } from "@komadirector/shell-electron/core";
import assert from "node:assert/strict";
import path from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page, Request } from "playwright-core";
import { CLOSE_HELD_LOG } from "../../src/frame/leaving.ts";
import { PROJECT_VIEWS_KEY, isProjectViews, viewFor } from "../../src/frame/resume-model.ts";
import { BROWSERS, type Env, browserNames, openUi, projectWithCuts, saveOnFailure, startEnv, unrouteAndWait, writeImages } from "./harness.ts";

const coreDir = path.resolve(import.meta.dirname, "../../../../core");
/** The core's scripted test agent. */
const agentCommand = [developmentCore(coreDir).python, path.join(coreDir, "tests", "fake_acp_agent.py")];

/** Fails instead of waiting on when `ready` does not become true within `timeoutMs`. */
async function until(ready: () => boolean, what: string, timeoutMs = 15_000): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (!ready()) {
    if (Date.now() > deadline) throw new Error(`timed out waiting for ${what}`);
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
}

/**
 * What holds back a window that closes now, in the page's own words, or null when nothing does. It asks as a browser
 * does, and takes the line the page logs while it answers.
 */
const closeHeld = (page: Page): Promise<string | null> =>
  page.evaluate((prefix) => {
    const info = console.info;
    let reasons = "something the page did not name";
    console.info = (...line: unknown[]) => {
      const text = String(line[0]);
      if (text.startsWith(prefix)) reasons = text.slice(prefix.length);
      info(...line);
    };
    try {
      return window.dispatchEvent(new Event("beforeunload", { cancelable: true })) ? null : reasons;
    } finally {
      console.info = info;
    }
  }, CLOSE_HELD_LOG);

/** Waits until closing is held back by `wanted` (null: by nothing); fails with what held it back last. */
async function untilCloseHeldBy(page: Page, wanted: string | null): Promise<void> {
  const deadline = Date.now() + 10_000;
  for (;;) {
    const held = await closeHeld(page);
    if (held === wanted) return;
    if (Date.now() > deadline) throw new Error(`closing is held back by ${held ?? "nothing"}, not by ${wanted ?? "nothing"}`);
    await page.waitForTimeout(50);
  }
}

/**
 * Waits until the core has saved the view of the project it has open. The page writes it as soon as it first shows a
 * project, and holds back a close until that is answered. A page that loads after this finds the view and writes none.
 */
async function viewSaved(env: Env): Promise<void> {
  const { folder } = await call(env.client.api.GET("/project"));
  const deadline = Date.now() + 10_000;
  for (;;) {
    const views: unknown = (await call(env.client.api.GET("/settings"))).values[PROJECT_VIEWS_KEY];
    if (isProjectViews(views) && viewFor(views, folder) !== null) return;
    if (Date.now() > deadline) throw new Error("the core did not save the project's view");
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
}

/**
 * Reloads the page and holds the core's answer to its first GET of `url`; the core answers at once. Resolves when
 * that answer is there and both event streams of the page (the connection state's and the cache's) are open.
 * `heard` says whether both have received an event that contains every one of `parts`.
 */
async function reloadHolding(page: Page, url: RegExp): Promise<{ heard: (...parts: string[]) => boolean; release: () => void }> {
  let release = (): void => {};
  const released = new Promise<void>((resolve) => (release = resolve));
  let reloaded = false;
  let reads = 0;
  let answered = false;
  const streams: string[][] = [];
  // Mark the reload on the main-frame navigation request rather than `framenavigated`:
  // `framenavigated` can arrive after the new document's first fetch hits `page.route`.
  page.on("request", (req) => {
    if (req.isNavigationRequest() && req.frame() === page.mainFrame()) {
      reloaded = true;
      streams.length = 0;
    }
  });
  page.on("websocket", (socket) => {
    if (!reloaded || !new URL(socket.url()).pathname.endsWith("/events")) return;
    const received: string[] = [];
    streams.push(received);
    socket.on("framereceived", ({ payload }) => received.push(String(payload)));
  });
  await page.route(url, async (route) => {
    if (reloaded && route.request().method() === "GET" && ++reads === 1) {
      const response = await route.fetch();
      answered = true;
      await released;
      await route.fulfill({ response });
    } else await route.continue();
  });
  const heard = (...parts: string[]) =>
    streams.length === 2 && streams.every((events) => events.some((event) => parts.every((part) => event.includes(part))));
  try {
    await page.reload();
    await until(() => answered && heard('"hello"'), "the held answer and the page's event streams");
  } catch (error) {
    await unrouteAndWait(page, release);
    throw error;
  }
  return { heard, release };
}

for (const name of browserNames) {
  describe(`a change during the first read (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page | undefined;
    afterEach(saveOnFailure(() => page, `a change during the first read (${name})`));
    afterEach(async () => {
      await page?.context().close();
      page = undefined;
    });

    before(async () => {
      env = await startEnv();
      await projectWithCuts(env, 2);
      browser = await BROWSERS[name]!.launch();
    });

    after(async () => {
      await browser?.close();
      await env?.close();
    });

    test("cuts imported before the project's first answer arrives are shown", async () => {
      page = await openUi(browser, env);
      const { heard, release } = await reloadHolding(page, /\/project$/);
      try {
        await call(env.client.api.POST("/cuts/import", { body: { files: await writeImages(path.join(env.work, "more"), 1, "more") } }));
        await until(() => heard('"project.changed"', '"cuts.import"'), "the import's event");
        await page.evaluate(() => new Promise((resolve) => setTimeout(resolve, 0))); // the page has handled it
        assert.equal(await page.getByTestId("cut-count").count(), 0, "the first answer is still held");
      } finally {
        await unrouteAndWait(page, release);
      }
      await page.getByTestId("workspace-arrange").click({ timeout: 10_000 });
      await page.getByTestId("cut-count").filter({ hasText: "3 cuts" }).waitFor({ timeout: 10_000 });
    });

    test("a job that ends during a later read of the job list stays finished", async () => {
      page = await openUi(browser, env);
      const base = env.client.endpoint.baseUrl;
      await page.getByTestId("jobs-indicator").click({ timeout: 10_000 });
      const held: Request[] = [];
      let answered = 0;
      let holding = true;
      let release = (): void => {};
      const released = new Promise<void>((resolve) => (release = resolve));
      // Another project on screen has the page read its jobs again: the core answers now, and only the delivery is late.
      // A read left from the start can still go out first. It is held too, and the one for the new project replaces it.
      await page.route(`${base}/jobs`, async (route) => {
        if (route.request().method() !== "GET" || !holding) return route.continue();
        held.push(route.request());
        const response = await route.fetch();
        answered += 1;
        await released;
        await route.fulfill({ response });
      });
      let shown;
      try {
        await call(env.client.api.POST("/project/create", { body: { folder: path.join(env.work, "later") } }));
        // The page asks for the jobs as it stores the new project, so before it shows it.
        await page.getByTestId("project-name").filter({ hasText: /^later$/ }).waitFor({ timeout: 15_000 });
        await until(() => held.length > 0 && answered === held.length, "the core's answer to the later read");
        holding = false;
        await call(env.client.api.POST("/cuts/import", { body: { files: await writeImages(path.join(env.work, "later-images"), 2, "later") } }));
        const [a, b] = (await call(env.client.api.GET("/project"))).project.cuts;
        assert.ok(a && b);
        const { id } = await call(env.client.api.POST("/jobs", {
          body: { pluginId: "generate.fake-blend", input: { cut_a: a.src, cut_b: b.src, count: 1 }, settings: {}, useCache: false },
        }));
        shown = page.locator(`[data-testid=job][data-job-id="${id}"][data-state=succeeded]`);
        await shown.waitFor({ timeout: 15_000 }); // from its events
      } finally {
        await unrouteAndWait(page, release);
      }
      // The older answer, which does not have the job, has arrived and is on screen before the list is looked at.
      const response = await held.at(-1)!.response();
      await response?.finished();
      await page.waitForTimeout(300);
      assert.equal(await shown.count(), 1, "the older answer does not take the finished job away");
    });

    test("an empty untitled project holds back a close only until its view is saved", async () => {
      page = await openUi(browser, env);
      await viewSaved(env); // else a late write for the project before could be the one held
      let release = (): void => {};
      const released = new Promise<void>((resolve) => (release = resolve));
      let writes = 0;
      await page.route(`**/settings/values/${PROJECT_VIEWS_KEY}`, async (route) => {
        writes += 1;
        await released;
        await route.continue();
      });
      try {
        await call(env.client.api.POST("/project/untitled"));
        await until(() => writes > 0, "the page's write of the new project's view");
        assert.equal(await closeHeld(page), "settings on their way");
        release();
        await untilCloseHeldBy(page, null);
      } finally {
        await unrouteAndWait(page, release);
      }
    });

    test("a user message during the first assistant read of an empty untitled project: leaving asks", async () => {
      await call(env.client.api.POST("/project/untitled"));
      page = await openUi(browser, env);
      await viewSaved(env); // else the page writes it again after the reload, and rightly holds back a close meanwhile
      const { release } = await reloadHolding(page, /\/assistant$/);
      try {
        await page.getByTestId("project-name").filter({ hasText: "Untitled" }).waitFor({ timeout: 10_000 });
        assert.equal(await closeHeld(page), null, "nothing to lose yet");
        await call(env.client.api.POST("/assistant/start", { body: { command: agentCommand } }));
        // The core takes a message only once the agent is ready; the page's own read is still held, so ask the core.
        const ready = Date.now() + 30_000;
        for (;;) {
          const { state, message } = await call(env.client.api.GET("/assistant"));
          if (state === "ready") break;
          assert.ok(state === "starting" && Date.now() < ready, `the agent did not get ready: ${state} ${message}`);
          await page.waitForTimeout(50);
        }
        await call(env.client.api.POST("/assistant/prompt", { body: { text: "hello" } }));
        await untilCloseHeldBy(page, "an untitled project with content"); // the conversation
      } finally {
        await unrouteAndWait(page, release);
        await call(env.client.api.POST("/assistant/stop")).catch(() => undefined);
      }
    });
  });
}
