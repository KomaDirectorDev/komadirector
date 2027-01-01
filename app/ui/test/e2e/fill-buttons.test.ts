/**
 * Fill's buttons stay free of the compared picture: in every compare mode the picture fits its area, and the
 * compare buttons and the row with Accept, Keep, Mask and Discard can be clicked at their centre and their edges.
 */
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import { afterEach, test } from "node:test";
import type { Page } from "playwright-core";
import { PNG } from "pngjs";
import { BROWSERS, type Env, browserNames, openUi, saveOnFailure, startEnv, unrouteAndWait } from "./harness.ts";

const SIZES = [{ width: 1280, height: 800 }, { width: 1400, height: 900 }, { width: 1920, height: 1080 }];
/** Two cuts of each shape, so that the first, third and fifth gap lie between cuts of one shape. */
const SHAPES = [
  { shape: "square", width: 1000, height: 960, gap: ["c001", "c002"] },
  { shape: "tall", width: 600, height: 1800, gap: ["c003", "c004"] },
  { shape: "wide", width: 1800, height: 600, gap: ["c005", "c006"] },
] as const;
const MODES = ["side-by-side", "flip", "onion"] as const;
const MODE_BUTTONS = {
  "side-by-side": [],
  flip: ["flip-a", "flip-candidate", "flip-b"],
  onion: ["onion-base-a", "onion-base-b", "onion-opacity"],
};
const BUTTONS = [...MODES.map((mode) => `compare-${mode}`), "candidate-accept", "candidate-keep", "candidate-mask", "candidate-discard"];
const MASK_BUTTONS = [
  "mask-view-a", "mask-view-b", "mask-view-candidate", "mask-tool-brush", "mask-invert", "mask-clear", "mask-undo",
  "mask-cancel", "mask-regenerate",
];

let current: Page | undefined;
afterEach(saveOnFailure(() => current, "fill-buttons"));

/** A project with the cuts of `SHAPES` and one candidate in each of their gaps. */
async function projectWithShapes(env: Env): Promise<void> {
  const images = path.join(env.work, "images");
  await mkdir(images);
  for (const [i, { width, height }] of SHAPES.flatMap((shape) => [shape, shape]).entries()) {
    const png = new PNG({ width, height });
    png.data.fill(i % 2 ? 90 : 190);
    for (let p = 3; p < png.data.length; p += 4) png.data[p] = 255;
    await writeFile(path.join(images, `img${i + 1}.png`), PNG.sync.write(png));
  }
  await call(env.client.api.POST("/project/create", { body: { folder: path.join(env.work, "project") } }));
  await call(env.client.api.POST("/cuts/import", { body: { folder: images } }));
  const { project } = await call(env.client.api.GET("/project"));
  const source = new Map(project.cuts.map((cut) => [cut.id, cut.src]));
  for (const { gap: [after, before] } of SHAPES) {
    await call(env.client.api.POST("/jobs", {
      body: {
        pluginId: "generate.fake-blend", seed: 3, gap: [after, before],
        input: { cut_a: source.get(after)!, cut_b: source.get(before)!, count: 1 },
      },
    }));
  }
}

/** What covers a button at its centre or just inside its edges, and pictures that leave their frame. */
function covered(page: Page, testIds: readonly string[]): Promise<string[]> {
  return page.evaluate((ids) => {
    const problems: string[] = [];
    for (const id of ids) {
      const button = document.querySelector<HTMLElement>(`[data-testid="${id}"]`);
      if (!button) {
        problems.push(`${id} is not there`);
        continue;
      }
      button.scrollIntoView({ block: "nearest" });
      const { left, top, right, bottom, width, height } = button.getBoundingClientRect();
      const x = left + width / 2;
      const y = top + height / 2;
      const points = { centre: [x, y], top: [x, top + 2], bottom: [x, bottom - 2], left: [left + 2, y], right: [right - 2, y] };
      for (const [name, [px, py]] of Object.entries(points)) {
        const hit = document.elementFromPoint(px!, py!);
        if (!hit || !button.contains(hit)) {
          problems.push(`${id} at its ${name} is under ${hit ? `${hit.tagName.toLowerCase()}.${hit.className}` : "nothing"}`);
        }
      }
    }
    for (const frame of document.querySelectorAll(".compare-stage .pane-frame")) {
      const area = frame.getBoundingClientRect();
      const stage = frame.closest(".compare-stage")!.getBoundingClientRect();
      if (area.top < stage.top || area.bottom > stage.bottom + 0.5) problems.push("a frame leaves the stage");
      for (const img of frame.querySelectorAll("img")) {
        const it = img.getBoundingClientRect();
        if (it.width < 20 || it.height < 20) problems.push(`a picture is only ${it.width}x${it.height}`);
        if (Math.abs(it.width / it.height - img.naturalWidth / img.naturalHeight) > 0.05) problems.push("a picture is distorted");
        if (it.top < area.top - 0.5 || it.bottom > area.bottom + 0.5 || it.left < area.left - 0.5 || it.right > area.right + 0.5) {
          problems.push("a picture leaves its frame");
        }
      }
    }
    return problems;
  }, testIds);
}

