// CI-safe 300-cut memory, virtualization, thumbnail-tier, and non-focus test in Electron.
import { call } from "@komadirector/core-client";
import { followingClient } from "../../test/current-opening.ts";
import { projectSwitch } from "../../test/project-switch.ts";
import assert from "node:assert/strict";
import { mkdir, mkdtemp, realpath, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, describe, test } from "node:test";
import type { Locator, Page } from "playwright-core";
import { PNG } from "pngjs";
import { CoreProcess, developmentCore } from "../src/core.ts";
import { corePid, type Launched, launch } from "./launch.ts";

const TARGET_CUTS = 300;
const THUMB_TIERS = new Set(["128", "256", "512"]);
const coreDir = path.resolve(import.meta.dirname, "../../../core");

const cell = (page: Page, index: number): Locator => page.locator(`[data-testid=cut-cell][data-index="${index}"]`);

async function writePngs400x600(dir: string, count: number): Promise<string[]> {
  await mkdir(dir, { recursive: true });
  const files: string[] = [];
  const rowBytes = 400 * 4;
  for (let i = 0; i < count; i++) {
    const png = new PNG({ width: 400, height: 600 });
    const bg = Buffer.from([(i * 53 + 20) % 256, (i * 97 + 40) % 256, (i * 149 + 60) % 256, 255]);
    const band = Buffer.from([(i * 29) % 256, (i * 71) % 256, (i * 113) % 256, 255]);
    png.data.fill(bg);
    const bandStart = (i % 50) * 8 * rowBytes;
    png.data.fill(band, bandStart, bandStart + 8 * rowBytes);
    const file = path.join(dir, `cut_${String(i + 1).padStart(3, "0")}.png`);
    await writeFile(file, PNG.sync.write(png, { deflateLevel: 1 }));
    files.push(file);
  }
  return files;
}

function isAlive(pid: number): boolean {
  try {
    process.kill(pid, 0);
    return true;
  } catch {
    return false;
  }
}

