// Per-cut preprocessing pipeline in Arrange (FR-11):
// add/remove/reorder steps, run pipeline into derived/, preserve originals, toggle Source ⇄ result,
// and the confirmation dialog for a step on a workflow pack that came with the project.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page } from "playwright-core";
import { BROWSERS, type Env, browserNames, openUi, projectWithCuts, saveOnFailure, startEnv } from "./harness.ts";

for (const name of browserNames) {
  describe(`preprocess (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    afterEach(saveOnFailure(() => page, `preprocess (${name})`));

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

    test("add, reorder, remove steps, run pipeline into derived/, and toggle Source ⇄ result", async () => {
      await page.getByTestId("workspace-arrange").click();
      await page.locator('[data-testid=cut-cell][data-index="0"]').click();
      await page.getByTestId("preprocess-panel").waitFor();

      const beforeProject = await call(env.client.api.GET("/project"));
      const cutBefore = beforeProject.project.cuts[0]!;
      const origPath = path.join(beforeProject.folder, cutBefore.src);
      const origBytes = await readFile(origPath);

      // Add two steps: preprocess.fake-tone and preprocess.bubbles-heuristic
      const select = page.getByTestId("preprocess-plugin-select");
      await select.selectOption("preprocess.fake-tone");
      await page.getByTestId("preprocess-add-step").click();
      await page.locator('[data-testid=preprocess-step]').first().waitFor();

      await select.selectOption("preprocess.bubbles-heuristic");
      await page.getByTestId("preprocess-add-step").click();
      await page.locator('[data-testid=preprocess-step]').nth(1).waitFor();

      const stepsAfterAdd = await page.locator("[data-testid=preprocess-step]").evaluateAll((els) =>
        els.map((el) => el.getAttribute("data-plugin-id")),
      );
      assert.deepEqual(stepsAfterAdd, ["preprocess.fake-tone", "preprocess.bubbles-heuristic"]);

      // Reorder: move the second step up to position 0
      await page.locator("[data-testid=preprocess-step]").nth(1).getByTestId("preprocess-step-up").click();
      await page.waitForFunction(() => {
        const els = [...document.querySelectorAll("[data-testid=preprocess-step]")];
        return els.length === 2 && els[0]?.getAttribute("data-plugin-id") === "preprocess.bubbles-heuristic";
      });

      // Remove the first step (bubbles-heuristic), leaving preprocess.fake-tone
      await page.locator("[data-testid=preprocess-step]").first().getByTestId("preprocess-step-remove").click();
      await page.waitForFunction(() => {
        const els = [...document.querySelectorAll("[data-testid=preprocess-step]")];
        return els.length === 1 && els[0]?.getAttribute("data-plugin-id") === "preprocess.fake-tone";
      });

      // Run preprocessing pipeline
      await page.getByTestId("preprocess-run").click();
      await page.getByTestId("preprocess-step-status").filter({ hasText: "done" }).waitFor({ timeout: 15_000 });
      await page.getByTestId("preview-mode").filter({ hasText: "Result (derived)" }).waitFor();

      // Core has derived/ output and original file is untouched
      const afterProject = await call(env.client.api.GET("/project"));
      const cutAfter = afterProject.project.cuts[0]!;
      assert.ok(cutAfter.derived?.startsWith("derived/"), `expected derived/ path, got ${cutAfter.derived}`);
      assert.equal(Buffer.compare(await readFile(origPath), origBytes), 0, "original cut file must not change");

      // Preview shows Result (derived=true) by default; toggle Source ⇄ result switches to Source and back
      const previewImg = page.getByTestId("selected-preview").locator("img");
      assert.equal(await previewImg.getAttribute("data-derived"), "true");
      assert.ok((await previewImg.getAttribute("src"))?.includes("derived=true"));

      await page.getByTestId("preprocess-toggle-view").click();
      await page.getByTestId("preview-mode").filter({ hasText: "Source (original)" }).waitFor();
      assert.equal(await previewImg.getAttribute("data-derived"), "false");
      assert.ok(!(await previewImg.getAttribute("src"))?.includes("derived=true"));

      await page.getByTestId("preprocess-toggle-view").click();
      await page.getByTestId("preview-mode").filter({ hasText: "Result (derived)" }).waitFor();
      assert.equal(await previewImg.getAttribute("data-derived"), "true");
    });

    test("a run with an unconfirmed pack opens its confirmation dialog, and runs nothing", async () => {
      // A project received from someone else: the pack's files are there, and nobody confirmed them here.
      const received = "preprocess.received";
      const { folder, project } = await call(env.client.api.GET("/project"));
      const pack = path.join(folder, "workflows", "preprocess-received");
      await mkdir(pack, { recursive: true });
      const graph = { 1: { class_type: "EmptyLatentImage", inputs: { width: 64, height: 64, batch_size: 1 } } };
      const mapping = {
        schema_version: 1, id: received, version: "1.0.0", role: "preprocess", name: "Received", description: "A test pack.",
      };
      await writeFile(path.join(pack, "workflow.json"), JSON.stringify(graph));
      await writeFile(path.join(pack, "mapping.json"), JSON.stringify(mapping));
      const cut = project.cuts[1]!;
      await call(env.client.api.PUT("/cuts/{cut_id}/preprocess", {
        params: { path: { cut_id: cut.id } },
        body: { steps: ["preprocess.fake-tone", received].map((pluginId) => ({ pluginId, settings: {}, enabled: true })) },
      }));
      await call(env.client.api.POST("/project/open", { body: { folder } }));
      const jobs = async () => (await call(env.client.api.GET("/jobs"))).jobs.filter((job) => job.tag.includes(cut.id));
      const trusted = async () =>
        (await call(env.client.api.GET("/plugins/{plugin_id}/trust", { params: { path: { plugin_id: received } } }))).trusted;
      assert.equal(await trusted(), false);

      await page.getByTestId("workspace-arrange").click();
      await page.locator(`[data-testid=cut-cell][data-cut-id="${cut.id}"]`).click();
      await page.locator(`[data-testid=preprocess-step][data-plugin-id="${received}"]`).waitFor();
      await page.locator(`[data-testid=preprocess-plugin-select] option[value="${received}"]`).waitFor({ state: "attached" });

      const dialog = page.getByTestId("plugin-trust-dialog");
      await page.getByTestId("preprocess-run").click();
      await dialog.waitFor({ timeout: 15_000 });
      assert.match((await dialog.textContent()) ?? "", /preprocess\.received/);
      assert.match((await page.getByTestId("preprocess-error").textContent()) ?? "", /has not been confirmed/);
      assert.deepEqual(await jobs(), [], "the step before it did not run either");
      await page.getByTestId("trust-cancel-btn").click();
      await dialog.waitFor({ state: "detached" });
      assert.equal(await trusted(), false);
      await page.getByTestId("preprocess-error").waitFor(); // still true: nobody confirmed it

      await page.getByTestId("preprocess-run").click();
      await page.getByTestId("trust-confirm-btn").click({ timeout: 15_000 });
      await dialog.waitFor({ state: "detached", timeout: 15_000 });
      assert.equal(await trusted(), true);
      await page.getByTestId("preprocess-error").waitFor({ state: "detached", timeout: 10_000 }); // before the next run
      const answer = page.waitForResponse((r) => r.url().includes("/preprocess/run") && r.request().method() === "POST");
      await page.getByTestId("preprocess-run").click();
      assert.equal((await answer).status(), 200);
      assert.equal(await dialog.count(), 0);
    });
  });
}
