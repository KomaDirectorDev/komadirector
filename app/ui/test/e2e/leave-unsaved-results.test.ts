// New, Open and Close with job results that could not be saved, in Chromium and WebKit with the mock shell: the
// next project cannot save them again, so the command stops once and says so, and goes on when it is chosen again.
// The core really runs the jobs; only the list the page reads says that saving their results failed, as on a full disk
//. Opening a kept Untitled project from its list stops in the same way. The end of the app is tested in shell-electron/test/quit-unsaved-results.test.ts.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import path from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page } from "playwright-core";
import { BROWSERS, type Env, browserNames, fetchRoute, openUi, projectSwitch, projectWithCuts, reloadSettledWorkspace, saveOnFailure, settleShownGap, startEnv, unrouteAndWait, writeImages } from "./harness.ts";

type WithDriver = { __komaDirectorMockDriver: { stubOpenDialog(paths: string[] | null): void; stubSaveDialog(path: string | null): void } };
/** Asking again counts only this long after the reason came up (`AGAIN_AFTER_MS` in ui/src/frame/leaving.ts). */
const AGAIN_AFTER_MS = 1_000;
const ONE = "1 job result is not saved. Open Jobs and choose Save results again.";

for (const name of browserNames) {
  describe(`leaving with results that are not saved (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    let other: string;
    /** Ids of the jobs the page is told about as not saved. */
    const unsaved = new Set<string>();
    afterEach(saveOnFailure(() => page, `leave-unsaved-results (${name})`));

    before(async () => {
      env = await startEnv();
      await projectWithCuts(env, 2);
      other = (await call(env.client.api.GET("/project"))).folder;
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env);
      // `loseResult` reloads the page, which an untitled project holds back (`beforeunload`): let it go.
      page.on("dialog", (dialog) => void dialog.accept().catch(() => undefined));
      await page.route("**/jobs", async (route) => {
        if (route.request().method() !== "GET") return route.continue();
        const response = await fetchRoute(route);
        const list = (await response.json()) as { jobs: { id: string; saveError: string | null }[] };
        for (const job of list.jobs) if (unsaved.has(job.id)) job.saveError = "No space left on device";
        await route.fulfill({ response, json: list });
      });
    });
    after(async () => {
      await unrouteAndWait(page); // an answer still being changed must not outlive the page
      await browser?.close();
      await env?.close();
    });

    const project = () => call(env.client.api.GET("/project"));
    const button = (label: string) => page.getByRole("button", { name: label, exact: true });
    const notice = (text: string) => page.getByTestId("save-notice").filter({ hasText: text });
    const read = () => page.waitForTimeout(AGAIN_AFTER_MS + 100);
    const shows = (folder: string) => page.getByTestId("project-name").filter({ hasText: path.basename(folder) }).waitFor();

    /** Runs a job to its end whose results the page then sees as not saved, in the project on screen. */
    async function loseResult(): Promise<void> {
      const [a, b] = (await project()).project.cuts;
      const { id } = await call(env.client.api.POST("/jobs", {
        body: { pluginId: "generate.fake-blend", input: { cut_a: a!.src, cut_b: b!.src, count: 1 }, useCache: false },
      }));
      const deadline = Date.now() + 15_000;
      while ((await call(env.client.api.GET("/jobs/{job_id}", { params: { path: { job_id: id } } }))).state !== "succeeded") {
        assert.ok(Date.now() < deadline, "the job did not finish");
        await new Promise((resolve) => setTimeout(resolve, 50));
      }
      unsaved.add(id);
      // Save Arrange (non-default for a 2-cut project) and wait for useResumeView to restore it
      // after reload before clicking Fill, so the page has read its settings by then.
      await reloadSettledWorkspace(env, page, "arrange"); // the page reads the list anew
      await page.getByTestId("jobs-unsaved").filter({ hasText: "1 not saved" }).waitFor();
      // Open Fill and wait for the gap's auto-classification job to be submitted and finished so
      // Close/New/Open tests the unsaved-results / untitled prompt instead of the running-jobs dialog.
      await page.getByTestId("workspace-fill").click();
      await settleShownGap(env, page);
    }

    /** A new saved project on screen with one result that is not saved. */
    async function start(): Promise<string> {
      await projectWithCuts(env, 2);
      const { folder } = await project();
      await shows(folder);
      await loseResult();
      return folder;
    }

    test("Close stops once and closes when chosen again", async () => {
      const folder = await start();
      await button("Close").click();
      await notice(`${ONE} Close again to leave without saving it.`).waitFor();
      assert.equal((await project()).folder, folder);
      await read();
      await projectSwitch(page, "close", () => button("Close").click());
      await page.getByTestId("no-project").waitFor();
    });

    test("clicking another gap keeps the unsaved job-results notice on screen (#27)", async () => {
      await projectWithCuts(env, 3);
      const { folder } = await project();
      await shows(folder);
      await loseResult();
      await button("Close").click();
      const shown = notice(`${ONE} Close again to leave without saving it.`);
      await shown.waitFor();
      await page.getByTestId("gap-select").nth(1).click();
      await page.locator("[data-testid=gap-row]").nth(1).and(page.locator("[data-active=true]")).waitFor();
      await settleShownGap(env, page);
      assert.equal(await shown.count(), 1, "the unsaved job-results notice stays after clicking another gap");
    });

    test("New and Open stop once each; another command does not count as the same", async () => {
      const folder = await start();
      await page.evaluate((f) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.stubOpenDialog([f]), other);
      await button("New…").click();
      await notice(`${ONE} Choose New again to leave without saving it.`).waitFor();
      await read();
      await button("Open…").click();
      await notice(`${ONE} Choose the same project command again to leave without saving it.`).waitFor();
      assert.equal((await project()).folder, folder);
      await read();
      await projectSwitch(page, "open", () => button("Open…").click());
      await shows(other);
      assert.equal(await page.getByTestId("save-notice").count(), 0, "the notice was about the last project");
    });

    test("with a job under way the stop comes first, then the question about the job; Go back leads out of both", async () => {
      const folder = await start();
      const [a, b] = (await project()).project.cuts;
      const { id } = await call(env.client.api.POST("/jobs", {
        body: { pluginId: "generate.fake-blend", input: { cut_a: a!.src, cut_b: b!.src, count: 64 }, settings: { step_delay_sec: 10 }, useCache: false },
      }));
      await page.getByTestId("jobs-indicator").click();
      await page.locator(`[data-testid=job][data-job-id="${id}"][data-state="running"]`).waitFor();
      await page.getByTestId("jobs-indicator").click(); // the drawer has a Close button of its own
      const question = page.getByTestId("switch-with-jobs");

      await button("Close").click();
      await notice(ONE).waitFor();
      assert.equal(await question.count(), 0, "one at a time");
      await read();
      await button("Close").click();
      await question.waitFor();
      assert.equal(await notice(ONE).count(), 0, "one at a time");
      await question.getByRole("button", { name: "Go back" }).click();
      assert.equal((await project()).folder, folder);

      // Nothing was given up by going back: the same way again.
      await button("Close").click();
      await notice(ONE).waitFor();
      await read();
      await button("Close").click();
      await projectSwitch(page, "close", () => question.getByRole("button", { name: "Cancel jobs and continue" }).click());
      await page.getByTestId("no-project").waitFor();
    });

    test("Untitled: the question comes first; after Save as it stops once, not twice", async () => {
      await call(env.client.api.POST("/project/untitled"));
      const files = await writeImages(path.join(env.work, "untitled-images"), 2);
      await call(env.client.api.POST("/cuts/import", { body: { files } }));
      await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor();
      await loseResult();
      const target = path.join(env.work, "saved-by-close");
      await page.evaluate((t) => (globalThis as unknown as WithDriver).__komaDirectorMockDriver.stubSaveDialog(t), target);
      await button("Close").click();
      await page.getByTestId("close-untitled").getByRole("button", { name: "Save as…" }).click();
      await notice(`The project was saved to its new folder. ${ONE} Close again to leave without saving it.`).waitFor();
      assert.equal((await project()).folder, target);
      await read();
      await projectSwitch(page, "close", () => button("Close").click());
      await page.getByTestId("no-project").waitFor();
    });

    test("the list of kept Untitled projects stops like Open; another entry does not count as the same", async () => {
      const kept: string[] = [];
      for (const count of [1, 2]) {
        kept.push((await call(env.client.api.POST("/project/untitled", { body: {} }))).folder);
        const files = await writeImages(path.join(env.work, `kept-${count}`), count, `kept-${count}`);
        await call(env.client.api.POST("/cuts/import", { body: { files } }));
      }
      const folder = await start();
      await page.getByTestId("show-kept-untitled").click();
      const entry = (cuts: string) => page.getByTestId("open-kept-untitled").filter({ hasText: `· ${cuts} ·` });
      /** Chooses an entry that must not open. Both stops show the same words, so the page's log tells the second. */
      const stops = async (cuts: string) => {
        const stopped = page.waitForEvent("console", { predicate: (m) => m.text().startsWith("leave: open stopped"), timeout: 10_000 });
        await Promise.all([stopped, entry(cuts).click()]);
        await notice(`${ONE} Choose the same project command again to leave without saving it.`).waitFor();
        assert.equal((await project()).folder, folder);
      };
      await stops("2 cuts");
      await read();
      await stops("1 cut");
      await read();
      await projectSwitch(page, "open", () => entry("1 cut").click()); // the list stayed open through both stops
      await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor();
      assert.equal((await project()).folder, kept[0]);
      assert.equal(await page.getByTestId("save-notice").count(), 0, "the notice was about the last project");
    });
  });
}
