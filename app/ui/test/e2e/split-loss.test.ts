// Splits written while other work is on its way (issue #70): nothing the user made or started goes away without a
// word. Each test holds a request, or the question of Apply, at the moment that matters; none waits for a time.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import path from "node:path";
import { after, afterEach, before, beforeEach, describe, test } from "node:test";
import type { Browser, Dialog, Page } from "playwright-core";
import { fetchRoute } from "../../../test/fetch-route.ts";
import { BROWSERS, type Env, browserNames, openUi, saveOnFailure, settleShownGap, startEnv, unrouteAndWait, writeImages } from "./harness.ts";

const box = (top: number, bottom: number) => [[5, top], [95, top], [95, bottom], [5, bottom]];
const APPLY = "**/pages/*/splits";
const FROM_RUN = "**/pages/*/splits/from-run";
const STEPS = "**/cuts/*/preprocess";

for (const name of browserNames) {
  describe(`splits beside other work (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    let images: string[];
    let projects = 0;
    /** The page split into three cuts, and their ids. */
    let pageId: string;
    let cutIds: string[];
    const releasers: (() => void)[] = [];
    /** Answers a question of the page. */
    let answer: (dialog: Dialog) => Promise<void>;
    afterEach(saveOnFailure(() => page, `split-loss (${name})`));

    before(async () => {
      env = await startEnv();
      images = await writeImages(path.join(env.work, "images"), 1);
      browser = await BROWSERS[name]!.launch();
    });
    after(async () => {
      await browser?.close();
      await env?.close();
    });

    beforeEach(async () => {
      await call(env.client.api.POST("/jobs/resume"));
      projects += 1;
      await call(env.client.api.POST("/project/create", { body: { folder: path.join(env.work, `proj${projects}`) } }));
      const imported = await call(env.client.api.POST("/pages/import", { body: { path: images[0]! } }));
      pageId = imported.page.id;
      const { width, height } = imported.page;
      const scaled = [box(2, 30), box(35, 60), box(65, 98)].map((points) => points.map(([x, y]) => [(x! * width) / 100, (y! * height) / 100]));
      const saved = await call(env.client.api.PUT("/pages/{page_id}/splits", {
        params: { path: { page_id: pageId } }, body: { polygons: scaled, was: [] },
      }));
      cutIds = saved.cuts.map((cut) => cut.id);
      page = await openUi(browser, env);
      // Fill classifies the gap it shows, which is then something the question of Apply names: always, not only
      // when the class came in time.
      await settleShownGap(env, page);
      answer = (dialog) => dialog.accept();
      page.on("dialog", (dialog) => void answer(dialog));
      await page.getByTestId("workspace-arrange").click();
      await page.getByTestId("cut-count").filter({ hasText: "3 cuts" }).waitFor();
    });
    afterEach(async () => {
      await unrouteAndWait(page, releasers.splice(0));
      await page?.context().close();
    });

    const project = async () => (await call(env.client.api.GET("/project"))).project;
    const order = async () => (await project()).cuts.map((cut) => cut.id);
    const gapOf = async (after: string, before: string) => (await project()).gaps.find((gap) => gap.after === after && gap.before === before);
    const splitError = (text: string | RegExp) => page.getByTestId("split-error").filter({ hasText: text }).waitFor({ timeout: 10_000 });

    /** Holds the next request to `url`; `sent` resolves once the page made it, `release` lets the core have it. */
    const hold = async (url: string) => {
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      releasers.push(release);
      let made!: () => void;
      const sent = new Promise<void>((resolve) => (made = resolve));
      await page.route(url, async (route) => {
        made();
        await gate;
        await route.continue();
      }, { times: 1 });
      return { sent, release };
    };
    const openPage = async () => {
      await page.getByTestId("open-page-view").click();
      await page.locator("[data-testid=split-polygon]").nth(2).waitFor();
    };
    /** Takes the second split away on screen. */
    const deleteSecond = async () => {
      await page.locator("[data-testid=split-list-item][data-split-index='1']").click();
      await page.getByTestId("delete-split").click();
      await page.locator("[data-testid=split-polygon]").nth(2).waitFor({ state: "detached" });
    };
    const addStep = async (steps: number) => {
      await call(env.client.api.PUT("/cuts/{cut_id}/preprocess", {
        params: { path: { cut_id: cutIds[1]! } },
        body: { steps: Array.from({ length: steps }, () => ({ id: null, pluginId: "preprocess.fake-tone", settings: {}, enabled: true })) },
      }));
    };
    /** Starts a generation for the gap between the first two cuts; the paused queue keeps it from ending. */
    const generate = async () => {
      await call(env.client.api.POST("/jobs/pause"));
      const { cuts } = await project();
      return await call(env.client.api.POST("/jobs", {
        body: {
          pluginId: "generate.fake-blend", input: { cut_a: cuts[0]!.src, cut_b: cuts[1]!.src }, settings: {},
          gap: [cutIds[0]!, cutIds[1]!], tag: `gap ${cutIds[0]}→${cutIds[1]}`,
        },
      }));
    };

    test("Apply is refused while a generation that started just before makes something for a gap it removes", async () => {
      await openPage();
      await deleteSecond();
      const { sent, release } = await hold(APPLY);
      await page.getByTestId("apply-splits").click();
      await sent;
      const job = await generate();
      release();
      await splitError("The splits were not applied because a job for a cut or gap they remove has not finished. Wait for it, resume the queue if it is paused, or cancel it, then apply them again.");
      assert.deepEqual(await order(), cutIds);
      assert.equal(await page.locator("[data-testid=split-polygon]").count(), 2, "the edits stay");

      await call(env.client.api.POST("/jobs/{job_id}/cancel", { params: { path: { job_id: job.id } } }));
      await page.getByTestId("apply-splits").click();
      await page.getByTestId("apply-splits").filter({ hasText: /^Apply splits$/ }).waitFor();
      assert.deepEqual(await order(), [cutIds[0], cutIds[2]]);
      assert.equal(await page.getByTestId("split-error").count(), 0);
    });

    test("a segmentation is not applied when a generation started just before its result is written", async () => {
      await openPage();
      const { sent, release } = await hold(FROM_RUN);
      await page.getByTestId("run-segment").click();
      await sent;
      await generate();
      release();
      await splitError(/Not applied: a job for cuts of this page has not finished\. Wait for the job, resume the queue if it is paused, or cancel the job;/);
      assert.deepEqual(await order(), cutIds);
    });

    test("a segmentation is not applied when a preprocess Run started just before its result is written", async () => {
      await addStep(1);
      await openPage();
      const { sent, release } = await hold(FROM_RUN);
      await page.getByTestId("run-segment").click();
      await sent;
      await call(env.client.api.POST("/jobs/pause"));
      const res = await call(env.client.api.POST("/cuts/{cut_id}/preprocess/run", {
        params: { path: { cut_id: cutIds[1]! } },
        body: { useCache: false },
      }));
      assert.equal(res.jobs[0]?.cutId, cutIds[1]);
      release();
      await splitError(/Not applied: a job for cuts of this page has not finished\. Wait for the job, resume the queue if it is paused, or cancel the job;/);
      assert.deepEqual(await order(), cutIds);
    });

    test("a preprocess Run started right before Split says a job has not finished, not that work was added while splitting", async () => {
      await addStep(1);
      // Produce a real succeeded segmentation run first, then pause the queue and start the preprocess job before Split.
      const segSubmitted = await call(env.client.api.POST("/jobs", {
        body: { pluginId: "segment.fake-gutters", input: { page: (await project()).pages[0]!.src }, settings: {} },
      }));
      let segDone = segSubmitted;
      const deadline = Date.now() + 20_000;
      while (segDone.state === "queued" || segDone.state === "running") {
        assert.ok(Date.now() < deadline, "segmentation run finishes");
        await new Promise((resolve) => setTimeout(resolve, 20));
        segDone = await call(env.client.api.GET("/jobs/{job_id}", { params: { path: { job_id: segSubmitted.id } } }));
      }
      assert.equal(segDone.state, "succeeded");

      await call(env.client.api.POST("/jobs/pause"));
      const preprocess = await call(env.client.api.POST("/cuts/{cut_id}/preprocess/run", {
        params: { path: { cut_id: cutIds[1]! } },
        body: { useCache: false },
      }));
      await openPage();
      await page.route("**/jobs", async (route) => {
        if (route.request().method() === "POST") {
          await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(segDone) });
          return;
        }
        await route.continue();
      }, { times: 1 });
      await page.getByTestId("run-segment").click();
      const banner = page.getByTestId("split-error");
      await banner.filter({ hasText: "Not applied: a job for cuts of this page has not finished." }).waitFor({ timeout: 10_000 });
      const text = await banner.textContent();
      assert.ok(text && !/added/.test(text), `must not say work was added while splitting: ${text}`);
      assert.equal(preprocess.jobs[0]?.cutId, cutIds[1]);
      assert.deepEqual(await order(), cutIds);
    });

    test("a preprocessing step that comes after the splits took its cut away is named in the Grid", async () => {
      await page.locator('[data-testid=cut-cell][data-index="1"]').click();
      await page.getByTestId("preprocess-plugin-select").selectOption("preprocess.fake-tone");
      const { sent, release } = await hold(STEPS);
      await page.getByTestId("preprocess-add-step").click();
      await sent;
      const { pages } = await project();
      await call(env.client.api.PUT("/pages/{page_id}/splits", {
        params: { path: { page_id: pageId } },
        body: { polygons: [pages[0]!.splits[0]!.polygon, pages[0]!.splits[2]!.polygon], cutIds: [cutIds[0]!, cutIds[2]!] },
      }));
      await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor();
      await page.getByTestId("preprocess-panel").waitFor({ state: "detached" });
      release();
      await page.getByTestId("step-error").filter({ hasText: `The preprocessing steps of cut ${cutIds[1]} were not saved: unknown cut` }).waitFor({ timeout: 10_000 });

      // Steps of another cut say nothing about these: it stays until the user dismisses it.
      await page.locator('[data-testid=cut-cell][data-index="0"]').click();
      await page.getByTestId("preprocess-add-step").click();
      await page.getByTestId("preprocess-step").waitFor();
      assert.equal(await page.getByTestId("step-error").count(), 1);
      await page.getByTestId("step-error-dismiss").click();
      await page.getByTestId("step-error").waitFor({ state: "detached" });
    });

    test("a step added while Apply asks its question keeps the cut, and the next question knows it", async () => {
      await addStep(1);
      await openPage();
      await deleteSecond();
      const apply = page.getByTestId("apply-splits");
      answer = async (question) => {
        await addStep(2); // the page stands still while it asks
        await question.accept();
      };
      await apply.click();
      await splitError("The splits were not applied because work on a cut they remove, or the order of the cuts, changed first.");
      assert.equal((await project()).cuts.find((cut) => cut.id === cutIds[1])?.preprocess.length, 2);

      const questions: string[] = [];
      answer = async (question) => {
        questions.push(question.message());
        await question.accept();
      };
      await apply.click();
      await apply.filter({ hasText: /^Apply splits$/ }).waitFor();
      assert.equal(questions.length, 1);
      assert.match(questions[0]!, /preprocessing steps/);
      assert.deepEqual(await order(), [cutIds[0], cutIds[2]]);
    });

    test("a prompt and a result that a gap got while Apply asks its question are not taken away", async () => {
      await openPage();
      await deleteSecond();
      const apply = page.getByTestId("apply-splits");
      const [after, before] = cutIds as [string, string, string];
      const questions: string[] = [];
      answer = async (question) => {
        questions.push(question.message());
        if (questions.length === 1) {
          await call(env.client.api.PUT("/gaps/{after}/{before}/prompt", { params: { path: { after, before } }, body: { text: "she turns", by: null } }));
          await generate();
          await call(env.client.api.POST("/jobs/resume"));
          const deadline = Date.now() + 20_000;
          while ((await gapOf(after, before))?.runs.length !== 1) {
            assert.ok(Date.now() < deadline, "the generation is in its gap");
            await new Promise((resolve) => setTimeout(resolve, 20));
          }
        }
        await question.accept();
      };
      await apply.click();
      await splitError("The splits were not applied because work on a cut they remove, or the order of the cuts, changed first.");
      assert.deepEqual(await order(), cutIds);
      const kept = await gapOf(after, before);
      assert.deepEqual([kept?.prompt.text, kept?.runs.length], ["she turns", 1]);

      // The page has read it: it asks anew, and the user's answer counts.
      await apply.click();
      await apply.filter({ hasText: /^Apply splits$/ }).waitFor();
      assert.equal(questions.length, 2);
      assert.deepEqual(await order(), [cutIds[0], cutIds[2]]);
    });

    test("work elsewhere in the project that Apply does not know of keeps nothing back", async () => {
      await openPage();
      await deleteSecond();
      const { sent, release } = await hold(APPLY);
      await page.getByTestId("apply-splits").click();
      await sent;
      await call(env.client.api.PUT("/cuts/{cut_id}/preprocess", {
        params: { path: { cut_id: cutIds[2]! } }, body: { steps: [{ id: null, pluginId: "preprocess.fake-tone", settings: {}, enabled: true }] },
      }));
      await call(env.client.api.POST("/cuts/import", { body: { files: images } }));
      release();
      await page.getByTestId("apply-splits").filter({ hasText: /^Apply splits$/ }).waitFor();
      assert.equal(await page.getByTestId("split-error").count(), 0);
      const { cuts } = await project();
      assert.deepEqual(cuts.slice(0, 2).map((cut) => cut.id), [cutIds[0], cutIds[2]]);
      assert.equal(cuts[1]!.preprocess.length, 1);
    });

    test("a new order of the cuts that Apply does not know of is not undone", async () => {
      await openPage();
      await deleteSecond();
      const { sent, release } = await hold(APPLY);
      await page.getByTestId("apply-splits").click();
      await sent;
      await call(env.client.api.POST("/cuts/move", { body: { ids: [cutIds[0]!], index: 3 } }));
      release();
      await splitError("The splits were not applied because work on a cut they remove, or the order of the cuts, changed first.");
      assert.deepEqual(await order(), [cutIds[1], cutIds[2], cutIds[0]]);
    });

    test("a cut inserted between two cuts of the page while Apply is on its way keeps its place", async () => {
      await openPage();
      await deleteSecond();
      const { sent, release } = await hold(APPLY);
      await page.getByTestId("apply-splits").click();
      await sent;
      const imported = await call(env.client.api.POST("/cuts/import", { body: { files: images, index: 1 } }));
      const inserted = imported.cuts[0]!.id;
      release();
      await splitError("The splits were not applied because work on a cut they remove, or the order of the cuts, changed first.");
      assert.deepEqual(await order(), [cutIds[0], inserted, cutIds[1], cutIds[2]]);
    });

    test("an unanswered segmentation request can be cancelled, and a late answer does no harm", async () => {
      await openPage();
      const { sent, release } = await hold("**/plugins/*/settings/validate");
      await page.getByTestId("run-segment").click();
      await sent;
      await page.getByTestId("segmenting-status").waitFor();
      await page.getByTestId("cancel-segment").click();
      await page.getByTestId("segmenting-status").waitFor({ state: "detached" });

      // Release the unanswered validate response after Cancel: it must not submit a job or overwrite splits.
      const jobsBefore = (await call(env.client.api.GET("/jobs"))).jobs.length;
      release();
      await deleteSecond();
      await page.getByTestId("apply-splits").click();
      await page.getByTestId("apply-splits").filter({ hasText: /^Apply splits$/ }).waitFor();
      assert.deepEqual(await order(), [cutIds[0], cutIds[2]]);
      assert.equal((await call(env.client.api.GET("/jobs"))).jobs.length, jobsBefore, "late validate did not submit a job");
    });

    test("Cancel cancels a queued segmentation job, including when POST /jobs answers after Cancel", async () => {
      await openPage();
      await call(env.client.api.POST("/jobs/pause"));
      let releaseSubmit!: () => void;
      const submitGate = new Promise<void>((resolve) => (releaseSubmit = resolve));
      releasers.push(releaseSubmit);
      let submitSent!: () => void;
      const sent = new Promise<void>((resolve) => (submitSent = resolve));
      let submittedId = "";
      await page.route("**/jobs", async (route) => {
        if (route.request().method() !== "POST") return route.continue();
        const response = await fetchRoute(route);
        const body = (await response.json()) as { id: string };
        submittedId = body.id;
        submitSent();
        await submitGate;
        await route.fulfill({ response });
      }, { times: 1 });

      await page.getByTestId("run-segment").click();
      await sent;
      await page.getByTestId("cancel-segment").filter({ hasText: "Cancel" }).click();
      await page.getByTestId("segmenting-status").waitFor({ state: "detached" });
      releaseSubmit();

      const deadline = Date.now() + 10_000;
      let state = "";
      while (state !== "cancelled") {
        assert.ok(Date.now() < deadline, `job ${submittedId} is cancelled (was ${state})`);
        state = (await call(env.client.api.GET("/jobs/{job_id}", { params: { path: { job_id: submittedId } } }))).state;
        if (state !== "cancelled") await new Promise((resolve) => setTimeout(resolve, 25));
      }
      assert.deepEqual(await order(), cutIds);
    });

    test("Stop waiting while from-run is held before the core warns and later shows the written splits", async () => {
      await openPage();
      const { sent, release } = await hold(FROM_RUN);
      await page.getByTestId("run-segment").click();
      await sent;
      const stopBtn = page.getByTestId("cancel-segment");
      await stopBtn.filter({ hasText: "Stop waiting" }).waitFor();
      await stopBtn.click();
      await page.getByTestId("segmenting-status").waitFor({ state: "detached" });
      await splitError("Stopped waiting: the splits may still be written. Check the page before splitting again.");
      assert.deepEqual(await order(), cutIds);

      // Releasing the held from-run writes the new splits and the page updates to show the truth.
      release();
      const deadline = Date.now() + 10_000;
      while ((await order()).join(",") === cutIds.join(",")) {
        assert.ok(Date.now() < deadline, "new splits committed after release");
        await new Promise((resolve) => setTimeout(resolve, 25));
      }
      const nextIds = await order();
      await page.locator("[data-testid=split-list-item]").filter({ hasText: nextIds[0]! }).waitFor({ timeout: 10_000 });
    });

    test("Stop waiting after from-run wrote with its answer kept back rereads and shows the written splits", async () => {
      await openPage();
      let releaseAnswer!: () => void;
      const answerGate = new Promise<void>((resolve) => (releaseAnswer = resolve));
      releasers.push(releaseAnswer);
      let written!: () => void;
      const committed = new Promise<void>((resolve) => (written = resolve));
      await page.route(FROM_RUN, async (route) => {
        const response = await fetchRoute(route);
        written();
        await answerGate;
        await route.fulfill({ response });
      }, { times: 1 });

      await page.getByTestId("run-segment").click();
      await committed;
      const nextIds = await order();
      assert.notDeepEqual(nextIds, cutIds, "the core already wrote the new cuts");

      const stopBtn = page.getByTestId("cancel-segment");
      await stopBtn.filter({ hasText: "Stop waiting" }).waitFor();
      await stopBtn.click();
      await page.getByTestId("segmenting-status").waitFor({ state: "detached" });
      await splitError("Stopped waiting: the splits may still be written. Check the page before splitting again.");
      await page.locator("[data-testid=split-list-item]").filter({ hasText: nextIds[0]! }).waitFor({ timeout: 10_000 });

      // Letting the kept-back HTTP answer arrive later does no harm.
      releaseAnswer();
      assert.deepEqual(await order(), nextIds);
    });
  });
}
