// Per-cut preprocessing pipeline in Arrange (FR-11):
// add/remove/reorder steps, run pipeline into derived/, preserve originals, toggle Source ⇄ result.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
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
  });
}
