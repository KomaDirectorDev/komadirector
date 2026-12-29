// Close and New over an untitled project with a job under way: "Cancel jobs and continue" and then Save as…
// used to end with "Finish or cancel queued and running jobs before Save as.", because nothing had cancelled them.
// Now the jobs go on until a folder is chosen; then the core cancels them, waits for them and saves.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page } from "playwright-core";
import { BROWSERS, type Env, browserNames, openUi, projectSwitch, saveOnFailure, startEnv, writeImages } from "./harness.ts";

/** The answer of the next folder dialog only: the mock shell answers any later one as cancelled. */
async function stubSave(page: Page, target: string | null): Promise<void> {
  await page.evaluate((t) => {
    (globalThis as unknown as { __komaDirectorMockDriver: { stubSaveDialog(path: string | null): void } }).__komaDirectorMockDriver.stubSaveDialog(t);
  }, target);
}

for (const name of browserNames) {
  describe(`Save as with jobs under way (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    let untitledFolder: string;
    afterEach(saveOnFailure(() => page, `save as with jobs (${name})`));

    before(async () => {
      env = await startEnv({ untitled: true });
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env);
      await fillUntitled("first");
    });
    after(async () => {
      await browser?.close();
      await env?.close();
    });

    /** Gives the open untitled project two cuts and waits until they are shown. */
    async function fillUntitled(prefix: string): Promise<void> {
      await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor();
      const files = await writeImages(path.join(env.work, `in-${prefix}`), 2, prefix);
      await call(env.client.api.POST("/cuts/import", { body: { files } }));
      await page.getByTestId("workspace-arrange").click();
      await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor();
      untitledFolder = (await call(env.client.api.GET("/project"))).folder;
    }

    /** Starts a job that does not end by itself during the test (10 s for each of 64 images; the plugin takes no more). */
    async function startJob(): Promise<string> {
      const [a, b] = (await call(env.client.api.GET("/project"))).project.cuts;
      const job = await call(env.client.api.POST("/jobs", {
        body: { pluginId: "generate.fake-blend", input: { cut_a: a!.src, cut_b: b!.src, count: 64 }, settings: { step_delay_sec: 10 }, useCache: false },
      }));
      return job.id;
    }

    /** Waits until the page's own list has the job running: New and Close decide from that list. */
    async function waitShown(id: string): Promise<void> {
      await page.getByTestId("jobs-indicator").click();
      await page.locator(`[data-testid=job][data-job-id="${id}"][data-state="running"]`).waitFor();
      await page.getByTestId("jobs-indicator").click(); // the drawer has a Close button of its own
    }

    const jobState = async (id: string) => (await call(env.client.api.GET("/jobs/{job_id}", { params: { path: { job_id: id } } }))).state;
    const isUnfinished = async (id: string) => ["queued", "running"].includes(await jobState(id));

    /** Close or New…, then "Cancel jobs and continue": leaves the Save as / Don't save / Cancel question open. */
    async function agreeToCancel(button: "Close" | "New…", jobs: RegExp): Promise<void> {
      await page.getByRole("button", { name: button, exact: true }).click();
      const prompt = page.getByTestId("switch-with-jobs").filter({ hasText: jobs });
      await prompt.getByRole("button", { name: "Cancel jobs and continue" }).click();
      await page.getByTestId("close-untitled").waitFor();
    }
    const chooseSaveAs = () => page.getByTestId("close-untitled").getByRole("button", { name: "Save as…" }).click();

    async function assertCancelledRecord(folder: string, id: string): Promise<void> {
      const record = JSON.parse(await readFile(path.join(folder, "runs", `${id}.json`), "utf8")) as { state: string };
      assert.equal(record.state, "cancelled");
    }

    test("no folder, or one that cannot be used, cancels nothing; a new job is asked about; then Close saves", async () => {
      const first = await startJob();
      await waitShown(first);

      await stubSave(page, null); // the folder dialog is cancelled
      await agreeToCancel("Close", /1 job is still queued or running/);
      await chooseSaveAs();
      await page.getByTestId("close-untitled").waitFor({ state: "detached" });
      assert.equal(await isUnfinished(first), true, "the job goes on");
      assert.equal((await call(env.client.api.GET("/project"))).folder, untitledFolder);

      const full = path.join(env.work, "full");
      await mkdir(full);
      await writeFile(path.join(full, "notes.txt"), "mine");
      await stubSave(page, full);
      await agreeToCancel("Close", /1 job is still queued or running/);
      await chooseSaveAs();
      await page.getByRole("alert").filter({ hasText: "folder is not empty" }).waitFor();
      assert.equal(await isUnfinished(first), true, "a folder that cannot be used costs no job");

      // A job the user has not seen starts while the Save as question is up.
      const target = path.join(env.work, "saved-by-close");
      await stubSave(page, target);
      await agreeToCancel("Close", /1 job is still queued or running/);
      const second = await startJob();
      await chooseSaveAs();
      const again = page.getByTestId("switch-with-jobs").filter({ hasText: /2 jobs are still queued or running/ });
      await again.getByTestId("switch-jobs-changed").waitFor();
      await again.getByRole("button", { name: "Go back" }).click();
      await again.waitFor({ state: "detached" });
      assert.equal(await isUnfinished(first), true);
      assert.equal(await isUnfinished(second), true);
      assert.equal(existsSync(target), false, "nothing was saved");

      // Now both are known. The folder is asked for again: "Go back" ended the Save as that had chosen one.
      await stubSave(page, target);
      await waitShown(second);
      await agreeToCancel("Close", /2 jobs are still queued or running/);
      await projectSwitch(page, "close", chooseSaveAs);
      await page.getByTestId("no-project").waitFor();
      assert.equal(existsSync(path.join(target, "project.json")), true);
      await assertCancelledRecord(target, first);
      await assertCancelledRecord(target, second);
    });

    test("New… saves the untitled project and starts another one", async () => {
      await projectSwitch(page, "untitled", () => page.getByRole("button", { name: "New…", exact: true }).click());
      await fillUntitled("second");
      const job = await startJob();
      await waitShown(job);
      const target = path.join(env.work, "saved-by-new");
      await stubSave(page, target);
      await agreeToCancel("New…", /1 job is still queued or running/);
      await projectSwitch(page, "untitled", chooseSaveAs);
      await page.getByTestId("project-name").filter({ hasText: /^Untitled$/ }).waitFor();
      await page.getByTestId("cut-count").filter({ hasText: "1 cut" }).waitFor();
      assert.notEqual((await call(env.client.api.GET("/project"))).folder, untitledFolder);
      assert.equal(existsSync(path.join(target, "project.json")), true);
      await assertCancelledRecord(target, job);
    });
  });
}
