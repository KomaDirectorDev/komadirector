// Regression tests for issues #23 and #27: lost mask on Regenerate validation failure,
// blank/0 timeline duration on Save button click, hanging Save timeout, and stale "Not saved"
// after a newer prompt save succeeds.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { rm } from "node:fs/promises";
import path from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page } from "playwright-core";
import {
  BROWSERS,
  type Env,
  browserNames,
  cutOrder,
  openUi,
  projectWithCuts,
  saveOnFailure,
  settleShownGap,
  startEnv,
  unrouteAndWait,
} from "./harness.ts";

const LIMIT = { timeout: 60_000 };

for (const name of browserNames) {
  describe(`lost input around Save and Regenerate (${name})`, { concurrency: 1 }, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;

    before(async () => {
      env = await startEnv();
      await projectWithCuts(env, 4);
      browser = await BROWSERS[name]!.launch({ headless: true });
      page = await openUi(browser, env);
      page.setDefaultTimeout(15_000);
      await page.getByTestId("core-events").filter({ hasText: "open" }).waitFor();
    });

    afterEach(saveOnFailure(() => page, `lost-input (${name})`));

    after(async () => {
      await browser?.close();
      await env?.close();
    });

    const newProject = async (cuts: number) => {
      await rm(path.join(env.work, "images"), { recursive: true, force: true });
      await projectWithCuts(env, cuts);
      assert.equal((await cutOrder(env)).length, cuts);
      const { folder } = await call(env.client.api.GET("/project"));
      await page.getByTestId("project-name").filter({ hasText: path.basename(folder) }).waitFor();
    };

    const openFill = async (cuts = 4) => {
      await newProject(cuts);
      await page.getByTestId("workspace-fill").click();
      await page.getByTestId("fill-workspace").waitFor();
      await settleShownGap(env, page);
    };

    const prompt = () => page.getByTestId("gap-prompt");
    const notice = () => page.getByTestId("save-notice");
    const dropped = () => page.getByTestId("dropped-inputs");

    test("mask and its prompt are named as dropped when the gap disappears while Regenerate fails validation (#27)", LIMIT, async () => {
      await openFill(4);
      const { project } = await call(env.client.api.GET("/project"));
      const [a, b, c] = project.cuts.map((cut) => cut.id) as [string, string, string];
      await call(env.client.api.POST("/jobs", {
        body: {
          pluginId: "generate.fake-blend",
          input: { cut_a: project.cuts[0]!.src, cut_b: project.cuts[1]!.src, count: 1 },
          gap: [a, b],
          seed: 3,
        },
      }));
      await page.getByTestId("candidate-item").first().click();
      await page.getByTestId("candidate-mask").click();
      await page.locator("[data-testid=mask-invert]:enabled").click();
      await page.locator("[data-testid=mask-undo]:enabled").waitFor();
      await page.getByTestId("mask-prompt").fill("a red scarf");

      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      await page.route("**/plugins/*/settings/validate", async (route) => {
        await gate;
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          headers: { "Access-Control-Allow-Origin": env.origin },
          body: JSON.stringify({ ok: false, issues: [{ path: ["steps"], message: "invalid" }] }),
        });
      });
      try {
        await page.getByTestId("mask-regenerate").click();
        await page.getByTestId("mask-regenerate").filter({ hasText: "Queuing…" }).waitFor();
        // Reorder cuts from outside so the gap a->b disappears while validation is in flight.
        await call(env.client.api.POST("/cuts/move", { body: { ids: [a], index: 4 } }));
        await page.locator(`[data-testid=gap-row][data-gap-key="${b}->${c}"][data-active=true]`).waitFor();
        await page.getByTestId("mask-editor").waitFor({ state: "detached" });
        release();
        await dropped().filter({ hasText: "dropped: the mask, the prompt of the masked area a red scarf." }).waitFor({ timeout: 5_000 });
      } finally {
        await unrouteAndWait(page, release);
      }
    });

    test("blank or 0 timeline duration is kept and named on Save button click, not reverted with Saved. (#23)", LIMIT, async () => {
      await newProject(2);
      await page.getByTestId("workspace-timeline").click();
      await page.locator(".timeline-clip button").first().click();
      const frames = page.getByLabel("Duration in frames");
      await frames.waitFor();

      for (const bad of ["", "0"]) {
        await frames.fill(bad);
        await page.getByTestId("save").click();
        await page.locator("[data-testid=save-notice][data-kind=info]")
          .filter({ hasText: "Not applied yet, so not saved: a length on the timeline." })
          .waitFor({ timeout: 5_000 });
        assert.equal(await frames.inputValue(), bad, `clicking Save keeps ${JSON.stringify(bad)} instead of reverting`);
        await page.getByTestId("dismiss-save-notice").click();
      }
    });

    test("Save stops waiting and reports timeout instead of staying stuck on Saving… when a request hangs (#23)", LIMIT, async () => {
      await openFill(2);
      if (!(await prompt().isVisible())) await page.getByTestId("fill-advanced-toggle").click();
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      await page.route("**/gaps/*/*/prompt", async (route) => {
        await gate;
        await route.abort();
      });
      try {
        await prompt().fill("hanging save");
        await prompt().press("Control+s");
        await page.locator("[data-testid=save-notice][data-kind=info]").filter({ hasText: "Saving…" }).waitFor();
        await page.locator("[data-testid=save-notice][data-kind=failed]")
          .filter({ hasText: "Not saved: The core did not answer in time" })
          .waitFor({ timeout: 10_000 });
        await page.locator("[data-testid=save]:enabled").waitFor({ timeout: 5_000 });
        assert.equal(await prompt().inputValue(), "hanging save");
      } finally {
        await unrouteAndWait(page, release);
      }
    });

    test("Save reports Saved. when an earlier prompt save fails and a newer prompt save for the same gap succeeds (#23, #33)", LIMIT, async () => {
      await openFill(2);
      if (!(await prompt().isVisible())) await page.getByTestId("fill-advanced-toggle").click();
      let releaseFirst!: () => void;
      const firstGate = new Promise<void>((resolve) => (releaseFirst = resolve));
      let calls = 0;
      await page.route("**/gaps/*/*/prompt", async (route) => {
        calls += 1;
        if (calls === 1) {
          await firstGate;
          await route.fulfill({
            status: 500,
            contentType: "application/json",
            headers: { "Access-Control-Allow-Origin": env.origin },
            body: JSON.stringify({ error: { type: "ProjectWriteError", message: "transient write failure" } }),
          });
          return;
        }
        await route.continue();
      });
      try {
        await prompt().fill("first attempt");
        await prompt().blur();
        await prompt().fill("second attempt");
        await prompt().press("Control+s");
        await page.locator("[data-testid=save-notice][data-kind=info]").filter({ hasText: "Saving…" }).waitFor();
        releaseFirst();
        await page.locator("[data-testid=save-notice][data-kind=saved]").filter({ hasText: /^Saved\./ }).waitFor({ timeout: 10_000 });
        assert.equal(await notice().getAttribute("data-kind"), "saved");
        assert.equal(await prompt().inputValue(), "second attempt");
        const { project } = await call(env.client.api.GET("/project"));
        assert.equal(project.gaps[0]?.prompt.text, "second attempt");
      } finally {
        await unrouteAndWait(page, releaseFirst);
      }
    });
  });
}
