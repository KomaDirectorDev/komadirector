// An answer about jobs reaches the page after the events of what happened since. The answer to POST /jobs put a job that
// had ended and was cleared back as "queued", and New, Open and Close asked about a job that no longer exists. The answer
// to Clear finished brought back the whole list of its time: a job that had ended since as "queued", and the pause.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page } from "playwright-core";
import {
  BROWSERS, type Env, browserNames, openUi, projectWithCuts, saveOnFailure, settleGapClassification, settleShownGap, startEnv,
} from "./harness.ts";
import { holdAnswer } from "./held-answer.ts";

for (const name of browserNames) {
  describe(`a late answer to a job request (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    afterEach(saveOnFailure(() => page, `late-job-answer (${name})`));
    before(async () => {
      env = await startEnv();
      await projectWithCuts(env, 2);
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env);
      await settleShownGap(env, page);
      await settleGapClassification(env);
      await page.getByTestId("jobs-indicator").click();
      await page.getByTestId("jobs-empty").waitFor();
    });
    after(async () => {
      await browser?.close();
      await env?.close();
    });

    const rowIn = (id: string, state: string) => page.locator(`[data-testid=job][data-job-id="${id}"][data-state="${state}"]`);
    /** Submits a job past the page, which hears of it by its events; never from the cache, so that it can wait in the queue. */
    async function submit(): Promise<string> {
      const [a, b] = (await call(env.client.api.GET("/project"))).project.cuts;
      const { id } = await call(env.client.api.POST("/jobs", {
        body: { pluginId: "generate.fake-blend", input: { cut_a: a!.src, cut_b: b!.src, count: 1 }, settings: {}, useCache: false },
      }));
      return id;
    }

    /** Generates candidates as a user does and holds the answer; runs `meanwhile` once the job is shown as ended. */
    async function withHeldAnswer(meanwhile: (id: string) => Promise<void>): Promise<string> {
      const held = await holdAnswer(page, "POST", ({ pathname }) => pathname === "/jobs");
      let id: string;
      try {
        await page.getByTestId("generate-btn").click();
        ({ id } = (await (await held.answered()).json()) as { id: string });
        await rowIn(id, "succeeded").waitFor({ timeout: 20_000 });
        await meanwhile(id);
      } finally {
        await held.release();
      }
      await held.delivered();
      // The page has taken the answer once the button that waits for it can be used again.
      await page.waitForFunction(() => !document.querySelector<HTMLButtonElement>('[data-testid="generate-btn"]')!.disabled);
      await page.waitForTimeout(300);
      return id;
    }
    const states = () => page.locator("[data-testid=job]").evaluateAll((rows) => rows.map((row) => row.getAttribute("data-state")));
    /** How many marks of unfinished jobs the top bar shows; New, Open and Close ask about those jobs. */
    const pills = () => page.locator("[data-testid=jobs-queued], [data-testid=jobs-running]").count();

    test("a job that ended by itself stays ended", async () => {
      await withHeldAnswer(async () => {});
      assert.deepEqual([await states(), await pills()], [["succeeded"], 0]);
      await page.getByTestId("jobs-clear").click();
      await page.getByTestId("jobs-empty").waitFor();
    });

    test("a job removed with Clear finished does not come back", async () => {
      await withHeldAnswer(async () => {
        await page.getByTestId("jobs-clear").click();
        await page.getByTestId("jobs-empty").waitFor();
      });
      assert.deepEqual([await states(), await pills()], [[], 0]);
      assert.equal((await call(env.client.api.GET("/jobs"))).jobs.length, 0);
    });

    test("a late answer to Clear finished brings back neither a queued job nor the pause", async () => {
      const finished = await submit();
      await rowIn(finished, "succeeded").waitFor({ timeout: 20_000 });
      await page.getByTestId("queue-pause").click();
      await page.getByTestId("queue-paused").waitFor();
      const waiting = await submit();
      await rowIn(waiting, "queued").waitFor();
      const held = await holdAnswer(page, "POST", ({ pathname }) => pathname === "/jobs/clear");
      try {
        await page.getByTestId("jobs-clear").click();
        const answer = (await (await held.answered()).json()) as { jobs: { id: string; state: string }[]; paused: boolean };
        assert.deepEqual([answer.jobs.map((job) => [job.id, job.state]), answer.paused], [[[waiting, "queued"]], true]);
        await rowIn(finished, "succeeded").waitFor({ state: "detached" }); // by the event, before the answer
        await page.getByTestId("queue-resume").click();
        await rowIn(waiting, "succeeded").waitFor({ timeout: 20_000 });
        await page.getByTestId("queue-paused").waitFor({ state: "detached" });
      } finally {
        await held.release();
      }
      await held.delivered();
      await page.waitForTimeout(500); // the page has taken the answer, and has read the jobs again
      assert.deepEqual([await states(), await pills(), await page.getByTestId("queue-paused").count()], [["succeeded"], 0, 0]);
    });

    test("a render removed with Clear finished does not come back with the late answer to Export", async () => {
      await page.getByTestId("workspace-timeline").click();
      const panel = page.getByTestId("timeline-export");
      await panel.getByTestId("export-plugin").locator('option[value="render.fake-gif"]').waitFor({ state: "attached" });
      await panel.getByTestId("export-plugin").selectOption("render.fake-gif");
      const held = await holdAnswer(page, "POST", ({ pathname }) => pathname === "/timeline/export");
      try {
        await panel.getByTestId("export-render").click();
        const { id } = (await (await held.answered()).json()) as { id: string };
        await rowIn(id, "succeeded").waitFor({ timeout: 20_000 });
        // The list that is read again after Clear finished comes first: after the late answer it would hide the defect.
        const reread = page.waitForResponse((r) => r.request().method() === "GET" && new URL(r.url()).pathname === "/jobs", { timeout: 15_000 });
        await page.getByTestId("jobs-clear").click();
        await (await reread).finished();
        await page.getByTestId("jobs-empty").waitFor();
      } finally {
        await held.release();
      }
      await held.delivered();
      await page.waitForTimeout(300);
      assert.deepEqual([await states(), await pills()], [[], 0]);
      await panel.getByTestId("export-output").waitFor(); // the panel has taken the answer and shows the video of the run
    });
  });
}