async function until(check: () => boolean | Promise<boolean>, what: string, ms = 10_000): Promise<void> {
  const deadline = Date.now() + ms;
  while (!(await check())) {
    if (Date.now() > deadline) throw new Error(`timed out waiting for ${what}`);
    await new Promise((resolve) => setTimeout(resolve, 80));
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
    if (visibleImgs.length === 0) throw new Error("no visible thumbnails to decode");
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

describe("electron 300-cut memory and virtualization", () => {
  let work: string;
  let projectDir: string;
  let shell: Launched;
  let pid: number | null = null;
  const imageWidths = new Set<string>();

  before(async () => {
    work = await realpath(await mkdtemp(path.join(tmpdir(), "komadirector-electron-mem-")));
    const configDir = path.join(work, "config");
    const imagesDir = path.join(work, "images");
    projectDir = path.join(work, "project");
    await writePngs400x600(imagesDir, TARGET_CUTS);

    const prepCore = new CoreProcess({
      ...developmentCore(coreDir),
      env: { KOMADIRECTOR_CONFIG_DIR: configDir },
    });
    try {
      const status = await prepCore.start();
      assert.ok(status.endpoint, `prep core failed to start: ${status.message}`);
      const client = followingClient(status.endpoint);
      await call(client.api.POST("/project/create", { body: { folder: projectDir } }));
      await call(client.api.POST("/cuts/import", { body: { folder: imagesDir } }));
      await call(client.api.POST("/project/close"));
      // Measure opening from Recent, not the launch reopening the last project.
      await call(client.api.PUT("/settings/values/{key}", { params: { path: { key: "project.reopenLast" } }, body: false }));
    } finally {
      await prepCore.stop();
    }

    shell = await launch({ KOMADIRECTOR_CONFIG_DIR: configDir });
    const { app, page } = shell;
    page.on("request", (req) => {
      try {
        const url = new URL(req.url());
        if (url.pathname.startsWith("/img/")) imageWidths.add(url.searchParams.get("w") ?? "");
      } catch {
        // Ignore non-HTTP requests.
      }
    });
    await page.getByTestId("core-state").filter({ hasText: /^ready$/ }).waitFor({ timeout: 30_000 });
    await page.getByTestId("core-events").filter({ hasText: /^open$/ }).waitFor({ timeout: 30_000 });
    // The app opens on an untitled project; close it (empty, so nothing is asked) to reach Recent.
    await page.getByTestId("project-name").filter({ hasText: "Untitled" }).waitFor({ timeout: 30_000 });
    await projectSwitch(page, "close", () => page.getByRole("button", { name: "Close", exact: true }).click());
    await page.getByTestId("no-project").waitFor({ timeout: 30_000 });
    pid = await corePid(app);
  });

  after(async () => {
    if (shell) await shell.close();
    if (pid !== null) await until(() => !isAlive(pid!), `core pid ${pid} to exit`);
    if (work) await rm(work, { recursive: true, force: true, maxRetries: 5 });
  });

  test("scrolls 300 cuts within memory budget, virtualizes DOM, uses thumbnail tiers, and takes no focus", async () => {
    const { app, page } = shell;
    const recentBtn = page.locator(".recent button", { hasText: projectDir });
    await recentBtn.waitFor({ timeout: 15_000 });
    await recentBtn.click();

    await page.getByTestId("project-name").filter({ hasNotText: "No project" }).waitFor({ timeout: 30_000 });
    await page.getByTestId("workspace-arrange").click();
    await page.getByTestId("cut-count").filter({ hasText: `${TARGET_CUTS} cuts` }).waitFor({ timeout: 30_000 });
    await waitVisibleThumbsDecoded(page);

    const grid = page.getByTestId("cut-grid");
    const assertCellCount = async (stage: string): Promise<void> => {
      const count = await page.locator("[data-testid=cut-cell]").count();
      assert.ok(count > 0 && count < 120, `expected < 120 DOM cells at ${stage}, got ${count}`);
    };
    await assertCellCount("top (initial)");

    // Bottom of the 300-cut virtual grid.
    await grid.evaluate((el) => el.scrollTo(0, el.scrollHeight));
    await cell(page, TARGET_CUTS - 1).waitFor({ timeout: 15_000 });
    assert.equal(await cell(page, 0).count(), 0, "first cell should be unmounted at bottom");
    await assertCellCount("bottom");
    await waitVisibleThumbsDecoded(page);

    // Middle of the 300-cut virtual grid.
    await grid.evaluate((el) => el.scrollTo(0, Math.floor((el.scrollHeight - el.clientHeight) / 2)));
    await cell(page, TARGET_CUTS - 1).waitFor({ state: "detached", timeout: 15_000 });
    await assertCellCount("middle");
    await waitVisibleThumbsDecoded(page);

    // Back to top.
    await grid.evaluate((el) => el.scrollTo(0, 0));
    await cell(page, 0).waitFor({ timeout: 15_000 });
    await assertCellCount("top (returned)");
    await waitVisibleThumbsDecoded(page);

    // Only thumbnail tiers (128, 256, 512) were requested from core.
    assert.ok(imageWidths.size > 0, "expected /img/ thumbnail requests");
    for (const w of imageWidths) {
      assert.ok(THUMB_TIERS.has(w), `unexpected /img/ width w=${w}`);
    }

    // Electron ProcessMetric.memory.workingSetSize is reported in KiB; convert to MiB.
    const metrics = await app.evaluate(({ app: electronApp }) =>
      electronApp.getAppMetrics().map((metric) => ({
        type: metric.type,
        pid: metric.pid,
        workingSetKiB: metric.memory.workingSetSize,
      })),
    );
    const totalWorkingSetMiB = metrics.reduce((sum, m) => sum + m.workingSetKiB, 0) / 1024;
    assert.ok(totalWorkingSetMiB > 0 && totalWorkingSetMiB < 1024, `workingSet=${totalWorkingSetMiB.toFixed(1)} MiB`);

    assert.equal(await app.evaluate(({ BrowserWindow }) => BrowserWindow.getFocusedWindow() === null), true);
  });
});
