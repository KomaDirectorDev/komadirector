// Plugin status and the job drawer in a browser, against the fake plugins and a remote plugin
// that cannot be reached: indicators, progress, cancel, failure with the plugin's error, retry,
// pausing the queue, clearing finished jobs.
import { type CoreClient, call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Locator, Page } from "playwright-core";
import { BROWSERS, type Env, browserNames, openUi, saveOnFailure, projectWithCuts, settleGapClassification, startEnv } from "./harness.ts";

/** A fake-blend job between the first two cuts. Fake knobs: a wait per candidate, a forced failure. */
async function submit(client: CoreClient, tag: string, settings: { step_delay_sec?: number; fail?: string } = {}, count = 4) {
  const cuts = (await call(client.api.GET("/project"))).project.cuts;
  return call(
    client.api.POST("/jobs", {
      body: { pluginId: "generate.fake-blend", input: { cut_a: cuts[0]!.src, cut_b: cuts[1]!.src, count }, settings, tag, useCache: false },
    }),
  );
}

const row = (page: Page, id: string): Locator => page.locator(`[data-testid=job][data-job-id="${id}"]`);
const rowIn = (page: Page, id: string, state: string): Locator => page.locator(`[data-testid=job][data-job-id="${id}"][data-state="${state}"]`);

/**
 * Waits until a mark of the Jobs indicator is gone. The drawer can show a job's new state a moment before the
 * indicator does: an answer to its own request can render it again before the news of the list is out. That is
 * read from the code, not reproduced.
 */
const markGone = (page: Page, testId: string): Promise<void> => page.getByTestId(testId).waitFor({ state: "detached", timeout: 5_000 });

for (const name of browserNames) {
  describe(`jobs and plugins (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    afterEach(saveOnFailure(() => page, `jobs and plugins (${name})`));

    before(async () => {
      env = await startEnv({
        // Port 9 (discard) is closed on test machines: the core cannot reach this plugin.
        manifests: { offline: { id: "generate.offline-remote", runner: "remote", url: "http://127.0.0.1:9", timeoutSec: 2 } },
      });
      await projectWithCuts(env, 4);
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env);
      await page.getByTestId("project-name").filter({ hasNotText: "No project" }).waitFor();
      await settleGapClassification(env);
    });
    after(async () => {
      await browser?.close();
      await env?.close();
    });

    test("plugin status: counts match the registry and the unreachable plugin shows its reason", async () => {
      const listed = await call(env.client.api.GET("/plugins"));
      const readyCount = listed.plugins.filter((p) => p.unavailableReason === null).length;
      const offlineCount = listed.plugins.length - readyCount;
      assert.ok(readyCount >= 7, `expected at least 7 ready plugins, got ${readyCount}`);
      await page.getByTestId("plugins-ready").filter({ hasText: `${readyCount} ready` }).waitFor();
      await page.getByTestId("plugins-offline").filter({ hasText: `${offlineCount} offline` }).waitFor();
      await page.getByTestId("plugins-indicator").click();
      const offline = page.locator('[data-testid=plugin][data-plugin-id="generate.offline-remote"]');
      assert.equal(await offline.getAttribute("data-state"), "offline");
      assert.match(await offline.getByTestId("plugin-reason").innerText(), /^Offline: /);
      assert.equal(await page.locator('[data-testid=plugin][data-state="ready"]').count(), readyCount);
      await page.getByTestId("plugins-check").click();
      await offline.getByTestId("plugin-health").filter({ hasText: "Health: unavailable" }).waitFor();
      await page.locator('[data-testid=plugin][data-plugin-id="generate.fake-blend"]').getByTestId("plugin-health").filter({ hasText: "Health: ok" }).waitFor();
      await page.getByTestId("plugins-indicator").click(); // toggles the panel closed
      await page.getByTestId("plugin-panel").waitFor({ state: "detached" });
    });

    test("a running job shows progress and can be cancelled, then retried", async () => {
      await page.getByTestId("jobs-indicator").click();
      await page.getByTestId("jobs-empty").waitFor();
      const job = await submit(env.client, "gap c001→c002", { step_delay_sec: 0.5 }, 20);
      await page.getByTestId("jobs-running").filter({ hasText: "1 running" }).waitFor();
      const running = rowIn(page, job.id, "running");
      await running.waitFor();
      assert.equal(await running.locator(".job-title").innerText(), "generate · gap c001→c002");
      await running.getByTestId("job-detail").filter({ hasText: /candidate \d+\/20/ }).waitFor(); // progress events arrive
      assert.ok(Number(await running.getByTestId("job-progress").getAttribute("value")) > 0);
      await running.getByTestId("job-cancel").click();
      const cancelled = rowIn(page, job.id, "cancelled");
      await cancelled.waitFor();
      await markGone(page, "jobs-running");
      // Retry submits it again: same plugin, input, settings and seed (the core's retry), as a new job.
      await cancelled.getByTestId("job-retry").click();
      const retried = page.locator("[data-testid=job]").filter({ has: page.locator(".pill", { hasText: "retry" }) });
      await retried.waitFor();
      const retriedId = (await retried.getAttribute("data-job-id"))!;
      const info = await call(env.client.api.GET("/jobs/{job_id}", { params: { path: { job_id: retriedId } } }));
      assert.equal(info.retryOf, job.id);
      assert.equal(info.seed, job.seed);
      await call(env.client.api.POST("/jobs/{job_id}/cancel", { params: { path: { job_id: retriedId } } }));
      await rowIn(page, retriedId, "cancelled").waitFor();
    });

    test("a failed job shows the plugin's error and can be retried", async () => {
      const job = await submit(env.client, "gap c003→c004", { fail: "plugin offline (connection refused)" });
      const failed = rowIn(page, job.id, "failed");
      await failed.waitFor();
      await page.getByTestId("jobs-failed").filter({ hasText: "1 failed" }).waitFor();
      const error = failed.getByTestId("job-error");
      assert.equal(await error.locator("summary").innerText(), "Failed: plugin offline (connection refused)");
      await error.locator("summary").click();
      assert.match(await error.innerText(), new RegExp(`seed ${job.seed}`));
      await failed.getByTestId("job-retry").click();
      // The same settings fail again: a second failure, the first one stays listed.
      await page.getByTestId("jobs-failed").filter({ hasText: "2 failed" }).waitFor();
    });

    test("pausing the queue holds queued jobs; clear finished empties the list", async () => {
      await page.getByTestId("queue-pause").click();
      await page.getByTestId("queue-paused").waitFor();
      await page.getByTestId("jobs-paused").waitFor();
      const job = await submit(env.client, "while paused");
      await rowIn(page, job.id, "queued").waitFor();
      await page.getByTestId("jobs-queued").filter({ hasText: "1 queued" }).waitFor();
      await page.waitForTimeout(300);
      assert.equal(await row(page, job.id).getAttribute("data-state"), "queued");
      await page.getByTestId("queue-resume").click();
      await rowIn(page, job.id, "succeeded").waitFor();
      await markGone(page, "jobs-paused");
      await page.getByTestId("jobs-clear").click();
      await page.getByTestId("jobs-empty").waitFor();
      await markGone(page, "jobs-failed");
      assert.equal((await call(env.client.api.GET("/jobs"))).jobs.length, 0);
    });
  });
}
