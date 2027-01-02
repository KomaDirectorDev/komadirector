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
  writeImages,
} from "./harness.ts";

type MockDriver = {
  stubOpenDialog(paths: string[] | null): void;
  stubSaveDialog(target: string | null): void;
  dropFiles(paths: string[]): void;
};

const driver = (page: Page) => ({
  stubSaveDialog: (target: string) =>
    page.evaluate((p) => (globalThis as unknown as { __komaDirectorMockDriver: MockDriver }).__komaDirectorMockDriver.stubSaveDialog(p), target),
  dropFiles: (paths: string[]) =>
    page.evaluate((p) => (globalThis as unknown as { __komaDirectorMockDriver: MockDriver }).__komaDirectorMockDriver.dropFiles(p), paths),
});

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

    test("blank or 0 timeline duration is kept and named on Save and Save as… button click, not reverted (#23)", LIMIT, async () => {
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

      // Untitled project: clicking Save as… also keeps blank duration and names it after copying.
      await call(env.client.api.POST("/project/untitled", { body: {} }));
      await page.getByTestId("project-name").filter({ hasText: "Untitled" }).waitFor();
      const [file] = await writeImages(path.join(env.work, `save-as-blank-${Date.now()}`), 1, "sb");
      await call(env.client.api.POST("/cuts/import", { body: { files: [file!] } }));
      await page.getByTestId("workspace-timeline").click();
      await page.locator(".timeline-clip button").first().click();
      await frames.waitFor();
      const target = path.join(env.work, `saved-blank-${Date.now()}`);
      await driver(page).stubSaveDialog(target);
      await frames.fill("");
      await page.getByTestId("save-as").click();
      await page.getByTestId("project-name").filter({ hasText: path.basename(target) }).waitFor({ timeout: 10_000 });
      await page.locator("[data-testid=save-notice][data-kind=info]")
        .filter({ hasText: "The project was saved to its new folder. Not applied yet, so not saved: a length on the timeline." })
        .waitFor({ timeout: 5_000 });
      assert.equal(await frames.inputValue(), "", "clicking Save as… keeps blank duration instead of reverting");
    });

    test("Save stops waiting with a tentative notice when a prompt save hangs, then clears it once answered (#23)", LIMIT, async () => {
      await openFill(2);
      if (!(await prompt().isVisible())) await page.getByTestId("fill-advanced-toggle").click();
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      await page.route("**/gaps/*/*/prompt", async (route) => {
        await gate;
        await route.continue();
      });
      try {
        await prompt().fill("hanging save");
        await prompt().press("Control+s");
        await page.locator("[data-testid=save-notice][data-kind=info]").filter({ hasText: "Saving…" }).waitFor();
        await page.locator("[data-testid=save-notice][data-kind=failed]")
          .filter({ hasText: "Not saved yet: the core has not answered." })
          .waitFor({ timeout: 10_000 });
        await page.locator("[data-testid=save]:enabled").waitFor({ timeout: 5_000 });
        assert.equal(await prompt().inputValue(), "hanging save");
        // Once the core finally answers the prompt save, the tentative notice goes away by itself.
        release();
        await notice().waitFor({ state: "detached", timeout: 10_000 });
        const { project } = await call(env.client.api.GET("/project"));
        assert.equal(project.gaps[0]?.prompt.text, "hanging save");
      } finally {
        await unrouteAndWait(page, release);
      }
    });

    test("Save waits through an import longer than 5 s and then reports Saved. (#23)", LIMIT, async () => {
      await newProject(2);
      await page.getByTestId("workspace-arrange").click();
      await page.getByTestId("cut-count").filter({ hasText: "2 cuts" }).waitFor();
      const [extra] = await writeImages(path.join(env.work, `slow-import-${Date.now()}`), 1, "slow");
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      await page.route("**/cuts/import", async (route) => {
        await gate;
        await route.continue();
      });
      try {
        await driver(page).dropFiles([extra!]);
        await page.getByTestId("import-progress").waitFor();
        await page.getByTestId("save").click();
        await page.locator("[data-testid=save-notice][data-kind=info]").filter({ hasText: "Saving…" }).waitFor();
        // Hold past the 5 s Save timeout: Save must still be waiting, not failed.
        await page.waitForTimeout(5_500);
        assert.equal(await notice().getAttribute("data-kind"), "info");
        assert.equal(await notice().textContent().then((t) => t?.includes("Saving…")), true);
        release();
        await page.locator("[data-testid=save-notice][data-kind=saved]").filter({ hasText: /^Saved\./ }).waitFor({ timeout: 10_000 });
        await page.getByTestId("cut-count").filter({ hasText: "3 cuts" }).waitFor();
      } finally {
        await unrouteAndWait(page, release);
      }
    });

    test("Save as… waits through an import longer than 5 s and then copies the project (#23)", LIMIT, async () => {
      await call(env.client.api.POST("/project/untitled", { body: {} }));
      await page.getByTestId("project-name").filter({ hasText: "Untitled" }).waitFor();
      await page.getByTestId("workspace-arrange").click();
      const [extra] = await writeImages(path.join(env.work, `slow-saveas-${Date.now()}`), 1, "slowsa");
      const target = path.join(env.work, `copied-after-import-${Date.now()}`);
      await driver(page).stubSaveDialog(target);
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      await page.route("**/cuts/import", async (route) => {
        await gate;
        await route.continue();
      });
      try {
        await driver(page).dropFiles([extra!]);
        await page.getByTestId("import-progress").waitFor();
        await page.getByTestId("save-as").click();
        await page.getByTestId("save-as-progress").waitFor();
        // Hold past the 5 s Save timeout: Save as must still wait for the import, then copy.
        await page.waitForTimeout(5_500);
        assert.equal(await page.getByTestId("save-as-progress").count(), 1);
        release();
        await page.getByTestId("project-name").filter({ hasText: path.basename(target) }).waitFor({ timeout: 10_000 });
        const { folder, project } = await call(env.client.api.GET("/project"));
        assert.equal(folder, target);
        assert.ok(project.cuts.some((cut) => cut.name === "slowsa001.png"));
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
