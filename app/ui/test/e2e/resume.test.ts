// Coming back where the user stopped (scenario 2 steps 1–2): Arrange's "Fill gaps →", the
// workspace and gap remembered per project in the core's app settings and restored when the UI opens the
// project again, and the "Reopen the last project on launch" setting (on by default; the core reads it at
// launch, covered in core/tests/test_untitled.py and the Electron scenario test).
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page } from "playwright-core";
import { BROWSERS, type Env, browserNames, openUi, projectWithCuts, saveOnFailure, startEnv } from "./harness.ts";

const activeGap = (page: Page) => page.locator("[data-testid=gap-row][data-active=true]");

for (const name of browserNames) {
  describe(`resume a project (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    let ids: string[] = [];
    afterEach(saveOnFailure(() => page, `resume (${name})`));

    before(async () => {
      env = await startEnv();
      await projectWithCuts(env, 3);
      ids = (await call(env.client.api.GET("/project"))).project.cuts.map((c) => c.id);
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env);
    });
    after(async () => {
      await browser?.close();
      await env?.close();
    });

    test("Fill gaps → goes to Fill on the first gap with nothing chosen", async () => {
      await page.getByTestId("workspace-arrange").click();
      await page.getByTestId("fill-gaps").click();
      await page.getByTestId("fill-workspace").waitFor();
      assert.equal(await page.getByTestId("workspace-fill").getAttribute("aria-pressed"), "true");
      await activeGap(page).and(page.locator(`[data-gap-key="${ids[0]}->${ids[1]}"]`)).waitFor();
    });

    test("the workspace and gap come back when the project opens again", async () => {
      await page.locator(`[data-testid=gap-row][data-gap-key="${ids[1]}->${ids[2]}"] [data-testid=gap-select]`).click();
      await activeGap(page).and(page.locator(`[data-gap-key="${ids[1]}->${ids[2]}"]`)).waitFor();
      await page.getByTestId("workspace-timeline").click();
      const folder = (await call(env.client.api.GET("/project"))).folder;
      const remembered = async () => {
        const views = (await call(env.client.api.GET("/settings"))).values["ui.projectViews"] as Record<string, unknown> | undefined;
        return views?.[folder];
      };
      const expected = JSON.stringify({ workspace: "timeline", gap: [ids[1], ids[2]] });
      const deadline = Date.now() + 10_000;
      while (JSON.stringify(await remembered()) !== expected) {
        if (Date.now() > deadline) assert.fail(`the view was not remembered: ${JSON.stringify(await remembered())}`);
        await new Promise((r) => setTimeout(r, 50));
      }
      // A new window session starts in Fill on the first gap unless a view is remembered.
      await page.reload();
      await page.getByTestId("workspace-timeline").and(page.locator("[aria-pressed=true]")).waitFor();
      await page.getByTestId("workspace-fill").click();
      await activeGap(page).and(page.locator(`[data-gap-key="${ids[1]}->${ids[2]}"]`)).waitFor();
    });

    test("Settings › General: reopening the last project is on by default and can be turned off", async () => {
      await page.getByTestId("settings-button").click();
      await page.getByTestId("settings-nav-general").click();
      const box = page.getByTestId("reopen-last-setting");
      assert.equal(await box.isChecked(), true);
      await box.uncheck();
      const deadline = Date.now() + 10_000;
      while ((await call(env.client.api.GET("/settings"))).values["project.reopenLast"] !== false) {
        if (Date.now() > deadline) assert.fail("project.reopenLast was not saved");
        await new Promise((r) => setTimeout(r, 50));
      }
      await box.check();
      while ((await call(env.client.api.GET("/settings"))).values["project.reopenLast"] !== true) {
        if (Date.now() > deadline + 10_000) assert.fail("project.reopenLast was not saved");
        await new Promise((r) => setTimeout(r, 50));
      }
      await page.getByRole("button", { name: "Close settings" }).click();
    });

    test("Settings › General: diagnostic logging is off by default, warns while on, and turns off", async () => {
      await page.getByTestId("settings-button").click();
      await page.getByTestId("settings-nav-general").click();
      const box = page.getByTestId("diagnostic-log-setting");
      // Saved, and in effect in the core (the mode it reports comes from the setting, not the environment).
      const saved = async (want: boolean) => {
        const deadline = Date.now() + 10_000;
        for (;;) {
          const settings = await call(env.client.api.GET("/settings"));
          if (settings.values["logging.diagnostic"] === want && settings.diagnosticLogging.on === want) {
            assert.equal(settings.diagnosticLogging.source, "setting");
            return;
          }
          if (Date.now() > deadline) assert.fail(`logging.diagnostic was not saved and applied as ${want}`);
          await new Promise((r) => setTimeout(r, 50));
        }
      };
      assert.equal(await box.isChecked(), false);
      assert.equal(await page.getByTestId("diagnostic-log-override").count(), 0);
      // Unconfirmed until the shell answers `log.mode` on mount, then no warning while off.
      await page.getByTestId("diagnostic-log-warning").waitFor({ state: "detached", timeout: 10_000 });
      await box.check();
      await saved(true);
      assert.match(await page.getByTestId("diagnostic-log-warning").innerText(), /private data or credentials/);
      await box.uncheck();
      await saved(false);
      // The warning goes only once the core and the shell (`log.mode`) both report the mode off.
      await page.getByTestId("diagnostic-log-warning").waitFor({ state: "detached", timeout: 10_000 });
      await page.getByRole("button", { name: "Close settings" }).click();
    });
  });
}
