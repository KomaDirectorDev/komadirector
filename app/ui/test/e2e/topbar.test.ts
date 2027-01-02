/**
 * The height of the top bar depends on the window width only. If it grew when the plugin counts arrive, a job starts or
 * the project has a long name, the workspace would move away from under a pressed mouse button and the click be lost.
 */
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import path from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page } from "playwright-core";
import { BROWSERS, type Env, browserNames, leavePage, openUi, saveOnFailure, settleShownGap, startEnv, unrouteAndWait, writeImages } from "./harness.ts";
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

/** The bar's buttons that a user cannot see whole, read or press, at each of `widths`. */
async function unusableButtons(page: Page, widths: readonly number[] = WIDTHS): Promise<string[]> {
  const found: string[] = [];
  for (const width of widths) {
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
        // The label itself, also when it stands in an element of its own; marks and a progress text may be cut off.
        const texts = document.createTreeWalker(button, NodeFilter.SHOW_TEXT);
        for (let label = texts.nextNode(); label; label = texts.nextNode()) {
          const parent = label.parentElement!;
          if (!label.textContent?.trim() || parent.closest(".pill, .progress")) continue;
          const range = document.createRange();
          range.selectNodeContents(label);
          const l = range.getBoundingClientRect();
          // What cuts it off is its own element or the button; half a pixel is rounding.
          const box = parent.getBoundingClientRect();
          if (l.left < Math.max(r.left, box.left) - 0.5 || l.right > Math.min(r.right, box.right) + 0.5 || parent.scrollWidth > parent.clientWidth && parent !== button) {
            problems.push(`${text}: the label "${label.textContent}" is cut off`);
          }
        }
      }
      return problems;
    })).map((problem) => `${width}: ${problem}`));
  }
  return found;
}

/** The error is readable, the core's dot has its tooltip, and the keyboard reaches the whole message, at 1400, 1280 and 360 px. */
async function assertErrorReadable(page: Page, heights: Record<number, number>, message: string, offer: string | null): Promise<void> {
  assert.deepEqual(await barHeights(page), heights);
  assert.deepEqual((await unusableButtons(page)).filter((problem) => !problem.includes(message)), []);
  for (const width of [1400, 1280, 360]) {
    await setWidth(page, width);
    const seen = await page.evaluate(() => {
      const error = document.querySelector<HTMLElement>(".topbar-end [role=alert]")!;
      const dot = document.querySelector(".topbar .status > .dot")!.getBoundingClientRect();
      const hit = document.elementFromPoint((dot.left + dot.right) / 2, (dot.top + dot.bottom) / 2);
      // How wide "Could not save" is in the error's own font: this much of any error has to be readable.
      const context = document.createElement("canvas").getContext("2d")!;
      context.font = getComputedStyle(error.querySelector("button") ?? error).font;
      return { shown: error.clientWidth, needed: context.measureText("Could not save").width, dot: dot.width, inside: dot.right <= innerWidth, tooltip: hit?.closest("[title]")?.getAttribute("title") ?? "" };
    });
    assert.ok(seen.shown >= seen.needed, `${seen.shown} px of the error at ${width}, needed ${seen.needed}`);
    assert.equal(seen.dot, 8);
    assert.ok(seen.inside);
    assert.match(seen.tooltip, /^core ready · api .* · events open/);
    if (offer) assert.equal(await page.getByRole("button", { name: offer, exact: true }).getAttribute("title"), offer);

    await page.getByTestId("settings-button").focus();
    if (offer) await page.keyboard.press("Tab");
    await page.keyboard.press("Tab");
    assert.ok(await page.getByTestId("topbar-error").evaluate((el) => el === document.activeElement), `Tab reaches the error at ${width}`);
    await page.keyboard.press("Enter");
    const dialog = page.getByTestId("topbar-error-dialog");
    await dialog.getByText(message, { exact: true }).waitFor();
    await page.keyboard.press("Escape");
    await dialog.waitFor({ state: "hidden" });
  }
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

    test("labels are whole in a wide font too", async () => {
      await openProject(`${LONG_NAME}-font`);
      page = await openUi(browser, env);
      await page.getByTestId("plugins-offline").waitFor();
      await page.addStyleTag({ content: ':root { font-family: "Courier New", monospace !important; } .topbar button { letter-spacing: 0.5px; }' });
      // A label is cut off first where a row has just enough room, so the steps are small.
      const widths = Array.from({ length: 61 }, (_, i) => 1100 + 5 * i);
      assert.deepEqual(await unusableButtons(page, widths), []);
    });

    test("Save as keeps its width while it shows the progress", async () => {
      await call(env.client.api.POST("/project/untitled", {}));
      page = await openUi(browser, env);
      await page.getByTestId("plugins-offline").waitFor();
      const saveAs = page.getByTestId("save-as");
      const idle = (await saveAs.boundingBox())!;
      const heights = await barHeights(page);
      await setWidth(page, 1400);
      const answer = await holdAnswer(page, "POST", (url) => url.pathname === "/project/save-as");
      try {
        await page.evaluate((target) => {
          const driver = (globalThis as unknown as { __komaDirectorMockDriver: { stubSaveDialog(path: string): void } }).__komaDirectorMockDriver;
          driver.stubSaveDialog(target);
        }, path.join(env.work, "saved-as"));
        await saveAs.click();
        await saveAs.and(page.locator("[aria-busy=true]")).waitFor();
        await page.getByRole("button", { name: /^Saving…/ }).waitFor();
        assert.equal((await saveAs.boundingBox())!.width, idle.width);
        assert.deepEqual(await barHeights(page), heights);
        await answer.answered();
      } finally {
        await answer.release();
      }
    });

    for (const state of ["available", "downloading", "downloaded"] as const) {
      test(`an error stays readable beside an update that is ${state}`, async () => {
        await openProject(`${LONG_NAME}-${state}`);
        page = await openUi(browser, env, { update: { state, version: "9.9.9", message: null } });
        await page.getByTestId("plugins-offline").waitFor();
        await page.getByTestId("core-events").filter({ hasText: "open" }).waitFor();
        const offer = { available: "Update available", downloading: null, downloaded: "Update ready" }[state];
        if (offer) await page.getByRole("button", { name: offer }).waitFor();
        const heights = await barHeights(page);

        await page.route("**/settings/values/ui.theme", (route) => route.request().method() === "PUT"
          ? route.fulfill({ status: 500, contentType: "application/json", body: JSON.stringify({ error: { type: "SettingsError", message: "disk full" } }) })
          : route.continue());
        await page.getByTestId("settings-button").click();
        await page.getByTestId("settings-nav-general").click();
        await page.getByTestId("theme-dark").click();
        await page.getByTestId("theme-error").waitFor();
        await page.keyboard.press("Escape");
        await page.getByTestId("settings-dialog").waitFor({ state: "hidden" });
        await page.locator(".topbar-end [role=alert]").waitFor();
        await unrouteAndWait(page);
        await assertErrorReadable(page, heights, "Could not save theme: disk full", offer);

        // An error of the shell, such as a log folder that does not open, takes the same path.
        await page.evaluate(() => {
          const { __komaDirectorMockDriver: driver } = globalThis as unknown as { __komaDirectorMockDriver: { opened: string[]; clickMenu(command: string): void } };
          driver.opened.push = () => {
            throw new Error("the log folder could not be opened");
          };
          driver.clickMenu("help.openLogs");
        });
        await page.getByTestId("topbar-error").filter({ hasText: "the log folder" }).waitFor();
        await assertErrorReadable(page, heights, "the log folder could not be opened", offer);
      });
    }
  });
}
