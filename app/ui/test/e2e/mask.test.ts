// Mask editor end-to-end tests (FR-10) across Chromium and WebKit: open the overlay on a
// staging candidate, paint with brush / eraser / lasso / fill / invert / clear, undo and redo,
// switch the shown image, and regenerate the masked area with the mask-capable fake plugin.
// The new run must land in the gap's staging tray and change only the masked pixels.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import path from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Locator, Page } from "playwright-core";
import { PNG } from "pngjs";
import { BROWSERS, type Env, browserNames, openUi, projectWithCuts, saveOnFailure, startEnv } from "./harness.ts";

const coverageOf = async (canvas: Locator): Promise<number> => Number(await canvas.getAttribute("data-coverage"));

async function waitForCoverage(canvas: Locator, check: (c: number) => boolean, what: string): Promise<number> {
  const deadline = Date.now() + 5000;
  for (;;) {
    const c = await coverageOf(canvas);
    if (check(c)) return c;
    if (Date.now() > deadline) throw new Error(`${what}: coverage ${c}`);
    await new Promise((r) => setTimeout(r, 25));
  }
}

/** Drag the mouse through points given as fractions of the canvas box. */
async function drag(page: Page, canvas: Locator, points: readonly [number, number][]): Promise<void> {
  const box = await canvas.boundingBox();
  assert.ok(box, "canvas is visible");
  const at = ([fx, fy]: [number, number]) => [box.x + fx * box.width, box.y + fy * box.height] as const;
  await page.mouse.move(...at(points[0]!));
  await page.mouse.down();
  for (const p of points.slice(1)) await page.mouse.move(...at(p), { steps: 4 });
  await page.mouse.up();
}

function readPng(file: Buffer): PNG {
  return PNG.sync.read(file);
}

