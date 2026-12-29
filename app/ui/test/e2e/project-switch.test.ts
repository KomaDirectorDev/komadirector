// New, Open and Close cancel every unfinished job in the core: with jobs queued or running the UI
// asks first. "Go back" keeps the project and its jobs; continuing cancels them.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import path from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page } from "playwright-core";
import { BROWSERS, type Env, browserNames, openUi, projectWithCuts, saveOnFailure, settleGapClassification, startEnv } from "./harness.ts";

for (const name of browserNames) {
  describe(`project switch with jobs (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    afterEach(saveOnFailure(() => page, `project switch with jobs (${name})`));

    before(async () => {
      env = await startEnv();
      await projectWithCuts(env, 2);
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env);
      await page.getByTestId("project-name").filter({ hasNotText: "No project" }).waitFor();
      await settleGapClassification(env);
    });
    after(async () => {
      await browser?.close();
      await env?.close();
    });

    test("Close with a running job asks first; Go back keeps it, continuing cancels it", async () => {
      const { folder, project } = await call(env.client.api.GET("/project"));
      const [a, b] = project.cuts;
      const job = await call(env.client.api.POST("/jobs", {
        body: { pluginId: "generate.fake-blend", input: { cut_a: a!.src, cut_b: b!.src, count: 4 }, settings: { step_delay_sec: 5 }, useCache: false },
      }));
      // After the switch the job belongs to an opening that is no longer open: GET /jobs/{id} answers
      // 404 (docs/design/project-opening.md). It runs in private storage under the config folder,
      // which is removed when it ends; a job ending after its opening was retired writes no run
      // record (docs/design/project-opening-queue.md).
      const record = path.join(folder, "runs", `${job.id}.json`);
      const state = async () => {
        const answer = await env.client.api.GET("/jobs/{job_id}", { params: { path: { job_id: job.id } } });
        if (answer.response.status !== 404) return answer.data?.state;
        return existsSync(path.join(env.work, "config", "jobs", job.id)) ? "running" : "ended";
      };
      await page.getByTestId("jobs-indicator").click();
      await page.locator(`[data-testid=job][data-job-id="${job.id}"][data-state="running"]`).waitFor();
      await page.getByTestId("jobs-indicator").click(); // the drawer has a Close button of its own

      await page.getByRole("button", { name: "Close", exact: true }).click();
      const prompt = page.getByTestId("switch-with-jobs");
      await prompt.filter({ hasText: "1 job is still queued or running" }).waitFor();
      await prompt.getByRole("button", { name: "Go back" }).click();
      await prompt.waitFor({ state: "detached" });
      assert.equal((await call(env.client.api.GET("/project"))).folder, folder);
      assert.equal(await state(), "running");

      await page.getByRole("button", { name: "Close", exact: true }).click();
      await prompt.getByRole("button", { name: "Cancel jobs and continue" }).click();
      await page.getByTestId("no-project").waitFor();
      const deadline = Date.now() + 15_000;
      while ((await state()) !== "ended") {
        assert.ok(Date.now() < deadline, "the job was not cancelled");
        await new Promise((r) => setTimeout(r, 50));
      }
      assert.equal(existsSync(record), false, "a job ending after its opening was retired is discarded");
    });
  });
}
