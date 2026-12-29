// Importing from any workspace (scenario steps 1 and 2): a project without a gap opens in Arrange,
// Fill's empty state has the Import actions, and files dropped on Fill or Timeline are imported as cuts.
// Tested in Chromium and WebKit with the mock shell's dialog and drop.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import path from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Page } from "playwright-core";
import { BROWSERS, type Env, browserNames, openUi, saveOnFailure, startEnv, writeImages } from "./harness.ts";

type Driver = { stubOpenDialog(paths: string[] | null): void; dropFiles(paths: string[]): void };
const driver = (page: Page) => ({
  stubOpenDialog: (paths: string[]) =>
    page.evaluate((p) => (globalThis as unknown as { __komaDirectorMockDriver: Driver }).__komaDirectorMockDriver.stubOpenDialog(p), paths),
  dropFiles: (paths: string[]) =>
    page.evaluate((p) => (globalThis as unknown as { __komaDirectorMockDriver: Driver }).__komaDirectorMockDriver.dropFiles(p), paths),
});

for (const name of browserNames) {
  describe(`import from any workspace (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    afterEach(saveOnFailure(() => page, `import anywhere (${name})`));

    const cutCount = async () => (await call(env.client.api.GET("/project"))).project.cuts.length;
    const pressed = (workspace: string) => page.getByTestId(`workspace-${workspace}`).and(page.locator("[aria-pressed=true]"));

    before(async () => {
      env = await startEnv({ untitled: true });
      browser = await BROWSERS[name]!.launch({ headless: true });
      page = await openUi(browser, env);
    });
    after(async () => {
      await browser?.close();
      await env?.close();
    });

    test("a new project with only the blank cut opens in Arrange", async () => {
      await page.getByTestId("project-name").filter({ hasText: "Untitled" }).waitFor();
      await pressed("arrange").waitFor();
      await page.getByTestId("cut-count").filter({ hasText: "1 cut" }).waitFor();
    });

    test("a drop on Fill without gaps imports the cut and shows it in Arrange", async () => {
      await page.getByTestId("workspace-fill").click();
      await page.getByTestId("fill-empty").getByTestId("fill-import-files").waitFor();
      const [file] = await writeImages(path.join(env.work, "fill-drop"), 1, "fill");
      await driver(page).dropFiles([file!]);
      await pressed("arrange").waitFor();
      // The import replaces the untouched blank cut. The count is "1 cut" before and after, so
      // wait for the import itself: the grid shows the new cut's name.
      await page.getByText("fill001.png", { exact: true }).waitFor();
      await page.getByTestId("cut-count").filter({ hasText: "1 cut" }).waitFor();
      const cuts = (await call(env.client.api.GET("/project"))).project.cuts;
      assert.deepEqual(cuts.map((c) => c.name), ["fill001.png"]);
    });

    test("Fill's empty state imports images and then shows the gaps", async () => {
      await page.getByTestId("workspace-fill").click();
      const files = await writeImages(path.join(env.work, "fill-import"), 2, "more");
      await driver(page).stubOpenDialog(files);
      await page.getByTestId("fill-import-files").click();
      await page.getByTestId("fill-workspace").waitFor();
      assert.equal(await cutCount(), 3);
      await pressed("fill").waitFor();
    });

    test("a drop on Fill with gaps imports the cut and stays on Fill", async () => {
      const [file] = await writeImages(path.join(env.work, "fill-drop-2"), 1, "kept");
      await driver(page).dropFiles([file!]);
      const deadline = Date.now() + 10_000;
      while ((await cutCount()) !== 4) {
        if (Date.now() > deadline) throw new Error("the drop on Fill did not import a cut");
        await new Promise((resolve) => setTimeout(resolve, 50));
      }
      await page.locator("[data-testid=gap-row]").nth(2).waitFor();
      await pressed("fill").waitFor();
    });

    test("a drop on Timeline imports the cut and shows it in Arrange", async () => {
      await page.getByTestId("workspace-timeline").click();
      const [file] = await writeImages(path.join(env.work, "timeline-drop"), 1, "timeline");
      await driver(page).dropFiles([file!]);
      await pressed("arrange").waitFor();
      await page.getByTestId("cut-count").filter({ hasText: "5 cuts" }).waitFor();
    });
  });
}