const picturesLoaded = (page: Page) => page.waitForFunction(() => {
  const images = [...document.querySelectorAll<HTMLImageElement>(".compare-stage img")];
  return images.length > 0 && images.every((img) => img.complete && img.naturalWidth > 0);
});

for (const name of browserNames) {
  test(`the picture covers no button of Fill (${name})`, { timeout: 120_000 }, async () => {
    const env = await startEnv();
    try {
      await projectWithShapes(env);
      const browser = await BROWSERS[name]!.launch({ headless: true });
      try {
        const page = await openUi(browser, env);
        current = page;
        const screenshots = process.env.KOMADIRECTOR_FILL_SCREENSHOTS;
        if (screenshots) await mkdir(screenshots, { recursive: true });
        const problems: string[] = [];
        /** Checks every mode and window size in the state named `state`. */
        const check = async (state: string) => {
          for (const mode of MODES) {
            // By keyboard: a covered button must end up in the list of problems, not stop the test here.
            await page.getByTestId(`compare-${mode}`).press("Enter");
            for (const size of SIZES) {
              await page.setViewportSize(size);
              await picturesLoaded(page);
              const where = `${state}-${mode}-${size.width}x${size.height}`;
              problems.push(...(await covered(page, [...BUTTONS, ...MODE_BUTTONS[mode]])).map((problem) => `${where}: ${problem}`));
              if (screenshots) await page.screenshot({ path: path.join(screenshots, `${name}-${where}.png`) });
            }
          }
        };

        for (const { shape, gap } of SHAPES) {
          await page.getByTestId("compare-side-by-side").press("Enter");
          await page.locator(`[data-testid="gap-row"][data-gap-key="${gap.join("->")}"]`).getByTestId("gap-select").click();
          // The pictures of the gap shown before are loaded too: wait for the ones of this gap.
          await page.locator(`.compare-stage img[alt="Cut ${gap[0]}"]`).waitFor();
          await page.getByTestId("candidate-item").waitFor({ timeout: 20_000 });
          await page.getByTestId("candidate-mask").waitFor({ timeout: 20_000 }); // the list of plugins has arrived
          await check(shape);
        }

        // A refused Accept puts its reason between the buttons and the picture.
        await page.route("**/chosen", (route) => route.fulfill({
          status: 409, contentType: "application/json", body: JSON.stringify({ type: "GapError", message: "Not taken" }),
        }));
        try {
          await page.locator('[data-testid="gap-row"][data-gap-key="c001->c002"]').getByTestId("gap-select").click();
          await page.getByTestId("candidate-accept").press("Enter");
          await page.locator(".fill-workbench > .error.banner").waitFor();
          await check("notice");
        } finally {
          await unrouteAndWait(page);
        }

        // An accepted image and a key take the most room from the picture.
        await page.getByTestId("candidate-accept").press("Enter");
        await page.getByLabel("Key frame").fill("10");
        await page.getByRole("button", { name: "Make key" }).press("Enter");
        await page.getByTestId("key-strip").waitFor();
        await check("key");

        await page.getByTestId("candidate-mask").press("Enter");
        await page.getByTestId("mask-canvas").waitFor();
        for (const size of SIZES) {
          await page.setViewportSize(size);
          problems.push(...(await covered(page, MASK_BUTTONS)).map((problem) => `mask-${size.width}x${size.height}: ${problem}`));
          if (screenshots) await page.screenshot({ path: path.join(screenshots, `${name}-mask-${size.width}x${size.height}.png`) });
        }
        await page.getByTestId("mask-cancel").click();
        assert.deepEqual(problems, []);

        // The mouse gets out of the mode.
        await page.getByTestId("compare-side-by-side").click();
        await page.locator('[data-testid="compare-stage"][data-mode="side-by-side"]').waitFor();
      } finally {
        await browser.close();
      }
    } finally {
      await env.close();
    }
  });
}
