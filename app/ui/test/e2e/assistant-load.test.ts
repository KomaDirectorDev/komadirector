// The assistant dock when the page's first `GET /assistant` answers last. The top bar reads the
// assistant as soon as the page loads, before the UI knows which project is open. On a busy machine that
// read can still be on its way when the project and the event stream's `hello` arrive. The dock must then
// show the thread and its composer, not "Loading…" for good. The order is forced by holding the answer,
// so the test does not depend on how loaded the machine is.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page } from "playwright-core";
import { BROWSERS, type Env, browserNames, fetchRoute, leavePage, openUi, projectWithCuts, saveOnFailure, startEnv, unrouteAndWait } from "./harness.ts";

/**
 * Leaves the page and holds the first GET of `url` that the page sends after `load`, until `release`; `held()`
 * counts that page's GETs. The page before could still read, such as the settings after `settings.changed`, so it
 * is gone before anything is held. `load` ends once the first GET is held: on a slow computer the page can show the
 * project and an open connection before that request gets here.
 */
async function holdFirstRead(page: Page, url: RegExp): Promise<{ held: () => number; load: () => Promise<void>; release: () => void }> {
  let release = (): void => {};
  const released = new Promise<void>((resolve) => (release = resolve));
  let held = 0;
  const loadPage = await leavePage(page);
  await page.route(url, async (route) => {
    if (route.request().method() === "GET" && ++held === 1) {
      // The core answers now, for the project that is open; only the delivery is late.
      const response = await fetchRoute(route);
      await released;
      await route.fulfill({ response });
    } else await route.continue();
  });
  const load = async (): Promise<void> => {
    await loadPage();
    for (const deadline = Date.now() + 10_000; held === 0; await page.waitForTimeout(20)) {
      if (Date.now() > deadline) throw new Error(`the page sent no GET of ${url.source}`);
    }
  };
  return { held: () => held, load, release };
}

for (const name of browserNames) {
  describe(`assistant first read (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    afterEach(saveOnFailure(() => page, `assistant first read (${name})`));

    before(async () => {
      env = await startEnv();
      await projectWithCuts(env, 2);
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env);
    });

    after(async () => {
      await browser?.close();
      await env?.close();
    });

    test("a first read that answers after the project still fills the dock", async () => {
      const { held, load, release } = await holdFirstRead(page, /\/assistant$/);
      try {
        // Load again with the route in place: every read starts over, as at launch.
        await load();
        await page.getByTestId("fill-workspace").waitFor();
        await page.getByTestId("core-events").filter({ hasText: /^open$/ }).waitFor();
        await page.getByTestId("assistant-indicator").click();
        await page.getByTestId("assistant-dock").waitFor();
        assert.equal(held(), 1, "the first assistant read is still on its way and the later ones joined it");
      } finally {
        await unrouteAndWait(page, release);
      }
      await page.getByTestId("assistant-input").waitFor({ timeout: 10_000 });
    });

    test("a first settings read that answers after the project still shows this project's mode", async () => {
      // Plan was chosen for the open project; a reload keeps the project's session, so it still applies.
      await page.getByTestId("assistant-mode").selectOption("plan");
      const stored = async () => (await call(env.client.api.GET("/settings"))).values["assistant.mode"];
      for (let i = 0; i < 50 && (await stored()) !== "plan"; i++) await page.waitForTimeout(100);
      assert.equal(await stored(), "plan");
      const { held, load, release } = await holdFirstRead(page, /\/settings$/);
      try {
        await load();
        await page.getByTestId("project-name").waitFor();
        await page.getByTestId("core-events").filter({ hasText: /^open$/ }).waitFor();
        assert.equal(held(), 1, "the first settings read is still on its way and the later ones joined it");
      } finally {
        await unrouteAndWait(page, release);
      }
      // The dock's open state is an app setting: it shows once the settings are read.
      await page.getByTestId("assistant-dock").waitFor({ timeout: 10_000 });
      await page.waitForFunction(() => document.querySelector<HTMLSelectElement>("[data-testid=assistant-mode]")?.value === "plan", undefined, { timeout: 10_000 });
    });

    test("first reads that answer together with the project fill the dock and show its mode, in any order", async () => {
      // The answers are released a few promise steps apart: a project that arrives after a read has checked which
      // project is open, and before its answer is stored, left the dock at "Loading…" and Plan shown as Manual.
      // Which step hits that gap depends on the browser, so the steps around "at the same time" are all tried.
      await page.addInitScript(() => {
        const steps = new URLSearchParams(location.search).get("steps");
        if (steps === null) return;
        const real = window.fetch.bind(window);
        const release = new Map<string, () => void>();
        const releaseAll = async () => {
          const reads = () => { release.get("/assistant")!(); release.get("/settings")!(); };
          const project = () => release.get("/project")!();
          const [first, second] = Number(steps) < 0 ? [project, reads] : [reads, project];
          first();
          for (let i = 0; i < Math.abs(Number(steps)); i++) await Promise.resolve();
          second();
        };
        window.fetch = async (input, init) => {
          const request = new Request(input, init);
          const { pathname } = new URL(request.url);
          if (request.method !== "GET" || !["/assistant", "/settings", "/project"].includes(pathname) || release.has(pathname)) return real(request);
          release.set(pathname, () => undefined); // only the first read of each is held
          const response = await real(request);
          const text = await response.text();
          // The body is read already, so that only promise steps lie between the release and the UI's use of it.
          const ready = new Response(text, { status: response.status, headers: response.headers });
          ready.json = () => Promise.resolve(JSON.parse(text));
          ready.text = () => Promise.resolve(text);
          return new Promise<Response>((resolve) => {
            release.set(pathname, () => resolve(ready));
            held += 1;
            if (held === 3) void releaseAll();
          });
        };
        let held = 0;
      });
      const wrong: string[] = [];
      for (let steps = -4; steps <= 4; steps++) {
        await page.goto(`${env.origin}/?steps=${steps}`);
        await page.getByTestId("fill-workspace").waitFor();
        await page.getByTestId("assistant-dock").waitFor({ timeout: 10_000 });
        const shows = (what: string, ready: Promise<unknown>) => ready.catch(() => wrong.push(`${what} at ${steps}`));
        await Promise.all([
          shows("no composer", page.getByTestId("assistant-input").waitFor({ timeout: 3_000 })),
          shows("not Plan", page.waitForFunction(() => document.querySelector<HTMLSelectElement>("[data-testid=assistant-mode]")?.value === "plan", undefined, { timeout: 3_000 })),
        ]);
      }
      assert.deepEqual(wrong, []);
    });
  });
}
