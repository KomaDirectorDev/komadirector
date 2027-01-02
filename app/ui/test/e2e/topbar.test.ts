/**
 * The height of the top bar depends on the window width only. If it grew when the plugin counts arrive, a job starts or
 * the project has a long name, the workspace would move away from under a pressed mouse button and the click be lost.
 */
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import path from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page } from "playwright-core";
import { BROWSERS, type Env, browserNames, leavePage, openUi, saveOnFailure, settleShownGap, startEnv, writeImages } from "./harness.ts";
import { holdAnswer } from "./held-answer.ts";

/** About the default window (1400), one that has two rows, and two narrow ones. */
const WIDTHS = [1400, 1280, 640, 360];
const LONG_NAME = `a-long-project-name-${"that-goes-on-".repeat(6)}end`;

/** Where things are at one window width. */
interface Place {
  barHeight: number;
  /** The "Advanced" button: left and top. */
  advanced: number[];
}

/** Sets the window width and waits until the page is laid out and drawn for it. */
async function setWidth(page: Page, width: number): Promise<void> {
  await page.setViewportSize({ width, height: 900 });
  await page.waitForFunction((width) => innerWidth === width, width);
  await page.evaluate(() => new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
}

/** The places at each of `WIDTHS`, by width. */
async function places(page: Page): Promise<Record<number, Place>> {
  const found: Record<number, Place> = {};
  for (const width of WIDTHS) {
    await setWidth(page, width);
    found[width] = await page.evaluate(() => {
      const advanced = document.querySelector('[data-testid="fill-advanced-toggle"]')!.getBoundingClientRect();
      return { barHeight: document.querySelector(".topbar")!.getBoundingClientRect().height, advanced: [advanced.left, advanced.top] };
    });
  }
  return found;
}

/** The bar's height at each of `WIDTHS`, by width. */
async function barHeights(page: Page): Promise<Record<number, number>> {
  const found: Record<number, number> = {};
  for (const width of WIDTHS) {
    await setWidth(page, width);
    found[width] = await page.evaluate(() => document.querySelector(".topbar")!.getBoundingClientRect().height);
  }
  return found;
}

/** The bar's buttons that a user cannot see whole, read or press, at each of `WIDTHS`. */
async function unusableButtons(page: Page): Promise<string[]> {
  const found: string[] = [];
  for (const width of WIDTHS) {
    await setWidth(page, width);
    found.push(...(await page.evaluate(() => {
      const problems: string[] = [];
      for (const button of document.querySelectorAll<HTMLElement>(".topbar > button, .topbar > :not(dialog) button")) {
        if (getComputedStyle(button).visibility === "hidden") continue;
        const r = button.getBoundingClientRect();
        const text = button.textContent;
        if (r.left < 0 || r.right > innerWidth) problems.push(`${text}: outside the window`);
        for (const x of [r.left + 3, (r.left + r.right) / 2, r.right - 3]) {
          const hit = document.elementFromPoint(x, (r.top + r.bottom) / 2);
          if (!hit || !button.contains(hit)) problems.push(`${text}: covered at ${Math.round(x - r.left)} of ${Math.round(r.width)}`);
        }
        // The label itself; marks and a progress text may be cut off.
        const label = [...button.childNodes].find((node) => node.nodeType === Node.TEXT_NODE && node.textContent?.trim());
        if (!label) continue;
        const range = document.createRange();
        range.selectNodeContents(label);
        const l = range.getBoundingClientRect();
        if (l.left < r.left || l.right > r.right) problems.push(`${text}: the label is cut off`);
      }
      return problems;
    })).map((problem) => `${width}: ${problem}`));
  }
  return found;
}

for (const name of browserNames) {
  describe(`top bar (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    afterEach(saveOnFailure(() => page, `top bar (${name})`));

    before(async () => {
      env = await startEnv({
        // Port 9 (discard) is closed on test machines: the plugin counts get an "offline" too.
        manifests: { offline: { id: "generate.offline-remote", runner: "remote", url: "http://127.0.0.1:9", timeoutSec: 2 } },
      });
      await writeImages(path.join(env.work, "images"), 3);
      browser = await BROWSERS[name]!.launch({ headless: true });
    });
    after(async () => {
      await browser?.close();
      await env?.close();
    });
    afterEach(async () => {
      await call(env.client.api.POST("/jobs/resume", {}));
      for (const job of (await call(env.client.api.GET("/jobs"))).jobs) {
        if (job.state === "queued" || job.state === "running") {
          await call(env.client.api.POST("/jobs/{job_id}/cancel", { params: { path: { job_id: job.id } } }));
        }
      }
      await page?.context().close();
    });

    const openProject = async (folder: string): Promise<void> => {
      await call(env.client.api.POST("/project/create", { body: { folder: path.join(env.work, folder) } }));
      await call(env.client.api.POST("/cuts/import", { body: { folder: path.join(env.work, "images") } }));
    };
    const submit = async (settings: { step_delay_sec?: number; fail?: string }): Promise<void> => {
      const { cuts } = (await call(env.client.api.GET("/project"))).project;
      const input = { cut_a: cuts[0]!.src, cut_b: cuts[1]!.src, count: 40 };
      await call(env.client.api.POST("/jobs", { body: { pluginId: "generate.fake-blend", input, settings, useCache: false } }));
    };

    for (const [kind, folder] of [["short", "short"], ["long", LONG_NAME]] as const) {
      test(`plugin counts and jobs do not move the workspace (${kind} project name)`, async () => {
        await openProject(folder);
        page = await openUi(browser, env);
        await page.getByTestId("workspace-fill").click();
        await page.getByTestId("fill-advanced-toggle").waitFor();
        await settleShownGap(env, page);

        const loadAgain = await leavePage(page);
        const plugins = await holdAnswer(page, "GET", (url) => url.pathname === "/plugins");
        let start: Record<number, Place>;
        try {
          await loadAgain();
          await plugins.answered();
          await page.getByTestId("project-name").filter({ hasText: folder }).waitFor();
          await page.getByTestId("core-events").filter({ hasText: "open" }).waitFor();
          await page.getByTestId("workspace-fill").click();
          await page.getByTestId("fill-advanced-toggle").waitFor();
          assert.equal(await page.getByTestId("plugins-ready").count(), 0);
          start = await places(page);
        } finally {
          await plugins.release();
        }
        await page.getByTestId("plugins-offline").waitFor();
        assert.deepEqual(await places(page), start, "after the plugin counts arrived");

        await submit({ step_delay_sec: 1 });
        await page.getByTestId("jobs-running").waitFor();
        assert.deepEqual(await places(page), start, "while a job runs");

        await call(env.client.api.POST("/jobs/pause", {}));
        await submit({});
        await page.getByTestId("jobs-queued").waitFor();
        await page.getByTestId("jobs-paused").waitFor();
        assert.deepEqual(await places(page), start, "with a running and a queued job and a paused queue");
        assert.match((await page.getByTestId("jobs-indicator").getAttribute("title")) ?? "", /1 running, 1 queued, .*paused/);
        assert.deepEqual(await unusableButtons(page), []);

        for (const job of (await call(env.client.api.GET("/jobs"))).jobs) {
          if (job.state !== "queued" && job.state !== "running") continue;
          await call(env.client.api.POST("/jobs/{job_id}/cancel", { params: { path: { job_id: job.id } } }));
        }
        await call(env.client.api.POST("/jobs/resume", {}));
        await page.getByTestId("jobs-running").waitFor({ state: "detached" });
        await page.getByTestId("jobs-paused").waitFor({ state: "detached" });
        assert.deepEqual(await places(page), start, "after the jobs");
      });
    }

    test("a click on Advanced counts when a job starts between press and release", async () => {
      await openProject("press");
      page = await openUi(browser, env);
      await page.getByTestId("workspace-fill").click();
      const advanced = page.getByTestId("fill-advanced-toggle");
      await advanced.waitFor();
      await page.getByTestId("plugins-offline").waitFor();
      await settleShownGap(env, page);
      // "1 running" is about 60 px wide, so one of these steps met the width at which it made the bar wrap.
      for (let width = 1160; width <= 1440; width += 40) {
        await setWidth(page, width);
        const box = (await advanced.boundingBox())!;
        await page.mouse.move(box.x + box.width / 2, box.y + 3);
        await page.mouse.down();
        await submit({ step_delay_sec: 1 });
        await page.getByTestId("jobs-running").waitFor();
        await page.mouse.up();
        assert.ok(await page.getByTestId("fill-advanced-settings").isVisible(), `opened at ${width}`);
        await advanced.click();
        for (const job of (await call(env.client.api.GET("/jobs"))).jobs) {
          if (job.state === "running") await call(env.client.api.POST("/jobs/{job_id}/cancel", { params: { path: { job_id: job.id } } }));
        }
        await page.getByTestId("jobs-running").waitFor({ state: "detached" });
      }
    });

    test("the height is the same for every project name, with an update and without a project", async () => {
      const heights: Record<string, Record<number, number>> = {};
      for (const folder of ["p", `${LONG_NAME}-2`]) {
        await openProject(folder);
        page = await openUi(browser, env);
        await page.getByTestId("plugins-offline").waitFor();
        heights[folder.slice(0, 20)] = await barHeights(page);
        await page.context().close();
      }
      page = await openUi(browser, env, { update: { state: "downloaded", version: "9.9.9", message: null } });
      await page.getByRole("button", { name: "Update ready" }).waitFor();
      heights["with an update"] = await barHeights(page);
      assert.deepEqual(await unusableButtons(page), []);
      await call(env.client.api.POST("/project/close"));
      await page.getByTestId("project-name").filter({ hasText: "No project" }).waitFor();
      assert.equal(await page.getByRole("button", { name: "Close", exact: true }).count(), 0);
      heights["without a project"] = await barHeights(page);
      for (const [what, found] of Object.entries(heights)) assert.deepEqual(found, heights.p, what);
    });
  });
}
