// Timeline export (FR-17): choose a render plugin, a size and fps, render as a core job and
// see the output. Uses `render.fake-gif` so the browser test stays fast; the real
// `render.webcodecs` path is tested in app/render-webcodecs.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import path from "node:path";
import { test } from "node:test";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import type { Page } from "playwright-core";
import { BROWSERS, browserNames, fetchRoute, openUi, projectWithCuts, startEnv, unrouteAndWait } from "./harness.ts";

type Driver = { stubSaveDialog(path: string | null): void; readonly revealed: readonly string[]; readonly opened: readonly string[] };
type MockGlobals = { __komaDirectorMockDriver: Driver };
const stubSave = (page: Page, target: string) =>
  page.evaluate((t) => (globalThis as unknown as MockGlobals).__komaDirectorMockDriver.stubSaveDialog(t), target);
const handedOn = (page: Page) =>
  page.evaluate(() => {
    const d = (globalThis as unknown as MockGlobals).__komaDirectorMockDriver;
    return { revealed: [...d.revealed], opened: [...d.opened] };
  });

for (const name of browserNames) {
  test(`exports the timeline with a render plugin (${name})`, { timeout: 60_000 }, async () => {
    const env = await startEnv();
    try {
      await projectWithCuts(env, 2);
      const browser = await BROWSERS[name]!.launch({ headless: true });
      try {
        const page = await openUi(browser, env);
        try {
          await page.route("**/timeline/model-licences", async (route) => {
          if (route.request().method() !== "GET") return route.continue();
          await route.fulfill({
            response: await fetchRoute(route),
            json: [{ pluginId: "generate.restricted-model", model: "Fixture model", licence: {
              status: "declared", name: "Fixture licence", nonCommercial: true,
            } }],
          });
        });
        await page.getByRole("button", { name: "Timeline", exact: true }).click();
        const panel = page.getByTestId("timeline-export");
        await panel.waitFor();
        // The timeline is built on open.
        await page.getByRole("list", { name: "Main track" }).getByRole("listitem").nth(1).waitFor();
        assert.equal(await panel.getByTestId("export-out-of-date").count(), 0);

        // The first plugin list may wait for health checks (up to 3 s while a render runtime starts).
        await panel.getByTestId("export-plugin").locator('option[value="render.fake-gif"]').waitFor({ state: "attached" });
        const plugins = await panel.getByTestId("export-plugin").locator("option").allTextContents();
        assert.ok(plugins.some((p) => p.startsWith("render.fake-gif")), plugins.join(", "));
        await panel.getByTestId("export-plugin").selectOption("render.fake-gif");
        const sizes = await panel.getByTestId("export-size").locator("option").allTextContents();
        assert.deepEqual(sizes, ["1080×1920 (project)", "540×960", "270×480"]);
        await panel.getByTestId("export-size").selectOption({ label: "270×480" });
        assert.equal(await panel.getByTestId("export-fps").inputValue(), "30");
        assert.equal(await panel.getByTestId("export-fps-note").count(), 0);
        await panel.getByTestId("export-fps").fill("15");
        await panel.getByTestId("export-fps-note").filter({ hasText: "from 30 fps to whole frames at 15 fps" }).waitFor();
        await panel.getByTestId("export-fps").fill("30");
        await panel.getByTestId("export-fps-note").waitFor({ state: "detached" });
        await panel.getByText("Settings").click();
        await panel.getByTestId("settings-form").waitFor();

        await panel.getByTestId("export-model-licence-warning")
          .filter({ hasText: "Fixture model" }).waitFor();
        await panel.getByTestId("export-render").click();
        const output = panel.getByTestId("export-output");
        await output.waitFor({ timeout: 30_000 });
        const rel = await output.innerText();
        assert.match(rel, /^runs\/.+\/video\.gif$/);
        assert.equal(await panel.getByTestId("export-job").getAttribute("data-state"), "succeeded");
        await panel.getByRole("button", { name: "Show in folder" }).waitFor();

        // Working elsewhere and coming back keeps the render and its actions.
        const awayAndBack = async () => {
          await page.getByRole("button", { name: "Fill", exact: true }).click();
          await panel.waitFor({ state: "detached" });
          await page.getByRole("button", { name: "Timeline", exact: true }).click();
          await panel.waitFor();
        };
        await awayAndBack();
        assert.equal(await panel.getByTestId("export-output").innerText(), rel);
        assert.equal(await panel.getByTestId("export-job").getAttribute("data-state"), "succeeded");
        await panel.getByRole("button", { name: "Save video as…" }).waitFor();

        const { folder } = await call(env.client.api.GET("/project"));
        const gif = await readFile(path.join(folder, rel));
        assert.equal(gif.subarray(0, 3).toString("ascii"), "GIF");
        assert.deepEqual([gif.readUInt16LE(6), gif.readUInt16LE(8)], [270, 480]);

        // The finished GIF is available before choosing its destination. A different extension
        // must never redirect the write to an existing file.
        const target = path.join(env.work, "videos", "ep01.gif");
        await mkdir(path.dirname(target));
        const original = Buffer.from("an existing video");
        await writeFile(target, original);
        const saveButton = panel.getByRole("button", { name: "Save video as…" });
        await stubSave(page, path.join(env.work, "videos", "ep01.mp4"));
        await saveButton.click();
        await panel.getByRole("alert").filter({ hasText: ".gif extension" }).waitFor();
        assert.deepEqual(await readFile(target), original);
        assert.equal(await output.innerText(), rel);

        await stubSave(page, target);
        await saveButton.click();
        await panel.getByTestId("export-output").filter({ hasText: target }).waitFor({ timeout: 30_000 });
        assert.deepEqual(await readFile(target), gif);
        await awayAndBack();
        await panel.getByTestId("export-output").filter({ hasText: target }).waitFor();
        await panel.getByRole("button", { name: "Show in folder" }).click();
        await panel.getByRole("button", { name: "Open", exact: true }).click();
        const { revealed, opened } = await handedOn(page);
        assert.deepEqual([revealed.at(-1), opened.at(-1)], [target, target]);
        } finally {
          await unrouteAndWait(page);
        }
      } finally {
        await browser.close();
      }
    } finally {
      await env.close();
    }
  });
}
