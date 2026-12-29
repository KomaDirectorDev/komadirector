// Browser 300-cut virtualization, warm w=256 image latency, web-storage, and drag-reorder tests
// across both Chromium and WebKit.
import { call } from "@komadirector/core-client";
import assert from "node:assert/strict";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Locator, Page } from "playwright-core";
import { PNG } from "pngjs";
import { dragCut } from "@komadirector/shell-contract/testing/drag";
import { BROWSERS, type Env, browserNames, cutOrder, openUi, saveOnFailure, startEnv } from "./harness.ts";

const TARGET_CUTS = 300;
const THUMB_TIERS = new Set(["128", "256", "512"]);

const cell = (page: Page, index: number): Locator => page.locator(`[data-testid=cut-cell][data-index="${index}"]`);

async function writePngs400x600(dir: string, count: number): Promise<void> {
  await mkdir(dir, { recursive: true });
  const rowBytes = 400 * 4;
  for (let i = 0; i < count; i++) {
    const png = new PNG({ width: 400, height: 600 });
    const bg = Buffer.from([(i * 53 + 20) % 256, (i * 97 + 40) % 256, (i * 149 + 60) % 256, 255]);
    const band = Buffer.from([(i * 29) % 256, (i * 71) % 256, (i * 113) % 256, 255]);
    png.data.fill(bg);
    const bandStart = (i % 50) * 8 * rowBytes;
    png.data.fill(band, bandStart, bandStart + 8 * rowBytes);
    const file = path.join(dir, `img${String(i + 1).padStart(3, "0")}.png`);
    await writeFile(file, PNG.sync.write(png, { deflateLevel: 1 }));
  }
}

async function waitVisibleThumbsDecoded(page: Page): Promise<void> {
  await page.locator('[data-testid="cut-cell"] img').first().waitFor({ timeout: 30_000 });
  await page.evaluate(async () => {
    const grid = document.querySelector('[data-testid="cut-grid"]');
    if (!grid) throw new Error("cut-grid missing");
    const gridRect = grid.getBoundingClientRect();
    const visibleImgs = Array.from(grid.querySelectorAll<HTMLImageElement>('[data-testid="cut-cell"] img')).filter((img) => {
      const box = (img.closest('[data-testid="cut-cell"]') ?? img).getBoundingClientRect();
      return box.width > 0 && box.height > 0 && box.bottom > gridRect.top && box.top < gridRect.bottom;
    });
    if (visibleImgs.length === 0) throw new Error("no visible thumbnail images");
    await Promise.all(
      visibleImgs.map(async (img) => {
        if (!img.complete) {
          await new Promise<void>((resolve, reject) => {
            img.addEventListener("load", () => resolve(), { once: true });
            img.addEventListener("error", () => reject(new Error(`thumbnail load failed: ${img.src}`)), { once: true });
          });
        }
        await img.decode();
      }),
    );
  });
}


