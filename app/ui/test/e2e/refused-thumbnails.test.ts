// A picture is shown although its thumbnail file cannot be opened. On Windows that happens for a moment while the
// core puts the file in its place. A mode switched before the first picture had loaded asked for the picture again at
// that moment can get a JSON error, and the picture then stays missing. Here the files stay refused, so no luck is needed.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { chmod, mkdir, readdir, readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import { afterEach, test } from "node:test";
import type { Page } from "playwright-core";
import { PNG } from "pngjs";
import { BROWSERS, type Env, browserNames, openUi, saveOnFailure, startEnv } from "./harness.ts";
import { holdAnswer } from "./held-answer.ts";

let current: Page | undefined;
afterEach(saveOnFailure(() => current, "refused-thumbnails"));

/** Two cuts wider than the largest tier of the compare stage, so every picture of them is a thumbnail. */
async function projectWithWideCuts(env: Env): Promise<string> {
  const images = path.join(env.work, "images");
  const folder = path.join(env.work, "project");
  await mkdir(images);
  for (const shade of [90, 190]) {
    const png = new PNG({ width: 1800, height: 600 });
    png.data.fill(shade);
    for (let p = 3; p < png.data.length; p += 4) png.data[p] = 255;
    await writeFile(path.join(images, `img${shade}.png`), PNG.sync.write(png));
  }
  await call(env.client.api.POST("/project/create", { body: { folder } }));
  await call(env.client.api.POST("/cuts/import", { body: { folder: images } }));
  return folder;
}

/**
 * Has the core make every thumbnail of both cuts, then takes the right to read the files away. Answers whether they are
 * refused now: outside Windows a privileged user reads them all the same.
 */
async function refuseThumbnails(env: Env, folder: string): Promise<boolean> {
  const thumbs = path.join(folder, "cache", "thumbs");
  const urls = ["c001", "c002"].flatMap((id) => [128, 256, 512, 1024].map((width) => env.client.imageUrl(id, width)));
  for (const url of urls) assert.equal((await fetch(url)).status, 200);
  // The core writes a file after it has answered.
  const deadline = Date.now() + 15_000;
  let names: string[] = [];
  while (names.length < urls.length) {
    assert.ok(Date.now() < deadline, `only ${names.length} of ${urls.length} thumbnails were written`);
    await new Promise((resolve) => setTimeout(resolve, 50));
    names = (await readdir(thumbs).catch(() => [])).filter((name) => !name.startsWith("."));
  }
  for (const name of names) {
    const file = path.join(thumbs, name);
    if (process.platform === "win32") execFileSync("icacls", [file, "/deny", "*S-1-1-0:(RD)"], { stdio: "ignore", windowsHide: true });
    else await chmod(file, 0o000);
    const readable = await readFile(file).then(() => true, () => false);
    if (readable && process.platform !== "win32") return false;
    assert.ok(!readable, "the thumbnail can still be read");
  }
  return true;
}

/** Waits until every picture that `selector` finds is there. */
const picturesShown = (page: Page, selector: string) =>
  page.waitForFunction((found) => {
    const images = [...document.querySelectorAll<HTMLImageElement>(found)];
    return images.length > 0 && images.every((img) => img.complete && img.naturalWidth > 0);
  }, selector, { timeout: 15_000 });

for (const name of browserNames) {
  test(`pictures whose thumbnail files are refused are shown, also after a quick mode switch (${name})`, { timeout: 120_000 }, async (t) => {
    const env = await startEnv();
    try {
      if (!(await refuseThumbnails(env, await projectWithWideCuts(env)))) {
        t.skip("this user reads files without permission, so the thumbnails cannot be refused");
        return;
      }
      const browser = await BROWSERS[name]!.launch({ headless: true });
      try {
        const page = await openUi(browser, env);
        current = page;
        await picturesShown(page, ".compare-stage img");
        await picturesShown(page, "img.thumb"); // the cut strip as well

        // Only the first picture is held; the switch may have cancelled it by the time it is let go.
        const held = await holdAnswer(page, "GET", (url) => url.pathname.endsWith("/img/cut/c001") && url.searchParams.get("w") === "1024");
        try {
          await page.getByTestId("compare-flip").click();
          await page.getByTestId("flip-a").click();
          await held.answered();
          await page.getByTestId("compare-side-by-side").click();
          await page.locator(".compare-stage .side-by-side").waitFor();
          await page.getByTestId("compare-onion").click();
          // Only there, not visible: WebKit does not cancel the held request but waits for it, and has no size until then.
          await page.locator('.compare-stage img[alt="Base cut a"]').waitFor({ state: "attached" });
        } finally {
          await held.release();
        }
        await held.delivered();
        await picturesShown(page, ".compare-stage img");

        await page.getByTestId("workspace-arrange").click();
        await page.getByTestId("cut-grid").waitFor();
        await picturesShown(page, '[data-testid="cut-grid"] img');
      } finally {
        await browser.close();
      }
    } finally {
      await env.close();
    }
  });
}
