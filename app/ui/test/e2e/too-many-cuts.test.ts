// Soft limit of cuts per project: an import that takes the project above the core's
// `cutSoftLimit` (500) shows a dismissible warning in Arrange; at 500 there is none, and the import is
// never refused. Tested in Chromium and WebKit with the mock shell's open dialog.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import path from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page } from "playwright-core";
import { BROWSERS, type Env, browserNames, openUi, projectWithCuts, saveOnFailure, startEnv, writeImages } from "./harness.ts";

type Driver = { stubOpenDialog(paths: string[] | null): void };
const stubOpenDialog = (page: Page, paths: string[]) =>
  page.evaluate((p) => (globalThis as unknown as { __komaDirectorMockDriver: Driver }).__komaDirectorMockDriver.stubOpenDialog(p), paths);

for (const name of browserNames) {
  describe(`soft limit of cuts (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    const limit = 500;
    afterEach(saveOnFailure(() => page, `soft limit of cuts (${name})`));

    const importOne = async (prefix: string) => {
      const files = await writeImages(path.join(env.work, prefix), 1, prefix);
      await stubOpenDialog(page, files);
      await page.getByTestId("import-files").click();
    };

    before(async () => {
      env = await startEnv();
      await projectWithCuts(env, limit - 1);
      assert.equal((await call(env.client.api.GET("/project"))).cutSoftLimit, limit);
      browser = await BROWSERS[name]!.launch({ headless: true });
      page = await openUi(browser, env);
      await page.getByTestId("workspace-arrange").click();
      await page.getByTestId("cut-count").filter({ hasText: `${limit - 1} cuts` }).waitFor();
    });
    after(async () => {
      await browser?.close();
      await env?.close();
    });

    test("an import that reaches the limit shows no warning", async () => {
      await importOne("at");
      await page.getByTestId("cut-count").filter({ hasText: `${limit} cuts` }).waitFor();
      assert.equal(await page.getByTestId("too-many-cuts").count(), 0);
    });

    test("an import above the limit succeeds and warns, and the warning can be dismissed", async () => {
      await importOne("above");
      await page.getByTestId("cut-count").filter({ hasText: `${limit + 1} cuts` }).waitFor();
      const warning = page.getByTestId("too-many-cuts");
      await warning.waitFor();
      const text = await warning.textContent();
      assert.match(text ?? "", new RegExp(`${limit + 1} cuts, more than ${limit}`));
      assert.match(text ?? "", /splitting the work into several projects/);
      assert.equal((await call(env.client.api.GET("/project"))).project.cuts.length, limit + 1);
      await page.getByTestId("too-many-cuts-dismiss").click();
      await warning.waitFor({ state: "detached" });
    });
  });
}