async function waitOrder(env: Env, check: (order: string[]) => boolean, what: string): Promise<string[]> {
  const deadline = Date.now() + 10_000;
  for (;;) {
    const order = await cutOrder(env);
    if (check(order)) return order;
    if (Date.now() > deadline) throw new Error(`order never matched: ${what}; got ${order.slice(0, 8).join(",")}…`);
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
}

function percentile(values: readonly number[], q: number): number {
  if (values.length === 0) return 0;
  const sorted = [...values].sort((a, b) => a - b);
  const index = Math.min(sorted.length - 1, Math.max(0, Math.round(q * (sorted.length - 1))));
  return sorted[index] ?? 0;
}

for (const name of browserNames) {
  describe(`memory and latency (${name})`, () => {
    let env: Env;
    let browser: Browser;
    let page: Page;
    afterEach(saveOnFailure(() => page, `memory and latency (${name})`));
    const imageWidths = new Set<string>();

    before(async () => {
      env = await startEnv();
      const imagesDir = path.join(env.work, "images");
      await writePngs400x600(imagesDir, TARGET_CUTS);
      await call(env.client.api.POST("/project/create", { body: { folder: path.join(env.work, `project-${Date.now()}`) } }));
      await call(env.client.api.POST("/cuts/import", { body: { folder: imagesDir } }));
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env);
      page.on("request", (req) => {
        try {
          const url = new URL(req.url());
          if (url.pathname.startsWith("/img/")) imageWidths.add(url.searchParams.get("w") ?? "");
        } catch {
          // Ignore non-HTTP requests.
        }
      });
    });

    after(async () => {
      await browser?.close();
      await env?.close();
    });

    test("virtualizes 300 cuts during scroll and requests thumbnail tiers only", async () => {
      await page.getByTestId("workspace-arrange").click();
      await page.getByTestId("cut-count").filter({ hasText: `${TARGET_CUTS} cuts` }).waitFor();
      await waitVisibleThumbsDecoded(page);

      const assertRenderedLimit = async (where: string): Promise<void> => {
        const rendered = await page.locator("[data-testid=cut-cell]").count();
        assert.ok(rendered > 0 && rendered < 120, `expected < 120 rendered cells at ${where}, got ${rendered}`);
      };
      await assertRenderedLimit("top");

      const grid = page.getByTestId("cut-grid");
      await grid.evaluate((el) => el.scrollTo(0, el.scrollHeight));
      await cell(page, TARGET_CUTS - 1).waitFor();
      assert.equal(await cell(page, 0).count(), 0, "top cells must unmount at bottom");
      await assertRenderedLimit("bottom");
      await waitVisibleThumbsDecoded(page);

      await grid.evaluate((el) => el.scrollTo(0, 0));
      await cell(page, 0).waitFor();
      await assertRenderedLimit("top after scroll");
      await waitVisibleThumbsDecoded(page);

      assert.ok(imageWidths.size > 0, "expected /img/ requests");
      for (const w of imageWidths) {
        assert.ok(THUMB_TIERS.has(w), `unexpected /img/ tier w=${w}`);
      }
    });

    test("warm w=256 thumbnail decode latency across 30 cuts x 3 rounds stays fast with zero web storage", async () => {
      const order = await cutOrder(env);
      const sampleIds = order.slice(100, 130);
      assert.equal(sampleIds.length, 30);

      // Warm w=256 thumbnails and file fingerprints on the core before browser measurement.
      const { baseUrl, token } = env.client.endpoint;
      for (const id of sampleIds) {
        const res = await fetch(`${baseUrl}/img/cut/${encodeURIComponent(id)}?w=256`, {
          headers: { Authorization: `Bearer ${token}` },
        });
        assert.equal(res.status, 200);
        await res.arrayBuffer();
      }

      const samplesMs = await page.evaluate(
        async ({ apiBase, apiToken, ids }) => {
          const durations: number[] = [];
          for (let round = 0; round < 3; round++) {
            for (const id of ids) {
              const url = `${apiBase}/img/cut/${encodeURIComponent(id)}?w=256&token=${encodeURIComponent(apiToken)}`;
              const img = new Image();
              img.decoding = "async";
              const t0 = performance.now();
              img.src = url;
              try {
                await img.decode();
                durations.push(performance.now() - t0);
              } finally {
                img.removeAttribute("src");
              }
            }
          }
          return durations;
        },
        { apiBase: baseUrl, apiToken: token, ids: sampleIds },
      );

      assert.equal(samplesMs.length, 90);
      const p50 = percentile(samplesMs, 0.5);
      const p95 = percentile(samplesMs, 0.95);
      console.log(`[${name}] warm w=256 latency (n=${samplesMs.length}): p50=${p50.toFixed(1)} ms, p95=${p95.toFixed(1)} ms`);
      assert.ok(p50 < 250, `expected warm w=256 p50 < 250 ms, got ${p50.toFixed(1)} ms`);

      const storage = await page.evaluate(() => ({
        local: localStorage.length,
        session: sessionStorage.length,
      }));
      assert.deepEqual(storage, { local: 0, session: 0 }, "no web storage should be used");
    });

    test("drag reorder works on the 300-cut grid after scrolling", async () => {
      await page.getByTestId("cut-grid").evaluate((el) => el.scrollTo(0, 0));
      await cell(page, 0).waitFor();
      await cell(page, 3).waitFor();

      const before = await cutOrder(env);
      await dragCut(page, cell(page, 0), cell(page, 3), "left");
      const afterOrder = await waitOrder(env, (order) => order[2] === before[0], "cut 0 dragged before cut 3");
      assert.deepEqual(afterOrder.slice(0, 4), [before[1], before[2], before[0], before[3]]);
      assert.equal(afterOrder.length, TARGET_CUTS);
    });
  });
}