for (const name of browserNames) {
  describe(`mask editor (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    let folder: string;
    let base: string;
    afterEach(saveOnFailure(() => page, `mask editor (${name})`));

    before(async () => {
      env = await startEnv();
      await projectWithCuts(env, 2);
      folder = (await call(env.client.api.GET("/project"))).folder;
      const job = await call(
        env.client.api.POST("/jobs", {
          body: {
            pluginId: "generate.fake-blend",
            input: { cut_a: "cuts/c001.png", cut_b: "cuts/c002.png", count: 1 },
            gap: ["c001", "c002"],
            seed: 3,
          },
        }),
      );
      const deadline = Date.now() + 15_000;
      let outputs: string[] = [];
      while (outputs.length === 0) {
        const info = await call(env.client.api.GET("/jobs/{job_id}", { params: { path: { job_id: job.id } } }));
        assert.notEqual(info.state, "failed", info.error ?? "");
        outputs = info.state === "succeeded" ? info.outputs : [];
        if (Date.now() > deadline) throw new Error("base candidate was not generated");
        await new Promise((r) => setTimeout(r, 50));
      }
      base = outputs[0]!;
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env);
      await page.getByTestId("fill-workspace").waitFor();
    });

    after(async () => {
      await browser?.close();
      await env?.close();
    });

    test("opens on the focused candidate with one full-size image and an empty mask", async () => {
      await page.locator(`[data-testid=candidate-item][data-path="${base}"]`).click();
      await page.getByTestId("candidate-mask").click();
      const editor = page.getByTestId("mask-editor");
      await editor.waitFor();
      const canvas = page.getByTestId("mask-canvas");
      await canvas.waitFor();
      assert.equal(await canvas.getAttribute("width"), "40");
      assert.equal(await canvas.getAttribute("height"), "60");
      assert.equal(await coverageOf(canvas), 0);
      const images = page.locator("[data-testid=mask-frame] img");
      assert.equal(await images.count(), 1, "only one full-size image");
      assert.match((await images.getAttribute("src")) ?? "", /\/img\/file\/runs\/.*[?&]w=0(&|$)/);
      assert.equal(await page.getByTestId("mask-regenerate").isDisabled(), true, "nothing to regenerate yet");
      // only plugins with the mask capability are offered
      const options = await page.getByTestId("mask-plugin-select").locator("option").allTextContents();
      assert.ok(options.includes("generate.fake-blend"), options.join());

      // A and B are shown for reference in place of the candidate; the mask keeps its size
      await page.getByTestId("mask-view-a").click();
      await page.waitForFunction(() => document.querySelector("[data-testid=mask-frame] img")?.getAttribute("src")?.includes("/img/cut/c001"));
      assert.equal(await images.count(), 1);
      await page.getByTestId("mask-view-candidate").click();
    });

    test("brush, eraser, undo and redo, invert, clear, fill and lasso edit the mask", async () => {
      const canvas = page.getByTestId("mask-canvas");
      await page.getByTestId("mask-size").fill("6");
      await page.getByTestId("mask-tool-brush").click();
      await drag(page, canvas, [
        [0.2, 0.5],
        [0.8, 0.5],
      ]);
      const stroke = await waitForCoverage(canvas, (c) => c > 0.05 && c < 0.3, "brush stroke");

      await page.getByTestId("mask-tool-eraser").click();
      await drag(page, canvas, [
        [0.5, 0.4],
        [0.5, 0.6],
      ]);
      const erased = await waitForCoverage(canvas, (c) => c < stroke, "eraser");

      await page.getByTestId("mask-undo").click();
      await waitForCoverage(canvas, (c) => c === stroke, "undo the eraser");
      await page.keyboard.press("ControlOrMeta+Shift+z");
      await waitForCoverage(canvas, (c) => c === erased, "redo with the keyboard");
      await page.keyboard.press("ControlOrMeta+z");
      await page.keyboard.press("ControlOrMeta+z");
      await waitForCoverage(canvas, (c) => c === 0, "undo everything");

      await page.getByTestId("mask-invert").click();
      await waitForCoverage(canvas, (c) => c === 1, "invert an empty mask");
      await page.getByTestId("mask-clear").click();
      await waitForCoverage(canvas, (c) => c === 0, "clear");

      // a closed brush ring, then fill its inside
      await page.getByTestId("mask-tool-brush").click();
      await page.getByTestId("mask-size").fill("2");
      await drag(page, canvas, [
        [0.2, 0.2],
        [0.8, 0.2],
        [0.8, 0.8],
        [0.2, 0.8],
        [0.2, 0.2],
      ]);
      const ring = await waitForCoverage(canvas, (c) => c > 0, "ring");
      await page.getByTestId("mask-tool-fill").click();
      await drag(page, canvas, [[0.5, 0.5]]);
      const filled = await waitForCoverage(canvas, (c) => c > ring + 0.15, "fill inside the ring");
      assert.ok(filled < 0.6, `fill stays inside the ring (${filled})`);
      await page.getByTestId("mask-clear").click();

      // the lasso fills a polygon: the top-left quarter
      await page.getByTestId("mask-tool-lasso").click();
      await drag(page, canvas, [
        [0.05, 0.05],
        [0.5, 0.05],
        [0.5, 0.5],
        [0.05, 0.5],
      ]);
      await waitForCoverage(canvas, (c) => c > 0.12 && c < 0.3, "lasso");
    });

    test("regenerates only the masked area into the gap's staging tray as a new run", async () => {
      await page.getByTestId("mask-feather").fill("0");
      await page.getByTestId("mask-count").fill("2");
      await page.getByTestId("mask-seed").fill("11");
      await page.getByTestId("mask-prompt").fill("surprised face");
      await page.getByTestId("mask-regenerate").click();
      await page.getByTestId("mask-editor").waitFor({ state: "detached" });

      // the two new candidates arrive in staging next to the first one
      await page.waitForFunction(() => document.querySelectorAll("[data-testid=candidate-item]").length === 3, undefined, { timeout: 15_000 });

      const project = (await call(env.client.api.GET("/project"))).project;
      const gap = project.gaps.find((g) => g.after === "c001" && g.before === "c002");
      assert.equal(gap?.runs.length, 2);
      const run = gap!.runs[1]!;
      assert.equal(run.outputs.length, 2);
      assert.equal(run.seed, 11);

      // the run record keeps the mask and the candidate it applies to
      const jobs = (await call(env.client.api.GET("/jobs"))).jobs;
      const masked = jobs.find((j) => j.tag.endsWith("· mask"));
      assert.ok(masked, jobs.map((j) => j.tag).join());
      const record = await call(env.client.api.GET("/runs/{run_id}", { params: { path: { run_id: masked.id } } }));
      const maskPath = record.input.mask;
      assert.equal(typeof maskPath, "string");
      assert.match(maskPath as string, /^gaps\/c001~c002\/masks\/[0-9a-f]+\.png$/);
      assert.equal(record.input.base, base);
      assert.equal(record.input.prompt, "surprised face");

      // pixels outside the mask equal the base candidate; some inside changed
      const mask = readPng(await readFile(path.join(folder, maskPath as string)));
      const before = readPng(await readFile(path.join(folder, base)));
      for (const out of run.outputs) {
        const after = readPng(await readFile(path.join(folder, out)));
        let changedInside = 0;
        for (let i = 0; i < mask.width * mask.height; i++) {
          const same = [0, 1, 2].every((c) => after.data[i * 4 + c] === before.data[i * 4 + c]);
          if (mask.data[i * 4] === 0) assert.ok(same, `${out}: pixel ${i} outside the mask changed`);
          else if (!same) changedInside++;
        }
        assert.ok(changedInside > 0, `${out}: the masked area was not regenerated`);
      }
    });

    test("Escape closes the editor without queuing a job", async () => {
      const before = (await call(env.client.api.GET("/jobs"))).jobs.length;
      await page.getByTestId("candidate-item").first().click();
      await page.getByTestId("candidate-mask").click();
      await page.getByTestId("mask-canvas").waitFor();
      await page.keyboard.press("Escape");
      await page.getByTestId("mask-editor").waitFor({ state: "detached" });
      assert.equal((await call(env.client.api.GET("/jobs"))).jobs.length, before);
    });
  });
}
